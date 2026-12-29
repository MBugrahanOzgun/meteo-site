import asyncio
import json
import os
import sqlite3
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
from cachetools import TTLCache
from fastapi import FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import grid_layers
import observations
import synop
import verification
import seo_pages
import place_pages
import road

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"

# Arşiv veritabanı. DB_PATH env değişkeniyle konumu değiştirilebilir
# (ör. Render'da kalıcı disk bağlarsan /data/meteo.db yaparsın).
DB_PATH = os.environ.get("DB_PATH", "meteo.db")

# Uzman notlarına eklenen resimler DB_PATH ile AYNI kalıcı disk üzerinde
# saklanır (ör. DB_PATH=/data/meteo.db ise resimler /data/uploads'a gider) —
# ayrı bir ortam değişkeni gerekmez, otomatik aynı diski kullanır.
UPLOADS_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)) or ".", "uploads")
os.makedirs(UPLOADS_DIR, exist_ok=True)

MAX_UPLOAD_BYTES = 12 * 1024 * 1024  # 12 MB üst sınır (resim; yüksek çözünürlüklü ekran görüntüleri için)
MAX_DRAWING_JSON_CHARS = 600_000  # çizim verisi (JSON) üst sınırı
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}

MAX_PDF_BYTES = 20 * 1024 * 1024  # 20 MB üst sınır (pdf raporlar resimden büyük olabilir)

# Admin paneli şifresi — Render'da ortam değişkeni olarak ayarlanır,
# koda asla gömülmez. Ayarlanmamışsa admin uçları devre dışı kalır.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# 10 dk cache: Open-Meteo + Nominatim tekrar çağrılarını azaltır
cache = TTLCache(maxsize=512, ttl=600)


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS weather_archive (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at   TEXT NOT NULL,      -- Open-Meteo gözlem zamanı (ISO)
            lat           REAL NOT NULL,
            lon           REAL NOT NULL,
            temperature_c REAL,
            humidity_pct  REAL,
            pressure_hpa  REAL,
            wind_speed_ms REAL,
            wind_dir_deg  REAL,
            UNIQUE(recorded_at, lat, lon)     -- aynı an/konum iki kez yazılmaz
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_arch_loc ON weather_archive(lat, lon, recorded_at)")

    # Admin panelinden girilen uzman değerlendirme paragrafları (tarihli liste)
    con.execute("""
        CREATE TABLE IF NOT EXISTS expert_notes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            title      TEXT NOT NULL,
            body       TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    # image_url sütunu sonradan eklendi — daha önce deploy edilmiş bir
    # veritabanında yoksa burada eklenir, zaten varsa sessizce atlanır.
    try:
        con.execute("ALTER TABLE expert_notes ADD COLUMN image_url TEXT")
    except sqlite3.OperationalError:
        pass  # sütun zaten var

    # body_html: Word (.docx) belgesinden yüklendiğinde biçimlendirmeli
    # (başlık, kalın, madde listesi) hali burada tutulur. Yoksa (elle
    # yazılan notlarda) düz metin olan 'body' kullanılır.
    try:
        con.execute("ALTER TABLE expert_notes ADD COLUMN body_html TEXT")
    except sqlite3.OperationalError:
        pass  # sütun zaten var

    # pdf_url: dışarıdan yüklenen PDF dosyasının erişim adresi (isteğe bağlı,
    # değerlendirme metnine ek olarak orijinal rapor/döküman eklenebilsin diye)
    try:
        con.execute("ALTER TABLE expert_notes ADD COLUMN pdf_url TEXT")
    except sqlite3.OperationalError:
        pass  # sütun zaten var

    # drawing_json: "Harita Çiz" aracıyla hazırlanan çizimin düzenlenebilir hali
    # (şekiller + harita görünümü). Yayınlanmış notu sonradan düzenlerken
    # çizimi sıfırdan yapmamak için saklanır.
    try:
        con.execute("ALTER TABLE expert_notes ADD COLUMN drawing_json TEXT")
    except sqlite3.OperationalError:
        pass  # sütun zaten var

    # Stadyumlar: admin panelinden eklenen/silinen, Danışmanlık > Stadyum sekmesinde
    # hazır seçenek olarak çıkan stadyum listesi. Tablo ilk kez oluşturulurken
    # birkaç büyük stadyumla doldurulur; sonrası tamamen admin panelinden yönetilir.
    stadiums_exist = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stadiums'"
    ).fetchone()
    con.execute("""
        CREATE TABLE IF NOT EXISTS stadiums (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            city TEXT,
            lat  REAL NOT NULL,
            lon  REAL NOT NULL
        )
    """)
    if not stadiums_exist:
        con.executemany(
            "INSERT INTO stadiums (name, city, lat, lon) VALUES (?,?,?,?)",
            [
                ("Atatürk Olimpiyat Stadyumu", "İstanbul", 41.0745, 28.7660),
                ("Rams Park", "İstanbul", 41.1038, 28.9910),
                ("Şükrü Saracoğlu Stadyumu", "İstanbul", 40.9877, 29.0369),
                ("Beşiktaş Park", "İstanbul", 41.0391, 28.9946),
            ],
        )

    # Admin panelinden girilen excel-benzeri tablo — tek satır, JSON olarak tutulur
    # (başlık/sütun sayısı sabit olmadığı için esnek şema)
    con.execute("""
        CREATE TABLE IF NOT EXISTS expert_table (
            id         INTEGER PRIMARY KEY CHECK (id = 1),
            data_json  TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    # Tahmin Haritaları: yöneticinin ilçe bazında elle girdiği yağış (mm) / kar (cm) değerleri
    con.execute("""
        CREATE TABLE IF NOT EXISTS map_overrides (
            kind       TEXT NOT NULL,      -- 'rain' | 'snow'
            day        TEXT NOT NULL,      -- YYYY-MM-DD
            il         TEXT NOT NULL,
            ilce       TEXT NOT NULL,
            value      REAL NOT NULL,
            updated_at TEXT NOT NULL,
            expires_at TEXT,               -- NULL = silinene kadar geçerli
            PRIMARY KEY (kind, day, il, ilce)
        )
    """)
    try:
        con.execute("ALTER TABLE map_overrides ADD COLUMN expires_at TEXT")   # eski tabloları yükselt
    except sqlite3.OperationalError:
        pass
    con.commit()
    con.close()


def archive_snapshot(lat: float, lon: float, current: dict):
    """Taze çekilen anlık veriyi arşive yazar (aynı kayıt varsa sessizce geçer)."""
    if not current.get("time"):
        return
    try:
        con = sqlite3.connect(DB_PATH)
        con.execute(
            """INSERT OR IGNORE INTO weather_archive
               (recorded_at, lat, lon, temperature_c, humidity_pct,
                pressure_hpa, wind_speed_ms, wind_dir_deg)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                current.get("time"), round(lat, 4), round(lon, 4),
                current.get("temperature_2m"), current.get("relative_humidity_2m"),
                current.get("pressure_msl"), current.get("wind_speed_10m"),
                current.get("wind_direction_10m"),
            ),
        )
        con.commit()
        con.close()
    except sqlite3.Error:
        pass  # arşiv yazılamazsa site çalışmaya devam etsin


# -------------------- LIFESPAN --------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    app.state.alerts_lock = asyncio.Lock()
    app.state.alerts_last = None   # son başarılı Türkiye uyarı verisi (Open-Meteo düşerse bayat da olsa göster)
    app.state.http = httpx.AsyncClient(
        timeout=15,
        headers={"User-Agent": "meteo-site/1.0 (local dev)"},
    )
    # Model haritası: ECMWF açık verisini her yeni koşuda arka planda işler
    layers_task = obs_task = None
    if os.environ.get("LAYERS_ENABLED", "1") == "1":
        layers_task = asyncio.create_task(_layers_loop())
    # Gözlem haritası: istasyon ölçümleri (METAR) 10 dakikada bir
    if os.environ.get("OBS_ENABLED", "1") == "1":
        obs_task = asyncio.create_task(_obs_loop())
    yield
    for t in (layers_task, obs_task):
        if t:
            t.cancel()
    await app.state.http.aclose()


LAYER_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "layer_worker.py")
LAYER_WORKER_TIMEOUT = 90 * 60              # tek modelin bir koşusu bundan uzun sürerse takılmış say
SIGNAL_NAMES = {9: "SIGKILL — büyük olasılıkla bellek yetersizliği", 11: "SIGSEGV — GRIB çözücü çöktü",
                6: "SIGABRT", 15: "SIGTERM"}
layer_worker_log: dict = {}                 # /layers/status için son çalıştırmaların çıkış durumu


async def _run_layer_worker(*args: str, timeout: float) -> int | None:
    """layer_worker.py'yi ayrı süreçte çalıştırır; çıkış kodunu (zaman aşımında None) döndürür."""
    env = {**os.environ, "PYTHONUNBUFFERED": "1",
           "MALLOC_ARENA_MAX": "2",                       # iş parçacığı başına bellek havuzu şişmesin
           "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
    proc = await asyncio.create_subprocess_exec(sys.executable, LAYER_WORKER, *args, env=env)
    try:
        return await asyncio.wait_for(proc.wait(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    except asyncio.CancelledError:          # sunucu kapanıyor: işleyiciyi de kapat
        proc.kill()
        raise


async def _layers_loop():
    await asyncio.sleep(20)                 # açılışı yavaşlatmasın
    while True:
        try:
            rc = await _run_layer_worker("--prep", timeout=10 * 60)
            layer_worker_log["prep"] = {"rc": rc, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            for key in grid_layers.MODELS:
                rc = await _run_layer_worker(key, timeout=LAYER_WORKER_TIMEOUT)
                layer_worker_log[key] = {"rc": rc, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                if rc is None:
                    grid_layers.mark_failed(key, f"işleyici {LAYER_WORKER_TIMEOUT // 60} dakikada bitmedi, durduruldu")
                elif rc < 0:
                    grid_layers.mark_failed(key, f"işleyici sonlandırıldı ({SIGNAL_NAMES.get(-rc, f'sinyal {-rc}')})")
                elif rc != 0:
                    grid_layers.mark_failed(key, f"işleyici hata koduyla bitti ({rc})")
        except asyncio.CancelledError:
            raise
        except Exception as e:              # görev asla durmasın
            print(f"[layers] döngü hatası: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(20 * 60)        # 20 dakikada bir yeni koşu var mı bak


async def _obs_loop():
    await asyncio.sleep(8)
    while True:
        # havalimanları (METAR) ve sinoptik istasyonlar (SYNOP) birbirinden bağımsız: biri düşerse diğeri sürer
        for name, job in (("METAR", observations.fetch_latest), ("SYNOP", synop.fetch)):
            try:
                await asyncio.to_thread(job)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[obs] {name} verisi alınamadı: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(10 * 60)


app = FastAPI(title="Meteoroloji Dashboard API", lifespan=lifespan)

# Büyük JSON cevaplarını (hourly, content) sıkıştırır
app.add_middleware(GZipMiddleware, minimum_size=1000)

# Static dosyalar (HTML, js, css)
app.mount("/static", StaticFiles(directory="static"), name="static")

# Uzman notlarına eklenen resimler (kalıcı diskten servis edilir)
app.mount("/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")

# NOT: CORS middleware kaldırıldı. Frontend'i FastAPI'nin kendisi servis
# ettiği için (aynı origin) CORS'a gerek yok. Ayrı bir dev server (Vite vb.)
# kullanacaksan CORSMiddleware'i geri ekle.


# -------------------- HELPERS --------------------
async def get_open_meteo(lat: float, lon: float) -> dict:
    """Open-Meteo ham cevabını tek anahtarla cache'ler.

    /latest ve /hourly aynı ham veriyi paylaşır -> API çağrısı yarıya iner.
    """
    key = ("open-meteo", round(lat, 4), round(lon, 4))
    if key in cache:
        return cache[key]

    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,relative_humidity_2m,pressure_msl,wind_speed_10m,wind_direction_10m",
        "hourly": "temperature_2m,relative_humidity_2m,pressure_msl,wind_speed_10m",
        "timezone": "auto",
    }
    try:
        r = await app.state.http.get(OPEN_METEO_URL, params=params)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Open-Meteo erişilemedi: {e}")

    data = r.json()
    cache[key] = data
    # Taze veri geldi -> arşive işle
    archive_snapshot(lat, lon, data.get("current", {}) or {})
    return data


async def fetch_place_name(lat: float, lon: float) -> dict:
    params = {
        "format": "jsonv2",
        "lat": lat,
        "lon": lon,
        "zoom": 16,          # mahalle/köy düzeyi
        "addressdetails": 1,
    }
    try:
        r = await app.state.http.get(NOMINATIM_REVERSE_URL, params=params)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Nominatim erişilemedi: {e}")

    j = r.json()
    addr = j.get("address", {}) or {}
    city = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("municipality")
    district = addr.get("suburb") or addr.get("city_district") or addr.get("district")

    # Türkiye: il "province", ilçe çoğunlukla "town" (bazen county/city_district), mahalle/köy
    il = addr.get("province") or addr.get("state") or addr.get("city")
    ilce = (addr.get("town") or addr.get("county") or addr.get("city_district") or addr.get("district")
            or addr.get("municipality") or (addr.get("city") if addr.get("city") != il else None))
    yer = (addr.get("neighbourhood") or addr.get("quarter") or addr.get("suburb") or addr.get("village")
           or addr.get("hamlet") or addr.get("isolated_dwelling"))

    return {
        "display_name": j.get("display_name"),
        "city": city,
        "district": district,
        "state": addr.get("state"),
        "country": addr.get("country"),
        "yer": yer,
        "ilce": ilce,
        "il": il,
    }


# -------------------- ADMIN AUTH --------------------
class LoginPayload(BaseModel):
    password: str


class NotePayload(BaseModel):
    title: str
    body: str
    image_url: str | None = None
    body_html: str | None = None
    pdf_url: str | None = None
    drawing_json: str | None = None


class StadiumPayload(BaseModel):
    name: str
    city: str | None = None
    lat: float
    lon: float


class MapOverridePayload(BaseModel):
    kind: str
    day: str
    il: str
    values: dict[str, float | None] = {}     # ilçe adı -> değer; None/boş = elle girilen değeri sil
    hours: float | None = None               # geçerlilik süresi (saat); None = silinene kadar


class TablePayload(BaseModel):
    headers: list[str] = []
    rows: list[list[str]] = []


def check_admin(authorization: str | None = Header(default=None)):
    """Yazma uçlarını korur. 'Authorization: Bearer <ADMIN_PASSWORD>' bekler."""
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=500, detail="Sunucuda ADMIN_PASSWORD ayarlanmamış")
    if authorization != f"Bearer {ADMIN_PASSWORD}":
        raise HTTPException(status_code=401, detail="Yetkisiz")


# -------------------- ROUTES --------------------
@app.get("/health")
def health():
    return {"ok": True, "service": "meteo-site"}


# --- Sayfalar ---
# Her sekme ve Danışmanlık paneli kendi adresinden açılır (örn. /hava-durumu,
# /danismanlik/findik). Adresler, başlıklar ve açıklamalar seo_pages.py'de.
def _page_endpoint(route):
    def endpoint():
        return HTMLResponse(seo_pages.render_page(route))
    return endpoint


for _route in seo_pages.SEO_ROUTES:
    app.add_api_route(
        _route["path"], _page_endpoint(_route), methods=["GET"],
        include_in_schema=False, response_class=HTMLResponse,
    )


# --- İl / ilçe hava durumu sayfaları: /hava-durumu/ankara, /hava-durumu/ankara/kecioren ---
async def _place_page(il_slug: str, ilce_slug: str | None):
    found = place_pages.lookup(il_slug, ilce_slug)
    if not found:
        return HTMLResponse(seo_pages.render_page(seo_pages.ROUTE_BY_PATH["/"]).replace(
            "<title>", "<title>Sayfa bulunamadı – ", 1), status_code=404)
    il, d = found
    path = place_pages.path_for(il, d)
    if path != (f"/hava-durumu/{il_slug}" + (f"/{ilce_slug}" if ilce_slug else "")):
        return RedirectResponse(path, status_code=301)          # büyük harf / Türkçe karakterli adres
    info = place_pages.page_info(il, d)
    dl = await place_pages.daily_forecast(getattr(app.state, "http", None), info["lat"], info["lon"])
    extra = {"h1": info["h1"], "sub": info["sub"], "section": place_pages.section_html(il, d, info, dl),
             "head": place_pages.head_html(il, d, info)}
    return HTMLResponse(seo_pages.render_page({"path": path, "title": info["title"], "desc": info["desc"]}, extra))


@app.get("/hava-durumu/{il}", include_in_schema=False, response_class=HTMLResponse)
async def place_il(il: str):
    return await _place_page(il, None)


@app.get("/hava-durumu/{il}/{ilce}", include_in_schema=False, response_class=HTMLResponse)
async def place_ilce(il: str, ilce: str):
    return await _place_page(il, ilce)


# --- Yol hava durumu: rota + örnek noktalar (hava tarayıcıda Open-Meteo'dan) ---
def _latlon(v: str):
    try:
        la, lo = (float(x) for x in v.split(","))
    except ValueError:
        raise HTTPException(status_code=400, detail="Konum 'enlem,boylam' biçiminde olmalı.")
    if not (-90 <= la <= 90 and -180 <= lo <= 180):
        raise HTTPException(status_code=400, detail="Geçersiz konum.")
    return la, lo


@app.get("/route", include_in_schema=False)
async def road_route(a: str, b: str):
    pa, pb = _latlon(a), _latlon(b)
    if road.haversine_km(pa, pb) > 3000:
        raise HTTPException(status_code=400, detail="Rota en fazla 3000 km olabilir.")
    try:
        out = await road.route(app.state.http, pa, pb)
    except road.RouteError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Rota sunucusuna ulaşılamadı.")
    return JSONResponse(out, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/yerler.json", include_in_schema=False)
def road_places():
    return JSONResponse(road.place_list(), headers={"Cache-Control": "public, max-age=86400"})


# --- Arama motorları için robots.txt ve sitemap.xml ---
@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    return PlainTextResponse(seo_pages.robots_txt())


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    return Response(content=seo_pages.sitemap_xml(), media_type="application/xml")


# --- Model haritası (ECMWF, GFS, ICON açık verileri) ---
@app.get("/layers/models", include_in_schema=False)
def layers_models():
    return JSONResponse(grid_layers.models_summary(), headers={"Cache-Control": "public, max-age=300"})


@app.get("/layers/meta", include_in_schema=False)
def layers_meta(model: str = "ecmwf"):
    if model not in grid_layers.MODELS:
        raise HTTPException(status_code=404)
    meta = grid_layers.latest_meta(model)
    if not meta:
        raise HTTPException(status_code=503, detail="Model haritası verisi hazırlanıyor, birkaç dakika sonra tekrar deneyin.")
    return JSONResponse(meta, headers={"Cache-Control": "public, max-age=300"})


@app.get("/layers/status", include_in_schema=False)
def layers_status():
    out = {k: {**grid_layers.read_status(k), "latest_run": (grid_layers.latest_meta(k) or {}).get("run_id"),
               "worker": layer_worker_log.get(k)}
           for k in grid_layers.MODELS}
    out["_prep"] = layer_worker_log.get("prep")
    return out


@app.get("/layers/{model}/{rid}/{var}.bin", include_in_schema=False)
def layers_bin(model: str, rid: str, var: str):
    if model not in grid_layers.MODELS or not (rid.isdigit() and len(rid) == 10) or var not in grid_layers.VARS:
        raise HTTPException(status_code=404)
    path = os.path.join(grid_layers.model_dir(model), rid, f"{var}.bin")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404)
    # Bir koşunun dosyası hiç değişmez: tarayıcı uzun süre önbellekleyebilir
    return FileResponse(path, media_type="application/octet-stream",
                        headers={"Cache-Control": "public, max-age=604800, immutable"})


# --- Model doğruluk karnesi (METAR ile karşılaştırma) ---
@app.get("/verification/scores", include_in_schema=False)
def verification_scores(days: int = Query(7, ge=1, le=30)):
    return JSONResponse(verification.scores(days), headers={"Cache-Control": "public, max-age=600"})


# --- Canlı gözlem haritası: istasyon ölçümleri ve uydu katman zamanları ---
@app.get("/obs/latest", include_in_schema=False)
def obs_latest():
    return JSONResponse(observations.latest(), headers={"Cache-Control": "public, max-age=120"})


@app.get("/obs/station/{icao}", include_in_schema=False)
def obs_station(icao: str, hours: int = Query(72, ge=6, le=96)):
    sid = icao.upper()          # havalimanı ICAO kodu ya da 5 haneli WMO sinoptik istasyon numarası
    if not ((len(sid) == 4 and sid.isalnum()) or (len(sid) == 5 and sid.isdigit())):
        raise HTTPException(status_code=404)
    data = observations.series(sid, hours=hours)
    if data is None:
        raise HTTPException(status_code=404, detail="İstasyon bulunamadı")
    return JSONResponse(data, headers={"Cache-Control": "public, max-age=120"})


_wis2_probe_cache: dict = {}


@app.get("/obs/wis2-probe", include_in_schema=False)
async def obs_wis2_probe():
    """Türkiye'nin saatlik SYNOP raporları WIS2 küresel önbelleğinde var mı (tek seferlik kontrol)."""
    import time as _t
    import wis2_probe
    hit = _wis2_probe_cache.get("v")
    if hit and _t.time() - hit[0] < 600:
        return JSONResponse(hit[1])
    try:
        res = await asyncio.to_thread(wis2_probe.probe)
    except Exception as e:
        res = {"error": f"{type(e).__name__}: {e}"}
    _wis2_probe_cache["v"] = (_t.time(), res)
    return JSONResponse(res)


@app.get("/obs/sat-times", include_in_schema=False)
def obs_sat_times():
    return JSONResponse(observations.sat_times(), headers={"Cache-Control": "public, max-age=120"})


# --- Telefona uygulama olarak yükleme (PWA) ---
@app.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest():
    return FileResponse("static/manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    # Kök adresten servis edilir ki tüm siteyi kapsasın; tarayıcı yeni
    # sürümü hemen alsın diye önbelleklenmez.
    return FileResponse("static/sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/latest")
async def latest(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)):
    data = await get_open_meteo(lat, lon)
    c = data.get("current", {}) or {}
    return {
        "location": {"lat": lat, "lon": lon, "timezone": data.get("timezone")},
        "current": {
            "time": c.get("time"),
            "temperature_c": c.get("temperature_2m"),
            "humidity_pct": c.get("relative_humidity_2m"),
            "pressure_hpa": c.get("pressure_msl"),
            "wind_speed_ms": c.get("wind_speed_10m"),
            "wind_dir_deg": c.get("wind_direction_10m"),
        },
    }


@app.get("/hourly")
async def hourly(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)):
    data = await get_open_meteo(lat, lon)
    h = data.get("hourly", {}) or {}
    return {
        "location": {"lat": lat, "lon": lon, "timezone": data.get("timezone")},
        "hourly": {
            "time": h.get("time", []),
            "temperature_c": h.get("temperature_2m", []),
            "humidity_pct": h.get("relative_humidity_2m", []),
            "pressure_hpa": h.get("pressure_msl", []),
            "wind_speed_ms": h.get("wind_speed_10m", []),
        },
    }


# -------------------- TÜRKİYE UYARI HARİTASI --------------------
# 81 ilin merkez koordinatı static/tr-iller.json içinde (haritadaki sınırlarla
# aynı dosya). Tek bir Open-Meteo çoklu-konum çağrısıyla 7 günlük veri alınır,
# 1 saat cache'lenir: kaç kişi haritayı açarsa açsın saatte en fazla 1 çağrı.
# Eşik/uyarı hesabı frontend'de (ALERT_DEFS) — burada sadece veri toplanır;
# böylece "konum bazlı" sekme ile "harita" sekmesi aynı kuralları kullanır.
ALERTS_TTL_SECONDS = 3600
alerts_cache = TTLCache(maxsize=2, ttl=ALERTS_TTL_SECONDS)
PROVINCES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "tr-iller.json")
_provinces_cache: list[dict] | None = None


# Tüm değişkenler ECMWF; ECMWF'de değer yoksa (ör. bazı UV/görüş/hamle günleri) ICON ile doldurulur. Ortalama için mode='mean'
FORECAST_MODELS = ["ecmwf_ifs025", "icon_seamless"]
MODELS_PARAM = ",".join(FORECAST_MODELS)
FIRST_VARS = {"precipitation_sum", "snowfall_sum", "weather_code", "wind_direction_10m_dominant", "uv_index_max"}


def _series_for(block: dict, var: str) -> list[list]:
    arrs = [block.get(f"{var}_{mname}") for mname in FORECAST_MODELS]
    arrs = [a for a in arrs if a]
    if not arrs and block.get(var):
        arrs = [block[var]]
    return arrs


def om_series(block: dict, var: str, mode: str | None = None) -> list:
    """Open-Meteo çoklu-model yanıtından tek seri üretir. mode: 'first' (ECMWF öncelikli) ya da 'mean'."""
    mode = mode or "first"
    arrs = _series_for(block, var)
    if not arrs:
        return []
    n = max(len(a) for a in arrs)
    out = []
    for i in range(n):
        vals = [a[i] for a in arrs if i < len(a) and a[i] is not None]
        if not vals:
            out.append(None)
        elif mode == "first":
            out.append(vals[0])
        else:
            out.append(round(sum(vals) / len(vals), 2))
    return out

ALERT_DAILY_VARS = (
    "weather_code,temperature_2m_max,temperature_2m_min,"
    "apparent_temperature_max,apparent_temperature_min,precipitation_sum,"
    "wind_speed_10m_max,wind_gusts_10m_max,uv_index_max,wind_direction_10m_dominant,snowfall_sum"
)


def load_provinces() -> list[dict]:
    global _provinces_cache
    if _provinces_cache is None:
        with open(PROVINCES_FILE, encoding="utf-8") as f:
            gj = json.load(f)
        _provinces_cache = [
            {"n": ft["properties"]["n"], "name": ft["properties"]["name"],
             "lat": ft["properties"]["lat"], "lon": ft["properties"]["lon"]}
            for ft in gj["features"]
        ]
    return _provinces_cache


def daily_min_from_hourly(hourly_times: list, values: list, day_list: list) -> list:
    """Saatlik diziyi gün gün gruplayıp günlük minimum çıkarır (None'ları atlar)."""
    per_day: dict[str, list[float]] = {}
    for t, v in zip(hourly_times or [], values or []):
        if v is not None:
            per_day.setdefault(t[:10], []).append(v)
    return [min(per_day[d]) if per_day.get(d) else None for d in day_list]


ALERTS_DISK = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "alerts_last.json")


def _save_alerts_disk(res: dict) -> None:
    try:
        with open(ALERTS_DISK, "w", encoding="utf-8") as f:
            json.dump(res, f)
    except OSError:
        pass


def _load_alerts_disk():
    try:
        with open(ALERTS_DISK, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


@app.get("/alerts/turkey")
async def alerts_turkey():
    """81 il için 7 günlük uyarı girdileri (günlük değerler + günlük min nem/görüş)."""
    key = ("alerts_turkey",)
    if key in alerts_cache:
        return alerts_cache[key]

    async with app.state.alerts_lock:
        if key in alerts_cache:          # kilidi beklerken başkası doldurmuş olabilir
            return alerts_cache[key]
        try:
            provinces = load_provinces()
        except (OSError, ValueError, KeyError) as e:
            raise HTTPException(status_code=503, detail=f"İl listesi okunamadı: {e}")

        base = {
            "timezone": "auto",
            "wind_speed_unit": "ms",
            "forecast_days": 7,
            "daily": ALERT_DAILY_VARS,
            "hourly": "relative_humidity_2m,visibility",
            "models": MODELS_PARAM,
        }
        api_key = os.environ.get("OPEN_METEO_API_KEY")
        url = "https://customer-api.open-meteo.com/v1/forecast" if api_key else OPEN_METEO_URL
        if api_key:
            base["apikey"] = api_key
        data = []
        try:
            # 81 ili tek istekte değil 3 parça halinde iste; geçici hatalarda (429/5xx) tekrar dene
            for i in range(0, len(provinces), 27):
                chunk = provinces[i:i + 27]
                params = dict(base,
                              latitude=",".join(str(p["lat"]) for p in chunk),
                              longitude=",".join(str(p["lon"]) for p in chunk))
                part = None
                for attempt in range(3):
                    r = await app.state.http.get(url, params=params, timeout=40)
                    if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(3 * (attempt + 1))
                        continue
                    r.raise_for_status()
                    part = r.json()
                    break
                if isinstance(part, dict):
                    part = [part]
                if not part or len(part) != len(chunk):
                    raise ValueError(f"{len(chunk)} il bekleniyordu, {len(part or [])} sonuç geldi")
                data.extend(part)
        except (httpx.HTTPError, ValueError) as e:
            last = app.state.alerts_last or _load_alerts_disk()
            if last:    # bayat veri hiç yoktan iyidir
                return {**last, "stale": True}
            raise HTTPException(status_code=502, detail=f"Open-Meteo erişilemedi: {e}")

        out = []
        for prov, d in zip(provinces, data):
            daily = d.get("daily", {}) or {}
            hourly = d.get("hourly", {}) or {}
            days = daily.get("time", [])
            item = {"n": prov["n"], "name": prov["name"], "lat": prov["lat"], "lon": prov["lon"]}
            for k in ALERT_DAILY_VARS.split(","):
                item[k] = om_series(daily, k)
            item["hum_min"] = daily_min_from_hourly(hourly.get("time"), om_series(hourly, "relative_humidity_2m", "first"), days)
            item["vis_min"] = daily_min_from_hourly(hourly.get("time"), om_series(hourly, "visibility", "first"), days)
            out.append(item)

        result = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "days": (data[0].get("daily", {}) or {}).get("time", []),
            "provinces": out,
            "stale": False,
        }
        alerts_cache[key] = result
        app.state.alerts_last = result
        _save_alerts_disk(result)
        return result


# ---------------------------------------------------------------------------
# Oklu rüzgâr haritası: Türkiye ve çevresi için sık nokta ızgarası (günlük 10 m rüzgâr, 7 gün)
# ---------------------------------------------------------------------------
MAPS_LAT0, MAPS_LAT1, MAPS_LON0, MAPS_LON1, MAPS_STEP = 35.5, 42.5, 25.5, 45.0, 0.5
MAPS_TTL_SECONDS = 3 * 3600
maps_cache = TTLCache(maxsize=2, ttl=MAPS_TTL_SECONDS)
_maps_lock = asyncio.Lock()
_maps_last = None
MAPS_DISK = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "maps_last.json")


@app.get("/maps/grid")
async def maps_grid():
    """Rüzgâr haritası için ızgara verisi (günlük en yüksek 10 m rüzgâr, hamle, baskın yön; 7 gün). 1 saat önbelleklenir."""
    global _maps_last
    key = ("maps_grid",)
    if key in maps_cache:
        return maps_cache[key]
    async with _maps_lock:
        if key in maps_cache:
            return maps_cache[key]
        ny = int(round((MAPS_LAT1 - MAPS_LAT0) / MAPS_STEP)) + 1
        nx = int(round((MAPS_LON1 - MAPS_LON0) / MAPS_STEP)) + 1
        pts = [(round(MAPS_LAT0 + j * MAPS_STEP, 4), round(MAPS_LON0 + i * MAPS_STEP, 4))
               for j in range(ny) for i in range(nx)]
        api_key = os.environ.get("OPEN_METEO_API_KEY")
        url = "https://customer-api.open-meteo.com/v1/forecast" if api_key else OPEN_METEO_URL
        base = {
            "daily": "wind_speed_10m_max,wind_gusts_10m_max,wind_direction_10m_dominant",
            "wind_speed_unit": "kmh",
            "forecast_days": 7,
            "timezone": "Europe/Istanbul",
            "models": MODELS_PARAM,
        }
        if api_key:
            base["apikey"] = api_key
        wind, gust, wdir = [], [], []
        days = []
        try:
            for i in range(0, len(pts), 50):
                chunk = pts[i:i + 50]
                params = dict(base,
                              latitude=",".join(str(p[0]) for p in chunk),
                              longitude=",".join(str(p[1]) for p in chunk))
                part = None
                for attempt in range(4):
                    r = await app.state.http.get(url, params=params, timeout=40)
                    if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                        await asyncio.sleep(4 * (attempt + 1))
                        continue
                    r.raise_for_status()
                    part = r.json()
                    break
                if isinstance(part, dict):
                    part = [part]
                if not part or len(part) != len(chunk):
                    raise ValueError(f"{len(chunk)} nokta bekleniyordu, {len(part or [])} geldi")
                for d in part:
                    dl = d.get("daily", {}) or {}
                    if not days and dl.get("time"):
                        days = dl["time"]
                    wind.append([None if v is None else round(v) for v in om_series(dl, "wind_speed_10m_max")])
                    gust.append([None if v is None else round(v) for v in om_series(dl, "wind_gusts_10m_max")])
                    wdir.append([None if v is None else round(v) for v in om_series(dl, "wind_direction_10m_dominant")])
                await asyncio.sleep(1.2)      # ücretsiz kota için nazik ol
        except (httpx.HTTPError, ValueError) as e:
            last = _maps_last
            if not last:
                try:
                    with open(MAPS_DISK, encoding="utf-8") as f:
                        last = json.load(f)
                except (OSError, ValueError):
                    last = None
            if last:
                return {**last, "stale": True}
            raise HTTPException(status_code=502, detail=f"Open-Meteo erişilemedi: {e}")

        result = {
            "generated_at": datetime.now(timezone.utc).isoformat(), "days": days,
            "lat0": MAPS_LAT0, "lon0": MAPS_LON0, "step": MAPS_STEP, "ny": ny, "nx": nx,
            "wind": wind, "gust": gust, "dir": wdir, "stale": False,
        }
        maps_cache[key] = result
        _maps_last = result
        try:
            with open(MAPS_DISK, "w", encoding="utf-8") as f:
                json.dump(result, f)
        except OSError:
            pass
        return result


# ---------------------------------------------------------------------------
# İlçe bazlı yağış haritası: 973 ilçenin merkez noktası için günlük toplam yağış (7 gün).
# Çok nokta içerdiği için 6 saat önbelleklenir; süresi dolunca eski veri hemen verilir, yenisi arka planda çekilir.
# ---------------------------------------------------------------------------
RAIN_TTL_SECONDS = 6 * 3600
RAIN_DISK = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "rain_ilce_last.json")
ILCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "tr-ilceler.json")
_rain = {"data": None, "ts": 0.0, "task": None, "done": 0, "total": 0, "fails": 0, "error": None}


def _rain_load_disk():
    try:
        with open(RAIN_DISK, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


async def _rain_refresh():
    """973 noktayı Open-Meteo'nun ücretsiz dakikalık kotasını (600 nokta/dk) aşmayacak hızda çeker (~2 dk)."""
    with open(ILCE_FILE, encoding="utf-8") as f:
        feats = json.load(f)["features"]
    pts = [(ft["properties"]["lat"], ft["properties"]["lon"]) for ft in feats]
    api_key = os.environ.get("OPEN_METEO_API_KEY")
    url = "https://customer-api.open-meteo.com/v1/forecast" if api_key else OPEN_METEO_URL
    pause = 0.5 if api_key else 5.5
    base = {"daily": "precipitation_sum", "forecast_days": 7, "timezone": "Europe/Istanbul"}
    if api_key:
        base["apikey"] = api_key
    rain, days = [], []
    _rain["done"], _rain["total"] = 0, len(pts)
    for i in range(0, len(pts), 50):
        chunk = pts[i:i + 50]
        params = dict(base, latitude=",".join(str(p[0]) for p in chunk), longitude=",".join(str(p[1]) for p in chunk))
        part = None
        for attempt in range(6):
            r = await app.state.http.get(url, params=params, timeout=40)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 5:
                await asyncio.sleep(25 if r.status_code == 429 else 5 * (attempt + 1))
                continue
            r.raise_for_status()
            part = r.json()
            break
        if isinstance(part, dict):
            part = [part]
        if not part or len(part) != len(chunk):
            raise ValueError(f"{len(chunk)} nokta bekleniyordu, {len(part or [])} geldi")
        for d in part:
            dl = d.get("daily", {}) or {}
            if not days and dl.get("time"):
                days = dl["time"]
            rain.append([None if v is None else round(v, 1) for v in dl.get("precipitation_sum", [])])
        _rain["done"] = len(rain)
        await asyncio.sleep(pause)
    res = {"generated_at": datetime.now(timezone.utc).isoformat(), "days": days, "n": len(rain), "rain": rain, "stale": False}
    _rain["data"], _rain["ts"], _rain["fails"], _rain["error"] = res, datetime.now(timezone.utc).timestamp(), 0, None
    try:
        with open(RAIN_DISK, "w", encoding="utf-8") as f:
            json.dump(res, f)
    except OSError:
        pass
    return res


async def _rain_bg():
    try:
        await _rain_refresh()
    except Exception as e:       # başarısızsa eski veri (varsa) kalır; hata sayacı arayüze bildirilir
        _rain["fails"] += 1
        _rain["error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        _rain["task"] = None


@app.get("/maps/rain")
async def maps_rain():
    """İlçe bazlı günlük yağış (7 gün); sırası static/tr-ilceler.json özellik sırasıyla aynıdır.
    Veri yokken hemen 202 {status:'pending', done, total} döner ve çekim arka planda sürer (arayüz yoklar)."""
    now = datetime.now(timezone.utc).timestamp()
    if _rain["data"] is None:
        _rain["data"] = _rain_load_disk()
        if _rain["data"]:
            _rain["ts"] = 0.0          # diskten gelen veri bayat sayılır, yenilenir
    if _rain["data"] and now - _rain["ts"] < RAIN_TTL_SECONDS:
        return _rain["data"]
    if _rain["task"] is None:
        _rain["task"] = asyncio.create_task(_rain_bg())
    if _rain["data"]:                  # bayat veriyi hemen ver, yenisi arka planda çekilir
        return {**_rain["data"], "stale": True}
    return JSONResponse(status_code=202, content={"status": "pending", "done": _rain["done"], "total": _rain["total"],
                                                  "fails": _rain["fails"], "error": _rain["error"]})


@app.get("/place")
async def place(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)):
    key = ("place", round(lat, 4), round(lon, 4))
    if key in cache:
        return cache[key]

    result = await fetch_place_name(lat, lon)
    cache[key] = result
    return result


# -------------------- ARCHIVE --------------------
@app.get("/archive")
def archive(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    days: int = Query(7, ge=1, le=365),
):
    """Bir konumun arşivlenmiş geçmiş kayıtları (son N gün)."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT recorded_at, temperature_c, humidity_pct,
                  pressure_hpa, wind_speed_ms, wind_dir_deg
           FROM weather_archive
           WHERE lat = ? AND lon = ?
             AND recorded_at >= datetime('now', ?)
           ORDER BY recorded_at""",
        (round(lat, 4), round(lon, 4), f"-{days} days"),
    ).fetchall()
    con.close()
    return {
        "location": {"lat": lat, "lon": lon},
        "days": days,
        "count": len(rows),
        "records": [dict(r) for r in rows],
    }


@app.get("/archive/locations")
def archive_locations():
    """Arşivde kaydı bulunan konumlar ve kayıt sayıları."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT lat, lon, COUNT(*) AS records,
                  MIN(recorded_at) AS first_record,
                  MAX(recorded_at) AS last_record
           FROM weather_archive
           GROUP BY lat, lon
           ORDER BY records DESC"""
    ).fetchall()
    con.close()
    return {"locations": [dict(r) for r in rows]}


# -------------------- ADMIN PANELİ (Uzman Notu) --------------------
@app.post("/admin/login")
def admin_login(payload: LoginPayload):
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=500, detail="Sunucuda ADMIN_PASSWORD ayarlanmamış")
    if payload.password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Hatalı şifre")
    # Basit model: şifrenin kendisi, sonraki isteklerde token gibi kullanılır.
    return {"ok": True, "token": ADMIN_PASSWORD}


def check_drawing(raw: str | None) -> str | None:
    """Çizim verisi geçerli bir JSON ve makul boyutta olmalı."""
    if not raw:
        return None
    if len(raw) > MAX_DRAWING_JSON_CHARS:
        raise HTTPException(status_code=400, detail="Çizim verisi çok büyük")
    try:
        json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Çizim verisi geçersiz")
    return raw


@app.get("/notes")
def get_notes():
    """Herkese açık: yayınlanmış uzman değerlendirme notları, en yeni önce."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT id, title, body, created_at, image_url, body_html, pdf_url,
                  (drawing_json IS NOT NULL) AS has_drawing
           FROM expert_notes ORDER BY created_at DESC"""
    ).fetchall()
    con.close()
    return {"notes": [dict(r) for r in rows]}


@app.post("/notes")
def add_note(payload: NotePayload, authorization: str | None = Header(default=None)):
    check_admin(authorization)
    title = payload.title.strip()
    body = payload.body.strip()
    if not title or not body:
        raise HTTPException(status_code=400, detail="Başlık ve metin gerekli")
    drawing = check_drawing(payload.drawing_json)
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT INTO expert_notes (title, body, created_at, image_url, body_html, pdf_url, drawing_json) VALUES (?,?,?,?,?,?,?)",
        (title, body, datetime.now(timezone.utc).isoformat(), payload.image_url, payload.body_html, payload.pdf_url, drawing),
    )
    con.commit()
    con.close()
    return {"ok": True}


@app.get("/admin/notes/{note_id}")
def get_note_for_edit(note_id: int, authorization: str | None = Header(default=None)):
    """Yönetici: düzenleme için notun tamamı (çizim verisi dahil)."""
    check_admin(authorization)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute(
        "SELECT id, title, body, created_at, image_url, body_html, pdf_url, drawing_json FROM expert_notes WHERE id=?",
        (note_id,),
    ).fetchone()
    con.close()
    if not row:
        raise HTTPException(status_code=404, detail="Not bulunamadı")
    return dict(row)


@app.put("/notes/{note_id}")
def update_note(note_id: int, payload: NotePayload, authorization: str | None = Header(default=None)):
    """Yayınlanmış notu günceller (tarihi korunur). Gönderilen alanlar notun yeni hali olur."""
    check_admin(authorization)
    title = payload.title.strip()
    body = payload.body.strip()
    if not title or not body:
        raise HTTPException(status_code=400, detail="Başlık ve metin gerekli")
    drawing = check_drawing(payload.drawing_json)
    con = sqlite3.connect(DB_PATH)
    cur = con.execute(
        "UPDATE expert_notes SET title=?, body=?, image_url=?, body_html=?, pdf_url=?, drawing_json=? WHERE id=?",
        (title, body, payload.image_url, payload.body_html, payload.pdf_url, drawing, note_id),
    )
    con.commit()
    con.close()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Not bulunamadı")
    return {"ok": True}


@app.delete("/notes/{note_id}")
def delete_note(note_id: int, authorization: str | None = Header(default=None)):
    check_admin(authorization)
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM expert_notes WHERE id=?", (note_id,))
    con.commit()
    con.close()
    return {"ok": True}


@app.post("/admin/upload-image")
async def upload_image(file: UploadFile = File(...), authorization: str | None = Header(default=None)):
    """Uzman notlarına eklenecek resmi kalıcı diske kaydeder, erişim adresini döner."""
    check_admin(authorization)

    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(status_code=400, detail="Sadece resim dosyaları kabul edilir (jpeg, png, webp, gif)")

    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Dosya çok büyük (üst sınır 12 MB)")

    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}[file.content_type]
    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(UPLOADS_DIR, filename)
    with open(filepath, "wb") as f:
        f.write(data)

    return {"ok": True, "url": f"/uploads/{filename}"}


@app.post("/admin/upload-pdf")
async def upload_pdf(file: UploadFile = File(...), authorization: str | None = Header(default=None)):
    """Uzman notuna eklenecek PDF dosyasını (rapor, döküman vb.) kalıcı diske kaydeder, erişim adresini döner."""
    check_admin(authorization)

    is_pdf = file.content_type == "application/pdf" or (file.filename or "").lower().endswith(".pdf")
    if not is_pdf:
        raise HTTPException(status_code=400, detail="Sadece PDF dosyaları kabul edilir")

    data = await file.read()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=400, detail="Dosya çok büyük (üst sınır 20 MB)")

    filename = f"{uuid.uuid4().hex}.pdf"
    filepath = os.path.join(UPLOADS_DIR, filename)
    with open(filepath, "wb") as f:
        f.write(data)

    return {"ok": True, "url": f"/uploads/{filename}"}


@app.get("/map-overrides")
def get_map_overrides():
    """Herkese açık: yöneticinin elle girdiği ilçe değerleri (süresi dolanlar hariç)."""
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT kind, day, il, ilce, value, updated_at, expires_at FROM map_overrides "
        "WHERE day >= ? AND (expires_at IS NULL OR expires_at > ?)", (since, now.isoformat())).fetchall()
    con.close()
    return {"items": [{"kind": k, "day": d, "il": il, "ilce": ic, "value": v, "updated_at": u, "expires_at": e}
                      for k, d, il, ic, v, u, e in rows]}


@app.post("/admin/map-overrides")
def save_map_overrides(payload: MapOverridePayload, authorization: str | None = Header(default=None)):
    check_admin(authorization)
    if payload.kind not in ("rain", "snow"):
        raise HTTPException(status_code=400, detail="kind rain veya snow olmalı")
    try:
        datetime.strptime(payload.day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="day YYYY-MM-DD olmalı")
    if payload.hours is not None and not (0 < payload.hours <= 24 * 10):
        raise HTTPException(status_code=400, detail="hours 0-240 arası olmalı")
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    expires = (now_dt + timedelta(hours=payload.hours)).isoformat() if payload.hours is not None else None
    con = sqlite3.connect(DB_PATH)
    for ilce, v in payload.values.items():
        if v is None or v < 0 or v > 2000:
            con.execute("DELETE FROM map_overrides WHERE kind=? AND day=? AND il=? AND ilce=?",
                        (payload.kind, payload.day, payload.il, ilce))
        else:
            con.execute(
                """INSERT INTO map_overrides (kind, day, il, ilce, value, updated_at, expires_at) VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(kind, day, il, ilce) DO UPDATE SET value=excluded.value,
                       updated_at=excluded.updated_at, expires_at=excluded.expires_at""",
                (payload.kind, payload.day, payload.il, ilce, float(v), now, expires))
    old = (now_dt - timedelta(days=10)).strftime("%Y-%m-%d")
    con.execute("DELETE FROM map_overrides WHERE day < ? OR (expires_at IS NOT NULL AND expires_at < ?)", (old, now))
    con.commit()
    con.close()
    return {"ok": True}


@app.get("/table")
def get_table():
    """Herkese açık: admin panelinden girilen excel-benzeri tablo."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT data_json, updated_at FROM expert_table WHERE id=1").fetchone()
    con.close()
    if not row:
        return {"headers": [], "rows": [], "updated_at": None}
    data = json.loads(row["data_json"])
    return {"headers": data.get("headers", []), "rows": data.get("rows", []), "updated_at": row["updated_at"]}


@app.post("/table")
def save_table(payload: TablePayload, authorization: str | None = Header(default=None)):
    check_admin(authorization)
    data_json = json.dumps({"headers": payload.headers, "rows": payload.rows}, ensure_ascii=False)
    now = datetime.now(timezone.utc).isoformat()
    con = sqlite3.connect(DB_PATH)
    con.execute(
        """INSERT INTO expert_table (id, data_json, updated_at) VALUES (1, ?, ?)
           ON CONFLICT(id) DO UPDATE SET data_json=excluded.data_json, updated_at=excluded.updated_at""",
        (data_json, now),
    )
    con.commit()
    con.close()
    return {"ok": True}


# -------------------- HAVACILIK (METAR / TAF) --------------------
# FAA Aviation Weather Center'ın ücretsiz, dünya çapında kapsayan API'si.
# Tarayıcıdan doğrudan erişimin (CORS) güvenilir olup olmadığı belirsiz
# olduğu için backend üzerinden geçiriyoruz — böylece garantili çalışır.
AVWX_BASE = "https://aviationweather.gov/api/data"


def _json_list(r) -> list:
    """AWC bazen veri yokken boş (204) yanıt verir; bunu boş liste say."""
    if not r.content:
        return []
    try:
        data = r.json()
    except ValueError:
        return []
    return data if isinstance(data, list) else []


@app.get("/aviation/metar")
async def get_metar(icao: str = Query(..., min_length=3, max_length=4)):
    """Son 3 METAR (en yeni önce). 'metar' alanı geriye dönük uyumluluk için en yenisi."""
    icao = icao.strip().upper()
    key = ("metar", icao)
    if key in cache:
        return cache[key]
    metars: list = []
    try:
        # Önce son 6 saat; seyrek rapor veren havaalanlarında 3'e ulaşılamazsa 24 saate genişlet.
        for hours in (6, 24):
            r = await app.state.http.get(f"{AVWX_BASE}/metar", params={"ids": icao, "format": "json", "hours": hours})
            r.raise_for_status()
            metars = sorted(_json_list(r), key=lambda m: m.get("obsTime") or 0, reverse=True)
            if len(metars) >= 3:
                break
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"METAR alınamadı: {e}")
    metars = metars[:3]
    result = {"icao": icao, "metar": metars[0] if metars else None, "metars": metars}
    cache[key] = result
    return result


async def _fetch_taf(icao: str, date: str | None = None):
    params = {"ids": icao, "format": "json"}
    if date:
        params["date"] = date   # o anda geçerli olan TAF'ı döndürür
    r = await app.state.http.get(f"{AVWX_BASE}/taf", params=params)
    r.raise_for_status()
    data = _json_list(r)
    return data[0] if data else None


@app.get("/aviation/taf")
async def get_taf(icao: str = Query(..., min_length=3, max_length=4)):
    """Son 2 TAF (en yeni önce). 'taf' alanı geriye dönük uyumluluk için en yenisi."""
    icao = icao.strip().upper()
    key = ("taf", icao)
    if key in cache:
        return cache[key]
    try:
        latest = await _fetch_taf(icao)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"TAF alınamadı: {e}")
    tafs = [latest] if latest else []
    if latest and latest.get("issueTime"):
        # Bir önceki TAF: en yeninin yayın saatinden hemen önceki anda geçerli olan TAF.
        # Aynısı dönerse 3'er saat geriye giderek (en çok 3 deneme) öncekini ara.
        try:
            d = datetime.fromisoformat(latest["issueTime"].replace("Z", "+00:00")) - timedelta(minutes=1)
            for _ in range(3):
                prev = await _fetch_taf(icao, d.strftime("%Y-%m-%dT%H:%M:%SZ"))
                if prev and prev.get("issueTime") and prev["issueTime"] < latest["issueTime"]:
                    tafs.append(prev)
                    break
                d -= timedelta(hours=3)
        except (httpx.HTTPError, ValueError):
            pass   # önceki TAF alınamazsa sadece en yenisiyle devam et
    result = {"icao": icao, "taf": tafs[0] if tafs else None, "tafs": tafs}
    cache[key] = result
    return result


# -------------------- İKLİM PROJEKSİYONLARI --------------------
# Open-Meteo Climate API: 1991-2050 günlük model çıktıları. Ham veri büyük
# (3 model x 60 yıl x 365 gün), o yüzden sunucuda yıllık özetlere indirilir
# ve konum (0,1° yuvarlanmış) başına 7 gün önbelleğe alınır.
CLIMATE_MODELS = ["EC_Earth3P_HR", "MRI_AGCM3_2_S", "MPI_ESM1_2_XR"]
climate_cache = TTLCache(maxsize=256, ttl=7 * 24 * 3600)


@app.get("/climate")
async def get_climate(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)):
    key = (round(lat, 1), round(lon, 1))
    if key in climate_cache:
        return climate_cache[key]
    try:
        r = await app.state.http.get(
            "https://climate-api.open-meteo.com/v1/climate",
            params={
                "latitude": key[0], "longitude": key[1],
                "start_date": "1991-01-01", "end_date": "2050-12-31",
                "models": ",".join(CLIMATE_MODELS),
                "daily": "temperature_2m_mean,precipitation_sum",
            },
            timeout=60,
        )
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"İklim verisi alınamadı: {e}")

    daily = data.get("daily") or {}
    times = daily.get("time") or []
    if not times:
        raise HTTPException(status_code=502, detail="İklim verisi boş döndü")
    years = sorted({int(t[:4]) for t in times})
    out = {"lat": key[0], "lon": key[1], "years": years, "models": {}}
    for m in CLIMATE_MODELS:
        t = daily.get(f"temperature_2m_mean_{m}")
        p = daily.get(f"precipitation_sum_{m}")
        if t is None or p is None:
            continue
        acc = {y: {"ts": 0.0, "tn": 0, "ps": 0.0, "ss": 0.0, "sn": 0} for y in years}
        for i, ts in enumerate(times):
            y, mo = int(ts[:4]), int(ts[5:7])
            a = acc[y]
            if t[i] is not None:
                a["ts"] += t[i]; a["tn"] += 1
                if mo in (6, 7, 8):
                    a["ss"] += t[i]; a["sn"] += 1
            if p[i] is not None:
                a["ps"] += p[i]
        out["models"][m] = {
            "temp": [round(acc[y]["ts"] / acc[y]["tn"], 2) if acc[y]["tn"] else None for y in years],
            "summer": [round(acc[y]["ss"] / acc[y]["sn"], 2) if acc[y]["sn"] else None for y in years],
            "precip": [round(acc[y]["ps"]) if acc[y]["tn"] else None for y in years],
        }
    if not out["models"]:
        raise HTTPException(status_code=502, detail="İklim modeli verisi bulunamadı")
    climate_cache[key] = out
    return out


# -------------------- UZAY HAVASI (NOAA SWPC) --------------------
SWPC_BASE = "https://services.swpc.noaa.gov"
space_cache = TTLCache(maxsize=1, ttl=300)


async def _swpc(path: str):
    try:
        r = await app.state.http.get(SWPC_BASE + path, timeout=20)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError):
        return None


@app.get("/space/weather")
async def get_space_weather():
    """NOAA Uzay Havası Tahmin Merkezi: G/S/R ölçekleri, Kp tahmini, güneş rüzgârı, X-ışını akısı."""
    if "d" in space_cache:
        return space_cache["d"]
    scales, kp, wind, mag, xray = await asyncio.gather(
        _swpc("/products/noaa-scales.json"),
        _swpc("/products/noaa-planetary-k-index-forecast.json"),
        _swpc("/products/summary/solar-wind-speed.json"),
        _swpc("/products/summary/solar-wind-mag-field.json"),
        _swpc("/json/goes/primary/xrays-6-hour.json"),
    )
    if all(x is None for x in (scales, kp, wind, mag, xray)):
        raise HTTPException(status_code=502, detail="Uzay havası verisi alınamadı")
    xr = None
    if isinstance(xray, list):
        longs = [x for x in xray if x.get("energy") == "0.1-0.8nm" and x.get("flux") is not None]
        if longs:
            xr = {"flux": longs[-1]["flux"], "time": longs[-1].get("time_tag"), "max6h": max(x["flux"] for x in longs)}
    if isinstance(kp, list):
        kp = kp[:1] + kp[-80:] if len(kp) > 81 else kp   # başlık satırı + son 80 satır
    res = {
        "scales": scales, "kp": kp, "wind": wind, "mag": mag, "xray": xr,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    space_cache["d"] = res
    return res


# -------------------- STADYUMLAR --------------------
@app.get("/stadiums")
def get_stadiums():
    """Herkese açık: Danışmanlık > Stadyum sekmesindeki hazır stadyum listesi."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT id, name, city, lat, lon FROM stadiums ORDER BY name COLLATE NOCASE").fetchall()
    con.close()
    return {"stadiums": [dict(r) for r in rows]}


@app.post("/stadiums")
def add_stadium(payload: StadiumPayload, authorization: str | None = Header(default=None)):
    check_admin(authorization)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Stadyum adı gerekli")
    if not (-90 <= payload.lat <= 90 and -180 <= payload.lon <= 180):
        raise HTTPException(status_code=400, detail="Koordinat geçersiz")
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT INTO stadiums (name, city, lat, lon) VALUES (?,?,?,?)",
        (name[:120], (payload.city or "").strip()[:80] or None, round(payload.lat, 5), round(payload.lon, 5)),
    )
    con.commit()
    con.close()
    return {"ok": True}


@app.delete("/stadiums/{stadium_id}")
def delete_stadium(stadium_id: int, authorization: str | None = Header(default=None)):
    check_admin(authorization)
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM stadiums WHERE id=?", (stadium_id,))
    con.commit()
    con.close()
    return {"ok": True}


# -------------------- CONTENT (Tabs) --------------------
# Statik içerik: her istekte yeniden oluşturmaya ve cache'lemeye gerek yok,
# modül seviyesinde bir kez tanımlanır.
CONTENT = {
    "tabs": [
        {
            "id": "energy",
            "title": "Yenilenebilir Enerji",
            "sections": [
                {
                    "h": "Enerji Sektöründe Hava Tahmininin Önemi",
                    "p": [
                        "Yenilenebilir enerji sektörünün birincil hammaddesi meteorolojik kaynaklardır. Dolayısıyla bu sektör büyük oranda tahmin edilebilir bir özellik taşır. Tahminler alansal, noktasal, saatlik, günlük, haftalık, aylık ve mevsimlik olmak üzere hem zamansal hem alansal olarak farklı şekillerde yapılabilir. Genel hava tahmininin yanında tesisinizin mevcut istasyonu kullanılarak yapılacak değerlendirmelerle en doğru sonuçları sunabiliriz.",
                        "Son yıllarda artan enerji yatırımları üretim planlamasını da gerekli kılmıştır. İleriye yönelik üretilebilecek enerji miktarının birkaç gün öncesinden değerlendirilmesi önem arz eder. Tahmin edilen meteorolojik parametreler, enerji üretim tahmini için birincil parametredir. Yapacağımız tahminlerle hem kârlılığınızı hem üretim verimliliğinizi artırabilirsiniz."
                    ]
                },
                {
                    "h": "Yenilenebilir Enerji Tesisleri için Saha Analizi",
                    "p": [
                        "Deneyimli ekibimizle enerji piyasası yatırımlarınız için kapsamlı saha analizleri yapıyoruz. Enerji piyasası, yenilenebilir enerji, mevzuat, meteorolojik veri analizleri ve sektör hakkında bilmek istediğiniz tüm konularda kapsamlı raporlar hazırlayabiliriz.",
                        "Muhtemel sahalarınız için meteorolojik veri arşivinin temini ve analizi ile hem öngörü yapabilme imkânı hem de risk haritalarınızın oluşturulmasını sağlıyor; kurulum ve işletme aşamalarınızda strateji belirlemenize destek oluyoruz."
                    ]
                },
                {
                    "h": "Sizlere Hangi Meteorolojik Bilgileri Sunuyoruz",
                    "list": [
                        "Bölgenin iklim ve meteoroloji verileri",
                        "Tekerrür haritaları",
                        "Risk haritaları ve bilgileri",
                        "Don / kar örtüsü başlangıç ve bitiş tarihleri, belirli gün tarihleri",
                        "Yağış tür ve şiddeti için uydu ve radar görüntüleri",
                        "Yıldırım, dolu izleme ve muhtemel gelişme sahaları",
                        "Hub yüksekliği ve yer seviyesi için rüzgar, nem, sıcaklık, güneş radyasyonu ve bulutluluk çıktısı",
                        "RES ve GES için tüm parametreleri içeren sayısal model çıktıları",
                        "İlk 48 saat için saatlik hava tahmini",
                        "15 günlük hava tahmini",
                        "Sıcaklık, basınç ve yağış parametreleri için aylık tahmin",
                        "Mevsimsel değerlendirmeler"
                    ]
                },
                {
                    "h": "Danışmanlık",
                    "p": [
                        "Size özel hazırladığımız raporları seçeceğiniz iletişim araçlarıyla (e-posta, SMS, telefon vb.) sunabildiğimiz gibi, istediğiniz zaman ulaşabileceğiniz meteoroloji uzmanlarımızla mevcut durumu birlikte değerlendirebilirsiniz."
                    ]
                }
            ]
        },
        {
            "id": "marine",
            "title": "Denizcilik",
            "sections": [
                {
                    "h": "Denizde Doğru Tahmin, Güvenli Planlama",
                    "p": [
                        "Üç tarafı denizlerle çevrili ülkemizde denizcilik, önemi gün geçtikçe artan bir sektördür ve hava şartlarıyla doğrudan ilişkilidir. Uzun kıyı şeridimiz boyunca uzman tahmincilerimizle 3'er saatlik periyotlarda rüzgar yön ve hızı, dalga yüksekliği ve hava tahmini desteği sunuyoruz.",
                        "Kötü hava şartları planlarınızı tamamen aksatabilir; ancak önceden haberdar olacağınız meteorolojik şartlara göre yapacağınız planlar size kazanç, tasarruf ve daha keyifli bir seyir olarak geri döner."
                    ]
                },
                {
                    "h": "Neden Yüksek Çözünürlüklü Kıyı Tahmini?",
                    "p": [
                        "İnternet taramalarında karşınıza çıkan tahminler genellikle açık deniz tahminleridir ve çok sayıda koy barındıran ülkemiz denizlerini temsil etmeleri güçtür. Kıyılarımızı daha iyi temsil eden, daha yüksek çözünürlüklü modeller çalıştırarak ve bunları tecrübeli tahmincilerle değerlendirerek en doğru raporları hazırlıyoruz.",
                        "Tahminlerimiz içerisinde 10 güne kadar belirli periyotlarla ortalama ve maksimum rüzgar, hadise ve genel hava tahmini; 11-30 gün arasında ise genel meteorolojik durum bilgileri yer alır. Ülkemiz genelindeki marinalar için de detaylı hava tahminleri sunuyoruz."
                    ]
                },
                {
                    "h": "Danışmanlık",
                    "p": [
                        "Size özel hazırladığımız raporları seçeceğiniz iletişim araçlarıyla (e-posta, SMS, telefon vb.) sunabildiğimiz gibi, istediğiniz zaman ulaşabileceğiniz meteoroloji uzmanlarımızla mevcut durumu birlikte değerlendirebilirsiniz. Rüzgar klimatolojisi araştırma çalışmalarımız rüzgar gülü olarak sunulur."
                    ]
                }
            ]
        },
        {
            "id": "construction-info",   # canlı şantiye paneli "construction" ile çakışmasın
            "title": "İnşaat ve Müteahhitlik",
            "sections": [
                {
                    "h": "Şantiyede Her Gün Hava Şartlarına Bağlıdır",
                    "p": [
                        "Meteorolojik şartlar inşaat projelerinin her aşamasında belirleyici rol oynar. Büyük oranda açık havada çalışılan sektörde hem çalışma şartları hem de üretim kalitesi meteorolojik parametrelerden etkilenir. İnşaat sezonunun başlangıç ve bitiş tarihlerinde 1 haftalık bir değişikliğin dahi şantiye maliyetlerine yansıması önemlidir.",
                        "Sağlıklı ve doğru meteorolojik destekle, şantiye başlangıç ve bitiş tarihlerinin yanı sıra inşaat süresi boyunca kazanacağınız zaman sektörde öne geçmenizi sağlar. Bu verimlilik artışı, planlı ve kazançlı işgücü ile işyeri güvenliğinde etkinlik olarak geri döner."
                    ]
                },
                {
                    "h": "Hangi Parametreler, Hangi Vadede?",
                    "p": [
                        "Sıcaklık, yağış, rüzgar tahminleri ve özel projeler için basınç parametresi, projelerinizin sağlıklı devamlılığı ve kârlılığı açısından kritik bilgiler sunar. Bu bilgileri, birlikte belirleyeceğimiz eşik değerlerini de değerlendirerek en fazla fayda sağlayacak formatta ve zamanda kullanımınıza sunuyoruz.",
                        "Çok kısa vadeli tahminlerle gününüzü planlayabilir; kısa, orta ve uzun vadeli tahminlerle aylık iş takviminizi oluşturabilirsiniz. İsteğiniz doğrultusunda hazırlayacağımız geriye dönük klimatolojik çalışmalarla sahalarınızın risk dönemlerini ve önemli meteorolojik sınır değerlerini belirleyebiliriz."
                    ]
                }
            ]
        },
        {
            "id": "agriculture",
            "title": "Tarım",
            "sections": [
                {
                    "h": "Ekimden Hasada, Depodan Pazara",
                    "p": [
                        "Zirai üretim faaliyetleri ister açık alanda ister sera gibi kapalı alanlarda yapılsın hava durumuyla doğrudan ilişkilidir. Tarımsal faaliyetlerin her aşamasını etkileyen meteorolojik parametreler tahmin edilebilir sınıftadır. Bu parametreleri hizmetinize sunarak birkaç gün öncesinden önlem almanızı veya ticari şartlarınızı planlamanızı sağlıyoruz.",
                        "Havanın etkisini ekimden hasada, hatta depolama ve pazarlamaya kadar her alanda görebiliriz. Zirai don, kuraklık, yağış ve sıcaklık gibi parametrelerin tahmini; üretim miktarı ve kalitesi kadar pazar şartlarının nasıl olabileceğine dair de ipuçları verir.",
                        "Seracılık, hayvancılık ve özel üretim çiftlikleriniz için ısıtma-soğutma faaliyetlerinizde kullanılmak üzere hassas noktasal tahminler yaparak diğer üreticilerin önüne geçmenizi sağlayabiliriz."
                    ]
                },
                {
                    "h": "Sunduğumuz Tahmin Ürünleri",
                    "list": [
                        "Günlük, 15 günlük, 3 aylık ve mevsimlik tahminler",
                        "15 günlük tahmin: min/maks sıcaklık, yağış miktarı ve cinsi, rüzgar hızı, nem, zirai don",
                        "3 aylık tahmin: aylık ortalama sıcaklık, toplam yağış ve normallere göre beklenti",
                        "Mevsimlik değerlendirme: sistem konumları ve muhtemel riskler (kuraklık, ani soğuma/ısınma, fazla yağış)",
                        "İlk 10 günlük dönem için kuvvetli hadiselere yönelik risk haritaları",
                        "Tüm il ve ilçe merkezleri ile verilecek koordinatlara göre noktasal tahminler",
                        "Faaliyetiniz özelinde meteorolojik bilgilerin yorumlanması"
                    ]
                },
                {
                    "h": "Danışmanlık",
                    "p": [
                        "Size özel hazırladığımız raporları seçeceğiniz iletişim araçlarıyla (e-posta, SMS, telefon vb.) sunabildiğimiz gibi, istediğiniz zaman ulaşabileceğiniz meteoroloji uzmanlarımızla mevcut durumu birlikte değerlendirebilirsiniz."
                    ]
                }
            ]
        }
    ]
}


@app.get("/content")
def content():
    return CONTENT
