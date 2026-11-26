from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import (
    CalculatedPrice,
    CompetitorPrice,
    CompetitorPriceList,
    PriceFormat,
    PriceList,
    PricingContext,
    PricingWorkflowRun,
    Product,
)
from ..competitor_matching import rebuild_competitor_prices_for_selected
from ..competitor_price_lists import list_competitor_price_lists, save_selected_competitor_price_lists_only
from ..competitor_assignments import get_assigned_competitor_price_lists
from ..percentile_preparation import enqueue_percentile_preparation, ensure_percentile_ready_for_generation
from ..pricing import (
    AMBIGUOUS_LIST_TYPES, calculate_price_zone, calculate_prices, emit_pricing_lock_scope,
    reference_branch_id_for_price_format, require_emit_pricing_ready, required_emit_inputs,
)
from ...timezone import local_iso, now_kz_naive
from .analytics import build_workflow_analytics
from .snapshot import build_generate_snapshot, dumps_snapshot, loads_snapshot
from .locks import (
    PricingWorkflowCapacityExceeded,
    PricingWorkflowConflict,
    PricingWorkflowConcurrencySlot,
    PricingWorkflowLockLease,
    workflow_lock_retry_timeout_seconds,
)
from .timing import WorkflowTimingRecorder, sanitize_error_message
from ..pricing_rules.rules import resolve_price_format_pricing_rule


logger = logging.getLogger(__name__)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _loads(value: str | None, fallback: object) -> object:
    try:
        return json.loads(value or "")
    except Exception:
        return fallback


def _price_mode(pf: PriceFormat) -> str:
    mode = str(pf.competitor_price_mode or "regular").strip().lower()
    return mode if mode in {"regular", "percentile", "mixed"} else "regular"


def _save_selected_percentile_configs(*, db: Session, pf: PriceFormat, percentile_sources: list[dict]) -> int:
    selected: dict[str, dict] = {}
    for item in percentile_sources:
        if not isinstance(item, dict) or item.get("enabled") is False:
            continue
        source_id = str(item.get("id") or item.get("sourceId") or "").strip()
        if not source_id:
            continue
        selected[f"percentile:{source_id}"] = item

    existing = (
        db.execute(
            select(CompetitorPrice)
            .where(CompetitorPrice.price_format_id == pf.id)
            .where(CompetitorPrice.product_id.is_(None))
            .where(CompetitorPrice.source_name.like("percentile:%"))
        )
        .scalars()
        .all()
    )
    by_source = {str(row.source_name or ""): row for row in existing}
    for source_name, row in by_source.items():
        if source_name not in selected:
            db.delete(row)

    for source_name, item in selected.items():
        row = by_source.get(source_name)
        if row is None:
            row = CompetitorPrice(price_format_id=pf.id, product_id=None, source_name=source_name)
            db.add(row)
        row.supplier = str(item.get("sourceName") or item.get("name") or source_name)
        try:
            row.coefficient = float(item.get("coefficient") or 1)
        except Exception:
            row.coefficient = 1.0
    return len(selected)


def _apply_snapshot(target: object, snapshot: dict) -> None:
    existing_reconciliation = None
    try:
        existing_versions = loads_snapshot(getattr(target, "run_reference_versions_json", "") or "{}", {})
        if isinstance(existing_versions, dict):
            existing_reconciliation = existing_versions.get("generationReconciliation")
    except Exception:
        existing_reconciliation = None
    if existing_reconciliation and "generationReconciliation" not in snapshot:
        snapshot = dict(snapshot)
        run_reference_versions = dict(snapshot.get("runReferenceVersions") or {})
        run_reference_versions["generationReconciliation"] = existing_reconciliation
        snapshot["runReferenceVersions"] = run_reference_versions
        snapshot["generationReconciliation"] = existing_reconciliation
    setattr(target, "generated_by", str(snapshot.get("generatedBy") or ""))
    setattr(target, "run_sources_json", dumps_snapshot(snapshot.get("runSources") or {}))
    setattr(target, "run_rule_json", dumps_snapshot(snapshot.get("runRule") or {}))
    setattr(target, "run_lists_json", dumps_snapshot(snapshot.get("runLists") or []))
    setattr(target, "run_reference_versions_json", dumps_snapshot(snapshot.get("runReferenceVersions") or {}))
    setattr(target, "run_percentile_config_json", dumps_snapshot(snapshot.get("runPercentileConfig") or {}))
    setattr(target, "run_snapshot_json", dumps_snapshot(snapshot))


def _with_workflow_metadata(snapshot: dict, *, frozen_input: dict, timing: WorkflowTimingRecorder) -> dict:
    result = dict(snapshot)
    result["workflowInput"] = frozen_input
    result["performance"] = timing.metadata()
    return result


def _persist_timing_metadata(run: PricingWorkflowRun, timing: WorkflowTimingRecorder, frozen_input: dict) -> None:
    snapshot = loads_snapshot(run.run_snapshot_json, {})
    if not isinstance(snapshot, dict):
        snapshot = {}
    run.run_snapshot_json = dumps_snapshot(_with_workflow_metadata(snapshot, frozen_input=frozen_input, timing=timing))


def _persist_success_timing_best_effort(
    *,
    db: Session,
    run_id: int,
    price_list_id: int,
    timing: WorkflowTimingRecorder,
    frozen_input: dict,
    fallback_run: PricingWorkflowRun,
) -> PricingWorkflowRun:
    """Persist post-commit metrics without changing an already committed outcome."""
    try:
        persisted_run = db.get(PricingWorkflowRun, run_id)
        persisted_price_list = db.get(PriceList, price_list_id)
        if persisted_run is not None:
            _persist_timing_metadata(persisted_run, timing, frozen_input)
        if persisted_price_list is not None:
            snapshot = loads_snapshot(persisted_price_list.run_snapshot_json, {})
            if not isinstance(snapshot, dict):
                snapshot = {}
            _apply_snapshot(
                persisted_price_list,
                _with_workflow_metadata(snapshot, frozen_input=frozen_input, timing=timing),
            )
        db.commit()
        if persisted_run is not None:
            db.refresh(persisted_run)
            return persisted_run
    except Exception:
        db.rollback()
        # Metrics must never turn a durable business success into a failed run.
        logger.exception(
            "pricing workflow timing metadata persistence failed after business commit workflow_id=%s",
            run_id,
        )
    try:
        persisted_run = db.get(PricingWorkflowRun, run_id)
        if persisted_run is not None:
            db.refresh(persisted_run)
            return persisted_run
    except Exception:
        db.rollback()
        logger.exception(
            "pricing workflow could not reload durable success after timing failure workflow_id=%s",
            run_id,
        )
    # Never let post-commit observability work enter the outer failure path,
    # which would incorrectly rewrite an already committed success.
    return fallback_run


def price_format_to_workflow_dict(*, db: Session, row: PriceFormat) -> dict:
    pricing_rule = resolve_price_format_pricing_rule(db=db, pf=row)
    return {
        "id": row.id,
        "code": row.code,
        "name": row.name,
        "branch": row.branch,
        "referenceBranchId": row.reference_branch_id or "",
        "pricingRule": pricing_rule["pricingRuleName"],
        "pricingRuleId": pricing_rule["pricingRuleId"],
        "pricingRuleCode": pricing_rule["pricingRuleCode"],
        "pricingRuleName": pricing_rule["pricingRuleName"],
        "status": "active",
        "updatedAt": local_iso(row.created_at) if row.created_at else "",
    }


def list_workflow_price_formats(*, db: Session) -> list[dict]:
    rows = db.execute(select(PriceFormat).order_by(PriceFormat.code.asc())).scalars().all()
    return [price_format_to_workflow_dict(db=db, row=row) for row in rows]


def _unique_price_list_number(*, db: Session, requested: str, run_id: int) -> str:
    base = requested.strip()
    if not base:
        base = f"price_list_wf{run_id}"
    if db.execute(select(PriceList.id).where(PriceList.number == base)).scalar() is None:
        return base
    candidate = f"{base}_wf{run_id}"
    if db.execute(select(PriceList.id).where(PriceList.number == candidate)).scalar() is None:
        return candidate
    idx = 2
    while True:
        candidate = f"{base}_wf{run_id}_{idx}"
        if db.execute(select(PriceList.id).where(PriceList.number == candidate)).scalar() is None:
            return candidate
        idx += 1


def create_workflow_run(*, db: Session, payload: dict) -> PricingWorkflowRun:
    initialization_started_at = time.perf_counter()
    context_id = int(payload.get("pricing_context_id") or payload.get("pricingContextId") or 0)
    price_format_id = int(payload.get("price_format_id") or payload.get("priceFormatId") or 0)
    context = db.get(PricingContext, context_id)
    pf = db.get(PriceFormat, price_format_id)
    if context is None:
        raise ValueError("pricing context not found")
    if pf is None:
        raise ValueError("price format not found")

    competitor_sources = payload.get("competitor_sources") or payload.get("competitorSources") or []
    has_percentile_payload = "percentile_sources" in payload or "percentileSources" in payload
    percentile_sources = (
        payload.get("percentile_sources")
        if "percentile_sources" in payload
        else payload.get("percentileSources")
        if "percentileSources" in payload
        else []
    )
    if not isinstance(competitor_sources, list):
        raise ValueError("competitor_sources must be list")
    if not isinstance(percentile_sources, list):
        raise ValueError("percentile_sources must be list")
    # Detach the workflow input from the mutable request object.  Only this
    # canonical copy is persisted and used after the workflow starts.
    competitor_sources = _loads(_json(competitor_sources), [])
    percentile_sources = _loads(_json(percentile_sources), [])
    user = str(payload.get("user") or "Workflow").strip()

    selected_ids: list[int] = []
    coefficients: dict[int, float] = {}
    for item in competitor_sources:
        if not isinstance(item, dict) or item.get("enabled") is False:
            continue
        source_id = int(item.get("id") or 0)
        if source_id <= 0:
            continue
        if source_id not in selected_ids:
            selected_ids.append(source_id)
        try:
            coefficients[source_id] = float(item.get("coefficient") or 1)
        except Exception:
            coefficients[source_id] = 1.0
    selected_percentile_count = sum(
        1
        for item in percentile_sources
        if isinstance(item, dict) and item.get("enabled") is not False and str(item.get("id") or item.get("sourceId") or "").strip()
    )
    if not has_percentile_payload:
        selected_percentile_count = int(
            db.execute(
                select(CompetitorPrice.id)
                .where(CompetitorPrice.price_format_id == pf.id)
                .where(CompetitorPrice.product_id.is_(None))
                .where(CompetitorPrice.source_name.like("percentile:%"))
                .limit(1)
            ).scalar()
            is not None
        )
    mode = _price_mode(pf)

    run = PricingWorkflowRun(
        pricing_context_id=context.id,
        price_format_id=pf.id,
        pricing_rule_id=pf.pricing_rule_id,
        competitor_sources_json=_json(competitor_sources),
        percentile_sources_json=_json(percentile_sources),
        generated_by=user,
        started_at=now_kz_naive(),
        status="running",
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    frozen_input = {
        "priceFormatId": int(pf.id),
        "competitorSourceIds": list(selected_ids),
        "competitorSources": competitor_sources,
        "percentileSources": percentile_sources,
        "coefficients": {str(key): value for key, value in sorted(coefficients.items())},
        "competitorPriceMode": mode,
    }
    timing = WorkflowTimingRecorder(
        workflow_id=int(run.id),
        price_format_id=int(pf.id),
        selected_source_ids=list(selected_ids),
    )
    http_preparation_ms = payload.get("_http_preparation_ms")
    if isinstance(http_preparation_ms, (int, float)):
        timing.extend([{"stage": "http_request_preparation", "durationMs": round(float(http_preparation_ms), 3), "success": True}])
    timing.record("workflow_initialization", initialization_started_at, success=True, input_rows=len(selected_ids))
    lease = PricingWorkflowLockLease(db)
    capacity_slot = PricingWorkflowConcurrencySlot(db)
    matching_cache_metadata: dict = {
        "mode": "disabled",
        "hit": False,
        "reason": "physical_matching_not_run",
        "sourceVersionIds": [],
        "matchingSnapshotIds": [],
        "materializationFingerprint": "",
        "fullRematchInvocationCount": 0,
    }

    try:
        capacity_slot.__enter__()
        lease.__enter__()
        requested_emit = any(
            isinstance(item, dict) and item.get("enabled") is not False
            and ":emit:" in f":{item.get('id') or item.get('sourceId') or ''}"
            for item in percentile_sources
        )
        format_ids, emit_source_ids = emit_pricing_lock_scope(
            db, pf, required_emit_inputs(db, pf), include_canonical=requested_emit,
        )
        lease.acquire(
            price_format_ids=format_ids,
            source_ids=[*selected_ids, *emit_source_ids],
            retry_timeout_seconds=workflow_lock_retry_timeout_seconds(),
            stage="workflow_initial_lock",
        )
        # Everything read before the lock was only preliminary request
        # validation. Refresh configuration under the format lock so execution
        # branches and the immutable snapshot observe one configuration version.
        db.refresh(pf)
        mode = _price_mode(pf)
        run.pricing_rule_id = pf.pricing_rule_id
        frozen_input["competitorPriceMode"] = mode
        if not has_percentile_payload:
            selected_percentile_count = int(
                db.execute(
                    select(CompetitorPrice.id)
                    .where(CompetitorPrice.price_format_id == pf.id)
                    .where(CompetitorPrice.product_id.is_(None))
                    .where(CompetitorPrice.source_name.like("percentile:%"))
                    .limit(1)
                ).scalar()
                is not None
            )
        if mode == "regular" and not selected_ids:
            raise ValueError("select at least one competitor source")
        if mode == "percentile" and selected_percentile_count <= 0:
            raise ValueError("select at least one percentile source")
        if mode == "mixed" and not selected_ids and selected_percentile_count <= 0:
            raise ValueError("select at least one competitor or percentile source")
        assignment_started_at = time.perf_counter()
        try:
            save_selected_competitor_price_lists_only(
                db=db,
                price_format_code=pf.code,
                selected_ids=selected_ids,
                coefficients=coefficients,
                lock_lease=lease,
            )
            if has_percentile_payload:
                selected_percentile_count = _save_selected_percentile_configs(db=db, pf=pf, percentile_sources=percentile_sources)
                enqueue_percentile_preparation(db=db, price_format_id=int(pf.id), reason="workflow_percentile_selection_changed")
            else:
                selected_percentile_count = int(
                    db.execute(
                        select(CompetitorPrice.id)
                        .where(CompetitorPrice.price_format_id == pf.id)
                        .where(CompetitorPrice.product_id.is_(None))
                        .where(CompetitorPrice.source_name.like("percentile:%"))
                        .limit(1)
                    ).scalar()
                    is not None
                )
            assigned = get_assigned_competitor_price_lists(db=db, price_format_id=int(pf.id))
            active_source_ids = sorted(int(item.price_list.id) for item in assigned)
            if active_source_ids != sorted(selected_ids):
                raise ValueError(
                    "pricing workflow source snapshot mismatch: "
                    f"requested={sorted(selected_ids)} active={active_source_ids}"
                )
        except BaseException as exc:
            timing.record("source_assignment_and_snapshot", assignment_started_at, success=False, input_rows=len(selected_ids), error=str(exc))
            raise
        timing.record(
            "source_assignment_and_snapshot",
            assignment_started_at,
            success=True,
            input_rows=len(selected_ids),
            output_rows=len(active_source_ids),
        )
        selected_count = len(active_source_ids)
        require_emit_pricing_ready(db, pf)
        if mode == "regular" and selected_count <= 0:
            raise ValueError("selected competitor sources are not available for calculation")
        if mode == "percentile" and selected_percentile_count <= 0:
            raise ValueError("selected percentile sources are not available for calculation")
        if mode in {"regular", "mixed"}:
            matching_started_at = time.perf_counter()
            try:
                rebuild_summary = rebuild_competitor_prices_for_selected(
                    db=db,
                    price_format_id=pf.id,
                    commit_between_lists=True,
                    expected_source_ids=active_source_ids,
                    lock_lease=lease,
                )
            except BaseException as exc:
                timing.record("competitor_matching", matching_started_at, success=False, input_rows=len(active_source_ids), error=str(exc))
                raise
            timing.extend(rebuild_summary.pop("_stageTimings", []))
            cache_details = rebuild_summary.pop("_matchingCache", {})
            if isinstance(cache_details, dict):
                matching_cache_metadata = cache_details
        commit_started_at = time.perf_counter()
        db.commit()
        timing.record("database_commits", commit_started_at, success=True)
        percentile_started_at = time.perf_counter()
        try:
            if mode in {"percentile", "mixed"} or selected_percentile_count > 0:
                ensure_percentile_ready_for_generation(db, pf)
        except BaseException as exc:
            timing.record("percentile_preparation", percentile_started_at, success=False, error=str(exc))
            raise
        timing.record("percentile_preparation", percentile_started_at, success=True, input_rows=selected_percentile_count)

        activation_date = None
        raw_activation = payload.get("activation_date") or payload.get("activationDate")
        if isinstance(raw_activation, str) and raw_activation.strip():
            activation_date = date.fromisoformat(raw_activation.strip())
        as_of = activation_date or date.today()
        price_list_number = str(payload.get("price_list_number") or payload.get("priceListNumber") or "").strip()
        if not price_list_number:
            price_list_number = f"{pf.code}_{context.branch_id}_{as_of.isoformat()}_wf{run.id}"
        price_list_number = _unique_price_list_number(db=db, requested=price_list_number, run_id=int(run.id))
        region_id = int(context.branch_id) if str(context.branch_id).isdigit() else None
        reference_branch_id = reference_branch_id_for_price_format(pf, region_id)

        snapshot_started_at = time.perf_counter()
        snapshot = build_generate_snapshot(
            db=db,
            price_format=pf,
            branch_id=reference_branch_id,
            as_of=as_of,
            generated_by=user,
            activation_date=activation_date,
            requested_competitor_sources=competitor_sources,
            requested_percentile_sources=percentile_sources,
        )
        snapshot["matchingCache"] = matching_cache_metadata
        snapshot_source_ids = sorted(
            int(item.get("id") or 0)
            for item in (snapshot.get("runSources") or {}).get("selectedCompetitorSources", [])
        )
        if snapshot_source_ids != active_source_ids:
            raise ValueError(
                "pricing workflow source snapshot changed before calculation: "
                f"expected={active_source_ids} snapshot={snapshot_source_ids}"
            )
        timing.record("snapshot_validation", snapshot_started_at, success=True, output_rows=len(snapshot_source_ids))
        snapshot = _with_workflow_metadata(snapshot, frozen_input=frozen_input, timing=timing)
        _apply_snapshot(run, snapshot)
        commit_started_at = time.perf_counter()
        db.commit()
        timing.record("database_commits", commit_started_at, success=True)

        calculation_started_at = time.perf_counter()
        try:
            calculated_count = calculate_prices(
                db=db,
                price_format_code=pf.code,
                price_list_number=price_list_number,
                as_of=as_of,
                activation_date=activation_date,
                user=user,
                region_id=region_id,
                force_new_price_list=True,
                lock_lease=lease,
            )
        except BaseException as exc:
            timing.record("price_calculation", calculation_started_at, success=False, error=str(exc))
            raise
        timing.record("price_calculation", calculation_started_at, success=True, output_rows=calculated_count)
        if calculated_count <= 0:
            raise ValueError("Нет товаров для расчёта. Сначала загрузите номенклатуру.")

        pl = db.execute(select(PriceList).where(PriceList.number == price_list_number)).scalars().first()
        if pl is None:
            raise ValueError("price list was not created")
        _apply_snapshot(pl, snapshot)
        db.flush()
        analytics_started_at = time.perf_counter()
        try:
            analytics = build_workflow_analytics(db=db, price_list_id=pl.id)
        except BaseException as exc:
            timing.record("analytics_generation", analytics_started_at, success=False, error=str(exc))
            raise
        timing.record("analytics_generation", analytics_started_at, success=True)
        run.price_list_id = pl.id
        run.price_list_number = pl.number
        snapshot = _with_workflow_metadata(snapshot, frozen_input=frozen_input, timing=timing)
        _apply_snapshot(pl, snapshot)
        _apply_snapshot(run, snapshot)
        run.analytics_json = _json(analytics)
        run.status = "success"
        run.finished_at = now_kz_naive()
        commit_started_at = time.perf_counter()
        db.commit()
        timing.record("database_commits", commit_started_at, success=True)
        return _persist_success_timing_best_effort(
            db=db,
            run_id=int(run.id),
            price_list_id=int(pl.id),
            timing=timing,
            frozen_input=frozen_input,
            fallback_run=run,
        )
    except Exception as exc:
        db.rollback()
        run = db.get(PricingWorkflowRun, run.id)
        if run is not None:
            run.status = (
                "conflict"
                if isinstance(exc, PricingWorkflowConflict)
                else "capacity"
                if isinstance(exc, PricingWorkflowCapacityExceeded)
                else "error"
            )
            run.error = sanitize_error_message(exc)
            run.finished_at = now_kz_naive()
            _persist_timing_metadata(run, timing, frozen_input)
            db.commit()
            db.refresh(run)
            return run
        raise
    finally:
        try:
            lease.release()
        finally:
            capacity_slot.release()


def run_to_dict(*, db: Session, run: PricingWorkflowRun, include_items: bool = False) -> dict:
    context = db.get(PricingContext, run.pricing_context_id)
    pf = db.get(PriceFormat, run.price_format_id)
    analytics = build_workflow_analytics(db=db, price_list_id=run.price_list_id) if run.price_list_id else _loads(run.analytics_json, {})
    out = {
        "id": run.id,
        "pricingContextId": run.pricing_context_id,
        "priceFormatId": run.price_format_id,
        "pricingRuleId": run.pricing_rule_id,
        "priceListNumber": run.price_list_number,
        "startedAt": local_iso(run.started_at) if run.started_at else "",
        "finishedAt": local_iso(run.finished_at) if run.finished_at else "",
        "status": run.status,
        "error": run.error,
        "context": {"name": context.name, "region": context.region, "salesChannel": context.sales_channel} if context else None,
        "priceFormat": price_format_to_workflow_dict(db=db, row=pf) if pf else None,
        "competitorSources": _loads(run.competitor_sources_json, []),
        "percentileSources": _loads(run.percentile_sources_json, []),
        "snapshot": loads_snapshot(run.run_snapshot_json, {}),
        "runSources": loads_snapshot(run.run_sources_json, {}),
        "runRule": loads_snapshot(run.run_rule_json, {}),
        "runLists": loads_snapshot(run.run_lists_json, []),
        "runReferenceVersions": loads_snapshot(run.run_reference_versions_json, {}),
        "runPercentileConfig": loads_snapshot(run.run_percentile_config_json, {}),
        "analytics": analytics,
    }
    if include_items and run.price_list_id:
        rows = (
            db.execute(
                select(CalculatedPrice, Product)
                .join(Product, Product.id == CalculatedPrice.product_id)
                .where(CalculatedPrice.price_list_id == run.price_list_id)
                .order_by(Product.name.asc())
                .limit(1000)
            )
            .all()
        )
        out["items"] = [
            {
                "sku": product.code,
                "name": product.name,
                "globalRating": cp.rating_global,
                "localRating": cp.rating_local,
                "global_rating": cp.rating_global,
                "local_rating": cp.rating_local,
                "cost": float(cp.cost),
                "basePrice": float(cp.base_price),
                "competitorPrice": float(cp.competitor_price) if cp.competitor_price is not None else None,
                "finalPrice": float(cp.final_price),
                "zone": calculate_price_zone(
                    cp.final_price,
                    chosen_competitor_price=cp.chosen_competitor_price,
                    lowest_competitor_price=cp.lowest_competitor_price if cp.lowest_competitor_price is not None else cp.competitor_price,
                )[0],
                "reason": cp.applied_reason,
                "appliedRuleType": cp.applied_rule_type or "",
                "appliedRuleValue": float(cp.applied_rule_value) if cp.applied_rule_value is not None else None,
                "appliedListId": int(cp.applied_list_id) if cp.applied_list_id is not None else None,
                "appliedRuleAmbiguous": (cp.applied_rule_type or "") in AMBIGUOUS_LIST_TYPES,
            }
            for cp, product in rows
        ]
    return out


def list_workflow_competitors(*, db: Session, price_format_id: int) -> dict:
    pf = db.get(PriceFormat, price_format_id)
    if pf is None:
        raise ValueError("price format not found")
    rows = list_competitor_price_lists(db=db, price_format_code=pf.code)
    sources = [
        {
            "id": int(row.get("id") or 0),
            "sourceType": row.get("sourceType") or "",
            "sourceKey": row.get("sourceKey") or "",
            "region": row.get("branchName") or row.get("region") or "Без филиала",
            "competitor": row.get("competitorName") or row.get("supplier") or row.get("name") or "Конкурент",
            "name": row.get("sourceName") or row.get("name") or row.get("sourceKey") or "",
            "priceDate": row.get("priceDate") or "",
            "lastSuccessAt": row.get("lastSuccessAt") or "",
            "lastCheckedAt": row.get("lastCheckedAt") or "",
            "updatedAt": row.get("updatedAt") or "",
            "sourceUpdatedAt": row.get("sourceUpdatedAt") or "",
            "coefficient": float(row.get("coefficient") or 1),
            "priority": 100,
            "enabled": bool(row.get("isSelected")),
        }
        for row in rows
    ]
    grouped: dict[str, dict] = {}
    for source in sources:
        region = source["region"]
        competitor = source["competitor"]
        grouped.setdefault(region, {"region": region, "competitors": {}})
        grouped[region]["competitors"].setdefault(competitor, {"name": competitor, "sources": []})
        grouped[region]["competitors"][competitor]["sources"].append(source)
    return {
        "sources": sources,
        "groups": [
            {"region": region, "competitors": list(data["competitors"].values())}
            for region, data in grouped.items()
        ],
    }
