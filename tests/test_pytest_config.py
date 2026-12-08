"""The pytest configuration itself."""
from __future__ import annotations


def test_slow_marker_is_registered(pytestconfig):
    markers = pytestconfig.getini("markers")
    assert any(m.startswith("slow:") for m in markers)


def test_unregistered_markers_are_errors(pytestconfig):
    assert "--strict-markers" in pytestconfig.getini("addopts") or \
        pytestconfig.getoption("strict_markers")
