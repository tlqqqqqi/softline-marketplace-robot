# Lane 17 (part 1): worker wiring, delivery, local stand

Branch `l17-worker` (worktree `.worktrees/l17-worker`, from main 51bcbd3).

## What landed
- `mprobot/notify/mail.py`: async SMTP (stdlib smtplib in `asyncio.to_thread`) with attachments. Mode from
  `smtp_mode` (fix round N2): catcher = plain SMTP, no TLS/AUTH, sender falls back to `mprobot@localhost`;
  auto/ssl/starttls = verified TLS only, login when a password is set. `mail_enabled(settings)` = recipients and (catcher or `settings.email_enabled`). Errors -> `MailError`.
- `mprobot/notify/telegram.py`: Bot API `sendMessage` over httpx (EGRESS_PROXY_URL honoured), off when not
  configured, text clipped to 4096, the token never appears in error text.
- `mprobot/notify/deliver.py`: idempotency on `notifications`: insert ON CONFLICT DO NOTHING + row lock;
  keys `telegram:<chat_id>:deal:<deal_id>:qualified_5of5`, `email:<recipient>:<MSK date>`; attempts,
  last_error, sent_at persisted; MAX_ATTEMPTS = 5. Claim committed before the send (fix round N3).
- `mprobot/notify/stage.py:handle`: the `notify` step. 5/5, not dismissed, deadline in the future, Telegram on
  -> one message (facts, deal link via PUBLIC_BASE_URL, source link) -> `notified`. Anything else -> `notified`
  silently. A failed send is recorded and the lot stays `kp_ready` (retried next tick, no raise, so the attempt row
  commits); after 5 failures the lot moves on and the row stays `failed`.
- `mprobot/notify/daily.py:run_daily`: at/after `daily_mail_hour_msk` (fixed UTC+3), one mail per recipient
  per MSK date; new deals = met >= fit_threshold, not dismissed, deadline not passed, not yet listed in a digest
  to that recipient (fix round N6). Attaches Excel + docx/pdf of each new deal's latest quote revision (20 MB
  budget, skipped files listed in the body). Sends even with zero new deals (liveness). Excel builder is
  injectable `async (session, settings) -> bytes`; default = `mprobot.web.export:build_workbook(session,
  fit_threshold, public_base_url)` (lane 15) when importable, else a minimal openpyxl sheet.
- `mprobot/worker.py`: `STAGE_HANDLER_PATHS`, `build_handlers()` (missing lane module -> skipped and logged;
  module present but broken import or missing attribute -> raises at start-up), `Worker(excel_builder=, clock=)`,
  `run_scheduled()` (daily mail) at the end of every `run_once`, `main()` uses `build_handlers()`.
- `deploy/compose.local.yml`, `deploy/app.Dockerfile` (+ `.dockerignore` for it), `deploy/nginx.conf`.
  Ports: app via nginx on 127.0.0.1:8088, mailpit UI 127.0.0.1:8025; postgres/web/SMTP not published.

## Handler module paths (`STAGE_HANDLER_PATHS`, contract `async def h(session, lot, settings)`)
prefilter `mprobot.core.stage_rules:prefilter_stage`; score `mprobot.core.stage_rules:score_stage`;
classify `mprobot.core.stage_llm:classify_stage`; read_docs `mprobot.core.stage_llm:read_docs_stage`;
match `mprobot.core.stage_llm:match_stage`; kp `mprobot.kp.stage:handle`; notify `mprobot.notify.stage:handle`.

## Review fix round (Codex findings N1-N12, all accepted and fixed test-first)
- N1 token: `worker.configure_logging()` sets httpx/httpcore to WARNING and adds `TokenRedactFilter`
  (`bot<id>:<secret>` -> `bot***`) to the root handlers; Telegram errors carry only the exception type or
  `HTTP <status>[, error_code <n>]` (API description dropped). Test: no log record carries the token (fails
  without the logger change).
- N2 SMTP mode: new `smtp_mode` (config + `.env.example`). Catcher only when `smtp_mode=catcher`; auto = 465
  implicit TLS, else STARTTLS required (`SMTPNotSupportedError` -> MailError, nothing sent); ssl/starttls force
  one; TLS via `ssl.create_default_context()` (CERT_REQUIRED + hostname check). `mail_enabled` = recipients and
  (catcher or `email_enabled`).
- N3 claims: `deliver.claim(sf, ...)` commits insert + attempt + in-flight mark before the send; `finish_sent`/
  `finish_failed` commit the outcome in their own transactions (the stage gets a factory on the same engine via
  `deliver.factory_for(session)`). The status CHECK allows only pending/sent/failed and models are not ours, so
  "sending" = `pending` + `payload.sending_since`. In flight < LEASE (15 min) -> BUSY (lot waits); a crashed
  attempt is retried after LEASE but attempts never reset, so at most MAX_ATTEMPTS sends in total.
- N4: success = `send_message` returned (DATA accepted); QUIT/close errors are logged as code-only and ignored.
  Partial recipient refusal after DATA is logged, not retried.
- N5: `MailError` = `smtp <operation> failed: code <n>` (or exception type), raised `from None`; build errors
  stored as `build failed: <Type>`.
- N6 digest: no time window; eligible = met >= fit_threshold, not dismissed, deadline not passed, id not in the
  union of `payload.deal_ids` of sent digests to that recipient (existing jsonb column, no new table). Covers
  late commits and late re-scores. The first digest therefore lists every active eligible deal.
- N7: `daily.stored_file` rejects absolute paths and anything resolving outside `data_dir.resolve()` (`..`,
  symlinks); skipped with a warning and listed in the body.
- N8: paths above; missing module or attribute -> WARNING, lots wait; `WORKER_STRICT_HANDLERS=1` (os.environ)
  -> RuntimeError at start; not async / not bindable to 3 positional args -> TypeError always; broken import
  -> always fatal.
- N9: `seed_platforms` calls `mprobot.sources.inactive.upsert_inactive(session, skip_ids=descriptors.keys())`
  when the module exists (awaited if it returns an awaitable).
- N10: image runs as `mprobot` 10001:10001, `/data` owned by it (checked: `id`, write to a fresh named volume).
- N11: compose.local sets `SMTP_MODE=catcher`, `SMTP_PASSWORD=""`; Telegram token/chat are empty unless
  `LOCAL_TELEGRAM` is non-empty (compose `${LOCAL_TELEGRAM:+...}`; any non-empty value enables, not only `1`).
- N12: nginx sets nosniff, `X-Frame-Options DENY` and `frame-ancestors 'none'` (always) at server level and again
  in `/assets/`; checked with nginx:1.27 on /, /assets/*, an SPA path and a 502 from /api.

## Tests
After the fix round: `uv run ruff check mprobot tests` clean; `uv run pytest -q` -> 168 passed (55 in
`tests/notify/`). Part 1: 144 passed: real
localhost SMTP server (asyncio) for mail, respx for Telegram, worktree DB for idempotency, retries, give-up, daily
windows, and the worker tick. Stand smoke: `docker compose --env-file /dev/null -f deploy/compose.local.yml up -d
--build` with DAILY_MAIL_HOUR_MSK=0 -> migrate exited 0, `/api/health` ok through nginx, the worker delivered the
digest with the Excel attachment to mailpit. Stand torn down afterwards (`down -v`).

## Integrator change requests
1. Done in the fix round under the integrator exception: `smtp_mode` in `config.py` and `SMTP_MODE=` in
   `.env.example` (required by `test_env_example_lists_every_setting_without_values`).
2. Compose worker: switch to `deploy/worker.Dockerfile` (lane 14, LibreOffice) - TODO marked in compose.local.yml.
3. Set `WORKER_STRICT_HANDLERS=1` on the prod worker once all lanes are merged.
4. Optional: daily digest and notify read `settings.fit_threshold`; if lane 13's runtime `settings` table
   overrides the threshold, pass it through (`load_rule_config`).
No new dependencies, no model or migration changes.

## Gaps (part 2)
Prod compose + nginx/certbot on the server, card enrichment calls, matching persistence, live Telegram and Resend
checks (not done: no live sends from tests). `tests/notify/__init__.py` exists so its conftest does not shadow the
root `conftest` module that `tests/test_db_guard.py` imports.
