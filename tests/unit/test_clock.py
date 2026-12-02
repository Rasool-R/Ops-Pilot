"""strict_utc_now must be strictly increasing even when the system clock is coarse (Windows)."""

import datetime as real_datetime

import pytest

from app import clock


def test_strict_utc_now_is_strictly_increasing() -> None:
    stamps = [clock.strict_utc_now() for _ in range(1000)]
    assert all(b > a for a, b in zip(stamps, stamps[1:], strict=False))


def test_strict_utc_now_survives_a_frozen_system_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    frozen = real_datetime.datetime(2026, 1, 1, tzinfo=real_datetime.UTC)

    class FrozenDatetime(real_datetime.datetime):
        @classmethod
        def now(cls, tz: real_datetime.tzinfo | None = None) -> "FrozenDatetime":
            return cls.fromtimestamp(frozen.timestamp(), tz)

    monkeypatch.setattr(clock, "datetime", FrozenDatetime)
    monkeypatch.setattr(clock, "_last", None)
    first, second, third = (clock.strict_utc_now() for _ in range(3))
    assert first < second < third
