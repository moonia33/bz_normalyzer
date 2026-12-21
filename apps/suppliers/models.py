from django.db import models
from django.utils import timezone

from apps.core import TimeStampedModel


class SourceKind(models.TextChoices):
    XML_URL = "xml_url", "XML iš URL"
    JSON_URL = "json_url", "JSON iš URL"
    CSV_URL = "csv_url", "CSV iš URL"
    EXCEL_URL = "excel_url", "Excel iš URL"
    EXCEL_UPLOAD = "excel_upload", "Excel įkėlimas"
    CSV_UPLOAD = "csv_upload", "CSV įkėlimas"
    SCRAPER = "scraper", "Scrapinimas"
    API = "api", "Tiekėjo API"
    CUSTOM = "custom", "Individualus adapteris"


class FeedRole(models.TextChoices):
    CATALOG = "catalog", "Katalogas (pilni duomenys)"
    STOCK = "stock", "Likučiai / prieinamumas"
    DISCONTINUED = "discontinued", "Nutrauktos prekės"


class Supplier(TimeStampedModel):
    code = models.SlugField(
        max_length=64,
        unique=True,
        help_text="Stabilus kodas. Individualiam adapteriui turi sutapti su adapterio code.",
    )
    name = models.CharField(max_length=200)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    vat_rate = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        default="0.21",
        help_text="PVM tarifas, naudojamas kainų konvertavimui į neto.",
    )
    selling_price_includes_vat = models.BooleanField(
        default=True,
        help_text="Jei taip – selling_price yra su PVM; eksportui skaičiuojamas price_net.",
    )
    purchase_price_includes_vat = models.BooleanField(
        default=False,
        help_text="Jei taip – feed'o purchase_price yra su PVM; importe konvertuojama į neto.",
    )
    export_warehouse_code = models.SlugField(
        max_length=64,
        blank=True,
        help_text="Shop'o warehouse_code, į kurį rašomi šio tiekėjo likučiai. Tuščia = supplier.code.",
    )
    sku_prefix = models.CharField(
        max_length=16,
        blank=True,
        help_text="Prefiksas eksportuojamiems variantų kodams (pvz. 'korda-'), "
                  "kad skirtingų tiekėjų sutampantys art-no nesikirstų shop'e.",
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "tiekėjas"
        verbose_name_plural = "tiekėjai"

    def __str__(self) -> str:
        return self.name


class SupplierFeed(TimeStampedModel):
    """Vienas tiekėjas gali turėti kelis šaltinius (pvz. XML + rankinis Excel)."""

    supplier = models.ForeignKey(Supplier, related_name="feeds", on_delete=models.CASCADE)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=32, choices=SourceKind.choices)
    role = models.CharField(
        max_length=32,
        choices=FeedRole.choices,
        default=FeedRole.CATALOG,
        help_text="catalog = pilni prekės duomenys; stock = tik likučiai; discontinued = nutrauktos.",
    )
    language = models.ForeignKey(
        "corecfg.Language",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="feeds",
        help_text="Feed'o tekstų kalba. Bazinės kalbos feed'as rašo Offer laukus; kitų kalbų feed'ai – OfferText vertimus.",
    )
    feed_group = models.SlugField(
        max_length=64,
        blank=True,
        help_text="Vienos grupės feed'ai (visos kalbos) importuojami kartu, bazinė kalba pirmiausia.",
    )
    url = models.URLField(blank=True)
    file = models.FileField(upload_to="feeds/%Y/%m/", blank=True)
    adapter_code = models.SlugField(
        max_length=64,
        blank=True,
        help_text="Palikus tuščią, ieškoma adapterio pagal tiekėjo kodą, tada generic pagal kind.",
    )
    config = models.JSONField(
        default=dict,
        blank=True,
        help_text="Laukų mapinimas, XPath, lapo pavadinimas, HTTP antraštės ir pan.",
    )
    sync_interval_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Automatinio importo periodas minutėmis. Tuščia = tik rankinis importas.",
    )
    is_active = models.BooleanField(default=True)
    last_success_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["supplier__name", "name"]
        verbose_name = "tiekėjo šaltinis"
        verbose_name_plural = "tiekėjų šaltiniai"

    def save(self, *args, **kwargs):
        previous = (
            SupplierFeed.objects.filter(pk=self.pk).values_list("file", flat=True).first()
            if self.pk
            else None
        )
        super().save(*args, **kwargs)
        if self.file and self.file.name != (previous or ""):
            mark_upload_pending(self.supplier_id)

    def is_due(self, now=None) -> bool:
        if not self.is_active or not self.sync_interval_minutes:
            return False
        if self.last_success_at is None:
            return True
        now = now or timezone.now()
        return (now - self.last_success_at).total_seconds() >= self.sync_interval_minutes * 60

    def __str__(self) -> str:
        return f"{self.supplier.code}:{self.name}"


class SupplierSchedule(TimeStampedModel):
    """Automatinio tiekėjo pipeline tvarkaraštis (run_pipeline --due).

    Katalogas – kartą per savaitę naktį (kiekvienas tiekėjas savo dieną),
    kainos ir likučiai – pagal intervalą, į shop siunčiami tik pasikeitę.
    Katalogas, kainos ir ne dažnesni nei kas parą likučiai vykdomi tik
    nakties lange [NIGHT_START_HOUR, NIGHT_END_HOUR) (Europe/Vilnius);
    parinis ar retesnis intervalas skaičiuojamas naktimis.
    """

    NIGHT_START_HOUR = 0
    NIGHT_END_HOUR = 7

    class Phase(models.TextChoices):
        IDLE = "", "—"
        TRANSLATING = "translating", "Laukia vertimo (OpenAI batch)"

    supplier = models.OneToOneField(
        Supplier, related_name="schedule", on_delete=models.CASCADE
    )
    enabled = models.BooleanField(default=False)
    catalog_weekday = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Katalogo importo diena: 0=Pr ... 6=Sk. Tuščia – katalogas automatiškai neimportuojamas.",
    )
    catalog_hour = models.PositiveSmallIntegerField(
        default=2, help_text="Valanda (Europe/Vilnius), nuo kurios galima pradėti katalogo importą."
    )
    price_interval_hours = models.PositiveIntegerField(
        default=24, help_text="Kainų sinchronizacijos intervalas valandomis (0 – išjungta)."
    )
    stock_interval_minutes = models.PositiveIntegerField(
        default=60, help_text="Likučių sinchronizacijos intervalas minutėmis (0 – išjungta)."
    )
    price_change_guard_pct = models.PositiveIntegerField(
        default=50,
        help_text="Didesnis kainos pokytis (%) automatiškai nesiunčiamas – laukia peržiūros (0 – be apsaugos).",
    )
    last_catalog_at = models.DateTimeField(null=True, blank=True)
    last_prices_at = models.DateTimeField(null=True, blank=True)
    last_stock_at = models.DateTimeField(null=True, blank=True)
    catalog_phase = models.CharField(
        max_length=16, choices=Phase.choices, default=Phase.IDLE, blank=True
    )
    translation_batch_id = models.CharField(max_length=100, blank=True)
    translation_state = models.JSONField(
        default=dict,
        blank=True,
        help_text="Katalogo vertimo ciklas: batch'o kalba, laukiančių kiekis, kalbos be progreso.",
    )
    upload_pending_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Įkeltas naujas failas: katalogas, kainos ir likučiai paleidžiami iš karto (ne pagal grafiką).",
    )

    class Meta:
        verbose_name = "pipeline tvarkaraštis"
        verbose_name_plural = "pipeline tvarkaraščiai"

    def __str__(self) -> str:
        return f"{self.supplier.code} schedule"



class SupplierReferenceItem(TimeStampedModel):
    """Tiekėjo kainoraščio / užsakymo lapo eilutė (pvz. Ockert Excel).

    Importe papildo feed'o prekę trūkstamais EAN ir UVP (rrp_price).
    """

    supplier = models.ForeignKey(
        Supplier, on_delete=models.CASCADE, related_name="reference_items"
    )
    code = models.CharField(max_length=128, help_text="Tiekėjo prekės kodas (didžiosiomis).")
    name = models.CharField(max_length=500, blank=True)
    ean = models.CharField(max_length=64, blank=True)
    purchase_price = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    rrp_price = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    trade_pack_qty = models.PositiveIntegerField(null=True, blank=True)
    source = models.CharField(max_length=200, blank=True, help_text="Failas / lapas.")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["supplier", "code"], name="uniq_supplier_reference_code")
        ]
        verbose_name = "tiekėjo kainoraščio eilutė"
        verbose_name_plural = "tiekėjo kainoraščio eilutės"

    def __str__(self) -> str:
        return f"{self.supplier.code}:{self.code}"


class ManufacturerContent(TimeStampedModel):
    """Gamintojo svetainės serijos puslapis vienai kalbai (pvz. sportex.de).

    `codes` – prekių kodai (Art.-Nr.), kuriuos puslapis aprašo; `specs` –
    {"sections": [{"heading", "text", "rows": {code: {stulpelis: reikšmė}}}]}.
    """

    source = models.SlugField(max_length=64)
    url = models.URLField(max_length=500)
    language = models.CharField(max_length=8)
    series = models.CharField(max_length=300, blank=True)
    description = models.TextField(blank=True)
    specs = models.JSONField(default=dict, blank=True)
    codes = models.JSONField(default=list, blank=True)
    images = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "url"], name="uniq_manufacturer_content_url")
        ]
        verbose_name = "gamintojo turinys"
        verbose_name_plural = "gamintojo turinys"

    def __str__(self) -> str:
        return f"{self.source}:{self.language}:{self.series}"

    def section_for(self, code: str) -> dict | None:
        for section in (self.specs or {}).get("sections", []):
            if code in (section.get("rows") or {}):
                return section
        return None


class ImageUrlCheck(TimeStampedModel):
    """Tiekėjo nuotraukos URL patikra (`check_image_urls`): neveikiantys URL neeksportuojami."""

    url = models.URLField(max_length=1000, unique=True)
    supplier = models.CharField(max_length=64, blank=True, db_index=True)
    ok = models.BooleanField(default=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    checked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "nuotraukos URL patikra"
        verbose_name_plural = "nuotraukų URL patikros"

    def __str__(self) -> str:
        return f"{'ok' if self.ok else 'dead'} {self.url}"


def dead_image_urls(urls) -> set[str]:
    """Iš `urls` – patikrinti ir neveikiantys (404 ir pan.)."""
    urls = list(set(urls))
    dead: set[str] = set()
    for i in range(0, len(urls), 2000):
        dead.update(
            ImageUrlCheck.objects.filter(url__in=urls[i : i + 2000], ok=False).values_list("url", flat=True)
        )
    return dead


def mark_upload_pending(supplier_id: int) -> None:
    """Naujas tiekėjo failas -> pipeline etapai paleidžiami kitame cron tick'e."""
    SupplierSchedule.objects.filter(supplier_id=supplier_id, enabled=True).update(
        upload_pending_at=timezone.now()
    )


class SupplierPromotion(TimeStampedModel):
    """Tiekėjo akcija (išpardavimas), kurios nėra feed failuose – nuskaityta iš B2B.

    Aktyvi akcija nustato offer'io `discount_percent` (žr. `apps.suppliers.promotions`).
    Įrašomos tik prekės, kurios yra mūsų kataloge (tiekėjo feed'e).
    """

    supplier = models.ForeignKey(Supplier, related_name="promotions", on_delete=models.CASCADE)
    code = models.CharField(max_length=128, help_text="Tiekėjo prekės kodas (be prefikso).")
    name = models.CharField(max_length=500, blank=True)
    reference = models.CharField(max_length=64, help_text="Tiekėjo akcijos kodas, pvz. CLEAR50.")
    discount_percent = models.PositiveSmallIntegerField()
    cost_only = models.BooleanField(
        default=False,
        help_text="Nuolaida tik pirkimo kainai (pvz. Albatros projekto kainos) – pardavimo kaina nekeičiama.",
    )
    in_stock = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["supplier__code", "code"]
        constraints = [
            models.UniqueConstraint(fields=["supplier", "code"], name="uniq_supplier_promotion_code"),
        ]
        verbose_name = "tiekėjo akcija"
        verbose_name_plural = "tiekėjų akcijos"

    def __str__(self) -> str:
        return f"{self.supplier.code}:{self.code} {self.reference}"
