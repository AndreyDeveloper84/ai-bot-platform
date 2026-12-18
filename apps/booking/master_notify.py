"""New-booking notification to MAX (DRF-1030).

Until this module landed, **nobody on the salon side learned about a
new booking.** The single channel was an Ayla-backend push into the
Ayla Pro mobile app: ``booking.created`` → outbox →
``handle_booking_created`` → template ``appointment_created_specialist``
with ``channel = PUSH``, ``app_type = "pro"``. On the pilot there are
zero active ``DeviceToken`` rows, and the backend dispatcher performs
no fallback for ``PUSH`` — over the whole pilot history 26 notifications
were produced, 20 ``failed``, 6 ``pending``, **0 ``sent``**. On the bot
side none of the seven ``booking.*`` handlers addressed the salon at
all.

This module closes that gap on the bot side, over the transport that
demonstrably works on the pilot: a plain MAX message, sent with the
very same fan-out primitive DRF-1029 uses for handoff escalations
(:func:`apps.handoff.notify.send_max_notification`). No new transport,
no new queue, no dependency on the mobile app.

### Delivery fan-out

* **The specialist personally** — when the appointment's master has a
  linked MAX account (``CatalogMaster.linked_bot_user.channel_user_id``), he
  receives his own copy, addressed to him («У вас новая запись»). The
  epic's contract is «if the master does not learn, the visit does not
  happen», so the specialist is an *additional* recipient, not an
  alternative to the salon (601564a delivered master-OR-salon
  exclusively; the follow-up decision recorded here is master-AND-salon).
  On the pilot every master is unlinked today; linking is a data
  change, not a code change.
* **An unreachable specialist is visible** — a mirrored master without
  a linked account, or a specialist with no mirror row at all, leaves a
  WARNING log line and a ``booking.specialist_unreachable`` audit row.
  The push era hid exactly this state behind a quiet ``failed`` in the
  database; it must never be silent again.
* **The salon — its own manager address, and nothing else.** It carries
  its own addressing key (DRF-1559): a manager with ``manager_user_id``
  filled in is written to as a PERSON, and only a salon not yet migrated
  uses its dialog id. That matters precisely here — this message goes out
  under the SALON bot, and a dialog id copied out of the client bot's
  chat answers 404 ``dialog.not.found`` (`docs/OPEN_DECISIONS.md` §55).

  Until the owner's decision of 2026-09-07 this rung fell back to the
  configured operator channel. That channel is a single GLOBAL list with
  no tenant binding of any kind: on the pilot all ten salons resolved to
  the very same hand-typed address, so each salon would have been shown
  the others' bookings — and being a dialog id sent under the salon bot,
  it answered ``404 chat.not.found`` in the same pass in which the
  master's own copy answered ``200`` (`docs/OPEN_DECISIONS.md` §60). It
  is not a salon address and cannot be made into one. The rung is gone;
  a salon that wants booking alerts configures itself.
* **No salon address is a NORMAL state** — one INFO line per pass, no
  warning. An empty manager address means this salon has not asked for
  MAX alerts, not that a delivery failed; the noisy log on a routine
  state is meant to be switched off after a week of watching. The
  specialist's personal copy is unaffected and keeps its own loud
  ``booking.specialist_unreachable`` trace.

### Contract (mirrors DRF-1029 §3 — do not weaken)

* **After commit, never inside the transaction.** The consumer
  registers :func:`notify_booking_created` through
  ``transaction.on_commit``; a rolled-back ``booking.created`` must
  never announce a booking that does not exist.
* **Once per appointment — decided by the caller, not here.** This
  module sends whatever it is handed; the «only once» guarantee is the
  consumer's per-appointment claim on
  ``RemoteBookingProxy.salon_notified_at``
  (``apps.eventbus.consumers.booking._claim_announcement``). Until
  DRF-1069 that gate was «we inserted the mirror row», which was false
  for every booking made in the bot's own dialog — and so the salon
  heard about none of them. Any new call site must take the claim too.
* **Best-effort, hard.** Nothing here may break event ingestion. A
  failure would turn a *missing notification* into a *dead-lettered
  booking event* — strictly worse than the status quo. Everything is
  caught and logged.
* **Never block the consumer.** Sends are synchronous with the short
  DRF-1029 timeout and no retries; the ingest path is latency-critical
  (DRF-989).
* **No client PII.** Per the owner's decision recorded in DRF-1039 the
  client's identity and contact are NOT passed to the performer. The
  message carries service, master, time, source and the appointment id
  — nothing about the client, not even a name.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from django.db import transaction
from django.db.models import Q

from apps.audit.services import write_audit
from apps.catalog.models import CatalogMaster, CatalogService
from apps.channels.bot_context import bot_scope
from apps.channels.max.addressing import MaxAddress, manager_address
from apps.handoff.notify import send_max_notification
from apps.tenancy.context import tenant_scope
from apps.tenancy.models import Tenant
from apps.tenancy.timezones import salon_zone

logger = logging.getLogger(__name__)

#: Stream of the staff-facing bot. Kept as a literal rather than imported
#: from the handler to avoid apps.booking depending on apps.channels.max.
SALON_STREAM = "max_salon"


# Placeholder for any field the catalog mirror cannot resolve. The
# message is still worth sending without a service name — the time and
# the master usually identify the slot for the salon.
_UNKNOWN = "—"

# ``RemoteBookingProxy.Source`` values (event-contract.md §3.1), plus a
# few strings the pilot producer emits. Unknown values pass through
# verbatim rather than being hidden — an unrecognised source is
# information, not noise.
_SOURCE_LABELS: dict[str, str] = {
    "mobile_app": "мобильное приложение",
    "admin_console": "админка",
    "automation": "автоматизация",
    "yclients_sync": "синхронизация YClients",
    "ayla_bot": "бот Ayla",
    "bot": "бот Ayla",
    "miniapp": "мини-приложение",
}

# Source value the consumer substitutes when local state proves the
# booking was made in the bot's own dialog (DRF-1069).
#
# The event cannot tell us this: the bot does not pass a ``source``
# through ``apps.skills.booking.provider.create_record``, and
# ``RemoteBookingProxy.Source`` carries no bot value at all — the mirror
# row the dialog path writes labels itself ``automation``. Since the
# conversational booking is the product's main path and DRF-1069 is what
# first brings those bookings to the salon at all, «Источник:
# автоматизация» would be the salon's introduction to them. It is a
# label, nothing branches on it.
CHAT_ORIGIN_SOURCE: Final[str] = "ayla_bot"


@dataclass(frozen=True)
class NotifyTarget:
    """Resolved salon recipients plus the cascade step that produced them.

    ``channel`` is ``manager`` or ``none`` and
    exists so logs (and tests) can assert *which* rung of the cascade
    answered, not merely that something was sent. The specialist's
    personal address is resolved separately — see
    :func:`resolve_specialist_user_id` — because it is an additional
    recipient, not a rung of this cascade.
    """

    #: Получатели этой ступени, каждый со СВОИМ ключом адресации
    #: (DRF-1559). Не ``chat_ids``: у менеджера теперь может быть
    #: идентификатор человека, и тогда сообщение уходит по нему — иначе
    #: салонный бот пишет в чужой диалог и получает 404.
    addresses: tuple[MaxAddress, ...]
    channel: str


def _clean_id(value: object) -> str:
    """Прежнее имя — ``_clean_chat_id``. Чистить осталось только
    ``channel_user_id`` (DRF-1558): адрес менеджера теперь приходит готовым
    из :func:`~apps.channels.max.addressing.manager_address` (DRF-1559)."""

    return str(value or "").strip()


def resolve_master(*, tenant: Tenant, specialist_id: UUID | None) -> CatalogMaster | None:
    """Catalog-mirror row for the appointment's specialist, if mirrored.

    Matched on **either** mirror key. DRF-1933: the catalog id lives in
    ``CatalogMaster.catalog_specialist_id`` — the primary key equals it only
    for rows sync created (a glued invite or a solo master keeps its uuid4).
    The masters mirror is keyed on the
    Ayla ``SpecialistProfile.id`` (``CatalogMaster.id`` — see
    ``upsert_specialists``) and separately carries the specialist's Ayla
    ``User.id`` in ``ayla_user_id``. ``booking.created.specialist_id`` is
    documented only as «the master assigned to the appointment»
    (event-contract.md §3.1), which does not pin down which of the two
    the producer sends. Accepting both costs one indexed OR and removes
    the failure mode where an unresolved id silently degrades the message
    to «Мастер: —».

    The ``on_commit`` callback runs outside any tenant context, so the
    read establishes its own ``tenant_scope`` rather than reaching for
    the cross-tenant ``all_tenants`` manager (MKT1 — cross-tenant
    catalog reads belong to ``apps/marketplace`` alone). The explicit
    ``tenant=`` filter on top of the scope is the same belt-and-braces
    the catalog upserter uses: correct under every
    ``STRICT_TENANT_SCOPE`` mode, including the pilot's audit mode where
    a missing scope returns emptiness instead of raising.
    """

    if specialist_id is None:
        return None
    with tenant_scope(tenant):
        return (
            CatalogMaster.objects.filter(tenant=tenant)
            .filter(Q(catalog_specialist_id=specialist_id) | Q(ayla_user_id=specialist_id))
            .select_related("linked_bot_user")
            .first()
        )


def _service_name_or_blank(*, tenant: Tenant, service_id: UUID | None) -> str:
    if service_id is None:
        return ""
    with tenant_scope(tenant):
        row = (
            CatalogService.objects.filter(tenant=tenant, ayla_service_id=service_id)
            .only("name")
            .first()
        )
    return (row.name if row else "").strip()


def resolve_service_name(*, tenant: Tenant, service_id: UUID | None) -> str:
    """Display name for the booked service, or ``—`` when unmirrored."""

    return _service_name_or_blank(tenant=tenant, service_id=service_id) or _UNKNOWN


def resolve_visit_names(
    *, tenant: Tenant, specialist_id: UUID | None, service_id: UUID | None
) -> tuple[str, str]:
    """``(master, service)`` as the catalogue mirror names them.

    What the mirror does not know comes back as ``""``, not ``—``: the dash
    belongs to whoever prints the text, and the caller has to tell «nobody
    knows» from a name. An id that is ``None`` is not looked up.

    The master is matched by :func:`resolve_master` — one rule for which row
    an id means, so a reminder names the same master as «вы записаны» and
    the salon's «новая запись».
    """

    master = resolve_master(tenant=tenant, specialist_id=specialist_id)
    return (
        (getattr(master, "name", "") or "").strip(),
        _service_name_or_blank(tenant=tenant, service_id=service_id),
    )


def resolve_specialist_user_id(master: CatalogMaster | None) -> str:
    """The specialist's MAX ``user_id``, or ``""`` when unreachable.

    «Reachable» means a *linked account*: ``linked_bot_user`` is set by
    the staff-invite accept flow and by solo onboarding. On the
    pilot every master is unlinked today — linking them is a data
    change, not a code change, and this resolver starts answering the
    moment it happens.

    Reads ``channel_user_id``, not ``chat_id`` (DRF-1558). This message
    goes out under the SALON bot's token, and the stored ``chat_id`` is
    the master's dialog with whichever bot opened one first — the client
    bot, on the pilot. Sending there answered 404 ``dialog.not.found``
    on 2026-09-07 (`docs/OPEN_DECISIONS.md` §55) for exactly one reason:
    a dialog id means nothing to a bot that is not in that dialog. The
    person id does.
    """

    linked = getattr(master, "linked_bot_user", None) if master is not None else None
    return _clean_id(getattr(linked, "channel_user_id", ""))


def resolve_salon_target(*, tenant: Tenant) -> NotifyTarget:
    """This salon's own address, or none at all.

    One rung, by the owner's decision of 2026-09-07: the salon is
    whoever :func:`~apps.channels.max.addressing.manager_address` names.
    There is no fallback to the operator channel — see the module
    docstring for why that global list was never a salon address. An
    empty result is a normal state, not a failure: the caller records it
    at INFO and sends nothing.
    """

    manager = manager_address(tenant)
    if manager:
        return NotifyTarget(addresses=(manager,), channel="manager")

    return NotifyTarget(addresses=(), channel="none")


def source_label(raw_source: str) -> str:
    """Human-readable booking source; unknown values pass through."""

    cleaned = (raw_source or "").strip()
    if not cleaned:
        return _UNKNOWN
    return _SOURCE_LABELS.get(cleaned, cleaned)


def build_booking_created_notification(
    *,
    tenant: Tenant,
    appointment_id: UUID,
    start_at: dt.datetime,
    service_name: str,
    master_name: str,
    raw_source: str,
) -> str:
    """Format the salon-facing text for a fresh booking.

    NO client data of any kind — see the DRF-1039 note in the module
    docstring. The appointment id is included so the salon can quote a
    single row to support; it is an opaque Ayla UUID, not client PII.
    """

    when = start_at.astimezone(salon_zone(tenant)).strftime("%d.%m.%Y в %H:%M")
    lines = [
        "🆕 Новая запись",
        f"Салон: {tenant.name}",
        f"Услуга: {service_name or _UNKNOWN}",
        f"Мастер: {master_name or _UNKNOWN}",
        f"Когда: {when}",
        f"Источник: {source_label(raw_source)}",
        f"Запись: {appointment_id}",
    ]
    return "\n".join(lines)


def build_specialist_booking_notification(
    *,
    tenant: Tenant,
    appointment_id: UUID,
    start_at: dt.datetime,
    service_name: str,
    raw_source: str,
) -> str:
    """Format the specialist's personal copy of the announcement.

    Addressed to the performer himself — «У вас новая запись», and no
    «Мастер:» line: telling Тихонова Ольга that the master is Тихонова
    Ольга only adds noise. Same DRF-1039 rule as the salon copy: NO
    client data of any kind.
    """

    when = start_at.astimezone(salon_zone(tenant)).strftime("%d.%m.%Y в %H:%M")
    lines = [
        "🆕 У вас новая запись",
        f"Салон: {tenant.name}",
        f"Услуга: {service_name or _UNKNOWN}",
        f"Когда: {when}",
        f"Источник: {source_label(raw_source)}",
        f"Запись: {appointment_id}",
    ]
    return "\n".join(lines)


def _salon_bot_for(tenant: Tenant):
    """The platform's staff bot, or ``None`` when the deployment has none.

    Chosen by STREAM, not by the tenant of a registry entry (DRF-1705,
    срез 1): the salon bot does not belong to a salon. Before this a master
    in a solo tenant (``solo-…``) resolved to ``None`` here — and ``None``
    below means «send with the single configured token», i.e. the CLIENT
    bot's, into a chat that bot has never had. The message was built and
    lost.

    ``tenant`` is kept in the signature for the log line and for the day a
    per-tenant staff bot exists again; it no longer decides anything.

    ``None`` means outbound keeps using the single configured token, i.e.
    exactly the behaviour before DRF-1061 — see the call site for why that
    is the right fallback for THIS message specifically.
    """

    try:
        from apps.channels.bot_registry import effective_registry, resolve_by_stream

        return resolve_by_stream(SALON_STREAM, effective_registry())
    except Exception:  # noqa: BLE001 — identity must never break ingest
        logger.warning("booking.notify.registry_unavailable tenant=%s", tenant.slug)
        return None


def _master_keyboard(salon_bot, *, tenant: Tenant, appointment_id: UUID):
    """«✅ Подтверждаю» | «❌ Не смогу» under the master's copy (DRF-2785).

    Only when the message goes out as the SALON bot: the taps come back to
    whichever bot sent it, and only the salon bot's handler knows them. With
    no salon bot the copy goes out as the client bot (see the call site) —
    then without buttons, exactly as before.

    The version is the one the mirror learned from ``booking.created``
    (``appointment_version``); the ``on_commit`` that calls this runs after
    that write. Unknown → the button carries 0 and the tap sends 1 or what
    the mirror knows by then (``master_actions.act``).
    """

    if salon_bot is None:
        return None
    from apps.booking.models import RemoteBookingProxy
    from apps.channels.max.master_actions import ack_rows
    from apps.channels.max.outbound import make_inline_keyboard_attachment_rows

    version = (
        RemoteBookingProxy.all_tenants.filter(tenant=tenant, appointment_id=appointment_id)
        .values_list("appointment_version", flat=True)
        .first()
    )
    return [make_inline_keyboard_attachment_rows(ack_rows(str(appointment_id), version))]


def _audit_specialist_unreachable(
    *,
    tenant: Tenant,
    appointment_id: UUID,
    specialist_id: UUID,
    master: CatalogMaster | None,
    reason: str,
) -> None:
    """Audit-row the unreachable specialist so the gap survives log rotation.

    Best-effort in the same sense as the send itself: a broken audit
    must never cost the salon its message (write_audit already swallows
    its own errors; the wrap here covers everything around it).
    """

    try:
        with tenant_scope(tenant):
            write_audit(
                "booking.specialist_unreachable",
                target="RemoteBookingProxy",
                target_id=appointment_id,
                payload={
                    "tenant": tenant.slug,
                    "specialist_id": str(specialist_id),
                    "master_id": str(master.id) if master is not None else None,
                    "reason": reason,
                },
            )
    except Exception:  # noqa: BLE001 — audit is observational, never breaks the fan-out
        logger.exception(
            "booking.notify.specialist_unreachable_audit_failed appointment_id=%s",
            appointment_id,
        )


def master_muted_new_booking(master: CatalogMaster | None) -> bool:
    """Has the master switched «Новая запись» off in their own settings?

    DRF-1123: ``MasterNotificationPrefs`` had a model, a CRUD screen and
    an audit trail — and zero readers among senders. The master flipped
    the toggle, saw «сохранено», and the DM kept coming. This is the
    reader for the one toggle that has a live sender today
    (``new_booking`` → the personal copy below). A missing row means
    the master never opened the screen — defaults apply, i.e. ON. The
    salon copy is not the master's toggle and is not read here.
    """
    if master is None:
        return False
    from apps.notifications.models import MasterNotificationPrefs

    value = (
        MasterNotificationPrefs.all_tenants.filter(master=master)
        .values_list("new_booking", flat=True)
        .first()
    )
    return value is False


def notify_booking_created(
    *,
    tenant: Tenant,
    appointment_id: UUID,
    start_at: dt.datetime,
    specialist_id: UUID | None,
    service_id: UUID | None,
    raw_source: str,
) -> None:
    """``on_commit`` entry point for ``booking.created``. NEVER raises.

    Register through :func:`schedule_booking_created_notification`; do
    not call directly from inside the ingest transaction.
    """

    try:
        master = resolve_master(tenant=tenant, specialist_id=specialist_id)
        specialist_user_id = resolve_specialist_user_id(master)
        service_name = resolve_service_name(tenant=tenant, service_id=service_id)
        specialist_notified = False

        # Send as the SALON bot when the salon has one (DRF-1061).
        #
        # This message is work: "you have a new booking". Arriving from the
        # customer-facing avatar it reads as a marketing push to the very
        # people who are supposed to act on it, and a reply to it lands in
        # the customer funnel. The staff bot exists precisely to keep those
        # two conversations apart.
        #
        # bot_scope(None) is NOT neutral — outbound falls back to
        # settings.MAX_BOT_TOKEN — so when no staff bot is configured we
        # deliberately keep today's behaviour rather than inventing one:
        # a notification from the client bot is worse than nothing only in
        # tone, whereas silence is worse in substance. That is the one case
        # where the wrong avatar beats no message.
        salon_bot = _salon_bot_for(tenant)
        with bot_scope(salon_bot):
            if specialist_user_id and master_muted_new_booking(master):
                # DRF-1123 — the master's own «Новая запись» switch is
                # off. Named, not silent: the salon copy below still
                # goes, and the master's diary row exists either way.
                logger.info(
                    "booking.notify.master_muted tenant=%s appointment_id=%s "
                    "specialist_id=%s toggle=new_booking",
                    tenant.slug,
                    appointment_id,
                    specialist_id,
                )
            elif specialist_user_id:
                # The specialist goes FIRST: if MAX dies mid-fan-out, the
                # epic's priority recipient already has the message.
                personal = build_specialist_booking_notification(
                    tenant=tenant,
                    appointment_id=appointment_id,
                    start_at=start_at,
                    service_name=service_name,
                    raw_source=raw_source,
                )
                failures = send_max_notification(
                    text=personal,
                    user_ids=(specialist_user_id,),
                    attachments=_master_keyboard(
                        salon_bot, tenant=tenant, appointment_id=appointment_id
                    ),
                )
                specialist_notified = failures == 0
                if specialist_notified:
                    logger.info(
                        "booking.notify.sent tenant=%s appointment_id=%s "
                        "channel=master recipients=1",
                        tenant.slug,
                        appointment_id,
                    )
                else:
                    logger.warning(
                        "booking.notify.partial_failure tenant=%s appointment_id=%s "
                        "channel=master recipients=1 failures=%d",
                        tenant.slug,
                        appointment_id,
                        failures,
                    )
            elif specialist_id is not None:
                # The whole point of this ticket: a specialist who cannot
                # be reached must be VISIBLE. The push era recorded this
                # exact state as a quiet ``failed`` row and the pilot ran
                # on it for months — here it is a WARNING plus an audit
                # row, and the salon cascade below still runs.
                reason = "no_mirror_row" if master is None else "no_linked_chat"
                logger.warning(
                    "booking.notify.specialist_unreachable tenant=%s appointment_id=%s "
                    "specialist_id=%s reason=%s — the master has no reachable MAX "
                    "address; the salon is told instead",
                    tenant.slug,
                    appointment_id,
                    specialist_id,
                    reason,
                )
                _audit_specialist_unreachable(
                    tenant=tenant,
                    appointment_id=appointment_id,
                    specialist_id=specialist_id,
                    master=master,
                    reason=reason,
                )

            target = resolve_salon_target(tenant=tenant)
            if target.addresses:
                text = build_booking_created_notification(
                    tenant=tenant,
                    appointment_id=appointment_id,
                    start_at=start_at,
                    service_name=service_name,
                    master_name=(getattr(master, "name", "") or "").strip() or _UNKNOWN,
                    raw_source=raw_source,
                )
                failures = send_max_notification(text=text, addresses=target.addresses)
                if failures == 0:
                    logger.info(
                        "booking.notify.sent tenant=%s appointment_id=%s channel=%s recipients=%d",
                        tenant.slug,
                        appointment_id,
                        target.channel,
                        len(target.addresses),
                    )
                else:
                    logger.warning(
                        "booking.notify.partial_failure tenant=%s appointment_id=%s "
                        "channel=%s recipients=%d failures=%d",
                        tenant.slug,
                        appointment_id,
                        target.channel,
                        len(target.addresses),
                        failures,
                    )
            else:
                # Observable, but quiet: since the owner's decision of
                # 2026-09-07 a salon with no manager address simply has
                # no MAX address, which is a normal state and not a
                # refusal. One INFO line per pass so the silence can be
                # counted while the pilot fills the field in; a WARNING
                # here would cry defect on every booking of every salon
                # that has not asked for alerts. An unreachable
                # *specialist* stays loud — that trace is above and is
                # untouched.
                logger.info(
                    "booking.notify.no_salon_target tenant=%s appointment_id=%s "
                    "specialist_notified=%s — no manager address is configured, "
                    "the salon copy is skipped",
                    tenant.slug,
                    appointment_id,
                    specialist_notified,
                )
    except Exception:  # noqa: BLE001 — hard containment; ingest must not break
        logger.exception(
            "booking.notify.unexpected appointment_id=%s",
            appointment_id,
        )


def notify_booking_attention(*, proxy_pk: Any, reason: str) -> None:
    """Тип 5 DRF-2118 — «запись требует вмешательства» управляющим салона.

    Источники и их код причины: ``booking.cancelled`` не от салона →
    ``cancelled_by_client`` (иначе ``cancelled``), ``booking.no_show`` →
    ``no_show``. Читается строка зеркала после коммита — как и у «новой
    записи»; названия услуги и мастера — из зеркала каталога. Никогда не
    бросает: ингест уже завершён.
    """

    try:
        from apps.booking.models import RemoteBookingProxy
        from apps.channels.max import salon_notify

        proxy = (
            RemoteBookingProxy.all_tenants.filter(pk=proxy_pk)
            .select_related("tenant", "bot_user")
            .first()
        )
        if proxy is None:
            return
        tenant = proxy.tenant
        master = resolve_master(tenant=tenant, specialist_id=proxy.specialist_id)
        salon_notify.notify(
            salon_notify.booking_attention_notice(
                proxy,
                reason=reason,
                master_name=getattr(master, "name", "") or "",
                service_name=resolve_service_name(tenant=tenant, service_id=proxy.service_id),
            )
        )
    except Exception:  # noqa: BLE001 — уведомление не должно ронять хук после коммита
        logger.exception("booking.notify.attention_failed proxy=%s reason=%s", proxy_pk, reason)


def schedule_booking_attention_notification(*, proxy_pk: Any, reason: str) -> None:
    """Очередь уведомления типа 5 на после коммита ингеста (DRF-2118)."""

    transaction.on_commit(lambda: notify_booking_attention(proxy_pk=proxy_pk, reason=reason))


def schedule_booking_created_notification(
    *,
    tenant: Tenant,
    appointment_id: UUID,
    start_at: dt.datetime,
    specialist_id: UUID | None,
    service_id: UUID | None,
    raw_source: str,
) -> None:
    """Queue the notification for after the ingest transaction commits.

    Called from ``handle_booking_created``. Every catalog read and every
    network call happens in the callback, so a re-delivered or
    rolled-back event costs the handler nothing.
    """

    transaction.on_commit(
        lambda: notify_booking_created(
            tenant=tenant,
            appointment_id=appointment_id,
            start_at=start_at,
            specialist_id=specialist_id,
            service_id=service_id,
            raw_source=raw_source,
        )
    )
