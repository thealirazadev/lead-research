import smtplib
from email.message import EmailMessage
from typing import Any

import pytest

from teamcore import MailNotConfigured, SMTPClient


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host: str, port: int, timeout: float, **kwargs: Any) -> None:
        self.host, self.port, self.kwargs = host, port, kwargs
        self.calls: list[str] = []
        self.refused: dict[str, Any] = {}
        FakeSMTP.instances.append(self)

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *_: object) -> None:
        self.calls.append("quit")

    def starttls(self, context: Any) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login {user}")

    def send_message(self, message: EmailMessage) -> dict[str, Any]:
        self.calls.append(f"send {message['To']}")
        return self.refused


@pytest.fixture(autouse=True)
def fake(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)


def message() -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = "a@example.com"
    msg.set_content("hi")
    return msg


def test_from_env_defaults_and_ports(tmp_path: Any) -> None:
    secret = tmp_path / "pw"
    secret.write_text("s3cret\n")
    client = SMTPClient.from_env(
        {"SMTP_HOST": "mail", "SMTP_USERNAME": "me", "SMTP_PASSWORD_FILE": str(secret)}
    )
    assert (client.port, client.security, client.password) == (587, "starttls", "s3cret")
    assert SMTPClient.from_env({"SMTP_HOST": "m", "SMTP_SECURITY": "ssl"}).port == 465
    assert SMTPClient.from_env({"SMTP_HOST": "m", "SMTP_PORT": "2525"}).port == 2525
    assert "s3cret" not in repr(client)
    with pytest.raises(MailNotConfigured):
        SMTPClient.from_env({})
    with pytest.raises(ValueError):
        SMTPClient.from_env({"SMTP_HOST": "m", "SMTP_SECURITY": "tls1"})
    with pytest.raises(ValueError):
        SMTPClient("m", security="plain")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("security", "expected"),
    [
        ("starttls", ["starttls", "login me", "send a@example.com", "quit"]),
        ("ssl", ["login me", "send a@example.com", "quit"]),
        ("none", ["login me", "send a@example.com", "quit"]),
    ],
)
def test_send(security: str, expected: list[str]) -> None:
    SMTPClient("mail", 25, "me", "pw", security=security).send(message())  # type: ignore[arg-type]
    assert FakeSMTP.instances[0].calls == expected


def test_refused_recipient_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    original = FakeSMTP.send_message

    def refuse(self: FakeSMTP, msg: EmailMessage) -> dict[str, Any]:
        original(self, msg)
        return {"a@example.com": (550, b"no")}

    monkeypatch.setattr(FakeSMTP, "send_message", refuse)
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        SMTPClient("mail", security="none").send(message())
