"""Booking.* event consumers (#442).

Per `docs/architecture/event-contract.md` §3.1–§3.4. Handlers for the
booking lifecycle:

* ``booking.created`` — upsert :class:`RemoteBookingProxy`, schedule
  T-24h and T-2h reminders, set ``Conversation.last_booking_at``,
  emit internal analytics event, (DRF-1030) announce the booking
  to the salon in MAX after commit — see
  :mod:`apps.booking.master_notify` for the addressing cascade — and
  (DRF-1066) confirm the booking to the CLIENT in chat, see
  :mod:`apps.booking.client_notify` for the anti-duplicate guards.
* ``booking.cancelled`` — flip proxy status to ``cancelled``, cancel
  pending reminders.
* ``booking.rescheduled`` (:func:`handle_booking_rescheduled`) —
  **temporary repo-local legacy compatibility contract**. Payload:
  ``new_start_at``/``old_start_at``/``rescheduled_by``. Update proxy
  ``start_at``/``end_at`` (preserving duration), re-peg reminders.
  Ordering is delivery-order + ``last_synced_event_id`` only — this
  contract carries no version.
* ``appointment.rescheduled`` (:func:`handle_appointment_rescheduled_canonical`)
  — **canonical cross-repo contract** (AYLA-DEC-0022, AYLA-DEC-0036).
  Different wire shape: DER ``version``/``previous_version``/
  ``revision_id``/``changed_fields``/``actor`` (required), optional
  ``starts_at``/``previous_starts_at``. NO ``new_start_at``/
  ``old_start_at``/``rescheduled_by``. Ordering is version-aware
  (``RemoteBookingProxy.last_applied_appointment_version``), not
  delivery order — see the handler docstring for the state machine.
  This is a SEPARATE handler from the legacy one; the two payload
  contracts are not interchangeable and must not be conflated.
* ``booking.completed`` — flip proxy status to ``completed``.

All handlers follow the canonical shape (see
``apps/eventbus/consumers/__init__.py``):

1. ``assert_envelope_tenant_authorized`` first — A3 mandate from PR
   #524 (tenant-spoof defense).
2. Side-effects inside the dispatcher's ``transaction.atomic``.
3. Idempotency at two layers: ``IngestDedupe`` (event_id) at the
   dispatcher + upsert-shaped writes here (``update_or_create`` on
   ``BookingReminder`` keyed by ``ayla_appointment_id`` + ``kind``).
4. PII rule §7 — never store free-text names/phones/emails locally;
   ``RemoteBookingProxy`` keeps IDs only.

### Handler registration

Module-level :func:`register` calls at the bottom — imported by
:mod:`apps.eventbus.apps.EventBusConfig.ready` so registry shape is
deterministic at every Django start.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal
from uuid import UUID

from django.conf import settings
from django.utils import timezone

from apps.booking.client_notify import (
    schedule_client_booking_confirmation,
    schedule_client_master_cancelled,
    was_confirmed_in_chat,
)
from apps.booking.completion import actor_from_event
from apps.booking.master_notify import (
    CHAT_ORIGIN_SOURCE,
    schedule_booking_attention_notification,
    schedule_booking_created_notification,
)
from apps.booking.models import BookingReminder, RemoteBookingProxy
from apps.booking.reminder_lookup import reminders_for_appointment
from apps.booking.reminder_words import reminder_still_true
from apps.booking.services.attribution import compute_assist_score, compute_billable
from apps.conversations.models import Conversation
from apps.eventbus.ingest_rejection import IngestRejection
from apps.events.services import emit as emit_internal_event
from apps.eventbus import vocabulary as V
from apps.eventbus.ingest_dispatcher import register
from apps.eventbus.ingest_envelope import IngestEnvelope
from apps.eventbus.ingest_tenancy import assert_envelope_tenant_authorized
from apps.eventbus.models import DomainEvent
from apps.eventbus.services import (
    emit_booking_attribution_assigned,
    emit_booking_created,
    new_correlation_id,
)
from apps.identity.models import BotUser
from apps.tenancy.models import Tenant


logger = logging.getLogger(__name__)


# Reminder schedule per event-contract.md §3.1 step 2: «typically 24h
# before start_at, 2h before start_at». Pair locks BookingReminder.Kind
# vocabulary to its offset.
_REMINDER_OFFSETS: Final[tuple[tuple[str, timedelta], ...]] = (
    (BookingReminder.Kind.DAY_BEFORE, timedelta(hours=24)),
    (BookingReminder.Kind.TWO_HOURS, timedelta(hours=2)),
)


# Booking lifecycle states that are advanced beyond the creation/bootstrap
# event. A stale ``booking.created`` (e.g. redelivery with a fresh event_id
# after the proxy has already been confirmed or cancelled) must NOT roll
# the proxy back to an earlier state. See #1147.
_CREATED_ADVANCED_STATUSES: Final[frozenset[str]] = frozenset(
    {
        RemoteBookingProxy.Status.CONFIRMED,
        RemoteBookingProxy.Status.CANCELLED,
        RemoteBookingProxy.Status.COMPLETED,
        RemoteBookingProxy.Status.NO_SHOW,
    }
)


# ── DRF-1110 / DRF-1103: the references a late ``booking.created`` may fill ──
#
# ``service_id`` and ``specialist_id`` are the only two columns on the proxy
# that are neither state nor schedule: they are opaque references to what was
# booked and with whom, and they never change over an appointment's life. No
# event after ``booking.created`` repeats them — that is stated on the model
# and is true of all seven handlers in this file — so ``booking.created`` is
# the ONLY event that can ever supply them.
#
# That matters because of who usually gets there first. The mirror row for a
# booking made in the dialog is written by ``execute_confirm``
# (``apps.skills.booking.tools._upsert_remote_booking_proxy``) before Ayla's
# event arrives, already CONFIRMED — so the first ``booking.created`` we see
# for it lands on an «advanced» row and the #1147 guard below returns without
# applying anything. Whatever that first writer could not fill stayed NULL
# for the life of the row, and the day board rendered a visit with no service
# name on it: DRF-1103, six of six bot bookings on the pilot.
#
# Refusing to roll a state machine backwards is right. Throwing away a
# reference the row does not have is not the same thing, and this is the
# difference:
#
#   * a state field can be stale — CONFIRMED must not become «created» again;
#   * a reference cannot. There is one service on the appointment, Ayla owns
#     it, and NULL is not an earlier value of it — it is the absence of one.
#
# So this fills a hole and never paints over anything: a column that already
# holds a value is left exactly as it is, including when it disagrees with
# the event. Deciding WHICH value wins would be a reconciliation policy, and
# this is not the place to invent one (the sweep DRF-1111 is).
#
# DRF-2172: ``price_amount`` is the third member of this family. It is the
# booking-time snapshot (``price_total``), carried by ``booking.created`` and
# by nothing after it, and the dialog path writes its mirror row without a
# price — so for the majority of real bookings this backfill is the ONLY
# way the price ever lands. Same rule: fill NULL, never overwrite.
_CREATED_REFERENCE_FIELDS: Final[tuple[str, ...]] = ("service_id", "specialist_id", "price_amount")


def _backfill_created_references(
    *,
    proxy: RemoteBookingProxy,
    appointment_id: UUID,
    service_uuid: UUID | None,
    specialist_uuid: UUID | None,
    envelope: Any,
    price_amount: Decimal | None = None,
) -> list[str]:
    """Fill NULL reference columns from a ``booking.created`` payload.

    Returns the field names actually written, for the log line.

    Each column is updated on its own statement, with ``__isnull=True`` in the
    WHERE clause rather than in Python. The read that produced ``proxy`` and
    the write are separate round trips, so a concurrent writer can fill the
    column in between; putting the emptiness test in the predicate makes the
    database settle it, and the loser of that race writes nothing instead of
    overwriting the winner. One statement per column so that a column somebody
    else just filled cannot block the other one.
    """
    filled: list[str] = []
    for field, value in (
        ("service_id", service_uuid),
        ("specialist_id", specialist_uuid),
        ("price_amount", price_amount),
    ):
        if value is None or getattr(proxy, field) is not None:
            continue
        updated = RemoteBookingProxy.all_tenants.filter(
            appointment_id=appointment_id, **{f"{field}__isnull": True}
        ).update(**{field: value})
        if updated:
            filled.append(field)
    if filled:
        logger.info(
            "eventbus.consumer.booking.created.references_backfilled "
            "appointment_id=%s fields=%s event_id=%s",
            appointment_id,
            ",".join(filled),
            envelope.event_id,
        )
    return filled


# Proxy states in which a ``booking.created`` must announce NOTHING.
# A stale creation event arriving after the appointment was cancelled,
# completed or marked no-show would otherwise page the salon with «🆕
# Новая запись» about a booking that is over. CONFIRMED is deliberately
# NOT here — it is the state the *dialog* booking path writes, and
# announcing that one is the whole point of DRF-1069.
_ANNOUNCEMENT_BLOCKED_STATUSES: Final[frozenset[str]] = frozenset(
    {
        RemoteBookingProxy.Status.CANCELLED,
        RemoteBookingProxy.Status.COMPLETED,
        RemoteBookingProxy.Status.NO_SHOW,
    }
)


class UnknownBookingStatusError(ValueError, IngestRejection):
    """``booking.created`` carried a status outside the closed enum.

    DRF-2302 — постоянный отказ: повтор того же статуса не исправит (422 + DLQ).
    """

    reason = "unknown_booking_status"


class BookingConfirmedPendingProxyError(ValueError):
    """``booking.confirmed`` arrived before the proxy exists."""


class BookingCancelledPendingProxyError(ValueError):
    """``booking.cancelled`` arrived before the proxy exists."""


def normalize_booking_created_status(raw_status: object) -> str:
    """Map producer booking.created status values to the BOT enum.

    Raises UnknownBookingStatusError for any value that is not a string
    or not one of the four contracted strings.
    """
    if not isinstance(raw_status, str):
        raise UnknownBookingStatusError(
            f"Unknown booking.created status type: {type(raw_status).__name__}"
        )

    mapping = {
        "awaiting_payment": RemoteBookingProxy.Status.PENDING_PAYMENT,
        "pending_payment": RemoteBookingProxy.Status.PENDING_PAYMENT,
        "confirmed": RemoteBookingProxy.Status.CONFIRMED,
        "tentative": RemoteBookingProxy.Status.TENTATIVE,
    }
    try:
        return mapping[raw_status]
    except KeyError as exc:
        raise UnknownBookingStatusError(f"Unknown booking.created status: {raw_status!r}") from exc


def _is_reminder_eligible(status: str) -> bool:
    """Reminders are only created for confirmed bookings."""
    return status == RemoteBookingProxy.Status.CONFIRMED


# ─── helpers ───────────────────────────────────────────────────────────────


def _parse_iso(value: str) -> dt.datetime:
    """Parse the envelope's ISO8601 timestamp into a tz-aware datetime.

    The envelope ``occurred_at`` is already validated by
    :mod:`apps.eventbus.ingest_envelope`, but the ``data.start_at`` /
    ``data.end_at`` fields are JSON strings — parse here.
    """
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _parse_price_total(data: dict[str, Any], *, appointment_id: Any) -> Decimal | None:
    """``data.price_total`` → Decimal, or ``None`` when absent / unreadable (DRF-2172).

    The contract (§3.1) sends a decimal string. A missing or malformed value
    must not fail the event — the booking itself matters more than its
    price tag — so it is logged and stored as NULL, which the surfaces
    render as «no price line», never as «0».
    """
    raw = data.get("price_total")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        logger.warning(
            "eventbus.consumer.booking.created.price_unreadable appointment_id=%s",
            appointment_id,
        )
        return None
    # Bounds: the column is numeric(10,2). Postgres raises DataError on
    # overflow inside get_or_create — that would fail the whole event, which
    # this parser exists to prevent (sqlite in tests would not notice).
    if not value.is_finite() or value < 0 or value >= Decimal("1e8"):
        logger.warning(
            "eventbus.consumer.booking.created.price_unreadable appointment_id=%s",
            appointment_id,
        )
        return None
    value = value.quantize(Decimal("0.01"))
    return value.copy_abs() if value.is_zero() else value  # «-0.00» → «0.00»


def _resolve_bot_user(*, user_id: UUID, tenant: Tenant) -> BotUser | None:
    """Look up the channel-side ``BotUser`` for an Ayla canonical user.

    Returns ``None`` when no BotUser is linked yet — e.g. customer
    has a profile in Ayla mobile but never opened the bot. Caller
    handles the None branch (proxy still written, reminders skipped).

    ### Why ``.order_by("-last_seen")`` (Round-5 F-Adv3)

    ``(tenant, ayla_user_id)`` is NOT unique: a single Ayla user can
    have multiple ``BotUser`` rows under one tenant (one per channel —
    MAX, Telegram, etc.). Without an explicit ordering Postgres
    returns an arbitrary row, which makes reminder routing
    non-deterministic. Pin to the most-recently-active channel — that
    matches user expectation ("send the reminder where I last opened
    the bot") and aligns with the model's default ``ordering =
    ["-last_seen"]`` (apps/identity/models.py:169).

    ### Why the second sort key (DRF-1653)

    The paragraph above was right about the defect and half-right about the
    cure. ``-last_seen`` removes arbitrariness only while the values differ.
    ``last_seen`` is ``auto_now=True``, so two rows touched in the same clock
    tick hold the identical value — and this query's filter is
    ``(tenant, ayla_user_id)``, which the model does **not** make unique. Ties
    here are not a corner case; multiple channels for one Ayla user is the
    stated reason the ordering exists at all.

    On a tie Postgres is free to return either row, and free to return a
    different one next time: an ``UPDATE`` relocates a row within the heap.
    So the reminder could go to MAX today and Telegram tomorrow with nothing
    having changed.

    ``pk`` decides the tie. It claims nothing about which channel is better —
    recency is still the rule, and this only says what happens when recency
    has no opinion. Removing it restores the non-determinism the docstring
    above promises to have removed.
    """
    return (
        BotUser.all_tenants.filter(tenant=tenant, ayla_user_id=user_id)
        .order_by("-last_seen", "pk")
        .first()
    )


def _fill_client_name_from_ayla(*, bot_user: BotUser, appointment_id: UUID) -> None:
    """Blank-fill ``display_name`` of the booking's client from Ayla.

    ### Why

    A client who books a master of ANOTHER tenant from the global bot gets a
    fresh per-tenant ``BotUser`` (``apps.orchestrator.handoff``), copied from
    the global row — which carries no name. The master surface names a client
    by ``client_name`` → ``display_name`` → «Гость»
    (``apps.master_api.services.visit_source``), so the master saw «Гость»
    for a person whose name Ayla knows.

    ### What

    Only when BOTH name fields are blank and the row is linked to an Ayla
    user: fetch the profile per event-contract §7.4 — the same call and the
    same two-field closed shape the ``user.profile.updated`` consumer uses
    (§3.12: ``display_name`` only, never phone or email) — and write
    ``display_name`` under a conditional ``UPDATE … WHERE`` both names are
    still blank, so a value written meanwhile is never painted over.

    ### Best-effort

    A name is cosmetic; the booking is not. Any fetch failure is logged with
    ids only and swallowed: dead-lettering ``booking.created`` over a name
    would silence the master notification, the reminders and the mirror —
    exactly what this event exists to deliver. The next booking (or a
    ``user.profile.updated``) fills it later.
    """
    if bot_user.ayla_user_id is None:
        return
    if (bot_user.client_name or "").strip() or (bot_user.display_name or "").strip():
        return

    # No Ayla REST configured (tests, a bare dev box): nothing to ask, and
    # not a failure worth a warning on every booking.
    if not getattr(settings, "AYLA_BASE_URL", "") or not getattr(
        settings, "AYLA_INTERNAL_API_TOKEN", ""
    ):
        return

    from apps.integrations.ayla.profile_client import fetch_profile_fields
    from apps.integrations.ayla.user_proxy import external_user_id_for

    try:
        profile = fetch_profile_fields(
            bot_user.ayla_user_id, on_behalf_of=external_user_id_for(bot_user)
        )
    except Exception as exc:  # noqa: BLE001 — best-effort, see docstring
        logger.warning(
            "eventbus.consumer.booking.created.client_name_fetch_failed "
            "appointment_id=%s bot_user_id=%s error=%s",
            appointment_id,
            bot_user.pk,
            type(exc).__name__,
        )
        return

    name = (profile.display_name or "").strip()[
        : BotUser._meta.get_field("display_name").max_length
    ]
    if not name:
        return
    filled = BotUser.all_tenants.filter(pk=bot_user.pk, display_name="", client_name="").update(
        display_name=name
    )
    if filled:
        bot_user.display_name = name
        logger.info(
            "eventbus.consumer.booking.created.client_name_filled appointment_id=%s bot_user_id=%s",
            appointment_id,
            bot_user.pk,
        )


def _applied_event_marks(envelope: IngestEnvelope) -> dict[str, Any]:
    """Отметка применённого события — ОДНА на все пути, пишущие зеркало (DRF-2537).

    Какое событие канона применено последним и когда канон его выпустил.
    Каждый путь, который пишет ``last_synced_event_id``, пишет её целиком
    через эту функцию: отдельная копия трёх полей в одном из путей однажды
    разошлась бы молча, и узел на этот путь это ловит.

    Это не свежесть: пропущенное (мёртвое) событие отметку не сдвигает.
    """
    return {
        "last_synced_event_id": envelope.event_id,
        "last_applied_event_name": envelope.event_name,
        "last_applied_event_at": envelope.occurred_at,
    }


def _assert_proxy_tenant(
    *,
    proxy: RemoteBookingProxy | None,
    expected_tenant: Tenant,
    envelope: IngestEnvelope,
) -> None:
    """Raise if the proxy's tenant doesn't match the envelope's tenant.

    Per Round-5 F-Adv1 (cross-tenant takeover, MUST_FIX_PRE_MERGE):
    ``appointment_id`` is a global Ayla UUID. Without this guard a
    malicious or compromised publisher could spoof an event with
    ``tenant_id=B`` + ``appointment_id=X`` (where X legitimately
    belongs to tenant A) — ``assert_envelope_tenant_authorized``
    would pass (B↔user is a real relationship) and the handler
    would mutate A's cached row.

    The guard fires AFTER the envelope-level tenant assertion: it
    catches the legitimate-tenant-spoofing-another-tenant's-PK case
    that envelope auth can't see.

    Raises ``TenantAuthorizationError`` so the event dead-letters
    instead of marking-processed silently — operator must see this.
    """
    if proxy is None:
        return
    if proxy.tenant_id != expected_tenant.id:
        from apps.eventbus.ingest_tenancy import TenantRejectedError

        logger.error(
            "eventbus.consumer.booking.cross_tenant_spoof_blocked "
            "appointment_id=%s envelope_tenant=%s proxy_tenant=%s event_id=%s",
            proxy.appointment_id,
            expected_tenant.id,
            proxy.tenant_id,
            envelope.event_id,
        )
        # DRF-2302 — повтор не сделает запись своей: 422 + DLQ, а ERROR-строка
        # выше остаётся сигналом оператору.
        raise TenantRejectedError(
            f"appointment_id {proxy.appointment_id} belongs to tenant "
            f"{proxy.tenant_id}; envelope claims tenant {expected_tenant.id}",
            reason="cross_tenant_appointment",
        )


def _resolve_tenant(tenant_id: str | None) -> Tenant | None:
    if not tenant_id:
        return None
    return Tenant.objects.filter(id=tenant_id).first()


def _schedule_reminders(
    *,
    tenant: Tenant,
    bot_user: BotUser,
    appointment_id: UUID,
    start_at: dt.datetime,
    only_kinds: Collection[str] | None = None,
    master_name: str = "",
    service_name: str = "",
) -> None:
    """Upsert T-24h and T-2h reminders for an Ayla booking.

    Idempotent via the partial unique constraint
    ``unique_ayla_booking_reminder(ayla_appointment_id, kind)``:
    re-delivery of ``booking.created`` rewrites the same two rows.

    ``status`` and ``scheduled_at`` live in ``create_defaults`` so a
    late ``booking.confirmed`` (different ``event_id``) does not reset
    an already-sent reminder back to ``PENDING``.

    New reminders are only created when their computed ``scheduled_at``
    is in the future. A late confirmation (or a reminder offset already
    passed) must not insert a PENDING row that the dispatcher would send
    immediately — see #1146.

    ``only_kinds`` / ``master_name`` / ``service_name`` are for
    :func:`_reschedule_reminders` (#1148), which fills in a kind the visit
    never had: the rows it does have keep their addressee, and the new one
    takes the names from them.
    """
    chat_id = getattr(bot_user, "chat_id", "") or ""
    if not chat_id:
        logger.info(
            "eventbus.consumer.booking.skip_reminders_no_chat appointment_id=%s",
            appointment_id,
        )
        return

    now = timezone.now()
    for kind, offset in _REMINDER_OFFSETS:
        if only_kinds is not None and kind not in only_kinds:
            continue
        scheduled_at = start_at - offset
        if scheduled_at <= now:
            # #1146: do not create (or resurrect) a reminder whose send
            # time has already passed.
            logger.info(
                "eventbus.consumer.booking.skip_backdated_reminder "
                "appointment_id=%s kind=%s scheduled_at=%s now=%s",
                appointment_id,
                kind,
                scheduled_at.isoformat(),
                now.isoformat(),
            )
            continue

        # DRF-2586: запись, сделанная в диалоге ДО этой правки, держит свои
        # напоминания в ``yclients_record_id`` (UUID строкой). Новая строка
        # здесь была бы вторым набором того же визита — человек получил бы
        # напоминание дважды (на пилоте 13 пар, 4 доставлены обеими). Новые
        # записи диалога пишут тем же ключом, что и здесь, и двойника
        # исключает уникальный индекс; эта проверка — только для старых строк.
        if (
            reminders_for_appointment(appointment_id)
            .filter(kind=kind, ayla_appointment_id__isnull=True)
            .exists()
        ):
            logger.info(
                "eventbus.consumer.booking.skip_reminder_dialog_owns appointment_id=%s kind=%s",
                appointment_id,
                kind,
            )
            continue

        # ``defaults`` are applied on UPDATE; ``create_defaults`` are
        # applied on INSERT. Keeping ``status``/``scheduled_at`` out of
        # ``defaults`` prevents a late/redelivered event from resurrecting
        # an already-sent reminder back to PENDING.
        common_defaults = {
            "bot_user": bot_user,
            # F-Fri1: write NULL (not "") so the legacy
            # unique_together (yclients_record_id, kind) doesn't
            # collide across multiple Ayla appointments.
            "yclients_record_id": None,
            "chat_id": chat_id,
        }
        BookingReminder.all_tenants.update_or_create(
            ayla_appointment_id=appointment_id,
            tenant=tenant,  # F-Adv2: tenant scopes the partial unique key
            kind=kind,
            defaults=common_defaults,
            create_defaults={
                **common_defaults,
                "status": BookingReminder.Status.PENDING,
                "scheduled_at": scheduled_at,
                # DRF-2586: время визита — только при создании, как и
                # ``scheduled_at``. Строка теперь общая с диалогом, и опоздавшее
                # или повторное событие с прежним ``start_at`` вернуло бы
                # ``visit_at`` к старому времени после переноса в диалоге, при
                # новом ``scheduled_at``. Перенос по событию делает
                # ``_reschedule_reminders``.
                "visit_at": start_at,
                # Only on INSERT (DRF-2586): the dialog writes the same row
                # with the names snapshot, and an event must not blank it.
                "master_name": master_name,
                "service_name": service_name,
            },
        )


def _cancel_reminders(*, appointment_id: UUID) -> None:
    """Cancel all PENDING reminders for the appointment. Idempotent.

    Per §3.2 step 2: «cancelling already-cancelled reminders MUST NOT
    error». ORM update on a filter is naturally idempotent — 0 rows
    matched is not an error.

    DRF-1144: the filter goes through
    :func:`apps.booking.reminder_lookup.reminders_for_appointment` rather than
    matching ``ayla_appointment_id`` directly. A booking made in the bot's own
    dialog schedules its reminders through the R1 factory, which parks the
    Ayla appointment UUID in ``yclients_record_id`` and leaves
    ``ayla_appointment_id`` NULL — so the old predicate matched **zero rows**
    for the product's main booking path, and a cancellation left the reminders
    PENDING for the beat to send.
    """
    reminders_for_appointment(appointment_id).filter(
        status=BookingReminder.Status.PENDING,
    ).update(status=BookingReminder.Status.CANCELLED)


def _reschedule_reminders(
    *,
    tenant: Tenant,
    bot_user: BotUser | None,
    appointment_id: UUID,
    new_start_at: dt.datetime,
    mirror_status: str,
    moved_by_client: bool,
) -> None:
    """Point the visit's reminders at a new ``start_at``. Idempotent (#1148).

    Until #1148 only ``PENDING`` rows moved. A reminder that had already gone
    out kept its status and its old ``visit_at``, and three readers believed
    it: nobody was reminded of the new date, the escalation told the manager
    about the old one, and the after-visit message was picked by the old one.

    What happens to a row is decided by :func:`_status_after_reschedule`; its
    ``visit_at`` and ``scheduled_at`` follow the visit whatever the status.

    * **The same time is not a move.** A row already about ``new_start_at``
      is left alone, sent or not. That is the idempotency key: a
      redelivery, an event that changed only the master, or the event that
      trails a reschedule made in the dialog (which has armed the rows
      itself, DRF-2586) must neither repeat a reminder nor close one the
      person is about to answer.
    * **Two rows of one kind** — bookings older than DRF-2586 can hold one in
      each identity column (DRF-1144). One is kept, the dialog's, as
      ``create_reminders_for_ayla_appointment`` does; the twin is closed so
      the person is not told twice.
    * **A kind the visit never had** (booked or confirmed too late for it,
      #1146) is created once the new date leaves room for it.

    ``mirror_status`` gates arming and creating only: a late event must not
    revive the reminders of a visit that is cancelled or not yet paid for.

    ``tenant`` scopes the rows: the unique index allows the same appointment
    id under two tenants.
    """
    now = timezone.now()
    armable = _is_reminder_eligible(mirror_status)
    rows = list(
        reminders_for_appointment(appointment_id)
        .filter(tenant=tenant)
        .select_for_update()
        .order_by("pk")
    )

    missing: list[str] = []
    for kind, offset in _REMINDER_OFFSETS:
        of_kind = [row for row in rows if row.kind == kind]
        if not of_kind:
            missing.append(kind)
            continue
        kept = next((row for row in of_kind if row.ayla_appointment_id is None), of_kind[0])
        for row in of_kind:
            is_twin = row is not kept
            unsent_twin = is_twin and row.status == BookingReminder.Status.PENDING
            if row.visit_at == new_start_at and not unsent_twin:
                continue
            status = _status_after_reschedule(
                row,
                tenant=tenant,
                new_start_at=new_start_at,
                scheduled_at=new_start_at - offset,
                now=now,
                is_twin=is_twin,
                armable=armable,
                moved_by_client=moved_by_client,
            )
            fields: dict[str, Any] = {
                "status": status,
                "visit_at": new_start_at,
                "scheduled_at": new_start_at - offset,
            }
            if status == BookingReminder.Status.PENDING:
                # The answer was about the old time. ``sent_at`` stays: it says
                # the person has heard from this row, which
                # :func:`_status_after_reschedule` needs if the visit moves back.
                fields["replied_at"] = None
            BookingReminder.all_tenants.filter(pk=row.pk).update(**fields)

    # The visit's other reminder already has an addressee; only a visit with no
    # reminders at all goes by who opened the bot last.
    addressee = rows[0].bot_user if rows else bot_user
    if missing and armable and addressee is not None:
        named = next((row for row in rows if row.master_name or row.service_name), None)
        _schedule_reminders(
            tenant=tenant,
            bot_user=addressee,
            appointment_id=appointment_id,
            start_at=new_start_at,
            only_kinds=missing,
            master_name=named.master_name if named else "",
            service_name=named.service_name if named else "",
        )


def _status_after_reschedule(
    row: BookingReminder,
    *,
    tenant: Tenant,
    new_start_at: dt.datetime,
    scheduled_at: dt.datetime,
    now: dt.datetime,
    is_twin: bool,
    armable: bool,
    moved_by_client: bool,
) -> str:
    """The status a reminder takes when its visit moves to ``new_start_at``.

    There is still time to remind → ``PENDING``, whatever became of the
    reminder about the old date.

    The moment to remind has passed:

    * waiting for an answer, or answered → closed. Question and answer were
      about the old time; left open, the row would have the manager chase the
      client, or show «подтвердил» against a time nobody confirmed. (Once the
      row goes out again about a later date, the buttons of both messages act
      on it — they carry the row's id, not the time. Same as a reschedule made
      in the dialog.)
    * never sent (``PENDING``) → still goes out on the next tick, while its
      words are true (:func:`reminder_still_true`) and the person has not
      heard from the row yet. Nothing else in MAX tells the client that the
      salon moved the visit (``notifications/delivery_routes.py`` in the
      catalog), so dropping it would be silence. A client who moved it
      themselves knows, and gets no echo — as in the dialog.
    * anything else is settled and stays as it is.
    """
    status = BookingReminder.Status
    if is_twin:
        waiting = row.status in (status.PENDING, status.SENT_NO_REPLY)
        return status.STALE_DROPPED if waiting else row.status

    if scheduled_at > now and (armable or row.status == status.PENDING):
        return status.PENDING

    if row.status in (status.SENT_NO_REPLY, status.CONFIRMED, status.RESCHEDULE_REQUESTED):
        return status.STALE_DROPPED

    if row.status == status.PENDING:
        worth_sending = (
            not moved_by_client
            and row.sent_at is None
            and reminder_still_true(kind=row.kind, visit_at=new_start_at, tenant=tenant, now=now)
        )
        return status.PENDING if worth_sending else status.STALE_DROPPED

    return row.status


def _touch_conversation_last_booking(
    *,
    bot_user: BotUser,
    tenant: Tenant,
    last_booking_at: dt.datetime,
) -> None:
    """Ensure a ``Conversation`` row exists for ``(bot_user, tenant)`` and
    set its ``last_booking_at``. Per event-contract.md §3.1 step 4.

    Idempotent via ``update_or_create``: re-delivery refreshes the
    timestamp to the latest event's value (always safe — same value
    on retry, newer value on legitimate reschedule).
    """
    Conversation.all_tenants.update_or_create(
        tenant=tenant,
        bot_user=bot_user,
        defaults={"last_booking_at": last_booking_at},
    )


# ─── announcements (DRF-1030 / DRF-1066 / DRF-1069) ────────────────────────


_AnnouncementSlot = Literal["salon_notified_at", "client_notified_at"]


def _claim_announcement(*, tenant: Tenant, appointment_id: UUID, slot: _AnnouncementSlot) -> bool:
    """Take the one-shot announcement slot for this appointment.

    ``UPDATE … SET <slot> = now() WHERE appointment_id = … AND <slot>
    IS NULL`` — the claim and the test are one statement, so it is
    atomic against a concurrent delivery of the same appointment
    (the second transaction blocks on the row lock and then matches
    zero rows). Returns True to exactly one caller, ever.

    Scoped by ``tenant`` as well as by the appointment PK. Both call
    sites have already run ``_assert_proxy_tenant``, so this cannot
    change an outcome today; it is here so the claim is provably
    tenant-safe *on its own* and a future caller cannot make it
    otherwise by forgetting the assertion.

    Records the claim, not the delivery: the sends are best-effort and
    may still reach nobody. That is the intended trade — the failure
    mode of a taken-but-undelivered claim is one missing message, the
    failure mode of the reverse is telling a salon twice.

    ### Why this replaces the ``created`` flag (DRF-1069)

    Until this landed, both announcements were gated on
    ``get_or_create``'s ``created`` — «we inserted the mirror row», read
    as «this appointment is new to us». The two are not the same
    statement, because this handler is **not** the only writer of
    :class:`~apps.booking.models.RemoteBookingProxy`: the conversational
    booking path writes the mirror itself
    (``apps.skills.booking.tools._upsert_remote_booking_proxy``, inside
    ``execute_confirm``) *before* Ayla's event reaches us. So every
    booking made in the dialog — the product's main path — arrived here
    as an update, and **the salon was never told about it** (verified on
    the pilot 14.08: bookings that hour, salon notifications zero).

    The claim says only what it means: «has anyone announced this
    appointment yet». It is insert-agnostic, so a row someone else
    wrote is announced exactly once; it is durable, so re-delivery under
    a fresh ``event_id`` finds it taken; and it is transactional, so a
    rolled-back ingest releases it and announces nothing.

    Separating *that* question from «did this booking come from our own
    chat» — the other meaning ``created`` was silently carrying — leaves
    the second one to an explicit origin marker,
    :func:`~apps.booking.client_notify.was_confirmed_in_chat`, which is
    what the client-facing side actually needs.

    Mirror rows written before the columns existed are claimed by
    migration ``booking.0018`` for the same reason: NULL means «free»,
    and history must not become announceable the moment the feature
    ships.
    """

    return (
        RemoteBookingProxy.all_tenants.filter(
            appointment_id=appointment_id,
            tenant=tenant,
            **{f"{slot}__isnull": True},
        ).update(**{slot: timezone.now()})
        == 1
    )


def _announce_booking_created(
    *,
    tenant: Tenant,
    bot_user: BotUser | None,
    appointment_id: UUID,
    start_at: dt.datetime,
    specialist_id: UUID | None,
    service_id: UUID | None,
    raw_source: str,
    status: str,
) -> None:
    """Queue the after-commit announcements for a newly-seen booking.

    Two audiences, two independent questions:

    * **The salon** (DRF-1030) is told about *every* new booking,
      whatever surface made it — that is the DRF-1069 fix. The only gate
      is the claim: one appointment, one announcement.
    * **The client** (DRF-1066) is told only when the booking is already
      ``confirmed`` (with prepayment «вы записаны» would be untrue until
      :func:`handle_booking_confirmed`) **and** the booking did not come
      from the dialog, where ``execute_confirm`` has already replied
      «Готово! Записала.». That second condition is now read from the
      explicit chat-origin marker instead of being inferred from the
      insert. :mod:`apps.booking.client_notify` re-checks it inside the
      callback as well — defence in depth, and it sees the latest
      committed state.

    A chat-origin booking leaves ``client_notified_at`` NULL rather
    than claiming it silently: the column records what *this* channel
    sent, and the dialog reply is not this channel's. The origin marker
    is durable and appointment-keyed, so it — not the column — is what
    keeps every later call site quiet, and it keeps working even if the
    marker lookup is the thing that fails (it answers «already told» on
    error).

    Chat origin also fixes the salon message's own «Источник:» line: the
    event cannot carry it (the bot does not pass a ``source`` through
    ``provider.create_record``, and ``RemoteBookingProxy.Source`` has no
    bot value at all), so local knowledge substitutes it.

    Nothing here sends anything — both callees register
    ``transaction.on_commit`` callbacks.
    """

    if status in _ANNOUNCEMENT_BLOCKED_STATUSES:
        # A stale creation event for an appointment that is already
        # over. Announcing «новая запись» here would be worse than
        # silence, and the claim is left free on purpose: nothing was
        # announced, so nothing is recorded as announced.
        logger.info(
            "eventbus.consumer.booking.created.announcement_skipped_terminal "
            "appointment_id=%s status=%s",
            appointment_id,
            status,
        )
        return

    chat_origin = was_confirmed_in_chat(tenant=tenant, appointment_id=appointment_id)

    if _claim_announcement(tenant=tenant, appointment_id=appointment_id, slot="salon_notified_at"):
        schedule_booking_created_notification(
            tenant=tenant,
            appointment_id=appointment_id,
            start_at=start_at,
            specialist_id=specialist_id,
            service_id=service_id,
            raw_source=CHAT_ORIGIN_SOURCE if chat_origin else raw_source,
        )
    else:
        # Not a defect — someone already took this appointment's salon
        # slot. Logged because «the salon was not told» is precisely the
        # state DRF-1069 exists to make visible: an operator looking at
        # a missing notification must be able to tell «already
        # announced» from «announced by nobody».
        logger.info(
            "eventbus.consumer.booking.created.salon_announcement_already_claimed "
            "appointment_id=%s",
            appointment_id,
        )

    if chat_origin:
        logger.info(
            "eventbus.consumer.booking.created.client_confirmation_skipped_chat_origin "
            "appointment_id=%s — booked in the dialog, execute_confirm already replied there",
            appointment_id,
        )
        return

    if status != RemoteBookingProxy.Status.CONFIRMED:
        return

    if _claim_announcement(tenant=tenant, appointment_id=appointment_id, slot="client_notified_at"):
        schedule_client_booking_confirmation(
            tenant=tenant,
            bot_user=bot_user,
            appointment_id=appointment_id,
            start_at=start_at,
            specialist_id=specialist_id,
            service_id=service_id,
        )


# ── DRF-1140: internal domain-bus emit from the real creation path ─────────
#
# Under ``BOOKING_VIA_AYLA_REST`` the Ayla-first create surfaces (Mini App,
# admin console) never write ``BookingRequest`` — the post_save receiver in
# :mod:`apps.eventbus.signals` therefore never fires for them, and the
# internal dot-notation bus saw zero ``booking.created`` /
# ``booking.attribution.assigned``: an empty audit journal and zeroed
# attribution / ``billable``. THIS handler is the path every Ayla booking
# actually passes through, so on that mode it owns the emit.
#
# Mode split (no doubles): flag OFF the post_save receiver owns the emit
# and this function is a no-op; flag ON the receiver stays silent (see
# ``signals._emit_booking_lifecycle_events``) and this function emits —
# from BOTH exits of the proxy upsert, because a dialog booking lands on
# the advanced-state no-op branch (``execute_confirm`` wrote the mirror
# CONFIRMED before Ayla's event arrived).
#
# Idempotency is keyed on the canonical appointment id, not the envelope's
# ``event_id``: Ayla's redelivery re-mints ``event_id``, which the ingest
# dedupe ledger cannot catch. Same-transaction semantics (the dispatcher's
# ``transaction.atomic``) cover the crash-before-commit case.

_INGEST_SOURCE_TO_BOOKING_SOURCE: Final[dict[str, str]] = {
    # Mini App — flag-OFF parity: ``create_customer_booking`` hard-codes
    # ``ai_direct`` for the same surface.
    "mobile_app": "ai_direct",
    # Bot dialog — pilot fact (DRF-1110 sweep, 22.08): all six bot
    # bookings round-tripped with ``source='automation'``.
    "automation": "ai_direct",
    "admin_console": "human_direct",
    "yclients_sync": "external",
}


def _booking_via_ayla_rest() -> bool:
    """True when bookings are written Ayla-first (ADR-0009 flag)."""

    return bool(getattr(settings, "BOOKING_VIA_AYLA_REST", False))


def _emit_domain_booking_created_pair(
    *,
    envelope: IngestEnvelope,
    tenant: Tenant,
    appointment_id: UUID,
    status: str,
    raw_source: str,
    service_uuid: UUID | None,
    specialist_uuid: UUID | None,
) -> None:
    """Re-emit ``booking.created`` + ``booking.attribution.assigned`` onto
    the internal bus (DRF-1140) — once per appointment, flag ON only."""

    if not _booking_via_ayla_rest():
        return

    booking_id = str(appointment_id)

    # Chat origin is the durable local proof of ai_direct; the wire
    # ``source`` cannot distinguish surfaces by itself (the bot does not
    # pass a source through ``provider.create_record``).
    if was_confirmed_in_chat(tenant=tenant, appointment_id=appointment_id):
        booking_source = "ai_direct"
    else:
        # Ambiguity resolves towards ``external`` — undercharging is the
        # safe direction for a finance-facing field.
        booking_source = _INGEST_SOURCE_TO_BOOKING_SOURCE.get(raw_source, "external")
    billable, billing_reason = compute_billable(booking_source=booking_source, status=status)
    correlation_id = envelope.correlation_id or new_correlation_id()
    # The ingest event id rides in metadata: causation_id is a
    # 26-char ULID column and Ayla's uuid4 event ids (36 chars, #1058)
    # would overflow it.
    metadata = {"ingest_event_id": envelope.event_id}

    # Dedup + try/except are PER EVENT (PR #1286 review): the two emits
    # used to share one try, so a swallowed failure of the second left the
    # first one's row behind — and the pair-level dedup then skipped the
    # retry forever, silently losing attribution/billable, the very data
    # DRF-1140 exists to deliver. A partially-emitted appointment is now
    # completed on the next pass instead of being mistaken for a done one.
    #
    # ACCEPTED RISK (окно DRF-1299, согласовано с главным окном 25.08):
    # the exists()→emit() check-then-insert is not atomic, and the ingest
    # dispatcher runs a ThreadPoolExecutor, so two workers racing the same
    # appointment's redelivery can both pass exists() and emit a duplicate
    # domain event. Left unfixed deliberately: DomainEvent is an audit log
    # where a rare, visible duplicate is harmless, while atomicity would
    # cost a unique constraint over a JSON payload field. Do not "fix"
    # this without re-opening that decision.
    if DomainEvent.objects.filter(
        event_name=V.BOOKING_CREATED, data__booking_id=booking_id
    ).exists():
        logger.info(
            "eventbus.consumer.booking.created.domain_emit_skipped_duplicate "
            "event=booking.created appointment_id=%s",
            appointment_id,
        )
    else:
        try:
            emit_booking_created(
                booking_id=booking_id,
                customer_id=str(envelope.user_id or ""),
                service_id=str(service_uuid) if service_uuid else "",
                slot_start=envelope.data["start_at"],
                slot_end=envelope.data.get("end_at", ""),
                booking_source=booking_source,
                master_id=str(specialist_uuid) if specialist_uuid else "",
                tenant=tenant,
                correlation_id=correlation_id,
                occurred_at=envelope.occurred_at,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 — telemetry must never break the consumer
            logger.exception(
                "eventbus.consumer.booking.created.domain_emit_failed "
                "event=booking.created appointment_id=%s",
                appointment_id,
            )

    if DomainEvent.objects.filter(
        event_name=V.BOOKING_ATTRIBUTION_ASSIGNED, data__booking_id=booking_id
    ).exists():
        logger.info(
            "eventbus.consumer.booking.created.domain_emit_skipped_duplicate "
            "event=booking.attribution.assigned appointment_id=%s",
            appointment_id,
        )
    else:
        try:
            emit_booking_attribution_assigned(
                booking_id=booking_id,
                booking_source=booking_source,
                ai_assist_score=float(compute_assist_score(booking_source=booking_source)),
                billable=billable,
                billing_reason=billing_reason,
                attribution_metadata={"source": raw_source},
                tenant=tenant,
                correlation_id=correlation_id,
                occurred_at=envelope.occurred_at,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 — telemetry must never break the consumer
            logger.exception(
                "eventbus.consumer.booking.created.domain_emit_failed "
                "event=booking.attribution.assigned appointment_id=%s",
                appointment_id,
            )


# ─── handlers ──────────────────────────────────────────────────────────────


def _notes_appointment_version(handler: Any) -> Any:
    """After ``handler`` succeeds, raise the mirror's ``appointment_version``.

    DRF-2785. The catalog puts ``data.version`` on ``booking.created`` and on
    both reschedule events; the master's actions send it back as
    ``expected_version``. Written here, not inside each handler, because those
    handlers have many exits (replay skip, advanced state, …) and the version
    is a fact about the event, not about which branch ran.

    Only ever raised (``UPDATE … WHERE version IS NULL OR version < v``): a
    late or replayed event can never lower it. Scoped to the envelope's
    tenant, after the handler's own tenant guard has passed — a raising
    handler never gets here. An event without ``version`` (an older catalog)
    leaves the field as it was.
    """

    import functools

    @functools.wraps(handler)
    def wrapped(envelope: IngestEnvelope) -> None:
        handler(envelope)
        data = envelope.data if isinstance(envelope.data, dict) else {}
        raw = data.get("version")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            return
        if envelope.tenant_id is None:
            return
        try:
            appointment_id = UUID(str(data.get("appointment_id")))
        except ValueError:
            return
        from django.db.models import Q

        RemoteBookingProxy.all_tenants.filter(
            appointment_id=appointment_id, tenant_id=envelope.tenant_id
        ).filter(Q(appointment_version__isnull=True) | Q(appointment_version__lt=raw)).update(
            appointment_version=raw
        )

    return wrapped


@_notes_appointment_version
def handle_booking_created(envelope: IngestEnvelope) -> None:
    """``booking.created`` — event-contract.md §3.1.

    Steps:
      1. Verify tenant authorization (A3 mandate).
      2. Upsert RemoteBookingProxy keyed by appointment_id.
      3. Schedule T-24h + T-2h reminders (idempotent).
      4. Emit internal ``booking_created`` event for analytics fan-out.
      5. Set Conversation.last_booking_at = data.start_at.
      6. DRF-1030 / DRF-1069 — queue the salon-facing MAX notification
         for after commit, once per appointment, **whatever surface
         created it** — including the bot's own dialog, whose mirror
         write used to make this handler treat the booking as already
         known and stay silent.
      7. DRF-1066 — queue the client-facing «вы записаны» confirmation
         for after commit, for an appointment that is already
         ``confirmed`` and did NOT come from the dialog (there the
         customer has already been answered). Awaiting-payment bookings
         are announced on the transition instead
         (:func:`handle_booking_confirmed`).

    Steps 6–7 live in :func:`_announce_booking_created` and are reached
    from BOTH exits of the proxy upsert — including the
    advanced-state no-op, which is precisely where a dialog booking
    lands.
    """
    assert_envelope_tenant_authorized(envelope)

    data = envelope.data
    appointment_id = UUID(data["appointment_id"])

    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        logger.warning(
            "eventbus.consumer.booking.created.unknown_tenant tenant_id=%s",
            envelope.tenant_id,
        )
        return

    start_at = _parse_iso(data["start_at"])
    end_at = _parse_iso(data["end_at"])

    # Validate/normalize the producer status before doing any lookup work.
    # An unknown status raises early, leaving no side-effects behind.
    raw_status = data.get("status")
    normalized_status = normalize_booking_created_status(raw_status)

    if raw_status != normalized_status:
        logger.info(
            "eventbus.consumer.booking.created.status_normalized "
            "event_id=%s appointment_id=%s tenant_id=%s raw_status=%s normalized_status=%s",
            envelope.event_id,
            data.get("appointment_id"),
            envelope.tenant_id,
            raw_status,
            normalized_status,
        )

    # Resolve channel-side BotUser so we know whether the proxy is
    # linked or orphan before the upsert fires.
    bot_user = _resolve_bot_user(user_id=UUID(envelope.require_user_id()), tenant=tenant)

    # The master sees the client by this row's name — fill it before
    # anything announces the booking (see the helper).
    if bot_user is not None:
        _fill_client_name_from_ayla(bot_user=bot_user, appointment_id=appointment_id)

    service_uuid = UUID(data["service_id"]) if data.get("service_id") else None
    specialist_uuid = UUID(data["specialist_id"]) if data.get("specialist_id") else None
    raw_source = data.get("source", "")

    # DRF-2172 — the booking-time price snapshot. Later events never carry it;
    # a later booking.created may only FILL a NULL, never overwrite (see
    # _backfill_created_references) — a salon price change cannot rewrite
    # what was agreed.
    price_amount = _parse_price_total(data, appointment_id=appointment_id)

    create_defaults = {
        "tenant": tenant,
        "bot_user": bot_user,  # may be None — orphan proxy
        "start_at": start_at,
        "end_at": end_at,
        "status": normalized_status,
        "source": raw_source,
        "service_id": service_uuid,
        "specialist_id": specialist_uuid,
        "price_amount": price_amount,
        **_applied_event_marks(envelope),
    }

    # Round-6 Path B: delegate the race-safe INSERT-or-GET to Django.
    # ``get_or_create`` internally wraps the INSERT in a savepoint and
    # re-SELECTs on IntegrityError — closes N-Adv1 (TOCTOU race) and
    # N-Adv6-1 (broad except) by NOT writing manual transaction code.
    # Non-PK IntegrityErrors (FK/NOT-NULL/CHECK) propagate because
    # Django re-raises if re-SELECT finds nothing. See
    # ``django.db.models.query.QuerySet.get_or_create`` (Django ≥4).
    proxy, created = RemoteBookingProxy.all_tenants.get_or_create(
        appointment_id=appointment_id,
        defaults=create_defaults,
    )

    if not created:
        # Existing row. N-Adv2 tenant guard FIRST, then short-circuit,
        # then update. ``tenant`` is deliberately excluded from update
        # fields so the first-writer's tenant_id is immutable — a
        # spoofer with a stale event_id can't rewrite ownership.
        _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)
        if proxy.last_synced_event_id == envelope.event_id:
            logger.info(
                "eventbus.consumer.booking.created.replay_skipped appointment_id=%s event_id=%s",
                appointment_id,
                envelope.event_id,
            )
            return
        if proxy.status in _CREATED_ADVANCED_STATUSES:
            # #1147: a stale ``booking.created`` must not downgrade a
            # proxy that has already moved past creation state. Leave
            # ``last_synced_event_id`` untouched so the more advanced
            # event stays authoritative for forensic ordering.
            logger.info(
                "eventbus.consumer.booking.created.advanced_state_noop "
                "appointment_id=%s current_status=%s event_id=%s",
                appointment_id,
                proxy.status,
                envelope.event_id,
            )
            # DRF-1110: «do not roll the state back» is also not «throw
            # away what the row never had». Runs BEFORE the announcement so
            # the salon's «🆕 запись» and the day board cannot name two
            # different services for the same appointment.
            _backfill_created_references(
                proxy=proxy,
                appointment_id=appointment_id,
                service_uuid=service_uuid,
                specialist_uuid=specialist_uuid,
                envelope=envelope,
                price_amount=price_amount,
            )
            # DRF-1140: the advanced-state no-op is where a DIALOG booking
            # lands — the internal-bus pair must fire here too, or bot
            # bookings are exactly the ones the audit journal never sees.
            _emit_domain_booking_created_pair(
                envelope=envelope,
                tenant=tenant,
                appointment_id=appointment_id,
                status=proxy.status,
                raw_source=raw_source,
                service_uuid=service_uuid,
                specialist_uuid=specialist_uuid,
            )
            # DRF-1069: «do not roll the state back» is not «say
            # nothing». The overwhelmingly common way to reach this
            # branch is NOT a stale event at all — it is a booking made
            # in the dialog: ``execute_confirm`` writes the mirror row
            # CONFIRMED before Ayla's event arrives, so the appointment
            # is already in an «advanced» state the first time we ever
            # see an event for it. Returning here is why the salon
            # learned about none of them. The announcement decides for
            # itself (terminal states say nothing; the claim keeps it to
            # one) — everything else about this no-op is unchanged.
            _announce_booking_created(
                tenant=tenant,
                bot_user=bot_user,
                appointment_id=appointment_id,
                start_at=start_at,
                specialist_id=specialist_uuid,
                service_id=service_uuid,
                raw_source=raw_source,
                status=proxy.status,
            )
            return
        update_fields = {k: v for k, v in create_defaults.items() if k != "tenant"}
        if price_amount is None:
            # DRF-2172: «absent means no news, never “it is gone”» — a redelivered
            # booking.created without price_total must not erase the snapshot
            # an earlier one stored (same rule as service_id in tools.py).
            update_fields.pop("price_amount", None)
        RemoteBookingProxy.all_tenants.filter(appointment_id=appointment_id).update(**update_fields)

    # DRF-1140: the appointment is now known locally — announce it to the
    # internal dot-notation bus (once per appointment; flag-ON only).
    _emit_domain_booking_created_pair(
        envelope=envelope,
        tenant=tenant,
        appointment_id=appointment_id,
        status=normalized_status,
        raw_source=raw_source,
        service_uuid=service_uuid,
        specialist_uuid=specialist_uuid,
    )

    if bot_user is not None:
        if _is_reminder_eligible(normalized_status):
            _schedule_reminders(
                tenant=tenant,
                bot_user=bot_user,
                appointment_id=appointment_id,
                start_at=start_at,
            )
        _touch_conversation_last_booking(
            bot_user=bot_user,
            tenant=tenant,
            last_booking_at=start_at,
        )
    else:
        logger.info(
            "eventbus.consumer.booking.created.orphan_proxy appointment_id=%s status=%s",
            appointment_id,
            normalized_status,
        )

    # Analytics fan-out — apps/events/ snake_case bus (§3.1 step 3).
    emit_internal_event(
        "booking_created",
        properties={
            "appointment_id": str(appointment_id),
            "status": normalized_status,
            "source": raw_source,
            "start_at": data["start_at"],
        },
    )

    # DRF-1030 (salon) + DRF-1066 (client) — queue both announcements
    # for after commit. NOT gated on ``created``: that flag answers «did
    # WE insert the row», which stopped being the same question as «is
    # this appointment new to us» the moment the dialog path started
    # writing the mirror itself. See :func:`_claim_announcement`.
    _announce_booking_created(
        tenant=tenant,
        bot_user=bot_user,
        appointment_id=appointment_id,
        start_at=start_at,
        specialist_id=specialist_uuid,
        service_id=service_uuid,
        raw_source=raw_source,
        status=normalized_status,
    )


def handle_booking_cancelled(envelope: IngestEnvelope) -> None:
    """``booking.cancelled`` — event-contract.md §3.2.

    Steps:
      1. Verify tenant authorization.
      2. Lock the :class:`RemoteBookingProxy` row and update
         ``status = cancelled`` plus ``last_synced_event_id`` via
         ``proxy.save()`` so ``synced_at`` (``auto_now``) advances.
      3. Cancel all PENDING reminders for this appointment.

    Idempotency: if the proxy's ``last_synced_event_id`` already matches
    ``envelope.event_id`` the handler returns early (no state change).

    Missing proxy: raises :class:`BookingCancelledPendingProxyError`, a
    retryable failure — the dispatcher rolls back and Ayla will redeliver
    until ``booking.created`` creates the proxy (or the retry threshold
    sends the event to the DLQ). This is the terminal handler path for a
    cancellation that arrives out-of-order; there is no silent no-op.
    """
    assert_envelope_tenant_authorized(envelope)

    data = envelope.data
    appointment_id = UUID(data["appointment_id"])

    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        logger.warning(
            "eventbus.consumer.booking.cancelled.unknown_tenant tenant_id=%s",
            envelope.tenant_id,
        )
        return

    proxy = (
        RemoteBookingProxy.all_tenants.select_for_update()
        .filter(appointment_id=appointment_id)
        .first()
    )

    # N-Adv2: tenant guard FIRST, BEFORE the idempotency short-circuit.
    _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)

    # Defence-in-depth idempotency short-circuit.
    if proxy is not None and proxy.last_synced_event_id == envelope.event_id:
        logger.info(
            "eventbus.consumer.booking.cancelled.replay_skipped appointment_id=%s event_id=%s",
            appointment_id,
            envelope.event_id,
        )
        return

    if proxy is None:
        logger.warning(
            "eventbus.consumer.booking.cancelled.pending_proxy "
            "appointment_id=%s event_id=%s tenant_id=%s",
            appointment_id,
            envelope.event_id,
            tenant.id,
        )
        raise BookingCancelledPendingProxyError(
            f"appointment {appointment_id}: no RemoteBookingProxy yet for booking.cancelled "
            f"(event_id={envelope.event_id})"
        )

    proxy.status = RemoteBookingProxy.Status.CANCELLED
    marks = _applied_event_marks(envelope)
    for name, value in marks.items():
        setattr(proxy, name, value)
    proxy.save(update_fields=["status", *marks, "synced_at"])

    _cancel_reminders(appointment_id=appointment_id)

    # DRF-2118 тип 5 — салон узнаёт об отмене не своей рукой: «запись
    # требует вмешательства». Отмена самим салоном — его же решение,
    # уведомлять не о чем.
    cancelled_by = str(data.get("cancelled_by", "") or "").lower()
    if cancelled_by not in ("salon", "admin", "staff"):
        schedule_booking_attention_notification(
            proxy_pk=proxy.pk,
            reason="cancelled_by_client" if cancelled_by in ("client", "customer") else "cancelled",
        )
    if cancelled_by == "master":
        # DRF-2785 — «❌ Не смогу»: the client is told, with a way to re-book.
        # Before this nobody wrote to the client about a master's cancellation.
        schedule_client_master_cancelled(
            tenant=tenant,
            bot_user=proxy.bot_user,
            appointment_id=appointment_id,
            start_at=proxy.start_at,
        )

    emit_internal_event(
        "booking_cancelled",
        properties={
            "appointment_id": str(appointment_id),
            "cancelled_by": data.get("cancelled_by", ""),
            "reason_code": data.get("reason_code") or "",
        },
    )


@_notes_appointment_version
def handle_booking_rescheduled(envelope: IngestEnvelope) -> None:
    """``booking.rescheduled`` — event-contract.md §3.3.

    Per §3.3 step 1: «Update RemoteBookingProxy.start_at to
    data.new_start_at. Update end_at by preserving the original
    duration (new_end_at = new_start_at + (old_end_at - old_start_at))».
    """
    assert_envelope_tenant_authorized(envelope)

    data = envelope.data
    appointment_id = UUID(data["appointment_id"])
    new_start_at = _parse_iso(data["new_start_at"])

    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        return

    # Locked like the canonical handler: the mirror's status now decides whether
    # a reminder may be armed, so a cancellation must not slip in between.
    proxy = (
        RemoteBookingProxy.all_tenants.select_for_update()
        .filter(appointment_id=appointment_id)
        .first()
    )

    # N-Adv2: tenant guard FIRST, BEFORE the idempotency short-circuit.
    _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)

    # Defence-in-depth idempotency short-circuit.
    if proxy is not None and proxy.last_synced_event_id == envelope.event_id:
        logger.info(
            "eventbus.consumer.booking.rescheduled.replay_skipped appointment_id=%s event_id=%s",
            appointment_id,
            envelope.event_id,
        )
        return

    if proxy is None:
        # Out-of-order: rescheduled before created. Do NOT write a
        # stub here — without start_at/end_at from a created event we
        # can't compute duration, and a placeholder would silently
        # corrupt the reschedule arithmetic when created arrives. The
        # later-arriving created event will write the schedule fresh.
        logger.info(
            "eventbus.consumer.booking.rescheduled.no_proxy appointment_id=%s",
            appointment_id,
        )
        return

    # F-Adv4: refuse to compute duration off corrupted state. The
    # out-of-order cancel-stub writes start_at == end_at as a
    # placeholder; rescheduling against that would yield a
    # zero-duration appointment + leak the bogus arithmetic into
    # reminder math. A negative duration (end_at < start_at) is
    # never legitimate.
    if proxy.end_at <= proxy.start_at:
        logger.error(
            "eventbus.consumer.booking.rescheduled.corrupted_proxy "
            "appointment_id=%s start_at=%s end_at=%s event_id=%s",
            appointment_id,
            proxy.start_at.isoformat(),
            proxy.end_at.isoformat(),
            envelope.event_id,
        )
        raise ValueError(
            f"RemoteBookingProxy {appointment_id} has non-positive duration "
            f"({proxy.start_at} → {proxy.end_at}); refusing reschedule"
        )

    # Preserve duration per §3.3.
    original_duration = proxy.end_at - proxy.start_at
    new_end_at = new_start_at + original_duration

    RemoteBookingProxy.all_tenants.filter(appointment_id=appointment_id).update(
        start_at=new_start_at,
        end_at=new_end_at,
        **_applied_event_marks(envelope),
    )

    bot_user = _resolve_bot_user(user_id=UUID(envelope.require_user_id()), tenant=tenant)
    _reschedule_reminders(
        tenant=tenant,
        bot_user=bot_user,
        appointment_id=appointment_id,
        new_start_at=new_start_at,
        mirror_status=proxy.status,
        moved_by_client=data.get("rescheduled_by") == "user",
    )

    # Conversation context update (§3.3 step 3) — refresh
    # last_booking_at to the new time so AI references the
    # rescheduled slot.
    if bot_user is not None:
        _touch_conversation_last_booking(
            bot_user=bot_user,
            tenant=tenant,
            last_booking_at=new_start_at,
        )

    emit_internal_event(
        "booking_rescheduled",
        properties={
            "appointment_id": str(appointment_id),
            "old_start_at": data.get("old_start_at", ""),
            "new_start_at": data["new_start_at"],
            "rescheduled_by": data.get("rescheduled_by", ""),
        },
    )


# ─── canonical appointment.rescheduled (AYLA-DEC-0022, AYLA-DEC-0036) ──────


class CanonicalReschedulePayloadError(ValueError, IngestRejection):
    """``appointment.rescheduled`` DER payload fails required-field or
    shape validation.

    A *controlled* failure — raised deliberately instead of letting a
    missing/malformed field surface as a raw ``KeyError``/``TypeError``.

    DRF-2302 — постоянный отказ: тот же payload на повторе так же битый,
    поэтому ``REJECTED`` → 422 + DLQ сразу, а не 500 → 9 повторов за 4,5 ч.
    """

    reason = "invalid_payload"


class CanonicalRescheduleVersionGapError(RuntimeError):
    """A canonical ``appointment.rescheduled`` event's ``previous_version``
    does not chain from the locally-applied version.

    Raised — never silently dropped — so the existing HANDLER_EXCEPTION
    → Ayla-retry → DLQ-on-threshold mechanism (#433,
    ``HandlerFailureTracker``) makes the gap observable to operators
    instead of leaving the proxy silently un-updated.
    """


class CanonicalReschedulePendingProxyError(RuntimeError):
    """A canonical ``appointment.rescheduled`` event arrived before this
    appointment's :class:`RemoteBookingProxy` exists (``booking.created``
    hasn't landed yet).

    Raised — NEVER acknowledged as a silent no-op — per P1 review
    finding on the first cut of this handler (review of commit
    26bc616): a plain ``return`` here lets the dispatcher commit an
    ``IngestDedupe`` row for this ``event_id`` as processed. If
    ``booking.created`` later creates the proxy at ITS OWN (pre-
    reschedule) ``start_at``, the reschedule is lost forever — Ayla
    believes the event already succeeded and will never re-deliver it.
    Raising routes this through the existing HANDLER_EXCEPTION → Ayla
    retry (§6.3) → DLQ-on-threshold path instead: no ``IngestDedupe``
    row is committed (the whole handler transaction rolls back), so
    once ``booking.created`` lands, Ayla's retry of the SAME event_id
    is not a duplicate and applies cleanly. This reuses the existing
    retry/DLQ mechanism rather than adding a durable pending-projection
    store.
    """


# DER-required fields per AGENT_BOT_FIX_CANONICAL_RESCHEDULE_CONSUMER
# review (P1 fix for commit 26bc616). ``starts_at``/``previous_starts_at``
# are optional — a canonical event MAY only touch non-schedule fields.
_CANONICAL_REQUIRED_FIELDS: Final[tuple[str, ...]] = (
    "appointment_id",
    "version",
    "previous_version",
    "revision_id",
    "changed_fields",
    "actor",
)


# DRF-2673 — payload ``actor`` of ``appointment.rescheduled`` is a closed
# list. The registry, verbatim, registered v0.4 — AYLA-DEC-0022 п. 9
# (``ayla-knowledge/05 Architecture/Ayla Domain Event Registry.md`` §6.3):
#
#     `actor` — инициатор переноса (user | specialist | admin | owner |
#     system | external_system)
#
# The same six are ``AppointmentRevision.actor`` in CDM §7.12. On the wire
# it is a bare string: the producer writes ``registry_actor_for(...)``
# (``beautygo_backend/appointments/domain/value_objects.py``), and today
# emits four of the six — ``owner`` and ``external_system`` are registered
# and not yet produced. ``external_system`` is the initiator of a time-only
# change imported from an external calendar (CDM §7.12 инв. 15), so a
# narrower list here would refuse a lawful event the day the import ships.
#
# The limits on ``system`` (AYLA-DEC-0022: автоматический перенос без
# согласия клиента запрещён) bind the producer. ``system`` is a registered
# value and is accepted here like the other five.
_CANONICAL_RESCHEDULE_ACTORS: Final[frozenset[str]] = frozenset(
    {"user", "specialist", "admin", "owner", "system", "external_system"}
)


@dataclass(frozen=True)
class _CanonicalRescheduleData:
    """Parsed + validated ``appointment.rescheduled`` DER payload."""

    appointment_id: UUID
    version: int
    previous_version: int
    revision_id: str
    changed_fields: tuple[str, ...]
    actor: str
    starts_at: dt.datetime | None
    previous_starts_at: dt.datetime | None


def _parse_optional_iso(value: Any, *, field_name: str) -> dt.datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CanonicalReschedulePayloadError(
            f"{field_name} must be an ISO8601 string, got {type(value).__name__}"
        )
    try:
        return _parse_iso(value)
    except ValueError as exc:
        raise CanonicalReschedulePayloadError(f"invalid {field_name}: {value!r}") from exc


def _parse_canonical_reschedule_data(data: dict[str, Any]) -> _CanonicalRescheduleData:
    """Validate + parse the ``appointment.rescheduled`` DER payload.

    Distinct from the legacy ``booking.rescheduled`` shape — does NOT
    require (or read) ``new_start_at``/``old_start_at``/``rescheduled_by``.

    ``actor`` is checked against the registry's closed list
    (:data:`_CANONICAL_RESCHEDULE_ACTORS`, registry §6.3 + AYLA-DEC-0022),
    not for presence alone (DRF-2673). The event is
    ``pseudonymous_identifiers_only`` in the registry, and a value outside
    the list is by definition not one of the six role words — so a refused
    ``actor`` is never echoed: the log line and the exception carry a cause
    slug only. ``IngestDLQ.raw_body`` does not keep it either
    (:mod:`apps.eventbus.ingest_redaction` collapses an unlisted string),
    so the cause slug is all an operator has to tell «not a string» from
    «a string outside the list».
    """
    missing = [f for f in _CANONICAL_REQUIRED_FIELDS if data.get(f) in (None, "")]
    if missing:
        raise CanonicalReschedulePayloadError(
            f"appointment.rescheduled missing required DER field(s): {', '.join(missing)}"
        )

    try:
        appointment_id = UUID(str(data["appointment_id"]))
    except (ValueError, AttributeError, TypeError) as exc:
        raise CanonicalReschedulePayloadError(
            f"invalid appointment_id: {data['appointment_id']!r}"
        ) from exc

    version = data["version"]
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise CanonicalReschedulePayloadError(f"invalid version: {version!r}")

    previous_version = data["previous_version"]
    if (
        not isinstance(previous_version, int)
        or isinstance(previous_version, bool)
        or previous_version < 0
    ):
        raise CanonicalReschedulePayloadError(f"invalid previous_version: {previous_version!r}")

    revision_id = data["revision_id"]
    if not isinstance(revision_id, str):
        raise CanonicalReschedulePayloadError(f"invalid revision_id: {revision_id!r}")

    changed_fields = data["changed_fields"]
    if not isinstance(changed_fields, list) or not all(isinstance(f, str) for f in changed_fields):
        raise CanonicalReschedulePayloadError(
            f"changed_fields must be a list of strings, got {changed_fields!r}"
        )

    actor = data["actor"]
    if not isinstance(actor, str):
        actor_cause = "actor_not_a_string"
    elif actor not in _CANONICAL_RESCHEDULE_ACTORS:
        actor_cause = "actor_not_in_registry_list"
    else:
        actor_cause = None
    if actor_cause is not None:
        logger.warning(
            "eventbus.consumer.appointment_rescheduled.actor_rejected cause=%s", actor_cause
        )
        raise CanonicalReschedulePayloadError(
            f"appointment.rescheduled actor rejected: {actor_cause}"
        )

    return _CanonicalRescheduleData(
        appointment_id=appointment_id,
        version=version,
        previous_version=previous_version,
        revision_id=revision_id,
        changed_fields=tuple(changed_fields),
        actor=actor,
        starts_at=_parse_optional_iso(data.get("starts_at"), field_name="starts_at"),
        previous_starts_at=_parse_optional_iso(
            data.get("previous_starts_at"), field_name="previous_starts_at"
        ),
    )


@_notes_appointment_version
def handle_appointment_rescheduled_canonical(envelope: IngestEnvelope) -> None:
    """``appointment.rescheduled`` — canonical cross-repo DER contract
    (AYLA-DEC-0022, AYLA-DEC-0036).

    SEPARATE from the legacy :func:`handle_booking_rescheduled` — different
    wire payload, different ordering discipline. Do not conflate the two.

    ### No proxy yet

    If :class:`RemoteBookingProxy` doesn't exist for this
    ``appointment_id`` (canonical reschedule arrived before
    ``booking.created``), this handler raises
    :class:`CanonicalReschedulePendingProxyError` rather than
    returning normally — a silent ``OK`` here would let the dispatcher
    commit the ``IngestDedupe`` row and permanently swallow the
    reschedule (P1 review finding on the first cut of this handler,
    commit 26bc616): ``booking.created`` would later create the proxy
    at its OWN pre-reschedule ``start_at``, and Ayla would never
    re-deliver an event it believes already succeeded. Raising keeps
    the event un-dedupe'd so Ayla's retry (§6.3) — same or later
    event_id — succeeds once the proxy exists, same
    retry/DLQ-on-threshold mechanism as the version-gap case above.

    ### Row locking (concurrent delivery safety)

    The proxy row is fetched with ``select_for_update()`` inside the
    dispatcher's ``transaction.atomic()`` block (P1 review finding:
    an unlocked read + a separate later UPDATE let two concurrent
    deliveries — different ``event_id``s, e.g. redelivery races or
    genuine concurrent transport — both read the same
    ``last_applied_appointment_version`` and both apply, defeating the
    version check). The lock serializes concurrent handler executions
    for the SAME ``appointment_id``: a second delivery blocks until
    the first commits, then re-reads the POST-commit
    ``last_applied_appointment_version`` before deciding skip / apply
    / gap. This is a no-op on the SQLite test backend (no row-level
    locking) — see ``TestConcurrentCanonicalDelivery`` for the
    Postgres-only concurrency assertion.

    ### Version-aware ordering state machine

    Compared against ``RemoteBookingProxy.last_applied_appointment_version``
    (``last_applied`` below):

    * ``last_applied is None`` — **bootstrap**. No canonical event has
      ever been applied to this proxy (e.g. it exists only from legacy
      ``booking.created``/``booking.rescheduled`` writes, which never
      set this field). There is no local canonical history to check
      continuity against, so the event is accepted unconditionally and
      seeds the baseline from its ``version`` — regardless of what
      ``previous_version`` claims.
    * ``version <= last_applied`` — idempotent skip. Covers exact
      duplicate delivery (``version == last_applied``) AND stale/
      out-of-order delivery of an older version. No state change.
    * ``previous_version == last_applied`` — contiguous chain, apply.
    * anything else (``previous_version`` does not equal
      ``last_applied`` — including the gap case
      ``previous_version > last_applied``) — NOT applied silently.
      Raises :class:`CanonicalRescheduleVersionGapError`, which the
      dispatcher turns into ``HANDLER_EXCEPTION``: Ayla retries per
      §6.3, and after ``EVENTBUS_HANDLER_EXCEPTION_DLQ_THRESHOLD``
      attempts the existing ``HandlerFailureTracker``/DLQ mechanism
      (#433) surfaces it for operator triage. This reuses the
      project's existing retry/reconciliation/DLQ path — no new
      infrastructure.

    ``event_id``-based dedupe (``IngestDedupe`` at the dispatcher) is
    NOT sufficient stale-ordering protection on its own — two
    DIFFERENT ``event_id``s can carry the same or an out-of-order
    ``version`` (redelivery with a fresh id, or genuine out-of-order
    transport) — hence this version check runs independently of it.

    ### Optional ``starts_at``

    A canonical event MAY only touch non-schedule fields (per
    ``changed_fields`` — e.g. a master reassignment). Repo policy:
    this is a legitimate DER event, not an error.

    * ``starts_at`` present — update proxy ``start_at``/``end_at``
      (preserving duration, same arithmetic as the legacy handler),
      re-peg reminders idempotently, refresh
      ``Conversation.last_booking_at``.
    * ``starts_at`` absent — proxy schedule, reminders, and
      ``Conversation.last_booking_at`` are left untouched. The version
      transition still applies (``last_applied_appointment_version``
      advances) — a schedule-less canonical event is marked processed,
      not routed to reconciliation; only version GAPS are.

    Duplicate and stale-version events never reach the state-update
    section — both skip paths ``return``/``raise`` before it.
    """
    assert_envelope_tenant_authorized(envelope)

    canonical = _parse_canonical_reschedule_data(envelope.data)

    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        logger.warning(
            "eventbus.consumer.appointment_rescheduled.unknown_tenant tenant_id=%s",
            envelope.tenant_id,
        )
        return

    # P1 fix (review of commit 26bc616): select_for_update() so a
    # concurrent delivery for the SAME appointment_id blocks on this
    # row until we commit, then re-reads the POST-commit state instead
    # of racing us with a stale last_applied_appointment_version.
    proxy = (
        RemoteBookingProxy.all_tenants.select_for_update()
        .filter(appointment_id=canonical.appointment_id)
        .first()
    )

    # N-Adv2 pattern (see handle_booking_rescheduled): tenant guard
    # FIRST, before any idempotency/ordering short-circuit.
    _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)

    if proxy is None:
        # Out-of-order: canonical reschedule before booking.created.
        # P1 fix (review of commit 26bc616): raise, do NOT return —
        # see CanonicalReschedulePendingProxyError docstring for why a
        # silent OK here would permanently lose the reschedule.
        logger.warning(
            "eventbus.consumer.appointment_rescheduled.pending_proxy "
            "appointment_id=%s event_id=%s — booking.created not seen "
            "yet, retrying via dispatcher",
            canonical.appointment_id,
            envelope.event_id,
        )
        raise CanonicalReschedulePendingProxyError(
            f"appointment {canonical.appointment_id}: no RemoteBookingProxy "
            f"yet for canonical reschedule version={canonical.version} "
            f"(event_id={envelope.event_id}); booking.created must land first"
        )

    last_applied = proxy.last_applied_appointment_version

    if last_applied is not None and canonical.version <= last_applied:
        logger.info(
            "eventbus.consumer.appointment_rescheduled.stale_or_duplicate_version "
            "appointment_id=%s incoming_version=%d last_applied_version=%d event_id=%s",
            canonical.appointment_id,
            canonical.version,
            last_applied,
            envelope.event_id,
        )
        return

    if last_applied is not None and canonical.previous_version != last_applied:
        logger.error(
            "eventbus.consumer.appointment_rescheduled.version_gap "
            "appointment_id=%s incoming_version=%d incoming_previous_version=%d "
            "last_applied_version=%d event_id=%s",
            canonical.appointment_id,
            canonical.version,
            canonical.previous_version,
            last_applied,
            envelope.event_id,
        )
        raise CanonicalRescheduleVersionGapError(
            f"appointment {canonical.appointment_id}: canonical version gap — "
            f"incoming previous_version={canonical.previous_version} does not "
            f"chain from last_applied_version={last_applied} "
            f"(incoming version={canonical.version})"
        )

    if last_applied is None:
        logger.info(
            "eventbus.consumer.appointment_rescheduled.version_bootstrap "
            "appointment_id=%s seed_version=%d event_id=%s",
            canonical.appointment_id,
            canonical.version,
            envelope.event_id,
        )

    update_fields: dict[str, Any] = {
        "last_applied_appointment_version": canonical.version,
        **_applied_event_marks(envelope),
    }

    new_start_at: dt.datetime | None = None
    if canonical.starts_at is not None:
        # F-Adv4 pattern (see handle_booking_rescheduled): refuse to
        # compute duration off a corrupted (non-positive-duration) proxy.
        if proxy.end_at <= proxy.start_at:
            logger.error(
                "eventbus.consumer.appointment_rescheduled.corrupted_proxy "
                "appointment_id=%s start_at=%s end_at=%s event_id=%s",
                canonical.appointment_id,
                proxy.start_at.isoformat(),
                proxy.end_at.isoformat(),
                envelope.event_id,
            )
            raise ValueError(
                f"RemoteBookingProxy {canonical.appointment_id} has non-positive "
                f"duration ({proxy.start_at} → {proxy.end_at}); refusing reschedule"
            )

        original_duration = proxy.end_at - proxy.start_at
        new_start_at = canonical.starts_at
        update_fields["start_at"] = new_start_at
        update_fields["end_at"] = new_start_at + original_duration

    RemoteBookingProxy.all_tenants.filter(appointment_id=canonical.appointment_id).update(
        **update_fields
    )

    if new_start_at is not None:
        bot_user = _resolve_bot_user(user_id=UUID(envelope.require_user_id()), tenant=tenant)
        _reschedule_reminders(
            tenant=tenant,
            bot_user=bot_user,
            appointment_id=canonical.appointment_id,
            new_start_at=new_start_at,
            mirror_status=proxy.status,
            moved_by_client=canonical.actor == "user",
        )
        if bot_user is not None:
            _touch_conversation_last_booking(
                bot_user=bot_user,
                tenant=tenant,
                last_booking_at=new_start_at,
            )

    emit_internal_event(
        "appointment_rescheduled",
        properties={
            "appointment_id": str(canonical.appointment_id),
            "version": canonical.version,
            "previous_version": canonical.previous_version,
            "revision_id": canonical.revision_id,
            "changed_fields": list(canonical.changed_fields),
            "starts_at": envelope.data.get("starts_at") or "",
        },
    )


def handle_booking_completed(envelope: IngestEnvelope) -> None:
    """``booking.completed`` — event-contract.md §3.4.

    Step 1: flip proxy status to completed. Step 2 (post-visit review
    skill trigger) and step 3 (RFM/sentiment update) live in
    follow-up tickets; this handler only owns the proxy state flip.

    ### ``completed_by`` едет в зеркало (решение владельца 30.08)

    Ayla закрывает визит тремя путями — салон, клиент, трёхчасовое
    автозакрытие — и все три приезжают сюда одним ``status=completed``
    (OD-V1, 14.08). Кто именно закрыл, различает только ``completed_by``:
    поле есть в полезной нагрузке ``/tenants/me/day/`` и приезжает в этом
    событии, но до сих пор здесь молча терялось.

    Терялось не бесплатно. На пилоте 26.08 автозакрытие по часам
    (``completed_by=system``) через 698 мс потянуло за собой запрос отзыва
    живому клиенту, которого никто не подтверждал; не дошёл он только
    потому, что все push падают (DRF-1030). Сохранение поля — единственный
    способ дать читателям на нашей стороне отличить «часы досчитали» от
    «мастер подтвердил».

    Статус при этом флипается **всегда**: визит закрываться должен, иначе
    он висит вечно и ломает расписание. Гейт стоит на последствиях
    (``apps.booking.completion``), а не на закрытии.
    """
    assert_envelope_tenant_authorized(envelope)

    data = envelope.data
    appointment_id = UUID(data["appointment_id"])

    # ``completed`` doesn't need a Tenant object for the no-op-on-
    # missing UPDATE path, but it still needs the spoof-block:
    # resolve the envelope's tenant just for the cross-tenant guard.
    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        logger.warning(
            "eventbus.consumer.booking.completed.unknown_tenant tenant_id=%s",
            envelope.tenant_id,
        )
        return

    proxy = RemoteBookingProxy.all_tenants.filter(appointment_id=appointment_id).first()

    # N-Adv2: tenant guard FIRST, BEFORE the idempotency short-circuit.
    _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)

    # Defence-in-depth idempotency short-circuit.
    if proxy is not None and proxy.last_synced_event_id == envelope.event_id:
        logger.info(
            "eventbus.consumer.booking.completed.replay_skipped appointment_id=%s event_id=%s",
            appointment_id,
            envelope.event_id,
        )
        return

    completed_by = actor_from_event(data)

    RemoteBookingProxy.all_tenants.filter(appointment_id=appointment_id).update(
        status=RemoteBookingProxy.Status.COMPLETED,
        completed_by=completed_by[:64],
        **_applied_event_marks(envelope),
    )

    emit_internal_event(
        "booking_completed",
        properties={
            "appointment_id": str(appointment_id),
            "completed_at": data.get("completed_at", ""),
            # Не PII: роль или служебный идентификатор закрывающего.
            # В телеметрии он нужен, чтобы «сколько визитов закрыли часы,
            # а сколько люди» был вопросом к дашборду, а не к базе.
            "completed_by": completed_by,
        },
    )


def handle_booking_confirmed(envelope: IngestEnvelope) -> None:
    """``booking.confirmed`` — appointment moved to ``confirmed`` (B1).

    Emitted by Ayla when an appointment is confirmed (typically once
    payment is captured). Idempotently flips the proxy to ``confirmed``
    and ensures reminders exist. Missing proxy is a retryable failure;
    a late confirm after cancellation is a no-op because ``cancelled``
    is a terminal state for the pilot.

    Side-effect: if ``data.payment_id`` is present, the handler also
    upserts the payment mirror via ``upsert_payment_mirror`` so the
    local copy stays in sync with the Ayla payment state.

    DRF-1066 side-effect: on a genuine transition into ``confirmed``
    (the proxy was not already confirmed) the client is told «вы
    записаны» in chat after commit. A booking that was born confirmed
    was announced by :func:`handle_booking_created`; this call site
    exists for the prepayment flow, where the appointment is created
    ``awaiting_payment`` and only becomes real here.
    """
    assert_envelope_tenant_authorized(envelope)

    data = envelope.data
    appointment_id = UUID(data["appointment_id"])

    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        logger.warning(
            "eventbus.consumer.booking.confirmed.unknown_tenant tenant_id=%s",
            envelope.tenant_id,
        )
        return

    proxy = (
        RemoteBookingProxy.all_tenants.select_for_update()
        .filter(appointment_id=appointment_id)
        .first()
    )

    _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)

    if proxy is None:
        logger.warning(
            "eventbus.consumer.booking.confirmed.pending_proxy "
            "appointment_id=%s event_id=%s tenant_id=%s",
            appointment_id,
            envelope.event_id,
            tenant.id,
        )
        raise BookingConfirmedPendingProxyError(
            f"appointment {appointment_id}: no RemoteBookingProxy yet for booking.confirmed "
            f"(event_id={envelope.event_id})"
        )

    if proxy.last_synced_event_id == envelope.event_id:
        logger.info(
            "eventbus.consumer.booking.confirmed.replay_skipped appointment_id=%s event_id=%s",
            appointment_id,
            envelope.event_id,
        )
        return

    if proxy.status == RemoteBookingProxy.Status.CANCELLED:
        logger.info(
            "eventbus.consumer.booking.confirmed.after_cancelled_noop "
            "appointment_id=%s event_id=%s",
            appointment_id,
            envelope.event_id,
        )
        return

    # DRF-1066: read the pre-flip state — the client confirmation below
    # announces the *transition into* confirmed, not the state.
    was_confirmed = proxy.status == RemoteBookingProxy.Status.CONFIRMED

    proxy.status = RemoteBookingProxy.Status.CONFIRMED
    marks = _applied_event_marks(envelope)
    for name, value in marks.items():
        setattr(proxy, name, value)
    proxy.save(update_fields=["status", *marks, "synced_at"])

    bot_user = _resolve_bot_user(user_id=UUID(envelope.require_user_id()), tenant=tenant)
    if bot_user is not None:
        _schedule_reminders(
            tenant=tenant,
            bot_user=bot_user,
            appointment_id=appointment_id,
            start_at=proxy.start_at,
        )

    # DRF-1066 — «вы записаны» to the client, for the prepayment flow:
    # the appointment was created ``awaiting_payment`` (nothing was said
    # then, because nothing was true yet) and only becomes real here.
    # Mutually exclusive with the ``handle_booking_created`` call site by
    # construction: a booking born confirmed was announced there and is
    # already CONFIRMED when this handler runs, so ``was_confirmed``
    # short-circuits it. The chat path likewise writes its mirror row
    # CONFIRMED, so a dialog booking never reaches the send here either
    # — and the chat-origin guard inside the callback backs that up.
    #
    # DRF-1069: the same claim the creation path takes, so «the client
    # has been told about this appointment» is one durable fact shared
    # by both call sites instead of two handlers each reasoning from
    # their own local view of the state machine.
    if not was_confirmed and _claim_announcement(
        tenant=tenant, appointment_id=appointment_id, slot="client_notified_at"
    ):
        schedule_client_booking_confirmation(
            tenant=tenant,
            bot_user=bot_user,
            appointment_id=appointment_id,
            start_at=proxy.start_at,
            specialist_id=proxy.specialist_id,
            service_id=proxy.service_id,
        )

    if data.get("payment_id"):
        from apps.eventbus.consumers.payment import upsert_payment_mirror

        upsert_payment_mirror(
            tenant=tenant,
            appointment_id=appointment_id,
            payment_id=data.get("payment_id"),
            capture_state="authorized",
            amount=data.get("amount"),
            event_id=envelope.event_id,
        )

    emit_internal_event(
        "booking_confirmed",
        properties={
            "appointment_id": str(appointment_id),
            "payment_id": data.get("payment_id", ""),
        },
    )


def handle_booking_no_show(envelope: IngestEnvelope) -> None:
    """``booking.no_show`` — client didn't show up (AMD-018, event #13 v1).

    Standalone cross-service event emitted by Ayla's state machine
    (``mark_no_show``) — NOT remodelled as ``booking.cancelled`` and the
    cancelled handler is NOT invoked. Side-effects, mirroring the other
    booking handlers' canonical shape:

      1. Flip ``RemoteBookingProxy.status`` to ``NO_SHOW`` (faithful
         mirror of Ayla's terminal state).
      2. Cancel the appointment's reminders ONLY in ``PENDING`` state —
         sent / already-cancelled / completed reminders are untouched.

    No monetary action: no capture / cancel / refund / BookingFee —
    no-show money policy is a separate W1 decision (AMD-018 §scope).

    Idempotent: proxy ``last_synced_event_id`` short-circuit; the
    reminders UPDATE is naturally idempotent. Unknown booking follows
    the standard proxy-missing path (no new policy); unknown
    event_version dead-letters at the dispatcher as usual.
    """
    assert_envelope_tenant_authorized(envelope)

    data = envelope.data
    appointment_id = UUID(data["appointment_id"])

    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        logger.warning(
            "eventbus.consumer.booking.no_show.unknown_tenant tenant_id=%s",
            envelope.tenant_id,
        )
        return

    proxy = RemoteBookingProxy.all_tenants.filter(appointment_id=appointment_id).first()

    # N-Adv2: tenant guard FIRST, BEFORE the idempotency short-circuit.
    _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)

    # Defence-in-depth idempotency short-circuit.
    if proxy is not None and proxy.last_synced_event_id == envelope.event_id:
        logger.info(
            "eventbus.consumer.booking.no_show.replay_skipped appointment_id=%s event_id=%s",
            appointment_id,
            envelope.event_id,
        )
        return

    RemoteBookingProxy.all_tenants.filter(appointment_id=appointment_id).update(
        status=RemoteBookingProxy.Status.NO_SHOW,
        **_applied_event_marks(envelope),
    )
    _cancel_reminders(appointment_id=appointment_id)
    # DRF-2118 тип 5 — неявка: салону решать, что с записью и клиентом.
    if proxy is not None:
        schedule_booking_attention_notification(proxy_pk=proxy.pk, reason="no_show")


# ─── registration ──────────────────────────────────────────────────────────


def handle_booking_acknowledged(envelope: IngestEnvelope) -> None:
    """``booking.acknowledged`` v1 — the master confirmed the visit (DRF-2785).

    The catalog emits it when a master taps «✅ Подтверждаю»; the booking's
    status does not change. The envelope's ``user_id`` is the CLIENT (the
    addressee of «мастер подтвердил»); who tapped is
    ``data.acknowledged_by="specialist"``.

    Accepted, checked against the tenant and the mirror, and logged. The
    client is NOT written to yet: the words are the owner's to give, and a
    text invented here would be a promise nobody approved. Until then the
    point of accepting the name is that the topic can be switched on without
    every acknowledgement dead-lettering as ``unknown_event_name``.
    """

    assert_envelope_tenant_authorized(envelope)

    data = envelope.data
    appointment_id = UUID(data["appointment_id"])

    tenant = _resolve_tenant(envelope.tenant_id)
    if tenant is None:
        logger.warning(
            "eventbus.consumer.booking.acknowledged.unknown_tenant tenant_id=%s",
            envelope.tenant_id,
        )
        return

    proxy = RemoteBookingProxy.all_tenants.filter(appointment_id=appointment_id).first()
    _assert_proxy_tenant(proxy=proxy, expected_tenant=tenant, envelope=envelope)

    logger.info(
        "eventbus.consumer.booking.acknowledged appointment_id=%s version=%s "
        "mirrored=%s event_id=%s",
        appointment_id,
        data.get("version"),
        proxy is not None,
        envelope.event_id,
    )


def register_booking_handlers() -> None:
    """Register the booking.* handlers with the ingest dispatcher.

    Called from :meth:`apps.eventbus.apps.EventBusConfig.ready` so the
    registry is populated deterministically at every Django start.
    Idempotent: re-registering the same key raises (the dispatcher
    enforces «no silent shadow»), so we wrap each call in a
    try/except that swallows ValueError on already-registered — the
    duplicate-import path during tests + Django's app-reload need
    that tolerance.
    """
    pairs: tuple[tuple[str, int, Any], ...] = (
        ("booking.created", 1, handle_booking_created),
        ("booking.confirmed", 1, handle_booking_confirmed),
        ("booking.cancelled", 1, handle_booking_cancelled),
        # Legacy compatibility contract — see module docstring.
        ("booking.rescheduled", 1, handle_booking_rescheduled),
        # Canonical DER contract — SEPARATE handler, see module docstring.
        ("appointment.rescheduled", 1, handle_appointment_rescheduled_canonical),
        ("booking.completed", 1, handle_booking_completed),
        ("booking.no_show", 1, handle_booking_no_show),
        ("booking.acknowledged", 1, handle_booking_acknowledged),
    )
    for event_name, version, handler in pairs:
        try:
            register(event_name, version, handler)
        except ValueError:
            # Already registered — happens under test re-import or
            # Django runserver autoreload. Safe to ignore.
            pass
