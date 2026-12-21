import json
import tempfile

from decimal import Decimal
from io import BytesIO, StringIO

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from openpyxl import Workbook

from apps.catalog.models import Brand, Category, Product, ProductText
from apps.corecfg.models import Language
from apps.ingestion.models import ImportJob, Offer, OfferText
from apps.ingestion.pipeline import run_import
from apps.mapping.models import CategoryMapping
from apps.pricing.models import PriceAction, PriceRule
from apps.suppliers.models import FeedRole, SourceKind, Supplier, SupplierFeed


class ImportPipelineTests(TestCase):
    def test_json_feed_creates_published_offer(self):
        supplier = Supplier.objects.create(code="demo", name="Demo")
        category = Category.objects.create(name="Meškerės")
        CategoryMapping.objects.create(
            supplier=supplier,
            source_category_raw="Rods",
            source_sub_category_raw="",
            source_path="Rods",
            category=category,
        )
        PriceRule.objects.create(
            name="20%",
            priority=10,
            action=PriceAction.MARKUP_PERCENT,
            value=Decimal("20"),
        )
        payload = json.dumps(
            [
                {
                    "id": "SKU-1",
                    "title": "Spinningas",
                    "price": "10.00",
                    "category": "Rods",
                    "brand": "Shimano",
                    "stock": 3,
                    "image": "https://cdn.example/spinningas.jpg",
                }
            ]
        ).encode()
        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="JSON demo",
            kind=SourceKind.JSON_URL,
            adapter_code="generic_json",
            config={
                "fields": {
                    "external_id": "id",
                    "name": "title",
                    "purchase_price": "price",
                    "category_path": "category",
                    "brand_name": "brand",
                    "stock": "stock",
                    "images": "image",
                }
            },
        )
        feed.file.save("items.json", ContentFile(payload), save=True)
        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        run_import(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)
        offer = Offer.objects.get(supplier=supplier, external_id="SKU-1")
        self.assertEqual(offer.name, "Spinningas")
        self.assertEqual(offer.category, category)
        self.assertEqual(offer.selling_price, Decimal("12.00"))
        self.assertTrue(offer.is_published)
        self.assertIsNotNone(offer.product_id)

    def test_fox_adapter_uses_text_and_media_and_brand_fallback(self):
        supplier = Supplier.objects.create(code="fox", name="FOX")
        category = Category.objects.create(name="Accessories")
        CategoryMapping.objects.create(
            supplier=supplier,
            source_category_raw="Accessories",
            source_sub_category_raw="Float",
            source_path="Accessories > Float",
            category=category,
        )

        workbook = Workbook()
        base_ws = workbook.active
        base_ws.title = "BASE"
        base_ws.append(
            [
                "Art-No.",
                "Product Group",
                "Brand",
                "Name",
                "Trade EUR",
                "RRP EUR",
                "Barcode Single EAN",
                "Pack Quantity",
                "Category",
                "Sub Category",
                "Family",
            ]
        )
        base_ws.append(
            [
                "AAA-1",
                "GRP-1",
                "Fox Rage",
                "Variant One",
                "10.50",
                "20.99",
                "1111111111111",
                "5",
                "Accessories",
                "Float",
                "Family A",
            ]
        )
        base_ws.append(
            [
                "AAA-2",
                "GRP-1",
                "",
                "Variant Two",
                "12.00",
                "22.49",
                "2222222222222",
                "3",
                "Accessories",
                "Float",
                "Family A",
            ]
        )

        text_ws = workbook.create_sheet("TEXT")
        text_ws.append(
            [
                "Art-No.",
                "Product Group",
                "Brand",
                "Product Description",
                "Techn. Description",
                "Combined Full Text",
            ]
        )
        text_ws.append(
            [
                "AAA-1",
                "GRP-1",
                "Fox Rage",
                "Group Name",
                "Variant One Specs",
                "Line 1\nLine 2",
            ]
        )
        text_ws.append(
            [
                "AAA-2",
                "GRP-1",
                "",
                "Group Name",
                "Variant Two Specs",
                "Combined text second",
            ]
        )

        media_ws = workbook.create_sheet("MEDIA CLOUD LINKS")
        media_ws.append(["Art-No.", "Main", "Studio1"])
        media_ws.append(["AAA-1", "https://img.example.com/aaa-1-main.jpg", ""])
        media_ws.append(
            [
                "AAA-2",
                "https://img.example.com/aaa-2-main.jpg",
                "https://img.example.com/aaa-2-studio.jpg",
            ]
        )

        workbook.create_sheet("MEDIA FILES REFERENCE").append(["Art-No.", "Main"])
        workbook["MEDIA FILES REFERENCE"].append(["AAA-1", "aaa-1-main.jpg"])
        workbook["MEDIA FILES REFERENCE"].append(["AAA-2", "aaa-2-main.jpg"])

        specs_ws = workbook.create_sheet("SPECS")
        specs_ws.append(
            [
                "Art-No.",
                "Product Group",
                "Brand",
                "Name",
                "Size",
                "Unit Height",
                "Retail Height cm",
                "Retail Width cm",
                "Retail Depth cm",
                "Retail Weight gram",
            ]
        )
        specs_ws.append(["AAA-1", "GRP-1", "Fox Rage", "Variant One", "Medium", 10, 2.5, 29.6, 19.8, 178])
        specs_ws.append(["AAA-2", "GRP-1", "Fox Rage", "Variant Two", "Large", 12, 2.6, 30.0, 20.1, 180])

        payload = BytesIO()
        workbook.save(payload)

        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="FOX demo",
            kind=SourceKind.EXCEL_UPLOAD,
            adapter_code="fox",
        )
        feed.file.save("fox.xlsx", ContentFile(payload.getvalue()), save=True)
        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        run_import(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)

        first = Offer.objects.get(supplier=supplier, external_id="AAA-1")
        second = Offer.objects.get(supplier=supplier, external_id="AAA-2")

        # base_name = Product Description + brand prefiksas
        self.assertEqual(first.base_name, "Fox Rage Group Name")
        self.assertEqual(first.size_raw, "Medium")
        self.assertEqual(first.shipping_height_cm, Decimal("2.5"))
        self.assertEqual(first.shipping_width_cm, Decimal("29.6"))
        self.assertEqual(first.shipping_depth_cm, Decimal("19.8"))
        self.assertEqual(first.shipping_weight_kg, Decimal("0.178"))
        self.assertEqual(first.description, "Line 1\nLine 2")
        self.assertEqual(first.combined_full_text, "Line 1\nLine 2")
        self.assertEqual(first.category_raw, "Accessories")
        self.assertEqual(first.sub_category_raw, "Float")
        self.assertEqual(first.family_raw, "Family A")
        self.assertEqual(first.product_id, second.product_id)
        self.assertEqual(second.size_raw, "Large")
        self.assertEqual(first.product.size_raw, "Medium")
        self.assertEqual(first.product.shipping_height_cm, Decimal("2.5"))
        self.assertEqual(first.product.shipping_width_cm, Decimal("29.6"))
        self.assertEqual(first.product.shipping_depth_cm, Decimal("19.8"))
        self.assertEqual(first.product.shipping_weight_kg, Decimal("0.178"))
        self.assertEqual(first.rrp_price, Decimal("20.99"))
        # Pardavimo kaina = RRP EUR (su PVM); savikaina = Trade EUR be PVM
        self.assertEqual(first.selling_price, Decimal("20.99"))
        self.assertEqual(first.category, category)
        self.assertEqual(first.extra["identifiers"]["product_group"], "GRP-1")
        self.assertEqual(first.images, ["https://img.example.com/aaa-1-main.jpg"])
        self.assertEqual(first.main_image_url, "https://img.example.com/aaa-1-main.jpg")
        # Unit Height -> unit_height axis (gaminio matmuo, gali būti variantas)
        self.assertEqual(first.attributes["axes"]["unit_height"], 10)
        self.assertNotIn("Unit Height", first.attributes.get("features", {}))
        # Retail* matmenys -> kanoniniai Offer modelio laukai (Width/Height/Depth cm, Weight kg)
        self.assertEqual(first.shipping_width_cm, Decimal("29.6"))
        self.assertEqual(first.shipping_height_cm, Decimal("2.5"))
        self.assertEqual(first.shipping_depth_cm, Decimal("19.8"))
        self.assertEqual(first.shipping_weight_kg, Decimal("0.178"))
        self.assertNotIn("shipping_dimensions", first.attributes)
        # SPECS klasifikuota: Size -> 'size', Unit Height -> 'unit_height'
        self.assertEqual(
            first.attributes["axes"], {"size": "Medium", "unit_height": 10}
        )
        self.assertNotIn("specs", first.attributes)
        self.assertNotIn("image_files", first.attributes)

        self.assertEqual(second.brand_name_raw, "Fox Rage")
        self.assertEqual(second.brand.name, "Fox Rage")
        self.assertIsNotNone(second.product)
        self.assertEqual(second.product.brand.name, "Fox Rage")
        self.assertEqual(second.product.main_image_url, "https://img.example.com/aaa-2-main.jpg")
        self.assertEqual(second.product.base_name, "Fox Rage Group Name")
        self.assertEqual(
            second.images,
            [
                "https://img.example.com/aaa-2-main.jpg",
                "https://img.example.com/aaa-2-studio.jpg",
            ],
        )
        self.assertEqual(
            second.product.images,
            [
                "https://img.example.com/aaa-2-main.jpg",
                "https://img.example.com/aaa-2-studio.jpg",
            ],
        )
        self.assertNotIn("image_files", second.product.attributes)
        self.assertTrue(Brand.objects.filter(name="Fox Rage").exists())

    def test_fox_adapter_pack_fields_and_ean_fallback(self):
        """Trade Pack laukai + barkodų fallback.

        - Abu EAN -> ean=single, pack_barcode=tradepack
        - Tik single -> sold_as_pack=False
        - Tik tradepack -> ean=pack, sold_as_pack=True ('dėžė kaip prekė')
        """
        supplier = Supplier.objects.create(code="fox", name="FOX")

        workbook = Workbook()
        base_ws = workbook.active
        base_ws.title = "BASE"
        base_ws.append(
            [
                "Art-No.",
                "Product Group",
                "Brand",
                "Name",
                "Trade EUR",
                "RRP EUR",
                "Barcode Single EAN",
                "Barcode Tradepack EAN",
                "Pack Unit",
                "Pack Quantity",
                "Trade Pack QTY",
                "Category",
            ]
        )
        base_ws.append(
            [
                "AAA-1", "GRP-1", "Fox Rage", "Both EAN",
                "3.5", "6.99", "1111111111111", "5555555555551",
                "pcs", 1, 5, "Accessories",
            ]
        )
        base_ws.append(
            [
                "AAA-2", "GRP-1", "Fox Rage", "Single only",
                "4.11", "8.46", "2222222222222", "",
                "pcs", 1, 1, "Accessories",
            ]
        )
        base_ws.append(
            [
                "NZS-1", "GRP-2", "Fox Rage", "Pack only 60pcs",
                "0.5", "1.0", "", "5056212116980",
                "pcs", 1, 60, "Accessories",
            ]
        )

        payload = BytesIO()
        workbook.save(payload)
        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="FOX pack demo",
            kind=SourceKind.EXCEL_UPLOAD,
            adapter_code="fox",
        )
        feed.file.save("fox_pack.xlsx", ContentFile(payload.getvalue()), save=True)
        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        run_import(job)
        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)

        both = Offer.objects.get(supplier=supplier, external_id="AAA-1")
        self.assertEqual(both.ean, "1111111111111")
        self.assertEqual(both.pack_barcode, "5555555555551")
        self.assertEqual(both.pack_unit, "pcs")
        self.assertEqual(both.pack_quantity, 1)
        self.assertEqual(both.trade_pack_qty, 5)
        self.assertFalse(both.sold_as_pack)

        single = Offer.objects.get(supplier=supplier, external_id="AAA-2")
        self.assertEqual(single.ean, "2222222222222")
        self.assertEqual(single.pack_barcode, "")
        self.assertFalse(single.sold_as_pack)

        pack_only = Offer.objects.get(supplier=supplier, external_id="NZS-1")
        self.assertEqual(pack_only.ean, "5056212116980")
        self.assertEqual(pack_only.pack_barcode, "5056212116980")
        self.assertEqual(pack_only.trade_pack_qty, 60)
        self.assertTrue(pack_only.sold_as_pack)

    def test_korda_adapter_import(self):
        """Korda EPOS: RRP filtras, variantų grupavimas, pack kainos, metadata."""
        supplier = Supplier.objects.create(
            code="korda",
            name="Korda",
            purchase_price_includes_vat=False,
            selling_price_includes_vat=True,
        )

        workbook = Workbook()
        ws = workbook.active
        ws.title = "Current products"
        ws.append(
            [
                "Brand", "Code", "Description", "Selling price", "RRP",
                "Net Priced", "Trade Pack Size", "Trade Pack Price",
                "Barcode", "Stock", "Headgroup", "Subgroup",
                "Commodity code", "Country of origin", "Weight",
            ]
        )
        # Variantų pora: 'Size N' option, skliaustai ignoruojami
        ws.append(
            ["KORDA", "GF079", "F1 Eyed Hook Size 10 (Barbless/Eyed)",
             "0.60", "1.99", "no", "per piece", "",
             "5060137480001", "In stock", "Hooks", "Kamakura",
             "9507209000", "JP", "0.02"]
        )
        ws.append(
            ["KORDA", "GF080", "F1 Eyed Hook Size 12 (Barbless/Eyed)",
             "0.60", "1.99", "no", "per piece", "",
             "5060137480002", "In stock", "Hooks", "Kamakura",
             "9507209000", "JP", "0.02"]
        )
        # color + size uodega, 'Dark Olive M'
        ws.append(
            ["KORDA", "KC0253", "Compass Tee | Dark Olive M",
             "18.00", "29.99", "no", "per piece", "",
             "5060137480010", "In stock", "Clothing", "T-Shirts",
             "6109902000", "BD", "0.30"]
        )
        # Selling tuščias -> Trade Pack Price / qty ('per piece, sold per 5')
        ws.append(
            ["MAINLINE", "M01001", "Shelf Life Boilies | Tutti Frutti 10mm 200g",
             "", "5.99", "no", "per piece, sold per 5", "3.33",
             "5060509810826", "No stock", "Baits", "Boilies",
             "2309905100", "GB", "0.20"]
        )
        # Barkodo dublikatas (kompensacinė eilutė) – ean nueina tik pirmajai
        ws.append(
            ["KORDA", "GF079COMP", "F1 Eyed Hook Size 10 COMP",
             "0.60", "1.99", "no", "per piece", "",
             "5060137480001", "In stock", "Hooks", "Kamakura",
             "9507209000", "JP", "0.02"]
        )
        # praleidžiama: ne skaitinė RRP
        ws.append(
            ["KORDA", "BAD-1", "Invalid RRP item",
             "1.00", '"', "no", "per piece", "",
             "", "In stock", "Hooks", "Kamakura", "", "", ""]
        )
        # praleidžiama: Team / Marketing headgroup
        ws.append(
            ["KORDA", "TM-1", "Marketing item",
             "1.00", "9.99", "no", "per piece", "",
             "", "In stock", "Team / Marketing", "", "", "", ""]
        )

        payload = BytesIO()
        workbook.save(payload)
        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="Korda demo",
            kind=SourceKind.EXCEL_UPLOAD,
            adapter_code="korda",
        )
        feed.file.save("korda.xlsx", ContentFile(payload.getvalue()), save=True)
        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        run_import(job)
        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)

        # 7 eilutės -> 5 offer'iai (BAD-1 be RRP, TM-1 Team/Marketing)
        self.assertEqual(Offer.objects.filter(supplier=supplier).count(), 5)
        self.assertFalse(
            Offer.objects.filter(external_id__in=["BAD-1", "TM-1"]).exists()
        )

        hook = Offer.objects.get(external_id="GF079")
        hook2 = Offer.objects.get(external_id="GF080")
        # 'Size N' axis; skliaustų turinys ne option
        self.assertEqual(hook.attributes["axes"], {"size": "Size 10"})
        self.assertEqual(hook2.attributes["axes"], {"size": "Size 12"})
        # abu tame pačiame produkte (variantai)
        self.assertEqual(hook.product_id, hook2.product_id)
        self.assertEqual(hook.product.name, "Korda F1 Eyed Hook")
        # kainos: purchase = Selling price (net), selling = RRP (gross)
        self.assertEqual(hook.purchase_price, Decimal("0.60"))
        self.assertEqual(hook.selling_price, Decimal("1.99"))
        # metadata
        self.assertEqual(hook.ean, "5060137480001")
        self.assertEqual(hook.extra["commodity_code"], "9507209000")
        self.assertEqual(hook.extra["country_of_origin"], "JP")
        self.assertEqual(hook.shipping_weight_kg, Decimal("0.02"))
        self.assertEqual(hook.images, [])
        self.assertEqual(hook.stock, 99)  # 'In stock' -> numatytas kiekis
        self.assertTrue(hook.is_available)
        self.assertEqual(hook.category_raw, "Hooks")
        self.assertEqual(hook.sub_category_raw, "Kamakura")

        tee = Offer.objects.get(external_id="KC0253")
        self.assertEqual(
            tee.attributes["axes"], {"size": "M", "color": "Dark Olive"}
        )
        self.assertEqual(tee.base_name, "Korda Compass Tee")

        boilies = Offer.objects.get(external_id="M01001")
        # 'per piece, sold per 5' -> qty 5; purchase = 3.33/5
        self.assertEqual(boilies.trade_pack_qty, 5)
        self.assertEqual(boilies.purchase_price, Decimal("0.666"))
        self.assertEqual(boilies.selling_price, Decimal("5.99"))
        self.assertFalse(boilies.is_available)  # 'No stock'
        self.assertEqual(boilies.stock, 0)

        comp = Offer.objects.get(external_id="GF079COMP")
        self.assertEqual(comp.ean, "")
        self.assertEqual(comp.extra["duplicate_barcode"], "5060137480001")

    def test_korda_hook_families_grouping(self):
        """Guru kabliukai/rig'ai: plikas dydis prieš skliaustus,
        'Size N x M', '4 in'->'4 inch', '- repl.' uodega, 'II' žymuo."""
        from apps.suppliers.adapters.korda import _parse_description

        cases = [
            # (description, base, axes)
            ("Guru LWG Feeder Special 10 (Barbed/Eyed)",
             "Guru LWG Feeder Special", {"size": "10"}),
            ("Guru LWG Hook size 20 (Barbless/Eyed) II",
             "Guru LWG Hook II", {"size": "size 20"}),
            ("Guru LWG Hook size 20 (Barbless/Spade End)II",
             "Guru LWG Hook II", {"size": "size 20"}),
            ("Guru LWGS Pole Rigs 6' Size 14 x 8 (0.15mm) II",
             "Guru LWGS Pole Rigs 6' II",
             {"size": "Size 14 x 8", "line_diameter": "0.15mm"}),
            ("Guru SMWG Bait Bands Rig 4 inch  10 (0.22mm)",
             "Guru SMWG Bait Bands Rig 4 inch",
             {"size": "10", "line_diameter": "0.22mm"}),
            ("Guru SMWG Bait Bands Rig 4 in 14 (0.19mm)",
             "Guru SMWG Bait Bands Rig 4 inch",
             {"size": "14", "line_diameter": "0.19mm"}),
            ("Guru SMWG Bait Bands Rig 4 inch 16 (0.17mm) -  repl. for GRR155",
             "Guru SMWG Bait Bands Rig 4 inch",
             {"size": "16", "line_diameter": "0.17mm"}),
            ("Guru SMWG Standard Hair 15 inch Size 18 (0.15mm)",
             "Guru SMWG Standard Hair 15 inch",
             {"size": "Size 18", "line_diameter": "0.15mm"}),
        ]
        for description, want_base, want_axes in cases:
            base, axes, _ = _parse_description(description)
            self.assertEqual(base, want_base, description)
            self.assertEqual(axes, want_axes, description)

        # Plikas skaičius be skliaustų – lieka base (modelių numeriai)
        base, axes, _ = _parse_description("Guru Aventus 11")
        self.assertEqual(base, "Guru Aventus 11")
        self.assertEqual(axes, {})

    def test_korda_hook_families_import_merges_products(self):
        """GFSE dydžiai -> vienas produktas su variantais; MWG/GMWB
        lieka atskiri (sub_category skiriasi); SMWG '4 in'/'4 inch'
        ir '- repl.' netrukdo grupavimui."""
        supplier = Supplier.objects.create(
            code="korda",
            name="Korda",
            purchase_price_includes_vat=False,
            selling_price_includes_vat=True,
        )
        workbook = Workbook()
        ws = workbook.active
        ws.title = "Current products"
        ws.append(
            [
                "Brand", "Code", "Description", "Selling price", "RRP",
                "Net Priced", "Trade Pack Size", "Trade Pack Price",
                "Barcode", "Stock", "Headgroup", "Subgroup",
                "Commodity code", "Country of origin", "Weight",
            ]
        )

        def row(code, desc, subgroup, headgroup="Hooks", brand="GURU",
                barcode=""):
            ws.append(
                [brand, code, desc, "0.60", "1.99", "no", "per piece", "",
                 barcode or f"5060137{code[-6:]:0>6}", "In stock", headgroup,
                 subgroup, "9507209000", "JP", "0.02"]
            )

        row("GFSE10", "Guru LWG Feeder Special 10 (Barbed/Eyed)",
            "LWG Feeder Special Eyed", barcode="5060519398109")
        row("GFSE12", "Guru LWG Feeder Special 12 (Barbed/Eyed)",
            "LWG Feeder Special Eyed", barcode="5060519398123")
        row("GFSE20", "Guru LWG Feeder Special 20 (Barbed/Eyed)",
            "LWG Feeder Special Eyed", barcode="5060519398185")
        row("GMW10", "Guru MWG Hook size 10 (Barbless/Eyed)", "MWG")
        row("GMWB10", "Guru MWG Hook size 10 (Barbed/Eyed)", "MWGB")
        row("GRR061", "Guru LWGS Pole Rigs 6' Size 14 x 8 (0.15mm) II",
            "LWGS Pole Rigs", headgroup="Pole Rigs")
        row("GRR064", "Guru LWGS Pole Rigs 6' Size 20 x 8 (0.11mm) II",
            "LWGS Pole Rigs", headgroup="Pole Rigs")
        row("GRR150", "Guru SMWG Bait Bands Rig 4 inch  10 (0.22mm)",
            "Ready Rigs with Bait Bands", headgroup="Feeder Rigs")
        row("GRR156", "Guru SMWG Bait Bands Rig 4 in 18 (0.15mm)",
            "Ready Rigs with Bait Bands", headgroup="Feeder Rigs")
        row("GRR155", "Guru SMWG Bait Bands Rig 4 inch 16 (0.17mm) -  repl. for GRR154",
            "Ready Rigs with Bait Bands", headgroup="Feeder Rigs")

        payload = BytesIO()
        workbook.save(payload)
        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="Korda hooks",
            kind=SourceKind.EXCEL_UPLOAD,
            adapter_code="korda",
        )
        feed.file.save("korda_hooks.xlsx", ContentFile(payload.getvalue()), save=True)
        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        run_import(job)
        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)
        self.assertEqual(Offer.objects.filter(supplier=supplier).count(), 10)

        offers = {o.external_id: o for o in Offer.objects.all()}
        # GFSE10/12/20 -> vienas produktas
        self.assertEqual(
            offers["GFSE10"].product_id, offers["GFSE12"].product_id
        )
        self.assertEqual(
            offers["GFSE10"].product_id, offers["GFSE20"].product_id
        )
        self.assertEqual(
            offers["GFSE10"].product.name, "Guru LWG Feeder Special"
        )
        self.assertEqual(
            offers["GFSE10"].product_group, offers["GFSE12"].product_group
        )
        # MWG (barbless) vs GMWB (barbed) – skirtingi sub -> atskiri
        self.assertNotEqual(
            offers["GMW10"].product_id, offers["GMWB10"].product_id
        )
        # LWGS pole rigs – bendras produktas su size+diameter variantais
        self.assertEqual(
            offers["GRR061"].product_id, offers["GRR064"].product_id
        )
        self.assertEqual(
            offers["GRR061"].product.name, "Guru LWGS Pole Rigs 6' II"
        )
        # SMWG Bait Bands '4 in'/'4 inch'/'- repl.' -> vienas produktas
        self.assertEqual(
            offers["GRR150"].product_id, offers["GRR156"].product_id
        )
        self.assertEqual(
            offers["GRR150"].product_id, offers["GRR155"].product_id
        )
        self.assertEqual(
            offers["GRR150"].product.name, "Guru SMWG Bait Bands Rig 4 inch"
        )

    def test_shimano_adapter_import(self):
        """Shimano ArtExp txt: ';' CSV, desc2 -> option ašys, parts variantless."""
        supplier = Supplier.objects.create(
            code="shimano",
            name="Shimano",
            purchase_price_includes_vat=False,
            selling_price_includes_vat=True,
        )
        header = (
            "ShortItemNo    ;Shimanoitem              ;3rd item nr              "
            ";barcode/ean  ;description line 1            ;description line 2    "
            "                  ;T;  Price;SalesPr;Retail ;CNV;S;Itemgroup       "
            "              ;Brand          ;Filename picture                     "
            "                   ;SaQ;A;"
        )
        rows = [
            header,
            # Voblerio variantai: size + color (008 kodas lieka color)
            "0001;Z3M85ZE008 ;Z3M85ZE008 ;0199805703381;Bantam Facer 85+ SF     "
            "  ;85mm 008 St Sexy Shad           ;2;12.07;21.95;21.95;002;Y;.   "
            "                             ;Shimano        ;20260701_Z3M85ZE008.jpg"
            "                       ;001;Y;",
            "0002;Z3M85ZE007 ;Z3M85ZE007 ;0199805703382;Bantam Facer 85+ SF     "
            "  ;85mm 007 St Chiayu              ;2;12.07;21.95;21.95;002;Y;.   "
            "                             ;Shimano        ;20260701_Z3M85ZE007.jpg"
            "                       ;001;Y;",
            # Meškerės variantai: rod_type + length + casting_weight + sections
            "0003;YASBBAXPIC23XH;YASBBAXPIC23XH;0199805703400;Rod Yasei BB Pike"
            " XH                 ;Cast 2.30m 30-90g 2pc          ;2;100.00;199."
            "00;199.00;001;N;.                             ;Shimano        ;   "
            "                                               ;001;Y;",
            "0004;YASBBAXPI25XH ;YASBBAXPI25XH ;0199805703401;Rod Yasei BB Pike"
            " XH                 ;Spin 2.50m 30-90g 2pc          ;2;100.00;199."
            "00;199.00;001;N;.                             ;Shimano        ;   "
            "                                               ;001;Y;",
            # Ritės: reel_size + gear_ratio
            "0005;VQC5000XGC  ;VQC5000XGC  ;0199805703500;Reel Vanquish FC      "
            "  ;C5000 XG                        ;2;500.00;999.00;999.00;001;Y;F"
            "ront drag reels              ;Shimano        ;img.jpg             "
            "                       ;001;Y;",
            "0006;VQC3000MHGC ;VQC3000MHGC ;0199805703501;Reel Vanquish FC      "
            "  ;C3000M HG                       ;2;500.00;999.00;999.00;001;Y;F"
            "ront drag reels              ;Shimano        ;img.jpg             "
            "                       ;001;Y;",
            # Atsarginė dalis – variantless
            "0007;14E8X       ;14E8X       ;0199805703600;Screw                 "
            "  ;                                ;2;3.88;7.06;7.06;001;N;Reel p"
            "arts                       ;Shimano        ;                      "
            "                       ;001;Y;",
            "0008;14E8W       ;14E8W       ;0199805703601;Screw                 "
            "  ;                                ;2;2.13;3.88;3.88;001;N;Reel p"
            "arts                       ;Shimano        ;                      "
            "                       ;001;Y;",
        ]
        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="Shimano demo",
            kind=SourceKind.CSV_UPLOAD,
            adapter_code="shimano",
        )
        feed.file.save(
            "ArtExpPLNF_Baltic.txt",
            ContentFile("\r\n".join(rows).encode("utf-8")),
            save=True,
        )
        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        run_import(job)
        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)
        self.assertEqual(Offer.objects.filter(supplier=supplier).count(), 8)

        lure = Offer.objects.get(external_id="Z3M85ZE008")
        lure2 = Offer.objects.get(external_id="Z3M85ZE007")
        self.assertEqual(
            lure.attributes["axes"], {"size": "85mm", "color": "008 St Sexy Shad"}
        )
        self.assertEqual(lure.product_id, lure2.product_id)
        self.assertEqual(lure.ean, "0199805703381")
        self.assertEqual(lure.purchase_price, Decimal("12.07"))
        self.assertEqual(lure.selling_price, Decimal("21.95"))
        self.assertEqual(lure.stock, 99)  # 'Y' -> in_stock_qty
        self.assertEqual(
            lure.images, ["http://www.shimanoshop-eu.com/Shop/Artikel_KenmerkOptie/20260701_Z3M85ZE008.jpg"]
        )

        rod = Offer.objects.get(external_id="YASBBAXPIC23XH")
        rod2 = Offer.objects.get(external_id="YASBBAXPI25XH")
        self.assertEqual(rod.product_id, rod2.product_id)
        self.assertEqual(rod.attributes["axes"]["rod_type"], "Cast")
        self.assertEqual(rod2.attributes["axes"]["rod_type"], "Spin")
        self.assertEqual(rod.stock, 0)  # 'N'
        self.assertFalse(rod.is_available)
        self.assertEqual(rod.category_raw, "Uncategorized > Spinning rods")
        self.assertEqual(lure.category_raw, "Uncategorized > Hard lures")

        reel = Offer.objects.get(external_id="VQC5000XGC")
        self.assertEqual(
            reel.attributes["axes"], {"reel_size": "C5000", "gear_ratio": "XG"}
        )

        screw = Offer.objects.get(external_id="14E8X")
        screw2 = Offer.objects.get(external_id="14E8W")
        # Parts – variantless produktai
        self.assertEqual(screw.product_group, "")
        self.assertNotEqual(screw.product_id, screw2.product_id)

    def test_import_feed_command_imports_all_active_feeds_and_preserves_base_data(self):
        supplier = Supplier.objects.create(code="fox", name="FOX")
        category = Category.objects.create(name="Accessories")
        CategoryMapping.objects.create(
            supplier=supplier,
            source_category_raw="Accessories",
            source_sub_category_raw="Float",
            source_path="Accessories > Float",
            category=category,
        )

        base_payload = json.dumps(
            [
                {
                    "id": "AAA-1",
                    "title": "Base Product Name",
                    "price": "10.00",
                    "category": "Accessories > Float",
                    "brand": "Fox",
                    "stock": 3,
                }
            ]
        ).encode()
        base_feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="01-base",
            kind=SourceKind.JSON_URL,
            adapter_code="generic_json",
            config={
                "fields": {
                    "external_id": "id",
                    "name": "title",
                    "purchase_price": "price",
                    "category_path": "category",
                    "brand_name": "brand",
                    "stock": "stock",
                }
            },
        )
        base_feed.file.save("fox-base.json", ContentFile(base_payload), save=True)

        stock_feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="02-stock",
            kind=SourceKind.CSV_UPLOAD,
            role=FeedRole.STOCK,
            adapter_code="fox_stock",
        )
        stock_feed.file.save(
            "fox-stock.csv",
            ContentFile("Art-No.;Status;Date;EAN\nAAA-1;Y;;1111111111111\n".encode("utf-8")),
            save=True,
        )

        discontinued_feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="03-discontinued",
            kind=SourceKind.CSV_UPLOAD,
            role=FeedRole.DISCONTINUED,
            adapter_code="fox_discontinued",
        )
        discontinued_feed.file.save(
            "fox-discontinued.csv",
            ContentFile("Art-No.\nAAA-1\n".encode("utf-8")),
            save=True,
        )

        call_command("import_feed", "--supplier", "fox")

        offer = Offer.objects.get(supplier=supplier, external_id="AAA-1")
        self.assertEqual(offer.name, "Base Product Name")
        self.assertEqual(offer.brand_name_raw, "Fox")
        self.assertEqual(offer.category, category)
        self.assertTrue(offer.is_discontinued)
        self.assertFalse(offer.is_available)
        self.assertEqual(offer.stock, 0)
        self.assertFalse(offer.is_published)
        self.assertEqual(
            ImportJob.objects.filter(supplier=supplier, status=ImportJob.Status.SUCCESS).count(),
            3,
        )

    def test_partial_update_feed_does_not_create_placeholder_offer_when_base_missing(self):
        supplier = Supplier.objects.create(code="fox", name="FOX")
        stock_feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="02-stock",
            kind=SourceKind.CSV_UPLOAD,
            role=FeedRole.STOCK,
            adapter_code="fox_stock",
        )
        stock_feed.file.save(
            "fox-stock.csv",
            ContentFile("Art-No.;Status;Date;EAN\nUNKNOWN-1;N;;\n".encode("utf-8")),
            save=True,
        )

        call_command("import_feed", "--supplier", "fox")

        self.assertFalse(Offer.objects.filter(supplier=supplier, external_id="UNKNOWN-1").exists())
        job = ImportJob.objects.filter(supplier=supplier).latest("id")
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)
        self.assertEqual(job.stats.get("skipped_partial_missing"), 1)

    def test_stock_partial_update_matches_offer_by_ean_when_external_id_differs(self):
        supplier = Supplier.objects.create(code="fox", name="FOX")
        category = Category.objects.create(name="Accessories")
        CategoryMapping.objects.create(
            supplier=supplier,
            source_category_raw="Accessories",
            source_sub_category_raw="",
            source_path="Accessories",
            category=category,
        )

        base_payload = json.dumps(
            [
                {
                    "id": "AAA-1",
                    "title": "Base Product Name",
                    "price": "99.99",
                    "category": "Accessories",
                    "brand": "Fox",
                    "ean": "1111111111111",
                    "stock": 0,
                }
            ]
        ).encode()
        base_feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="01-base",
            kind=SourceKind.JSON_URL,
            adapter_code="generic_json",
            config={
                "fields": {
                    "external_id": "id",
                    "name": "title",
                    "purchase_price": "price",
                    "category_path": "category",
                    "brand_name": "brand",
                    "ean": "ean",
                    "stock": "stock",
                }
            },
        )
        base_feed.file.save("fox-base.json", ContentFile(base_payload), save=True)

        stock_feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="02-stock",
            kind=SourceKind.CSV_UPLOAD,
            role=FeedRole.STOCK,
            adapter_code="fox_stock",
        )
        stock_feed.file.save(
            "fox-stock.csv",
            ContentFile("Art-No.;Status;Date;EAN\nALT-CODE;Y;;1111111111111\n".encode("utf-8")),
            save=True,
        )

        call_command("import_feed", "--supplier", "fox")

        offer = Offer.objects.get(supplier=supplier, external_id="AAA-1")
        self.assertTrue(offer.is_available)
        self.assertEqual(offer.stock, 10)
        self.assertEqual(offer.ean, "1111111111111")
        self.assertFalse(Offer.objects.filter(supplier=supplier, external_id="ALT-CODE").exists())

    def test_moss_xml_import_links_default_and_variant_to_same_product(self):
        supplier = Supplier.objects.create(code="moss", name="MOSS")
        category = Category.objects.create(name="Fishing lines")
        CategoryMapping.objects.create(
            supplier=supplier,
            source_category_raw="Fishing lines",
            source_sub_category_raw="Braided lines - main lines > Spinning",
            source_path="Fishing lines > Braided lines - main lines > Spinning",
            category=category,
        )

        payload = """
<SHOP>
  <SHOPITEM>
    <OC>101000000</OC>
    <EAN>8586018469326</EAN>
    <VARIANT></VARIANT>
    <PRODUCT>Delphin NEXO 12 green</PRODUCT>
    <ZNACKA>DELPHIN</ZNACKA>
    <ROZMER>0,10mm 6,8kg 130m</ROZMER>
    <BALENIE>10</BALENIE>
    <HMOTNOST>5.1</HMOTNOST>
    <WEIGHT>50.1</WEIGHT>
    <WIDTH>2.5</WIDTH>
    <LENGTH>8.5</LENGTH>
    <HEIGHT>11.5</HEIGHT>
    <DESCRIPTION>Main variant description</DESCRIPTION>
    <IMG>https://delph.b-cdn.net/obr/101000000.jpg</IMG>
    <PRICE_VAT>32,95</PRICE_VAT>
    <CATEGORYTEXT>Fishing lines ||| Braided lines - main lines ||| Spinning</CATEGORYTEXT>
    <AVAILABLE>10</AVAILABLE>
  </SHOPITEM>
  <SHOPITEM>
    <OC>101000001</OC>
    <EAN>8586018469333</EAN>
    <VARIANT>101000000</VARIANT>
    <PRODUCT>Delphin NEXO 12 green</PRODUCT>
    <ZNACKA>DELPHIN</ZNACKA>
    <ROZMER>0,12mm 8,7kg 130m</ROZMER>
    <BALENIE>20</BALENIE>
    <HMOTNOST>5.5</HMOTNOST>
    <WEIGHT>52.2</WEIGHT>
    <WIDTH>2.5</WIDTH>
    <LENGTH>8.5</LENGTH>
    <HEIGHT>11.5</HEIGHT>
    <DESCRIPTION>Second variant description</DESCRIPTION>
    <IMG>https://delph.b-cdn.net/obr/101000000.jpg</IMG>
    <IMG_2>https://delph.b-cdn.net/obr/101000001_2.jpg</IMG_2>
    <PRICE_VAT>32,95</PRICE_VAT>
    <CATEGORYTEXT>Fishing lines ||| Braided lines - main lines ||| Spinning</CATEGORYTEXT>
    <AVAILABLE>0</AVAILABLE>
  </SHOPITEM>
</SHOP>
        """.strip().encode("utf-8")

        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="MOSS feed",
            kind=SourceKind.XML_URL,
            adapter_code="moss",
        )
        feed.file.save("moss-feed.xml", ContentFile(payload), save=True)

        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        run_import(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ImportJob.Status.SUCCESS)
        self.assertEqual(job.stats.get("upserted"), 2)

        default_offer = Offer.objects.get(supplier=supplier, external_id="101000000")
        variant_offer = Offer.objects.get(supplier=supplier, external_id="101000001")

        self.assertEqual(default_offer.product_id, variant_offer.product_id)
        # Savikaina hipotetinė: PRICE_VAT -30%; pardavimo = PRICE_VAT (RRP, su PVM)
        self.assertEqual(default_offer.purchase_price, Decimal("23.0600"))
        self.assertEqual(default_offer.rrp_price, Decimal("32.95"))
        self.assertEqual(default_offer.selling_price, Decimal("32.95"))
        self.assertTrue(default_offer.is_available)
        self.assertEqual(default_offer.stock, 10)
        self.assertFalse(variant_offer.is_available)
        self.assertEqual(variant_offer.stock, 0)
        self.assertEqual(default_offer.category_raw, "Fishing lines")
        self.assertEqual(default_offer.sub_category_raw, "Braided lines - main lines > Spinning")
        self.assertEqual(default_offer.size_raw, "0,10mm 6,8kg 130m")
        self.assertEqual(default_offer.package_raw, "10")
        self.assertEqual(default_offer.unit_weight_raw, "5.1")
        self.assertEqual(default_offer.shipping_height_cm, Decimal("11.5"))
        self.assertEqual(default_offer.shipping_width_cm, Decimal("2.5"))
        self.assertEqual(default_offer.shipping_depth_cm, Decimal("8.5"))
        self.assertEqual(default_offer.shipping_weight_kg, Decimal("0.0501"))
        self.assertEqual(
            variant_offer.sub_category_raw,
            "Braided lines - main lines > Spinning",
        )
        self.assertEqual(variant_offer.size_raw, "0,12mm 8,7kg 130m")
        self.assertEqual(variant_offer.package_raw, "20")
        self.assertEqual(variant_offer.unit_weight_raw, "5.5")
        self.assertEqual(default_offer.name, "Delphin NEXO 12 green")
        self.assertEqual(default_offer.base_name, "Delphin NEXO 12 green")
        self.assertEqual(default_offer.extra["product_group"], "101000000")
        self.assertEqual(variant_offer.extra["product_group"], "101000000")
        self.assertEqual(default_offer.main_image_url, "https://delph.b-cdn.net/obr/101000000.jpg")
        self.assertEqual(
            variant_offer.images,
            [
                "https://delph.b-cdn.net/obr/101000000.jpg",
                "https://delph.b-cdn.net/obr/101000001_2.jpg",
            ],
        )


class LanguageFeedTests(TestCase):
    def setUp(self):
        self.lang_en = Language.objects.create(code="en", name="English", is_base=True)
        self.lang_pl = Language.objects.create(code="pl", name="Polish")
        self.supplier = Supplier.objects.create(code="fox", name="FOX")

    def _json_feed(self, name, language, rows):
        feed = SupplierFeed.objects.create(
            supplier=self.supplier,
            name=name,
            kind=SourceKind.JSON_URL,
            role=FeedRole.CATALOG,
            language=language,
            feed_group="pricelist",
            adapter_code="generic_json",
            config={
                "fields": {
                    "external_id": "id",
                    "name": "title",
                    "purchase_price": "price",
                    "description": "desc",
                    "stock": "stock",
                }
            },
        )
        feed.file.save(
            f"{name}.json",
            ContentFile(json.dumps(rows).encode()),
            save=True,
        )
        return feed

    def test_translation_feed_writes_offertext_and_producttext(self):
        self._json_feed(
            "en",
            self.lang_en,
            [{"id": "A-1", "title": "Base EN", "price": "10.00", "desc": "EN desc", "stock": 2}],
        )
        pl_feed = self._json_feed(
            "pl",
            self.lang_pl,
            [{"id": "A-1", "title": "Baza PL", "price": "10.00", "desc": "Opis PL", "stock": 2}],
        )

        call_command("import_feed", "--supplier", "fox", "--feed", str(pl_feed.pk))

        offer = Offer.objects.get(supplier=self.supplier, external_id="A-1")
        # Kalbinis feed'as neperrašo bazinių laukų
        self.assertEqual(offer.name, "Base EN")
        self.assertEqual(offer.description, "EN desc")

        text = OfferText.objects.get(offer=offer, language=self.lang_pl)
        self.assertEqual(text.name, "Baza PL")
        self.assertEqual(text.description, "Opis PL")

        ptext = ProductText.objects.get(product=offer.product, language=self.lang_pl)
        self.assertEqual(ptext.name, "Baza PL")
        self.assertTrue(ptext.slug)

    def test_translation_feed_alone_creates_minimal_offer(self):
        pl_feed = self._json_feed(
            "pl",
            self.lang_pl,
            [{"id": "A-2", "title": "Tylko PL", "desc": "Opis"}],
        )
        call_command("import_feed", "--supplier", "fox", "--feed", str(pl_feed.pk))
        offer = Offer.objects.get(supplier=self.supplier, external_id="A-2")
        self.assertFalse(offer.is_published)
        self.assertTrue(OfferText.objects.filter(offer=offer, language=self.lang_pl).exists())

    def test_group_expands_to_all_languages(self):
        en_feed = self._json_feed("en", self.lang_en, [{"id": "A-3", "title": "EN", "price": "1"}])
        self._json_feed("pl", self.lang_pl, [{"id": "A-3", "title": "PL"}])
        call_command("import_feed", "--supplier", "fox", "--feed", str(en_feed.pk))
        # Abu feed'ai importuoti (2 job'ai), bazinė kalba pirmiausia
        self.assertEqual(ImportJob.objects.filter(supplier=self.supplier).count(), 2)
        offer = Offer.objects.get(supplier=self.supplier, external_id="A-3")
        self.assertEqual(offer.name, "EN")
        self.assertTrue(OfferText.objects.filter(offer=offer, language=self.lang_pl).exists())


class ChangeDetectionTests(TestCase):
    def test_reimport_same_file_marks_unchanged(self):
        supplier = Supplier.objects.create(code="demo", name="Demo")
        payload = json.dumps([{"id": "S-1", "title": "X", "price": "5.00"}]).encode()
        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="demo",
            kind=SourceKind.JSON_URL,
            adapter_code="generic_json",
            config={
                "fields": {
                    "external_id": "id",
                    "name": "title",
                    "purchase_price": "price",
                }
            },
        )
        feed.file.save("demo.json", ContentFile(payload), save=True)

        run_import(ImportJob.objects.create(supplier=supplier, feed=feed))
        job2 = run_import(ImportJob.objects.create(supplier=supplier, feed=feed))
        self.assertEqual(job2.stats.get("unchanged"), 1)

        # Pasikeitus kainai – hash kitas, pilnas upsert
        feed.file.save("demo.json", ContentFile(
            json.dumps([{"id": "S-1", "title": "X", "price": "6.00"}]).encode()
        ), save=True)
        job3 = run_import(ImportJob.objects.create(supplier=supplier, feed=feed))
        self.assertEqual(job3.stats.get("unchanged", 0), 0)
        offer = Offer.objects.get(supplier=supplier, external_id="S-1")
        self.assertEqual(offer.purchase_price, Decimal("6.00"))


class HeldCodesTests(TestCase):
    def test_unpublish_codes_from_any_supplier_feed(self):
        from apps.ingestion.pipeline import _is_held

        supplier = Supplier.objects.create(code="hold", name="Hold")
        feed = SupplierFeed.objects.create(supplier=supplier, name="cat", kind=SourceKind.JSON_URL)
        SupplierFeed.objects.create(
            supplier=supplier, name="stock", kind=SourceKind.JSON_URL,
            config={"unpublish_codes": ["9910-00022-030"]},
        )
        job = ImportJob.objects.create(supplier=supplier, feed=feed)
        self.assertTrue(_is_held(job, "9910-00022-030 "))
        self.assertFalse(_is_held(job, "9910-00021-030"))


class FeedDueTests(TestCase):
    def test_is_due_and_import_due_feeds(self):
        supplier = Supplier.objects.create(code="demo", name="Demo")
        feed = SupplierFeed.objects.create(
            supplier=supplier,
            name="hourly",
            kind=SourceKind.JSON_URL,
            adapter_code="generic_json",
            sync_interval_minutes=60,
            config={"fields": {"external_id": "id", "name": "title"}},
        )
        feed.file.save(
            "due.json", ContentFile(json.dumps([{"id": "D-1", "title": "X"}]).encode()),
            save=True,
        )
        SupplierFeed.objects.create(
            supplier=supplier,
            name="manual",
            kind=SourceKind.JSON_URL,
            adapter_code="generic_json",
        )
        self.assertTrue(feed.is_due())
        call_command("import_due_feeds")
        feed.refresh_from_db()
        self.assertFalse(feed.is_due())
        self.assertTrue(Offer.objects.filter(supplier=supplier, external_id="D-1").exists())


class EanMatchingTests(TestCase):
    def test_ean_matches_existing_product_across_suppliers(self):
        fox = Supplier.objects.create(code="fox", name="FOX")
        moss = Supplier.objects.create(code="moss", name="MOSS")
        product = Product.objects.create(sku="fox-1", name="X", ean="4000000000001")

        payload = json.dumps(
            [{"id": "M-1", "title": "Same product", "price": "9.99", "ean": "4000000000001"}]
        ).encode()
        feed = SupplierFeed.objects.create(
            supplier=moss,
            name="moss",
            kind=SourceKind.JSON_URL,
            adapter_code="generic_json",
            config={
                "fields": {
                    "external_id": "id",
                    "name": "title",
                    "purchase_price": "price",
                    "ean": "ean",
                }
            },
        )
        feed.file.save("moss.json", ContentFile(payload), save=True)
        run_import(ImportJob.objects.create(supplier=moss, feed=feed))

        offer = Offer.objects.get(supplier=moss, external_id="M-1")
        self.assertEqual(offer.product_id, product.id)


class MergeVariantProductsTests(TestCase):
    """merge_variant_products: produktai su tuo pačiu normalizuotu
    baziniu vardu (supplier+base+category, 'lines' profilis) ->
    vienas produktas su variantų offer'iais."""

    def setUp(self):
        self.supplier = Supplier.objects.create(code="korda", name="Korda")
        self.category = Category.objects.create(name="Braided lines")

    def _product(self, eid, name, offer_name=None):
        product = Product.objects.create(
            sku=eid, name=name, is_active=True, category=self.category,
            product_group=eid,
        )
        Offer.objects.create(
            supplier=self.supplier, external_id=eid, sku=eid,
            name=offer_name or name, product=product, is_published=True,
            selling_price=Decimal("10.00"), product_group=eid,
        )
        return product

    def test_apply_merges_into_lowest_id(self):
        self._product("GP901", "Guru Pulse 9 Braid (0.08mm)")
        self._product("GP902", "Guru Pulse 9 Braid (0.10mm)")
        self._product("GP903", "Guru Pulse 9 Braid (0.12mm)")
        self._product("APEXB50", "Korda Apex Braided Mainline 50lb 1200 m")
        call_command("merge_variant_products", apply=True)
        self.assertEqual(Product.objects.count(), 2)
        canonical = Product.objects.get(sku="GP901")
        self.assertEqual(canonical.offers.count(), 3)
        self.assertEqual(canonical.product_group, "GP901")
        # Kitas base vardas – lieka atskiras.
        apex = Product.objects.get(sku="APEXB50")
        self.assertEqual(apex.offers.count(), 1)

    def test_dry_run_changes_nothing(self):
        self._product("GP901", "Guru Pulse 9 Braid (0.08mm)")
        self._product("GP902", "Guru Pulse 9 Braid (0.10mm)")
        call_command("merge_variant_products")
        self.assertEqual(Product.objects.count(), 2)
        self.assertEqual(
            Offer.objects.filter(product__sku="GP901").count(), 1
        )

    def test_different_category_not_merged(self):
        other_cat = Category.objects.create(name="Hooks")
        self._product("GP901", "Guru Pulse 9 Braid (0.08mm)")
        product = Product.objects.create(
            sku="GP902", name="Guru Pulse 9 Braid (0.10mm)",
            is_active=True, category=other_cat,
        )
        Offer.objects.create(
            supplier=self.supplier, external_id="GP902", sku="GP902",
            name="Guru Pulse 9 Braid (0.10mm) 150m", product=product,
            is_published=True, selling_price=Decimal("10.00"),
        )
        call_command("merge_variant_products", apply=True)
        self.assertEqual(Product.objects.count(), 2)

    def test_non_lines_profile_not_merged(self):
        category = Category.objects.create(name="Hooks")
        for eid, name in (
            ("K-1", "Guru Hook (size 8)"),
            ("K-2", "Guru Hook (size 10)"),
        ):
            product = Product.objects.create(
                sku=eid, name=name, is_active=True, category=category,
            )
            Offer.objects.create(
                supplier=self.supplier, external_id=eid, sku=eid,
                name=name, product=product, is_published=True,
                selling_price=Decimal("10.00"),
            )
        call_command("merge_variant_products", apply=True)
        self.assertEqual(Product.objects.count(), 2)


class TranslateLangPrepareTests(TestCase):
    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        Language.objects.create(code="lt", name="Lithuanian")
        Language.objects.create(code="pl", name="Polish")
        supplier = Supplier.objects.create(code="fox", name="FOX")
        Offer.objects.create(
            supplier=supplier, external_id="SW1", sku="SW1",
            name="Fox Black Label Mini Swinger orange", is_published=True,
            selling_price=Decimal("10.00"), product_group="SW1",
            category_raw="Swingers", sub_category_raw="Mini",
        )

    def _prepare(self, lang, tmp_path):
        call_command(
            "translate_lang", "--language", lang, "--prepare", "--out", tmp_path,
            stdout=StringIO(),
        )
        with open(tmp_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def test_lt_uses_lt_prompt_and_supplier_categories(self):
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("lt", tmp.name)
        self.assertEqual(len(lines), 1)
        system, user = lines[0]["body"]["messages"]
        self.assertIn("supplier_category", system["content"])
        self.assertIn("atsarginis būgnelis", system["content"])
        fields = json.loads(user["content"])
        self.assertEqual(fields["supplier_category"], "Swingers")
        self.assertEqual(fields["supplier_subcategory"], "Mini")
        self.assertNotIn("category", fields)

    def test_accessory_flag_passed_only_for_accessories(self):
        offer = Offer.objects.get(external_id="SW1")
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("lt", tmp.name)
        self.assertNotIn("is_accessory", json.loads(lines[0]["body"]["messages"][1]["content"]))
        offer.extra = {"is_accessory": True}
        offer.save(update_fields=["extra"])
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("lt", tmp.name)
        system, user = lines[0]["body"]["messages"]
        self.assertTrue(json.loads(user["content"])["is_accessory"])
        self.assertIn("Fiderio viršūnėlė Delphin Yakuza Feeder", system["content"])

    def test_product_ids_limit_products_only_rows(self):
        from apps.ingestion.management.commands.translate_lang import Command

        product, _ = self._variant_product()
        lang = Language.objects.get(code="lt")
        for ids, expected in (([], []), ([product.id], [f"pt:{product.id}"])):
            with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
                Command(stdout=StringIO())._prepare(lang, {
                    "seo_only": False, "model": None, "force": False, "limit": None,
                    "out": tmp.name, "supplier": "fox", "products_only": True,
                    "product_ids": ids,
                })
                with open(tmp.name, encoding="utf-8") as handle:
                    rows = [json.loads(line)["custom_id"] for line in handle]
            self.assertEqual(rows, expected)

    def _variant_product(self):
        product = Product.objects.create(sku="x8", name="Climax X8 multicolor")
        supplier = Supplier.objects.get(code="fox")
        offers = []
        for eid, length, dia in (("X8-1", "350m", "0.16mm"), ("X8-2", "3500m", "0.30mm")):
            offers.append(Offer.objects.create(
                supplier=supplier, external_id=eid, sku=eid, product=product,
                name=f"X8 multicolor {length}", base_name="Climax X8 multicolor",
                is_published=True, selling_price=Decimal("10.00"), product_group="x8",
                attributes={"axes": {"line_length": length, "line_diameter": dia}},
            ))
        return product, offers

    def test_multi_variant_product_gets_generic_text_row(self):
        product, _ = self._variant_product()
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            call_command(
                "translate_lang", "--language", "lt", "--prepare", "--products-only",
                "--out", tmp.name, stdout=StringIO(),
            )
            with open(tmp.name, encoding="utf-8") as handle:
                lines = [json.loads(line) for line in handle]
        self.assertEqual([line["custom_id"] for line in lines], [f"pt:{product.id}"])
        lang = Language.objects.get(code="lt")
        ProductText.objects.create(product=product, language=lang, name="Pintas valas X8")
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            call_command(
                "translate_lang", "--language", "lt", "--prepare", "--products-only",
                "--out", tmp.name, stdout=StringIO(),
            )
            with open(tmp.name, encoding="utf-8") as handle:
                self.assertEqual(handle.read().strip(), "")
        system, user = lines[0]["body"]["messages"]
        self.assertIn("VISOS PREKĖS TEKSTAS", system["content"])
        fields = json.loads(user["content"])
        self.assertEqual(fields["name"], "Climax X8 multicolor")
        self.assertEqual(
            fields["variants"],
            [
                {"line_length": "350m", "line_diameter": "0.16mm"},
                {"line_length": "3500m", "line_diameter": "0.30mm"},
            ],
        )

    def test_variant_translation_does_not_overwrite_product_text(self):
        from apps.ingestion.management.commands.translate_lang import Command

        product, offers = self._variant_product()
        lang = Language.objects.get(code="lt")
        command = Command()
        command._write_product_text(product.id, lang, {"name": "Pintas valas Climax X8 multicolor"})
        command._propagate_to_product(offers[0], lang, {"name": "Pintas valas X8, 350 m"})
        text = ProductText.objects.get(product=product, language=lang)
        self.assertEqual(text.name, "Pintas valas Climax X8 multicolor")
        self.assertIsNone(text.source_offer_id)

    def test_empty_description_passes_attributes_and_shop_category(self):
        offer = Offer.objects.get(external_id="SW1")
        offer.attributes = {
            "axes": {"line_length": "350m", "color": "", "model": "Mini Swinger"},
            "weight_kg": 1,
        }
        offer.category = Category.objects.create(name="Pinti valai")
        offer.save(update_fields=["attributes", "category"])
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("lt", tmp.name)
        fields = json.loads(lines[0]["body"]["messages"][1]["content"])
        self.assertEqual(fields["shop_category"], "Pinti valai")
        self.assertEqual(fields["attributes"], {"line_length": "350m"})
        offer.description = "Strong braid"
        offer.save(update_fields=["description"])
        OfferText.objects.all().delete()
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("lt", tmp.name)
        self.assertNotIn("attributes", json.loads(lines[0]["body"]["messages"][1]["content"]))

    def test_manufacturer_text_used_when_description_empty(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="sportex", url="https://x/en/rf/", language="en", series="Rapid Feeder",
            description="Compact feeder series.", codes=["SW1"],
            specs={"sections": [{"heading": "Light", "text": "Light model.",
                                 "rows": {"SW1": {"Length cm": "330", "Rings": "14"}}}]},
        )
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("lt", tmp.name)
        self.assertNotIn("manufacturer_text", json.loads(lines[0]["body"]["messages"][1]["content"]))
        Offer.objects.filter(external_id="SW1").update(brand_name_raw="Sportex")
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("lt", tmp.name)
        fields = json.loads(lines[0]["body"]["messages"][1]["content"])
        self.assertTrue(fields["manufacturer_text"])
        self.assertIn("Compact feeder series.", fields["description"])
        self.assertIn("Light model.", fields["description"])
        self.assertEqual(fields["attributes"], {"Length cm": "330", "Rings": "14"})

    def test_other_languages_keep_generic_prompt(self):
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lines = self._prepare("pl", tmp.name)
        system = lines[0]["body"]["messages"][0]["content"]
        self.assertIn("Polish", system)
        self.assertNotIn("atsarginis būgnelis", system)

    def test_lithuanian_base_name_and_category_not_sent_to_other_languages(self):
        offer = Offer.objects.get(external_id="SW1")
        offer.base_name = "Sukrė Fox Black Label Mini Swinger"
        offer.category = Category.objects.create(name="Sukriukės")
        offer.save(update_fields=["base_name", "category"])
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            pl = json.loads(self._prepare("pl", tmp.name)[0]["body"]["messages"][1]["content"])
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as tmp:
            lt = json.loads(self._prepare("lt", tmp.name)[0]["body"]["messages"][1]["content"])
        self.assertEqual(pl["base_name"], "")
        self.assertNotIn("shop_category", pl)
        self.assertEqual(lt["base_name"], "Sukrė Fox Black Label Mini Swinger")
        self.assertEqual(lt["shop_category"], "Sukriukės")


class DescriptionClearedTests(TestCase):
    def _feed_xml(self, accessory: str, variant: str) -> bytes:
        return f"""<SHOP>
<SHOPITEM><PRODUCT_ID>922</PRODUCT_ID><PRODUCT>Feeder set YAKUZA 300</PRODUCT>
<IS_ACCESSORY>false</IS_ACCESSORY><DESCRIPTION>Complete feeder set</DESCRIPTION>
<PRICE_VAT>52,94</PRICE_VAT><AVAILABLE>5</AVAILABLE></SHOPITEM>
<SHOPITEM><PRODUCT_ID>981</PRODUCT_ID><VARIANT>{variant}</VARIANT>
<PRODUCT>Tip Yakuza Feeder</PRODUCT><IS_ACCESSORY>{accessory}</IS_ACCESSORY>
<DESCRIPTION>Complete feeder set</DESCRIPTION>
<PRICE_VAT>4,79</PRICE_VAT><AVAILABLE>3</AVAILABLE></SHOPITEM>
</SHOP>""".encode()

    def _import(self, payload: bytes) -> None:
        self.feed.file.save("moss.xml", ContentFile(payload), save=True)
        run_import(ImportJob.objects.create(supplier=self.supplier, feed=self.feed))

    def setUp(self):
        self.supplier = Supplier.objects.create(code="moss", name="Moss")
        self.feed = SupplierFeed.objects.create(
            supplier=self.supplier, name="moss", kind=SourceKind.XML_URL, adapter_code="moss"
        )

    def test_reimport_clears_inherited_description_of_own_product(self):
        self._import(self._feed_xml("false", ""))
        tip = Offer.objects.get(supplier=self.supplier, external_id="981")
        self.assertEqual(tip.product.description, "Complete feeder set")

        self._import(self._feed_xml("true", "922"))
        tip.refresh_from_db()
        main = Offer.objects.get(supplier=self.supplier, external_id="922")
        self.assertNotEqual(tip.product_id, main.product_id)
        self.assertEqual(tip.description, "")
        self.assertEqual(tip.product.description, "")
        self.assertEqual(main.product.description, "Complete feeder set")

    def test_shared_product_keeps_main_description(self):
        self._import(self._feed_xml("false", "922"))
        self._import(self._feed_xml("true", "922"))
        main = Offer.objects.get(supplier=self.supplier, external_id="922")
        self.assertEqual(main.product.description, "Complete feeder set")

    def test_other_source_description_not_cleared(self):
        self._import(self._feed_xml("false", ""))
        tip = Offer.objects.get(supplier=self.supplier, external_id="981")
        Product.objects.filter(pk=tip.product_id).update(description="Other supplier text")
        self._import(self._feed_xml("true", "922"))
        tip.refresh_from_db()
        self.assertEqual(tip.product.description, "Other supplier text")


class StripIntensifiersTests(SimpleTestCase):
    def test_strip(self):
        from apps.ingestion.management.commands.translate_lang import (
            _strip_intensifiers,
        )

        self.assertEqual(
            _strip_intensifiers("<p>Itin glotnus valas, ypač tankiai supintas.</p>"),
            "<p>Glotnus valas, tankiai supintas.</p>",
        )
        self.assertEqual(_strip_intensifiers("Lytinis ženklas"), "Lytinis ženklas")
        self.assertEqual(_strip_intensifiers("ne itin storas"), "ne itin storas")
        self.assertEqual(_strip_intensifiers("Nėra ypač sunkus"), "Nėra ypač sunkus")


class StaleMainImageTests(TestCase):
    def _import(self, link: str, extra=()) -> Offer:
        from apps.suppliers.test_albatros import HEADER, _xlsx

        rows = [HEADER, ["Reel"], *extra, ["", 5, "TiCA Q", 10, None, 3, None, link]]
        self.feed.file.save("al.xlsx", ContentFile(_xlsx(rows)), save=True)
        run_import(ImportJob.objects.create(supplier=self.supplier, feed=self.feed))
        return Offer.objects.select_related("product").get(supplier=self.supplier, external_id="5")

    def setUp(self):
        self.supplier = Supplier.objects.create(code="albatros", name="Albatros")
        self.feed = SupplierFeed.objects.create(
            supplier=self.supplier, name="stock", kind=SourceKind.EXCEL_UPLOAD,
            adapter_code="albatros", config={"manufacturer_groups": False, "photo_groups": False},
        )

    def test_rejected_photo_clears_product_main_image(self):
        self.assertEqual(self._import("http://x/5.jpg").product.main_image_url, "http://x/5.jpg")
        offer = self._import("http://www.albatros.lt/public/pdf/5.pdf")
        self.assertEqual((offer.images, offer.product.main_image_url, offer.product.images), ([], "", []))

    def test_group_keeps_other_variant_main_image(self):
        self.feed.config = {**self.feed.config, "fixed_groups": {
            "4": {"group": "ps:1", "base_name": "TiCA"}, "5": {"group": "ps:1", "base_name": "TiCA"}}}
        self.feed.save()
        sibling = [["", 4, "TiCA P", 10, None, 3, None, "http://x/4.jpg"]]
        self._import("http://x/5.jpg", sibling)
        offer = self._import("http://www.albatros.lt/public/pdf/5.pdf", sibling)
        self.assertEqual(Offer.objects.get(supplier=self.supplier, external_id="4").product_id, offer.product_id)
        self.assertEqual(offer.product.main_image_url, "http://x/4.jpg")

    def test_stale_sibling_image_not_reused(self):
        self.feed.config = {**self.feed.config, "fixed_groups": {
            "4": {"group": "ps:1", "base_name": "TiCA"}, "5": {"group": "ps:1", "base_name": "TiCA"}}}
        self.feed.save()
        self._import("http://x/5.jpg", [["", 4, "TiCA P", 10, None, 3, None, "http://x/4.jpg"]])
        Offer.objects.filter(supplier=self.supplier, external_id="4").update(main_image_url="http://x/4.pdf")
        offer = self._import("http://www.albatros.lt/public/pdf/5.pdf")
        self.assertEqual(offer.product.main_image_url, "")



class RetailTextTests(TestCase):
    def setUp(self):
        from apps.suppliers.models import ManufacturerContent

        Language.objects.create(code="en", name="English", is_base=True)
        self.lang = Language.objects.create(code="lt", name="Lithuanian")
        self.supplier = Supplier.objects.create(code="albatros", name="Albatros")
        self.product = Product.objects.create(sku="AL.J1", name="Jobe liemenė")
        self.offer = Offer.objects.create(
            supplier=self.supplier, external_id="J1", sku="J1", product=self.product,
            name="Jobe vest, L", is_published=True, selling_price=Decimal("10.00"),
        )
        ManufacturerContent.objects.create(
            source="nemus", url="https://nemus.lt/j1", language="lt", series="Jobe liemenė, L",
            description="Plūdrumo liemenė <50 N>.\nTechninės detalės: - ISO sertifikuota - YKK užtrauktukas",
            codes=["J1"],
        )

    def test_retail_html(self):
        from apps.ingestion.management.commands.translate_lang import retail_html

        self.assertEqual(
            retail_html("Pirma.\nDetalės: - a - b\n- c\nDydis 9,5 - 43 cm"),
            "<p>Pirma.</p><p>Detalės:</p><ul><li>a</li><li>b</li></ul>"
            "<ul><li>c</li></ul><p>Dydis 9,5 - 43 cm</p>",
        )

    def test_wrong_language(self):
        from apps.ingestion.management.commands.translate_lang import wrong_language

        self.assertTrue(wrong_language({"name": "Savage Gear SG6 spininginė meškerė"}, "pl"))
        self.assertFalse(wrong_language({"name": "Wędka spinningowa Savage Gear SG6"}, "pl"))
        self.assertFalse(wrong_language({"name": "Savage Gear SG6", "description": "Ritė"}, "lt"))
        self.assertFalse(wrong_language({"name": "Delphin TOKYO"}, "pl"))
        self.assertTrue(
            wrong_language(
                {"name": "Wędka Shimano Bassterra", "seo_title": "Shimano Bassterra meškerė spinningowa"}, "pl"
            )
        )

    def test_wrong_language_without_lt_only_letters(self):
        from apps.ingestion.management.commands.translate_lang import wrong_language

        self.assertTrue(wrong_language({"name": 'Crazy Fish Cruel Leech 2.2" guminukas'}, "pl"))
        self.assertTrue(wrong_language({"description": "Guminukas realistiškos formos"}, "pl"))
        self.assertTrue(wrong_language({"name": "Delphin MAMBA Carp monofilamentinis valas"}, "pl"))
        self.assertTrue(wrong_language({"seo_keywords": "przynęta, masalas, Korda"}, "pl"))
        self.assertFalse(wrong_language({"name": "RidgeMonkey Bivvy Lite Elite IR"}, "pl"))
        self.assertTrue(wrong_language({"name": "Bluza Fox džemperis"}, "pl"))
        self.assertTrue(wrong_language({"name": "FOX DŽEMPERIS"}, "pl"))
        self.assertTrue(wrong_language({"name": "Ciężarek švino 20 g"}, "pl"))
        self.assertFalse(wrong_language({"name": "Wędka Delphin Kočka 3,0 m"}, "pl"))
        self.assertFalse(wrong_language({"name": "Woblery Savage Gear 3D Perch", "seo_keywords": "voblery, skirt"}, "pl"))
        self.assertFalse(wrong_language({"name": "Spinings Shimano", "description": "Tas ir ūdens izturīgs"}, "lv"))
        self.assertTrue(wrong_language({"name": "Shimano ritė"}, "lv"))

    def test_non_lt_prompt_has_no_lithuanian(self):
        from apps.ingestion.management.commands.translate_lang import SYSTEM_PROMPT_TEMPLATE

        prompt = SYSTEM_PROMPT_TEMPLATE.format(lang="Polish")
        self.assertNotRegex(prompt, r"[ąčęėįšųūžĄČĘĖĮŠŲŪŽ]")

    def test_only_configured_supplier(self):
        from apps.ingestion.management.commands.translate_lang import retail_description

        self.assertIn("<li>YKK užtrauktukas</li>", retail_description(self.offer, "lt"))
        self.assertIn("&lt;50 N&gt;", retail_description(self.offer, "lt"))
        self.assertEqual(retail_description(self.offer, "en"), "")
        other = Offer.objects.create(
            supplier=Supplier.objects.create(code="fox", name="Fox"), external_id="J1", sku="J1",
            name="Other", is_published=True, selling_price=Decimal("1.00"),
        )
        self.assertEqual(retail_description(other, "lt"), "")

    def test_shimano_original_pl_description(self):
        from apps.ingestion.management.commands.translate_lang import retail_description
        from apps.suppliers.models import ManufacturerContent

        shimano = Offer.objects.create(
            supplier=Supplier.objects.create(code="shimano", name="Shimano"), external_id="TEC20016A",
            sku="TEC20016A", name="Line Technium", is_published=True, selling_price=Decimal("5.00"),
        )
        ManufacturerContent.objects.create(
            source="shimano", url="https://fish.shimano.com/pl-PL/p-technium.html", language="pl",
            series="Technium A Mono", description="Shimano Technium to seria żyłek.", codes=["TEC20016A"],
        )
        self.assertEqual(retail_description(shimano, "pl"), "<p>Shimano Technium to seria żyłek.</p>")
        self.assertEqual(retail_description(shimano, "lt"), "")

    def test_command_overwrites_translated_description(self):
        OfferText.objects.create(offer=self.offer, language=self.lang, name="Liemenė", description="<p>GPT</p>")
        ProductText.objects.create(
            product=self.product, language=self.lang, name="Liemenė", description="<p>GPT</p>",
            source_offer=self.offer,
        )
        call_command("apply_retail_texts", "--supplier", "albatros", "--dry-run", stdout=StringIO())
        self.assertEqual(OfferText.objects.get().description, "<p>GPT</p>")
        call_command("apply_retail_texts", "--supplier", "albatros", stdout=StringIO())
        self.assertIn("Plūdrumo liemenė", OfferText.objects.get().description)
        self.assertIn("Plūdrumo liemenė", ProductText.objects.get().description)
        self.assertEqual(OfferText.objects.get().name, "Liemenė")

    def test_product_text_uses_shared_variant_description(self):
        from apps.ingestion.management.commands.translate_lang import product_retail_description
        from apps.suppliers.models import ManufacturerContent

        for code, desc in (("J2", "Plūdrumo liemenė <50 N>.\nTechninės detalės: - ISO sertifikuota - YKK užtrauktukas"),
                           ("J3", "Kita, M dydis.")):
            Offer.objects.create(
                supplier=self.supplier, external_id=code, sku=code, product=self.product,
                name=f"Jobe vest, {code}", is_published=True, selling_price=Decimal("10.00"),
            )
            ManufacturerContent.objects.create(
                source="nemus", url=f"https://nemus.lt/{code}", language="lt", series=code,
                description=desc, codes=[code],
            )
        self.assertIn("Plūdrumo liemenė", product_retail_description(self.product.id, "lt"))
        Offer.objects.filter(external_id="J2").update(is_published=False)
        self.assertEqual(product_retail_description(self.product.id, "lt"), "")


class ShimanoInferGroupTests(TestCase):
    def test_uncategorized_names_to_groups(self):
        from apps.suppliers.adapters.shimano import _infer_group

        cases = {
            ("Rod Sienna Spinning Cork 3.00 30-80g 2pc", ""): "Spinning rods",
            ("Aero Pro Landing Net Handle", "3,20m - 3,50m - 5,00m 3pc"): "Landing net handles and heads",
            ("CATBTTELD40 Section", "1M"): "Spare parts",
            ("BMAXBT2Q300XH-TIP2", ""): "Spare parts",
            ("AERO TIP 2.00oz NG SD", ""): "Feeder tips",
            ("Nasci FD", "C5000 XG"): "Spinning reels",
            ("Reel Talica II A 50lb 2-Speed", "Right Hand"): "Sea reels",
            ("Rod TX-4A Carp Stalker", "2,74m 9'0\" 3.00lb 2pc"): "Carp rods",
            ("Aero X1A Carp Feeder", "2,74m 9'0\" 50g 2pc+tips"): "Feeder rods",
            ("Rod Alivio CX Boat Tele", "2,40m 50-150g 4pc"): "Boat rods",
            ("Rod Biocraft XTC Fly Still Wtr", "10'0\" #7 3pc"): "Fly rods",
            ("Aero X3A Bolo GT", "7,00m 15g 7pc"): "Float rods",
            ("Technium Hi Vis Mono", "620m 0.405mm 14.0kg Yellow"): "Mono lines",
            ("Speedcast Spoon", "8g Yamame"): "Spoons",
            ("Bantam Facer 85+ SF", "85mm 008 St Sexy Shad"): "Hard lures",
            ("Luggage Tribal Carp Stalk Mat", ""): "Mats",
            ("Aero PC Reverse Protector", ""): "",
        }
        for (desc1, desc2), group in cases.items():
            self.assertEqual(_infer_group(desc1, desc2), group, desc1)



class ShimanoBaitWeightTests(TestCase):
    def test_kg_is_weight_outside_lines(self):
        from apps.suppliers.adapters.shimano import ShimanoAdapter

        def row(code, desc1, desc2, itemgroup):
            return ";".join(
                ["1", code, code, "", desc1, desc2, "2", "10.00", "20.00", "20.00",
                 "001", "Y", itemgroup, "Shimano", "", "001", "Y", ""]
            )

        rows = [
            "header",
            row("ISOKPB201000", "Bait Iso. Boillie Krill Peach", "20mm - 1kg", "Boilies"),
            row("ISOKPB203000", "Bait Iso. Boillie Krill Peach", "20mm - 3kg", "Boilies"),
            row("ISOKPPU1580", "Bait Iso Pop-Up Krill Peach", "15mm - 80g Fluoro Orange", "Boilies"),
            row("TEC20016A", "Line Technium", "200m 0,16mm 2,85kg", "Monofilament"),
            row("TECHV620", "Technium Hi Vis Mono", "620m 0.405mm 14.0kg Yellow", "."),
        ]
        adapter = ShimanoAdapter.__new__(ShimanoAdapter)
        items = {i["code"]: i for i in adapter.parse("\r\n".join(rows).encode())}
        self.assertEqual(items["ISOKPB201000"]["axes"], {"size": "20mm", "weight": "1kg"})
        self.assertEqual(items["ISOKPB203000"]["axes"], {"size": "20mm", "weight": "3kg"})
        self.assertEqual(items["ISOKPPU1580"]["axes"]["color"], "Fluoro Orange")
        self.assertEqual(items["TEC20016A"]["axes"]["strength"], "2,85kg")
        self.assertEqual(items["TECHV620"]["axes"]["strength"], "14.0kg")

    def test_single_grams_on_rods_is_casting_weight(self):
        from apps.suppliers.adapters.shimano import ShimanoAdapter

        def row(code, desc1, desc2, itemgroup):
            return ";".join(
                ["1", code, code, "", desc1, desc2, "2", "10.00", "20.00", "20.00",
                 "001", "Y", itemgroup, "Shimano", "", "001", "Y", ""]
            )

        rows = [
            "header",
            row("ULXRSH425", "Rod Ultegra XR Surf Hybrid", "4,25m 250g 3pc", "."),
            row("GTSJ198", "Game Type Slow Jigging", "1,98m 6'6\" 500g 1+1pc", "Game Type Boat"),
            row("MSSI274", "Rod Moonshot Spinning Inshore", "2,74m 9'0\" plug 6-32g jig 38g", "Moonshot Spinning"),
            row("MSSJ274", "Rod Moonshot Spinning Jig", "2,74m jig 38g plug 6-32g", "Moonshot Spinning"),
            row("BTUN88", "Lure Bantam Undulator 88F FB", "88mm 17g 005 St Ayu", "Crankbait Spinning"),
            row("KAI300", "Line Kairiki 8+", "300m 0.06mm 4.8g M. Green", "Braid PowerPro"),
        ]
        adapter = ShimanoAdapter.__new__(ShimanoAdapter)
        items = {i["code"]: i for i in adapter.parse("\r\n".join(rows).encode())}
        self.assertEqual(items["ULXRSH425"]["axes"]["casting_weight"], "250g")
        self.assertNotIn("weight", items["ULXRSH425"]["axes"])
        self.assertEqual(items["GTSJ198"]["axes"]["casting_weight"], "500g")
        self.assertEqual(items["MSSI274"]["axes"]["casting_weight"], "6-32g")
        self.assertEqual(items["MSSI274"]["axes"]["weight"], "38g")
        self.assertEqual(items["MSSJ274"]["axes"]["casting_weight"], "6-32g")
        self.assertEqual(items["MSSJ274"]["axes"]["weight"], "38g")
        self.assertEqual(items["BTUN88"]["axes"]["weight"], "17g")
        self.assertEqual(items["KAI300"]["axes"]["weight"], "4.8g")


class ShimanoSpareGroupingTests(TestCase):
    def test_spare_rows_do_not_join_variant_group(self):
        from apps.suppliers.adapters.shimano import ShimanoAdapter

        def row(code, desc1, desc2, itemgroup):
            return ";".join(
                ["1", code, code, "", desc1, desc2, "2", "10.00", "20.00", "20.00",
                 "001", "Y", itemgroup, "Shimano", "", "001", "Y", ""]
            )

        rows = [
            "header",
            row("ALVBXSP270", "Rod Alivio BX Spin", "2,70m 10-30g 2pc", "."),
            row("ALVBXSP300", "Rod Alivio BX Spin", "3,00m 10-30g 2pc", "."),
            row("ALVBXSP301", "ALVBXSP300 Section", "1", "Beastmaster Pole Sections"),
        ]
        adapter = ShimanoAdapter.__new__(ShimanoAdapter)
        items = {i["code"]: i for i in adapter.parse("\r\n".join(rows).encode())}
        self.assertTrue(items["ALVBXSP270"]["product_group"])
        self.assertEqual(items["ALVBXSP270"]["product_group"], items["ALVBXSP300"]["product_group"])
        self.assertEqual(items["ALVBXSP301"]["product_group"], "")
