"""Smoke tests for package metadata."""

import specfuzz


def test_package_version_defined() -> None:
    assert isinstance(specfuzz.__version__, str)
    assert specfuzz.__version__ != ""
