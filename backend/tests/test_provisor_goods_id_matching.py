import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.app.db import Base
from backend.app.models import (
    BranchStock,
    CompetitorPrice,
    CompetitorPriceList,
    CompetitorPriceListItem,
    PriceFormat,
    PriceFormatCompetitorAssignment,
    Product,
    ProductExtra,
    RegularCompetitorPricePercentile,
    ProductSubstituteMatch,
    SourceGoodsMatch,
)
from backend.app.services.competitor_matching import (
    PROVISOR_REFERENCE_FILIAL_ID,
    PROVISOR_REFERENCE_FILIAL_IDS,
    _sync_provisor_reference_mapping_from_items,
    _upsert_source_goods_match,
    rebuild_competitor_prices_for_selected,
    rematch_price_list_items,
    rematch_price_list_items_by_product,
)

PROVISOR_REFERENCE_FILIAL_ID_133 = 133


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _price_format(db):
    pf = PriceFormat(code="TEST_01", name="Test")
    db.add(pf)
    db.flush()
    return pf


def _product(db, *, code="SKU128", name="Reference Product"):
    product = Product(code=code, name=name, cost=1)
    db.add(product)
    db.flush()
    return product


@pytest.mark.parametrize("rematch", [rematch_price_list_items, rematch_price_list_items_by_product])
@pytest.mark.parametrize(("offer_name", "current_name", "current_manufacturer"), [
    ("Furacilin 20 mg tablets N100", "Furacilin 20 mg tablets N10", "LEK"),
    ("Furacilin 20 mg tablets N100", "Furacilin 10 mg tablets N100", "LEK"),
    ("Furacilin 2% solution 10 ml", "Furacilin 1% solution 10 ml", "LEK"),
    ("Furacilin 20 mg tablets N100", "Furacilin 20 mg capsules N100", "LEK"),
    ("Furacilin 20 mg tablets N100", "Furacilin 20 mg tablets N100", "SANDOZ"),
])
def test_saved_97_percent_automatic_match_is_rejected_after_identity_change(
    rematch, offer_name, current_name, current_manufacturer,
):
    with _session() as db:
        pf = _price_format(db)
        product = _product(db, code="1003879", name=offer_name)
        source = _price_list(db, pf, source_key=159, filial_id=159)
        offer = _item(
            db, source, distributor_goods_id="SUP-10", goods_id=13029,
            filial_id=159, name=product.name,
        )
        db.add(SourceGoodsMatch(
            price_format_id=pf.id, source_type="provisor",
            distributor_goods_id="SUP-10", goods_id=13029, product_id=product.id,
            match_method="fuzzy_name_manufacturer", similarity_score=97,
        ))
        db.flush()
        offer.raw_manufacturer = "LEK"
        offer.product_id = product.id
        offer.match_type = "fuzzy_name_manufacturer"
        offer.match_score = 97
        product.name = current_name
        db.add(ProductExtra(product_id=product.id, manufacturer=current_manufacturer))
        db.flush()

        result = rematch(db=db, price_list=source)
        db.refresh(offer)

        assert offer.product_id is None
        assert offer.match_score is None
        assert result["matched"] == 0


@pytest.mark.parametrize("rematch", [rematch_price_list_items, rematch_price_list_items_by_product])
@pytest.mark.parametrize("manual", [False, True])
def test_refresh_uses_fresh_fuzzy_score_and_preserves_manual_approval(rematch, manual):
    with _session() as db:
        pf = _price_format(db)
        product = _product(db, name="Furacilin 20 mg tablets N100")
        db.add(ProductExtra(product_id=product.id, manufacturer="LEK"))
        source = _price_list(db, pf, source_key=159, filial_id=159)
        offer = _item(db, source, distributor_goods_id="SUP-10", goods_id=13029,
                      filial_id=159, name=product.name)
        offer.raw_manufacturer = "LEK"
        db.add(SourceGoodsMatch(
            price_format_id=pf.id, source_type="provisor",
            distributor_goods_id="SUP-10", goods_id=13029, product_id=product.id,
            match_method="manual_approved" if manual else "fuzzy_name_manufacturer",
            similarity_score=100 if manual else 97,
        ))
        db.flush()

        rematch(db=db, price_list=source)
        db.refresh(offer)

        assert offer.product_id == product.id
        assert offer.match_type == ("provisor_goods_id" if manual else "fuzzy_name_manufacturer")
        assert offer.match_score == 100


@pytest.mark.parametrize("rematch", [rematch_price_list_items, rematch_price_list_items_by_product])
def test_manual_rejection_blocks_matching_owned_goods(rematch):
    with _session() as db:
        pf = _price_format(db)
        product = _product(db, name="Furacilin 20 mg tablets N100")
        product.provisor_goods_id = 13029
        source = _price_list(db, pf, source_key=159, filial_id=159)
        offer = _item(db, source, distributor_goods_id="SUP-10", goods_id=13029,
                      filial_id=159, name=product.name)
        offer.match_type = "manual_rejected"
        db.flush()

        rematch(db=db, price_list=source)
        db.refresh(offer)

        assert offer.product_id is None
        assert offer.match_type == "manual_rejected"
        assert offer.match_score is None


@pytest.mark.parametrize("change", ["package", "manufacturer"])
def test_regular_percentiles_drop_stale_provisor_price(change):
    from backend.app.services.competitor_percentiles import recalculate_regular_competitor_percentiles

    with _session() as db:
        pf = _price_format(db)
        product = _product(db, name="Furacilin 20 mg tablets N100")
        extra = ProductExtra(product_id=product.id, manufacturer="LEK")
        db.add(extra)
        source = _price_list(db, pf, source_key=159, filial_id=159)
        offer = _item(db, source, distributor_goods_id="SUP-10", goods_id=13029,
                      filial_id=159, name=product.name)
        offer.product_id = product.id
        offer.match_type = "fuzzy_name_manufacturer"
        offer.match_score = 97
        offer.raw_manufacturer = "LEK"
        db.add(PriceFormatCompetitorAssignment(price_format_id=pf.id, competitor_price_list_id=source.id))
        db.flush()

        physical_price = select(CompetitorPrice.id).where(CompetitorPrice.product_id == product.id)
        rebuild_competitor_prices_for_selected(db=db, price_format_id=pf.id, allow_matching_cache=False)
        assert db.scalar(physical_price) is not None
        db.refresh(offer)

        recalculate_regular_competitor_percentiles(db=db)
        assert db.scalar(select(RegularCompetitorPricePercentile.id)) is not None

        if change == "package":
            product.name = "Furacilin 20 mg tablets N10"
        else:
            extra.manufacturer = "SANDOZ"
        db.flush()
        recalculate_regular_competitor_percentiles(db=db)

        assert db.scalar(select(RegularCompetitorPricePercentile.id)) is None
        assert offer.product_id == product.id

        rebuild_competitor_prices_for_selected(db=db, price_format_id=pf.id, allow_matching_cache=False)
        assert db.scalar(physical_price) is None


def _price_list(db, pf, *, source_key, filial_id=None):
    row = CompetitorPriceList(
        price_format_id=pf.id,
        source_type="provisor",
        source_key=f"account-1:{source_key}",
        display_name=f"Provisor {source_key}",
        branch_id=str(filial_id or source_key),
        account_id="account-1",
    )
    db.add(row)
    db.flush()
    return row


def test_emit_rematch_keeps_all_prices_for_same_goods_id():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="163571", name="Emit Product")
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
    for price in [8688.26, 8989.73, 9358.46]:
        db.add(
            CompetitorPriceListItem(
                price_list_id=price_list.id,
                provisor_goods_id=163571,
                filial_id=1106,
                name="Emit Product",
                distributor_goods_name="Emit Product",
                distributor_price=price,
            )
        )
    db.flush()

    rematch_price_list_items_by_product(db=db, price_list=price_list)

    rows = (
        db.execute(
            select(CompetitorPriceListItem)
            .where(CompetitorPriceListItem.price_list_id == price_list.id)
            .order_by(CompetitorPriceListItem.id.asc())
        )
        .scalars()
        .all()
    )
    assert [float(row.distributor_price) for row in rows] == [8688.26, 8989.73, 9358.46]
    assert {row.product_id for row in rows} == {product.id}
    assert {row.matched_sku for row in rows} == {"000000000000163571"}


def _item(db, price_list, *, distributor_goods_id, goods_id=None, filial_id=None, name="Supplier Product"):
    item = CompetitorPriceListItem(
        price_list_id=price_list.id,
        provisor_goods_id=goods_id,
        filial_id=filial_id,
        name=name,
        distributor_goods_name=name,
        distributor_goods_id=distributor_goods_id,
        distributor_price=10,
        stock=1,
        raw_name=name,
        raw_manufacturer="",
        match_type="unmatched",
    )
    db.add(item)
    db.flush()
    return item


def test_reference_filial_sync_saves_goods_id_mapping():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="SKU128")
    price_list = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(
        db,
        price_list,
        distributor_goods_id="SKU128",
        goods_id=9876543210,
        filial_id=PROVISOR_REFERENCE_FILIAL_ID,
    )

    stats = _sync_provisor_reference_mapping_from_items(db, account_id="account-1")
    db.flush()

    db.refresh(product)
    assert stats["mapped_products"] == 1
    assert stats["matched_via_128"] == 1
    assert stats["updated_total"] == 1
    assert product.provisor_goods_id == 9876543210
    assert db.execute(select(SourceGoodsMatch)).scalars().all() == []


def test_reference_filial_sync_uses_133_fallback():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="ASTANA-SKU")
    assert PROVISOR_REFERENCE_FILIAL_ID_133 in PROVISOR_REFERENCE_FILIAL_IDS
    price_list = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID_133, filial_id=PROVISOR_REFERENCE_FILIAL_ID_133)
    _item(
        db,
        price_list,
        distributor_goods_id="ASTANA-SKU",
        goods_id=9876543210,
        filial_id=PROVISOR_REFERENCE_FILIAL_ID_133,
    )

    stats = _sync_provisor_reference_mapping_from_items(db, account_id="account-1")
    db.flush()

    db.refresh(product)
    assert product.provisor_goods_id == 9876543210
    assert stats["matched_via_133"] == 1
    assert stats["updatedViaSourceGoodsMatch"] == 0


def test_reference_filial_sync_both_same_goods_id_updates_product():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="SHARED-SKU")
    almaty = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    astana = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID_133, filial_id=PROVISOR_REFERENCE_FILIAL_ID_133)
    _item(db, almaty, distributor_goods_id="SHARED-SKU", goods_id=123456, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(db, astana, distributor_goods_id="SHARED-SKU", goods_id=123456, filial_id=PROVISOR_REFERENCE_FILIAL_ID_133)

    stats = _sync_provisor_reference_mapping_from_items(db, account_id="account-1")
    db.flush()

    db.refresh(product)
    assert product.provisor_goods_id == 123456
    assert stats["matched_via_both_same"] == 1
    assert stats["conflict_128_133"] == 0


def test_reference_filial_sync_conflicting_128_133_skips_product():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="CONFLICT-SKU")
    almaty = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    astana = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID_133, filial_id=PROVISOR_REFERENCE_FILIAL_ID_133)
    _item(db, almaty, distributor_goods_id="CONFLICT-SKU", goods_id=111, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(db, astana, distributor_goods_id="CONFLICT-SKU", goods_id=222, filial_id=PROVISOR_REFERENCE_FILIAL_ID_133)

    stats = _sync_provisor_reference_mapping_from_items(db, account_id="account-1")
    db.flush()

    db.refresh(product)
    assert product.provisor_goods_id is None
    assert stats["conflict_128_133"] == 1
    assert stats["updated_total"] == 0


def test_reference_filial_sync_uses_batch_lookup_without_per_product_selects():
    db = _session()
    pf = _price_format(db)
    products = [_product(db, code=f"BATCH-{idx}") for idx in range(3)]
    price_list = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    for idx in range(3):
        _item(
            db,
            price_list,
            distributor_goods_id=f"BATCH-{idx}",
            goods_id=9000 + idx,
            filial_id=PROVISOR_REFERENCE_FILIAL_ID,
        )

    statements: list[str] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().lower().startswith("select"):
            statements.append(statement)

    event.listen(db.bind, "before_cursor_execute", before_cursor_execute)
    try:
        stats = _sync_provisor_reference_mapping_from_items(db, account_id="account-1")
    finally:
        event.remove(db.bind, "before_cursor_execute", before_cursor_execute)
    db.flush()

    for product in products:
        db.refresh(product)
    assert [product.provisor_goods_id for product in products] == [9000, 9001, 9002]
    assert stats["updated_total"] == 3
    assert len(statements) == 4  # Source, product, and two batched ownership reads.


def test_reference_filial_sync_skips_ambiguous_branch_stock_lookup():
    db = _session()
    pf = _price_format(db)
    first = _product(db, code="FIRST-SKU")
    second = _product(db, code="SECOND-SKU")
    db.add_all(
        [
            BranchStock(branch_id="A", product_id=first.id, sku="REF-DIST-SKU", stock=1),
            BranchStock(branch_id="B", product_id=second.id, sku="REF-DIST-SKU", stock=1),
        ]
    )
    price_list = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(
        db,
        price_list,
        distributor_goods_id="REF-DIST-SKU",
        goods_id=555001,
        filial_id=PROVISOR_REFERENCE_FILIAL_ID,
    )

    stats = _sync_provisor_reference_mapping_from_items(db, account_id="account-1")
    db.flush()

    db.refresh(first)
    db.refresh(second)
    assert first.provisor_goods_id is None
    assert second.provisor_goods_id is None
    assert stats["ambiguousMatch"] == 0
    assert stats["skipped_product_not_found"] == 2
    assert stats["updatedViaBranchStock"] == 0


def test_reference_filial_sync_does_not_overwrite_existing_goods_id():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="REF-DIST-SKU")
    product.provisor_goods_id = 111001
    price_list = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(
        db,
        price_list,
        distributor_goods_id="REF-DIST-SKU",
        goods_id=222002,
        filial_id=PROVISOR_REFERENCE_FILIAL_ID,
    )

    stats = _sync_provisor_reference_mapping_from_items(db, account_id="account-1")
    db.flush()

    db.refresh(product)
    assert product.provisor_goods_id == 111001
    assert stats["existing_goods_id_conflict"] == 1
    assert stats["updated_total"] == 0


def test_non_reference_filial_matches_by_goods_id_without_fuzzy():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="SKU128", name="Reference Product")
    reference = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(
        db,
        reference,
        distributor_goods_id="SKU128",
        goods_id=555001,
        filial_id=PROVISOR_REFERENCE_FILIAL_ID,
    )
    target = _price_list(db, pf, source_key=159, filial_id=159)
    target_item = _item(
        db,
        target,
        distributor_goods_id="OTHER-FILIAL-SKU",
        goods_id=555001,
        filial_id=159,
        name="Different supplier spelling",
    )

    stats = rematch_price_list_items(db=db, price_list=target)

    db.refresh(target_item)
    assert target_item.product_id == product.id
    assert target_item.match_type == "provisor_goods_id"
    assert stats["matchedByGoodsId"] == 1
    assert stats["matchedByFuzzy"] == 0


def test_product_rebuild_matches_non_reference_filial_by_goods_id():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="SKU128", name="Reference Product")
    reference = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(
        db,
        reference,
        distributor_goods_id="SKU128",
        goods_id=777001,
        filial_id=PROVISOR_REFERENCE_FILIAL_ID,
    )
    target = _price_list(db, pf, source_key=1106, filial_id=1106)
    target_item = _item(
        db,
        target,
        distributor_goods_id="DIFFERENT-SKU-1106",
        goods_id=777001,
        filial_id=1106,
        name="Different branch product spelling",
    )

    stats = rematch_price_list_items_by_product(db=db, price_list=target)

    db.refresh(target_item)
    assert target_item.product_id == product.id
    assert target_item.match_type == "provisor_goods_id"
    assert stats["matchedByFuzzy"] == 0
    assert stats["matchedByGoodsId"] >= 1


def test_reference_sync_respects_existing_manual_goods_id_approval():
    db = _session()
    pf = _price_format(db)
    auto_product = _product(db, code="AUTO-SKU", name="Auto Product")
    manual_product = _product(db, code="MANUAL-SKU", name="Manual Product")
    reference = _price_list(db, pf, source_key=PROVISOR_REFERENCE_FILIAL_ID, filial_id=PROVISOR_REFERENCE_FILIAL_ID)
    _item(
        db,
        reference,
        distributor_goods_id="AUTO-SKU",
        goods_id=888001,
        filial_id=PROVISOR_REFERENCE_FILIAL_ID,
    )
    db.add(
        SourceGoodsMatch(
            price_format_id=pf.id,
            source_type="provisor",
            distributor_goods_id="MANUAL-SKU",
            goods_id=888001,
            product_id=manual_product.id,
            similarity_score=100,
            match_method="manual_approved",
        )
    )
    target = _price_list(db, pf, source_key=159, filial_id=159)
    target_item = _item(
        db,
        target,
        distributor_goods_id="BRANCH-SKU-159",
        goods_id=888001,
        filial_id=159,
        name="Manual override item",
    )

    rematch_price_list_items_by_product(db=db, price_list=target)

    db.refresh(auto_product)
    db.refresh(target_item)
    assert auto_product.provisor_goods_id is None
    assert target_item.product_id == manual_product.id
    assert target_item.match_type == "provisor_goods_id"


def test_non_reference_filial_does_not_match_by_distributor_goods_id_only():
    db = _session()
    pf = _price_format(db)
    _product(db, code="SKU128", name="Reference Product")
    target = _price_list(db, pf, source_key=1106, filial_id=1106)
    target_item = _item(
        db,
        target,
        distributor_goods_id="SKU128",
        goods_id=None,
        filial_id=1106,
        name="Completely unrelated item",
    )

    stats = rematch_price_list_items(db=db, price_list=target)

    db.refresh(target_item)
    assert target_item.product_id is None
    assert target_item.match_type == "unmatched"
    assert stats["matchedBySku"] == 0


def test_manual_substitute_matches_only_when_primary_goods_price_missing():
    db = _session()
    pf = _price_format(db)
    product = _product(db, code="SKU128", name="Reference Product")
    product.provisor_goods_id = 111001
    db.add(
        ProductSubstituteMatch(
            product_id=product.id,
            source_type="provisor",
            source_goods_id=222002,
            source_distributor_goods_id="SUB-SKU",
            source_name="Substitute Product",
            source_manufacturer="Other Manufacturer",
            status="approved",
        )
    )
    target = _price_list(db, pf, source_key=159, filial_id=159)
    target_item = _item(
        db,
        target,
        distributor_goods_id="SUB-SKU",
        goods_id=222002,
        filial_id=159,
        name="Substitute Product",
    )
    db.flush()

    stats = rematch_price_list_items_by_product(db=db, price_list=target)

    db.refresh(target_item)
    assert target_item.product_id == product.id
    assert target_item.match_type == "provisor_manual_substitute"
    assert stats["matchedByManualSubstitute"] == 1

    primary_item = _item(
        db,
        target,
        distributor_goods_id="PRIMARY-SKU",
        goods_id=111001,
        filial_id=159,
        name="Primary Product",
    )

    rematch_price_list_items_by_product(db=db, price_list=target)

    db.refresh(primary_item)
    db.refresh(target_item)
    assert primary_item.product_id == product.id
    assert primary_item.match_type == "provisor_goods_id"
    assert target_item.product_id is None

def test_global_source_goods_match_allows_null_price_format_id():
    db = _session()

    product = _product(
        db,
        code="GLOBAL120360",
        name="МаксиГриппин для детей",
    )

    _upsert_source_goods_match(
        db=db,
        match_cache={},
        price_format_id=None,
        source_type="provisor",
        distributor_goods_id="0",
        goods_id=120360,
        distributor_goods_name="МаксиГриппин для детей",
        distributor_producer="NATUR PRODUKT",
        product_id=product.id,
        similarity_score=100.0,
        match_method="provisor_goods_id",
    )

    db.flush()

    row = (
        db.execute(
            select(SourceGoodsMatch)
            .where(SourceGoodsMatch.price_format_id.is_(None))
            .where(SourceGoodsMatch.source_type == "provisor")
            .where(SourceGoodsMatch.goods_id == 120360)
        )
        .scalars()
        .one()
    )

    assert row.price_format_id is None
    assert row.goods_id == 120360
    assert row.product_id == product.id
    assert row.distributor_goods_id == "0"
    assert row.match_method == "provisor_goods_id"


def _write_provisor_match(db, pf_id, product_id, goods_id, distributor_id, *, cache=None):
    _upsert_source_goods_match(
        db=db,
        match_cache=cache,
        price_format_id=pf_id,
        source_type="provisor",
        distributor_goods_id=distributor_id,
        goods_id=goods_id,
        distributor_goods_name="Current Name",
        distributor_producer="Current Producer",
        product_id=product_id,
        similarity_score=100,
        match_method="provisor_goods_id",
    )


def test_source_goods_match_updates_legacy_id_when_target_absent():
    db = _session()
    pf = _price_format(db)
    product = _product(db)
    legacy = SourceGoodsMatch(
        price_format_id=pf.id, source_type="provisor", distributor_goods_id="00000000579",
        goods_id=24843, product_id=product.id, match_method="provisor_goods_id",
    )
    db.add(legacy)
    db.flush()

    _write_provisor_match(db, pf.id, product.id, 24843, "100000000000001689", cache={"goods:24843": legacy})
    db.flush()

    assert legacy.distributor_goods_id == "100000000000001689"
    assert db.execute(select(SourceGoodsMatch)).scalars().all() == [legacy]


def test_source_goods_match_preserves_existing_canonical_and_legacy_rows():
    db = _session()
    pf = _price_format(db)
    product = Product(id=7, code="SKU-7", name="Product 7", cost=1)
    db.add(product)
    db.flush()
    legacy = SourceGoodsMatch(
        id=4, price_format_id=pf.id, source_type="provisor", distributor_goods_id="00000000579",
        goods_id=24843, product_id=7, match_method="provisor_goods_id",
    )
    canonical = SourceGoodsMatch(
        id=10885, price_format_id=pf.id, source_type="provisor", distributor_goods_id="100000000000001689",
        goods_id=24843, product_id=7, match_method="provisor_goods_id",
    )
    db.add_all([legacy, canonical])
    db.flush()
    cache = {"goods:24843": legacy, "00000000579": legacy, "100000000000001689": canonical}

    _write_provisor_match(db, pf.id, 7, 24843, "100000000000001689", cache=cache)
    db.flush()

    assert legacy.distributor_goods_id == "00000000579"
    assert canonical.distributor_goods_id == "100000000000001689"
    assert cache["goods:24843"] is canonical
    assert db.execute(select(SourceGoodsMatch)).scalars().all() == [legacy, canonical]

    _write_provisor_match(db, pf.id, 7, 24843, "100000000000001689", cache=cache)
    db.flush()
    assert legacy.distributor_goods_id == "00000000579"
    assert len(db.execute(select(SourceGoodsMatch)).scalars().all()) == 2


def test_provisor_product_rematch_preserves_legacy_and_canonical_source_matches():
    db = _session()
    pf = _price_format(db)
    product = Product(id=7, code="SKU-7", name="Product 7", cost=1, provisor_goods_id=24843)
    db.add(product)
    price_list = _price_list(db, pf, source_key=1106, filial_id=1106)
    item = _item(
        db, price_list, distributor_goods_id="100000000000001689", goods_id=24843,
        filial_id=1106, name="Product 7",
    )
    legacy = SourceGoodsMatch(
        id=4, price_format_id=pf.id, source_type="provisor", distributor_goods_id="00000000579",
        goods_id=24843, product_id=7, match_method="provisor_goods_id",
    )
    canonical = SourceGoodsMatch(
        id=10885, price_format_id=pf.id, source_type="provisor", distributor_goods_id="100000000000001689",
        goods_id=24843, product_id=7, match_method="provisor_goods_id",
    )
    db.add_all([legacy, canonical])
    db.flush()

    rematch_price_list_items_by_product(db=db, price_list=price_list)
    db.flush()
    rematch_price_list_items_by_product(db=db, price_list=price_list)
    db.flush()

    db.refresh(item)
    assert item.product_id == product.id
    assert legacy.distributor_goods_id == "00000000579"
    assert canonical.distributor_goods_id == "100000000000001689"
    assert len(db.execute(select(SourceGoodsMatch)).scalars().all()) == 2


def test_source_goods_match_logs_conflicting_product_without_overwrite(caplog):
    db = _session()
    pf = _price_format(db)
    first = _product(db, code="FIRST")
    other = _product(db, code="OTHER")
    legacy = SourceGoodsMatch(
        price_format_id=pf.id, source_type="provisor", distributor_goods_id="OLD",
        goods_id=24843, product_id=first.id,
    )
    target = SourceGoodsMatch(
        price_format_id=pf.id, source_type="provisor", distributor_goods_id="NEW",
        goods_id=24843, product_id=other.id,
    )
    db.add_all([legacy, target])
    db.flush()

    _write_provisor_match(db, pf.id, first.id, 24843, "NEW", cache={"goods:24843": legacy})
    db.flush()

    assert legacy.distributor_goods_id == "OLD"
    assert target.product_id == other.id
    assert target.distributor_goods_id == "NEW"
    assert "[SOURCE_GOODS_MATCH_CONFLICT]" in caplog.text


def test_source_goods_match_target_in_other_price_format_is_untouched():
    db = _session()
    pf = _price_format(db)
    other_pf = PriceFormat(code="OTHER", name="Other")
    db.add(other_pf)
    product = _product(db)
    db.flush()
    legacy = SourceGoodsMatch(price_format_id=pf.id, source_type="provisor", distributor_goods_id="OLD", goods_id=24843, product_id=product.id)
    other = SourceGoodsMatch(price_format_id=other_pf.id, source_type="provisor", distributor_goods_id="NEW", goods_id=24843, product_id=product.id)
    db.add_all([legacy, other])
    db.flush()

    _write_provisor_match(db, pf.id, product.id, 24843, "NEW", cache={"goods:24843": legacy})
    db.flush()

    assert legacy.distributor_goods_id == "NEW"
    assert other.distributor_goods_id == "NEW"
    assert other.price_format_id == other_pf.id


def test_source_goods_match_target_in_other_source_is_untouched():
    db = _session()
    pf = _price_format(db)
    product = _product(db)
    legacy = SourceGoodsMatch(price_format_id=pf.id, source_type="provisor", distributor_goods_id="OLD", goods_id=24843, product_id=product.id)
    other = SourceGoodsMatch(price_format_id=pf.id, source_type="vidman", distributor_goods_id="NEW", goods_id=24843, product_id=product.id)
    db.add_all([legacy, other])
    db.flush()

    _write_provisor_match(db, pf.id, product.id, 24843, "NEW", cache={"goods:24843": legacy})
    db.flush()

    assert legacy.distributor_goods_id == "NEW"
    assert other.distributor_goods_id == "NEW"
    assert other.source_type == "vidman"
