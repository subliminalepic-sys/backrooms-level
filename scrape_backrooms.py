"""
Backrooms Wikidot -> clean JSON scraper
----------------------------------------
Produces a single `levels.json` file containing one entry per level page,
cleaned of navigation/UI clutter, ready to be consumed by a VRChat Udon
world via VRCStringDownloader + VRCJson.

Usage:
    pip install requests beautifulsoup4
    python scrape_backrooms.py

Output:
    levels.json  -- in the same folder, upload this (or point a GitHub
                    Pages / GitHub Gist URL at it) for your VRChat world
                    to fetch at runtime.

Licensing note:
    Backrooms Wiki content is CC BY-SA 3.0. This script preserves the
    page's own citation string in each entry's "citation" field --
    display it in your world's UI so you stay attribution-compliant.
"""

import json
import re
import time
import sys
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

BASE = "https://backrooms-wiki.wikidot.com"
HEADERS = {
    "User-Agent": "BackroomsVRChatIndexer/1.0 (personal fan project; contact: you@example.com)"
}
# Be polite: Wikidot is a community wiki, not an API. Keep requests slow.
REQUEST_DELAY_SECONDS = 2.0

# The wiki's own curated "Levels" hub pages. These list exactly the
# levels (and numbered sub-levels) the wiki itself organizes, in the
# same structure a visitor clicking through the site would see --
# unlike the tag index, this excludes old/archived page versions.
HUB_PAGES = [
    "normal-levels-i",
    "unnumbered-levels",
]


def get(url):
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    time.sleep(REQUEST_DELAY_SECONDS)
    return resp.text


def discover_level_urls():
    """
    Find every level page by reading the wiki's own curated hub pages
    (the "Levels" / "Unnumbered Levels" pages), rather than Wikidot's
    tag index. This matches what a visitor browsing the site actually
    sees, and skips old archived:* page revisions.

    Order is preserved exactly as the hub page lists it (top to bottom,
    depth-first through nested bullets) -- e.g. Level 0, then its
    sub-levels 0.1 / 0.2 / 0.3 nested under it, then Level 1, then its
    own sub-levels, and so on -- rather than alphabetizing afterward.
    """
    ordered_urls = []
    seen = set()
    for hub in HUB_PAGES:
        hub_url = f"{BASE}/{hub}"
        html = get(hub_url)
        soup = BeautifulSoup(html, "html.parser")
        content = soup.select_one("div#page-content")
        if content is None:
            continue
        # content.select("li") returns elements in document order, which
        # for a nested <ul><li> list is already depth-first (a level's
        # sub-levels come immediately after it, before the next level).
        for li in content.select("li"):
            a = li.find("a", href=True)
            if a is None:
                continue
            href = a["href"]
            full_url = urljoin(BASE, href)
            # Keep only links that stay on this wiki (skip off-site refs,
            # anchors, and the "edit"/"discuss" style links Wikidot adds).
            if full_url.startswith(BASE) and "#" not in href and "/forum/" not in full_url:
                clean_url = full_url.split("?")[0]
                if clean_url not in seen:
                    seen.add(clean_url)
                    ordered_urls.append(clean_url)
    return ordered_urls


def extract_image_urls(page_content_div):
    """
    Collect real image URLs from the page content, in reading order.
    We store URLs only (not image bytes) -- VRCImageDownloader fetches
    an image by URL at runtime in Udon, so the JSON just needs to tell
    it where to look.
    """
    urls = []
    for img in page_content_div.select("img"):
        src = img.get("src")
        if not src:
            continue
        # Skip tiny flag icons / UI chrome images, keep real content images
        if "local--files" in src or src.startswith("http"):
            if "flag" in src.lower():
                continue
            full = urljoin(BASE, src)
            if full not in urls:
                urls.append(full)
    return urls


def clean_content(page_content_div):
    """
    Strip Wikidot UI chrome out of the #page-content block:
    - collapsible "Info" / licensing boxes
    - the licensing/citation footer (captured separately)
    - edit/discuss/tag widgets
    Returns (body_text_markdown_ish, citation_text)
    """
    soup_copy = BeautifulSoup(str(page_content_div), "html.parser")

    citation_text = ""
    # Licensing/citation blocks are usually inside a collapsible block
    # whose toggle text contains "Licensing" -- grab it, then remove it.
    for collapsible in soup_copy.select("div.collapsible-block"):
        header = collapsible.get_text(" ", strip=True)
        if "Licens" in header or "Citation" in header:
            citation_text = collapsible.get_text(" ", strip=True)
            collapsible.decompose()

    # Remove other known chrome: image attribution popups, rating module,
    # tag list, page options bar if present inside content.
    for selector in [
        "div.page-rate-widget-box",
        "div.page-tags",
        "div#page-options-bottom",
        "div.info-container",   # "Info" popup boxes
        "div.licensebox",
    ]:
        for el in soup_copy.select(selector):
            el.decompose()

    body_text = html_to_simple_markdown(soup_copy)
    return body_text.strip(), citation_text


def html_to_simple_markdown(node):
    """
    Minimal, dependency-free HTML -> TextMeshPro rich-text converter.
    TMP natively understands <b>, <i>, <size=...>, <color=...>, and \n,
    so a string built this way can be assigned straight to a TMP Text
    component's .text property in Udon -- no markdown parser needed.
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
            size_pct = max(190 - (level * 15), 110)  # bigger for h1, smaller for h6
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
    # Collapse excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def scrape_level(url):
    html = get(url)
    soup = BeautifulSoup(html, "html.parser")

    title_el = soup.select_one("div#page-title")
    title = title_el.get_text(strip=True) if title_el else url.rsplit("/", 1)[-1]

    content_div = soup.select_one("div#page-content")
    if content_div is None:
        return None

    image_urls = extract_image_urls(content_div)
    body_text, citation = clean_content(content_div)

    # First paragraph as a short summary for list/search previews
    summary = ""
    for para in body_text.split("\n\n"):
        para = para.strip()
        if para and not para.startswith("#") and not para.startswith(">"):
            summary = para[:300]
            break

    tags = [t.get_text(strip=True) for t in soup.select("div.page-tags a")]

    slug = url.rstrip("/").rsplit("/", 1)[-1]

    return {
        "id": slug,
        "title": title,
        "url": url,
        "tags": tags,
        "summary": summary,
        "content": body_text,
        "citation": citation,
        "license": "CC BY-SA 3.0",
        "images": image_urls,
    }


def main():
    print("Discovering level pages...", file=sys.stderr)
    urls = discover_level_urls()
    print(f"Found {len(urls)} pages.", file=sys.stderr)

    levels = []
    for i, url in enumerate(urls, 1):
        print(f"[{i}/{len(urls)}] Scraping {url}", file=sys.stderr)
        try:
            entry = scrape_level(url)
            if entry:
                levels.append(entry)
        except Exception as e:
            print(f"  !! failed: {e}", file=sys.stderr)

    with open("levels.json", "w", encoding="utf-8") as f:
        json.dump({"levels": levels}, f, ensure_ascii=False, indent=2)

    print(f"Wrote levels.json with {len(levels)} entries.", file=sys.stderr)


if __name__ == "__main__":
    main()
