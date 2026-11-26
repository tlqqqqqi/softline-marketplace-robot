"""Tunable numbers of the rules (prefilter, H1-H5, C1-C5, margin, priority) in one frozen value.

Defaults come from `Settings` (env); the runtime-editable `settings` table (the same keys the API
writes; `fit_threshold` is not a rule input, it filters deals at read time) overrides them per key:

- `default_discount_pct` (number, 15 = 15%), `vendor_discounts` {vendor name: pct}, matched
  case-insensitively against the store vendor;
- `weights` {"criteria": 0.5, "margin": 0.35, "urgency": 0.15} (must sum to 1);
- `nmc_cap` (number), `deadline_buffer_hours` (int);
- `target_margin` (RUB ex VAT at which margin earns its full priority share, default 30 000).

Local constants that are not settings yet: max postpay days (7), C4 minimum lead time (48 h),
minimum delivery days (2), minimum SKU confidence (0.8).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

SETTING_KEYS = (
    "nmc_cap", "deadline_buffer_hours", "default_discount_pct", "vendor_discounts", "weights", "target_margin",
)


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value).replace(",", ".").strip())
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


@dataclass(frozen=True)
class RuleConfig:
    nmc_cap: Decimal = Decimal("1000000")
    deadline_buffer_hours: int = 24
    default_discount_pct: Decimal = Decimal("15")
    vendor_discount_pct: Mapping[str, Decimal] = field(default_factory=dict)
    weight_criteria: Decimal = Decimal("0.5")
    weight_margin: Decimal = Decimal("0.35")
    weight_urgency: Decimal = Decimal("0.15")
    target_margin: Decimal = Decimal("30000")
    max_postpay_days: int = 7
    c4_min_hours: int = 48
    min_delivery_days: int = 2
    min_confidence: Decimal = Decimal("0.8")

    def __post_init__(self) -> None:
        total = self.weight_criteria + self.weight_margin + self.weight_urgency
        if total != Decimal("1"):
            raise ValueError(f"priority weights must sum to 1, got {total}")
        if self.target_margin <= 0:
            raise ValueError("target_margin must be positive")
        norm = {str(k).strip().casefold(): Decimal(str(v)) for k, v in dict(self.vendor_discount_pct).items()}
        object.__setattr__(self, "vendor_discount_pct", norm)

    def discount_for(self, vendor: str | None) -> Decimal:
        """Vendor discount in percent (15 = 15%); the default when the vendor has no row."""
        if vendor:
            pct = self.vendor_discount_pct.get(vendor.strip().casefold())
            if pct is not None:
                return pct
        return self.default_discount_pct

    @classmethod
    def from_settings(cls, settings: Any, overrides: Mapping[str, Any] | None = None) -> RuleConfig:
        cfg = cls(
            nmc_cap=Decimal(str(settings.nmc_cap)),
            deadline_buffer_hours=int(settings.deadline_buffer_hours),
            default_discount_pct=Decimal(str(settings.default_vendor_discount_pct)),
        )
        return cfg.with_overrides(overrides or {})

    def with_overrides(self, overrides: Mapping[str, Any]) -> RuleConfig:
        """Apply `settings` table values; malformed values are ignored (the default stays)."""
        changes: dict[str, Any] = {}
        if (v := _dec(overrides.get("nmc_cap"))) is not None and v > 0:
            changes["nmc_cap"] = v
        if (v := _dec(overrides.get("deadline_buffer_hours"))) is not None and v >= 0:
            changes["deadline_buffer_hours"] = int(v)
        if (v := _dec(overrides.get("default_discount_pct"))) is not None and 0 <= v < 100:
            changes["default_discount_pct"] = v
        if (v := _dec(overrides.get("target_margin"))) is not None and v > 0:
            changes["target_margin"] = v
        discounts = overrides.get("vendor_discounts")
        if isinstance(discounts, Mapping):
            parsed = {k: d for k, raw in discounts.items() if (d := _dec(raw)) is not None and 0 <= d < 100}
            changes["vendor_discount_pct"] = parsed
        weights = overrides.get("weights")
        if isinstance(weights, Mapping):
            w = {k: _dec(weights.get(k)) for k in ("criteria", "margin", "urgency")}
            if all(x is not None and x >= 0 for x in w.values()) and sum(w.values()) == Decimal("1"):
                changes.update(weight_criteria=w["criteria"], weight_margin=w["margin"], weight_urgency=w["urgency"])
        return replace(self, **changes) if changes else self


async def load_rule_config(session: AsyncSession, settings: Any) -> RuleConfig:
    from mprobot.db.models import Setting

    rows = (await session.execute(select(Setting).where(Setting.key.in_(SETTING_KEYS)))).scalars().all()
    return RuleConfig.from_settings(settings, {row.key: row.value for row in rows})
