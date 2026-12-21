"""Tiekėjo projekto / specialios pirkimo kainos -> `SupplierPromotion(cost_only=True)`.

Pvz. Albatros „Projektas“ failas: NomNr*, Kaina be nuolaidos*, Kaina su nuolaida + PVM,
Nuolaidos %. Mažinama tik savikaina (`Offer.cost_discount_percent`), pardavimo kaina lieka.
% skaičiuojamas nuo offer'io pirkimo kainos (kaina su nuolaida be PVM), o jei offer'io dar
nėra – imamas failo „Nuolaidos %“.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.functions import Upper
from django.utils import timezone

from apps.ingestion.models import Offer
from apps.suppliers.models import Supplier, SupplierPromotion
from apps.suppliers.promotions import SOURCES, apply_discounts

COLUMNS = {
    "code": ("nomnr", "code", "kodas"),
    "name": ("pavadinimas", "item", "name"),
    "price": ("kaina su nuolaida + pvm",),
    "percent": ("nuolaidos %",),
}


def _decimal(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).replace(",", ".").replace("%", "").strip())
    except InvalidOperation:
        return None


def _code(value) -> str:
    return str(value if value is not None else "").strip().removesuffix(".0").upper()


def read_rows(path: Path) -> list[dict]:
    from openpyxl import load_workbook

    sheet = load_workbook(path, read_only=True, data_only=True).active
    rows = sheet.iter_rows(values_only=True)
    header = [str(h or "").replace("*", "").strip().lower() for h in next(rows)]
    index = {}
    for key, names in COLUMNS.items():
        for i, h in enumerate(header):
            if h in names:
                index[key] = i
                break
    if "code" not in index or ("price" not in index and "percent" not in index):
        raise CommandError(f"Nežinomas failo formatas: {header}")
    out = []
    for row in rows:
        code = _code(row[index["code"]])
        if not code:
            continue
        get = lambda k: row[index[k]] if k in index else None  # noqa: E731
        out.append(
            {
                "code": code,
                "name": str(get("name") or "")[:500],
                "price": _decimal(get("price")),
                "percent": _decimal(get("percent")),
            }
        )
    return out


def cost_percent(row: dict, offer: Offer | None, vat_rate: Decimal) -> int | None:
    purchase = offer.purchase_price if offer is not None else None
    if row["price"] is not None and purchase:
        net = row["price"] / (1 + vat_rate)
        pct = (1 - net / Decimal(purchase)) * 100
        return max(0, min(99, int(pct.quantize(Decimal("1")))))
    if row["percent"] is not None:
        pct = row["percent"] * 100 if row["percent"] <= 1 else row["percent"]
        return int(pct.quantize(Decimal("1")))
    return None


class Command(BaseCommand):
    help = "Projekto pirkimo kainos (tik savikaina) iš Excel -> SupplierPromotion(cost_only)."

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--supplier", default="albatros")
        parser.add_argument("--reference", default="PROJEKTAS")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, path, supplier, reference, dry_run, **opts):
        supplier_obj = Supplier.objects.filter(code=supplier).first()
        if supplier_obj is None:
            raise CommandError(f"Nėra tiekėjo {supplier}")
        if supplier in SOURCES:
            raise CommandError(f"{supplier} akcijas sinchronizuoja B2B – projekto kainų čia neįkelti")
        rows = read_rows(Path(path))
        vat = Decimal(str(supplier_obj.vat_rate if supplier_obj.vat_rate is not None else "0.21"))
        offers = {
            _code(o.sku or o.external_id): o
            for o in Offer.objects.annotate(code_upper=Upper("external_id")).filter(
                supplier=supplier_obj, code_upper__in=[r["code"] for r in rows]
            )
        }
        now = timezone.now()
        missing, skipped, plan = [], [], []
        for row in rows:
            offer = offers.get(row["code"])
            if offer is None:
                missing.append(row["code"])
            pct = cost_percent(row, offer, vat)
            if pct is None:
                skipped.append(row["code"])
                continue
            plan.append((row, pct, offer))
            self.stdout.write(
                f"{row['code']}\t{pct}%\tpirkimo {offer.purchase_price if offer else '-'}"
                f"\tsu nuolaida be PVM {(row['price'] / (1 + vat)).quantize(Decimal('0.01')) if row['price'] else '-'}"
            )
        self.stdout.write(
            f"Eilučių: {len(rows)}, įrašoma: {len(plan)}, be offer'io: {len(missing)} {missing[:20]}, "
            f"praleista: {skipped}"
        )
        if dry_run:
            return
        with transaction.atomic():
            for row, pct, _offer in plan:
                SupplierPromotion.objects.update_or_create(
                    supplier=supplier_obj,
                    code=row["code"],
                    defaults={
                        "name": row["name"],
                        "reference": reference,
                        "discount_percent": pct,
                        "cost_only": True,
                        "in_stock": True,
                        "is_active": True,
                        "ended_at": None,
                        "last_seen_at": now,
                    },
                )
        self.stdout.write(f"Offer'ių savikaina pakeista: {apply_discounts(supplier_obj)}")
