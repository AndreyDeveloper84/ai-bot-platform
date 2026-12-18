"""A reschedule made in the chat keeps the time the CATALOGUE answered with.

### The defect

The model's ``new_datetime`` went to the catalogue as written, and every local
copy took the time as that same string parsed here. Written without an offset
— «ISO … локальное время», the way the prompt asks — the string is the
catalogue server's wall clock to the catalogue (Europe/Moscow: the salon's own
only for a salon in that zone) and UTC to ``_parse_iso_datetime``: three hours
apart. So after «перенеси на 16:00»:

* the mirror row, the billing row and the reminders sat at 19:00;
* the confirmation said ``…T16:00:00+00:00``;
* the mirror row's start came from the string and its end from the catalogue —
  a visit that ended before it began, which the ``booking.rescheduled`` event
  that followed then refused to move.

### Pinned here

* the catalogue's ``start_at`` is what every local copy keeps — the mirror
  row, the billing row, the reminders — and the event that follows is applied;
* the confirmation says the moment on the salon's clock, whatever offset the
  catalogue answered in;
* an answer without a start leaves the requested time, as before.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from freezegun import freeze_time

from apps.booking.models import (
    BookingReminder,
    BookingRequest,
    PendingBookingAction,
    RemoteBookingProxy,
)
from apps.booking.reminder_lookup import reminders_for_appointment
from apps.eventbus.consumers.booking import handle_booking_rescheduled
from apps.eventbus.ingest_envelope import IngestEnvelope
from apps.identity.models import BotUser
from apps.integrations.ayla.booking_client import AylaBookingRecord, AylaSlot
from apps.skills.booking.tests.test_ayla_write_lifecycle import (  # переиспользуем стенд
    _APPT,
    FakeAyla,
    _adapter,
    _appt_raw,
    _seed_billing_row,
    _seed_proxy,
)
from apps.skills.booking.tools import execute_reschedule, reschedule_booking, show_my_bookings
from apps.tenancy.context import tenant_scope
from apps.tenancy.models import Tenant

pytestmark = pytest.mark.django_db

UTC = dt.timezone.utc
AYLA_USER_ID = "f1a2b3c4-d5e6-4789-9abc-def012345678"

#: 18.12.2026, 14:00 в Москве.
NOW = dt.datetime(2026, 12, 18, 11, 0, tzinfo=UTC)
#: Визит, который переносят: сегодня в 15:00 по Москве.
VISIT = dt.datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _ayla_path(settings) -> None:
    settings.BOOKING_VIA_AYLA_REST = True
    settings.EVENT_INGEST_TENANT_VERIFY_FAIL_OPEN = True


@pytest.fixture(autouse=True)
def _clock():
    # The reminders are scheduled from the wall clock, and the list drops a
    # visit that has started: left to the real clock this goes red in time.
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


class _OneFreeSlot(FakeAyla):
    """The 19th, 16:00 on the salon's clock — and that is what gets booked."""

    def __init__(self, *, slot: str, answers: tuple[str, str] | None) -> None:
        super().__init__()
        self._slot = slot
        if answers is not None:
            self.reschedule_response = AylaBookingRecord(
                appointment_id=_APPT, raw=_appt_raw(start=answers[0], end=answers[1])
            )

    def get_available_times(
        self, *, specialist_id: str, date: str, service_id: str | None = None
    ) -> list[AylaSlot]:
        if date == "2026-12-19":
            return [AylaSlot(time="16:00", datetime=self._slot, duration_s=3600)]
        return []


def _reschedule_in_the_chat(
    tenant: Tenant, me: BotUser, fake: FakeAyla, new_datetime: str, *, stored: str | None = None
):
    """Preview, then the ✅ tap. ``stored`` overwrites the time in the pending
    payload between the two — a preview kept from before the salon's offset
    was added there (GitHub #2489)."""
    with tenant_scope(tenant):
        preview = reschedule_booking(
            client=_adapter(fake),
            arguments={"record_id": _APPT, "new_datetime": new_datetime},
            tenant=tenant,
            bot_user=me,
        )
        assert not preview.error and preview.pending is not None
        payload = PendingBookingAction.all_tenants.get(pk=preview.pending.token).payload
        if stored is not None:
            payload = {**payload, "new_datetime": stored}
        return execute_reschedule(
            client=_adapter(fake), payload=payload, tenant=tenant, bot_user=me
        )


EVENT_ID = "01J9CLOCKRESCHEDULED000001"  # pragma: allowlist secret


def _rescheduled_event(tenant: Tenant, *, new_start_at: str) -> IngestEnvelope:
    return IngestEnvelope(
        event_id=EVENT_ID,
        event_name="booking.rescheduled",
        event_version=1,
        occurred_at=NOW + dt.timedelta(seconds=5),
        tenant_id=str(tenant.id),
        user_id=AYLA_USER_ID,
        actor="user",
        correlation_id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        causation_id=None,
        data={
            "appointment_id": _APPT,
            "old_start_at": VISIT.isoformat(),
            "new_start_at": new_start_at,
            "rescheduled_by": "user",
        },
    )


@pytest.mark.parametrize(
    "stored",
    [
        # A pending payload with the time as the prompt asks the model for it
        # — «ISO … локальное время». The preview gives such a string the
        # salon's offset since GitHub #2489; one stored before that, or by any
        # other writer, is still UTC to ``_parse_iso_datetime``.
        pytest.param("2026-12-19T16:00:00", id="no-offset"),
        pytest.param("2026-12-19T16:00:00+03:00", id="salon-offset"),
    ],
)
def test_a_chat_reschedule_keeps_the_catalogues_time(stored: str) -> None:
    tenant = _salon("clock-move", "Europe/Moscow")
    me = _person(tenant)
    _seed_billing_row(tenant, me)
    _seed_proxy(tenant, me, start_at=VISIT)
    # 16:00–17:00 in Moscow, in the catalogue's own words.
    fake = _OneFreeSlot(
        slot="2026-12-19T16:00:00+03:00",
        answers=("2026-12-19T16:00:00+03:00", "2026-12-19T17:00:00+03:00"),
    )
    moved_to = dt.datetime(2026, 12, 19, 13, 0, tzinfo=UTC)

    result = _reschedule_in_the_chat(tenant, me, fake, "2026-12-19T16:00:00+03:00", stored=stored)

    assert not result.error
    assert [call["new_start_datetime"] for call in fake.reschedule_calls] == [stored]
    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=uuid.UUID(_APPT))
    assert (proxy.start_at, proxy.end_at) == (moved_to, moved_to + dt.timedelta(hours=1))
    billing = BookingRequest.all_tenants.get(comment__contains=f"yclients_record_id={_APPT}")
    assert billing.visit_at == moved_to
    pending = reminders_for_appointment(_APPT).filter(status=BookingReminder.Status.PENDING)
    assert {row.kind for row in pending} == {
        BookingReminder.Kind.DAY_BEFORE,
        BookingReminder.Kind.TWO_HOURS,
    }
    assert {row.visit_at for row in pending} == {moved_to}
    assert result.confirmation is not None
    assert result.confirmation.visit_at == "2026-12-19T16:00:00+03:00"
    armed = sorted((row.pk, row.scheduled_at) for row in pending)

    # The event the catalogue sends about the same move is applied — the
    # mirror row it finds has a real duration — and changes nothing: the
    # reminders are the same two rows, still waiting for the same moments.
    handle_booking_rescheduled(_rescheduled_event(tenant, new_start_at=moved_to.isoformat()))

    proxy.refresh_from_db()
    assert proxy.last_synced_event_id == EVENT_ID
    assert (proxy.start_at, proxy.end_at) == (moved_to, moved_to + dt.timedelta(hours=1))
    still = reminders_for_appointment(_APPT).filter(status=BookingReminder.Status.PENDING)
    assert sorted((row.pk, row.scheduled_at) for row in still) == armed
    # …and «мои записи» tells the person the hour they asked for.
    with tenant_scope(tenant):
        listing = show_my_bookings(client=None, tenant=tenant, bot_user=me)
    assert listing.text.splitlines()[-1].endswith("19.12.2026 в 16:00")


def test_the_confirmation_is_on_the_salons_clock_whatever_the_catalogue_writes() -> None:
    """The catalogue answers in its own zone; the salon lives in another. The
    moment is one — the confirmation the person reads says it the salon's
    way."""
    tenant = _salon("clock-ekb-move", "Asia/Yekaterinburg")
    me = _person(tenant)
    _seed_billing_row(tenant, me)
    _seed_proxy(tenant, me, start_at=VISIT)
    # 16:00–17:00 in Yekaterinburg, written with Moscow's offset.
    fake = _OneFreeSlot(
        slot="2026-12-19T16:00:00+05:00",
        answers=("2026-12-19T14:00:00+03:00", "2026-12-19T15:00:00+03:00"),
    )

    result = _reschedule_in_the_chat(tenant, me, fake, "2026-12-19T16:00:00+05:00")

    assert result.confirmation is not None
    assert result.confirmation.visit_at == "2026-12-19T16:00:00+05:00"
    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=uuid.UUID(_APPT))
    assert proxy.start_at == dt.datetime(2026, 12, 19, 11, 0, tzinfo=UTC)


def test_an_answer_without_a_start_leaves_the_requested_time() -> None:
    """Nothing better to go by: the time that was asked for, as before."""
    tenant = _salon("clock-no-answer", "Europe/Moscow")
    me = _person(tenant)
    _seed_billing_row(tenant, me)
    _seed_proxy(tenant, me, start_at=VISIT)
    fake = _OneFreeSlot(slot="2026-12-19T16:00:00+03:00", answers=None)

    result = _reschedule_in_the_chat(tenant, me, fake, "2026-12-19T16:00:00+03:00")

    assert not result.error
    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=uuid.UUID(_APPT))
    assert proxy.start_at == dt.datetime(2026, 12, 19, 13, 0, tzinfo=UTC)
    assert result.confirmation is not None
    assert result.confirmation.visit_at == "2026-12-19T16:00:00+03:00"
