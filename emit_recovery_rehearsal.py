"""One-off operator harness for the restored Phase 1.6 database."""

import argparse
from collections import Counter
import hashlib
import json
import os
import time

from sqlalchemy import select, text
from sqlalchemy.engine import make_url


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False, default=str), flush=True)


def rows(db, sql, **params):
    return [dict(row) for row in db.execute(text(sql), params).mappings()]


def configuration_hash(db):
    digest = hashlib.sha256()
    for table in (
        "price_formats", "price_format_competitor_assignments",
        "competitors_prices", "competitor_price_lists",
    ):
        where = "WHERE product_id IS NULL" if table == "competitors_prices" else ""
        result = db.execute(text(
            f"SELECT to_jsonb(t)::text FROM {table} t {where} ORDER BY id"
        ).execution_options(yield_per=2048))
        with result:
            for record in result.scalars():
                digest.update(record.encode("utf-8") + b"\n")
    return digest.hexdigest()


def coverage(db, canonical_id):
    return rows(db, """
        SELECT percentile_scope, source_key, branch_name, competitor_name, percentile,
               count(*) AS rows, count(*) FILTER (WHERE value > 0) AS positive
        FROM competitor_price_percentiles WHERE price_format_id = :canonical_id
        GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2, 3, 4, 5
    """, canonical_id=canonical_id)


def group_key(row):
    return tuple(row[key] for key in (
        "percentile_scope", "source_key", "branch_name", "competitor_name", "percentile",
    ))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--list-ids", nargs="+", type=int)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-formats", type=int, default=51)
    parser.add_argument("--expected-canonical-rows", type=int, default=863740)
    args = parser.parse_args()
    if args.apply and not args.list_ids:
        parser.error("--apply requires approved list IDs")

    url = make_url(os.environ["DATABASE_URL"])
    host = "127.0.0.1"
    if (url.get_backend_name() != "postgresql" or url.host != host
            or url.port != 5432
            or url.database != os.environ["EMIT_TEST_DB_NAME"] or url.query):
        raise SystemExit("Database URL differs from the approved test TCP endpoint.")

    from app.db import SessionLocal
    from app.models import EmitAggregateProvenance, PriceFormat
    from app.services.competitor_percentiles import (
        _emit_aggregate_is_current, _emit_live_source_scope, _selected_source_rows,
        global_emit_percentiles_enabled, recalculate_emit_percentiles_globally,
    )
    from app.services.emit_percentile_resolver import (
        assigned_emit_percentile_groups, global_emit_percentile_storage_price_format_id,
    )
    from app.services.emit_worker import _canonical_emit_publication_sources
    from app.services.percentile_preparation import (
        ensure_percentile_ready_for_generation, mark_percentile_preparation_ready_for_catalog,
    )
    from app.services.pricing import emit_pricing_readiness, required_emit_inputs
    from app.services.pricing_workflow.locks import acquire_transaction_write_locks

    canonical_id = global_emit_percentile_storage_price_format_id()
    if not global_emit_percentiles_enabled() or canonical_id != 4:
        raise SystemExit("Expected canonical Emit storage on format 4.")

    started = time.monotonic()
    with SessionLocal.begin() as db:
        if not args.apply:
            db.execute(text("SET TRANSACTION READ ONLY"))
        db.execute(text("SET LOCAL lock_timeout = '5s'"))
        db.execute(text("SET LOCAL statement_timeout = '15min'"))
        identity, = rows(db, """
            SELECT current_database() AS db, host(inet_server_addr()) AS host,
                   inet_server_port() AS port, current_setting('server_version_num') AS version,
                   (pg_control_system()).system_identifier::text AS system_id,
                   to_regclass('public.emit_aggregate_provenance')::text AS proof_table
        """)
        if (identity["db"] != url.database or identity["host"] != host
                or identity["port"] != 5432 or not 160000 <= int(identity["version"]) < 170000
                or identity["system_id"] != os.environ["EMIT_TEST_SYSTEM_ID"]
                or not identity["proof_table"]):
            raise RuntimeError("Connected cluster does not match the verified test container.")
        emit("connection", **identity)
        formats = list(db.scalars(select(PriceFormat).order_by(PriceFormat.id)))
        if canonical_id not in {pf.id for pf in formats}:
            raise RuntimeError("Canonical format is missing.")
        schema = rows(db, """
            SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'emit_aggregate_provenance'
            ORDER BY ordinal_position
        """)
        if {row["column_name"]: row["data_type"] for row in schema} != {
            "price_format_id": "integer", "source_scope": "text",
            "policy_fingerprint": "character varying", "input_fingerprint": "character varying",
            "output_fingerprint": "character varying",
        }:
            raise RuntimeError("Provenance table shape differs from the Phase 1.6 migration.")
        evidence, = rows(db, """
            SELECT (SELECT max(last_success_at) FROM competitor_price_lists) AS latest_source_success,
                   (SELECT max(price_date) FROM competitor_price_lists) AS latest_source_price_date,
                   (SELECT max(generated_at) FROM competitor_price_percentiles
                    WHERE price_format_id = 4) AS latest_canonical_generation,
                   (SELECT count(*) FROM emit_aggregate_provenance) AS proof_count
        """)
        before = coverage(db, canonical_id)
        canonical_rows = sum(row["rows"] for row in before)
        emit("snapshot", schema=schema, evidence=evidence, format_count=len(formats),
             canonical_rows=canonical_rows)
        if (len(formats) != args.expected_formats or canonical_rows != args.expected_canonical_rows
                or evidence["proof_count"] != 0):
            raise RuntimeError("Restore baseline differs from the approved pre-recovery snapshot.")
        emit("canonical_before", coverage=before)
        eligible = _selected_source_rows(
            db=db, price_format_id=canonical_id, source_price_list_ids=None, require_assignment=False,
        )
        emit("producer_candidates", sources=eligible)
        evidence = rows(db, """
            SELECT l.id, l.source_key, l.branch_name, l.branch_id, l.external_price_list_id,
                   l.last_success_at, l.last_refresh_status, l.price_date,
                   count(i.id) AS stored_offers,
                   count(i.id) FILTER (WHERE i.distributor_price > 0 AND (
                       i.product_id IS NOT NULL OR i.provisor_goods_id IS NOT NULL
                       OR i.matched_sku <> '' OR i.distributor_goods_id <> ''
                   )) AS candidate_offers
            FROM competitor_price_lists l LEFT JOIN competitor_price_list_items i ON i.price_list_id = l.id
            WHERE l.id = ANY(:ids) GROUP BY l.id ORDER BY l.id
        """, ids=sorted({1548, 1608, 1670, 1671, 1672} | {r["price_list_id"] for r in eligible}))
        emit("source_evidence", lists=evidence)
        requirements = {}
        explicit_ids = set()
        for pf in formats:
            needed = required_emit_inputs(db, pf)
            requirements[pf.id] = needed
            explicit = rows(db, """
                SELECT DISTINCT source_name FROM competitors_prices
                WHERE price_format_id = :id AND product_id IS NULL
                  AND source_name LIKE 'percentile:%'
                  AND source_name NOT LIKE 'percentile:competitor:%'
                  AND strpos(source_name, ':emit:') > 0 ORDER BY source_name
            """, id=pf.id)
            if explicit:
                explicit_ids.add(pf.id)
            emit("format_inputs", id=pf.id, code=pf.code, mode=pf.competitor_price_mode,
                 explicit=explicit, requirements=needed,
                 groups=[vars(group) for group in assigned_emit_percentile_groups(
                     db=db, target_price_format_id=pf.id,
                 )])
        emit("snapshot_format_counts", total=len(formats), explicit=len(explicit_ids))
        emit("preparation_before", rows=rows(db, """
            SELECT price_format_id, status, rows_count, last_error
            FROM price_format_percentile_preparations ORDER BY price_format_id
        """))
        format_ids = [pf.id for pf in formats]
        if not args.apply:
            required = _canonical_emit_publication_sources(
                db, canonical_id, format_ids, args.list_ids or [],
            )
            emit("canonical_scope_for_review", source_list_ids=required)
            return

        source_ids = sorted(set(args.list_ids))
        if min(source_ids) <= 0:
            raise RuntimeError("Expected positive list IDs.")
        acquire_transaction_write_locks(
            db, price_format_ids=format_ids, source_ids=source_ids, retry_timeout_seconds=5.0,
        )
        required = _canonical_emit_publication_sources(db, canonical_id, format_ids, source_ids)
        if required != source_ids:
            raise RuntimeError(f"Approved scope omits canonical lists: {sorted(set(required) - set(source_ids))}")
        selected = _selected_source_rows(
            db=db, price_format_id=canonical_id, source_price_list_ids=source_ids,
            require_assignment=False,
        )
        if {r["price_list_id"] for r in selected} != set(source_ids):
            raise RuntimeError("Approved scope contains an ineligible or deduplicated source.")
        required_ids = {
            list_id for items in requirements.values() for item in items
            for list_id in item["sourceListIds"]
        }
        if not required_ids <= set(source_ids):
            raise RuntimeError(f"Approved scope omits assigned requirements: {sorted(required_ids - set(source_ids))}")
        config_before = configuration_hash(db)
        rebuild_started = time.monotonic()
        result = recalculate_emit_percentiles_globally(
            db=db, source_price_list_ids=source_ids,
            target_price_format_ids=sorted({canonical_id} | {i for i, v in requirements.items() if v}),
        )
        emit("rebuild", seconds=round(time.monotonic() - rebuild_started, 3), result=result)
        proof = db.get(EmitAggregateProvenance, canonical_id)
        if not proof or {r[0] for r in json.loads(proof.source_scope)} != set(source_ids):
            raise RuntimeError("Published proof scope differs from the approved scope.")
        if not _emit_aggregate_is_current(db, canonical_id, _emit_live_source_scope(db, source_ids)):
            raise RuntimeError("Canonical proof failed application fingerprint verification.")
        emit("verified_proof", scope=json.loads(proof.source_scope),
             policy=proof.policy_fingerprint, inputs=proof.input_fingerprint,
             outputs=proof.output_fingerprint)
        after = coverage(db, canonical_id)
        emit("canonical_after", coverage=after)
        positive = {group_key(row) for row in after if row["positive"]}
        source_triples = {(r["source_key"], r["branch_name"], r["competitor_name"]) for r in selected}
        if not source_triples <= {key[1:4] for key in positive if key[0] == "regional"}:
            raise RuntimeError("A selected source produced no positive regional output.")
        competitors = {r["competitor_name"] for r in selected}
        lost = []
        for row in before:
            scope, key, branch, competitor, level = group_key(row)
            if not row["positive"] or scope not in {"regional", "kazakhstan"}:
                continue
            if scope == "regional" and not key:
                keys = {k for k, b, c in source_triples if (b, c) == (branch, competitor)}
            else:
                keys = {key}
            covered = any(
                (scope, k, branch, competitor, level) in positive
                and ((k, branch, competitor) in source_triples if scope == "regional"
                     else competitor in competitors)
                for k in keys
            )
            if not covered:
                lost.append(group_key(row))
        if lost:
            raise RuntimeError(f"Historical positive groups lost verified coverage: {lost}")

        affected_ids = sorted(i for i, v in requirements.items() if v)
        mark_percentile_preparation_ready_for_catalog(
            db=db, price_format_ids=affected_ids, reason="isolated_emit_recovery_test",
        )
        matrix = Counter({
            "READY": 0, "BLOCKED_MISSING_PROVENANCE": 0, "BLOCKED_STALE_PROVENANCE": 0,
            "BLOCKED_MISSING_SOURCE": 0, "Other blockers": 0,
        })
        for pf in formats:
            if pf.id not in affected_ids:
                continue
            readiness = emit_pricing_readiness(db, pf, requirements=requirements[pf.id])
            gate_error = None
            try:
                ensure_percentile_ready_for_generation(db, pf)
            except ValueError as exc:
                gate_error = str(exc)
            category = readiness["code"]
            if category not in matrix or (category == "READY" and gate_error):
                category = "Other blockers"
            if pf.id in explicit_ids:
                matrix[category] += 1
            for missing in readiness["missingSources"]:
                key = missing["source"]
                reasons = []
                if ":kazakhstan:" in key:
                    reasons.append("Kazakhstan requires the exact national key and an assigned competitor")
                if not missing["sourceListIds"]:
                    reasons.append("no active Emit group matched the extracted source key")
                if not reasons:
                    reasons.append("no verified positive output resolved to the exact configured key or alias")
                missing["rehearsalReasons"] = reasons
            emit("format_result", id=pf.id, code=pf.code, explicit=pf.id in explicit_ids,
                 readiness=readiness, preparation_gate_error=gate_error)
        if configuration_hash(db) != config_before:
            raise RuntimeError("Source or business configuration changed during the rehearsal.")
    emit("committed_to_test_only", seconds=round(time.monotonic() - started, 3),
         explicit_format_matrix=dict(matrix), explicit_formats=len(explicit_ids))


if __name__ == "__main__":
    main()
