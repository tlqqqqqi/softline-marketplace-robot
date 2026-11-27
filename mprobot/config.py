"""Application settings. Every secret comes from the environment (or this checkout's .env).

Only the integrator edits this file; lanes ask for new keys instead of adding them.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]

Effort = Literal["minimal", "low", "medium", "high"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # an empty KEY= line (as in .env.example) means "use the default"
        env_ignore_empty=True,
    )

    # --- storage
    database_url: str = "postgresql+asyncpg://mprobot:mprobot@127.0.0.1:5433/mprobot"
    data_dir: Path = ROOT / "var"  # КП files, downloaded attachments
    catalog_dir: Path = ROOT / "crawl" / "raw" / "families"
    catalog_jsonl: str = str(ROOT / "crawl" / "catalog.jsonl")  # os.pathsep-separated list of catalog files

    # --- egress
    # RU egress for `ru` platforms; empty = direct (the stand runs on a Russian VPS).
    ru_proxy_url: str = ""
    # State-adjacent platforms (`gov` transport): http(s):// static proxy or socks5://.
    gov_proxy_url: str = ""
    # Foreign egress for OpenRouter/Telegram when the host cannot reach them directly; empty = direct.
    egress_proxy_url: str = ""

    # --- LLM (OpenRouter; the big role may go through AnyModel instead)
    openrouter_api_key: SecretStr = SecretStr("")
    # ANYMODEL_API_KEY set -> the big role (read_docs, pick_sku) runs LLM_MODEL_BIG_ANYMODEL on AnyModel;
    # the small role and the fallback stay on OpenRouter. Empty = everything on OpenRouter.
    anymodel_api_key: SecretStr = SecretStr("")
    llm_model_big_anymodel: str = "glm/glm-5.3-flash"
    llm_model_small: str = "google/gemma-4-31b-it"  # classify, justify
    llm_model_big: str = "z-ai/glm-5.3-flash"  # read_docs, pick_sku
    llm_model_fallback: str = "google/gemini-4-carbon"  # only when the primary does not answer
    llm_small_effort: Effort | None = None  # Gemma takes no reasoning effort
    llm_big_effort: Effort | None = "low"
    llm_fallback_effort: Effort = "low"
    llm_timeout_seconds: float = 90.0
    llm_max_tokens: int = 4000
    llm_attempts_per_model: int = 2

    # --- rules
    nmc_cap: Decimal = Decimal("1000000")
    deadline_buffer_hours: int = 24
    fit_threshold: int = Field(default=4, ge=0, le=5)
    default_vendor_discount_pct: Decimal = Decimal("15")
    kp_default_validity_days: int = 14
    attachment_max_bytes: int = 20 * 1024 * 1024
    attachment_timeout_seconds: float = 60.0
    collect_interval_minutes: int = 90

    # --- delivery
    smtp_host: str = "smtp.resend.com"
    smtp_port: int = 465
    smtp_user: str = "resend"
    smtp_password: SecretStr = SecretStr("")  # Resend API key
    # catcher = plain SMTP to a local mail catcher (mailpit); auto = 465 implicit TLS, else STARTTLS required
    smtp_mode: Literal["auto", "catcher", "ssl", "starttls"] = "auto"
    mail_from: str = ""
    recipient: str = ""  # RECIPIENT: report e-mail recipient(s), comma-separated; empty = e-mail off
    daily_mail_hour_msk: int = 9
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""

    # --- web
    web_login: str = ""
    web_password: SecretStr = SecretStr("")
    web_session_secret: SecretStr = SecretStr("")
    public_base_url: str = ""

    # Missing optional secrets switch the feature off instead of crashing the process.
    @property
    def mail_recipients(self) -> list[str]:
        return [r.strip() for r in self.recipient.split(",") if r.strip()]

    @property
    def email_enabled(self) -> bool:
        return bool(self.mail_recipients and self.smtp_password.get_secret_value() and self.mail_from)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token.get_secret_value() and self.telegram_chat_id)

    @property
    def llm_enabled(self) -> bool:
        return bool(self.openrouter_api_key.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
