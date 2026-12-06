
"""
Backrooms Wikidot -> clean JSON scraper (v2)
---------------------------------------------
Produces a single `levels.json` containing ONE ENTRY PER SLOT on the wiki's
own Levels hub pages -- exactly the way the wiki lists them:

  * Hub shows a real level name  -> the page is fetched, status = "documented"
  * Hub shows [NO DATA]          -> empty stub, nothing fetched, status = "no_data"
  * Hub shows a name but the page won't load right now
        -> keeps the last good copy from the previous levels.json if there is
           one, otherwise an empty stub with status = "unavailable"

Because the hub is re-read on every run, a [NO DATA] slot upgrades itself:
the day the wiki replaces "[NO DATA]" with a real title, the next run fetches
that page and saves the full level.

Usage:
    pip install requests beautifulsoup4
    python scrape_backrooms.py              # full run, writes levels.json
    python scrape_backrooms.py --dry-run    # only read the hubs, print counts
    python scrape_backrooms.py --limit 20   # full run but only fetch 20 pages (testing)

Licensing note:
    Backrooms Wiki content is CC BY-SA 3.0. Each entry keeps the page's own
    citation string in its "citation" field -- display it in your world's UI.
"""

import argparse
import json
import os
import re
import sys
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

# ----------------------------------------------------------------------------
# Settings you might want to change
# ----------------------------------------------------------------------------
BASE = "https://backrooms-wiki.wikidot.com"
HEADERS = {
    # TODO: replace the email with a real contact address so the wiki admins
    # can reach you if your scraper ever causes a problem.
    "User-Agent": "BackroomsVRChatIndexer/2.0 (personal fan project; contact: you@example.com)"
}
REQUEST_DELAY_SECONDS = 2.0   # be polite: Wikidot is a community wiki, not an API
MAX_RETRIES = 3               # tries per page before giving up on it
OUTPUT_FILE = "levels.json"

# Safety net: a normal run finds well over 1000 slots. If we find fewer, the
# wiki layout probably changed or the site is down -- stop WITHOUT touching
# the existing levels.json so your world keeps working.
MIN_EXPECTED_SLOTS = 900

# What a [NO DATA] stub shows. Empty content = "show nothing", like the wiki.
NO_DATA_SUMMARY = "[NO DATA]"
NO_DATA_CONTENT = ""

# The wiki's curated hub pages: (page slug, range label used if the page has no tabs)
HUB_PAGES = [
    ("normal-levels-i", "levels"),
    ("unnumbered-levels", "unnumbered"),
]

# Links that appear inside the hub pages but are NOT levels.
JUNK_SLUGS = {
    "normal-levels-i",
    "unnumbered-levels",
    "random:random-level",
    "greenlight-policy",
    "guide-hub",
    "trimmed:hub",
    "archived:hub",
    "rewrite-policy",
    "start",
}
JUNK_PREFIXES = ("forum", "system:", "random:", "admin:", "archived:")

NO_DATA_RE = re.compile(r"\[\s*NO\s*DATA\s*\]", re.IGNORECASE)


# ----------------------------------------------------------------------------
# Networking
# ----------------------------------------------------------------------------
def fetch(url):
    """
    Download a page. Returns the HTML text, or None if the page does not
    exist (HTTP 404). Retries a few times on other errors, then raises.
    """
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            if resp.status_code == 404:
                time.sleep(REQUEST_DELAY_SECONDS)
                return None
            resp.raise_for_status()
            time.sleep(REQUEST_DELAY_SECONDS)
            return resp.text
        except requests.RequestException:
            if attempt == MAX_RETRIES:
                raise
            time.sleep(REQUEST_DELAY_SECONDS * attempt * 2)  # back off, then retry


# ----------------------------------------------------------------------------
# Hub parsing: turn the hub pages into an ordered list of "slots"
# ----------------------------------------------------------------------------
def normalize_url(href):
    """Return a clean absolute on-wiki URL, or None for anything else."""
    full = urljoin(BASE + "/", href)
    full = full.replace("http://backrooms-wiki.wikidot.com", BASE)
    full = full.split("#")[0].split("?")[0].rstrip("/")
    if not full.startswith(BASE + "/"):
        return None
    return full


def slug_of(url):
    return url[len(BASE) + 1:]


def make_id(slug):
    return re.sub(r"[^a-z0-9_\-]+", "-", slug.lower()).strip("-")


def is_junk(slug):
    if not slug or slug in JUNK_SLUGS:
        return True
    return slug.startswith(JUNK_PREFIXES)


def level_number(slug):
    """level-0 -> '0', level-0-1 -> '0.1', anything else -> None."""
    m = re.fullmatch(r"level-(\d+)(?:-(\d+))?", slug)
    if not m:
        return None
    return f"{m.group(1)}.{m.group(2)}" if m.group(2) else m.group(1)


def number_from_text(link_text):
    """Fallback for odd URLs: 'Level 236' -> '236', 'Level 0.5' -> '0.5'."""
    m = re.fullmatch(r"level\s+(\d+(?:\.\d+)?)", link_text.strip(), re.IGNORECASE)
    return m.group(1) if m else None


def own_link(li):
    """The <a> that belongs to this <li> itself, not to a nested sub-list."""
    for a in li.find_all("a", href=True):
        if a.find_parent("li") is li:
            return a
    return None


def own_text(li):
    """The <li>'s own text, leaving out any nested sub-list."""
    parts = []
    for child in li.children:
        if isinstance(child, Tag):
            if child.name in ("ul", "ol"):
                continue
            parts.append(child.get_text(" ", strip=False))
        else:
            parts.append(str(child))
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def clean_name(text, link_text):
    """'Level 0 - "Threshold" (dot)' -> 'Threshold'."""
    rest = text.replace(link_text, "", 1) if link_text else text
    rest = rest.strip(' -–—:|"\'“”‘’*`⬤✱')
    return rest.strip()


def range_from_label(label, default):
    m = re.search(r"(\d+)\s*[-–—]\s*(\d+)", label)
    return f"{m.group(1)}-{m.group(2)}" if m else default


def get_sections(content, default_range):
    """
    Split a hub page into (range_label, container) pieces.
    The numbered hub is a Wikidot tab view: every tab's content is already in
    the HTML (the tabs just hide it), so we read each tab panel directly.
    A hub without tabs is treated as one big section.
    """
    sections = []
    for navset in content.select("div.yui-navset"):
        nav = navset.find("ul", class_="yui-nav")
        body = navset.find("div", class_="yui-content")
        if nav is None or body is None:
            continue
        labels = [li.get_text(" ", strip=True) for li in nav.find_all("li", recursive=False)]
        panels = body.find_all("div", recursive=False)
        for i, panel in enumerate(panels):
            label = labels[i] if i < len(labels) else ""
            sections.append((range_from_label(label, default_range), panel))
    if not sections:
        sections = [(default_range, content)]
    return sections


def parse_hub_item(li, range_label):
    a = own_link(li)
    if a is None:
        return None
    url = normalize_url(a["href"])
    if url is None:
        return None
    slug = slug_of(url)
    if is_junk(slug):
        return None

    link_text = a.get_text(" ", strip=True)
    text = own_text(li)
    no_data = bool(NO_DATA_RE.search(text))
    name = "" if no_data else clean_name(text, link_text)

    parent_id = None
    parent_li = li.find_parent("li")
    if parent_li is not None:
        pa = own_link(parent_li)
        if pa is not None:
            pu = normalize_url(pa["href"])
            if pu:
                parent_id = make_id(slug_of(pu))

    return {
        "id": make_id(slug),
        "url": url,
        "link_text": link_text or slug,
        "name": name,
        "number": level_number(slug) or number_from_text(link_text),
        "range": range_label,
        "parent": parent_id,
        "no_data": no_data,
    }


def discover_slots():
    """
    Read the hub pages top to bottom and return every slot in the exact order
    the wiki lists them (a level, then its sub-levels, then the next level...).
    """
    slots = []
    seen = set()
    for hub_slug, default_range in HUB_PAGES:
        html = fetch(f"{BASE}/{hub_slug}")
        if html is None:
            raise RuntimeError(f"Hub page not found: {hub_slug}")
        soup = BeautifulSoup(html, "html.parser")
        content = soup.select_one("div#page-content")
        if content is None:
            raise RuntimeError(f"No #page-content on hub page: {hub_slug}")
        for range_label, container in get_sections(content, default_range):
            for li in container.select("li"):
                slot = parse_hub_item(li, range_label)
                if slot is None or slot["url"] in seen:
                    continue
                seen.add(slot["url"])
                slots.append(slot)
    return slots


# ----------------------------------------------------------------------------
# Page parsing (unchanged from v1)
# ----------------------------------------------------------------------------
def extract_image_urls(page_content_div):
    """
    Collect real image URLs from the page content, in reading order.
    We store URLs only (not image bytes) -- VRCImageDownloader fetches
    an image by URL at runtime in Udon.
    """
    urls = []
    for img in page_content_div.select("img"):
        src = img.get("src")
        if not src:
            continue
        if "local--files" in src or src.startswith("http"):
            if "flag" in src.lower():
                continue
            full = urljoin(BASE, src)
            if full not in urls:
                urls.append(full)
    return urls


def clean_content(page_content_div):
    """
    Strip Wikidot UI chrome out of the #page-content block.
    Returns (body_text_tmp_richtext, citation_text)
    """
    soup_copy = BeautifulSoup(str(page_content_div), "html.parser")

    citation_text = ""
    for collapsible in soup_copy.select("div.collapsible-block"):
        header = collapsible.get_text(" ", strip=True)
        if "Licens" in header or "Citation" in header:
            citation_text = collapsible.get_text(" ", strip=True)
            collapsible.decompose()

    for selector in [
        "div.page-rate-widget-box",
        "div.page-tags",
        "div#page-options-bottom",
        "div.info-container",
        "div.licensebox",
    ]:
        for el in soup_copy.select(selector):
            el.decompose()

    body_text = html_to_simple_markdown(soup_copy)
    return body_text.strip(), citation_text


def html_to_simple_markdown(node):
    """
    Minimal HTML -> TextMeshPro rich-text converter. TMP understands <b>, <i>,
    <size=...>, <color=...> and \\n, so the result can be assigned straight to
    a TMP Text component's .text property in Udon.
    """
    out = []

    def walk(el):
        if isinstance(el, NavigableString):
            text = str(el)
            if text.strip():
                out.append(text)
            return
        if not isinstance(el, Tag):
            return

        name = el.name.lower()
        if name in ("script", "style"):
            return
        elif name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(name[1])
            size_pct = max(190 - (level * 15), 110)
            out.append(f"\n<size={size_pct}%><b>")
            for c in el.children:
                walk(c)
            out.append("</b></size>\n\n")
        elif name == "p":
            for c in el.children:
                walk(c)
            out.append("\n\n")
        elif name == "blockquote":
            out.append("\n<i>")
            for c in el.children:
                walk(c)
            out.append("</i>\n\n")
        elif name in ("strong", "b"):
            out.append("<b>")
            for c in el.children:
                walk(c)
            out.append("</b>")
        elif name in ("em", "i"):
            out.append("<i>")
            for c in el.children:
                walk(c)
            out.append("</i>")
        elif name == "li":
            out.append("\n• ")
            for c in el.children:
                walk(c)
        elif name == "br":
            out.append("\n")
        elif name == "img":
            alt = el.get("alt", "image")
            out.append(f"\n<i>[image: {alt}]</i>\n")
        elif name == "a":
            for c in el.children:
                walk(c)
        else:
            for c in el.children:
                walk(c)

    walk(node)
    text = "".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def looks_like_missing_page(content_div):
    """Wikidot's 'this page does not exist' notice, in case it comes back as HTTP 200."""
    text = content_div.get_text(" ", strip=True)
    return len(text) < 400 and "does not exist" in text.lower()


def scrape_level(url):
    """
    Fetch one level page. Returns a dict of page-derived fields,
    or None if the page doesn't exist. Raises if the download keeps failing.
    """
    html = fetch(url)
    if html is None:
        return None
    soup = BeautifulSoup(html, "html.parser")

    content_div = soup.select_one("div#page-content")
    if content_div is None or looks_like_missing_page(content_div):
        return None

    title_el = soup.select_one("div#page-title")
    title = title_el.get_text(strip=True) if title_el else ""

    image_urls = extract_image_urls(content_div)
    body_text, citation = clean_content(content_div)

    summary = ""
    for para in body_text.split("\n\n"):
        para = para.strip()
        if para and not para.startswith("#") and not para.startswith(">"):
            summary = para[:300]
            break

    tags = [t.get_text(strip=True) for t in soup.select("div.page-tags a")]

    return {
        "title": title,
        "tags": tags,
        "summary": summary,
        "content": body_text,
        "citation": citation,
        "license": "CC BY-SA 3.0",
        "images": image_urls,
    }


# ----------------------------------------------------------------------------
# Building entries
# ----------------------------------------------------------------------------
def meta_fields(slot, status):
    """Fields that always come from the hub page."""
    return {
        "id": slot["id"],
        "number": slot["number"],
        "range": slot["range"],
        "parent": slot["parent"],
        "name": slot["name"],
        "status": status,
        "url": slot["url"],
    }


def make_stub(slot, status):
    entry = meta_fields(slot, status)
    entry.update({
        "title": slot["link_text"],
        "tags": [],
        "summary": NO_DATA_SUMMARY,
        "content": NO_DATA_CONTENT,
        "citation": "",
        "license": "CC BY-SA 3.0",
        "images": [],
    })
    return entry


def make_documented(slot, page):
    entry = meta_fields(slot, "documented")
    entry["title"] = page["title"] or slot["link_text"]
    for key in ("tags", "summary", "content", "citation", "license", "images"):
        entry[key] = page[key]
    return entry


def load_previous():
    """Last good copy of every documented level, keyed by id (used as a fallback)."""
    if not os.path.exists(OUTPUT_FILE):
        return {}
    try:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {
            e["id"]: e
            for e in data.get("levels", [])
            if e.get("id") and e.get("content") and e.get("status", "documented") == "documented"
        }
    except Exception as e:
        print(f"(could not read previous {OUTPUT_FILE}: {e})", file=sys.stderr)
        return {}


def summarize(slots):
    by_range = {}
    for s in slots:
        r = by_range.setdefault(s["range"], {"slots": 0, "no_data": 0})
        r["slots"] += 1
        if s["no_data"]:
            r["no_data"] += 1
    print("Slots per range:", file=sys.stderr)
    for rng, c in by_range.items():
        print(f"  {rng:>12}: {c['slots']:4d} slots, {c['no_data']:4d} NO DATA", file=sys.stderr)


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="only read the hub pages and print counts; fetch nothing else, write nothing")
    parser.add_argument("--limit", type=int, default=0,
                        help="only fetch the first N documented pages (for testing)")
    args = parser.parse_args()

    print("Reading hub pages...", file=sys.stderr)
    slots = discover_slots()
    no_data_count = sum(1 for s in slots if s["no_data"])
    print(f"Found {len(slots)} slots ({no_data_count} NO DATA, "
          f"{len(slots) - no_data_count} with a real name).", file=sys.stderr)
    summarize(slots)

    if len(slots) < MIN_EXPECTED_SLOTS:
        print(f"!! Only {len(slots)} slots found (expected at least {MIN_EXPECTED_SLOTS}). "
              f"The wiki layout may have changed. Leaving {OUTPUT_FILE} untouched.", file=sys.stderr)
        sys.exit(1)

    if args.dry_run:
        print("Dry run: nothing fetched, nothing written.", file=sys.stderr)
        return

    previous = load_previous()
    levels = []
    counts = {"documented": 0, "no_data": 0, "unavailable": 0}
    fetched = 0
    to_fetch = sum(1 for s in slots if not s["no_data"])

    for slot in slots:
        if slot["no_data"]:
            levels.append(make_stub(slot, "no_data"))
            counts["no_data"] += 1
            continue

        if args.limit and fetched >= args.limit:
            # testing mode: don't fetch more, but keep the slot in the list
            levels.append(make_stub(slot, "unavailable"))
            counts["unavailable"] += 1
            continue

        fetched += 1
        print(f"[{fetched}/{to_fetch}] {slot['url']}", file=sys.stderr)
        page = None
        try:
            page = scrape_level(slot["url"])
        except Exception as e:
            print(f"  !! failed: {e}", file=sys.stderr)

        if page is not None:
            levels.append(make_documented(slot, page))
            counts["documented"] += 1
        elif slot["id"] in previous:
            print("  (using last good copy from previous run)", file=sys.stderr)
            old = previous[slot["id"]]
            entry = make_documented(slot, old)
            levels.append(entry)
            counts["documented"] += 1
        else:
            print("  (page not available -> unavailable stub)", file=sys.stderr)
            levels.append(make_stub(slot, "unavailable"))
            counts["unavailable"] += 1

    output = {"counts": counts, "levels": levels}
    tmp = OUTPUT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUTPUT_FILE)  # swap in only once fully written

    print(f"Wrote {OUTPUT_FILE}: {len(levels)} entries "
          f"({counts['documented']} documented, {counts['no_data']} no_data, "
          f"{counts['unavailable']} unavailable).", file=sys.stderr)


if __name__ == "__main__":
    main()
