"""GH #2490 — веер свободных дней начинается с «сегодня» салона.

``get_available_dates`` спрашивает каталог по одному дню, начиная с
«сегодня». Им был ``date.today()`` — день сервера (UTC): после полуночи в
салоне первым спрашивался прошедший день, а последний день окна не
спрашивался вовсе.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from apps.integrations.ayla import booking_client as bc
from apps.tenancy.context import tenant_scope

AFTER_MOSCOW_MIDNIGHT = datetime(2027, 3, 10, 22, 30, tzinfo=UTC)
AFTER_URAL_MIDNIGHT = datetime(2027, 3, 10, 20, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clear_django_cache() -> None:
    from django.core.cache import cache

    cache.clear()


def _salon(tz: str) -> Any:
    return SimpleNamespace(id=f"salon-{tz or 'unset'}", pk=2490, timezone=tz)


def _asked_days(
    monkeypatch: pytest.MonkeyPatch, salon: Any, moment: datetime
) -> tuple[list[str], list[str]]:
    """(дни, спрошенные у каталога; дни, отданные вызывающему) — окно в три дня."""
    monkeypatch.setattr("django.utils.timezone.now", lambda: moment)
    asked: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        day = req.url.params.get("date")
        asked.append(day)
        return httpx.Response(200, json={"date": day, "slots": ["x"]})

    client = bc.AylaBookingHTTPClient(
        base_url="https://ayla.test",
        api_token="secret-tok",
        transport=httpx.MockTransport(handler),
    )
    with tenant_scope(salon):
        out = client.get_available_dates(specialist_id="spec-1", service_id="svc-1", window_days=3)
    return asked, out


def test_after_midnight_in_the_salon_the_past_day_is_not_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked, out = _asked_days(monkeypatch, _salon("Europe/Moscow"), AFTER_MOSCOW_MIDNIGHT)

    assert asked == ["2027-03-11", "2027-03-12", "2027-03-13"]
    assert out == asked


def test_the_window_follows_the_salons_zone_not_moscows(monkeypatch: pytest.MonkeyPatch) -> None:
    ural, _ = _asked_days(monkeypatch, _salon("Asia/Yekaterinburg"), AFTER_URAL_MIDNIGHT)
    moscow, _ = _asked_days(monkeypatch, _salon("Europe/Moscow"), AFTER_URAL_MIDNIGHT)

    assert ural[0] == "2027-03-11"
    assert moscow[0] == "2027-03-10"


def test_a_salon_without_a_zone_gets_the_fallback_day(monkeypatch: pytest.MonkeyPatch) -> None:
    asked, _ = _asked_days(monkeypatch, _salon(""), AFTER_MOSCOW_MIDNIGHT)

    assert asked[0] == "2027-03-11"


def test_outside_a_salon_scope_the_fallback_day_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    asked, _ = _asked_days(monkeypatch, None, AFTER_MOSCOW_MIDNIGHT)

    assert asked[0] == "2027-03-11"
