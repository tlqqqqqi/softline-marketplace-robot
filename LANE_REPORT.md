# Lane 13 report - branch `l13-rules` (commit 3e4a1a7, worktree .worktrees/l13-rules)

## Landed
- `mprobot/core/rule_config.py`: RuleConfig (frozen) from Settings + `settings` table overrides; `load_rule_config(session, settings)`.
- `mprobot/core/margin.py`: Offer, vat_fraction (offer VAT; else vendor-level VAT from `vendor_vat_from_rows`; else 0.22; non-stated = inferred), price_line, compute_margin (with VAT-on-top alternative scenario when the store basis is unstated). Decimal only, ROUND_HALF_UP 2 dp per line, totals = sums of rounded lines.
- `mprobot/core/score.py`: LotView (from LotCandidate or lots row), Facts (classify, read_docs fills gaps only), ItemMatch, hard_filters H1-H5, criteria C1-C5, urgency, margin_score, priority, rank_key, reason_line, evaluate, hard_checks_json.
- `mprobot/core/prefilter.py`: script prefilter on H1/H2/H4/H5; excludes only on a conclusive fail with a Russian reason.
- `mprobot/core/stage_rules.py`: `prefilter_stage`, `score_stage` (worker handler signature, `now=` injectable).
- `tests/core/test_rules.py`: 120 table-driven tests (every boundary, unknowns, VAT mixes, rounding, priority, tie-breaks, handlers on the real schema, one Worker run).

## Checks
`uv run ruff check mprobot tests` -> All checks passed. `uv run pytest -q` -> 295 passed (after the R1-R8 fix round).

## Settings keys read (same as the API writes)
`default_discount_pct` (percent), `vendor_discounts` {vendor: pct, case-insensitive}, `weights` {criteria, margin, urgency} (must sum to 1, else ignored); also `nmc_cap`, `deadline_buffer_hours`, `target_margin` if present. Absent/malformed -> config defaults. `fit_threshold` is not a rule input (filter deals at read time; stays apart from hard exclusion).

## Decisions (reversible)
- Priority (0..1, 4 dp) = 0.5*met/5 + 0.35*clamp(margin/30000) + 0.15*urgency; urgency <=48 h 1, <=96 h 0.6, later 0.3, unknown 0 (reference sheet's 1/3-day steps). Unknown margin = 0.
- Order: priority desc, nearest deadline, higher margin; unknowns last (`rank_key`).
- C1 `mixed` treated like postpay by days. C3: simple pass, complex fail, none/unknown -> unknown (sheet's C3 bug not copied).
- C4: >= 48 h to deadline (local constant) and delivery_days (if stated) >= 2; unknown delivery does not block.
- C5 with НМЦ VAT basis unknown: offer with VAT <= НМЦ pass; offer ex VAT > НМЦ fail; else unknown. НМЦ with VAT -> ex VAT via the offer's own VAT mix.
- Store price with `price_includes_vat` None (every catalog row today): stored margin/offer_ex_vat are the VAT-included reading (lower, conservative estimate); C5 is evaluated under both readings and decides only when they agree; headroom None while a taxed line's basis is unstated (exempt lines: basis irrelevant). unit ex VAT rounded, then x qty (matches quote_lines layout).
- Margin = at store price (offer ex VAT - cost), not at НМЦ. Totals None when any item is unpriced.
- H1: LLM `is_software` wins over words; script fail only when every item has a non-software ОКПД2 and no software words. H3 script never fails.
- `lots.hard_checks` = {"H1": state, ...} per contract plus a `_why` {code: phrase} sidecar for the UI.
- `deals.criteria` = {"C1".."C5": {state, title, why, evidence?, flags?}} plus `_margin` (full margin detail incl. nmc_ex_vat, margin_pct, effective discount, vat_inferred). API: skip `_`-prefixed keys.
- Stage after score: `review` when a hard check is unknown or C5 has a flag («ручная цена», «проверка SKU», «проверка НДС»); else `scored`. Hard fail at score -> lot `excluded` + excluded_reason; an existing deal row is KEPT (quotes/КП files survive) with met/priority None, review_required False, reason «исключено: ...». prefilter does the same.
- Analyses are used only when `lot_hash` == current `content_hash`.
- Reason line is deterministic, e.g. «4/5: постоплата 30 дней», «5/5: все условия выполнены», hard unknowns appended as «; на проверку: ...».

## Review fix round (R1-R8)
- R1 done: Cyrillic/allowlist registry rule dropped. VAT order: offer's own; else vendor-level VAT (`vendor_vat_from_rows`: stated rows of the vendor, >= 90% agree; score_stage builds it from catalog_skus of the matched vendors); else 0.22. Non-stated VAT -> C5 flag «проверка НДС» -> review. On the real catalog: 228 vendors get a vendor VAT, covering 4 732 of 11 720 null-VAT rows. `_margin` JSON has `vat_inferred` and `basis_inferred`.
- R2 done: see the decision above (two scenarios, headroom None when the basis is open).
- R3 done: no DELETE of deals anywhere in the rules.
- R4 done: H3 passes only on `kp_only` (classify, or read_docs filling a gap); procedure name alone -> unknown.
- R5 done: ОКПД2 stripped and validated as `^\d{2}(\.\d{1,2}){0,2}(\.\d{1,3})?$` (the packet's `\d{1,2}` last group would reject real codes like 58.29.31.000); codes starting 00 are placeholders. Fail only when every item has a valid non-software code and no software words.
- R6 done: C5 unknown and headroom None for an explicit non-RUB НМЦ; currency None counts as RUB (same as H2).
- R7 done: payment_type / contract_format / tz_complexity enums, day counts non-negative ints; invalid -> None, so read_docs can fill it.
- R8 done: a line needs qty > 0 and price > 0; otherwise unpriced -> totals None, C5 unknown + «проверка SKU»; no asserts. price_line raises ValueError on such input if called directly.

## For the API lane
- Deals of excluded lots stay in `deals`: list deals only where `lots.stage != 'excluded'` (join on lots); an excluded deal has met/priority NULL.

## Integrator change requests
- Wire `worker.py`: `handlers={"prefilter": stage_rules.prefilter_stage, "score": stage_rules.score_stage}`.
- Optional config keys (now local constants): `target_margin` (30000), `max_postpay_days` (7), `c4_min_hours` (48), `min_delivery_days` (2), `min_match_confidence` (0.8).
- Optional column `deals.flags jsonb` if the UI wants flags outside criteria (today in criteria.C5.flags).
- Re-score is not triggered when settings change; a "re-score all" step on settings save is left to the worker/API.

## Known gaps
- No LLM-written reason (deterministic only). Vendor-level VAT is still an inference (flagged, review); the catalog's own `vat` wins when set.
- Because every catalog row has `price_includes_vat` None, headroom is None for every taxed offer until the catalog lane states the basis (store pages read «Цена включает НДС»: setting it True there would restore headroom).
- Prefilter `now` is wall clock; deadlines rechecked again at score, not at КП issue (КП lane).
