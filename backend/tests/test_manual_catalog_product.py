import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.app import deps, main
from backend.tests.test_matching_cache_foundation_postgres import pg_engine
from backend.app.db import Base
from backend.app.models import (
    AppUser, BranchCost, BranchStock, CompetitorCodeMapping, CompetitorPriceList, CompetitorPriceListItem, Product,
    ProductExtra,
)
from backend.app.services import provisor_candidate_search
from backend.app.services.competitors.code_mappings import apply_manual_mappings_to_items
from backend.app.services.provisor_goods import ProvisorGoodsCandidate, ProvisorGoodsError, ProvisorGoodsRequestError
from backend.app.services.provisor_identity import row_mapping_key_for_item


@pytest.fixture
def catalog(tmp_path, monkeypatch, request):
    postgres = os.getenv("TEST_POSTGRES_URL")
    if postgres:
        engine = request.getfixturevalue("pg_engine")
        with engine.begin() as connection:
            schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
            tables = ", ".join(
                f'{connection.dialect.identifier_preparer.quote_schema(schema)}.{table}'
                for table in ("products", "competitor_price_lists", "competitor_code_mappings")
            )
            connection.exec_driver_sql(f"TRUNCATE {tables} RESTART IDENTITY CASCADE")
    else:
        engine = create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite3'}")
        Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)

    def db_override():
        with sessions() as db:
            yield db

    monkeypatch.setitem(main.app.dependency_overrides, deps.get_db, db_override)
    monkeypatch.setitem(
        main.app.dependency_overrides, deps.get_current_user,
        lambda: AppUser(id=1, role="admin"),
    )
    try:
        yield TestClient(main.app), sessions, engine
    finally:
        if not postgres:
            engine.dispose()


def test_create_preserves_catalog_stock_and_cost(catalog, caplog):
    client, sessions, _ = catalog
    with sessions.begin() as db:
        old = Product(code="123", name="Existing", cost=10, top_rank=3, provisor_goods_id=42)
        db.add(old)
        db.flush()
        db.add(BranchStock(branch_id="1", product_id=old.id, sku=old.code, stock=15))
        db.add(BranchCost(branch_id="1", product_id=old.id, sku=old.code, cost=20))
        old_id = old.id

    with caplog.at_level("INFO", logger=main.logger.name):
        response = client.post("/api/products", json={"sku": " 456 ", "name": " Новый товар "})
    assert response.status_code == 201, response.text
    result = response.json()
    assert result == {"productId": result["productId"], "sku": "000000000000000456", "name": "Новый товар"}
    assert client.get("/api/products/search", params={"q": result["sku"]}).json() == [{**result, "manufacturer": ""}]
    assert f"product_id={result['productId']} sku={result['sku']} user_id=1" in caplog.text
    with sessions() as db:
        old = db.get(Product, old_id)
        new = db.get(Product, result["productId"])
        assert (old.code, old.name, old.cost, old.top_rank, old.provisor_goods_id) == ("123", "Existing", 10, 3, 42)
        assert (new.cost, new.top_rank, new.provisor_goods_id) == (0, None, None)
        assert db.get(ProductExtra, new.id) is None
        assert [(row.product_id, row.stock) for row in db.scalars(select(BranchStock))] == [(old_id, 15)]
        assert [(row.product_id, row.cost) for row in db.scalars(select(BranchCost))] == [(old_id, 20)]


@pytest.mark.parametrize(("submitted", "stored"), [("  Maker Ltd  ", "Maker Ltd"), (" \t ", "")])
def test_create_manufacturer_is_persisted_and_searchable(catalog, submitted, stored):
    client, sessions, _ = catalog
    response = client.post("/api/products", json={"sku": "456", "name": "Product", "manufacturer": submitted})
    assert response.status_code == 201, response.text
    product = response.json()
    if stored:
        assert product["manufacturer"] == stored
    else:
        assert "manufacturer" not in product
    with sessions() as db:
        extra = db.get(ProductExtra, product["productId"])
        if stored:
            assert extra.manufacturer == stored
        else:
            assert extra is None
    assert client.get("/api/products/search", params={"q": product["sku"]}).json() == [
        {**product, "manufacturer": stored},
    ]


@pytest.mark.parametrize("existing_code", ["000000000000000123", "123", "legacy_src_123"])
def test_duplicate_sku_rejected_without_updating_existing_product(catalog, existing_code):
    client, sessions, _ = catalog
    with sessions.begin() as db:
        existing = Product(code=existing_code, name="", cost=19)
        db.add(existing)
        db.flush()
        db.add(ProductExtra(product_id=existing.id, manufacturer="Existing maker", stock=7))
    response = client.post("/api/products", json={"sku": "123", "name": "Replacement", "manufacturer": "Other maker"})
    assert response.status_code == 409, response.text
    with sessions() as db:
        existing = db.scalars(select(Product)).one()
        assert (existing.code, existing.name, existing.cost) == (existing_code, "", 19)
        extra = db.scalars(select(ProductExtra)).one()
        assert (extra.product_id, extra.manufacturer, extra.stock) == (existing.id, "Existing maker", 7)


@pytest.mark.parametrize("payload", [
    {"name": "Product"}, {"sku": "123"}, {"sku": "", "name": "Product"},
    {"sku": "123", "name": " "}, {"sku": "ABC123", "name": "Product"},
    {"sku": "1234567890123456789", "name": "Product"},
    {"sku": "123", "name": "Product", "manufacturer": "Invalid\x00maker"},
])
def test_invalid_product(catalog, payload):
    client, sessions, _ = catalog
    assert client.post("/api/products", json=payload).status_code == 422
    with sessions() as db:
        assert db.scalar(select(Product.id)) is None


@pytest.mark.parametrize("role", ["viewer", "pricing_manager", "pricing_lead", None])
def test_unauthorized_creation(catalog, monkeypatch, role):
    client, sessions, _ = catalog
    if role is None:
        monkeypatch.delitem(main.app.dependency_overrides, deps.get_current_user)
        monkeypatch.setattr(deps, "is_production_environment", lambda: True)
    else:
        monkeypatch.setitem(main.app.dependency_overrides, deps.get_current_user, lambda: AppUser(role=role))
    response = client.post("/api/products", json={"sku": "123", "name": "Product"})
    assert response.status_code == (401 if role is None else 403)
    with sessions() as db:
        assert db.scalar(select(Product.id)) is None


def test_concurrent_creation_enforces_database_sku_uniqueness(catalog):
    client, sessions, engine = catalog
    concurrent_inserts = Barrier(2)

    def align_inserts(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO products "):
            concurrent_inserts.wait(timeout=10)

    def create(sku):
        return client.post("/api/products", json={"sku": sku, "name": "Concurrent product"})

    event.listen(engine, "before_cursor_execute", align_inserts)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(create, ["123", "000000000000000123"]))
    finally:
        event.remove(engine, "before_cursor_execute", align_inserts)
    assert sorted(response.status_code for response in responses) == [201, 409]
    with sessions() as db:
        assert db.scalars(select(Product.code)).one() == "000000000000000123"


CANDIDATES = "/api/competitors/code-mappings/product-catalog/{}/candidates"
MAPPINGS = "/api/competitors/code-mappings"


def candidates_for(client, product_id):
    return client.get(CANDIDATES.format(product_id), params={"platform": "provisor", "dictionary": True})


def confirm(client, product_id, candidate):
    return client.post(MAPPINGS, json={
        "dictionaryMatch": True, "platform": "provisor", "status": "mapped",
        "ourProductId": product_id, "sourceMatchKey": candidate["sourceMatchKey"],
        "itemId": candidate.get("itemId"), "sourceName": candidate.get("sourceName"),
    })


def test_official_candidate_confirmation_and_conflict(catalog, monkeypatch):
    client, sessions, _ = catalog
    with sessions.begin() as db:
        existing = Product(code="100", name="Aspirin", cost=20)
        db.add(existing)
        db.flush()
        existing_id = existing.id
    new = client.post("/api/products", json={"sku": "200", "name": "Aspirin"}).json()

    class GoodsClient:
        async def search_goods(self, **query):
            assert query.get("full_name")
            return [ProvisorGoodsCandidate(
                goods_id=912, name="Aspirin", brand="", dose="", dosage_form="", package_count=None,
                producer="", corporation="", country="", inn="", atc="", full_name="Aspirin", barcodes=(),
            )]

    monkeypatch.setattr(provisor_candidate_search, "configured_provisor_goods_client", GoodsClient)
    response = candidates_for(client, existing_id)
    assert response.status_code == 200, response.text
    candidate, = response.json()
    assert candidate["candidateSource"] == "provisor_api"
    assert candidate["goodsId"] == 912
    assert candidate["dose"] == "" and candidate["packageCount"] is None
    assert candidate["confidence"] is not None
    with sessions() as db:
        assert db.scalar(select(CompetitorCodeMapping.id)) is None

    saved = confirm(client, existing_id, candidate)
    assert saved.status_code == 200, saved.text
    assert saved.json()["touchedItems"] == 0
    retry = confirm(client, existing_id, candidate)
    assert retry.json()["id"] == saved.json()["id"]
    assert candidates_for(client, existing_id).json()[0]["alreadyConfirmed"]
    assert candidates_for(client, new["productId"]).json()[0]["mappingConflict"]
    assert confirm(client, new["productId"], candidate).status_code == 409
    assert confirm(client, existing_id, {"sourceMatchKey": "provisor:catalog:913"}).status_code == 409
    with sessions() as db:
        mapping = db.scalars(select(CompetitorCodeMapping)).one()
        assert (mapping.our_product_id, mapping.our_sku, mapping.status) == (existing_id, "100", "mapped")
        assert db.get(Product, existing_id).provisor_goods_id is None


def test_fallback_keeps_identical_goods_ids_scoped_to_selected_price_list(catalog, monkeypatch):
    client, sessions, _ = catalog
    product_id = client.post("/api/products", json={"sku": "200", "name": "Aspirin"}).json()["productId"]
    with sessions.begin() as db:
        ids = []
        for distributor in ("supplier-a", "supplier-b"):
            price_list = CompetitorPriceList(source_type="provisor", source_key=distributor, display_name=distributor)
            db.add(price_list)
            db.flush()
            item = CompetitorPriceListItem(
                price_list_id=price_list.id, name="Aspirin", distributor_goods_id="444", provisor_goods_id=912,
                distributor_price=10,
            )
            db.add(item)
            db.flush()
            ids.append(item.id)

    async def unavailable(**kwargs):
        raise ProvisorGoodsError("upstream unavailable")

    monkeypatch.setattr(main, "official_product_candidates", unavailable)
    response = candidates_for(client, product_id)
    assert response.status_code == 200, response.text
    candidates = {row["itemId"]: row for row in response.json()}
    assert set(candidates) == set(ids)
    assert len({row["sourceMatchKey"] for row in candidates.values()}) == 2
    assert all(row["candidateSource"] == "local_fallback" and row["goodsId"] == 912 for row in candidates.values())
    assert all(row["packageCount"] is None and row.get("dose") is None for row in candidates.values())
    saved = confirm(client, product_id, candidates[ids[0]])
    assert saved.status_code == 200, saved.text
    assert saved.json()["touchedItems"] == 1
    with sessions() as db:
        chosen, other = [db.get(CompetitorPriceListItem, item_id) for item_id in ids]
        assert (chosen.product_id, chosen.matched_sku) == (product_id, "000000000000000200")
        assert other.product_id is None
        assert db.get(Product, product_id).provisor_goods_id is None
        mapping = db.scalars(select(CompetitorCodeMapping)).one()
        assert mapping.source_match_key == candidates[ids[0]]["sourceMatchKey"]
        assert mapping.source_external_key is None
        chosen.product_id = None
        price_list = db.get(CompetitorPriceList, chosen.price_list_id)
        applied = apply_manual_mappings_to_items(db=db, price_list=price_list, items=[chosen])
        assert applied["itemIds"] == {chosen.id}
        assert chosen.product_id == product_id
        assert chosen.match_key == mapping.source_match_key

    with sessions.begin() as db:
        db.get(CompetitorPriceListItem, ids[1]).raw_name = "Changed upstream"
    assert confirm(client, product_id, candidates[ids[1]]).status_code == 409

    with sessions.begin() as db:
        db.add(Product(code="201", name="Existing owner", provisor_goods_id=912))

    with sessions() as db:
        refreshed = {**candidates[ids[1]], "sourceMatchKey": row_mapping_key_for_item(db.get(CompetitorPriceListItem, ids[1]))}
    rejected = confirm(client, product_id, refreshed)
    assert rejected.status_code == 422
    assert "belongs to another SAP product" in rejected.json()["detail"]
    with sessions() as db:
        chosen = db.get(CompetitorPriceListItem, ids[0])
        chosen.product_id = None
        price_list = db.get(CompetitorPriceList, chosen.price_list_id)
        applied = apply_manual_mappings_to_items(db=db, price_list=price_list, items=[chosen])
        assert not applied["itemIds"]


def test_candidate_search_failure_leaves_created_product_available(catalog, monkeypatch):
    client, sessions, _ = catalog

    async def rejected(**kwargs):
        raise ProvisorGoodsRequestError("upstream rejected search")

    monkeypatch.setattr(main, "official_product_candidates", rejected)
    result = client.post("/api/products", json={"sku": "303", "name": "Product"})
    assert result.status_code == 201
    product = result.json()
    assert candidates_for(client, product["productId"]).status_code == 502
    found = client.get("/api/products/search", params={"q": product["sku"]}).json()[0]
    assert {key: found[key] for key in product} == product
    with sessions() as db:
        assert db.scalar(select(CompetitorCodeMapping.id)) is None


@pytest.mark.parametrize("role", ["viewer", "pricing_manager", None])
def test_dictionary_matching_requires_admin(catalog, monkeypatch, role):
    client, sessions, _ = catalog
    product_id = client.post("/api/products", json={"sku": "303", "name": "Product"}).json()["productId"]
    if role is None:
        monkeypatch.delitem(main.app.dependency_overrides, deps.get_current_user)
        monkeypatch.setattr(deps, "is_production_environment", lambda: True)
    else:
        monkeypatch.setitem(main.app.dependency_overrides, deps.get_current_user, lambda: AppUser(role=role))
    expected = 401 if role is None else 403
    assert candidates_for(client, product_id).status_code == expected
    assert confirm(client, product_id, {"sourceMatchKey": "provisor:catalog:1"}).status_code == expected
    with sessions() as db:
        assert db.scalar(select(CompetitorCodeMapping.id)) is None


def test_concurrent_official_confirmation_cannot_claim_the_same_goods_twice(catalog):
    client, sessions, _ = catalog
    ids = [
        client.post("/api/products", json={"sku": sku, "name": "Aspirin"}).json()["productId"]
        for sku in ("319", "320")
    ]
    ready = Barrier(2)

    def claim(product_id):
        ready.wait(timeout=10)
        return confirm(client, product_id, {"sourceMatchKey": "provisor:catalog:99"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(claim, ids))
    assert sorted(response.status_code for response in responses) == [200, 409]
    with sessions() as db:
        mapping = db.scalars(select(CompetitorCodeMapping)).one()
        assert mapping.our_product_id in ids
