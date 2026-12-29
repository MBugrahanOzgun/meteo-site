"""İl ve ilçe hava durumu sayfaları (arama motorları için).

/hava-durumu/ankara            → Ankara il merkezi
/hava-durumu/ankara/kecioren   → Keçiören (Ankara)

Her adres ayrı bir sayfa olarak sunulur: başlık, açıklama, canonical, <h1>,
7 günlük tahmin tablosu ve ilçe bağlantıları sunucuda HTML'e yazılır; sayfa
açılınca tarayıcı aynı konumun canlı tahminini yükleyip tabloyu da tazeler.

Veri: static/tr-iller.json (81 il merkezi) ve static/tr-ilce-liste.json
(973 ilçe). Sunucudaki tahmin Open-Meteo'dan, tarayıcıyla aynı parametrelerle
alınır; 3 saat önbelleklenir ve saatte en fazla PLACE_FETCH_PER_HOUR istek
yapılır (arama motoru taraması kotayı tüketmesin). Sınır aşılırsa ya da
Open-Meteo yanıt vermezse sayfa tablosuz gelir, tabloyu tarayıcı doldurur.
"""

import html
import json
import os
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from cachetools import TTLCache

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
TZ = timezone(timedelta(hours=3))          # Türkiye: yaz saati yok, UTC+3

# ------------------------------------------------------------------ adlar
_TR_MAP = str.maketrans({"ı": "i", "ğ": "g", "ü": "u", "ş": "s", "ö": "o", "ç": "c", "â": "a", "î": "i", "û": "u"})
_ALPHA = "abcçdefgğhıijklmnoöprsştuüvyz"


def tr_lower(s: str) -> str:
    return s.replace("İ", "i").replace("I", "ı").lower()


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", tr_lower(s).translate(_TR_MAP)).strip("-")


def tr_key(s: str):
    """Türkçe alfabe sırası (Ç, Ğ, İ, Ö, Ş, Ü doğru yerde)."""
    return [(_ALPHA.index(c) if c in _ALPHA else 100 + ord(c)) for c in tr_lower(s)]


def locative(name: str) -> str:
    """Yer adına bulunma eki: Keçiören'de, Ankara'da, Gediz'de, 19 Mayıs'ta."""
    low = tr_lower(name)
    vowels = [c for c in low if c in "aeıioöuü"]
    back = (vowels[-1] in "aıou") if vowels else False
    hard = low[-1:] in set("fstkçşhp")
    return f"{name}’{'t' if hard else 'd'}{'a' if back else 'e'}"


def genitive(name: str) -> str:
    """Ankara'nın, Kilis'in, Bolu'nun, Muş'un …"""
    low = tr_lower(name)
    vowels = [c for c in low if c in "aeıioöuü"]
    v = vowels[-1] if vowels else "e"
    h = {"a": "ı", "ı": "ı", "e": "i", "i": "i", "o": "u", "u": "u", "ö": "ü", "ü": "ü"}[v]
    return f"{name}’{'n' if low[-1:] in 'aeıioöuü' else ''}{h}n"


# ------------------------------------------------------------------ veri
def _load():
    with open(os.path.join(STATIC, "tr-iller.json"), encoding="utf-8") as f:
        provinces = [ft["properties"] for ft in json.load(f)["features"]]
    with open(os.path.join(STATIC, "tr-ilce-liste.json"), encoding="utf-8") as f:
        districts = json.load(f)
    iller, ilceler = {}, {}
    for p in sorted(provinces, key=lambda p: tr_key(p["name"])):
        s = slugify(p["name"])
        iller[s] = {"slug": s, "name": p["name"], "lat": p["lat"], "lon": p["lon"], "plate": p["n"], "ilceler": []}
    for il_name, rows in districts.items():
        il = iller[slugify(il_name)]
        for name, lat, lon in sorted(rows, key=lambda r: tr_key(r[0])):
            s = slugify(name)
            if (il["slug"], s) in ilceler:            # veri hatası: aynı adlı iki ilçe
                continue
            d = {"slug": s, "name": name, "lat": lat, "lon": lon, "il": il["slug"],
                 "label": f"{il['name']} Merkez" if name == "Merkez" else name}
            ilceler[(il["slug"], s)] = d
            il["ilceler"].append(d)
    return iller, ilceler


ILLER, ILCELER = _load()


def lookup(il_slug: str, ilce_slug: str | None = None):
    """(il, ilçe|None) döndürür; bulunamazsa None. Büyük harf / Türkçe karakterli adres de bulunur."""
    il = ILLER.get(slugify(il_slug))
    if not il:
        return None
    if ilce_slug is None:
        return il, None
    d = ILCELER.get((il["slug"], slugify(ilce_slug)))
    return (il, d) if d else None


def path_for(il, d=None) -> str:
    return f"/hava-durumu/{il['slug']}" + (f"/{d['slug']}" if d else "")


def all_paths() -> list[str]:
    out = []
    for il in ILLER.values():
        out.append(path_for(il))
        out.extend(path_for(il, d) for d in il["ilceler"])
    return out


# ------------------------------------------------------------------ hava etiketleri (index.html'deki WMO / wxLabel ile aynı)
WMO = {
    0: ("☀️", "Açık"), 1: ("🌤", "Az bulutlu"), 2: ("⛅", "Parçalı bulutlu"), 3: ("☁️", "Kapalı"),
    45: ("🌫", "Sisli"), 48: ("🌫", "Kırağılı sis"),
    51: ("🌦", "Hafif çisenti"), 53: ("🌦", "Çisenti"), 55: ("🌧", "Yoğun çisenti"),
    56: ("🌧", "Donan çisenti"), 57: ("🌧", "Yoğun donan çisenti"),
    61: ("🌧", "Hafif yağmur"), 63: ("🌧", "Yağmur"), 65: ("🌧", "Şiddetli yağmur"),
    66: ("🌧", "Donan yağmur"), 67: ("🌧", "Şiddetli donan yağmur"),
    71: ("🌨", "Hafif kar"), 73: ("🌨", "Kar"), 75: ("❄️", "Yoğun kar"), 77: ("❄️", "Kar taneleri"),
    80: ("🌦", "Hafif sağanak"), 81: ("🌧", "Sağanak"), 82: ("⛈", "Şiddetli sağanak"),
    85: ("🌨", "Kar sağanağı"), 86: ("❄️", "Yoğun kar sağanağı"),
    95: ("⛈", "Gök gürültülü fırtına"), 96: ("⛈", "Dolu ile fırtına"), 99: ("⛈", "Şiddetli dolu fırtınası"),
}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
RAINISH = {51, 53, 55, 61, 63, 65, 80, 81, 82}
SNOW_DAY_CM = (0.5, 4, 10)
WARM_C = 4


def wmo(code):
    return WMO.get(code, ("🌡", "—"))


def _rain_for(code, mm):
    shower = code in (85, 86)
    if not (mm and mm > 0):
        return wmo(80 if shower else 61)
    return wmo((80 if shower else 61) if mm < 5 else (81 if shower else 63) if mm < 20 else (82 if shower else 65))


def wx_day(code, mm, cm, tmin):
    """index.html'deki wxLabel(code, mm, cm, false, tmin) ile aynı sonuç."""
    base = wmo(code)
    if code is None:
        return base
    is_snow = code in SNOW_CODES
    if not (is_snow or code in RAINISH):
        return base
    if tmin is not None and tmin >= WARM_C:
        return _rain_for(code, mm) if is_snow else base
    if cm is None:
        return base
    sc = cm if cm > 0 else 0
    if not is_snow and sc < 0.1:
        return base
    water = sc / 0.7
    p = mm if (mm and mm > 0) else water
    if not p > 0:
        return base
    share = min(1, water / p)
    if share < 0.1:
        return _rain_for(code, mm) if is_snow else base
    if share < 0.25:
        return ("🌧", "Yağmur (yer yer kar)")
    if share < 0.7:
        return ("🌨", "Karla karışık yağmur")
    shower = code in (85, 86)
    if sc < SNOW_DAY_CM[0]:
        return ("🌨", "Kar sağanağı" if shower else "Hafif kar")
    if sc < SNOW_DAY_CM[1]:
        return ("🌨", "Kar sağanağı" if shower else "Kar")
    if sc < SNOW_DAY_CM[2]:
        return ("❄️", "Yoğun kar sağanağı" if shower else "Yoğun kar")
    return ("❄️", "Yoğun kar sağanağı" if shower else "Çok yoğun kar")


def adj(label: str) -> str:
    """"hafif kar" → "hafif karlı" (index.html'deki hwAdj)."""
    t = tr_lower(label)
    if t == "yağmur (yer yer kar)":
        return "yağmurlu, yer yer karlı"
    if re.search(r"(kar|fırtına)$", t):
        return t + "lı"
    if t.endswith("yağmur"):
        return t + "lu"
    if t.endswith("çisenti"):
        return t + "li"
    return re.sub(r"sağanağı$", "sağanaklı", t)


# ------------------------------------------------------------------ sunucu tarafı tahmin
OM_URL = "https://api.open-meteo.com/v1/forecast"
DAILY = ("weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,snowfall_sum,"
         "precipitation_probability_max,wind_speed_10m_max,wind_gusts_10m_max")
PLACE_FETCH_PER_HOUR = int(os.environ.get("PLACE_FETCH_PER_HOUR", "150"))
_cache = TTLCache(maxsize=1500, ttl=3 * 3600)
_recent: deque = deque()


def _budget_ok() -> bool:
    now = time.time()
    while _recent and now - _recent[0] > 3600:
        _recent.popleft()
    return len(_recent) < PLACE_FETCH_PER_HOUR


async def daily_forecast(client, lat: float, lon: float):
    """7 günlük günlük tahmin (tarayıcıdaki fetchForecast ile aynı model seçimi); olmazsa None."""
    key = (round(lat, 3), round(lon, 3))
    if key in _cache:
        return _cache[key]
    if client is None or not _budget_ok():
        return None
    _recent.append(time.time())
    params = {"latitude": lat, "longitude": lon, "timezone": "auto", "wind_speed_unit": "ms",
              "daily": DAILY, "forecast_days": 7}
    url = OM_URL
    if os.environ.get("OPEN_METEO_API_KEY"):
        url = "https://customer-api.open-meteo.com/v1/forecast"
        params["apikey"] = os.environ["OPEN_METEO_API_KEY"]
    try:
        r = await client.get(url, params=params, timeout=4)
        r.raise_for_status()
        dl = r.json().get("daily") or {}
    except Exception:
        return None
    if not dl.get("time"):
        return None
    _cache[key] = dl
    return dl


# ------------------------------------------------------------------ HTML
DAYS = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]
MONTHS = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]


def _num(v, nd=1):
    return f"{v:.{nd}f}".replace(".", ",")


def _r(v):
    return "—" if v is None else str(int(round(v + 0.0)))   # -0 → 0


def _day_name(iso: str) -> str:
    d = datetime.strptime(iso, "%Y-%m-%d")
    return f"{d.day} {MONTHS[d.month - 1]} {DAYS[d.weekday()]}"


def _snowy(mm, cm, tmin):
    return (cm or 0) >= 0.1 and (cm / 0.7) >= 0.7 * max(mm or 0, 0.01) and not (tmin is not None and tmin >= WARM_C)


def _rows(dl, start):
    out = []
    g = lambda k, i: (dl.get(k) or [None] * 99)[i]
    for i in range(start, len(dl["time"])):
        code, mm, cm = g("weather_code", i), g("precipitation_sum", i), g("snowfall_sum", i)
        tmax, tmin, pp = g("temperature_2m_max", i), g("temperature_2m_min", i), g("precipitation_probability_max", i)
        ws, wg = g("wind_speed_10m_max", i), g("wind_gusts_10m_max", i)
        ic, tx = wx_day(code, mm, cm, tmin)
        if _snowy(mm, cm, tmin):
            yg = f"❄️ {'<1' if cm < 1 else round(cm)} cm kar"
        elif (mm or 0) >= 0.2:
            yg = f"{_num(mm)} mm"
        else:
            yg = "—"
        if pp is not None:
            yg += f" <span class=\"pl-pp\">%{pp}</span>"
        wind = "—" if ws is None else f"{round(ws * 3.6)} km/sa"
        if wg is not None and wg * 3.6 >= 40:
            wind += f" <span class=\"pl-g\">hamle {round(wg * 3.6)}</span>"
        out.append(
            f'<tr><th scope="row">{_day_name(dl["time"][i])}</th>'
            f'<td><span class="pl-ic" aria-hidden="true">{ic}</span> {html.escape(tx)}</td>'
            f'<td><b>{_r(tmax)}°</b> / {_r(tmin)}°</td><td>{yg}</td><td>{wind}</td></tr>')
    return "".join(out)


def _lead(where: str, dl, i0: int) -> str:
    g = lambda k, i: (dl.get(k) or [None] * 99)[i]
    n = len(dl["time"])
    s = []
    for j, word in ((i0, "Bugün"), (i0 + 1, "Yarın")):
        if j >= n:
            break
        _, tx = wx_day(g("weather_code", j), g("precipitation_sum", j), g("snowfall_sum", j), g("temperature_2m_min", j))
        mm, cm, tmin = g("precipitation_sum", j) or 0, g("snowfall_sum", j) or 0, g("temperature_2m_min", j)
        t = (f"{word} {locative(where) if j == i0 else ''}".strip() + f" havanın {adj(tx)} olması, sıcaklığın "
             f"{_r(g('temperature_2m_min', j))} ile {_r(g('temperature_2m_max', j))} °C arasında seyretmesi beklenmektedir.")
        if _snowy(mm, cm, tmin):
            t += f" {'1 cm’den az' if cm < 1 else 'Yaklaşık ' + str(round(cm)) + ' cm'} kar yağışı öngörülmektedir."
        elif mm >= 0.2:
            t += f" Toplam yağışın yaklaşık {_num(mm)} mm olacağı öngörülmektedir."
        s.append(t)
    return " ".join(s)


def _today_index(dl) -> int:
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    for i, t in enumerate(dl.get("time") or []):
        if t >= today:
            return i
    return 0


def page_info(il, d=None) -> dict:
    """Başlık, açıklama, h1, alt başlık, istemciye gidecek konum bilgisi."""
    if d:
        name, label = d["name"], d["label"]
        where = label
        title = (f"{label} Hava Durumu: Saatlik ve 7 Günlük Tahmin | Forecaster" if d["name"] == "Merkez"
                 else f"{label} Hava Durumu ({il['name']}): Saatlik ve 7 Günlük | Forecaster")
        desc = (f"{label} ({il['name']}) için saatlik ve 7 günlük hava durumu: sıcaklık, hissedilen sıcaklık, "
                f"yağış olasılığı ve miktarı, kar, rüzgâr ve nem. Tahmin gün içinde güncellenir.")
        h1 = f"{label} Hava Durumu"
        sub = f"{il['name']} · saatlik ve 7 günlük tahmin" if d["name"] != "Merkez" else f"{il['name']} il merkezi · saatlik ve 7 günlük tahmin"
        lat, lon, display = d["lat"], d["lon"], (f"{label}" if d["name"] == "Merkez" else f"{name}, {il['name']}")
    else:
        where = il["name"]
        title = f"{il['name']} Hava Durumu: Saatlik ve 7 Günlük Tahmin | Forecaster"
        desc = (f"{il['name']} için saatlik ve 7 günlük hava durumu; {len(il['ilceler'])} ilçenin her biri için ayrı tahmin. "
                f"Sıcaklık, yağış olasılığı ve miktarı, kar, rüzgâr ve nem.")
        h1 = f"{il['name']} Hava Durumu"
        sub = "İl merkezi · saatlik ve 7 günlük tahmin"
        lat, lon, display = il["lat"], il["lon"], il["name"]
    return {"path": path_for(il, d), "title": title, "desc": desc, "h1": h1, "sub": sub, "where": where,
            "lat": lat, "lon": lon, "name": display, "il": il["name"], "ilce": d["label"] if d else None}


def section_html(il, d, info, dl) -> str:
    esc = html.escape
    where = info["where"]
    if dl:
        i0 = _today_index(dl)
        lead = esc(_lead(where, dl, i0))
        rows = _rows(dl, i0)
    else:
        lead = f"{esc(where)} için saatlik ve 7 günlük hava durumu tahmini yükleniyor."
        rows = ""
    coord = f"{_num(info['lat'], 3)}° K, {_num(info['lon'], 3)}° D"
    if d:
        others = [x for x in il["ilceler"] if x["slug"] != d["slug"]]
        links_title = f"{genitive(il['name'])} diğer ilçeleri"
        up = (f'<p class="mt-4 text-sm"><a href="{path_for(il)}" class="text-brand hover:underline">'
              f'{esc(il["name"])} il merkezi hava durumu →</a></p>')
    else:
        others = il["ilceler"]
        links_title = f"{genitive(il['name'])} ilçeleri"
        up = ""
    chips = "".join(
        f'<li><a href="{path_for(il, x)}" class="pl-chip">{esc(x["label"])}</a></li>' for x in others)
    return f"""
<section id="place-seo" data-page="ozet" class="active relative z-10 pb-20 -mt-6">
  <div class="max-w-5xl mx-auto px-6">
    <div class="glass rounded-2xl p-5 md:p-8">
      <h2 class="font-display text-2xl md:text-3xl font-700 text-white mb-3">{esc(where)} 7 günlük hava durumu</h2>
      <p id="place-lead" class="text-slate-300 leading-relaxed mb-5">{lead}</p>
      <div class="overflow-x-auto"><table id="place-7g" class="pl-table">
        <thead><tr><th scope="col">Gün</th><th scope="col">Hava</th><th scope="col">En yüksek / en düşük</th><th scope="col">Yağış (olasılık)</th><th scope="col">Rüzgâr</th></tr></thead>
        <tbody>{rows}</tbody></table></div>
      <p class="text-slate-500 text-xs mt-3">Konum: {coord} · Tahmin: Open-Meteo üzerinden küresel ve bölgesel hava modelleri (ECMWF, ICON ve diğerleri).</p>
    </div>
    <nav class="mt-8" aria-label="{esc(links_title)}">
      <h2 class="text-slate-400 text-xs uppercase tracking-widest font-600 mb-3">{esc(links_title)}</h2>
      <ul class="flex flex-wrap gap-2">{chips}</ul>
      {up}
    </nav>
  </div>
</section>"""


def head_html(il, d, info) -> str:
    from seo_pages import SITE_URL
    crumbs = [("Forecaster", SITE_URL + "/"), ("Hava Durumu", SITE_URL + "/hava-durumu"),
              (il["name"], SITE_URL + path_for(il))]
    if d:
        crumbs.append((d["label"], SITE_URL + path_for(il, d)))
    ld = {"@context": "https://schema.org", "@type": "BreadcrumbList",
          "itemListElement": [{"@type": "ListItem", "position": i + 1, "name": n, "item": u}
                              for i, (n, u) in enumerate(crumbs)]}
    place = {k: info[k] for k in ("path", "lat", "lon", "name", "il", "ilce", "where", "h1", "sub", "title", "desc")}
    j = lambda o: json.dumps(o, ensure_ascii=False).replace("</", "<\\/")
    return (f'<script type="application/ld+json">{j(ld)}</script>\n'
            f'<script id="seo-place" type="application/json">{j(place)}</script>\n')


def footer_links_html() -> str:
    head = 'class="text-slate-400 text-[11px] uppercase tracking-widest font-600 mb-3"'
    items = "".join(
        f'<li><a href="{path_for(il)}" class="text-slate-500 hover:text-brand transition-colors">'
        f'{html.escape(il["name"])}</a></li>' for il in ILLER.values())
    return (f'<div class="mt-8"><p {head}>İllere göre hava durumu</p>'
            f'<ul class="flex flex-wrap gap-x-4 gap-y-1.5 text-[13px]">{items}</ul></div>')
