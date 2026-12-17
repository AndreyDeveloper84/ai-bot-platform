"""Время визита в напоминаниях — по часам салона, а не проекта.

Проект живёт в UTC, и ``timezone.localtime(visit_at)`` без пояса печатал
время на три часа раньше московского: клиенту с визитом в 12:00 приходило «в
09:00». Пояс здесь нарочно не московский: запасной пояс помощника — Москва, и
московский салон прошёл бы проверку, даже если пояс салона не читается.
"""

from __future__ import annotations

import datetime as dt

import pytest

from apps.booking.models import BookingReminder
from apps.bookings.callbacks import _reschedule_reason
from apps.bookings.escalation import _format_escalation_text
from apps.bookings.tasks import _format_day_before_text, _format_two_hours_text
from apps.identity.models import BotUser
from apps.tenancy.models import Tenant

pytestmark = pytest.mark.django_db

#: 21:30 UTC 27.05 — это 02:30 28.05 в Екатеринбурге: сдвигается и дата.
VISIT = dt.datetime(2026, 5, 27, 21, 30, tzinfo=dt.timezone.utc)


@pytest.fixture
def reminder() -> BookingReminder:
    tenant = Tenant.objects.create(slug="t-zone", name="Zone", timezone="Asia/Yekaterinburg")
    bot_user = BotUser.all_tenants.create(
        tenant=tenant, channel="max", channel_user_id="55", chat_id="chat-55"
    )
    return BookingReminder.all_tenants.create(
        tenant=tenant,
        bot_user=bot_user,
        yclients_record_id="1001",
        chat_id="chat-55",
        kind=BookingReminder.Kind.DAY_BEFORE,
        status=BookingReminder.Status.PENDING,
        visit_at=VISIT,
        scheduled_at=VISIT - dt.timedelta(hours=24),
        master_name="Лера",
        service_name="Стрижка",
    )


def test_the_client_reads_the_salons_time(reminder) -> None:
    assert "28.05 в 02:30" in _format_day_before_text(reminder)
    assert "в 02:30" in _format_two_hours_text(reminder)


def test_the_staff_read_the_salons_time(reminder) -> None:
    assert "Визит: 28.05 в 02:30" in _format_escalation_text(reminder)
    assert "визит 28.05 02:30" in _reschedule_reason(reminder)
