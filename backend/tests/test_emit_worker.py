from __future__ import annotations

import asyncio
import csv
import hashlib
import inspect
import io
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.db import Base
from backend.app.models import (
    CompetitorPrice,
    CompetitorPriceList,
    CompetitorPriceListItem,
    CompetitorPricePercentile,
    CompetitorPricePercentileSourceSummary,
    PriceFormat,
    PriceFormatCompetitorAssignment,
    PriceSourceAccount,
    Product,
    RefreshJob,
)
from backend.scripts import backfill_emit_display_names
from backend.app.services.emit_worker import (
    EmitConfig,
    EmitStats,
    EmitWorker,
    active_emit_job,
    cleanup_temp,
    deduplicate_emit_items,
    download_emit_filial,
    emit_refresh_inventory,
    iter_stage_rows,
    is_emit_plk,
    mark_stale_emit_jobs,
    normalize_emit_item,
    open_stage_db,
    parse_normalize_stage,
    replace_emit_price_list_from_staging,
    stage_row_count,
    normalize_name_without_price_noise,
    _canonical_stage_logical_key,
    _copy_value,
    _emit_heartbeat_once,
    _PRICE_NOISE_RE,
    _PRICE_TAIL_RE,
    _recalculate_percentiles_for_emit_rows,
    _stage_logical_key,
    _stage_storage_key,
)
from backend.app.services import emit_worker as emit_worker_module
from backend.app.services.competitor_assignments import (
    propagate_emit_assignments_to_new_price_format,
    propagate_emit_assignments_to_price_formats,
)
from backend.app.services.competitor_source_config import emit_display_name
from backend.app.services.competitors.percentiles.read_models import list_percentile_product_rows, list_percentile_sources
from backend.app.services.competitor_read_models import live_emit_percentile_source_summary_rows
from backend.app.services.emit_percentile_resolver import (
    global_emit_percentile_storage_price_format_id,
    load_global_emit_percentile_rows,
)
from backend.app.services import provisor_auto_refresh as refresh_svc
from backend.app.services.price_sources import UnifiedPriceItem, UnifiedPriceList


EMIT_1106_DISPLAY = "Эмити Интернешнл Актау"


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session()


def test_emit_display_name_known_mapping_and_unknown_fallback():
    assert emit_display_name(1106) == EMIT_1106_DISPLAY
    assert emit_display_name("1106", "Emit International 1106") == EMIT_1106_DISPLAY
    assert emit_display_name(9999, "Custom Emit") == "Custom Emit"
    assert emit_display_name(9999) == "Emit International 9999"


def test_backfill_emit_display_names_updates_existing_rows(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(backfill_emit_display_names, "engine", engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    pf = PriceFormat(code="FMT", name="Format")
    product = Product(code="SKU", name="Item")
    db.add_all([pf, product])
    db.commit()

    price_list = CompetitorPriceList(
        source_type="provisor",
        source_key="emit:1106",
        display_name="Emit 1106",
        supplier="Emit International 1106",
        region="1106",
        branch_id="1106",
        branch_name="1106",
        competitor_name="Emit International",
        external_price_list_id="1106",
    )
    db.add(price_list)
    db.commit()
    db.add_all(
        [
            CompetitorPrice(
                price_format_id=pf.id,
                product_id=None,
                source_name="percentile:1:regional:emit:1106:Emit International 1106:Emit International 1106:p10",
                supplier="Emit International 1106 - P10",
            ),
            CompetitorPricePercentile(
                price_format_id=pf.id,
                product_id=product.id,
                competitor_price_list_id=price_list.id,
                source_type="emit",
                source_key="emit:1106",
                branch_name="Emit 1106",
                competitor_name="Emit International",
                percentile_scope="regional",
                percentile=10,
                value=10,
                source_count=1,
            ),
            CompetitorPricePercentileSourceSummary(
                price_format_id=pf.id,
                source_type="emit",
                source_key="emit:1106",
                competitor_price_list_id=price_list.id,
                branch_name="Emit 1106",
                competitor_name="Emit International",
                percentile_scope="regional",
                percentile=10,
                sku_count=1,
                source_count=1,
            ),
        ]
    )
    db.commit()

    dry_run = backfill_emit_display_names.run(apply=False)
    assert dry_run["total"] >= 4
    applied = backfill_emit_display_names.run(apply=True)
    second = backfill_emit_display_names.run(apply=True)
    db.expire_all()

    assert applied["total"] >= 4
    assert second["total"] == 0
    assert price_list.source_key == "emit:1106"
    assert price_list.branch_id == "1106"
    assert price_list.external_price_list_id == "1106"
    assert price_list.display_name == EMIT_1106_DISPLAY
    assert price_list.supplier == EMIT_1106_DISPLAY
    assert price_list.region == EMIT_1106_DISPLAY
    assert price_list.branch_name == EMIT_1106_DISPLAY
    assert price_list.competitor_name == EMIT_1106_DISPLAY
    percentile_row = db.execute(select(CompetitorPricePercentile)).scalars().one()
    summary_row = db.execute(select(CompetitorPricePercentileSourceSummary)).scalars().one()
    assert percentile_row.branch_name == EMIT_1106_DISPLAY
    assert percentile_row.competitor_name == EMIT_1106_DISPLAY
    assert summary_row.branch_name == EMIT_1106_DISPLAY
    assert summary_row.competitor_name == EMIT_1106_DISPLAY
    config_row = db.execute(select(CompetitorPrice).where(CompetitorPrice.product_id.is_(None))).scalars().one()
    assert config_row.source_name == f"percentile:1:regional:emit:1106:{EMIT_1106_DISPLAY}:{EMIT_1106_DISPLAY}:p10"


def _session_factory_static():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed_format(db):
    pf = PriceFormat(code="FMT", name="Format")
    db.add(pf)
    db.commit()
    return pf


def test_emit_detection_by_name_and_configured_filial_ids():
    config = EmitConfig(filial_ids=[1106, 8371])

    assert is_emit_plk(filial_id=1106, name="Any", config=config)
    assert is_emit_plk(filial_id=999, name="Emit International Almaty", config=config)
    assert is_emit_plk(filial_id=999, name="Amity International", config=config)
    assert is_emit_plk(filial_id=999, name="Эмити Алматы", config=config)
    assert is_emit_plk(filial_id=999, name="Р­РјРёС‚Рё РРЅС‚РµСЂРЅРµС€РЅР»", config=config)
    assert not is_emit_plk(filial_id=999, name="Regular Provisor", config=config)


def test_normal_provisor_refresh_skips_emit_ids_and_keeps_old_data(monkeypatch):
    import backend.app.main as main

    db = _session()
    pf = _seed_format(db)
    account = PriceSourceAccount(id=3, source_type="provisor", login="login", encrypted_password="x")
    existing = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="3:1106",
        display_name="Old Emit",
        account_id="3",
        external_price_list_id="1106",
    )
    db.add_all([account, existing])
    db.flush()
    db.add(CompetitorPriceListItem(price_list_id=existing.id, name="Old Item", distributor_price=10))
    db.commit()

    class Adapter:
        source = "provisor"

        def __init__(self):
            self.fetched_item_ids = []

        async def fetch_price_lists(self, account):
            return [
                UnifiedPriceList(
                    source="provisor",
                    account_id=str(account.id),
                    account_login=account.login,
                    price_list_id="1106",
                    price_list_name="Emit International Almaty",
                    distributor_name="Emit International Almaty",
                )
            ]

        async def fetch_price_list_items(self, account, price_list):
            self.fetched_item_ids.append(str(price_list.price_list_id))
            return [
                UnifiedPriceItem(
                    source="provisor",
                    account_id=str(account.id),
                    price_list_id="1106",
                    price_list_name="Emit",
                    distributor_name="Emit",
                    product_name="New Item",
                    manufacturer="",
                    registration_number="",
                    distributor_product_name="New Item",
                    distributor_product_id="NEW",
                    distributor_price=Decimal("1"),
                    stock=None,
                    pack_quantity=None,
                    expiry_date=None,
                    raw={"goodsId": 1},
                )
            ]

    adapter = Adapter()
    monkeypatch.setattr(main, "adapter_for_source", lambda source: adapter)
    monkeypatch.setattr(main, "credentials_from_row", lambda row: SimpleNamespace(id=row.id, source_type=row.source_type, login=row.login, password="", config={}))

    result = asyncio.run(
        main._run_refresh_price_lists_logic(
            format_code="FMT",
            payload={"source": "provisor", "accountId": 3, "provisorFilialIds": [1106], "forceRefresh": True},
            db=db,
        )
    )

    assert adapter.fetched_item_ids == []
    assert result["progress"]["skipped_heavy"] == 1
    item = db.execute(select(CompetitorPriceListItem).where(CompetitorPriceListItem.price_list_id == existing.id)).scalar_one()
    assert item.name == "Old Item"


def test_streaming_parser_preserves_multiple_prices_per_goods_id(tmp_path):
    source = tmp_path / "emit.json"
    staging = tmp_path / "stage.sqlite"
    source.write_text(
        json.dumps(
            [
                {"id": 1, "goodsId": 10, "distributorGoodsName": "A", "distributorProducer": "P", "goodsPrice": 12},
                {"id": 2, "goodsId": 10, "distributorGoodsName": "A full", "distributorProducer": "P", "goodsPrice": 9},
                {"id": 3, "goodsId": None, "distributorGoodsName": "B", "distributorProducer": "P", "goodsPrice": 5},
                {"id": 4, "goodsId": 11, "distributorGoodsName": "Zero", "goodsPrice": 0},
            ]
        ),
        encoding="utf-8",
    )

    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=staging,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )
    rows = [row for batch in iter_stage_rows(staging, batch_size=10) for row in batch]

    assert stats.input_rows == 4
    assert stats.zero_price_rows_skipped == 1
    assert stats.duplicate_rows_removed == 0
    assert stats.rows_without_goodsId == 1
    assert len(rows) == 3
    assert [row["distributor_price"] for row in rows if row["provisor_goods_id"] == 10] == [12.0, 9.0]


def test_parse_100k_synthetic_duplicates_bounded_memory(tmp_path):
    source = tmp_path / "emit_100k.ndjson"
    stage = tmp_path / "emit_stage.sqlite"
    with source.open("w", encoding="utf-8") as fh:
        for index in range(100_000):
            goods_id = index % 1000
            price = 1000 - (index % 100)
            fh.write(
                json.dumps(
                    {
                        "id": index,
                        "goodsId": goods_id,
                        "distributorGoodsName": f"Item {goods_id}",
                        "distributorProducer": "P",
                        "goodsPrice": price,
                    }
                )
                + "\n"
            )

    started = time.perf_counter()
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=100, batch_insert_size=1000),
    )

    assert stats.input_rows == 100_000
    assert stats.final_rows_saved == 100_000
    assert stats.duplicate_rows_removed == 0
    assert stats.stage_db_size_mb > 0
    assert time.perf_counter() - started < 60


def test_parse_normalize_stage_does_not_accumulate_normalized_list():
    source = inspect.getsource(parse_normalize_stage)

    assert "normalized: list" not in source
    assert ".append(item)" not in source
    assert "deduplicate_emit_items(" not in source


def test_price_noise_regex_uses_valid_cyrillic_and_tenge_sign():
    assert "тг" in _PRICE_NOISE_RE.pattern
    assert "тенге" in _PRICE_NOISE_RE.pattern
    assert "₸" in _PRICE_NOISE_RE.pattern
    assert "цена" in _PRICE_TAIL_RE.pattern
    assert "С‚Рі" not in _PRICE_NOISE_RE.pattern
    assert "С†РµРЅР°" not in _PRICE_TAIL_RE.pattern


def test_normalize_name_without_price_noise_removes_price_tail():
    assert normalize_name_without_price_noise("Аспирин 1000 тг цена старая") == "аспирин"
    assert normalize_name_without_price_noise("Аспирин 1000 тенге") == "аспирин"
    assert normalize_name_without_price_noise("Аспирин 1000 ₸") == "аспирин"


def test_copy_csv_serialization_preserves_special_strings_and_null_marker():
    null_token = "__APTEKA_COPY_NULL_test__"
    values = [
        _copy_value(None, null_token),
        _copy_value("\\N", null_token),
        _copy_value("name, with comma", null_token),
        _copy_value('name "quoted"', null_token),
        _copy_value("name\nwith newline", null_token),
    ]
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerow(values)
    parsed = next(csv.reader(io.StringIO(buffer.getvalue())))

    assert parsed == [
        null_token,
        "\\N",
        "name, with comma",
        'name "quoted"',
        "name\nwith newline",
    ]


def test_postgresql_copy_path_supports_psycopg3_cursor_copy(monkeypatch, tmp_path):
    import backend.app.services.emit_worker as emit_worker

    writes = []
    executed = []

    class FakeCopy:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def write(self, data):
            writes.append(data)

        def write_row(self, row):
            writes.append(row)

    class FakeCursor:
        def execute(self, sql):
            executed.append(sql)

        def copy(self, sql):
            executed.append(sql)
            return FakeCopy()

        def close(self):
            pass

    class FakeDriverConnection:
        def cursor(self):
            return FakeCursor()

    class FakeConnectionProxy:
        driver_connection = FakeDriverConnection()

    class FakeConnection:
        connection = FakeConnectionProxy()

    class FakeDialect:
        name = "postgresql"

    class FakeBind:
        dialect = FakeDialect()

    class FakeDb:
        def get_bind(self):
            return FakeBind()

        def connection(self):
            return FakeConnection()

    stage = tmp_path / "stage.sqlite"
    conn = emit_worker.open_stage_db(stage)
    try:
        emit_worker._stage_insert_many(
            conn,
            [
                {
                    "provisor_id": 1,
                    "provisor_goods_id": 10,
                    "filial_id": 1106,
                    "name": "A",
                    "distributor_goods_name": "A",
                    "distributor_goods_id": "SKU",
                    "distributor_price": 12.5,
                    "raw_name": "A",
                    "raw_manufacturer": "P",
                    "raw_json": '{"id":1}',
                }
            ],
            EmitStats(),
        )
        conn.commit()
    finally:
        conn.close()

    used, backend, reason, temp_table, copied_rows = emit_worker._copy_items_from_stage_postgresql(
        db=FakeDb(),
        staging_path=stage,
        stats=EmitStats(),
        price_list_id=5,
        filial_id=1106,
        batch_size=100,
        temp_dir=tmp_path,
        min_free_disk_gb=0,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0),
    )

    assert used is True
    assert backend == "psycopg3_copy"
    assert reason == ""
    assert temp_table.startswith("tmp_emit_items_")
    assert copied_rows == 1
    assert any(str(sql).startswith("COPY tmp_emit_items_") for sql in executed)
    assert writes and "SKU" in writes[0]
    emit_worker._delete_stage_files(stage)
    assert not stage.exists()


def test_copy_path_reports_sqlalchemy_fallback_for_non_postgresql(tmp_path):
    class FakeDialect:
        name = "sqlite"

    class FakeBind:
        dialect = FakeDialect()

    class FakeDb:
        def get_bind(self):
            return FakeBind()

    used, backend, reason, temp_table, copied_rows = __import__(
        "backend.app.services.emit_worker",
        fromlist=["_copy_items_from_stage_postgresql"],
    )._copy_items_from_stage_postgresql(
        db=FakeDb(),
        staging_path=tmp_path / "stage.sqlite",
        stats=EmitStats(),
        price_list_id=5,
        filial_id=1106,
        batch_size=100,
        temp_dir=tmp_path,
        min_free_disk_gb=0,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0),
    )

    assert used is False
    assert backend == "sqlalchemy_fallback"
    assert reason == "database_dialect_is_not_postgresql"
    assert temp_table == ""
    assert copied_rows == 0


def test_deduplicate_prefers_goods_id_positive_price_and_full_name():
    from backend.app.services.emit_worker import EmitStats

    stats = EmitStats()
    rows = deduplicate_emit_items(
        [
            {"provisor_goods_id": 1, "name": "A", "raw_manufacturer": "P", "distributor_price": 20},
            {"provisor_goods_id": 1, "name": "A full name", "raw_manufacturer": "P", "distributor_price": 10},
            {"provisor_goods_id": None, "name": "B", "raw_manufacturer": "P", "distributor_price": 5},
        ],
        stats,
    )

    assert len(rows) == 2
    assert next(row for row in rows if row["provisor_goods_id"] == 1)["distributor_price"] == 10


def test_sqlite_staging_keeps_multiple_positive_prices_for_same_goods_id(tmp_path):
    from backend.app.services.emit_worker import _stage_upsert

    assert sqlite3.sqlite_version_info >= (3, 35, 0)

    stage = tmp_path / "stage.sqlite"
    stats = EmitStats()
    conn = open_stage_db(stage)
    try:
        _stage_upsert(
            conn,
            {"provisor_goods_id": 10, "name": "Short", "raw_manufacturer": "P", "distributor_price": 20},
            stats,
        )
        _stage_upsert(
            conn,
            {"provisor_goods_id": 10, "name": "Long full name", "raw_manufacturer": "P", "distributor_price": 9},
            stats,
        )
        conn.commit()
    finally:
        conn.close()

    rows = [row for batch in iter_stage_rows(stage, batch_size=10) for row in batch]
    assert stage_row_count(stage) == 2
    assert stats.duplicate_rows_removed == 0
    assert [row["name"] for row in rows] == ["Short", "Long full name"]
    assert [row["distributor_price"] for row in rows] == [20, 9]


def test_sqlite_staging_removes_only_exact_duplicate_observations(tmp_path):
    from backend.app.services.emit_worker import _stage_upsert

    duplicate = {
        "provisor_id": 1,
        "provisor_goods_id": 10,
        "name": "A",
        "raw_name": "A",
        "raw_manufacturer": "P",
        "producer_key": "p",
        "variant_key": "sku:a",
        "distributor_goods_id": "A",
        "distributor_price": 8688.26,
        "stock": 3,
        "source_timestamp": "2026-07-25T00:00:00",
        "raw_json": '{"id":1,"goodsId":10,"goodsPrice":8688.26}',
    }
    different_price = dict(duplicate, provisor_id=2, distributor_price=8989.73, raw_json='{"id":2,"goodsId":10,"goodsPrice":8989.73}')
    stage = tmp_path / "stage.sqlite"
    stats = EmitStats()
    conn = open_stage_db(stage)
    try:
        _stage_upsert(conn, dict(duplicate), stats)
        _stage_upsert(conn, dict(duplicate), stats)
        _stage_upsert(conn, different_price, stats)
        conn.commit()
    finally:
        conn.close()

    rows = [row for batch in iter_stage_rows(stage, batch_size=10) for row in batch]
    assert stats.duplicate_rows_removed == 1
    assert [row["distributor_price"] for row in rows] == [8688.26, 8989.73]


def test_stage_schema_uses_compact_hash_primary_key_and_keeps_raw_json(tmp_path):
    stage = tmp_path / "stage.sqlite"
    conn = open_stage_db(stage)
    try:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(stage_items)").fetchall()}
        indexes = conn.execute("PRAGMA index_list(stage_items)").fetchall()
    finally:
        conn.close()

    assert "dedupe_hash" in columns
    assert columns["dedupe_hash"][5] == 1
    assert "dedupe_key" not in columns
    assert "raw_json" in columns
    assert any(row[2] == 1 for row in indexes)


def test_stage_storage_key_is_sha256_of_existing_logical_identity_and_not_raw_payload(tmp_path):
    item = {
        "provisor_id": 1,
        "provisor_goods_id": 10,
        "name": "A",
        "raw_manufacturer": "P",
        "producer_key": "p",
        "variant_key": "sku:a",
        "pack_signature": "pack",
        "distributor_price": 8688.26,
        "stock": 3,
        "source_timestamp": "2026-07-25T00:00:00",
        "raw_json": '{"id":1,"goodsId":10,"goodsPrice":8688.26,"payload":"' + ("x" * 2000) + '"}',
    }

    assert _stage_logical_key(item) == (
        "goodsId+variant",
        "10",
        "sku:a",
        "row",
        "1",
        "8688.26",
        "3",
        "2026-07-25T00:00:00",
        item["raw_json"],
    )
    expected = hashlib.sha256(_canonical_stage_logical_key(item).encode("utf-8")).hexdigest()
    storage_key = _stage_storage_key(item)

    assert storage_key == expected
    assert len(storage_key) == 64
    assert item["raw_json"] not in storage_key

    stage = tmp_path / "stage.sqlite"
    stats = EmitStats()
    conn = open_stage_db(stage)
    try:
        from backend.app.services.emit_worker import _stage_upsert

        _stage_upsert(conn, item, stats)
        row = conn.execute("SELECT dedupe_hash, raw_json FROM stage_items").fetchone()
    finally:
        conn.close()

    assert row[0] == storage_key
    assert row[1] == item["raw_json"]


def test_emit_stats_exposes_split_timing_fields(tmp_path):
    stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12},
            {"id": 2, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 8},
        ],
    )
    payload = stats.to_dict()

    assert len(rows) == 2
    for key in (
        "decode_elapsed",
        "normalize_elapsed",
        "manufacturer_elapsed",
        "stage_upsert_elapsed",
        "stage_commit_elapsed",
        "stage_audit_elapsed",
    ):
        assert key in payload
        assert payload[key] >= 0


def _stage_full_rows(stage_path):
    with sqlite3.connect(stage_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT dedupe_hash, key_type, quality_json, provisor_id, provisor_goods_id,
                   goods_id_text, variant_key, pack_signature, producer_key, rows_seen,
                   names_sample_json, producers_sample_json, price_min, price_max, filial_id,
                   name, reg_number, distributor_goods_name, distributor_goods_id,
                   distributor_price, stock, package_count, expiry_date, raw_name,
                   raw_manufacturer, raw_json
            FROM stage_items
            ORDER BY rowid
            """
        ).fetchall()
        return [dict(row) for row in rows]


def test_batched_parse_matches_single_row_batch_serialization_and_dedupe(tmp_path):
    rows = [
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "distributorProducer": "P", "goodsPrice": "12.00", "stored": "3", "box": "1"},
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "distributorProducer": "P", "goodsPrice": "12.00", "stored": "3", "box": "1"},
        {"id": 2, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "distributorProducer": "P", "goodsPrice": "8,50", "stored": "4", "box": "1"},
        {"id": 3, "goodsId": 11, "barcode": "4870000000011", "distributorGoodsName": "B в„–10", "distributorProducer": "", "goodsPrice": 9},
        {"id": 4, "distributorGoodsName": "No goods", "distributorProducer": "Maker", "goodsPrice": 5},
        {"id": 5, "goodsId": 12, "distributorGoodsName": "Zero", "goodsPrice": 0},
    ]
    source = tmp_path / "emit.ndjson"
    source.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    stage_single = tmp_path / "single.sqlite"
    stage_batch = tmp_path / "batch.sqlite"

    single = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage_single,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1, batch_insert_size=1),
    )
    batched = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage_batch,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1, batch_insert_size=50),
    )

    assert single.input_rows == batched.input_rows == len(rows)
    assert single.final_rows_saved == batched.final_rows_saved == 4
    assert single.duplicate_rows_removed == batched.duplicate_rows_removed == 1
    assert single.zero_price_rows_skipped == batched.zero_price_rows_skipped == 1
    assert single.skip_reasons == batched.skip_reasons
    assert _stage_full_rows(stage_single) == _stage_full_rows(stage_batch)


def _parse_rows_with_batch(tmp_path, rows, *, batch_size, stage_name="stage.sqlite"):
    source = tmp_path / f"{stage_name}.ndjson"
    stage = tmp_path / stage_name
    source.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1, batch_insert_size=batch_size),
    )
    return stats, stage, _stage_full_rows(stage)


def test_parse_progress_callback_reports_throttled_metadata(tmp_path):
    rows = [
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12},
        {"id": 2, "goodsId": 11, "distributorGoodsId": "SKU-B", "distributorGoodsName": "B", "goodsPrice": 8},
        {"id": 2, "goodsId": 11, "distributorGoodsId": "SKU-B", "distributorGoodsName": "B", "goodsPrice": 8},
    ]
    source = tmp_path / "emit.ndjson"
    stage = tmp_path / "stage.sqlite"
    source.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    events = []

    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1, batch_insert_size=1),
        progress_callback=events.append,
        progress_interval_seconds=0,
    )

    assert events
    assert events[-1]["current_stage"] == "parsing"
    assert events[-1]["parsed_rows"] == stats.input_rows
    assert events[-1]["normalized_rows"] == stats.normalized_rows
    assert events[-1]["final_rows_saved"] == stats.final_rows_saved
    assert events[-1]["duplicate_rows_removed"] == stats.duplicate_rows_removed
    assert events[-1]["stage_db_size_bytes"] > 0
    assert events[-1]["parse_rows_per_sec"] > 0


def _assert_parse_equivalent(reference_stats, reference_rows, optimized_stats, optimized_rows):
    assert reference_rows == optimized_rows
    for attr in (
        "input_rows",
        "final_rows_saved",
        "duplicate_rows_removed",
        "zero_price_rows_skipped",
        "negative_price_rows_skipped",
        "rows_without_goodsId",
        "key_type_counts",
        "skip_reasons",
    ):
        assert getattr(optimized_stats, attr) == getattr(reference_stats, attr)


def test_emit_fast_path_zero_duplicates_matches_single_row_reference(tmp_path):
    rows = [
        {"id": i, "goodsId": i, "distributorGoodsId": f"SKU-{i}", "distributorGoodsName": f"Item {i}", "goodsPrice": i + 10}
        for i in range(1, 8)
    ]
    reference_stats, _reference_stage, reference_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=1, stage_name="reference.sqlite")
    optimized_stats, _optimized_stage, optimized_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=20, stage_name="optimized.sqlite")

    _assert_parse_equivalent(reference_stats, reference_rows, optimized_stats, optimized_rows)
    assert optimized_stats.fast_insert_batches == 1
    assert optimized_stats.fallback_dedupe_batches == 0
    assert optimized_stats.audit_mode == "parse_time"


def test_emit_duplicate_inside_one_batch_uses_fallback_and_matches_reference(tmp_path):
    rows = [
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12, "stored": 3},
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12, "stored": 3},
        {"id": 2, "goodsId": 11, "distributorGoodsId": "SKU-B", "distributorGoodsName": "B", "goodsPrice": 8},
    ]
    reference_stats, _reference_stage, reference_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=1, stage_name="reference.sqlite")
    optimized_stats, _optimized_stage, optimized_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=50, stage_name="optimized.sqlite")

    _assert_parse_equivalent(reference_stats, reference_rows, optimized_stats, optimized_rows)
    assert optimized_stats.duplicate_rows_removed == 1
    assert optimized_stats.fallback_dedupe_batches == 1
    assert optimized_stats.verified_duplicates == 1
    assert optimized_stats.audit_mode == "sqlite_fallback"


def test_emit_duplicate_across_batches_uses_fallback_and_matches_reference(tmp_path):
    rows = [
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12},
        {"id": 2, "goodsId": 11, "distributorGoodsId": "SKU-B", "distributorGoodsName": "B", "goodsPrice": 8},
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12},
        {"id": 3, "goodsId": 12, "distributorGoodsId": "SKU-C", "distributorGoodsName": "C", "goodsPrice": 9},
        {"id": 4, "goodsId": 13, "distributorGoodsId": "SKU-D", "distributorGoodsName": "D", "goodsPrice": 10},
    ]
    reference_stats, _reference_stage, reference_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=1, stage_name="reference.sqlite")
    optimized_stats, _optimized_stage, optimized_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=2, stage_name="optimized.sqlite")

    _assert_parse_equivalent(reference_stats, reference_rows, optimized_stats, optimized_rows)
    assert optimized_stats.duplicate_rows_removed == 1
    assert optimized_stats.fast_insert_batches == 2
    assert optimized_stats.fallback_dedupe_batches == 1
    assert optimized_stats.fast_path_disabled_after_duplicate is False
    assert optimized_stats.audit_mode == "sqlite_fallback"


def test_emit_late_duplicate_after_many_unique_batches_matches_reference(tmp_path):
    first = {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12}
    rows = [first] + [
        {"id": i, "goodsId": 100 + i, "distributorGoodsId": f"SKU-{i}", "distributorGoodsName": f"Item {i}", "goodsPrice": i + 1}
        for i in range(2, 30)
    ] + [dict(first)]
    reference_stats, _reference_stage, reference_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=1, stage_name="reference.sqlite")
    optimized_stats, _optimized_stage, optimized_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=5, stage_name="optimized.sqlite")

    _assert_parse_equivalent(reference_stats, reference_rows, optimized_stats, optimized_rows)
    assert optimized_stats.duplicate_rows_removed == 1
    assert optimized_stats.fallback_dedupe_batches == 1


def test_emit_many_legitimate_prices_for_same_goods_id_are_preserved(tmp_path):
    rows = [
        {"id": i, "goodsId": 10, "distributorGoodsId": f"SKU-{i}", "distributorGoodsName": f"A {i}", "goodsPrice": i + 1}
        for i in range(15)
    ]
    stats, stage, staged_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=50)

    assert stats.final_rows_saved == 15
    assert stats.duplicate_rows_removed == 0
    assert [row["distributor_price"] for row in staged_rows] == [float(i + 1) for i in range(15)]
    with sqlite3.connect(stage) as conn:
        conn.row_factory = sqlite3.Row
        key_counts, suspicious = emit_worker_module.collect_stage_audit(conn)
    assert stats.key_type_counts == key_counts
    assert stats.suspicious_groups == suspicious


def test_emit_same_identity_different_price_stock_or_timestamp_are_distinct(tmp_path):
    rows = [
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12, "stored": 3, "updatedAt": "t1"},
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 13, "stored": 3, "updatedAt": "t1"},
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12, "stored": 4, "updatedAt": "t1"},
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12, "stored": 3, "updatedAt": "t2"},
    ]
    stats, _stage, staged_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=50)

    assert stats.final_rows_saved == 4
    assert stats.duplicate_rows_removed == 0
    assert [row["distributor_price"] for row in staged_rows] == [12, 13, 12, 12]
    assert [row["stock"] for row in staged_rows] == [3, 3, 4, 3]


def test_emit_forced_compact_hash_collision_keeps_distinct_full_keys(monkeypatch, tmp_path):
    rows = [
        {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12},
        {"id": 2, "goodsId": 11, "distributorGoodsId": "SKU-B", "distributorGoodsName": "B", "goodsPrice": 8},
    ]
    reference_stats, _reference_stage, reference_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=1, stage_name="reference.sqlite")
    monkeypatch.setattr(emit_worker_module, "_stage_compact_key", lambda _key: b"samekey1")
    optimized_stats, _optimized_stage, optimized_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=50, stage_name="optimized.sqlite")

    _assert_parse_equivalent(reference_stats, reference_rows, optimized_stats, optimized_rows)
    assert optimized_stats.duplicate_rows_removed == 0
    assert optimized_stats.fallback_dedupe_batches == 1
    assert optimized_stats.hash_collision_candidates == 2
    assert optimized_stats.audit_mode == "sqlite_fallback"


def test_emit_parse_time_audit_equals_collect_stage_audit_for_fast_path(tmp_path):
    rows = [
        {"id": i, "goodsId": 10, "distributorGoodsId": f"SKU-{i}", "distributorGoodsName": f"A {i}", "goodsPrice": i + 1}
        for i in range(12)
    ]
    stats, stage, _staged_rows = _parse_rows_with_batch(tmp_path, rows, batch_size=50)

    assert stats.audit_mode == "parse_time"
    with sqlite3.connect(stage) as conn:
        conn.row_factory = sqlite3.Row
        key_counts, suspicious = emit_worker_module.collect_stage_audit(conn)
    assert stats.key_type_counts == key_counts
    assert stats.suspicious_groups == suspicious


def test_emit_numeric_parsing_equivalence_cases():
    from backend.app.services.emit_worker import _as_decimal, _emit_price

    cases = [
        (100, Decimal("100")),
        (100.25, Decimal("100.25")),
        ("100.25", Decimal("100.25")),
        ("100,25", Decimal("100.25")),
        (" 1 000,50 ", Decimal("1000.50")),
        ("0", Decimal("0")),
        ("-1.5", Decimal("-1.5")),
        ("100.2500", Decimal("100.2500")),
        ("999999999999999999.99", Decimal("999999999999999999.99")),
        ("bad", None),
        ("", None),
        (None, None),
    ]
    for raw, expected in cases:
        assert _as_decimal(raw) == expected

    assert _emit_price({"goodsPrice": "10,50"}, {}) == (Decimal("10.50"), "")
    assert _emit_price({"goodsPrice": 0, "goodsPriceWithUserDiscount": 9}, {}) == (None, "invalid_price")
    assert _emit_price({"goodsPriceWithUserDiscount": "8.00"}, {}) == (Decimal("8.00"), "")
    assert _emit_price({"goodsPrice": "-1"}, {}) == (None, "invalid_price")


def _parse_rows_to_stage(tmp_path, rows):
    source = tmp_path / "emit.ndjson"
    stage = tmp_path / "stage.sqlite"
    with source.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )
    staged = [row for batch in iter_stage_rows(stage, batch_size=100) for row in batch]
    return stats, staged


def _real_emit_sample_row():
    return {
        "id": 987654,
        "goodsId": 12345,
        "goodsPrice": 11885.77,
        "goodsPriceWithUserDiscount": 0,
        "filialId": 1106,
        "insertedDate": "2026-06-01T10:20:30",
        "shelfLife": "2027-12-31",
        "pack": 1,
        "box": 10,
        "multiplicity": 1,
        "stored": 42,
        "distributorGoodsId": "EMIT-SKU-1",
        "distributorGoodsName": "Distributor fallback name",
        "distributorProducer": "Real Producer",
        "priceStatus": "ok",
        "userDiscount": 0,
        "goods": {
            "id": 12345,
            "fullName": "Real Goods FullName N10",
            "number": "N10",
            "barcodes": ["4870000000011"],
            "producer": "Nested Producer",
            "country": "KZ",
            "name": "Nested fallback name",
            "price": 99999,
        },
    }


def test_real_provisor_emit_sample_normalizes_with_goods_price():
    item = normalize_emit_item(_real_emit_sample_row(), filial_id=1106, filial_name="Emit")

    assert item is not None
    assert item["distributor_price"] == 11885.77
    assert item["name"] == "Real Goods FullName N10"
    assert item["raw_manufacturer"] == "REAL PRODUCER"
    assert item["provisor_goods_id"] == 12345
    assert item["filial_id"] == 1106
    assert item["distributor_goods_id"] == "EMIT-SKU-1"
    assert item["stock"] == 42
    assert item["expiry_date"] == "2027-12-31"
    assert item["source_item_id"] == 987654
    assert item["variant_key"] == "sku:emit-sku-1"
    assert "number:n10" in item["pack_signature"]


def test_real_provisor_emit_sample_stages_one_valid_row(tmp_path):
    stats, rows = _parse_rows_to_stage(tmp_path, [_real_emit_sample_row()])

    assert stats.input_rows == 1
    assert stats.final_rows_saved == 1
    assert stats.skip_reasons == {}
    assert stats.key_type_counts["goodsId+variant"] == 1
    assert len(rows) == 1
    assert rows[0]["distributor_price"] == 11885.77


def test_real_emit_skip_reason_diagnostics(tmp_path):
    stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "goodsId": 1, "goods": {"fullName": "Missing price"}},
            {"id": 2, "goodsId": 2, "goodsPrice": 0, "goodsPriceWithUserDiscount": 10, "goods": {"fullName": "Zero price"}},
            {"id": 3, "goodsId": 3, "goodsPrice": 10},
            _real_emit_sample_row(),
        ],
    )

    assert len(rows) == 1
    assert stats.zero_price_rows_skipped == 2
    assert stats.skip_reasons["missing_price"] == 1
    assert stats.skip_reasons["invalid_price"] == 1
    assert stats.skip_reasons["missing_name"] == 1


def test_same_goods_id_different_barcode_keep_separate(tmp_path):
    stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "goodsId": 10, "barcode": "4870000000011", "distributorGoodsName": "A", "goodsPrice": 10},
            {"id": 2, "goodsId": 10, "barcode": "4870000000028", "distributorGoodsName": "A", "goodsPrice": 9},
        ],
    )

    assert len(rows) == 2
    assert stats.key_type_counts["goodsId+variant"] == 2


def test_same_goods_id_different_distributor_goods_id_keep_separate(tmp_path):
    stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 10},
            {"id": 2, "goodsId": 10, "distributorGoodsId": "SKU-B", "distributorGoodsName": "A", "goodsPrice": 9},
        ],
    )

    assert len(rows) == 2
    assert stats.key_type_counts["goodsId+variant"] == 2


def test_same_goods_id_different_pack_size_keep_separate(tmp_path):
    stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "goodsId": 10, "distributorGoodsName": "A №10", "box": 10, "goodsPrice": 10},
            {"id": 2, "goodsId": 10, "distributorGoodsName": "A №20", "box": 20, "goodsPrice": 9},
        ],
    )

    assert len(rows) == 2
    assert stats.key_type_counts["goodsId+pack+producer"] == 2


def test_same_goods_id_exact_duplicates_different_prices_keep_all(tmp_path):
    stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 12},
            {"id": 2, "goodsId": 10, "distributorGoodsId": "SKU-A", "distributorGoodsName": "A", "goodsPrice": 8},
        ],
    )

    assert len(rows) == 2
    assert [row["distributor_price"] for row in rows] == [12.0, 8.0]
    assert stats.duplicate_rows_removed == 0


def test_no_goods_id_same_name_manufacturer_different_prices_keep_all(tmp_path):
    stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "distributorGoodsName": "NoId A №10", "distributorProducer": "Maker", "goodsPrice": 12},
            {"id": 2, "distributorGoodsName": "NoId A №10", "distributorProducer": "Maker", "goodsPrice": 8},
        ],
    )

    assert len(rows) == 2
    assert [row["distributor_price"] for row in rows] == [12.0, 8.0]
    assert stats.key_type_counts["fallback"] == 2


def test_no_goods_id_different_pack_size_keep_separate(tmp_path):
    _stats, rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "distributorGoodsName": "NoId A №10", "distributorProducer": "Maker", "goodsPrice": 12},
            {"id": 2, "distributorGoodsName": "NoId A №20", "distributorProducer": "Maker", "goodsPrice": 8},
        ],
    )

    assert len(rows) == 2


def test_fallback_rows_keep_all_positive_prices(tmp_path):
    stats, _rows = _parse_rows_to_stage(
        tmp_path,
        [
            {"id": 1, "distributorGoodsName": "NoId A", "distributorProducer": "Maker", "goodsPrice": 12},
            {"id": 2, "distributorGoodsName": "NoId A", "distributorProducer": "Maker", "goodsPrice": 8},
            {"id": 3, "distributorGoodsName": "NoId A", "distributorProducer": "Maker", "goodsPrice": 7},
        ],
    )

    assert stats.final_rows_saved == 3
    assert stats.duplicate_rows_removed == 0


def test_stage_audit_reports_suspicious_groups(tmp_path):
    rows = [
        {"id": i, "goodsId": 10, "distributorGoodsId": f"SKU-{i}", "distributorGoodsName": f"A {i}", "goodsPrice": i + 1}
        for i in range(10)
    ]
    stats, _staged = _parse_rows_to_stage(tmp_path, rows)

    assert any(item["reason"] == "same_goodsId_many_variants" for item in stats.suspicious_groups)


def test_failed_parse_keeps_old_data(tmp_path):
    db = _session()
    pf = _seed_format(db)
    old = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Old Emit",
    )
    db.add(old)
    db.flush()
    db.add(CompetitorPriceListItem(price_list_id=old.id, name="Old Item", distributor_price=10))
    db.commit()

    bad = tmp_path / "bad.json"
    bad.write_text("[{bad json", encoding="utf-8")
    try:
        parse_normalize_stage(
            source_path=bad,
            stage_db_path=tmp_path / "stage.sqlite",
            filial_id=1106,
            filial_name="Emit",
            config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
        )
    except Exception:
        pass

    item = db.execute(select(CompetitorPriceListItem).where(CompetitorPriceListItem.price_list_id == old.id)).scalar_one()
    assert item.name == "Old Item"


def test_successful_parse_creates_selectable_competitor_price_list(monkeypatch, tmp_path):
    db = _session()
    _seed_format(db)
    captures = []
    monkeypatch.setattr(
        emit_worker_module,
        "capture_and_publish_legacy_source_version",
        lambda **kwargs: captures.append(kwargs),
    )
    staging = tmp_path / "stage.sqlite"
    source = tmp_path / "emit.ndjson"
    source.write_text(
        json.dumps({"id": 1, "goodsId": 10, "distributorGoodsName": "A", "distributorGoodsId": "SKU", "goodsPrice": 7.5}) + "\n",
        encoding="utf-8",
    )
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=staging,
        filial_id=1106,
        filial_name="Emit International Almaty",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )

    row = replace_emit_price_list_from_staging(
        db=db,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, batch_insert_size=1, min_final_rows=1),
        filial_id=1106,
        filial_name="Emit International Almaty",
        staging_path=staging,
        stats=stats,
    )

    assert row.source_type == "provisor"
    assert row.source_key == "emit:1106"
    assert row.display_name == EMIT_1106_DISPLAY
    assert row.supplier == EMIT_1106_DISPLAY
    assert row.region == EMIT_1106_DISPLAY
    assert row.branch_name == EMIT_1106_DISPLAY
    assert row.competitor_name == EMIT_1106_DISPLAY
    assert row.branch_id == "1106"
    assert row.external_price_list_id == "1106"
    assert row.last_refresh_status == "success"
    assert row.account_id == ""
    assert db.scalar(select(CompetitorPriceListItem).where(CompetitorPriceListItem.price_list_id == row.id).with_only_columns(CompetitorPriceListItem.id).limit(1)) is not None
    assert len(captures) == 1
    assert captures[0]["competitor_price_list_id"] == row.id
    assert captures[0]["source_metadata"] == {
        "importer": "emit_compatibility",
        "filialId": 1106,
    }


def test_emit_db_replace_preserves_stage_values_and_other_price_lists(tmp_path):
    db = _session()
    pf = _seed_format(db)
    other = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1107",
        display_name="Other Emit",
    )
    db.add(other)
    db.flush()
    db.add(CompetitorPriceListItem(price_list_id=other.id, name="Other", distributor_price=99, stock=7))
    db.commit()

    source = tmp_path / "emit.ndjson"
    stage = tmp_path / "stage.sqlite"
    rows = [
        {"id": 1, "goodsId": 10, "filialId": 1106, "distributorGoodsName": "A", "distributorGoodsId": "SKU-A", "goodsPrice": 12.34, "stored": 5, "box": 2},
        {"id": 2, "goodsId": 10, "filialId": 1106, "distributorGoodsName": "A", "distributorGoodsId": "SKU-A", "goodsPrice": 13.45, "stored": 6, "box": 3},
    ]
    source.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit International Almaty",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )

    price_list = replace_emit_price_list_from_staging(
        db=db,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, batch_insert_size=1, min_final_rows=1),
        filial_id=1106,
        filial_name="Emit International Almaty",
        staging_path=stage,
        stats=stats,
    )

    saved = db.execute(
        select(CompetitorPriceListItem)
        .where(CompetitorPriceListItem.price_list_id == price_list.id)
        .order_by(CompetitorPriceListItem.id.asc())
    ).scalars().all()
    assert len(saved) == 2
    assert [float(item.distributor_price) for item in saved] == [12.34, 13.45]
    assert [float(item.stock) for item in saved] == [5.0, 6.0]
    assert [float(item.package_count) for item in saved] == [2.0, 3.0]
    assert all(item.provisor_goods_id == 10 for item in saved)
    assert db.scalar(
        select(func.count(CompetitorPriceListItem.id)).where(CompetitorPriceListItem.price_list_id == other.id)
    ) == 1
    assert stats.final_rows_saved == 2
    assert stats.final_inserted_row_count == 2
    assert stats.final_production_row_count == 2
    assert stats.deleted_old_row_count == 0
    assert stats.replacement_strategy == "sqlalchemy_delete_then_bulk_insert"
    for key in ("validation_pre_copy_elapsed", "old_rows_delete_elapsed", "final_inserted_row_count", "replacement_strategy", "db_replace_batch_size"):
        assert key in stats.to_dict()


def test_emit_db_replace_copy_failure_keeps_previous_rows(monkeypatch, tmp_path):
    db = _session()
    pf = _seed_format(db)
    old = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Old Emit",
    )
    db.add(old)
    db.flush()
    db.add(CompetitorPriceListItem(price_list_id=old.id, name="Old", distributor_price=10))
    db.commit()

    source = tmp_path / "emit.ndjson"
    stage = tmp_path / "stage.sqlite"
    source.write_text(
        json.dumps({"id": 1, "goodsId": 10, "distributorGoodsName": "New", "goodsPrice": 12}) + "\n",
        encoding="utf-8",
    )
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )

    def fail_copy(**_kwargs):
        raise RuntimeError("copy failed before delete")

    monkeypatch.setattr(emit_worker_module, "_copy_items_from_stage_postgresql", fail_copy)
    try:
        replace_emit_price_list_from_staging(
            db=db,
            config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
            filial_id=1106,
            filial_name="Emit",
            staging_path=stage,
            stats=stats,
        )
    except RuntimeError as exc:
        assert "copy failed before delete" in str(exc)
        db.rollback()
    else:
        raise AssertionError("Expected copy failure")

    saved = db.execute(select(CompetitorPriceListItem).where(CompetitorPriceListItem.price_list_id == old.id)).scalar_one()
    assert saved.name == "Old"
    assert float(saved.distributor_price) == 10


def test_emit_percentile_rebuild_uses_assigned_price_format_not_first_format(tmp_path):
    db = _session()
    first_pf = PriceFormat(code="FIRST", name="FIRST", branch="Other")
    selected_pf = PriceFormat(code="SELECTED", name="SELECTED", branch="Emit International Almaty")
    product = Product(code="163571", name="163571", cost=100, provisor_goods_id=163571)
    db.add_all([first_pf, selected_pf, product])
    db.flush()
    staging = tmp_path / "stage.sqlite"
    source = tmp_path / "emit.ndjson"
    source.write_text(
        "\n".join(
            [
                json.dumps({"id": 1, "goodsId": 163571, "distributorGoodsName": "A", "distributorGoodsId": "163571", "goodsPrice": 8688.26}),
                json.dumps({"id": 2, "goodsId": 163571, "distributorGoodsName": "A", "distributorGoodsId": "163571", "goodsPrice": 8989.73}),
                json.dumps({"id": 3, "goodsId": 163571, "distributorGoodsName": "A", "distributorGoodsId": "163571", "goodsPrice": 9358.46}),
            ]
        ),
        encoding="utf-8",
    )
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=staging,
        filial_id=1106,
        filial_name="Emit International Almaty",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )

    row = replace_emit_price_list_from_staging(
        db=db,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, batch_insert_size=10, min_final_rows=1),
        filial_id=1106,
        filial_name="Emit International Almaty",
        staging_path=staging,
        stats=stats,
        price_format_code=selected_pf.code,
    )
    db.add(PriceFormatCompetitorAssignment(price_format_id=selected_pf.id, competitor_price_list_id=row.id, is_active=True))
    db.commit()

    result = _recalculate_percentiles_for_emit_rows(db, price_list_ids=[row.id], price_format_code=selected_pf.code)
    summary = result["summaries"]

    canonical_pf_id = global_emit_percentile_storage_price_format_id()
    assert row.price_format_id is None
    assert result["assigned_price_format_ids"] == [selected_pf.id]
    assert "FIRST" not in summary
    assert "SELECTED" in summary
    assert summary["SELECTED"]["products_with_competitors"] == 1
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == first_pf.id).count() == 0
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == selected_pf.id).count() == 0
    rows = db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == canonical_pf_id).all()
    by_percentile = {item.percentile: float(item.value) for item in rows if item.percentile_scope == "regional"}
    assert round(by_percentile[10], 3) == 8748.554
    assert round(by_percentile[20], 3) == 8808.848
    assert round(by_percentile[30], 3) == 8869.142
    assert round(by_percentile[40], 3) == 8929.436
    assert round(by_percentile[60], 3) == 9063.476
    resolved = load_global_emit_percentile_rows(db=db, target_price_format_id=selected_pf.id, product_id=product.id, require_value=True)
    assert {int(item.price_format_id) for item in resolved} == {canonical_pf_id}


def test_emit_percentile_rebuild_explicit_format_does_not_create_assignment(tmp_path):
    db = _session()
    pf = PriceFormat(code="888", name="Format 888", branch="Emit International Almaty")
    product = Product(code="163571", name="163571", cost=100, provisor_goods_id=163571)
    db.add_all([pf, product])
    db.flush()
    staging = tmp_path / "stage.sqlite"
    source = tmp_path / "emit.ndjson"
    source.write_text(
        "\n".join(
            [
                json.dumps({"id": 1, "goodsId": 163571, "distributorGoodsName": "A", "distributorGoodsId": "163571", "goodsPrice": 8688.26}),
                json.dumps({"id": 2, "goodsId": 163571, "distributorGoodsName": "A", "distributorGoodsId": "163571", "goodsPrice": 8989.73}),
            ]
        ),
        encoding="utf-8",
    )
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=staging,
        filial_id=1108,
        filial_name="Emit International 1108",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )
    row = replace_emit_price_list_from_staging(
        db=db,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, batch_insert_size=10, min_final_rows=1),
        filial_id=1108,
        filial_name="Emit International 1108",
        staging_path=staging,
        stats=stats,
        price_format_code=pf.code,
    )

    result = _recalculate_percentiles_for_emit_rows(db, price_list_ids=[row.id], price_format_code="888")

    assignment = db.execute(
        select(PriceFormatCompetitorAssignment)
        .where(PriceFormatCompetitorAssignment.price_format_id == pf.id)
        .where(PriceFormatCompetitorAssignment.competitor_price_list_id == row.id)
    ).scalars().one_or_none()
    assert assignment is None
    assert result["assigned_price_format_ids"] == []
    assert set(result["summaries"]) == set()
    assert result["compatibility_rows_created"] == 0
    assert result["global_reuse_target_count"] == 0
    assert result["warnings"] == []
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == 4).count() > 0
    assert load_global_emit_percentile_rows(db=db, target_price_format_id=pf.id, require_value=True) == []


def test_emit_percentile_rebuild_without_assignment_materializes_global_catalog(tmp_path):
    db = _session()
    pf = PriceFormat(code="003", name="Format 003")
    product = Product(code="SKU1", name="Product", cost=100, provisor_goods_id=1)
    db.add_all([pf, product])
    db.flush()
    staging = tmp_path / "stage.sqlite"
    source = tmp_path / "emit.ndjson"
    source.write_text(
        json.dumps({"id": 1, "goodsId": 1, "distributorGoodsName": "A", "distributorGoodsId": "1", "goodsPrice": 1}) + "\n",
        encoding="utf-8",
    )
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=staging,
        filial_id=1108,
        filial_name="Emit International 1108",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )
    row = replace_emit_price_list_from_staging(
        db=db,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, batch_insert_size=10, min_final_rows=1),
        filial_id=1108,
        filial_name="Emit International 1108",
        staging_path=staging,
        stats=stats,
    )

    result = _recalculate_percentiles_for_emit_rows(db, price_list_ids=[row.id])

    assignment = db.execute(
        select(PriceFormatCompetitorAssignment)
        .where(PriceFormatCompetitorAssignment.price_format_id == pf.id)
        .where(PriceFormatCompetitorAssignment.competitor_price_list_id == row.id)
    ).scalars().one_or_none()
    assert assignment is None
    assert result["assigned_price_format_ids"] == []
    assert set(result["summaries"]) == set()
    assert result["compatibility_rows_created"] == 0
    assert result["global_reuse_target_count"] == 0
    assert result["warnings"] == []
    sources = list_percentile_sources(db=db, price_format_code="003")
    assert sources == []
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == pf.id).count() == 0
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == 4).count() > 0


def test_scheduled_emit_percentile_rebuild_scopes_each_refreshed_region():
    db = _session()
    pf = PriceFormat(code="FMT", name="Format")
    product = Product(code="SKU1", name="Product", cost=100, provisor_goods_id=1)
    db.add_all([pf, product])
    db.flush()
    almaty_name = emit_display_name(1108)
    astana_name = emit_display_name(1107)
    almaty = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1108",
        display_name=almaty_name,
        supplier=almaty_name,
        branch_id="1108",
        branch_code="1108",
        branch_name=almaty_name,
        competitor_name=almaty_name,
        external_price_list_id="1108",
        account_login="emit",
    )
    astana = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1107",
        display_name=astana_name,
        supplier=astana_name,
        branch_id="1107",
        branch_code="1107",
        branch_name=astana_name,
        competitor_name=astana_name,
        external_price_list_id="1107",
        account_login="emit",
    )
    db.add_all([almaty, astana])
    db.flush()
    db.add_all(
        [
            PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=almaty.id, is_active=True),
            PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=astana.id, is_active=True),
            CompetitorPriceListItem(price_list_id=almaty.id, provisor_goods_id=1, filial_id=1108, name="A", distributor_price=100),
            CompetitorPriceListItem(price_list_id=almaty.id, provisor_goods_id=1, filial_id=1108, name="A", distributor_price=120),
            CompetitorPriceListItem(price_list_id=astana.id, provisor_goods_id=1, filial_id=1107, name="A", distributor_price=200),
            CompetitorPriceListItem(price_list_id=astana.id, provisor_goods_id=1, filial_id=1107, name="A", distributor_price=240),
        ]
    )
    db.commit()

    first = _recalculate_percentiles_for_emit_rows(
        db,
        price_list_ids=[almaty.id],
        scope_to_price_list_ids=True,
    )

    assert first["assigned_price_format_ids"] == [pf.id]
    rows_after_first = db.query(CompetitorPricePercentile).filter(
        CompetitorPricePercentile.price_format_id == global_emit_percentile_storage_price_format_id(),
        CompetitorPricePercentile.percentile_scope == "regional",
    ).all()
    assert {row.source_key for row in rows_after_first} == {"emit:1108"}
    assert {row.branch_name for row in rows_after_first} == {almaty_name}

    second = _recalculate_percentiles_for_emit_rows(
        db,
        price_list_ids=[astana.id],
        scope_to_price_list_ids=True,
    )

    assert second["assigned_price_format_ids"] == [pf.id]
    rows = db.query(CompetitorPricePercentile).filter(
        CompetitorPricePercentile.price_format_id == global_emit_percentile_storage_price_format_id(),
        CompetitorPricePercentile.product_id == product.id,
        CompetitorPricePercentile.percentile_scope == "regional",
        CompetitorPricePercentile.percentile == 10,
    ).all()
    by_source_key = {row.source_key: float(row.value) for row in rows}
    assert round(by_source_key["emit:1108"], 3) == 102.0
    assert round(by_source_key["emit:1107"], 3) == 204.0
    resolved = load_global_emit_percentile_rows(db=db, target_price_format_id=pf.id, product_id=product.id, percentile=10, require_value=True)
    regional_resolved = [row for row in resolved if row.percentile_scope == "regional"]
    assert {row.source_key for row in regional_resolved} == {"emit:1108", "emit:1107"}


def test_emit_refresh_does_not_assign_new_region_to_existing_formats():
    db = _session()
    pf003 = PriceFormat(code="003", name="Format 003")
    pf004 = PriceFormat(code="004", name="Format 004")
    product = Product(code="SKU1", name="Product", cost=100, provisor_goods_id=1)
    db.add_all([pf003, pf004, product])
    db.flush()
    emit_8371 = CompetitorPriceList(
        price_format_id=pf003.id,
        source_type="provisor",
        source_key="emit:8371",
        display_name="Emit International 8371",
        supplier="Emit International 8371",
        branch_id="8371",
        branch_code="8371",
        branch_name="Emit International 8371",
        competitor_name="Emit International 8371",
        external_price_list_id="8371",
        account_login="emit",
        last_refresh_status="success",
    )
    db.add(emit_8371)
    db.flush()
    db.add_all(
        [
            CompetitorPriceListItem(price_list_id=emit_8371.id, provisor_goods_id=1, filial_id=8371, name="A", distributor_price=300),
            CompetitorPriceListItem(price_list_id=emit_8371.id, provisor_goods_id=1, filial_id=8371, name="A", distributor_price=330),
        ]
    )
    db.commit()

    first = _recalculate_percentiles_for_emit_rows(db, price_list_ids=[emit_8371.id], scope_to_price_list_ids=True)
    second = propagate_emit_assignments_to_price_formats(db=db, emit_price_list_ids=[emit_8371.id])
    db.commit()

    assert first["assigned_price_format_ids"] == []
    assert first["assignment_propagation"] == {}
    assert first["warnings"] == []
    assert second.created_count == 0
    assert second.reused_count == 0
    assert db.scalar(
        select(func.count(PriceFormatCompetitorAssignment.id))
        .where(PriceFormatCompetitorAssignment.competitor_price_list_id == emit_8371.id)
    ) == 0
    assert db.query(CompetitorPricePercentile).filter(
        CompetitorPricePercentile.price_format_id == global_emit_percentile_storage_price_format_id(),
        CompetitorPricePercentile.source_key == "emit:8371",
    ).count() > 0
    assert load_global_emit_percentile_rows(db=db, target_price_format_id=pf003.id, require_value=True) == []
    assert load_global_emit_percentile_rows(db=db, target_price_format_id=pf004.id, require_value=True) == []


def test_emit_percentile_rebuild_calculates_once_then_fans_out_to_all_formats():
    db = _session()
    formats = [PriceFormat(code=f"PF{idx}", name=f"Format {idx}") for idx in range(1, 5)]
    product = Product(code="SKU-EMIT", name="Emit product", cost=100, provisor_goods_id=9001)
    db.add_all([*formats, product])
    db.flush()
    emit_row = CompetitorPriceList(
        price_format_id=formats[0].id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_id="1106",
        branch_code="1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
        external_price_list_id="1106",
        account_login="emit",
        last_refresh_status="success",
    )
    db.add(emit_row)
    db.flush()
    db.add_all(
        [
            PriceFormatCompetitorAssignment(
                price_format_id=pf.id,
                competitor_price_list_id=emit_row.id,
                is_active=True,
                percentile_mode="multi_price_per_sku",
            )
            for pf in formats
        ]
    )
    for price in [100, 120, 200]:
        db.add(
            CompetitorPriceListItem(
                price_list_id=emit_row.id,
                product_id=product.id,
                provisor_goods_id=product.provisor_goods_id,
                filial_id=1106,
                name=product.name,
                distributor_goods_name=product.name,
                distributor_price=price,
            )
        )
    db.commit()

    summary = _recalculate_percentiles_for_emit_rows(
        db,
        price_list_ids=[emit_row.id],
        scope_to_price_list_ids=True,
    )

    assert summary["assigned_price_format_ids"] == [pf.id for pf in formats]
    assert summary["percentile_rebuild_scope"] == "emit_global_catalog"
    assert summary["expensive_calculation_count"] == 1
    assert summary["shared_result_reuse_count"] == 3
    assert summary["skipped_duplicate_rebuilds"] == 3
    assert summary["raw_price_rows_scanned"] == 3
    assert summary["matched_product_count"] == 1
    assert summary["percentile_rows_calculated"] == 10
    assert summary["canonical_rows_persisted"] == 10
    assert summary["compatibility_rows_created"] == 0
    assert summary["percentile_rows_persisted"] == 10
    assert summary["physical_fanout_target_count"] == 0
    assert summary["global_reuse_target_count"] == 3
    assert summary["canonical_price_format_id"] == 4

    by_format = {}
    for pf in formats:
        rows = (
            db.execute(
                select(CompetitorPricePercentile)
                .where(CompetitorPricePercentile.price_format_id == pf.id)
                .where(CompetitorPricePercentile.product_id == product.id)
                .order_by(
                    CompetitorPricePercentile.percentile_scope,
                    CompetitorPricePercentile.percentile,
                )
            )
            .scalars()
            .all()
        )
        by_format[pf.code] = [
            (
                row.percentile_scope,
                row.source_key,
                row.percentile,
                float(row.value) if row.value is not None else None,
                row.price_count,
                row.used_price_count,
            )
            for row in rows
        ]

    assert set(by_format) == {"PF1", "PF2", "PF3", "PF4"}
    assert by_format["PF1"] == []
    assert by_format["PF2"] == []
    assert by_format["PF3"] == []
    regional = [row for row in by_format["PF4"] if row[0] == "regional"]
    assert [row[2] for row in regional] == [10, 20, 30, 40, 60]
    assert round(regional[0][3], 3) == 104.0
    assert round(regional[-1][3], 3) == 136.0
    assert {row[4] for row in regional} == {3}
    assert {row[5] for row in regional} == {3}
    assert len(load_global_emit_percentile_rows(db=db, target_price_format_id=formats[0].id, require_value=True)) == 10

    repeated = _recalculate_percentiles_for_emit_rows(
        db,
        price_list_ids=[emit_row.id],
        scope_to_price_list_ids=True,
    )
    assert repeated["expensive_calculation_count"] == 1
    assert db.query(CompetitorPricePercentile).count() == 10


def test_emit_percentile_rebuild_calculates_once_for_one_hundred_formats():
    db = _session()
    formats = [PriceFormat(code=f"PF{idx:03d}", name=f"Format {idx:03d}") for idx in range(1, 101)]
    product = Product(code="SKU-EMIT-100", name="Emit product 100", cost=100, provisor_goods_id=9100)
    db.add_all([*formats, product])
    db.flush()
    emit_row = CompetitorPriceList(
        price_format_id=None,
        source_type="emit",
        source_key="emit:9100",
        display_name="Emit International 9100",
        supplier="Emit International 9100",
        branch_id="9100",
        branch_code="9100",
        branch_name="Emit International 9100",
        competitor_name="Emit International 9100",
        external_price_list_id="9100",
        account_login="emit",
        last_refresh_status="success",
    )
    db.add(emit_row)
    db.flush()
    db.add_all(
        [
            PriceFormatCompetitorAssignment(
                price_format_id=pf.id,
                competitor_price_list_id=emit_row.id,
                is_active=True,
                percentile_mode="multi_price_per_sku",
            )
            for pf in formats
        ]
    )
    db.add_all(
        [
            CompetitorPriceListItem(
                price_list_id=emit_row.id,
                product_id=product.id,
                provisor_goods_id=product.provisor_goods_id,
                filial_id=9100,
                name=product.name,
                distributor_goods_name=product.name,
                distributor_price=price,
            )
            for price in [100, 150, 200]
        ]
    )
    db.commit()

    summary = _recalculate_percentiles_for_emit_rows(
        db,
        price_list_ids=[emit_row.id],
        scope_to_price_list_ids=True,
    )

    assert summary["expensive_calculation_count"] == 1
    assert summary["shared_result_reuse_count"] == 99
    assert summary["compatibility_rows_created"] == 0
    assert summary["physical_fanout_target_count"] == 0
    assert summary["global_reuse_target_count"] == 99
    assert summary["percentile_rows_calculated"] == 10
    assert summary["canonical_rows_persisted"] == 10
    assert summary["percentile_rows_persisted"] == 10
    assert db.query(CompetitorPricePercentile).count() == 10
    assert summary["assigned_price_format_ids"] == [pf.id for pf in formats]

    first_rows = (
        db.execute(
            select(CompetitorPricePercentile)
            .where(CompetitorPricePercentile.price_format_id == formats[0].id)
            .where(CompetitorPricePercentile.product_id == product.id)
            .order_by(CompetitorPricePercentile.percentile_scope, CompetitorPricePercentile.percentile)
        )
        .scalars()
        .all()
    )
    last_rows = (
        db.execute(
            select(CompetitorPricePercentile)
            .where(CompetitorPricePercentile.price_format_id == formats[-1].id)
            .where(CompetitorPricePercentile.product_id == product.id)
            .order_by(CompetitorPricePercentile.percentile_scope, CompetitorPricePercentile.percentile)
        )
        .scalars()
        .all()
    )
    canonical_rows = (
        db.execute(
            select(CompetitorPricePercentile)
            .where(CompetitorPricePercentile.price_format_id == 4)
            .where(CompetitorPricePercentile.product_id == product.id)
            .order_by(CompetitorPricePercentile.percentile_scope, CompetitorPricePercentile.percentile)
        )
        .scalars()
        .all()
    )
    assert first_rows == []
    assert last_rows == []
    assert [
        (row.percentile_scope, row.source_key, row.percentile, float(row.value) if row.value is not None else None)
        for row in canonical_rows
    ] == [
        ("kazakhstan", "emit:kazakhstan:Emit International 9100", 10, 110.0),
        ("kazakhstan", "emit:kazakhstan:Emit International 9100", 20, 120.0),
        ("kazakhstan", "emit:kazakhstan:Emit International 9100", 30, 130.0),
        ("kazakhstan", "emit:kazakhstan:Emit International 9100", 40, 140.0),
        ("kazakhstan", "emit:kazakhstan:Emit International 9100", 60, 160.0),
        ("regional", "emit:9100", 10, 110.0),
        ("regional", "emit:9100", 20, 120.0),
        ("regional", "emit:9100", 30, 130.0),
        ("regional", "emit:9100", 40, 140.0),
        ("regional", "emit:9100", 60, 160.0),
    ]
    assert len(load_global_emit_percentile_rows(db=db, target_price_format_id=formats[0].id, require_value=True)) == 10
    assert len(load_global_emit_percentile_rows(db=db, target_price_format_id=formats[-1].id, require_value=True)) == 10


def _seed_emit_region(
    db,
    pf,
    product,
    *,
    filial_id: int,
    source_key: str | None = None,
    display_name: str | None = None,
    prices: list[int],
):
    name = display_name or f"Emit International {filial_id}"
    row = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key=source_key or f"emit:{filial_id}",
        display_name=name,
        supplier=name,
        branch_id=str(filial_id),
        branch_code=str(filial_id),
        branch_name=name,
        competitor_name=name,
        external_price_list_id=str(filial_id),
        account_login="emit",
        last_refresh_status="success",
    )
    db.add(row)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=row.id,
            is_active=True,
            percentile_mode="multi_price_per_sku",
        )
    )
    for price in prices:
        db.add(
            CompetitorPriceListItem(
                price_list_id=row.id,
                product_id=product.id,
                provisor_goods_id=product.provisor_goods_id,
                filial_id=filial_id,
                name=product.name,
                distributor_goods_name=product.name,
                distributor_price=price,
            )
        )
    db.flush()
    return row


def test_emit_percentiles_same_label_sources_persist_independently():
    db = _session()
    pf = _seed_format(db)
    product = Product(code="SKU-EMIT", name="Emit product", cost=100, provisor_goods_id=9001)
    db.add(product)
    db.flush()
    first = _seed_emit_region(db, pf, product, filial_id=1108, display_name="Emit Same", prices=[100, 120])
    second = _seed_emit_region(db, pf, product, filial_id=1111, display_name="Emit Same", prices=[300, 330])
    db.commit()

    summary = _recalculate_percentiles_for_emit_rows(db, price_list_ids=[first.id, second.id], scope_to_price_list_ids=True)

    assert summary["assigned_price_format_ids"] == [pf.id]
    rows = (
        db.execute(
            select(CompetitorPricePercentile)
            .where(CompetitorPricePercentile.price_format_id == global_emit_percentile_storage_price_format_id())
            .where(CompetitorPricePercentile.product_id == product.id)
            .where(CompetitorPricePercentile.percentile_scope == "regional")
            .where(CompetitorPricePercentile.percentile == 10)
            .order_by(CompetitorPricePercentile.source_key.asc())
        )
        .scalars()
        .all()
    )
    assert [row.source_key for row in rows] == ["emit:1108", "emit:1111"]
    assert [round(float(row.value), 2) for row in rows] == [102.0, 303.0]
    assert {row.competitor_price_list_id for row in rows} == {first.id, second.id}

    groups = list_percentile_product_rows(db=db, price_format_code="FMT", page_size=20)["groups"]
    regional_groups = [group for group in groups if group["scope"] == "regional"]
    assert sorted(group["sourceKey"] for group in regional_groups) == ["emit:1108", "emit:1111"]


def test_emit_scoped_rebuild_does_not_delete_other_region_percentiles():
    db = _session()
    pf = _seed_format(db)
    product = Product(code="SKU-EMIT", name="Emit product", cost=100, provisor_goods_id=9001)
    db.add(product)
    db.flush()
    first = _seed_emit_region(db, pf, product, filial_id=1108, display_name="Emit Same", prices=[100, 120])
    second = _seed_emit_region(db, pf, product, filial_id=1111, display_name="Emit Same", prices=[300, 330])
    db.commit()

    _recalculate_percentiles_for_emit_rows(db, price_list_ids=[first.id], scope_to_price_list_ids=True)
    first_value_before = db.scalar(
        select(CompetitorPricePercentile.value)
        .where(CompetitorPricePercentile.price_format_id == global_emit_percentile_storage_price_format_id())
        .where(CompetitorPricePercentile.product_id == product.id)
        .where(CompetitorPricePercentile.source_key == "emit:1108")
        .where(CompetitorPricePercentile.percentile_scope == "regional")
        .where(CompetitorPricePercentile.percentile == 10)
    )

    _recalculate_percentiles_for_emit_rows(db, price_list_ids=[second.id], scope_to_price_list_ids=True)
    first_value_after = db.scalar(
        select(CompetitorPricePercentile.value)
        .where(CompetitorPricePercentile.price_format_id == global_emit_percentile_storage_price_format_id())
        .where(CompetitorPricePercentile.product_id == product.id)
        .where(CompetitorPricePercentile.source_key == "emit:1108")
        .where(CompetitorPricePercentile.percentile_scope == "regional")
        .where(CompetitorPricePercentile.percentile == 10)
    )

    assert float(first_value_before) == float(first_value_after)
    assert db.scalar(
        select(func.count(CompetitorPricePercentile.id))
        .where(CompetitorPricePercentile.price_format_id == global_emit_percentile_storage_price_format_id())
        .where(CompetitorPricePercentile.percentile_scope == "regional")
        .where(CompetitorPricePercentile.source_key.in_(["emit:1108", "emit:1111"]))
    ) == len([10, 20, 30, 40, 60]) * 2


def test_emit_refresh_inventory_explains_duplicate_and_selected_counts():
    config = EmitConfig(filial_ids=[1108, 1111, 1114, 1149])

    inventory = emit_refresh_inventory(
        config=config,
        mode="selected",
        filial_ids=[1108, 1108, 1111],
        aggregate={"filials": [{"ok": True, "filial_id": 1108}, {"ok": False, "filial_id": 1111, "error": "download timeout"}]},
    )

    assert inventory["raw_candidates"] == 3
    assert inventory["unique_plks"] == 2
    assert inventory["duplicates"] == 1
    assert inventory["queued"] == 2
    assert inventory["started"] == 2
    assert inventory["succeeded"] == 1
    assert inventory["failed"] == 1
    assert inventory["timed_out"] == 1
    assert inventory["skipped"] == 0
    assert inventory["selected_mode_excluded"] == 2
    assert inventory["selected_mode_excluded_filial_ids"] == [1114, 1149]


def test_percentile_schema_backfills_only_unambiguous_legacy_source_keys(monkeypatch):
    import backend.app.db as app_db

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE competitor_price_lists (
                    id INTEGER NOT NULL PRIMARY KEY,
                    price_format_id INTEGER NOT NULL,
                    source_type VARCHAR(32),
                    source_key TEXT,
                    branch_name TEXT,
                    competitor_name TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE competitor_price_percentiles (
                    id INTEGER NOT NULL PRIMARY KEY,
                    price_format_id INTEGER NOT NULL,
                    product_id INTEGER NOT NULL,
                    branch_name TEXT NOT NULL,
                    competitor_name TEXT NOT NULL,
                    percentile_scope VARCHAR(32) NOT NULL DEFAULT 'regional',
                    percentile INTEGER NOT NULL,
                    value NUMERIC(18, 4),
                    source_count INTEGER NOT NULL,
                    updated_at DATETIME NOT NULL,
                    CONSTRAINT uq_comp_percentile_scope UNIQUE (
                        price_format_id,
                        product_id,
                        branch_name,
                        competitor_name,
                        percentile_scope,
                        percentile
                    )
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO competitor_price_lists (id, price_format_id, source_type, source_key, branch_name, competitor_name)
                VALUES
                    (1, 10, 'provisor', 'emit:1108', 'Emit 1108', 'Emit 1108'),
                    (2, 10, 'provisor', 'emit:1111', 'Emit Same', 'Emit Same'),
                    (3, 10, 'provisor', 'emit:1114', 'Emit Same', 'Emit Same')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO competitor_price_percentiles
                    (id, price_format_id, product_id, branch_name, competitor_name, percentile_scope, percentile, value, source_count, updated_at)
                VALUES
                    (1, 10, 100, 'Emit 1108', 'Emit 1108', 'regional', 10, 100, 1, '2026-01-01'),
                    (2, 10, 100, 'Emit Same', 'Emit Same', 'regional', 10, 200, 1, '2026-01-01')
                """
            )
        )

    monkeypatch.setattr(app_db, "engine", engine)
    app_db._ensure_compatible_columns()
    app_db._ensure_percentile_source_identity()
    app_db._backfill_percentile_source_identity()

    with engine.connect() as conn:
        rows = {
            int(row.id): dict(row._mapping)
            for row in conn.execute(
                text(
                    """
                    SELECT id, competitor_price_list_id, source_type, source_key
                    FROM competitor_price_percentiles
                    ORDER BY id
                    """
                )
            )
        }

    assert rows[1]["competitor_price_list_id"] == 1
    assert rows[1]["source_type"] == "emit"
    assert rows[1]["source_key"] == "emit:1108"
    assert rows[2]["competitor_price_list_id"] is None
    assert rows[2]["source_key"] == ""


def test_emit_global_propagation_helper_is_disabled():
    db = _session()
    pf_reuse = PriceFormat(code="REUSE", name="Reuse")
    pf_reactivate = PriceFormat(code="REACT", name="Reactivate")
    pf_skip = PriceFormat(code="SKIP", name="Skip")
    db.add_all([pf_reuse, pf_reactivate, pf_skip])
    db.flush()
    emit_row = CompetitorPriceList(
        price_format_id=pf_reuse.id,
        source_type="provisor",
        source_key="emit:1108",
        display_name="Emit International 1108",
        supplier="Emit International 1108",
        branch_id="1108",
        branch_name="Emit International 1108",
        competitor_name="Emit International 1108",
        account_login="emit",
        last_refresh_status="success",
    )
    db.add(emit_row)
    db.flush()
    reuse = PriceFormatCompetitorAssignment(
        price_format_id=pf_reuse.id,
        competitor_price_list_id=emit_row.id,
        is_active=True,
        percentile_mode="multi_price_per_sku",
    )
    reactivate = PriceFormatCompetitorAssignment(
        price_format_id=pf_reactivate.id,
        competitor_price_list_id=emit_row.id,
        is_active=False,
        percentile_mode="",
    )
    skip = PriceFormatCompetitorAssignment(
        price_format_id=pf_skip.id,
        competitor_price_list_id=emit_row.id,
        is_active=False,
        percentile_mode="single_latest",
    )
    db.add_all([reuse, reactivate, skip])
    db.commit()

    result = propagate_emit_assignments_to_price_formats(db=db, emit_price_list_ids=[emit_row.id])
    db.commit()

    assert result.created_count == 0
    assert result.reused_assignment_ids == []
    assert result.reactivated_assignment_ids == []
    assert result.skipped_incompatible_assignment_ids == []
    db.refresh(reactivate)
    db.refresh(skip)
    assert reactivate.is_active is False
    assert reactivate.percentile_mode == ""
    assert skip.is_active is False
    assert skip.percentile_mode == "single_latest"


def test_new_price_format_does_not_get_active_emit_assignments_for_scheduler():
    db = _session()
    existing_pf = PriceFormat(code="OLD", name="Old")
    new_pf = PriceFormat(code="NEW", name="New")
    product = Product(code="SKU1", name="Product", cost=100, provisor_goods_id=1)
    db.add_all([existing_pf, new_pf, product])
    db.flush()
    emit_1108 = CompetitorPriceList(
        price_format_id=existing_pf.id,
        source_type="provisor",
        source_key="emit:1108",
        display_name="Emit International 1108",
        supplier="Emit International 1108",
        branch_id="1108",
        branch_code="1108",
        branch_name="Emit International 1108",
        competitor_name="Emit International 1108",
        external_price_list_id="1108",
        account_login="emit",
        last_refresh_status="success",
    )
    emit_1107 = CompetitorPriceList(
        price_format_id=existing_pf.id,
        source_type="provisor",
        source_key="emit:1107",
        display_name="Emit International 1107",
        supplier="Emit International 1107",
        branch_id="1107",
        branch_code="1107",
        branch_name="Emit International 1107",
        competitor_name="Emit International 1107",
        external_price_list_id="1107",
        account_login="emit",
        last_refresh_status="success",
    )
    non_emit = CompetitorPriceList(
        price_format_id=existing_pf.id,
        source_type="phcenter",
        source_key="phcenter:1",
        display_name="Regular competitor",
        supplier="Regular competitor",
        branch_name="Regular branch",
        competitor_name="Regular competitor",
        last_refresh_status="success",
    )
    db.add_all([emit_1108, emit_1107, non_emit])
    db.flush()
    db.add_all(
        [
            CompetitorPriceListItem(price_list_id=emit_1108.id, provisor_goods_id=1, filial_id=1108, name="A", distributor_price=100),
            CompetitorPriceListItem(price_list_id=emit_1108.id, provisor_goods_id=1, filial_id=1108, name="A", distributor_price=120),
            CompetitorPriceListItem(price_list_id=emit_1107.id, provisor_goods_id=1, filial_id=1107, name="A", distributor_price=200),
            CompetitorPriceListItem(price_list_id=emit_1107.id, provisor_goods_id=1, filial_id=1107, name="A", distributor_price=240),
            CompetitorPriceListItem(price_list_id=non_emit.id, provisor_goods_id=1, name="A", distributor_price=50),
            PriceFormatCompetitorAssignment(
                price_format_id=existing_pf.id,
                competitor_price_list_id=emit_1108.id,
                is_active=True,
                coefficient=1.25,
                percentile_mode="multi_price_per_sku",
                source_mode="regional-template",
            ),
        ]
    )
    db.commit()

    created = propagate_emit_assignments_to_new_price_format(db=db, price_format_id=int(new_pf.id))
    created_again = propagate_emit_assignments_to_new_price_format(db=db, price_format_id=int(new_pf.id))

    assert created == 0
    assert created_again == 0
    assignments = db.execute(
        select(PriceFormatCompetitorAssignment)
        .where(PriceFormatCompetitorAssignment.price_format_id == new_pf.id)
        .order_by(PriceFormatCompetitorAssignment.competitor_price_list_id.asc())
    ).scalars().all()
    assert assignments == []
    assert db.scalar(
        select(func.count(PriceFormatCompetitorAssignment.id))
        .where(PriceFormatCompetitorAssignment.price_format_id == new_pf.id)
        .where(PriceFormatCompetitorAssignment.competitor_price_list_id == non_emit.id)
    ) == 0

    result = _recalculate_percentiles_for_emit_rows(
        db,
        price_list_ids=[emit_1107.id],
        scope_to_price_list_ids=True,
    )

    assert int(new_pf.id) not in result["assigned_price_format_ids"]
    assert "NEW" not in result["summaries"]
    assert db.query(CompetitorPricePercentile).filter(
        CompetitorPricePercentile.price_format_id == new_pf.id
    ).count() == 0


def test_emit_fanout_refreshes_percentile_source_summaries_for_all_formats():
    db = _session()
    formats = [
        PriceFormat(code="003", name="003"),
        PriceFormat(code="004", name="004"),
        PriceFormat(code="005", name="005"),
        PriceFormat(code="007", name="007"),
        PriceFormat(code="IPL_012_001", name="IPL_012_001"),
        PriceFormat(code="IPL_012_002", name="IPL_012_002"),
    ]
    products = [
        Product(code="SKU-1", name="Product 1", cost=100, provisor_goods_id=101),
        Product(code="SKU-2", name="Product 2", cost=100, provisor_goods_id=102),
    ]
    db.add_all([*formats, *products])
    db.flush()
    emit_1106 = CompetitorPriceList(
        price_format_id=formats[0].id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_id="1106",
        branch_code="1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
        external_price_list_id="1106",
        account_login="emit",
        last_refresh_status="success",
    )
    db.add(emit_1106)
    db.flush()
    db.add_all(
        [
            CompetitorPriceListItem(price_list_id=emit_1106.id, provisor_goods_id=101, filial_id=1106, name="A", distributor_price=100),
            CompetitorPriceListItem(price_list_id=emit_1106.id, provisor_goods_id=101, filial_id=1106, name="A", distributor_price=120),
            CompetitorPriceListItem(price_list_id=emit_1106.id, provisor_goods_id=102, filial_id=1106, name="B", distributor_price=200),
            CompetitorPriceListItem(price_list_id=emit_1106.id, provisor_goods_id=102, filial_id=1106, name="B", distributor_price=240),
        ]
    )
    for pf in formats:
        db.add(
            PriceFormatCompetitorAssignment(
                price_format_id=pf.id,
                competitor_price_list_id=emit_1106.id,
                is_active=True,
                percentile_mode="multi_price_per_sku",
            )
        )

    stale_generated_at = datetime(2026, 8, 14, 10, 32, 5)
    for pf in formats[1:]:
        db.add(
            CompetitorPricePercentileSourceSummary(
                price_format_id=pf.id,
                source_type="emit",
                source_key="emit:1106",
                competitor_price_list_id=emit_1106.id,
                branch_name="Emit International 1106",
                competitor_name="Emit International 1106",
                percentile_scope="regional",
                percentile=10,
                sku_count=999,
                source_count=1720,
                generated_at=stale_generated_at,
                updated_at=stale_generated_at,
            )
        )
    db.commit()

    result = _recalculate_percentiles_for_emit_rows(
        db,
        price_list_ids=[emit_1106.id],
        scope_to_price_list_ids=True,
    )

    assert result["expensive_calculation_count"] == 1
    assert result["shared_result_reuse_count"] == 5
    assert result["skipped_duplicate_rebuilds"] == 5
    assert result["assigned_price_format_ids"] == [1, 2, 3, 4, 5, 6]

    rows = (
        db.execute(
            select(CompetitorPricePercentileSourceSummary)
            .where(CompetitorPricePercentileSourceSummary.source_key == "emit:1106")
            .where(CompetitorPricePercentileSourceSummary.percentile_scope == "regional")
            .where(CompetitorPricePercentileSourceSummary.percentile == 10)
            .order_by(CompetitorPricePercentileSourceSummary.price_format_id.asc())
        )
        .scalars()
        .all()
    )

    canonical_pf_id = global_emit_percentile_storage_price_format_id()
    canonical_rows = [row for row in rows if int(row.price_format_id) == canonical_pf_id]
    assert len(canonical_rows) == 1
    assert canonical_rows[0].generated_at is not None
    assert canonical_rows[0].generated_at > stale_generated_at
    assert int(canonical_rows[0].sku_count) == 2
    assert int(canonical_rows[0].source_count) == 2
    assert int(canonical_rows[0].competitor_price_list_id or 0) == int(emit_1106.id)

    for pf in formats:
        live_rows = [
            row
            for row in live_emit_percentile_source_summary_rows(db=db, price_format_id=int(pf.id))
            if row["source_key"] == "emit:1106"
            and row["percentile_scope"] == "regional"
            and int(row["percentile"]) == 10
        ]
        assert len(live_rows) == 1
        assert live_rows[0]["price_format_id"] == int(pf.id)
        assert int(live_rows[0]["sku_count"]) == 2
        assert int(live_rows[0]["source_count"]) == 2


def test_top_level_object_with_data_items_parsed_streaming(tmp_path):
    source = tmp_path / "emit_object.json"
    stage = tmp_path / "stage.sqlite"
    source.write_text(
        json.dumps(
            {
                "data": [
                    {"id": 1, "goodsId": 1, "distributorGoodsName": "A", "goodsPrice": 1},
                    {"id": 2, "goodsId": 2, "distributorGoodsName": "B", "goodsPrice": 2},
                ]
            }
        ),
        encoding="utf-8",
    )

    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )

    assert stats.input_rows == 2
    assert stage_row_count(stage) == 2


def test_suspicious_low_row_count_fails(tmp_path):
    source = tmp_path / "emit.ndjson"
    stage = tmp_path / "stage.sqlite"
    source.write_text(
        json.dumps({"id": 1, "goodsId": 1, "distributorGoodsName": "A", "goodsPrice": 1}) + "\n",
        encoding="utf-8",
    )

    try:
        parse_normalize_stage(
            source_path=source,
            stage_db_path=stage,
            filial_id=1106,
            filial_name="Emit",
            config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=100),
        )
    except RuntimeError as exc:
        assert "suspiciously low" in str(exc)
    else:
        raise AssertionError("Expected suspicious low row count failure")


def _mock_emit_provisor(monkeypatch, handler):
    from backend.app.services import provisor

    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(transport=transport, **kwargs))
    monkeypatch.setattr(provisor, "_tokens_by_key", {})
    monkeypatch.setattr(provisor, "_lock", asyncio.Lock())


def test_emit_download_routes_both_filials(monkeypatch, tmp_path):
    from backend.app.config import get_settings

    monkeypatch.setenv("PROVISOR_LOGIN", "existing-login")
    monkeypatch.setenv("PROVISOR_PASSWORD", "existing-password")
    monkeypatch.setenv("EMIT_AKTAU_PROVISOR_LOGIN", "aktau-login")
    monkeypatch.setenv("EMIT_AKTAU_PROVISOR_PASSWORD", "aktau-password")
    config = EmitConfig.from_settings(get_settings.__wrapped__())
    config.temp_dir = str(tmp_path)
    config.min_free_disk_gb = 0
    accounts = {
        "existing-login": ("existing-password", "1052"),
        "aktau-login": ("aktau-password", "1106"),
    }
    authenticated = []

    def serve(request):
        if request.url.path == "/Token/CreateAll":
            credentials = json.loads(request.content)
            login = credentials["login"]
            password, filial_id = accounts[login]
            assert credentials["password"] == password
            authenticated.append(filial_id)
            return httpx.Response(200, json={"accessToken": f"token-{filial_id}", "refreshToken": "refresh"})

        assert request.url.path == "/Price/GetByFilialId"
        filial_id = request.url.params["filialId"]
        assert request.headers["Authorization"] == f"Bearer token-{filial_id}"
        return httpx.Response(200, json=[{"filialId": int(filial_id)}])

    _mock_emit_provisor(monkeypatch, serve)

    async def download_both():
        for filial_id, name in [(1052, "Almaty"), (1106, "Aktau")]:
            path = await download_emit_filial(config=config, filial_id=filial_id, filial_name=name)
            assert json.loads(path.read_bytes()) == [{"filialId": filial_id}]

    asyncio.run(download_both())
    assert authenticated == ["1052", "1106"]


@pytest.mark.parametrize("login,password", [(None, None), ("aktau-login", None), (None, "aktau-password"), ("aktau-login", " ")])
def test_emit_aktau_requires_both_credentials(monkeypatch, tmp_path, login, password):
    def unexpected_request(request):
        pytest.fail("Incomplete Aktau credentials must fail before any Provisor request")

    _mock_emit_provisor(monkeypatch, unexpected_request)
    config = EmitConfig(
        temp_dir=str(tmp_path),
        provisor_login="existing-login",
        provisor_password="existing-password",
        aktau_provisor_login=login,
        aktau_provisor_password=password,
    )

    with pytest.raises(RuntimeError, match="filial 1106 requires EMIT_AKTAU_PROVISOR_LOGIN and EMIT_AKTAU_PROVISOR_PASSWORD"):
        asyncio.run(download_emit_filial(config=config, filial_id=1106, filial_name="Aktau"))

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("failure_stage", ["authentication", "download"])
def test_emit_provisor_errors_hide_response_bodies(monkeypatch, tmp_path, failure_stage):
    def serve(request):
        if request.url.path == "/Token/CreateAll" and failure_stage == "download":
            return httpx.Response(200, json={"accessToken": "aktau-token", "refreshToken": "refresh"})
        return httpx.Response(500, text="aktau-password aktau-token")

    _mock_emit_provisor(monkeypatch, serve)
    config = EmitConfig(
        temp_dir=str(tmp_path),
        min_free_disk_gb=0,
        aktau_provisor_login="aktau-login",
        aktau_provisor_password="aktau-password",
    )

    with pytest.raises(RuntimeError, match=f"filial 1106 .*{failure_stage} failed: HTTP 500$") as error:
        asyncio.run(download_emit_filial(config=config, filial_id=1106, filial_name="Aktau"))

    assert "aktau-password" not in str(error.value)
    assert "aktau-token" not in str(error.value)


def test_new_row_count_ratio_drop_fails_and_keeps_old_rows(tmp_path):
    db = _session()
    pf = _seed_format(db)
    old = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Old Emit",
    )
    db.add(old)
    db.flush()
    for index in range(10):
        db.add(CompetitorPriceListItem(price_list_id=old.id, name=f"Old {index}", distributor_price=10))
    db.commit()

    source = tmp_path / "emit.ndjson"
    stage = tmp_path / "stage.sqlite"
    source.write_text(
        json.dumps({"id": 1, "goodsId": 1, "distributorGoodsName": "A", "goodsPrice": 1}) + "\n",
        encoding="utf-8",
    )
    stats = parse_normalize_stage(
        source_path=source,
        stage_db_path=stage,
        filial_id=1106,
        filial_name="Emit",
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1),
    )

    try:
        replace_emit_price_list_from_staging(
            db=db,
            config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1, min_row_ratio=0.5),
            filial_id=1106,
            filial_name="Emit",
            staging_path=stage,
            stats=stats,
        )
    except RuntimeError as exc:
        assert "dropped below ratio" in str(exc)
        db.rollback()
    else:
        raise AssertionError("Expected row ratio validation failure")

    assert db.scalar(select(CompetitorPriceListItem).where(CompetitorPriceListItem.price_list_id == old.id).with_only_columns(func.count(CompetitorPriceListItem.id))) == 10


def test_temp_cleanup(tmp_path):
    files = [tmp_path / "emit_old.json", tmp_path / "emit_stage_old.sqlite", tmp_path / "emit_stage_old.sqlite-wal", tmp_path / "emit_stage_old.jsonl"]
    for old in files:
        old.write_text("{}", encoding="utf-8")
        old_time = old.stat().st_mtime - 48 * 3600
        os.utime(old, (old_time, old_time))

    assert cleanup_temp(EmitConfig(temp_dir=str(tmp_path), cleanup_temp_hours=24)) == len(files)
    assert all(not old.exists() for old in files)


def test_no_concurrent_emit_jobs():
    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))

    job, blocker, _token = worker.create_job(mode="selected", filial_ids=[1106])
    second, second_blocker, _ = worker.create_job(mode="selected", filial_ids=[1107])

    assert job is not None
    assert blocker is None
    assert second is None
    assert second_blocker is not None


def test_global_refresh_lock_blocks_emit_job_start():
    Session = _session_factory_static()
    with Session() as db:
        token = refresh_svc.new_owner_token()
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=token, source="provisor", requested_by="test") is True

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, blocker, owner_token = worker.create_job(mode="selected", filial_ids=[1106])

    assert job is None
    assert blocker is None
    assert owner_token is None


def test_emit_run_job_mixed_filials_finishes_partial_success(monkeypatch):
    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, _blocker, token = worker.create_job(mode="selected", filial_ids=[1106, 1107])
    assert job is not None

    async def fake_refresh_filial(*, job_id, filial_id, owner_token=None):
        if filial_id == 1106:
            return {"ok": True, "filial_id": filial_id, "price_list_id": 0, "duration_sec": 0.1}
        return {"ok": False, "filial_id": filial_id, "error": "download failed", "duration_sec": 0.1}

    monkeypatch.setattr(worker, "refresh_filial", fake_refresh_filial)

    asyncio.run(worker.run_job(int(job.id), owner_token=token))

    with Session() as db:
        saved = db.get(RefreshJob, int(job.id))
        assert saved.status == "partial_success"
        assert saved.processed_plk == 2
        assert saved.success_count == 1
        assert saved.failed_count == 1
        metadata = json.loads(saved.metadata_json)
        assert metadata["success"] == 1
        assert metadata["failed"] == 1
        assert metadata["refreshed_filials"] == [1106]


def test_emit_run_job_no_success_finishes_error(monkeypatch):
    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, _blocker, token = worker.create_job(mode="selected", filial_ids=[1106])
    assert job is not None

    async def fake_refresh_filial(*, job_id, filial_id, owner_token=None):
        return {"ok": False, "filial_id": filial_id, "error": "download failed", "duration_sec": 0.1}

    monkeypatch.setattr(worker, "refresh_filial", fake_refresh_filial)

    asyncio.run(worker.run_job(int(job.id), owner_token=token))

    with Session() as db:
        saved = db.get(RefreshJob, int(job.id))
        assert saved.status == "error"
        assert saved.processed_plk == 1
        assert saved.success_count == 0
        assert saved.failed_count == 1
        metadata = json.loads(saved.metadata_json)
        assert metadata["success"] == 0
        assert metadata["failed"] == 1


def test_emit_run_job_success_finishes_success(monkeypatch):
    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, _blocker, token = worker.create_job(mode="selected", filial_ids=[1106])
    assert job is not None

    async def fake_refresh_filial(*, job_id, filial_id, owner_token=None):
        return {"ok": True, "filial_id": filial_id, "price_list_id": 0, "duration_sec": 0.1}

    monkeypatch.setattr(worker, "refresh_filial", fake_refresh_filial)

    asyncio.run(worker.run_job(int(job.id), owner_token=token))

    with Session() as db:
        saved = db.get(RefreshJob, int(job.id))
        assert saved.status == "success"
        metadata = json.loads(saved.metadata_json)
        assert metadata["success"] == 1
        assert metadata["failed"] == 0


def test_emit_percentile_failure_finalizes_job_error(monkeypatch):
    import backend.app.services.emit_worker as emit_worker

    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, _blocker, token = worker.create_job(mode="selected", filial_ids=[1106])
    assert job is not None

    async def fake_refresh_filial(*, job_id, filial_id, owner_token=None):
        return {"ok": True, "filial_id": filial_id, "price_list_id": 123, "duration_sec": 0.1}

    def fail_percentiles(*_args, **_kwargs):
        raise RuntimeError("percentile boom")

    monkeypatch.setattr(worker, "refresh_filial", fake_refresh_filial)
    monkeypatch.setattr(emit_worker, "_recalculate_percentiles_for_emit_rows", fail_percentiles)

    asyncio.run(worker.run_job(int(job.id), owner_token=token))

    with Session() as db:
        saved = db.get(RefreshJob, int(job.id))
        assert saved.status == "error"
        assert saved.error_message == "percentile boom"
        metadata = json.loads(saved.metadata_json)
        assert metadata["percentile_rebuild"]["status"] == "failed"
        assert metadata["percentile_rebuild"]["error"] == "percentile boom"


def test_emit_percentile_failure_rolls_back_and_persists_error_status(monkeypatch):
    import backend.app.services.emit_worker as emit_worker

    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, _blocker, token = worker.create_job(mode="selected", filial_ids=[1106])
    assert job is not None

    async def fake_refresh_filial(*, job_id, filial_id, owner_token=None):
        return {"ok": True, "filial_id": filial_id, "price_list_id": 123, "duration_sec": 0.1}

    def fail_after_flush(db, **_kwargs):
        db.add(PriceFormat(code="ROLLBACK_MARKER", name="Rollback marker"))
        db.flush()
        raise RuntimeError("commit failed after percentile writes")

    monkeypatch.setattr(worker, "refresh_filial", fake_refresh_filial)
    monkeypatch.setattr(emit_worker, "_recalculate_percentiles_for_emit_rows", fail_after_flush)

    asyncio.run(worker.run_job(int(job.id), owner_token=token))

    with Session() as db:
        saved = db.get(RefreshJob, int(job.id))
        assert saved.status == "error"
        assert saved.error_message == "commit failed after percentile writes"
        assert db.scalar(select(func.count(PriceFormat.id)).where(PriceFormat.code == "ROLLBACK_MARKER")) == 0


def test_scheduled_emit_refresh_uses_worker_finalization(monkeypatch):
    import backend.app.main as main
    import backend.app.services.emit_worker as emit_worker

    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused", filial_ids=[1106]))

    async def fake_refresh_filial(*, job_id, filial_id, owner_token=None):
        return {"ok": True, "filial_id": filial_id, "price_list_id": 123, "duration_sec": 0.1}

    def fail_percentiles(*_args, **_kwargs):
        raise RuntimeError("scheduled percentile boom")

    monkeypatch.setattr(main, "SessionLocal", Session)
    monkeypatch.setattr(main, "_emit_worker", worker)
    monkeypatch.setattr(worker, "refresh_filial", fake_refresh_filial)
    monkeypatch.setattr(emit_worker, "_recalculate_percentiles_for_emit_rows", fail_percentiles)

    asyncio.run(main._start_emit_refresh_background(mode="all", requested_by="scheduler", run_inline=True))

    with Session() as db:
        saved = db.execute(select(RefreshJob).where(RefreshJob.source_type == "emit")).scalar_one()
        assert saved.requested_by == "scheduler"
        assert saved.status == "error"
        assert saved.error_message == "scheduled percentile boom"


def test_recent_emit_job_not_marked_stale():
    Session = _session_factory_static()
    with Session() as db:
        token = refresh_svc.new_owner_token()
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="running",
            started_at=datetime.utcnow(),
            heartbeat_at=datetime.utcnow(),
            metadata_json=json.dumps({"owner_token": token}),
        )
        db.add(job)
        db.commit()

        recovered = mark_stale_emit_jobs(db, config=EmitConfig(stale_timeout_seconds=60))
        db.refresh(job)

        assert recovered == []
        assert job.status == "running"


def test_stale_emit_job_marked_and_locks_released(tmp_path):
    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    with Session() as db:
        token = refresh_svc.new_owner_token()
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=token, source="emit", requested_by="test")
        assert refresh_svc.try_acquire_lock(
            db,
            name="emit_refresh",
            lock_type="refresh",
            owner_token=token,
            lease=refresh_svc.REFRESH_LOCK_LEASE,
        )
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="running",
            started_at=stale_time,
            heartbeat_at=stale_time,
            metadata_json=json.dumps({"owner_token": token}),
        )
        db.add(job)
        db.commit()

        recovered = mark_stale_emit_jobs(db, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))
        db.refresh(job)

        assert [row.id for row in recovered] == [job.id]
        assert job.status == "interrupted"
        assert job.finished_at is not None
        metadata = json.loads(job.metadata_json)
        assert set(metadata["locks_released"]) == {"emit_refresh", "competitor_refresh_global"}
        next_token = refresh_svc.new_owner_token()
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=next_token, source="emit", requested_by="test")


def test_stale_global_lock_not_released_when_owner_differs(tmp_path):
    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    with Session() as db:
        stale_token = refresh_svc.new_owner_token()
        live_token = refresh_svc.new_owner_token()
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=live_token, source="provisor", requested_by="test")
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="running",
            started_at=stale_time,
            heartbeat_at=stale_time,
            metadata_json=json.dumps({"owner_token": stale_token}),
        )
        db.add(job)
        db.commit()

        mark_stale_emit_jobs(db, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))

        next_token = refresh_svc.new_owner_token()
        assert not refresh_svc.try_acquire_global_refresh_lock(db, owner_token=next_token, source="emit", requested_by="test")


def test_emit_start_succeeds_after_stale_recovery(tmp_path):
    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    with Session() as db:
        token = refresh_svc.new_owner_token()
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=token, source="emit", requested_by="test")
        assert refresh_svc.try_acquire_lock(
            db,
            name="emit_refresh",
            lock_type="refresh",
            owner_token=token,
            lease=refresh_svc.REFRESH_LOCK_LEASE,
        )
        db.add(
            RefreshJob(
                source_type="emit",
                mode="selected",
                status="running",
                started_at=stale_time,
                heartbeat_at=stale_time,
                metadata_json=json.dumps({"owner_token": token}),
            )
        )
        db.commit()

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))
    job, blocker, owner_token = worker.create_job(mode="selected", filial_ids=[1106])

    assert job is not None
    assert blocker is None
    assert owner_token


def _seed_emit_job(db, *, status: str, owner_token: str | None = None, heartbeat_at: datetime | None = None) -> RefreshJob:
    job = RefreshJob(
        source_type="emit",
        mode="selected",
        status=status,
        started_at=heartbeat_at or datetime.utcnow(),
        heartbeat_at=heartbeat_at or datetime.utcnow(),
        metadata_json=json.dumps({"owner_token": owner_token} if owner_token else {}),
    )
    db.add(job)
    db.commit()
    return job


def test_interrupted_emit_job_does_not_block_new_refresh_after_restart():
    Session = _session_factory_static()
    stale_token = refresh_svc.new_owner_token()
    with Session() as db:
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=stale_token, source="emit", requested_by="test")
        assert refresh_svc.try_acquire_lock(
            db,
            name="emit_refresh",
            lock_type="refresh",
            owner_token=stale_token,
            lease=refresh_svc.REFRESH_LOCK_LEASE,
        )
        _seed_emit_job(db, status="interrupted", owner_token=stale_token)

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, blocker, owner_token = worker.create_job(mode="selected", filial_ids=[1106])

    assert job is not None
    assert blocker is None
    assert owner_token


def test_stale_emit_job_does_not_block_new_refresh():
    Session = _session_factory_static()
    with Session() as db:
        _seed_emit_job(db, status="stale")

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, blocker, owner_token = worker.create_job(mode="selected", filial_ids=[1106])

    assert job is not None
    assert blocker is None
    assert owner_token


def test_success_emit_job_does_not_block_new_refresh():
    Session = _session_factory_static()
    with Session() as db:
        _seed_emit_job(db, status="success")

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, blocker, owner_token = worker.create_job(mode="selected", filial_ids=[1106])

    assert job is not None
    assert blocker is None
    assert owner_token


def test_running_emit_job_rejects_new_refresh():
    Session = _session_factory_static()
    with Session() as db:
        running = _seed_emit_job(db, status="running")
        running_id = int(running.id)

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused", stale_timeout_seconds=60))
    job, blocker, owner_token = worker.create_job(mode="selected", filial_ids=[1106])

    assert job is None
    assert blocker is not None
    assert int(blocker.id) == running_id
    assert blocker.status == "running"
    assert owner_token is None


def test_backend_restart_after_interrupted_emit_job_allows_refresh():
    Session = _session_factory_static()
    stale_token = refresh_svc.new_owner_token()
    with Session() as db:
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=stale_token, source="emit", requested_by="manual")
        _seed_emit_job(db, status="interrupted", owner_token=stale_token)

    restarted_worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, blocker, owner_token = restarted_worker.create_job(mode="selected", filial_ids=[1106])

    assert job is not None
    assert blocker is None
    assert owner_token


def test_emit_heartbeat_uses_separate_session_and_renews_locks(tmp_path):
    Session = _session_factory_static()
    old_heartbeat = datetime.utcnow() - timedelta(seconds=30)
    token = refresh_svc.new_owner_token()
    with Session() as db:
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=token, source="emit", requested_by="test")
        assert refresh_svc.try_acquire_lock(
            db,
            name="emit_refresh",
            lock_type="refresh",
            owner_token=token,
            lease=refresh_svc.REFRESH_LOCK_LEASE,
        )
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="running",
            started_at=old_heartbeat,
            heartbeat_at=old_heartbeat,
            metadata_json=json.dumps({"owner_token": token}),
        )
        db.add(job)
        db.commit()
        job_id = int(job.id)

    ok = _emit_heartbeat_once(
        session_factory=Session,
        job_id=job_id,
        owner_token=token,
        config=EmitConfig(temp_dir=str(tmp_path), heartbeat_interval_seconds=1),
        message="beat",
    )

    assert ok is True
    with Session() as db:
        saved = db.get(RefreshJob, job_id)
        metadata = json.loads(saved.metadata_json)
        assert saved.heartbeat_at > old_heartbeat
        assert saved.message == "beat"
        assert metadata["owner_token"] == token
        assert metadata["worker_pid"]


def test_stale_recovery_race_recheck_keeps_fresh_job(monkeypatch, tmp_path):
    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    with Session() as db:
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="running",
            started_at=stale_time,
            heartbeat_at=stale_time,
            metadata_json=json.dumps({"owner_token": refresh_svc.new_owner_token()}),
        )
        db.add(job)
        db.commit()
        job_id = job.id

        def make_fresh(_job_id):
            db.execute(
                RefreshJob.__table__.update()
                .where(RefreshJob.id == job_id)
                .values(heartbeat_at=datetime.utcnow())
            )
            db.commit()

        monkeypatch.setattr("backend.app.services.emit_worker._emit_stale_recovery_before_mark_hook", make_fresh)
        recovered = mark_stale_emit_jobs(db, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))
        saved = db.get(RefreshJob, job_id)

        assert recovered == []
        assert saved.status == "running"


def test_stale_recovery_cleans_known_temp_files(tmp_path):
    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    temp_file = tmp_path / "emit_old.json"
    stage_file = tmp_path / "emit_stage_old.sqlite"
    temp_file.write_text("{}", encoding="utf-8")
    stage_file.write_text("db", encoding="utf-8")
    with Session() as db:
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="running",
            started_at=stale_time,
            heartbeat_at=stale_time,
            metadata_json=json.dumps(
                {
                    "owner_token": refresh_svc.new_owner_token(),
                    "temp_file_path": str(temp_file),
                    "stage_db_path": str(stage_file),
                }
            ),
        )
        db.add(job)
        db.commit()

        mark_stale_emit_jobs(db, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))
        db.refresh(job)
        metadata = json.loads(job.metadata_json)

        assert not temp_file.exists()
        assert not stage_file.exists()
        assert metadata["temp_cleanup"]["files_deleted"] == 2


def test_stale_recovery_cleanup_failure_does_not_block(monkeypatch, tmp_path):
    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    temp_file = tmp_path / "emit_old.json"
    temp_file.write_text("{}", encoding="utf-8")
    with Session() as db:
        token = refresh_svc.new_owner_token()
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=token, source="emit", requested_by="test")
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="running",
            started_at=stale_time,
            heartbeat_at=stale_time,
            metadata_json=json.dumps({"owner_token": token, "temp_file_path": str(temp_file)}),
        )
        db.add(job)
        db.commit()

        def fail_unlink(self):
            raise OSError("cannot delete")

        monkeypatch.setattr("pathlib.Path.unlink", fail_unlink)
        mark_stale_emit_jobs(db, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))
        db.refresh(job)
        metadata = json.loads(job.metadata_json)

        assert job.status == "interrupted"
        assert "competitor_refresh_global" in metadata["locks_released"]
        assert metadata["temp_cleanup"]["files_failed"] == [str(temp_file)]


def test_manual_emit_returns_409_when_provisor_active(monkeypatch):
    import backend.app.main as main

    Session = _session_factory_static()
    with Session() as db:
        job, _, token = refresh_svc.try_create_refresh_job(db, mode="selected", requested_by="test")
        assert job is not None and token is not None
        refresh_svc.start_job(db, job, total_accounts=1, total_plk=1, metadata={}, owner_token=token)

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    monkeypatch.setattr(main, "SessionLocal", Session)
    monkeypatch.setattr(main, "_emit_worker", worker)
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    try:
        client = TestClient(main.app)
        response = client.post("/api/emit/refresh/run-now", json={"mode": "selected", "filialIds": [1106]})
        assert response.status_code == 409
        assert "Provisor refresh is currently running" in response.json()["detail"]
    finally:
        main.app.dependency_overrides.clear()


def test_status_endpoint(monkeypatch):
    import backend.app.main as main

    Session = _session_factory_static()
    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir="unused"))
    job, _blocker, _token = worker.create_job(mode="selected", filial_ids=[1106])

    monkeypatch.setattr(main, "SessionLocal", Session)
    monkeypatch.setattr(main, "_emit_worker", worker)
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    try:
        client = TestClient(main.app)
        response = client.get("/api/emit/refresh/status")
        assert response.status_code == 200
        assert response.json()["source_type"] == "emit"
        assert response.json()["status"] == "pending"
        assert job is not None
    finally:
        main.app.dependency_overrides.clear()


def test_resolve_stale_endpoint_recovers_emit_job(monkeypatch, tmp_path):
    import backend.app.main as main

    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    token = refresh_svc.new_owner_token()
    with Session() as db:
        assert refresh_svc.try_acquire_global_refresh_lock(db, owner_token=token, source="emit", requested_by="test")
        assert refresh_svc.try_acquire_lock(
            db,
            name="emit_refresh",
            lock_type="refresh",
            owner_token=token,
            lease=refresh_svc.REFRESH_LOCK_LEASE,
        )
        db.add(
            RefreshJob(
                source_type="emit",
                mode="selected",
                status="running",
                started_at=stale_time,
                heartbeat_at=stale_time,
                metadata_json=json.dumps({"owner_token": token}),
            )
        )
        db.commit()

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))
    monkeypatch.setattr(main, "SessionLocal", Session)
    monkeypatch.setattr(main, "_emit_worker", worker)
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    try:
        client = TestClient(main.app)
        response = client.post("/api/emit/refresh/resolve-stale")
        assert response.status_code == 200
        payload = response.json()
        assert payload["recovered"] == 1
        assert set(payload["released_locks"]) == {"competitor_refresh_global", "emit_refresh"}

        second = client.post("/api/emit/refresh/resolve-stale")
        assert second.status_code == 200
        assert second.json()["recovered"] == 0
    finally:
        main.app.dependency_overrides.clear()


def test_status_endpoint_flags_stale_running_job(monkeypatch, tmp_path):
    import backend.app.main as main

    Session = _session_factory_static()
    stale_time = datetime.utcnow() - timedelta(seconds=120)
    with Session() as db:
        db.add(
            RefreshJob(
                source_type="emit",
                mode="selected",
                status="running",
                started_at=stale_time,
                heartbeat_at=stale_time,
                metadata_json=json.dumps({"owner_token": refresh_svc.new_owner_token()}),
            )
        )
        db.commit()

    worker = EmitWorker(session_factory=Session, config=EmitConfig(temp_dir=str(tmp_path), stale_timeout_seconds=60))
    monkeypatch.setattr(main, "SessionLocal", Session)
    monkeypatch.setattr(main, "_emit_worker", worker)
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    try:
        client = TestClient(main.app)
        response = client.get("/api/emit/refresh/status")
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "interrupted"
        assert payload["stale_reason"] == "stale_timeout"
    finally:
        main.app.dependency_overrides.clear()


def test_refresh_filial_returns_primitive_price_list_id_after_session_close(monkeypatch, tmp_path):
    Session = _session_factory_static()
    with Session() as db:
        db.add(PriceFormat(code="FMT", name="Format"))
        job = RefreshJob(
            source_type="emit",
            mode="selected",
            status="pending",
            total_plk=1,
            metadata_json=json.dumps({"filial_ids": [1106], "price_format_code": "FMT"}),
        )
        db.add(job)
        db.commit()
        job_id = int(job.id)

    async def fake_download_emit_filial(**_kwargs):
        source = tmp_path / "emit_download.ndjson"
        source.write_text(
            json.dumps(
                {
                    "id": 1,
                    "goodsId": 163571,
                    "distributorGoodsName": "A",
                    "distributorGoodsId": "SKU",
                    "goodsPrice": 8688.26,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return source

    monkeypatch.setattr("backend.app.services.emit_worker.download_emit_filial", fake_download_emit_filial)
    monkeypatch.setattr("backend.app.services.emit_worker._delete_stage_files", lambda _path: None)
    worker = EmitWorker(
        session_factory=Session,
        config=EmitConfig(temp_dir=str(tmp_path), min_free_disk_gb=0, min_final_rows=1, delete_temp_after_success=False),
    )

    result = asyncio.run(worker.refresh_filial(job_id=job_id, filial_id=1106))

    assert result["ok"] is True
    assert isinstance(result["price_list_id"], int)
    with Session() as db:
        saved = db.get(CompetitorPriceList, result["price_list_id"])
        assert saved is not None
        assert saved.source_key == "emit:1106"
