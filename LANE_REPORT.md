Lane 14 (КП), branch `l14-kp`, commit d787c9c, worktree .worktrees/l14-kp (not pushed, not merged)

Landed
- mprobot/kp/quote.py: create_quote(session, deal_id, settings, source=, created_by=, discount_pct=, today=) builds a revision from lot_items + matches + catalog_skus (catalog price snapshot, VAT fraction, discount, override); edit_prices(session, deal_id, {position: ex-VAT price}, settings) makes a new "manager" revision that keeps the snapshots. Every earlier revision is set to `superseded`, which also supersedes its kp_files. Validity = max(buyer kp_validity_min_days, settings.kp_default_validity_days) from today in MSK. Payment and delivery texts come from analyses classify, with gaps filled from read_docs. quote_out() returns the QuoteOut schema.
- Requested by the integrator: `revise_line_price(session, quote_id, line_id, unit_price, *, by) -> int` returns the new quote id and does not commit. It accepts only the latest revision and reads get_settings() for the validity default.
- mprobot/kp/template.py builds template.docx, rebuilt from the PDF: logo and footer taken from the PDF, address block, Куда/Исх., the 6-column table with 0.5 pt borders and an Итого row, the terms lines, and the signatory.
- mprobot/kp/render.py: render_docx(KpDocument), kp_filename -> KP_<platform>_<external_id>_<customer-slug>_r<rev>.docx, and issue_quote() which writes var/kp/<deal_id>/..., upserts kp_files (sha256, size), sets quote `issued` and deal kp_status `ready`. It refuses a superseded revision, an incomplete one, or a lot whose kp_deadline has passed.
- mprobot/kp/pdf.py: convert_to_pdf runs soffice headless with a throw-away profile and a 120 s timeout. It raises PdfUnavailable when soffice is missing, and issue_quote then keeps only the DOCX.
- deploy/worker.Dockerfile: python:3.12-slim, libreoffice-writer-nogui, dejavu/liberation/carlito fonts, uv 0.10.7, non-root. deploy/kp-fonts.conf maps Tahoma to Liberation Sans and Segoe UI/Calibri to Carlito; without it Tahoma falls back to a serif font. A per-Dockerfile .dockerignore keeps .env and crawl/ out of the build context.

Tests: 135 passed, 1 skipped locally (`uv run ruff check mprobot tests && uv run pytest -q`). The skipped one is the soffice PDF test.
In the container: `docker build -f deploy/worker.Dockerfile -t mprobot-worker .` then
`docker run --rm --user root -v "$PWD/tests:/app/tests:ro" mprobot-worker sh -c "uv sync --frozen --group dev --no-install-project -q && python -m pytest -q tests/kp/test_kp_pdf.py tests/kp/test_kp_pricing.py"`
gives 13 passed, PDF included: pypdf finds «Уважаемый заказчик», «Ромашка» and «Итого». I also checked the rendered page 1 by eye against the template PDF.

Decisions
- (superseded by fix round K4, see below) Lines keep full precision through unit x qty; each line amount is rounded ROUND_HALF_UP, and the totals are sums of the rounded lines.
- vat_mode: 0 -> exempt (shown as «Без НДС», plus a note line citing пп. 26 п. 2 ст. 149 НК РФ); price includes VAT -> included; otherwise on_top; None -> unknown.
- A line with unknown qty, price or VAT is not guessed: the quote totals are None, the reasons go to quote.note, and the quote is not rendered. A manager price fixes a missing price, but not a missing VAT or qty.
- The stamp and signature image in the PDF is left out on purpose: a robot should not apply a seal. The «Кол-во» column shows the number only, because the template has no unit column.
- File URL: /api/files/kp/{deal_id}/{revision}.{kind}, matching the sample. The route itself is the API lane's.

Integrator change requests
- Compose: the worker service builds from deploy/worker.Dockerfile, mounts a volume at /app/var (settings.data_dir), and keeps the CMD `python -m mprobot.worker`.
- Worker wiring: the kp stage calls create_quote and then issue_quote inside a transaction, for deals with met == 5 and no match needs_check. issue_quote is async; soffice runs in a thread.
- Optional: PriceEditLine has no vat field, so the UI cannot price an unmatched line whose VAT is unknown.

Known gaps: no kp stage handler (worker lane); the PDF path of issue_quote (pdf=True with soffice) is tested only through convert_to_pdf, not end-to-end against the DB inside the container.


Fix round (Codex review findings K1-K8, all accepted)
- K1: create_quote(source="auto") refuses a deal with met != 5, any line without a match or with needs_check, and any unpriced line (the QuoteError lists the reasons). source="manager" still builds a draft for review. issue_quote re-checks 5/5 for auto revisions.
- K2: every revision writer calls lock_deal() (SELECT deals ... FOR UPDATE) before it picks the base or allocates a revision. edit_prices(..., base_revision=) is now required and raises QuoteConflict (a QuoteError subclass, meant for HTTP 409) when the base is no longer the latest. revise_line_price passes quote.revision as the base, so an edit made on an old quote_id gets QuoteConflict. A test with two concurrent sessions fails without the lock (duplicate revision) and passes with it.
- K3/K6: issue_quote(..., clock=) is two-phase. Phase 1 checks and renders into kp/<deal>/.staging-<uuid>/. Phase 2 takes the deal lock, re-checks that the revision is latest, not stale or superseded, that quote.lot_hash == lot.content_hash and 5/5 (auto only), and checks kp_deadline against a fresh clock(). It then moves the files into the immutable kp/<deal>/r<rev>-<attempt>/ and writes kp_files and the statuses in the same flush. Staging is always removed. A retry publishes new paths and never overwrites published files. convert_to_pdf refuses a PDF the run did not rewrite, and an empty one.
- K3 snapshot: quotes has no customer or terms columns (models.py belongs to the integrator). The lot-hash check pins the customer to the lot version the revision was built from, and lot_classification(lot_hash=) prefers analyses made from that version for the payment and delivery terms.
- K4: ex-VAT prices (override, or on_top) use ex = round(unit x qty), VAT = round(ex x v), total = ex + VAT. Prices that include VAT use total = round(gross x qty). The 0.03 x 100 at 22% case gives 3.00 / 0.66 / 3.66. «Цена» is the gross unit price taken from the line snapshots, at 2 dp, with more digits (up to 6) only when needed so that price x qty = Сумма (for example 0,0366). It is never derived from the line total. Fractional qty 0.5 x 0.01 shows 0,01.
- K5: a positive VAT rate with price_includes_vat None gives vat_mode "unknown"; the line stays unpriced («не известно, включён ли НДС в цену») unless a manager ex-VAT override exists.
- K7: placeholders are substituted in one regex pass per text node. Letter placeholders are filled before the item rows are cloned, so inserted text is never rescanned. XML-invalid characters are stripped before insertion. The test uses customer "{grand_total}" + \x0b.
- K8: test_pdf_of_both_mixed_vat_revisions_matches_the_persisted_amounts runs issue_quote with a real soffice on both revisions and checks every line total, the VAT and the totals in each PDF against quote_out. A fake soffice also tests the PDF path through the DB locally.
- Results: `uv run ruff check mprobot tests && uv run pytest -q` gives 149 passed, 2 skipped (soffice) locally. In mprobot-worker:l14 with the worktree code mounted and --network host to the dev DB: tests/kp has 32 passed, the PDF tests included.
- API impact: QuoteError messages are unchanged in kind. The API should map QuoteConflict to 409. issue_quote's `now=` became `clock=`. Orphan files from an attempt whose transaction later rolls back stay on disk; their paths are unique, so they never clash with stored hashes.
