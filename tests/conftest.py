"""Keeps the opt-in Enterprise-signup helper (tests/_enterprise_signup.py) scoped to the test
modules that set ENTERPRISE_SIGNUPS = True."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

import _enterprise_signup  # noqa: E402


def pytest_collectstart(collector) -> None:  # noqa: ANN001
    _enterprise_signup.off()


@pytest.fixture(autouse=True)
def _enterprise_signups_scope(request):  # noqa: ANN001, ANN202
    if getattr(request.module, "ENTERPRISE_SIGNUPS", False):
        _enterprise_signup.on()
    else:
        _enterprise_signup.off()
    yield
    _enterprise_signup.off()
