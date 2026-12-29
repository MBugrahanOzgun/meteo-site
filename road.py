"""Yol hava durumu: iki nokta arasındaki karayolu rotası ve rota üzerindeki örnek noktalar.

Rota OSRM ile hesaplanır (varsayılan: FOSSGIS'in OpenStreetMap yönlendirme sunucusu,
routing.openstreetmap.de). Sunucunun kullanım koşulları: geçerli bir User-Agent /
Referer, saniyede en fazla 1 istek, yoğun kullanım yok, OpenStreetMap atfı ve
"haritayı düzelt" bağlantısı. Bu yüzden:
  * aynı iki nokta için rota 7 gün önbelleklenir,
  * istekler sırayla ve en az 1,1 sn arayla gönderilir,
  * ROUTE_URL ortam değişkeniyle başka (ör. kendi) OSRM sunucusuna geçilebilir.

Hava durumu tarayıcıda, örnek noktalar için tek bir Open-Meteo isteğiyle alınır.
"""

import asyncio
import math
import os
import time

from cachetools import TTLCache

import place_pages

ROUTE_URL = os.environ.get("ROUTE_URL", "https://routing.openstreetmap.de/routed-car/route/v1/driving")
HEADERS = {"User-Agent": "Forecaster/1.0 (+https://forecaster.com.tr; yol hava durumu)",
           "Referer": "https://forecaster.com.tr/yol-hava-durumu"}
MAX_SAMPLES = 40
_cache = TTLCache(maxsize=600, ttl=7 * 86400)
_lock = asyncio.Lock()
_last = [0.0]


class RouteError(Exception):
    def __init__(self, msg, status=502):
        super().__init__(msg)
        self.status = status


def haversine_km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1, math.sqrt(h)))


# ---------------------------------------------------------------- yer adları
_PLACES = []
for _il in place_pages.ILLER.values():
    for _d in _il["ilceler"]:
        _PLACES.append((_d["lat"], _d["lon"], _il["name"] if _d["name"] == "Merkez" else f"{_d['name']}, {_il['name']}"))
    _PLACES.append((_il["lat"], _il["lon"], _il["name"]))


def nearest_place(lat, lon, max_km=30):
    best, bd = None, max_km
    for pl in _PLACES:
        if abs(pl[0] - lat) > 0.5 or abs(pl[1] - lon) > 0.7:
            continue
        dk = haversine_km((lat, lon), pl)
        if dk < bd:
            best, bd = pl[2], dk
    return best


def place_list():
    """Arama kutusu önerileri: [ad, enlem, boylam] (il merkezleri + ilçeler)."""
    out = []
    for il in place_pages.ILLER.values():
        out.append([il["name"], il["lat"], il["lon"]])
        for d in il["ilceler"]:
            if d["name"] != "Merkez":
                out.append([f"{d['name']}, {il['name']}", d["lat"], d["lon"]])
    return out


# ---------------------------------------------------------------- rota işleme
def process(osrm: dict) -> dict:
    """OSRM yanıtı → çizgi (sadeleştirilmiş) + örnek noktalar (km, dakika, yer adı)."""
    if osrm.get("code") != "Ok" or not osrm.get("routes"):
        raise RouteError("Bu iki nokta arasında karayolu rotası bulunamadı.", 404)
    rt = osrm["routes"][0]
    coords = [(c[1], c[0]) for c in rt["geometry"]["coordinates"]]       # [lon,lat] → (lat,lon)
    durs = []
    for leg in rt.get("legs", []):
        durs.extend((leg.get("annotation") or {}).get("duration") or [])
    n = len(coords)
    seg_km = [haversine_km(coords[i], coords[i + 1]) for i in range(n - 1)]
    total_km = rt.get("distance", 0) / 1000 or sum(seg_km)
    total_s = rt.get("duration", 0)
    if len(durs) != n - 1:                     # süre ayrıntısı yoksa mesafeyle orantılı
        sk = sum(seg_km) or 1
        durs = [total_s * k / sk for k in seg_km]
    cum_km, cum_s = [0.0], [0.0]
    for k, s in zip(seg_km, durs):
        cum_km.append(cum_km[-1] + k)
        cum_s.append(cum_s[-1] + s)
    # çizim için: yaklaşık 400 m'de bir nokta
    line, last = [], -1.0
    for i, (p, k) in enumerate(zip(coords, cum_km)):
        if i == 0 or i == n - 1 or k - last >= 0.4:
            line.append([round(p[0], 5), round(p[1], 5), round(cum_s[i] / 60, 1)])
            last = k
    # hava için: eşit aralıklı örnekler (en az 15 km, en çok MAX_SAMPLES nokta)
    L = cum_km[-1] or 1
    step = max(15.0, L / (MAX_SAMPLES - 1))
    targets = [0.0]
    while targets[-1] + step < L - step * 0.4:
        targets.append(targets[-1] + step)
    targets.append(L)
    samples, j = [], 0
    for t in targets:
        while j < n - 2 and cum_km[j + 1] < t:
            j += 1
        a, b = cum_km[j], cum_km[j + 1] if j + 1 < n else cum_km[j]
        f = 0 if b <= a else min(1, max(0, (t - a) / (b - a)))
        q = j + 1 if j + 1 < n else j
        lat = coords[j][0] + (coords[q][0] - coords[j][0]) * f
        lon = coords[j][1] + (coords[q][1] - coords[j][1]) * f
        sec = cum_s[j] + (cum_s[q] - cum_s[j]) * f
        samples.append({"lat": round(lat, 4), "lon": round(lon, 4), "km": round(t * total_km / L),
                        "min": round(sec / 60), "name": nearest_place(lat, lon)})
    return {"distance_km": round(total_km), "duration_min": round(total_s / 60), "line": line, "samples": samples}


async def route(client, a, b) -> dict:
    key = (round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3))
    if key in _cache:
        return _cache[key]
    if haversine_km(a, b) < 1:
        raise RouteError("Başlangıç ve varış noktası aynı.", 400)
    url = f"{ROUTE_URL}/{a[1]:.5f},{a[0]:.5f};{b[1]:.5f},{b[0]:.5f}"
    params = {"overview": "full", "geometries": "geojson", "annotations": "duration", "alternatives": "false"}
    async with _lock:                                   # FOSSGIS: saniyede en fazla 1 istek
        wait = 1.1 - (time.monotonic() - _last[0])
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            r = await client.get(url, params=params, headers=HEADERS, timeout=20)
        finally:
            _last[0] = time.monotonic()
    if r.status_code == 400:
        try:
            j = r.json()
        except ValueError:
            j = {}
        if j.get("code") in ("NoRoute", "NoSegment"):
            raise RouteError("Bu iki nokta arasında karayolu rotası bulunamadı.", 404)
    if r.status_code == 429:
        raise RouteError("Rota sunucusu şu an yoğun, biraz sonra tekrar deneyin.", 503)
    if r.status_code != 200:
        raise RouteError(f"Rota sunucusu yanıt vermedi (HTTP {r.status_code}).", 502)
    out = process(r.json())
    _cache[key] = out
    return out
