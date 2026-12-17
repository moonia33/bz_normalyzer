"""Savybių / variantų pavadinimų ir reikšmių žodyno vertimas (AttributeTranslation).

Kiekviena unikali (ašis, EN tekstas) verčiama vieną kartą; eksportas vertimus siunčia
feature `name_translations` / `value_translations` ir option vertimuose.

    python manage.py translate_attributes --language lt --language pl --dry-run
    python manage.py translate_attributes --language lt --language pl
"""

import json
import re
from collections import Counter

import requests
from django.core.management.base import BaseCommand, CommandError

from apps.catalog.attribute_i18n import NAME, VALUE, axis_key, translatable
from apps.catalog.models import AttributeTranslation
from apps.catalog_export.services import _axis_label, build_catalog_payload
from apps.corecfg.models import get_config
from apps.ingestion.management.commands.translate_lang import (
    DEFAULT_MODEL,
    LANG_NAMES,
    OPENAI_API_URL,
    _openai_headers,
)
from apps.suppliers.models import Supplier

CHAT_ENDPOINT = f"{OPENAI_API_URL}/chat/completions"
MAX_ATTEMPTS = 3

PROMPT = """Tu verti žvejybos reikmenų parduotuvės prekių savybių pavadinimus ir reikšmes į {lang} kalbą.

Gausi JSON objektą {{"<id>": {{"savybė": "...", "tekstas": "..."}}}}. „savybė“ – kontekstas
(pvz. „Color“, „Rod Type“); jei savybė „(pavadinimas)“, tekstas yra pats savybės pavadinimas.
Tekstas dažniausiai angliškas, kartais lietuviškas.

Taisyklės:
- Versk bendrinius žodžius: spalvas, medžiagas, tipus, veikimą, dydžių žodžius
  (Black, Floating, Sinking, Fast, Spin, One Size, Polyester, Waterproof, for 3 rods).
- NEVERSK gamintojo vardinių pavadinimų: modelių, serijų, prekių ženklų, raštų ir spalvų
  pavadinimų, kurie yra masalo / prekės vardas (Real Holographic Shad, Ghost Minnow,
  Emerald Perch, Monster Tigernut, Robin Red, Krill Peach), kodų, skaičių, matavimo vienetų
  (mm, cm, m, g, kg, lb, ft, oz), dydžių žymėjimų (S, M, XL, 3XL, #6, 2/0).
- Mišriame tekste versk tik bendrinius žodžius, kitką palik kaip yra
  („Yellow 0.215mm“ → geltona + „0.215mm“; „Size 16 0,17 mm“ → dydis + „16 0,17 mm“).
- Savybių pavadinimus versk trumpai, kaip e-parduotuvės filtre; vienetą palik skliaustuose
  („Weight gram“ → svoris (g)).
- Visus skaičius ir kodus (005, 3.5gou, 0.215mm) palik tekste.
- Pirmos raidės dydį išlaikyk kaip šaltinyje („Black“ → „Juoda“).
- Jei nėra ką versti – grąžink tekstą nepakeistą.

Grąžink tik JSON: {{"items": {{"<id>": "<vertimas>"}}}} su visais id."""


def collect_entries(supplier_codes=()) -> dict[tuple[str, str, str], str]:
    """{(kind, ašis, EN tekstas): savybės pavadinimas} iš to, ką eksportas siunčia į BE."""
    codes = list(supplier_codes) or sorted(
        Supplier.objects.filter(offers__is_published=True)
        .values_list("code", flat=True)
        .distinct()
    )
    entries: dict[tuple[str, str, str], str] = {}

    def add(kind, axis, source, context):
        source = str(source or "").strip()
        if source and (kind == NAME or translatable(source)):
            entries.setdefault((kind, axis_key(axis), source[:255]), context)

    for code in codes:
        for item in build_catalog_payload(code)["items"]:
            features = list(item["features"])
            for variant in item["variants"]:
                features.extend(variant["features"])
            for feature in features:
                name = feature["name_translations"].get("en", "")
                add(NAME, feature["code"], name, "(pavadinimas)")
                add(VALUE, feature["code"], feature["value_translations"].get("en"), name)
            for axis, labels in (item.get("option_labels") or {}).items():
                name = _axis_label(axis)
                add(NAME, axis, name, "(pavadinimas)")
                for label in labels.values():
                    add(VALUE, axis, label, name)
    return entries


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def _numbers(text: str) -> Counter:
    """Visi skaičiai kaip žetonai (16 ≠ 160), 0,215 = 0.215; vienetai (pcs → vnt.) gali būti verčiami."""
    return Counter(number.replace(",", ".") for number in _NUMBER.findall(text))


def _accept(source: str, text: str) -> str:
    """Vertimas, praradęs ar pakeitęs šaltinio skaičių, atmetamas; pirmos raidės dydis kaip šaltinyje."""
    if _numbers(source) - _numbers(text):
        return ""
    if source[:1].isupper() and text[:1].islower():
        return text[:1].upper() + text[1:]
    return text


def _translate(chunk, lang: str, model: str) -> dict[tuple, str]:
    payload = {
        str(i): {"savybė": context, "tekstas": key[2]} for i, (key, context) in enumerate(chunk)
    }
    body = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": PROMPT.format(lang=LANG_NAMES[lang])},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
    }
    last_error = None
    for _attempt in range(MAX_ATTEMPTS):
        try:
            response = requests.post(CHAT_ENDPOINT, headers=_openai_headers(), json=body, timeout=180)
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            items = json.loads(content).get("items") or {}
            return {
                key: _accept(key[2], str(items.get(str(i)) or "").strip()[:255])
                for i, (key, _context) in enumerate(chunk)
            }
        except (requests.RequestException, ValueError, KeyError) as exc:
            last_error = exc
    raise CommandError(f"OpenAI klaida: {last_error}")


class Command(BaseCommand):
    help = "Savybių/variantų pavadinimų ir reikšmių žodyno vertimas su OpenAI (AttributeTranslation)."

    def add_arguments(self, parser):
        parser.add_argument("--language", action="append", required=True)
        parser.add_argument("--supplier", action="append", default=[])
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--limit", type=int, default=0)
        parser.add_argument("--chunk", type=int, default=80)
        parser.add_argument("--model", default="")

    def handle(self, *args, **opts):
        languages = list(dict.fromkeys(opts["language"]))
        bad = [lang for lang in languages if lang == "en" or lang not in LANG_NAMES]
        if bad:
            raise CommandError(f"Nepalaikoma kalba: {', '.join(bad)}")
        model = opts["model"] or get_config("translation_model", DEFAULT_MODEL)
        entries = collect_entries(opts["supplier"])
        names = sum(1 for key in entries if key[0] == NAME)
        self.stdout.write(f"Unikalių įrašų: {len(entries)} (pavadinimų {names}, reikšmių {len(entries) - names})")
        for lang in languages:
            existing = set(
                AttributeTranslation.objects.filter(language=lang).values_list("kind", "axis", "source")
            )
            missing = [(key, ctx) for key, ctx in sorted(entries.items()) if key not in existing]
            if opts["limit"]:
                missing = missing[: opts["limit"]]
            self.stdout.write(f"[{lang}] jau išversta {len(entries) - len(missing)}, trūksta {len(missing)}")
            if opts["dry_run"]:
                for (kind, axis, source), _ctx in missing[:30]:
                    self.stdout.write(f"  {kind} {axis}: {source}")
                continue
            written = 0
            for start in range(0, len(missing), opts["chunk"]):
                chunk = missing[start : start + opts["chunk"]]
                result = _translate(chunk, lang, model)
                # be atsakymo – neįrašoma, kitas paleidimas bandys iš naujo
                rows = [
                    AttributeTranslation(kind=kind, axis=axis, source=source, language=lang, text=text)
                    for (kind, axis, source), _ctx in chunk
                    if (text := result.get((kind, axis, source)))
                ]
                AttributeTranslation.objects.bulk_create(rows, ignore_conflicts=True)
                written += len(rows)
                self.stdout.write(f"[{lang}] {written}/{len(missing)}")
            self.stdout.write(self.style.SUCCESS(f"[{lang}] įrašyta {written}"))
