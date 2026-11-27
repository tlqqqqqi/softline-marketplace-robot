"""Script-only prefilter: the cheap hard filters before any LLM call.

Rules (three-valued, see `score.hard_filters`): H1 software words / ОКПД2, H2 НМЦ <= cap,
H4 not МСП-only, H5 deadline later than now + buffer. H3 (КП only) is recorded but never excludes
here: the script cannot tell it conclusively. A lot is excluded only on a conclusive fail; an
unknown goes on to card enrichment, classification and documents, and the hard filters run again
at `score`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from mprobot.core.rule_config import RuleConfig
from mprobot.core.score import FAIL, Check, LotView, hard_checks_json, hard_filters

PREFILTER_CODES = ("H1", "H2", "H4", "H5")


@dataclass(frozen=True)
class PrefilterResult:
    checks: dict[str, Check]
    excluded: bool
    reason: str | None  # Russian, set when excluded
    waived: frozenset[str] = frozenset()

    @property
    def hard_checks(self) -> dict:
        return hard_checks_json(self.checks, self.waived)


def prefilter(lot: LotView, now: datetime, cfg: RuleConfig, waived: frozenset[str] = frozenset()) -> PrefilterResult:
    """`waived`: hard checks a manager overrode; their fail is recorded but does not exclude."""
    checks = hard_filters(lot, None, now, cfg)
    fails = [checks[k].why for k in PREFILTER_CODES if checks[k].state == FAIL and k not in waived]
    return PrefilterResult(checks=checks, excluded=bool(fails), reason="; ".join(fails) if fails else None,
                           waived=waived)
