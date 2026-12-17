from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

from apps.catalog.parts import PART_CATEGORY_RX
from apps.ingestion.dto import NormalizedItem
from apps.suppliers.adapters.base import AdapterError, BaseAdapter
from apps.suppliers.adapters.registry import register_adapter

_MEAS = r"\d+(?:[.,]\d+)?"

# Nuotraukų URL bazė (spec instructions.md)
_PICTURE_BASE = "http://www.shimanoshop-eu.com/Shop/Artikel_KenmerkOptie/"

# desc2 token -> ašis. Tvarka svarbi: ilgesni/konkretesni šablonai pirmi.
_TOKEN_PATTERNS: list[tuple[re.Pattern, str]] = [
    # Ritės dydis: 'C2500S', '2500HG', 'C3000M', 'C5000' – 'C'/'D' raidė
    # arba >=4 skaitmenys (3-skaitmeniai '008' yra color kodai)
    (re.compile(r"^([CcDd]\d{3,5}[A-Z]{0,3}|\d{4,5}[A-Z]{0,3})$"), "reel_size"),
    # Perdavimo greitis: 'XG', 'HG', 'MHG', 'SXG', 'PG'
    (re.compile(r"^(?:S?XG|H?H?G|MHG|PG|HG)$"), "gear_ratio"),
    # Ritės tipas pirmame žodyje
    (re.compile(r"^(?:Spin|Spinning|Cast|Casting|Tele|Fly)$", re.I), "rod_type"),
    # Veiksmas (action)
    (
        re.compile(r"^(?:EX-FAST|XFAST|FAST|MEDIUM|MODERATE|SLOW|PARABOLIC)$", re.I),
        "action",
    ),
    # Skaičius sekcijų: '2pc', '1+1pc', '4pc'
    (re.compile(r"^(\d+(?:\+\d+)?)\s*pc\.?$", re.I), "sections"),
    # EGI diapazonas: 'EGI:1.8-3.8'
    (re.compile(r"^EGI:" + _MEAS + r"(?:-" + _MEAS + r")?$", re.I), "egi"),
    # Imperialus ilgis: 8'3" / 5'5"
    (re.compile(r"^\d+'\d+\"?$"), "length_imperial"),
    # Metrinis ilgis: 2,70m / 2.40m / 50m (meškerė/valas)
    (re.compile(r"^(" + _MEAS + r")m$", re.I), "length"),
    # Masalo/voblerio ilgis: 85mm / 220mm (be kablelio arba >=1)
    (re.compile(r"^(" + _MEAS + r")mm$", re.I), "size"),
    # Metimo svoris: 12-28g / 30-90g (diapazonas)
    (re.compile(r"^(" + _MEAS + r")-(" + _MEAS + r")g$", re.I), "casting_weight"),
    # Svoris: 87g / 150g
    (re.compile(r"^(" + _MEAS + r")g$", re.I), "weight"),
    # Stiprumas kg: 11,93kg
    (re.compile(r"^(" + _MEAS + r")kg$", re.I), "strength"),
    # Stiprumas lb: 80lb / 8-16 lbs / 30-50lbs
    (re.compile(r"^(" + _MEAS + r")-?(" + _MEAS + r")?lbs?$", re.I), "strength_lb"),
    # Valo ilgis: '150m', '300m' – tas pats 'length' regex aukščiau
]

# Skliaustų/uodegos 'section N' rod sections
_SECTION_RE = re.compile(r"^(.*?)\s+section\s+(\d+)\s*$", re.I)

# Spalvų žodynas (kaip korda) – liekana su spalvos žodžiu -> 'color'
_COLOR_WORDS = {
    "red", "green", "blue", "yellow", "black", "white", "grey", "gray",
    "purple", "camo", "olive", "brown", "pink", "orange", "silver",
    "gold", "charcoal", "navy", "burgundy", "teal", "khaki", "beige",
    "cream", "ivory", "turquoise", "magenta", "shad", "shiner", "chart",
    "chartreuse", "ghost", "clown", "mirror", "clear", "ayu", "chiayu",
    "sexy", "sunny", "smelt", "wakasagi", "sardine", "anchovy", "mackerel",
    "pearl", "neon", "fire", "tiger", "zebra", "rainbow", "luminous",
    "multi",
}

_SPARE_ITEMGROUPS = {
    "reel parts",
    "spools",
    "aspire pole sections",
    "carp cruncher pole sections",
    "catana pole sections",
    "exage pole sections",
    "fireblood pole sections",
    "generic pole kits",
    "rod sections (excl poles)",
    "diaflash pole sections",
}


# Prekės be tiekėjo grupės (itemgroup '.') -> grupė pagal pavadinimą.
# Kelias 'Uncategorized > <grupė>' sumapinamas map_shimano_categories;
# neatpažinta -> 'Uncategorized' (nepriskirta).
_LENGTH_RX = re.compile(
    r"\d+[.,]\d+\s*m\b|\b\d+'\s*\d*\"?|\b\d{3}\s*cm\b|\b\d+(?:\+\d+)?\s*pcs?\b|#\d",
    re.I,
)
_CODE_TOKEN_RX = re.compile(r"^(?=.*\d)(?=.*[A-Z])[A-Z0-9/#+-]{7,}$")
_SPARE_NAME_RX = re.compile(r"\bsection\b|\bsec\.?\s*\d|\bspare\b|\bspool\b|top kit", re.I)
_SPARE_CODE_TAIL_RX = re.compile(r"\btip\b|-tip|-[a-z]?\d+$", re.I)
_REEL_SIZE_RX = re.compile(r"\b[CD]?\d{3,5}[A-Z]{0,4}\b")
_REEL_HINT_RX = re.compile(
    r"\b(?:S?XG|HG|PG|MHG)\b|\b(?:left|right) hand\b|\bF[ADEFJKC]\b", re.I
)
_GROUP_RULES: list[tuple[str, re.Pattern]] = [
    (
        "Landing net handles and heads",
        re.compile(r"landing\s*(?:net\s*)?(?:nh|handle|ha\b)|net handle|landing net.*\bpan\b", re.I),
    ),
    ("Landing nets", re.compile(r"landing net|rubber net", re.I)),
    ("Keepnets", re.compile(r"keepnet", re.I)),
    ("Mats", re.compile(r"^luggage\b.*\bmat\b|\bstalk mat\b|\bunhooking mat\b", re.I)),
    ("Luggage", re.compile(r"^luggage\b|\bbag\b|holdall|\bsleeve\b|\bcase\b|wallet", re.I)),
    ("Fluorocarbon lines", re.compile(r"fluoro", re.I)),
    ("Braided lines", re.compile(r"braid|power ?pro|kairiki", re.I)),
    ("Mono lines", re.compile(r"\bmono\b|monofil|\b\d+\s*m\s+\d[.,]\d+\s*mm\b", re.I)),
    ("Sunglasses", re.compile(r"eyewear|sunglass", re.I)),
    ("Clothing", re.compile(r"t-shirt|jacket|hoodie|\bcap\b|\bhat\b|beanie|trousers|glove|\bsocks?\b", re.I)),
]
_LURE_RX = re.compile(
    r"^lure\b|spoon|bantam|ledge runner|ocea stinger|\b\d{2,3}\s*mm\b", re.I
)
_LURE_RULES: list[tuple[str, re.Pattern]] = [
    ("Spoons", re.compile(r"spoon", re.I)),
    ("Squid jigs", re.compile(r"\begi\b|sephia|squid", re.I)),
    ("Metal jigs", re.compile(r"\bjig\b|-jig|butterfly|stinger|baku|metal shot", re.I)),
]
_REEL_RULES: list[tuple[str, re.Pattern]] = [
    ("Sea reels", re.compile(r"talica|tyrnos|2-speed|lever drag|electric|\bplays\b", re.I)),
    ("Carp reels", re.compile(r"baitrunner|big pit|\bxtd\b|\bxsd\b|\bxsc\b", re.I)),
]
_ROD_RX = re.compile(
    r"^rod\b|spinning|\bspin\b|casting|\bcast\b|\bboat\b|feeder|waggler|\bmatch\b|bolo|"
    r"\bpole\b|surf|carp|spod|marker|trolling|jigging|\bfly\b|quiver|\btele\b|stalker|"
    r"specialist|pilk|vertical|sea ?bass|trout|eging|stand ?-?up|barbel|mod-fast|\bfast\b|"
    r"\b(?:gls|imx(?:-pro)?|nrx\+?|gcx|cnq|e6x|glx)\b|intensity|\btx-|perch|pike|zander|"
    r"\b[SB]?\d{2,3}(?:S?UL|L|ML|M|MH|H|XH)\b",
    re.I,
)
_ROD_RULES: list[tuple[str, re.Pattern]] = [
    ("Fly rods", re.compile(r"\bfly\b|#\d|\b\d{3,5}-\d\b", re.I)),
    ("Float rods", re.compile(r"\bpole\b|bolo|waggler|\bmatch\b|\bfloat\b|margin", re.I)),
    ("Catfish rods", re.compile(r"catfish", re.I)),
    (
        "Boat rods",
        re.compile(
            r"\bboat\b|trolling|stand ?-?up|deep drop|\bpilk|slow jig|\bjig(?:ging)? cast|"
            r"\btype (?:j|slj|jig)|game type|tataki|spiral",
            re.I,
        ),
    ),
    ("Feeder rods", re.compile(r"feeder|quiver|bait up|picker", re.I)),
    (
        "Carp rods",
        re.compile(r"carp|spod|marker|stalker|specialist|barbel|\btx-|intensity|\d+\+?\s*lb", re.I),
    ),
    ("Surf rods", re.compile(r"surf|sargo|low rider", re.I)),
]


def _is_spare_item(item: dict[str, Any]) -> bool:
    itemgroup = item["itemgroup"]
    return (
        itemgroup.lower() in _SPARE_ITEMGROUPS
        or bool(PART_CATEGORY_RX.search(itemgroup))
        or item.get("inferred_group") == "Spare parts"
    )

def _infer_group(desc1: str, desc2: str) -> str:
    """'Rod Sienna Spinning Cork 3.00 30-80g' -> 'Spinning rods';
    'CATBTTELD40 Section 1M' -> 'Spare parts'; neatpažinta -> ''."""
    text = f"{desc1} {desc2}".strip()
    first = text.split()[0] if text else ""
    if _SPARE_NAME_RX.search(text) or (
        _CODE_TOKEN_RX.match(first) and _SPARE_CODE_TAIL_RX.search(text)
    ):
        return "Spare parts"
    if re.match(r"aero (?:x\s*)?tip\b", text, re.I) or (
        re.search(r"\btip\b", text, re.I) and re.search(r"\d(?:[.,]\d+)?\s*oz\b", text, re.I)
    ):
        return "Feeder tips"
    for group, rx in _GROUP_RULES:
        if rx.search(text):
            return group
    rod_like = bool(_LENGTH_RX.search(text))
    if _LURE_RX.search(text) and not rod_like:
        for group, rx in _LURE_RULES:
            if rx.search(text):
                return group
        return "Hard lures"
    if (
        re.match(r"^(?:reel|kołowrotek)\b", text, re.I)
        or (
            _REEL_SIZE_RX.search(text)
            and _REEL_HINT_RX.search(text)
            and not rod_like
            and not _ROD_RX.search(text)
        )
    ):
        for group, rx in _REEL_RULES:
            if rx.search(text):
                return group
        return "Spinning reels"
    if rod_like or _ROD_RX.search(text):
        for group, rx in _ROD_RULES:
            if rx.search(text):
                return group
        return "Spinning rods"
    return ""


# Valų grupės/pavadinimai: tik juose 'kg' reiškia stiprumą, kitur – svorį
# (boilių pakuotė 'Boillie Krill Peach 20mm - 3kg').
_LINE_CONTEXT_RX = re.compile(
    r"\b(?:lines?|braids?|mono\w*|fluoro\w*|powerpro|kairiki|leaders?|hook\s?(?:length|link)s?)\b",
    re.I,
)


def _is_line_context(itemgroup: str, desc1: str) -> bool:
    return bool(_LINE_CONTEXT_RX.search(f"{itemgroup} {desc1}"))


# Meškerės: vienas 'NNg' (be diapazono) yra metimo svoris, ne prekės svoris
# ('Rod Ultegra XR Surf Hybrid 4,25m 250g 3pc'). Meškerės ilgis visada su kableliu,
# valų ilgis – sveikas skaičius ('300m'), masalų – 'mm'.
_ROD_CONTEXT_RX = re.compile(r"\brods?\b", re.I)
_ROD_LENGTH_RX = re.compile(r"\b\d+[.,]\d+\s*m\b", re.I)


def _is_rod_context(itemgroup: str, desc1: str, desc2: str) -> bool:
    return bool(_ROD_CONTEXT_RX.search(f"{itemgroup} {desc1}") or _ROD_LENGTH_RX.search(desc2))


def _parse_desc2(
    desc2: str, code: str = "", line_context: bool = True, rod_context: bool = False
) -> tuple[dict[str, str], str]:
    """'85mm 008 St Sexy Shad' -> {size, color}; 'Spin 2.70m 12-28g 2pc' ->
    {rod_type, length, casting_weight, sections}. Liekana -> color/variantas.
    Prekės kodas desc2 viduje ('59VZNM70T08 AYU') pašalinamas.
    'kg' be valo konteksto -> weight. Meškerių 'NNg' -> casting_weight.
    Atskiri '-' skirtukai praleidžiami.
    Grąžina (ašys, desc2-be-kodo)."""
    axes: dict[str, str] = {}
    leftover: list[str] = []
    kept: list[str] = []
    code_l = code.lower()
    tokens = [t for t in desc2.split() if t != "-"]
    # Multi-token '8-16 lbs': sujungiama prieš match'inimą
    merged: list[str] = []
    for token in tokens:
        if merged and re.fullmatch(r"lbs?\.?", token, re.I) and re.fullmatch(
            _MEAS + r"(?:-" + _MEAS + r")?", merged[-1]
        ):
            merged[-1] = merged[-1] + "lb"
            continue
        merged.append(token)
    for token in merged:
        if code_l and token.lower() == code_l:
            continue
        kept.append(token)
    for token in kept:
        matched = False
        for pattern, axis in _TOKEN_PATTERNS:
            m = pattern.match(token)
            if m:
                if axis in ("size", "line_diameter"):
                    # 0,40mm -> line_diameter; 85mm -> size
                    value = m.group(1)
                    try:
                        numeric = float(value.replace(",", "."))
                        axis = "line_diameter" if numeric < 1 else "size"
                    except ValueError:
                        pass
                    axes[axis] = m.group(0)
                elif axis == "casting_weight":
                    single = axes.get(axis, "")
                    if single and "-" not in single:
                        # 'jig 38g plug 6-32g': pavienė meškerės reikšmė lieka svoriu
                        axes.setdefault("weight", single)
                    axes[axis] = f"{m.group(1)}-{m.group(2)}g"
                elif axis == "strength_lb":
                    axes[axis] = m.group(0).lower()
                elif axis == "strength" and not line_context:
                    axes["weight"] = m.group(0)
                elif axis == "weight" and rod_context and "casting_weight" not in axes:
                    axes["casting_weight"] = m.group(0)
                else:
                    axes[axis] = m.group(0)
                matched = True
                break
        if not matched:
            leftover.append(token)
    if leftover:
        rest = " ".join(leftover).strip()
        if re.match(r"^\d{3}\b", rest) or any(
            w.lower() in _COLOR_WORDS for w in leftover
        ):
            axes.setdefault("color", rest)
        else:
            axes.setdefault("variantas", rest)
    return axes, " ".join(kept)


# Galinis 3-skaitmenis varianto/spalvos indeksas: 'Flügel Flat 70 012' ->
# 'Flügel Flat 70'. 2-skaitmenis modelio nr ('Flat 70') lieka.
_INDEX_RE = re.compile(r"^(.*?)\s+\d{3}$")


def _clean_desc1(desc1: str, desc2: str = "") -> tuple[str, str]:
    """'YASPIC26 section 1' -> ('YASPIC26', '1').
    'Flügel Flat 70 012' -> ('Flügel Flat 70', '') kai desc2 ne tuščias."""
    d1 = desc1.strip()
    m = _SECTION_RE.match(d1)
    if m:
        return m.group(1).strip(), m.group(2)
    if desc2.strip():
        mi = _INDEX_RE.match(d1)
        if mi:
            return mi.group(1).strip(), ""
    return d1, ""


def _code_stem(code: str) -> str:
    """'Z3922ZE006' -> 'Z3922ZE'; '59VZNM70T08' -> '59VZNM70T';
    'SHMLKMBY' (be galinių skaitmenų) -> ''."""
    stem = re.sub(r"\d+$", "", code.strip())
    return stem if stem != code.strip() and len(stem) >= 4 else ""


@register_adapter
class ShimanoAdapter(BaseAdapter):
    """Shimano ArtExpPLNF_Baltic.txt (';' CSV, latin-1).

    Grupavimas: (brand, desc1-be-'section N') -> variantai; ašys iš desc2
    token'ų. Atsarginės dalys (tuščias desc2) -> variantless produktai.
    """

    code = "shimano"

    def fetch(self, uploaded_path: str | None = None) -> bytes:
        if uploaded_path or self.feed.file:
            return super().fetch(uploaded_path)
        # ftp://host/path + config username/password
        parsed = urlparse(self.feed.url)
        if parsed.scheme == "ftp":
            from ftplib import FTP

            ftp = FTP(parsed.hostname, timeout=int(self.config.get("timeout", 60)))
            ftp.login(
                self.config.get("username") or parsed.username or "",
                self.config.get("password") or parsed.password or "",
            )
            ftp.set_pasv(True)
            buf = io.BytesIO()
            ftp.retrbinary("RETR " + parsed.path.lstrip("/"), buf.write)
            ftp.quit()
            return buf.getvalue()
        return super().fetch()

    def parse(self, payload: bytes) -> Iterator[dict[str, Any]]:
        try:
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = payload.decode("latin-1")
        reader = csv.reader(io.StringIO(text), delimiter=";")
        header = next(reader, None)
        if not header:
            return
        items = []
        for row in reader:
            if len(row) < 17:
                continue
            cells = [c.strip() for c in row]
            code = cells[1] or cells[2]  # Shimanoitem == 3rd item nr
            if not code:
                continue
            desc1 = cells[4]
            desc2 = cells[5]
            ean = cells[3]
            brand = cells[13] or "Shimano"
            picture = cells[14]
            itemgroup = cells[12]
            base_desc1, section = _clean_desc1(desc1, desc2)
            inferred_group = _infer_group(desc1, desc2) if itemgroup == "." else ""
            group = inferred_group or itemgroup
            line_context = _is_line_context(group, desc1)
            axes, desc2_clean = (
                _parse_desc2(
                    desc2,
                    code,
                    line_context=line_context,
                    rod_context=not line_context and _is_rod_context(group, desc1, desc2),
                )
                if desc2
                else ({}, desc2)
            )
            if section:
                axes["section"] = section
            items.append(
                {
                    "short_item_no": cells[0],
                    "code": code,
                    "ean": ean,
                    "desc1": desc1,
                    "desc2": desc2_clean,
                    "base_desc1": base_desc1,
                    "section": section,
                    "product_group": "",
                    "axes": axes,
                    "price": self._to_decimal(cells[7]),
                    "sales_price": self._to_decimal(cells[8]),
                    "cnv": cells[10],
                    "stock_flag": cells[11],
                    "itemgroup": itemgroup,
                    "inferred_group": inferred_group,
                    "brand": brand,
                    "picture": picture,
                    "raw": cells,
                }
            )

        # Barkodų dublikatai (kaip Korda): pirmasis laimi
        seen_eans: set[str] = set()
        for item in items:
            ean = item.get("ean") or ""
            if ean and ean in seen_eans:
                item["duplicate_ean"] = ean
                item["ean"] = ""
            elif ean:
                seen_eans.add(ean)

        # Grupavimas dviejuose etapuose:
        # 1) kodų stem'as (be galinių skaitmenų): 'Z3922ZE006'+'Z3922ZE005'
        #    -> 'Z3922ZE'. Tai Shimano šeimos konvencija.
        # 2) fallback (brand, base_desc1) — kodams be bendro stem'o
        #    (pvz. akiniai 'SHMLKMBY'/'SHMMCMBBM').
        # Parts (be ašių / spare itemgroup) -> variantless.
        stem_groups: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            stem = _code_stem(item["code"])
            if stem:
                stem_groups.setdefault(stem.lower(), []).append(item)
        desc_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for stem_l, members in stem_groups.items():
            if len(members) == 1:
                m = members[0]
                key = (m["brand"].lower(), m["base_desc1"].lower())
                desc_groups.setdefault(key, []).append(m)
        for item in items:
            if not _code_stem(item["code"]):
                key = (item["brand"].lower(), item["base_desc1"].lower())
                desc_groups.setdefault(key, []).append(item)
        groups = [m for m in stem_groups.values() if len(m) > 1]
        groups += [m for m in desc_groups.values() if len(m) > 1]
        for members in groups:
            for m in members:
                m["product_group"] = ""
            members = [m for m in members if not _is_spare_item(m)]
            has_axes = any(m["axes"] for m in members)
            group_code = (
                _group_code([m["code"] for m in members])
                if has_axes and len(members) > 1
                else ""
            )
            if group_code:
                combos: dict[tuple, list[dict[str, Any]]] = {}
                for m in members:
                    combos.setdefault(
                        tuple(sorted(m["axes"].items())), []
                    ).append(m)
                for combo, same in combos.items():
                    if len(same) > 1:
                        for m in same:
                            m["axes"]["variantas"] = m["code"]
            for m in members:
                m["product_group"] = group_code
        yield from items

    @staticmethod
    def _text(value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    def normalize(self, row: dict[str, Any]) -> NormalizedItem:
        code = self._text(row.get("code"))
        if not code:
            raise AdapterError(f"Shimano: trūksta kodo: {repr(row)[:200]}")
        desc1 = self._text(row.get("desc1"))
        desc2 = self._text(row.get("desc2"))
        name = f"{desc1} {desc2}".strip() or code
        brand = self._text(row.get("brand")) or "Shimano"
        base_desc1 = self._text(row.get("base_desc1")) or desc1
        product_group = self._text(row.get("product_group"))
        # base_name tik grupuotoms prekėms; parts -> '' (variantless)
        base_name = ""
        if product_group:
            base_name = base_desc1
            if brand and brand.lower() not in base_name.lower():
                base_name = f"{brand} {base_name}"
        picture = self._text(row.get("picture"))
        images = [_PICTURE_BASE + picture] if picture else []
        stock_flag = self._text(row.get("stock_flag")).upper()
        in_stock_qty = int(self.config.get("in_stock_qty") or 99)
        stock = in_stock_qty if stock_flag == "Y" else 0
        cnv = self._to_int(row.get("cnv"))
        itemgroup = self._text(row.get("itemgroup"))
        if itemgroup == ".":
            inferred = self._text(row.get("inferred_group"))
            category_path = f"Uncategorized > {inferred}" if inferred else "Uncategorized"
        else:
            category_path = itemgroup
        axes = {k: v for k, v in (row.get("axes") or {}).items() if v}
        extra = {
            "identifiers": {
                "art_no": code,
                "product_group": product_group,
                "short_item_no": self._text(row.get("short_item_no")),
                "trade_pack_qty": cnv if cnv > 1 else None,
            },
            "base_name": base_name,
            "product_group": product_group,
            "duplicate_ean": self._text(row.get("duplicate_ean")),
            "stock_flag": stock_flag,
            "rrp_price": row.get("sales_price"),
            "trade_pack_qty": cnv if cnv > 1 else None,
        }
        extra = _clean(extra)
        return NormalizedItem(
            external_id=code,
            sku=code,
            name=name,
            ean=self._text(row.get("ean")),
            brand_name=brand,
            category_path=category_path,
            description=name,
            attributes={"axes": axes} if axes else {},
            images=images,
            stock=stock,
            purchase_price=row.get("price"),
            currency="EUR",
            is_available=stock_flag == "Y",
            extra={k: v for k, v in extra.items() if v not in (None, "")},
            raw=_clean(row),
        )


def _group_code(codes: list[str]) -> str:
    """Bendras ilgiausias prefiksas, min 4 simboliai (pvz. 'Z3M85ZE0')."""
    codes = sorted(codes)
    prefix = codes[0]
    for c in codes[1:]:
        while not c.startswith(prefix) and prefix:
            prefix = prefix[:-1]
    return prefix if len(prefix) >= 4 else codes[0]


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    return value
