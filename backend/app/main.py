from __future__ import annotations
import sys
import asyncio

if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
import logging
import json
import hashlib
import time
import tracemalloc
import difflib
import re
import unicodedata
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from inspect import iscoroutinefunction
from threading import current_thread
from zoneinfo import ZoneInfo
from urllib.parse import quote
from fastapi import Body, Cookie, Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
import httpx
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, aliased, sessionmaker
import io
import csv
from pathlib import Path
import os
from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, PatternFill
from openpyxl.utils import get_column_letter

from .config import get_settings
from . import data
from .db import SessionLocal, init_db
from .deps import (
    ROLE_ADMIN,
    assigned_branch_ids,
    can_see_all_branches,
    current_user_to_dict,
    get_current_user,
    get_db,
    require_admin_access,
    require_write_access,
    user_can_access_branch,
)
from .models import (
    CalculatedPrice,
    BusinessList,
    BusinessListItem,
    CompetitorCodeMapping,
    CompetitorPrice,
    CompetitorPriceList,
    CompetitorPriceListItem,
    CompetitorPricePercentile,
    ListItem,
    MarkupRange,
    NoCompetitorMarkupRange,
    BendRange,
    BranchCost,
    BranchStock,
    StockSnapshot,
    StockSnapshotItem,
    Job,
    PriceSourceAccount,
    ParserDailyRun,
    PriceFormat,
    PriceFormatCompetitorAssignment,
    PriceList,
    PricingRule,
    PricingContext,
    PricingWorkflowRun,
    Product,
    ProductExtra,
    ProductRating,
    ProductSubstituteMatch,
    ReferenceUpdateStatus,
    RefreshJob,
    RefreshLock,
    SourceGoodsMatch,
    UniversalList,
    UniversalListPriceFormat,
    Holding,
    Counterparty,
    DeliveryPoint,
    CounterpartyPriceFormat,
    AppUser,
    ManualMatchingAssignment,
    ManualPriceListImport,
    VidmanAccount,
    VidmanCompetitorPriceListSource,
)
from .schemas import (
    CalculatePricesRequest,
    CalculatePricesResponse,
    CreateProductRequest,
    CreateUniversalListRequest,
    CreateUniversalListResponse,
    UploadExcelResponse,
)
from .services.excel_import import import_excel
from .services.pricing import (
    AMBIGUOUS_LIST_TYPES,
    calculate_price_zone,
    resolve_competitor_price,
    calculate_prices,
    get_markup_percent_by_range,
    lowest_available_competitor_price,
    margin_percent_from_price,
    normalize_list_type,
    reference_branch_id_for_price_format,
)
from .services.provisor import (
    ProvisorAuthError,
    ProvisorRequestError,
    get_prices_by_filial_id,
    process_memory_snapshot,
)
from .services.auth import (
    SESSION_COOKIE_NAME,
    create_session,
    revoke_session,
    session_cookie_secure,
    session_lifetime,
    verify_password,
)
from .services.widman_client import WidmanInvalidCredentialsError
from .services.competitor_persist import persist_phcenter_report, persist_provisor_prices
from .services.competitor_price_lists import (
    export_competitor_price_list,
    fingerprint_persisted_price_list_items,
    fingerprint_unified_price_list_items,
    get_competitor_price_list_items,
    import_manual_price_list_excel,
    list_competitor_price_lists,
    mark_unified_price_list_checked,
    save_selected_competitor_price_lists_only,
    set_selected_competitor_price_lists,
    sync_selected_competitor_configs,
    upsert_provisor_price_list,
    upsert_unified_price_list,
)
from .services.competitor_assignments import (
    get_all_assigned_competitor_price_lists,
    get_assigned_competitor_price_lists,
    get_assignment,
    price_format_branch_matches,
    selected_price_format_ids_for_competitor_price_list,
    set_competitor_assignments,
    upsert_assignment,
)
from .services.competitor_coefficients import effective_price_coefficient, validate_price_coefficient
from .services.provisor_identity import assign_primary_goods_id
from .services.matching_cache.lifecycle import matching_cache_status
from .services.manual_matching_assignments import (
    complete_manual_matching_task,
    configured_worker_ids,
    is_global_unmapped,
    lock_manual_matching_task,
    manual_matching_counts,
    reconcile_manual_matching_assignments,
    reopen_manual_matching_task,
    require_manual_task_read,
)
from .services.percentile_export import load_percentile_export_price_cells
from .services.emit_percentile_resolver import global_emit_percentile_rows_count
from .services.sap_export import (
    SAP_MEDIA_TYPE,
    SapExportError,
    build_export as build_sap_export,
    list_versions as list_sap_versions,
    validate_sap_category_payload,
)
from .services.manual_price_list_import import (
    deactivate_manual_price_list,
    delete_manual_price_list,
    fail_manual_import_history,
    import_manual_price_list,
    list_manual_import_errors,
    list_manual_import_history,
    preview_manual_price_list,
)
from .services.vidman_file_import import (
    MAX_VIDMAN_FILE_SIZE_BYTES,
    import_vidman_file,
    import_vidman_multi_source_file,
    preview_vidman_file,
    preview_vidman_multi_source_file,
    set_vidman_update_mode,
)
from .services.price_source_accounts import (
    account_to_dict,
    adapter_for_source,
    credentials_from_row,
    test_account_connection,
    upsert_account,
)
from .services.vidman_orchestrator import refresh_vidman_account_stage43
from .services.price_sources import VidmanPriceService
from .services.provisor_refresh_audit import (
    AUTH_FAILED as PROVISOR_AUDIT_AUTH_FAILED,
    DB_REPLACE_FAILED as PROVISOR_AUDIT_DB_REPLACE_FAILED,
    DOWNLOAD_TIMEOUT as PROVISOR_AUDIT_DOWNLOAD_TIMEOUT,
    SKIPPED_BY_CONFIGURATION as PROVISOR_AUDIT_SKIPPED_BY_CONFIGURATION,
    SKIPPED_DISABLED as PROVISOR_AUDIT_SKIPPED_DISABLED,
    SKIPPED_DUPLICATE as PROVISOR_AUDIT_SKIPPED_DUPLICATE,
    SKIPPED_SIZE_LIMIT as PROVISOR_AUDIT_SKIPPED_SIZE_LIMIT,
    SUCCESS_NONZERO as PROVISOR_AUDIT_SUCCESS_NONZERO,
    SUCCESS_ZERO as PROVISOR_AUDIT_SUCCESS_ZERO,
    UNKNOWN_FAILED as PROVISOR_AUDIT_UNKNOWN_FAILED,
    ProvisorRefreshAudit,
    classify_exception as classify_provisor_audit_exception,
)
from .services.pricing_rules.rules import (
    apply_pricing_rule_to_format,
    copy_pricing_rule,
    delete_pricing_rule,
    get_pricing_rule,
    list_pricing_rules,
    pricing_rule_application_status,
    pricing_rule_to_dict,
    resolve_price_format_pricing_rule,
    upsert_pricing_rule,
)
from .services.pricing_rules.templates import (
    copy_template,
    list_rounding_rules,
    list_templates,
    rounding_to_dict,
    template_to_dict,
    upsert_rounding_rule,
    upsert_template,
)
from .services.products_excel_import import import_products_excel
from .services.products_view import get_products_with_competitor_top5
from .services.universal_list_import import (
    ImportHeaderError,
    ImportRowLimitError,
    business_list_item_to_dict,
    business_list_to_dict,
    import_business_list_excel,
    import_universal_list_excel,
    find_product_by_identifier,
    is_exclude_from_pricing_type,
    max_upload_size_bytes,
    normalize_universal_list_value,
    normalize_universal_list_item_value,
    parse_list_decimal,
    validate_universal_list_price_value,
)
from .timezone import local_display, local_iso, now_kz_naive
from .services.ph_center_top import FarmcenterTopService
from .services.competitor_matching import (
    PROVISOR_REFERENCE_FILIAL_ID,
    PROVISOR_REFERENCE_FILIAL_IDS,
    explain_unmatched_for_price_list,
    explain_vidman_unmatched,
    parse_drug_structure,
    provisor_item_variants,
    rebuild_competitor_prices_for_selected,
)
from .services.competitor_percentiles import (
    recalculate_percentiles_for_price_lists,
)
from .services.percentile_preparation import (
    enqueue_percentile_preparation,
    ensure_percentile_ready_for_generation,
    percentile_preparation_to_dict,
    resume_pending_percentile_preparations,
    retry_waiting_percentile_preparations,
)
from .services.price_formats import (
    allocate_price_format_code,
    cleanup_price_format_owned_rows,
    normalize_price_list_type,
    price_format_business_dependency_counts,
    price_format_delete_preview,
    repair_price_format_generated_code,
)
from .services.competitor_source_config import (
    canonical_competitor_source_key,
    canonical_provisor_source_key,
    emit_display_name_from_source_key,
    ensure_canonical_source_key,
)
from .services.sku import normalize_external_sku, normalize_sku, normalize_sku_variants
from .services.competitors.management import list_competitor_sources
from .services.competitors.identity import canonical_regular_competitor_identity
from .services.competitors.mappings.read_models import (
    delete_substitute_mapping,
    list_competitor_mappings,
)
from .services.competitors.code_mappings import (
    apply_mapping_to_matching_items,
    auto_match_product_catalog_code_mappings,
    find_products_for_mapping,
    list_catalog_code_mappings,
    list_code_mappings,
    list_product_catalog_code_mappings,
    mapping_source_payload,
    mapping_to_dict,
    platform_from_value,
    product_catalog_candidates_for_product,
    provisor_goods_id_from_mapping_keys,
    search_competitor_items_for_mapping as search_competitor_items_for_mapping_service,
    upsert_code_mapping,
)
from .services.competitors.mapping_export import build_sap_provisor_mapping_export
from .services.product_dictionary_matching import (
    CATALOG_PREFIX,
    check_dictionary_mapping_conflict,
    dictionary_candidates,
    dictionary_mapping_source,
)
from .services.provisor_candidate_search import official_external_search, official_product_candidates
from .services.provisor_goods import ProvisorGoodsError
from .services.sap_provisor_matching import (
    SapProvisorQueueUnavailable,
    confirm_sap_provisor_mapping,
    import_sap_matching_payload,
    import_sap_matching_rows,
    list_unmatched_sap_products,
)
from .services.vidman_review_api import (
    approve_review_match,
    list_review_queue,
    mark_review_unmatched,
    reject_review_candidate,
    review_counters,
    review_detail,
    search_internal_products as search_vidman_internal_products,
)
from .services.vidman_internal_coverage_api import (
    approve_internal_coverage,
    internal_coverage_counters,
    internal_coverage_detail,
    list_internal_coverage,
    mark_internal_coverage_no_match,
    reject_internal_coverage_candidate,
)
from .services.competitors.percentiles.read_models import (
    export_percentile_product_rows,
    list_percentile_product_rows,
    list_percentile_sources,
    percentile_coverage_audit,
    percentile_trace,
)
from .services.competitors.percentiles.sources import (
    PERCENTILE_SOURCE_COMPETITOR,
    PERCENTILE_SOURCE_DEFAULT,
    PERCENTILE_SOURCE_EMIT,
    emit_percentile_source_id_aliases,
)
from .services.jobs import create_job, get_active_job, job_to_dict, schedule_job, update_job
from .services.references.batch import import_reference_batch
from .services.references.imports import import_reference_excel
from .services.references.ratings import RATING_DATA_TYPES, import_top_rating_excel
from .services.references.sources import ReferenceFilePayload, make_reference_source
from .services.references.statuses import import_job_to_dict, list_reference_imports, list_reference_statuses, reference_readiness_matrix
from .services.references.templates import build_reference_template, reference_template_filename
from .services.references.types import BRANCHES, REFERENCE_TYPES, USER_SELECTABLE_BRANCHES, branch_display_name, canonical_branch_id
from .services.references.sap_balance import (
    SAP_PLANTS,
    branch_id_for_plant,
    configured_branch_map,
    fetch_balance,
    parse_saved_balance_payload,
)
from .services.references.stock_snapshots import (
    import_sap_balance_payload,
    preview_sap_catalog_registration,
    record_sap_import_failure,
)
from .services.regions import canonical_supported_city_name
from .services.pricing_workflow.analytics import analytics_for_run, build_workflow_analytics
from .services.pricing_workflow.contexts import list_contexts
from .services.pricing_workflow.exports import export_workflow_run
from .services.pricing_workflow.snapshot import loads_snapshot
from .services.pricing_workflow.validation import build_workflow_status
from .services.pricing_workflow.workflow import (
    create_workflow_run,
    list_workflow_competitors,
    list_workflow_price_formats,
    price_format_to_workflow_dict,
    run_to_dict,
)
from .services.pricing_workflow.locks import (
    PricingWorkflowCapacityExceeded,
    PricingWorkflowConflict,
    acquire_transaction_write_locks,
)
from .services.provisor_auto_refresh import (
    active_or_stale_refresh_job,
    all_refresh_targets,
    create_skipped_job,
    emit_scheduler_lock_owner,
    finish_job as finish_refresh_job,
    heartbeat as refresh_job_heartbeat,
    job_owner_token as refresh_job_owner_token,
    latest_refresh_job,
    normalize_mode as normalize_refresh_mode,
    new_owner_token as new_refresh_owner_token,
    release_emit_scheduler_lock,
    release_sap_scheduler_lock,
    release_lock,
    release_scheduler_lock,
    renew_emit_scheduler_lock,
    renew_sap_scheduler_lock,
    renew_global_refresh_lock,
    renew_scheduler_lock,
    refresh_job_to_status,
    release_global_refresh_lock,
    REFRESH_MODE_BUSINESS_RULES as PROVISOR_REFRESH_MODE_BUSINESS_RULES,
    scheduled_refresh_for_local_date,
    selected_refresh_targets,
    start_job as start_refresh_job,
    target_counts as refresh_target_counts,
    try_acquire_emit_scheduler_lock,
    try_acquire_sap_scheduler_lock,
    try_acquire_global_refresh_lock,
    try_acquire_scheduler_lock,
    try_create_refresh_job,
    update_progress_from_result as update_refresh_job_progress,
)
from .services.emit_worker import (
    EmitConfig,
    EmitWorker,
    LOCK_NAME as EMIT_REFRESH_LOCK_NAME,
    active_emit_job,
    configured_filial_ids_for_mode,
    emit_job_to_dict,
    is_emit_plk,
    latest_emit_job,
    list_emit_jobs,
    mark_stale_emit_jobs,
)
from .services.refresh_queue import (
    active_parser_refresh_job,
    active_price_format_refresh_job,
    claim_next_queued_refresh_job,
    create_queued_emit_refresh_job,
    create_queued_price_format_refresh_job,
    create_queued_provisor_auto_refresh_job,
    create_queued_sap_balance_job,
    create_scheduled_sap_balance_job,
    recover_expired_orphan_locks,
    recover_stale_parser_jobs,
)
from .services.parser_daily_orchestrator import (
    create_or_get_daily_run,
    current_business_date,
    daily_run_to_dict,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    force=True,
)
logging.getLogger().setLevel(logging.INFO)
for _logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi", "backend", "backend.app"):
    logging.getLogger(_logger_name).setLevel(logging.INFO)

app = FastAPI(title="aptekaopt-backend", version="0.1.0")
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
_provisor_auto_refresh_scheduler = None
_provisor_auto_refresh_scheduler_token: str | None = None
_provisor_auto_refresh_scheduler_renew_task = None
_emit_refresh_scheduler = None
_emit_refresh_scheduler_token: str | None = None
_emit_refresh_scheduler_renew_task = None
_parser_daily_scheduler = None
_sap_balance_scheduler = None
_sap_balance_scheduler_token: str | None = None
_sap_balance_scheduler_renew_task = None
_emit_worker: EmitWorker | None = None


@app.exception_handler(PricingWorkflowConflict)
async def pricing_workflow_conflict_handler(_request: Request, exc: PricingWorkflowConflict):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(PricingWorkflowCapacityExceeded)
async def pricing_workflow_capacity_handler(_request: Request, exc: PricingWorkflowCapacityExceeded):
    return JSONResponse(status_code=503, content={"detail": str(exc)})

settings = get_settings()
PRICE_LISTS_FETCH_TIMEOUT_SECONDS = 30
PRICE_LIST_FETCH_TIMEOUT_SECONDS = 30
PROVISOR_PRICE_TOTAL_TIMEOUT_SECONDS = int(os.getenv("PROVISOR_PRICE_TOTAL_TIMEOUT_SECONDS", "120"))
PRICE_LIST_REFRESH_TTL = timedelta(hours=2)
PROVISOR_PRICE_UNHEALTHY_TIMEOUTS = 3
PROVISOR_PRICE_UNHEALTHY_SKIP_FOR = timedelta(hours=6)
DEFAULT_PROVISOR_EXCLUDED_FILIAL_IDS = "1052,1076,1106,1107,1108,1111,1114,1149,1049"
_provisor_price_health: dict[tuple[str, str], dict[str, object]] = {}


def _process_role() -> str:
    return settings.process_role


def _startup_runs_web_initialization() -> bool:
    return _process_role() in {"all", "web"}


def _startup_runs_parser_recovery() -> bool:
    return _process_role() in {"all", "worker"}


def _startup_runs_percentile_preparation_recovery() -> bool:
    # Percentile preparation is pricing/database work, not parser temp-file work.
    # Keep it with the HTTP/pricing side for Stage 1; ALL preserves legacy behavior.
    return _process_role() in {"all", "web"}


def _startup_runs_parser_schedulers() -> bool:
    return _process_role() in {"all", "worker"}


def _timing(operation: str, step: str, started_at: float) -> None:
    logger.info("[TIMING] operation=%s step=%s elapsed_ms=%s", operation, step, round((time.perf_counter() - started_at) * 1000, 2))


def _mapping_confirm_timing(
    stage: str,
    started_at: float,
    *,
    platform: str,
    product_id: int | None,
    goods_id: int | None,
    affected_rows: int | None = None,
) -> None:
    logger.info(
        "[MAPPING_CONFIRM_TIMING] stage=%s elapsed_sec=%.6f platform=%s product_id=%s goods_id=%s affected_rows=%s",
        stage,
        time.perf_counter() - started_at,
        platform,
        product_id,
        goods_id,
        affected_rows,
    )


def _provisor_health_key(account_id: object, filial_id: object) -> tuple[str, str]:
    return str(account_id or ""), str(filial_id or "")


def _is_provisor_price_unhealthy(*, account_id: object, filial_id: object) -> datetime | None:
    key = _provisor_health_key(account_id, filial_id)
    state = _provisor_price_health.get(key)
    if not state:
        return None
    skip_until = state.get("skip_until")
    if isinstance(skip_until, datetime) and skip_until > now_kz_naive():
        return skip_until
    if isinstance(skip_until, datetime):
        _provisor_price_health.pop(key, None)
    return None


def _record_provisor_price_success(*, account_id: object, filial_id: object) -> None:
    _provisor_price_health.pop(_provisor_health_key(account_id, filial_id), None)


def _record_provisor_price_timeout(*, account_id: object, filial_id: object) -> datetime | None:
    key = _provisor_health_key(account_id, filial_id)
    state = _provisor_price_health.setdefault(key, {"timeouts": 0})
    timeouts = int(state.get("timeouts") or 0) + 1
    state["timeouts"] = timeouts
    if timeouts >= PROVISOR_PRICE_UNHEALTHY_TIMEOUTS:
        skip_until = now_kz_naive() + PROVISOR_PRICE_UNHEALTHY_SKIP_FOR
        state["skip_until"] = skip_until
        return skip_until
    return None


def _parse_id_set(raw: object) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        values = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(x).strip() for x in raw]
    else:
        values = [str(raw).strip()]
    return {str(int(x)) for x in values if x and x.lstrip("-").isdigit()}


def _payload_id_set(payload: dict, *keys: str) -> set[str]:
    for key in keys:
        if key in payload:
            return _parse_id_set(payload.get(key))
    return set()


def _refresh_source_from_payload(payload: dict) -> str:
    source = str(payload.get("source") or payload.get("sourceType") or payload.get("source_type") or "all").strip().lower()
    if source not in {"provisor", "vidman", "all"}:
        raise HTTPException(status_code=400, detail="source must be one of: provisor, vidman, all")
    return source


def _refresh_job_type(source: str) -> str:
    return f"refresh_price_lists:{source}"


def _refresh_job_key(format_code: str, source: str) -> str:
    return f"refresh:{format_code}:{source}"


def _get_any_active_refresh_job(db: Session, format_code: str) -> Job | None:
    for source in ("all", "provisor", "vidman"):
        job = get_active_job(db=db, job_type=_refresh_job_type(source), format_code=format_code)
        if job is not None:
            return job
    return get_active_job(db=db, job_type="refresh_price_lists", format_code=format_code)


def _provisor_excluded_filial_ids(account_config: dict[str, object] | None = None) -> set[str]:
    ids = _parse_id_set(os.getenv("PROVISOR_EXCLUDED_FILIAL_IDS", DEFAULT_PROVISOR_EXCLUDED_FILIAL_IDS))
    ids.update(_parse_id_set(os.getenv("EMIT_FILIAL_IDS", ",".join(str(x) for x in settings.emit_filial_ids))))
    config = account_config or {}
    for key in ("excludedFilialIds", "excluded_filial_ids", "heavyFilialIds", "heavy_filial_ids"):
        ids.update(_parse_id_set(config.get(key)))
    return ids


def _bench_float(value: object, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return round(float(value), 6)
    except Exception:
        return default


def _bench_int_or_none(value: object) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except Exception:
        return None


def _identity_map_size(db: Session | None) -> int | None:
    if db is None:
        return None
    try:
        return len(db.identity_map)
    except Exception:
        return None


def _session_size(db: Session | None, name: str) -> int | None:
    if db is None:
        return None
    try:
        return len(getattr(db, name))
    except Exception:
        return None


def _python_memory_snapshot() -> tuple[float | None, float | None]:
    try:
        if not tracemalloc.is_tracing():
            return None, None
        current, peak = tracemalloc.get_traced_memory()
        return round(current / (1024 * 1024), 2), round(peak / (1024 * 1024), 2)
    except Exception:
        return None, None


def _alive_async_tasks() -> int | None:
    try:
        return sum(1 for task in asyncio.all_tasks() if not task.done())
    except Exception:
        return None


def _record_provisor_plk_memory(
    benchmark: dict[str, object] | None,
    *,
    stage: str,
    db: Session | None = None,
    rows: int | None = None,
    decoded_rows: int | None = None,
    normalized_rows: int | None = None,
    mapping_rows: int | None = None,
    results_entries: int | None = None,
    status_results_entries: int | None = None,
    manufacturer_cache_size: int | None = None,
    product_cache_size: int | None = None,
    match_cache_size: int | None = None,
) -> dict[str, object]:
    started_at = time.perf_counter()
    memory = process_memory_snapshot()
    rss_mb = memory.get("rss_mb")
    python_current_mb, python_peak_mb = _python_memory_snapshot()
    identity_map_size = _identity_map_size(db)
    if benchmark is not None:
        benchmark[f"rss_{stage}_mb"] = rss_mb
        benchmark[f"identity_map_{stage}"] = identity_map_size
        benchmark[f"python_current_{stage}_mb"] = python_current_mb
        benchmark[f"python_peak_{stage}_mb"] = python_peak_mb
    payload = {
        "account_id": benchmark.get("account_id") if benchmark else None,
        "external_price_list_id": str((benchmark or {}).get("filial_id") or (benchmark or {}).get("price_list_id") or ""),
        "filial_id": str((benchmark or {}).get("filial_id") or (benchmark or {}).get("price_list_id") or ""),
        "stage": stage,
        "rows": rows,
        "rss_mb": rss_mb,
        "python_current_mb": python_current_mb,
        "python_peak_mb": python_peak_mb,
        "identity_map_size": identity_map_size,
        "session_new": _session_size(db, "new"),
        "session_dirty": _session_size(db, "dirty"),
        "session_deleted": _session_size(db, "deleted"),
        "decoded_rows": decoded_rows,
        "normalized_rows": normalized_rows if normalized_rows is not None else rows,
        "mapping_rows": mapping_rows,
        "results_entries": results_entries,
        "status_results_entries": status_results_entries,
        "manufacturer_cache_size": manufacturer_cache_size,
        "product_cache_size": product_cache_size,
        "match_cache_size": match_cache_size,
        "alive_async_tasks": _alive_async_tasks(),
        "elapsed_ms": round((time.perf_counter() - started_at) * 1000, 2),
    }
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    logger.info("[PROVISOR_MEMORY] %s", serialized)
    logger.info("[PROVISOR_PLK_MEMORY] %s", serialized)
    return payload


def _release_provisor_result_payload(
    result: dict,
    benchmark: dict[str, object] | None,
    *,
    db: Session,
) -> None:
    items = result.get("items")
    rows = len(items) if isinstance(items, list) else 0
    price_list = result.get("priceList")
    if price_list is not None:
        result["priceListId"] = str(getattr(price_list, "price_list_id", "") or "")
    result["itemsCount"] = rows
    result["rows"] = rows
    if isinstance(items, list):
        items.clear()
    result["items"] = []
    result.pop("priceList", None)
    _record_provisor_plk_memory(benchmark, stage="after_cleanup", db=db, rows=rows)


def _provisor_result_summary(result: dict, *, account_id: int, source_type: str) -> dict[str, object]:
    price_list = result.get("priceList")
    items = result.get("items")
    items_count = int(result.get("itemsCount") or 0)
    if not items_count and isinstance(items, list):
        items_count = len(items)
    price_list_id = str(getattr(price_list, "price_list_id", "") or result.get("priceListId") or "")
    return {
        "ok": bool(result.get("ok")),
        "sourceType": source_type,
        "accountId": account_id,
        "priceListId": price_list_id,
        "external_price_list_id": price_list_id,
        "rows": items_count,
        "itemsCount": items_count,
        "elapsed_ms": float(result.get("elapsed_ms") or 0),
        "status": "ok" if result.get("ok") else (
            "timeout" if result.get("timeout") else "skipped" if result.get("skipped") else "error"
        ),
        "http_status": result.get("http_status"),
        "timeout": bool(result.get("timeout")),
        "skipped": bool(result.get("skipped")),
        "skipped_unchanged": bool(result.get("skipped_unchanged")),
        "skipped_heavy": bool(result.get("skipped_heavy")),
        "duplicate": bool(result.get("duplicate")),
        "error": str(result.get("error") or ""),
        "localItemsCount": int(result.get("localItemsCount") or 0),
        "skippedInfo": result.get("skippedInfo") or None,
    }


def _log_provisor_plk_benchmark(benchmark: dict[str, object] | None) -> dict[str, object]:
    data = dict(benchmark or {})
    if data.get("_queued_at_perf") is not None:
        data["total_sec"] = round(time.perf_counter() - float(data["_queued_at_perf"]), 6)
    payload = {
        "account_id": data.get("account_id"),
        "filial_id": str(data.get("filial_id") or data.get("price_list_id") or ""),
        "price_list_id": str(data.get("price_list_id") or data.get("filial_id") or ""),
        "queue_wait_sec": _bench_float(data.get("queue_wait_sec")),
        "auth_sec": _bench_float(data.get("auth_sec")),
        "http_sec": _bench_float(data.get("http_sec")),
        "pool_wait_sec": _bench_float(data.get("pool_wait_sec")) if data.get("pool_wait_sec") is not None else None,
        "http_attempt_count": int(data.get("http_attempt_count") or 0),
        "auth_retry_count": int(data.get("auth_retry_count") or 0),
        "connection_reuse_scope": str(data.get("connection_reuse_scope") or ""),
        "response_bytes": _bench_int_or_none(data.get("response_bytes")),
        "json_decode_sec": _bench_float(data.get("json_decode_sec")),
        "normalize_sec": _bench_float(data.get("normalize_sec")),
        "fingerprint_sec": _bench_float(data.get("fingerprint_sec")),
        "items_received": int(data.get("items_received") or 0),
        "db_existing_match_sec": _bench_float(data.get("db_existing_match_sec")),
        "db_delete_sec": _bench_float(data.get("db_delete_sec")),
        "db_prepare_sec": _bench_float(data.get("db_prepare_sec")),
        "raw_json_serialize_sec": _bench_float(data.get("raw_json_serialize_sec")),
        "db_insert_sec": _bench_float(data.get("db_insert_sec")),
        "db_flush_sec": _bench_float(data.get("db_flush_sec")),
        "db_commit_sec": _bench_float(data.get("db_commit_sec")),
        "db_total_sec": _bench_float(data.get("db_total_sec")),
        "download_sec": _bench_float(data.get("http_sec")),
        "decode_sec": _bench_float(data.get("json_decode_sec")),
        "persist_sec": _bench_float(data.get("persist_sec")),
        "relink_sec": _bench_float(data.get("relink_sec")),
        "materialize_prices_sec": _bench_float(data.get("materialize_prices_sec")),
        "counters_sec": _bench_float(data.get("counters_sec")),
        "cleanup_sec": _bench_float(data.get("cleanup_sec")),
        "total_sec": _bench_float(data.get("total_sec")),
        "outcome": str(data.get("outcome") or ""),
        "skip_reason": str(data.get("skip_reason") or ""),
        "rss_before_fetch_mb": data.get("rss_before_fetch_mb"),
        "rss_after_http_decode_mb": data.get("rss_after_http_decode_mb"),
        "rss_after_normalization_mb": data.get("rss_after_normalization_mb"),
        "rss_after_db_persist_mb": data.get("rss_after_db_persist_mb"),
        "rss_before_db_replacement_mb": data.get("rss_before_db_replacement_mb"),
        "rss_after_insert_mb": data.get("rss_after_insert_mb"),
        "rss_after_flush_mb": data.get("rss_after_flush_mb"),
        "rss_after_commit_mb": data.get("rss_after_commit_mb"),
        "rss_after_cleanup_mb": data.get("rss_after_cleanup_mb"),
        "peak_rss_mb": max(
            (float(data[key]) for key in (
                "rss_before_fetch_mb", "rss_after_http_decode_mb", "rss_after_normalization_mb",
                "rss_after_db_persist_mb", "rss_after_cleanup_mb",
            ) if data.get(key) is not None), default=None,
        ),
        "identity_map_before_db_replacement": data.get("identity_map_before_db_replacement"),
        "identity_map_after_insert": data.get("identity_map_after_insert"),
        "identity_map_after_flush": data.get("identity_map_after_flush"),
        "identity_map_after_commit": data.get("identity_map_after_commit"),
        "identity_map_after_cleanup": data.get("identity_map_after_cleanup"),
        "max_insert_batch_size": int(data.get("max_insert_batch_size") or 0),
    }
    logger.info("[PROVISOR_PLK_BENCHMARK] %s", json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return payload


def _is_price_source_auth_failure(exc: BaseException) -> bool:
    if isinstance(exc, ProvisorAuthError):
        return True
    message = str(exc or "").strip().lower()
    return any(
        marker in message
        for marker in (
            "http 401",
            "http 403",
            "token/createall failed",
            "token/update failed",
            "empty tokens",
            "login",
            "password",
        )
    )


def _aggregate_provisor_benchmarks(
    benchmarks: list[dict[str, object]],
    *,
    wall_clock_sec: float,
    discovered: int,
    percentile_total_sec: float = 0.0,
) -> dict[str, object]:
    def total(key: str) -> float:
        return round(sum(_bench_float(row.get(key)) for row in benchmarks), 6)

    def count_outcome(*outcomes: str) -> int:
        expected = set(outcomes)
        return sum(1 for row in benchmarks if str(row.get("outcome") or "") in expected)

    rss_keys = [
        "rss_before_fetch_mb",
        "rss_after_http_decode_mb",
        "rss_after_normalization_mb",
        "rss_after_db_persist_mb",
        "rss_before_db_replacement_mb",
        "rss_after_insert_mb",
        "rss_after_flush_mb",
        "rss_after_commit_mb",
        "rss_after_cleanup_mb",
    ]
    rss_values = [
        float(row[key])
        for row in benchmarks
        for key in rss_keys
        if row.get(key) is not None
    ]
    top = sorted(
        benchmarks,
        key=lambda row: _bench_float(row.get("total_sec")),
        reverse=True,
    )[:10]
    return {
        "note": "Summed task timings may exceed wall-clock time when concurrency is enabled.",
        "total_plks_discovered": discovered,
        "attempted": len(benchmarks),
        "refreshed": count_outcome("refreshed"),
        "unchanged": count_outcome("unchanged"),
        "skipped": count_outcome("skipped", "timeout"),
        "failed": count_outcome("failed"),
        "total_items_received": sum(int(row.get("items_received") or 0) for row in benchmarks),
        "total_response_bytes": sum(int(row.get("response_bytes") or 0) for row in benchmarks if row.get("response_bytes") is not None),
        "total_queue_wait_sec": total("queue_wait_sec"),
        "total_http_sec": total("http_sec"),
        "total_decode_sec": total("decode_sec"),
        "total_normalize_sec": total("normalize_sec"),
        "total_fingerprint_sec": total("fingerprint_sec"),
        "total_persist_sec": total("persist_sec"),
        "total_relink_sec": total("relink_sec"),
        "total_materialize_prices_sec": total("materialize_prices_sec"),
        "total_counters_sec": total("counters_sec"),
        "total_commit_sec": total("db_commit_sec"),
        "total_cleanup_sec": total("cleanup_sec"),
        "total_pool_wait_sec": total("pool_wait_sec"),
        "total_http_attempts": sum(int(row.get("http_attempt_count") or 0) for row in benchmarks),
        "total_auth_retries": sum(int(row.get("auth_retry_count") or 0) for row in benchmarks),
        "total_normalization_sec": total("normalize_sec"),
        "total_db_sec": total("db_total_sec"),
        "total_percentile_sec": round(percentile_total_sec or total("percentile_sec"), 6),
        "peak_rss_mb": round(max(rss_values), 2) if rss_values else None,
        "last_cleanup_rss_mb": next(
            (
                row.get("rss_after_cleanup_mb")
                for row in reversed(benchmarks)
                if row.get("rss_after_cleanup_mb") is not None
            ),
            None,
        ),
        "wall_clock_refresh_sec": round(wall_clock_sec, 6),
        "top_10_slowest_plks": [
            {
                "account_id": row.get("account_id"),
                "filial_id": str(row.get("filial_id") or row.get("price_list_id") or ""),
                "price_list_id": str(row.get("price_list_id") or row.get("filial_id") or ""),
                "total_sec": _bench_float(row.get("total_sec")),
                "outcome": str(row.get("outcome") or ""),
                "skip_reason": str(row.get("skip_reason") or ""),
            }
            for row in top
        ],
    }

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins if settings.environment != "dev" else ["*"],
    allow_credentials=True,
    allow_methods=["*"] ,
    allow_headers=["*"] ,
)


def _env_flag(name: str) -> bool:
    v = os.getenv(name)
    if v is None:
        return False
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except Exception:
        return max(minimum, default)


def _seed_price_formats_if_missing() -> None:
    # Dev convenience: ensure at least a couple of price formats exist,
    # otherwise the UI cannot start.
    # Can be disabled via DISABLE_AUTO_SEED=1.
    if settings.environment == "prod":
        return
    if _env_flag("DISABLE_AUTO_SEED"):
        return

    from .db import SessionLocal

    try:
        with SessionLocal() as db:
            existing_codes = set(db.execute(select(PriceFormat.code)).scalars().all())
            to_add = [x for x in data.PRICE_FORMATS if x.get("code") and x["code"] not in existing_codes]
            if not to_add:
                return

            for x in to_add:
                db.add(
                    PriceFormat(
                        code=str(x.get("code", "")).strip(),
                        name=str(x.get("name", "")).strip(),
                        branch=str(x.get("branch", "")).strip(),
                    )
                )
            db.commit()
    except Exception:
        # Do not prevent service startup in dev; just log.
        import traceback

        traceback.print_exc()


def _validate_parser_daily_scheduler_configuration(*, role: str | None = None) -> None:
    process_role = role or _process_role()
    if not settings.parser_daily_schedule_enabled:
        return
    conflicts: list[str] = []
    if settings.provisor_auto_refresh_enabled:
        conflicts.append("PROVISOR_AUTO_REFRESH_ENABLED")
    if settings.emit_worker_enabled:
        conflicts.append("EMIT_WORKER_ENABLED")
    if conflicts:
        logger.error(
            "[PARSER_DAILY_SCHEDULER] legacy_schedule_conflict flags=%s role=%s",
            ",".join(conflicts),
            process_role,
        )
        raise RuntimeError(
            "PARSER_DAILY_SCHEDULE_ENABLED cannot be combined with legacy " + " or ".join(conflicts)
        )
    if process_role == "all":
        logger.error("[PARSER_DAILY_SCHEDULER] unsupported_process_role role=all")
        raise RuntimeError(
            "PARSER_DAILY_SCHEDULE_ENABLED requires PROCESS_ROLE=worker; PROCESS_ROLE=all is not supported"
        )


@app.on_event("startup")
async def _startup() -> None:
    if _process_role() == "worker":
        raise RuntimeError("PROCESS_ROLE=worker must be started with: python -m app.worker")
    _validate_parser_daily_scheduler_configuration()
    logger.info("[PROCESS_ROLE] role=%s startup=fastapi", _process_role())
    if settings.parser_daily_schedule_enabled and _process_role() == "web":
        logger.info("[PARSER_DAILY_SCHEDULER] enabled=true registration=skipped role=web")
    try:
        if _startup_runs_web_initialization():
            init_db()
            _seed_price_formats_if_missing()
        if _startup_runs_parser_recovery():
            with SessionLocal() as db:
                mark_stale_emit_jobs(db, config=EmitConfig.from_settings(settings))
        if _startup_runs_percentile_preparation_recovery():
            with SessionLocal() as db:
                resume_pending_percentile_preparations(db=db, start_worker=True)
                retry_waiting_percentile_preparations(db=db, start_worker=True)
        if _startup_runs_parser_schedulers():
            _start_provisor_auto_refresh_scheduler()
            _start_emit_refresh_scheduler()
        else:
            logger.info("[PROCESS_ROLE] role=%s parser schedulers disabled", _process_role())
    except Exception as exc:
        # In production deployments (e.g., Railway) the database might be configured
        # after the first deploy or might be temporarily unavailable.
        # We prefer the service to come up (serve UI + mock data) and log the error.
        import traceback

        traceback.print_exc()
        if str(exc).startswith("Production auth schema is not ready"):
            raise
        if settings.environment != "prod":
            raise


def _worker_startup() -> None:
    if _process_role() != "worker":
        raise RuntimeError("app.worker requires PROCESS_ROLE=worker")
    logger.info("[PROCESS_ROLE] role=%s startup=worker", _process_role())
    _validate_parser_daily_scheduler_configuration()
    try:
        with SessionLocal() as db:
            recover_stale_parser_jobs(
                db,
                stale_heartbeat_seconds=settings.parser_worker_stale_heartbeat_seconds,
                emit_config=EmitConfig.from_settings(settings),
            )
            recover_expired_orphan_locks(db)
        _start_provisor_auto_refresh_scheduler()
        _start_emit_refresh_scheduler()
        _start_parser_daily_scheduler()
        _start_sap_balance_scheduler()
    except Exception:
        import traceback

        traceback.print_exc()
        if settings.environment != "prod":
            raise


def _worker_shutdown() -> None:
    _shutdown_sap_balance_scheduler()
    _shutdown_parser_daily_scheduler()
    _shutdown_provisor_auto_refresh_scheduler()
    _shutdown_emit_refresh_scheduler()


def _start_provisor_auto_refresh_scheduler() -> None:
    global _provisor_auto_refresh_scheduler, _provisor_auto_refresh_scheduler_token, _provisor_auto_refresh_scheduler_renew_task
    if settings.environment != "prod":
        logger.info("[PROVISOR_AUTO_REFRESH] scheduler disabled: environment=%s", settings.environment)
        return
    if not settings.provisor_auto_refresh_enabled:
        logger.info("[PROVISOR_AUTO_REFRESH] scheduler disabled by PROVISOR_AUTO_REFRESH_ENABLED=false")
        return
    if _provisor_auto_refresh_scheduler is not None:
        return
    owner_token = new_refresh_owner_token()
    with SessionLocal() as db:
        if not try_acquire_scheduler_lock(db, owner_token=owner_token):
            logger.info("[PROVISOR_AUTO_REFRESH] scheduler not started: another process owns scheduler lease")
            return
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
    except Exception:
        with SessionLocal() as db:
            release_scheduler_lock(db, owner_token=owner_token)
        logger.exception("[PROVISOR_AUTO_REFRESH] APScheduler is not installed; scheduler not started")
        return
    mode = normalize_refresh_mode(settings.provisor_auto_refresh_mode)
    scheduler_timezone = settings.provisor_auto_refresh_timezone
    trigger = CronTrigger.from_crontab(settings.provisor_auto_refresh_cron, timezone=scheduler_timezone)
    scheduler = AsyncIOScheduler(timezone=scheduler_timezone)
    scheduler.add_job(
        _run_scheduled_provisor_refresh,
        trigger=trigger,
        kwargs={"mode": mode},
        id="provisor_auto_refresh",
        name="Provisor PLK auto refresh",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
        replace_existing=True,
    )
    scheduler.start()
    _provisor_auto_refresh_scheduler = scheduler
    _provisor_auto_refresh_scheduler_token = owner_token
    try:
        _provisor_auto_refresh_scheduler_renew_task = _create_task_on_running_loop(_renew_provisor_scheduler_ownership, owner_token)
    except RuntimeError:
        logger.warning("[PROVISOR_AUTO_REFRESH] scheduler ownership renew task not started: no running event loop")
    logger.info(
        "[PROVISOR_AUTO_REFRESH] scheduler started class=%s executor=%s cron=%s timezone=%s mode=%s "
        "now=%s next_run=%s async_job=%s owner=%s max_parallel_accounts=%s max_parallel_plk=%s",
        scheduler.__class__.__name__,
        scheduler._executors.get("default").__class__.__name__ if getattr(scheduler, "_executors", None) else "unknown",
        settings.provisor_auto_refresh_cron,
        scheduler_timezone,
        mode,
        _scheduler_now_iso(scheduler_timezone),
        _scheduler_next_run_iso(scheduler, "provisor_auto_refresh"),
        iscoroutinefunction(_run_scheduled_provisor_refresh),
        owner_token,
        settings.provisor_auto_refresh_max_parallel_accounts,
        settings.provisor_auto_refresh_max_parallel_plk,
    )


async def _renew_provisor_scheduler_ownership(owner_token: str) -> None:
    global _provisor_auto_refresh_scheduler
    while True:
        await asyncio.sleep(30)
        with SessionLocal() as db:
            renewed = renew_scheduler_lock(db, owner_token=owner_token)
        if renewed:
            continue
        logger.error("[PROVISOR_AUTO_REFRESH] scheduler lease lost; shutting down local scheduler")
        scheduler = _provisor_auto_refresh_scheduler
        if scheduler is not None:
            scheduler.shutdown(wait=False)
            _provisor_auto_refresh_scheduler = None
        return


@app.on_event("shutdown")
def _shutdown() -> None:
    if _startup_runs_parser_schedulers():
        _shutdown_provisor_auto_refresh_scheduler()
        _shutdown_emit_refresh_scheduler()


def _shutdown_provisor_auto_refresh_scheduler() -> None:
    global _provisor_auto_refresh_scheduler, _provisor_auto_refresh_scheduler_token, _provisor_auto_refresh_scheduler_renew_task
    if _provisor_auto_refresh_scheduler_renew_task is not None:
        _provisor_auto_refresh_scheduler_renew_task.cancel()
        _provisor_auto_refresh_scheduler_renew_task = None
    if _provisor_auto_refresh_scheduler is not None:
        _provisor_auto_refresh_scheduler.shutdown(wait=False)
        _provisor_auto_refresh_scheduler = None
        logger.info("[PROVISOR_AUTO_REFRESH] scheduler shutdown")
    if _provisor_auto_refresh_scheduler_token:
        with SessionLocal() as db:
            release_scheduler_lock(db, owner_token=_provisor_auto_refresh_scheduler_token)
        _provisor_auto_refresh_scheduler_token = None


def _emit_worker_instance() -> EmitWorker:
    global _emit_worker
    if _emit_worker is None:
        _emit_worker = EmitWorker(session_factory=SessionLocal, config=EmitConfig.from_settings(settings))
    return _emit_worker


def _scheduler_now_iso(timezone_name: str) -> str:
    try:
        return datetime.now(ZoneInfo(str(timezone_name))).isoformat()
    except Exception:
        return datetime.now().isoformat()


def _scheduler_next_run_iso(scheduler, job_id: str) -> str:
    try:
        job = scheduler.get_job(job_id)
        next_run = getattr(job, "next_run_time", None)
        return next_run.isoformat() if next_run else ""
    except Exception:
        return ""


def _scheduler_loop_info() -> tuple[bool, int | None]:
    try:
        loop = asyncio.get_running_loop()
        return loop.is_running(), id(loop)
    except RuntimeError:
        return False, None


def _create_task_on_running_loop(coro_func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return loop.create_task(coro_func(*args, **kwargs))


def _parser_daily_local_now(now: datetime | None = None) -> datetime:
    timezone = ZoneInfo(settings.app_timezone)
    if now is None:
        return datetime.now(timezone)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone)
    return now.astimezone(timezone)


def _trigger_parser_daily_run(
    *,
    trigger_source: str,
    requested_by: str,
    now: datetime | None = None,
) -> tuple[ParserDailyRun | None, bool, date, str]:
    local_now = _parser_daily_local_now(now)
    business_date = current_business_date(settings, now=local_now)
    until_date = settings.parser_daily_schedule_until_date
    if until_date is not None and business_date > until_date:
        logger.info(
            "[PARSER_DAILY_SCHEDULER] trigger_skipped reason=after_until_date business_date=%s until_date=%s source=%s",
            business_date.isoformat(),
            until_date.isoformat(),
            trigger_source,
        )
        return None, False, business_date, "after_until_date"
    with SessionLocal() as db:
        row, created = create_or_get_daily_run(
            db,
            business_date=business_date,
            requested_by=requested_by,
            trigger_source=trigger_source,
        )
        run_id = int(row.id)
    logger.info(
        "[PARSER_DAILY_SCHEDULER] trigger_completed source=%s business_date=%s daily_run_id=%s result=%s",
        trigger_source,
        business_date.isoformat(),
        run_id,
        "created" if created else "reused",
    )
    return row, created, business_date, ""


async def _run_scheduled_parser_daily() -> None:
    local_now = _parser_daily_local_now()
    logger.info(
        "[PARSER_DAILY_SCHEDULER] scheduled_trigger_fired business_date=%s timezone=%s",
        current_business_date(settings, now=local_now).isoformat(),
        settings.app_timezone,
    )
    _trigger_parser_daily_run(
        trigger_source="scheduled",
        requested_by="scheduler",
        now=local_now,
    )


def _latest_parser_daily_fire_today(trigger, *, now: datetime) -> datetime | None:
    local_now = _parser_daily_local_now(now)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    cursor = day_start - timedelta(microseconds=1)
    previous = None
    latest = None
    for _ in range(1500):
        candidate = trigger.get_next_fire_time(previous, cursor)
        if candidate is None or candidate > local_now or candidate.date() != local_now.date():
            break
        latest = candidate
        previous = candidate
        cursor = candidate
    return latest


def _run_parser_daily_startup_catchup(trigger, *, now: datetime | None = None) -> None:
    local_now = _parser_daily_local_now(now)
    business_date = current_business_date(settings, now=local_now)
    until_date = settings.parser_daily_schedule_until_date
    if until_date is not None and business_date > until_date:
        logger.info(
            "[PARSER_DAILY_SCHEDULER] catchup_skipped reason=after_until_date business_date=%s until_date=%s",
            business_date.isoformat(),
            until_date.isoformat(),
        )
        return
    with SessionLocal() as db:
        existing_id = db.execute(
            select(ParserDailyRun.id).where(ParserDailyRun.business_date == business_date)
        ).scalar()
    if existing_id is not None:
        logger.info(
            "[PARSER_DAILY_SCHEDULER] catchup_skipped reason=daily_run_exists business_date=%s daily_run_id=%s",
            business_date.isoformat(),
            existing_id,
        )
        return
    scheduled_fire = _latest_parser_daily_fire_today(trigger, now=local_now)
    if scheduled_fire is None:
        logger.info(
            "[PARSER_DAILY_SCHEDULER] catchup_skipped reason=scheduled_time_not_passed business_date=%s",
            business_date.isoformat(),
        )
        return
    delay_hours = max(0.0, (local_now - scheduled_fire).total_seconds() / 3600)
    if delay_hours > settings.parser_daily_catchup_max_hours:
        logger.info(
            "[PARSER_DAILY_SCHEDULER] catchup_skipped reason=outside_window business_date=%s delay_hours=%.3f max_hours=%s",
            business_date.isoformat(),
            delay_hours,
            settings.parser_daily_catchup_max_hours,
        )
        return
    logger.info(
        "[PARSER_DAILY_SCHEDULER] catchup_trigger business_date=%s scheduled_time=%s delay_hours=%.3f",
        business_date.isoformat(),
        scheduled_fire.isoformat(),
        delay_hours,
    )
    _trigger_parser_daily_run(
        trigger_source="catchup",
        requested_by="scheduler-catchup",
        now=local_now,
    )


def _start_parser_daily_scheduler() -> None:
    global _parser_daily_scheduler
    if not settings.parser_daily_schedule_enabled:
        logger.info("[PARSER_DAILY_SCHEDULER] enabled=false registration=skipped role=%s", _process_role())
        return
    if _process_role() != "worker":
        logger.info("[PARSER_DAILY_SCHEDULER] enabled=true registration=skipped role=%s", _process_role())
        return
    _validate_parser_daily_scheduler_configuration()
    if _parser_daily_scheduler is not None:
        return
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    timezone_name = settings.app_timezone
    trigger = CronTrigger.from_crontab(settings.parser_daily_schedule_cron, timezone=timezone_name)
    scheduler = AsyncIOScheduler(timezone=timezone_name)
    scheduler.add_job(
        _run_scheduled_parser_daily,
        trigger=trigger,
        id="parser_daily_morning",
        name="Parser daily morning orchestration trigger",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
        replace_existing=True,
    )
    scheduler.start()
    _parser_daily_scheduler = scheduler
    logger.info(
        "[PARSER_DAILY_SCHEDULER] enabled=true registration=started cron=%s timezone=%s next_run=%s",
        settings.parser_daily_schedule_cron,
        timezone_name,
        _scheduler_next_run_iso(scheduler, "parser_daily_morning"),
    )
    try:
        _run_parser_daily_startup_catchup(trigger)
    except Exception:
        logger.exception("[PARSER_DAILY_SCHEDULER] catchup_failed")


def _shutdown_parser_daily_scheduler() -> None:
    global _parser_daily_scheduler
    if _parser_daily_scheduler is None:
        return
    _parser_daily_scheduler.shutdown(wait=False)
    _parser_daily_scheduler = None
    logger.info("[PARSER_DAILY_SCHEDULER] scheduler_shutdown")


async def _queue_scheduled_sap_balance() -> None:
    if not settings.sap_balance_enabled or not settings.sap_balance_schedule_enabled:
        return
    business_date = current_business_date(settings, now=_parser_daily_local_now())
    plant_branches = [(row.plant, branch_id_for_plant(settings, row.plant)) for row in SAP_PLANTS]
    with SessionLocal() as db:
        job = create_scheduled_sap_balance_job(
            db,
            plant_branches=plant_branches,
            business_date=business_date,
            requested_by="scheduler",
        )
    logger.info(
        "[SAP_BALANCE_SCHEDULER] enqueue_result=%s business_date=%s job_id=%s branches=%s",
        "queued" if job is not None else "already_reserved",
        business_date.isoformat(),
        getattr(job, "id", None),
        len(plant_branches),
    )


def _start_sap_balance_scheduler() -> None:
    global _sap_balance_scheduler, _sap_balance_scheduler_token, _sap_balance_scheduler_renew_task
    if not settings.sap_balance_enabled or not settings.sap_balance_schedule_enabled:
        logger.info("[SAP_BALANCE_SCHEDULER] enabled=false")
        return
    if _process_role() != "worker" or _sap_balance_scheduler is not None:
        return
    owner_token = new_refresh_owner_token()
    with SessionLocal() as db:
        if not try_acquire_sap_scheduler_lock(db, owner_token=owner_token):
            logger.info("[SAP_BALANCE_SCHEDULER] registration=skipped reason=lease_owned")
            return
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger

        scheduler = AsyncIOScheduler(timezone=settings.app_timezone)
        scheduler.add_job(
            _queue_scheduled_sap_balance,
            trigger=CronTrigger.from_crontab(settings.sap_balance_cron, timezone=settings.app_timezone),
            id="sap_balance_daily",
            name="SAP GetBalance daily stock refresh",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
            replace_existing=True,
        )
        scheduler.start()
    except Exception:
        with SessionLocal() as db:
            release_sap_scheduler_lock(db, owner_token=owner_token)
        logger.exception("[SAP_BALANCE_SCHEDULER] setup_failed lease_released=true")
        return
    _sap_balance_scheduler = scheduler
    _sap_balance_scheduler_token = owner_token
    try:
        _sap_balance_scheduler_renew_task = _create_task_on_running_loop(_renew_sap_scheduler_ownership, owner_token)
    except RuntimeError:
        scheduler.shutdown(wait=False)
        _sap_balance_scheduler = None
        _sap_balance_scheduler_token = None
        with SessionLocal() as db:
            release_sap_scheduler_lock(db, owner_token=owner_token)
        logger.error("[SAP_BALANCE_SCHEDULER] setup_failed reason=no_running_event_loop lease_released=true")
        return
    local_now = _parser_daily_local_now()
    if _latest_parser_daily_fire_today(trigger, now=local_now) is not None:
        _create_task_on_running_loop(_queue_scheduled_sap_balance)
        logger.info(
            "[SAP_BALANCE_SCHEDULER] startup_catchup=queued business_date=%s",
            current_business_date(settings, now=local_now).isoformat(),
        )
    logger.info(
        "[SAP_BALANCE_SCHEDULER] enabled=true cron=%s timezone=%s owner=%s",
        settings.sap_balance_cron,
        settings.app_timezone,
        owner_token,
    )


async def _renew_sap_scheduler_ownership(owner_token: str) -> None:
    global _sap_balance_scheduler, _sap_balance_scheduler_token, _sap_balance_scheduler_renew_task
    while True:
        await asyncio.sleep(30)
        with SessionLocal() as db:
            renewed = renew_sap_scheduler_lock(db, owner_token=owner_token)
        if renewed:
            continue
        logger.error("[SAP_BALANCE_SCHEDULER] lease_lost owner=%s", owner_token)
        scheduler = _sap_balance_scheduler
        if scheduler is not None:
            scheduler.shutdown(wait=False)
            _sap_balance_scheduler = None
        if _sap_balance_scheduler_token == owner_token:
            _sap_balance_scheduler_token = None
        _sap_balance_scheduler_renew_task = None
        return


def _shutdown_sap_balance_scheduler() -> None:
    global _sap_balance_scheduler, _sap_balance_scheduler_token, _sap_balance_scheduler_renew_task
    if _sap_balance_scheduler_renew_task is not None:
        _sap_balance_scheduler_renew_task.cancel()
        _sap_balance_scheduler_renew_task = None
    if _sap_balance_scheduler is not None:
        _sap_balance_scheduler.shutdown(wait=False)
        _sap_balance_scheduler = None
    if _sap_balance_scheduler_token:
        with SessionLocal() as db:
            release_sap_scheduler_lock(db, owner_token=_sap_balance_scheduler_token)
        _sap_balance_scheduler_token = None


async def _run_scheduled_provisor_refresh(*, mode: str) -> None:
    started_at = time.perf_counter()
    loop_running, loop_id = _scheduler_loop_info()
    logger.info(
        "[PROVISOR_AUTO_REFRESH] action=job_started requested_by=scheduler mode=%s timezone=%s "
        "thread=%s loop_running=%s loop_id=%s owner=%s actual_start=%s",
        mode,
        settings.provisor_auto_refresh_timezone,
        current_thread().name,
        loop_running,
        loop_id,
        _provisor_auto_refresh_scheduler_token,
        _scheduler_now_iso(settings.provisor_auto_refresh_timezone),
    )
    try:
        await _start_provisor_refresh_background(mode=mode, requested_by="scheduler", run_inline=True)
        logger.info(
            "[PROVISOR_AUTO_REFRESH] action=job_completed requested_by=scheduler mode=%s duration_sec=%s",
            mode,
            round(time.perf_counter() - started_at, 3),
        )
    except Exception:
        logger.exception(
            "[PROVISOR_AUTO_REFRESH] action=job_failed requested_by=scheduler mode=%s duration_sec=%s",
            mode,
            round(time.perf_counter() - started_at, 3),
        )
        raise


async def _run_scheduled_emit_refresh(*, mode: str = "all") -> None:
    started_at = time.perf_counter()
    worker = _emit_worker_instance()
    filial_ids = configured_filial_ids_for_mode(worker.config, mode=mode, filial_ids=None)
    loop_running, loop_id = _scheduler_loop_info()
    logger.info(
        "[EMIT_SCHEDULER] action=job_started requested_by=scheduler mode=%s filial_ids=%s timezone=%s "
        "thread=%s loop_running=%s loop_id=%s owner=%s actual_start=%s",
        mode,
        filial_ids,
        worker.config.timezone,
        current_thread().name,
        loop_running,
        loop_id,
        _emit_refresh_scheduler_token,
        _scheduler_now_iso(worker.config.timezone),
    )
    try:
        await _start_emit_refresh_background(mode=mode, requested_by="scheduler", filial_ids=None, run_inline=True)
        logger.info(
            "[EMIT_SCHEDULER] action=job_completed requested_by=scheduler mode=%s filial_ids=%s duration_sec=%s",
            mode,
            filial_ids,
            round(time.perf_counter() - started_at, 3),
        )
    except Exception:
        logger.exception(
            "[EMIT_SCHEDULER] action=job_failed requested_by=scheduler mode=%s filial_ids=%s duration_sec=%s",
            mode,
            filial_ids,
            round(time.perf_counter() - started_at, 3),
        )
        raise


def _start_emit_refresh_scheduler() -> None:
    global _emit_refresh_scheduler, _emit_refresh_scheduler_token, _emit_refresh_scheduler_renew_task
    config = EmitConfig.from_settings(settings)
    if not config.enabled:
        logger.info("[EMIT_REFRESH] scheduler disabled")
        return
    if _emit_refresh_scheduler is not None:
        return
    owner_token = new_refresh_owner_token()
    with SessionLocal() as db:
        if not try_acquire_emit_scheduler_lock(db, owner_token=owner_token):
            logger.info("[EMIT_SCHEDULER] action=lease_denied owner=%s", emit_scheduler_lock_owner(db))
            return
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
    except Exception:
        with SessionLocal() as db:
            release_emit_scheduler_lock(db, owner_token=owner_token)
        logger.exception("[EMIT_REFRESH] APScheduler is not installed; scheduler not started")
        return
    try:
        scheduler = AsyncIOScheduler(timezone=config.timezone)
        scheduler.add_job(
            _run_scheduled_emit_refresh,
            trigger=CronTrigger.from_crontab(config.cron, timezone=config.timezone),
            kwargs={"mode": "all"},
            id="emit_refresh",
            name="Emit/Amity International refresh",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )
        scheduler.start()
    except Exception:
        with SessionLocal() as db:
            release_emit_scheduler_lock(db, owner_token=owner_token)
        logger.exception("[EMIT_REFRESH] scheduler setup failed; scheduler lease released")
        return
    _emit_refresh_scheduler = scheduler
    _emit_refresh_scheduler_token = owner_token
    try:
        _emit_refresh_scheduler_renew_task = _create_task_on_running_loop(_renew_emit_scheduler_ownership, owner_token)
    except RuntimeError:
        logger.warning("[EMIT_SCHEDULER] action=renew_task_not_started reason=no_running_event_loop")
    logger.info("[EMIT_SCHEDULER] action=lease_acquired owner=%s", owner_token)
    logger.info(
        "[EMIT_REFRESH] scheduler started class=%s executor=%s cron=%s timezone=%s now=%s next_run=%s "
        "async_job=%s owner=%s filial_ids=%s",
        scheduler.__class__.__name__,
        scheduler._executors.get("default").__class__.__name__ if getattr(scheduler, "_executors", None) else "unknown",
        config.cron,
        config.timezone,
        _scheduler_now_iso(config.timezone),
        _scheduler_next_run_iso(scheduler, "emit_refresh"),
        iscoroutinefunction(_run_scheduled_emit_refresh),
        owner_token,
        config.filial_ids,
    )


async def _renew_emit_scheduler_ownership(owner_token: str) -> None:
    global _emit_refresh_scheduler, _emit_refresh_scheduler_token, _emit_refresh_scheduler_renew_task
    while True:
        await asyncio.sleep(30)
        with SessionLocal() as db:
            renewed = renew_emit_scheduler_lock(db, owner_token=owner_token)
        if renewed:
            logger.debug("[EMIT_SCHEDULER] action=lease_renewed owner=%s", owner_token)
            continue
        logger.error("[EMIT_SCHEDULER] action=lease_expired owner=%s", owner_token)
        scheduler = _emit_refresh_scheduler
        if scheduler is not None:
            scheduler.shutdown(wait=False)
            _emit_refresh_scheduler = None
        if _emit_refresh_scheduler_token == owner_token:
            _emit_refresh_scheduler_token = None
        _emit_refresh_scheduler_renew_task = None
        return


def _shutdown_emit_refresh_scheduler() -> None:
    global _emit_refresh_scheduler, _emit_refresh_scheduler_token, _emit_refresh_scheduler_renew_task
    if _emit_refresh_scheduler_renew_task is not None:
        _emit_refresh_scheduler_renew_task.cancel()
        _emit_refresh_scheduler_renew_task = None
    if _emit_refresh_scheduler is not None:
        _emit_refresh_scheduler.shutdown(wait=False)
        _emit_refresh_scheduler = None
        logger.info("[EMIT_REFRESH] scheduler shutdown")
    if _emit_refresh_scheduler_token:
        with SessionLocal() as db:
            release_emit_scheduler_lock(db, owner_token=_emit_refresh_scheduler_token)
        _emit_refresh_scheduler_token = None


async def _start_emit_refresh_background(*, mode: str, requested_by: str, filial_ids: list[int] | None = None, run_inline: bool = False) -> None:
    worker = _emit_worker_instance()
    target_ids = configured_filial_ids_for_mode(worker.config, mode=mode, filial_ids=filial_ids)
    if not target_ids:
        logger.warning("[EMIT_REFRESH] skipped: no filial IDs requested mode=%s requested_by=%s", mode, requested_by)
        return
    with SessionLocal() as db:
        provisor_blocker = active_or_stale_refresh_job(db)
        if provisor_blocker is not None:
            logger.warning(
                "[REFRESH_MUTEX] source=emit action=skip reason=provisor_refresh_active active_job_id=%s",
                provisor_blocker.id,
            )
            return
    job, blocker, owner_token = worker.create_job(mode=mode, filial_ids=target_ids, requested_by=requested_by)
    if job is None:
        reason = "emit_refresh_active" if blocker is not None else "global_refresh_lock_owned"
        logger.warning("[REFRESH_MUTEX] source=emit action=skip reason=%s active_job_id=%s", reason, getattr(blocker, "id", None))
        return
    logger.info(
        "[EMIT_REFRESH] action=execution_start job_id=%s requested_by=%s mode=%s filial_ids=%s run_inline=%s",
        job.id,
        requested_by,
        mode,
        target_ids,
        run_inline,
    )
    coro = worker.run_job(int(job.id), owner_token=owner_token)
    if run_inline:
        await coro
    else:
        asyncio.create_task(coro)


def _update_queued_price_format_progress(db: Session, job: RefreshJob, result: dict, *, owner_token: str) -> None:
    progress = result.get("progress") if isinstance(result, dict) else {}
    if not isinstance(progress, dict):
        progress = {}
    job.processed_plk = int(progress.get("processed") or 0)
    job.total_plk = max(int(progress.get("total") or 0), int(job.processed_plk or 0))
    job.success_count = int(progress.get("success") or 0)
    job.failed_count = int(progress.get("errors") or 0)
    job.skipped_count = int(progress.get("skipped") or 0)
    metadata = json.loads(job.metadata_json or "{}") if job.metadata_json else {}
    if not isinstance(metadata, dict):
        metadata = {}
    metadata.update({"result": result, "owner_token": owner_token, "current_stage": "completed"})
    job.metadata_json = json.dumps(metadata, ensure_ascii=False, default=str)
    job.heartbeat_at = now_kz_naive()
    db.commit()


def _heartbeat_queued_price_format_refresh_job(job_id: int, owner_token: str) -> bool:
    with SessionLocal() as heartbeat_db:
        job = heartbeat_db.get(RefreshJob, job_id)
        if job is None or job.status != "running" or refresh_job_owner_token(job) != owner_token:
            return False
        if job.source_type != "provisor":
            if not renew_global_refresh_lock(heartbeat_db, owner_token=owner_token):
                return False
            job.heartbeat_at = now_kz_naive()
            job.message = "Refreshing competitor price lists..."
            heartbeat_db.commit()
            return True
        if not refresh_job_heartbeat(heartbeat_db, job, message="Refreshing competitor price lists...", owner_token=owner_token):
            return False
        return True


async def _run_queued_price_format_refresh_job(job_id: int, *, owner_token: str) -> None:
    db = SessionLocal()
    heartbeat_task = None
    try:
        job = db.get(RefreshJob, job_id)
        if job is None:
            logger.error("[REFRESH_QUEUE] price-format job not found: %s", job_id)
            return
        metadata = json.loads(job.metadata_json or "{}") if job.metadata_json else {}
        if not isinstance(metadata, dict):
            metadata = {}
        format_code = str(metadata.get("format_code") or "").strip()
        payload = metadata.get("payload") if isinstance(metadata.get("payload"), dict) else {}
        if not format_code:
            raise ValueError("Queued price-format refresh job is missing format_code")

        async def beat() -> None:
            while True:
                await asyncio.sleep(30)
                if not _heartbeat_queued_price_format_refresh_job(job_id, owner_token):
                    return

        heartbeat_task = asyncio.create_task(beat())
        job.message = "Refreshing competitor price lists..."
        job.heartbeat_at = now_kz_naive()
        db.commit()
        result = await _run_refresh_price_lists_logic(format_code=format_code, payload=payload, db=db, job=None)
        db.expire_all()
        job = db.get(RefreshJob, job_id)
        if job is not None:
            _update_queued_price_format_progress(db, job, result, owner_token=owner_token)
            errors = result.get("errors") if isinstance(result, dict) else []
            has_failures = bool(errors) or int(job.failed_count or 0) > 0
            status = (
                "failed"
                if has_failures and not int(job.success_count or 0)
                else "partial_success"
                if has_failures
                else "success"
            )
            finish_refresh_job(
                db,
                job,
                status=status,
                message=job.message or "Competitor price-list refresh completed.",
                error="; ".join(str(x) for x in (errors or [])[:5]) if isinstance(errors, list) else "",
                owner_token=owner_token,
                allowed_statuses={"running"},
                release_refresh=job.source_type == "provisor",
                release_global=True,
            )
    except Exception as exc:
        db.rollback()
        logger.exception("[REFRESH_QUEUE] price-format refresh failed job_id=%s", job_id)
        job = db.get(RefreshJob, job_id)
        if job is not None:
            finish_refresh_job(
                db,
                job,
                status="failed",
                message="Competitor price-list refresh failed.",
                error=str(exc),
                owner_token=owner_token,
                allowed_statuses={"running", "queued", "pending"},
                release_refresh=job.source_type == "provisor",
                release_global=True,
            )
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        db.close()


async def _run_queued_sap_balance_job(job_id: int, *, owner_token: str) -> None:
    db = SessionLocal()
    heartbeat_task = None
    try:
        job = db.get(RefreshJob, job_id)
        if job is None:
            return
        metadata = json.loads(job.metadata_json or "{}")
        plants = [str(value) for value in metadata.get("plants", [])]
        effective_date = date.fromisoformat(str(metadata.get("effective_date") or now_kz_naive().date().isoformat()))
        force = bool(metadata.get("force_manual_override"))
        successes = 0
        failures: list[dict[str, str]] = []

        async def beat() -> None:
            while True:
                await asyncio.sleep(30)
                with SessionLocal() as heartbeat_db:
                    current = heartbeat_db.get(RefreshJob, job_id)
                    if current is None or refresh_job_owner_token(current) != owner_token:
                        return
                    if not renew_global_refresh_lock(heartbeat_db, owner_token=owner_token):
                        return
                    current.heartbeat_at = now_kz_naive()
                    heartbeat_db.commit()

        heartbeat_task = asyncio.create_task(beat())
        for plant in plants:
            branch_id = ""
            failure_audited = False
            try:
                branch_id = branch_id_for_plant(settings, plant)
                payload = await fetch_balance(
                    settings,
                    plant=plant,
                    date_from=effective_date,
                    date_to=effective_date,
                )
                imported = import_sap_balance_payload(
                    db,
                    branch_id=branch_id,
                    payload=payload,
                    user_name=str(job.requested_by or "SAP scheduler"),
                    manual_precedence_hours=settings.sap_manual_precedence_hours,
                    force=force,
                )
                if imported.status != "success":
                    failure_audited = True
                    raise ValueError(imported.error or "SAP stock publication failed")
                successes += 1
            except Exception as exc:
                db.rollback()
                failures.append({"plant": plant, "error": str(exc)})
                if branch_id and not failure_audited:
                    record_sap_import_failure(
                        db,
                        branch_id=branch_id,
                        plant=plant,
                        effective_date=effective_date,
                        user_name=str(job.requested_by or "SAP scheduler"),
                        error=str(exc),
                    )
                logger.exception("[SAP_BALANCE] plant=%s refresh_failed", plant)
            job = db.get(RefreshJob, job_id)
            if job is None or refresh_job_owner_token(job) != owner_token:
                raise RuntimeError("SAP refresh job ownership was lost")
            job.processed_plk = successes + len(failures)
            job.success_count = successes
            job.failed_count = len(failures)
            job.heartbeat_at = now_kz_naive()
            job.message = f"SAP GetBalance processed {job.processed_plk}/{len(plants)} plants."
            renew_global_refresh_lock(db, owner_token=owner_token)
            db.commit()
        job = db.get(RefreshJob, job_id)
        if job is not None:
            finish_refresh_job(
                db,
                job,
                status="success" if not failures else "partial_success" if successes else "failed",
                message=f"SAP GetBalance completed: {successes} successful, {len(failures)} failed.",
                error=json.dumps(failures, ensure_ascii=False),
                metadata={"failures": failures, "current_stage": "completed"},
                owner_token=owner_token,
                allowed_statuses={"running"},
                release_refresh=False,
                release_global=True,
            )
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        db.close()


async def _execute_claimed_refresh_job(job_id: int, *, owner_token: str) -> None:
    with SessionLocal() as db:
        job = db.get(RefreshJob, job_id)
        if job is None:
            logger.error("[REFRESH_QUEUE] claimed job not found: %s", job_id)
            return
        metadata = json.loads(job.metadata_json or "{}") if job.metadata_json else {}
        if not isinstance(metadata, dict):
            metadata = {}
        queue_kind = str(metadata.get("queue_kind") or "")
        source_type = str(job.source_type or "")
        mode = str(job.mode or "selected")
        requested_by = str(job.requested_by or metadata.get("requested_by") or "worker")

    try:
        if source_type == "emit":
            await _emit_worker_instance().run_job(job_id, owner_token=owner_token)
            return
        if source_type == "sap" and queue_kind == "sap_balance":
            await _run_queued_sap_balance_job(job_id, owner_token=owner_token)
            return
        if queue_kind == "price_format_refresh":
            await _run_queued_price_format_refresh_job(job_id, owner_token=owner_token)
            return
        if source_type == "provisor":
            await _run_provisor_refresh_job(job_id, mode=mode, requested_by=requested_by, owner_token=owner_token)
            return
    except asyncio.CancelledError:
        logger.warning("[REFRESH_QUEUE] claimed job interrupted by worker shutdown job_id=%s", job_id)
        with SessionLocal() as db:
            job = db.get(RefreshJob, job_id)
            if job is not None:
                finish_refresh_job(
                    db,
                    job,
                    status="interrupted",
                    message="Refresh interrupted during worker shutdown.",
                    error="worker_shutdown",
                    metadata={"stale_reason": "worker_shutdown", "current_stage": "interrupted"},
                    owner_token=owner_token,
                    allowed_statuses={"running", "queued", "pending", "downloading", "parsing", "normalizing", "saving"},
                    release_refresh=job.source_type == "provisor",
                    release_global=True,
                )
                if job.source_type == "emit":
                    release_lock(db, name=EMIT_REFRESH_LOCK_NAME, owner_token=owner_token)
        raise
    except Exception as exc:
        logger.exception("[REFRESH_QUEUE] claimed job execution failed job_id=%s", job_id)
        with SessionLocal() as db:
            job = db.get(RefreshJob, job_id)
            if job is not None:
                finish_refresh_job(
                    db,
                    job,
                    status="failed",
                    message="Parser refresh job failed.",
                    error=str(exc),
                    owner_token=owner_token,
                    allowed_statuses={"running", "queued", "pending", "downloading", "parsing", "normalizing", "saving"},
                    release_refresh=job.source_type == "provisor",
                    release_global=True,
                )
                if job.source_type == "emit":
                    release_lock(db, name=EMIT_REFRESH_LOCK_NAME, owner_token=owner_token)
        return

    with SessionLocal() as db:
        job = db.get(RefreshJob, job_id)
        if job is not None:
            finish_refresh_job(
                db,
                job,
                status="failed",
                message="Unknown parser refresh job type.",
                error=f"Unsupported source_type={source_type} queue_kind={queue_kind}",
                owner_token=owner_token,
                allowed_statuses={"running"},
                release_refresh=False,
                release_global=True,
            )


def _fmt_dt(dt: datetime | None) -> str:
    return local_display(dt)


def _fmt_d(d: date | None) -> str:
    if not d:
        return ""
    return d.strftime("%d.%m.%Y")


def _is_sqlite_locked(exc: BaseException) -> bool:
    return "database is locked" in str(exc).lower()


def _is_sqlite_full(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "database or disk is full" in text or "disk is full" in text


def _top_rank_value(row: dict) -> int | None:
    value = row.get("topRank")
    if value is None:
        value = row.get("top_position")
    if value is None:
        value = row.get("is_top")
    if value in (None, ""):
        return None
    try:
        return int(float(str(value).strip()))
    except Exception:
        return None


def _is_top_filter_value(value: object) -> bool:
    if value in (None, ""):
        return False
    try:
        return int(float(str(value).strip())) != 0
    except Exception:
        return str(value).strip() != "0"


def _is_missing_price_value(value: object) -> bool:
    if value in (None, ""):
        return True
    try:
        return float(value) <= 0
    except Exception:
        return False


def _apply_generated_price_export_state(
    rows: list[dict],
    *,
    search: str | None = None,
    top_filter: str = "all",
    top_sort: str = "default",
) -> list[dict]:
    out = list(rows)
    top_filter = (top_filter or "all").strip().lower()
    top_sort = (top_sort or "default").strip().lower()
    q = (search or "").strip().lower()

    if top_filter in {"top", "top_only"}:
        out = [row for row in out if _is_top_filter_value(_top_rank_value(row))]
    elif top_filter in {"no_top", "non_top", "non_top_only"}:
        out = [row for row in out if not _is_top_filter_value(_top_rank_value(row))]

    if q:
        def matches(row: dict) -> bool:
            values = [
                row.get("sku"),
                row.get("name"),
                row.get("manufacturer"),
            ]
            return any(q in str(value or "").lower() for value in values)

        out = [row for row in out if matches(row)]

    if top_sort in {"asc", "desc"}:
        reverse = top_sort == "desc"
        out = sorted(
            out,
            key=lambda row: (
                _top_rank_value(row) is None,
                _top_rank_value(row) if _top_rank_value(row) is not None else 0,
            ),
            reverse=reverse,
        )
        if reverse:
            with_top = [row for row in out if _top_rank_value(row) is not None]
            without_top = [row for row in out if _top_rank_value(row) is None]
            out = with_top + without_top

    return out


def _generated_price_export_rows(
    db: Session,
    price_list_id: str,
    *,
    search: str | None = None,
    top_filter: str = "all",
    top_sort: str = "default",
) -> tuple[PriceList, PriceFormat, list[dict], list[dict]]:
    row = (
        db.execute(
            select(PriceList, PriceFormat)
            .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
            .where(PriceList.number == price_list_id)
        )
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="price list not found")
    pl, pf = row
    products = get_products_with_competitor_top5(
        db=db,
        price_format_code=pf.code,
        price_list_number=pl.number,
    )
    calculated_skus = set(
        db.execute(
            select(Product.code)
            .join(CalculatedPrice, CalculatedPrice.product_id == Product.id)
            .where(CalculatedPrice.price_list_id == pl.id)
        ).scalars().all()
    )
    products = [row for row in products if str(row.get("sku") or "") in calculated_skus]
    product_id_by_sku = {
        str(code): int(product_id)
        for product_id, code in db.execute(select(Product.id, Product.code).where(Product.code.in_(calculated_skus))).all()
    }
    stock_by_product = _stock_quantities_for_price_list(
        db,
        pl=pl,
        pf=pf,
        product_ids=list(product_id_by_sku.values()),
    )
    for product_row in products:
        product_id = product_id_by_sku.get(str(product_row.get("sku") or ""))
        product_row["stock"] = (
            float(stock_by_product[product_id])
            if product_id is not None and stock_by_product.get(product_id) is not None
            else None
        )
    calculated_by_sku = {
        str(product.code): cp
        for cp, product in db.execute(
            select(CalculatedPrice, Product)
            .join(Product, Product.id == CalculatedPrice.product_id)
            .where(CalculatedPrice.price_list_id == pl.id)
        ).all()
    }
    for product_row in products:
        cp = calculated_by_sku.get(str(product_row.get("sku") or ""))
        if cp is not None:
            product_row["modelLog"] = _combined_export_log(db, cp, pf)
    competitor_columns = []
    if products:
        competitor_columns = [
            x
            for x in products[0].get("competitorColumns", [])
            if isinstance(x, dict) and x.get("source")
        ]
    products = _apply_generated_price_export_state(
        products,
        search=search,
        top_filter=top_filter,
        top_sort=top_sort,
    )
    return pl, pf, products, competitor_columns


def _stock_snapshot_id_from_price_list(pl: PriceList) -> int | None:
    for raw in (pl.run_reference_versions_json, pl.run_snapshot_json):
        try:
            payload = json.loads(raw or "{}")
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        reconciliation = payload.get("generationReconciliation")
        if not isinstance(reconciliation, dict):
            reconciliation = (payload.get("runReferenceVersions") or {}).get("generationReconciliation") if isinstance(payload.get("runReferenceVersions"), dict) else {}
        value = reconciliation.get("stock_snapshot_id") if isinstance(reconciliation, dict) else None
        if value not in (None, ""):
            return int(value)
    return None


def _stock_quantities_for_price_list(
    db: Session,
    *,
    pl: PriceList,
    pf: PriceFormat,
    product_ids: list[int],
) -> dict[int, Decimal | None]:
    if not product_ids:
        return {}
    snapshot_id = _stock_snapshot_id_from_price_list(pl)
    if snapshot_id is not None:
        snapshot = db.get(StockSnapshot, snapshot_id)
        expected_branch_id = reference_branch_id_for_price_format(pf)
        if (
            snapshot is None
            or snapshot.status not in {"active", "superseded"}
            or str(snapshot.branch_id) != str(expected_branch_id)
        ):
            raise HTTPException(
                status_code=409,
                detail="stock snapshot provenance does not match generated price-list branch",
            )
        rows = db.execute(
            select(StockSnapshotItem.product_id, StockSnapshotItem.quantity)
            .where(StockSnapshotItem.snapshot_id == snapshot_id)
            .where(StockSnapshotItem.product_id.in_(product_ids))
        ).all()
    else:
        branch_id = reference_branch_id_for_price_format(pf)
        rows = db.execute(
            select(BranchStock.product_id, BranchStock.stock)
            .where(BranchStock.branch_id == branch_id)
            .where(BranchStock.product_id.in_(product_ids))
        ).all()
    result: dict[int, Decimal | None] = {}
    for product_id, quantity in rows:
        key = int(product_id)
        if key in result:
            raise HTTPException(status_code=409, detail="ambiguous stock snapshot product mapping")
        result[key] = Decimal(str(quantity)) if quantity is not None else None
    missing = set(product_ids) - set(result)
    if snapshot_id is not None and missing:
        raise HTTPException(status_code=409, detail="stock snapshot provenance is incomplete for generated price list")
    return result


def _frontend_dist_dir() -> Path | None:
    # Optionally override in Railway via FRONTEND_DIST.
    # Default is repoRoot/front/dist (works in our Docker build).
    import os

    override = os.getenv("FRONTEND_DIST")
    if override:
        p = Path(override).resolve()
        return p if p.exists() else None

    repo_root = Path(__file__).resolve().parents[2]
    dist = repo_root / "front" / "dist"
    return dist if dist.exists() else None


@app.get("/health")
def health():
    return {"status": "ok"}


def _refresh_job_to_legacy_job_dict(job: RefreshJob) -> dict:
    status = str(job.status or "")
    legacy_status = {
        "queued": "queued",
        "pending": "pending",
        "running": "running",
        "downloading": "running",
        "parsing": "running",
        "normalizing": "running",
        "saving": "running",
        "success": "success",
        "partial_success": "error",
        "failed": "error",
        "error": "error",
        "interrupted": "error",
        "stale": "error",
        "cancelled": "cancelled",
    }.get(status, status or "pending")
    total = int(job.total_plk or job.total_accounts or 0)
    processed = int(job.processed_plk or job.processed_accounts or 0)
    progress = 0
    if legacy_status == "success":
        progress = 100
    elif total > 0:
        progress = max(1, min(99, int((processed / total) * 100)))
    elif legacy_status == "running":
        progress = 1
    metadata = json.loads(job.metadata_json or "{}") if job.metadata_json else {}
    if not isinstance(metadata, dict):
        metadata = {}
    return {
        "id": str(job.id),
        "type": f"refresh_jobs:{job.source_type}",
        "status": legacy_status,
        "format_code": str(metadata.get("format_code") or metadata.get("price_format_code") or ""),
        "price_format_id": None,
        "account_id": None,
        "progress": progress,
        "message": job.message or "",
        "logs": [],
        "result": metadata,
        "error": job.error_message or None,
        "created_at": local_iso(job.started_at) if job.started_at else "",
        "started_at": local_iso(job.started_at) if job.started_at else "",
        "updated_at": local_iso(job.heartbeat_at) if job.heartbeat_at else "",
        "finished_at": local_iso(job.finished_at) if job.finished_at else "",
    }


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, db: Session = Depends(get_db)):
    job = db.get(Job, job_id)
    if job is not None:
        return job_to_dict(job)
    if str(job_id).isdigit():
        refresh_job = db.get(RefreshJob, int(job_id))
        if refresh_job is not None:
            return _refresh_job_to_legacy_job_dict(refresh_job)
    raise HTTPException(status_code=404, detail="job not found")


@app.get("/api/ph-center/prices-analysis")
async def ph_center_prices_analysis(
    region: int = Query(..., ge=1),
    price_mode: int = Query(0, ge=0),
    distributors: str = Query(..., min_length=1),
    persist: bool = Query(False),
    persist_only: bool = Query(False),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Proxy to ph.center to avoid browser CORS/auth issues.

    Calls: /api/Report/PricesAnalysis?region=..&price_mode=..&distributors=..
    """

    base = settings.phcenter_base_url.rstrip("/")
    url = f"{base}/api/Report/PricesAnalysis"

    headers: dict[str, str] = {}
    token_raw = (settings.phcenter_token or "").strip()
    if not token_raw:
        if persist_only:
            return {"_persist": {"ok": False, "error": "PHCENTER_TOKEN is not configured"}}
        raise HTTPException(status_code=500, detail="PHCENTER_TOKEN is not configured")

    # Accept both forms in env:
    # - token only:        PHCENTER_TOKEN=abc123
    # - full header value: PHCENTER_TOKEN=Bearer abc123
    token = token_raw
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        if persist_only:
            return {"_persist": {"ok": False, "error": "PHCENTER_TOKEN is not configured"}}
        raise HTTPException(status_code=500, detail="PHCENTER_TOKEN is not configured")

    headers["Authorization"] = f"Bearer {token}"

    distributors_s = distributors.strip()
    if not distributors_s:
        raise HTTPException(status_code=400, detail="distributors is required")

    # Accept comma-separated list of distributor codes.
    parts = [p.strip() for p in distributors_s.split(",") if p.strip()]
    if not parts:
        raise HTTPException(status_code=400, detail="distributors is required")

    parsed: list[int] = []
    for p in parts:
        try:
            n = int(p)
        except Exception:
            raise HTTPException(status_code=400, detail=f"invalid distributor code: {p}")
        if n <= 0:
            raise HTTPException(status_code=400, detail=f"invalid distributor code: {p}")
        parsed.append(n)

    # Normalize (dedupe, preserve order)
    uniq: list[int] = []
    seen: set[int] = set()
    for n in parsed:
        if n in seen:
            continue
        seen.add(n)
        uniq.append(n)

    distributors_param = ",".join(str(n) for n in uniq)

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            res = await client.get(
                url,
                params={
                    "region": region,
                    "price_mode": price_mode,
                    "distributors": distributors_param,
                },
                headers=headers,
            )
    except httpx.RequestError as e:
        if persist_only:
            return {"_persist": {"ok": False, "error": f"ph.center request failed: {e}"}}
        raise HTTPException(status_code=502, detail=f"ph.center request failed: {e}")

    if res.status_code in (401, 403):
        if persist_only:
            return {"_persist": {"ok": False, "error": f"ph.center auth failed: HTTP {res.status_code}"}}
        # Auth errors should be visible to UI as-is.
        raise HTTPException(status_code=401, detail={"status": res.status_code, "body": res.text})

    if res.status_code >= 400:
        detail = None
        try:
            detail = res.json()
        except Exception:
            detail = res.text
        if persist_only:
            return {"_persist": {"ok": False, "error": f"ph.center HTTP {res.status_code}"}}
        raise HTTPException(status_code=502, detail={"status": res.status_code, "body": detail})

    try:
        payload = res.json()
    except Exception:
        if persist_only:
            return {"_persist": {"ok": False, "error": "ph.center returned non-JSON response"}}
        raise HTTPException(status_code=502, detail="ph.center returned non-JSON response")

    if persist:
        if not isinstance(format_code, str) or not format_code.strip():
            raise HTTPException(status_code=400, detail="format_code is required when persist=1")
        try:
            stats = persist_phcenter_report(
                db=db,
                price_format_code=format_code.strip(),
                report=payload if isinstance(payload, dict) else {},
                distributor_codes=uniq,
            )
            if isinstance(payload, dict):
                payload["_persist"] = {"ok": True, **stats.to_dict()}
        except Exception as e:
            # Do not break UI rendering if persisting fails.
            if isinstance(payload, dict):
                payload["_persist"] = {"ok": False, "error": str(e)}

    if persist and persist_only:
        # minimal response for background sync
        if isinstance(payload, dict) and isinstance(payload.get("_persist"), dict):
            return {"_persist": payload["_persist"]}
        return {"_persist": {"ok": False, "error": "persist_only: missing persist result"}}

    return payload


@app.get("/api/provisor/prices")
async def provisor_prices(
    filialId: int = Query(..., ge=1),
    persist: bool = Query(False),
    persist_only: bool = Query(False),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Proxy to api.provisor.kz with server-side auth.

    Calls: /Price/GetByFilialId?filialId=..

    Auth is performed using PROVISOR_LOGIN/PROVISOR_PASSWORD env vars.
    Tokens are cached in-memory and refreshed when needed.
    """

    try:
        base = settings.provisor_base_url.rstrip("/")
        items = await get_prices_by_filial_id(
            base_url=base,
            login=settings.provisor_login,
            password=settings.provisor_password,
            filial_id=filialId,
        )

        if persist:
            if not isinstance(format_code, str) or not format_code.strip():
                raise HTTPException(status_code=400, detail="format_code is required when persist=1")
            try:
                stats = persist_provisor_prices(
                    db=db,
                    price_format_code=format_code.strip(),
                    filial_id=filialId,
                    items=[x for x in items if isinstance(x, dict)],
                )
                upsert_provisor_price_list(
                    db=db,
                    price_format_code=format_code.strip(),
                    filial_id=filialId,
                    items=[x for x in items if isinstance(x, dict)],
                )
                if persist_only:
                    return {"_persist": {"ok": True, **stats.to_dict()}}
                return {"items": items, "_persist": {"ok": True, **stats.to_dict()}}
            except Exception as e:
                db.rollback()
                if persist_only:
                    return {"_persist": {"ok": False, "error": str(e)}}
                return {"items": items, "_persist": {"ok": False, "error": str(e)}}

        return items
    except ProvisorAuthError as e:
        msg = str(e)
        if "not configured" in msg:
            raise HTTPException(status_code=500, detail=msg)
        raise HTTPException(status_code=502, detail=msg)
    except httpx.ReadTimeout:
        raise HTTPException(status_code=504, detail=f"Provisor timeout for filialId={filialId}")
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Provisor request failed: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/dashboard")
def get_dashboard():
    # No mock dashboard in MVP: return empty scaffold.
    return {
        "priceFormats": [],
        "recentPriceLists": [],
        "assignments": [],
        "activeLists": [],
        "contractors": [],
    }


def _branch_id_for_name(branch_name: str) -> str:
    normalized = _branch_norm(branch_name)
    return next((str(row["id"]) for row in BRANCHES if _branch_norm(row["name"]) == normalized), "")


def _canonical_user_selected_branch(branch: object, *, field_name: str = "branch") -> str:
    text = str(branch or "").strip()
    if not text:
        return ""
    canonical = canonical_supported_city_name(text)
    if not canonical:
        raise HTTPException(status_code=400, detail=f"{field_name} must be one of supported regions")
    return canonical


def _filter_price_formats_for_user(rows: list[PriceFormat], user: AppUser) -> list[PriceFormat]:
    if can_see_all_branches(user):
        return rows
    return [row for row in rows if user_can_access_branch(user, _branch_id_for_name(row.branch), row.branch)]


def _ensure_price_format_access(pf: PriceFormat, user: AppUser) -> None:
    if not user_can_access_branch(user, _branch_id_for_name(pf.branch), pf.branch):
        raise HTTPException(status_code=403, detail="branch is not assigned to current user")


def _is_unique_integrity_error(exc: IntegrityError) -> bool:
    text = " ".join(str(part) for part in (exc.orig, exc.statement, exc.params) if part is not None).casefold()
    return any(marker in text for marker in ("unique", "duplicate", "uq_", "already exists"))


def _raise_conflict_for_integrity_error(db: Session, exc: IntegrityError, detail: str) -> None:
    db.rollback()
    if _is_unique_integrity_error(exc):
        raise HTTPException(status_code=409, detail=detail)
    raise exc


def _raise_value_error(value_error: ValueError) -> None:
    detail = str(value_error)
    if "unique" in detail.casefold() or "already exists" in detail.casefold():
        raise HTTPException(status_code=409, detail=detail)
    raise HTTPException(status_code=400, detail=detail)


def _price_format_to_dict(db: Session, pf: PriceFormat) -> dict:
    return {
        "id": pf.id,
        "name": pf.name,
        "code": pf.code,
        "branch": pf.branch,
        "priceListType": pf.price_list_type,
        "sapCategory": pf.sap_category,
        "sapBranchCode": pf.sap_branch_code,
        "sequenceNumber": pf.sequence_number,
        "percentilePreparation": percentile_preparation_to_dict(db, int(pf.id)),
    }


@app.get("/api/current-user")
def get_current_user_endpoint(current_user: AppUser = Depends(get_current_user)):
    return current_user_to_dict(current_user)


@app.post("/api/auth/login")
def login_endpoint(response: Response, payload: dict = Body(...), db: Session = Depends(get_db)):
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    generic_error = "Invalid username or password"
    if not username or not password:
        raise HTTPException(status_code=401, detail=generic_error)

    user = db.execute(select(AppUser).where(AppUser.username == username)).scalars().first()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        raise HTTPException(status_code=401, detail=generic_error)

    token, _session = create_session(db, user)
    lifetime = session_lifetime()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=int(lifetime.total_seconds()),
        httponly=True,
        secure=session_cookie_secure(),
        samesite="lax",
        path="/",
    )
    return current_user_to_dict(user)


@app.post("/api/auth/logout")
def logout_endpoint(
    response: Response,
    db: Session = Depends(get_db),
    session_token: str | None = Cookie(None, alias=SESSION_COOKIE_NAME),
):
    revoke_session(db, session_token)
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=session_cookie_secure(),
        samesite="lax",
    )
    return {"status": "ok"}


@app.get("/api/price-formats")
def get_price_formats(db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user)):
    rows = db.execute(select(PriceFormat).order_by(PriceFormat.code.asc())).scalars().all()
    rows = _filter_price_formats_for_user(rows, current_user)
    if not rows:
        return []
    return [_price_format_to_dict(db, x) for x in rows]


@app.post("/api/price-formats")
def create_price_format(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    name = str(payload.get("name") or "").strip()
    branch = str(payload.get("branch") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    branch = _canonical_user_selected_branch(branch)
    if branch and not user_can_access_branch(current_user, _branch_id_for_name(branch), branch):
        raise HTTPException(status_code=403, detail="branch is not assigned to current user")
    try:
        generated = allocate_price_format_code(
            db,
            branch=branch,
            price_list_type=payload.get("priceListType") or payload.get("price_list_type"),
        )
    except ValueError as exc:
        _raise_value_error(exc)

    pricing_rule_id = payload.get("pricingRuleId") or payload.get("pricing_rule_id")
    pricing_rule_name = str(payload.get("pricingRule") or payload.get("pricing_rule") or "").strip()
    row = PriceFormat(
        code=generated.code,
        name=name,
        branch=branch,
        price_list_type=generated.price_list_type,
        sap_branch_code=generated.sap_branch_code,
        sequence_number=generated.sequence_number,
        pricing_rule=pricing_rule_name,
    )
    if pricing_rule_id not in (None, "", "none"):
        row.pricing_rule_id = int(pricing_rule_id)
        if not pricing_rule_name:
            try:
                rule = get_pricing_rule(db=db, rule_id=int(pricing_rule_id))
                row.pricing_rule = rule.name
            except ValueError:
                raise HTTPException(status_code=400, detail="pricing rule not found")
    db.add(row)
    try:
        db.flush()
        db.commit()
    except IntegrityError as exc:
        _raise_conflict_for_integrity_error(db, exc, "price format code already exists")
    db.refresh(row)
    percentile_status = enqueue_percentile_preparation(db=db, price_format_id=int(row.id), reason="price_format_created")
    result = _price_format_to_dict(db, row)
    result["percentilePreparation"] = percentile_status
    return result


@app.delete("/api/price-formats/{format_code}")
def delete_price_format(
    format_code: str,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    try:
        acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)])
    except PricingWorkflowConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    preview = price_format_delete_preview(db, int(pf.id))
    dependencies = price_format_business_dependency_counts(db, int(pf.id))
    if dependencies:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "price_format_in_use",
                "message": "ЦФ нельзя удалить: найдены зависимости, которые нельзя безопасно отвязать.",
                "dependencies": dependencies,
                "preview": preview,
            },
        )
    try:
        cleanup = cleanup_price_format_owned_rows(db, int(pf.id))
        db.delete(pf)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        logger.exception("price format delete failed after dependency cleanup")
        raise HTTPException(
            status_code=409,
            detail={
                "code": "price_format_in_use",
                "message": "ЦФ нельзя удалить: найдены связанные данные, которые нельзя удалить автоматически.",
                "dependencies": {"integrity": 1},
                "preview": preview,
            },
        ) from exc
    return {"status": "deleted", "code": format_code, "preview": preview, "cleanup": cleanup}


@app.get("/api/price-formats/{format_code}/delete-preview")
def preview_price_format_delete(
    format_code: str,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    return price_format_delete_preview(db, int(pf.id))


@app.get("/api/price-formats/{price_format_id}/percentile-preparation-status")
def get_percentile_preparation_status(price_format_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user)):
    pf = db.get(PriceFormat, price_format_id)
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    return percentile_preparation_to_dict(db, price_format_id)


@app.post("/api/price-formats/{price_format_id}/percentile-preparation/retry")
def retry_percentile_preparation(price_format_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    pf = db.get(PriceFormat, price_format_id)
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    try:
        return enqueue_percentile_preparation(db=db, price_format_id=price_format_id, reason="manual_retry")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/pricing-workflow/contexts")
def get_pricing_workflow_contexts(db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user)):
    contexts = list_contexts(db=db)
    if not can_see_all_branches(current_user):
        contexts = [
            row for row in contexts
            if user_can_access_branch(current_user, str(row.get("branchId") or ""), str(row.get("region") or ""))
        ]
    price_formats = _filter_price_formats_for_user(
        db.execute(select(PriceFormat).order_by(PriceFormat.code.asc())).scalars().all(),
        current_user,
    )
    return {
        "contexts": contexts,
        "priceFormats": [price_format_to_workflow_dict(db=db, row=row) for row in price_formats],
    }


@app.get("/api/pricing-workflow/competitors")
def get_pricing_workflow_competitors(
    price_format_id: int = Query(..., ge=1),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        pf = db.get(PriceFormat, price_format_id)
        if pf is None:
            raise ValueError("price format not found")
        _ensure_price_format_access(pf, current_user)
        payload = list_workflow_competitors(db=db, price_format_id=price_format_id)
        percentile_sources = list_percentile_sources(db=db, price_format_code=pf.code if pf else None)
        payload["percentileSources"] = percentile_sources
        return payload
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/pricing-workflow/status")
def get_pricing_workflow_status(
    pricing_context_id: int = Query(..., ge=1),
    price_format_id: int = Query(..., ge=1),
    competitor_source_ids: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    ids: list[int] = []
    if competitor_source_ids:
        for part in competitor_source_ids.split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
    pf = db.get(PriceFormat, price_format_id)
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    return build_workflow_status(
        db=db,
        pricing_context_id=pricing_context_id,
        price_format_id=price_format_id,
        competitor_source_ids=ids,
    )


def _branch_norm(value: object) -> str:
    return str(value or "").strip().casefold()


def _date_days_old(value: date | datetime | None) -> int | None:
    if value is None:
        return None
    d = value.date() if isinstance(value, datetime) else value
    return max(0, (date.today() - d).days)


def _workflow_context_for_branch(db: Session, branch_id: str) -> PricingContext:
    branch_id = str(branch_id or "").strip()
    row = (
        db.execute(
            select(PricingContext)
            .where(PricingContext.branch_id == branch_id)
            .where(PricingContext.region == branch_id)
            .where(PricingContext.sales_channel == "default")
        )
        .scalars()
        .first()
    )
    if row is not None:
        return row
    row = PricingContext(
        branch_id=branch_id,
        region=branch_id,
        sales_channel="default",
        name=branch_id or "Без филиала",
        is_active=True,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _format_assignments(db: Session, pf: PriceFormat) -> list[CompetitorPriceList]:
    return [item.price_list for item in get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))]


def _latest_price_list_for_format(db: Session, pf: PriceFormat) -> tuple[PriceList | None, int]:
    row = (
        db.execute(
            select(PriceList)
            .where(PriceList.price_format_id == pf.id)
            .order_by(PriceList.created_at.desc(), PriceList.id.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    if row is None:
        return None, 0
    sku_count = int(
        db.execute(select(func.count(CalculatedPrice.id)).where(CalculatedPrice.price_list_id == row.id)).scalar() or 0
    )
    return row, sku_count


def _branch_format_row(db: Session, pf: PriceFormat) -> dict:
    assignments = _format_assignments(db, pf)
    latest, sku_count = _latest_price_list_for_format(db, pf)
    pricing_rule = resolve_price_format_pricing_rule(db=db, pf=pf)
    return {
        "id": pf.id,
        "code": pf.code,
        "name": pf.name,
        "branch": pf.branch,
        "referenceBranchId": pf.reference_branch_id or "",
        "sapCategory": pf.sap_category or "",
        "pricingRule": pricing_rule["pricingRuleName"],
        "pricingRuleId": pricing_rule["pricingRuleId"],
        "pricingRuleCode": pricing_rule["pricingRuleCode"],
        "pricingRuleName": pricing_rule["pricingRuleName"],
        "appliedMarkupTemplateId": int(pf.applied_markup_template_id) if getattr(pf, "applied_markup_template_id", None) is not None else None,
        "appliedBendTemplateId": int(pf.applied_bend_template_id) if getattr(pf, "applied_bend_template_id", None) is not None else None,
        "appliedNoCompetitorTemplateId": int(pf.applied_no_competitor_template_id) if getattr(pf, "applied_no_competitor_template_id", None) is not None else None,
        "appliedRoundingRuleId": int(pf.rounding_rule_id) if pf.rounding_rule_id is not None else None,
        "roundingRuleId": int(pf.rounding_rule_id) if pf.rounding_rule_id is not None else None,
        "appliedRule": pricing_rule_application_status(db=db, pf=pf),
        "assignedPlkCount": len(assignments),
        "lastGeneratedAt": local_iso(latest.created_at) if latest else "",
        "lastActivationDate": latest.activation_date.isoformat() if latest and latest.activation_date else "",
        "lastRunStatus": latest.status if latest else "нет расчёта",
        "lastPriceListNumber": latest.number if latest else "",
        "lastSkuCount": sku_count,
    }


@app.get("/api/pricing-workflow/branch-formats")
def get_pricing_workflow_branch_formats(
    branch_id: str = Query("", alias="branch_id"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    if branch_id and not user_can_access_branch(current_user, _branch_id_for_name(branch_id), branch_id):
        raise HTTPException(status_code=403, detail="branch is not assigned to current user")
    rows = db.execute(select(PriceFormat).order_by(PriceFormat.code.asc())).scalars().all()
    rows = _filter_price_formats_for_user(rows, current_user)
    if branch_id:
        rows = [row for row in rows if _branch_norm(row.branch) == _branch_norm(branch_id)]
    return [_branch_format_row(db, row) for row in rows]


def _readiness_item(kind: str, label: str, status: str, message: str) -> dict:
    return {"kind": kind, "label": label, "status": status, "message": message}


def _format_readiness(db: Session, pf: PriceFormat, branch_id: str) -> dict:
    reference_branch_id = reference_branch_id_for_price_format(pf)
    product_count = int(db.execute(select(func.count(Product.id))).scalar() or 0)
    stock_count = int(db.execute(select(func.count(BranchStock.id)).where(BranchStock.branch_id == reference_branch_id)).scalar() or 0)
    cost_count = int(db.execute(select(func.count(BranchCost.id)).where(BranchCost.branch_id == reference_branch_id)).scalar() or 0)
    global_rating_count = int(
        db.execute(select(func.count(ProductRating.id)).where(ProductRating.rating_type == "global")).scalar() or 0
    )
    local_rating_count = int(
        db.execute(
            select(func.count(ProductRating.id))
            .where(ProductRating.branch_id == reference_branch_id)
            .where(ProductRating.rating_type == "local")
        ).scalar()
        or 0
    )
    assignments = _format_assignments(db, pf)
    active_assignments = assignments
    mode = str(pf.competitor_price_mode or "regular").strip().lower()
    if mode not in {"regular", "percentile", "mixed"}:
        mode = "regular"
    physical_sources_ready = bool(active_assignments)
    percentile_cfg_count = int(
        db.execute(
            select(func.count(CompetitorPrice.id))
            .where(CompetitorPrice.price_format_id == pf.id)
            .where(CompetitorPrice.product_id.is_(None))
            .where(CompetitorPrice.source_name.like("percentile:%"))
        ).scalar()
        or 0
    )
    percentile_prep = percentile_preparation_to_dict(db, int(pf.id))
    percentile_row_count = int(percentile_prep.get("rowsCount") or 0)
    percentile_sources_ready = percentile_cfg_count > 0 and str(percentile_prep.get("status") or "") == "ready" and percentile_row_count > 0
    percentile_prep_status = str(percentile_prep.get("status") or "")
    percentile_prep_ready_status = (
        "ok"
        if mode == "regular" or percentile_prep_status == "ready"
        else "warning"
        if percentile_prep_status in {"not_configured", "pending", "processing"}
        else "error"
    )
    stale_sources = [row for row in active_assignments if (_date_days_old(row.price_date) or 999) > 2]
    missing_dates = [row for row in active_assignments if row.price_date is None]
    markup_count = int(db.execute(select(func.count(MarkupRange.id)).where(MarkupRange.price_format_id == pf.id)).scalar() or 0)
    bend_count = int(db.execute(select(func.count(BendRange.id)).where(BendRange.price_format_id == pf.id)).scalar() or 0)
    no_comp_count = int(
        db.execute(select(func.count(NoCompetitorMarkupRange.id)).where(NoCompetitorMarkupRange.price_format_id == pf.id)).scalar() or 0
    )

    items = [
        _readiness_item("stock", "Остатки", "ok" if stock_count > 0 else "warning", f"Строк остатков: {stock_count}"),
        _readiness_item("cost", "Себестоимость", "ok" if cost_count > 0 else "warning", f"Строк себестоимости: {cost_count}"),
        _readiness_item("rating_global", "Рейтинг общий", "ok" if global_rating_count > 0 else "warning", f"Строк общего рейтинга: {global_rating_count}"),
        _readiness_item("rating_local", "Рейтинг локальный", "ok" if local_rating_count > 0 else "warning", f"Строк локального рейтинга: {local_rating_count}"),
        _readiness_item(
            "competitors",
            "Назначенные ПЛК",
            "ok" if active_assignments else ("warning" if mode == "percentile" else "error"),
            f"Активных источников: {len(active_assignments)}",
        ),
        _readiness_item(
            "percentile_sources",
            "Назначенные персентили",
            "ok" if percentile_sources_ready else ("warning" if mode == "mixed" else "error" if mode == "percentile" else "ok"),
            f"Источников: {percentile_cfg_count}, строк: {percentile_row_count}",
        ),
        _readiness_item(
            "percentile_preparation",
            "Подготовка персентилей",
            percentile_prep_ready_status,
            str(percentile_prep.get("message") or ""),
        ),
        _readiness_item(
            "competitor_freshness",
            "Актуальность конкурентов",
            "warning" if stale_sources or missing_dates else "ok",
            f"Устаревших источников: {len(stale_sources)}, без даты: {len(missing_dates)}",
        ),
        _readiness_item(
            "pricing_rule",
            "Правило ЦО",
            "ok" if pf.pricing_rule_id or pf.pricing_rule else "error",
            pf.pricing_rule or ("Правило выбрано" if pf.pricing_rule_id else "Не выбрано правило ЦО"),
        ),
        _readiness_item("markup", "Рекомендованные наценки", "ok" if markup_count > 0 else "warning", f"Диапазонов: {markup_count}"),
        _readiness_item("bend", "Прогибы", "ok" if bend_count > 0 else "warning", f"Диапазонов: {bend_count}"),
        _readiness_item("no_competitor", "Наценки без конкурентов", "ok" if no_comp_count > 0 else "warning", f"Диапазонов: {no_comp_count}"),
        _readiness_item("products", "Товары", "ok" if product_count > 0 else "error", f"Товаров в базе: {product_count}"),
    ]
    errors = [item for item in items if item["status"] == "error"]
    warnings = [item for item in items if item["status"] == "warning"]
    return {
        "formatCode": pf.code,
        "formatName": pf.name,
        "branchId": branch_id,
        "referenceBranchId": reference_branch_id,
        "status": "error" if errors else "warning" if warnings else "ok",
        "canGenerate": not errors,
        "items": items,
        "errors": errors,
        "warnings": warnings,
        "physicalSourcesReady": physical_sources_ready,
        "percentileSourcesReady": percentile_sources_ready,
        "percentilePreparation": percentile_prep,
    }


@app.get("/api/pricing-workflow/readiness")
def get_pricing_workflow_readiness(
    branch_id: str = Query("", alias="branch_id"),
    format_codes: str = Query("", alias="format_codes"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    if branch_id and not user_can_access_branch(current_user, _branch_id_for_name(branch_id), branch_id):
        raise HTTPException(status_code=403, detail="branch is not assigned to current user")
    codes = [part.strip() for part in format_codes.split(",") if part.strip()]
    stmt = select(PriceFormat).order_by(PriceFormat.code.asc())
    if codes:
        stmt = stmt.where(PriceFormat.code.in_(codes))
    rows = db.execute(stmt).scalars().all()
    rows = _filter_price_formats_for_user(rows, current_user)
    if branch_id:
        rows = [row for row in rows if _branch_norm(row.branch) == _branch_norm(branch_id)]
    payload = [_format_readiness(db, row, branch_id) for row in rows]
    return {"branchId": branch_id, "items": payload, "canGenerate": all(item["canGenerate"] for item in payload)}


@app.post("/api/pricing-workflow/generate-batch")
def post_pricing_workflow_generate_batch(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    http_preparation_started_at = time.perf_counter()
    branch_id = str(payload.get("branch_id") or payload.get("branchId") or "").strip()
    if branch_id and not user_can_access_branch(current_user, _branch_id_for_name(branch_id), branch_id):
        raise HTTPException(status_code=403, detail="branch is not assigned to current user")
    codes = payload.get("format_codes") or payload.get("formatCodes") or []
    if not isinstance(codes, list) or not codes:
        raise HTTPException(status_code=400, detail="format_codes must be a non-empty list")
    activation_date = payload.get("activation_date") or payload.get("activationDate") or payload.get("date_start") or payload.get("dateStart")
    comment = str(payload.get("comment") or "")
    context = _workflow_context_for_branch(db, branch_id)
    batch_id = f"batch-{now_kz_naive().strftime('%Y%m%d%H%M%S%f')}"
    items: list[dict] = []
    completed = 0
    failed = 0
    conflicts = 0

    for idx, code in enumerate(codes, start=1):
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == str(code))).scalars().first()
        if pf is None:
            failed += 1
            items.append({"formatCode": code, "status": "failed", "progress": 100, "message": "ЦФ не найден", "error": "price format not found"})
            continue
        _ensure_price_format_access(pf, current_user)
        assignments = _format_assignments(db, pf)
        competitor_sources = [
            {
                "id": row.id,
                "sourceType": row.source_type,
                "name": emit_display_name_from_source_key(row.source_key, row.display_name or row.supplier) or row.display_name or row.supplier,
                "coefficient": float(row.coefficient or 1),
                "enabled": True,
            }
            for row in assignments
        ]
        try:
            run = create_workflow_run(
                db=db,
                payload={
                    "pricing_context_id": context.id,
                    "price_format_id": pf.id,
                    "competitor_sources": competitor_sources,
                    "activation_date": activation_date,
                    "user": current_user.username,
                    "comment": comment,
                    "_http_preparation_ms": (time.perf_counter() - http_preparation_started_at) * 1000,
                },
            )
            if run.status == "success":
                completed += 1
                status = "success"
                message = "Прайс-лист сформирован"
                error = ""
            elif run.status == "conflict":
                failed += 1
                conflicts += 1
                status = "conflict"
                message = "Ценовой формат уже рассчитывается или его источники обновляются"
                error = run.error or ""
            else:
                failed += 1
                status = "capacity" if run.status == "capacity" else "failed"
                message = "Расчёт завершился с ошибкой"
                error = run.error or ""
            items.append(
                {
                    "formatCode": pf.code,
                    "formatName": pf.name,
                    "status": status,
                    "progress": 100,
                    "message": message,
                    "error": error,
                    "workflowRunId": run.id,
                    "priceListNumber": run.price_list_number,
                }
            )
        except Exception as exc:
            db.rollback()
            failed += 1
            items.append(
                {
                    "formatCode": pf.code,
                    "formatName": pf.name,
                    "status": "failed",
                    "progress": 100,
                    "message": "Ошибка запуска расчёта",
                    "error": str(exc),
                }
            )

    result = {
        "id": batch_id,
        "branchId": branch_id,
        "status": "failed" if failed and not completed else "warning" if failed else "success",
        "totalFormats": len(codes),
        "completedFormats": completed,
        "failedFormats": failed,
        "startedAt": local_iso(now_kz_naive()),
        "finishedAt": local_iso(now_kz_naive()),
        "items": items,
    }
    if failed and not completed:
        status_code = 409 if conflicts == failed else 503 if all(item.get("status") == "capacity" for item in items) else 400
        raise HTTPException(status_code=status_code, detail={"message": "Не удалось сформировать выбранные ценовые форматы", "items": items})
    return result


@app.get("/api/pricing-workflow/runs/{run_id}")
def get_pricing_workflow_run_status(
    run_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    run = db.get(PricingWorkflowRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="workflow run not found")
    pf = db.get(PriceFormat, run.price_format_id)
    if pf is not None:
        _ensure_price_format_access(pf, current_user)
    return run_to_dict(db=db, run=run, include_items=False)


@app.get("/api/pricing-workflow/recent-results")
def get_pricing_workflow_recent_results(
    branch_id: str = Query("", alias="branch_id"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    if branch_id and not user_can_access_branch(current_user, _branch_id_for_name(branch_id), branch_id):
        raise HTTPException(status_code=403, detail="branch is not assigned to current user")
    stmt = (
        select(PriceList, PriceFormat)
        .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
        .order_by(PriceList.created_at.desc(), PriceList.id.desc())
        .limit(30)
    )
    rows = db.execute(stmt).all()
    rows = [(pl, pf) for pl, pf in rows if user_can_access_branch(current_user, _branch_id_for_name(pf.branch), pf.branch)]
    if branch_id:
        rows = [(pl, pf) for pl, pf in rows if _branch_norm(pf.branch) == _branch_norm(branch_id)]
    out = []
    for pl, pf in rows[:15]:
        sku_count = int(db.execute(select(func.count(CalculatedPrice.id)).where(CalculatedPrice.price_list_id == pl.id)).scalar() or 0)
        out.append(
            {
                "number": pl.number,
                "format": pf.code,
                "branch": pf.branch,
                "date": _fmt_dt(pl.created_at),
                "activationDate": _fmt_d(pl.activation_date),
                "user": pl.user,
                "status": pl.status,
                "skuCount": sku_count,
            }
        )
    return out


def _price_list_by_identifier(db: Session, price_list_id: str) -> tuple[PriceList, PriceFormat]:
    condition = PriceList.number == price_list_id
    if str(price_list_id).isdigit():
        condition = condition | (PriceList.id == int(price_list_id))
    row = (
        db.execute(
            select(PriceList, PriceFormat)
            .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
            .where(condition)
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="price list not found")
    return row[0], row[1]


def _generated_price_list_counts(db: Session, price_list_ids: list[int]) -> dict[int, tuple[int, int]]:
    started_at = time.perf_counter()
    ids = sorted({int(price_list_id) for price_list_id in price_list_ids})
    if not ids:
        return {}
    rows = db.execute(
        select(
            CalculatedPrice.price_list_id,
            func.count(CalculatedPrice.id),
            func.count(CalculatedPrice.id).filter(CalculatedPrice.competitor_price.is_not(None)),
        )
        .where(CalculatedPrice.price_list_id.in_(ids))
        .group_by(CalculatedPrice.price_list_id)
    ).all()
    counts = {
        int(price_list_id): (int(total or 0), int(with_competitors or 0))
        for price_list_id, total, with_competitors in rows
    }
    logger.debug(
        "[PERF] operation=generated_price_list_counts elapsed_ms=%.2f list_ids=%s rows=%s",
        (time.perf_counter() - started_at) * 1000,
        len(ids),
        len(rows),
    )
    return counts


def _generated_price_list_summary(
    db: Session,
    pl: PriceList,
    pf: PriceFormat,
    *,
    counts: dict[int, tuple[int, int]] | None = None,
) -> dict:
    resolved_counts = counts if counts is not None else _generated_price_list_counts(db, [int(pl.id)])
    sku_count, with_competitors = resolved_counts.get(int(pl.id), (0, 0))
    pricing_rule = resolve_price_format_pricing_rule(db=db, pf=pf)
    return {
        "id": pl.id,
        "number": pl.number,
        "format": pf.code,
        "formatName": pf.name,
        "branch": pf.branch,
        "pricingRule": pricing_rule["pricingRuleName"],
        "pricingRuleId": pricing_rule["pricingRuleId"],
        "pricingRuleCode": pricing_rule["pricingRuleCode"],
        "pricingRuleName": pricing_rule["pricingRuleName"],
        "date": _fmt_dt(pl.created_at),
        "createdAt": local_iso(pl.created_at) if pl.created_at else "",
        "activationDate": _fmt_d(pl.activation_date),
        "user": pl.user,
        "generatedBy": getattr(pl, "generated_by", "") or pl.user,
        "skuCount": sku_count,
        "withCompetitors": with_competitors,
        "withoutCompetitors": max(0, sku_count - with_competitors),
        "status": pl.status or "generated",
        "hasSnapshot": bool(getattr(pl, "run_snapshot_json", "") and getattr(pl, "run_snapshot_json", "") != "{}"),
        "revision": "",
        "comment": "",
    }


REPORT_RANK_1_HEADERS = [
    ("customerCategory", "Категория клиента"),
    ("material", "Материал"),
    ("materialName", "Краткий Tекст Материала"),
    ("manufacturer", "Производитель"),
    ("top1500", "ТОП-1500"),
    ("newPrice", "Новая цена"),
    ("rank", "Ранг 1"),
]

REPORT_DECREASE_HEADERS = [
    ("region", "Регион"),
    ("customerCategory", "Категория клиента"),
    ("material", "Материал"),
    ("name", "Краткий Tекст Материала"),
    ("top1500", "ТОП - 1500"),
    ("newPrice", "нов цена с НДС"),
    ("oldPrice", "Старая цена"),
    ("decreaseKzt", "Снижение в тг"),
    ("decreasePercent", "Снижение в %"),
    ("manufacturer", "Производитель"),
]

REPORT_CURRENCY_FORMAT = '_-* #,##0.00\\ [$₸-43F]_-;\\-* #,##0.00\\ [$₸-43F]_-;_-* "-"??\\ [$₸-43F]_-;_-@_-'
REPORT_PERCENT_FORMAT = "0.0%"
REPORT_MAX_CONTEXTS = 24
REPORT_INVALID_SHEET_CHARS = re.compile(r"[\\/\?\*\[\]:]")


def _rank_sheet_title(category: str) -> str:
    normalized = str(category or "").strip()
    mapping = {
        "1": "КАТ 1",
        "2": "КАТ 2",
        "VIP": "КАТ ВИП",
        "SuperVIP": "КАТ СУПЕРВИП",
    }
    return mapping.get(normalized, f"КАТ {normalized}" if normalized else "РАНГ 1")


def _decrease_sheet_title(category: str) -> str:
    normalized = str(category or "").strip()
    mapping = {
        "1": "кат 1",
        "2": "кат 2",
        "VIP": "ВИП",
        "SuperVIP": "суперВИП",
    }
    return mapping.get(normalized, normalized or "Снижение")


def _safe_excel_sheet_name(raw: object, used: set[str] | None = None) -> str:
    used = used if used is not None else set()
    base = REPORT_INVALID_SHEET_CHARS.sub(" ", str(raw or "").strip())
    base = re.sub(r"\s+", " ", base).strip("' ").strip() or "Report"
    candidate = base[:31]
    index = 2
    while candidate in used:
        suffix = f" ({index})"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        index += 1
    used.add(candidate)
    return candidate


def _report_sheet_title_for_format(pf: PriceFormat, used: set[str] | None = None) -> str:
    label = str(pf.name or "").strip() or str(pf.code or "").strip() or f"Format {pf.id}"
    code = str(pf.code or "").strip()
    if code and code not in label:
        label = f"{label} {code}"
    return _safe_excel_sheet_name(label, used)


def _report_price_list_context(db: Session, price_list_id: str, current_user: AppUser) -> tuple[PriceList, PriceFormat, dict]:
    pl, pf = _price_list_by_identifier(db, price_list_id)
    _ensure_price_format_access(pf, current_user)
    return pl, pf, _report_context_dict(db, pl, pf, _previous_price_list_for_report(db, pl))


def _latest_report_price_list_for_format(
    db: Session,
    price_format_id: int,
    activation_date: date,
) -> PriceList | None:
    stmt = (
        select(PriceList)
        .where(PriceList.price_format_id == price_format_id)
        .where(PriceList.activation_date == activation_date)
    )
    return (
        db.execute(
            stmt.order_by(PriceList.created_at.desc(), PriceList.id.desc()).limit(1)
        )
        .scalars()
        .first()
    )


def _resolve_report_price_lists(
    db: Session,
    price_format_id: int,
    current_activation_date: date,
    previous_activation_date: date | None = None,
) -> tuple[PriceList | None, PriceList | None]:
    current = _latest_report_price_list_for_format(db, price_format_id, current_activation_date)
    resolved_previous_activation_date = previous_activation_date
    if resolved_previous_activation_date is None:
        resolved_previous_activation_date = db.scalar(
            select(func.max(PriceList.activation_date))
            .where(PriceList.price_format_id == price_format_id)
            .where(PriceList.activation_date < current_activation_date)
        )
    previous = (
        _latest_report_price_list_for_format(db, price_format_id, resolved_previous_activation_date)
        if resolved_previous_activation_date is not None
        else None
    )
    return current, previous


def _report_context_dict(
    db: Session,
    pl: PriceList | None,
    pf: PriceFormat,
    previous_pl: PriceList | None = None,
    *,
    requested_current_activation_date: date | None = None,
    requested_previous_activation_date: date | None = None,
    comparison_mode: str = "auto",
) -> dict:
    summary = _generated_price_list_summary(db, pl, pf) if pl is not None else {"skuCount": 0}
    current_available = pl is not None
    previous_available = previous_pl is not None
    warnings: list[str] = []
    format_label = str(pf.code or pf.name or pf.id)
    if requested_current_activation_date is not None and not current_available:
        warnings.append(f"Для ЦФ {format_label} отсутствует прайс с датой действия {requested_current_activation_date.strftime('%d.%m.%Y')}.")
    if comparison_mode == "manual" and requested_previous_activation_date is not None and not previous_available:
        warnings.append(f"Для ЦФ {format_label} отсутствует прайс с датой действия {requested_previous_activation_date.strftime('%d.%m.%Y')}.")
    return {
        "priceListId": pl.id if pl is not None else None,
        "priceListNumber": pl.number if pl is not None else "",
        "branch": pf.branch,
        "priceFormatId": pf.id,
        "priceFormatCode": pf.code,
        "priceFormatName": pf.name,
        "customerCategory": pf.sap_category or "",
        "calculatedAt": local_iso(pl.created_at) if pl is not None and pl.created_at else "",
        "calculatedAtDisplay": _fmt_dt(pl.created_at) if pl is not None else "",
        "totalCalculated": summary["skuCount"],
        "requestedCurrentActivationDate": requested_current_activation_date.isoformat() if requested_current_activation_date else None,
        "requestedPreviousActivationDate": requested_previous_activation_date.isoformat() if requested_previous_activation_date else None,
        "comparisonMode": comparison_mode,
        "currentPriceListId": pl.id if pl is not None else None,
        "currentPriceListNumber": pl.number if pl is not None else "",
        "currentActivationDate": pl.activation_date.isoformat() if pl is not None and pl.activation_date else None,
        "currentCreatedAt": local_iso(pl.created_at) if pl is not None and pl.created_at else None,
        "previousPriceListId": previous_pl.id if previous_pl is not None else None,
        "previousPriceListNumber": previous_pl.number if previous_pl is not None else "",
        "previousActivationDate": previous_pl.activation_date.isoformat() if previous_pl is not None and previous_pl.activation_date else None,
        "previousCreatedAt": local_iso(previous_pl.created_at) if previous_pl is not None and previous_pl.created_at else None,
        "currentAvailable": current_available,
        "previousAvailable": previous_available,
        "comparisonAvailable": current_available and previous_available,
        "warnings": warnings,
    }


def _parse_report_contexts_payload(db: Session, payload: dict, current_user: AppUser) -> tuple[str, list[tuple[PriceList | None, PriceList | None, PriceFormat, dict]]]:
    branch = _canonical_user_selected_branch(payload.get("branch"), field_name="branch")
    if not branch:
        raise HTTPException(status_code=400, detail="branch is required")
    contexts_in = payload.get("contexts")
    if not isinstance(contexts_in, list) or not contexts_in:
        raise HTTPException(status_code=400, detail="contexts are required")
    if len(contexts_in) > REPORT_MAX_CONTEXTS:
        raise HTTPException(status_code=400, detail=f"too many contexts; max {REPORT_MAX_CONTEXTS}")

    def parse_activation_date(value: object, field_name: str) -> date | None:
        if value in (None, ""):
            return None
        try:
            return date.fromisoformat(str(value).strip())
        except Exception:
            raise HTTPException(status_code=400, detail=f"{field_name} must be ISO date (YYYY-MM-DD)")

    legacy_activation_date = parse_activation_date(
        payload.get("activationDate") if payload.get("activationDate") not in (None, "") else payload.get("activation_date"),
        "activationDate",
    )
    requested_activation_date = parse_activation_date(
        payload.get("currentActivationDate") if payload.get("currentActivationDate") not in (None, "") else payload.get("current_activation_date"),
        "currentActivationDate",
    )
    if legacy_activation_date is not None and requested_activation_date is not None and legacy_activation_date != requested_activation_date:
        raise HTTPException(status_code=400, detail="activationDate and currentActivationDate must be equal when both are provided")
    requested_activation_date = requested_activation_date or legacy_activation_date
    requested_previous_activation_date = parse_activation_date(
        payload.get("previousActivationDate") if payload.get("previousActivationDate") not in (None, "") else payload.get("previous_activation_date"),
        "previousActivationDate",
    )
    if requested_previous_activation_date is not None and requested_activation_date is None:
        raise HTTPException(status_code=400, detail="currentActivationDate is required when previousActivationDate is provided")
    comparison_mode = "manual" if requested_previous_activation_date is not None else "auto"
    if requested_activation_date is not None and requested_previous_activation_date is not None and requested_previous_activation_date >= requested_activation_date:
        raise HTTPException(status_code=400, detail="previousActivationDate must be earlier than currentActivationDate")

    seen_formats: set[int] = set()
    contexts: list[tuple[PriceList | None, PriceList | None, PriceFormat, dict]] = []
    for raw in contexts_in:
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="invalid context")
        try:
            price_format_id = int(raw.get("priceFormatId"))
        except Exception:
            raise HTTPException(status_code=400, detail="priceFormatId is required")
        if price_format_id in seen_formats:
            raise HTTPException(status_code=400, detail="duplicate price format")
        seen_formats.add(price_format_id)

        pf = db.get(PriceFormat, price_format_id)
        if pf is None:
            raise HTTPException(status_code=404, detail="price format not found")
        _ensure_price_format_access(pf, current_user)
        if pf.branch != branch:
            raise HTTPException(status_code=400, detail="all selected formats must belong to requested branch")

        previous_pl: PriceList | None = None
        price_list_id = raw.get("priceListId")
        if requested_activation_date is not None:
            pl, previous_pl = _resolve_report_price_lists(db, pf.id, requested_activation_date, requested_previous_activation_date)
        elif price_list_id in (None, ""):
            raise HTTPException(status_code=400, detail="activationDate is required for automatic report selection")
        else:
            pl, pl_pf = _price_list_by_identifier(db, str(price_list_id))
            _ensure_price_format_access(pl_pf, current_user)
            if pl_pf.id != pf.id or pl.price_format_id != pf.id:
                raise HTTPException(status_code=400, detail="price list does not belong to selected price format")
            previous_pl = _previous_price_list_for_report(db, pl)
        contexts.append((pl, previous_pl, pf, _report_context_dict(
            db,
            pl,
            pf,
            previous_pl,
            requested_current_activation_date=requested_activation_date or pl.activation_date,
            requested_previous_activation_date=requested_previous_activation_date,
            comparison_mode=comparison_mode,
        )))
    return branch, contexts


def _report_base_stmt(price_list_id: int):
    return (
        select(CalculatedPrice, Product, ProductExtra)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .where(CalculatedPrice.price_list_id == price_list_id)
    )


def _previous_price_list_for_report(db: Session, pl: PriceList) -> PriceList | None:
    if pl.price_format_id is None or pl.activation_date is None:
        return None
    _current, previous = _resolve_report_price_lists(db, int(pl.price_format_id), pl.activation_date)
    return previous


def _apply_report_search(stmt, q: str | None):
    if not q or not q.strip():
        return stmt
    like = f"%{q.strip()}%"
    return stmt.where((Product.code.ilike(like)) | (Product.name.ilike(like)) | (ProductExtra.manufacturer.ilike(like)))


def _report_top1500_value(cp: CalculatedPrice, product: Product) -> int:
    if cp.rating_global is not None:
        return int(cp.rating_global)
    if product.top_rank is not None:
        return int(product.top_rank)
    return 0


def _rank_1_row(cp: CalculatedPrice, product: Product, extra: ProductExtra | None, pf: PriceFormat) -> dict:
    return {
        "priceFormatId": pf.id,
        "priceFormatCode": pf.code,
        "priceFormatName": pf.name,
        "customerCategory": pf.sap_category or "",
        "material": product.code,
        "materialName": product.name,
        "manufacturer": extra.manufacturer if extra else "",
        "top1500": _report_top1500_value(cp, product),
        "newPrice": float(cp.final_price) if cp.final_price is not None else None,
        "competitorPrice": float(cp.lowest_competitor_price or cp.competitor_price) if (cp.lowest_competitor_price is not None or cp.competitor_price is not None) else None,
        "rank": 1,
    }


def _decrease_row(cp: CalculatedPrice, previous_cp: CalculatedPrice, product: Product, extra: ProductExtra | None, pf: PriceFormat) -> dict:
    old_price = float(previous_cp.final_price) if previous_cp.final_price is not None else None
    new_price = float(cp.final_price) if cp.final_price is not None else None
    decrease_kzt = new_price - old_price if old_price is not None and new_price is not None else None
    decrease_percent = (new_price - old_price) / old_price if old_price and new_price is not None else None
    return {
        "priceFormatId": pf.id,
        "priceFormatCode": pf.code,
        "priceFormatName": pf.name,
        "region": pf.branch or "",
        "customerCategory": pf.sap_category or "",
        "material": product.code,
        "name": product.name,
        "manufacturer": extra.manufacturer if extra else "",
        "top1500": _report_top1500_value(cp, product),
        "oldPrice": old_price,
        "newPrice": new_price,
        "decreaseKzt": decrease_kzt,
        "decreasePercent": round(decrease_percent, 6) if decrease_percent is not None else None,
    }


def _paginated_report_response(
    *,
    db: Session,
    stmt,
    count_stmt,
    page: int,
    limit: int,
    context: dict,
    row_builder,
) -> dict:
    total = int(db.scalar(count_stmt) or 0)
    rows = db.execute(stmt.offset((page - 1) * limit).limit(limit)).all()
    return {
        "items": [row_builder(cp, product, extra) for cp, product, extra in rows],
        "total": total,
        "page": page,
        "limit": limit,
        "context": context,
    }


def _paginate_rows(rows: list[dict], page: int, limit: int) -> list[dict]:
    start = (page - 1) * limit
    return rows[start : start + limit]


def _rank_rows_for_context(db: Session, pl: PriceList, pf: PriceFormat, q: str | None = None) -> list[dict]:
    stmt = _apply_report_search(_report_base_stmt(pl.id).where(CalculatedPrice.zone == "left"), q)
    stmt = stmt.order_by(Product.name.asc(), Product.code.asc())
    return [_rank_1_row(cp, product, extra, pf) for cp, product, extra in db.execute(stmt).all()]


def _decrease_rows_for_context(
    db: Session,
    pl: PriceList,
    pf: PriceFormat,
    q: str | None = None,
    *,
    previous_pl: PriceList | None = None,
    previous_resolved: bool = False,
) -> tuple[list[dict], str]:
    if not previous_resolved:
        previous_pl = _previous_price_list_for_report(db, pl)
    if previous_pl is None:
        return [], ""
    PreviousCalculatedPrice = aliased(CalculatedPrice)
    decrease_fraction = (CalculatedPrice.final_price - PreviousCalculatedPrice.final_price) / PreviousCalculatedPrice.final_price
    conditions = (
        PreviousCalculatedPrice.final_price.is_not(None),
        CalculatedPrice.final_price.is_not(None),
        PreviousCalculatedPrice.final_price > 0,
        CalculatedPrice.final_price < PreviousCalculatedPrice.final_price,
    )
    stmt = (
        select(CalculatedPrice, PreviousCalculatedPrice, Product, ProductExtra)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .join(
            PreviousCalculatedPrice,
            (PreviousCalculatedPrice.product_id == CalculatedPrice.product_id)
            & (PreviousCalculatedPrice.price_list_id == previous_pl.id),
        )
        .where(CalculatedPrice.price_list_id == pl.id)
        .where(*conditions)
    )
    stmt = _apply_report_search(stmt, q)
    stmt = stmt.order_by(decrease_fraction.asc(), Product.name.asc(), Product.code.asc())
    rows = [_decrease_row(cp, previous_cp, product, extra, pf) for cp, previous_cp, product, extra in db.execute(stmt).all()]
    return rows, previous_pl.number


def _combined_report_context(branch: str, contexts: list[tuple[PriceList | None, PriceList | None, PriceFormat, dict]]) -> dict:
    return {
        "branch": branch,
        "activationDate": next((context.get("currentActivationDate") for _pl, _previous_pl, _pf, context in contexts if context.get("currentActivationDate")), None),
        "currentActivationDate": next((context.get("requestedCurrentActivationDate") for _pl, _previous_pl, _pf, context in contexts if context.get("requestedCurrentActivationDate")), None),
        "previousActivationDate": next((context.get("requestedPreviousActivationDate") for _pl, _previous_pl, _pf, context in contexts if context.get("requestedPreviousActivationDate")), None),
        "comparisonMode": next((context.get("comparisonMode") for _pl, _previous_pl, _pf, context in contexts), "auto"),
        "selectedFormatCount": len(contexts),
        "contexts": [context for _pl, _previous_pl, _pf, context in contexts],
    }


def _combined_report_filename(report_name: str, branch: str, fmt: str) -> str:
    return f"{report_name} {branch} {datetime.now().strftime('%d.%m.%Y')}.{fmt}"


def _write_report_sheet(ws, rows: list[dict], headers: list[tuple[str, str]]) -> None:
    ws.append([label for _, label in headers])
    for row in rows:
        ws.append([row.get(key, "") for key, _ in headers])
    ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
    for column_index, (key, _label) in enumerate(headers, start=1):
        column_letter = get_column_letter(column_index)
        ws.column_dimensions[column_letter].width = 18
        ws.cell(row=1, column=column_index).alignment = Alignment(wrap_text=True, vertical="top")
        if key in {"oldPrice", "newPrice", "decreaseKzt"}:
            for row_index in range(2, ws.max_row + 1):
                ws.cell(row=row_index, column=column_index).number_format = REPORT_CURRENCY_FORMAT
        if key == "decreasePercent":
            for row_index in range(2, ws.max_row + 1):
                ws.cell(row=row_index, column=column_index).number_format = REPORT_PERCENT_FORMAT
    ws.freeze_panes = "A2"


def _export_report_workbook_xlsx(*, sheets: list[tuple[PriceFormat, list[dict]]], headers: list[tuple[str, str]], filename: str):
    wb = Workbook()
    wb.remove(wb.active)
    used_titles: set[str] = set()
    for pf, rows in sheets:
        ws = wb.create_sheet(_report_sheet_title_for_format(pf, used_titles))
        _write_report_sheet(ws, rows, headers)
    if not wb.worksheets:
        ws = wb.create_sheet(_safe_excel_sheet_name("Report", used_titles))
        _write_report_sheet(ws, [], headers)
    bio = io.BytesIO()
    wb.save(bio)
    return StreamingResponse(
        iter([bio.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/reports/price-lists")
def get_report_price_lists(
    branch: str | None = Query(None),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    stmt = (
        select(PriceList, PriceFormat)
        .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
        .order_by(PriceList.created_at.desc(), PriceList.id.desc())
    )
    if branch:
        stmt = stmt.where(PriceFormat.branch == branch)
    if format_code:
        stmt = stmt.where(PriceFormat.code == format_code)
    rows = db.execute(stmt.limit(200)).all()
    rows = [(pl, pf) for pl, pf in rows if user_can_access_branch(current_user, _branch_id_for_name(pf.branch), pf.branch)]
    counts = _generated_price_list_counts(db, [int(pl.id) for pl, _pf in rows])
    return [_generated_price_list_summary(db, pl, pf, counts=counts) for pl, pf in rows]


@app.get("/api/reports/contexts")
def get_report_contexts(
    branch: str = Query(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    selected_branch = _canonical_user_selected_branch(branch, field_name="branch")
    stmt = select(PriceFormat).where(PriceFormat.branch == selected_branch).order_by(PriceFormat.name.asc(), PriceFormat.code.asc())
    formats = _filter_price_formats_for_user(list(db.execute(stmt).scalars().all()), current_user)
    price_lists_by_format: dict[int, list[PriceList]] = {}
    for pf in formats:
        price_lists_by_format[int(pf.id)] = list(
            db.execute(
                select(PriceList)
                .where(PriceList.price_format_id == pf.id)
                .order_by(PriceList.created_at.desc(), PriceList.id.desc())
            )
            .scalars()
            .all()
        )
    all_price_lists = [price_list for rows in price_lists_by_format.values() for price_list in rows]
    counts = _generated_price_list_counts(db, [int(pl.id) for pl in all_price_lists])
    output = []
    for pf in formats:
        price_lists = price_lists_by_format[int(pf.id)]
        summaries = []
        for pl in price_lists:
            summary = _generated_price_list_summary(db, pl, pf, counts=counts)
            summary["activationDateDisplay"] = summary.get("activationDate") or ""
            summary["activationDate"] = pl.activation_date.isoformat() if pl.activation_date else ""
            summaries.append(summary)
        latest_by_activation_date: dict[str, dict] = {}
        for summary in summaries:
            activation_date_value = str(summary.get("activationDate") or "").strip()
            if activation_date_value and activation_date_value not in latest_by_activation_date:
                latest_by_activation_date[activation_date_value] = summary
        available_activation_dates = sorted(latest_by_activation_date, reverse=True)
        output.append(
            {
                "priceFormat": _price_format_to_dict(db, pf),
                "priceLists": summaries,
                "availableActivationDates": available_activation_dates,
                "latestPriceListsByActivationDate": [
                    latest_by_activation_date[activation_date_value]
                    for activation_date_value in available_activation_dates
                ],
                "latestPriceList": latest_by_activation_date.get(available_activation_dates[0]) if available_activation_dates else None,
            }
        )
    return output


@app.post("/api/reports/rank-1/query")
def query_rank_1_report(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    page = max(1, int(payload.get("page") or 1))
    limit = min(500, max(1, int(payload.get("limit") or 100)))
    q = str(payload.get("q") or "").strip() or None
    branch, contexts = _parse_report_contexts_payload(db, payload, current_user)
    rows: list[dict] = []
    total_calculated = 0
    for pl, _previous_pl, pf, context in contexts:
        if pl is None:
            continue
        context_rows = _rank_rows_for_context(db, pl, pf, q)
        rows.extend(context_rows)
        total_calculated += int(context.get("totalCalculated") or 0)
    rows.sort(key=lambda row: (str(row.get("priceFormatName") or ""), str(row.get("materialName") or ""), str(row.get("material") or "")))
    total = len(rows)
    return {
        "items": _paginate_rows(rows, page, limit),
        "total": total,
        "page": page,
        "limit": limit,
        "context": _combined_report_context(branch, contexts),
        "summary": {
            "totalRank1": total,
            "sharePercent": round(total / total_calculated, 6) if total_calculated else 0,
            "totalFormats": len(contexts),
        },
    }


@app.post("/api/reports/decreases/query")
def query_decreases_report(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    page = max(1, int(payload.get("page") or 1))
    limit = min(500, max(1, int(payload.get("limit") or 100)))
    q = str(payload.get("q") or "").strip() or None
    branch, contexts = _parse_report_contexts_payload(db, payload, current_user)
    rows: list[dict] = []
    context_payloads = []
    for pl, previous_pl, pf, context in contexts:
        context_rows, previous_number = ([], "") if pl is None else _decrease_rows_for_context(
            db, pl, pf, q, previous_pl=previous_pl, previous_resolved=True
        )
        rows.extend(context_rows)
        enriched = dict(context)
        enriched["previousPriceListNumber"] = previous_number
        context_payloads.append(enriched)
    rows.sort(key=lambda row: (float(row.get("decreasePercent") or 0), str(row.get("priceFormatName") or ""), str(row.get("material") or "")))
    total_decrease_amount = sum(float(row.get("decreaseKzt") or 0) for row in rows)
    avg_percent = sum(float(row.get("decreasePercent") or 0) for row in rows) / len(rows) if rows else 0
    total = len(rows)
    return {
        "items": _paginate_rows(rows, page, limit),
        "total": total,
        "page": page,
        "limit": limit,
        "context": {
            "branch": branch,
            "activationDate": next((context.get("currentActivationDate") for context in context_payloads if context.get("currentActivationDate")), None),
            "currentActivationDate": next((context.get("requestedCurrentActivationDate") for context in context_payloads if context.get("requestedCurrentActivationDate")), None),
            "previousActivationDate": next((context.get("requestedPreviousActivationDate") for context in context_payloads if context.get("requestedPreviousActivationDate")), None),
            "comparisonMode": next((context.get("comparisonMode") for context in context_payloads), "auto"),
            "selectedFormatCount": len(contexts),
            "contexts": context_payloads,
        },
        "summary": {
            "totalDecreases": total,
            "totalDecreaseKzt": total_decrease_amount,
            "averageDecreasePercent": round(avg_percent, 6),
            "totalFormats": len(contexts),
        },
    }


@app.post("/api/reports/rank-1/export.xlsx")
def export_rank_1_report_combined(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    q = str(payload.get("q") or "").strip() or None
    branch, contexts = _parse_report_contexts_payload(db, payload, current_user)
    sheets = [(pf, _rank_rows_for_context(db, pl, pf, q) if pl is not None else []) for pl, _previous_pl, pf, _context in contexts]
    return _export_report_workbook_xlsx(
        sheets=sheets,
        headers=REPORT_RANK_1_HEADERS,
        filename=_combined_report_filename("РАНГ 1", branch, "xlsx"),
    )


@app.post("/api/reports/decreases/export.xlsx")
def export_decreases_report_combined(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    q = str(payload.get("q") or "").strip() or None
    branch, contexts = _parse_report_contexts_payload(db, payload, current_user)
    sheets = []
    for pl, previous_pl, pf, _context in contexts:
        rows, _previous_number = ([], "") if pl is None else _decrease_rows_for_context(
            db, pl, pf, q, previous_pl=previous_pl, previous_resolved=True
        )
        sheets.append((pf, rows))
    return _export_report_workbook_xlsx(
        sheets=sheets,
        headers=REPORT_DECREASE_HEADERS,
        filename=_combined_report_filename("Снижение", branch, "xlsx"),
    )


@app.get("/api/reports/rank-1")
def get_rank_1_report(
    price_list_id: str = Query(...),
    q: str | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf, context = _report_price_list_context(db, price_list_id, current_user)
    stmt = _apply_report_search(_report_base_stmt(pl.id).where(CalculatedPrice.zone == "left"), q)
    stmt = stmt.order_by(Product.name.asc(), Product.code.asc())
    count_stmt = select(func.count(CalculatedPrice.id)).select_from(CalculatedPrice).join(Product).outerjoin(ProductExtra).where(CalculatedPrice.price_list_id == pl.id, CalculatedPrice.zone == "left")
    count_stmt = _apply_report_search(count_stmt, q)
    total_calculated = int(context.get("totalCalculated") or 0)
    total_rank_1 = int(db.scalar(select(func.count(CalculatedPrice.id)).where(CalculatedPrice.price_list_id == pl.id, CalculatedPrice.zone == "left")) or 0)
    payload = _paginated_report_response(
        db=db,
        stmt=stmt,
        count_stmt=count_stmt,
        page=page,
        limit=limit,
        context=context,
        row_builder=lambda cp, product, extra: _rank_1_row(cp, product, extra, pf),
    )
    payload["summary"] = {
        "totalRank1": total_rank_1,
        "sharePercent": round(total_rank_1 / total_calculated, 6) if total_calculated else 0,
    }
    return payload


@app.get("/api/reports/decreases")
def get_decreases_report(
    price_list_id: str = Query(...),
    q: str | None = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf, context = _report_price_list_context(db, price_list_id, current_user)
    previous_pl = _previous_price_list_for_report(db, pl)
    context["previousPriceListNumber"] = previous_pl.number if previous_pl else ""
    if previous_pl is None:
        return {
            "items": [],
            "total": 0,
            "page": page,
            "limit": limit,
            "context": context,
            "summary": {
                "totalDecreases": 0,
                "totalDecreaseKzt": 0,
                "averageDecreasePercent": 0,
            },
        }
    PreviousCalculatedPrice = aliased(CalculatedPrice)
    decrease_fraction = (CalculatedPrice.final_price - PreviousCalculatedPrice.final_price) / PreviousCalculatedPrice.final_price
    conditions = (
        PreviousCalculatedPrice.final_price.is_not(None),
        CalculatedPrice.final_price.is_not(None),
        PreviousCalculatedPrice.final_price > 0,
        CalculatedPrice.final_price < PreviousCalculatedPrice.final_price,
    )
    base_stmt = (
        select(CalculatedPrice, PreviousCalculatedPrice, Product, ProductExtra)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .join(
            PreviousCalculatedPrice,
            (PreviousCalculatedPrice.product_id == CalculatedPrice.product_id)
            & (PreviousCalculatedPrice.price_list_id == previous_pl.id),
        )
        .where(CalculatedPrice.price_list_id == pl.id)
        .where(*conditions)
    )
    stmt = _apply_report_search(base_stmt, q)
    stmt = stmt.order_by(decrease_fraction.asc(), Product.name.asc(), Product.code.asc())
    count_stmt = (
        select(func.count(CalculatedPrice.id))
        .select_from(CalculatedPrice)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .join(
            PreviousCalculatedPrice,
            (PreviousCalculatedPrice.product_id == CalculatedPrice.product_id)
            & (PreviousCalculatedPrice.price_list_id == previous_pl.id),
        )
        .where(CalculatedPrice.price_list_id == pl.id, *conditions)
    )
    count_stmt = _apply_report_search(count_stmt, q)
    total_decreases = int(db.scalar(count_stmt) or 0)
    aggregate_stmt = (
        select(
            func.sum(CalculatedPrice.final_price - PreviousCalculatedPrice.final_price),
            func.avg(decrease_fraction),
        )
        .select_from(CalculatedPrice)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .join(
            PreviousCalculatedPrice,
            (PreviousCalculatedPrice.product_id == CalculatedPrice.product_id)
            & (PreviousCalculatedPrice.price_list_id == previous_pl.id),
        )
        .where(CalculatedPrice.price_list_id == pl.id, *conditions)
    )
    aggregate_stmt = _apply_report_search(aggregate_stmt, q)
    total_decrease_amount, avg_decrease_percent = db.execute(aggregate_stmt).one()
    total = int(db.scalar(count_stmt) or 0)
    rows = db.execute(stmt.offset((page - 1) * limit).limit(limit)).all()
    payload = {
        "items": [_decrease_row(cp, previous_cp, product, extra, pf) for cp, previous_cp, product, extra in rows],
        "total": total,
        "page": page,
        "limit": limit,
        "context": context,
    }
    payload["summary"] = {
        "totalDecreases": total_decreases,
        "totalDecreaseKzt": float(total_decrease_amount or 0),
        "averageDecreasePercent": round(float(avg_decrease_percent or 0), 6),
    }
    return payload


def _report_filename(report_name: str, context: dict, fmt: str) -> str:
    branch = str(context.get("branch") or "").strip() or "Все филиалы"
    raw_date = str(context.get("calculatedAt") or "")[:10]
    display_date = raw_date
    try:
        display_date = datetime.fromisoformat(raw_date).strftime("%d.%m.%Y")
    except Exception:
        pass
    return f"{report_name} {branch} {display_date}.{fmt}"


def _export_report_xlsx(*, rows: list[dict], headers: list[tuple[str, str]], sheet_title: str, filename: str):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    _write_report_sheet(ws, rows, headers)
    bio = io.BytesIO()
    wb.save(bio)
    return StreamingResponse(
        iter([bio.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/reports/rank-1/export.xlsx")
def export_rank_1_report(
    price_list_id: str = Query(...),
    q: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf, context = _report_price_list_context(db, price_list_id, current_user)
    stmt = _apply_report_search(_report_base_stmt(pl.id).where(CalculatedPrice.zone == "left"), q)
    rows = [_rank_1_row(cp, product, extra, pf) for cp, product, extra in db.execute(stmt.order_by(Product.name.asc(), Product.code.asc())).all()]
    return _export_report_xlsx(rows=rows, headers=REPORT_RANK_1_HEADERS, sheet_title=_report_sheet_title_for_format(pf), filename=_report_filename("РАНГ 1", context, "xlsx"))


@app.get("/api/reports/decreases/export.xlsx")
def export_decreases_report(
    price_list_id: str = Query(...),
    q: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf, context = _report_price_list_context(db, price_list_id, current_user)
    previous_pl = _previous_price_list_for_report(db, pl)
    if previous_pl is None:
        return _export_report_xlsx(rows=[], headers=REPORT_DECREASE_HEADERS, sheet_title=_report_sheet_title_for_format(pf), filename=_report_filename("Снижение", context, "xlsx"))
    PreviousCalculatedPrice = aliased(CalculatedPrice)
    decrease_fraction = (CalculatedPrice.final_price - PreviousCalculatedPrice.final_price) / PreviousCalculatedPrice.final_price
    conditions = (
        PreviousCalculatedPrice.final_price.is_not(None),
        CalculatedPrice.final_price.is_not(None),
        PreviousCalculatedPrice.final_price > 0,
        CalculatedPrice.final_price < PreviousCalculatedPrice.final_price,
    )
    stmt = (
        select(CalculatedPrice, PreviousCalculatedPrice, Product, ProductExtra)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .join(
            PreviousCalculatedPrice,
            (PreviousCalculatedPrice.product_id == CalculatedPrice.product_id)
            & (PreviousCalculatedPrice.price_list_id == previous_pl.id),
        )
        .where(CalculatedPrice.price_list_id == pl.id)
        .where(*conditions)
    )
    stmt = _apply_report_search(stmt, q)
    rows = [_decrease_row(cp, previous_cp, product, extra, pf) for cp, previous_cp, product, extra in db.execute(stmt.order_by(decrease_fraction.asc(), Product.name.asc(), Product.code.asc())).all()]
    return _export_report_xlsx(rows=rows, headers=REPORT_DECREASE_HEADERS, sheet_title=_report_sheet_title_for_format(pf), filename=_report_filename("Снижение", context, "xlsx"))


@app.get("/api/generated-price-lists")
def get_generated_price_lists(
    branch: str | None = Query(None),
    format_code: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    search: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    stmt = (
        select(PriceList, PriceFormat)
        .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
        .order_by(PriceList.created_at.desc(), PriceList.id.desc())
    )
    if branch:
        stmt = stmt.where(PriceFormat.branch == branch)
    if format_code:
        stmt = stmt.where(PriceFormat.code == format_code)
    if date_from:
        try:
            stmt = stmt.where(PriceList.created_at >= datetime.fromisoformat(date_from))
        except Exception:
            pass
    if date_to:
        try:
            stmt = stmt.where(PriceList.created_at < datetime.fromisoformat(date_to) + timedelta(days=1))
        except Exception:
            pass
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where((PriceList.number.ilike(like)) | (PriceFormat.code.ilike(like)) | (PriceFormat.name.ilike(like)))
    rows = db.execute(stmt.limit(200)).all()
    rows = [(pl, pf) for pl, pf in rows if user_can_access_branch(current_user, _branch_id_for_name(pf.branch), pf.branch)]
    counts = _generated_price_list_counts(db, [int(pl.id) for pl, _pf in rows])
    return [_generated_price_list_summary(db, pl, pf, counts=counts) for pl, pf in rows]


@app.get("/api/generated-price-lists/{price_list_id}")
def get_generated_price_list_card(
    price_list_id: str,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf = _price_list_by_identifier(db, price_list_id)
    _ensure_price_format_access(pf, current_user)
    analytics = build_workflow_analytics(db=db, price_list_id=pl.id)
    payload = _generated_price_list_summary(db, pl, pf)
    payload["analytics"] = analytics
    payload["snapshot"] = analytics.get("snapshot") or {}
    payload["runSources"] = analytics.get("runSources") or {}
    payload["runRule"] = analytics.get("runRule") or {}
    payload["runLists"] = analytics.get("runLists") or []
    payload["runReferenceVersions"] = analytics.get("runReferenceVersions") or {}
    payload["runPercentileConfig"] = analytics.get("runPercentileConfig") or {}
    return payload


def _source_label(source_name: str) -> str:
    if not source_name:
        return ""
    if source_name.startswith("percentile:"):
        return source_name.replace("percentile:", "Персентиль: ")
    if ":" in source_name:
        source, key = source_name.split(":", 1)
        return f"{source} {key}"
    return source_name


def _zone_reference_for_saved_row(
    db: Session | None,
    cp: CalculatedPrice,
    price_format_id: int | None = None,
    product_id: int | None = None,
) -> object:
    stored = cp.lowest_competitor_price if cp.lowest_competitor_price is not None else cp.competitor_price
    if stored is not None or db is None or price_format_id is None:
        return stored
    return lowest_available_competitor_price(db, int(price_format_id), int(product_id or cp.product_id))


def _calculated_zone(
    cp: CalculatedPrice,
    db: Session | None = None,
    price_format_id: int | None = None,
    product_id: int | None = None,
) -> str | None:
    zone, _reference, _deviation = calculate_price_zone(
        cp.final_price,
        chosen_competitor_price=cp.chosen_competitor_price,
        lowest_competitor_price=_zone_reference_for_saved_row(db, cp, price_format_id, product_id),
    )
    return zone or "no-data"


def _calculated_zone_reference_and_deviation(
    cp: CalculatedPrice,
    db: Session | None = None,
    price_format_id: int | None = None,
    product_id: int | None = None,
) -> tuple[float | None, float | None]:
    _zone, reference, deviation = calculate_price_zone(
        cp.final_price,
        chosen_competitor_price=cp.chosen_competitor_price,
        lowest_competitor_price=_zone_reference_for_saved_row(db, cp, price_format_id, product_id),
    )
    return (
        float(reference) if reference is not None else None,
        float(deviation * 100) if deviation is not None else None,
    )


def _applied_list_summary(db: Session, cp: CalculatedPrice) -> dict | None:
    list_id = getattr(cp, "applied_list_id", None)
    if list_id is None:
        return None
    row = db.get(UniversalList, int(list_id))
    return {
        "applied_rule_type": cp.applied_rule_type or "",
        "applied_rule_value": float(cp.applied_rule_value) if cp.applied_rule_value is not None else None,
        "list_id": int(list_id),
        "list_name": row.name if row else str(list_id),
        "list_code": row.code if row else "",
        "ambiguous": (cp.applied_rule_type or "") in AMBIGUOUS_LIST_TYPES,
    }


def _list_override_log(
    applied: dict | None,
    *,
    global_margin_percent: float | None = None,
    pricing_margin_percent: float | None = None,
    final_price: float | None = None,
) -> dict | None:
    if not applied:
        return None
    list_type = str(applied.get("applied_rule_type") or "")
    value = applied.get("applied_rule_value")
    display_value = f"{value:g}%" if value is not None and list_type in {"fixed_markup", "critical_markup"} else f"{value:g}" if value is not None else "—"
    actions = {
        "fixed_markup": "МДЦ рассчитана по марже из списка и применена как финальная цена; конкуренты и прогиб не применялись.",
        "critical_markup": "Маржа для расчёта заменена значением списка.",
        "fixed_price": "Применена фиксированная цена из списка.",
        "min_price": "Применено ограничение минимальной цены.",
        "max_price": "Применено ограничение максимальной цены.",
        "no_bend": "Прогиб отключён значением списка.",
        "exclude_from_pricing": "Позиция исключена из расчёта значением списка.",
    }
    affected_fields = {
        "fixed_markup": "Маржа для расчёта МДЦ",
        "critical_markup": "Маржа для расчёта МДЦ",
        "fixed_price": "Финальная цена",
        "min_price": "Минимальная финальная цена",
        "max_price": "Максимальная финальная цена",
        "no_bend": "Прогиб",
        "exclude_from_pricing": "Участие в расчёте и экспорте",
    }
    action = actions.get(list_type, "Применено значение активного списка.")
    if list_type == "fixed_markup" and pricing_margin_percent is not None:
        action = f"МДЦ рассчитана по марже из списка {pricing_margin_percent:g}% и применена как финальная цена; конкуренты и прогиб не применялись."
    elif list_type == "critical_markup" and pricing_margin_percent is not None:
        if global_margin_percent is not None:
            action = (
                f"Маржа для расчёта переопределена с {global_margin_percent:g}% "
                f"на {pricing_margin_percent:g}%."
            )
        else:
            action = f"Маржа для расчёта установлена в {pricing_margin_percent:g}%."
    list_changed_final_price = None
    list_effect_message = action
    if list_type == "min_price" and value is not None and final_price is not None:
        list_changed_final_price = final_price <= float(value)
        if final_price > float(value):
            list_effect_message = "Список проверен, но не изменил цену, потому что рассчитанная цена уже выше минимальной цены."
            action = list_effect_message
    elif list_type == "max_price" and value is not None and final_price is not None:
        list_changed_final_price = final_price >= float(value)
        if final_price < float(value):
            list_effect_message = "Список проверен, но не изменил цену, потому что рассчитанная цена уже ниже максимальной цены."
            action = list_effect_message
    elif list_type == "fixed_price":
        list_changed_final_price = True
    return {
        "listName": applied.get("list_name") or "",
        "listCode": applied.get("list_code") or "",
        "listType": list_type,
        "value": value,
        "displayValue": display_value,
        "affectedField": affected_fields.get(list_type, "Параметр расчёта"),
        "action": action,
        "ambiguous": bool(applied.get("ambiguous")),
        "listMatched": True,
        "listApplied": True,
        "listChangedFinalPrice": list_changed_final_price,
        "listEffectMessage": list_effect_message,
    }


def _list_override_log_text(log: dict | None) -> str:
    if not log:
        return ""
    lines = [
        "Применен список:",
        f"Название: {log.get('listName') or ''}",
        f"Код: {log.get('listCode') or ''}",
        f"Тип: {log.get('listType') or ''}",
        f"Значение: {log.get('displayValue') or ''}",
    ]
    message = str(log.get("listEffectMessage") or log.get("action") or "").strip()
    if message:
        lines.extend(["", message])
    return "\n".join(lines)


def _combined_export_log(db: Session, cp: CalculatedPrice, pf: PriceFormat) -> str:
    pricing_log = str(cp.applied_reason or "")
    applied_list = _applied_list_summary(db, cp)
    global_margin_percent = None
    try:
        global_margin_percent = float(get_markup_percent_by_range(db, pf.id, Decimal(str(float(cp.cost or 0)))) * Decimal("100"))
    except ValueError:
        pass
    list_log = _list_override_log(
        applied_list,
        global_margin_percent=global_margin_percent,
        pricing_margin_percent=float(cp.mdc_markup_percent)
        if getattr(cp, "mdc_markup_percent", None) is not None
        else float(cp.markup_percent_used)
        if cp.markup_percent_used is not None
        else None,
        final_price=float(cp.final_price) if cp.final_price is not None else None,
    )
    list_text = _list_override_log_text(list_log)
    return "\n\n".join(part for part in [pricing_log, list_text] if part)


def _pricing_log(db: Session, cp: CalculatedPrice, product: Product, source: CompetitorPrice | None) -> list[dict]:
    cost = float(cp.cost or 0)
    final = float(cp.final_price or 0)
    margin = margin_percent_from_price(cost, final)
    pricing_margin = (
        float(cp.mdc_markup_percent)
        if getattr(cp, "mdc_markup_percent", None) is not None
        else float(cp.markup_percent_used)
        if cp.markup_percent_used is not None
        else (float(cp.base_price or 0) - cost) / cost * 100
        if cost
        else None
    )
    log = [
        {"label": "Себестоимость", "value": round(cost, 4), "description": "Загруженная себестоимость товара на момент расчёта."},
        {"label": "Маржа (наценка)", "value": f"{pricing_margin:.2f}%" if pricing_margin is not None else "нет данных", "description": "Эффективная маржа, использованная pricing engine для расчёта МДЦ."},
        {"label": "Фактическая маржа", "value": f"{margin:.2f}%" if margin is not None else "нет данных", "description": "Маржа по финальной цене и себестоимости."},
        {"label": "МДЦ", "value": float(cp.base_price or 0), "description": "Минимально допустимая цена, сохранённая в результате расчёта."},
        {
            "label": "Конкуренты",
            "value": float(cp.competitor_price) if cp.competitor_price is not None else "нет цены конкурента",
            "description": f"Источник: {_source_label(source.source_name) if source else 'не определён'}",
        },
        {"label": "Прогиб", "value": float(cp.price_from_competitor) if cp.price_from_competitor is not None else "не применён", "description": "Цена после применения прогиба к конкурентной цене, если она была рассчитана."},
        {"label": "Выбор конкурента", "value": _source_label(source.source_name) if source else "не применялся", "description": "Для отображения выбран ближайший сохранённый конкурентный источник по товару."},
        {"label": "Отклонения", "value": _calculated_zone(cp), "description": "Зона показывает положение финальной цены относительно конкурента."},
        {"label": "Percentile", "value": "сработал" if source and str(source.source_name or "").startswith("percentile:") else "не сработал", "description": _source_label(source.source_name) if source else ""},
        {"label": "Финальная причина", "value": cp.applied_reason or "", "description": "Человекочитаемый лог, сохранённый pricing engine."},
    ]
    memorandum = _memorandum_summary(cp)
    if memorandum["memorandumMaxPrice"] is not None:
        log.insert(
            -1,
            {
                "label": "Меморандум",
                "value": memorandum["memorandumMaxPrice"],
                "description": memorandum["memorandumReason"] or "Позиция покрыта меморандумом.",
            },
        )
    return log


def _generated_item_dict(
    db: Session,
    cp: CalculatedPrice,
    product: Product,
    pf: PriceFormat,
    extra: ProductExtra | None,
    ratings: dict[str, int | None] | None = None,
    branch_stock: Decimal | None | object = Ellipsis,
) -> dict:
    cost = float(cp.cost or 0)
    final = float(cp.final_price or 0)
    actual_margin = margin_percent_from_price(cost, final)
    actual_margin_percent = round(float(actual_margin), 2) if actual_margin is not None else None
    source_label = _source_label(cp.applied_source_name or "")
    applied_list = _applied_list_summary(db, cp)
    global_margin_percent = None
    try:
        global_margin_percent = float(get_markup_percent_by_range(db, pf.id, Decimal(str(cost))) * Decimal("100"))
    except ValueError:
        pass
    list_override_log = _list_override_log(
        applied_list,
        global_margin_percent=global_margin_percent,
        pricing_margin_percent=float(cp.mdc_markup_percent)
        if getattr(cp, "mdc_markup_percent", None) is not None
        else float(cp.markup_percent_used)
        if cp.markup_percent_used is not None
        else None,
        final_price=final,
    )
    memorandum = _memorandum_summary(cp)
    ratings = ratings if ratings is not None else _product_ratings_by_id(db, [int(product.id)], reference_branch_id_for_price_format(pf)).get(int(product.id), {})
    global_rating = ratings.get("global")
    local_rating = ratings.get("local")
    zone_reference = _zone_reference_for_saved_row(db, cp, pf.id, product.id)
    return {
        "sku": product.code,
        "name": product.name,
        "topRank": int(product.top_rank) if product.top_rank is not None else None,
        "isTop": product.top_rank is not None,
        "is_top": int(product.top_rank) if product.top_rank is not None else 0,
        "globalRating": global_rating,
        "localRating": local_rating,
        "global_rating": global_rating,
        "local_rating": local_rating,
        "manufacturer": extra.manufacturer if extra else "",
        "stock": (
            float(branch_stock) if branch_stock is not Ellipsis and branch_stock is not None
            else None if branch_stock is not Ellipsis
            else float(extra.stock) if extra and extra.stock is not None
            else None
        ),
        "cost": cost,
        "basePrice": float(cp.base_price or 0),
        "mdc": float(cp.base_price or 0),
        "bestCompetitorPrice": float(cp.competitor_price) if cp.competitor_price is not None else None,
        "lowestCompetitorPrice": float(zone_reference) if zone_reference is not None else None,
        "chosenCompetitorPrice": float(cp.chosen_competitor_price) if cp.chosen_competitor_price is not None else None,
        "selectedCompetitorPrice": float(cp.chosen_competitor_price) if cp.chosen_competitor_price is not None else None,
        "priceAfterBend": float(cp.price_from_competitor) if cp.price_from_competitor is not None else None,
        "bendPercentUsed": float(cp.bend_percent_used) if cp.bend_percent_used is not None else None,
        "effectiveMarkupPercent": float(cp.markup_percent_used) if cp.markup_percent_used is not None else None,
        "markupPercentUsed": float(cp.markup_percent_used) if cp.markup_percent_used is not None else None,
        "mdcMarkupPercent": float(cp.mdc_markup_percent) if getattr(cp, "mdc_markup_percent", None) is not None else None,
        "mdcPrice": float(cp.mdc_price) if getattr(cp, "mdc_price", None) is not None else None,
        "competitorCandidatePrice": float(cp.competitor_candidate_price) if getattr(cp, "competitor_candidate_price", None) is not None else None,
        "finalPrice": final,
        "memorandumMaxPrice": memorandum["memorandumMaxPrice"],
        "priceBeforeMemorandum": memorandum["priceBeforeMemorandum"],
        "priceAfterMemorandum": memorandum["priceAfterMemorandum"],
        "memorandumApplied": memorandum["memorandumApplied"],
        "memorandumBelowMdc": memorandum["memorandumBelowMdc"],
        "memorandumListId": memorandum["memorandumListId"],
        "memorandumListName": memorandum["memorandumListName"],
        "memorandumDiagnosticCode": memorandum["memorandumDiagnosticCode"],
        "memorandumReason": memorandum["memorandumReason"],
        "memorandum": memorandum,
        "markupPercent": float(cp.markup_percent_used) if cp.markup_percent_used is not None else actual_margin_percent,
        "actualMarginPercent": actual_margin_percent,
        "zone": _calculated_zone(cp, db, pf.id, product.id),
        "priceSource": source_label,
        "appliedSourceName": cp.applied_source_name or "",
        "appliedSourceType": cp.applied_source_type or "",
        "percentileSource": source_label if cp.used_percentile else "",
        "usedPercentile": bool(cp.used_percentile),
        "usedSubstitute": bool(cp.used_substitute),
        "appliedListIds": cp.applied_list_ids or "[]",
        "appliedRuleType": cp.applied_rule_type or "",
        "appliedRuleValue": float(cp.applied_rule_value) if cp.applied_rule_value is not None else None,
        "appliedListId": int(cp.applied_list_id) if cp.applied_list_id is not None else None,
        "appliedListName": applied_list["list_name"] if applied_list else "",
        "appliedRuleAmbiguous": bool(applied_list and applied_list["ambiguous"]),
        "appliedRule": applied_list,
        "pricingCalculationLog": cp.applied_reason or "",
        "listOverrideLog": list_override_log,
        "ratingGlobal": global_rating,
        "ratingLocal": local_rating,
        "pricingReason": cp.applied_reason or "",
        "pricingRule": cp.applied_rule_name or resolve_price_format_pricing_rule(db=db, pf=pf)["pricingRuleName"],
        "pricingRuleVersion": cp.applied_rule_version or "",
        "log": _pricing_log(db, cp, product, None),
    }


def _product_ratings_by_id(db: Session, product_ids: list[int], branch_id: str) -> dict[int, dict[str, int | None]]:
    """Return the newest global and branch-local ProductRating values per product."""
    if not product_ids:
        return {}
    rows = (
        db.execute(
            select(ProductRating)
            .where(ProductRating.product_id.in_(product_ids))
            .where(
                (ProductRating.rating_type == "global")
                | ((ProductRating.rating_type == "local") & (ProductRating.branch_id == branch_id))
            )
            .order_by(ProductRating.updated_at.desc(), ProductRating.id.desc())
        )
        .scalars()
        .all()
    )
    result: dict[int, dict[str, int | None]] = {}
    for row in rows:
        ratings = result.setdefault(int(row.product_id), {})
        if row.rating_type not in ratings:
            ratings[row.rating_type] = int(row.rating) if row.rating is not None else None
    return result


def _competitor_column_key(source_type: object, source_key: object) -> str:
    return f"{str(source_type or '').strip()}:{str(source_key or '').strip()}"


def _competitor_column_title(value: object, fallback: object = "") -> str:
    """Remove only adjacent duplicate labels from a rendered competitor title."""
    raw = str(value or fallback or "").strip()
    parts = [part.strip() for part in raw.split("—") if part.strip()]
    unique_parts: list[str] = []
    for part in parts:
        if unique_parts and unique_parts[-1].casefold() == part.casefold():
            continue
        unique_parts.append(part)
    return " — ".join(unique_parts) if unique_parts else raw


def _competitor_columns_for_price_list(db: Session, pl: PriceList, pf: PriceFormat) -> list[dict]:
    run_sources = loads_snapshot(pl.run_sources_json, {})
    selected = (run_sources.get("selectedCompetitorSources") or []) if isinstance(run_sources, dict) else []
    selected_percentiles = (run_sources.get("selectedPercentileSources") or []) if isinstance(run_sources, dict) else []
    if isinstance(run_sources, dict) and not selected_percentiles:
        requested_percentiles = run_sources.get("requestedPercentileSources") or []
        selected_percentiles = [
            item
            for item in requested_percentiles
            if isinstance(item, dict) and item.get("enabled") is not False and str(item.get("id") or item.get("sourceId") or "").strip()
        ]
    columns: list[dict] = []
    if isinstance(selected, list) and selected:
        for index, source in enumerate(selected):
            if not isinstance(source, dict):
                continue
            key = _competitor_column_key(source.get("sourceType"), source.get("sourceKey"))
            if key == ":":
                continue
            title = _competitor_column_title(
                source.get("displayName") or source.get("competitorName") or source.get("supplier"),
                key,
            )
            columns.append(
                {
                    "id": source.get("id") or index + 1,
                    "key": key,
                    "title": title,
                    "sourceType": source.get("sourceType") or "",
                    "priceListId": source.get("id"),
                    "competitorName": source.get("competitorName") or source.get("supplier") or title,
                    "sourceKey": source.get("sourceKey") or "",
                    "coefficient": float(source.get("coefficient") or 1),
                    "priceDate": source.get("priceDate") or "",
                }
            )
    if isinstance(selected_percentiles, list) and selected_percentiles:
        offset = len(columns)
        for index, source in enumerate(selected_percentiles):
            if not isinstance(source, dict):
                continue
            source_id = str(source.get("sourceKey") or source.get("id") or source.get("sourceId") or "").strip()
            if not source_id:
                continue
            key = f"percentile:{source_id}"
            title = _competitor_column_title(
                source.get("displayName") or source.get("name") or source.get("sourceName") or source.get("supplier"),
                key,
            )
            columns.append(
                {
                    "id": source.get("id") or source_id or offset + index + 1,
                    "key": key,
                    "title": title,
                    "sourceType": "percentile",
                    "priceListId": source.get("priceListId"),
                    "competitorName": source.get("competitorName") or source.get("competitor") or title,
                    "sourceKey": source_id,
                    "coefficient": float(source.get("priceCoefficient") or source.get("coefficient") or 1),
                    "priceCoefficient": float(source.get("priceCoefficient") or source.get("coefficient") or 1),
                    "priceDate": source.get("priceDate") or "",
                }
            )
    if columns:
        seen: set[str] = set()
        out: list[dict] = []
        for column in columns:
            if column["key"] in seen:
                continue
            seen.add(column["key"])
            out.append(column)
        return out

    fallback_columns = [
        {
            "id": item.price_list.id,
            "key": _competitor_column_key(item.price_list.source_type, item.price_list.source_key),
            "title": _competitor_column_title(
                emit_display_name_from_source_key(
                    item.price_list.source_key,
                    item.price_list.display_name or item.price_list.competitor_name or item.price_list.supplier,
                )
                or item.price_list.display_name
                or item.price_list.competitor_name
                or item.price_list.supplier,
                item.price_list.source_key,
            ),
            "sourceType": item.price_list.source_type,
            "priceListId": item.price_list.id,
            "competitorName": emit_display_name_from_source_key(
                item.price_list.source_key,
                item.price_list.competitor_name or item.price_list.supplier or item.price_list.display_name,
            )
            or item.price_list.competitor_name
            or item.price_list.supplier
            or item.price_list.display_name,
            "sourceKey": item.price_list.source_key,
            "coefficient": effective_price_coefficient(item.price_list),
            "priceCoefficient": effective_price_coefficient(item.price_list),
            "priceDate": item.price_list.price_date.isoformat() if item.price_list.price_date else "",
        }
        for item in get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))
    ]
    percentile_cfgs = (
        db.execute(
            select(CompetitorPrice)
            .where(CompetitorPrice.price_format_id == pf.id)
            .where(CompetitorPrice.product_id.is_(None))
            .where(CompetitorPrice.source_name.like("percentile:%"))
        )
        .scalars()
        .all()
    )
    for cfg in percentile_cfgs:
        source_name = str(cfg.source_name or "").strip()
        if not source_name:
            continue
        source_id = source_name.removeprefix("percentile:")
        fallback_columns.append(
            {
                "id": source_id,
                "key": source_name,
                "title": _competitor_column_title(cfg.supplier or source_name, source_name),
                "sourceType": "percentile",
                "priceListId": None,
                "competitorName": cfg.supplier or source_name,
                "sourceKey": source_id,
                "coefficient": float(cfg.coefficient or 1),
                "priceCoefficient": float(cfg.coefficient or 1),
                "priceDate": cfg.price_date.isoformat() if cfg.price_date else "",
            }
        )
    return fallback_columns


def _competitor_prices_by_product(
    db: Session,
    *,
    pf: PriceFormat,
    product_ids: list[int],
    columns: list[dict],
) -> dict[int, dict[str, dict]]:
    if not product_ids or not columns:
        return {}
    source_names = [str(column.get("key") or "") for column in columns if column.get("key")]
    percentile_source_names = {source_name for source_name in source_names if source_name.startswith("percentile:")}
    physical_source_names = [source_name for source_name in source_names if not source_name.startswith("percentile:")]
    coefficient_by_source = {str(column.get("key") or ""): float(column.get("priceCoefficient") or column.get("coefficient") or 1) for column in columns}
    column_by_source = {str(column.get("key") or ""): column for column in columns if column.get("key")}
    rows = []
    if physical_source_names:
        rows = (
            db.execute(
                select(CompetitorPrice)
                .where(CompetitorPrice.price_format_id == pf.id)
                .where(CompetitorPrice.product_id.in_(product_ids))
                .where(CompetitorPrice.source_name.in_(physical_source_names))
                .where(CompetitorPrice.source_price.is_not(None))
                .order_by(CompetitorPrice.product_id.asc(), CompetitorPrice.source_name.asc(), CompetitorPrice.source_price.asc())
            )
            .scalars()
            .all()
        )
    percentile_prices = load_percentile_export_price_cells(
        db=db,
        price_format_id=int(pf.id),
        product_ids=product_ids,
        selected_source_names=percentile_source_names,
    )
    out: dict[int, dict[str, dict]] = {}
    for row in rows:
        product_id = int(row.product_id or 0)
        source_name = row.source_name or ""
        raw_price = float(row.source_price) if row.source_price is not None else None
        if not product_id or not source_name or raw_price is None:
            continue
        coefficient = coefficient_by_source.get(source_name, 1.0)
        price = raw_price * coefficient
        current = out.setdefault(product_id, {}).get(source_name)
        if current is not None and current.get("price") is not None and float(current["price"]) <= price:
            continue
        match_type = row.match_type or ""
        out[product_id][source_name] = {
            "price": price,
            "adjustedPrice": price,
            "sourcePrice": raw_price,
            "originalPrice": raw_price,
            "coefficient": coefficient,
            "priceCoefficient": coefficient,
            "sourceName": source_name,
            "matchedBy": match_type,
            "isManualMapping": match_type == "manual_code_mapping",
            "isSubstitute": match_type == "provisor_manual_substitute",
        }
    for product_id, values_by_source in percentile_prices.items():
        for source_name, cell in values_by_source.items():
            value = cell.get("value")
            if value is None:
                continue
            raw_price = float(value)
            coefficient = coefficient_by_source.get(source_name, 1.0)
            price = raw_price * coefficient
            column = column_by_source.get(source_name) or {}
            percentile_source_type = str(cell.get("percentileSourceType") or "")
            out.setdefault(product_id, {})[source_name] = {
                "price": price,
                "adjustedPrice": price,
                "sourcePrice": raw_price,
                "originalPrice": raw_price,
                "coefficient": coefficient,
                "priceCoefficient": coefficient,
                "sourceName": column.get("title") or source_name,
                "matchedBy": "regular_competitor_price_percentiles"
                if percentile_source_type == "regular_competitor"
                else "competitor_price_percentiles",
                "isManualMapping": False,
                "isSubstitute": False,
                "isPercentile": True,
                "sourceType": "percentile",
                "percentileSourceType": percentile_source_type or None,
                "canonicalIdentity": cell.get("canonicalIdentity"),
                "percentile": cell.get("percentile"),
                "sampleCount": cell.get("sampleCount"),
                "sourceCount": cell.get("sourceCount"),
                "priceCount": cell.get("priceCount"),
                "minPrice": float(cell["minPrice"]) if cell.get("minPrice") is not None else None,
                "maxPrice": float(cell["maxPrice"]) if cell.get("maxPrice") is not None else None,
            }
    return out


@app.get("/api/generated-price-lists/{price_list_id}/items")
def get_generated_price_list_items(
    price_list_id: str,
    q: str | None = Query(None),
    zone: str | None = Query(None),
    top_filter: str = Query("all"),
    sort: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=20, le=500),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf = _price_list_by_identifier(db, price_list_id)
    _ensure_price_format_access(pf, current_user)
    stmt = select(CalculatedPrice, Product).join(Product, Product.id == CalculatedPrice.product_id).where(CalculatedPrice.price_list_id == pl.id)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where((Product.code.ilike(like)) | (Product.name.ilike(like)))
    if sort == "final_desc":
        stmt = stmt.order_by(CalculatedPrice.final_price.desc())
    elif sort == "final_asc":
        stmt = stmt.order_by(CalculatedPrice.final_price.asc())
    elif sort == "markup_desc":
        stmt = stmt.order_by((CalculatedPrice.final_price - CalculatedPrice.cost).desc())
    else:
        stmt = stmt.order_by(Product.name.asc(), Product.code.asc())
    all_rows = db.execute(stmt).all()
    if zone and zone != "__all__":
        all_rows = [
            (cp, product)
            for cp, product in all_rows
            if _calculated_zone(cp, db, pf.id, product.id) == zone
        ]
    ratings_by_product = _product_ratings_by_id(
        db, [int(product.id) for _, product in all_rows], reference_branch_id_for_price_format(pf)
    )
    top_filter_normalized = (top_filter or "all").strip().lower()
    if top_filter_normalized in {"top", "top_only"}:
        all_rows = [(cp, product) for cp, product in all_rows if ratings_by_product.get(int(product.id), {}).get("global") is not None]
    elif top_filter_normalized in {"no_top", "non_top", "non_top_only"}:
        all_rows = [(cp, product) for cp, product in all_rows if ratings_by_product.get(int(product.id), {}).get("global") is None]
    total = len(all_rows)
    rows = all_rows[(page - 1) * page_size : page * page_size]
    product_ids = [int(product.id) for _, product in rows]
    extras = {
        row.product_id: row
        for row in db.execute(select(ProductExtra).where(ProductExtra.product_id.in_(product_ids))).scalars().all()
    } if rows else {}
    competitor_columns = _competitor_columns_for_price_list(db, pl, pf)
    competitor_prices = _competitor_prices_by_product(db, pf=pf, product_ids=product_ids, columns=competitor_columns)
    stock_by_product = _stock_quantities_for_price_list(db, pl=pl, pf=pf, product_ids=product_ids)
    items = []
    for cp, product in rows:
        item = _generated_item_dict(
            db, cp, product, pf, extras.get(product.id), ratings_by_product.get(int(product.id), {}),
            stock_by_product.get(int(product.id)),
        )
        item["competitorPrices"] = competitor_prices.get(int(product.id), {})
        items.append(item)
    return {
        "competitorColumns": competitor_columns,
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


@app.get("/api/generated-price-lists/{price_list_id}/analytics")
def get_generated_price_list_analytics(
    price_list_id: str,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf = _price_list_by_identifier(db, price_list_id)
    _ensure_price_format_access(pf, current_user)
    return build_workflow_analytics(db=db, price_list_id=pl.id)


GENERATED_PRICE_EXPORT_HEADER_HEIGHT = 73.5
GENERATED_PRICE_EXPORT_BODY_ROW_HEIGHT = 13.5
GENERATED_PRICE_EXPORT_DEFAULT_WIDTH = 13.0
GENERATED_PRICE_EXPORT_SKU_WIDTH = 13.14
GENERATED_PRICE_EXPORT_COMPACT_WIDTH = 11.43
GENERATED_PRICE_EXPORT_COMPACT_COLUMNS = {2, 7, 23}
GENERATED_PRICE_EXPORT_MONEY_FORMAT = '#,##0.00'
GENERATED_PRICE_EXPORT_MONEY_KEYS = {
    "cost",
    "basePrice",
    "mdc",
    "bestCompetitorPrice",
    "lowestCompetitorPrice",
    "chosenCompetitorPrice",
    "priceAfterBend",
    "finalPrice",
    "memorandumMaxPrice",
    "priceBeforeMemorandum",
}


def _apply_generated_price_export_xlsx_formatting(ws, headers: list[tuple[str, str]]) -> None:
    if ws.max_row < 1 or ws.max_column < 1:
        return

    ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
    ws.row_dimensions[1].height = GENERATED_PRICE_EXPORT_HEADER_HEIGHT
    for row_index in range(2, ws.max_row + 1):
        ws.row_dimensions[row_index].height = GENERATED_PRICE_EXPORT_BODY_ROW_HEIGHT

    for column_index in range(1, ws.max_column + 1):
        column_letter = get_column_letter(column_index)
        if column_index == 1:
            width = GENERATED_PRICE_EXPORT_SKU_WIDTH
        elif column_index in GENERATED_PRICE_EXPORT_COMPACT_COLUMNS:
            width = GENERATED_PRICE_EXPORT_COMPACT_WIDTH
        else:
            width = GENERATED_PRICE_EXPORT_DEFAULT_WIDTH
        ws.column_dimensions[column_letter].width = width
        ws.cell(row=1, column=column_index).alignment = Alignment(wrap_text=True, vertical="top")

    for column_index, (key, _label) in enumerate(headers, start=1):
        if key in GENERATED_PRICE_EXPORT_MONEY_KEYS or key.startswith("competitor:"):
            for row_index in range(2, ws.max_row + 1):
                cell = ws.cell(row=row_index, column=column_index)
                if isinstance(cell.value, (int, float, Decimal)):
                    cell.number_format = GENERATED_PRICE_EXPORT_MONEY_FORMAT


@app.get("/api/generated-price-lists/{price_list_id}/export.{fmt}")
def export_generated_price_list(
    price_list_id: str,
    fmt: str,
    top_filter: str = Query("all"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    if fmt not in {"csv", "xlsx"}:
        raise HTTPException(status_code=400, detail="fmt must be csv or xlsx")
    pl, pf = _price_list_by_identifier(db, price_list_id)
    _ensure_price_format_access(pf, current_user)
    items_payload = get_generated_price_list_items(
        price_list_id=price_list_id,
        q=None,
        zone=None,
        top_filter=top_filter,
        sort=None,
        page=1,
        page_size=100000,
        db=db,
        current_user=current_user,
    )
    rows_payload = items_payload["items"]
    competitor_columns = items_payload.get("competitorColumns") or []
    headers = [
        ("sku", "SKU"),
        ("name", "Наименование"),
        ("globalRating", "Рейтинг глобальный"),
        ("localRating", "Рейтинг локальный"),
        ("manufacturer", "Производитель"),
        ("stock", "Остаток"),
        ("cost", "Себестоимость"),
        ("basePrice", "Базовая цена"),
        ("mdc", "МДЦ"),
        ("bestCompetitorPrice", "Лучшая цена конкурента"),
        ("lowestCompetitorPrice", "Мин. цена конкурента"),
        ("chosenCompetitorPrice", "Выбранная цена конкурента"),
        ("priceAfterBend", "Цена после прогиба"),
        ("bendPercentUsed", "Прогиб %"),
        ("markupPercentUsed", "Наценка правила %"),
        ("finalPrice", "Финальная цена"),
        ("memorandumMaxPrice", "Максимальная цена по меморандуму"),
        ("priceBeforeMemorandum", "Цена до меморандума"),
        ("memorandumApplied", "Меморандум применён"),
        ("memorandumBelowMdc", "Меморандум ниже МДЦ"),
        ("memorandumListName", "Список меморандума"),
        ("memorandumReason", "Причина ограничения"),
        ("markupPercent", "Наценка %"),
        ("actualMarginPercent", "Фактическая маржа %"),
        ("zone", "Зона"),
        ("priceSource", "Источник цены"),
        ("percentileSource", "Источник персентиля"),
        ("pricingReason", "Причина применения цены"),
        ("pricingCalculationLog", "Лог расчета цены"),
        ("listOverrideLogText", "Лог применения списка"),
        ("listOverrideType", "Тип списка"),
        ("listOverrideName", "Название списка"),
        ("listOverrideCode", "Код списка"),
        ("listOverrideValue", "Значение списка"),
        ("listOverrideAction", "Диагностика списка"),
        ("listOverrideChangedFinalPrice", "Список изменил финальную цену"),
        ("pricingRule", "Правило ЦО"),
    ]
    dynamic_headers = [(f"competitor:{column.get('key')}", column.get("title") or column.get("key")) for column in competitor_columns]
    headers = headers[:10] + dynamic_headers + headers[10:]

    def _export_cell(row: dict, key: str) -> object:
        if key.startswith("competitor:"):
            column_key = key.replace("competitor:", "", 1)
            cell = (row.get("competitorPrices") or {}).get(column_key) or {}
            price = cell.get("price")
            return "" if _is_missing_price_value(price) else price
        if key.startswith("listOverride"):
            log = row.get("listOverrideLog") if isinstance(row.get("listOverrideLog"), dict) else {}
            if key == "listOverrideLogText":
                return _list_override_log_text(log)
            if key == "listOverrideType":
                return log.get("listType") or ""
            if key == "listOverrideName":
                return log.get("listName") or ""
            if key == "listOverrideCode":
                return log.get("listCode") or ""
            if key == "listOverrideValue":
                return log.get("displayValue") or log.get("value") or ""
            if key == "listOverrideAction":
                return log.get("listEffectMessage") or log.get("action") or ""
            if key == "listOverrideChangedFinalPrice":
                changed = log.get("listChangedFinalPrice")
                if changed is True:
                    return "да"
                if changed is False:
                    return "нет"
                return ""
        if key in {"memorandumApplied", "memorandumBelowMdc"}:
            value = row.get(key)
            if value is True:
                return "да"
            if value is False:
                return "нет"
            return ""
        value = row.get(key, "")
        mojibake_dash_values = {"\u0432\u0402\u201d", "\u0420\u0406\u0420\u201a\u0432\u0402\u045c"}
        competitor_price_keys = {"bestCompetitorPrice", "lowestCompetitorPrice", "chosenCompetitorPrice"}
        if (
            value in (None, "")
            or (isinstance(value, str) and value in mojibake_dash_values)
            or (key in competitor_price_keys and _is_missing_price_value(value))
        ):
            return ""
        return value

    filename = f"{pl.number}.{fmt}"
    if fmt == "csv":
        s = io.StringIO()
        writer = csv.writer(s, lineterminator="\n")
        writer.writerow([label for _, label in headers])
        for row in rows_payload:
            writer.writerow([_export_cell(row, key) for key, _ in headers])
        return StreamingResponse(
            iter([s.getvalue().encode("utf-8-sig")]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        )
    wb = Workbook()
    ws = wb.active
    ws.title = "Прайс"
    ws.append([label for _, label in headers])
    for row in rows_payload:
        ws.append([_export_cell(row, key) for key, _ in headers])
    _apply_generated_price_export_xlsx_formatting(ws, headers)
    bio = io.BytesIO()
    wb.save(bio)
    return StreamingResponse(
        iter([bio.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


def _parse_sap_price_format_ids(value: str) -> list[int]:
    ids: list[int] = []
    for part in str(value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError:
            raise HTTPException(status_code=400, detail="price_format_ids must be comma-separated integers")
    return ids


@app.get("/api/sap-export/versions")
def get_sap_export_versions(
    branch_id: str = Query(...),
    activation_date: str = Query(...),
    price_format_ids: str = Query(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        return list_sap_versions(
            db,
            branch_id=branch_id,
            activation_date=activation_date,
            price_format_ids=_parse_sap_price_format_ids(price_format_ids),
            user=current_user,
        )
    except SapExportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@app.post("/api/sap-export")
def post_sap_export(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        content, resolved, row_count = build_sap_export(
            db,
            branch_id=str(payload.get("branch_id") or payload.get("branchId") or ""),
            activation_date=str(payload.get("activation_date") or payload.get("activationDate") or ""),
            mode=str(payload.get("mode") or "auto"),
            price_format_ids=payload.get("price_format_ids") or payload.get("priceFormatIds") or [],
            items=payload.get("items") if isinstance(payload.get("items"), list) else None,
            user=current_user,
        )
    except SapExportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    timestamp = now_kz_naive().strftime("%H%M%S")
    safe_branch = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_-]+", "_", str(payload.get("branch_id") or payload.get("branchId") or "branch")).strip("_")
    safe_date = str(payload.get("activation_date") or payload.get("activationDate") or date.today().isoformat())
    filename = f"SAP_{safe_branch}_{safe_date}_{timestamp}.xlsx"
    response = StreamingResponse(
        io.BytesIO(content),
        media_type=SAP_MEDIA_TYPE,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "X-SAP-Export-Rows": str(row_count),
            "X-SAP-Export-Price-Lists": ",".join(str(item.price_list.id) for item in resolved),
        },
    )
    return response


@app.get("/api/generated-price-lists/{price_list_id}/compare/{other_id}")
def compare_generated_price_lists(
    price_list_id: str,
    other_id: str,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf = _price_list_by_identifier(db, price_list_id)
    other, other_pf = _price_list_by_identifier(db, other_id)
    _ensure_price_format_access(pf, current_user)
    _ensure_price_format_access(other_pf, current_user)
    current = {
        cp.product_id: cp
        for cp in db.execute(select(CalculatedPrice).where(CalculatedPrice.price_list_id == pl.id)).scalars().all()
    }
    previous = {
        cp.product_id: cp
        for cp in db.execute(select(CalculatedPrice).where(CalculatedPrice.price_list_id == other.id)).scalars().all()
    }
    product_ids = list(current.keys() & previous.keys())[:500]
    products = {row.id: row for row in db.execute(select(Product).where(Product.id.in_(product_ids))).scalars().all()} if product_ids else {}
    rows = []
    for product_id in product_ids:
        cur = current[product_id]
        old = previous[product_id]
        old_price = float(old.final_price or 0)
        new_price = float(cur.final_price or 0)
        rows.append(
            {
                "sku": products.get(product_id).code if product_id in products else "",
                "name": products.get(product_id).name if product_id in products else "",
                "oldPrice": old_price,
                "newPrice": new_price,
                "changePercent": round((new_price - old_price) / old_price * 100, 2) if old_price else None,
                "oldZone": _calculated_zone(old),
                "newZone": _calculated_zone(cur),
            }
        )
    return {"base": pl.number, "other": other.number, "items": rows}


LIST_TYPE_LABELS = {
    "fixed_price": "Фиксированная цена",
    "min_price": "Минимальная цена",
    "max_price": "Максимальная цена",
    "min_markup": "Минимальная наценка",
    "critical_markup": "Критическая наценка",
    "max_markup": "Максимальная наценка",
    "no_bend": "Без прогиба",
    "percentile_override": "Percentile override",
    "exclude_from_pricing": "Исключить из переоценки",
}

LIST_TYPE_LABELS.setdefault("fixed_markup", "Фиксированная наценка")
LIST_TYPE_LABELS.setdefault("memorandum", "Меморандум")
LIST_TYPE_CODES = {v: k for k, v in LIST_TYPE_LABELS.items()}
PERCENT_LIST_TYPES = {"fixed_markup", "critical_markup", "min_markup", "max_markup", "percentile_override", "markup"}
PRICE_LIST_TYPES = {"fixed_price", "min_price", "max_price", "memorandum"}
BOOLEAN_LIST_TYPES = {"exclude_from_pricing", "no_bend", "exclusion"}


def _list_type_code(value: str | None) -> str:
    text = (value or "").strip()
    return normalize_list_type(LIST_TYPE_CODES.get(text, text or "fixed_price")) or "fixed_price"


def _list_type_label(value: str | None) -> str:
    code = _list_type_code(value)
    return LIST_TYPE_LABELS.get(code, value or "")


def _format_list_item_value(list_type: str | None, value: object, special_value: str = "") -> str:
    if _list_type_code(list_type) == "critical_markup" and special_value == "-":
        return "-"
    if value is None:
        return ""
    try:
        numeric = float(value)
    except Exception:
        return ""
    text = f"{numeric:g}"
    type_code = _list_type_code(list_type)
    if type_code in PERCENT_LIST_TYPES:
        return f"{text}%"
    if type_code in PRICE_LIST_TYPES:
        return text
    if type_code in BOOLEAN_LIST_TYPES:
        return "Да" if numeric != 0 else "Нет"
    return text


def _parse_list_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD or DD.MM.YYYY")


def _list_status_label(value: str | None) -> str:
    text = (value or "").strip().lower()
    if text in {"active", "активен", "активный"} or text.startswith("актив"):
        return "Активный"
    if text in {"archived", "архив", "архивный"} or text.startswith("архив"):
        return "Архивный"
    return "Неактивный"


def _effective_list_status(ul: UniversalList, *, today: date | None = None) -> dict:
    today = today or date.today()
    raw_label = _list_status_label(ul.status)
    if raw_label != "Активный":
        return {
            "code": "inactive",
            "label": "Неактивный",
            "active": False,
            "reason": "Список отключён вручную.",
        }
    if ul.start_date is not None and ul.start_date > today:
        return {
            "code": "not_started",
            "label": "Не начался",
            "active": False,
            "reason": f"Список начнёт применяться {ul.start_date.isoformat()}.",
        }
    if ul.end_date is not None and ul.end_date < today:
        return {
            "code": "expired",
            "label": "Истёк",
            "active": False,
            "reason": f"Срок действия списка закончился {ul.end_date.isoformat()}.",
        }
    return {
        "code": "active",
        "label": "Активный",
        "active": True,
        "reason": "Список сейчас применим по статусу и периоду действия.",
    }


def _list_bindings(db: Session, list_ids: list[int]) -> dict[int, list[PriceFormat]]:
    if not list_ids:
        return {}
    rows = db.execute(
        select(UniversalListPriceFormat.universal_list_id, PriceFormat)
        .join(PriceFormat, PriceFormat.id == UniversalListPriceFormat.price_format_id)
        .where(UniversalListPriceFormat.universal_list_id.in_(list_ids))
        .order_by(PriceFormat.code.asc())
    ).all()
    out: dict[int, list[PriceFormat]] = {}
    for list_id, pf in rows:
        out.setdefault(int(list_id), []).append(pf)
    return out


def _price_format_scope_payload(pf: PriceFormat) -> dict:
    return {
        "id": int(pf.id),
        "code": pf.code,
        "name": pf.name,
        "branch": pf.branch,
        "priceListType": pf.price_list_type,
    }


def _resolve_price_format_scope(db: Session, payload: dict) -> tuple[list[PriceFormat] | None, bool]:
    has_ids = "priceFormatIds" in payload or "price_format_ids" in payload
    has_codes = "formatCodes" in payload or "priceFormatCodes" in payload or "price_format_codes" in payload
    if not has_ids and not has_codes:
        return None, False

    raw_ids = payload.get("priceFormatIds", payload.get("price_format_ids", [])) if has_ids else []
    raw_codes = payload.get("formatCodes", payload.get("priceFormatCodes", payload.get("price_format_codes", []))) if has_codes else []

    ids: list[int] = []
    for raw_id in raw_ids or []:
        try:
            parsed_id = int(raw_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="priceFormatIds must contain valid PriceFormat ids")
        if parsed_id not in ids:
            ids.append(parsed_id)

    codes: list[str] = []
    for raw_code in raw_codes or []:
        code = str(raw_code or "").strip()
        if code and code not in codes:
            codes.append(code)

    if not ids and not codes:
        return [], True

    clauses = []
    if ids:
        clauses.append(PriceFormat.id.in_(ids))
    if codes:
        clauses.append(PriceFormat.code.in_(codes))
    rows = db.execute(select(PriceFormat).where(or_(*clauses)).order_by(PriceFormat.code.asc())).scalars().all()

    found_ids = {int(row.id) for row in rows}
    found_codes = {str(row.code) for row in rows}
    missing_ids = [item for item in ids if item not in found_ids]
    missing_codes = [item for item in codes if item not in found_codes]
    if missing_ids or missing_codes:
        missing = [f"id={item}" for item in missing_ids] + [f"code={item}" for item in missing_codes]
        raise HTTPException(status_code=400, detail="unknown PriceFormat scope: " + ", ".join(missing))
    return rows, True


def _sync_universal_list_bindings(db: Session, ul: UniversalList, payload: dict | None) -> None:
    if payload is None:
        return
    formats, provided = _resolve_price_format_scope(db, payload)
    if not provided or formats is None:
        return
    db.execute(delete(UniversalListPriceFormat).where(UniversalListPriceFormat.universal_list_id == ul.id))
    ul.price_format_id = None
    if not formats:
        return
    for pf in formats:
        db.add(UniversalListPriceFormat(universal_list_id=ul.id, price_format_id=pf.id))
    if len(formats) == 1:
        ul.price_format_id = formats[0].id


def _universal_list_row(db: Session, ul: UniversalList, item_count: int, bindings: list[PriceFormat] | None) -> dict:
    bindings = bindings or []
    if ul.price_format_id is not None and all(int(pf.id) != int(ul.price_format_id) for pf in bindings):
        direct_pf = db.get(PriceFormat, int(ul.price_format_id))
        if direct_pf is not None:
            bindings = [*bindings, direct_pf]
    is_global = ul.price_format_id is None and not bindings
    raw_status = _list_status_label(ul.status)
    today = date.today()
    effective_status = _effective_list_status(ul, today=today)
    return {
        "id": ul.id,
        "name": ul.name,
        "code": ul.code or f"UL_{ul.id:06d}",
        "type": _list_type_code(ul.type),
        "typeLabel": _list_type_label(ul.type),
        "active": bool(effective_status["active"]),
        "status": effective_status["label"],
        "rawStatus": raw_status,
        "effectiveStatus": effective_status["code"],
        "effectiveStatusLabel": effective_status["label"],
        "effectiveStatusReason": effective_status["reason"],
        "dateValidity": {
            "today": today.isoformat(),
            "startsInFuture": bool(ul.start_date is not None and ul.start_date > today),
            "expired": bool(ul.end_date is not None and ul.end_date < today),
        },
        "itemsCount": int(item_count or 0),
        "priceFormatIds": [int(pf.id) for pf in bindings],
        "priceFormats": [_price_format_scope_payload(pf) for pf in bindings],
        "scope": "global" if is_global else "formats",
        "startDate": _fmt_d(ul.start_date),
        "endDate": _fmt_d(ul.end_date),
        "updatedAt": _fmt_dt(ul.created_at),
        "comment": "",
    }


async def _read_upload_limited(file: UploadFile, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise ValueError(f"file exceeds LIST_IMPORT_MAX_UPLOAD_SIZE_MB={limit_mb}")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/lists/import")
async def import_business_list(
    list_type: str = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    try:
        content = await _read_upload_limited(file, max_bytes=max_upload_size_bytes())
        return import_business_list_excel(
            db=db,
            content=content,
            filename=file.filename or "upload.xlsx",
            list_type=list_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="database error during list import") from exc


@app.get("/lists")
def get_business_lists(
    list_type: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(BusinessList).order_by(BusinessList.created_at.desc(), BusinessList.id.desc())
    if list_type:
        stmt = stmt.where(BusinessList.list_type == list_type.strip().casefold())
    rows = db.execute(stmt.offset(offset).limit(limit)).scalars().all()
    return [business_list_to_dict(row) for row in rows]


@app.get("/lists/{list_id}")
def get_business_list(list_id: int, limit: int = Query(100, ge=1, le=500), db: Session = Depends(get_db)):
    row = db.execute(select(BusinessList).where(BusinessList.id == list_id)).scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="list not found")
    items = db.execute(
        select(BusinessListItem)
        .where(BusinessListItem.business_list_id == row.id)
        .order_by(BusinessListItem.source_row.asc(), BusinessListItem.id.asc())
        .limit(limit)
    ).scalars().all()
    return business_list_to_dict(
        row,
        include_errors=True,
        item_preview=[business_list_item_to_dict(item) for item in items],
    )


@app.delete("/lists/{list_id}")
def delete_business_list(list_id: int, db: Session = Depends(get_db)):
    row = db.execute(select(BusinessList).where(BusinessList.id == list_id)).scalars().first()
    if not row:
        raise HTTPException(status_code=404, detail="list not found")
    db.delete(row)
    db.commit()
    return {"status": "deleted", "id": list_id}


@app.get("/api/lists-management")
def get_lists_management(
    search: str | None = Query(None),
    type: str | None = Query(None),
    status: str | None = Query(None),
    db: Session = Depends(get_db),
):
    stmt = select(UniversalList).order_by(UniversalList.created_at.desc(), UniversalList.id.desc())
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where((UniversalList.name.ilike(like)) | (UniversalList.code.ilike(like)))
    if type and type != "__all__":
        type_label = LIST_TYPE_LABELS.get(type, type)
        stmt = stmt.where((UniversalList.type == type) | (UniversalList.type == type_label))
    rows = db.execute(stmt.limit(300)).scalars().all()
    if status and status != "__all__":
        needle = str(status).strip().lower()
        filtered = []
        for row in rows:
            effective_status = _effective_list_status(row)
            if effective_status["code"].lower().startswith(needle) or effective_status["label"].lower().startswith(needle):
                filtered.append(row)
        rows = filtered
    counts = dict(
        db.execute(
            select(ListItem.universal_list_id, func.count(ListItem.id))
            .where(ListItem.universal_list_id.in_([row.id for row in rows]) if rows else False)
            .group_by(ListItem.universal_list_id)
        ).all()
    ) if rows else {}
    bindings = _list_bindings(db, [row.id for row in rows])
    return [_universal_list_row(db, row, counts.get(row.id, 0), bindings.get(row.id)) for row in rows]


@app.get("/api/lists-management/{list_id}")
def get_lists_management_card(list_id: int, db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")
    bindings = _list_bindings(db, [ul.id]).get(ul.id, [])
    items = db.execute(
        select(ListItem, Product, ProductExtra)
        .join(Product, Product.id == ListItem.product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .where(ListItem.universal_list_id == ul.id)
        .order_by(Product.name.asc(), Product.code.asc())
    ).all()
    payload = _universal_list_row(db, ul, len(items), bindings)
    payload["items"] = [
        {
            "sku": p.code,
            "name": p.name,
            "manufacturer": extra.manufacturer if extra else "",
            "value": "-" if item.special_value == "-" else (float(item.value) if item.value is not None else None),
            "valueDisplay": _format_list_item_value(ul.type, item.value, item.special_value),
            "comment": "",
        }
        for item, p, extra in items
    ]
    return payload


@app.post("/api/lists-management")
def create_lists_management(payload: dict = Body(...), db: Session = Depends(get_db)):
    ul = UniversalList(
        code=(payload.get("code") or "").strip() or None,
        name=(payload.get("name") or "Новый список").strip(),
        type=LIST_TYPE_LABELS.get(payload.get("type"), payload.get("type") or "Фиксированная цена"),
        status="Активный" if payload.get("active", True) else "Неактивный",
        start_date=_parse_list_date(payload.get("startDate")),
        end_date=_parse_list_date(payload.get("endDate")),
    )
    ul.type = _list_type_code(ul.type)
    db.add(ul)
    db.flush()
    if not ul.code:
        ul.code = f"UL_{ul.id:06d}"
    _sync_universal_list_bindings(db, ul, payload)
    db.commit()
    return {"id": ul.id}


@app.patch("/api/lists-management/{list_id}")
def update_lists_management(list_id: int, payload: dict = Body(...), db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")
    if "name" in payload:
        ul.name = str(payload.get("name") or ul.name).strip()
    if "code" in payload:
        ul.code = str(payload.get("code") or ul.code or "").strip() or None
    if "type" in payload:
        ul.type = LIST_TYPE_LABELS.get(payload.get("type"), payload.get("type") or ul.type)
        ul.type = _list_type_code(ul.type)
    if "active" in payload:
        ul.status = "Активный" if payload.get("active") else "Неактивный"
    if "status" in payload:
        ul.status = str(payload.get("status") or ul.status)
    if "startDate" in payload:
        ul.start_date = _parse_list_date(payload.get("startDate"))
    if "endDate" in payload:
        ul.end_date = _parse_list_date(payload.get("endDate"))
    _sync_universal_list_bindings(db, ul, payload)
    db.commit()
    return {"status": "ok"}


@app.post("/api/lists-management/{list_id}/copy")
def copy_lists_management(list_id: int, db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")
    copied = UniversalList(
        code=None,
        name=f"{ul.name} — копия",
        type=ul.type,
        status="Неактивный",
        start_date=ul.start_date,
        end_date=ul.end_date,
        price_format_id=ul.price_format_id,
    )
    db.add(copied)
    db.flush()
    copied.code = f"UL_{copied.id:06d}"
    for link in db.execute(select(UniversalListPriceFormat).where(UniversalListPriceFormat.universal_list_id == ul.id)).scalars().all():
        db.add(UniversalListPriceFormat(universal_list_id=copied.id, price_format_id=link.price_format_id))
    for item in db.execute(select(ListItem).where(ListItem.universal_list_id == ul.id)).scalars().all():
        db.add(
            ListItem(
                universal_list_id=copied.id,
                product_id=item.product_id,
                value=item.value,
                special_value=item.special_value,
            )
        )
    db.commit()
    return {"id": copied.id}


@app.post("/api/lists-management/{list_id}/items")
def upsert_lists_management_item(list_id: int, payload: dict = Body(...), db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")
    sku = str(payload.get("sku") or "").strip()
    product = find_product_by_identifier(db, sku)
    if not product:
        raise HTTPException(status_code=404, detail="product not found")
    raw_value = payload.get("value")
    if _list_type_code(ul.type) == "critical_markup" and str(raw_value or "").strip() == "-":
        value, special_value, value_error = Decimal("0"), "-", None
    elif is_exclude_from_pricing_type(str(ul.type or "")):
        value, value_error = normalize_universal_list_value(str(ul.type or ""), raw_value)
        special_value = ""
    else:
        value, special_value, value_error = parse_list_decimal(raw_value), "", None
    if value is None:
        raise HTTPException(status_code=400, detail=value_error or "invalid numeric value")
    if _list_type_code(ul.type) == "memorandum" and value <= 0:
        raise HTTPException(status_code=400, detail="Максимальная цена по меморандуму должна быть больше нуля")
    price_value_error = validate_universal_list_price_value(str(ul.type or ""), value, sku=sku)
    if price_value_error:
        raise HTTPException(status_code=400, detail=price_value_error)
    item = db.execute(
        select(ListItem).where(ListItem.universal_list_id == ul.id).where(ListItem.product_id == product.id)
    ).scalars().first()
    if item:
        item.value = value
        item.special_value = special_value
    else:
        db.add(
            ListItem(
                universal_list_id=ul.id,
                product_id=product.id,
                value=value,
                special_value=special_value,
            )
        )
    db.commit()
    return {"status": "ok"}


@app.post("/api/lists-management/{list_id}/import")
async def import_lists_management_items(list_id: int, file: UploadFile = File(...), db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")
    try:
        content = await _read_upload_limited(file, max_bytes=max_upload_size_bytes())
        payload = import_universal_list_excel(
            db=db,
            universal_list=ul,
            content=content,
            filename=file.filename or "upload.xlsx",
        )
        return {"status": "ok", "imported": payload["importedRows"], **payload}
    except (ImportHeaderError, ImportRowLimitError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="database error during list import") from exc


@app.post("/api/lists-management/{list_id}/import-excel")
async def import_lists_management_excel(list_id: int, file: UploadFile = File(...), db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")
    try:
        content = await _read_upload_limited(file, max_bytes=max_upload_size_bytes())
        return import_universal_list_excel(
            db=db,
            universal_list=ul,
            content=content,
            filename=file.filename or "upload.xlsx",
        )
    except (ImportHeaderError, ImportRowLimitError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="database error during list import") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Unexpected list Excel import failure: list_id=%s filename=%s", list_id, file.filename)
        raise HTTPException(
            status_code=400,
            detail={
                "success": False,
                "errors": [
                    {
                        "row": None,
                        "column": "",
                        "message": "Не удалось обработать файл импорта. Проверьте формат и заголовки.",
                    }
                ],
            },
        ) from exc


@app.get("/api/lists-management/{list_id}/export.{fmt}")
def export_lists_management(list_id: int, fmt: str, db: Session = Depends(get_db)):
    if fmt not in {"csv", "xlsx"}:
        raise HTTPException(status_code=400, detail="fmt must be csv or xlsx")
    payload = get_lists_management_card(list_id=list_id, db=db)
    headers = ["SKU", "Наименование", "Производитель", "Значение правила", "Комментарий"]
    filename = f"{payload['code']}.{fmt}"
    if fmt == "csv":
        s = io.StringIO()
        writer = csv.writer(s, lineterminator="\n")
        writer.writerow(headers)
        for row in payload["items"]:
            writer.writerow([row["sku"], row["name"], row["manufacturer"], row["value"], row["comment"]])
        return StreamingResponse(iter([s.getvalue().encode("utf-8-sig")]), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})
    wb = Workbook()
    ws = wb.active
    ws.title = "list"
    ws.append(headers)
    for row in payload["items"]:
        ws.append([row["sku"], row["name"], row["manufacturer"], row["value"], row["comment"]])
    bio = io.BytesIO()
    wb.save(bio)
    return StreamingResponse(iter([bio.getvalue()]), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


def _contractor_row(db: Session, link: CounterpartyPriceFormat, holding: Holding | None, cp: Counterparty | None, point: DeliveryPoint | None, pf: PriceFormat) -> dict:
    selected_sources = len(get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id)))
    latest_pl = db.execute(select(PriceList).where(PriceList.price_format_id == pf.id).order_by(PriceList.created_at.desc()).limit(1)).scalars().first()
    ref_rows = db.execute(select(ReferenceUpdateStatus).where(ReferenceUpdateStatus.branch_name == pf.branch).limit(20)).scalars().all()
    return {
        "id": link.id,
        "holding": holding.name if holding else "",
        "counterparty": cp.name if cp else "",
        "pharmacy": point.name if point else "",
        "region": pf.branch,
        "branch": pf.branch,
        "formatCode": pf.code,
        "formatName": pf.name,
        "status": link.status or "active",
        "updatedAt": _fmt_dt(link.updated_at),
        "selectedSources": selected_sources,
        "latestPriceList": latest_pl.number if latest_pl else "",
        "latestPriceListDate": _fmt_dt(latest_pl.created_at) if latest_pl else "",
        "references": [{"type": row.data_type, "status": row.status, "lastUpdatedAt": _fmt_dt(row.last_updated_at), "rows": row.rows_count} for row in ref_rows],
    }


@app.get("/api/contractors")
def get_contractors(
    search: str | None = Query(None),
    branch: str | None = Query(None),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    stmt = (
        select(CounterpartyPriceFormat, Holding, Counterparty, DeliveryPoint, PriceFormat)
        .join(PriceFormat, PriceFormat.id == CounterpartyPriceFormat.price_format_id)
        .outerjoin(Holding, Holding.id == CounterpartyPriceFormat.holding_id)
        .outerjoin(Counterparty, Counterparty.id == CounterpartyPriceFormat.counterparty_id)
        .outerjoin(DeliveryPoint, DeliveryPoint.id == CounterpartyPriceFormat.delivery_point_id)
        .order_by(PriceFormat.branch.asc(), Counterparty.name.asc(), DeliveryPoint.name.asc())
    )
    if branch and branch != "__all__":
        stmt = stmt.where(PriceFormat.branch == branch)
    if format_code and format_code != "__all__":
        stmt = stmt.where(PriceFormat.code == format_code)
    rows = db.execute(stmt.limit(300)).all()
    payload = [_contractor_row(db, link, holding, cp, point, pf) for link, holding, cp, point, pf in rows]
    if not payload:
        formats = db.execute(select(PriceFormat).order_by(PriceFormat.branch.asc(), PriceFormat.code.asc()).limit(100)).scalars().all()
        payload = [
            {
                "id": pf.id,
                "holding": "Без холдинга",
                "counterparty": "Не назначен",
                "pharmacy": "",
                "region": pf.branch,
                "branch": pf.branch,
                "formatCode": pf.code,
                "formatName": pf.name,
                "status": "draft",
                "updatedAt": "",
                "selectedSources": 0,
                "latestPriceList": "",
                "latestPriceListDate": "",
                "references": [],
            }
            for pf in formats
        ]
    if search:
        needle = search.strip().lower()
        payload = [row for row in payload if any(needle in str(value).lower() for value in row.values() if not isinstance(value, list))]
    return payload


@app.get("/api/contractors/{row_id}")
def get_contractor_card(row_id: int, db: Session = Depends(get_db)):
    link = db.execute(select(CounterpartyPriceFormat).where(CounterpartyPriceFormat.id == row_id)).scalars().first()
    if not link:
        pf = db.execute(select(PriceFormat).where(PriceFormat.id == row_id)).scalars().first()
        if not pf:
            raise HTTPException(status_code=404, detail="contractor row not found")
        return {
            "id": row_id,
            "holding": "Без холдинга",
            "counterparty": "Не назначен",
            "pharmacy": "",
            "branch": pf.branch,
            "formatCode": pf.code,
            "formatName": pf.name,
            "status": "draft",
            "priceFormats": [{"code": pf.code, "name": pf.name, "branch": pf.branch}],
            "assignments": [],
            "recentPriceLists": get_generated_price_lists(branch=pf.branch, format_code=pf.code, date_from=None, date_to=None, search=None, db=db)[:5],
            "references": [],
        }
    holding = db.get(Holding, link.holding_id) if link.holding_id else None
    cp = db.get(Counterparty, link.counterparty_id) if link.counterparty_id else None
    point = db.get(DeliveryPoint, link.delivery_point_id) if link.delivery_point_id else None
    pf = db.get(PriceFormat, link.price_format_id)
    if not pf:
        raise HTTPException(status_code=404, detail="price format not found")
    base = _contractor_row(db, link, holding, cp, point, pf)
    base["priceFormats"] = [{"code": pf.code, "name": pf.name, "branch": pf.branch}]
    base["assignments"] = [
        {
            "source": item.price_list.display_name or item.price_list.source_key,
            "competitor": item.price_list.competitor_name or item.price_list.supplier,
            "region": item.price_list.region or item.price_list.branch_name,
            "login": item.price_list.account_login,
            "coefficient": effective_price_coefficient(item.price_list),
            "priceCoefficient": effective_price_coefficient(item.price_list),
            "active": bool(item.assignment.is_active),
        }
        for item in get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id), active_only=False)
    ]
    base["recentPriceLists"] = get_generated_price_lists(branch=pf.branch, format_code=pf.code, date_from=None, date_to=None, search=None, db=db)[:5]
    return base


@app.post("/api/contractors/import")
async def import_contractors(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    wb = load_workbook(io.BytesIO(content), data_only=True)
    ws = wb.active
    headers = [str(cell.value or "").strip().lower() for cell in next(ws.iter_rows(min_row=1, max_row=1))]
    def idx(name: str, fallback: int) -> int:
        return headers.index(name) if name in headers else fallback
    holding_i, cp_i, pharmacy_i, branch_i, format_i = idx("holding", 0), idx("counterparty", 1), idx("pharmacy", 2), idx("branch", 3), idx("format_code", 4)
    imported = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        format_code = str(row[format_i] or "").strip()
        if not format_code:
            continue
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
        if not pf:
            pf = PriceFormat(code=format_code, name=format_code, branch=str(row[branch_i] or "").strip())
            db.add(pf)
            db.flush()
        holding_name = str(row[holding_i] or "").strip() or "Без холдинга"
        cp_name = str(row[cp_i] or "").strip() or "Не указан"
        point_name = str(row[pharmacy_i] or "").strip()
        holding = db.execute(select(Holding).where(Holding.name == holding_name)).scalars().first()
        if not holding:
            holding = Holding(name=holding_name, branch_id=pf.branch)
            db.add(holding)
            db.flush()
        cp = db.execute(select(Counterparty).where(Counterparty.name == cp_name).where(Counterparty.branch_id == pf.branch)).scalars().first()
        if not cp:
            cp = Counterparty(name=cp_name, holding_id=str(holding.id), branch_id=pf.branch)
            db.add(cp)
            db.flush()
        point = None
        if point_name:
            point = db.execute(select(DeliveryPoint).where(DeliveryPoint.name == point_name).where(DeliveryPoint.counterparty_id == str(cp.id))).scalars().first()
            if not point:
                point = DeliveryPoint(name=point_name, counterparty_id=str(cp.id), branch_id=pf.branch)
                db.add(point)
                db.flush()
        link = db.execute(
            select(CounterpartyPriceFormat)
            .where(CounterpartyPriceFormat.counterparty_id == cp.id)
            .where(CounterpartyPriceFormat.delivery_point_id == (point.id if point else None))
            .where(CounterpartyPriceFormat.price_format_id == pf.id)
        ).scalars().first()
        if not link:
            db.add(CounterpartyPriceFormat(holding_id=holding.id, counterparty_id=cp.id, delivery_point_id=point.id if point else None, price_format_id=pf.id))
        imported += 1
    db.commit()
    return {"status": "ok", "imported": imported}


def _latest_analytics_price_list(db: Session, branch: str | None, format_code: str | None) -> tuple[PriceList, PriceFormat]:
    stmt = select(PriceList, PriceFormat).join(PriceFormat, PriceFormat.id == PriceList.price_format_id).order_by(PriceList.created_at.desc())
    if branch and branch != "__all__":
        stmt = stmt.where(PriceFormat.branch == branch)
    if format_code and format_code != "__all__":
        stmt = stmt.where(PriceFormat.code == format_code)
    row = db.execute(stmt.limit(1)).first()
    if not row:
        raise HTTPException(status_code=404, detail="price list not found")
    return row[0], row[1]


@app.get("/api/price-list-analytics")
def get_price_list_analytics_dashboard(
    price_list_id: str | None = Query(None),
    branch: str | None = Query(None),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pl, pf = _price_list_by_identifier(db, price_list_id) if price_list_id else _latest_analytics_price_list(db, branch, format_code)
    _ensure_price_format_access(pf, current_user)
    analytics = build_workflow_analytics(db=db, price_list_id=pl.id)
    summary = analytics.get("summary", {})
    rows = db.execute(select(CalculatedPrice, Product).join(Product, Product.id == CalculatedPrice.product_id).where(CalculatedPrice.price_list_id == pl.id)).all()
    total = max(1, len(rows))
    zones = [
        {"code": "left", "label": "ЛП", "count": int(summary.get("leftZone") or 0), "percent": round((int(summary.get("leftZone") or 0) / total) * 100, 2), "change": 0},
        {"code": "optimal", "label": "Зона логичности", "count": int(summary.get("optimalZone") or 0), "percent": round((int(summary.get("optimalZone") or 0) / total) * 100, 2), "change": 0},
        {"code": "right", "label": "ПП", "count": int(summary.get("rightZone") or 0), "percent": round((int(summary.get("rightZone") or 0) / total) * 100, 2), "change": 0},
        {"code": "no-data", "label": "Зона без цен", "count": int(summary.get("withoutCompetitors") or 0), "percent": round((int(summary.get("withoutCompetitors") or 0) / total) * 100, 2), "change": 0},
    ]
    markups: list[float] = []
    bends: list[float] = []
    changed: list[dict] = []
    increased_count = 0
    decreased_count = 0
    unchanged_count = 0
    universal_list_count = 0
    for cp, product in rows:
        cost = float(cp.cost or 0)
        final = float(cp.final_price or 0)
        base = float(cp.base_price or 0)
        margin = margin_percent_from_price(cost, final)
        if margin is not None:
            markups.append(round(float(margin), 2))
        if cp.bend_percent_used is not None and cp.price_from_competitor is not None:
            bends.append(round(float(cp.bend_percent_used), 2))
        elif cp.price_from_competitor is not None and cp.chosen_competitor_price:
            bends.append(round((float(cp.chosen_competitor_price) - float(cp.price_from_competitor)) / float(cp.chosen_competitor_price) * 100, 2))
        if base:
            change_percent = round((final - base) / base * 100, 2)
            changed.append({"sku": product.code, "name": product.name, "oldPrice": base, "newPrice": final, "changePercent": change_percent, "zone": _calculated_zone(cp)})
            if change_percent > 0.01:
                increased_count += 1
            elif change_percent < -0.01:
                decreased_count += 1
            else:
                unchanged_count += 1
        raw_list_ids = str(cp.applied_list_ids or "").strip()
        if raw_list_ids and raw_list_ids not in {"[]", "null", "None"}:
            universal_list_count += 1
    buckets = [
        {"label": "<0", "count": len([x for x in markups if x < 0])},
        {"label": "0-5", "count": len([x for x in markups if 0 <= x < 5])},
        {"label": "5-10", "count": len([x for x in markups if 5 <= x < 10])},
        {"label": "10-20", "count": len([x for x in markups if 10 <= x < 20])},
        {"label": "20+", "count": len([x for x in markups if x >= 20])},
    ]
    percentile_count = int(summary.get("percentileUsage") or 0)
    changed_sorted = sorted(changed, key=lambda row: abs(row["changePercent"] or 0), reverse=True)[:25]
    repricing = {
        "changedCount": int(summary.get("changedPriceCount") or len([row for row in changed if abs(row["changePercent"] or 0) > 0.01])),
        "increasedCount": increased_count,
        "decreasedCount": decreased_count,
        "unchangedCount": unchanged_count,
        "averageChangePercent": round(sum([row["changePercent"] for row in changed]) / len(changed), 2) if changed else 0,
        "averageBendPercent": round(sum(bends) / len(bends), 2) if bends else 0,
        "maxIncrease": max([row["changePercent"] for row in changed], default=0),
        "maxDecrease": min([row["changePercent"] for row in changed], default=0),
        "withoutCompetitors": int(summary.get("withoutCompetitors") or 0),
        "noCompetitorRuleApplied": int(summary.get("noCompetitorRuleApplied") or 0),
        "withSubstitute": int(analytics.get("productsWithSubstituteMatches") or 0),
        "withPercentile": percentile_count,
        "withUniversalLists": universal_list_count,
        "belowMdcPrevented": len([cp for cp, _ in rows if float(cp.final_price or 0) <= float(cp.base_price or 0)]),
    }
    return {
        "priceList": _generated_price_list_summary(db, pl, pf),
        "summary": summary,
        "rightZoneReasons": analytics.get("rightZoneReasons") or {},
        "snapshot": analytics.get("snapshot") or {},
        "runSources": analytics.get("runSources") or {},
        "runRule": analytics.get("runRule") or {},
        "runLists": analytics.get("runLists") or [],
        "runReferenceVersions": analytics.get("runReferenceVersions") or {},
        "runPercentileConfig": analytics.get("runPercentileConfig") or {},
        "zones": zones,
        "charts": {
            "zoneDistribution": zones,
            "markupHistogram": buckets,
            "competitorUsage": [
                {"source": item.get("label") or _source_label(item.get("source") or ""), "count": int(item.get("skuCount") or 0)}
                for item in (analytics.get("competitorUsage") or [])
            ],
            "percentileUsage": [
                {"label": item.get("label") or _source_label(item.get("source") or ""), "count": int(item.get("skuCount") or 0)}
                for item in (analytics.get("percentileUsage") or [])
            ] or [{"label": "percentile", "count": percentile_count}, {"label": "regular", "count": max(0, len(rows) - percentile_count)}],
            "noCompetitors": [{"label": "Без конкурентной цены", "count": int(summary.get("withoutCompetitors") or 0)}, {"label": "С конкурентной ценой", "count": int(summary.get("withCompetitors") or 0)}],
            "topChangedProducts": analytics.get("topChangedProducts") or changed_sorted,
        },
        "repricing": repricing,
    }


@app.get("/api/price-list-analytics/export.{fmt}")
def export_price_list_analytics(
    fmt: str,
    price_list_id: str | None = Query(None),
    branch: str | None = Query(None),
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    if fmt not in {"csv", "xlsx"}:
        raise HTTPException(status_code=400, detail="fmt must be csv or xlsx")
    payload = get_price_list_analytics_dashboard(
        price_list_id=price_list_id,
        branch=branch,
        format_code=format_code,
        db=db,
        current_user=current_user,
    )
    rows = [
        ["Прайс-лист", payload["priceList"]["number"]],
        ["Снимок расчета", "да" if payload.get("snapshot") else "устаревший формат / без снимка"],
        ["Версия схемы снимка", (payload.get("snapshot") or {}).get("schemaVersion", "")],
        ["Сформировал", payload["priceList"].get("generatedBy", "")],
        ["Всего SKU", payload["summary"].get("skuTotal", 0)],
        ["С конкурентной ценой", payload["summary"].get("withCompetitors", 0)],
        ["Без конкурентной цены", payload["summary"].get("withoutCompetitors", 0)],
        ["ЛП", payload["summary"].get("leftZone", 0)],
        ["Зона логичности", payload["summary"].get("optimalZone", 0)],
        ["ПП", payload["summary"].get("rightZone", 0)],
        ["Зона без цен", payload["summary"].get("withoutCompetitors", 0)],
        ["Применена логика без конкурентов", payload["summary"].get("noCompetitorRuleApplied", 0)],
        ["Средняя наценка", payload["summary"].get("averageMarkup", 0)],
        ["Средняя цена", payload["summary"].get("averageFinalPrice", 0)],
        ["Использовано персентилей", payload["summary"].get("percentileUsage", 0)],
        ["Использовано замен", payload["summary"].get("substituteUsage", 0)],
        ["Изменено цен", payload["summary"].get("changedPriceCount", 0)],
        ["Цены повышены", payload.get("repricing", {}).get("increasedCount", 0)],
        ["Цены снижены", payload.get("repricing", {}).get("decreasedCount", 0)],
        ["Без изменений", payload.get("repricing", {}).get("unchangedCount", 0)],
        ["Универсальные списки", payload.get("repricing", {}).get("withUniversalLists", 0)],
    ]
    filename = f"itogi_co_{payload['priceList']['number']}.{fmt}"
    if fmt == "csv":
        s = io.StringIO()
        writer = csv.writer(s, lineterminator="\n")
        writer.writerows(rows)
        return StreamingResponse(iter([s.getvalue().encode("utf-8-sig")]), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})
    wb = Workbook()
    ws = wb.active
    ws.title = "Итоги ЦО"
    for row in rows:
        ws.append(row)
    bio = io.BytesIO()
    wb.save(bio)
    return StreamingResponse(iter([bio.getvalue()]), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


@app.post("/api/pricing-workflow/generate")
def post_pricing_workflow_generate(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    http_preparation_started_at = time.perf_counter()
    try:
        payload = payload or {}
        pf = db.get(PriceFormat, int(payload.get("price_format_id") or payload.get("priceFormatId") or 0))
        if pf is not None:
            _ensure_price_format_access(pf, current_user)
        payload["user"] = current_user.username
        payload["_http_preparation_ms"] = (time.perf_counter() - http_preparation_started_at) * 1000
        run = create_workflow_run(db=db, payload=payload)
        status_code = 200 if run.status == "success" else 409 if run.status == "conflict" else 503 if run.status == "capacity" else 400
        result = run_to_dict(db=db, run=run, include_items=True)
        if status_code != 200:
            raise HTTPException(status_code=status_code, detail=result.get("error") or "workflow failed")
        return result
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.exception("pricing workflow generate failed")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/pricing-workflow/results/{run_id}")
def get_pricing_workflow_result(run_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user)):
    run = db.get(PricingWorkflowRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="workflow run not found")
    pf = db.get(PriceFormat, run.price_format_id)
    if pf is not None:
        _ensure_price_format_access(pf, current_user)
    return run_to_dict(db=db, run=run, include_items=True)


@app.get("/api/pricing-workflow/analytics/{run_id}")
def get_pricing_workflow_analytics(run_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user)):
    run = db.get(PricingWorkflowRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="workflow run not found")
    pf = db.get(PriceFormat, run.price_format_id)
    if pf is not None:
        _ensure_price_format_access(pf, current_user)
    return analytics_for_run(db=db, run=run)


@app.get("/api/pricing-workflow/export/{run_id}")
def get_pricing_workflow_export(
    run_id: int,
    format: str = Query("csv"),
    include: str = Query("price"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        run = db.get(PricingWorkflowRun, run_id)
        if run is not None:
            pf = db.get(PriceFormat, run.price_format_id)
            if pf is not None:
                _ensure_price_format_access(pf, current_user)
        filename, content, media_type = export_workflow_run(db=db, run_id=run_id, fmt=format, include=include)
    except ValueError as e:
        raise HTTPException(status_code=404 if "not found" in str(e) else 400, detail=str(e))
    safe_filename = quote(filename)
    return StreamingResponse(
        iter([content]),
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{safe_filename}"},
    )


@app.get("/api/price-lists")
def get_price_lists(
    format_code: str | None = None,
    status: str | None = None,
    branch: str | None = None,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    stmt = (
        select(PriceList, PriceFormat)
        .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
        .order_by(PriceList.created_at.desc())
    )

    if format_code:
        stmt = stmt.where(PriceFormat.code == format_code)
    if status and status != "Все":
        stmt = stmt.where(PriceList.status == status)
    if branch and branch != "Все":
        stmt = stmt.where(PriceFormat.branch == branch)

    rows = db.execute(stmt).all()
    rows = [(pl, pf) for pl, pf in rows if user_can_access_branch(current_user, _branch_id_for_name(pf.branch), pf.branch)]
    if not rows:
        return []

    return [
        {
            "date": _fmt_dt(pl.created_at),
            "number": pl.number,
            "format": pf.code,
            "activationDate": _fmt_d(pl.activation_date),
            "user": pl.user,
            "status": pl.status,
            "branch": pf.branch,
        }
        for (pl, pf) in rows
    ]


@app.get("/api/price-lists/latest")
def get_latest_price_list(format_code: str = Query(..., min_length=1), db: Session = Depends(get_db)):
    row = (
        db.execute(
            select(PriceList, PriceFormat)
            .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
            .where(PriceFormat.code == format_code)
            .order_by(PriceList.created_at.desc(), PriceList.id.desc())
            .limit(1)
        )
        .first()
    )
    if not row:
        return None
    pl, pf = row
    return {
        "date": _fmt_dt(pl.created_at),
        "number": pl.number,
        "format": pf.code,
        "activationDate": _fmt_d(pl.activation_date),
        "user": pl.user,
        "status": pl.status,
        "branch": pf.branch,
    }


@app.get("/api/price-lists/{price_list_id}/analysis")
def get_price_list_analysis(price_list_id: str, db: Session = Depends(get_db)):
    pl_pf = db.execute(
        select(PriceList, PriceFormat)
        .join(PriceFormat, PriceFormat.id == PriceList.price_format_id)
        .where(PriceList.number == price_list_id)
    ).first()

    if not pl_pf:
        raise HTTPException(status_code=404, detail="price list not found")

    pl, pf = pl_pf

    calc_rows = db.execute(
        select(CalculatedPrice, Product)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .where(CalculatedPrice.price_list_id == pl.id)
        .order_by(Product.name.asc())
    ).all()

    if not calc_rows:
        return {
            "id": price_list_id,
            "meta": {
                "date": _fmt_dt(pl.created_at),
                "number": pl.number,
                "format": pf.code,
                "activationDate": _fmt_d(pl.activation_date),
                "user": pl.user,
                "status": pl.status,
                "branch": pf.branch,
            },
            "distribution": [
                {"name": "ЛП", "value": 0, "fill": "#EF4444"},
                {"name": "Зона логичности", "value": 0, "fill": "#10B981"},
                {"name": "ПП", "value": 0, "fill": "#F59E0B"},
                {"name": "Зона без цен", "value": 0, "fill": "#64748B"},
            ],
            "products": [],
        }

    def _zone_name(z: str) -> str:
        if z == "left":
            return "ЛП"
        if z == "optimal":
            return "Зона логичности"
        if z == "right":
            return "ПП"
        if z == "no-data":
            return "Зона без цен"
        return "—"

    zone_counts = {"left": 0, "optimal": 0, "right": 0, "no-data": 0}
    products: list[dict] = []
    for cp, product in calc_rows:
        competitor_price = float(cp.competitor_price) if cp.competitor_price is not None else None
        resolved = type("AppliedSource", (), {"applied_source": cp.applied_source_name or ""})()
        reference_price, deviation = _calculated_zone_reference_and_deviation(cp)

        zone = _calculated_zone(cp)
        if zone in zone_counts:
            zone_counts[zone] += 1

        products.append(
            {
                "product": product.name,
                "price": float(cp.final_price),
                "cost": float(cp.cost),
                "competitorPrice": competitor_price,
                "zoneReferencePrice": reference_price,
                "deviation": deviation,
                "source": resolved.applied_source if competitor_price is not None else "Наценка по ЦФ",
                "zone": zone,
            }
        )

    distribution = [
        {"name": _zone_name("left"), "value": zone_counts["left"], "fill": "#EF4444"},
        {"name": _zone_name("optimal"), "value": zone_counts["optimal"], "fill": "#10B981"},
        {"name": _zone_name("right"), "value": zone_counts["right"], "fill": "#F59E0B"},
        {"name": _zone_name("no-data"), "value": zone_counts["no-data"], "fill": "#64748B"},
    ]

    return {
        "id": price_list_id,
        "meta": {
            "date": _fmt_dt(pl.created_at),
            "number": pl.number,
            "format": pf.code,
            "activationDate": _fmt_d(pl.activation_date),
            "user": pl.user,
            "status": pl.status,
            "branch": pf.branch,
        },
        "distribution": distribution,
        "products": products,
    }


@app.get("/api/competitors")
def get_competitors_available():
    return data.COMPETITORS_AVAILABLE


def _require_diagnostics_access(current_user: AppUser) -> None:
    """Keep diagnostics usable in development but admin-only in production."""
    if settings.environment.strip().lower() in {"prod", "production"} and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="admin required for production diagnostics")


def _acquire_price_format_config_locks_or_409(db: Session, price_format_ids) -> None:
    try:
        acquire_transaction_write_locks(db, price_format_ids=price_format_ids)
    except PricingWorkflowConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))


def _price_format_ids_for_rule(db: Session, rule_id: int) -> list[int]:
    return [
        int(item)
        for item in db.execute(
            select(PriceFormat.id).where(PriceFormat.pricing_rule_id == int(rule_id)).order_by(PriceFormat.id.asc())
        ).scalars()
    ]


def _price_format_ids_for_shared_config(db: Session, kind: str, config_id: int) -> list[int]:
    rule_column = {
        "markup": PricingRule.markup_template_id,
        "bend": PricingRule.bend_template_id,
        "no_competitor": PricingRule.no_competitor_template_id,
        "rounding": PricingRule.rounding_rule_id,
    }[kind]
    format_column = {
        "markup": PriceFormat.applied_markup_template_id,
        "bend": PriceFormat.applied_bend_template_id,
        "no_competitor": PriceFormat.applied_no_competitor_template_id,
        "rounding": PriceFormat.rounding_rule_id,
    }[kind]
    rule_ids = select(PricingRule.id).where(rule_column == int(config_id))
    rows = db.execute(
        select(PriceFormat.id)
        .where(or_(format_column == int(config_id), PriceFormat.pricing_rule_id.in_(rule_ids)))
        .order_by(PriceFormat.id.asc())
    ).scalars()
    return [int(item) for item in rows]


def _authoritative_price_list_item_counts(rows: list[CompetitorPriceList]) -> dict[int, int]:
    """Return importer-maintained counts without rereading the large item table."""
    return {int(row.id): int(row.items_count or 0) for row in rows}


@app.get("/api/debug/matching")
def debug_matching(
    format_code: str | None = Query(None),
    rebuild: bool = Query(False),
    row_limit: int = Query(50, ge=0, le=500),
    vidman_limit: int = Query(10, ge=0, le=50),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _require_diagnostics_access(current_user)
    started_at = time.perf_counter()
    pf = None
    if format_code:
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()

    rebuild_summary = None
    if rebuild and pf is not None:
        rebuild_summary = rebuild_competitor_prices_for_selected(db=db, price_format_id=pf.id)
        db.commit()
        enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="debug_matching_rebuild")

    list_stmt = select(CompetitorPriceList)
    lists = db.execute(list_stmt).scalars().all()
    assigned_items = get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id)) if pf is not None else []
    assigned_ids = {int(item.price_list.id) for item in assigned_items}
    list_ids = [x.id for x in lists]

    items_total = 0
    items_matched = 0
    items_unmatched = 0
    prices_total = 0
    by_source: list[dict] = []
    selected_diagnostics: list[dict] = []
    sample_provisor_match_keys: list[str] = []
    sample_product_skus: list[str] = []
    exact_intersection_count = 0
    provisor_matched_by_composite = 0
    provisor_matched_by_distributor_only = 0

    if list_ids:
        items_total = db.scalar(
            select(func.count(CompetitorPriceListItem.id)).where(CompetitorPriceListItem.price_list_id.in_(list_ids))
        ) or 0
        items_matched = db.scalar(
            select(func.count(CompetitorPriceListItem.id))
            .where(CompetitorPriceListItem.price_list_id.in_(list_ids))
            .where(CompetitorPriceListItem.matched_sku != "")
            .where(CompetitorPriceListItem.product_id.is_not(None))
        ) or 0
        items_unmatched = int(items_total) - int(items_matched)

        for row in lists:
            total = db.scalar(
                select(func.count(CompetitorPriceListItem.id)).where(CompetitorPriceListItem.price_list_id == row.id)
            ) or 0
            matched = db.scalar(
                select(func.count(CompetitorPriceListItem.id))
                .where(CompetitorPriceListItem.price_list_id == row.id)
                .where(CompetitorPriceListItem.matched_sku != "")
                .where(CompetitorPriceListItem.product_id.is_not(None))
            ) or 0
            by_source.append(
                {
                    "id": row.id,
                    "priceListId": row.external_price_list_id or row.source_key,
                    "selected": int(row.id) in assigned_ids,
                    "source": row.source_type,
                    "sourceKey": row.source_key,
                    "account": row.account_login or row.account_id,
                    "name": emit_display_name_from_source_key(row.source_key, row.display_name or row.supplier) or row.display_name or row.supplier,
                    "totalItems": int(total),
                    "matchedItems": int(matched),
                    "unmatchedItems": int(total) - int(matched),
                    "matchRate": round((int(matched) / int(total) * 100), 2) if int(total) else 0,
                }
            )

    if pf is not None:
        product_codes = [normalize_external_sku(x) for x in db.execute(select(Product.code).limit(50)).scalars().all()]
        sample_product_skus = [x for x in product_codes if x][:20]
        product_variant_set: set[str] = set()
        for code in db.execute(select(Product.code)).scalars().all():
            for variant in normalize_sku_variants(code):
                product_variant_set.add(variant)
        selected_provisor_ids = [int(item.price_list.id) for item in assigned_items if item.price_list.source_type == "provisor"]
        provisor_rows = (
            db.execute(
                select(CompetitorPriceListItem)
                .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
                .where(CompetitorPriceList.id.in_(selected_provisor_ids))
                .where(CompetitorPriceList.source_type == "provisor")
                .limit(5000)
            )
            .scalars()
            .all()
            if selected_provisor_ids
            else []
        )
        provisor_keys: list[str] = []
        for item in provisor_rows:
            try:
                raw = json.loads(item.raw_json or "{}")
                raw_inner = raw.get("raw") if isinstance(raw.get("raw"), dict) else raw
            except Exception:
                raw_inner = {}
            goods_id = item.provisor_goods_id or raw_inner.get("goodsId")
            expiry_date = item.expiry_date or raw_inner.get("shelfLife")
            distributor_goods_id = item.distributor_goods_id or raw_inner.get("distributorGoodsId")
            variants = provisor_item_variants(goods_id, distributor_goods_id, expiry_date)
            composite = next((value for kind, value in variants if kind == "composite"), "")
            if composite:
                provisor_keys.append(composite)
                if len(sample_provisor_match_keys) < 20:
                    sample_provisor_match_keys.append(composite)
            if composite and composite in product_variant_set:
                exact_intersection_count += 1
        provisor_matched_by_composite = db.scalar(
            select(func.count(CompetitorPriceListItem.id))
            .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
            .where(CompetitorPriceList.id.in_(selected_provisor_ids))
            .where(CompetitorPriceList.source_type == "provisor")
            .where(CompetitorPriceListItem.matched_sku != "")
            .where(CompetitorPriceListItem.match_key == CompetitorPriceListItem.matched_sku)
        ) if selected_provisor_ids else 0
        provisor_matched_by_distributor_only = db.scalar(
            select(func.count(CompetitorPriceListItem.id))
            .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
            .where(CompetitorPriceList.id.in_(selected_provisor_ids))
            .where(CompetitorPriceList.source_type == "provisor")
            .where(CompetitorPriceListItem.matched_sku != "")
            .where(CompetitorPriceListItem.match_key != CompetitorPriceListItem.matched_sku)
        ) if selected_provisor_ids else 0

    price_stmt = select(func.count(CompetitorPrice.id)).where(CompetitorPrice.product_id.is_not(None))
    if pf is not None:
        price_stmt = price_stmt.where(CompetitorPrice.price_format_id == pf.id)
    prices_total = db.scalar(price_stmt) or 0

    selected_lists = [x for x in lists if int(x.id) in assigned_ids]
    selected_sources = [f"{x.source_type}:{x.source_key}" for x in selected_lists]
    source_by_key = {f"{x.source_type}:{x.source_key}": x for x in selected_lists}

    selected_item_counts: dict[int, tuple[int, int]] = {}
    for row in selected_lists:
        total = db.scalar(
            select(func.count(CompetitorPriceListItem.id)).where(CompetitorPriceListItem.price_list_id == row.id)
        ) or 0
        matched = db.scalar(
            select(func.count(CompetitorPriceListItem.id))
            .where(CompetitorPriceListItem.price_list_id == row.id)
            .where(CompetitorPriceListItem.matched_sku != "")
            .where(CompetitorPriceListItem.product_id.is_not(None))
        ) or 0
        selected_item_counts[row.id] = (int(total), int(matched))
        extra: dict = {}
        if row.source_type == "provisor":
            with_distributor_sku = db.scalar(
                select(func.count(CompetitorPriceListItem.id))
                .where(CompetitorPriceListItem.price_list_id == row.id)
                .where(CompetitorPriceListItem.distributor_goods_id != "")
            ) or 0
            composite_matched = db.scalar(
                select(func.count(CompetitorPriceListItem.id))
                .where(CompetitorPriceListItem.price_list_id == row.id)
                .where(CompetitorPriceListItem.matched_sku != "")
                .where(CompetitorPriceListItem.match_key == CompetitorPriceListItem.matched_sku)
            ) or 0
            distributor_only_matched = db.scalar(
                select(func.count(CompetitorPriceListItem.id))
                .where(CompetitorPriceListItem.price_list_id == row.id)
                .where(CompetitorPriceListItem.matched_sku != "")
                .where(CompetitorPriceListItem.match_key != CompetitorPriceListItem.matched_sku)
            ) or 0
            extra = {
                "skuSource": "goodsId_distributorGoodsId_shelfLife",
                "goodsIdUsedAsSku": False,
                "goodsIdUsedInCompositeKey": True,
                "itemsWithDistributorGoodsId": int(with_distributor_sku),
                "itemsWithoutDistributorGoodsId": int(total) - int(with_distributor_sku),
                "matchedByCompositeKey": int(composite_matched),
                "matchedByDistributorGoodsIdOnly": int(distributor_only_matched),
            }
        selected_diagnostics.append(
            {
                "priceListId": row.external_price_list_id or row.source_key,
                "internalId": row.id,
                "source": row.source_type,
                "sourceKey": row.source_key,
                "account": row.account_login or row.account_id,
                "name": emit_display_name_from_source_key(row.source_key, row.display_name or row.supplier) or row.display_name or row.supplier,
                "totalItems": int(total),
                "matchedItems": int(matched),
                "unmatchedItems": int(total) - int(matched),
                "matchRate": round((int(matched) / int(total) * 100), 2) if int(total) else 0,
                "topUnmatched": explain_unmatched_for_price_list(db=db, price_list=row, limit=5),
                **extra,
            }
        )

    price_by_product_source: dict[tuple[int, str], float] = {}
    if selected_sources and pf is not None:
        price_rows = db.execute(
            select(CompetitorPrice.product_id, CompetitorPrice.source_name, CompetitorPrice.source_price)
            .where(CompetitorPrice.price_format_id == pf.id)
            .where(CompetitorPrice.product_id.is_not(None))
            .where(CompetitorPrice.source_name.in_(selected_sources))
            .where(CompetitorPrice.source_price.is_not(None))
        ).all()
        for product_id, source_name, source_price in price_rows:
            if product_id is None or source_price is None:
                continue
            key = (int(product_id), str(source_name))
            value = float(source_price)
            prev = price_by_product_source.get(key)
            if prev is None or value < prev:
                price_by_product_source[key] = value

    matched_items_by_product_list: dict[tuple[int, int], list[CompetitorPriceListItem]] = {}
    if selected_lists:
        matched_items = db.execute(
            select(CompetitorPriceListItem)
            .where(CompetitorPriceListItem.price_list_id.in_([x.id for x in selected_lists]))
            .where(CompetitorPriceListItem.product_id.is_not(None))
            .where(CompetitorPriceListItem.matched_sku != "")
        ).scalars().all()
        for item in matched_items:
            if item.product_id is None:
                continue
            matched_items_by_product_list.setdefault((int(item.product_id), int(item.price_list_id)), []).append(item)

    row_diagnostics: list[dict] = []
    if pf is not None and row_limit > 0:
        products = db.execute(select(Product).order_by(Product.code.asc()).limit(row_limit)).scalars().all()
        for product in products:
            found: dict[str, float] = {}
            missing: dict[str, dict] = {}
            for source in selected_sources:
                price_list = source_by_key[source]
                price = price_by_product_source.get((int(product.id), source))
                label = price_list.display_name or price_list.supplier or source
                if price is not None:
                    found[label] = price
                    continue

                matched_rows = matched_items_by_product_list.get((int(product.id), int(price_list.id)), [])
                if matched_rows:
                    positive_price = any(x.distributor_price is not None and float(x.distributor_price) > 0 for x in matched_rows)
                    reason = "old_data_not_saved" if positive_price else "matched_sku_exists_but_no_price"
                else:
                    total, matched = selected_item_counts.get(price_list.id, (0, 0))
                    reason = "source_item_unmatched" if total > 0 and matched == 0 else "no_matched_sku"
                missing[label] = {
                    "source": source,
                    "reason": reason,
                    "selected": True,
                }
            row_diagnostics.append(
                {
                    "sku": product.code,
                    "name": product.name,
                    "selectedCompetitorPriceLists": [
                        {
                            "source": source,
                            "name": source_by_key[source].display_name or source_by_key[source].supplier or source,
                        }
                        for source in selected_sources
                    ],
                    "pricesFound": found,
                    "pricesMissing": missing,
                }
            )

    result = {
        "formatCode": format_code or "",
        "products": int(db.scalar(select(func.count(Product.id))) or 0),
        "priceLists": len(lists),
        "selectedPriceLists": len(selected_lists),
        "competitorItems": int(items_total),
        "withMatchedSku": int(items_matched),
        "withoutMatchedSku": int(items_unmatched),
        "competitorPricesForCalculation": int(prices_total),
        "sampleProvisorMatchKeys": sample_provisor_match_keys,
        "sampleProductSkus": sample_product_skus,
        "exactIntersectionCount": int(exact_intersection_count),
        "provisorMatchedByCompositeKey": int(provisor_matched_by_composite),
        "provisorMatchedByDistributorGoodsIdOnly": int(provisor_matched_by_distributor_only),
        "rebuildSummary": rebuild_summary,
        "selectedPriceListDiagnostics": selected_diagnostics,
        "rowDiagnostics": row_diagnostics,
        "vidmanUnmatchedTop": explain_vidman_unmatched(db=db, price_format_id=pf.id, limit=vidman_limit)
        if pf is not None and vidman_limit > 0
        else [],
        "bySource": by_source,
    }
    logger.debug(
        "[PERF] operation=debug_matching elapsed_ms=%.2f list_ids=%s rows=%s",
        (time.perf_counter() - started_at) * 1000,
        len(list_ids),
        int(items_total),
    )
    return result


@app.get("/api/price-formats/{format_code}/competitors")
def get_competitors_assigned(
    format_code: str,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    selected = get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))
    assigned = [
        {
            "id": int(item.price_list.id),
            "supplier": item.price_list.supplier or item.price_list.competitor_name or item.price_list.display_name or "",
            "priceDate": item.price_list.price_date.isoformat() if item.price_list.price_date else "",
            "name": item.price_list.display_name or item.price_list.name or "",
            "region": item.price_list.region or item.price_list.branch_name or item.price_list.branch_code or "",
            "coefficient": float(item.assignment.coefficient or effective_price_coefficient(item.price_list)),
        }
        for item in selected
    ]
    assigned_ids = [int(row["id"]) for row in assigned]
    return {"format": format_code, "assigned": assigned, "assignedIds": assigned_ids}


@app.post("/api/price-formats/{format_code}/competitors")
def set_competitors_assigned(
    format_code: str,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    ids = payload.get("assignedIds")
    if not isinstance(ids, list) or not all(isinstance(x, int) for x in ids):
        raise HTTPException(status_code=400, detail="assignedIds must be list[int]")

    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    try:
        acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)], source_ids=ids)
    except PricingWorkflowConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    set_competitor_assignments(db=db, price_format=pf, selected_ids=ids)
    sync_selected_competitor_configs(db=db, price_format_id=pf.id)
    db.commit()
    assigned_ids = [
        int(item.price_list.id)
        for item in get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))
    ]
    return {"format": format_code, "assignedIds": assigned_ids}


@app.get("/api/price-formats/{format_code}/competitor-price-lists")
def get_competitor_price_lists(
    format_code: str,
    account_id: str | None = Query(None),
    region: str | None = Query(None),
    db: Session = Depends(get_db),
):
    return list_competitor_price_lists(
        db=db,
        price_format_code=format_code,
        account_id=account_id,
        region=region,
    )


@app.get("/api/competitors/price-lists")
def get_competitor_sources(
    format_code: str = Query(..., min_length=1),
    account_id: str | None = Query(None),
    region: str | None = Query(None),
    db: Session = Depends(get_db),
):
    return list_competitor_sources(
        db=db,
        price_format_code=format_code,
        account_id=account_id,
        region=region,
    )


def _provisor_dedupe_key(row: CompetitorPriceList) -> tuple[str, ...]:
    def key(value: object) -> str:
        return str(value or "").strip().casefold()

    return (
        str(row.source_type or ""),
        str(row.source_key or ""),
        str(row.account_id or ""),
        str(row.external_price_list_id or ""),
        key(row.branch_id or row.branch_code or row.branch_name or row.region),
        key(row.competitor_name or row.supplier or row.display_name),
    )


def _product_sku_lookup(db: Session) -> set[str]:
    lookup: set[str] = set()
    for code in db.execute(select(Product.code)).scalars().all():
        for key in [normalize_external_sku(code), normalize_sku(code), *normalize_sku_variants(code)]:
            if key:
                lookup.add(key)
    return lookup


_INVISIBLE_SPACE_CHARS = {"\u00a0", "\u1680", "\u180e", "\u200b", "\u200c", "\u200d", "\u202f", "\u205f", "\u2060", "\u3000", "\ufeff"}


def _is_unicode_space_or_hidden(ch: str) -> bool:
    return ch.isspace() or ch in _INVISIBLE_SPACE_CHARS or unicodedata.category(ch) in {"Zs", "Zl", "Zp"}


def _strip_unicode_spaces(value: object) -> str:
    if value is None:
        return ""
    raw = str(value)
    left = 0
    right = len(raw)
    while left < right and _is_unicode_space_or_hidden(raw[left]):
        left += 1
    while right > left and _is_unicode_space_or_hidden(raw[right - 1]):
        right -= 1
    return raw[left:right]


def _remove_leading_zeroes(value: object) -> str:
    raw = _strip_unicode_spaces(value)
    stripped = raw.lstrip("0")
    return stripped or ("0" if raw else "")


def _numeric_only_sku(value: object) -> str:
    return re.sub(r"\D+", "", _strip_unicode_spaces(value))


def _numeric_without_leading_zeroes(value: object) -> str:
    digits = _numeric_only_sku(value)
    return digits.lstrip("0") or ("0" if digits else "")


def _sku_text_diagnostics(value: object) -> dict:
    raw = "" if value is None else str(value)
    hidden = []
    for ch in raw:
        if _is_unicode_space_or_hidden(ch) and ch not in {" ", "\t", "\r", "\n"}:
            label = unicodedata.name(ch, "UNKNOWN")
            code = f"U+{ord(ch):04X}"
            if code not in [x["codepoint"] for x in hidden]:
                hidden.append({"codepoint": code, "name": label})
    return {
        "hasLeadingOrTrailingSpace": raw != raw.strip(),
        "hasUnicodeEdgeSpace": raw != _strip_unicode_spaces(raw),
        "hasAnyWhitespace": any(ch.isspace() or ch in _INVISIBLE_SPACE_CHARS for ch in raw),
        "hiddenUnicodeSpaces": hidden,
        "casefold": raw.casefold(),
        "trim": raw.strip(),
        "unicodeTrim": _strip_unicode_spaces(raw),
        "removeLeadingZeros": _remove_leading_zeroes(raw),
        "numericOnly": _numeric_only_sku(raw),
        "numericWithoutLeadingZeros": _numeric_without_leading_zeroes(raw),
        "punctuationRemovedUpper": re.sub(r"[-/.\s]+", "", _strip_unicode_spaces(raw)).upper(),
    }


def _sample_values(values: set[str], *, limit: int = 3) -> list[str]:
    return sorted(v for v in values if v)[:limit]


def _provisor_reference_filial_audit(db: Session, *, limit: int = 10) -> dict:
    product_skus = _product_sku_lookup(db)
    product_rows = (
        db.execute(select(Product, ProductExtra).join(ProductExtra, ProductExtra.product_id == Product.id, isouter=True))
        .all()
    )
    products_by_code: dict[str, tuple[Product, ProductExtra | None]] = {}
    code_trim: set[str] = set()
    code_no_zeroes: set[str] = set()
    code_numeric: set[str] = set()
    code_numeric_no_zeroes: set[str] = set()
    code_casefold: set[str] = set()
    code_punctuationless_upper: set[str] = set()
    candidate_codes: list[str] = []
    product_name_text: set[str] = set()
    product_extra_text: set[str] = set()
    product_codes_by_variant: dict[str, set[str]] = {}

    def add_variant(bucket: dict[str, set[str]], key: str, code: str) -> None:
        if key:
            bucket.setdefault(key, set()).add(code)

    for product, extra in product_rows:
        code = str(product.code or "")
        products_by_code[code] = (product, extra)
        candidate_codes.append(code)
        code_trim.add(code.strip())
        code_no_zeroes.add(_remove_leading_zeroes(code))
        code_numeric.add(_numeric_only_sku(code))
        code_numeric_no_zeroes.add(_numeric_without_leading_zeroes(code))
        code_casefold.add(code.casefold())
        code_punctuationless_upper.add(re.sub(r"[-/.\s]+", "", _strip_unicode_spaces(code)).upper())
        product_name_text.add(str(product.name or "").casefold())
        if extra is not None:
            product_extra_text.add(str(extra.manufacturer or "").casefold())
        for variant in {
            normalize_external_sku(code),
            normalize_sku(code) or "",
            *normalize_sku_variants(code),
            code.strip(),
            _remove_leading_zeroes(code),
            _numeric_only_sku(code),
            _numeric_without_leading_zeroes(code),
            code.casefold(),
            re.sub(r"[-/.\s]+", "", _strip_unicode_spaces(code)).upper(),
        }:
            add_variant(product_codes_by_variant, variant, code)

    external_sku_fields: dict[str, set[str]] = {
        "BranchStock.sku": {str(v or "") for v in db.execute(select(BranchStock.sku)).scalars().all()},
        "BranchCost.sku": {str(v or "") for v in db.execute(select(BranchCost.sku)).scalars().all()},
        "ProductRating.sku": {str(v or "") for v in db.execute(select(ProductRating.sku)).scalars().all()},
        "CompetitorCodeMapping.our_sku": {str(v or "") for v in db.execute(select(CompetitorCodeMapping.our_sku)).scalars().all()},
        "SourceGoodsMatch.distributor_goods_id": {
            str(v or "")
            for v in db.execute(
                select(SourceGoodsMatch.distributor_goods_id).where(SourceGoodsMatch.source_type == "provisor")
            )
            .scalars()
            .all()
        },
        "ProductSubstituteMatch.source_distributor_goods_id": {
            str(v or "")
            for v in db.execute(
                select(ProductSubstituteMatch.source_distributor_goods_id).where(ProductSubstituteMatch.source_type == "provisor")
            )
            .scalars()
            .all()
        },
    }
    external_sku_normalized: dict[str, set[str]] = {
        field: {key for value in values for key in {value, value.strip(), normalize_external_sku(value), normalize_sku(value) or "", *normalize_sku_variants(value)} if key}
        for field, values in external_sku_fields.items()
    }

    rows = (
        db.execute(
            select(CompetitorPriceList, CompetitorPriceListItem)
            .join(CompetitorPriceListItem, CompetitorPriceListItem.price_list_id == CompetitorPriceList.id)
            .where(CompetitorPriceList.source_type == "provisor")
            .where(CompetitorPriceListItem.filial_id.in_(PROVISOR_REFERENCE_FILIAL_IDS))
            .order_by(CompetitorPriceListItem.id.asc())
        )
        .all()
    )
    rows_with_goods_id = 0
    matched_sku = 0
    normalization_summary = {
        "trim": 0,
        "removeLeadingZeros": 0,
        "numericOnly": 0,
        "numericWithoutLeadingZeros": 0,
        "caseInsensitive": 0,
        "hyphenSlashDotSpaceInsensitive": 0,
        "existingNormalizeSkuVariants": 0,
    }
    other_field_summary = {
        "Product.nameContainsDistributorGoodsId": 0,
        "ProductExtra.manufacturerContainsDistributorGoodsId": 0,
        **{field: 0 for field in external_sku_fields},
    }
    missing_examples: list[dict] = []

    def strategy_matches(value: object) -> dict[str, bool]:
        raw = "" if value is None else str(value)
        existing_variants = {key for key in [normalize_external_sku(raw), normalize_sku(raw), *normalize_sku_variants(raw)] if key}
        return {
            "trim": raw.strip() in code_trim,
            "removeLeadingZeros": _remove_leading_zeroes(raw) in code_no_zeroes,
            "numericOnly": _numeric_only_sku(raw) in code_numeric,
            "numericWithoutLeadingZeros": _numeric_without_leading_zeroes(raw) in code_numeric_no_zeroes,
            "caseInsensitive": raw.casefold() in code_casefold,
            "hyphenSlashDotSpaceInsensitive": re.sub(r"[-/.\s]+", "", _strip_unicode_spaces(raw)).upper() in code_punctuationless_upper,
            "existingNormalizeSkuVariants": any(key in product_skus for key in existing_variants),
        }

    def other_field_matches(value: object) -> dict[str, bool]:
        raw = "" if value is None else str(value)
        raw_cf = raw.casefold()
        external_variants = {key for key in [raw, raw.strip(), normalize_external_sku(raw), normalize_sku(raw) or "", *normalize_sku_variants(raw)] if key}
        matches = {
            "Product.nameContainsDistributorGoodsId": bool(raw_cf and any(raw_cf in name for name in product_name_text)),
            "ProductExtra.manufacturerContainsDistributorGoodsId": bool(raw_cf and any(raw_cf in manufacturer for manufacturer in product_extra_text)),
        }
        matches.update({field: any(key in values for key in external_variants) for field, values in external_sku_normalized.items()})
        return matches

    def closest_candidates(value: object, *, candidate_limit: int = 5) -> list[dict]:
        raw = "" if value is None else str(value)
        candidate_keys = [
            raw,
            raw.strip(),
            normalize_external_sku(raw),
            normalize_sku(raw) or "",
            _remove_leading_zeroes(raw),
            _numeric_only_sku(raw),
            _numeric_without_leading_zeroes(raw),
            raw.casefold(),
            re.sub(r"[-/.\s]+", "", _strip_unicode_spaces(raw)).upper(),
        ]
        codes: list[str] = []
        reasons: dict[str, set[str]] = {}
        for key in candidate_keys:
            for code in _sample_values(product_codes_by_variant.get(key, set()), limit=candidate_limit):
                if code not in codes:
                    codes.append(code)
                reasons.setdefault(code, set()).add("normalized-equal")
        for code in difflib.get_close_matches(raw, candidate_codes, n=candidate_limit, cutoff=0.72):
            if code not in codes:
                codes.append(code)
            reasons.setdefault(code, set()).add("difflib")
        out = []
        for code in codes[:candidate_limit]:
            product, extra = products_by_code.get(code, (None, None))  # type: ignore[assignment]
            out.append(
                {
                    "productId": product.id if product is not None else None,
                    "code": code,
                    "name": product.name if product is not None else "",
                    "manufacturer": extra.manufacturer if extra is not None else "",
                    "reason": sorted(reasons.get(code, set())),
                }
            )
        return out

    for price_list, item in rows:
        if item.provisor_goods_id is not None:
            rows_with_goods_id += 1
        variants = [
            normalize_external_sku(item.distributor_goods_id),
            normalize_sku(item.distributor_goods_id),
            *normalize_sku_variants(item.distributor_goods_id),
        ]
        if any(key and key in product_skus for key in variants):
            matched_sku += 1
            continue

        strategy = strategy_matches(item.distributor_goods_id)
        for key, value in strategy.items():
            if value:
                normalization_summary[key] += 1
        field_matches = other_field_matches(item.distributor_goods_id)
        for key, value in field_matches.items():
            if value:
                other_field_summary[key] += 1
        if len(missing_examples) < limit:
            name = item.raw_name or item.name or item.distributor_goods_name
            missing_examples.append(
                {
                    "priceListId": price_list.id,
                    "sourceKey": price_list.source_key,
                    "accountId": price_list.account_id,
                    "accountLogin": price_list.account_login,
                    "externalPriceListId": price_list.external_price_list_id,
                    "displayName": price_list.display_name,
                    "branchId": price_list.branch_id,
                    "branchName": price_list.branch_name,
                    "competitorName": price_list.competitor_name,
                    "sourceUpdatedAt": price_list.source_updated_at,
                    "priceDate": price_list.price_date.isoformat() if price_list.price_date else None,
                    "itemId": item.id,
                    "goodsId": item.provisor_goods_id,
                    "distributorGoodsId": item.distributor_goods_id,
                    "normalizedDistributorGoodsId": normalize_sku(item.distributor_goods_id),
                    "externalNormalizedDistributorGoodsId": normalize_external_sku(item.distributor_goods_id),
                    "name": name,
                    "manufacturer": item.raw_manufacturer or item.normalized_manufacturer,
                    "normalization": _sku_text_diagnostics(item.distributor_goods_id),
                    "normalizationWouldMatchProductCode": strategy,
                    "matchedOtherFields": [key for key, value in field_matches.items() if value],
                    "closestProductCodeCandidates": closest_candidates(item.distributor_goods_id),
                }
            )
    return {
        "referenceFilialId": PROVISOR_REFERENCE_FILIAL_ID,
        "referenceFilialIds": list(PROVISOR_REFERENCE_FILIAL_IDS),
        "rowsTotal": len(rows),
        "rowsWithGoodsId": rows_with_goods_id,
        "distributorGoodsIdMatchedProducts": matched_sku,
        "skuNotFound": max(0, len(rows) - matched_sku),
        "skuNotFoundNormalizationSummary": normalization_summary,
        "skuNotFoundOtherFieldSummary": other_field_summary,
        "topSkuNotFoundExamples": missing_examples,
    }


@app.get("/api/competitors/provisor-diagnostics")
def get_provisor_diagnostics(
    format_code: str = Query(..., min_length=1),
    region: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _require_diagnostics_access(current_user)
    started_at = time.perf_counter()
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")

    rows = (
        db.execute(
            select(CompetitorPriceList)
            .where(CompetitorPriceList.source_type == "provisor")
            .order_by(CompetitorPriceList.updated_at.desc(), CompetitorPriceList.id.desc())
        )
        .scalars()
        .all()
    )
    row_ids = [int(row.id) for row in rows]
    item_counts = (
        dict(
            db.execute(
                select(CompetitorPriceListItem.price_list_id, func.count())
                .where(CompetitorPriceListItem.price_list_id.in_(row_ids))
                .group_by(CompetitorPriceListItem.price_list_id)
            ).all()
        )
        if row_ids
        else {}
    )
    branch_matched = [row for row in rows if price_format_branch_matches(row, pf, region)]
    usable_rows_with_items = [row for row in rows if int(item_counts.get(row.id, 0)) > 0]
    rows_with_items = [row for row in branch_matched if int(item_counts.get(row.id, 0)) > 0]
    deduped: dict[tuple[str, ...], CompetitorPriceList] = {}
    for row in rows_with_items:
        key = _provisor_dedupe_key(row)
        current = deduped.get(key)
        if current is None or (row.updated_at or datetime.min, int(row.id or 0)) > (current.updated_at or datetime.min, int(current.id or 0)):
            deduped[key] = row

    assignments = (
        db.execute(
            select(PriceFormatCompetitorAssignment, CompetitorPriceList)
            .join(CompetitorPriceList, CompetitorPriceList.id == PriceFormatCompetitorAssignment.competitor_price_list_id)
            .where(PriceFormatCompetitorAssignment.price_format_id == pf.id)
            .where(CompetitorPriceList.source_type == "provisor")
        )
        .all()
    )
    active_price_list_ids = [int(row.id) for assignment, row in assignments if assignment.is_active]
    match_type_distribution = [
        {"matchType": str(match_type or "unmatched"), "rows": int(count)}
        for match_type, count in (
            db.execute(
                select(CompetitorPriceListItem.match_type, func.count(CompetitorPriceListItem.id))
                .where(CompetitorPriceListItem.price_list_id.in_(active_price_list_ids))
                .group_by(CompetitorPriceListItem.match_type)
                .order_by(func.count(CompetitorPriceListItem.id).desc())
            ).all()
            if active_price_list_ids
            else []
        )
    ]
    product_goods_ids = {
        int(goods_id)
        for goods_id in db.execute(select(Product.provisor_goods_id).where(Product.provisor_goods_id.is_not(None))).scalars().all()
        if goods_id is not None
    }
    unmatched_rows = (
        db.execute(
            select(CompetitorPriceListItem.provisor_goods_id)
            .where(CompetitorPriceListItem.price_list_id.in_(active_price_list_ids))
            .where(CompetitorPriceListItem.provisor_goods_id.is_not(None))
            .where((CompetitorPriceListItem.product_id.is_(None)) | (CompetitorPriceListItem.matched_sku == ""))
        )
        .scalars()
        .all()
        if active_price_list_ids
        else []
    )
    unmatched_with_goods_id = len(unmatched_rows)
    unmatched_goods_id_exists = sum(1 for goods_id in unmatched_rows if int(goods_id) in product_goods_ids)
    total_products = int(db.scalar(select(func.count(Product.id))) or 0)
    products_with_goods = int(db.scalar(select(func.count(Product.id)).where(Product.provisor_goods_id.is_not(None))) or 0)

    active_lists = [
        {
            "id": row.id,
            "sourceKey": row.source_key,
            "accountId": row.account_id,
            "accountLogin": row.account_login,
            "branchName": row.branch_name,
            "competitorName": row.competitor_name,
            "itemsCount": int(item_counts.get(row.id, 0)),
        }
        for assignment, row in assignments
        if assignment.is_active
    ]
    visible_ids = {int(row.id) for row in deduped.values()}
    selected_ids = {int(row.id) for _, row in assignments}

    result = {
        "formatCode": format_code,
        "branch": region or pf.branch or "",
        "visibility": {
            "totalProvisorGlobalPool": len(rows),
            "totalProvisor": len(rows),
            "usableWithItems": len(usable_rows_with_items),
            "visibleForFormatBranch": len(visible_ids),
            "hiddenByBranch": max(0, len(rows) - len(branch_matched)),
            "hiddenZeroItems": max(0, len(branch_matched) - len(rows_with_items)),
            "zeroItemsHidden": max(0, len(rows) - len(usable_rows_with_items)),
            "hiddenByDedupe": max(0, len(rows_with_items) - len(visible_ids)),
            "returnedGlobalPool": len(usable_rows_with_items),
            "selectedTotal": len(selected_ids),
            "activeTotal": len(active_price_list_ids),
        },
        "coverage": {
            "totalProducts": total_products,
            "productsWithProvisorGoodsId": products_with_goods,
            "productsWithoutProvisorGoodsId": max(0, total_products - products_with_goods),
            "activeProvisorPriceLists": active_lists,
            "matchTypeDistribution": match_type_distribution,
            "unmatchedRowsWithGoodsId": unmatched_with_goods_id,
            "unmatchedRowsWhoseGoodsIdExistsInProduct": unmatched_goods_id_exists,
        },
        "referenceFilialCoverage": _provisor_reference_filial_audit(db),
    }
    logger.debug(
        "[PERF] operation=provisor_diagnostics elapsed_ms=%.2f list_ids=%s rows=%s",
        (time.perf_counter() - started_at) * 1000,
        len(row_ids),
        sum(int(value or 0) for value in item_counts.values()),
    )
    return result


@app.get("/api/competitors/percentiles")
def get_competitor_percentile_sources(
    format_code: str | None = Query(None),
    percentile_source: str = Query(PERCENTILE_SOURCE_DEFAULT),
    visibility: str = Query("all"),
    db: Session = Depends(get_db),
):
    include_ineligible = str(visibility or "").strip().casefold() in {"assignment", "all", "stored"}
    return list_percentile_sources(
        db=db,
        price_format_code=format_code,
        percentile_source=percentile_source,
        include_ineligible=include_ineligible,
    )


@app.get("/api/competitors/percentile-rows")
def get_competitor_percentile_rows(
    format_code: str = Query(...),
    region: str = Query(""),
    competitor: str = Query(""),
    source_key: str = Query(""),
    api_identity: str = Query(""),
    group_id: str = Query(""),
    percentile_source: str = Query(PERCENTILE_SOURCE_DEFAULT),
    q: str = Query(""),
    percentile_filter: str = Query("all"),
    competitor_filter: str = Query("all"),
    sort: str = Query("sku"),
    direction: str = Query("asc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=20, le=500),
    db: Session = Depends(get_db),
):
    return list_percentile_product_rows(
        db=db,
        price_format_code=format_code,
        region=region,
        competitor=competitor,
        source_key=source_key,
        api_identity=api_identity,
        group_id=group_id,
        percentile_source=percentile_source,
        q=q,
        percentile_filter=percentile_filter,
        competitor_filter=competitor_filter,
        sort=sort,
        direction=direction,
        page=page,
        page_size=page_size,
    )


@app.get("/api/competitors/percentile-trace")
def get_competitor_percentile_trace(
    format_code: str = Query(...),
    region: str = Query(...),
    competitor: str = Query(...),
    source_key: str = Query(""),
    percentile_source: str = Query(PERCENTILE_SOURCE_DEFAULT),
    sku: str = Query(...),
    db: Session = Depends(get_db),
):
    return percentile_trace(
        db=db,
        price_format_code=format_code,
        region=region,
        competitor=competitor,
        source_key=source_key,
        percentile_source=percentile_source,
        sku=sku,
    )


@app.get("/api/competitors/percentile-coverage-audit")
def get_competitor_percentile_coverage_audit(
    format_code: str = Query(...),
    region: str = Query(...),
    competitor: str = Query(...),
    source_key: str = Query(""),
    percentile_source: str = Query(PERCENTILE_SOURCE_DEFAULT),
    db: Session = Depends(get_db),
):
    return percentile_coverage_audit(
        db=db,
        price_format_code=format_code,
        region=region,
        competitor=competitor,
        source_key=source_key,
        percentile_source=percentile_source,
    )


@app.get("/api/competitors/percentile-rows/export.{fmt}")
def export_competitor_percentile_rows_endpoint(
    fmt: str,
    format_code: str = Query(...),
    region: str = Query(""),
    competitor: str = Query(""),
    source_key: str = Query(""),
    api_identity: str = Query(""),
    group_id: str = Query(""),
    percentile_source: str = Query(PERCENTILE_SOURCE_DEFAULT),
    q: str = Query(""),
    percentile_filter: str = Query("all"),
    competitor_filter: str = Query("all"),
    sort: str = Query("sku"),
    direction: str = Query("asc"),
    db: Session = Depends(get_db),
):
    if fmt not in {"csv", "xlsx"}:
        raise HTTPException(status_code=400, detail="fmt must be csv or xlsx")
    filename, content, media_type = export_percentile_product_rows(
        db=db,
        price_format_code=format_code,
        fmt=fmt,
        region=region,
        competitor=competitor,
        source_key=source_key,
        api_identity=api_identity,
        group_id=group_id,
        percentile_source=percentile_source,
        q=q,
        percentile_filter=percentile_filter,
        competitor_filter=competitor_filter,
        sort=sort,
        direction=direction,
    )
    return StreamingResponse(
        io.BytesIO(content),
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


def _assignment_percentile_source_name(source_id: object) -> str:
    return f"percentile:{str(source_id or '').strip()}"


def _assignment_percentile_source_family(source_id: object) -> str:
    text = str(source_id or "").strip()
    if text.startswith(f"{PERCENTILE_SOURCE_COMPETITOR}:"):
        return PERCENTILE_SOURCE_COMPETITOR
    return PERCENTILE_SOURCE_EMIT


def _percentile_assignment_coefficient(payload: dict) -> float:
    value = (
        payload["priceCoefficient"]
        if "priceCoefficient" in payload
        else payload.get("coefficient", 1.0)
    )
    return validate_price_coefficient(value)


def _regular_assignment_source_from_config(cfg: CompetitorPrice, pf: PriceFormat) -> dict | None:
    source_name = str(cfg.source_name or "").strip()
    prefix = f"percentile:competitor:{int(pf.id)}:regular_competitor:"
    if not source_name.startswith(prefix):
        return None
    source_id = source_name.removeprefix("percentile:")
    rest = source_name.removeprefix(prefix)
    if ":p" not in rest:
        return None
    before_percentile, percentile_text = rest.rsplit(":p", 1)
    try:
        percentile = int(percentile_text)
    except Exception:
        return None
    source_key_raw, display_raw = (before_percentile.split("::", 1) + [""])[:2]
    source_key = canonical_regular_competitor_identity(source_key_raw)
    if not source_key:
        return None
    competitor = str(display_raw or cfg.supplier or source_key).strip()
    name = str(cfg.supplier or competitor or source_name).strip()
    if f"P{percentile}" not in name:
        name = f"{name} - P{percentile}".strip()
    return {
        "apiIdentity": f"regular:{source_key}",
        "id": source_id,
        "percentileSource": "competitor",
        "priceFormatId": int(pf.id),
        "competitorPriceListId": None,
        "sourceKey": source_key,
        "percentileSourceType": "regular_competitor",
        "region": "",
        "competitor": competitor,
        "scope": "regular_competitor",
        "percentile": percentile,
        "name": name,
        "skuCount": 0,
        "sourceCount": 0,
        "generatedAt": "",
        "sourceType": "percentile",
        "eligibleForPricing": False,
        "pricingEligibilityReason": "regular_percentile_dataset_missing",
        "assignedToPriceFormat": True,
    }


def _selected_competitor_rows(db: Session, pf: PriceFormat) -> list[CompetitorPriceList]:
    return [item.price_list for item in get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))]


def _assignment_row_from_price_list(row: CompetitorPriceList, items_count: int = 0, assignment: object | None = None) -> dict:
    canonical_source_key = canonical_competitor_source_key(row)
    display_name = emit_display_name_from_source_key(
        canonical_source_key or row.source_key,
        row.display_name or row.supplier or f"{row.source_type}:{row.source_key}",
    )
    branch_name = emit_display_name_from_source_key(canonical_source_key or row.source_key, row.branch_name or row.region or "")
    competitor_name = emit_display_name_from_source_key(
        canonical_source_key or row.source_key,
        row.competitor_name or row.supplier or row.display_name or "",
    )
    last_checked_at = row.last_checked_at.isoformat() if row.last_checked_at else ""
    last_success_at = row.last_success_at.isoformat() if row.last_success_at else ""
    updated_at = row.updated_at.isoformat() if row.updated_at else ""
    source_updated_at = row.source_updated_at or ""
    return {
        "id": str(row.id),
        "rowType": "physical_plk",
        "assignmentKind": "physical",
        "sourceId": row.id,
        "sourceType": row.source_type,
        "sourceKey": canonical_source_key or row.source_key,
        "canonicalSourceKey": canonical_source_key,
        "sourceName": display_name or row.display_name or row.supplier or f"{row.source_type}:{row.source_key}",
        "region": branch_name or row.branch_name or row.region or "",
        "branchName": branch_name or row.branch_name or "",
        "competitorName": competitor_name or row.competitor_name or row.supplier or row.display_name or "",
        "accountId": row.account_id or "",
        "accountLogin": row.account_login or "",
        "coefficient": effective_price_coefficient(row),
        "priceCoefficient": effective_price_coefficient(row),
        "priceDate": row.price_date.isoformat() if row.price_date else "",
        "sourceUpdatedAt": source_updated_at,
        "updatedAt": updated_at,
        "lastCheckedAt": last_checked_at,
        "lastSuccessAt": last_success_at,
        "lastUpdatedAt": last_success_at or last_checked_at or updated_at or source_updated_at,
        "itemsCount": int(items_count or 0),
        "active": bool(getattr(assignment, "is_active", row.is_selected)),
        "isPercentile": False,
    }


def _assignment_row_from_percentile(source: dict, cfg: CompetitorPrice | None = None) -> dict:
    source_id = str(source.get("id") or "")
    generated_at = source.get("generatedAt") or ""
    return {
        "id": _assignment_percentile_source_name(source_id),
        "rowType": "percentile_config",
        "assignmentKind": "percentile_config",
        "sourceId": source_id,
        "sourceType": "percentile",
        "sourceKey": source_id,
        "sourceName": source.get("name") or f"{source.get('region') or ''} - P{source.get('percentile') or ''}",
        "region": source.get("region") or "",
        "branchName": source.get("region") or "",
        "competitorName": source.get("competitor") or "Эмити",
        "accountId": "percentile",
        "accountLogin": f"Персентиль {source.get('percentile') or ''}".strip(),
        "coefficient": float(cfg.coefficient if cfg is not None and cfg.coefficient is not None else 1.0),
        "priceDate": str(generated_at)[:10],
        "sourceUpdatedAt": generated_at,
        "updatedAt": generated_at,
        "lastCheckedAt": generated_at,
        "lastSuccessAt": generated_at,
        "lastUpdatedAt": generated_at,
        "itemsCount": int(source.get("skuCount") or 0),
        "active": True,
        "isPercentile": True,
        "eligibleForPricing": source.get("eligibleForPricing") is not False,
        "pricingEligibilityReason": source.get("pricingEligibilityReason") or "",
    }


def _memorandum_summary(cp: CalculatedPrice) -> dict:
    max_price = getattr(cp, "memorandum_max_price", None)
    before = getattr(cp, "price_before_memorandum", None)
    applied = bool(getattr(cp, "memorandum_applied", False))
    below_mdc = bool(getattr(cp, "memorandum_below_mdc", False))
    return {
        "memorandumApplied": applied,
        "memorandumListId": int(cp.memorandum_list_id) if getattr(cp, "memorandum_list_id", None) is not None else None,
        "memorandumListName": getattr(cp, "memorandum_list_name", "") or "",
        "memorandumMaxPrice": float(max_price) if max_price is not None else None,
        "priceBeforeMemorandum": float(before) if before is not None else None,
        "priceAfterMemorandum": float(cp.final_price) if applied else None,
        "memorandumBelowMdc": below_mdc,
        "memorandumDiagnosticCode": getattr(cp, "memorandum_diagnostic_code", "") or "",
        "memorandumReason": "Цена по меморандуму ниже МДЦ" if below_mdc else "Цена ограничена меморандумом" if applied else "",
    }


@app.get("/api/price-formats/{format_code}/competitor-assignments")
def get_competitor_assignments(
    format_code: str,
    include_summary: bool = Query(False, alias="include_summary"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)

    selected = get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))
    for item in selected:
        ensure_canonical_source_key(item.price_list)
    counts = {int(item.price_list.id): int(getattr(item.price_list, "items_count", 0) or 0) for item in selected}
    rows = [
        _assignment_row_from_price_list(item.price_list, int(counts.get(item.price_list.id, 0)), item.assignment)
        for item in selected
    ]

    percentile_cfgs = (
        db.execute(
            select(CompetitorPrice)
            .where(CompetitorPrice.price_format_id == pf.id)
            .where(CompetitorPrice.product_id.is_(None))
            .where(CompetitorPrice.source_name.like("percentile:%"))
        )
        .scalars()
        .all()
    )
    cfg_by_source_name = {cfg.source_name: cfg for cfg in percentile_cfgs}
    appended_percentile_sources: set[str] = set()
    if cfg_by_source_name:
        configured_source_ids = {
            source_name.removeprefix("percentile:")
            for source_name in cfg_by_source_name
            if str(source_name or "").startswith("percentile:")
        }
        configured_source_ids_by_family: dict[str, set[str]] = {PERCENTILE_SOURCE_EMIT: set(), PERCENTILE_SOURCE_COMPETITOR: set()}
        for source_id in configured_source_ids:
            configured_source_ids_by_family[_assignment_percentile_source_family(source_id)].add(source_id)
        for percentile_source in (PERCENTILE_SOURCE_EMIT, PERCENTILE_SOURCE_COMPETITOR):
            source_ids = configured_source_ids_by_family.get(percentile_source) or set()
            if not source_ids:
                continue
            for source in list_percentile_sources(
                db=db,
                price_format_code=format_code,
                percentile_source=percentile_source,
                include_ineligible=True,
                source_ids=source_ids,
            ):
                source_id = str(source.get("id") or "")
                source_name = _assignment_percentile_source_name(source_id)
                cfg = cfg_by_source_name.get(source_name)
                if cfg is None and percentile_source == PERCENTILE_SOURCE_EMIT:
                    for alias_source_id in sorted(emit_percentile_source_id_aliases(source_id)):
                        cfg = cfg_by_source_name.get(_assignment_percentile_source_name(alias_source_id))
                        if cfg is not None:
                            break
                if cfg is not None:
                    rows.append(_assignment_row_from_percentile(source, cfg))
                    appended_percentile_sources.add(source_name)
        for source_name, cfg in cfg_by_source_name.items():
            if source_name in appended_percentile_sources:
                continue
            fallback_source = _regular_assignment_source_from_config(cfg, pf)
            if fallback_source is not None:
                rows.append(_assignment_row_from_percentile(fallback_source, cfg))
    summary = {
        "activePhysicalPlkCount": sum(1 for row in rows if row.get("assignmentKind") == "physical" and row.get("active") is not False),
        "inactivePhysicalPlkCount": sum(1 for row in rows if row.get("assignmentKind") == "physical" and row.get("active") is False),
        "percentileSourceCount": sum(1 for row in rows if row.get("assignmentKind") == "percentile_config"),
        "totalRowsCount": len(rows),
    }
    if include_summary:
        return {"items": rows, "summary": summary}
    return rows


@app.post("/api/price-formats/{format_code}/competitor-assignments")
def post_competitor_assignment(format_code: str, payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)

    source_type = str(payload.get("sourceType") or "").strip()
    source_id = payload.get("sourceId")

    if source_type == "percentile":
        try:
            acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)])
        except PricingWorkflowConflict as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc))
        try:
            coefficient = _percentile_assignment_coefficient(payload)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        source_name = _assignment_percentile_source_name(source_id)
        existing = (
            db.execute(
                select(CompetitorPrice)
                .where(CompetitorPrice.price_format_id == pf.id)
                .where(CompetitorPrice.product_id.is_(None))
                .where(CompetitorPrice.source_name == source_name)
            )
            .scalars()
            .first()
        )
        if existing is not None:
            raise HTTPException(status_code=409, detail="Источник уже назначен")
        cfg = CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=source_name,
            supplier=str(payload.get("sourceName") or "percentile"),
            coefficient=coefficient,
        )
        db.add(cfg)
        db.commit()
        percentile_status = enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="percentile_assignment_added")
        return {"status": "ok", "percentilePreparation": percentile_status}

    try:
        coefficient = validate_price_coefficient(payload.get("coefficient", 1.0) or 1.0)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        source_id_int = int(source_id)
    except Exception:
        raise HTTPException(status_code=400, detail="sourceId must be int for competitor price list")

    row = db.get(CompetitorPriceList, source_id_int)
    if row is None:
        raise HTTPException(status_code=404, detail="source not found")
    try:
        acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)], source_ids=[source_id_int])
    except PricingWorkflowConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    ensure_canonical_source_key(row)
    if "priceCoefficient" in payload or "coefficient" in payload:
        try:
            row.price_coefficient = validate_price_coefficient(payload.get("priceCoefficient", payload.get("coefficient", 1.0)))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    existing_assignment = get_assignment(db=db, price_format_id=int(pf.id), competitor_price_list_id=source_id_int)
    if existing_assignment is not None and existing_assignment.is_active:
        raise HTTPException(status_code=409, detail="Источник уже назначен")
    upsert_assignment(db=db, price_format_id=int(pf.id), competitor_price_list_id=source_id_int, coefficient=coefficient, is_active=True)
    sync_selected_competitor_configs(db=db, price_format_id=pf.id)
    db.commit()
    percentile_status = enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="competitor_assignment_added")
    return {"status": "ok", "percentilePreparation": percentile_status}


@app.patch("/api/price-formats/{format_code}/competitor-assignments/{assignment_id}")
def patch_competitor_assignment(format_code: str, assignment_id: str, payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    active = payload.get("active")

    if assignment_id.startswith("percentile:"):
        try:
            acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)])
        except PricingWorkflowConflict as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc))
        try:
            coefficient = _percentile_assignment_coefficient(payload)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        source_name = _assignment_percentile_source_name(assignment_id.removeprefix("percentile:"))
        cfg = (
            db.execute(
                select(CompetitorPrice)
                .where(CompetitorPrice.price_format_id == pf.id)
                .where(CompetitorPrice.product_id.is_(None))
                .where(CompetitorPrice.source_name == source_name)
            )
            .scalars()
            .first()
        )
        if cfg is None:
            raise HTTPException(status_code=404, detail="assignment not found")
        if active is False:
            db.delete(cfg)
        else:
            cfg.coefficient = coefficient
        db.commit()
        percentile_status = enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="percentile_assignment_changed")
        return {"status": "ok", "percentilePreparation": percentile_status}

    try:
        coefficient = validate_price_coefficient(payload.get("coefficient", 1.0) or 1.0)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        source_id_int = int(assignment_id)
    except Exception:
        raise HTTPException(status_code=400, detail="assignment id must be int or percentile source id")
    try:
        acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)], source_ids=[source_id_int])
    except PricingWorkflowConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    row = db.get(CompetitorPriceList, source_id_int)
    assignment = get_assignment(db=db, price_format_id=int(pf.id), competitor_price_list_id=source_id_int)
    if row is None or assignment is None:
        raise HTTPException(status_code=404, detail="assignment not found")
    ensure_canonical_source_key(row)
    if "priceCoefficient" in payload or "coefficient" in payload:
        try:
            row.price_coefficient = validate_price_coefficient(payload.get("priceCoefficient", payload.get("coefficient", 1.0)))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    assignment.coefficient = effective_price_coefficient(row)
    if active is not None:
        assignment.is_active = bool(active)
    assignment.updated_at = now_kz_naive()
    sync_selected_competitor_configs(db=db, price_format_id=pf.id)
    db.commit()
    percentile_status = enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="competitor_assignment_changed")
    return {"status": "ok", "percentilePreparation": percentile_status}


@app.delete("/api/price-formats/{format_code}/competitor-assignments/{assignment_id}")
def delete_competitor_assignment(format_code: str, assignment_id: str, db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    if assignment_id.startswith("percentile:"):
        try:
            acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)])
        except PricingWorkflowConflict as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc))
        source_name = _assignment_percentile_source_name(assignment_id.removeprefix("percentile:"))
        cfg = (
            db.execute(
                select(CompetitorPrice)
                .where(CompetitorPrice.price_format_id == pf.id)
                .where(CompetitorPrice.product_id.is_(None))
                .where(CompetitorPrice.source_name == source_name)
            )
            .scalars()
            .first()
        )
        if cfg is not None:
            db.delete(cfg)
            db.commit()
        percentile_status = enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="percentile_assignment_deleted")
        return {"status": "ok", "percentilePreparation": percentile_status}
    try:
        source_id_int = int(assignment_id)
    except Exception:
        raise HTTPException(status_code=400, detail="assignment id must be int or percentile source id")
    try:
        acquire_transaction_write_locks(db, price_format_ids=[int(pf.id)], source_ids=[source_id_int])
    except PricingWorkflowConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    row = db.get(CompetitorPriceList, source_id_int)
    assignment = get_assignment(db=db, price_format_id=int(pf.id), competitor_price_list_id=source_id_int)
    if row is None or assignment is None:
        raise HTTPException(status_code=404, detail="assignment not found")
    assignment.is_active = False
    assignment.updated_at = now_kz_naive()
    sync_selected_competitor_configs(db=db, price_format_id=pf.id)
    db.commit()
    percentile_status = enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="competitor_assignment_deleted")
    return {"status": "ok", "percentilePreparation": percentile_status}


@app.get("/api/competitors/mappings")
def get_competitor_mappings(
    search: str | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    return list_competitor_mappings(db=db, search=search, limit=limit)


@app.delete("/api/competitors/mappings/substitutes/{mapping_id}")
def delete_competitor_substitute_mapping(mapping_id: int, db: Session = Depends(get_db)):
    try:
        delete_substitute_mapping(db=db, mapping_id=mapping_id)
        return {"status": "ok"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


def _price_format_id_or_none(db: Session, format_code: str | None) -> int | None:
    if not format_code:
        return None
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code.strip())).scalars().first()
    return int(pf.id) if pf is not None else None


def _price_format_for_mapping_request(
    db: Session,
    format_code: str | None,
    current_user: AppUser | None,
) -> PriceFormat | None:
    if not isinstance(format_code, str) or not format_code:
        return None
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code.strip())).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    if isinstance(current_user, AppUser):
        _ensure_price_format_access(pf, current_user)
    return pf


def _ensure_mapping_item_format_access(db: Session, item_id: object, price_format_id: int | None) -> None:
    if price_format_id is None or item_id in (None, ""):
        return
    allowed = db.execute(
        select(PriceFormatCompetitorAssignment.id)
        .join(CompetitorPriceList, CompetitorPriceList.id == PriceFormatCompetitorAssignment.competitor_price_list_id)
        .join(CompetitorPriceListItem, CompetitorPriceListItem.price_list_id == CompetitorPriceList.id)
        .where(PriceFormatCompetitorAssignment.price_format_id == price_format_id)
        .where(PriceFormatCompetitorAssignment.is_active.is_(True))
        .where(CompetitorPriceListItem.id == int(item_id))
        .limit(1)
    ).scalar()
    if allowed is None:
        raise HTTPException(status_code=403, detail="competitor item is not assigned to this price format")


def _code_mapping_source_payload(payload: dict, platform: str, db: Session) -> dict:
    item_id = payload.get("itemId") or payload.get("item_id")
    if item_id not in (None, ""):
        item = db.get(CompetitorPriceListItem, int(item_id))
        if item is None:
            raise HTTPException(status_code=404, detail="competitor item not found")
        price_list = db.get(CompetitorPriceList, item.price_list_id)
        if price_list is None or price_list.source_type != platform:
            raise HTTPException(status_code=400, detail="competitor item platform mismatch")
        return mapping_source_payload(platform, item)
    source_key = payload.get("sourceMatchKey") or payload.get("source_match_key")
    if platform == "provisor" and str(source_key or "").startswith("provisor:row:"):
        raise HTTPException(status_code=422, detail="A row-level Provisor mapping requires itemId")
    return {
        "source_external_key": payload.get("sourceExternalKey") or payload.get("source_external_key"),
        "source_match_key": source_key,
        "source_name": payload.get("sourceName") or payload.get("source_name") or "",
        "source_manufacturer": payload.get("sourceManufacturer") or payload.get("source_manufacturer") or "",
        "source_dosage_form": payload.get("sourceDosageForm") or payload.get("source_dosage_form") or "",
        "source_normalized_name": payload.get("sourceNormalizedName") or payload.get("source_normalized_name") or "",
    }


@app.get("/api/competitors/code-mappings")
def get_competitor_code_mappings(
    platform: str = Query("provisor"),
    status: str = Query("all"),
    format_code: str | None = Query(None),
    source_q: str = Query(""),
    product_q: str = Query(""),
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        normalized_platform = platform_from_value(platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    pf = _price_format_for_mapping_request(db, format_code, current_user)
    return list_code_mappings(
        db=db,
        platform=normalized_platform,
        price_format_id=int(pf.id) if pf is not None else None,
        status=status,
        source_q=source_q,
        product_q=product_q,
        limit=limit,
    )


@app.get("/api/competitors/code-mappings/export.xlsx")
def export_sap_provisor_code_mappings(
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    content = build_sap_provisor_mapping_export(db)
    filename = "SAP_Provisor_mappings.xlsx"
    return StreamingResponse(
        iter([content]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/competitors/code-mappings/catalog-view")
def get_competitor_code_mappings_catalog_view(
    platform: str = Query("provisor"),
    status: str = Query("all"),
    format_code: str | None = Query(None),
    source_q: str = Query(""),
    product_q: str = Query(""),
    page: int = Query(1, ge=1),
    limit: int = Query(300, ge=1, le=1000),
    include_candidates: bool = Query(True),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        normalized_platform = platform_from_value(platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    pf = _price_format_for_mapping_request(db, format_code, current_user)
    return list_catalog_code_mappings(
        db=db,
        platform=normalized_platform,
        price_format_id=int(pf.id) if pf is not None else None,
        status=status,
        source_q=source_q,
        product_q=product_q,
        page=page,
        limit=limit,
        include_candidates=include_candidates,
    )


@app.get("/api/competitors/code-mappings/product-catalog")
def get_competitor_code_mappings_product_catalog(
    platform: str = Query("all"),
    source: str | None = Query(None),
    format_code: str = Query("", alias="format_code"),
    formatCode: str = Query("", alias="formatCode"),
    status: str = Query("all"),
    q: str = Query(""),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    include_candidates: bool = Query(True),
    task_scope: str = Query(""),
    assignee_user_id: int | None = Query(None),
    assortment: str = Query("active"),
    branch_id: str = Query(""),
    all_branches: bool = Query(False),
    include_legacy_stock: bool = Query(True),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    if current_user.role == "admin":
        task_scope = task_scope or "all"
        if task_scope not in {"all", "user", "unassigned"}:
            raise HTTPException(status_code=400, detail="invalid task_scope")
        if task_scope == "user" and assignee_user_id is None:
            raise HTTPException(status_code=400, detail="assignee_user_id is required")
    else:
        if task_scope not in {"", "my"} or assignee_user_id is not None:
            raise HTTPException(status_code=403, detail="cannot view another user's tasks")
        task_scope = "my"
        assignee_user_id = current_user.id
    try:
        result = list_product_catalog_code_mappings(
            db=db,
            platform=source or platform,
            q=q,
            status=status,
            page=page,
            limit=limit,
            include_candidates=include_candidates,
            format_code=format_code or formatCode,
            task_scope=task_scope,
            assignee_user_id=assignee_user_id,
            assortment=assortment,
            branch_id=branch_id,
            all_branches=all_branches,
            include_legacy_stock=include_legacy_stock,
        )
        result["taskCounts"] = manual_matching_counts(db, current_user)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/competitors/code-mappings/product-catalog/{product_id}/candidates")
async def get_competitor_code_mappings_product_catalog_candidates(
    product_id: int,
    platform: str = Query("all"),
    source: str | None = Query(None),
    format_code: str = Query("", alias="format_code"),
    formatCode: str = Query("", alias="formatCode"),
    dictionary: bool = False,
    limit: int = Query(5, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    if dictionary:
        require_admin_access(current_user)
        if (source or platform) != "provisor":
            raise HTTPException(status_code=422, detail="Dictionary matching requires Provisor")
        if db.get(Product, product_id) is None:
            raise HTTPException(status_code=404, detail="product not found")
    require_manual_task_read(db, product_id, current_user)
    try:
        requested_platform = source or platform
        if str(requested_platform or "").strip().lower() == "provisor":
            try:
                candidates = await official_product_candidates(
                    db=db,
                    product_id=product_id,
                    format_code=format_code or formatCode,
                    limit=limit,
                )
                return dictionary_candidates(db, product_id, candidates) if dictionary else candidates
            except ProvisorGoodsError as exc:
                if not exc.fallback_allowed:
                    raise HTTPException(status_code=502, detail="Provisor goods search was rejected") from exc
                logger.warning("Provisor official candidate search failed; using local fallback: %s", exc)
                fallback = await run_in_threadpool(
                    product_catalog_candidates_for_product,
                    db=db,
                    product_id=product_id,
                    platform="provisor",
                    format_code=format_code or formatCode,
                    limit=limit,
                    dictionary=dictionary,
                )
                if dictionary and not fallback:
                    raise HTTPException(status_code=502, detail="Provisor search unavailable and no local candidates found") from exc
                for candidate in fallback:
                    candidate["candidateSource"] = "local_fallback"
                return dictionary_candidates(db, product_id, fallback) if dictionary else fallback
        return product_catalog_candidates_for_product(
            db=db,
            product_id=product_id,
            platform=requested_platform,
            format_code=format_code or formatCode,
            limit=limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/competitors/code-mappings/product-catalog/auto-match")
def post_competitor_code_mappings_product_catalog_auto_match(
    payload: dict = Body(default={}),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="bulk auto-match requires admin")
    try:
        result = auto_match_product_catalog_code_mappings(
            db=db,
            platform=payload.get("source") or payload.get("platform") or "all",
            limit=int(payload.get("limit") or 100),
            created_by=current_user.username or "",
        )
        worker_ids = configured_worker_ids()
        if worker_ids is not None:
            reconcile_manual_matching_assignments(db, worker_ids)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/products/search")
def search_products_for_mapping(
    q: str = Query(..., min_length=1),
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    return find_products_for_mapping(db=db, q=q, limit=limit)


@app.post("/api/products", status_code=201)
def create_product(
    payload: CreateProductRequest,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    raw_sku = payload.sku.strip()
    name = payload.name.strip()
    manufacturer = (payload.manufacturer or "").strip()
    if not (1 <= len(raw_sku) <= 18 and raw_sku.isascii() and raw_sku.isdecimal()):
        raise HTTPException(status_code=422, detail="SKU должен содержать от 1 до 18 цифр")
    if not name or "\x00" in name:
        raise HTTPException(status_code=422, detail="Укажите корректное наименование товара")
    if "\x00" in manufacturer:
        raise HTTPException(status_code=422, detail="Укажите корректное наименование производителя")

    sku = normalize_sku(raw_sku)
    duplicate = "Товар с таким SKU уже существует"
    # Legacy codes can be stored in a different form but still map to the same SAP material.
    with db.scalars(select(Product.code).execution_options(yield_per=1000)) as codes:
        if any(normalize_sku(code) == sku for code in codes):
            raise HTTPException(status_code=409, detail=duplicate)

    product = Product(code=sku, name=name, cost=0)
    try:
        db.add(product)
        db.flush()
        result = {"productId": product.id, "sku": product.code, "name": product.name}
        if manufacturer:
            db.add(ProductExtra(product_id=product.id, manufacturer=manufacturer))
            result["manufacturer"] = manufacturer
        db.commit()
    except IntegrityError as exc:
        _raise_conflict_for_integrity_error(db, exc, duplicate)

    logger.info(
        "[CATALOG_PRODUCT_CREATED] product_id=%s sku=%s user_id=%s",
        result["productId"], result["sku"], current_user.id,
    )
    return result


@app.get("/api/vidman/review")
def get_vidman_review_queue(
    tier: str | None = Query(None),
    status: str = Query("unreviewed"),
    search: str = Query(""),
    manufacturer: str = Query(""),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    sort: str = Query("priority"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _ = current_user
    return list_review_queue(
        db,
        tier=tier,
        status=status,
        search=search,
        manufacturer=manufacturer,
        page=page,
        limit=limit,
        sort=sort,
    )


@app.get("/api/vidman/review/counters")
def get_vidman_review_counters(
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _ = current_user
    return review_counters(db)


@app.get("/api/vidman/review/internal-products/search")
def search_vidman_review_internal_products(
    q: str = Query("", min_length=1),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _ = current_user
    return search_vidman_internal_products(db, q=q, limit=limit)


@app.get("/api/vidman/internal-coverage")
def get_vidman_internal_coverage(
    tier: str | None = Query(None),
    search: str = Query(""),
    manufacturer: str = Query(""),
    review_status: str = Query("unreviewed"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    sort: str = Query("priority"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _ = current_user
    return list_internal_coverage(
        db,
        tier=tier,
        search=search,
        manufacturer=manufacturer,
        review_status=review_status,
        page=page,
        limit=limit,
        sort=sort,
    )


@app.get("/api/vidman/internal-coverage/counters")
def get_vidman_internal_coverage_counters(
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _ = current_user
    return internal_coverage_counters(db)


@app.get("/api/vidman/internal-coverage/{product_id}")
def get_vidman_internal_coverage_detail(
    product_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _ = current_user
    try:
        return internal_coverage_detail(db, product_id=product_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/vidman/internal-coverage/{product_id}/approve")
def post_vidman_internal_coverage_approve(
    product_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    canonical_id = payload.get("canonical_product_id") or payload.get("canonicalProductId")
    if not canonical_id:
        raise HTTPException(status_code=400, detail="canonical_product_id is required")
    try:
        match = approve_internal_coverage(
            db,
            product_id=product_id,
            canonical_product_id=int(canonical_id),
            actor=current_user.username or "",
        )
        return {
            "match": {
                "canonicalProductId": match.canonical_product_id,
                "productId": match.product_id,
                "status": match.status,
                "matchedBy": match.matched_by,
            }
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vidman/internal-coverage/{product_id}/reject-candidate")
def post_vidman_internal_coverage_reject_candidate(
    product_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    canonical_id = payload.get("canonical_product_id") or payload.get("canonicalProductId")
    if not canonical_id:
        raise HTTPException(status_code=400, detail="canonical_product_id is required")
    try:
        row = reject_internal_coverage_candidate(
            db,
            product_id=product_id,
            canonical_product_id=int(canonical_id),
            reason=str(payload.get("reason") or ""),
            actor=current_user.username or "",
        )
        return {"rejectedCandidate": {"canonicalProductId": row.canonical_product_id, "reason": row.reason}}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vidman/internal-coverage/{product_id}/mark-no-match")
def post_vidman_internal_coverage_mark_no_match(
    product_id: int,
    payload: dict = Body(default={}),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    try:
        decision = mark_internal_coverage_no_match(
            db,
            product_id=product_id,
            reason=str(payload.get("reason") or ""),
            actor=current_user.username or "",
        )
        return {"decision": {"productId": decision.product_id, "status": decision.status, "reason": decision.reason}}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/vidman/review/{canonical_id}")
def get_vidman_review_detail(
    canonical_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    _ = current_user
    try:
        return review_detail(db, canonical_product_id=canonical_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/vidman/review/{canonical_id}/approve")
def post_vidman_review_approve(
    canonical_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    product_id = payload.get("product_id") or payload.get("productId")
    if not product_id:
        raise HTTPException(status_code=400, detail="product_id is required")
    try:
        match = approve_review_match(
            db,
            canonical_product_id=canonical_id,
            product_id=int(product_id),
            actor=current_user.username or "",
        )
        return {"match": {"status": match.status, "productId": match.product_id, "matchedBy": match.matched_by}}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vidman/review/{canonical_id}/reject-candidate")
def post_vidman_review_reject_candidate(
    canonical_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    product_id = payload.get("product_id") or payload.get("productId")
    if not product_id:
        raise HTTPException(status_code=400, detail="product_id is required")
    try:
        row = reject_review_candidate(
            db,
            canonical_product_id=canonical_id,
            product_id=int(product_id),
            reason=str(payload.get("reason") or ""),
            actor=current_user.username or "",
        )
        return {"rejectedCandidate": {"productId": row.product_id, "reason": row.reason}}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vidman/review/{canonical_id}/mark-unmatched")
def post_vidman_review_mark_unmatched(
    canonical_id: int,
    payload: dict = Body(default={}),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    try:
        match = mark_review_unmatched(
            db,
            canonical_product_id=canonical_id,
            reason=str(payload.get("reason") or ""),
            actor=current_user.username or "",
        )
        return {"match": {"status": match.status, "productId": match.product_id, "matchedBy": match.matched_by}}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/competitor-items/search")
async def search_competitor_items_for_mapping(
    platform: str = Query("provisor"),
    q: str = Query(..., min_length=1),
    format_code: str | None = Query(None),
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        normalized_platform = platform_from_value(platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    pf = _price_format_for_mapping_request(db, format_code, current_user)
    price_format_id = int(pf.id) if pf is not None else None
    if normalized_platform == "provisor":
        db.rollback()
        try:
            return await official_external_search(db=db, query=q, limit=limit)
        except ProvisorGoodsError as exc:
            if not exc.fallback_allowed:
                raise HTTPException(status_code=502, detail="Provisor goods search was rejected") from exc
            logger.warning("Provisor official manual search failed; using local fallback: %s", exc)
            fallback = await run_in_threadpool(
                search_competitor_items_for_mapping_service,
                db=db,
                platform=normalized_platform,
                price_format_id=price_format_id,
                q=q,
                limit=limit,
            )
            for candidate in fallback:
                candidate["candidateSource"] = "local_fallback"
            return fallback
    return search_competitor_items_for_mapping_service(
        db=db,
        platform=normalized_platform,
        price_format_id=price_format_id,
        q=q,
        limit=limit,
    )


@app.get("/api/admin/matching-cache/status")
def get_admin_matching_cache_status(
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    return matching_cache_status(db=db)


@app.post("/api/admin/sap-provisor/source/import")
async def post_admin_sap_provisor_source_import(
    source_version: str = Form(..., alias="sourceVersion", min_length=1, max_length=128),
    plant: str = Form("", max_length=16),
    effective_date: date | None = Form(None, alias="effectiveDate"),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    """Import matching evidence only; this never invokes stock publication."""
    content = await _read_upload_limited(file, max_bytes=50 * 1024 * 1024)
    digest = hashlib.sha256(content).hexdigest()
    filename = str(file.filename or "").lower()
    try:
        if filename.endswith(".csv"):
            decoded = content.decode("utf-8-sig")
            records = list(csv.DictReader(io.StringIO(decoded)))
            rows = []
            for index, record in enumerate(records, start=2):
                material = str(record.get("sap_sku") or record.get("material") or record.get("sap_material_id") or "").strip()
                if not material:
                    raise ValueError(f"CSV row {index} has no SAP material")
                rows.append({
                    "material": material, "plant": plant, "lgort": "1000",
                    "raw": {
                        "materialText": record.get("sap_name") or record.get("sap_material_name") or "",
                        "manufacturer": record.get("sap_manufacturer") or "",
                        "historical_product_id": record.get("product_id") or "",
                    },
                })
            result = import_sap_matching_rows(
                db, rows=rows, source_version=source_version, source_type="historical_csv",
                plant=plant, lgort="1000", effective_date=effective_date,
                imported_by=current_user.username or "admin", payload_sha256=digest,
            )
        else:
            try:
                document = json.loads(content.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("matching source must be valid UTF-8 JSON or CSV") from exc
            if isinstance(document, dict):
                payload = parse_saved_balance_payload(document, requested_plant=plant or None, effective_date=effective_date)
                result = import_sap_matching_payload(
                    db, payload=payload, source_version=source_version, source_type="saved_getbalance",
                    imported_by=current_user.username or "admin", payload_sha256=digest,
                )
            elif isinstance(document, list) and all(isinstance(value, str) for value in document):
                rows = [{"material": value, "plant": plant, "lgort": "1000", "raw": {}} for value in document]
                result = import_sap_matching_rows(
                    db, rows=rows, source_version=source_version, source_type="historical_sku_list",
                    plant=plant, lgort="1000", effective_date=effective_date,
                    imported_by=current_user.username or "admin", payload_sha256=digest,
                )
            else:
                raise ValueError("unsupported matching-source JSON shape")
        db.commit()
        return result
    except (UnicodeDecodeError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise


@app.post("/api/admin/sap-provisor/source/refresh")
async def post_admin_sap_provisor_source_refresh(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    """Explicit SAP fetch for matching evidence only; never publishes branch stock."""
    try:
        plant = str(payload.get("plant") or "").strip()
        balance_date = date.fromisoformat(str(payload.get("effectiveDate") or ""))
        source_version = str(payload.get("sourceVersion") or f"getbalance-{balance_date.isoformat()}").strip()
        balance = await fetch_balance(settings, plant=plant, date_from=balance_date, date_to=balance_date)
        canonical = json.dumps({
            "plant": balance.plant, "effective_date": balance.effective_date.isoformat(),
            "items": [{"material": row.material, "plant": row.plant, "lgort": row.lgort,
                       "charge": row.charge, "quantity": str(row.quantity), "raw": row.raw}
                      for row in balance.items],
        }, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        result = import_sap_matching_payload(
            db, payload=balance, source_version=source_version, source_type="getbalance_refresh",
            imported_by=current_user.username or "admin", payload_sha256=hashlib.sha256(canonical).hexdigest(),
        )
        db.commit()
        return result
    except (ValueError, TimeoutError, httpx.HTTPError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise


@app.get("/api/admin/sap-provisor/unmatched")
def get_admin_sap_provisor_unmatched(
    q: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, alias="pageSize"),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    try:
        return list_unmatched_sap_products(db, q=q, page=page, page_size=page_size)
    except SapProvisorQueueUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/admin/sap-provisor/products/{product_id}/candidates")
async def get_admin_sap_provisor_candidates(
    product_id: int,
    limit: int = Query(10, ge=1, le=30),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    try:
        return await official_product_candidates(db=db, product_id=product_id, limit=limit)
    except ProvisorGoodsError as exc:
        db.rollback()
        raise HTTPException(
            status_code=502,
            detail="Не удалось получить кандидатов из официального каталога Provisor",
        ) from exc


@app.get("/api/admin/sap-provisor/search")
async def get_admin_sap_provisor_search(
    q: str = Query(..., min_length=1),
    limit: int = Query(30, ge=1, le=30),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    try:
        return await official_external_search(db=db, query=q, limit=limit)
    except ProvisorGoodsError as exc:
        db.rollback()
        raise HTTPException(
            status_code=502,
            detail="Поиск в официальном каталоге Provisor недоступен",
        ) from exc


@app.post("/api/admin/sap-provisor/mappings")
async def post_admin_sap_provisor_mapping(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    try:
        product_id = int(payload.get("productId"))
        goods_id = int(payload.get("goodsId"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Укажите товар SAP и Provisor Goods ID") from exc
    if product_id <= 0 or goods_id <= 0:
        raise HTTPException(status_code=400, detail="Укажите товар SAP и Provisor Goods ID")

    # Confirmation validates the selected identity against the official Goods
    # catalog again. A cached/local candidate is never sufficient for a write.
    db.rollback()
    try:
        candidates = await official_external_search(db=db, query=str(goods_id), limit=10)
    except ProvisorGoodsError as exc:
        raise HTTPException(
            status_code=502,
            detail="Не удалось подтвердить Goods ID в официальном каталоге Provisor",
        ) from exc
    candidate = next(
        (
            row
            for row in candidates
            if str(row.get("sourceExternalKey") or "") == str(goods_id)
            and str(row.get("sourceMatchKey") or "") == f"provisor:{goods_id}"
        ),
        None,
    )
    if candidate is None:
        raise HTTPException(status_code=422, detail="Goods ID не найден в официальном каталоге Provisor")
    try:
        return confirm_sap_provisor_mapping(
            db,
            product_id=product_id,
            candidate=candidate,
            username=current_user.username or "admin",
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise


@app.get("/api/manual-matching/workers")
def get_manual_matching_workers(
    db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user),
):
    if current_user.role != "admin":
        return {"workers": []}
    try:
        worker_ids = configured_worker_ids()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not worker_ids:
        return {"workers": []}
    rows = db.scalars(select(AppUser).where(AppUser.id.in_(worker_ids))).all()
    return {"workers": [
        {"id": row.id, "username": row.username, "displayName": row.display_name or row.username}
        for row in sorted(rows, key=lambda user: worker_ids.index(user.id))
    ]}


@app.post("/api/manual-matching/reconcile")
def post_manual_matching_reconcile(
    payload: dict = Body(default={}), db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="admin required")
    try:
        worker_ids = configured_worker_ids()
        if worker_ids is None:
            worker_ids = (int(payload["worker_a_id"]), int(payload["worker_b_id"]))
        return reconcile_manual_matching_assignments(db, worker_ids)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/manual-matching/assignments/{product_id}/reassign")
def post_manual_matching_reassign(
    product_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="admin required")
    worker_ids = configured_worker_ids()
    if worker_ids is None:
        raise HTTPException(status_code=409, detail="MANUAL_MATCHING_WORKER_IDS is not configured")
    try:
        new_owner_id = int(payload["assigned_user_id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="assigned_user_id is required") from exc
    if new_owner_id not in worker_ids:
        raise HTTPException(status_code=400, detail="assignee must be a configured worker")
    new_owner = db.get(AppUser, new_owner_id)
    if new_owner is None or not new_owner.is_active or new_owner.role not in {"pricing_manager", "pricing_lead"}:
        raise HTTPException(status_code=409, detail="configured assignee is not an active matching worker")
    row = db.scalar(select(ManualMatchingAssignment).where(
        ManualMatchingAssignment.product_id == product_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(status_code=404, detail="assignment not found")
    if row.status != "active" or not is_global_unmapped(db, product_id):
        raise HTTPException(status_code=409, detail="task is no longer active")
    row.assigned_user_id = new_owner_id
    row.assigned_at = now_kz_naive()
    row.updated_at = now_kz_naive()
    db.commit()
    return {"productId": product_id, "assignedUserId": new_owner_id}


@app.post("/api/competitors/code-mappings")
def create_competitor_code_mapping(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    request_started_at = time.perf_counter()
    stage_started_at = request_started_at
    try:
        platform = platform_from_value(payload.get("platform"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    status = str(payload.get("status") or "mapped").strip().lower()
    if status not in {"mapped", "review", "unmapped", "rejected"}:
        raise HTTPException(status_code=400, detail="status must be mapped, review, unmapped or rejected")
    dictionary = payload.get("dictionaryMatch") is True
    transfer = payload.get("transferFromProductId")
    if "transferFromProductId" in payload:
        require_admin_access(current_user)
        if type(transfer) is not int or transfer <= 0 or dictionary or platform != "provisor" or status != "mapped":
            raise HTTPException(status_code=422, detail="A transfer requires the current owner of a mapped Provisor Goods ID")
    if dictionary:
        require_admin_access(current_user)
        if platform != "provisor" or status != "mapped":
            raise HTTPException(status_code=422, detail="Dictionary matching requires a confirmed Provisor candidate")
    elif str(payload.get("sourceMatchKey") or payload.get("source_match_key") or "").startswith(CATALOG_PREFIX):
        raise HTTPException(status_code=422, detail="Dictionary mapping requires dictionaryMatch")
    if (dictionary or transfer is not None) and db.get_bind().dialect.name == "sqlite":
        # SQLite has no row locks. Reserve the writer before reading mapping ownership.
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    pf = _price_format_for_mapping_request(
        db,
        payload.get("formatCode") or payload.get("format_code"),
        current_user if isinstance(current_user, AppUser) else None,
    )
    _ensure_mapping_item_format_access(db, payload.get("itemId") or payload.get("item_id"), int(pf.id) if pf is not None else None)
    product = None
    product_id_value = payload.get("ourProductId") or payload.get("productId") or payload.get("our_product_id")
    product_id = int(product_id_value) if product_id_value not in (None, "") else None
    goods_id = None
    _mapping_confirm_timing(
        "request_validation_permission_checks",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
    )

    stage_started_at = time.perf_counter()
    if status in {"mapped", "review"} or (current_user.role != "admin" and status in {"rejected", "unmapped"}):
        if product_id is None:
            raise HTTPException(status_code=400, detail="productId is required for a manual task decision")
        product = db.get(Product, product_id)
        if product is None:
            if transfer is not None:
                raise HTTPException(status_code=409, detail="Replacement SKU no longer exists")
            raise HTTPException(status_code=404, detail="product not found")
    _mapping_confirm_timing(
        "product_lookup",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=1 if product is not None else 0,
    )

    stage_started_at = time.perf_counter()
    source_payload = _code_mapping_source_payload(payload, platform, db)
    dictionary_goods_id = None
    dictionary_row = dictionary and (payload.get("itemId") or payload.get("item_id")) not in (None, "")
    if dictionary and not dictionary_row:
        source_payload = dictionary_mapping_source(db, payload, source_payload, product)
        dictionary_goods_id = int(source_payload["source_match_key"].removeprefix(CATALOG_PREFIX))
    elif platform == "provisor":
        goods_id = provisor_goods_id_from_mapping_keys(
            source_external_key=source_payload.get("source_external_key"),
            source_match_key_value=source_payload.get("source_match_key"),
        )
    canonical_key = f"provisor:{goods_id}"
    if transfer is not None and (
        goods_id is None or transfer == product_id
        or source_payload.get("source_match_key") != canonical_key
    ):
        raise HTTPException(status_code=422, detail="A transfer requires a canonical Provisor mapping and distinct SKUs")
    if transfer is not None and (payload.get("sourceMatchKey") or payload.get("source_match_key")) != canonical_key:
        raise HTTPException(status_code=409, detail="Provisor Goods ID changed after confirmation")
    _mapping_confirm_timing(
        "source_payload_lookup",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
    )

    stage_started_at = time.perf_counter()
    assignment = (
        lock_manual_matching_task(
            db, product_id, current_user, require_unmapped=current_user.role != "admin",
            provisor_goods_id=(goods_id or dictionary_goods_id) if status == "mapped" else None,
        )
        if product_id is not None else None
    )
    _mapping_confirm_timing(
        "manual_task_lock_permission_checks",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=1 if assignment is not None else 0,
    )

    if dictionary:
        if dictionary_row:
            source_payload = dictionary_mapping_source(db, payload, source_payload, product)
        existing = check_dictionary_mapping_conflict(db, product, source_payload)
        if existing is not None:
            data = mapping_to_dict(existing, product, db.get(ProductExtra, product.id))
            data["touchedItems"] = 0
            return data

    stage_started_at = time.perf_counter()
    existing_mappings = db.scalars(select(CompetitorCodeMapping).where(
        CompetitorCodeMapping.platform == platform,
        CompetitorCodeMapping.source_match_key == str(source_payload.get("source_match_key") or ""),
    ).limit(2).with_for_update().execution_options(populate_existing=True)).all()
    existing_mapping = next(iter(existing_mappings), None)
    _mapping_confirm_timing(
        "existing_mapping_lookup_for_update",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=1 if existing_mapping is not None else 0,
    )
    if current_user.role != "admin" and existing_mapping is not None and existing_mapping.our_product_id not in (None, int(product_id)):
        raise HTTPException(status_code=409, detail="source item is already mapped to another product")

    product_goods_id_updated = 0
    if not dictionary and platform == "provisor" and status == "mapped" and goods_id is not None:
        if transfer is not None:
            previous = db.get(Product, transfer, populate_existing=True)
            if (
                previous is None or len(existing_mappings) != 1 or existing_mapping.status != "mapped"
                or existing_mapping.our_product_id != transfer or previous.provisor_goods_id != goods_id
                or product.provisor_goods_id is not None
                or db.scalar(select(CompetitorCodeMapping.id).where(
                    CompetitorCodeMapping.platform == "provisor",
                    CompetitorCodeMapping.source_match_key == f"provisor:catalog:{goods_id}",
                    CompetitorCodeMapping.status == "mapped",
                    CompetitorCodeMapping.our_product_id != product_id,
                ).limit(1)) is not None
            ):
                raise HTTPException(status_code=409, detail="Provisor Goods ID ownership changed or another approval conflicts")
            previous.provisor_goods_id = None
            existing_mapping.our_product_id = product_id
        try:
            assign_primary_goods_id(db, product, goods_id, name=source_payload.get("source_name"))
        except ValueError as exc:
            if transfer is not None:
                db.rollback()
            elif (
                current_user.role == "admin" and len(existing_mappings) == 1
                and existing_mapping.status == "mapped" and existing_mapping.our_product_id not in (None, product_id)
                and source_payload.get("source_match_key") == canonical_key
            ):
                owner = db.get(Product, existing_mapping.our_product_id)
                if owner is not None and owner.provisor_goods_id == goods_id and product.provisor_goods_id is None:
                    raise HTTPException(status_code=409, detail={
                        "message": str(exc), "transferFromProductId": owner.id,
                        "ownerSku": owner.code, "targetSku": product.code, "goodsId": str(goods_id),
                    }) from exc
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        product_goods_id_updated = 1

    stage_started_at = time.perf_counter()
    row = upsert_code_mapping(
        db=db,
        platform=platform,
        product=product,
        source_payload=source_payload,
        status=status,
        confidence=payload.get("confidence", 100),
        created_by=current_user.username or "",
    )
    _mapping_confirm_timing(
        "mapping_upsert",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=1,
    )

    stage_started_at = time.perf_counter()
    _mapping_confirm_timing(
        "product_provisor_goods_id_update",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=product_goods_id_updated,
    )

    stage_started_at = time.perf_counter()
    db.flush()
    _mapping_confirm_timing(
        "flush_mapping_and_product",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
    )

    stage_started_at = time.perf_counter()
    try:
        touched = 0 if status == "review" else apply_mapping_to_matching_items(
            db=db, mapping=row, product=product, clear=status == "unmapped"
        )
    except ValueError as exc:
        if transfer is not None:
            db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _mapping_confirm_timing(
        "apply_mapping_to_matching_items",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=touched,
    )

    stage_started_at = time.perf_counter()
    if status == "mapped":
        complete_manual_matching_task(assignment, current_user)
    _mapping_confirm_timing(
        "complete_manual_matching_task",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=1 if assignment is not None and status == "mapped" else 0,
    )

    stage_started_at = time.perf_counter()
    db.flush()
    _mapping_confirm_timing(
        "flush_before_commit",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
    )

    stage_started_at = time.perf_counter()
    db.commit()
    _mapping_confirm_timing(
        "commit",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=touched,
    )

    stage_started_at = time.perf_counter()
    db.refresh(row)
    extra = db.get(ProductExtra, product.id) if product is not None else None
    data = mapping_to_dict(row, product, extra)
    data["touchedItems"] = touched
    _mapping_confirm_timing(
        "response_refresh_and_serialization",
        stage_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=touched,
    )
    _mapping_confirm_timing(
        "total_request",
        request_started_at,
        platform=platform,
        product_id=product_id,
        goods_id=goods_id,
        affected_rows=touched,
    )
    return data


@app.post("/api/competitors/code-mappings/{mapping_id}/unmap")
def unmap_competitor_code_mapping(
    mapping_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
    format_code: str | None = Query(None),
):
    _price_format_for_mapping_request(db, format_code, current_user if isinstance(current_user, AppUser) else None)
    row = db.get(CompetitorCodeMapping, mapping_id)
    if row is None:
        raise HTTPException(status_code=404, detail="mapping not found")
    if row.status != "mapped" or row.our_product_id is None:
        raise HTTPException(status_code=409, detail="mapping is no longer active")
    assignment = lock_manual_matching_task(db, int(row.our_product_id), current_user, require_unmapped=False)
    product_id = int(row.our_product_id)
    db.refresh(row)
    if row.status != "mapped" or row.our_product_id != product_id:
        raise HTTPException(status_code=409, detail="mapping changed concurrently")
    try:
        platform_from_value(row.platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    mapped_product = db.get(Product, row.our_product_id) if row.our_product_id else None
    if (
        row.platform == "provisor"
        and mapped_product is not None
        and str(mapped_product.provisor_goods_id or "") == str(row.source_external_key or "")
    ):
        mapped_product.provisor_goods_id = None
    row.status = "unmapped"
    row.our_product_id = None
    row.our_sku = ""
    row.confidence = None
    row.approved_at = None
    row.updated_at = now_kz_naive()
    try:
        touched = apply_mapping_to_matching_items(db=db, mapping=row, product=None, clear=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.flush()
    if is_global_unmapped(db, product_id):
        reopen_manual_matching_task(assignment)
    db.commit()
    db.refresh(row)
    data = mapping_to_dict(row)
    data["touchedItems"] = touched
    return data


@app.post("/api/competitors/code-mappings/{mapping_id}/reject")
def reject_competitor_code_mapping(
    mapping_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
    format_code: str | None = Query(None),
    task_product_id: int | None = Query(None),
):
    _price_format_for_mapping_request(db, format_code, current_user if isinstance(current_user, AppUser) else None)
    row = db.get(CompetitorCodeMapping, mapping_id)
    if row is None:
        raise HTTPException(status_code=404, detail="mapping not found")
    product_id = int(row.our_product_id or task_product_id or 0)
    if current_user.role != "admin" and not product_id:
        raise HTTPException(status_code=409, detail="task product id is required")
    assignment = lock_manual_matching_task(
        db, product_id, current_user, require_unmapped=row.status != "mapped",
    ) if product_id else None
    db.refresh(row)
    if row.status == "rejected" or (row.our_product_id is not None and row.our_product_id != product_id):
        raise HTTPException(status_code=409, detail="mapping changed concurrently")
    try:
        platform_from_value(row.platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    row.status = "rejected"
    row.our_product_id = None
    row.our_sku = ""
    row.confidence = None
    row.approved_at = None
    row.updated_at = now_kz_naive()
    try:
        touched = apply_mapping_to_matching_items(db=db, mapping=row, product=None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.flush()
    if product_id and is_global_unmapped(db, product_id):
        reopen_manual_matching_task(assignment)
    db.commit()
    db.refresh(row)
    data = mapping_to_dict(row)
    data["touchedItems"] = touched
    return data


@app.get("/api/pricing-rules/markup-templates")
def get_markup_templates(db: Session = Depends(get_db)):
    return list_templates(db=db, kind="markup")


@app.post("/api/pricing-rules/markup-templates")
def create_markup_template(payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return template_to_dict(upsert_template(db=db, kind="markup", payload=payload), "markup")
    except IntegrityError as e:
        _raise_conflict_for_integrity_error(db, e, "template code already exists")
    except ValueError as e:
        _raise_value_error(e)


@app.patch("/api/pricing-rules/markup-templates/{template_id}")
def patch_markup_template(template_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        _acquire_price_format_config_locks_or_409(db, _price_format_ids_for_shared_config(db, "markup", template_id))
        return template_to_dict(upsert_template(db=db, kind="markup", template_id=template_id, payload=payload), "markup")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/pricing-rules/markup-templates/{template_id}/copy")
def copy_markup_template_endpoint(template_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return template_to_dict(copy_template(db=db, kind="markup", template_id=template_id), "markup")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/pricing-rules/bend-templates")
def get_bend_templates(db: Session = Depends(get_db)):
    return list_templates(db=db, kind="bend")


@app.post("/api/pricing-rules/bend-templates")
def create_bend_template(payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return template_to_dict(upsert_template(db=db, kind="bend", payload=payload), "bend")
    except IntegrityError as e:
        _raise_conflict_for_integrity_error(db, e, "template code already exists")
    except ValueError as e:
        _raise_value_error(e)


@app.patch("/api/pricing-rules/bend-templates/{template_id}")
def patch_bend_template(template_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        _acquire_price_format_config_locks_or_409(db, _price_format_ids_for_shared_config(db, "bend", template_id))
        return template_to_dict(upsert_template(db=db, kind="bend", template_id=template_id, payload=payload), "bend")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/pricing-rules/bend-templates/{template_id}/copy")
def copy_bend_template_endpoint(template_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return template_to_dict(copy_template(db=db, kind="bend", template_id=template_id), "bend")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/pricing-rules/no-competitor-templates")
def get_no_competitor_templates(db: Session = Depends(get_db)):
    return list_templates(db=db, kind="no_competitor")


@app.post("/api/pricing-rules/no-competitor-templates")
def create_no_competitor_template(payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return template_to_dict(upsert_template(db=db, kind="no_competitor", payload=payload), "no_competitor")
    except IntegrityError as e:
        _raise_conflict_for_integrity_error(db, e, "template code already exists")
    except ValueError as e:
        _raise_value_error(e)


@app.patch("/api/pricing-rules/no-competitor-templates/{template_id}")
def patch_no_competitor_template(template_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        _acquire_price_format_config_locks_or_409(db, _price_format_ids_for_shared_config(db, "no_competitor", template_id))
        return template_to_dict(upsert_template(db=db, kind="no_competitor", template_id=template_id, payload=payload), "no_competitor")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/pricing-rules/no-competitor-templates/{template_id}/copy")
def copy_no_competitor_template_endpoint(template_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return template_to_dict(copy_template(db=db, kind="no_competitor", template_id=template_id), "no_competitor")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/pricing-rules/rounding-rules")
def get_rounding_rules(db: Session = Depends(get_db)):
    return list_rounding_rules(db=db)


@app.post("/api/pricing-rules/rounding-rules")
def create_rounding_rule(payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return rounding_to_dict(upsert_rounding_rule(db=db, payload=payload))
    except IntegrityError as e:
        _raise_conflict_for_integrity_error(db, e, "rounding rule code already exists")
    except ValueError as e:
        _raise_value_error(e)


@app.patch("/api/pricing-rules/rounding-rules/{rule_id}")
def patch_rounding_rule(rule_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        _acquire_price_format_config_locks_or_409(db, _price_format_ids_for_shared_config(db, "rounding", rule_id))
        return rounding_to_dict(upsert_rounding_rule(db=db, rule_id=rule_id, payload=payload))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/pricing-rules")
def get_pricing_rules(db: Session = Depends(get_db)):
    return list_pricing_rules(db=db)


@app.post("/api/pricing-rules")
def create_pricing_rule(payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        copy_from_rule_id = payload.get("copyFromRuleId") or payload.get("copy_from_rule_id")
        if copy_from_rule_id not in (None, "", "none"):
            return pricing_rule_to_dict(copy_pricing_rule(db=db, rule_id=int(copy_from_rule_id), payload=payload))
        return pricing_rule_to_dict(upsert_pricing_rule(db=db, payload=payload))
    except IntegrityError as e:
        _raise_conflict_for_integrity_error(db, e, "pricing rule code already exists")
    except ValueError as e:
        _raise_value_error(e)


@app.get("/api/pricing-rules/{rule_id}")
def get_pricing_rule_endpoint(rule_id: int, db: Session = Depends(get_db)):
    try:
        return pricing_rule_to_dict(get_pricing_rule(db=db, rule_id=rule_id))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/api/pricing-rules/{rule_id}")
def patch_pricing_rule(rule_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        _acquire_price_format_config_locks_or_409(db, _price_format_ids_for_rule(db, rule_id))
        return pricing_rule_to_dict(upsert_pricing_rule(db=db, rule_id=rule_id, payload=payload))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/pricing-rules/{rule_id}")
def delete_pricing_rule_endpoint(rule_id: int, db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        _acquire_price_format_config_locks_or_409(db, _price_format_ids_for_rule(db, rule_id))
        delete_pricing_rule(db=db, rule_id=rule_id)
        return {"status": "ok"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/pricing-rules/{rule_id}/copy")
def copy_pricing_rule_endpoint(rule_id: int, payload: dict = Body(default={}), db: Session = Depends(get_db), current_user: AppUser = Depends(require_write_access)):
    try:
        return pricing_rule_to_dict(copy_pricing_rule(db=db, rule_id=rule_id, payload=payload))
    except ValueError as e:
        detail = str(e)
        raise HTTPException(status_code=404 if "not found" in detail else 400, detail=detail)


@app.post("/api/price-formats/{format_code}/pricing-rule")
def apply_pricing_rule_endpoint(
    format_code: str,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    try:
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
        if pf is not None:
            _ensure_price_format_access(pf, current_user)
            _acquire_price_format_config_locks_or_409(db, [int(pf.id)])
        return apply_pricing_rule_to_format(db=db, format_code=format_code, rule_id=int(payload.get("pricingRuleId")))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/references/types")
def get_reference_types():
    return REFERENCE_TYPES


@app.get("/api/references/branches")
def get_reference_branches(current_user: AppUser = Depends(get_current_user)):
    if can_see_all_branches(current_user):
        return USER_SELECTABLE_BRANCHES
    ids = assigned_branch_ids(current_user)
    return [
        row
        for row in USER_SELECTABLE_BRANCHES
        if str(row["id"]) in ids or user_can_access_branch(current_user, str(row["id"]), str(row["name"]))
    ]


@app.get("/api/references/sap/plants")
def get_reference_sap_plants(current_user: AppUser = Depends(get_current_user)):
    branch_map = configured_branch_map(settings)
    return [
        {
            "plant": row.plant,
            "name": row.name,
            "branchId": branch_map.get(row.plant, ""),
            "lgort": "1000",
            "enabled": bool(settings.sap_balance_enabled),
            "canRefresh": bool(settings.sap_balance_enabled and current_user.role == ROLE_ADMIN),
            "offlineImportEnabled": bool(
                settings.sap_offline_import_enabled and current_user.role == ROLE_ADMIN
            ),
        }
        for row in SAP_PLANTS
        if can_see_all_branches(current_user)
        or user_can_access_branch(current_user, branch_map.get(row.plant, ""), row.name)
    ]


@app.post("/api/references/sap/refresh")
async def post_reference_sap_refresh(
    plant: str = Query(..., min_length=4, max_length=4),
    effective_date: date | None = Query(None),
    force_manual_override: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    if not settings.sap_balance_enabled:
        raise HTTPException(status_code=503, detail="SAP GetBalance integration is disabled")
    try:
        branch_id = branch_id_for_plant(settings, plant)
        _ensure_reference_branch_access(current_user, branch_id)
        balance_date = effective_date or now_kz_naive().date()
        active = active_parser_refresh_job(db, sources=("sap",))
        if active is not None:
            raise HTTPException(status_code=409, detail="SAP GetBalance refresh is already queued or running")
        job = create_queued_sap_balance_job(
            db,
            plants=[plant],
            effective_date=balance_date.isoformat(),
            requested_by=current_user.username or "SAP manual refresh",
            force_manual_override=force_manual_override,
        )
        return refresh_job_to_status(job)
    except HTTPException:
        raise
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))


def _decode_saved_sap_payload(content: bytes, *, plant: str, effective_date: date | None):
    try:
        document = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("saved SAP payload must be valid UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise ValueError("saved SAP payload must be a JSON object")
    return parse_saved_balance_payload(document, requested_plant=plant, effective_date=effective_date)


@app.post("/api/references/sap/catalog-preview")
async def post_reference_sap_catalog_preview(
    plant: str = Form(..., min_length=4, max_length=4),
    effective_date: date | None = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    """Read-only catalog preview for a saved GetBalance payload; never contacts SAP."""
    if not settings.sap_offline_import_enabled:
        raise HTTPException(status_code=503, detail="offline SAP import is disabled")
    try:
        branch_id = branch_id_for_plant(settings, plant)
        _ensure_reference_branch_access(current_user, branch_id)
        content = await _read_upload_limited(file, max_bytes=50 * 1024 * 1024)
        payload = _decode_saved_sap_payload(content, plant=plant, effective_date=effective_date)
        preview = preview_sap_catalog_registration(db, payload)
        return {
            **preview.as_dict(),
            "plant": plant,
            "branchId": branch_id,
            "effectiveDate": payload.effective_date.isoformat(),
            "rawRowCount": payload.raw_row_count,
            "payloadSha256": hashlib.sha256(content).hexdigest(),
            "requiresApproval": bool(preview.missing),
            "publicationPerformed": False,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/references/sap/import-payload")
async def post_reference_sap_import_payload(
    plant: str = Form(..., min_length=4, max_length=4),
    effective_date: date | None = Form(None),
    approve_catalog_registration: bool = Form(False),
    expected_sha256: str = Form(..., min_length=64, max_length=64),
    force_manual_override: bool = Form(False),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_admin_access),
):
    """Explicitly approved offline publication. This endpoint never calls SAP."""
    if not settings.sap_offline_import_enabled:
        raise HTTPException(status_code=503, detail="offline SAP import is disabled")
    try:
        branch_id = branch_id_for_plant(settings, plant)
        _ensure_reference_branch_access(current_user, branch_id)
        content = await _read_upload_limited(file, max_bytes=50 * 1024 * 1024)
        actual_sha256 = hashlib.sha256(content).hexdigest()
        if actual_sha256 != expected_sha256.strip().lower():
            raise ValueError("saved SAP payload changed after preview; preview it again")
        payload = _decode_saved_sap_payload(content, plant=plant, effective_date=effective_date)
        preview = preview_sap_catalog_registration(db, payload)
        if preview.missing and not approve_catalog_registration:
            raise ValueError(
                f"explicit approval is required to create {len(preview.missing)} internal Products"
            )
        imported = import_sap_balance_payload(
            db,
            branch_id=branch_id,
            payload=payload,
            user_name=current_user.username or "SAP saved payload operator",
            manual_precedence_hours=settings.sap_manual_precedence_hours,
            force=force_manual_override,
            approve_catalog_registration=approve_catalog_registration,
            payload_sha256=actual_sha256,
        )
        if imported.status != "success":
            raise HTTPException(status_code=409, detail=imported.error or "SAP stock publication failed")
        assignment_result = None
        worker_ids = configured_worker_ids()
        if worker_ids is not None:
            assignment_result = reconcile_manual_matching_assignments(db, worker_ids)
        return {
            "job": import_job_to_dict(imported),
            "plant": plant,
            "branchId": branch_id,
            "payloadSha256": actual_sha256,
            "catalogCreatedProductCount": len(preview.missing),
            "matchingAssignments": assignment_result,
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/references/sap/status")
def get_reference_sap_status(
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    rows = db.execute(
        select(RefreshJob)
        .where(RefreshJob.source_type == "sap")
        .order_by(RefreshJob.id.desc())
        .limit(limit)
    ).scalars().all()
    branch_map = configured_branch_map(settings)
    result = []
    for row in rows:
        try:
            metadata = json.loads(row.metadata_json or "{}")
        except Exception:
            metadata = {}
        plants = [str(value) for value in metadata.get("plants", [])] if isinstance(metadata, dict) else []
        if not can_see_all_branches(current_user) and not any(
            user_can_access_branch(
                current_user,
                branch_map.get(plant, ""),
                next((item.name for item in SAP_PLANTS if item.plant == plant), ""),
            )
            for plant in plants
        ):
            continue
        result.append(refresh_job_to_status(row))
    return result


@app.get("/api/references/status")
def get_reference_status(db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user)):
    rows = list_reference_statuses(db=db)
    return [
        row for row in rows
        if user_can_access_branch(current_user, str(row.get("branchId") or ""), str(row.get("branchName") or ""))
    ]


@app.get("/api/references/readiness-matrix")
def get_reference_readiness_matrix(db: Session = Depends(get_db), current_user: AppUser = Depends(get_current_user)):
    matrix = reference_readiness_matrix(db=db)
    matrix["rows"] = [
        row for row in matrix["rows"]
        if user_can_access_branch(current_user, str(row.get("branchId") or ""), str(row.get("branchName") or ""))
    ]
    return matrix


@app.get("/api/references/imports")
def get_reference_imports(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    rows = list_reference_imports(db=db, limit=limit)
    if can_see_all_branches(current_user):
        return rows
    allowed = assigned_branch_ids(current_user)
    out = []
    for row in rows:
        try:
            branch_ids = set(json.loads(row.get("branchIds") or "[]"))
        except Exception:
            branch_ids = set()
        if branch_ids & allowed:
            out.append(row)
    return out


@app.get("/api/references/template")
def download_reference_template(
    data_type: str = Query(..., min_length=1),
    current_user: AppUser = Depends(get_current_user),
):
    try:
        content = build_reference_template(data_type)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    filename = quote(reference_template_filename(data_type))
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


def _ensure_reference_branch_access(current_user: AppUser, submitted_branch: object) -> str:
    canonical_id = canonical_branch_id(submitted_branch)
    display_name = branch_display_name(canonical_id)
    if can_see_all_branches(current_user):
        return canonical_id
    if not user_can_access_branch(current_user, canonical_id, display_name):
        raise HTTPException(status_code=403, detail="branch is not assigned to current user")
    return canonical_id


def _authorized_reference_branch_ids(current_user: AppUser, branch_ids: str) -> list[str]:
    branches = [
        _ensure_reference_branch_access(current_user, branch_id)
        for branch_id in [x.strip() for x in branch_ids.split(",") if x.strip()]
    ]
    return list(dict.fromkeys(branch for branch in branches if branch))


@app.post("/api/references/import")
async def post_reference_import(
    data_type: str = Query(..., min_length=1),
    branch_ids: str = Query(..., min_length=1),
    user_name: str = Query("UI"),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="empty file")
    branches = _authorized_reference_branch_ids(current_user, branch_ids)
    try:
        if data_type in RATING_DATA_TYPES:
            return import_top_rating_excel(
                db=db,
                data_type=data_type,
                branch_ids=branches,
                content=content,
                filename=file.filename or "reference.xlsx",
                user_name=current_user.username or user_name,
            )
        row = import_reference_excel(
            db=db,
            data_type=data_type,
            branch_ids=branches,
            content=content,
            filename=file.filename or "reference.xlsx",
            user_name=current_user.username or user_name,
        )
        return import_job_to_dict(row)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/references/import/batch")
async def post_reference_batch_import(
    data_types: str = Form(..., min_length=1),
    branch_ids: str = Form(..., min_length=1),
    user_name: str = Form("UI"),
    source_type: str = Form("excel"),
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    selected_types = [x.strip() for x in data_types.split(",") if x.strip()]
    branches = _authorized_reference_branch_ids(current_user, branch_ids)
    if not selected_types:
        raise HTTPException(status_code=400, detail="data_types is required")
    if len(selected_types) != len(files):
        raise HTTPException(status_code=400, detail="files count must match data_types count")

    payloads: list[ReferenceFilePayload] = []
    for data_type, file in zip(selected_types, files):
        content = await file.read()
        if not content:
            raise HTTPException(status_code=400, detail=f"empty file for {data_type}")
        payloads.append(
            ReferenceFilePayload(
                data_type=data_type,
                filename=file.filename or f"{data_type}.xlsx",
                content=content,
            )
        )

    try:
        source = make_reference_source(source_type, payloads)
        return import_reference_batch(db=db, source=source, selected_branch_ids=branches, user_name=current_user.username or user_name)
    except NotImplementedError as e:
        raise HTTPException(status_code=501, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/price-source-accounts")
def get_price_source_accounts(db: Session = Depends(get_db)):
    rows = (
        db.execute(select(PriceSourceAccount).order_by(PriceSourceAccount.source_type.asc(), PriceSourceAccount.login.asc()))
        .scalars()
        .all()
    )
    return [account_to_dict(row) for row in rows]


@app.get("/api/provisor/accounts")
def get_provisor_accounts(db: Session = Depends(get_db)):
    price_list_counts = dict(
        db.execute(
            select(CompetitorPriceList.account_id, func.count(func.distinct(CompetitorPriceList.source_key)))
            .where(CompetitorPriceList.source_type == "provisor")
            .where(CompetitorPriceList.account_id != "")
            .group_by(CompetitorPriceList.account_id)
        ).all()
    )
    rows = (
        db.execute(
            select(PriceSourceAccount)
            .where(PriceSourceAccount.source_type == "provisor")
            .where(PriceSourceAccount.is_active.is_(True))
            .order_by(PriceSourceAccount.login.asc())
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": row.id,
            "login": row.login,
            "status": row.status or "not_checked",
            "price_list_count": int(price_list_counts.get(str(row.id)) if price_list_counts.get(str(row.id)) is not None else row.price_lists_count or 0),
            "last_success_at": row.last_success_at.isoformat() if row.last_success_at else None,
            "run_in_morning_pipeline": bool(row.run_in_morning_pipeline),
        }
        for row in rows
    ]


@app.put("/api/price-source-accounts/{account_id}/morning-pipeline")
def set_price_source_account_morning_pipeline(
    account_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    row = db.get(PriceSourceAccount, account_id)
    if row is None:
        raise HTTPException(status_code=404, detail="account not found")
    if row.source_type != "provisor":
        raise HTTPException(status_code=400, detail="morning pipeline supports Provisor accounts only")
    enabled = bool(payload.get("enabled"))
    if enabled and not row.is_active:
        raise HTTPException(status_code=409, detail="inactive account cannot join morning pipeline")
    row.run_in_morning_pipeline = enabled
    row.updated_at = now_kz_naive()
    db.commit()
    db.refresh(row)
    return account_to_dict(row)


@app.post("/api/parser-daily-run/run-now", status_code=202)
def run_parser_daily_pipeline_now(
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    row, created = create_or_get_daily_run(
        db,
        business_date=current_business_date(settings),
        requested_by=current_user.username or str(current_user.id),
        trigger_source="manual",
    )
    return {**daily_run_to_dict(row, db), "created": created}


@app.get("/api/parser-daily-run/current")
def get_current_parser_daily_pipeline(
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    row = db.execute(
        select(ParserDailyRun)
        .where(ParserDailyRun.business_date == current_business_date(settings))
        .order_by(ParserDailyRun.id.desc())
    ).scalars().first()
    return daily_run_to_dict(row, db)


@app.get("/api/parser-daily-run/{run_id}")
def get_parser_daily_pipeline(
    run_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    row = db.get(ParserDailyRun, run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="daily parser run not found")
    return daily_run_to_dict(row, db)


@app.post("/api/price-source-accounts")
def create_price_source_account(payload: dict = Body(...), db: Session = Depends(get_db)):
    try:
        row = upsert_account(
            db=db,
            source_type=str(payload.get("sourceType") or payload.get("source_type") or "").strip(),
            login=str(payload.get("login") or "").strip(),
            password=str(payload.get("password") or ""),
            config=payload.get("config") if isinstance(payload.get("config"), dict) else {},
        )
        return account_to_dict(row)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/price-source-accounts/{account_id}/test")
async def test_price_source_account(
    account_id: int,
    format_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    operation = "price_source_account_test"
    started_at = time.perf_counter()
    _timing(operation, "start", started_at)
    try:
        logger.info("POST /api/price-source-accounts/%s/test format_code=%s", account_id, format_code)
        row = await test_account_connection(db=db, account_id=account_id, price_format_code=format_code)
        _timing(operation, "finish", started_at)
        _timing(operation, "total_ms", started_at)
        payload = account_to_dict(row)
        logger.info(
            "Price source account test response: account_id=%s sourceType=%s status=%s priceListsCount=%s statusMessage=%s",
            payload.get("id"),
            payload.get("sourceType"),
            payload.get("status"),
            payload.get("priceListsCount"),
            payload.get("statusMessage"),
        )
        return payload
    except ValueError as e:
        logger.exception("[TIMING] operation=%s step=exception elapsed_ms=%s", operation, round((time.perf_counter() - started_at) * 1000, 2))
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("[TIMING] operation=%s step=exception elapsed_ms=%s", operation, round((time.perf_counter() - started_at) * 1000, 2))
        logger.exception("Price source account test endpoint failed: account_id=%s format_code=%s", account_id, format_code)
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/price-source-accounts/{account_id}")
def delete_price_source_account(account_id: int, db: Session = Depends(get_db)):
    row = db.get(PriceSourceAccount, account_id)
    if row is None:
        raise HTTPException(status_code=404, detail="account not found")
    row.is_active = False
    row.updated_at = now_kz_naive()
    db.commit()
    return {"status": "ok"}


@app.post("/api/price-formats/{format_code}/competitor-price-lists/selection")
async def post_competitor_price_list_selection(format_code: str, payload: dict = Body(...), db: Session = Depends(get_db)):
    operation = f"competitor_price_list_selection:{format_code}"
    selection_started_at = time.perf_counter()
    _timing(operation, "start_selection/rebuild", selection_started_at)
    ids_raw = payload.get("selectedIds") or []
    if not isinstance(ids_raw, list):
        raise HTTPException(status_code=400, detail="selectedIds must be list[int]")
    selected_ids: list[int] = []
    for x in ids_raw:
        try:
            selected_ids.append(int(x))
        except Exception:
            raise HTTPException(status_code=400, detail="selectedIds must be list[int]")

    coefficients: dict[int, float] = {}
    coeff_raw = payload.get("coefficients")
    if isinstance(coeff_raw, dict):
        for key, value in coeff_raw.items():
            try:
                coefficients[int(key)] = float(value)
            except Exception:
                continue

    existing = get_active_job(db=db, job_type="generate_price", format_code=format_code)
    if existing is not None:
        return {"job_id": existing.id, "status": existing.status, "message": "Такая задача уже выполняется"}
    refresh_job = _get_any_active_refresh_job(db=db, format_code=format_code)
    if refresh_job is not None:
        raise HTTPException(status_code=409, detail="данные ещё не готовы: дождитесь завершения обновления прайсов")

    try:
        price_format_id = save_selected_competitor_price_lists_only(
            db=db,
            price_format_code=format_code,
            selected_ids=selected_ids,
            coefficients=coefficients,
        )
        job = create_job(
            db=db,
            job_type="generate_price",
            format_code=format_code,
            price_format_id=price_format_id,
            message="Создана задача формирования прайса",
        )
        schedule_job(
            job.id,
            lambda job_db, job_row: _run_generate_price_job(job_db, job_row, price_format_id=price_format_id, payload=payload or {}),
        )
        _timing(operation, "finish", selection_started_at)
        _timing(operation, "total_ms", selection_started_at)
        return {"job_id": job.id, "status": job.status}
    except PricingWorkflowConflict as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    except OperationalError as e:
        db.rollback()
        logger.exception("[TIMING] operation=%s step=exception elapsed_ms=%s", operation, round((time.perf_counter() - selection_started_at) * 1000, 2))
        raise HTTPException(
            status_code=503 if _is_sqlite_locked(e) else 500,
            detail="База занята, повторите операцию через несколько секунд" if _is_sqlite_locked(e) else str(e),
        )
    except Exception as e:
        db.rollback()
        logger.exception("[TIMING] operation=%s step=exception elapsed_ms=%s", operation, round((time.perf_counter() - selection_started_at) * 1000, 2))
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/competitor-price-lists/{price_list_id}")
def get_competitor_price_list(price_list_id: int, db: Session = Depends(get_db)):
    try:
        return get_competitor_price_list_items(db=db, price_list_id=price_list_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/competitor-price-lists/{price_list_id}/export.{fmt}")
def export_competitor_price_list_endpoint(price_list_id: int, fmt: str, db: Session = Depends(get_db)):
    if fmt not in {"csv", "xlsx"}:
        raise HTTPException(status_code=400, detail="fmt must be csv or xlsx")

    try:
        filename, content, media_type = export_competitor_price_list(
            db=db,
            price_list_id=price_list_id,
            fmt=fmt
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    safe_filename = quote(filename)

    return StreamingResponse(
        iter([content]),
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{safe_filename}"
        },
    )


@app.post("/api/price-formats/{format_code}/competitor-price-lists/upload-excel")
async def upload_competitor_price_list_excel(
    format_code: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="empty file")
    try:
        row = import_manual_price_list_excel(
            db=db,
            price_format_code=format_code,
            content=content,
            filename=file.filename or "manual.xlsx",
        )
        return {"id": row.id, "name": row.display_name}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/price-formats/{format_code}/competitor-price-lists/manual/preview")
async def preview_manual_competitor_price_list(
    format_code: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    _ = db, format_code
    content = await file.read()
    try:
        return preview_manual_price_list(content=content, filename=file.filename or "manual.xlsx")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/price-formats/{format_code}/competitor-price-lists/manual")
async def create_manual_competitor_price_list(
    format_code: str,
    file: UploadFile = File(...),
    name: str = Form(""),
    competitor: str = Form(""),
    branch: str = Form(""),
    address: str = Form(""),
    requested_by: str = Form(""),
    db: Session = Depends(get_db),
):
    canonical_branch = _canonical_user_selected_branch(branch) if str(branch or "").strip() else ""
    content = await file.read()
    try:
        return import_manual_price_list(
            db=db,
            price_format_code=format_code,
            content=content,
            filename=file.filename or "manual.xlsx",
            display_name=name or None,
            competitor_name=competitor or None,
            branch_name=canonical_branch or None,
            address=address,
            requested_by=requested_by,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/competitor-price-lists/{price_list_id}/manual/reimport")
async def reimport_manual_competitor_price_list(
    price_list_id: int,
    file: UploadFile = File(...),
    name: str = Form(""),
    competitor: str = Form(""),
    branch: str = Form(""),
    address: str = Form(""),
    requested_by: str = Form(""),
    db: Session = Depends(get_db),
):
    content = await file.read()
    row = db.get(CompetitorPriceList, price_list_id)
    if row is None or row.source_type != "manual":
        raise HTTPException(status_code=404, detail="manual price list not found")
    current_branch = str(row.branch_name or "").strip()
    requested_branch = str(branch or "").strip()
    if requested_branch and requested_branch != current_branch:
        branch = _canonical_user_selected_branch(requested_branch)
    elif not requested_branch:
        branch = current_branch
    try:
        return import_manual_price_list(
            db=db,
            price_format_code=db.get(PriceFormat, row.price_format_id).code,
            content=content,
            filename=file.filename or "manual.xlsx",
            display_name=name or None,
            competitor_name=competitor or None,
            branch_name=branch or None,
            address=address,
            price_list_id=price_list_id,
            requested_by=requested_by,
        )
    except Exception as e:
        db.rollback()
        try:
            fail_manual_import_history(
                db=db,
                price_list_id=price_list_id,
                source_key=row.source_key,
                filename=file.filename or "manual.xlsx",
                error=str(e),
                requested_by=requested_by,
            )
        except Exception:
            db.rollback()
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/competitor-price-lists/{price_list_id}/manual/imports")
def get_manual_competitor_price_list_imports(price_list_id: int, db: Session = Depends(get_db)):
    row = db.get(CompetitorPriceList, price_list_id)
    if row is None or row.source_type != "manual":
        raise HTTPException(status_code=404, detail="manual price list not found")
    return {"items": list_manual_import_history(db=db, price_list_id=price_list_id)}


def _ensure_competitor_price_list_access(*, db: Session, price_list_id: int, user: AppUser) -> CompetitorPriceList:
    row = db.get(CompetitorPriceList, price_list_id)
    if row is None:
        raise HTTPException(status_code=404, detail="competitor price list not found")
    pf = db.get(PriceFormat, row.price_format_id)
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, user)
    return row


@app.post("/api/competitor-price-lists/{price_list_id}/vidman/manual/preview")
async def preview_vidman_manual_file(
    price_list_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    _ensure_competitor_price_list_access(db=db, price_list_id=price_list_id, user=current_user)
    try:
        content = await _read_upload_limited(file, max_bytes=MAX_VIDMAN_FILE_SIZE_BYTES)
        return preview_vidman_file(
            db=db,
            competitor_price_list_id=price_list_id,
            content=content,
            filename=file.filename or "vidman.xlsx",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/price-formats/{format_code}/vidman-file/preview")
async def preview_vidman_multi_source_upload(
    format_code: str,
    file: UploadFile = File(...),
    branch: str = Form(""),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    try:
        target_branch = _canonical_user_selected_branch(branch, field_name="branch")
        if not target_branch:
            raise HTTPException(status_code=400, detail="Не выбран филиал для импорта Vidman-файла.")
        if not user_can_access_branch(current_user, _branch_id_for_name(target_branch), target_branch):
            raise HTTPException(status_code=403, detail="branch is not assigned to current user")
        content = await _read_upload_limited(file, max_bytes=MAX_VIDMAN_FILE_SIZE_BYTES)
        return preview_vidman_multi_source_file(
            db=db, price_format=pf, branch=target_branch, content=content, filename=file.filename or "vidman.xlsx"
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/price-formats/{format_code}/vidman-file/confirm")
async def confirm_vidman_multi_source_upload(
    format_code: str,
    file: UploadFile = File(...),
    checksum: str = Form(...),
    allow_incomplete: bool = Form(False),
    branch: str = Form(""),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    try:
        target_branch = _canonical_user_selected_branch(branch, field_name="branch")
        if not target_branch:
            raise HTTPException(status_code=400, detail="Не выбран филиал для импорта Vidman-файла.")
        if not user_can_access_branch(current_user, _branch_id_for_name(target_branch), target_branch):
            raise HTTPException(status_code=403, detail="branch is not assigned to current user")
        content = await _read_upload_limited(file, max_bytes=MAX_VIDMAN_FILE_SIZE_BYTES)
        return import_vidman_multi_source_file(
            db=db,
            price_format=pf,
            branch=target_branch,
            content=content,
            filename=file.filename or "vidman.xlsx",
            expected_checksum=checksum,
            allow_incomplete=allow_incomplete,
            requested_by=str(current_user.username or current_user.id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/price-formats/{format_code}/vidman-file/imports")
def get_vidman_multi_source_imports(
    format_code: str,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    rows = db.execute(
        select(ManualPriceListImport)
        .where(ManualPriceListImport.source_key.like("vidman-file-batch:%"))
        .order_by(ManualPriceListImport.started_at.desc(), ManualPriceListImport.id.desc())
        .limit(200)
    ).scalars()
    items = []
    for row in rows:
        try:
            metadata = json.loads(row.metadata_json or "{}")
        except Exception:
            metadata = {}
        if int(metadata.get("priceFormatId") or 0) != int(pf.id):
            continue
        items.append(
            {
                "id": int(row.id),
                "status": row.status,
                "filename": row.original_filename,
                "checksum": row.file_checksum,
                "startedAt": row.started_at.isoformat() if row.started_at else "",
                "totalRows": int(row.total_rows or 0),
                "validRows": int(row.valid_rows or 0),
                "invalidRows": int(row.invalid_rows or 0),
                "duplicateRows": int(row.duplicate_rows or 0),
                "matchedRows": int(row.matched_rows or 0),
                "unmatchedRows": int(row.unmatched_rows or 0),
                "preservedPreviousSnapshot": bool(row.preserved_previous_snapshot),
                "errorSummary": row.error_summary or "",
                "metadata": metadata,
            }
        )
    return {"items": items[:50]}


@app.post("/api/competitor-price-lists/{price_list_id}/vidman/manual/confirm")
async def confirm_vidman_manual_file(
    price_list_id: int,
    file: UploadFile = File(...),
    checksum: str = Form(...),
    allow_incomplete: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    _ensure_competitor_price_list_access(db=db, price_list_id=price_list_id, user=current_user)
    try:
        content = await _read_upload_limited(file, max_bytes=MAX_VIDMAN_FILE_SIZE_BYTES)
        return import_vidman_file(
            db=db,
            competitor_price_list_id=price_list_id,
            content=content,
            filename=file.filename or "vidman.xlsx",
            expected_checksum=checksum,
            allow_incomplete=allow_incomplete,
            requested_by=str(current_user.username or current_user.id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/competitor-price-lists/{price_list_id}/vidman/update-mode")
def update_vidman_source_mode(
    price_list_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    _ensure_competitor_price_list_access(db=db, price_list_id=price_list_id, user=current_user)
    try:
        return set_vidman_update_mode(
            db=db,
            competitor_price_list_id=price_list_id,
            update_mode=str(payload.get("updateMode") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/competitor-price-lists/{price_list_id}/vidman/manual/imports")
def get_vidman_manual_imports(
    price_list_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    row = _ensure_competitor_price_list_access(db=db, price_list_id=price_list_id, user=current_user)
    if row.source_type not in {"vidman", "manual_vidman"}:
        raise HTTPException(status_code=404, detail="Vidman price list not found")
    return {"items": list_manual_import_history(db=db, price_list_id=price_list_id)}


@app.get("/api/competitor-price-lists/{price_list_id}/vidman/manual/imports/{import_id}/errors")
def get_vidman_manual_import_errors(
    price_list_id: int,
    import_id: int,
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(get_current_user),
):
    row = _ensure_competitor_price_list_access(db=db, price_list_id=price_list_id, user=current_user)
    history = db.get(ManualPriceListImport, import_id)
    if row.source_type not in {"vidman", "manual_vidman"} or history is None or history.competitor_price_list_id != row.id:
        raise HTTPException(status_code=404, detail="Vidman import not found")
    return {"items": list_manual_import_errors(db=db, import_id=import_id)}


@app.get("/api/competitor-price-lists/manual/imports/{import_id}/errors")
def get_manual_competitor_price_list_import_errors(import_id: int, db: Session = Depends(get_db)):
    return {"items": list_manual_import_errors(db=db, import_id=import_id)}


@app.post("/api/competitor-price-lists/{price_list_id}/manual/deactivate")
def post_deactivate_manual_competitor_price_list(price_list_id: int, db: Session = Depends(get_db)):
    try:
        return deactivate_manual_price_list(db=db, price_list_id=price_list_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/competitor-price-lists/{price_list_id}/manual")
def delete_manual_competitor_price_list(price_list_id: int, db: Session = Depends(get_db)):
    try:
        return delete_manual_price_list(db=db, price_list_id=price_list_id)
    except ValueError as e:
        detail = str(e)
        raise HTTPException(status_code=409 if "active assignments" in detail else 404, detail=detail)


def _provisor_auto_refresh_payload(*, account_ids: list[str], filial_ids: set[str] | None, mode: str) -> dict:
    payload = {
        "source": "provisor",
        "accountIds": [int(x) for x in account_ids if str(x).isdigit()],
        "forceRefresh": True,
        "runRebuildAfterRefresh": False,
        "maxParallelAccounts": settings.provisor_auto_refresh_max_parallel_accounts,
        "maxParallelPlk": settings.provisor_auto_refresh_max_parallel_plk,
        "keepLastSuccess": settings.provisor_auto_refresh_keep_last_success,
    }
    if mode == "selected":
        payload["provisorFilialIds"] = [int(x) for x in sorted(filial_ids or set()) if str(x).isdigit()]
    return payload


def _heartbeat_provisor_refresh_job(job_id: int, owner_token: str, message: str | None = None) -> bool:
    with SessionLocal() as heartbeat_db:
        current = heartbeat_db.get(RefreshJob, job_id)
        if current is None:
            return False
        return refresh_job_heartbeat(heartbeat_db, current, message=message, owner_token=owner_token)


async def _run_provisor_refresh_job(job_id: int, *, mode: str, requested_by: str, owner_token: str | None = None) -> None:
    db = SessionLocal()
    heartbeat_task = None
    try:
        job = db.get(RefreshJob, job_id)
        if job is None:
            logger.error("[PROVISOR_AUTO_REFRESH] job not found: %s", job_id)
            return
        owner_token = owner_token or refresh_job_owner_token(job)
        if not owner_token:
            logger.error("[PROVISOR_AUTO_REFRESH] job has no owner token: %s", job_id)
            return
        mode = normalize_refresh_mode(mode)
        targets = selected_refresh_targets(db) if mode == "selected" else all_refresh_targets(db)
        if not targets:
            message = (
                "No selected Provisor PLK configured for auto-refresh."
                if mode == "selected"
                else "No active Provisor accounts configured for auto-refresh."
            )
            finish_refresh_job(db, job, status="failed", message=message, error=message, owner_token=owner_token, release_refresh=True, release_global=True)
            logger.warning("[PROVISOR_AUTO_REFRESH] job failed before start: %s", message)
            return
        total_accounts, total_plk = refresh_target_counts(targets, db, mode=mode)
        if mode == "selected" and total_plk <= 0:
            message = "No selected Provisor PLK configured for auto-refresh."
            finish_refresh_job(db, job, status="failed", message=message, error=message, owner_token=owner_token, release_refresh=True, release_global=True)
            logger.warning("[PROVISOR_AUTO_REFRESH] job failed before start: %s", message)
            return
        started = start_refresh_job(
            db,
            job,
            total_accounts=total_accounts,
            total_plk=total_plk,
            metadata={
                "requested_by": requested_by,
                "mode_business_rule": PROVISOR_REFRESH_MODE_BUSINESS_RULES.get(mode, ""),
                "targets": {fmt: {acc: sorted(ids) for acc, ids in by_acc.items()} for fmt, by_acc in targets.items()},
            },
            owner_token=owner_token,
        )
        if not started:
            logger.warning("[PROVISOR_AUTO_REFRESH] job start skipped because token/status no longer match: job_id=%s", job_id)
            return

        async def beat() -> None:
            while True:
                await asyncio.sleep(30)
                if not _heartbeat_provisor_refresh_job(job_id, owner_token, "Обновляем ПЛК Provisor..."):
                    return

        heartbeat_task = asyncio.create_task(beat())
        logger.info("[PROVISOR_AUTO_REFRESH] job started id=%s mode=%s requested_by=%s", job_id, mode, requested_by)
        aggregate = {
            "results": [],
            "errors": [],
            "accounts": set(),
            "processed_plk": 0,
            "success": 0,
            "failed": 0,
            "timed_out": 0,
            "unattempted": 0,
            "skipped": 0,
        }
        for format_code, by_account in targets.items():
            for account_id, filial_ids in by_account.items():
                db.expire_all()
                job = db.get(RefreshJob, job_id)
                if job is None:
                    return
                if not _heartbeat_provisor_refresh_job(job_id, owner_token, f"Обновляем ПЛК Provisor для аккаунта {account_id}..."):
                    logger.warning("[PROVISOR_AUTO_REFRESH] heartbeat failed before account refresh; stopping job_id=%s", job_id)
                    return
                payload = _provisor_auto_refresh_payload(account_ids=[account_id], filial_ids=filial_ids, mode=mode)
                logger.info("[PROVISOR_AUTO_REFRESH] account started job_id=%s format=%s account_id=%s plk=%s", job_id, format_code, account_id, sorted(filial_ids) if mode == "selected" else "all")
                result = await _run_refresh_price_lists_logic(format_code=format_code, payload=payload, db=db, job=None)
                progress = result.get("progress") or {}
                aggregate["results"].append({"format_code": format_code, "account_id": account_id})
                aggregate["errors"].extend(result.get("errors") or [])
                aggregate["accounts"].add(account_id)
                aggregate["processed_plk"] += int(progress.get("processed") or 0)
                aggregate["success"] += int(progress.get("success") or 0)
                aggregate["failed"] += int(progress.get("failed") or progress.get("errors") or 0)
                aggregate["timed_out"] += int(progress.get("timed_out") or progress.get("timeout") or 0)
                aggregate["unattempted"] += int(progress.get("unattempted") or 0)
                aggregate["skipped"] += int(progress.get("skipped") or 0)
                db.expire_all()
                job = db.get(RefreshJob, job_id)
                if job is not None:
                    if not update_refresh_job_progress(db, job, result, owner_token=owner_token):
                        logger.warning("[PROVISOR_AUTO_REFRESH] progress update skipped because token/status no longer match: job_id=%s", job_id)
                        return
                    job.processed_accounts = min(int(job.total_accounts or 0), len(aggregate["accounts"]))
                    job.processed_plk = int(aggregate["processed_plk"])
                    job.success_count = int(aggregate["success"])
                    job.failed_count = int(aggregate["failed"]) + int(aggregate["timed_out"]) + int(aggregate["unattempted"])
                    job.skipped_count = int(aggregate["skipped"])
                    job.heartbeat_at = now_kz_naive()
                    db.commit()
                logger.info("[PROVISOR_AUTO_REFRESH] account finished job_id=%s account_id=%s success=%s failed=%s skipped=%s", job_id, account_id, int(progress.get("success") or 0), int(progress.get("errors") or 0), int(progress.get("skipped") or 0))
        db.expire_all()
        job = db.get(RefreshJob, job_id)
        if job is not None:
            failed = (
                int(aggregate["failed"] or 0)
                + int(aggregate["timed_out"] or 0)
                + int(aggregate["unattempted"] or 0)
            )
            status = (
                "failed"
                if failed and not int(aggregate["success"] or 0)
                else "partial_success"
                if failed
                else "success"
            )
            message = f"Обновление Provisor завершено: успешно={aggregate['success']}, ошибок={aggregate['failed']}, пропущено={aggregate['skipped']}." if status == "success" else "Обновление Provisor завершилось с ошибкой."
            finished = finish_refresh_job(
                db,
                job,
                status=status,
                message=message,
                error="; ".join(str(x) for x in aggregate["errors"][:5]),
                metadata={
                    "result_count": len(aggregate["results"]),
                    "failed_price_lists": int(aggregate["failed"]),
                    "timed_out_price_lists": int(aggregate["timed_out"]),
                    "unattempted_price_lists": int(aggregate["unattempted"]),
                },
                owner_token=owner_token,
                allowed_statuses={"running"},
                release_refresh=True,
                release_global=True,
            )
            if not finished:
                logger.warning("[PROVISOR_AUTO_REFRESH] final status skipped because token/status no longer match: job_id=%s", job_id)
        logger.info("[PROVISOR_AUTO_REFRESH] job completed id=%s", job_id)
    except Exception as e:
        db.rollback()
        logger.exception("[PROVISOR_AUTO_REFRESH] job failed id=%s", job_id)
        job = db.get(RefreshJob, job_id)
        if job is not None:
            finish_refresh_job(
                db,
                job,
                status="failed",
                message="Обновление Provisor завершилось с ошибкой.",
                error=str(e),
                owner_token=owner_token,
                allowed_statuses={"pending", "running"},
                release_refresh=True,
                release_global=True,
            )
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        if owner_token:
            release_global_refresh_lock(db, owner_token=owner_token)
        db.close()


@app.get("/api/price-sources/refresh/status")
def get_price_sources_refresh_status(db: Session = Depends(get_db)):
    return refresh_job_to_status(latest_refresh_job(db))


@app.post("/api/price-sources/refresh/provisor/auto/run-now", status_code=202)
async def run_provisor_auto_refresh_now(payload: dict = Body(default={}), db: Session = Depends(get_db)):
    mode = normalize_refresh_mode(str(payload.get("mode") or settings.provisor_auto_refresh_mode))
    blocker = active_or_stale_refresh_job(db)
    if blocker is not None:
        message = "Обновление Provisor уже выполняется." if blocker.status != "stale" else "Обновление Provisor зависло; завершите его перед запуском новой задачи."
        create_skipped_job(db, mode=mode, requested_by="manual", message=message)
        raise HTTPException(status_code=409, detail=message)
    emit_blocker = active_emit_job(db, config=EmitConfig.from_settings(settings))
    if emit_blocker is not None:
        logger.warning(
            "[REFRESH_MUTEX] source=provisor action=skip reason=emit_refresh_active active_job_id=%s",
            emit_blocker.id,
        )
        raise HTTPException(status_code=409, detail="Emit refresh is currently running. Provisor refresh cannot start at the same time.")
    if _process_role() == "web":
        job = create_queued_provisor_auto_refresh_job(db, mode=mode, requested_by="manual")
        return {"job_id": job.id, **refresh_job_to_status(job)}
    job, blocker, owner_token = try_create_refresh_job(db, mode=mode, requested_by="manual")
    if job is None:
        message = "Обновление Provisor уже выполняется."
        if blocker is not None and blocker.status == "stale":
            message = "Обновление Provisor зависло; завершите его перед запуском новой задачи."
        create_skipped_job(db, mode=mode, requested_by="manual", message=message)
        raise HTTPException(status_code=409, detail=message)
    assert owner_token is not None
    asyncio.create_task(_run_provisor_refresh_job(int(job.id), mode=job.mode, requested_by="manual", owner_token=owner_token))
    return {"job_id": job.id, **refresh_job_to_status(job)}


@app.post("/api/price-sources/refresh/provisor/auto/resolve-stale")
def resolve_stale_provisor_auto_refresh(db: Session = Depends(get_db)):
    blocker = active_or_stale_refresh_job(db)
    if blocker is None or blocker.status != "stale":
        raise HTTPException(status_code=404, detail="Нет зависшей задачи обновления Provisor для завершения.")
    finish_refresh_job(
        db,
        blocker,
        status="failed",
        message="Зависшая задача обновления Provisor помечена как ошибочная оператором.",
        error=blocker.error_message or "stale refresh resolved",
        owner_token=refresh_job_owner_token(blocker),
        allowed_statuses={"stale"},
        release_refresh=True,
        release_global=True,
    )
    logger.warning("[PROVISOR_AUTO_REFRESH] stale job marked failed id=%s", blocker.id)
    return refresh_job_to_status(blocker)


@app.get("/api/emit/refresh/status")
def get_emit_refresh_status(db: Session = Depends(get_db)):
    config = _emit_worker_instance().config
    job = latest_emit_job(db, config=config)
    data = emit_job_to_dict(job, config=config)
    lock = db.get(RefreshLock, EMIT_REFRESH_LOCK_NAME)
    global_lock = db.get(RefreshLock, "competitor_refresh_global")
    data["lock_owner"] = lock.owner_token if lock is not None else None
    data["global_lock_owner"] = global_lock.owner_token if global_lock is not None else None
    return data


@app.post("/api/emit/refresh/resolve-stale")
def resolve_stale_emit_refresh(db: Session = Depends(get_db)):
    config = _emit_worker_instance().config
    recovered = mark_stale_emit_jobs(db, config=config)
    items = [emit_job_to_dict(row, config=config) | {"id": row.id} for row in recovered]
    released = sorted(
        {
            str(lock)
            for item in items
            for lock in (item.get("locks_released") or [])
            if str(lock)
        }
    )
    return {
        "recovered": len(items),
        "job_ids": [item["id"] for item in items],
        "released_locks": released,
        "items": items,
        "message": "Recovered stale Emit refresh jobs." if items else "No stale Emit refresh jobs found.",
    }


@app.post("/api/emit/refresh/jobs/{job_id}/force-fail")
def force_fail_emit_refresh_job(job_id: int, payload: dict = Body(default={}), db: Session = Depends(get_db)):
    confirmation = str(payload.get("confirm") or "").strip()
    force = bool(payload.get("force"))
    if confirmation != "force-fail-emit-job":
        raise HTTPException(status_code=400, detail="confirm must be force-fail-emit-job")
    config = _emit_worker_instance().config
    job = db.get(RefreshJob, job_id)
    if job is None or job.source_type != "emit":
        raise HTTPException(status_code=404, detail="Emit refresh job not found")
    now = datetime.utcnow()
    heartbeat_at = job.heartbeat_at
    age_seconds = int((now - heartbeat_at).total_seconds()) if heartbeat_at else config.stale_timeout_seconds + 1
    if job.status in ("queued", "pending", "downloading", "parsing", "normalizing", "saving", "running") and age_seconds <= config.stale_timeout_seconds and not force:
        raise HTTPException(status_code=409, detail="Emit job heartbeat is still healthy; pass force=true to override.")
    metadata = json.loads(job.metadata_json or "{}") if job.metadata_json else {}
    if not isinstance(metadata, dict):
        metadata = {}
    token = str(metadata.get("owner_token") or "")
    released: list[str] = []
    if token:
        if release_lock(db, name=EMIT_REFRESH_LOCK_NAME, owner_token=token):
            released.append(EMIT_REFRESH_LOCK_NAME)
        if release_global_refresh_lock(db, owner_token=token):
            released.append("competitor_refresh_global")
    metadata.update(
        {
            "stale_reason": "manual_force_fail" if force else "manual_stale_resolve",
            "recovered_at": now.isoformat(),
            "stale_age_seconds": age_seconds,
            "locks_released": released,
        }
    )
    finish_refresh_job(
        db,
        job,
        status="interrupted",
        message="Emit refresh manually marked interrupted.",
        error="Emit refresh manually marked interrupted.",
        metadata=metadata,
        owner_token=token or None,
        allowed_statuses={"queued", "pending", "downloading", "parsing", "normalizing", "saving", "running", "interrupted", "error"},
        release_refresh=False,
        release_global=False,
    )
    db.refresh(job)
    return emit_job_to_dict(job, config=config) | {"id": job.id, "released_locks": released}


@app.post("/api/emit/refresh/run-now", status_code=202)
async def run_emit_refresh_now(payload: dict = Body(default={}), db: Session = Depends(get_db)):
    worker = _emit_worker_instance()
    mode = str(payload.get("mode") or "selected").strip().lower()
    if mode not in {"selected", "all"}:
        raise HTTPException(status_code=400, detail="mode must be selected or all")
    filial_ids = [int(x) for x in (payload.get("filial_ids") or payload.get("filialIds") or []) if str(x).strip().lstrip("-").isdigit()]
    target_ids = configured_filial_ids_for_mode(worker.config, mode=mode, filial_ids=filial_ids)
    if not target_ids:
        raise HTTPException(status_code=400, detail="No Emit filial IDs requested")
    provisor_blocker = active_or_stale_refresh_job(db)
    if provisor_blocker is not None:
        logger.warning(
            "[REFRESH_MUTEX] source=emit action=skip reason=provisor_refresh_active active_job_id=%s",
            provisor_blocker.id,
        )
        raise HTTPException(status_code=409, detail="Provisor refresh is currently running. Emit refresh cannot start at the same time.")
    if active_or_stale_refresh_job(db) is not None:
        raise HTTPException(status_code=409, detail="Обычное обновление Provisor выполняется или зависло; дождитесь завершения перед запуском обновления Emit.")
    price_format_code = str(payload.get("format_code") or payload.get("formatCode") or "").strip()
    if price_format_code:
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == price_format_code)).scalars().first()
        if pf is None:
            raise HTTPException(status_code=400, detail=f"Ценовой формат не найден: {price_format_code}")
    if _process_role() == "web":
        emit_blocker = active_emit_job(db, config=worker.config)
        if emit_blocker is not None:
            raise HTTPException(status_code=409, detail={"message": "Emit refresh is already running.", "job": emit_job_to_dict(emit_blocker)})
        job = create_queued_emit_refresh_job(
            db,
            mode=mode,
            filial_ids=target_ids,
            requested_by="manual",
            price_format_code=price_format_code,
        )
        return {"job_id": job.id, **emit_job_to_dict(job)}
    job, blocker, owner_token = worker.create_job(
        mode=mode,
        filial_ids=target_ids,
        requested_by="manual",
        price_format_code=price_format_code,
    )
    if job is None:
        if blocker is None:
            raise HTTPException(status_code=409, detail="Another competitor refresh is currently running. Emit refresh cannot start at the same time.")
        raise HTTPException(status_code=409, detail={"message": "Emit refresh is already running.", "job": emit_job_to_dict(blocker)})
    asyncio.create_task(worker.run_job(int(job.id), owner_token=owner_token))
    return {"job_id": job.id, **emit_job_to_dict(job)}


@app.get("/api/emit/refresh/jobs")
def get_emit_refresh_jobs(limit: int = Query(default=50, ge=1, le=200), db: Session = Depends(get_db)):
    return {"items": list_emit_jobs(db, limit=limit, config=_emit_worker_instance().config)}


@app.get("/api/emit/refresh/jobs/{job_id}")
def get_emit_refresh_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(RefreshJob, job_id)
    if job is None or job.source_type != "emit":
        raise HTTPException(status_code=404, detail="Emit refresh job not found")
    return {"id": job.id, **emit_job_to_dict(job)}


async def _start_provisor_refresh_background(*, mode: str, requested_by: str, run_inline: bool = False) -> None:
    db = SessionLocal()
    try:
        if requested_by == "scheduler":
            previous_scheduled = scheduled_refresh_for_local_date(
                db,
                timezone_name=settings.provisor_auto_refresh_timezone,
            )
            if previous_scheduled is not None:
                message = (
                    "Scheduled Provisor refresh already ran for this local business date "
                    f"(job {previous_scheduled.id}, status={previous_scheduled.status})."
                )
                create_skipped_job(
                    db,
                    mode=mode,
                    requested_by=requested_by,
                    message=message,
                    reason="duplicate_scheduled_business_date",
                )
                logger.warning(
                    "[PROVISOR_AUTO_REFRESH] action=skip reason=duplicate_scheduled_business_date "
                    "previous_job_id=%s previous_status=%s",
                    previous_scheduled.id,
                    previous_scheduled.status,
                )
                return
        emit_blocker = active_emit_job(db, config=EmitConfig.from_settings(settings))
        if emit_blocker is not None:
            message = "Emit refresh is currently running. Provisor refresh cannot start at the same time."
            create_skipped_job(db, mode=mode, requested_by=requested_by, message=message)
            logger.warning(
                "[REFRESH_MUTEX] source=provisor action=skip reason=emit_refresh_active active_job_id=%s",
                emit_blocker.id,
            )
            return
        job, blocker, owner_token = try_create_refresh_job(db, mode=mode, requested_by=requested_by)
        if blocker is not None:
            message = "Обновление Provisor уже выполняется." if blocker.status != "stale" else "Обновление Provisor зависло; завершите его перед запуском новой задачи."
            create_skipped_job(db, mode=mode, requested_by=requested_by, message=message)
            logger.warning("[PROVISOR_AUTO_REFRESH] skipped new job: blocker_id=%s blocker_status=%s", blocker.id, blocker.status)
            return
        if job is None:
            create_skipped_job(db, mode=mode, requested_by=requested_by, message="Обновление Provisor уже выполняется.")
            logger.warning("[REFRESH_MUTEX] source=provisor action=skip reason=global_refresh_lock_owned active_job_id=%s", getattr(blocker, "id", None))
            return
        assert owner_token is not None
        logger.info(
            "[PROVISOR_AUTO_REFRESH] action=execution_start job_id=%s requested_by=%s mode=%s run_inline=%s",
            job.id,
            requested_by,
            job.mode,
            run_inline,
        )
        coro = _run_provisor_refresh_job(int(job.id), mode=job.mode, requested_by=requested_by, owner_token=owner_token)
        if run_inline:
            await coro
        else:
            asyncio.create_task(coro)
    finally:
        db.close()


@app.post("/api/vidman/accounts/{account_id}/refresh")
async def refresh_vidman_account(account_id: int, payload: dict = Body(default={}), db: Session = Depends(get_db)):
    try:
        result = await refresh_vidman_account_stage43(
            db=db,
            price_source_account_id=account_id,
            price_format_code=str(payload.get("formatCode") or payload.get("format_code") or ""),
            apply=not bool(payload.get("dryRun") or payload.get("dry_run") or payload.get("apply") is False),
            max_plks=int(payload["maxPlks"]) if payload.get("maxPlks") is not None else None,
            only_main_ids=sorted(int(x) for x in _payload_id_set(payload, "mainIds", "main_ids", "mainId", "main_id")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result.to_dict()


@app.post("/api/price-formats/{format_code}/vidman/refresh")
async def refresh_vidman_price_format(format_code: str, payload: dict = Body(default={}), db: Session = Depends(get_db)):
    target_account_ids = _payload_id_set(payload or {}, "accountIds", "account_ids", "accountId", "account_id")
    accounts = (
        db.execute(
            select(PriceSourceAccount)
            .where(PriceSourceAccount.source_type == "vidman")
            .where(PriceSourceAccount.is_active.is_(True))
            .order_by(PriceSourceAccount.id.asc())
        )
        .scalars()
        .all()
    )
    if target_account_ids:
        accounts = [account for account in accounts if str(int(account.id)) in target_account_ids]
    dry_run = bool((payload or {}).get("dryRun") or (payload or {}).get("dry_run"))
    apply = not dry_run and (payload or {}).get("apply", True) is not False
    max_accounts = (payload or {}).get("maxAccounts") or (payload or {}).get("max_accounts")
    if max_accounts is not None:
        accounts = accounts[: max(0, int(max_accounts))]
    results = []
    errors = []
    for account in accounts:
        try:
            one = await refresh_vidman_account_stage43(
                db=db,
                price_source_account_id=int(account.id),
                price_format_code=format_code,
                apply=apply,
                max_plks=int((payload or {})["maxPlks"]) if (payload or {}).get("maxPlks") is not None else None,
                only_main_ids=sorted(int(x) for x in _payload_id_set(payload or {}, "mainIds", "main_ids", "mainId", "main_id")),
            )
            results.append(one.to_dict())
        except Exception as exc:
            db.rollback()
            errors.append({"account_id": int(account.id), "error": str(exc)})
    return {
        "status": "success" if not errors else "partial",
        "source": "vidman",
        "formatCode": format_code,
        "accountsRequested": sorted(int(x) for x in target_account_ids) if target_account_ids else [],
        "accountsProcessed": [int(account.id) for account in accounts],
        "accountsSkipped": [],
        "dryRun": not apply,
        "publishedPlks": sum(int(result.get("published_plks") or 0) for result in results),
        "processedPlks": sum(int(result.get("processed_plks") or 0) for result in results),
        "preservedPlks": sum(int(result.get("preserved_plks") or 0) for result in results),
        "failedPlks": sum(int(result.get("failed_plks") or 0) for result in results),
        "errors": errors,
        "results": results,
    }


@app.post("/api/price-formats/{format_code}/competitor-price-lists/refresh")
async def refresh_competitor_price_lists(format_code: str, payload: dict = Body(default={}), db: Session = Depends(get_db)):
    refresh_source = _refresh_source_from_payload(payload or {})
    refresh_job_type = _refresh_job_type(refresh_source)
    job_key = _refresh_job_key(format_code, refresh_source)
    logger.info("[SOURCE_REFRESH_JOB] job_key=%s source=%s format_code=%s", job_key, refresh_source, format_code)
    if _process_role() == "web":
        existing_refresh = active_price_format_refresh_job(db, format_code=format_code, refresh_source=refresh_source)
        if existing_refresh is not None:
            return {"job_id": existing_refresh.id, "status": existing_refresh.status, "source": refresh_source, "message": "РўР°РєР°СЏ Р·Р°РґР°С‡Р° СѓР¶Рµ РІС‹РїРѕР»РЅСЏРµС‚СЃСЏ"}
        if refresh_source in {"provisor", "all"}:
            provisor_blocker = active_or_stale_refresh_job(db)
            if provisor_blocker is not None:
                raise HTTPException(status_code=409, detail="Provisor refresh is currently running.")
            emit_blocker = active_emit_job(db, config=EmitConfig.from_settings(settings))
            if emit_blocker is not None:
                logger.warning(
                    "[REFRESH_MUTEX] source=provisor action=skip reason=emit_refresh_active active_job_id=%s",
                    emit_blocker.id,
                )
                raise HTTPException(status_code=409, detail="Emit refresh is currently running. Provisor refresh cannot start at the same time.")
        parser_blocker = active_parser_refresh_job(db)
        if parser_blocker is not None:
            raise HTTPException(status_code=409, detail="Another competitor refresh is currently running or queued.")
        job = create_queued_price_format_refresh_job(
            db,
            format_code=format_code,
            refresh_source=refresh_source,
            payload=payload or {},
            requested_by="manual",
        )
        return {"job_id": job.id, "status": job.status, "source": refresh_source}
    global_owner_token: str | None = None
    if refresh_source in {"provisor", "all"}:
        provisor_blocker = active_or_stale_refresh_job(db)
        if provisor_blocker is not None:
            raise HTTPException(status_code=409, detail="Provisor refresh is currently running.")
        emit_blocker = active_emit_job(db, config=EmitConfig.from_settings(settings))
        if emit_blocker is not None:
            logger.warning(
                "[REFRESH_MUTEX] source=provisor action=skip reason=emit_refresh_active active_job_id=%s",
                emit_blocker.id,
            )
            raise HTTPException(status_code=409, detail="Emit refresh is currently running. Provisor refresh cannot start at the same time.")
        global_owner_token = new_refresh_owner_token()
        if not try_acquire_global_refresh_lock(db, owner_token=global_owner_token, source=refresh_source, requested_by="manual"):
            logger.warning("[REFRESH_MUTEX] source=%s action=skip reason=global_refresh_lock_owned active_job_id=%s", refresh_source, None)
            raise HTTPException(status_code=409, detail="Another competitor refresh is currently running.")
    existing = get_active_job(db=db, job_type=refresh_job_type, format_code=format_code)
    if existing is not None:
        if global_owner_token:
            release_global_refresh_lock(db, owner_token=global_owner_token)
        return {"job_id": existing.id, "status": existing.status, "source": refresh_source, "message": "Такая задача уже выполняется"}
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    job = create_job(
        db=db,
        job_type=refresh_job_type,
        format_code=format_code,
        price_format_id=int(pf.id) if pf else None,
        message="Создана задача обновления прайс-листов",
    )
    schedule_job(
        job.id,
        lambda job_db, job_row: _run_refresh_price_lists_job_with_mutex(
            job_db,
            job_row,
            format_code=format_code,
            payload=payload or {},
            global_owner_token=global_owner_token,
        ),
    )
    return {"job_id": job.id, "status": job.status, "source": refresh_source}


async def _run_refresh_price_lists_logic(format_code: str, payload: dict, db: Session, job: Job | None = None):
    refresh_started_at = time.perf_counter()
    force_refresh = bool(payload.get("forceRefresh") or payload.get("force_refresh"))
    refresh_source = _refresh_source_from_payload(payload)
    target_account_ids = _payload_id_set(payload, "accountIds", "account_ids", "accountId", "account_id")
    target_provisor_filial_ids = _payload_id_set(
        payload,
        "provisorFilialIds",
        "provisor_filial_ids",
        "filialIds",
        "filial_ids",
    )
    operation = f"refresh_competitor_price_lists:{format_code}:{refresh_source}"
    run_rebuild_raw = payload.get("runRebuildAfterRefresh", payload.get("run_rebuild_after_refresh"))
    run_rebuild_after_refresh = run_rebuild_raw is True or (
        isinstance(run_rebuild_raw, str) and run_rebuild_raw.strip().lower() in {"1", "true", "yes", "on"}
    )
    _timing(operation, "start_refresh", refresh_started_at)
    logger.info("[REFRESH] JOB START format_code=%s source=%s", format_code, refresh_source)
    print(f"[REFRESH] JOB START format_code={format_code} source={refresh_source}", flush=True)
    refreshed: list[dict] = []
    refreshed_price_list_ids: list[int] = []
    errors: list[str] = []
    account_statuses: list[dict] = []
    progress = {
        "total": 0,
        "processed": 0,
        "success": 0,
        "skipped": 0,
        "errors": 0,
        "failed": 0,
        "timed_out": 0,
        "unattempted": 0,
        "skipped_heavy": 0,
        "skipped_heavy_filials": [],
        "skipped_auth_error_count": 0,
        "success_with_items": 0,
        "success_zero_items": 0,
        "timeout": 0,
        "heavy_excluded": 0,
        "fetch_duration_seconds": [],
        "bySource": {},
        "accounts_requested": [],
        "accounts_processed": [],
        "accounts_skipped": [],
    }
    if refresh_source in {"all", "provisor"}:
        _record_provisor_plk_memory(
            {"account_id": None, "filial_id": ""},
            stage="refresh_start",
            db=db,
            results_entries=0,
            status_results_entries=0,
        )

    accounts = (
        db.execute(select(PriceSourceAccount).where(PriceSourceAccount.is_active.is_(True)))
        .scalars()
        .all()
    )
    if refresh_source != "all":
        accounts = [account for account in accounts if account.source_type == refresh_source]
    requested_account_ids = sorted(int(x) for x in target_account_ids) if target_account_ids else []
    eligible_account_ids = {int(account.id) for account in accounts}
    skipped_requested_account_ids = [account_id for account_id in requested_account_ids if account_id not in eligible_account_ids]
    if target_account_ids:
        accounts = [account for account in accounts if str(int(account.id)) in target_account_ids]
    processed_account_ids = [int(account.id) for account in accounts]
    progress["accounts_requested"] = requested_account_ids
    progress["accounts_processed"] = processed_account_ids
    progress["accounts_skipped"] = skipped_requested_account_ids
    provisor_accounts_for_audit = [account for account in accounts if account.source_type == "provisor"]
    provisor_audit = ProvisorRefreshAudit(
        refresh_id=str(payload.get("refreshId") or payload.get("refresh_id") or ""),
        trigger_source=refresh_source,
        requested_account_ids=requested_account_ids,
        eligible_account_ids=[int(account.id) for account in provisor_accounts_for_audit],
        accounts_total=len(provisor_accounts_for_audit),
    )
    provisor_account_positions = {
        int(account.id): index
        for index, account in enumerate(provisor_accounts_for_audit, start=1)
    }
    pf_for_refresh = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    _timing(operation, "load_accounts", refresh_started_at)
    source_started_at = time.perf_counter()
    source_counts = {
        source: sum(1 for account in accounts if account.source_type == source)
        for source in sorted({str(account.source_type or "") for account in accounts})
        if source
    }
    if refresh_source != "all":
        source_counts.setdefault(refresh_source, len(accounts))
    for source, accounts_count in source_counts.items():
        logger.info(
            "[REFRESH_SOURCE_START] source=%s format_code=%s accounts_count=%s",
            source,
            format_code,
            accounts_count,
        )
        print(
            f"[REFRESH_SOURCE_START] source={source} format_code={format_code} accounts_count={accounts_count}",
            flush=True,
        )
    logger.info("[REFRESH] ACCOUNTS total=%s source=%s", len(accounts), refresh_source)
    print(f"[REFRESH] ACCOUNTS total={len(accounts)} source={refresh_source}", flush=True)
    if job is not None:
        update_job(db, job, status="running", progress=10, message="Загружаем аккаунты", log_level="info")

    # Backward-compatible fallback: old env-based Provisor integration still works
    # even before the admin creates source accounts in settings.
    if not accounts and settings.provisor_login and settings.provisor_password:
        try:
            fallback = upsert_account(
                db=db,
                source_type="provisor",
                login=settings.provisor_login,
                password=settings.provisor_password,
                config={"filialIds": payload.get("provisorFilialIds") or []},
            )
            accounts = [fallback]
            if refresh_source not in {"all", "provisor"}:
                accounts = []
        except Exception as e:
            errors.append(f"provisor/env: {e}")

    # External price sources are sensitive to parallel long-running item loads.
    # Keep timeout per active price list, but avoid overloading shared sessions/APIs.
    provisor_account_parallel = _env_int("PROVISOR_AUTO_REFRESH_MAX_PARALLEL_ACCOUNTS", 2)
    provisor_plk_parallel = _env_int("PROVISOR_AUTO_REFRESH_MAX_PARALLEL_PLK", 1)
    if payload.get("maxParallelAccounts") is not None or payload.get("max_parallel_accounts") is not None:
        provisor_account_parallel = max(1, int(payload.get("maxParallelAccounts") or payload.get("max_parallel_accounts") or provisor_account_parallel))
    if payload.get("maxParallelPlk") is not None or payload.get("max_parallel_plk") is not None:
        provisor_plk_parallel = max(1, int(payload.get("maxParallelPlk") or payload.get("max_parallel_plk") or provisor_plk_parallel))
    # A Provisor payload remains live through DB replacement. The pipeline lock
    # covers fetch and persist across accounts, allowing only one live PLK payload.
    source_limits = {"provisor": 1, "vidman": 1}
    account_sem = asyncio.Semaphore(provisor_account_parallel if refresh_source == "provisor" else 4)
    provisor_pipeline_sem = asyncio.Semaphore(1)
    source_sems = {source: asyncio.Semaphore(limit) for source, limit in source_limits.items()}
    provisor_dedupe_lock = asyncio.Lock()
    provisor_claimed_keys: dict[str, tuple[int, object]] = {}
    provisor_aliases_by_key: dict[str, list[dict[str, object]]] = {}
    provisor_lifecycle: dict[str, list[dict[str, object]]] = {}
    provisor_plk_benchmarks: list[dict[str, object]] = []
    inventory: dict[str, object] = {
        "refresh_id": payload.get("refreshId") or payload.get("refresh_id") or "",
        "requested_by": payload.get("requestedBy") or payload.get("requested_by") or "",
        "mode": payload.get("mode") or "",
        "configured_concurrency": {
            "accounts": provisor_account_parallel if refresh_source == "provisor" else 4,
            "plk": provisor_plk_parallel,
        },
        "effective_provisor_concurrency": {"accounts": provisor_account_parallel, "plk_payloads": 1},
        "accounts_loaded": len(accounts),
        "accounts_skipped": [
            {"account_id": account_id, "reason": "not_active_or_not_matching_source"}
            for account_id in skipped_requested_account_ids
        ],
        "raw_plk_candidates": 0,
        "duplicates": 0,
        "unique_plk": 0,
        "queued": 0,
        "started": 0,
        "succeeded": 0,
        "failed": 0,
        "timed_out": 0,
        "skipped": 0,
        "persisted_snapshots": 0,
        "preserved_previous_snapshots": 0,
        "lifecycle": provisor_lifecycle,
    }
    logger.info(
        "[REFRESH] accounts_parallel=%s fetch_lists_timeout=%ss",
        provisor_account_parallel if refresh_source == "provisor" else 4,
        PRICE_LISTS_FETCH_TIMEOUT_SECONDS,
    )
    print(
        f"[REFRESH] accounts_parallel={provisor_account_parallel if refresh_source == 'provisor' else 4} fetch_lists_timeout={PRICE_LISTS_FETCH_TIMEOUT_SECONDS}s",
        flush=True,
    )

    SaveSession = sessionmaker(bind=db.get_bind())

    async def fetch_account(account: PriceSourceAccount) -> dict:
        status = {
            "source": refresh_source,
            "sourceType": account.source_type,
            "accountId": account.id,
            "login": account.login,
            "ok": False,
            "priceListsCount": 0,
            "success": 0,
            "skipped": 0,
            "errors": 0,
            "failed": 0,
            "timed_out": 0,
            "unattempted": 0,
            "processed": 0,
            "total": 0,
            "message": "",
            "results": [],
            "skipped_timeout": 0,
            "skipped_unchanged": 0,
            "skipped_heavy_count": 0,
            "skipped_heavy_filials": [],
            "skipped_auth_error_count": 0,
            "success_with_items": 0,
            "success_zero_items": 0,
            "timeout": 0,
            "heavy_excluded": 0,
            "fetch_duration_seconds": [],
            "skipped_price_lists": [],
            "_persisted_ids": [],
            "_refreshed": [],
        }
        async with account_sem:
            account_operation = f"{operation}:account:{account.id}"
            account_started_at = time.perf_counter()
            adapter = None
            provisor_adapter_entered = False
            shared_vidman_client = None
            try:
                if account.source_type == "provisor":
                    provisor_audit.account_start(
                        account_id=int(account.id),
                        account_label=str(account.login or account.id),
                        account_index=provisor_account_positions.get(int(account.id), 0),
                    )
                if account.source_type == "vidman" and str(account.status or "").strip().lower() == "auth_error":
                    logger.info("[VIDMAN_AUTH_ERROR_SKIPPED] account_id=%s reason=auth_error_status", account.id)
                    status.update(
                        {
                            "source": "vidman",
                            "status": "auth_error",
                            "ok": False,
                            "priceListsCount": 0,
                            "priceLists": 0,
                            "items": 0,
                            "skipped": 1,
                            "skipped_auth_error_count": 1,
                            "errors": 0,
                            "message": "Skipped Vidman account because status=auth_error",
                            "statusMessage": "Skipped Vidman account because status=auth_error",
                            "results": [],
                        }
                    )
                    return status
                adapter = adapter_for_source(account.source_type)
                credentials = credentials_from_row(account)
                if account.source_type == "provisor" and hasattr(adapter, "configure_http_pool"):
                    adapter.configure_http_pool(max_parallel_plk=1)
                if account.source_type == "provisor" and hasattr(adapter, "__aenter__"):
                    await adapter.__aenter__()
                    provisor_adapter_entered = True
                excluded_provisor_filial_ids = _provisor_excluded_filial_ids(credentials.config) if account.source_type == "provisor" else set()
                shared_vidman_client = (
                    adapter._client(credentials, timeout=PRICE_LIST_FETCH_TIMEOUT_SECONDS)
                    if isinstance(adapter, VidmanPriceService) and account.source_type == "vidman"
                    else None
                )
                shared_vidman_login_lock = asyncio.Lock()
                if job is not None:
                    update_job(db, job, status="running", progress=25, message=f"Авторизация источника {account.source_type}", log_level="info")
                fetch_lists_started_at = time.perf_counter()
                logger.info(
                    "[REFRESH] FETCH_LISTS START source=%s account_id=%s",
                    account.source_type,
                    account.id,
                )
                if account.source_type == "vidman":
                    logger.info("[VW_REFRESH_START] account_id=%s", account.id)
                print(
                    f"[REFRESH] FETCH_LISTS START source={account.source_type} account_id={account.id}",
                    flush=True,
                )
                fetch_lists_started_wall = local_iso(now_kz_naive())
                try:
                    async with source_sems.get(account.source_type, asyncio.Semaphore(2)):
                        if shared_vidman_client is not None and isinstance(adapter, VidmanPriceService):
                            price_lists = await asyncio.wait_for(
                                adapter.fetch_price_lists_with_client(credentials, shared_vidman_client),
                                timeout=PRICE_LISTS_FETCH_TIMEOUT_SECONDS,
                            )
                        else:
                            price_lists = await asyncio.wait_for(
                                adapter.fetch_price_lists(credentials),
                                timeout=PRICE_LISTS_FETCH_TIMEOUT_SECONDS,
                            )
                except (asyncio.TimeoutError, httpx.TimeoutException) as e:
                    elapsed_ms = round((time.perf_counter() - fetch_lists_started_at) * 1000, 2)
                    logger.warning(
                        "[TIMEOUT_DEBUG] price_id=%s price_name=%s source=%s started_at=%s elapsed=%s stage=%s exception=%r",
                        "",
                        "",
                        account.source_type,
                        fetch_lists_started_wall,
                        elapsed_ms,
                        "get_price_lists",
                        e,
                    )
                    raise
                _timing(account_operation, "fetch_price_lists", fetch_lists_started_at)
                fetch_lists_elapsed_ms = round((time.perf_counter() - fetch_lists_started_at) * 1000, 2)
                logger.info(
                    "[REFRESH] FETCH_LISTS DONE source=%s account_id=%s elapsed_ms=%s total=%s",
                    account.source_type,
                    account.id,
                    fetch_lists_elapsed_ms,
                    len(price_lists),
                )
                print(
                    f"[REFRESH] FETCH_LISTS DONE source={account.source_type} account_id={account.id} "
                    f"elapsed_ms={fetch_lists_elapsed_ms} total={len(price_lists)}",
                    flush=True,
                )
                if job is not None:
                    update_job(db, job, status="running", progress=40, message=f"Получаем список прайсов {account.source_type}", log_level="info")
                status["total"] = len(price_lists)
                logger.info(
                    "%s fetch_price_lists returned %s items for account_id=%s during refresh",
                    account.source_type.capitalize(),
                    len(price_lists),
                    account.id,
                )
                if account.source_type == "provisor":
                    discovered_price_lists = list(price_lists)
                    provisor_audit.discovery(
                        account_id=int(account.id),
                        filials_discovered=len(discovered_price_lists),
                        discovery_elapsed_sec=round(fetch_lists_elapsed_ms / 1000, 3),
                    )
                    if target_provisor_filial_ids:
                        price_lists = [
                            row
                            for row in price_lists
                            if str(getattr(row, "price_list_id", "") or "").strip() in target_provisor_filial_ids
                        ]
                        status["total"] = len(price_lists)
                        selected_filial_ids = {
                            str(getattr(row, "price_list_id", "") or "").strip()
                            for row in price_lists
                        }
                        for index, row in enumerate(discovered_price_lists, start=1):
                            skipped_filial_id = str(getattr(row, "price_list_id", "") or "").strip()
                            if skipped_filial_id and skipped_filial_id not in selected_filial_ids:
                                provisor_audit.discovered(
                                    account_id=int(account.id),
                                    account_label=str(account.login or account.id),
                                    filial_id=skipped_filial_id,
                                    filial_name=(
                                        getattr(row, "price_list_name", "")
                                        or getattr(row, "distributor_name", "")
                                        or skipped_filial_id
                                    ),
                                    filial_index=index,
                                    filials_total=len(discovered_price_lists),
                                )
                                provisor_audit.result(
                                    account_id=int(account.id),
                                    filial_id=skipped_filial_id,
                                    outcome=PROVISOR_AUDIT_SKIPPED_BY_CONFIGURATION,
                                    reason_code="not_in_requested_filial_ids",
                                )
                    for index, row in enumerate(price_lists, start=1):
                        provisor_audit.discovered(
                            account_id=int(account.id),
                            account_label=str(account.login or account.id),
                            filial_id=str(getattr(row, "price_list_id", "") or "").strip(),
                            filial_name=(
                                getattr(row, "price_list_name", "")
                                or getattr(row, "distributor_name", "")
                                or getattr(row, "price_list_id", "")
                            ),
                            filial_index=index,
                            filials_total=len(price_lists),
                        )
                    has_reference_filial = any(
                        str(getattr(row, "price_list_id", "") or "").strip() in {str(x) for x in PROVISOR_REFERENCE_FILIAL_IDS}
                        for row in price_lists
                    )
                    if not has_reference_filial:
                        logger.info(
                            "[PROVISOR_REFERENCE] account_id=%s reference_filial_ids=%s available=false mapped_products=0 updated_products=0",
                            account.id,
                            ",".join(str(x) for x in PROVISOR_REFERENCE_FILIAL_IDS),
                        )
                        logger.info(
                            "[PROVISOR_REFERENCE_SKIP] account_id=%s reason=reference_filial_not_available using_existing_product_provisor_goods_id=true",
                            account.id,
                        )
                if account.source_type == "vidman" and price_lists:
                    vidman_account_ids = list(
                        db.execute(
                            select(VidmanAccount.id).where(VidmanAccount.login == account.login)
                        ).scalars()
                    )
                    manual_main_ids = {
                        str(value)
                        for value in db.execute(
                            select(VidmanCompetitorPriceListSource.main_id)
                            .where(VidmanCompetitorPriceListSource.account_id.in_(vidman_account_ids or [-1]))
                            .where(VidmanCompetitorPriceListSource.update_mode == "manual")
                        ).scalars()
                    }
                    if manual_main_ids:
                        retained_price_lists = []
                        for discovered in price_lists:
                            discovered_id = str(getattr(discovered, "price_list_id", "") or "").strip()
                            if discovered_id in manual_main_ids:
                                status["skipped"] += 1
                                status["skipped_price_lists"].append(
                                    {
                                        "priceListId": discovered_id,
                                        "name": getattr(discovered, "price_list_name", "") or discovered_id,
                                        "reason": "manual_managed_source",
                                        "preservedPreviousSnapshot": True,
                                    }
                                )
                                logger.info(
                                    "[VIDMAN_MANUAL_MANAGED_SKIP] account_id=%s main_id=%s",
                                    account.id,
                                    discovered_id,
                                )
                            else:
                                retained_price_lists.append(discovered)
                        price_lists = retained_price_lists
                        status["total"] = len(price_lists)

                local_price_list_state: dict[str, tuple[str, int, datetime | None, int | None]] = {}
                if pf_for_refresh is not None and price_lists:
                    if account.source_type == "provisor":
                        source_keys = []
                        for row in price_lists:
                            external_id = str(getattr(row, "price_list_id", "") or "").strip()
                            if not external_id:
                                continue
                            source_keys.extend(
                                [
                                    canonical_provisor_source_key(account.id, external_id),
                                    f"plk:{external_id}",
                                    f"{account.id}:{external_id}",
                                ]
                            )
                        existing_rows = (
                            db.execute(
                                select(CompetitorPriceList)
                                .where(CompetitorPriceList.price_format_id == pf_for_refresh.id)
                                .where(CompetitorPriceList.source_type == account.source_type)
                                .where(CompetitorPriceList.account_id == str(account.id))
                                .where(CompetitorPriceList.source_key.in_(source_keys))
                            )
                            .scalars()
                            .all()
                        )
                    else:
                        source_keys = [f"{account.id}:{getattr(row, 'price_list_id', '')}" for row in price_lists]
                        existing_rows = (
                            db.execute(
                                select(CompetitorPriceList)
                                .where(CompetitorPriceList.price_format_id == pf_for_refresh.id)
                                .where(CompetitorPriceList.source_type == account.source_type)
                                .where(CompetitorPriceList.account_id == str(account.id))
                                .where(CompetitorPriceList.source_key.in_(source_keys))
                            )
                            .scalars()
                            .all()
                        )
                    state_started_at = time.perf_counter()
                    item_counts = _authoritative_price_list_item_counts(existing_rows)
                    logger.debug(
                        "[PERF] operation=price_list_refresh_local_state elapsed_ms=%.2f list_ids=%s rows=%s",
                        (time.perf_counter() - state_started_at) * 1000,
                        len(existing_rows),
                        sum(item_counts.values()),
                    )
                    for row in existing_rows:
                        state = (
                            str(row.source_updated_at or ""),
                            int(item_counts.get(row.id, 0)),
                            row.updated_at,
                            int(row.id) if row.id is not None else None,
                        )
                        local_price_list_state[str(row.source_key or "")] = state
                        if account.source_type == "provisor":
                            external_id = str(row.external_price_list_id or "").strip()
                            if external_id:
                                local_price_list_state[canonical_provisor_source_key(row.account_id, external_id)] = state
                                local_price_list_state[f"plk:{external_id}"] = state
                                local_price_list_state[f"{row.account_id}:{external_id}"] = state
                if account.source_type == "vidman":
                    for row in price_lists:
                        price_id = str(getattr(row, "price_list_id", "") or "")
                        price_name = str(getattr(row, "price_list_name", "") or getattr(row, "distributor_name", "") or price_id)
                        new_date = str(getattr(row, "source_updated_at", "") or "")
                        old_date = local_price_list_state.get(f"{account.id}:{price_id}", ("", 0, None, None))[0]
                        logger.info(
                            "[VW_PRICE_LIST_FOUND] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s",
                            account.id,
                            price_id,
                            price_name,
                            old_date,
                            new_date,
                        )

                active_fetch_count = 0
                active_fetch_lock = asyncio.Lock()
                logger.info(
                    "[REFRESH] total_price_lists=%s concurrency=%s timeout=%ss",
                    len(price_lists),
                    source_limits.get(account.source_type, 3),
                    PRICE_LIST_FETCH_TIMEOUT_SECONDS,
                )
                print(
                    f"[REFRESH] total_price_lists={len(price_lists)} "
                    f"concurrency={source_limits.get(account.source_type, 3)} "
                    f"timeout={PRICE_LIST_FETCH_TIMEOUT_SECONDS}s",
                    flush=True,
                )
                def persist_provisor_result(result: dict) -> dict:
                    """Finish one PLK before the next download can start."""
                    price_list = result.get("priceList")
                    benchmark = result.get("benchmark") or {}
                    items = result.get("items")
                    row_count = len(items) if isinstance(items, list) else 0
                    price_list_id = str(getattr(price_list, "price_list_id", "") or "")
                    started = time.perf_counter()
                    outer_session_write = False
                    try:
                        if price_list is not None and (result.get("skipped_unchanged") or result.get("timeout")):
                            outer_session_write = True
                            mark_unified_price_list_checked(
                                db=db,
                                price_format_code=format_code,
                                price_list=price_list,
                                status="timeout" if result.get("timeout") else "checked_unchanged",
                                message=str(result.get("error") or "Refresh timed out") if result.get("timeout") else "Source price list unchanged",
                            )
                        elif result.get("ok") and price_list is not None:
                            if not row_count and int(result.get("localItemsCount") or 0) > 0:
                                inventory["preserved_previous_snapshots"] = int(inventory.get("preserved_previous_snapshots") or 0) + 1
                                outer_session_write = True
                                mark_unified_price_list_checked(
                                    db=db, price_format_code=format_code, price_list=price_list,
                                    status="success_zero_items", message="Empty response preserved existing rows",
                                )
                                provisor_audit.result(
                                    account_id=int(account.id), filial_id=price_list_id,
                                    outcome=PROVISOR_AUDIT_SUCCESS_ZERO,
                                    reason_code="empty_response_preserved_previous_rows",
                                    raw_rows=0, valid_rows=0, inserted_rows=0,
                                    previous_rows=int(result.get("localItemsCount") or 0),
                                    download_elapsed_sec=round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                                    db_elapsed_sec=round(time.perf_counter() - started, 3),
                                )
                                status["_refreshed"].append({
                                    "sourceType": "provisor", "sourceKey": canonical_provisor_source_key(account.id, price_list_id),
                                    "accountId": int(account.id), "name": price_list.price_list_name,
                                    "itemsCount": 0, "preservedItemsCount": int(result.get("localItemsCount") or 0),
                                    "status": "success_zero_items",
                                    "fetchDurationSeconds": round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                                    "timeoutLimitSeconds": result.get("timeout_limit_seconds"),
                                })
                                benchmark["outcome"] = "unchanged"
                                benchmark["skip_reason"] = "empty_response_preserved_previous_rows"
                            else:
                                _record_provisor_plk_memory(benchmark, stage="before_db_replacement", db=db, rows=row_count)
                                with SaveSession() as save_db:
                                    saved = upsert_unified_price_list(
                                        db=save_db, price_format_code=format_code,
                                        price_list=price_list, items=items,
                                        status="updated", run_matching=False,
                                    )
                                    saved_id = int(saved.id)
                                    saved_source_key = str(saved.source_key or "")
                                    saved_display_name = str(saved.display_name or price_list.price_list_name)
                                    db_benchmark = dict(getattr(saved, "_benchmark", {}) or {})
                                _record_provisor_plk_memory(benchmark, stage="after_session_close", db=None, rows=row_count)
                                benchmark.update({
                                    "db_existing_match_sec": db_benchmark.get("load_existing_match_fields_sec", 0),
                                    "db_delete_sec": db_benchmark.get("delete_old_items_sec", 0),
                                    "db_prepare_sec": db_benchmark.get("prepare_rows_sec", 0),
                                    "raw_json_serialize_sec": db_benchmark.get("raw_json_serialize_sec", 0),
                                    "db_insert_sec": db_benchmark.get("bulk_insert_sec", 0),
                                    "db_flush_sec": db_benchmark.get("flush_sec", 0),
                                    "db_commit_sec": db_benchmark.get("commit_sec", 0),
                                    "db_total_sec": db_benchmark.get("total_sec", 0),
                                    "relink_sec": db_benchmark.get("relink_sec", 0),
                                    "materialize_prices_sec": db_benchmark.get("materialize_prices_sec", 0),
                                    "counters_sec": db_benchmark.get("counters_sec", 0),
                                })
                                positive_rows = benchmark.get("positive_price_count")
                                if positive_rows is None:
                                    positive_rows = sum(
                                        item.distributor_price is not None and item.distributor_price > 0
                                        for item in items
                                    )
                                provisor_audit.result(
                                    account_id=int(account.id), filial_id=price_list_id,
                                    outcome=PROVISOR_AUDIT_SUCCESS_NONZERO if row_count else PROVISOR_AUDIT_SUCCESS_ZERO,
                                    reason_code="saved_with_positive_rows" if row_count else "saved_zero_rows",
                                    raw_rows=row_count, valid_rows=row_count,
                                    positive_price_rows=positive_rows,
                                    zero_price_rows=row_count - positive_rows,
                                    inserted_rows=row_count,
                                    previous_rows=int(result.get("localItemsCount") or 0),
                                    download_elapsed_sec=round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                                    db_elapsed_sec=round(time.perf_counter() - started, 3),
                                )
                                status["_persisted_ids"].append(saved_id)
                                status["_refreshed"].append({
                                    "sourceType": "provisor", "sourceKey": saved_source_key,
                                    "accountId": int(account.id), "name": saved_display_name,
                                    "itemsCount": row_count,
                                    "fetchDurationSeconds": round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                                    "timeoutLimitSeconds": result.get("timeout_limit_seconds"),
                                })
                                inventory["persisted_snapshots"] = int(inventory.get("persisted_snapshots") or 0) + 1
                        benchmark["persist_sec"] = round(time.perf_counter() - started, 6)
                        _record_provisor_plk_memory(benchmark, stage="after_db_persist", db=db, rows=row_count)
                    except Exception as exc:
                        if outer_session_write:
                            db.rollback()
                        logger.exception("Failed to save Provisor PLK account_id=%s filial_id=%s", account.id, price_list_id)
                        provisor_audit.result(
                            account_id=int(account.id), filial_id=price_list_id,
                            outcome=PROVISOR_AUDIT_DB_REPLACE_FAILED,
                            reason_code=exc.__class__.__name__, raw_rows=row_count,
                            valid_rows=row_count, previous_rows=int(result.get("localItemsCount") or 0),
                            download_elapsed_sec=round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                            db_elapsed_sec=round(time.perf_counter() - started, 3),
                        )
                        result["ok"] = False
                        result["error"] = str(exc)
                        benchmark["outcome"] = "failed"
                        benchmark["skip_reason"] = exc.__class__.__name__
                    finally:
                        cleanup_started = time.perf_counter()
                        result["itemsCount"] = row_count
                        result["rows"] = row_count
                        if isinstance(items, list):
                            items.clear()
                        result.pop("items", None)
                        result.pop("priceList", None)
                        result.pop("benchmark", None)
                        result["priceListId"] = price_list_id
                        del items
                        _record_provisor_plk_memory(benchmark, stage="after_cleanup", db=db, rows=row_count)
                        benchmark["cleanup_sec"] = round(time.perf_counter() - cleanup_started, 6)
                        provisor_plk_benchmarks.append(_log_provisor_plk_benchmark(benchmark))
                    return result

                async def fetch_one(price_list):
                    queued_at_perf = time.perf_counter()
                    queued_at_iso = local_iso(now_kz_naive())
                    async with source_sems.get(account.source_type, asyncio.Semaphore(2)):
                        semaphore_acquired_perf = time.perf_counter()
                        semaphore_acquired_at_iso = local_iso(now_kz_naive())
                        nonlocal active_fetch_count
                        fetch_items_started_at = time.perf_counter()
                        fetch_items_started_wall = local_iso(now_kz_naive())
                        timeout_stage = "precheck"
                        price_list_id = str(getattr(price_list, "price_list_id", ""))
                        price_list_timeout = (
                            PROVISOR_PRICE_TOTAL_TIMEOUT_SECONDS
                            if account.source_type == "provisor"
                            else PRICE_LIST_FETCH_TIMEOUT_SECONDS
                        )
                        canonical_plk_key = (
                            f"provisor:{canonical_provisor_source_key(account.id, price_list_id)}"
                            if account.source_type == "provisor"
                            else ""
                        )
                        plk_benchmark: dict[str, object] = {}
                        if account.source_type == "provisor":
                            plk_benchmark = {
                                "account_id": int(account.id),
                                "filial_id": price_list_id,
                                "price_list_id": price_list_id,
                                "queued_at": queued_at_iso,
                                "_queued_at_perf": queued_at_perf,
                                "semaphore_acquired_at": semaphore_acquired_at_iso,
                                "queue_wait_sec": round(semaphore_acquired_perf - queued_at_perf, 6),
                                "auth_sec": 0.0,
                                "http_sec": 0.0,
                                "response_bytes": None,
                                "json_decode_sec": 0.0,
                                "normalize_sec": 0.0,
                                "items_received": 0,
                                "db_existing_match_sec": 0.0,
                                "db_delete_sec": 0.0,
                                "db_prepare_sec": 0.0,
                                "raw_json_serialize_sec": 0.0,
                                "db_insert_sec": 0.0,
                                "db_flush_sec": 0.0,
                                "db_commit_sec": 0.0,
                                "db_total_sec": 0.0,
                                "percentile_sec": 0.0,
                                "outcome": "",
                                "skip_reason": "",
                            }

                        def finish_result(result: dict, *, outcome: str, skip_reason: str = "") -> dict:
                            if account.source_type == "provisor":
                                plk_benchmark["outcome"] = outcome
                                plk_benchmark["skip_reason"] = skip_reason
                                plk_benchmark["total_sec"] = round(time.perf_counter() - queued_at_perf, 6)
                                result["benchmark"] = dict(plk_benchmark)
                            return result

                        if canonical_plk_key:
                            alias = {
                                "account_id": int(account.id),
                                "account_login": str(account.login or ""),
                                "price_list_id": price_list_id,
                                "display_name": str(
                                    getattr(price_list, "price_list_name", "")
                                    or getattr(price_list, "distributor_name", "")
                                    or price_list_id
                                ),
                            }
                            async with provisor_dedupe_lock:
                                inventory["raw_plk_candidates"] = int(inventory.get("raw_plk_candidates") or 0) + 1
                                provisor_aliases_by_key.setdefault(canonical_plk_key, []).append(alias)
                                provisor_lifecycle.setdefault(canonical_plk_key, []).append({**alias, "state": "discovered"})
                                claimed = provisor_claimed_keys.get(canonical_plk_key)
                                if claimed is None:
                                    provisor_claimed_keys[canonical_plk_key] = (int(account.id), price_list)
                                    inventory["unique_plk"] = int(inventory.get("unique_plk") or 0) + 1
                                    inventory["queued"] = int(inventory.get("queued") or 0) + 1
                                    provisor_lifecycle[canonical_plk_key].append({**alias, "state": "queued"})
                                else:
                                    inventory["duplicates"] = int(inventory.get("duplicates") or 0) + 1
                                    inventory["skipped"] = int(inventory.get("skipped") or 0) + 1
                                    primary_account_id, _primary_price_list = claimed
                                    provisor_lifecycle[canonical_plk_key].append(
                                        {
                                            **alias,
                                            "state": "duplicate",
                                            "reason": "duplicate_external_plk_id",
                                            "primary_account_id": primary_account_id,
                                        }
                                    )
                                    provisor_audit.result(
                                        account_id=int(account.id),
                                        filial_id=price_list_id,
                                        outcome=PROVISOR_AUDIT_SKIPPED_DUPLICATE,
                                        reason_code="duplicate_external_plk_id",
                                    )
                                    return finish_result({
                                        "ok": False,
                                        "skipped": True,
                                        "duplicate": True,
                                        "priceList": price_list,
                                        "items": [],
                                        "elapsed_ms": 0,
                                        "timeout_limit_seconds": price_list_timeout,
                                        "skippedInfo": {
                                            "id": price_list_id,
                                            "name": alias["display_name"],
                                            "source": account.source_type,
                                            "reason": "duplicate_external_plk_id",
                                            "deduplication_key": canonical_plk_key,
                                            "primary_account_id": primary_account_id,
                                        },
                                    }, outcome="skipped", skip_reason="duplicate_external_plk_id")
                        async with active_fetch_lock:
                            active_fetch_count += 1
                            active_now = active_fetch_count
                        if canonical_plk_key:
                            inventory["started"] = int(inventory.get("started") or 0) + 1
                            provisor_audit.filial_start(account_id=int(account.id), filial_id=price_list_id)
                            provisor_lifecycle.setdefault(canonical_plk_key, []).append(
                                {
                                    "account_id": int(account.id),
                                    "price_list_id": price_list_id,
                                    "state": "started",
                                }
                            )
                        logger.info(
                            "[REFRESH] START price_list=%s active=%s/%s",
                            price_list_id,
                            active_now,
                            source_limits.get(account.source_type, 3),
                        )
                        print(
                            f"[REFRESH] START price_list={price_list_id} "
                            f"active={active_now}/{source_limits.get(account.source_type, 3)}",
                            flush=True,
                        )
                        try:
                            source_updated_at = str(getattr(price_list, "source_updated_at", "") or "").strip()
                            local_key = (
                                canonical_provisor_source_key(account.id, price_list_id)
                                if account.source_type == "provisor"
                                else f"{account.id}:{price_list_id}"
                            )
                            local_updated_at, local_items_count, local_row_updated_at, local_price_list_id = local_price_list_state.get(local_key, ("", 0, None, None))
                            price_list_name = str(getattr(price_list, "price_list_name", "") or getattr(price_list, "distributor_name", "") or price_list_id)
                            logger.info(
                                "[PRICE_REFRESH_START] source=%s account_id=%s price_id=%s price_name=%s timeout_seconds=%s",
                                account.source_type,
                                account.id,
                                price_list_id,
                                price_list_name,
                                price_list_timeout,
                            )
                            print(
                                f"[PRICE_REFRESH_START] source={account.source_type} account_id={account.id} "
                                f"price_id={price_list_id} price_name={price_list_name} timeout_seconds={price_list_timeout}",
                                flush=True,
                            )
                            if account.source_type == "provisor" and (
                                price_list_id in excluded_provisor_filial_ids
                                or is_emit_plk(filial_id=price_list_id, name=price_list_name)
                            ):
                                elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                                logger.info(
                                    "[PROVISOR_HEAVY_SKIPPED] account_id=%s filial_id=%s filial_name=%s reason=%s",
                                    account.id,
                                    price_list_id,
                                    price_list_name,
                                    "excluded_emit_or_heavy_filial",
                                )
                                print(
                                    f"[PROVISOR_HEAVY_SKIPPED] account_id={account.id} filial_id={price_list_id} "
                                    f"filial_name={price_list_name} reason=excluded_emit_or_heavy_filial",
                                    flush=True,
                                )
                                provisor_audit.result(
                                    account_id=int(account.id),
                                    filial_id=price_list_id,
                                    outcome=PROVISOR_AUDIT_SKIPPED_SIZE_LIMIT,
                                    reason_code="excluded_emit_or_heavy_filial",
                                    download_elapsed_sec=round(elapsed_ms / 1000, 3),
                                )
                                return finish_result({
                                    "ok": False,
                                    "skipped": True,
                                    "skipped_heavy": True,
                                    "priceList": price_list,
                                    "items": [],
                                    "elapsed_ms": elapsed_ms,
                                    "timeout_limit_seconds": price_list_timeout,
                                    "skippedInfo": {
                                        "id": price_list_id,
                                        "name": price_list_name,
                                        "source": account.source_type,
                                        "reason": "excluded_emit_or_heavy_filial",
                                        "fetch_duration_seconds": round(elapsed_ms / 1000, 3),
                                        "timeout_limit_seconds": price_list_timeout,
                                    },
                                }, outcome="skipped", skip_reason="excluded_emit_or_heavy_filial")
                            if account.source_type == "provisor" and not force_refresh:
                                skip_until = _is_provisor_price_unhealthy(account_id=account.id, filial_id=price_list_id)
                                if skip_until is not None:
                                    elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                                    logger.warning(
                                        "[PROVISOR_PRICE_SKIPPED_UNHEALTHY] account_id=%s filial_id=%s price_name=%s skip_until=%s",
                                        account.id,
                                        price_list_id,
                                        price_list_name,
                                        skip_until.isoformat(),
                                    )
                                    provisor_audit.result(
                                        account_id=int(account.id),
                                        filial_id=price_list_id,
                                        outcome=PROVISOR_AUDIT_SKIPPED_DISABLED,
                                        reason_code="unhealthy_timeout_cache",
                                        download_elapsed_sec=round(elapsed_ms / 1000, 3),
                                    )
                                    return finish_result({
                                        "ok": False,
                                        "skipped": True,
                                        "priceList": price_list,
                                    "items": [],
                                    "elapsed_ms": elapsed_ms,
                                    "timeout_limit_seconds": price_list_timeout,
                                    "skippedInfo": {
                                        "id": price_list_id,
                                        "name": price_list_name,
                                        "source": account.source_type,
                                        "reason": "unhealthy_timeout_cache",
                                        "fetch_duration_seconds": round(elapsed_ms / 1000, 3),
                                        "timeout_limit_seconds": price_list_timeout,
                                    },
                                }, outcome="skipped", skip_reason="unhealthy_timeout_cache")
                            if account.source_type == "vidman":
                                logger.info(
                                    "[VW_PRICE_LIST_REFRESH_START] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s",
                                    account.id,
                                    price_list_id,
                                    price_list_name,
                                    local_updated_at,
                                    source_updated_at,
                                    local_items_count,
                                )
                            if (
                                account.source_type == "vidman"
                                and not force_refresh
                                and source_updated_at
                                and local_updated_at == source_updated_at
                                and local_items_count > 0
                            ):
                                elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                                logger.info("[REFRESH] source=%s price_list=%s action=skip_unchanged", account.source_type, price_list_id)
                                logger.info(
                                    "[VIDMAN] price_list=%s action=skip_unchanged updated_at=%s local_updated_at=%s",
                                    price_list_id,
                                    source_updated_at,
                                    local_updated_at,
                                )
                                logger.info(
                                    "[VW_PRICE_LIST_SKIPPED] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s reason=%s",
                                    account.id,
                                    price_list_id,
                                    price_list_name,
                                    local_updated_at,
                                    source_updated_at,
                                    local_items_count,
                                    "unchanged",
                                )
                                message = f"Прайс {price_list_id} не изменился, пропускаем загрузку товаров"
                                if job is not None:
                                    update_job(
                                        db,
                                        job,
                                        status="running",
                                        progress=60,
                                        message=message,
                                        log_level="info",
                                        log_meta={
                                            "id": price_list_id,
                                            "source": account.source_type,
                                            "updatedAt": source_updated_at,
                                            "action": "skip_unchanged",
                                        },
                                    )
                                return finish_result({
                                    "ok": False,
                                    "skipped_unchanged": True,
                                    "priceList": price_list,
                                    "items": [],
                                    "localItemsCount": local_items_count,
                                    "elapsed_ms": elapsed_ms,
                                    "timeout_limit_seconds": price_list_timeout,
                                }, outcome="unchanged", skip_reason="ttl_unchanged_cache")
                            if account.source_type == "vidman":
                                timeout_stage = "login"
                                logger.info(
                                    "[VIDMAN] price_list=%s updated_at=%s local_updated_at=%s force_refresh=%s action=fetch_changed",
                                    price_list_id,
                                    source_updated_at,
                                    local_updated_at,
                                    force_refresh,
                                )
                                logger.info("[VIDMAN] price_list=%s action=fetch_items start", price_list_id)
                            logger.info("[REFRESH] source=%s price_list=%s action=fetch", account.source_type, price_list_id)
                            if account.source_type == "provisor":
                                _record_provisor_plk_memory(plk_benchmark, stage="before_fetch", db=db)
                            if shared_vidman_client is not None and isinstance(adapter, VidmanPriceService):
                                async with shared_vidman_login_lock:
                                    if not shared_vidman_client._logged_in:
                                        logger.info("[VIDMAN] account_id=%s action=login_once_before_item_fetch", account.id)
                                        await shared_vidman_client.login()
                                timeout_stage = "get_price_items"
                                coro = adapter.fetch_price_list_items_with_client(shared_vidman_client, price_list)
                            else:
                                timeout_stage = "get_price_items"
                                coro = adapter.fetch_price_list_items(credentials, price_list)
                            if account.source_type == "provisor":
                                fetch_task = asyncio.create_task(coro)
                                done, pending = await asyncio.wait({fetch_task}, timeout=price_list_timeout)
                                if pending:
                                    fetch_task.cancel()
                                    fetch_task.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
                                    logger.warning(
                                        "[PROVISOR_PRICE_CANCELLED] account_id=%s filial_id=%s price_name=%s message=%s",
                                        account.id,
                                        price_list_id,
                                        price_list_name,
                                        "cancelled after total timeout",
                                    )
                                    raise asyncio.TimeoutError(f"Provisor filial {price_list_id} total timeout > {price_list_timeout}s")
                                items = next(iter(done)).result()
                            else:
                                items = await asyncio.wait_for(coro, timeout=price_list_timeout)
                            timeout_stage = "parsing"
                            if account.source_type == "vidman" and isinstance(adapter, VidmanPriceService):
                                items = adapter._unified_items_from_rows(price_list=price_list, rows=items)
                            if account.source_type == "provisor":
                                item_benchmark = dict(getattr(items, "benchmark", {}) or {})
                                plk_benchmark.update(
                                    {
                                        "auth_sec": _bench_float(item_benchmark.get("auth_wait_sec")),
                                        "http_sec": _bench_float(item_benchmark.get("http_request_sec")),
                                        "pool_wait_sec": item_benchmark.get("pool_wait_sec"),
                                        "http_attempt_count": int(item_benchmark.get("http_attempt_count") or 0),
                                        "auth_retry_count": int(item_benchmark.get("auth_retry_count") or 0),
                                        "connection_reuse_scope": str(item_benchmark.get("connection_reuse_scope") or ""),
                                        "response_bytes": item_benchmark.get("response_bytes"),
                                        "json_decode_sec": _bench_float(item_benchmark.get("json_decode_sec")),
                                        "normalize_sec": _bench_float(item_benchmark.get("normalization_sec")),
                                        "items_received": int(item_benchmark.get("input_rows") or len(items or [])),
                                        "positive_price_count": item_benchmark.get("positive_price_count"),
                                        "rss_after_http_decode_mb": item_benchmark.get("rss_after_http_decode_mb"),
                                        "rss_after_normalization_mb": item_benchmark.get("rss_after_normalization_mb"),
                                    }
                                )
                            elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                            if account.source_type == "vidman":
                                logger.info(
                                    "[VW_PRICE_LIST_ITEMS_FETCHED] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s",
                                    account.id,
                                    price_list_id,
                                    price_list_name,
                                    local_updated_at,
                                    source_updated_at,
                                    len(items or []),
                                )
                            if account.source_type == "provisor":
                                aliases = tuple(provisor_aliases_by_key.get(canonical_plk_key, []))
                                if aliases:
                                    price_list = replace(price_list, source_aliases=aliases)
                                _record_provisor_price_success(account_id=account.id, filial_id=price_list_id)
                                provisor_updated_at = ""
                                inserted_date_scan_started_at = time.perf_counter()
                                for item in items or []:
                                    raw_item = getattr(item, "raw", None)
                                    if isinstance(raw_item, dict):
                                        provisor_updated_at = str(raw_item.get("insertedDate") or "").strip()
                                        if provisor_updated_at:
                                            break
                                plk_benchmark["inserted_date_scan_sec"] = round(time.perf_counter() - inserted_date_scan_started_at, 6)
                                if provisor_updated_at:
                                    price_list = replace(price_list, source_updated_at=provisor_updated_at)
                                    if local_updated_at == provisor_updated_at and local_items_count > 0:
                                        fingerprint_started_at = time.perf_counter()
                                        downloaded_fingerprint = fingerprint_unified_price_list_items(items or [])
                                        persisted_fingerprint = (
                                            fingerprint_persisted_price_list_items(db, int(local_price_list_id))
                                            if local_price_list_id is not None
                                            else ""
                                        )
                                        plk_benchmark["fingerprint_sec"] = round(time.perf_counter() - fingerprint_started_at, 6)
                                        if downloaded_fingerprint == persisted_fingerprint:
                                            logger.info("[REFRESH] source=%s price_list=%s action=skip_unchanged", account.source_type, price_list_id)
                                            logger.info(
                                                "[PROVISOR] filial=%s action=skip_unchanged reason=content_fingerprint_match updated_at=%s",
                                                price_list_id,
                                                provisor_updated_at,
                                            )
                                            provisor_audit.result(
                                                account_id=int(account.id),
                                                filial_id=price_list_id,
                                                outcome=PROVISOR_AUDIT_SKIPPED_BY_CONFIGURATION,
                                                reason_code="content_fingerprint_match",
                                                raw_rows=len(items or []),
                                                valid_rows=len(items or []),
                                                positive_price_rows=sum(1 for item in (items or []) if getattr(item, "distributor_price", None) is not None and getattr(item, "distributor_price", None) > 0),
                                                previous_rows=local_items_count,
                                                download_elapsed_sec=round(elapsed_ms / 1000, 3),
                                            )
                                            return finish_result({
                                                "ok": False,
                                                "skipped_unchanged": True,
                                                "priceList": price_list,
                                                "items": [],
                                                "localItemsCount": local_items_count,
                                                "elapsed_ms": elapsed_ms,
                                                "timeout_limit_seconds": price_list_timeout,
                                            }, outcome="unchanged", skip_reason="content_fingerprint_match")
                                        logger.info(
                                            "[PROVISOR] filial=%s action=fetch_changed reason=content_fingerprint_mismatch updated_at=%s local_updated_at=%s",
                                            price_list_id,
                                            provisor_updated_at,
                                            local_updated_at,
                                        )
                                    logger.info(
                                        "[PROVISOR] filial=%s action=fetch_changed updated_at=%s local_updated_at=%s",
                                        price_list_id,
                                        provisor_updated_at,
                                        local_updated_at,
                                    )
                            if account.source_type == "vidman":
                                logger.info(
                                    "[VIDMAN] price_list=%s action=fetch_items done items=%s elapsed_ms=%s",
                                    price_list_id,
                                    len(items or []),
                                    elapsed_ms,
                                )
                            logger.info(
                                "[REFRESH] DONE price_list=%s elapsed_ms=%s items=%s",
                                price_list_id,
                                elapsed_ms,
                                len(items or []),
                            )
                            logger.info(
                                "[PRICE_REFRESH_DONE] source=%s account_id=%s price_id=%s price_name=%s items_count=%s elapsed_ms=%s",
                                account.source_type,
                                account.id,
                                price_list_id,
                                price_list_name,
                                len(items or []),
                                elapsed_ms,
                            )
                            print(
                                f"[REFRESH] DONE price_list={price_list_id} "
                                f"elapsed_ms={elapsed_ms} items={len(items or [])}",
                                flush=True,
                            )
                            _timing(
                                f"{account_operation}:price_list:{price_list_id}",
                                "fetch_price_list_items",
                                fetch_items_started_at,
                            )
                            logger.info(
                                "%s fetched items: account_id=%s price_list_id=%s total=%s",
                                account.source_type.capitalize(),
                                account.id,
                                getattr(price_list, "price_list_id", ""),
                                len(items or []),
                            )
                            return finish_result({
                                "ok": True,
                                "priceList": price_list,
                                "items": items,
                                "oldDate": local_updated_at,
                                "newDate": source_updated_at,
                                "localItemsCount": local_items_count,
                                "elapsed_ms": elapsed_ms,
                                "timeout_limit_seconds": price_list_timeout,
                            }, outcome="refreshed")
                        except (asyncio.TimeoutError, httpx.TimeoutException):
                            price_list_name = str(getattr(price_list, "price_list_name", "") or getattr(price_list, "distributor_name", "") or price_list_id)
                            warning_message = f"Прайс {price_list_id} пропущен (timeout {PRICE_LIST_FETCH_TIMEOUT_SECONDS}s)"
                            elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                            if account.source_type == "provisor":
                                warning_message = f"Provisor price {price_list_id} skipped (timeout {price_list_timeout}s)"
                                skip_until = _record_provisor_price_timeout(account_id=account.id, filial_id=price_list_id)
                                logger.warning(
                                    "[PROVISOR_PRICE_TOTAL_TIMEOUT] account_id=%s filial_id=%s price_name=%s elapsed_ms=%s timeout_seconds=%s stage=%s",
                                    account.id,
                                    price_list_id,
                                    price_list_name,
                                    elapsed_ms,
                                    price_list_timeout,
                                    timeout_stage,
                                )
                                if skip_until is not None:
                                    logger.warning(
                                        "[PROVISOR_PRICE_SKIPPED_UNHEALTHY] account_id=%s filial_id=%s price_name=%s skip_until=%s",
                                        account.id,
                                        price_list_id,
                                        price_list_name,
                                        skip_until.isoformat(),
                                    )
                            logger.warning(
                                "[TIMEOUT_DEBUG] price_id=%s price_name=%s source=%s started_at=%s elapsed=%s stage=%s exception=%s",
                                price_list_id,
                                price_list_name,
                                account.source_type,
                                fetch_items_started_wall,
                                elapsed_ms,
                                timeout_stage,
                                "TimeoutError",
                            )
                            logger.warning(
                                "[REFRESH] SKIP price_list=%s reason=%s elapsed_ms=%s",
                                price_list_id,
                                f"timeout_{price_list_timeout}s",
                                elapsed_ms,
                            )
                            logger.warning(
                                "[PRICE_REFRESH_TIMEOUT] source=%s account_id=%s price_id=%s price_name=%s elapsed_ms=%s timeout_seconds=%s",
                                account.source_type,
                                account.id,
                                price_list_id,
                                price_list_name,
                                elapsed_ms,
                                price_list_timeout,
                            )
                            print(
                                f"[REFRESH] SKIP price_list={price_list_id} "
                                f"reason=timeout_{price_list_timeout}s elapsed_ms={elapsed_ms}",
                                flush=True,
                            )
                            if account.source_type == "provisor":
                                provisor_audit.result(
                                    account_id=int(account.id),
                                    filial_id=price_list_id,
                                    outcome=PROVISOR_AUDIT_DOWNLOAD_TIMEOUT,
                                    reason_code=f"timeout_{price_list_timeout}s",
                                    download_elapsed_sec=round(elapsed_ms / 1000, 3),
                                )
                            logger.exception(
                                "[TIMING] operation=%s step=exception elapsed_ms=%s",
                                f"{account_operation}:price_list:{price_list_id}",
                                elapsed_ms,
                            )
                            logger.warning(warning_message)
                            if account.source_type == "vidman":
                                logger.warning(
                                    "[VW_PRICE_LIST_SKIPPED] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s reason=%s",
                                    account.id,
                                    price_list_id,
                                    price_list_name,
                                    local_updated_at,
                                    source_updated_at,
                                    0,
                                    f"timeout_{price_list_timeout}s",
                                )
                            if job is not None:
                                update_job(
                                    db,
                                    job,
                                    status="running",
                                    progress=60,
                                    message=warning_message,
                                    log_level="warning",
                                    log_meta={
                                        "id": price_list_id,
                                        "name": price_list_name,
                                        "source": account.source_type,
                                        "reason": f"timeout_{price_list_timeout}s",
                                    },
                                )
                            return finish_result({
                                "ok": False,
                                "timeout": True,
                                "priceList": price_list,
                                "items": [],
                                "elapsed_ms": elapsed_ms,
                                "timeout_limit_seconds": price_list_timeout,
                                "error": warning_message,
                                "skippedInfo": {
                                    "id": price_list_id,
                                    "name": price_list_name,
                                    "source": account.source_type,
                                    "reason": f"timeout_{price_list_timeout}s",
                                    "fetch_duration_seconds": round(elapsed_ms / 1000, 3),
                                    "timeout_limit_seconds": price_list_timeout,
                                },
                            }, outcome="timeout", skip_reason=f"timeout_{price_list_timeout}s")
                        except WidmanInvalidCredentialsError:
                            elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                            logger.warning(
                                "[REFRESH] SKIP price_list=%s reason=%s elapsed_ms=%s",
                                price_list_id,
                                "invalid_credentials",
                                elapsed_ms,
                            )
                            print(
                                f"[REFRESH] SKIP price_list={price_list_id} "
                                f"reason=invalid_credentials elapsed_ms={elapsed_ms}",
                                flush=True,
                            )
                            logger.exception(
                                "[TIMING] operation=%s step=exception elapsed_ms=%s",
                                f"{account_operation}:price_list:{price_list_id}",
                                elapsed_ms,
                            )
                            logger.exception(
                                "[VW_REFRESH_ERROR] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s exception=%s",
                                account.id,
                                price_list_id,
                                price_list_name,
                                local_updated_at,
                                source_updated_at,
                                0,
                                "invalid_credentials",
                            )
                            return {
                                "ok": False,
                                "auth_error": True,
                                "priceList": price_list,
                                "error": "Неверный логин или пароль",
                            }
                        except ProvisorAuthError as e:
                            elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                            if _is_price_source_auth_failure(e):
                                provisor_audit.result(
                                    account_id=int(account.id),
                                    filial_id=price_list_id,
                                    outcome=PROVISOR_AUDIT_AUTH_FAILED,
                                    reason_code="auth_error",
                                    previous_rows=local_items_count,
                                    download_elapsed_sec=round(elapsed_ms / 1000, 3),
                                )
                                logger.warning(
                                    "[REFRESH] SKIP price_list=%s reason=auth_error elapsed_ms=%s",
                                    price_list_id,
                                    elapsed_ms,
                                )
                                return finish_result(
                                    {
                                        "ok": False,
                                        "auth_error": True,
                                        "priceList": price_list,
                                        "items": [],
                                        "elapsed_ms": elapsed_ms,
                                        "timeout_limit_seconds": price_list_timeout,
                                        "error": str(e),
                                    },
                                    outcome="failed",
                                    skip_reason="auth_error",
                                )
                            raise
                        except ProvisorRequestError as e:
                            elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                            outcome, reason_code, http_status = classify_provisor_audit_exception(e)
                            provisor_audit.result(
                                account_id=int(account.id),
                                filial_id=price_list_id,
                                outcome=outcome,
                                reason_code=reason_code,
                                http_status=http_status,
                                previous_rows=local_items_count,
                                download_elapsed_sec=round(elapsed_ms / 1000, 3),
                            )
                            logger.warning(
                                "[PROVISOR_PRICE_FAILED] account_id=%s filial_id=%s http_status=%s "
                                "retryable=%s previous_rows=%s elapsed_ms=%s",
                                account.id,
                                price_list_id,
                                e.status_code,
                                e.retryable,
                                local_items_count,
                                elapsed_ms,
                            )
                            return finish_result(
                                {
                                    "ok": False,
                                    "failed": True,
                                    "priceList": price_list,
                                    "items": [],
                                    "elapsed_ms": elapsed_ms,
                                    "timeout_limit_seconds": price_list_timeout,
                                    "error": str(e),
                                    "httpStatus": e.status_code,
                                    "retryable": e.retryable,
                                    "preservedPreviousSnapshot": True,
                                    "preservedPreviousRows": local_items_count,
                                },
                                outcome="failed",
                                skip_reason=e.__class__.__name__,
                            )
                        except Exception as e:
                            elapsed_ms = round((time.perf_counter() - fetch_items_started_at) * 1000, 2)
                            logger.warning(
                                "[REFRESH] SKIP price_list=%s reason=%s elapsed_ms=%s",
                                price_list_id,
                                e.__class__.__name__,
                                elapsed_ms,
                            )
                            print(
                                f"[REFRESH] SKIP price_list={price_list_id} "
                                f"reason={e.__class__.__name__} elapsed_ms={elapsed_ms}",
                                flush=True,
                            )
                            logger.exception(
                                "[TIMING] operation=%s step=exception elapsed_ms=%s",
                                f"{account_operation}:price_list:{price_list_id}",
                                elapsed_ms,
                            )
                            logger.exception(
                                "Failed to fetch price list items: source=%s account_id=%s price_list_id=%s",
                                account.source_type,
                                account.id,
                                getattr(price_list, "price_list_id", ""),
                            )
                            if account.source_type == "vidman":
                                logger.exception(
                                    "[VW_REFRESH_ERROR] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s exception=%s",
                                    account.id,
                                    price_list_id,
                                    price_list_name,
                                    local_updated_at,
                                    source_updated_at,
                                    0,
                                    repr(e),
                                )
                            if account.source_type == "provisor":
                                outcome, reason_code, http_status = classify_provisor_audit_exception(e)
                                provisor_audit.result(
                                    account_id=int(account.id),
                                    filial_id=price_list_id,
                                    outcome=outcome,
                                    reason_code=reason_code,
                                    http_status=http_status,
                                    download_elapsed_sec=round(elapsed_ms / 1000, 3),
                                )
                            return finish_result({"ok": False, "priceList": price_list, "error": str(e)}, outcome="failed", skip_reason=e.__class__.__name__)
                        finally:
                            async with active_fetch_lock:
                                active_fetch_count = max(0, active_fetch_count - 1)

                tasks = [] if account.source_type == "provisor" else [asyncio.create_task(fetch_one(pl)) for pl in price_lists]
                results = []
                total_price_lists = max(1, len(price_lists))
                try:
                    if account.source_type == "provisor":
                        for pl in price_lists:
                            async with provisor_pipeline_sem:
                                result = persist_provisor_result(await fetch_one(pl))
                            results.append(result)
                            processed_now = len(results)
                            provisor_audit.maybe_progress(
                                current_account=account.id,
                                current_filial=result.get("priceListId") or "",
                            )
                            if job is not None:
                                update_job(
                                    db, job, status="running",
                                    progress=40 + int((processed_now / total_price_lists) * 40),
                                    message=f"Provisor PLK {processed_now}/{total_price_lists} saved",
                                    log_level="info",
                                    log_meta={"processed": processed_now, "total": total_price_lists},
                                )
                            if isinstance(result, dict) and result.get("auth_error"):
                                status["unattempted"] = max(0, len(price_lists) - processed_now)
                                break
                    for done in asyncio.as_completed(tasks):
                        result = await done
                        results.append(result)
                        processed_now = len(results)
                        if account.source_type == "provisor":
                            price_list_for_progress = result.get("priceList") if isinstance(result, dict) else None
                            provisor_audit.maybe_progress(
                                current_account=account.id,
                                current_filial=(
                                    getattr(price_list_for_progress, "price_list_id", "")
                                    if price_list_for_progress is not None
                                    else ""
                                ),
                            )
                        if job is not None:
                            progress_now = 40 + int((processed_now / total_price_lists) * 20)
                            update_job(
                                db,
                                job,
                                status="running",
                                progress=progress_now,
                                message=f"Загружаем товары {account.source_type}: {processed_now}/{total_price_lists}",
                                log_level="info",
                                log_meta={"processed": processed_now, "total": total_price_lists},
                            )
                finally:
                    if shared_vidman_client is not None:
                        await shared_vidman_client.close()
                for result in results:
                    status["processed"] += 1
                    price_list_for_metrics = result.get("priceList") if isinstance(result, dict) else None
                    elapsed_ms_for_metrics = float(result.get("elapsed_ms") or 0) if isinstance(result, dict) else 0.0
                    if (price_list_for_metrics is not None or result.get("priceListId")) and elapsed_ms_for_metrics > 0:
                        status["fetch_duration_seconds"].append(
                            {
                                "priceListId": str(getattr(price_list_for_metrics, "price_list_id", "") or result.get("priceListId") or ""),
                                "duration": round(elapsed_ms_for_metrics / 1000, 3),
                                "timeoutLimit": result.get("timeout_limit_seconds"),
                            }
                        )
                    if isinstance(result, Exception):
                        status["errors"] += 1
                        status["failed"] += 1
                        status["results"].append({"ok": False, "error": str(result)})
                    elif result.get("ok"):
                        status["success"] += 1
                        if account.source_type == "provisor":
                            inventory["succeeded"] = int(inventory.get("succeeded") or 0) + 1
                        if result.get("items") or (account.source_type == "provisor" and int(result.get("itemsCount") or 0) > 0):
                            status["success_with_items"] += 1
                        else:
                            status["success_zero_items"] += 1
                        status["results"].append(result)
                    elif result.get("timeout"):
                        status["skipped"] += 1
                        status["skipped_timeout"] += 1
                        status["timeout"] += 1
                        status["timed_out"] += 1
                        if account.source_type == "provisor":
                            inventory["timed_out"] = int(inventory.get("timed_out") or 0) + 1
                        if result.get("skippedInfo"):
                            status["skipped_price_lists"].append(result["skippedInfo"])
                        status["results"].append(result)
                    elif result.get("skipped_heavy"):
                        status["skipped"] += 1
                        status["skipped_heavy_count"] += 1
                        status["heavy_excluded"] += 1
                        if result.get("skippedInfo"):
                            status["skipped_heavy_filials"].append(result["skippedInfo"])
                        status["results"].append(result)
                    elif result.get("skipped_unchanged"):
                        status["skipped"] += 1
                        status["skipped_unchanged"] += 1
                        status["results"].append(result)
                    elif result.get("skipped"):
                        status["skipped"] += 1
                        if result.get("skippedInfo"):
                            status["skipped_price_lists"].append(result["skippedInfo"])
                        status["results"].append(result)
                    else:
                        status["errors"] += 1
                        status["failed"] += 1
                        if account.source_type == "provisor":
                            inventory["failed"] = int(inventory.get("failed") or 0) + 1
                            if result.get("preservedPreviousSnapshot"):
                                inventory["preserved_previous_snapshots"] = int(inventory.get("preserved_previous_snapshots") or 0) + 1
                        status["results"].append(result)

                if any(isinstance(result, dict) and result.get("auth_error") for result in results):
                    status.update(
                        {
                            "source": account.source_type,
                            "status": "auth_error",
                            "ok": False,
                            "priceListsCount": 0,
                            "priceLists": 0,
                            "items": 0,
                            "skipped": int(status.get("skipped") or 0) + 1,
                            "skipped_auth_error_count": 1,
                            "errors": max(1, int(status.get("errors") or 0)),
                            "failed": max(1, int(status.get("failed") or 0)),
                            "message": "Неверный логин или пароль",
                            "statusMessage": "Неверный логин или пароль",
                        }
                    )
                else:
                    status["ok"] = status["success"] > 0
                    status["priceListsCount"] = status["success"]
                    if status.get("skipped_timeout"):
                        status["message"] = (
                            f"Обновление завершено, но {status['skipped_timeout']} прайсов пропущено по таймауту"
                        )
                    else:
                        status["message"] = (
                            f"Обновлено: {status['success']}, без изменений: {status.get('skipped_unchanged', 0)}, "
                            f"timeout: {status.get('skipped_timeout', 0)}, heavy: {status.get('skipped_heavy_count', 0)}, ошибки: {status['errors']}"
                        )
            except asyncio.CancelledError:
                if shared_vidman_client is not None:
                    await shared_vidman_client.close()
                    shared_vidman_client = None
                if provisor_adapter_entered and hasattr(adapter, "aclose"):
                    await adapter.aclose()
                    provisor_adapter_entered = False
                raise
            except WidmanInvalidCredentialsError:
                logger.exception("[TIMING] operation=%s step=exception elapsed_ms=%s", account_operation, round((time.perf_counter() - account_started_at) * 1000, 2))
                logger.warning(
                    "Vidman account skipped because of invalid credentials: account_id=%s login=%s",
                    account.id,
                    account.login,
                )
                logger.info("[VIDMAN_AUTH_ERROR_SKIPPED] account_id=%s reason=auth_error_status", account.id)
                status.update(
                    {
                        "source": "vidman",
                        "status": "auth_error",
                        "ok": False,
                        "priceListsCount": 0,
                        "priceLists": 0,
                        "items": 0,
                        "skipped": 1,
                        "skipped_auth_error_count": 1,
                        "errors": 0,
                        "message": "Неверный логин или пароль",
                        "statusMessage": "Неверный логин или пароль",
                        "results": [],
                    }
                )
            except Exception as e:
                logger.exception("[TIMING] operation=%s step=exception elapsed_ms=%s", account_operation, round((time.perf_counter() - account_started_at) * 1000, 2))
                logger.exception(
                    "price source refresh failed before item fetch: source=%s account_id=%s login=%s",
                    account.source_type,
                    account.id,
                    account.login,
                )
                status["errors"] += 1
                status["message"] = str(e)
            if shared_vidman_client is not None:
                await shared_vidman_client.close()
            if provisor_adapter_entered and hasattr(adapter, "aclose"):
                await adapter.aclose()
            if account.source_type == "vidman":
                logger.info(
                    "[VW_REFRESH_DONE] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s reason=%s",
                    account.id,
                    "",
                    "",
                    "",
                    "",
                    status.get("success", 0),
                    status.get("message", ""),
                )
            return status

    fetched_statuses = await asyncio.gather(*(fetch_account(account) for account in accounts), return_exceptions=True)
    source_slowest_price_lists: dict[str, list[dict[str, object]]] = {}
    for account, status in zip(accounts, fetched_statuses):
        account_id = int(account.id)
        account_source_type = str(account.source_type or "")
        account_login = str(account.login or "")
        if isinstance(status, Exception):
            logger.exception("price source refresh task failed: account_id=%s", account_id, exc_info=status)
            status = {
                "sourceType": account_source_type,
                "accountId": account_id,
                "login": account_login,
                "ok": False,
                "priceListsCount": 0,
                "success": 0,
                "skipped": 0,
                "errors": 1,
                "failed": 1,
                "timed_out": 0,
                "unattempted": 0,
                "processed": 0,
                    "total": 0,
                    "message": str(status),
                    "results": [],
                    "skipped_timeout": 0,
                    "skipped_unchanged": 0,
                    "skipped_heavy_count": 0,
                    "skipped_heavy_filials": [],
                    "skipped_auth_error_count": 0,
                    "skipped_price_lists": [],
                }

        persisted_ids = status.pop("_persisted_ids", [])
        saved_count = len(persisted_ids)
        if account_source_type == "provisor":
            persisted = status.get("_refreshed") or []
            refreshed.extend(persisted)
            refreshed_price_list_ids.extend(persisted_ids)
        status.pop("_refreshed", None)
        if job is not None:
            update_job(db, job, status="running", progress=80, message="Сохраняем прайсы в БД", log_level="info")
        result_rows = [x for x in status.get("results", []) if isinstance(x, dict)]
        source_slowest_price_lists.setdefault(account_source_type, []).extend(
            sorted(
                [
                    {
                        "account_id": account_id,
                        "price_id": str(getattr(x.get("priceList"), "price_list_id", "") or x.get("priceListId") or ""),
                        "price_name": str(
                            getattr(x.get("priceList"), "price_list_name", "")
                            or getattr(x.get("priceList"), "distributor_name", "")
                            or getattr(x.get("priceList"), "price_list_id", "")
                            or x.get("priceListId")
                            or ""
                        ),
                        "elapsed_ms": float(x.get("elapsed_ms") or 0),
                        "reason": str((x.get("skippedInfo") or {}).get("reason") or ("timeout" if x.get("timeout") else "")),
                    }
                    for x in result_rows
                    if float(x.get("elapsed_ms") or 0) > 0
                ],
                key=lambda row: float(row.get("elapsed_ms") or 0),
                reverse=True,
            )[:5]
        )
        total_to_save = sum(1 for x in result_rows if x.get("ok") and x.get("priceList") is not None)
        saving_index = 0
        summarized_results: list[dict[str, object]] = []
        for result in result_rows:
            summary_appended = False
            price_list = result.get("priceList")
            benchmark = dict(result.get("benchmark") or {})
            if price_list is not None and result.get("skipped_unchanged"):
                try:
                    mark_unified_price_list_checked(
                        db=db,
                        price_format_code=format_code,
                        price_list=price_list,
                        status="checked_unchanged",
                        message="Проверено успешно; исходный прайс-лист не изменился",
                    )
                except Exception:
                    logger.exception(
                        "Failed to mark unchanged price list check: source=%s account_id=%s price_list_id=%s",
                        account_source_type,
                        account_id,
                        getattr(price_list, "price_list_id", ""),
                    )
                if benchmark:
                    logged = _log_provisor_plk_benchmark(benchmark)
                    provisor_plk_benchmarks.append(logged)
                summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                summary_appended = True
            elif price_list is not None and result.get("timeout"):
                try:
                    mark_unified_price_list_checked(
                        db=db,
                        price_format_code=format_code,
                        price_list=price_list,
                        status="timeout",
                        message=str(result.get("error") or "Refresh timed out"),
                    )
                except Exception:
                    logger.exception(
                        "Failed to mark timeout price list check: source=%s account_id=%s price_list_id=%s",
                        account_source_type,
                        account_id,
                        getattr(price_list, "price_list_id", ""),
                    )
                if benchmark:
                    logged = _log_provisor_plk_benchmark(benchmark)
                    provisor_plk_benchmarks.append(logged)
                summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                summary_appended = True
            if result.get("ok") and price_list is not None:
                saving_index += 1
                price_list_id = str(getattr(price_list, "price_list_id", "") or "")
                price_list_name = str(
                    getattr(price_list, "price_list_name", "")
                    or getattr(price_list, "distributor_name", "")
                    or price_list_id
                )
                if job is not None:
                    update_job(
                        db,
                        job,
                        status="running",
                        progress=80,
                        message=f"Сохраняем прайс {saving_index}/{max(1, total_to_save)}: {price_list_name}",
                        log_level="info",
                        log_meta={
                            "source": account_source_type,
                            "accountId": account_id,
                            "priceListId": price_list_id,
                            "index": saving_index,
                            "total": total_to_save,
                        },
                    )
                save_started_at = time.perf_counter()
                try:
                    items = result.get("items") or []
                    if account_source_type == "provisor":
                        _record_provisor_plk_memory(benchmark, stage="before_db_replacement", db=db, rows=len(items))
                        _record_provisor_plk_memory(benchmark, stage="before_db", db=db, rows=len(items))
                    if not items and int(result.get("localItemsCount") or 0) > 0:
                        if account_source_type == "provisor":
                            inventory["preserved_previous_snapshots"] = int(inventory.get("preserved_previous_snapshots") or 0) + 1
                        mark_unified_price_list_checked(
                            db=db,
                            price_format_code=format_code,
                            price_list=price_list,
                            status="success_zero_items",
                            message="Проверено успешно; пустой ответ сохранил существующие строки",
                        )
                        if account_source_type == "provisor":
                            provisor_audit.result(
                                account_id=account_id,
                                filial_id=price_list_id,
                                outcome=PROVISOR_AUDIT_SUCCESS_ZERO,
                                reason_code="empty_response_preserved_previous_rows",
                                raw_rows=0,
                                valid_rows=0,
                                inserted_rows=0,
                                previous_rows=int(result.get("localItemsCount") or 0),
                                download_elapsed_sec=round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                                db_elapsed_sec=round(time.perf_counter() - save_started_at, 3),
                            )
                        refreshed.append(
                            {
                                "sourceType": account_source_type,
                                "sourceKey": canonical_provisor_source_key(account_id, price_list_id)
                                if account_source_type == "provisor"
                                else f"{account_id}:{price_list_id}",
                                "accountId": account_id,
                                "name": price_list_name,
                                "itemsCount": 0,
                                "preservedItemsCount": int(result.get("localItemsCount") or 0),
                                "status": "success_zero_items",
                                "fetchDurationSeconds": round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                                "timeoutLimitSeconds": result.get("timeout_limit_seconds"),
                            }
                        )
                        if benchmark:
                            benchmark["outcome"] = "unchanged"
                            benchmark["skip_reason"] = "empty_response_preserved_previous_rows"
                            if account_source_type == "provisor":
                                _release_provisor_result_payload(result, benchmark, db=db)
                            logged = _log_provisor_plk_benchmark(benchmark)
                            provisor_plk_benchmarks.append(logged)
                        summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                        summary_appended = True
                        continue
                    save_db = db
                    close_save_db = False
                    if account_source_type == "provisor":
                        save_db = SaveSession()
                        close_save_db = True
                    try:
                        saved = upsert_unified_price_list(
                            db=save_db,
                            price_format_code=format_code,
                            price_list=price_list,
                            items=items,
                            status="updated",
                            run_matching=False,
                        )
                        saved_id = int(saved.id)
                        saved_source_type = str(saved.source_type or "")
                        saved_source_key = str(saved.source_key or "")
                        saved_display_name = str(saved.display_name or price_list_name)
                        db_benchmark = dict(getattr(saved, "_benchmark", {}) or {})
                    finally:
                        if close_save_db:
                            save_db.close()
                            _record_provisor_plk_memory(
                                benchmark,
                                stage="after_session_close",
                                db=save_db,
                                rows=len(items),
                            )
                    db_replace_elapsed_ms = round((time.perf_counter() - save_started_at) * 1000, 2)
                    if benchmark and db_benchmark:
                        benchmark.update(
                            {
                                "db_existing_match_sec": db_benchmark.get("load_existing_match_fields_sec", 0.0),
                                "db_delete_sec": db_benchmark.get("delete_old_items_sec", 0.0),
                                "db_prepare_sec": db_benchmark.get("prepare_rows_sec", 0.0),
                                "raw_json_serialize_sec": db_benchmark.get("raw_json_serialize_sec", 0.0),
                                "db_insert_sec": db_benchmark.get("bulk_insert_sec", 0.0),
                                "db_flush_sec": db_benchmark.get("flush_sec", 0.0),
                                "db_commit_sec": db_benchmark.get("commit_sec", 0.0),
                                "db_total_sec": db_benchmark.get("total_sec", 0.0),
                                "db_existing_rows_count": db_benchmark.get("existing_rows_count", 0),
                                "db_preserved_match_fields_count": db_benchmark.get("preserved_match_fields_count", 0),
                                "db_deleted_rows_count": db_benchmark.get("deleted_rows_count", 0),
                                "db_inserted_rows_count": db_benchmark.get("inserted_rows_count", 0),
                                "rss_after_insert_mb": db_benchmark.get("rss_after_insert_mb"),
                                "rss_after_flush_mb": db_benchmark.get("rss_after_flush_mb"),
                                "rss_after_commit_mb": db_benchmark.get("rss_after_commit_mb"),
                                "identity_map_after_insert": db_benchmark.get("identity_map_after_insert"),
                                "identity_map_after_flush": db_benchmark.get("identity_map_after_flush"),
                                "identity_map_after_commit": db_benchmark.get("identity_map_after_commit"),
                            }
                        )
                    if account_source_type == "provisor":
                        logger.info(
                            "[PROVISOR_PLK_DB_REPLACE_TIMING] account_id=%s filial_id=%s rows=%s db_replace_elapsed_ms=%s",
                            account_id,
                            price_list_id,
                            len(items),
                            db_replace_elapsed_ms,
                        )
                        provisor_audit.result(
                            account_id=account_id,
                            filial_id=price_list_id,
                            outcome=PROVISOR_AUDIT_SUCCESS_NONZERO if len(items) > 0 else PROVISOR_AUDIT_SUCCESS_ZERO,
                            reason_code="saved_with_positive_rows" if len(items) > 0 else "saved_zero_rows",
                            raw_rows=len(items),
                            valid_rows=len(items),
                            positive_price_rows=sum(
                                1
                                for item in items
                                if getattr(item, "distributor_price", None) is not None
                                and getattr(item, "distributor_price", None) > 0
                            ),
                            zero_price_rows=sum(
                                1
                                for item in items
                                if getattr(item, "distributor_price", None) is None
                                or getattr(item, "distributor_price", None) <= 0
                            ),
                            inserted_rows=len(items),
                            previous_rows=int(result.get("localItemsCount") or 0),
                            download_elapsed_sec=round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                            db_elapsed_sec=round(db_replace_elapsed_ms / 1000, 3),
                        )
                    refreshed_price_list_ids.append(saved_id)
                    if account_source_type == "vidman":
                        logger.info(
                            "[VW_PRICE_LIST_SAVED] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s",
                            account_id,
                            price_list_id,
                            price_list_name,
                            result.get("oldDate") or "",
                            getattr(price_list, "source_updated_at", "") or saved.source_updated_at or "",
                            len(items),
                        )
                    _timing(f"{operation}:account:{account_id}:price_list:{price_list_id}", "normalize/map_items", save_started_at)
                    _timing(f"{operation}:account:{account_id}:price_list:{price_list_id}", "save_to_db", save_started_at)
                    refreshed.append(
                        {
                            "sourceType": saved_source_type,
                            "sourceKey": saved_source_key,
                            "accountId": account_id,
                            "name": saved_display_name,
                            "itemsCount": len(items),
                            "fetchDurationSeconds": round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                            "timeoutLimitSeconds": result.get("timeout_limit_seconds"),
                        }
                    )
                    saved_count += 1
                    if account_source_type == "provisor":
                        inventory["persisted_snapshots"] = int(inventory.get("persisted_snapshots") or 0) + 1
                    if job is not None:
                        update_job(
                            db,
                            job,
                            status="running",
                            progress=80,
                            message=f"Сохранён прайс {saving_index}/{max(1, total_to_save)}: {saved_display_name}",
                            log_level="info",
                            log_meta={
                                "source": saved_source_type,
                                "sourceKey": saved_source_key,
                                "accountId": account_id,
                                "itemsCount": len(items),
                            },
                        )
                    if benchmark:
                        if account_source_type == "provisor":
                            _release_provisor_result_payload(result, benchmark, db=db)
                        logged = _log_provisor_plk_benchmark(benchmark)
                        provisor_plk_benchmarks.append(logged)
                    summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                    summary_appended = True
                except Exception as e:
                    elapsed_ms = round((time.perf_counter() - save_started_at) * 1000, 2)
                    db.rollback()
                    if account_source_type == "provisor":
                        provisor_audit.result(
                            account_id=account_id,
                            filial_id=price_list_id,
                            outcome=PROVISOR_AUDIT_DB_REPLACE_FAILED,
                            reason_code=e.__class__.__name__,
                            raw_rows=len(result.get("items") or []),
                            valid_rows=len(result.get("items") or []),
                            previous_rows=int(result.get("localItemsCount") or 0),
                            download_elapsed_sec=round(float(result.get("elapsed_ms") or 0) / 1000, 3),
                            db_elapsed_sec=round(elapsed_ms / 1000, 3),
                        )
                    logger.exception(
                        "[TIMING] operation=%s step=exception elapsed_ms=%s",
                        f"{operation}:account:{account_id}:price_list:{price_list_id}",
                        elapsed_ms,
                    )
                    logger.exception(
                        "Failed to save price list: source=%s account_id=%s price_list_id=%s",
                        account_source_type,
                        account_id,
                        price_list_id,
                    )
                    if account_source_type == "vidman":
                        logger.exception(
                            "[VW_REFRESH_ERROR] account_id=%s price_id=%s price_name=%s old_date=%s new_date=%s items_count=%s exception=%s",
                            account_id,
                            price_list_id,
                            price_list_name,
                            result.get("oldDate") or "",
                            getattr(price_list, "source_updated_at", "") or "",
                            len(result.get("items") or []),
                            repr(e),
                        )
                    if _is_sqlite_full(e):
                        raise RuntimeError(
                            "SQLite database or disk is full while saving competitor price lists. "
                            "Free disk space or reduce stored raw payloads, then run refresh again."
                        ) from e
                    status["errors"] = int(status.get("errors") or 0) + 1
                    status["success"] = max(0, int(status.get("success") or 0) - 1)
                    errors.append(f"{account_source_type} / {account_login} / {price_list_name}: {e}")
                    if benchmark:
                        benchmark["outcome"] = "failed"
                        benchmark["skip_reason"] = e.__class__.__name__
                        benchmark["total_sec"] = round(time.perf_counter() - save_started_at + _bench_float(benchmark.get("total_sec")), 6)
                        if account_source_type == "provisor":
                            _release_provisor_result_payload(result, benchmark, db=db)
                        logged = _log_provisor_plk_benchmark(benchmark)
                        provisor_plk_benchmarks.append(logged)
                    summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                    summary_appended = True
            elif result.get("error"):
                errors.append(f"{account_source_type} / {account_login}: {result.get('error')}")
                if benchmark:
                    logged = _log_provisor_plk_benchmark(benchmark)
                    provisor_plk_benchmarks.append(logged)
                summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                summary_appended = True
            elif benchmark and not result.get("skipped_unchanged") and not result.get("timeout"):
                logged = _log_provisor_plk_benchmark(benchmark)
                provisor_plk_benchmarks.append(logged)
                summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                summary_appended = True
            elif not (result.get("ok") and price_list is not None) and not summary_appended:
                summarized_results.append(_provisor_result_summary(result, account_id=account_id, source_type=account_source_type))
                summary_appended = True
            if account_source_type == "provisor":
                result.clear()
        status["results"] = summarized_results

        account_row = db.get(PriceSourceAccount, account_id)
        if account_row is not None:
            available_count = (
                saved_count
                + int(status.get("skipped_unchanged") or 0)
                + int(status.get("skipped_heavy_count") or 0)
                + int(status.get("success_zero_items") or 0)
            )
            has_auth_error = (
                str(status.get("status") or "").strip().lower() == "auth_error"
                or bool(status.get("auth_error"))
                or int(status.get("skipped_auth_error_count") or 0) > 0
            )
            if has_auth_error:
                account_row.status = "auth_error"
            elif account_source_type == "provisor" or available_count > 0:
                account_row.status = "connected"
            else:
                account_row.status = "auth_error"
            account_row.status_message = str(status.get("message") or "")[:512]
            if available_count > 0:
                account_row.last_success_at = now_kz_naive()
            account_row.price_lists_count = available_count
            account_row.updated_at = now_kz_naive()
        commit_started_at = time.perf_counter()
        db.commit()
        _timing(f"{operation}:account:{account_id}", "commit", commit_started_at)
        if account_source_type == "provisor":
            provisor_audit.account_summary(account_id=account_id, failed=bool(int(status.get("errors") or 0)))

        status["ok"] = (
            saved_count
            + int(status.get("skipped_unchanged") or 0)
            + int(status.get("skipped_heavy_count") or 0)
            + int(status.get("success_zero_items") or 0)
        ) > 0
        status["priceListsCount"] = saved_count + int(status.get("skipped_unchanged") or 0) + int(status.get("success_zero_items") or 0)
        account_statuses.append(status)
        if status.get("skipped_price_lists"):
            errors.extend(
                [
                    f"{item.get('source')} / {item.get('name') or item.get('id')}: нет ответа за {PRICE_LIST_FETCH_TIMEOUT_SECONDS} секунд"
                    for item in status.get("skipped_price_lists", [])
                ]
            )

        source_summary = progress["bySource"].setdefault(
            account_source_type,
            {
                "total": 0,
                "processed": 0,
                "success": 0,
                "skipped": 0,
                "errors": 0,
                "failed": 0,
                "timed_out": 0,
                "unattempted": 0,
            },
        )
        for key in ("total", "processed", "success", "skipped", "errors", "failed", "timed_out", "unattempted"):
            source_summary[key] += int(status.get(key) or 0)
            progress[key] += int(status.get(key) or 0)
        source_summary["skipped_timeout"] = int(source_summary.get("skipped_timeout") or 0) + int(status.get("skipped_timeout") or 0)
        progress["skipped_timeout"] = int(progress.get("skipped_timeout") or 0) + int(status.get("skipped_timeout") or 0)
        source_summary["skipped_unchanged"] = int(source_summary.get("skipped_unchanged") or 0) + int(status.get("skipped_unchanged") or 0)
        progress["skipped_unchanged"] = int(progress.get("skipped_unchanged") or 0) + int(status.get("skipped_unchanged") or 0)
        source_summary["skipped_heavy"] = int(source_summary.get("skipped_heavy") or 0) + int(status.get("skipped_heavy_count") or 0)
        progress["skipped_heavy"] = int(progress.get("skipped_heavy") or 0) + int(status.get("skipped_heavy_count") or 0)
        source_summary["skipped_auth_error_count"] = int(source_summary.get("skipped_auth_error_count") or 0) + int(status.get("skipped_auth_error_count") or 0)
        progress["skipped_auth_error_count"] = int(progress.get("skipped_auth_error_count") or 0) + int(status.get("skipped_auth_error_count") or 0)
        source_summary["success_with_items"] = int(source_summary.get("success_with_items") or 0) + int(status.get("success_with_items") or 0)
        progress["success_with_items"] = int(progress.get("success_with_items") or 0) + int(status.get("success_with_items") or 0)
        source_summary["success_zero_items"] = int(source_summary.get("success_zero_items") or 0) + int(status.get("success_zero_items") or 0)
        progress["success_zero_items"] = int(progress.get("success_zero_items") or 0) + int(status.get("success_zero_items") or 0)
        source_summary["timeout"] = int(source_summary.get("timeout") or 0) + int(status.get("timeout") or 0)
        progress["timeout"] = int(progress.get("timeout") or 0) + int(status.get("timeout") or 0)
        source_summary["heavy_excluded"] = int(source_summary.get("heavy_excluded") or 0) + int(status.get("heavy_excluded") or 0)
        progress["heavy_excluded"] = int(progress.get("heavy_excluded") or 0) + int(status.get("heavy_excluded") or 0)
        source_summary.setdefault("fetch_duration_seconds", [])
        progress.setdefault("fetch_duration_seconds", [])
        source_summary["fetch_duration_seconds"].extend(status.get("fetch_duration_seconds") or [])
        progress["fetch_duration_seconds"].extend(status.get("fetch_duration_seconds") or [])
        source_summary.setdefault("skipped_heavy_filials", [])
        progress.setdefault("skipped_heavy_filials", [])
        source_summary["skipped_heavy_filials"].extend(status.get("skipped_heavy_filials") or [])
        progress["skipped_heavy_filials"].extend(status.get("skipped_heavy_filials") or [])

    for source, summary in progress.get("bySource", {}).items():
        slowest = sorted(
            source_slowest_price_lists.get(source, []),
            key=lambda row: float(row.get("elapsed_ms") or 0),
            reverse=True,
        )[:5]
        summary["slowest_price_lists"] = slowest
        elapsed_ms = round((time.perf_counter() - source_started_at) * 1000, 2)
        logger.info(
            "[REFRESH_SOURCE_SUMMARY] source=%s accounts_count=%s total=%s success=%s timeout=%s failed=%s skipped=%s skipped_heavy=%s skipped_auth_error=%s elapsed_ms=%s slowest_price_lists=%s",
            source,
            source_counts.get(source, 0),
            int(summary.get("total") or 0),
            int(summary.get("success") or 0),
            int(summary.get("skipped_timeout") or 0),
            int(summary.get("errors") or 0),
            int(summary.get("skipped") or 0),
            int(summary.get("skipped_heavy") or 0),
            int(summary.get("skipped_auth_error_count") or 0),
            elapsed_ms,
            slowest,
        )
        print(
            f"[REFRESH_SOURCE_SUMMARY] source={source} accounts_count={source_counts.get(source, 0)} "
            f"total={int(summary.get('total') or 0)} success={int(summary.get('success') or 0)} "
            f"timeout={int(summary.get('skipped_timeout') or 0)} failed={int(summary.get('errors') or 0)} "
            f"skipped={int(summary.get('skipped') or 0)} skipped_heavy={int(summary.get('skipped_heavy') or 0)} "
            f"skipped_auth_error={int(summary.get('skipped_auth_error_count') or 0)} "
            f"elapsed_ms={elapsed_ms} slowest_price_lists={slowest}",
            flush=True,
        )

    rebuild_summary = {}
    percentile_rebuild_summary = {}
    if pf_for_refresh is not None and run_rebuild_after_refresh:
        if job is not None:
            update_job(db, job, status="running", progress=90, message="Пересобираем цены выбранных конкурентов", log_level="info")
        rebuild_started_at = time.perf_counter()
        affected_price_format_ids = sorted(
            {
                price_format_id
                for price_list_id in refreshed_price_list_ids
                for price_format_id in selected_price_format_ids_for_competitor_price_list(
                    db=db,
                    competitor_price_list_id=int(price_list_id),
                )
            }
        )
        per_format_rebuilds = {}
        for price_format_id in affected_price_format_ids:
            sync_selected_competitor_configs(db=db, price_format_id=price_format_id)
            per_format_rebuilds[str(price_format_id)] = rebuild_competitor_prices_for_selected(
                db=db,
                price_format_id=price_format_id,
                commit_between_lists=True,
            )
        rebuild_summary = {
            "affected_price_format_ids": affected_price_format_ids,
            "per_format": per_format_rebuilds,
        }
        db.commit()
        for price_format_id in affected_price_format_ids:
            enqueue_percentile_preparation(db=db, price_format_id=int(price_format_id), reason="source_refresh_completed")
        _timing(operation, "rebuild_selected_competitor_prices", rebuild_started_at)
    else:
        logger.info(
            '[REFRESH_NO_MATCHING] format_code=%s message="Refresh completed without matching/rebuild"',
            format_code,
        )
        if refreshed_price_list_ids:
            percentile_started_at = time.perf_counter()
            if job is not None:
                update_job(
                    db,
                    job,
                    status="running",
                    progress=90,
                    message="percentile_rebuild_started",
                    log_level="info",
                    log_meta={"priceListIds": sorted(set(refreshed_price_list_ids))},
                )
            try:
                percentile_rebuild_summary = recalculate_percentiles_for_price_lists(
                    db=db,
                    competitor_price_list_ids=refreshed_price_list_ids,
                )
                db.commit()
                retry_waiting_percentile_preparations(db=db, start_worker=True)
                if job is not None:
                    update_job(
                        db,
                        job,
                        status="running",
                        progress=95,
                        message="percentile_rebuild_completed",
                        log_level="info",
                        log_meta=percentile_rebuild_summary,
                    )
                _timing(operation, "scoped_percentile_rebuild", percentile_started_at)
            except Exception as e:
                db.rollback()
                percentile_rebuild_summary = {
                    "status": "failed",
                    "error": str(e),
                    "priceListIds": sorted(set(refreshed_price_list_ids)),
                    "percentileElapsedSec": round(time.perf_counter() - percentile_started_at, 3),
                }
                if job is not None:
                    update_job(
                        db,
                        job,
                        status="running",
                        progress=95,
                        message="percentile_rebuild_failed",
                        log_level="warning",
                        log_meta=percentile_rebuild_summary,
                    )
                logger.exception("[PERCENTILE_REBUILD_FAILED] source_price_list_ids=%s", sorted(set(refreshed_price_list_ids)))

    _timing(operation, "finish", refresh_started_at)
    _timing(operation, "total_ms", refresh_started_at)
    updated_count = int(progress.get("success") or 0)
    skipped_unchanged = int(progress.get("skipped_unchanged") or 0)
    skipped_timeout = int(progress.get("skipped_timeout") or 0)
    error_count = int(progress.get("errors") or 0)
    progress["updated_count"] = updated_count
    progress["error_count"] = error_count
    progress["skipped_heavy_count"] = int(progress.get("skipped_heavy") or 0)
    provisor_audit_summary = provisor_audit.log_summary()
    progress["provisor_audit"] = provisor_audit_summary
    provisor_benchmark_summary = _aggregate_provisor_benchmarks(
        provisor_plk_benchmarks,
        wall_clock_sec=time.perf_counter() - refresh_started_at,
        discovered=int(inventory.get("raw_plk_candidates") or 0),
        percentile_total_sec=_bench_float(percentile_rebuild_summary.get("percentile_total_sec") if isinstance(percentile_rebuild_summary, dict) else 0),
    )
    progress["provisor_benchmark"] = provisor_benchmark_summary
    logger.info("[PROVISOR_REFRESH_BENCHMARK] %s", json.dumps(provisor_benchmark_summary, ensure_ascii=False, sort_keys=True))
    if refresh_source in {"all", "provisor"}:
        _record_provisor_plk_memory(
            {"account_id": None, "filial_id": ""},
            stage="refresh_finish",
            db=db,
            results_entries=len(refreshed),
            status_results_entries=sum(len(status.get("results") or []) for status in account_statuses if isinstance(status, dict)),
        )
    logger.info(
        "[PROVISOR_REFRESH_INVENTORY] refresh_id=%s requested_by=%s mode=%s raw_candidates=%s unique_plk=%s duplicates=%s queued=%s started=%s succeeded=%s failed=%s timed_out=%s skipped=%s persisted_snapshots=%s preserved_previous_snapshots=%s duration_seconds=%s",
        inventory.get("refresh_id") or "",
        inventory.get("requested_by") or "",
        inventory.get("mode") or "",
        int(inventory.get("raw_plk_candidates") or 0),
        int(inventory.get("unique_plk") or 0),
        int(inventory.get("duplicates") or 0),
        int(inventory.get("queued") or 0),
        int(inventory.get("started") or 0),
        int(inventory.get("succeeded") or 0),
        int(inventory.get("failed") or 0),
        int(inventory.get("timed_out") or 0),
        int(inventory.get("skipped") or 0),
        int(inventory.get("persisted_snapshots") or 0),
        int(inventory.get("preserved_previous_snapshots") or 0),
        round(time.perf_counter() - refresh_started_at, 3),
    )
    return {
        "source": refresh_source,
        "accounts_requested": requested_account_ids,
        "accounts_processed": processed_account_ids,
        "accounts_skipped": skipped_requested_account_ids,
        "updated_count": updated_count,
        "skipped_unchanged": skipped_unchanged,
        "skipped_timeout": skipped_timeout,
        "skipped_heavy_count": int(progress.get("skipped_heavy") or 0),
        "skipped_heavy_filials": progress.get("skipped_heavy_filials") or [],
        "skipped_auth_error_count": int(progress.get("skipped_auth_error_count") or 0),
        "error_count": error_count,
        "refreshed": refreshed,
        "errors": errors,
        "accounts": account_statuses,
        "progress": progress,
        "provisorAudit": provisor_audit_summary,
        "provisorBenchmark": provisor_benchmark_summary,
        "inventory": inventory,
        "rebuild": rebuild_summary,
        "percentileRebuild": percentile_rebuild_summary,
        "items": list_competitor_price_lists(db=db, price_format_code=format_code),
    }


async def _run_refresh_price_lists_job(db: Session, job: Job, *, format_code: str, payload: dict) -> dict:
    update_job(db, job, status="running", progress=10, message="Загружаем аккаунты", log_level="info")
    result = await _run_refresh_price_lists_logic(format_code=format_code, payload=payload, db=db, job=job)
    job = db.get(Job, job.id)
    if job is not None:
        progress = (result.get("progress") or {}) if isinstance(result, dict) else {}
        failed = int(progress.get("failed") or progress.get("errors") or 0)
        timed_out = int(progress.get("timed_out") or progress.get("timeout") or 0)
        unattempted = int(progress.get("unattempted") or 0)
        success = int(progress.get("success") or 0)
        adverse = failed + timed_out + unattempted
        if adverse:
            terminal_status = "partial_success" if success else "error"
            message = (
                f"Refresh incomplete: successful={success}, failed={failed}, "
                f"timed_out={timed_out}, unattempted={unattempted}."
            )
        else:
            terminal_status = "running"
            message = "Обновление прайс-листов готово"
        update_job(
            db,
            job,
            status=terminal_status,
            progress=100,
            message=message,
            result=result,
            error=message if terminal_status == "error" else None,
            log_level="warning" if adverse else "info",
        )
    return result


async def _run_refresh_price_lists_job_with_mutex(
    db: Session,
    job: Job,
    *,
    format_code: str,
    payload: dict,
    global_owner_token: str | None,
) -> dict:
    try:
        return await _run_refresh_price_lists_job(db, job, format_code=format_code, payload=payload)
    finally:
        if global_owner_token:
            release_global_refresh_lock(db, owner_token=global_owner_token)
            logger.info("[REFRESH_MUTEX] source=%s action=released", _refresh_source_from_payload(payload or {}))


async def _run_generate_price_job(db: Session, job: Job, *, price_format_id: int, payload: dict | None = None) -> dict:
    return await asyncio.to_thread(_run_generate_price_job_thread, job.id, price_format_id, payload or {})


def _run_generate_price_job_thread(job_id: str, price_format_id: int, payload: dict) -> dict:
    db = SessionLocal()
    try:
        job = db.get(Job, job_id)
        if job is None:
            raise ValueError(f"job not found: {job_id}")
        return _run_generate_price_job_sync(db, job, price_format_id=price_format_id, payload=payload)
    finally:
        db.close()


def _run_generate_price_job_sync(db: Session, job: Job, *, price_format_id: int, payload: dict | None = None) -> dict:
    payload = payload or {}
    logger.info("[GENERATE] start price_format_id=%s", price_format_id)
    update_job(db, job, status="running", progress=10, message="Загружаем выбранные прайсы", log_level="info")
    products_loaded = int(db.execute(select(func.count(Product.id))).scalar_one() or 0)
    logger.info("[GENERATE] products_loaded=%s", products_loaded)
    update_job(db, job, status="running", progress=25, message="Строим индексы товаров", log_level="info")
    update_job(db, job, status="running", progress=45, message="Matching выбранных прайсов", log_level="info")
    selected_price_lists_count = len(get_assigned_competitor_price_lists(db=db, price_format_id=price_format_id))
    logger.info(
        "[GENERATE_MATCHING_START] format_code=%s selected_price_lists_count=%s",
        job.format_code or payload.get("format_code") or payload.get("price_format_code") or "",
        selected_price_lists_count,
    )
    pf_for_generation = db.get(PriceFormat, price_format_id)
    mode = str((pf_for_generation.competitor_price_mode if pf_for_generation else None) or "regular").strip().lower()
    if mode not in {"regular", "percentile", "mixed"}:
        mode = "regular"
    percentile_mode = mode in {"percentile", "mixed"}
    physical_mode = mode in {"regular", "mixed"}
    if percentile_mode and pf_for_generation is not None:
        ensure_percentile_ready_for_generation(db, pf_for_generation)
    if percentile_mode and not physical_mode:
        summary = {"percentile_mode": {"skippedRawCompetitorPriceRebuild": True}}
    else:
        summary = rebuild_competitor_prices_for_selected(db=db, price_format_id=price_format_id, commit_between_lists=True)
    update_job(db, job, status="running", progress=70, message="Пересборка competitor_prices завершена", result={"summary": summary}, log_level="info")
    db.commit()
    competitor_prices_loaded = int(
        db.execute(
            select(func.count(CompetitorPrice.id))
            .where(CompetitorPrice.price_format_id == price_format_id)
            .where(CompetitorPrice.product_id.is_not(None))
        ).scalar_one()
        or 0
    )
    if percentile_mode and not physical_mode:
        competitor_prices_loaded = int(
            db.execute(
                select(func.count(CompetitorPricePercentile.id))
                .where(CompetitorPricePercentile.price_format_id == price_format_id)
                .where(CompetitorPricePercentile.value.is_not(None))
            ).scalar_one()
            or 0
        )
        if competitor_prices_loaded <= 0:
            competitor_prices_loaded = global_emit_percentile_rows_count(
                db=db,
                target_price_format_id=price_format_id,
                require_value=True,
            )
        logger.info("[GENERATE] percentile_rows_loaded=%s", competitor_prices_loaded)
    coverage_values = [float(row.get("coverage") or row.get("matchRate") or 0) for row in summary.values() if isinstance(row, dict)]
    coverage = round(sum(coverage_values) / len(coverage_values), 2) if coverage_values else 0
    logger.info("[GENERATE] competitor_prices_loaded=%s", competitor_prices_loaded)
    logger.info("[GENERATE] coverage=%s", coverage)
    if competitor_prices_loaded <= 0:
        raise ValueError("данные ещё не готовы: competitor_prices не сформированы")

    price_format_code = str(payload.get("price_format_code") or payload.get("format_code") or job.format_code or "").strip()
    activation_date = None
    raw_activation = payload.get("activation_date")
    if isinstance(raw_activation, str) and raw_activation.strip():
        activation_date = date.fromisoformat(raw_activation.strip())
    as_of = activation_date or date.today()
    price_list_number = payload.get("price_list_number")
    if not isinstance(price_list_number, str) or not price_list_number.strip():
        price_list_number = f"{price_format_code}_{as_of.isoformat()}"
    user = payload.get("user")
    user_s = user.strip() if isinstance(user, str) else "UI"
    region_id = int(payload["region"]) if payload.get("region") is not None else None
    update_job(db, job, status="running", progress=90, message="Записываем результат", log_level="info")
    calculated_count = calculate_prices(
        db=db,
        price_format_code=price_format_code,
        price_list_number=price_list_number,
        as_of=as_of,
        activation_date=activation_date,
        user=user_s,
        region_id=region_id,
    )
    if calculated_count == 0:
        raise ValueError("Нет товаров для расчёта. Сначала загрузите Excel с товарами.")
    return {"summary": summary, "price_list_number": price_list_number, "calculated_count": calculated_count}


@app.get("/api/price-formats/{format_code}/lists")
def get_lists_for_format(format_code: str):
    return data.LISTS_BY_FORMAT.get(format_code, [])


@app.get("/api/price-formats/{format_code}/counterparties")
def get_counterparties_for_format(format_code: str):
    return data.COUNTERPARTIES_BY_FORMAT.get(format_code, [])


@app.get("/api/price-formats/{format_code}/settings")
def get_settings_for_format(
    format_code: str,
    db: Session = Depends(get_db),
    current_user: AppUser | None = Depends(get_current_user),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if not pf:
        return data.PRICING_SETTINGS_BY_FORMAT.get(format_code) or data.PRICING_SETTINGS_BY_FORMAT.get(
            "ИПЛ_01_001"
        )

    if current_user is not None:
        _ensure_price_format_access(pf, current_user)

    ranges = db.execute(
        select(MarkupRange)
        .where(MarkupRange.price_format_id == pf.id)
        .order_by(MarkupRange.cost_from.asc())
    ).scalars().all()

    bend_rows = db.execute(
        select(BendRange)
        .where(BendRange.price_format_id == pf.id)
        .order_by(BendRange.price_from.asc())
    ).scalars().all()

    no_competitor_rows = db.execute(
        select(NoCompetitorMarkupRange)
        .where(NoCompetitorMarkupRange.price_format_id == pf.id)
        .order_by(NoCompetitorMarkupRange.cost_from.asc())
    ).scalars().all()

    pricing_rule = resolve_price_format_pricing_rule(db=db, pf=pf)
    return {
        "name": pf.name,
        "code": pf.code,
        "branch": pf.branch,
        "priceListType": pf.price_list_type,
        "sapBranchCode": pf.sap_branch_code,
        "sequenceNumber": pf.sequence_number,
        "referenceBranchId": pf.reference_branch_id or "",
        "sapCategory": pf.sap_category or "",
        "pricingRule": pricing_rule["pricingRuleName"],
        "pricingRuleId": pricing_rule["pricingRuleId"],
        "pricingRuleCode": pricing_rule["pricingRuleCode"],
        "pricingRuleName": pricing_rule["pricingRuleName"],
        "appliedMarkupTemplateId": int(pf.applied_markup_template_id) if getattr(pf, "applied_markup_template_id", None) is not None else None,
        "appliedBendTemplateId": int(pf.applied_bend_template_id) if getattr(pf, "applied_bend_template_id", None) is not None else None,
        "appliedNoCompetitorTemplateId": int(pf.applied_no_competitor_template_id) if getattr(pf, "applied_no_competitor_template_id", None) is not None else None,
        "appliedRoundingRuleId": int(pf.rounding_rule_id) if pf.rounding_rule_id is not None else None,
        "roundingRuleId": int(pf.rounding_rule_id) if pf.rounding_rule_id is not None else None,
        "appliedRule": pricing_rule_application_status(db=db, pf=pf),
        "competitorPriceMode": pf.competitor_price_mode or "regular",
        "percentileNumber": int(pf.percentile_number or 10),
        "deflectionPercent": float(pf.progib or 0),
        "includeVAT": True,
        "useMinCompetitor": True,
        "considerStock": False,
        "recommendedMarkups": [
            {
                "id": idx + 1,
                "lowerBound": float(r.cost_from),
                "upperBound": float(r.cost_to) if r.cost_to is not None else 99999999,
                "markupPercent": float(r.markup_percent) * 100,
            }
            for idx, r in enumerate(ranges)
        ],
        "bendRanges": [
            {
                "id": idx + 1,
                "priceFrom": float(r.price_from),
                "bendPercent": float(r.bend_percent),
            }
            for idx, r in enumerate(bend_rows)
        ],
        "noCompetitorMarkups": [
            {
                "id": idx + 1,
                "lowerBound": float(r.cost_from),
                "upperBound": float(r.cost_to) if r.cost_to is not None else 99999999,
                "markupPercent": float(r.markup_percent) * 100,
            }
            for idx, r in enumerate(no_competitor_rows)
        ],
        "percentilePreparation": percentile_preparation_to_dict(db, int(pf.id)),
    }


@app.put("/api/price-formats/{format_code}/settings")
def put_settings_for_format(
    format_code: str,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: AppUser = Depends(require_write_access),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code)).scalars().first()
    if pf is None:
        raise HTTPException(status_code=404, detail="price format not found")
    _ensure_price_format_access(pf, current_user)
    _acquire_price_format_config_locks_or_409(db, [int(pf.id)])
    percentile_relevant_change = False
    repair_generated_code = bool(payload.get("repairGeneratedCode") or payload.get("repair_generated_code"))

    if "code" in payload and str(payload.get("code") or "").strip() not in {"", pf.code}:
        raise HTTPException(status_code=400, detail="code is immutable")
    if repair_generated_code:
        try:
            repair_price_format_generated_code(
                db,
                pf,
                price_list_type=payload.get("priceListType", payload.get("price_list_type")),
                branch=payload.get("branch"),
                sequence_number=payload.get("sequenceNumber", payload.get("sequence_number")),
            )
        except ValueError as exc:
            _raise_value_error(exc)
    elif "priceListType" in payload or "price_list_type" in payload:
        raw_type = payload.get("priceListType", payload.get("price_list_type"))
        if raw_type not in (None, ""):
            try:
                next_type = normalize_price_list_type(raw_type)
            except ValueError as exc:
                _raise_value_error(exc)
            if next_type != (pf.price_list_type or ""):
                raise HTTPException(status_code=400, detail="priceListType is immutable")
    if not repair_generated_code and ("sapBranchCode" in payload or "sap_branch_code" in payload):
        next_sap_branch_code = str(payload.get("sapBranchCode", payload.get("sap_branch_code")) or "").strip()
        if next_sap_branch_code != (pf.sap_branch_code or ""):
            raise HTTPException(status_code=400, detail="sapBranchCode is immutable")
    if not repair_generated_code and ("sequenceNumber" in payload or "sequence_number" in payload):
        next_sequence = payload.get("sequenceNumber", payload.get("sequence_number"))
        if next_sequence not in (None, ""):
            try:
                parsed_sequence = int(next_sequence)
            except Exception:
                raise HTTPException(status_code=400, detail="sequenceNumber is immutable")
            if parsed_sequence != int(pf.sequence_number or 0):
                raise HTTPException(status_code=400, detail="sequenceNumber is immutable")
    if isinstance(payload.get("name"), str):
        next_name = str(payload["name"]).strip()
        if not next_name:
            raise HTTPException(status_code=400, detail="name is required")
        pf.name = next_name
    if not repair_generated_code and isinstance(payload.get("branch"), str):
        raw_branch = str(payload["branch"]).strip()
        next_branch = raw_branch
        if pf.branch != raw_branch:
            next_branch = _canonical_user_selected_branch(next_branch)
        if next_branch != (pf.branch or ""):
            raise HTTPException(status_code=400, detail="branch is immutable")
    if "referenceBranchId" in payload or "reference_branch_id" in payload:
        pf.reference_branch_id = str(payload.get("referenceBranchId") or payload.get("reference_branch_id") or "").strip()
    if "sapCategory" in payload or "sap_category" in payload:
        try:
            pf.sap_category = validate_sap_category_payload(payload.get("sapCategory", payload.get("sap_category")))
        except SapExportError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc))
    if isinstance(payload.get("pricingRule"), str):
        pf.pricing_rule = payload["pricingRule"]
    if "roundingRuleId" in payload and payload.get("roundingRuleId") in (None, "", "none"):
        pf.rounding_rule_id = None
    if payload.get("roundingRuleId") not in (None, "", "none"):
        try:
            pf.rounding_rule_id = int(payload.get("roundingRuleId"))
        except Exception:
            pass
    if payload.get("pricingRuleId") not in (None, ""):
        try:
            apply_pricing_rule_to_format(db=db, format_code=pf.code, rule_id=int(payload.get("pricingRuleId")))
            return get_settings_for_format(format_code=pf.code, db=db, current_user=current_user)
        except Exception:
            db.rollback()
            raise
    if payload.get("competitorPriceMode") in {"regular", "percentile", "mixed"}:
        percentile_relevant_change = percentile_relevant_change or str(pf.competitor_price_mode or "regular") != str(payload["competitorPriceMode"])
        pf.competitor_price_mode = payload["competitorPriceMode"]
    if payload.get("percentileNumber") is not None:
        try:
            pct = int(payload.get("percentileNumber"))
            if pct in {10, 20, 30, 40, 50, 60, 70, 80, 90}:
                pf.percentile_number = pct
        except Exception:
            pass

    deflection = payload.get("deflectionPercent")
    if deflection is not None:
        try:
            pf.progib = float(deflection)
        except Exception:
            pass

    # Replace markup ranges
    rec = payload.get("recommendedMarkups")
    if isinstance(rec, list):
        pf.applied_markup_template_id = None
        db.execute(delete(MarkupRange).where(MarkupRange.price_format_id == pf.id))
        for row in rec:
            if not isinstance(row, dict):
                continue
            lb = row.get("lowerBound")
            ub = row.get("upperBound")
            mp = row.get("markupPercent")
            try:
                lb_f = float(lb)
                ub_f = float(ub) if ub is not None else None
                mp_f = float(mp)
            except Exception:
                continue

            db.add(
                MarkupRange(
                    price_format_id=pf.id,
                    cost_from=lb_f,
                    cost_to=ub_f,
                    markup_percent=mp_f / 100.0,
                )
            )

    # Replace bend ranges (step table by competitor price)
    bends = payload.get("bendRanges")
    if isinstance(bends, list):
        pf.applied_bend_template_id = None
        db.execute(delete(BendRange).where(BendRange.price_format_id == pf.id))
        for row in bends:
            if not isinstance(row, dict):
                continue
            pf_raw = row.get("priceFrom")
            bp_raw = row.get("bendPercent")
            try:
                pf_f = float(pf_raw)
                bp_f = float(bp_raw)
            except Exception:
                continue

            db.add(
                BendRange(
                    price_format_id=pf.id,
                    price_from=pf_f,
                    bend_percent=bp_f,
                )
            )

    no_comp = payload.get("noCompetitorMarkups")
    if isinstance(no_comp, list):
        pf.applied_no_competitor_template_id = None
        db.execute(delete(NoCompetitorMarkupRange).where(NoCompetitorMarkupRange.price_format_id == pf.id))
        for row in no_comp:
            if not isinstance(row, dict):
                continue
            lb = row.get("lowerBound")
            ub = row.get("upperBound")
            mp = row.get("markupPercent")
            try:
                lb_f = float(lb)
                ub_f = float(ub) if ub is not None else None
                mp_f = float(mp)
            except Exception:
                continue

            db.add(
                NoCompetitorMarkupRange(
                    price_format_id=pf.id,
                    cost_from=lb_f,
                    cost_to=ub_f,
                    markup_percent=mp_f / 100.0,
                )
            )

    try:
        db.commit()
    except IntegrityError as exc:
        _raise_conflict_for_integrity_error(db, exc, "price format code already exists")
    if percentile_relevant_change:
        enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="price_format_settings_changed")
    return get_settings_for_format(format_code=pf.code, db=db, current_user=current_user)


@app.post("/upload-excel", response_model=UploadExcelResponse)
async def upload_excel(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="empty file")

    try:
        counts = import_excel(db=db, content=content)
        return UploadExcelResponse(**counts)
    except PricingWorkflowConflict as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/upload-excel", response_model=UploadExcelResponse)
async def upload_excel_api(file: UploadFile = File(...), db: Session = Depends(get_db)):
    return await upload_excel(file=file, db=db)


@app.post("/api/products/upload-excel")
async def upload_products_excel(
    file: UploadFile = File(...),
    region: int = Query(8, ge=1),
    price_mode: int = Query(0, ge=0),
    distributors: str = Query("4"),
    db: Session = Depends(get_db),
):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="empty file")

    top_by_sku: dict[str, int] = {}
    warnings: list[str] = []
    distributor_ids: list[int] = []
    for part in str(distributors or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except Exception:
            continue
        if value > 0 and value not in distributor_ids:
            distributor_ids.append(value)
    if distributor_ids:
        try:
            top_by_sku = await FarmcenterTopService(
                base_url=settings.phcenter_base_url,
                token=settings.phcenter_token,
            ).load_top_by_sku(region=region, price_mode=price_mode, distributors=distributor_ids)
        except Exception as e:
            logger.warning("[FARMCENTER_TOP] failed: %s", e)
            warnings.append("Не удалось загрузить TOP-рейтинг Фармцентра")

    try:
        items, stats = import_products_excel(db=db, content=content, top_by_sku=top_by_sku)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Excel import failed: {e}")

    return {"stats": stats, "items": items, "warnings": warnings}


@app.get("/api/products/with-competitor-prices")
def products_with_competitor_prices(
    format_code: str | None = Query(None),
    price_list_number: str | None = Query(None),
    region: int | None = Query(None, ge=1),
    db: Session = Depends(get_db),
):
    return get_products_with_competitor_top5(
        db=db,
        price_format_code=format_code,
        price_list_number=price_list_number,
        region_id=region,
    )


def _substitute_to_dict(row: ProductSubstituteMatch) -> dict:
    return {
        "id": row.id,
        "productId": row.product_id,
        "sourceType": row.source_type,
        "sourceGoodsId": row.source_goods_id,
        "sourceDistributorGoodsId": row.source_distributor_goods_id,
        "sourceName": row.source_name,
        "sourceManufacturer": row.source_manufacturer,
        "status": row.status,
        "priority": row.priority,
        "comment": row.comment,
        "createdAt": _fmt_dt(row.created_at),
        "updatedAt": _fmt_dt(row.updated_at),
    }


def _structure_warnings(product_name: object, source_name: object) -> list[str]:
    product_structure = parse_drug_structure(product_name)
    source_structure = parse_drug_structure(source_name)
    warnings: list[str] = []
    checks = [
        ("dosage", "дозировка отличается"),
        ("form", "форма выпуска отличается"),
        ("quantity", "количество отличается"),
        ("volume", "объем отличается"),
        ("weight", "вес отличается"),
        ("concentration", "концентрация отличается"),
    ]
    for attr, label in checks:
        product_value = getattr(product_structure, attr, None)
        source_value = getattr(source_structure, attr, None)
        if product_value is not None and source_value is not None and product_value != source_value:
            warnings.append(label)
    return warnings


def _refresh_provisor_substitute_prices_for_product(
    *,
    db: Session,
    product: Product,
    price_format_code: str | None = None,
    region_id: int | None = None,
) -> tuple[list[int], list[dict]]:
    started_at = time.perf_counter()
    substitutes = (
        db.execute(
            select(ProductSubstituteMatch)
            .where(ProductSubstituteMatch.product_id == product.id)
            .where(ProductSubstituteMatch.source_type == "provisor")
            .where(ProductSubstituteMatch.status == "approved")
            .where(ProductSubstituteMatch.source_goods_id.is_not(None))
            .order_by(ProductSubstituteMatch.priority.asc(), ProductSubstituteMatch.id.asc())
        )
        .scalars()
        .all()
    )
    selected_lists: list[CompetitorPriceList]
    touched_price_format_ids: list[int]
    if price_format_code:
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == price_format_code.strip())).scalars().first()
        if pf is not None:
            assigned = get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))
            selected_lists = [item.price_list for item in assigned if item.price_list.source_type == "provisor"]
            touched_price_format_ids = [int(pf.id)]
        else:
            selected_lists = []
            touched_price_format_ids = []
    else:
        assigned = get_all_assigned_competitor_price_lists(db=db)
        selected_lists = [item.price_list for item in assigned if item.price_list.source_type == "provisor"]
        touched_price_format_ids = sorted({int(item.assignment.price_format_id) for item in assigned})
    selected_sources = [f"{row.source_type}:{row.source_key}" for row in selected_lists]
    acquire_transaction_write_locks(
        db,
        price_format_ids=touched_price_format_ids,
        source_ids=[int(row.id) for row in selected_lists],
    )
    if selected_sources:
        db.execute(
            delete(CompetitorPrice)
            .where(CompetitorPrice.product_id == product.id)
            .where(CompetitorPrice.source_name.in_(selected_sources))
        )

    primary_goods_id = product.provisor_goods_id
    inserted = 0
    for price_list in selected_lists:
        source_name = f"{price_list.source_type}:{price_list.source_key}"
        chosen_item = None
        match_type = ""
        if primary_goods_id:
            chosen_item = (
                db.execute(
                    select(CompetitorPriceListItem)
                    .where(CompetitorPriceListItem.price_list_id == price_list.id)
                    .where(CompetitorPriceListItem.provisor_goods_id == primary_goods_id)
                    .where(CompetitorPriceListItem.distributor_price.is_not(None))
                    .order_by(CompetitorPriceListItem.distributor_price.asc(), CompetitorPriceListItem.id.asc())
                    .limit(1)
                )
                .scalars()
                .first()
            )
            if chosen_item is not None:
                match_type = "provisor_goods_id"
                if substitutes:
                    logger.info(
                        "[PROVISOR_SUBSTITUTE_NOT_USED] reason=primary_found product_id=%s product_sku=%s primary_goods_id=%s price_list_id=%s",
                        product.id,
                        product.code,
                        primary_goods_id,
                        price_list.id,
                    )

        if chosen_item is None:
            for substitute in substitutes:
                substitute_goods_id = int(substitute.source_goods_id)
                candidate = (
                    db.execute(
                        select(CompetitorPriceListItem)
                        .where(CompetitorPriceListItem.price_list_id == price_list.id)
                        .where(CompetitorPriceListItem.provisor_goods_id == substitute_goods_id)
                        .where(CompetitorPriceListItem.distributor_price.is_not(None))
                        .order_by(CompetitorPriceListItem.distributor_price.asc(), CompetitorPriceListItem.id.asc())
                        .limit(1)
                    )
                    .scalars()
                    .first()
                )
                if candidate is None:
                    continue
                chosen_item = candidate
                match_type = "provisor_manual_substitute"
                logger.info(
                    "[PROVISOR_SUBSTITUTE_APPLIED] product_id=%s product_sku=%s primary_goods_id=%s substitute_goods_id=%s price=%s price_list_id=%s",
                    product.id,
                    product.code,
                    primary_goods_id or "",
                    substitute_goods_id,
                    chosen_item.distributor_price or "",
                    price_list.id,
                )
                break
            if chosen_item is None and substitutes:
                logger.info(
                    "[PROVISOR_SUBSTITUTE_NOT_USED] reason=no_substitute_price product_id=%s product_sku=%s primary_goods_id=%s price_list_id=%s",
                    product.id,
                    product.code,
                    primary_goods_id or "",
                    price_list.id,
                )

        if chosen_item is None or chosen_item.distributor_price is None:
            continue

        chosen_item.product_id = product.id
        chosen_item.match_type = match_type
        chosen_item.match_score = 100
        chosen_item.matched_sku = str(product.code or "")
        chosen_item.match_key = f"provisor:goods_id:{chosen_item.provisor_goods_id or ''}"
        db.add(
            CompetitorPrice(
                price_format_id=price_list.price_format_id,
                product_id=product.id,
                source_name=source_name,
                supplier=price_list.supplier or price_list.display_name,
                price_date=price_list.price_date,
                coefficient=1.0,
                source_price=float(chosen_item.distributor_price),
                match_type=match_type,
                source_item_id=chosen_item.id,
                source_goods_id=chosen_item.provisor_goods_id,
                source_distributor_goods_id=chosen_item.distributor_goods_id or "",
                source_manufacturer=chosen_item.raw_manufacturer or "",
            )
        )
        inserted += 1

    db.flush()
    elapsed_ms = round((time.perf_counter() - started_at) * 1000, 2)
    logger.info("[SUBSTITUTE_INCREMENTAL_REFRESH] product_id=%s elapsed_ms=%s", product.id, elapsed_ms)
    rows: list[dict] = []
    for price_format_id in touched_price_format_ids:
        pf = db.get(PriceFormat, price_format_id)
        if pf is None:
            continue
        rows.extend(
            get_products_with_competitor_top5(
                db=db,
                price_format_code=pf.code,
                region_id=region_id,
                product_id=product.id,
            )
        )
    return touched_price_format_ids, rows


@app.get("/api/products/{product_id}/substitutes")
def get_product_substitutes(product_id: int, db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product not found")
    rows = (
        db.execute(
            select(ProductSubstituteMatch)
            .where(ProductSubstituteMatch.product_id == product_id)
            .order_by(ProductSubstituteMatch.priority.asc(), ProductSubstituteMatch.id.asc())
        )
        .scalars()
        .all()
    )
    return {
        "product": {
            "id": product.id,
            "sku": product.code,
            "name": product.name,
            "provisorGoodsId": product.provisor_goods_id,
        },
        "items": [_substitute_to_dict(row) for row in rows],
    }


@app.get("/api/provisor/items/search")
def search_provisor_items(
    q: str = Query(..., min_length=1),
    format_code: str | None = Query(None),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    query = q.strip()
    if not query:
        return []
    stmt = (
        select(CompetitorPriceListItem, CompetitorPriceList)
        .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
        .where(CompetitorPriceList.source_type == "provisor")
    )
    if format_code:
        pf = db.execute(select(PriceFormat).where(PriceFormat.code == format_code.strip())).scalars().first()
        if pf is not None:
            assigned_ids = [int(item.price_list.id) for item in get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))]
            if assigned_ids:
                stmt = stmt.where(CompetitorPriceList.id.in_(assigned_ids))

    if query.isdigit():
        stmt = stmt.where(
            (CompetitorPriceListItem.provisor_goods_id == int(query))
            | (CompetitorPriceListItem.distributor_goods_id.ilike(f"%{query}%"))
        )
    else:
        like = f"%{query}%"
        stmt = stmt.where(
            (CompetitorPriceListItem.name.ilike(like))
            | (CompetitorPriceListItem.distributor_goods_name.ilike(like))
            | (CompetitorPriceListItem.raw_name.ilike(like))
            | (CompetitorPriceListItem.raw_manufacturer.ilike(like))
        )
    rows = db.execute(stmt.order_by(CompetitorPriceListItem.id.desc()).limit(limit * 3)).all()
    seen: set[tuple[int | None, str]] = set()
    out: list[dict] = []
    for item, price_list in rows:
        key = (item.provisor_goods_id, item.distributor_goods_id or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "id": item.id,
                "goodsId": item.provisor_goods_id,
                "distributorGoodsId": item.distributor_goods_id,
                "name": item.raw_name or item.name or item.distributor_goods_name,
                "manufacturer": item.raw_manufacturer,
                "price": float(item.distributor_price) if item.distributor_price is not None else None,
                "source": f"{price_list.source_type}:{price_list.source_key}",
                "sourceLabel": price_list.display_name or price_list.supplier or price_list.source_key,
            }
        )
        if len(out) >= limit:
            break
    return out


@app.post("/api/products/{product_id}/substitutes")
def create_product_substitute(product_id: int, payload: dict = Body(...), db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product not found")
    goods_id = payload.get("sourceGoodsId") or payload.get("goodsId")
    try:
        source_goods_id = int(goods_id) if goods_id not in (None, "") else None
    except Exception:
        raise HTTPException(status_code=400, detail="sourceGoodsId must be int")
    if source_goods_id is None:
        raise HTTPException(status_code=400, detail="sourceGoodsId is required")
    source_name = str(payload.get("sourceName") or payload.get("name") or "").strip()
    source_manufacturer = str(payload.get("sourceManufacturer") or payload.get("manufacturer") or "").strip()
    source_distributor_goods_id = str(payload.get("sourceDistributorGoodsId") or payload.get("distributorGoodsId") or "").strip()

    extra = db.get(ProductExtra, product.id)
    warnings = []
    if source_goods_id != product.provisor_goods_id:
        warnings.append("другой goodsId")
    if source_distributor_goods_id and source_distributor_goods_id != str(product.code):
        warnings.append("другая SKU")
    if source_manufacturer and extra is not None and (extra.manufacturer or "").strip().lower() != source_manufacturer.lower():
        warnings.append("другой производитель")
    warnings.extend(_structure_warnings(product.name, source_name))

    row = (
        db.execute(
            select(ProductSubstituteMatch)
            .where(ProductSubstituteMatch.product_id == product.id)
            .where(ProductSubstituteMatch.source_type == "provisor")
            .where(ProductSubstituteMatch.source_goods_id == source_goods_id)
        )
        .scalars()
        .first()
    )
    if row is None:
        row = ProductSubstituteMatch(product_id=product.id, source_type="provisor", source_goods_id=source_goods_id)
        db.add(row)
    row.source_distributor_goods_id = source_distributor_goods_id
    row.source_name = source_name
    row.source_manufacturer = source_manufacturer
    row.status = str(payload.get("status") or "approved").strip() or "approved"
    row.priority = int(payload.get("priority") or 100)
    row.comment = str(payload.get("comment") or "").strip()
    row.updated_at = now_kz_naive()
    db.flush()

    region_id = None
    raw_region = payload.get("region")
    if raw_region not in (None, ""):
        try:
            region_id = int(raw_region)
        except Exception:
            region_id = None
    price_format_ids, updated_rows = _refresh_provisor_substitute_prices_for_product(
        db=db,
        product=product,
        price_format_code=str(payload.get("formatCode") or payload.get("format_code") or "").strip() or None,
        region_id=region_id,
    )
    db.commit()
    db.refresh(row)
    return {"item": _substitute_to_dict(row), "warnings": warnings, "updatedRows": updated_rows, "priceFormatIds": price_format_ids}


@app.post("/calculate-prices", response_model=CalculatePricesResponse)
def calculate_prices_endpoint(payload: CalculatePricesRequest, db: Session = Depends(get_db)):
    as_of = payload.activation_date or date.today()
    price_list_number = payload.price_list_number or f"{payload.price_format_code}_{as_of.isoformat()}"

    try:
        count = calculate_prices(
            db=db,
            price_format_code=payload.price_format_code,
            price_list_number=price_list_number,
            as_of=as_of,
            activation_date=payload.activation_date,
            user=payload.user,
            region_id=payload.region,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if count == 0:
        # Most common reason in a fresh environment: products not imported yet.
        raise HTTPException(
            status_code=400,
            detail="Нет товаров для расчёта. Сначала загрузите Excel с товарами (код/наименование/себестоимость) через /api/upload-excel.",
        )

    return CalculatePricesResponse(price_list_number=price_list_number, calculated_count=count)


@app.post("/api/calculate-prices", response_model=CalculatePricesResponse)
def calculate_prices_api(payload: CalculatePricesRequest, db: Session = Depends(get_db)):
    return calculate_prices_endpoint(payload=payload, db=db)


@app.post("/api/generate-price-list")
def generate_price_list(payload: dict = Body(...), db: Session = Depends(get_db)):
    price_format_code = payload.get("price_format_code") or payload.get("format_code")
    if not isinstance(price_format_code, str) or not price_format_code.strip():
        raise HTTPException(status_code=400, detail="price_format_code is required")
    price_format_code = price_format_code.strip()

    activation_date = None
    raw_activation = payload.get("activation_date")
    if isinstance(raw_activation, str) and raw_activation.strip():
        try:
            activation_date = date.fromisoformat(raw_activation.strip())
        except Exception:
            raise HTTPException(status_code=400, detail="activation_date must be ISO date (YYYY-MM-DD)")

    as_of = activation_date or date.today()
    price_list_number = payload.get("price_list_number")
    if not isinstance(price_list_number, str) or not price_list_number.strip():
        price_list_number = f"{price_format_code}_{as_of.isoformat()}"
    user = payload.get("user")
    user_s = user.strip() if isinstance(user, str) else ""

    region_id = None
    raw_region = payload.get("region")
    if raw_region is not None:
        try:
            region_id = int(raw_region)
        except Exception:
            raise HTTPException(status_code=400, detail="region must be int")
        if region_id <= 0:
            raise HTTPException(status_code=400, detail="region must be >= 1")

    try:
        pf_for_selection = (
            db.execute(select(PriceFormat).where(PriceFormat.code == price_format_code)).scalars().first()
        )
        if pf_for_selection is None:
            raise HTTPException(status_code=400, detail=f"Формат прайса не найден: {price_format_code}")

        selected_count = len(get_assigned_competitor_price_lists(db=db, price_format_id=int(pf_for_selection.id)))
        percentile_selected_count = int(
            db.execute(
                select(func.count(CompetitorPrice.id))
                .where(CompetitorPrice.price_format_id == pf_for_selection.id)
                .where(CompetitorPrice.product_id.is_(None))
                .where(CompetitorPrice.source_name.like("percentile:%"))
            ).scalar()
            or 0
        )
        mode = str(pf_for_selection.competitor_price_mode or "regular").strip().lower()
        if mode not in {"regular", "percentile", "mixed"}:
            mode = "regular"
        required_source_count = percentile_selected_count if mode == "percentile" else selected_count
        if required_source_count <= 0:
            raise HTTPException(
                status_code=400,
                detail="Выберите хотя бы один прайс-лист конкурента перед формированием прайса.",
            )

        if mode in {"percentile", "mixed"}:
            ensure_percentile_ready_for_generation(db, pf_for_selection)

        calculated_count = calculate_prices(
            db=db,
            price_format_code=price_format_code,
            price_list_number=price_list_number,
            as_of=as_of,
            activation_date=activation_date,
            user=user_s,
            region_id=region_id,
        )
    except HTTPException:
        raise
    except (PricingWorkflowConflict, PricingWorkflowCapacityExceeded):
        db.rollback()
        raise
    except ValueError as e:
        logger.exception("generate-price-list validation error for format=%s", price_format_code)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.exception(
            "generate-price-list failed: format=%s price_list=%s region=%s payload=%s",
            price_format_code,
            price_list_number,
            region_id,
            {k: v for k, v in payload.items() if k not in {"password", "token"}},
        )
        raise HTTPException(status_code=400, detail=f"Не удалось сформировать прайс: {e}")

    if calculated_count == 0:
        raise HTTPException(
            status_code=400,
            detail="Нет товаров для расчёта. Сначала загрузите Excel с товарами (код/наименование/себестоимость) через /api/upload-excel.",
        )

    pl = db.execute(select(PriceList).where(PriceList.number == price_list_number)).scalars().first()
    if not pl:
        logger.error("generate-price-list finished without PriceList row: %s", price_list_number)
        raise HTTPException(status_code=400, detail="Прайс не был создан. Проверьте настройки формата и выбранные прайс-листы.")

    items_rows = db.execute(
        select(CalculatedPrice, Product)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .where(CalculatedPrice.price_list_id == pl.id)
        .order_by(Product.name.asc())
    ).all()

    competitor_view_by_sku = {
        str(row.get("sku") or ""): row
        for row in get_products_with_competitor_top5(
            db=db,
            price_format_code=price_format_code,
            price_list_number=price_list_number,
            region_id=region_id,
        )
    }

    items = [
        {
            "productId": p.id,
            "sku": p.code,
            "name": p.name,
            "price": float(cp.final_price),
            "cost": float(cp.cost),
            "competitorPrice": float(cp.competitor_price) if cp.competitor_price is not None else None,
            "competitors": {
                str(col.get("label") or col.get("source") or ""): prices[str(col.get("source"))]
                for col in (competitor_view_by_sku.get(str(p.code), {}).get("competitorColumns") or [])
                for prices in [competitor_view_by_sku.get(str(p.code), {}).get("competitorPricesBySource") or {}]
                if str(col.get("source")) in prices
            },
            "log": cp.applied_reason or "",
            "pricingCalculationLog": cp.applied_reason or "",
            "listOverrideLog": _list_override_log(_applied_list_summary(db, cp)),
            "zone": _calculated_zone(cp),
        }
        for (cp, p) in items_rows
    ]

    stats = {
        "lp": sum(1 for x in items if x.get("competitorPrice") is not None and x.get("zone") == "left"),
        "zl": sum(1 for x in items if x.get("competitorPrice") is not None and x.get("zone") == "optimal"),
        "pp": sum(1 for x in items if x.get("competitorPrice") is not None and x.get("zone") == "right"),
        "no_mck": sum(1 for x in items if x.get("competitorPrice") is None),
    }

    return {
        "price_list_id": price_list_number,
        "calculated_count": calculated_count,
        "items": items,
        "stats": stats,
    }


@app.get("/competitor-prices")
def competitor_prices(
    price_format_code: str = Query(...),
    product_code: str | None = Query(None),
    db: Session = Depends(get_db),
):
    pf = db.execute(select(PriceFormat).where(PriceFormat.code == price_format_code)).scalars().first()
    if not pf:
        raise HTTPException(status_code=404, detail="price format not found")

    stmt = select(Product.code, CompetitorPrice).join(
        Product, Product.id == CompetitorPrice.product_id, isouter=True
    ).where(CompetitorPrice.price_format_id == pf.id)

    if product_code:
        stmt = stmt.where(Product.code == product_code)

    rows = db.execute(stmt).all()
    return [
        {
            "product_code": code,
            "source_name": cp.source_name,
            "supplier": cp.supplier,
            "coefficient": float(cp.coefficient or 1.0),
            "priceCoefficient": float(cp.coefficient or 1.0),
            "source_price": float(cp.source_price) if cp.source_price is not None else None,
            "originalPrice": float(cp.source_price) if cp.source_price is not None else None,
            "adjustedPrice": (
                float(cp.source_price) * float(cp.coefficient or 1.0)
                if cp.source_price is not None
                else None
            ),
            "price_date": cp.price_date,
        }
        for (code, cp) in rows
    ]


@app.get("/price-list")
def get_price_list(price_list_number: str = Query(...), db: Session = Depends(get_db)):
    pl = db.execute(select(PriceList).where(PriceList.number == price_list_number)).scalars().first()
    if not pl:
        raise HTTPException(status_code=404, detail="price list not found")

    rows = db.execute(
        select(CalculatedPrice, Product)
        .join(Product, Product.id == CalculatedPrice.product_id)
        .where(CalculatedPrice.price_list_id == pl.id)
        .order_by(Product.name.asc())
    ).all()

    return [
        {
            "product": p.name,
            "price": float(cp.final_price),
            "cost": float(cp.cost),
            "zone": _calculated_zone(cp),
        }
        for (cp, p) in rows
    ]


@app.get("/analytics")
def analytics(price_list_number: str = Query(...), db: Session = Depends(get_db)):
    # reuse analysis response shape for now
    return get_price_list_analysis(price_list_id=price_list_number, db=db)


@app.get("/api/universal-lists")
def get_universal_lists(db: Session = Depends(get_db)):
    rows = db.execute(select(UniversalList).order_by(UniversalList.created_at.desc())).scalars().all()
    if not rows:
        # Заглушка: отдаём как в текущем UI
        return [
            {
                "id": 1,
                "name": "Прямые контракты",
                "type": "Фикс цена",
                "status": "Активен",
                "period": "01.03.2026 - 31.03.2026",
                "itemsCount": 0,
            },
            {
                "id": 2,
                "name": "Ограничения сверху",
                "type": "Макс. наценка",
                "status": "Неактивен",
                "period": "01.01.2026 - 01.01.2027",
                "itemsCount": 0,
            },
        ]

    counts = dict(
        db.execute(
            select(ListItem.universal_list_id, func.count(ListItem.id))
            .group_by(ListItem.universal_list_id)
        ).all()
    )

    def _map_status(s: str) -> str:
        s_l = (s or "").strip().lower()
        if s_l.startswith("актив"):
            return "Активен"
        if s_l.startswith("черн"):
            return "Черновик"
        return "Неактивен"

    bindings = _list_bindings(db, [row.id for row in rows])
    payload = [_universal_list_row(db, ul, int(counts.get(ul.id, 0)), bindings.get(ul.id)) for ul in rows]
    for row in payload:
        row["status"] = _map_status(row.get("rawStatus") or row.get("status") or "")
        row["period"] = f"{row.get('startDate') or ''} - {row.get('endDate') or ''}".strip()
    return payload


@app.post("/api/universal-lists", response_model=CreateUniversalListResponse)
def create_universal_list(payload: CreateUniversalListRequest = Body(...), db: Session = Depends(get_db)):
    scope_payload = {
        "priceFormatIds": payload.priceFormatIds or payload.price_format_ids or [],
        "priceFormatCodes": payload.priceFormatCodes or payload.formatCodes or [],
    }
    if payload.price_format_code:
        scope_payload["priceFormatCodes"] = [*scope_payload["priceFormatCodes"], payload.price_format_code]

    price_format_id: int | None = None
    if payload.price_format_code and not scope_payload["priceFormatIds"] and len(scope_payload["priceFormatCodes"]) == 1:
        pf = (
            db.execute(select(PriceFormat).where(PriceFormat.code == payload.price_format_code))
            .scalars()
            .first()
        )
        if not pf:
            raise HTTPException(status_code=404, detail="price format not found")
        price_format_id = pf.id

    ul = UniversalList(
        code=None,
        name=payload.name.strip(),
        status=payload.status.strip(),
        type=payload.type.strip(),
        start_date=payload.start_date,
        end_date=payload.end_date,
        price_format_id=price_format_id,
    )

    db.add(ul)
    db.flush()  # получаем ul.id

    if not ul.code:
        ul.code = f"UL_{ul.id:06d}"
    if scope_payload["priceFormatIds"] or scope_payload["priceFormatCodes"]:
        _sync_universal_list_bindings(db, ul, scope_payload)

    db.commit()
    return CreateUniversalListResponse(id=ul.id)


@app.delete("/api/universal-lists/{list_id}")
def delete_universal_list(list_id: int, db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")

    logger.info("[DELETE_LIST] list_id=%s", ul.id)
    calculated_prices_before = int(
        db.scalar(select(func.count(CalculatedPrice.id)).where(CalculatedPrice.applied_list_id == ul.id))
        or 0
    )
    logger.info("[DELETE_LIST] list_id=%s calculated_prices_before=%s", ul.id, calculated_prices_before)

    update_result = db.execute(
        update(CalculatedPrice)
        .where(CalculatedPrice.applied_list_id == ul.id)
        .values(applied_list_id=None)
        .execution_options(synchronize_session=False)
    )
    rows_updated = int(update_result.rowcount or 0)
    db.flush()

    calculated_prices_after = int(
        db.scalar(select(func.count(CalculatedPrice.id)).where(CalculatedPrice.applied_list_id == ul.id))
        or 0
    )
    logger.info(
        "[DELETE_LIST] list_id=%s rows_updated=%s calculated_prices_after=%s",
        ul.id,
        rows_updated,
        calculated_prices_after,
    )
    if calculated_prices_after != 0:
        logger.error(
            "[DELETE_LIST] list_id=%s delete_started=false calculated_prices_after=%s",
            ul.id,
            calculated_prices_after,
        )
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete list {ul.id}: calculated_prices still references it ({calculated_prices_after} rows).",
        )

    impacted_prices = (
        db.execute(
            select(CalculatedPrice)
            .where(
                CalculatedPrice.applied_list_ids.like(f"%{ul.id}%")
            )
        )
        .scalars()
        .all()
    )
    for row in impacted_prices:
        try:
            raw_ids = json.loads(row.applied_list_ids or "[]")
            if isinstance(raw_ids, list):
                cleaned_ids = [item for item in raw_ids if str(item) != str(ul.id)]
                row.applied_list_ids = json.dumps(cleaned_ids, ensure_ascii=False)
        except Exception:
            row.applied_list_ids = "[]"

    db.execute(delete(UniversalListPriceFormat).where(UniversalListPriceFormat.universal_list_id == ul.id))
    db.execute(delete(ListItem).where(ListItem.universal_list_id == ul.id))
    logger.info("[DELETE_LIST] list_id=%s delete_started=true", ul.id)
    db.execute(delete(UniversalList).where(UniversalList.id == ul.id))
    db.commit()
    return {"status": "ok"}


@app.get("/api/universal-lists/{list_id}")
def get_universal_list_details(list_id: int, db: Session = Depends(get_db)):
    ul = db.execute(select(UniversalList).where(UniversalList.id == list_id)).scalars().first()
    if not ul:
        raise HTTPException(status_code=404, detail="list not found")

    items = db.execute(
        select(ListItem, Product)
        .join(Product, Product.id == ListItem.product_id)
        .where(ListItem.universal_list_id == ul.id)
        .order_by(Product.name.asc())
    ).all()

    status_l = (ul.status or "").strip().lower()
    status_ui = "Активен" if status_l.startswith("актив") else "Неактивен"

    return {
        "id": ul.id,
        "name": ul.name,
        "type": ul.type,
        "status": status_ui,
        "period": {"start": _fmt_d(ul.start_date), "end": _fmt_d(ul.end_date)},
        "items": [
            {
                "code": p.code,
                "name": p.name,
                "value": f"{float(li.value):.2f}",
            }
            for (li, p) in items
        ],
        "linkedPriceLists": [],
    }


@app.get("/api/price-lists/{price_list_id}/export.csv")
def export_price_list_csv(
    price_list_id: str,
    search: str | None = Query(None),
    top_filter: str = Query("all"),
    top_sort: str = Query("default"),
    db: Session = Depends(get_db),
):
    pl, _pf, rows, competitor_columns = _generated_price_export_rows(
        db,
        price_list_id,
        search=search,
        top_filter=top_filter,
        top_sort=top_sort,
    )

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow(
        [
            "Номер прайс-листа",
            "SKU",
            "Название",
            "Остатки",
            "Производитель",
            "Себестоимость",
        ]
        + ["ТОП"]
        + [str(col.get("label") or col.get("source") or "") for col in competitor_columns]
        + ["Модельная цена", "Логи"]
    )

    for row in rows:
        by_source = row.get("competitorPricesBySource") if isinstance(row.get("competitorPricesBySource"), dict) else {}
        writer.writerow(
            [
                pl.number,
                row.get("sku") or "",
                row.get("name") or "",
                "" if row.get("stock") is None else row.get("stock"),
                row.get("manufacturer") or "",
                "" if row.get("costPrice") is None else row.get("costPrice"),
                "" if _top_rank_value(row) is None else _top_rank_value(row),
            ]
            + ["" if by_source.get(str(col.get("source"))) is None else by_source.get(str(col.get("source"))) for col in competitor_columns]
            + [
                "" if row.get("modelPrice") is None else row.get("modelPrice"),
                row.get("modelLog") or "",
            ]
        )

    buffer.seek(0)
    filename = f"{pl.number}.csv"
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/price-lists/{price_list_id}/export.xlsx")
def export_price_list_xlsx(
    price_list_id: str,
    search: str | None = Query(None),
    top_filter: str = Query("all"),
    top_sort: str = Query("default"),
    db: Session = Depends(get_db),
):
    pl, _pf, rows, competitor_columns = _generated_price_export_rows(
        db,
        price_list_id,
        search=search,
        top_filter=top_filter,
        top_sort=top_sort,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "Прайс"
    ws.append(
        [
            "Номер прайс-листа",
            "SKU",
            "Название",
            "Остатки",
            "Производитель",
            "Себестоимость",
        ]
        + ["ТОП"]
        + [str(col.get("label") or col.get("source") or "") for col in competitor_columns]
        + ["Модельная цена", "Логи"]
    )
    for row in rows:
        by_source = row.get("competitorPricesBySource") if isinstance(row.get("competitorPricesBySource"), dict) else {}
        ws.append(
            [
                pl.number,
                row.get("sku") or "",
                row.get("name") or "",
                row.get("stock"),
                row.get("manufacturer") or "",
                row.get("costPrice"),
                _top_rank_value(row),
            ]
            + [by_source.get(str(col.get("source"))) for col in competitor_columns]
            + [
                row.get("modelPrice"),
                row.get("modelLog") or "",
            ]
        )

    if ws.max_row >= 2:
        green_fill = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
        ws.conditional_formatting.add(
            f"G2:G{ws.max_row}",
            CellIsRule(operator="between", formula=["1", "100"], fill=green_fill),
        )

    bio = io.BytesIO()
    wb.save(bio)
    filename = f"{pl.number}.xlsx"
    return StreamingResponse(
        iter([bio.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/phcenter/prices-analysis")
async def phcenter_prices_analysis(
    region: int = Query(...),
    price_mode: int = Query(...),
    distributors: int = Query(...),
):
    token = settings.phcenter_token
    if not token:
        raise HTTPException(status_code=500, detail="PHCENTER_TOKEN is not configured")

    authorization = token if token.lower().startswith("bearer ") else f"Bearer {token}"

    url = f"{settings.phcenter_base_url.rstrip('/')}/api/Report/PricesAnalysis"

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            url,
            params={"region": region, "price_mode": price_mode, "distributors": distributors},
            headers={"Authorization": authorization},
        )

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)

    # Возвращаем как есть (обычно JSON)
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text}


@app.get("/{full_path:path}", include_in_schema=False)
def serve_frontend(full_path: str):
    # Serve SPA build when present (Railway / production). In dev, Vite serves UI.
    dist = _frontend_dist_dir()
    if dist is None:
        raise HTTPException(status_code=404, detail="frontend is not built")

    # Don't turn missing API endpoints into index.html.
    if full_path.startswith("api/") or full_path in {"openapi.json", "docs", "redoc", "health"}:
        raise HTTPException(status_code=404, detail="not found")

    requested = (dist / full_path).resolve()
    # Prevent path traversal.
    if dist not in requested.parents and requested != dist:
        raise HTTPException(status_code=404, detail="not found")

    if requested.is_file():
        return FileResponse(requested)

    index = dist / "index.html"
    if index.exists():
        return FileResponse(index)

    raise HTTPException(status_code=404, detail="index.html not found")
