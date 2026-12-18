"""A booking made in the chat keeps the time the CATALOGUE answered with, and
a time written without an offset goes by the salon's clock (GitHub #2489).

### The defect

``slot_datetime`` went to the catalogue as the model wrote it, and every local
copy took the time as that same string parsed here. Written without an offset
— the way the tool schema's own example is written — the string is the
catalogue server's wall clock to the catalogue (Europe/Moscow) and UTC to
``_parse_iso_datetime``: three hours apart. The chat reschedule had the same
defect and lost it in #2487; the creation kept it:

* the mirror row, the billing row and the reminders sat three hours late;
* the confirmation said ``…+00:00``;
* the mirror row's start came from the string and its end from the catalogue —
  a visit that ended before it began.

And for a salon outside Moscow's zone the catalogue put the visit at a
different hour from the one the person had confirmed in the preview.

### Pinned here

* the preview — of a booking and of a reschedule — gives an offset-less time
  the salon's offset, and that string is what the catalogue receives;
* a time that carries an offset, a bare date and the YClients path are left
  as they were;
* whatever string the payload holds, the local copies and the confirmation go
  by the catalogue's answer; no start in the answer — the requested time.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from freezegun import freeze_time

from apps.booking.models import (
    BookingReminder,
    BookingRequest,
    PendingBookingAction,
    RemoteBookingProxy,
)
from apps.booking.reminder_lookup import reminders_for_appointment
from apps.identity.models import BotUser
from apps.integrations.ayla.booking_client import AylaBookingRecord, AylaSlot
from apps.skills.booking.tests.test_ayla_write_lifecycle import (  # переиспользуем стенд
    _APPT,
    _SPEC,
    _SVC,
    FakeAyla,
    _adapter,
    _appt_raw,
    _seed_billing_row,
    _seed_proxy,
)
from apps.skills.booking.tools import (
    _on_salon_clock,
    confirm_booking,
    execute_confirm,
    execute_reschedule,
    reschedule_booking,
)
from apps.tenancy.context import tenant_scope
from apps.tenancy.models import Tenant

pytestmark = pytest.mark.django_db

UTC = dt.timezone.utc
AYLA_USER_ID = "f1a2b3c4-d5e6-4789-9abc-def012345678"

#: 18.12.2026, 14:00 в Москве.
NOW = dt.datetime(2026, 12, 18, 11, 0, tzinfo=UTC)
#: 19.12.2026, 16:00 в Москве.
BOOKED = dt.datetime(2026, 12, 19, 13, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _ayla_path(settings) -> None:
    settings.BOOKING_VIA_AYLA_REST = True


@pytest.fixture(autouse=True)
def _clock():
    # The reminders are scheduled from the wall clock: left to the real one
    # this goes red in time.
    with freeze_time(NOW, ignore=["asyncio", "_pytest.timing"]):
        yield


def _salon(slug: str, zone: str) -> Tenant:
    return Tenant.objects.create(slug=slug, name="Салон", timezone=zone)


def _person(tenant: Tenant) -> BotUser:
    return BotUser.all_tenants.create(
        tenant=tenant,
        channel="max",
        channel_user_id="bu-life",
        chat_id="bu-life",
        phone="79991234567",
        client_name="Anna",
        ayla_user_id=AYLA_USER_ID,
    )


class _Catalogue(FakeAyla):
    """Remembers what a creation was asked for; answers 16:00–17:00 Moscow."""

    def __init__(self, *, answers: tuple[str, str] | None, slot: str = "") -> None:
        super().__init__()
        self.create_calls: list[dict[str, Any]] = []
        self._slot = slot
        if answers is not None:
            record = AylaBookingRecord(
                appointment_id=_APPT, raw=_appt_raw(start=answers[0], end=answers[1])
            )
            self.create_response = record
            self.reschedule_response = record

    def create_appointment(self, **kwargs: Any) -> AylaBookingRecord:
        self.create_calls.append(kwargs)
        return super().create_appointment(**kwargs)

    def get_available_times(
        self, *, specialist_id: str, date: str, service_id: str | None = None
    ) -> list[AylaSlot]:
        if self._slot and date == self._slot[:10]:
            return [AylaSlot(time=self._slot[11:16], datetime=self._slot, duration_s=3600)]
        return []


MOSCOW_ANSWER = ("2026-12-19T16:00:00+03:00", "2026-12-19T17:00:00+03:00")


def _payload(slot_datetime: str) -> dict[str, Any]:
    return {
        "master_id": _SPEC,
        "service_id": _SVC,
        "slot_datetime": slot_datetime,
        "client_phone": "79991234567",
        "client_name": "Anna",
        "master_name": "Ольга",
        "service_name": "Массаж",
    }


def _preview_a_booking(tenant: Tenant, me: BotUser, fake: FakeAyla, slot_datetime: str):
    with tenant_scope(tenant):
        result = confirm_booking(
            client=_adapter(fake),
            arguments={"master_id": _SPEC, "service_id": _SVC, "slot_datetime": slot_datetime},
            tenant=tenant,
            bot_user=me,
            allowed_master_ids={_SPEC},
            allowed_service_ids={_SVC},
            master_lookup={_SPEC: "Ольга"},
            service_lookup={_SVC: "Массаж"},
        )
    assert result.pending is not None
    return result, PendingBookingAction.all_tenants.get(pk=result.pending.token).payload


# ─── the local copies go by the catalogue's answer ─────────────────────────


@pytest.mark.parametrize(
    "stored",
    [
        # A payload with the time as the schema's example writes it. The
        # preview gives such a string the salon's offset now; one stored
        # before that, or by any other writer, is still UTC to the parser.
        pytest.param("2026-12-19T16:00:00", id="no-offset"),
        pytest.param("2026-12-19T16:00:00+03:00", id="salon-offset"),
    ],
)
def test_a_chat_booking_keeps_the_catalogues_time(stored: str) -> None:
    tenant = _salon("clock-book", "Europe/Moscow")
    me = _person(tenant)
    fake = _Catalogue(answers=MOSCOW_ANSWER)

    with tenant_scope(tenant):
        result = execute_confirm(
            client=_adapter(fake), payload=_payload(stored), tenant=tenant, bot_user=me
        )

    assert result.confirmation is not None and result.confirmation.ok
    assert [call["start_datetime"] for call in fake.create_calls] == [stored]
    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=uuid.UUID(_APPT))
    assert (proxy.start_at, proxy.end_at) == (BOOKED, BOOKED + dt.timedelta(hours=1))
    billing = BookingRequest.all_tenants.get(comment__contains=f"yclients_record_id={_APPT}")
    assert billing.visit_at == BOOKED
    pending = reminders_for_appointment(_APPT).filter(status=BookingReminder.Status.PENDING)
    assert {row.kind for row in pending} == {
        BookingReminder.Kind.DAY_BEFORE,
        BookingReminder.Kind.TWO_HOURS,
    }
    assert {row.visit_at for row in pending} == {BOOKED}
    assert result.confirmation.visit_at == "2026-12-19T16:00:00+03:00"
    assert "Время: 2026-12-19T16:00:00+03:00" in result.text


def test_the_confirmation_is_on_the_salons_clock_whatever_the_catalogue_writes() -> None:
    """The catalogue answers in its own zone; the salon lives in another."""
    tenant = _salon("clock-ekb-book", "Asia/Yekaterinburg")
    me = _person(tenant)
    # 16:00–17:00 in Yekaterinburg, written with Moscow's offset.
    fake = _Catalogue(answers=("2026-12-19T14:00:00+03:00", "2026-12-19T15:00:00+03:00"))

    with tenant_scope(tenant):
        result = execute_confirm(
            client=_adapter(fake),
            payload=_payload("2026-12-19T16:00:00+05:00"),
            tenant=tenant,
            bot_user=me,
        )

    assert result.confirmation is not None
    assert result.confirmation.visit_at == "2026-12-19T16:00:00+05:00"
    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=uuid.UUID(_APPT))
    assert proxy.start_at == dt.datetime(2026, 12, 19, 11, 0, tzinfo=UTC)


def test_an_answer_without_a_start_leaves_the_requested_time() -> None:
    """Nothing better to go by: the time that was asked for, as before."""
    tenant = _salon("clock-no-answer-book", "Europe/Moscow")
    me = _person(tenant)
    fake = _Catalogue(answers=None)

    with tenant_scope(tenant):
        result = execute_confirm(
            client=_adapter(fake),
            payload=_payload("2026-12-19T16:00:00+03:00"),
            tenant=tenant,
            bot_user=me,
        )

    assert result.confirmation is not None and result.confirmation.ok
    billing = BookingRequest.all_tenants.get(comment__contains=f"yclients_record_id={_APPT}")
    assert billing.visit_at == BOOKED
    assert result.confirmation.visit_at == "2026-12-19T16:00:00+03:00"


def test_a_second_tap_names_the_same_time() -> None:
    """The replay writes nothing; what it says must still be the visit's time."""
    tenant = _salon("clock-replay-book", "Europe/Moscow")
    me = _person(tenant)
    fake = _Catalogue(answers=MOSCOW_ANSWER)

    with tenant_scope(tenant):
        first = execute_confirm(
            client=_adapter(fake),
            payload=_payload("2026-12-19T16:00:00"),
            tenant=tenant,
            bot_user=me,
        )
        again = execute_confirm(
            client=_adapter(fake),
            payload=_payload("2026-12-19T16:00:00"),
            tenant=tenant,
            bot_user=me,
        )

    assert first.confirmation is not None and again.confirmation is not None
    assert again.confirmation.visit_at == first.confirmation.visit_at
    assert again.confirmation.visit_at == "2026-12-19T16:00:00+03:00"
    assert BookingRequest.all_tenants.filter(comment__contains=_APPT).count() == 1


# ─── the preview gives an offset-less time the salon's offset ──────────────

ZONES = [
    pytest.param("Europe/Moscow", "2026-12-19T16:00:00+03:00", id="moscow"),
    pytest.param("Asia/Yekaterinburg", "2026-12-19T16:00:00+05:00", id="yekaterinburg"),
    # No zone set — the rule of ``apps.tenancy.timezones``: Moscow, which is
    # how the catalogue read the bare string anyway.
    pytest.param("", "2026-12-19T16:00:00+03:00", id="zone-not-set"),
]


@pytest.mark.parametrize(("zone", "sent"), ZONES)
def test_a_booking_asked_for_without_an_offset_is_on_the_salons_clock(zone: str, sent: str) -> None:
    tenant = _salon("clock-preview-book", zone)
    me = _person(tenant)
    fake = _Catalogue(answers=None)

    preview, payload = _preview_a_booking(tenant, me, fake, "2026-12-19T16:00:00")

    assert payload["slot_datetime"] == sent
    assert f"• Время: {sent}" in preview.text
    with tenant_scope(tenant):
        execute_confirm(client=_adapter(fake), payload=payload, tenant=tenant, bot_user=me)
    assert [call["start_datetime"] for call in fake.create_calls] == [sent]


@pytest.mark.parametrize(("zone", "sent"), ZONES)
def test_a_reschedule_asked_for_without_an_offset_is_on_the_salons_clock(
    zone: str, sent: str
) -> None:
    tenant = _salon("clock-preview-move", zone)
    me = _person(tenant)
    _seed_billing_row(tenant, me)
    _seed_proxy(tenant, me, start_at=NOW + dt.timedelta(hours=1))
    fake = _Catalogue(answers=None, slot=sent)

    with tenant_scope(tenant):
        preview = reschedule_booking(
            client=_adapter(fake),
            arguments={"record_id": _APPT, "new_datetime": "2026-12-19T16:00:00"},
            tenant=tenant,
            bot_user=me,
        )
        assert not preview.error and preview.pending is not None
        payload = PendingBookingAction.all_tenants.get(pk=preview.pending.token).payload
        assert payload["new_datetime"] == sent
        execute_reschedule(client=_adapter(fake), payload=payload, tenant=tenant, bot_user=me)

    assert [call["new_start_datetime"] for call in fake.reschedule_calls] == [sent]


def test_a_reschedule_into_the_past_on_the_salons_clock_is_refused() -> None:
    """«In the future» is asked of the moment the catalogue will get. Read as
    UTC, 15:00 today looked four hours away at 14:00 Moscow time; in
    Yekaterinburg it is an hour gone."""
    tenant = _salon("clock-past-move", "Asia/Yekaterinburg")
    me = _person(tenant)
    _seed_billing_row(tenant, me)
    _seed_proxy(tenant, me, start_at=NOW + dt.timedelta(days=2))
    fake = _Catalogue(answers=None, slot="2026-12-18T15:00:00+05:00")

    with tenant_scope(tenant):
        preview = reschedule_booking(
            client=_adapter(fake),
            arguments={"record_id": _APPT, "new_datetime": "2026-12-18T15:00:00"},
            tenant=tenant,
            bot_user=me,
        )

    assert preview.error == "past_datetime"


# ─── what is left alone ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "written",
    [
        pytest.param("2026-12-19T16:00:00+03:00", id="another-offset"),
        pytest.param("2026-12-19T13:00:00Z", id="zulu"),
        pytest.param("2026-12-19T13:00:00+00:00", id="utc"),
        # A bare date is not a time: it is refused where it was refused before.
        pytest.param("2026-12-19", id="bare-date"),
        pytest.param("завтра в четыре", id="not-iso"),
        pytest.param("", id="empty"),
    ],
)
def test_a_time_that_needs_no_offset_is_not_touched(written: str) -> None:
    tenant = _salon("clock-untouched", "Asia/Yekaterinburg")

    assert _on_salon_clock(written, tenant) == written


def test_the_yclients_path_keeps_its_strings(settings) -> None:
    settings.BOOKING_VIA_AYLA_REST = False
    tenant = _salon("clock-yclients", "Asia/Yekaterinburg")

    assert _on_salon_clock("2026-12-19T16:00:00", tenant) == "2026-12-19T16:00:00"


def test_a_time_without_seconds_gets_the_offset_too() -> None:
    tenant = _salon("clock-short", "Asia/Yekaterinburg")

    assert _on_salon_clock("2026-12-19T16:00", tenant) == "2026-12-19T16:00:00+05:00"
