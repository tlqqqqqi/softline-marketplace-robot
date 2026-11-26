"""SMTP delivery with attachments (stdlib smtplib in a worker thread).

Two modes, chosen from the existing settings without a new key:
- catcher: `smtp_host` is local (localhost, 127.0.0.1, ::1, mailpit) and `smtp_password` is empty -> plain SMTP,
  no TLS, no AUTH (mailpit on :1025 for the local stand and tests). The sender falls back to CATCHER_FROM.
- relay: anything else (Resend). Port 465 -> implicit TLS, other ports -> STARTTLS; login with smtp_user/password.
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from mprobot.config import Settings

CATCHER_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "mailpit"})
CATCHER_FROM = "mprobot@localhost"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TIMEOUT_SECONDS = 30.0


class MailError(Exception):
    """Delivery failed (connection, auth or a rejected message)."""


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    mime: str = "application/octet-stream"


def is_catcher(settings: Settings) -> bool:
    return settings.smtp_host.strip().lower() in CATCHER_HOSTS and not settings.smtp_password.get_secret_value()


def mail_enabled(settings: Settings) -> bool:
    if not settings.mail_recipients:
        return False
    return is_catcher(settings) or settings.email_enabled


def sender(settings: Settings) -> str:
    return settings.mail_from or CATCHER_FROM


def build_message(settings: Settings, to: Sequence[str], subject: str, body: str,
                  attachments: Iterable[Attachment]) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender(settings)
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=sender(settings).rpartition("@")[2] or "localhost")
    msg.set_content(body)
    for att in attachments:
        maintype, _, subtype = att.mime.partition("/")
        msg.add_attachment(att.content, maintype=maintype, subtype=subtype or "octet-stream", filename=att.filename)
    return msg


def _send_sync(settings: Settings, msg: EmailMessage, to: Sequence[str]) -> None:
    host, port = settings.smtp_host, settings.smtp_port
    if is_catcher(settings):
        with smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS) as smtp:
            smtp.send_message(msg, from_addr=sender(settings), to_addrs=list(to))
        return
    context = ssl.create_default_context()
    password = settings.smtp_password.get_secret_value()
    if port == 465:
        conn = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SECONDS, context=context)
    else:
        conn = smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS)
    with conn as smtp:
        if port != 465:
            smtp.starttls(context=context)
        if password:
            smtp.login(settings.smtp_user, password)
        refused = smtp.send_message(msg, from_addr=sender(settings), to_addrs=list(to))
    if refused:
        raise MailError(f"recipients refused: {sorted(refused)}")


async def send_mail(settings: Settings, to: Sequence[str] | str, subject: str, body: str,
                    attachments: Iterable[Attachment] = ()) -> None:
    rcpts = [to] if isinstance(to, str) else list(to)
    msg = build_message(settings, rcpts, subject, body, list(attachments))
    try:
        await asyncio.to_thread(_send_sync, settings, msg, rcpts)
    except MailError:
        raise
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError(f"{type(exc).__name__}: {exc}") from exc
