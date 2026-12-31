"""Shared test fixtures."""

from pathlib import Path

import pytest

import custom_components

# pytest-homeassistant-custom-component pre-imports its own `custom_components`
# package; add the repo's so ha_kumo_ws is importable.
_repo_cc = str(Path(__file__).parent.parent / "custom_components")
if _repo_cc not in custom_components.__path__:
    custom_components.__path__.append(_repo_cc)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading of custom integrations in all tests."""
    yield
