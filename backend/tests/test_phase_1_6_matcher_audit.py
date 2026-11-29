"""Isolated matcher audit. Expected failures retain a release-blocking reproduction."""
import pytest
import json
from sqlalchemy import select

from backend.app.models import (
    CompetitorCodeMapping, CompetitorPrice, CompetitorPriceListItem, CompetitorPricePercentile,
    EmitAggregateProvenance, PriceFormatCompetitorAssignment, ProductExtra, RegularCompetitorPricePercentile,
    SourceGoodsMatch,
)
from backend.app.services import competitor_matching as matching
from backend.app.services.competitor_percentiles import (
    fanout_emit_percentiles_from_price_format, recalculate_competitor_percentiles,
    recalculate_regular_competitor_percentiles, verified_emit_aggregate_scope,
)
from backend.app.services.competitor_price_lists import (
    _replace_assigned_competitor_price_rows_for_list, _replace_legacy_price_rows_for_list,
    relink_provisor_items_from_product_goods_ids,
)
from backend.app.services.competitor_persist import persist_provisor_prices
from backend.app.services.provisor_identity import provisor_product_expr, row_mapping_key_for_item
from backend.tests.test_provisor_goods_id_matching import _item, _price_format, _price_list, _product, _session
from backend.tests.test_provisor_matching_integrity import pricing_session


@pytest.mark.parametrize("name, expected", [
    ("percentile:5:regional:emit:1106:Aktau:Emit:p20", 100),
    ("percentile:98:regional:emit:1106:Aktau:Emit:p20", 100),
    ("percentile:emit:1106:Emit:Aktau:p20", 100),
    ("percentile:5:kazakhstan:emit:kazakhstan:Emit:Kazakhstan:Emit:p20", 140),
    ("percentile:98:kazakhstan:emit:kazakhstan:Emit:Kazakhstan:Emit:p20", 140),
    ("percentile:emit:kazakhstan:Emit:Emit:Kazakhstan:p20", 140),
    ("percentile:98:kazakhstan:emit:kazakhstan:Emit:Aktau:Emit:p20", None),
    ("percentile:98:kazakhstan:emit:1106:Kazakhstan:Emit:p20", None),
    ("percentile:98:kazakhstan:emit:kazakhstan:Other:Kazakhstan:Other:p20", None),
])
def test_verified_emit_price_uses_exact_scope_and_historical_identity(pricing_session, monkeypatch, name, expected):
    from backend.app.models import PriceFormat
    from backend.app.services.competitor_percentiles import recalculate_emit_percentiles_globally
    from backend.app.services.pricing import emit_pricing_readiness, load_percentile_price_cache

    db = pricing_session
    monkeypatch.setenv("GLOBAL_EMIT_PERCENTILES", "true")
    canonical = PriceFormat(id=4, code="CANONICAL", name="Canonical")
    pf = PriceFormat(id=5, code="CUSTOMER", name="Customer", competitor_price_mode="percentile")
    db.add_all([canonical, pf])
    db.flush()
    product = _product(db, name="Test medicine 20 mg N10", code="HOTFIX")
    source_ids = []
    for filial, branch, price in [(1106, "Aktau", 100), (1052, "Almaty", 300)]:
        source = _price_list(db, canonical, source_key=str(filial))
        source.source_type = "emit"
        source.source_key = f"emit:{filial}"
        source.branch_name = branch
        source.competitor_name = "Emit"
        offer = _item(db, source, distributor_goods_id=f"OFFER-{filial}", name=product.name)
        offer.product_id = product.id
        offer.distributor_price = price
        source_ids.append(source.id)
    db.add(PriceFormatCompetitorAssignment(
        price_format_id=pf.id, competitor_price_list_id=source_ids[0], is_active=True,
    ))
    db.add(CompetitorPrice(price_format_id=pf.id, source_name=name, coefficient=1))
    db.flush()
    recalculate_emit_percentiles_globally(db=db, source_price_list_ids=source_ids)
    cache = load_percentile_price_cache(db, pf.id)
    values = [value for value, key, *_ in cache.get(product.id, {}).get(20, []) if key == name]
    assert values == ([] if expected is None else [expected])
    assert (emit_pricing_readiness(db, pf, price_cache=cache)["code"] == "READY") == (expected is not None)


@pytest.mark.parametrize("failure", [None, "stale", "publisher"])
def test_worker_keeps_unassigned_fifth_historical_source(pricing_session, monkeypatch, failure):
    from backend.app.models import PriceFormat
    from backend.app.services import emit_worker
    from backend.app.services.competitor_percentiles import recalculate_emit_percentiles_globally

    db = pricing_session
    monkeypatch.setenv("GLOBAL_EMIT_PERCENTILES", "true")
    canonical = PriceFormat(id=4, code="CANONICAL", name="Canonical")
    db.add(canonical)
    db.flush()
    product = _product(db, name="Test medicine 20 mg N10", code="FIVE")
    sources = []
    for filial in (1106, 1108, 1111, 1052, 1149):
        source = _price_list(db, canonical, source_key=str(filial))
        source.source_type = "emit"
        source.source_key = f"emit:{filial}"
        source.branch_name = f"Branch {filial}"
        source.competitor_name = "Emit"
        offer = _item(db, source, distributor_goods_id=f"OFFER-{filial}", name=product.name)
        offer.product_id = product.id
        offer.distributor_price = 100
        sources.append(source)
    db.flush()
    ids = [source.id for source in sources]
    recalculate_emit_percentiles_globally(db=db, source_price_list_ids=ids)
    proof = db.get(EmitAggregateProvenance, 4)
    if failure is None:
        db.delete(proof)  # Restore snapshot has historical rows and an empty proof table.
        db.flush()
        result = emit_worker._recalculate_percentiles_for_emit_rows(db, price_list_ids=ids[:4], scope_to_price_list_ids=True)
        assert result["canonical_publication_price_list_ids"] == ids
        assert {row[0] for row in json.loads(db.get(EmitAggregateProvenance, 4).source_scope)} == set(ids)
        return

    before = (proof.source_scope, proof.output_fingerprint)
    if failure == "publisher":
        def fail_after_publication(**kwargs):
            recalculate_emit_percentiles_globally(**kwargs)
            raise RuntimeError("injected publisher failure")

        monkeypatch.setattr(emit_worker, "recalculate_emit_percentiles_globally", fail_after_publication)
    with pytest.raises(RuntimeError, match="stale or inactive|injected publisher failure"), db.begin_nested():
        if failure == "stale":
            sources[-1].last_refresh_status = "stale"
            db.flush()
        emit_worker._recalculate_percentiles_for_emit_rows(db, price_list_ids=ids[:4], scope_to_price_list_ids=True)
    proof = db.get(EmitAggregateProvenance, 4)
    assert (proof.source_scope, proof.output_fingerprint) == before


CASES = [
    ("acyclostad-308", "Ациклостад крем 5% 5 г", "Ациклостад крем 5% 2 г", 308),
    ("ambro-38028", "Амбро 15 мг/2 мл №10 амп", "Амбро 15 мг/2 мл №5 амп", 38028),
    ("valodip-212852", "Валодип 5/80 мг №30 таб", "Валодип 5/160 мг №30 таб", 212852),
    ("lefol-152535", "Лефол Ламира 400 мкг таб", "Лефол Ламира 175 мкг таб", 152535),
    ("cefazolin-308861", "Цефазолин 0,5 г пор", "Цефазолин 1 г пор", 308861),
    ("equator", "Экватор 10/5 мг №30 таб", "Экватор 10/20 мг №30 таб", 700001),
    ("amlessa", "Амлесса 4/5 мг №30 таб", "Амлесса 4/10 мг №30 таб", 700002),
    ("aquadetrim", "Аквадетрим Форте 2000 МЕ №30 капс", "Аквадетрим Форте 4000 МЕ №30 капс", 700003),
    ("nazopheron", "Назоферон спрей назальный", "Назоферон капли назальные", 700004),
    ("hilo", "Хило-Гель 10 мл", "Хило-Дуал 10 мл", 700005),
    ("furacilin", "Фурацилин 20 мг №10 таб", "Фурацилин 20 мг №100 таб", 303457),
]
MATCHERS = (matching.rematch_price_list_items, matching.rematch_price_list_items_by_product)


class DiagnosticFalseMatch(AssertionError):
    """A rejected identity was recorded without becoming price-eligible."""



def _score_cases():
    for case, sap_name, offer_name, goods in CASES:
        for score in (90, 95, 98, 100):
            for rematch in MATCHERS:
                yield pytest.param(rematch, score, sap_name, offer_name, goods,
                                   id=f"{case}-{score}-{rematch.__name__}")


def _offer(db, sap_name, offer_name, goods, *, primary=False, reference=False):
    pf = _price_format(db)
    product = _product(db, code="000000000001003879", name=sap_name)
    if primary:
        product.provisor_goods_id = goods
    db.add(ProductExtra(product_id=product.id, manufacturer="Лекфарм"))
    filial = 128 if reference else 159
    source = _price_list(db, pf, source_key=filial, filial_id=filial)
    item = _item(db, source, distributor_goods_id="1003879" if reference else "SUP-1",
                 goods_id=goods, filial_id=filial, name=offer_name)
    item.raw_manufacturer = "Лекфарм"
    db.flush()
    return pf, product, source, item


def _assert_no_wrong_identity(db, product, item, *, diagnostic_failure=False):
    db.flush()
    db.refresh(item)
    result = db.scalar(select(provisor_product_expr(CompetitorPriceListItem, allow_fallback=True)).where(
        CompetitorPriceListItem.id == item.id
    ))
    saved_exact = db.scalars(select(SourceGoodsMatch).where(
        SourceGoodsMatch.product_id == product.id,
        SourceGoodsMatch.match_method.in_(("provisor_goods_id", "reference_filial_128_distributor_goods_id")),
    )).all()
    assert (result, saved_exact) == (None, [])
    if diagnostic_failure and item.product_id is not None:
        raise DiagnosticFalseMatch(f"wrong product assigned via {item.match_type}")
    assert item.product_id is None


@pytest.mark.parametrize("rematch,score,sap_name,offer_name,goods", list(_score_cases()))
def test_wrong_variant_fuzzy_scores(monkeypatch, rematch, score, sap_name, offer_name, goods):
    monkeypatch.setattr(matching, "_score", lambda *_: score)
    monkeypatch.setattr(matching, "_partial_ratio", lambda *_: score)
    with _session() as db:
        _, product, source, item = _offer(db, sap_name, offer_name, goods)
        rematch(db=db, price_list=source)
        assert product.provisor_goods_id is None
        _assert_no_wrong_identity(db, product, item, diagnostic_failure=True)


@pytest.mark.parametrize("rematch", MATCHERS)
def test_existing_wrong_primary_must_not_price_other_package(rematch, pricing_session):
    db = pricing_session
    _, product, source, item = _offer(db, *CASES[-1][1:], primary=True)
    source.competitor_name = "Medservice"
    for _ in range(2):
        rematch(db=db, price_list=source)
        _assert_no_wrong_identity(db, product, item)
    recalculate_regular_competitor_percentiles(db=db)
    assert db.scalar(select(RegularCompetitorPricePercentile.id).where(
        RegularCompetitorPricePercentile.product_id == product.id,
    ).limit(1)) is None


def test_unchecked_legacy_primary_must_not_price_other_package(pricing_session):
    db = pricing_session
    _, product, source, item = _offer(db, *CASES[-1][1:], primary=True)
    source.competitor_name = "Medservice"
    db.flush()
    candidate = db.scalar(select(provisor_product_expr(CompetitorPriceListItem, allow_fallback=True)).where(
        CompetitorPriceListItem.id == item.id,
    ))
    assert candidate == product.id
    for _ in range(2):
        recalculate_regular_competitor_percentiles(db=db)
        assert db.scalar(select(RegularCompetitorPricePercentile.id).where(
            RegularCompetitorPricePercentile.product_id == product.id,
        ).limit(1)) is None
    db.refresh(item)
    assert item.product_id is None


def test_regular_publication_and_relink_preserve_only_compatible_evidence(pricing_session):
    db = pricing_session
    _, product, source, primary = _offer(
        db, "Амбро 40 мг/мл 2 мл №10 амп", "Амбро 80 мг/2 мл №10 амп", 13029, primary=True,
    )
    source.competitor_name = "Medservice"
    alternate = _item(db, source, distributor_goods_id="ALT", goods_id=13030, name=primary.name)
    alternate.product_id = product.id
    alternate.match_type = "manual_code_mapping"
    contradictory = _item(
        db, source, distributor_goods_id="WRONG", goods_id=13029, name="Амбро 80 мг/2 мл №5 амп",
    )
    malformed = _item(db, source, distributor_goods_id="MALFORMED", goods_id=13029, name="???")
    archived_wrong = _item(db, source, distributor_goods_id="OLD", goods_id=13031, name=contradictory.name)
    archived_wrong.product_id = product.id
    archived_wrong.match_type = "manual_code_mapping"
    db.add_all([
        CompetitorCodeMapping(platform="provisor", source_match_key=row_mapping_key_for_item(alternate),
                              status="mapped", our_product_id=product.id),
        CompetitorCodeMapping(platform="provisor", source_match_key="provisor:13031",
                              status="mapped", our_product_id=product.id),
    ])
    db.flush()

    def assert_publication():
        recalculate_regular_competitor_percentiles(db=db)
        rows = db.scalars(select(RegularCompetitorPricePercentile).where(
            RegularCompetitorPricePercentile.product_id == product.id,
        )).all()
        assert len(rows) == 5
        assert {row.sample_count for row in rows} == {2}

    assert_publication()
    relink_provisor_items_from_product_goods_ids(db=db, price_list_ids=[source.id])
    for item in (primary, contradictory, malformed):
        db.refresh(item)
    assert primary.product_id == product.id
    assert {contradictory.match_type, malformed.match_type} == {"identity_conflict"}
    assert contradictory.product_id is None and malformed.product_id is None
    assert_publication()


def test_reference_sku_must_not_create_wrong_primary():
    with _session() as db:
        _, product, source, item = _offer(db, *CASES[-1][1:], reference=True)
        matching.rematch_price_list_items_by_product(db=db, price_list=source)
        assert product.provisor_goods_id is None
        _assert_no_wrong_identity(db, product, item)


@pytest.mark.parametrize("name", ["Фурацилин №10 таб", "Фурацилин 20 мг таб", "Фурацилин ???"])
def test_missing_structure_never_creates_authoritative_goods_claim(name):
    with _session() as db:
        _, product, source, item = _offer(db, "Фурацилин 20 мг №10 таб", name, 13029)
        matching.rematch_price_list_items_by_product(db=db, price_list=source)
        assert product.provisor_goods_id is None
        assert db.scalar(select(provisor_product_expr(CompetitorPriceListItem)).where(
            CompetitorPriceListItem.id == item.id,
        )) is None


@pytest.mark.parametrize("offer", ["Фурацилин, 20 мг N10 таб", "Фурацилин 20 мг №10 таб ЕАЭС"])
def test_equivalent_punctuation_pack_notation_and_region_preserve_valid_reference(offer):
    with _session() as db:
        _, product, source, item = _offer(db, "Фурацилин 20 мг №10 таб", offer, 13029, reference=True)
        matching.rematch_price_list_items_by_product(db=db, price_list=source)
        db.refresh(item)
        assert (product.provisor_goods_id, item.product_id) == (13029, product.id)
        assert db.scalar(select(provisor_product_expr(CompetitorPriceListItem)).where(
            CompetitorPriceListItem.id == item.id,
        )) == product.id


@pytest.mark.parametrize("goods", [62413, 999103])
def test_placeholder_and_duplicate_owner_never_authorize_numeric_fallback(goods):
    with _session() as db:
        _, product, _, item = _offer(db, "Фурацилин 20 мг №10 таб", "Other offer", goods, primary=True)
        other = _product(db, code="OTHER", name="Unrelated product")
        other.provisor_goods_id = goods
        db.flush()
        assert product.id != other.id
        assert db.scalar(select(provisor_product_expr(CompetitorPriceListItem, allow_fallback=True)).where(
            CompetitorPriceListItem.id == item.id,
        )) is None


@pytest.mark.parametrize("match_mode", ["numeric", "stored", "sku", "distributor"])
def test_emit_publication_must_not_price_placeholder_primary(monkeypatch, pricing_session, match_mode):
    monkeypatch.setattr(
        "backend.app.services.competitor_percentiles.global_emit_percentiles_enabled", lambda: False,
    )
    db = pricing_session
    pf, product, source, placeholder = _offer(
        db, "Grandaxin 50 mg N20 tablets", "Unknown goods", 62413, primary=True,
    )
    if match_mode == "stored":
        placeholder.product_id = product.id
    elif match_mode == "sku":
        placeholder.matched_sku = product.code
    elif match_mode == "distributor":
        placeholder.distributor_goods_id = product.code
    source.source_type = "emit"
    source.source_key = "emit:1106"
    source.competitor_name = "Emit"
    source.branch_name = "Test branch"
    valid = _product(db, code="CONTROL", name="Verified control")
    control = _item(db, source, distributor_goods_id="CONTROL")
    control.product_id = valid.id
    db.flush()
    recalculate_competitor_percentiles(
            db=db, price_format_id=pf.id, source_price_list_ids=[source.id], require_assignment=False,
    )
    assert db.scalar(select(CompetitorPricePercentile.id).where(
            CompetitorPricePercentile.product_id == valid.id,
            CompetitorPricePercentile.value.is_not(None),
    ).limit(1)) is not None
    wrong_percentile = db.scalar(select(CompetitorPricePercentile).where(
            CompetitorPricePercentile.product_id == product.id,
            CompetitorPricePercentile.value.is_not(None),
    ).limit(1))
    assert wrong_percentile is None


def test_emit_and_regular_validate_scoped_approval_and_structure(pricing_session, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(
        "backend.app.services.competitor_percentiles.global_emit_percentiles_enabled", lambda: False,
    )
    db = pricing_session
    name = "Furacilin 20 mg N10 tablets"
    pf, product, source, primary = _offer(db, name, name, 13029, primary=True)
    source.source_key = "emit:1106"
    source.competitor_name = "Emit"
    source.branch_name = "Test branch"
    primary.product_id = product.id

    for key in ("approved", "stale", "rejected", "global", "wrong_pack"):
        offer = _item(db, source, distributor_goods_id=key, goods_id=62413, name=name)
        offer.product_id = product.id
        if key == "wrong_pack":
            offer.name = "Furacilin 20 mg N100 tablets"
        if key != "global":
            db.add(CompetitorCodeMapping(
                platform="provisor", source_match_key=row_mapping_key_for_item(offer),
                status="rejected" if key == "rejected" else "mapped", our_product_id=product.id,
                approved_at=datetime(2026, 1, 1), created_by="fixture-reviewer",
            ))
        if key == "stale":
            offer.distributor_goods_id = "new-line"
    db.add(CompetitorCodeMapping(
        platform="provisor", source_match_key="provisor:62413", status="mapped",
        our_product_id=product.id, approved_at=datetime(2026, 1, 1), created_by="fixture-reviewer",
    ))
    db.flush()
    for _ in range(2):
        result = recalculate_competitor_percentiles(
            db=db, price_format_id=pf.id, source_price_list_ids=[source.id], require_assignment=False,
        )
        assert result["raw_price_rows"] == 2
        values = db.scalars(select(CompetitorPricePercentile).where(
            CompetitorPricePercentile.product_id == product.id,
            CompetitorPricePercentile.value.is_not(None),
            CompetitorPricePercentile.percentile_scope == "regional",
        )).all()
        assert values and {row.price_count for row in values} == {2}

    source.source_key = "regular:test"
    source.competitor_name = "Medservice"
    db.flush()
    recalculate_regular_competitor_percentiles(db=db)
    values = db.scalars(select(RegularCompetitorPricePercentile).where(
        RegularCompetitorPricePercentile.product_id == product.id,
    )).all()
    assert values and {row.sample_count for row in values} == {2}


def test_equivalent_concentration_and_total_dose_can_match():
    with _session() as db:
        _, product, source, item = _offer(db, "Амбро 40 мг/мл 2 мл №10 амп",
                                         "Амбро 80 мг/2 мл №10 амп", 13029, reference=True)
        matching.rematch_price_list_items_by_product(db=db, price_list=source)
        db.refresh(item)
        assert item.product_id == product.id
        assert product.provisor_goods_id == 13029
        assert db.scalar(select(provisor_product_expr(CompetitorPriceListItem)).where(
            CompetitorPriceListItem.id == item.id,
        )) == product.id


def test_direct_legacy_materialization_must_reject_wrong_package(pricing_session):
    from datetime import datetime

    db = pricing_session
    pf, product, source, item = _offer(db, *CASES[-1][1:], primary=True)
    item.product_id = product.id
    item.matched_sku = product.code
    db.flush()
    valid = _item(db, source, distributor_goods_id="VALID", goods_id=product.provisor_goods_id, name=product.name)
    valid.product_id = product.id
    valid.matched_sku = product.code
    valid.distributor_price = 22
    alternate = _item(db, source, distributor_goods_id="ALT", goods_id=62413, name=product.name)
    alternate.product_id = product.id
    alternate.matched_sku = product.code
    alternate.distributor_price = 33
    db.add_all([
        CompetitorCodeMapping(
            platform="provisor", source_match_key=row_mapping_key_for_item(alternate), status="mapped",
            our_product_id=product.id, created_by="fixture-reviewer", approved_at=datetime(2026, 1, 1),
        ),
        PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=source.id),
    ])
    db.flush()
    for writer in (_replace_legacy_price_rows_for_list, _replace_assigned_competitor_price_rows_for_list):
        for _ in range(2):
            writer(db=db, price_list=source)
            db.flush()
            assert sorted(db.scalars(select(CompetitorPrice.source_price).where(
                CompetitorPrice.product_id == product.id,
            ))) == [22, 33]
    assert db.get(CompetitorPriceListItem, item.id) is not None


def test_raw_provisor_persist_cannot_recreate_wrong_package(pricing_session):
    db = pricing_session
    pf, product, _, _ = _offer(db, *CASES[-1][1:], primary=True)
    incoming = [
        {"name": description, "distributorGoodsId": "1003879", "goodsId": goods, "goodsPrice": price}
        for description, goods, price in (
            ("Фурацилин 20 мг №100 таб", product.provisor_goods_id, 10),
            (product.name, 62413, 11),
            (product.name, product.provisor_goods_id, 22),
        )
    ]
    for _ in range(2):
        result = persist_provisor_prices(db=db, price_format_code=pf.code, filial_id=159, items=incoming)
        assert result.inserted_prices == 1
        assert db.scalars(select(CompetitorPrice.source_price).where(
            CompetitorPrice.product_id == product.id,
        )).all() == [22]


def test_cached_emit_fanout_must_not_copy_pre_guard_placeholder(pricing_session, monkeypatch):
    monkeypatch.setattr(
        "backend.app.services.competitor_percentiles.global_emit_percentiles_enabled", lambda: False,
    )
    db = pricing_session
    pf, product, source, offer = _offer(
        db, "Furacilin 20 mg N10 tablets", "Unknown goods", 62413, primary=True,
    )
    source.source_type = "emit"
    source.source_key = "emit:1106"
    source.competitor_name = "Emit"
    source.branch_name = "Test branch"
    offer.product_id = product.id
    target = type(pf)(code="TARGET-EMIT", name="Target Emit")
    db.add(target)
    db.flush()
    db.add(CompetitorPricePercentile(
        price_format_id=pf.id, product_id=product.id, competitor_price_list_id=source.id,
        source_type="emit", source_key=source.source_key, branch_name=source.branch_name,
        competitor_name=source.competitor_name, percentile_scope="regional", percentile=10, value=10,
        source_count=1, price_count=1, used_price_count=1,
    ))
    db.flush()
    fanout_emit_percentiles_from_price_format(
        db=db, source_price_format_id=pf.id, target_price_format_id=target.id, source_price_list_ids=[source.id],
    )
    assert db.scalar(select(CompetitorPricePercentile.id).where(
        CompetitorPricePercentile.price_format_id == target.id, CompetitorPricePercentile.value.is_not(None),
    )) is None


def test_cached_emit_requires_current_input_policy_and_scope(pricing_session, monkeypatch):
    from datetime import datetime

    monkeypatch.setattr(
        "backend.app.services.competitor_percentiles.global_emit_percentiles_enabled", lambda: False,
    )
    db = pricing_session
    name = "Furacilin 20 mg N10 tablets"
    pf, product, source, primary = _offer(db, name, name, 13029, primary=True)
    source.source_key = "emit:1106"
    source.competitor_name = "Emit"
    source.branch_name = "First"
    target = type(pf)(code="TARGET-VALID", name="Target")
    other = _price_list(db, pf, source_key="other")
    other.source_key = "emit:1108"
    other.competitor_name = source.competitor_name
    other.branch_name = "Second"
    _item(db, other, distributor_goods_id="OTHER", goods_id=13029, name=name)
    alternate = _item(db, source, distributor_goods_id="APPROVED", goods_id=62413, name=name)
    approval = CompetitorCodeMapping(
        platform="provisor", source_match_key=row_mapping_key_for_item(alternate), status="mapped",
        our_product_id=product.id, approved_at=datetime(2026, 1, 1), created_by="fixture-reviewer",
    )
    db.add_all([target, approval])
    db.flush()

    def build():
        return recalculate_competitor_percentiles(
            db=db, price_format_id=pf.id, source_price_list_ids=[source.id], require_assignment=False,
        )

    def fanout(source_id=source.id):
        return fanout_emit_percentiles_from_price_format(
            db=db, source_price_format_id=pf.id, target_price_format_id=target.id,
            source_price_list_ids=[source_id],
        )

    assert build()["raw_price_rows"] == 2
    assert fanout()["compatibility_rows_created"] > 0
    assert fanout()["compatibility_rows_created"] > 0
    assert fanout(other.id)["provenance"] == "unverified"
    source.branch_name = "Changed branch"
    assert fanout()["provenance"] == "unverified"
    source.branch_name = "First"
    proof = db.get(EmitAggregateProvenance, pf.id)
    proof.policy_fingerprint = "0" * 64
    assert fanout()["provenance"] == "unverified"
    build()
    stored = db.scalars(select(CompetitorPricePercentile).where(
        CompetitorPricePercentile.price_format_id == pf.id,
        CompetitorPricePercentile.value.is_not(None),
    ).limit(1)).one()
    stored.value = 999
    assert fanout()["provenance"] == "unverified"
    build()
    primary.distributor_price = 42
    assert fanout()["provenance"] == "unverified"
    assert db.scalar(select(CompetitorPricePercentile.id).where(
        CompetitorPricePercentile.price_format_id == target.id, verified_emit_aggregate_scope(db, target.id),
    ).limit(1)) is None
    build()
    approval.approved_at = None
    assert fanout()["provenance"] == "unverified"
    approval.approved_at = datetime(2026, 1, 1)
    build()
    approval.status = "rejected"
    assert fanout()["provenance"] == "unverified"
    assert build()["raw_price_rows"] == 1
    assert fanout()["compatibility_rows_created"] > 0
    product.provisor_goods_id = 955
    assert fanout()["provenance"] == "unverified"

    from backend.app.services import competitor_percentiles as service

    product.provisor_goods_id = 13029
    build()
    writer_name = f"_fanout_emit_percentiles_{'postgresql' if db.bind.dialect.name == 'postgresql' else 'python'}"
    writer = getattr(service, writer_name)

    def change_after_copy(**kwargs):
        result = writer(**kwargs)
        primary.distributor_price = 101
        return result

    monkeypatch.setattr(service, writer_name, change_after_copy)
    with pytest.raises(RuntimeError, match="changed during fanout"):
        fanout()
    assert primary.distributor_price == 42


@pytest.mark.parametrize("global_storage", [False, True], ids=["local-format", "canonical-format"])
def test_release_pricing_availability_before_and_after_scoped_emit_build(pricing_session, monkeypatch, global_storage):
    from datetime import date
    from time import perf_counter
    from sqlalchemy import event
    from backend.app.models import CalculatedPrice, PriceList
    from backend.app.services import competitor_percentiles as emit
    from backend.app.services.percentile_export import load_percentile_export_price_cells
    from backend.app.services.percentile_preparation import (
        ensure_percentile_ready_for_generation, mark_percentile_preparation_ready_for_catalog,
        percentile_preparation_to_dict,
    )
    from backend.app.services.pricing import calculate_prices
    from backend.app.services.pricing_workflow.locks import PricingWorkflowTransactionLockLease
    from backend.tests import test_pricing_engine_targeted_fixes as fixtures

    db = pricing_session
    monkeypatch.setenv("GLOBAL_EMIT_PERCENTILES", str(global_storage).lower())
    pf = fixtures._format(db, price_format_id=5)
    pf.competitor_price_mode = "mixed"
    pf.percentile_number = 10
    storage = type(pf)(id=4, code="CANONICAL", name="Canonical") if global_storage else pf
    if global_storage:
        db.add(storage)
    product = fixtures._product(db, code="READINESS-SKU", cost=100)
    product.name = "Test medicine 20 mg N10"
    emit_source = _price_list(db, storage, source_key="availability")
    emit_source.source_type = "emit"
    emit_source.source_key = "emit:1106"
    emit_source.branch_name = "Almaty"
    emit_source.competitor_name = "Emit"
    db.add(PriceFormatCompetitorAssignment(
        price_format_id=pf.id, competitor_price_list_id=emit_source.id,
        percentile_mode="multi_price_per_sku",
    ))
    config = fixtures._assign_emit_percentile_config(
        db, pf, source_key="emit:1106", region="Almaty", competitor="Emit", percentile=10,
    )
    fixtures._stored_percentile(
        db, storage, product, source_key="emit:1106", region="Almaty",
        competitor="Emit", percentile=10, value=120,
    )
    offer = _item(db, emit_source, distributor_goods_id="VERIFIED", name=product.name)
    offer.product_id = product.id
    offer.distributor_price = 130
    fixtures._competitor(db, pf, product, "provisor:medservice", 170)
    fixtures._activate_all_products_for_generation(db)
    db.flush()

    def generate(number, *, shared_workflow_lock=True):
        bind = db.get_bind()
        queries = 0

        def count_query(*args):
            nonlocal queries
            queries += 1

        started = perf_counter()
        event.listen(bind, "before_cursor_execute", count_query)
        try:
            assert calculate_prices(
                db=db, price_format_code=pf.code, price_list_number=number,
                as_of=date.today(), activation_date=None, user="fixture", force_new_price_list=True,
                lock_lease=PricingWorkflowTransactionLockLease(db) if shared_workflow_lock else None,
            ) == 1
        finally:
            event.remove(bind, "before_cursor_execute", count_query)
        row = db.scalars(select(CalculatedPrice).join(PriceList).where(PriceList.number == number)).one()
        print(f"AVAILABILITY {bind.dialect.name} canonical={global_storage} {number} "
              f"statements={queries} elapsed={perf_counter() - started:.3f}s "
              f"lowest={row.lowest_competitor_price} final={row.final_price}")
        return row

    mark_percentile_preparation_ready_for_catalog(db=db, price_format_ids=[pf.id])
    readiness = percentile_preparation_to_dict(db, pf.id)
    assert readiness["status"] == "stale"
    assert readiness["emitReadiness"]["code"] == "BLOCKED_MISSING_PROVENANCE"
    with pytest.raises(ValueError, match="BLOCKED_MISSING_PROVENANCE"):
        ensure_percentile_ready_for_generation(db, pf)
    report = load_percentile_export_price_cells(
        db=db, price_format_id=pf.id, product_ids=[product.id], selected_source_names={config},
    )
    assert report[product.id][config]["value"] == 120
    with pytest.raises(ValueError, match="BLOCKED_MISSING_PROVENANCE"):
        generate("READINESS-LEGACY", shared_workflow_lock=False)
    assert db.scalar(select(PriceList.id).where(PriceList.number == "READINESS-LEGACY")) is None

    def rebuild():
        return recalculate_competitor_percentiles(
            db=db, price_format_id=storage.id, source_price_list_ids=[emit_source.id], require_assignment=False,
        )

    with monkeypatch.context() as fault:
        def fail_before_proof(*args, **kwargs):
            raise RuntimeError("injected publication failure")

        fault.setattr(emit, "_record_emit_aggregate", fail_before_proof)
        with pytest.raises(RuntimeError, match="injected publication failure"), db.begin_nested():
            rebuild()
    assert db.get(EmitAggregateProvenance, storage.id) is None
    assert db.scalar(select(CompetitorPricePercentile.value).where(
        CompetitorPricePercentile.price_format_id == storage.id,
    ).limit(1)) == 120
    assert rebuild()["raw_price_rows"] == 1
    for number in ("READINESS-GUARDED", "READINESS-REPEATED"):
        current = generate(number)
        assert current.used_percentile and current.lowest_competitor_price == 130
    with db.begin_nested() as mixed_scope:
        fixtures._assign_emit_percentile_config(
            db, pf, source_key="emit:1108", region="Other branch", competitor="Emit", percentile=10,
        )
        fixtures._stored_percentile(
            db, storage, product, source_key="emit:1108", region="Other branch", competitor="Emit",
            percentile=10, value=125,
        )
        with pytest.raises(ValueError, match="emit:1108"):
            generate("READINESS-PARTIAL")
        assert db.scalar(select(PriceList.id).where(PriceList.number == "READINESS-PARTIAL")) is None
        mixed_scope.rollback()
    from backend.app.services import pricing as pricing_service

    with monkeypatch.context() as race:
        original_calculation = pricing_service.calculate_price_for_product

        def change_source_during_generation(*args, **kwargs):
            result = original_calculation(*args, **kwargs)
            offer.distributor_price = 999
            return result

        race.setattr(pricing_service, "calculate_price_for_product", change_source_during_generation)
        with pytest.raises(ValueError, match="BLOCKED_STALE_PROVENANCE"):
            generate("READINESS-RACE")
    assert db.scalar(select(PriceList.id).where(PriceList.number == "READINESS-RACE")) is None
    assert offer.distributor_price == 130
    offer.distributor_price = 140
    db.flush()
    with pytest.raises(ValueError, match="BLOCKED_STALE_PROVENANCE"):
        generate("READINESS-STALE")
    assert db.scalar(select(PriceList.id).where(PriceList.number == "READINESS-STALE")) is None
    assert db.scalars(select(CalculatedPrice).join(PriceList).where(
        PriceList.number == "READINESS-GUARDED",
    )).one().lowest_competitor_price == 130
    with db.begin_nested() as missing_source:
        for row in db.scalars(select(CompetitorPricePercentile).where(
            CompetitorPricePercentile.price_format_id == storage.id,
        )):
            db.delete(row)
        db.flush()
        with pytest.raises(ValueError, match="BLOCKED_MISSING_SOURCE"):
            generate("READINESS-MISSING-SOURCE")
        missing_source.rollback()
    for physical in db.scalars(select(CompetitorPrice).where(CompetitorPrice.product_id == product.id)):
        db.delete(physical)
    db.delete(db.scalars(select(CompetitorPrice).where(
        CompetitorPrice.price_format_id == pf.id, CompetitorPrice.source_name == config,
    )).one())
    pf.competitor_price_mode = "regular"
    db.flush()
    assert percentile_preparation_to_dict(db, pf.id)["emitReadiness"]["code"] == "NOT_REQUIRED"
    empty = generate("READINESS-EMPTY", shared_workflow_lock=False)
    assert not empty.used_percentile and empty.lowest_competitor_price is None
    assert empty.final_price > 0
