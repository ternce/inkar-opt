# Phase 1.6 safe cleanup plan

> Current follow-up: the regular percentile blocker is fixed locally. Phase 1.6 remains PARTIAL and production remains HOLD. See the follow-up section for the latest evidence.

**BLOCKED.** This is a dry-run design. Current production row keys, baseline values, dependencies and reviewer sign-off are pending. The 34 confirmed historical offers are evidence for investigation. Current lineage must be independently established. The 17 verified legitimate exclusions must be protected. Restoring 14 global identities in a fixture admitted 143 additional unreviewed offers, so restoration requires source-scoped evidence.

## Candidate receipt and approvals

Assign each candidate one disposition: CONFIRMED_WRONG for an independently demonstrated contradiction, REVIEW_REQUIRED for a plausible problem requiring evidence, VERIFIED_LEGITIMATE for positive identity evidence, and UNKNOWN where evidence is unavailable or unreliable. Only CONFIRMED_WRONG may enter a correction manifest, subject to explicit approval.

For every candidate record capture plan ID, exact table and primary key, product ID and original SAP SKU, current goods ID, supplier/source, filial, publication/list, source-row identifier and fingerprint, original decision, approval actor and evidence links. Compare dosage, strength and composition, form, package quantity, mass or volume, manufacturer and reference ownership. Use supplier provenance and row fingerprint against ID reuse. Keep shared goods, disputed equivalence, missing evidence and conflicting human approvals in a review queue. Obtain separate identity-review and production-operator approvals for each exact operation and its expected preimage. An independently verified contradictory owner vetoes an ordinary historical approval. Preserve approvals as audit evidence.

| Target and key | Candidate future operation | Verify / restore |
| --- | --- | --- |
| `products.id` | Clear only the incorrect primary, or replace with an independently verified correct goods ID. Predicate includes exact product ID, original SAP SKU and current goods ID. Preserve rightful owner and equivalence decisions. For 62413 require the five exact PKs and separate documented evidence. | Read back PK, SAP code, old/new owner set, linked approvals and affected formats. Secure full before-image. Restore exact prior value only under explicit rollback approval and matching postimage. |
| `source_goods_matches.id` | Revoke or remove one proven invalid saved authorization after snapshotting the full row. Predicate includes product, goods, source and stored decision fields. | Read back exact PK and verify no surviving path authorizes the same wrong row. Restore archived row where approved, with uniqueness and owner checks. |
| `competitor_code_mappings.id` | Review and supersede only a proven invalid mapped approval, preserving history and exact row identity. Confirm source, supplier, fingerprint, SAP link, external key and decision. | Check correct and rejected neighbors unchanged. Rollback from approved full before-image with conflict checks. |
| `competitor_price_list_items.id` | Quarantine or clear a wrong derived assignment only if snapshotting confirmed provenance and all relevant before-values. Preserve raw price, item and reference evidence. | Read exact item/list/fingerprint, then check current consumers and downstream rows. Rollback the exact assignment under the postimage rule. |
| `product_substitute_matches.id`, `provisor_goods_map.id` | Review specific linked records separately. Include a proposed operation only when the record is independently invalid and its dependent format behavior is understood. | Verify exact relation, format scope, approval and other valid uses. Keep full before-image. |
| `competitors_prices.id`, snapshot publication IDs and percentile groups | Record affected publication keys and lineage. Derived materialization requires a separate approved release after corrected inputs are proven. | Verify source provenance and compare per-format/branch sample membership offline. Use separately approved snapshot/price rollback. |

## Order, concurrency and reversibility

1. Fix and fixture-test authoritative writers and consumers first, including both publishers, refresh, manual veto and scoped restoration. A durable exception/rejection should authorize or block the reviewed product + goods + source/supplier + filial + provenance scope. A per-row approval needs a fingerprint and expiry/review rule for changed provenance. Test the rightful owner, repeated offer, reused ID, changed supplier, conflicting owner and all 143 spillover counterexamples.
2. Under separate approval, collect bounded read-only production evidence. Generate an immutable dry-run manifest and rollback manifest with full expected preimages, dependency keys, expected postimages and hashes. Independent reviewers approve each operation. Require current baseline equivalence even if a historical ID reappears.
3. At a separately approved maintenance gate, coordinate the matching, import/refresh, cache publication and pricing job owners to pause affected cohorts and drain in-flight work. Confirm scope and dependency revisions. Follow the application lock order for goods then products and acquire scoped row locks in a reviewed transaction. Coordinate other writers explicitly. Abort the entire batch on any preimage or dependency mismatch.
4. Under that transaction, establish the reviewed prevention rule, correct bad exact authorities, then revoke invalid scoped approvals/saved associations and correct derived item links if separately approved. Verify expected per-table counts, rightful owner invariance and durable revision changes before commit. Roll back the whole batch on any failed assertion. Idempotency is keyed by approved plan and operation identity with a recorded postimage. A present postimage without a corresponding approved receipt requires review.
5. Confirm targeted invalidation and new snapshot behavior before permitting affected workers to resume. Validate the same cohort after retry and refresh. Validate sample differences and affected active formats read-only. Any publication or derived-price generation requires separate approval. Restore only exact impacted records, in reverse dependency order, from secured before-images after confirming postimages still match. Preserve dependency invalidation history and require separate approval to activate a previous publication.

## Pricing consequence and read-only diagnostics

A stored mapping can be unused. Raw item presence establishes source evidence. The assignment/version and source-list selector establish whether an offer is currently eligible. A materialized row establishes use by that publication. Percentile and generated price impact require proving the consuming format, branch, publication version, selected groups, pricing strategy, and input dependency. `competitor_price_lists.py` writes assigned and legacy materializations. Regular and Emit/multiprice publishers can resolve samples differently. `pricing.py` `load_percentile_price_cache` and the pricing workflow can consume these outputs where configured. The historical projection shows 443 affected product-competitor groups losing their last eligible sample. Current group impact requires current evidence.

For authorized operator review, use the existing bounded `provisor_production_readonly_audit.sql` plan first. For exact current item keys established independently, the following diagnostic can locate stored materialized prices. Bind `verified_item_id` and `verified_list_id` as psql inputs. Confirm the source list/source/filial and item fingerprint against the audit manifest before counting these rows. An identical ID alone cannot establish lineage.

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '8s';
SET LOCAL lock_timeout = '1s';
SELECT i.id AS source_item_id, i.price_list_id, i.product_id AS stored_product_id,
       i.provisor_goods_id, cp.id AS materialized_id, cp.price_format_id,
       cp.product_id AS published_product_id, cp.source_price, cp.price_date, cp.match_type
FROM competitor_price_list_items AS i
LEFT JOIN competitors_prices AS cp
  ON cp.source_item_id = i.id AND cp.source_goods_id IS NOT DISTINCT FROM i.provisor_goods_id
WHERE i.id = :'verified_item_id'::integer
  AND i.price_list_id = :'verified_list_id'::integer;
ROLLBACK;
```

Verify the plan and provenance before operator execution. Percentile rows do not provide complete item-level lineage. On an isolated snapshot, enumerate active assignment/source selection by format and filial, then compare baseline, current Phase 1.6 and proposed eligibility. Compare distinct competitors and groups with sample gains/losses or thresholds crossed. Compute the percentile deltas with the same existing publisher and configuration in fixtures. Check which active generation actually consumed each affected group before claiming a published price changed.



## v10 dry-run gate

Record the old snapshot matcher/dependency contract, current publication pointer, target v10 contract and expected revision effects in each approved manifest. Before approval, require evidence that regular publishers and any bulk relink path cannot re-admit the exact contradictory row before the rematcher runs. Identify the exact current row PKs, current preimages, relevant snapshot/publication IDs and consuming price formats. Those records remain unavailable within this local-only audit. Retain the BLOCKED disposition and fail closed on any preimage or dependency difference. This plan does not authorize recalculation or publication.

The immediate design target is an authoritative eligibility decision tied to the source-row identity, candidate product and goods ID, source and catalog evidence, and matcher/dependency revision. Use the same decision for reference/import, regular and Emit publication where supported. For confirmed contradictions, test persisted fallback without a preceding rematch, bulk import, approval replay and existing materialized snapshot reuse. Preserve independently verified source-specific equivalents with exact evidence and scope. Size any backfill on an isolated copy, compare eligible coverage and percentile deltas to baseline, and bound the database plan before seeking operational approval.

The [archived row inventory](../provisor_historical_coverage_audit.csv) identifies the 34 wrong-owner source records by historical item and list and includes the materialized-price rows. Examples include 7495 (Aquadetrim 4,000 IU SKU assigned 10,000 IU goods 262895), 4943 (Faringosept mint assigned lemon goods 45933), and 13071 (Sumamigren №2 assigned №6 goods 25144). These keys fix the scope of archive evidence. Each current cleanup entry still requires an independently confirmed live association and expected preimage from an authorized read-only review. The historical Furacilin offer 128779 is a legitimate №100 record, so it must remain outside any wrong-owner correction manifest.

## Regular publication repair and cleanup gate

A future regular rebuild applies the shared contradiction guard even on untouched rows. Existing published records may predate the guard. Keep their original inputs and publication lineage in the dry-run manifest and compare the affected group membership on an isolated snapshot. No rebuild, invalidation, or cleanup is authorized by this patch. Current source keys, preimages, dependency revisions, derived results and independent identity evidence remain prerequisites for production correction. The Emit fallback paths require separate release review. Cleanup remains BLOCKED.

The existing read-only SQL audit is a linkage audit. When estimating future regular-percentile effects, validate its candidate rows through the shared structural guard against an isolated extract. A SQL-resolved product candidate alone is insufficient evidence of a publishable sample.


## Emit release gate

The stored and SKU placeholder fixes apply to newly evaluated Emit input. Existing canonical percentile rows, source summaries, cached price-format data and direct materializations may predate the guard. An authorized migration plan must establish provenance, scope impacted price formats, validate direct and snapshot sinks, and prove that stale results cannot be reused. This follow-up does not authorize cleanup, rematching, snapshot activation, or recalculation. Cleanup remains BLOCKED.

## Direct and snapshot cleanup gates

The new Provisor materialization key forces a cold identity check before old v10 materializations can be reused by that path. Guarded rejection does not remove source evidence or currently active historical outputs. Before any separate migration, inventory existing direct rows and cached Emit aggregates, including how every downstream reader consumes them. Add durable Emit publication provenance tied to source generation, approval/dependency revision and identity policy. Prove that legacy aggregates fail closed under both copy and read paths. Stage any invalidation and replacement by exact authorized format/source scope. No migration or cleanup was executed.

## Bounded operator review for legacy Emit aggregates

The additive migration creates an empty manifest table. It does not certify or change existing percentile rows. Current aggregates lack a policy marker and offer lineage. Age, value and goods IDs cannot distinguish a legitimate historical aggregate from a contaminated one. An aggregate is reusable only when its exact current manifest verifies, with legacy rows retained as evidence.

For an explicitly authorized read-only session after schema availability, use a single reviewed format and physical source list. Bind the named psql variables to approved keys and inspect the plan before expanding scope. No operator action was executed.

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '8s';
SET LOCAL lock_timeout = '1s';
SELECT price_format_id, source_scope, policy_fingerprint, input_fingerprint, output_fingerprint
FROM emit_aggregate_provenance
WHERE price_format_id = :'format_id'::integer;
SELECT source_key, branch_name, competitor_name, percentile_scope,
       count(*) AS rows, count(value) AS priced_rows
FROM competitor_price_percentiles
WHERE price_format_id = :'format_id'::integer
  AND competitor_price_list_id = :'list_id'::integer
GROUP BY source_key, branch_name, competitor_name, percentile_scope;
ROLLBACK;
```

Before the schema change, the manifest check is unavailable and existing rows must be treated as unverified. Inspect the national scope separately by exact format, source key and percentile scope, because those rows have no physical list ID. Enumerate active assignments and selected percentile configurations for the reviewed formats, then trace generated price-list versions and stored comparison inputs. Assess sample membership in an isolated copy. Capture exact preimages and approval for every format/source before allowing a scoped guarded replacement. Existing generated prices and manual exports remain separate lineage questions. No bulk delete or recalculation is required by this plan.

Rollout readiness also requires verifying that pricing preparation treats an unverified cache as unavailable before generation. The pricing projections now exclude such values, while existing inventory and availability reports may still show physical legacy rows. Do not enable the new pricing gate and assume all currently used scopes already have complete manifests. Production-sized validation, cache hit rates for partial rebuilds, and a staged migration/rollback rehearsal remain release prerequisites.

## Final local migration and regeneration gates

Migration PASS on PostgreSQL 16.16 in the disposable fixture. The additive DDL created a unique btree PK and a cascading FK to `price_formats.id`. With 12,000 legacy percentile rows and 3,500 materialized price rows unchanged, the new table was empty. Repeated DDL was idempotent. Rolling back initial DDL removed the table. A rolled-back local FK cascade behaved as specified. The file itself contains no transaction or timeout directives. An eventual migration runner needs explicit transaction boundaries and bounded lock/statement timeouts.

The first install took `ShareRowExclusiveLock` on `price_formats` (also observed `AccessShareLock`). An open parent writer prevented installation; a 500 ms lock timeout produced SQLSTATE 55P03 and rollback. The existing percentile reader still saw its 6,000 rows. Retrying after the writer committed succeeded. Idempotent re-execution does not validate arbitrary pre-existing schema drift. Removing the table after deploying code that queries it would break those readers and lose manifest evidence. Rehearse staged rollback with compatible application code and the additive schema retained.

Scoped regeneration PARTIAL. The tested per-format/per-source transaction publishes values and proof together. An injected failure after output write and before proof creation restored the legacy value on rollback. The existing per-format current manifest covers one exact set. Rebuilding a differently scoped format can invalidate the earlier proof. A successful same-scope replacement supersedes existing aggregate rows, so retaining historic evidence requires an explicit preimage/archive step. Operators need a verified readiness barrier, exact allowlists, preimages, approval, bounded lock and timeout policy, and a per-scope recovery rehearsal. No production action is authorized by this review.

Release remains BLOCKED on an explicit, provenance-aware preparation and generation decision for required Emit inputs. The gate should distinguish a legitimate empty verified scope from missing proof and report the affected format and source. Validate the direct PostgreSQL empty-input lock path, then rehearse archiving and regenerating exact scopes before allowing production-equivalent activation. Benchmark per-format read verification and fanout using realistic concurrent scopes and the intended release latency budgets.

## Scoped archival/rebuild rehearsal

In disposable PostgreSQL, the rehearsal selected format 5 and physical list 1 from 30 fixture lists. It captured the scoped legacy aggregate rows, input offers, source metadata, and any old policy/dependency records under the existing format/source locks. There was no old manifest and no initialized global dependency revision in the legacy fixture. The guarded rebuild and readiness check ran in the same transaction. The first attempt rolled back, including its attempted archive writes, leaving the old P10=120 visible. A retry saved 200 legacy aggregate rows, 1,000 source offers and one source record, then committed verified P10=130. The comparison format retained 115. This is a literal isolated fixture, and none of its IDs or values are production targets.

Release HOLD. Rehearse operator-approved exact scopes with populated approval/revision dependencies and archived before-images. Validate readiness through the intended job and UI paths, the bounded retry policy, and production-like concurrent approval/source changes before approving any migration. Runtime increases from validating again at commit must be measured against actual generation budgets. Existing unverified historical pricing is never made eligible by the rehearsal.

## Final integration manifest and rollout decision

The historical-only manifest at [PHASE_1_6_HISTORICAL_CLEANUP_MANIFEST.csv](PHASE_1_6_HISTORICAL_CLEANUP_MANIFEST.csv) contains all 496 archived offers with source-row provenance, observed links, approval evidence, dependencies and rollback conditions. Counts are 34 CONFIRMED_WRONG, 214 REVIEW_REQUIRED, 17 VERIFIED_LEGITIMATE and 231 UNKNOWN. The UNKNOWN rows lack an independently identified owner in the source audit. All 496 current preconditions and authorizations are explicitly blocked. No current production keys, values, or executable corrections were inferred from the archive.

The fixture rehearsal archived exact source and approval preimages plus a populated revision vector, forced a rollback, retried and published a verified generation. An independent reader kept the old value before commit. A contending writer timed out. The Astana comparison format was unchanged. Production-equivalent data, cache-hit rate and production-only closure criteria still require verification.

The only rollout checklist is [PHASE_1_6_RELEASE_CHECKLIST.md](PHASE_1_6_RELEASE_CHECKLIST.md). Do not enable new generation immediately after deploying the fail-closed code with an empty manifest table. Keep published lists serving, coordinate workers, archive the exact scoped evidence and prepare verified replacements before resuming new generation.
