from __future__ import annotations

import os
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from backend.app.db import Base
from backend.app.models import (
    CompetitorCodeMapping,
    CompetitorMatchDependencyRevision,
    CompetitorPriceListItem,
    ProductSubstituteMatch,
    RegularCompetitorPricePercentile,
    SourceGoodsMatch,
)
from backend.app.services.competitor_matching import (
    _sync_provisor_reference_mapping_from_items,
    rematch_price_list_items,
    rematch_price_list_items_by_product,
)
from backend.app.services.competitor_percentiles import recalculate_regular_competitor_percentiles
from backend.app.services.competitor_price_lists import relink_provisor_items_from_product_goods_ids
from backend.app.services.matching_cache import dependencies
from backend.app.services.provisor_identity import assign_primary_goods_id, provisor_product_expr
from backend.tests.test_provisor_goods_id_matching import _item, _price_format, _price_list, _product, _session


@pytest.mark.parametrize("wrong_name,right_name", [
    ("Фурацилин 0,02 №10 Эйкос", "Фурацилин 0,02 №100 Эйкос"),
    ("Акридерм крем 15 г", "Акридерм Гента крем 15 г"),
    ("Амлодипин 5 мг №30", "Амлодипин 10 мг №30"),
])
def test_saved_fuzzy_decision_cannot_defeat_primary_or_promote(wrong_name, right_name):
    with _session() as db:
        pf = _price_format(db)
        wrong = _product(db, code="WRONG", name=wrong_name)
        right = _product(db, code="RIGHT", name=right_name)
        wrong.provisor_goods_id = 13029
        right.provisor_goods_id = 303457
        source = _price_list(db, pf, source_key=159, filial_id=159)
        row = _item(db, source, distributor_goods_id="SUP-100", goods_id=303457, filial_id=159, name=right_name)
        saved = SourceGoodsMatch(
            price_format_id=pf.id, source_type="provisor", distributor_goods_id="SUP-100",
            goods_id=303457, product_id=wrong.id, match_method="fuzzy_name_manufacturer",
            similarity_score=96,
        )
        db.add(saved)
        db.flush()

        rematch_price_list_items_by_product(db=db, price_list=source)
        db.refresh(row)
        db.refresh(saved)

        assert (row.product_id, row.match_type, row.match_score) == (right.id, "provisor_goods_id", 100)
        assert (saved.product_id, saved.match_method, saved.similarity_score) == (
            wrong.id, "fuzzy_name_manufacturer", 96,
        )


def test_primary_protection_and_reference_row_level_placeholder():
    with _session() as db:
        pf = _price_format(db)
        product = _product(db, code="REF")
        other = _product(db, code="OTHER")
        product.provisor_goods_id = 101
        almaty = _price_list(db, pf, source_key=128, filial_id=128)
        astana = _price_list(db, pf, source_key=133, filial_id=133)
        _item(db, almaty, distributor_goods_id="REF", goods_id=102, filial_id=128)
        _item(db, astana, distributor_goods_id="REF", goods_id=103, filial_id=133)
        unknown = _item(db, astana, distributor_goods_id="OTHER", goods_id=62413, filial_id=133)
        assert _sync_provisor_reference_mapping_from_items(
            db, price_list_ids=[almaty.id],
        )["conflict_128_133"] == 1
        with pytest.raises(ValueError, match="already has"):
            assign_primary_goods_id(db, product, 102)
        with pytest.raises(ValueError, match="another SAP"):
            assign_primary_goods_id(db, other, 101)
        with pytest.raises(ValueError, match="does not identify"):
            assign_primary_goods_id(db, other, 62413)
        rematch_price_list_items_by_product(db=db, price_list=astana)
        db.refresh(unknown)
        assert product.provisor_goods_id == 101
        assert other.provisor_goods_id is None
        assert unknown.product_id == other.id


@pytest.fixture(params=["sqlite", "postgresql"])
def pricing_session(request):
    if request.param == "sqlite":
        with _session() as db:
            yield db
        return
    url = os.getenv("TEST_PROVISOR_LOCAL_POSTGRES_URL")
    if not url:
        pytest.skip("local disposable PostgreSQL URL is required")
    parsed = make_url(url)
    if parsed.host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.fail("the Provisor integrity regression requires local PostgreSQL")
    engine = create_engine(parsed)
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            Base.metadata.create_all(connection)
            with Session(connection) as db:
                yield db
            if transaction.is_active:
                transaction.rollback()
    finally:
        engine.dispose()


def test_regular_pricing_uses_verified_evidence_in_both_engines(pricing_session):
    db = pricing_session
    pf = _price_format(db)
    product = _product(db, code="TARGET")
    other = _product(db, code="OTHER")
    duplicate = _product(db, code="DUPLICATE")
    assign_primary_goods_id(db, product, 13029)
    assign_primary_goods_id(db, other, 303457)
    duplicate.provisor_goods_id = 303457
    price_list = _price_list(db, pf, source_key=159, filial_id=159)
    price_list.competitor_name = "Medservice"

    def add(goods, price, owner=None, match_type="provisor_goods_id"):
        row = _item(db, price_list, distributor_goods_id="EXT", goods_id=goods, filial_id=159)
        row.product_id = owner.id if owner is not None else None
        row.distributor_price = Decimal(price)
        row.match_type = match_type
        db.flush()
        return row

    explicit = add(571, 20, product, "manual_code_mapping")
    substitute = add(572, 30, product, "provisor_manual_substitute")
    wrong = add(303457, 200, product)
    ambiguous = add(303457, 300)
    unknown = add(62413, 400, product)
    another_unknown = add(62413, 500, other)
    rejected = add(13029, 600)
    db.add_all([
        CompetitorCodeMapping(platform="provisor", source_match_key="provisor:571", status="mapped", our_product_id=product.id),
        CompetitorCodeMapping(platform="provisor", source_match_key="provisor:13029", status="rejected"),
        ProductSubstituteMatch(source_type="provisor", source_goods_id=572, product_id=product.id, status="approved"),
    ])
    db.flush()

    relink_provisor_items_from_product_goods_ids(db=db, price_list_ids=[price_list.id])
    assert rejected.product_id is None
    resolution = dict(db.execute(select(
        CompetitorPriceListItem.id, provisor_product_expr(CompetitorPriceListItem, allow_fallback=True),
    )).all())
    assert resolution == {
        explicit.id: product.id, substitute.id: product.id, wrong.id: None,
        ambiguous.id: None, unknown.id: None, another_unknown.id: None, rejected.id: None,
    }
    recalculate_regular_competitor_percentiles(db=db)
    priced = db.scalars(select(RegularCompetitorPricePercentile)).all()
    assert {(row.product_id, row.sample_count) for row in priced} == {(product.id, 2)}
    assert min(row.value for row in priced) == Decimal("21")


def test_cache_context_changes_with_integrity_version_and_manual_revision(monkeypatch):
    with _session() as db:
        db.add(CompetitorMatchDependencyRevision(id=1, scope_type=dependencies.MANUAL_CODE_MAPPINGS, scope_key="global"))
        db.flush()
        current = dependencies.build_dependency_vector(db=db)
        with monkeypatch.context() as patch:
            patch.setattr(dependencies, "MATCHER_VERSION", "legacy-context-scoped-decisions-v5")
            old = dependencies.build_dependency_vector(db=db)
        assert old.fingerprint != current.fingerprint
        dependencies.bump_dependency_revision(db=db, scope_type=dependencies.MANUAL_CODE_MAPPINGS)
        assert dependencies.build_dependency_vector(db=db).fingerprint != current.fingerprint


@pytest.mark.parametrize("rematch", [rematch_price_list_items, rematch_price_list_items_by_product])
def test_reference_sku_cannot_redirect_goods_owned_by_another_package(pricing_session, rematch):
    db = pricing_session
    pf = _price_format(db)
    pack10 = _product(db, code="000000000001003879", name="Furacilin 20 mg N10")
    pack100 = _product(db, code="000000000001018963", name="Furacilin 20 mg N100")
    assign_primary_goods_id(db, pack10, 13029)
    assign_primary_goods_id(db, pack100, 303457)
    source = _price_list(db, pf, source_key=128, filial_id=128)
    item = _item(db, source, distributor_goods_id=pack10.code, goods_id=303457,
                 filial_id=128, name=pack100.name)
    # A stale match must not authorize the other package at publication time.
    item.product_id = pack10.id
    item.match_type = "reference_filial_128_distributor_goods_id"
    db.flush()
    eligible_product = db.scalar(select(provisor_product_expr(CompetitorPriceListItem)).where(
        CompetitorPriceListItem.id == item.id,
    ))

    rematch(db=db, price_list=source)
    db.refresh(item)
    assert (eligible_product, item.product_id) == (None, pack100.id)


@pytest.mark.parametrize("rematch", [rematch_price_list_items, rematch_price_list_items_by_product])
def test_reference_sku_normalizes_numeric_padding_without_merging_other_codes(pricing_session, rematch):
    db = pricing_session
    pf = _price_format(db)
    product = _product(db, code="000000000001003879")
    duplicate_a = _product(db, code="123")
    duplicate_b = _product(db, code="000123")
    prefixed = _product(db, code="SAP-500")
    _product(db, code="500")
    source = _price_list(db, pf, source_key=128, filial_id=128)
    row = _item(db, source, distributor_goods_id="1003879", goods_id=62413, filial_id=128)
    _item(db, source, distributor_goods_id="0000123", goods_id=9933, filial_id=128)
    _item(db, source, distributor_goods_id="SAP-500", goods_id=9850, filial_id=128)

    rematch(db=db, price_list=source)
    db.flush()
    db.expire_all()
    assert (row.product_id, product.provisor_goods_id) == (product.id, None)
    assert db.scalar(select(provisor_product_expr(CompetitorPriceListItem)).where(
        CompetitorPriceListItem.id == row.id,
    )) == product.id
    assert duplicate_a.provisor_goods_id is None and duplicate_b.provisor_goods_id is None
    assert prefixed.provisor_goods_id == 9850


def test_postgresql_manual_mapping_accepts_more_than_protocol_parameter_limit(pricing_session):
    from backend.app.services.competitors.code_mappings import apply_manual_mappings_to_items

    db = pricing_session
    if db.get_bind().dialect.name != "postgresql":
        pytest.skip("PostgreSQL protocol parameter limit")
    pf = _price_format(db)
    product = _product(db)
    source = _price_list(db, pf, source_key=159, filial_id=159)
    last_goods_id = 165536
    db.add(CompetitorCodeMapping(
        platform="provisor", source_match_key=f"provisor:{last_goods_id}",
        status="mapped", our_product_id=product.id,
    ))
    db.flush()
    items = [
        CompetitorPriceListItem(id=goods_id, provisor_goods_id=goods_id)
        for goods_id in range(100001, last_goods_id + 1)
    ]
    result = apply_manual_mappings_to_items(db=db, price_list=source, items=items)
    assert result["itemIds"] == {last_goods_id}
    assert items[-1].product_id == product.id


def test_verified_historical_match_can_be_restored_without_trusting_saved_exact_label(pricing_session):
    db = pricing_session
    pf = _price_format(db)
    pack100 = _product(db, code="000000000001018963", name="Furacilin 20 mg N100")
    source = _price_list(db, pf, source_key=1392, filial_id=1392)
    item = _item(db, source, distributor_goods_id="HISTORICAL", goods_id=303457,
                 filial_id=1392, name=pack100.name)
    item.product_id = pack100.id
    item.match_type = "provisor_goods_id"
    saved = SourceGoodsMatch(
        price_format_id=pf.id, source_type="provisor", distributor_goods_id="HISTORICAL",
        goods_id=303457, product_id=pack100.id, match_method="provisor_goods_id",
    )
    db.add(saved)
    db.flush()
    query = select(provisor_product_expr(CompetitorPriceListItem)).where(CompetitorPriceListItem.id == item.id)
    assert db.scalar(query) is None

    saved.match_method = "manual_approved"
    db.flush()
    assert db.scalar(query) == pack100.id
    assert pack100.provisor_goods_id is None


def test_reviewed_archived_arpheflu_offer_restores_only_verified_package(pricing_session):
    db = pricing_session
    pf = _price_format(db)
    target = _product(db, code="000000000001001147", name="Арпефлю 100мг №20 таб")
    other_pack = _product(db, code="000000000001010057", name="Арпефлю 100мг №30 таб")
    assign_primary_goods_id(db, other_pack, 122141)
    source = _price_list(db, pf, source_key=1397, filial_id=1397)
    archived = _item(db, source, distributor_goods_id="00000018351", goods_id=105201,
                     filial_id=1397, name="Арпефлю, таб. 100мг №20")
    wrong_pack = _item(db, source, distributor_goods_id="OTHER", goods_id=122141,
                       filial_id=1397, name="Арпефлю 100мг №30 таб")
    for row in (archived, wrong_pack):
        row.product_id = target.id
        row.match_type = "provisor_goods_id"
    archived.distributor_price = Decimal("2798")
    db.flush()
    query = select(CompetitorPriceListItem.id, provisor_product_expr(CompetitorPriceListItem))
    assert dict(db.execute(query).all()) == {archived.id: None, wrong_pack.id: None}

    # Historical row 14811. Review established the exact 100 mg / №20 identity.
    assign_primary_goods_id(db, target, 105201)
    assert dict(db.execute(query).all()) == {archived.id: target.id, wrong_pack.id: None}
    assert archived.distributor_price == Decimal("2798")


@pytest.mark.parametrize("rematch", [rematch_price_list_items, rematch_price_list_items_by_product])
@pytest.mark.parametrize("legacy", [False, True], ids=["mapping", "saved-approval"])
def test_stale_approval_cannot_override_verified_goods_owner(pricing_session, rematch, legacy):
    db = pricing_session
    pf = _price_format(db)
    wrong = _product(db, code="000000000001001147", name="Арпефлю 100мг №20 таб")
    owner = _product(db, code="000000000001010057", name="Арпефлю 100мг №30 таб")
    assign_primary_goods_id(db, owner, 122141)
    source = _price_list(db, pf, source_key=1397, filial_id=1397)
    row = _item(db, source, distributor_goods_id="ARCHIVED-OFFER", goods_id=122141,
                filial_id=1397, name=owner.name)
    row.product_id, row.match_type = wrong.id, "manual_code_mapping"
    if legacy:
        db.add(SourceGoodsMatch(
            price_format_id=pf.id, source_type="provisor", distributor_goods_id="ARCHIVED-OFFER",
            goods_id=122141, product_id=wrong.id, match_method="manual_approved",
        ))
    else:
        mapping = CompetitorCodeMapping(
            platform="provisor", source_match_key="provisor:122141",
            status="mapped", our_product_id=wrong.id,
        )
        db.add(mapping)
    db.flush()
    if not legacy:
        from backend.app.services.competitors.code_mappings import apply_mapping_to_matching_items

        with pytest.raises(ValueError, match="belongs to another SAP product"):
            apply_mapping_to_matching_items(db=db, mapping=mapping, product=wrong)
    query = select(provisor_product_expr(CompetitorPriceListItem)).where(CompetitorPriceListItem.id == row.id)
    stale_eligible = db.scalar(query)
    rematch(db=db, price_list=source)
    db.refresh(row)
    assert (stale_eligible, row.product_id) == (None, owner.id)

def test_postgresql_cache_reuses_current_snapshot_and_invalidates_on_rejection(pricing_session, monkeypatch):
    from backend.app.models import CompetitorMatchSnapshotItem, CompetitorPrice, PriceFormatCompetitorAssignment
    from backend.app.services.competitor_assignments import get_assigned_competitor_price_lists
    from backend.app.services.matching_cache.capture import capture_and_publish_legacy_source_version
    from backend.app.services.matching_cache.materialization import MatchingCacheConflict, materialize_ready_snapshots
    from backend.app.services.matching_cache.shadow import build_shadow_snapshot, get_or_create_shadow_snapshot

    db = pricing_session
    if db.get_bind().dialect.name != "postgresql":
        pytest.skip("cache materialization requires PostgreSQL")
    monkeypatch.setenv("MATCH_CACHE_ENABLED", "1")
    monkeypatch.setenv("MATCH_CACHE_DUAL_WRITE", "1")
    pf = _price_format(db)
    right = _product(db, code="RIGHT", name="Furacilin 20 mg N100")
    wrong = _product(db, code="WRONG", name="Furacilin 20 mg N10")
    assign_primary_goods_id(db, right, 303457)
    assign_primary_goods_id(db, wrong, 13029)
    price_list = _price_list(db, pf, source_key=159, filial_id=159)
    row = _item(db, price_list, distributor_goods_id="PLK-100", goods_id=303457, filial_id=159)
    row.product_id, row.match_type, row.match_score = wrong.id, "provisor_goods_id", 96
    db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=price_list.id))
    db.flush()
    capture = capture_and_publish_legacy_source_version(db=db, competitor_price_list_id=price_list.id)
    assert capture.version_id is not None
    snapshot, reused = get_or_create_shadow_snapshot(db=db, source_version_id=capture.version_id)
    assert not reused
    build_shadow_snapshot(db=db, snapshot_id=snapshot.id)
    decision = db.scalar(select(CompetitorMatchSnapshotItem).where(
        CompetitorMatchSnapshotItem.match_snapshot_id == snapshot.id,
    ))
    assert decision.product_id == right.id
    assert db.get(CompetitorPriceListItem, row.id).product_id == wrong.id

    assigned = get_assigned_competitor_price_lists(db=db, price_format_id=pf.id)
    first = materialize_ready_snapshots(db=db, price_format_id=pf.id, assigned=assigned, read_mode="fallback")
    second = materialize_ready_snapshots(db=db, price_format_id=pf.id, assigned=assigned, read_mode="fallback")
    assert first.used_cache and second.materialization_reused
    assert db.scalars(select(CompetitorPrice.product_id)).all() == [right.id]
    with monkeypatch.context() as patch:
        patch.setattr(dependencies, "MATCHER_VERSION", "next-integrity-policy")
        old_policy = materialize_ready_snapshots(
            db=db, price_format_id=pf.id, assigned=assigned, read_mode="fallback",
        )
        assert not old_policy.used_cache


    db.add(CompetitorCodeMapping(platform="provisor", source_match_key="provisor:303457", status="rejected"))
    dependencies.bump_dependency_revision(db=db, scope_type=dependencies.MANUAL_CODE_MAPPINGS)
    with pytest.raises(MatchingCacheConflict, match="dependency revision mismatch"):
        materialize_ready_snapshots(db=db, price_format_id=pf.id, assigned=assigned, read_mode="fallback")

    stats = rematch_price_list_items_by_product(db=db, price_list=price_list)
    assert stats["_matchedRows"] == []
    db.refresh(row)
    assert (row.product_id, row.match_type) == (None, "manual_rejected")

def test_refresh_preserves_rejection_and_quarantines_inconsistent_assignment():
    from backend.app.services.competitor_price_lists import upsert_unified_price_list
    from backend.tests.test_competitor_price_list_replacement import (
        _item as incoming_item, _items, _price_list as incoming_price_list, _seed,
    )

    with _session() as db:
        _format, product_a, product_b = _seed(db)
        row = upsert_unified_price_list(
            db=db, price_format_code="FMT", price_list=incoming_price_list(),
            items=[
                incoming_item(goods_id=1001, distributor_goods_id="FIRST"),
                incoming_item(goods_id=1002, distributor_goods_id="SECOND"),
            ],
            run_matching=False,
        )
        by_goods = {item.provisor_goods_id: item for item in _items(db)}
        by_goods[1001].product_id = product_b.id
        by_goods[1001].match_score = 96
        by_goods[1002].product_id = None
        by_goods[1002].match_type = "manual_rejected"
        db.add(CompetitorCodeMapping(
            platform="provisor", source_match_key="provisor:1002", status="rejected",
        ))
        db.commit()

        upsert_unified_price_list(
            db=db, price_format_code="FMT", price_list=incoming_price_list(),
            items=[
                incoming_item(goods_id=1001, distributor_goods_id="FIRST", price="11"),
                incoming_item(goods_id=1002, distributor_goods_id="SECOND", price="12"),
            ],
            run_matching=False,
        )
        by_goods = {item.provisor_goods_id: item for item in _items(db)}
        assert (by_goods[1001].product_id, by_goods[1001].match_type) == (None, "identity_conflict")
        assert (by_goods[1002].product_id, by_goods[1002].match_type) == (None, "manual_rejected")
        assert product_a.provisor_goods_id == 1001
        relink_provisor_items_from_product_goods_ids(db=db, price_list_ids=[row.id])
        assert all(item.product_id is None for item in _items(db))

@pytest.mark.parametrize("goods_id", [62413, None])
def test_non_identifying_manual_approval_applies_to_one_source_row(goods_id):
    from backend.app.services.competitors.code_mappings import (
        apply_mapping_to_matching_items, mapping_source_payload, upsert_code_mapping,
    )

    with _session() as db:
        pf = _price_format(db)
        product = _product(db, code="ROW-OWNER")
        source = _price_list(db, pf, source_key=159, filial_id=159)
        first = _item(db, source, distributor_goods_id="89001", goods_id=goods_id, filial_id=159)
        second = _item(db, source, distributor_goods_id="89002", goods_id=goods_id, filial_id=159)
        # Reusing the supplier ID must not make the second physical row eligible.
        first.provisor_id = second.provisor_id = 501 if goods_id is not None else None
        db.flush()
        mapping = upsert_code_mapping(
            db=db, platform="provisor", product=product,
            source_payload=mapping_source_payload("provisor", first),
        )
        db.flush()
        assert apply_mapping_to_matching_items(db=db, mapping=mapping, product=product) == 1
        rematch_price_list_items_by_product(db=db, price_list=source)
        db.refresh(first)
        db.refresh(second)
        assert (first.product_id, first.match_type) == (product.id, "manual_code_mapping")
        assert second.product_id is None
        assert product.provisor_goods_id is None


def test_manual_approval_requires_same_physical_row_and_identity(pricing_session):
    from backend.app.services.competitors.code_mappings import (
        apply_mapping_to_matching_items, mapping_source_payload, upsert_code_mapping,
    )

    db = pricing_session
    pf = _price_format(db)
    product = _product(db)
    source = _price_list(db, pf, source_key=159)
    item = _item(db, source, distributor_goods_id="ORIGINAL", goods_id=None, filial_id=159)
    item.provisor_id = 501
    db.flush()
    mapping = upsert_code_mapping(db=db, platform="provisor", product=product,
                                  source_payload=mapping_source_payload("provisor", item))
    db.flush()
    assert apply_mapping_to_matching_items(db=db, mapping=mapping, product=product) == 1
    query = select(provisor_product_expr(CompetitorPriceListItem)).where(CompetitorPriceListItem.id == item.id)
    assert db.scalar(query) == product.id
    item.distributor_goods_id = "REUSED"
    db.flush()
    assert db.scalar(query) is None
    assert apply_mapping_to_matching_items(db=db, mapping=mapping, product=product) == 0

def test_matching_cache_context_tracks_overlapping_other_filial_only():
    from backend.app.services.matching_cache.context import _reference_sources

    with _session() as db:
        pf = _price_format(db)
        almaty = _price_list(db, pf, source_key="almaty", filial_id=128)
        astana = _price_list(db, pf, source_key="astana", filial_id=133)
        other = _price_list(db, pf, source_key="other-reference", filial_id=133)
        _item(db, almaty, distributor_goods_id="SKU-1", goods_id=501, filial_id=128)
        _item(db, astana, distributor_goods_id="SKU-1", goods_id=502, filial_id=133)
        _item(db, other, distributor_goods_id="SKU-2", goods_id=503, filial_id=133)
        references = _reference_sources(db=db, source_ids=(almaty.id,))
        assert {ref.source_id for ref in references} == {almaty.id, astana.id}
