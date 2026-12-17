"""Напоминания после переноса визита по событию (GitHub #1148).

До правки ``_reschedule_reminders`` двигала только строки ``PENDING``. У
ушедшего напоминания оставались прежние статус и ``visit_at``: на новую дату
оно не приходило, эскалация писала менеджеру о старом времени, а отбор
сообщений после визита брал строку по старой дате.

Обработчиков переноса два — канонический ``appointment.rescheduled`` (работает
на пилоте) и прежний ``booking.rescheduled``. Правило у них одно, поэтому
сценарии идут через оба.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from freezegun import freeze_time

from apps.booking.models import BookingReminder, RemoteBookingProxy
from apps.bookings.callbacks import (
    REPLY_ALREADY_HANDLED,
    REPLY_CANCELLED,
    BookingReminderCallbackSkill,
)
from apps.bookings.escalation import _stale_rows
from apps.bookings.followups import _eligible_reminders
from apps.bookings.recheck import _recheck_booking_state
from apps.bookings.tasks import send_due_reminders
from apps.channels.max.outbound import MaxAPIError
from apps.conversations.models import Conversation
from apps.eventbus.consumers.booking import (
    handle_appointment_rescheduled_canonical,
    handle_booking_confirmed,
    handle_booking_rescheduled,
)
from apps.eventbus.ingest_envelope import IngestEnvelope
from apps.identity.models import BotUser
from apps.skills.base import SkillContext
from apps.tenancy.context import tenant_scope
from apps.tenancy.models import Tenant

pytestmark = pytest.mark.django_db

Kind = BookingReminder.Kind
Status = BookingReminder.Status

TENANT_ID = "5e1c7a90-3b2d-4f68-9a0c-1d2e3f4a5b6c"
AYLA_USER_ID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
APPOINTMENT_ID = UUID("7d3e9b1a-2c4f-4d5e-8f6a-0b1c2d3e4f5a")

#: 20.05.2026, 13:00 в Москве — «сейчас» всех сценариев, если не сказано иное.
NOW = dt.datetime(2026, 5, 20, 10, 0, tzinfo=dt.timezone.utc)
#: Прежнее время визита: завтра в 12:00 мск. T-24h ушло час назад.
OLD = dt.datetime(2026, 5, 21, 9, 0, tzinfo=dt.timezone.utc)
#: Новое время: через неделю — оба срока впереди.
FAR = dt.datetime(2026, 5, 28, 9, 0, tzinfo=dt.timezone.utc)

OFFSETS: dict[str, dt.timedelta] = {
    Kind.DAY_BEFORE: dt.timedelta(hours=24),
    Kind.TWO_HOURS: dt.timedelta(hours=2),
}


@pytest.fixture(autouse=True)
def _clock():
    with freeze_time(NOW):
        yield


@pytest.fixture(autouse=True)
def _pilot_allowlist(settings) -> None:
    settings.EVENT_INGEST_TENANT_VERIFY_FAIL_OPEN = False
    settings.EVENT_INGEST_ALLOWED_TENANTS = frozenset({TENANT_ID})
    settings.EVENT_INGEST_ALLOWED_EVENTS = frozenset(
        {"appointment.rescheduled", "booking.rescheduled", "booking.confirmed"}
    )


@pytest.fixture
def tenant(_pilot_allowlist) -> Tenant:
    return Tenant.objects.create(id=TENANT_ID, slug="t-gh1148", name="Reschedule tenant")


@pytest.fixture
def bot_user(tenant: Tenant) -> BotUser:
    return BotUser.all_tenants.create(
        tenant=tenant,
        channel="max",
        channel_user_id="1148",
        chat_id="chat-1148",
        ayla_user_id=AYLA_USER_ID,
    )


@pytest.fixture
def proxy(tenant: Tenant, bot_user: BotUser) -> RemoteBookingProxy:
    return RemoteBookingProxy.all_tenants.create(
        appointment_id=APPOINTMENT_ID,
        tenant=tenant,
        bot_user=bot_user,
        start_at=OLD,
        end_at=OLD + dt.timedelta(hours=1),
        status=RemoteBookingProxy.Status.CONFIRMED,
    )


class _Moves:
    """Переносы одной записи: каждый вызов — новое событие со следующей версией."""

    def __init__(self, contract: str) -> None:
        self.contract = contract
        self.n = 0

    def __call__(self, new_start: dt.datetime, *, by: str = "admin") -> None:
        self.n += 1
        if self.contract == "canonical":
            name, handler = "appointment.rescheduled", handle_appointment_rescheduled_canonical
            data: dict[str, Any] = {
                "version": self.n + 1,
                "previous_version": self.n,
                "revision_id": f"rev-{self.n}",
                "changed_fields": ["starts_at"],
                "actor": by,
                "starts_at": new_start.isoformat(),
            }
        else:
            name, handler = "booking.rescheduled", handle_booking_rescheduled
            data = {
                "old_start_at": OLD.isoformat(),
                "new_start_at": new_start.isoformat(),
                "rescheduled_by": by,
            }
        handler(_envelope(name, f"evt-{self.contract}-{self.n}", data))


def _envelope(name: str, event_id: str, data: dict[str, Any]) -> IngestEnvelope:
    return IngestEnvelope(
        event_id=event_id,
        event_name=name,
        event_version=1,
        occurred_at=NOW,
        tenant_id=TENANT_ID,
        user_id=AYLA_USER_ID,
        actor="user",
        correlation_id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        causation_id=None,
        data={"appointment_id": str(APPOINTMENT_ID), **data},
    )


@pytest.fixture(params=["canonical", "legacy"])
def move(request, proxy: RemoteBookingProxy) -> Callable[..., None]:
    return _Moves(request.param)


def _reminder(
    bot_user: BotUser,
    kind: str,
    status: str,
    *,
    visit_at: dt.datetime = OLD,
    dialog_column: bool = False,
    **extra: Any,
) -> BookingReminder:
    sent = status not in (Status.PENDING, Status.CANCELLED, Status.STALE_DROPPED)
    fields: dict[str, Any] = {
        "tenant": bot_user.tenant,
        "bot_user": bot_user,
        "ayla_appointment_id": None if dialog_column else APPOINTMENT_ID,
        "yclients_record_id": str(APPOINTMENT_ID) if dialog_column else None,
        "chat_id": bot_user.chat_id,
        "kind": kind,
        "status": status,
        "visit_at": visit_at,
        "scheduled_at": visit_at - OFFSETS[kind],
        "sent_at": NOW - dt.timedelta(hours=1) if sent else None,
        "master_name": "Лера",
        "service_name": "Стрижка",
        **extra,
    }
    return BookingReminder.all_tenants.create(**fields)


def _state(row: BookingReminder) -> tuple[str, dt.datetime, dt.datetime]:
    row.refresh_from_db()
    return (row.status, row.visit_at, row.scheduled_at)


def _all() -> list[BookingReminder]:
    return list(BookingReminder.all_tenants.order_by("kind", "pk"))


# ─── срок напоминания на новую дату ещё впереди ────────────────────────────


def test_sent_reminders_are_armed_for_the_new_date(move, bot_user) -> None:
    """Критерий задачи: ушедшие T-24h и T-2h снова PENDING, строк по-прежнему две."""
    day = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    two = _reminder(bot_user, Kind.TWO_HOURS, Status.SENT)

    move(FAR)

    assert _state(day) == (Status.PENDING, FAR, FAR - dt.timedelta(hours=24))
    assert _state(two) == (Status.PENDING, FAR, FAR - dt.timedelta(hours=2))
    assert len(_all()) == 2


@pytest.mark.parametrize(
    "status",
    [
        Status.CONFIRMED,
        Status.ESCALATED,
        Status.RESCHEDULE_REQUESTED,
        Status.FAILED,
        Status.MUTED,
        Status.STALE_DROPPED,
        Status.CANCELLED,
    ],
    ids=str,
)
def test_every_settled_status_is_armed_again(move, bot_user, status) -> None:
    row = _reminder(bot_user, Kind.DAY_BEFORE, status, replied_at=NOW)

    move(FAR)

    assert _state(row) == (Status.PENDING, FAR, FAR - dt.timedelta(hours=24))
    assert row.replied_at is None


def test_the_new_reminder_goes_out_once_and_names_the_new_time(move, bot_user) -> None:
    _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    move(FAR)

    with patch("apps.bookings.tasks.send_message") as send:
        with freeze_time(FAR - dt.timedelta(hours=24, minutes=1)):
            send_due_reminders()
        assert send.call_count == 0
        with freeze_time(FAR - dt.timedelta(hours=23, minutes=50)):
            send_due_reminders()
            send_due_reminders()

    assert send.call_count == 1
    assert "28.05 в 12:00" in send.call_args.kwargs["text"]


def test_a_reminder_that_never_existed_appears(move, bot_user) -> None:
    """Запись сделали меньше чем за сутки — T-24h не завели (#1146); визит отодвинули."""
    _reminder(bot_user, Kind.TWO_HOURS, Status.PENDING)

    move(FAR)

    rows = {r.kind: r for r in _all()}
    assert set(rows) == {Kind.DAY_BEFORE, Kind.TWO_HOURS}
    created = rows[Kind.DAY_BEFORE]
    assert _state(created) == (Status.PENDING, FAR, FAR - dt.timedelta(hours=24))
    # Имена — из соседней строки: иначе человек прочёл бы «— к мастеру —».
    assert (created.master_name, created.service_name) == ("Лера", "Стрижка")


def test_creating_the_missing_row_leaves_the_existing_one_addressed_as_it_was(
    move, bot_user, tenant
) -> None:
    """Запись завёл один аккаунт человека, а последним бота открывал другой."""
    two = _reminder(bot_user, Kind.TWO_HOURS, Status.PENDING)
    with freeze_time(NOW + dt.timedelta(minutes=1)):
        other = BotUser.all_tenants.create(
            tenant=tenant,
            channel="telegram",
            channel_user_id="1148-tg",
            chat_id="chat-tg",
            ayla_user_id=AYLA_USER_ID,
        )

    move(FAR)

    # И новая строка — туда же, куда прежняя: пара не расходится по аккаунтам.
    addressees = [(r.kind, r.bot_user_id, r.chat_id) for r in _all()]
    assert addressees == [
        (Kind.DAY_BEFORE, bot_user.pk, bot_user.chat_id),
        (Kind.TWO_HOURS, bot_user.pk, bot_user.chat_id),
    ]
    assert other.pk != bot_user.pk and two.pk


# ─── то же время визита: строку не трогаем ─────────────────────────────────


def test_a_second_event_about_the_same_time_does_not_remind_again(move, bot_user) -> None:
    """Напоминание о новом времени ушло; повтор события его не воскрешает и не гасит."""
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    move(FAR)
    with freeze_time(FAR - dt.timedelta(hours=20)):
        with patch("apps.bookings.tasks.send_message"):
            send_due_reminders()
        row.refresh_from_db()
        assert row.status == Status.SENT_NO_REPLY

        move(FAR)

    assert _state(row) == (Status.SENT_NO_REPLY, FAR, FAR - dt.timedelta(hours=24))


def test_an_event_that_did_not_move_the_visit_changes_nothing(move, bot_user) -> None:
    """Сменили мастера, время прислано прежнее: человек уже подтвердил — так и остаётся."""
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.CONFIRMED, replied_at=NOW)

    move(OLD)

    assert _state(row) == (Status.CONFIRMED, OLD, OLD - dt.timedelta(hours=24))
    assert row.replied_at == NOW


def test_an_armed_reminder_waiting_for_its_tick_survives_a_second_event(move, bot_user) -> None:
    """Срок настал, тик ещё не был, а событие о том же времени пришло снова."""
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    move(FAR)

    with freeze_time(FAR - dt.timedelta(hours=23, minutes=55)):
        move(FAR)

    assert _state(row) == (Status.PENDING, FAR, FAR - dt.timedelta(hours=24))


# ─── срок напоминания уже прошёл, визит впереди ────────────────────────────


@pytest.mark.parametrize(
    "status", [Status.SENT_NO_REPLY, Status.CONFIRMED, Status.RESCHEDULE_REQUESTED], ids=str
)
def test_moved_closer_the_question_about_the_old_time_is_closed(move, bot_user, status) -> None:
    """Вопрос и ответ были о старом времени — к новому они не относятся."""
    closer = NOW + dt.timedelta(hours=20)
    day = _reminder(bot_user, Kind.DAY_BEFORE, status)
    two = _reminder(bot_user, Kind.TWO_HOURS, Status.PENDING)

    move(closer)

    assert _state(day) == (Status.STALE_DROPPED, closer, closer - dt.timedelta(hours=24))
    assert _state(two) == (Status.PENDING, closer, closer - dt.timedelta(hours=2))


def test_moved_to_tomorrow_an_unsent_day_before_still_goes_out(move, bot_user) -> None:
    """Бот о переносе не пишет: «запись завтра» — единственное, что человек узнает."""
    tomorrow = NOW + dt.timedelta(hours=20)
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.PENDING, visit_at=FAR)

    move(tomorrow)

    assert _state(row) == (Status.PENDING, tomorrow, tomorrow - dt.timedelta(hours=24))


def test_a_client_who_moved_the_visit_is_not_told_about_it(move, bot_user) -> None:
    """Перенёс сам в Mini App — «запись завтра» через четверть часа ему ни к чему."""
    tomorrow = NOW + dt.timedelta(hours=20)
    day = _reminder(bot_user, Kind.DAY_BEFORE, Status.PENDING, visit_at=FAR)
    two = _reminder(bot_user, Kind.TWO_HOURS, Status.PENDING, visit_at=FAR)

    move(tomorrow, by="user")

    assert _state(day)[:2] == (Status.STALE_DROPPED, tomorrow)
    assert _state(two) == (Status.PENDING, tomorrow, tomorrow - dt.timedelta(hours=2))


def test_moved_to_today_the_day_before_is_not_sent(move, bot_user) -> None:
    """«Напоминаю о записи завтра» о сегодняшнем визите — неправда."""
    today = NOW + dt.timedelta(hours=5)
    day = _reminder(bot_user, Kind.DAY_BEFORE, Status.PENDING, visit_at=FAR)
    two = _reminder(bot_user, Kind.TWO_HOURS, Status.PENDING, visit_at=FAR)

    move(today)

    assert _state(day)[:2] == (Status.STALE_DROPPED, today)
    assert _state(two) == (Status.PENDING, today, today - dt.timedelta(hours=2))


def test_moved_away_and_back_does_not_repeat_the_reminder(move, bot_user) -> None:
    """Ошибочный перенос и возврат: человек уже подтвердил, второй раз не спрашиваем."""
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.CONFIRMED)

    move(FAR)
    move(OLD)

    assert _state(row)[:2] == (Status.STALE_DROPPED, OLD)
    with patch("apps.bookings.tasks.send_message") as send:
        send_due_reminders()
    assert send.call_count == 0


def test_moved_into_the_past_nothing_is_left_to_send(move, bot_user) -> None:
    past = NOW - dt.timedelta(hours=3)
    day = _reminder(bot_user, Kind.DAY_BEFORE, Status.PENDING, visit_at=FAR)
    two = _reminder(bot_user, Kind.TWO_HOURS, Status.PENDING, visit_at=FAR)

    move(past)

    assert [_state(r)[:2] for r in (day, two)] == [(Status.STALE_DROPPED, past)] * 2


# ─── соседи, читающие visit_at ─────────────────────────────────────────────


def test_the_manager_is_not_alarmed_about_the_old_time(move, bot_user) -> None:
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    at_old_window = OLD - dt.timedelta(hours=6)
    assert list(_stale_rows(at_old_window)) == [row]

    move(FAR)

    assert list(_stale_rows(at_old_window)) == []


@pytest.mark.parametrize("new_start", [FAR, NOW + dt.timedelta(hours=5)], ids=["later", "sooner"])
def test_the_after_visit_message_follows_the_visit(move, bot_user, new_start) -> None:
    """Отбор «после визита» идёт по ``visit_at`` строки, в том числе ушедшей."""
    _reminder(bot_user, Kind.DAY_BEFORE, Status.CONFIRMED)
    day_of_old = (OLD - dt.timedelta(hours=12), OLD + dt.timedelta(hours=12))
    assert len(_eligible_reminders(*day_of_old)) == 1

    move(new_start)

    assert _eligible_reminders(OLD, OLD + dt.timedelta(hours=12)) == []
    assert len(_eligible_reminders(new_start, new_start + dt.timedelta(minutes=1))) >= 1


# ─── кого не воскрешаем и кого не трогаем ──────────────────────────────────


def test_a_cancelled_visit_is_not_revived(move, bot_user, proxy) -> None:
    proxy.status = RemoteBookingProxy.Status.CANCELLED
    proxy.save(update_fields=["status"])
    _reminder(bot_user, Kind.DAY_BEFORE, Status.CANCELLED)

    move(FAR)

    assert [r.status for r in _all()] == [Status.CANCELLED]


def test_an_unpaid_visit_gets_its_reminders_only_once_confirmed(bot_user, proxy) -> None:
    proxy.status = RemoteBookingProxy.Status.PENDING_PAYMENT
    proxy.save(update_fields=["status"])

    _Moves("canonical")(FAR)
    assert _all() == []
    handle_booking_confirmed(_envelope("booking.confirmed", "evt-confirmed", {}))

    assert [(r.status, r.visit_at) for r in _all()] == [(Status.PENDING, FAR)] * 2


@pytest.mark.parametrize(
    "status", [Status.SENT_NO_REPLY, Status.PENDING], ids=["both-sent", "both-pending"]
)
def test_an_old_pair_of_rows_gives_one_reminder(move, bot_user, status) -> None:
    """До DRF-2586 у записи могли быть две строки одного вида, по одной в колонке."""
    dialog = _reminder(bot_user, Kind.DAY_BEFORE, status, dialog_column=True)
    event = _reminder(bot_user, Kind.DAY_BEFORE, status)

    move(FAR)

    assert _state(dialog)[:2] == (Status.PENDING, FAR)
    assert _state(event)[:2] == (Status.STALE_DROPPED, FAR)


def test_another_salons_row_with_the_same_id_is_untouched(move, bot_user) -> None:
    other = Tenant.objects.create(slug="t-gh1148-other", name="Other")
    stranger = BotUser.all_tenants.create(
        tenant=other, channel="max", channel_user_id="77", chat_id="chat-77"
    )
    mine = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    theirs = _reminder(stranger, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)

    move(FAR)

    assert _state(mine)[:2] == (Status.PENDING, FAR)
    assert _state(theirs) == (Status.SENT_NO_REPLY, OLD, OLD - dt.timedelta(hours=24))


# ─── кнопки под сообщением о старом времени ────────────────────────────────


def _tap(bot_user: BotUser, row: BookingReminder, action: str) -> str:
    conversation, _ = Conversation.all_tenants.get_or_create(
        tenant=bot_user.tenant, bot_user=bot_user
    )
    with tenant_scope(bot_user.tenant):
        result = BookingReminderCallbackSkill().handle(
            SkillContext(
                bot_user=bot_user,
                conversation=conversation,
                message_text=f"cb:rem:{action}:{row.pk}",
                has_attachments=False,
            )
        )
    return result.reply_text


@pytest.mark.parametrize("new_start", [FAR, NOW + dt.timedelta(hours=20)], ids=["later", "sooner"])
def test_cancel_under_the_old_message_still_cancels(move, bot_user, new_start) -> None:
    """«Уже обработана» при живой записи человек прочёл бы как «отменена»."""
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    move(new_start)

    with patch("apps.booking.services.records.cancel_booking", return_value="ok") as cancel:
        first = _tap(bot_user, row, "cancel")
        second = _tap(bot_user, row, "cancel")

    assert cancel.call_count == 1
    assert (first, second) == (REPLY_CANCELLED, REPLY_ALREADY_HANDLED)
    assert _state(row)[0] == Status.CANCELLED


def test_confirm_under_the_old_message_does_not_confirm_the_new_time(move, bot_user) -> None:
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    move(FAR)

    assert _tap(bot_user, row, "confirm") == REPLY_ALREADY_HANDLED
    assert _state(row)[0] == Status.PENDING


def test_cancel_under_a_message_about_a_dead_visit_says_so(move, bot_user, proxy) -> None:
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.SENT_NO_REPLY)
    move(FAR)
    RemoteBookingProxy.all_tenants.update(status=RemoteBookingProxy.Status.CANCELLED)

    with patch("apps.booking.services.records.cancel_booking") as cancel:
        assert _tap(bot_user, row, "cancel") == REPLY_ALREADY_HANDLED

    assert cancel.call_count == 0


# ─── слова верны и в момент отправки ───────────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "late_by"),
    [(Kind.DAY_BEFORE, dt.timedelta(hours=18)), (Kind.TWO_HOURS, dt.timedelta(hours=3))],
    ids=["tomorrow-is-today", "visit-has-passed"],
)
def test_a_reminder_held_back_too_long_is_not_sent(bot_user, proxy, kind, late_by) -> None:
    """Строку придержали, пока человеком занимался оператор, а визит подошёл."""
    row = _reminder(bot_user, kind, Status.PENDING, visit_at=FAR)

    with patch("apps.bookings.tasks.send_message") as send:
        with freeze_time(row.scheduled_at + late_by):
            result = send_due_reminders()

    assert (send.call_count, result["stale"]) == (0, 1)
    assert _state(row)[0] == Status.STALE_DROPPED


# ─── отправщик и перенос одновременно ──────────────────────────────────────


def test_a_failed_send_does_not_erase_the_reminder_armed_meanwhile(move, bot_user) -> None:
    """Пока шла отправка о старом времени, визит перенесли, а отправка упала."""
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.PENDING)

    def moved_then_refused(**_: Any) -> None:
        move(FAR)
        raise MaxAPIError(status_code=500, body="boom")

    with patch("apps.bookings.tasks.send_message", side_effect=moved_then_refused) as send:
        send_due_reminders()

    assert send.call_count == 1
    assert _state(row) == (Status.PENDING, FAR, FAR - dt.timedelta(hours=24))


def test_a_row_moved_after_the_batch_was_read_is_not_sent(move, bot_user) -> None:
    """Текст собран бы из прочитанной копии — со старым временем."""
    row = _reminder(bot_user, Kind.DAY_BEFORE, Status.PENDING)

    def moved_before_the_claim(reminder: BookingReminder) -> tuple[str, str]:
        move(FAR)
        return _recheck_booking_state(reminder)

    with (
        patch("apps.bookings.tasks._recheck_booking_state", side_effect=moved_before_the_claim),
        patch("apps.bookings.tasks.send_message") as send,
    ):
        send_due_reminders()

    assert send.call_count == 0
    assert _state(row) == (Status.PENDING, FAR, FAR - dt.timedelta(hours=24))


def test_tomorrow_is_counted_by_the_salons_calendar(move, bot_user) -> None:
    """23:30 мск: визит в 00:30 — это завтра, хотя по UTC дата та же."""
    with freeze_time(dt.datetime(2026, 5, 20, 20, 30, tzinfo=dt.timezone.utc)):
        after_midnight = dt.datetime(2026, 5, 20, 21, 30, tzinfo=dt.timezone.utc)
        row = _reminder(bot_user, Kind.DAY_BEFORE, Status.PENDING, visit_at=FAR)

        move(after_midnight)

        assert _state(row)[:2] == (Status.PENDING, after_midnight)
