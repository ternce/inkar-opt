# Phase 1.6 matcher integrity audit

> Current follow-up: the regular percentile blocker is fixed locally. Phase 1.6 remains PARTIAL and production remains HOLD. See the follow-up section for the latest evidence.

**PARTIAL.** The v10 patch guards reference seeding and exact rematching. Existing rows queried without a rematch and bulk relinking require further work. Scores of 90 through 100 carry no independent identity evidence. The original matrix below records the pre-fix audit.

## Architecture and decision points

| Entry point | Identity decision |
| --- | --- |
| Provisor import and refresh | `competitor_price_lists.py` `upsert_provisor_price_list`, `upsert_unified_price_list` and `relink_provisor_items_from_product_goods_ids` preserve explicit decisions and relink imported offers to catalog IDs. Ownership and placeholder checks run here. Structural comparison is absent on the bulk relink. |
| Supplier-oriented rematch | `competitor_matching.py:2602` `rematch_price_list_items` evaluates saved decisions, goods ID, reference SKU, approved substitutes, then fuzzy candidates. Some exact branches return before structural validation. |
| Product-oriented rematch | `competitor_matching.py:4069` `rematch_price_list_items_by_product` synchronizes reference ownership, then ranks exact identities before considering fuzzy offers. The goods ID, reference SKU and approved substitute branches can skip the structural decision. |
| Automatic catalog mappings | `code_mappings.py:1426`, `_product_catalog_source_candidates_for_products` and `auto_match_product_catalog_code_mappings` use shortlisted catalog candidates and apply ownership/rejection guards. The auto-ready policy requires an exact candidate and confidence of at least 99. |
| Background matching and publication | `matching_cache/shadow.py` rematches Provisor input and resolves eligible rows into a snapshot. `matching_cache/materialization.py` checks snapshot context and contract. Percentile publishers have distinct regular and Emit/multiprice resolution paths. |

The two rematchers prefilter at 75. The fuzzy branches require name and combined scores of at least 88 when structure passes and 95 when it is suspicious, with manufacturer and model-specific gates. In the product-oriented path a base score below 100 additionally requires the same first token and name score of at least 97. Missing fields can reduce the combined score by up to six points. Thresholds are tested by forcing scorer outputs at the actual rematch entry points. They are separate from an exact branch assigning 100 after selecting an identity.

## Critical attribute coverage

`competitor_matching.py:675` parses dose, combinations of strengths, form, volume, mass, package quantity, concentration, percentage, IU and selected dimensions and variant tokens. `_strict_structure_decision` at line 909 rejects detected contradictions. A field missing on the candidate side is treated as suspicious under applicable rules. No independent active-ingredient or composition identifier is required. Form sets can share a route token while disagreeing about delivery. A finite set of recognized tokens leaves brand variants outside the check. Manufacturer filtering helps fuzzy ranking and offers limited protection when values are missing or an authoritative branch runs first.

| Regression evidence | Result |
| --- | --- |
| Acyclostad 5 g vs 2 g, Ambro №10 vs №5, Valodip 5/80 vs 5/160, Cefazolin 0.5 g vs 1 g, Equator 10/5 vs 10/20, Amlessa 4/5 vs 4/10, Aquadetrim 2,000 vs 4,000 IU, Furacilin №10 vs №100 | Score matrix exercises both rematchers. See regression report for execution totals. |
| Lefol Lamira 400 vs 175 mcg | Diagnostic false acceptance at 98 and 100 in both paths. Microgram parsing fails to enforce the contradiction. |
| Nazopheron spray vs drops | Diagnostic false acceptance at all four scores in both paths. Nasal route can satisfy the form-set overlap. |
| Hilo-Gel vs Hilo-Dual | Diagnostic false acceptance at 98 and 100 in both paths. Variant identity does not receive a hard comparison. |
| Furacilin №10 using goods 303457 for №100 | Wrong primary permits price eligibility. Exact source SKU with contradictory package can also create the wrong primary in a fresh fixture. |
| Missing strength, missing quantity, malformed label | In fixtures with a numeric goods ID and no primary, all remained non-authoritative under the regular resolver. Other identity branches have separate precedence. |
| Punctuation, N/№, regional suffix, zero-padded SAP code | Valid reference identity survived the tested descriptions. Existing tests cover ambiguous normalized SKUs. |
| 40 mg/ml × 2 ml vs 80 mg/2 ml | Equivalent dose rejected in fixture. The parser compares 40 and 80 as scalar doses. |
| Duplicate goods owner and 62413 | Regular numeric fallback blocks both in the fixture. Emit/multiprice placeholder case has a separate regression. |

**P0** Unchecked exact evidence can create and reuse wrong ownership. **P0** Emit/multiprice has separate identity fallback. **P1** Micrograms, route/form and variant evidence allow false matching decisions. **P1** Equivalent concentration notation can reject legitimate offers. Fix and prove the authority gates before changing fuzzy thresholds. Reuse a defer/review disposition when evidence cannot distinguish products, and retain independent, reviewed equivalent-package evidence.

## Historical and supplied evidence

Authoritative historical reference evidence identifies SAP 1003879 Furacilin №10 with goods 13029 and SAP 1018963 Furacilin №100 with goods 303457. The historical inventory classified 34 of 496 offers as wrong-owner, 17 legitimate and 445 unresolved, across 351 products. Those are historical decisions. The eleven fixtures exercise the reported rejection cases. The supplied IDs are used where available and the other fixtures use synthetic IDs.

The supplied counts are leads for current review: 18,378 catalog records, 6,230 primary assignments covering 6,128 goods IDs, 99 shared groups covering 201 products, 1,140 mapped and 8 rejected Provisor code mappings, 4,347 exact and 99 fuzzy saved matches, 6,854 distinct products across the sources and 150 divergent saved records across 148 products. The five reported placeholder primaries span Rozulip Plus, diapers, an elbow brace, syringes and Grandaxin. Exact current row keys and provenance are required before proposing a repair. Shared goods IDs and different saved/primary IDs require identity review. Changed historical source lineages prevent current conclusions from the old IDs.

Reviewed existing readiness, historical coverage and read-only production audit artifacts. The five requested CSVs were unavailable under their supplied names, including in a search of ignored files: `inkar_matched_products.csv`, `inkar_duplicate_goods_review.csv`, `inkar_conflicting_source_matches.csv`, `inkar_provisor_identity_audit.csv`, `inkar_identity_audit_review.csv`. Dated goods-ID fill backups are present and do not replace approved current evidence.



## v10 implementation and remaining blockers

- `competitor_matching.py` `parse_drug_structure` now parses micrograms, distinguishes Hilo-Gel from Hilo-Dual, and treats nasal route independently of spray form. `_strict_structure_decision` recognizes an explicitly equal concentration × volume and total-dose pair, while continuing to compare independent package attributes.
- Both rematch entry points veto structured contradictions at ordinary exact Provisor keys. Reference synchronization tests source labels before a primary write. Product-oriented rematching retains a scoped `identity_conflict` for an unmatched contradictory candidate so the regular fallback cannot immediately revive it. The rematch tests verify resulting eligibility and no invalid saved exact association.
- Sparse metadata can still leave a contradiction undetected. The matcher has no authoritative independent composition source. Existing approval, substitute and bulk-relink routes require review. A previously stored primary or untouched raw offer can reach regular eligibility before v10 matching, and the original equivalent-description fuzzy retrieval remains conservative even when exact reference evidence can safely resolve it.

## Regular percentile publication follow-up

The two untouched-legacy reproductions now pass on SQLite and PostgreSQL. `provisor_product_expr` resolves the candidate link. `provisor_offer_has_compatible_identity` in `competitor_matching.py` then checks the available offer labels against the catalog name with the existing parser and contradiction rules. Regular publication requires both steps. Bulk relink uses the same comparison before assigning a primary candidate. Confirmed incompatible or unusable descriptions stay unresolved. The mixed-source regression preserves a valid primary, an approved alternate and an equivalent liquid dose while excluding a wrong package, malformed evidence and a contradicting archived approval.

Composition and variants can only be compared where the existing parser captures comparable evidence. Sparse descriptions with independent linkage evidence can still pass in the absence of a detected contradiction. This change supplies no independent composition data.


## Emit publication guard follow-up

Emit now shares a single scoped eligibility stream across SQLite and PostgreSQL. The resolver treats stored product IDs and both SKU fallbacks as candidates and uses the existing structural guard for Emit and Provisor evidence. The numeric path uses the existing verified ownership resolution. A placeholder or recognized unknown identity can reach the validator only through a unique approval for the exact v2 physical-row fingerprint with an approving actor and timestamp and no current rejection. An old global mapping supplies no placeholder authority. Missing descriptive evidence and known contradictions stay ineligible. Manual multiprice sources without Provisor evidence retain their existing behavior.

## Direct and cached materialization follow-up

The legacy and assignment-scoped Provisor writers and the selected-format rebuild now use `validated_provisor_materialization_items`. It combines the existing linkage resolver with `provisor_offer_has_compatible_identity` before a row reaches `competitors_prices`. Placeholder publication through these sinks requires the exact row approval. The source offer remains available for review. The raw Provisor endpoint's older direct writer also validates SKU uniqueness, goods ownership or the permitted reference filial, and label compatibility. It cannot grant an approval without a persisted offer fingerprint. Its companion normalized import keeps the source records.

New and existing v10 snapshot decisions use the same evidence at the Provisor cache write boundary. V10 snapshot metadata alone is insufficient. A contradictory row now causes the cold materialization to fail before any existing competitor prices are replaced.

## Emit aggregate provenance

The guarded Emit aggregation now records one current manifest per price format in `emit_aggregate_provenance`. The manifest binds the normalized physical list, source key, branch and competitor scope to a policy/dependency fingerprint, the ordered eligible offer stream and the persisted aggregate contents. Offer inputs include row identity, resolved product, price, goods/filial and source labels. The same guarded iteration supplies the input digest and the aggregated prices. An exact row-approved alternate is still evaluated under the existing approval and structure rules.

Both engines reject unproven copies. PostgreSQL Kazakhstan aggregation now joins the current selected region keys and branches, so an old regional row from an unselected branch cannot become a newly certified national input.

## Final local readiness review

Matching and pricing availability have separate outcomes. The identity regressions still exercise wrong-package rejection, exact scoped approvals, stale snapshots and blocked legacy Emit copies. End-to-end generation, however, accepts a configured format whose legacy Emit input is excluded by provenance. The migration preserves those rows and intentionally creates no proof for them. This is a pricing-availability failure and keeps release BLOCKED.

## Pricing readiness and locking follow-up

The matching and offer-level policy is unchanged. `pricing.py` now derives required Emit inputs from explicit pricing source selections and the active-assignment/default-percentile path. A historical aggregate by itself creates no requirement. Readiness uses the same verified price cache and source-name resolution as generation. It checks availability per selected source/percentile scope. A verified source may legitimately lack an offer for a particular SKU. No new rule requires every source to cover every SKU.

## Final integration scope

The local implementation already passed its identity, materialization and generation checks. This integration pass changed test fixtures, not runtime matching rules. The four old pricing scenarios now each test a blocked historical aggregate and a verified aggregate built through the guarded offer path. The PostgreSQL rollout fixture exercised separate validated and contradictory products, a valid primary, an incorrect primary, an exact reviewed placeholder alternate and an exact rejection. The placeholder offer stayed in raw evidence.
