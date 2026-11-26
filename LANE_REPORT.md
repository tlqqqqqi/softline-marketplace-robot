# Lane S3 report - branch s3-tektorg-fabrikant-onlc

Landed (5 commits on main..HEAD):
- tektorg: POST /api/getProcedures, limit 50, sections market+zakupki only, accepting lots only
  (other known statuses skipped, unknown = row error). INN, НМЦ (sumPrice), deadline, ОКПД2 (one item per
  code, no qty), smallBiz -> msp_only. Market card (__NEXT_DATA__): payment terms, region, delivery, 8 docs
  (open-api links), contacts. Zakupki cards are an SPA: not enriched. 15 lots in fixtures.
- fabrikant: action id re-read every run. Fixed the drift: TradeListMore chunk list now holds "$x" refs to
  rows `x:"/procedure/search/_next/static/chunks/..."`; refs and literal paths both resolved. Verified live
  2026-11-27 (id 60e903d6...). A 404 on POST triggers one re-discovery; probe() reports the discovery reason.
  All sections queried, lots with purchase_oos_number dropped: 10 lots in fixtures. Enabled by default.
- onlinecontract: listing (filters[status]=1, include=owner, limit 100), 223-ФЗ and sales skipped;
  fetch_card: positions -> items/payment/delivery (500 tolerated), documents list only, raw.docs_need_recaptcha.
  12 lots in the live fixture + keyword fixture.
- mprobot/sources/inactive.py: 13 inactive platforms + upsert_inactive(session, skip_ids) -> enabled=false,
  reason in last_error ("неактивна: ..."); ids with a plugin are skipped.
- _shared.py helpers (MSK, money, size parsing, queries >= 3 chars).

Tests: `uv run ruff check mprobot tests` clean; `uv run pytest -q` -> 158 passed.
New tests: tektorg 12, fabrikant 13, onlinecontract 10, inactive 4.

Decisions:
- Cursor {"i": next word index} per plugin, reset to 0 after the last word (window re-read is idempotent).
- onlinecontract kp_deadline = trading session start (no separate bid deadline); published_at None.
- tektorg ОКПД2 carried as LotItems without qty (name = ОКПД2 name or the title).
- All three plugins transport=direct, RateLimiter 1 rps.
- Edited tests/core/test_worker.py (outside lane): Worker() used load_descriptors(), so with real plugins it
  collected LIVE from the platforms (6-min run, 1 fail). Now passes descriptors={"fixture": DESCRIPTOR}.
  Every lane adding a plugin hits this; keep this fix at merge.

Integrator change requests:
- worker.seed_platforms should call `upsert_inactive(session, skip_ids=self.descriptors.keys())`
  (mprobot/worker.py is integrator-owned).
- Optional: `platforms.url` column (inactive list has urls, no column to store them).
- Optional: `LotCandidate.okpd2` list or a lots.okpd2 column, instead of okpd2 items without qty.

Known gaps:
- Fabrikant: card (INN, items, docs) not fetched; yield ~1 relevant lot. No server-rendered-list fallback.
- onlinecontract document downloads need reCAPTCHA: DocRef urls will fail to download (by design).
- tektorg zakupki section has no card enrichment (payment/docs missing).
- In the onlinecontract and inactive steps, tests were written first but I only watched the failure for
  inactive (import error); onlinecontract tests passed on their first run.

## Review fix round (Codex findings T1-T9)

- T1 fabrikant: result pages traversed (`page_number`, total from `pagination.pages` or `count_all`/100), at most 5 pages per word per run; cursor `{i, page}` resumes mid-word after an interruption, a word that hits the budget moves on to the next word.
- T2 onlinecontract: `offset` paging up to `meta.total` (offset paging per recon notes; no live probe), same budget and cursor `{i, page}`.
- T3 fabrikant: `kp_deadline` is None (the listing has no submission cutoff); bid opening kept in `raw["date_unsealing"]`.
- T4 onlinecontract: `kp_deadline` is None; session time in `raw["session_at"]` and evidence `session_at`.
- T5 onlinecontract: `nmc_with_vat` True only for useNDS=1 and net < gross, False only for useNDS=0 and net == gross, else None.
- T6 tektorg: card documents kept only when https on an exact allowlisted host (`_shared.allowed_url`, relative links resolved against the card URL).
- T7 fabrikant: `customer_name` None when the customer list is empty; organizer stays in `raw["organizer"]`.
- T8 tektorg: ОКПД2 codes in `raw["okpd2"]` (list of code strings); `items` empty (the listing has no positions). Lane 13's H1 prefilter now sees no ОКПД2 codes on tektorg lots unless it reads `raw["okpd2"]`.
- T9 onlinecontract: evidence for `delivery_text` and `nmc_with_vat` from the listing fields.
