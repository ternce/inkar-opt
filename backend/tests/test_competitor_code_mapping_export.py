from __future__ import annotations

import io
import sys
import types

from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from backend.app.models import (
    AppUser,
    Base,
    CompetitorCodeMapping,
    Product,
    ProductExtra,
    ProductSubstituteMatch,
)
from backend.app.services.competitors.mapping_export import (
    MAPPING_EXPORT_HEADERS,
    build_sap_provisor_mapping_export,
)


def _session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return Session(engine)


def _product(
    db: Session,
    *,
    code: str,
    name: str,
    manufacturer: str = "",
    goods_id: int | None = None,
) -> Product:
    product = Product(code=code, name=name, cost=1, provisor_goods_id=goods_id)
    db.add(product)
    db.flush()
    db.add(ProductExtra(product_id=product.id, manufacturer=manufacturer))
    db.flush()
    return product


def _mapping(
    db: Session,
    *,
    product: Product,
    goods_id: int,
    status: str = "mapped",
    platform: str = "provisor",
    name: str = "Provisor product",
    manufacturer: str = "Provisor maker",
) -> CompetitorCodeMapping:
    row = CompetitorCodeMapping(
        platform=platform,
        source_external_key=str(goods_id),
        source_match_key=f"{platform}:{goods_id}",
        source_name=name,
        source_manufacturer=manufacturer,
        our_product_id=product.id,
        our_sku=product.code,
        status=status,
    )
    db.add(row)
    db.flush()
    return row


def _workbook(db: Session):
    return load_workbook(io.BytesIO(build_sap_provisor_mapping_export(db)))


def test_export_has_exact_fields_global_population_and_literal_text_cells():
    db = _session()
    explicit = _product(
        db,
        code="000000000000000001",
        name="=SAP formula",
        manufacturer="+SAP maker",
        goods_id=101,
    )
    _mapping(
        db,
        product=explicit,
        goods_id=101,
        name="=Provisor formula",
        manufacturer="@Provisor maker",
    )
    # An identical relationship is exported once.
    _mapping(db, product=explicit, goods_id=101, name="=Provisor formula", manufacturer="@Provisor maker")
    _mapping(db, product=explicit, goods_id=901, status="review")
    _mapping(db, product=explicit, goods_id=902, status="rejected")
    _mapping(db, product=explicit, goods_id=903, platform="vidman")

    product_only = _product(
        db,
        code="000000000000000002",
        name="Product only",
        manufacturer="",
        goods_id=202,
    )
    db.add(
        ProductSubstituteMatch(
            product_id=product_only.id,
            source_type="provisor",
            source_goods_id=303,
            source_name="Substitute",
            source_manufacturer="Substitute maker",
            status="approved",
        )
    )
    db.commit()

    workbook = _workbook(db)
    worksheet = workbook["Соответствия"]
    assert tuple(cell.value for cell in worksheet[1]) == MAPPING_EXPORT_HEADERS
    assert worksheet.freeze_panes == "A2"
    assert worksheet.auto_filter.ref == "A1:F3"
    assert worksheet.max_column == 6

    rows = list(worksheet.iter_rows(min_row=2))
    assert len(rows) == 2
    assert [cell.value for cell in rows[0]] == [
        "000000000000000001",
        "=SAP formula",
        "+SAP maker",
        "101",
        "=Provisor formula",
        "@Provisor maker",
    ]
    assert [cell.data_type for cell in rows[0]] == ["s"] * 6
    assert [cell.value for cell in rows[1]] == [
        "000000000000000002",
        "Product only",
        None,
        "202",
        None,
        None,
    ]
    assert all(str(value) not in {"303", "901", "902", "903"} for row in rows for value in [cell.value for cell in row])


def test_export_preserves_conflicting_relationships_and_adds_warnings_sheet():
    db = _session()
    first = _product(db, code="000000000000000011", name="First", goods_id=100)
    second = _product(db, code="000000000000000012", name="Second")
    _mapping(db, product=first, goods_id=101, name="One")
    _mapping(db, product=first, goods_id=102, name="Two")
    _mapping(db, product=second, goods_id=101, name="One shared")
    db.commit()

    workbook = _workbook(db)
    worksheet = workbook["Соответствия"]
    pairs = {(row[0].value, row[3].value) for row in worksheet.iter_rows(min_row=2)}
    assert pairs == {
        ("000000000000000011", "100"),
        ("000000000000000011", "101"),
        ("000000000000000011", "102"),
        ("000000000000000012", "101"),
    }

    warnings = workbook["Предупреждения"]
    warning_types = {row[0].value for row in warnings.iter_rows(min_row=2)}
    assert "Несколько Goods ID у SAP" in warning_types
    assert "Goods ID у нескольких SAP" in warning_types
    assert "Расхождение источников" in warning_types


def test_export_is_valid_when_empty_and_exceeds_frontend_page_size():
    empty_db = _session()
    empty_workbook = _workbook(empty_db)
    empty_sheet = empty_workbook["Соответствия"]
    assert empty_sheet.max_row == 1
    assert tuple(cell.value for cell in empty_sheet[1]) == MAPPING_EXPORT_HEADERS
    assert "Предупреждения" not in empty_workbook.sheetnames

    db = _session()
    for index in range(225):
        _product(
            db,
            code=str(index + 1).zfill(18),
            name=f"Product {index + 1}",
            goods_id=10_000 + index,
        )
    db.commit()
    worksheet = _workbook(db)["Соответствия"]
    assert worksheet.max_row == 226
    assert worksheet.cell(row=226, column=4).data_type == "s"


def test_export_endpoint_is_authenticated_read_only_xlsx(monkeypatch):
    # The lightweight local test environment omits two production dependencies
    # used by unrelated auth/upload routes. Minimal import stubs let FastAPI
    # register the real application routes; this test overrides authentication
    # and never exercises password hashing or multipart parsing.
    try:
        import passlib.context  # noqa: F401
    except ModuleNotFoundError:
        passlib_module = types.ModuleType("passlib")
        context_module = types.ModuleType("passlib.context")

        class CryptContext:
            def __init__(self, *_args, **_kwargs):
                pass

            def hash(self, value):
                return value

            def verify(self, value, hashed):
                return value == hashed

        context_module.CryptContext = CryptContext
        monkeypatch.setitem(sys.modules, "passlib", passlib_module)
        monkeypatch.setitem(sys.modules, "passlib.context", context_module)

    try:
        import python_multipart  # noqa: F401
    except ModuleNotFoundError:
        multipart_module = types.ModuleType("python_multipart")
        multipart_module.__version__ = "0.0.20"
        multipart_parser_module = types.ModuleType("python_multipart.multipart")
        multipart_parser_module.parse_options_header = lambda value: {}
        monkeypatch.setitem(sys.modules, "python_multipart", multipart_module)
        monkeypatch.setitem(sys.modules, "python_multipart.multipart", multipart_parser_module)

    from fastapi.testclient import TestClient

    from backend.app import main
    from backend.app.deps import get_current_user

    db = _session()
    _product(db, code="000000000000000777", name="Endpoint", goods_id=777)
    db.commit()

    def override_db():
        yield db

    viewer = AppUser(id=7, username="viewer", role="viewer", is_active=True)
    main.app.dependency_overrides[main.get_db] = override_db
    main.app.dependency_overrides[get_current_user] = lambda: viewer
    try:
        client = TestClient(main.app)
        response = client.get("/api/competitors/code-mappings/export.xlsx")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert "SAP_Provisor_mappings.xlsx" in response.headers["content-disposition"]
        workbook = load_workbook(io.BytesIO(response.content))
        assert workbook["Соответствия"].cell(row=2, column=4).value == "777"
    finally:
        main.app.dependency_overrides.clear()

    def reject_user():
        raise HTTPException(status_code=401, detail="Not authenticated")

    main.app.dependency_overrides[main.get_db] = override_db
    main.app.dependency_overrides[get_current_user] = reject_user
    try:
        client = TestClient(main.app)
        assert client.get("/api/competitors/code-mappings/export.xlsx").status_code == 401
    finally:
        main.app.dependency_overrides.clear()
