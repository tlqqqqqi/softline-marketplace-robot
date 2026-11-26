# Lane 17 (part 1): worker wiring, delivery, local stand

Branch `l17-worker` (worktree `.worktrees/l17-worker`, from main 51bcbd3).

## What landed
- `mprobot/notify/mail.py`: async SMTP (stdlib smtplib in `asyncio.to_thread`) with attachments. Catcher mode
  = `smtp_host` in {localhost, 127.0.0.1, ::1, mailpit} AND empty `smtp_password` -> plain SMTP, no TLS/AUTH,
  sender falls back to `mprobot@localhost`. Relay mode: 465 -> SMTP_SSL, else STARTTLS; login when a password is
  set. `mail_enabled(settings)` = recipients and (catcher or `settings.email_enabled`). Errors -> `MailError`.
- `mprobot/notify/telegram.py`: Bot API `sendMessage` over httpx (EGRESS_PROXY_URL honoured), off when not
  configured, text clipped to 4096, the token never appears in error text.
- `mprobot/notify/deliver.py`: idempotency on `notifications`: insert ON CONFLICT DO NOTHING + row lock;
  keys `telegram:<chat_id>:deal:<deal_id>:qualified_5of5`, `email:<recipient>:<MSK date>`; attempts,
  last_error, sent_at persisted; MAX_ATTEMPTS = 5. At-least-once (a crash between send and commit can repeat one).
- `mprobot/notify/stage.py:handle`: the `notify` step. 5/5, not dismissed, deadline in the future, Telegram on
  -> one message (facts, deal link via PUBLIC_BASE_URL, source link) -> `notified`. Anything else -> `notified`
  silently. A failed send is recorded and the lot stays `kp_ready` (retried next tick, no raise, so the attempt row
  commits); after 5 failures the lot moves on and the row stays `failed`.
- `mprobot/notify/daily.py:run_daily`: at/after `daily_mail_hour_msk` (fixed UTC+3), one mail per recipient
  per MSK date; new deals = met >= fit_threshold, not dismissed, created since the previous sent digest's
  `payload.until` (first: last 24 h). Attaches Excel + docx/pdf of each new deal's latest quote revision (20 MB
  budget, skipped files listed in the body). Sends even with zero new deals (liveness). Excel builder is
  injectable `async (session, settings) -> bytes`; default = `mprobot.web.export:build_workbook(session,
  fit_threshold, public_base_url)` (lane 15) when importable, else a minimal openpyxl sheet.
- `mprobot/worker.py`: `STAGE_HANDLER_PATHS`, `build_handlers()` (missing lane module -> skipped and logged;
  module present but broken import or missing attribute -> raises at start-up), `Worker(excel_builder=, clock=)`,
  `run_scheduled()` (daily mail) at the end of every `run_once`, `main()` uses `build_handlers()`.
- `deploy/compose.local.yml`, `deploy/app.Dockerfile` (+ `.dockerignore` for it), `deploy/nginx.conf`.
  Ports: app via nginx on 127.0.0.1:8088, mailpit UI 127.0.0.1:8025; postgres/web/SMTP not published.

## Handler module paths (lanes should export `async def handle(session, lot, settings)` here)
prefilter `mprobot.core.prefilter:handle`; classify `mprobot.llm.tasks.classify:handle`;
read_docs `mprobot.llm.tasks.read_docs:handle`; match `mprobot.core.match:handle`; score `mprobot.core.score:handle`;
kp `mprobot.kp.stage:handle`; notify `mprobot.notify.stage:handle`. Edit the dict in worker.py if a lane differs.

## Tests
`uv run ruff check mprobot tests` clean; `uv run pytest -q` -> 144 passed (31 new in `tests/notify/`): real
localhost SMTP server (asyncio) for mail, respx for Telegram, worktree DB for idempotency, retries, give-up, daily
windows, and the worker tick. Stand smoke: `docker compose --env-file /dev/null -f deploy/compose.local.yml up -d
--build` with DAILY_MAIL_HOUR_MSK=0 -> migrate exited 0, `/api/health` ok through nginx, the worker delivered the
digest with the Excel attachment to mailpit. Stand torn down afterwards (`down -v`).

## Integrator change requests
1. `config.py`: add `smtp_mode: Literal["auto", "catcher", "ssl", "starttls"] = "auto"` (auto = current host
   rule) and make `email_enabled` true in catcher mode; then `mail.is_catcher`/`mail_enabled` read it.
2. Compose worker: switch to `deploy/worker.Dockerfile` (lane 14, LibreOffice) - TODO marked in compose.local.yml.
3. Align lane module paths to the table above (or edit `STAGE_HANDLER_PATHS`).
4. Optional: daily digest and notify read `settings.fit_threshold`; if lane 13's runtime `settings` table
   overrides the threshold, pass it through (`load_rule_config`).
No new dependencies, no model or migration changes.

## Gaps (part 2)
Prod compose + nginx/certbot on the server, card enrichment calls, matching persistence, live Telegram and Resend
checks (not done: no live sends from tests). `tests/notify/__init__.py` exists so its conftest does not shadow the
root `conftest` module that `tests/test_db_guard.py` imports.
