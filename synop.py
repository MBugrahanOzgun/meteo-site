"""Türkiye sinoptik istasyon gözlemleri (SYNOP, WMO FM-12) — NOAA üzerinden.

Kaynak  : NOAA/NWS Telecommunication Gateway, tgftp.nws.noaa.gov/data/raw/sm/ ve /si/
          Her WMO bülten başlığının en son bülteni ayrı dosyada durur
          (ör. smtu60.ltaa..txt = "SMTU60 LTAA" başlıklı Türkiye bülteni).
          Türkiye GTS üzerinden ana sinoptik saatleri (00/06/12/18 UTC, "SM") ve
          ara saatleri (03/09/15/21 UTC, "SI") metin olarak gönderiyor; saatlik
          ("SN") bülten göndermiyor. NOAA'nın açık dosyaları WMO Res. 40 "ek veri"
          (additional data) içermez.
İstasyon: NOAA'nın WMO istasyon listesi (nsd_bbsss.txt), haftada bir.
Sunduğu: METAR'da olmayan yağış miktarı (6/12/24 saat), maks/min sıcaklık,
          kar derinliği; havalimanı dışındaki istasyonlar.

Veri verification.db içinde "sst" (istasyonlar), "synop" (raporlar) ve
"synop_files" (hangi bülten dosyası işlendi) tablolarında.
"""

import logging
import math
import os
import re
import threading
from datetime import datetime, timedelta, timezone

import httpx

import verification as V

log = logging.getLogger("synop")

RAW_INDEX = os.environ.get("SYNOP_RAW_URL", "https://tgftp.nws.noaa.gov/data/raw/sm/")
STATIONS_URL = os.environ.get("SYNOP_STATIONS_URL", "https://tgftp.nws.noaa.gov/data/nsd_bbsss.txt")
# (dizin, dosya öneki): ana saatler (SM) ve ara saatler (SI) — Türkiye bültenleri
SOURCES = ((RAW_INDEX, "smtu"), (os.environ.get("SYNOP_SI_URL", RAW_INDEX.replace("/sm/", "/si/")), "situ"))
PREFIXES = tuple(p for _, p in SOURCES)
BLOCKS = ("17",)                      # WMO blok 17: Türkiye (+ Kıbrıs 176xx)
FETCH_EVERY = 9 * 60
STATIONS_EVERY = 7 * 86400
KEEP_HOURS = 96
UA = {"User-Agent": "forecaster.com.tr/1.0 (station map)"}

_lock = threading.Lock()
_state = {"last": 0.0}


def _db():
    con = V._db()
    con.executescript("""
        CREATE TABLE IF NOT EXISTS sst(wmo TEXT PRIMARY KEY, icao TEXT, name TEXT, lat REAL, lon REAL, elev REAL,
                                       country TEXT, rbsn INTEGER);
        CREATE TABLE IF NOT EXISTS synop(wmo TEXT, t INTEGER, temp REAL, dewp REAL, rh INTEGER, wdir INTEGER,
                                         wspd REAL, wgst REAL, pres REAL, vis REAL, cloud INTEGER, ww INTEGER,
                                         auto INTEGER, rr REAL, rr_h INTEGER, r24 REAL, tmax REAL, tmin REAL,
                                         snow REAL, raw TEXT, PRIMARY KEY(wmo, t));
        CREATE INDEX IF NOT EXISTS synop_t ON synop(t);
        CREATE TABLE IF NOT EXISTS synop_files(name TEXT PRIMARY KEY, mtime TEXT);
    """)
    return con


# ================================================================ istasyon listesi
def _deg(s: str):
    """'41-27N', '065-58-56W' → ondalık derece."""
    m = re.fullmatch(r"(\d{1,3})-(\d{2})(?:-(\d{2}))?([NSEW])", (s or "").strip())
    if not m:
        return None
    v = int(m.group(1)) + int(m.group(2)) / 60 + (int(m.group(3) or 0)) / 3600
    return round(-v if m.group(4) in "SW" else v, 4)


def _title(name: str) -> str:
    return " / ".join(p.strip().title() for p in (name or "").split("/"))


def parse_stations(text: str) -> list[tuple]:
    out = []
    for line in text.splitlines():
        f = line.split(";")
        if len(f) < 12 or f[0] not in BLOCKS:
            continue
        lat, lon = _deg(f[7]), _deg(f[8])
        if lat is None or lon is None:
            continue
        try:
            elev = float(f[11]) if f[11].strip() else None
        except ValueError:
            elev = None
        icao = f[2].strip() if re.fullmatch(r"[A-Z]{4}", f[2].strip()) else None
        out.append((f[0] + f[1], icao, _title(f[3]), lat, lon, elev, f[5].strip(),
                    1 if len(f) > 13 and f[13].strip() == "P" else 0))
    return out


# ================================================================ SYNOP çözücü (FM-12)
def _temp(g: str):
    """'snTTT' → °C (sn: 0 artı, 1 eksi)."""
    if len(g) != 4 or "/" in g or g[0] not in "01":
        return None
    v = int(g[1:]) / 10
    return -v if g[0] == "1" else v


def _vis(vv: str):
    if "/" in vv:
        return None
    v = int(vv)
    if v <= 50:
        return v / 10
    if 56 <= v <= 80:
        return float(v - 50)
    if 81 <= v <= 88:
        return float((v - 80) * 5 + 30)
    if v == 89:
        return 70.0
    return {90: 0.0, 91: 0.05, 92: 0.2, 93: 0.5, 94: 1.0, 95: 2.0, 96: 4.0, 97: 10.0, 98: 20.0, 99: 50.0}.get(v)


_TR = {1: 6, 2: 12, 3: 18, 4: 24, 5: 1, 6: 2, 7: 3, 8: 9, 9: 15}


def _rrr(g: str):
    """'6RRRt' → (mm, saat). 990 iz (0), 991–999 → 0,1–0,9 mm."""
    if len(g) != 5 or "/" in g[1:4]:
        return None
    r = int(g[1:4])
    mm = 0.0 if r == 990 else (r - 990) / 10 if r > 990 else float(r)
    h = _TR.get(int(g[4])) if g[4].isdigit() else None
    return mm, h


def _rh(t, td):
    if t is None or td is None:
        return None
    a, b = 17.625, 243.04
    return int(round(max(1.0, min(100.0, 100 * math.exp(a * td / (b + td) - a * t / (b + t))))))


def decode_report(rep: str, iw: int) -> dict | None:
    """Tek istasyon raporu: 'IIiii iRixhVV Nddff ... 333 ...' (sonundaki '=' olmadan)."""
    g = rep.split()
    if len(g) < 3 or not re.fullmatch(r"\d{5}", g[0]) or g[1].upper() == "NIL":
        return None
    out = {"wmo": g[0], "raw": rep.strip()[:300]}
    irx = g[1]
    if len(irx) != 5:
        return None
    ir = int(irx[0]) if irx[0].isdigit() else None
    ix = int(irx[1]) if irx[1].isdigit() else None
    out["vis"] = _vis(irx[3:5])
    nd = g[2]
    if len(nd) != 5:
        return None
    out["cloud"] = int(nd[0]) if nd[0].isdigit() else None
    dd, ff = nd[1:3], nd[3:5]
    i = 3
    spd = None
    if ff.isdigit():
        spd = int(ff)
        if spd == 99 and i < len(g) and g[i].startswith("00") and g[i][2:].isdigit():
            spd = int(g[i][2:]); i += 1
    knots = iw in (3, 4)
    conv = 1.852 if knots else 3.6
    out["wspd"] = None if spd is None else round(spd * conv, 1)
    out["wdir"] = None if not dd.isdigit() else (-1 if dd == "99" else (None if spd == 0 else int(dd) * 10))
    out["auto"] = 1 if ix is not None and ix >= 4 else 0
    sec, last3 = 1, -1
    after55 = False
    rr1 = rr3 = None
    for tok in g[i:]:
        tok = tok.strip()
        if tok in ("333", "222", "444", "555"):
            sec = int(tok[0]); continue
        if sec in (2, 4, 5) or len(tok) != 5:
            continue
        k = tok[0]
        if sec == 1:
            if k == "1":
                out["temp"] = _temp(tok[1:])
            elif k == "2":
                if tok[1] == "9" and tok[2:].isdigit():
                    out["rh"] = int(tok[2:])
                else:
                    out["dewp"] = _temp(tok[1:])
            elif k == "4" and tok[1] in "09" and tok[1:].isdigit():
                p = int(tok[1:]) / 10
                out["pres"] = round(p + 1000 if p < 500 else p, 1)
            elif k == "6":
                rr1 = _rrr(tok)
            elif k == "7" and tok[1:3].isdigit():
                out["ww"] = int(tok[1:3])
        elif sec == 3:
            if tok.startswith("55"):
                after55 = True; last3 = 5; continue
            d = int(k) if k.isdigit() else -1
            if after55 and d <= 6 and not (d == 6 and _rrr(tok) and _rrr(tok)[1]):
                continue                                        # radyasyon grupları
            if d < last3 and d != 9:
                continue
            after55 = False
            if d == 1:
                out["tmax"] = _temp(tok[1:])
            elif d == 2:
                out["tmin"] = _temp(tok[1:])
            elif d == 4 and tok[2:].isdigit():
                s = int(tok[2:])
                out["snow"] = 0.3 if s == 997 else (None if s >= 998 or s == 0 else float(s))
            elif d == 6:
                rr3 = _rrr(tok)
            elif d == 7 and tok[1:].isdigit():
                v = int(tok[1:])
                out["r24"] = 0.0 if v == 9999 else v / 10
            elif d == 9 and tok[1:3] in ("10", "11") and tok[3:].isdigit():
                gst = round(int(tok[3:]) * conv, 1)
                out["wgst"] = max(out.get("wgst") or 0, gst)
            if d >= 0:
                last3 = max(last3, d)
    # yağış: iR 0/1 → bölüm 1, 0/2 → bölüm 3; 3 → yağış yok (0 mm)
    rr = rr1 if ir in (0, 1) and rr1 else (rr3 if ir in (0, 2) and rr3 else None)
    if rr:
        out["rr"], out["rr_h"] = rr
    elif ir == 3:
        out["rr"], out["rr_h"] = 0.0, None
    if out.get("rh") is None:
        out["rh"] = _rh(out.get("temp"), out.get("dewp"))
    return out


def parse_bulletins(text: str, now: datetime) -> list[dict]:
    """Ham dosya → raporlar. Başlık 'SMTU60 LTAA 280600', ardından 'AAXX YYGGi'."""
    text = re.sub(r"[\x00-\x09\x0b-\x1f]", " ", text.replace("\r", ""))
    out = []
    for m in re.finditer(r"AAXX\s+(\d{2})(\d{2})([0134/])\s+(.*?)(?=(?:\n\s*[A-Z]{4}\d{2}\s+[A-Z]{4}\s+\d{6})|AAXX|\Z)", text, re.S):
        dd, hh, iw = int(m.group(1)), int(m.group(2)), m.group(3)
        if not (1 <= dd <= 31 and 0 <= hh <= 23):
            continue
        t = _obs_time(dd, hh, now)
        if t is None:
            continue
        for rep in m.group(4).split("="):
            rep = " ".join(rep.split())
            if not rep:
                continue
            d = decode_report(rep, int(iw) if iw.isdigit() else 1)
            if d:
                d["t"] = int(t.timestamp())
                out.append(d)
    return out


def _obs_time(day: int, hour: int, now: datetime):
    """Bültende yalnızca gün ve saat var: bu ay, gelecekte kalıyorsa geçen ay."""
    try:
        t = now.replace(day=day, hour=hour, minute=0, second=0, microsecond=0)
        if t <= now + timedelta(hours=2):
            return t
    except ValueError:
        pass
    prev = now.replace(day=1) - timedelta(days=1)
    try:
        return prev.replace(day=day, hour=hour, minute=0, second=0, microsecond=0)
    except ValueError:
        return None


# ================================================================ çekme
_DATE = re.compile(r"(\d{2}-[A-Z][a-z]{2}-\d{4} \d{2}:\d{2})")


def parse_index(html: str, prefixes=PREFIXES) -> list[tuple[str, datetime]]:
    out = []
    for m in re.finditer(r'href="((?:%s)\d\d\.[a-z]{4}\.\.txt)"' % "|".join(prefixes), html):
        d = _DATE.search(html, m.end(), m.end() + 300)
        if not d:
            continue
        try:
            mt = datetime.strptime(d.group(1), "%d-%b-%Y %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        out.append((m.group(1), mt))
    return out


def _refresh_stations(client, con, ts):
    stamp = os.path.join(V.DATA_DIR, ".synop_stations")
    try:
        last = float(open(stamp).read().strip() or 0)
    except (OSError, ValueError):
        last = 0
    have = con.execute("SELECT COUNT(*) FROM sst").fetchone()[0]
    if have and ts - last < STATIONS_EVERY:
        return
    r = client.get(STATIONS_URL)
    r.raise_for_status()
    rows = parse_stations(r.text)
    if rows:
        con.executemany("INSERT OR REPLACE INTO sst VALUES (?,?,?,?,?,?,?,?)", rows)
        con.commit()
        try:
            with open(stamp, "w") as fh:
                fh.write(str(ts))
        except OSError:
            pass


def fetch(now: datetime | None = None, force: bool = False) -> int:
    now = now or datetime.now(timezone.utc)
    ts = now.timestamp()
    stamp = os.path.join(V.DATA_DIR, ".synop_last")
    with _lock:
        last = _state["last"]
        try:
            last = max(last, float(open(stamp).read().strip() or 0))
        except (OSError, ValueError):
            pass
        if not force and 0 <= ts - last < FETCH_EVERY:
            return 0
        _state["last"] = ts
        try:
            with open(stamp, "w") as fh:
                fh.write(str(ts))
        except OSError:
            pass
    con = _db()
    n = 0
    try:
        with httpx.Client(timeout=40, headers=UA, follow_redirects=True) as client:
            try:
                _refresh_stations(client, con, ts)
            except Exception as e:
                log.warning("SYNOP istasyon listesi alınamadı: %s", e)
            files = []
            for base, pre in SOURCES:
                try:
                    r = client.get(base, params={"P": pre + "*"})
                    r.raise_for_status()
                    got = parse_index(r.text, (pre,))
                    if not got:                              # desen filtresi desteklenmiyorsa tam liste
                        r = client.get(base)
                        r.raise_for_status()
                        got = parse_index(r.text, (pre,))
                except Exception as e:                       # bir dizin düşerse diğeri sürer
                    log.warning("SYNOP dizini alınamadı (%s): %s", pre, e)
                    continue
                files += [(base, name, mt) for name, mt in got if ".kwbc." not in name]
            done = dict(con.execute("SELECT name, mtime FROM synop_files").fetchall())
            for base, name, mt in files:
                if now - mt > timedelta(hours=8) or done.get(name) == mt.isoformat():
                    continue
                fr = client.get(base + name)
                if fr.status_code != 200:
                    continue
                reps = [d for d in parse_bulletins(fr.text, now) if now.timestamp() - d["t"] < KEEP_HOURS * 3600]
                for d in reps:
                    con.execute("INSERT OR REPLACE INTO synop VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (d["wmo"], d["t"], d.get("temp"), d.get("dewp"), d.get("rh"), d.get("wdir"),
                                 d.get("wspd"), d.get("wgst"), d.get("pres"), d.get("vis"), d.get("cloud"),
                                 d.get("ww"), d.get("auto"), d.get("rr"), d.get("rr_h"), d.get("r24"),
                                 d.get("tmax"), d.get("tmin"), d.get("snow"), d.get("raw")))
                n += len(reps)
                con.execute("INSERT OR REPLACE INTO synop_files VALUES (?,?)", (name, mt.isoformat()))
        con.execute("DELETE FROM synop WHERE t < ?", (int(ts) - KEEP_HOURS * 3600,))
        con.commit()
    finally:
        con.close()
    return n


# ================================================================ yağış toplamı
H = 3600


def _intervals(reports: list[dict]) -> dict:
    """Raporlar → {(başlangıç, bitiş): mm}. Ana saatte 6 sa, ara saatte 3 sa, 06/18'de bazen 12 sa
    dönemler iç içe geçer; aynı başlangıçlı ya da aynı bitişli iki dönemin farkı ara dönemi verir
    (ör. 12 UTC 6 sa − 09 UTC 3 sa = 09–12)."""
    reps = sorted(reports, key=lambda r: r["t"])
    iv = {}
    for i, r in enumerate(reps):
        t = r["t"]
        if r.get("r24") is not None:
            iv[(t - 24 * H, t)] = r["r24"]
        rr, h = r.get("rr"), r.get("rr_h")
        if rr is None:
            continue
        if h:
            iv[(t - h * H, t)] = rr
        elif rr == 0.0:                                      # iR=3: dönem boyunca yağış yok
            std = 6 if (t // H) % 6 == 0 else 3
            iv.setdefault((t - std * H, t), 0.0)
            if i and 0 < t - reps[i - 1]["t"] <= 12 * H:
                iv.setdefault((reps[i - 1]["t"], t), 0.0)
    for _ in range(2):
        items = list(iv.items())
        for (a, b), m in items:
            for (c, d), n in items:
                if (a, b) == (c, d):
                    continue
                if a == c and d < b and (d, b) not in iv:
                    iv[(d, b)] = round(max(0.0, m - n), 1)
                elif b == d and a < c and (a, c) not in iv:
                    iv[(a, c)] = round(max(0.0, m - n), 1)
    return iv


def _span_sum(iv: dict, start: int, end: int):
    best = {start: 0.0}
    for (a, b), m in sorted(iv.items()):
        if a in best and b <= end and b not in best:
            best[b] = round(best[a] + m, 1)
    return best.get(end)


def precip_24h(reports: list[dict], now_ts: int) -> float | None:
    """Son 24 saatin yağışı (mm): yağış bilgisi olan en yeni rapordan geriye 24 saat.
    Önce 7R24 grubu; yoksa dönemler (gerekirse farkları) uç uca eklenir."""
    reps = [r for r in reports if now_ts - 33 * H < r["t"] <= now_ts]
    if not reps:
        return None
    iv = _intervals(reps)
    for r in sorted(reps, key=lambda r: r["t"], reverse=True):
        end = r["t"]
        if now_ts - end > 9 * H:
            break
        if r.get("rr") is None and r.get("r24") is None:
            continue                                         # bu raporda yağış bilgisi yok, bir öncekine bak
        v = _span_sum(iv, end - 24 * H, end)
        if v is not None:
            return v
    return None


def precip_periods(reports: list[dict]) -> list[dict]:
    """Grafik için üst üste binmeyen yağış dönemleri (en kısa dönem tercih edilir) + 24 saat toplamları."""
    iv = {k: v for k, v in _intervals(reports).items() if k[1] - k[0] <= 12 * H}
    out = []
    starts = sorted({a for a, _ in iv})
    x = starts[0] if starts else None
    while x is not None:
        cand = [(b - a, a, b) for a, b in iv if a == x]
        if cand:
            _, a, b = min(cand)
            out.append({"t": b, "mm": iv[(a, b)], "h": (b - a) // H, "r24": None})
            x = b
        else:
            x = next((s for s in starts if s > x), None)
    out += [{"t": r["t"], "mm": None, "h": None, "r24": r["r24"]} for r in reports if r.get("r24") is not None]
    return sorted(out, key=lambda p: p["t"])


# ================================================================ hadise kodları (Türkçe)
def _ww_manned(w: int):
    if w <= 3: return None
    if w <= 5: return ("🌁", "kuru pus / duman")
    if w <= 9: return ("💨", "toz")
    if w == 10: return ("🌁", "pus")
    if w <= 12: return ("🌫", "sığ sis")
    if w == 13: return ("⚡", "şimşek")
    if w <= 16: return ("🌦", "civarda yağış")
    if w == 17: return ("⛈", "gök gürültüsü")
    if w == 18: return ("💨", "bora")
    if w == 19: return ("🌪", "hortum")
    if w <= 29:
        return {20: ("🌦", "son saatte çisenti"), 21: ("🌦", "son saatte yağmur"), 22: ("🌨", "son saatte kar"),
                23: ("🌨", "son saatte karla karışık yağmur"), 24: ("🌧", "son saatte donan yağış"),
                25: ("🌦", "son saatte sağanak"), 26: ("🌨", "son saatte kar sağanağı"), 27: ("🧊", "son saatte dolu"),
                28: ("🌫", "son saatte sis"), 29: ("⛈", "son saatte oraj")}[w]
    if w <= 35: return ("💨", "toz fırtınası")
    if w <= 39: return ("🌨", "savrulan kar")
    if w <= 49: return ("🌫", "kırağı bırakan sis" if w >= 48 else "sis")
    if w <= 55: return ("🌧", "hafif çisenti" if w <= 51 else "çisenti" if w <= 53 else "yoğun çisenti")
    if w <= 57: return ("🌧", "donan çisenti")
    if w <= 59: return ("🌧", "çisenti ve yağmur")
    if w <= 65: return ("🌧", "hafif yağmur" if w <= 61 else "yağmur" if w <= 63 else "kuvvetli yağmur")
    if w <= 67: return ("🌧", "donan yağmur")
    if w <= 69: return ("🌨", "karla karışık yağmur")
    if w <= 75: return ("❄️", "hafif kar" if w <= 71 else "kar" if w <= 73 else "yoğun kar")
    if w <= 79: return ("❄️", {76: "buz iğneleri", 77: "kar taneleri", 78: "kar kristalleri", 79: "buz taneleri"}[w])
    if w <= 82: return ("🌦", "hafif sağanak" if w == 80 else "sağanak" if w == 81 else "şiddetli sağanak")
    if w <= 84: return ("🌨", "karla karışık sağanak")
    if w <= 86: return ("🌨", "kar sağanağı" if w == 85 else "yoğun kar sağanağı")
    if w <= 90: return ("🧊", "dolu")
    if w <= 94: return ("⛈", "son saatte oraj, şimdi yağış")
    if w == 95: return ("⛈", "gök gürültülü sağanak")
    if w == 96: return ("⛈", "dolulu oraj")
    return ("⛈", "kuvvetli oraj")


def _ww_auto(w: int):
    if w <= 3: return None
    if w <= 5: return ("🌁", "kuru pus / toz")
    if w == 10: return ("🌁", "pus")
    if w == 11: return ("❄️", "buz kristalleri")
    if w == 12: return ("⚡", "uzakta şimşek")
    if w == 18: return ("💨", "bora")
    if 20 <= w <= 26:
        return {20: ("🌫", "son saatte sis"), 21: ("🌦", "son saatte yağış"), 22: ("🌦", "son saatte çisenti"),
                23: ("🌦", "son saatte yağmur"), 24: ("🌨", "son saatte kar"), 25: ("🌧", "son saatte donan yağış"),
                26: ("⛈", "son saatte oraj")}[w]
    if w <= 29: return ("💨", "savrulan kar / toz")
    if 30 <= w <= 35: return ("🌫", "sis")
    if 40 <= w <= 42: return ("🌧", ("hafif", "orta", "kuvvetli")[w - 40] + " yağış")
    if 43 <= w <= 45: return ("🌧", ("hafif", "orta", "kuvvetli")[w - 43] + " sıvı yağış")
    if 46 <= w <= 48: return ("🌨", ("hafif", "orta", "kuvvetli")[w - 46] + " katı yağış")
    if 50 <= w <= 53: return ("🌧", "çisenti" if w <= 52 else "yoğun çisenti")
    if 54 <= w <= 56: return ("🌧", "donan çisenti")
    if 57 <= w <= 58: return ("🌧", "çisenti ve yağmur")
    if 60 <= w <= 63: return ("🌧", ("yağmur", "hafif yağmur", "yağmur", "kuvvetli yağmur")[w - 60])
    if 64 <= w <= 66: return ("🌧", "donan yağmur")
    if 67 <= w <= 68: return ("🌨", "karla karışık yağmur")
    if 70 <= w <= 73: return ("❄️", ("kar", "hafif kar", "kar", "yoğun kar")[w - 70])
    if 74 <= w <= 76: return ("❄️", "buz taneleri")
    if w == 77: return ("❄️", "kar taneleri")
    if w == 78: return ("❄️", "buz kristalleri")
    if 80 <= w <= 84: return ("🌦", ("sağanak", "hafif sağanak", "sağanak", "kuvvetli sağanak", "şiddetli sağanak")[w - 80])
    if 85 <= w <= 87: return ("🌨", ("hafif", "", "yoğun")[w - 85].strip() + (" " if w != 86 else "") + "kar sağanağı")
    if w == 89: return ("🧊", "dolu")
    if 90 <= w <= 96: return ("⛈", "oraj" if w <= 93 else "kuvvetli oraj")
    if w == 99: return ("🌪", "hortum")
    return None


def ww_text(ww, auto):
    """(simge, Türkçe metin) ya da None."""
    if ww is None:
        return None
    try:
        return (_ww_auto if auto else _ww_manned)(int(ww))
    except (KeyError, IndexError, ValueError):
        return None
