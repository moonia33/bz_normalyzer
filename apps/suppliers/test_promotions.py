from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings

from apps.ingestion.models import Offer
from apps.suppliers import promotions
from apps.suppliers.models import Supplier, SupplierPromotion

ORDER_HTML = """
<div id="basket_token" style="display:none;">abc123</div>
<div>Offer applies to discount reference <b><a href="javascript:void(0);" class="getDiscLink" id="FC"><b><em>FC</em></b></a></b> - 10% FC Discount &nbsp; <b>Offer</b> = 10 % discount<br/></div>
<div>Offer applies to discount reference <b><a href="javascript:void(0);" class="getDiscLink" id="CLEAR50"><b><em>CLEAR50</em></b></a></b> - 50% CLEARANCE &nbsp; <b>Offer</b> = 50 % discount<br/></div>
"""
REF_HTML = """<b>Products available for discount code CLEAR50:</b><br/>CLEAR50 Discount reference applies to product: <b><a class="addDiscoProd" data-link="NPR420" href="javascript:void(0);"><b>NPR420</b></a></b> - Fox Rage Heated Gilet XL<br/>
CLEAR50 Discount reference applies to product: <b><a class="addDiscoProd" data-link="GRD196" href="javascript:void(0);"><b>GRD196</b></a></b> - Ethos XRS &amp; Feeder<br/>
"""


class ParseTests(TestCase):
    def test_ref_items_with_html_in_name(self):
        html = (
            '<a class="addDiscoProd" data-link="A1" href="#"><b>A1</b></a></b> - Gilet <i>XL</i><br/>'
            '<a class="addDiscoProd" data-link="B2" href="#"><b>B2</b></a></b> - Plain'
        )
        self.assertEqual(promotions.parse_fox_ref_items(html), [("A1", "Gilet XL"), ("B2", "Plain")])

    def test_offer_refs(self):
        self.assertEqual(promotions.parse_fox_offer_refs(ORDER_HTML), {"FC": 10, "CLEAR50": 50})

    def test_ref_items(self):
        self.assertEqual(
            promotions.parse_fox_ref_items(REF_HTML),
            [("NPR420", "Fox Rage Heated Gilet XL"), ("GRD196", "Ethos XRS & Feeder")],
        )


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    PIPELINE_ALERT_EMAILS=["ops@example.com"],
    PROMOTION_ALERT_EMAILS=["admin@example.com", "info@example.com"],
)
class SyncTests(TestCase):
    def setUp(self):
        self.supplier = Supplier.objects.create(code="fox", name="FOX", sku_prefix="FX.")
        self.a = self._offer("A1", stock=10)
        self.b = self._offer("B1", stock=0, is_available=False)
        self.c = self._offer("C1", stock=10)

    def _offer(self, code, **kw):
        defaults = {"stock": 10, "is_available": True, "purchase_price": Decimal("10"), "rrp_price": Decimal("25")}
        defaults.update(kw)
        return Offer.objects.create(
            supplier=self.supplier, external_id=code, sku=code, name=f"Prekė {code}", **defaults
        )

    def _sync(self, listed):
        with patch.dict(promotions.SOURCES, {"fox": lambda: listed}):
            return promotions.sync_promotions(self.supplier)

    def _listed(self, *codes, pct=50, ref="CLEAR50"):
        return {c: {"reference": ref, "discount_percent": pct, "name": c} for c in codes}

    def test_new_promotions_apply_discount_and_notify_only_in_stock(self):
        stats = self._sync(self._listed("A1", "B1", "ZZ9"))
        self.assertEqual(stats["new"], 1)
        self.assertEqual(stats["active"], 2)  # ZZ9 – ne mūsų kataloge
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.c.refresh_from_db()
        self.assertEqual((self.a.discount_percent, self.b.discount_percent, self.c.discount_percent), (50, 50, None))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["admin@example.com", "info@example.com"])
        self.assertIn("1 naujos", mail.outbox[0].subject)
        self.assertIn("FX.A1", mail.outbox[0].body)
        self.assertNotIn("FX.B1", mail.outbox[0].body)

    def test_unchanged_list_sends_nothing(self):
        self._sync(self._listed("A1"))
        self._sync(self._listed("A1"))
        self.assertEqual(len(mail.outbox), 1)

    def test_out_of_stock_and_removed_are_ended(self):
        self._sync(self._listed("A1", "C1"))
        Offer.objects.filter(pk=self.a.pk).update(stock=0, is_available=False)
        stats = self._sync(self._listed("A1"))
        self.assertEqual((stats["new"], stats["ended"]), (0, 2))
        body = mail.outbox[-1].body
        self.assertIn("baigėsi likutis", body)
        self.assertIn("išimta iš išpardavimo", body)
        self.c.refresh_from_db()
        self.assertIsNone(self.c.discount_percent)
        self.assertFalse(SupplierPromotion.objects.get(code="C1").is_active)

    def test_back_in_stock_is_new(self):
        self._sync(self._listed("B1"))
        Offer.objects.filter(pk=self.b.pk).update(stock=10, is_available=True)
        stats = self._sync(self._listed("B1"))
        self.assertEqual(stats["new"], 1)
        self.assertIn("vėl yra likutis", mail.outbox[-1].body)

    def test_fetch_failure_keeps_discounts(self):
        self._sync(self._listed("A1"))

        def boom():
            raise promotions.PromotionError("prisijungti nepavyko")

        with patch.dict(promotions.SOURCES, {"fox": boom}):
            stats = promotions.sync_promotions(self.supplier)
            promotions.sync_promotions(self.supplier)
        self.assertIn("error", stats)
        self.a.refresh_from_db()
        self.assertEqual(self.a.discount_percent, 50)
        self.assertTrue(SupplierPromotion.objects.get(code="A1").is_active)
        failures = [m for m in mail.outbox if "nepavyko" in m.subject]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].to, ["ops@example.com"])

    def test_apply_restores_discount_after_full_import(self):
        self._sync(self._listed("A1"))
        Offer.objects.filter(pk=self.a.pk).update(discount_percent=None)
        self.assertEqual(promotions.apply_discounts(self.supplier), 1)
        self.a.refresh_from_db()
        self.assertEqual(self.a.discount_percent, 50)

    def test_supplier_without_source_untouched(self):
        other = Supplier.objects.create(code="albatros", name="Albatros")
        offer = Offer.objects.create(supplier=other, external_id="X", sku="X", name="X", discount_percent=30)
        self.assertIsNone(promotions.sync_promotions(other))
        self.assertEqual(promotions.apply_discounts(other), 0)
        offer.refresh_from_db()
        self.assertEqual(offer.discount_percent, 30)


class DryRunAndImportTests(TestCase):
    def setUp(self):
        self.supplier = Supplier.objects.create(code="fox", name="FOX", sku_prefix="FX.")
        self.offer = Offer.objects.create(
            supplier=self.supplier, external_id="A1", sku="A1", name="A1", stock=5, is_available=True
        )
        self.listed = {"A1": {"reference": "CLEAR40", "discount_percent": 40, "name": "A1"}}

    def test_preview_rolls_back(self):
        with patch.dict(promotions.SOURCES, {"fox": lambda: self.listed}):
            with promotions.preview_promotions(self.supplier) as stats:
                self.assertEqual(stats["new"], 1)
                self.assertEqual(Offer.objects.get(pk=self.offer.pk).discount_percent, 40)
        self.assertIsNone(Offer.objects.get(pk=self.offer.pk).discount_percent)
        self.assertFalse(SupplierPromotion.objects.exists())

    def test_run_import_restores_discount(self):
        from apps.ingestion.models import ImportJob
        from apps.ingestion.pipeline import run_import
        from apps.suppliers.models import SupplierFeed

        with patch.dict(promotions.SOURCES, {"fox": lambda: self.listed}):
            promotions.sync_promotions(self.supplier, notify=False)
        Offer.objects.filter(pk=self.offer.pk).update(discount_percent=None)
        feed = SupplierFeed.objects.create(supplier=self.supplier, name="f", url="http://x")
        adapter = type("A", (), {"fetch": lambda self, uploaded_path=None: b"", "iter_items": lambda self, p: []})()
        with patch("apps.ingestion.pipeline.resolve_adapter", return_value=adapter):
            run_import(ImportJob.objects.create(supplier=self.supplier, feed=feed))
        self.assertEqual(Offer.objects.get(pk=self.offer.pk).discount_percent, 40)


class CostTests(TestCase):
    def setUp(self):
        self.supplier = Supplier.objects.create(code="fox", name="FOX", sku_prefix="FX.")
        self.offer = Offer.objects.create(
            supplier=self.supplier, external_id="A1", sku="A1", name="A1", stock=5,
            is_available=True, purchase_price=Decimal("10.00"), selling_price=Decimal("20.00"),
        )

    def test_promotion_reduces_cost_net(self):
        from apps.catalog_export.services import offer_prices, offer_terms

        listed = {"A1": {"reference": "CLEAR40", "discount_percent": 40, "name": "A1"}}
        with patch.dict(promotions.SOURCES, {"fox": lambda: listed}):
            promotions.sync_promotions(self.supplier, notify=False)
        offer = Offer.objects.select_related("supplier").get(pk=self.offer.pk)
        self.assertEqual(offer.cost_discount_percent, 40)
        self.assertEqual(offer_prices(offer)[1], Decimal("6.00"))
        self.assertEqual(offer_terms(offer, primary=True)["cost_net"], "6.00")
        with patch.dict(promotions.SOURCES, {"fox": lambda: {}}):
            promotions.sync_promotions(self.supplier, notify=False)
        offer = Offer.objects.select_related("supplier").get(pk=self.offer.pk)
        self.assertIsNone(offer.cost_discount_percent)
        self.assertEqual(offer_prices(offer)[1], Decimal("10.00"))


class CostOnlyTests(TestCase):
    def setUp(self):
        self.supplier = Supplier.objects.create(code="albatros", name="Albatros", sku_prefix="AL.")
        self.offer = Offer.objects.create(
            supplier=self.supplier, external_id="1594964", sku="1594964", name="PENN", stock=1,
            is_available=True, purchase_price=Decimal("161.65"), selling_price=Decimal("242.48"),
            discount_percent=10,
        )

    def _promo(self, pct=25, active=True):
        return SupplierPromotion.objects.create(
            supplier=self.supplier, code="1594964", reference="PROJEKTAS",
            discount_percent=pct, cost_only=True, is_active=active,
        )

    def test_reduces_cost_keeps_sale_discount(self):
        from apps.catalog_export.services import offer_prices

        self._promo()
        self.assertEqual(promotions.apply_discounts(self.supplier), 1)
        offer = Offer.objects.select_related("supplier").get(pk=self.offer.pk)
        self.assertEqual(offer.cost_discount_percent, 25)
        self.assertEqual(offer.discount_percent, 10)
        self.assertEqual(offer_prices(offer)[1], Decimal("121.24"))

    def test_no_cost_only_promotions_untouched(self):
        Offer.objects.filter(pk=self.offer.pk).update(cost_discount_percent=5)
        self.assertEqual(promotions.apply_discounts(self.supplier), 0)
        self.assertEqual(Offer.objects.get(pk=self.offer.pk).cost_discount_percent, 5)

    def test_inactive_promotion_clears_cost(self):
        self._promo()
        promotions.apply_discounts(self.supplier)
        self._promo_other = SupplierPromotion.objects.create(
            supplier=self.supplier, code="OTHER", reference="PROJEKTAS", discount_percent=15, cost_only=True,
        )
        SupplierPromotion.objects.filter(code="1594964").update(is_active=False)
        promotions.apply_discounts(self.supplier)
        offer = Offer.objects.get(pk=self.offer.pk)
        self.assertIsNone(offer.cost_discount_percent)
        self.assertEqual(offer.discount_percent, 10)

    def test_fox_cost_only_promotion_keeps_sale_price(self):
        fox = Supplier.objects.create(code="fox", name="FOX", sku_prefix="FX.")
        offer = Offer.objects.create(
            supplier=fox, external_id="B1", sku="B1", name="B1", stock=1, purchase_price=Decimal("10"),
        )
        SupplierPromotion.objects.create(
            supplier=fox, code="B1", reference="PROJEKTAS", discount_percent=20, cost_only=True,
        )
        promotions.apply_discounts(fox)
        offer.refresh_from_db()
        self.assertEqual(offer.cost_discount_percent, 20)
        self.assertIsNone(offer.discount_percent)

    def test_command_from_project_file(self):
        import tempfile

        from django.core.management import call_command
        from openpyxl import Workbook

        Offer.objects.create(
            supplier=self.supplier, external_id="9628y", sku="9628y", name="STROFT", stock=92,
            purchase_price=Decimal("23.14"),
        )
        wb = Workbook()
        ws = wb.active
        ws.append(["NomNr*", "Pavadinimas", "Kiekis*", "Kaina be nuolaidos*", "Kaina su nuolaida + PVM", "Nuolaidos %"])
        ws.append(["1594964", "PENN", 1, 161.6529, 146.700007, 0.25])
        ws.append(["9628Y", "STROFT", 1, 9.0909, 11, 0])
        ws.append(["1653627", "Prologic", 2, 87.02, 89.50, 0.15])
        with tempfile.NamedTemporaryFile(suffix=".xlsx") as fh:
            wb.save(fh.name)
            call_command("import_promotion_costs", fh.name, "--dry-run", stdout=open("/dev/null", "w"))
            self.assertFalse(SupplierPromotion.objects.exists())
            call_command("import_promotion_costs", fh.name, stdout=open("/dev/null", "w"))
        promos = dict(SupplierPromotion.objects.values_list("code", "discount_percent"))
        self.assertEqual(promos, {"1594964": 25, "9628Y": 61, "1653627": 15})
        self.assertTrue(all(SupplierPromotion.objects.values_list("cost_only", flat=True)))
        self.assertEqual(Offer.objects.get(external_id="1594964").cost_discount_percent, 25)
        self.assertEqual(Offer.objects.get(external_id="1594964").discount_percent, 10)
        self.assertEqual(Offer.objects.get(external_id="9628y").cost_discount_percent, 61)

    def test_command_refuses_b2b_promotion_supplier(self):
        from django.core.management import CommandError, call_command

        Supplier.objects.create(code="fox", name="FOX", sku_prefix="FX.")
        with self.assertRaises(CommandError):
            call_command("import_promotion_costs", "/nonexistent.xlsx", "--supplier", "fox")
