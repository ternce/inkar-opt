# Phase 1.6 release checklist

| Gate | State | Evidence and closure |
| --- | --- | --- |
| Local implementation complete | Complete for tested Phase 1.6 safeguards | Identity, snapshot, materialization, provenance and generation readiness guards are implemented. No runtime changes were needed for this integration pass. |
| Local regressions complete | Complete for Phase 1.6 scope | Run the core and targeted compatibility suites. Track the pre-existing report assertion separately. |
| Historical cleanup ready for review | Historical review only | The archived inventory is traceable. Obtain current physical source lineage, exact PK/preimages and approved evidence before turning a row into an operation. |
| Production read-only verification complete | Pending | Independently authorize the bounded audit, map current source/format and publication dependencies, and verify production-like telemetry. |
| Deployment authorized | HOLD | Requires a review of exact scopes, worker coordination, rollback, existing published output protection, and an explicit operator decision. |

## Rollout sequence for operator review

1. Inventory authorized scopes and their active consumers. Capture current source publication, approval and dependency revisions, generated outputs, and existing manifest snapshots read-only. Run the indexed preflight under bounded PostgreSQL timeouts. Obtain owner sign-off for each scope.
2. In a separately authorized window, apply the additive provenance migration before the code references the table. Use a transaction and bounded lock/statement timeouts. An empty table preserves stored rows and certifies zero aggregates.
3. Pause or queue affected refresh, matching, preparation, fanout, and price generation jobs and drain in-flight workers. Keep currently published price lists serving. Deploy Phase 1.6 code with generation still gated. Enabling fail-closed readers while required manifests are absent makes selected inputs unavailable and blocks new generation. Reusing old pricing code for new generation would restore the unsafe fallback.
4. Under the existing deterministic lock order, acquire all participating format IDs in sorted order, then source IDs in sorted order. Archive exact preimages before any authorized correction or rebuild. Apply only independently confirmed association-level corrections. Keep unresolved groups and historical placeholder offers. Record source, approval, catalog and dependency changes. Build matching snapshots with the current contract and retire affected reuse keys through scoped revision changes. Guarded builds produce provenance and percentile output in one transaction. Check proof, source/approval revisions, exact scope counts, and output changes before commit.
5. Verify readiness for every affected local/canonical reader and generation job. Compare candidate generation with old published lists, inspect diffs and get explicit activation approval. Resume only validated scopes. Check source-to-format fanout, stock/pricing source coverage, latency, wait limits and publication completeness.
6. On failure before commit, roll back and retain the old published prices. After commit, keep generation paused for failed scopes. Restore exact approved preimages only after checking current postimages/dependencies. Keep the additive schema and archive during application rollback. Never restore unverified aggregate authority just to restore availability.

Do not combine approval of this checklist with authorization to run production access, migrations, corrections or generation.

> The table below records the previous audit. The clean release-candidate rehearsal is on HOLD. See [stabilization results](PHASE_1_6_STABILIZATION.md), [original rehearsal](PHASE_1_6_REHEARSAL.md), and [operator handoff](PHASE_1_6_OPERATOR_HANDOFF.md).
