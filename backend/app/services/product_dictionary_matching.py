from __future__ import annotations

import re

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import CompetitorCodeMapping, CompetitorPriceListItem, Product, SourceGoodsMatch

from .provisor_identity import row_mapping_key


CATALOG_PREFIX = "provisor:catalog:"
LABELED_DOSE = re.compile(
    r"(?<![\w.])\d+(?:[.,]\d+)?\s*(?:\u043c\u043a\u0433|\u043c\u0433|\u0433|\u043c\u0435|mcg|mg|g|iu|%)"
    r"(?:\s*/\s*(?:\d+(?:[.,]\d+)?\s*)?(?:\u043c\u043b|ml|\u043c\u0433|mg|\u0433|g))?(?!\w)",
    re.IGNORECASE,
)


def dictionary_candidates(db: Session, product_id: int, candidates: list[dict]) -> list[dict]:
    item = CompetitorPriceListItem
    item_ids = [candidate["itemId"] for candidate in candidates if candidate.get("itemId")]
    rows = {
        row.id: (row, key)
        for row, key in db.execute(select(item, row_mapping_key(item)).where(item.id.in_(item_ids)))
    } if item_ids else {}
    for candidate in candidates:
        if candidate.get("candidateSource") == "provisor_api":
            goods_id = candidate.get("goodsId")
            if not isinstance(goods_id, int) or not 0 < goods_id < 2**63 or goods_id == 62413:
                candidate["selectable"] = False
                continue
            key = CATALOG_PREFIX + str(goods_id)
        elif candidate.get("itemId") in rows:
            row, key = rows[candidate["itemId"]]
            candidate["goodsId"] = row.provisor_goods_id
            candidate["packageCount"] = row.parsed_quantity
            dose = LABELED_DOSE.search(candidate.get("sourceName") or "")
            if dose:
                candidate["dose"] = dose.group().strip()
            candidate["mappingConflict"] = (
                row.product_id not in (None, product_id) or row.match_type == "manual_rejected"
            )
        else:
            candidate["selectable"] = False
            continue
        candidate["goodsIdText"] = str(candidate["goodsId"]) if candidate["goodsId"] is not None else None
        candidate["sourceMatchKey"] = key
        candidate["sourceExternalKey"] = None

    keys = [candidate["sourceMatchKey"] for candidate in candidates if candidate.get("sourceMatchKey")]
    mappings = db.scalars(select(CompetitorCodeMapping).where(
        CompetitorCodeMapping.platform == "provisor",
        CompetitorCodeMapping.source_match_key.in_(keys),
        CompetitorCodeMapping.status != "unmapped",
    )).all() if keys else []
    by_key = {}
    for mapping in mappings:
        by_key.setdefault(mapping.source_match_key, []).append(mapping)
    for candidate in candidates:
        existing = by_key.get(candidate.get("sourceMatchKey"), [])
        conflict = len(existing) > 1 or any(
            row.status == "rejected" or row.our_product_id not in (None, product_id) for row in existing
        )
        candidate["mappingConflict"] = bool(candidate.get("mappingConflict") or conflict)
        candidate["alreadyConfirmed"] = not conflict and any(
            row.status == "mapped" and row.our_product_id == product_id for row in existing
        )
    return candidates


def dictionary_mapping_source(db: Session, payload: dict, source: dict, product: Product) -> dict:
    key = str(payload.get("sourceMatchKey") or "")
    item_id = payload.get("itemId") or payload.get("item_id")
    if item_id not in (None, ""):
        item = CompetitorPriceListItem
        result = db.execute(select(item, row_mapping_key(item)).where(
            item.id == int(item_id),
        ).with_for_update().execution_options(populate_existing=True)).one_or_none()
        if result is None or key != result[1]:
            raise HTTPException(status_code=409, detail="Provisor source row changed. Search again.")
        if result[0].product_id not in (None, product.id) or result[0].match_type == "manual_rejected":
            raise HTTPException(status_code=409, detail="Provisor source row is linked to another SKU")
        source = {**source, "source_match_key": key}
    else:
        match = re.fullmatch(r"provisor:catalog:([1-9][0-9]{0,18})", key)
        if not match or int(match[1]) >= 2**63 or int(match[1]) == 62413:
            raise HTTPException(status_code=422, detail="A valid official Provisor Goods ID is required")
    # Numeric external keys are consumed by legacy competitor-wide lookups.
    return {**source, "source_external_key": None}


def check_dictionary_mapping_conflict(db: Session, product: Product, source: dict) -> CompetitorCodeMapping | None:
    key = source["source_match_key"]
    conditions = [CompetitorCodeMapping.source_match_key == key]
    compatible_keys = {key}
    if key.startswith(CATALOG_PREFIX):
        goods_id = int(key.removeprefix(CATALOG_PREFIX))
        primary = db.scalar(select(Product.provisor_goods_id).where(Product.id == product.id))
        if primary not in (None, goods_id) or db.scalar(select(Product.id).where(
            Product.provisor_goods_id == goods_id, Product.id != product.id,
        ).limit(1)) is not None or db.scalar(select(SourceGoodsMatch.id).where(
            SourceGoodsMatch.source_type == "provisor",
            SourceGoodsMatch.match_method == "manual_approved",
            SourceGoodsMatch.goods_id == goods_id,
            SourceGoodsMatch.product_id != product.id,
        ).limit(1)) is not None:
            raise HTTPException(status_code=409, detail="Existing Provisor Goods ID conflicts with this SKU")
        legacy_key = f"provisor:{goods_id}"
        compatible_keys.add(legacy_key)
        conditions.extend((
            CompetitorCodeMapping.source_match_key == legacy_key,
            (CompetitorCodeMapping.our_product_id == product.id)
            & CompetitorCodeMapping.source_match_key.startswith(CATALOG_PREFIX),
        ))
    existing = db.scalars(select(CompetitorCodeMapping).where(
        CompetitorCodeMapping.platform == "provisor",
        or_(*conditions),
    ).with_for_update()).all()
    same_key = [row for row in existing if row.source_match_key == key]
    if len(same_key) > 1 or any(
        row.status == "rejected"
        or row.our_product_id not in (None, product.id)
        or (row.status == "mapped" and row.source_match_key not in compatible_keys)
        for row in existing
    ):
        raise HTTPException(status_code=409, detail="Existing Provisor mapping conflicts with this selection")
    return next((row for row in same_key if row.status == "mapped" and row.our_product_id == product.id), None)
