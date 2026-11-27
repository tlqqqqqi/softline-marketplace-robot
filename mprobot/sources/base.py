"""Platform plugin contract.

A plugin owns exactly one platform. The runner drives it through a narrow surface:

- `iter_pages(cursor)` - async generator of raw `SourcePage`s from the cursor onward; each page
  may carry `next_cursor`, persisted in the same transaction as that page's lots;
- `parse(page)` - page -> list of `LotCandidate` (pure, no I/O). Use `parse_rows` to get error
  accounting and the parse-drift guard for free;
- `fetch_card(lot)` - optional enrichment from the lot's card page (default: unchanged lot);
  `card_needed(lot)` says whether that makes a request (False: no delay before it);
- `probe()` - health check that reports, never raises.

The plugin never chooses its transport: the registry builds the HTTP client from the module's
`DESCRIPTOR` and hands it to `DESCRIPTOR.factory(settings, client)`.

Errors are typed so the runner classifies them instead of matching messages.
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from mprobot.core.models import LotCandidate, ProbeResult, SourceCursor, SourcePage

if TYPE_CHECKING:
    from mprobot.config import Settings
    from mprobot.sources.http import SourceHttpClient

logger = logging.getLogger(__name__)

# More than this share of rows failing to parse means the page layout drifted: the run's output
# cannot be trusted, so the page fails as a whole instead of silently shrinking.
PARSE_DRIFT_RATIO = 0.30


class SourceError(Exception):
    """Base class for all typed source-plugin errors."""


class TransportError(SourceError):
    """Network-level failure: timeouts, proxy down, 4xx/5xx, exhausted retries.

    `read_total`: bytes actually pulled off the wire before the failure (attachment budgets).
    """

    def __init__(self, *args: object, read_total: int = 0) -> None:
        super().__init__(*args)
        self.read_total = read_total


class RateLimitError(SourceError):
    """The platform answered HTTP 429; the runner decides how to back off."""


class TransportConfigError(SourceError):
    """The platform's transport cannot be built safely (e.g. gov transport without GOV_PROXY_URL).

    Fail closed: the platform's run is recorded as failed, no request is made, others continue.
    """


class ParseDriftError(SourceError):
    """Page structure changed enough that the output cannot be trusted."""


class ParsedLots(list):
    """`parse` result: a plain list of LotCandidate plus the rows that failed (count + short texts)."""

    def __init__(
        self, lots: Iterable[LotCandidate] = (), errors: int = 0, error_details: list[str] | None = None
    ) -> None:
        super().__init__(lots)
        self.errors = errors
        self.error_details = list(error_details or [])


class BaseSource(ABC):
    """One platform. Subclasses set `name` (== descriptor id) and implement the abstracts."""

    name: str
    # Bump when the parser changes what it extracts; stamped into evidence as the extraction version.
    parser_version: ClassVar[int] = 1
    supports_card: ClassVar[bool] = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if getattr(cls, "__abstractmethods__", None):
            return
        name = getattr(cls, "name", None)
        if not isinstance(name, str) or not name:
            raise TypeError(f"{cls.__name__} must define a non-empty class-level `name`")

    @abstractmethod
    def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        """Yield raw pages starting from `cursor` (empty dict = from scratch)."""

    @abstractmethod
    def parse(self, page: SourcePage) -> list[LotCandidate]:
        """Parse one page into candidates. Return `ParsedLots` to report row errors."""

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        """Optional: enrich from the card page. Set `supports_card = True` when overridden."""
        return lot

    def card_needed(self, lot: LotCandidate) -> bool:
        """False when `fetch_card` makes no request for this lot (the runner then skips the card delay)."""
        return True

    def parse_rows(self, rows: Iterable[Any], parse_one: Callable[[Any], LotCandidate | None]) -> ParsedLots:
        """Apply `parse_one` per row; None = row deliberately skipped (not an error).

        A row raising counts as an error; more than PARSE_DRIFT_RATIO of rows failing raises
        ParseDriftError.
        """
        lots: list[LotCandidate] = []
        errors = 0
        details: list[str] = []
        total = 0
        for row in rows:
            total += 1
            try:
                lot = parse_one(row)
            except Exception as exc:  # noqa: BLE001 - counted, logged, judged below
                errors += 1
                details.append(f"row {total - 1}: {type(exc).__name__}: {exc}"[:300])
                logger.warning("%s: row parse failed: %s: %s", self.name, type(exc).__name__, exc)
                continue
            if lot is not None:
                lots.append(lot)
        if total and errors / total > PARSE_DRIFT_RATIO:
            raise ParseDriftError(f"{self.name}: {errors}/{total} rows failed to parse")
        return ParsedLots(lots, errors=errors, error_details=details)

    async def probe(self) -> ProbeResult:
        """Fetch and parse the first page. ok iff it yields at least one lot."""
        try:
            async for page in self.iter_pages({}):
                lots = self.parse(page)
                if lots:
                    return ProbeResult(ok=True, detail=f"first page: {len(lots)} lots")
                return ProbeResult(ok=False, detail="first page parsed to 0 lots")
            return ProbeResult(ok=False, detail="iter_pages yielded no pages")
        except Exception as exc:  # noqa: BLE001 - a health check reports, never raises
            return ProbeResult(ok=False, detail=f"{type(exc).__name__}: {exc}")


Transport = Literal["direct", "ru", "gov"]
TRANSPORTS: frozenset[str] = frozenset({"direct", "ru", "gov"})
_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")

# factory(settings, client) -> BaseSource. `client` is built by the registry from the descriptor
# (it may be None in tests and for the offline fixture plugin).
SourceFactory = Callable[["Settings", "SourceHttpClient | None"], BaseSource]


@dataclass(frozen=True)
class SourceDescriptor:
    """What every plugin module exports as `DESCRIPTOR`.

    - `id`: platform id, stored in `platforms.name` and `lots.platform`; lowercase snake_case;
    - `transport`: `direct` (no proxy), `ru` (RU egress, optional RU proxy), `gov` (gov proxy);
    - `allowlist`: exact lowercase hostnames the client may call (required for ru/gov; when set
      for direct, enforced there too);
    - `factory(settings, client)`: builds the plugin with the ready client;
    - `enabled_by_default`: seeds `platforms.enabled`; the fixture plugin is off in production.
    """

    id: str
    title: str
    transport: Transport
    allowlist: frozenset[str]
    factory: SourceFactory
    enabled_by_default: bool = True
    schedule_minutes: int = 90
    notes: str = ""
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _ID_RE.match(self.id):
            raise ValueError(f"descriptor id {self.id!r} must be lowercase snake_case")
        if self.transport not in TRANSPORTS:
            raise ValueError(f"{self.id}: transport {self.transport!r} not in {sorted(TRANSPORTS)}")
        object.__setattr__(self, "allowlist", frozenset(self.allowlist))
        if self.transport in ("ru", "gov") and not self.allowlist:
            raise ValueError(f"{self.id}: transport {self.transport!r} needs a non-empty allowlist")
        for host in self.allowlist:
            if not _HOST_RE.match(host):
                raise ValueError(f"{self.id}: allowlist entry {host!r} is not a bare lowercase hostname")
