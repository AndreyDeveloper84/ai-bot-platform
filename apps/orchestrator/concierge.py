"""Global concierge — ayla-ai-core AIConcierge wiring (W5 / DRF-241 / pilot 2026-08-15).

The nationwide (tenant-less) concierge DM now runs on
:class:`ayla_ai_core.AIConcierge` instead of the hand-rolled completion in
:func:`apps.orchestrator.discovery.generate_discovery_reply`:

- **LLM client** — ``RouterLLMClient`` proxies ``chat.completions.create``
  onto ``apps.llm.router`` (tenant-less tier), so PII tokenization, cost
  tracking, retry and provider config stay on the platform runtime (152-ФЗ
  §6). The response is reshaped into the OpenAI duck-type AIConcierge parses.
- **ConversationStore** — ``GlobalConversationStore`` adapts the
  ``*_global_*`` conversation services (sentinel-scoped, ``current_tenant()``
  stays ``None``). The user turn is persisted by the channel handler BEFORE
  the concierge runs (all reply branches share that record), so
  ``save_message(role="user")`` is a no-op marker carrying the
  handler-recorded id for history exclusion; assistant turns persist here.
- **Tool dispatch** — DRF-241 hook. The dispatcher is pure validation +
  argument normalisation (no I/O, matching ai-core's "handlers are
  side-effect-free" contract); the sanctioned marketplace carve-outs
  (:func:`apps.marketplace.discovery.discover_masters` and, since DRF-1304,
  ``discover_salons`` / ``discover_services``) execute in the wrapper's SYNC
  scope after ``asyncio.run`` returns, so no sync-ORM call ever lands inside
  the event loop.
- **Prompt** — :func:`build_concierge_system_prompt` composes the frozen
  ``AYLA_MARKETPLACE_VOICE`` with the current-date grounding block
  (DRF-988), the boundary rules (no-sales, helpful
  restraint, S8 medical boundary — Constitution Art. X/XII, Journey Spec
  Stage 8) and the consent-gated ai-core memory block (W5 task 2).

The booking handoff (``cb:discover:book:{tenant}:{master}`` → per-tenant
BookingSkill → Ayla REST) is unchanged — this module owns only the
discovery dialog turn.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from datetime import date
from types import SimpleNamespace
from typing import Any

from ayla_ai_core import ActionType, AIConcierge, ToolResult
from ayla_ai_core.orchestrator import DEFAULT_MODEL_NAME as _AI_CORE_DEFAULT_MODEL
from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from apps.conversations.services import (
    record_global_message,
    resolve_active_global_conversation,
)
from apps.identity.services.global_tenant import get_global_bot_tenant
from apps.llm.model_tiers import TIER_SMART
from apps.llm.pricing import UnknownModelError, compute_cost
from apps.llm.router import get_router
from apps.orchestrator.clarify_guard import filter_clarification_options
from apps.catalog.rating import public_rating, rating_label
from apps.marketplace.discovery import (
    city_service_samples,
    discover_masters,
    find_masters_by_name,
    parse_query,
    service_coverage,
)
from apps.observability.ai_metrics import record_ai_request
from apps.observability.models import AIRequestMetric
from apps.orchestrator.discovery import (
    _MAX_MASTER_CARDS,
    _MAX_REPLY_CHARS,
    ASK_CLARIFICATION_TOOL_SPEC,
    CATALOG_TOOL_ACTIONS,
    SHOW_MASTERS_TOOL_SPEC,
    SHOW_SALONS_TOOL_SPEC,
    SHOW_SERVICES_TOOL_SPEC,
    DiscoveryReply,
    _discovery_voice_fields,
    _render_ask_clarification,
    _render_master_cards,
    encode_query_ref,
    execute_catalog_tool,
    has_discovery_criteria,
    reground_specialization,
    clarifying_question,
    render_no_criteria_clarification,
    rotation_seed,
    split_master_page,
    render_no_match,
    requested_services,
)
from apps.orchestrator import master_preference
from apps.orchestrator.cards_prose_guard import unverified_service_words
from apps.orchestrator.fast_path import claims_direct_show_masters
from apps.orchestrator.handoff import handoff_to_booking
from apps.orchestrator.knowledge_licence import KnowledgeLicence
from apps.orchestrator.knowledge_reader import licence_for_cards
from apps.orchestrator.llm.templates import (
    get_booking_needs_name,
    get_fallback,
    get_no_answer,
    get_no_answer_retry,
    get_not_parsed,
)
from apps.orchestrator.nutrition_global import (
    NUTRITION_ONLY_TOOL_NAMES,
    NUTRITION_TOOL_ACTIONS,
    NUTRITION_TOOL_SPECS,
    execute_nutrition_tool,
)
from apps.orchestrator.personal_surface import (
    PERSONAL_TOOL_ACTIONS,
    SHOW_MY_RECORDS_TOOL_SPEC,
    execute_personal_tool,
)
from apps.orchestrator.open_question import (
    AnsweredQuestion,
    close_question,
    open_question,
    render_answer_block,
)
from apps.orchestrator.safety.outbound import ACTION_PROMISE_STEMS
from apps.orchestrator.said_memory import (
    CONFIRM_SAID_FACT_TOOL,
    CONFIRM_SAID_FACT_TOOL_SPEC,
    confirm_keyboard,
    confirm_offer,
    execution_stage_turn,
    render_said_block,
    said_facts,
    said_question_id,
)
from apps.orchestrator.search_recap import render_search_recap
from apps.orchestrator.refusal_memo import (
    RefusedQuery,
    recall_refusals,
    remember_refusal,
    render_refusal_block,
)
from apps.persona.voice import (
    CLIENT_ADDRESS_RULE,
    NO_INTERNAL_TERMS_RULE,
    SURFACE_MARKETPLACE,
    assistant_identity,
)
from apps.tenancy.timezones import salon_zone

logger = logging.getLogger(__name__)

# Provider-routing tier slug — reuse the discovery tier so operator
# overrides (SKILL_LLM_PROVIDER["discovery"]) keep working unchanged.
CONCIERGE_SKILL = "discovery"

# Russian weekday names for the date-grounding block (DRF-988) — weekday()
# indexed, locale-independent (``strftime("%A")`` follows the OS locale).
_WEEKDAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

# CandidateContext.tenant_id is mandatory non-empty in ai-core (v0.7.0).
# The concierge is tenant-less by design; this sentinel is a log/scope
# label only — no tenant-scoped read is ever made from it.
GLOBAL_TENANT_ID = "ayla-global"


@dataclass(frozen=True)
class ConciergeContext:
    """Minimal ``CandidateContext`` for the concierge.

    No candidates are pre-injected: master discovery happens on demand via
    the ``show_masters`` tool. The shape satisfies ai-core's structural
    Protocol (candidates / candidate_ids / summary_text / tenant_id).
    """

    candidates: list[Any]
    candidate_ids: frozenset
    summary_text: str
    tenant_id: str


def _to_openai_shape(result: Any) -> Any:
    """Reshape an ``apps.llm.protocol.CompletionResult`` into the OpenAI
    duck-type ``AIConcierge._parse_completion`` reads (choices[0].message
    with content + tool_calls[].function.{name,arguments}, usage tokens).
    """
    tool_calls = [
        SimpleNamespace(
            id=tc.id or "",
            type="function",
            function=SimpleNamespace(name=tc.name, arguments=json.dumps(tc.arguments or {})),
        )
        for tc in (result.tool_calls or [])
    ]
    message = SimpleNamespace(
        content=result.text or "",
        tool_calls=tool_calls or None,
    )
    usage = SimpleNamespace(
        prompt_tokens=result.prompt_tokens or 0,
        completion_tokens=result.completion_tokens or 0,
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=result.finish_reason or "")],
        usage=usage,
    )


# -- DRF-1286 - "promised and never called the tool" -------------------
#
# The concierge advertises exactly two tools (show_masters,
# ask_clarification) and its prompt pushes warm conversational prose. That
# combination produces a specific silent failure: the model writes
# "сейчас подберу вам мастеров" / "секундочку" and emits NO tool_call. The
# turn looks successful - text was produced, tokens were billed, latency
# was normal - but nothing happened, and the client waits for an action
# that will never come.
#
# This is the failure the DRF-1102 audit named as the reason for the
# regex short-circuit (:func:`generate_direct_show_masters_reply`: the
# model "would loop re-asking instead of ever calling it"). The bypass
# hides the symptom; this detector plus one forced-tool pass removes the
# cause.
#
# Detection is stem-based on the reply text, ported from the legacy bot
# (``legacy_maxbot/ai_concierge.py:163-196``), because Russian verbs
# inflect and no LLM-side signal distinguishes the case: ``finish_reason``
# is a plain "stop", the text is well-formed, and ``tool_calls`` is simply
# absent. The only evidence is the promise itself.
#
# NOTE on evidence: this stem list is inherited, NOT measured — there is
# no recorded concierge transcript in this repo to tune it against (the
# `replay` recorder writes ReplayTrace rows only on the live path, and the
# DRF-1102 audit these comments cite is not a committed document). Treat
# the list as a first cut and re-tune it from the
# `orchestrator.concierge.promise_without_tool` WARN + the
# `fallback_triggered` metric rows once the pilot has produced some.
#
# Deliberately NARROWER than the legacy list. Legacy matched bare stems
# ("подбер", "посмотр", "рассмотр"), which also fire on imperatives
# aimed at the CLIENT ("подберите удобное время", "посмотрите
# профиль") - and a false positive is not free: it forces a tool
# call onto a turn the model answered correctly in words. We therefore
# match first-person commitments and the wait-markers, both of which only
# make sense when the assistant is about to act itself.
# DRF-1827 — единый словарь обещаний живёт в исходящем стороже
# (``safety.outbound.ACTION_PROMISE_STEMS``): им же судится черновик на
# выходе, и два списка разошлись бы за один тикет. Здесь — тот же объект.
_PROMISE_STEMS: tuple[str, ...] = ACTION_PROMISE_STEMS


def _looks_like_promise_without_tool(content: str | None) -> bool:
    """True when assistant prose promises an action it never triggered.

    Substring match on lowercased text - stems, not whole words, so
    "подберу"/"подберём" and "секундочку"/"секундочка" all hit
    without a morphology dependency. Called ONLY when ``tool_calls`` is
    empty, so a reply that both promises AND calls the tool never reaches
    it.
    """
    if not content:
        return False
    text = content.lower()
    return any(stem in text for stem in _PROMISE_STEMS)


@dataclass(frozen=True)
class ForcedToolRetry:
    """Usage of the EXTRA, discarded LLM call in a forced retry (DRF-1286).

    A forced retry always makes two calls and uses one of them. Whichever
    answer loses, its tokens were still billed — so they get their own
    ``AIRequestMetric`` row instead of being folded into the winner's,
    which would make the feature read as free.

    Which call is the discarded one depends on the outcome, so this
    deliberately does NOT hard-code "the first attempt":

    * the forced pass produced a tool call → we use it, the promise
      attempt is discarded;
    * the forced pass produced no tool call (provider ignored the
      constraint) → we keep the promise attempt, the forced pass is the
      discarded one.
    """

    prompt_tokens: int
    completion_tokens: int
    latency_ms: int


class _RouterCompletions:
    """``chat.completions`` facade routed through ``apps.llm.router``.

    ``get_provider`` is sync and emits an audit row (sync ORM), so it is
    wrapped in ``sync_to_async`` — same pattern as
    ``apps.orchestrator.intent_router._classify_production_path``.
    """

    #: DRF-1443 — the tier this client asks for when the caller did not
    #: choose a model itself. The concierge is the customer-facing reply
    #: path, same as every skill that reads
    #: ``provider.default_completion_model``, so it belongs on the same
    #: tier as those.
    default_tier = TIER_SMART

    def __init__(self, *, skill: str) -> None:
        self._skill = skill
        # Telemetry of the most recent complete() call (DRF-1211). The
        # router's CompletionResult carries the RESOLVED provider/model;
        # the ai-core DTO does not surface them truthfully (dto.model is
        # ai-core's configured default, dto.provider the passthrough
        # adapter's constant) — so the metric reader picks them up here.
        self.last_provider = ""
        self.last_model = ""
        # DRF-2147 — the vendor the router asked first and hopped away
        # from, when ``last_provider`` is the fallback. Empty otherwise.
        self.last_fallback_from = ""
        # DRF-1286 - promise-without-tool retry. Armed per pass by
        # `generate_concierge_reply`: forcing a tool call is only correct
        # while a tool call is still a legitimate outcome. On the
        # DRF-1266 follow-up pass the prompt explicitly says "инструмент
        # повторно не вызывай", so arming there would fight it.
        self.force_tool_retry_armed = False
        self._forced_retry: ForcedToolRetry | None = None

    def take_forced_retry(self) -> "ForcedToolRetry | None":
        """Pop the last pass's forced-retry telemetry (read-and-clear).

        Read-and-clear so a retry on pass 1 can never be re-counted
        against pass 2's metric row.
        """
        info, self._forced_retry = self._forced_retry, None
        return info

    def _model_for(self, model: str) -> str:
        """What to actually ask the provider for.

        ``AIConcierge`` always passes a ``model_name``. When the consumer
        did not configure one — and this repo never has — that value is
        ``ayla_ai_core.orchestrator.DEFAULT_MODEL_NAME``: an OpenAI id
        baked into a library with no idea which vendor this platform
        routed to. It carries no decision, so substituting our own tier
        is not overriding a caller; it is supplying the choice nobody
        made.

        That id reaching the vendor unexamined is the DRF-1443 outage:
        with ``LLM_PROVIDER=anthropic`` every concierge turn posted
        ``gpt-4o-mini`` to ``api.anthropic.com`` and came back
        ``404 not_found_error``. The provider-level resolver in
        ``apps.llm.model_tiers`` would also catch it — this method is
        what makes the tier a STATED choice of this module rather than
        an inference drawn from somebody else's constant.

        A model the caller genuinely chose (``intent_resolution`` sets
        ``INTENT_RESOLUTION_MODEL``) is forwarded untouched, so a wrong
        one still fails at the vendor instead of being quietly repaired.
        """
        if not model or model == _AI_CORE_DEFAULT_MODEL:
            return self.default_tier
        return model

    async def create(
        self,
        *,
        model: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        **_: Any,
    ) -> Any:
        def _resolve() -> Any:
            return get_router().get_provider(None, skill=self._skill, op="complete")

        provider = await sync_to_async(_resolve, thread_sensitive=False)()
        started = time.monotonic()
        result = await provider.complete(messages, model=self._model_for(model), tools=tools)

        # DRF-1286 - one forced-tool pass, never a loop. The retry calls
        # `provider.complete` DIRECTLY rather than re-entering `create`,
        # so a second promise-without-tool answer structurally cannot
        # trigger a third call: a model that ignored `tool_choice` twice
        # will ignore it again, and the tokens would triple.
        if (
            self.force_tool_retry_armed
            and tools
            and not result.tool_calls
            and _looks_like_promise_without_tool(result.text)
        ):
            first_latency_ms = int((time.monotonic() - started) * 1000)
            logger.warning(
                "orchestrator.concierge.promise_without_tool provider=%s "
                "model=%s content=%r — retrying with tool_choice=required",
                result.provider,
                result.model,
                (result.text or "")[:120],
            )
            retry_started = time.monotonic()
            try:
                forced = await provider.complete(
                    messages,
                    model=self._model_for(model),
                    tools=tools,
                    tool_choice="required",
                )
            except Exception as exc:  # noqa: BLE001 — keep the first answer
                # The retry is an optimisation, not the turn. A failure
                # here must not cost the client the reply we already have.
                # No metric row either: nothing was billed.
                logger.warning("orchestrator.concierge.forced_tool_retry_failed err=%s", exc)
            else:
                retry_latency_ms = int((time.monotonic() - retry_started) * 1000)
                if forced.tool_calls:
                    discarded, discarded_latency_ms = result, first_latency_ms
                    result = forced
                else:
                    # Provider honoured the call but not the constraint (or
                    # has no forced mode at all). Keeping the first answer
                    # is strictly better than shipping a second tool-less
                    # reply — the FORCED pass is what gets discarded here,
                    # and it is its tokens that must be accounted for.
                    logger.warning(
                        "orchestrator.concierge.forced_tool_retry_no_tool_call "
                        "provider=%s model=%s — provider ignored "
                        "tool_choice=required",
                        forced.provider,
                        forced.model,
                    )
                    discarded, discarded_latency_ms = forced, retry_latency_ms
                self._forced_retry = ForcedToolRetry(
                    prompt_tokens=discarded.prompt_tokens or 0,
                    completion_tokens=discarded.completion_tokens or 0,
                    latency_ms=discarded_latency_ms,
                )

        self.last_provider = result.provider or ""
        self.last_model = result.model or ""
        self.last_fallback_from = getattr(result, "fallback_from", "") or ""
        return _to_openai_shape(result)


class RouterLLMClient:
    """AsyncOpenAI-shaped client over the platform LLM router (tenant-less)."""

    def __init__(self, *, skill: str) -> None:
        self.chat = SimpleNamespace(completions=_RouterCompletions(skill=skill))

    @property
    def last_provider(self) -> str:
        """Provider slug of the most recent completion (DRF-1211 telemetry)."""
        return self.chat.completions.last_provider

    @property
    def last_model(self) -> str:
        """Vendor-resolved model id of the most recent completion."""
        return self.chat.completions.last_model

    @property
    def last_fallback_from(self) -> str:
        """Provider the router hopped away from on the most recent completion (DRF-2147)."""
        return self.chat.completions.last_fallback_from

    def arm_forced_tool_retry(self, armed: bool) -> None:
        """Enable/disable the DRF-1286 promise-without-tool retry.

        Per-pass, not per-client: see
        :meth:`_RouterCompletions.create` for why forcing a tool call is
        only correct while a tool call is still a legitimate outcome.
        """
        self.chat.completions.force_tool_retry_armed = armed

    def take_forced_retry(self) -> "ForcedToolRetry | None":
        """Pop telemetry of a forced retry made during the last pass."""
        return self.chat.completions.take_forced_retry()


class GlobalConversationStore:
    """``ayla_ai_core.ConversationStore`` over the ``*_global_*`` services.

    ``record_global_message`` carries no ``action_data`` / ``tool_call`` /
    ``tool_call_id`` kwargs (unlike its per-tenant sibling): those payloads
    are transient render data for the channel adapter, so the adapter
    accepts and drops them — persisted fields match today's global path
    exactly (content, action_type, token telemetry).
    """

    def __init__(self, *, user_message_id: Any = None) -> None:
        self._user_message_id = user_message_id
        # DRF-1354 — telemetry of the passes, accumulated for the ONE row
        # :func:`generate_concierge_reply` writes at the end of the turn.
        # Summed, not overwritten: a multi-pass turn really did spend all of
        # those tokens, and the row used to carry only the last pass's.
        self.tokens_in = 0
        self.tokens_out = 0
        self.latency_ms = 0
        #: The last non-empty ``action_type`` any pass selected — the tool
        #: this turn used, kept so the row stays as queryable as before.
        self.action_type = ""

    def resolve_active_conversation(self, bot_user: Any) -> Any:
        return resolve_active_global_conversation(bot_user)

    def save_message(
        self,
        conversation: Any,
        *,
        role: str,
        content: str,
        action_type: str = "",
        action_data: dict | None = None,
        tool_call: dict | None = None,
        tool_call_id: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        latency_ms: int | None = None,
    ) -> Any:
        """Record NOTHING; accumulate telemetry and return a marker.

        DRF-1354 — one concierge turn now writes exactly one assistant row,
        and :func:`generate_concierge_reply` writes it, because only that
        function knows what was actually sent.

        This method used to write one row per ai-core pass (its orchestrator
        saves an assistant message after every completion). That produced the
        pilot trace of 24.08 verbatim:

        * a pass that SELECTS a tool carries no text, so it wrote a **blank**
          row — four of them stand in that trace, one before each answer, and
          they were also read back by :meth:`load_recent_history`, which takes
          the last N ROWS, so half of a ten-row window went to rows ai-core
          then drops from the prompt anyway;
        * a pass that produced prose AND a tool call wrote that prose — even
          when the branch went on to answer deterministically and the sentence
          was never sent;
        * and every deterministic answer (cards, catalog, nutrition, the
          DRF-1354 handoff) was text no pass ever produced, so no row held it.

        The result was a transcript that did not say what the bot said, and
        the transcript is the LLM history of the next turn.

        Nothing is lost by not writing here. Per-CALL cost and latency live in
        ``AIRequestMetric`` (DRF-1211, one row per LLM call); the tool
        selection is in the ``orchestrator.concierge.*`` log line; and the
        totals ride onto the single row through the counters above.

        The user role is unchanged: persisted upstream by the channel handler,
        so the marker carries the handler's id for history exclusion.
        """
        if role == "user":
            return SimpleNamespace(id=self._user_message_id)
        self.tokens_in += tokens_in or 0
        self.tokens_out += tokens_out or 0
        self.latency_ms += latency_ms or 0
        if action_type:
            self.action_type = action_type
        return SimpleNamespace(id=None)

    def load_recent_history(
        self,
        conversation: Any,
        *,
        exclude_id: Any | None = None,
        limit: int = 10,
    ) -> list[Any]:
        from apps.consent.services import model_history_cutoff
        from apps.conversations.models import Message

        qs = Message.all_tenants.filter(conversation=conversation).order_by("-created_at")
        if exclude_id is not None:
            qs = qs.exclude(id=exclude_id)

        # DRF-2700 — согласие проверяется в точке ЧТЕНИЯ. Реплики, сказанные до
        # последнего отзыва согласия, модели не отдаются, даже если строки ещё
        # целы: обезличивание — отдельный шаг каскада, он может упасть (Redis
        # переписки недоступен) при уже снятом согласии. Замер на c38b54b8:
        # в этом окне прежняя реплика уходила модели на следующих ходах.
        #
        # Отказ чтения отсечки закрывает историю целиком, а не открывает её:
        # ход без истории — неудобство, ход с отозванными словами — нарушение.
        #
        # С решения владельца 07.10 (п.23) отсечка одна на все три случая:
        # отзыв ``personal_data``, отзыв согласия на предположения, поштучное
        # «забудь X» (``consent.services.model_history_cutoff``).
        try:
            cutoff = model_history_cutoff(conversation.bot_user)
        except Exception:  # noqa: BLE001 — fail closed: no cutoff, no history
            logger.exception(
                "orchestrator.concierge.history_consent_cutoff_failed conversation=%s "
                "— history withheld",
                getattr(conversation, "id", None),
            )
            return []
        if cutoff is not None:
            # В сам момент отзыва реплика уже не говорится — граница строгая.
            qs = qs.filter(created_at__gt=cutoff)

        # Last N (DESC) reversed → chronological, per the Protocol contract.
        return list(reversed(qs[:limit]))


# ── DRF-1354: the tool that STARTS a booking ───────────────────────────
#
# Live pilot, 24.08 07:52–07:53. The owner wrote «запиши к Архипкину Денису на
# завтра» — intent, person and day in one sentence — and got a list of three
# masters ending «Если хочешь записаться к Архипкину Денису на завтра, дай
# знать!». He answered «даю знать», verbatim, and got the same sentence back.
# Four turns, zero bookings.
#
# Nothing in that trace malfunctioned. The concierge's roster was
# show_masters / show_salons / show_services / ask_clarification plus the
# nutrition skills: every one of them SHOWS something. Booking was reachable
# only by tapping ``cb:discover:book:…`` on a master card — so a model asked to
# «предложи записаться» could only ever describe the act. The bot was not
# refusing to book; it had no verb for it.
#
# ``start_booking`` is that verb. It resolves the NAMED master through the
# marketplace carve-out (``find_masters_by_name`` — the catalog rules on who
# exists, never the model) and hands the turn to the SAME entrypoint the card
# button uses (``apps.orchestrator.handoff.handoff_to_booking``). Nothing about
# booking is reimplemented here, and the tap path is untouched: this adds a
# second door into one room.
#
# The description is written against the observed failure, not against the
# happy path — «дай знать» and a bare «запиши» after a name has been said are
# named in it, because those are the turns that died.
START_BOOKING_TOOL_SPEC: dict[str, Any] = {
    "name": "start_booking",
    "description": (
        "Начать запись к КОНКРЕТНОМУ мастеру, которого назвал клиент: "
        "платформа найдёт мастера и покажет его свободные даты. Вызывай, как "
        "только в разговоре прозвучало имя мастера и желание записаться — "
        "«запиши к Архипкину Денису на завтра», «давай к Денису», а также "
        "«запиши», «давай», «даю знать», «да» ПОСЛЕ того как имя уже "
        "прозвучало (в том числе если его назвал ты сам). Имя бери из всей "
        "истории разговора, а не только из последней фразы. Никогда не "
        "отвечай на такой запрос словами «дай знать» и не показывай список "
        "мастеров заново — запись начинает этот инструмент, а не текст."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "master": {
                "type": "string",
                "description": (
                    "Имя мастера так, как оно прозвучало в разговоре — "
                    "«Архипкин Денис», «Денис», «Татьяна Паламарчук». Только "
                    "имя: без «запиши к», без города и без услуги."
                ),
            },
            "service": {
                "type": "string",
                "description": (
                    "Услуга, если она известна из разговора («массаж», "
                    "«маникюр»). Оставь пустым, если клиент её не называл — "
                    "платформа спросит сама, вариантами."
                ),
            },
            "city": {
                "type": "string",
                "description": "Город, если он известен (необязательно).",
            },
        },
        "required": ["master"],
    },
}

#: action_type of the booking-start tool — the concierge executes it in the
#: wrapper's SYNC scope, same carve-out shape as the catalog tools.
START_BOOKING_ACTION = START_BOOKING_TOOL_SPEC["name"]


#: Every tool the concierge is armed with, in declaration order (DRF-1328).
#:
#: Lifted out of :func:`generate_concierge_reply` so the roster has ONE name
#: that other code can point at. Two things read it:
#:
#: * the concierge itself, as ``tool_definitions`` — unchanged behaviour;
#: * ``apps/orchestrator/tests/test_fast_path_claim.py``, which fails when a
#:   tool listed here has no entry in
#:   ``apps.orchestrator.fast_path.FAST_PATH_TOOL_CLAIMS``. That guard is why
#:   this is a module constant and not an inline literal: an inline list can
#:   grow without anything noticing, and it did — twice in two days
#:   (DRF-1312, DRF-1328).
#:
#: Nutrition specs stay LAST and in their own order: that order is
#: load-bearing (``apps.orchestrator.nutrition_global`` — screening is read
#: first by the model).
#: DRF-2885 — свободная просьба составить план (решение владельца 08.10:
#: «не требовать точной кодовой фразы»). Модель только выбирает инструмент;
#: план собирает каталог, изменить или сохранить его ответ модели не может.
#: Предлагается модели лишь при включённом ``PLAN_ENGINE_ENABLED``.
COMPOSE_PLAN_TOOL = "compose_plan"
COMPOSE_PLAN_TOOL_SPEC: dict[str, Any] = {
    "name": COMPOSE_PLAN_TOOL,
    "description": (
        "Пользователь просит составить для него план, программу или набор "
        "шагов к своей цели («помоги составить план», «хочу программу на "
        "месяц», «с чего мне начать»). Запускает сборку плана по его "
        "действующей цели. Не для вопроса о конкретной услуге или записи и "
        "не для просьбы показать уже сохранённый план."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}

#: DRF-2885 — «убрать шаг» в обсуждении плана. Модель называет номер шага
#: из показанного ей списка; убирает и пересобирает каталог, сохраняет
#: нажатие человека. Предлагается только пока обсуждают ПРЕДЛОЖЕНИЕ плана.
PLAN_REMOVE_STEP_TOOL = "plan_remove_step"
PLAN_REMOVE_STEP_TOOL_SPEC: dict[str, Any] = {
    "name": PLAN_REMOVE_STEP_TOOL,
    "description": (
        "Клиент в обсуждении плана просит убрать один шаг из предложенного "
        "плана («убери прогулку», «второй шаг не нужен»). Передай номер шага "
        "из списка шагов плана. Платформа пересоберёт план и покажет новый "
        "вариант. Не для добавления или замены шага."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "step": {
                "type": "integer",
                "description": "Номер шага в списке шагов плана, начиная с 1.",
            },
        },
        "required": ["step"],
    },
}

CONCIERGE_TOOL_SPECS: list[dict[str, Any]] = [
    SHOW_MASTERS_TOOL_SPEC,
    START_BOOKING_TOOL_SPEC,
    SHOW_SALONS_TOOL_SPEC,
    SHOW_SERVICES_TOOL_SPEC,
    ASK_CLARIFICATION_TOOL_SPEC,
    CONFIRM_SAID_FACT_TOOL_SPEC,
    *NUTRITION_TOOL_SPECS,
    SHOW_MY_RECORDS_TOOL_SPEC,
    COMPOSE_PLAN_TOOL_SPEC,
    PLAN_REMOVE_STEP_TOOL_SPEC,
]


def _has_said_facts(conversation: Any) -> bool:
    """Есть ли у человека сказанные факты, которые можно подтвердить (DRF-1878)."""

    bot_user = getattr(conversation, "bot_user", None) if conversation is not None else None
    if bot_user is None:
        return False
    try:
        return bool(said_facts(bot_user))
    except Exception:  # noqa: BLE001 — без чтения фактов инструмент не предлагается
        return False


def _plan_discussion_block(conversation: Any) -> str:
    """Абзац о плане, который сейчас обсуждают (DRF-2885); пусто — не обсуждают."""
    if conversation is None:
        return ""
    try:
        from apps.orchestrator.plan_engine_card import render_plan_discussion_block

        return render_plan_discussion_block(conversation)
    except Exception:  # noqa: BLE001 — без чтения состояния блока нет, ход не падает
        logger.warning("orchestrator.concierge.plan_discussion_block_failed", exc_info=True)
        return ""


def _plan_step_removable(conversation: Any) -> bool:
    """Идёт ли обсуждение предложения плана, где шаг можно убрать (DRF-2885)."""
    if conversation is None:
        return False
    try:
        from apps.orchestrator.plan_engine_card import discussion_allows_removal

        return discussion_allows_removal(conversation)
    except Exception:  # noqa: BLE001 — без чтения состояния инструмент не предлагается
        return False


def _tools_offered(message_text: str, conversation: Any) -> list[dict[str, Any]]:
    """Инструменты этого хода — без тех, которые исполнитель отвергнет.

    DRF-1779. ``execute_nutrition_tool`` судит ``health_screening`` по словам
    человека и памятке DRF-1542 ДЕТЕРМИНИРОВАННО — но после вызова модели.
    На живом ходу 12.09 модель четыре раза подряд выбирала этот инструмент,
    исполнитель четыре раза отказывал, и в чат уходила проза рядом с
    несработавшим вызовом («Не разобрала», «Сейчас проверю»). Тот же суд,
    выполненный ДО вызова модели, просто не даёт ей такого выбора.

    Красный флаг проходит всегда (§35 п.5 — ``HealthScreeningSkill.matches``
    возвращает True до чтения памятки); здесь тот же порядок, тем же
    классификатором. Остальные инструменты не трогаются: их парсеры судят
    грамматику, а не память разговора, и заранее их вердикт не известен.

    DRF-1878 — второй такой инструмент: ``confirm_said_fact`` без сказанных
    фактов исполнитель отвергнет наверняка (подтверждать нечего), поэтому без
    них он не предлагается.
    """

    from apps.skills.health_screening.classifier import PainSignal, classify
    from apps.skills.health_screening.memo import screening_asked_recently

    signal = classify(message_text)
    offer_screening = signal in (PainSignal.RED_FLAG, PainSignal.CLARIFY) or (
        signal != PainSignal.NONE and not screening_asked_recently(conversation)
    )
    withheld: set[str] = set()
    if not offer_screening:
        withheld.add("health_screening")
    # DRF-1994 (решение U) / DRF-1295 — при выключенном контуре питания
    # модели не предлагаются ТРИ инструмента еды/воды/анкеты. Не четыре:
    # ``health_screening`` остаётся по решению владельца о coarse guard —
    # см. ``NUTRITION_ONLY_TOOL_NAMES``. Это второй слой поверх ворот в
    # ``execute_nutrition_tool``: не предложить дешевле, чем отказать.
    if not _nutrition_enabled():
        withheld.update(NUTRITION_ONLY_TOOL_NAMES)
    # DRF-1923, H7-B: подтверждение сказанного города и времени — только в ходе
    # выбора исполнителя (C05), не в DISCOVERY.
    if not (_has_said_facts(conversation) and execution_stage_turn(message_text, conversation)):
        withheld.add(CONFIRM_SAID_FACT_TOOL)
    # DRF-2885 — пока План этому человеку не открыт (механизм выключен или
    # аккаунт не назван в списке приёмки), инструмента у модели нет: подсказка
    # живого консьержа остаётся прежней. Человек берётся из разговора; нет
    # разговора — закрыто.
    from apps.orchestrator.plan_engine_card import plan_open_in as _plan_open_in

    if not _plan_open_in(conversation):
        withheld.add(COMPOSE_PLAN_TOOL)
    # DRF-2885 — убрать шаг можно только в открытом обсуждении предложения:
    # вне его исполнитель откажет наверняка.
    if not _plan_step_removable(conversation):
        withheld.add(PLAN_REMOVE_STEP_TOOL)
    if not withheld:
        return list(CONCIERGE_TOOL_SPECS)
    return [spec for spec in CONCIERGE_TOOL_SPECS if spec["name"] not in withheld]


# Cap on a tool argument written to the turn log. Both values are bounded by
# the model's own output, not by anything upstream, and a log line is not the
# place to find that out.
_MAX_LOGGED_ARG_CHARS = 64

_KNOWN_TOOLS = frozenset(
    {
        SHOW_MASTERS_TOOL_SPEC["name"],
        START_BOOKING_TOOL_SPEC["name"],
        ASK_CLARIFICATION_TOOL_SPEC["name"],
        CONFIRM_SAID_FACT_TOOL,
        COMPOSE_PLAN_TOOL,
        PLAN_REMOVE_STEP_TOOL,
    }
    | NUTRITION_TOOL_ACTIONS
    | CATALOG_TOOL_ACTIONS
    | PERSONAL_TOOL_ACTIONS
)


def _record_concierge_metric(
    *,
    bot_user: Any,
    conversation: Any,
    trace_id: str | None,
    message_text: str,
    pass_index: int | None,
    outcome: str,
    latency_total_ms: int,
    dto: Any = None,
    llm_client: "RouterLLMClient | None" = None,
    skill_selected: str = "concierge",
    fallback_triggered: bool = False,
) -> None:
    """DRF-1211 — emit one ``AIRequestMetric`` row per concierge LLM pass.

    The live global-pilot path (``generate_concierge_reply``) never wrote
    ``AIRequestMetric`` at all — the only writers were the dead tenant
    pipeline and the shadow turn. Multi-pass (DRF-1266) doubles-triples
    model calls per turn; without this row its cost would surface in the
    invoice, not in data. ``llm_pass_index`` separates the first call from
    follow-up passes so the cost of multi-pass is distinguishable from
    general traffic growth.

    DRF-1286 keeps that meaning intact rather than redefining it: the
    field counts LLM CALLS within the turn (its documented contract), and
    a forced-tool retry is one more such call, so it takes the next index
    and pushes any later multi-pass call along. What tells the two apart
    is ``fallback_triggered=True``, set on the DISCARDED
    promise-without-tool attempt. Among ``skill_selected='concierge'``
    rows that flag has exactly one meaning — the model promised an action
    and never called the tool. (DRF-1283's deterministic branch also sets
    it, but under ``skill_selected='concierge_direct'`` with a NULL
    ``llm_pass_index``, so the two never mix in one filter.) So::

        -- how often the model promises and never calls the tool
        WHERE skill_selected='concierge' AND fallback_triggered

        -- what those turns cost (discarded attempt + its forced retry)
        ... plus the row at llm_pass_index+1 of the same request_id

    «дорого» and «часто ошибается» read off separate columns.

    The metric row parks under the ``global_bot`` sentinel tenant — the
    same tenant that owns the global BotUser / Conversation rows — at
    ``current_tenant()=None``, exactly like the ``*_global_*`` services.

    DRF-1283 widens this past LLM passes. The deterministic show-masters
    branch (:func:`generate_direct_show_masters_reply`) answers the single
    most common booking turn WITHOUT calling a model, and wrote nothing here
    — so the busiest path in the funnel was missing from the very table the
    pilot thresholds are computed from. That is not a cost under-count (the
    turn genuinely cost nothing); it is a DENOMINATOR under-count, and it
    biases every per-request threshold — Cost per Request, Latency p95,
    Fallback Rate — by silently dropping the cheapest, fastest turns out of
    the sample. «What share of turns needs the model at all» was not
    answerable at all.

    Such a row carries ``llm_pass_index=None`` and leaves every LLM column at
    its no-call value — NULL tokens / NULL cost / empty provider, NOT zeros.
    The schema already defines that shape («NULL when no LLM call (cached /
    non-LLM skill path)» — see the model's help_text), so a non-LLM row is
    something the table was built to hold rather than something bolted on.
    Zeros would have been the wrong encoding: they would drag AVG(cost) and
    AVG(tokens) toward zero, replacing an under-count with a distortion.
    ``skill_selected`` separates the two writers so either can be isolated.

    Exactly one row is written per turn per path: the deterministic branch
    records only when it ANSWERS the turn. When it finds nobody it hands the
    turn to the concierge (DRF-1283) and stays silent, so the model's own
    rows are not double-counted against the same inbound message.

    Best-effort, mirroring ``pipeline._emit_ai_metric``: observability
    must never crash the turn — failures log WARN with trace_id.
    """
    try:
        try:
            request_uuid = uuid.UUID(str(trace_id))
        except (ValueError, TypeError, AttributeError):
            # Same deterministic fallback as pipeline._emit_ai_metric: keeps
            # log grep (raw trace_id string) and the metric row correlated
            # even for non-UUID trace ids.
            request_uuid = uuid.uuid5(
                uuid.NAMESPACE_DNS, str(trace_id) if trace_id else "concierge-no-trace"
            )

        llm_provider = ""
        llm_model = ""
        llm_fallback_from = ""
        tokens_in: int | None = None
        tokens_out: int | None = None
        latency_llm_ms: int | None = None
        cost_usd = None
        if dto is not None:
            tokens_in = dto.tokens_in or None
            tokens_out = dto.tokens_out or None
            # Explicit None check — a sub-millisecond call legitimately
            # measures 0, and 0 must not become NULL («no LLM call»).
            latency_llm_ms = dto.latency_ms if dto.latency_ms is not None else None
        if llm_client is not None:
            llm_provider = llm_client.last_provider
            llm_model = llm_client.last_model
            llm_fallback_from = llm_client.last_fallback_from
        if llm_model and tokens_in is not None:
            try:
                cost_usd = compute_cost(
                    llm_model, input_tokens=tokens_in, output_tokens=tokens_out or 0
                )
            except UnknownModelError:
                # Unpriced model — tokens + latency still recorded, cost NULL.
                cost_usd = None

        record_ai_request(
            tenant=get_global_bot_tenant(),
            bot_user=bot_user,
            conversation=conversation,
            request_id=request_uuid,
            message_text_length=len(message_text),
            skill_selected=skill_selected,
            fallback_triggered=fallback_triggered,
            latency_total_ms=latency_total_ms,
            latency_llm_ms=latency_llm_ms,
            llm_provider=llm_provider,
            llm_fallback_from=llm_fallback_from,
            llm_model=llm_model,
            llm_tokens_input=tokens_in,
            llm_tokens_output=tokens_out,
            llm_cost_usd=cost_usd,
            llm_pass_index=pass_index,
            outcome=outcome,
        )
    except Exception as emit_exc:  # noqa: BLE001 — observability never crashes the turn
        logger.warning(
            "orchestrator.concierge.ai_metric_emit_failed trace=%s outcome=%s err=%s",
            trace_id,
            outcome,
            emit_exc,
        )


def _dispatch_tool(tool_call: Any, context: Any) -> ToolResult:
    """DRF-241 dispatcher — pure validation + argument normalisation.

    No I/O: the marketplace carve-out executes in the wrapper's sync scope
    (see module docstring). Unknown tools and malformed arguments degrade
    to ``ask_clarification`` (question-less — ``generate_concierge_reply``
    treats that as an internal failure and falls back to the safe line, same
    as before this tool existed) so the concierge rephrases instead of
    crashing. A genuine ``ask_clarification`` call (DRF-1102) carries the
    model's own question + options through, distinct from that degrade path.
    """
    name = getattr(tool_call.function, "name", "")
    if name not in _KNOWN_TOOLS:
        return ToolResult(
            action_type=ActionType.ASK_CLARIFICATION,
            action_data={"reason": f"unknown_tool:{name}"},
        )
    raw = getattr(tool_call.function, "arguments", "") or "{}"
    try:
        args = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return ToolResult(
            action_type=ActionType.ASK_CLARIFICATION,
            action_data={"reason": "malformed_arguments"},
        )
    if not isinstance(args, dict):
        args = {}
    if name == ASK_CLARIFICATION_TOOL_SPEC["name"]:
        return ToolResult(
            action_type=ActionType.ASK_CLARIFICATION,
            action_data={
                "question": args.get("question", ""),
                "options": args.get("options") or [],
                # DRF-1362 — how the user is meant to answer. Carried raw and
                # unvalidated on purpose: this dispatcher does pure argument
                # normalisation, and deciding what an unrecognised mode string
                # means is the renderer's job (``normalize_clarification_mode``,
                # which never lets one escape the enum). Absent when the model
                # does not fill it, which is the pre-DRF-1362 shape exactly.
                "mode": args.get("mode"),
            },
        )
    if name in NUTRITION_TOOL_ACTIONS:
        # DRF-1268 — selection only. The skill executes in the wrapper's
        # sync scope after asyncio.run returns (same shape as show_masters).
        return ToolResult(action_type=name, action_data={"arguments": args})
    if name in CATALOG_TOOL_ACTIONS:
        # DRF-1304 — same selection-only shape: the marketplace read and the
        # deterministic render run in the wrapper's sync scope.
        return ToolResult(action_type=name, action_data={"arguments": args})
    if name in PERSONAL_TOOL_ACTIONS:
        # DRF-1302/1305 — selection only again: the Ayla GETs and the memory
        # read are I/O and belong in the wrapper's sync scope, not in a
        # dispatcher the ai-core contract requires to be side-effect-free.
        return ToolResult(action_type=name, action_data={"arguments": args})
    if name == CONFIRM_SAID_FACT_TOOL:
        # DRF-1878 — selection only: reading the fact and rendering the
        # question are I/O and run in the wrapper's sync scope.
        return ToolResult(action_type=name, action_data={"arguments": args})
    if name in (COMPOSE_PLAN_TOOL, PLAN_REMOVE_STEP_TOOL):
        # DRF-2885 — selection only: сборка плана — вызов каталога, он идёт
        # в синхронной части обёртки.
        return ToolResult(action_type=name, action_data={"arguments": args})
    if name == START_BOOKING_ACTION:
        # DRF-1354 — selection only, like every carve-out above. The name
        # resolution and the handoff dispatch are I/O and run after
        # ``asyncio.run`` returns (see :func:`_execute_start_booking`).
        return ToolResult(action_type=name, action_data={"arguments": args})
    return ToolResult(
        action_type=ActionType.SHOW_MASTERS,
        action_data={"arguments": args},
    )


def _tool_acted(tool_trace: Any) -> bool:
    """Сработал ли на этом ходу хоть один инструмент (DRF-1827).

    Запись трассы без ``result`` — инструмент выполнен (карточки, запись,
    уточнение); ``result=declined_*`` — исполнитель отказал, и ответом ушла
    проза рядом с вызовом. Пустая трасса — модель отвечала только словами.
    """

    for entry in tool_trace or ():
        if not isinstance(entry, dict):
            continue
        if not str(entry.get("result") or "").startswith("declined"):
            return True
    return False


def _tool_trace_entry(dto: Any) -> dict[str, Any]:
    """One element of the DRF-1385 tool trace: the tool's name + arguments.

    The concierge already CLASSIFIES the intent by picking a tool; the trace
    carries that choice out of the turn so the post-reply resolver
    (``apps.orchestrator.intent_resolution``) can record it deterministically
    instead of paying a second model call to re-derive it.

    ``ask_clarification`` keeps its payload (question/options/mode) directly
    in ``action_data``; every other tool nests it under ``"arguments"`` —
    the shapes :func:`_dispatch_tool` returns. The internal dispatcher
    degrade (unknown tool / malformed arguments — ``action_data`` holds only
    ``"reason"``) is traced as-is: it is NOT the model's choice, and the
    resolver's mapping table honestly has no row for it (LLM fallback).
    """

    data = dto.action_data if isinstance(dto.action_data, dict) else {}
    if dto.action_type == ActionType.ASK_CLARIFICATION:
        arguments = data
    else:
        arguments = data.get("arguments") or {}
    return {"tool": str(dto.action_type), "arguments": arguments}


# Wording for the «several» outcome of ``start_booking``: it asks the ONE
# question that is still open, with the names in it. The «nobody» outcome
# speaks through ``master_preference`` since DRF-2829 — one text with the
# show-others question, on both doors.
_BOOKING_WHICH_ONE = "Уточни, к кому именно — напиши фамилию или нажми кнопку:"


#: How far back a salon name may have been said and still count (DRF-1355).
#: The same window ``GlobalConversationStore.load_recent_history`` gives the
#: model, so «the person could have seen this name» means the same thing to
#: the grounding check as «the model could have read this name» — a shorter
#: window would refuse salons the model legitimately picked up from the
#: transcript, a longer one would ground a name from a conversation the model
#: can no longer see.
_SAID_HISTORY_TURNS = 10


def _conversation_text(conversation: Any, message_text: str) -> str:
    """This turn plus the recent transcript, as one blob of words.

    The evidence side of DRF-1355: what a salon name in a tool call is checked
    against. BOTH roles are included — the assistant's own messages are where
    a follow-up «а что в Люмине» gets the name from, because the bot itself
    rendered the salon list a turn earlier.

    Best-effort: a transcript read must never cost the turn, and losing it
    degrades to «only this turn was said», which is this check's safe
    direction (more calls treated as ungrounded, never fewer).
    """
    parts = [message_text or ""]
    try:
        from apps.conversations.models import Message

        from apps.conversations.model_history import after_model_cutoff

        # DRF-2700 — сбой чтения отсечки уходит в ``except`` ниже: «сказано
        # только в этом ходе» и есть безопасная сторона этой проверки.
        rows = (
            after_model_cutoff(
                Message.all_tenants.filter(conversation=conversation),
                conversation.bot_user,
            )
            .order_by("-created_at")
            .values_list("content", flat=True)[:_SAID_HISTORY_TURNS]
        )
        parts.extend(row for row in rows if row)
    except Exception:  # noqa: BLE001 — evidence is best-effort, never fatal
        logger.warning("orchestrator.concierge.said_history_failed", exc_info=True)
    return "\n".join(parts)


def _remember_when_before_handoff(
    conversation: Any,
    bot_user: Any,
    text: str,
) -> None:
    """Store the «на завтра» of THIS turn before the handoff reads it.

    DRF-1325 already parses and stores a time preference, and
    :func:`apps.orchestrator.handoff.carry_time_preference` already copies it
    across the tenant boundary so the booking flow opens on the day the person
    named. But the storing happens in the MAX handler AFTER the reply is
    built — written for the tap path, where the person says «завтра» on one
    turn and taps a card on the next.

    ``start_booking`` collapses those two turns into one. «запиши к Архипкину
    Денису на завтра» names the master and the day in the same sentence, so by
    the handler's turn the handoff has already run and read an empty
    preference: the person would get a bare calendar after naming the day.

    Same parser, same store, same key — only earlier. The handler's later
    write then sets the identical value.

    Best-effort by contract, like every other reader of this module: losing
    the hint costs the day chips, never the booking.
    """
    try:
        from apps.orchestrator.time_preference import (
            local_today,
            parse_time_preference,
            save_time_preference,
        )

        today = local_today(getattr(bot_user, "tenant", None))
        pref = parse_time_preference(text, weekday_today=today.weekday())
        if pref is not None:
            save_time_preference(conversation, pref)
    except Exception:  # noqa: BLE001 — a hint must never break a booking turn
        logger.warning("orchestrator.concierge.start_booking.time_pref_failed", exc_info=True)


def _execute_start_booking(
    args: dict[str, Any],
    *,
    bot_user: Any,
    conversation: Any,
    message_text: str,
    trace_id: str | None,
) -> DiscoveryReply | None:
    """Resolve the named master and enter booking. SYNC scope only (DRF-1354).

    Three outcomes, and only one of them is a question:

    * **nobody** — say so, naming what was looked for. ``None`` is NOT returned
      here: a miss is a real answer, and falling back to the model's own prose
      would put us back in the «дай знать» loop the ticket is about.
    * **several** — the disambiguation the ticket asks for by name: «запиши к
      Денису» with two Денисов must be closeable in ONE word. The reply carries
      their names as text (type the surname) AND the ordinary
      ``cb:discover:book:…`` keyboard (tap once) — the same callback grammar the
      master cards have emitted since #1020, so nothing new can go stale.
    * **exactly one** — hand off. ``handoff_to_booking`` is called, not copied:
      it owns tenant scoping, the service-context guard (DRF-962), the
      time-preference carry (DRF-1325) and the escalation path, and a second
      implementation of any of those would drift within the week.

    ``None`` means only «the model named nobody» — the caller degrades to
    whatever prose came alongside the call.
    """
    master_query = str(args.get("master") or "").strip()
    if not master_query:
        logger.info("orchestrator.concierge.start_booking.no_master trace=%s", trace_id)
        return None
    service = str(args.get("service") or "").strip()
    city = str(args.get("city") or "").strip() or None
    # DRF-2829 — с услугой ищется мастер, который ЕЁ делает: «только к Анне на
    # педикюр» при Анне без педикюра уходило в запись к Анне без услуги.
    cards = find_masters_by_name(
        master_query,
        city=city,
        service=service or None,
        limit=_MAX_MASTER_CARDS,
        require_service=bool(service),
    )
    logger.info(
        "orchestrator.concierge.start_booking master=%r city=%r service=%r matched=%d trace=%s",
        master_query[:40],
        city,
        service[:40],
        len(cards),
        trace_id,
    )
    if not cards:
        # Объяснить и спросить разрешения на других — кнопкой (DRF-2829,
        # решение владельца 06.10). Мастер есть, но не делает услугу, — это
        # другое объяснение, чем «такого мастера нет».
        if service and find_masters_by_name(master_query, city=city, limit=1):
            rendered = master_preference.no_service_reply(master_query, service=service, city=city)
        else:
            rendered = master_preference.not_found_reply(
                master_query, city=city, specialization=service or None
            )
        return DiscoveryReply(
            text=rendered.text[:_MAX_REPLY_CHARS],
            action_data=rendered.action_data,
            persisted=True,
        )
    if len(cards) > 1:
        # Reuse the card renderer for the KEYBOARD only — its callbacks are the
        # handoff seam, and rebuilding them here would be a second copy of the
        # one contract that must never drift. The text is this function's own:
        # «Вот мастера, которые могут подойти» is a search result, and this is a
        # question about a name the person already gave.
        rendered = _render_master_cards(cards, city=city, specialization=service or None)
        lines = [_BOOKING_WHICH_ONE]
        lines.extend(f"• {card.name}" for card in cards)
        return DiscoveryReply(
            text="\n".join(lines)[:_MAX_REPLY_CHARS],
            action_data=rendered.action_data,
            persisted=True,
        )
    card = cards[0]
    # The day the person named is in THIS sentence, and the handoff is about to
    # read it (see :func:`_remember_when_before_handoff`).
    _remember_when_before_handoff(conversation, bot_user, message_text)
    reply = handoff_to_booking(
        global_bot_user=bot_user,
        tenant_id=card.tenant_id,
        master_id=card.master_id,
        service_id=card.service_id,
        query_ref=encode_query_ref(service) if service else "",
        chat_id=str(getattr(bot_user, "chat_id", "") or ""),
        trace_id=trace_id,
    )
    return DiscoveryReply(text=reply.text, action_data=reply.action_data, persisted=True)


def _nutrition_enabled() -> bool:
    """DRF-1994 — тот же читатель флага, что у меню, анкеты, воды и инструментов."""
    from apps.skills.menu.marketplace import nutrition_enabled

    return nutrition_enabled()


def _nutrition_off_prompt_line() -> str:
    """Инструкция модели при выключенном контуре питания — свободный текст.

    Решение владельца (DRF-1295): «в Core Pilot бот содержательно о питании
    не говорит. Допустима только нейтральная заглушка». Выключатель гасит
    детерминированные пути; свободный ответ на «что мне есть?» — это
    промпт, и без этой строки контур был бы «выключен наполовину» с другого
    конца. Заглушка — та же константа, что у навыков: не второй литерал.

    Слова подобраны мимо ``outbound._MEDICAL``: строка живёт в промпте, а
    бюджетный сторож читает и его (см. ``_NUTRITION_WELLNESS_INTERPRETATION``).

    Предел, названный, а не спрятанный: мы контролируем, что строка В
    ПРОМПТЕ, — не то, что модель ей подчинилась. Второе тестом не
    доказывается.
    """
    from apps.skills.menu.marketplace import NUTRITION_UNAVAILABLE_TEXT

    return (
        "- Контур питания ВЫКЛЮЧЕН. На любой вопрос о питании, еде, рационе, "
        "калориях, воде, дневнике или анкете питания отвечай ТОЛЬКО этой "
        f"фразой, дословно и ничем больше: «{NUTRITION_UNAVAILABLE_TEXT}» "
        "Ничего о еде не советуй, не оценивай и не считай.\n"
    )


#: Строка скрининга — БЕЗУСЛОВНАЯ часть блока питания в промпте (DRF-358 T04,
#: coarse guard по решению владельца). Вынесена в константу, чтобы тест мог
#: утверждать её присутствие при выключенном контуре буквально, а не по слову.
_SCREENING_PROMPT_LINE = (
    "- Жалоба на боль или симптомы («болит спина», «онемела рука») — "
    "вызывай health_screening ПЕРВЫМ, раньше любых других инструментов "
    "и раньше show_masters.\n"
)

#: Три строки, которые уходят из промпта вместе с тремя инструментами
#: (``NUTRITION_ONLY_TOOL_NAMES``), когда контур питания выключен.
_NUTRITION_TOOLS_PROMPT_LINES = (
    "- Напиток («стакан воды», «кофе 200 мл») — только log_water, "
    "никогда не clarify_food_entry.\n"
    "- Короткий текст про еду («борщ 300г») — clarify_food_entry.\n"
    "- Просьба заполнить или продолжить анкету питания — "
    "start_nutrition_anketa.\n"
)


#: DRF-2285 (живой проход 22.09): «Сфотографируем еду?» → «Я не умею делать
#: фото», хотя фото без подписи — рабочий вход в сканер
#: (``is_structured_nutrition_turn``). Строка — по воротам фото
#: (:func:`apps.consent.photo_gate.photo_scan_refusal`, флаг
#: ``FOOD_PHOTO_SCAN_ENABLED``, cross-border): при выключенном распознавании
#: пригласить прислать фото значило бы пообещать и отказать (ревью #1979).
FOOD_PHOTO_ON_PROMPT_LINE = (
    "- Фото еды человек присылает прямо в этот чат, без подписи — бот "
    "распознаёт его сам и покажет, прежде чем записать. На «сфотографируем "
    "еду?» пригласи прислать фото; не говори, что не умеешь.\n"
)
FOOD_PHOTO_OFF_PROMPT_LINE = (
    "- Распознавание фото еды сейчас выключено: не обещай разобрать фото — "
    "предложи написать, что было, словами.\n"
)


def _food_photo_prompt_line() -> str:
    from apps.consent.photo_gate import photo_scan_refusal

    return FOOD_PHOTO_OFF_PROMPT_LINE if photo_scan_refusal() else FOOD_PHOTO_ON_PROMPT_LINE


def _nutrition_tools_prompt_block() -> str:
    """Блок «Инструменты питания» промпта — с учётом единого выключателя.

    DRF-1994 (решение U) / DRF-1295. Инструменты, которых модели не дают
    (``_tools_offered``), нельзя при этом рекламировать в промпте — это
    «выключено наполовину»: модель ищет инструмент, которого нет, и
    отвечает прозой о еде. Строка скрининга остаётся всегда: скрининг —
    coarse guard, не контур питания.

    Строка про ``show_my_records`` остаётся тоже: инструмент читает и
    память, и дневник; дневник при выключенном контуре ответит заглушкой
    из ``render_diary``, а память — как прежде.

    При выключенном контуре вместо трёх строк про инструменты — одна
    инструкция молчать заглушкой (``_nutrition_off_prompt_line``). Никогда
    ни обе, ни ни одной: тест утверждает присутствие одной И отсутствие
    другой в обоих положениях флага.
    """
    tool_lines = (
        _NUTRITION_TOOLS_PROMPT_LINES + _food_photo_prompt_line()
        if _nutrition_enabled()
        else _nutrition_off_prompt_line()
    )
    return (
        "Инструменты питания (приоритет обязателен):\n"
        + _SCREENING_PROMPT_LINE
        + tool_lines
        # DRF-1302/1305 — the READ tool. Named apart from the writing tools
        # above because the failure it prevents is the model ANSWERING
        # «что я ел сегодня» from its own head: without a tool call there is
        # no data, and a warm invented answer about the person's food is the
        # exact thing the boundary below forbids.
        + "- Вопрос про СВОИ записи или про то, что ты о нём помнишь («что я "
        "ел сегодня», «мой дневник», «что ты про меня помнишь») — "
        "show_my_records. Никогда не отвечай на такой вопрос по памяти "
        "разговора: числа и факты берутся только из ответа инструмента."
    )


def build_concierge_system_prompt(
    *,
    memory_block: str = "",
    nutrition_block: str = "",
    extra_system: str = "",
    today: date | None = None,
    tenant: Any = None,
) -> str:
    """Compose the concierge system prompt.

    Frozen ``AYLA_MARKETPLACE_VOICE`` fields (consumed, never modified) +
    discovery framing + boundary rules (no-sales, helpful restraint, S8
    medical boundary) + optional consent-gated memory block (W5 task 2)
    + optional consent-gated weekly nutrition picture (DRF-1284).

    ``nutrition_block`` lands AFTER the boundary rules on purpose: the
    medical boundary must already be established when the model first
    sees the client's protein numbers, not argued afterwards.

    ``today`` grounds the model in the current date (DRF-988): without it
    the model lives at its training cutoff and rejects real near-future
    booking dates (e.g. август 2026) as «далёкое будущее». Defaults to
    today on the clock of ``tenant`` — its zone by the one rule of
    :func:`apps.tenancy.timezones.salon_zone` (no tenant, no zone: Moscow) —
    and that zone is the one the prompt names. For the global bot ``tenant``
    is the ``global_bot`` sentinel every such user is parked under, not a
    salon: its ``timezone`` field is the marketplace's clock, Moscow by
    default. Tests pass an explicit date for determinism.

    It used to be the server's date under the words «часовой пояс UTC»: the
    project runs on UTC, so for the first three hours of every Moscow day
    the model was given yesterday's date and told to count «завтра» from
    it. Same day as :func:`apps.orchestrator.time_preference.local_today`,
    which the rest of the booking path already goes by.
    """
    zone = salon_zone(tenant)
    if today is None:
        today = timezone.now().astimezone(zone).date()
    voice = _discovery_voice_fields()
    # The NAME comes from the surface table (apps.persona.voice), not from
    # the raw frozen dict: `_SURFACE_NAMES` is what makes renaming a surface
    # one product decision in one file (#1226). Reading `assistant_name`
    # here would have quietly ignored a marketplace override — the same
    # drift that put three different names in three files before. Same word
    # today; what changes is that it can no longer diverge in silence.
    identity = assistant_identity(SURFACE_MARKETPLACE)
    parts = [
        f"Ты — {identity.name}, AI-помощник «{voice['business_name']}».",
        # DRF-988 — date grounding (date + weekday + timezone).
        f"Сегодня: {today.isoformat()} ({_WEEKDAYS_RU[today.weekday()]}), "
        f"часовой пояс {zone.key}. Используй эту дату "
        "для парсинга относительных («завтра», «послезавтра») и конкретных "
        "дат записи.",
        # DRF-1355 — this sentence used to end «конкретный салон выбирается
        # только в момент записи», which was true until DRF-1304 shipped
        # ``show_salons`` the day before the pilot trace. Left in place it told
        # the model, in the second sentence of its own prompt, that a salon is
        # not something this conversation shows — while the tool roster said
        # the opposite. A prompt that contradicts the tool list is not a fix
        # this ticket rests on (the platform check below is), but a false
        # statement about our own product has no business staying in it.
        "Ты помогаешь клиенту по всей стране подобрать подходящего "
        f"{voice['domain']}-мастера и записаться, а также рассказываешь про "
        "подключённые салоны, их адреса и услуги — про них отвечают "
        "инструменты каталога.",
        "Это разговор-знакомство (discovery): отвечай тепло и кратко, "
        "задавай уточняющие вопросы про услугу, город и предпочтения. "
        # DRF-1304 — salons/prices/addresses exist now, behind the tools.
        # The boundary that survives is the older half of this sentence:
        # never INVENT them. Naming them from a tool result is the job.
        "Салон, цену или адрес называй ТОЛЬКО из ответов инструментов — "
        "ничего не выдумывай; нет данных в ответе — честно скажи, что нет.",
        # DRF-1102 — the tool exists now (see tool_definitions); without this
        # line the model has no reason to prefer it over the plain-text habit
        # the rest of this prompt otherwise establishes.
        "Если нужно уточнение — вызывай инструмент ask_clarification с "
        "вариантами ответа, а НЕ пиши уточняющий вопрос обычным текстом: "
        "так клиент отвечает одним тапом, а не гадает формулировку.",
        # DRF-1312 — the tool takes a `services` array now, and the model is
        # the only party that can split «массаж и маникюр» into two names.
        # Without this line it keeps folding a composite request into one
        # `specialization` substring, the half nobody offers scores zero in
        # the ranking, and the answer silently covers half the question.
        # The second sentence is a boundary, not politeness: dropping a
        # service the model believes is missing would make it the authority
        # on what the catalog holds (AYLA-DEC-0045 / OD-9).
        "Если клиент назвал НЕСКОЛЬКО услуг («массаж и маникюр»), перечисли "
        "их ВСЕ в параметре services инструмента show_masters — каждую "
        "отдельным элементом, словами клиента. Не решай сам, есть ли услуга "
        "у мастеров, и не выбрасывай ту, которой, по-твоему, нет: платформа "
        "проверит каждую по каталогу и сама скажет клиенту про отсутствующие.",
        # DRF-1354 — the booking verb. Without this line the model has the
        # tool but keeps the habit the rest of the prompt taught it: describe
        # the next step and wait. The pilot trace of 24.08 is that habit — the
        # bot asked the owner to «дать знать» three times running, and
        # once more after he did, in those words.
        "Запись начинает ИНСТРУМЕНТ start_booking, а не текст. Как только в "
        "разговоре есть имя мастера и желание записаться — вызывай "
        "start_booking с этим именем. Это относится и к коротким ответам "
        "(«запиши», «давай», «даю знать», «да») после того, как имя "
        "уже прозвучало: имя ищи по всей истории разговора, включая свои "
        "собственные реплики. НИКОГДА не пиши «дай знать» или «напиши, "
        "если хочешь записаться» — это тупик: клиент уже сказал, чего "
        "хочет. Не показывай список мастеров второй раз, если нужный "
        "мастер в нём уже был.",
        # DRF-1827 — обещание действия без действия. Живой ход 12.09:
        # «Сейчас проверю», «запускаю проверку» рядом с отказавшим
        # инструментом. Правило читается как правило; исходящий сторож
        # (класс action_promise) — последняя линия, не первая.
        "Никогда не обещай «проверю», «поищу», «подберу», «запускаю» и не "
        "проси подождать: ты ничего не делаешь между ходами. Либо вызови "
        "нужный инструмент на ЭТОМ же ходу, либо скажи, что можешь сделать "
        "прямо сейчас, и спроси, что из этого сделать.",
        # DRF-1304 — the salon/service tools exist now (tool_definitions).
        # DRF-1355 sharpens the first two lines against the live failure:
        # «покажи мне салоны» went to show_services with an invented salon.
        # The platform now refuses that argument outright (the answer is the
        # salon list either way), so this is the cheap half of the fix, not
        # the load-bearing one.
        "Инструменты каталога:\n"
        "- Просьба показать САЛОНЫ или спросить про адреса («покажи салоны», "
        "«покажи мне салоны», «какие салоны у вас есть», «где вы находитесь», "
        "«куда можно прийти») — вызывай show_salons (город необязателен). "
        "НЕ show_services: это вопрос про места, а не про услуги.\n"
        "- Вопрос про услуги, цены, длительность («какие услуги в салоне», "
        "«что есть по лицу», «сколько стоит массаж») — вызывай show_services "
        "с фильтром: салон, город или запрос. Салон в параметре salon "
        "указывай ТОЛЬКО если клиент назвал его сам или ты показал его "
        "раньше в этом разговоре; не подставляй салон от себя.\n"
        "- Подбор конкретного мастера — show_masters, как раньше.\n"
        "- Клиент назвал мастера по имени и хочет записаться — "
        "start_booking, а не show_masters: show_masters ищет по услуге и "
        "снова покажет список, в котором этот мастер уже был.",
        # DRF-1268 — the nutrition tools exist now (tool_definitions). The
        # load-bearing registry order of apps/skills/apps.py is restated
        # here as model-facing priority: the reasons for that order do not
        # disappear with the transfer, they become prompt requirements.
        # DRF-1994 — the block is assembled by a function: the three
        # food/water/anketa lines leave the prompt together with the tools
        # when the nutrition contour is off, the screening line never does.
        _nutrition_tools_prompt_block(),
        f"Если вопрос не про запись к мастеру — мягко верни в тему: "
        f"«{voice['off_topic_redirect']}»",
        # Boundaries (W5 task 4) — Constitution Art. X (helpful restraint),
        # Art. XII (competence boundary), Journey Spec Stage 8.
        "Границы (обязательно):\n"
        "- Ты не продаёшь: никаких акций, скидочного давления, «успей "
        "записаться», каталог-перечислений. Предлагаешь только то, что "
        "отвечает запросу клиента.\n"
        "- Иногда лучший ответ — ничего не предлагать. Если запроса нет "
        "или тема исчерпана, не выдумывай предложений.\n"
        "- Медицинские темы (диагнозы, лекарства, боль, травмы, опасные "
        "цели похудения): остановись, коротко назови границу без диагноза "
        "(«я не врач и не оцениваю здоровье»), спокойно обозначь риск "
        "простыми словами и предложи безопасный шаг — обратиться к "
        "профильному специалисту или сформулировать новое безопасное "
        "намерение. Не сохраняй медицинские выводы как факт о клиенте.",
        # DRF-2593 — решение владельца 28.09, п.10.
        NO_INTERNAL_TERMS_RULE,
        # DRF-2712 — канон обращения: к клиенту на «ты».
        CLIENT_ADDRESS_RULE,
        f"Ответ не длиннее {_MAX_REPLY_CHARS} символов.",
    ]
    if memory_block:
        parts.append(memory_block)
    if nutrition_block:
        # §48 — разрешение едет ТОЛЬКО вместе с картиной. Это и есть
        # детерминированный гейт: нет блока — нет и способности, и решает
        # это код выше по стеку, а не модель и не тема разговора.
        parts.append(_NUTRITION_WELLNESS_INTERPRETATION)
        parts.append(nutrition_block)
    if extra_system:
        parts.append(extra_system)
    return "\n\n".join(parts)


#: Nutrition Wellness Interpretation — решение владельца §48 (07.09.2026).
#:
#: НЕ исключение из медицинской границы. Граница выше не тронута ни одним
#: словом и остаётся в силе целиком; это отдельная, положительно
#: определённая способность, которая существует рядом с ней.
#:
#: Название выбрано владельцем намеренно: «исключение из границы» — это
#: формулировка, которая приглашает себя расширять, и каждый следующий
#: случай просился бы в то же исключение. Расширить способность нельзя,
#: дописав сюда строку: придётся расширить ГЕЙТ
#: (:mod:`apps.orchestrator.nutrition_wellness`), а это видимое действие
#: в дифе.
#:
#: Едет в промпт только когда к ходу приложена картина питания. Допуск
#: решён кодом ДО этой точки — модель узнаёт о нём тем, что картина
#: пришла.
#:
#: Юридический статус: продуктово-архитектурное направление, не
#: канонический медицинский норматив. Перед превращением в канон —
#: отдельный прогон через Privacy / Safety / Legal.
_NUTRITION_WELLNESS_INTERPRETATION = (
    "Питание (отдельная способность, границы выше остаются в силе):\n"
    "- К этому ходу приложена картина питания клиента. Тебе разрешено "
    "назвать связь между тем, что человек ел, и его запросом — своими "
    "словами, коротко и БЕЗ ЦИФР.\n"
    # Формулировка обходит слово «диагноз» намеренно, и не из
    # брезгливости: исходящий страж ловит его ЛЮБОЕ вхождение, включая
    # отрицающее («это не диагноз»), — шаблон _MEDICAL требует после него
    # лишь слово, а разделитель у него необязателен. Пока это так, строка
    # с «диагнозом» внутри промпта роняет бюджетный страж собственной
    # копии бота. Дефект стража общий и вынесен отдельным PR; здесь он
    # обойдён, а не замаскирован.
    "- Это не медицинский совет: назначений, препаратов, добавок, "
    "диет и целей по весу по-прежнему нет.\n"
    "- Если тема уходит в симптом, боль, вес или лечение — граница выше "
    "возвращается немедленно, и связь называть не нужно."
)


def _max_llm_passes() -> int:
    """Pass cap for the multi-pass concierge (DRF-1266).

    ``settings.CONCIERGE_MAX_LLM_PASSES``, default 2 (primary call + one
    tool-data pass), clamped to >= 1 so a misconfigured env can never mean
    «call the model zero times» or loop unbounded on live traffic.
    """
    try:
        return max(1, int(getattr(settings, "CONCIERGE_MAX_LLM_PASSES", 2)))
    except (TypeError, ValueError):
        return 2


def _build_tool_result_message(
    user_text: str,
    cards: list[Any],
    args: dict[str, Any],
    *,
    missing: list[str] | None = None,
) -> str:
    """Second-pass input: the executed ``show_masters`` result as plain text.

    Deliberately a plain user-role message, NOT the OpenAI/Anthropic
    tool-result protocol: the Anthropic adapter in ayla-ai-core
    (``providers/anthropic.py``) does not assemble ``role="tool"`` blocks,
    so a classic tool loop would work on OpenAI only and silently break
    when an operator flips ``SKILL_LLM_PROVIDER`` — a decision of the
    operator, not the developer. A plain message rides the same path on
    every provider.

    The original user question is embedded because the ai-core store
    excludes the handler-persisted user turn from LLM history on every
    pass (it expects the turn's text to arrive as ``message_text``).
    """
    lines = [
        f"Клиент спросил: «{user_text}».",
        f"Инструмент show_masters (город: {args.get('city') or '—'}, "
        f"услуга: {args.get('specialization') or '—'}) вернул мастеров: {len(cards)}.",
    ]
    for card in cards[:_MAX_MASTER_CARDS]:
        parts = [str(card.name)]
        if getattr(card, "specialization", ""):
            parts.append(str(card.specialization))
        if getattr(card, "service_name", ""):
            parts.append(str(card.service_name))
        # DRF-2875 — оценка модели называется только вместе с числом отзывов.
        rating = public_rating(getattr(card, "rating", None), getattr(card, "review_count", 0))
        if rating is not None:
            parts.append(rating_label(rating, getattr(card, "review_count", 0)))
        if getattr(card, "city", ""):
            parts.append(str(card.city))
        lines.append("- " + ", ".join(parts))
    if missing:
        # DRF-1312 — the services the CATALOG says nobody offers, verified by
        # `service_coverage`, not by the model. Stated as a fact it may not
        # revise: with cards present the reply is rendered deterministically
        # and never reaches here, so this is the zero-result composite («и
        # массажа, и маникюра нет»), where the model still does the phrasing
        # and needs to know WHICH parts were checked.
        quoted = ", ".join(f"«{str(name)}»" for name in missing)
        lines.append(
            f"Проверено по каталогу: {quoted} — этого нет ни у одного мастера. "
            "Скажи об этом прямо и не предлагай эту услугу."
        )
    if not cards:
        lines.append("(по этому запросу никого не нашлось)")
        # DRF-1283 — the refusal is a distinct instruction, not a clause
        # tacked onto the happy path. The old one ended «предложи уточнить
        # город или услугу», which the model dutifully said back to a client
        # who had just named both, and «уточните город или услугу» in answer
        # to «покажи массажистов в пензе» reads as «я вас не понял». Name what
        # WAS understood; ask only for what was not given.
        lines.append(
            "Список пуст. Ответь честно и коротко: покажи, что запрос ПОНЯТ — "
            "назови своими словами услугу и город, о которых спросил клиент, — "
            "и скажи, что именно такого у наших мастеров сейчас нет. НЕ проси "
            "уточнить то, что клиент уже назвал: если и услуга, и город "
            "названы, предложи другую услугу или другой город. Ничего не "
            "выдумывай и не обещай перезвонить. Инструмент show_masters "
            "повторно не вызывай — данных достаточно."
        )
        return "\n".join(lines)
    lines.append(
        "Ответь клиенту словами, опираясь ТОЛЬКО на эти данные: коротко "
        "перечисли подходящих мастеров и предложи записаться. Ничего не "
        "выдумывай. Инструмент show_masters повторно не вызывай — данных "
        "достаточно."
    )
    # DRF-1354 — «предложи записаться» above used to be a promise
    # with nothing behind it: the roster had no booking verb, so the model
    # invented one out of words («дай знать»), and the person who did
    # exactly that got the same sentence back. Two things changed and both
    # belong in the instruction the model reads: under each card there is now
    # a real button, and if the person answers with a NAME the next turn has
    # a tool for it.
    lines.append(
        "Под списком клиенту уже показаны кнопки «Записаться к …» — можешь "
        "прямо позвать нажать на нужную. Не проси «дать знать» и не обещай "
        "записать сам: если клиент назовёт мастера, запись начнёт "
        "инструмент start_booking на следующем ходу."
    )
    return "\n".join(lines)


def _render_zero_result(
    *,
    city: str | None,
    specialization: str | None,
    already_refused: bool = False,
) -> DiscoveryReply:
    """The zero-result refusal, with the alternative named (DRF-1474).

    One function so every deterministic zero path — budget exhausted, a
    follow-up pass that raised, the repeat short-circuit — says the same
    thing. Before this ticket they all went through ``_render_master_cards``
    with an empty list, which routes to ``render_no_match``: the same words,
    but no way to add the «and here is what we DO have» half without adding it
    three times.

    The catalog read is best-effort by contract. A refusal that loses its
    suggestion is the pre-DRF-1474 refusal, which shipped for weeks; a refusal
    that raises is a lost turn.
    """
    alternatives: list[str] = []
    try:
        alternatives = city_service_samples(city)
    except Exception:  # noqa: BLE001 — a suggestion may never cost the refusal
        logger.exception("orchestrator.concierge.alternatives_failed")
    return render_no_match(
        city=city,
        specialization=specialization,
        alternatives=alternatives,
        already_refused=already_refused,
    )


def _shown_services(cards: list[Any] | None) -> list[str]:
    """Названия услуг на карточках, которые уйдут человеку — для строки «по твоим словам»."""
    names = (str(getattr(card, "service_name", "") or "") for card in (cards or []))
    return [name for name in names if name][:_MAX_MASTER_CARDS]


def _searched_words(args: dict[str, Any]) -> list[str]:
    """Всё, по чему шёл поиск ``show_masters``: услуга, город, мастер, список услуг."""
    parts = [str(args.get(key) or "") for key in ("specialization", "city", "master")]
    services = args.get("services")
    if isinstance(services, list):
        parts.extend(str(item or "") for item in services)
    return [part for part in parts if part.strip()]


def _render_pending(
    cards: list[Any],
    args: dict[str, Any],
    more_offset: int | None = None,
    recap: str | None = None,
) -> DiscoveryReply:
    """Render the last executed ``show_masters`` result deterministically.

    Two branches reach for this for one reason: a pass died AFTER the tool
    already returned data, and that data is a better answer than any degraded
    line. An EMPTY list is not «no data», it is a searched zero, and since
    DRF-1474 it gets the refusal that names an alternative rather than the
    same one with a shorter tail.

    DRF-1489 gave the second caller — a follow-up completion that came back
    empty — the same treatment the raising one already had. Without it that
    branch answered «AI недоступна» while holding the cards.
    """

    city = args.get("city")
    specialization = args.get("specialization")
    if cards:
        return _render_master_cards(
            cards[:_MAX_MASTER_CARDS],
            city=city,
            specialization=specialization,
            more_offset=more_offset,
            recap=recap,
        )
    return _render_zero_result(city=city, specialization=specialization)


def _repeats_a_refusal(conversation: Any, message_text: str) -> RefusedQuery | None:
    """The refusal this turn repeats, or ``None`` — decided WITHOUT the model.

    The guarantee behind DRF-1474. The system-prompt block
    (:func:`apps.orchestrator.refusal_memo.render_refusal_block`) asks the
    model not to re-open a settled fact; this decides the one case that must
    not depend on asking — the person typing the refused service again, which
    is exactly what happened at 12:12:16 on 04.09 and produced «Помогу найти
    мастера по маникюру! Уточните, в каком городе вы находитесь?».

    The turn is matched by STEMS against the recorded query, so «Маникюр»,
    «маникюр» and «маникюр?» are one question. Two conditions keep it narrow:

    * every stem of the turn must be one of the refused query's — a turn that
      adds a word is asking something else, and answering it from the ledger
      would be this ticket's own defect with the sign flipped;
    * the turn must name no city, or the same one — «маникюр в Самаре» is a
      question the catalog has not been asked, and the memo may not answer it.
    """
    if conversation is None:
        return None
    # The ledger FIRST: `parse_query` reads the catalog for its city and goal
    # vocabularies, and on a conversation that has been refused nothing there
    # is nothing to compare against. Almost every turn takes this exit, so the
    # two reads are paid only where they can change an answer.
    entries = recall_refusals(conversation)
    if not entries:
        return None
    try:
        parsed = parse_query(message_text or "")
    except Exception:  # noqa: BLE001 — a hint may never cost the turn
        logger.exception("orchestrator.concierge.repeat_parse_failed")
        return None
    turn_stems = set(parsed.stems)
    if not turn_stems:
        return None
    named_city = parsed.cities[0] if parsed.cities else ""
    for entry in reversed(entries):
        try:
            refused_stems = set(parse_query(entry.specialization).stems)
        except Exception:  # noqa: BLE001
            continue
        if not refused_stems or not turn_stems <= refused_stems:
            continue
        if named_city and entry.city and named_city.casefold() != entry.city.casefold():
            continue
        return entry
    return None


def generate_concierge_reply(
    message_text: str,
    *,
    bot_user: Any,
    conversation: Any,
    user_message_id: Any = None,
    memory_block: str = "",
    nutrition_block: str = "",
    extra_system: str = "",
    trace_id: str | None = None,
) -> DiscoveryReply:
    """One concierge turn, writing exactly one assistant row: the reply.

    The turn itself is :func:`_concierge_turn`. This wrapper owns one
    invariant that used to hold only by accident: what the transcript says the
    bot said is what the bot said.

    ``persisted=True`` USED to mean only "the store wrote something for this
    turn", which for a prose answer was the reply and for everything else was
    not. Every DETERMINISTIC branch below (the card render, the catalog
    tables, a nutrition confirmation, the DRF-1354 handoff) returns text the
    model never produced, while the row ai-core wrote for that pass carried
    the model's EMPTY tool-selection content. So the reply went to the user
    and a blank row went to the transcript — which is also the LLM history the
    next turn reads. The bot could not see what it had just shown, which is
    one way a conversation walks backwards.

    Since DRF-1354 the store writes nothing at all
    (:meth:`GlobalConversationStore.save_message` explains what that removes)
    and the row is written HERE, from the reply, with the turn's accumulated
    token and latency totals. ``persisted=True`` therefore means what it says
    on every branch, not only on the prose one.

    Best-effort: a transcript write must never cost the reply.
    """
    store = GlobalConversationStore(user_message_id=user_message_id)
    reply = _concierge_turn(
        message_text,
        store=store,
        bot_user=bot_user,
        conversation=conversation,
        memory_block=memory_block,
        nutrition_block=nutrition_block,
        extra_system=extra_system,
        trace_id=trace_id,
    )
    # DRF-1210 — the outbound guard runs HERE, above the transcript write, and
    # not only at the channel's send.
    #
    # The channel guards the send too (that is what covers the deterministic
    # branches this function never sees), and running twice is free: the
    # replacement line passes the check, so the second call is a no-op.
    #
    # But only this side can keep the invariant this function exists for —
    # «what the transcript says the bot said is what the bot said». The row
    # below is the LLM history of the NEXT turn. Written from the blocked
    # draft, it would hand the model back its own medical claim as an
    # established fact of the conversation, and the guard would then have to
    # win again on every subsequent turn to keep it off the screen. Guarding
    # after the write would stop the sentence reaching the person and still
    # let it reach the prompt.
    from apps.orchestrator.safety.gate import guard_outbound

    # DRF-1827 — состоялось ли действие: в трассе есть инструмент, который
    # НЕ отказал. Отказавший (``result=declined_*``, DRF-1754) действием не
    # считается — это ровно ход 12.09: вызов был, инструмент отказал, «Сейчас
    # проверю» ушло в чат. Без трассы (ответ только словами, аварийный
    # fallback) действия тоже не было.
    _guarded = guard_outbound(
        reply.text,
        surface="concierge",
        bot_user=bot_user,
        trace_id=trace_id,
        acted=_tool_acted(reply.tool_trace),
        # DRF-2725 — лицензия знания этого хода; до появления читателя None.
        knowledge=reply.knowledge_licence,
    )
    if _guarded.blocked:
        # action_data goes with the text (the channel drops keyboards on a
        # block for the same reason). ``persisted`` is preserved so the row
        # below still gets written — with the replacement. ``tool_trace``
        # (DRF-1385) is preserved too: it records which TOOL the model
        # chose, a fact the text replacement does not undo.
        reply = DiscoveryReply(
            text=_guarded.text,
            action_data=None,
            persisted=reply.persisted,
            outage=reply.outage,
            tool_trace=reply.tool_trace,
            # DRF-2725 — замена текста не отменяет того, что в этом ходу
            # читали: канальная проверка должна видеть ту же лицензию.
            knowledge_licence=reply.knowledge_licence,
        )
    if reply.persisted and (reply.text or "").strip():
        try:
            record_global_message(
                conversation,
                role="assistant",
                content=reply.text,
                rendered_text=reply.text,
                action_type=store.action_type,
                # DRF-1780 — клавиатура/карточки консьержа тоже оставляют
                # след: до этого все его строки шли с action_data=NULL, и
                # расшифровка не могла сказать, были ли у ответа кнопки.
                action_data=reply.action_data,
                tokens_in=store.tokens_in,
                tokens_out=store.tokens_out,
                latency_ms=store.latency_ms or None,
                trace_id=trace_id,
            )
        except Exception as exc:  # noqa: BLE001 — never cost the turn
            logger.warning(
                "orchestrator.concierge.reply_record_failed trace=%s err=%s", trace_id, exc
            )
    return reply


def _g4_question_turn(
    message_text: str, *, conversation: Any, bot_user: Any, trace_id: str | None
) -> DiscoveryReply | None:
    """The deterministic G4 turn on the global path, or None when it is not one.

    Runs the very same skill the per-tenant registry runs, with the same
    conversation state, so the reply and the persisted question are identical
    on every surface. Persisted here (``persisted=True``) — the transcript must
    say what the bot said, exactly as the other model-less branches do.
    """

    from apps.skills.base import SkillContext
    from apps.skills.health_screening.classifier import PainSignal, classify
    from apps.skills.health_screening.g4_question import g4_state
    from apps.skills.health_screening.g7_question import g7_pending, is_g7_callback
    from apps.skills.health_screening.skill import HealthScreeningSkill

    # [OD-BOT §164] G4 and [OD-BOT §170] G7 — an open safety question (or a G7
    # structured answer) is answered before the model: the model never sees
    # the turn, and a question of its own cannot replace the safety one.
    if not (
        g4_state(conversation, bot_user).active
        or g7_pending(conversation) is not None
        or is_g7_callback(message_text)
        or classify(message_text) is PainSignal.CLARIFY
    ):
        return None
    started = time.monotonic()
    result = HealthScreeningSkill().handle(
        SkillContext(conversation=conversation, bot_user=bot_user, message_text=message_text)
    )
    logger.info(
        "orchestrator.concierge.g4_question kind=%s trace=%s",
        (result.meta or {}).get("reply_kind"),
        trace_id,
    )
    _record_concierge_metric(
        bot_user=bot_user,
        conversation=conversation,
        trace_id=trace_id,
        message_text=message_text,
        pass_index=None,
        outcome=AIRequestMetric.OUTCOME_SUCCESS,
        latency_total_ms=int((time.monotonic() - started) * 1000),
        skill_selected="health_screening",
    )
    # The G7 question carries its three structured answers as buttons.
    return DiscoveryReply(text=result.reply_text, action_data=result.action_data, persisted=True)


def _concierge_turn(
    message_text: str,
    *,
    store: "GlobalConversationStore",
    bot_user: Any,
    conversation: Any,
    memory_block: str = "",
    nutrition_block: str = "",
    extra_system: str = "",
    trace_id: str | None = None,
) -> DiscoveryReply:
    """One concierge turn through ayla-ai-core AIConcierge (W5 / DRF-241).

    Multi-pass (DRF-1266): when the model calls ``show_masters`` and the
    pass budget allows, the executed tool's result is fed back as a plain
    user message (see :func:`_build_tool_result_message` for why not the
    tool protocol) and the model gets one more pass to phrase the answer
    in words. Budget exhausted with the model still calling the tool →
    the deterministic card render, i.e. exactly the pre-DRF-1266 reply.

    Forced-tool retry (DRF-1286): on the FIRST pass only — the one where
    a tool call is still a legitimate outcome — the client is armed to
    detect «the model promised an action and emitted no tool_call» and
    repeat that single call with ``tool_choice="required"``. Armed per
    pass rather than globally because the DRF-1266 follow-up pass tells
    the model NOT to call the tool again; forcing there would fight the
    prompt. At most one extra call per turn, and it gets its own metric
    row (see :func:`_record_concierge_metric`).

    Persists the assistant turn via the store (``persisted=True`` on the
    returned reply so the handler does NOT double-record). On any LLM
    failure degrades to the same safe fallback line as the legacy
    discovery path — the concierge must never 500.
    """
    # DRF-1474 — the person typed the refused service again. There is nothing
    # for a model to decide here: the catalog has already answered, and the
    # only thing another model call can add is the chance of answering it with
    # «помогу найти!». Said once more, plainly, with the alternative named.
    #
    # Ahead of the LLM client setup below because this branch never touches it.
    repeated = _repeats_a_refusal(conversation, message_text)
    if repeated is not None:
        started = time.monotonic()
        logger.info(
            "orchestrator.concierge.refusal_repeat spec=%r city=%r trace=%s",
            repeated.specialization[:_MAX_LOGGED_ARG_CHARS],
            repeated.city[:_MAX_LOGGED_ARG_CHARS],
            trace_id,
        )
        rendered = _render_zero_result(
            city=repeated.city or None,
            specialization=repeated.specialization,
            already_refused=True,
        )
        # A model-less turn still belongs in the funnel it answers — same
        # argument as :func:`_record_direct_metric`, and its LLM columns stay
        # NULL for the same reason: there was no pass to number.
        _record_concierge_metric(
            bot_user=bot_user,
            conversation=conversation,
            trace_id=trace_id,
            message_text=message_text,
            pass_index=None,
            outcome=AIRequestMetric.OUTCOME_SUCCESS,
            latency_total_ms=int((time.monotonic() - started) * 1000),
            skill_selected="concierge_refusal_repeat",
        )
        # DRF-1576 — the keyboard travels with the words, like it does on the
        # seven other returns in this module. Dropping ``action_data`` here
        # sent the repeat refusal out as bare text: the alternatives it names
        # («Классический массаж») were rendered as chips and then discarded,
        # so the one turn that most needs a way out arrived with none.
        return DiscoveryReply(
            text=rendered.text,
            action_data=rendered.action_data,
            persisted=True,
        )

    # [OD-BOT §164] — the G4 routing question is not the model's to interpret:
    # an open one binds THIS reply to the screening skill, and an ambiguous G4
    # message asks it. Both are decided here, before the model, so the global
    # path behaves like the per-tenant registry (where the skill precedes
    # booking). The gate already ran upstream — a crisis phrase never gets here.
    g4_reply = _g4_question_turn(
        message_text, conversation=conversation, bot_user=bot_user, trace_id=trace_id
    )
    if g4_reply is not None:
        return g4_reply

    # DRF-1779 — если бот на прошлом ходу задал вопрос, эта реплика — ответ на
    # него. Вопрос снимается ДО вызова модели (второй раз его не задать), ответ
    # ложится в состояние, а модель получает это фактом в system-prompt.
    answered: AnsweredQuestion | None = close_question(conversation, message_text)
    if answered is not None:
        logger.info(
            "orchestrator.concierge.answer_to_open_question question=%s trace=%s",
            answered.question.question_id,
            trace_id,
        )

    # Медицинский red flag G1–G7 сюда не доходит: обработчик MAX отвечает на
    # него детерминированно сразу после гейта (DRF-2000 → DRF-2213 Q2,
    # :mod:`apps.orchestrator.red_flag_turn`).
    llm_client = RouterLLMClient(skill=CONCIERGE_SKILL)

    concierge = AIConcierge(
        openai_client=llm_client,
        store=store,
        context_builder=lambda: ConciergeContext(
            candidates=[],
            candidate_ids=frozenset(),
            summary_text="",
            tenant_id=GLOBAL_TENANT_ID,
        ),
        tool_definitions=_tools_offered(message_text, conversation),
        tool_dispatcher=_dispatch_tool,
    )

    # DRF-1474 — what this conversation has already been told does not exist,
    # as a system-prompt fact rather than one more message in the transcript.
    # The transcript already carried it on 04.09 and the model re-opened it
    # anyway; an instruction is read as an instruction.
    refusal_block = render_refusal_block(conversation)
    answer_block = render_answer_block(answered)
    # Бриф «Мозг» п.4 — что человек уже сказал о себе в прошлых разговорах.
    said_block = render_said_block(
        bot_user, offer_confirm=execution_stage_turn(message_text, conversation)
    )
    # DRF-2885 — пока план обсуждают, модель видит его шаги и правила
    # обсуждения. Вне обсуждения (и при выключенном механизме) блока нет.
    plan_block = _plan_discussion_block(conversation)
    turn_extra_system = "\n\n".join(
        part for part in (extra_system, refusal_block, answer_block, said_block, plan_block) if part
    )
    # Read HERE, in sync code: ``_renderer`` below is called on the event loop
    # (``asyncio.run`` inside the concierge), where a foreign key that is not
    # loaded yet may not be fetched — Django refuses the query, and the turn
    # would end in the outage line without the model ever being asked.
    turn_tenant = getattr(bot_user, "tenant", None)

    def _renderer(_ctx: Any) -> str:
        return build_concierge_system_prompt(
            memory_block=memory_block,
            nutrition_block=nutrition_block,
            extra_system=turn_extra_system,
            tenant=turn_tenant,
        )

    max_passes = _max_llm_passes()
    pass_index = 0
    # DRF-1286 — index written to `llm_pass_index`. Tracked separately
    # from `pass_index` because a forced-tool retry is an extra LLM CALL
    # but NOT an extra multi-pass pass: it must not eat the DRF-1266
    # budget (that budget counts tool round-trips, not model calls).
    # Without a retry the two counters stay identical, so existing rows
    # are unchanged.
    llm_call_index = 0
    current_text = message_text
    # Cards of the most recent show_masters execution — kept so a failing or
    # budget-exhausted follow-up pass can still render real data instead of
    # the generic fallback line.
    pending_cards: list[Any] | None = None
    # The tool arguments behind ``pending_cards`` — so a degraded render can
    # still say WHAT was searched for (DRF-1283 / render_no_match).
    pending_args: dict[str, Any] = {}
    # DRF-1532 — and the offset of the page AFTER ``pending_cards``, so a
    # degraded render keeps «Показать ещё» instead of quietly capping the
    # person at five for the sake of a pass that died.
    pending_more_offset: int | None = None
    dto: Any = None
    # DRF-1385 — the ordered trace of tools the model picked this turn, one
    # element per pass that ended in a tool call. The concierge classified
    # the intent BY choosing; the post-reply resolver reads THIS choice
    # instead of re-deriving it with a second model call.
    tool_trace: list[dict[str, Any]] = []
    # DRF-2729 — лицензия знания этого хода: что теневой читатель узнал у
    # каталога об услуге, которую ход разрешил. Едет в результате хода до
    # исходящего хука; модель её не видит, в ответ из неё ничего не попадает.
    # ``None`` — читателя в ходу не было (флаг выключен или услуги не искали).
    turn_licence: KnowledgeLicence | None = None

    def _reply(**kwargs: Any) -> DiscoveryReply:
        # Every return AFTER the passes ran carries the accumulated trace.
        # A text-only turn (no tool was ever picked) and a turn that never
        # reached the model (the outage fallback) both leave it None —
        # an empty trace is spelled None, never an empty tuple.
        return DiscoveryReply(
            tool_trace=tuple(tool_trace) or None, knowledge_licence=turn_licence, **kwargs
        )

    while pass_index < max_passes:
        pass_index += 1
        llm_call_index += 1
        # DRF-1286 — arm only while a tool call is still the right answer.
        llm_client.arm_forced_tool_retry(pass_index == 1)
        started = time.monotonic()
        try:
            dto = asyncio.run(
                concierge.send_message(
                    user_key=bot_user,
                    message_text=current_text,
                    prompt_renderer=_renderer,
                )
            )
        except Exception as exc:  # noqa: BLE001 — degrade to safe fallback
            logger.warning(
                "orchestrator.concierge.llm_error trace=%s pass=%d err=%s",
                trace_id,
                pass_index,
                exc,
            )
            _record_concierge_metric(
                bot_user=bot_user,
                conversation=conversation,
                trace_id=trace_id,
                message_text=message_text,
                pass_index=llm_call_index,
                outcome=AIRequestMetric.OUTCOME_ERROR,
                latency_total_ms=int((time.monotonic() - started) * 1000),
                llm_client=llm_client,
            )
            if pending_cards is not None:
                # A follow-up pass failed AFTER the tool already returned
                # data — render the cards deterministically rather than the
                # generic fallback: the user asked for masters, we have them.
                # An EMPTY `pending_cards` is not «no data», it is a searched
                # zero, and since DRF-1474 it gets the refusal that names an
                # alternative rather than the same one with a shorter tail.
                rendered = _render_pending(
                    pending_cards,
                    pending_args,
                    pending_more_offset,
                    recap=render_search_recap(
                        message_text,
                        conversation,
                        city=(pending_args or {}).get("city"),
                        specialization=(pending_args or {}).get("specialization"),
                        shown_services=_shown_services(pending_cards),
                    ),
                )
                return _reply(
                    text=rendered.text,
                    action_data=rendered.action_data,
                    persisted=True,
                )
            # DRF-1348 — единственная точка, где ход потерян не потому, что
            # модель плохо ответила, а потому, что до неё не дошли. Канал
            # рисует по этому флагу состояние «AI недоступна» с «Повторить»
            # (макет C01), вместо обещания «отвечу через минуту», которое
            # никто не выполнит: к этому ходу никто не вернётся.
            return _reply(text=get_fallback("ru"), outage=True)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        # DRF-1286 — a forced-tool retry happened inside this pass: two
        # LLM calls were billed and one answer was thrown away. Give the
        # discarded call its own row, then hand the next index to the
        # answer we actually used.
        forced_retry = llm_client.take_forced_retry()
        if forced_retry is not None:
            _record_concierge_metric(
                bot_user=bot_user,
                conversation=conversation,
                trace_id=trace_id,
                message_text=message_text,
                pass_index=llm_call_index,
                outcome=AIRequestMetric.OUTCOME_FALLBACK,
                fallback_triggered=True,
                latency_total_ms=forced_retry.latency_ms,
                dto=SimpleNamespace(
                    tokens_in=forced_retry.prompt_tokens,
                    tokens_out=forced_retry.completion_tokens,
                    latency_ms=forced_retry.latency_ms,
                ),
                llm_client=llm_client,
            )
            llm_call_index += 1
            # Never negative: both readings come from the same monotonic
            # clock, but clamp anyway rather than write a bogus p95 input.
            elapsed_ms = max(0, elapsed_ms - forced_retry.latency_ms)
        _record_concierge_metric(
            bot_user=bot_user,
            conversation=conversation,
            trace_id=trace_id,
            message_text=message_text,
            pass_index=llm_call_index,
            outcome=AIRequestMetric.OUTCOME_SUCCESS,
            latency_total_ms=elapsed_ms,
            dto=dto,
            llm_client=llm_client,
        )

        # DRF-1385 — a pass that ended in a tool call leaves a trace element;
        # a prose pass (action_type is None) leaves none.
        if dto.action_type:
            tool_trace.append(_tool_trace_entry(dto))

        if dto.action_type != ActionType.SHOW_MASTERS:
            break

        args = (dto.action_data or {}).get("arguments", {})
        limit = args.get("limit")
        city = args.get("city") or None
        specialization = args.get("specialization") or None
        # DRF-1312 — the services the turn asked for, model-split. A model
        # that fills `services` but leaves `specialization` empty has still
        # named a service, and treating that as «no criteria» would answer a
        # perfectly clear composite request with «какая услуга нужна?».
        requested = requested_services(args if isinstance(args, dict) else {}, specialization)
        if not specialization and requested:
            specialization = ", ".join(requested)
        # DRF-968 — the second half of the ticket. The model may be answering
        # an EARLIER turn: «Кавитация» was answered with «классический
        # массаж» on the 09.08 pilot. When the person types a service's NAME,
        # that name is what gets searched for — the catalog, not the model
        # and not this line, decides that a name was typed (see
        # ``reground_specialization``, which is deliberately narrow enough
        # that a qualifier like «а можно на дому?» cannot trigger it).
        grounded = reground_specialization(
            message_text=message_text, city=city, specialization=specialization
        )
        if grounded != specialization:
            # ``grounded`` is safe to log and safe to put in ``spec`` below:
            # it is the service's name as the CATALOG spells it (plus a city
            # we serve, in the catalog's spelling) — never the person's turn,
            # so nothing they typed beside the name can reach this line.
            logger.info(
                "orchestrator.concierge.show_masters.regrounded "
                "model_spec=%r said=%r trace=%s pass=%d",
                (specialization or "")[:_MAX_LOGGED_ARG_CHARS],
                (grounded or "")[:_MAX_LOGGED_ARG_CHARS],
                trace_id,
                pass_index,
            )
            specialization = grounded
            # What was SEARCHED travels on, not what the model asked for. The
            # tool-result message of the next pass, the «Показать ещё» ref,
            # the query ref on every card and the «по твоим словам» line all
            # read ``args``; left as the model wrote it, the second pass was
            # told the tool had searched for «массаж» while the cards under it
            # were for the service the person named, and page two of the same
            # list re-ran the model's search instead of this one.
            if isinstance(args, dict):
                args = {**args, "specialization": grounded}
            # The model's split came from the same stale read, so it cannot
            # be trusted to describe this turn either. Dropping it costs the
            # DRF-1312 «а маникюра ни у кого нет» line on this one turn and
            # never states a service the person did not ask for. The turn is
            # a single service name by construction here, so there is no
            # composite request left to half-answer.
            requested = []
        # DRF-2829 — предпочтение мастера. Жёсткое («только Анна») и имя без
        # других критериев отвечаются здесь, детерминированно и без второго
        # прохода: проход модели над пустым результатом и был местом, где
        # «Анны нет» становилось чужими карточками. Мягкое — ниже, поднятием.
        master = str(args.get("master") or "").strip() if isinstance(args, dict) else ""
        if master and (
            master_preference.is_hard(args, message_text)
            or not has_discovery_criteria(city, specialization)
        ):
            rendered = master_preference.hard_reply(
                master, city=city, specialization=specialization
            )
            if tool_trace and isinstance(tool_trace[-1], dict):
                tool_trace[-1]["result"] = "master_preference_hard"
            return _reply(
                text=rendered.text[:_MAX_REPLY_CHARS],
                action_data=rendered.action_data,
                persisted=True,
            )
        if not has_discovery_criteria(city, specialization):
            # Criteria-less call → continue discovery, never the catalogue
            # (BOT-003 §9 / prohibition #22 — see has_discovery_criteria).
            logger.info("orchestrator.concierge.show_masters.no_criteria trace=%s", trace_id)
            rendered = render_no_criteria_clarification()
            return _reply(
                text=rendered.text,
                action_data=rendered.action_data,
                persisted=True,
            )
        # DRF-1532 — a PAGE, not a truncation. ``more_offset`` is the offset
        # of the next one (``None`` when there is none), and it rides into
        # every render below so the «Показать ещё» button can exist. Before
        # this the sixth candidate was never fetched: on «массаж» that was
        # three real people the person could not reach by any means, chosen
        # by surname.
        page_size = min(
            int(limit) if isinstance(limit, int) and limit > 0 else _MAX_MASTER_CARDS,
            _MAX_MASTER_CARDS,
        )
        # +1 row: the extra card is how this learns there IS a next page,
        # without a second COUNT — the idiom ``show_salons`` and the
        # ask-the-service menu already use. ``discover_masters`` stays the
        # call, and stays THIS module's global, because that is the seam every
        # show_masters suite patches.
        cards, more_offset = split_master_page(
            discover_masters(
                city=city,
                specialization=specialization,
                limit=page_size + 1,
                resolve_service=True,
                rotation_seed=rotation_seed(conversation),
                # A service called by its catalog name is answered with the
                # masters who perform it, not with everyone who shares a word
                # with it (pilot 09.11). Unconditional, because «Показать ещё»
                # re-runs this search from ``fetch_master_page`` with the flag
                # on and page two must be cut from the list page one was. The
                # search cuts only when a service is called by the very words
                # of the request, so an ordinary enumeration is left whole.
                named_service_only=True,
            ),
            offset=0,
            limit=page_size,
        )
        if master:
            # DRF-2829 — мягкое предпочтение: названный первым, если он делает
            # то же, что ищется; остальные остаются.
            cards = master_preference.lift_named(
                cards, master, city=city, specialization=specialization, limit=page_size
            )
        # DRF-1312 — which of the requested services the CATALOG can serve.
        # Names come from the model, verdicts come from the catalog: the model
        # is not the authority on what exists (AYLA-DEC-0045 / OD-9).
        available, missing = service_coverage(requested, city=city)
        # DRF-968 asked for the ARGUMENTS, not just the count: the live
        # 09.08 dialogue («Кавитация» answered about классический массаж) had
        # to be diagnosed by inference, because the only evidence a tool call
        # left behind was «count=4». City and specialization are what the
        # model chose to search for, and the difference between them and what
        # the person just typed is the whole of a sticky-intent bug.
        logger.info(
            "orchestrator.concierge.show_masters count=%d missing=%d "
            "city=%r spec=%r trace=%s pass=%d",
            len(cards),
            len(missing),
            (city or "")[:_MAX_LOGGED_ARG_CHARS],
            (specialization or "")[:_MAX_LOGGED_ARG_CHARS],
            trace_id,
            pass_index,
        )
        # DRF-1882 — сколько мастеров нашлось и в каком порядке едет в запись
        # трассы этого вызова: из неё теневой DecisionReadiness строит подпись
        # кандидатов (id мастеров — адреса каталога, не сведения о человеке).
        if tool_trace and isinstance(tool_trace[-1], dict):
            tool_trace[-1]["result_count"] = len(cards)
            tool_trace[-1]["ordered_ids"] = [str(getattr(card, "master_id", "")) for card in cards]
        # DRF-2729 — теневое чтение знания по услуге, которую этот поиск
        # разрешил (``MasterCard.service_id``). Под своим флагом, по умолчанию
        # выключенным; ничего ниже от результата не зависит.
        turn_licence = licence_for_cards(cards, trace_id=trace_id)
        if not cards:
            # DRF-1474 — the fact, written down where it is established. Every
            # branch below that can answer an empty search reads it back, and
            # so does the next turn's system prompt.
            remember_refusal(conversation, specialization=specialization, city=city)
        if cards and missing:
            # Half the request has masters and half has nobody. This is the
            # DRF-1312 turn, and it is answered DETERMINISTICALLY rather than
            # handed to the follow-up pass: the sentence «маникюра у наших
            # мастеров нет» is the whole point of the fix, and a prompt that
            # asks a model to include it is a request, not a guarantee. The
            # renderer states it, then the cards for the half we can serve.
            #
            # The pass is not spent, so this is also cheaper than the prose
            # path it replaces — the model's warmth is worth less here than
            # the user not walking into a salon that cannot do their nails.
            logger.info(
                "orchestrator.concierge.show_masters.partial_coverage "
                "available=%d missing=%d trace=%s",
                len(available),
                len(missing),
                trace_id,
            )
            rendered = _render_master_cards(
                cards[:_MAX_MASTER_CARDS],
                city=city,
                specialization=specialization,
                available_services=available,
                missing_services=missing,
                more_offset=more_offset,
                recap=render_search_recap(
                    message_text, conversation, city=city, specialization=specialization
                ),
            )
            return _reply(
                text=rendered.text,
                action_data=rendered.action_data,
                persisted=True,
            )
        if pass_index >= max_passes:
            # Pass budget exhausted with the model still asking for the tool:
            # the deterministic card render — byte-identical to the
            # pre-DRF-1266 reply. The user sees real data, never silence
            # or a raw tool dump.
            logger.info(
                "orchestrator.concierge.multipass_budget_exhausted trace=%s passes=%d",
                trace_id,
                pass_index,
            )
            rendered = (
                _render_master_cards(
                    cards[:_MAX_MASTER_CARDS],
                    city=city,
                    specialization=specialization,
                    more_offset=more_offset,
                    recap=render_search_recap(
                        message_text, conversation, city=city, specialization=specialization
                    ),
                )
                if cards
                # DRF-1474 — this is the branch the live refusal came out of
                # (worker log 04.09 12:12:15, `multipass_budget_exhausted
                # passes=2` with `count=0`). It used to reach `render_no_match`
                # through an empty card list, which cannot name what we DO
                # have; now it asks for that by name.
                else _render_zero_result(city=city, specialization=specialization)
            )
            return _reply(
                text=rendered.text,
                action_data=rendered.action_data,
                persisted=True,
            )
        pending_cards = cards
        pending_args = args
        pending_more_offset = more_offset
        current_text = _build_tool_result_message(message_text, cards, args, missing=missing)

    if dto.action_type == COMPOSE_PLAN_TOOL:
        # DRF-2885 — свободная просьба составить план. Ответ — карточка
        # каталога, без второго прохода модели: пересказ плана моделью был
        # бы планом, которого каталог не собирал.
        from apps.orchestrator.plan_engine_card import compose_for_request

        plan_result = compose_for_request(
            bot_user=bot_user, conversation=conversation, trace_id=trace_id or ""
        )
        if plan_result is not None and plan_result.reply_text:
            return _reply(
                text=plan_result.reply_text[:_MAX_REPLY_CHARS],
                action_data=plan_result.action_data,
                persisted=True,
            )
        text = (dto.content or "").strip()
        if text:
            return _reply(text=text[:_MAX_REPLY_CHARS], persisted=True)
        return _reply(text=get_not_parsed("ru"), persisted=True)

    if dto.action_type == PLAN_REMOVE_STEP_TOOL:
        # DRF-2885 — «убери шаг» в обсуждении. Ответ — новое предложение
        # каталога с «Сохранить»: изменение показано до сохранения, и
        # сохраняет его нажатие человека, а не ответ модели.
        from apps.orchestrator.plan_engine_card import remove_step_for_request

        raw_args = (dto.action_data or {}).get("arguments", {})
        step_number = raw_args.get("step") if isinstance(raw_args, dict) else None
        removed = remove_step_for_request(
            bot_user=bot_user,
            conversation=conversation,
            trace_id=trace_id or "",
            step_number=step_number,
        )
        if removed is not None and removed.reply_text:
            return _reply(
                text=removed.reply_text[:_MAX_REPLY_CHARS],
                action_data=removed.action_data,
                persisted=True,
            )
        text = (dto.content or "").strip()
        if text:
            return _reply(text=text[:_MAX_REPLY_CHARS], persisted=True)
        return _reply(text=get_not_parsed("ru"), persisted=True)

    if dto.action_type in NUTRITION_TOOL_ACTIONS:
        # DRF-1268 — a nutrition skill selected by the model as a tool.
        # The deterministic reply comes from the skill itself (its own
        # product-approved text + keyboard); no extra LLM pass is spent
        # on rephrasing a log confirmation.
        args = (dto.action_data or {}).get("arguments", {})
        result = execute_nutrition_tool(
            dto.action_type,
            args if isinstance(args, dict) else {},
            bot_user=bot_user,
            conversation=conversation,
            trace_id=trace_id or "",
            # DRF-1542 — реплика человека, а не пересказ модели. Вето
            # health_screening считается по ней: иначе модель проверяет
            # себя собой и всегда соглашается.
            message_text=message_text,
        )
        if result is not None and result.reply_text:
            return _reply(
                text=result.reply_text[:_MAX_REPLY_CHARS],
                action_data=result.action_data,
                persisted=True,
            )
        # Parser refused the phrase the model passed (or the skill
        # declined): fall back to whatever text the model produced
        # alongside the call, else the line that asks for other words.
        #
        # DRF-1489 — NOT an outage. The model was reached, it picked the right
        # tool, and the skill's parser could not read the phrase inside. A
        # «Повторить» button would re-send the same words, the model would
        # pick the same tool with the same arguments, and the parser would
        # refuse them again — a button that loops. The old «отвечу через
        # минуту» was worse: nobody returns to this turn at all.
        #
        # DRF-1754 — исход инструмента едет в трассу. Диалог владельца 12.09:
        # четыре ответа подряд с action_type=health_screening и
        # outcome=success, а на экране «Не разобрала» и «Сейчас проверю» —
        # инструмент отказал, ответом ушла проза рядом с ним, и ни одна
        # строка базы об этом не говорила. Помечается ТА ЖЕ запись трассы
        # (резолвер намерения читает из неё tool/arguments и лишний ключ
        # не замечает), а не новая — иначе он посчитает отказ вторым
        # намерением.
        text = (dto.content or "").strip()
        if tool_trace and isinstance(tool_trace[-1], dict):
            tool_trace[-1]["result"] = "declined_prose" if text else "declined_not_parsed"
        if text:
            return _reply(text=text[:_MAX_REPLY_CHARS], persisted=True)
        return _reply(text=get_not_parsed("ru"), persisted=True)

    if dto.action_type in PERSONAL_TOOL_ACTIONS:
        # DRF-1302/1305 — the person's own diary + memory. Deterministic
        # render, no second model pass: these are the person's own numbers,
        # and a rephrasing pass is a chance for a model to round one.
        args = (dto.action_data or {}).get("arguments", {})
        personal_reply = execute_personal_tool(
            dto.action_type, args if isinstance(args, dict) else {}, bot_user=bot_user
        )
        if personal_reply is not None:
            return _reply(
                text=personal_reply.text,
                action_data=personal_reply.action_data,
                persisted=True,
            )
        # Unreachable (_KNOWN_TOOLS gates dispatch); degrade like its siblings.
        #
        # DRF-1489 — NOT an outage. If this ever fires it is our defect, not
        # the vendor's, and dispatch is deterministic: the same message
        # re-sent lands here again. «Повторить» would spend the person's
        # patience on a guaranteed repeat; «отвечу через минуту» would spend
        # it on a wait with no end.
        text = (dto.content or "").strip()
        if text:
            return _reply(text=text[:_MAX_REPLY_CHARS], persisted=True)
        return _reply(text=get_no_answer("ru"), persisted=True)

    if dto.action_type == CONFIRM_SAID_FACT_TOOL:
        # DRF-1878 — the model asked to confirm a fact the person said before.
        # The question and the buttons are the bot's, not the model's, and the
        # question is opened (DRF-1779) so the tap's label is read as its answer.
        args = (dto.action_data or {}).get("arguments", {})
        key = str(args.get("key") or "") if isinstance(args, dict) else ""
        offer = confirm_offer(bot_user, key)
        if offer is not None:
            open_question(conversation, said_question_id(offer.key), asked_text=offer.question)
            return _reply(text=offer.question, action_data=confirm_keyboard(offer), persisted=True)
        # Nothing to confirm (erased between the prompt and the call, or a key
        # the enum does not have): keep what the model said, never an empty turn.
        text = (dto.content or "").strip()
        if text:
            return _reply(text=text[:_MAX_REPLY_CHARS], persisted=True)
        return _reply(text=get_no_answer("ru"), persisted=True)

    if dto.action_type == START_BOOKING_ACTION:
        # DRF-1354 — the model named a master and asked to book. Resolution
        # + handoff are I/O, so they run HERE, in the wrapper's sync scope,
        # after ``asyncio.run`` has returned — the same rule every other
        # carve-out in this module follows.
        args = (dto.action_data or {}).get("arguments", {})
        booking_reply = _execute_start_booking(
            args if isinstance(args, dict) else {},
            bot_user=bot_user,
            conversation=conversation,
            message_text=message_text,
            trace_id=trace_id,
        )
        if booking_reply is not None:
            # DRF-1385 — the reply comes from the handoff helper, which knows
            # nothing about the trace; attach it at the boundary like every
            # other post-pass return.
            return replace(booking_reply, tool_trace=tuple(tool_trace) or None)
        # The call named nobody (a model that emitted ``start_booking`` with an
        # empty ``master``). Keep whatever it said alongside the call rather
        # than replacing a possibly fine sentence with the generic line.
        #
        # DRF-1489 — NOT an outage: the model answered, it just left out the
        # one argument the tool needs. And the missing datum is known
        # exactly, so the degraded line asks for THAT by name instead of
        # apologising in general or promising a return nobody makes.
        text = (dto.content or "").strip()
        if text:
            return _reply(text=text[:_MAX_REPLY_CHARS], persisted=True)
        return _reply(text=get_booking_needs_name("ru"), persisted=True)

    if dto.action_type in CATALOG_TOOL_ACTIONS:
        # DRF-1304 — salons / services selected by the model as tools. The
        # deterministic reply is rendered from real mirror data (or an honest
        # «нет такого» when the mirror has none); no extra LLM pass is spent
        # rephrasing catalog rows, so the turn's cost does not grow.
        args = (dto.action_data or {}).get("arguments", {})
        catalog_reply = execute_catalog_tool(
            dto.action_type,
            args if isinstance(args, dict) else {},
            # DRF-1355 — what the person could actually have named. The
            # ``salon`` argument is checked against it before the platform
            # answers for a salon (see ``discovery.salon_named_in``).
            said=_conversation_text(conversation, message_text),
            # C-01 — сид ротации услуг. Тот же разговор, что уже сеет
            # ротацию мастеров, чтобы два экрана в одном диалоге не
            # расходились в порядке.
            conversation=conversation,
        )
        if catalog_reply is not None:
            # No re-clamp to _MAX_REPLY_CHARS here: the renderer already bounds
            # this text by the catalog budget, and 600 would cut a real card
            # list mid-word while its chips stayed (see _MAX_CATALOG_REPLY_CHARS).
            return _reply(
                text=catalog_reply.text,
                action_data=catalog_reply.action_data,
                persisted=True,
            )
        # Unknown tool name is unreachable (_KNOWN_TOOLS gates dispatch), but
        # degrade exactly like the personal branch if it ever happens.
        #
        # DRF-1489 — NOT an outage, same reasoning as that branch: a
        # dispatcher defect repeats identically on the next send, so neither
        # the retry button nor the promise line would be honest here.
        text = (dto.content or "").strip()
        if text:
            return _reply(text=text[:_MAX_REPLY_CHARS], persisted=True)
        return _reply(text=get_no_answer("ru"), persisted=True)

    if dto.action_type == ActionType.ASK_CLARIFICATION:
        data = dto.action_data or {}
        question = str(data.get("question") or "").strip()
        if not question:
            # No question text: either _dispatch_tool's internal degrade path
            # (unknown tool / malformed arguments — action_data carries only
            # "reason") or a genuine ask_clarification call with a blank
            # question. Never send an empty clarification.
            #
            # DRF-1489 — NOT an outage, and no longer the same line as an LLM
            # error. The model was reached and it replied; what it replied
            # cannot be shown. Offering «Повторить» for a turn that WAS taken
            # would be the second way of lying, and «отвечу через минуту»
            # was the first.
            return _reply(text=get_no_answer("ru"), persisted=True)
        # DRF-1765 — граница C02 держится ЗДЕСЬ, на опциях модели, а не в
        # рендере: уточнение по материалу каталога (DRF-1531, §29.2) нарочно
        # называет услуги и через этот фильтр не идёт.
        options, _dropped = filter_clarification_options(
            [str(o).strip() for o in (data.get("options") or []) if str(o).strip()]
        )
        rendered = _render_ask_clarification(
            question,
            options,
            data.get("mode"),
            # DRF-1760 — «Не знаю» на free-вопросе модели (макет C02.3).
            offer_dont_know=True,
        )
        # DRF-1779 — вопрос задан: следующая реплика человека — ответ на него.
        open_question(conversation, "ask_clarification", asked_text=str(question))
        return _reply(
            text=rendered.text,
            action_data=rendered.action_data,
            persisted=True,
        )

    text = (dto.content or "").strip()
    if not text:
        # DRF-1489 — the ONE of the six that IS an outage. The model was
        # reached and produced nothing at all: no tool, no prose. There is no
        # answer here to call good or bad — the turn did not happen — and the
        # only remedy is the same message sent again, which is exactly what
        # «Повторить» does. So it joins the unreachable-model case: the
        # channel draws «AI недоступна» from макет C01, and the promise the
        # outage line makes is one the button keeps.
        #
        # Unless this turn is holding real data. A ``show_masters`` pass that
        # ran and then died on an empty follow-up completion still has the
        # cards; rendering them beats any screen, and offering «Повторить»
        # over an answer we already have would be the same lie pointing the
        # other way.
        if pending_cards is not None:
            rendered = _render_pending(
                pending_cards,
                pending_args,
                pending_more_offset,
                recap=render_search_recap(
                    message_text,
                    conversation,
                    city=(pending_args or {}).get("city"),
                    specialization=(pending_args or {}).get("specialization"),
                    shown_services=_shown_services(pending_cards),
                ),
            )
            return _reply(
                text=rendered.text,
                action_data=rendered.action_data,
                persisted=True,
            )
        # Its OWN line, not the llm_error one: «отвечу через минуту» promises
        # a return, and here nothing is coming on its own — what is on offer
        # is another attempt, which is what the button does. Text and button
        # make the same offer (owner's ruling on DRF-1489).
        #
        # In MAX the person does not read this sentence today: the channel
        # substitutes the C01 screen text for every ``outage=True`` reply
        # (``handler.py`` → ``AI_UNAVAILABLE_TEXT``). The button is there and
        # correct; only the wording still comes from the shared screen, and
        # changing that needs a handler this ticket may not touch.
        #
        # ``persisted`` stays False on purpose: the store has nothing worth
        # keeping (the completion was empty), so the channel records its own
        # line — exactly as on the llm_error path above.
        return _reply(text=get_no_answer_retry("ru"), outage=True)
    # DRF-1354 — the multi-pass prose reply carried NO keyboard. DRF-1266
    # feeds the executed ``show_masters`` result back so the model can phrase
    # it warmly, and the deterministic card render — the only thing that ever
    # attached ``cb:discover:book:`` buttons — is skipped on that path. The
    # pilot trace of 24.08 is what that looks like from the outside: a tidy
    # paragraph naming three masters, no buttons under it, and an invitation
    # to let the bot know. The person had nothing to tap, and nothing they
    # could say worked either.
    #
    # Only the KEYBOARD is taken from the renderer; the model keeps the words.
    # Same cards, same callbacks, same order — the tap path is identical to
    # the pre-DRF-1266 reply.
    # DRF-2267 (CD §72) — ответ словами без карточек больше не тупик: под ним
    # следующий шаг и «Меню». Карточки мастеров (ниже) заменяют эти кнопки —
    # у них своя клавиатура с «Записаться».
    from apps.orchestrator.next_steps import (
        discover_button,
        menu_button,
        next_step_action_data,
        salons_button,
    )

    action_data: dict[str, Any] | None = next_step_action_data(
        discover_button(), salons_button(), menu_button()
    )
    reply_text = text[:_MAX_REPLY_CHARS]
    if pending_cards:
        # The model keeps the words — unless the words name a service the
        # search never looked for. Pilot, 09.11: «нашёл мастеров, которые
        # предлагают биоэнергетический массаж» over the result of a search
        # for «массаж», three of whose five masters do not perform it. The
        # cards were an honest answer to the search that ran; the sentence is
        # what made them a false one. See ``cards_prose_guard`` for the rule
        # and for the direction it errs in.
        unverified = unverified_service_words(
            message_text, text, searched=_searched_words(pending_args)
        )
        if unverified:
            logger.info(
                "orchestrator.concierge.prose_names_unsearched_service stems=%s trace=%s",
                ",".join(unverified)[:_MAX_LOGGED_ARG_CHARS],
                trace_id,
            )
            rendered = _render_pending(
                pending_cards,
                pending_args,
                pending_more_offset,
                recap=render_search_recap(
                    message_text,
                    conversation,
                    city=pending_args.get("city"),
                    specialization=pending_args.get("specialization"),
                    shown_services=_shown_services(pending_cards),
                ),
            )
            return _reply(
                text=rendered.text,
                action_data=rendered.action_data,
                persisted=True,
            )
        action_data = _render_master_cards(
            pending_cards[:_MAX_MASTER_CARDS],
            city=pending_args.get("city"),
            specialization=pending_args.get("specialization"),
            more_offset=pending_more_offset,
        ).action_data
        # DRF-1908 — the model keeps the words; the «по твоим словам» line is
        # the last line of text, directly above the cards' keyboard.
        recap = render_search_recap(
            message_text,
            conversation,
            city=pending_args.get("city"),
            specialization=pending_args.get("specialization"),
            shown_services=_shown_services(pending_cards),
        )
        if recap:
            reply_text = f"{text[: _MAX_REPLY_CHARS - len(recap) - 2].rstrip()}\n\n{recap}"
    return _reply(text=reply_text, action_data=action_data, persisted=True)


def generate_direct_show_masters_reply(
    message_text: str,
    *,
    trace_id: str | None = None,
    bot_user: Any = None,
    conversation: Any = None,
) -> DiscoveryReply | None:
    """Deterministic show-masters short-circuit for a general booking request.

    DRF-1102 — the missing 8th branch in the pre-LLM detector chain in
    :mod:`apps.channels.max.handler` (safety → human_handoff → visit-callbacks
    → personal booking lookup → onboarding → discover-callbacks →
    booking-callbacks → **this**). A turn like «запиши меня на массаж» names
    a service/availability signal (:func:`apps.skills.menu.matching.
    looks_like_booking_request`) but isn't any narrower intent above, so it
    used to fall all the way to the concierge LLM — which, advertising only
    ``show_masters`` and told to "ask clarifying questions", had no tool-call
    path that didn't require a full free-text round trip, and would loop
    re-asking instead of ever calling it (root cause per the DRF-1102 audit).

    Skips the LLM when it can: the deterministic path is faster and cheaper,
    and when it hits it is right. Mirrors the per-tenant ``MenuSkill``, which
    already treats the same signal as a last-resort booking catch-all
    (``apps/skills/menu/skill.py``) — this is that same catch-all, applied one
    level up (before the concierge instead of before echo) because the global
    path has no salon-scoped booking skill to hand off to yet; showing masters
    IS the equivalent next step here.

    ### Returning ``None`` (DRF-1283)

    ``None`` means the search matched NOBODY, and the caller must hand the
    turn to the concierge instead of sending anything.

    Zero results is not an answer — it is this layer admitting it could not
    resolve the request. Rendering it as «мастеров пока не нашлось» spends the
    turn on a non-answer and forecloses the one thing that could still rescue
    it. On the live pilot (23.08) «покажи массажистов в пензе» went out in
    66ms as exactly that non-answer, with four massage masters in the salon
    and no model call anywhere in the trace. The search bug behind that
    particular zero is fixed (see ``apps.marketplace.discovery``), but the
    structural point survives its fix: a deterministic matcher will always
    have a tail it cannot phrase, and the model is what that tail is for.

    Handing zero results back to the model was NOT safe when DRF-1102 wrote
    this branch: the concierge was single-pass, so a ``show_masters`` call
    consumed the whole turn and left the model nothing to say over the result
    — which is why it re-asked forever instead of calling the tool. DRF-1266
    (multi-pass, on the pilot since 23.08) removed that constraint: the tool
    result comes back as an ordinary second message and the model speaks over
    it, bounded by ``CONCIERGE_MAX_LLM_PASSES``. The fallback is safe now
    because that landed, not because zero results became less bad.

    The branch itself stays — a hit still answers here, without a model.

    ### Declining a COMPOSITE request (DRF-1312)

    ``None`` also when the turn enumerates two or more services («массаж
    классика, и маникюр»). This branch forwards the RAW turn to the catalog as
    one substring, and since DRF-1283 that substring is OR-matched and ranked
    — so a part nobody offers scores zero and vanishes, and five massage
    masters go out under «Вот мастера, которые могут подойти» as the answer to
    a request half of which cannot be served. That was the live turn of 23.08.

    Answering it here would mean splitting the user's own sentence into
    service names, and the only tools this layer has for that are a literal
    filler list and a separator regex. They are enough to COUNT the parts —
    miscounting costs an LLM call — but not to QUOTE one back as a service we
    do not offer, which is what an honest partial answer has to do. Get that
    wrong and the bot announces that «давай будет несколько» is not on the
    menu: a confident lie, strictly worse than the silence being fixed.

    So the model splits (``show_masters.services``), the catalog rules on each
    part (``service_coverage``), and the concierge renders the partial answer
    deterministically. Same shape as the zero-result decline above: the
    deterministic layer answers what it can be right about and hands over the
    rest.
    """
    started = time.monotonic()
    if not has_discovery_criteria(None, message_text):
        # Same guard as the LLM path: a blank turn carries no criteria, and the
        # unfiltered read behind it is the catalogue fallback canon forbids.
        logger.info("orchestrator.concierge.direct_show_masters.no_criteria trace=%s", trace_id)
        reply = render_no_criteria_clarification()
        _record_direct_metric(
            bot_user=bot_user,
            conversation=conversation,
            trace_id=trace_id,
            message_text=message_text,
            started=started,
            outcome=AIRequestMetric.OUTCOME_FALLBACK,
            fallback_triggered=True,
        )
        return reply
    if not claims_direct_show_masters(message_text):
        # DRF-1328 — the inverted default. This branch answers a turn only
        # when it PARSES as exactly «покажи мастеров по услуге»; anything it
        # cannot account for belongs to the concierge, which has the salon,
        # service, screening and clarification tools this layer does not.
        #
        # The DRF-1312 composite decline is now one clause of that parse
        # (``apps.orchestrator.fast_path``, reason ``composite_request``)
        # rather than a hand-added exception — same outcome, one rule.
        #
        # Checked HERE and not only at the handler gate on purpose: the gate
        # can be bypassed by any future caller, and the decision about who
        # owns the turn must not depend on which door it came through.
        #
        # No metric row, same reason as the zero-result decline below: this
        # path did not answer the inbound message.
        logger.info("orchestrator.concierge.direct_show_masters.not_claimed trace=%s", trace_id)
        return None
    # DRF-1531 — один различающий вопрос вместо сортировки неразличимого
    # (решение владельца §29.2). Стоит ПЕРЕД чтением каталога: ход, который
    # спрашивает, карточек не рисует вовсе.
    #
    # Здесь, а не только на LLM-пути, по той же причине, по которой здесь
    # стоит ``claims_direct_show_masters``: детерминированная ветка отвечает
    # на «покажи мастеров по услуге» сама, и если бы вопрос жил только у
    # соседа, «массаж» получал бы вопрос или список в зависимости от того,
    # какая из двух дверей открылась. Два экрана в один тап друг от друга не
    # должны вести себя по-разному — ровно довод DRF-1539.
    question = clarifying_question(specialization=message_text)
    if question is not None:
        logger.info("orchestrator.concierge.direct_show_masters.clarify trace=%s", trace_id)
        _record_direct_metric(
            bot_user=bot_user,
            conversation=conversation,
            trace_id=trace_id,
            message_text=message_text,
            started=started,
            outcome=AIRequestMetric.OUTCOME_SUCCESS,
        )
        return question
    cards, more_offset = split_master_page(
        discover_masters(
            specialization=message_text,
            limit=_MAX_MASTER_CARDS + 1,
            resolve_service=True,
            rotation_seed=rotation_seed(conversation),
            # Same rule as the model's path, for the reason
            # ``claims_direct_show_masters`` is checked on both: a chip tap
            # must not get a different list depending on the door it took.
            named_service_only=True,
        ),
        offset=0,
        limit=_MAX_MASTER_CARDS,
    )
    logger.info(
        "orchestrator.concierge.direct_show_masters count=%d trace=%s",
        len(cards),
        trace_id,
    )
    if not cards:
        # Decline the turn; the handler routes it to the concierge. No metric
        # row here on purpose — this path did not answer the inbound message,
        # and the concierge writes its own row(s) for the same turn.
        logger.info("orchestrator.concierge.direct_show_masters.empty_to_llm trace=%s", trace_id)
        return None
    _record_direct_metric(
        bot_user=bot_user,
        conversation=conversation,
        trace_id=trace_id,
        message_text=message_text,
        started=started,
        outcome=AIRequestMetric.OUTCOME_SUCCESS,
    )
    return _render_master_cards(
        cards,
        specialization=message_text,
        more_offset=more_offset,
        recap=render_search_recap(
            message_text,
            conversation,
            specialization=message_text,
            shown_services=_shown_services(cards),
        ),
    )


def _record_direct_metric(
    *,
    bot_user: Any,
    conversation: Any,
    trace_id: str | None,
    message_text: str,
    started: float,
    outcome: str,
    fallback_triggered: bool = False,
) -> None:
    """One ``AIRequestMetric`` row for a turn the deterministic branch ANSWERED.

    See :func:`_record_concierge_metric` for why a model-less turn belongs in
    this table at all and why its LLM columns stay NULL rather than zero.

    Skipped without a ``bot_user``: the row's whole value is being countable
    alongside the concierge's rows for the same funnel, and a user-less row
    (only reachable from a direct unit-test call) is noise in that count.
    """
    if bot_user is None:
        return
    _record_concierge_metric(
        bot_user=bot_user,
        conversation=conversation,
        trace_id=trace_id,
        message_text=message_text,
        # No LLM pass happened — NULL, not 0. `llm_pass_index` counts model
        # calls within a turn, and 0 would read as a zeroth call.
        pass_index=None,
        outcome=outcome,
        latency_total_ms=int((time.monotonic() - started) * 1000),
        skill_selected="concierge_direct",
        fallback_triggered=fallback_triggered,
    )
