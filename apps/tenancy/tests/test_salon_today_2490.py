"""GH #2490 — «сегодня» салона: день по его часам, а не по часам сервера.

Сервер живёт по UTC. После полуночи в салоне его «сегодня» ещё вчерашнее:
три часа в Москве, пять в Екатеринбурге. Окно, отсчитанное от такого дня,
начинается с прошедшего дня и на день короче с дальнего края.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from apps.orchestrator.time_preference import local_today
from apps.tenancy.timezones import salon_today

#: 22:30 UTC 10 марта — в Москве уже 01:30 одиннадцатого.
AFTER_MOSCOW_MIDNIGHT = datetime(2027, 3, 10, 22, 30, tzinfo=UTC)
#: 20:00 UTC 10 марта — в Екатеринбурге 01:00 одиннадцатого, в Москве ещё 23:00 десятого.
AFTER_URAL_MIDNIGHT = datetime(2027, 3, 10, 20, 0, tzinfo=UTC)


def _tenant(tz: str | None) -> SimpleNamespace:
    return SimpleNamespace(pk=2490, timezone=tz)


class TestTheSalonsDay:
    def test_after_midnight_in_the_salon_it_is_already_tomorrow(self) -> None:
        assert AFTER_MOSCOW_MIDNIGHT.date() == date(2027, 3, 10)  # день сервера
        assert salon_today(_tenant("Europe/Moscow"), now=AFTER_MOSCOW_MIDNIGHT) == date(2027, 3, 11)

    def test_the_day_is_the_salons_not_moscows(self) -> None:
        ural = salon_today(_tenant("Asia/Yekaterinburg"), now=AFTER_URAL_MIDNIGHT)
        moscow = salon_today(_tenant("Europe/Moscow"), now=AFTER_URAL_MIDNIGHT)
        assert (ural, moscow) == (date(2027, 3, 11), date(2027, 3, 10))

    @pytest.mark.parametrize("tenant", [None, _tenant(""), _tenant(None), _tenant("Not/AZone")])
    def test_a_salon_without_a_usable_zone_lives_by_the_fallback(self, tenant) -> None:
        assert salon_today(tenant, now=AFTER_MOSCOW_MIDNIGHT) == date(2027, 3, 11)
        assert salon_today(tenant, now=AFTER_URAL_MIDNIGHT) == date(2027, 3, 10)

    def test_without_a_moment_it_reads_the_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("django.utils.timezone.now", lambda: AFTER_URAL_MIDNIGHT)
        assert salon_today(_tenant("Asia/Yekaterinburg")) == date(2027, 3, 11)

    @pytest.mark.parametrize("zone", ["Europe/Moscow", "Asia/Yekaterinburg", "", "Not/AZone"])
    def test_the_booking_paths_helper_is_the_same_rule(self, zone: str) -> None:
        for moment in (AFTER_MOSCOW_MIDNIGHT, AFTER_URAL_MIDNIGHT):
            assert local_today(_tenant(zone), now=moment) == salon_today(_tenant(zone), now=moment)
