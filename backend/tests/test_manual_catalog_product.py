from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from io import BytesIO
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.app import deps, main
from backend.app.db import Base
from backend.app.models import (
    AppUser, BranchCost, BranchStock, CalculatedPrice, CompetitorMatchDependencyRevision,
    CompetitorPriceList, CompetitorPriceListItem, ListItem, PriceFormat,
    PriceFormatCompetitorAssignment, PriceList, Product, RegularCompetitorPricePercentile, UniversalList,
)
from backend.app.services.competitor_matching import rebuild_competitor_prices_for_selected
from backend.app.services.references.imports import import_reference_excel
from backend.app.services.products_excel_import import import_products_excel
from backend.app.services.references.sap_balance import SapBalanceItem, SapBalancePayload
from backend.app.services.references.stock_snapshots import import_sap_balance_payload
from backend.app.services.universal_list_import import import_universal_list_excel


@pytest.fixture
def catalog(tmp_path, monkeypatch):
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
    assert client.get("/api/products/search", params={"q": result["sku"]}).json()[0]["productId"] == result["productId"]
    assert f"product_id={result['productId']} sku={result['sku']} user_id=1" in caplog.text
    with sessions() as db:
        old = db.get(Product, old_id)
        new = db.get(Product, result["productId"])
        assert (old.code, old.name, old.cost, old.top_rank, old.provisor_goods_id) == ("123", "Existing", 10, 3, 42)
        assert (new.cost, new.top_rank, new.provisor_goods_id) == (0, None, None)
        assert [(row.product_id, row.stock) for row in db.scalars(select(BranchStock))] == [(old_id, 15)]
        assert [(row.product_id, row.cost) for row in db.scalars(select(BranchCost))] == [(old_id, 20)]


@pytest.mark.parametrize("existing_code", ["000000000000000123", "123", "legacy_src_123"])
def test_duplicate_sku_rejected_without_updating_existing_product(catalog, existing_code):
    client, sessions, _ = catalog
    with sessions.begin() as db:
        db.add(Product(code=existing_code, name="", cost=19))
    response = client.post("/api/products", json={"sku": "123", "name": "Replacement"})
    assert response.status_code == 409, response.text
    with sessions() as db:
        existing = db.scalars(select(Product)).one()
        assert (existing.code, existing.name, existing.cost) == (existing_code, "", 19)


@pytest.mark.parametrize("payload", [
    {"name": "Product"}, {"sku": "123"}, {"sku": "", "name": "Product"},
    {"sku": "123", "name": " "}, {"sku": "ABC123", "name": "Product"},
    {"sku": "1234567890123456789", "name": "Product"},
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

    @event.listens_for(engine, "before_cursor_execute")
    def align_inserts(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO products "):
            concurrent_inserts.wait(timeout=10)

    def create(sku):
        return client.post("/api/products", json={"sku": sku, "name": "Concurrent product"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(create, ["123", "000000000000000123"]))
    assert sorted(response.status_code for response in responses) == [201, 409]
    with sessions() as db:
        assert db.scalars(select(Product.code)).one() == "000000000000000123"


@pytest.mark.parametrize("header", ["Материал", "ID"])
def test_government_register_uses_manually_created_product(catalog, header):
    client, sessions, _ = catalog
    workbook = Workbook()
    workbook.active.append([header, "Цена по госреестру"])
    workbook.active.append([1020842, 150])
    workbook.active.append([1020971, 160])
    workbook.active.append([1020972, 170])
    output = BytesIO()
    workbook.save(output)

    with sessions() as db:
        register = UniversalList(code="GOV", name="Government register", type="memorandum")
        db.add(register)
        db.commit()
        kwargs = dict(db=db, universal_list=register, content=output.getvalue(), filename="register.xlsx")
        assert import_universal_list_excel(**kwargs)["summary"]["not_found"] == 3
        ids = []
        for sku in ["1020842", "1020971", "1020972"]:
            response = client.post("/api/products", json={"sku": sku, "name": f"Fixture {sku}"})
            assert response.status_code == 201, response.text
            ids.append(response.json()["productId"])
        result = import_universal_list_excel(**kwargs)
        assert result["summary"]["not_found"] == 0
        assert db.scalars(select(ListItem.product_id).order_by(ListItem.product_id)).all() == ids


def test_sap_stock_import_reuses_manually_created_product(catalog):
    client, sessions, _ = catalog
    response = client.post("/api/products", json={"sku": "123", "name": "Verified material"})
    assert response.status_code == 201, response.text
    product = response.json()
    payload = SapBalancePayload(
        "1001", date(2026, 10, 21),
        (SapBalanceItem(product["sku"], "1001", "1000", "a", Decimal("2.50"), {"materialText": "SAP material"}),),
        1,
    )
    with sessions() as db:
        job = import_sap_balance_payload(db, branch_id="1", payload=payload, user_name="test", manual_precedence_hours=0)
        assert job.status == "success", job.error
        assert db.scalars(select(Product.name)).one() == "Verified material"
        stock = db.scalars(select(BranchStock)).one()
        assert (stock.product_id, stock.stock) == (product["productId"], Decimal("2.50"))


def test_warehouse_excel_upserts_manually_created_product(catalog):
    client, sessions, _ = catalog
    response = client.post("/api/products", json={"sku": "123", "name": "Manual name"})
    assert response.status_code == 201, response.text
    workbook = Workbook()
    workbook.active.append(["sku", "name", "stock", "manufacturer", "cost"])
    workbook.active.append([123, "Warehouse name", 8, "Manufacturer", 25])
    output = BytesIO()
    workbook.save(output)

    with sessions() as db:
        import_products_excel(db=db, content=output.getvalue())
        product = db.scalars(select(Product)).one()
        assert (product.id, product.name, product.cost) == (response.json()["productId"], "Warehouse name", 25)


@pytest.mark.parametrize("commit_between_lists", [False, True])
def test_registration_advances_revisions_then_stored_offer_rematch_refreshes_regular_percentiles(
    catalog, commit_between_lists,
):
    client, sessions, _ = catalog
    with sessions.begin() as db:
        fmt = PriceFormat(code="FIXTURE", name="Fixture", branch="1")
        existing = Product(code="100", name="Existing")
        db.add_all([fmt, existing])
        db.flush()
        source = CompetitorPriceList(
            price_format_id=fmt.id, source_type="manual", source_key="fixture",
            display_name="Fixture competitor", supplier="Fixture competitor", items_count=1,
        )
        old_list = PriceList(number="historical", price_format_id=fmt.id)
        db.add_all([source, old_list])
        db.flush()
        db.add_all([
            PriceFormatCompetitorAssignment(price_format_id=fmt.id, competitor_price_list_id=source.id, is_active=True),
            CompetitorPriceListItem(
                price_list_id=source.id, name="New material", distributor_goods_name="New material",
                distributor_goods_id="000000000000000123", distributor_price=50,
                match_type="unmatched",
            ),
            CalculatedPrice(price_list_id=old_list.id, product_id=existing.id, cost=10, base_price=12, final_price=15),
        ])
        format_id, old_list_id = fmt.id, old_list.id

    response = client.post("/api/products", json={"sku": "123", "name": "New material"})
    assert response.status_code == 201, response.text
    product_id = response.json()["productId"]
    status_url = "/api/admin/products/by-sku/123/matching-status"
    before = client.get(status_url, params={"price_format_id": format_id})
    assert before.status_code == 200, before.text
    assert before.json()["hasSavedPhysicalObservation"] is False
    assert before.json()["percentileObservationSources"] == []
    with sessions() as db:
        assert dict(db.execute(select(
            CompetitorMatchDependencyRevision.scope_type, CompetitorMatchDependencyRevision.revision,
        )).all()) == {"product_catalog": 1, "provisor_references": 1}
        assert db.scalars(select(CompetitorPriceListItem)).one().product_id is None
        assert db.scalar(select(RegularCompetitorPricePercentile.id)) is None
        if commit_between_lists:
            @event.listens_for(db, "before_commit", once=True)
            def check_intermediate_publication(session):
                assert set(session.scalars(select(RegularCompetitorPricePercentile.product_id))) == {product_id}

        rebuild_competitor_prices_for_selected(db=db, price_format_id=format_id, commit_between_lists=commit_between_lists)
        assert db.scalars(select(CompetitorPriceListItem)).one().product_id == product_id
        assert set(db.scalars(select(RegularCompetitorPricePercentile.product_id))) == {product_id}
        assert [(p.price_list_id, p.final_price) for p in db.scalars(select(CalculatedPrice))] == [(old_list_id, 15)]
        assert db.scalars(select(PriceList.id)).one() == old_list_id
        db.commit()
    after = client.get(status_url, params={"price_format_id": format_id})
    assert after.status_code == 200, after.text
    assert after.json()["hasSavedPhysicalObservation"] is True


def test_branch_cost_import_reuses_manually_created_product(catalog):
    client, sessions, _ = catalog
    response = client.post("/api/products", json={"sku": "123", "name": "Material"})
    assert response.status_code == 201
    workbook = Workbook()
    workbook.active.append(["sku", "cost"])
    workbook.active.append([123, 25])
    output = BytesIO()
    workbook.save(output)
    with sessions() as db:
        job = import_reference_excel(
            db=db, data_type="cost", branch_ids=["1"], content=output.getvalue(),
            filename="cost.xlsx", user_name="test",
        )
        assert job.status == "success", job.error
        row = db.scalars(select(BranchCost)).one()
        assert (row.product_id, row.cost) == (response.json()["productId"], 25)
