"""What to call the master and the service in a reminder.

A reminder row keeps the two names only when its writer knew them. The dialog
snapshots them at booking time; a booking event knows ids and nothing else. So
a booking made outside the dialog — Mini App, mobile app, admin console — and
a prepaid dialog booking, whose reminders are created by ``booking.confirmed``,
had a nameless row: the client read «— к мастеру —», the manager
«Услуга: — / Мастер: —», the operator handed a «Перенести» press —
«услуга , мастер ».

The missing name is resolved here, when the row is PRINTED — the way «вы
записаны» gets its names
(:func:`apps.booking.client_notify.notify_client_booking_confirmed`) — and is
not stored when the row is written:

* rows that exist already need no back-fill;
* a master or a service the catalogue mirror learns about after the booking
  (it pulls every 15 minutes) is named by the time the reminder goes out;
* an event keeps storing ids only — no new copy of a person's name (rule 4 of
  :mod:`apps.eventbus.consumers.booking`). The one place a resolved name is
  written down is the operator's reschedule task, which has always carried the
  names of a dialog booking.

The row's own snapshot wins: what the dialog told the client at booking time
is what the reminder repeats.
"""

from __future__ import annotations

import logging

from apps.booking.master_notify import resolve_visit_names
from apps.booking.models import BookingReminder, RemoteBookingProxy
from apps.booking.reminder_lookup import ayla_appointment_id_of

logger = logging.getLogger(__name__)

#: What the dialog stores when it has no name: ``BookingRequest`` is created
#: with ``master_name or "—"`` and a dialog reschedule copies that into the
#: reminders it re-creates (``apps.skills.booking.tools``). A stored dash is
#: «nobody knew», not a name.
_PLACEHOLDER = "—"


def _stored(value: str | None) -> str:
    name = (value or "").strip()
    return "" if name == _PLACEHOLDER else name


def reminder_names(reminder: BookingReminder) -> tuple[str, str]:
    """``(master, service)`` to print for ``reminder``; ``""`` for an unknown one.

    **Never raises.** Both senders build their text after they have claimed
    the row and outside their ``try`` (``send_due_reminders``,
    ``escalate_stale_reminders``): an exception here would cost the person
    the reminder itself and stop the rest of the batch — for the sake of a
    name. A failed lookup is logged at ERROR and the caller prints its dash.

    Call it outside a transaction, as the senders and the reschedule callback
    do: a database error swallowed here would leave an enclosing transaction
    unusable on Postgres.

    Costs nothing for a row that carries both names, and nothing for a legacy
    YClients row (there is no mirror to ask). Otherwise: the mirror row, then
    one read per missing name — a name the row already has is not looked up.
    """
    master = _stored(reminder.master_name)
    service = _stored(reminder.service_name)
    if master and service:
        return master, service

    appointment_id = ayla_appointment_id_of(reminder)
    if appointment_id is None:
        return master, service

    try:
        # The predicate of the send-time state check
        # (``apps.bookings.recheck``): a row of another salon reads as absent.
        proxy = (
            RemoteBookingProxy.all_tenants.filter(
                appointment_id=appointment_id, tenant_id=reminder.tenant_id
            )
            .only("specialist_id", "service_id")
            .first()
        )
        if proxy is None:
            return master, service
        found_master, found_service = resolve_visit_names(
            tenant=reminder.tenant,
            specialist_id=None if master else proxy.specialist_id,
            service_id=None if service else proxy.service_id,
        )
    except Exception:  # noqa: BLE001 — see the docstring: a name is not worth the reminder
        # ERROR, not WARNING: only ERROR becomes a Sentry event, and a lookup
        # that fails for every row would otherwise bring «— к мастеру —» back
        # with nobody told. ``tenant_id`` and not the slug — reading the
        # tenant may be the very thing that failed.
        logger.exception(
            "booking.reminder_names.lookup_failed reminder=%s tenant_id=%s appointment_id=%s",
            reminder.pk,
            reminder.tenant_id,
            appointment_id,
        )
        return master, service
    return master or found_master, service or found_service


__all__ = ["reminder_names"]
