"""SMTP delivery with attachments (stdlib smtplib in a worker thread).

`smtp_mode` picks the transport, never a guess from the host:
- catcher: plain SMTP, no TLS, no AUTH, to a local mail catcher (mailpit on :1025 for the local stand and tests).
  The only mode that sends in clear text. The sender falls back to CATCHER_FROM.
- auto (default): port 465 -> implicit TLS, any other port -> STARTTLS, which is required (a server that does not
  offer it fails the send). ssl / starttls force one of the two. TLS always verifies the certificate and host name.
Success is the server's acceptance of DATA; an error on QUIT/teardown after that is logged and ignored.
Errors name the SMTP operation and the numeric reply code only: server reply text is never stored or logged.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from mprobot.config import Settings

logger = logging.getLogger("mprobot.notify.mail")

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
    return settings.smtp_mode == "catcher"


def transport_ready(settings: Settings) -> bool:
    """Mail can be sent at all: the local catcher, or an SMTP key and a sender address."""
    return is_catcher(settings) or bool(settings.smtp_password.get_secret_value() and settings.mail_from)


def mail_enabled(settings: Settings, recipients: Sequence[str] | None = None) -> bool:
    """`recipients` = the effective list (see notify.recipients); defaults to the env RECIPIENT list."""
    rcpts = settings.mail_recipients if recipients is None else recipients
    return bool(rcpts) and transport_ready(settings)


def sender(settings: Settings) -> str:
    return settings.mail_from or CATCHER_FROM


def build_message(settings: Settings, to: Sequence[str], subject: str, body: str,
                  attachments: Iterable[Attachment], html: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender(settings)
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=sender(settings).rpartition("@")[2] or "localhost")
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    for att in attachments:
        maintype, _, subtype = att.mime.partition("/")
        msg.add_attachment(att.content, maintype=maintype, subtype=subtype or "octet-stream", filename=att.filename)
    return msg


def _implicit_tls(settings: Settings) -> bool:
    if settings.smtp_mode == "ssl":
        return True
    if settings.smtp_mode == "starttls":
        return False
    return settings.smtp_port == 465


def _error(op: str, exc: BaseException) -> MailError:
    code = getattr(exc, "smtp_code", None)
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = sorted({c for c, _ in exc.recipients.values()})
        return MailError(f"smtp {op} failed: recipients refused, codes {codes}")
    if code is not None:
        return MailError(f"smtp {op} failed: code {code}")
    return MailError(f"smtp {op} failed: {type(exc).__name__}")


def _send_sync(settings: Settings, msg: EmailMessage, to: Sequence[str]) -> None:
    host, port = settings.smtp_host, settings.smtp_port
    catcher = is_catcher(settings)
    context = None if catcher else ssl.create_default_context()  # CERT_REQUIRED + check_hostname
    op = "connect"
    smtp = None
    try:
        if not catcher and _implicit_tls(settings):
            smtp = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SECONDS, context=context)
        else:
            smtp = smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS)
        if not catcher:
            if not _implicit_tls(settings):
                op = "starttls"
                smtp.ehlo()
                smtp.starttls(context=context)  # SMTPNotSupportedError when not offered: no clear-text fallback
            password = settings.smtp_password.get_secret_value()
            if password:
                op = "auth"
                smtp.login(settings.smtp_user, password)
        op = "data"
        refused = smtp.send_message(msg, from_addr=sender(settings), to_addrs=list(to))
    except (smtplib.SMTPException, OSError) as exc:
        if smtp is not None:
            _close(smtp)
        raise _error(op, exc) from None
    _close(smtp, quit_=True)
    if refused:
        logger.warning("smtp: %s of %s recipients refused", len(refused), len(to))


def _close(smtp: smtplib.SMTP, *, quit_: bool = False) -> None:
    """Teardown never decides the outcome: DATA was already accepted (or the send already failed)."""
    if quit_:
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError) as exc:
            logger.warning("smtp quit after accepted data failed: %s", _error("quit", exc))
    try:
        smtp.close()
    except OSError:
        pass


async def send_mail(settings: Settings, to: Sequence[str] | str, subject: str, body: str,
                    attachments: Iterable[Attachment] = (), html: str | None = None) -> None:
    rcpts = [to] if isinstance(to, str) else list(to)
    msg = build_message(settings, rcpts, subject, body, list(attachments), html)
    await asyncio.to_thread(_send_sync, settings, msg, rcpts)
