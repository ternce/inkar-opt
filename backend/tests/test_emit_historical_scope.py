import os
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, literal, select, text, union_all
from sqlalchemy.engine import make_url

from backend.app.services import emit_worker
from backend.app.services.competitor_source_config import emit_display_name


LEGACY = "Emit International 1106"
CURRENT = emit_display_name(1106)
NATIONAL = ("kazakhstan", f"emit:kazakhstan:{LEGACY}", "Kazakhstan", LEGACY, None)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
@pytest.mark.parametrize("case", ["proven", "wrong_list", "wrong_filial", "ambiguous", "orphan", "regular_provisor"])
def test_historical_kazakhstan_scope(monkeypatch, dialect, case):
    url = make_url("sqlite://" if dialect == "sqlite" else os.getenv("TEST_EMIT_READONLY_POSTGRES_URL", "sqlite://"))
    if dialect == "postgresql" and url.drivername == "sqlite":
        pytest.skip("Local read-only PostgreSQL URL is required")
    if dialect == "postgresql":
        assert url.get_backend_name() == "postgresql" and url.host == "127.0.0.1"
    engine = create_engine(url)
    candidate = {
        "price_list_id": 1548, "source_key": "emit:1106", "filial_id": "1106",
        "branch_name": CURRENT, "competitor_name": CURRENT,
    }
    candidates = [candidate, {
        "price_list_id": 1082, "source_key": "account:19:plk:8366", "filial_id": "8366",
        "branch_name": "Regular Provisor", "competitor_name": "Regular Provisor",
    }]
    regional = ("regional", "emit:1106", LEGACY, LEGACY, 1548)
    historical = [NATIONAL]
    if case != "orphan":
        historical.append((*regional[:4], 9999) if case == "wrong_list" else regional)
    if case == "wrong_filial":
        candidate["filial_id"] = "1108"
    if case == "ambiguous":
        candidates.append({**candidate, "price_list_id": 1608, "source_key": "emit:1108", "filial_id": "1108"})
    try:
        with engine.connect() as connection:
            if dialect == "postgresql":
                connection.execute(text("SET TRANSACTION READ ONLY"))
            statements = [select(*(literal(value) for value in group)) for group in historical]
            db = Mock()
            db.get.return_value = None
            db.execute.return_value = connection.execute(
                union_all(*statements) if len(statements) > 1 else statements[0]
            )
            monkeypatch.setattr(emit_worker, "_selected_source_rows", lambda **_: candidates)
            monkeypatch.setattr(emit_worker, "_emit_live_source_scope", lambda _, ids: [
                row for row in candidates if row["price_list_id"] in ids
            ])
            outputs = {}
            if case == "proven":
                assert emit_worker._canonical_emit_publication_sources(
                    db, 4, [], [], historical_outputs=outputs,
                ) == [1548]
                assert outputs[NATIONAL[:4]] == ("kazakhstan", f"emit:kazakhstan:{CURRENT}", "Kazakhstan", CURRENT)
                assert outputs[regional[:4]] == ("regional", "emit:1106", CURRENT, CURRENT)
            elif case == "regular_provisor":
                with pytest.raises(RuntimeError, match=r"ineligible canonical Emit lists: \[1082\]"):
                    emit_worker._canonical_emit_publication_sources(db, 4, [], [1082])
            else:
                with pytest.raises(RuntimeError, match=LEGACY):
                    emit_worker._canonical_emit_publication_sources(db, 4, [], [])
    finally:
        engine.dispose()
