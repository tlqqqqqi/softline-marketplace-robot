"""SMTP delivery against a real socket server: catcher mode (mailpit-like) and the auth path."""

import pytest
from pydantic import SecretStr

from mprobot.config import Settings
from mprobot.notify import mail


def _settings(**kw) -> Settings:
    base = dict(_env_file=None, smtp_host="localhost", smtp_port=1025, smtp_password="", mail_from="",
                recipient="a@example.test, b@example.test")
    base.update(kw)
    return Settings(**base)


@pytest.mark.parametrize("host,password,expected", [
    ("localhost", "", True),
    ("127.0.0.1", "", True),
    ("mailpit", "", True),
    ("localhost", "re_key", False),  # a password means a real relay, even on localhost
    ("smtp.resend.com", "", False),
])
def test_catcher_mode_is_derived_from_host_and_missing_password(host, password, expected):
    assert mail.is_catcher(_settings(smtp_host=host, smtp_password=password)) is expected


def test_mail_enabled_in_catcher_mode_without_secrets_and_off_without_recipients():
    assert mail.mail_enabled(_settings())
    assert not mail.mail_enabled(_settings(recipient=""))
    # a real relay still needs its key and a sender
    assert not mail.mail_enabled(_settings(smtp_host="smtp.resend.com"))
    assert mail.mail_enabled(_settings(smtp_host="smtp.resend.com", smtp_password="k", mail_from="r@x.test"))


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


async def test_send_mail_raises_when_server_rejects(smtp_server):
    smtp_server.reject_data = True
    settings = _settings(smtp_host="127.0.0.1", smtp_port=smtp_server.port)
    with pytest.raises(mail.MailError):
        await mail.send_mail(settings, ["a@example.test"], "s", "b")


def test_relay_mode_uses_tls_and_login(monkeypatch):
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            calls.append(("connect", type(self).__name__, host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context=None):
            calls.append(("starttls",))

        def login(self, user, password):
            calls.append(("login", user, password))

        def send_message(self, msg, from_addr=None, to_addrs=None):
            calls.append(("send", from_addr, tuple(to_addrs)))
            return {}

    class FakeSSL(FakeSMTP):
        pass

    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSSL)
    s465 = _settings(smtp_host="smtp.resend.com", smtp_port=465, smtp_password=SecretStr("k"), mail_from="r@x.test")
    mail._send_sync(s465, mail.build_message(s465, ["a@x.test"], "s", "b", ()), ["a@x.test"])
    assert calls == [("connect", "FakeSSL", "smtp.resend.com", 465), ("login", "resend", "k"),
                     ("send", "r@x.test", ("a@x.test",))]
    calls.clear()
    s587 = _settings(smtp_host="smtp.resend.com", smtp_port=587, smtp_password=SecretStr("k"), mail_from="r@x.test")
    mail._send_sync(s587, mail.build_message(s587, ["a@x.test"], "s", "b", ()), ["a@x.test"])
    assert calls[0] == ("connect", "FakeSMTP", "smtp.resend.com", 587) and calls[1] == ("starttls",)
