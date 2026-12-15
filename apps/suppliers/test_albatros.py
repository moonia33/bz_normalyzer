import io
from decimal import Decimal
from typing import ClassVar

from django.test import SimpleTestCase, TestCase
from openpyxl import Workbook

from apps.suppliers.adapters.albatros import (
    AlbatrosAdapter,
    badges_from_mark,
    detect_brand,
    normalize_code,
    split_color,
    split_size_token,
    split_variant_name,
)
from apps.suppliers.adapters.base import AdapterError
from apps.suppliers.models import ImageUrlCheck


class _Feed:
    config: ClassVar[dict] = {"manufacturer_groups": False, "dead_image_check": False}


class _DbFeed:
    config: ClassVar[dict] = {}


def _xlsx(rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


HEADER = [None, "Code", "Item", "be PVM, export", "SALE", "Q-ty", "Order", None, "FOTO"]


class AlbatrosAdapterTests(SimpleTestCase):
    def setUp(self):
        self.adapter = AlbatrosAdapter(_Feed())

    def _items(self, rows):
        return [self.adapter.normalize(r) for r in self.adapter.parse(_xlsx([HEADER, *rows]))]

    def test_parse_sections_prices_badges(self):
        items = self._items([
            ["Reel - Ritė"],
            ["", 143792, "TiCA Lustre LCAT3000  1+1bb", 10, -0.3, 3, None, "http://albatros.lt/public/1.jpg", "FOTO"],
            ["New 2027", "10005-100", "Savage Gear Revenge SG4", 20, None, 0],
            ["Bait / RAPALA"],
            ["", 143792.0, "TiCA Lustre LCAT3000 dup", 12, None, 1],
            ["", 555, "VOBLERIS RAPALA BXB-3 BGH", None, None, 2],
        ])
        by = {i.external_id: i for i in items}
        self.assertEqual(sorted(by), ["10005-100", "143792", "555"])
        a = self._items([["Reel - Ritė"], ["", 1, "TiCA X", 10, -0.3, 3, None, "http://x/1.jpg"]])[0]
        self.assertEqual(a.purchase_price, Decimal("7.00"))
        self.assertEqual(a.extra["rrp_price"], "15.00")
        self.assertEqual(a.discount_percent, 30)
        self.assertEqual(a.category_path, "Reel - Ritė")
        self.assertEqual(a.images, ["http://x/1.jpg"])
        for link in ("http://www.albatros.lt/public/pdf/52190.pdf", "https://x/4.jp",
                     "https://humminbird.johnsonoutdoors.com/us/shop/cables/eth-5pgl"):
            b = self._items([["Reel - Ritė"], ["", 2, "TiCA Y", 10, None, 3, None, link]])[0]
            self.assertEqual((b.images, b.extra.get("main_image_url", "")), ([], ""))
            self.assertEqual(b.extra["photo_group"], link)
        cdn = "https://media.purefishing.com/s/purefishing/1632528_MS"
        self.assertEqual(self._items([["Reel"], ["", 3, "TiCA Z", 10, None, 3, None, cdn]])[0].images, [cdn])
        self.assertEqual(a.badges, [])
        self.assertEqual(a.brand_name, "TiCA")
        new = by["10005-100"]
        self.assertEqual(new.badges, ["new-2027"])
        self.assertIsNone(new.discount_percent)
        self.assertEqual(new.purchase_price, Decimal("20.00"))
        self.assertEqual(new.stock, 0)
        self.assertFalse(new.is_available)
        # dubliuotas kodas – paskutinė eilutė
        self.assertEqual(by["143792"].name, "TiCA Lustre LCAT3000 dup")
        self.assertEqual(by["143792"].category_path, "Bait / RAPALA")
        self.assertIsNone(by["555"].purchase_price)
        self.assertEqual(by["555"].brand_name, "Rapala")

    def test_unrecognised_file_raises(self):
        with self.assertRaises(AdapterError):
            list(self.adapter.parse(_xlsx([["Code", "Item", "Price"], [1, "x", 2]])))

    def test_sale_out_of_range_raises(self):
        with self.assertRaises(AdapterError):
            self._items([["", 1, "X", 10, 0.3, 1]])

    def test_helpers(self):
        self.assertEqual(normalize_code(143792.0), "143792")
        self.assertEqual(normalize_code(" 10005-100 "), "10005-100")
        self.assertEqual(badges_from_mark("New 2027"), ["new-2027"])
        self.assertEqual(badges_from_mark(""), [])
        self.assertEqual(detect_brand("PL XLNT BIG FISH FEEDER"), "Prologic")
        self.assertEqual(detect_brand("SG 4D Line Thru Trout"), "Savage Gear")
        self.assertEqual(detect_brand("Tip part Crazy Fish Optimus"), "Crazy Fish")
        self.assertEqual(detect_brand("Lucky Craft LC FLAT"), "Lucky Craft")
        self.assertEqual(detect_brand("PROPELERIS MKP-2", "Minn Kota Accessories"), "Minn Kota")
        self.assertEqual(detect_brand("Unknown thing", "Reel - Ritė"), "")

    def test_bad_qty_raises(self):
        for qty in (None, "n/a"):
            with self.assertRaises(AdapterError):
                self._items([["", 1, "X", 10, None, qty]])

    def test_item_without_code_is_row_error(self):
        rows = list(self.adapter.parse(_xlsx([HEADER, ["", None, "No code", 10, None, 1]])))
        self.assertEqual(len(rows), 1)
        with self.assertRaises(AdapterError):
            self.adapter.normalize(rows[0])

    def test_negative_export_raises(self):
        with self.assertRaises(AdapterError):
            self._items([["", 1, "X", -5, None, 1]])

    def test_iter_items_skips_bad_rows_and_counts_errors(self):
        payload = _xlsx([
            HEADER,
            ["", 1, "Good A", 10, None, 1],
            ["", None, "No code", 10, None, 1],
            ["", 2, "Bad qty", 10, None, "n/a"],
            ["", 3, "Negative", -5, None, 1],
            ["", 4, "Good B", 10, None, 2],
        ])
        items = list(self.adapter.iter_items(payload))
        self.assertEqual([i.external_id for i in items], ["1", "4"])
        self.assertEqual(self.adapter.fetch_errors, 3)


class AlbatrosManufacturerGroupTests(TestCase):
    def setUp(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="dam", url="https://www.dam.de/products/effzett-spoon", language="en",
            series="DAM Effzett Spoon", codes=["65045", "65046"],
            images=["https://cdn/m1.jpg"],
            specs={"sections": [{"heading": "", "text": "", "rows": {
                "65045": {"name": "x", "Weight": "10g"}, "65046": {"Weight": "20g"}}}],
                "eans": {"65045": "5706301650456"}},
        )
        ManufacturerContent.objects.create(
            source="dam", url="https://www.sportfishtackle.de/de/artiklar/dam-spoon.html",
            language="de", series="DE", codes=["65045", "65046", "65047"],
        )

    def test_groups_by_manufacturer_page(self):
        rows = [
            ["New 2027", "65045", "DAM EFFZETT SPOON 10G", 2, None, 3, None, None, "https://s/f.jpg"],
            [None, "65046", "DAM EFFZETT SPOON 20G", 2, None, 0, None, None, None],
            [None, "65047", "DAM EFFZETT SPOON 30G", 2, None, 0, None, None, None],
            [None, "99999", "DAM OTHER", 2, None, 0, None, None, "https://s/o.jpg"],
        ]
        items = {i.external_id: i for i in AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Bait"], *rows]))}
        a, b, c, other = items["65045"], items["65046"], items["65047"], items["99999"]
        self.assertEqual(a.extra["product_group"], "dam:effzett-spoon")
        self.assertEqual(b.extra["product_group"], "dam:effzett-spoon")
        self.assertEqual(a.extra["base_name"], "DAM Effzett Spoon")
        self.assertEqual(a.attributes["axes"], {"Weight": "10g"})
        self.assertEqual(a.ean, "5706301650456")
        self.assertEqual(a.images, ["https://s/f.jpg", "https://cdn/m1.jpg"])
        self.assertEqual(b.extra["main_image_url"], "https://cdn/m1.jpg")
        self.assertEqual(c.extra["product_group"], "dam:dam-spoon")
        self.assertEqual(c.attributes, {})
        self.assertNotIn("product_group", other.extra)
        self.assertEqual(other.name, "DAM OTHER")
        self.assertEqual(other.images, ["https://s/o.jpg"])

    def test_rod_power_in_lb_is_testcurve(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="prologic", url="https://x/products/combat-classic-rod", language="en",
            codes=["70001", "70002"],
            specs={"sections": [{"heading": "", "text": "", "rows": {
                "70001": {"Rod Power": "3.50 lb", "Rod Length": "13' | 3.90m"},
                "70002": {"Rod Power": "Heavy"}}}]},
        )
        rows = [
            [None, "70001", "Prologic Combat-Classic 13Ft 3.5lb", 2, None, 1, None, None, None],
            [None, "70002", "Prologic Combat-Classic 12Ft", 2, None, 1, None, None, None],
        ]
        items = {i.external_id: i for i in AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Rod"], *rows]))}
        self.assertEqual(
            items["70001"].attributes["axes"], {"testcurve": "3.50 lb", "Rod Length": "13' | 3.90m"}
        )
        self.assertEqual(items["70002"].attributes["axes"], {"Rod Power": "Heavy"})

    def test_ean_shared_by_different_codes_is_dropped(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="dam", url="https://x/de/artiklar/dam-other.html", language="de",
            codes=["99999"], specs={"eans": {"99999": "5706301650456"}},
        )
        rows = [
            [None, "65045", "DAM EFFZETT SPOON 10G", 2, None, 3, None, None, None],
            [None, "99999", "DAM OTHER", 2, None, 0, None, None, None],
        ]
        items = list(AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Bait"], *rows])))
        self.assertEqual([i.ean for i in items], [None, None])

    def test_twins_without_axes_get_model_from_stock_name(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="savage-gear", url="https://x/de/artiklar/sg-exorus.html", language="de",
            codes=["1609503", "1609504"],
        )
        rows = [
            [None, "1609503", "Savage Gear Exorus 1000 7bb 5.2:1 210g", 2, None, 1, None, None, None],
            [None, "1609504", "Savage Gear Exorus 2500 7bb 5.2:1 260g", 2, None, 1, None, None, None],
        ]
        items = list(AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Reel"], *rows])))
        self.assertEqual([i.attributes["axes"] for i in items], [{"model": "1000 210g"}, {"model": "2500 260g"}])


class AlbatrosPhotoAndFixedGroupTests(SimpleTestCase):
    def _items(self, rows, config=None):
        class Feed:
            pass

        Feed.config = {"manufacturer_groups": False, "dead_image_check": False, **(config or {})}
        return {i.external_id: i for i in AlbatrosAdapter(Feed()).iter_items(_xlsx([HEADER, ["Line"], *rows]))}

    ROWS = (
        [None, "77637", "DAM Damyl Tectan Hyper 4Oz 1.200M 0.30mm", 2, None, 1, None, None, "https://s/t.jpg"],
        [None, "77638", "DAM Damyl Tectan Hyper 4Oz 860M 0.35mm", 2, None, 1, None, None, "https://s/t.jpg"],
        [None, "11111", "DAM Spoon 10g", 2, None, 1, None, None, "https://s/g.jpg"],
        [None, "22222", "DAM Feeder 20g", 2, None, 1, None, None, "https://s/g.jpg"],
    )

    def test_same_photo_brand_section_groups_with_name_prefix(self):
        items = self._items(self.ROWS)
        a, b = items["77637"], items["77638"]
        self.assertEqual(a.extra["product_group"], b.extra["product_group"])
        self.assertTrue(a.extra["product_group"].startswith("dam:photo:"))
        self.assertEqual(a.extra["base_name"], "DAM Damyl Tectan Hyper 4Oz")
        self.assertEqual(a.attributes["axes"], {"model": "1.200M 0.30mm"})
        self.assertEqual(b.attributes["axes"], {"model": "860M 0.35mm"})

    def test_generic_photo_with_only_brand_in_common_is_not_grouped(self):
        items = self._items(self.ROWS)
        self.assertNotIn("product_group", items["11111"].extra)
        self.assertNotIn("product_group", items["22222"].extra)

    def test_same_photo_in_other_section_is_other_group(self):
        rows = [
            *self.ROWS[:2],
            ["Reels"],
            [None, "77639", "DAM Damyl Tectan Hyper 4Oz 500M 0.30mm", 2, None, 1, None, None, "https://s/t.jpg"],
            [None, "77640", "DAM Damyl Tectan Hyper 4Oz 600M 0.35mm", 2, None, 1, None, None, "https://s/t.jpg"],
        ]
        items = self._items(rows)
        self.assertNotEqual(items["77637"].extra["product_group"], items["77639"].extra["product_group"])
        self.assertEqual(items["77639"].extra["product_group"], items["77640"].extra["product_group"])

    def test_photo_groups_can_be_disabled(self):
        items = self._items(self.ROWS, {"photo_groups": False})
        self.assertNotIn("product_group", items["77637"].extra)

    def test_fixed_groups_override(self):
        items = self._items(
            self.ROWS,
            {"fixed_groups": {"77637": "ps:42", "11111": {"group": "ps:42", "base_name": "PS name"}}},
        )
        self.assertEqual(items["77637"].extra["product_group"], "ps:42")
        self.assertEqual(items["11111"].extra["product_group"], "ps:42")
        self.assertEqual(items["11111"].extra["base_name"], "PS name")
        self.assertTrue(items["77638"].extra["product_group"].startswith("dam:photo:"))
        self.assertTrue(items["77637"].extra["strict_group"])
        self.assertTrue(items["77638"].extra["strict_group"])


class AlbatrosRetailFallbackTests(TestCase):
    def test_zuklys_adds_images_and_specs_without_group(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="zuklys", url="https://zuklys.lt/49-40-lt.html", language="lt",
            series="Guminukai Crazy Fish NIMBLE", codes=["49-40-30D-6"],
            images=["https://zuklys.lt/image/cache/catalog/n-800x800.jpg"],
            specs={"sections": [{"heading": "", "text": "", "rows": {"49-40-30D-6": {"Spalva": "30d"}}}]},
        )
        rows = [[None, "49-40-30d-6", "Crazy Fish Nimble 1.6\" 1g 49-40-30d-6", 2, None, 1, None, None, None]]
        (item,) = AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Soft"], *rows]))
        self.assertNotIn("product_group", item.extra)
        self.assertEqual(item.attributes, {"specs": {"Spalva": "30d"}})
        self.assertEqual(item.extra["main_image_url"], "https://zuklys.lt/image/cache/catalog/n-800x800.jpg")
        self.assertEqual(item.extra["retail_url"], "https://zuklys.lt/49-40-lt.html")

    def test_nemus_preferred_over_zuklys(self):
        from apps.suppliers.models import ManufacturerContent

        for source, url in (("zuklys", "https://zuklys.lt/j-lt.html"), ("nemus", "https://nemus.lt/j")):
            ManufacturerContent.objects.create(
                source=source, url=url, language="lt", series="Jobe", codes=["244823001-S"],
                images=[f"{url}.jpg"],
            )
        rows = [[None, "244823001-S", "Jobe 4 Buckle Life Vest S", 2, None, 1, None, None, None]]
        (item,) = AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Vests"], *rows]))
        self.assertEqual(item.extra["retail_url"], "https://nemus.lt/j")
        self.assertEqual(item.images, ["https://nemus.lt/j.jpg"])

    def test_retail_with_images_preferred(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="nemus", url="https://nemus.lt/j", language="lt", series="Jobe", codes=["244823001-S"]
        )
        ManufacturerContent.objects.create(
            source="zuklys", url="https://zuklys.lt/j-lt.html", language="lt", series="Jobe",
            codes=["244823001-S"], images=["https://zuklys.lt/j.jpg"],
        )
        rows = [[None, "244823001-S", "Jobe 4 Buckle Life Vest S", 2, None, 1, None, None, None]]
        (item,) = AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Vests"], *rows]))
        self.assertEqual(item.images, ["https://zuklys.lt/j.jpg"])


    def test_stroft_code_image_over_page_without_images(self):
        from apps.suppliers.models import ManufacturerContent

        ManufacturerContent.objects.create(
            source="nemus", url="https://nemus.lt/s", language="lt", series="Stroft", codes=["9628Y"]
        )
        ManufacturerContent.objects.create(
            source="stroft-shop", url="https://shop.stroft.de/produkt/color/", language="de",
            series="STROFT Color", codes=["9628Y", "9628B"],
            specs={"code_images": {"9628Y": "https://shop.stroft.de/9628Y.jpg", "9628B": "https://shop.stroft.de/9628B.jpg"}},
        )
        rows = [[None, "9628Y", "STROFT Color Fluo.Yellow 1000m 0.28mm", 23.14, None, 92, None, None, None]]
        (item,) = AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Mono Line - Valas"], *rows]))
        self.assertNotIn("product_group", item.extra)
        self.assertEqual(item.images, ["https://shop.stroft.de/9628Y.jpg"])
        self.assertEqual(item.extra["main_image_url"], "https://shop.stroft.de/9628Y.jpg")
        self.assertEqual(item.extra["retail_url"], "https://shop.stroft.de/produkt/color/")

def _nemus(code, name, price="121.00", in_stock=True, url=None, images=None, brand="Jobe"):
    from apps.suppliers.models import ManufacturerContent

    return ManufacturerContent.objects.create(
        source="nemus", url=url or f"https://nemus.lt/{code.lower()}", language="lt", series=name,
        codes=[code], images=images or [],
        specs={"offer": {"price": price, "in_stock": in_stock, "brand": brand}},
    )


class AlbatrosNemusTests(TestCase):
    def _items(self, rows=()):
        return {i.external_id: i for i in AlbatrosAdapter(_DbFeed()).iter_items(_xlsx([HEADER, ["Vests"], *rows]))}

    def test_nemus_only_item_price_cost_stock(self):
        _nemus("710313-1", "DAVIKLIS HUMMINBIRD XI 14 HW", images=["https://nemus.lt/a.webp"])
        _nemus("710282-1", "DAVIKLIS HUMMINBIRD XM 9", price="60.50", in_stock=False)
        items = self._items()
        a, b = items["710313-1"], items["710282-1"]
        self.assertEqual((a.extra["rrp_price"], a.purchase_price, a.stock), ("100.00", Decimal("80.00"), 19))
        self.assertEqual(a.brand_name, "Humminbird")
        self.assertEqual(a.extra["main_image_url"], "https://nemus.lt/a.webp")
        self.assertEqual((b.extra["rrp_price"], b.stock, b.is_available), ("50.00", 0, False))

    def test_nemus_only_brand_alias_from_offer(self):
        _nemus("M-1", "ELEKTRINIS VARIKLIS ENDURA C2 30", brand="Minnkota")
        _nemus("R-1", "AKUMULIATORIUS 12V 100AH", brand="Rebelcell")
        items = self._items()
        self.assertEqual((items["M-1"].brand_name, items["R-1"].brand_name), ("Minn Kota", "RebelCell"))

    def test_stock_code_category_from_nemus(self):
        c = _nemus("A-1", "Jobe A", price="12.10")
        c.specs = {**c.specs, "category": "Vandens pramogos > Liemenės > Vyriškos liemenės"}
        c.save()
        _nemus("B-1", "Jobe B", price="12.10")
        rows = [
            [None, "A-1", "Jobe A", 2, None, 10, None, None, None],
            [None, "B-1", "Jobe B", 2, None, 10, None, None, None],
        ]
        items = self._items(rows)
        self.assertEqual(items["A-1"].category_path, "Vandens pramogos > Liemenės > Vyriškos liemenės")
        self.assertEqual(items["A-1"].extra["category_raw"], "Vests")
        self.assertEqual(items["B-1"].category_path, "Vests")

    def test_nemus_without_price_is_skipped(self):
        _nemus("X-1", "Jobe X", price="")
        self.assertEqual(self._items(), {})

    def test_stock_code_cost_from_albatros_price_lower(self):
        _nemus("A-1", "Jobe A", price="12.10")  # 10,00 be PVM < 15,00
        _nemus("A-2", "Jobe B", price="15.73")  # 13,00 be PVM
        _nemus("A-3", "Jobe C", price="242.00")  # 200 – brangiau, Albatros lieka
        rows = [
            [None, code, f"Jobe {code}", 10, -0.3, 4, None, None, None] for code in ("A-1", "A-2", "A-3")
        ]
        items = self._items(rows)
        a1, a2, a3 = items["A-1"], items["A-2"], items["A-3"]
        self.assertEqual((a1.purchase_price, a1.extra["rrp_price"], a1.discount_percent), (Decimal("7.00"), "10.00", None))
        self.assertEqual((a2.extra["rrp_price"], a2.discount_percent), ("13.00", 19))
        self.assertEqual((a3.extra["rrp_price"], a3.discount_percent, a3.stock), ("15.00", 30, 4))
        self.assertEqual(a1.stock, 4)

    def test_stock_code_without_export_uses_nemus(self):
        _nemus("A-1", "Jobe A")
        (item,) = self._items([[None, "A-1", "Jobe A", None, -0.3, 2, None, None, None]]).values()
        self.assertEqual((item.extra["rrp_price"], item.purchase_price), ("100.00", Decimal("80.00")))
        self.assertIsNone(item.discount_percent)

    def test_stock_code_with_zero_export_uses_nemus(self):
        _nemus("A-1", "Jobe A")
        (item,) = self._items([[None, "A-1", "Jobe A", 0, None, 2, None, None, None]]).values()
        self.assertEqual((item.extra["rrp_price"], item.purchase_price, item.stock), ("100.00", Decimal("80.00"), 2))

    def test_bad_stock_row_is_not_replaced_by_nemus(self):
        _nemus("A-1", "Jobe A")
        adapter = AlbatrosAdapter(_DbFeed())
        items = list(adapter.iter_items(_xlsx([HEADER, ["Vests"], [None, "A-1", "Jobe A", 10, None, "x", None, None, None]])))
        self.assertEqual((items, adapter.fetch_errors), ([], 1))

    def test_sizes_after_last_comma_grouped(self):
        name = "BRABUS x JOBE „Shadow Fragment“ plūdrumo liemenė moterims"
        for size in ("L", "M"):
            _nemus(f"24482-{size}", f"{name}, {size}")
        _nemus("1-1", "JOBE Cypris neskęstantys akiniai, juoda spalva")
        _nemus("2-2", "JOBE kitas, juoda spalva")
        items = self._items([[None, "24482-L", "Jobe Shadow L", 10, None, 1, None, None, None]])
        l, m = items["24482-L"], items["24482-M"]
        self.assertEqual(l.extra["product_group"], m.extra["product_group"])
        self.assertEqual(m.extra["base_name"], name)
        self.assertEqual((l.attributes["axes"], m.attributes["axes"]), ({"size": "L"}, {"size": "M"}))
        self.assertNotIn("product_group", items["1-1"].extra)
        self.assertNotIn("product_group", items["2-2"].extra)

    def test_same_value_codes_are_not_grouped(self):
        for code, value in (("H-1", "L"), ("H-2", "l"), ("H-3", "M"), ("H-4", "XL")):
            _nemus(code, f"JOBE šalmas, {value}")
        items = self._items()
        self.assertNotIn("product_group", items["H-1"].extra)
        self.assertNotIn("product_group", items["H-2"].extra)
        self.assertEqual(items["H-3"].extra["product_group"], items["H-4"].extra["product_group"])

    def test_colors_are_not_grouped(self):
        _nemus("C-1", "BORIKA laikiklis, juodas")
        _nemus("C-2", "BORIKA laikiklis, pilkas")
        _nemus("C-3", "BORIKA lizdas, juodas / pilkas")
        items = self._items()
        for code in ("C-1", "C-2", "C-3"):
            self.assertNotIn("product_group", items[code].extra)
            self.assertNotIn("axes", items[code].attributes or {})

    def test_color_with_size_color_stays_in_name(self):
        for code, value in (("E-S", "smaragdinė spalva S"), ("E-M", "smaragdinė spalva M"), ("B-S", "juoda S")):
            _nemus(code, f"JOBE liemenė, {value}")
        items = self._items()
        s, m, b = items["E-S"], items["E-M"], items["B-S"]
        self.assertEqual(s.extra["product_group"], m.extra["product_group"])
        self.assertNotEqual(s.extra["product_group"], b.extra["product_group"])
        self.assertEqual(s.extra["base_name"], "JOBE liemenė, smaragdinė spalva")
        self.assertEqual((s.attributes["axes"], b.attributes["axes"]), ({"size": "S"}, {"size": "S"}))

    def test_single_size_is_product_with_one_variant(self):
        _nemus("X-1", "JOBE Base šalmas, XL")
        item = self._items()["X-1"]
        self.assertTrue(item.extra["product_group"].startswith("nemus:"))
        self.assertEqual((item.extra["base_name"], item.attributes["axes"]), ("JOBE Base šalmas", {"size": "XL"}))

    def test_same_base_other_brand_is_other_group(self):
        _nemus("J-L", "Šalmas, L", brand="Jobe")
        _nemus("H-L", "Šalmas, L", brand="Hertz")
        items = self._items()
        self.assertNotEqual(items["J-L"].extra["product_group"], items["H-L"].extra["product_group"])

    def test_nemus_only_brand_with_registered_sign(self):
        _nemus("RAM-1", "RAM® C dydžio rankena, trumpa", brand="")
        self.assertEqual(self._items()["RAM-1"].brand_name, "RAM Mounts")

    def test_single_word_size_is_grouped(self):
        _nemus("W-1", "JOBE pirštinės, dydis mažas")
        _nemus("W-2", "JOBE kepurė, Small")
        items = self._items()
        self.assertEqual(items["W-1"].attributes["axes"], {"size": "dydis mažas"})
        self.assertEqual(items["W-2"].attributes["axes"], {"size": "Small"})

    def test_single_non_size_value_is_not_grouped(self):
        _nemus("Z-1", "JOBE liemenė, pripučiama")
        item = self._items()["Z-1"]
        self.assertNotIn("product_group", item.extra)
        self.assertNotIn("axes", item.attributes or {})

    def test_split_color(self):
        self.assertEqual(split_color("smaragdinė spalva S"), ("smaragdinė spalva", "S"))
        self.assertEqual(split_color("juodas / pilkas"), ("juodas / pilkas", ""))
        self.assertEqual(split_color("Tamsiai Mėlyni"), ("Tamsiai Mėlyni", ""))
        self.assertEqual(split_color("dydis XL"), ("", "dydis XL"))
        self.assertEqual(split_color("3 asmenims"), ("", "3 asmenims"))
        self.assertEqual(split_color("juodas / aliuminis"), ("juodas", "aliuminis"))
        self.assertEqual(split_color("žalios citrinos spalva 116cm"), ("žalios citrinos spalva", "116cm"))
        self.assertEqual(split_color("S juodos spalvos"), ("juodos spalvos", "S"))
        self.assertEqual(split_color("žydra"), ("žydra", ""))
        self.assertEqual(split_color("TURQUOISE spalva XL"), ("TURQUOISE spalva", "XL"))
        self.assertEqual(split_color("ONE SIZE juodos spalvos"), ("juodos spalvos", "ONE SIZE"))

    def test_split_variant_name(self):
        self.assertEqual(split_variant_name("Jobe liemenė, dydis 10"), ("Jobe liemenė", "dydis 10"))
        self.assertEqual(split_variant_name("DAVIKLIS XI 14 HW"), ("DAVIKLIS XI 14 HW", ""))
        self.assertEqual(split_variant_name(", L"), (", L", ""))
        self.assertEqual(split_variant_name("batai, mėlyni, dydis 9,5 - 43"), ("batai, mėlyni", "dydis 9,5 - 43"))


class AlbatrosSizeGroupAndDeadImageTests(TestCase):
    def _items(self, rows, section="Jacket - Striukė"):
        class Feed:
            config: ClassVar[dict] = {"manufacturer_groups": False, "nemus_catalog": False}

        rows = [[None, code, name, 50, None, 1, None, None, photo] for code, name, photo in rows]
        return {i.external_id: i for i in AlbatrosAdapter(Feed()).iter_items(_xlsx([HEADER, [section], *rows]))}

    def test_split_size_token(self):
        self.assertEqual(
            split_size_token("SG Super Light Jacket XL Castlerock Grey"),
            ("SG Super Light Jacket Castlerock Grey", "XL"),
        )
        self.assertEqual(split_size_token("Fox Collection LW Jogger - B/O - L"), ("Fox Collection LW Jogger - B/O", "L"))
        self.assertEqual(
            split_size_token("SIE Kenai Neoprene 4mm Chest Boot Foot 40/41", numeric=True),
            ("SIE Kenai Neoprene 4mm Chest Boot Foot", "40/41"),
        )
        self.assertEqual(split_size_token("FOX Khaki V2 Boot UK 10/EU 44", numeric=True), ("FOX Khaki V2 Boot", "44"))
        self.assertEqual(split_size_token("FOX Explorer Trainer V2 - Sz 9 / 43", numeric=True), ("FOX Explorer Trainer V2", "43"))
        self.assertEqual(split_size_token("JOBE H2O batai dydis 11 - 44,5", numeric=True), ("JOBE H2O batai", "44.5"))
        self.assertEqual(split_size_token("FOX Collection Hybrid Jacket G/B 3 XL"), ("FOX Collection Hybrid Jacket G/B", "3XL"))
        self.assertEqual(split_size_token("FOX Rage Power Grip Gloves L NTL012"), ("FOX Rage Power Grip Gloves", "L"))
        self.assertEqual(split_size_token("FOX Womens Leggings L 16-18"), ("FOX Womens Leggings", "L 16-18"))
        self.assertEqual(split_size_token("Rapala Cap RLEDH - 5-LED - 48 lumens - 40 hours"), ("Rapala Cap RLEDH - 5-LED - 48 lumens - 40 hours", ""))
        self.assertEqual(split_size_token("SG Simply Savage Tee"), ("SG Simply Savage Tee", ""))

    def test_apparel_sizes_grouped_color_stays(self):
        items = self._items([
            ("64518", "SG Super Light Jacket S Castlerock Grey", "https://s/j1.jpg"),
            ("64521", "SG Super Light Jacket XL Castlerock Grey", "https://s/j2.jpg"),
            ("64600", "SG Super Light Jacket XL Black", "https://s/b.jpg"),
        ])
        a, b, c = items["64518"], items["64521"], items["64600"]
        self.assertEqual(a.extra["product_group"], b.extra["product_group"])
        self.assertEqual(a.extra["base_name"], "SG Super Light Jacket Castlerock Grey")
        self.assertEqual((a.attributes["axes"], b.attributes["axes"]), ({"size": "S"}, {"size": "XL"}))
        self.assertNotEqual(c.extra["product_group"], a.extra["product_group"])
        self.assertTrue(a.extra["strict_group"])

    def test_single_size_is_one_variant_product(self):
        item = self._items([("1", "SG All Weather Glove L Black", "https://s/g.jpg")], "Gloves - Pirštinės")["1"]
        self.assertEqual((item.extra["base_name"], item.attributes["axes"]), ("SG All Weather Glove Black", {"size": "L"}))

    def test_lure_sizes_not_grouped(self):
        items = self._items([
            ("1", "Savage 3D Sticklebait Pencil 7.5cm 17g S Fluo Orange", "https://s/1.jpg"),
            ("2", "Savage 3D Sticklebait Pencil 7.5cm 17g F Fluo Orange", "https://s/2.jpg"),
        ], "Bait / Wobbler")
        self.assertNotIn("product_group", items["1"].extra)

    def test_dead_image_dropped(self):
        ImageUrlCheck.objects.create(url="https://s/dead.jpg", ok=False, status_code=404)
        items = self._items([
            ("1", "SG Tee S", "https://s/dead.jpg"),
            ("2", "SG Cap M", "https://s/ok.jpg"),
        ], "T-shirt - Marškinėliai")
        self.assertEqual(items["1"].images, [])
        self.assertNotIn("main_image_url", items["1"].extra)
        self.assertEqual(items["2"].images, ["https://s/ok.jpg"])


class AlbatrosArticleGroupTests(SimpleTestCase):
    SECTION = "Vandens pramogos > Hidrokostiumai > Moteriški hidrokostiumai"

    def _item(self, code, name, group="", base="", axes=None):
        from apps.ingestion.dto import NormalizedItem

        extra = {"category_raw": self.SECTION}
        if group:
            extra["product_group"] = group
        if base:
            extra["base_name"] = base
        return NormalizedItem(
            external_id=code, name=name, brand_name="Jobe", extra=extra, attributes={"axes": axes} if axes else {}
        )

    def test_size_letter_inside_word_not_stripped(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [self._item("303999001-S", "Jobe Progress", base="Jobe Progress")]
        apply_article_groups(items)
        self.assertEqual(items[0].extra["base_name"], "Jobe Progress")

    def test_size_inside_name_stripped(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [
            self._item("303999002-128", "Jobe Boston 128 Teal", base="Jobe Boston 128 Teal"),
            self._item("303999002-140", "Jobe Boston 140 Teal", base="Jobe Boston 140 Teal"),
        ]
        apply_article_groups(items)
        self.assertEqual({i.extra["base_name"] for i in items}, {"Jobe Boston Teal"})

    def test_refined_category_path_counts_as_apparel(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [self._item("303999003-S", "Jobe Perth S"), self._item("303999003-M", "Jobe Perth M")]
        for item in items:
            item.extra["category_raw"] = "JOBE"
            item.category_path = "Vandens pramogos > Hidrokostiumai"
        apply_article_groups(items)
        self.assertEqual({i.extra["product_group"] for i in items}, {"jobe:article:303999003"})

    def test_sizes_of_one_article_join_ps_group(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [
            self._item("244823001-S", "Liemenė S", group="ps:36180", base="Liemenė Jobe 4 Buckle"),
            self._item("244823001-M", "Liemenė M", group="nemus:x", base="Jobe liemenė"),
            self._item("244823001-3XL", "Liemenė 3XL", group="nemus:x", base="Jobe liemenė"),
            self._item("244823002-M", "Kita spalva M", group="nemus:x", base="Jobe liemenė"),
        ]
        apply_article_groups(items)
        by = {i.external_id: i for i in items}
        for code in ("244823001-S", "244823001-M", "244823001-3XL"):
            self.assertEqual(by[code].extra["product_group"], "ps:36180")
            self.assertEqual(by[code].extra["base_name"], "Liemenė Jobe 4 Buckle")
        self.assertEqual(by["244823001-3XL"].attributes["axes"], {"size": "3XL"})
        self.assertEqual(by["244823002-M"].extra["product_group"], "jobe:article:244823002")

    def test_split_groups_merge_and_model_axis_replaced(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [
            self._item("303522007-L", "Sofia L", group="jobe:photo:1", axes={"model": "S"}),
            self._item("303522007-S", "Sofia S", group="jobe:photo:1", axes={"model": "L"}),
            self._item("303522007-M", "Sofia M", group="nemus:sofia", base="Jobe hidrokostiumas Sofia"),
            self._item("303521010-164", "Boston 164cm", base="Jobe Boston Teal 164cm"),
            self._item("303521010-152", "Boston 152", group="ps:1", base="Vaikiškas Jobe Boston", axes=None),
            self._item("303522004-LT", "Yukon LT"),
            self._item("412400-1", "Ne artikulas"),
            self._item("303999001-PCS.", "Ne dydis"),
        ]
        apply_article_groups(items)
        by = {i.external_id: i for i in items}
        self.assertEqual(
            {by[c].extra["product_group"] for c in ("303522007-L", "303522007-S", "303522007-M")},
            {"jobe:article:303522007"},
        )
        self.assertEqual(by["303522007-S"].attributes["axes"], {"size": "S"})
        self.assertEqual(by["303522007-L"].extra["base_name"], "Jobe hidrokostiumas Sofia")
        self.assertEqual(by["303521010-164"].extra["product_group"], "ps:1")
        self.assertEqual(by["303521010-164"].extra["base_name"], "Vaikiškas Jobe Boston")
        self.assertEqual(by["303522004-LT"].attributes["axes"], {"size": "LT"})
        self.assertNotIn("product_group", by["412400-1"].extra)
        self.assertNotIn("product_group", by["303999001-PCS."].extra)

    def test_size_stripped_from_base_and_non_apparel_member_joined(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [
            self._item("303521011-128", "Boston 128cm", base="Jobe Boston Teal 128cm"),
            self._item("303521011-140", "Boston 140cm"),
        ]
        items[0].extra["category_raw"] = items[1].extra["category_raw"] = "JOBE Wetsuits"
        items[1].brand_name = ""
        apply_article_groups(items)
        self.assertEqual({i.extra["base_name"] for i in items}, {"Jobe Boston Teal"})
        self.assertEqual({i.extra["product_group"] for i in items}, {"jobe:article:303521011"})
        self.assertEqual(items[1].brand_name, "Jobe")

    def test_weight_class_sizes(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [self._item("244823010-10/15KG", "Vest"), self._item("244823010-90+KG", "Vest")]
        apply_article_groups(items)
        self.assertEqual([i.attributes["axes"]["size"] for i in items], ["10/15KG", "90+KG"])

    def test_whole_article_in_own_group_kept(self):
        from apps.suppliers.adapters.albatros import apply_article_groups

        items = [
            self._item("303522001-L", "Sofia L", group="jobe:size:abc", base="Sofia"),
            self._item("303522001-M", "Sofia M", group="jobe:size:abc", base="Sofia"),
        ]
        apply_article_groups(items)
        self.assertEqual({i.extra["product_group"] for i in items}, {"jobe:size:abc"})


def _raw_xlsx(product_rows) -> bytes:
    rows = [[None] * 7, ["Reel - Ritė", None, None, None, None, None, None]]
    rows += [["", i, f"Filler {i}", 1.0, 0, None, None] for i in range(900000, 900025)]
    return _xlsx(rows + list(product_rows))


class AlbatrosRawStockTests(SimpleTestCase):
    def setUp(self):
        self.adapter = AlbatrosAdapter(_Feed())

    def _raw(self, product_rows, previous=None):
        self.adapter._previous_rows = lambda: previous or {}
        return {r["code"]: r for r in self.adapter.parse(_raw_xlsx(product_rows))}

    def test_raw_stock_updates_known_and_creates_only_in_stock_new(self):
        previous = {
            "143792": {"code": "143792", "name": "TiCA Lustre", "section": "Reel - Ritė", "mark": "New 2027",
                       "export": "10", "sale": "-0.3", "qty": "3", "photo": "http://x/1.jpg"},
        }
        rows = self._raw([
            ["", 143792, "TICA LUSTRE RAW", 11.5, 0, None, None],
            ["", "10005-100", "Daiwa Ninja", 36.2, 4, None, None],
        ], previous)
        known = self.adapter.normalize(rows["143792"])
        self.assertEqual((known.name, known.stock, known.badges), ("TiCA Lustre", 0, ["new-2027"]))
        self.assertEqual(known.discount_percent, 30)
        self.assertEqual(known.extra["rrp_price"], "15.00")  # kaina iš ankstesnio Stock
        self.assertEqual(known.images, ["http://x/1.jpg"])
        new = self.adapter.normalize(rows["10005-100"])
        self.assertEqual((new.stock, new.discount_percent, new.category_path), (4, None, "Reel - Ritė"))
        self.assertNotIn("900001", rows)  # naujas kodas su 0 nekuriamas

    def test_unrecognised_headerless_file_still_raises(self):
        with self.assertRaises(AdapterError):
            list(self.adapter.parse(_xlsx([["x"], ["", "a", 1]])))


class AlbatrosRawStockDbTests(TestCase):
    def setUp(self):
        from apps.suppliers.models import Supplier, SupplierFeed

        self.supplier = Supplier.objects.create(code="albatros", name="Albatros")
        self.feed = SupplierFeed.objects.create(
            supplier=self.supplier, name="Stock", kind="excel_upload",
            config={"manufacturer_groups": False, "nemus_catalog": True, "dead_image_check": False, "photo_groups": False},
        )

    def _job(self, *payloads, status="success"):
        from apps.ingestion.models import ImportJob, RawItem

        job = ImportJob.objects.create(supplier=self.supplier, feed=self.feed, status=status)
        for payload in payloads:
            RawItem.objects.create(job=job, supplier=self.supplier, external_id=payload["code"], payload=payload)

    def test_previous_rows_latest_per_code_across_jobs(self):
        row = {"name": "X", "section": "S", "mark": "", "export": "1", "sale": "-0.2", "qty": "1", "photo": ""}
        self._job({**row, "code": "A-1", "name": "Old A"}, {**row, "code": "B-1"})
        self._job({**row, "code": "A-1", "name": "New A"})
        self._job({**row, "code": "A-1", "name": "Failed A"}, status="failed")
        self._job({"code": "N-1", "source": "nemus"})
        self._job({"code": "B-1", "source": "nemus"})
        previous = AlbatrosAdapter(self.feed)._previous_rows()
        self.assertEqual(set(previous), {"A-1", "B-1"})
        self.assertEqual(previous["A-1"]["name"], "New A")
        self.assertEqual(previous["B-1"]["sale"], "-0.2")

    def test_raw_zero_code_not_filled_from_nemus(self):
        _nemus("710313-1", "DAVIKLIS HUMMINBIRD XI 14 HW")
        _nemus("710282-1", "DAVIKLIS HUMMINBIRD XM 9")
        adapter = AlbatrosAdapter(self.feed)
        items = {i.external_id: i for i in adapter.iter_items(_raw_xlsx([["", "710313-1", "Daviklis", 100.0, 0]]))}
        self.assertNotIn("710313-1", items)
        self.assertEqual(items["710282-1"].stock, 19)
        self.assertEqual(adapter.fetch_errors, 0)

    def test_raw_row_without_code_is_error(self):
        adapter = AlbatrosAdapter(self.feed)
        list(adapter.iter_items(_raw_xlsx([["", None, "Prekė be kodo", 5.0, 3]])))
        self.assertEqual(adapter.fetch_errors, 1)

    def test_raw_unknown_code_without_qty_is_error(self):
        adapter = AlbatrosAdapter(self.feed)
        list(adapter.iter_items(_raw_xlsx([["", "Q-1", "Prekė", 5.0, None]])))
        self.assertEqual(adapter.fetch_errors, 1)

    def test_raw_text_qty_parsed_as_number(self):
        _nemus("T-1", "Prekė")
        adapter = AlbatrosAdapter(self.feed)
        items = {i.external_id: i for i in adapter.iter_items(_raw_xlsx([
            ["", "T-1", "Prekė", 5.0, "3"], ["", "T-0", "Prekė 0", 5.0, "0"],
        ]))}
        self.assertEqual((items["T-1"].stock, Decimal(items["T-1"].extra["export_price"])), (3, Decimal(5)))
        self.assertNotIn("T-0", items)
        self.assertEqual(adapter.fetch_errors, 0)

    def test_raw_new_code_without_image_dropped_unless_nemus(self):
        _nemus("710313-1", "DAVIKLIS HUMMINBIRD XI 14 HW")
        adapter = AlbatrosAdapter(self.feed)
        items = {i.external_id: i for i in adapter.iter_items(_raw_xlsx([
            ["", "710313-1", "Daviklis", 100.0, 2], ["", "NOIMG-1", "Be foto", 5.0, 3],
        ]))}
        self.assertNotIn("NOIMG-1", items)
        self.assertEqual(items["710313-1"].stock, 2)
        self.assertEqual(Decimal(items["710313-1"].extra["export_price"]), Decimal(100))

    def test_raw_new_code_existing_offer_kept_without_image(self):
        from apps.ingestion.models import Offer

        Offer.objects.create(supplier=self.supplier, external_id="OLD-1", name="Sena", stock=5)
        adapter = AlbatrosAdapter(self.feed)
        items = {i.external_id: i for i in adapter.iter_items(_raw_xlsx([["", "OLD-1", "Sena", 5.0, 3]]))}
        self.assertEqual(items["OLD-1"].stock, 3)

    def _raw_new(self, adapter, code, images):
        item = adapter.normalize({"code": code, "name": "N", "section": "S", "mark": "", "export": "5", "qty": "2"})
        item.images = list(images)
        adapter.raw_new_codes = adapter.raw_codes = {code.upper()}
        return item

    def test_raw_new_with_only_dead_images_dropped(self):
        ImageUrlCheck.objects.create(url="https://s/dead.jpg", ok=False, status_code=404)
        adapter = AlbatrosAdapter(self.feed)
        adapter.config = {**adapter.config, "dead_image_check": True}
        item = self._raw_new(adapter, "D-1", ["https://s/dead.jpg"])
        self.assertEqual(adapter._drop_raw_new_without_images([item], {}), [])

    def test_raw_new_existing_offer_keeps_offer_images(self):
        from apps.ingestion.models import Offer

        Offer.objects.create(supplier=self.supplier, external_id="E-1", name="E", images=["https://s/e.jpg"])
        adapter = AlbatrosAdapter(self.feed)
        item = self._raw_new(adapter, "E-1", [])
        (kept,) = adapter._drop_raw_new_without_images([item], {})
        self.assertEqual((kept.images, kept.extra["main_image_url"]), (["https://s/e.jpg"], "https://s/e.jpg"))

    def test_raw_known_without_images_keeps_offer_images(self):
        from apps.ingestion.models import Offer

        Offer.objects.create(supplier=self.supplier, external_id="K-1", name="K", images=["https://s/k.jpg"])
        adapter = AlbatrosAdapter(self.feed)
        item = adapter.normalize({"code": "K-1", "name": "K", "section": "S", "mark": "", "export": "5", "qty": "2"})
        adapter.raw_codes, adapter.raw_new_codes = {"K-1"}, set()
        (kept,) = adapter._drop_raw_new_without_images([item], {})
        self.assertEqual(kept.images, ["https://s/k.jpg"])
