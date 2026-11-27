"""Document link hygiene shared by source plugins.

A platform card lists attachment links; only links on the platform's own hosts are kept. Each
href is resolved against the page it came from, then kept when its scheme is https (or http for
a host listed in `http_hosts`, i.e. one that only serves http) and its exact hostname is in the
descriptor allowlist. Everything else is returned as `dropped` for the lot's raw/evidence.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urljoin, urlsplit

from mprobot.core.models import DocRef


def filter_doc_links(
    links: Iterable[tuple[str, str]],
    base_url: str,
    allowlist: Iterable[str],
    http_hosts: Iterable[str] = (),
) -> tuple[tuple[DocRef, ...], list[dict]]:
    """(name, href) pairs -> (kept DocRefs, dropped [{name, url, reason}])."""
    allowed = {h.lower() for h in allowlist}
    plain = {h.lower() for h in http_hosts}
    kept: list[DocRef] = []
    dropped: list[dict] = []
    for name, href in links:
        url = urljoin(base_url, (href or "").strip())
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        try:
            port = parts.port
        except ValueError:
            port = -1
        if host not in allowed:
            reason = "host not in allowlist"
        elif port not in (None, {"https": 443, "http": 80}.get(parts.scheme)):
            reason = f"port {port} not allowed"
        elif parts.scheme == "https" or (parts.scheme == "http" and host in plain):
            kept.append(DocRef(name=name, url=url))
            continue
        else:
            reason = f"scheme {parts.scheme or 'none'} not allowed"
        dropped.append({"name": name, "url": url, "reason": reason})
    return tuple(kept), dropped
