"""``booking.created`` takes the mirror row's lock before it decides (GH #1147).

### The defect

``handle_booking_created`` read the mirror row with ``get_or_create`` — no
lock — decided what to do from that read, and then wrote with a blind
``UPDATE``. ``booking.cancelled`` and ``booking.confirmed`` do lock the row.
So a cancellation that committed between the read and the write was painted
over: the late ``booking.created`` saw a row still waiting for payment,
waited for the lock on its ``UPDATE``, and then wrote its own status over a
row that had meanwhile become «cancelled». The visit came back to life in the
mirror — and when the late event itself said «confirmed», with reminders, a
«новая запись» to the salon and a «вы записаны» to the client.

The same stale read had a second face when the row was already «confirmed» —
a booking made in the dialog without prepayment. The status survived, but the
salon got «новая запись» about a visit that had just been cancelled: the
announcement went by the status read before the cancellation. (The client
was not written to: the dialog had told them itself, and the marker it leaves
keeps this handler quiet.)

### Pinned here

* an existing row is re-read under ``select_for_update()`` (every backend —
  on SQLite the lock itself is a no-op);
* the status the handler believes is the one from that second read: a
  cancellation that lands right after the first read is neither overwritten
  nor announced over (every backend — the cancellation is slipped in between
  the two reads);
* the tenant guard still stands, now on the locked row: another salon's
  creation event for this appointment is refused and changes nothing;
* on Postgres, for real: a cancellation holding the row makes the creation
  event wait, and after the commit the creation event leaves the row
  cancelled.

Not changed, and not claimed: whose values get written. Over a row that has not
moved past creation the handler goes on writing everything the event carries
but the owner — status, schedule, references, price — and the reminders and
the announcements take the event's time and ids. The lock settles which status
the handler believes, not which values it writes.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from django.db import connection, transaction

from apps.booking.models import BookingReminder, BookingRequest, RemoteBookingProxy
from apps.eventbus import ingest_dispatcher as dispatcher_module
from apps.eventbus.consumers.booking import handle_booking_created, register_booking_handlers
from apps.eventbus.ingest_dispatcher import DispatchOutcome, dispatch_envelope
from apps.eventbus.ingest_envelope import IngestEnvelope
from apps.eventbus.ingest_tenancy import TenantAuthorizationError
from apps.identity.models import BotUser
from apps.tenancy.models import Tenant

TENANT_ID = "9c3a7e1b-4d52-4f8e-b3a1-7c2d8e1f0a5c"
OTHER_TENANT_ID = "11111111-2222-3333-4444-555555555555"
AYLA_USER_ID = "f1a2b3c4-d5e6-4789-9abc-def012345678"
APPOINTMENT_ID = "b8d3e4f5-1c2d-4e6f-8a9b-c3d4e5f6a7b8"

_FIRST_EVENT = "01J9FIRSTCREATED0000000001"  # pragma: allowlist secret
_CANCEL_EVENT = "01J9CANCELLED000000000002"  # pragma: allowlist secret
_LATE_EVENT = "01J9LATECREATED00000000003"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _tenant_verify_fail_open(settings) -> None:
    settings.EVENT_INGEST_TENANT_VERIFY_FAIL_OPEN = True


@pytest.fixture(autouse=True)
def _wired_production_registry():
    snapshot = dict(dispatcher_module._REGISTRY)
    dispatcher_module._REGISTRY.clear()
    register_booking_handlers()
    try:
        yield
    finally:
        dispatcher_module._REGISTRY.clear()
        dispatcher_module._REGISTRY.update(snapshot)


def _tenant() -> Tenant:
    return Tenant.objects.create(id=TENANT_ID, slug="t-gh1147", name="GH1147 test tenant")


def _bot_user(tenant: Tenant) -> BotUser:
    return BotUser.all_tenants.create(
        tenant=tenant,
        channel="max",
        channel_user_id="9001",
        chat_id="chat-9001",
        ayla_user_id=AYLA_USER_ID,
    )


def _existing_proxy(
    tenant: Tenant,
    bot_user: BotUser,
    *,
    status: str = RemoteBookingProxy.Status.PENDING_PAYMENT,
) -> RemoteBookingProxy:
    """The row an earlier writer left; by default it waits for payment."""
    return RemoteBookingProxy.all_tenants.create(
        appointment_id=UUID(APPOINTMENT_ID),
        tenant=tenant,
        bot_user=bot_user,
        start_at=dt.datetime(2030, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
        end_at=dt.datetime(2030, 5, 22, 13, 0, tzinfo=dt.timezone.utc),
        status=status,
        last_synced_event_id=_FIRST_EVENT,
    )


def _booked_in_the_dialog(tenant: Tenant, bot_user: BotUser) -> RemoteBookingProxy:
    """What ``execute_confirm`` leaves behind: the marker, then the mirror row.

    The marker is the ``BookingRequest`` whose comment names the appointment —
    it is how this handler knows the client has already been told in the chat
    (:func:`apps.booking.client_notify.was_confirmed_in_chat`).
    """
    BookingRequest.all_tenants.create(
        tenant=tenant,
        bot_user=bot_user,
        category_name="",
        service_name="Маникюр",
        master_name="Тихонова Ольга",
        client_name="Анна",
        client_phone="+79990000000",
        comment=f"Bot booking | yclients_record_id={APPOINTMENT_ID}",
        source="bot",
        is_processed=False,
        status=BookingRequest.Status.CONFIRMED,
        visit_at=dt.datetime(2030, 5, 22, 12, 0, tzinfo=dt.timezone.utc),
    )
    return _existing_proxy(tenant, bot_user, status=RemoteBookingProxy.Status.CONFIRMED)


def _late_created_envelope(
    *, status: str = "awaiting_payment", tenant_id: str = TENANT_ID
) -> IngestEnvelope:
    """A redelivered ``booking.created`` under a fresh ``event_id``."""
    data: dict[str, Any] = {
        "appointment_id": APPOINTMENT_ID,
        "specialist_id": "7c2d8e1f-0a5c-4c3a-9e1b-4d52f8eb3a17",
        "service_id": "3d5f7e1c-8a2d-4e6f-b9c0-1d2e3f4a5b6c",
        "start_at": "2030-05-22T15:00:00+03:00",
        "end_at": "2030-05-22T16:00:00+03:00",
        "status": status,
        "price_total": "1800.00",
        "source": "mobile_app",
    }
    return IngestEnvelope(
        event_id=_LATE_EVENT,
        event_name="booking.created",
        event_version=1,
        occurred_at=dt.datetime(2030, 5, 21, 14, 32, 11, tzinfo=dt.timezone.utc),
        tenant_id=tenant_id,
        user_id=AYLA_USER_ID,
        actor="user",
        correlation_id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        causation_id=None,
        data=data,
    )


@pytest.mark.django_db
def test_an_existing_row_is_re_read_under_a_row_lock() -> None:
    tenant = _tenant()
    _existing_proxy(tenant, _bot_user(tenant))

    manager = RemoteBookingProxy.all_tenants
    with patch.object(manager, "select_for_update", wraps=manager.select_for_update) as locked:
        handle_booking_created(_late_created_envelope())

    assert locked.call_count == 1


@pytest.mark.django_db
def test_another_salons_creation_event_is_refused() -> None:
    """The lock moved in front of the N-Adv2 guard — the order the sibling
    handlers keep. The guard must still fire, and before anything is written."""
    tenant = _tenant()
    _existing_proxy(tenant, _bot_user(tenant))
    other = Tenant.objects.create(id=OTHER_TENANT_ID, slug="t-gh1147-other", name="Another salon")

    with (
        patch(
            "apps.eventbus.consumers.booking.schedule_booking_created_notification"
        ) as salon_told,
        pytest.raises(TenantAuthorizationError),
    ):
        handle_booking_created(_late_created_envelope(status="confirmed", tenant_id=str(other.id)))

    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=UUID(APPOINTMENT_ID))
    assert str(proxy.tenant_id) == TENANT_ID
    assert proxy.status == RemoteBookingProxy.Status.PENDING_PAYMENT
    assert proxy.last_synced_event_id == _FIRST_EVENT
    assert proxy.service_id is None
    assert salon_told.call_count == 0


def _cancelled_right_after_the_first_read() -> Any:
    """Slip a committed cancellation in between the handler's two reads.

    ``get_or_create`` hands back the row as it was; by the time the handler
    looks at it again the row says «cancelled». One thread, any backend —
    it proves which read the handler believes, not that it waits (that is
    the Postgres test below).
    """
    manager = RemoteBookingProxy.all_tenants
    original = manager.get_or_create

    def get_or_create(*args: Any, **kwargs: Any) -> tuple[RemoteBookingProxy, bool]:
        row, created = original(*args, **kwargs)
        RemoteBookingProxy.all_tenants.filter(pk=row.pk).update(
            status=RemoteBookingProxy.Status.CANCELLED,
            last_synced_event_id=_CANCEL_EVENT,
        )
        return row, created

    return patch.object(manager, "get_or_create", get_or_create)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "row_before",
    [
        # Not yet paid for — the late event used to write its own status back,
        # and with it came reminders and both announcements.
        pytest.param(
            lambda tenant, bot_user: _existing_proxy(
                tenant, bot_user, status=RemoteBookingProxy.Status.PENDING_PAYMENT
            ),
            id="pending_payment",
        ),
        pytest.param(
            lambda tenant, bot_user: _existing_proxy(
                tenant, bot_user, status=RemoteBookingProxy.Status.TENTATIVE
            ),
            id="tentative",
        ),
        # Booked in the dialog — the status survived, the salon was told about
        # a «new booking» that was already cancelled.
        pytest.param(_booked_in_the_dialog, id="booked_in_the_dialog"),
    ],
)
def test_cancellation_between_the_two_reads_wins(row_before: Any) -> None:
    tenant = _tenant()
    row_before(tenant, _bot_user(tenant))

    with (
        _cancelled_right_after_the_first_read(),
        patch(
            "apps.eventbus.consumers.booking.schedule_booking_created_notification"
        ) as salon_told,
        patch(
            "apps.eventbus.consumers.booking.schedule_client_booking_confirmation"
        ) as client_told,
    ):
        handle_booking_created(_late_created_envelope(status="confirmed"))

    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=UUID(APPOINTMENT_ID))
    assert proxy.status == RemoteBookingProxy.Status.CANCELLED
    assert proxy.last_synced_event_id == _CANCEL_EVENT
    assert not BookingReminder.all_tenants.filter(ayla_appointment_id=UUID(APPOINTMENT_ID)).exists()
    assert salon_told.call_count == 0
    assert client_told.call_count == 0


def _waits_for_a_lock(backend_pid: int, *, timeout_s: float = 15.0) -> bool:
    """True once the given Postgres session is queued behind somebody's lock.

    ``pg_locks`` and not ``pg_stat_activity``: the latter is a snapshot taken
    once per transaction, and this is asked from inside the transaction that
    holds the row — it would keep answering «nobody waits» for ever.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted",
                [backend_pid],
            )
            if cursor.fetchone()[0]:
                return True
        time.sleep(0.05)
    return False


@pytest.mark.django_db(transaction=True)
def test_cancellation_committed_while_created_waits_is_not_overwritten() -> None:
    """The acceptance criterion of #1147 that was still open.

    Deterministic, not a race of two threads at a barrier: the cancellation
    takes the row and holds it, the creation event is started and is seen
    waiting, and only then the cancellation commits. Without the lock in
    ``handle_booking_created`` the creation event has ALREADY read «pending»
    by then — it waits on its ``UPDATE`` instead and overwrites the status.
    """
    if connection.vendor != "postgresql":
        pytest.skip(
            "Row locks are only real on Postgres; "
            f"this backend is {connection.vendor!r} (select_for_update is a no-op)."
        )

    tenant = _tenant()
    _existing_proxy(tenant, _bot_user(tenant))

    result: dict[str, Any] = {}
    connected = threading.Event()
    finished = threading.Event()

    def deliver_late_created() -> None:
        from django.db import connection as thread_connection

        try:
            with thread_connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                result["pid"] = cursor.fetchone()[0]
            connected.set()
            result["outcome"] = dispatch_envelope(_late_created_envelope()).outcome
        except BaseException as exc:  # noqa: BLE001 — surfaced in the main thread below
            result["error"] = exc
        finally:
            thread_connection.close()
            finished.set()

    worker = threading.Thread(target=deliver_late_created)
    with transaction.atomic():
        row = RemoteBookingProxy.all_tenants.select_for_update().get(
            appointment_id=UUID(APPOINTMENT_ID)
        )
        row.status = RemoteBookingProxy.Status.CANCELLED
        row.last_synced_event_id = _CANCEL_EVENT
        row.save(update_fields=["status", "last_synced_event_id"])

        worker.start()
        waiting = connected.wait(timeout=15) and _waits_for_a_lock(result["pid"])
        still_running = not finished.is_set()
    worker.join(timeout=30)

    assert "error" not in result, result.get("error")
    assert waiting and still_running, (
        "the creation event never waited for the row: "
        f"waiting={waiting} still_running={still_running} result={result}"
    )
    assert result.get("outcome") == DispatchOutcome.OK

    proxy = RemoteBookingProxy.all_tenants.get(appointment_id=UUID(APPOINTMENT_ID))
    assert proxy.status == RemoteBookingProxy.Status.CANCELLED
    assert proxy.last_synced_event_id == _CANCEL_EVENT
