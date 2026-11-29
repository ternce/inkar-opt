from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import socket
import sys
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import httpx
from openpyxl import load_workbook
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, object_session, sessionmaker

from ..config import Settings
from ..models import (
    CompetitorPriceList, CompetitorPriceListItem, CompetitorPricePercentile,
    EmitAggregateProvenance, PriceFormat, RefreshJob, RefreshLock,
)
from .db_time import db_now
from .competitor_percentiles import (
    _emit_aggregate_is_current, _emit_live_source_scope, _selected_source_rows,
    recalculate_emit_percentiles_globally,
)
from .emit_percentile_resolver import (
    KAZAKHSTAN_REGION, KAZAKHSTAN_SCOPE, REGIONAL_SCOPE, assigned_emit_percentile_groups,
    global_emit_percentile_storage_price_format_id,
)
from .percentile_preparation import mark_percentile_preparation_ready_for_catalog
from .competitor_read_models import refresh_price_list_matched_item_counters
from .competitor_source_config import (
    canonical_competitor_source_key, emit_display_aliases_from_source_key, emit_display_name,
    emit_filial_id_from_source_key,
)
from .competitor_persist import _ensure_price_format
from .pricing_workflow.locks import acquire_transaction_write_locks
from .manufacturers import _clean_text, _extract_manufacturer_cleaned, _normalize_manufacturer_cleaned, resolve_manufacturer
from .provisor import get_access_token
from .provisor_auto_refresh import (
    GLOBAL_REFRESH_LOCK_NAME,
    REFRESH_LOCK_LEASE,
    finish_job,
    job_owner_token,
    new_owner_token,
    refresh_job_to_status,
    release_global_refresh_lock,
    release_lock,
    renew_global_refresh_lock,
    renew_lock,
    try_acquire_global_refresh_lock,
    try_acquire_lock,
)
from .matching_cache.capture import capture_and_publish_legacy_source_version
from .matching_cache.source_noop import (
    source_semantic_metadata,
    validate_unchanged_source_import,
)

logger = logging.getLogger(__name__)

SOURCE_TYPE = "emit"
COMPAT_SOURCE_TYPE = "provisor"
LOCK_NAME = "emit_refresh"
ACTIVE_STATUSES = ("queued", "pending", "downloading", "parsing", "normalizing", "saving", "running")
TERMINAL_STATUSES = ("success", "error", "interrupted", "stale", "skipped", "cancelled", "failed")
DEFAULT_STALE_TIMEOUT_SECONDS = 14_400
EMIT_NAME_MARKERS = (
    "emit",
    "amity",
    "эмити",
    "emit international",
    "amity international",
    "Р\xadРјРёС‚Рё",
    "Р\xadРјРёС‚Рё Р\x98РЅС‚РµСЂРЅРµС€РЅР»",
)
MIN_FINAL_ROWS = 1
DEFAULT_TRACE_SKU = "163571"
_emit_stale_recovery_before_mark_hook = None
_NORMALIZE_TEXT_NON_WORD_RE = re.compile(r"[^\w%/.,+-]+", flags=re.UNICODE)
_NORMALIZE_TEXT_SPACES_RE = re.compile(r"\s+")
_NORMALIZE_SKU_RE = re.compile(r"[^a-z\u0430-\u044f0-9_-]+", flags=re.IGNORECASE)
_BARCODE_RE = re.compile(r"\D+")
_PRICE_NOISE_RE = re.compile(r"(?<!\w)\d+(?:[,.]\d+)?\s*(?:тг|тенге|kzt|₸)(?!\w)", flags=re.IGNORECASE)
_PRICE_TAIL_RE = re.compile(r"\bцена\b.*$", flags=re.IGNORECASE)
_PACK_PATTERNS = tuple(
    re.compile(pattern, flags=re.IGNORECASE)
    for pattern in (
        r"(?:\u2116|n)\s*\d+\b",
        r"\b\d+\s*(?:\u0442\u0430\u0431|\u0442\u0430\u0431\u043b|\u043a\u0430\u043f\u0441|\u043a\u0430\u043f|\u0430\u043c\u043f|\u0444\u043b|\u043f\u0430\u043a|\u0441\u0430\u0448\u0435|\u0448\u0442)\b",
        r"\b\d+(?:[,.]\d+)?\s*(?:\u043c\u043b|\u043b|\u0433|\u043c\u0433|\u043c\u043a\u0433|\u043a\u0433)\b",
        r"\b\d+(?:[,.]\d+)?\s*(?:\u043c\u0433|\u043c\u043a\u0433|\u0433)\s*/\s*(?:\u043c\u043b|\u0433)\b",
        r"\b\d+(?:[,.]\d+)?\s*%\s*\d*(?:[,.]\d+)?\s*(?:\u0433|\u043c\u043b)?\b",
    )
)
PARSE_PROGRESS_INTERVAL_SECONDS = 30.0


@dataclass
class EmitConfig:
    enabled: bool = False
    filial_ids: list[int] = field(default_factory=lambda: [1106, 1107, 1108, 1111, 1114, 1149, 8371])
    temp_dir: str = "/tmp/emit"
    download_timeout_seconds: int = 7200
    max_file_size_gb: float = 10
    batch_insert_size: int = 5000
    delete_temp_after_success: bool = True
    cleanup_temp_hours: int = 24
    min_free_disk_gb: float = 15
    max_concurrent_filials: int = 1
    min_final_rows: int = 100
    min_row_ratio: float = 0.5
    stale_timeout_seconds: int = DEFAULT_STALE_TIMEOUT_SECONDS
    heartbeat_interval_seconds: int = 30
    max_memory_mb: int = 0
    cron: str = "0 3 * * *"
    timezone: str = "Asia/Qyzylorda"
    provisor_base_url: str = "https://api.provisor.kz"
    provisor_login: str | None = None
    provisor_password: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "EmitConfig":
        return cls(
            enabled=settings.emit_worker_enabled,
            filial_ids=list(settings.emit_filial_ids),
            temp_dir=settings.emit_temp_dir,
            download_timeout_seconds=settings.emit_download_timeout_seconds,
            max_file_size_gb=settings.emit_max_file_size_gb,
            batch_insert_size=settings.emit_batch_insert_size,
            delete_temp_after_success=settings.emit_delete_temp_after_success,
            cleanup_temp_hours=settings.emit_cleanup_temp_hours,
            min_free_disk_gb=settings.emit_min_free_disk_gb,
            max_concurrent_filials=settings.emit_max_concurrent_filials,
            min_final_rows=settings.emit_min_final_rows,
            min_row_ratio=settings.emit_min_row_ratio,
            stale_timeout_seconds=settings.emit_refresh_stale_timeout_seconds,
            heartbeat_interval_seconds=settings.emit_heartbeat_interval_seconds,
            max_memory_mb=settings.emit_max_memory_mb,
            cron=settings.emit_cron,
            timezone=settings.emit_timezone,
            provisor_base_url=settings.provisor_base_url,
            provisor_login=settings.provisor_login,
            provisor_password=settings.provisor_password,
        )


@dataclass
class EmitStats:
    input_rows: int = 0
    normalized_rows: int = 0
    duplicate_rows_removed: int = 0
    positive_price_rows: int = 0
    zero_price_rows_skipped: int = 0
    negative_price_rows_skipped: int = 0
    skip_reasons: dict[str, int] = field(default_factory=dict)
    rows_without_goodsId: int = 0
    final_rows_saved: int = 0
    key_type_counts: dict[str, int] = field(default_factory=dict)
    suspicious_groups: list[dict[str, Any]] = field(default_factory=list)
    parser_mode: str = "legacy"
    staged_rows: int = 0
    downloaded_bytes: int = 0
    file_size_bytes: int = 0
    temp_file_path: str = ""
    staging_file_path: str = ""
    stage_db_path: str = ""
    stage_db_size_bytes: int = 0
    stage_db_size_mb: float = 0.0
    stage_db_size_gb: float = 0.0
    source_file_size_gb: float = 0.0
    download_size_bytes: int = 0
    download_size_mb: float = 0.0
    download_size_gb: float = 0.0
    max_rss_mb: float | None = None
    rss_before_parse_mb: float | None = None
    rss_after_parse_mb: float | None = None
    fast_insert_batches: int = 0
    fallback_dedupe_batches: int = 0
    duplicate_candidates: int = 0
    verified_duplicates: int = 0
    hash_collision_candidates: int = 0
    fast_path_disabled_after_duplicate: bool = False
    audit_mode: str = ""
    seen_key_count: int = 0
    seen_key_memory_estimate_mb: float = 0.0
    max_batch_size: int = 0
    download_elapsed_sec: float = 0.0
    parse_dedupe_elapsed_sec: float = 0.0
    db_replace_elapsed_sec: float = 0.0
    decode_elapsed: float = 0.0
    normalize_elapsed: float = 0.0
    manufacturer_elapsed: float = 0.0
    stage_upsert_elapsed: float = 0.0
    stage_commit_elapsed: float = 0.0
    stage_audit_elapsed: float = 0.0
    previous_count_elapsed: float = 0.0
    temp_table_create_elapsed: float = 0.0
    delete_elapsed: float = 0.0
    stage_read_elapsed: float = 0.0
    row_transform_elapsed: float = 0.0
    mapping_build_elapsed: float = 0.0
    bulk_insert_elapsed: float = 0.0
    copy_serialize_elapsed: float = 0.0
    copy_transfer_elapsed: float = 0.0
    temp_insert_elapsed: float = 0.0
    final_insert_elapsed: float = 0.0
    validation_elapsed: float = 0.0
    validation_pre_copy_elapsed: float = 0.0
    validation_post_copy_elapsed: float = 0.0
    sqlite_select_open_elapsed: float = 0.0
    sqlite_fetch_elapsed: float = 0.0
    copy_prepare_elapsed: float = 0.0
    copy_write_elapsed: float = 0.0
    temp_row_count_elapsed: float = 0.0
    old_rows_delete_elapsed: float = 0.0
    final_validation_elapsed: float = 0.0
    index_or_constraint_elapsed: float = 0.0
    copy_row_count: int = 0
    final_inserted_row_count: int = 0
    deleted_old_row_count: int = 0
    final_production_row_count: int = 0
    replacement_strategy: str = ""
    copy_mode: str = ""
    db_replace_batch_size: int = 0
    flush_elapsed: float = 0.0
    commit_elapsed: float = 0.0
    cleanup_elapsed_sec: float = 0.0
    copy_backend: str = ""
    copy_fallback_reason: str = ""
    manufacturer_cache_hits: int = 0
    manufacturer_cache_misses: int = 0
    normalization_cache_hits: int = 0
    normalization_cache_misses: int = 0
    trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_rows": self.input_rows,
            "normalized_rows": self.normalized_rows,
            "duplicate_rows_removed": self.duplicate_rows_removed,
            "positive_price_rows": self.positive_price_rows,
            "zero_price_rows_skipped": self.zero_price_rows_skipped,
            "negative_price_rows_skipped": self.negative_price_rows_skipped,
            "skip_reasons": self.skip_reasons,
            "rows_without_goodsId": self.rows_without_goodsId,
            "final_rows_saved": self.final_rows_saved,
            "key_type_counts": self.key_type_counts,
            "suspicious_groups": self.suspicious_groups,
            "parser_mode": self.parser_mode,
            "staged_rows": self.staged_rows,
            "downloaded_bytes": self.downloaded_bytes,
            "file_size_bytes": self.file_size_bytes,
            "temp_file_path": self.temp_file_path,
            "staging_file_path": self.staging_file_path,
            "stage_db_path": self.stage_db_path,
            "stage_db_size_bytes": self.stage_db_size_bytes,
            "stage_db_size_mb": self.stage_db_size_mb,
            "stage_db_size_gb": self.stage_db_size_gb,
            "source_file_size_gb": self.source_file_size_gb,
            "download_size_bytes": self.download_size_bytes,
            "download_size_mb": self.download_size_mb,
            "download_size_gb": self.download_size_gb,
            "max_rss_mb": self.max_rss_mb,
            "rss_before_parse_mb": self.rss_before_parse_mb,
            "rss_after_parse_mb": self.rss_after_parse_mb,
            "fast_insert_batches": self.fast_insert_batches,
            "fallback_dedupe_batches": self.fallback_dedupe_batches,
            "duplicate_candidates": self.duplicate_candidates,
            "verified_duplicates": self.verified_duplicates,
            "hash_collision_candidates": self.hash_collision_candidates,
            "fast_path_disabled_after_duplicate": self.fast_path_disabled_after_duplicate,
            "audit_mode": self.audit_mode,
            "seen_key_count": self.seen_key_count,
            "seen_key_memory_estimate_mb": self.seen_key_memory_estimate_mb,
            "max_batch_size": self.max_batch_size,
            "download_elapsed_sec": self.download_elapsed_sec,
            "parse_dedupe_elapsed_sec": self.parse_dedupe_elapsed_sec,
            "db_replace_elapsed_sec": self.db_replace_elapsed_sec,
            "decode_elapsed": self.decode_elapsed,
            "decode_elapsed_sec": self.decode_elapsed,
            "normalize_elapsed": self.normalize_elapsed,
            "normalize_elapsed_sec": self.normalize_elapsed,
            "manufacturer_elapsed": self.manufacturer_elapsed,
            "manufacturer_normalization_elapsed_sec": self.manufacturer_elapsed,
            "stage_upsert_elapsed": self.stage_upsert_elapsed,
            "stage_upsert_elapsed_sec": self.stage_upsert_elapsed,
            "stage_commit_elapsed": self.stage_commit_elapsed,
            "stage_commit_elapsed_sec": self.stage_commit_elapsed,
            "stage_audit_elapsed": self.stage_audit_elapsed,
            "stage_audit_elapsed_sec": self.stage_audit_elapsed,
            "previous_count_elapsed": self.previous_count_elapsed,
            "temp_table_create_elapsed": self.temp_table_create_elapsed,
            "delete_elapsed": self.delete_elapsed,
            "stage_read_elapsed": self.stage_read_elapsed,
            "row_transform_elapsed": self.row_transform_elapsed,
            "mapping_build_elapsed": self.mapping_build_elapsed,
            "bulk_insert_elapsed": self.bulk_insert_elapsed,
            "copy_serialize_elapsed": self.copy_serialize_elapsed,
            "copy_transfer_elapsed": self.copy_transfer_elapsed,
            "temp_insert_elapsed": self.temp_insert_elapsed,
            "final_insert_elapsed": self.final_insert_elapsed,
            "validation_elapsed": self.validation_elapsed,
            "validation_pre_copy_elapsed": self.validation_pre_copy_elapsed,
            "validation_post_copy_elapsed": self.validation_post_copy_elapsed,
            "sqlite_select_open_elapsed": self.sqlite_select_open_elapsed,
            "sqlite_fetch_elapsed": self.sqlite_fetch_elapsed,
            "copy_prepare_elapsed": self.copy_prepare_elapsed,
            "copy_write_elapsed": self.copy_write_elapsed,
            "temp_row_count_elapsed": self.temp_row_count_elapsed,
            "old_rows_delete_elapsed": self.old_rows_delete_elapsed,
            "final_validation_elapsed": self.final_validation_elapsed,
            "index_or_constraint_elapsed": self.index_or_constraint_elapsed,
            "copy_row_count": self.copy_row_count,
            "final_inserted_row_count": self.final_inserted_row_count,
            "deleted_old_row_count": self.deleted_old_row_count,
            "final_production_row_count": self.final_production_row_count,
            "replacement_strategy": self.replacement_strategy,
            "copy_mode": self.copy_mode,
            "db_replace_batch_size": self.db_replace_batch_size,
            "flush_elapsed": self.flush_elapsed,
            "commit_elapsed": self.commit_elapsed,
            "cleanup_elapsed_sec": self.cleanup_elapsed_sec,
            "copy_backend": self.copy_backend,
            "copy_fallback_reason": self.copy_fallback_reason,
            "manufacturer_cache_hits": self.manufacturer_cache_hits,
            "manufacturer_cache_misses": self.manufacturer_cache_misses,
            "normalization_cache_hits": self.normalization_cache_hits,
            "normalization_cache_misses": self.normalization_cache_misses,
            "trace": self.trace,
        }


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(value: str | None, fallback: Any) -> Any:
    try:
        data = json.loads(value or "")
        return data if data is not None else fallback
    except Exception:
        return fallback


def _parse_id_set(raw: object) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        values = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(x).strip() for x in raw]
    else:
        values = [str(raw).strip()]
    out = set()
    for value in values:
        if value and value.lstrip("-").isdigit():
            out.add(str(int(value)))
    return out


def emit_filial_id_set(config: EmitConfig | None = None) -> set[str]:
    if config is not None:
        return {str(int(x)) for x in config.filial_ids}
    return _parse_id_set(os.getenv("EMIT_FILIAL_IDS", "1106,1107,1108,1111,1114,1149,8371"))


def is_emit_plk(*, filial_id: object = None, name: object = None, config: EmitConfig | None = None) -> bool:
    filial_text = str(filial_id or "").strip()
    if filial_text and filial_text in emit_filial_id_set(config):
        return True
    text = str(name or "").casefold()
    return any(marker.casefold() in text for marker in EMIT_NAME_MARKERS)


def emit_lightweight_parser_enabled() -> bool:
    return str(os.getenv("EMIT_LIGHTWEIGHT_PARSER") or "").strip().casefold() in {"1", "true", "yes", "on"}


def _free_disk_gb(path: Path) -> float:
    usage = shutil.disk_usage(path)
    return usage.free / (1024 ** 3)


def _ensure_free_disk(path: Path, min_free_gb: float) -> None:
    path.mkdir(parents=True, exist_ok=True)
    free_gb = _free_disk_gb(path)
    if free_gb < min_free_gb:
        raise RuntimeError(f"Free disk is {free_gb:.2f}GB, below EMIT_MIN_FREE_DISK_GB={min_free_gb}")


def _stage_sidecar_paths(path: Path) -> list[Path]:
    return [path, Path(str(path) + "-wal"), Path(str(path) + "-shm")]


def _stage_total_size_mb(path: Path) -> float:
    total = 0
    for item in _stage_sidecar_paths(path):
        if item.exists():
            total += item.stat().st_size
    return round(total / (1024 * 1024), 3)


def _stage_total_size_bytes(path: Path) -> int:
    total = 0
    for item in _stage_sidecar_paths(path):
        if item.exists():
            total += item.stat().st_size
    return total


def _delete_stage_files(path: Path | None) -> None:
    if path is None:
        return
    for item in _stage_sidecar_paths(path):
        if item.exists():
            item.unlink()


def _as_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip().replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except Exception:
        return None


def _as_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(str(value).strip()))
    except Exception:
        return None


def _first_positive_decimal(*values: object) -> tuple[Decimal | None, str]:
    saw_price = False
    saw_invalid = False
    for value in values:
        price = _as_decimal(value)
        if price is None:
            continue
        saw_price = True
        if price > 0:
            return price, ""
        saw_invalid = True
    if saw_invalid or saw_price:
        return None, "invalid_price"
    return None, "missing_price"


def _increment_skip(stats: EmitStats, reason: str) -> None:
    key = reason or "normalization_error"
    stats.skip_reasons[key] = int(stats.skip_reasons.get(key) or 0) + 1
    if key in {"invalid_price", "missing_price"}:
        stats.zero_price_rows_skipped += 1


def _add_elapsed(stats: EmitStats, field: str, started_at: float) -> None:
    setattr(stats, field, round(float(getattr(stats, field, 0.0) or 0.0) + (time.perf_counter() - started_at), 6))


def _emit_price(row: dict[str, Any], goods: dict[str, Any]) -> tuple[Decimal | None, str]:
    if row.get("goodsPrice") not in (None, ""):
        price = _as_decimal(row.get("goodsPrice"))
        if price is not None and price > 0:
            return price, ""
        return None, "invalid_price"
    return _first_positive_decimal(
        row.get("goodsPriceWithUserDiscount"),
        goods.get("price"),
        row.get("price"),
        row.get("distributor_price"),
    )


def _row_has_negative_price_candidate(row: dict[str, Any]) -> bool:
    goods = _nested_dict(row.get("goods"))
    for value in (
        row.get("goodsPrice"),
        row.get("goodsPriceWithUserDiscount"),
        goods.get("price"),
        row.get("price"),
        row.get("distributor_price"),
    ):
        price = _as_decimal(value)
        if price is not None and price < 0:
            return True
    return False


def _cache_info_snapshot() -> dict[str, tuple[int, int]]:
    manufacturer_infos = (
        _clean_text.cache_info(),
        _normalize_manufacturer_cleaned.cache_info(),
        _extract_manufacturer_cleaned.cache_info(),
    )
    normalization_infos = (
        _normalize_text_key_cached.cache_info(),
        _normalize_barcode_cached.cache_info(),
        _normalize_sku_key_cached.cache_info(),
        _normalize_name_without_price_noise_cached.cache_info(),
    )
    return {
        "manufacturer": (
            sum(info.hits for info in manufacturer_infos),
            sum(info.misses for info in manufacturer_infos),
        ),
        "normalization": (
            sum(info.hits for info in normalization_infos),
            sum(info.misses for info in normalization_infos),
        ),
    }


def _apply_cache_info_delta(stats: EmitStats, before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> None:
    before_mfr_hits, before_mfr_misses = before["manufacturer"]
    after_mfr_hits, after_mfr_misses = after["manufacturer"]
    before_norm_hits, before_norm_misses = before["normalization"]
    after_norm_hits, after_norm_misses = after["normalization"]
    stats.manufacturer_cache_hits = max(0, after_mfr_hits - before_mfr_hits)
    stats.manufacturer_cache_misses = max(0, after_mfr_misses - before_mfr_misses)
    stats.normalization_cache_hits = max(0, after_norm_hits - before_norm_hits)
    stats.normalization_cache_misses = max(0, after_norm_misses - before_norm_misses)


def _emit_performance_summary(stats: EmitStats) -> str:
    return (
        "\n======================================================\n"
        "Emit Performance Summary\n"
        "======================================================\n\n"
        "Download\n"
        "--------\n"
        f"download_elapsed_sec: {stats.download_elapsed_sec}\n"
        f"download_size_bytes: {stats.download_size_bytes or stats.downloaded_bytes}\n"
        f"download_size_mb: {stats.download_size_mb}\n"
        f"download_size_gb: {stats.download_size_gb}\n\n"
        "Parsing\n"
        "-------\n"
        f"decode_elapsed_sec: {stats.decode_elapsed}\n"
        f"normalize_elapsed_sec: {stats.normalize_elapsed}\n"
        f"manufacturer_normalization_elapsed_sec: {stats.manufacturer_elapsed}\n\n"
        "SQLite staging\n"
        "--------------\n"
        f"stage_upsert_elapsed_sec: {stats.stage_upsert_elapsed}\n"
        f"stage_commit_elapsed_sec: {stats.stage_commit_elapsed}\n"
        f"stage_audit_elapsed_sec: {stats.stage_audit_elapsed}\n\n"
        "SQLite staging path\n"
        "-------------------\n"
        f"fast_insert_batches: {stats.fast_insert_batches}\n"
        f"fallback_dedupe_batches: {stats.fallback_dedupe_batches}\n"
        f"duplicate_candidates: {stats.duplicate_candidates}\n"
        f"verified_duplicates: {stats.verified_duplicates}\n"
        f"hash_collision_candidates: {stats.hash_collision_candidates}\n"
        f"fast_path_disabled_after_duplicate: {stats.fast_path_disabled_after_duplicate}\n"
        f"audit_mode: {stats.audit_mode}\n"
        f"seen_key_count: {stats.seen_key_count}\n"
        f"seen_key_memory_estimate_mb: {stats.seen_key_memory_estimate_mb}\n"
        f"max_batch_size: {stats.max_batch_size}\n\n"
        "Parser statistics\n"
        "-----------------\n"
        f"input_rows: {stats.input_rows}\n"
        f"normalized_rows: {stats.normalized_rows}\n"
        f"positive_price_rows: {stats.positive_price_rows}\n"
        f"duplicate_rows_removed: {stats.duplicate_rows_removed}\n"
        f"zero_price_rows_skipped: {stats.zero_price_rows_skipped}\n"
        f"negative_price_rows_skipped: {stats.negative_price_rows_skipped}\n\n"
        "Cache\n"
        "-----\n"
        f"manufacturer_cache_hits: {stats.manufacturer_cache_hits}\n"
        f"manufacturer_cache_misses: {stats.manufacturer_cache_misses}\n"
        f"normalization_cache_hits: {stats.normalization_cache_hits}\n"
        f"normalization_cache_misses: {stats.normalization_cache_misses}\n\n"
        "Storage\n"
        "-------\n"
        f"rss_before_parse_mb: {stats.rss_before_parse_mb}\n"
        f"rss_after_parse_mb: {stats.rss_after_parse_mb}\n"
        f"stage_db_size_bytes: {stats.stage_db_size_bytes}\n"
        f"stage_db_size_mb: {stats.stage_db_size_mb}\n"
        f"stage_db_size_gb: {stats.stage_db_size_gb}\n\n"
        "Memory\n"
        "------\n"
        f"max_rss_mb: {stats.max_rss_mb}\n\n"
        "DB Replace\n"
        "----------\n"
        f"previous_count_elapsed: {stats.previous_count_elapsed}\n"
        f"temp_table_create_elapsed: {stats.temp_table_create_elapsed}\n"
        f"delete_elapsed: {stats.delete_elapsed}\n"
        f"stage_read_elapsed: {stats.stage_read_elapsed}\n"
        f"row_transform_elapsed: {stats.row_transform_elapsed}\n"
        f"copy_serialize_elapsed: {stats.copy_serialize_elapsed}\n"
        f"copy_transfer_elapsed: {stats.copy_transfer_elapsed}\n"
        f"temp_insert_elapsed: {stats.temp_insert_elapsed}\n"
        f"final_insert_elapsed: {stats.final_insert_elapsed}\n"
        f"validation_elapsed: {stats.validation_elapsed}\n"
        f"validation_pre_copy_elapsed: {stats.validation_pre_copy_elapsed}\n"
        f"validation_post_copy_elapsed: {stats.validation_post_copy_elapsed}\n"
        f"sqlite_select_open_elapsed: {stats.sqlite_select_open_elapsed}\n"
        f"sqlite_fetch_elapsed: {stats.sqlite_fetch_elapsed}\n"
        f"copy_prepare_elapsed: {stats.copy_prepare_elapsed}\n"
        f"copy_write_elapsed: {stats.copy_write_elapsed}\n"
        f"temp_row_count_elapsed: {stats.temp_row_count_elapsed}\n"
        f"old_rows_delete_elapsed: {stats.old_rows_delete_elapsed}\n"
        f"final_validation_elapsed: {stats.final_validation_elapsed}\n"
        f"copy_row_count: {stats.copy_row_count}\n"
        f"final_inserted_row_count: {stats.final_inserted_row_count}\n"
        f"deleted_old_row_count: {stats.deleted_old_row_count}\n"
        f"final_production_row_count: {stats.final_production_row_count}\n"
        f"replacement_strategy: {stats.replacement_strategy}\n"
        f"copy_mode: {stats.copy_mode}\n"
        f"db_replace_batch_size: {stats.db_replace_batch_size}\n"
        f"commit_elapsed: {stats.commit_elapsed}\n"
        f"replace_elapsed_sec: {stats.db_replace_elapsed_sec}\n"
        f"copy_backend: {stats.copy_backend}\n"
        f"copy_fallback_reason: {stats.copy_fallback_reason}\n\n"
        "======================================================"
    )


def _nested_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first(row: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row and row.get(key) not in (None, ""):
            return row.get(key)
    return None


@lru_cache(maxsize=65536)
def _normalize_text_key_cached(text: str) -> str:
    text = text.casefold().replace("ё", "е")
    text = _NORMALIZE_TEXT_NON_WORD_RE.sub(" ", text)
    return _NORMALIZE_TEXT_SPACES_RE.sub(" ", text).strip()


def normalize_text_key(value: object) -> str:
    return _normalize_text_key_cached(str(value or ""))


@lru_cache(maxsize=65536)
def _normalize_barcode_cached(text: str) -> str:
    digits = _BARCODE_RE.sub("", text)
    return digits if 6 <= len(digits) <= 18 else ""


def normalize_barcode(value: object) -> str:
    return _normalize_barcode_cached(str(value or ""))


@lru_cache(maxsize=65536)
def _normalize_sku_key_cached(text: str) -> str:
    text = text.strip()
    barcode = normalize_barcode(text)
    if barcode:
        return f"barcode:{barcode}"
    key = normalize_text_key(text)
    key = _NORMALIZE_SKU_RE.sub("", key)
    return f"sku:{key}" if key else ""


def normalize_sku_key(value: object) -> str:
    return _normalize_sku_key_cached(str(value or ""))


def _row_lookup(row: dict[str, Any], goods: dict[str, Any], *keys: str) -> Any:
    value = _first(row, *keys)
    if value not in (None, ""):
        return value
    return _first(goods, *keys)


def extract_variant_key(row: dict[str, Any], goods: dict[str, Any] | None = None) -> str:
    goods = goods or _nested_dict(row.get("goods"))
    for key in (
        "distributorGoodsId",
        "distributor_goods_id",
        "distributorProductId",
        "sku",
        "code",
        "barcode",
        "barCode",
        "ean",
        "gtin",
    ):
        value = _row_lookup(row, goods, key)
        normalized = normalize_sku_key(value)
        if normalized:
            return normalized
    return ""


def extract_producer_key(row: dict[str, Any], goods: dict[str, Any] | None = None, name: str = "") -> str:
    goods = goods or _nested_dict(row.get("goods"))
    producer_raw = _row_lookup(row, goods, "distributorProducer", "manufacturer", "producer", "brand")
    producer = resolve_manufacturer(producer_raw, name, default="")
    return normalize_text_key(producer)


def _producer_key_from_resolved(producer: object) -> str:
    return normalize_text_key(producer)


def extract_pack_signature(row: dict[str, Any], goods: dict[str, Any] | None = None, name: str = "") -> str:
    goods = goods or _nested_dict(row.get("goods"))
    explicit_parts: list[str] = []
    for key in (
        "box",
        "pack",
        "package_count",
        "packageCount",
        "quantity",
        "qty",
        "dosage",
        "dose",
        "volume",
        "weight",
        "number",
    ):
        value = _row_lookup(row, goods, key)
        if value not in (None, ""):
            explicit_parts.append(f"{key}:{normalize_text_key(value)}")
    if explicit_parts:
        return "|".join(explicit_parts[:4])

    text = normalize_text_key(name or _row_lookup(row, goods, "fullName", "name", "distributorGoodsName"))
    matches: list[str] = []
    for pattern in _PACK_PATTERNS:
        matches.extend(pattern.findall(text))
    cleaned = [_NORMALIZE_TEXT_SPACES_RE.sub("", match.casefold()) for match in matches if str(match).strip()]
    return "|".join(list(dict.fromkeys(cleaned))[:6])


@lru_cache(maxsize=65536)
def _normalize_name_without_price_noise_cached(text: str) -> str:
    text = text.casefold().replace("ё", "е")
    text = _PRICE_NOISE_RE.sub(" ", text)
    text = _PRICE_TAIL_RE.sub(" ", text)
    return normalize_text_key(text)


def normalize_name_without_price_noise(value: object) -> str:
    return _normalize_name_without_price_noise_cached(str(value or ""))


def normalize_emit_item(row: dict[str, Any], *, filial_id: int, filial_name: str, stats: EmitStats | None = None) -> dict[str, Any] | None:
    goods = _nested_dict(row.get("goods"))
    goods_id = _as_int(_first(row, "goodsId", "goods_id", "provisor_goods_id") or goods.get("id") or goods.get("goodsId"))
    price, _reason = _emit_price(row, goods)
    if price is None:
        return None
    name = str(
        goods.get("fullName")
        or _first(row, "goods_full_name", "fullName", "name")
        or row.get("distributorGoodsName")
        or goods.get("name")
        or ""
    ).strip()
    if not name:
        return None
    producer_raw = row.get("distributorProducer") or _first(row, "manufacturer", "producer") or goods.get("producer")
    manufacturer_started = time.perf_counter()
    producer = resolve_manufacturer(producer_raw, name, default="")
    if stats is not None:
        _add_elapsed(stats, "manufacturer_elapsed", manufacturer_started)
    distributor_goods_id = str(_first(row, "distributorGoodsId", "distributor_goods_id", "sku", "code") or "").strip()
    variant_key = extract_variant_key(row, goods)
    pack_signature = extract_pack_signature(row, goods, name=name)
    producer_key = _producer_key_from_resolved(producer)
    normalized_name_key = normalize_name_without_price_noise(name)
    source_timestamp = str(_first(row, "insertedDate", "updatedAt", "updated_at", "source_updated_at", "timestamp") or "").strip()
    stock = _as_decimal(_first(row, "stored", "stock", "quantity"))
    pack = _as_decimal(_first(row, "box", "pack", "package_count"))
    raw_json = json.dumps(row, ensure_ascii=False, default=str)
    if len(raw_json) > 4000:
        raw_json = json.dumps(
            {
                "id": row.get("id"),
                "goodsId": goods_id,
                "distributorGoodsId": distributor_goods_id,
                "distributorGoodsName": name,
                "distributorProducer": producer,
                "price": str(price),
                "filialId": filial_id,
            },
            ensure_ascii=False,
            default=str,
        )
    return {
        "provisor_id": _as_int(row.get("id")),
        "provisor_goods_id": goods_id,
        "filial_id": _as_int(_first(row, "filialId", "filial_id")) or filial_id,
        "name": name,
        "reg_number": str(goods.get("regNumber") or row.get("regNumber") or "").strip(),
        "distributor_goods_name": name,
        "distributor_goods_id": distributor_goods_id,
        "distributor_price": float(price),
        "stock": float(stock) if stock is not None else None,
        "package_count": float(pack) if pack is not None else None,
        "expiry_date": str(_first(row, "shelfLife", "expiry_date", "expiryDate") or "").strip(),
        "raw_name": name,
        "raw_manufacturer": producer,
        "raw_json": raw_json,
        "source_item_id": _as_int(row.get("id")),
        "filial_name": filial_name,
        "variant_key": variant_key,
        "pack_signature": pack_signature,
        "producer_key": producer_key,
        "normalized_name_key": normalized_name_key,
        "source_timestamp": source_timestamp,
    }


def normalize_emit_item_lightweight(
    row: dict[str, Any],
    *,
    filial_id: int,
    filial_name: str = "",
    stats: EmitStats | None = None,
) -> dict[str, Any] | None:
    goods = _nested_dict(row.get("goods"))
    goods_id = _as_int(_first(row, "goodsId", "goods_id", "provisor_goods_id") or goods.get("id") or goods.get("goodsId"))
    price, _reason = _emit_price(row, goods)
    if price is None:
        return None
    name = str(
        goods.get("fullName")
        or _first(row, "goods_full_name", "fullName", "name")
        or row.get("distributorGoodsName")
        or goods.get("name")
        or ""
    ).strip()
    if not name:
        return None
    producer_raw = row.get("distributorProducer") or _first(row, "manufacturer", "producer") or goods.get("producer")
    manufacturer_started = time.perf_counter()
    producer = resolve_manufacturer(producer_raw, name, default="")
    if stats is not None:
        _add_elapsed(stats, "manufacturer_elapsed", manufacturer_started)
    return {
        "provisor_id": _as_int(row.get("id")),
        "provisor_goods_id": goods_id,
        "distributor_goods_id": str(_first(row, "distributorGoodsId", "distributor_goods_id", "sku", "code") or "").strip(),
        "distributor_price": float(price),
        "name": name,
        "raw_manufacturer": producer,
        "filial_id": _as_int(_first(row, "filialId", "filial_id")) or filial_id,
        "source_timestamp": str(_first(row, "insertedDate", "updatedAt", "updated_at", "source_updated_at", "timestamp") or "").strip(),
    }


def emit_skip_reason(row: dict[str, Any]) -> str:
    goods = _nested_dict(row.get("goods"))
    price, reason = _emit_price(row, goods)
    if price is None:
        return reason
    name = str(
        goods.get("fullName")
        or _first(row, "goods_full_name", "fullName", "name")
        or row.get("distributorGoodsName")
        or goods.get("name")
        or ""
    ).strip()
    if not name:
        return "missing_name"
    return "normalization_error"


def _dedupe_key(item: dict[str, Any]) -> tuple[str, ...]:
    goods_id = item.get("provisor_goods_id")
    variant = str(item.get("variant_key") or "").strip()
    pack = str(item.get("pack_signature") or "").strip()
    producer = str(item.get("producer_key") or "").strip()
    if goods_id:
        if variant:
            return ("goodsId+variant", str(goods_id), variant)
        return ("goodsId+pack+producer", str(goods_id), pack, producer)
    return (
        "fallback",
        str(item.get("normalized_name_key") or normalize_name_without_price_noise(item.get("name"))),
        producer,
        pack,
        variant,
    )


def _trace_sku() -> str:
    return str(os.getenv("EMIT_TRACE_SKU", DEFAULT_TRACE_SKU) or "").strip()


def _trace_goods_id() -> int | None:
    value = _trace_sku()
    try:
        return int(value)
    except Exception:
        return None


def _stage_logical_key(item: dict[str, Any]) -> tuple[str, ...]:
    """Existing staged-row identity. Keep these fields/order stable for dedupe semantics."""
    return (
        *_dedupe_key(item),
        "row",
        str(item.get("provisor_id") or ""),
        str(item.get("distributor_price") or ""),
        str(item.get("stock") or ""),
        str(item.get("source_timestamp") or ""),
        str(item.get("raw_json") or ""),
    )


def _canonical_stage_logical_key(item: dict[str, Any]) -> str:
    return json.dumps(list(_stage_logical_key(item)), ensure_ascii=False, separators=(",", ":"), default=str)


def _stage_storage_key(item: dict[str, Any]) -> str:
    """Fixed-size SQLite storage key derived from the full logical staged-row identity."""
    return hashlib.sha256(_canonical_stage_logical_key(item).encode("utf-8")).hexdigest()


def _dedupe_score(item: dict[str, Any]) -> tuple[int, int, int, int, int, float, str]:
    has_goods = 1 if item.get("provisor_goods_id") else 0
    has_price = 1 if float(item.get("distributor_price") or 0) > 0 else 0
    has_variant = 1 if str(item.get("variant_key") or "").strip() else 0
    name_len = min(500, len(str(item.get("name") or "").strip()))
    has_producer = 1 if str(item.get("producer_key") or item.get("raw_manufacturer") or "").strip() else 0
    price = float(item.get("distributor_price") or 0)
    timestamp = str(item.get("source_timestamp") or "")
    return (has_price, has_goods, has_variant, name_len, has_producer, -price, timestamp)


def _candidate_quality(item: dict[str, Any]) -> tuple[int, int, int, int, int, float, str]:
    return _dedupe_score(item)


def _quality_json(item: dict[str, Any]) -> str:
    return json.dumps(list(_candidate_quality(item)), ensure_ascii=False)


def _quality_tuple(value: str | None) -> tuple[Any, ...]:
    raw = _json_loads(value, [0, 0, 0, 0])
    try:
        return tuple(raw)  # type: ignore[return-value]
    except Exception:
        return (0, 0, 0, 0, 0, 0.0, "")


def _json_sample_add(value: str | None, item: object, *, limit: int = 5) -> str:
    sample = _json_loads(value, [])
    if not isinstance(sample, list):
        sample = []
    text = str(item or "").strip()
    if text and text not in sample:
        sample.append(text)
    return json.dumps(sample[:limit], ensure_ascii=False)


def deduplicate_emit_items(items: Iterable[dict[str, Any]], stats: EmitStats) -> list[dict[str, Any]]:
    best: dict[tuple[str, ...], dict[str, Any]] = {}
    for item in items:
        stats.normalized_rows += 1
        if not item.get("provisor_goods_id"):
            stats.rows_without_goodsId += 1
        key = _dedupe_key(item)
        existing = best.get(key)
        if existing is None:
            best[key] = item
            continue
        stats.duplicate_rows_removed += 1
        if _dedupe_score(item) > _dedupe_score(existing):
            best[key] = item
    return list(best.values())


def current_rss_mb() -> float | None:
    try:
        import psutil  # type: ignore

        return round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 2)
    except Exception:
        return None


def _emit_worker_identity() -> dict[str, Any]:
    return {
        "worker_owner_id": os.getenv("HOSTNAME") or os.getenv("COMPUTERNAME") or socket.gethostname(),
        "worker_pid": os.getpid(),
        "instance_id": os.getenv("RAILWAY_REPLICA_ID") or os.getenv("RENDER_INSTANCE_ID") or os.getenv("HOSTNAME") or "",
    }


def _temp_disk_usage(config: EmitConfig) -> dict[str, Any]:
    temp_dir = Path(config.temp_dir)
    total = 0
    files = 0
    if temp_dir.exists():
        for path in temp_dir.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                    files += 1
                except OSError:
                    continue
    return {"temp_disk_bytes": total, "temp_disk_files": files}


def _raise_if_memory_exceeded(config: EmitConfig | None, *, stage: str, stats: EmitStats | None = None) -> None:
    limit = int(getattr(config, "max_memory_mb", 0) or 0)
    rss = current_rss_mb()
    if stats is not None and rss is not None:
        stats.max_rss_mb = max(float(stats.max_rss_mb or 0.0), rss)
    if limit > 0 and rss is not None and rss > limit:
        raise MemoryError(f"Emit worker RSS {rss}MB exceeded EMIT_MAX_MEMORY_MB={limit} during {stage}")


def _update_max_rss(stats: EmitStats) -> None:
    rss = current_rss_mb()
    if rss is not None:
        stats.max_rss_mb = max(float(stats.max_rss_mb or 0.0), rss)


def open_stage_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA page_size=32768")
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA locking_mode=EXCLUSIVE")
    conn.execute("PRAGMA cache_size=-262144")
    conn.execute("PRAGMA mmap_size=268435456")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stage_items (
            dedupe_hash TEXT PRIMARY KEY,
            key_type TEXT NOT NULL DEFAULT '',
            quality_json TEXT NOT NULL,
            provisor_id INTEGER,
            provisor_goods_id INTEGER,
            goods_id_text TEXT NOT NULL DEFAULT '',
            variant_key TEXT NOT NULL DEFAULT '',
            pack_signature TEXT NOT NULL DEFAULT '',
            producer_key TEXT NOT NULL DEFAULT '',
            rows_seen INTEGER NOT NULL DEFAULT 1,
            names_sample_json TEXT NOT NULL DEFAULT '[]',
            producers_sample_json TEXT NOT NULL DEFAULT '[]',
            price_min REAL,
            price_max REAL,
            filial_id INTEGER,
            name TEXT NOT NULL DEFAULT '',
            reg_number TEXT NOT NULL DEFAULT '',
            distributor_goods_name TEXT NOT NULL DEFAULT '',
            distributor_goods_id TEXT NOT NULL DEFAULT '',
            distributor_price REAL,
            stock REAL,
            package_count REAL,
            expiry_date TEXT NOT NULL DEFAULT '',
            raw_name TEXT NOT NULL DEFAULT '',
            raw_manufacturer TEXT NOT NULL DEFAULT '',
            raw_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    return conn


def open_lightweight_stage_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA page_size=32768")
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA locking_mode=EXCLUSIVE")
    conn.execute("PRAGMA cache_size=-262144")
    conn.execute("PRAGMA mmap_size=268435456")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stage_items_lightweight (
            provisor_id INTEGER,
            provisor_goods_id INTEGER,
            distributor_goods_id TEXT,
            distributor_price REAL NOT NULL,
            name TEXT NOT NULL,
            raw_manufacturer TEXT,
            filial_id INTEGER,
            source_timestamp TEXT
        )
        """
    )
    return conn


_LIGHTWEIGHT_STAGE_INSERT_SQL = """
    INSERT INTO stage_items_lightweight (
        provisor_id, provisor_goods_id, distributor_goods_id, distributor_price,
        name, raw_manufacturer, filial_id, source_timestamp
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""


def _lightweight_stage_values(item: dict[str, Any]) -> tuple[Any, ...]:
    return (
        item.get("provisor_id"),
        item.get("provisor_goods_id"),
        item.get("distributor_goods_id") or "",
        item.get("distributor_price"),
        item.get("name") or "",
        item.get("raw_manufacturer") or "",
        item.get("filial_id"),
        item.get("source_timestamp") or "",
    )


def _stage_values(item: dict[str, Any]) -> tuple[Any, ...]:
    key = _stage_storage_key(item)
    group_key = _dedupe_key(item)
    price = item.get("distributor_price")
    return (
        key,
        group_key[0],
        _quality_json(item),
        item.get("provisor_id"),
        item.get("provisor_goods_id"),
        str(item.get("provisor_goods_id") or ""),
        item.get("variant_key") or "",
        item.get("pack_signature") or "",
        item.get("producer_key") or "",
        1,
        json.dumps([item.get("name") or ""] if item.get("name") else [], ensure_ascii=False),
        json.dumps([item.get("raw_manufacturer") or ""] if item.get("raw_manufacturer") else [], ensure_ascii=False),
        price,
        price,
        item.get("filial_id"),
        item.get("name") or "",
        item.get("reg_number") or "",
        item.get("distributor_goods_name") or item.get("name") or "",
        item.get("distributor_goods_id") or "",
        item.get("distributor_price"),
        item.get("stock"),
        item.get("package_count"),
        item.get("expiry_date") or "",
        item.get("raw_name") or item.get("name") or "",
        item.get("raw_manufacturer") or "",
        item.get("raw_json") or "{}",
    )


def _stage_upsert(conn: sqlite3.Connection, item: dict[str, Any], stats: EmitStats) -> None:
    values = _stage_values(item)
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO stage_items (
            dedupe_hash, key_type, quality_json, provisor_id, provisor_goods_id, goods_id_text,
            variant_key, pack_signature, producer_key, rows_seen, names_sample_json,
            producers_sample_json, price_min, price_max, filial_id, name, reg_number,
            distributor_goods_name, distributor_goods_id, distributor_price, stock, package_count,
            expiry_date, raw_name, raw_manufacturer, raw_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    if cursor.rowcount:
        return
    conn.execute(
        "UPDATE stage_items SET rows_seen = rows_seen + 1 WHERE dedupe_hash = ?",
        (values[0],),
    )
    stats.duplicate_rows_removed += 1


@dataclass
class _AuditGroup:
    count: int = 0
    variants: list[str] = field(default_factory=list)
    variant_seen: set[str] = field(default_factory=set)
    price_min: float | None = None
    price_max: float | None = None
    names_sample: list[str] = field(default_factory=list)
    producers_sample: list[str] = field(default_factory=list)


@dataclass
class _StageAuditAccumulator:
    key_type_counts: Counter[str] = field(default_factory=Counter)
    goods_groups: dict[str, _AuditGroup] = field(default_factory=dict)
    fallback_rows: list[dict[str, Any]] = field(default_factory=list)
    limit: int = 20

    def add(self, item: dict[str, Any]) -> None:
        key_type = _dedupe_key(item)[0]
        self.key_type_counts[str(key_type or "")] += 1
        goods_id = str(item.get("provisor_goods_id") or "")
        if goods_id:
            group = self.goods_groups.get(goods_id)
            if group is None:
                group = _AuditGroup()
                self.goods_groups[goods_id] = group
            name = str(item.get("name") or "").strip()
            producer = str(item.get("raw_manufacturer") or "").strip()
            if name and len(group.names_sample) < 5 and name not in group.names_sample:
                group.names_sample.append(name)
            if producer and len(group.producers_sample) < 5 and producer not in group.producers_sample:
                group.producers_sample.append(producer)
            if key_type == "goodsId+variant":
                group.count += 1
                variant = str(item.get("variant_key") or "")
                if variant and len(group.variants) < 10 and variant not in group.variant_seen:
                    group.variant_seen.add(variant)
                    group.variants.append(variant)
                price = item.get("distributor_price")
                if price is not None:
                    price_float = float(price)
                    group.price_min = price_float if group.price_min is None else min(group.price_min, price_float)
                    group.price_max = price_float if group.price_max is None else max(group.price_max, price_float)
        elif (
            key_type == "fallback"
            and not str(item.get("variant_key") or "").strip()
            and not str(item.get("pack_signature") or "").strip()
            and len(self.fallback_rows) < self.limit
        ):
            self.fallback_rows.append(
                {
                    "reason": "fallback_without_barcode_or_pack",
                    "goodsId": "",
                    "variants_count": 1,
                    "rows_seen": 1,
                    "dedupe_hash": _stage_storage_key(item),
                    "names_sample": [item.get("name") or ""] if item.get("name") else [],
                    "producers_sample": [item.get("raw_manufacturer") or ""] if item.get("raw_manufacturer") else [],
                    "prices_min": item.get("distributor_price"),
                    "prices_max": item.get("distributor_price"),
                }
            )

    def result(self, *, limit: int = 20) -> tuple[dict[str, int], list[dict[str, Any]]]:
        suspicious: list[dict[str, Any]] = []
        groups = sorted(
            ((goods_id, group) for goods_id, group in self.goods_groups.items() if group.count >= 10),
            key=lambda row: row[1].count,
            reverse=True,
        )
        for goods_id, group in groups[:limit]:
            suspicious.append(
                {
                    "reason": "same_goodsId_many_variants",
                    "goodsId": goods_id,
                    "variants_count": int(group.count or 0),
                    "variants_sample": group.variants[:10],
                    "names_sample": group.names_sample[:10],
                    "producers_sample": group.producers_sample[:10],
                    "prices_min": group.price_min,
                    "prices_max": group.price_max,
                }
            )
        remaining = max(0, limit - len(suspicious))
        if remaining:
            suspicious.extend(self.fallback_rows[:remaining])
        return dict(self.key_type_counts), suspicious[:limit]


def _chunks(values: list[str], size: int) -> Iterable[list[str]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _stage_existing_keys(conn: sqlite3.Connection, keys: list[str]) -> set[str]:
    existing: set[str] = set()
    if not keys:
        return existing
    for chunk in _chunks(keys, 900):
        placeholders = ",".join("?" for _ in chunk)
        existing.update(
            str(row[0])
            for row in conn.execute(
                f"SELECT dedupe_hash FROM stage_items WHERE dedupe_hash IN ({placeholders})",
                chunk,
            ).fetchall()
        )
    return existing


_STAGE_INSERT_SQL = """
    INSERT OR IGNORE INTO stage_items (
        dedupe_hash, key_type, quality_json, provisor_id, provisor_goods_id, goods_id_text,
        variant_key, pack_signature, producer_key, rows_seen, names_sample_json,
        producers_sample_json, price_min, price_max, filial_id, name, reg_number,
        distributor_goods_name, distributor_goods_id, distributor_price, stock, package_count,
        expiry_date, raw_name, raw_manufacturer, raw_json
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_STAGE_INSERT_STRICT_SQL = _STAGE_INSERT_SQL.replace("INSERT OR IGNORE INTO", "INSERT INTO", 1)


def _stage_compact_key(canonical_key: str) -> bytes:
    return hashlib.blake2b(canonical_key.encode("utf-8"), digest_size=8).digest()


def _estimate_seen_key_memory_mb(seen_keys: set[bytes]) -> float:
    if not seen_keys:
        return 0.0
    sample = next(iter(seen_keys))
    total = sys.getsizeof(seen_keys) + (len(seen_keys) * sys.getsizeof(sample))
    return round(total / (1024 * 1024), 3)


def _stage_progress_payload(stats: EmitStats, stage_path: Path, started: float) -> dict[str, Any]:
    elapsed = max(time.perf_counter() - started, 0.001)
    stage_bytes = _stage_total_size_bytes(stage_path)
    rss = current_rss_mb()
    if rss is not None:
        stats.max_rss_mb = max(float(stats.max_rss_mb or 0.0), rss)
    return {
        "current_stage": "parsing",
        "parsed_rows": stats.input_rows,
        "normalized_rows": stats.normalized_rows,
        "positive_price_rows": stats.positive_price_rows,
        "staged_rows_estimate": max(0, int(stats.positive_price_rows or 0) - int(stats.duplicate_rows_removed or 0)),
        "final_rows_saved": stats.final_rows_saved,
        "duplicate_rows_removed": stats.duplicate_rows_removed,
        "zero_price_rows_skipped": stats.zero_price_rows_skipped,
        "negative_price_rows_skipped": stats.negative_price_rows_skipped,
        "parse_elapsed_sec": round(elapsed, 3),
        "parse_rows_per_sec": round(float(stats.input_rows or 0) / elapsed, 3),
        "stage_db_size_bytes": stage_bytes,
        "stage_db_size_mb": round(stage_bytes / (1024 * 1024), 3),
        "stage_db_size_gb": round(stage_bytes / (1024 ** 3), 4),
        "rss_mb": rss,
        "max_rss_mb": stats.max_rss_mb,
        "batch_size": stats.max_batch_size,
        "seen_key_count": stats.seen_key_count,
        "seen_key_memory_estimate_mb": stats.seen_key_memory_estimate_mb,
    }


def _maybe_emit_parse_progress(
    *,
    stats: EmitStats,
    stage_path: Path,
    started: float,
    last_progress_at: float | None,
    progress_interval_seconds: float,
    progress_callback: Callable[[dict[str, Any]], None] | None,
    force: bool = False,
) -> float | None:
    if progress_callback is None:
        return last_progress_at
    now = time.perf_counter()
    interval = max(0.0, float(progress_interval_seconds))
    if not force and last_progress_at is not None and now - last_progress_at < interval:
        return last_progress_at
    progress_callback(_stage_progress_payload(stats, stage_path, started))
    return now


def _stage_insert_many_dedupe(conn: sqlite3.Connection, values: list[tuple[Any, ...]], stats: EmitStats) -> None:
    key_counts = Counter(str(row[0]) for row in values)
    existing = _stage_existing_keys(conn, list(key_counts.keys()))
    conn.executemany(_STAGE_INSERT_SQL, values)
    duplicate_updates = [
        (count if key in existing else count - 1, key)
        for key, count in key_counts.items()
        if (count if key in existing else count - 1) > 0
    ]
    if duplicate_updates:
        conn.executemany(
            "UPDATE stage_items SET rows_seen = rows_seen + ? WHERE dedupe_hash = ?",
            duplicate_updates,
        )
        stats.duplicate_rows_removed += sum(int(count) for count, _key in duplicate_updates)


def _stage_insert_many(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
    stats: EmitStats,
    seen_compact_keys: set[bytes] | None = None,
) -> bool:
    if not items:
        return True
    values = [_stage_values(item) for item in items]
    if seen_compact_keys is None:
        _stage_insert_many_dedupe(conn, values, stats)
        return False

    canonical_keys = [str(row[0]) for row in values]
    compact_keys = [_stage_compact_key(key) for key in canonical_keys]
    compact_counts = Counter(compact_keys)
    candidate_compacts = {key for key, count in compact_counts.items() if count > 1 or key in seen_compact_keys}
    if not candidate_compacts:
        conn.executemany(_STAGE_INSERT_STRICT_SQL, values)
        seen_compact_keys.update(compact_keys)
        stats.fast_insert_batches += 1
        return True

    stats.duplicate_candidates += sum(1 for key in compact_keys if key in candidate_compacts)
    candidate_full_keys = [key for key, compact in zip(canonical_keys, compact_keys) if compact in candidate_compacts]
    existing = _stage_existing_keys(conn, list(dict.fromkeys(candidate_full_keys)))
    batch_counts = Counter(candidate_full_keys)
    verified = sum((count if key in existing else count - 1) for key, count in batch_counts.items())
    stats.verified_duplicates += verified
    stats.hash_collision_candidates += max(0, len(candidate_full_keys) - verified)
    _stage_insert_many_dedupe(conn, values, stats)
    seen_compact_keys.update(compact_keys)
    stats.fallback_dedupe_batches += 1
    return False


def _sqlite_table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _stage_is_lightweight(conn: sqlite3.Connection) -> bool:
    return _sqlite_table_exists(conn, "stage_items_lightweight")


def stage_row_count(stage_db_path: Path) -> int:
    with closing(sqlite3.connect(str(stage_db_path))) as conn:
        table = "stage_items_lightweight" if _stage_is_lightweight(conn) else "stage_items"
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] or 0)


def iter_stage_rows(stage_db_path: Path, *, batch_size: int) -> Iterable[list[dict[str, Any]]]:
    with closing(sqlite3.connect(str(stage_db_path))) as conn:
        conn.row_factory = sqlite3.Row
        last_rowid = 0
        while True:
            rows = _fetch_stage_row_batch(conn, last_rowid=last_rowid, batch_size=batch_size)
            if not rows:
                break
            last_rowid = int(rows[-1]["rowid"])
            yield [{key: row[key] for key in row.keys() if key != "rowid"} for row in rows]


def _fetch_stage_row_batch(sqlite_conn: sqlite3.Connection, *, last_rowid: int, batch_size: int) -> list[sqlite3.Row]:
    if _stage_is_lightweight(sqlite_conn):
        cursor = sqlite_conn.execute(
            """
            SELECT rowid, provisor_id, provisor_goods_id, filial_id, name, '' AS reg_number,
                   name AS distributor_goods_name, distributor_goods_id, distributor_price,
                   NULL AS stock, NULL AS package_count, '' AS expiry_date,
                   name AS raw_name, COALESCE(raw_manufacturer, '') AS raw_manufacturer,
                   '{}' AS raw_json
            FROM stage_items_lightweight
            WHERE rowid > ?
            ORDER BY rowid
            LIMIT ?
            """,
            (last_rowid, batch_size),
        )
        try:
            return cursor.fetchall()
        finally:
            cursor.close()
    cursor = sqlite_conn.execute(
        """
        SELECT rowid, provisor_id, provisor_goods_id, filial_id, name, reg_number,
               distributor_goods_name, distributor_goods_id, distributor_price,
               stock, package_count, expiry_date, raw_name, raw_manufacturer, raw_json
        FROM stage_items
        WHERE rowid > ?
        ORDER BY rowid
        LIMIT ?
        """,
        (last_rowid, batch_size),
    )
    try:
        return cursor.fetchall()
    finally:
        cursor.close()


def iter_stage_copy_rows(stage_db_path: Path, *, batch_size: int) -> Iterable[list[tuple[Any, ...]]]:
    with closing(sqlite3.connect(str(stage_db_path))) as conn:
        last_rowid = 0
        while True:
            rows = _fetch_stage_copy_batch(conn, last_rowid=last_rowid, batch_size=batch_size)
            if not rows:
                break
            last_rowid = int(rows[-1][0])
            yield [tuple(row[1:]) for row in rows]


def _fetch_stage_copy_batch(sqlite_conn: sqlite3.Connection, *, last_rowid: int, batch_size: int) -> list[tuple[Any, ...]]:
    if _stage_is_lightweight(sqlite_conn):
        cursor = sqlite_conn.execute(
            """
            SELECT rowid, provisor_id, provisor_goods_id, filial_id, name, '' AS reg_number,
                   name AS distributor_goods_name, distributor_goods_id, distributor_price,
                   NULL AS stock, NULL AS package_count, '' AS expiry_date,
                   name AS raw_name, COALESCE(raw_manufacturer, '') AS raw_manufacturer,
                   '{}' AS raw_json
            FROM stage_items_lightweight
            WHERE rowid > ?
            ORDER BY rowid
            LIMIT ?
            """,
            (last_rowid, batch_size),
        )
        try:
            return cursor.fetchall()
        finally:
            cursor.close()
    cursor = sqlite_conn.execute(
        """
        SELECT rowid, provisor_id, provisor_goods_id, filial_id, name, reg_number,
               distributor_goods_name, distributor_goods_id, distributor_price,
               stock, package_count, expiry_date, raw_name, raw_manufacturer, raw_json
        FROM stage_items
        WHERE rowid > ?
        ORDER BY rowid
        LIMIT ?
        """,
        (last_rowid, batch_size),
    )
    try:
        return cursor.fetchall()
    finally:
        cursor.close()


def collect_stage_audit(conn: sqlite3.Connection, *, limit: int = 20) -> tuple[dict[str, int], list[dict[str, Any]]]:
    key_type_counts = {
        str(key_type or ""): int(count or 0)
        for key_type, count in conn.execute("SELECT key_type, COUNT(*) FROM stage_items GROUP BY key_type").fetchall()
    }
    suspicious: list[dict[str, Any]] = []
    for row in conn.execute(
        """
        SELECT goods_id_text, COUNT(*) AS variants_count,
               GROUP_CONCAT(DISTINCT variant_key) AS variants,
               MIN(price_min) AS price_min, MAX(price_max) AS price_max
        FROM stage_items
        WHERE goods_id_text != '' AND key_type = 'goodsId+variant'
        GROUP BY goods_id_text
        HAVING COUNT(*) >= 10
        ORDER BY COUNT(*) DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall():
        samples = conn.execute(
            """
            SELECT names_sample_json, producers_sample_json
            FROM stage_items
            WHERE goods_id_text = ?
            LIMIT 5
            """,
            (row[0],),
        ).fetchall()
        suspicious.append(
            {
                "reason": "same_goodsId_many_variants",
                "goodsId": row[0],
                "variants_count": int(row[1] or 0),
                "variants_sample": str(row[2] or "").split(",")[:10],
                "names_sample": [item for sample in samples for item in _json_loads(sample[0], [])][:10],
                "producers_sample": [item for sample in samples for item in _json_loads(sample[1], [])][:10],
                "prices_min": row[3],
                "prices_max": row[4],
            }
        )
    remaining = max(0, limit - len(suspicious))
    if remaining:
        for row in conn.execute(
            """
            SELECT goods_id_text, rows_seen, names_sample_json, producers_sample_json, price_min, price_max, pack_signature, producer_key
            FROM stage_items
            WHERE key_type = 'goodsId+pack+producer' AND variant_key = '' AND rows_seen >= 2
            ORDER BY rows_seen DESC
            LIMIT ?
            """,
            (remaining,),
        ).fetchall():
            suspicious.append(
                {
                    "reason": "same_goodsId_merged_without_variant",
                    "goodsId": row[0],
                    "variants_count": 1,
                    "rows_seen": int(row[1] or 0),
                    "pack_signature": row[6] or "",
                    "producer_key": row[7] or "",
                    "names_sample": _json_loads(row[2], []),
                    "producers_sample": _json_loads(row[3], []),
                    "prices_min": row[4],
                    "prices_max": row[5],
                }
            )
    remaining = max(0, limit - len(suspicious))
    if remaining:
        for row in conn.execute(
            """
            SELECT rows_seen, names_sample_json, producers_sample_json, price_min, price_max, dedupe_hash
            FROM stage_items
            WHERE key_type = 'fallback' AND variant_key = '' AND pack_signature = ''
            ORDER BY rows_seen DESC
            LIMIT ?
            """,
            (remaining,),
        ).fetchall():
            suspicious.append(
                {
                    "reason": "fallback_without_barcode_or_pack",
                    "goodsId": "",
                    "variants_count": 1,
                    "rows_seen": int(row[0] or 0),
                    "dedupe_hash": str(row[5] or ""),
                    "names_sample": _json_loads(row[1], []),
                    "producers_sample": _json_loads(row[2], []),
                    "prices_min": row[3],
                    "prices_max": row[4],
                }
            )
    return key_type_counts, suspicious[:limit]


def _iter_json_array_std(path: Path) -> Iterable[dict[str, Any]]:
    decoder = json.JSONDecoder()
    with path.open("r", encoding="utf-8-sig") as fh:
        buffer = ""
        in_array = False
        eof = False
        while not eof:
            chunk = fh.read(1024 * 1024)
            eof = not chunk
            buffer += chunk
            while True:
                buffer = buffer.lstrip()
                if not buffer:
                    break
                if not in_array:
                    if buffer[0] == "[":
                        buffer = buffer[1:]
                        in_array = True
                    elif buffer[0] == "{":
                        raise RuntimeError("Top-level JSON object Emit payload requires ijson streaming parser")
                    else:
                        raise ValueError("JSON file must start with array or object")
                if in_array:
                    buffer = buffer.lstrip()
                    if buffer.startswith("]"):
                        return
                    if buffer.startswith(","):
                        buffer = buffer[1:].lstrip()
                    try:
                        obj, idx = decoder.raw_decode(buffer)
                    except json.JSONDecodeError:
                        if eof:
                            raise
                        break
                    if isinstance(obj, dict):
                        yield obj
                    buffer = buffer[idx:]


def iter_json_rows(path: Path) -> Iterable[dict[str, Any]]:
    first_non_ws = b""
    with path.open("rb") as probe:
        while True:
            char = probe.read(1)
            if not char:
                break
            if char.strip():
                first_non_ws = char
                break
    try:
        import ijson  # type: ignore

        with path.open("rb") as fh:
            if first_non_ws == b"[":
                for row in ijson.items(fh, "item"):
                    if isinstance(row, dict):
                        yield row
                return
            for prefix in ("items.item", "data.item", "result.item", "rows.item"):
                fh.seek(0)
                found = False
                for row in ijson.items(fh, prefix):
                    found = True
                    if isinstance(row, dict):
                        yield row
                if found:
                    return
    except ModuleNotFoundError:
        if first_non_ws == b"{":
            raise RuntimeError("Top-level JSON object Emit payload requires ijson; install backend requirements")
    yield from _iter_json_array_std(path)


def iter_ndjson_rows(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if isinstance(row, dict):
                yield row


def iter_csv_rows(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        yield from csv.DictReader(fh, dialect=dialect)


def iter_xlsx_rows(path: Path) -> Iterable[dict[str, Any]]:
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        rows = ws.iter_rows(values_only=True)
        headers = [str(x or "").strip() for x in next(rows, ())]
        for values in rows:
            yield {headers[index]: value for index, value in enumerate(values) if index < len(headers)}
    finally:
        wb.close()


def detect_format(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        return "xlsx"
    if suffix in {".csv", ".tsv"}:
        return "csv"
    if suffix in {".ndjson", ".jsonl"}:
        return "ndjson"
    with path.open("rb") as fh:
        start = fh.read(2048).lstrip()
    if start.startswith(b"["):
        return "json"
    if start.startswith(b"{"):
        lines = [line.strip() for line in start.splitlines() if line.strip()]
        if len(lines) > 1 and lines[1].startswith(b"{"):
            return "ndjson"
        return "json"
    if start[:1] in {b"\xef"}:
        return "json"
    first_line = start.splitlines()[0] if start.splitlines() else b""
    if first_line.startswith(b"{"):
        return "ndjson"
    return "csv"


def iter_source_rows(path: Path) -> Iterable[dict[str, Any]]:
    fmt = detect_format(path)
    if fmt == "xlsx":
        yield from iter_xlsx_rows(path)
    elif fmt == "csv":
        yield from iter_csv_rows(path)
    elif fmt == "ndjson":
        yield from iter_ndjson_rows(path)
    else:
        yield from iter_json_rows(path)


def _next_row_batch(source_iter: Iterator[dict[str, Any]], batch_size: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for _ in range(batch_size):
        try:
            rows.append(next(source_iter))
        except StopIteration:
            break
    return rows


def parse_normalize_stage_lightweight(
    *,
    source_path: Path,
    staging_path: Path | None = None,
    stage_db_path: Path | None = None,
    filial_id: int,
    filial_name: str,
    config: EmitConfig | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    progress_interval_seconds: float = PARSE_PROGRESS_INTERVAL_SECONDS,
) -> EmitStats:
    started = time.perf_counter()
    cfg = config or EmitConfig(min_final_rows=MIN_FINAL_ROWS)
    stage_path = stage_db_path or staging_path
    if stage_path is None:
        raise ValueError("stage_db_path is required")
    if stage_path.exists():
        stage_path.unlink()
    stats = EmitStats(
        parser_mode="lightweight",
        temp_file_path=str(source_path),
        staging_file_path=str(stage_path),
        stage_db_path=str(stage_path),
        file_size_bytes=source_path.stat().st_size,
        source_file_size_gb=round(source_path.stat().st_size / (1024 ** 3), 4),
        audit_mode="lightweight_no_dedupe",
    )
    _ensure_free_disk(Path(cfg.temp_dir), cfg.min_free_disk_gb)
    conn = open_lightweight_stage_db(stage_path)
    stats.rss_before_parse_mb = current_rss_mb()
    if stats.rss_before_parse_mb is not None:
        stats.max_rss_mb = max(float(stats.max_rss_mb or 0.0), stats.rss_before_parse_mb)
    trace_goods_id = _trace_goods_id()
    trace_raw_count = 0
    trace_stage_count = 0
    trace_prices_enabled = str(os.getenv("EMIT_TRACE_PRICES") or "").strip().casefold() in {"1", "true", "yes", "on"}
    trace_raw_prices: list[float] = []
    batch: list[tuple[Any, ...]] = []
    batch_size = max(1, int(cfg.batch_insert_size or 1))
    last_progress_at: float | None = None
    cache_info_before = _cache_info_snapshot()

    def flush_batch() -> None:
        if not batch:
            return
        stage_insert_started = time.perf_counter()
        conn.executemany(_LIGHTWEIGHT_STAGE_INSERT_SQL, batch)
        _add_elapsed(stats, "stage_upsert_elapsed", stage_insert_started)
        stats.staged_rows += len(batch)
        batch.clear()

    try:
        source_iter = iter(iter_source_rows(source_path))
        while True:
            decode_started = time.perf_counter()
            try:
                row = next(source_iter)
            except StopIteration:
                _add_elapsed(stats, "decode_elapsed", decode_started)
                break
            _add_elapsed(stats, "decode_elapsed", decode_started)
            stats.input_rows += 1
            normalize_started = time.perf_counter()
            try:
                item = normalize_emit_item_lightweight(row, filial_id=filial_id, filial_name=filial_name, stats=stats)
            except Exception:
                _increment_skip(stats, "normalization_error")
                logger.exception("[EMIT_LIGHTWEIGHT_NORMALIZE_ERROR] filial_id=%s row_index=%s", filial_id, stats.input_rows)
                continue
            _add_elapsed(stats, "normalize_elapsed", normalize_started)
            if item is None:
                if _row_has_negative_price_candidate(row):
                    stats.negative_price_rows_skipped += 1
                _increment_skip(stats, emit_skip_reason(row))
                continue
            stats.positive_price_rows += 1
            stats.normalized_rows += 1
            if not item.get("provisor_goods_id"):
                stats.rows_without_goodsId += 1
            if trace_goods_id is not None and item.get("provisor_goods_id") == trace_goods_id:
                trace_raw_count += 1
                trace_stage_count += 1
                if trace_prices_enabled:
                    trace_raw_prices.append(float(item.get("distributor_price") or 0))
            batch.append(_lightweight_stage_values(item))
            stats.max_batch_size = max(stats.max_batch_size, len(batch))
            if len(batch) >= batch_size:
                flush_batch()
                stage_commit_started = time.perf_counter()
                conn.commit()
                _add_elapsed(stats, "stage_commit_elapsed", stage_commit_started)
                _ensure_free_disk(Path(cfg.temp_dir), cfg.min_free_disk_gb)
                _raise_if_memory_exceeded(cfg, stage="parse_normalize_stage_lightweight", stats=stats)
                _update_max_rss(stats)
                now = time.perf_counter()
                interval = max(0.0, float(progress_interval_seconds))
                if progress_callback is not None and (last_progress_at is None or now - last_progress_at >= interval):
                    elapsed = max(now - started, 0.001)
                    progress = {
                        "current_stage": "parsing",
                        "parser_mode": "lightweight",
                        "filial_id": filial_id,
                        "input_rows": stats.input_rows,
                        "positive_price_rows": stats.positive_price_rows,
                        "staged_rows": stats.staged_rows,
                        "final_rows_saved": stats.staged_rows,
                        "parse_elapsed_sec": round(elapsed, 3),
                        "parse_rows_per_sec": round(float(stats.input_rows or 0) / elapsed, 3),
                        "decode_elapsed_sec": stats.decode_elapsed,
                        "normalize_elapsed_sec": stats.normalize_elapsed,
                        "stage_insert_elapsed_sec": stats.stage_upsert_elapsed,
                        "stage_commit_elapsed_sec": stats.stage_commit_elapsed,
                        "stage_db_size_mb": _stage_total_size_mb(stage_path),
                        "batch_size": batch_size,
                    }
                    logger.info("[EMIT_LIGHTWEIGHT_PARSE_PROGRESS] %s", progress)
                    progress_callback(progress)
                    last_progress_at = now
        flush_batch()
        stage_commit_started = time.perf_counter()
        conn.commit()
        _add_elapsed(stats, "stage_commit_elapsed", stage_commit_started)
        stats.final_rows_saved = int(conn.execute("SELECT COUNT(*) FROM stage_items_lightweight").fetchone()[0] or 0)
        if not (stats.positive_price_rows == stats.staged_rows == stats.final_rows_saved):
            raise RuntimeError(
                "Emit lightweight row count mismatch: "
                f"filial_id={filial_id}, "
                f"positive_price_rows={stats.positive_price_rows}, "
                f"staged_rows={stats.staged_rows}, "
                f"final_rows_saved={stats.final_rows_saved}"
            )
        if stats.final_rows_saved != stats.staged_rows:
            raise RuntimeError(f"Emit lightweight staging row count mismatch: inserted={stats.staged_rows}, counted={stats.final_rows_saved}")
        if trace_goods_id is not None:
            stats.trace = {
                "sku": _trace_sku(),
                "raw_rows_found": trace_raw_count,
                "items_saved_count": trace_stage_count,
                "trace_prices_logged": trace_prices_enabled,
            }
            if trace_prices_enabled:
                stats.trace["raw_prices"] = trace_raw_prices
        elapsed = max(time.perf_counter() - started, 0.001)
        final_progress = {
            "current_stage": "parsing",
            "parser_mode": "lightweight",
            "filial_id": filial_id,
            "input_rows": stats.input_rows,
            "positive_price_rows": stats.positive_price_rows,
            "staged_rows": stats.staged_rows,
            "final_rows_saved": stats.final_rows_saved,
            "parse_elapsed_sec": round(elapsed, 3),
            "parse_rows_per_sec": round(float(stats.input_rows or 0) / elapsed, 3),
            "decode_elapsed_sec": stats.decode_elapsed,
            "normalize_elapsed_sec": stats.normalize_elapsed,
            "stage_insert_elapsed_sec": stats.stage_upsert_elapsed,
            "stage_commit_elapsed_sec": stats.stage_commit_elapsed,
            "stage_db_size_mb": _stage_total_size_mb(stage_path),
            "batch_size": batch_size,
        }
        logger.info("[EMIT_LIGHTWEIGHT_PARSE_PROGRESS] %s", final_progress)
        if progress_callback is not None:
            progress_callback(final_progress)
    finally:
        conn.close()
    stats.stage_db_size_bytes = _stage_total_size_bytes(stage_path)
    stats.stage_db_size_mb = round(stats.stage_db_size_bytes / (1024 * 1024), 3)
    stats.stage_db_size_gb = round(stats.stage_db_size_bytes / (1024 ** 3), 4)
    stats.parse_dedupe_elapsed_sec = round(time.perf_counter() - started, 3)
    stats.rss_after_parse_mb = current_rss_mb()
    if stats.rss_after_parse_mb is not None:
        stats.max_rss_mb = max(float(stats.max_rss_mb or 0.0), stats.rss_after_parse_mb)
    _update_max_rss(stats)
    _apply_cache_info_delta(stats, cache_info_before, _cache_info_snapshot())
    if stats.final_rows_saved < cfg.min_final_rows:
        raise RuntimeError(
            f"Emit lightweight parse produced suspiciously low row count: {stats.final_rows_saved} < EMIT_MIN_FINAL_ROWS={cfg.min_final_rows}"
        )
    logger.info(
        "[EMIT_LIGHTWEIGHT_PARSE_PERFORMANCE] parser_mode=lightweight filial_id=%s input_rows=%s positive_price_rows=%s staged_rows=%s elapsed_sec=%s rows_per_sec=%s decode_elapsed_sec=%s normalize_elapsed_sec=%s stage_insert_elapsed_sec=%s stage_commit_elapsed_sec=%s stage_db_size_mb=%s batch_size=%s",
        filial_id,
        stats.input_rows,
        stats.positive_price_rows,
        stats.final_rows_saved,
        stats.parse_dedupe_elapsed_sec,
        round(float(stats.input_rows or 0) / max(stats.parse_dedupe_elapsed_sec, 0.001), 3),
        stats.decode_elapsed,
        stats.normalize_elapsed,
        stats.stage_upsert_elapsed,
        stats.stage_commit_elapsed,
        stats.stage_db_size_mb,
        batch_size,
    )
    if stats.trace:
        logger.info("[EMIT_TRACE] stage=lightweight_parse filial_id=%s trace=%s", filial_id, stats.trace)
    return stats


async def download_emit_filial(*, config: EmitConfig, filial_id: int, filial_name: str, job_callback=None) -> Path:
    temp_dir = Path(config.temp_dir)
    _ensure_free_disk(temp_dir, config.min_free_disk_gb)
    temp_path = temp_dir / f"emit_{filial_id}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex}.json"
    max_bytes = int(config.max_file_size_gb * 1024 ** 3)
    timeout = httpx.Timeout(connect=30.0, read=float(config.download_timeout_seconds), write=30.0, pool=30.0)
    token = await get_access_token(
        base_url=config.provisor_base_url,
        login=config.provisor_login,
        password=config.provisor_password,
        timeout_seconds=config.download_timeout_seconds,
    )
    started = time.perf_counter()
    downloaded = 0
    async with httpx.AsyncClient(base_url=config.provisor_base_url, timeout=timeout) as client:
        async with client.stream(
            "GET",
            "/Price/GetByFilialId",
            params={"filialId": filial_id, "_ts": int(time.time() * 1000)},
            headers={"Authorization": f"Bearer {token}", "Cache-Control": "no-cache", "Pragma": "no-cache"},
        ) as response:
            if response.status_code >= 400:
                chunks: list[bytes] = []
                remaining = 64 * 1024
                async for chunk in response.aiter_bytes(8192):
                    if remaining <= 0:
                        break
                    chunks.append(chunk[:remaining])
                    remaining -= len(chunks[-1])
                text = b"".join(chunks)
                raise RuntimeError(f"Emit filial {filial_id} download failed: HTTP {response.status_code}: {text[:500]!r}")
            content_length = int(response.headers.get("content-length") or 0)
            if content_length > max_bytes:
                raise RuntimeError(f"Emit source exceeds EMIT_MAX_FILE_SIZE_GB before download: {content_length} bytes")
            with temp_path.open("wb") as fh:
                async for chunk in response.aiter_bytes(1024 * 1024):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise RuntimeError(f"Emit source exceeds EMIT_MAX_FILE_SIZE_GB: {downloaded} bytes")
                    if _free_disk_gb(temp_dir) < config.min_free_disk_gb:
                        raise RuntimeError("Free disk fell below EMIT_MIN_FREE_DISK_GB while downloading")
                    fh.write(chunk)
                    _raise_if_memory_exceeded(config, stage="download")
                    elapsed = max(0.001, time.perf_counter() - started)
                    progress = {
                        "filial_id": filial_id,
                        "filial_name": filial_name,
                        "downloaded_bytes": downloaded,
                        "downloaded_gb": round(downloaded / (1024 ** 3), 4),
                        "elapsed_sec": round(elapsed, 2),
                        "speed_mb_sec": round((downloaded / (1024 ** 2)) / elapsed, 3),
                        "temp_file_path": str(temp_path),
                    }
                    logger.info("[EMIT_DOWNLOAD_PROGRESS] %s", progress)
                    if job_callback is not None:
                        job_callback(progress)
    return temp_path


def parse_normalize_stage(
    *,
    source_path: Path,
    staging_path: Path | None = None,
    stage_db_path: Path | None = None,
    filial_id: int,
    filial_name: str,
    config: EmitConfig | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    progress_interval_seconds: float = PARSE_PROGRESS_INTERVAL_SECONDS,
) -> EmitStats:
    started = time.perf_counter()
    cfg = config or EmitConfig(min_final_rows=MIN_FINAL_ROWS)
    stage_path = stage_db_path or staging_path
    if stage_path is None:
        raise ValueError("stage_db_path is required")
    if stage_path.exists():
        stage_path.unlink()
    stats = EmitStats(
        temp_file_path=str(source_path),
        staging_file_path=str(stage_path),
        stage_db_path=str(stage_path),
        file_size_bytes=source_path.stat().st_size,
        source_file_size_gb=round(source_path.stat().st_size / (1024 ** 3), 4),
    )
    _ensure_free_disk(Path(cfg.temp_dir), cfg.min_free_disk_gb)
    conn = open_stage_db(stage_path)
    stats.rss_before_parse_mb = current_rss_mb()
    if stats.rss_before_parse_mb is not None:
        stats.max_rss_mb = max(float(stats.max_rss_mb or 0.0), stats.rss_before_parse_mb)
    batch_count = 0
    trace_goods_id = _trace_goods_id()
    trace_raw_prices: list[float] = []
    cache_info_before = _cache_info_snapshot()
    audit_accumulator = _StageAuditAccumulator()
    fast_audit_valid = True
    seen_stage_compact_keys: set[bytes] = set()
    last_progress_at: float | None = None
    try:
        source_iter = iter(iter_source_rows(source_path))
        while True:
            decode_started = time.perf_counter()
            rows = _next_row_batch(source_iter, max(1, int(cfg.batch_insert_size or 1)))
            _add_elapsed(stats, "decode_elapsed", decode_started)
            if not rows:
                break
            stats.max_batch_size = max(stats.max_batch_size, len(rows))
            stats.input_rows += len(rows)
            normalize_started = time.perf_counter()
            items: list[dict[str, Any]] = []
            row_index = stats.input_rows - len(rows)
            for row in rows:
                row_index += 1
                try:
                    item = normalize_emit_item(row, filial_id=filial_id, filial_name=filial_name, stats=stats)
                except Exception:
                    _increment_skip(stats, "normalization_error")
                    logger.exception("[EMIT_NORMALIZE_ERROR] filial_id=%s row_index=%s", filial_id, row_index)
                    continue
                if item is None:
                    if _row_has_negative_price_candidate(row):
                        stats.negative_price_rows_skipped += 1
                    _increment_skip(stats, emit_skip_reason(row))
                    continue
                if trace_goods_id is not None and item.get("provisor_goods_id") == trace_goods_id:
                    trace_raw_prices.append(float(item.get("distributor_price") or 0))
                stats.positive_price_rows += 1
                stats.normalized_rows += 1
                if not item.get("provisor_goods_id"):
                    stats.rows_without_goodsId += 1
                if fast_audit_valid:
                    audit_accumulator.add(item)
                items += [item]
            _add_elapsed(stats, "normalize_elapsed", normalize_started)
            stage_upsert_started = time.perf_counter()
            fast_insert_used = _stage_insert_many(conn, items, stats, seen_stage_compact_keys)
            if not fast_insert_used:
                fast_audit_valid = False
            _add_elapsed(stats, "stage_upsert_elapsed", stage_upsert_started)
            stats.seen_key_count = len(seen_stage_compact_keys)
            stats.seen_key_memory_estimate_mb = _estimate_seen_key_memory_mb(seen_stage_compact_keys)
            batch_count += len(items)
            if batch_count >= cfg.batch_insert_size:
                stage_commit_started = time.perf_counter()
                conn.commit()
                _add_elapsed(stats, "stage_commit_elapsed", stage_commit_started)
                batch_count = 0
                _ensure_free_disk(Path(cfg.temp_dir), cfg.min_free_disk_gb)
                _raise_if_memory_exceeded(cfg, stage="parse_normalize_stage", stats=stats)
                _update_max_rss(stats)
                last_progress_at = _maybe_emit_parse_progress(
                    stats=stats,
                    stage_path=stage_path,
                    started=started,
                    last_progress_at=last_progress_at,
                    progress_interval_seconds=progress_interval_seconds,
                    progress_callback=progress_callback,
                )
        stage_commit_started = time.perf_counter()
        conn.commit()
        _add_elapsed(stats, "stage_commit_elapsed", stage_commit_started)
        stage_audit_started = time.perf_counter()
        if fast_audit_valid and stats.duplicate_rows_removed == 0:
            stats.final_rows_saved = stats.positive_price_rows
            stats.key_type_counts, stats.suspicious_groups = audit_accumulator.result()
            stats.audit_mode = "parse_time"
        else:
            stats.final_rows_saved = int(conn.execute("SELECT COUNT(*) FROM stage_items").fetchone()[0] or 0)
            stats.key_type_counts, stats.suspicious_groups = collect_stage_audit(conn)
            stats.audit_mode = "sqlite_fallback"
        if trace_goods_id is not None:
            stage_prices = [
                float(row[0])
                for row in conn.execute(
                    "SELECT distributor_price FROM stage_items WHERE provisor_goods_id = ? ORDER BY rowid",
                    (trace_goods_id,),
                ).fetchall()
                if row[0] is not None
            ]
            stats.trace = {
                "sku": _trace_sku(),
                "raw_rows_found": len(trace_raw_prices),
                "raw_prices": trace_raw_prices,
                "items_saved_count": len(stage_prices),
                "item_prices_in_stage": stage_prices,
            }
        _add_elapsed(stats, "stage_audit_elapsed", stage_audit_started)
        _maybe_emit_parse_progress(
            stats=stats,
            stage_path=stage_path,
            started=started,
            last_progress_at=last_progress_at,
            progress_interval_seconds=progress_interval_seconds,
            progress_callback=progress_callback,
            force=True,
        )
    finally:
        conn.close()
    stage_audit_started = time.perf_counter()
    stats.stage_db_size_bytes = _stage_total_size_bytes(stage_path)
    stats.stage_db_size_mb = round(stats.stage_db_size_bytes / (1024 * 1024), 3)
    stats.stage_db_size_gb = round(stats.stage_db_size_bytes / (1024 ** 3), 4)
    _add_elapsed(stats, "stage_audit_elapsed", stage_audit_started)
    stats.parse_dedupe_elapsed_sec = round(time.perf_counter() - started, 3)
    stats.rss_after_parse_mb = current_rss_mb()
    if stats.rss_after_parse_mb is not None:
        stats.max_rss_mb = max(float(stats.max_rss_mb or 0.0), stats.rss_after_parse_mb)
    _update_max_rss(stats)
    _apply_cache_info_delta(stats, cache_info_before, _cache_info_snapshot())
    if stats.final_rows_saved < cfg.min_final_rows:
        raise RuntimeError(
            f"Emit parse produced suspiciously low row count: {stats.final_rows_saved} < EMIT_MIN_FINAL_ROWS={cfg.min_final_rows}"
        )
    logger.info(
        "[EMIT_PARSE_DEDUPE_SUMMARY] filial_id=%s input_rows=%s unique_rows=%s duplicates_removed=%s zero_price_rows_skipped=%s skip_reasons=%s rows_without_goodsId=%s key_type_counts=%s stage_db_size_mb=%s source_file_size_gb=%s max_rss_mb=%s elapsed_sec=%s",
        filial_id,
        stats.input_rows,
        stats.final_rows_saved,
        stats.duplicate_rows_removed,
        stats.zero_price_rows_skipped,
        stats.skip_reasons,
        stats.rows_without_goodsId,
        stats.key_type_counts,
        stats.stage_db_size_mb,
        stats.source_file_size_gb,
        stats.max_rss_mb,
        stats.parse_dedupe_elapsed_sec,
    )
    logger.info(
        "[EMIT_PARSE_PERFORMANCE] filial_id=%s metrics=%s",
        filial_id,
        {
            "decode_elapsed_sec": stats.decode_elapsed,
            "normalize_elapsed_sec": stats.normalize_elapsed,
            "manufacturer_normalization_elapsed_sec": stats.manufacturer_elapsed,
            "stage_upsert_elapsed_sec": stats.stage_upsert_elapsed,
            "stage_commit_elapsed_sec": stats.stage_commit_elapsed,
            "stage_audit_elapsed_sec": stats.stage_audit_elapsed,
            "parse_dedupe_elapsed_sec": stats.parse_dedupe_elapsed_sec,
            "input_rows": stats.input_rows,
            "normalized_rows": stats.normalized_rows,
            "positive_price_rows": stats.positive_price_rows,
            "duplicate_rows_removed": stats.duplicate_rows_removed,
            "zero_price_rows_skipped": stats.zero_price_rows_skipped,
            "negative_price_rows_skipped": stats.negative_price_rows_skipped,
            "manufacturer_cache_hits": stats.manufacturer_cache_hits,
            "manufacturer_cache_misses": stats.manufacturer_cache_misses,
            "normalization_cache_hits": stats.normalization_cache_hits,
            "normalization_cache_misses": stats.normalization_cache_misses,
            "stage_db_size_bytes": stats.stage_db_size_bytes,
            "stage_db_size_mb": stats.stage_db_size_mb,
            "stage_db_size_gb": stats.stage_db_size_gb,
            "max_rss_mb": stats.max_rss_mb,
            "rss_before_parse_mb": stats.rss_before_parse_mb,
            "rss_after_parse_mb": stats.rss_after_parse_mb,
            "fast_insert_batches": stats.fast_insert_batches,
            "fallback_dedupe_batches": stats.fallback_dedupe_batches,
            "duplicate_candidates": stats.duplicate_candidates,
            "verified_duplicates": stats.verified_duplicates,
            "hash_collision_candidates": stats.hash_collision_candidates,
            "fast_path_disabled_after_duplicate": stats.fast_path_disabled_after_duplicate,
            "audit_mode": stats.audit_mode,
            "seen_key_count": stats.seen_key_count,
            "seen_key_memory_estimate_mb": stats.seen_key_memory_estimate_mb,
            "max_batch_size": stats.max_batch_size,
        },
    )
    if stats.suspicious_groups:
        logger.warning("[EMIT_DEDUPE_SUSPICIOUS_GROUPS] filial_id=%s top=%s", filial_id, stats.suspicious_groups[:20])
    if stats.trace:
        logger.info("[EMIT_TRACE] stage=parse filial_id=%s trace=%s", filial_id, stats.trace)
    return stats


def _first_price_format(db: Session) -> PriceFormat:
    row = db.execute(select(PriceFormat).order_by(PriceFormat.id.asc())).scalars().first()
    if row is not None:
        return row
    return _ensure_price_format(db, "DEFAULT")


def _price_format_for_code(db: Session, code: str | None) -> PriceFormat:
    normalized = str(code or "").strip()
    if normalized:
        row = db.execute(select(PriceFormat).where(PriceFormat.code == normalized)).scalars().first()
        if row is not None:
            return row
    return _first_price_format(db)


def _row_count_in_staging(staging_path: Path) -> int:
    return stage_row_count(staging_path)


def _empty_match_structure_fields() -> dict[str, Any]:
    return {
        "match_key": "",
        "match_type": "unmatched",
        "match_score": None,
        "matched_sku": "",
        "normalized_name": "",
        "normalized_manufacturer": "",
        "parsed_base_name": "",
        "parsed_form": "",
        "parsed_forms_json": "",
        "parsed_dosage": None,
        "parsed_dosage_volume": None,
        "parsed_quantity": None,
        "parsed_volume": None,
        "parsed_weight": None,
        "parsed_percent_strength": None,
        "parsed_concentration": None,
        "parsed_iu_dosage": None,
        "parsed_strength_signature": "",
        "parsed_dimensions_json": "",
        "parsed_critical_tokens_json": "",
    }


_ITEM_INSERT_COLUMNS = (
    "price_list_id",
    "product_id",
    "provisor_id",
    "provisor_goods_id",
    "filial_id",
    "name",
    "reg_number",
    "distributor_goods_name",
    "distributor_goods_id",
    "distributor_price",
    "stock",
    "package_count",
    "expiry_date",
    "match_key",
    "match_type",
    "match_score",
    "matched_sku",
    "raw_name",
    "raw_manufacturer",
    "normalized_name",
    "normalized_manufacturer",
    "parsed_base_name",
    "parsed_form",
    "parsed_forms_json",
    "parsed_dosage",
    "parsed_dosage_volume",
    "parsed_quantity",
    "parsed_volume",
    "parsed_weight",
    "parsed_percent_strength",
    "parsed_concentration",
    "parsed_iu_dosage",
    "parsed_strength_signature",
    "parsed_dimensions_json",
    "parsed_critical_tokens_json",
    "raw_json",
)


def _mapping_from_stage_item(item: dict[str, Any], *, price_list_id: int, filial_id: int, empty_fields: dict[str, Any]) -> dict[str, Any]:
    return {
        **empty_fields,
        "price_list_id": price_list_id,
        "product_id": None,
        "provisor_id": item.get("provisor_id"),
        "provisor_goods_id": item.get("provisor_goods_id"),
        "filial_id": item.get("filial_id") or filial_id,
        "name": item.get("name") or "",
        "reg_number": item.get("reg_number") or "",
        "distributor_goods_name": item.get("distributor_goods_name") or item.get("name") or "",
        "distributor_goods_id": item.get("distributor_goods_id") or "",
        "distributor_price": item.get("distributor_price"),
        "stock": item.get("stock"),
        "package_count": item.get("package_count"),
        "expiry_date": item.get("expiry_date") or "",
        "raw_name": item.get("raw_name") or item.get("name") or "",
        "raw_manufacturer": item.get("raw_manufacturer") or "",
        "raw_json": item.get("raw_json") or "{}",
    }


def _copy_row_from_stage_tuple(row: tuple[Any, ...], *, price_list_id: int, filial_id: int) -> tuple[Any, ...]:
    (
        provisor_id,
        provisor_goods_id,
        row_filial_id,
        name,
        reg_number,
        distributor_goods_name,
        distributor_goods_id,
        distributor_price,
        stock,
        package_count,
        expiry_date,
        raw_name,
        raw_manufacturer,
        raw_json,
    ) = row
    return (
        price_list_id,
        None,
        provisor_id,
        provisor_goods_id,
        row_filial_id or filial_id,
        name or "",
        reg_number or "",
        distributor_goods_name or name or "",
        distributor_goods_id or "",
        distributor_price,
        stock,
        package_count,
        expiry_date or "",
        "",
        "unmatched",
        None,
        "",
        raw_name or name or "",
        raw_manufacturer or "",
        "",
        "",
        "",
        "",
        "",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        raw_json or "{}",
    )


def _copy_value(value: object, null_token: str) -> object:
    return null_token if value is None else value


def _validate_postgresql_temp_emit_rows(
    cursor: Any,
    *,
    temp_table: str,
    expected_rows: int,
    copied_rows: int,
    price_list_id: int,
    stats: EmitStats,
) -> None:
    validation_started = time.perf_counter()
    if copied_rows != expected_rows:
        raise RuntimeError(f"Emit COPY row count mismatch: copied={copied_rows}, expected={expected_rows}")
    cursor.execute(
        f"""
        SELECT
            COUNT(*)::bigint AS row_count,
            COUNT(*) FILTER (WHERE price_list_id IS NULL OR price_list_id <> %s)::bigint AS bad_price_list,
            COUNT(*) FILTER (WHERE distributor_price IS NULL OR distributor_price <= 0)::bigint AS bad_price,
            COUNT(*) FILTER (WHERE COALESCE(name, '') = '')::bigint AS missing_name
        FROM {temp_table}
        """,
        (price_list_id,),
    )
    row_count, bad_price_list, bad_price, missing_name = cursor.fetchone()
    stats.temp_row_count_elapsed += round(time.perf_counter() - validation_started, 6)
    if int(row_count or 0) != expected_rows:
        raise RuntimeError(f"Emit temp row count mismatch: temp={row_count}, expected={expected_rows}")
    if int(bad_price_list or 0) or int(bad_price or 0) or int(missing_name or 0):
        raise RuntimeError(
            "Emit temp validation failed: "
            f"bad_price_list={int(bad_price_list or 0)}, "
            f"bad_price={int(bad_price or 0)}, "
            f"missing_name={int(missing_name or 0)}"
        )
    _add_elapsed(stats, "validation_post_copy_elapsed", validation_started)
    _add_elapsed(stats, "validation_elapsed", validation_started)


def _bulk_insert_items_from_stage(
    *,
    db: Session,
    staging_path: Path,
    stats: EmitStats,
    price_list_id: int,
    filial_id: int,
    batch_size: int,
    temp_dir: Path,
    min_free_disk_gb: float,
    config: EmitConfig,
) -> None:
    empty_fields = _empty_match_structure_fields()
    with closing(sqlite3.connect(str(staging_path))) as stage_conn:
        stage_conn.row_factory = sqlite3.Row
        last_rowid = 0
        while True:
            stage_read_started = time.perf_counter()
            raw_rows = _fetch_stage_row_batch(stage_conn, last_rowid=last_rowid, batch_size=batch_size)
            _add_elapsed(stats, "stage_read_elapsed", stage_read_started)
            if not raw_rows:
                break
            last_rowid = int(raw_rows[-1]["rowid"])
            rows = [{key: row[key] for key in row.keys() if key != "rowid"} for row in raw_rows]
            mapping_build_started = time.perf_counter()
            batch = [
                _mapping_from_stage_item(item, price_list_id=price_list_id, filial_id=filial_id, empty_fields=empty_fields)
                for item in rows
            ]
            _add_elapsed(stats, "mapping_build_elapsed", mapping_build_started)
            if batch:
                bulk_insert_started = time.perf_counter()
                db.bulk_insert_mappings(CompetitorPriceListItem, batch)
                _add_elapsed(stats, "bulk_insert_elapsed", bulk_insert_started)
            _ensure_free_disk(temp_dir, min_free_disk_gb)
            _raise_if_memory_exceeded(config, stage="db_replace", stats=stats)


def _copy_items_from_stage_postgresql(
    *,
    db: Session,
    staging_path: Path,
    stats: EmitStats,
    price_list_id: int,
    filial_id: int,
    batch_size: int,
    temp_dir: Path,
    min_free_disk_gb: float,
    config: EmitConfig,
) -> tuple[bool, str, str, str, int]:
    if (db.get_bind().dialect.name or "").lower() != "postgresql":
        return False, "sqlalchemy_fallback", "database_dialect_is_not_postgresql", "", 0
    connection = db.connection()
    raw_connection = getattr(connection.connection, "driver_connection", connection.connection)
    cursor = raw_connection.cursor()
    supports_copy_expert = hasattr(cursor, "copy_expert")
    supports_copy_context = hasattr(cursor, "copy")
    if not supports_copy_expert and not supports_copy_context:
        cursor.close()
        return False, "sqlalchemy_fallback", "cursor_has_no_copy_api", "", 0
    temp_table = f"tmp_emit_items_{uuid.uuid4().hex}"
    null_token = f"__APTEKA_COPY_NULL_{uuid.uuid4().hex}__"
    columns_sql = ", ".join(_ITEM_INSERT_COLUMNS)
    copy_sql = f"COPY {temp_table} ({columns_sql}) FROM STDIN"
    copy_csv_sql = f"COPY {temp_table} ({columns_sql}) FROM STDIN WITH CSV NULL '{null_token}'"
    copy_backend = "psycopg2_copy_expert" if supports_copy_expert else "psycopg3_copy"
    copied_rows = 0
    try:
        temp_create_started = time.perf_counter()
        cursor.execute(f"CREATE TEMP TABLE {temp_table} (LIKE competitor_price_list_items INCLUDING DEFAULTS) ON COMMIT DROP")
        _add_elapsed(stats, "temp_table_create_elapsed", temp_create_started)
        _add_elapsed(stats, "copy_prepare_elapsed", temp_create_started)
        sqlite_open_started = time.perf_counter()
        with closing(sqlite3.connect(str(staging_path))) as stage_conn:
            _add_elapsed(stats, "sqlite_select_open_elapsed", sqlite_open_started)
            last_rowid = 0
            if supports_copy_context and not supports_copy_expert:
                copy_started = time.perf_counter()
                with cursor.copy(copy_sql) as copy:
                    _add_elapsed(stats, "copy_transfer_elapsed", copy_started)
                    _add_elapsed(stats, "copy_prepare_elapsed", copy_started)
                    while True:
                        stage_read_started = time.perf_counter()
                        rows = _fetch_stage_copy_batch(stage_conn, last_rowid=last_rowid, batch_size=batch_size)
                        _add_elapsed(stats, "stage_read_elapsed", stage_read_started)
                        _add_elapsed(stats, "sqlite_fetch_elapsed", stage_read_started)
                        if not rows:
                            break
                        last_rowid = int(rows[-1][0])
                        rows = [tuple(row[1:]) for row in rows]
                        transform_started = time.perf_counter()
                        copy_rows = [
                            _copy_row_from_stage_tuple(row, price_list_id=price_list_id, filial_id=filial_id)
                            for row in rows
                        ]
                        _add_elapsed(stats, "row_transform_elapsed", transform_started)
                        if copy_rows:
                            transfer_started = time.perf_counter()
                            for copy_row in copy_rows:
                                copy.write_row(copy_row)
                            _add_elapsed(stats, "copy_transfer_elapsed", transfer_started)
                            _add_elapsed(stats, "copy_write_elapsed", transfer_started)
                            _add_elapsed(stats, "bulk_insert_elapsed", transfer_started)
                        copied_rows += len(copy_rows)
                        _ensure_free_disk(temp_dir, min_free_disk_gb)
                        _raise_if_memory_exceeded(config, stage="db_replace", stats=stats)
            else:
                while True:
                    stage_read_started = time.perf_counter()
                    rows = _fetch_stage_copy_batch(stage_conn, last_rowid=last_rowid, batch_size=batch_size)
                    _add_elapsed(stats, "stage_read_elapsed", stage_read_started)
                    _add_elapsed(stats, "sqlite_fetch_elapsed", stage_read_started)
                    if not rows:
                        break
                    last_rowid = int(rows[-1][0])
                    rows = [tuple(row[1:]) for row in rows]
                    transform_started = time.perf_counter()
                    copy_rows = [_copy_row_from_stage_tuple(row, price_list_id=price_list_id, filial_id=filial_id) for row in rows]
                    _add_elapsed(stats, "row_transform_elapsed", transform_started)
                    serialize_started = time.perf_counter()
                    buffer = io.StringIO()
                    writer = csv.writer(buffer, lineterminator="\n")
                    for copy_row in copy_rows:
                        writer.writerow(_copy_value(value, null_token) for value in copy_row)
                    buffer.seek(0)
                    _add_elapsed(stats, "copy_serialize_elapsed", serialize_started)
                    _add_elapsed(stats, "mapping_build_elapsed", serialize_started)
                    if buffer.tell() or rows:
                        copy_started = time.perf_counter()
                        cursor.copy_expert(copy_csv_sql, buffer)
                        _add_elapsed(stats, "copy_transfer_elapsed", copy_started)
                        _add_elapsed(stats, "copy_write_elapsed", copy_started)
                        _add_elapsed(stats, "bulk_insert_elapsed", copy_started)
                    copied_rows += len(copy_rows)
                    _ensure_free_disk(temp_dir, min_free_disk_gb)
                    _raise_if_memory_exceeded(config, stage="db_replace", stats=stats)
        stats.copy_row_count = copied_rows
        return True, copy_backend, "", temp_table, copied_rows
    finally:
        cursor.close()


def replace_emit_price_list_from_staging(
    *,
    db: Session,
    config: EmitConfig,
    filial_id: int,
    filial_name: str,
    staging_path: Path,
    stats: EmitStats,
    price_format_code: str | None = None,
) -> CompetitorPriceList:
    started = time.perf_counter()
    stats.replacement_strategy = "postgresql_temp_table_prepare_then_delete_insert"
    stats.db_replace_batch_size = int(config.batch_insert_size or 0)
    validation_started = time.perf_counter()
    final_count = int(stats.final_rows_saved or 0)
    if final_count <= 0:
        final_count = _row_count_in_staging(staging_path)
    _add_elapsed(stats, "validation_elapsed", validation_started)
    _add_elapsed(stats, "validation_pre_copy_elapsed", validation_started)
    if final_count < config.min_final_rows:
        raise RuntimeError(f"Emit staging produced suspiciously low row count: {final_count} < {config.min_final_rows}")
    source_key = f"emit:{filial_id}"
    now = datetime.utcnow()
    row = (
        db.execute(
            select(CompetitorPriceList)
            .where(CompetitorPriceList.source_type == COMPAT_SOURCE_TYPE)
            .where(CompetitorPriceList.source_key == source_key)
            .order_by(CompetitorPriceList.updated_at.desc(), CompetitorPriceList.id.desc())
        )
        .scalars()
        .first()
    )
    if row is None:
        row = CompetitorPriceList(
            price_format_id=None,
            source_type=COMPAT_SOURCE_TYPE,
            source_key=source_key,
            coefficient=1.0,
            is_selected=False,
        )
        db.add(row)
        db.flush()
    acquire_transaction_write_locks(
        db,
        source_ids=[int(row.id)],
        retry_timeout_seconds=5.0,
        retry_interval_seconds=0.2,
    )
    semantic_metadata_before = source_semantic_metadata(row)
    display_name = emit_display_name(filial_id, filial_name)
    row.price_format_id = None
    row.display_name = display_name
    row.supplier = display_name
    row.region = display_name
    row.branch_id = str(filial_id)
    row.branch_code = str(filial_id)
    row.branch_name = display_name
    row.competitor_name = display_name
    row.account_id = ""
    row.account_login = "emit"
    row.external_price_list_id = str(filial_id)
    row.sync_batch_id = now.strftime("%Y%m%d%H%M%S%f")
    row.source_updated_at = now.isoformat()
    row.last_checked_at = now
    row.last_success_at = now
    row.last_refresh_status = "success"
    row.last_refresh_message = _json_dumps(stats.to_dict())[:512]
    row.price_date = date.today()
    row.updated_at = now

    empty_match_fields = _empty_match_structure_fields()

    def incoming_noop_rows() -> Iterator[dict[str, Any]]:
        for batch in iter_stage_rows(staging_path, batch_size=config.batch_insert_size):
            for item in batch:
                yield _mapping_from_stage_item(
                    item,
                    price_list_id=int(row.id),
                    filial_id=filial_id,
                    empty_fields=empty_match_fields,
                )

    noop = validate_unchanged_source_import(
        db=db,
        source=row,
        incoming_rows=incoming_noop_rows(),
        semantic_metadata_before=semantic_metadata_before,
        require_snapshot=False,
    )
    if noop.reusable:
        stats.replacement_strategy = "verified_identical_noop"
        stats.deleted_old_row_count = 0
        stats.final_inserted_row_count = 0
        stats.final_production_row_count = final_count
        stats.final_rows_saved = final_count
        stats.db_replace_elapsed_sec = round(time.perf_counter() - started, 3)
        flush_started = time.perf_counter()
        db.flush()
        refresh_price_list_matched_item_counters(
            db=db,
            item_counts={int(row.id): final_count},
        )
        _add_elapsed(stats, "flush_elapsed", flush_started)
        commit_started = time.perf_counter()
        db.commit()
        _add_elapsed(stats, "commit_elapsed", commit_started)
        setattr(row, "_source_noop", noop)
        logger.info(
            "[EMIT_DB_REPLACE_NOOP] filial_id=%s price_list_id=%s rows=%s elapsed_sec=%s",
            filial_id,
            row.id,
            final_count,
            stats.db_replace_elapsed_sec,
        )
        return row

    used_copy, copy_backend, copy_fallback_reason, temp_table, copied_rows = _copy_items_from_stage_postgresql(
        db=db,
        staging_path=staging_path,
        stats=stats,
        price_list_id=int(row.id),
        filial_id=filial_id,
        batch_size=config.batch_insert_size,
        temp_dir=Path(config.temp_dir),
        min_free_disk_gb=config.min_free_disk_gb,
        config=config,
    )
    stats.copy_backend = copy_backend
    stats.copy_fallback_reason = copy_fallback_reason
    if not used_copy:
        stats.replacement_strategy = "sqlalchemy_delete_then_bulk_insert"
        logger.warning(
            "[EMIT_DB_REPLACE_COPY] filial_id=%s price_list_id=%s copy_backend=%s copy_fallback_reason=%s",
            filial_id,
            row.id,
            copy_backend,
            copy_fallback_reason,
        )
        delete_started = time.perf_counter()
        delete_result = db.execute(delete(CompetitorPriceListItem).where(CompetitorPriceListItem.price_list_id == row.id))
        previous_count = int(delete_result.rowcount or 0)
        stats.deleted_old_row_count = previous_count
        _add_elapsed(stats, "delete_elapsed", delete_started)
        _add_elapsed(stats, "old_rows_delete_elapsed", delete_started)
        if previous_count > 0 and final_count < int(previous_count * config.min_row_ratio):
            raise RuntimeError(
                f"Emit staging row count dropped below ratio: new={final_count}, previous={previous_count}, ratio={config.min_row_ratio}"
            )
        _bulk_insert_items_from_stage(
            db=db,
            staging_path=staging_path,
            stats=stats,
            price_list_id=int(row.id),
            filial_id=filial_id,
            batch_size=config.batch_insert_size,
            temp_dir=Path(config.temp_dir),
            min_free_disk_gb=config.min_free_disk_gb,
            config=config,
        )
        stats.final_inserted_row_count = final_count
        stats.final_production_row_count = final_count
    else:
        stats.copy_mode = copy_backend
        raw_connection = getattr(db.connection().connection, "driver_connection", db.connection().connection)
        cursor = raw_connection.cursor()
        columns_sql = ", ".join(_ITEM_INSERT_COLUMNS)
        try:
            _validate_postgresql_temp_emit_rows(
                cursor,
                temp_table=temp_table,
                expected_rows=final_count,
                copied_rows=copied_rows,
                price_list_id=int(row.id),
                stats=stats,
            )
            delete_started = time.perf_counter()
            cursor.execute("DELETE FROM competitor_price_list_items WHERE price_list_id = %s", (int(row.id),))
            previous_count = int(cursor.rowcount or 0)
            stats.deleted_old_row_count = previous_count
            _add_elapsed(stats, "delete_elapsed", delete_started)
            _add_elapsed(stats, "old_rows_delete_elapsed", delete_started)
            if previous_count > 0 and final_count < int(previous_count * config.min_row_ratio):
                raise RuntimeError(
                    f"Emit staging row count dropped below ratio: new={final_count}, previous={previous_count}, ratio={config.min_row_ratio}"
                )
            final_insert_started = time.perf_counter()
            cursor.execute(
                f"INSERT INTO competitor_price_list_items ({columns_sql}) SELECT {columns_sql} FROM {temp_table}"
            )
            inserted_rows = int(cursor.rowcount or 0)
            stats.final_inserted_row_count = inserted_rows
            stats.final_production_row_count = inserted_rows
            _add_elapsed(stats, "final_insert_elapsed", final_insert_started)
            _add_elapsed(stats, "temp_insert_elapsed", final_insert_started)
            _add_elapsed(stats, "bulk_insert_elapsed", final_insert_started)
            final_validation_started = time.perf_counter()
            if inserted_rows != final_count:
                raise RuntimeError(f"Emit final insert row count mismatch: inserted={inserted_rows}, expected={final_count}")
            _add_elapsed(stats, "final_validation_elapsed", final_validation_started)
            _add_elapsed(stats, "validation_elapsed", final_validation_started)
        finally:
            cursor.close()
    stats.final_rows_saved = final_count
    stats.db_replace_elapsed_sec = round(time.perf_counter() - started, 3)
    flush_started = time.perf_counter()
    db.flush()
    refresh_price_list_matched_item_counters(
        db=db,
        item_counts={int(row.id): int(stats.final_production_row_count or final_count)},
    )
    _add_elapsed(stats, "flush_elapsed", flush_started)
    trace_goods_id = _trace_goods_id()
    if trace_goods_id is not None:
        db_prices = [
            float(price)
            for price in db.execute(
                select(CompetitorPriceListItem.distributor_price)
                .where(CompetitorPriceListItem.price_list_id == row.id)
                .where(CompetitorPriceListItem.provisor_goods_id == trace_goods_id)
                .where(CompetitorPriceListItem.distributor_price.is_not(None))
                .order_by(CompetitorPriceListItem.id.asc())
            ).scalars().all()
            if price is not None
        ]
        trace = dict(stats.trace or {})
        trace.update(
            {
                "sku": _trace_sku(),
                "items_saved_count": len(db_prices),
                "item_prices_in_db": db_prices,
            }
        )
        stats.trace = trace
        logger.info("[EMIT_TRACE] stage=db_replace filial_id=%s price_list_id=%s trace=%s", filial_id, row.id, trace)
    capture_and_publish_legacy_source_version(
        db=db,
        competitor_price_list_id=int(row.id),
        source_metadata={"importer": "emit_compatibility", "filialId": filial_id},
        batch_size=max(1000, int(config.batch_insert_size)),
    )
    commit_started = time.perf_counter()
    db.commit()
    _add_elapsed(stats, "commit_elapsed", commit_started)
    logger.info(
        "[EMIT_DB_REPLACE_SUMMARY] filial_id=%s previous_rows=%s final_rows_saved=%s elapsed_sec=%s "
        "copy_backend=%s copy_fallback_reason=%s timings=%s",
        filial_id,
        previous_count,
        stats.final_rows_saved,
        stats.db_replace_elapsed_sec,
        stats.copy_backend,
        stats.copy_fallback_reason,
        {
            "validation_elapsed": stats.validation_elapsed,
            "previous_count_elapsed": stats.previous_count_elapsed,
            "delete_elapsed": stats.delete_elapsed,
            "temp_table_create_elapsed": stats.temp_table_create_elapsed,
            "stage_read_elapsed": stats.stage_read_elapsed,
            "row_transform_elapsed": stats.row_transform_elapsed,
            "copy_serialize_elapsed": stats.copy_serialize_elapsed,
            "copy_transfer_elapsed": stats.copy_transfer_elapsed,
            "final_insert_elapsed": stats.final_insert_elapsed,
            "validation_pre_copy_elapsed": stats.validation_pre_copy_elapsed,
            "validation_post_copy_elapsed": stats.validation_post_copy_elapsed,
            "sqlite_select_open_elapsed": stats.sqlite_select_open_elapsed,
            "sqlite_fetch_elapsed": stats.sqlite_fetch_elapsed,
            "copy_prepare_elapsed": stats.copy_prepare_elapsed,
            "copy_write_elapsed": stats.copy_write_elapsed,
            "temp_row_count_elapsed": stats.temp_row_count_elapsed,
            "old_rows_delete_elapsed": stats.old_rows_delete_elapsed,
            "final_validation_elapsed": stats.final_validation_elapsed,
            "copy_row_count": stats.copy_row_count,
            "final_inserted_row_count": stats.final_inserted_row_count,
            "deleted_old_row_count": stats.deleted_old_row_count,
            "final_production_row_count": stats.final_production_row_count,
            "replacement_strategy": stats.replacement_strategy,
            "copy_mode": stats.copy_mode,
            "db_replace_batch_size": stats.db_replace_batch_size,
            "flush_elapsed": stats.flush_elapsed,
            "commit_elapsed": stats.commit_elapsed,
        },
    )
    return row


def _create_emit_job(
    db: Session,
    *,
    mode: str,
    filial_ids: list[int],
    requested_by: str,
    owner_token: str,
    price_format_code: str | None = None,
) -> RefreshJob:
    now = datetime.utcnow()
    job = RefreshJob(
        source_type=SOURCE_TYPE,
        mode=mode,
        status="pending",
        started_at=now,
        heartbeat_at=now,
        requested_by=requested_by,
        total_plk=len(filial_ids),
        message="Emit refresh queued.",
        metadata_json=_json_dumps(
            {
                "owner_token": owner_token,
                "filial_ids": filial_ids,
                "price_format_code": price_format_code or "",
                **_emit_worker_identity(),
                "worker_started_at": now.isoformat(),
            }
        ),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _emit_stale_timeout_seconds(config: EmitConfig | None = None) -> int:
    if config is not None:
        return max(1, int(config.stale_timeout_seconds or DEFAULT_STALE_TIMEOUT_SECONDS))
    raw = os.getenv("EMIT_STALE_JOB_TIMEOUT_SECONDS", os.getenv("EMIT_REFRESH_STALE_TIMEOUT_SECONDS", ""))
    if raw is not None:
        try:
            return max(1, int(raw))
        except Exception:
            return DEFAULT_STALE_TIMEOUT_SECONDS
    return DEFAULT_STALE_TIMEOUT_SECONDS


def _collect_emit_temp_paths(metadata: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("temp_file_path", "staging_file_path", "stage_db_path"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    for item in metadata.get("filials") or []:
        if not isinstance(item, dict):
            continue
        for key in ("temp_file_path", "staging_file_path", "stage_db_path"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                paths.append(value.strip())
    return list(dict.fromkeys(paths))


def cleanup_stale_emit_temp_files(config: EmitConfig, metadata: dict[str, Any]) -> dict[str, Any]:
    temp_dir = Path(config.temp_dir).resolve()
    deleted = 0
    failed: list[str] = []
    for raw_path in _collect_emit_temp_paths(metadata):
        try:
            path = Path(raw_path).resolve()
            if path != temp_dir and temp_dir not in path.parents:
                continue
            candidates = [path]
            if path.suffix == ".sqlite":
                candidates.extend([Path(str(path) + "-wal"), Path(str(path) + "-shm")])
            for candidate in candidates:
                if not candidate.exists():
                    continue
                if not candidate.name.startswith("emit_"):
                    continue
                candidate.unlink()
                deleted += 1
        except Exception:
            failed.append(raw_path)
            logger.exception("[EMIT_STALE_RECOVERY] action=temp_cleanup_failed path=%s", raw_path)
    logger.info("[EMIT_STALE_RECOVERY] action=temp_cleanup files_deleted=%s files_failed=%s", deleted, len(failed))
    return {"files_deleted": deleted, "files_failed": failed}


def mark_stale_emit_jobs(db: Session, *, config: EmitConfig | None = None, now: datetime | None = None) -> list[RefreshJob]:
    now = now or db_now(db)
    timeout_seconds = _emit_stale_timeout_seconds(config)
    stale_before = now - timedelta(seconds=timeout_seconds)
    rows = (
        db.execute(
            select(RefreshJob)
            .where(RefreshJob.source_type == SOURCE_TYPE)
            .where(RefreshJob.status.in_(ACTIVE_STATUSES))
            .where(RefreshJob.heartbeat_at < stale_before)
            .order_by(RefreshJob.started_at.asc().nullsfirst(), RefreshJob.id.asc())
        )
        .scalars()
        .all()
    )
    recovered: list[RefreshJob] = []
    for row in rows:
        metadata = _json_loads(row.metadata_json, {})
        if not isinstance(metadata, dict):
            metadata = {}
        token = str(metadata.get("owner_token") or "")
        old_metadata_json = row.metadata_json
        old_heartbeat = row.heartbeat_at
        age_seconds = int((now - old_heartbeat).total_seconds()) if old_heartbeat else timeout_seconds
        logger.warning(
            "[EMIT_STALE_RECOVERY] job_id=%s action=detected last_heartbeat=%s age_seconds=%s",
            row.id,
            old_heartbeat.isoformat() if old_heartbeat else "",
            age_seconds,
        )
        metadata.update(
            {
                "stale_reason": "stale_timeout",
                "recovered_at": now.isoformat(),
                "stale_age_seconds": age_seconds,
                "locks_released": [],
            }
        )
        hook = _emit_stale_recovery_before_mark_hook
        if callable(hook):
            hook(row.id)
        result = db.execute(
            update(RefreshJob)
            .where(RefreshJob.id == row.id)
            .where(RefreshJob.source_type == SOURCE_TYPE)
            .where(RefreshJob.status.in_(ACTIVE_STATUSES))
            .where(RefreshJob.heartbeat_at == old_heartbeat)
            .where(RefreshJob.metadata_json == old_metadata_json)
            .values(
                finished_at=now,
                heartbeat_at=now,
                status="interrupted",
                message=f"Emit refresh interrupted: no heartbeat for {age_seconds} seconds.",
                error_message=f"Emit refresh interrupted by stale recovery: no heartbeat for {age_seconds} seconds.",
                metadata_json=_json_dumps(metadata),
            )
        )
        if int(result.rowcount or 0) != 1:
            db.rollback()
            logger.info("[EMIT_STALE_RECOVERY] job_id=%s action=skip reason=race_recheck_failed", row.id)
            continue
        db.commit()
        cleanup_summary = cleanup_stale_emit_temp_files(config or EmitConfig(), metadata)
        metadata["temp_cleanup"] = cleanup_summary
        locks_released: list[str] = []
        if token:
            if release_lock(db, name=LOCK_NAME, owner_token=token):
                locks_released.append(LOCK_NAME)
            if release_global_refresh_lock(db, owner_token=token):
                locks_released.append("competitor_refresh_global")
        metadata["locks_released"] = locks_released
        db.execute(
            update(RefreshJob)
            .where(RefreshJob.id == row.id)
            .where(RefreshJob.status == "interrupted")
            .values(metadata_json=_json_dumps(metadata))
        )
        db.commit()
        db.refresh(row)
        logger.warning("[EMIT_STALE_RECOVERY] job_id=%s action=marked_stale locks_released=%s", row.id, locks_released)
        recovered.append(row)
    return recovered


def active_emit_job(db: Session, *, config: EmitConfig | None = None) -> RefreshJob | None:
    mark_stale_emit_jobs(db, config=config)
    release_orphaned_emit_locks(db)
    return (
        db.execute(
            select(RefreshJob)
            .where(RefreshJob.source_type == SOURCE_TYPE)
            .where(RefreshJob.status.in_(ACTIVE_STATUSES))
            .order_by(RefreshJob.started_at.desc().nullslast(), RefreshJob.id.desc())
        )
        .scalars()
        .first()
    )


def release_orphaned_emit_locks(db: Session) -> list[str]:
    active = (
        db.execute(
            select(RefreshJob.id)
            .where(RefreshJob.source_type == SOURCE_TYPE)
            .where(RefreshJob.status.in_(ACTIVE_STATUSES))
            .limit(1)
        )
        .scalars()
        .first()
    )
    if active is not None:
        return []

    latest = (
        db.execute(
            select(RefreshJob)
            .where(RefreshJob.source_type == SOURCE_TYPE)
            .order_by(RefreshJob.id.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    latest_meta = _json_loads(latest.metadata_json, {}) if latest is not None else {}
    latest_token = str(latest_meta.get("owner_token") or "") if isinstance(latest_meta, dict) else ""
    latest_is_terminal = bool(latest is not None and latest.status in TERMINAL_STATUSES)
    released: list[str] = []

    for lock_name in (LOCK_NAME, GLOBAL_REFRESH_LOCK_NAME):
        lock = db.get(RefreshLock, lock_name)
        if lock is None:
            continue
        token_matches_terminal_job = latest_is_terminal and latest_token and lock.owner_token == latest_token
        if token_matches_terminal_job:
            db.delete(lock)
            db.commit()
            released.append(lock_name)
            logger.warning(
                "[EMIT_LOCK_RECOVERY] action=released_orphaned_lock lock=%s latest_job_id=%s latest_status=%s",
                lock_name,
                getattr(latest, "id", None),
                getattr(latest, "status", ""),
            )
    return released


def latest_emit_job(db: Session, *, config: EmitConfig | None = None) -> RefreshJob | None:
    active = active_emit_job(db, config=config)
    if active is not None:
        return active
    return (
        db.execute(select(RefreshJob).where(RefreshJob.source_type == SOURCE_TYPE).order_by(RefreshJob.id.desc()))
        .scalars()
        .first()
    )


def emit_job_to_dict(job: RefreshJob | None, *, config: EmitConfig | None = None) -> dict[str, Any]:
    base = refresh_job_to_status(job)
    if job is None:
        base["source_type"] = SOURCE_TYPE
        base["is_stale"] = False
        base["stale_timeout_seconds"] = _emit_stale_timeout_seconds(config)
        return base
    try:
        now = db_now(object_session(job)) if object_session(job) is not None else datetime.utcnow()
    except Exception:
        now = datetime.utcnow()
    timeout_seconds = _emit_stale_timeout_seconds(config)
    heartbeat = job.heartbeat_at
    stale_age = int((now - heartbeat).total_seconds()) if heartbeat else 0
    is_stale = bool(job.status in ACTIVE_STATUSES and heartbeat is not None and stale_age > timeout_seconds)
    base.update(
        {
            "is_stale": is_stale,
            "stale_age_seconds": stale_age if is_stale or job.status == "interrupted" else 0,
            "stale_timeout_seconds": timeout_seconds,
            "last_heartbeat": heartbeat.isoformat() if heartbeat else None,
        }
    )
    meta = _json_loads(job.metadata_json, {})
    if isinstance(meta, dict):
        base.update(
            {
                "filial_id": meta.get("filial_id"),
                "filial_name": meta.get("filial_name"),
                "current_stage": meta.get("current_stage") or job.status,
                "current_filial_progress": meta.get("current_filial_progress", {}),
                "completed_filial_ids": meta.get("completed_filial_ids", meta.get("refreshed_filials", [])),
                "failed_filial_ids": meta.get("failed_filial_ids", []),
                "downloaded_bytes": meta.get("downloaded_bytes", 0),
                "file_size_bytes": meta.get("file_size_bytes", 0),
                "input_rows": meta.get("input_rows", 0),
                "final_rows_saved": meta.get("final_rows_saved", 0),
                "duplicates_removed": meta.get("duplicate_rows_removed", 0),
                "temp_file_path": meta.get("temp_file_path", ""),
                "stale_reason": meta.get("stale_reason", ""),
                "recovered_at": meta.get("recovered_at", ""),
                "stale_age_seconds": meta.get("stale_age_seconds", base.get("stale_age_seconds", 0)),
                "locks_released": meta.get("locks_released", []),
                "temp_cleanup": meta.get("temp_cleanup", {}),
                "worker_owner_id": meta.get("worker_owner_id", ""),
                "worker_pid": meta.get("worker_pid"),
                "container_instance_id": meta.get("instance_id", ""),
                "rss_memory_mb": meta.get("rss_memory_mb"),
                "temp_disk_bytes": meta.get("temp_disk_bytes", 0),
                "temp_disk_files": meta.get("temp_disk_files", 0),
                "restart_interruption_reason": meta.get("stale_reason", "") if job.status == "interrupted" else "",
                "metadata": {k: v for k, v in meta.items() if k != "owner_token"},
            }
        )
    return base


def list_emit_jobs(db: Session, *, limit: int = 50, config: EmitConfig | None = None) -> list[dict[str, Any]]:
    mark_stale_emit_jobs(db, config=config)
    rows = (
        db.execute(select(RefreshJob).where(RefreshJob.source_type == SOURCE_TYPE).order_by(RefreshJob.id.desc()).limit(limit))
        .scalars()
        .all()
    )
    return [emit_job_to_dict(row, config=config) | {"id": row.id} for row in rows]


def _match_historical_emit_sources(candidates, historical):
    matches = {}
    unresolved = set()
    for scope, key, branch, competitor, _ in historical:
        identity = (scope, key, branch, competitor)
        if identity in matches:
            continue
        matching = []
        aliases = emit_display_aliases_from_source_key(key)
        for candidate in candidates:
            current_branch = candidate["branch_name"]
            current_competitor = candidate["competitor_name"]
            if scope == KAZAKHSTAN_SCOPE:
                if (branch == KAZAKHSTAN_REGION and key == f"emit:kazakhstan:{competitor}"
                        and current_competitor == competitor):
                    matching.append(candidate["price_list_id"])
            elif (not key or candidate["source_key"] == key) and (
                (branch == current_branch or {branch, current_branch} <= aliases)
                and (competitor == current_competitor or {competitor, current_competitor} <= aliases)
            ):
                matching.append(candidate["price_list_id"])
        if scope == KAZAKHSTAN_SCOPE and branch == KAZAKHSTAN_REGION and key == f"emit:kazakhstan:{competitor}":
            alias_candidates = []
            for candidate in candidates:
                source_key = candidate["source_key"]
                filial = emit_filial_id_from_source_key(source_key)
                current = candidate["competitor_name"]
                aliases = emit_display_aliases_from_source_key(source_key)
                if (not filial or candidate["filial_id"] != filial or competitor == current
                        or not {competitor, current} <= aliases):
                    continue
                # Require the historical regional output to link the same exact
                # source key and list ID, independently of the national label.
                regional_ids = {
                    old_id for old_scope, old_key, old_branch, old_competitor, old_id in historical
                    if old_scope == REGIONAL_SCOPE and old_key == source_key
                    and old_competitor in aliases
                    and (old_branch == candidate["branch_name"] or {old_branch, candidate["branch_name"]} <= aliases)
                }
                if regional_ids == {candidate["price_list_id"]}:
                    alias_candidates.append(candidate)
            if alias_candidates:
                alias = alias_candidates[0]
                if (matching or len(alias_candidates) != 1 or sum(
                    candidate["competitor_name"] == alias["competitor_name"] for candidate in candidates
                ) != 1):
                    unresolved.add(f"ambiguous {scope}/{key}/{branch}/{competitor}")
                    continue
                matching = [alias["price_list_id"]]
        if not matching or (scope == REGIONAL_SCOPE and len(matching) != 1):
            unresolved.add(f"{scope}/{key}/{branch}/{competitor}")
            continue
        matches[identity] = matching
    if unresolved:
        raise RuntimeError("Cannot preserve canonical Emit sources: " + "; ".join(sorted(unresolved)))
    return matches


def _canonical_emit_publication_sources(
    db: Session, canonical_id: int, format_ids: list[int], refreshed_ids: list[int],
    *, historical_outputs: dict | None = None,
) -> list[int]:
    candidates = [
        row for row in _selected_source_rows(db=db, price_format_id=canonical_id, require_assignment=False)
        if emit_filial_id_from_source_key(row["source_key"])
    ]
    by_id = {row["price_list_id"]: row for row in candidates}
    required = set(refreshed_ids)
    proof = db.get(EmitAggregateProvenance, canonical_id, populate_existing=True)
    if proof is not None:
        required.update(int(entry[0]) for entry in json.loads(proof.source_scope))

    for format_id in format_ids:
        required.update(group.price_list_id for group in assigned_emit_percentile_groups(
            db=db, target_price_format_id=format_id,
        ))

    row = CompetitorPricePercentile
    historical = db.execute(select(
        row.percentile_scope, row.source_key, row.branch_name, row.competitor_name, row.competitor_price_list_id,
    ).where(row.price_format_id == canonical_id, row.value > 0,
            row.percentile_scope.in_((REGIONAL_SCOPE, KAZAKHSTAN_SCOPE))).distinct()).all()
    for identity, matching in _match_historical_emit_sources(candidates, historical).items():
        required.update(matching)
        if historical_outputs is None:
            continue
        scope = identity[0]
        if scope == KAZAKHSTAN_SCOPE:
            competitor = by_id[matching[0]]["competitor_name"]
            historical_outputs[identity] = (scope, f"emit:kazakhstan:{competitor}", KAZAKHSTAN_REGION, competitor)
        else:
            source = by_id[matching[0]]
            historical_outputs[identity] = (scope, source["source_key"], source["branch_name"], source["competitor_name"])

    if not required or not required.issubset(by_id):
        raise RuntimeError(f"Missing or ineligible canonical Emit lists: {sorted(required - by_id.keys())}")
    available = _emit_live_source_scope(db, sorted(required))
    if {row["price_list_id"] for row in available} != required:
        raise RuntimeError("Canonical Emit scope contains stale or inactive lists")
    return sorted(required)


def _recalculate_percentiles_for_emit_rows(
    db: Session,
    *,
    price_list_ids: list[int],
    price_format_code: str | None = None,
    scope_to_price_list_ids: bool = False,
) -> dict[str, Any]:
    rebuild_started = time.perf_counter()
    ids = [int(item) for item in price_list_ids if int(item) > 0]
    requested_format = str(price_format_code or "").strip()
    requested_pf: PriceFormat | None = None
    warnings: list[dict[str, Any]] = []

    if requested_format:
        requested_pf = db.execute(select(PriceFormat).where(PriceFormat.code == requested_format)).scalars().first()
        if requested_pf is None:
            warning = {
                "code": "emit_format_not_found",
                "message": f"Emit refresh completed but requested PriceFormat was not found: {requested_format}",
                "requested_format_code": requested_format,
                "price_list_ids": ids,
            }
            logger.warning(
                "[EMIT_FORMAT_CONTEXT] requested_format_code=%s price_list_ids=%s warning=%s",
                requested_format,
                ids,
                warning["message"],
            )
            return {"summaries": {}, "warnings": [warning], "assigned_price_format_ids": []}
    price_lists = {
        int(row.id): row
        for row in db.execute(select(CompetitorPriceList).where(CompetitorPriceList.id.in_(ids))).scalars().all()
    } if ids else {}

    all_price_format_ids = [int(item) for item in db.execute(select(PriceFormat.id).order_by(PriceFormat.id.asc())).scalars().all()]
    for price_list_id in ids:
        price_list = price_lists.get(price_list_id)
        filial_id = getattr(price_list, "branch_id", "") or getattr(price_list, "external_price_list_id", "") or ""
        logger.info(
            "[EMIT_FORMAT_CONTEXT] filial_id=%s requested_format_code=%s price_list_id=%s "
            "canonical_price_format_id=%s all_price_format_ids=%s",
            filial_id or "unknown",
            requested_format or "null",
            price_list_id,
            global_emit_percentile_storage_price_format_id(),
            all_price_format_ids,
        )

    scoped_ids = sorted(set(ids))
    canonical_id = global_emit_percentile_storage_price_format_id()
    acquire_transaction_write_locks(
        db,
        price_format_ids=[*all_price_format_ids, canonical_id],
        retry_timeout_seconds=5.0,
        retry_interval_seconds=0.2,
    )
    required = _canonical_emit_publication_sources(db, canonical_id, all_price_format_ids, scoped_ids)
    publication_ids = required
    if not scope_to_price_list_ids:
        # Format-context callers already request the full eligible catalog.
        publication_ids = sorted(row["price_list_id"] for row in _selected_source_rows(
            db=db, price_format_id=canonical_id, require_assignment=False,
        ) if emit_filial_id_from_source_key(row["source_key"]))
        if not set(required).issubset(publication_ids):
            raise RuntimeError("Canonical Emit catalog omits required lists")
    acquire_transaction_write_locks(db, source_ids=publication_ids, retry_timeout_seconds=5.0)
    if _canonical_emit_publication_sources(db, canonical_id, all_price_format_ids, scoped_ids) != required:
        raise RuntimeError("Canonical Emit scope changed while acquiring locks")
    result = recalculate_emit_percentiles_globally(
        db=db,
        source_price_list_ids=publication_ids,
    )
    proof = db.get(EmitAggregateProvenance, canonical_id)
    sources = _emit_live_source_scope(db, publication_ids)
    if (proof is None or {row[0] for row in json.loads(proof.source_scope)} != set(publication_ids)
            or not _emit_aggregate_is_current(db, canonical_id, sources)):
        raise RuntimeError("Canonical Emit publication did not verify for its full source scope")
    row = CompetitorPricePercentile
    positive = set(db.execute(select(
        row.competitor_price_list_id, row.source_key, row.branch_name, row.competitor_name,
    ).where(row.price_format_id == canonical_id, row.percentile_scope == REGIONAL_SCOPE,
            row.competitor_price_list_id.in_(publication_ids), row.value > 0).distinct()).all())
    missing = sorted(source_id for source_id, *identity in json.loads(proof.source_scope)
                     if (source_id, *identity) not in positive)
    if missing:
        raise RuntimeError(f"Canonical Emit lists lack positive eligible output: {missing}")
    summaries = dict(result.get("summaries") or {})
    target_format_ids = list(all_price_format_ids)
    if "target_price_format_ids" in result:
        target_format_ids = [int(item) for item in result.get("target_price_format_ids") or []]
    for price_list_id in ids:
        price_list = price_lists.get(price_list_id)
        filial_id = getattr(price_list, "branch_id", "") or getattr(price_list, "external_price_list_id", "") or ""
        logger.info(
            "[EMIT_FORMAT_CONTEXT] filial_id=%s requested_format_code=%s price_list_id=%s "
            "canonical_price_format_id=%s all_price_format_ids=%s authorized_price_format_ids=%s",
            filial_id or "unknown",
            requested_format or "null",
            price_list_id,
            global_emit_percentile_storage_price_format_id(),
            all_price_format_ids,
            target_format_ids,
        )
    mark_percentile_preparation_ready_for_catalog(
        db=db,
        price_format_ids=target_format_ids,
        reason="emit_refresh_completed",
    )
    commit_started = time.perf_counter()
    db.commit()
    commit_elapsed = round(time.perf_counter() - commit_started, 3)
    result.update({
        "summaries": summaries,
        "warnings": warnings + list(result.get("warnings") or []),
        "assigned_price_format_ids": target_format_ids,
        "assignment_propagation": {},
        "percentile_rebuild_scope": "emit_global_catalog",
        "percentile_source_key": sorted(
            {
                str(canonical_competitor_source_key(price_lists[price_list_id]) or "")
                for price_list_id in scoped_ids
                if price_list_id in price_lists
            }
        ),
        "competitor_price_list_id": scoped_ids[0] if len(scoped_ids) == 1 else None,
        "competitor_price_list_ids": scoped_ids,
        "canonical_publication_price_list_ids": publication_ids,
        "percentile_commit_elapsed": commit_elapsed,
        "percentile_total_elapsed": round(time.perf_counter() - rebuild_started, 3),
    })
    return result


def update_emit_job(db: Session, job: RefreshJob, *, status: str, message: str, metadata: dict[str, Any] | None = None) -> None:
    token = job_owner_token(job)
    db.expire(job)
    if job.status not in ACTIVE_STATUSES:
        return
    if token:
        if not renew_global_refresh_lock(db, owner_token=token):
            return
        if not renew_lock(db, name=LOCK_NAME, owner_token=token, lease=REFRESH_LOCK_LEASE):
            return
    existing = _json_loads(job.metadata_json, {})
    if not isinstance(existing, dict):
        existing = {}
    existing.update(metadata or {})
    if token:
        existing["owner_token"] = token
    job.status = status
    job.message = message[:512]
    job.heartbeat_at = datetime.utcnow()
    job.metadata_json = _json_dumps(existing)
    db.commit()


def _emit_heartbeat_once(
    *,
    session_factory: sessionmaker,
    job_id: int,
    owner_token: str,
    config: EmitConfig,
    message: str,
) -> bool:
    try:
        with session_factory() as db:
            job = db.get(RefreshJob, job_id)
            if job is None or job.source_type != SOURCE_TYPE or job.status not in ACTIVE_STATUSES:
                return False
            if job_owner_token(job) != owner_token:
                return False
            if not renew_global_refresh_lock(db, owner_token=owner_token):
                logger.error("[EMIT_HEARTBEAT] job_id=%s action=failed lock=competitor_refresh_global", job_id)
                return False
            if not renew_lock(db, name=LOCK_NAME, owner_token=owner_token, lease=REFRESH_LOCK_LEASE):
                logger.error("[EMIT_HEARTBEAT] job_id=%s action=failed lock=%s", job_id, LOCK_NAME)
                return False
            metadata = _json_loads(job.metadata_json, {})
            if not isinstance(metadata, dict):
                metadata = {}
            metadata.update(
                {
                    **_emit_worker_identity(),
                    "rss_memory_mb": current_rss_mb(),
                    "heartbeat_interval_seconds": int(config.heartbeat_interval_seconds),
                    **_temp_disk_usage(config),
                }
            )
            metadata.setdefault("owner_token", owner_token)
            job.heartbeat_at = datetime.utcnow()
            if message:
                job.message = message[:512]
            job.metadata_json = _json_dumps(metadata)
            db.commit()
            logger.debug("[EMIT_HEARTBEAT] job_id=%s action=beat status=%s", job_id, job.status)
            return True
    except Exception:
        logger.exception("[EMIT_HEARTBEAT] job_id=%s action=exception", job_id)
        return False


def _start_emit_heartbeat_thread(
    *,
    session_factory: sessionmaker,
    job_id: int,
    owner_token: str,
    config: EmitConfig,
) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()

    def beat() -> None:
        while not stop_event.wait(max(1, int(config.heartbeat_interval_seconds))):
            if not _emit_heartbeat_once(
                session_factory=session_factory,
                job_id=job_id,
                owner_token=owner_token,
                config=config,
                message="Emit refresh is running.",
            ):
                logger.warning("[EMIT_HEARTBEAT] job_id=%s action=stopped reason=beat_failed", job_id)
                return

    thread = threading.Thread(target=beat, name=f"emit-heartbeat-{job_id}", daemon=True)
    thread.start()
    return stop_event, thread


class EmitWorker:
    def __init__(self, *, session_factory: sessionmaker, config: EmitConfig):
        self.session_factory = session_factory
        self.config = config

    def create_job(
        self,
        *,
        mode: str,
        filial_ids: list[int],
        requested_by: str = "manual",
        price_format_code: str | None = None,
    ) -> tuple[RefreshJob | None, RefreshJob | None, str | None]:
        filial_ids = list(dict.fromkeys(int(x) for x in filial_ids if int(x) > 0))
        with self.session_factory() as db:
            blocker = active_emit_job(db, config=self.config)
            if blocker is not None:
                return None, blocker, None
            owner_token = new_owner_token()
            if not try_acquire_global_refresh_lock(
                db,
                owner_token=owner_token,
                source=SOURCE_TYPE,
                requested_by=requested_by,
            ):
                release_orphaned_emit_locks(db)
                blocker = active_emit_job(db, config=self.config)
                return None, blocker, None
            if not try_acquire_lock(
                db,
                name=LOCK_NAME,
                lock_type="refresh",
                owner_token=owner_token,
                lease=REFRESH_LOCK_LEASE,
                metadata={"requested_by": requested_by},
            ):
                release_global_refresh_lock(db, owner_token=owner_token)
                release_orphaned_emit_locks(db)
                blocker = active_emit_job(db, config=self.config)
                return None, blocker, None
            try:
                job = _create_emit_job(
                    db,
                    mode=mode,
                    filial_ids=filial_ids,
                    requested_by=requested_by,
                    owner_token=owner_token,
                    price_format_code=price_format_code,
                )
                return job, None, owner_token
            except Exception:
                release_lock(db, name=LOCK_NAME, owner_token=owner_token)
                release_global_refresh_lock(db, owner_token=owner_token)
                raise

    async def run_job(self, job_id: int, *, owner_token: str | None = None) -> None:
        total_started = time.perf_counter()
        heartbeat_stop: threading.Event | None = None
        heartbeat_thread: threading.Thread | None = None
        with self.session_factory() as db:
            job = db.get(RefreshJob, job_id)
            if job is None:
                return
            token = owner_token or job_owner_token(job)
            metadata = _json_loads(job.metadata_json, {})
            filial_ids = [int(x) for x in (metadata.get("filial_ids") or self.config.filial_ids)]
            job_mode = str(job.mode or "")
            job.status = "running"
            job.started_at = job.started_at or datetime.utcnow()
            job.heartbeat_at = datetime.utcnow()
            job.total_plk = len(filial_ids)
            job.message = "Emit refresh started."
            if token:
                metadata.update({**_emit_worker_identity(), "rss_memory_mb": current_rss_mb()})
                metadata["owner_token"] = token
                job.metadata_json = _json_dumps(metadata)
            db.commit()
        if token:
            heartbeat_stop, heartbeat_thread = _start_emit_heartbeat_thread(
                session_factory=self.session_factory,
                job_id=job_id,
                owner_token=token,
                config=self.config,
            )
        logger.info("[EMIT_REFRESH] job_id=%s requested_filials=%s", job_id, filial_ids)
        logger.info("[EMIT_STAGE] event=emit_job_started job_id=%s filial_ids=%s", job_id, filial_ids)
        logger.info(
            "[EMIT_PERCENTILE_INVENTORY] stage=refresh_start job_id=%s inventory=%s",
            job_id,
            _json_dumps(emit_refresh_inventory(config=self.config, mode=job_mode, filial_ids=filial_ids)),
        )
        status = "success"
        error = ""
        aggregate = {"success": 0, "failed": 0, "filials": []}
        try:
            cleanup_temp(self.config)
            sem = asyncio.Semaphore(max(1, self.config.max_concurrent_filials))
            for filial_id in filial_ids:
                async with sem:
                    result = await self.refresh_filial(job_id=job_id, filial_id=filial_id, owner_token=token)
                    aggregate["filials"].append(result)
                    if result.get("ok"):
                        aggregate["success"] += 1
                    else:
                        aggregate["failed"] += 1
                    with self.session_factory() as progress_db:
                        progress_job = progress_db.get(RefreshJob, job_id)
                        if progress_job is not None and progress_job.status in ACTIVE_STATUSES:
                            progress_job.processed_plk = len(aggregate["filials"])
                            progress_job.success_count = int(aggregate["success"])
                            progress_job.failed_count = int(aggregate["failed"])
                            progress_job.skipped_count = len(
                                [row for row in aggregate["filials"] if isinstance(row, dict) and row.get("skipped")]
                            )
                            progress_meta = _json_loads(progress_job.metadata_json, {})
                            if not isinstance(progress_meta, dict):
                                progress_meta = {}
                            completed = [
                                int(row.get("filial_id") or 0)
                                for row in aggregate["filials"]
                                if isinstance(row, dict) and row.get("ok") and int(row.get("filial_id") or 0) > 0
                            ]
                            failed_filials = [
                                int(row.get("filial_id") or 0)
                                for row in aggregate["filials"]
                                if isinstance(row, dict) and not row.get("ok") and int(row.get("filial_id") or 0) > 0
                            ]
                            progress_meta.update(
                                {
                                    "filials": aggregate["filials"],
                                    "completed_filial_ids": completed,
                                    "failed_filial_ids": failed_filials,
                                    "filial_id": result.get("filial_id"),
                                    "current_stage": "filial_saved" if result.get("ok") else "filial_failed",
                                    "rss_memory_mb": current_rss_mb(),
                                    **_temp_disk_usage(self.config),
                                }
                            )
                            progress_job.metadata_json = _json_dumps(progress_meta)
                            progress_job.heartbeat_at = datetime.utcnow()
                            progress_job.message = (
                                f"Saved Emit filial {result.get('filial_id')}"
                                if result.get("ok")
                                else f"Emit filial {result.get('filial_id')} failed"
                            )
                            progress_db.commit()
                    logger.info(
                        "[EMIT_REFRESH] job_id=%s filial_id=%s ok=%s duration_sec=%s price_list_id=%s",
                        job_id,
                        result.get("filial_id"),
                        bool(result.get("ok")),
                        result.get("duration_sec"),
                        result.get("price_list_id"),
                    )
            if aggregate["failed"]:
                status = "error" if not aggregate["success"] else "partial_success"
        except asyncio.CancelledError as exc:
            logger.warning("[EMIT_STAGE] event=emit_job_interrupted job_id=%s reason=cancelled", job_id)
            status = "interrupted"
            error = "Emit refresh task was cancelled."
        except Exception as exc:
            logger.exception("Emit refresh job failed: job_id=%s", job_id)
            status = "error"
            error = str(exc)
        finally:
            with self.session_factory() as db:
                job = db.get(RefreshJob, job_id)
                if job is not None:
                    metadata = _json_loads(job.metadata_json, {})
                    price_format_code = str((metadata or {}).get("price_format_code") or "").strip()
                    refreshed_price_list_ids = [
                        int(row.get("price_list_id") or 0)
                        for row in aggregate.get("filials", [])
                        if isinstance(row, dict) and int(row.get("price_list_id") or 0) > 0
                    ]
                    percentile_rebuild = {}
                    if status in {"success", "partial_success"} and refreshed_price_list_ids:
                        percentile_started = time.perf_counter()
                        logger.info(
                            "[EMIT_STAGE] event=emit_percentile_rebuild_started job_id=%s price_list_ids=%s price_format_code=%s",
                            job_id,
                            refreshed_price_list_ids,
                            price_format_code or "",
                        )
                        try:
                            update_emit_job(
                                db,
                                job,
                                status="running",
                                message="emit_percentile_rebuild_started",
                                metadata={
                                    "current_stage": "emit_percentile_rebuild_started",
                                    "percentile_price_list_ids": refreshed_price_list_ids,
                                },
                            )
                            percentile_rebuild = _recalculate_percentiles_for_emit_rows(
                                db,
                                price_list_ids=refreshed_price_list_ids,
                                price_format_code=price_format_code,
                                scope_to_price_list_ids=not bool(price_format_code),
                            )
                            percentile_rebuild["percentile_total_elapsed"] = round(time.perf_counter() - percentile_started, 3)
                            logger.info(
                                "[EMIT_STAGE] event=emit_percentile_rebuild_completed job_id=%s price_list_ids=%s elapsed_sec=%s summary=%s",
                                job_id,
                                refreshed_price_list_ids,
                                percentile_rebuild["percentile_total_elapsed"],
                                _json_dumps(percentile_rebuild),
                            )
                        except Exception as exc:
                            db.rollback()
                            status = "error"
                            error = str(exc)
                            percentile_rebuild = {
                                "status": "failed",
                                "error": error,
                                "percentile_total_elapsed": round(time.perf_counter() - percentile_started, 3),
                            }
                            logger.exception(
                                "[EMIT_STAGE] event=emit_percentile_rebuild_failed job_id=%s price_list_ids=%s elapsed_sec=%s",
                                job_id,
                                refreshed_price_list_ids,
                                percentile_rebuild["percentile_total_elapsed"],
                            )
                            job = db.get(RefreshJob, job_id)
                        aggregate["percentile_rebuild"] = percentile_rebuild
                    if job is not None:
                        aggregate["requested_filials"] = filial_ids
                        aggregate["refreshed_filials"] = [
                            int(row.get("filial_id") or 0)
                            for row in aggregate.get("filials", [])
                            if isinstance(row, dict) and row.get("ok") and int(row.get("filial_id") or 0) > 0
                        ]
                        aggregate["duration_sec"] = round(time.perf_counter() - total_started, 3)
                        aggregate["percentile_rebuild_formats"] = sorted((percentile_rebuild.get("summaries") or {}).keys())
                        aggregate["refresh_inventory"] = emit_refresh_inventory(
                            config=self.config,
                            mode=str(job.mode or ""),
                            filial_ids=filial_ids,
                            aggregate=aggregate,
                        )
                        aggregate["refresh_inventory"]["rebuilt_price_format_ids"] = percentile_rebuild.get("assigned_price_format_ids", [])
                        aggregate["refresh_inventory"]["rebuilt_formats"] = aggregate["percentile_rebuild_formats"]
                        logger.info(
                            "[EMIT_REFRESH] job_id=%s requested_filials=%s refreshed_filials=%s success_count=%s "
                            "failed_count=%s percentile_rebuild_formats=%s filial_durations=%s total_duration_sec=%s",
                            job_id,
                            aggregate["requested_filials"],
                            aggregate["refreshed_filials"],
                            aggregate["success"],
                            aggregate["failed"],
                            aggregate["percentile_rebuild_formats"],
                            {
                                int(row.get("filial_id") or 0): row.get("duration_sec")
                                for row in aggregate.get("filials", [])
                                if isinstance(row, dict) and int(row.get("filial_id") or 0) > 0
                            },
                            aggregate["duration_sec"],
                        )
                        logger.info(
                            "[EMIT_PERCENTILE_INVENTORY] stage=refresh_complete job_id=%s inventory=%s",
                            job_id,
                            _json_dumps(aggregate["refresh_inventory"]),
                        )
                        logger.info(
                            "[EMIT_STAGE] event=%s job_id=%s status=%s duration_sec=%s",
                            "emit_job_completed" if status in {"success", "partial_success"} else "emit_job_failed",
                            job_id,
                            status,
                            aggregate["duration_sec"],
                        )
                        finish_job(
                            db,
                            job,
                            status=status,
                            message=f"Emit refresh completed: success={aggregate['success']}, failed={aggregate['failed']}."
                            if status in {"success", "partial_success"}
                            else "Emit refresh failed.",
                            error=error,
                            metadata=aggregate,
                            owner_token=token,
                            allowed_statuses=set(ACTIVE_STATUSES),
                            release_refresh=False,
                        )
                        if token:
                            release_lock(db, name=LOCK_NAME, owner_token=token)
                            release_global_refresh_lock(db, owner_token=token)
            if heartbeat_stop is not None:
                heartbeat_stop.set()
            if heartbeat_thread is not None:
                heartbeat_thread.join(timeout=5)

    async def refresh_filial(self, *, job_id: int, filial_id: int, owner_token: str | None = None) -> dict[str, Any]:
        filial_started = time.perf_counter()
        filial_name = emit_display_name(filial_id)
        temp_path: Path | None = None
        staging_path: Path | None = None
        stats = EmitStats()
        try:
            with self.session_factory() as db:
                job = db.get(RefreshJob, job_id)
                if job is not None:
                    update_emit_job(db, job, status="downloading", message=f"Downloading Emit filial {filial_id}", metadata={"filial_id": filial_id, "filial_name": filial_name})

            def _download_progress(progress: dict[str, Any]) -> None:
                with self.session_factory() as progress_db:
                    progress_job = progress_db.get(RefreshJob, job_id)
                    if progress_job is not None:
                        update_emit_job(progress_db, progress_job, status="downloading", message=f"Downloading Emit filial {filial_id}", metadata=progress)

            download_started = time.perf_counter()
            logger.info("[EMIT_STAGE] event=emit_download_started job_id=%s filial_id=%s", job_id, filial_id)
            temp_path = await download_emit_filial(config=self.config, filial_id=filial_id, filial_name=filial_name, job_callback=_download_progress)
            download_elapsed = round(time.perf_counter() - download_started, 3)
            download_size_bytes = temp_path.stat().st_size
            logger.info(
                "[EMIT_STAGE] event=emit_download_completed job_id=%s filial_id=%s download_elapsed_sec=%s download_size_bytes=%s download_size_mb=%s download_size_gb=%s",
                job_id,
                filial_id,
                download_elapsed,
                download_size_bytes,
                round(download_size_bytes / (1024 * 1024), 3),
                round(download_size_bytes / (1024 ** 3), 4),
            )
            staging_dir = Path(self.config.temp_dir)
            staging_path = staging_dir / f"emit_stage_{job_id}_{filial_id}_{uuid.uuid4().hex}.sqlite"
            with self.session_factory() as db:
                job = db.get(RefreshJob, job_id)
                if job is not None:
                    update_emit_job(
                        db,
                        job,
                        status="parsing",
                        message=f"Parsing Emit filial {filial_id}",
                        metadata={
                            "temp_file_path": str(temp_path),
                            "staging_file_path": str(staging_path),
                            "stage_db_path": str(staging_path),
                            "file_size_bytes": download_size_bytes,
                        },
                    )
            parse_started = time.perf_counter()
            logger.info("[EMIT_STAGE] event=emit_parse_started job_id=%s filial_id=%s stage_db_path=%s", job_id, filial_id, staging_path)

            def _parse_progress(progress: dict[str, Any]) -> None:
                logger.info(
                    "[EMIT_PARSE_PROGRESS] job_id=%s filial_id=%s parsed_rows=%s staged_rows_estimate=%s duplicates_removed=%s elapsed_sec=%s rows_per_sec=%s stage_db_mb=%s rss_mb=%s",
                    job_id,
                    filial_id,
                    progress.get("parsed_rows"),
                    progress.get("staged_rows_estimate"),
                    progress.get("duplicate_rows_removed"),
                    progress.get("parse_elapsed_sec"),
                    progress.get("parse_rows_per_sec"),
                    progress.get("stage_db_size_mb"),
                    progress.get("rss_mb"),
                )
                try:
                    with self.session_factory() as progress_db:
                        progress_job = progress_db.get(RefreshJob, job_id)
                        if progress_job is not None:
                            update_emit_job(
                                progress_db,
                                progress_job,
                                status="parsing",
                                message=f"Parsing Emit filial {filial_id}: {progress.get('parsed_rows', 0)} rows",
                                metadata=progress,
                            )
                except Exception:
                    logger.exception("[EMIT_PARSE_PROGRESS_ERROR] job_id=%s filial_id=%s", job_id, filial_id)

            parser_mode = "lightweight" if emit_lightweight_parser_enabled() else "legacy"
            logger.info("[EMIT_STAGE] event=emit_parser_selected job_id=%s filial_id=%s parser_mode=%s", job_id, filial_id, parser_mode)
            if parser_mode == "lightweight":
                stats = parse_normalize_stage_lightweight(
                    source_path=temp_path,
                    stage_db_path=staging_path,
                    filial_id=filial_id,
                    filial_name=filial_name,
                    config=self.config,
                    progress_callback=_parse_progress,
                )
            else:
                stats = parse_normalize_stage(
                    source_path=temp_path,
                    stage_db_path=staging_path,
                    filial_id=filial_id,
                    filial_name=filial_name,
                    config=self.config,
                    progress_callback=_parse_progress,
                )
            logger.info(
                "[EMIT_STAGE] event=emit_parse_completed job_id=%s filial_id=%s elapsed_sec=%s input_rows=%s final_rows=%s duplicates_removed=%s",
                job_id,
                filial_id,
                round(time.perf_counter() - parse_started, 3),
                stats.input_rows,
                stats.final_rows_saved,
                stats.duplicate_rows_removed,
            )
            stats.downloaded_bytes = download_size_bytes
            stats.download_size_bytes = stats.downloaded_bytes
            stats.download_size_mb = round(stats.download_size_bytes / (1024 * 1024), 3)
            stats.download_size_gb = round(stats.download_size_bytes / (1024 ** 3), 4)
            stats.download_elapsed_sec = download_elapsed
            with self.session_factory() as db:
                job = db.get(RefreshJob, job_id)
                if job is not None:
                    update_emit_job(db, job, status="saving", message=f"Saving Emit filial {filial_id}", metadata=stats.to_dict())
                db_replace_started = time.perf_counter()
                logger.info("[EMIT_STAGE] event=emit_db_replace_started job_id=%s filial_id=%s", job_id, filial_id)
                price_list = replace_emit_price_list_from_staging(
                    db=db,
                    config=self.config,
                    filial_id=filial_id,
                    filial_name=filial_name,
                    staging_path=staging_path,
                    stats=stats,
                    price_format_code=str((job.metadata_json and _json_loads(job.metadata_json, {}).get("price_format_code")) or ""),
                )
                price_list_id = int(price_list.id)
                logger.info(
                    "[EMIT_STAGE] event=emit_db_replace_completed job_id=%s filial_id=%s price_list_id=%s elapsed_sec=%s final_rows=%s",
                    job_id,
                    filial_id,
                    price_list_id,
                    round(time.perf_counter() - db_replace_started, 3),
                    stats.final_rows_saved,
                )
                logger.info("%s", _emit_performance_summary(stats))
                job = db.get(RefreshJob, job_id)
                if job is not None:
                    job.processed_plk = int(job.processed_plk or 0) + 1
                    job.success_count = int(job.success_count or 0) + 1
                    update_emit_job(db, job, status="running", message=f"Saved Emit filial {filial_id}", metadata=stats.to_dict())
            if self.config.delete_temp_after_success and temp_path.exists():
                temp_path.unlink()
            _delete_stage_files(staging_path)
            stats.cleanup_elapsed_sec = 0.0
            return {
                "ok": True,
                "filial_id": filial_id,
                "price_list_id": price_list_id,
                "duration_sec": round(time.perf_counter() - filial_started, 3),
                **stats.to_dict(),
            }
        except Exception as exc:
            logger.exception("Emit filial refresh failed: filial_id=%s", filial_id)
            with self.session_factory() as db:
                job = db.get(RefreshJob, job_id)
                if job is not None:
                    job.processed_plk = int(job.processed_plk or 0) + 1
                    job.failed_count = int(job.failed_count or 0) + 1
                    update_emit_job(db, job, status="running", message=f"Emit filial {filial_id} failed", metadata={"filial_id": filial_id, "error": str(exc), **stats.to_dict()})
            max_bytes = int(self.config.max_file_size_gb * 1024 ** 3)
            if temp_path is not None and temp_path.exists() and temp_path.stat().st_size > max_bytes:
                temp_path.unlink()
            _delete_stage_files(staging_path)
            return {
                "ok": False,
                "filial_id": filial_id,
                "error": str(exc),
                "duration_sec": round(time.perf_counter() - filial_started, 3),
                **stats.to_dict(),
            }


def cleanup_temp(config: EmitConfig) -> int:
    temp_dir = Path(config.temp_dir)
    if not temp_dir.exists():
        return 0
    cutoff = datetime.utcnow() - timedelta(hours=config.cleanup_temp_hours)
    deleted = 0
    for path in temp_dir.iterdir():
        if not path.name.startswith("emit_") and path.suffix not in {".sqlite", ".json", ".jsonl"}:
            continue
        try:
            if datetime.utcfromtimestamp(path.stat().st_mtime) < cutoff:
                path.unlink()
                deleted += 1
        except Exception:
            logger.exception("Failed to cleanup Emit temp file: %s", path)
    return deleted


def configured_filial_ids_for_mode(config: EmitConfig, *, mode: str, filial_ids: list[int] | None) -> list[int]:
    normalized_mode = str(mode or "selected").strip().lower()
    if normalized_mode == "all":
        return list(config.filial_ids)
    ids = [int(x) for x in (filial_ids or []) if int(x) > 0]
    return list(dict.fromkeys(ids))


def emit_refresh_inventory(
    *,
    config: EmitConfig,
    mode: str,
    filial_ids: list[int],
    aggregate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    configured = list(dict.fromkeys(int(x) for x in config.filial_ids if int(x) > 0))
    raw_candidates = [int(x) for x in filial_ids if int(x) > 0]
    unique_filials = list(dict.fromkeys(raw_candidates))
    duplicate_filials = len(raw_candidates) - len(unique_filials)
    source_keys = [f"emit:{filial_id}" for filial_id in unique_filials]
    selected_mode_excluded = [filial_id for filial_id in configured if filial_id not in set(unique_filials)]
    filials = list((aggregate or {}).get("filials") or [])
    started = len(filials)
    succeeded = [int(row.get("filial_id") or 0) for row in filials if isinstance(row, dict) and row.get("ok")]
    failed = [int(row.get("filial_id") or 0) for row in filials if isinstance(row, dict) and not row.get("ok")]
    timed_out = [
        int(row.get("filial_id") or 0)
        for row in filials
        if isinstance(row, dict) and "timeout" in str(row.get("error") or "").casefold()
    ]
    skipped = [filial_id for filial_id in unique_filials if filial_id not in {int(row.get("filial_id") or 0) for row in filials if isinstance(row, dict)}]
    return {
        "mode": str(mode or ""),
        "business_rule": "all_configured_emit_filials" if str(mode or "").strip().lower() == "all" else "explicit_requested_emit_filials_only",
        "raw_candidates": len(raw_candidates),
        "raw_candidate_filial_ids": raw_candidates,
        "unique_plks": len(source_keys),
        "unique_source_keys": source_keys,
        "duplicates": duplicate_filials,
        "queued": len(unique_filials),
        "started": started,
        "succeeded": len([item for item in succeeded if item > 0]),
        "succeeded_filial_ids": [item for item in succeeded if item > 0],
        "failed": len([item for item in failed if item > 0]),
        "failed_filial_ids": [item for item in failed if item > 0],
        "timed_out": len([item for item in timed_out if item > 0]),
        "timed_out_filial_ids": [item for item in timed_out if item > 0],
        "skipped": len(skipped),
        "skipped_filial_ids": skipped,
        "selected_mode_excluded": len(selected_mode_excluded) if str(mode or "").strip().lower() != "all" else 0,
        "selected_mode_excluded_filial_ids": selected_mode_excluded if str(mode or "").strip().lower() != "all" else [],
    }
