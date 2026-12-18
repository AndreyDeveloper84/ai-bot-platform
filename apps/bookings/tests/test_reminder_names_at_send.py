"""A reminder names the master and the service even when its row does not.

### The defect

A reminder row keeps the two names only when its writer knew them. The dialog
snapshots them; a booking event carries ids and nothing else. So a booking
made outside the dialog — Mini App, mobile app, admin console — and a prepaid
dialog booking, whose reminders ``booking.confirmed`` creates, had a nameless
row. The client read «— к мастеру —», the manager «Услуга: — / Мастер: —»,
and the operator handed a «Перенести» press — «услуга , мастер ».

### Pinned here

The missing name is read from the catalogue mirror when the row is PRINTED
(:func:`apps.booking.reminder_names.reminder_names`):

* an event-made row is named in the client's two texts, in the manager's
  alarm and in the operator's reschedule task — through the real sender, the
  real escalation task and the real button press too;
* the event still stores ids only: printing a row does not write to it;
* a row that existed before this change, a master the catalogue learned
  about after the booking, and mirror ids that arrived late are named all
  the same;
* the row's own snapshot wins and costs no query; a row with one name has
  only the other looked up; a dash the dialog stored is not a name;
* what nobody knows stays a dash, and a name the row has is never lost —
  not for a missing mirror row, not for a legacy YClients row, not when the
  lookup itself fails: the reminder still goes out and the person is still
  handed to the operator (on Postgres — with a real failed statement);
* another salon's catalogue and another salon's mirror row are never read.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone
from freezegun import freeze_time

from apps.booking import reminder_names as reminder_names_module
from apps.booking.models import BookingReminder, RemoteBookingProxy
from apps.booking.reminder_names import reminder_names
from apps.bookings.callbacks import (
    REPLY_RESCHEDULE,
    BookingReminderCallbackSkill,
    _reschedule_reason,
)
from apps.bookings.escalation import _format_escalation_text, escalate_stale_reminders
from apps.bookings.tasks import (
    _format_day_before_text,
    _format_two_hours_text,
    send_due_reminders,
)
from apps.catalog.models import CatalogMaster, CatalogService
from apps.conversations.models import Conversation
from apps.eventbus.consumers.booking import handle_booking_confirmed, handle_booking_created
from apps.eventbus.ingest_envelope import IngestEnvelope
from apps.handoff.models import AdminTask
from apps.identity.models import BotUser
from apps.skills.base import SkillContext, SkillResult
from apps.tenancy.context import tenant_scope
from apps.tenancy.models import Tenant

pytestmark = pytest.mark.django_db

Kind = BookingReminder.Kind
Status = BookingReminder.Status

TENANT_ID = "6f2d8b01-4c3e-4a79-8b1d-2e3f4a5b6c7d"
AYLA_USER_ID = "1b2c3d4e-5f60-4b7c-9d8e-0f1a2b3c4d5e"
APPOINTMENT_ID = uuid.UUID("8e4f0c2b-3d5a-4e6f-9a7b-1c2d3e4f5a6b")
SPECIALIST_ID = uuid.UUID("7c2d8e1f-0a5c-4c3a-9e1b-4d52f8eb3a17")
SERVICE_ID = uuid.UUID("3d5f7e1c-8a2d-4e6f-b9c0-1d2e3f4a5b6c")

MASTER = "Тихонова Ольга"
SERVICE = "Маникюр с покрытием"

#: 20.05.2026, 13:00 в Москве.
NOW = dt.datetime(2026, 5, 20, 10, 0, tzinfo=dt.timezone.utc)
#: Завтра в 12:00 мск: напоминанию «за сутки» пора.
VISIT = dt.datetime(2026, 5, 21, 9, 0, tzinfo=dt.timezone.utc)
#: Сегодня в 14:30 мск: пора напоминанию «за два часа» и тревоге менеджеру
#: (она уходит, когда до визита меньше двенадцати часов).
VISIT_SOON = dt.datetime(2026, 5, 20, 11, 30, tzinfo=dt.timezone.utc)
#: Через неделю в 12:00 мск: событие заводит оба напоминания — оба срока впереди.
VISIT_NEXT_WEEK = dt.datetime(2026, 5, 27, 9, 0, tzinfo=dt.timezone.utc)

LOOKUP_FAILED = "booking.reminder_names.lookup_failed"


@pytest.fixture(autouse=True)
def _clock():
    with freeze_time(NOW):
        yield


@pytest.fixture
def tenant() -> Tenant:
    return Tenant.objects.create(
        id=TENANT_ID, slug="t-names", name="Names tenant", manager_chat_id="mgr-names"
    )


@pytest.fixture
def other_tenant() -> Tenant:
    return Tenant.objects.create(slug="t-names-other", name="Other salon")


@pytest.fixture
def bot_user(tenant: Tenant) -> BotUser:
    return BotUser.all_tenants.create(
        tenant=tenant,
        channel="max",
        channel_user_id="7001",
        chat_id="chat-7001",
        client_name="Анна",
        ayla_user_id=AYLA_USER_ID,
    )


def _master(tenant: Tenant, *, name: str = MASTER) -> CatalogMaster:
    return CatalogMaster.all_tenants.create(
        tenant=tenant,
        external_id=1,
        external_updated_at=timezone.now(),
        name=name,
        catalog_specialist_id=SPECIALIST_ID,
    )


def _service(tenant: Tenant, *, name: str = SERVICE) -> CatalogService:
    return CatalogService.all_tenants.create(
        tenant=tenant,
        external_id=1,
        external_updated_at=timezone.now(),
        slug="manicure",
        name=name,
        duration_min=60,
        is_active=True,
        ayla_service_id=SERVICE_ID,
    )


def _mirror(
    tenant: Tenant,
    bot_user: BotUser | None,
    *,
    visit_at: dt.datetime = VISIT,
    specialist_id: uuid.UUID | None = SPECIALIST_ID,
    service_id: uuid.UUID | None = SERVICE_ID,
) -> RemoteBookingProxy:
    return RemoteBookingProxy.all_tenants.create(
        appointment_id=APPOINTMENT_ID,
        tenant=tenant,
        bot_user=bot_user,
        start_at=visit_at,
        end_at=visit_at + dt.timedelta(hours=1),
        status=RemoteBookingProxy.Status.CONFIRMED,
        specialist_id=specialist_id,
        service_id=service_id,
    )


def _reminder(
    tenant: Tenant,
    bot_user: BotUser,
    *,
    kind: str = Kind.DAY_BEFORE,
    status: str = Status.PENDING,
    visit_at: dt.datetime = VISIT,
    master_name: str = "",
    service_name: str = "",
    **identity: Any,
) -> BookingReminder:
    """A reminder as a booking event leaves it: the appointment id, no names."""
    identity = identity or {"ayla_appointment_id": APPOINTMENT_ID, "yclients_record_id": None}
    return BookingReminder.all_tenants.create(
        tenant=tenant,
        bot_user=bot_user,
        chat_id=bot_user.chat_id,
        kind=kind,
        status=status,
        visit_at=visit_at,
        scheduled_at=NOW - dt.timedelta(minutes=5),
        master_name=master_name,
        service_name=service_name,
        **identity,
    )


def _lookup_is_down():
    return patch.object(
        reminder_names_module,
        "resolve_visit_names",
        side_effect=RuntimeError("the catalogue is down"),
    )


def _lookup_failures(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if LOOKUP_FAILED in record.getMessage()]


# ─── what the person reads ─────────────────────────────────────────────────


def test_an_event_made_reminder_is_named_in_every_text(tenant, bot_user) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user)

    assert reminder_names(row) == (MASTER, SERVICE)
    for text in (_format_day_before_text(row), _format_two_hours_text(row)):
        assert f"{SERVICE} к мастеру {MASTER}\n" in text
        # The dash a formatter prints for a name nobody knows, on either side.
        assert "— к мастеру" not in text
        assert "к мастеру —" not in text
    alarm = _format_escalation_text(row)
    assert f"Услуга: {SERVICE}\n" in alarm
    assert f"Мастер: {MASTER}\n" in alarm


def test_the_names_are_read_not_stored(tenant, bot_user) -> None:
    """Printing a row must not write to it: an event stores ids only."""
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user)

    assert f"{SERVICE} к мастеру {MASTER}\n" in _format_day_before_text(row)

    assert (row.master_name, row.service_name) == ("", "")
    row.refresh_from_db()
    assert (row.master_name, row.service_name) == ("", "")


def test_a_master_the_catalogue_learned_later_is_named(tenant, bot_user, caplog) -> None:
    """The row was made before the catalogue mirror had the master (it pulls
    every 15 minutes) — or before this change. Either way it is named when it
    goes out."""
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user)
    with caplog.at_level(logging.ERROR, logger=reminder_names_module.__name__):
        assert reminder_names(row) == ("", "")
    # empty-assert-ok: the twin test_a_failed_lookup_costs_the_missing_name_only reads three here
    assert _lookup_failures(caplog) == []

    _master(tenant)
    _service(tenant)

    assert reminder_names(row) == (MASTER, SERVICE)


def test_ids_the_mirror_learned_later_name_the_row(tenant, bot_user, caplog) -> None:
    """A dialog booking's mirror row is written before ``booking.created``
    brings its ``specialist_id`` / ``service_id``."""
    mirror = _mirror(tenant, bot_user, specialist_id=None, service_id=None)
    _master(tenant)
    _service(tenant)
    row = _reminder(tenant, bot_user)
    with caplog.at_level(logging.ERROR, logger=reminder_names_module.__name__):
        assert reminder_names(row) == ("", "")
    # empty-assert-ok: the twin test_a_failed_lookup_costs_the_missing_name_only reads three here
    assert _lookup_failures(caplog) == []
    assert "— к мастеру —\n" in _format_day_before_text(row)

    mirror.specialist_id = SPECIALIST_ID
    mirror.service_id = SERVICE_ID
    mirror.save(update_fields=["specialist_id", "service_id"])

    assert reminder_names(row) == (MASTER, SERVICE)


# ─── the row's own snapshot ────────────────────────────────────────────────


def test_a_row_with_both_names_costs_no_query(tenant, bot_user, django_assert_num_queries) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user, master_name="Оля", service_name="Маникюр")

    with django_assert_num_queries(0):
        assert reminder_names(row) == ("Оля", "Маникюр")
        assert "Маникюр к мастеру Оля\n" in _format_day_before_text(row)


@pytest.mark.parametrize(
    ("stored", "expected", "looked_up"),
    [
        pytest.param(
            ("Оля", ""),
            ("Оля", SERVICE),
            {"specialist_id": None, "service_id": SERVICE_ID},
            id="master-stored",
        ),
        pytest.param(
            ("", "Маникюр"),
            (MASTER, "Маникюр"),
            {"specialist_id": SPECIALIST_ID, "service_id": None},
            id="service-stored",
        ),
        pytest.param(
            ("  ", "Маникюр"),
            (MASTER, "Маникюр"),
            {"specialist_id": SPECIALIST_ID, "service_id": None},
            id="whitespace-is-not-a-name",
        ),
        pytest.param(
            (" Оля ", ""),
            ("Оля", SERVICE),
            {"specialist_id": None, "service_id": SERVICE_ID},
            id="padding-is-not-printed",
        ),
    ],
)
def test_only_the_missing_name_is_looked_up(
    tenant,
    bot_user,
    stored: tuple[str, str],
    expected: tuple[str, str],
    looked_up: dict[str, uuid.UUID | None],
) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user, master_name=stored[0], service_name=stored[1])

    with patch.object(
        reminder_names_module,
        "resolve_visit_names",
        wraps=reminder_names_module.resolve_visit_names,
    ) as lookup:
        assert reminder_names(row) == expected

    lookup.assert_called_once_with(tenant=tenant, **looked_up)


def test_a_dash_the_dialog_stored_is_not_a_name(tenant, bot_user) -> None:
    """The dialog creates ``BookingRequest`` with ``master_name or "—"``, and a
    dialog reschedule copies that into the reminders it re-creates."""
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user, master_name="—", service_name="—")

    assert reminder_names(row) == (MASTER, SERVICE)
    assert f"{SERVICE} к мастеру {MASTER}\n" in _format_two_hours_text(row)


def test_a_dialog_row_keyed_by_the_legacy_column_is_named(tenant, bot_user) -> None:
    """Rows older than DRF-2586 hold the appointment UUID as a string in
    ``yclients_record_id`` (DRF-1144)."""
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(
        tenant, bot_user, ayla_appointment_id=None, yclients_record_id=str(APPOINTMENT_ID)
    )

    assert reminder_names(row) == (MASTER, SERVICE)


# ─── a name the row has is never lost ──────────────────────────────────────


def test_a_legacy_yclients_row_asks_nobody(tenant, bot_user, django_assert_num_queries) -> None:
    """An integer record id is not an Ayla appointment: there is no mirror row
    to ask, and the row is printed as it always was."""
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(
        tenant, bot_user, master_name="Оля", ayla_appointment_id=None, yclients_record_id="1001"
    )

    with django_assert_num_queries(0):
        assert reminder_names(row) == ("Оля", "")
        assert "— к мастеру Оля\n" in _format_day_before_text(row)


def test_a_stored_name_outlives_a_missing_mirror_row(tenant, bot_user, caplog) -> None:
    _master(tenant)
    _service(tenant)
    row = _reminder(tenant, bot_user, service_name="Маникюр")

    with caplog.at_level(logging.ERROR, logger=reminder_names_module.__name__):
        assert reminder_names(row) == ("", "Маникюр")
    # empty-assert-ok: the twin test_a_failed_lookup_costs_the_missing_name_only reads three here
    assert _lookup_failures(caplog) == []
    assert "Маникюр к мастеру —\n" in _format_two_hours_text(row)

    # The same row is named in full once its mirror row is there.
    _mirror(tenant, bot_user)
    assert reminder_names(row) == (MASTER, "Маникюр")


def test_a_failed_lookup_costs_the_missing_name_only(tenant, bot_user, caplog) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user, master_name="Оля")
    assert reminder_names(row) == ("Оля", SERVICE)

    with (
        _lookup_is_down(),
        caplog.at_level(logging.ERROR, logger=reminder_names_module.__name__),
    ):
        assert reminder_names(row) == ("Оля", "")
        text = _format_day_before_text(row)
        alarm = _format_escalation_text(row)

    assert "— к мастеру Оля\n" in text
    assert "Услуга: —\n" in alarm
    assert "Мастер: Оля\n" in alarm
    # ERROR, with the traceback: a WARNING never becomes a Sentry event, and a
    # lookup broken for every row would bring the dashes back unnoticed.
    failures = _lookup_failures(caplog)
    assert len(failures) == 3
    assert {record.levelno for record in failures} == {logging.ERROR}
    assert all(record.exc_info for record in failures)
    assert f"reminder={row.pk} tenant_id={tenant.pk} appointment_id={APPOINTMENT_ID}" in (
        failures[0].getMessage()
    )


# ─── nobody knows ──────────────────────────────────────────────────────────


def test_what_the_catalogue_does_not_know_stays_a_dash(tenant, bot_user, caplog) -> None:
    _service(tenant)  # the master has not been mirrored
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user)

    with caplog.at_level(logging.ERROR, logger=reminder_names_module.__name__):
        assert reminder_names(row) == ("", SERVICE)
        assert f"{SERVICE} к мастеру —\n" in _format_day_before_text(row)
        alarm = _format_escalation_text(row)
    assert f"Услуга: {SERVICE}\n" in alarm
    assert "Мастер: —\n" in alarm
    # empty-assert-ok: the twin test_a_failed_lookup_costs_the_missing_name_only reads three here
    assert _lookup_failures(caplog) == []


# ─── another salon ─────────────────────────────────────────────────────────


def test_another_salons_catalogue_is_never_read(tenant, other_tenant, bot_user, caplog) -> None:
    """The same ids under another tenant are another salon's rows."""
    _master(other_tenant, name="Чужой мастер")
    _service(other_tenant, name="Чужая услуга")
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user)

    with caplog.at_level(logging.ERROR, logger=reminder_names_module.__name__):
        assert reminder_names(row) == ("", "")
    # empty-assert-ok: the twin test_a_failed_lookup_costs_the_missing_name_only reads three here
    assert _lookup_failures(caplog) == []

    # With both catalogues in place the row's own salon is the one read.
    _master(tenant)
    _service(tenant)
    assert reminder_names(row) == (MASTER, SERVICE)


def test_another_salons_mirror_row_is_never_read(tenant, other_tenant, bot_user, caplog) -> None:
    """The appointment's only mirror row belongs to another tenant: it reads as
    absent — the rule the send-time state check keeps (``apps.bookings.recheck``)."""
    _master(tenant)
    _service(tenant)
    mirror = _mirror(other_tenant, None)
    row = _reminder(tenant, bot_user)

    with caplog.at_level(logging.ERROR, logger=reminder_names_module.__name__):
        assert reminder_names(row) == ("", "")
    # empty-assert-ok: the twin test_a_failed_lookup_costs_the_missing_name_only reads three here
    assert _lookup_failures(caplog) == []

    # The very same ids name the row once the mirror row is this salon's.
    RemoteBookingProxy.all_tenants.filter(pk=mirror.pk).update(tenant=tenant)
    assert reminder_names(row) == (MASTER, SERVICE)


# ─── through the real tasks ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "visit_at", "sent_status"),
    [
        pytest.param(Kind.DAY_BEFORE, VISIT, Status.SENT_NO_REPLY, id="day-before"),
        pytest.param(Kind.TWO_HOURS, VISIT_SOON, Status.SENT, id="two-hours"),
    ],
)
def test_the_sender_sends_the_names(tenant, bot_user, kind, visit_at, sent_status) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user, visit_at=visit_at)
    row = _reminder(tenant, bot_user, kind=kind, visit_at=visit_at)

    with patch("apps.bookings.tasks.send_message") as send:
        result = send_due_reminders()

    assert result["sent"] == 1
    assert send.call_count == 1
    assert f"{SERVICE} к мастеру {MASTER}\n" in send.call_args.kwargs["text"]
    row.refresh_from_db()
    assert row.status == sent_status


def test_the_manager_alarm_carries_the_names(tenant, bot_user) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user, visit_at=VISIT_SOON)
    row = _reminder(tenant, bot_user, status=Status.SENT_NO_REPLY, visit_at=VISIT_SOON)

    with patch("apps.channels.max.outbound.send_message") as send:
        result = escalate_stale_reminders()

    assert result["escalated"] == 1
    assert send.call_count == 1
    text = send.call_args.kwargs["text"]
    assert f"Услуга: {SERVICE}\n" in text
    assert f"Мастер: {MASTER}\n" in text
    row.refresh_from_db()
    assert row.status == Status.ESCALATED


def test_the_reminder_goes_out_when_the_lookup_fails(tenant, bot_user) -> None:
    """Both tasks build the text after they have claimed the row and outside
    their ``try``: an exception there would lose the reminder and stop the
    batch. A failed lookup costs the names and nothing else."""
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user)

    with _lookup_is_down() as lookup, patch("apps.bookings.tasks.send_message") as send:
        result = send_due_reminders()

    # The names were asked for — or the dashes below would prove nothing.
    lookup.assert_called_once()
    assert result["sent"] == 1
    assert send.call_count == 1
    assert "— к мастеру —\n" in send.call_args.kwargs["text"]
    row.refresh_from_db()
    assert row.status == Status.SENT_NO_REPLY


def test_the_alarm_goes_out_when_the_lookup_fails(tenant, bot_user) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user, visit_at=VISIT_SOON)
    row = _reminder(tenant, bot_user, status=Status.SENT_NO_REPLY, visit_at=VISIT_SOON)

    with _lookup_is_down() as lookup, patch("apps.channels.max.outbound.send_message") as send:
        result = escalate_stale_reminders()

    lookup.assert_called_once()
    assert result["escalated"] == 1
    assert send.call_count == 1
    assert "Услуга: —\nМастер: —\n" in send.call_args.kwargs["text"]
    row.refresh_from_db()
    assert row.status == Status.ESCALATED


# ─── the operator's line ───────────────────────────────────────────────────


def _press_reschedule(tenant: Tenant, bot_user: BotUser, row: BookingReminder) -> SkillResult:
    """«Перенести» under the reminder, as the channel delivers it."""
    conversation = Conversation.all_tenants.create(tenant=tenant, bot_user=bot_user)
    ctx = SkillContext(
        conversation=conversation,
        bot_user=bot_user,
        message_text=f"cb:rem:reschedule:{row.pk}",
        has_attachments=False,
    )
    with tenant_scope(tenant):
        return BookingReminderCallbackSkill().handle(ctx)


def _operator_task(row: BookingReminder) -> AdminTask:
    (task,) = AdminTask.all_tenants.filter(bot_user_id=row.bot_user_id)
    return task


def test_the_operator_reads_the_names(tenant, bot_user) -> None:
    """One line to rebook by. For an event-made row it read «услуга , мастер »."""
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user)
    assert f"услуга —, мастер — (напоминание {row.pk})" in _reschedule_reason(row)

    _master(tenant)
    _service(tenant)

    assert f"услуга {SERVICE}, мастер {MASTER} (напоминание {row.pk})" in _reschedule_reason(row)


def test_the_reschedule_task_carries_the_names(tenant, bot_user) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user, status=Status.SENT_NO_REPLY)

    result = _press_reschedule(tenant, bot_user, row)

    assert result.reply_text == REPLY_RESCHEDULE
    assert f"услуга {SERVICE}, мастер {MASTER} " in _operator_task(row).reason
    row.refresh_from_db()
    assert row.status == Status.RESCHEDULE_REQUESTED


def test_the_person_is_handed_over_when_the_lookup_fails(tenant, bot_user) -> None:
    _master(tenant)
    _service(tenant)
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user, status=Status.SENT_NO_REPLY)

    with _lookup_is_down():
        result = _press_reschedule(tenant, bot_user, row)

    assert result.reply_text == REPLY_RESCHEDULE
    assert "услуга —, мастер — " in _operator_task(row).reason
    row.refresh_from_db()
    assert row.status == Status.RESCHEDULE_REQUESTED


@pytest.mark.django_db(transaction=True)
def test_a_failed_statement_in_the_lookup_does_not_cost_the_handover(tenant, bot_user) -> None:
    """Why the operator's line is built BEFORE the handover's transaction opens.

    The lookup swallows its own failure. Swallowed inside ``atomic`` a failed
    statement leaves the Postgres transaction refusing every statement after
    it: no task, no status, and a turn that raises sends the person no reply
    at all — for the sake of a name. A patched ``RuntimeError`` cannot show
    that, only a statement the database itself refuses.
    """
    if connection.vendor != "postgresql":
        pytest.skip(
            "A failed statement poisons its transaction only on Postgres; "
            f"this backend is {connection.vendor!r}."
        )
    _mirror(tenant, bot_user)
    row = _reminder(tenant, bot_user, status=Status.SENT_NO_REPLY)

    def refused_by_the_database(**_: Any) -> tuple[str, str]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 / 0")
        raise AssertionError("the statement above must fail")

    with patch.object(reminder_names_module, "resolve_visit_names", refused_by_the_database):
        result = _press_reschedule(tenant, bot_user, row)

    assert result.reply_text == REPLY_RESCHEDULE
    assert "услуга —, мастер — " in _operator_task(row).reason
    row.refresh_from_db()
    assert row.status == Status.RESCHEDULE_REQUESTED


# ─── from the events that make such rows ───────────────────────────────────


@pytest.fixture
def _event_ingest(settings) -> None:
    settings.EVENT_INGEST_TENANT_VERIFY_FAIL_OPEN = True


def _envelope(event_name: str, data: dict[str, Any], *, event_id: str) -> IngestEnvelope:
    return IngestEnvelope(
        event_id=event_id,
        event_name=event_name,
        event_version=1,
        occurred_at=NOW,
        tenant_id=TENANT_ID,
        user_id=AYLA_USER_ID,
        actor="user",
        correlation_id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        causation_id=None,
        data=data,
    )


def _created(*, status: str) -> IngestEnvelope:
    return _envelope(
        "booking.created",
        {
            "appointment_id": str(APPOINTMENT_ID),
            "specialist_id": str(SPECIALIST_ID),
            "service_id": str(SERVICE_ID),
            "start_at": VISIT_NEXT_WEEK.isoformat(),
            "end_at": (VISIT_NEXT_WEEK + dt.timedelta(hours=1)).isoformat(),
            "status": status,
            "price_total": "1800.00",
            "source": "mobile_app",
        },
        event_id="01J9NAMESATSENDCREATED0001",  # pragma: allowlist secret
    )


def _confirmed() -> IngestEnvelope:
    return _envelope(
        "booking.confirmed",
        {"appointment_id": str(APPOINTMENT_ID)},
        event_id="01J9NAMESATSENDCONFIRMED02",  # pragma: allowlist secret
    )


def _event_made_rows() -> dict[str, BookingReminder]:
    rows = BookingReminder.all_tenants.filter(ayla_appointment_id=APPOINTMENT_ID).select_related(
        "tenant", "bot_user"
    )
    return {row.kind: row for row in rows}


@pytest.mark.usefixtures("_event_ingest")
def test_a_booking_from_the_mobile_app_is_reminded_by_name(tenant, bot_user) -> None:
    _master(tenant)
    _service(tenant)

    handle_booking_created(_created(status="confirmed"))

    rows = _event_made_rows()
    assert set(rows) == {Kind.DAY_BEFORE, Kind.TWO_HOURS}
    # The event stored what it carries — ids on the mirror, no names anywhere.
    assert {(row.master_name, row.service_name) for row in rows.values()} == {("", "")}
    assert f"{SERVICE} к мастеру {MASTER}\n" in _format_day_before_text(rows[Kind.DAY_BEFORE])
    assert f"{SERVICE} к мастеру {MASTER}\n" in _format_two_hours_text(rows[Kind.TWO_HOURS])


@pytest.mark.usefixtures("_event_ingest")
def test_a_prepaid_booking_confirmed_later_is_reminded_by_name(tenant, bot_user) -> None:
    """Reminders of a prepaid booking — one made in the dialog too — are
    created by ``booking.confirmed``, which carries the appointment id alone."""
    _master(tenant)
    _service(tenant)

    handle_booking_created(_created(status="pending_payment"))
    assert _event_made_rows() == {}

    handle_booking_confirmed(_confirmed())

    rows = _event_made_rows()
    assert set(rows) == {Kind.DAY_BEFORE, Kind.TWO_HOURS}
    assert {(row.master_name, row.service_name) for row in rows.values()} == {("", "")}
    assert f"{SERVICE} к мастеру {MASTER}\n" in _format_day_before_text(rows[Kind.DAY_BEFORE])
    assert f"Услуга: {SERVICE}\nМастер: {MASTER}\n" in _format_escalation_text(
        rows[Kind.DAY_BEFORE]
    )
