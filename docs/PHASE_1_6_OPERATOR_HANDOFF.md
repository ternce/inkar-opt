# Phase 1.6 release rehearsal and operator handoff

Production rollout remains on hold. This is a local review candidate based on server 75's supplied Git baseline.

## Server compatibility

| Host | Supplied baseline | Integration requirement |
| --- | --- | --- |
| 75 API and authoritative PostgreSQL | 341127d090ee1aefb84aae76db056ab1baf0b784 | Apply the five Phase 1.6 commits over this baseline. Confirm the actual running API image and schema. Carry forward the host's Compose layers, mounts, networks and configuration. |
| 77 pricing and Emit worker | ce493d64f8e1faa03589776186c70561dcc15570 | Rehearse the five scoped patches over the worker baseline, preserving its expired Provisor refresh-token recovery. Confirm that the actual worker image and API agree on the schema, matching contract, publication scope, lock order and worker roles. |

The server 75 base already includes stock and mapping/export changes relative to server 77. They are outside the Phase 1.6 patch series. The candidate also excludes the local HEAD-only Provisor auth delta. Image build dates and Git branch names alone do not establish the binary contents.

## Deployment sequence after separate authorization

1. Record deployed image IDs/digests, build inputs or equivalent source evidence, the exact launch arguments and checksums of the host-specific Compose and environment files. Save a redacted effective configuration and keep secret-bearing copies under existing operator access controls. Preserve the branch-specific overrides byte-for-byte. Use the existing role, service selection, networks, volumes and shared database wiring. Compare the rendered service definitions before allowing new images to start.
2. Rehearse the complete change on isolated staging with representative data. Confirm the server-specific patch applications, dependency triggers, required Emit scopes and canonical/target readers. Record expected stock/cost, matching, and price deltas. Keep unrelated historical cleanup out of this deployment.
3. In the authorized window, pause and drain refresh, matching, preparation, fanout and new price generation across both hosts. Keep currently published price lists available and archive their IDs and output fingerprints. Capture rollback image references and database recovery evidence. Verify that both process roles stay gated throughout the cutover.
4. Apply the additive provenance migration once on the authoritative database on 75 with bounded lock and statement timeouts. Verify table shape and foreign key. An empty table certifies zero existing aggregates. Build immutable images for the verified API and worker sources with revision labels. Roll out both applications using their existing host-specific Compose layers and keep jobs gated until both versions are verified.
5. With separate scope authorization, rebuild required matching and Emit inputs using guarded publication under the shared lock order. Check approval and catalog revisions, source/target row counts, canonical and target proofs, and readiness for every affected format. Treat missing or stale proofs as a hold. Review generated candidate diffs and confirm explicit approval before activation. Resume consumers by validated scope with error, lock, latency and output monitoring.

## Rollback

Pause and drain both hosts again. For application rollback restore the recorded image digest on each host using its own preserved Compose layers. Keep the additive table and historical exports. Do not resume pricing on an older reader simply to bypass provenance readiness. If an authorized rebuild or publication must be reversed, compare exact preimages and current postimages and revisions under the appropriate write locks before any scoped restore. Review already activated outputs separately and retain the prior published version until an authorized replacement is verified. Exercise rollback and a failed rollout on staging before the production window.

## Local SQL rehearsal

PostgreSQL 16.13 on 127.0.0.1:55486, database phase16_test. With psql -X and ON_ERROR_STOP=1, opened a transaction, created a disposable schema and one price_formats row, applied the provenance migration twice, checked that the proof table had zero rows and the price format remained, then rolled back and confirmed the schema was absent.
