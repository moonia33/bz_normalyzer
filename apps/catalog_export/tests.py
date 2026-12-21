from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings

from apps.catalog.models import (
    Brand, Category, Product, ProductText, UnmappedAttribute,
)
from apps.catalog_export.models import ExportRun
from apps.catalog_export.services import (
    ShopClient,
    _offer_context,
    _shared_name,
    build_catalog_payload,
    build_stock_payload,
    payload_sha256,
    run_export,
)
from apps.corecfg.models import Language
from apps.ingestion.models import Offer, OfferText
from apps.suppliers.models import Supplier


class ExportPayloadTests(TestCase):
    def setUp(self):
        self.lang_en = Language.objects.create(
            code="en", name="English", is_base=True
        )
        self.lang_pl = Language.objects.create(code="pl", name="Polish")
        self.supplier = Supplier.objects.create(
            code="fox",
            name="FOX",
            vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        self.brand = Brand.objects.create(name="Fox Rage", slug="fox-rage")
        self.category = Category.objects.create(name="Meškerės", slug="meskeres")
        self.product = Product.objects.create(
            sku="fox-AAA-1",
            name="Variant One",
            ean="1111111111111",
            product_group="GRP-1",
            brand=self.brand,
            category=self.category,
            description="Base EN description",
            images=["https://img.example.com/a.jpg"],
            attributes={
                "specs": {
                    "Gear Ratio": "5.1:1",
                    "Unit Height": "10",
                    "Color": "Black",
                }
            },
            shipping_weight_kg=Decimal("0.180"),
            purchase_price=Decimal("8.00"),
        )
        ProductText.objects.create(
            product=self.product,
            language=self.lang_pl,
            name="Wariant Jeden",
            description="Opis PL",
        )
        self.offer = Offer.objects.create(
            supplier=self.supplier,
            external_id="AAA-1",
            sku="AAA-1",
            name="Variant One",
            ean="1111111111111",
            product=self.product,
            stock=5,
            is_available=True,
            is_published=True,
            purchase_price=Decimal("8.00"),
            selling_price=Decimal("12.10"),
            size_raw="Medium",
            attributes={"specs": {"Color": "Black/Grey"}},
        )

    def test_variants_follow_offer_id_order(self):
        second = Offer.objects.create(
            supplier=self.supplier,
            external_id="AAA-2",
            sku="AAA-2",
            name="Variant Two",
            product=self.product,
            stock=5,
            is_available=True,
            is_published=True,
            selling_price=Decimal("12.10"),
            size_raw="Large",
        )
        second.stock = 3
        second.save()
        self.offer.stock = 4
        self.offer.save()
        item = build_catalog_payload()["items"][0]
        self.assertEqual(
            [v["supplier_code"] for v in item["variants"]], ["AAA-1", "AAA-2"]
        )

    def test_multi_variant_product_name_has_no_variant_params(self):
        self.product.base_name = "Variant"
        self.product.save()
        text = self.product.texts.get()
        text.base_name = "Wariant  Bazowy"
        text.source_offer = self.offer
        text.save()
        Offer.objects.create(
            supplier=self.supplier,
            external_id="AAA-2",
            sku="AAA-2",
            name="Variant Two",
            product=self.product,
            stock=5,
            is_available=True,
            is_published=True,
            selling_price=Decimal("12.10"),
            size_raw="Large",
        )
        item = build_catalog_payload()["items"][0]
        self.assertEqual(len(item["variants"]), 2)
        self.assertEqual(item["translations"]["en"]["name"], "Variant")
        self.assertEqual(item["translations"]["pl"]["name"], "Wariant Bazowy")
        self.assertEqual(item["translations"]["lt"]["name"], "Variant")

    def test_multi_variant_product_text_keeps_shared_params(self):
        self.product.base_name = "Variant"
        self.product.save()
        text = self.product.texts.get()
        text.name = "Wariant, zielony"
        text.base_name = "Wariant"
        text.save()
        Offer.objects.create(
            supplier=self.supplier,
            external_id="AAA-2",
            sku="AAA-2",
            name="Variant Two",
            product=self.product,
            stock=5,
            is_available=True,
            is_published=True,
            selling_price=Decimal("12.10"),
            size_raw="Large",
        )
        item = build_catalog_payload()["items"][0]
        self.assertEqual(item["translations"]["pl"]["name"], "Wariant, zielony")
        text.name = ""
        text.save()
        item = build_catalog_payload()["items"][0]
        self.assertEqual(item["translations"]["pl"]["name"], "Wariant")

    def test_shared_name_keeps_params_common_to_all_variants(self):
        self.assertEqual(
            _shared_name(
                [
                    "Pintas valas PowerPro PP, 135 m / 0,06 mm / 3 kg (6,5 lb), baltas",
                    "Pintas valas PowerPro PP, 135 m / 0,06 mm, 3 kg (6,5 lb), samanų žalias",
                ]
            ),
            "Pintas valas PowerPro PP, 135 m / 0,06 mm / 3 kg (6,5 lb)",
        )
        self.assertEqual(
            _shared_name(["Bridkelnės Shimano, 40 dydis", "Bridkelnės Shimano, 47 dydis"]),
            "Bridkelnės Shimano",
        )
        self.assertEqual(
            _shared_name(["Masalas X, 12 mm / 20 g, mango", "Masalas X, 12 mm / 20 g"]),
            "Masalas X, 12 mm / 20 g",
        )
        self.assertEqual(_shared_name(["Ritė Guru 5000", "Ritė Guru 6000"]), "")
        self.assertEqual(
            _shared_name(
                ["Marškinėliai Fox T, juodi, M dydis", "Marškinėliai Fox, juodi, L dydis"],
                head="Marškinėliai Fox T",
            ),
            "Marškinėliai Fox T, juodi",
        )
        self.assertEqual(_shared_name(["Boilis BreaX HotHELL"]), "")

    def test_multi_variant_name_from_variant_texts(self):
        text = self.product.texts.get()
        text.name = "Wariant, 12 mm, zielony"
        text.base_name = "Wariant"
        text.source_offer = self.offer
        text.save()
        second = Offer.objects.create(
            supplier=self.supplier,
            external_id="AAA-2",
            sku="AAA-2",
            name="Variant Two",
            product=self.product,
            stock=5,
            is_available=True,
            is_published=True,
            selling_price=Decimal("12.10"),
            size_raw="Large",
        )
        pl = Language.objects.get(code="pl")
        OfferText.objects.create(offer=self.offer, language=pl, name="Wariant, 12 mm, zielony")
        item = build_catalog_payload()["items"][0]
        self.assertEqual(item["translations"]["pl"]["name"], "Wariant")
        OfferText.objects.create(offer=second, language=pl, name="Wariant, 12 mm, czerwony")
        item = build_catalog_payload()["items"][0]
        self.assertEqual(item["translations"]["pl"]["name"], "Wariant, 12 mm")

    def test_supplier_export_uses_all_product_variants_for_name(self):
        self.product.base_name = "Variant"
        self.product.save()
        other = Supplier.objects.create(
            code="moss",
            name="MOSS",
            vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        Offer.objects.create(
            supplier=other,
            external_id="BBB-2",
            sku="BBB-2",
            name="Variant Two",
            product=self.product,
            stock=5,
            is_available=True,
            is_published=True,
            selling_price=Decimal("12.10"),
            size_raw="Large",
        )
        item = build_catalog_payload(supplier_code="fox")["items"][0]
        self.assertEqual(len(item["variants"]), 1)
        self.assertEqual(item["translations"]["en"]["name"], "Variant")

    def test_same_variant_from_two_suppliers_keeps_full_name(self):
        self.product.base_name = "Variant"
        self.product.save()
        other = Supplier.objects.create(
            code="moss",
            name="MOSS",
            vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        Offer.objects.create(
            supplier=other,
            external_id="AAA-1-M",
            sku="AAA-1-M",
            name="Variant One",
            ean="1111111111111",
            product=self.product,
            stock=2,
            is_available=True,
            is_published=True,
            selling_price=Decimal("12.10"),
            size_raw="Medium",
            attributes={"specs": {"Color": "Black/Grey"}},
        )
        for supplier_code in (None, "fox"):
            item = build_catalog_payload(supplier_code=supplier_code)["items"][0]
            self.assertEqual(len(item["variants"]), 1)
            self.assertEqual(item["translations"]["en"]["name"], "Variant One")

    def test_unmapped_suppress_skips_reports(self):
        from apps.catalog.unmapped import collect, report, suppress

        with collect() as bucket:
            report("fox", "a")
            with suppress():
                report("fox", "b")
            report("fox", "c")
            codes = {k[1] for k in bucket}
            bucket.clear()
        self.assertEqual(codes, {"a", "c"})

    def test_single_variant_product_keeps_full_name(self):
        self.product.base_name = "Variant"
        self.product.save()
        item = build_catalog_payload()["items"][0]
        self.assertEqual(item["translations"]["en"]["name"], "Variant One")

    def test_long_product_group_code_fits_shop(self):
        from apps.catalog_export.services import _group_code

        long = "cult-catfish-bungee-original-k-derfisch-rig-haar-montage-big-u-pose"
        code = _group_code(long)
        self.assertEqual(len(code), 64)
        self.assertEqual(code, _group_code(long))
        self.assertNotEqual(code, _group_code(long + "-x"))
        self.assertEqual(_group_code("GRP-1"), "GRP-1")
        self.assertEqual(_group_code(None), "")

    def test_feature_value_longer_than_shop_limit_is_skipped(self):
        self.product.attributes["specs"]["Gear Ratio"] = "5.1:1 " + "x" * 260
        self.product.save()
        item = build_catalog_payload()["items"][0]
        self.assertNotIn("gear-ratio", {f["code"] for f in item["features"]})
        self.assertIn("color", {f["code"] for f in item["features"]})

    def test_catalog_payload_shape_and_vat_math(self):
        payload = build_catalog_payload()
        self.assertEqual(payload["format_version"], 2)
        self.assertEqual(payload["source"], "normalyzer")
        self.assertEqual(payload["mode"], "upsert")
        self.assertEqual(len(payload["items"]), 1)

        item = payload["items"][0]
        self.assertEqual(item["code"], "fox-AAA-1")
        self.assertEqual(item["ean"], "1111111111111")
        self.assertEqual(item["brand_code"], "fox-rage")
        self.assertTrue(item["brand_name"])
        self.assertEqual(item["category"], "meskeres")
        self.assertEqual(item["product_group_code"], "GRP-1")
        # 12.10 su PVM -> 10.00 neto
        self.assertEqual(item["price_net"], "10.00")
        self.assertEqual(item["cost_net"], "8.00")
        self.assertEqual(item["weight_g"], 180)
        self.assertEqual(item["tax_class"], "standard")
        # 'Gear Ratio' -> feature; 'Unit Height' -> ignoruojama.
        # 'Color'/'Size' ašys su viena reikšme produkte -> demote į feature.
        feature_codes = {f["code"] for f in item["features"]}
        self.assertEqual(feature_codes, {"gear-ratio", "color", "size"})
        gear = next(f for f in item["features"] if f["code"] == "gear-ratio")
        self.assertEqual(gear["value"], "5-1-1")
        self.assertEqual(gear["value_translations"]["en"], "5.1:1")
        self.assertEqual(item["images"][0]["url"], "https://img.example.com/a.jpg")

        translations = item["translations"]
        self.assertEqual(translations["en"]["name"], "Variant One")
        self.assertEqual(translations["pl"]["name"], "Wariant Jeden")
        # lt privaloma – fallback į bazinį tekstą kol nėra vertimo
        self.assertEqual(translations["lt"]["name"], "Variant One")
        self.assertTrue(translations["lt"]["slug"])

        variants = item["variants"]
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0]["code"], "AAA-1")
        self.assertEqual(variants[0]["ean"], "1111111111111")
        # Vienintelis variantas -> ašys nevarijuoja -> options tuščios,
        # reikšmės demote į item.features.
        self.assertEqual(variants[0]["options"], {})
        self.assertEqual(variants[0]["price_net"], "10.00")
        self.assertEqual(variants[0]["stock"], {"fox": 5})

    def test_cross_supplier_same_ean_merges_into_one_variant(self):
        moss = Supplier.objects.create(code="moss", name="MOSS")
        Offer.objects.create(
            supplier=moss,
            external_id="M-9",
            sku="M-9",
            name="Variant One",
            ean="1111111111111",
            product=self.product,
            stock=3,
            is_published=True,
            selling_price=Decimal("12.10"),
        )
        payload = build_catalog_payload()
        variants = payload["items"][0]["variants"]
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0]["stock"], {"fox": 5, "moss": 3})

    def test_same_supplier_shared_ean_keeps_separate_variants(self):
        """HoldCarp: spalvos skirtingais kodais, bet su bazinės prekės EAN."""
        for eid, colour in (("AAA-2", "Red"), ("AAA-3", "Green")):
            self._make_offer(
                eid, f"Variant {colour}", {"specs": {"Color": colour}},
                ean="1111111111111",
            )
        payload = build_catalog_payload()
        variants = payload["items"][0]["variants"]
        self.assertEqual(
            sorted(v["code"] for v in variants), ["AAA-1", "AAA-2", "AAA-3"]
        )
        self.assertEqual({v["ean"] for v in variants}, {""})

    def test_unpublished_offers_excluded(self):
        self.offer.is_published = False
        self.offer.save()
        payload = build_catalog_payload()
        self.assertEqual(payload["items"], [])

    def test_fox_variant_keeps_only_main_image(self):
        # Fox media_cloud_links: offer'is turi visa galerija (Main + roles);
        # variante eksportuojam tik pirma (Main), galerija lieka produkte.
        self.offer.images = [
            "https://cdn.example.com/main.jpg",
            "https://cdn.example.com/studio1.jpg",
            "https://cdn.example.com/studio2.jpg",
        ]
        self.offer.save()
        payload = build_catalog_payload()
        variant = payload["items"][0]["variants"][0]
        self.assertEqual(
            [i["url"] for i in variant["images"]],
            ["https://cdn.example.com/main.jpg"],
        )

    def test_non_fox_variant_keeps_all_offer_images(self):
        self.supplier.code = "korda"
        self.supplier.save()
        self.offer.images = [
            "https://cdn.example.com/a.jpg",
            "https://cdn.example.com/b.jpg",
        ]
        self.offer.save()
        payload = build_catalog_payload()
        variant = payload["items"][0]["variants"][0]
        self.assertEqual(len(variant["images"]), 2)

    def test_stock_payload(self):
        payload = build_stock_payload("fox")
        self.assertEqual(payload["warehouse_code"], "fox")
        self.assertEqual(payload["items"], [{"code": "AAA-1", "qty": 5}])

    def test_shared_art_no_between_suppliers_merges_variant(self):
        """Tas pats art-no iš dviejų tiekėjų = tas pats variantas; likučiai per warehouse."""
        ccm = Supplier.objects.create(code="ccm", name="CCM")
        Offer.objects.create(
            supplier=ccm,
            external_id="AAA-1",
            sku="AAA-1",
            name="Kitoks AAA-1",
            ean="2222222222222",
            product=self.product,
            stock=2,
            is_published=True,
            selling_price=Decimal("9.90"),
        )
        payload = build_catalog_payload()
        variants = payload["items"][0]["variants"]
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0]["code"], "AAA-1")
        self.assertEqual(variants[0]["stock"], {"fox": 5, "ccm": 2})
        stock = build_stock_payload("ccm")
        self.assertEqual(stock["items"], [{"code": "AAA-1", "qty": 2}])

    def test_warehouse_override(self):
        self.supplier.export_warehouse_code = "fox-main"
        self.supplier.save()
        payload = build_stock_payload("fox")
        self.assertEqual(payload["warehouse_code"], "fox-main")

    def _make_offer(self, external_id, name, attrs, **kwargs):
        defaults = dict(
            supplier=self.supplier,
            sku=external_id,
            product=self.product,
            is_published=True,
            is_available=True,
            selling_price=Decimal("12.10"),
            purchase_price=Decimal("8.00"),
        )
        defaults.update(kwargs)
        return Offer.objects.create(
            external_id=external_id, name=name, attributes=attrs, **defaults
        )

    def test_attribute_translations_exported(self):
        from apps.catalog.models import AttributeTranslation as AT

        self._make_offer("C-1", "Reel Black", {"axes": {"size": "2500", "color": "Black"}})
        self._make_offer("C-2", "Reel Red", {"axes": {"size": "2500", "color": "Red"}})
        item = build_catalog_payload()["items"][0]
        self.assertNotIn("option_label_translations", item)
        self.assertNotIn("option_type_translations", item)
        black = item["option_labels"]["color"]["black"]
        AT.objects.create(kind="value", axis="color", source=black, language="lt", text="Juoda")
        AT.objects.create(kind="name", axis="color", source="Color", language="lt", text="Spalva")
        AT.objects.create(kind="name", axis="gear-ratio", source="Gear Ratio", language="pl", text="Przełożenie")
        item = build_catalog_payload()["items"][0]
        self.assertEqual(
            item["option_label_translations"], {"color": {"black": {"en": black, "lt": "Juoda"}}}
        )
        self.assertEqual(item["option_type_translations"], {"color": {"en": "Color", "lt": "Spalva"}})
        gear = next(f for f in item["features"] if f["code"] == "gear-ratio")
        self.assertEqual(gear["name_translations"], {"en": "Gear Ratio", "pl": "Przełożenie"})
        variant = next(v for v in item["variants"] if v["code"] == "C-1")
        color = next(f for f in variant["features"] if f["code"] == "color")
        self.assertEqual(color["value_translations"], {"en": black, "lt": "Juoda"})

    @override_settings(OPENAI_API_KEY="test")
    def test_translate_attributes_command(self):
        import json
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        from apps.catalog.models import AttributeTranslation as AT

        self._make_offer("C-1", "Reel Black", {"axes": {"size": "2500", "color": "Black"}})
        self._make_offer("C-2", "Reel Red", {"axes": {"size": "2500", "color": "Red"}})

        def fake_post(url, **kwargs):
            items = json.loads(kwargs["json"]["messages"][1]["content"])
            content = {
                "items": {i: "LT " + v["tekstas"] for i, v in items.items() if v["tekstas"] != "Red"}
            }
            response = mock.Mock()
            response.json.return_value = {"choices": [{"message": {"content": json.dumps(content)}}]}
            return response

        path = "apps.ingestion.management.commands.translate_attributes.requests.post"
        with mock.patch(path, side_effect=fake_post) as post:
            call_command("translate_attributes", "--language", "lt", "--dry-run", stdout=StringIO())
            post.assert_not_called()
            self.assertFalse(AT.objects.exists())
            call_command("translate_attributes", "--language", "lt", stdout=StringIO())
        values = dict(AT.objects.filter(kind="value", axis="color").values_list("source", "text"))
        self.assertEqual(values["Black"], "LT Black")
        self.assertNotIn("Red", values)  # be atsakymo neįrašoma
        self.assertTrue(AT.objects.filter(kind="name", axis="color", text="LT Color").exists())
        # skaičiai / vienetai (2500, 10) neverčiami
        self.assertFalse(AT.objects.filter(kind="value", source__in=["2500", "10"]).exists())
        count = AT.objects.count()
        with mock.patch(path, side_effect=fake_post) as post:
            call_command("translate_attributes", "--language", "lt", stdout=StringIO())
            sent = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertEqual([v["tekstas"] for v in sent.values()], ["Red"])
        self.assertEqual(AT.objects.count(), count)

    def test_failed_codes_reads_error_items(self):
        from unittest import mock

        from apps.catalog_export.pipeline import _failed_codes

        with mock.patch("apps.catalog_export.pipeline.ShopClient") as client:
            client.return_value.get.return_value = [{"external_code": "MS.1", "status": "error"}]
            self.assertEqual(_failed_codes({"id": 7, "failed_items": 1}), {"MS.1"})
        self.assertIn("status=error", client.return_value.get.call_args.args[0])

    def test_translate_attributes_accept(self):
        from apps.ingestion.management.commands.translate_attributes import _accept

        self.assertEqual(_accept("005 Orange", "oranžinė"), "")
        self.assertEqual(_accept("Yellow 0.215mm", "geltona 0,215mm"), "Geltona 0,215mm")
        self.assertEqual(_accept("Size 16", "dydis 16"), "Dydis 16")
        self.assertEqual(_accept("Size 16", "dydis 160"), "")
        self.assertEqual(_accept("10g 3pcs", "10g 3vnt."), "10g 3vnt.")
        self.assertEqual(_accept("80% Cotton, 20% Polyester", "80% medvilnė, 20% poliesteris"), "80% medvilnė, 20% poliesteris")
        self.assertEqual(_accept("black", "juoda"), "juoda")
        self.assertEqual(_accept("FAST", "greitas"), "Greitas")

    def test_minimal_options_prefers_size_and_name_match(self):
        """Horizon Holdall atvejis: size vienintelis skiria variantus –
        unit_* ir model nebetampa options, nueina į features."""
        self._make_offer(
            "GLU132",
            "Matrix Horizon 2 Rod Stiff Holdall 1.75m",
            {
                "axes": {
                    "size": "1.75m",
                    "color": "Black/Lime",
                    "model": "2 Rod",
                    "unit-width": "22cm",
                    "unit-height": "17cm",
                    "unit-length": "175cm",
                }
            },
        )
        self._make_offer(
            "GLU133",
            "Matrix Horizon 2 Rod Stiff Holdall 1.95m",
            {
                "axes": {
                    "size": "1.95m",
                    "color": "Black/Lime",
                    "model": "2 Rod",
                    "unit-width": "22cm",
                    "unit-height": "17cm",
                    "unit-length": "195cm",
                }
            },
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["GLU132"], {"size": "1-75m"})
        self.assertEqual(options["GLU133"], {"size": "1-95m"})
        labels = item["option_labels"]["size"]
        self.assertEqual(labels["1-75m"], "1,75 m")
        self.assertEqual(labels["1-95m"], "1,95 m")
        feature_codes = {f["code"] for f in item["features"]}
        # Nevarijuojančios ašys lieka product features; varijuojanti
        # unit_length nueina į variant.features (kiekvienas turi savo reikšmę).
        for demoted in ("model", "unit-width", "unit-height"):
            self.assertIn(demoted, feature_codes)
        self.assertNotIn("unit-length", feature_codes)
        variant_features = {
            v["code"]: {f["code"]: f["value_translations"]["en"] for f in v["features"]}
            for v in item["variants"]
        }
        self.assertEqual(variant_features["GLU132"].get("unit-length"), "175 cm")
        self.assertEqual(variant_features["GLU133"].get("unit-length"), "195 cm")

    def test_options_extend_only_when_combo_collides(self):
        """Antra ašis pridedama tik jei pirmos neužtenka atskirti."""
        self._make_offer(
            "C-1", "Reel 2500 Black",
            {"axes": {"size": "2500", "color": "Black"}},
        )
        self._make_offer(
            "C-2", "Reel 2500 Red",
            {"axes": {"size": "2500", "color": "Red"}},
        )
        payload = build_catalog_payload()
        options = {v["code"]: v["options"] for v in payload["items"][0]["variants"]}
        # size nevarijuoja -> feature; vienintelė varijuojanti ašis = color
        self.assertEqual(options["C-1"], {"color": "black"})
        self.assertEqual(options["C-2"], {"color": "red"})
        item = payload["items"][0]
        # AAA-1 offer'is turi size_raw='Medium' -> size varijuoja per
        # variantus -> eina į variant.features, ne product features.
        feature_codes = {f["code"] for f in item["features"]}
        self.assertNotIn("size", feature_codes)
        variant_features = {
            v["code"]: {f["code"]: f["value_translations"]["en"] for f in v["features"]}
            for v in item["variants"]
        }
        self.assertEqual(variant_features["C-1"].get("size"), "2500")
        self.assertEqual(variant_features["AAA-1"].get("size"), "M")

    def test_second_axis_added_only_when_first_collides(self):
        """Size vien neužtenka (dvi eilutės su ta pačia reikšme) ->
        pridedama kita ašis, kuri išspjaudžia kolizijas."""
        self._make_offer(
            "D-1", "Chair Camo",
            {"axes": {"size": "Std", "color": "Camo"}},
        )
        self._make_offer(
            "D-2", "Chair Green",
            {"axes": {"size": "Std", "color": "Green"}},
        )
        self._make_offer(
            "D-3", "Chair XL Camo",
            {"axes": {"size": "XL", "color": "Camo"}},
        )
        payload = build_catalog_payload()
        options = {v["code"]: v["options"] for v in payload["items"][0]["variants"]}
        self.assertEqual(options["D-1"], {"color": "camo", "size": "standard"})
        self.assertEqual(options["D-2"], {"color": "green", "size": "standard"})
        self.assertEqual(options["D-3"], {"color": "camo", "size": "xl"})

    def test_empty_none_and_zero_values_ignored(self):
        """'None'/'0'/tuščios reikšmės netampa nei options, nei features."""
        self.product.attributes = {
            "features": {"material-fabric": "None", "sections": "4"},
            "compliance": {"material-fabric": "none"},
        }
        self.product.save(update_fields=["attributes"])
        self._make_offer(
            "N-1", "Chair",
            {"axes": {"size": "None", "unit-height": "0"}},
        )
        self._make_offer(
            "N-2", "Chair XL",
            {"axes": {"size": "XL", "unit-height": "0"}},
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        # size 'None' dingsta -> N-1 neturi option; N-2 turi 'xl'
        self.assertEqual(options["N-1"], {})
        self.assertEqual(options["N-2"], {"size": "xl"})
        self.assertNotIn("unit-height", item["option_labels"])
        feature_codes = {f["code"] for f in item["features"]}
        self.assertNotIn("material-fabric", feature_codes)
        self.assertIn("sections", feature_codes)

    def test_sold_as_pack_variant_uses_pack_prices_and_barcode(self):
        """'Dėžė kaip prekė': ean=pack barcode, kainos ×trade_pack_qty."""
        self.offer.delete()
        self._make_offer(
            "NZS-1",
            "Zander Pro Shad 7.5cm UV Perch 60pcs",
            {},
            ean="5056212116980",
            pack_barcode="5056212116980",
            pack_unit="pcs",
            trade_pack_qty=60,
            sold_as_pack=True,
            purchase_price=Decimal("0.50"),
            selling_price=Decimal("1.00"),
        )
        payload = build_catalog_payload()
        variant = payload["items"][0]["variants"][0]
        # 1.00 gross -> 0.83 net (suapvalinta /1.21 = 0.8264..); ×60 -> 49.59? net*sėk
        # price_net skaičiuojamas iš selling×qty -> 60.00 gross -> 49.59 net
        self.assertEqual(variant["ean"], "5056212116980")
        self.assertEqual(variant["sold_as_pack"], True)
        self.assertEqual(variant["trade_pack_qty"], 60)
        self.assertEqual(variant["pack_barcode"], "5056212116980")
        self.assertEqual(variant["pack_price"], "49.59")
        self.assertEqual(variant["pack_purchase_price"], "30.00")
        self.assertEqual(variant["price_net"], "49.59")
        self.assertEqual(variant["cost_net"], "30.00")

    def test_regular_offer_exports_pack_fields(self):
        self.offer.delete()
        self._make_offer(
            "P-1",
            "Both EAN item",
            {},
            ean="1111111111111",
            pack_barcode="5555555555551",
            pack_unit="pcs",
            pack_quantity=2,
            trade_pack_qty=5,
            sold_as_pack=False,
            purchase_price=Decimal("3.50"),
            selling_price=Decimal("6.99"),
        )
        payload = build_catalog_payload()
        variant = payload["items"][0]["variants"][0]
        self.assertEqual(variant["ean"], "1111111111111")
        self.assertEqual(variant["pack_barcode"], "5555555555551")
        self.assertEqual(variant["pack_unit"], "pcs")
        self.assertEqual(variant["pack_quantity"], 2)
        self.assertEqual(variant["trade_pack_qty"], 5)
        self.assertFalse(variant["sold_as_pack"])
        # 6.99 gross -> 5.78 net; ×5 -> 28.88; cost 3.50×5=17.50
        self.assertEqual(variant["price_net"], "5.78")
        self.assertEqual(variant["pack_price"], "28.88")
        self.assertEqual(variant["pack_purchase_price"], "17.50")

    def test_is_part_flag_from_offer_category(self):
        self.offer.category_raw = "Reel parts"
        self.offer.save(update_fields=["category_raw"])
        payload = build_catalog_payload()
        self.assertTrue(payload["items"][0]["is_part"])

    def test_is_part_flag_false_for_normal_product(self):
        payload = build_catalog_payload()
        self.assertFalse(payload["items"][0]["is_part"])

    def test_is_part_majority_rule(self):
        # Vienas iš dviejų offer'ių dalis -> lygiai 50% -> True.
        Offer.objects.create(
            supplier=self.supplier,
            external_id="AAA-2",
            sku="AAA-2",
            name="Variant Two spare",
            product=self.product,
            category_raw="Reel parts",
            stock=1,
            is_published=True,
            selling_price=Decimal("5.00"),
        )
        payload = build_catalog_payload()
        self.assertTrue(payload["items"][0]["is_part"])
        # Dar vienas ne-dalis -> 1/3 -> False.
        Offer.objects.create(
            supplier=self.supplier,
            external_id="AAA-3",
            sku="AAA-3",
            name="Variant Three",
            product=self.product,
            category_raw="Reels",
            stock=1,
            is_published=True,
            selling_price=Decimal("5.00"),
        )
        payload = build_catalog_payload()
        self.assertFalse(payload["items"][0]["is_part"])

    def test_payload_hash_stable(self):
        p1 = build_catalog_payload()
        p2 = build_catalog_payload()
        p1.pop("generated_at")
        p2.pop("generated_at")
        self.assertEqual(payload_sha256(p1), payload_sha256(p2))

    def test_variant_features_order_independent_of_axis_iteration(self):
        from apps.catalog_export.services import _new_variant

        offer = Offer.objects.filter(product=self.product).first()
        a = {"label": "0,20 mm", "num": Decimal("0.2"), "unit": "mm"}
        b = {"label": "3,8 kg", "num": Decimal("3.8"), "unit": "kg"}
        v1 = _new_variant(offer, {}, {"line-diameter": a, "line-strength": b})
        v2 = _new_variant(offer, {}, {"line-strength": b, "line-diameter": a})
        self.assertEqual(v1["features"], v2["features"])
        self.assertEqual([f["code"] for f in v1["features"]], ["line-diameter", "line-strength"])


class PushAsyncTests(TestCase):
    PAYLOAD = {"format_version": 1, "items": []}

    def _push(self, post_response, get_responses):
        with (
            override_settings(SHOP_API_BASE_URL="http://shop.test"),
            patch.object(
                ShopClient, "post", return_value=post_response
            ) as mock_post,
            patch.object(
                ShopClient, "get", side_effect=get_responses
            ) as mock_get,
        ):
            run = run_export(
                ExportRun.Kind.CATALOG, self.PAYLOAD, push=True
            )
        return run, mock_post, mock_get

    def test_post_uses_apply_async(self):
        run, mock_post, _ = self._push(
            {"id": 7, "status": "done", "failed_items": 0, "total_items": 0},
            [],
        )
        self.assertIn("apply_async=true", mock_post.call_args[0][0])
        self.assertEqual(run.status, ExportRun.Status.PUSHED)

    def test_terminal_status_from_post_skips_polling(self):
        run, _, mock_get = self._push(
            {"id": 7, "status": "done", "failed_items": 0, "total_items": 5},
            [],
        )
        self.assertEqual(run.status, ExportRun.Status.PUSHED)
        self.assertEqual(run.shop_response["status"], "done")
        mock_get.assert_not_called()

    def test_queued_run_is_polled_until_done(self):
        run, _, mock_get = self._push(
            {"id": 7, "status": "queued"},
            [
                {"id": 7, "status": "applying"},
                {"id": 7, "status": "done", "failed_items": 0, "total_items": 5},
            ],
        )
        self.assertEqual(run.status, ExportRun.Status.PUSHED)
        self.assertEqual(run.error_message, "")
        self.assertEqual(run.shop_response["status"], "done")
        self.assertEqual(mock_get.call_count, 2)

    def test_done_with_errors_keeps_pushed_and_records_message(self):
        run, _, _ = self._push(
            {"id": 7, "status": "queued"},
            [
                {
                    "id": 7,
                    "status": "done_with_errors",
                    "failed_items": 3,
                    "total_items": 100,
                }
            ],
        )
        self.assertEqual(run.status, ExportRun.Status.PUSHED)
        self.assertEqual(
            run.error_message, "shop import #7: 3 of 100 items failed"
        )

    def test_failed_run_marks_export_failed(self):
        run, _, _ = self._push(
            {"id": 7, "status": "queued"},
            [{"id": 7, "status": "failed", "error_message": "Invalid file: x"}],
        )
        self.assertEqual(run.status, ExportRun.Status.FAILED)
        self.assertEqual(run.error_message, "Invalid file: x")

    def test_wait_for_run_timeout(self):
        with (
            patch.object(ShopClient, "get", return_value={"status": "applying"}),
            patch("apps.catalog_export.services.time.sleep"),
            self.assertRaises(TimeoutError),
        ):
            ShopClient("http://shop.test").wait_for_run(
                1, poll_interval=0, timeout=0
            )


class AttributeGateTests(TestCase):
    """F1: registry vartai – nežinomi kodai metami + report'inami."""

    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        self.supplier = Supplier.objects.create(
            code="fox", name="FOX", vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        self.product = Product.objects.create(
            sku="fox-G-1", name="Rod", is_active=True,
        )

    def _offer(self, attrs):
        return Offer.objects.create(
            supplier=self.supplier, external_id="G-1", sku="G-1",
            name="Rod", product=self.product, is_published=True,
            is_available=True, selling_price=Decimal("10.00"),
            attributes=attrs,
        )

    def test_gate_alias_and_unmapped(self):
        self._offer(
            {"axes": {"strength_lb": "20lb", "foo": "x"}}
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        codes = {f["code"] for f in item["features"]}
        self.assertIn("line-strength", codes)
        self.assertNotIn("foo", codes)
        ua = UnmappedAttribute.objects.get(code="foo", kind="unmapped_code")
        self.assertEqual(ua.count, 1)
        self.assertEqual(ua.sample_values, ["x"])
        feature = next(f for f in item["features"] if f["code"] == "line-strength")
        self.assertEqual(feature["unit"], "kg")
        self.assertEqual(feature["datatype"], "number")
        self.assertEqual(feature["value_num"], "9.07")

    def test_variantas_becomes_variant_name(self):
        self._offer(
            {"axes": {"variantas": "12cm Red", "size": "M"}}
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        variant = item["variants"][0]
        self.assertEqual(variant["name"], "12cm Red")
        codes = {f["code"] for f in item["features"]}
        self.assertNotIn("variantas", codes)
        self.assertNotIn("variantas", variant.get("options", {}))
        self.assertFalse(
            UnmappedAttribute.objects.filter(code="variantas").exists()
        )

    def test_option_value_meta_for_numeric_axis(self):
        # casting-weight yra 'rods' profilio ašis – kategorija duoda profilį.
        self.product.category = Category.objects.create(
            name="Spinning rods", slug="gate-rods"
        )
        self.product.save(update_fields=["category"])
        self._offer({"axes": {"casting_weight": "10-40g"}})
        Offer.objects.create(
            supplier=self.supplier, external_id="G-2", sku="G-2",
            name="Rod 2", product=self.product, is_published=True,
            is_available=True, selling_price=Decimal("10.00"),
            attributes={"axes": {"casting_weight": "50-80g"}},
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        meta = item["option_value_meta"].get("casting-weight")
        self.assertIsNotNone(meta)
        self.assertIn("10-40-g", meta)
        self.assertEqual(meta["10-40-g"]["num"], "10")
        self.assertEqual(meta["10-40-g"]["num_max"], "40")
        self.assertEqual(meta["10-40-g"]["unit"], "g")
        # Variant features turi value_num/unit
        variant = next(
            v for v in item["variants"] if v["options"].get("casting-weight") == "10-40-g"
        )
        for f in variant.get("features", []):
            self.assertIn("value_num", f)
            self.assertIn("unit", f)


class ProfileAxesTests(TestCase):
    """Deklaratyvūs per-kategoriją option profiliai + all-or-nothing."""

    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        self.supplier = Supplier.objects.create(
            code="fox", name="FOX", vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        self.category = Category.objects.create(
            name="Spinning rods", slug="spinning-rods"
        )
        self.product = Product.objects.create(
            sku="fox-P-1", name="Rod", is_active=True, category=self.category,
        )

    def _offer(self, eid, name, attrs):
        return Offer.objects.create(
            supplier=self.supplier, external_id=eid, sku=eid, name=name,
            product=self.product, is_published=True, is_available=True,
            selling_price=Decimal("10.00"), attributes=attrs,
        )

    def test_rod_power_is_rods_option(self):
        self._offer("P-1", "PENN Prevail III Boat Heavy", {"axes": {"Rod Power": "Heavy"}})
        self._offer("P-2", "PENN Prevail III Boat XH", {"axes": {"Rod Power": "Extra Heavy"}})
        item = build_catalog_payload()["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["P-1"], {"rod-power": "heavy"})
        self.assertEqual(options["P-2"], {"rod-power": "extra-heavy"})

    def test_profile_gates_option_axes(self):
        # rods profilis: (rod_length_m, testcurve, casting_weight, sections,
        # model). 'line-diameter' varijuoja bet profilyje nėra -> ne option.
        self._offer("P-1", "Rod A", {"axes": {
            "rod-length-m": "2.70m", "line-diameter": "0.20mm"}})
        self._offer("P-2", "Rod B", {"axes": {
            "rod-length-m": "3.00m", "line-diameter": "0.25mm"}})
        payload = build_catalog_payload()
        options = {v["code"]: v["options"] for v in payload["items"][0]["variants"]}
        self.assertEqual(options["P-1"], {"rod-length-m": "2-7-m"})
        self.assertEqual(options["P-2"], {"rod-length-m": "3-m"})
        # line-diameter vis tiek yra variant.features (option ⊂ features)
        v1 = next(v for v in payload["items"][0]["variants"] if v["code"] == "P-1")
        fcodes = {f["code"] for f in v1["features"]}
        self.assertIn("line-diameter", fcodes)
        self.assertIn("rod-length-m", fcodes)

    def test_collision_zeroes_options(self):
        # casting-weight profilyje yra, bet abiem offer'iams ta pati
        # reikšmė+combo -> nepilnai atskiria -> options = []
        self._offer("P-1", "Rod A", {"axes": {
            "casting-weight": "10-40g", "variantas": "A"}})
        self._offer("P-2", "Rod B", {"axes": {
            "casting-weight": "10-40g", "variantas": "B"}})
        payload = build_catalog_payload()
        item = payload["items"][0]
        for v in item["variants"]:
            self.assertEqual(v["options"], {})

    def test_generated_variant_names(self):
        self._offer("P-1", "Rod A", {"axes": {
            "casting-weight": "10-40g", "sections": "2"}})
        self._offer("P-2", "Rod B", {"axes": {
            "casting-weight": "50-80g", "sections": "3"}})
        payload = build_catalog_payload()
        names = {v["code"]: v["name"] for v in payload["items"][0]["variants"]}
        # Profilio tvarka: casting_weight prieš sections
        self.assertEqual(names["P-1"], "10-40 g · 2")
        self.assertEqual(names["P-2"], "50-80 g · 3")


class CompositeAxisTests(TestCase):
    """F3: kompozitinės 'size'/'variantas' reikšmės -> kanoninės ašys,
    liekana -> varianto vardas."""

    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        self.supplier = Supplier.objects.create(
            code="moss", name="MOSS", vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )

    def _product(self, category_name):
        category = Category.objects.create(
            name=category_name, slug=category_name.lower().replace(" ", "-")
        )
        return Product.objects.create(
            sku=f"moss-{category.slug}", name="Item", is_active=True,
            category=category,
        )

    def _offer(self, product, eid, name, size_raw="", attrs=None):
        return Offer.objects.create(
            supplier=self.supplier, external_id=eid, sku=eid, name=name,
            product=product, is_published=True, is_available=True,
            selling_price=Decimal("10.00"), size_raw=size_raw,
            attributes=attrs or {},
        )

    def test_lines_rozmer_splits_to_canonical_axes(self):
        product = self._product("Braided lines")
        self._offer(product, "L-1", "Line A", size_raw="0,10mm 6,8kg 130m")
        self._offer(product, "L-2", "Line B", size_raw="0,12mm 8,7kg 150m")
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        # Profilio lines ašys: line_diameter pirma – ji atskiria.
        self.assertEqual(options["L-1"], {"line-diameter": "0-1-mm"})
        self.assertEqual(options["L-2"], {"line-diameter": "0-12-mm"})
        # strength/length – variant.features (ne profile.axes option).
        vf = {
            v["code"]: {f["code"]: f["value_translations"]["en"]
                        for f in v["features"]}
            for v in item["variants"]
        }
        self.assertEqual(vf["L-1"].get("line-strength"), "6,8 kg")
        self.assertEqual(vf["L-1"].get("line-length"), "130 m")
        self.assertEqual(vf["L-2"].get("line-strength"), "8,7 kg")
        # generic 'size' pilnai suskaldyta – jokio 'size' atributo.
        self.assertNotIn("size", vf["L-1"])
        self.assertNotIn("size", item["option_labels"])
        feature_codes = {f["code"] for f in item["features"]}
        self.assertNotIn("size", feature_codes)

    def test_rods_length_cast_sections(self):
        product = self._product("Spinning rods")
        self._offer(product, "R-1", "Rod A", size_raw="170cm/150g/2 składy")
        self._offer(product, "R-2", "Rod B", size_raw="180cm/10-30g/3 składy")
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["R-1"], {"rod-length-m": "1-7-m"})
        self.assertEqual(options["R-2"], {"rod-length-m": "1-8-m"})
        vf = {
            v["code"]: {f["code"]: f["value_translations"]["en"]
                        for f in v["features"]}
            for v in item["variants"]
        }
        self.assertEqual(vf["R-1"].get("casting-weight"), "150 g")
        self.assertEqual(vf["R-1"].get("sections"), "2")
        self.assertEqual(vf["R-2"].get("casting-weight"), "10-30 g")
        self.assertEqual(vf["R-2"].get("sections"), "3")

    def test_feeder_xsmall_20g_gives_size_and_weight_options(self):
        product = self._product("Feeder cages")
        self._offer(product, "F-1", "Feeder A", size_raw="X-Small 20g")
        self._offer(product, "F-2", "Feeder B", size_raw="X-Small 30g")
        self._offer(product, "F-3", "Feeder C", size_raw="Small 20g")
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(
            options["F-1"], {"size": "xs", "weight": "20-g"}
        )
        self.assertEqual(
            options["F-2"], {"size": "xs", "weight": "30-g"}
        )
        self.assertEqual(
            options["F-3"], {"size": "s", "weight": "20-g"}
        )

    def test_lures_weight_and_hook_size(self):
        product = self._product("Lures")
        self._offer(product, "J-1", "Jig A", size_raw="10g-1/0")
        self._offer(product, "J-2", "Jig B", size_raw="12g-2/0")
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["J-1"], {"weight": "10-g"})
        self.assertEqual(options["J-2"], {"weight": "12-g"})
        vf = {
            v["code"]: {f["code"]: f["value_translations"]["en"]
                        for f in v["features"]}
            for v in item["variants"]
        }
        self.assertEqual(vf["J-1"].get("hook-size"), "1/0")
        self.assertEqual(vf["J-2"].get("hook-size"), "2/0")

    def test_lure_leftover_goes_to_variant_name_and_size(self):
        product = self._product("Lures")
        self._offer(product, "C-1", "Worm A", size_raw="10,5 cm/PERCHY")
        self._offer(product, "C-2", "Worm B", size_raw="10,5 cm/MIRROR")
        payload = build_catalog_payload()
        item = payload["items"][0]
        names = {v["code"]: v["name"] for v in item["variants"]}
        # Liekana -> varianto vardas (color-ish, ne feature).
        self.assertEqual(names["C-1"], "PERCHY")
        self.assertEqual(names["C-2"], "MIRROR")
        # Liekana nukreipiama per leftover_axis: lures -> 'color'
        # (PERCHY/MIRROR yra spalvų/pattern'ų vardai, ne 'size').
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["C-1"], {"color": "perchy"})
        self.assertEqual(options["C-2"], {"color": "mirror"})
        # lure_size vienoda -> demoted į product features.
        feature_codes = {f["code"] for f in item["features"]}
        self.assertIn("lure-size", feature_codes)
        self.assertNotIn("size", feature_codes)

    def test_single_token_value_is_not_composite(self):
        product = self._product("Braided lines")
        self._offer(product, "S-1", "Line A", size_raw="0,10mm")
        self._offer(product, "S-2", "Line B", size_raw="0,12mm")
        payload = build_catalog_payload()
        item = payload["items"][0]
        vf = {
            v["code"]: {f["code"]: f["value_translations"]["en"]
                        for f in v["features"]}
            for v in item["variants"]
        }
        # Visa grupė vienareikšmė (vien mm) -> line-diameter, ne 'size'.
        self.assertEqual(vf["S-1"].get("line-diameter"), "0,1 mm")
        self.assertNotIn("size", vf["S-1"])

    def test_variantas_label_composite_becomes_axes(self):
        product = self._product("Braided lines")
        self._offer(
            product, "V-1", "Line A",
            attrs={"axes": {"variantas": "0,7mm 7m"}},
        )
        self._offer(
            product, "V-2", "Line B",
            attrs={"axes": {"variantas": "0,8mm 10m"}},
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["V-1"], {"line-diameter": "0-7-mm"})
        self.assertEqual(options["V-2"], {"line-diameter": "0-8-mm"})
        names = {v["code"]: v["name"] for v in item["variants"]}
        # 'variantas' pilnai suskaldyta -> vardas generuojamas iš meta.
        self.assertIn("0,7 mm", names["V-1"])
        self.assertIn("7 m", names["V-1"])


class InferredContextTests(TestCase):
    """Ašys-inferuota kategorija: 'Uncategorized' offer'iai su
    rod/reel ašimis gauna profilį iš ašių, ne iš kategorijos."""

    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        self.supplier = Supplier.objects.create(
            code="shimano", name="Shimano", vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        self.product = Product.objects.create(
            sku="sh-I-1", name="Rod", is_active=True,
        )

    def _offer(self, eid, attrs):
        return Offer.objects.create(
            supplier=self.supplier, external_id=eid, sku=eid,
            name=eid, product=self.product, is_published=True,
            is_available=True, selling_price=Decimal("10.00"),
            category_raw="Uncategorized", attributes=attrs,
        )

    def test_rod_axes_infer_rods_profile(self):
        from apps.catalog.profiles import profile_for

        offer = self._offer("I-1", {"axes": {
            "length": "3.0m", "sections": "3", "casting_weight": "10-30g"}})
        self.assertEqual(profile_for(_offer_context(offer)).code, "rods")
        # 'length' suinferuotame rods kontekste -> rod-length-m option
        self._offer("I-2", {"axes": {
            "length": "3.6m", "sections": "3", "casting_weight": "10-30g"}})
        payload = build_catalog_payload()
        options = {v["code"]: v["options"]
                   for v in payload["items"][0]["variants"]}
        self.assertEqual(options["I-1"], {"rod-length-m": "3-m"})
        self.assertEqual(options["I-2"], {"rod-length-m": "3-6-m"})

    def test_reel_axes_infer_reels_profile(self):
        from apps.catalog.profiles import profile_for

        offer = self._offer("I-1", {"axes": {
            "reel_size": "4000", "gear_ratio": "5.1:1"}})
        self.assertEqual(profile_for(_offer_context(offer)).code, "reels")

    def test_no_false_inference(self):
        from apps.catalog.profiles import profile_for

        offer = self._offer("I-1", {"axes": {
            "size": "85mm", "color": "red"}})
        self.assertEqual(profile_for(_offer_context(offer)).code, "generic")


class NonGenericCompositeTests(TestCase):
    """A: kompozitinė reikšmė NE-generic ašyje – Shimano
    'color: 2740m0,15mm Aqua Green' -> line_length + line_diameter,
    liekana 'Aqua Green' lieka 'color' ašyje."""

    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        self.supplier = Supplier.objects.create(
            code="shimano", name="Shimano", vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        self.category = Category.objects.create(
            name="Braided lines", slug="braided-lines-ng"
        )
        self.product = Product.objects.create(
            sku="sh-PP-1", name="PowerPro Super 8 Slick", is_active=True,
            category=self.category,
        )

    def _offer(self, eid, attrs):
        return Offer.objects.create(
            supplier=self.supplier, external_id=eid, sku=eid,
            name=f"PowerPro {eid}", product=self.product,
            is_published=True, is_available=True,
            selling_price=Decimal("10.00"), attributes=attrs,
        )

    def test_composite_color_splits_and_keeps_leftover(self):
        self._offer("V-1", {"axes": {
            "color": "2740m0,15mm Aqua Green", "strength": "10kg"}})
        self._offer("V-2", {"axes": {
            "color": "2740m0,19mm Aqua Green", "strength": "15kg"}})
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["V-1"], {"line-diameter": "0-15-mm"})
        self.assertEqual(options["V-2"], {"line-diameter": "0-19-mm"})
        # 'color' liekana yra tik 'Aqua Green' – be '2740m0,15mm'.
        feature_map = {
            f["code"]: f["value_translations"]["en"] for f in item["features"]
        }
        self.assertEqual(feature_map["color"], "Aqua Green")
        self.assertEqual(feature_map["line-length"], "2740 m")
        vf = {
            v["code"]: {f["code"]: f["value_translations"]["en"]
                        for f in v["features"]}
            for v in item["variants"]
        }
        self.assertEqual(vf["V-1"].get("line-strength"), "10 kg")
        self.assertEqual(vf["V-2"].get("line-strength"), "15 kg")

    def test_plain_color_not_split(self):
        # 'Black/Grey' – produced tuščias -> gate nepraleidžia.
        self._offer("V-1", {"axes": {
            "color": "Black/Grey", "strength": "10kg"}})
        self._offer("V-2", {"axes": {
            "color": "Black/Green", "strength": "15kg"}})
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["V-1"], {"color": "black-grey"})
        self.assertEqual(options["V-2"], {"color": "black-green"})
        feature_codes = {f["code"] for f in item["features"]}
        self.assertNotIn("line-diameter", feature_codes)


class LeftoverRoutingTests(TestCase):
    """B: generic 'size' liekanų/neskaldytų reikšmių nukreipimas per
    profile.leftover_axis (lures->color, bait->flavour, kita->model)."""

    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        self.supplier = Supplier.objects.create(
            code="moss", name="MOSS", vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )

    def _product(self, category_name):
        category = Category.objects.create(
            name=category_name, slug=category_name.lower().replace(" ", "-")
        )
        return Product.objects.create(
            sku=f"moss-{category.slug}", name="Item", is_active=True,
            category=category,
        )

    def _offer(self, product, eid, name, size_raw="", attrs=None):
        return Offer.objects.create(
            supplier=self.supplier, external_id=eid, sku=eid, name=name,
            product=product, is_published=True, is_available=True,
            selling_price=Decimal("10.00"), size_raw=size_raw,
            attributes=attrs or {},
        )

    def test_lures_whole_size_goes_to_color(self):
        product = self._product("Lures")
        self._offer(product, "W-1", "Worm A", size_raw="PERCHY")
        self._offer(product, "W-2", "Worm B", size_raw="BN")
        payload = build_catalog_payload()
        options = {
            v["code"]: v["options"] for v in payload["items"][0]["variants"]
        }
        self.assertEqual(options["W-1"], {"color": "perchy"})
        self.assertEqual(options["W-2"], {"color": "bn"})

    def test_lures_size_word_stays_size(self):
        product = self._product("Lures")
        self._offer(product, "W-1", "Worm A", size_raw="M")
        self._offer(product, "W-2", "Worm B", size_raw="XL")
        payload = build_catalog_payload()
        options = {
            v["code"]: v["options"] for v in payload["items"][0]["variants"]
        }
        self.assertEqual(options["W-1"], {"size": "m"})
        self.assertEqual(options["W-2"], {"size": "xl"})

    def test_bait_whole_size_goes_to_flavour(self):
        product = self._product("Boilies")
        self._offer(product, "B-1", "Boilie A", size_raw="Corn-Ananas")
        self._offer(product, "B-2", "Boilie B", size_raw="Honey-Peach")
        payload = build_catalog_payload()
        options = {
            v["code"]: v["options"] for v in payload["items"][0]["variants"]
        }
        self.assertEqual(options["B-1"], {"flavour": "corn-ananas"})
        self.assertEqual(options["B-2"], {"flavour": "honey-peach"})

    def test_other_profile_non_size_leftover_to_model(self):
        product = self._product("Braided lines")
        self._offer(product, "L-1", "Line A", size_raw="0,10mm/PowerPro")
        self._offer(product, "L-2", "Line B", size_raw="0,12mm/PowerPro")
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["L-1"], {"line-diameter": "0-1-mm"})
        self.assertEqual(options["L-2"], {"line-diameter": "0-12-mm"})
        # 'PowerPro' – liekana be skaitmenų ir ne dydžio žodis -> 'model'
        # (vienoda visame produkte -> product feature, ne 'size').
        feature_map = {
            f["code"]: f["value_translations"]["en"] for f in item["features"]
        }
        self.assertEqual(feature_map.get("model"), "PowerPro")
        self.assertNotIn("size", feature_map)

    def test_digit_leftover_stays_size(self):
        product = self._product("Braided lines")
        self._offer(product, "L-1", "Line A", size_raw="0,10mm/PE4")
        self._offer(product, "L-2", "Line B", size_raw="0,12mm/PE8")
        payload = build_catalog_payload()
        item = payload["items"][0]
        # 'PE4'/'PE8' turi skaitmenis -> lieka 'size' -> variant features.
        vf = {
            v["code"]: {f["code"]: f["value_translations"]["en"]
                        for f in v["features"]}
            for v in item["variants"]
        }
        self.assertEqual(vf["L-1"].get("size"), "PE4")
        self.assertNotIn("model", vf["L-1"])


class SizeSemanticsTests(TestCase):
    """BZ-26: generic 'size' -> semantinė ašis pagal visą grupę."""

    setUp = CompositeAxisTests.setUp
    _product = CompositeAxisTests._product
    _offer = CompositeAxisTests._offer

    def _options(self):
        item = build_catalog_payload()["items"][0]
        return {v["code"]: v["options"] for v in item["variants"]}

    def test_hook_numbers_and_aught_sizes_are_one_axis(self):
        # Moss kabliukai: '2'/'1' size_raw + '1/0' hook-size ašis.
        product = self._product("Kabliukai spiningavimui")
        self._offer(product, "K-1", "Hook", size_raw="2")
        self._offer(product, "K-2", "Hook", size_raw="1")
        self._offer(product, "K-3", "Hook", attrs={"axes": {"hook-size": "1/0"}})
        self._offer(product, "K-4", "Hook", size_raw="#2/0")
        options = self._options()
        self.assertEqual(
            {k: list(v) for k, v in options.items()},
            {k: ["hook-size"] for k in ("K-1", "K-2", "K-3", "K-4")},
        )
        self.assertEqual(len({v["hook-size"] for v in options.values()}), 4)

    def test_hook_size_formats_unified(self):
        product = self._product("Hooks")
        self._offer(product, "H-1", "Hook", size_raw="Size 08")
        self._offer(product, "H-2", "Hook", attrs={"axes": {"hook-size": "#6"}})
        options = self._options()
        self.assertEqual(options["H-1"], {"hook-size": "8"})
        self.assertEqual(options["H-2"], {"hook-size": "6"})

    def test_shoe_sizes_become_shoe_size(self):
        product = self._product("Auliniai batai")
        self._offer(product, "B-1", "Boot", size_raw="41")
        self._offer(product, "B-2", "Boot", size_raw="42")
        self.assertEqual(list(self._options()["B-1"]), ["shoe-size"])

    def test_mixed_size_values_stay_generic(self):
        product = self._product("Apranga")
        self._offer(product, "A-1", "Set", size_raw="M")
        self._offer(product, "A-2", "Set", size_raw="42")
        self.assertEqual(list(self._options()["A-1"]), ["size"])

    def test_feeder_grams_become_weight(self):
        product = self._product("Šėryklėlės")
        self._offer(product, "F-1", "Feeder", size_raw="20g")
        self._offer(product, "F-2", "Feeder", size_raw="30g")
        self.assertEqual(list(self._options()["F-1"]), ["weight"])

    def test_non_profile_axis_used_when_profile_axes_collide(self):
        # lines profilyje line-strength nėra; diametras vienodas ->
        # anksčiau options = [], dabar line-strength selektorius.
        product = self._product("Pavadėliniai valai")
        self._offer(product, "P-1", "Leader", size_raw="0,30mm 10kg")
        self._offer(product, "P-2", "Leader", size_raw="0,30mm 12kg")
        self.assertEqual(list(self._options()["P-1"]), ["line-strength"])

    def test_trouser_waist_sizes_not_shoe_size(self):
        product = self._product("Kelnės")
        self._offer(product, "T-1", "Trousers", size_raw="40")
        self._offer(product, "T-2", "Trousers", size_raw="42")
        self.assertEqual(list(self._options()["T-1"]), ["size"])

    def test_same_hook_size_in_both_fields_merges(self):
        product = self._product("Karpiniai kabliukai")
        self._offer(product, "H-1", "Hook", size_raw="Size 08",
                    attrs={"axes": {"hook-size": "#8"}})
        self._offer(product, "H-2", "Hook", size_raw="Size 06",
                    attrs={"axes": {"hook-size": "#6"}})
        options = self._options()
        self.assertEqual(list(options["H-1"]), ["hook-size"])
        self.assertEqual(options["H-1"]["hook-size"], "8")

    def test_generic_size_leftover_not_fallback_option(self):
        product = self._product("Pintas valas")
        self._offer(product, "L-1", "Braid", size_raw="PE4")
        self._offer(product, "L-2", "Braid", size_raw="PE8")
        self.assertFalse(self._options()["L-1"])


class LineNameAxesTests(TestCase):
    """C: mm/m/lb iš offer+product pavadinimo -> lines ašys; pliki
    vienetai ('m') – tuščios reikšmės."""

    def setUp(self):
        Language.objects.create(code="en", name="English", is_base=True)
        self.supplier = Supplier.objects.create(
            code="korda", name="Korda", vat_rate=Decimal("0.21"),
            selling_price_includes_vat=True,
        )
        self.category = Category.objects.create(
            name="Braided lines", slug="braided-lines-c"
        )
        self.product = Product.objects.create(
            sku="korda-line", name="Line product", is_active=True,
            category=self.category,
        )

    def _offer(self, eid, name, attrs):
        return Offer.objects.create(
            supplier=self.supplier, external_id=eid, sku=eid, name=name,
            product=self.product, is_published=True, is_available=True,
            selling_price=Decimal("10.00"), attributes=attrs,
        )

    def test_apex_strength_length_from_name(self):
        self._offer(
            "APEXB50", "Korda Apex Braided Mainline 50lb 1200 m",
            {"axes": {"size": "m"}},
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        feature_map = {
            f["code"]: f["value_translations"]["en"] for f in item["features"]
        }
        # 'm' – plikas vienetas -> 'size' dingsta; mm/lb iš vardo.
        self.assertNotIn("size", feature_map)
        self.assertEqual(feature_map["line-strength"], "22,68 kg (50 lb)")
        self.assertEqual(feature_map["line-length"], "1200 m")

    def test_guru_pulse_diameter_from_name(self):
        self._offer(
            "GP901", "Guru Pulse 9 Braid (0.08mm) 150m",
            {"axes": {"variantas": "150m"}},
        )
        self._offer(
            "GP902", "Guru Pulse 9 Braid (0.10mm) 150m",
            {"axes": {"variantas": "150m"}},
        )
        self._offer(
            "GP903", "Guru Pulse 9 Braid (0.12mm) 150m",
            {"axes": {"variantas": "150m"}},
        )
        payload = build_catalog_payload()
        item = payload["items"][0]
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["GP901"], {"line-diameter": "0-08-mm"})
        self.assertEqual(options["GP902"], {"line-diameter": "0-1-mm"})
        self.assertEqual(options["GP903"], {"line-diameter": "0-12-mm"})
        names = {v["code"]: v["name"] for v in item["variants"]}
        # 'variantas: 150m' – ne kompozitinė -> lieka varianto vardas.
        self.assertEqual(names["GP901"], "150m")

    def test_existing_axis_wins_over_name(self):
        self._offer(
            "X-1", "Guru Pulse 9 Braid (0.08mm) 150m",
            {"axes": {"line_diameter": "0.30mm"}},
        )
        self._offer(
            "X-2", "Guru Pulse 9 Braid (0.10mm) 150m",
            {"axes": {"line_diameter": "0.35mm"}},
        )
        payload = build_catalog_payload()
        options = {
            v["code"]: v["options"] for v in payload["items"][0]["variants"]
        }
        # Esama ašis laimi prieš vardo ištraukimą.
        self.assertEqual(options["X-1"], {"line-diameter": "0-3-mm"})
        self.assertEqual(options["X-2"], {"line-diameter": "0-35-mm"})

    def test_clothing_4xl_keeps_apparel_size(self):
        category = Category.objects.create(name="Hoodies", slug="hoodies")
        product = Product.objects.create(
            sku="mv-tee", name="T-shirt", is_active=True, category=category,
        )
        for eid, size in (("T-1", "S"), ("T-2", "4XL"), ("T-3", "5XL")):
            Offer.objects.create(
                supplier=self.supplier, external_id=eid, sku=eid,
                name="T-shirt", product=product, is_published=True,
                is_available=True, selling_price=Decimal("10.00"),
                attributes={"axes": {"size": size}},
            )
        payload = build_catalog_payload()
        item = next(i for i in payload["items"] if i["code"] == "mv-tee")
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["T-2"], {"apparel-size": "4xl"})
        self.assertEqual(options["T-3"], {"apparel-size": "5xl"})

    def test_clothing_size_m_not_dropped(self):
        # 'M' (uppercase) yra dydis – tik plikas 'm' vienetas tuščias.
        category = Category.objects.create(name="Hoodies", slug="hoodies")
        product = Product.objects.create(
            sku="korda-hoodie", name="Hoodie", is_active=True,
            category=category,
        )
        for eid, size in (("H-1", "M"), ("H-2", "L")):
            Offer.objects.create(
                supplier=self.supplier, external_id=eid, sku=eid,
                name="Team Hoodie", product=product, is_published=True,
                is_available=True, selling_price=Decimal("10.00"),
                attributes={"axes": {"size": size}},
            )
        payload = build_catalog_payload()
        item = next(i for i in payload["items"] if i["code"] == "korda-hoodie")
        options = {v["code"]: v["options"] for v in item["variants"]}
        self.assertEqual(options["H-1"], {"apparel-size": "m"})
        self.assertEqual(options["H-2"], {"apparel-size": "l"})
