from __future__ import annotations

import io
from collections import defaultdict
from dataclasses import dataclass

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import CompetitorCodeMapping, Product, ProductExtra
from .code_mappings import provisor_goods_id_from_mapping_keys


MAPPING_EXPORT_HEADERS = (
    "Код SAP",
    "Наименование SAP",
    "Производитель SAP",
    "Код Фармцентра",
    "Наименование Фармцентра",
    "Производитель Фармцентра",
)

WARNING_HEADERS = ("Тип", "Код SAP", "Код Фармцентра", "Описание")


@dataclass
class _Relationship:
    product_id: int
    sap_code: str
    sap_name: str
    sap_manufacturer: str
    goods_id: int
    provisor_name: str = ""
    provisor_manufacturer: str = ""


def _text(value: object) -> str:
    return str(value or "")


def _text_cell(ws, value: object, *, header: bool = False) -> WriteOnlyCell:
    cell = WriteOnlyCell(ws, value=_text(value))
    # Explicit string typing prevents values beginning with =, +, -, or @ from
    # becoming executable spreadsheet formulas.
    cell.data_type = "s"
    cell.alignment = Alignment(vertical="top", wrap_text=header)
    if header:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(fill_type="solid", fgColor="1F4E78")
    return cell


def _append_text_row(ws, values: tuple[object, ...] | list[object], *, header: bool = False) -> None:
    ws.append([_text_cell(ws, value, header=header) for value in values])


def _configure_sheet(ws, widths: tuple[int, ...]) -> None:
    ws.freeze_panes = "A2"
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + index)].width = width


def build_sap_provisor_mapping_export(db: Session) -> bytes:
    """Build the global confirmed SAP-to-Provisor relationship workbook.

    The export deliberately does not reference stock, branch, price-format, or
    competitor-list assignment tables.
    """

    relationships: dict[tuple[int, int], _Relationship] = {}
    explicit_goods_by_product: dict[int, set[int]] = defaultdict(set)
    duplicate_metadata: dict[tuple[int, int], set[tuple[str, str]]] = defaultdict(set)
    warnings: list[tuple[str, str, str, str]] = []

    explicit_stmt = (
        select(CompetitorCodeMapping, Product, ProductExtra)
        .join(Product, Product.id == CompetitorCodeMapping.our_product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .where(
            CompetitorCodeMapping.platform == "provisor",
            CompetitorCodeMapping.status == "mapped",
        )
        .order_by(CompetitorCodeMapping.id.desc())
        .execution_options(yield_per=500)
    )
    for mapping, product, extra in db.execute(explicit_stmt):
        goods_id = provisor_goods_id_from_mapping_keys(
            source_external_key=mapping.source_external_key,
            source_match_key_value=mapping.source_match_key,
        )
        if goods_id is None:
            warnings.append(
                (
                    "Некорректный Goods ID",
                    _text(product.code),
                    _text(mapping.source_external_key),
                    f"Подтверждённое сопоставление #{mapping.id} не содержит однозначный канонический goodsId.",
                )
            )
            continue

        product_id = int(product.id)
        key = (product_id, int(goods_id))
        explicit_goods_by_product[product_id].add(int(goods_id))
        metadata = (_text(mapping.source_name), _text(mapping.source_manufacturer))
        duplicate_metadata[key].add(metadata)
        if key not in relationships:
            relationships[key] = _Relationship(
                product_id=product_id,
                sap_code=_text(product.code),
                sap_name=_text(product.name),
                sap_manufacturer=_text(extra.manufacturer if extra else ""),
                goods_id=int(goods_id),
                provisor_name=metadata[0],
                provisor_manufacturer=metadata[1],
            )
        else:
            current = relationships[key]
            if not current.provisor_name and metadata[0]:
                current.provisor_name = metadata[0]
            if not current.provisor_manufacturer and metadata[1]:
                current.provisor_manufacturer = metadata[1]

    primary_goods_by_product: dict[int, int] = {}
    primary_stmt = (
        select(Product, ProductExtra)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .where(Product.provisor_goods_id.is_not(None))
        .order_by(Product.id.asc())
        .execution_options(yield_per=500)
    )
    for product, extra in db.execute(primary_stmt):
        product_id = int(product.id)
        goods_id = int(product.provisor_goods_id)
        primary_goods_by_product[product_id] = goods_id
        relationships.setdefault(
            (product_id, goods_id),
            _Relationship(
                product_id=product_id,
                sap_code=_text(product.code),
                sap_name=_text(product.name),
                sap_manufacturer=_text(extra.manufacturer if extra else ""),
                goods_id=goods_id,
            ),
        )

    for key, metadata_values in duplicate_metadata.items():
        meaningful = {value for value in metadata_values if value != ("", "")}
        if len(meaningful) > 1:
            relation = relationships[key]
            warnings.append(
                (
                    "Разные метаданные",
                    relation.sap_code,
                    str(relation.goods_id),
                    "Дубликаты подтверждённого отношения содержат разные наименования или производителей Provisor.",
                )
            )

    goods_by_product: dict[int, set[int]] = defaultdict(set)
    products_by_goods: dict[int, list[_Relationship]] = defaultdict(list)
    sample_by_product: dict[int, _Relationship] = {}
    for relation in relationships.values():
        goods_by_product[relation.product_id].add(relation.goods_id)
        products_by_goods[relation.goods_id].append(relation)
        sample_by_product.setdefault(relation.product_id, relation)

    for product_id, goods_ids in goods_by_product.items():
        if len(goods_ids) > 1:
            relation = sample_by_product[product_id]
            warnings.append(
                (
                    "Несколько Goods ID у SAP",
                    relation.sap_code,
                    ", ".join(str(value) for value in sorted(goods_ids)),
                    "Для одного товара SAP подтверждено несколько канонических Provisor goodsId; все отношения сохранены.",
                )
            )

    for goods_id, rows in products_by_goods.items():
        product_ids = {row.product_id for row in rows}
        if len(product_ids) > 1:
            warnings.append(
                (
                    "Goods ID у нескольких SAP",
                    ", ".join(sorted({row.sap_code for row in rows})),
                    str(goods_id),
                    "Один канонический Provisor goodsId подтверждён для нескольких товаров SAP; все отношения сохранены.",
                )
            )

    for product_id, primary_goods_id in primary_goods_by_product.items():
        explicit_goods_ids = explicit_goods_by_product.get(product_id, set())
        if explicit_goods_ids and explicit_goods_ids != {primary_goods_id}:
            relation = relationships[(product_id, primary_goods_id)]
            warnings.append(
                (
                    "Расхождение источников",
                    relation.sap_code,
                    f"primary={primary_goods_id}; explicit={','.join(str(value) for value in sorted(explicit_goods_ids))}",
                    "Product.provisor_goods_id расходится с явным подтверждённым сопоставлением; все отношения сохранены.",
                )
            )

    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet("Соответствия")
    _configure_sheet(worksheet, (22, 55, 35, 22, 55, 35))
    _append_text_row(worksheet, MAPPING_EXPORT_HEADERS, header=True)

    ordered_relationships = sorted(
        relationships.values(),
        key=lambda row: (row.sap_code.casefold(), row.goods_id, row.product_id),
    )
    for relation in ordered_relationships:
        _append_text_row(
            worksheet,
            (
                relation.sap_code,
                relation.sap_name,
                relation.sap_manufacturer,
                str(relation.goods_id),
                relation.provisor_name,
                relation.provisor_manufacturer,
            ),
        )
    worksheet.auto_filter.ref = f"A1:F{max(1, len(ordered_relationships) + 1)}"

    if warnings:
        warning_sheet = workbook.create_sheet("Предупреждения")
        _configure_sheet(warning_sheet, (30, 28, 38, 90))
        _append_text_row(warning_sheet, WARNING_HEADERS, header=True)
        for warning in sorted(set(warnings)):
            _append_text_row(warning_sheet, warning)
        warning_sheet.auto_filter.ref = f"A1:D{len(set(warnings)) + 1}"

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()
