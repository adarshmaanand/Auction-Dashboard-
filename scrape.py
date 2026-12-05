#!/usr/bin/env python3
"""
Bangalore auction tracker scraper.

Reads sources.json + rates.json, writes data.json (used by index.html).
Works whether this file sits in the repo root or in a scraper/ subfolder.

    python scrape.py                 # scrape all enabled sources
    python scrape.py --inspect URL   # save rendered HTML to debug.html

Source modes (set "mode" in sources.json):
  json_sniff  open the page in a browser and read the JSON the site itself loads
  api         call a JSON address directly (fast, no browser)
  findauction read findauction.in search pages (plain HTML, all pages)  <- new
  (default)   CSS selectors on the page HTML

Every run writes debug/captured_<source>.json and prints why records were dropped.

For personal tracking only. Respect each site's terms and robots.txt; keep request rate low.
"""

import argparse, hashlib, json, re, sys, time
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).parent
ROOT = HERE if (HERE / "index.html").exists() else HERE.parent
OUT = ROOT / "data.json"
UA = "Mozilla/5.0 (personal auction tracker)"


# ---------- fetching ----------
def fetch(url, js):
    if js:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(user_agent=UA)
            pg.goto(url, wait_until="networkidle", timeout=60000)
            html = pg.content()
            b.close()
        return html
    r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    return r.text


# ---------- parsing helpers ----------
def parse_price(t):
    if not t:
        return None
    t = t.replace(",", "").replace("₹", " ").replace("Rs.", " ").replace("Rs", " ")
    m = re.search(r"([\d.]+)\s*(cr|crore|lakh|lac|l\b|k\b)?", t, re.I)
    if not m:
        return None
    try:
        v = float(m.group(1))
    except ValueError:
        return None
    u = (m.group(2) or "").lower()
    if u in ("cr", "crore"):
        v *= 1e7
    elif u in ("lakh", "lac", "l"):
        v *= 1e5
    elif u == "k":
        v *= 1e3
    return int(v)


DATE_FMTS = ["%d %B %Y", "%d %b %Y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%Y", "%B %d, %Y", "%b %d, %Y"]


def parse_date(t):
    if not t:
        return None
    t = re.sub(r"(\d)(st|nd|rd|th)", r"\1", t.strip(), flags=re.I)
    m = re.search(r"\d{1,2}[\s\-/.][A-Za-z]{3,9}[\s\-/.,]*\d{4}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\s+\d{1,2},\s*\d{4}", t)
    s = m.group(0) if m else t
    for f in DATE_FMTS:
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    return None


def detect_type(text):
    t = text.lower()
    if re.search(r"\bvilla|row house|independent house|duplex|bungalow", t):
        return "Villa"
    if re.search(r"\bapartment|\bflat\b|\bbhk\b|\bunit\b|residential flat", t):
        return "Apartment"
    return None  # skip land, commercial, etc.


def detect_khata(text):
    t = text.lower()
    if re.search(r"e[-\s]?kh?ata", t):
        return "E-Khata"
    m = re.search(r"\b([ab])[-\s]?kh?ata", t)
    if m:
        return m.group(1).upper() + " Khata"
    if re.search(r"kh?ata", t):
        return "Khata (type not stated)"
    return None


def detect_age(text):
    m = re.search(r"(\d{1,2})\s*(?:\+\s*)?(?:years?|yrs?)\s*(?:old|age)?", text, re.I)
    if m and re.search(r"old|age|built", text, re.I):
        return int(m.group(1))
    m = re.search(r"(?:built|constructed|year of construction)[^\d]{0,20}((?:19|20)\d{2})", text, re.I)
    if m:
        return max(0, date.today().year - int(m.group(1)))
    return None


def detect_sqft(text):
    m = re.search(r"([\d,]{3,6}(?:\.\d+)?)\s*(?:sq\.?\s*ft|sqft|sft|square feet)", text, re.I)
    return int(float(m.group(1).replace(",", ""))) if m else None


def is_bangalore(text):
    return bool(re.search(r"bangalore|bengaluru|bengalore", text, re.I))


# ---------- market value ----------
def load_rates():
    return json.loads((HERE / "rates.json").read_text())


def match_area(text, rates):
    low = text.lower()
    for name in sorted(rates["localities"], key=len, reverse=True):
        if name.lower() in low:
            return name
    return None


def market_value(area, typ, sqft, rates):
    if not sqft:
        return None
    r = (rates["localities"].get(area) or rates["default"]).get(typ) or rates["default"][typ]
    return int(sqft * r)


# ---------- JSON sniffing (for JavaScript sites) ----------
def sniff(url, scrolls=6):
    """Open page in a real browser, capture every JSON response the page loads."""
    from playwright.sync_api import sync_playwright
    caught = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(user_agent=UA)

        def on_resp(r):
            try:
                if "json" in (r.headers.get("content-type") or "") and r.status == 200:
                    caught.append({"url": r.url, "data": r.json()})
            except Exception:
                pass

        pg.on("response", on_resp)
        pg.goto(url, wait_until="networkidle", timeout=60000)
        for _ in range(scrolls):  # trigger lazy loading
            pg.mouse.wheel(0, 4000)
            pg.wait_for_timeout(1200)
        b.close()
    return caught


def fetch_api(src):
    """Call a JSON address directly. {page} in api_url is replaced by 1..max_pages."""
    api = src["api_url"]
    urls = [api.format(page=i) for i in range(1, src.get("max_pages", 1) + 1)] if "{page}" in api else [api]
    headers = {"User-Agent": UA, "Accept": "application/json",
               "Referer": src.get("referer", src["url"]), "Origin": src.get("origin", src["url"].rstrip("/"))}
    caught = []
    for u in urls:
        r = requests.get(u, headers=headers, timeout=40)
        print(f"  API {u} -> HTTP {r.status_code}, {len(r.content)} bytes")
        if r.status_code != 200:
            print(f"  ! response starts with: {r.text[:200]!r}")
            break
        data = r.json()
        caught.append({"url": u, "data": data})
        page_lists = []
        find_lists(data, page_lists)
        if not page_lists:
            print("  no record list in this response; stopping paging")
            break
        if isinstance(data, dict):
            print(f"  top-level keys: {list(data.keys())[:15]}")
        time.sleep(1.5)
    return caught


def find_lists(node, out):
    if isinstance(node, list):
        if len(node) >= 2 and all(isinstance(x, dict) for x in node):
            out.append(node)
        for x in node:
            find_lists(x, out)
    elif isinstance(node, dict):
        for v in node.values():
            find_lists(v, out)


def flat(d, pre=""):
    r = {}
    for k, v in d.items():
        key = (pre + k).lower()
        if isinstance(v, dict):
            r.update(flat(v, key + "."))
        elif isinstance(v, list):
            if v and all(isinstance(x, dict) for x in v):
                for i, x in enumerate(v[:6]):  # e.g. several auction rounds
                    r.update(flat(x, f"{key}.{i}."))
        else:
            r[key] = v
    return r


def pick(f, pattern, want=None):
    for k, v in f.items():
        if re.search(pattern, k) and v not in (None, "", 0):
            if want == "num" and not isinstance(v, (int, float)) and parse_price(str(v)) is None:
                continue
            return v
    return None


def pick_first(f, patterns, exclude=None, want=None, min_val=None):
    """Try each pattern in order; skip keys matching `exclude` (e.g. createdAt, emdAmount)."""
    for pat in patterns:
        for k, v in f.items():
            if exclude and re.search(exclude, k):
                continue
            if re.search(pat, k) and v not in (None, "", 0):
                if want == "num":
                    n = v if isinstance(v, (int, float)) else parse_price(str(v))
                    if n is None or (min_val and n < min_val):
                        continue
                return v
    return None


NO_PRICE_EXAMPLES = []
PRICE_FALLBACK = [r"upset", r"starting|minimum|min_?bid|base", r"value"]
PRICE_PATTERNS = [r"reserve", r"(^|\.)(base_?)?price", r"price|amount"]
PRICE_EXCLUDE = r"emd|earnest|deposit|increment|created|updated|deleted|market|per_?sq"
DATE_PATTERNS = [r"auction.*(date|time|on)", r"e_?auction", r"bid.*(date|time)", r"(end|clos).*(date|time)", r"date"]
DATE_EXCLUDE = r"created|updated|deleted|inspection|emd|start|possession|publish"


def pick_auction(f, today):
    """(date, prefix): the soonest upcoming auction date, or the latest past one if none is upcoming."""
    cands = []
    for pat in DATE_PATTERNS:
        for k, v in f.items():
            if re.search(DATE_EXCLUDE, k) or not re.search(pat, k) or v in (None, "", 0):
                continue
            d = parse_date(str(v))
            if d:
                cands.append((d, k))
        if cands:
            break
    if not cands:
        return None, ""
    future = sorted(c for c in cands if c[0] >= today)
    d, k = future[0] if future else max(cands)
    return d, (k.rsplit(".", 1)[0] if "." in k else "")


def items_from_json(caught, src, rates, stats):
    items = []
    for c in caught:
        lists = []
        find_lists(c["data"], lists)
        for L in lists:
            for raw in L:
                stats["records seen"] += 1
                f = flat(raw)
                blob = json.dumps(raw, ensure_ascii=False)
                typ = detect_type(blob)
                if not typ:
                    stats["dropped: not apartment/villa"] += 1
                    continue
                city_val = pick_first(f, [r"(^|\.)city(_?name)?$", r"(^|\.)district$"], r"phonetic")
                if city_val:
                    in_blr = is_bangalore(str(city_val))
                else:
                    in_blr = is_bangalore(blob + " " + src.get("default_city", ""))
                if not in_blr:
                    stats["dropped: not Bangalore"] += 1
                    continue
                auc, prefix = pick_auction(f, date.today().isoformat())
                near = {k: v for k, v in f.items() if prefix and k.startswith(prefix + ".")}
                pr = (pick_first(near, PRICE_PATTERNS, PRICE_EXCLUDE, "num") if near else None) \
                    or pick_first(f, PRICE_PATTERNS, PRICE_EXCLUDE, "num") \
                    or pick_first(f, PRICE_FALLBACK, PRICE_EXCLUDE, "num", 100000)
                price = int(pr) if isinstance(pr, (int, float)) else parse_price(str(pr)) if pr else None
                if not price:
                    stats["dropped: no price field"] += 1
                    if len(NO_PRICE_EXAMPLES) < 3:
                        NO_PRICE_EXAMPLES.append({k: str(v)[:70] for k, v in list(f.items())[:60]})
                    continue
                title = str(pick(f, r"^(.*\.)?(property_?name|name|title)$") or "")[:80]
                addr = str(pick(f, r"address|locality|location|area") or "")
                slug = pick(f, r"slug|^(.*\.)?(url|link)$") or pick(f, r"(^|\.)id$")
                tpl = src.get("link_template")
                link = (tpl.format(slug=slug) if tpl and slug else str(slug) if str(slug).startswith("http") else src["url"])
                sq = pick(f, r"sq_?ft|sqft|built.?up|super.?built|carpet|size|area_?sq")
                sqft = int(float(sq)) if isinstance(sq, (int, float)) and sq > 100 else detect_sqft(blob)
                area = match_area(blob, rates)
                items.append({
                    "id": hashlib.md5((link + title + str(price)).encode()).hexdigest()[:12],
                    "source": src["name"], "name": title or typ, "title": typ, "type": typ,
                    "area": area or "Bengaluru", "address": addr or title,
                    "lat": pick(f, r"^(.*\.)?lat"), "lng": pick(f, r"^(.*\.)?(lng|lon)"),
                    "sqft": sqft, "age_years": detect_age(blob), "khata": detect_khata(blob),
                    "reserve_price": price, "market_value": market_value(area, typ, sqft, rates),
                    "auction_date": auc, "url": link})
    return items


def slug_name(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def write_debug(caught, name):
    d = ROOT / "debug"
    d.mkdir(exist_ok=True)
    summ, biggest = [], []
    for c in caught:
        lists = []
        find_lists(c["data"], lists)
        summ.append({"url": c["url"][:200],
                     "lists": [{"count": len(L), "keys": list(L[0].keys())[:40], "sample": L[0]} for L in lists[:3]]})
        for L in lists:
            biggest.append((len(L), c["url"], list(L[0].keys())[:12]))
    (d / f"captured_{slug_name(name)}.json").write_text(
        json.dumps(summ, indent=1, ensure_ascii=False, default=str)[:200000])
    print(f"  {len(caught)} JSON responses; biggest record lists found:")
    for n, u, keys in sorted(biggest, key=lambda x: -x[0])[:6]:
        print(f"    {n} records at {u[:90]}  keys: {keys}")


# ---------- scraping ----------
def sel_text(el, css):
    if not css or css.startswith("REPLACE"):
        return ""
    n = el.select_one(css)
    return n.get_text(" ", strip=True) if n else ""


# ---------- findauction.in (server-rendered pages, no browser needed) ----------
AUCTION_HREF = re.compile(r"/auction/[^/]+/[^/?#]+-\d+/?$")
PRICE_RE = re.compile(r"(?<![\d,.])(\d{1,3}(?:,\d{2,3})+)(?![\d,])")
DATE_RE = re.compile(r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b")


def card_texts(soup, base):
    """[(link, card text)] in page order. Works without knowing the page's CSS classes:
    the text of one listing runs from its first link to the first link of the next listing."""
    anchors, seen = [], set()
    for a in soup.find_all("a", href=AUCTION_HREF):
        h = urljoin(base, a["href"])
        if h not in seen:
            seen.add(h)
            anchors.append((h, a))
    out = []
    for i, (h, a) in enumerate(anchors):
        parts, size = [], 0
        for node in a.find_all_next(string=True):
            other = node.find_parent("a", href=AUCTION_HREF)
            if other is not None and urljoin(base, other["href"]) != h:
                break  # reached the next listing
            t = node.strip()
            if t:
                parts.append(t)
                size += len(t)
            if size > 700:
                break
        out.append((h, " | ".join(parts)))
    return out


def strip_bank(society, slug):
    """Drop the bank name (shown after the society name, sometimes twice) from the society text."""
    words = society.split()
    changed = True
    while changed and words:
        changed = False
        for k in range(1, 7):  # repeated trailing phrase, e.g. "HDFC Bank HDFC Bank"
            if len(words) >= 2 * k and [w.lower() for w in words[-k:]] == [w.lower() for w in words[-2 * k:-k]]:
                words = words[:-k]
                changed = True
                break
        for k in range(1, 7):  # trailing words that spell the bank slug, e.g. "karnataka grameena bank"
            if len(words) > k and "".join(words[-k:]).lower() == slug.lower():
                words = words[:-k]
                changed = True
                break
    return " ".join(words)


def scrape_findauction(src, rates, stats):
    today = date.today().isoformat()
    must = re.compile(src["title_filter"], re.I) if src.get("title_filter") else None
    items, seen = [], set()
    for page in range(1, src.get("max_pages", 60) + 1):
        url = src["pages"].format(page=page, today=today)
        try:
            soup = BeautifulSoup(fetch(url, False), "lxml")
        except Exception as e:
            print(f"  ! {url}: {e}", file=sys.stderr)
            break
        fresh = [(h, t) for h, t in card_texts(soup, url) if h not in seen]
        print(f"  page {page}: {len(fresh)} new listings")
        if not fresh:
            break
        for link, text in fresh:
            seen.add(link)
            stats["records seen"] += 1
            parts = text.split(" | ")
            title = parts[0]
            if must and not must.search(title):
                stats["dropped: not the wanted property type"] += 1
                continue
            if re.search(r"cancel|postpone|withdrawn", text, re.I):
                stats["dropped: cancelled or postponed"] += 1
                continue
            m = PRICE_RE.search(text)
            price = parse_price(m.group(1)) if m else None
            if not price:
                stats["dropped: no price field"] += 1
                continue
            dm = DATE_RE.search(text)
            auc = parse_date(dm.group(1)) if dm else None
            sm = re.search(r"([\d,]+(?:\.\d+)?)\s*Sq\.?\s*Ft", text, re.I)
            sqft = int(float(sm.group(1).replace(",", ""))) if sm else None
            bank = (re.search(r"/auction/([^/]+)/", link) or [None, ""])[1]
            society = next((x.replace("🏢", "").strip() for x in parts[1:3] if x.startswith("🏢")), "")
            society = strip_bank(society, bank)
            lm = re.search(r"\bin\s+(.+)$", title)
            locality = re.sub(r",?\s*(Bangalore|Bengaluru)\s*$", "", lm.group(1) if lm else title, flags=re.I).strip(", ")
            blob = f"{title} {society} {link}"
            area = match_area(blob, rates)
            typ = src.get("type") or detect_type(blob) or "Apartment"
            nm = re.search(r"(Re auction[^|]*|\d+% Drop from [\d,]+)", text)
            em = re.search(r"EMD\s*([\d,]+)", text)
            pm = re.search(r"(Physical|Symbolic|Constructive)\s+Possession", text, re.I)
            items.append({
                "id": hashlib.md5(link.encode()).hexdigest()[:12],
                "source": src["name"], "name": (f"{society}, {locality}" if society else title)[:80],
                "title": typ, "type": typ, "area": area or locality or "Bengaluru",
                "address": f"{title}" + (f" ({society})" if society else ""),
                "lat": None, "lng": None, "sqft": sqft, "age_years": None, "khata": None,
                "reserve_price": price, "market_value": market_value(area, typ, sqft, rates),
                "auction_date": auc, "url": link, "bank": bank,
                "emd": parse_price(em.group(1)) if em else None,
                "possession": pm.group(1).title() if pm else None,
                "price_note": nm.group(1).strip() if nm else None})
        time.sleep(2)  # be polite
    return items


def scrape_source(src, rates, stats):
    mode = src.get("mode")
    if mode == "findauction":
        return scrape_findauction(src, rates, stats)
    if mode in ("json_sniff", "api"):
        caught = sniff(src["url"]) if mode == "json_sniff" else fetch_api(src)
        write_debug(caught, src["name"])
        return items_from_json(caught, src, rates, stats)

    urls = [src["url"]]
    if src.get("pages"):
        urls = [src["pages"].format(page=i) for i in range(1, src.get("max_pages", 3) + 1)]
    items = []
    for u in urls:
        try:
            html = fetch(u, src.get("js", False))
        except Exception as e:
            print(f"  ! {u}: {e}", file=sys.stderr)
            break
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select(src["item"])
        print(f"  {u} -> {len(cards)} cards")
        if not cards:
            break
        for c in cards:
            f = src["fields"]
            raw = c.get_text(" ", strip=True)
            stats["records seen"] += 1
            title = sel_text(c, f.get("title")) or raw[:80]
            addr = sel_text(c, f.get("address"))
            a = c.select_one(f["link"]) if f.get("link") and not f["link"].startswith("REPLACE") else c.find("a")
            link = urljoin(u, a["href"]) if a and a.get("href") else u
            blob = f"{title} {addr} {raw}"
            typ = detect_type(blob)
            if not typ:
                stats["dropped: not apartment/villa"] += 1
                continue
            if not is_bangalore(blob + " " + src.get("default_city", "")):
                stats["dropped: not Bangalore"] += 1
                continue
            price = parse_price(sel_text(c, f.get("price")))
            if not price:
                stats["dropped: no price field"] += 1
                continue
            auc = parse_date(sel_text(c, f.get("auction_date")))
            sqft = detect_sqft(blob)
            area = match_area(blob, rates)
            items.append({
                "id": hashlib.md5(link.encode()).hexdigest()[:12],
                "source": src["name"], "name": title[:80], "title": f"{typ}", "type": typ,
                "area": area or "Bengaluru", "address": addr or title, "lat": None, "lng": None,
                "sqft": sqft, "age_years": detect_age(blob), "khata": detect_khata(blob),
                "reserve_price": price, "market_value": market_value(area, typ, sqft, rates),
                "auction_date": auc, "url": link})
        time.sleep(2)  # be polite
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inspect", help="save rendered HTML of this URL to debug.html")
    a = ap.parse_args()
    if a.inspect:
        (HERE / "debug.html").write_text(fetch(a.inspect, True), encoding="utf-8")
        print("Saved debug.html - open it and find the CSS selectors.")
        return

    rates = load_rates()
    cfg = json.loads((HERE / "sources.json").read_text())
    prev = {}
    if OUT.exists():
        try:
            prev = {i["id"]: i for i in json.loads(OUT.read_text()).get("items", [])}
        except Exception:
            pass
    today = date.today().isoformat()
    found = []
    stats = Counter()
    for s in cfg["sources"]:
        if not s.get("enabled"):
            continue
        print(f"Scraping {s['name']}")
        try:
            got = scrape_source(s, rates, stats)
            print(f"  -> {len(got)} listings passed the filters")
            found += got
        except Exception as e:
            print(f"  ! failed: {e}", file=sys.stderr)

    # keep first-seen date as 'listed_on' so "latest" sorting works; drop expired
    out = {}
    for i in found:
        i["listed_on"] = prev.get(i["id"], {}).get("listed_on", today)
        if not i["auction_date"]:
            stats["dropped: no auction date"] += 1
            continue
        if i["auction_date"] < today:
            stats["dropped: auction date in the past"] += 1
            continue
        out[i["id"]] = i
    print("Summary:", dict(stats) or "no records seen")
    if NO_PRICE_EXAMPLES:
        dbg = ROOT / "debug"
        dbg.mkdir(exist_ok=True)
        (dbg / "no_price_examples.json").write_text(json.dumps(NO_PRICE_EXAMPLES, indent=1, ensure_ascii=False))
        print("Records dropped for no price (also saved to debug/no_price_examples.json):")
        for ex in NO_PRICE_EXAMPLES[:2]:
            print("  ", ex)

    if not found and prev:
        print("Nothing scraped; keeping previous data.json untouched.")
        return
    OUT.write_text(json.dumps({"updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                               "items": sorted(out.values(), key=lambda x: x["listed_on"], reverse=True)},
                              indent=1, ensure_ascii=False))
    print(f"Wrote {len(out)} listings to {OUT}")


if __name__ == "__main__":
    main()
