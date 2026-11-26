"""SMTP delivery against a real socket server: explicit catcher mode, TLS-only relay mode, error hygiene."""

import ssl

import pytest
from pydantic import SecretStr

from mprobot.config import Settings
from mprobot.notify import mail
from tests.notify.conftest import SERVER_SECRET


def _settings(**kw) -> Settings:
    base = dict(_env_file=None, smtp_host="localhost", smtp_port=1025, smtp_password="", mail_from="",
                recipient="a@example.test, b@example.test", smtp_mode="catcher")
    base.update(kw)
    return Settings(**base)


@pytest.mark.parametrize("mode,host,expected", [
    ("catcher", "mailpit", True),
    ("catcher", "smtp.example.test", True),  # explicit: the operator chose it
    ("auto", "localhost", False),  # a passwordless local host is no longer guessed to be a catcher
    ("auto", "mailpit", False),
    ("ssl", "127.0.0.1", False),
])
def test_catcher_mode_only_when_explicit(mode, host, expected):
    assert mail.is_catcher(_settings(smtp_mode=mode, smtp_host=host)) is expected


def test_mail_enabled_in_catcher_mode_without_secrets_and_off_without_recipients():
    assert mail.mail_enabled(_settings())
    assert not mail.mail_enabled(_settings(recipient=""))
    # a real relay still needs its key and a sender
    assert not mail.mail_enabled(_settings(smtp_mode="auto", smtp_host="smtp.resend.com"))
    assert mail.mail_enabled(_settings(smtp_mode="auto", smtp_host="smtp.resend.com", smtp_password="k",
                                       mail_from="r@x.test"))


async def test_send_mail_delivers_body_and_attachments_to_catcher(smtp_server):
    settings = _settings(smtp_host="127.0.0.1", smtp_port=smtp_server.port)
    await mail.send_mail(settings, ["a@example.test"], "Сводка за 27.11", "Новых сделок: 1", [
        mail.Attachment("сделки.xlsx", b"PK\x03\x04xlsx", mail.XLSX_MIME),
        mail.Attachment("kp.pdf", b"%PDF-1.7", "application/pdf"),
    ])
    assert len(smtp_server.inbox) == 1
    got = smtp_server.inbox[0]
    assert got.rcpt_to == ["a@example.test"]
    assert got.mail_from == mail.CATCHER_FROM
    msg = got.message
    assert msg["Subject"] == "Сводка за 27.11"
    assert "Новых сделок: 1" in msg.get_body(("plain",)).get_content()
    parts = {p.get_filename(): p.get_content() for p in msg.iter_attachments()}
    assert parts == {"сделки.xlsx": b"PK\x03\x04xlsx", "kp.pdf": b"%PDF-1.7"}
    assert "AUTH" not in smtp_server.commands and "STARTTLS" not in smtp_server.commands


async def test_rejection_reports_operation_and_code_never_server_text(smtp_server):
    smtp_server.reject_data = True
    settings = _settings(smtp_host="127.0.0.1", smtp_port=smtp_server.port)
    with pytest.raises(mail.MailError) as info:
        await mail.send_mail(settings, ["a@example.test"], "s", "b")
    text = str(info.value)
    assert "554" in text and "data" in text
    assert SERVER_SECRET not in text and SERVER_SECRET not in repr(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__  # no traceback chain carries it


async def test_teardown_failure_after_accepted_data_counts_as_sent(smtp_server):
    smtp_server.quit_reply = f"421 {SERVER_SECRET}"
    settings = _settings(smtp_host="127.0.0.1", smtp_port=smtp_server.port)
    await mail.send_mail(settings, ["a@example.test"], "s", "b")  # no raise
    assert len(smtp_server.inbox) == 1


async def test_auto_mode_on_a_plain_port_requires_starttls_and_sends_nothing_without_it(smtp_server):
    # the fake server does not offer STARTTLS: auto mode must refuse to send in clear text
    settings = _settings(smtp_mode="auto", smtp_host="127.0.0.1", smtp_port=smtp_server.port,
                         smtp_password="k", mail_from="r@x.test")
    with pytest.raises(mail.MailError, match="starttls"):
        await mail.send_mail(settings, ["a@example.test"], "s", "b")
    assert smtp_server.inbox == []
    assert "MAIL" not in smtp_server.commands and "AUTH" not in smtp_server.commands


class _Recorder:
    def __init__(self):
        self.calls = []

    def classes(self):
        rec = self

        class FakeSMTP:
            def __init__(self, host, port, timeout=None, context=None):
                rec.calls.append(("connect", type(self).__name__, host, port))
                if context is not None:
                    rec.calls.append(("ctx", context.verify_mode, context.check_hostname))

            def ehlo(self):
                rec.calls.append(("ehlo",))

            def starttls(self, context=None):
                rec.calls.append(("starttls",))
                rec.calls.append(("ctx", context.verify_mode, context.check_hostname))

            def login(self, user, password):
                rec.calls.append(("login", user, password))

            def send_message(self, msg, from_addr=None, to_addrs=None):
                rec.calls.append(("send", from_addr, tuple(to_addrs)))
                return {}

            def quit(self):
                rec.calls.append(("quit",))

            def close(self):
                pass

        class FakeSSL(FakeSMTP):
            pass

        return FakeSMTP, FakeSSL


@pytest.mark.parametrize("mode,port,cls,starttls", [
    ("auto", 465, "FakeSSL", False),
    ("auto", 587, "FakeSMTP", True),
    ("ssl", 2465, "FakeSSL", False),
    ("starttls", 2587, "FakeSMTP", True),
])
def test_relay_modes_use_verified_tls_and_login(monkeypatch, mode, port, cls, starttls):
    rec = _Recorder()
    smtp_cls, ssl_cls = rec.classes()
    monkeypatch.setattr(mail.smtplib, "SMTP", smtp_cls)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", ssl_cls)
    s = _settings(smtp_mode=mode, smtp_host="smtp.resend.com", smtp_port=port, smtp_password=SecretStr("k"),
                  mail_from="r@x.test")
    mail._send_sync(s, mail.build_message(s, ["a@x.test"], "s", "b", ()), ["a@x.test"])
    assert rec.calls[0] == ("connect", cls, "smtp.resend.com", port)
    assert ("starttls",) in rec.calls if starttls else ("starttls",) not in rec.calls
    assert ("ctx", ssl.CERT_REQUIRED, True) in rec.calls
    assert ("login", "resend", "k") in rec.calls
    assert ("send", "r@x.test", ("a@x.test",)) in rec.calls
