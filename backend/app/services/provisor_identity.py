from __future__ import annotations

from sqlalchemy import and_, any_, case, cast, exists, func, literal, or_, select, String, text
from sqlalchemy.dialects.postgresql import ARRAY

from ..models import CompetitorCodeMapping, CompetitorPriceList, Product, ProductSubstituteMatch, SourceGoodsMatch

REFERENCE_FILIAL_IDS = (128, 133)
REFERENCE_SKU_WHITESPACE = " \t\r\n\u00a0"
REFERENCE_SKU_TRANSLATION = str.maketrans("", "", REFERENCE_SKU_WHITESPACE)
SAP_CODE_LENGTH = 18
UNKNOWN_GOODS_IDS = (62413,)
UNKNOWN_GOODS_NAMES = ("неизвестный товар", "unknown goods", "unknown product")


def identifying_goods_id(value: object, name: object = "") -> int | None:
    try:
        goods_id = int(str(value).strip())
    except (ValueError, TypeError):
        return None
    if goods_id <= 0 or goods_id in UNKNOWN_GOODS_IDS:
        return None
    return None if str(name or "").strip().casefold() in UNKNOWN_GOODS_NAMES else goods_id


def identifying_goods_expr(goods_id, name=None):
    valid = and_(goods_id.is_not(None), goods_id > 0, goods_id.not_in(UNKNOWN_GOODS_IDS))
    if name is not None:
        names = (*UNKNOWN_GOODS_NAMES, *(value.upper() for value in UNKNOWN_GOODS_NAMES))
        valid = and_(valid, func.lower(func.trim(func.coalesce(name, ""))).not_in(names))
    return valid


def sku_expr(value):
    for char in REFERENCE_SKU_WHITESPACE:
        value = func.replace(value, char, "")
    return case(
        (and_(func.length(value).between(1, SAP_CODE_LENGTH), func.ltrim(value, "0123456789") == ""),
         func.coalesce(func.nullif(func.ltrim(value, "0"), ""), "0")),
        else_=value,
    )


def normalize_reference_sku(value: object) -> str:
    raw = str(value if value is not None else "").translate(REFERENCE_SKU_TRANSLATION)
    if len(raw) <= SAP_CODE_LENGTH and raw.isascii() and raw.isdecimal():
        return raw.lstrip("0") or "0"
    return raw


def identity_in(db, column, values):
    """Keep bulk identity lookups below PostgreSQL's bind parameter limit."""
    values = list(values)
    if db.get_bind().dialect.name == "postgresql":
        return column == any_(literal(values, type_=ARRAY(column.type)))
    return column.in_(values)


ROW_PREFIX = "provisor:row:v2:"
ROW_MAPPING_FIELDS = (
    "filial_id", "provisor_id", "provisor_goods_id", "distributor_goods_id",
    "name", "raw_name", "distributor_goods_name", "raw_manufacturer",
)


def row_mapping_key_for_item(item) -> str:
    parts = []
    for field in ROW_MAPPING_FIELDS:
        value = getattr(item, field)
        value = "" if value is None else str(value)
        parts.append(f"{len(value)}:{value}")
    return f"{ROW_PREFIX}{item.price_list_id}:{item.id}:" + "".join(parts)


def row_mapping_key(item):
    key = ROW_PREFIX + cast(item.price_list_id, String) + ":" + cast(item.id, String) + ":"
    for field in ROW_MAPPING_FIELDS:
        value = func.coalesce(cast(getattr(item, field), String), "")
        key = key + cast(func.length(value), String) + ":" + value
    return key


def rejected_expr(item):
    mapping = CompetitorCodeMapping.__table__.alias("provisor_rejection")
    key = "provisor:" + cast(item.provisor_goods_id, String)
    return or_(
        func.coalesce(item.match_type, "") == "manual_rejected",
        exists(select(1).where(
            mapping.c.platform == "provisor", mapping.c.status == "rejected",
            or_(
                and_(identifying_goods_expr(item.provisor_goods_id), mapping.c.source_match_key == key),
                mapping.c.source_match_key == row_mapping_key(item),
            ),
        ).correlate_except(mapping)),
    )


def explicit_provisor_row_approval(item):
    mapping = CompetitorCodeMapping.__table__.alias("verified_provisor_row_approval")
    return select(func.min(mapping.c.our_product_id)).where(
        mapping.c.platform == "provisor",
        mapping.c.source_match_key == row_mapping_key(item),
        mapping.c.status == "mapped",
        mapping.c.approved_at.is_not(None),
        func.trim(func.coalesce(mapping.c.created_by, "")) != "",
        mapping.c.our_product_id.is_not(None),
    ).having(func.count() == 1).correlate_except(mapping).scalar_subquery()


def provisor_materialization_product_expr(item, *, allow_fallback=False):
    """Validate a stored candidate's linkage before structural validation."""
    unknown = or_(
        and_(item.provisor_goods_id.is_not(None), ~identifying_goods_expr(item.provisor_goods_id, item.name)),
        ~identifying_goods_expr(literal(1), item.name),
    )
    return case(
        (or_(rejected_expr(item), item.match_type == "identity_conflict"), None),
        (unknown, case((explicit_provisor_row_approval(item) == item.product_id, item.product_id))),
        else_=provisor_product_expr(item, allow_fallback=allow_fallback),
    )


def provisor_product_expr(item, *, allow_fallback=False):
    """Resolve the catalog candidate from linkage evidence in either SQL engine.

    Regular publication must also validate the candidate's pharmaceutical
    description before counting its price.
    """
    products = Product.__table__.alias("provisor_identity_product")
    mapping = CompetitorCodeMapping.__table__.alias("provisor_approval")
    substitute = ProductSubstituteMatch.__table__.alias("provisor_substitute")
    goods_id = item.provisor_goods_id
    identifying = identifying_goods_expr(goods_id, item.name)
    primary = select(func.min(products.c.id)).where(products.c.provisor_goods_id == goods_id).having(
        func.count(products.c.id) == 1,
    ).correlate_except(products).scalar_subquery()
    reference_sku = sku_expr(item.distributor_goods_id)
    catalog_sku = sku_expr(products.c.code)
    # Check the stored product through its primary key. The duplicate set is
    # independent of the source row and can be computed once per statement.
    duplicate_reference_skus = select(catalog_sku).group_by(catalog_sku).having(func.count() > 1).correlate(None)
    reference = exists(select(1).where(
        products.c.id == item.product_id,
        catalog_sku == reference_sku,
        or_(~identifying, ~identifying_goods_expr(products.c.provisor_goods_id),
            products.c.provisor_goods_id == goods_id),
    ).correlate_except(products))
    approved = exists(select(1).where(
        mapping.c.platform == "provisor", mapping.c.status == "mapped",
        mapping.c.our_product_id == item.product_id,
        or_(
            and_(identifying, mapping.c.source_match_key == "provisor:" + cast(goods_id, String)),
            mapping.c.source_match_key == row_mapping_key(item),
        ),
    ).correlate_except(mapping))
    legacy = SourceGoodsMatch.__table__.alias("provisor_legacy_approval")
    source = CompetitorPriceList.__table__.alias("provisor_approval_source")
    legacy_approved = exists(select(1).select_from(legacy.join(
        source, legacy.c.price_format_id.is_not_distinct_from(source.c.price_format_id),
    )).where(
        source.c.id == item.price_list_id,
        legacy.c.source_type == "provisor", legacy.c.match_method == "manual_approved",
        legacy.c.product_id == item.product_id, legacy.c.goods_id == goods_id,
    ).correlate_except(legacy, source))
    equivalent = exists(select(1).where(
        substitute.c.source_type == "provisor", substitute.c.status == "approved",
        substitute.c.product_id == item.product_id, substitute.c.source_goods_id == goods_id,
    ).correlate_except(substitute))
    has_other_owner = exists(select(1).where(
        products.c.provisor_goods_id == goods_id, products.c.id != item.product_id,
    ).correlate_except(products))
    approval_owner_compatible = or_(~identifying, ~has_other_owner)
    trusted_without_primary = or_(
        and_(or_(approved, and_(identifying, legacy_approved)), approval_owner_compatible),
        # A stored manual label is never a substitute for a validated row key.
        and_(goods_id.is_(None), func.coalesce(item.match_type, "").not_in(
            ("provisor_goods_id", "manual_code_mapping", "saved_distributor_goods_id"),
        )),
        and_(identifying, equivalent, ~has_other_owner),
        and_(identifying, item.match_type == "fuzzy_name_manufacturer", ~has_other_owner),
    )
    reference_eligible = and_(
        item.filial_id.in_(REFERENCE_FILIAL_IDS), reference_sku != "",
        or_(~identifying, ~has_other_owner),
        reference_sku.not_in(duplicate_reference_skus),
        reference,
    )
    resolved_stored = case(
        (and_(identifying, primary == item.product_id), item.product_id),
        (trusted_without_primary, item.product_id),
        (reference_eligible, item.product_id),
    )
    decisions = [
        (or_(rejected_expr(item), item.match_type == "identity_conflict"), None),
        (item.product_id.is_not(None), resolved_stored),
    ]
    if allow_fallback:
        decisions.append((identifying, primary))
    return case(*decisions)


def lock_primary_goods_owners(db, product_ids, goods_ids):
    """Take goods locks, then lock all target and owner products in ID order."""
    goods_ids = sorted(set(goods_ids))
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("""
            SELECT pg_advisory_xact_lock(goods_id)
            FROM (SELECT unnest(CAST(:goods_ids AS bigint[])) AS goods_id ORDER BY 1) AS keys
        """), {"goods_ids": goods_ids})
    db.flush()
    return db.scalars(
        select(Product).where(or_(
            identity_in(db, Product.id, product_ids), identity_in(db, Product.provisor_goods_id, goods_ids),
        )).order_by(Product.id).with_for_update().execution_options(populate_existing=True)
    ).all()


def assign_primary_goods_ids(db, proposals):
    """Fill primary identities under the same lock and ownership rules for all writers."""
    if not proposals:
        return {}
    goods_ids = set(proposals.values())
    rows = lock_primary_goods_owners(db, proposals, goods_ids)
    rows_by_id = {row.id: row for row in rows}
    owners = {}
    for row in rows:
        if row.provisor_goods_id in goods_ids:
            owners.setdefault(row.provisor_goods_id, set()).add(row.id)
    mapping_keys = {f"provisor:{goods_id}": goods_id for goods_id in goods_ids}
    approvals = select(
        CompetitorCodeMapping.source_match_key, CompetitorCodeMapping.our_product_id,
    ).where(
        CompetitorCodeMapping.platform == "provisor",
        CompetitorCodeMapping.status == "mapped",
        identity_in(db, CompetitorCodeMapping.source_match_key, mapping_keys),
        CompetitorCodeMapping.our_product_id.is_not(None),
    ).union_all(select(
        literal("provisor:") + cast(SourceGoodsMatch.goods_id, String), SourceGoodsMatch.product_id,
    ).where(
        SourceGoodsMatch.source_type == "provisor",
        SourceGoodsMatch.match_method == "manual_approved",
        identity_in(db, SourceGoodsMatch.goods_id, goods_ids),
    ))
    for key, product_id in db.execute(approvals):
        owners.setdefault(mapping_keys[key], set()).add(product_id)

    requested = {}
    for product_id, goods_id in proposals.items():
        requested.setdefault(goods_id, set()).add(product_id)
    errors = {}
    for product_id, goods_id in proposals.items():
        row = rows_by_id.get(product_id)
        if identifying_goods_id(goods_id) is None:
            errors[product_id] = "Provisor Goods ID does not identify a product"
        elif row is None:
            errors[product_id] = "SAP product no longer exists"
        elif row.provisor_goods_id not in (None, goods_id):
            errors[product_id] = f"SAP product already has Provisor Goods ID {row.provisor_goods_id}"
        elif (owners.get(goods_id, set()) | requested[goods_id]) - {product_id}:
            errors[product_id] = "Provisor Goods ID belongs to another SAP product"
        else:
            row.provisor_goods_id = goods_id
    db.flush()
    return errors


def assign_primary_goods_id(db, product, value, *, name=""):
    goods_id = identifying_goods_id(value, name)
    if goods_id is None:
        raise ValueError("Provisor Goods ID does not identify a product")
    error = assign_primary_goods_ids(db, {product.id: goods_id}).get(product.id)
    if error:
        raise ValueError(error)
    return goods_id


def reference_sku_matches(product_code, distributor_code):
    reference = normalize_reference_sku(distributor_code)
    return bool(reference and reference == normalize_reference_sku(product_code))
