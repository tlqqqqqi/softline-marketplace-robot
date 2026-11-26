"""Descriptor discovery: every module in mprobot/sources/platforms/ declares DESCRIPTOR."""

import types

import pytest

from mprobot.sources.base import BaseSource, SourceDescriptor
from mprobot.sources.registry import collect_descriptors, load_descriptors


def _module(name: str, descriptor) -> types.ModuleType:
    mod = types.ModuleType(name)
    if descriptor is not None:
        mod.DESCRIPTOR = descriptor
    return mod


def _desc(id_: str) -> SourceDescriptor:
    return SourceDescriptor(id=id_, title=id_, transport="direct", allowlist=frozenset(), factory=lambda s, c: None)


def test_real_registry_finds_the_fixture_plugin():
    descriptors = load_descriptors()
    assert "fixture" in descriptors
    assert descriptors["fixture"].transport == "direct"


def test_every_real_descriptor_is_unique_and_builds_a_source():
    from mprobot.config import Settings

    descriptors = load_descriptors()
    assert len(descriptors) == len({d.id for d in descriptors.values()})
    for d in descriptors.values():
        source = d.factory(Settings(_env_file=None), None)
        assert isinstance(source, BaseSource)
        assert source.name == d.id


def test_duplicate_ids_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        collect_descriptors([_module("a", _desc("x")), _module("b", _desc("x"))])


def test_module_without_descriptor_is_rejected():
    with pytest.raises(ValueError, match="DESCRIPTOR"):
        collect_descriptors([_module("a", None)])


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(id="Bad-Id", transport="direct", allowlist=frozenset()),
        dict(id="ok", transport="tor", allowlist=frozenset()),
        dict(id="ok", transport="ru", allowlist=frozenset()),
        dict(id="ok", transport="gov", allowlist=frozenset({"HTTPS://x"})),
    ],
)
def test_descriptor_validation(kwargs):
    with pytest.raises(ValueError):
        SourceDescriptor(title="t", factory=lambda s, c: None, **kwargs)
