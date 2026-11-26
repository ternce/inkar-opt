from datetime import date, datetime
from decimal import Decimal
import csv
import io
import json

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.db import Base
from backend.app.deps import get_db
from backend.app.models import (
    BendRange,
    BranchCost,
    BranchStock,
    CalculatedPrice,
    CompetitorPrice,
    CompetitorPriceList,
    CompetitorPriceListItem,
    CompetitorPricePercentile,
    ListItem,
    MarkupRange,
    NoCompetitorMarkupRange,
    PricingContext,
    PriceFormatCompetitorAssignment,
    PriceFormat,
    PriceList,
    PricingRule,
    PricingRuleCompetitorGapTier,
    Product,
    ProductExtra,
    ProductRating,
    ReferenceImportJob,
    ReferenceUpdateStatus,
    RegularCompetitorPricePercentile,
    RoundingRule,
    UniversalList,
    UniversalListPriceFormat,
)
from backend.app.services.competitors.code_mappings import (
    list_catalog_code_mappings,
    list_product_catalog_code_mappings,
)
from backend.app.services.competitors.percentiles.read_models import (
    list_percentile_product_rows,
    list_percentile_sources,
    percentile_coverage_audit,
)
from backend.app.main import _competitor_column_title, _competitor_columns_for_price_list, _competitor_prices_by_product, _generated_item_dict, app
from backend.app.services.competitor_percentiles import (
    KAZAKHSTAN_REGION,
    KAZAKHSTAN_SCOPE,
    REGIONAL_SCOPE,
    REGULAR_COMPETITOR_SCOPE,
    recalculate_competitor_percentiles,
)
from backend.app.services.competitor_source_config import MULTI_PRICE_PERCENTILE_MODE
from backend.app.services.competitors.percentiles.sources import PERCENTILE_SOURCE_COMPETITOR, PERCENTILE_SOURCE_EMIT, percentile_source_id
from backend.app.services.competitor_matching import rebuild_competitor_prices_for_selected
from backend.app.services.competitor_read_models import refresh_price_list_item_counters
from backend.app.services.pricing import (
    MISSING_STOCK_REFERENCE_ERROR,
    calculate_price_for_product,
    calculate_price_zone,
    calculate_prices,
    _competitor_gap_threshold_from_tiers,
    load_percentile_price_cache,
    resolve_all_competitor_prices,
)
from backend.app.services.references.imports import import_reference_excel
from backend.app.services.pricing_workflow.analytics import build_workflow_analytics
from backend.app.services.pricing_workflow.exports import _export_zone
from backend.app.services.pricing_workflow.workflow import create_workflow_run


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _format(db, *, rounding=None, price_format_id=None):
    pf = PriceFormat(id=price_format_id, code="0001", name="0001", branch="Almaty")
    db.add(pf)
    db.flush()
    if rounding is not None:
        pf.rounding_rule_id = rounding.id
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.15))
    db.add(NoCompetitorMarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.03))
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=0.5))
    db.add(BendRange(price_format_id=pf.id, price_from=2000, bend_percent=0.2))
    db.add(BendRange(price_format_id=pf.id, price_from=5000, bend_percent=0.1))
    db.flush()
    return pf


def _product(db, *, code="SKU-1", cost=2500):
    row = Product(code=code, name=code, cost=cost)
    db.add(row)
    db.flush()
    return row


def _competitor(db, pf, product, source, price):
    db.add(CompetitorPrice(price_format_id=pf.id, product_id=None, source_name=source, supplier=source, coefficient=1))
    db.add(CompetitorPrice(price_format_id=pf.id, product_id=product.id, source_name=source, supplier=source, source_price=price, coefficient=1))
    db.flush()


def _gap_rule(db, pf, *, first_threshold=15, code="GAP_RULE"):
    rule = PricingRule(code=code, name=code)
    db.add(rule)
    db.flush()
    for index, (min_price, max_price, threshold) in enumerate(
        [
            (0, 500, first_threshold),
            (500, 2500, 12),
            (2500, 5000, 10),
            (5000, 10000, 8),
            (10000, 25000, 7),
            (25000, None, 5),
        ]
    ):
        db.add(
            PricingRuleCompetitorGapTier(
                pricing_rule_id=rule.id,
                min_price=min_price,
                max_price=max_price,
                max_gap_percent=threshold,
                sort_order=index,
            )
        )
    pf.pricing_rule_id = rule.id
    pf.pricing_rule = rule.code
    db.flush()
    return rule


def _emit_percentile_column_key(pf, *, source_key, region, competitor, percentile, scope=REGIONAL_SCOPE):
    source_id = percentile_source_id(
        percentile_source=PERCENTILE_SOURCE_EMIT,
        price_format_id=pf.id,
        scope=scope,
        source_key=source_key,
        region=region,
        competitor=competitor,
        percentile=percentile,
    )
    return f"percentile:{source_id}"


def _regular_percentile_column_key(pf, *, identity, competitor, percentile):
    source_id = percentile_source_id(
        percentile_source=PERCENTILE_SOURCE_COMPETITOR,
        price_format_id=pf.id,
        scope=REGULAR_COMPETITOR_SCOPE,
        source_key=identity,
        region="",
        competitor=competitor,
        percentile=percentile,
    )
    return f"percentile:{source_id}"


def _stored_percentile(db, pf, product, *, source_key, region, competitor, percentile, value, scope=REGIONAL_SCOPE):
    db.add(
        CompetitorPricePercentile(
            price_format_id=pf.id,
            product_id=product.id,
            source_type="emit" if str(source_key).startswith("emit:") else "provisor",
            source_key=source_key,
            branch_name=region,
            competitor_name=competitor,
            percentile_scope=scope,
            percentile=percentile,
            value=value,
            source_count=1,
            price_count=1,
            used_price_count=1,
            status="Calculated",
        )
    )
    db.flush()


def _stored_regular_percentile(
    db,
    product,
    *,
    identity,
    competitor,
    percentile,
    value,
    sample_count=3,
    source_count=1,
    min_price=None,
    max_price=None,
):
    db.add(
        RegularCompetitorPricePercentile(
            competitor_identity=identity,
            competitor_name=competitor,
            product_id=product.id,
            percentile=percentile,
            value=value,
            sample_count=sample_count,
            source_count=source_count,
            min_price=min_price,
            max_price=max_price,
        )
    )
    db.flush()


def _assign_emit_percentile_config(db, pf, *, source_key, region, competitor, percentile, coefficient=1):
    source_id = percentile_source_id(
        percentile_source=PERCENTILE_SOURCE_EMIT,
        price_format_id=pf.id,
        scope=REGIONAL_SCOPE,
        source_key=source_key,
        region=region,
        competitor=competitor,
        percentile=percentile,
    )
    source_name = f"percentile:{source_id}"
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=source_name,
            supplier=f"{region} — {competitor} — P{percentile}",
            coefficient=coefficient,
        )
    )
    db.flush()
    return source_name


def _assign_regular_percentile_config(db, pf, *, identity, competitor, percentile, coefficient=1):
    source_name = _regular_percentile_column_key(
        pf,
        identity=identity,
        competitor=competitor,
        percentile=percentile,
    )
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=source_name,
            supplier=f"{competitor} - P{percentile}",
            coefficient=coefficient,
        )
    )
    db.flush()
    return source_name


def _branch_stock(db, product, *, branch_id="1", stock=1):
    db.add(BranchStock(branch_id=branch_id, product_id=product.id, sku=product.code, stock=stock))
    db.flush()


def _branch_cost(db, product, *, branch_id="1", cost=100):
    db.add(BranchCost(branch_id=branch_id, product_id=product.id, sku=product.code, cost=cost))
    db.flush()


def _active_stock_reference(db, *, branch_id="1", rows_count=None):
    row = ReferenceUpdateStatus(
        branch_id=str(branch_id),
        branch_name=str(branch_id),
        data_type="stock",
        status="success",
        rows_count=rows_count if rows_count is not None else db.query(BranchStock).filter(BranchStock.branch_id == str(branch_id)).count(),
        last_updated_at=datetime(2026, 1, 1, 8, 0, 0),
    )
    db.add(row)
    db.flush()
    return row


def _active_cost_reference(db, *, branch_id="1", rows_count=None):
    row = ReferenceUpdateStatus(
        branch_id=str(branch_id),
        branch_name=str(branch_id),
        data_type="cost",
        status="success",
        rows_count=rows_count if rows_count is not None else db.query(BranchCost).filter(BranchCost.branch_id == str(branch_id)).count(),
        last_updated_at=datetime(2026, 1, 1, 8, 0, 0),
    )
    db.add(row)
    db.flush()
    return row


def test_export_lookup_populates_percentile_column_without_competitor_price_row():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-ONLY", cost=100)
    source_key = "emit:1108"
    column_key = _emit_percentile_column_key(
        pf,
        source_key=source_key,
        region="Almaty",
        competitor="Emit Almaty",
        percentile=10,
    )
    _stored_percentile(
        db,
        pf,
        product,
        source_key=source_key,
        region="Almaty",
        competitor="Emit Almaty",
        percentile=10,
        value=Decimal("123.45"),
    )

    values = _competitor_prices_by_product(
        db,
        pf=pf,
        product_ids=[product.id],
        columns=[{"key": column_key, "title": "Emit P10"}],
    )

    assert values[product.id][column_key]["price"] == pytest.approx(123.45)


def test_export_lookup_keeps_percentile_levels_separate():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-LEVELS", cost=100)
    source_key = "emit:1108"
    p10_key = _emit_percentile_column_key(
        pf,
        source_key=source_key,
        region="Almaty",
        competitor="Emit Almaty",
        percentile=10,
    )
    p50_key = _emit_percentile_column_key(
        pf,
        source_key=source_key,
        region="Almaty",
        competitor="Emit Almaty",
        percentile=50,
    )
    _stored_percentile(db, pf, product, source_key=source_key, region="Almaty", competitor="Emit Almaty", percentile=10, value=Decimal("100"))
    _stored_percentile(db, pf, product, source_key=source_key, region="Almaty", competitor="Emit Almaty", percentile=50, value=Decimal("500"))

    values = _competitor_prices_by_product(
        db,
        pf=pf,
        product_ids=[product.id],
        columns=[{"key": p10_key}, {"key": p50_key}],
    )

    assert values[product.id][p10_key]["price"] == pytest.approx(100)
    assert values[product.id][p50_key]["price"] == pytest.approx(500)


def test_export_lookup_keeps_local_and_kazakhstan_percentile_scopes_separate():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-SCOPES", cost=100)
    local_key = _emit_percentile_column_key(
        pf,
        source_key="emit:1108",
        region="Almaty",
        competitor="Emit",
        percentile=10,
    )
    kz_key = _emit_percentile_column_key(
        pf,
        source_key="emit:kazakhstan:Emit",
        region=KAZAKHSTAN_REGION,
        competitor="Emit",
        percentile=10,
        scope=KAZAKHSTAN_SCOPE,
    )
    _stored_percentile(db, pf, product, source_key="emit:1108", region="Almaty", competitor="Emit", percentile=10, value=Decimal("111"))
    _stored_percentile(
        db,
        pf,
        product,
        source_key="emit:kazakhstan:Emit",
        region=KAZAKHSTAN_REGION,
        competitor="Emit",
        percentile=10,
        value=Decimal("999"),
        scope=KAZAKHSTAN_SCOPE,
    )

    values = _competitor_prices_by_product(
        db,
        pf=pf,
        product_ids=[product.id],
        columns=[{"key": local_key}, {"key": kz_key}],
    )

    assert values[product.id][local_key]["price"] == pytest.approx(111)
    assert values[product.id][kz_key]["price"] == pytest.approx(999)


def test_export_lookup_leaves_missing_percentile_cell_empty():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-MISSING", cost=100)
    column_key = _emit_percentile_column_key(
        pf,
        source_key="emit:1108",
        region="Almaty",
        competitor="Emit",
        percentile=10,
    )

    values = _competitor_prices_by_product(
        db,
        pf=pf,
        product_ids=[product.id],
        columns=[{"key": column_key}],
    )

    assert values.get(product.id, {}).get(column_key) is None


def test_export_lookup_populates_regular_percentile_column_with_exact_key_and_metadata():
    db = _session()
    pf = _format(db)
    product = _product(db, code="REG-PCT", cost=100)
    column_key = _assign_regular_percentile_config(
        db,
        pf,
        identity="медсервис",
        competitor="Медсервис",
        percentile=30,
        coefficient=Decimal("1.05"),
    )
    _stored_regular_percentile(
        db,
        product,
        identity="медсервис",
        competitor="Медсервис Алматы",
        percentile=30,
        value=Decimal("1595.17"),
        sample_count=7,
        source_count=2,
        min_price=Decimal("1500"),
        max_price=Decimal("1700"),
    )

    values = _competitor_prices_by_product(
        db,
        pf=pf,
        product_ids=[product.id],
        columns=[{"key": column_key, "title": "Медсервис - P30", "coefficient": 1.05}],
    )

    cell = values[product.id][column_key]
    assert cell["price"] == pytest.approx(1674.9285)
    assert cell["sourcePrice"] == pytest.approx(1595.17)
    assert cell["sourceType"] == "percentile"
    assert cell["percentileSourceType"] == "regular_competitor"
    assert cell["canonicalIdentity"] == "медсервис"
    assert cell["percentile"] == 30
    assert cell["sampleCount"] == 7
    assert cell["sourceName"] == "Медсервис - P30"
    assert cell["matchedBy"] == "regular_competitor_price_percentiles"


def test_export_lookup_keeps_regular_percentiles_physical_columns_and_missing_cells_separate():
    db = _session()
    pf = _format(db)
    product_with_values = _product(db, code="REG-PCT-HIT", cost=100)
    product_missing = _product(db, code="REG-PCT-MISS", cost=100)
    physical_source = "provisor:account:12:plk:1392"
    _competitor(db, pf, product_with_values, physical_source, Decimal("1400"))
    medservice_key = _assign_regular_percentile_config(
        db,
        pf,
        identity="медсервис",
        competitor="Медсервис",
        percentile=30,
    )
    atamiras_key = _assign_regular_percentile_config(
        db,
        pf,
        identity="атамирас",
        competitor="Атамирас",
        percentile=20,
    )
    _stored_regular_percentile(db, product_with_values, identity="медсервис", competitor="Медсервис", percentile=30, value=Decimal("1595.17"))
    _stored_regular_percentile(db, product_with_values, identity="атамирас", competitor="Атамирас", percentile=20, value=Decimal("1234.50"))

    values = _competitor_prices_by_product(
        db,
        pf=pf,
        product_ids=[product_with_values.id, product_missing.id],
        columns=[
            {"key": physical_source, "coefficient": 1},
            {"key": medservice_key, "title": "Медсервис - P30", "coefficient": 1},
            {"key": atamiras_key, "title": "Атамирас - P20", "coefficient": 1},
        ],
    )

    assert values[product_with_values.id][physical_source]["price"] == pytest.approx(1400)
    assert values[product_with_values.id][medservice_key]["price"] == pytest.approx(1595.17)
    assert values[product_with_values.id][atamiras_key]["price"] == pytest.approx(1234.50)
    assert values.get(product_missing.id, {}).get(medservice_key) is None
    assert values.get(product_missing.id, {}).get(atamiras_key) is None


def test_export_lookup_keeps_ordinary_competitor_columns_unchanged():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PHYSICAL", cost=100)
    _competitor(db, pf, product, "manual:source", 321)

    values = _competitor_prices_by_product(
        db,
        pf=pf,
        product_ids=[product.id],
        columns=[{"key": "manual:source", "coefficient": 1}],
    )

    assert values[product.id]["manual:source"]["price"] == pytest.approx(321)
    assert values[product.id]["manual:source"]["matchedBy"] == ""


def test_export_lookup_batches_percentile_rows_in_one_query():
    db = _session()
    pf = _format(db)
    products = [_product(db, code=f"PCT-BATCH-{idx}", cost=100) for idx in range(3)]
    column_key = _emit_percentile_column_key(
        pf,
        source_key="emit:1108",
        region="Almaty",
        competitor="Emit",
        percentile=10,
    )
    for idx, product in enumerate(products):
        _stored_percentile(
            db,
            pf,
            product,
            source_key="emit:1108",
            region="Almaty",
            competitor="Emit",
            percentile=10,
            value=Decimal(str(100 + idx)),
        )
    query_count = 0

    def _count_percentile_query(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal query_count
        if "competitor_price_percentiles" in statement:
            query_count += 1

    event.listen(db.get_bind(), "before_cursor_execute", _count_percentile_query)
    try:
        values = _competitor_prices_by_product(
            db,
            pf=pf,
            product_ids=[product.id for product in products],
            columns=[{"key": column_key}],
        )
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", _count_percentile_query)

    assert query_count == 1
    assert [values[product.id][column_key]["price"] for product in products] == pytest.approx([100, 101, 102])


def _pricing_generation_select_count(product_count: int) -> int:
    db = _session()
    pf = _format(db)
    pf.branch = "1"
    db.add_all(
        [
            CompetitorPrice(price_format_id=pf.id, product_id=None, source_name="manual:a", supplier="Source A", coefficient=1),
            CompetitorPrice(price_format_id=pf.id, product_id=None, source_name="manual:b", supplier="Source B", coefficient=1),
        ]
    )
    products = []
    for idx in range(product_count):
        product = _product(db, code=f"BATCH-PRICE-{idx:03d}", cost=100 + idx)
        products.append(product)
        db.add(ProductExtra(product_id=product.id, manufacturer=f"Maker {idx % 3}"))
        db.add(ProductRating(branch_id="", product_id=product.id, sku=product.code, rating_type="global", rating=idx % 5))
        db.add(ProductRating(branch_id="1", product_id=product.id, sku=product.code, rating_type="local", rating=idx % 7))
        db.add(CompetitorPrice(price_format_id=pf.id, product_id=product.id, source_name="manual:a", supplier="Source A", source_price=150 + idx, coefficient=1))
        db.add(CompetitorPrice(price_format_id=pf.id, product_id=product.id, source_name="manual:b", supplier="Source B", source_price=140 + idx, coefficient=1))
    _activate_all_products_for_generation(db)
    db.commit()

    select_count = 0

    def _count_select(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal select_count
        if str(statement).lstrip().upper().startswith("SELECT"):
            select_count += 1

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", _count_select)
    try:
        calculate_prices(
            db=db,
            price_format_code=pf.code,
            price_list_number=f"BATCH-QUERY-{product_count}",
            as_of=date.today(),
            activation_date=None,
            user="test",
            force_new_price_list=True,
        )
    finally:
        event.remove(engine, "before_cursor_execute", _count_select)
    return select_count


def test_pricing_generation_batches_read_queries_for_product_set():
    five_products = _pricing_generation_select_count(5)
    twenty_five_products = _pricing_generation_select_count(25)

    assert five_products <= 40
    assert twenty_five_products <= five_products + 20


def _activate_all_products_for_generation(db, *, branch_id="1"):
    products = db.query(Product).all()
    for product in products:
        if db.query(BranchStock).filter(BranchStock.branch_id == str(branch_id), BranchStock.product_id == product.id).one_or_none() is None:
            _branch_stock(db, product, branch_id=str(branch_id))
        if db.query(BranchCost).filter(BranchCost.branch_id == str(branch_id), BranchCost.product_id == product.id).one_or_none() is None:
            _branch_cost(db, product, branch_id=str(branch_id), cost=float(product.cost or 0))
    existing = db.query(ReferenceUpdateStatus).filter(
        ReferenceUpdateStatus.branch_id == str(branch_id),
        ReferenceUpdateStatus.data_type == "stock",
    ).one_or_none()
    if existing is None:
        _active_stock_reference(db, branch_id=str(branch_id), rows_count=len(products))
    else:
        existing.status = "success"
        existing.rows_count = len(products)
        existing.last_updated_at = datetime(2026, 1, 1, 8, 0, 0)
        db.flush()
    cost_existing = db.query(ReferenceUpdateStatus).filter(
        ReferenceUpdateStatus.branch_id == str(branch_id),
        ReferenceUpdateStatus.data_type == "cost",
    ).one_or_none()
    if cost_existing is None:
        _active_cost_reference(db, branch_id=str(branch_id), rows_count=len(products))
    else:
        cost_existing.status = "success"
        cost_existing.rows_count = len(products)
        cost_existing.last_updated_at = datetime(2026, 1, 1, 8, 0, 0)
        db.flush()


def _xlsx_bytes(rows):
    workbook = Workbook()
    worksheet = workbook.active
    for row in rows:
        worksheet.append(row)
    bio = io.BytesIO()
    workbook.save(bio)
    return bio.getvalue()


def _stock_rows(prefix: str, count: int):
    return [["Материал", "Наименование", "Остаток"]] + [[f"{prefix}-{idx:05d}", f"{prefix} {idx}", 1] for idx in range(count)]


def _generated_codes(db):
    return {
        code
        for (code,) in db.query(Product.code)
        .join(CalculatedPrice, CalculatedPrice.product_id == Product.id)
        .all()
    }


def _list_item(db, product, list_type, value, *, pf=None, status="active", start_date=None, end_date=None):
    row = UniversalList(
        code=f"UL-{list_type}-{product.code}",
        name=f"{list_type} list",
        type=list_type,
        status=status,
        start_date=start_date,
        end_date=end_date,
        price_format_id=pf.id if pf is not None else None,
    )
    db.add(row)
    db.flush()
    db.add(ListItem(universal_list_id=row.id, product_id=product.id, value=value))
    db.flush()
    return row


def _workflow_context(db, *, branch_id="1"):
    row = PricingContext(branch_id=str(branch_id), region="Almaty", sales_channel="retail", name=f"ctx-{branch_id}")
    db.add(row)
    db.flush()
    return row


def _workflow_price_list_source(db, pf, *, product=None, price=Decimal("1904.80"), source_key="medservice", competitor="Medservice"):
    row = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key=source_key,
        display_name=competitor,
        supplier=competitor,
        branch_name="Almaty",
        competitor_name=competitor,
    )
    db.add(row)
    db.flush()
    if product is not None:
        db.add(
            CompetitorPriceListItem(
                price_list_id=row.id,
                product_id=product.id,
                matched_sku=product.code,
                distributor_goods_id=product.code,
                distributor_goods_name=product.name,
                distributor_price=price,
                match_type="matched",
            )
        )
        db.flush()
        refresh_price_list_item_counters(db=db, price_list_ids=[row.id])
    return row


def _workflow_payload(context, pf, source, *, percentile_sources, price_list_number):
    return {
        "pricingContextId": context.id,
        "priceFormatId": pf.id,
        "competitorSources": [{"id": source.id, "enabled": True, "coefficient": 1}],
        "percentileSources": percentile_sources,
        "priceListNumber": price_list_number,
        "user": "test",
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Медсервис (Костанай) — Медсервис (Костанай) — Aksai4/83", "Медсервис (Костанай) — Aksai4/83"),
        ("Стофарм средняя цена (Астана) — Стофарм средняя цена (Астана) — magMereke", "Стофарм средняя цена (Астана) — magMereke"),
        ("Optimus pharm (Астана) — Optimus pharm (Астана) — 8mkr8a", "Optimus pharm (Астана) — 8mkr8a"),
        ("Источник — Другой филиал — account", "Источник — Другой филиал — account"),
    ],
)
def test_competitor_column_title_removes_only_adjacent_duplicates(raw, expected):
    assert _competitor_column_title(raw) == expected


def test_bend_is_selected_by_competitor_price_not_product_cost():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=2500)
    _competitor(db, pf, product, "manual:expensive", 9000)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(debug["bend_percent_used"]) == 0.1
    assert float(debug["chosen_competitor_price"]) == 9000
    assert float(price) == 8991.0


def test_price_generation_uses_stock_membership_and_keeps_missing_cost_rows():
    db = _session()
    pf = _format(db)
    in_both = _product(db, code="REF-BOTH", cost=100)
    cost_only = _product(db, code="REF-COST-ONLY", cost=100)
    stock_only = _product(db, code="REF-STOCK-ONLY", cost=100)
    _product(db, code="REF-MISSING-BOTH", cost=100)

    _branch_stock(db, in_both, branch_id="1")
    _branch_cost(db, in_both, branch_id="1")
    _branch_cost(db, cost_only, branch_id="1")
    _branch_stock(db, stock_only, branch_id="1")
    _active_stock_reference(db, branch_id="1")
    _active_cost_reference(db, branch_id="1")

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="REF-FILTER-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    generated_skus = {
        sku
        for (sku,) in db.query(Product.code)
        .join(CalculatedPrice, CalculatedPrice.product_id == Product.id)
        .all()
    }
    assert count == 2
    assert generated_skus == {"REF-BOTH", "REF-STOCK-ONLY"}
    stock_only_row = db.query(CalculatedPrice).filter(CalculatedPrice.product_id == stock_only.id).one()
    assert float(stock_only_row.final_price) == 0.0
    assert float(stock_only_row.mdc_price) == 0.0
    assert stock_only_row.competitor_price is None
    assert stock_only_row.applied_reason == "Нет себестоимости, расчет не выполнен"


def test_stock_200_cost_190_generates_200_rows_with_10_zero_prices():
    db = _session()
    pf = _format(db)
    products = [_product(db, code=f"STOCK200-{idx:03d}", cost=999) for idx in range(200)]
    for product in products:
        _branch_stock(db, product, branch_id="1")
    for product in products[:190]:
        _branch_cost(db, product, branch_id="1", cost=100)
    _active_stock_reference(db, branch_id="1")
    _active_cost_reference(db, branch_id="1")

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-STOCK-200-COST-190",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    assert count == 200
    assert db.query(CalculatedPrice).count() == 200
    assert db.query(CalculatedPrice).filter(CalculatedPrice.final_price == 0).count() == 10


def test_successful_new_stock_import_replaces_old_scope_and_generation_uses_new_scope():
    db = _session()
    pf = _format(db)
    old_rows = [["Материал", "Наименование", "Остаток"]] + [[f"OLD-{idx:03d}", f"Old {idx}", 1] for idx in range(200)]
    old_job = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes(old_rows),
        filename="old-stock.xlsx",
    )
    assert old_job.status == "success"
    assert db.query(BranchStock).filter(BranchStock.branch_id == "1").count() == 200

    new_rows = [["Материал", "Наименование", "Остаток"]] + [[f"NEW-{idx:04d}", f"New {idx}", 1] for idx in range(4000)]
    new_job = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes(new_rows),
        filename="new-stock.xlsx",
    )
    assert new_job.status == "success"
    assert db.query(BranchStock).filter(BranchStock.branch_id == "1").count() == 4000

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-STOCK-4000",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    generated_codes = {
        code
        for (code,) in db.query(Product.code)
        .join(CalculatedPrice, CalculatedPrice.product_id == Product.id)
        .all()
    }
    assert count == 4000
    assert len(generated_codes) == 4000
    assert not any(code.startswith("OLD-") for code in generated_codes)


def test_running_stock_import_preserves_previous_successful_snapshot_for_generation():
    db = _session()
    pf = _format(db)
    job = import_reference_excel(db=db, data_type="stock", branch_ids=["1"], content=_xlsx_bytes(_stock_rows("RUNOLD", 200)), filename="old.xlsx")
    assert job.status == "success"
    running = ReferenceImportJob(data_type="stock", branch_ids_json='["1"]', filename="running.xlsx", status="running", started_at=datetime(2026, 1, 2, 8, 0, 0))
    db.add(running)
    status = db.query(ReferenceUpdateStatus).filter(ReferenceUpdateStatus.branch_id == "1", ReferenceUpdateStatus.data_type == "stock").one()
    status.current_import_status = "running"
    status.current_import_started_at = running.started_at
    db.flush()

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-RUNNING-STOCK",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    assert count == 200


def test_failed_stock_import_preserves_previous_successful_snapshot_for_generation():
    db = _session()
    pf = _format(db)
    old_job = import_reference_excel(db=db, data_type="stock", branch_ids=["1"], content=_xlsx_bytes(_stock_rows("ERROLD", 200)), filename="old.xlsx")
    assert old_job.status == "success"
    failed_job = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes([["Wrong"], ["ERRNEW00001"]]),
        filename="bad.xlsx",
    )
    assert failed_job.status == "error"

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-FAILED-STOCK",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    status = db.query(ReferenceUpdateStatus).filter(ReferenceUpdateStatus.branch_id == "1", ReferenceUpdateStatus.data_type == "stock").one()
    assert status.status == "success"
    assert status.current_import_status == "error"
    assert count == 200


def test_matching_priority_tracks_successful_stock_snapshots_and_ignores_failed_imports():
    db = _session()
    rows = _stock_rows("QUEUE", 1)
    rows[1][2] = 10
    successful = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes(rows),
        filename="queue-current.xlsx",
    )
    assert successful.status == "success"
    product = db.get(Product, db.query(BranchStock.product_id).filter(BranchStock.branch_id == "1").scalar())
    assert product is not None
    initial = list_product_catalog_code_mappings(db=db, q=product.code, include_candidates=False)["items"][0]
    assert initial["isStockPriority"] is True
    assert initial["stockRegionCount"] == 1
    assert initial["currentStockQty"] == 10

    failed = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes([["Wrong"], [product.code]]),
        filename="queue-failed.xlsx",
    )
    assert failed.status == "error"
    after_failed = list_product_catalog_code_mappings(db=db, q=product.code, include_candidates=False)["items"][0]
    assert after_failed["isStockPriority"] is True
    assert after_failed["currentStockQty"] == 10

    replacement = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes([rows[0], [product.code, "QUEUE 0", 0]]),
        filename="queue-replacement.xlsx",
    )
    assert replacement.status == "success"
    after_replacement = list_product_catalog_code_mappings(db=db, q=product.code, include_candidates=False)["items"][0]
    assert after_replacement["isStockPriority"] is False
    assert after_replacement["stockRegionCount"] == 0
    assert after_replacement["currentStockQty"] == 0


def test_partial_stock_import_preserves_exact_previous_snapshot_without_mixed_rows():
    db = _session()
    pf = _format(db)
    old_job = import_reference_excel(db=db, data_type="stock", branch_ids=["1"], content=_xlsx_bytes(_stock_rows("PARTOLD", 200)), filename="old.xlsx")
    assert old_job.status == "success"
    partial_job = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes([["Материал", "Наименование", "Остаток"], ["PARTNEW00001", "New", 1], ["", "Bad", 1]]),
        filename="partial.xlsx",
    )
    assert partial_job.status == "partial"

    active_codes = {row.sku for row in db.query(BranchStock).filter(BranchStock.branch_id == "1").all()}
    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-PARTIAL-STOCK",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    assert count == 200
    assert len(active_codes) == 200
    assert "PARTNEW00001" not in active_codes


def test_regeneration_removes_stale_calculated_rows_absent_from_new_stock_scope():
    db = _session()
    pf = _format(db)
    old_only = _product(db, code="STALE-OLD-ONLY", cost=100)
    still_present = _product(db, code="STALE-STILL", cost=100)
    _branch_stock(db, old_only, branch_id="1")
    _branch_cost(db, old_only, branch_id="1", cost=100)
    _branch_stock(db, still_present, branch_id="1")
    _branch_cost(db, still_present, branch_id="1", cost=100)
    _active_stock_reference(db, branch_id="1")
    _active_cost_reference(db, branch_id="1")

    initial_count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-STALE-REGEN",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
    )
    assert initial_count == 2

    db.query(BranchStock).filter(BranchStock.branch_id == "1", BranchStock.product_id == old_only.id).delete()
    status = db.query(ReferenceUpdateStatus).filter(
        ReferenceUpdateStatus.branch_id == "1",
        ReferenceUpdateStatus.data_type == "stock",
    ).one()
    status.rows_count = 1
    status.last_updated_at = datetime(2026, 1, 2, 8, 0, 0)
    db.flush()

    regenerated_count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-STALE-REGEN",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
    )
    pl = db.query(PriceList).filter(PriceList.number == "PL-STALE-REGEN").one()
    reconciliation = json.loads(pl.run_reference_versions_json)["generationReconciliation"]

    assert regenerated_count == 1
    assert db.query(CalculatedPrice).filter(CalculatedPrice.product_id == old_only.id).one_or_none() is None
    assert db.query(CalculatedPrice).filter(CalculatedPrice.product_id == still_present.id).one_or_none() is not None
    assert reconciliation["stale_calculated_rows_removed"] == 1


def test_duplicate_stock_sku_rows_generate_distinct_mapped_products_only():
    db = _session()
    pf = _format(db)
    rows = [
        ["Материал", "Наименование", "Остаток"],
        ["DUP-1", "Duplicate", 1],
        ["DUP-1", "Duplicate", 2],
        ["DUP-2", "Second", 3],
    ]
    job = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes(rows),
        filename="duplicates.xlsx",
    )
    assert job.status == "success"

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-DUP-STOCK",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )
    pl = db.query(PriceList).filter(PriceList.number == "PL-DUP-STOCK").one()
    reconciliation = json.loads(pl.run_reference_versions_json)["generationReconciliation"]

    assert count == 2
    assert db.query(CalculatedPrice).count() == 2
    assert reconciliation["duplicate_stock_skus"] == 1


def test_empty_successful_stock_import_activates_empty_snapshot_and_blocks_generation():
    db = _session()
    pf = _format(db)
    old_job = import_reference_excel(db=db, data_type="stock", branch_ids=["1"], content=_xlsx_bytes(_stock_rows("EMPTYOLD", 200)), filename="old.xlsx")
    assert old_job.status == "success"
    empty_job = import_reference_excel(
        db=db,
        data_type="stock",
        branch_ids=["1"],
        content=_xlsx_bytes([["Материал", "Наименование", "Остаток"]]),
        filename="empty.xlsx",
    )
    assert empty_job.status == "success"
    assert db.query(BranchStock).filter(BranchStock.branch_id == "1").count() == 0

    with pytest.raises(ValueError, match=MISSING_STOCK_REFERENCE_ERROR):
        calculate_prices(
            db=db,
            price_format_code=pf.code,
            price_list_number="PL-EMPTY-STOCK",
            as_of=date.today(),
            activation_date=None,
            user="test",
            region_id=1,
            force_new_price_list=True,
        )


def test_stock_activation_commit_failure_keeps_previous_snapshot_active(monkeypatch):
    db = _session()
    old_job = import_reference_excel(db=db, data_type="stock", branch_ids=["1"], content=_xlsx_bytes(_stock_rows("FAILOLD", 200)), filename="old.xlsx")
    assert old_job.status == "success"
    original_commit = db.commit
    calls = {"count": 0}

    def fail_second_commit():
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("activation commit failed")
        return original_commit()

    monkeypatch.setattr(db, "commit", fail_second_commit)
    failed_job = import_reference_excel(db=db, data_type="stock", branch_ids=["1"], content=_xlsx_bytes(_stock_rows("FAILNEW", 4000)), filename="new.xlsx")

    assert failed_job.status == "error"
    assert db.query(BranchStock).filter(BranchStock.branch_id == "1").count() == 200
    status = db.query(ReferenceUpdateStatus).filter(ReferenceUpdateStatus.branch_id == "1", ReferenceUpdateStatus.data_type == "stock").one()
    assert status.status == "success"
    assert status.current_import_status == "error"


def test_generation_blocks_without_successful_active_stock_reference():
    db = _session()
    pf = _format(db)
    product = _product(db, code="NO-ACTIVE-STOCK", cost=100)
    _branch_stock(db, product, branch_id="1")

    with pytest.raises(ValueError, match=MISSING_STOCK_REFERENCE_ERROR):
        calculate_prices(
            db=db,
            price_format_code=pf.code,
            price_list_number="REF-NO-STOCK-PL",
            as_of=date.today(),
            activation_date=None,
            user="test",
            region_id=1,
            force_new_price_list=True,
        )


def test_missing_branch_cost_keeps_product_and_skips_competitor_and_list_pricing():
    db = _session()
    pf = _format(db)
    product = _product(db, code="MISSING-BRANCH-COST", cost=1000)
    _branch_stock(db, product, branch_id="1")
    _active_stock_reference(db, branch_id="1")
    _competitor(db, pf, product, "manual:competitor", 50)
    fixed_list = _list_item(db, product, "fixed_price", 123, pf=pf)

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-MISSING-BRANCH-COST",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    assert count == 1
    assert float(cp.final_price) == 0.0
    assert float(cp.mdc_price) == 0.0
    assert cp.competitor_price is None
    assert cp.applied_list_id is None
    assert str(fixed_list.id) not in cp.applied_list_ids
    assert cp.applied_reason == "Нет себестоимости, расчет не выполнен"


def test_explicit_exclude_from_pricing_removes_stock_product_and_reports_reconciliation():
    db = _session()
    pf = _format(db)
    excluded = _product(db, code="STOCK-EXCLUDED", cost=100)
    included = _product(db, code="STOCK-INCLUDED", cost=100)
    for product in (excluded, included):
        _branch_stock(db, product, branch_id="1")
        _branch_cost(db, product, branch_id="1", cost=100)
    _active_stock_reference(db, branch_id="1")
    _active_cost_reference(db, branch_id="1")
    _list_item(db, excluded, "exclude_from_pricing", 1, pf=pf)

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-STOCK-EXCLUSION",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )
    pl = db.query(PriceList).filter(PriceList.number == "PL-STOCK-EXCLUSION").one()
    reconciliation = json.loads(pl.run_reference_versions_json)["generationReconciliation"]

    assert count == 1
    assert [row.product_id for row in db.query(CalculatedPrice).all()] == [included.id]
    assert reconciliation["excluded_by_universal_lists"] == 1
    assert reconciliation["calculated_rows"] == 1


def test_stock_branch_isolation_for_generation():
    db = _session()
    pf = _format(db)
    branch_one = _product(db, code="BRANCH-1-SKU", cost=100)
    branch_two = _product(db, code="BRANCH-2-SKU", cost=100)
    _branch_stock(db, branch_one, branch_id="1")
    _branch_cost(db, branch_one, branch_id="1", cost=100)
    _branch_stock(db, branch_two, branch_id="2")
    _branch_cost(db, branch_two, branch_id="2", cost=100)
    _active_stock_reference(db, branch_id="1")
    _active_cost_reference(db, branch_id="1")
    _active_stock_reference(db, branch_id="2")
    _active_cost_reference(db, branch_id="2")

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-BRANCH-ONE-ONLY",
        as_of=date.today(),
        activation_date=None,
        user="test",
        region_id=1,
        force_new_price_list=True,
    )

    generated_codes = {
        code
        for (code,) in db.query(Product.code)
        .join(CalculatedPrice, CalculatedPrice.product_id == Product.id)
        .all()
    }
    assert count == 1
    assert generated_codes == {"BRANCH-1-SKU"}


def test_competitor_iteration_chooses_first_candidate_at_or_above_mdc():
    db = _session()
    rounding = RoundingRule(code="R01", name="R01", mode="math", precision=2, step=0.01)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    product = _product(db, cost=2500)
    _competitor(db, pf, product, "manual:low", 2850)
    _competitor(db, pf, product, "manual:second", 2900)
    _competitor(db, pf, product, "manual:high", 3000)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["chosen_competitor_source"] == "manual:high"
    assert debug["chosen_competitor_rank"] == 3
    assert float(price) == 2994.0
    assert debug["zone"] == "right"


def test_competitor_price_never_falls_below_mdc_after_rounding():
    db = _session()
    rounding = RoundingRule(code="DOWN", name="DOWN", mode="down", precision=2, step=0.01)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0))
    product = _product(db, cost=100.009)
    _competitor(db, pf, product, "manual:low", 100)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(debug["base_price"]) == 100.009
    assert float(price) == 100.01
    assert price >= debug["base_price"]


def test_rounding_rule_from_price_format_is_used():
    db = _session()
    rounding = RoundingRule(code="UP05", name="UP05", mode="up", precision=2, step=0.05)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    product = _product(db, cost=10)
    _competitor(db, pf, product, "manual:source", 12.01)

    price, _debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 11.95


def test_no_competitor_candidate_below_mdc_is_bumped_to_mdc():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["reason"] == "no_competitor_markup_bumped_to_mdc"
    assert float(price) == 117.65
    assert price >= debug["base_price"]


def test_no_competitor_candidate_above_mdc_is_kept():
    db = _session()
    pf = _format(db)
    db.query(NoCompetitorMarkupRange).filter(NoCompetitorMarkupRange.price_format_id == pf.id).delete()
    db.add(NoCompetitorMarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.20))
    db.flush()
    product = _product(db, cost=100)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["reason"] == "no_competitor_markup"
    assert float(price) == 125.0
    assert debug["zone"] is None
    assert debug["log"] == "Нет цен выбранных конкурентов. Применена глобальная шкала маржи для товаров без конкурентов."
    assert "20" not in debug["log"]


def test_no_competitor_list_override_keeps_percentage_only_in_second_log():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_markup", 10.5, pf=pf)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-NO-COMP-LIST-LOG",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    payload = _generated_item_dict(db, cp, product, pf, None)
    assert "%" not in payload["pricingCalculationLog"]
    assert payload["listOverrideLog"]["listType"] == "fixed_markup"
    assert payload["listOverrideLog"]["displayValue"] == "10.5%"
    assert payload["appliedListId"] == row.id


@pytest.mark.parametrize(
    ("cost", "margin_fraction", "expected_mdc"),
    [
        (250, 0.25, 333.33),
        (1000, 0.25, 1333.33),
    ],
)
def test_global_margin_range_uses_margin_formula(cost, margin_fraction, expected_mdc):
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=margin_fraction))
    db.flush()
    product = _product(db, cost=cost)

    _price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert round(float(debug["mdc_price"]), 2) == expected_mdc


def test_fixed_markup_25_uses_margin_formula_for_mdc():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=250)
    _list_item(db, product, "fixed_markup", 25, pf=pf)

    _price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(debug["mdc_markup_percent"]) == 25.0
    assert round(float(debug["mdc_price"]), 2) == 333.33


def test_fixed_price_list_overrides_generated_price():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_price", 1200, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 1200
    assert debug["reason"] == "fixed_price_list"
    assert debug["applied_list_ids"] == [row.id]


def test_fixed_price_2500_is_final_price_not_percent_markup():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_price", 2500, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 2500.0
    assert float(debug["mdc_markup_percent"]) == 15.0
    assert round(float(debug["mdc_price"]), 2) == 117.65
    assert debug["applied_rule_type"] == "fixed_price"
    assert debug["applied_list_ids"] == [row.id]


def test_fixed_price_zone_uses_lowest_available_competitor_when_chosen_is_empty():
    db = _session()
    rounding = RoundingRule(code="R01", name="R01", mode="math", precision=2, step=0.01)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    product = _product(db, cost=100, code="FIXED-ZONE")
    _list_item(db, product, "fixed_price", 243.39, pf=pf)
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=product.id,
            source_name="manual:available",
            supplier="manual:available",
            source_price=244.43,
            coefficient=1,
        )
    )
    db.flush()

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 243.39
    assert debug["competitor_price"] is None
    assert debug["chosen_competitor_price"] is None
    assert debug["selected_competitor_price"] is None
    assert float(debug["lowest_competitor_price"]) == 244.43
    assert debug["zone"] == "left"


def test_fixed_markup_zone_uses_lowest_available_competitor_when_list_bypasses_selection():
    db = _session()
    rounding = RoundingRule(code="R-FM-ZONE", name="R-FM-ZONE", mode="math", precision=2, step=0.01)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    product = _product(db, cost=100, code="FIXED-MARKUP-ZONE")
    _list_item(db, product, "fixed_markup", 10, pf=pf)
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=product.id,
            source_name="manual:available",
            supplier="manual:available",
            source_price=115,
            coefficient=1,
        )
    )
    db.flush()

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert round(float(price), 2) == 111.11
    assert debug["competitor_price"] is None
    assert debug["chosen_competitor_price"] is None
    assert float(debug["lowest_competitor_price"]) == 115.0
    assert debug["zone"] == "left"


def test_fixed_price_reference_includes_selected_emit_percentile_when_stored_mode_is_regular(monkeypatch):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="FIXED-EMIT-REF", cost=100)
    _list_item(db, product, "fixed_price", Decimal("1500.00"), pf=pf)
    _competitor(db, pf, product, "provisor:medservice", Decimal("1904.80"))
    _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="FIXED-EMIT-REF-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    assert float(cp.final_price) == pytest.approx(1500.00)
    assert cp.competitor_price is None
    assert cp.used_percentile is False
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)
    assert cp.zone == "right"


def test_fixed_price_reference_includes_selected_regular_percentile_when_stored_mode_is_regular():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="FIXED-AMANAT-REF", cost=100)
    _list_item(db, product, "fixed_price", Decimal("1500.00"), pf=pf)
    _competitor(db, pf, product, "provisor:medservice", Decimal("1904.80"))
    _assign_regular_percentile_config(db, pf, identity="аманат", competitor="Аманат", percentile=10)
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="FIXED-AMANAT-REF-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    assert float(cp.final_price) == pytest.approx(1500.00)
    assert cp.competitor_price is None
    assert cp.used_percentile is False
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)
    assert cp.zone == "right"


def test_fixed_markup_reference_includes_selected_regular_percentile_when_stored_mode_is_regular():
    db = _session()
    rounding = RoundingRule(code="R-FM-PCT-REF", name="R-FM-PCT-REF", mode="math", precision=2, step=0.01)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="FIXED-MARKUP-AMANAT-REF", cost=100)
    _list_item(db, product, "fixed_markup", Decimal("10"), pf=pf)
    _competitor(db, pf, product, "provisor:medservice", Decimal("1904.80"))
    _assign_regular_percentile_config(db, pf, identity="аманат", competitor="Аманат", percentile=10)
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="FIXED-MARKUP-AMANAT-REF-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    assert float(cp.final_price) == pytest.approx(111.11)
    assert cp.competitor_price is None
    assert cp.used_percentile is False
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)
    assert cp.zone == "left"


def test_fixed_markup_list_overrides_default_markup():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_markup", 5, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 105.26
    assert debug["reason"] == "fixed_markup_list_final"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "fixed_markup"
    assert float(debug["mdc_markup_percent"]) == 5.0
    assert float(debug["mdc_price"]) == 105.26
    assert float(debug["final_price"]) == 105.26
    assert debug["chosen_competitor_price"] is None
    assert debug["competitor_candidate_price"] is None


def test_percentile_rebuild_includes_products_without_competitors():
    db = _session()
    pf = _format(db)
    with_competitor = _product(db, code="PCT-WITH", cost=100)
    without_competitor = _product(db, code="PCT-WITHOUT", cost=100)
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="manual",
        source_key="pct-source",
        display_name="Percentile Source",
        supplier="Percentile Source",
        branch_name="Almaty",
        competitor_name="Competitor A",
    )
    db.add(price_list)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=price_list.id,
            is_active=True,
            coefficient=1,
        )
    )
    db.add(
        CompetitorPriceListItem(
            price_list_id=price_list.id,
            product_id=with_competitor.id,
            distributor_price=150,
        )
    )
    db.flush()

    summary = recalculate_competitor_percentiles(db=db, price_format_id=pf.id)
    with_rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == with_competitor.id)
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .all()
    )
    without_rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == without_competitor.id)
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .all()
    )

    assert summary["rows_created"] == 0
    assert summary["rows_skipped"] == 1
    assert summary["products_processed"] == 0
    assert summary["products_with_competitors"] == 0
    assert len(with_rows) == 0
    assert len(without_rows) == 0


def test_percentile_source_sku_count_matches_full_product_scope():
    db = _session()
    pf = _format(db)
    with_competitor = _product(db, code="PCT-SOURCE-WITH", cost=100)
    _product(db, code="PCT-SOURCE-WITHOUT", cost=100)
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="manual",
        source_key="pct-source-count",
        display_name="Percentile Count Source",
        supplier="Percentile Count Source",
        branch_name="Almaty",
        competitor_name="Competitor B",
    )
    db.add(price_list)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=price_list.id,
            is_active=True,
            coefficient=1,
        )
    )
    db.add(
        CompetitorPriceListItem(
            price_list_id=price_list.id,
            product_id=with_competitor.id,
            distributor_price=200,
        )
    )
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    sources = list_percentile_sources(db=db, price_format_code=pf.code)
    regional_sources = [source for source in sources if source.get("scope") == REGIONAL_SCOPE]

    assert regional_sources == []


def test_percentile_rebuild_uses_latest_duplicate_row_per_account_sku():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-DUP", cost=100)
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="manual",
        source_key="pct-dup",
        display_name="Account 1",
        supplier="Regular Competitor",
        branch_name="Almaty",
        competitor_name="Regular Competitor",
        account_login="Account 1",
    )
    db.add(price_list)
    db.flush()
    db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=price_list.id, is_active=True))
    db.add(CompetitorPriceListItem(price_list_id=price_list.id, product_id=product.id, distributor_price=100))
    db.flush()
    db.add(CompetitorPriceListItem(price_list_id=price_list.id, product_id=product.id, distributor_price=200))
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == product.id)
        .filter(CompetitorPricePercentile.branch_name == "Almaty")
        .filter(CompetitorPricePercentile.competitor_name == "Regular Competitor")
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .all()
    )
    assert rows == []


def test_multi_price_percentile_source_uses_all_rows_for_one_sku():
    db = _session()
    pf = _format(db)
    product = _product(db, code="000000000001015510", cost=100)
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="manual",
        source_key="emit-almaty",
        display_name="Emit Almaty",
        supplier="Emit",
        branch_name="Almaty",
        competitor_name="Emit",
        account_login="emit",
    )
    db.add(price_list)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=price_list.id,
            is_active=True,
        )
    )
    for price in [7120, 7140, 7090, 7200, 7155, 7105]:
        db.add(CompetitorPriceListItem(price_list_id=price_list.id, product_id=product.id, distributor_price=price))
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == product.id)
        .filter(CompetitorPricePercentile.branch_name == "Almaty")
        .filter(CompetitorPricePercentile.competitor_name == "Emit")
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .all()
    )
    by_percentile = {row.percentile: float(row.value) for row in rows}
    assert by_percentile == {10: 7097.5, 20: 7105.0, 30: 7112.5, 40: 7120.0, 60: 7140.0}
    assert set(by_percentile.values()).isdisjoint({7090.0, 7155.0, 7200.0})
    assert {row.source_count for row in rows} == {1}
    assert {row.used_price_count for row in rows} == {6}
    assert {row.status for row in rows} == {"Calculated"}


def test_emit_multi_price_same_list_goods_id_keeps_all_prices():
    db = _session()
    pf = _format(db, price_format_id=4)
    product = _product(db, code="PCT-EMIT-GOODS", cost=100)
    product.provisor_goods_id = 163571
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
        account_login="emit",
    )
    db.add(price_list)
    db.flush()
    db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=price_list.id, is_active=True))
    for price in [8688.26, 8989.73, 9358.46]:
        db.add(
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                product_id=product.id,
                provisor_goods_id=163571,
                name=product.name,
                filial_id=1106,
                distributor_price=price,
                matched_sku=product.code,
            )
        )
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == product.id)
        .filter(CompetitorPricePercentile.branch_name == "Emit International 1106")
        .filter(CompetitorPricePercentile.competitor_name == "Emit International 1106")
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .all()
    )
    by_percentile = {row.percentile: float(row.value) for row in rows}
    assert {row.used_price_count for row in rows} == {3}
    assert len(set(round(value, 4) for value in by_percentile.values())) > 1
    assert round(by_percentile[10], 3) == 8748.554
    assert round(by_percentile[60], 3) == 9063.476


def test_emit_percentile_rebuild_maps_unmatched_raw_rows_by_goods_id():
    db = _session()
    pf = _format(db, price_format_id=4)
    product = _product(db, code="163571", cost=100)
    product.name = "Catalog medicine N10"
    product.provisor_goods_id = 163571
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
        account_login="emit",
    )
    db.add(price_list)
    db.flush()
    db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=price_list.id, is_active=True))
    for price in [8688.26, 8989.73, 9358.46]:
        db.add(
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                product_id=None,
                provisor_goods_id=163571,
                name=product.name,
                filial_id=1106,
                distributor_price=price,
                matched_sku="",
            )
        )
    db.flush()

    summary = recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == product.id)
        .filter(CompetitorPricePercentile.branch_name == "Emit International 1106")
        .filter(CompetitorPricePercentile.competitor_name == "Emit International 1106")
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .all()
    )
    by_percentile = {row.percentile: float(row.value) for row in rows}
    assert summary["products_with_competitors"] == 1
    assert {row.used_price_count for row in rows} == {3}
    assert len(set(round(value, 4) for value in by_percentile.values())) > 1
    assert round(by_percentile[10], 3) == 8748.554
    assert round(by_percentile[60], 3) == 9063.476


def _build_verified_emit_fixture(db, pf, product, monkeypatch, *, branch, value=None, values=None, source=None):
    monkeypatch.setenv("GLOBAL_EMIT_PERCENTILES", "false")
    if source is None:
        source = CompetitorPriceList(
            price_format_id=pf.id, source_type="emit", source_key="emit:1106",
            branch_name=branch, competitor_name="Emit International 1106",
        )
        db.add(source)
        db.flush()
    prices = (value,) if values is None else values
    db.add_all(
        CompetitorPriceListItem(
            price_list_id=source.id, product_id=product.id, name=product.name, distributor_price=price,
        )
        for price in prices
    )
    db.flush()
    assert recalculate_competitor_percentiles(
        db=db, price_format_id=pf.id, source_price_list_ids=[source.id], require_assignment=False,
    )["raw_price_rows"] == len(prices)


def _generate_with_emit_fixture(db, pf, number, verified_emit):
    def generate():
        return calculate_prices(
            db=db, price_format_code=pf.code, price_list_number=number,
            as_of=date.today(), activation_date=None, user="test", force_new_price_list=True,
        )
    if verified_emit:
        return generate()
    with pytest.raises(ValueError, match="BLOCKED_MISSING_PROVENANCE"):
        generate()
    assert db.scalar(select(PriceList.id).where(PriceList.number == number)) is None


@pytest.mark.parametrize("verified_emit", [False, True], ids=["legacy-blocked", "verified"])
def test_percentile_price_generation_uses_precomputed_rows_without_raw_rebuild(monkeypatch, verified_emit):
    import backend.app.services.pricing as pricing_service

    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "percentile"
    pf.percentile_number = 10
    product = _product(db, code="PCT-PRECOMPUTED", cost=100)
    emit_source = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="emit",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
    )
    db.add(emit_source)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=emit_source.id,
            is_active=True,
            percentile_mode=MULTI_PRICE_PERCENTILE_MODE,
        )
    )
    db.add(
        CompetitorPricePercentile(
            price_format_id=pf.id,
            product_id=product.id,
            branch_name="Emit International 1106",
            competitor_name="Emit International 1106",
            percentile_scope=REGIONAL_SCOPE,
            percentile=10,
            value=120,
            source_count=1,
            price_count=3,
            used_price_count=3,
            status="Calculated",
        )
    )
    db.flush()
    _activate_all_products_for_generation(db)
    if verified_emit:
        _build_verified_emit_fixture(db, pf, product, monkeypatch, source=emit_source,
                                    branch=emit_source.branch_name, value=120)

    def fail_raw_rebuild(**_kwargs):
        raise AssertionError("raw competitor_price_list_items rebuild should not run during percentile generation")

    monkeypatch.setattr(pricing_service, "rebuild_competitor_prices_for_selected", fail_raw_rebuild)

    count = _generate_with_emit_fixture(db, pf, "PCT-PRECOMPUTED-PL", verified_emit)
    if not verified_emit:
        return
    assert count == 1
    calculated = db.query(CalculatedPrice).filter(CalculatedPrice.product_id == product.id).one()
    assert calculated.used_percentile is True
    assert float(calculated.lowest_competitor_price) == 120.0


def test_percentile_price_generation_does_not_recalculate_from_raw_rows(monkeypatch):
    from backend.app.services import competitor_percentiles

    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "percentile"
    pf.percentile_number = 30
    product = _product(db, code="PCT-NO-RAW-RECALC", cost=100)
    emit_source = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="emit",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
    )
    db.add(emit_source)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=emit_source.id,
            is_active=True,
            percentile_mode=MULTI_PRICE_PERCENTILE_MODE,
        )
    )
    _build_verified_emit_fixture(
        db, pf, product, monkeypatch, source=emit_source,
        branch="Emit International 1106", value=Decimal("130"),
    )
    _activate_all_products_for_generation(db)

    def fail_percentile_recalculation(**_kwargs):
        raise AssertionError("raw Emit rows must not be read to recalculate percentiles during price generation")

    monkeypatch.setattr(
        competitor_percentiles,
        "recalculate_competitor_percentiles",
        fail_percentile_recalculation,
    )

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PCT-NO-RAW-RECALC-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    assert count == 1
    calculated = db.query(CalculatedPrice).filter(CalculatedPrice.product_id == product.id).one()
    assert calculated.used_percentile is True
    assert float(calculated.lowest_competitor_price) == 130.0


def test_mixed_price_generation_selects_physical_when_it_wins(monkeypatch):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "mixed"
    product = _product(db, code="MIX-PHYSICAL-WINS", cost=100)
    _competitor(db, pf, product, "provisor:128", Decimal("200"))
    percentile_source = _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("220"))
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="MIX-PHYSICAL-WINS-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).filter(CalculatedPrice.product_id == product.id).one()
    assert cp.used_percentile is False
    assert cp.applied_source_name == "provisor:128"
    assert float(cp.competitor_price) == pytest.approx(200)

    pl = db.query(PriceList).filter(PriceList.number == "MIX-PHYSICAL-WINS-PL").one()
    columns = _competitor_columns_for_price_list(db, pl, pf)
    prices = _competitor_prices_by_product(db, pf=pf, product_ids=[product.id], columns=columns)
    assert prices[product.id][percentile_source]["price"] == pytest.approx(220)


def test_mixed_price_generation_selects_percentile_when_it_wins_and_applies_coefficient_once(monkeypatch):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "mixed"
    product = _product(db, code="MIX-PCT-WINS", cost=80)
    _competitor(db, pf, product, "provisor:arai", Decimal("150"))
    percentile_source = _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
        coefficient=Decimal("1.10"),
    )
    _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("100"))
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="MIX-PCT-WINS-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).filter(CalculatedPrice.product_id == product.id).one()
    stored = db.query(CompetitorPricePercentile).filter_by(percentile=10, percentile_scope=REGIONAL_SCOPE).one()
    assert cp.used_percentile is True
    assert cp.applied_source_name == percentile_source
    assert float(cp.competitor_price) == pytest.approx(110)
    assert float(stored.value) == pytest.approx(100)


def test_mixed_price_generation_keeps_p10_and_p30_separate_candidates(monkeypatch):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "mixed"
    product = _product(db, code="MIX-P10-P30", cost=100)
    _competitor(db, pf, product, "provisor:arai", Decimal("250"))
    p10 = _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    p30 = _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=30,
    )
    # With 11 sorted offers P10 and P30 are the second and fourth values.
    _build_verified_emit_fixture(
        db, pf, product, monkeypatch, branch="Kazakhstan",
        values=(165, 170, 175, 180, 185, 190, 195, 200, 205, 210, 215),
    )
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="MIX-P10-P30-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).filter(CalculatedPrice.product_id == product.id).one()
    pl = db.query(PriceList).filter(PriceList.number == "MIX-P10-P30-PL").one()
    columns = _competitor_columns_for_price_list(db, pl, pf)
    prices = _competitor_prices_by_product(db, pf=pf, product_ids=[product.id], columns=columns)
    assert cp.applied_source_name == p10
    assert p10 in prices[product.id]
    assert p30 in prices[product.id]
    assert prices[product.id][p10]["price"] == pytest.approx(170)
    assert prices[product.id][p30]["price"] == pytest.approx(180)


@pytest.mark.parametrize("verified_emit", [False, True], ids=["legacy-blocked", "verified"])
def test_selected_emit_percentile_participates_when_stored_mode_is_regular(monkeypatch, verified_emit):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="EMIT-P10-REGULAR-MODE", cost=100)
    _competitor(db, pf, product, "provisor:medservice", Decimal("6836.26"))
    percentile_source = _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    _stored_percentile(
        db,
        pf,
        product,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
        value=Decimal("6597.37"),
    )
    _activate_all_products_for_generation(db)
    if verified_emit:
        _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("6597.37"))
    _generate_with_emit_fixture(db, pf, "EMIT-P10-REGULAR-MODE-PL", verified_emit)
    if not verified_emit:
        return

    cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "EMIT-P10-REGULAR-MODE-PL").one()
    assert cp.used_percentile is True
    assert cp.applied_source_name == percentile_source
    assert float(cp.lowest_competitor_price) == pytest.approx(6597.37)
    assert float(cp.competitor_price) == pytest.approx(6597.37)


def test_selected_regular_percentile_participates_when_stored_mode_is_regular():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="AMANAT-P10-REGULAR-MODE", cost=100)
    _competitor(db, pf, product, "provisor:medservice", Decimal("1904.80"))
    percentile_source = _assign_regular_percentile_config(
        db,
        pf,
        identity="аманат",
        competitor="Аманат",
        percentile=10,
    )
    _stored_regular_percentile(
        db,
        product,
        identity="аманат",
        competitor="Аманат",
        percentile=10,
        value=Decimal("1299.20"),
    )
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="AMANAT-P10-REGULAR-MODE-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "AMANAT-P10-REGULAR-MODE-PL").one()
    assert cp.used_percentile is True
    assert cp.applied_source_name == percentile_source
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)
    assert float(cp.competitor_price) == pytest.approx(1299.20)


@pytest.mark.parametrize("verified_emit", [False, True], ids=["legacy-blocked", "verified"])
def test_selected_emit_and_regular_percentiles_merge_with_physical_candidates(monkeypatch, verified_emit):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="PCT-MERGED-CANDIDATES", cost=100)
    _competitor(db, pf, product, "provisor:zerde", Decimal("2136.00"))
    _competitor(db, pf, product, "provisor:medservice", Decimal("1904.80"))
    emit_p10 = _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    amanat_p10 = _assign_regular_percentile_config(
        db,
        pf,
        identity="аманат",
        competitor="Аманат",
        percentile=10,
    )
    _stored_percentile(db, pf, product, source_key="emit:1106", region="Kazakhstan", competitor="Emit International 1106", percentile=10, value=Decimal("1850.372"))
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    if verified_emit:
        _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("1850.372"))
    _generate_with_emit_fixture(db, pf, "PCT-MERGED-CANDIDATES-PL", verified_emit)
    if not verified_emit:
        return

    cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "PCT-MERGED-CANDIDATES-PL").one()
    assert cp.used_percentile is True
    assert cp.applied_source_name == amanat_p10
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)

    cache = load_percentile_price_cache(db, pf.id)
    resolved = resolve_all_competitor_prices(
        db,
        pf,
        product.id,
        percentile_price_cache=cache,
        effective_competitor_price_mode="mixed",
    )
    assert [src for _price, src in resolved.prices] == [
        amanat_p10,
        emit_p10,
        "provisor:medservice",
        "provisor:zerde",
    ]
    assert [float(price) for price, _src in resolved.prices] == pytest.approx([1299.20, 1850.372, 1904.80, 2136.00])

    pl = db.query(PriceList).filter(PriceList.number == "PCT-MERGED-CANDIDATES-PL").one()
    columns = _competitor_columns_for_price_list(db, pl, pf)
    prices = _competitor_prices_by_product(db, pf=pf, product_ids=[product.id], columns=columns)
    assert prices[product.id][amanat_p10]["price"] == pytest.approx(1299.20)
    assert prices[product.id][emit_p10]["price"] == pytest.approx(1850.372)


def test_targeted_percentile_cache_preserves_all_calculated_price_fields(monkeypatch):
    import backend.app.services.pricing as pricing_service

    db = _session()
    formats = []
    scenario_products = [
        _product(db, code="CACHE-PARITY-PHYSICAL", cost=100),
        _product(db, code="CACHE-PARITY-EMIT", cost=100),
        _product(db, code="CACHE-PARITY-REGULAR", cost=100),
        _product(db, code="CACHE-PARITY-MISSING", cost=100),
    ]
    physical_product, emit_product, regular_product, missing_product = scenario_products
    bulk_products = [
        Product(code=f"CACHE-PARITY-BULK-{index:04d}", name=f"Cache parity bulk {index}", cost=100)
        for index in range(1_196)
    ]
    db.add_all(bulk_products)
    db.flush()
    products = [*scenario_products, *bulk_products]

    for index, coefficient in enumerate((Decimal("1.00"), Decimal("1.07")), start=1):
        pf = _format(db)
        pf.code = f"CACHE-PARITY-{index}"
        pf.name = pf.code
        pf.competitor_price_mode = "mixed"
        formats.append(pf)
        for product, price in zip(scenario_products, (180, 250, 300, 220), strict=True):
            _competitor(db, pf, product, f"manual:physical:{index}", Decimal(price))

        _assign_emit_percentile_config(
            db,
            pf,
            source_key="emit:1106",
            region="Kazakhstan",
            competitor="Emit International 1106",
            percentile=10,
            coefficient=coefficient,
        )
        _assign_emit_percentile_config(
            db,
            pf,
            source_key="emit:1108",
            region="Kazakhstan",
            competitor="Emit International 1108",
            percentile=10,
            coefficient=Decimal("0.97"),
        )
        sources = []
        for filial, price in ((1106, 190), (1108, 205)):
            source = CompetitorPriceList(
                price_format_id=pf.id, source_type="emit", source_key=f"emit:{filial}",
                branch_name="Kazakhstan", competitor_name=f"Emit International {filial}",
            )
            db.add(source)
            db.flush()
            sources.append(source.id)
            db.add(CompetitorPriceListItem(
                price_list_id=source.id, product_id=emit_product.id,
                name=emit_product.name, distributor_price=price,
            ))
        monkeypatch.setenv("GLOBAL_EMIT_PERCENTILES", "false")
        recalculate_competitor_percentiles(
            db=db, price_format_id=pf.id, source_price_list_ids=sources, require_assignment=False,
        )
        _assign_regular_percentile_config(
            db,
            pf,
            identity="parity-regular",
            competitor="Parity Regular",
            percentile=30,
            coefficient=Decimal("0.91"),
        )
        _assign_regular_percentile_config(
            db,
            pf,
            identity="parity-missing",
            competitor="Parity Missing",
            percentile=40,
            coefficient=Decimal("1.13"),
        )

    _stored_regular_percentile(
        db,
        regular_product,
        identity="parity-regular",
        competitor="Parity Regular",
        percentile=30,
        value=Decimal("210"),
    )
    db.add_all(
        [BranchStock(branch_id="1", product_id=product.id, sku=product.code, stock=1) for product in products]
    )
    db.add_all(
        [BranchCost(branch_id="1", product_id=product.id, sku=product.code, cost=100) for product in products]
    )
    _active_stock_reference(db, rows_count=len(products))
    _active_cost_reference(db, rows_count=len(products))
    db.commit()

    original_loader = pricing_service.load_percentile_price_cache

    def legacy_full_cache(session, price_format_id, **_kwargs):
        return original_loader(session, price_format_id)

    monkeypatch.setattr(pricing_service, "load_percentile_price_cache", legacy_full_cache)
    for pf in formats:
        calculate_prices(
            db=db,
            price_format_code=pf.code,
            price_list_number=f"{pf.code}-LEGACY",
            as_of=date.today(),
            activation_date=None,
            user="test",
            force_new_price_list=True,
        )

    monkeypatch.setattr(pricing_service, "load_percentile_price_cache", original_loader)
    for pf in formats:
        calculate_prices(
            db=db,
            price_format_code=pf.code,
            price_list_number=f"{pf.code}-TARGETED",
            as_of=date.today(),
            activation_date=None,
            user="test",
            force_new_price_list=True,
        )

    business_columns = [
        column.name
        for column in CalculatedPrice.__table__.columns
        if column.name not in {"id", "price_list_id", "created_at"}
    ]

    def output_for(price_list_number):
        rows = (
            db.query(CalculatedPrice)
            .join(PriceList)
            .filter(PriceList.number == price_list_number)
            .order_by(CalculatedPrice.product_id.asc())
            .all()
        )
        return [{column: getattr(row, column) for column in business_columns} for row in rows]

    for pf in formats:
        legacy_output = output_for(f"{pf.code}-LEGACY")
        targeted_output = output_for(f"{pf.code}-TARGETED")
        assert len(legacy_output) == len(products)
        assert targeted_output == legacy_output

    assert physical_product.id != emit_product.id != regular_product.id != missing_product.id


def test_unselected_percentile_value_does_not_participate_in_generation():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="UNSELECTED-PCT", cost=100)
    _competitor(db, pf, product, "provisor:1075", Decimal("1904.80"))
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="UNSELECTED-PCT-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "UNSELECTED-PCT-PL").one()
    assert cp.used_percentile is False
    assert cp.applied_source_name == "provisor:1075"
    assert float(cp.lowest_competitor_price) == pytest.approx(1904.80)


def test_selected_percentile_missing_product_value_is_ignored_safely():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="MISSING-PCT-VALUE", cost=100)
    _competitor(db, pf, product, "provisor:1075", Decimal("1904.80"))
    _assign_regular_percentile_config(db, pf, identity="медсервис", competitor="Медсервис", percentile=30)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="MISSING-PCT-VALUE-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "MISSING-PCT-VALUE-PL").one()
    assert cp.used_percentile is False
    assert cp.applied_source_name == "provisor:1075"
    assert float(cp.lowest_competitor_price) == pytest.approx(1904.80)


def test_physical_lower_than_selected_percentile_wins_and_percentile_cell_remains_visible():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="PHYSICAL-BEATS-PCT", cost=100)
    _competitor(db, pf, product, "provisor:1075", Decimal("1200.00"))
    percentile_source = _assign_regular_percentile_config(db, pf, identity="аманат", competitor="Аманат", percentile=10)
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PHYSICAL-BEATS-PCT-PL",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "PHYSICAL-BEATS-PCT-PL").one()
    assert cp.used_percentile is False
    assert cp.applied_source_name == "provisor:1075"
    assert float(cp.lowest_competitor_price) == pytest.approx(1200.00)

    pl = db.query(PriceList).filter(PriceList.number == "PHYSICAL-BEATS-PCT-PL").one()
    columns = _competitor_columns_for_price_list(db, pl, pf)
    prices = _competitor_prices_by_product(db, pf=pf, product_ids=[product.id], columns=columns)
    assert prices[product.id][percentile_source]["price"] == pytest.approx(1299.20)


def test_selected_percentile_configs_drive_effective_mode_without_updating_stored_mode(monkeypatch):
    db = _session()
    pf = _format(db)
    product = _product(db, code="MODE-COMPAT", cost=100)
    _competitor(db, pf, product, "provisor:arai", Decimal("200"))
    percentile_source = _assign_emit_percentile_config(
        db,
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("150"))
    _activate_all_products_for_generation(db)

    pf.competitor_price_mode = "regular"
    calculate_prices(db=db, price_format_code=pf.code, price_list_number="MODE-REGULAR-PL", as_of=date.today(), activation_date=None, user="test", force_new_price_list=True)
    regular_cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "MODE-REGULAR-PL").one()
    assert pf.competitor_price_mode == "regular"
    assert regular_cp.used_percentile is True
    assert regular_cp.applied_source_name == percentile_source

    pf.competitor_price_mode = "percentile"
    calculate_prices(db=db, price_format_code=pf.code, price_list_number="MODE-PCT-PL", as_of=date.today(), activation_date=None, user="test", force_new_price_list=True)
    percentile_cp = db.query(CalculatedPrice).join(PriceList).filter(PriceList.number == "MODE-PCT-PL").one()
    assert percentile_cp.used_percentile is True
    assert percentile_cp.applied_source_name == percentile_source


@pytest.mark.parametrize("verified_emit", [False, True], ids=["legacy-blocked", "verified"])
def test_workflow_regular_mode_persists_submitted_emit_percentile_and_generation_uses_it(monkeypatch, verified_emit):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="WF-EMIT-PCT", cost=100)
    context = _workflow_context(db)
    source = _workflow_price_list_source(db, pf, product=product, price=Decimal("1904.80"))
    emit_source_name = _emit_percentile_column_key(
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    _stored_percentile(db, pf, product, source_key="emit:1106", region="Kazakhstan", competitor="Emit International 1106", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)
    if verified_emit:
        _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("1299.20"))

    run = create_workflow_run(
        db=db,
        payload=_workflow_payload(
            context,
            pf,
            source,
            percentile_sources=[{"id": emit_source_name.removeprefix("percentile:"), "enabled": True, "sourceName": "Emit P10"}],
            price_list_number="WF-EMIT-PCT-PL",
        ),
    )

    if not verified_emit:
        assert run.status == "error"
        assert "BLOCKED_MISSING_PROVENANCE" in run.error
        assert db.scalar(select(PriceList.id).where(PriceList.number == "WF-EMIT-PCT-PL")) is None
        return
    assert run.status == "success", run.error
    cfg = db.query(CompetitorPrice).filter(CompetitorPrice.product_id.is_(None), CompetitorPrice.source_name == emit_source_name).one()
    assert cfg.source_name == emit_source_name
    cp = db.query(CalculatedPrice).filter(CalculatedPrice.price_list_id == run.price_list_id).one()
    assert cp.used_percentile is True
    assert cp.applied_source_name == emit_source_name
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)
    assert float(cp.competitor_price) == pytest.approx(1299.20)


def test_workflow_regular_mode_persists_submitted_regular_percentile_and_generation_uses_it():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="WF-AMANAT-PCT", cost=100)
    context = _workflow_context(db)
    source = _workflow_price_list_source(db, pf, product=product, price=Decimal("1904.80"))
    amanat_source_name = _regular_percentile_column_key(pf, identity="аманат", competitor="Аманат", percentile=10)
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    run = create_workflow_run(
        db=db,
        payload=_workflow_payload(
            context,
            pf,
            source,
            percentile_sources=[{"id": amanat_source_name.removeprefix("percentile:"), "enabled": True, "sourceName": "Аманат P10"}],
            price_list_number="WF-AMANAT-PCT-PL",
        ),
    )

    assert run.status == "success", run.error
    cfg = db.query(CompetitorPrice).filter(CompetitorPrice.product_id.is_(None), CompetitorPrice.source_name == amanat_source_name).one()
    assert cfg.source_name == amanat_source_name
    cp = db.query(CalculatedPrice).filter(CalculatedPrice.price_list_id == run.price_list_id).one()
    assert cp.used_percentile is True
    assert cp.applied_source_name == amanat_source_name
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)


def test_workflow_absent_percentile_payload_preserves_existing_emit_and_regular_percentile_configs(monkeypatch):
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    pf.percentile_number = 10
    product = _product(db, code="WF-PCT-ABSENT-PRESERVE", cost=100)
    context = _workflow_context(db)
    source = _workflow_price_list_source(db, pf, product=product, price=Decimal("1904.80"))
    emit_source_name = _emit_percentile_column_key(
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    amanat_source_name = _regular_percentile_column_key(pf, identity="Р°РјР°РЅР°С‚", competitor="РђРјР°РЅР°С‚", percentile=10)
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=emit_source_name,
            supplier="Emit P10",
            coefficient=1,
        )
    )
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=amanat_source_name,
            supplier="РђРјР°РЅР°С‚ P10",
            coefficient=1,
        )
    )
    _build_verified_emit_fixture(db, pf, product, monkeypatch, branch="Kazakhstan", value=Decimal("1299.20"))
    _stored_regular_percentile(db, product, identity="Р°РјР°РЅР°С‚", competitor="РђРјР°РЅР°С‚", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    payload = _workflow_payload(
        context,
        pf,
        source,
        percentile_sources=[],
        price_list_number="WF-PCT-ABSENT-PRESERVE-PL",
    )
    payload.pop("percentileSources")
    run = create_workflow_run(db=db, payload=payload)

    assert run.status == "success", run.error
    source_names = {
        row.source_name
        for row in db.query(CompetitorPrice).filter(CompetitorPrice.product_id.is_(None), CompetitorPrice.source_name.in_([emit_source_name, amanat_source_name])).all()
    }
    assert source_names == {emit_source_name, amanat_source_name}
    snapshot = json.loads(run.run_sources_json or "{}")
    selected_percentile_ids = {f"percentile:{row['id']}" for row in snapshot.get("selectedPercentileSources", [])}
    assert {emit_source_name, amanat_source_name} <= selected_percentile_ids
    cp = db.query(CalculatedPrice).filter(CalculatedPrice.price_list_id == run.price_list_id).one()
    assert cp.used_percentile is True
    assert cp.applied_source_name == emit_source_name
    assert float(cp.lowest_competitor_price) == pytest.approx(1299.20)


def test_workflow_does_not_persist_or_use_available_percentile_when_not_submitted():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="WF-PCT-NOT-SUBMITTED", cost=100)
    context = _workflow_context(db)
    source = _workflow_price_list_source(db, pf, product=product, price=Decimal("1904.80"))
    amanat_source_name = _regular_percentile_column_key(pf, identity="аманат", competitor="Аманат", percentile=10)
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    run = create_workflow_run(
        db=db,
        payload=_workflow_payload(
            context,
            pf,
            source,
            percentile_sources=[],
            price_list_number="WF-PCT-NOT-SUBMITTED-PL",
        ),
    )

    assert run.status == "success", run.error
    assert db.query(CompetitorPrice).filter(CompetitorPrice.product_id.is_(None), CompetitorPrice.source_name == amanat_source_name).one_or_none() is None
    cp = db.query(CalculatedPrice).filter(CalculatedPrice.price_list_id == run.price_list_id).one()
    assert cp.used_percentile is False
    assert cp.applied_source_name != amanat_source_name
    assert cp.lowest_competitor_price is None or float(cp.lowest_competitor_price) != pytest.approx(1299.20)


def test_workflow_deselecting_existing_percentile_config_removes_it_from_generation():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="WF-PCT-DESELECT", cost=100)
    context = _workflow_context(db)
    source = _workflow_price_list_source(db, pf, product=product, price=Decimal("1904.80"))
    amanat_source_name = _regular_percentile_column_key(pf, identity="аманат", competitor="Аманат", percentile=10)
    _stored_regular_percentile(db, product, identity="аманат", competitor="Аманат", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    first = create_workflow_run(
        db=db,
        payload=_workflow_payload(
            context,
            pf,
            source,
            percentile_sources=[{"id": amanat_source_name.removeprefix("percentile:"), "enabled": True, "sourceName": "Аманат P10"}],
            price_list_number="WF-PCT-DESELECT-FIRST",
        ),
    )
    assert first.status == "success", first.error

    second = create_workflow_run(
        db=db,
        payload=_workflow_payload(
            context,
            pf,
            source,
            percentile_sources=[],
            price_list_number="WF-PCT-DESELECT-SECOND",
        ),
    )

    assert second.status == "success", second.error
    assert db.query(CompetitorPrice).filter(CompetitorPrice.product_id.is_(None), CompetitorPrice.source_name == amanat_source_name).one_or_none() is None
    cp = db.query(CalculatedPrice).filter(CalculatedPrice.price_list_id == second.price_list_id).one()
    assert cp.used_percentile is False
    assert cp.applied_source_name != amanat_source_name
    assert cp.lowest_competitor_price is None or float(cp.lowest_competitor_price) != pytest.approx(1299.20)


def test_workflow_snake_case_empty_percentile_payload_removes_existing_percentile_config():
    db = _session()
    pf = _format(db)
    pf.competitor_price_mode = "regular"
    product = _product(db, code="WF-PCT-SNAKE-EMPTY", cost=100)
    context = _workflow_context(db)
    source = _workflow_price_list_source(db, pf, product=product, price=Decimal("1904.80"))
    emit_source_name = _emit_percentile_column_key(
        pf,
        source_key="emit:1106",
        region="Kazakhstan",
        competitor="Emit International 1106",
        percentile=10,
    )
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=None,
            source_name=emit_source_name,
            supplier="Emit P10",
            coefficient=1,
        )
    )
    _stored_percentile(db, pf, product, source_key="emit:1106", region="Kazakhstan", competitor="Emit International 1106", percentile=10, value=Decimal("1299.20"))
    _activate_all_products_for_generation(db)

    payload = {
        "pricing_context_id": context.id,
        "price_format_id": pf.id,
        "competitor_sources": [{"id": source.id, "enabled": True, "coefficient": 1}],
        "percentile_sources": [],
        "price_list_number": "WF-PCT-SNAKE-EMPTY-PL",
        "user": "test",
    }
    run = create_workflow_run(db=db, payload=payload)

    assert run.status == "success", run.error
    assert db.query(CompetitorPrice).filter(CompetitorPrice.product_id.is_(None), CompetitorPrice.source_name == emit_source_name).one_or_none() is None


def test_legacy_physical_competitor_replacement_preserves_percentile_configs():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    try:
        with Session() as db:
            pf = _format(db)
            pf.code = "LEGACY-PHYSICAL-REPLACE"
            physical_a = CompetitorPriceList(
                price_format_id=pf.id,
                source_type="manual",
                source_key="legacy:physical:a",
                display_name="Physical A",
                supplier="Physical A",
                competitor_name="Physical A",
                last_refresh_status="success_zero_items",
            )
            physical_b = CompetitorPriceList(
                price_format_id=pf.id,
                source_type="manual",
                source_key="legacy:physical:b",
                display_name="Physical B",
                supplier="Physical B",
                competitor_name="Physical B",
                price_coefficient=Decimal("1.25"),
                last_refresh_status="success_zero_items",
            )
            db.add_all([physical_a, physical_b])
            db.flush()
            physical_b_id = int(physical_b.id)
            db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=physical_a.id, is_active=True))
            emit_source_name = _emit_percentile_column_key(
                pf,
                source_key="emit:1106",
                region="Kazakhstan",
                competitor="Emit International 1106",
                percentile=10,
            )
            amanat_source_name = _regular_percentile_column_key(pf, identity="Р°РјР°РЅР°С‚", competitor="РђРјР°РЅР°С‚", percentile=10)
            db.add_all(
                [
                    CompetitorPrice(price_format_id=pf.id, product_id=None, source_name="physical:A", supplier="Physical A", coefficient=1),
                    CompetitorPrice(price_format_id=pf.id, product_id=None, source_name=emit_source_name, supplier="Emit P10", coefficient=1),
                    CompetitorPrice(price_format_id=pf.id, product_id=None, source_name=amanat_source_name, supplier="РђРјР°РЅР°С‚ P10", coefficient=1),
                ]
            )
            db.commit()

        client = TestClient(app)
        response = client.post("/api/price-formats/LEGACY-PHYSICAL-REPLACE/competitors", json={"assignedIds": [physical_b_id]})
        assert response.status_code == 200
        assert response.json() == {"format": "LEGACY-PHYSICAL-REPLACE", "assignedIds": [physical_b_id]}

        with Session() as db:
            rows = (
                db.query(CompetitorPrice)
                .filter(CompetitorPrice.product_id.is_(None))
                .order_by(CompetitorPrice.source_name.asc(), CompetitorPrice.id.asc())
                .all()
            )
            source_names = [row.source_name for row in rows]
            assert "physical:A" not in source_names
            assert f"manual:legacy:physical:a" not in source_names
            assert source_names.count("manual:legacy:physical:b") == 1
            assert source_names.count(emit_source_name) == 1
            assert source_names.count(amanat_source_name) == 1
            physical_b = next(row for row in rows if row.source_name == "manual:legacy:physical:b")
            assert physical_b.supplier == "Physical B"
            assert float(physical_b.coefficient) == pytest.approx(1.25)
            active_assignment_ids = {
                row.competitor_price_list_id
                for row in db.query(PriceFormatCompetitorAssignment).filter(PriceFormatCompetitorAssignment.is_active.is_(True)).all()
            }
            assert active_assignment_ids == {physical_b_id}
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_rebuild_competitor_prices_skips_multi_price_emit_raw_items():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-RAW-SKIP", cost=100)
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1106",
        display_name="Emit International 1106",
        supplier="Emit International 1106",
        branch_name="Emit International 1106",
        competitor_name="Emit International 1106",
        account_login="emit",
    )
    db.add(price_list)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=price_list.id,
            is_active=True,
            percentile_mode=MULTI_PRICE_PERCENTILE_MODE,
        )
    )
    for idx, price in enumerate([8933.67, 8952.83, 8973.69], start=1):
        db.add(
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                product_id=product.id,
                provisor_goods_id=163571,
                distributor_goods_id=str(idx),
                filial_id=1106,
                distributor_price=price,
            )
        )
    db.flush()

    def fail_on_raw_item_select(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "competitor_price_list_items" in str(statement).lower():
            raise AssertionError("raw Emit competitor_price_list_items must not be read during generation rebuild")

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", fail_on_raw_item_select)
    try:
        summary = rebuild_competitor_prices_for_selected(db=db, price_format_id=pf.id)
    finally:
        event.remove(engine, "before_cursor_execute", fail_on_raw_item_select)

    assert summary["provisor:emit:1106"]["skippedRawMatching"] is True
    assert db.query(CompetitorPrice).filter(CompetitorPrice.price_format_id == pf.id).count() == 0


def test_multi_price_percentile_ignores_invalid_prices_and_one_price_status():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-MULTI-INVALID", cost=100)
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="manual",
        source_key="future-source",
        display_name="Future Source",
        supplier="Future Source",
        branch_name="Almaty",
        competitor_name="Future Source",
    )
    db.add(price_list)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=price_list.id,
            is_active=True,
            percentile_mode=MULTI_PRICE_PERCENTILE_MODE,
        )
    )
    for price in [None, 0, -1, 777]:
        db.add(CompetitorPriceListItem(price_list_id=price_list.id, product_id=product.id, distributor_price=price))
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == product.id)
        .filter(CompetitorPricePercentile.branch_name == "Almaty")
        .filter(CompetitorPricePercentile.competitor_name == "Future Source")
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .all()
    )
    assert {float(row.value) for row in rows} == {777.0}
    assert {row.source_count for row in rows} == {1}
    assert {row.used_price_count for row in rows} == {1}
    assert {row.status for row in rows} == {"Calculated from one price"}


def test_emit_percentile_matches_excel_percentile_inc_customer_example():
    db = _session()
    pf = _format(db, price_format_id=4)
    product = _product(db, code="000000000001004334", cost=100)
    product.name = "Catalog medicine N10"
    product.provisor_goods_id = 55562
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1108",
        display_name="Emit International 1108",
        supplier="Emit International 1108",
        branch_name="Emit International 1108",
        competitor_name="Emit International 1108",
    )
    db.add(price_list)
    db.flush()
    db.add(
        PriceFormatCompetitorAssignment(
            price_format_id=pf.id,
            competitor_price_list_id=price_list.id,
            is_active=True,
            percentile_mode=MULTI_PRICE_PERCENTILE_MODE,
        )
    )
    prices = [
        1437.32,
        1437.8,
        1448.97,
        1525.19,
        1631.64,
        1412.37,
        1466.65,
        1481.63,
        1448.82,
        1444.96,
        1437.39,
        1426.42,
        1468.7,
        1412.43,
        1445.08,
        1430.61,
        1431.54,
        1443.02,
        1432.06,
        1437.95,
        1441.98,
        1447.2,
        1468.04,
        1436.83,
        1444.93,
        1438.76,
        1441.76,
        1503.08,
        1428.2,
        1436.13,
        1428.81,
        1464.88,
        1409.33,
        1454.94,
        1480.1,
        1435.69,
        1438.23,
    ]
    for price in prices:
        db.add(
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                product_id=product.id,
                provisor_goods_id=product.provisor_goods_id,
                name=product.name,
                distributor_price=price,
            )
        )
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == product.id)
        .filter(CompetitorPricePercentile.percentile_scope == REGIONAL_SCOPE)
        .filter(CompetitorPricePercentile.branch_name == "Emit International 1108")
        .filter(CompetitorPricePercentile.competitor_name == "Emit International 1108")
        .all()
    )
    by_percentile = {row.percentile: row for row in rows}

    assert by_percentile[10].price_count == 37
    assert by_percentile[10].used_price_count == 37
    assert round(float(by_percentile[10].value), 3) == 1427.488
    assert round(float(by_percentile[20].value), 3) == 1431.644
    assert round(float(by_percentile[30].value), 3) == 1436.690
    assert round(float(by_percentile[40].value), 3) == 1437.860
    assert round(float(by_percentile[60].value), 3) == 1444.948


def test_emit_percentile_coverage_counts_all_matched_positive_products():
    db = _session()
    pf = _format(db, price_format_id=4)
    products = [_product(db, code=f"PCT-EMIT-COV-{idx}", cost=100) for idx in range(1, 4)]
    price_list = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key="emit:1108",
        display_name="Emit International 1108",
        supplier="Emit International 1108",
        branch_name="Emit International 1108",
        competitor_name="Emit International 1108",
        account_login="emit",
    )
    db.add(price_list)
    db.flush()
    db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=price_list.id, is_active=True))
    for idx, product in enumerate(products, start=1):
        product.provisor_goods_id = 200000 + idx
        db.add(
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                product_id=product.id,
                provisor_goods_id=product.provisor_goods_id,
                name=product.name,
                filial_id=1108,
                distributor_price=1000 + idx,
                matched_sku=product.code,
            )
        )
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    audit = percentile_coverage_audit(
        db=db,
        price_format_code=pf.code,
        region="Emit International 1108",
        competitor="Emit International 1108",
    )
    browser = list_percentile_product_rows(
        db=db,
        price_format_code=pf.code,
        region="Emit International 1108",
        competitor="Emit International 1108",
        percentile_filter="has_percentile",
        page_size=100,
    )

    assert audit["counts"]["rawEmitRowsImported"] == 3
    assert audit["counts"]["distinctMatchedProductIdsWithPositivePrice"] == 3
    assert audit["counts"]["productsPassedIntoPercentileCalculation"] == 3
    assert audit["counts"]["productsWithStoredPercentileRows"] == 3
    assert audit["dropReasons"]["positiveMatchedProductsMissingStoredPercentiles"] == 0
    assert browser["summary"]["productsWithPercentile"] == 3
    assert browser["total"] == 3


def test_kazakhstan_percentiles_are_calculated_from_regional_percentiles():
    db = _session()
    pf = _format(db)
    product = _product(db, code="PCT-KZ", cost=100)

    def add_source(region: str, account: str, prices: list[float], competitor: str = "Emiti") -> None:
        price_list = CompetitorPriceList(
            price_format_id=pf.id,
            source_type="manual",
            source_key=f"{region}-{account}",
            display_name=account,
            supplier=competitor,
            branch_name=region,
            competitor_name=competitor,
            account_login=account,
        )
        db.add(price_list)
        db.flush()
        db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=price_list.id, is_active=True))
        for price in prices:
            db.add(CompetitorPriceListItem(price_list_id=price_list.id, product_id=product.id, distributor_price=price))

    add_source("Almaty", "Account A", [100])
    add_source("Astana", "Account B", [300])
    add_source("Almaty", "Medservice Account", [1], competitor="Medservice")
    db.flush()

    recalculate_competitor_percentiles(db=db, price_format_id=pf.id)

    kz_rows = (
        db.query(CompetitorPricePercentile)
        .filter(CompetitorPricePercentile.price_format_id == pf.id)
        .filter(CompetitorPricePercentile.product_id == product.id)
        .filter(CompetitorPricePercentile.branch_name == KAZAKHSTAN_REGION)
        .filter(CompetitorPricePercentile.competitor_name == "Emiti")
        .filter(CompetitorPricePercentile.percentile_scope == KAZAKHSTAN_SCOPE)
        .all()
    )
    by_percentile = {row.percentile: float(row.value) for row in kz_rows}
    assert by_percentile[10] == 120.0
    assert by_percentile[20] == 140.0
    assert by_percentile[30] == 160.0
    assert by_percentile[40] == 180.0
    assert by_percentile[60] == 220.0
    assert {row.source_count for row in kz_rows} == {2}


def _percentile_client_with_rows():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    with Session() as db:
        pf = _format(db)
        pf.code = "PCT-API"
        pf.branch = "BRANCH-1"
        with_competitor = _product(db, code="PCT-API-WITH", cost=100)
        with_competitor.provisor_goods_id = 163571
        without_competitor = _product(db, code="PCT-API-WITHOUT", cost=100)
        db.add_all(
            [
                ProductExtra(product_id=with_competitor.id, manufacturer="Maker A"),
                ProductExtra(product_id=without_competitor.id, manufacturer="Maker B"),
                ProductRating(branch_id="", product_id=with_competitor.id, sku=with_competitor.code, rating_type="global", rating=10),
                ProductRating(branch_id="BRANCH-1", product_id=with_competitor.id, sku=with_competitor.code, rating_type="local", rating=20),
            ]
        )
        def add_source(region: str, competitor: str, account: str, price: float) -> None:
            price_list = CompetitorPriceList(
                price_format_id=pf.id,
                source_type="manual",
                source_key=f"{region}-{competitor}-{account}",
                display_name=account,
                supplier=competitor,
                branch_name=region,
                competitor_name=competitor,
                account_login=account,
            )
            db.add(price_list)
            db.flush()
            db.add(
                PriceFormatCompetitorAssignment(
                    price_format_id=pf.id,
                    competitor_price_list_id=price_list.id,
                    is_active=True,
                    coefficient=1,
                    percentile_mode=MULTI_PRICE_PERCENTILE_MODE,
                )
            )
            db.add(
                CompetitorPriceListItem(
                    price_list_id=price_list.id,
                    product_id=with_competitor.id,
                    provisor_goods_id=with_competitor.provisor_goods_id,
                    name=with_competitor.name,
                    distributor_price=price,
                )
            )
            db.flush()
            refresh_price_list_item_counters(db=db, price_list_ids=[price_list.id])

        for idx, price in enumerate([705, 702.23, 710, 685, 690], start=1):
            add_source("Almaty", "Emiti", f"Apteka {idx} Emiti", price)
        add_source("Almaty", "Medservice", "Apteka 1 Medservice", 1)
        add_source("Astana", "Emiti", "Apteka 1 Emiti Astana", 999)
        recalculate_competitor_percentiles(db=db, price_format_id=pf.id)
        db.commit()
    return TestClient(app)


def test_percentile_rows_endpoint_returns_all_rows_and_counters():
    client = _percentile_client_with_rows()
    try:
        response = client.get("/api/competitors/percentile-rows?format_code=PCT-API&region=Almaty&competitor=Emiti&page_size=100")
        assert response.status_code == 200
        payload = response.json()
        by_sku = {row["sku"]: row for row in payload["items"]}

        assert payload["total"] == 2
        assert payload["selectedRegion"] == "Almaty"
        assert payload["selectedCompetitor"] == "Emiti"
        assert len(payload["priceColumns"]) == 5
        assert set(by_sku) == {"PCT-API-WITH", "PCT-API-WITHOUT"}
        pct = by_sku["PCT-API-WITH"]["percentiles"]
        assert round(float(pct["10"]), 3) == 687.0
        assert round(float(pct["20"]), 3) == 689.0
        assert round(float(pct["30"]), 3) == 692.446
        assert round(float(pct["40"]), 3) == 697.338
        assert round(float(pct["60"]), 3) == 703.338
        assert by_sku["PCT-API-WITH"]["competitorCount"] == 5
        assert sorted(v for v in by_sku["PCT-API-WITH"]["branchPrices"].values() if v is not None) == [685, 690, 702.23, 705, 710]
        assert by_sku["PCT-API-WITH"]["status"] == "Рассчитан"
        assert all(value is None for value in by_sku["PCT-API-WITHOUT"]["percentiles"].values())
        assert by_sku["PCT-API-WITHOUT"]["competitorCount"] == 0
        assert by_sku["PCT-API-WITHOUT"]["status"] == "Нет данных"
        assert payload["summary"] == {
            "totalProducts": 2,
            "productsWithPercentile": 1,
            "productsWithoutPercentile": 1,
            "productsWithCompetitors": 1,
            "productsWithoutCompetitors": 1,
            "coveragePercent": 50.0,
        }

        medservice = client.get(
            "/api/competitors/percentile-rows",
            params={"format_code": "PCT-API", "region": "Almaty", "competitor": "Medservice"},
        )
        assert medservice.status_code == 200
        medservice_payload = medservice.json()
        assert medservice_payload["selectedRegion"] == "Almaty"
        assert medservice_payload["selectedCompetitor"] == "Medservice"
        assert len(medservice_payload["priceColumns"]) == 1
        medservice_rows = {row["sku"]: row for row in medservice_payload["items"]}
        medservice_row = medservice_rows["PCT-API-WITH"]
        assert medservice_row["percentiles"] == dict.fromkeys(("10", "20", "30", "40", "60"), 1.0)
        assert medservice_row["competitorCount"] == 1
        missing_row = medservice_rows["PCT-API-WITHOUT"]
        assert all(value is None for value in missing_row["percentiles"].values())
        assert missing_row["competitorCount"] == 0

        astana = client.get("/api/competitors/percentile-rows?format_code=PCT-API&region=Astana&competitor=Emiti&page_size=100")
        assert astana.status_code == 200
        astana_row = {row["sku"]: row for row in astana.json()["items"]}["PCT-API-WITH"]
        assert astana_row["percentiles"]["10"] == 999
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize(
    ("filters", "expected_region", "expected_p10", "expected_offer_count"),
    [
        pytest.param({}, "Almaty", 687.0, 5, id="default-group"),
        pytest.param(
            {"region": "Astana", "competitor": "Medservice"},
            "Astana", 999.0, 1, id="competitor-missing-in-requested-region",
        ),
        pytest.param(
            {"region": "888_Almaty_2026-07-01_wf44", "competitor": "888_Almaty_2026-07-01_wf44"},
            "Almaty", 687.0, 5, id="stale-generated-list-filters",
        ),
    ],
)
def test_percentile_rows_endpoint_uses_available_group_when_selection_is_absent_or_unavailable(
    filters, expected_region, expected_p10, expected_offer_count,
):
    client = _percentile_client_with_rows()
    try:
        response = client.get(
            "/api/competitors/percentile-rows",
            params={"format_code": "PCT-API", **filters},
        )
        assert response.status_code == 200
        payload = response.json()
        by_sku = {row["sku"]: row for row in payload["items"]}

        assert payload["selectedRegion"] == expected_region
        assert payload["selectedCompetitor"] == "Emiti"
        assert payload["total"] == 2
        assert len(payload["priceColumns"]) == expected_offer_count
        assert float(by_sku["PCT-API-WITH"]["percentiles"]["10"]) == pytest.approx(expected_p10)
        assert by_sku["PCT-API-WITH"]["competitorCount"] == expected_offer_count
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_percentile_trace_endpoint_returns_raw_prices_used():
    client = _percentile_client_with_rows()
    try:
        response = client.get(
            "/api/competitors/percentile-trace"
            "?format_code=PCT-API&region=Almaty&competitor=Emiti&sku=PCT-API-WITH"
        )
        assert response.status_code == 200
        payload = response.json()

        assert payload["found"] is True
        assert payload["competitor"] == "Emiti"
        assert payload["region"] == "Almaty"
        assert payload["sku"] == "PCT-API-WITH"
        assert payload["productId"] > 0
        assert payload["rawRowsCount"] == 5
        assert len(payload["sourceAccountIds"]) == 5
        assert {row["goodsId"] for row in payload["rawPricesUsed"]} == {163571}
        assert [row["price"] for row in payload["rawPricesUsed"]] == [705.0, 702.23, 710.0, 685.0, 690.0]
        assert payload["sortedPrices"] == [685.0, 690.0, 702.23, 705.0, 710.0]
        assert payload["priceCount"] == 5
        assert payload["usedPriceCount"] == 5
        assert round(float(payload["percentiles"]["10"]), 3) == 687.0
        assert round(float(payload["percentiles"]["60"]), 3) == 703.338
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_percentile_csv_export_contains_all_rows():
    client = _percentile_client_with_rows()
    try:
        response = client.get("/api/competitors/percentile-rows/export.csv?format_code=PCT-API&region=Almaty&competitor=Emiti")
        assert response.status_code == 200
        text = response.content.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text)))

        assert len(rows) == 2
        assert {row["Код"] for row in rows} == {"PCT-API-WITH", "PCT-API-WITHOUT"}
        assert "Персентиль 10_Emiti" in rows[0]
        assert "Персентиль 60_Emiti" in rows[0]
        assert {row["Status"] for row in rows} == {"Рассчитан", "Нет данных"}
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_percentile_xlsx_export_contains_all_rows():
    client = _percentile_client_with_rows()
    try:
        response = client.get("/api/competitors/percentile-rows/export.xlsx?format_code=PCT-API&region=Almaty&competitor=Emiti")
        assert response.status_code == 200
        wb = load_workbook(io.BytesIO(response.content))
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))

        assert len(rows) == 3
        assert rows[0][0:2] == ("Код", "Название")
        assert "Персентиль 10_Emiti" in rows[0]
        assert "Персентиль 60_Emiti" in rows[0]
        assert {row[0] for row in rows[1:]} == {"PCT-API-WITH", "PCT-API-WITHOUT"}
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_fixed_markup_5_5_overrides_global_20_and_is_persisted_in_logs():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.20))
    product = _product(db, code="FIXED-5-5", cost=1000)
    row = _list_item(db, product, "fixed_markup", 5.5, pf=pf)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-FIXED-5-5",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    payload = _generated_item_dict(db, cp, product, pf, None)
    log_by_label = {line["label"]: line["value"] for line in payload["log"]}

    assert float(cp.markup_percent_used) == 5.5
    assert float(cp.mdc_markup_percent) == 5.5
    assert round(float(cp.mdc_price), 2) == 1058.20
    assert cp.applied_list_id == row.id
    assert cp.applied_list_ids == f"[{row.id}]"
    assert log_by_label["Маржа (наценка)"] == "5.50%"
    assert payload["listOverrideLog"]["affectedField"] == "Маржа для расчёта МДЦ"
    assert "конкуренты и прогиб не применялись" in payload["listOverrideLog"]["action"]


def test_exact_lists_management_audit_skus_apply_overrides_during_generation():
    db = _session()
    rounding = RoundingRule(code="R01", name="R01", mode="math", precision=2, step=0.01)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.20))
    db.flush()

    specs = [
        ("000000000001017768", 8589.64, "fixed_price", Decimal("12100")),
        ("000000000001017769", 5257.77, "fixed_price", Decimal("9000")),
        ("000000000001017758", 3000, "fixed_price", Decimal("4200")),
        ("000000000001003454", 617.50, "max_price", Decimal("900")),
        ("000000000001005967", 559.45, "max_price", Decimal("820")),
        ("000000000001005754", 678.87, "max_price", Decimal("1000")),
        ("000000000001015510", 5000, "min_price", Decimal("7300")),
        ("000000000001015509", 1733.14, "min_price", Decimal("2200")),
        ("000000000001013903", 383, "fixed_markup", Decimal("5.5")),
        ("000000000001015508", 6239.30, "fixed_markup", Decimal("3.3")),
        ("000000000001002221", 10656, "critical_markup", Decimal("4.6")),
        ("000000000001006722", 2312.75, "critical_markup", Decimal("15.5")),
    ]
    expected_by_sku = {sku: (list_type, value, Decimal(str(cost))) for sku, cost, list_type, value in specs}

    for sku, cost, list_type, value in specs:
        product = _product(db, code=sku, cost=cost)
        ul = UniversalList(
            code=f"UL-AUDIT-{list_type}-{sku}",
            name=f"audit {list_type}",
            type=list_type,
            status="active",
            price_format_id=None,
        )
        db.add(ul)
        db.flush()
        db.add(UniversalListPriceFormat(universal_list_id=ul.id, price_format_id=pf.id))
        db.add(ListItem(universal_list_id=ul.id, product_id=product.id, value=value))
    db.flush()
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-EXACT-LISTS-AUDIT",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    products_by_id = {row.id: row for row in db.query(Product).all()}
    calculated = db.query(CalculatedPrice).all()
    assert len(calculated) == len(specs)

    for cp in calculated:
        product = products_by_id[cp.product_id]
        list_type, expected_value, cost = expected_by_sku[product.code]
        payload = _generated_item_dict(db, cp, product, pf, None)
        list_log = payload["listOverrideLog"]
        log_by_label = {line["label"]: line["value"] for line in payload["log"]}

        if list_type == "critical_markup":
            assert cp.applied_rule_type == ""
            assert cp.applied_rule_value is None
            assert cp.applied_list_id is None
            assert cp.applied_list_ids == "[]"
            assert list_log is None
            continue

        assert cp.applied_rule_type == list_type
        assert float(cp.applied_rule_value) == float(expected_value)
        assert list_log["listType"] == list_type
        assert list_log["displayValue"] in {f"{float(expected_value):g}", f"{float(expected_value):g}%"}
        assert "Маржа (наценка)" in log_by_label
        assert "Фактическая маржа" in log_by_label

        if list_type == "fixed_price":
            assert Decimal(str(cp.final_price)) == expected_value
            assert payload["finalPrice"] == float(expected_value)
        elif list_type == "min_price":
            assert Decimal(str(cp.final_price)) >= expected_value
        elif list_type == "max_price":
            assert Decimal(str(cp.final_price)) <= expected_value
        else:
            expected_mdc = cost / (Decimal("1") - expected_value / Decimal("100"))
            assert Decimal(str(cp.mdc_markup_percent)) == expected_value
            assert Decimal(str(cp.markup_percent_used)) == expected_value
            assert Decimal(str(cp.mdc_price)).quantize(Decimal("0.01")) == expected_mdc.quantize(Decimal("0.01"))
            assert log_by_label["Маржа (наценка)"] == f"{float(expected_value):.2f}%"


def test_fixed_markup_one_is_one_percent_not_one_hundred_percent():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_markup", 1, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 101.01
    assert debug["applied_rule_type"] == "fixed_markup"
    assert debug["applied_list_ids"] == [row.id]
    assert float(debug["mdc_markup_percent"]) == 1.0
    assert round(float(debug["mdc_price"]), 2) == 101.01


def test_lists_management_active_fixed_markup_m2m_overrides_default_markup():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=1000)
    row = UniversalList(code="UL-FIXED-MARKUP", name="Fixed markup", type="fixed_markup", status="Активный")
    db.add(row)
    db.flush()
    db.add(ListItem(universal_list_id=row.id, product_id=product.id, value=33))
    db.add(UniversalListPriceFormat(universal_list_id=row.id, price_format_id=pf.id))
    db.flush()

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 1492.54
    assert debug["reason"] == "fixed_markup_list_final"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "fixed_markup"
    assert float(debug["applied_rule_value"]) == 33.0
    assert float(debug["mdc_markup_percent"]) == 33.0
    assert round(float(debug["mdc_price"]), 2) == 1492.54
    assert debug["applied_list_name"] == "Fixed markup"
    assert "Конкуренты и прогиб не применялись" in debug["log"]
    assert "Applied Rule" not in debug["log"]


def test_critical_markup_is_ignored_without_competitors_and_uses_global_no_competitor_margin():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.query(NoCompetitorMarkupRange).filter(NoCompetitorMarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.25))
    db.add(NoCompetitorMarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.25))
    product = _product(db, cost=100)
    _list_item(db, product, "critical_markup", 2, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert round(float(price), 2) == 133.34
    assert float(debug["effective_markup_percent"]) == 25.0
    assert float(debug["mdc_markup_percent"]) == 25.0
    assert round(float(debug["mdc_price"]), 2) == 133.33
    assert debug["applied_list_ids"] == []
    assert debug["reason"] == "mdc_floor_after_rounding"


def test_critical_markup_applies_when_competitor_exists_and_passes_mdc():
    db = _session()
    pf = _format(db)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=0))
    db.flush()
    product = _product(db, cost=100)
    row = _list_item(db, product, "critical_markup", 2, pf=pf)
    _competitor(db, pf, product, "manual:high", 110)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 110.0
    assert debug["reason"] == "competitor_bend"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "critical_markup"
    assert round(float(debug["mdc_price"]), 2) == 102.04
    assert float(debug["chosen_competitor_price"]) == 110
    assert float(debug["competitor_candidate_price"]) == 110


def test_critical_markup_applies_when_competitors_exist_but_fail_mdc():
    db = _session()
    pf = _format(db)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=0))
    db.flush()
    product = _product(db, cost=100)
    row = _list_item(db, product, "critical_markup", 2, pf=pf)
    _competitor(db, pf, product, "manual:low", 101)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert round(float(price), 2) == 102.05
    assert debug["reason"] == "all_competitors_failed_mdc"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "critical_markup"
    assert round(float(debug["mdc_price"]), 2) == 102.04
    assert debug["chosen_competitor_price"] is None
    assert len(debug["rejected_competitors"]) == 1


def test_critical_markup_dash_prices_exactly_as_if_override_were_absent():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    _competitor(db, pf, product, "manual:competitor", 150)

    expected_price, expected_debug = calculate_price_for_product(
        db=db, product=product, price_format=pf, as_of=date.today()
    )

    critical_list = _list_item(db, product, "critical_markup", 0, pf=pf)
    item = db.query(ListItem).filter(
        ListItem.universal_list_id == critical_list.id
    ).one()
    item.special_value = "-"
    db.flush()

    actual_price, actual_debug = calculate_price_for_product(
        db=db, product=product, price_format=pf, as_of=date.today()
    )

    assert actual_price == expected_price
    for key in (
        "reason",
        "final_price",
        "mdc_price",
        "mdc_markup_percent",
        "chosen_competitor_price",
        "competitor_candidate_price",
        "applied_rule_type",
        "applied_rule_value",
        "applied_list_ids",
    ):
        assert actual_debug.get(key) == expected_debug.get(key)


@pytest.mark.parametrize("raw_cost", [None, "", "not-a-number", 0, -10])
def test_missing_or_invalid_cost_blocks_price_calculation(raw_cost):
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    product.cost = raw_cost

    with db.no_autoflush:
        price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 0.0
    assert float(debug["final_price"]) == 0.0
    assert float(debug["mdc_price"]) == 0.0
    assert debug["mdc_markup_percent"] is None
    assert debug["price_from_competitor"] is None
    assert debug["competitor_price"] is None
    assert debug["applied_list_ids"] == []
    assert debug["reason"] == "missing_cost"
    assert "Нет себестоимости, расчет не выполнен" in debug["log"]


def test_missing_cost_blocks_fixed_price_list():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    _list_item(db, product, "fixed_price", 999, pf=pf)
    product.cost = None

    with db.no_autoflush:
        price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 0.0
    assert debug["applied_rule_type"] == ""
    assert debug["applied_list_ids"] == []
    assert "Нет себестоимости, расчет не выполнен" in debug["log"]


def test_missing_cost_ignores_competitor_price():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    _competitor(db, pf, product, "manual:high", 200)
    product.cost = None

    with db.no_autoflush:
        price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 0.0
    assert debug["competitor_price"] is None
    assert debug["chosen_competitor_price"] is None
    assert debug["price_from_competitor"] is None
    assert debug["zone"] is None
    assert "Нет себестоимости, расчет не выполнен" in debug["log"]


def test_fixed_markup_bypasses_competitors_and_uses_mdc_as_final_price():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.query(NoCompetitorMarkupRange).filter(NoCompetitorMarkupRange.price_format_id == pf.id).delete()
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.25))
    db.add(NoCompetitorMarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.25))
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=5))
    db.flush()
    product = _product(db, code="000000000001000218", cost=278)
    row = UniversalList(code="010101", name="010101", type="fixed_markup", status="active")
    db.add(row)
    db.flush()
    db.add(ListItem(universal_list_id=row.id, product_id=product.id, value=5.5))
    db.add(UniversalListPriceFormat(universal_list_id=row.id, price_format_id=pf.id))
    _competitor(db, pf, product, "manual:c1", 242.95)
    _competitor(db, pf, product, "manual:c2", 275)
    _competitor(db, pf, product, "manual:c3", 315)
    db.flush()

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(debug["effective_markup_percent"]) == 5.5
    assert round(float(debug["mdc_price"]), 2) == 294.18
    assert debug["selected_competitor_price"] is None
    assert debug["chosen_competitor_price"] is None
    assert float(debug["bend_percent_used"]) == 0
    assert debug["competitor_candidate_price"] is None
    assert debug["price_from_competitor"] is None
    assert round(float(price), 2) == 294.18
    assert round(float(debug["final_price"]), 2) == 294.18
    assert debug["applied_rule_type"] == "fixed_markup"
    assert float(debug["applied_rule_value"]) == 5.5
    assert debug["applied_list_id"] == row.id
    assert debug["applied_list_name"] == "010101"
    assert debug["rejected_competitors"] == []


def test_fixed_markup_sets_mdc_final_without_competitor_candidate():
    db = _session()
    pf = _format(db)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=0))
    db.flush()
    product = _product(db, cost=90.72)
    row = _list_item(db, product, "fixed_markup", 33, pf=pf)
    _competitor(db, pf, product, "manual:low", 12)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 135.4
    assert debug["reason"] == "fixed_markup_list_final"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "fixed_markup"
    assert float(debug["applied_rule_value"]) == 33.0
    assert float(debug["mdc_markup_percent"]) == 33.0
    assert round(float(debug["mdc_price"]), 2) == 135.4
    assert debug["competitor_candidate_price"] is None
    assert debug["chosen_competitor_price"] is None
    assert float(debug["final_price"]) == 135.4


def test_fixed_markup_does_not_apply_bend():
    db = _session()
    pf = _format(db)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=20))
    db.flush()
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_markup", 10, pf=pf)
    _competitor(db, pf, product, "manual:high", 1000)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 111.11
    assert debug["reason"] == "fixed_markup_list_final"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "fixed_markup"
    assert float(debug["applied_rule_value"]) == 10.0
    assert float(debug["mdc_markup_percent"]) == 10.0
    assert float(debug["mdc_price"]) == 111.11
    assert debug["competitor_candidate_price"] is None
    assert debug["chosen_competitor_price"] is None
    assert debug["price_from_competitor"] is None
    assert float(debug["bend_percent_used"]) == 0
    assert float(debug["final_price"]) == 111.11


def test_fixed_markup_bypasses_multiple_competitors():
    db = _session()
    pf = _format(db)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=5))
    db.flush()
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_markup", 5.5, pf=pf)
    _competitor(db, pf, product, "manual:low", 90)
    _competitor(db, pf, product, "manual:mid", 200)
    _competitor(db, pf, product, "manual:high", 300)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 105.82
    assert float(debug["mdc_price"]) == 105.82
    assert debug["applied_list_ids"] == [row.id]
    assert debug["list_matched"] is True
    assert debug["list_applied"] is True
    assert debug["list_changed_final_price"] is True
    assert debug["selected_competitor_price"] is None
    assert debug["competitor_candidate_price"] is None
    assert debug["price_from_competitor"] is None
    assert float(debug["bend_percent_used"]) == 0
    assert "competitors and bend were bypassed" in debug["list_effect_message"]


def test_min_and_max_markup_lists_apply_bounds():
    db = _session()
    pf = _format(db)
    product_min = _product(db, code="MIN-MARKUP", cost=100)
    product_max = _product(db, code="MAX-MARKUP", cost=100)
    _competitor(db, pf, product_min, "manual:min", 105)
    _competitor(db, pf, product_max, "manual:max", 200)
    min_list = _list_item(db, product_min, "min_markup", 25, pf=pf)
    max_list = _list_item(db, product_max, "max_markup", 10, pf=pf)

    min_price, min_debug = calculate_price_for_product(db=db, product=product_min, price_format=pf, as_of=date.today())
    max_price, max_debug = calculate_price_for_product(db=db, product=product_max, price_format=pf, as_of=date.today())

    assert float(min_price) == 133.34
    assert min_debug["applied_list_ids"] == [min_list.id]
    assert float(max_price) == 199.0
    assert max_debug["applied_list_ids"] == [max_list.id]


def test_min_and_max_price_lists_apply_bounds():
    db = _session()
    pf = _format(db)
    product_min = _product(db, code="MIN-PRICE", cost=100)
    product_max = _product(db, code="MAX-PRICE", cost=100)
    _competitor(db, pf, product_min, "manual:min-price", 105)
    _competitor(db, pf, product_max, "manual:max-price", 200)
    min_list = _list_item(db, product_min, "min_price", 150, pf=pf)
    max_list = _list_item(db, product_max, "max_price", 130, pf=pf)

    min_price, min_debug = calculate_price_for_product(db=db, product=product_min, price_format=pf, as_of=date.today())
    max_price, max_debug = calculate_price_for_product(db=db, product=product_max, price_format=pf, as_of=date.today())

    assert float(min_price) == 150.0
    assert min_debug["applied_list_ids"] == [min_list.id]
    assert float(max_price) == 130.0
    assert max_debug["applied_list_ids"] == [max_list.id]


def test_min_price_noop_reports_checked_but_unchanged():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "min_price", 50, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) > 50
    assert debug["applied_list_ids"] == [row.id]
    assert debug["list_matched"] is True
    assert debug["list_applied"] is True
    assert debug["list_changed_final_price"] is False
    assert "did not change final price" in debug["list_effect_message"]


def test_max_price_noop_reports_checked_but_unchanged():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "max_price", 1000, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) < 1000
    assert debug["applied_list_ids"] == [row.id]
    assert debug["list_matched"] is True
    assert debug["list_applied"] is True
    assert debug["list_changed_final_price"] is False
    assert "did not change final price" in debug["list_effect_message"]


def test_min_price_1200_clamps_final_price_upward():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "min_price", 1200, pf=pf)
    _competitor(db, pf, product, "manual:below-min-price", 500)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 1200.0
    assert debug["reason"] == "min_price_floor"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "min_price"
    assert float(debug["applied_rule_value"]) == 1200.0


@pytest.mark.parametrize(
    ("calculated_price", "min_price", "rounding_step", "expected"),
    [
        (7226, 7300, 72.26, 7300),
        (2163, 2200, 43.26, 2200),
        (8000, 7300, 0.01, 8000),
    ],
)
def test_min_price_is_hard_final_bound_after_rounding(calculated_price, min_price, rounding_step, expected):
    db = _session()
    rounding = RoundingRule(code=f"DOWN-{rounding_step}", name="Down", mode="down", precision=2, step=rounding_step)
    db.add(rounding)
    db.flush()
    pf = _format(db, rounding=rounding)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=0))
    product = _product(db, code=f"MIN-{calculated_price}", cost=100)
    row = _list_item(db, product, "min_price", min_price, pf=pf)
    _competitor(db, pf, product, f"manual:{calculated_price}", calculated_price)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == expected
    assert float(debug["final_price"]) == expected
    assert debug["applied_list_ids"] == [row.id]


def test_api_payload_keeps_pricing_and_max_price_list_logs_independent():
    db = _session()
    pf = _format(db)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=0))
    product = _product(db, code="DUAL-LOG-MAX", cost=100)
    row = _list_item(db, product, "max_price", 820, pf=pf)
    _competitor(db, pf, product, "manual:first", 900)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-DUAL-LOG-MAX",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    payload = _generated_item_dict(db, cp, product, pf, None)
    assert payload["pricingCalculationLog"].startswith("Цена рассчитана относительно 1-й цены конкурента")
    assert payload["listOverrideLog"] == {
        "listName": "max_price list",
        "listCode": "UL-max_price-DUAL-LOG-MAX",
        "listType": "max_price",
        "value": 820.0,
        "displayValue": "820",
        "affectedField": "Максимальная финальная цена",
        "action": "Применено ограничение максимальной цены.",
        "ambiguous": False,
        "listMatched": True,
        "listApplied": True,
        "listChangedFinalPrice": True,
        "listEffectMessage": "Применено ограничение максимальной цены.",
    }
    assert payload["appliedListId"] == row.id
    assert float(payload["finalPrice"]) == 820.0


def test_max_price_3000_clamps_final_price_downward():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "max_price", 3000, pf=pf)
    _competitor(db, pf, product, "manual:above-max-price", 5000)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 3000.0
    assert debug["reason"] == "max_price_cap"
    assert debug["applied_list_ids"] == [row.id]
    assert debug["applied_rule_type"] == "max_price"
    assert float(debug["applied_rule_value"]) == 3000.0


def test_exclusion_list_marks_product_without_normal_pricing():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "exclude_from_pricing", 1, pf=pf)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 100.0
    assert debug["reason"] == "exclude_from_pricing_list"
    assert debug["excluded_from_pricing"] is True
    assert debug["applied_list_ids"] == [row.id]


def test_excluded_product_is_absent_from_generated_price_rows():
    db = _session()
    pf = _format(db)
    excluded = _product(db, code="EXCLUDED", cost=100)
    included = _product(db, code="INCLUDED", cost=100)
    _list_item(db, excluded, "exclude_from_pricing", 1, pf=pf)
    _activate_all_products_for_generation(db)

    count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-EXCLUSION",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    assert count == 1
    rows = db.query(CalculatedPrice).all()
    assert [row.product_id for row in rows] == [included.id]


def test_exclusion_removes_existing_row_when_price_list_is_regenerated():
    db = _session()
    pf = _format(db)
    excluded = _product(db, code="LATE-EXCLUDED", cost=100)
    included = _product(db, code="STILL-INCLUDED", cost=100)
    _activate_all_products_for_generation(db)

    initial_count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-REGENERATED-EXCLUSION",
        as_of=date.today(),
        activation_date=None,
        user="test",
    )
    assert initial_count == 2
    assert db.query(CalculatedPrice).filter(CalculatedPrice.product_id == excluded.id).one_or_none() is not None

    _list_item(db, excluded, "exclude_from_pricing", 1, pf=pf)
    regenerated_count = calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-REGENERATED-EXCLUSION",
        as_of=date.today(),
        activation_date=None,
        user="test",
    )

    assert regenerated_count == 1
    assert db.query(CalculatedPrice).filter(CalculatedPrice.product_id == excluded.id).one_or_none() is None
    assert db.query(CalculatedPrice).filter(CalculatedPrice.product_id == included.id).one_or_none() is not None


def test_no_bend_disables_bend_only_for_matching_product():
    db = _session()
    pf = _format(db)
    product = _product(db, code="NO-BEND", cost=100)
    control = _product(db, code="CONTROL", cost=100)
    row = _list_item(db, product, "no_bend", 1, pf=pf)
    _competitor(db, pf, product, "manual:no-bend", 200)
    _competitor(db, pf, control, "manual:control", 200)

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())
    control_price, control_debug = calculate_price_for_product(db=db, product=control, price_format=pf, as_of=date.today())

    assert float(price) == 200.0
    assert float(debug["bend_percent_used"]) == 0.0
    assert debug["applied_list_ids"] == [row.id]
    assert float(control_price) == 199.0
    assert float(control_debug["bend_percent_used"]) == 0.5
    assert control_debug["applied_list_ids"] == []


def test_same_type_list_conflict_aborts_generation_with_clear_message():
    db = _session()
    pf = _format(db)
    product = _product(db, code="CONFLICT-SKU", cost=100)
    first = _list_item(db, product, "fixed_price", 111, pf=pf)
    second = _list_item(db, product, "fixed_price", 222, pf=pf)
    _activate_all_products_for_generation(db)

    with pytest.raises(ValueError) as exc_info:
        calculate_prices(
            db=db,
            price_format_code=pf.code,
            price_list_number="PL-CONFLICT",
            as_of=date.today(),
            activation_date=None,
            user="test",
            force_new_price_list=True,
        )

    message = str(exc_info.value)
    assert "Lists Management conflicts detected" in message
    assert "SKU=CONFLICT-SKU" in message
    assert "type=fixed_price" in message
    assert f"#{first.id}" in message
    assert f"#{second.id}" in message


def test_unconfirmed_rule_is_explicitly_marked_ambiguous_in_diagnostics_and_api():
    db = _session()
    pf = _format(db)
    product = _product(db, code="AMBIGUOUS", cost=100)
    row = _list_item(db, product, "min_markup", 25, pf=pf)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-AMBIGUOUS",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    payload = _generated_item_dict(db, cp, product, pf, None)
    assert cp.applied_rule_type == "min_markup"
    assert "AMBIGUOUS" not in cp.applied_reason
    assert payload["appliedRuleAmbiguous"] is True
    assert payload["appliedRule"] == {
        "applied_rule_type": "min_markup",
        "applied_rule_value": 25.0,
        "list_id": row.id,
        "list_name": "min_markup list",
        "list_code": "UL-min_markup-AMBIGUOUS",
        "ambiguous": True,
    }
    assert payload["listOverrideLog"]["ambiguous"] is True


def test_many_to_many_list_assignment_affects_matching_format_only():
    db = _session()
    pf = _format(db)
    other_pf = PriceFormat(code="0002", name="0002", branch="Almaty")
    db.add(other_pf)
    db.flush()
    db.add(MarkupRange(price_format_id=other_pf.id, cost_from=0, cost_to=None, markup_percent=0.15))
    product = _product(db, cost=100)
    row = UniversalList(code="UL-M2M", name="M2M", type="fixed_price", status="active")
    db.add(row)
    db.flush()
    db.add(ListItem(universal_list_id=row.id, product_id=product.id, value=777))
    db.add(UniversalListPriceFormat(universal_list_id=row.id, price_format_id=pf.id))
    db.flush()

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())
    other_price, other_debug = calculate_price_for_product(db=db, product=product, price_format=other_pf, as_of=date.today())

    assert float(price) == 777.0
    assert debug["applied_list_ids"] == [row.id]
    assert float(other_price) == 117.65
    assert other_debug["applied_list_ids"] == []


def test_inactive_and_out_of_date_lists_are_ignored():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    _list_item(db, product, "fixed_price", 1, pf=pf, status="inactive")
    _list_item(db, product, "fixed_price", 2, pf=pf, start_date=date(2030, 1, 1))
    _list_item(db, product, "fixed_price", 3, pf=pf, end_date=date(2020, 1, 1))

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert float(price) == 117.65
    assert debug["applied_list_ids"] == []


def test_calculate_prices_stores_explicit_competitor_fields():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=2500)
    _competitor(db, pf, product, "manual:low", 2900)
    _competitor(db, pf, product, "manual:second", 3000)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-1",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    assert float(cp.lowest_competitor_price) == 2900
    assert float(cp.chosen_competitor_price) == 3000
    assert float(cp.price_from_competitor) == 2994.0
    assert float(cp.bend_percent_used) == 0.2
    assert float(cp.markup_percent_used) == 15
    assert cp.zone == "right"


def test_calculate_prices_stores_applied_list_diagnostics():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_price", 333, pf=pf)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-LIST",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    assert float(cp.final_price) == 333
    assert cp.applied_list_ids == f"[{row.id}]"
    assert cp.applied_list_id == row.id
    assert cp.applied_rule_type == "fixed_price"
    assert float(cp.applied_rule_value) == 333


def test_calculate_prices_stores_mdc_markup_diagnostics():
    db = _session()
    pf = _format(db)
    db.query(BendRange).filter(BendRange.price_format_id == pf.id).delete()
    db.add(BendRange(price_format_id=pf.id, price_from=0, bend_percent=0))
    db.flush()
    product = _product(db, cost=90.72)
    row = _list_item(db, product, "fixed_markup", 33, pf=pf)
    _competitor(db, pf, product, "manual:high", 200)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-MDC-DIAG",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    assert float(cp.final_price) == 135.4
    assert cp.applied_list_ids == f"[{row.id}]"
    assert cp.applied_list_id == row.id
    assert cp.applied_rule_type == "fixed_markup"
    assert float(cp.applied_rule_value) == 33
    assert float(cp.mdc_markup_percent) == 33
    assert round(float(cp.mdc_price), 2) == 135.4
    assert cp.competitor_candidate_price is None
    assert cp.chosen_competitor_price is None
    assert "Цена рассчитана" in cp.applied_reason
    assert "Конкуренты и прогиб не применялись" in cp.applied_reason
    assert "Applied Rule" not in cp.applied_reason


def test_generated_item_payload_exposes_applied_list_rule_details():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    row = _list_item(db, product, "fixed_price", 2500, pf=pf)
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-ITEM-DIAG",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    payload = _generated_item_dict(db, cp, product, pf, None)
    assert payload["appliedRuleType"] == "fixed_price"
    assert payload["appliedRuleValue"] == 2500.0
    assert payload["appliedListId"] == row.id
    assert payload["appliedListName"] == "fixed_price list"
    assert payload["appliedRule"] == {
        "applied_rule_type": "fixed_price",
        "applied_rule_value": 2500.0,
        "list_id": row.id,
        "list_name": "fixed_price list",
        "list_code": "UL-fixed_price-SKU-1",
        "ambiguous": False,
    }
    assert payload["pricingCalculationLog"] == cp.applied_reason
    assert payload["listOverrideLog"] == {
        "listName": "fixed_price list",
        "listCode": "UL-fixed_price-SKU-1",
        "listType": "fixed_price",
        "value": 2500.0,
        "displayValue": "2500",
        "affectedField": "Финальная цена",
        "action": "Применена фиксированная цена из списка.",
        "ambiguous": False,
        "listMatched": True,
        "listApplied": True,
        "listChangedFinalPrice": True,
        "listEffectMessage": "Применена фиксированная цена из списка.",
    }
    assert "fixed_price" not in payload["pricingCalculationLog"]


def test_generated_item_payload_recomputes_zone_reference_when_saved_best_competitor_is_empty():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100, code="PAYLOAD-ZONE")
    _list_item(db, product, "fixed_price", 243.39, pf=pf)
    db.add(
        CompetitorPrice(
            price_format_id=pf.id,
            product_id=product.id,
            source_name="manual:available",
            supplier="manual:available",
            source_price=244.43,
            coefficient=1,
        )
    )
    db.flush()
    _activate_all_products_for_generation(db)

    calculate_prices(
        db=db,
        price_format_code=pf.code,
        price_list_number="PL-PAYLOAD-ZONE",
        as_of=date.today(),
        activation_date=None,
        user="test",
        force_new_price_list=True,
    )

    cp = db.query(CalculatedPrice).one()
    cp.competitor_price = None
    cp.lowest_competitor_price = None
    db.flush()

    payload = _generated_item_dict(db, cp, product, pf, None)
    assert payload["bestCompetitorPrice"] is None
    assert payload["lowestCompetitorPrice"] == 244.43
    assert payload["zone"] == "left"


def test_zone_uses_lowest_competitor_even_when_chosen_competitor_is_different():
    zone, reference, deviation = calculate_price_zone(
        2894.2,
        chosen_competitor_price=2900,
        lowest_competitor_price=2850,
    )

    assert zone == "optimal"
    assert float(reference) == 2850
    assert float(deviation) > 0


@pytest.mark.parametrize(
    ("final_price", "expected_zone"),
    [(99, "left"), (100, "optimal"), (103, "optimal"), (103.01, "right")],
)
def test_zone_boundaries_are_relative_to_lowest_competitor(final_price, expected_zone):
    zone, reference, _deviation = calculate_price_zone(
        final_price,
        chosen_competitor_price=150,
        lowest_competitor_price=100,
    )

    assert zone == expected_zone
    assert float(reference) == 100


@pytest.mark.parametrize(
    ("final_price", "expected_zone"),
    [(999, "left"), (1000, "optimal"), (1030, "optimal"), (1031, "right")],
)
def test_zone_business_rule_exact_c1_1000_cases(final_price, expected_zone):
    zone, reference, _deviation = calculate_price_zone(
        final_price,
        chosen_competitor_price=1500,
        lowest_competitor_price=1000,
    )

    assert zone == expected_zone
    assert float(reference) == 1000


def test_zone_falls_back_to_lowest_competitor_when_chosen_missing():
    zone, reference, deviation = calculate_price_zone(
        1020,
        chosen_competitor_price=None,
        lowest_competitor_price=1000,
    )

    assert zone == "optimal"
    assert float(reference) == 1000
    assert round(float(deviation), 2) == 0.02


def test_zone_is_empty_without_any_competitor_reference():
    zone, reference, deviation = calculate_price_zone(
        1020,
        chosen_competitor_price=None,
        lowest_competitor_price=None,
    )

    assert zone is None
    assert reference is None
    assert deviation is None


def test_generated_item_markup_is_rule_markup_and_actual_margin_is_separate():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    pl = PriceList(number="PL-XLSX", price_format_id=pf.id, user="test")
    db.add(pl)
    db.flush()
    cp = CalculatedPrice(
        price_list_id=pl.id,
        product_id=product.id,
        cost=100,
        base_price=115,
        competitor_price=None,
        final_price=120,
        markup_percent_used=15,
        mdc_markup_percent=10,
        zone="",
    )
    db.add(cp)
    db.flush()

    item = _generated_item_dict(db, cp, product, pf, None)

    assert item["markupPercent"] == 15
    assert item["actualMarginPercent"] == 16.67
    log_by_label = {line["label"]: line["value"] for line in item["log"]}
    assert log_by_label["Маржа (наценка)"] == "10.00%"
    assert log_by_label["Фактическая маржа"] == "16.67%"
    assert item["zone"] == "no-data"
    assert _export_zone(cp) == "no-data"


def test_legacy_generated_item_recovers_pricing_percent_from_stored_base_price():
    db = _session()
    pf = _format(db)
    product = _product(db, cost=100)
    pl = PriceList(number="PL-LEGACY", price_format_id=pf.id, user="test")
    db.add(pl)
    db.flush()
    cp = CalculatedPrice(
        price_list_id=pl.id,
        product_id=product.id,
        cost=100,
        base_price=115,
        final_price=120,
        zone="",
    )
    db.add(cp)
    db.flush()

    item = _generated_item_dict(db, cp, product, pf, None)
    log_by_label = {line["label"]: line["value"] for line in item["log"]}

    assert log_by_label["Маржа (наценка)"] == "15.00%"
    assert log_by_label["Фактическая маржа"] == "16.67%"


def test_mapping_response_exposes_mapping_and_generated_coverage():
    db = _session()
    pf = _format(db)
    product_a = _product(db, code="A", cost=10)
    product_b = _product(db, code="B", cost=20)
    pl = PriceList(number="PL-COV", price_format_id=pf.id, user="test")
    db.add(pl)
    db.flush()
    db.add(CalculatedPrice(price_list_id=pl.id, product_id=product_a.id, cost=10, base_price=11, competitor_price=12, final_price=12, zone="right"))
    db.add(CalculatedPrice(price_list_id=pl.id, product_id=product_b.id, cost=20, base_price=22, competitor_price=None, final_price=21, zone=""))
    db.flush()

    payload = list_catalog_code_mappings(db=db, platform="provisor", price_format_id=pf.id, limit=10)

    metric = payload["metrics"][0]
    assert "mappingCoveragePercent" in metric
    assert metric["generatedPricingCoverage"]["total"] == 2
    assert metric["generatedPricingCoverage"]["withCompetitors"] == 1
    assert metric["generatedPricingCoverage"]["withoutCompetitors"] == 1
    assert metric["generatedPricingCoverage"]["coveragePercent"] == 50


def test_analytics_uses_selected_price_list_and_explicit_bend():
    db = _session()
    pf = _format(db)
    product_a = _product(db, code="A", cost=100)
    product_b = _product(db, code="B", cost=100)
    first = PriceList(number="FIRST", price_format_id=pf.id, user="test")
    second = PriceList(number="SECOND", price_format_id=pf.id, user="test")
    db.add_all([first, second])
    db.flush()
    db.add(CalculatedPrice(price_list_id=first.id, product_id=product_a.id, cost=100, base_price=115, competitor_price=120, chosen_competitor_price=120, price_from_competitor=119.4, bend_percent_used=0.5, final_price=119.4, zone="left"))
    db.add(CalculatedPrice(price_list_id=second.id, product_id=product_b.id, cost=100, base_price=115, competitor_price=None, final_price=103, zone=""))
    db.flush()

    analytics = build_workflow_analytics(db=db, price_list_id=first.id)

    assert analytics["summary"]["skuTotal"] == 1
    assert analytics["summary"]["withCompetitors"] == 1
    assert analytics["summary"]["withoutCompetitors"] == 0
    assert analytics["summary"]["averageBendPercent"] == 0.5

    no_competitor_analytics = build_workflow_analytics(db=db, price_list_id=second.id)
    assert no_competitor_analytics["summary"]["withoutCompetitors"] == 1
    assert "noDataZone" not in no_competitor_analytics["summary"]
    assert "noIntersection" not in no_competitor_analytics["summary"]
    assert [item["name"] for item in no_competitor_analytics["zones"]] == ["left", "optimal", "right", "no-data"]
    assert {item["name"]: item["value"] for item in no_competitor_analytics["zones"]}["no-data"] == 1


def test_analytics_splits_right_zone_reasons():
    db = _session()
    pf = _format(db)
    products = [_product(db, code=f"R{i}", cost=100) for i in range(3)]
    pl = PriceList(number="RIGHTS", price_format_id=pf.id, user="test")
    db.add(pl)
    db.flush()
    db.add(CalculatedPrice(price_list_id=pl.id, product_id=products[0].id, cost=100, base_price=115, competitor_price=100, final_price=115, zone="right"))
    db.add(CalculatedPrice(price_list_id=pl.id, product_id=products[1].id, cost=100, base_price=90, competitor_price=100, chosen_competitor_price=130, price_from_competitor=129, final_price=129, zone="right"))
    db.add(CalculatedPrice(price_list_id=pl.id, product_id=products[2].id, cost=100, base_price=90, competitor_price=100, final_price=120, zone="right", applied_list_ids="[7]"))
    db.flush()

    analytics = build_workflow_analytics(db=db, price_list_id=pl.id)

    assert analytics["rightZoneReasons"]["right_due_to_mdc_floor"] == 1
    assert analytics["rightZoneReasons"]["right_due_to_chosen_higher_competitor"] == 0
    assert analytics["rightZoneReasons"]["right_due_to_universal_override"] == 1


def test_analytics_recalculates_old_rows_without_chosen_competitor():
    db = _session()
    pf = _format(db)
    product = _product(db, code="OLD", cost=100)
    pl = PriceList(number="OLD-ZONE", price_format_id=pf.id, user="test")
    db.add(pl)
    db.flush()
    db.add(
        CalculatedPrice(
            price_list_id=pl.id,
            product_id=product.id,
            cost=100,
            base_price=115,
            competitor_price=100,
            final_price=102,
            zone="right",
        )
    )
    db.flush()

    analytics = build_workflow_analytics(db=db, price_list_id=pl.id)

    assert analytics["summary"]["optimalZone"] == 1
    assert analytics["summary"]["rightZone"] == 0


def test_competitor_gap_blocks_supplied_296_to_410_case():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.2))
    _gap_rule(db, pf, first_threshold=15)
    product = _product(db, code="000000000001001886", cost=Decimal("242.2758"))
    _competitor(db, pf, product, "competitor:low", Decimal("296.69"))
    _competitor(db, pf, product, "competitor:high", Decimal("410"))

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["competitorGapApplied"] is True
    assert debug["competitorGapFrom"] == Decimal("296.69")
    assert debug["competitorGapTo"] == Decimal("410")
    assert debug["competitorGapThresholdPercent"] == Decimal("15.000000")
    assert debug["chosen_competitor_price"] is None
    assert price != Decimal("407.95")
    assert debug["mdc_price"].quantize(Decimal("0.0001")) == Decimal("302.8448")
    assert price == Decimal("302.85")
    assert "Переход между уровнями ЦК остановлен" in debug["log"]


def test_competitor_gap_allows_normal_transition():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.12))
    _gap_rule(db, pf, first_threshold=15)
    product = _product(db, code="GAP-ALLOW", cost=Decimal("280"))
    _competitor(db, pf, product, "competitor:low", Decimal("300"))
    _competitor(db, pf, product, "competitor:next", Decimal("330"))

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["competitorGapApplied"] is False
    assert debug["chosen_competitor_price"] == Decimal("330")
    assert price == Decimal("328.35")


def test_duplicate_competitor_prices_do_not_count_as_gap_transitions():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.2))
    _gap_rule(db, pf, first_threshold=15)
    product = _product(db, code="GAP-DUP", cost=Decimal("242.2758"))
    for idx, value in enumerate([Decimal("296.69"), Decimal("296.69"), Decimal("296.69"), Decimal("410"), Decimal("410")]):
        _competitor(db, pf, product, f"competitor:{idx}", value)

    _price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["competitorGapApplied"] is True
    assert debug["competitorGapFrom"] == Decimal("296.69")
    assert debug["competitorGapTo"] == Decimal("410")
    assert [row["price"] for row in debug["rejected_competitors"]] == [Decimal("296.69")]


def test_competitor_gap_blocks_second_transition_without_skipping_higher():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.2))
    _gap_rule(db, pf, first_threshold=15)
    product = _product(db, code="GAP-MULTI", cost=Decimal("300"))
    _competitor(db, pf, product, "competitor:300", Decimal("300"))
    _competitor(db, pf, product, "competitor:330", Decimal("330"))
    _competitor(db, pf, product, "competitor:500", Decimal("500"))

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["competitorGapApplied"] is True
    assert debug["competitorGapFrom"] == Decimal("330")
    assert debug["competitorGapTo"] == Decimal("500")
    assert debug["chosen_competitor_price"] is None
    assert price == Decimal("375.00")


def test_competitor_gap_boundary_tiers_use_lower_level():
    tiers = [
        PricingRuleCompetitorGapTier(pricing_rule_id=1, min_price=0, max_price=500, max_gap_percent=15, sort_order=0),
        PricingRuleCompetitorGapTier(pricing_rule_id=1, min_price=500, max_price=2500, max_gap_percent=12, sort_order=1),
        PricingRuleCompetitorGapTier(pricing_rule_id=1, min_price=2500, max_price=5000, max_gap_percent=10, sort_order=2),
        PricingRuleCompetitorGapTier(pricing_rule_id=1, min_price=5000, max_price=10000, max_gap_percent=8, sort_order=3),
        PricingRuleCompetitorGapTier(pricing_rule_id=1, min_price=10000, max_price=25000, max_gap_percent=7, sort_order=4),
        PricingRuleCompetitorGapTier(pricing_rule_id=1, min_price=25000, max_price=None, max_gap_percent=5, sort_order=5),
    ]
    cases = [
        ("499.99", "15"),
        ("500", "12"),
        ("2499.99", "12"),
        ("2500", "10"),
        ("4999.99", "10"),
        ("5000", "8"),
        ("9999.99", "8"),
        ("10000", "7"),
        ("24999.99", "7"),
        ("25000", "5"),
    ]

    for price, expected in cases:
        match = _competitor_gap_threshold_from_tiers(tiers, Decimal(price))
        assert match is not None
        threshold, _range = match
        assert threshold == Decimal(expected)


def test_custom_pricing_rule_gap_threshold_changes_calculation():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.2))
    _gap_rule(db, pf, first_threshold=50)
    product = _product(db, code="GAP-CUSTOM", cost=Decimal("242.2758"))
    _competitor(db, pf, product, "competitor:low", Decimal("296.69"))
    _competitor(db, pf, product, "competitor:high", Decimal("410"))

    price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["competitorGapApplied"] is False
    assert debug["chosen_competitor_price"] == Decimal("410")
    assert price == Decimal("407.95")


def test_no_competitor_and_first_usable_paths_are_unchanged_without_gap_rule():
    db = _session()
    pf = _format(db)
    product_no_comp = _product(db, code="NO-COMP", cost=Decimal("100"))
    no_comp_price, no_comp_debug = calculate_price_for_product(db=db, product=product_no_comp, price_format=pf, as_of=date.today())
    assert no_comp_debug["reason"] in {"no_competitor_markup", "no_competitor_markup_bumped_to_mdc"}
    assert no_comp_price == Decimal("117.65")

    product_usable = _product(db, code="FIRST-USABLE", cost=Decimal("100"))
    _competitor(db, pf, product_usable, "competitor:first", Decimal("130"))
    price, debug = calculate_price_for_product(db=db, product=product_usable, price_format=pf, as_of=date.today())
    assert debug["competitorGapApplied"] is False
    assert debug["chosen_competitor_price"] == Decimal("130")
    assert price == Decimal("129.35")


def test_gap_equal_to_threshold_is_allowed():
    db = _session()
    pf = _format(db)
    db.query(MarkupRange).filter(MarkupRange.price_format_id == pf.id).delete()
    db.add(MarkupRange(price_format_id=pf.id, cost_from=0, cost_to=None, markup_percent=0.2))
    _gap_rule(db, pf, first_threshold=10)
    product = _product(db, code="GAP-EQUAL", cost=Decimal("260"))
    _competitor(db, pf, product, "competitor:300", Decimal("300"))
    _competitor(db, pf, product, "competitor:330", Decimal("330"))

    _price, debug = calculate_price_for_product(db=db, product=product, price_format=pf, as_of=date.today())

    assert debug["competitorGapApplied"] is False
    assert debug["chosen_competitor_price"] == Decimal("330")


def test_price_formats_sharing_rule_share_gap_configuration():
    db = _session()
    pf_a = _format(db)
    pf_b = PriceFormat(code="0002", name="0002", branch="Almaty")
    db.add(pf_b)
    db.flush()
    db.add(NoCompetitorMarkupRange(price_format_id=pf_b.id, cost_from=0, cost_to=None, markup_percent=0.03))
    db.add(BendRange(price_format_id=pf_b.id, price_from=0, bend_percent=0.5))
    db.add(BendRange(price_format_id=pf_b.id, price_from=2000, bend_percent=0.2))
    db.add(BendRange(price_format_id=pf_b.id, price_from=5000, bend_percent=0.1))
    db.query(MarkupRange).filter(MarkupRange.price_format_id.in_([pf_a.id, pf_b.id])).delete(synchronize_session=False)
    db.add_all(
        [
            MarkupRange(price_format_id=pf_a.id, cost_from=0, cost_to=None, markup_percent=0.2),
            MarkupRange(price_format_id=pf_b.id, cost_from=0, cost_to=None, markup_percent=0.2),
        ]
    )
    rule = _gap_rule(db, pf_a, first_threshold=15)
    pf_b.pricing_rule_id = rule.id
    pf_b.pricing_rule = rule.code
    product_a = _product(db, code="SHARED-A", cost=Decimal("242.2758"))
    product_b = _product(db, code="SHARED-B", cost=Decimal("242.2758"))
    _competitor(db, pf_a, product_a, "competitor:low", Decimal("296.69"))
    _competitor(db, pf_a, product_a, "competitor:high", Decimal("410"))
    _competitor(db, pf_b, product_b, "competitor:low", Decimal("296.69"))
    _competitor(db, pf_b, product_b, "competitor:high", Decimal("410"))

    _price_a, debug_a = calculate_price_for_product(db=db, product=product_a, price_format=pf_a, as_of=date.today())
    _price_b, debug_b = calculate_price_for_product(db=db, product=product_b, price_format=pf_b, as_of=date.today())

    assert debug_a["competitorGapApplied"] is True
    assert debug_b["competitorGapApplied"] is True
    assert debug_a["competitorGapThresholdPercent"] == debug_b["competitorGapThresholdPercent"]
