#!/usr/bin/env python3
"""
Meridian Watch live event feed.

Every run:
  1. Reads the existing events.json (if any) to learn which GDELT 15-minute file was processed last.
  2. Downloads every GDELT 2.0 "export" file published since then (backfills up to BACKFILL_HOURS on first run).
  3. Keeps only violent-conflict events (CAMEO root codes 18/19/20, QuadClass 4) located in the app's theatres.
  4. Clusters near-duplicate reports (same place, type and 6-hour window) and counts distinct sources.
  5. Writes a rolling events.json (newest first, last KEEP_DAYS days, capped at MAX_EVENTS).

Standard library only. GDELT data is machine-coded from worldwide news, so it is noisy;
the confidence score reflects how many independent sources reported the same event.
"""
import csv
import io
import json
import math
import os
import re
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, unquote

BASE = os.environ.get("GDELT_BASE", "http://data.gdeltproject.org/gdeltv2")
OUT = os.environ.get("OUT_FILE", "events.json")
BACKFILL_HOURS = int(os.environ.get("BACKFILL_HOURS", "72"))
MAX_FILES_PER_RUN = int(os.environ.get("MAX_FILES_PER_RUN", "400"))
FEED_VERSION = 3  # bump to rebuild the feed from scratch after filter changes
KEEP_DAYS = 30
MAX_EVENTS = 6000
csv.field_size_limit(10_000_000)

# GDELT 2.0 export columns (61, tab separated)
C = dict(id=0, a1name=6, a2name=16, isroot=25, code=26, base=27, root=28, quad=29, goldstein=30,
         mentions=31, sources=32, articles=33, geotype=51, geoname=52, geocc=53, lat=56, lon=57,
         added=59, url=60)

# FIPS country codes per theatre (+ an optional bounding box for big countries)
THEATRES = {
    "ukraine": {"cc": {"UP"}, "extra": {"RS": (30.0, 43.0, 41.0, 56.0)}},  # western Russia: border regions, Crimea, Moscow
    "mideast": {"cc": {"IS", "GZ", "WE", "LE", "SY", "IZ", "IR", "JO"}},
    "redsea": {"cc": {"YM"}, "sea": (36.0, 10.0, 52.0, 21.0)},
    "eafrica": {"cc": {"SU", "OD", "SO", "CG", "ET", "ER"}},
    "asiapac": {"cc": {"BM"}},
}

# CAMEO event code -> app category (None = drop)
def category_for(code):
    if code.startswith("1952"):
        return "drone"
    if code.startswith("195"):
        return "airstrike"
    if code.startswith("194"):
        return "artillery"
    if code.startswith("183"):
        return "explosion"
    if code in ("190", "191", "192", "193", "196", "186", "202", "180"):
        return "ground"
    if code in ("201", "203"):
        return "humanitarian"
    if code.startswith("204"):
        return "explosion"
    return None

# Words in the article URL that sharpen the category
KEYWORDS = [
    ("missile", "missile"), ("ballistic", "missile"), ("rocket", "missile"),
    ("drone", "drone"), ("uav", "drone"), ("shahed", "drone"),
    ("shelling", "artillery"), ("artillery", "artillery"), ("mortar", "artillery"),
    ("airstrike", "airstrike"), ("air-strike", "airstrike"), ("bombing", "airstrike"),
    ("air-defen", "airdefence"), ("intercept", "airdefence"),
    ("ship", "naval"), ("vessel", "naval"), ("tanker", "naval"), ("navy", "naval"),
    ("explosion", "explosion"), ("blast", "explosion"),
]
SEVERITY = {"missile": 5, "airstrike": 4, "ground": 4, "drone": 3, "artillery": 3, "naval": 3, "explosion": 3, "airdefence": 2, "humanitarian": 2}
VERB = {
    "airstrike": "Airstrike reported", "missile": "Missile strike reported", "drone": "Drone attack reported",
    "artillery": "Shelling reported", "ground": "Fighting reported", "naval": "Naval incident reported",
    "airdefence": "Air defence activity reported", "explosion": "Explosion reported", "humanitarian": "Civilian harm reported",
}
ACRONYMS = {"rsf", "saf", "idf", "uk", "us", "un", "uav", "isis", "irgc", "hts", "sdf", "nato", "eu", "pkk"}
# Article types that mention violence without reporting a specific new incident
NOT_INCIDENT = re.compile(r"opinion|analysis|commentary|editorial|column|podcast|review|interview|explainer|anniversar|years-after|year-after|obituar|history|book|film|movie|documentary|tv-|sport|football|election|summit|peace-plan|ceasefire-talks|negotiat|sanction|economy|market|stocks|oil-price|fears|worry|warns|could|would|should|why-|how-|what-|who-|quiz|recap|week-in", re.I)
# A single-source report must look like an incident report
VIOLENT = re.compile(r"strike|attack|kill|dead|death|shell|drone|missile|rocket|clash|fight|bomb|explos|blast|raid|offensive|assault|shot|shoot|wound|injur|casualt|troops|front|battle|siege|ambush|intercept|militant|rebel|insurgent|captur|advance|retake|seize|gunmen|massacre", re.I)
STOP = {"html", "htm", "php", "aspx", "amp", "index", "news", "article", "story", "world", "en", "www"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url, tries=3):
    if url.startswith("file://"):
        with open(url[7:], "rb") as f:
            return f.read()
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "meridian-watch-feed/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            if "404" in str(e):
                break
            time.sleep(2 * (i + 1))
    raise last


def theatre_of(cc, lat, lon):
    for tid, t in THEATRES.items():
        if cc in t["cc"]:
            return tid
        box = t.get("extra", {}).get(cc)
        if box and box[0] <= lon <= box[2] and box[1] <= lat <= box[3]:
            return tid
        sea = t.get("sea")
        if not cc and sea and sea[0] <= lon <= sea[2] and sea[1] <= lat <= sea[3]:
            return tid
    return None


def slug_title(url):
    """Turn an article URL slug into a readable headline when it looks like one."""
    try:
        path = unquote(urlparse(url).path)
    except Exception:  # noqa: BLE001
        return None
    parts = [p for p in path.split("/") if p]
    best = ""
    for p in parts:
        p = re.sub(r"\.(html?|php|aspx|cms)$", "", p, flags=re.I)
        words = [w for w in re.split(r"[-_]+", p) if w]
        alpha = [w for w in words if re.fullmatch(r"[A-Za-z']+", w)]
        if len(alpha) >= 5 and len(alpha) >= 0.7 * len(words) and len(p) > len(best):
            best = " ".join(w for w in words if not re.fullmatch(r"[0-9a-f]{6,}|\d{5,}", w, flags=re.I))
    if not best:
        return None
    words = [w for w in best.split() if w.lower() not in STOP]
    if len(words) < 5:
        return None
    words = [w for w in words if not re.fullmatch(r"[\d.]*\d[\d.]*\.[\d.]+", w)]  # 1.500773600 style ids
    # "Yemen S Houthis" -> "Yemen's Houthis"
    joined = re.sub(r"\b(\w+) s\b", r"\1's", " ".join(words))
    words = joined.split()
    while words and re.fullmatch(r"\d+", words[-1]):
        words.pop()
    if len(words) < 5:
        return None
    small = {"a", "an", "the", "of", "in", "on", "at", "to", "for", "and", "or", "near", "over", "with", "by", "as", "from", "after", "into"}
    words = [w if (i and w.lower() in small) else (w.upper() if w.lower() in ACRONYMS else w[:1].upper() + w[1:]) for i, w in enumerate(words)]
    return " ".join(words)[:110].strip()


def place_name(full):
    return (full or "").split(",")[0].strip()


def parse_added(s):
    return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def rows_from_zip(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = z.namelist()[0]
        with z.open(name) as f:
            text = io.TextIOWrapper(f, encoding="utf-8", errors="replace")
            yield from csv.reader(text, delimiter="\t", quoting=csv.QUOTE_NONE)


def extract(blob):
    out = []
    for r in rows_from_zip(blob):
        if len(r) < 61:
            continue
        if r[C["root"]] not in ("18", "19", "20") or r[C["quad"]] != "4":
            continue
        gtype = r[C["geotype"]]
        if gtype not in ("4", "5"):  # world city / world ADM1
            continue
        try:
            lat, lon = float(r[C["lat"]]), float(r[C["lon"]])
        except ValueError:
            continue
        th = theatre_of(r[C["geocc"]], lat, lon)
        if not th:
            continue
        cat = category_for(r[C["code"]])
        if not cat:
            continue
        nsrc = int(r[C["sources"]] or 1)
        # The article's main (root) event, or something several outlets reported
        if r[C["isroot"]] != "1" and nsrc < 2:
            continue
        url = r[C["url"]].strip()
        path = urlparse(url).path
        if NOT_INCIDENT.search(path):
            continue
        if nsrc < 2 and not VIOLENT.search(path):
            continue
        low = url.lower()
        for kw, kcat in KEYWORDS:
            if kw in low:
                cat = kcat
                break
        try:
            added = parse_added(r[C["added"]])
        except ValueError:
            continue
        out.append({
            "theatre": th, "cat": cat, "lat": lat, "lon": lon, "approx": gtype == "5",
            "place": place_name(r[C["geoname"]]), "placeFull": r[C["geoname"]],
            "a1": r[C["a1name"]].title(), "a2": r[C["a2name"]].title(),
            "url": url, "added": added, "nsrc": int(r[C["sources"]] or 1), "narts": int(r[C["articles"]] or 1),
            "root": r[C["isroot"]] == "1", "gid": r[C["id"]],
        })
    return out


def confidence(distinct_domains, articles, approx):
    c = 0.32 + 0.11 * min(distinct_domains, 5) + 0.02 * min(articles, 10)
    if approx:
        c -= 0.08
    return round(max(0.25, min(0.95, c)), 2)


def cluster_key(e):
    bucket = int(e["added"].timestamp() // (6 * 3600))
    return (e["theatre"], e["cat"], round(e["lat"], 1), round(e["lon"], 1), bucket)


def merge(existing, raw):
    clusters = {ev["_key"]: ev for ev in existing}
    for e in raw:
        k = "|".join(map(str, cluster_key(e)))
        ev = clusters.get(k)
        dom = urlparse(e["url"]).netloc.replace("www.", "")
        if ev is None:
            title = slug_title(e["url"]) or f"{VERB[e['cat']]} near {e['place'] or 'unknown location'}"
            actors = " and ".join(x for x in (e["a1"], e["a2"]) if x)
            summary = f"{VERB[e['cat']]} in {e['placeFull'] or e['place']}"
            summary += f", involving {actors}." if actors else "."
            summary += " Automatically extracted from news coverage by the GDELT Project; open the sources to read the original reports."
            ev = clusters[k] = {
                "_key": k, "id": f"g{e['gid']}", "theatre": e["theatre"], "category": e["cat"],
                "title": title, "place": e["place"], "lat": round(e["lat"], 4), "lon": round(e["lon"], 4),
                "precision": "approx" if e["approx"] else "exact", "time": e["added"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "summary": summary, "sources": [], "_domains": [], "_articles": 0,
                "controlChange": False,
            }
        if dom and dom not in ev["_domains"]:
            ev["_domains"].append(dom)
            if len(ev["sources"]) < 6:
                ev["sources"].append({"name": dom, "url": e["url"]})
        ev["_articles"] += max(1, e["narts"])
        # a better-looking headline wins
        better = slug_title(e["url"])
        if better and ev["title"].startswith(tuple(VERB.values())):
            ev["title"] = better
        ev["confidence"] = confidence(len(ev["_domains"]), ev["_articles"], ev["precision"] == "approx")
    return list(clusters.values())


def file_times(last_ts, latest_ts):
    t = last_ts + timedelta(minutes=15)
    out = []
    while t <= latest_ts and len(out) < MAX_FILES_PER_RUN:
        out.append(t)
        t += timedelta(minutes=15)
    return out


def main():
    prev = {"events": [], "lastFile": None}
    if os.path.exists(OUT):
        try:
            with open(OUT, encoding="utf-8") as f:
                prev = json.load(f)
        except Exception as e:  # noqa: BLE001
            log("could not read previous events.json:", e)
    if prev.get("v") != FEED_VERSION:
        log("feed format changed: rebuilding from scratch")
        prev = {"events": [], "lastFile": None}
    existing = []
    for ev in prev.get("events", []):
        ev = dict(ev)
        ev.setdefault("_key", ev.get("k") or ev["id"])
        ev["_domains"] = [s["name"] for s in ev.get("sources", [])]
        ev["_articles"] = ev.get("articles", len(ev["_domains"]))
        existing.append(ev)

    latest_txt = fetch(f"{BASE}/lastupdate.txt").decode("utf-8", "replace")
    m = re.search(r"/(\d{14})\.export\.CSV\.zip", latest_txt)
    if not m:
        raise SystemExit("lastupdate.txt had no export file")
    latest = parse_added(m.group(1))
    last = parse_added(prev["lastFile"]) if prev.get("lastFile") else latest - timedelta(hours=BACKFILL_HOURS)
    todo = file_times(last, latest)
    log(f"latest {latest:%Y-%m-%d %H:%M}, processing {len(todo)} file(s)")

    raw, done, misses = [], prev.get("lastFile"), 0
    for t in todo:
        stamp = t.strftime("%Y%m%d%H%M%S")
        try:
            blob = fetch(f"{BASE}/{stamp}.export.CSV.zip")
            raw.extend(extract(blob))
        except Exception as e:  # noqa: BLE001
            misses += 1
            log("skip", stamp, e)
        done = stamp
    events = merge(existing, raw)

    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    events = [e for e in events if iso(e["time"]) >= cutoff]
    # Older single-source reports are the noisiest: keep them for 48 h only
    two_days = datetime.now(timezone.utc) - timedelta(hours=48)
    def keep(e):
        return len(e["_domains"]) >= 2 or iso(e["time"]) >= two_days
    events = [e for e in events if keep(e)]
    # One story, one pin: the same headline coded at several places keeps its best-sourced location
    best = {}
    for e in events:
        norm = re.sub(r"[^a-z]", "", e["title"].lower())[:48]
        if e["title"].startswith(tuple(VERB.values())):
            norm = e["_key"]  # template titles are per place already
        day = iso(e["time"]).strftime("%Y%m%d")
        k = (e["theatre"], norm, day)
        cur = best.get(k)
        if cur is None:
            best[k] = e
            continue
        win, lose = (e, cur) if (len(e["_domains"]), e["precision"] == "exact") > (len(cur["_domains"]), cur["precision"] == "exact") else (cur, e)
        for src in lose["sources"]:
            if src["name"] not in win["_domains"]:
                win["_domains"].append(src["name"])
                if len(win["sources"]) < 6:
                    win["sources"].append(src)
        win["_articles"] += lose["_articles"]
        win["confidence"] = confidence(len(win["_domains"]), win["_articles"], win["precision"] == "approx")
        best[k] = win
    events = list(best.values())
    events.sort(key=lambda e: e["time"], reverse=True)
    events = events[:MAX_EVENTS]

    clean = []
    for e in events:
        c = {k: v for k, v in e.items() if not k.startswith("_")}
        c["k"] = e["_key"]
        c["articles"] = e["_articles"]
        clean.append(c)
    out = {
        "v": FEED_VERSION,
        "source": "GDELT Project 2.0 Event Database (automated news coding), filtered by Meridian Watch",
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lastFile": done,
        "count": len(clean),
        "events": clean,
    }
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)
    log(f"wrote {len(clean)} events ({len(raw)} new raw rows, {misses} missing files)")


if __name__ == "__main__":
    main()
