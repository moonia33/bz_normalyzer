"""Automatinis tiekėjo pipeline: tiekėjas -> normalyzer -> shop.

Etapai (SupplierSchedule):
- catalog: feed'ų importas -> LT vertimas (OpenAI batch, tęsiama kitą
  paleidimą) -> į shop siunčiamos tik naujos/pasikeitusios prekės. Nauja
  prekė siunčiama tik turint kategoriją ir LT tekstą; esamų variantų kainos
  katalogo etape nekeičiamos (jas valdo prices etapas).
- prices: tik pasikeitusios kainos (lyginant su shop), dideli pokyčiai
  sulaikomi (price_change_guard_pct), Offer.price_locked – nesiunčiama.
- stock: tik pasikeitę likučiai tiekėjo sandėlyje; nutrauktos/nepublikuotos
  prekės -> 0.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal

import requests
from django.db import connection
from django.db.models import Count, Q
from django.utils import timezone

from apps.catalog.models import Product, ProductText
from apps.catalog_export import notifications
from apps.catalog_export.models import ExportRun, PipelineRun
from apps.catalog_export.services import (
    ShopClient,
    _offer_variant_code,
    _warehouse_code,
    build_catalog_payload,
    offer_prices,
    offer_terms,
    run_export,
)
from apps.corecfg.models import Language, get_config
from apps.ingestion.models import ImportJob, Offer, RawItem
from apps.ingestion.pipeline import get_base_language, run_import
from apps.pricing.engine import apply_pricing
from apps.suppliers import promotions
from apps.suppliers.models import (
    FeedRole,
    SourceKind,
    Supplier,
    SupplierFeed,
    SupplierSchedule,
)

logger = logging.getLogger(__name__)

LOCK_KEY = 82310001
# Iki translation_state atsiradimo pateikti batch'ai buvo tik LT.
LEGACY_TRANSLATION_LANG = "lt"
SHOP_LANGUAGES_PATH = "/api/v1/ops/imports/languages"
STATE_PATH = "/api/v1/ops/imports/variant-state"
RUNS_PATH = "/api/v1/ops/imports/runs"
STATE_CHUNK = 5000
UPLOAD_KINDS = {SourceKind.EXCEL_UPLOAD, SourceKind.CSV_UPLOAD}
DUE_TOLERANCE = timedelta(minutes=5)
MAX_DUE_PASSES = 4
CENT = Decimal("0.01")
ACTIVE_BATCH_STATUSES = {"validating", "in_progress", "finalizing", "cancelling"}
VOLATILE_ITEM_KEYS = {"price_net", "cost_net", "stock"}
VOLATILE_VARIANT_KEYS = {
    "price_net", "cost_net", "pack_price", "pack_purchase_price", "stock", "offers",
}
LIST_LIMIT = 200
# OpenAI Batch enqueued-token limitas (~1.2M) – ~4k token/eilutė su LT promptu.
TRANSLATION_BATCH_ROWS = 250
# Iš pilno katalogo feed'o dingusios prekės -> likutis 0, jei feed'e matyta
# bent tokia dalis tiekėjo offer'ių (apsauga nuo sugadinto/tuščio feed'o).
ABSENT_MIN_SEEN_SHARE = 0.8

Stage = PipelineRun.Stage


class PipelineError(Exception):
    pass


class FeedImportError(PipelineError):
    """Tiekėjo feed'as nepasiekiamas (timeout, HTTP 500) – etapas kartojamas kitame tick'e."""


# Laikinas tiekėjo sutrikimas naktį: etapas kartojamas kas cron tick'ą (15 min.),
# kol per FETCH_RETRY_WINDOW nesukaupta tiek nepavykusių bandymų.
MAX_FETCH_RETRIES = 3
FETCH_RETRY_WINDOW = timedelta(hours=12)
_STAGE_STAMP = {
    "catalog": "last_catalog_at",
    "prices": "last_prices_at",
    "stock": "last_stock_at",
}


@contextmanager
def pipeline_lock():
    """Vienu metu vykdomas tik vienas pipeline (pg advisory lock)."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_KEY])
        locked = bool(cursor.fetchone()[0])
    try:
        yield locked
    finally:
        if locked:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])


# ------------------------------------------------------------------ due


def in_night_window(now) -> bool:
    hour = timezone.localtime(now).hour
    return SupplierSchedule.NIGHT_START_HOUR <= hour < SupplierSchedule.NIGHT_END_HOUR


def required_nights(interval: timedelta) -> int:
    """Intervalas naktimis, apvalinant į viršų (36 h -> 2 naktys)."""
    return -(-interval // timedelta(days=1))


def nights_between(last, now) -> int:
    return (timezone.localtime(now).date() - timezone.localtime(last).date()).days


def catalog_start_hour(schedule: SupplierSchedule) -> int:
    """catalog_hour už nakties lango ribų -> lango pradžia."""
    hour = schedule.catalog_hour
    if SupplierSchedule.NIGHT_START_HOUR <= hour < SupplierSchedule.NIGHT_END_HOUR:
        return hour
    return SupplierSchedule.NIGHT_START_HOUR


def _catalog_due(schedule: SupplierSchedule, now) -> bool:
    if not in_night_window(now):
        return False
    if schedule.catalog_phase == SupplierSchedule.Phase.TRANSLATING:
        return True
    if schedule.catalog_weekday is None:
        return False
    local = timezone.localtime(now)
    if local.weekday() != schedule.catalog_weekday or local.hour < catalog_start_hour(schedule):
        return False
    return (
        schedule.last_catalog_at is None
        or timezone.localtime(schedule.last_catalog_at).date() != local.date()
    )


def _interval_due(
    last, interval: timedelta, now, *, night: bool = False, start_hour: int = 0
) -> bool:
    """`night` – tik nakties lange nuo `start_hour`; parinis ar retesnis intervalas
    skaičiuojamas naktimis."""
    if interval <= timedelta(0):
        return False
    if night and (not in_night_window(now) or timezone.localtime(now).hour < start_hour):
        return False
    if last is None:
        return True
    if night and interval >= timedelta(days=1):
        return nights_between(last, now) >= required_nights(interval)
    return now - last >= interval - DUE_TOLERANCE


def stage_is_nightly(stage: str, schedule: SupplierSchedule) -> bool:
    if stage == Stage.STOCK:
        return schedule.stock_interval_minutes >= 24 * 60
    return True


def _upload_due(schedule: SupplierSchedule) -> list[str]:
    """Įkeltas naujas failas: etapai, dar nevykdyti po įkėlimo (be nakties lango)."""
    pending = schedule.upload_pending_at
    stages = []
    if schedule.catalog_phase == SupplierSchedule.Phase.TRANSLATING or (
        schedule.last_catalog_at is None or schedule.last_catalog_at < pending
    ):
        stages.append(Stage.CATALOG)
    if schedule.price_interval_hours and (schedule.last_prices_at is None or schedule.last_prices_at < pending):
        stages.append(Stage.PRICES)
    if schedule.stock_interval_minutes and (schedule.last_stock_at is None or schedule.last_stock_at < pending):
        stages.append(Stage.STOCK)
    return stages


def _clear_upload_pending(schedule: SupplierSchedule) -> None:
    schedule.refresh_from_db()
    if schedule.upload_pending_at and not _upload_due(schedule):
        schedule.upload_pending_at = None
        schedule.save(update_fields=["upload_pending_at", "updated_at"])


def due_stages(schedule: SupplierSchedule, now=None) -> list[str]:
    now = now or timezone.now()
    if not schedule.enabled or not schedule.supplier.is_active:
        return []
    if schedule.upload_pending_at:
        return _upload_due(schedule)
    stages = []
    if _catalog_due(schedule, now):
        stages.append(Stage.CATALOG)
    # catalog_hour – tiekėjo nakties pradžia: tiekėjai išdėstomi per naktį, kad nesutaptų.
    start = catalog_start_hour(schedule)
    if _interval_due(
        schedule.last_prices_at,
        timedelta(hours=schedule.price_interval_hours),
        now,
        night=True,
        start_hour=start,
    ):
        stages.append(Stage.PRICES)
    if _interval_due(
        schedule.last_stock_at,
        timedelta(minutes=schedule.stock_interval_minutes),
        now,
        night=stage_is_nightly(Stage.STOCK, schedule),
        start_hour=start,
    ):
        stages.append(Stage.STOCK)
    return stages


def run_due(now=None, *, dry_run: bool = False) -> list[PipelineRun] | None:
    """Paleidžia visus atėjusius etapus. None – kitas pipeline dar vykdomas."""
    with pipeline_lock() as locked:
        if not locked:
            if not dry_run:
                notifications.safe_tick(now, mark_stale=False)
            return None
        runs = []
        # Nepavykęs etapas šiame paleidime nekartojamas – pakartojimas kitame tick'e.
        failed_now: set[tuple[int, str]] = set()
        # Kol vykdoma, cron tick'ai praleidžiami (lock), todėl per tą laiką
        # atėję etapai paleidžiami čia pat kitame praėjime.
        for _ in range(1 if (dry_run or now) else MAX_DUE_PASSES):
            pass_runs = []
            schedules = (
                SupplierSchedule.objects.filter(enabled=True)
                .select_related("supplier")
                .order_by("supplier__code")
            )
            for schedule in schedules:
                for stage in due_stages(schedule, now):
                    if (schedule.pk, stage) in failed_now:
                        continue
                    stage_run = run_stage(schedule.supplier, stage, dry_run=dry_run)
                    if stage_run.status == PipelineRun.Status.FAILED:
                        failed_now.add((schedule.pk, stage))
                    pass_runs.append(stage_run)
            runs.extend(pass_runs)
            if not pass_runs:
                break
        if not dry_run:
            notifications.safe_tick(now)
        return runs


def run_stage(supplier: Supplier, stage: str, *, dry_run: bool = False) -> PipelineRun:
    schedule, _ = SupplierSchedule.objects.get_or_create(supplier=supplier)
    run = PipelineRun.objects.create(supplier=supplier, stage=stage, dry_run=dry_run)
    stamp = _STAGE_STAMP[stage]
    previous_stamp = getattr(schedule, stamp)
    handler = {
        Stage.CATALOG: _stage_catalog,
        Stage.PRICES: _stage_prices,
        Stage.STOCK: _stage_stock,
    }[stage]
    try:
        run.status = handler(schedule, run, dry_run) or PipelineRun.Status.DONE
    except Exception as exc:  # noqa: BLE001 – kiti tiekėjai/etapai tęsiami
        logger.exception("Pipeline %s/%s nepavyko", supplier.code, stage)
        run.status = PipelineRun.Status.FAILED
        run.error_message = str(exc)[:2000]
        if isinstance(exc, FeedImportError) and not dry_run and _fetch_retries_left(run):
            setattr(schedule, stamp, previous_stamp)
            schedule.save(update_fields=[stamp, "updated_at"])
    run.finished_at = timezone.now()
    run.save()
    if not dry_run and run.status == PipelineRun.Status.DONE:
        _close_waiting_runs(run)
        if schedule.upload_pending_at:
            _clear_upload_pending(schedule)
    if not dry_run:
        notifications.safe_alert_run(run)
    return run


def _fetch_retries_left(run: PipelineRun) -> bool:
    failed = PipelineRun.objects.filter(
        supplier=run.supplier,
        stage=run.stage,
        status=PipelineRun.Status.FAILED,
        dry_run=False,
        error_message__startswith="feed import failed",
        created_at__gte=timezone.now() - FETCH_RETRY_WINDOW,
    ).exclude(pk=run.pk)
    return failed.count() < MAX_FETCH_RETRIES


def _close_waiting_runs(run: PipelineRun) -> None:
    """Ankstesni „laukia vertimo“ tick'ai baigiasi kartu su šiuo paleidimu."""
    PipelineRun.objects.filter(
        supplier=run.supplier,
        stage=run.stage,
        status=PipelineRun.Status.WAITING,
        dry_run=False,
        id__lt=run.id,
    ).update(status=PipelineRun.Status.DONE, finished_at=run.finished_at, updated_at=run.finished_at)


def _touch(schedule: SupplierSchedule, field: str) -> None:
    setattr(schedule, field, timezone.now())
    schedule.save(update_fields=[field, "updated_at"])


# ------------------------------------------------------------------ feeds


def latest_upload(feed: SupplierFeed) -> str | None:
    """Naujausias įkeltas failas: per API įkeltas (`ImportJob.uploaded_file`) arba `feed.file`."""
    job = (
        ImportJob.objects.filter(feed=feed)
        .exclude(uploaded_file="")
        .exclude(uploaded_file__isnull=True)
        .order_by("-created_at", "-pk")
        .first()
    )
    if job and (not feed.file or job.created_at >= _file_mtime(feed.file)):
        return job.uploaded_file.name
    return feed.file.name or None


def _file_mtime(field_file):
    # updated_at keičiasi ir keičiant config, todėl lyginama su paties failo laiku.
    try:
        return field_file.storage.get_modified_time(field_file.name)
    except (OSError, NotImplementedError):
        return timezone.now()


def reimports_upload(feed: SupplierFeed) -> bool:
    """Įkeltas failas (pvz. Albatros Stock) pipeline'e importuojamas iš naujo, jei
    `config.pipeline_reimport` – kainos/likučiai keičiasi per kitą šaltinį (nemus.lt)."""
    return bool((feed.config or {}).get("pipeline_reimport")) and bool(latest_upload(feed))


def _feeds(supplier: Supplier, roles, *, base_only: bool = False) -> list[SupplierFeed]:
    base = get_base_language()
    feeds = [
        feed
        for feed in SupplierFeed.objects.filter(
            supplier=supplier, is_active=True, role__in=list(roles)
        ).select_related("language")
        if feed.kind not in UPLOAD_KINDS or reimports_upload(feed)
    ]
    if base_only:
        feeds = [f for f in feeds if f.language_id is None or (base and f.language_id == base.id)]

    def sort_key(feed: SupplierFeed):
        if base and feed.language_id == base.id:
            lang_rank = 0
        elif feed.language_id is None:
            lang_rank = 1
        else:
            lang_rank = 2
        return (0 if feed.role == FeedRole.CATALOG else 1, lang_rank, feed.pk)

    return sorted(feeds, key=sort_key)


def _import_feeds(feeds: list[SupplierFeed], run: PipelineRun) -> dict[int, int]:
    """Importuoja feed'us; grąžina {feed_id: job_id}."""
    jobs = []
    for feed in feeds:
        job = ImportJob(supplier=feed.supplier, feed=feed)
        if feed.kind in UPLOAD_KINDS:
            job.uploaded_file.name = latest_upload(feed)
        job.save()
        try:
            run_import(job)
        except Exception:  # noqa: BLE001 – job'as pažymėtas failed
            pass
        jobs.append(
            {
                "feed": feed.pk,
                "job": job.pk,
                "status": job.status,
                "stats": {k: v for k, v in (job.stats or {}).items() if k != "error_items"},
            }
        )
    run.details["imports"] = jobs
    failed = [j["feed"] for j in jobs if j["status"] != ImportJob.Status.SUCCESS]
    if failed:
        raise FeedImportError(f"feed import failed: {failed}")
    return {j["feed"]: j["job"] for j in jobs}


def _base_catalog_feed_ids(feeds: list[SupplierFeed]) -> list[int]:
    base = get_base_language()
    return [
        f.pk
        for f in feeds
        if f.role == FeedRole.CATALOG
        and (f.language_id is None or (base and f.language_id == base.id))
    ]


def _last_success_jobs(feed_ids) -> dict[int, int] | None:
    """Dry-run: paskutiniai sėkmingi šių feed'ų importai."""
    out = {}
    for feed_id in feed_ids:
        job = (
            ImportJob.objects.filter(feed_id=feed_id, status=ImportJob.Status.SUCCESS)
            .order_by("-started_at")
            .first()
        )
        if job is None:
            return None
        out[feed_id] = job.pk
    return out


def mark_absent_offers(supplier: Supplier, job_ids, run: PipelineRun, dry_run: bool) -> None:
    """Bazinio pilno katalogo feed'e nebeesančios prekės: likutis 0, neprieinamos.

    „Matyta“ = eilutė (RawItem) bazinio katalogo importe; kalbiniai feed'ai
    nesiskaito. Jei importe buvo klaidingų eilučių – nieko neliečiama (klaida
    ≠ dingimas). Offer/produktas lieka; grįžus į feed'ą importas atstato likutį.
    """
    if not job_ids:
        return
    jobs = list(ImportJob.objects.filter(id__in=list(job_ids)))
    info: dict = {"jobs": sorted(j.pk for j in jobs)}
    run.details["absent"] = info
    errors = sum(int((j.stats or {}).get("errors") or 0) for j in jobs)
    if errors:
        info["skipped"] = f"importe {errors} klaidingų eilučių – likučiai neliečiami"
        return
    seen_ids = set(RawItem.objects.filter(job__in=jobs).values_list("external_id", flat=True))
    offers = list(
        Offer.objects.filter(supplier=supplier).values_list("id", "external_id", "sku", "stock", "is_available")
    )
    seen = sum(1 for o in offers if o[1] in seen_ids)
    info.update(seen=seen, total=len(offers))
    if not offers or seen < len(offers) * ABSENT_MIN_SEEN_SHARE:
        info["skipped"] = "per mažai prekių feed'e – likučiai neliečiami"
        return
    absent = [o for o in offers if o[1] not in seen_ids and (o[3] > 0 or o[4])]
    info["absent"] = len(absent)
    info["sample"] = [o[2] for o in absent[:LIST_LIMIT]]
    if not dry_run and absent:
        ids = [o[0] for o in absent]
        marked = 0
        for start in range(0, len(ids), 1000):
            marked += Offer.objects.filter(id__in=ids[start : start + 1000]).update(
                stock=0, is_available=False, updated_at=timezone.now()
            )
        info["marked"] = marked


# ------------------------------------------------------------------ shop


def fetch_variant_state(codes, warehouse_code: str = "") -> dict[str, dict]:
    codes = sorted(set(codes))
    if not codes:
        return {}
    client = ShopClient()
    out: dict[str, dict] = {}
    for start in range(0, len(codes), STATE_CHUNK):
        rows = client.post(
            STATE_PATH,
            {"codes": codes[start : start + STATE_CHUNK], "warehouse_code": warehouse_code},
            timeout=180,
        )
        for row in rows:
            out[row["code"]] = row
    return out


def _failed_codes(shop_response: dict) -> set[str]:
    run_id = shop_response.get("id")
    if not run_id or not shop_response.get("failed_items"):
        return set()
    client = ShopClient()
    codes: set[str] = set()
    offset = 0
    while True:
        rows = client.get(f"{RUNS_PATH}/{run_id}/items?status=error&limit=500&offset={offset}")
        codes |= {row.get("external_code") or "" for row in rows}
        if len(rows) < 500:
            return codes
        offset += 500


def _push(kind: str, payload: dict, supplier: Supplier, run: PipelineRun) -> ExportRun:
    export = run_export(
        kind,
        payload,
        push=True,
        triggered_by="pipeline",
        options={"supplier": supplier.code, "pipeline_run": run.pk},
    )
    run.details["export_run"] = export.pk
    if export.status == ExportRun.Status.FAILED:
        raise PipelineError(export.error_message or "push failed")
    if export.error_message:
        run.details["shop_errors"] = export.error_message
    return export


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(str(value)).quantize(CENT)


# ------------------------------------------------------------------ catalog


def item_hash(item: dict) -> str:
    data = {k: v for k, v in item.items() if k not in VOLATILE_ITEM_KEYS}
    data["variants"] = [
        {k: v for k, v in variant.items() if k not in VOLATILE_VARIANT_KEYS}
        for variant in item.get("variants") or []
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _unit_changed(row: dict, sold_as_pack: bool) -> bool:
    """Shop'e variantas parduodamas kitu vienetu (dėžė ↔ vienetas) nei tiekėjo feed'e."""
    return "sold_as_pack" in row and bool(row["sold_as_pack"]) != bool(sold_as_pack)


def _keep_shop_prices(item: dict, state: dict[str, dict], locked: set[str]) -> None:
    for variant in item.get("variants") or []:
        row = state.get(variant["code"])
        if row is None:
            continue
        if variant["code"] not in locked and _unit_changed(row, variant.get("sold_as_pack")):
            # pasikeitus vienetui sena kaina nebetinka – siunčiama nauja
            continue
        variant["price_net"] = str(_dec(row["price_net"]))
        if row.get("cost_net") is not None:
            variant["cost_net"] = str(_dec(row["cost_net"]))


def translation_languages(client: ShopClient | None = None) -> list[Language]:
    """Aktyvių BE parduotuvių kalbos, į kurias verčiama automatiškai (be bazinės)."""
    from apps.ingestion.management.commands import translate_lang as tl

    rows = (client or ShopClient()).get(SHOP_LANGUAGES_PATH)
    codes = {str(row.get("code") or "").lower() for row in rows} - {""}
    languages = list(
        Language.objects.filter(code__in=codes, is_active=True, is_base=False)
        .exclude(code="en")
        .order_by("position", "code")
    )
    known = {lang.code for lang in languages} | set(
        Language.objects.filter(code__in=codes, is_base=True).values_list("code", flat=True)
    )
    unsupported = sorted(codes - known - {"en"})
    if unsupported:
        logger.warning("Parduotuvės kalbos be normalyzer Language: %s", ", ".join(unsupported))
    return [lang for lang in languages if lang.code in tl.LANG_NAMES]


def _pending_products(lang: Language, supplier: Supplier) -> list[int]:
    """Kelių variantų prekės visai be teksto (ProductText) – jų 'pt:' eilutės ruošiamos
    tik kartu su pasiūlymais, todėl pasiūlymams jau išverstiems lieka neišverstos.
    Tiekėjo tekstas (source_offer) laikomas esamu – AI jo neperrašo."""
    ids = Offer.objects.filter(
        supplier=supplier, is_published=True, product__isnull=False
    ).values("product_id")
    multi = (
        Offer.objects.filter(product_id__in=ids, is_published=True)
        .values("product_id")
        .annotate(n=Count("id"))
        .filter(n__gte=2)
        .values("product_id")
    )
    done = ProductText.objects.filter(language=lang).exclude(name="").values("product_id")
    return list(
        Product.objects.filter(id__in=multi).exclude(id__in=done).values_list("id", flat=True)
    )


def _pending_translations(command, lang: Language, supplier: Supplier) -> tuple[int, list[int]]:
    """(pasiūlymai be OfferText, kelių variantų prekės be ProductText)."""
    offers = command._offers_to_translate(lang, False, supplier).count()
    return offers, _pending_products(lang, supplier)


def _finish_translation(schedule: SupplierSchedule) -> None:
    schedule.translation_batch_id = ""
    schedule.translation_state = {}
    schedule.catalog_phase = SupplierSchedule.Phase.IDLE
    schedule.save(
        update_fields=["translation_batch_id", "translation_state", "catalog_phase", "updated_at"]
    )


def _translation_step(
    schedule: SupplierSchedule,
    run: PipelineRun,
    dry_run: bool,
    languages: list[Language],
) -> bool:
    """True – galima eksportuoti; False – laukiama OpenAI batch'o.

    Kalbos verčiamos paeiliui po vieną batch'ą. Kalba, kurios batch'as nesumažino
    laukiančių kiekio (pvz. vertimai atmesti), šiame cikle nebekartojama.
    """
    from apps.ingestion.management.commands import translate_lang as tl

    command = tl.Command()
    state = dict(schedule.translation_state or {})
    info = run.details.setdefault("translation", {})
    info["languages"] = [lang.code for lang in languages]
    batch_id = schedule.translation_batch_id
    if batch_id:
        code = state.get("lang") or LEGACY_TRANSLATION_LANG
        response = requests.get(
            f"{tl.BATCH_ENDPOINT}/{batch_id}", headers=tl._openai_headers(), timeout=30
        )
        response.raise_for_status()
        status = response.json().get("status")
        info.update(batch_id=batch_id, status=status, language=code)
        if status in ACTIVE_BATCH_STATUSES:
            return False
        if dry_run:
            return True
        if status != "completed":
            # Nesikartojam kas tick'ą: neišverstos prekės lieka nesiųstos iki kito katalogo paleidimo.
            info["error"] = f"batch {status}; neišverstos prekės lieka nesiųstos"
            _finish_translation(schedule)
            return True
        lang = Language.objects.filter(code=code).first()
        skip = list(state.get("skip") or [])
        if lang is not None:
            command._apply(lang, {"batch_id": batch_id})
            offers, products = _pending_translations(command, lang, schedule.supplier)
            remaining = offers + len(products)
            if remaining >= state.get("pending", remaining + 1):
                skip.append(code)
        state = {"skip": skip} if skip else {}
        schedule.translation_batch_id = ""

    pending_by_lang = info.setdefault("pending_by_lang", {})
    skip = set(state.get("skip") or [])
    if skip:
        info["no_progress"] = sorted(skip)
    for lang in languages:
        offers, products = _pending_translations(command, lang, schedule.supplier)
        pending = offers + len(products)
        pending_by_lang[lang.code] = pending
        info["pending"] = sum(pending_by_lang.values())
        if not pending or dry_run or lang.code in skip:
            continue
        fd, path = tempfile.mkstemp(prefix=f"tr_{schedule.supplier.code}_", suffix=".jsonl")
        os.close(fd)
        try:
            command._prepare(
                lang,
                {
                    "seo_only": False,
                    "model": None,
                    "force": False,
                    "limit": TRANSLATION_BATCH_ROWS,
                    "out": path,
                    "supplier": schedule.supplier.code,
                    "products_only": not offers,
                    "product_ids": None if offers else products,
                },
            )
            if os.path.getsize(path) == 0:
                continue
            command._submit(lang, {"out": path, "model": None})
        finally:
            os.unlink(path)
        batch_id = get_config(tl._config_key(tl.CONFIG_BATCH_PREFIX, lang.code), "")
        schedule.translation_batch_id = batch_id
        schedule.translation_state = {**state, "lang": lang.code, "pending": pending}
        schedule.catalog_phase = SupplierSchedule.Phase.TRANSLATING
        schedule.save(
            update_fields=[
                "translation_batch_id",
                "translation_state",
                "catalog_phase",
                "updated_at",
            ]
        )
        info.update(batch_id=batch_id, language=lang.code)
        return False
    if not dry_run:
        _finish_translation(schedule)
    return True


def plan_catalog_delta(
    supplier: Supplier, languages: list[Language] | None = None
) -> tuple[dict, dict[str, str], dict]:
    """(payload su siunčiamomis prekėmis, {code: hash}, statistika).

    Nauja prekė siunčiama tik turinti visų parduotuvių kalbų tekstus; jau esančiai
    shop'e užtenka bent vienos (trūkstamos kalbos tekstas atkeliaus su kitu hash'u).
    """
    if languages is None:
        languages = translation_languages()
    required = {lang.code for lang in languages}
    payload = build_catalog_payload(supplier_code=supplier.code)
    items = payload["items"]
    products = {p.sku: p for p in Product.objects.filter(sku__in=[i["code"] for i in items])}
    texts: dict[int, set[str]] = {}
    for product_id, code in (
        ProductText.objects.filter(
            product__in=list(products.values()), language__code__in=required
        )
        .exclude(name="")
        .values_list("product_id", "language__code")
    ):
        texts.setdefault(product_id, set()).add(code)
    state = fetch_variant_state(v["code"] for i in items for v in i.get("variants") or [])
    locked = {
        _offer_variant_code(o)
        for o in Offer.objects.filter(supplier=supplier, price_locked=True).select_related("supplier")
    }
    send, hashes = [], {}
    counts: Counter = Counter()
    unmapped, untranslated = [], []
    for item in items:
        product = products.get(item["code"])
        digest = item_hash(item)
        if product is not None and product.exported_hash == digest:
            counts["unchanged"] += 1
            continue
        in_shop = any(v["code"] in state for v in item.get("variants") or [])
        have = texts.get(product.id, set()) if product is not None else set()
        if product is None or (required and not (have if in_shop else have >= required)):
            untranslated.append(item["code"])
            continue
        if not in_shop and not item.get("category") and not item.get("is_part"):
            unmapped.append(item["code"])
            continue
        counts["changed" if in_shop else "new"] += 1
        _keep_shop_prices(item, state, locked)
        send.append(item)
        hashes[item["code"]] = digest
    payload["items"] = send
    stats = {
        "items": len(items),
        **counts,
        "unmapped_category": len(unmapped),
        "unmapped_sample": unmapped[:LIST_LIMIT],
        "untranslated": len(untranslated),
        "untranslated_sample": untranslated[:LIST_LIMIT],
    }
    return payload, hashes, stats


def _stage_catalog(schedule: SupplierSchedule, run: PipelineRun, dry_run: bool):
    supplier = schedule.supplier
    # Prieš importą: nepasiekus BE katalogas nepažymimas paleistu ir kartojamas kitą tick'ą.
    languages = translation_languages()
    resuming = schedule.catalog_phase == SupplierSchedule.Phase.TRANSLATING
    if not resuming:
        feeds = _feeds(supplier, [FeedRole.CATALOG, FeedRole.DISCONTINUED])
        base_ids = _base_catalog_feed_ids(feeds)
        if dry_run:
            jobs = _last_success_jobs(base_ids)
        else:
            _touch(schedule, "last_catalog_at")
            jobs = _import_feeds(feeds, run)
        if base_ids and jobs:
            mark_absent_offers(supplier, [jobs[i] for i in base_ids], run, dry_run)
    if not _translation_step(schedule, run, dry_run, languages):
        return PipelineRun.Status.WAITING
    payload, hashes, stats = plan_catalog_delta(supplier, languages)
    run.details["catalog"] = stats
    if dry_run or not payload["items"]:
        return None
    export = _push(ExportRun.Kind.CATALOG, payload, supplier, run)
    failed = _failed_codes(export.shop_response or {})
    products = list(Product.objects.filter(sku__in=[c for c in hashes if c not in failed]))
    for product in products:
        product.exported_hash = hashes[product.sku]
    Product.objects.bulk_update(products, ["exported_hash"], batch_size=500)
    run.details["catalog"]["pushed"] = len(products)
    run.details["catalog"]["failed"] = sorted(failed)[:LIST_LIMIT]
    return None


def baseline_catalog(supplier: Supplier) -> dict:
    """Pažymi shop'e jau esančias prekes kaip sinchronizuotas (nieko nesiunčia)."""
    payload = build_catalog_payload(supplier_code=supplier.code)
    state = fetch_variant_state(
        v["code"] for i in payload["items"] for v in i.get("variants") or []
    )
    marked = 0
    for item in payload["items"]:
        if any(v["code"] in state for v in item.get("variants") or []):
            marked += Product.objects.filter(sku=item["code"]).update(
                exported_hash=item_hash(item)
            )
    return {"items": len(payload["items"]), "marked": marked}


# ------------------------------------------------------------------ prices


def plan_prices(schedule: SupplierSchedule) -> tuple[list[dict], dict]:
    supplier = schedule.supplier
    desired: dict[str, tuple] = {}
    locked = 0
    offers = Offer.objects.filter(
        supplier=supplier, is_published=True, is_discontinued=False
    ).select_related("supplier")
    for offer in offers.iterator():
        price, cost, _pack, _pack_cost = offer_prices(offer)
        if price is None:
            continue
        if offer.price_locked:
            locked += 1
            continue
        if offer.shop_variant_code:
            # papildomas sandėlis: kaina keliauja tik kaip sandėlio sąlygos
            continue
        desired[_offer_variant_code(offer)] = (_dec(price), _dec(cost), offer.sold_as_pack)
    state = fetch_variant_state(desired)
    guard = Decimal(schedule.price_change_guard_pct or 0)
    items, held, unit_changed = [], [], []
    not_in_shop = 0
    for code, (price, cost, sold_as_pack) in sorted(desired.items()):
        row = state.get(code)
        if row is None:
            not_in_shop += 1
            continue
        if _unit_changed(row, sold_as_pack):
            # kaina keičiasi kartu su vienetu ir EAN – siunčia katalogo etapas
            unit_changed.append(code)
            continue
        shop_price, shop_cost = _dec(row["price_net"]), _dec(row.get("cost_net"))
        if price == shop_price and (cost is None or cost == shop_cost):
            continue
        if (
            price != shop_price
            and guard
            and shop_price
            and abs(price - shop_price) / shop_price * 100 > guard
        ):
            held.append({"code": code, "shop": str(shop_price), "supplier": str(price)})
            continue
        items.append(
            {
                "code": code,
                "price_net": str(price),
                "cost_net": str(cost) if cost is not None else None,
            }
        )
    stats = {
        "offers": len(desired),
        "changed": len(items),
        "held": len(held),
        "held_sample": held[:LIST_LIMIT],
        "locked": locked,
        "not_in_shop": not_in_shop,
        "unit_changed": len(unit_changed),
        "unit_changed_sample": unit_changed[:LIST_LIMIT],
    }
    return items, stats


def _stage_prices(schedule: SupplierSchedule, run: PipelineRun, dry_run: bool):
    supplier = schedule.supplier
    feeds = _feeds(supplier, [FeedRole.CATALOG], base_only=True)
    base_ids = _base_catalog_feed_ids(feeds)
    if dry_run:
        jobs = _last_success_jobs(base_ids)
        if jobs:
            mark_absent_offers(supplier, list(jobs.values()), run, dry_run)
    else:
        _touch(schedule, "last_prices_at")
        jobs = _import_feeds(feeds, run)
        if base_ids:
            mark_absent_offers(supplier, [jobs[i] for i in base_ids], run, dry_run)
        apply_pricing(Offer.objects.filter(supplier=supplier).select_related("supplier"))
    items, stats = plan_prices(schedule)
    run.details["prices"] = stats
    if items and not dry_run:
        _push(
            ExportRun.Kind.PRICE,
            {"format_version": 1, "source": "normalyzer", "items": items},
            supplier,
            run,
        )
    return None


# ------------------------------------------------------------------ stock


def plan_stock(supplier: Supplier) -> tuple[str, list[dict], dict]:
    warehouse = _warehouse_code(supplier)
    desired: dict[str, int] = {}
    terms: dict[str, dict] = {}
    for offer in Offer.objects.filter(supplier=supplier).select_related("supplier").iterator():
        live = offer.is_published and offer.is_available and not offer.is_discontinued
        qty = max(offer.stock or 0, 0) if live else 0
        code = _offer_variant_code(offer)
        if code not in desired or qty > desired[code]:
            terms[code] = offer_terms(offer, primary=not offer.shop_variant_code)
        desired[code] = max(desired.get(code, 0), qty)
    state = fetch_variant_state(desired, warehouse)
    items = []
    for code, qty in sorted(desired.items()):
        row = state.get(code)
        if row is None:
            continue
        item = {"code": code, "qty": qty}
        if (
            "offer" in row
            and terms[code] is not None
            and not _same_terms(row["offer"], terms[code])
        ):
            item["offer"] = terms[code]
        if row.get("qty") != qty or "offer" in item:
            items.append(item)
    stats = {
        "offers": len(desired),
        "in_shop": sum(1 for code in desired if code in state),
        "changed": len(items),
        "warehouse": warehouse,
    }
    return warehouse, items, stats


def _same_terms(shop: dict | None, wanted: dict) -> bool:
    shop = shop or {}
    return (
        _dec(shop.get("price_net")) == _dec(wanted["price_net"])
        and _dec(shop.get("cost_net")) == _dec(wanted["cost_net"])
        and (shop.get("discount_percent") or None) == wanted["discount_percent"]
    )


def _stage_stock(schedule: SupplierSchedule, run: PipelineRun, dry_run: bool):
    supplier = schedule.supplier
    stock_feeds = _feeds(supplier, [FeedRole.STOCK])
    feeds = stock_feeds or _feeds(supplier, [FeedRole.CATALOG], base_only=True)
    if not dry_run:
        _touch(schedule, "last_stock_at")
        jobs = _import_feeds(feeds, run)
        if not stock_feeds and feeds:
            base_ids = _base_catalog_feed_ids(feeds)
            mark_absent_offers(supplier, [jobs[i] for i in base_ids], run, dry_run)
        promo = promotions.sync_promotions(supplier)
        warehouse, items, stats = plan_stock(supplier)
    else:
        with promotions.preview_promotions(supplier) as promo:
            warehouse, items, stats = plan_stock(supplier)
    if promo is not None:
        run.details["promotions"] = promo
    run.details["stock"] = stats
    if items and not dry_run:
        _push(
            ExportRun.Kind.STOCK,
            {
                "format_version": 1,
                "source": "normalyzer",
                "warehouse_code": warehouse,
                "items": items,
            },
            supplier,
            run,
        )
    return None
