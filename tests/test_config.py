from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from mprobot.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@127.0.0.1:5433/x", **kw)


def test_defaults_match_the_product_decisions():
    s = _settings()
    assert s.llm_model_small == "google/gemma-4-31b-it"
    assert s.llm_model_big == "z-ai/glm-5.3-flash"
    assert s.llm_model_fallback == "anthropic/claude-opus-5.5"
    assert s.llm_fallback_effort == "low"
    assert s.nmc_cap == Decimal("1000000")
    assert s.fit_threshold == 4
    assert (s.smtp_host, s.smtp_port, s.smtp_user) == ("smtp.resend.com", 465, "resend")


def test_secrets_come_from_env_and_never_print(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    s = _settings()
    assert s.openrouter_api_key.get_secret_value() == "sk-or-secret"
    assert "sk-or-secret" not in repr(s)
    assert "123:abc" not in repr(s)


def test_fit_threshold_bounds():
    with pytest.raises(ValidationError):
        _settings(fit_threshold=6)


def test_env_example_lists_every_setting_without_values():
    lines = [
        ln.strip() for ln in (ROOT / ".env.example").read_text().splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    keys = {ln.split("=", 1)[0] for ln in lines}
    assert all(ln.endswith("=") for ln in lines), "values must stay empty in .env.example"
    expected = {name.upper() for name in Settings.model_fields}
    assert expected <= keys, f"missing in .env.example: {sorted(expected - keys)}"


def test_env_example_copied_verbatim_is_loadable(tmp_path):
    env = tmp_path / ".env"
    env.write_text((ROOT / ".env.example").read_text())
    s = Settings(_env_file=env)
    assert s.fit_threshold == 4 and s.llm_small_effort is None
