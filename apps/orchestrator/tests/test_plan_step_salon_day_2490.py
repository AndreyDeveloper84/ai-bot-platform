"""GH #2490 — горизонт записи от шага плана считается от дня салона услуги.

``_today`` был ``timezone.localdate()`` — днём сервера (UTC). После полуночи в
салоне первым у каталога спрашивался прошедший день.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from apps.orchestrator import plan_step_card as step

AFTER_MOSCOW_MIDNIGHT = datetime(2027, 3, 10, 22, 30, tzinfo=UTC)
AFTER_URAL_MIDNIGHT = datetime(2027, 3, 10, 20, 0, tzinfo=UTC)
OPTION = {"tenant_offer_ref": "offer", "specialist_ref": "spec"}


def _first_asked_day(monkeypatch: pytest.MonkeyPatch, service: Any, moment: datetime) -> str:
    monkeypatch.setattr("django.utils.timezone.now", lambda: moment)
    monkeypatch.setattr(step, "_mirror_service", lambda option: service)
    asked: list[str] = []

    def day_slots(option: dict[str, Any], day: str) -> list[str]:
        asked.append(day)
        return [f"{day}T10:00:00+03:00"]

    monkeypatch.setattr(step, "_day_slots", day_slots)

    days, nearest = step._free_days(OPTION)

    assert days[0] == asked[0]
    assert nearest == [f"{asked[0]}T10:00:00+03:00"]
    return asked[0]


def _service(tz: str) -> SimpleNamespace:
    return SimpleNamespace(tenant=SimpleNamespace(pk=2490, timezone=tz))


def test_after_midnight_in_the_salon_the_horizon_starts_today_not_yesterday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = _first_asked_day(monkeypatch, _service("Europe/Moscow"), AFTER_MOSCOW_MIDNIGHT)

    assert day == "2027-03-11"


def test_the_day_is_the_one_of_the_services_salon(monkeypatch: pytest.MonkeyPatch) -> None:
    ural = _first_asked_day(monkeypatch, _service("Asia/Yekaterinburg"), AFTER_URAL_MIDNIGHT)
    moscow = _first_asked_day(monkeypatch, _service("Europe/Moscow"), AFTER_URAL_MIDNIGHT)

    assert (ural, moscow) == ("2027-03-11", "2027-03-10")


def test_a_service_whose_salon_is_not_named_gets_the_fallback_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _first_asked_day(monkeypatch, None, AFTER_MOSCOW_MIDNIGHT) == "2027-03-11"
    assert _first_asked_day(monkeypatch, None, AFTER_URAL_MIDNIGHT) == "2027-03-10"


def test_an_unreadable_service_ref_names_no_salon() -> None:
    assert step._salon_of({"tenant_offer_ref": "not-a-uuid"}) is None


def test_a_synthetic_service_does_not_ask_the_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(option: dict[str, Any]) -> Any:
        raise AssertionError("синтетической услуги в зеркале нет — спрашивать нечего")

    monkeypatch.setattr(step, "_mirror_service", forbidden)

    assert step._salon_of({**OPTION, "synthetic": True}) is None
