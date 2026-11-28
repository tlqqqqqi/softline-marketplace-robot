"""Notify fixtures: a real (minimal) SMTP server on localhost and DB seed helpers."""

from __future__ import annotations

import asyncio
import email
import email.policy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from mprobot.db.models import Deal, KpFile, Lot, Platform, Quote

SERVER_SECRET = "relay-echo-secret-key-123"  # server reply text that must never be stored or logged


@dataclass
class Received:
    mail_from: str
    rcpt_to: list[str]
    data: bytes

    @property
    def message(self) -> email.message.EmailMessage:
        return email.message_from_bytes(self.data, policy=email.policy.default)


@dataclass
class FakeSmtp:
    host: str
    port: int
    inbox: list[Received] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    reject_data: bool = False
    quit_reply: str = "221 bye"  # e.g. "421 ..." to fail the teardown after DATA was accepted


async def _serve(state: FakeSmtp, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    def reply(line: str) -> None:
        writer.write((line + "\r\n").encode())

    reply("220 fake ESMTP")
    await writer.drain()
    mail_from, rcpts = "", []
    while True:
        raw = await reader.readline()
        if not raw:
            break
        line = raw.decode().rstrip("\r\n")
        verb = line.split(" ", 1)[0].upper()
        state.commands.append(verb)
        if verb in ("EHLO", "HELO"):
            reply("250-fake")
            reply("250 8BITMIME")
        elif verb == "MAIL":
            mail_from, rcpts = line.split(":", 1)[1].strip().split()[0].strip("<>"), []
            reply("250 ok")
        elif verb == "RCPT":
            rcpts.append(line.split(":", 1)[1].strip().strip("<>"))
            reply("250 ok")
        elif verb == "DATA":
            reply("354 go")
            await writer.drain()
            chunks = []
            while True:
                chunk = await reader.readline()
                if chunk in (b".\r\n", b".\n"):
                    break
                chunks.append(chunk[1:] if chunk.startswith(b"..") else chunk)
            if state.reject_data:
                reply(f"554 5.7.1 {SERVER_SECRET}")
            else:
                state.inbox.append(Received(mail_from, rcpts, b"".join(chunks)))
                reply("250 queued")
        elif verb == "QUIT":
            reply(state.quit_reply)
            await writer.drain()
            break
        elif verb in ("RSET", "NOOP"):
            reply("250 ok")
        else:
            reply("502 not implemented")
        await writer.drain()
    writer.close()


@pytest.fixture
async def smtp_server():
    state = FakeSmtp("127.0.0.1", 0)
    server = await asyncio.start_server(lambda r, w: _serve(state, r, w), "127.0.0.1", 0)
    state.port = server.sockets[0].getsockname()[1]
    yield state
    server.close()
    await server.wait_closed()


async def seed_deal(session_factory, *, ext="L-1", met=5, deadline_in=timedelta(days=3), created_at=None,
                    kp_files: dict[str, bytes] | None = None, data_dir=None, stage="kp_ready", raw=None):
    """Platform + lot + deal (+ quote revision 1 and kp files written under data_dir)."""
    async with session_factory() as s, s.begin():
        if (await s.execute(select(Platform).where(Platform.name == "fixture"))).scalar_one_or_none() is None:
            s.add(Platform(name="fixture", title="Тестовая площадка", transport="direct"))
            await s.flush()
        lot = Lot(platform="fixture", external_id=ext, url=f"https://example.test/{ext}",
                  title=f"Лицензии Kaspersky {ext}", customer_name="ГБУ Тест", content_hash="h" * 64,
                  kp_deadline=datetime.now(UTC) + deadline_in, stage=stage, raw=raw or {})
        s.add(lot)
        await s.flush()
        deal = Deal(lot_id=lot.id, met=met, lot_hash=lot.content_hash, reason="все критерии выполнены")
        if created_at is not None:
            deal.created_at = created_at
        s.add(deal)
        await s.flush()
        if kp_files:
            quote = Quote(deal_id=deal.id, revision=1, lot_hash=lot.content_hash, status="issued")
            s.add(quote)
            await s.flush()
            for kind, content in kp_files.items():
                rel = f"kp/{ext}.{kind}"
                path = data_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                s.add(KpFile(quote_id=quote.id, kind=kind, path=rel, sha256="0" * 64, size_bytes=len(content)))
        return lot.id, deal.id


@pytest.fixture
def seed(session_factory, tmp_path):
    """`await seed(ext=..., met=..., kp_files={"pdf": b"..."})` -> (lot_id, deal_id); files under tmp_path."""

    async def _seed(**kw):
        kw.setdefault("data_dir", tmp_path)
        return await seed_deal(session_factory, **kw)

    return _seed
