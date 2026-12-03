#!/usr/bin/env python3
"""
map_sync — verify Berkeley Mobile's Firestore map data against authoritative
campus sources and propose additions / updates / removals (issue #596).

Design goals
  * fast: every source is fetched concurrently; a full run is a handful of
    HTTP requests and finishes in a few seconds.
  * stdlib only: runs unchanged in GitHub Actions, Cloud Functions (Python
    runtime), or on a laptop.
  * dry-run by default: produces a diff report (JSON + Markdown). Writing back
    to Firestore is a separate, explicit step that only touches a staging
    collection / review flow — nothing is ever deleted automatically.

Usage
  python3 map_sync.py --out report            # writes report.json + report.md
  python3 map_sync.py --only gir,mpd          # subset of checks

Firestore is read through the public REST endpoint with the iOS app's
(public) web API key, passed via the FIREBASE_API_KEY env var or read from
berkeley-mobile/GoogleService-Info.plist when running inside this repo.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import difflib
import html
import json
import math
import os
import plistlib
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path

UA = "berkeley-mobile-map-sync/0.1 (+https://github.com/asuc-octo/berkeley-mobile-ios)"
PROJECT = "berkeley-mobile"
ARCGIS = "https://services8.arcgis.com/xO7xc7eouQslhc8a/arcgis/rest/services"
# Campus + Southside/Northside/Downtown; scopes city-wide feeds (bike share).
CAMPUS_BBOX = (37.862, -122.274, 37.879, -122.247)  # (lat_min, lon_min, lat_max, lon_max)


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

def get(url: str, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def get_json(url: str):
    return json.loads(get(url))


def html_lines(raw: bytes) -> list[str]:
    s = raw.decode("utf-8", "replace")
    s = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", "", s)
    s = re.sub(r"<[^>]+>", "\n", s)
    s = html.unescape(s).replace("’", "'").replace("\xa0", " ")
    return [ln.strip() for ln in s.split("\n") if ln.strip()]


def arcgis_geojson(layer: str) -> list[dict]:
    q = urllib.parse.urlencode({"where": "1=1", "outFields": "*", "outSR": 4326, "f": "geojson"})
    return get_json(f"{ARCGIS}/{layer}/query?{q}")["features"]


# --------------------------------------------------------------------------- #
# Geometry / text helpers
# --------------------------------------------------------------------------- #

def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def eloc(e: dict) -> tuple[float, float] | None:
    """Firestore lat/lon, tolerating the string-typed values some old docs have."""
    try:
        return float(e["latitude"]), float(e["longitude"])
    except (KeyError, TypeError, ValueError):
        return None


def in_bbox(lat: float, lon: float, box=CAMPUS_BBOX) -> bool:
    return box[0] <= lat <= box[2] and box[1] <= lon <= box[3]


_STOP = {"the", "at", "of", "and", "cafe", "café", "room", "hall", "building", "uc", "berkeley", "lactation", "mpd", "gn", "lyft", "bike"}


def norm(s: str | None) -> str:
    s = (s or "").lower().replace("&", " and ").replace("é", "e")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return " ".join(s.split())


def name_sim(a: str | None, b: str | None) -> float:
    ta = [t for t in norm(a).split() if t not in _STOP]
    tb = [t for t in norm(b).split() if t not in _STOP]
    if not ta or not tb:
        return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()
    seq = difflib.SequenceMatcher(None, " ".join(sorted(ta)), " ".join(sorted(tb))).ratio()
    jac = len(set(ta) & set(tb)) / len(set(ta) | set(tb))
    return max(seq, jac)


_ABBR = {"street": "st", "avenue": "ave", "road": "rd", "way": "way", "drive": "dr", "lane": "ln", "boulevard": "blvd"}


def addr_key(s: str | None) -> str:
    """'2415 Bowditch Street, Berkeley CA' -> '2415 bowditch st' (ignores city/zip/parentheticals)."""
    s = re.sub(r"\(.*?\)", " ", s or "")
    m = re.search(r"\b\d+[A-Za-z]?\s+[A-Za-z][^,\n]*", s)  # first "<number> <street>" segment
    s = m.group(0) if m else s.split(",")[0].split("\n")[0]
    toks = [_ABBR.get(t, t) for t in norm(s).split()]
    return " ".join(toks[:3])


def contains_tokens(ref: str, name: str | None) -> bool:
    a = {t for t in norm(ref).split() if t not in _STOP}
    return bool(a) and a <= set(norm(name).split())


def polygon_centroid(geom: dict) -> tuple[float, float] | None:
    if not geom:
        return None
    if geom["type"] == "Point":
        lon, lat = geom["coordinates"][:2]
        return lat, lon
    rings = geom["coordinates"] if geom["type"] == "Polygon" else [r for p in geom["coordinates"] for r in p]
    pts = [pt for ring in rings[:1] for pt in ring]
    if not pts:
        return None
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class Candidate:
    """A map entry as described by an authoritative source."""
    tag: str
    name: str
    lat: float | None
    lon: float | None
    source: str
    key: str | None = None            # stable id in the source (GISID, station_id…)
    fields: dict = field(default_factory=dict)   # Firestore-shaped fields to propose

    @property
    def loc(self):
        return None if self.lat is None else (self.lat, self.lon)


@dataclass
class Finding:
    kind: str          # update | new | stale | lint | missing_metadata
    tag: str
    name: str
    detail: str
    doc_id: str | None = None
    source: str | None = None
    proposed: dict | None = None


# --------------------------------------------------------------------------- #
# Firestore (read-only, public REST)
# --------------------------------------------------------------------------- #

def _fs_value(v: dict):
    t, x = next(iter(v.items()))
    if t == "mapValue":
        return {k: _fs_value(y) for k, y in x.get("fields", {}).items()}
    if t == "arrayValue":
        return [_fs_value(y) for y in x.get("values", [])]
    if t == "integerValue":
        return int(x)
    if t == "nullValue":
        return None
    return x


def firestore_collection(name: str, api_key: str) -> list[dict]:
    out, tok = [], ""
    base = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents/{urllib.parse.quote(name)}"
    while True:
        q = {"pageSize": 300, "key": api_key}
        if tok:
            q["pageToken"] = tok
        d = get_json(f"{base}?{urllib.parse.urlencode(q)}")
        for doc in d.get("documents", []):
            r = {k: _fs_value(v) for k, v in doc.get("fields", {}).items()}
            r["_id"] = doc["name"].rsplit("/", 1)[1]
            r["_updated"] = doc["updateTime"]
            out.append(r)
        tok = d.get("nextPageToken")
        if not tok:
            return out


def find_api_key() -> str:
    if os.environ.get("FIREBASE_API_KEY"):
        return os.environ["FIREBASE_API_KEY"]
    plist = Path(__file__).resolve().parents[2] / "berkeley-mobile" / "GoogleService-Info.plist"
    with open(plist, "rb") as f:
        return plistlib.load(f)["API_KEY"]


# --------------------------------------------------------------------------- #
# Sources — each returns list[Candidate]. Keep them small & independent so a
# broken page only disables one check.
# --------------------------------------------------------------------------- #

def src_buildings() -> list[dict]:
    """Facilities Services building inventory (603 buildings, lat/lon, address).
    Used as a gazetteer for geocoding and for 'building no longer exists' lint."""
    q = urllib.parse.urlencode({
        "where": "1=1", "returnGeometry": "false", "f": "json",
        "outFields": "GISID,BuildingLongName,BuildingShortName,Address,Latitude,Longitude",
    })
    feats = get_json(f"{ARCGIS}/FS_Buildings/FeatureServer/0/query?{q}")["features"]
    return [f["attributes"] for f in feats if f["attributes"].get("Latitude")]


def _split_rooms(s: str | None) -> list[str]:
    if not s:
        return []
    s = re.sub(r"(?i)(single|multi)\s*:", ",", s)
    return [r.strip() for r in re.split(r"[,\n;]+", s) if r.strip()]


def src_gir() -> list[Candidate]:
    """Gender-inclusive restrooms per building — Facilities' Restrooms_by_Building
    layer (backs restrooms.berkeley.edu)."""
    out = []
    for f in arcgis_geojson("Restrooms_by_Building/FeatureServer/21"):
        p = f["properties"]
        acc, nonacc = _split_rooms(p.get("ada_incl_all")), _split_rooms(p.get("incl_nonada_all"))
        if not acc and not nonacc:
            continue
        c = polygon_centroid(f["geometry"])
        out.append(Candidate(
            tag="Gender Inclusive Restrooms", name=p["BuildingLongName"], lat=c[0], lon=c[1],
            source="facilities:Restrooms_by_Building", key=str(p["GISID"]),
            fields={"accessibleGIRs": acc, "nonAccessibleGIRs": nonacc,
                    "address": p["BuildingLongName"]}))
    return out


_MPD_TYPE = {"women": "Female", "men": "Male", "gender inclusive": "Gender-Neutral", "all gender": "Gender-Neutral"}


def _floor(room: str) -> str:
    """'4th floor' -> '4', '3127' -> '3', '226D' -> '2'; 1–2 digit rooms are basement/ground → unknown."""
    m = re.match(r"(?i)(\d+)(st|nd|rd|th)\s+floor", room) or re.match(r"(\d)\d{2,}[A-Za-z]?$", room)
    return m.group(1) if m else ""


def src_mpd() -> list[Candidate]:
    """Free menstrual-product dispensers — Facilities' Menstrual_Equity_Site layer.
    BuildingName is often blank, so names are resolved via BuildingGISID → FS_Buildings."""
    bld = {str(b["GISID"]): b for b in src_buildings()}
    out = []
    for f in arcgis_geojson("Menstrual_Equity_Site/FeatureServer/27"):
        p = f["properties"]
        rooms = []
        for line in (p.get("Locations") or "").splitlines():
            m = re.match(r"\s*([A-Za-z' -]+?)(?:'s)? restr?o?o?ms?\s*:\s*(.+)", line, re.I)  # sic: "restrom"
            if not m:
                continue
            kind = _MPD_TYPE.get(m.group(1).lower().replace("'s", "").strip(), m.group(1))
            for rn in _split_rooms(m.group(2)):
                rooms.append({"bathroomType": kind, "roomNumber": rn, "floorName": _floor(rn),
                              "productType": "Pads and Tampons"})
        if not rooms:
            continue  # nameless / room-less features are unfinished records in the source
        c = polygon_centroid(f["geometry"])
        b = bld.get(str(p.get("BuildingGISID"))) or nearest_building(c, bld.values()) or {}
        bname = p.get("BuildingName") or b.get("BuildingLongName") or f"unknown building ({c[0]:.5f}, {c[1]:.5f})"
        out.append(Candidate(
            tag="Menstrual Products", name=f"MPD @ {bname}", lat=c[0], lon=c[1],
            source="facilities:Menstrual_Equity_Site", key=str(b.get("GISID") or p.get("BuildingGISID")),
            fields={"rooms": rooms, "address": b.get("Address") or bname}))
    return out


def src_bikes() -> list[Candidate]:
    """Bay Wheels (operated by Lyft) GBFS station feed, scoped to campus."""
    stations = get_json("https://gbfs.baywheels.com/gbfs/en/station_information.json")["data"]["stations"]
    return [Candidate(tag="Lyft Bike", name=f"Bay Wheels @ {s['name']}", lat=s["lat"], lon=s["lon"],
                      source="gbfs:baywheels", key=s["station_id"],
                      fields={"address": s["name"]})
            for s in stations if in_bbox(s["lat"], s["lon"])]


def src_counseling() -> list[Candidate]:
    """UHS / CAPS satellite counseling offices (h2 per office)."""
    raw = get("https://uhs.berkeley.edu/counseling/about/satellite-offices").decode("utf-8", "replace")
    body = raw.split("Counseling Satellite Locations", 1)[-1]
    out = []
    for name in re.findall(r"<h2>\s*([^<]{3,80}?)\s*</h2>", body):
        name = html.unescape(name).strip()
        out.append(Candidate(tag="Mental Health", name=ALIASES.get(name, name), lat=None, lon=None,
                             source="uhs:satellite-offices", fields={"display_name": name}))
    # The main CAPS office (Tang Center) isn't a "satellite" but is always valid.
    out.append(Candidate(tag="Mental Health", name="Tang Urgent Counseling", lat=None, lon=None,
                         source="uhs:caps-main", fields={"address": "2222 Bancroft Way"}))
    return out


def src_cal_dining() -> list[Candidate]:
    """Cal Dining locations page — numbered list 'N. Name (status) : address, X miles…'."""
    L = html_lines(get("https://dining.berkeley.edu/locations/"))
    text = "\n".join(L)
    out = []
    pat = re.compile(r"(?m)^(\d{1,2})\.\n(.+?)\n(?:\((Temporarily closed|Closed)\)\n)?:\s*(.+)$")
    for _, name, status, addr in pat.findall(text):
        addr = re.sub(r",\s*[\d.]+ miles? from Sather Gate", "", addr).strip()
        # Page quirk: "The Golden Bear\n: Café 2 Sather Road" — move leading words before a number into the name.
        m = re.match(r"^([A-Za-zé]+)\s+(\d.*)$", addr)
        if m:
            name, addr = f"{name} {m.group(1)}", m.group(2)
        out.append(Candidate(tag="Dining Hall", name=name.strip(), lat=None, lon=None,
                             source="caldining:locations",
                             fields={"address": addr, "status": status or "open"}))
    return out


_NOT_NAME = re.compile(r"(?i)^(hours|location|monday|tuesday|tues|fri|sat|sun|summer|\*|use your|flex|check|click|learn|visit|stay|uc berkeley|\d)")


def src_student_union() -> list[Candidate]:
    """ASUC Student Union food vendors (MLK / Eshleman). The page has no
    semantic headings, so segment on the 'Location' marker each card ends with."""
    L = html_lines(get("https://studentunion.berkeley.edu/food/"))
    try:
        L = L[L.index("Dine in Our Union") + 2:]
    except ValueError:
        return []
    out, start = [], 0
    for i, ln in enumerate(L):
        if ln.rstrip(":").lower() == "location":
            block = L[start:i]
            name = next((b for b in block if len(b) <= 40 and not _NOT_NAME.match(b)), None)
            where = L[i + 1] if i + 1 < len(L) else ""
            if name and not re.search(r"(?i)menu|catering|pantry", name) \
                    and norm(name) not in {norm(c.name) for c in out}:
                out.append(Candidate(tag="Cafe", name=name.rstrip(" &|"), lat=None, lon=None,
                                     source="asuc:studentunion-food", fields={"address": where}))
            start = i + 3  # skip location line + "UC Berkeley"
    return out


# Source name -> name used in Firestore, where they differ beyond fuzzy matching.
ALIASES = {"Berkeley Law": "Law School", "College of Engineering": "Bechtel Engineering Center"}

SOURCES = {
    "gir": src_gir,
    "mpd": src_mpd,
    "bikes": src_bikes,
    "counseling": src_counseling,
    "dining": src_cal_dining,
    "su_food": src_student_union,
}


# --------------------------------------------------------------------------- #
# Matching & diffing
# --------------------------------------------------------------------------- #

def nearest_building(loc, buildings, max_m=60.0):
    best, bd = None, max_m
    for b in buildings:
        d = haversine_m(loc, (b["Latitude"], b["Longitude"]))
        if d < bd:
            best, bd = b, d
    return best


# Substring of a source name/address -> Facilities building that houses it.
HINTS = {
    "mlk": "Martin Luther King Junior Student Union",
    "multicultural center": "Martin Luther King Junior Student Union",
    "eshleman": "Eshleman Hall",
    "undocumented student program": "Cesar E. Chavez Student Center",
}
GEOCODE_BBOX = (37.85, -122.285, 37.895, -122.225)  # never geocode to off-campus field stations


def geocode(name: str, buildings) -> dict | None:
    buildings = [b for b in buildings if in_bbox(b["Latitude"], b["Longitude"], GEOCODE_BBOX)]
    for hint, bname in HINTS.items():
        if hint in norm(name):
            hit = next((b for b in buildings if name_sim(bname, b["BuildingLongName"]) >= 0.9), None)
            if hit:
                return hit
    ak = addr_key(name)
    if re.match(r"\d+ \w", ak):
        for b in buildings:
            if addr_key(b.get("Address")) == ak:
                return b
    best, bs = None, 0.0
    for b in buildings:
        s = max(name_sim(name, b["BuildingLongName"]), name_sim(name, b.get("BuildingShortName")))
        if s > bs:
            best, bs = b, s
    return best if bs >= 0.8 else None


def match(existing: list[dict], cands: list[Candidate], *, max_m: float, min_sim: float,
          by_building=None) -> tuple[list[tuple[dict, Candidate, float]], list[dict], list[Candidate]]:
    """Greedy one-to-one matching on (building id | distance | name similarity)."""
    pairs = []
    for e in existing:
        el = eloc(e)
        ebld = by_building(el) if (by_building and el) else None
        for c in cands:
            same_bld = bool(ebld and c.key and str(ebld["GISID"]) == c.key)
            sim = name_sim(e.get("name"), c.name)
            d = haversine_m(el, c.loc) if (el and c.loc) else None
            near = d is not None and d <= max_m
            # "Tan Hall" ~ "Tan Kah Kee Hall"
            contained = (d is None or d < 250) and (contains_tokens(e.get("name", ""), c.name)
                                                     or contains_tokens(c.name, e.get("name", "")))
            if not (same_bld or (near and sim >= min_sim * 0.5) or sim >= min_sim or (contained and d is not None)):
                continue
            # Every signal adds up, so "same building AND same name" beats "same building" alone.
            score = (1.0 if same_bld else 0) + sim + (0.4 * (1 - d / max_m) if near else 0) + (0.3 if contained else 0)
            pairs.append((score, e, c))
    pairs.sort(key=lambda t: -t[0])
    used_e, used_c, matched = set(), set(), []
    for score, e, c in pairs:
        if e["_id"] in used_e or id(c) in used_c:
            continue
        used_e.add(e["_id"]); used_c.add(id(c))
        matched.append((e, c, score))
    return (matched,
            [e for e in existing if e["_id"] not in used_e],
            [c for c in cands if id(c) not in used_c])


def diff_fields(e: dict, c: Candidate, keys) -> dict:
    out = {}
    for k in keys:
        ev, cv = e.get(k), c.fields.get(k)
        if cv is None:
            continue
        if k == "rooms":
            key = lambda r: (r.get("bathroomType"), str(r.get("roomNumber")).replace(" ", ""))
            if sorted(map(key, ev or [])) != sorted(map(key, cv)):
                old_floor = {key(r): r.get("floorName") for r in ev or []}
                floor_by_room = {key(r)[1]: r.get("floorName") for r in ev or []}
                merged = [{**r, "floorName": old_floor.get(key(r)) or floor_by_room.get(key(r)[1]) or r["floorName"]}
                          for r in cv]
                out[k] = {"old": ev, "new": merged}
        elif isinstance(cv, list):
            canon = lambda xs: sorted(json.dumps(x, sort_keys=True).replace("*", "").replace(" ", "") for x in xs or [])
            if canon(ev) != canon(cv):
                out[k] = {"old": ev, "new": cv}
        elif k == "address":
            if addr_key(ev) != addr_key(cv) and re.match(r"\d", addr_key(cv)):
                out[k] = {"old": ev, "new": cv}
        elif norm(str(ev)) != norm(str(cv)):
            out[k] = {"old": ev, "new": cv}
    if c.loc and not eloc(e):
        out["location"] = {"old": [e.get("latitude"), e.get("longitude")], "new": list(c.loc), "moved_m": None}
    elif c.loc and eloc(e):
        d = haversine_m(eloc(e), c.loc)
        if d > 75:
            out["location"] = {"old": list(eloc(e)), "new": list(c.loc), "moved_m": round(d)}
    return out


def reconcile(tag: str, existing, cands, findings, *, keys, max_m=60, min_sim=0.75,
              by_building=None, buildings=None, scope_existing=None):
    if scope_existing:
        existing = [e for e in existing if scope_existing(e)]
    matched, stale, new = match(existing, cands, max_m=max_m, min_sim=min_sim, by_building=by_building)
    for e, c, _ in matched:
        d = diff_fields(e, c, keys)
        if d:
            findings.append(Finding("update", tag, e.get("name", e["_id"]), json.dumps(d, default=str)[:400],
                                    doc_id=e["_id"], source=c.source, proposed=d))
    for e in stale:
        findings.append(Finding("stale", tag, e.get("name", e["_id"]),
                                f"not found in source; last edited {e['_updated'][:10]}",
                                doc_id=e["_id"], source=cands[0].source if cands else None))
    for c in new:
        if c.lat is None and buildings:
            b = geocode(c.name, buildings) or geocode(c.fields.get("address") or "", buildings)
            if b:
                c.lat, c.lon = b["Latitude"], b["Longitude"]
                c.fields.setdefault("address", b.get("Address"))
        proposed = {"tag": tag, "name": c.name, "latitude": c.lat, "longitude": c.lon, **c.fields}
        findings.append(Finding("new", tag, c.name,
                                "geocoded" if c.lat is not None else "needs manual geocode",
                                source=c.source, proposed=proposed))


HOURS_MATTER = {"Cafe", "Store", "Mental Health", "Rest", "Printer"}


def lint(markers, buildings, findings):
    """Source-independent data-quality checks."""
    seen = {}
    bnames = [b["BuildingLongName"] for b in buildings] + [b["BuildingShortName"] or "" for b in buildings]
    for m in markers:
        nm, tag = m.get("name", ""), m.get("tag")
        if "�" in nm or "�" in str(m.get("address", "")):
            findings.append(Finding("lint", tag, nm, "mojibake (U+FFFD) in name/address", doc_id=m["_id"]))
        if any(k.endswith(" ") for k in m):
            findings.append(Finding("lint", tag, nm, f"field with trailing space: {[k for k in m if k.endswith(' ')]}", doc_id=m["_id"]))
        loc = eloc(m)
        if loc is None or not in_bbox(*loc, (37.75, -122.45, 37.95, -122.15)):
            findings.append(Finding("lint", tag, nm, "missing/non-numeric coordinates or outside Berkeley area", doc_id=m["_id"]))
        elif isinstance(m.get("latitude"), str):
            findings.append(Finding("lint", tag, nm, "latitude/longitude stored as strings (MapDataSource drops these)", doc_id=m["_id"]))
        hrs = m.get("open_close_array") or []
        if tag in HOURS_MATTER and hrs and all(h.get("open_time") == h.get("close_time") for h in hrs):
            findings.append(Finding("lint", tag, nm, "hours are placeholder (open == close every day)", doc_id=m["_id"]))
        key = (tag, norm(nm))
        if key in seen:
            findings.append(Finding("lint", tag, nm, f"duplicate name (also {seen[key]})", doc_id=m["_id"]))
        seen[key] = m["_id"]
        # A building that no longer exists in Facilities' inventory (e.g. demolished Tolman Hall).
        refs = {r for txt in (nm, str(m.get("address", ""))) for r in re.findall(r"((?:[A-Z][A-Za-z.']+ ){1,3}Hall)\b", txt)}
        for ref in refs:
            if not any(contains_tokens(ref, b) for b in bnames) and max(name_sim(ref, b) for b in bnames) < 0.8:
                findings.append(Finding("lint", tag, nm, f"references '{ref}', not in Facilities building inventory", doc_id=m["_id"]))


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def run(only: set[str] | None):
    t0 = time.time()
    key = find_api_key()
    jobs = {
        "markers": lambda: firestore_collection("Map Marker", key),
        "dining_meta": lambda: firestore_collection("Dining Halls", key),
        "dining_v2": lambda: firestore_collection("Dining Halls V2", key),
        "buildings": src_buildings,
        **{k: v for k, v in SOURCES.items() if not only or k in only},
    }
    results, errors = {}, {}
    with cf.ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futs = {ex.submit(fn): name for name, fn in jobs.items()}
        for f in cf.as_completed(futs):
            name = futs[f]
            try:
                results[name] = f.result()
            except Exception as e:  # one broken source must not sink the run
                errors[name] = repr(e)
    fetched = time.time() - t0

    markers, buildings = results["markers"], results["buildings"]
    by_tag = lambda t: [m for m in markers if m.get("tag") == t]
    nb = lambda loc: nearest_building(loc, buildings)
    F: list[Finding] = []

    if "gir" in results:
        reconcile("Gender Inclusive Restrooms", by_tag("Gender Inclusive Restrooms"), results["gir"], F,
                  keys=["accessibleGIRs", "nonAccessibleGIRs"], by_building=nb, max_m=40)
    if "mpd" in results:
        reconcile("Menstrual Products", by_tag("Menstrual Products"), results["mpd"], F,
                  keys=["rooms"], by_building=nb, max_m=40)
    if "bikes" in results:
        reconcile("Lyft Bike", by_tag("Lyft Bike"), results["bikes"], F, keys=[], max_m=50, min_sim=0.7)
    if "counseling" in results:
        reconcile("Mental Health", by_tag("Mental Health"), results["counseling"], F, keys=[],
                  min_sim=0.6, buildings=buildings)
    if "su_food" in results:
        reconcile("Cafe", by_tag("Cafe"), results["su_food"], F, keys=[], min_sim=0.7, buildings=buildings,
                  scope_existing=lambda e: re.search(r"(?i)martin luther|mlk|eshleman|student union|24[69]5 bancroft",
                                                     str(e.get("address", ""))))
    if "dining" in results:
        meta = {norm(d["name"]): d for d in results["dining_meta"]}
        cands = results["dining"]
        for c in cands:
            if c.fields.get("status") != "open":
                F.append(Finding("update", "Dining Hall", c.name, f"Cal Dining lists as '{c.fields['status']}'",
                                 source=c.source))
        reconcile("Dining Hall", results["dining_meta"], cands, F, keys=["address"], min_sim=0.6)
        # V2 docs are written nightly by the existing scraper; the map/detail view
        # needs a matching 'Dining Halls' doc for address + coordinates.
        for v in results["dining_v2"]:
            if norm(v["_id"]) not in meta:
                F.append(Finding("missing_metadata", "Dining Hall", v["_id"],
                                 "in 'Dining Halls V2' (scraped) but no 'Dining Halls' doc → no address/lat/lon in app",
                                 doc_id=v["_id"], source="firestore"))
            elif v.get("scrapedAt", "")[:10] < time.strftime("%Y-%m-%d", time.gmtime(time.time() - 14 * 86400)):
                F.append(Finding("lint", "Dining Hall", v["_id"], f"scraper hasn't refreshed since {v.get('scrapedAt', '')[:10]}",
                                 doc_id=v["_id"]))

    lint(markers, buildings, F)

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "timing_s": {"fetch": round(fetched, 2), "total": round(time.time() - t0, 2)},
        "counts": {"markers": len(markers), "buildings": len(buildings),
                   **{k: len(v) for k, v in results.items() if k in SOURCES}},
        "source_errors": errors,
        "findings": [asdict(f) for f in F],
    }


def to_markdown(rep: dict) -> str:
    from collections import Counter, defaultdict
    F = rep["findings"]
    out = [f"# Map data sync report — {rep['generated_at']}",
           f"Fetched {sum(v for k, v in rep['counts'].items() if k not in ('markers', 'buildings'))} source records "
           f"+ {rep['counts']['markers']} Firestore markers in {rep['timing_s']['fetch']}s "
           f"(total {rep['timing_s']['total']}s).", ""]
    if rep["source_errors"]:
        out += ["**Source errors:** " + ", ".join(f"`{k}`: {v}" for k, v in rep["source_errors"].items()), ""]
    c = Counter((f["tag"], f["kind"]) for f in F)
    tags = sorted({t for t, _ in c})
    kinds = ["update", "new", "stale", "missing_metadata", "lint"]
    out += ["| Category | " + " | ".join(kinds) + " |", "|---" * (len(kinds) + 1) + "|"]
    out += [f"| {t} | " + " | ".join(str(c.get((t, k), "")) for k in kinds) + " |" for t in tags]
    groups = defaultdict(list)
    for f in F:
        groups[(f["kind"], f["tag"])].append(f)
    for kind in kinds:
        for (k, t), fs in sorted(groups.items()):
            if k != kind:
                continue
            out += ["", f"## {kind} — {t} ({len(fs)})"]
            out += [f"- **{f['name']}** — {f['detail']}" + (f" (`{f['doc_id']}`)" if f.get("doc_id") else "") for f in fs]
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- #
# Change set (consumed by apply_changeset.py)
# --------------------------------------------------------------------------- #

MAP_COLLECTION = "Map Marker"
# Which source-owned fields an "update" may write, per tag. Everything else on a doc is left alone.
WRITABLE = {"accessibleGIRs", "nonAccessibleGIRs", "rooms"}
# Fields copied onto new docs, per tag (besides tag/name/address/latitude/longitude).
NEW_FIELDS = {
    "Gender Inclusive Restrooms": ["accessibleGIRs", "nonAccessibleGIRs"],
    "Menstrual Products": ["rooms"],
}
NEW_ID = {
    "Gender Inclusive Restrooms": lambda n: f"GN @ {n}",
    "Lyft Bike": lambda n: n,
}


def _new_doc(tag: str, p: dict) -> tuple[str, dict]:
    name = p["name"]
    if tag == "Lyft Bike":  # keep the existing naming convention the app already shows
        name = re.sub(r"^Bay Wheels @ ", "Lyft Bike @ ", name)
    doc = {"tag": tag, "name": name, "address": p.get("address") or name,
           "latitude": float(p["latitude"]), "longitude": float(p["longitude"])}
    for k in NEW_FIELDS.get(tag, []):
        if p.get(k) is not None:
            doc[k] = p[k]
    if tag == "Lyft Bike":
        doc["description"] = "Bay Wheels bike share station"
    doc_id = NEW_ID.get(tag, lambda n: n)(name).replace("/", "-").strip()
    return doc_id, doc


def build_changeset(rep: dict) -> dict:
    """Turn Map Marker findings into concrete Firestore operations.
    Dining findings live in other collections and are reported, not applied."""
    ops = {"collection": MAP_COLLECTION, "generated_at": rep["generated_at"],
           "delete": [], "update": [], "add": [], "skipped": []}
    used_ids = set()
    for f in rep["findings"]:
        tag, kind, p = f["tag"], f["kind"], f.get("proposed") or {}
        if tag == "Dining Hall" or kind not in ("new", "update", "stale"):
            if kind in ("new", "update", "stale", "missing_metadata"):
                ops["skipped"].append({"tag": tag, "name": f["name"], "reason": f"{kind}: not a Map Marker doc"})
            continue
        if kind == "stale":
            ops["delete"].append({"id": f["doc_id"], "name": f["name"], "tag": tag, "reason": f["detail"]})
        elif kind == "update":
            sets = {k: v["new"] for k, v in p.items() if k in WRITABLE}
            if "location" in p:
                sets["latitude"], sets["longitude"] = map(float, p["location"]["new"])
            if sets:
                ops["update"].append({"id": f["doc_id"], "name": f["name"], "tag": tag, "set": sets})
        elif kind == "new":
            if p.get("latitude") is None:
                ops["skipped"].append({"tag": tag, "name": f["name"], "reason": "new, but no coordinates"})
                continue
            doc_id, doc = _new_doc(tag, p)
            if doc_id in used_ids:
                ops["skipped"].append({"tag": tag, "name": f["name"], "reason": f"duplicate id {doc_id!r}"})
                continue
            used_ids.add(doc_id)
            ops["add"].append({"id": doc_id, "tag": tag, "doc": doc})
    return ops


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="map_sync_report", help="output path prefix (writes .json and .md)")
    ap.add_argument("--only", help=f"comma-separated subset of {','.join(SOURCES)}")
    ap.add_argument("--changeset", help="also write the Firestore operations to this JSON path")
    a = ap.parse_args()
    rep = run(set(a.only.split(",")) if a.only else None)
    Path(a.out + ".json").write_text(json.dumps(rep, indent=1, default=str))
    Path(a.out + ".md").write_text(to_markdown(rep))
    if a.changeset:
        cs = build_changeset(rep)
        Path(a.changeset).write_text(json.dumps(cs, indent=1, ensure_ascii=False))
        print({k: len(cs[k]) for k in ("delete", "update", "add", "skipped")})
    print(json.dumps({k: rep[k] for k in ("timing_s", "counts", "source_errors")}, indent=1))
    from collections import Counter
    print(Counter(f["kind"] for f in rep["findings"]))


if __name__ == "__main__":
    sys.exit(main())
