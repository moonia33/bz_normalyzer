"""shop.stroft.de (STROFT gamintojo WooCommerce parduotuvė) -> ManufacturerContent(source="stroft-shop").

Variantų SKU = Albatros kodas (pvz. `9628Y`), kiekvienas variantas turi savo nuotrauką (spalva,
ilgis). Naudojamas kaip mažmenininko šaltinis: tik kodo nuotrauka (`specs.code_images`), be
grupavimo ir parametrų (vokiški atributai nereikalingi).
"""

from __future__ import annotations

import html as html_lib
import json
import re
from urllib.parse import urlsplit

from lxml import html as lxml_html

from apps.suppliers.manufacturers import http

SOURCE = "stroft-shop"
LANGUAGE = "de"
SITEMAP = "https://shop.stroft.de/product-sitemap.xml"
HOSTS = {"shop.stroft.de"}
_LOC = re.compile(r"<loc>\s*([^<\s]+/produkt/[^<\s]+)\s*</loc>")
_VARIATIONS = re.compile(r'data-product_variations="([^"]*)"')


def parse_page(content: bytes | str) -> dict | None:
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    match = _VARIATIONS.search(text)
    if not match:
        return None
    try:
        variations = json.loads(html_lib.unescape(match.group(1)))
    except ValueError:
        return None
    if not isinstance(variations, list):
        return None
    code_images = {}
    for variation in variations:
        code = str(variation.get("sku") or "").strip().upper()
        image = variation.get("image") or {}
        src = image.get("full_src") or image.get("url")
        if code and src:
            code_images[code] = src
    if not code_images:
        return None
    title = " ".join(lxml_html.fromstring(text).xpath("string(//h1)").split())
    codes = sorted(code_images)
    return {
        "series": title,
        "intro": "",
        "codes": codes,
        "images": [],
        "sections": [{"heading": title, "text": "", "rows": {code: {} for code in codes}}],
        "code_images": code_images,
    }


def crawl(languages=(), delay: float = http.MIN_DELAY, limit: int = 0, s=None, sleep=None):
    """Sitemap -> kiekvienas prekės puslapis; True tik nuskaičius visus."""
    s = s or http.session()
    kwargs = {"sleep": sleep} if sleep else {}
    response = http.get(s, SITEMAP, delay, **kwargs)
    if response is None or response.status_code != 200:
        return False
    complete = True
    urls = [u for u in dict.fromkeys(_LOC.findall(response.text)) if urlsplit(u).hostname in HOSTS]
    for n, url in enumerate(urls):
        if limit and n >= limit:
            return False
        page = http.get(s, url, delay, **kwargs)
        if page is None or page.status_code != 200:
            complete = False
            continue
        parsed = parse_page(page.content)
        if parsed:
            yield LANGUAGE, url, parsed
    return complete
