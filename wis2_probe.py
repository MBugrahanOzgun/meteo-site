"""WMO WIS2 küresel önbelleğinde (AWS açık verisi, 24 saat saklanır) Türkiye'nin saatlik
sinoptik (SYNOP, BUFR) raporları var mı? Sunucudan bakmak için tek seferlik kontrol.

Kova: s3://wis2globalcache (anonim, hesapsız). Anahtarlar data/<centre-id>/... biçiminde.
Türkiye'ye ait olabilecek merkez kimlikleri (tr-…, …mgm…) ve GTS→WIS2 geçitlerindeki
LTAA (Ankara) bültenleri aranır; saat başına dosya sayısı raporlanır."""

import os
import re
import xml.etree.ElementTree as ET
from collections import Counter

import httpx

BUCKET = os.environ.get("WIS2_CACHE_URL", "https://wis2globalcache.s3.amazonaws.com")
NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


def _list(client, prefix, delimiter=None, max_pages=5):
    keys, prefixes, token, pages = [], [], None, 0
    while pages < max_pages:
        params = {"list-type": "2", "prefix": prefix}
        if delimiter:
            params["delimiter"] = delimiter
        if token:
            params["continuation-token"] = token
        r = client.get(BUCKET + "/", params=params)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for c in root.findall(f"{NS}Contents"):
            keys.append((c.findtext(f"{NS}Key"), c.findtext(f"{NS}LastModified") or ""))
        for p in root.findall(f"{NS}CommonPrefixes"):
            prefixes.append(p.findtext(f"{NS}Prefix"))
        pages += 1
        if root.findtext(f"{NS}IsTruncated") != "true":
            return keys, prefixes, False
        token = root.findtext(f"{NS}NextContinuationToken")
    return keys, prefixes, True


def _summary(keys):
    hours = Counter(lm[:13] for _, lm in keys if lm)
    return {"files": len(keys), "per_hour_utc": dict(sorted(hours.items())[-30:]),
            "sample": [k for k, _ in keys[:8]]}


def probe() -> dict:
    out = {"bucket": BUCKET}
    with httpx.Client(timeout=30, follow_redirects=True) as c:
        _, centres, _ = _list(c, "data/", "/", max_pages=3)
        ids = [p[len("data/"):].strip("/") for p in centres]
        out["centre_count"] = len(ids)
        turk = [i for i in ids if i.startswith("tr-") or "mgm" in i or "turk" in i]
        out["turkish_centres"] = turk
        out["turkish"] = {}
        for cid in turk:
            keys, _, more = _list(c, f"data/{cid}/", max_pages=6)
            syn = [(k, lm) for k, lm in keys if "synop" in k.lower() or "surface" in k.lower()]
            out["turkish"][cid] = {"all_files": len(keys), "truncated": more, "synop": _summary(syn)}
        gw = [i for i in ids if "gts-to-wis2" in i]
        out["gts_gateways"] = {}
        for cid in gw:
            keys, _, more = _list(c, f"data/{cid}/", max_pages=8)
            lt = [(k, lm) for k, lm in keys if re.search(r"LTAA", k, re.I)]
            out["gts_gateways"][cid] = {"scanned": len(keys), "truncated": more,
                                        "ltaa": _summary(lt),
                                        "ltaa_headings": sorted({m.group(0) for k, _ in lt
                                                                 for m in [re.search(r"[A-Z]{4}\d\d[_ ]?LTAA", k)] if m})[:40]}
        out["other_centres_sample"] = ids[:60]
    return out
