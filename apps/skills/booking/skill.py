"""Booking skill — 4-tool LLM-use flow (DRF-839 / Phase 1 / B3).

Two-call LLM loop, mirroring :class:`apps.skills.faq.skill.FAQSkill`:

1. **First LLM call** with all 4 booking tools registered. The model
   either replies directly (small-talk / clarifying question) or emits
   exactly one tool call.
2. **Tool dispatch** — execute the chosen handler with the YClients
   client. The handler returns a :class:`BookingToolResult` carrying
   the tool output + the master/slot allow-sets the next call may
   reference.
3. **Second LLM call** with the tool payload spliced back into the
   system prompt → produces the natural-language reply.

### Anti-hallucination

The booking-tools handlers validate ``master_id`` and ``service_id``
against pre-fetched allow-sets. A hallucinated ID short-circuits to
``should_handoff=True`` with ``handoff_reason="booking_invalid_master_id"``
(or ``..._service_id``). The system prompt also tells the model to
never invent IDs — that's the first line of defence; this validator
is the second.

### Health-check gate

A master×service pair Ayla marks as needing a health check can't be
booked through the bot without a human in the loop. The skill resolves
the verdict BEFORE the confirm call and, if the gate fires, returns
``should_handoff=True`` with reason ``booking_health_check_required``.

The source depends on the path (see ``_service_requires_health_check``):
the legacy YClients path reads ``CatalogService.requires_health_check``;
the Ayla REST path reads the RESOLVED per-edge
``MasterService.resolved_requires_health_check`` (DRF-1353), mirrored
from Ayla's escalate-only OR of template floor → salon service →
specialist. Unknown → gate closed.

**DRF-1545 (owner, 06.09.2026 — ``docs/OPEN_DECISIONS.md`` §36).** Two
things are settled here and are not tuning knobs:

* **No salon can switch the gate off.** The per-tenant allowlist
  ``BOOKING_HEALTH_CHECK_GATE_DISABLED_TENANTS`` is gone as a mechanism.
  The duty to ask belongs to the procedure, not to the venue.
* **A gate that fires hands the person to a human — it does not ask.**
  The gate is one boolean; it never reads the contraindication text, and
  on 06.09.2026 not one of 265 mirrored services had any. Asking "any
  contraindications?" with nothing behind it buys a tick-box, not a
  safety check — «видимость защиты, а не защита».

  This is not a special case invented for the health gate. It is the
  conversation canon's general admission rule (v1.1 §8, read in
  ``docs/OPEN_DECISIONS.md`` §40.2 п.1): **a question is permitted only
  when the answer can change admissibility, ranking, or a required
  execution parameter.** With no text to ask about and no branch the
  answer could move, the question is not merely useless — it is not
  admissible. Handing over is what the rule leaves.

  The handover is the escalation that already exists (DRF-1015):
  ``should_handoff=True`` → ``_dispatch_skill_handoff`` →
  ``apps.handoff.services.create_admin_task`` → the operator queue, the
  ``HUMAN_HANDOFF`` flip and its silence notices. Canon §40.3 (а)
  forbids building a second one, and ``task_type`` must stay
  ``HANDOFF``: ``orchestrator.handoff.global_handoff_muted`` filters on
  it, so any other type would silently drop the cross-dialog mute the
  person depends on (DRF-1486).

  The handoff log line records whether contraindication text existed, so
  the day Ayla starts sending it shows up instead of being guessed at.

Scope, stated plainly: this is the conversational channel's routing
policy, not a bot-wide interlock. No other booking entry point of the bot
reads the flag. The catalog enforces its own gate server-side when the
booking is created (DRF-2614; see ``_service_requires_health_check``).

### Deterministic callback short-circuits

Booking-flow button taps (``cb:book:pick_master:`` /
``cb:book:pick_date:`` / ``cb:book:pick_slot:``) bypass the Phase-1 LLM
entirely. Their payloads are self-contained (ids + date/slot), so
``handle()`` validates them against live tenant data and renders the
next step — date picker, slot cards, or the confirm preview —
deterministically. pick_slot additionally re-checks slot availability
and reuses an identical active pending on duplicate taps (RB1.1-D05).

### Handoff reasons (locked vocabulary)

* ``booking_no_masters`` — show_masters returned empty.
* ``booking_yclients_failure`` — any YClients failure path.
* ``booking_provider_failure`` — LLM router lookup failed (missing API
  key, GrowthBook flag off, circuit-broken). Same friendly handoff text
  as the YClients path so the customer never sees a raw 500.
* ``booking_invalid_master_id`` — LLM hallucinated.
* ``booking_invalid_service_id`` — LLM hallucinated.
* ``booking_health_check_required`` — gated service.
* ``booking_unknown_tool`` — LLM emitted a tool we don't expose.

### Async-from-sync bridge

Same pattern as FAQ: ``handle()`` is sync, two ``asyncio.run`` calls
wrap the async provider methods, ORM writes (BookingRequest /
BookingReminder) happen in the outer sync scope so Django's "no sync
ORM in async context" guard doesn't fire.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Set as AbstractSet
from datetime import datetime, timedelta
from typing import Any, ClassVar, NamedTuple

from django.utils import timezone

from apps.audit.services import write_audit
from apps.booking.models import PendingBookingAction
from apps.bookings.keyboards import (
    CALLBACK_BOOK_MORE_DATES_PREFIX,
    CALLBACK_BOOK_PICK_DATE_PREFIX,
    CALLBACK_BOOK_PICK_MASTER_PREFIX,
    CALLBACK_BOOK_PICK_PART_PREFIX,
    CALLBACK_BOOK_PICK_SLOT_PREFIX,
    confirm_2_button,
)
from apps.bookings.pending_actions import (
    is_cancel_text,
    is_confirm_text,
    latest_relevant_pending,
)
from apps.events.services import emit
from apps.events.vocabulary import BOOKING_FLOW_STATE_WRITE_FAILED, SKILL_DISPATCHED
from apps.integrations.ayla.health_check import HANDOFF_TEXT
from apps.integrations.yclients import YClientsAPIError, YClientsUnavailableError
from apps.llm.protocol import CompletionResult, LLMError, ToolCall
from apps.persona.voice import DEFAULT_SALON_PERSONA
from apps.skills.base import SkillContext, SkillResult
from apps.skills.booking.lookup import (
    booking_mutation_flow,
    is_booking_request,
    is_cancel_request,
    is_personal_booking_lookup,
    looks_like_flow_selection,
)
from apps.orchestrator.time_preference import (
    PART_CHIP_LABELS,
    PART_ORDER,
    PART_PHRASES,
    PART_RANGE_HINTS,
    TimePreference,
    day_label,
    describe,
    load_time_preference,
    local_today,
    part_of_iso_datetime,
    resolve_date,
)
from apps.integrations.ayla.offer_refusal import OFFER_NOT_SELLABLE_SLUG, client_text_for
from apps.skills.booking.provider import YClientsScheduleUnavailableError
from apps.skills.booking.prompts import BrandVoiceConfig, build_booking_prompt
from apps.skills.booking.tools import (
    INVALID_ARGUMENT,
    BOOKING_TOOL_SPECS,
    BUY_CERTIFICATE_TOOL_SPEC,
    CALC_PRICE_TOOL_SPEC,
    CANCEL_BOOKING_TOOL_SPEC,
    CONFIRM_BOOKING_TOOL_SPEC,
    RESCHEDULE_BOOKING_TOOL_SPEC,
    SCHEDULE_UNAVAILABLE_TEXT,
    SHOW_MASTERS_TOOL_SPEC,
    SHOW_MY_BOOKINGS_TOOL_SPEC,
    SHOW_SLOTS_TOOL_SPEC,
    BookingToolResult,
    PendingPreview,
    _booking_via_ayla,
    _coerce_id,
    _format_confirm_preview,
    _salon_address_line,
    _id_key,
    _to_slot_candidate,
    build_master_lookup,
    build_service_lookup,
    buy_certificate,
    calc_price,
    cancel_booking,
    confirm_booking,
    get_active_booking_tool_specs,
    reschedule_booking,
    show_masters,
    show_my_bookings,
    show_slots,
)
from apps.skills.registry import register
from apps.tenancy.timezones import salon_zone

logger = logging.getLogger(__name__)


# Sprint 7 hardcoded brand voice — same default as FAQ. Sprint 8
# PromptRegistry lifts this into a per-tenant config.
_DEFAULT_BRAND_VOICE = BrandVoiceConfig(
    persona=DEFAULT_SALON_PERSONA,
    tone="дружелюбный, краткий, без канцелярита",
    forbidden=(
        "гарантирую",
        "100%",
        "лучшие в городе",
        "уникальная технология",
    ),
)


_FALLBACK_HANDOFF_TEXT = "Не получилось оформить запись — переключаю на менеджера, он подскажет."

# DRF-1005 §3.3: the health-check handoff is a POLICY (the service needs a
# consultation before booking), not a failure — the generic failure text
# above would mislead the user into thinking something broke.
#
# DRF-1614 / §98: the sentence itself now comes from the shared module.
# It used to read «Для этой услуги нужна консультация — передаю менеджеру,
# он поможет с записью.» — same meaning, different words from the other
# two surfaces. §98 requires all three (Mini App, admin console, internal
# REST) to say ONE calm sentence, and one sentence cannot live in three
# files. The local name is kept so the two call sites below read the same
# as before.
_HEALTH_CHECK_HANDOFF_TEXT = HANDOFF_TEXT

# Deterministic prompt shown when the master-cards keyboard is sent.
# Buttons carry the data — text only frames the choice. Kept short
# because MAX inline_keyboard wraps below the message body and the
# user reads the buttons, not the prose.
_MASTER_PICK_PROMPT = "Выбери мастера:"

# Same pattern for slot picking after show_slots returns candidates.
_SLOT_PICK_PROMPT = "Выбери время:"

# Date picker — shown after master pick, before slot listing.
_DATE_PICK_PROMPT = "Выбери дату:"

# DRF-1474 — the SAME picker, expanded. Live pilot 04.09:
#
#     12:15:13  бот  Выберите дату:          [Сегодня · Завтра · 7 сен · Выбрать дату]
#     12:15:17  бот  Выберите дату:          [Сегодня … 17 сен — двенадцать кнопок]
#
# The owner read that as the bot saying the same thing twice, four seconds
# apart, and it is hard to read any other way: nothing was sent twice — the
# person tapped «Выбрать дату» and the expansion re-used the collapsed
# picker's header, so the only thing that changed was a keyboard the
# transcript does not show. A second message must not be able to arrive
# wearing the first one's words; the header now says which of the two it is.
_DATE_PICK_ALL_PROMPT = "Все свободные даты:"
_DATE_PICKER_FALLBACK_NO_DATES = "У выбранного мастера нет свободных дат в ближайшее время."

# Приёмка пилота 09.11.2026: бот нашёл трёх мастеров, первый же тап дал
# «нет свободных дат» — и ни одной кнопки. Замер на стенде в тот же день:
# из 33 продаваемых мастеров у 24 нет ни одного рабочего часа в Ayla, так
# что этот тупик — типичный исход, а не редкость. Вместо тупика бот
# предлагает других мастеров той же услуги. Кого уже проверили и у кого
# дат не нашлось, он помнит в ``skill_state[_NO_DATES_STATE_KEY]`` и по
# кругу не водит; когда проверены все — говорит об этом прямо.
_NO_DATES_OTHER_MASTERS_PROMPT = (
    "У выбранного мастера нет свободных дат в ближайшее время. "
    "Эту услугу оказывают и другие мастера — выбери, к кому записаться:"
)
_NO_DATES_NOBODY_LEFT = (
    "У выбранного мастера нет свободных дат в ближайшее время. "
    "У других мастеров этой услуги свободных дат тоже не нашлось."
)
_NO_DATES_STATE_KEY = "booking_no_dates"
_NO_DATES_STATE_TTL = timedelta(minutes=30)
_NO_DATES_MAX_OTHER_MASTERS = 5

# ── DRF-1325: the human-time half of the flow ─────────────────────────────
#
# The wording rule behind every line below: name what the user asked for in
# their own words before answering it. The pilot defect was not a wrong date
# — it was a request that vanished without a trace, so the person had no way
# to know it had been dropped.
#
# Nothing here claims a time is free. «Свободно» describes the schedule read
# the flow just performed; the authoritative answer is still `create` with
# its 409 (docs/OD_SALON_P0_CONTRACT.md).
_PART_PICK_PROMPT = "Когда удобно {day}?"
_PART_SLOT_PROMPT = "{day}, {part} — выбери время:"
_HEARD_SLOT_PROMPT = "Была просьба: {heard} — вот что есть:"
_DAY_UNAVAILABLE_PROMPT = "На {day} у мастера свободного времени нет. Вот ближайшие дни:"
# DRF-1490 — the same sentence, for the case where there is nothing to put
# under it. «Вот ближайшие дни:» ends in a colon and promises a list; a
# message that ends on that colon with no keyboard is the bot pointing at
# something that is not there. When the schedule read comes back with no
# other free day (or does not come back at all), the reply has to stop
# promising instead of promising and not delivering.
_DAY_UNAVAILABLE_NO_DATES = (
    "На {day} у мастера свободного времени нет, "
    "других свободных дней у него сейчас не вижу. Выбери другого мастера."
)
_PART_UNAVAILABLE_PROMPT = "{day} {part} у мастера свободного времени нет. Есть так:"
_PART_EMPTY_PROMPT = "Свободного времени на {part} в этот день нет. Вот весь день:"

# «Точное время» — the escape hatch out of the chips into the full list of
# the day. It must exist: chips are a shortcut for the common case, never a
# cage, and somebody who wants 15:45 specifically has to be able to get it.
_LABEL_EXACT_TIME = "Точное время"

# Same role one step earlier: out of the three day chips into every free day
# the master has.
_LABEL_PICK_DATE = "Выбрать дату"

# Number of day chips before «Выбрать дату» takes over. Three, because
# «Сегодня / Завтра / Послезавтра» is the vocabulary people actually use for
# a booking; past that a chip needs a date on it anyway, and a list of dates
# is what the full picker already is.
_MAX_DAY_CHIPS = 3

# ── Deterministic booking-callback refusals (DRF-1473) ────────────────────
#
# The guard below is right to refuse an incomplete tap; what it was wrong
# about was WHY. Every refusal on this path used to answer «Контекст записи
# устарел», whatever had actually happened, and three of the four things that
# reach it have nothing to do with time. On 04.09.2026 the owner tapped a slot
# ELEVEN SECONDS after it was drawn and was told his context had expired; the
# real cause was a specialist roster truncated at page 1 of a paginated feed
# (fixed in ``apps.integrations.ayla.booking_client.get_masters``). The lie
# cost twice: the person could not tell what to do next, and the engineer
# reading the journal was sent to look at expiry windows.
#
# So the refusals are split by cause, in the text AND in the log, and each
# text says only what is true of its own branch:
#
# * ``_STALE_CONTEXT_TEXT`` — something genuinely ran out of time. The ONLY
#   branch that may say «устарел»: a tapped slot that is now in the past.
# * ``_BROKEN_CALLBACK_TEXT`` — the payload did not carry what the step
#   needs (no service id, unparsable id, malformed datetime). Nothing
#   expired; the button itself is unusable.
# * ``_CONTEXT_GONE_TEXT`` — the payload parsed fine, but the master or the
#   service it names is not in the tenant's live data. Either the salon
#   changed under the keyboard, or — the pilot's case — the flow could not
#   see the whole roster.
#
# Every one of them exits through :func:`_refuse_callback`, which is what
# guarantees the journal line and the user's line agree.
_STALE_CONTEXT_TEXT = "Контекст записи устарел. Начни выбор услуги заново."
_BROKEN_CALLBACK_TEXT = (
    "Эта кнопка пришла без части данных — не вижу, что было выбрано. "
    "Выбери услугу ещё раз, пожалуйста."
)
_CONTEXT_GONE_TEXT = (
    "Не нахожу этого мастера или эту услугу в расписании салона. Выбери услугу заново."
)
_SLOT_TAKEN_PROMPT = "Это время уже занято. Выбери другое:"
_SLOT_TAKEN_NO_ALTERNATIVES = (
    "Это время уже занято, и на эту дату свободного времени больше нет. Выбери другую дату:"
)
# DRF-1490 / OPEN_DECISIONS §25 п.5 — «выберите другую дату» without a date
# picker is an instruction the person cannot follow: the free-text branch of
# the flow does not know which master they were on. The line above now ships
# with the picker; this one is what is said when the master genuinely has no
# other free day, and it names a step that exists.
_SLOT_TAKEN_NO_DATES = (
    "Это время уже занято, и других свободных дат у этого мастера сейчас не вижу. "
    "Выбери другого мастера."
)

# How many dates to render in the picker. YClients usually returns
# a 30-day window; trimming keeps the keyboard tappable on mobile.
_MAX_DATE_BUTTONS = 14

# ── DRF-1490: the same ceiling, for slots ─────────────────────────────────
#
# The date picker has had a cap since it was written; the slot picker never
# did. It renders one row per slot with no upper bound, and the only thing
# standing between it and MAX's hard limit of 29 rows
# (``apps.channels.max.outbound.MAX_KEYBOARD_ROWS``) is a truncation that
# happens on the transport: the tail is dropped, one WARNING is logged, and
# the person is shown a keyboard that looks complete. They cannot tell that
# slots were withheld, so they read the list as «это всё, что есть» — the
# bot lying by omission about a salon's availability.
#
# 24 is a full twelve-hour day at half-hour granularity (09:00–21:00), i.e.
# every list a normal salon day produces still renders whole. It bites where
# the transport cap used to: fifteen-minute grids, where an unfiltered day
# is 40-48 rows. And it leaves five rows of headroom under MAX's 29, so a
# capped keyboard can never reach the limit that drops the message wholesale.
#
# The cap alone would only move the silent truncation one layer up, so it
# never travels alone: :func:`_slot_pick_reply` appends
# :data:`_SLOT_OVERFLOW_SUFFIX` whenever it bites, and the person is told
# both that the list is partial and how to reach the rest.
_MAX_SLOT_BUTTONS = 24

_SLOT_OVERFLOW_SUFFIX = (
    "\n\nПоказываю первые {shown} из {total}. "
    "Если нужного времени в списке нет — напиши, во сколько тебе удобно."
)

# E0#1 Variant A (founder verdict 2026-06-02) — cap on pre-injected
# master roster size. Pilot salons have 5-15 masters; larger tenants
# get top-N + ordered fallback so the system prompt token budget stays
# bounded. The remaining masters are still reachable via the standard
# `show_masters` tool call path — pre-injection is the first-line
# anti-hallucination defence, not the only resolver.
_KNOWN_MASTERS_ROSTER_CAP = 20


# D-10 — booking-flow continuation state. Written to
# ``Conversation.skill_state[_FLOW_STATE_KEY]`` when a mutation-request
# turn («Перенеси мою запись») ends with a bookings listing instead of
# a tool preview (the disambiguation question). While fresh, the skill
# claims follow-up turns and grounds the Phase-1 LLM call with the
# stored bookings + current local time so a single call can resolve
# «Первую, на 9 августа в 20:00» → reschedule_booking(record_id, ISO).
# Same 10-minute TTL as the PendingBookingAction preview window.
_FLOW_STATE_KEY = "booking_flow"
_FLOW_STATE_TTL = timedelta(minutes=10)
_FLOW_STAGE_AWAITING_SELECTION = "awaiting_selection"

_FLOW_ABORT_REPLIES = {
    "reschedule": "Хорошо, не переношу запись. Если передумаешь — напиши.",
    "cancel": "Хорошо, не отменяю запись. Если передумаешь — напиши.",
}


# Audit / event slugs.
EVENT_BOOKING_HANDLED = "booking.handled"
EVENT_BOOKING_HANDOFF = "booking.handoff"
# DRF-1005: owner-required trace for every evaluation where something
# disabled the health-check gate for a tenant — "отключение медицинской
# проверки должно быть прослеживаемым, а не невидимым".
#
# DRF-1545 removed the only thing that could disable it, so nothing writes
# this action today and no booking path may start writing one without a
# switch to name. The slug is kept deliberately: the requirement that a
# disabling be auditable outlives the switch that was audited, and a future
# override that appears without this row would be exactly the invisible
# disabling the owner ruled out. ``TestHealthGateNoTenantOverride`` guards
# both halves — the name survives, no writer does.
EVENT_BOOKING_HEALTH_GATE_DISABLED = "booking.health_check_gate_disabled"


# Confidence values — booking is mostly deterministic so we report a
# binary signal: ``1.0`` when a tool ran cleanly, ``None`` when no tool
# was needed (small talk), and we set ``should_handoff`` instead of a
# low confidence score for error paths (cleaner for the O2 pipeline).
_CONFIDENCE_OK = 1.0


# Booking keyword fallback — only fires when ``ctx.intent`` is absent
# (tests, Sprint-3 callers). The intent classifier owns booking
# detection in production.
_BOOKING_KEYWORDS: tuple[str, ...] = (
    "запиши",
    "записаться",
    "запись",
    "забронир",
    "хочу на",
    # B5 / DRF-841 — customer-initiated cancel + reschedule keywords.
    # These nudge the keyword fallback into the booking skill when the
    # intent classifier isn't around (tests, legacy callers). The LLM
    # tool selection still owns the actual cancel-vs-reschedule pick.
    "отмени",
    "отменить",
    "перенес",
    "перенести",
    # B6 / DRF-842 — price / promo questions route into the booking
    # skill so calc_price is reachable from the keyword fallback path.
    "сколько стоит",
    "сколько будет",
    "цена",
    "промокод",
    # B7 / DRF-843 — buy_certificate keyword fallback.
    "сертификат",
    "подарочн",
)


@register
class BookingSkill:
    """4-tool booking flow.

    Two LLM calls + one tool dispatch + idempotent ORM write +
    handoff-on-error.
    """

    name: ClassVar[str] = "booking"

    def matches(self, context: SkillContext) -> bool:
        # Booking-flow callback taps (2026-05-21 UX). User tapped a
        # button from a prior booking reply; the tapped button's payload
        # carries the deterministic prefix. Take these before the intent
        # classifier — the prefixes are unambiguous and the classifier
        # might mis-route a bare numeric string / ISO datetime.
        #   * cb:book:pick_master:<staff_id>:<service_id>              — master cards (#505)
        #   * cb:book:pick_date:<master_id>:<date>:<service_id>        — date picker (#517 fixup)
        #   * cb:book:pick_slot:<master_id>:<service_id>:<iso_datetime> — slot cards (#513)
        text = (context.message_text or "").strip()
        if text.startswith(CALLBACK_BOOK_PICK_MASTER_PREFIX):
            return True
        if text.startswith(CALLBACK_BOOK_PICK_DATE_PREFIX):
            return True
        if text.startswith(CALLBACK_BOOK_PICK_SLOT_PREFIX):
            return True
        # DRF-1325 — the time chips are booking callbacks like any other.
        if text.startswith(CALLBACK_BOOK_PICK_PART_PREFIX):
            return True
        if text.startswith(CALLBACK_BOOK_MORE_DATES_PREFIX):
            return True

        intent = context.intent
        if intent is not None:
            return intent.intent == "booking"

        # D-10 — active booking-flow continuation claims the turn BEFORE
        # the keyword fallback: «Первую, на 9 августа в 20:00» carries no
        # booking keyword, but a fresh skill_state["booking_flow"] marks
        # it as the disambiguation answer. Ownership is deliberately
        # narrow (review finding #2 — the original unrestricted claim
        # swallowed ANY text for the full 10-minute TTL, so «спасибо»
        # or a fresh «Хочу маникюр» were mis-routed into the flow at
        # two LLM calls per turn). The claim ADDS matches; a non-claim
        # falls through to the normal fallbacks below (review round 2 —
        # an unconditional ``return looks_like_flow_selection(...)``
        # shadowed is_personal_booking_lookup/_legacy_keyword_match for
        # the whole TTL and echo'ed fresh booking requests):
        #   * cb:* texts belong to their dedicated callback skills;
        #   * confirm/cancel vocab is claimed only when NO relevant
        #     PendingBookingAction exists — with one the gate skill
        #     (registered right after this one) owns the turn. Without
        #     one: cancel → the deterministic flow-abort in handle(),
        #     confirm → a Phase-1 replay with flow grounding (review
        #     round 2 — the Phase-1-without-tool-call degradation of
        #     the D-10 root cause ends in a free-text «Подтверждаете?»
        #     with NO pending row; «да» must re-enter the flow, not
        #     echo);
        #   * any other text is claimed only when it looks like a
        #     selection answer (ordinal / date / time / bare number);
        #     otherwise it falls through to the standard fallbacks.
        if not text.startswith("cb:"):
            flow_state = _read_flow_state(context.conversation)
            if flow_state is not None:
                if is_confirm_text(text) or is_cancel_text(text):
                    if (
                        latest_relevant_pending(
                            tenant=context.conversation.tenant,
                            bot_user=context.bot_user,
                        )
                        is None
                    ):
                        return True
                elif looks_like_flow_selection(text):
                    return True

        # E2E-BOT-02A — personal booking lookups ("покажи мои записи",
        # "на когда я записан?") don't always contain the literal
        # "запись" keyword; claim them explicitly on the no-intent
        # fallback path (production webhook dispatch sets no intent).
        if is_personal_booking_lookup(context.message_text):
            return True

        # DRF-1060 / OD-IR1 — natural cancellation phrasings («не приду»,
        # «не смогу прийти», «снимите меня», «передумала») carry none of
        # the _BOOKING_KEYWORDS cancel verbs, so the keyword fallback
        # below never claimed them: the turn fell through to the menu
        # fallback, the person believed they had cancelled, and the visit
        # stayed `confirmed` until it became a no-show (DRF-1048). The
        # predicate is deliberately stricter than the lookup one — it
        # feeds a mutation path — and rejects reschedule-shaped turns
        # («не смогу в среду, можно в четверг?»), so this claim cannot
        # turn a move into a drop.
        if is_cancel_request(context.message_text):
            return True

        # DRF-981 — the booking request phrased as a question. FAQ yields
        # it (``apps.skills.faq.skill.FaqSkill.matches``) reading the
        # SAME predicate, so the turn it steps out of cannot fall
        # through to the menu fallback. Two of these phrasings
        # («Можно записаться на маникюр?») already carry a
        # _BOOKING_KEYWORDS root and would be claimed by the line below
        # — they never reached it, because FAQ is registered first.
        if is_booking_request(context.message_text):
            return True

        return _legacy_keyword_match(context.message_text)

    def handle(self, context: SkillContext) -> SkillResult:
        from apps.llm.router import get_router
        from apps.skills.booking.provider import get_booking_provider

        emit(
            SKILL_DISPATCHED,
            distinct_id=str(context.bot_user.id),
            dialog_id=context.conversation.id,
            properties={"skill": self.name},
        )

        tenant = context.conversation.tenant
        tenant_id = str(tenant.id)
        # Skills retro residual #8: wrap the LLM router lookup in the same
        # fail-soft envelope as the YClients prefetch below. A misconfigured
        # provider (missing API key, circuit-broken, GrowthBook flag off)
        # used to surface as a raw 500 to the customer; now they get the
        # same friendly handoff text + audit row as a YClients outage.
        try:
            provider = get_router().get_provider(tenant, skill=self.name, op="complete")
        except Exception as exc:  # noqa: BLE001
            logger.warning("booking.provider.lookup_failed err=%s", exc)
            return _handoff(
                tool_calls_made=[],
                reason="booking_provider_failure",
                text=_FALLBACK_HANDOFF_TEXT,
                tenant_id=tenant_id,
            )
        model = getattr(provider, "default_completion_model", None) or ""

        # Pre-fetch service catalog up front — used for service_id
        # validation in confirm_booking AND for the health-check gate.
        # Failure is fatal because we can't validate IDs without it.
        try:
            # Provider selection (S1 / #1016): YClients (default) or the Ayla
            # canonical REST bridge behind ``BOOKING_VIA_AYLA_REST``. The
            # adapter presents the YClients-shaped interface the tools expect,
            # so the rest of this flow is provider-agnostic.
            yclients = get_booking_provider(bot_user=context.bot_user)
            services = yclients.get_services()
        except YClientsScheduleUnavailableError as exc:
            # DRF-997: transient 429/outage on the service catalog is NOT a
            # manager handoff. Surface the deterministic retry message so the
            # user can try again in a moment.
            logger.warning("booking.prefetch.schedule_unavailable err=%s", exc)
            return _build_skill_result(
                text=SCHEDULE_UNAVAILABLE_TEXT,
                tool_calls_made=[],
                confidence=_CONFIDENCE_OK,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("booking.prefetch.failed err=%s", exc)
            return _handoff(
                tool_calls_made=[],
                reason="booking_yclients_failure",
                text=_FALLBACK_HANDOFF_TEXT,
                tenant_id=tenant_id,
            )

        allowed_service_ids = {_id_key(s.id) for s in services}
        service_lookup = build_service_lookup(services)

        # ── Master-pick callback short-circuit ──────────────────────
        # User tapped a master-card button (cb:book:pick_master:<id>:<service_id>).
        # Fetch the master's available dates and render them as a date
        # picker. show_slots is NOT dispatched here — it would auto-pick
        # the nearest date and surprise the user (UX feedback 2026-05-21:
        # "меня не спросили про дату"). Date-pick callback fires
        # show_slots(master_id, date_from=<date>, service_id=<id>) on the
        # user's choice.
        text = (context.message_text or "").strip()
        # DRF-1325 — set by the part-of-day chip; narrows the slot list the
        # slot-cards short-circuit renders further down. None = «all times»,
        # which is what every pre-DRF-1325 path produced.
        part_filter: str | None = None
        if text.startswith(CALLBACK_BOOK_PICK_MASTER_PREFIX):
            raw_payload = text[len(CALLBACK_BOOK_PICK_MASTER_PREFIX) :].strip()
            parts = raw_payload.split(":", 1)
            master_id = _coerce_id(parts[0]) if parts else None
            service_id = _coerce_id(parts[1]) if len(parts) > 1 else None
            if master_id is None:
                logger.warning("booking.pick_master.bad_id raw=%r", raw_payload)
                return _build_skill_result(
                    text="Не удалось распознать выбор мастера. Напиши имя ещё раз?",
                    tool_calls_made=[],
                    confidence=None,
                )
            if service_id is None:
                return _refuse_callback(
                    step="pick_master",
                    reason=REFUSAL_MALFORMED_CALLBACK,
                    text=_BROKEN_CALLBACK_TEXT,
                    detail=f"field=service_id raw={raw_payload!r}",
                )
            # CD §69 (DRF-2265): запись, начатая в боте, в боте и заканчивается — не уводить в приложение.
            return _render_date_picker(
                master_id=master_id,
                service_id=service_id,
                yclients=yclients,
                tenant_id=tenant_id,
                tenant=tenant,
                pref=load_time_preference(context.conversation),
                conversation=context.conversation,
            )

        # ── «Выбрать дату» — expand the day chips (DRF-1325) ────────
        # The three chips answer «когда?» for the overwhelming majority
        # of taps; this is the escape hatch for everybody else, and it
        # renders exactly what the picker rendered before this ticket.
        if text.startswith(CALLBACK_BOOK_MORE_DATES_PREFIX):
            payload = text[len(CALLBACK_BOOK_MORE_DATES_PREFIX) :].strip()
            raw_master, _, raw_service = payload.partition(":")
            master_id = _coerce_id(raw_master)
            service_id = _coerce_id(raw_service)
            if master_id is None or service_id is None:
                return _refuse_callback(
                    step="more_dates",
                    reason=REFUSAL_MALFORMED_CALLBACK,
                    text=_BROKEN_CALLBACK_TEXT,
                    detail=f"raw={payload!r}",
                )
            return _render_date_picker(
                master_id=master_id,
                service_id=service_id,
                yclients=yclients,
                tenant_id=tenant_id,
                tenant=tenant,
                pref=None,
                expand_all=True,
                conversation=context.conversation,
            )

        # ── Slot-pick callback short-circuit (RB1.1-D05) ───────────
        # Fully deterministic: parse → validate context against live
        # tenant data → re-check slot availability → confirm preview +
        # PendingBookingAction. No Phase-1 LLM: the stateless tool-choice
        # prompt refused to ground the synthesised UUID query and looped
        # back to show_masters (Wave 1 RB1.1 live gate evidence), so the
        # create flow never reached a preview.
        if text.startswith(CALLBACK_BOOK_PICK_SLOT_PREFIX):
            return _handle_pick_slot_callback(
                text=text,
                context=context,
                tenant=tenant,
                tenant_id=tenant_id,
                yclients=yclients,
                allowed_service_ids=allowed_service_ids,
                service_lookup=service_lookup,
            )

        # ── Date-pick callback short-circuit ────────────────────────
        # User tapped a day chip
        # (cb:book:pick_date:<master_id>:<date>:<service_id>).
        #
        # DRF-1325: this used to synthesise show_slots and dump every free
        # time of the day into a keyboard — the «Выберите время» half of the
        # bare calendar. Now it asks the question a person actually answers
        # («утро / день / вечер») and only then lists times. The parts are
        # derived from the day's ACTUAL slots, so a chip that appears always
        # has something behind it; when only one part has slots the question
        # is pointless and the times are shown straight away.
        if text.startswith(CALLBACK_BOOK_PICK_DATE_PREFIX):
            payload = text[len(CALLBACK_BOOK_PICK_DATE_PREFIX) :].strip()
            try:
                raw_master, raw_date, raw_service = payload.split(":", 2)
            except (TypeError, ValueError):
                logger.warning("booking.pick_date.bad_payload raw=%r", payload)
                return _build_skill_result(
                    text="Не удалось распознать дату. Попробуй ещё раз.",
                    tool_calls_made=[],
                    confidence=None,
                )
            # Flag OFF: int YClients id; flag ON: Ayla UUID string.
            master_id = _coerce_id(raw_master)
            service_id = _coerce_id(raw_service)
            if master_id is None:
                logger.warning("booking.pick_date.bad_payload raw=%r", payload)
                return _build_skill_result(
                    text="Не удалось распознать дату. Попробуй ещё раз.",
                    tool_calls_made=[],
                    confidence=None,
                )
            if service_id is None:
                return _refuse_callback(
                    step="pick_date",
                    reason=REFUSAL_MALFORMED_CALLBACK,
                    text=_BROKEN_CALLBACK_TEXT,
                    detail=f"field=service_id raw={payload!r}",
                )
            return _render_part_picker(
                master_id=master_id,
                service_id=service_id,
                date=raw_date,
                yclients=yclients,
                tenant_id=tenant_id,
                tenant=tenant,
                pref=load_time_preference(context.conversation),
            )

        # ── Part-of-day callback short-circuit (DRF-1325) ───────────
        # cb:book:pick_part:<master_id>:<date>:<part>:<service_id>. Exactly
        # the synth-ToolCall shape the date pick used before this ticket —
        # the ONLY difference is that ``part_filter`` narrows the rendered
        # list to the bucket the user tapped. ``any`` is «Точное время»: the
        # unfiltered list, i.e. the pre-DRF-1325 behaviour, kept reachable.
        if text.startswith(CALLBACK_BOOK_PICK_PART_PREFIX):
            payload = text[len(CALLBACK_BOOK_PICK_PART_PREFIX) :].strip()
            try:
                raw_master, raw_date, raw_part, raw_service = payload.split(":", 3)
            except (TypeError, ValueError):
                return _refuse_callback(
                    step="pick_part",
                    reason=REFUSAL_MALFORMED_CALLBACK,
                    text=_BROKEN_CALLBACK_TEXT,
                    detail=f"field=shape raw={payload!r}",
                )
            master_id = _coerce_id(raw_master)
            service_id = _coerce_id(raw_service)
            if master_id is None or service_id is None:
                return _refuse_callback(
                    step="pick_part",
                    reason=REFUSAL_MALFORMED_CALLBACK,
                    text=_BROKEN_CALLBACK_TEXT,
                    detail=f"field=ids raw={payload!r}",
                )
            part_filter = raw_part if raw_part in PART_ORDER else None
            first = CompletionResult(
                text="",
                tool_calls=[
                    ToolCall(
                        id=f"synth:pick_part:{master_id}:{raw_date}:{raw_part}",
                        name=SHOW_SLOTS_TOOL_SPEC["name"],
                        arguments={
                            "master_id": master_id,
                            "date_from": raw_date,
                            "service_id": service_id,
                        },
                    )
                ],
                provider="synth",
                finish_reason="tool_calls",
            )
        # ── Personal booking-lookup fast path (E2E-BOT-02A) ─────────
        # "Когда у меня следующая запись?" / "Покажи мои записи" —
        # deterministic read-only show_my_bookings selection, same
        # synth-ToolCall pattern as the date-pick callback above.
        # Skipping the Phase-1 LLM tool choice means a lookup turn can
        # never drift into a mutation tool (confirm/cancel/reschedule);
        # Phase 3 still renders the natural-language reply. Mutation
        # phrasings ("перенеси мою запись") are excluded inside
        # is_personal_booking_lookup and keep the LLM tool-choice path.
        elif is_personal_booking_lookup(text):
            logger.info(
                "booking.lookup.fastpath tool=%s mutation=false",
                SHOW_MY_BOOKINGS_TOOL_SPEC["name"],
            )
            first = CompletionResult(
                text="",
                tool_calls=[
                    ToolCall(
                        id="synth:my_bookings",
                        name=SHOW_MY_BOOKINGS_TOOL_SPEC["name"],
                        arguments={},
                    )
                ],
                provider="synth",
                finish_reason="tool_calls",
            )
        else:
            query_text = context.message_text

            # E0#1 Variant A (CR #955 F11 — moved past callback
            # short-circuits): pre-load the tenant master roster only
            # on the path that actually consumes it. The callback
            # branches (pick_master / pick_date) return early без
            # building a prompt, so loading there was wasted I/O.
            known_masters, known_masters_truncated = _load_tenant_master_roster(tenant)

            # D-10 — flow continuation. While skill_state["booking_flow"]
            # is fresh, exact cancel-vocab aborts the flow
            # deterministically (no LLM, no mutation); every other turn
            # gets the stored bookings + current local time injected into
            # the Phase-1 prompt so the single tool call can resolve
            # selection + datetime (staging D-10: ungrounded calls
            # degenerated to free-text «Подтверждаете?»).
            flow_state = _read_flow_state(context.conversation)
            if flow_state is not None and is_cancel_text(query_text):
                _clear_flow_state(context.conversation)
                logger.info(
                    "booking.flow.aborted tenant_id=%s conversation_id=%s "
                    "flow=%s stage=%s trace_id=%s",
                    tenant_id,
                    context.conversation.id,
                    flow_state.get("flow"),
                    flow_state.get("stage"),
                    context.trace_id,
                )
                return _build_skill_result(
                    text=_FLOW_ABORT_REPLIES.get(
                        str(flow_state.get("flow")),
                        _FLOW_ABORT_REPLIES["reschedule"],
                    ),
                    tool_calls_made=[],
                    confidence=_CONFIDENCE_OK,
                )
            flow_context = _flow_context_payload(flow_state, tenant=tenant, query_text=query_text)
            if flow_context is not None:
                logger.info(
                    "booking.flow.continuation tenant_id=%s conversation_id=%s "
                    "flow=%s stage=%s trace_id=%s",
                    tenant_id,
                    context.conversation.id,
                    flow_context.get("flow"),
                    flow_state.get("stage") if flow_state else "",
                    context.trace_id,
                )

            # ── Phase 1: first LLM call (decide on tool use) ───────
            first_messages = build_booking_prompt(
                brand_voice=_DEFAULT_BRAND_VOICE,
                query=query_text,
                known_masters=known_masters,
                known_masters_truncated=known_masters_truncated,
                flow_context=flow_context,
            )
            # #473 LLM Y3 envelope expansion: catch any LLMError (covers
            # UnknownTenantError from cost_tracker, LLMProviderUnavailable,
            # LLMTransportError, LLMQuotaError, LLMProviderQuotaExceeded)
            # and convert to friendly handoff. Pre-#473 these would
            # propagate as raw exceptions → 500 the customer.
            try:
                first = asyncio.run(
                    provider.complete(
                        first_messages,
                        model=model,
                        tools=get_active_booking_tool_specs(),
                    )
                )
            except LLMError as exc:
                logger.warning(
                    "booking.llm.first_complete_failed tenant=%s err_type=%s err=%s",
                    tenant_id,
                    type(exc).__name__,
                    exc,
                )
                return _handoff(
                    tool_calls_made=[],
                    reason="llm_error",
                    text=_FALLBACK_HANDOFF_TEXT,
                    tenant_id=tenant_id,
                )

        if not first.tool_calls:
            # Small talk / direct reply — no tool needed.
            return _build_skill_result(
                text=first.text,
                tool_calls_made=[],
                confidence=None,
            )

        first_call = first.tool_calls[0]
        tool_name = first_call.name
        tool_calls_made = first.tool_calls

        if tool_name not in {spec["name"] for spec in BOOKING_TOOL_SPECS}:
            # DRF-1005: was a silent handoff — log which tool the model
            # hallucinated so the reason is diagnosable from logs alone.
            logger.info("booking.unknown_tool tenant=%s tool=%s", tenant_id, tool_name)
            return _handoff(
                tool_calls_made=tool_calls_made,
                reason="booking_unknown_tool",
                text=_FALLBACK_HANDOFF_TEXT,
                tenant_id=tenant_id,
            )

        # ── Phase 2: tool dispatch ─────────────────────────────────
        tool_result, handoff_reason = _execute_tool(
            tool_name=tool_name,
            arguments=first_call.arguments,
            tenant=tenant,
            bot_user=context.bot_user,
            yclients=yclients,
            allowed_service_ids=allowed_service_ids,
            service_lookup=service_lookup,
            tenant_id=tenant_id,
        )

        # DRF-997: transient schedule-service outage is surfaced as a
        # deterministic retry message. Do NOT hand off to a manager.
        # DRF-1989: непродаваемое предложение — тоже детерминированный ответ
        # своими словами: не передача менеджеру и не перефраз моделью.
        if tool_result.error in {"schedule_unavailable", OFFER_NOT_SELLABLE_SLUG}:
            return _build_skill_result(
                text=tool_result.text,
                tool_calls_made=tool_calls_made,
                confidence=_CONFIDENCE_OK,
            )

        if handoff_reason:
            # DRF-1005: was a silent handoff — log the tool-error verdict.
            logger.info(
                "booking.tool_handoff tenant=%s tool=%s reason=%s",
                tenant_id,
                tool_name,
                handoff_reason,
            )
            return _handoff(
                tool_calls_made=tool_calls_made,
                reason=handoff_reason,
                text=_FALLBACK_HANDOFF_TEXT,
                tenant_id=tenant_id,
            )

        # Master-cards short-circuit: when show_masters returned candidates,
        # render them as a deterministic text + inline-keyboard (one button
        # per master, cb:book:pick_master:<id>:<service_id> payload). Skip
        # Phase 3 LLM to avoid the round-trip + remove the failure mode where
        # the model writes filler text instead of presenting the cards.
        if tool_name == SHOW_MASTERS_TOOL_SPEC["name"] and tool_result.masters:
            _audit_handled(tenant_id=tenant_id, tool=tool_name)
            service_id = _coerce_id(first_call.arguments.get("service_id"))
            if service_id is None:
                service_id = _resolve_service_id_by_name(
                    str(first_call.arguments.get("service_name") or ""), service_lookup
                )
            if service_id is None:
                # DRF-1005: was a silent handoff.
                logger.info("booking.show_masters.missing_service_context tenant=%s", tenant_id)
                return _handoff(
                    tool_calls_made=tool_calls_made,
                    reason="booking_missing_service_context",
                    text=_FALLBACK_HANDOFF_TEXT,
                    tenant_id=tenant_id,
                )
            return _build_skill_result(
                text=_MASTER_PICK_PROMPT,
                tool_calls_made=tool_calls_made,
                confidence=_CONFIDENCE_OK,
                action_data=_action_data_for_master_pick(
                    tool_result.masters, service_id=service_id
                ),
            )

        # Slot-cards short-circuit. When show_slots returned candidate
        # times, render them as a deterministic text + keyboard. Each
        # callback carries master_id + service_id + slot so the tap can
        # ground confirm_booking without relying on short-term memory.
        if tool_name == SHOW_SLOTS_TOOL_SPEC["name"] and tool_result.slots:
            _audit_handled(tenant_id=tenant_id, tool=tool_name)
            master_id = _coerce_id(first_call.arguments.get("master_id"))
            service_id = _coerce_id(first_call.arguments.get("service_id"))
            if master_id is None or service_id is None:
                # DRF-1005: was a silent handoff.
                logger.info("booking.show_slots.missing_context tenant=%s", tenant_id)
                return _handoff(
                    tool_calls_made=tool_calls_made,
                    reason="booking_missing_service_context",
                    text=_FALLBACK_HANDOFF_TEXT,
                    tenant_id=tenant_id,
                )
            # DRF-1325 — the part chip narrows the list to the bucket the
            # user asked for. An empty bucket is NOT rendered as an empty
            # keyboard: fall back to the whole day and say so, because a
            # message with no buttons is a dead end and the day's other
            # times are a real answer.
            slots = tool_result.slots
            narrowed = _slots_in_part(slots, part_filter) if part_filter else slots
            if part_filter and not narrowed:
                return _slot_pick_reply(
                    text=_PART_EMPTY_PROMPT.format(part=PART_CHIP_LABELS[part_filter].lower()),
                    slots=slots,
                    master_id=master_id,
                    service_id=service_id,
                    tool_calls_made=tool_calls_made,
                )
            return _slot_pick_reply(
                text=_SLOT_PICK_PROMPT,
                slots=narrowed,
                master_id=master_id,
                service_id=service_id,
                tool_calls_made=tool_calls_made,
            )

        # Health-check gate — only relevant for confirm_booking.
        if tool_name == CONFIRM_BOOKING_TOOL_SPEC["name"]:
            service_id = _coerce_id(first_call.arguments.get("service_id"))
            # DRF-1353: the resolved verdict is per (master × service), so the
            # master the LLM grounded must travel with the service id.
            gate_master_id = _coerce_id(first_call.arguments.get("master_id"))
            offer_reason = (
                _offer_refusal_for_edge(tenant, gate_master_id, service_id)
                if service_id is not None
                else None
            )
            if offer_reason is not None:
                # DRF-1989: непродаваемое ребро — отказ с причиной до ворот
                # здоровья: «консультация» по предложению, которое нельзя
                # купить, была бы обещанием, которого никто не выполнит.
                return _build_skill_result(
                    text=client_text_for(offer_reason),
                    tool_calls_made=tool_calls_made,
                    confidence=_CONFIDENCE_OK,
                )
            if service_id is not None and _service_requires_health_check(
                tenant, service_id, gate_master_id
            ):
                # DRF-1005: this branch used to hand off without a single
                # log line — log the policy decision, and use the policy
                # text (consultation), not the failure fallback.
                #
                # DRF-1545: hand the person over, never ask a hollow
                # question. ``contraindications`` is logged, not consulted
                # — the escalation is unconditional either way, and the
                # field is what will show the day Ayla starts sending it.
                logger.info(
                    "booking.confirm.health_check_required tenant=%s service=%s "
                    "contraindications=%s",
                    tenant_id,
                    service_id,
                    "present" if _has_contraindication_text(tenant, service_id) else "absent",
                )
                return _handoff(
                    tool_calls_made=tool_calls_made,
                    reason="booking_health_check_required",
                    text=_HEALTH_CHECK_HANDOFF_TEXT,
                    tenant_id=tenant_id,
                )

        # ── Phase 3: second LLM call (natural-language reply) ──────
        # CR #955 F5 — DO NOT inject `known_masters` on Phase 3. The
        # `candidate_masters` block (from show_masters tool result) is
        # authoritative for the current service/time context; the full
        # roster would compete with candidates if a known-but-not-
        # offered master is mentioned by the customer, producing
        # contradictory advice. Phase 1's roster injection already did
        # its job — name-grounding for tool-use decision.
        second_messages = build_booking_prompt(
            brand_voice=_DEFAULT_BRAND_VOICE,
            query=context.message_text,
            known_masters=None,
            candidate_masters=_masters_payload(tool_result),
            available_slots=_slots_payload(tool_result),
            confirmation=_confirmation_payload(tool_result),
            pending=_pending_payload(tool_result),
            user_bookings=_bookings_payload(tool_result, tool_name),
            bookings_check_failed=tool_result.bookings_check_failed,
            price=_price_payload(tool_result),
            certificate=_certificate_payload(tool_result),
            refusal=_refusal_payload(tool_result, tool_name),
            no_slots=_no_slots_payload(tool_result, tool_name),
        )
        # #473 LLM Y3 envelope expansion: same rationale as Phase 1
        # call site — catch all LLMError variants and produce a
        # friendly handoff instead of 500-ing the customer.
        try:
            second = asyncio.run(provider.complete(second_messages, model=model))
        except LLMError as exc:
            logger.warning(
                "booking.llm.second_complete_failed tenant=%s err_type=%s err=%s",
                tenant_id,
                type(exc).__name__,
                exc,
            )
            return _handoff(
                tool_calls_made=tool_calls_made,
                reason="llm_error",
                text=tool_result.text or _FALLBACK_HANDOFF_TEXT,
                tenant_id=tenant_id,
            )

        # Fall back to deterministic text when the model returns empty.
        reply_text = second.text or tool_result.text or _FALLBACK_HANDOFF_TEXT

        # D-10 — flow-state bookkeeping. A mutation-request turn that
        # ended with a bookings listing (disambiguation question) opens
        # the continuation state; a created preview (pending row) closes
        # it — the gate skill owns confirmation from here.
        if tool_name == SHOW_MY_BOOKINGS_TOOL_SPEC["name"]:
            _maybe_write_flow_state(
                context,
                message_text=context.message_text,
                tool_result=tool_result,
                tenant_id=tenant_id,
            )
        elif tool_result.pending is not None:
            _clear_flow_state(context.conversation)

        _audit_handled(tenant_id=tenant_id, tool=tool_name)
        action_data = _action_data_for_pending(tool_result)
        return _build_skill_result(
            text=reply_text,
            tool_calls_made=tool_calls_made,
            confidence=_CONFIDENCE_OK,
            action_data=action_data,
        )


# ---------------------------------------------------------------------------
# Tool dispatch helper
# ---------------------------------------------------------------------------


def _execute_tool(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    tenant: Any,
    bot_user: Any,
    yclients: Any,
    allowed_service_ids: AbstractSet[int | str],
    service_lookup: dict[int | str, str],
    tenant_id: str,
) -> tuple[BookingToolResult, str]:
    """Run the chosen tool. Returns ``(result, handoff_reason_or_empty)``.

    Catches :class:`YClientsScheduleUnavailableError` raised while building the
    anti-hallucination allow-sets (e.g. a 429 on ``get_staff``) and surfaces it
    as the deterministic retry message instead of letting it propagate.
    """
    try:
        return _dispatch_tool(
            tool_name=tool_name,
            arguments=arguments,
            tenant=tenant,
            bot_user=bot_user,
            yclients=yclients,
            allowed_service_ids=allowed_service_ids,
            service_lookup=service_lookup,
            tenant_id=tenant_id,
        )
    except YClientsScheduleUnavailableError as exc:
        logger.warning("booking.tool.schedule_unavailable tool=%s err=%s", tool_name, exc)
        return BookingToolResult(text=SCHEDULE_UNAVAILABLE_TEXT, error="schedule_unavailable"), ""


def _dispatch_tool(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    tenant: Any,
    bot_user: Any,
    yclients: Any,
    allowed_service_ids: AbstractSet[int | str],
    service_lookup: dict[int | str, str],
    tenant_id: str,
) -> tuple[BookingToolResult, str]:
    """Tool dispatch implementation (wrapped by :func:`_execute_tool`)."""
    if tool_name == SHOW_MASTERS_TOOL_SPEC["name"]:
        result = show_masters(client=yclients, arguments=arguments, tenant_id=tenant_id)
        # DRF-997: transient schedule outage (e.g. 429) is returned to the
        # user as a retry message, not a manager handoff.
        if result.error == "schedule_unavailable":
            return result, ""
        if result.error:
            return result, "booking_yclients_failure"
        if not result.masters:
            return result, "booking_no_masters"
        return result, ""

    if tool_name == SHOW_SLOTS_TOOL_SPEC["name"]:
        # The LLM may invoke show_slots without a prior show_masters in
        # the same turn (the orchestrator does NOT carry tool state
        # cross-turn yet). Fall back to the full staff list as the
        # allow-set so legitimate flows aren't blocked while still
        # rejecting outright fabrications.
        allow_masters = _fetch_master_ids(yclients, tenant)
        result = show_slots(
            client=yclients,
            arguments=arguments,
            tenant_id=tenant_id,
            allowed_master_ids=allow_masters,
        )
        if result.error == "invalid_master_id":
            return result, "booking_invalid_master_id"
        # DRF-2667: аргумент модели не того типа — не сбой провайдера и не
        # передача менеджеру; как ``invalid_datetime``, ответ собирает Phase 3.
        if result.error == INVALID_ARGUMENT:
            return result, ""
        # DRF-997: transient schedule outage (e.g. 429) is returned to the
        # user as a retry message, not a manager handoff.
        if result.error == "schedule_unavailable":
            return result, ""
        if result.error:
            return result, "booking_yclients_failure"
        return result, ""

    if tool_name == CONFIRM_BOOKING_TOOL_SPEC["name"]:
        allow_masters = _fetch_master_ids(yclients, tenant)
        master_lookup = _fetch_master_lookup(yclients, tenant)
        result = confirm_booking(
            client=yclients,
            arguments=arguments,
            tenant=tenant,
            bot_user=bot_user,
            allowed_master_ids=allow_masters,
            allowed_service_ids=allowed_service_ids,
            master_lookup=master_lookup,
            service_lookup=service_lookup,
        )
        if result.error == "invalid_master_id":
            return result, "booking_invalid_master_id"
        if result.error == "invalid_service_id":
            return result, "booking_invalid_service_id"
        # DRF-2667: аргумент модели не того типа — не сбой провайдера и не
        # передача менеджеру; как ``invalid_datetime``, ответ собирает Phase 3.
        if result.error == INVALID_ARGUMENT:
            return result, ""
        # DRF-997: transient schedule outage (e.g. 429) is returned to the
        # user as a retry message, not a manager handoff.
        if result.error == "schedule_unavailable":
            return result, ""
        if result.error == OFFER_NOT_SELLABLE_SLUG:
            # DRF-1989: именованный отказ со своими словами — не передача.
            return result, ""
        if result.error in {"yclients_unavailable", "yclients_api_error"}:
            return result, "booking_yclients_failure"
        if result.error:
            return result, "booking_yclients_failure"
        return result, ""

    if tool_name == CANCEL_BOOKING_TOOL_SPEC["name"]:
        result = cancel_booking(
            client=yclients,
            arguments=arguments,
            tenant=tenant,
            bot_user=bot_user,
        )
        if result.error == "invalid_record_id":
            return result, "booking_invalid_record_id"
        # DRF-2667: аргумент модели не того типа — не сбой провайдера и не
        # передача менеджеру; как ``invalid_datetime``, ответ собирает Phase 3.
        if result.error == INVALID_ARGUMENT:
            return result, ""
        # DRF-997: transient schedule outage (e.g. 429) is returned to the
        # user as a retry message, not a manager handoff.
        if result.error == "schedule_unavailable":
            return result, ""
        if result.error:
            return result, "booking_yclients_failure"
        return result, ""

    if tool_name == RESCHEDULE_BOOKING_TOOL_SPEC["name"]:
        result = reschedule_booking(
            client=yclients,
            arguments=arguments,
            tenant=tenant,
            bot_user=bot_user,
        )
        if result.error == "invalid_record_id":
            return result, "booking_invalid_record_id"
        # DRF-997: transient schedule outage (e.g. 429) is returned to the
        # user as a retry message, not a manager handoff.
        if result.error == "schedule_unavailable":
            return result, ""
        if result.error == "slot_unavailable":
            # NOT a handoff — the LLM should phrase the clarification
            # itself ("на это время уже занято — могу подобрать
            # соседний слот?"). Return ``result`` with no handoff
            # reason; the second LLM call is told about the refusal by
            # :func:`_refusal_payload` (DRF-2672 — before it, the call
            # saw nothing at all: there is no «clarification template»).
            return result, ""
        if result.error == "invalid_datetime":
            return result, ""
        if result.error == "past_datetime":
            return result, ""
        if result.error == "record_not_found":
            return result, "booking_invalid_record_id"
        if result.error:
            return result, "booking_yclients_failure"
        return result, ""

    if tool_name == SHOW_MY_BOOKINGS_TOOL_SPEC["name"]:
        result = show_my_bookings(client=yclients, tenant=tenant, bot_user=bot_user)
        # No handoff path for read-only listing — empty is OK.
        return result, ""

    if tool_name == CALC_PRICE_TOOL_SPEC["name"]:
        result = calc_price(
            tenant=tenant,
            arguments=arguments,
            allowed_service_ids=allowed_service_ids,
            service_lookup=service_lookup,
            # DRF-1067: the provider resolves the master+service edge price
            # when the LLM passes master_id (Ayla path only).
            client=yclients,
        )
        if result.error == "price_invalid_service_id":
            return result, "price_invalid_service_id"
        # promo_status values (not_found / expired / wrong_service / ...)
        # are part of the answer, NOT handoff triggers — the user just
        # gets a polite "не нашла такой промокод" reply.
        return result, ""

    if tool_name == BUY_CERTIFICATE_TOOL_SPEC["name"]:
        result = buy_certificate(
            tenant=tenant,
            bot_user=bot_user,
            arguments=arguments,
        )
        # ``amount_out_of_range`` and ``certificate_disabled`` (B2
        # feature-flag short-circuit) are clarifications, NOT handoffs
        # — the LLM rephrases the polite "сумма должна быть от ... до"
        # / "функция готовится" response. Only the provider failure
        # path triggers an operator handoff.
        if result.error == "certificate_provider_failure":
            return result, "certificate_provider_failure"
        return result, ""

    return BookingToolResult(error="unknown_tool"), "booking_unknown_tool"


def _fetch_master_ids(yclients: Any, tenant: Any) -> set[int | str]:
    try:
        return set(_roster_lookup(tenant, yclients.get_staff()))
    except YClientsScheduleUnavailableError:
        # DRF-997: do not silently disable the anti-hallucination guard on a
        # transient 429. Let the caller surface the retry text.
        raise
    except Exception:  # noqa: BLE001 — defensive; caller handles handoff
        return set()


def _fetch_master_lookup(yclients: Any, tenant: Any) -> dict[int | str, str]:
    try:
        return _roster_lookup(tenant, yclients.get_staff())
    except YClientsScheduleUnavailableError:
        # DRF-997: same guard as _fetch_master_ids.
        raise
    except Exception:  # noqa: BLE001
        return {}


def _roster_lookup(tenant: Any, staff_rows: list[Any]) -> dict[int | str, str]:
    """``id → name`` for the roster, under BOTH ids a master goes by (DRF-2695).

    The roster comes from the catalog and names a master by the catalog id.
    Inside the bot a master is the mirror row's primary key — the concierge
    card and every ``cb:book:`` button drawn from it carry that — and for a
    glued invite or a solo master the two differ (DRF-1933). Checked against
    the catalog ids alone, such a master was drawn days and times and then
    refused at the part-of-day and slot taps as unknown.

    So a roster master whose mirror row in this salon has another primary
    key is listed under that key too. Only an alias: a master not on the
    roster gets none, so whatever the roster stands for — this salon's, and
    a live catalog profile — holds for both ids. Legacy int ids (flag OFF)
    name no mirror row and pass through unchanged.
    """
    lookup = build_master_lookup(staff_rows)
    catalog_ids = []
    for key in lookup:
        try:
            catalog_ids.append(uuid.UUID(str(key)))
        except (ValueError, AttributeError, TypeError):
            continue
    if not catalog_ids:
        return lookup
    from apps.catalog.models import CatalogMaster

    for pk, catalog_id in CatalogMaster.all_tenants.filter(
        tenant=tenant, catalog_specialist_id__in=catalog_ids
    ).values_list("pk", "catalog_specialist_id"):
        lookup.setdefault(str(pk), lookup[str(catalog_id)])
    return lookup


def _mirror_master_q(master_key: uuid.UUID) -> Any:
    """The edge's master, named by mirror key OR by catalog id (DRF-2695).

    ``MasterService.master`` is the mirror row, but the id in hand may be the
    catalog's — that is what the roster, the master cards and the model
    carry. Read by primary key alone, a glued or solo master's edge was «not
    found», and the health gate, closed on unknown, sent every booking of
    theirs to a human.
    """
    from django.db.models import Q

    return Q(master_id=master_key) | Q(master__catalog_specialist_id=master_key)


# ---------------------------------------------------------------------------
# Health-check gate
# ---------------------------------------------------------------------------


def _has_contraindication_text(tenant: Any, service_id: int | str) -> bool:
    """Whether the mirrored service carries any contraindication TEXT.

    DRF-1545 / ``docs/OPEN_DECISIONS.md`` §36. Observability only — this
    never decides anything. The gate is one boolean and reads no text;
    on 06.09.2026 all 265 mirrored services had an empty
    ``contraindications`` column, which is precisely why a gated booking
    is handed to a human instead of being covered with a generic "any
    contraindications?" question the bot could not follow up on.

    The value is logged at the handoff so the day Ayla starts sending the
    text is visible in the logs rather than guessed at. Any doubt reads
    as "absent": no row, an id that names nothing, a catalog that is not
    importable. Absent is the status quo and the safe answer, since both
    answers lead to the same handoff.
    """
    try:
        from apps.catalog.models import CatalogService
    except ImportError:  # pragma: no cover — catalog always available
        return False
    rows = CatalogService.all_tenants.filter(tenant=tenant)
    try:
        rows = rows.filter(ayla_service_id=uuid.UUID(str(service_id)))
    except (ValueError, AttributeError, TypeError):
        if _booking_via_ayla():
            # DRF-2630: on the Ayla path a service is its UUID and nothing
            # else — the legacy int ``external_id`` belongs to the flag-OFF
            # (YClients) contour, as in the two neighbours
            # (``_service_requires_health_check``, ``calc_price``). A non-UUID
            # here is not a service we know: «absent», not a guess by int.
            return False
        try:
            rows = rows.filter(external_id=int(service_id))
        except (ValueError, TypeError):
            return False
    text = rows.values_list("contraindications", flat=True).first()
    return bool(text and text.strip())


def _offer_refusal_for_edge(
    tenant: Any,
    master_id: int | str | None,
    service_id: int | str,
) -> str | None:
    """Почему (мастер × услуга) не продаётся, или ``None`` (DRF-1989).

    То же зеркальное ребро, что у ворот здоровья, но через предикат
    продаваемости. ``None`` — продаётся, ребра нет или id не читается: тогда
    решают прежние ворота, как до DRF-1989.
    """
    if master_id is None:
        return None
    try:
        master_key = uuid.UUID(str(master_id))
        service_key = uuid.UUID(str(service_id))
    except (ValueError, AttributeError, TypeError):
        return None
    from apps.catalog.models import MasterService

    edge = MasterService.all_tenants.filter(
        _mirror_master_q(master_key), tenant=tenant, service__ayla_service_id=service_key
    )
    if edge.sellable().exists() or not edge.exists():
        return None
    return edge.values_list("unsellable_reason", flat=True).first() or "unknown"


def _resolved_health_check_for_edge(
    tenant: Any,
    master_id: int | str | None,
    service_id: int | str,
) -> bool | None:
    """Ayla's RESOLVED (master×service) screening verdict, or ``None``.

    DRF-1353. Reads ``MasterService.resolved_requires_health_check`` — the
    mirror of Ayla's ``SpecialistService.resolved_requires_health_check``,
    an escalate-only OR across the canonical template floor, the salon
    service, and the specialist override. That OR is why the service-level
    ``CatalogService.requires_health_check`` alone is NOT a safe read: it
    carries exactly one of the three inputs, and 102 of Ayla's 1223
    canonical service templates set the floor.

    ``None`` means UNKNOWN and is returned for every path where we cannot
    prove a verdict: no master in hand, an id that is not a UUID, no edge
    row (operator-owned MM4 pair, or catalog sync has not reached this
    tenant), or a row whose column was never synced. The caller keeps the
    gate CLOSED on ``None`` — absence of evidence is not evidence of
    safety for a medical check.
    """
    if master_id is None:
        return None
    try:
        from apps.catalog.models import MasterService
    except ImportError:  # pragma: no cover — catalog always available
        return None
    try:
        master_key = uuid.UUID(str(master_id))
        service_key = uuid.UUID(str(service_id))
    except (ValueError, AttributeError, TypeError):
        # A stray legacy int (or anything else that is not an Ayla id) cannot
        # name an edge. Unresolvable, therefore unknown — never permissive.
        logger.info(
            "booking.health_gate.unresolvable_edge master=%s service=%s",
            master_id,
            service_id,
        )
        return None
    return (
        MasterService.all_tenants.filter(
            _mirror_master_q(master_key),
            tenant=tenant,
            service__ayla_service_id=service_key,
        )
        .values_list("resolved_requires_health_check", flat=True)
        .first()
    )


def _service_requires_health_check(
    tenant: Any,
    service_id: int | str,
    master_id: int | str | None = None,
) -> bool:
    """Whether booking ``service_id`` must route through a human health check.

    **flag-OFF (legacy YClients path):** the catalog mirror is the source
    of truth, keyed by the int ``external_id``. If we can't find the
    service row (e.g. catalog isn't synced yet) we DEFAULT to ``False`` —
    better UX to attempt the booking than to dead-end every flow.

    **flag-ON (Ayla REST path), DRF-1353.** The resolved (master×service)
    source that #1034/#1121 called missing now exists and is mirrored:
    ``MasterService.resolved_requires_health_check``. Precedence:

    1. **The resolved verdict decides, in both directions.** ``True``
       gates, ``False`` opens.
    2. **Unknown (``None``) fails closed** — unchanged from #1034.
       Absence of evidence is not evidence of safety for a medical check.

    **DRF-1545: there is no per-tenant override, by design.** DRF-1005 had
    one (``BOOKING_HEALTH_CHECK_GATE_DISABLED_TENANTS``, an allowlist of
    tenants whose unknown edges opened instead of closing) and the owner
    removed the mechanism outright on 06.09.2026, not merely the one salon
    on it: "требование расспросить человека принадлежит процедуре, а не
    площадке" — a salon cannot cancel a contraindication. The measurement
    that made the removal free is in ``docs/OPEN_DECISIONS.md`` §36: all
    387 pilot edges carried a synced verdict, so the allowlist (which only
    ever spoke for UNKNOWN edges) decided nothing on the day it was
    deleted, and the one salon holding it had no screened service — it
    would have opened silently the day it got one.

    Note what this gate is and is not. No other booking entry point in this
    codebase consults it — ``apps/booking/services/create.py``,
    ``apps/admin_api/views_booking_create.py`` and the miniapp all create
    bookings without reading the flag. Within the bot it is the
    conversational channel's routing policy ("hand this one to a human"),
    not a bot-wide interlock.

    DRF-2614 — this paragraph used to add «and Ayla's ``appointments`` app
    does not enforce it server-side either». That stopped being true: the
    catalog refuses the booking itself, in
    ``appointments/application/services/create_booking_service.py``
    (``check_health_screening``), outside the time-override branch and
    fail-closed on an unknown verdict. So the server-side interlock exists —
    in the catalog, not here. Do not rebuild it in the bot on the strength
    of the old sentence.
    """
    if _booking_via_ayla():
        resolved = _resolved_health_check_for_edge(tenant, master_id, service_id)
        if resolved is not None:
            logger.info(
                "booking.health_gate.resolved tenant=%s master=%s service=%s gated=%s",
                getattr(tenant, "id", "?"),
                master_id,
                service_id,
                resolved,
            )
            return bool(resolved)
        # Edge not mirrored → fail closed. See #1034. Nothing may open it:
        # DRF-1545 removed the last override that could (see docstring).
        logger.info(
            "booking.health_gate.unknown_edge_closed tenant=%s master=%s service=%s",
            getattr(tenant, "id", "?"),
            master_id,
            service_id,
        )
        return True

    try:
        from apps.catalog.models import CatalogService
    except ImportError:  # pragma: no cover — catalog always available
        # No catalog to ground the legacy YClients path against → lenient default.
        return False

    row = (
        CatalogService.all_tenants.filter(
            tenant=tenant,
            external_id=int(service_id),
        )
        .only("requires_health_check")
        .first()
    )
    if row is None:
        return False
    return bool(row.requires_health_check)


# ---------------------------------------------------------------------------
# Payload helpers for second LLM call
# ---------------------------------------------------------------------------


def _masters_payload(result: BookingToolResult) -> list[dict[str, Any]] | None:
    if not result.masters:
        return None
    return [
        {
            "id": m.id,
            "name": m.name,
            "specialization": m.specialization,
        }
        for m in result.masters
    ]


def _action_data_for_master_pick(
    masters: list,
    service_id: int | str | None = None,
) -> dict[str, Any]:
    """Build the master-cards keyboard from a show_masters result.

    Channel adapters consume the platform-canonical envelope shape (same
    as preview-gated confirms in :func:`_action_data_for_pending`). The
    handler ``_build_attachments`` converts the channel-agnostic
    ``[{label, callback}]`` list to the MAX wire format.

    One button per master. The callback carries both the selected master
    id and the service id so the downstream date/slot lookups are self-
    contained: ``cb:book:pick_master:<staff_id>:<service_id>``. The skill's
    ``matches()`` picks the prefix up on the tap and ``handle()`` dispatches
    the date picker without a Phase 1 LLM round-trip.

    Label shape: ``<emoji> <name>`` with a specialisation hint when
    distinct from the canonical "Мастер массажа" boilerplate — keeps the
    button readable in MAX's tight inline-keyboard layout.
    """
    service_suffix = f":{service_id}" if service_id is not None else ""
    buttons = [
        {
            "label": _master_button_label(m),
            "callback": f"{CALLBACK_BOOK_PICK_MASTER_PREFIX}{m.id}{service_suffix}",
        }
        for m in masters
    ]
    return {
        "attachments": [
            {
                "type": "inline_keyboard",
                "payload": {"buttons": buttons},
            }
        ],
        "kind": "master_pick",
    }


def _master_button_label(master) -> str:
    """One-line readable label for the master-pick button."""
    name = (master.name or "").strip() or "Мастер"
    spec = (master.specialization or "").strip()
    if spec and spec.lower() != "мастер массажа":
        return f"👤 {name} — {spec}"
    return f"👤 {name}"


def _resolve_service_id_by_name(
    service_name: str,
    service_lookup: dict[int | str, str],
) -> int | str | None:
    """Map a free-text service name to a catalog id.

    Resolution is fuzzy but conservative: a match is accepted only when the
    normalized user input is an exact, substring, or superstring match of
    exactly one catalog title. Multiple matches mean the request is ambiguous
    and the caller must hand off rather than guess.

    Returns ``None`` when the name is empty, not found, or ambiguous, so the
    caller routes to ``booking_missing_service_context`` instead of emitting a
    broken master-pick keyboard.
    """
    needle = _normalize_service_text(service_name)
    if not needle:
        return None
    matches: list[int | str] = []
    for service_id, title in service_lookup.items():
        norm_title = _normalize_service_text(title)
        if norm_title == needle or needle in norm_title or norm_title in needle:
            matches.append(service_id)
    return matches[0] if len(matches) == 1 else None


def _normalize_service_text(value: str) -> str:
    """Lower-case, collapse whitespace and strip punctuation for matching."""
    lowered = value.lower().strip()
    # Drop common punctuation so "маникюр классический" and "маникюр, классический"
    # still match. Keep letters, digits and spaces.
    cleaned = "".join(ch for ch in lowered if ch.isalnum() or ch.isspace())
    return " ".join(cleaned.split())


def _is_iso_datetime(value: str) -> bool:
    """Return True when ``value`` parses as an ISO-8601 datetime.

    Callback payloads that carry ``<master>:<service>:<datetime>`` must not
    have their datetime portion mistaken for master/service ids when an old
    ``<datetime>``-only payload is received after the format change.
    """
    try:
        datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return True


def _action_data_for_slot_pick(
    slots: list,
    master_id: int | str,
    service_id: int | str,
) -> dict[str, Any]:
    """Build the slot-cards keyboard from a show_slots result.

    One button per slot, at most :data:`_MAX_SLOT_BUTTONS` of them. Callback
    carries master, service and slot so the tap can ground confirm_booking
    deterministically:
    ``cb:book:pick_slot:<master_id>:<service_id>:<iso_datetime>``.

    DRF-1490 — the cap is enforced HERE, not only in
    :func:`_slot_pick_reply`, so that no present or future caller can hand
    the transport a keyboard longer than it accepts. Capping in the builder
    is what makes the promise structural; :func:`_slot_pick_reply` is what
    makes it honest, by saying out loud when it bites. Neither is enough
    alone: a silent cap here is the transport's silent truncation moved one
    layer up, and a note without a cap is a note nothing enforces.
    """
    buttons = [
        {
            "label": _slot_button_label(s),
            "callback": f"{CALLBACK_BOOK_PICK_SLOT_PREFIX}{master_id}:{service_id}:{s.datetime}",
        }
        for s in slots[:_MAX_SLOT_BUTTONS]
    ]
    return {
        "attachments": [
            {
                "type": "inline_keyboard",
                "payload": {"buttons": buttons},
            }
        ],
        "kind": "slot_pick",
    }


def _slot_pick_reply(
    *,
    text: str,
    slots: list,
    master_id: int | str,
    service_id: int | str,
    tool_calls_made: list | None = None,
) -> SkillResult:
    """One place where a slot list becomes a reply — text and keyboard together.

    DRF-1490. Every branch that draws slots used to build the keyboard and
    the sentence above it independently, which is exactly how the two came
    to disagree: the keyboard was capped downstream by the MAX transport and
    the sentence went on describing a list that no longer existed. Composing
    both here makes the overflow note structurally impossible to forget —
    the caller cannot render a truncated keyboard without the line that
    admits it.

    Below the cap this is the old behaviour byte for byte: same text, same
    buttons, no note.
    """
    total = len(slots)
    if total > _MAX_SLOT_BUTTONS:
        logger.info(
            "booking.slot_pick.capped master=%s service=%s total=%d shown=%d",
            master_id,
            service_id,
            total,
            _MAX_SLOT_BUTTONS,
        )
        text = text + _SLOT_OVERFLOW_SUFFIX.format(shown=_MAX_SLOT_BUTTONS, total=total)
    return _build_skill_result(
        text=text,
        tool_calls_made=tool_calls_made if tool_calls_made is not None else [],
        confidence=_CONFIDENCE_OK,
        action_data=_action_data_for_slot_pick(
            slots,
            master_id=master_id,
            service_id=service_id,
        ),
    )


def _render_other_dates(
    *,
    master_id: int | str,
    service_id: int | str,
    exclude_date: str,
    yclients: Any,
    tenant: Any,
    prompt: str,
    empty_prompt: str,
    log_slug: str,
) -> SkillResult:
    """Answer a dead-ended day with the master's OTHER free days.

    DRF-1490. Two branches end on a day that turned out to hold nothing —
    a day the user named that the master does not work, and a slot that was
    taken between the draw and the tap — and both say a sentence that
    promises a choice of days. Until now neither attached one: the person
    read «Вот ближайшие дни:» / «Выберите другую дату» and got a message
    that ended there.

    ``exclude_date`` is the day just found empty. It is dropped from the
    keyboard because offering it back is a loop: the tap lands on the branch
    that produced this reply.

    A failed schedule read is not an error page here — the reply about the
    day is already true and worth sending. It degrades to ``empty_prompt``,
    which says only what is known («не вижу») and names a step that exists.
    """
    try:
        service_ids = [service_id] if service_id is not None else None
        dates = yclients.get_available_dates(staff_id=master_id, service_ids=service_ids)
    except (
        YClientsScheduleUnavailableError,
        YClientsAPIError,
        YClientsUnavailableError,
    ) as exc:
        logger.warning("booking.%s.dates_failed master=%s err=%s", log_slug, master_id, exc)
        dates = []
    others = [d for d in sorted(dates or []) if d != exclude_date]
    if not others:
        return _build_skill_result(
            text=empty_prompt,
            tool_calls_made=[],
            confidence=_CONFIDENCE_OK,
        )
    return _build_skill_result(
        text=prompt,
        tool_calls_made=[],
        confidence=_CONFIDENCE_OK,
        action_data=_action_data_for_date_pick(
            master_id,
            others[:_MAX_DATE_BUTTONS],
            service_id,
            today=local_today(tenant),
            collapse=True,
        ),
    )


# Russian weekday abbreviations for slot button labels.
_RU_WEEKDAYS_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_RU_MONTHS_SHORT = (
    "янв",
    "фев",
    "мар",
    "апр",
    "мая",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)


def _handle_pick_slot_callback(
    *,
    text: str,
    context: SkillContext,
    tenant: Any,
    tenant_id: str,
    yclients: Any,
    allowed_service_ids: AbstractSet[int | str],
    service_lookup: dict[int | str, str],
) -> SkillResult:
    """Deterministic ``cb:book:pick_slot:`` handling (RB1.1-D05).

    Same architectural pattern as the pick_master / pick_date
    short-circuits: the callback payload is self-contained, so the whole
    path runs without a Phase-1 LLM tool-choice call. Steps:

    1. Parse + schema-validate the payload (UUID/int ids, ISO datetime).
    2. Validate the service against the prefetched tenant catalog and
       the specialist against the live tenant roster — both lookups are
       tenant-scoped, so this is also the tenant-ownership check.
    3. Health-check gate — identical to the LLM confirm path.
    4. Duplicate-tap reuse: an identical active CONFIRM pending returns
       the same preview token instead of stacking a second row.
    5. Slot availability re-check against the provider (the keyboard may
       be minutes old); a taken slot renders fresh alternatives, never a
       pending action.
    6. ``confirm_booking`` builds the preview + persists the
       :class:`PendingBookingAction` — the exact same validator/writer
       the LLM path uses. The ✅ tap then executes through
       :mod:`apps.bookings.callbacks` as usual.

    A refused tap is recovered locally (no handoff, no backend call, no
    pending row) — the user is asked to restart the selection. Which
    refusal it was is now said out loud, in the reply and in the journal
    both: see :func:`_refuse_callback` and the ``REFUSAL_*`` vocabulary.
    Only step 5's past-slot branch is allowed to call it «устарел».
    """
    raw_payload = text[len(CALLBACK_BOOK_PICK_SLOT_PREFIX) :].strip()
    parts = raw_payload.split(":", 2)
    if len(parts) != 3:
        logger.warning("booking.pick_slot.bad_payload raw=%r", raw_payload)
        return _build_skill_result(
            text="Не удалось распознать время. Напиши ещё раз?",
            tool_calls_made=[],
            confidence=None,
        )
    raw_master, raw_service, raw_dt = parts
    master_id = _coerce_id(raw_master)
    service_id = _coerce_id(raw_service)
    if master_id is None or service_id is None or not raw_dt or not _is_iso_datetime(raw_dt):
        # Nothing expired here — the button is simply unreadable. Naming
        # which of the three fields failed is the whole point (DRF-1473).
        bad = [
            name
            for name, ok in (
                ("master_id", master_id is not None),
                ("service_id", service_id is not None),
                ("slot_datetime", bool(raw_dt) and _is_iso_datetime(raw_dt)),
            )
            if not ok
        ]
        return _refuse_callback(
            step="pick_slot",
            reason=REFUSAL_MALFORMED_CALLBACK,
            text=_BROKEN_CALLBACK_TEXT,
            detail=f"fields={','.join(bad)} raw={raw_payload!r}",
        )

    # Service must exist in the tenant catalog (prefetched in handle()).
    if service_id not in allowed_service_ids:
        return _refuse_callback(
            step="pick_slot",
            reason=REFUSAL_UNKNOWN_SERVICE,
            text=_CONTEXT_GONE_TEXT,
            detail=f"service={service_id} catalog_size={len(allowed_service_ids)}",
        )
    # Specialist must be on the live tenant roster. One staff fetch feeds
    # both the membership check and the display-name lookup; a provider
    # failure here is a handoff, NOT a "stale context" verdict — the two
    # failure modes must stay distinguishable for the user.
    try:
        staff_rows = yclients.get_staff()
    except (YClientsAPIError, YClientsUnavailableError) as exc:
        logger.warning("booking.pick_slot.staff_failed err=%s", exc)
        return _handoff(
            tool_calls_made=[],
            reason="booking_yclients_failure",
            text=_FALLBACK_HANDOFF_TEXT,
            tenant_id=tenant_id,
        )
    master_lookup = _roster_lookup(tenant, staff_rows)
    allowed_master_ids = set(master_lookup)
    if master_id not in allowed_master_ids:
        return _refuse_callback(
            step="pick_slot",
            reason=REFUSAL_UNKNOWN_MASTER,
            text=_CONTEXT_GONE_TEXT,
            detail=f"master={master_id} roster_size={len(allowed_master_ids)}",
        )

    # DRF-1989: непродаваемое ребро — отказ с причиной, до ворот здоровья.
    offer_reason = _offer_refusal_for_edge(tenant, master_id, service_id)
    if offer_reason is not None:
        return _build_skill_result(
            text=client_text_for(offer_reason), tool_calls_made=[], confidence=_CONFIDENCE_OK
        )

    # Health-check gate — same rule as the LLM confirm path: gated
    # services route to a human instead of rendering a preview.
    if _service_requires_health_check(tenant, service_id, master_id):
        # DRF-1005: log the policy decision (this branch used to hand off
        # silently) and use the policy text, not the failure fallback.
        # DRF-1545: same handover, same reason to log the text — see the
        # confirm path above.
        logger.info(
            "booking.pick_slot.health_check_required tenant=%s master=%s service=%s "
            "contraindications=%s",
            tenant_id,
            master_id,
            service_id,
            "present" if _has_contraindication_text(tenant, service_id) else "absent",
        )
        return _handoff(
            tool_calls_made=[],
            reason="booking_health_check_required",
            text=_HEALTH_CHECK_HANDOFF_TEXT,
            tenant_id=tenant_id,
        )

    # A past slot means the keyboard outlived itself — recover locally
    # instead of hitting the provider with a date it will 4xx on.
    tapped_dt = datetime.fromisoformat(raw_dt)  # validated above
    now = timezone.now()
    if tapped_dt.tzinfo is None:
        now = now.replace(tzinfo=None)
    if tapped_dt < now:
        return _refuse_callback(
            step="pick_slot",
            reason=REFUSAL_EXPIRED_SLOT,
            text=_STALE_CONTEXT_TEXT,
            detail=f"slot={raw_dt} now={now.isoformat()}",
        )

    # Duplicate tap on the same slot button: reuse the identical active
    # preview instead of stacking a second PendingBookingAction row.
    existing = _find_identical_active_confirm_pending(
        tenant=tenant,
        bot_user=context.bot_user,
        master_id=master_id,
        service_id=service_id,
        slot_datetime=raw_dt,
    )
    if existing is not None:
        return _skill_result_for_existing_pending(
            existing,
            context=context,
            tenant=tenant,
            tenant_id=tenant_id,
        )

    # Slot availability re-check — the slot keyboard may be stale by tap
    # time (D05-D). A taken slot never produces a pending action; the
    # user gets fresh alternatives for the same day instead.
    target_date = raw_dt[:10]
    try:
        times = yclients.get_available_times(
            staff_id=master_id,
            date=target_date,
            service_ids=[service_id],
        )
    except YClientsScheduleUnavailableError as exc:
        logger.warning("booking.pick_slot.schedule_unavailable master=%s err=%s", master_id, exc)
        return _build_skill_result(
            text=SCHEDULE_UNAVAILABLE_TEXT,
            tool_calls_made=[],
            confidence=_CONFIDENCE_OK,
        )
    except (YClientsAPIError, YClientsUnavailableError) as exc:
        logger.warning("booking.pick_slot.slots_failed master=%s err=%s", master_id, exc)
        return _handoff(
            tool_calls_made=[],
            reason="booking_yclients_failure",
            text=_FALLBACK_HANDOFF_TEXT,
            tenant_id=tenant_id,
        )
    slots = [c for c in (_to_slot_candidate(t, target_date) for t in times) if c is not None]
    if not any(_same_slot_instant(c.datetime, raw_dt) for c in slots):
        logger.info("booking.pick_slot.slot_gone master=%s slot=%s", master_id, raw_dt)
        if slots:
            return _slot_pick_reply(
                text=_SLOT_TAKEN_PROMPT,
                slots=slots,
                master_id=master_id,
                service_id=service_id,
            )
        # OPEN_DECISIONS §25 п.5 (owner, 04.09.2026) — «выберите другую
        # дату» has to come with the dates. The old reply ended on that
        # instruction with no keyboard and no way back to this master's
        # calendar; the test that pinned the missing keyboard was pinning
        # the defect, not a decision.
        return _render_other_dates(
            master_id=master_id,
            service_id=service_id,
            exclude_date=target_date,
            yclients=yclients,
            tenant=tenant,
            prompt=_SLOT_TAKEN_NO_ALTERNATIVES,
            empty_prompt=_SLOT_TAKEN_NO_DATES,
            log_slug="pick_slot",
        )

    # Deterministic preview — confirm_booking validates + persists the
    # PendingBookingAction exactly as on the LLM path. The synthesised
    # ToolCall is recorded in tool_calls_made for telemetry parity with
    # the pick_date short-circuit.
    synth_call = ToolCall(
        id=f"synth:pick_slot:{master_id}:{service_id}:{raw_dt}",
        name=CONFIRM_BOOKING_TOOL_SPEC["name"],
        arguments={
            "master_id": master_id,
            "service_id": service_id,
            "slot_datetime": raw_dt,
        },
    )
    result = confirm_booking(
        client=yclients,
        arguments=synth_call.arguments,
        tenant=tenant,
        bot_user=context.bot_user,
        allowed_master_ids=allowed_master_ids,
        allowed_service_ids=allowed_service_ids,
        master_lookup=master_lookup,
        service_lookup=service_lookup,
    )
    if result.error in {"invalid_master_id", "invalid_service_id", "missing_slot"}:
        # Pre-validated above; a roster/catalog race mid-flow lands here.
        # Recoverable locally — no handoff, no pending row.
        return _refuse_callback(
            step="pick_slot",
            reason=REFUSAL_VALIDATION_RACE,
            text=_CONTEXT_GONE_TEXT,
            detail=f"err={result.error}",
        )
    if result.error:
        # DRF-1005: was a silent handoff — log the confirm_booking error.
        logger.info("booking.pick_slot.confirm_failed tenant=%s err=%s", tenant_id, result.error)
        return _handoff(
            tool_calls_made=[synth_call],
            reason="booking_yclients_failure",
            text=_FALLBACK_HANDOFF_TEXT,
            tenant_id=tenant_id,
        )

    # At most one active create-preview per user is enforced inside
    # confirm_booking itself (it supersedes earlier unconsumed CONFIRM
    # pendings next to row creation), so this path needs no extra step.

    # A created preview closes any D-10 continuation state — the
    # confirmation gate owns the flow from here (mirrors the LLM path).
    _clear_flow_state(context.conversation)
    _audit_handled(tenant_id=tenant_id, tool=CONFIRM_BOOKING_TOOL_SPEC["name"])
    return _build_skill_result(
        text=result.text,
        tool_calls_made=[synth_call],
        confidence=_CONFIDENCE_OK,
        action_data=_action_data_for_pending(result),
    )


def _same_slot_instant(candidate: str, tapped: str) -> bool:
    """True when two ISO datetimes denote the same slot.

    Exact string equality first (the common case — the tapped value came
    from a slot card rendered off the same provider field); parsed
    comparison second to tolerate offset-format drift. A naive/aware mix
    compares unequal, so it counts as different unless the strings
    matched.
    """
    if candidate == tapped:
        return True
    try:
        cand_dt = datetime.fromisoformat(candidate)
        tapped_dt = datetime.fromisoformat(tapped)
    except (TypeError, ValueError):
        return False
    if (cand_dt.tzinfo is None) != (tapped_dt.tzinfo is None):
        # The provider emits both shapes (offset-aware ``datetime`` field,
        # naive ``time`` fallback). A naive/aware mix compares unequal
        # even for the same wall-clock slot — compare wall clocks so the
        # re-check doesn't report the very slot on the keyboard as taken.
        return cand_dt.replace(tzinfo=None) == tapped_dt.replace(tzinfo=None)
    return bool(cand_dt == tapped_dt)


def _find_identical_active_confirm_pending(
    *,
    tenant: Any,
    bot_user: Any,
    master_id: int | str,
    service_id: int | str,
    slot_datetime: str,
) -> PendingBookingAction | None:
    """Latest unconsumed, unexpired CONFIRM pending with the same payload.

    Duplicate-tap safety for the deterministic pick_slot path: a second
    tap on the same slot button returns the existing preview instead of
    stacking another row. Payload ids are compared as strings so the
    flag-OFF int path and the flag-ON UUID path behave identically.
    """
    rows = PendingBookingAction.all_tenants.filter(
        tenant=tenant,
        bot_user=bot_user,
        kind=PendingBookingAction.Kind.CONFIRM,
        consumed_at__isnull=True,
        expires_at__gt=timezone.now(),
    ).order_by("-created_at")[:10]
    for row in rows:
        payload = row.payload or {}
        if (
            str(payload.get("master_id")) == str(master_id)
            and str(payload.get("service_id")) == str(service_id)
            and _same_slot_instant(str(payload.get("slot_datetime") or ""), slot_datetime)
        ):
            return row
    return None


def _skill_result_for_existing_pending(
    row: PendingBookingAction,
    *,
    context: SkillContext,
    tenant: Any,
    tenant_id: str,
) -> SkillResult:
    """Rebuild the preview card for an already-active pending row.

    The snapshot stored on the row (names + slot) is authoritative — no
    provider round-trip needed to re-render the same card with the same
    token, so both taps converge on one PendingBookingAction. Flow state
    is cleared exactly as on the new-preview path: the confirmation gate
    owns the flow from here.
    """
    payload = row.payload or {}
    preview_text = _format_confirm_preview(
        # DRF-1952 — адрес тенанта записи: строка отобрана по этому ``tenant``
        # (``_find_identical_active_confirm_pending``), без лишнего запроса.
        address_line=_salon_address_line(tenant),
        master_name=str(payload.get("master_name") or ""),
        service_name=str(payload.get("service_name") or ""),
        slot_datetime=str(payload.get("slot_datetime") or ""),
        # DRF-1708: тот же снимок, та же цена — превью не пересчитывается.
        quoted_price=payload.get("quoted_price"),
        quoted_duration_minutes=payload.get("quoted_duration_minutes"),
    )
    result = BookingToolResult(
        text=preview_text,
        pending=PendingPreview(
            kind=PendingBookingAction.Kind.CONFIRM,
            token=row.pk,
            preview_text=preview_text,
            keyboard=confirm_2_button(str(row.pk)),
        ),
    )
    _clear_flow_state(context.conversation)
    _audit_handled(tenant_id=tenant_id, tool=CONFIRM_BOOKING_TOOL_SPEC["name"])
    return _build_skill_result(
        text=preview_text,
        tool_calls_made=[],
        confidence=_CONFIDENCE_OK,
        action_data=_action_data_for_pending(result),
    )


def _render_date_picker(
    *,
    master_id: int | str,
    service_id: int | str,
    yclients: Any,
    tenant_id: str,
    tenant: Any = None,
    pref: TimePreference | None = None,
    expand_all: bool = False,
    conversation: Any = None,
) -> SkillResult:
    """Build the "when?" reply after a master pick.

    DRF-1325 changed WHAT is rendered, not where it comes from. Before,
    every one of the master's free days went out as a keyboard of
    ``2026-08-28``-shaped buttons — a bare calendar. Now the first three
    free days carry human captions («Сегодня» / «Завтра» / «Послезавтра»,
    a dated caption after that) and the rest hide behind «Выбрать дату»,
    which re-enters here with ``expand_all`` and renders the old full list.
    And when the user already SAID when («завтра вечером»), the day question
    is skipped entirely: the answer goes straight to that day — or, if the
    master has nothing on it, says so in one line and falls back to the
    chips rather than dropping the request in silence.

    Every caption is derived from ``dates``, the days the schedule read
    actually returned. That is not an availability guarantee (there is no
    authoritative availability contract; ``create`` still owns the final
    409 — ``docs/OD_SALON_P0_CONTRACT.md``). It is the weaker, honest
    property the ticket demands: a chip leads to something.

    Calls ``client.get_available_dates`` directly (no tool wrapper —
    the dates list isn't an LLM-grounded artefact, it's pure ops data).
    Renders the first :data:`_MAX_DATE_BUTTONS` dates as inline-keyboard
    buttons with ``cb:book:pick_date:<master_id>:<YYYY-MM-DD>:<service_id>``
    payloads.

    YClients failures fold into the same handoff path as the rest of
    the booking flow — UX is "переключаю на менеджера" rather than a
    raw error.
    """
    try:
        service_ids = [service_id] if service_id is not None else None
        dates = yclients.get_available_dates(staff_id=master_id, service_ids=service_ids)
    except YClientsScheduleUnavailableError as exc:
        # DRF-997: transient 429 / rate-limit on the date picker. Keep the
        # bot in the conversation with an honest retry message instead of
        # handing off to a manager.
        logger.warning("booking.pick_master.schedule_unavailable master=%s err=%s", master_id, exc)
        return _build_skill_result(
            text=SCHEDULE_UNAVAILABLE_TEXT,
            tool_calls_made=[],
            confidence=_CONFIDENCE_OK,
        )
    except (YClientsAPIError, YClientsUnavailableError) as exc:
        logger.warning("booking.pick_master.yclients_failed master=%s err=%s", master_id, exc)
        return _handoff(
            tool_calls_made=[],
            reason="booking_yclients_failure",
            text=_FALLBACK_HANDOFF_TEXT,
            tenant_id=tenant_id,
        )

    if not dates:
        # Valid empty result. Not a handoff — the bot still owns the
        # conversation and offers the other masters of the service
        # (09.11.2026; see _NO_DATES_OTHER_MASTERS_PROMPT).
        return _no_dates_reply(
            master_id=master_id,
            service_id=service_id,
            tenant=tenant,
            conversation=conversation,
        )

    # Даты нашлись — список «проверенных без дат» больше не о чём: расписание
    # могли дописать минуту назад, и держать его до конца срока значило бы
    # говорить «не нашлось» о мастере, у которого уже есть что предложить.
    _forget_no_dates(conversation)

    # «Сегодня» is computed in the SALON's zone, never the server's: the
    # server runs on UTC and Moscow is three hours ahead of it, so a
    # server-side "today" is the salon's yesterday for the first three hours
    # of every day. day_label falls back to a dated caption for anything
    # outside today..+2, so a stale day can never wear a relative word.
    today = local_today(tenant)
    ordered = sorted(dates)

    # The user already named a day. Honouring it is the whole ticket.
    wanted = resolve_date(pref, today)
    if wanted and not expand_all:
        if wanted in ordered:
            return _render_part_picker(
                master_id=master_id,
                service_id=service_id,
                date=wanted,
                yclients=yclients,
                tenant_id=tenant_id,
                tenant=tenant,
                pref=pref,
                heard=describe(pref, wanted, today),
            )
        # Asked for a day the master has nothing on. Saying so IS the
        # point: silence here is exactly the defect this ticket names.
        logger.info("booking.time_pref.day_unavailable master=%s date=%s", master_id, wanted)
        return _build_skill_result(
            text=_DAY_UNAVAILABLE_PROMPT.format(day=day_label(wanted, today).lower()),
            tool_calls_made=[],
            confidence=_CONFIDENCE_OK,
            action_data=_action_data_for_date_pick(
                master_id,
                ordered[:_MAX_DATE_BUTTONS],
                service_id,
                today=today,
                collapse=True,
            ),
        )

    capped = ordered[:_MAX_DATE_BUTTONS]
    return _build_skill_result(
        # The expansion is a different answer to a different tap and says so.
        text=_DATE_PICK_ALL_PROMPT if expand_all else _DATE_PICK_PROMPT,
        tool_calls_made=[],
        confidence=_CONFIDENCE_OK,
        action_data=_action_data_for_date_pick(
            master_id, capped, service_id, today=today, collapse=not expand_all
        ),
    )


def _render_part_picker(
    *,
    master_id: int | str,
    service_id: int | str,
    date: str,
    yclients: Any,
    tenant_id: str,
    tenant: Any = None,
    pref: TimePreference | None = None,
    heard: str = "",
) -> SkillResult:
    """Ask «утро / день / вечер» for one day — or skip straight to the times.

    The buckets come from :mod:`apps.orchestrator.time_preference`, the one
    place that defines where morning ends and evening begins, so the word on
    the chip means the same thing here, in the parse of «завтра вечером» and
    in the readback.

    Three shortcuts keep this from adding a pointless tap:

    * the user already named a part and it has slots → those slots;
    * exactly one part has slots → that part's slots (a one-button question
      is not a question);
    * the day has no slots at all → the honest line instead of an empty
      keyboard.
    """
    try:
        service_ids = [service_id] if service_id is not None else None
        times = yclients.get_available_times(staff_id=master_id, date=date, service_ids=service_ids)
    except YClientsScheduleUnavailableError as exc:
        logger.warning("booking.pick_date.schedule_unavailable master=%s err=%s", master_id, exc)
        return _build_skill_result(
            text=SCHEDULE_UNAVAILABLE_TEXT,
            tool_calls_made=[],
            confidence=_CONFIDENCE_OK,
        )
    except (YClientsAPIError, YClientsUnavailableError) as exc:
        logger.warning("booking.pick_date.yclients_failed master=%s err=%s", master_id, exc)
        return _handoff(
            tool_calls_made=[],
            reason="booking_yclients_failure",
            text=_FALLBACK_HANDOFF_TEXT,
            tenant_id=tenant_id,
        )

    slots = [c for c in (_to_slot_candidate(t, date) for t in times) if c is not None]
    today = local_today(tenant)
    if not slots:
        # DRF-1490 — the sibling branch in :func:`_render_date_picker` says
        # this exact sentence WITH the picker under it; this one said it
        # with nothing. The sentence is right and the keyboard was missing,
        # not the other way round: «Вот ближайшие дни:» is the honest answer
        # to a day that holds nothing, and the days are one schedule read
        # away. The other branch is the one that was already correct.
        logger.info("booking.pick_date.day_empty master=%s date=%s", master_id, date)
        return _render_other_dates(
            master_id=master_id,
            service_id=service_id,
            exclude_date=date,
            yclients=yclients,
            tenant=tenant,
            prompt=_DAY_UNAVAILABLE_PROMPT.format(day=day_label(date, today).lower()),
            empty_prompt=_DAY_UNAVAILABLE_NO_DATES.format(day=day_label(date, today).lower()),
            log_slug="pick_date",
        )

    present = [p for p in PART_ORDER if _slots_in_part(slots, p)]

    wanted_part = pref.part if pref is not None else None
    if wanted_part is not None and wanted_part in present:
        # These two branches render a slot keyboard without going through the
        # show_slots TOOL, so the audit row the tool would have written has to
        # be written here — a rendered slot list must be visible in the audit
        # trail no matter which code path produced it.
        _audit_handled(tenant_id=tenant_id, tool=SHOW_SLOTS_TOOL_SPEC["name"])
        return _slot_pick_reply(
            text=_slot_prompt(date, wanted_part, today, heard=heard),
            slots=_slots_in_part(slots, wanted_part),
            master_id=master_id,
            service_id=service_id,
        )

    if wanted_part is not None and present:
        # Asked for an evening this day does not have. Name the gap, then
        # offer what the day really holds — never a silent substitution.
        logger.info(
            "booking.time_pref.part_unavailable master=%s date=%s part=%s",
            master_id,
            date,
            wanted_part,
        )
        return _build_skill_result(
            text=_PART_UNAVAILABLE_PROMPT.format(
                day=day_label(date, today),
                part=PART_PHRASES[wanted_part],
            ),
            tool_calls_made=[],
            confidence=_CONFIDENCE_OK,
            action_data=_action_data_for_part_pick(master_id, date, present, service_id),
        )

    if len(present) == 1:
        only = present[0]
        _audit_handled(tenant_id=tenant_id, tool=SHOW_SLOTS_TOOL_SPEC["name"])
        return _slot_pick_reply(
            text=_slot_prompt(date, only, today, heard=heard),
            slots=_slots_in_part(slots, only),
            master_id=master_id,
            service_id=service_id,
        )

    return _build_skill_result(
        text=_PART_PICK_PROMPT.format(day=day_label(date, today).lower()),
        tool_calls_made=[],
        confidence=_CONFIDENCE_OK,
        action_data=_action_data_for_part_pick(master_id, date, present, service_id),
    )


def _slots_in_part(slots: list, part: str) -> list:
    """Slots of ``slots`` inside ``part``. One definition, one call site each."""
    return [s for s in slots if part_of_iso_datetime(getattr(s, "datetime", "") or "") == part]


def _slot_prompt(date: str, part: str | None, today: Any, *, heard: str = "") -> str:
    """«Завтра вечером — вот что свободно:» / «Выбери время:».

    ``heard`` carries the user's own words when the narrowing came from what
    they SAID rather than from a tap, so the reply shows the request was
    heard instead of quietly acting on it.
    """
    if heard:
        return _HEARD_SLOT_PROMPT.format(heard=heard)
    if part is None:
        return _SLOT_PICK_PROMPT
    return _PART_SLOT_PROMPT.format(day=day_label(date, today), part=PART_PHRASES[part])


def _action_data_for_part_pick(
    master_id: int | str,
    date: str,
    parts: list[str],
    service_id: int | str,
) -> dict[str, Any]:
    """Part-of-day chips + the «Точное время» escape hatch.

    Only parts that HAVE slots on ``date`` are passed in — a chip must lead
    to something, and «Вечер» on a day whose last slot is 15:00 is a button
    into a dead end.
    """
    buttons = [
        {
            "label": f"{PART_CHIP_LABELS[p]} ({PART_RANGE_HINTS[p]})",
            "callback": f"{CALLBACK_BOOK_PICK_PART_PREFIX}{master_id}:{date}:{p}:{service_id}",
        }
        for p in parts
    ]
    buttons.append(
        {
            "label": _LABEL_EXACT_TIME,
            "callback": f"{CALLBACK_BOOK_PICK_PART_PREFIX}{master_id}:{date}:any:{service_id}",
        }
    )
    return {
        "attachments": [{"type": "inline_keyboard", "payload": {"buttons": buttons}}],
        "kind": "part_pick",
        "master_id": master_id,
    }


def _action_data_for_date_pick(
    master_id: int | str,
    dates: list[str],
    service_id: int | str | None = None,
    *,
    today: Any = None,
    collapse: bool = False,
) -> dict[str, Any]:
    """Build the day keyboard from a schedule dates list.

    One button per date, callback
    ``cb:book:pick_date:<master_id>:<YYYY-MM-DD>:<service_id>``.
    Master id and service id are embedded so the date-pick callback stays
    self-contained — no re-fetching context from history.

    DRF-1325: with ``collapse`` the first :data:`_MAX_DAY_CHIPS` days are
    captioned «Сегодня / Завтра / Послезавтра» (relative to ``today`` in the
    SALON's zone, not the server's) and the remainder collapses into a single
    «Выбрать дату» button that re-renders this same keyboard in full. The
    callbacks are unchanged: a chip is the existing date button wearing a
    word a person reads without decoding.
    """
    service_suffix = f":{service_id}" if service_id is not None else ""
    shown = dates[:_MAX_DAY_CHIPS] if collapse else dates
    buttons = [
        {
            "label": day_label(d, today) if today is not None else _date_button_label(d),
            "callback": f"{CALLBACK_BOOK_PICK_DATE_PREFIX}{master_id}:{d}{service_suffix}",
        }
        for d in shown
    ]
    if collapse and len(dates) > len(shown) and service_id is not None:
        buttons.append(
            {
                "label": _LABEL_PICK_DATE,
                "callback": f"{CALLBACK_BOOK_MORE_DATES_PREFIX}{master_id}:{service_id}",
            }
        )
    return {
        "attachments": [
            {
                "type": "inline_keyboard",
                "payload": {"buttons": buttons},
            }
        ],
        "kind": "date_pick",
        "master_id": master_id,
    }


def _date_button_label(date_str: str) -> str:
    """Readable label for a date button. Format ``📅 22 мая (Ср)``.

    Falls back to the raw ``YYYY-MM-DD`` if parsing fails — UX still
    workable, just less pretty.
    """
    try:
        from datetime import date as _date

        d = _date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return f"📅 {date_str}"
    month = _RU_MONTHS_SHORT[d.month - 1] if 1 <= d.month <= 12 else ""
    wd = _RU_WEEKDAYS_SHORT[d.weekday()] if 0 <= d.weekday() <= 6 else ""
    return f"📅 {d.day} {month} ({wd})".strip()


def _slot_button_label(slot) -> str:
    """One-line readable label for the slot-pick button.

    Format: ``🕐 22 мая (Ср) 14:00``. ISO datetime is parsed defensively;
    if parsing fails the raw datetime string is rendered — UX is still
    workable, just less pretty.
    """
    raw = slot.datetime or ""
    try:
        from datetime import datetime as _dt

        # YClients returns ``YYYY-MM-DDTHH:MM:SS`` — fromisoformat handles it.
        ts = _dt.fromisoformat(raw)
    except (TypeError, ValueError):
        return f"🕐 {raw}"
    day = ts.day
    month = _RU_MONTHS_SHORT[ts.month - 1] if 1 <= ts.month <= 12 else ""
    wd = _RU_WEEKDAYS_SHORT[ts.weekday()] if 0 <= ts.weekday() <= 6 else ""
    return f"🕐 {day} {month} ({wd}) {ts.strftime('%H:%M')}".strip()


def _slots_payload(result: BookingToolResult) -> list[dict[str, Any]] | None:
    if not result.slots:
        return None
    return [{"datetime": s.datetime, "duration_minutes": s.duration_minutes} for s in result.slots]


def _confirmation_payload(result: BookingToolResult) -> dict[str, Any] | None:
    c = result.confirmation
    if c is None or not c.ok:
        return None
    return {
        "record_id": c.record_id,
        "visit_at": c.visit_at,
        "master_name": c.master_name,
        "service_name": c.service_name,
    }


def _pending_payload(result: BookingToolResult) -> dict[str, Any] | None:
    p = result.pending
    if p is None:
        return None
    return {
        "kind": p.kind,
        "preview_text": p.preview_text,
        "token": str(p.token),
    }


def _action_data_for_pending(result: BookingToolResult) -> dict[str, Any] | None:
    """Build the ``SkillResult.action_data`` payload carrying the keyboard.

    Channel adapters consume ``action_data["attachments"]`` to render
    inline keyboards — same shape used by ``cb:rem:*`` reminders
    (see :func:`apps.bookings.tasks._build_attachments`). The
    platform-canonical UI envelope is:

        {"attachments": [{"type": "inline_keyboard",
                          "payload": {"buttons": [...]}}]}

    Two tool families produce keyboards:

    * Preview-gated destructive verbs (confirm / cancel / reschedule)
      — keyboard lives on ``result.pending.keyboard``.
    * ``buy_certificate`` (B7) — keyboard lives on ``result.keyboard``,
      carries a single URL-button to the YooKassa checkout.

    Returns ``None`` when neither is present — keeps the SkillResult
    clean for non-destructive tool paths (show_masters / show_slots /
    show_my_bookings / calc_price).
    """
    if result.pending is not None:
        return {
            "attachments": [
                {
                    "type": "inline_keyboard",
                    "payload": {"buttons": result.pending.keyboard},
                }
            ],
            "pending_action": {
                "kind": result.pending.kind,
                "token": str(result.pending.token),
            },
        }
    if result.keyboard:
        out: dict[str, Any] = {
            "attachments": [
                {
                    "type": "inline_keyboard",
                    "payload": {"buttons": result.keyboard},
                }
            ],
        }
        if result.certificate is not None and result.certificate.ok:
            out["certificate"] = {
                "order_id": result.certificate.order_id,
                "amount_rub": str(result.certificate.amount_rub),
                "checkout_url": result.certificate.checkout_url,
            }
        return out
    return None


def _price_payload(result: BookingToolResult) -> dict[str, Any] | None:
    p = result.price
    if p is None:
        return None
    return {
        "service_name": p.service_name,
        "original_price": str(p.original_price) if p.original_price is not None else None,
        "final_price": str(p.final_price) if p.final_price is not None else None,
        "discount_percent": p.discount_percent,
        "promo_status": p.promo_status,
        # «от …»: the masters price differently and none was chosen, so the
        # figure is the LOWEST, not the price (owner decision 12.11.2026).
        # The model sees the bare number above and would otherwise state it
        # as exact — the flag is what keeps the «от» on the LLM path too.
        "price_is_from": p.price_is_from,
        # Solo workspace: no administrator to «озвучить цену» — the
        # rendered_text already says so; the flag stops a salon rephrase.
        "solo": p.solo,
        # Pre-rendered text — the deterministic fallback. The LLM may
        # rephrase but should preserve the numbers verbatim.
        "rendered_text": result.text,
    }


def _certificate_payload(result: BookingToolResult) -> dict[str, Any] | None:
    """Splice the ``buy_certificate`` payload for the second LLM call.

    The LLM must preserve the amount + the checkout URL verbatim (the
    URL goes into the inline button via ``action_data``). It picks
    the conversational frame based on whether the issuance succeeded.
    """
    cert = result.certificate
    if cert is None:
        return None
    return {
        "ok": cert.ok,
        "order_id": cert.order_id,
        "amount_rub": str(cert.amount_rub),
        "checkout_url": cert.checkout_url,
        "error": cert.error,
        "rendered_text": result.text,
    }


def _refusal_payload(result: BookingToolResult, tool_name: str) -> dict[str, Any] | None:
    """DRF-2672 — the refusal itself, for the second LLM call.

    Every other payload here reads a success field, so a refusal that is
    not a handoff reached the second call as an empty prompt — the model
    answered blind. ``buy_certificate`` is the one tool that already
    reports its own failure (:func:`_certificate_payload`), so it is left
    to that block rather than told twice.
    """
    if not result.error or result.certificate is not None:
        return None
    return {"tool": tool_name, "error": result.error}


def _no_slots_payload(result: BookingToolResult, tool_name: str) -> dict[str, Any] | None:
    """DRF-2672 — ``show_slots`` succeeded and found no free time.

    Not an error, so :func:`_refusal_payload` does not see it, and
    :func:`_slots_payload` is ``None`` on an empty list — the «нет» stayed
    in ``result.text`` and never reached the model.
    """
    if tool_name != SHOW_SLOTS_TOOL_SPEC["name"] or result.error or result.slots:
        return None
    return {"rendered_text": result.text}


def _bookings_payload(result: BookingToolResult, tool_name: str) -> list[dict[str, Any]] | None:
    if tool_name != SHOW_MY_BOOKINGS_TOOL_SPEC["name"]:
        return None
    return [
        {
            "record_id": b.record_id,
            "visit_at": b.visit_at,
            "master_name": b.master_name,
            "service_name": b.service_name,
            # DRF-2701 — расписание прочитано, записи в нём нет.
            "unconfirmed": b.unconfirmed,
        }
        for b in result.bookings
    ]


# ---------------------------------------------------------------------------
# SkillResult builders
# ---------------------------------------------------------------------------


def _build_skill_result(
    *,
    text: str,
    tool_calls_made: list[ToolCall],
    confidence: float | None,
    action_data: dict[str, Any] | None = None,
) -> SkillResult:
    return SkillResult(
        reply_text=text,
        action_type="booking",
        action_data=action_data,
        tool_calls_made=tool_calls_made,
        confidence=confidence,
        meta={"skill": "booking"},
    )


# ── The single exit for a refused booking-callback tap (DRF-1473) ─────────
#
# Refusal reason vocabulary. Locked, like the handoff reasons above, and for
# the same purpose: a name that means one thing is what makes six lines in a
# journal answer «why» without a bisect.
#
#: The payload could not be read — a missing service id, an id that is
#: neither int nor UUID, a datetime that does not parse.
REFUSAL_MALFORMED_CALLBACK = "malformed_callback"
#: The payload named a service the tenant's live catalog does not have.
REFUSAL_UNKNOWN_SERVICE = "unknown_service"
#: The payload named a specialist the tenant's live roster does not have.
#: The pilot defect (DRF-1473) landed here through a truncated roster read.
REFUSAL_UNKNOWN_MASTER = "unknown_master"
#: Master and service passed the pre-checks, then lost a race against a
#: catalog / roster change inside ``confirm_booking``.
REFUSAL_VALIDATION_RACE = "validation_race"
#: The one refusal that is genuinely about time: the tapped slot is past.
REFUSAL_EXPIRED_SLOT = "expired_slot"


def _refuse_callback(
    *,
    step: str,
    reason: str,
    text: str,
    detail: str = "",
) -> SkillResult:
    """Refuse a booking-callback tap, saying the SAME thing twice.

    Once to the person (``text``) and once to the journal (``reason``), so
    the two can never drift apart the way they had before DRF-1473 — where
    five different causes shared one sentence and two of them logged nothing
    at all. ``step`` is the callback being handled (``pick_slot``,
    ``pick_master``…), ``detail`` any ids worth carrying.

    Not a handoff and not an error: these are recoverable locally, exactly
    as before. Only the wording and the log line changed.
    """
    logger.info(
        "booking.%s.refused reason=%s%s",
        step,
        reason,
        f" {detail}" if detail else "",
    )
    return _build_skill_result(text=text, tool_calls_made=[], confidence=_CONFIDENCE_OK)


def _handoff(
    *,
    tool_calls_made: list[ToolCall],
    reason: str,
    text: str,
    tenant_id: str,
) -> SkillResult:
    write_audit(
        EVENT_BOOKING_HANDOFF,
        target="BookingSkill",
        payload={"tenant_id": tenant_id, "reason": reason},
    )
    return SkillResult(
        reply_text=text,
        action_type="booking",
        should_handoff=True,
        handoff_reason=reason,
        tool_calls_made=tool_calls_made,
        meta={"skill": "booking"},
    )


def _audit_handled(*, tenant_id: str, tool: str) -> None:
    write_audit(
        EVENT_BOOKING_HANDLED,
        target="BookingSkill",
        payload={"tenant_id": tenant_id, "tool": tool},
    )


def _load_tenant_master_roster(tenant: Any) -> tuple[list[dict[str, str]], bool]:
    """E0#1 Variant A — load bookable CatalogMaster roster для prompt
    pre-injection. Returns ``(roster, is_truncated)``.

    Per founder verdict 2026-06-02 + memory `pilot_scope_discipline`.
    Read-only against the catalog mirror (per ADR-0009 §Hard rule #2 —
    no cross-repo DB / REST call; mirror staleness ≤15-min is accepted
    SLO). Strictly tenant-scoped via ``all_tenants.filter(tenant=...)``
    — caller may not have a tenant_scope context active depending on
    dispatch path, so the explicit filter is the safety belt.

    **Adversarial CR #955 changes:**

    * **F2** — bookability is asked of the canonical predicate instead
      of an `is_active`-only gate, which surfaced PENDING / EXPIRED /
      CANCELLED invite masters (M0 invite-flow rows with `is_active=
      True` by default until accepted) and created a false-positive
      roster vs the YClients-grounded ``show_masters`` tool result.
      Since DRF-1544 the predicate is read from
      :data:`apps.catalog.master_state.AVAILABLE` rather than spelled
      out here, so the roster the model is told about and the shelf the
      customer can actually book from cannot drift apart. That matters
      more here than anywhere else: a name in this roster is a name the
      assistant will confirm as bookable, so a master the predicate
      excludes must never reach the prompt.
    * **F3** — return a `(roster, is_truncated)` tuple так prompt
      renderer can weaken the «такого мастера нет» rule when the cap
      fired. Without this, alphabetically-late masters get false
      denial. Overflow probe (``[:cap+1]``) is now actually wired —
      previously the +1 row was sliced off without any signal use.
    * **F7** — `specialization` is loaded but NOT surfaced into the
      prompt (renderer drops it per ADR-0011 safety concerns). Loader
      preserves the field shape для backwards-compat с any caller
      that might want it for non-prompt purposes (none today).

    Failure mode: any unexpected DB / ORM exception is logged WARN
    and surfaces as `([], False)`. Pre-injection is defence-in-depth
    — the booking flow still works через the original `show_masters`
    path when the roster block is absent. Critical: this function
    MUST NOT raise (would 500 the customer turn).
    """
    try:
        from apps.catalog.master_state import AVAILABLE
        from apps.catalog.models import CatalogMaster

        rows = list(
            CatalogMaster.all_tenants.filter(AVAILABLE, tenant=tenant)
            .order_by("name")
            .values("name", "specialization")[: _KNOWN_MASTERS_ROSTER_CAP + 1]
        )
    except Exception as exc:  # noqa: BLE001 — observability never crashes the turn
        logger.warning(
            "booking.known_masters.load_failed tenant=%s err=%s",
            getattr(tenant, "id", "?"),
            exc,
        )
        return [], False

    if not rows:
        return [], False

    # F3 overflow signal — the +1 probe row, if present, means the
    # alphabetical top-N has truncated the real roster. Surface to
    # the caller so the prompt rule can be relaxed («call show_masters
    # if uncertain» instead of «такого мастера нет»).
    is_truncated = len(rows) > _KNOWN_MASTERS_ROSTER_CAP
    if is_truncated:
        logger.warning(
            "booking.known_masters.capped tenant=%s cap=%d "
            "(at least one master не surfaced — relaxing prompt rule)",
            getattr(tenant, "id", "?"),
            _KNOWN_MASTERS_ROSTER_CAP,
        )

    roster = [
        {
            "name": (row.get("name") or "").strip(),
            "specialization": (row.get("specialization") or "").strip(),
        }
        for row in rows[:_KNOWN_MASTERS_ROSTER_CAP]
        if (row.get("name") or "").strip()
    ]
    return roster, is_truncated


# ---------------------------------------------------------------------------
# Keyword fallback (Sprint-3 callers / tests)
# ---------------------------------------------------------------------------


def _legacy_keyword_match(text: str) -> bool:
    lower = (text or "").lower()
    return any(kw in lower for kw in _BOOKING_KEYWORDS)


# ---------------------------------------------------------------------------
# D-10 — booking-flow continuation state (skill_state["booking_flow"])
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# «Нет свободных дат» → другие мастера услуги (09.11.2026)
# ---------------------------------------------------------------------------


class _OtherMaster(NamedTuple):
    """Мастер услуги под кнопку: то, что читает ``_master_button_label``,
    плюс оба его ключа — pk зеркала и id каталога."""

    id: uuid.UUID
    name: str
    specialization: str
    catalog_id: uuid.UUID | None

    def ids(self) -> set[str]:
        return {_id_text(self.id), _id_text(self.catalog_id)} - {""}


def _id_text(value: Any) -> str:
    """Ключ мастера как текст в одном написании: UUID — каноническом."""
    if value is None:
        return ""
    text = str(value).strip()
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _no_dates_reply(
    *,
    master_id: int | str,
    service_id: int | str,
    tenant: Any,
    conversation: Any,
) -> SkillResult:
    """Ответ на пустой список дат: другие мастера услуги вместо тупика.

    Три исхода. Есть кого предложить — прежняя фраза с приглашением выбрать
    другого мастера плюс клавиатура выбора мастера с теми же колбэками
    ``cb:book:pick_master:<pk>:<service>``, что и у карточек после поиска:
    тап ведёт сюда же, и мастер без дат пополняет список проверенных.
    Другие мастера есть, но проверены все — об этом сказано прямо. Во всех
    остальных случаях (единственный мастер услуги, каталог не ответил, флаг
    REST выключен) — прежняя строка без кнопок, как и было.

    Колбэк может нести мастера любым из двух ключей — pk зеркала или id
    каталога (DRF-2695), поэтому и память, и исключение сравнивают по обоим.
    Память пишется, только когда есть кого помнить: единственному мастеру
    услуги и выключенному флагу прежний ответ достаётся без записи в диалог.
    """
    candidates = _masters_of_service(tenant=tenant, service_id=service_id)
    tapped = {_id_text(master_id)}
    others = [m for m in (candidates or []) if not (m.ids() & tapped)]
    known_empty = (
        _remember_no_dates(conversation, master_id=master_id, service_id=service_id)
        if others
        else tapped
    )
    fresh = [m for m in others if not (m.ids() & known_empty)]
    logger.info(
        "booking.pick_master.no_dates master=%s service=%s others=%s offered=%s known_empty=%s",
        master_id,
        service_id,
        "?" if candidates is None else len(others),
        len(fresh),
        len(known_empty),
    )
    if fresh:
        return _build_skill_result(
            text=_NO_DATES_OTHER_MASTERS_PROMPT,
            tool_calls_made=[],
            confidence=_CONFIDENCE_OK,
            action_data=_action_data_for_master_pick(
                fresh[:_NO_DATES_MAX_OTHER_MASTERS], service_id=service_id
            ),
        )
    return _build_skill_result(
        text=_NO_DATES_NOBODY_LEFT if others else _DATE_PICKER_FALLBACK_NO_DATES,
        tool_calls_made=[],
        confidence=_CONFIDENCE_OK,
    )


def _remember_no_dates(
    conversation: Any, *, master_id: int | str, service_id: int | str
) -> set[str]:
    """Запомнить мастера без дат; вернуть всех таких по этой услуге.

    Состояние ``skill_state[_NO_DATES_STATE_KEY]`` относится к одной услуге:
    другая услуга или истёкший срок начинают список заново. Запись
    fail-soft, как у :func:`_write_flow_state`, с тем же событием в
    телеметрии: без памяти бот всего лишь предложит уже проверенного
    мастера ещё раз.
    """
    now = timezone.now()
    raw = (getattr(conversation, "skill_state", None) or {}).get(_NO_DATES_STATE_KEY)
    masters: list[str] = []
    if isinstance(raw, dict) and str(raw.get("service_id")) == str(service_id):
        try:
            expires_at = datetime.fromisoformat(str(raw.get("expires_at") or ""))
        except ValueError:
            expires_at = None
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = timezone.make_aware(expires_at)
        remembered = raw.get("masters")
        if expires_at is not None and expires_at > now and isinstance(remembered, list):
            masters = [_id_text(m) for m in remembered]
    if _id_text(master_id) not in masters:
        masters.append(_id_text(master_id))
    if conversation is not None:
        from apps.conversations.services import write_skill_state

        state = {
            "service_id": str(service_id),
            "masters": masters,
            "expires_at": (now + _NO_DATES_STATE_TTL).isoformat(),
        }
        try:
            write_skill_state(conversation, _NO_DATES_STATE_KEY, state)
        except Exception:  # noqa: BLE001 — память, а не истина; ход не ронять
            logger.warning(
                "booking.no_dates.state_write_failed conversation=%s",
                getattr(conversation, "id", "?"),
                exc_info=True,
            )
            emit(
                BOOKING_FLOW_STATE_WRITE_FAILED,
                distinct_id="",
                dialog_id=getattr(conversation, "id", None),
                properties={
                    "conversation_id": str(getattr(conversation, "id", "")),
                    "subkey": _NO_DATES_STATE_KEY,
                },
            )
    return set(masters)


def _forget_no_dates(conversation: Any) -> None:
    """Стереть список «проверенных без дат», когда у мастера даты нашлись."""
    if not (getattr(conversation, "skill_state", None) or {}).get(_NO_DATES_STATE_KEY):
        return
    from apps.conversations.services import write_skill_state

    try:
        write_skill_state(conversation, _NO_DATES_STATE_KEY, None)
    except Exception:  # noqa: BLE001 — та же логика, что у _remember_no_dates
        logger.warning(
            "booking.no_dates.state_clear_failed conversation=%s",
            getattr(conversation, "id", "?"),
            exc_info=True,
        )


def _masters_of_service(*, tenant: Any, service_id: int | str) -> list[_OtherMaster] | None:
    """Продаваемые мастера салона с этой услугой, по имени.

    ``None`` — «не знаем»: нет арендатора, флаг REST выключен, услуга названа
    не ключом каталога Ayla или база не ответила; тогда ответ остаётся
    прежним. Пустой список — знаем, что мастеров нет.

    Условия те же, что у поиска и карточек: ребро продаётся (``sellable``),
    услуга включена, мастер проходит :func:`available_q`. Сверх того нужен
    ``catalog_specialist_id``: кнопка ведёт за датами в каталог Ayla, и
    мастер без этого ключа там не находится — тап по нему кончился бы
    передачей менеджеру. Это условие на кнопку, не на витрину: ворота
    ``MASTER_CATALOG_IDENTITY_REQUIRED`` остаются как есть.
    """
    if tenant is None or service_id is None or not _booking_via_ayla():
        return None
    try:
        service_key = uuid.UUID(str(service_id))
    except ValueError:
        return None
    try:
        from apps.catalog.master_state import available_q
        from apps.catalog.models import CatalogMaster, MasterService

        # ``all_tenants`` с явным ``tenant=``, как у остальных читателей зеркала
        # в этом файле: колбэк может прийти и без активного ``tenant_scope``,
        # а ``.objects`` в режиме аудита отдал бы пустую выборку без ошибки.
        master_ids = (
            MasterService.all_tenants.filter(
                tenant=tenant,
                service__tenant=tenant,
                service__is_active=True,
                service__ayla_service_id=service_key,
            )
            .sellable()
            .values_list("master_id", flat=True)
        )
        rows = list(
            CatalogMaster.all_tenants.filter(
                available_q(),
                tenant=tenant,
                id__in=master_ids,
                catalog_specialist_id__isnull=False,
            )
            .order_by("name", "id")
            .values("id", "name", "specialization", "catalog_specialist_id")
        )
    except Exception as exc:  # noqa: BLE001 — подсказка, а не истина; ход не ронять
        logger.warning(
            "booking.no_dates.masters_of_service_failed tenant=%s service=%s err=%s",
            getattr(tenant, "id", "?"),
            service_id,
            exc,
        )
        return None
    return [
        _OtherMaster(
            id=row["id"],
            name=row["name"] or "",
            specialization=row["specialization"] or "",
            catalog_id=row["catalog_specialist_id"],
        )
        for row in rows
    ]


def _read_flow_state(conversation: Any) -> dict[str, Any] | None:
    """Return the active flow state, or None when missing/expired.

    Lazy expiry: stale state is simply not claimed (and NOT deleted
    here — matches() must stay side-effect free); the next write or
    clear overwrites/removes the subkey.
    """
    raw = (getattr(conversation, "skill_state", None) or {}).get(_FLOW_STATE_KEY)
    if not isinstance(raw, dict):
        return None
    try:
        expires_at = datetime.fromisoformat(str(raw.get("expires_at") or ""))
    except ValueError:
        return None
    if expires_at.tzinfo is None:
        expires_at = timezone.make_aware(expires_at)
    if expires_at <= timezone.now():
        return None
    return raw


def _write_flow_state(conversation: Any, *, flow: str, bookings: list[Any]) -> None:
    """Open/refresh the continuation state after a disambiguation reply."""
    from apps.conversations.services import write_skill_state

    state = {
        "flow": flow,
        "stage": _FLOW_STAGE_AWAITING_SELECTION,
        "bookings": [
            {
                "record_id": str(b.record_id),
                "visit_at": b.visit_at,
                "master_name": b.master_name,
                "service_name": b.service_name,
            }
            for b in bookings
        ],
        "expires_at": (timezone.now() + _FLOW_STATE_TTL).isoformat(),
    }
    try:
        write_skill_state(conversation, _FLOW_STATE_KEY, state)
    except Exception:  # noqa: BLE001 — state is an optimization, never crash the turn
        logger.warning(
            "booking.flow.state_write_failed conversation=%s",
            getattr(conversation, "id", "?"),
            exc_info=True,
        )
        # Review finding #5 — without a telemetry row this failure mode
        # is a single log line and the feature silently degrades to
        # pre-D-10 behaviour (e.g. when called outside tenant_scope).
        # ``emit`` is fail-soft; if the root cause IS a missing tenant
        # scope, the Event insert fails too and is swallowed inside
        # emit(). The slug is canonical (review round 2 — a raw string
        # literal also triggered events.emit.non_canonical WARNINGs).
        emit(
            BOOKING_FLOW_STATE_WRITE_FAILED,
            distinct_id="",
            dialog_id=getattr(conversation, "id", None),
            properties={"conversation_id": str(getattr(conversation, "id", ""))},
        )


def _clear_flow_state(conversation: Any) -> None:
    """Remove the continuation state (preview created / user aborted)."""
    if not (getattr(conversation, "skill_state", None) or {}).get(_FLOW_STATE_KEY):
        return
    from apps.conversations.services import write_skill_state

    try:
        write_skill_state(conversation, _FLOW_STATE_KEY, None)
    except Exception:  # noqa: BLE001 — same fail-soft rationale as _write_flow_state
        logger.warning(
            "booking.flow.state_clear_failed conversation=%s",
            getattr(conversation, "id", "?"),
            exc_info=True,
        )


def clear_booking_flow(conversation: Any) -> None:
    """Public wrapper over :func:`_clear_flow_state` for the gate skill.

    The preview gate (``apps.bookings.callbacks``) clears the flow on
    every decision it owns — otherwise a text confirm/cancel resolved
    via the pending-grace window leaves the continuation state alive
    for the rest of its TTL and the booking skill keeps claiming
    selection-shaped turns against a stale disambiguation context
    (review finding #4).
    """
    _clear_flow_state(conversation)


def _maybe_write_flow_state(
    context: SkillContext,
    *,
    message_text: str,
    tool_result: BookingToolResult,
    tenant_id: str,
) -> None:
    """Open the continuation state when a mutation turn lists bookings.

    Fires only when ALL of these hold:
    * the user's own words are a mutation request (reschedule / cancel)
      — read-only lookups («когда моя запись?») never open a flow;
    * the tool returned at least one booking (nothing to select from
      otherwise).
    """
    flow = booking_mutation_flow(message_text)
    if flow is None or not tool_result.bookings:
        return
    _write_flow_state(context.conversation, flow=flow, bookings=tool_result.bookings)
    logger.info(
        "booking.flow.stage tenant_id=%s conversation_id=%s flow=%s stage=%s trace_id=%s",
        tenant_id,
        context.conversation.id,
        flow,
        _FLOW_STAGE_AWAITING_SELECTION,
        context.trace_id,
    )


def _flow_context_payload(
    flow_state: dict[str, Any] | None,
    *,
    tenant: Any,
    query_text: str = "",
) -> dict[str, Any] | None:
    """Phase-1 prompt grounding for a continuation turn (D-10).

    Injected only when the current turn is actually a continuation —
    selection-shaped («первую», «20:00», «на завтра») or confirm-vocab
    («да» replaying a Phase-1 free-text «Подтверждаете?» that never
    created a pending row). A fresh booking request claimed via the
    keyword/lookup fallbacks while a flow happens to be alive must NOT
    get the «АКТИВНЫЙ СЦЕНАРИЙ… НЕ начинай сначала» block (review
    round 2): the stored context belongs to a different request. The
    flow state itself survives — the next selection-shaped turn still
    picks it up.

    ``now_local`` is the SALON's clock — the prompt says so in as many
    words («локальное время салона»). It used to be the server's: the
    project runs on UTC and no zone is ever activated, so the model was
    told a time three hours behind Moscow, and for the first three hours of
    every day a date one day behind — «перенеси на завтра» said at 00:30
    resolved to today. Same rule as
    :func:`apps.orchestrator.time_preference.local_today`.

    Written with its offset, like the visits listed above it in the same
    block (``_show_my_bookings_ayla``): the list spans every salon of the
    person, each visit on its own salon's clock, and the offsets are what
    lets the model put «сейчас» and a visit on one axis.
    """
    if flow_state is None:
        return None
    if not (is_confirm_text(query_text) or looks_like_flow_selection(query_text)):
        return None
    now_local = timezone.now().astimezone(salon_zone(tenant))
    return {
        "flow": flow_state.get("flow"),
        "bookings": flow_state.get("bookings") or [],
        "now_local": now_local.isoformat(timespec="minutes"),
    }


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
