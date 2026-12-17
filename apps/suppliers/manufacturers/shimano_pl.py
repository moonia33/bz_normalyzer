"""fish.shimano.com/pl-PL serijų puslapiai -> ManufacturerContent(source="shimano", language="pl").

Originalūs Shimano PL aprašymai. Spec lentelės stulpelis „KOD PRODUKTU“ = Shimano tiekėjo kodas.
translate_lang PL aprašymą naudoja tiesiogiai (RETAIL_TEXT_SOURCES), OpenAI verčia tik pavadinimą/SEO.
Akamai atmeta naršyklės User-Agent be naršyklės fingerprint'o, todėl naudojamas bot UA + Accept-Language.
"""

from __future__ import annotations

import html
import re

from lxml import html as lxml_html

from apps.suppliers.manufacturers import http

SOURCE = "shimano"
LANGUAGE = "pl"
SITEMAP = "https://fish.shimano.com/pl-PL/sitemap.xml"
_LOC = re.compile(r"<loc>\s*(https://fish\.shimano\.com/pl-PL/product/[^<\s]+\.html)\s*</loc>")
_CODE_HEADER = re.compile(r"^kod\b", re.IGNORECASE)
# Dalis pl-PL puslapių palikti su anglišku aprašymu – be lenkiškų raidžių aprašymas neimamas.
_POLISH = re.compile(r"[ąćęłńóśźż]", re.IGNORECASE)


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def _description(tree) -> str:
    nodes = tree.xpath('//div[contains(@class,"product__description_section__content")]')
    if not nodes:
        return ""
    node = nodes[0]
    for bad in node.xpath(".//button|.//script|.//style"):
        bad.getparent().remove(bad)
    for br in node.xpath(".//br"):
        br.tail = "\n" + (br.tail or "")
    lines: list[str] = []
    for block in node.xpath(".//p|.//li") or [node]:
        prefix = "- " if block.tag == "li" else ""
        lines.extend(prefix + _clean(line) for line in block.text_content().split("\n") if _clean(line))
    return "\n".join(lines)


def _sections(tree, heading: str) -> list[dict]:
    sections = []
    for table in tree.xpath('//table[contains(@class,"spec-table__table")]'):
        rows = [[_clean(cell.text_content()) for cell in tr.xpath("./th|./td")] for tr in table.xpath(".//tr")]
        if not rows or not rows[0] or not _CODE_HEADER.match(rows[0][0]):
            continue
        headers = rows[0]
        values = {}
        for cells in rows[1:]:
            code = (cells[0] if cells else "").strip().upper()
            if code:
                values[code] = {h: v for h, v in zip(headers[1:], cells[1:]) if h and v}
        if values:
            sections.append({"heading": heading, "text": "", "rows": values})
    return sections


def parse_page(content: bytes | str) -> dict | None:
    """Prekės puslapis -> {series, intro, sections, codes, images}; kategorijos puslapis (be kodų) -> None."""
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    tree = lxml_html.fromstring(text)
    intro = _description(tree)
    series = _clean(tree.xpath("string(//title)").split("|")[0])
    sections = _sections(tree, series)
    codes = sorted({code for section in sections for code in section["rows"]})
    if not codes:
        return None
    images = [
        src.split("/jcr:content")[0]
        for src in dict.fromkeys(tree.xpath("//img/@src"))
        if "/Product/PRD_" in src
    ][:1]
    return {
        "series": series,
        "intro": intro if _POLISH.search(intro) else "",
        "sections": sections,
        "codes": codes,
        "images": images,
    }


def crawl(languages=(), delay: float = http.MIN_DELAY, limit: int = 0, s=None, sleep=None):
    """Sitemap -> kiekvienas /product/ puslapis; True tik nuskaičius visus."""
    if languages and LANGUAGE not in languages:
        return True
    if s is None:
        s = http.session()
        s.headers["Accept-Language"] = LANGUAGE
    kwargs = {"sleep": sleep} if sleep else {}
    response = http.get(s, SITEMAP, delay, **kwargs)
    if response is None or response.status_code != 200:
        return False
    complete = True
    urls = (html.unescape(url) for url in _LOC.findall(response.text))
    for n, url in enumerate(dict.fromkeys(urls)):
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
