"""Shared test settings."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_real_park_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run retries temporarily parked phases after 5, 15 and 45 minutes. Tests that do not
    exercise that retry pass must not sit through real waits, so they start with no retries;
    tests of the retry pass set ``engine._park_retry_delays`` themselves."""
    monkeypatch.setattr("nightshift.engine.state_machine.PARK_RETRY_DELAYS_SECONDS", ())
