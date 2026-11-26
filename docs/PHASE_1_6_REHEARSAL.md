# Phase 1.6 isolated regression invocation

Use a fresh archive of the candidate and a clean Python virtual environment with the candidate's backend requirements plus pytest. The 2026-11-26 rehearsal used Python 3.12.0 and pytest 9.2.0. No production environment file is required.

Set ENVIRONMENT=test, PYTHON_DOTENV_DISABLED=1, PYTEST_DISABLE_PLUGIN_AUTOLOAD=1, and DATABASE_URL to a fresh local SQLite file. For PostgreSQL tests create a new disposable cluster listening on loopback only. Confirm the server address, port, database name, and major version through psql before setting TEST_POSTGRES_URL. Set TEST_PROVISOR_LOCAL_POSTGRES_URL to the same disposable database for the PostgreSQL variants of the new audit tests.

Run from the clean candidate archive. Use a separate --basetemp on each invocation.

~~~powershell
$modules = @(
  'competitor_code_mapping_catalog',
  'competitor_percentile_assignments',
  'competitor_price_list_replacement',
  'matching_cache_foundation_postgres',
  'percentile_differential_postgres',
  'phase_1_6_matcher_audit',
  'pricing_engine_targeted_fixes',
  'provisor_goods_id_matching',
  'provisor_matching_integrity',
  'sap_provisor_admin_matching',
  'reports_module',
  'sap_export',
  'manual_vidman_emiti_physical'
)
$tests = $modules | ForEach-Object { "backend/tests/test_$_.py" }
python -B -m pytest -q -ra @tests
python -B -m pytest -q -ra backend/tests/test_provisor_matching_integrity.py backend/tests/test_phase_1_6_matcher_audit.py -k 'postgres or release_pricing_availability'
~~~

The recorded broad run kept TEST_PROVISOR_LOCAL_POSTGRES_URL unset and used the second invocation for the added PostgreSQL variants. The existing matching-cache and percentile differential PostgreSQL modules used TEST_POSTGRES_URL in the broad run.

The SAP balance stock-integrity module has an import dependency on the untracked maintenance script diagnose_sap_balance_json.py. Collection fails on the server 75 baseline and the clean candidate without that script. Keep this dependency outside the Phase 1.6 patch series and track the pre-existing collection error separately.

## Rehearsal results

The focused checks ran on archives of the staged backend tree. Where the relevant tests were scheduled for the final commit, the runner copied in just the named test modules. The logs retain the exact command lines, staged tree IDs and skip reasons.

| Staged change | Focused suite | Result |
| --- | --- | --- |
| Identity and matching writes | Matching-integrity primary protection, stale approvals, exact-row approval, reference SKU, saved fuzzy decisions and refresh rejection | 16 passed, 9 skipped |
| Matching-cache v10 | Context, current snapshot reuse, conflicting v10 snapshot and concurrent dependency updates | 4 passed, 2 skipped |
| Regular and Emit publication | Publication, fanout, differential and provenance | 9 passed, 6 skipped |
| Generation readiness | Scoped availability, precomputed inputs and workflow generation | 7 passed, 2 skipped |
| Additional PostgreSQL rehearsal | PostgreSQL variants and local/canonical Emit readiness | 31 passed, 2 SQLite-only cases skipped |

PostgreSQL version 16.13. The additive SQL migration applied twice in an isolated schema, preserved the pre-existing format row, and rolled back cleanly.

The full backend patch applied cleanly to an archive of server 77. Its focused smoke selection passed five checks and failed the expired-refresh-token reauthentication test. That same test failed on the untouched server 77 commit with the same HTTP 400 path. The worker-specific auth code was preserved.

## Compatibility findings

The standalone competitor percentile suite returned 30 passed and 23 failed. The standalone pricing, reports, SAP export and physical Emit selection returned 178 passed and 13 failed. The 13 failures are in the pricing-engine module. The dedicated reports module and SAP export tests passed in that selection.

On the untouched server 75 baseline, the two broad percentile/pricing modules returned 198 passed and 5 failed. All five names also fail on the candidate. Some failure modes changed, so a common test name alone does not establish that the cause is unchanged. The Medservice/Emiti report endpoint assertion reproduced on the baseline. It remains visible.

Candidate failures include direct SQL fixtures with historical Emit aggregate rows and no proof, preparation fixtures relying on historical canonical rows, and regular Provisor rows with only a saved product ID and no corroborating source evidence. For example, the regular alias test seeds nameless offers and expects a recognized competitor family. Review each failure against the approved eligibility contract. Positive compatibility tests need representative offer identity plus provenance built by the guarded publisher. Negative tests should assert the reported block or exclusion. Leave legitimate sparse-data regressions visible until reviewed.

Verdict is HOLD. The release is reviewable and the tests can be run from a clean export. The compatibility gate remains open. Review the failing cases against the untouched baseline and settle the expected behavior for valid historical identities and unverified Emit inputs before rerunning the complete suite.

The completed 13-module run collected 588 tests and returned 521 passed, 36 failed and 31 skipped in 419.15 seconds. The two failing modules account for all 36 failures. Comparing names against the untouched server 75 run yielded five shared failures and 31 candidate-only failing names. The separate PostgreSQL variant run above covers the local-PostgreSQL selection that was unset for the broad invocation. Its results overlap the broad selection and should be read separately. Workflow SQLite fixtures also emitted background preparation-thread warnings, which remain in the logs.
