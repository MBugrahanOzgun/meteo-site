"""Canlı gözlem haritası: istasyon ölçümleri (METAR) ve uydu katmanlarının zamanları.

  Ölçümler : aviationweather.gov Data API (NOAA, ücretsiz, anahtarsız). Türkiye
             ızgarasını kapsayan kutu (34–44 K, 24–46 D) tek istekle sorgulanır;
             böylece Türk havalimanlarına ek olarak komşu ülkelerin kıyı ve
             sınır istasyonları da gelir. Raporlar 4 gün saklanır.
  Tahmin   : her istasyon için 4 modelin sıcaklık ve rüzgâr tahmini. Geçmiş
             saatler verification.fc tablosundan (00 UTC koşuları, karne için
             kaydedilen), ileriki saatler diskteki en son koşudan okunur.
  Uydu     : EUMETSAT EUMETView WMS. Görüntü ürünleri EUMETSAT veri
             politikasında "Core" sınıfında: ticari kullanım dahil ücretsiz,
             CC BY 4.0, atıf zorunlu. Sunucu yalnızca katmanların son görüntü
             zamanlarını okur; görüntüleri tarayıcı doğrudan EUMETSAT'tan alır.

Veri verification.db içinde (aynı kalıcı disk) "mst" ve "metar" tablolarında.
"""

import logging
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np

import synop as SY
import verification as V

log = logging.getLogger("observations")

BBOX = (34.0, 24.0, 44.0, 46.0)          # min enlem, min boylam, maks enlem, maks boylam
KEEP_HOURS = 96
FETCH_EVERY = 9 * 60                       # saniye; döngü 10 dakikada bir çağırır
LATEST_MAX_AGE = 3 * 3600                  # haritada gösterilecek en eski rapor
UA = {"User-Agent": "forecaster.com.tr/1.0 (station map)"}

EUMETVIEW_WMS = os.environ.get("EUMETVIEW_WMS", "https://view.eumetsat.int/geoserver/wms")
SAT_LAYERS = ["mtg_fd:rgb_geocolour", "mtg_fd:ir105_hrfi", "msg_fes:h60b", "mtg_fd:li_afa", "msg_fes:rdt"]
SAT_WINDOW = 2 * 3600 + 1800               # son 2,5 saatin zamanları

_lock = threading.Lock()
_state = {"last_fetch": 0.0, "sat": None, "sat_t": 0.0, "runs": {}}


# ================================================================ veritabanı
def _db():
    con = V._db()
    con.executescript("""
        CREATE TABLE IF NOT EXISTS mst(icao TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, elev REAL, country TEXT);
        CREATE TABLE IF NOT EXISTS metar(icao TEXT, t INTEGER, temp REAL, dewp REAL, wdir INTEGER, wspd REAL,
                                         wgst REAL, vis REAL, pres REAL, wx TEXT, cover TEXT, ceil INTEGER,
                                         raw TEXT, PRIMARY KEY(icao, t));
        CREATE INDEX IF NOT EXISTS metar_t ON metar(t);
    """)
    return con


# ================================================================ METAR çözümleme
_COVER_RANK = {"CLR": 0, "SKC": 0, "NSC": 0, "NCD": 0, "CAVOK": 0, "FEW": 1, "SCT": 2, "BKN": 3, "OVC": 4, "OVX": 4, "VV": 4}


def _num(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _vis_km(v):
    """AWC görüşü kara mili verir; "6+" / "10+" ≥ 10 km demektir."""
    if v is None or v == "":
        return None
    s = str(v).strip()
    plus = s.endswith("+")
    x = _num(s.rstrip("+"))
    if x is None:
        return None
    km = x * 1.609344
    return 10.0 if plus or km >= 9.6 else round(km, 1)


def _clouds(m):
    """En kalabalık bulut katmanı ve tavan (BKN/OVC en alçak taban, ft)."""
    best, ceil = None, None
    for c in m.get("clouds") or []:
        cov = (c.get("cover") or "").upper()
        if cov not in _COVER_RANK:
            continue
        if best is None or _COVER_RANK[cov] > _COVER_RANK[best]:
            best = cov
        base = c.get("base")
        if _COVER_RANK[cov] >= 3 and base is not None and (ceil is None or base < ceil):
            ceil = int(base)
    raw = (m.get("rawOb") or "").upper()
    if best is None and ("CAVOK" in raw or " NSC" in raw or " SKC" in raw or " CLR" in raw):
        best = "CAVOK" if "CAVOK" in raw else "NSC"
    return best, ceil


def _country(name: str, icao: str) -> str:
    if icao.startswith("LT"):
        return "TR"
    parts = [p.strip() for p in (name or "").split(",")]
    return parts[-1] if parts and len(parts[-1]) == 2 else ""


def _clean_name(name: str, icao: str) -> str:
    """'Ankara/Esenboga Intl, AN, TR' → 'Ankara/Esenboga Intl'."""
    return (name or icao).split(",")[0].strip() or icao


def parse(items: list) -> tuple[list, list]:
    stations, rows = {}, []
    for m in items or []:
        icao = (m.get("icaoId") or "").upper()
        lat, lon, t = _num(m.get("lat")), _num(m.get("lon")), m.get("obsTime")
        if not re.fullmatch(r"[A-Z0-9]{4}", icao) or lat is None or lon is None or t is None:
            continue
        stations[icao] = (icao, _clean_name(m.get("name"), icao), lat, lon, _num(m.get("elev")),
                          _country(m.get("name"), icao))
        wdir = m.get("wdir")
        wdir = -1 if isinstance(wdir, str) and wdir.upper().startswith("VRB") else (
            None if _num(wdir) is None else int(_num(wdir)))
        kt = lambda v: None if _num(v) is None else round(_num(v) * 1.852, 1)
        pres = _num(m.get("altim"))
        if pres is None or not (850 < pres < 1090):
            pres = _num(m.get("slp"))
        cover, ceil = _clouds(m)
        rows.append((icao, int(t), _num(m.get("temp")), _num(m.get("dewp")), wdir, kt(m.get("wspd")),
                     kt(m.get("wgst")), _vis_km(m.get("visib")), pres, (m.get("wxString") or None),
                     cover, ceil, (m.get("rawOb") or "")[:300]))
    return list(stations.values()), rows


def fetch_latest(now: datetime | None = None, force: bool = False) -> int:
    """Kutudaki son METAR'ları çekip kaydeder (en fazla ~10 dakikada bir)."""
    ts = (now or datetime.now(timezone.utc)).timestamp()
    stamp = os.path.join(V.DATA_DIR, ".obs_last")
    with _lock:
        last = _state["last_fetch"]
        try:
            last = max(last, float(open(stamp).read().strip() or 0))
        except (OSError, ValueError):
            pass
        if not force and 0 <= ts - last < FETCH_EVERY:
            return 0
        _state["last_fetch"] = ts
        try:
            with open(stamp, "w") as fh:
                fh.write(str(ts))
        except OSError:
            pass
    con = _db()
    try:
        empty = con.execute("SELECT 1 FROM metar LIMIT 1").fetchone() is None
        params = {"bbox": ",".join(str(x) for x in BBOX), "format": "json", "hours": 30 if empty else 3}
        with httpx.Client(timeout=40, headers=UA, follow_redirects=True) as client:
            r = client.get(V.AVWX_METAR, params=params)
        if r.status_code == 204 or not r.content:
            return 0
        r.raise_for_status()
        data = r.json()
        st, rows = parse(data if isinstance(data, list) else [])
        con.executemany("INSERT OR REPLACE INTO mst VALUES (?,?,?,?,?,?)", st)
        con.executemany("INSERT OR REPLACE INTO metar VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.execute("DELETE FROM metar WHERE t < ?", (int(ts) - KEEP_HOURS * 3600,))
        con.commit()
        return len(rows)
    finally:
        con.close()


# ================================================================ son durum
def _rh(t, td):
    if t is None or td is None:
        return None
    a, b = 17.625, 243.04
    return int(round(max(1.0, min(100.0, 100 * math.exp(a * td / (b + td) - a * t / (b + t))))))


def latest(now: datetime | None = None) -> dict:
    ts = int((now or datetime.now(timezone.utc)).timestamp())
    con = _db()
    try:
        rows = con.execute("""
            SELECT s.icao, s.name, s.lat, s.lon, s.elev, s.country, m.t, m.temp, m.dewp, m.wdir, m.wspd, m.wgst,
                   m.vis, m.pres, m.wx, m.cover, m.ceil, m.raw
            FROM (SELECT icao, MAX(t) AS mt FROM metar WHERE t >= ? GROUP BY icao) x
            JOIN metar m ON m.icao = x.icao AND m.t = x.mt
            JOIN mst s ON s.icao = m.icao
            ORDER BY s.icao""", (ts - LATEST_MAX_AGE,)).fetchall()
        last = con.execute("SELECT MAX(t) FROM metar").fetchone()[0]
    finally:
        con.close()
    out = []
    for (icao, name, lat, lon, elev, ctry, t, temp, dewp, wdir, wspd, wgst, vis, pres, wx, cover, ceil, raw) in rows:
        out.append({"id": icao, "kind": "metar", "icao": icao, "name": name, "lat": lat, "lon": lon, "elev": elev,
                    "country": ctry, "t": t, "age_min": max(0, (ts - t) // 60), "temp": temp, "dewp": dewp,
                    "rh": _rh(temp, dewp), "wdir": wdir, "wspd": wspd, "wgst": wgst, "vis": vis, "pres": pres,
                    "wx": wx, "cover": cover, "ceil": ceil, "raw": raw,
                    "models": icao in V.STATIONS or _in_grid(lat, lon)})
    syn, syn_last = _synop_latest(ts)
    # Havalimanıyla aynı yerdeki sinoptik istasyon: ayrı işaret yerine yağış bilgisini havalimanına ekle
    for s in out:
        near = _nearest(syn, s["lat"], s["lon"], SYNOP_MERGE_KM)
        if near:
            near["merged"] = s["id"]
            s.update({"synop": near["id"], "p24": near["p24"], "rr": near["rr"], "rr_h": near["rr_h"],
                      "snow": near["snow"], "tmax": near["tmax"], "tmin": near["tmin"], "synop_t": near["t"]})
    syn_only = [x for x in syn if not x.get("merged")]
    return {"generated_at": ts, "last_report": last, "count": len(out), "stations": out,
            "synop": syn_only, "synop_count": len(syn), "synop_last": syn_last,
            "source": "NOAA AviationWeather (METAR) · WMO SYNOP (NOAA/NWS)"}


SYNOP_MERGE_KM = 5.0
SYNOP_MAX_AGE = 8 * 3600                   # ana saatler 6 saatte bir; geciken bülten payı


def _km(a, b, c, d):
    r = math.radians
    x = math.sin(r(c - a) / 2) ** 2 + math.cos(r(a)) * math.cos(r(c)) * math.sin(r(d - b) / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


def _nearest(items, lat, lon, max_km):
    best, bd = None, max_km
    for x in items:
        d = _km(lat, lon, x["lat"], x["lon"])
        if d <= bd:
            best, bd = x, d
    return best


def _carry(hist, t, window=24 * 3600):
    """Tmax genelde 18, Tmin 06 UTC raporunda, kar derinliği günde bir gelir:
    son 24 saatte bildirilen en yeni değeri son rapora taşı."""
    out = {}
    for k in ("tmax", "tmin", "snow"):
        cand = [h for h in hist if h.get(k) is not None and t - window < h["t"] <= t]
        out[k] = max(cand, key=lambda h: h["t"])[k] if cand else None
    return out


def _synop_latest(ts: int):
    con = SY._db()
    try:
        rows = con.execute("""
            SELECT s.wmo, s.name, s.lat, s.lon, s.elev, s.icao, s.country, y.t, y.temp, y.dewp, y.rh, y.wdir, y.wspd,
                   y.wgst, y.pres, y.vis, y.cloud, y.ww, y.auto, y.rr, y.rr_h, y.r24, y.tmax, y.tmin, y.snow, y.raw
            FROM (SELECT wmo, MAX(t) AS mt FROM synop WHERE t >= ? GROUP BY wmo) x
            JOIN synop y ON y.wmo = x.wmo AND y.t = x.mt
            JOIN sst s ON s.wmo = y.wmo
            ORDER BY s.wmo""", (ts - SYNOP_MAX_AGE,)).fetchall()
        hist = con.execute("SELECT wmo, t, rr, rr_h, r24, tmax, tmin, snow FROM synop WHERE t >= ?",
                           (ts - 32 * 3600,)).fetchall()
        last = con.execute("SELECT MAX(t) FROM synop").fetchone()[0]
    finally:
        con.close()
    by = {}
    for w, t, rr, h, r24, tx, tn, sd in hist:
        by.setdefault(w, []).append({"t": t, "rr": rr, "rr_h": h, "r24": r24, "tmax": tx, "tmin": tn, "snow": sd})
    out = []
    for (wmo, name, lat, lon, elev, icao, ctry, t, temp, dewp, rh, wdir, wspd, wgst, pres, vis, cloud, ww, auto,
         rr, rr_h, r24, tmax, tmin, snow, raw) in rows:
        wx = SY.ww_text(ww, auto)
        ext = _carry(by.get(wmo, []), t)
        out.append({"id": wmo, "kind": "synop", "wmo": wmo, "icao": icao, "name": name, "lat": lat, "lon": lon,
                    "elev": elev, "country": "TR" if ctry == "Turkey" else ctry, "t": t,
                    "age_min": max(0, (ts - t) // 60), "temp": temp, "dewp": dewp, "rh": rh, "wdir": wdir,
                    "wspd": wspd, "wgst": wgst, "vis": vis, "pres": pres, "cloud": cloud,
                    "wx_icon": wx[0] if wx else None, "wx_text": wx[1] if wx else None,
                    "rr": rr, "rr_h": rr_h, "p24": SY.precip_24h(by.get(wmo, []), t), "tmax": ext["tmax"], "tmin": ext["tmin"],
                    "snow": ext["snow"], "raw": raw, "models": _in_grid(lat, lon)})
    return out, last


# ================================================================ istasyon serisi
def _in_grid(lat, lon) -> bool:
    import grid_layers as GL
    G = GL.GRIDS["tr"]
    return G["lat_s"] <= lat <= G["lat_n"] and G["lon_w"] <= lon <= G["lon_e"]


def _latest_run(key: str):
    """En son koşunun sıcaklık ve rüzgâr dizileri (koşu değişene kadar bellekte)."""
    import grid_layers as GL
    meta = GL.latest_meta(key)
    rid = (meta or {}).get("run_id")
    if not rid:
        return None
    hit = _state["runs"].get(key)
    if hit and hit[0] == rid:
        return hit[1]
    loaded = GL.load_run_arrays(key, rid, ["temp", "u", "v"])
    if not loaded:
        return None
    m, a = loaded
    grid = (m.get("grids") or {}).get("tr") or GL.GRIDS["tr"]
    val = {"run": int(datetime.strptime(rid, "%Y%m%d%H").replace(tzinfo=timezone.utc).timestamp()),
           "steps": m["steps"], "temp": a["temp"], "wind": np.hypot(a["u"], a["v"]) * 3.6, "grid": grid}
    _state["runs"][key] = (rid, val)
    return val


def _models_at(lat, lon, icao, t0, t1, con) -> dict:
    """4 modelin istasyondaki sıcaklık/rüzgâr serisi: geçmiş karne kayıtları (fc) + diskteki son koşu."""
    import grid_layers as GL
    fc = con.execute("""SELECT model, valid, lead, temp, wind FROM fc
                        WHERE icao=? AND valid BETWEEN ? AND ?""", (icao, t0, t1)).fetchall() if icao else []
    best: dict[str, dict] = {k: {} for k in GL.MODELS}
    for model, valid, lead, temp, wind in fc:                  # aynı saat için en yeni koşu (en kısa öngörü)
        if model in best and (valid not in best[model] or lead < best[model][valid][0]):
            best[model][valid] = (lead, temp, wind)
    for key in GL.MODELS:
        try:
            run = _latest_run(key)
        except Exception:
            log.exception("koşu okunamadı: %s", key)
            run = None
        if not run:
            continue
        T = V._bilinear(run["temp"], run["grid"], lat, lon)
        W = V._bilinear(run["wind"], run["grid"], lat, lon)
        if T is None:
            continue
        for k, step in enumerate(run["steps"]):
            valid = run["run"] + step * 3600
            if not (t0 <= valid <= t1):
                continue
            if valid not in best[key] or step < best[key][valid][0]:
                t, w = float(T[k]), float(W[k])
                best[key][valid] = (step, None if np.isnan(t) else round(t, 1), None if np.isnan(w) else round(w, 1))
    models = {}
    for key, pts in best.items():
        if not pts:
            continue
        vs = sorted(pts)
        models[key] = {"label": GL.MODELS[key].label, "t": vs,
                       "temp": [pts[v][1] for v in vs], "wind": [pts[v][2] for v in vs]}
    return models


def _synop_precip(wmo, t0, con) -> list:
    rows = con.execute("SELECT t, rr, rr_h, r24 FROM synop WHERE wmo=? AND t>=? ORDER BY t", (wmo, t0 - 12 * 3600)).fetchall()
    per = SY.precip_periods([{"t": t, "rr": rr, "rr_h": h, "r24": r24} for t, rr, h, r24 in rows])
    return [p for p in per if p["t"] >= t0]


def series(sid: str, hours: int = 72, ahead: int = 48, now: datetime | None = None) -> dict | None:
    """İstasyon serisi. sid: ICAO (havalimanı, METAR) ya da 5 haneli WMO numarası (sinoptik)."""
    ts = int((now or datetime.now(timezone.utc)).timestamp())
    t0, t1 = ts - hours * 3600, ts + ahead * 3600
    if re.fullmatch(r"\d{5}", sid or ""):
        return _synop_series(sid, ts, t0, t1)
    icao = sid
    con = _db()
    try:
        st = con.execute("SELECT icao, name, lat, lon, elev, country FROM mst WHERE icao=?", (icao,)).fetchone()
        if not st:
            return None
        ob = con.execute("""SELECT t, temp, dewp, wdir, wspd, wgst, vis, pres, wx, cover, ceil, raw
                            FROM metar WHERE icao=? AND t>=? ORDER BY t""", (icao, t0)).fetchall()
        # METAR tablosu yeni dolarken geçmişi karnenin saatlik ölçümleriyle (sıcaklık, rüzgâr) tamamla
        first = ob[0][0] if ob else ts
        old = con.execute("""SELECT hour, temp, wind FROM obs WHERE icao=? AND hour>=? AND hour<?
                             ORDER BY hour""", (icao, t0, first - 1200)).fetchall()
        _, name, lat, lon, elev, ctry = st
        models = _models_at(lat, lon, icao, t0, t1, con)
        syn = SY._db()
        try:
            stations = [{"id": w, "lat": a, "lon": b} for w, a, b in syn.execute("SELECT wmo, lat, lon FROM sst").fetchall()]
            near = _nearest(stations, lat, lon, SYNOP_MERGE_KM)
            precip = _synop_precip(near["id"], t0, syn) if near else []
        finally:
            syn.close()
    finally:
        con.close()
    ob = [(h, t, None, None, w, None, None, None, None, None, None, None) for h, t, w in old] + list(ob)
    col = lambda i: [r[i] for r in ob]
    return {"station": {"id": icao, "kind": "metar", "icao": icao, "name": name, "lat": lat, "lon": lon, "elev": elev,
                        "country": ctry, "synop": near["id"] if near else None},
            "now": ts,
            "obs": {"t": col(0), "temp": col(1), "dewp": col(2), "wdir": col(3), "wspd": col(4), "wgst": col(5),
                    "vis": col(6), "pres": col(7), "wx": col(8)},
            "latest": (dict(zip(["t", "temp", "dewp", "wdir", "wspd", "wgst", "vis", "pres", "wx", "cover", "ceil", "raw"],
                                ob[-1])) | {"rh": _rh(ob[-1][1], ob[-1][2])}) if ob else None,
            "precip": precip,
            "models": models}


def _synop_series(wmo, ts, t0, t1):
    con = SY._db()
    try:
        st = con.execute("SELECT wmo, icao, name, lat, lon, elev, country FROM sst WHERE wmo=?", (wmo,)).fetchone()
        if not st:
            return None
        ob = con.execute("""SELECT t, temp, dewp, rh, wdir, wspd, wgst, pres, vis, cloud, ww, auto, rr, rr_h, r24,
                                   tmax, tmin, snow, raw FROM synop WHERE wmo=? AND t>=? ORDER BY t""", (wmo, t0)).fetchall()
        _, icao, name, lat, lon, elev, ctry = st
        models = _models_at(lat, lon, icao if icao in V.STATIONS else None, t0, t1, con)
        precip = _synop_precip(wmo, t0, con)
        hist = [{"t": r[0], "rr": r[12], "rr_h": r[13], "r24": r[14], "tmax": r[15], "tmin": r[16], "snow": r[17]}
                for r in ob]
    finally:
        con.close()
    col = lambda i: [r[i] for r in ob]
    latest = None
    if ob:
        r = ob[-1]
        wx = SY.ww_text(r[10], r[11])
        latest = {"t": r[0], "temp": r[1], "dewp": r[2], "rh": r[3], "wdir": r[4], "wspd": r[5], "wgst": r[6],
                  "pres": r[7], "vis": r[8], "cloud": r[9], "wx_icon": wx[0] if wx else None,
                  "wx_text": wx[1] if wx else None, "rr": r[12], "rr_h": r[13], "r24": r[14], "raw": r[18],
                  "p24": SY.precip_24h(hist, r[0]), **_carry(hist, r[0])}
    return {"station": {"id": wmo, "kind": "synop", "wmo": wmo, "icao": icao, "name": name, "lat": lat, "lon": lon,
                        "elev": elev, "country": "TR" if ctry == "Turkey" else ctry},
            "now": ts,
            "obs": {"t": col(0), "temp": col(1), "dewp": col(2), "wdir": col(4), "wspd": col(5), "wgst": col(6),
                    "vis": col(8), "pres": col(7)},
            "latest": latest, "precip": precip, "models": models}


# ================================================================ uydu katmanlarının zamanları
_DUR = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _iso(s: str) -> datetime:
    return datetime.strptime(s.strip()[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def _times_from_dimension(text: str, end_limit: int) -> list[str]:
    """'başlangıç/bitiş/PT10M' veya virgüllü liste → son SAT_WINDOW içindeki zamanlar."""
    out = []
    for part in (text or "").strip().split(","):
        part = part.strip()
        if not part:
            continue
        bits = part.split("/")
        if len(bits) == 3:
            m = _DUR.match(bits[2].strip())
            if not m:
                continue
            d, h, mi, s = (int(x or 0) for x in m.groups())
            step = d * 86400 + h * 3600 + mi * 60 + s
            if step <= 0:
                continue
            start, end = _iso(bits[0]).timestamp(), _iso(bits[1]).timestamp()
            t = end
            while t >= start and t >= end - SAT_WINDOW and len(out) < 40:
                out.append(int(t))
                t -= step
        else:
            try:
                out.append(int(_iso(part).timestamp()))
            except ValueError:
                continue
    out = sorted({t for t in out if t <= end_limit})
    if out:
        newest = out[-1]
        out = [t for t in out if t >= newest - SAT_WINDOW]
    return [datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in out]


def parse_capabilities(xml: bytes, now: datetime | None = None) -> dict:
    end_limit = int((now or datetime.now(timezone.utc)).timestamp()) + 600
    root = ET.fromstring(xml)
    res = {}
    for layer in root.iter():
        if not layer.tag.endswith("Layer"):
            continue
        name = None
        for ch in layer:
            if ch.tag.endswith("Name"):
                name = (ch.text or "").strip()
                break
        if name not in SAT_LAYERS or name in res:
            continue
        for ch in layer:
            if ch.tag.endswith("Dimension") and (ch.get("name") or "").lower() == "time":
                times = _times_from_dimension(ch.text or "", end_limit)
                if times:
                    res[name] = {"times": times, "latest": times[-1], "default": ch.get("default")}
                break
    return res


def sat_times() -> dict:
    """EUMETView katmanlarının son 2,5 saatteki görüntü zamanları (5 dk önbellek)."""
    with _lock:
        if _state["sat"] is not None and time.time() - _state["sat_t"] < 300:
            return _state["sat"]
    out = {"layers": {}, "wms": EUMETVIEW_WMS, "ok": False}
    try:
        with httpx.Client(timeout=25, headers=UA, follow_redirects=True) as client:
            r = client.get(EUMETVIEW_WMS, params={"service": "WMS", "version": "1.3.0", "request": "GetCapabilities"})
        r.raise_for_status()
        out["layers"] = parse_capabilities(r.content)
        out["ok"] = bool(out["layers"])
    except Exception as e:
        log.warning("EUMETView zamanları alınamadı: %s", e)
    with _lock:
        _state["sat"], _state["sat_t"] = out, time.time() - (0 if out["ok"] else 240)   # hata: 1 dk sonra tekrar dene
    return out
