# Phase 1.6 regression results

> Current follow-up: the regular percentile blocker is fixed locally. Phase 1.6 remains PARTIAL and production remains HOLD. See the follow-up section for the latest evidence.

**Release verdict: HOLD.** The test suite preserves confirmed defects as strict expected failures. A strict unexpected pass requires rechecking the fixture or confirming a repair. The fixture database was isolated. No production contact, correction, matching job, deployment or production recalculation occurred.

## Prior v9 audit coverage

`backend/tests/test_phase_1_6_matcher_audit.py` adds 99 cases. The 88-case wrong-variant matrix runs both real rematch entry points with scorer outputs 90, 95, 98 and 100. It checks item assignment, regular SQL price eligibility, primary ownership and exact saved association creation. Additional cases cover wrong primary reuse, wrong reference seeding, three missing/malformed cases, two valid representations, duplicate ownership and placeholder regular fallback, Emit publication, and equivalent concentration notation.

| Outcome | Evidence |
| --- | --- |
| PASS | The eight remaining wrong-variant families are rejected at all four tested scores in both entry points. The other variants pass at the scores shown in the matcher report when below their observed false acceptance thresholds. |
| FAIL, strict XFAIL | Lefol Lamira 98 and 100 in both paths, Nazopheron all scores in both paths and Hilo 98 and 100 in both paths. The item is wrongly assigned. In these fixtures the regular resolver still rejects pricing, and no authoritative association is created. |
| FAIL, strict XFAIL | A wrong Furacilin primary is reused and resolves as eligible. Exact reference-SKU synchronization can create the wrong primary. |
| FAIL, strict XFAIL | Emit Python publisher derives a price from a placeholder primary when the source is otherwise eligible. An independent eligible control verifies the publisher ran. PostgreSQL counterpart identified by code inspection. |
| FAIL, strict XFAIL | The canonicalized concentration/total-dose equivalence is rejected. |
| PASS | Tested missing/malformed labels create no authoritative goods claim, valid padded reference SKU with tested punctuation/package or regional forms remains eligible, regular fallback blocks placeholder and duplicate numeric ownership. |

## Suite scope

The audited files were `test_phase_1_6_matcher_audit.py`, `test_provisor_matching_integrity.py`, `test_provisor_goods_id_matching.py`, `test_sap_provisor_admin_matching.py`, `test_competitor_code_mapping_catalog.py`, `test_competitor_price_list_replacement.py`, `test_percentile_differential_postgres.py`, and `test_matching_cache_foundation_postgres.py` under `backend/tests/`. The fixture used SQLite for the new decision matrix and PostgreSQL 16.16 for the PostgreSQL suite.

The existing regressions exercise conflicting manual/automatic decisions, padded and duplicate codes, stale approvals, refresh preserving rejection, version/dependency changes, retries, snapshot republishing and readiness races. The new exact and Emit regressions cover local counterexamples. The new wrong-owner and placeholder cases still need cross-publisher PostgreSQL and refresh-to-republication fixtures before release.

During the v9 audit, only documentation and regression tests changed. Pre-existing protections for trusted Furacilin ownership, stale manual approvals and v9 dependency contracts are preserved. The residual defects share authority paths across matching, persistence, and publishers. A narrow change has not been validated against legitimate sparse-reference, explicit review, equivalent-package, and multi-format cases, so the runtime remains unchanged.


## v10 completion pass

The code changes are confined to `competitor_matching.py`, `competitor_percentiles.py`, and `matching_cache/dependencies.py`. `test_phase_1_6_matcher_audit.py` now expects the repaired cases to pass. The v9 expected failures above document the starting baseline.

| Verification | Result |
| --- | --- |
| Wrong variant score matrix | All 88 cases pass. Both rematchers reject the tested contradictory offers, with pricing and authority checks. |
| Exact identity | Reference seeding rejects the wrong Furacilin package. Both rematchers block repeated wrong-primary reuse and regular publication in the tested paths. |
| Regular legacy row before rematch | Confirmed blocker in the regular resolver. Tests are strict XFAIL on SQLite and PostgreSQL. |
| Emit 62413 direct numeric fallback | Passed on SQLite and PostgreSQL with a valid control offer and a placeholder offer in the same eligible list. |
| Valid evidence | Existing tests preserve padded SKUs, independently approved offers/substitutes, ordinary verified goods, and current row approvals. Equivalent 40 mg/ml × 2 ml and 80 mg/2 ml now passes with independently verified reference SKU. |
| Targeted audit and integrity suite | 135 passed, 2 strict XFAIL, 2 SQLite skips in the preliminary PostgreSQL-enabled run. The broader run includes the final expanded repeat/publication assertions. |

The new resolver-blocker fixtures do not authorize a broad historical backfill. PostgreSQL production-scale performance, untouched legacy regular rows, direct relink and materialized publication lineage remain release gates.

**Final eight-file suite on PostgreSQL 16.16 and SQLite:** 316 passed, 0 unexpected failures, 2 skipped, and 2 strict expected failures in 298.85 seconds. The skips are the SQLite variants of the PostgreSQL bind-limit and cache-materialization cases. The expected failures independently demonstrate the same regular publication blocker on SQLite and PostgreSQL. Before rematching, the unchecked Furacilin row resolves via the incorrect catalog primary and creates a regular percentile. Both engines block that row after either rematcher marks the contradiction. The suite also exercised the pre-existing PostgreSQL percentile differential and matching-cache foundation fixtures.

## Regular publication blocker follow-up

The focused SQLite/PostgreSQL run passed all six cases covering the two original blockers, the mixed compatible/incompatible relink and publication cases, and the existing Emit numeric placeholder protection. The broader eight-file suite includes the existing approval replay, saved match reuse, differential publication, worker retry, dependency and snapshot coverage. The new Emit stored-product and SKU fallback probes retain strict expected-failure designations only for a confirmed placeholder-derived percentile.

### Query plan and runtime implications

PostgreSQL stages its existing resolved scope, streams candidates in 2,048-row partitions, inserts only conflict IDs, and clears staged identity with a set operation. There are no per-offer database queries and the extra passes use temporary relations. Relink streams only the requested lists and validates in 200-row batches. Its write rechecks the selected product PK and uses current goods ownership (goods-ID index) and the existing rejection policy. Python and PostgreSQL use the same bounded label parser cache.

An isolated PostgreSQL 16 synthetic plan with 500,000 items, 20,000 products and a 100,000-row staging table used the price-list index for a four-list selection (2,000 rows, 1.4 ms). The staged validation projection used a hash join (24.1 ms), and the temporary update for 14,286 conflicts used a hash join (22.4 ms). These are component plans with synthetic data. They exclude client transfer, parser cost and the existing percentile calculation. Production-like end-to-end runtime and label distribution remain unverified.


The final focused rerun passed six tests and reproduced four expected failures: the stored-product and SKU Emit placeholder routes on each database engine. The isolated 621-row SQLite relink probe also passed across batch boundaries and on a repeated call (414 compatible links and 207 conflicts).

A label-only benchmark on the final code processed 100,000 comparisons in 0.42 seconds for 500 base labels and one differing label in seven. With 20,000 base labels that rose to 8.95 seconds. The intentionally cache-thrashing workload with 20,000 base labels and every pair different took 56.93 seconds. These timings exclude database work. Run a production-like isolated workload with real label cardinality before release and set the acceptable runtime and memory limits there.

The first broad run exposed two older relink fixtures whose positive cases had no offer descriptions. The relink scope and successful-assignment tests now supply compatible labels in `test_competitor_price_list_replacement.py`. Missing and malformed description cases remain covered by the mixed regular-publication test. A separate rerun also verified that the eligible alternate uses a matching row fingerprint, and the contradictory historical goods-level approval remains ineligible.

**Final broad run, PostgreSQL 16.16 and SQLite:** 320 passed, 0 unexpected failures, 2 skipped and 4 strict expected failures in 203.95 seconds. Both formerly expected-failing regular publication cases passed as ordinary tests. The remaining expected failures are the two Emit placeholder paths on each engine. The skips are the SQLite variants of the PostgreSQL bind-limit and cache-materialization tests.

## Emit publication follow-up

The original six numeric/stored/SKU cases passed with `--runxfail` before removing the four expected-failure designations. Added distributor-SKU coverage, repeat publication, mixed-source rows, exact approved alternate, stale approval fingerprint, rejection and historical global mapping cases. A distinct strict fixture detects the remaining direct competitor-price materialization bypass.

Isolated PostgreSQL benchmark of the scoped candidate query and stage used 36,000 offers over 60 lists, 200 repeated brand/dose/pack labels, description variants, known wrong package rows and placeholders. For 12,000 selected offers, the stage accepted 10,927 in 3.44 s. The candidate query used a bitmap scan on the list-leading match-key index, with an observed execution time of 2.83 s. PostgreSQL uses 2,048-row streaming and array batches and resolves candidates once for values and counts. The plan still contains correlated indexed checks for rejection/ownership. These are server-side checks within one query. A production-sized label and approval distribution with a baseline comparison remains a release gate.

**Broad Phase 1.6 regression run:** 328 passed, 2 SQLite skips, 2 expected failures for the direct legacy sink (one per engine), and zero unexpected failures. The final focused SQLite/PostgreSQL rerun passed 10 tests with those same two direct-materialization expected failures. A separate SQLite selection passed 11 global Emit, multiprice, percentile, and coverage fixtures. Synthetic positive fixtures now supply offer descriptions. The additional percentile-row endpoint probe returned `Medservice` where its test expects `Emiti`. The exact failure also reproduces with the Git HEAD publisher substituted in memory, so it is tracked as a pre-existing failure outside the selected suite.

## Direct materialization and v10 replay follow-up

The two direct legacy blocker cases passed with `--runxfail` before the markers were removed. The initial v10 replay regression failed because the pre-guard materializer did not raise on a known contradictory candidate. The same fixture passed after the cold write guard, and the good v10 snapshot took the cold then warm paths. The expanded direct fixture also exercises repeated legacy and assigned refresh sinks with a correct primary and exact approved alternate. Raw endpoint persistence is exercised separately with a valid padded SAP SKU and wrong package/placeholder controls.

The focused final-state run passed five cases and reproduced two expected failures for stale Emit fanout, one per engine. The stale aggregate copied to another format even though its fixture's only raw input was an unapproved placeholder. This is a release blocker. The materializer tests exercise current approval rejection, same-contract wrong identity, and cold/warm reuse.

The isolated PostgreSQL direct-selector benchmark used 50,000 offers over ten lists with 200 repeated brand/dose/package combinations. The query selected 5,000 rows from one list, validated 4,705 in 0.478 s, and used an indexed list condition. The isolated selection plan ran in 231 ms. Materialization uses 2,048-row streaming and no per-offer database round trips or fuzzy rematching. The estimate excludes final inserts, complete snapshot workload and production-scale label/dependency cardinality.

**Final eight-file regression suite:** 333 passed, zero unexpected failures, two SQLite skips, and two strict expected failures in 219.49 seconds. Both original direct materialization cases pass normally on SQLite and PostgreSQL 16.16. The only expected failures are the stale Emit fanout reproductions. Fresh v10 creation, valid cold materialization, warm reuse, approval rejection, dependency/source revision coverage and corrupted same-contract snapshot rejection passed in the suite.

## Cached fanout follow-up

The two original stale-aggregate cases passed under `--runxfail` before removal of their markers on SQLite and PostgreSQL. New fixtures exercise duplicate publication, exact-filial scope, approved alternatives, revoked approvals, changed offer price, altered aggregate output, policy mismatch, changed goods ownership, and guarded regeneration. The fanout copy runs inside a savepoint and includes a verification step after writing.

The isolated PostgreSQL benchmark used 36,000 offers across 60 lists and 200 label/quantity combinations. A 20-list rebuild read 12,000 scoped offers, admitted 10,927, and completed in 1.98 s. Two verified copies of the 21,000 aggregate rows took 3.58 and 3.68 s. This sample had two verified hits. Legacy cache entries without manifests have a 100% reuse miss rate by design. In this workload a verified copy costs more than rebuilding because it hashes the inputs and outputs before and after copying. The figures are local and precede the final revision-query batching and live scope check. The production cache-hit rate, end-to-end cost and worker contention remain unknown.

The PostgreSQL migration was applied twice in an isolated rollback transaction. It remained idempotent and created zero provenance rows. Legacy rows are therefore held until the guarded builder certifies a scoped generation. The regression suite includes a mutation injected between copy and post-verification. The copy savepoint must roll back if that mutation changes the eligible input digest.

**Eight-file regression suite:** 337 passed, zero failures, two SQLite skips, zero expected failures on SQLite and PostgreSQL 16.16. A final 16-case focused run after the live-scope and dispatch checks passed, including the PostgreSQL differential copy, SQLite and PostgreSQL checked repeat/failure cases, global dispatch and set-based SQL fixtures. The original two expected failures now pass normally on both engines.

## Final local readiness checks

Four end-to-end fixtures exercise SQLite and PostgreSQL local versus canonical Emit: existing physical and aggregate prices without a manifest, misleading preparation readiness, export visibility, scoped build, injected publication failure and rollback, repeated generation, mutated source input, and empty-result fallback. The PostgreSQL direct empty path is explicitly exercised for its self-conflict. Existing approval and mixed publisher tests cover revocation and regular interaction at publication/cache level.

A wider five-case pricing selection returned one pass and four failures. Three tests still expect previously stored Emit rows without provenance to be pricing inputs. They fail because those inputs disappear from pricing, confirming the compatibility impact of the guard. The selected regular percentile test passed. The fourth is the known endpoint assertion expecting Emiti for a Medservice request, independently reproduced previously with the baseline publisher. These failures were retained and were not retargeted to make the readout green.

The four end-to-end cases passed. In the one-SKU PostgreSQL fixture, generation issued 40–50 SQL statements. Local generation took 0.110–0.153 s and canonical generation 0.096–0.276 s. This includes the branch/reference and price-list persistence work. SQLite recorded the same outcomes. Timings are diagnostic and were collected alongside other local tests.

A separate isolated PostgreSQL run used 30,000 offers over 30 lists, 200 products and three price formats. The six selected lists contributed 6,000 offers. Scoped rebuild took 3.977 s (30 SQL statements). Verified fanout to the two targets took 6.218 s and 6.126 s (43 statements each). Preparation metadata for three formats took 0.047 s (17 statements). Pricing projections took 2.859, 2.805 and 2.827 s (13 statements each). The representative single-list plan used a bitmap index scan on the list-leading `ix_competitor_price_list_items_pl_provisor_goods` index. These counts include client statements, with offer data streamed in batches. Memory and production tail latency were not measured.

A second PostgreSQL connection continued reading the previous verified output while a bounded rebuild was uncommitted. A competing writer did not acquire the format lease within 100 ms. Rollback kept the previous output. A subsequent committed rebuild exposed the complete new output and the old target proof was rejected. This covers cooperative writers for the same format. Crash recovery across worker restart, direct database writers outside the lock protocol, and a production-like concurrent multi-format workload remain unverified.

**Core Phase 1.6 rerun:** 337 passed, zero failures, two SQLite-only skips, and zero expected failures. The skipped cases require the PostgreSQL protocol bind limit and PostgreSQL snapshot materialization. Their PostgreSQL variants ran and passed. The four new availability cases ran separately and passed as observations of the current behavior, including the availability failure.

## Readiness and PostgreSQL locking verification

The four local/canonical readiness fixtures were revised to require an actionable block when provenance is absent or stale, preserve historical export values, and reject a price-list write when an input changes during generation. They exercise a successful verified build, repeat generation, failure rollback, and direct empty-input generation after removing the Emit requirement. The wider pricing compatibility probe uses pre-existing fixtures seeded with unverified Emit rows. Their prior successful fallback is now intentionally blocked. The previously reproduced report endpoint mismatch remains separate.

The disposable PostgreSQL archival rehearsal selected 1,000 of 30,000 offers. Scoped rebuilding took 0.520–0.658 s (30 SQL statements). Readiness/provenance verification took 0.295–0.340 s (16 statements). The reader saw the previous value before commit and the contending writer timed out at the tested 100 ms bound. Rollback and retry passed.

The current local/canonical regression selection passed four cases on SQLite and PostgreSQL. It included missing source, a verified source alongside an unverified selection, late failure rollback, and an empty non-Emit format through the direct entry point. The seven-case wider compatibility probe returned two passes and five failures. Four fixtures require legacy unverified Emit results and now get the deliberate block, including one workflow success expectation. The prior five-case probe had one pass and four failures: three legacy pricing expectations failed after the silent fallback, and the same unrelated Medservice/Emiti report endpoint assertion failed on the baseline publisher.

For a one-SKU PostgreSQL fixture, verified generation took 0.220–0.309 s and 79–80 statements, compared with 48–49 statements in the prior readiness review. The empty non-Emit case used 45 statements. A separate 200-SKU PostgreSQL retry after the live regeneration lock released took 1.017 s and 76 statements. The attempted direct generation while that format was locked returned a conflict in 0.054 s. These timings are from isolated tests and do not prove production-scale contention or latency. The added source checks read batches through existing indexed scopes and use no per-offer SQL round trips.

**Core Phase 1.6 suite:** 341 passed, zero failures, two SQLite-only skips, zero expected failures. PostgreSQL 16.16 variants covered the PostgreSQL bind-limit and snapshot materialization cases. The separate focused availability rerun passed all four final tests. The wider compatibility selection is reported independently because it includes legacy fixtures whose success contract deliberately changes.

## Final integration results

The targeted compatibility selection produced eight passes and one known report failure. Each of the four pre-existing pricing cases now has a passing legacy-blocked and verified case. The verified cases use the normal guarded builder and retain the original positive calculation assertions. The lone report failure also reproduced on the previous publisher and remains visible, with no skip or expected-failure marker.

The additional PostgreSQL rollout regression covers reviewed and rejected row fingerprints, populated catalog and manual approval revisions, v9/v10 cache eligibility, archive preimages, a contention timeout and rollback/retry, exact-scope regeneration and generation. Its realistic acceptance scope is an isolated fixture rather than a current production extract.

### PostgreSQL workload measurements

The approval benchmark used 24,000 offers in 30 lists, 200 products with longer manufacturer/package-style labels, two branch formats with active assignments, 20 exact reviewed/rejected row keys, and populated catalog and approval revisions. A four-list rebuild accepted 2,959 of 3,200 rows in 1.072 s (33 statements). Verified fanout took 1.193 s (43 statements). Format readiness took 0.438–0.499 s (18 statements). Generation for 200 SKUs took 1.101 s in Almaty and 1.327 s in Astana (83 statements each). The Astana run supplied its own branch-2 stock and cost references after the preparatory run hit the expected missing-stock validation. Export projections returned 20 priced SKU cells per format in 0.028–0.046 s (four statements each). The scoped 3,200-row selector used a bitmap index scan on `ix_competitor_price_list_items_price_list_id`, with 1.742 ms execution time.

The independent rollout fixture tested the same scoped write lease against a competing PostgreSQL writer with a 100 ms bound. Before-images, previous output and the comparison scope survived rollback. The retry committed only the intended replacement. The benchmark and lock drill used isolated synthetic data. Production-equivalent memory, concurrent throughput and tail latency remain unmeasured.

The core Phase 1.6 rerun passed 341 tests with two SQLite-only skips. The PostgreSQL matching-cache module including the new integration rehearsal then passed all 48 tests. These runs overlap and are reported separately. The focused compatibility selection returned eight passes and the one previously reproduced report failure. No test was skipped or marked expected-failing to conceal that assertion.
