"""Official weather warnings of Japan, Argentina, New Zealand and Thailand, one small JSON file per country.

The national services publish their warnings as many separate files (Argentina: about 300 CAP
files, Japan: one message per forecast office), too many for a phone. This script, run with the
radar job, reads them and writes `alerts/<cc>.json`: the warnings that are in force, each with
the outlines of its area (Argentina, Thailand) or the JMA municipality codes it covers (Japan).
The app downloads its country's file and finds the user's place on the phone, so no position is
ever sent anywhere.

Sources and terms:
- Japan: Japan Meteorological Agency (気象庁) disaster-prevention XML (www.data.jma.go.jp),
  JMA website terms: free reuse, commercial included, naming JMA and saying the data was edited.
- Argentina: Servicio Meteorológico Nacional (SMN) CAP feed, CC BY 4.0.
- Thailand: Thai Meteorological Department (TMD) CAP feed, public domain.
- New Zealand: MetService public CAP feed, CC BY 4.0 (warnings passed on unmodified, MetService named).

Usage: python tools/build_alerts.py <out dir> [previous site URL]
A country whose service fails keeps the previous file (the app ignores files older than 6 hours).
"""
import concurrent.futures
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

UA = "ombrio-radar alerts (+https://github.com/azbenet/ombrio-radar)"
REBUILD_AFTER_S = 9 * 60  # the radar job runs every 5 minutes; the warnings are rebuilt every 10
TOLERANCE = 0.01  # outline simplification, degrees (about 1 km)


def get(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child(el, name):
    for c in el:
        if local(c.tag) == name:
            return c
    return None


def children(el, name):
    return [c for c in el if local(c.tag) == name]


def text(el, name):
    c = child(el, name) if el is not None else None
    return (c.text or "").strip() if c is not None and c.text else ""


def ms(s):
    if not s:
        return None
    try:
        return int(dt.datetime.fromisoformat(s.strip().replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


# ---------- outlines ----------

def simplify(pts, tol):
    """Douglas-Peucker on [(lat, lon)], keeping the ring closed."""
    if len(pts) < 4:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (ay, ax), (by, bx) = pts[a], pts[b]
        dx, dy = bx - ax, by - ay
        n = (dx * dx + dy * dy) ** 0.5
        best, at = -1.0, -1
        for i in range(a + 1, b):
            py, px = pts[i]
            d = abs(dy * (px - ax) - dx * (py - ay)) / n if n else ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
            if d > best:
                best, at = d, i
        if best > tol:
            keep[at] = True
            stack += [(a, at), (at, b)]
    out = [p for p, k in zip(pts, keep) if k]
    return out if len(out) >= 4 else pts


def polygon(s):
    """CAP polygon "lat,lon lat,lon ..." to a flat, simplified [lat, lon, ...] list."""
    pts = []
    for p in s.split():
        c = p.split(",")
        try:
            pts.append((float(c[0]), float(c[1])))
        except (ValueError, IndexError):
            pass
    if len(pts) < 3:
        return None
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    flat = []
    for la, lo in simplify(pts, TOLERANCE):
        flat += [round(la, 3), round(lo, 3)]
    return flat


# ---------- CAP (Argentina, Thailand) ----------

def severity(cap_severity, words):
    w = words.upper()
    if "VERDE" in w or "GREEN" in w:
        return None  # "no particular awareness"
    if "ROJA" in w or " RED" in w:
        return "extreme"
    if "NARANJA" in w or "ORANGE" in w:
        return "severe"
    if "AMARILLA" in w or "YELLOW" in w:
        return "moderate"
    return {"extreme": "extreme", "severe": "severe", "moderate": "moderate", "minor": "minor"}.get(cap_severity.lower())


def decode(body):
    """Some SMN files say UTF-8 but hold Latin-1 letters (e.g. "Añatuya")."""
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("cp1252", errors="replace")


def parse_cap(body, url, language):
    root = ET.fromstring(re.sub(r"^\ufeff?<\?xml[^>]*\?>", "", decode(body).lstrip()))
    if local(root.tag) != "alert":
        return None
    status, kind = text(root, "status"), text(root, "msgType")
    refs = [r.split(",")[1] for r in text(root, "references").split() if len(r.split(",")) > 1]
    a = {"id": text(root, "identifier"), "url": url, "msgType": kind, "replaces": refs, "sent": ms(text(root, "sent"))}
    if status.lower() != "actual":
        return None
    infos = children(root, "info")
    if not infos:
        return a | {"cancel": True}
    info = next((i for i in infos if text(i, "language").lower().startswith(language)), infos[0])
    polys = [p for ar in children(info, "area") for el in children(ar, "polygon") if (p := polygon(el.text or ""))]
    clean = lambda s: "" if s.strip(" -") == "" else s.strip()
    event, headline = text(info, "event"), text(info, "headline")
    # colour ladders some services add as a parameter (MetService: ColourCode yellow/orange/red)
    colours = [text(p, "value") for p in children(info, "parameter") if text(p, "valueName").lower() in ("colourcode", "colorcode", "awareness_level")]
    sev = severity(text(info, "severity"), " ".join([event, headline, *colours]))
    areas = " · ".join(t for ar in children(info, "area") if (t := text(ar, "areaDesc")))
    return a | {
        "cancel": kind.lower() == "cancel",
        "sender": text(info, "senderName") or text(root, "sender"),
        "event": event,
        "headline": headline or event,
        "area": areas,
        "description": clean(text(info, "description")),
        "instruction": clean(text(info, "instruction")),
        "severity": sev,
        "onset": ms(text(info, "onset")) or ms(text(info, "effective")),
        "expires": ms(text(info, "expires")),
        "polygons": polys,
    }


def build_cap(feed_url, language, previous, now_ms, rewrite=lambda u: u):
    raw = get(feed_url)
    urls = []
    try:
        rss = ET.fromstring(raw)
        for item in rss.iter():
            if local(item.tag) == "item":  # RSS: <link>, or the <guid> when that is the CAP file
                link, guid = text(item, "link"), text(item, "guid")
                looks_cap = lambda u: u.startswith("http") and ("/cap" in u.lower() or u.endswith(".xml") or "/avisos/rss/" in u)
                link = link if looks_cap(link) or not looks_cap(guid) else guid
            elif local(item.tag) == "entry":  # Atom: the link to the CAP file
                hrefs = [(l.get("type") or "", l.get("href") or "") for l in children(item, "link")]
                link = next((h for t, h in hrefs if "cap" in t), next((h for t, h in hrefs if h.endswith(".xml")), ""))
            else:
                continue
            if link and rewrite(link) not in urls:
                urls.append(rewrite(link))
    except ET.ParseError:
        # SMN sometimes answers with an HTML page of the same list ("Ver XML CAP" links)
        for link in re.findall(r"""https?://[^"'<>\s]+?\.xml""", decode(raw)):
            if "/CAP/" in link.upper() and rewrite(link) not in urls:
                urls.append(rewrite(link))
        if not urls:
            raise
    known = {a["url"]: a for a in previous.get("all", [])}

    def one(u):
        if u in known:
            return known[u]
        for attempt in range(3):  # some servers (INMET) drop connections now and then
            try:
                return parse_cap(get(u), u, language)
            except ET.ParseError as e:
                print("  ", u, "failed:", e, file=sys.stderr)
                return None
            except Exception as e:
                if attempt == 2:
                    print("  ", u, "failed:", e, file=sys.stderr)
                    return None
                time.sleep(1 + attempt)

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        parsed = [a for a in pool.map(one, urls) if a]
    replaced = {r for a in parsed for r in a.get("replaces", [])}
    alerts = []
    for a in parsed:
        if a.get("cancel") or a["id"] in replaced or not a.get("severity") or not a.get("polygons"):
            continue
        if a.get("expires") and a["expires"] <= now_ms:
            continue
        alerts.append({k: v for k, v in a.items() if k not in ("url", "msgType", "cancel")})
    # "all" keeps every parsed file (by URL) so the next run downloads only new ones
    return alerts, {"all": parsed}


# ---------- Japan (JMA XML) ----------

JMA_FEED = "https://www.data.jma.go.jp/developer/xml/feed/extra_l.xml"
JMA_TYPE = "VPWW53"  # 気象特別警報・警報・注意報: all weather warnings of one forecast office
CLEARED = {"解除", "発表警報・注意報はなし"}


def jma_severity(name):
    if "特別警報" in name or "危険警報" in name:
        return "extreme"
    if "警報" in name:
        return "severe"
    if "注意報" in name:
        return "moderate"
    return None


def parse_jma(body, office):
    root = ET.fromstring(body)
    control, head = child(root, "Control"), child(root, "Head")
    if text(control, "Status") != "通常" or text(head, "InfoType") == "取消":
        return None
    sender = text(control, "PublishingOffice")
    title = text(head, "Title")
    headline = text(child(head, "Headline"), "Text")
    issued = ms(text(head, "ReportDateTime"))
    body_el = child(root, "Body")
    by_kind = {}
    for w in children(body_el, "Warning"):
        if w.get("type") != "気象警報・注意報（市町村等）":
            continue
        for item in children(w, "Item"):
            code = text(child(item, "Area"), "Code")
            for kind in children(item, "Kind"):
                name, status = text(kind, "Name"), text(kind, "Status")
                if not name or status in CLEARED or not jma_severity(name):
                    continue
                by_kind.setdefault(name, []).append(code)
    alerts = []
    for name, codes in by_kind.items():
        alerts.append({
            "id": f"jma:{office}:{name}:{issued}",
            "sender": "気象庁 " + sender if sender and sender != "気象庁" else "気象庁",
            "event": name,
            "headline": f"{name}（{title.replace('気象警報・注意報', '')}）" if title else name,
            "description": headline,
            "instruction": "",
            "severity": jma_severity(name),
            "onset": None,
            "expires": None,
            "sent": issued,
            "office": office,
            "areas": sorted(set(codes)),
        })
    return alerts


def build_jma(previous, now_ms):
    feed = get(JMA_FEED, timeout=60).decode("utf-8")
    latest = {}
    for url in re.findall(r'href="(https://[^"]*_' + JMA_TYPE + r'_(\d{6})\.xml)"', feed):
        u, office = url
        if office not in latest or u > latest[office]:
            latest[office] = u
    prev_urls = previous.get("offices", {})
    prev_alerts = {}
    for a in previous.get("alerts", []):
        prev_alerts.setdefault(a["office"], []).append(a)

    def one(item):
        office, u = item
        if prev_urls.get(office) == u:
            return office, prev_alerts.get(office, [])
        try:
            return office, parse_jma(get(u), office) or []
        except Exception as e:
            print("  ", u, "failed:", e, file=sys.stderr)
            return office, None

    out, offices = [], {}
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for office, alerts in pool.map(one, latest.items()):
            if alerts is None:  # keep what the last run had for this office
                alerts, url = prev_alerts.get(office, []), prev_urls.get(office)
            else:
                url = latest[office]
            if url:
                offices[office] = url
            out += alerts
    # an office with no message in the 7-day feed keeps its last state
    for office, url in prev_urls.items():
        if office not in offices:
            offices[office] = url
            out += prev_alerts.get(office, [])
    return out, {"offices": offices}


# ---------- main ----------

COUNTRIES = {
    "jp": {
        "build": build_jma,
        "source": "Japan Meteorological Agency (気象庁) – disaster prevention information XML, edited by Ombrio",
        "license": "https://www.jma.go.jp/jma/kishou/info/coment.html",
    },
    "ar": {
        "build": lambda prev, now: build_cap(
            "https://ssl.smn.gob.ar/CAP/AR.php", "es", prev, now,
            # some items still link the old http hosts, which serve the same files over https
            rewrite=lambda u: re.sub(r"^http://(?:forms|www3|www)\.smn\.gob\.ar/", "https://ssl.smn.gob.ar/", u),
        ),
        "source": "Servicio Meteorológico Nacional (SMN), Argentina",
        "license": "https://creativecommons.org/licenses/by/4.0/",
    },
    "nz": {
        "build": lambda prev, now: build_cap("https://alerts.metservice.com/cap/rss", "en", prev, now),
        "source": "MetService (Meteorological Service of New Zealand Limited)",
        "license": "https://creativecommons.org/licenses/by/4.0/",
    },
    "mx": {
        "build": lambda prev, now: build_cap("https://smn.conagua.gob.mx/tools/PHP/feedsmn/cap.php", "es", prev, now),
        "source": "Servicio Meteorológico Nacional (SMN), CONAGUA, México",
        "license": "https://creativecommons.org/licenses/by/4.0/",
    },
    "co": {
        "build": lambda prev, now: build_cap("https://alertascap.ideam.gov.co/ospa/xml", "es", prev, now),
        "source": "Instituto de Hidrología, Meteorología y Estudios Ambientales (IDEAM), Colombia",
        "license": "https://creativecommons.org/licenses/by/4.0/",
    },
    "br": {
        "build": lambda prev, now: build_cap("https://apiprevmet3.inmet.gov.br/avisos/rss", "pt", prev, now),
        "source": "Instituto Nacional de Meteorologia (INMET), Brasil",
        "license": "reproduction permitted with the source cited (INMET feed licence)",
    },
    "sa": {
        "build": lambda prev, now: build_cap("https://www.ncm.gov.sa/en/cap-alerts", "en", prev, now),
        "source": "National Center for Meteorology (NCM), Saudi Arabia",
        "license": "https://creativecommons.org/licenses/by/4.0/",
    },
    "sa-ar": {
        "build": lambda prev, now: build_cap("https://www.ncm.gov.sa/ar/cap-alerts", "ar", prev, now),
        "source": "المركز الوطني للأرصاد (NCM)، المملكة العربية السعودية",
        "license": "https://creativecommons.org/licenses/by/4.0/",
    },
    "id": {
        "build": lambda prev, now: build_cap("https://www.bmkg.go.id/alerts/nowcast/en", "en", prev, now),
        "source": "Sumber: BMKG (Badan Meteorologi, Klimatologi, dan Geofisika)",
        "license": "public domain (feed); source to be cited as 'Sumber: BMKG'",
    },
    "id-id": {
        "build": lambda prev, now: build_cap("https://www.bmkg.go.id/alerts/nowcast/id", "id", prev, now),
        "source": "Sumber: BMKG (Badan Meteorologi, Klimatologi, dan Geofisika)",
        "license": "public domain (feed); source to be cited as 'Sumber: BMKG'",
    },
    "th": {
        "build": lambda prev, now: build_cap("https://www.tmd.go.th/api/xml/CAP", "th", prev, now),
        "source": "Thai Meteorological Department (TMD)",
        "license": "public domain",
    },
}


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "site"
    prev_site = (sys.argv[2] if len(sys.argv) > 2 else "").rstrip("/")
    os.makedirs(os.path.join(out, "alerts"), exist_ok=True)
    now = int(time.time() * 1000)
    for cc, c in COUNTRIES.items():
        prev, state = {}, {}
        if prev_site:
            try:
                prev = json.loads(get(f"{prev_site}/alerts/{cc}.json", timeout=20))
                state = json.loads(get(f"{prev_site}/alerts/{cc}.state.json", timeout=20))
            except Exception as e:
                print(cc, "no previous file:", e, file=sys.stderr)
        path = os.path.join(out, "alerts", f"{cc}.json")
        fresh = prev and now - prev.get("generated", 0) < REBUILD_AFTER_S * 1000
        try:
            if fresh:
                raise StopIteration
            t0 = time.time()
            alerts, new_state = c["build"](state | {"alerts": prev.get("alerts", [])}, now)
            doc = {"generated": now, "country": cc.upper(), "source": c["source"], "license": c["license"], "alerts": alerts}
            print(cc, len(alerts), "warnings in force", f"({time.time() - t0:.1f} s)", file=sys.stderr)
        except StopIteration:
            doc, new_state = prev, state
            print(cc, "kept (built", (now - prev["generated"]) // 60000, "min ago)", file=sys.stderr)
        except Exception as e:
            print(cc, "failed:", e, file=sys.stderr)
            if not prev:
                continue
            doc, new_state = prev, state
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        with open(os.path.join(out, "alerts", f"{cc}.state.json"), "w", encoding="utf-8") as f:
            json.dump(new_state, f, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    main()
