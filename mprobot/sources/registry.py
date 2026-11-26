"""Descriptor discovery: import every module in `mprobot.sources.platforms` and collect DESCRIPTOR.

No shared registry file to merge: a lane adds `platforms/<id>.py` with its own DESCRIPTOR and
nothing else. Duplicate ids and modules without a descriptor fail loudly at load.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Iterable
from functools import lru_cache
from types import ModuleType

from mprobot.sources import platforms
from mprobot.sources.base import SourceDescriptor


def collect_descriptors(modules: Iterable[ModuleType]) -> dict[str, SourceDescriptor]:
    found: dict[str, SourceDescriptor] = {}
    owner: dict[str, str] = {}
    for module in modules:
        descriptor = getattr(module, "DESCRIPTOR", None)
        if not isinstance(descriptor, SourceDescriptor):
            raise ValueError(f"{module.__name__}: no DESCRIPTOR (SourceDescriptor) defined")
        if descriptor.id in found:
            raise ValueError(
                f"duplicate platform id {descriptor.id!r}: {owner[descriptor.id]} and {module.__name__}"
            )
        found[descriptor.id] = descriptor
        owner[descriptor.id] = module.__name__
    return found


def platform_modules() -> list[ModuleType]:
    names = sorted(
        info.name for info in pkgutil.iter_modules(platforms.__path__) if not info.name.startswith("_")
    )
    return [importlib.import_module(f"{platforms.__name__}.{name}") for name in names]


@lru_cache(maxsize=1)
def load_descriptors() -> dict[str, SourceDescriptor]:
    """All platform descriptors by id (cached for the process)."""
    return collect_descriptors(platform_modules())
