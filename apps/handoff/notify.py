"""Handoff → MAX escalation notifications (DRF-1029).

When an :class:`~apps.handoff.models.AdminTask` is created, the operator
(on the pilot: the owner personally) gets a best-effort push in MAX.
Until this module landed, the only way to notice an escalation was to
manually refresh the admin page — the dialog went silent, the client was
told "someone will answer within 30 minutes", and nobody knew.

### Contract (brief §3, do not weaken)

* **Off by default.** Both ``HANDOFF_NOTIFY_MAX_USER_IDS`` and
  ``HANDOFF_NOTIFY_MAX_CHAT_IDS`` empty → the mechanism is fully
  disabled: no network calls, no warning-level log lines. That is the
  CI / local-dev default. A non-empty USER_IDS list REPLACES the
  CHAT_IDS one — see :func:`get_notify_addresses` (DRF-1559).
* **After commit, never inside the transaction.** Callers register
  :func:`notify_admin_task_created` via ``transaction.on_commit`` — a
  rolled-back task must never notify (false alarm: the operator hunts
  for a task that does not exist).
* **Best-effort, hard.** A send failure must never break task creation,
  roll back the HUMAN_HANDOFF flip, or crash inbound-message processing.
  Everything is caught broadly, logged, and audited
  (``handoff.notify_failed``). The worst outcome of DRF-1029 would be
  making escalation *more* fragile than it was.
* **Never block the consumer.** The consumer is single-threaded; one
  hung network call stops the whole pilot (that was DRF-989). Sends are
  synchronous with a short timeout (≤ 5 s) and no retries. Synchronous
  was chosen over Celery deliberately: the mechanism must also work
  when the queue itself is down — which is exactly when escalations
  spike.
* **Minimum PII.** The message lands in an external messenger forever,
  outside our contour and outside 152-FZ deletion. It carries: tenant,
  reason, time, task id, conversation id, and a direct admin link.
  NO transcript, NO client phone — those are one click away in the
  admin and have no place in a messenger.

### Reuse

:func:`send_max_notification` is the channel-agnostic fan-out
primitive; DRF-1030 (master booking push) reuses it instead of writing
a second copy.
"""

from __future__ import annotations

import logging
from typing import Any
from collections.abc import Callable, Sequence

from django.conf import settings
from django.utils import timezone

from apps.audit.services import write_audit
from apps.channels.max.addressing import MaxAddress, operator_addresses, split_addresses
from apps.channels.max.outbound import send_message
from apps.handoff.models import AdminTask
from apps.tenancy.timezones import salon_zone

logger = logging.getLogger(__name__)

# §3.4 — hard ceiling for the synchronous send; the single-threaded
# consumer must never wait longer than this on a notification.
_SEND_TIMEOUT = 5.0

# Operator-facing reason is truncated so a pathological caller cannot
# push an unbounded blob into a messenger chat.
_MAX_REASON_LEN = 200

_HIGH_PRIORITIES = frozenset({AdminTask.Priority.HIGH.value, AdminTask.Priority.URGENT.value})


def get_notify_addresses() -> tuple[MaxAddress, ...]:
    """Configured operator recipients; empty = mechanism off.

    Since DRF-1559 the setting comes in two shapes and the choice between
    them lives in one place — :func:`apps.channels.max.addressing.operator_addresses`.
    A non-empty ``HANDOFF_NOTIFY_MAX_USER_IDS`` (people, valid for any of
    our bots) REPLACES ``HANDOFF_NOTIFY_MAX_CHAT_IDS`` (dialogs, valid only
    for the bot whose dialog they were copied out of) rather than adding to
    it: during the migration both would name the same human, and the union
    would message them twice per event.

    **Operator-facing only.** This is ONE GLOBAL list with no tenant
    binding, so it is never a stand-in for a salon's own address: on the
    pilot all ten salons resolved to a single hand-typed dialog, which
    would have shown each salon the others' bookings. The two salon-side
    readers (booking notice, internal chat) were removed by the owner's
    decision of 2026-09-07 and must not come back — that
    ``channel=fallback`` is what answered 404 alongside the master
    notification (`docs/OPEN_DECISIONS.md` §55, §60).

    What is left addresses the OPERATOR — the person on the other end of
    an escalation and of an LLM-health alert — for whom «one shared
    recipient, no tenant» is the intent rather than a defect. Mind the
    mine underneath: those three paths run outside any ``bot_scope``, and
    that is the only reason a dialog-shaped entry still works for them.
    The first legitimate move of an escalation under a salon bot repeats
    the 404 — migrate that recipient to ``HANDOFF_NOTIFY_MAX_USER_IDS``
    before making it.
    """

    return operator_addresses()


def get_notify_chat_ids() -> list[str]:
    """Только диалоговые получатели — совместимость для читателей настройки.

    Оставлено, потому что ``apps/llm/health.py`` и пара сообщений в логах
    спрашивают именно «настроен ли запасной канал», а не «каким ключом он
    адресуется». Для ОТПРАВКИ использовать :func:`get_notify_addresses`:
    этот список пуст, когда настроены люди, и вызывающий, спутавший одно
    с другим, замолчит вместо того, чтобы отправить.
    """

    return [c for c in getattr(settings, "HANDOFF_NOTIFY_MAX_CHAT_IDS", []) if c]


def admin_task_url(task_id: object) -> str:
    """Direct admin change-link for the task; "" when base is unset."""

    base = getattr(settings, "HANDOFF_ADMIN_BASE_URL", "").rstrip("/")
    if not base:
        return ""
    return f"{base}/admin/handoff/admintask/{task_id}/change/"


def build_admin_task_notification(task: AdminTask) -> str:
    """Format the operator-facing text for a fresh AdminTask.

    Minimum-PII by contract: tenant name, reason, time, task id,
    conversation id, admin link. Never the transcript, never the
    client's phone. HIGH/URGENT priorities get a distinct header —
    the operator reads notifications on the run.
    """

    if task.priority in _HIGH_PRIORITIES:
        header = f"🚨 Эскалация к человеку — ПРИОРИТЕТ {task.priority.upper()}"
    else:
        header = "📋 Эскалация к человеку"
    task_type_label = AdminTask.TaskType(task.task_type).label
    reason = (task.reason or "").strip()[:_MAX_REASON_LEN]
    reason_part = f"{task_type_label} — {reason}" if reason else task_type_label
    when = timezone.localtime(task.created_at, salon_zone(task.tenant)).strftime("%d.%m.%Y %H:%M")
    lines = [
        header,
        f"Салон: {task.tenant.name}",
        f"Причина: {reason_part}",
        f"Время: {when}",
        f"Задача: {task.id}",
        f"Диалог: {task.conversation_id}",
    ]
    url = admin_task_url(task.id)
    if url:
        lines.append(f"Открыть: {url}")
    return "\n".join(lines)


def send_max_notification(
    *,
    text: str,
    chat_ids: Sequence[str] = (),
    user_ids: Sequence[str] = (),
    addresses: Sequence[MaxAddress] = (),
    timeout: float = _SEND_TIMEOUT,
    on_failure: Callable[[str, Exception], None] | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> int:
    """Fan out ``text`` to each MAX recipient, best-effort. Returns failures.

    ``attachments`` (DRF-2785) — e.g. the master's «✅ Подтверждаю» keyboard;
    passed to ``send_message`` only when given, so every existing caller
    sends exactly what it sent before.

    Two recipient lists, because there are two kinds of address and only
    one of them survives a change of sending bot (DRF-1558):

    * ``user_ids`` — ``BotUser.channel_user_id``. The person. **This is
      what a recipient resolved from our own database must use**: the
      ``chat_id`` stored next to it names a dialog with whichever bot
      wrote first, and a different bot sending there gets 404
      ``dialog.not.found``.
    * ``chat_ids`` — a dialog id an operator configured by hand
      (``HANDOFF_NOTIFY_MAX_CHAT_IDS``, ``Tenant.manager_chat_id``).
      We have no person id for those, so they stay as they are and
      inherit the same limitation: they only work for the bot whose
      dialog they were copied out of.

    ``addresses`` (DRF-1559) is the third and preferred form: a
    :class:`~apps.channels.max.addressing.MaxAddress` already carries which
    of the two keys it is, so a caller that got its recipient from config
    never has to branch. It is merged into the two lists below.

    All three may be given; each recipient is addressed by its own key.

    Every recipient is isolated: an exception on one address is logged
    (and reported via ``on_failure``) but never cancels the remaining
    sends. No retries — the sync path stays short by design.
    """

    extra_chat_ids, extra_user_ids = split_addresses(addresses)
    chat_ids = [*chat_ids, *extra_chat_ids]
    user_ids = [*user_ids, *extra_user_ids]

    failures = 0
    for user_id in user_ids:
        try:
            if attachments:
                send_message(user_id=user_id, text=text, timeout=timeout, attachments=attachments)
            else:
                send_message(user_id=user_id, text=text, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — best-effort by contract
            failures += 1
            logger.warning(
                "handoff.notify.send_failed user_id=%s exc=%s",
                user_id,
                exc,
            )
            if on_failure is not None:
                try:
                    on_failure(user_id, exc)
                except Exception:  # noqa: BLE001 — the hook is best-effort too
                    logger.exception("handoff.notify.on_failure_hook_failed user_id=%s", user_id)
    for chat_id in chat_ids:
        try:
            send_message(chat_id=chat_id, text=text, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — best-effort by contract
            failures += 1
            logger.warning(
                "handoff.notify.send_failed chat_id=%s exc=%s",
                chat_id,
                exc,
            )
            if on_failure is not None:
                try:
                    on_failure(chat_id, exc)
                except Exception:  # noqa: BLE001 — the hook is best-effort too
                    logger.exception("handoff.notify.on_failure_hook_failed chat_id=%s", chat_id)
    return failures


def notify_admin_task_created(task: AdminTask) -> None:
    """on_commit entry point from ``create_admin_task``. NEVER raises.

    Register via ``transaction.on_commit`` so a rolled-back handoff
    never notifies. With an empty recipient setting this is a silent
    no-op — no network, no warning logs.
    """

    # DRF-2118 — персонал салона узнаёт о клиенте, который ждёт человека, в
    # салонном боте: единый формат уведомления-решения с кнопками
    # «Открыть диалог» / «Вернуть Ayla». Операторский канал ниже — как был:
    # это другой адресат (оператор платформы), и он не отменяется.
    _notify_salon_staff(task)

    try:
        recipients = get_notify_addresses()
        if not recipients:
            return  # fully disabled (§3.1)
        text = build_admin_task_notification(task)

        def _audit_failure(address: str, exc: Exception) -> None:
            _write_notify_failure_audit(task, address, exc)

        failures = send_max_notification(text=text, addresses=recipients, on_failure=_audit_failure)
        if failures == 0:
            logger.info(
                "handoff.notify.sent task=%s recipients=%d addressed_by=%s",
                task.id,
                len(recipients),
                recipients[0].key,
            )
    except Exception:  # noqa: BLE001 — hard containment (§3.3)
        logger.exception("handoff.notify.unexpected task=%s", getattr(task, "id", None))


def _notify_salon_staff(task: AdminTask) -> None:
    """Тип 1 DRF-2118 — владельцу/админу салона от салонного бота. Никогда не бросает."""

    try:
        from apps.channels.max import salon_notify

        salon_notify.notify(salon_notify.handoff_waiting_notice(task))
    except Exception:  # noqa: BLE001 — операторский канал ниже важнее сбоя здесь
        logger.exception("handoff.notify.salon_staff_failed task=%s", getattr(task, "id", None))


def build_unclaimed_notification(task: AdminTask, *, waited_minutes: int) -> str:
    """Format the «nobody took this» nudge (DRF-1488).

    Same minimum-PII contract as the creation notice, plus the two facts
    the creation notice could not carry because they did not exist yet:
    how long the task has been waiting, and who it is addressed to. The
    addressee line is the whole point — the pilot's ten tasks were
    addressed to nobody, so nobody could be reminded.

    The addressee is a STAFF identifier (a Django username or a queue
    label), and it is a class of data §Minimum PII does not list, so the
    decision is made here rather than by default: it goes in. The recipient
    is the operators' own chat, the value names a colleague on shift and
    never a client, and a nudge that cannot say whose task is late asks
    everybody and reaches nobody — which is the failure being fixed. The
    client-facing rules are untouched: nothing about the person on the
    other end of the dialog appears here, and DRF-1039 (never pass the
    client's phone) holds as before.
    """

    task_type_label = AdminTask.TaskType(task.task_type).label
    lines = [
        "⏰ Эскалация без ответа",
        f"Салон: {task.tenant.name}",
        f"Тип: {task_type_label}",
        f"Ждёт: {waited_minutes} мин",
        f"Адресат: {task.addressee or 'НЕ НАЗНАЧЕН'}",
        f"Задача: {task.id}",
        f"Диалог: {task.conversation_id}",
        "Клиенту в это время бот не отвечает.",
    ]
    url = admin_task_url(task.id)
    if url:
        lines.append(f"Открыть: {url}")
    return "\n".join(lines)


def notify_admin_task_unclaimed(task: AdminTask, *, waited_minutes: int) -> None:
    """Push the overdue nudge to the operator chats. NEVER raises.

    Same containment as :func:`notify_admin_task_created`: an unreachable
    messenger must not stop the sweep from stamping the remaining tasks.
    Disabled (silently, no network) when no recipients are configured.
    """

    try:
        recipients = get_notify_addresses()
        if not recipients:
            return  # fully disabled (§3.1)
        text = build_unclaimed_notification(task, waited_minutes=waited_minutes)

        def _audit_failure(address: str, exc: Exception) -> None:
            _write_notify_failure_audit(task, address, exc)

        failures = send_max_notification(text=text, addresses=recipients, on_failure=_audit_failure)
        if failures == 0:
            logger.info(
                "handoff.notify.unclaimed_sent task=%s recipients=%d waited_minutes=%d "
                "addressed_by=%s",
                task.id,
                len(recipients),
                waited_minutes,
                recipients[0].key,
            )
    except Exception:  # noqa: BLE001 — hard containment (§3.3)
        logger.exception("handoff.notify.unclaimed_unexpected task=%s", getattr(task, "id", None))


def _write_notify_failure_audit(task: AdminTask, address: str, exc: Exception) -> None:
    """Audit a failed notification so the gap is visible after the fact.

    Ключ payload переименован ``chat_id`` → ``address`` (DRF-1559): под ним
    теперь может лежать и идентификатор человека, и идентификатор диалога.
    Оставить прежнее имя значило бы, что запись о сбое доставки называет
    получателя не тем, чем он был, — а читают её именно тогда, когда
    выясняют, кому не дошло. По репозиторию этот ключ никто не читает:
    единственный тест на эту запись проверяет её наличие, не содержимое.
    """

    try:
        write_audit(
            "handoff.notify_failed",
            target="AdminTask",
            target_id=task.id,
            payload={
                "conversation_id": str(task.conversation_id),
                "address": str(address),
                "error": f"{type(exc).__name__}: {exc}"[:200],
            },
        )
    except Exception:  # noqa: BLE001 — the audit row is best-effort too
        logger.exception("handoff.notify.audit_failed task=%s", task.id)


# ---------------------------------------------------------------------------
# DRF-2213 Q1 п.1а — a safety reply went out over the operator
# ---------------------------------------------------------------------------

#: The signal names what happened, never what the client wrote: the operator
#: opens the dialogue to read it, where access is logged (client_scope).
SAFETY_REPLY_SIGNAL_TEXT = (
    "Ayla отправила клиенту экстренный ответ (кризис или неотложка), пока "
    "диалог ведёт оператор. Текст клиента сюда не пересылается — откройте "
    "диалог."
)


def _open_handoff_task(*, conversation: Any, channel: str, channel_user_id: str) -> Any:
    """The open HANDOFF task a muted turn belongs to — same reach as
    ``orchestrator.handoff.global_handoff_muted``: this conversation, or any
    BotUser of the same channel identity (the task may sit in a salon queue)."""

    from apps.identity.models import BotUser

    open_statuses = (AdminTask.Status.OPEN, AdminTask.Status.IN_PROGRESS)
    task = (
        AdminTask.all_tenants.filter(conversation=conversation, status__in=open_statuses)
        .order_by("-created_at")
        .first()
    )
    if task is not None or not channel_user_id:
        return task
    return (
        AdminTask.all_tenants.filter(
            bot_user_id__in=BotUser.all_tenants.filter(
                channel=channel, channel_user_id=channel_user_id
            ).values("id"),
            task_type=AdminTask.TaskType.HANDOFF,
            status__in=open_statuses,
        )
        .order_by("-created_at")
        .first()
    )


def notify_safety_reply_during_handoff(
    *, conversation: Any, channel: str = "", channel_user_id: str = ""
) -> None:
    """Tell the operator a crisis / emergency reply went out over them. NEVER raises.

    Owner decision «все по рекомендациям» (CD §72, DRF-2213 Q1 п.1а): the
    reply itself is N-1 (always answered); the operator must not learn about
    it only from the history. Routed where the task lives:

    * a salon's task → its staff through ``salon_notify`` (kind ``handoff``);
    * the platform's task (the tenant-less global bot) → the platform
      operators' channel (``HANDOFF_NOTIFY_MAX_*``).

    No new ``AdminTask`` (п.1б) — the operator already has one. No client
    text in either signal.
    """

    try:
        from apps.identity.constants import GLOBAL_BOT_TENANT_SLUG

        task = _open_handoff_task(
            conversation=conversation, channel=channel, channel_user_id=channel_user_id
        )
        tenant = getattr(task, "tenant", None) or getattr(conversation, "tenant", None)
        if getattr(tenant, "slug", "") == GLOBAL_BOT_TENANT_SLUG:
            recipients = get_notify_addresses()
            if not recipients:
                return
            url = admin_task_url(task.id) if task is not None else ""
            text = SAFETY_REPLY_SIGNAL_TEXT + (f"\n{url}" if url else "")
            send_max_notification(text=text, addresses=recipients)
            logger.info(
                "handoff.notify.safety_reply_signalled route=platform task=%s",
                getattr(task, "id", None),
            )
            return

        from apps.channels.max import salon_notify

        salon_notify.notify(salon_notify.safety_reply_notice(conversation, task, tenant=tenant))
        logger.info(
            "handoff.notify.safety_reply_signalled route=salon task=%s",
            getattr(task, "id", None),
        )
    except Exception:  # noqa: BLE001 — the reply already went out; the signal is best-effort
        logger.exception(
            "handoff.notify.safety_reply_signal_failed conversation=%s",
            getattr(conversation, "id", None),
        )
