# Lane S1 report - branch s1-mosreg-etpgpb-b2b

Landed (5 commits, not pushed/merged):
- mosreg (mprobot/sources/platforms/mosreg.py, transport direct): POST GetTradesForParticipantOrAnonymous,
  one search per SEARCH_QUERIES word (tradeState 15, browser-exact body), <=5 pages x 100 per word, cursor {q,page};
  rows skipped unless title names software. fetch_card: /Trade/ViewTrade/{id} HTML + /api/Trade/{id}/GetTradeDocuments:
  full customer name, INN, items (detailed name, qty, unit, unit price; okpd2 only when classifier type is ОКПД2),
  СМП flag -> msp_only, deadline, МЦК, contract_text (source platform, planned contract date, plan number), docs.
  Live-checked once: 27 lots, 0 errors.
- etpgpb (transport gov, fails closed without GOV_PROXY_URL - tested): /api/v2/procedures/ trade_portal+accepting+search,
  <=3 pages per word; external_id = registry_number. fetch_card: full customer, «Начальная цена с НДС» -> nmc_with_vat True,
  deadline, payment/delivery text, legal regime, items (name/qty/unit), docs on etp.gpb.ru. СМП only as an evidence hint
  from doc names (msp_only stays None).
- b2b_center (direct): market-search one page per word; keep tag 640 or software title; is_simple_purchase ->
  procedure_type «Простая закупка»/«Торговая процедура»; tags/is_simple_purchase in raw; docs empty with evidence note.

Tests: tests/sources/test_{mosreg,etpgpb,b2b_center}.py, 29 tests. Real fixtures: mosreg 19 listing lots + 10 cards/docs
(9 fetched live today); etpgpb 22 software rows extracted from a real full scan + 3 cards; b2b_center 19 + 2nd capture.
Every LotCandidate field asserted per lot. `uv run ruff check mprobot tests && uv run pytest -q`: All checks passed, 148 passed.

Decisions:
- tests/core/test_worker.py now passes descriptors={"fixture"} : with real plugins registered it made live requests
  and failed (109 lots collected). Integrator: keep this when merging.
- mosreg region fixed to «Московская область»; nmc_with_vat None («в т.ч. НДС при наличии»); payment_text None (in draft contract).
- mosreg allowlist adds api.zakupki.mos.ru (Портал поставщиков docs host).
- IT category id 1099992 only stored in DESCRIPTOR.extra; filtering is by query words + title.
Integrator change requests: none required.
Known gaps: no stale-deadline filtering in parse (etpgpb accepting includes past end_registration); b2b_center prices
rarely present and no card enrichment; mosreg "ПО" query is a loose substring (capped at 5 pages).
Process note: plugin code was drafted before its tests in places (not strictly test-first).

## Review fix round (Codex findings S1-1..S1-6)
- S1-1 new mprobot/sources/doc_links.py: doc hrefs resolved against the card URL, kept only for https on an exact
  allowlist host; dropped links go to raw["dropped_docs"] and evidence["docs"]. Off-list fixture docs-offlist.json
  (mosreg) and an injected off-list + relative link (etpgpb).
- S1-2 mosreg region: listing None; card «Адрес места нахождения» -> Московская область / Москва with evidence, else None.
- S1-3 mosreg msp_only: card sets True only on the СМП badge; no badge keeps the listing value and its evidence.
- S1-4 etpgpb currency only from currency_name / «Валюта» / «₽»; b2b_center procedure_type only from a bool flag.
- S1-5 evidence: etpgpb nmc_with_vat + currency (card «Не указано» keeps the listing price quote); mosreg items quote
  carries unit price and ОКПД2; b2b_center customer_name + region.
- S1-6 exact МЦК + UTC deadline per mosreg card; exact UTC deadlines + no price for all 20 rows of the 2nd b2b capture.
`uv run ruff check mprobot tests && uv run pytest -q`: All checks passed, 157 passed.
