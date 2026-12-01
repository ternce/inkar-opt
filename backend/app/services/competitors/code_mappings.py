from __future__ import annotations

import logging
import re
import time
import json
from datetime import datetime
from decimal import Decimal

from sqlalchemy import String, and_, case, cast, desc, exists, func, literal, or_, select, update
from sqlalchemy.orm import Session

from ..pricing_workflow.locks import acquire_transaction_write_locks

from ...models import (
    CompetitorCodeMapping,
    CompetitorPriceList,
    CompetitorPriceListItem,
    BranchStock,
    CalculatedPrice,
    PriceList,
    PriceFormat,
    Product,
    ProductExtra,
    ManualMatchingAssignment,
    ReferenceUpdateStatus,
    StockSnapshot,
)
from ..competitor_assignments import get_assigned_competitor_price_lists
from ..competitor_read_models import matched_positive_item_filter
from ..provisor_goods import ProvisorGoodsCandidate
from ..product_dictionary_matching import CATALOG_PREFIX
from ..references.types import canonical_branch_id
from ...timezone import now_kz_naive

from ..provisor_identity import (
    ROW_PREFIX, UNKNOWN_GOODS_IDS, identifying_goods_id, identity_in, row_mapping_key, row_mapping_key_for_item,
)
logger = logging.getLogger(__name__)

SUPPORTED_PLATFORMS = {"provisor", "vidman"}
PRODUCT_CATALOG_CANDIDATE_LIMIT = 5
MANUAL_SUGGESTION_MIN_SCORE = 55.0
MANUAL_CANDIDATE_POOL_LIMIT = 250
MANUAL_CANDIDATE_LIMIT = 10
PRODUCT_CATALOG_SOURCE_QUERY_LIMIT = 250
LEGACY_CATALOG_ITEM_PAGE_LIMIT = 1000


def current_positive_stock_condition(product_id_column):
    """True when the materialized current stock snapshot has positive stock."""
    return exists(
        select(1).select_from(BranchStock).where(
            BranchStock.product_id == product_id_column,
            BranchStock.stock > 0,
        )
    )


def current_positive_stock_by_product_subquery(
    *,
    branch_id: str = "",
    all_branches: bool = True,
    active_snapshot_only: bool = False,
    include_legacy_stock: bool = True,
):
    """Aggregate current positive stock once for catalog ordering and display."""
    stmt = (
        select(
            BranchStock.product_id.label("product_id"),
            func.count(func.distinct(BranchStock.branch_id)).label("stock_region_count"),
            func.sum(BranchStock.stock).label("current_stock_qty"),
        )
        .where(BranchStock.stock > 0)
    )
    if not all_branches:
        if not branch_id:
            raise ValueError("branch_id is required for branch-specific stock scope")
        stmt = stmt.where(BranchStock.branch_id == canonical_branch_id(branch_id))
    if active_snapshot_only:
        stmt = stmt.join(
            ReferenceUpdateStatus,
            and_(
                ReferenceUpdateStatus.branch_id == BranchStock.branch_id,
                ReferenceUpdateStatus.data_type == "stock",
            ),
            isouter=True,
        )
        active_row = and_(
            ReferenceUpdateStatus.active_stock_snapshot_id.is_not(None),
            BranchStock.snapshot_id == ReferenceUpdateStatus.active_stock_snapshot_id,
        )
        legacy_row = and_(
            ReferenceUpdateStatus.active_stock_snapshot_id.is_(None),
            BranchStock.snapshot_id.is_(None),
        )
        stmt = stmt.where(or_(active_row, legacy_row) if include_legacy_stock else active_row)
    return stmt.group_by(BranchStock.product_id).subquery("current_positive_stock")


STRUCTURED_MANUAL_FIELDS = (
    "dosage",
    "dosage_volume",
    "strength_signature",
    "concentration",
    "percent_strength",
    "iu_dosage",
    "volume",
    "weight",
    "quantity",
    "form",
    "dimensions",
    "critical_tokens",
)


def _same_manual_value(left: object, right: object) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) < 0.001
    return left == right


def _manual_suggestion_score(
    *,
    product_name: str,
    product_manufacturer: str,
    candidate_name: str,
    candidate_manufacturer: str,
) -> tuple[float, dict] | None:
    """Broader scoring used only by the manual Matching Table workflow."""
    # Local import avoids a module cycle: the automatic matcher imports this
    # module to apply approved mappings.  No automatic matcher rule is changed.
    from ..competitor_matching import _base_name_similarity, parse_drug_structure

    product = parse_drug_structure(product_name)
    candidate = parse_drug_structure(candidate_name)
    product_base = product.base_name or normalize_mapping_text(product_name)
    candidate_base = candidate.base_name or normalize_mapping_text(candidate_name)
    if not product_base or not candidate_base:
        return None
    if product_base.split(" ", 1)[0] != candidate_base.split(" ", 1)[0]:
        return None

    name_score = _base_name_similarity(product_base, candidate_base)
    if name_score < 68:
        return None

    strength_fields = (
        "dosage",
        "dosage_volume",
        "concentration",
        "percent_strength",
        "iu_dosage",
        "strength_signature",
        "volume",
        "weight",
    )
    strength_matches = 0
    missing_candidate_strength = False
    for field in strength_fields:
        left = getattr(product, field, None)
        right = getattr(candidate, field, None)
        if left is not None and right is not None:
            if not _same_manual_value(left, right):
                return None
            strength_matches += 1
        elif left is not None and right is None:
            missing_candidate_strength = True

    score = name_score * 0.60
    if strength_matches:
        score += 18
    elif missing_candidate_strength:
        score -= 6

    quantity_match = None
    if product.quantity is not None and candidate.quantity is not None:
        quantity_match = product.quantity == candidate.quantity
        score += 8 if quantity_match else -8

    product_forms = set(product.forms or ((product.form,) if product.form else ()))
    candidate_forms = set(candidate.forms or ((candidate.form,) if candidate.form else ()))
    form_match = None
    if product_forms and candidate_forms:
        form_match = not product_forms.isdisjoint(candidate_forms)
        score += 6 if form_match else -6

    manufacturer_score = 0.0
    if product_manufacturer and candidate_manufacturer:
        manufacturer_score = _base_name_similarity(product_manufacturer, candidate_manufacturer)
        score += manufacturer_score * 0.08

    score = round(max(0.0, min(100.0, score)), 2)
    if score < MANUAL_SUGGESTION_MIN_SCORE:
        return None
    return score, {
        "nameScore": round(name_score, 2),
        "dosageMatch": bool(strength_matches),
        "quantityMatch": quantity_match,
        "formMatch": form_match,
        "manufacturerScore": round(manufacturer_score, 2),
    }


def _manual_characteristic_values(structure) -> dict:
    return {
        "baseName": structure.base_name,
        "dosage": structure.dosage,
        "dosageVolume": structure.dosage_volume,
        "strengthSignature": list(structure.strength_signature or ()),
        "concentration": structure.concentration,
        "percentStrength": structure.percent_strength,
        "iuDosage": structure.iu_dosage,
        "volume": structure.volume,
        "weight": structure.weight,
        "quantity": structure.quantity,
        "form": structure.form,
        "forms": list(structure.forms or ()),
        "dimensions": list(structure.dimensions or ()),
        "criticalTokens": list(structure.critical_tokens or ()),
    }


def _manual_field_value(structure, field: str):
    if field == "form":
        return set(structure.forms or ((structure.form,) if structure.form else ()))
    return getattr(structure, field, None)


def _manual_values_match(left: object, right: object) -> bool:
    if isinstance(left, set) or isinstance(right, set):
        left_set = set(left or ())
        right_set = set(right or ())
        return bool(left_set and right_set and not left_set.isdisjoint(right_set))
    if isinstance(left, tuple) or isinstance(right, tuple):
        return tuple(left or ()) == tuple(right or ())
    return _same_manual_value(left, right)


def _manual_structured_match(source_structure, product_structure) -> tuple[bool, str | None, int]:
    matched = 0
    for field in STRUCTURED_MANUAL_FIELDS:
        source_value = _manual_field_value(source_structure, field)
        product_value = _manual_field_value(product_structure, field)
        source_has = bool(source_value) if field == "form" else source_value is not None
        product_has = bool(product_value) if field == "form" else product_value is not None
        if source_has and not product_has:
            return False, f"missing_internal_{field}", matched
        if source_has and product_has:
            if not _manual_values_match(source_value, product_value):
                return False, f"{field}_conflict", matched
            matched += 1
    return True, None, matched


def _manual_structural_evidence(source_structure, product_structure) -> dict:
    matched_fields: list[str] = []
    missing_on_source: list[str] = []
    missing_on_product: list[str] = []
    conflicts: list[str] = []
    for field in STRUCTURED_MANUAL_FIELDS:
        source_value = _manual_field_value(source_structure, field)
        product_value = _manual_field_value(product_structure, field)
        source_has = bool(source_value) if field == "form" else source_value is not None
        product_has = bool(product_value) if field == "form" else product_value is not None
        if source_has and product_has:
            if _manual_values_match(source_value, product_value):
                matched_fields.append(field)
            else:
                conflicts.append(field)
        elif source_has:
            if field in {"volume", "weight", "dimensions", "critical_tokens"}:
                conflicts.append(field)
            else:
                missing_on_product.append(field)
        elif product_has:
            missing_on_source.append(field)
    return {
        "matchedFields": matched_fields,
        "missingOnSource": missing_on_source,
        "missingOnInternal": missing_on_product,
        "conflicts": conflicts,
    }


def _manual_candidate_level(
    *,
    source_name: str,
    source_manufacturer: str,
    product_name: str,
    product_manufacturer: str,
) -> tuple[str, bool, float, dict] | None:
    from ..competitor_matching import _base_name_similarity, _manufacturer_match, normalize_manufacturer_text, parse_drug_structure

    source_structure = parse_drug_structure(source_name)
    product_structure = parse_drug_structure(product_name)
    source_base = source_structure.base_name or normalize_mapping_text(source_name)
    product_base = product_structure.base_name or normalize_mapping_text(product_name)
    name_score = _base_name_similarity(source_base, product_base)
    if name_score < 72:
        return None

    structural = _manual_structural_evidence(source_structure, product_structure)
    conflicts = set(structural["conflicts"])
    if conflicts:
        return None
    matched_fields = len(structural["matchedFields"])

    source_manufacturer_norm = normalize_manufacturer_text(source_manufacturer)
    product_manufacturer_norm = normalize_manufacturer_text(product_manufacturer)
    manufacturers_match = bool(
        source_manufacturer_norm
        and product_manufacturer_norm
        and _manufacturer_match(source_manufacturer_norm, product_manufacturer_norm)
    )
    manufacturer_mismatch = bool(source_manufacturer_norm and product_manufacturer_norm and not manufacturers_match)
    manufacturer_missing = not source_manufacturer_norm or not product_manufacturer_norm

    missing_count = len(structural["missingOnSource"]) + len(structural["missingOnInternal"])

    if name_score >= 97 and matched_fields >= 2 and manufacturers_match and missing_count == 0:
        match_level = "exact"
        confidence = 100.0
    elif name_score >= 94 and matched_fields >= 2 and missing_count == 0:
        match_level = "characteristics"
        confidence = 94.0
    elif name_score >= 85 and matched_fields >= 1:
        match_level = "medium"
        confidence = 84.0
    else:
        match_level = "fuzzy"
        confidence = 68.0 + max(0.0, min(10.0, (name_score - 72) / 2))

    if manufacturers_match and match_level != "exact":
        confidence += 3.0
    elif manufacturer_mismatch:
        confidence -= 2.0
    elif manufacturer_missing:
        confidence -= 4.0

    confidence -= min(8.0, missing_count * 1.5)
    confidence = round(max(55.0, min(100.0, confidence)), 2)

    return match_level, manufacturer_mismatch, confidence, {
        "nameScore": round(name_score, 2),
        "dosageMatch": any(field in structural["matchedFields"] for field in ("dosage", "dosage_volume", "concentration", "percent_strength", "strength_signature", "iu_dosage")),
        "quantityMatch": "quantity" in structural["matchedFields"],
        "formMatch": "form" in structural["matchedFields"] or None,
        "matchedFields": matched_fields,
        "sharedFields": structural["matchedFields"],
        "missingOnSource": structural["missingOnSource"],
        "missingOnInternal": structural["missingOnInternal"],
        "conflicts": structural["conflicts"],
        "rejectReason": None,
        "sourceCharacteristics": _manual_characteristic_values(source_structure),
        "internalCharacteristics": _manual_characteristic_values(product_structure),
        "sourceManufacturerNormalized": source_manufacturer_norm,
        "internalManufacturerNormalized": product_manufacturer_norm,
        "manufacturerMissing": manufacturer_missing,
    }


def _manual_candidates_for_source(db: Session, source: dict, limit: int = MANUAL_CANDIDATE_LIMIT) -> list[dict]:
    from ..competitor_matching import parse_drug_structure

    source_name = str(source.get("sourceName") or "")
    source_structure = parse_drug_structure(source_name)
    source_base = source_structure.base_name or normalize_mapping_text(source_name)
    source_tokens = [token for token in source_base.split() if len(token) >= 3 and not token.isdigit()]
    source_tokens.extend(token for token in str(source_name).split() if len(token) >= 3 and not token.isdigit())
    source_tokens.extend(token for token in normalize_mapping_text(source_name).split() if len(token) >= 3 and not token.isdigit())
    source_tokens = list(dict.fromkeys(source_tokens))
    if not source_tokens:
        return []

    name_filter = None
    for token in source_tokens[:3]:
        condition = Product.name.ilike(f"%{token}%")
        name_filter = condition if name_filter is None else name_filter | condition
    product_rows = (
        db.execute(
            select(Product, ProductExtra)
            .join(ProductExtra, ProductExtra.product_id == Product.id, isouter=True)
            .where(name_filter)
            .order_by(Product.code.asc())
            .limit(MANUAL_CANDIDATE_POOL_LIMIT)
        )
        .all()
    )

    candidate_by_product: dict[int, dict] = {}
    for product, extra in product_rows:
        product_manufacturer = (extra.manufacturer if extra else "") or ""
        level = _manual_candidate_level(
            source_name=source_name,
            source_manufacturer=str(source.get("sourceManufacturer") or ""),
            product_name=product.name,
            product_manufacturer=product_manufacturer,
        )
        if level is None:
            continue
        match_level, manufacturer_mismatch, confidence, details = level
        product_id = int(product.id)
        candidate_by_product[product_id] = {
            **source,
            "ourProductId": product_id,
            "productId": product_id,
            "ourSku": product.code,
            "ourName": product.name,
            "ourManufacturer": product_manufacturer,
            "confidence": confidence,
            "matchType": f"manual_{match_level}_suggestion",
            "matchLevel": match_level,
            "manufacturerMismatch": manufacturer_mismatch,
            "sourceManufacturer": str(source.get("sourceManufacturer") or ""),
            "internalManufacturer": product_manufacturer,
            "manualSuggestion": details,
        }

    level_rank = {"exact": 0, "characteristics": 1}
    return sorted(
        candidate_by_product.values(),
        key=lambda item: (
            level_rank.get(str(item.get("matchLevel") or ""), 9),
            -float(item.get("confidence") or 0),
            str(item.get("ourSku") or ""),
            int(item.get("ourProductId") or 0),
        ),
    )[: max(1, min(int(limit or MANUAL_CANDIDATE_LIMIT), MANUAL_CANDIDATE_LIMIT))]


def normalize_mapping_text(value: object) -> str:
    text = str(value or "").strip().casefold()
    text = text.replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def platform_from_value(value: object) -> str:
    platform = str(value or "").strip().lower()
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError("platform must be provisor or vidman")
    return platform


def source_external_key_for_item(platform: str, item: CompetitorPriceListItem) -> str | None:
    if platform == "provisor":
        if identifying_goods_id(item.provisor_goods_id, item.name) is not None:
            return str(item.provisor_goods_id)
        return None
    return str(item.distributor_goods_id or "").strip() or None


def source_match_key(
    *,
    platform: str,
    source_external_key: object = None,
    source_name: object = None,
    source_manufacturer: object = None,
) -> str:
    platform = platform_from_value(platform)
    external = str(source_external_key or "").strip()
    if platform == "provisor" and external:
        return f"provisor:{external}"
    name_norm = normalize_mapping_text(source_name)
    manufacturer_norm = normalize_mapping_text(source_manufacturer)
    if external:
        return f"{platform}:{external}"
    return f"{platform}:name:{name_norm}|manufacturer:{manufacturer_norm}"


def provisor_goods_id_from_mapping_keys(
    *,
    source_external_key: object = None,
    source_match_key_value: object = None,
) -> int | None:
    external = str(source_external_key or "").strip()
    match_key = str(source_match_key_value or "").strip()
    goods_id: int | None = None
    if external.isdigit():
        goods_id = int(external)
    match = re.fullmatch(r"provisor:(\d+)", match_key)
    if match:
        match_goods_id = int(match.group(1))
        if goods_id is not None and goods_id != match_goods_id:
            return None
        goods_id = match_goods_id
    return identifying_goods_id(goods_id)


def source_match_key_for_item(platform: str, item: CompetitorPriceListItem) -> str:
    if platform == "provisor" and identifying_goods_id(item.provisor_goods_id, item.name) is None:
        return row_mapping_key_for_item(item)
    external = source_external_key_for_item(platform, item)
    name = item.raw_name or item.name or item.distributor_goods_name
    manufacturer = item.raw_manufacturer or ""
    return source_match_key(
        platform=platform,
        source_external_key=external,
        source_name=name,
        source_manufacturer=manufacturer,
    )


def mapping_source_payload(platform: str, item: CompetitorPriceListItem) -> dict:
    name = item.raw_name or item.name or item.distributor_goods_name or ""
    manufacturer = item.raw_manufacturer or ""
    external = source_external_key_for_item(platform, item)
    return {
        "source_external_key": external,
        "source_match_key": source_match_key_for_item(platform, item),
        "source_name": name,
        "source_manufacturer": manufacturer,
        "source_dosage_form": item.parsed_form or "",
        "source_normalized_name": item.normalized_name or normalize_mapping_text(name),
    }


def _product_payload(product: Product | None, extra: ProductExtra | None = None) -> dict:
    return {
        "ourProductId": int(product.id) if product else None,
        "ourSku": product.code if product else "",
        "ourName": product.name if product else "",
        "ourManufacturer": (extra.manufacturer if extra else "") or "",
    }


def mapping_to_dict(row: CompetitorCodeMapping, product: Product | None = None, extra: ProductExtra | None = None) -> dict:
    return {
        "id": row.id,
        "platform": row.platform,
        "sourceExternalKey": row.source_external_key,
        "sourceMatchKey": row.source_match_key,
        "sourceName": row.source_name,
        "sourceManufacturer": row.source_manufacturer,
        "sourceDosageForm": row.source_dosage_form,
        "sourceNormalizedName": row.source_normalized_name,
        "status": row.status,
        "confidence": float(row.confidence) if row.confidence is not None else None,
        "createdAt": row.created_at.isoformat() if row.created_at else "",
        "updatedAt": row.updated_at.isoformat() if row.updated_at else "",
        "approvedAt": row.approved_at.isoformat() if row.approved_at else "",
        "createdBy": row.created_by,
        **_product_payload(product, extra),
    }


def _status_for_item(item: CompetitorPriceListItem, mapping: CompetitorCodeMapping | None) -> str:
    if mapping is not None and mapping.status in {"mapped", "rejected", "unmapped"}:
        return mapping.status
    if item.product_id is not None or item.matched_sku:
        return "mapped"
    return "unmapped"


def _coverage_for_platform(db: Session, platform: str, price_format_id: int | None = None) -> dict:
    assigned_ids = None
    if price_format_id is not None:
        assigned_ids = [int(item.price_list.id) for item in get_assigned_competitor_price_lists(db=db, price_format_id=price_format_id)]
    identity = _source_identity_expr(platform).label("source_match_key")
    stmt = (
        select(
            identity,
            func.max(
                case(
                    (
                        or_(
                            CompetitorPriceListItem.product_id.is_not(None),
                            CompetitorPriceListItem.matched_sku != "",
                        ),
                        1,
                    ),
                    else_=0,
                )
            ).label("has_item_match"),
        )
        .select_from(CompetitorPriceListItem)
        .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
        .where(CompetitorPriceList.source_type == platform)
    )
    if assigned_ids is not None:
        stmt = stmt.where(CompetitorPriceList.id.in_(assigned_ids))
    base = stmt.group_by(identity).subquery()
    mapped_exists = exists(
        select(1).where(
            CompetitorCodeMapping.platform == platform,
            CompetitorCodeMapping.source_match_key == base.c.source_match_key,
            CompetitorCodeMapping.status == "mapped",
        )
    )
    rejected_exists = exists(
        select(1).where(
            CompetitorCodeMapping.platform == platform,
            CompetitorCodeMapping.source_match_key == base.c.source_match_key,
            CompetitorCodeMapping.status == "rejected",
        )
    )
    explicit_unmapped_exists = exists(
        select(1).where(
            CompetitorCodeMapping.platform == platform,
            CompetitorCodeMapping.source_match_key == base.c.source_match_key,
            CompetitorCodeMapping.status == "unmapped",
        )
    )
    summary = db.execute(
        select(
            func.count().label("total"),
            func.sum(
                case(
                    (
                        or_(
                            mapped_exists,
                            and_(
                                ~rejected_exists,
                                ~explicit_unmapped_exists,
                                base.c.has_item_match == 1,
                            ),
                        ),
                        1,
                    ),
                    else_=0,
                )
            ).label("mapped"),
            func.sum(case((rejected_exists, 1), else_=0)).label("rejected"),
        ).select_from(base)
    ).one()
    total = int(summary.total or 0)
    mapped = int(summary.mapped or 0)
    rejected = int(summary.rejected or 0)
    unmapped = max(0, total - mapped - rejected)
    return {
        "platform": platform,
        "total": total,
        "mapped": mapped,
        "unmapped": unmapped,
        "rejected": rejected,
        "coveragePercent": round((mapped / total) * 100, 2) if total else 0,
    }


def _generated_pricing_coverage(db: Session, price_format_id: int | None = None) -> dict:
    if price_format_id is None:
        return {"priceListId": None, "priceListNumber": "", "total": 0, "withCompetitors": 0, "withoutCompetitors": 0, "coveragePercent": 0}
    row = (
        db.execute(
            select(PriceList)
            .where(PriceList.price_format_id == price_format_id)
            .order_by(desc(PriceList.created_at), desc(PriceList.id))
            .limit(1)
        )
        .scalars()
        .first()
    )
    if row is None:
        return {"priceListId": None, "priceListNumber": "", "total": 0, "withCompetitors": 0, "withoutCompetitors": 0, "coveragePercent": 0}
    total = int(db.execute(select(func.count(CalculatedPrice.id)).where(CalculatedPrice.price_list_id == row.id)).scalar() or 0)
    with_competitors = int(
        db.execute(
            select(func.count(CalculatedPrice.id))
            .where(CalculatedPrice.price_list_id == row.id)
            .where(CalculatedPrice.competitor_price.is_not(None))
        ).scalar()
        or 0
    )
    without_competitors = max(0, total - with_competitors)
    return {
        "priceListId": int(row.id),
        "priceListNumber": row.number,
        "total": total,
        "withCompetitors": with_competitors,
        "withoutCompetitors": without_competitors,
        "coveragePercent": round((with_competitors / total) * 100, 2) if total else 0,
    }


def _source_item_to_payload(platform: str, item: CompetitorPriceListItem, price_list: CompetitorPriceList) -> dict:
    source_payload = mapping_source_payload(platform, item)
    return {
        "itemId": item.id,
        "priceListId": price_list.id,
        "priceListName": price_list.display_name or price_list.supplier or price_list.source_key,
        "platform": platform,
        "matchType": item.match_type or "",
        "matchedSku": item.matched_sku or "",
        "sourcePrice": float(item.distributor_price) if item.distributor_price is not None else None,
        "priceDate": price_list.price_date.isoformat() if price_list.price_date else "",
        "confidence": float(item.match_score) if item.match_score is not None else None,
        "sourceExternalKey": source_payload["source_external_key"],
        "sourceMatchKey": source_payload["source_match_key"],
        "sourceName": source_payload["source_name"],
        "sourceManufacturer": source_payload["source_manufacturer"],
        "sourceDosageForm": source_payload["source_dosage_form"],
        "sourceNormalizedName": source_payload["source_normalized_name"],
    }


def _provisor_source_key_expr(goods_id_col):
    return literal("provisor:") + cast(goods_id_col, String)


def _source_identity_expr(platform: str):
    item = CompetitorPriceListItem
    external = func.nullif(func.trim(item.distributor_goods_id), "")
    if platform == "provisor":
        return case(
            (item.provisor_goods_id.is_not(None), _provisor_source_key_expr(item.provisor_goods_id)),
            (external.is_not(None), literal("provisor:") + external),
            else_=(
                literal("provisor:name:")
                + func.coalesce(item.normalized_name, "")
                + literal("|manufacturer:")
                + func.coalesce(item.normalized_manufacturer, "")
            ),
        )
    return case(
        (external.is_not(None), literal("vidman:") + external),
        else_=(
            literal("vidman:name:")
            + func.coalesce(item.normalized_name, "")
            + literal("|manufacturer:")
            + func.coalesce(item.normalized_manufacturer, "")
        ),
    )


def _provisor_catalog_status_exists(base) -> tuple:
    mapped_mapping_exists = exists(
        select(1)
        .select_from(CompetitorCodeMapping)
        .where(CompetitorCodeMapping.platform == "provisor")
        .where(CompetitorCodeMapping.status == "mapped")
        .where(CompetitorCodeMapping.source_match_key == base.c.source_match_key)
        .correlate(base)
    )
    rejected_mapping_exists = exists(
        select(1)
        .select_from(CompetitorCodeMapping)
        .where(CompetitorCodeMapping.platform == "provisor")
        .where(CompetitorCodeMapping.status == "rejected")
        .where(CompetitorCodeMapping.source_match_key == base.c.source_match_key)
        .correlate(base)
    )
    return mapped_mapping_exists, rejected_mapping_exists


def _provisor_catalog_base(
    *,
    assigned_ids: list[int] | None,
    source_q: str = "",
    goods_ids: list[int] | None = None,
) -> object:
    source_key = _provisor_source_key_expr(CompetitorPriceListItem.provisor_goods_id).label("source_match_key")
    stmt = (
        select(
            CompetitorPriceListItem.id.label("item_id"),
            CompetitorPriceListItem.price_list_id.label("price_list_id"),
            CompetitorPriceListItem.product_id.label("product_id"),
            CompetitorPriceListItem.provisor_goods_id.label("provisor_goods_id"),
            CompetitorPriceListItem.distributor_goods_id.label("distributor_goods_id"),
            CompetitorPriceListItem.name.label("name"),
            CompetitorPriceListItem.raw_name.label("raw_name"),
            CompetitorPriceListItem.raw_manufacturer.label("raw_manufacturer"),
            CompetitorPriceListItem.normalized_name.label("normalized_name"),
            CompetitorPriceListItem.parsed_form.label("parsed_form"),
            CompetitorPriceListItem.match_type.label("match_type"),
            CompetitorPriceListItem.matched_sku.label("matched_sku"),
            CompetitorPriceListItem.distributor_price.label("source_price"),
            CompetitorPriceListItem.match_score.label("confidence"),
            CompetitorPriceList.display_name.label("price_list_name"),
            CompetitorPriceList.supplier.label("supplier"),
            CompetitorPriceList.source_key.label("price_list_source_key"),
            CompetitorPriceList.price_date.label("price_date"),
            source_key,
            func.row_number()
            .over(
                partition_by=CompetitorPriceListItem.provisor_goods_id,
                order_by=(
                    desc(CompetitorPriceList.price_date),
                    desc(CompetitorPriceList.updated_at),
                    desc(CompetitorPriceListItem.id),
                ),
            )
            .label("rn"),
        )
        .select_from(CompetitorPriceListItem)
        .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
        .where(CompetitorPriceList.source_type == "provisor")
        .where(CompetitorPriceListItem.provisor_goods_id.is_not(None))
    )
    if assigned_ids is not None:
        stmt = stmt.where(CompetitorPriceList.id.in_(assigned_ids))
    if goods_ids is not None:
        stmt = stmt.where(CompetitorPriceListItem.provisor_goods_id.in_(goods_ids))
    search = source_q.strip()
    if search:
        if search.isdigit():
            stmt = stmt.where(CompetitorPriceListItem.provisor_goods_id == int(search))
        else:
            like = f"%{search}%"
            stmt = stmt.where(
                or_(
                    CompetitorPriceListItem.name.ilike(like),
                    CompetitorPriceListItem.raw_name.ilike(like),
                    CompetitorPriceListItem.distributor_goods_name.ilike(like),
                    CompetitorPriceListItem.raw_manufacturer.ilike(like),
                    CompetitorPriceListItem.distributor_goods_id.ilike(like),
                )
            )
    return stmt.subquery()


def _provisor_goods_base(
    *,
    assigned_ids: list[int] | None,
    source_q: str = "",
) -> object:
    source_key = _provisor_source_key_expr(CompetitorPriceListItem.provisor_goods_id).label("source_match_key")
    stmt = (
        select(
            CompetitorPriceListItem.provisor_goods_id.label("provisor_goods_id"),
            source_key,
        )
        .select_from(CompetitorPriceListItem)
        .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
        .where(CompetitorPriceList.source_type == "provisor")
        .where(CompetitorPriceListItem.provisor_goods_id.is_not(None))
    )
    if assigned_ids is not None:
        stmt = stmt.where(CompetitorPriceList.id.in_(assigned_ids))
    search = source_q.strip()
    if search:
        if search.isdigit():
            stmt = stmt.where(CompetitorPriceListItem.provisor_goods_id == int(search))
        else:
            like = f"%{search}%"
            stmt = stmt.where(
                or_(
                    CompetitorPriceListItem.name.ilike(like),
                    CompetitorPriceListItem.raw_name.ilike(like),
                    CompetitorPriceListItem.distributor_goods_name.ilike(like),
                    CompetitorPriceListItem.raw_manufacturer.ilike(like),
                    CompetitorPriceListItem.distributor_goods_id.ilike(like),
                )
            )
    return stmt.group_by(CompetitorPriceListItem.provisor_goods_id, source_key).subquery()


def _apply_provisor_catalog_filters(stmt, base, status: str, product_q: str):
    mapped_mapping_exists, rejected_mapping_exists = _provisor_catalog_status_exists(base)
    if status == "unmapped":
        stmt = stmt.where(~mapped_mapping_exists).where(~rejected_mapping_exists)
    elif status == "mapped":
        stmt = stmt.where(~rejected_mapping_exists).where(mapped_mapping_exists)
    elif status == "rejected":
        stmt = stmt.where(rejected_mapping_exists)
    product_search = product_q.strip()
    if product_search:
        like = f"%{product_search}%"
        stmt = stmt.where(
            or_(
                Product.code.ilike(like),
                Product.name.ilike(like),
                ProductExtra.manufacturer.ilike(like),
            )
        )
    return stmt


def _provisor_metrics_counts(db: Session, assigned_ids: list[int] | None) -> tuple[int, int, int]:
    base = _provisor_goods_base(assigned_ids=assigned_ids)
    mapping_join = (
        (CompetitorCodeMapping.platform == "provisor")
        & (CompetitorCodeMapping.source_match_key == base.c.source_match_key)
        & (CompetitorCodeMapping.status.in_(["mapped", "rejected"]))
    )
    row = db.execute(
        select(
            func.count(func.distinct(base.c.provisor_goods_id)).label("total"),
            func.count(func.distinct(case((CompetitorCodeMapping.status == "mapped", base.c.provisor_goods_id)))).label("mapped"),
            func.count(func.distinct(case((CompetitorCodeMapping.status == "rejected", base.c.provisor_goods_id)))).label("rejected"),
        )
        .select_from(base)
        .outerjoin(CompetitorCodeMapping, mapping_join)
    ).one()
    return int(row.total or 0), int(row.mapped or 0), int(row.rejected or 0)


def _list_provisor_catalog_code_mappings_sql_page(
    *,
    db: Session,
    price_format_id: int | None,
    assigned_ids: list[int] | None,
    status: str,
    source_q: str,
    product_q: str,
    page: int,
    limit: int,
    include_candidates: bool,
) -> dict:
    if assigned_ids == []:
        return {
            "items": [],
            "metrics": [
                {
                    "platform": "provisor",
                    "total": 0,
                    "mapped": 0,
                    "unmapped": 0,
                    "rejected": 0,
                    "noCandidates": 0,
                    "coveragePercent": 0,
                    "mappingCoveragePercent": 0,
                    "generatedPricingCoverage": _generated_pricing_coverage(db, price_format_id),
                }
            ],
            "pagination": {"page": 1, "pageSize": limit, "total": 0, "pageCount": 0},
        }

    total, mapped, rejected = _provisor_metrics_counts(db, assigned_ids)
    unmapped = max(0, total - mapped - rejected)
    metrics = {
        "platform": "provisor",
        "total": total,
        "mapped": mapped,
        "unmapped": unmapped,
        "rejected": rejected,
        "noCandidates": 0,
        "coveragePercent": round((mapped / total) * 100, 2) if total else 0,
        "mappingCoveragePercent": round((mapped / total) * 100, 2) if total else 0,
        "generatedPricingCoverage": _generated_pricing_coverage(db, price_format_id),
    }

    goods_base = _provisor_goods_base(assigned_ids=assigned_ids, source_q=source_q)
    mapping_join = (
        (CompetitorCodeMapping.platform == "provisor")
        & (CompetitorCodeMapping.source_match_key == goods_base.c.source_match_key)
        & (CompetitorCodeMapping.status.in_(["mapped", "rejected"]))
    )
    goods_stmt = (
        select(goods_base.c.provisor_goods_id)
        .select_from(goods_base)
        .outerjoin(CompetitorCodeMapping, mapping_join)
        .outerjoin(Product, Product.id == CompetitorCodeMapping.our_product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
    )
    goods_stmt = _apply_provisor_catalog_filters(goods_stmt, goods_base, status, product_q)

    if not source_q.strip() and not product_q.strip():
        filtered_total = {
            "all": total,
            "mapped": mapped,
            "rejected": rejected,
            "unmapped": unmapped,
            "no_candidates": unmapped,
        }.get(status, total)
    else:
        count_stmt = select(func.count()).select_from(goods_stmt.order_by(None).subquery())
        filtered_total = int(db.scalar(count_stmt) or 0)

    page_count = (filtered_total + limit - 1) // limit if filtered_total else 0
    if page_count and page > page_count:
        page = page_count

    page_goods_ids = [
        int(goods_id)
        for goods_id in db.execute(
            goods_stmt.distinct().order_by(goods_base.c.provisor_goods_id.asc()).limit(limit).offset((page - 1) * limit)
        ).scalars().all()
    ]
    if not page_goods_ids:
        return {
            "items": [],
            "metrics": [metrics],
            "pagination": {
                "page": 1 if not filtered_total else page,
                "pageSize": limit,
                "total": filtered_total,
                "pageCount": page_count,
            },
        }

    base = _provisor_catalog_base(assigned_ids=assigned_ids, goods_ids=page_goods_ids)
    row_mapping_join = (
        (CompetitorCodeMapping.platform == "provisor")
        & (CompetitorCodeMapping.source_match_key == base.c.source_match_key)
        & (CompetitorCodeMapping.status.in_(["mapped", "rejected"]))
    )
    row_stmt = (
        select(
            base,
            CompetitorCodeMapping.id.label("mapping_id"),
            CompetitorCodeMapping.status.label("manual_status"),
            CompetitorCodeMapping.confidence.label("manual_confidence"),
            Product.id.label("our_product_id"),
            Product.code.label("our_sku"),
            Product.name.label("our_name"),
            ProductExtra.manufacturer.label("our_manufacturer"),
        )
        .outerjoin(CompetitorCodeMapping, row_mapping_join)
        .outerjoin(Product, Product.id == CompetitorCodeMapping.our_product_id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .where(base.c.rn == 1)
    )

    rows = db.execute(
        row_stmt.order_by(base.c.provisor_goods_id.asc(), base.c.item_id.desc())
    ).all()

    items = []
    for row in rows:
        data = row._mapping
        source_name = data["raw_name"] or data["name"] or ""
        source_manufacturer = data["raw_manufacturer"] or ""
        source_external_key = str(data["provisor_goods_id"])
        mapping_status = "unmapped"
        if data["manual_status"] == "rejected":
            mapping_status = "rejected"
        elif data["manual_status"] == "mapped":
            mapping_status = "mapped"
        item_payload = {
                "itemId": int(data["item_id"]),
                "priceListId": int(data["price_list_id"]),
                "priceListName": data["price_list_name"] or data["supplier"] or data["price_list_source_key"] or "",
                "platform": "provisor",
                "status": mapping_status,
                "mappingStatus": mapping_status,
                "mappingId": data["mapping_id"],
                "matchType": (data["manual_status"] if data["manual_status"] else data["match_type"]) or "",
                "matchedSku": data["matched_sku"] or "",
                "sourcePrice": float(data["source_price"]) if data["source_price"] is not None else None,
                "priceDate": data["price_date"].isoformat() if data["price_date"] else "",
                "confidence": (
                    float(data["manual_confidence"])
                    if data["manual_confidence"] is not None
                    else float(data["confidence"])
                    if data["confidence"] is not None
                    else None
                ),
                "sourceExternalKey": source_external_key,
                "sourceMatchKey": data["source_match_key"],
                "goodsId": source_external_key,
                "sourceGoodsId": source_external_key,
                "sourceName": source_name,
                "sourceManufacturer": source_manufacturer,
                "sourceDosageForm": data["parsed_form"] or "",
                "sourceNormalizedName": data["normalized_name"] or normalize_mapping_text(source_name),
                "productId": int(data["our_product_id"]) if data["our_product_id"] is not None else None,
                "ourProductId": int(data["our_product_id"]) if data["our_product_id"] is not None else None,
                "ourSku": data["our_sku"] or "",
                "ourName": data["our_name"] or "",
                "ourManufacturer": data["our_manufacturer"] or "",
                "candidatesCount": 0,
                "candidates": [],
                "bestCandidate": None,
            }
        if include_candidates and mapping_status == "unmapped":
            candidates = _manual_candidates_for_source(db, item_payload)
            item_payload["candidates"] = candidates
            item_payload["candidatesCount"] = len(candidates)
            item_payload["bestCandidate"] = candidates[0] if candidates else None
        items.append(item_payload)

    return {
        "items": items,
        "metrics": [metrics],
        "pagination": {
            "page": page,
            "pageSize": limit,
            "total": filtered_total,
            "pageCount": page_count,
        },
    }


def _catalog_mapped_condition(platform: str, assigned_ids: list[int] | None):
    manual_exists = exists(
        select(1)
        .select_from(CompetitorCodeMapping)
        .where(CompetitorCodeMapping.platform == platform)
        .where(CompetitorCodeMapping.status == "mapped")
        .where(CompetitorCodeMapping.our_product_id == Product.id)
    )
    item_exists_stmt = (
        select(1)
        .select_from(CompetitorPriceListItem)
        .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
        .where(CompetitorPriceList.source_type == platform)
        .where((CompetitorPriceListItem.product_id == Product.id) | (CompetitorPriceListItem.matched_sku == Product.code))
    )
    if assigned_ids is not None:
        item_exists_stmt = item_exists_stmt.where(CompetitorPriceList.id.in_(assigned_ids))
    item_exists = exists(item_exists_stmt)
    condition = manual_exists | item_exists
    if platform == "provisor":
        condition = condition | Product.provisor_goods_id.is_not(None)
    return condition


def _list_catalog_code_mappings_sql_page(
    *,
    db: Session,
    platform: str,
    price_format_id: int | None,
    assigned_ids: list[int] | None,
    status: str,
    source_q: str,
    product_q: str,
    page: int,
    limit: int,
) -> dict:
    mapped_condition = _catalog_mapped_condition(platform, assigned_ids)
    product_filters = []
    product_search = product_q.strip()
    if product_search:
        like = f"%{product_search}%"
        product_filters.append((Product.code.ilike(like)) | (Product.name.ilike(like)) | (ProductExtra.manufacturer.ilike(like)))
    if status == "mapped":
        product_filters.append(mapped_condition)
    elif status in {"unmapped", "no_candidates"}:
        product_filters.append(~mapped_condition)
    elif status == "rejected":
        product_filters.append(literal(False))
    source_search = source_q.strip()
    if source_search:
        source_like = f"%{source_search}%"
        mapping_match = exists(
            select(1).where(
                CompetitorCodeMapping.platform == platform,
                CompetitorCodeMapping.our_product_id == Product.id,
                or_(
                    CompetitorCodeMapping.source_external_key.ilike(source_like),
                    CompetitorCodeMapping.source_name.ilike(source_like),
                    CompetitorCodeMapping.source_manufacturer.ilike(source_like),
                    CompetitorCodeMapping.source_match_key.ilike(source_like),
                ),
            )
        )
        item_match_stmt = (
            select(1)
            .select_from(CompetitorPriceListItem)
            .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
            .where(CompetitorPriceList.source_type == platform)
            .where(
                or_(
                    CompetitorPriceListItem.product_id == Product.id,
                    CompetitorPriceListItem.matched_sku == Product.code,
                )
            )
            .where(
                or_(
                    CompetitorPriceListItem.name.ilike(source_like),
                    CompetitorPriceListItem.raw_name.ilike(source_like),
                    CompetitorPriceListItem.distributor_goods_name.ilike(source_like),
                    CompetitorPriceListItem.raw_manufacturer.ilike(source_like),
                    CompetitorPriceListItem.distributor_goods_id.ilike(source_like),
                )
            )
        )
        if assigned_ids is not None:
            item_match_stmt = item_match_stmt.where(CompetitorPriceList.id.in_(assigned_ids or [-1]))
        product_filters.append(or_(mapping_match, exists(item_match_stmt)))

    count_stmt = (
        select(func.count(func.distinct(Product.id)))
        .select_from(Product)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
    )
    product_stmt = (
        select(Product, ProductExtra)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .order_by(Product.code.asc())
    )
    for condition in product_filters:
        count_stmt = count_stmt.where(condition)
        product_stmt = product_stmt.where(condition)

    filtered_total = int(db.scalar(count_stmt) or 0)
    page_count = (filtered_total + limit - 1) // limit if filtered_total else 0
    if page_count and page > page_count:
        page = page_count
    product_rows = db.execute(product_stmt.limit(limit).offset((page - 1) * limit)).all()
    products_by_id = {int(product.id): (product, extra) for product, extra in product_rows}
    products_by_sku = {product.code: int(product.id) for product, _extra in product_rows}
    product_ids = list(products_by_id)
    product_skus = list(products_by_sku)

    item_stmt = (
        select(CompetitorPriceListItem, CompetitorPriceList)
        .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
        .where(CompetitorPriceList.source_type == platform)
        .where(
            (CompetitorPriceListItem.product_id.in_(product_ids) if product_ids else False)
            | (CompetitorPriceListItem.matched_sku.in_(product_skus) if product_skus else False)
        )
        .order_by(desc(CompetitorPriceList.price_date), desc(CompetitorPriceListItem.match_score), CompetitorPriceListItem.id.desc())
    )
    if assigned_ids is not None:
        item_stmt = item_stmt.where(CompetitorPriceList.id.in_(assigned_ids))
    item_rows = db.execute(item_stmt.limit(LEGACY_CATALOG_ITEM_PAGE_LIMIT)).all() if product_rows else []

    items_by_product: dict[int, list[dict]] = {}
    payload_by_match_key: dict[str, dict] = {}
    payloads_by_external_key: dict[str, list[dict]] = {}
    keys: set[str] = set()
    for item, price_list in item_rows:
        payload = _source_item_to_payload(platform, item, price_list)
        match_key = str(payload["sourceMatchKey"] or "")
        keys.add(match_key)
        if match_key and match_key not in payload_by_match_key:
            payload_by_match_key[match_key] = payload
        external_key = str(payload.get("sourceExternalKey") or "")
        if external_key:
            payloads_by_external_key.setdefault(external_key, []).append(payload)
        product_id = int(item.product_id) if item.product_id else None
        if product_id is None and item.matched_sku:
            product_id = products_by_sku.get(item.matched_sku)
        if product_id:
            items_by_product.setdefault(product_id, []).append(payload)

    mappings_by_product: dict[int, CompetitorCodeMapping] = {}
    if product_ids:
        for row in db.execute(
            select(CompetitorCodeMapping)
            .where(CompetitorCodeMapping.platform == platform)
            .where(CompetitorCodeMapping.status == "mapped")
            .where(CompetitorCodeMapping.our_product_id.in_(product_ids))
        ).scalars():
            mappings_by_product.setdefault(int(row.our_product_id), row)

    rows: list[dict] = []
    for product, extra in product_rows:
        product_id = int(product.id)
        manual = mappings_by_product.get(product_id)
        product_items = list(items_by_product.get(product_id, []))
        existing_matched_item = next((item for item in product_items if item.get("matchedSku") == product.code), None)
        has_primary_goods_mapping = platform == "provisor" and product.provisor_goods_id is not None
        mapped_item = None
        mapping_id = None
        row_status = "unmapped"
        if manual is not None:
            mapped_item = payload_by_match_key.get(manual.source_match_key) or {
                "sourceExternalKey": manual.source_external_key,
                "sourceMatchKey": manual.source_match_key,
                "sourceName": manual.source_name,
                "sourceManufacturer": manual.source_manufacturer,
                "sourceDosageForm": manual.source_dosage_form,
                "sourceNormalizedName": manual.source_normalized_name,
                "confidence": float(manual.confidence) if manual.confidence is not None else None,
                "platform": platform,
            }
            mapping_id = manual.id
            row_status = "mapped"
        elif has_primary_goods_mapping:
            mapped_item = next(iter(payloads_by_external_key.get(str(product.provisor_goods_id), [])), None) or {
                "sourceExternalKey": str(product.provisor_goods_id),
                "sourceMatchKey": source_match_key(platform=platform, source_external_key=product.provisor_goods_id),
                "matchType": "provisor_goods_id",
                "matchedSku": product.code,
                "platform": platform,
            }
            row_status = "mapped"
        elif existing_matched_item is not None:
            mapped_item = existing_matched_item
            row_status = "mapped"
        source = mapped_item or {}
        rows.append(
            {
                "productId": product_id,
                "ourProductId": product_id,
                "ourSku": product.code,
                "ourName": product.name,
                "ourManufacturer": (extra.manufacturer if extra else "") or "",
                "platform": platform,
                "status": "unmapped" if row_status == "no_candidates" else row_status,
                "mappingStatus": row_status,
                "mappingId": mapping_id,
                "candidatesCount": 0,
                "candidates": [],
                "bestCandidate": None,
                "confidence": source.get("confidence"),
                "itemId": source.get("itemId"),
                "priceListId": source.get("priceListId"),
                "priceListName": source.get("priceListName") or "",
                "matchType": source.get("matchType") or "",
                "matchedSku": source.get("matchedSku") or "",
                "sourcePrice": source.get("sourcePrice"),
                "priceDate": source.get("priceDate") or "",
                "sourceExternalKey": source.get("sourceExternalKey"),
                "sourceMatchKey": source.get("sourceMatchKey") or "",
                "sourceName": source.get("sourceName") or "",
                "sourceManufacturer": source.get("sourceManufacturer") or "",
                "sourceDosageForm": source.get("sourceDosageForm") or "",
                "sourceNormalizedName": source.get("sourceNormalizedName") or "",
            }
        )

    total_products = int(db.scalar(select(func.count(Product.id))) or 0)
    mapped_total = int(db.scalar(select(func.count(Product.id)).where(_catalog_mapped_condition(platform, assigned_ids))) or 0)
    metrics = {
        "platform": platform,
        "total": total_products,
        "mapped": mapped_total,
        "unmapped": max(0, total_products - mapped_total),
        "rejected": 0,
        "noCandidates": 0,
        "coveragePercent": round((mapped_total / total_products) * 100, 2) if total_products else 0,
        "mappingCoveragePercent": round((mapped_total / total_products) * 100, 2) if total_products else 0,
        "generatedPricingCoverage": _generated_pricing_coverage(db, price_format_id),
    }
    return {
        "items": rows,
        "metrics": [metrics],
        "pagination": {
            "page": page,
            "pageSize": limit,
            "total": filtered_total,
            "pageCount": page_count,
        },
    }


def list_catalog_code_mappings(
    *,
    db: Session,
    platform: str,
    price_format_id: int | None = None,
    status: str = "all",
    source_q: str = "",
    product_q: str = "",
    page: int = 1,
    limit: int = 300,
    include_candidates: bool = True,
) -> dict:
    platform = platform_from_value(platform)
    status = status if status in {"all", "mapped", "unmapped", "rejected", "no_candidates"} else "all"
    limit = max(1, min(int(limit or 300), 1000))
    page = max(1, int(page or 1))
    assigned_ids = (
        [int(item.price_list.id) for item in get_assigned_competitor_price_lists(db=db, price_format_id=price_format_id)]
        if price_format_id is not None
        else None
    )
    if platform == "provisor":
        return _list_provisor_catalog_code_mappings_sql_page(
            db=db,
            price_format_id=price_format_id,
            assigned_ids=assigned_ids,
            status=status,
            source_q=source_q,
            product_q=product_q,
            page=page,
            limit=limit,
            include_candidates=include_candidates,
        )
    # Candidate discovery belongs to the dedicated product candidate endpoint.
    # The legacy catalog route is always SQL-filtered and paginated, regardless
    # of include_candidates, so it can never fall back to a platform-wide load.
    return _list_catalog_code_mappings_sql_page(
        db=db,
        platform=platform,
        price_format_id=price_format_id,
        assigned_ids=assigned_ids,
        status=status,
        source_q=source_q,
        product_q=product_q,
        page=page,
        limit=limit,
    )

def _product_catalog_platforms(platform: str) -> list[str]:
    value = str(platform or "all").strip().lower()
    if value in {"", "all", "__all__"}:
        return sorted(SUPPORTED_PLATFORMS)
    return [platform_from_value(value)]


def _product_catalog_mapping_payload(row: CompetitorCodeMapping) -> dict:
    external = str(row.source_external_key or "")
    return {
        "id": int(row.id),
        "mappingId": int(row.id),
        "platform": row.platform,
        "sourceKey": row.source_match_key,
        "sourceMatchKey": row.source_match_key,
        "externalId": external,
        "sourceExternalKey": external,
        "externalName": row.source_name,
        "sourceName": row.source_name,
        "externalManufacturer": row.source_manufacturer,
        "sourceManufacturer": row.source_manufacturer,
        "status": row.status,
        "confidence": float(row.confidence) if row.confidence is not None else None,
    }


def _product_catalog_candidate_explanation(candidate: dict) -> list[dict]:
    details = candidate.get("manualSuggestion") if isinstance(candidate.get("manualSuggestion"), dict) else {}
    items = [
        {"label": "Название", "status": "match", "message": f"Совпадение {float(candidate.get('confidence') or 0):.0f}%"},
    ]
    if details.get("dosageMatch"):
        items.append({"label": "Дозировка", "status": "match", "message": "Критические значения совместимы"})
    if details.get("formMatch") is True:
        items.append({"label": "Форма", "status": "match", "message": "Форма совместима"})
    if details.get("quantityMatch") is True:
        items.append({"label": "Количество", "status": "match", "message": "Количество совпадает"})
    if candidate.get("manufacturerMismatch"):
        items.append({"label": "Производитель", "status": "warning", "message": "Производитель отличается"})
    elif candidate.get("sourceManufacturer") or candidate.get("ourManufacturer") or candidate.get("internalManufacturer"):
        items.append({"label": "Производитель", "status": "match", "message": "Производитель совместим или не критичен"})
    return items


def _product_catalog_candidate_payload(product: Product, extra: ProductExtra | None, source: dict, level: tuple[str, bool, float, dict]) -> dict:
    match_level, manufacturer_mismatch, confidence, score_details = level
    payload = {
        **source,
        "productId": int(product.id),
        "ourProductId": int(product.id),
        "ourSku": product.code,
        "ourName": product.name,
        "ourManufacturer": (extra.manufacturer if extra else "") or "",
        "internalManufacturer": (extra.manufacturer if extra else "") or "",
        "confidence": confidence,
        "matchType": "auto_match_candidate" if match_level == "exact" and confidence >= 99 else "manual_review_candidate",
        "matchLevel": match_level,
        "classification": "auto_match" if match_level == "exact" and confidence >= 99 else "manual_review",
        "manufacturerMismatch": manufacturer_mismatch,
        "manualSuggestion": score_details,
    }
    payload["explanation"] = _product_catalog_candidate_explanation(payload)
    return payload


def provisor_goods_search_seeds(product_name: str) -> list[str]:
    """Return one precise and at most one broader catalog query."""

    from ..competitor_matching import parse_drug_structure

    structure = parse_drug_structure(product_name)
    base_name = str(structure.base_name or normalize_mapping_text(product_name)).strip()
    if not base_name:
        return []
    seeds = [base_name]
    first_token = base_name.split(" ", 1)[0].strip()
    if len(first_token) >= 3 and normalize_mapping_text(first_token) != normalize_mapping_text(base_name):
        seeds.append(first_token)
    return seeds[:2]


def _provisor_goods_scoring_name(candidate: ProvisorGoodsCandidate) -> str:
    values = [candidate.name or candidate.brand, candidate.dosage_form, candidate.dose]
    if candidate.package_count is not None:
        values.append(f"N{candidate.package_count}")
    return " ".join(value for value in values if value).strip()


def _provisor_goods_source_payload(candidate: ProvisorGoodsCandidate) -> dict:
    source_name = candidate.full_name or _provisor_goods_scoring_name(candidate)
    manufacturer = candidate.producer or candidate.corporation
    return {
        "itemId": None,
        "priceListId": None,
        "priceListName": "Official Provisor catalog",
        "platform": "provisor",
        "matchType": "provisor_api_candidate",
        "matchedSku": "",
        "sourcePrice": None,
        "priceDate": "",
        "sourceExternalKey": str(candidate.goods_id),
        "sourceMatchKey": f"provisor:{candidate.goods_id}",
        "sourceName": source_name,
        "sourceManufacturer": manufacturer,
        "sourceDosageForm": candidate.dosage_form,
        "sourceNormalizedName": normalize_mapping_text(source_name),
        "candidateSource": "provisor_api",
        "goodsId": candidate.goods_id,
        "name": candidate.name,
        "brand": candidate.brand,
        "dose": candidate.dose,
        "dosageForm": candidate.dosage_form,
        "packageCount": candidate.package_count,
        "producer": candidate.producer,
        "corporation": candidate.corporation,
        "country": candidate.country,
        "inn": candidate.inn,
        "atc": candidate.atc,
        "fullName": candidate.full_name,
        "barcodes": list(candidate.barcodes),
    }


def _provisor_mapping_owners(db: Session, goods_ids: list[int]) -> dict[int, tuple[CompetitorCodeMapping, Product | None]]:
    if not goods_ids:
        return {}
    keys = [f"provisor:{goods_id}" for goods_id in goods_ids]
    rows = db.execute(
        select(CompetitorCodeMapping, Product)
        .outerjoin(Product, Product.id == CompetitorCodeMapping.our_product_id)
        .where(CompetitorCodeMapping.platform == "provisor")
        .where(CompetitorCodeMapping.source_match_key.in_(keys))
        .where(CompetitorCodeMapping.status.in_(["mapped", "rejected"]))
    ).all()
    out: dict[int, tuple[CompetitorCodeMapping, Product | None]] = {}
    for mapping, product in rows:
        goods_id = provisor_goods_id_from_mapping_keys(
            source_external_key=mapping.source_external_key,
            source_match_key_value=mapping.source_match_key,
        )
        if goods_id is not None:
            out[int(goods_id)] = (mapping, product)
    return out


def rank_provisor_goods_candidates(
    *,
    db: Session,
    product: Product,
    extra: ProductExtra | None,
    goods: list[ProvisorGoodsCandidate],
    limit: int = PRODUCT_CATALOG_CANDIDATE_LIMIT,
) -> list[dict]:
    owners = _provisor_mapping_owners(db, [item.goods_id for item in goods])
    candidates: list[dict] = []
    for item in goods:
        owner = owners.get(item.goods_id)
        if owner is not None and owner[0].status == "rejected":
            continue
        source = _provisor_goods_source_payload(item)
        level = _manual_candidate_level(
            source_name=_provisor_goods_scoring_name(item),
            source_manufacturer=source["sourceManufacturer"],
            product_name=product.name,
            product_manufacturer=(extra.manufacturer if extra else "") or "",
        )
        if level is None:
            continue
        candidate = _product_catalog_candidate_payload(product, extra, source, level)
        candidate["manualSuggestion"]["structuredProvisorApi"] = True
        candidate["manualSuggestion"]["packageCount"] = item.package_count
        mapping, mapped_product = owner if owner is not None else (None, None)
        conflict = bool(
            mapping is not None
            and mapping.status == "mapped"
            and mapping.our_product_id is not None
            and int(mapping.our_product_id) != int(product.id)
        )
        candidate.update(
            {
                "mappingConflict": conflict,
                "selectable": not conflict,
                "mappedProductId": int(mapping.our_product_id) if conflict and mapping and mapping.our_product_id else None,
                "mappedProductSku": mapped_product.code if conflict and mapped_product else "",
                "mappedProductName": mapped_product.name if conflict and mapped_product else "",
            }
        )
        if conflict:
            candidate["classification"] = "mapping_conflict"
            candidate["explanation"].append(
                {"label": "Existing mapping", "status": "conflict", "message": "goodsId is mapped to another internal product"}
            )
        candidates.append(candidate)
    tier_rank = {"exact": 0, "characteristics": 1, "medium": 2, "fuzzy": 3}
    return sorted(
        candidates,
        key=lambda item: (
            tier_rank.get(str(item.get("matchLevel") or ""), 9),
            -float(item.get("confidence") or 0),
            -float(((item.get("manualSuggestion") or {}).get("nameScore")) or 0),
            str(item.get("sourceMatchKey") or ""),
        ),
    )[: max(1, min(int(limit), 50))]


def provisor_goods_search_payloads(*, db: Session, goods: list[ProvisorGoodsCandidate], limit: int) -> list[dict]:
    owners = _provisor_mapping_owners(db, [item.goods_id for item in goods])
    rows: list[dict] = []
    for item in goods[: max(1, min(int(limit), 100))]:
        payload = _provisor_goods_source_payload(item)
        owner = owners.get(item.goods_id)
        mapping, product = owner if owner is not None else (None, None)
        conflict = bool(mapping is not None and mapping.status == "mapped" and mapping.our_product_id is not None)
        payload.update(
            {
                "status": "mapped" if conflict else "unmapped",
                "mappingConflict": conflict,
                "selectable": not conflict,
                "mappedProductId": int(mapping.our_product_id) if conflict and mapping and mapping.our_product_id else None,
                "mappedProductSku": product.code if conflict and product else "",
                "mappedProductName": product.name if conflict and product else "",
            }
        )
        rows.append(payload)
    return rows


def _candidate_source_select():
    item = CompetitorPriceListItem
    price_list = CompetitorPriceList
    return select(
        item.id.label("item_id"),
        item.price_list_id.label("price_list_id"),
        item.product_id.label("product_id"),
        item.provisor_goods_id.label("provisor_goods_id"),
        item.distributor_goods_id.label("distributor_goods_id"),
        item.name.label("name"),
        item.raw_name.label("raw_name"),
        item.distributor_goods_name.label("distributor_goods_name"),
        item.raw_manufacturer.label("raw_manufacturer"),
        item.parsed_form.label("parsed_form"),
        item.normalized_name.label("normalized_name"),
        item.match_type.label("match_type"),
        item.matched_sku.label("matched_sku"),
        item.distributor_price.label("source_price"),
        item.match_score.label("confidence"),
        price_list.source_type.label("platform"),
        price_list.display_name.label("price_list_name"),
        price_list.supplier.label("supplier"),
        price_list.source_key.label("price_list_source_key"),
        price_list.price_date.label("price_date"),
    ).select_from(item).join(price_list, price_list.id == item.price_list_id)


def _candidate_source_payload(row) -> dict:
    data = row._mapping if hasattr(row, "_mapping") else row
    platform = str(data["platform"])
    source_name = data["raw_name"] or data["name"] or data["distributor_goods_name"] or ""
    source_manufacturer = data["raw_manufacturer"] or ""
    source_external_key = (
        str(data["provisor_goods_id"])
        if platform == "provisor" and data["provisor_goods_id"] is not None
        else str(data["distributor_goods_id"] or "").strip() or None
    )
    return {
        "itemId": int(data["item_id"]),
        "priceListId": int(data["price_list_id"]),
        "priceListName": data["price_list_name"] or data["supplier"] or data["price_list_source_key"] or "",
        "platform": platform,
        "matchType": data["match_type"] or "",
        "matchedSku": data["matched_sku"] or "",
        "sourcePrice": float(data["source_price"]) if data["source_price"] is not None else None,
        "priceDate": data["price_date"].isoformat() if data["price_date"] else "",
        "confidence": float(data["confidence"]) if data["confidence"] is not None else None,
        "sourceExternalKey": source_external_key,
        "sourceMatchKey": source_match_key(
            platform=platform,
            source_external_key=source_external_key,
            source_name=source_name,
            source_manufacturer=source_manufacturer,
        ),
        "sourceName": source_name,
        "sourceManufacturer": source_manufacturer,
        "sourceDosageForm": data["parsed_form"] or "",
        "sourceNormalizedName": data["normalized_name"] or normalize_mapping_text(source_name),
    }


def _product_catalog_source_candidates_for_products(
    db: Session,
    *,
    products: list[tuple[Product, ProductExtra | None]],
    platforms: list[str],
    assigned_ids: list[int] | None = None,
    dictionary: bool = False,
    limit_per_product: int = PRODUCT_CATALOG_CANDIDATE_LIMIT,
) -> dict[int, list[dict]]:
    from ..competitor_matching import _manufacturer_match, normalize_manufacturer_text, parse_drug_structure

    if not products:
        return {}

    source_rows_by_product: dict[int, list[dict]] = {int(product.id): [] for product, _extra in products}
    exact_goods_sources_by_product: dict[int, list[dict]] = {int(product.id): [] for product, _extra in products}
    product_goods_ids = {
        int(product.id): int(product.provisor_goods_id)
        for product, _extra in products
        if not dictionary and "provisor" in platforms and product.provisor_goods_id is not None
    }
    if product_goods_ids:
        exact_stmt = (
            _candidate_source_select()
            .add_columns(
                func.row_number().over(
                    partition_by=CompetitorPriceListItem.provisor_goods_id,
                    order_by=(
                        desc(CompetitorPriceList.price_date),
                        desc(CompetitorPriceList.updated_at),
                        desc(CompetitorPriceListItem.id),
                    ),
                ).label("rn")
            )
            .where(CompetitorPriceList.source_type == "provisor")
            .where(CompetitorPriceListItem.provisor_goods_id.in_(list(product_goods_ids.values())))
        )
        if assigned_ids is not None:
            exact_stmt = exact_stmt.where(CompetitorPriceList.id.in_(assigned_ids or [-1]))
        ranked_exact = exact_stmt.subquery()
        rows = db.execute(
            select(ranked_exact)
            .where(ranked_exact.c.rn == 1)
            .order_by(desc(ranked_exact.c.price_date), desc(ranked_exact.c.item_id))
            .limit(min(PRODUCT_CATALOG_SOURCE_QUERY_LIMIT, len(product_goods_ids)))
        ).mappings().all()
        product_by_goods_id = {goods_id: product_id for product_id, goods_id in product_goods_ids.items()}
        for row in rows:
            product_id = product_by_goods_id.get(int(row["provisor_goods_id"])) if row["provisor_goods_id"] is not None else None
            if product_id is not None:
                source_payload = _candidate_source_payload(row)
                exact_goods_sources_by_product.setdefault(product_id, []).append(source_payload)

    source_cache_by_token: dict[str, list[dict]] = {}
    remaining_source_query_rows = PRODUCT_CATALOG_SOURCE_QUERY_LIMIT
    token_by_product: dict[int, str] = {}

    def source_rows_for_token(token: str) -> list[dict]:
        nonlocal remaining_source_query_rows
        if token in source_cache_by_token:
            return source_cache_by_token[token]
        if remaining_source_query_rows <= 0:
            return []
        like = f"%{token}%"
        source_stmt = (
            _candidate_source_select()
            .where(CompetitorPriceList.source_type.in_(platforms))
            .where(
                or_(
                    CompetitorPriceListItem.name.ilike(like),
                    CompetitorPriceListItem.raw_name.ilike(like),
                    CompetitorPriceListItem.normalized_name.ilike(like),
                    CompetitorPriceListItem.distributor_goods_name.ilike(like),
                )
            )
            .order_by(desc(CompetitorPriceList.price_date), desc(CompetitorPriceListItem.id))
            .limit(remaining_source_query_rows)
        )
        if assigned_ids is not None:
            source_stmt = source_stmt.where(CompetitorPriceList.id.in_(assigned_ids or [-1]))
        rows = db.execute(source_stmt).mappings().all()
        remaining_source_query_rows = max(0, remaining_source_query_rows - len(rows))
        payloads = [_candidate_source_payload(row) for row in rows]
        if dictionary:
            for payload in payloads:
                # Keep equally numbered offers from different price lists separate.
                payload["sourceMatchKey"] = f"provisor:item:{payload['itemId']}"
        source_cache_by_token[token] = payloads
        return payloads

    for product, _extra in products:
        product_id = int(product.id)
        normalized_name = normalize_mapping_text(product.name)
        structure = parse_drug_structure(product.name)
        base_name = structure.base_name or normalize_mapping_text(product.name)
        token = base_name.split(" ", 1)[0] if base_name else ""
        raw_normalized_token = normalized_name.split(" ", 1)[0] if normalized_name else ""
        raw_token = str(product.name or "").split(" ", 1)[0].strip()
        if token and raw_normalized_token and token not in normalized_name:
            token = raw_normalized_token
        candidate_tokens = [item for item in (token, raw_normalized_token, normalize_mapping_text(raw_token), raw_token) if item and len(item) >= 3 and not item.isdigit()]
        normalized_token_set = {normalize_mapping_text(item) for item in candidate_tokens}
        if normalized_token_set & {"ацц", "асс"}:
            candidate_tokens.extend(["ACC", "acc"])
        if normalized_token_set & {"лонг"}:
            candidate_tokens.extend(["LONG", "long"])
        candidate_tokens = list(dict.fromkeys(candidate_tokens))
        token_by_product[product_id] = token
        source_by_key: dict[str, dict] = {}
        for search_token in candidate_tokens[:3]:
            for source in source_rows_for_token(search_token):
                key = str(source.get("sourceMatchKey") or "")
                if key and key not in source_by_key:
                    source_by_key[key] = source
        source_rows_by_product[product_id] = list(source_by_key.values())

    existing_keys = {
        str(source.get("sourceMatchKey") or "")
        for sources in [*source_rows_by_product.values(), *exact_goods_sources_by_product.values()]
        for source in sources
        if source.get("sourceMatchKey")
    }
    excluded_keys: set[str] = set()
    if existing_keys and not dictionary:
        for row in db.execute(
            select(CompetitorCodeMapping)
            .where(CompetitorCodeMapping.platform.in_(platforms))
            .where(CompetitorCodeMapping.source_match_key.in_(existing_keys))
            .where(CompetitorCodeMapping.status.in_(["mapped", "rejected"]))
        ).scalars():
            excluded_keys.add(row.source_match_key)

    out: dict[int, list[dict]] = {}
    for product, extra in products:
        product_id = int(product.id)
        token = token_by_product.get(product_id, "")
        candidates: dict[str, dict] = {}
        product_manufacturer = (extra.manufacturer if extra else "") or ""
        for source in exact_goods_sources_by_product.get(product_id, []):
            key = str(source.get("sourceMatchKey") or "")
            if key in excluded_keys or key in candidates:
                continue
            source_manufacturer_norm = normalize_manufacturer_text(source.get("sourceManufacturer") or "")
            product_manufacturer_norm = normalize_manufacturer_text(product_manufacturer)
            manufacturers_match = bool(
                source_manufacturer_norm
                and product_manufacturer_norm
                and _manufacturer_match(source_manufacturer_norm, product_manufacturer_norm)
            )
            manufacturer_mismatch = bool(source_manufacturer_norm and product_manufacturer_norm and not manufacturers_match)
            candidate = _product_catalog_candidate_payload(
                product,
                extra,
                source,
                (
                    "exact",
                    manufacturer_mismatch,
                    100.0,
                    {
                        "nameScore": 100,
                        "matchedFields": 0,
                        "sharedFields": [],
                        "missingOnSource": [],
                        "missingOnInternal": [],
                        "conflicts": [],
                        "sourceManufacturerNormalized": source_manufacturer_norm,
                        "internalManufacturerNormalized": product_manufacturer_norm,
                        "goodsIdExact": True,
                    },
                ),
            )
            candidate["matchType"] = "goods_id_candidate"
            candidate["classification"] = "manual_review"
            candidate["manualSuggestion"]["goodsIdExact"] = True
            candidates[key] = candidate

        for source in source_rows_by_product.get(product_id, []):
            if str(source.get("sourceMatchKey") or "") in excluded_keys:
                continue
            source_name = str(source.get("sourceName") or "")
            level = _manual_candidate_level(
                source_name=source_name,
                source_manufacturer=str(source.get("sourceManufacturer") or ""),
                product_name=product.name,
                product_manufacturer=(extra.manufacturer if extra else "") or "",
            )
            if level is None:
                continue
            candidate = _product_catalog_candidate_payload(product, extra, source, level)
            key = str(candidate.get("sourceMatchKey") or "")
            previous = candidates.get(key)
            if previous is None or float(previous.get("confidence") or 0) < float(candidate.get("confidence") or 0):
                candidates[key] = candidate
        tier_rank = {"exact": 0, "characteristics": 1, "medium": 2, "fuzzy": 3}
        out[product_id] = sorted(
            candidates.values(),
            key=lambda item: (
                0 if (item.get("manualSuggestion") or {}).get("goodsIdExact") else 1,
                tier_rank.get(str(item.get("matchLevel") or ""), 9),
                -float(item.get("confidence") or 0),
                -float(((item.get("manualSuggestion") or {}).get("nameScore")) or 0),
                str(item.get("sourceMatchKey") or ""),
            ),
        )[:limit_per_product]
    return out


def _product_catalog_search_external_product_ids(db: Session, *, platforms: list[str], q: str) -> set[int]:
    query = q.strip()
    if not query:
        return set()
    like = f"%{query}%"
    rows = db.execute(
        select(CompetitorCodeMapping.our_product_id)
        .where(CompetitorCodeMapping.platform.in_(platforms))
        .where(CompetitorCodeMapping.status == "mapped")
        .where(CompetitorCodeMapping.our_product_id.is_not(None))
        .where(
            or_(
                CompetitorCodeMapping.source_external_key.ilike(like),
                CompetitorCodeMapping.source_name.ilike(like),
                CompetitorCodeMapping.source_manufacturer.ilike(like),
                CompetitorCodeMapping.source_match_key.ilike(like),
            )
        )
    ).scalars()
    return {int(item) for item in rows if item is not None}


def _product_catalog_mapped_exists(platforms: list[str]):
    mapped_exists = exists(
        select(1)
        .select_from(CompetitorCodeMapping)
        .where(CompetitorCodeMapping.status == "mapped")
        .where(CompetitorCodeMapping.platform.in_(platforms))
        .where(CompetitorCodeMapping.our_product_id == Product.id)
    )
    if "provisor" in platforms:
        return mapped_exists | Product.provisor_goods_id.is_not(None)
    return mapped_exists


def _product_catalog_review_exists(platforms: list[str]):
    return exists(
        select(1)
        .select_from(CompetitorCodeMapping)
        .where(CompetitorCodeMapping.status == "review")
        .where(CompetitorCodeMapping.platform.in_(platforms))
        .where(CompetitorCodeMapping.our_product_id == Product.id)
    )


def global_unmapped_product_condition():
    """The product catalog's global unmapped predicate, including Provisor goods IDs."""
    platforms = _product_catalog_platforms("all")
    return ~_product_catalog_mapped_exists(platforms) & ~_product_catalog_review_exists(platforms)


def _product_catalog_format_product_exists(price_format_id: int | None):
    if price_format_id is None:
        return None
    return exists(
        select(1)
        .select_from(CalculatedPrice)
        .join(PriceList, PriceList.id == CalculatedPrice.price_list_id)
        .where(PriceList.price_format_id == price_format_id)
        .where(CalculatedPrice.product_id == Product.id)
    )


def _product_catalog_resolve_price_format_id(db: Session, format_code: str) -> int | None:
    code = str(format_code or "").strip()
    if not code:
        return None
    return db.scalar(select(PriceFormat.id).where(PriceFormat.code == code))


def _product_catalog_stock_scope_metadata(
    db: Session,
    *,
    branch_id: str,
    all_branches: bool,
    include_legacy_stock: bool,
) -> dict:
    status_stmt = select(ReferenceUpdateStatus).where(ReferenceUpdateStatus.data_type == "stock")
    if not all_branches:
        status_stmt = status_stmt.where(ReferenceUpdateStatus.branch_id == branch_id)
    statuses = db.scalars(status_stmt.order_by(ReferenceUpdateStatus.branch_id)).all()
    status_by_branch = {str(row.branch_id): row for row in statuses}

    branch_stmt = select(BranchStock.branch_id).where(BranchStock.stock > 0).distinct()
    if not all_branches:
        branch_stmt = branch_stmt.where(BranchStock.branch_id == branch_id)
    positive_branches = sorted(str(value) for value in db.scalars(branch_stmt) if value)
    legacy_branches = [
        value
        for value in positive_branches
        if status_by_branch.get(value) is None or status_by_branch[value].active_stock_snapshot_id is None
    ]
    snapshots: list[dict] = []
    carried_total = 0
    for status in statuses:
        if not status.active_stock_snapshot_id:
            continue
        snapshot = db.get(StockSnapshot, int(status.active_stock_snapshot_id))
        if snapshot is None:
            continue
        try:
            metadata = json.loads(snapshot.metadata_json or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        carried = int(metadata.get("carried_forward_product_count") or 0) if isinstance(metadata, dict) else 0
        carried_total += carried
        effective = status.stock_effective_date or snapshot.effective_date
        snapshots.append({
            "branchId": str(status.branch_id),
            "snapshotId": int(snapshot.id),
            "sourceType": str(status.active_source_type or snapshot.source_type or ""),
            "effectiveDate": effective.isoformat() if effective else None,
            "ageDays": (now_kz_naive().date() - effective).days if effective else None,
            "publishedAt": snapshot.published_at.isoformat() if snapshot.published_at else None,
            "carriedForwardProductCount": carried,
        })
    return {
        "scope": "all_branches" if all_branches else "branch",
        "branchId": None if all_branches else branch_id,
        "activeSnapshots": snapshots,
        "legacyStockIncluded": bool(include_legacy_stock and legacy_branches),
        "legacyBranches": legacy_branches if include_legacy_stock else [],
        "excludedLegacyBranches": [] if include_legacy_stock else legacy_branches,
        "carriedForwardProductCount": carried_total,
    }


def _product_catalog_provisor_goods_mapping_payload(product: Product) -> dict:
    external = str(product.provisor_goods_id or "")
    match_key = source_match_key(platform="provisor", source_external_key=external)
    return {
        "id": None,
        "mappingId": None,
        "platform": "provisor",
        "sourceKey": match_key,
        "sourceMatchKey": match_key,
        "externalId": external,
        "sourceExternalKey": external,
        "externalName": "",
        "sourceName": "",
        "externalManufacturer": "",
        "sourceManufacturer": "",
        "status": "mapped",
        "confidence": 100.0,
        "matchType": "provisor_goods_id",
    }


def list_product_catalog_code_mappings(
    *,
    db: Session,
    platform: str = "all",
    q: str = "",
    status: str = "all",
    page: int = 1,
    limit: int = 50,
    include_candidates: bool = True,
    format_code: str = "",
    task_scope: str = "all",
    assignee_user_id: int | None = None,
    assortment: str = "all",
    branch_id: str = "",
    all_branches: bool = False,
    include_legacy_stock: bool = True,
) -> dict:
    platforms = _product_catalog_platforms(platform)
    status = status if status in {"all", "mapped", "review", "unmapped"} else "all"
    page = max(1, int(page or 1))
    limit = max(1, min(int(limit or 50), 200))
    assortment = assortment if assortment in {"all", "active"} else "all"
    price_format = db.scalar(select(PriceFormat).where(PriceFormat.code == str(format_code or "").strip())) if format_code else None
    price_format_id = int(price_format.id) if price_format is not None else None
    scoped_branch_id = canonical_branch_id(branch_id) if branch_id else ""
    stock_all_branches = bool(all_branches or not scoped_branch_id)
    if assortment == "active" and price_format is not None:
        scoped_branch_id = canonical_branch_id(
            str(getattr(price_format, "reference_branch_id", "") or "").strip()
            or str(price_format.branch or "").strip()
        )
        stock_all_branches = False
    if assortment == "active" and not stock_all_branches and not scoped_branch_id:
        raise ValueError("branch_id is required for active assortment")
    format_product_exists = _product_catalog_format_product_exists(price_format_id) if assortment == "all" else None
    assigned_ids = (
        [int(item.price_list.id) for item in get_assigned_competitor_price_lists(db=db, price_format_id=price_format_id)]
        if price_format_id is not None
        else None
    )
    mapped_exists = _product_catalog_mapped_exists(platforms)
    review_exists = _product_catalog_review_exists(platforms)
    global_unmapped = global_unmapped_product_condition()
    current_stock = current_positive_stock_by_product_subquery(
        branch_id=scoped_branch_id,
        all_branches=stock_all_branches,
        active_snapshot_only=assortment == "active",
        include_legacy_stock=include_legacy_stock,
    )
    stock_region_count = func.coalesce(current_stock.c.stock_region_count, 0)
    current_stock_qty = func.coalesce(current_stock.c.current_stock_qty, 0)
    is_stock_priority = current_stock.c.product_id.is_not(None)
    is_global_platform = set(platforms) == SUPPORTED_PLATFORMS
    unmapped_condition = global_unmapped if is_global_platform else ~mapped_exists & ~review_exists
    task_filter = None
    if task_scope == "my":
        task_filter = exists(select(1).where(
            ManualMatchingAssignment.product_id == Product.id,
            ManualMatchingAssignment.assigned_user_id == assignee_user_id,
            ManualMatchingAssignment.status == "active",
        )) & global_unmapped
    elif task_scope == "user":
        task_filter = exists(select(1).where(
            ManualMatchingAssignment.product_id == Product.id,
            ManualMatchingAssignment.assigned_user_id == assignee_user_id,
        ))
    elif task_scope == "unassigned":
        task_filter = ~exists(select(1).where(ManualMatchingAssignment.product_id == Product.id)) & global_unmapped

    external_product_ids = _product_catalog_search_external_product_ids(db, platforms=platforms, q=q)
    search = q.strip()
    product_filter = None
    if search:
        like = f"%{search}%"
        product_filter = or_(
            Product.code.ilike(like),
            Product.name.ilike(like),
            ProductExtra.manufacturer.ilike(like),
            Product.id.in_(external_product_ids) if external_product_ids else literal(False),
        )

    scope_stmt = select(Product.id.label("product_id")).select_from(Product).outerjoin(
        ProductExtra, ProductExtra.product_id == Product.id
    )
    if assortment == "active":
        scope_stmt = scope_stmt.join(current_stock, current_stock.c.product_id == Product.id)
    if format_product_exists is not None:
        scope_stmt = scope_stmt.where(format_product_exists)
    if task_filter is not None:
        scope_stmt = scope_stmt.where(task_filter)
    scoped_products = scope_stmt.distinct().cte("scoped_product_catalog")
    scoped_join = Product.id == scoped_products.c.product_id
    base_count_stmt = (
        select(func.count())
        .select_from(scoped_products)
        .join(Product, scoped_join)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
    )
    mapped_count_stmt = base_count_stmt.where(mapped_exists)
    review_count_stmt = base_count_stmt.where(~mapped_exists, review_exists)
    total_products = int(db.scalar(base_count_stmt) or 0)
    mapped_products = int(db.scalar(mapped_count_stmt) or 0)
    review_products = int(db.scalar(review_count_stmt) or 0)
    unmapped_products = max(0, total_products - mapped_products - review_products)

    duplicate_goods_ids = (
        select(Product.provisor_goods_id.label("goods_id"))
        .where(Product.provisor_goods_id.is_not(None))
        .group_by(Product.provisor_goods_id)
        .having(func.count(Product.id) > 1)
        .subquery("duplicate_provisor_goods_ids")
    )
    is_ambiguous_provisor = Product.provisor_goods_id.in_(select(duplicate_goods_ids.c.goods_id))

    product_stmt = (
        select(
            Product,
            ProductExtra,
            unmapped_condition.label("is_unmapped"),
            is_stock_priority.label("is_stock_priority"),
            stock_region_count.label("stock_region_count"),
            current_stock_qty.label("current_stock_qty"),
            is_ambiguous_provisor.label("is_ambiguous_provisor"),
        )
        .join(scoped_products, scoped_products.c.product_id == Product.id)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .outerjoin(current_stock, current_stock.c.product_id == Product.id)
        .order_by(
            is_stock_priority.desc(),
            stock_region_count.desc(),
            current_stock_qty.desc(),
            Product.code.asc(),
        )
    )
    count_stmt = base_count_stmt
    if product_filter is not None:
        product_stmt = product_stmt.where(product_filter)
        count_stmt = count_stmt.where(product_filter)
    if status == "mapped":
        product_stmt = product_stmt.where(mapped_exists)
        count_stmt = count_stmt.where(mapped_exists)
    elif status == "review":
        product_stmt = product_stmt.where(~mapped_exists).where(review_exists)
        count_stmt = count_stmt.where(~mapped_exists).where(review_exists)
    elif status == "unmapped":
        product_stmt = product_stmt.where(unmapped_condition)
        count_stmt = count_stmt.where(unmapped_condition)

    filtered_total = int(db.scalar(count_stmt) or 0)
    page_count = (filtered_total + limit - 1) // limit if filtered_total else 0
    if page_count and page > page_count:
        page = page_count
    product_rows = db.execute(product_stmt.limit(limit).offset((page - 1) * limit)).all()
    product_ids = [int(row[0].id) for row in product_rows]
    assignments_by_product = {}
    if product_ids:
        assignments_by_product = {
            row.product_id: row for row in db.scalars(select(ManualMatchingAssignment).where(
                ManualMatchingAssignment.product_id.in_(product_ids),
            ))
        }

    mappings_by_product: dict[int, list[dict]] = {product_id: [] for product_id in product_ids}
    if product_ids:
        for row in db.execute(
            select(CompetitorCodeMapping)
            .where(CompetitorCodeMapping.platform.in_(platforms))
            .where(CompetitorCodeMapping.status == "mapped")
            .where(CompetitorCodeMapping.our_product_id.in_(product_ids))
            .order_by(CompetitorCodeMapping.platform.asc(), CompetitorCodeMapping.source_external_key.asc())
        ).scalars():
            mappings_by_product.setdefault(int(row.our_product_id), []).append(_product_catalog_mapping_payload(row))

    rows: list[dict] = []
    for product, extra, is_unmapped, stock_priority, region_count, stock_qty, is_ambiguous in product_rows:
        product_id = int(product.id)
        mappings = list(mappings_by_product.get(product_id, []))
        if "provisor" in platforms and product.provisor_goods_id is not None:
            mappings.insert(0, _product_catalog_provisor_goods_mapping_payload(product))
        row_status = "unmapped" if is_unmapped else "mapped" if mappings else "review"
        rows.append(
            {
                "productId": product_id,
                "sku": product.code,
                "name": product.name,
                "manufacturer": (extra.manufacturer if extra else "") or "",
                "platform": "all" if len(platforms) > 1 else platforms[0],
                "mappings": mappings,
                "mappingCount": len(mappings),
                "status": row_status,
                "reviewCandidates": [],
                "candidates": [],
                "bestCandidate": None,
                "assignedUserId": assignments_by_product[product_id].assigned_user_id if product_id in assignments_by_product else None,
                "assignmentStatus": assignments_by_product[product_id].status if product_id in assignments_by_product else None,
                "isStockPriority": bool(stock_priority),
                "stockRegionCount": int(region_count or 0),
                "currentStockQty": float(stock_qty or 0),
                "ambiguousProvisorIdentity": bool(is_ambiguous),
            }
        )

    metrics = {
        "platform": "all" if len(platforms) > 1 else platforms[0],
        "total": total_products,
        "mapped": mapped_products,
        "review": review_products,
        "unmapped": unmapped_products,
        "rejected": 0,
        "noCandidates": unmapped_products,
        "coveragePercent": round((mapped_products / total_products) * 100, 2) if total_products else 0,
        "mappingCoveragePercent": round((mapped_products / total_products) * 100, 2) if total_products else 0,
    }
    source_platforms = sorted(SUPPORTED_PLATFORMS)
    coverage_columns = [
        base_count_stmt.where(_product_catalog_mapped_exists([source_platform]))
        .scalar_subquery()
        .label(f"{source_platform}_mapped")
        for source_platform in source_platforms
    ]
    coverage_columns.append(
        base_count_stmt.where(is_ambiguous_provisor).scalar_subquery().label("ambiguous_provisor_products")
    )
    coverage_row = db.execute(select(*coverage_columns)).one()
    source_coverage = []
    for index, source_platform in enumerate(source_platforms):
        source_count = int(coverage_row[index] or 0)
        source_coverage.append({
            "platform": source_platform,
            "total": total_products,
            "mapped": source_count,
            "coveragePercent": round((source_count / total_products) * 100, 2) if total_products else 0,
            "definition": "confirmed_product_mapping",
        })
    ambiguous_provisor_products = int(coverage_row[len(source_platforms)] or 0)
    stock_scope = _product_catalog_stock_scope_metadata(
        db,
        branch_id=scoped_branch_id,
        all_branches=stock_all_branches,
        include_legacy_stock=include_legacy_stock,
    ) if assortment == "active" else None
    return {
        "items": rows,
        "metrics": [metrics],
        "sourceCoverage": source_coverage,
        "ambiguousProvisorProductCount": ambiguous_provisor_products,
        "assortment": assortment,
        "stockScope": stock_scope,
        "pagination": {"page": page, "pageSize": limit, "total": filtered_total, "pageCount": page_count},
        "platforms": platforms,
    }


def product_catalog_candidates_for_product(
    *,
    db: Session,
    product_id: int,
    platform: str = "all",
    format_code: str = "",
    dictionary: bool = False,
    limit: int = PRODUCT_CATALOG_CANDIDATE_LIMIT,
) -> list[dict]:
    platforms = _product_catalog_platforms(platform)
    limit = max(1, min(int(limit or PRODUCT_CATALOG_CANDIDATE_LIMIT), 50))
    price_format_id = _product_catalog_resolve_price_format_id(db, format_code)
    format_product_exists = _product_catalog_format_product_exists(price_format_id)
    assigned_ids = (
        [int(item.price_list.id) for item in get_assigned_competitor_price_lists(db=db, price_format_id=price_format_id)]
        if price_format_id is not None
        else None
    )
    product_stmt = (
        select(Product, ProductExtra)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .where(Product.id == int(product_id))
    )
    if format_product_exists is not None:
        product_stmt = product_stmt.where(format_product_exists)
    row = db.execute(product_stmt).first()
    if row is None:
        return []
    product, extra = row
    candidates = _product_catalog_source_candidates_for_products(
        db,
        products=[(product, extra)],
        platforms=platforms,
        assigned_ids=assigned_ids,
        limit_per_product=limit,
        dictionary=dictionary,
    )
    return candidates.get(int(product.id), [])


def product_catalog_product_for_candidates(
    *, db: Session, product_id: int, format_code: str = ""
) -> tuple[Product, ProductExtra | None] | None:
    """Load the internal product using the same current-format eligibility rule."""

    price_format_id = _product_catalog_resolve_price_format_id(db, format_code)
    format_product_exists = _product_catalog_format_product_exists(price_format_id)
    stmt = (
        select(Product, ProductExtra)
        .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
        .where(Product.id == int(product_id))
    )
    if format_product_exists is not None:
        stmt = stmt.where(format_product_exists)
    return db.execute(stmt).first()


def auto_match_product_catalog_code_mappings(
    *,
    db: Session,
    platform: str = "all",
    limit: int = 100,
    created_by: str = "",
) -> dict:
    platforms = _product_catalog_platforms(platform)
    limit = max(1, min(int(limit or 100), 500))
    mapped_exists = _product_catalog_mapped_exists(platforms)
    product_rows = (
        db.execute(
            select(Product, ProductExtra)
            .outerjoin(ProductExtra, ProductExtra.product_id == Product.id)
            .where(~mapped_exists)
            .order_by(Product.code.asc())
            .limit(limit)
        )
        .all()
    )
    candidates_by_product = _product_catalog_source_candidates_for_products(db, products=product_rows, platforms=platforms, limit_per_product=1)
    protected_sources = set(db.execute(select(
        CompetitorCodeMapping.platform, CompetitorCodeMapping.source_match_key,
    ).where(
        CompetitorCodeMapping.platform == "provisor",
        identity_in(db, CompetitorCodeMapping.source_match_key, {
            candidate["sourceMatchKey"]
            for candidates in candidates_by_product.values()
            for candidate in candidates
            if candidate.get("sourceMatchKey")
        }),
        CompetitorCodeMapping.status.in_(("mapped", "rejected")),
    )))
    created = 0
    reviewed = 0
    for product, _extra in product_rows:
        reviewed += 1
        candidate = (candidates_by_product.get(int(product.id)) or [None])[0]
        if not candidate or candidate.get("classification") != "auto_match":
            continue
        platform = str(candidate.get("platform") or platforms[0])
        if (platform, candidate.get("sourceMatchKey")) in protected_sources:
            continue
        if platform == "provisor" and identifying_goods_id(
            candidate.get("sourceExternalKey"), candidate.get("sourceName"),
        ) is None:
            continue
        row = upsert_code_mapping(
            db=db,
            platform=str(candidate.get("platform") or platforms[0]),
            product=product,
            source_payload={
                "source_external_key": candidate.get("sourceExternalKey"),
                "source_match_key": candidate.get("sourceMatchKey"),
                "source_name": candidate.get("sourceName"),
                "source_manufacturer": candidate.get("sourceManufacturer"),
                "source_dosage_form": candidate.get("sourceDosageForm"),
                "source_normalized_name": candidate.get("sourceNormalizedName"),
            },
            status="mapped",
            confidence=float(candidate.get("confidence") or 100),
            created_by=created_by,
        )
        apply_mapping_to_matching_items(db=db, mapping=row, product=product, clear=False)
        created += 1
    db.commit()
    return {"status": "ok", "reviewedProducts": reviewed, "createdMappings": created, "platforms": platforms}


def list_code_mappings(
    *,
    db: Session,
    platform: str,
    price_format_id: int | None = None,
    status: str = "all",
    source_q: str = "",
    product_q: str = "",
    limit: int = 200,
) -> dict:
    platform = platform_from_value(platform)
    status = status if status in {"all", "mapped", "unmapped", "rejected"} else "all"
    limit = max(1, min(int(limit or 200), 1000))
    stmt = (
        select(CompetitorPriceListItem, CompetitorPriceList)
        .join(CompetitorPriceList, CompetitorPriceList.id == CompetitorPriceListItem.price_list_id)
        .where(CompetitorPriceList.source_type == platform)
        .order_by(CompetitorPriceListItem.id.desc())
        .limit(limit * 5)
    )
    if price_format_id is not None:
        assigned_ids = [int(item.price_list.id) for item in get_assigned_competitor_price_lists(db=db, price_format_id=price_format_id)]
        stmt = stmt.where(CompetitorPriceList.id.in_(assigned_ids))
    source_like = f"%{source_q.strip()}%" if source_q.strip() else ""
    if source_like:
        source_conditions = [
            CompetitorPriceListItem.name.ilike(source_like),
            CompetitorPriceListItem.raw_name.ilike(source_like),
            CompetitorPriceListItem.distributor_goods_name.ilike(source_like),
            CompetitorPriceListItem.raw_manufacturer.ilike(source_like),
            CompetitorPriceListItem.distributor_goods_id.ilike(source_like),
        ]
        if platform == "provisor" and source_q.strip().isdigit():
            source_conditions.append(CompetitorPriceListItem.provisor_goods_id == int(source_q.strip()))
        stmt = stmt.where(
            or_(*source_conditions)
        )
    item_rows = db.execute(stmt).all()
    keys = [source_match_key_for_item(platform, item) for item, _ in item_rows]
    mappings_by_key = {}
    if keys:
        mappings_by_key = {
            row.source_match_key: row
            for row in db.execute(
                select(CompetitorCodeMapping)
                .where(CompetitorCodeMapping.platform == platform)
                .where(CompetitorCodeMapping.source_match_key.in_(keys))
            ).scalars().all()
        }
    product_ids = [row.our_product_id for row in mappings_by_key.values() if row.our_product_id]
    product_ids.extend([item.product_id for item, _ in item_rows if item.product_id])
    products = {}
    extras = {}
    if product_ids:
        for product, extra in db.execute(
            select(Product, ProductExtra)
            .join(ProductExtra, ProductExtra.product_id == Product.id, isouter=True)
            .where(Product.id.in_(list({int(x) for x in product_ids if x})))
        ).all():
            products[int(product.id)] = product
            extras[int(product.id)] = extra
    out: list[dict] = []
    seen_keys: set[str] = set()
    product_search = product_q.strip().casefold()
    for item, price_list in item_rows:
        key = source_match_key_for_item(platform, item)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        mapping = mappings_by_key.get(key)
        product_id = mapping.our_product_id if mapping and mapping.our_product_id else item.product_id
        product = products.get(int(product_id)) if product_id else None
        extra = extras.get(int(product_id)) if product_id else None
        item_status = _status_for_item(item, mapping)
        if status != "all" and item_status != status:
            continue
        if product_search and not any(
            product_search in str(value or "").casefold()
            for value in [product.code if product else "", product.name if product else "", extra.manufacturer if extra else ""]
        ):
            continue
        source_payload = mapping_source_payload(platform, item)
        out.append(
            {
                "itemId": item.id,
                "priceListId": price_list.id,
                "priceListName": price_list.display_name or price_list.supplier or price_list.source_key,
                "platform": platform,
                "status": item_status,
                "mappingId": mapping.id if mapping else None,
                "matchType": item.match_type or "",
                "matchedSku": item.matched_sku or "",
                "sourcePrice": float(item.distributor_price) if item.distributor_price is not None else None,
                **{
                    "sourceExternalKey": source_payload["source_external_key"],
                    "sourceMatchKey": source_payload["source_match_key"],
                    "sourceName": source_payload["source_name"],
                    "sourceManufacturer": source_payload["source_manufacturer"],
                    "sourceDosageForm": source_payload["source_dosage_form"],
                    "sourceNormalizedName": source_payload["source_normalized_name"],
                },
                **_product_payload(product, extra),
            }
        )
        if len(out) >= limit:
            break
    metrics = [_coverage_for_platform(db, item, price_format_id) for item in ("provisor", "vidman")]
    return {"items": out, "metrics": metrics}


def search_competitor_items_for_mapping(
    *,
    db: Session,
    platform: str,
    price_format_id: int | None = None,
    q: str,
    limit: int = 30,
) -> list[dict]:
    platform = platform_from_value(platform)
    query = str(q or "").strip()
    if not query:
        return []
    limit = max(1, min(int(limit or 30), 100))
    assigned_ids = (
        [int(item.price_list.id) for item in get_assigned_competitor_price_lists(db=db, price_format_id=price_format_id)]
        if price_format_id is not None
        else None
    )
    if assigned_ids == []:
        return []

    item = CompetitorPriceListItem
    price_list = CompetitorPriceList
    identity_expr = (
        func.coalesce(cast(item.provisor_goods_id, String), item.distributor_goods_id, cast(item.id, String))
        if platform == "provisor"
        else func.coalesce(item.distributor_goods_id, cast(item.id, String))
    )
    external_expr = (
        func.coalesce(cast(item.provisor_goods_id, String), item.distributor_goods_id)
        if platform == "provisor"
        else item.distributor_goods_id
    )

    def run_stage(condition) -> list[dict]:
        row_number = func.row_number().over(
            partition_by=identity_expr,
            order_by=(desc(price_list.price_date), desc(item.id)),
        ).label("rn")
        stmt = (
            select(
                item.id.label("item_id"),
                item.price_list_id.label("price_list_id"),
                item.provisor_goods_id.label("provisor_goods_id"),
                item.distributor_goods_id.label("distributor_goods_id"),
                item.name.label("name"),
                item.raw_name.label("raw_name"),
                item.distributor_goods_name.label("distributor_goods_name"),
                item.raw_manufacturer.label("raw_manufacturer"),
                item.parsed_form.label("parsed_form"),
                item.normalized_name.label("normalized_name"),
                item.distributor_price.label("distributor_price"),
                item.match_type.label("match_type"),
                item.matched_sku.label("matched_sku"),
                item.product_id.label("product_id"),
                price_list.id.label("pl_id"),
                price_list.display_name.label("pl_display_name"),
                price_list.supplier.label("pl_supplier"),
                price_list.source_key.label("pl_source_key"),
                external_expr.label("source_external_key"),
                row_number,
            )
            .select_from(item)
            .join(price_list, price_list.id == item.price_list_id)
            .where(price_list.source_type == platform)
            .where(condition)
        )
        if assigned_ids is not None:
            stmt = stmt.where(price_list.id.in_(assigned_ids))
        ranked = stmt.subquery()
        rows = db.execute(
            select(ranked)
            .where(ranked.c.rn == 1)
            .order_by(desc(ranked.c.item_id))
            .limit(limit)
        ).mappings().all()
        return [_search_row_to_code_mapping_payload(platform, row) for row in rows]

    if platform == "provisor" and query.isdigit():
        return run_stage(item.provisor_goods_id == int(query))

    normalized_query = normalize_mapping_text(query)
    prefix = f"{query}%"
    normalized_prefix = f"{normalized_query}%"
    contains = f"%{query}%"
    normalized_contains = f"%{normalized_query}%"
    stages = [
        or_(
            item.name.ilike(prefix),
            item.raw_name.ilike(prefix),
            item.distributor_goods_name.ilike(prefix),
            item.normalized_name.ilike(normalized_prefix) if normalized_query else literal(False),
        ),
        or_(
            item.name.ilike(contains),
            item.raw_name.ilike(contains),
            item.distributor_goods_name.ilike(contains),
            item.raw_manufacturer.ilike(contains),
            item.distributor_goods_id.ilike(contains),
            item.normalized_name.ilike(normalized_contains) if normalized_query else literal(False),
        ),
    ]
    for condition in stages:
        results = run_stage(condition)
        if results:
            return results
    return []


def _search_row_to_code_mapping_payload(platform: str, row) -> dict:
    source_external_key = str(row["source_external_key"] or "").strip() or None
    source_name = row["raw_name"] or row["name"] or row["distributor_goods_name"] or ""
    source_manufacturer = row["raw_manufacturer"] or ""
    source_payload = {
        "source_external_key": source_external_key,
        "source_match_key": source_match_key(
            platform=platform,
            source_external_key=source_external_key,
            source_name=source_name,
            source_manufacturer=source_manufacturer,
        ),
        "source_name": source_name,
        "source_manufacturer": source_manufacturer,
        "source_dosage_form": row["parsed_form"] or "",
        "source_normalized_name": row["normalized_name"] or normalize_mapping_text(source_name),
    }
    return {
        "itemId": int(row["item_id"]),
        "priceListId": int(row["price_list_id"]),
        "priceListName": row["pl_display_name"] or row["pl_supplier"] or row["pl_source_key"] or "",
        "platform": platform,
        "status": "mapped" if row["product_id"] else "unmapped",
        "mappingId": None,
        "matchType": row["match_type"] or "",
        "matchedSku": row["matched_sku"] or "",
        "sourcePrice": float(row["distributor_price"]) if row["distributor_price"] is not None else None,
        "sourceExternalKey": source_payload["source_external_key"],
        "sourceMatchKey": source_payload["source_match_key"],
        "sourceName": source_payload["source_name"],
        "sourceManufacturer": source_payload["source_manufacturer"],
        "sourceDosageForm": source_payload["source_dosage_form"],
        "sourceNormalizedName": source_payload["source_normalized_name"],
        "productId": int(row["product_id"]) if row["product_id"] else None,
        "ourProductId": int(row["product_id"]) if row["product_id"] else None,
        "ourSku": "",
        "ourName": "",
        "ourManufacturer": "",
    }


def upsert_code_mapping(
    *,
    db: Session,
    platform: str,
    product: Product | None,
    source_payload: dict,
    status: str = "mapped",
    confidence: float | None = 100,
    created_by: str = "",
) -> CompetitorCodeMapping:
    platform = platform_from_value(platform)
    status = status if status in {"mapped", "review", "unmapped", "rejected"} else "mapped"
    key = source_payload.get("source_match_key") or source_match_key(
        platform=platform,
        source_external_key=source_payload.get("source_external_key"),
        source_name=source_payload.get("source_name"),
        source_manufacturer=source_payload.get("source_manufacturer"),
    )
    row = (
        db.execute(
            select(CompetitorCodeMapping)
            .where(CompetitorCodeMapping.platform == platform)
            .where(CompetitorCodeMapping.source_match_key == str(key))
        )
        .scalars()
        .first()
    )
    if row is None:
        row = CompetitorCodeMapping(platform=platform, source_match_key=str(key), created_at=datetime.utcnow())
        db.add(row)
    row.source_external_key = source_payload.get("source_external_key")
    row.source_match_key = str(key)
    row.source_name = str(source_payload.get("source_name") or "")
    row.source_manufacturer = str(source_payload.get("source_manufacturer") or "")
    row.source_dosage_form = str(source_payload.get("source_dosage_form") or "")
    row.source_normalized_name = str(source_payload.get("source_normalized_name") or normalize_mapping_text(row.source_name))
    row.our_product_id = product.id if product and status in {"mapped", "review"} else None
    row.our_sku = product.code if product and status in {"mapped", "review"} else ""
    row.status = status
    row.confidence = Decimal(str(confidence)) if confidence is not None and status in {"mapped", "review"} else None
    row.approved_at = datetime.utcnow() if status == "mapped" else None
    row.updated_at = datetime.utcnow()
    row.created_by = created_by
    return row


def _primary_owners(db: Session, goods_ids: set[int]) -> dict[int, int | None]:
    if not goods_ids:
        return {}
    return {
        goods_id: product_id if count == 1 else None
        for goods_id, product_id, count in db.execute(
            select(Product.provisor_goods_id, func.min(Product.id), func.count(Product.id))
            .where(identity_in(db, Product.provisor_goods_id, goods_ids))
            .group_by(Product.provisor_goods_id)
        )
    }


def apply_mapping_to_matching_items(
    *,
    db: Session,
    mapping: CompetitorCodeMapping,
    product: Product | None,
    clear: bool = False,
) -> int:
    platform = platform_from_value(mapping.platform)
    item = CompetitorPriceListItem
    goods_id = (
        provisor_goods_id_from_mapping_keys(
            source_external_key=mapping.source_external_key,
            source_match_key_value=mapping.source_match_key,
        )
        if platform == "provisor"
        else None
    )
    product_id = int(product.id) if product is not None else int(mapping.our_product_id or 0) or None

    def log_timing(stage: str, elapsed_sec: float, affected_rows: int | None = None) -> None:
        logger.info(
            "[MAPPING_CONFIRM_TIMING] stage=%s elapsed_sec=%.6f platform=%s product_id=%s goods_id=%s affected_rows=%s",
            stage,
            elapsed_sec,
            platform,
            product_id,
            goods_id,
            affected_rows,
        )

    external_key = str(mapping.source_external_key or "").strip()
    if platform == "provisor":
        match_goods = re.fullmatch(r"provisor:(\d+)", str(mapping.source_match_key or ""))
        if external_key.isdigit() and match_goods and int(external_key) != int(match_goods.group(1)):
            raise ValueError("conflicting Provisor goodsId values in source identity")
    key = str(mapping.source_match_key or "")
    if platform == "provisor" and key.startswith(CATALOG_PREFIX):
        return 0
    row_match = re.match(rf"^{ROW_PREFIX}(\d+):(\d+):", key) if platform == "provisor" else None
    if row_match:
        price_list_id, item_id = map(int, row_match.groups())
        identity_condition = and_(
            item.price_list_id == price_list_id, item.id == item_id,
            row_mapping_key(item) == mapping.source_match_key,
        )
    elif platform == "provisor" and any(
        external_key == str(unknown_id) or mapping.source_match_key == f"provisor:{unknown_id}"
        for unknown_id in UNKNOWN_GOODS_IDS
    ):
        raise ValueError("A placeholder cannot be used as a global Provisor mapping key")
    elif goods_id is not None:
        identity_condition = item.provisor_goods_id == goods_id
    elif platform == "provisor":
        raise ValueError(
            "cannot update provisor matching items without goodsId, external key, or normalized source identity "
            "verified by a source row"
        )
    elif external_key:
        identity_condition = item.distributor_goods_id == external_key
    else:
        from ..competitor_matching import normalize_manufacturer_text

        key_match = re.fullmatch(
            rf"{re.escape(platform)}:name:(.*)\|manufacturer:(.*)",
            str(mapping.source_match_key or ""),
        )
        normalized_name = str(mapping.source_normalized_name or "").strip()
        normalized_manufacturer = normalize_manufacturer_text(mapping.source_manufacturer)
        if key_match:
            normalized_name = normalized_name or key_match.group(1)
            if not str(mapping.source_manufacturer or "").strip():
                normalized_manufacturer = key_match.group(2)
        if not normalized_name:
            raise ValueError(
                f"cannot update {platform} matching items without goodsId, external key, or normalized source identity"
            )
        identity_condition = and_(
            item.normalized_name == normalized_name,
            item.normalized_manufacturer == normalized_manufacturer,
        )

    source_scope = item.price_list_id.in_(
        select(CompetitorPriceList.id).where(CompetitorPriceList.source_type == platform)
    )
    is_mapping = not clear and product is not None and mapping.status == "mapped"
    if is_mapping and row_match:
        row_identity = db.execute(select(item.provisor_goods_id, item.name).where(source_scope, identity_condition)).one_or_none()
        scoped_goods_id = identifying_goods_id(*row_identity) if row_identity is not None else None
        if scoped_goods_id is not None:
            owners = _primary_owners(db, {scoped_goods_id})
            if scoped_goods_id in owners and owners[scoped_goods_id] != product.id:
                raise ValueError("Provisor Goods ID belongs to another SAP product")
    if is_mapping and platform == "provisor" and goods_id is not None:
        primary_owners = db.scalars(select(Product.id).where(Product.provisor_goods_id == goods_id).limit(2)).all()
        if primary_owners and primary_owners != [product.id]:
            raise ValueError("Provisor Goods ID belongs to another SAP product")
        target_match_key = str(mapping.source_match_key or source_match_key(platform="provisor", source_external_key=goods_id))
        values = {
            "product_id": product.id,
            "match_key": target_match_key,
            "match_type": "provisor_goods_id",
            "matched_sku": target_match_key,
            "match_score": mapping.confidence or 100,
        }
    elif is_mapping:
        values = {
            "product_id": product.id,
            "match_type": "manual_code_mapping",
            "match_key": mapping.source_match_key,
            "matched_sku": product.code,
            "match_score": mapping.confidence or 100,
        }
    else:
        values = {
            "product_id": None,
            "match_type": "manual_rejected" if mapping.status == "rejected" else "unmatched",
            "matched_sku": "",
            "match_score": None,
        }

    if row_match and clear:
        identity_condition = and_(identity_condition, item.match_key == key)
        values["match_key"] = ""

    changed_checks = [
        item.product_id.is_distinct_from(values["product_id"]),
        item.match_type.is_distinct_from(values["match_type"]),
        item.matched_sku.is_distinct_from(values["matched_sku"]),
        item.match_score.is_distinct_from(values["match_score"]),
    ]
    if "match_key" in values:
        changed_checks.append(item.match_key.is_distinct_from(values["match_key"]))
    changed_condition = or_(*changed_checks)
    target_condition = and_(source_scope, identity_condition, changed_condition)
    target_source_ids = [
        int(source_id)
        for source_id in db.execute(
            select(item.price_list_id).where(source_scope, identity_condition).group_by(item.price_list_id)
        ).scalars()
    ]
    acquire_transaction_write_locks(
        db,
        source_ids=target_source_ids,
        retry_timeout_seconds=0.0,
    )
    counter_refresh_started_at = time.perf_counter()
    # A goodsId-targeted Provisor row already satisfies the identity arm of the
    # matched-positive predicate. This update changes neither goodsId nor price,
    # so mapping, remapping, rejecting, and unmapping cannot change its counter.
    matched_positive_is_invariant = platform == "provisor" and goods_id is not None

    started_at = time.perf_counter()
    matched_before = (
        {}
        if matched_positive_is_invariant
        else dict(
            db.execute(
                select(item.price_list_id, func.count())
                .where(source_scope, identity_condition)
                .where(*matched_positive_item_filter())
                .group_by(item.price_list_id)
            ).all()
        )
    )
    log_timing("calculate_counter_delta_before", time.perf_counter() - started_at, len(matched_before))

    started_at = time.perf_counter()
    updated_price_list_ids = [
        int(price_list_id)
        for price_list_id in db.execute(
            update(item)
            .where(target_condition)
            .values(**values)
            .returning(item.price_list_id)
            .execution_options(synchronize_session=False)
        ).scalars()
    ]
    affected_rows = len(updated_price_list_ids)
    log_timing("update_competitor_price_list_items", time.perf_counter() - started_at, affected_rows)

    price_list_ids = set(updated_price_list_ids)
    if not price_list_ids:
        log_timing("calculate_counter_delta_after", 0.0, 0)
        log_timing("apply_counter_deltas", 0.0, 0)
        log_timing("refresh_price_list_item_counters", time.perf_counter() - counter_refresh_started_at, 0)
        return 0

    started_at = time.perf_counter()
    matched_after = (
        {}
        if matched_positive_is_invariant
        else dict(
            db.execute(
                select(item.price_list_id, func.count())
                .where(source_scope, identity_condition, item.price_list_id.in_(price_list_ids))
                .where(*matched_positive_item_filter())
                .group_by(item.price_list_id)
            ).all()
        )
    )
    log_timing("calculate_counter_delta_after", time.perf_counter() - started_at, len(matched_after))

    counter_deltas = (
        {}
        if matched_positive_is_invariant
        else {
            price_list_id: int(matched_after.get(price_list_id, 0) or 0)
            - int(matched_before.get(price_list_id, 0) or 0)
            for price_list_id in price_list_ids
        }
    )
    nonzero_deltas = {price_list_id: delta for price_list_id, delta in counter_deltas.items() if delta}
    started_at = time.perf_counter()
    counter_rows_updated = 0
    if nonzero_deltas:
        counter_result = db.execute(
            update(CompetitorPriceList)
            .where(CompetitorPriceList.id.in_(nonzero_deltas))
            .values(
                matched_positive_items_count=(
                    func.coalesce(CompetitorPriceList.matched_positive_items_count, 0)
                    + case(nonzero_deltas, value=CompetitorPriceList.id, else_=0)
                )
            )
            .execution_options(synchronize_session=False)
        )
        counter_rows_updated = int(counter_result.rowcount or 0)
    log_timing("apply_counter_deltas", time.perf_counter() - started_at, counter_rows_updated)
    log_timing(
        "refresh_price_list_item_counters",
        time.perf_counter() - counter_refresh_started_at,
        len(price_list_ids),
    )
    return affected_rows


def apply_manual_mappings_to_items(*, db: Session, price_list: CompetitorPriceList, items: list[CompetitorPriceListItem]) -> dict:
    if price_list.source_type not in SUPPORTED_PLATFORMS:
        return {"applied": 0, "rejected": 0, "productIds": set(), "itemIds": set()}
    if not items:
        return {"applied": 0, "rejected": 0, "productIds": set(), "itemIds": set()}
    keys = [source_match_key_for_item(price_list.source_type, item) for item in items]
    mappings = {
        row.source_match_key: row
        for row in db.execute(
            select(CompetitorCodeMapping)
            .where(CompetitorCodeMapping.platform == price_list.source_type)
            .where(identity_in(db, CompetitorCodeMapping.source_match_key, set(keys)))
        ).scalars().all()
    }
    goods_owners = {}
    has_scoped = False
    if price_list.source_type == "provisor":
        scoped = db.scalars(select(CompetitorCodeMapping).where(
            CompetitorCodeMapping.platform == "provisor",
            CompetitorCodeMapping.source_match_key.startswith(f"{ROW_PREFIX}{price_list.id}:"),
            CompetitorCodeMapping.status.in_(("mapped", "rejected")),
        ))
        mappings.update((row.source_match_key, row) for row in scoped)
        has_scoped = any(key.startswith(ROW_PREFIX) for key in mappings)
        goods_ids = {
            goods_id
            for key, mapping in mappings.items()
            if mapping.status == "mapped" and mapping.our_product_id is not None
            if (goods_id := provisor_goods_id_from_mapping_keys(source_match_key_value=key)) is not None
        }
        if has_scoped:
            goods_ids.update(
                goods_id for item in items
                if (goods_id := identifying_goods_id(item.provisor_goods_id, item.name)) is not None
                and row_mapping_key_for_item(item) in mappings
            )
        goods_owners = _primary_owners(db, goods_ids)
    products = {}
    product_ids = [row.our_product_id for row in mappings.values() if row.status == "mapped" and row.our_product_id]
    if product_ids:
        products = {
            int(row.id): row
            for row in db.scalars(select(Product).where(identity_in(db, Product.id, set(product_ids))))
        }
    applied = 0
    rejected = 0
    product_ids_applied: set[int] = set()
    item_ids_applied: set[int] = set()
    for item, key in zip(items, keys, strict=True):
        scoped_mapping = mappings.get(row_mapping_key_for_item(item)) if has_scoped else None
        mapping = scoped_mapping or mappings.get(key)
        if mapping is None:
            continue
        if mapping.status == "rejected":
            item.product_id = None
            item.matched_sku = ""
            item.match_type = "manual_rejected"
            item.match_score = None
            rejected += 1
            item_ids_applied.add(int(item.id))
            continue
        if mapping.status != "mapped" or not mapping.our_product_id:
            continue
        product = products.get(int(mapping.our_product_id))
        if product is None:
            continue
        goods_id = identifying_goods_id(item.provisor_goods_id, item.name)
        if goods_id in goods_owners and goods_owners[goods_id] != product.id:
            continue
        item.product_id = product.id
        item.matched_sku = product.code
        item.match_type = "manual_code_mapping"
        if scoped_mapping is not None:
            item.match_key = scoped_mapping.source_match_key
        item.match_score = mapping.confidence or 100
        applied += 1
        product_ids_applied.add(int(product.id))
        item_ids_applied.add(int(item.id))
    return {"applied": applied, "rejected": rejected, "productIds": product_ids_applied, "itemIds": item_ids_applied}


def find_products_for_mapping(*, db: Session, q: str, limit: int = 30) -> list[dict]:
    query = q.strip()
    if not query:
        return []
    like = f"%{query}%"
    stmt = (
        select(Product, ProductExtra)
        .join(ProductExtra, ProductExtra.product_id == Product.id, isouter=True)
        .where((Product.code.ilike(like)) | (Product.name.ilike(like)) | (ProductExtra.manufacturer.ilike(like)))
        .order_by(Product.code.asc())
        .limit(max(1, min(limit, 100)))
    )
    rows = db.execute(stmt).all()
    return [
        {
            "productId": product.id,
            "sku": product.code,
            "name": product.name,
            "manufacturer": (extra.manufacturer if extra else "") or "",
        }
        for product, extra in rows
    ]
