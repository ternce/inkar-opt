from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import backend.app.services.competitor_percentiles as competitor_percentiles_module
from backend.app.db import Base
from backend.app.deps import ROLE_ADMIN
from backend.app.models import (
    CompetitorPrice,
    CompetitorPriceList,
    CompetitorPriceListItem,
    CompetitorPricePercentile,
    CompetitorPricePercentileSourceSummary,
    PriceFormat,
    PriceFormatCompetitorAssignment,
    Product,
    Job,
    RegularCompetitorPricePercentile,
    RegularCompetitorPricePercentileSourceSummary,
)
from backend.app.services.competitor_percentiles import (
    MULTI_PRICE_PERCENTILE_MODE,
    REGULAR_COMPETITOR_SCOPE,
    _copy_emit_percentiles_postgresql_multi_target,
    recalculate_emit_percentiles_globally,
    recalculate_percentiles_for_price_lists,
)
from backend.app.services.percentile_preparation import (
    JOB_TYPE,
    enqueue_percentile_preparation,
    ensure_percentile_ready_for_generation,
    mark_percentile_preparation_ready_for_catalog,
    percentile_preparation_to_dict,
    run_percentile_preparation_job,
)
from backend.app.services.pricing import load_percentile_price_cache, resolve_percentile_prices_from_cache
from backend.app.services.competitors.percentiles.read_models import (
    list_percentile_product_rows,
    list_percentile_sources,
)
from backend.app.services.competitors.percentiles.sources import (
    PERCENTILE_SOURCE_COMPETITOR,
    PERCENTILE_SOURCE_EMIT,
    percentile_source_id,
)
from backend.app.services.competitor_price_lists import sync_selected_competitor_configs
from backend.app.services.competitor_source_config import emit_display_name
from backend.app.services.competitors.identity import canonical_regular_competitor_identity
from backend.app.services.competitor_read_models import (
    live_emit_percentile_source_summary_rows,
    live_price_list_item_counts,
    live_regular_percentile_source_summary_rows,
    refresh_emit_percentile_source_summaries,
    refresh_price_list_item_counters,
    refresh_regular_percentile_source_summaries,
)
from backend.app.services.emit_percentile_resolver import GLOBAL_EMIT_PERCENTILE_STORAGE_PRICE_FORMAT_ID, load_global_emit_percentile_rows


def _session_factory_static():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _override_admin(main):
    user = lambda: main.AppUser(id=1, username="admin", role=ROLE_ADMIN, is_active=True)
    main.app.dependency_overrides[main.get_current_user] = user
    main.app.dependency_overrides[main.require_write_access] = user


def _format(db, *, code: str = "FMT"):
    row = PriceFormat(code=code, name=code, branch="Aktau")
    db.add(row)
    db.flush()
    return row


def _product(db, *, code: str = "SKU-1", goods_id: int = 100):
    row = Product(code=code, name=f"Product {code}", provisor_goods_id=goods_id, cost=10)
    db.add(row)
    db.flush()
    return row


def _price_list(
    db,
    pf,
    *,
    source_key: str,
    branch: str = "Aktau",
    competitor: str = "Regular Provisor",
    account_id: str = "7",
    external_price_list_id: str | None = None,
):
    row = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key=source_key,
        display_name=f"{competitor} {source_key}",
        supplier=competitor,
        branch_name=branch,
        competitor_name=competitor,
        account_id=account_id,
        account_login=f"account-{account_id}",
        external_price_list_id=external_price_list_id or source_key.split(":")[-1],
    )
    db.add(row)
    db.flush()
    return row


def _assign(db, pf, price_list, *, active: bool = True, percentile_mode: str = ""):
    row = PriceFormatCompetitorAssignment(
        price_format_id=pf.id,
        competitor_price_list_id=price_list.id,
        is_active=active,
        percentile_mode=percentile_mode,
    )
    db.add(row)
    db.flush()
    return row


def _percentile_config_name(pf_id: int, source_key: str, competitor: str, pct: int = 10) -> str:
    source_id = percentile_source_id(
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
        price_format_id=pf_id,
        scope="global",
        source_key=source_key,
        region="",
        competitor=competitor,
        percentile=pct,
    )
    return f"percentile:{source_id}"


def _regular_percentile_config_name(pf_id: int, competitor_identity: str, competitor: str, pct: int = 10) -> str:
    source_id = percentile_source_id(
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
        price_format_id=pf_id,
        scope=REGULAR_COMPETITOR_SCOPE,
        source_key=competitor_identity,
        region="",
        competitor=competitor,
        percentile=pct,
    )
    return f"percentile:{source_id}"


def test_percentile_assignment_api_persists_coefficient_aliases_default_and_get(monkeypatch):
    from backend.app import main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="PCT-COEFFICIENT")
        pf_id = int(pf.id)
        db.commit()

    source_id = f"competitor:{pf_id}:regular_competitor:test-source::Test Competitor:p10"
    default_source_id = f"competitor:{pf_id}:regular_competitor:default-source::Default Competitor:p20"
    monkeypatch.setattr(main, "enqueue_percentile_preparation", lambda **_kwargs: {"status": "queued"})
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    _override_admin(main)
    try:
        client = TestClient(main.app)
        created = client.post(
            "/api/price-formats/PCT-COEFFICIENT/competitor-assignments",
            json={
                "sourceType": "percentile",
                "sourceId": source_id,
                "sourceName": "Test Competitor - P10",
                "priceCoefficient": 1.01,
                "coefficient": -1,
            },
        )
        assert created.status_code == 200
        with Session() as db:
            posted_coefficient = db.execute(
                select(CompetitorPrice.coefficient).where(CompetitorPrice.source_name == f"percentile:{source_id}")
            ).scalar_one()
        assert posted_coefficient == Decimal("1.010000")
        created_default = client.post(
            "/api/price-formats/PCT-COEFFICIENT/competitor-assignments",
            json={
                "sourceType": "percentile",
                "sourceId": default_source_id,
                "sourceName": "Default Competitor - P20",
            },
        )
        assert created_default.status_code == 200
        with Session() as db:
            default_coefficient = db.execute(
                select(CompetitorPrice.coefficient).where(
                    CompetitorPrice.source_name == f"percentile:{default_source_id}"
                )
            ).scalar_one()
        assert default_coefficient == Decimal("1.000000")
        updated = client.patch(
            f"/api/price-formats/PCT-COEFFICIENT/competitor-assignments/percentile:{source_id}",
            json={"priceCoefficient": 1.025, "active": True},
        )
        assert updated.status_code == 200
        with Session() as db:
            patched_coefficient = db.execute(
                select(CompetitorPrice.coefficient).where(CompetitorPrice.source_name == f"percentile:{source_id}")
            ).scalar_one()
        assert patched_coefficient == Decimal("1.025000")
        updated_legacy = client.patch(
            f"/api/price-formats/PCT-COEFFICIENT/competitor-assignments/percentile:{source_id}",
            json={"coefficient": 0.99, "active": True},
        )
        assert updated_legacy.status_code == 200
        with Session() as db:
            legacy_coefficient = db.execute(
                select(CompetitorPrice.coefficient).where(CompetitorPrice.source_name == f"percentile:{source_id}")
            ).scalar_one()
        assert legacy_coefficient == Decimal("0.990000")
        assignments = client.get("/api/price-formats/PCT-COEFFICIENT/competitor-assignments")
    finally:
        main.app.dependency_overrides.clear()

    assert assignments.status_code == 200
    with Session() as db:
        saved = db.execute(
            select(CompetitorPrice).where(CompetitorPrice.source_name == f"percentile:{source_id}")
        ).scalar_one()
        saved_default = db.execute(
            select(CompetitorPrice).where(CompetitorPrice.source_name == f"percentile:{default_source_id}")
        ).scalar_one()
        assert saved.coefficient == Decimal("0.990000")
        assert saved_default.coefficient == Decimal("1.000000")
    rows = {row["sourceId"]: row for row in assignments.json() if row["assignmentKind"] == "percentile_config"}
    assert rows[source_id]["coefficient"] == pytest.approx(0.99)
    assert rows[default_source_id]["coefficient"] == pytest.approx(1.0)


def test_percentile_assignment_api_rejects_invalid_price_coefficient(monkeypatch):
    from backend.app import main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="PCT-INVALID-COEFFICIENT")
        pf_id = int(pf.id)
        source_id = f"competitor:{pf_id}:regular_competitor:test-source::Test Competitor:p10"
        db.add(
            CompetitorPrice(
                price_format_id=pf.id,
                product_id=None,
                source_name=f"percentile:{source_id}",
                supplier="Test Competitor - P10",
                coefficient=1.01,
            )
        )
        db.commit()

    monkeypatch.setattr(main, "enqueue_percentile_preparation", lambda **_kwargs: {"status": "queued"})
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    _override_admin(main)
    try:
        response = TestClient(main.app).patch(
            f"/api/price-formats/PCT-INVALID-COEFFICIENT/competitor-assignments/percentile:{source_id}",
            json={"priceCoefficient": 0, "active": True},
        )
    finally:
        main.app.dependency_overrides.clear()

    assert response.status_code == 400
    assert response.json()["detail"] == "priceCoefficient must be between 0.01 and 100"
    with Session() as db:
        saved = db.execute(
            select(CompetitorPrice).where(CompetitorPrice.source_name == f"percentile:{source_id}")
        ).scalar_one()
        assert saved.coefficient == Decimal("1.010000")


def _add_emit_offers(db, product, price_list, prices):
    db.add_all(
        CompetitorPriceListItem(
            price_list_id=price_list.id,
            product_id=product.id,
            provisor_goods_id=product.provisor_goods_id,
            name=product.name,
            distributor_price=price,
        )
        for price in prices
    )


def _publish_global_emit_fixture(db, product, price_list):
    from backend.app.services.competitor_percentiles import recalculate_emit_percentiles_globally
    from backend.app.models import CompetitorMatchDependencyRevision
    from backend.app.services.matching_cache.dependencies import PRODUCT_CATALOG

    db.add(CompetitorMatchDependencyRevision(id=1, scope_type=PRODUCT_CATALOG, scope_key="global", revision=1))
    _add_emit_offers(db, product, price_list, (85, 90, 95, 100, 110, 117, 125, 130, 135, 140, 145))
    recalculate_emit_percentiles_globally(db=db, source_price_list_ids=[price_list.id])
    db.commit()


def _global_emit_fixture(db):
    canonical = PriceFormat(id=GLOBAL_EMIT_PERCENTILE_STORAGE_PRICE_FORMAT_ID, code="PF4", name="PF4", branch="Aktau")
    target = PriceFormat(id=27, code="PF27", name="PF27", branch="Aktau", competitor_price_mode="percentile", percentile_number=40)
    other = PriceFormat(id=28, code="PF28", name="PF28", branch="Aktau", competitor_price_mode="percentile", percentile_number=40)
    product = Product(code="SKU-GLOBAL", name="Global Emit Product", provisor_goods_id=1106001, cost=100)
    db.add_all([canonical, target, other, product])
    db.flush()
    price_list = CompetitorPriceList(
        price_format_id=None,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
        branch_id="1106",
        external_price_list_id="1106",
    )
    db.add(price_list)
    db.flush()
    _assign(db, target, price_list, active=True, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    db.add(
        CompetitorPrice(
            price_format_id=target.id,
            product_id=None,
            source_name=_emit_percentile_config_name(
                int(target.id),
                "emit:1106",
                "Emit International 1106",
                "Emit International 1106",
                40,
            ),
            supplier="Emit International 1106 P40",
            coefficient=1.0,
        )
    )
    for pct, value in [(10, 90), (20, 95), (30, 100), (40, 110), (60, 125)]:
        db.add(
            CompetitorPricePercentile(
                price_format_id=canonical.id,
                product_id=product.id,
                competitor_price_list_id=price_list.id,
                source_type="provisor",
                source_key="emit:1106",
                branch_name="Emit International 1106",
                competitor_name="Emit International 1106",
                percentile_scope="regional",
                percentile=pct,
                value=value,
                source_count=7,
                price_count=7,
                used_price_count=7,
                status="Calculated",
            )
        )
    db.commit()
    return canonical, target, other, product, price_list


def _normalized_global_emit_fixture(db, *, saved_source_name: str | None = None):
    display = emit_display_name(1106)
    canonical = PriceFormat(id=GLOBAL_EMIT_PERCENTILE_STORAGE_PRICE_FORMAT_ID, code="PF4", name="PF4", branch="Aktau")
    target = PriceFormat(id=27, code="PF27", name="PF27", branch="Aktau", competitor_price_mode="percentile", percentile_number=40)
    product = Product(code="SKU-GLOBAL", name="Global Emit Product", provisor_goods_id=1106001, cost=100)
    db.add_all([canonical, target, product])
    db.flush()
    price_list = CompetitorPriceList(
        price_format_id=None,
        source_type="provisor",
        source_key="emit:1106",
        display_name=display,
        supplier=display,
        branch_name=display,
        competitor_name=display,
        branch_id="1106",
        external_price_list_id="1106",
    )
    db.add(price_list)
    db.flush()
    _assign(db, target, price_list, active=True, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    db.add(
        CompetitorPrice(
            price_format_id=target.id,
            product_id=None,
            source_name=saved_source_name
            or _emit_percentile_config_name(int(target.id), "emit:1106", display, display, 40),
            supplier=f"{display} P40",
            coefficient=1.0,
        )
    )
    for pct, value in [(10, 90), (20, 95), (30, 100), (40, 110), (60, 125)]:
        db.add(
            CompetitorPricePercentile(
                price_format_id=canonical.id,
                product_id=product.id,
                competitor_price_list_id=price_list.id,
                source_type="provisor",
                source_key="emit:1106",
                branch_name=display,
                competitor_name=display,
                percentile_scope="regional",
                percentile=pct,
                value=value,
                source_count=7,
                price_count=7,
                used_price_count=7,
                status="Calculated",
            )
        )
    db.commit()
    return canonical, target, product, price_list


def test_global_emit_resolver_reads_pf4_rows_for_assigned_target_without_fanout():
    db = _session()
    _canonical, target, other, product, _price_list = _global_emit_fixture(db)
    _publish_global_emit_fixture(db, product, _price_list)

    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == target.id).count() == 0

    cache = load_percentile_price_cache(db, int(target.id))
    resolved = resolve_percentile_prices_from_cache(cache, int(product.id), percentile_number=40)

    assert [(float(price), source) for price, source in resolved.prices] == [
        (
            110.0,
            _emit_percentile_config_name(
                int(target.id),
                "emit:1106",
                "Emit International 1106",
                "Emit International 1106",
                40,
            ),
        )
    ]
    assert load_percentile_price_cache(db, int(other.id)) == {}


def test_pricing_percentile_cache_targets_requested_products_and_preserves_results():
    db = _session()
    canonical, target, _other, requested_product, first_price_list = _global_emit_fixture(db)
    second_price_list = _price_list(
        db,
        canonical,
        source_key="emit:1108",
        branch="Emit International 1108",
        competitor="Emit International 1108",
        account_id="1108",
    )
    _assign(db, target, second_price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    db.add(
        CompetitorPrice(
            price_format_id=target.id,
            product_id=None,
            source_name=_emit_percentile_config_name(
                int(target.id),
                "emit:1108",
                "Emit International 1108",
                "Emit International 1108",
                40,
            ),
            supplier="Emit International 1108 P40",
            coefficient=1.0,
        )
    )
    _add_emit_offers(db, requested_product, first_price_list, (110,))
    _add_emit_offers(db, requested_product, second_price_list, (105,))

    unrelated_products = [
        Product(
            id=10_000 + index,
            code=f"SKU-PERCENTILE-BULK-{index}",
            name=f"Bulk percentile product {index}",
            provisor_goods_id=2_000_000 + index,
            cost=100,
        )
        for index in range(1_200)
    ]
    db.add_all(unrelated_products)
    db.flush()
    missing_product = unrelated_products[0]
    included_product = unrelated_products[1]
    for product in unrelated_products[1:]:
        _add_emit_offers(db, product, first_price_list, (110,))

    competitor_percentiles_module.recalculate_emit_percentiles_globally(
        db=db, source_price_list_ids=[first_price_list.id, second_price_list.id],
    )
    db.commit()

    full_cache = load_percentile_price_cache(db, int(target.id))
    expected = resolve_percentile_prices_from_cache(full_cache, int(requested_product.id), percentile_number=40)
    statements: list[str] = []

    def capture_percentile_select(_conn, _cursor, statement, _parameters, _context, _executemany):
        normalized = statement.lower()
        # Verification hashes the complete publication. Only the projection
        # query has to restrict the requested product IDs.
        if normalized.lstrip().startswith("select competitor_price_percentiles.id,") and "source_count" not in normalized:
            statements.append(normalized)

    event.listen(db.get_bind(), "before_cursor_execute", capture_percentile_select)
    try:
        requested_ids = {int(requested_product.id), int(included_product.id), int(missing_product.id)}
        targeted_cache = load_percentile_price_cache(db, int(target.id), product_ids=requested_ids)
        repeated_cache = load_percentile_price_cache(db, int(target.id), product_ids=requested_ids)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture_percentile_select)

    actual = resolve_percentile_prices_from_cache(targeted_cache, int(requested_product.id), percentile_number=40)
    repeated = resolve_percentile_prices_from_cache(repeated_cache, int(requested_product.id), percentile_number=40)
    assert actual == expected
    assert repeated == expected
    assert len(actual.prices) == 2
    assert set(targeted_cache) == {int(requested_product.id), int(included_product.id)}
    assert len(full_cache) == 1_200
    assert sum(len(entries) for buckets in full_cache.values() for entries in buckets.values()) == 6_005
    assert sum(len(entries) for buckets in targeted_cache.values() for entries in buckets.values()) == 15
    assert any("product_id in" in statement for statement in statements)
    assert all("product_id in" in statement or "where 0 = 1" in statement for statement in statements)
    assert all("source_count" not in statement and "status" not in statement for statement in statements)


def test_global_emit_saved_legacy_source_name_resolves_after_display_normalization():
    db = _session()
    display = emit_display_name(1106)
    legacy_source_name = _emit_percentile_config_name(
        27,
        "emit:1106",
        "Emit International 1106",
        "Emit International 1106",
        40,
    )
    _canonical, target, product, price_list = _normalized_global_emit_fixture(db, saved_source_name=legacy_source_name)
    _publish_global_emit_fixture(db, product, price_list)

    cache = load_percentile_price_cache(db, int(target.id))
    resolved = resolve_percentile_prices_from_cache(cache, int(product.id), percentile_number=40)

    assert price_list.source_key == "emit:1106"
    assert price_list.branch_id == "1106"
    assert price_list.external_price_list_id == "1106"
    assert price_list.branch_name == display
    assert [(float(price), source) for price, source in resolved.prices] == [(110.0, legacy_source_name)]


def test_global_emit_saved_normalized_source_name_resolves_after_display_normalization():
    db = _session()
    display = emit_display_name(1106)
    normalized_source_name = _emit_percentile_config_name(27, "emit:1106", display, display, 40)
    _canonical, target, product, _price_list = _normalized_global_emit_fixture(db, saved_source_name=normalized_source_name)
    _publish_global_emit_fixture(db, product, _price_list)

    cache = load_percentile_price_cache(db, int(target.id))
    resolved = resolve_percentile_prices_from_cache(cache, int(product.id), percentile_number=40)

    assert [(float(price), source) for price, source in resolved.prices] == [(110.0, normalized_source_name)]


def test_global_emit_saved_source_name_aliases_do_not_leak_wrong_identity():
    db = _session()
    display = emit_display_name(1106)
    legacy_source_name = _emit_percentile_config_name(
        27,
        "emit:1106",
        "Emit International 1106",
        "Emit International 1106",
        40,
    )
    canonical, target, product, price_list = _normalized_global_emit_fixture(db, saved_source_name=legacy_source_name)
    _publish_global_emit_fixture(db, product, price_list)
    for source_key, branch, competitor, value in [
        ("emit:1106", "Wrong Branch", display, 777),
        ("emit:1106", display, "Wrong Competitor", 888),
        ("emit:1108", display, display, 999),
    ]:
        db.add(
            CompetitorPricePercentile(
                price_format_id=canonical.id,
                product_id=product.id,
                competitor_price_list_id=price_list.id,
                source_type="provisor",
                source_key=source_key,
                branch_name=branch,
                competitor_name=competitor,
                percentile_scope="regional",
                percentile=40,
                value=value,
                source_count=1,
                price_count=1,
                used_price_count=1,
                status="Calculated",
            )
        )
    db.commit()

    cache = load_percentile_price_cache(db, int(target.id))
    resolved = resolve_percentile_prices_from_cache(cache, int(product.id), percentile_number=40)

    assert resolved.prices == []


def test_global_emit_resolver_regional_rows_require_branch_and_competitor_with_source_key():
    db = _session()
    canonical, target, other, product, price_list = _global_emit_fixture(db)

    def add_row(*, source_key: str | None, branch: str, competitor: str, scope: str, value: int) -> None:
        db.add(
            CompetitorPricePercentile(
                price_format_id=canonical.id,
                product_id=product.id,
                competitor_price_list_id=price_list.id,
                source_type="provisor",
                source_key=source_key,
                branch_name=branch,
                competitor_name=competitor,
                percentile_scope=scope,
                percentile=40,
                value=value,
                source_count=1,
                price_count=1,
                used_price_count=1,
                status="Calculated",
            )
        )

    add_row(
        source_key="emit:1106",
        branch="Wrong Branch",
        competitor="Emit International 1106",
        scope="regional",
        value=777,
    )
    add_row(
        source_key="emit:1106",
        branch="Emit International 1106",
        competitor="Wrong Competitor",
        scope="regional",
        value=888,
    )
    add_row(
        source_key="emit:1106",
        branch="Wrong Branch",
        competitor="Wrong Competitor",
        scope="regional",
        value=666,
    )
    add_row(
        source_key="emit:1108",
        branch="Emit International 1108",
        competitor="Emit International 1108",
        scope="regional",
        value=999,
    )
    add_row(
        source_key="",
        branch="Emit International 1106",
        competitor="Emit International 1106",
        scope="regional",
        value=115,
    )
    add_row(
        source_key="emit:1106",
        branch="Kazakhstan",
        competitor="Emit International 1106",
        scope="kazakhstan",
        value=333,
    )
    db.commit()

    rows = load_global_emit_percentile_rows(db=db, target_price_format_id=int(target.id), require_value=True)
    regional_values = sorted(
        int(row.value)
        for row in rows
        if row.percentile_scope == "regional"
        and row.branch_name == "Emit International 1106"
        and row.competitor_name == "Emit International 1106"
    )
    leaked_values = {
        int(row.value)
        for row in rows
        if row.percentile_scope == "regional"
        and (row.branch_name != "Emit International 1106" or row.competitor_name != "Emit International 1106")
    }
    kazakhstan_values = [
        int(row.value)
        for row in rows
        if row.percentile_scope == "kazakhstan"
    ]

    assert regional_values == [90, 95, 100, 110, 115, 125]
    assert leaked_values == set()
    assert kazakhstan_values == [333]
    assert load_global_emit_percentile_rows(db=db, target_price_format_id=int(other.id), require_value=True) == []


def test_global_emit_read_models_use_target_pf_ids_and_do_not_leak_unassigned_sources():
    db = _session()
    _canonical, target, other, _product, _price_list = _global_emit_fixture(db)

    sources = list_percentile_sources(db=db, price_format_code=str(target.code), percentile_source=PERCENTILE_SOURCE_EMIT)
    source_ids = {row["id"] for row in sources}
    assert _emit_percentile_config_name(
        int(target.id),
        "emit:1106",
        "Emit International 1106",
        "Emit International 1106",
        40,
    ).removeprefix("percentile:") in source_ids
    assert {row["priceFormatId"] for row in sources} == {int(target.id)}
    assert list_percentile_sources(db=db, price_format_code=str(other.code), percentile_source=PERCENTILE_SOURCE_EMIT) == []

    rows = list_percentile_product_rows(
        db=db,
        price_format_code=str(target.code),
        region="Emit International 1106",
        competitor="Emit International 1106",
        source_key="emit:1106",
        percentile_source=PERCENTILE_SOURCE_EMIT,
    )
    assert rows["summary"]["productsWithPercentile"] == 1
    assert rows["items"][0]["percentiles"]["40"] == 110.0


def test_global_emit_percentile_preparation_counts_pf4_rows_for_target():
    db = _session()
    _canonical, target, _other, _product, _price_list = _global_emit_fixture(db)
    _publish_global_emit_fixture(db, _product, _price_list)

    ready = mark_percentile_preparation_ready_for_catalog(
        db=db,
        price_format_ids=[int(target.id)],
        reason="global_emit_resolver_test",
    )
    status = percentile_preparation_to_dict(db, int(target.id))

    assert ready == 1
    assert status["status"] == "ready"
    assert status["rowsCount"] == 10  # Five regional and five national rows.


def _emit_percentile_config_name(pf_id: int, source_key: str, region: str, competitor: str, pct: int = 10) -> str:
    source_id = percentile_source_id(
        percentile_source=PERCENTILE_SOURCE_EMIT,
        price_format_id=pf_id,
        scope="regional",
        source_key=source_key,
        region=region,
        competitor=competitor,
        percentile=pct,
    )
    return f"percentile:{source_id}"


class _FakeDialect:
    name = "postgresql"


class _FakeBind:
    dialect = _FakeDialect()


class _FakeResult:
    def __init__(self, *, rows=None, scalar_value=None, rowcount=0):
        self._rows = rows or []
        self._scalar_value = scalar_value
        self.rowcount = rowcount

    def mappings(self):
        return self

    def __iter__(self):
        return iter(self._rows)

    def one(self):
        return self._rows[0]

    def scalar(self):
        return self._scalar_value


class _FakePostgresFanoutSession:
    def __init__(self, *, canonical_rows=2, targets=(5, 6), actual_rows=None):
        self.bind = _FakeBind()
        self.canonical_rows = canonical_rows
        self.targets = list(targets)
        self.actual_rows = canonical_rows * len(self.targets) if actual_rows is None else actual_rows
        self.statements: list[str] = []
        self.target_rows: list[dict] = []
        self.source_rows: list[dict] = []

    def get_bind(self):
        return self.bind

    def execute(self, statement, params=None):
        sql = str(statement)
        normalized = " ".join(sql.split()).lower()
        self.statements.append(sql)
        if "insert into tmp_emit_percentile_fanout_targets" in normalized:
            self.target_rows.extend(params or [])
            return _FakeResult(rowcount=len(params or []))
        if "insert into tmp_emit_percentile_fanout_sources" in normalized:
            self.source_rows.extend(params or [])
            return _FakeResult(rowcount=len(params or []))
        if "select cpp.price_format_id, count(cpp.id) as rows_before" in normalized:
            return _FakeResult(rows=[{"price_format_id": target_id, "rows_before": 1} for target_id in self.targets])
        if "with deleted as" in normalized:
            return _FakeResult(rows=[{"price_format_id": target_id, "rows_deleted": 1} for target_id in self.targets])
        if "insert into competitor_price_percentiles" in normalized and "cross join tmp_emit_percentile_fanout_targets" in normalized:
            return _FakeResult(rowcount=self.canonical_rows * len(self.targets))
        if "insert into competitor_price_percentile_source_summaries" in normalized:
            return _FakeResult(rowcount=len(self.targets))
        if "select count(cpp.id)" in normalized and "cpp.price_format_id = :source_price_format_id" in normalized:
            return _FakeResult(scalar_value=self.canonical_rows)
        if "select count(cpp.id)" in normalized and "join tmp_emit_percentile_fanout_targets" in normalized:
            return _FakeResult(scalar_value=self.actual_rows)
        if "select t.target_price_format_id as price_format_id, count(cpp.id) as rows_after" in normalized:
            return _FakeResult(rows=[{"price_format_id": target_id, "rows_after": self.canonical_rows} for target_id in self.targets])
        if "(select count(*) from products) as products_processed" in normalized:
            return _FakeResult(rows=[{"products_processed": 6340, "products_with_competitors": 1888}])
        return _FakeResult()


def test_assignment_summary_counts_only_active_physical_plk_rows():
    import backend.app.main as main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="COUNT")
        product = _product(db)
        percentile_sources = []
        for idx in range(6):
            source_key = f"7:{300 + idx}"
            competitor = f"Competitor {idx + 1}"
            price_list = _price_list(db, pf, source_key=source_key, competitor=competitor)
            _assign(
                db,
                pf,
                price_list,
                percentile_mode=MULTI_PRICE_PERCENTILE_MODE if idx < 3 else "",
            )
            if idx < 3:
                identity = competitor.casefold()
                percentile_sources.append((identity, competitor, price_list.id))
                db.add(
                    RegularCompetitorPricePercentile(
                        competitor_identity=identity,
                        competitor_name=competitor,
                        product_id=product.id,
                        percentile=10,
                        value=Decimal("100.00"),
                        source_count=1,
                        sample_count=1,
                    )
                )
        db.flush()
        refresh_regular_percentile_source_summaries(
            db=db,
            competitor_identities={source_key for source_key, _competitor, _price_list_id in percentile_sources},
        )
        for source_key, competitor, _price_list_id in percentile_sources:
            db.add(
                CompetitorPrice(
                    price_format_id=pf.id,
                    source_name=_regular_percentile_config_name(pf.id, source_key, competitor),
                    supplier=competitor,
                    coefficient=1,
                )
            )
        db.commit()

    main.app.dependency_overrides[main.get_db] = lambda: Session()
    _override_admin(main)
    try:
        response = TestClient(main.app).get("/api/price-formats/COUNT/competitor-assignments?include_summary=1")
    finally:
        main.app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["activePhysicalPlkCount"] == 6
    assert payload["summary"]["percentileSourceCount"] == 3
    assert payload["summary"]["totalRowsCount"] == 9
    assert sum(1 for row in payload["items"] if row["assignmentKind"] == "physical") == 6
    assert sum(1 for row in payload["items"] if row["assignmentKind"] == "percentile_config") == 3


def test_regular_percentile_sources_reuse_assigned_identity_lookup():
    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="REG-QCOUNT")
        product = _product(db)
        price_list = _price_list(db, pf, source_key="7:401", competitor="Amanat")
        _assign(db, pf, price_list)
        identity = canonical_regular_competitor_identity("Amanat")
        db.add(
            RegularCompetitorPricePercentile(
                competitor_identity=identity,
                competitor_name="Amanat",
                product_id=product.id,
                percentile=10,
                value=Decimal("100.00"),
                source_count=1,
                sample_count=1,
            )
        )
        refresh_regular_percentile_source_summaries(db=db, competitor_identities={identity})
        db.commit()

        assignment_lookup_count = 0

        def count_assignment_lookup(_conn, _cursor, statement, _parameters, _context, _executemany):
            nonlocal assignment_lookup_count
            normalized = " ".join(str(statement).lower().split())
            if "from competitor_price_lists" in normalized and "price_format_competitor_assignments" in normalized:
                assignment_lookup_count += 1

        event.listen(db.bind, "before_cursor_execute", count_assignment_lookup)
        try:
            sources = list_percentile_sources(
                db=db,
                price_format_code=pf.code,
                percentile_source=PERCENTILE_SOURCE_COMPETITOR,
                include_ineligible=True,
            )
        finally:
            event.remove(db.bind, "before_cursor_execute", count_assignment_lookup)

    assert len(sources) == 1
    assert assignment_lookup_count == 1


def test_emit_only_assignment_does_not_load_regular_percentile_sources():
    import backend.app.main as main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="EMIT-ONLY")
        product = _product(db)
        price_list = CompetitorPriceList(
            price_format_id=pf.id,
            source_type="emit",
            source_key="emit:branch-1",
            display_name="Emit Aktau",
            supplier="Emit",
            branch_name="Aktau",
            competitor_name="Emit",
            external_price_list_id="branch-1",
        )
        db.add(price_list)
        db.flush()
        _assign(db, pf, price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
        source_id = percentile_source_id(
            percentile_source=PERCENTILE_SOURCE_EMIT,
            price_format_id=pf.id,
            scope="regional",
            source_key=price_list.source_key,
            region="Aktau",
            competitor="Emit",
            percentile=10,
        )
        db.add(
            CompetitorPricePercentile(
                price_format_id=pf.id,
                product_id=product.id,
                competitor_price_list_id=price_list.id,
                source_type="emit",
                source_key=price_list.source_key,
                branch_name="Aktau",
                competitor_name="Emit",
                percentile_scope="regional",
                percentile=10,
                value=Decimal("100.00"),
                source_count=1,
            )
        )
        db.add(
            CompetitorPrice(
                price_format_id=pf.id,
                source_name=f"percentile:{source_id}",
                supplier="Emit",
                coefficient=1,
            )
        )
        refresh_emit_percentile_source_summaries(db=db, price_format_id=pf.id)
        db.commit()

    regular_query_count = 0

    def count_regular_queries(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal regular_query_count
        if "regular_competitor_price_percentiles" in str(statement).lower():
            regular_query_count += 1

    engine = Session.kw["bind"]
    event.listen(engine, "before_cursor_execute", count_regular_queries)
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    _override_admin(main)
    try:
        response = TestClient(main.app).get("/api/price-formats/EMIT-ONLY/competitor-assignments?include_summary=1")
    finally:
        main.app.dependency_overrides.clear()
        event.remove(engine, "before_cursor_execute", count_regular_queries)

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["activePhysicalPlkCount"] == 1
    assert payload["summary"]["percentileSourceCount"] == 1
    assert regular_query_count == 0


def test_price_list_counters_match_live_aggregate_semantics():
    db = _session()
    pf = _format(db, code="COUNT-LIVE")
    product = _product(db)
    price_list = _price_list(db, pf, source_key="7:501", competitor="Amanat")
    rows = [
        CompetitorPriceListItem(price_list_id=price_list.id, product_id=product.id, distributor_price=Decimal("10")),
        CompetitorPriceListItem(price_list_id=price_list.id, provisor_goods_id=100, distributor_price=Decimal("20")),
        CompetitorPriceListItem(price_list_id=price_list.id, matched_sku="SKU-1", distributor_price=Decimal("30")),
        CompetitorPriceListItem(price_list_id=price_list.id, distributor_goods_id="D-1", distributor_price=Decimal("40")),
        CompetitorPriceListItem(price_list_id=price_list.id, distributor_goods_id="D-2", distributor_price=Decimal("0")),
        CompetitorPriceListItem(price_list_id=price_list.id, distributor_goods_id="D-3", distributor_price=Decimal("-1")),
        CompetitorPriceListItem(price_list_id=price_list.id, distributor_goods_id="D-4", distributor_price=None),
        CompetitorPriceListItem(price_list_id=price_list.id, distributor_price=Decimal("50")),
    ]
    db.add_all(rows)
    db.flush()

    live = live_price_list_item_counts(db=db, price_list_ids=[price_list.id])
    refresh_price_list_item_counters(db=db, price_list_ids=[price_list.id])

    assert live[int(price_list.id)] == (8, 4)
    assert int(price_list.items_count) == 8
    assert int(price_list.matched_positive_items_count) == 4


def test_competitor_price_lists_endpoint_uses_persisted_item_counters():
    import backend.app.main as main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="PLK-QCOUNT")
        price_list = _price_list(db, pf, source_key="7:601", competitor="Amanat")
        price_list.items_count = 12
        price_list.matched_positive_items_count = 9
        db.commit()

    item_table_reads = 0

    def count_item_reads(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal item_table_reads
        normalized = " ".join(str(statement).lower().split())
        if "from competitor_price_list_items" in normalized:
            item_table_reads += 1

    engine = Session.kw["bind"]
    event.listen(engine, "before_cursor_execute", count_item_reads)
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    try:
        response = TestClient(main.app).get("/api/competitors/price-lists?format_code=PLK-QCOUNT")
    finally:
        main.app.dependency_overrides.clear()
        event.remove(engine, "before_cursor_execute", count_item_reads)

    assert response.status_code == 200
    assert response.json()[0]["itemsCount"] == 12
    assert item_table_reads == 0


def test_percentile_sources_endpoint_uses_persisted_summaries():
    import backend.app.main as main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="PCT-QCOUNT")
        product = _product(db)
        emit_list = _price_list(db, pf, source_key="emit:701", branch="Aktau", competitor="Emit")
        competitor_list = _price_list(db, pf, source_key="7:701", competitor="Amanat")
        _assign(db, pf, emit_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
        _assign(db, pf, competitor_list)
        identity = canonical_regular_competitor_identity("Amanat")
        db.add(
            CompetitorPricePercentile(
                price_format_id=pf.id,
                product_id=product.id,
                competitor_price_list_id=emit_list.id,
                source_type="emit",
                source_key=emit_list.source_key,
                branch_name="Aktau",
                competitor_name="Emit",
                percentile_scope="regional",
                percentile=10,
                value=Decimal("100.00"),
                source_count=1,
            )
        )
        db.add(
            RegularCompetitorPricePercentile(
                competitor_identity=identity,
                competitor_name="Amanat",
                product_id=product.id,
                percentile=10,
                value=Decimal("100.00"),
                source_count=1,
                sample_count=1,
            )
        )
        refresh_emit_percentile_source_summaries(db=db, price_format_id=pf.id)
        refresh_regular_percentile_source_summaries(db=db, competitor_identities={identity})
        db.commit()

    live_percentile_reads = 0

    def count_live_percentile_reads(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal live_percentile_reads
        normalized = f" {' '.join(str(statement).lower().split())} "
        if " from competitor_price_percentiles " in normalized or " from regular_competitor_price_percentiles " in normalized:
            live_percentile_reads += 1

    engine = Session.kw["bind"]
    event.listen(engine, "before_cursor_execute", count_live_percentile_reads)
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    try:
        emit_response = TestClient(main.app).get("/api/competitors/percentiles?format_code=PCT-QCOUNT&percentile_source=emit")
        competitor_response = TestClient(main.app).get(
            "/api/competitors/percentiles?format_code=PCT-QCOUNT&percentile_source=competitor"
        )
    finally:
        main.app.dependency_overrides.clear()
        event.remove(engine, "before_cursor_execute", count_live_percentile_reads)

    assert emit_response.status_code == 200
    assert competitor_response.status_code == 200
    assert emit_response.json()[0]["skuCount"] == 1
    assert competitor_response.json()[0]["skuCount"] == 1
    assert live_percentile_reads == 0


def test_emit_percentile_source_summaries_match_live_aggregate():
    db = _session()
    pf = _format(db, code="EMIT-SUMMARY")
    product_a = _product(db, code="SKU-A", goods_id=101)
    product_b = _product(db, code="SKU-B", goods_id=102)
    source = _price_list(db, pf, source_key="emit:501", branch="Aktau", competitor="Emit", account_id="emit")
    for product, value in [(product_a, Decimal("100")), (product_b, None)]:
        db.add(
            CompetitorPricePercentile(
                price_format_id=pf.id,
                product_id=product.id,
                competitor_price_list_id=source.id,
                source_type="emit",
                source_key=source.source_key,
                branch_name="Aktau",
                competitor_name="Emit",
                percentile_scope="regional",
                percentile=10,
                value=value,
                source_count=2,
            )
        )
    db.flush()

    live = live_emit_percentile_source_summary_rows(db=db, price_format_id=pf.id)
    written = refresh_emit_percentile_source_summaries(db=db, price_format_id=pf.id)
    stored = db.execute(select(CompetitorPricePercentileSourceSummary)).scalars().all()

    assert written == 1
    assert len(live) == len(stored) == 1
    assert stored[0].sku_count == live[0]["sku_count"] == 2
    assert stored[0].source_count == live[0]["source_count"] == 4


def test_regular_percentile_source_summaries_match_live_aggregate():
    db = _session()
    pf = _format(db, code="REG-SUMMARY")
    product_a = _product(db, code="SKU-A", goods_id=101)
    product_b = _product(db, code="SKU-B", goods_id=102)
    identity = canonical_regular_competitor_identity("Amanat")
    for product in (product_a, product_b):
        db.add(
            RegularCompetitorPricePercentile(
                competitor_identity=identity,
                competitor_name="Amanat",
                product_id=product.id,
                percentile=20,
                value=Decimal("120.00"),
                source_count=3,
                sample_count=3,
            )
        )
    db.flush()

    live = live_regular_percentile_source_summary_rows(db=db, competitor_identities={identity})
    written = refresh_regular_percentile_source_summaries(db=db, competitor_identities={identity})
    stored = db.execute(select(RegularCompetitorPricePercentileSourceSummary)).scalars().all()

    assert written == 1
    assert len(live) == len(stored) == 1
    assert stored[0].sku_count == live[0]["sku_count"] == 2
    assert stored[0].source_count == live[0]["source_count"] == 6


def test_ordinary_provisor_refresh_recalculates_global_regular_percentiles():
    db = _session()
    pf = _format(db, code="RECALC")
    product = _product(db, code="SKU-1", goods_id=100)
    selected = _price_list(db, pf, source_key="7:302", competitor="Amanat", external_price_list_id="302")
    other = _price_list(db, pf, source_key="7:303", competitor="Amanat", external_price_list_id="303")
    _assign(db, pf, selected, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    _assign(db, pf, other, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    for price in (Decimal("80"), Decimal("100"), Decimal("120")):
        db.add(
            CompetitorPriceListItem(
                name=product.name,
                price_list_id=selected.id,
                product_id=product.id,
                provisor_goods_id=100,
                distributor_goods_id="SKU-1",
                distributor_price=price,
            )
        )
    db.add(
        CompetitorPriceListItem(
            name=product.name,
            price_list_id=other.id,
            product_id=product.id,
            provisor_goods_id=100,
            distributor_goods_id="SKU-1",
            distributor_price=Decimal("999"),
        )
    )
    db.commit()

    summary = recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[selected.id])
    db.commit()

    rows = (
        db.execute(
            select(RegularCompetitorPricePercentile)
            .where(RegularCompetitorPricePercentile.competitor_identity == "amanat")
            .where(RegularCompetitorPricePercentile.product_id == product.id)
        )
        .scalars()
        .all()
    )
    values = {int(row.percentile): float(row.value) for row in rows if row.value is not None}
    assert summary["regularPercentiles"]["regularPercentileRowsWritten"] > 0
    assert values[10] == pytest.approx(86.0)
    assert values[60] == pytest.approx(116.0)
    assert sorted(values) == [10, 20, 30, 40, 60]
    assert not db.execute(
        select(CompetitorPricePercentile).where(CompetitorPricePercentile.source_key.in_(["7:302", "7:303"]))
    ).first()


def test_regular_competitor_alias_registry_is_controlled():
    assert canonical_regular_competitor_identity("Аманат (Актау)") == "аманат"
    assert canonical_regular_competitor_identity("Аманат (Астана)") == "аманат"
    assert canonical_regular_competitor_identity("Медсервис (Алматы)") == "медсервис"
    assert canonical_regular_competitor_identity("Медсервис (Шымкент)") == "медсервис"
    assert canonical_regular_competitor_identity("Атамирас ТОО (Астана)") == "атамирас"
    assert canonical_regular_competitor_identity("Зерде ТОО НПО (Костанай)") == "зерде"
    assert canonical_regular_competitor_identity("Стофарм (Алматы)") == "стофарм"
    assert canonical_regular_competitor_identity("Стофарм средняя цена") == "стофарм средняя цена"
    assert canonical_regular_competitor_identity("Стофарм средняя цена Актау") == "стофарм средняя цена"
    assert canonical_regular_competitor_identity("Стофарм средняя цена Астана") == "стофарм средняя цена"
    assert canonical_regular_competitor_identity("Стофарм средняя цена Костанай") == "стофарм средняя цена"
    assert canonical_regular_competitor_identity("Unknown (Brand)") == "unknown(brand)"
    assert canonical_regular_competitor_identity("Emit") == "emit"


def test_regular_aliases_rebuild_from_union_and_delete_obsolete_rows():
    db = _session()
    pf = _format(db, code="ALIASES")
    product = _product(db)
    actau = _price_list(db, pf, source_key="amanat:aktau", branch="Aktau", competitor="Аманат (Актау)")
    astana = _price_list(db, pf, source_key="amanat:astana", branch="Astana", competitor="Аманат (Астана)")
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=actau.id,
        product_id=product.id,
        distributor_price=Decimal("100"),
    ))
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=astana.id,
        product_id=product.id,
        distributor_price=Decimal("200"),
    ))
    db.add(
        RegularCompetitorPricePercentile(
            competitor_identity="аманат(актау)",
            competitor_name="Аманат (Актау)",
            product_id=product.id,
            percentile=10,
            value=Decimal("1"),
        )
    )
    db.commit()

    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[actau.id])
    db.commit()

    rows = db.execute(select(RegularCompetitorPricePercentile)).scalars().all()
    identities = {row.competitor_identity for row in rows}
    values = {int(row.percentile): float(row.value) for row in rows if row.competitor_identity == "аманат"}
    assert identities == {"аманат"}
    assert values[10] == pytest.approx(110.0)
    assert values[60] == pytest.approx(160.0)
    assert {int(row.sample_count) for row in rows} == {2}
    assert {int(row.source_count) for row in rows} == {2}


def test_regular_rows_prefer_api_identity_over_stale_source_key():
    db = _session()
    pf = _format(db, code="REGSEL")
    med_product_1 = _product(db, code="MED-1", goods_id=201)
    med_product_2 = _product(db, code="MED-2", goods_id=202)
    ak_product = _product(db, code="AK-1", goods_id=301)
    med = _price_list(db, pf, source_key="med:almaty", competitor="Медсервис (Алматы)")
    akniet = _price_list(db, pf, source_key="ak:aktau", competitor="Ак-Ниет (Актау)")
    db.add(CompetitorPriceListItem(
        name=med_product_1.name,
        provisor_goods_id=med_product_1.provisor_goods_id,
        price_list_id=med.id,
        product_id=med_product_1.id,
        distributor_price=Decimal("100"),
    ))
    db.add(CompetitorPriceListItem(
        name=med_product_2.name,
        provisor_goods_id=med_product_2.provisor_goods_id,
        price_list_id=med.id,
        product_id=med_product_2.id,
        distributor_price=Decimal("200"),
    ))
    db.add(CompetitorPriceListItem(
        name=ak_product.name,
        provisor_goods_id=ak_product.provisor_goods_id,
        price_list_id=akniet.id,
        product_id=ak_product.id,
        distributor_price=Decimal("1"),
    ))
    db.commit()
    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[med.id, akniet.id])
    db.commit()

    page = list_percentile_product_rows(
        db=db,
        price_format_code=pf.code,
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
        api_identity="regular:медсервис",
        competitor="Медсервис",
        source_key="ак-ниет(актау)",
    )

    assert page["selectedApiIdentity"] == "regular:медсервис"
    assert page["selectedSourceKey"] == "медсервис"
    assert page["selectedCompetitor"] == "Медсервис"
    assert page["total"] == 2
    assert {row["sku"] for row in page["items"]} == {"MED-1", "MED-2"}


def test_regular_rows_prefer_competitor_over_stale_legacy_source_key():
    db = _session()
    pf = _format(db, code="REGLEGACY")
    med_product = _product(db, code="MED-ONLY", goods_id=401)
    ak_product = _product(db, code="AK-ONLY", goods_id=402)
    med = _price_list(db, pf, source_key="med:astana", competitor="Медсервис (Астана)")
    akniet = _price_list(db, pf, source_key="ak:aktau", competitor="Ак-Ниет (Актау)")
    db.add(CompetitorPriceListItem(
        name=med_product.name,
        provisor_goods_id=med_product.provisor_goods_id,
        price_list_id=med.id,
        product_id=med_product.id,
        distributor_price=Decimal("100"),
    ))
    db.add(CompetitorPriceListItem(
        name=ak_product.name,
        provisor_goods_id=ak_product.provisor_goods_id,
        price_list_id=akniet.id,
        product_id=ak_product.id,
        distributor_price=Decimal("1"),
    ))
    db.commit()
    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[med.id, akniet.id])
    db.commit()

    page = list_percentile_product_rows(
        db=db,
        price_format_code=pf.code,
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
        competitor="Медсервис",
        source_key="ак-ниет(актау)",
    )

    assert page["selectedApiIdentity"] == "regular:медсервис"
    assert page["selectedSourceKey"] == "медсервис"
    assert page["total"] == 1
    assert page["items"][0]["sku"] == "MED-ONLY"


def test_obsolete_regular_alias_groups_are_hidden_when_canonical_exists():
    db = _session()
    pf = _format(db, code="HIDEALIAS")
    product = _product(db)
    db.add_all(
        [
            RegularCompetitorPricePercentile(
                competitor_identity="медсервис",
                competitor_name="Медсервис",
                product_id=product.id,
                percentile=10,
                value=Decimal("100"),
            ),
            RegularCompetitorPricePercentile(
                competitor_identity="медсервис (алматы)",
                competitor_name="Медсервис (Алматы)",
                product_id=product.id,
                percentile=10,
                value=Decimal("1"),
            ),
            RegularCompetitorPricePercentile(
                competitor_identity="unknown(brand)",
                competitor_name="Unknown (Brand)",
                product_id=product.id,
                percentile=10,
                value=Decimal("2"),
            ),
            RegularCompetitorPricePercentile(
                competitor_identity="стофарм средняя цена",
                competitor_name="Стофарм средняя цена",
                product_id=product.id,
                percentile=10,
                value=Decimal("3"),
            ),
        ]
    )
    db.commit()

    groups = list_percentile_product_rows(
        db=db,
        price_format_code=pf.code,
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
    )["groups"]
    keys = {group["sourceKey"] for group in groups}

    assert "медсервис" in keys
    assert "медсервис (алматы)" not in keys
    assert "unknown(brand)" in keys
    assert "стофарм средняя цена" in keys


def test_regular_rebuild_deletes_actual_old_alias_identity_and_whitespace_variant():
    db = _session()
    pf = _format(db, code="DELALIAS")
    product = _product(db)
    med = _price_list(db, pf, source_key="med:kokshetau", competitor="Медсервис (Кокшетау)")
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=med.id,
        product_id=product.id,
        distributor_price=Decimal("100"),
    ))
    db.add(
        RegularCompetitorPricePercentile(
            competitor_identity="медсервис (кокшетау)",
            competitor_name="Медсервис (Кокшетау)",
            product_id=product.id,
            percentile=10,
            value=Decimal("1"),
        )
    )
    db.add(
        RegularCompetitorPricePercentile(
            competitor_identity="медсервис(кокшетау)",
            competitor_name="Медсервис(Кокшетау)",
            product_id=product.id,
            percentile=20,
            value=Decimal("2"),
        )
    )
    db.commit()

    summary = recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[med.id])
    db.commit()

    identities = {row.competitor_identity for row in db.execute(select(RegularCompetitorPricePercentile)).scalars().all()}
    assert identities == {"медсервис"}
    assert summary["regularPercentiles"]["totalAliasRowsDeleted"] == 2


def test_regular_competitor_percentiles_are_global_across_regions_and_lists():
    db = _session()
    pf_a = _format(db, code="REGA")
    pf_b = _format(db, code="REGB")
    product = _product(db, code="000000000001004540", goods_id=1004540)
    other_product = _product(db, code="SKU-OTHER", goods_id=200)
    prices = [
        Decimal("2270"),
        Decimal("2015"),
        Decimal("1299.2"),
        Decimal("1912.54"),
        Decimal("1912.54"),
        Decimal("1299.2"),
        Decimal("2015"),
        Decimal("2090.72"),
        Decimal("1898.02"),
        Decimal("1886.26"),
    ]
    lists = []
    for idx, price in enumerate(prices):
        pf = pf_a if idx % 2 == 0 else pf_b
        price_list = _price_list(
            db,
            pf,
            source_key=f"atamiras:{idx}",
            branch=f"Region {idx % 4}",
            competitor="Атамирас",
            account_id=str(idx % 3),
            external_price_list_id=str(1000 + idx),
        )
        lists.append(price_list)
        db.add(
            CompetitorPriceListItem(
                name=product.name, provisor_goods_id=product.provisor_goods_id,
                price_list_id=price_list.id,
                product_id=product.id,
                distributor_price=price,
            )
        )
    inactive = _price_list(db, pf_a, source_key="atamiras:inactive", branch="Inactive", competitor="Атамирас")
    inactive.last_refresh_status = "failed"
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=inactive.id,
        product_id=product.id,
        distributor_price=Decimal("1"),
    ))
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=lists[0].id,
        product_id=product.id,
        distributor_price=Decimal("0"),
    ))
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=lists[0].id,
        product_id=product.id,
        distributor_price=Decimal("-5"),
    ))
    db.add(CompetitorPriceListItem(price_list_id=lists[0].id, product_id=None, distributor_price=Decimal("777")))
    other_competitor = _price_list(db, pf_a, source_key="other:1", competitor="Other")
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=other_competitor.id,
        product_id=product.id,
        distributor_price=Decimal("10"),
    ))
    db.add(CompetitorPriceListItem(
        name=other_product.name,
        provisor_goods_id=other_product.provisor_goods_id,
        price_list_id=lists[0].id,
        product_id=other_product.id,
        distributor_price=Decimal("50"),
    ))
    db.commit()

    summary = recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[lists[0].id])
    db.commit()

    rows = (
        db.execute(
            select(RegularCompetitorPricePercentile)
            .where(RegularCompetitorPricePercentile.competitor_identity == "атамирас")
            .where(RegularCompetitorPricePercentile.product_id == product.id)
        )
        .scalars()
        .all()
    )
    values = {int(row.percentile): Decimal(str(row.value)) for row in rows}
    assert summary["regularPercentiles"]["regularCompetitorsProcessed"] == 1
    assert values[10] == pytest.approx(Decimal("1299.20"))
    assert values[20] == pytest.approx(Decimal("1768.848"))
    assert values[30] == pytest.approx(Decimal("1894.492"))
    assert values[40] == pytest.approx(Decimal("1906.732"))
    assert values[60] == pytest.approx(Decimal("1953.524"))
    assert {int(row.sample_count) for row in rows} == {10}
    assert {int(row.source_count) for row in rows} == {10}


def test_stofarm_average_price_percentiles_are_one_global_family_across_regional_plks():
    db = _session()
    pf_aktau = _format(db, code="STOF-AKTAU")
    pf_astana = _format(db, code="STOF-ASTANA")
    pf_kostanay = _format(db, code="STOF-KOST")
    pf_unrelated = _format(db, code="STOF-OTHER")
    pf_aktau.branch = "Актау"
    pf_astana.branch = "Астана"
    pf_kostanay.branch = "Костанай"
    pf_unrelated.branch = "Павлодар"
    product = _product(db, code="SKU-STOF", goods_id=777)
    lists = [
        _price_list(db, pf_aktau, source_key="account:1:plk:501", branch="Актау", competitor="Стофарм средняя цена Актау", account_id="1"),
        _price_list(db, pf_astana, source_key="account:2:plk:502", branch="Астана", competitor="Стофарм средняя цена Астана", account_id="2"),
        _price_list(db, pf_kostanay, source_key="account:3:plk:503", branch="Костанай", competitor="Стофарм средняя цена Костанай", account_id="3"),
    ]
    for price_list, price in zip(lists, [100, 200, 300], strict=True):
        db.add(
            CompetitorPriceListItem(
                name=product.name,
                price_list_id=price_list.id,
                product_id=product.id,
                provisor_goods_id=777,
                distributor_goods_id="777",
                distributor_price=Decimal(price),
            )
        )
    db.commit()

    result = recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[lists[0].id])
    db.commit()

    canonical = "стофарм средняя цена"
    stored = (
        db.execute(
            select(RegularCompetitorPricePercentile)
            .where(RegularCompetitorPricePercentile.competitor_identity == canonical)
            .where(RegularCompetitorPricePercentile.product_id == product.id)
            .order_by(RegularCompetitorPricePercentile.percentile.asc())
        )
        .scalars()
        .all()
    )
    assert result["regularPercentiles"]["regularCompetitorsProcessed"] == 1
    assert {canonical_regular_competitor_identity(row.competitor_name) for row in lists} == {canonical}
    assert len(stored) == 5
    assert {int(row.sample_count) for row in stored} == {3}
    assert {int(row.source_count) for row in stored} == {3}
    assert float(next(row.value for row in stored if row.percentile == 10)) == pytest.approx(120.0)

    for pf in (pf_aktau, pf_astana, pf_kostanay, pf_unrelated):
        sources = list_percentile_sources(
            db=db,
            price_format_code=pf.code,
            percentile_source=PERCENTILE_SOURCE_COMPETITOR,
        )
        assert {row["sourceKey"] for row in sources} == {canonical}
        assert {row["percentile"] for row in sources} == {10, 20, 30, 40, 60}
        assert all(row["eligibleForPricing"] is True for row in sources)

    assert db.execute(select(PriceFormatCompetitorAssignment)).scalars().all() == []

    empty_cache = load_percentile_price_cache(db, pf_unrelated.id)
    assert resolve_percentile_prices_from_cache(empty_cache, product.id, percentile_number=10).prices == []

    db.add(
        CompetitorPrice(
            price_format_id=pf_unrelated.id,
            product_id=None,
            source_name=_regular_percentile_config_name(pf_unrelated.id, canonical, "Стофарм средняя цена", 10),
            supplier="Стофарм средняя цена - P10",
            coefficient=1,
        )
    )
    db.commit()

    selected_cache = load_percentile_price_cache(db, pf_unrelated.id)
    resolved = resolve_percentile_prices_from_cache(selected_cache, product.id, percentile_number=10)
    assert len(resolved.prices) == 1
    assert resolved.prices[0][0] == pytest.approx(120.0)


def test_regular_percentile_calculation_does_not_require_price_format_assignment():
    db = _session()
    pf = _format(db, code="NOASSIGN")
    product = _product(db)
    first = _price_list(db, pf, source_key="amanat:1", competitor="Amanat")
    second = _price_list(db, pf, source_key="amanat:2", competitor="Amanat")
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=first.id,
        product_id=product.id,
        distributor_price=Decimal("100"),
    ))
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=second.id,
        product_id=product.id,
        distributor_price=Decimal("200"),
    ))
    db.commit()

    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[first.id])
    db.commit()

    row = db.execute(
        select(RegularCompetitorPricePercentile)
        .where(RegularCompetitorPricePercentile.competitor_identity == "amanat")
        .where(RegularCompetitorPricePercentile.product_id == product.id)
        .where(RegularCompetitorPricePercentile.percentile == 60)
    ).scalar_one()
    assert float(row.value) == pytest.approx(160.0)
    assert int(row.sample_count) == 2


def test_two_price_formats_read_same_regular_global_dataset_at_different_percentiles():
    db = _session()
    pf_a = _format(db, code="PFA")
    pf_b = _format(db, code="PFB")
    product = _product(db)
    price_list = _price_list(db, pf_a, source_key="global:1", competitor="GlobalComp")
    _assign(db, pf_a, price_list)
    _assign(db, pf_b, price_list)
    for price in (Decimal("100"), Decimal("200"), Decimal("300")):
        db.add(CompetitorPriceListItem(
            name=product.name,
            provisor_goods_id=product.provisor_goods_id,
            price_list_id=price_list.id,
            product_id=product.id,
            distributor_price=price,
        ))
    db.commit()
    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[price_list.id])
    db.flush()

    db.add(
        CompetitorPrice(
            price_format_id=pf_a.id,
            product_id=None,
            source_name=_regular_percentile_config_name(pf_a.id, "globalcomp", "GlobalComp", 20),
            supplier="GlobalComp",
            coefficient=1,
        )
    )
    db.add(
        CompetitorPrice(
            price_format_id=pf_b.id,
            product_id=None,
            source_name=_regular_percentile_config_name(pf_b.id, "globalcomp", "GlobalComp", 40),
            supplier="GlobalComp",
            coefficient=1,
        )
    )
    db.commit()

    cache_a = load_percentile_price_cache(db, pf_a.id)
    cache_b = load_percentile_price_cache(db, pf_b.id)
    resolved_a = resolve_percentile_prices_from_cache(cache_a, product.id, percentile_number=20)
    resolved_b = resolve_percentile_prices_from_cache(cache_b, product.id, percentile_number=40)

    assert len(db.execute(select(RegularCompetitorPricePercentile)).scalars().all()) == 5
    assert float(resolved_a.prices[0][0]) == pytest.approx(140.0)
    assert float(resolved_b.prices[0][0]) == pytest.approx(180.0)


def test_regular_percentile_cache_uses_selected_config_source_name_when_display_differs():
    db = _session()
    pf = _format(db, code="REGKEY")
    product = _product(db)
    selected_source = _regular_percentile_config_name(pf.id, "медсервис", "Медсервис", 30)
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=selected_source,
            supplier="Медсервис - P30",
            coefficient=1,
        )
    )
    db.add(
        RegularCompetitorPricePercentile(
            competitor_identity="медсервис",
            competitor_name="Медсервис Алматы",
            product_id=product.id,
            percentile=30,
            value=Decimal("1595.17"),
            sample_count=5,
            source_count=1,
        )
    )
    db.commit()

    cache = load_percentile_price_cache(db, pf.id)
    resolved = resolve_percentile_prices_from_cache(cache, product.id, percentile_number=30)

    assert len(resolved.prices) == 1
    assert resolved.prices[0][1] == selected_source


def test_old_regular_alias_percentile_config_reads_canonical_global_dataset():
    db = _session()
    pf = _format(db, code="OLDCFG")
    product = _product(db)
    price_list = _price_list(db, pf, source_key="amanat:aktau", competitor="Аманат (Актау)")
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=price_list.id,
        product_id=product.id,
        distributor_price=Decimal("100"),
    ))
    db.add(CompetitorPriceListItem(
        name=product.name,
        provisor_goods_id=product.provisor_goods_id,
        price_list_id=price_list.id,
        product_id=product.id,
        distributor_price=Decimal("200"),
    ))
    db.commit()
    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[price_list.id])
    db.flush()

    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=_regular_percentile_config_name(pf.id, "аманат(актау)", "Аманат (Актау)", 20),
            supplier="Аманат (Актау)",
            coefficient=1,
        )
    )
    db.commit()

    cache = load_percentile_price_cache(db, pf.id)
    resolved = resolve_percentile_prices_from_cache(cache, product.id, percentile_number=20)

    assert len(resolved.prices) == 1
    assert float(resolved.prices[0][0]) == pytest.approx(120.0)
    assert ":аманат::" in resolved.prices[0][1]


def test_old_regional_regular_percentile_rows_are_not_selected_for_pricing():
    db = _session()
    pf = _format(db, code="OLDREG")
    product = _product(db)
    price_list = _price_list(db, pf, source_key="old:1", competitor="OldRegular")
    _assign(db, pf, price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    db.add(
        CompetitorPricePercentile(
            price_format_id=pf.id,
            product_id=product.id,
            competitor_price_list_id=price_list.id,
            source_type="provisor",
            source_key="old:1",
            branch_name=price_list.branch_name,
            competitor_name="OldRegular",
            percentile_scope="regional",
            percentile=10,
            value=Decimal("55"),
        )
    )
    db.commit()

    cache = load_percentile_price_cache(db, pf.id)
    assert resolve_percentile_prices_from_cache(cache, product.id, percentile_number=10).prices == []


def test_postgresql_emit_fanout_multi_target_uses_one_set_based_copy():
    fake_db = _FakePostgresFanoutSession(canonical_rows=4, targets=(5, 6, 7))
    selected_sources = [
        {"price_list_id": 101, "branch_name": "Aktau", "competitor_name": "Emit", "source_key": "emit:1106"},
        {"price_list_id": 102, "branch_name": "Astana", "competitor_name": "Emit", "source_key": "emit:1107"},
    ]

    summary = _copy_emit_percentiles_postgresql_multi_target(
        db=fake_db,
        source_price_format_id=4,
        target_price_format_ids=[4, 5, 5, 6, 6, 7],
        selected_sources=selected_sources,
        started_at=0,
    )

    percentile_inserts = [
        sql
        for sql in fake_db.statements
        if "INSERT INTO competitor_price_percentiles" in sql and "CROSS JOIN tmp_emit_percentile_fanout_targets" in sql
    ]
    percentile_deletes = [sql for sql in fake_db.statements if "WITH deleted AS" in sql]
    assert len(percentile_inserts) == 1
    assert len(percentile_deletes) == 1
    assert [row["target_price_format_id"] for row in fake_db.target_rows] == [5, 6, 7]
    assert fake_db.source_rows == selected_sources
    assert "cpp.source_key = s.source_key" in percentile_inserts[0]
    assert "cpp.percentile_scope = :regional_scope" in percentile_inserts[0]
    assert "cpp.percentile_scope = :kazakhstan_scope" in percentile_inserts[0]
    assert summary["canonical_rows"] == 4
    assert summary["expected_copied_rows"] == 12
    assert summary["actual_copied_rows"] == 12
    assert summary["rows_created"] == 12
    assert summary["rows_deleted"] == 3
    assert summary["summary_rows_refreshed"] == 3
    assert summary["target_price_format_ids"] == [5, 6, 7]


def test_postgresql_emit_fanout_multi_target_empty_after_source_exclusion_is_noop():
    fake_db = _FakePostgresFanoutSession(canonical_rows=4, targets=())

    summary = _copy_emit_percentiles_postgresql_multi_target(
        db=fake_db,
        source_price_format_id=4,
        target_price_format_ids=[4, 4],
        selected_sources=[{"price_list_id": 101, "branch_name": "Aktau", "competitor_name": "Emit", "source_key": "emit:1106"}],
        started_at=0,
    )

    assert summary["target_price_format_ids"] == []
    assert summary["rows_created"] == 0
    assert fake_db.statements == []


def test_postgresql_emit_fanout_multi_target_validates_total_and_per_target_counts():
    fake_db = _FakePostgresFanoutSession(canonical_rows=4, targets=(5, 6), actual_rows=7)

    with pytest.raises(RuntimeError, match="Emit percentile fanout row-count mismatch"):
        _copy_emit_percentiles_postgresql_multi_target(
            db=fake_db,
            source_price_format_id=4,
            target_price_format_ids=[5, 6],
            selected_sources=[{"price_list_id": 101, "branch_name": "Aktau", "competitor_name": "Emit", "source_key": "emit:1106"}],
            started_at=0,
        )


def test_global_emit_percentile_postgresql_dispatch_skips_physical_fanout_in_global_mode(monkeypatch):
    class FakeDb:
        class Bind:
            class Dialect:
                name = "postgresql"
            dialect = Dialect()

        def get_bind(self):
            return self.Bind()

        def execute(self, *_args, **_kwargs):
            class LockResult:
                @staticmethod
                def scalar():
                    return True

            return LockResult()

        def get(self, model, item_id):
            return PriceFormat(id=item_id, code=f"PF-{item_id}", name=f"PF-{item_id}", branch="Aktau")

    multi_calls = []
    single_calls = []

    monkeypatch.setattr(competitor_percentiles_module, "_all_price_format_ids", lambda db, target_price_format_ids=None: [4, 5, 6])
    monkeypatch.setattr(
        competitor_percentiles_module,
        "recalculate_competitor_percentiles",
        lambda **kwargs: {
            "rows_created": 4,
            "raw_price_rows": 10,
            "products_processed": 2,
            "products_with_competitors": 2,
        },
    )
    monkeypatch.setattr(
        competitor_percentiles_module,
        "_selected_source_rows",
        lambda **kwargs: [{"price_list_id": 101, "branch_name": "Aktau", "competitor_name": "Emit", "source_key": "emit:1106"}],
    )
    monkeypatch.setattr(
        competitor_percentiles_module,
        "_authorized_emit_target_price_format_ids",
        lambda **kwargs: [5, 6],
    )

    def fake_multi(**kwargs):
        multi_calls.append(kwargs)
        return {
            "engine": "fanout_postgresql_multi_target",
            "target_price_format_ids": [5, 6],
            "canonical_rows": 4,
            "products_processed": 2,
            "products_with_competitors": 2,
            "products_without_competitors": 0,
            "rows_before_by_target": {5: 1, 6: 1},
            "rows_deleted_by_target": {5: 1, 6: 1},
            "execution_time_seconds": 1.25,
        }

    monkeypatch.setattr(competitor_percentiles_module, "_fanout_emit_percentiles_postgresql_multi_target", fake_multi)
    monkeypatch.setattr(
        competitor_percentiles_module,
        "fanout_emit_percentiles_from_price_format",
        lambda **kwargs: single_calls.append(kwargs),
    )

    result = recalculate_emit_percentiles_globally(db=FakeDb(), source_price_list_ids=[101])

    assert multi_calls == []
    assert single_calls == []
    assert result["compatibility_rows_created"] == 0
    assert result["physical_fanout_target_count"] == 0
    assert result["physical_fanout_target_ids"] == []
    assert result["global_reuse_target_count"] == 2
    assert result["global_reuse_target_ids"] == [5, 6]
    assert result["shared_result_reuse_count"] == 2
    assert result["percentile_rows_calculated"] == 4
    assert result["canonical_rows_persisted"] == 4
    assert result["percentile_rows_persisted"] == 4
    assert result["cache_or_reuse_strategy"] == "global_emit_canonical_storage"
    assert result["summaries"]["PF-5"]["compatibility_rows_created"] == 0
    assert result["summaries"]["PF-5"]["canonical_rows_available"] == 4
    assert result["summaries"]["PF-6"]["engine"] == "global_emit_canonical_storage"


def test_global_emit_percentile_postgresql_dispatch_can_use_multi_target_fanout_when_global_mode_disabled(monkeypatch):
    class FakeDb:
        class Bind:
            class Dialect:
                name = "postgresql"
            dialect = Dialect()

        def get_bind(self):
            return self.Bind()

        def execute(self, *_args, **_kwargs):
            class LockResult:
                @staticmethod
                def scalar():
                    return True

            return LockResult()

        def get(self, model, item_id):
            return PriceFormat(id=item_id, code=f"PF-{item_id}", name=f"PF-{item_id}", branch="Aktau")

    multi_calls = []

    monkeypatch.setenv("GLOBAL_EMIT_PERCENTILES", "false")
    monkeypatch.setattr(competitor_percentiles_module, "_all_price_format_ids", lambda db, target_price_format_ids=None: [4, 5, 6])
    monkeypatch.setattr(
        competitor_percentiles_module,
        "recalculate_competitor_percentiles",
        lambda **kwargs: {
            "rows_created": 4,
            "raw_price_rows": 10,
            "products_processed": 2,
            "products_with_competitors": 2,
        },
    )
    monkeypatch.setattr(
        competitor_percentiles_module,
        "_selected_source_rows",
        lambda **kwargs: [{"price_list_id": 101, "branch_name": "Aktau", "competitor_name": "Emit", "source_key": "emit:1106"}],
    )
    monkeypatch.setattr(
        competitor_percentiles_module,
        "_authorized_emit_target_price_format_ids",
        lambda **kwargs: [5, 6],
    )

    def fake_multi(**kwargs):
        multi_calls.append(kwargs)
        return {
            "engine": "fanout_postgresql_multi_target",
            "target_price_format_ids": [5, 6],
            "canonical_rows": 4,
            "products_processed": 2,
            "products_with_competitors": 2,
            "products_without_competitors": 0,
            "rows_before_by_target": {5: 1, 6: 1},
            "rows_deleted_by_target": {5: 1, 6: 1},
            "execution_time_seconds": 1.25,
        }

    monkeypatch.setattr(competitor_percentiles_module, "_fanout_emit_percentiles_postgresql_multi_target", fake_multi)
    monkeypatch.setattr(
        competitor_percentiles_module,
        "fanout_emit_percentiles_from_price_format",
        lambda **kwargs: pytest.fail("single-target fanout should not run for PostgreSQL global Emit fanout rollback mode"),
    )

    result = recalculate_emit_percentiles_globally(db=FakeDb(), source_price_list_ids=[101])

    assert len(multi_calls) == 1
    assert multi_calls[0]["source_price_format_id"] == 4
    assert multi_calls[0]["target_price_format_ids"] == [5, 6]
    assert result["compatibility_rows_created"] == 12
    assert result["shared_result_reuse_count"] == 2
    assert result["summaries"]["PF-5"]["rows_created"] == 4
    assert result["summaries"]["PF-6"]["rows_deleted"] == 1


def test_global_emit_percentile_non_postgresql_keeps_single_target_fallback(monkeypatch):
    class FakeDb:
        class Bind:
            class Dialect:
                name = "sqlite"
            dialect = Dialect()

        def get_bind(self):
            return self.Bind()

        def get(self, model, item_id):
            return PriceFormat(id=item_id, code=f"PF-{item_id}", name=f"PF-{item_id}", branch="Aktau")

    single_calls = []

    monkeypatch.setenv("GLOBAL_EMIT_PERCENTILES", "false")
    monkeypatch.setattr(competitor_percentiles_module, "_all_price_format_ids", lambda db, target_price_format_ids=None: [4, 5, 6])
    monkeypatch.setattr(
        competitor_percentiles_module,
        "_selected_source_rows",
        lambda **kwargs: [{"price_list_id": 101, "branch_name": "Aktau", "competitor_name": "Emit", "source_key": "emit:1106"}],
    )
    monkeypatch.setattr(
        competitor_percentiles_module,
        "_authorized_emit_target_price_format_ids",
        lambda **kwargs: [5, 6],
    )
    monkeypatch.setattr(
        competitor_percentiles_module,
        "recalculate_competitor_percentiles",
        lambda **kwargs: {
            "rows_created": 4,
            "raw_price_rows": 10,
            "products_processed": 2,
            "products_with_competitors": 2,
        },
    )
    monkeypatch.setattr(
        competitor_percentiles_module,
        "fanout_emit_percentiles_from_price_format",
        lambda **kwargs: single_calls.append(kwargs)
        or {
            "rows_created": 4,
            "rows_deleted": 1,
            "rows_before": 1,
            "compatibility_rows_created": 4,
        },
    )

    result = recalculate_emit_percentiles_globally(db=FakeDb(), source_price_list_ids=[101])

    assert [call["target_price_format_id"] for call in single_calls] == [5, 6]
    assert result["compatibility_rows_created"] == 12


def test_competitor_percentile_rows_survive_reload_only_for_active_matching_assignment():
    db = _session()
    pf = _format(db, code="RELOAD")
    product = _product(db, code="SKU-1", goods_id=100)
    price_list = _price_list(db, pf, source_key="7:302", competitor="Amanat", external_price_list_id="302")
    assignment = _assign(db, pf, price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    for price in (Decimal("80"), Decimal("100"), Decimal("120")):
        db.add(
            CompetitorPriceListItem(
                name=product.name,
                price_list_id=price_list.id,
                product_id=product.id,
                provisor_goods_id=100,
                distributor_goods_id="SKU-1",
                distributor_price=price,
            )
        )
    db.commit()

    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[price_list.id])
    db.commit()

    sources = list_percentile_sources(
        db=db,
        price_format_code=pf.code,
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
    )
    assert {row["sourceKey"] for row in sources} == {"amanat"}

    page = list_percentile_product_rows(
        db=db,
        price_format_code=pf.code,
        competitor="Amanat",
        source_key="amanat",
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
    )
    assert page["summary"]["productsWithPercentile"] == 1
    assert page["items"][0]["percentiles"]["10"] == pytest.approx(84.0)

    assignment.is_active = False
    db.commit()

    retained = list_percentile_sources(
        db=db,
        price_format_code=pf.code,
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
    )
    assert {row["sourceKey"] for row in retained} == {"amanat"}
    hidden = list_percentile_product_rows(
        db=db,
        price_format_code=pf.code,
        competitor="Amanat",
        source_key="amanat",
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
    )
    assert [group["sourceKey"] for group in hidden["groups"]] == ["amanat"]
    assert hidden["summary"]["productsWithPercentile"] == 1


def test_assignment_visibility_keeps_stored_emit_percentile_sources_after_physical_assignment_removed():
    import backend.app.main as main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="ASSIGN-PCT")
        pf_id = int(pf.id)
        product = _product(db)
        source_key = "emit:302"
        competitor = "Emiti"
        price_list = _price_list(db, pf, source_key=source_key, competitor=competitor, external_price_list_id="302")
        price_list.source_type = "emit"
        assignment = _assign(db, pf, price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
        db.add(
            CompetitorPricePercentile(
                price_format_id=pf.id,
                product_id=product.id,
                competitor_price_list_id=price_list.id,
                source_type="emit",
                source_key=source_key,
                branch_name=price_list.branch_name,
                competitor_name=competitor,
                percentile_scope="regional",
                percentile=10,
                value=Decimal("100.00"),
                source_count=1,
                price_count=1,
                used_price_count=1,
                status="Calculated",
            )
        )
        db.add(
            CompetitorPrice(
                price_format_id=pf.id,
                source_name=_emit_percentile_config_name(pf_id, source_key, price_list.branch_name, competitor),
                supplier=competitor,
                coefficient=1,
            )
        )
        refresh_emit_percentile_source_summaries(db=db, price_format_id=pf.id)
        db.commit()

        visible_for_pricing = list_percentile_sources(
            db=db,
            price_format_code=pf.code,
            percentile_source=PERCENTILE_SOURCE_EMIT,
        )
        assert len(visible_for_pricing) == 1
        assert visible_for_pricing[0]["eligibleForPricing"] is True

        assignment.is_active = False
        sync_selected_competitor_configs(db=db, price_format_id=pf.id)
        db.commit()

        assert db.execute(
            select(CompetitorPrice).where(CompetitorPrice.source_name.like("percentile:%"))
        ).scalar_one_or_none() is not None
        retained = list_percentile_sources(
            db=db,
            price_format_code=pf.code,
            percentile_source=PERCENTILE_SOURCE_EMIT,
        )
        assert len(retained) == 1
        assert retained[0]["eligibleForPricing"] is True
        assert retained[0]["pricingEligibilityReason"] == ""
        assignment_visible = list_percentile_sources(
            db=db,
            price_format_code=pf.code,
            percentile_source=PERCENTILE_SOURCE_EMIT,
            include_ineligible=True,
        )
        assert len(assignment_visible) == 1
        assert assignment_visible[0]["sourceKey"] == source_key
        assert assignment_visible[0]["eligibleForPricing"] is True

    main.app.dependency_overrides[main.get_db] = lambda: Session()
    _override_admin(main)
    try:
        response = TestClient(main.app).get("/api/price-formats/ASSIGN-PCT/competitor-assignments")
    finally:
        main.app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    percentile_rows = [row for row in payload if row["assignmentKind"] == "percentile_config"]
    assert len(percentile_rows) == 1
    assert percentile_rows[0]["sourceKey"].startswith(f"{pf_id}:regional:{source_key}:")
    assert percentile_rows[0]["eligibleForPricing"] is True


def test_regular_percentile_assignment_availability_uses_canonical_dataset_without_physical_assignment():
    db = _session()
    pf = _format(db, code="REG-AVAILABLE")
    product = _product(db)
    db.add(
        RegularCompetitorPricePercentile(
            competitor_identity="медсервис",
            competitor_name="Медсервис Алматы",
            product_id=product.id,
            percentile=30,
            value=Decimal("1595.17"),
            sample_count=5,
            source_count=1,
        )
    )
    refresh_regular_percentile_source_summaries(db=db)
    db.commit()

    sources = list_percentile_sources(
        db=db,
        price_format_code=pf.code,
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
        include_ineligible=True,
    )

    row = next(item for item in sources if item["sourceKey"] == "медсервис" and item["percentile"] == 30)
    assert row["eligibleForPricing"] is True
    assert row["pricingEligibilityReason"] == ""


def test_regular_percentile_assignment_missing_dataset_is_unavailable():
    import backend.app.main as main

    Session = _session_factory_static()
    with Session() as db:
        pf = _format(db, code="REG-MISSING")
        db.add(
            CompetitorPrice(
                price_format_id=pf.id,
                product_id=None,
                source_name=_regular_percentile_config_name(pf.id, "медсервис", "Медсервис", 30),
                supplier="Медсервис - P30",
                coefficient=1,
            )
        )
        db.commit()

    main.app.dependency_overrides[main.get_db] = lambda: Session()
    _override_admin(main)
    try:
        response = TestClient(main.app).get("/api/price-formats/REG-MISSING/competitor-assignments")
    finally:
        main.app.dependency_overrides.clear()

    assert response.status_code == 200
    percentile_rows = [row for row in response.json() if row["assignmentKind"] == "percentile_config"]
    assert len(percentile_rows) == 1
    assert percentile_rows[0]["sourceKey"].startswith("competitor:")
    assert percentile_rows[0]["eligibleForPricing"] is False
    assert percentile_rows[0]["pricingEligibilityReason"] == "regular_percentile_dataset_missing"


def test_emit_assignment_availability_uses_global_catalog_without_physical_assignment():
    db = _session()
    pf = _format(db, code="EMIT-UNCHANGED")
    product = _product(db)
    source_key = "emit:302"
    competitor = "Emiti"
    price_list = _price_list(db, pf, source_key=source_key, competitor=competitor, external_price_list_id="302")
    price_list.source_type = "emit"
    assignment = _assign(db, pf, price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    db.add(
        CompetitorPricePercentile(
            price_format_id=pf.id,
            product_id=product.id,
            competitor_price_list_id=price_list.id,
            source_type="emit",
            source_key=source_key,
            branch_name=price_list.branch_name,
            competitor_name=competitor,
            percentile_scope="regional",
            percentile=10,
            value=Decimal("100.00"),
            source_count=1,
            price_count=1,
            used_price_count=1,
            status="Calculated",
        )
    )
    refresh_emit_percentile_source_summaries(db=db, price_format_id=pf.id)
    db.commit()

    visible = list_percentile_sources(db=db, price_format_code=pf.code, percentile_source=PERCENTILE_SOURCE_EMIT)
    assert visible[0]["eligibleForPricing"] is True

    assignment.is_active = False
    db.commit()
    hidden = list_percentile_sources(db=db, price_format_code=pf.code, percentile_source=PERCENTILE_SOURCE_EMIT)
    inactive = list_percentile_sources(
        db=db,
        price_format_code=pf.code,
        percentile_source=PERCENTILE_SOURCE_EMIT,
        include_ineligible=True,
    )

    assert len(hidden) == 1
    assert hidden[0]["eligibleForPricing"] is True
    assert inactive[0]["eligibleForPricing"] is True
    assert inactive[0]["pricingEligibilityReason"] == ""


def test_emit_percentile_rebuild_materializes_global_catalog_for_assigned_formats_without_copies():
    db = _session()
    pf_a = _format(db, code="EMIT-A")
    pf_b = _format(db, code="EMIT-B")
    product = _product(db, code="SKU-GLOBAL", goods_id=555)
    price_list = _price_list(
        db,
        pf_a,
        source_key="emit:302",
        branch="Aktau",
        competitor="Emiti",
        external_price_list_id="302",
    )
    price_list.source_type = "emit"
    price_list.price_format_id = None
    db.add_all(
        [
            PriceFormatCompetitorAssignment(
                price_format_id=pf.id,
                competitor_price_list_id=price_list.id,
                is_active=True,
                percentile_mode=MULTI_PRICE_PERCENTILE_MODE,
            )
            for pf in (pf_a, pf_b)
        ]
    )
    db.add_all(
        [
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                product_id=product.id,
                name=product.name,
                provisor_goods_id=555,
                distributor_goods_id="555",
                distributor_price=Decimal("100"),
            ),
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                product_id=product.id,
                name=product.name,
                provisor_goods_id=555,
                distributor_goods_id="555",
                distributor_price=Decimal("200"),
            ),
        ]
    )
    db.commit()

    result = recalculate_emit_percentiles_globally(db=db, source_price_list_ids=[price_list.id])
    mark_percentile_preparation_ready_for_catalog(db=db, price_format_ids=result["target_price_format_ids"], reason="test")
    db.commit()

    assert sorted(result["target_price_format_ids"]) == sorted([pf_a.id, pf_b.id])
    assert result["compatibility_rows_created"] == 0
    assert result["physical_fanout_target_count"] == 0
    assert result["global_reuse_target_count"] == 2
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id.in_([pf_a.id, pf_b.id])).count() == 0
    for pf in (pf_a, pf_b):
        sources = list_percentile_sources(db=db, price_format_code=pf.code, percentile_source=PERCENTILE_SOURCE_EMIT)
        assert {row["percentile"] for row in sources} == {10, 20, 30, 40, 60}
        rows = list_percentile_product_rows(
            db=db,
            price_format_code=pf.code,
            region="Aktau",
            competitor="Emiti",
            source_key="emit:302",
            percentile_source=PERCENTILE_SOURCE_EMIT,
        )
        assert rows["items"][0]["percentiles"]["10"] == pytest.approx(110.0)
        prep = percentile_preparation_to_dict(db, int(pf.id))
        assert prep["status"] == "ready"
        assert prep["rowsCount"] > 0


def test_global_emit_reuse_authorizes_duplicate_logical_cpl_rows_without_fanout():
    db = _session()
    display = emit_display_name(1106)
    legacy_display = "Emit International 1106"
    target_ids = [1, 2, 3, 4, 5, 6, 11, 13, 32]
    formats = {
        pf_id: PriceFormat(
            id=pf_id,
            code=f"PF{pf_id}",
            name=f"PF{pf_id}",
            branch="Aktau",
            competitor_price_mode="percentile",
            percentile_number=40,
        )
        for pf_id in [*target_ids, 40, 41, 42]
    }
    product = Product(code="SKU-EMIT-1106", name="Emit 1106 Product", provisor_goods_id=1106001, cost=100)
    db.add_all([*formats.values(), product])
    db.flush()

    refreshed = CompetitorPriceList(
        price_format_id=None,
        source_type="emit",
        source_key="emit:1106",
        display_name=display,
        supplier=display,
        branch_name=display,
        competitor_name=display,
        branch_id="1106",
        external_price_list_id="1106",
    )
    db.add(refreshed)
    db.flush()

    logical_rows = {4: refreshed}
    for pf_id in [1, 2, 3, 5, 6, 11, 13, 32]:
        name = legacy_display if pf_id in {1, 6, 32} else display
        row = CompetitorPriceList(
            price_format_id=None,
            source_type="emit",
            source_key="" if pf_id in {1, 2, 6, 32} else "emit:1106",
            display_name=name,
            supplier=name,
            branch_name=name,
            competitor_name=name,
            branch_id="1106",
            external_price_list_id="1106",
        )
        db.add(row)
        db.flush()
        logical_rows[pf_id] = row

    leak_rows = [
        (40, "emit:1108", emit_display_name(1108), emit_display_name(1108), "1108"),
        (41, "emit:1106", "Wrong Branch", "Wrong Branch Competitor", "1106"),
        (42, "emit:1106", display, "Wrong Competitor", "1106"),
    ]
    for pf_id, source_key, branch, competitor, filial_id in leak_rows:
        row = CompetitorPriceList(
            price_format_id=None,
            source_type="emit",
            source_key=source_key,
            display_name=competitor,
            supplier=competitor,
            branch_name=branch,
            competitor_name=competitor,
            branch_id=filial_id,
            external_price_list_id=filial_id,
        )
        db.add(row)
        db.flush()
        logical_rows[pf_id] = row

    for pf_id, row in logical_rows.items():
        _assign(db, formats[pf_id], row, active=True, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)

    for value in (Decimal("100"), Decimal("200")):
        db.add(
            CompetitorPriceListItem(
                price_list_id=refreshed.id,
                product_id=product.id,
                name=product.name,
                provisor_goods_id=1106001,
                distributor_goods_id="1106001",
                distributor_price=value,
            )
        )
    db.add(
        CompetitorPrice(
            price_format_id=6,
            product_id=None,
            source_name=_emit_percentile_config_name(6, "emit:1106", legacy_display, legacy_display, 40),
            supplier=f"{legacy_display} P40",
            coefficient=1,
        )
    )
    db.commit()

    result = recalculate_emit_percentiles_globally(db=db, source_price_list_ids=[refreshed.id])
    db.commit()

    assert result["canonical_price_format_id"] == 4
    assert result["physical_fanout_target_count"] == 0
    assert result["physical_fanout_target_ids"] == []
    assert result["compatibility_rows_created"] == 0
    assert result["global_reuse_target_count"] == 8
    assert result["global_reuse_target_ids"] == [1, 2, 3, 5, 6, 11, 13, 32]
    assert sorted(result["assigned_price_format_ids"]) == target_ids
    assert sorted(result["target_price_format_ids"]) == target_ids

    physical_counts = {
        pf_id: db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == pf_id).count()
        for pf_id in [*target_ids, 40, 41, 42]
    }
    assert physical_counts[4] > 0
    assert all(physical_counts[pf_id] == 0 for pf_id in [1, 2, 3, 5, 6, 11, 13, 32, 40, 41, 42])
    assert db.query(CompetitorPricePercentileSourceSummary).filter(
        CompetitorPricePercentileSourceSummary.price_format_id.in_([1, 2, 3, 5, 6, 11, 13, 32])
    ).count() == 0
    assert refresh_emit_percentile_source_summaries(db=db, price_format_id=1) > 0
    assert db.query(CompetitorPricePercentileSourceSummary).filter(
        CompetitorPricePercentileSourceSummary.price_format_id == 1
    ).count() == 0
    db.add(
        CompetitorPricePercentileSourceSummary(
            price_format_id=1,
            source_type="emit",
            source_key="emit:1106",
            competitor_price_list_id=refreshed.id,
            branch_name=legacy_display,
            competitor_name=legacy_display,
            percentile_scope="regional",
            percentile=10,
            sku_count=999,
            source_count=999,
        )
    )
    db.commit()

    for pf_id in (1, 6, 32):
        sources = list_percentile_sources(db=db, price_format_code=formats[pf_id].code, percentile_source=PERCENTILE_SOURCE_EMIT)
        regional_sources = [row for row in sources if row["sourceKey"] == "emit:1106"]
        assert {row["percentile"] for row in regional_sources} == {10, 20, 30, 40, 60}
        assert len(regional_sources) == 5
        assert {row["region"] for row in regional_sources} == {display}
        cache = load_percentile_price_cache(db, pf_id)
        resolved = resolve_percentile_prices_from_cache(cache, product.id, percentile_number=40)
        assert resolved.prices
        assert resolved.prices[0][0] == Decimal("140.0000000000")

    for pf_id in (40, 41, 42):
        assert list_percentile_sources(db=db, price_format_code=formats[pf_id].code, percentile_source=PERCENTILE_SOURCE_EMIT) == []
        assert load_percentile_price_cache(db, pf_id) == {}


def test_global_emit_reuse_authorizes_production_sized_legacy_source_key_siblings():
    db = _session()
    display = emit_display_name(1108)
    reuse_ids = list(range(50, 98))
    formats = {
        pf_id: PriceFormat(
            id=pf_id,
            code=f"PF{pf_id}",
            name=f"PF{pf_id}",
            branch="Kostanay",
            competitor_price_mode="percentile",
            percentile_number=40,
        )
        for pf_id in [4, *reuse_ids]
    }
    product = Product(code="SKU-EMIT-1108", name="Emit 1108 Product", provisor_goods_id=1108001, cost=100)
    db.add_all([*formats.values(), product])
    db.flush()

    canonical = CompetitorPriceList(
        price_format_id=None,
        source_type="emit",
        source_key="emit:1108",
        display_name=display,
        supplier=display,
        branch_name=display,
        competitor_name=display,
        branch_id="1108",
        external_price_list_id="1108",
    )
    db.add(canonical)
    db.flush()
    _assign(db, formats[4], canonical, active=True, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)

    for pf_id in reuse_ids:
        row = CompetitorPriceList(
            price_format_id=None,
            source_type="emit",
            source_key="" if pf_id % 2 == 0 else "emit:1108",
            display_name=display,
            supplier=display,
            branch_name=display,
            competitor_name=display,
            branch_id="1108",
            external_price_list_id="1108",
        )
        db.add(row)
        db.flush()
        _assign(db, formats[pf_id], row, active=True, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)

    db.add_all(
        [
            CompetitorPriceListItem(
                price_list_id=canonical.id,
                product_id=product.id,
                name=product.name,
                provisor_goods_id=1108001,
                distributor_goods_id="1108001",
                distributor_price=Decimal("100"),
            ),
            CompetitorPriceListItem(
                price_list_id=canonical.id,
                product_id=product.id,
                name=product.name,
                provisor_goods_id=1108001,
                distributor_goods_id="1108001",
                distributor_price=Decimal("200"),
            ),
        ]
    )
    db.commit()

    result = recalculate_emit_percentiles_globally(db=db, source_price_list_ids=[canonical.id])
    db.commit()

    assert result["canonical_price_format_id"] == 4
    assert result["global_reuse_target_count"] == 48
    assert result["global_reuse_target_ids"] == reuse_ids
    assert sorted(result["target_price_format_ids"]) == [4, *reuse_ids]
    assert result["physical_fanout_target_count"] == 0
    assert result["compatibility_rows_created"] == 0
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == 4).count() > 0
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id.in_(reuse_ids)).count() == 0


def test_emit_assignment_post_reuses_pf4_and_is_ready_without_target_rows(monkeypatch):
    from backend.app import main

    Session = _session_factory_static()
    with Session() as db:
        canonical, target, _other, product, price_list = _global_emit_fixture(db)
        _publish_global_emit_fixture(db, product, price_list)
        assignment = db.execute(select(PriceFormatCompetitorAssignment).where(
            PriceFormatCompetitorAssignment.price_format_id == target.id
        )).scalars().one()
        assignment.is_active = False
        db.commit()
        target_id, price_list_id, target_code, product_id = target.id, price_list.id, target.code, product.id

    monkeypatch.setattr("backend.app.services.percentile_preparation.start_percentile_preparation_worker", lambda _id: pytest.fail("worker started"))
    monkeypatch.setattr(competitor_percentiles_module, "_matched_positive_counts_by_price_list", lambda **_kwargs: pytest.fail("raw Emit prices scanned"))
    main.app.dependency_overrides[main.get_db] = lambda: Session()
    _override_admin(main)
    try:
        client = TestClient(main.app)
        response = client.post(f"/api/price-formats/{target_code}/competitor-assignments", json={
            "sourceType": "competitor", "sourceId": price_list_id, "coefficient": 1,
        })
        sources = client.get(f"/api/competitors/percentiles?format_code={target_code}&percentile_source=emit&visibility=assignment")
    finally:
        main.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["percentilePreparation"]["status"] == "ready"
    assert sources.status_code == 200
    assert len([row for row in sources.json() if row["sourceKey"] == "emit:1106"]) == 5
    with Session() as db:
        assert db.scalar(select(PriceFormatCompetitorAssignment.is_active).where(
            PriceFormatCompetitorAssignment.price_format_id == target_id
        )) is True
        assert db.query(Job).filter(Job.type == JOB_TYPE, Job.price_format_id == target_id).count() == 0
        assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == target_id).count() == 0
        assert db.query(CompetitorPricePercentileSourceSummary).filter(
            CompetitorPricePercentileSourceSummary.price_format_id == target_id
        ).count() == 0
        ensure_percentile_ready_for_generation(db, db.get(PriceFormat, target_id))
        cache = load_percentile_price_cache(db, target_id)
        assert resolve_percentile_prices_from_cache(cache, product_id, percentile_number=40).prices[0][0] == 110


def test_many_emit_assignments_reuse_pf4_without_jobs_or_target_writes(monkeypatch):
    db = _session()
    canonical, target, _other, _product, price_list = _global_emit_fixture(db)
    _publish_global_emit_fixture(db, _product, price_list)
    targets = [target]
    for index in range(5):
        pf = PriceFormat(code=f"REUSE-{index}", name=f"REUSE-{index}", branch="Aktau", competitor_price_mode="percentile")
        db.add(pf)
        db.flush()
        _assign(db, pf, price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
        targets.append(pf)
    db.commit()
    monkeypatch.setattr("backend.app.services.percentile_preparation.start_percentile_preparation_worker", lambda _id: pytest.fail("worker started"))

    for pf in targets:
        assert enqueue_percentile_preparation(db=db, price_format_id=pf.id)["status"] == "ready"
        assert len([row for row in list_percentile_sources(db=db, price_format_code=pf.code, percentile_source=PERCENTILE_SOURCE_EMIT)
                    if row["sourceKey"] == "emit:1106"]) == 5
    assert db.query(Job).filter(Job.type == JOB_TYPE).count() == 0
    assert db.query(CompetitorPricePercentile).filter(
        CompetitorPricePercentile.price_format_id.in_([pf.id for pf in targets])
    ).count() == 0


def test_legacy_target_emit_rows_do_not_override_canonical_or_get_rebuilt(monkeypatch):
    db = _session()
    _canonical, target, _other, product, price_list = _global_emit_fixture(db)
    _publish_global_emit_fixture(db, product, price_list)
    db.add(CompetitorPricePercentile(
        price_format_id=target.id, product_id=product.id, competitor_price_list_id=price_list.id,
        source_type="emit", source_key="emit:1106", branch_name="Emit International 1106",
        competitor_name="Emit International 1106", percentile_scope="regional", percentile=40,
        value=Decimal("999"), source_count=1, price_count=1, used_price_count=1, status="Calculated",
    ))
    refresh_emit_percentile_source_summaries(db=db, price_format_id=target.id)
    db.commit()
    monkeypatch.setattr("backend.app.services.percentile_preparation.start_percentile_preparation_worker", lambda _id: pytest.fail("worker started"))

    before = db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == target.id).count()
    assert enqueue_percentile_preparation(db=db, price_format_id=target.id)["status"] == "ready"
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == target.id).count() == before
    assert len([row for row in list_percentile_sources(db=db, price_format_code=target.code, percentile_source=PERCENTILE_SOURCE_EMIT)
                if row["sourceKey"] == "emit:1106" and row["percentile"] == 40]) == 1
    cache = load_percentile_price_cache(db, target.id)
    assert resolve_percentile_prices_from_cache(cache, product.id, percentile_number=40).prices[0][0] == 110


def test_refresh_path_skips_target_emit_but_keeps_pf4_calculation(monkeypatch):
    db = _session()
    canonical, target, _other, product, price_list = _global_emit_fixture(db)
    _assign(db, canonical, price_list, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    _raw = CompetitorPriceListItem(
        price_list_id=price_list.id, product_id=product.id, matched_sku=product.code,
        distributor_goods_id=product.code, distributor_price=Decimal("120"),
    )
    db.add(_raw)
    db.commit()
    seen_ids = []
    original = competitor_percentiles_module._matched_positive_counts_by_price_list

    def capture_raw_scan(*, db, price_list_ids):
        seen_ids.extend(price_list_ids)
        return original(db=db, price_list_ids=price_list_ids)

    monkeypatch.setattr(competitor_percentiles_module, "_matched_positive_counts_by_price_list", capture_raw_scan)
    recalculate_percentiles_for_price_lists(db=db, competitor_price_list_ids=[price_list.id])
    db.commit()
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == canonical.id).count() > 0
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == target.id).count() == 0
    assert seen_ids == [price_list.id]


def test_emit_reuse_requires_canonical_coverage_for_every_assigned_group(monkeypatch):
    db = _session()
    _canonical, target, _other, _product, _existing_price_list = _global_emit_fixture(db)
    _publish_global_emit_fixture(db, _product, _existing_price_list)
    missing = _price_list(db, target, source_key="emit:1108", branch="Other branch", competitor="Other Emit", external_price_list_id="1108")
    missing.source_type = "emit"
    _assign(db, target, missing, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
    db.commit()
    monkeypatch.setattr("backend.app.services.percentile_preparation.start_percentile_preparation_worker", lambda _id: pytest.fail("worker started"))

    status = enqueue_percentile_preparation(db=db, price_format_id=target.id)

    assert status["status"] == "failed"
    assert "emit:1108" in status["lastError"]
    assert db.query(Job).filter(Job.type == JOB_TYPE, Job.price_format_id == target.id).count() == 0
    assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == target.id).count() == 0


def test_mixed_preparation_calculates_local_source_but_skips_emit(monkeypatch):
    Session = _session_factory_static()
    monkeypatch.setattr("backend.app.services.percentile_preparation.SessionLocal", Session)
    with Session() as db:
        _canonical, target, _other, product, _emit = _global_emit_fixture(db)
        _publish_global_emit_fixture(db, product, _emit)
        local = _price_list(db, target, source_key="account:7:plk:local", competitor="Local")
        _assign(db, target, local, percentile_mode=MULTI_PRICE_PERCENTILE_MODE)
        db.add(CompetitorPriceListItem(
            price_list_id=local.id, product_id=product.id, matched_sku=product.code,
            distributor_goods_id=product.code, distributor_price=Decimal("135"),
        ))
        db.commit()
        target_id = target.id
        status = enqueue_percentile_preparation(db=db, price_format_id=target_id, start_worker=False)
        assert status["status"] == "pending"
        with pytest.raises(ValueError, match="not ready"):
            ensure_percentile_ready_for_generation(db, target)
        job_id = status["jobId"]

    run_percentile_preparation_job(job_id)

    with Session() as db:
        assert percentile_preparation_to_dict(db, target_id)["status"] == "ready"
        rows = db.execute(select(CompetitorPricePercentile).where(
            CompetitorPricePercentile.price_format_id == target_id
        )).scalars().all()
        assert rows and "account:7:plk:local" in {row.source_key for row in rows}
        assert "emit:1106" not in {row.source_key for row in rows}
        ensure_percentile_ready_for_generation(db, db.get(PriceFormat, target_id))


def test_old_queued_emit_preparation_job_cannot_write_target_rows(monkeypatch):
    Session = _session_factory_static()
    monkeypatch.setattr("backend.app.services.percentile_preparation.SessionLocal", Session)
    with Session() as db:
        _canonical, target, _other, _product, _emit = _global_emit_fixture(db)
        _publish_global_emit_fixture(db, _product, _emit)
        job = Job(id="old-emit-preparation", type=JOB_TYPE, status="pending", price_format_id=target.id,
                  format_code=target.code, result_json="{}", logs="[]")
        db.add(job)
        db.commit()
        target_id = target.id

    run_percentile_preparation_job("old-emit-preparation")

    with Session() as db:
        assert db.get(Job, "old-emit-preparation").status == "success"
        assert percentile_preparation_to_dict(db, target_id)["status"] == "ready"
        assert db.query(CompetitorPricePercentile).filter(CompetitorPricePercentile.price_format_id == target_id).count() == 0
