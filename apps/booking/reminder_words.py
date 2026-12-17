"""Правдивы ли слова напоминания, если отправить его сейчас (GH #1148).

Тексты напоминаний привязаны к моменту: «напоминаю о записи завтра», «через 2
часа жду тебя». Отправка же может опоздать — визит перенесли ближе, или строку
придержали, пока человеком занимался оператор (DRF-2342). Правило одно на двух
читателей: потребитель переноса решает, оставить ли строку с прошедшим сроком,
отправщик — можно ли её отправить.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING

from django.utils import timezone

from apps.booking.models import BookingReminder
from apps.tenancy.timezones import salon_zone

if TYPE_CHECKING:
    from apps.tenancy.models import Tenant


def reminder_still_true(
    *, kind: str, visit_at: dt.datetime, tenant: Tenant, now: dt.datetime
) -> bool:
    """``False`` — визит уже начался, либо «завтра» — это не завтра.

    «Завтра» — по календарю салона: проект живёт в UTC, и с полуночи до трёх
    по Москве его дата отстаёт на день.

    «Через 2 часа» проверяется только на то, что визит впереди. Точное время в
    тексте названо, а если запись передвинули ближе двух часов, это
    единственное сообщение, которое человек о ней получит.
    """
    if visit_at <= now:
        return False
    if kind != BookingReminder.Kind.DAY_BEFORE:
        return True
    zone = salon_zone(tenant)
    tomorrow = timezone.localdate(now, zone) + dt.timedelta(days=1)
    return timezone.localdate(visit_at, zone) == tomorrow
