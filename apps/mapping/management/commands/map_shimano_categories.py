from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.catalog.models import Category
from apps.ingestion.models import Offer
from apps.mapping.models import CategoryMapping
from apps.mapping.services import map_category
from apps.suppliers.models import Supplier

SPARE = "atsargines-dalys"

# Shimano itemgroup -> shop kategorijos slug.
GROUPS: dict[str, str] = {
    "Alivio Boat": "velkiavimui",
    "Aspire Competition": "pludiniai-meskerykociai",
    "Aspire Spinning": "spiningai",
    "Bags and Cases": "krepsiai",
    "Baitcasting": "rites-spiningavimui",
    "Baitrunner reels": "karpines-rites",
    "Bassterra Spinning": "spiningai",
    "Beastmaster Boat": "velkiavimui",
    "Beastmaster Competition": "pludiniai-meskerykociai",
    "Big Pit - Baitrunner reel": "karpines-rites",
    "Big Pit/ Surf": "karpines-rites",
    "Biocraft EV Fly": "muslines",
    "Boat Feeder Tips": "spiningu-virsuneles",
    "Boilies": "boiliai",
    "Boots": "braidymo-batai",
    "Braid": "pinti-valai",
    "Braid PowerPro": "pinti-valai",
    "Butterfly Regular Jigs": "blizges",
    "Caps/hats/others": "apranga-ir-avalyne",
    "Catana Spinning": "spiningai",
    "Catana Telescopic": "spiningai",
    "Crankbait Spinning": "vobleriai",
    "Current": "spiningai",
    "Diaflash Competition": "pludiniai-meskerykociai",
    "Dialuna Spinning": "spiningai",
    "Expride Spinning": "spiningai",
    "FX Spinning": "spiningai",
    "Feeder Feeder Tips": "spiningu-virsuneles",
    "Forcemaster Trout": "spiningai",
    "Front drag reels": "rites-spiningavimui",
    "Game Type Boat": "velkiavimui",
    "Grappler Boat": "velkiavimui",
    "Guides Sections": "spiningu-virsuneles",
    "Jig & Worm": "spiningai",
    "Lesath Spinning": "spiningai",
    "Liquid Attractant": "skysti-kvapai",
    "Luggage other": "krepsiai",
    "Lunamis Spinning": "spiningai",
    "Lure Project": "guminukai",
    "Monofilament": "monofilamentiniai-valai",
    "Moonshot Spinning": "spiningai",
    "Multiplier reels": "jurines-rites",
    "NRX Fly": "muslines",
    "P3 - Front drag": "rites-spiningavimui",
    "P3 - Rear drag": "pludines-rites",
    "P4-Rear drag": "pludines-rites",
    "Pellets": "peletes",
    "Poison Spinning": "spiningai",
    "Powerloop Competition": "pludiniai-meskerykociai",
    "Promo Clothing Packs": "akiniai-ir-kepureles",
    "Purist Specialist": "pludiniai-meskerykociai",
    "Rear drag reels": "pludines-rites",
    "Sephia Spinning": "spiningai",
    "Shimano EGI": "vobleriai",
    "Shimano Tribal luggage": "krepsiai",
    "Soare Spinning": "spiningai",
    "Solstace Competition": "pludiniai-meskerykociai",
    "Speedmaster Boat": "velkiavimui",
    "Speedmaster Spinning": "spiningai",
    "Spin Jig Spinning": "blizges",
    "Sunglasses": "akiniai-ir-kepureles",
    "Tribal Carp/Specimen": "karpiniai-meskerykociai",
    "Tribal XT Carp/Specimen": "karpiniai-meskerykociai",
    "Tyrnos Boat": "velkiavimui",
    "Vengeance Boat": "velkiavimui",
    "Vengeance Spinning": "spiningai",
    "Walleye Spinning": "spiningai",
    "Yasei Spinning": "spiningai",
    "Zodias Spinning": "spiningai",
    # Atsarginės dalys (ne parduodamos prekės)
    "Aspire Pole Sections": SPARE,
    "Beastmaster Pole Sections": SPARE,
    "Carp Cruncher Pole Sections": SPARE,
    "Catana Pole Sections": SPARE,
    "Diaflash Pole Sections": SPARE,
    "Exage Pole Sections": SPARE,
    "Fireblood Pole Sections": SPARE,
    "Generic Pole kits": SPARE,
    "Generic Telescopic kits": SPARE,
    "Powerloop Pole Sections": SPARE,
    "Reel parts": SPARE,
    "Rod Sections (excl poles)": SPARE,
    "Solstace Pole Sections": SPARE,
    "Spools": SPARE,
    "Super Ultegra Pole Sections": SPARE,
    "Technium Pole Sections": SPARE,
    "Vengeance Pole Sections": SPARE,
}

# itemgroup '.' -> adapterio grupė pagal pavadinimą (shimano._infer_group).
INFERRED: dict[str, str] = {
    "Uncategorized": "nepriskirta",
    "Uncategorized > Spare parts": SPARE,
    "Uncategorized > Feeder tips": "spiningu-virsuneles",
    "Uncategorized > Landing net handles and heads": "graibstu-kotai-ir-galvos",
    "Uncategorized > Landing nets": "graibstai",
    "Uncategorized > Keepnets": "tinkleliai-zuvims-laikyti",
    "Uncategorized > Mats": "matai-ir-krepsiai-zuvims",
    "Uncategorized > Luggage": "krepsiai",
    "Uncategorized > Fluorocarbon lines": "fluorokarbono-pavadelinis-valas",
    "Uncategorized > Braided lines": "pinti-valai",
    "Uncategorized > Mono lines": "monofilamentiniai-valai",
    "Uncategorized > Sunglasses": "akiniai-ir-kepureles",
    "Uncategorized > Clothing": "apranga-ir-avalyne",
    "Uncategorized > Spoons": "blizges",
    "Uncategorized > Squid jigs": "vobleriai",
    "Uncategorized > Metal jigs": "blizges",
    "Uncategorized > Hard lures": "vobleriai",
    "Uncategorized > Sea reels": "jurines-rites",
    "Uncategorized > Carp reels": "karpines-rites",
    "Uncategorized > Spinning reels": "rites-spiningavimui",
    "Uncategorized > Fly rods": "muslines",
    "Uncategorized > Float rods": "pludiniai-meskerykociai",
    "Uncategorized > Catfish rods": "meskerykociai-samams",
    "Uncategorized > Boat rods": "velkiavimui",
    "Uncategorized > Feeder rods": "meskerykociai-dugninei",
    "Uncategorized > Carp rods": "karpiniai-meskerykociai",
    "Uncategorized > Surf rods": "juriniai-meskerykociai",
    "Uncategorized > Spinning rods": "spiningai",
}
TARGETS: dict[str, str] = {**GROUPS, **INFERRED}


class Command(BaseCommand):
    help = "Sumapina Shimano kategorijas (itemgroup ir grupes pagal pavadinimą) ir peržiūri offer'ius."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Tik planas, DB nepaliečiama.")

    def handle(self, *args, **options):
        supplier = Supplier.objects.filter(code="shimano").first()
        if supplier is None:
            raise CommandError("Tiekėjo 'shimano' nėra.")

        targets: dict[str, Category] = {}
        missing: list[str] = []
        for source_path, slug in TARGETS.items():
            category = Category.objects.filter(slug=slug).order_by("pk").first()
            if category is None:
                missing.append(slug)
                continue
            targets[source_path] = category
        if missing:
            self.stdout.write(self.style.WARNING(f"Nerastos shop kategorijos: {sorted(set(missing))}"))

        counts = Counter(
            CategoryMapping.build_source_path(raw, sub)
            for raw, sub in Offer.objects.filter(supplier=supplier).values_list("category_raw", "sub_category_raw")
        )
        current = {
            m.source_path: m.category
            for m in CategoryMapping.objects.filter(supplier=supplier).select_related("category")
        }
        for source_path, category in sorted(targets.items(), key=lambda kv: -counts.get(kv[0], 0)):
            old = current.get(source_path)
            change = "" if old == category else f"  (buvo: {old.path() if old else '—'})"
            self.stdout.write(f"  {counts.get(source_path, 0):>5}  {source_path}  ->  {category.path()}{change}")
        unmapped = {path: n for path, n in counts.items() if path not in targets}
        for path, n in sorted(unmapped.items(), key=lambda kv: -kv[1]):
            self.stdout.write(f"  {n:>5}  {path}  (be eilutės)")
        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("--dry-run: DB nepaliesta."))
            return

        created = updated = 0
        with transaction.atomic():
            for source_path, category in targets.items():
                parts = [p.strip() for p in source_path.split(">")]
                _, was_created = CategoryMapping.objects.update_or_create(
                    supplier=supplier,
                    source_path=source_path,
                    defaults={"category": category},
                    create_defaults={
                        "category": category,
                        "source_category_raw": parts[0],
                        "source_sub_category_raw": " > ".join(parts[1:]),
                    },
                )
                created += was_created
                updated += not was_created
        self.stdout.write(f"CategoryMapping: {created} sukurta, {updated} atnaujinta.")

        held = {
            str(code).strip().upper()
            for feed in supplier.feeds.all()
            for code in (feed.config or {}).get("unpublish_codes") or []
        }
        remapped = published = unpublished = products_updated = 0
        offers = Offer.objects.filter(supplier=supplier).select_related("product").iterator(chunk_size=500)
        for offer in offers:
            category = map_category(supplier, offer.category_raw, offer.sub_category_raw)
            changed: list[str] = []
            if offer.category_id != (category.id if category else None):
                offer.category = category
                changed.append("category")
                remapped += 1
            # Tik pasikeitus kategorijai – rankinis „Išimti iš API“ nepaliečiamas.
            new_published = bool(
                not offer.is_discontinued
                and offer.external_id.strip().upper() not in held
                and offer.category_id
                and offer.selling_price is not None
                and offer.images
            )
            if changed and offer.is_published != new_published:
                offer.is_published = new_published
                changed.append("is_published")
                published += new_published
                unpublished += not new_published
            if changed:
                offer.save(update_fields=[*changed, "updated_at"])
            product = offer.product
            if product is not None and offer.category_id and product.category_id != offer.category_id:
                product.category_id = offer.category_id
                product.save(update_fields=["category", "updated_at"])
                products_updated += 1
        self.stdout.write(
            self.style.SUCCESS(
                f"Offers remapped: {remapped}; is_published +{published}/-{unpublished}; "
                f"products category set: {products_updated}."
            )
        )
