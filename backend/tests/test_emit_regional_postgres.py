"""Check the production regional SELECT without creating or modifying tables."""

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from backend.app.services.competitor_percentiles import _EMIT_REGIONAL_SELECT


@pytest.mark.parametrize("offer_predicate", ["true", "false"])
def test_emit_regional_query_preserves_complete_coverage(offer_predicate):
    raw_url = os.getenv("TEST_EMIT_READONLY_POSTGRES_URL")
    if not raw_url:
        pytest.skip("Local read-only PostgreSQL URL is required")
    url = make_url(raw_url)
    assert url.get_backend_name() == "postgresql" and url.host == "127.0.0.1"
    fixture = f"""
    WITH products(id) AS (VALUES (1), (2), (3)),
    tmp_emit_percentile_sources(price_list_id, branch_name, competitor_name, source_key, source_type) AS (
        VALUES (11, 'Aktau', 'Emit', 'emit:1106', 'provisor'),
               (12, 'Aktau', 'Emit', 'emit:1106', 'emit'),
               (21, 'Almaty', 'Emit', 'emit:1052', 'emit'),
               (31, 'Kostanay', 'Emit', 'emit:1108', 'emit')
    ),
    tmp_emit_eligible_prices(price_list_id, product_id, distributor_price) AS (
        SELECT * FROM (VALUES (12, 1, 10::numeric), (12, 1, 20), (11, 1, 20),
                              (12, 2, 99), (21, 1, 300), (999, 1, 1000)) offers
        WHERE {offer_predicate}
    ),
    """
    query = text(fixture + _EMIT_REGIONAL_SELECT.removeprefix("WITH "))
    params = {
        "price_format_id": 4, "regional_scope": "regional", "updated_at": "2026-11-30",
        "status_no_data": "no_data", "status_one_price": "one_price",
        "status_calculated": "calculated",
    }
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            result = conn.execute(query, params).mappings().all()
    finally:
        engine.dispose()

    levels = (10, 20, 30, 40, 60)
    expected = {
        (1, 11): ((12, 14, 16, 18, 20), 2, 3),
        (2, 11): ((99,) * 5, 1, 1),
        (1, 21): ((300,) * 5, 1, 1),
    } if offer_predicate == "true" else {}
    by_key = {(row.product_id, row.competitor_price_list_id, row.percentile): row for row in result}
    assert len(by_key) == len(result) == 3 * 3 * 5
    for product_id in (1, 2, 3):
        for source_id, branch, key in [(11, "Aktau", "emit:1106"), (21, "Almaty", "emit:1052"), (31, "Kostanay", "emit:1108")]:
            values, sources, prices = expected.get((product_id, source_id), ((None,) * 5, 0, 0))
            for level, value in zip(levels, values):
                row = by_key[product_id, source_id, level]
                assert row.value == value
                assert (row.source_count, row.price_count, row.used_price_count) == (sources, prices, prices)
                assert row.status == ("calculated" if prices > 1 else "one_price" if prices else "no_data")
                assert (row.branch_name, row.source_key, row.source_type) == (branch, key, "emit")
                assert (row.price_format_id, row.percentile_scope, row.competitor_name) == (4, "regional", "Emit")
