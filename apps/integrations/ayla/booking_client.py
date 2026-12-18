"""HTTP client for the Ayla canonical booking backend (ADR-0009).

S1 / #1016 — the REST bridge that lets bot-platform read salon catalog/slots
from Ayla and drive the booking lifecycle (create / cancel / reschedule)
*through* Ayla, which owns the canonical booking state. The booking skill
historically talks to YClients directly and mirrors a local ``BookingRequest``;
ADR-0009 makes Ayla the source of record and the local row a mirror
(``RemoteBookingProxy``). This module is the bot-side seam for that migration.

The wire contract is locked (#1027) and the S2 endpoints are merged in Ayla
``dev`` (#193, ``/api/v1/internal/*``). Shapes here are aligned against the
merged serializers:

* catalog ids (``Service.id`` / ``Specialist.id``) are **UUIDs**, surfaced as
  strings on the DTOs (``AylaService.id`` / ``AylaMaster.id``);
* the slots endpoint is **single-day** (``?service_id=<uuid>&date=<YYYY-MM-DD>``)
  and returns bare ISO-8601 datetime strings — :meth:`get_available_dates`
  fans out over a date window because Ayla exposes no range endpoint;
* the create request body is ``{client_id, specialist_id, service_id,
  start_datetime}`` (singular ``service_id``); ``client_id`` is the Ayla user
  UUID the bearer + ``X-External-User-ID`` resolved to.

Auth (per #1016 ground-truth, NOT the nutrition ``X-Service-Token`` model):
``Authorization: Bearer {AYLA_INTERNAL_API_TOKEN}``. Reads (catalog/slots)
authenticate as an internal service (``IsInternalBearer``); writes
(create/cancel/reschedule + ``me/bookings``) additionally carry
``X-External-User-ID: bot:{channel}:{id}`` so Ayla can bind the action to the
consenting client (``IsBotServiceWithVerifiedClient``) and verify the
``TenantUserRelationship`` server-side (ADR-0009 rule 6).
"""

from __future__ import annotations

import email.utils
import hashlib
import logging
import math
import random
import time
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import timedelta, timezone as tz
from typing import Any, Literal, NoReturn, Protocol, runtime_checkable

import httpx
from django.conf import settings
from django.core.cache import cache

from apps.integrations.ayla.url_builder import AylaUrlBuilder
from apps.integrations.ayla.request_id import with_request_id
from apps.integrations.ayla.salon_service_duration import salon_service_duration_field


logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 10.0
# Policy aligned with the platform CR-3 breaker and the nutrition client:
# 5 failures in 60s → 30s cooldown.
CIRCUIT_FAILURE_WINDOW_S = 60.0
CIRCUIT_FAILURE_THRESHOLD = 5
CIRCUIT_OPEN_DURATION_S = 30.0
_BREAKER_NAME = "ayla.booking"
#: DRF-2618 — свой автомат у картинок мастера (фото и портфолио). Картинок на
#: экране десятки, запись — одна: общий автомат давал дешёвой поверхности
#: погасить самую дорогую.
_MEDIA_BREAKER_NAME = "ayla.booking.media"

#: DRF-2627 — автоматы по НАЗНАЧЕНИЮ, а не по методу. До DRF-2627 все 44 пути
#: клиента (кроме картинок, DRF-2618) делили один автомат с записью: серия
#: таймаутов на правке профиля мастера, списке портфолио или публикации
#: открывала автомат ЗАПИСИ и гасила самую дорогую поверхность продукта, а
#: пока он был открыт из-за чтения, запись отказывала по чужой причине.
#: ``booking`` — путь клиента к записи (13 методов), ``read`` — чтения и правки
#: каталога и кабинета мастера (31), медиа — свой (DRF-2618).
_READ_BREAKER_NAME = "ayla.booking.read"

#: Назначение вызова — какой автомат его стережёт. Обязательный параметр
#: ``_request``/``_get_all_rows`` БЕЗ умолчания: новый метод не ляжет молча на
#: чужой автомат — без назначения его не пропустит проверка типов.
Purpose = Literal["booking", "read"]

# DRF-997: bounded retry for transient 429 responses. Retry-After is respected
# up to a cap so a single slow backend header cannot block the worker forever.
# Total synchronous sleep budget per call is RATE_LIMIT_MAX_RETRIES sleeps,
# each capped at RATE_LIMIT_MAX_WAIT_S, currently ≤ 3 s to keep the single-
# threaded pilot consumer responsive.
RATE_LIMIT_MAX_RETRIES = 2
RATE_LIMIT_BACKOFF_BASE_S = 0.05
RATE_LIMIT_MAX_WAIT_S = 1.5

# DRF-997: short-lived cache for slots/dates lookups. TTL is long enough to
# absorb repeated picker renders / re-taps but short enough to keep the
# calendar fresh. Key includes specialist + service + date/window.
SLOT_CACHE_TTL_S = 60
SLOT_CACHE_KEY_PREFIX = "ayla.booking.slots.v1"

# Ayla's internal slots endpoint is single-day; ``get_available_dates`` fans
# out over this many days from today to derive the "which days are free"
# calendar the booking tools expect (S1 decision — no range endpoint exists).
AVAILABLE_DATES_WINDOW_DAYS = 14

# The only two sections ``me/bookings`` accepts (``records_api.py:295-300``);
# anything else is a 400 upstream. Validated here so a typo fails at the call
# site instead of costing a round trip.
_ME_BOOKINGS_SECTIONS = frozenset({"upcoming", "history"})

# S5-LOW2: hard ceiling on the fan-out. ``get_available_dates`` issues one
# HTTP call per day, so an oversized ``window_days`` (caller bug, future
# config drift) would hammer Ayla and stall the user. Clamp defensively.
MAX_AVAILABLE_DATES_WINDOW_DAYS = 31

# DRF-1004: hard ceiling on catalog pagination. A runaway ``next`` chain
# (upstream bug) must not loop forever — hitting the ceiling with pages
# still left is surfaced as ``catalog_incomplete``.
MAX_CATALOG_PAGES = 100


def _fire_breaker_alert(transition: str, failures: int, *, name: str = _BREAKER_NAME) -> None:
    """Borrow the CR-3 Telegram alert path on a breaker state transition.

    Lazy-imports the alert helper and swallows every exception — alerting is
    forensic and must NEVER break the breaker (same contract as the nutrition
    client's ``_fire_breaker_alert``).
    """
    try:
        from apps.orchestrator.llm.telegram_alert import send_breaker_alert

        send_breaker_alert(
            provider=name,
            transition=transition,
            details={"failures": failures},
        )
    except Exception:  # noqa: BLE001 — alerting must NEVER break the breaker
        logger.exception("booking_client.alert_failed transition=%s", transition)


@dataclass
class _Circuit:
    """Tiny in-process circuit breaker. Per-worker, no shared state.

    Identical policy to ``nutrition_client._Circuit`` — kept inline so the
    breaker policy stays consistent across the Ayla integrations package.
    """

    failures: list[float] = field(default_factory=list)
    opened_at: float | None = None
    #: Имя в журнале и тревоге: у записи и у картинок автоматы разные (DRF-2618).
    name: str = _BREAKER_NAME

    def is_open(self, *, now: float) -> bool:
        if self.opened_at is None:
            return False
        if now - self.opened_at >= CIRCUIT_OPEN_DURATION_S:
            failures_before = len(self.failures)
            self.opened_at = None
            self.failures = []
            _fire_breaker_alert("open → closed", failures_before, name=self.name)
            return False
        return True

    def record_failure(self, *, now: float) -> None:
        cutoff = now - CIRCUIT_FAILURE_WINDOW_S
        self.failures = [t for t in self.failures if t >= cutoff]
        self.failures.append(now)
        if len(self.failures) >= CIRCUIT_FAILURE_THRESHOLD and self.opened_at is None:
            self.opened_at = now
            logger.warning(
                "booking_client.circuit_opened breaker=%s failures=%d window_s=%.0f",
                self.name,
                len(self.failures),
                CIRCUIT_FAILURE_WINDOW_S,
            )
            _fire_breaker_alert("closed → open", len(self.failures), name=self.name)

    def record_success(self) -> None:
        self.failures = []
        self.opened_at = None


# ─── errors ──────────────────────────────────────────────────────────────────


class BookingAPIError(Exception):
    """Base for client-visible Ayla booking failures (4xx, malformed JSON)."""


class BookingUnavailableError(BookingAPIError):
    """Ayla is unreachable or the circuit is open — caller shows a fallback.

    5xx / timeout / network / circuit-open. **Trips** the breaker. Exception:
    ``catalog_incomplete`` (DRF-1004) is a data-integrity verdict, not a
    connectivity failure — it is raised without recording a breaker failure.
    """


class BookingRateLimitedError(BookingUnavailableError):
    """429 Too Many Requests after bounded retries — transient, no breaker trip.

    Surfaced to the user as a short "schedule service unavailable" message
    rather than a handoff, and must NOT be confused with "no slots".
    """


class BookingBadRequestError(BookingAPIError):
    """Ayla rejected the request (validation, slot gone, consent missing).

    4xx other than the handled 404s. A business/input error the caller
    surfaces to the user, NOT an outage — does **not** trip the breaker.

    Carries structured ``status_code`` / ``code`` (the wire ``error.code``,
    e.g. C1's ``SUBSCRIPTION_PAST_DUE``) so callers can branch on the
    reason without parsing the message string. Both default to None for
    legacy raise sites.

    ``handoff`` is Ayla's own ``error.details.handoff`` boolean
    (DRF-1614): «somebody will get back to this person». It rides along
    instead of being derived, because deriving it means taking the code
    string apart, and string surgery on a contract breaks silently the
    first time a code is renamed. ``None`` means the field was absent —
    which is not the same as ``False``.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        handoff: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.handoff = handoff
        # DRF-1708: ``error.details`` as Ayla sent it. ``QUOTE_CHANGED``
        # carries ``{field, quoted, applied}`` — the two numbers the
        # person must see (owner package 2, D4: show what was and what
        # became; no silent normalisation). ``None`` = absent on the wire.
        self.details = details


class ScheduleBlockConflictError(BookingBadRequestError):
    """Ayla refused to block a period because live bookings sit in it.

    Separated from a plain 4xx because the caller owes the administrator a
    different answer: the request was valid and permitted, the time simply
    is not free. Retrying changes nothing — somebody has to decide what
    happens to the people already booked, and that decision belongs on a
    surface where a named human is the actor. Not an outage: does **not**
    trip the breaker.
    """


class RepeatIntentUnusableError(BookingAPIError):
    """``repeat-intent`` answered 200 with an id that is not a UUID.

    Upstream defect DRF-1049: the endpoint reads only the marketplace
    ``service_id`` and ignores the salon one, so for a salon booking — every
    booking this bot creates — it returns the literal string ``"None"`` with
    HTTP 200. Raised rather than returned as an empty value so the failure
    cannot be mistaken for "no prefill available"; the caller owes the user a
    graceful alternative, not a dead end. Not an outage: does **not** trip the
    breaker.

    Carries ``field`` (which id was bad) and ``value`` (what arrived) so an
    operator can tell the known DRF-1049 ``"None"`` from any other garbage —
    they are different tickets. Both are ids, never personal data.

    .. warning::

        Going through ``AylaYClientsAdapter``, ``_translate_errors``
        (``provider.py:341-359``) collapses every ``BookingAPIError`` into a
        generic ``YClientsAPIError``, which would make this indistinguishable
        from a transient failure. A caller that needs the graceful-alternative
        branch must catch this **before** the adapter, or the adapter needs its
        own translation arm — a follow-up this transport change leaves alone.
    """

    def __init__(self, field_name: str, *, value: str | None = None) -> None:
        super().__init__(f"repeat_intent_unusable:{field_name}")
        self.field = field_name
        self.value = value


# ─── DTOs ──────────────────────────────────────────────────────────────────
#
# Decoupled from the Ayla wire shape; the booking skill's adapter (provider.py)
# maps these onto the existing ``yclients.client`` DTOs so the eight booking
# tools need no rewrite. Ayla catalog ids are UUIDs → ``id`` fields are ``str``.
# Every DTO keeps ``raw`` for forensic logging / forward-compat fields.


@dataclass(frozen=True)
class AylaService:
    """A bookable service from Ayla's canonical catalog (UUID id)."""

    id: str
    title: str
    # ``None`` = the catalog carries no price for this row (``base_price``
    # is null on ``salon-services``; the price lives on the master×service
    # edge). Not ``0.0``: zero is a price, absence is not (DRF-1727, §103).
    price_min: float | None
    price_max: float | None
    # ``None`` = the catalog resolves no duration for this row. Not ``0``:
    # a zero-second service is a number, absence is not (DRF-2705). The
    # duration a booking actually takes lives on the master×service edge.
    duration_s: int | None
    category_id: str | None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AylaMaster:
    """A specialist who can take bookings (Ayla ``specialist``, UUID id)."""

    id: str
    name: str
    specialization: str
    rating: float
    position: str
    raw: dict[str, Any] = field(default_factory=dict)
    #: DRF-1707 / OD-PILOT-9: метры до точки предложения, как их посчитал
    #: каталог (`tenants.distance`); ``None`` = DISTANCE_UNKNOWN — нет
    #: координаты клиента или у мастера нет подтверждённого места. Бот
    #: расстояние не считает: координаты профиля в зеркале принадлежат
    #: человеку (§9), а не месту оказания услуги.
    distance_meters: int | None = None


@dataclass(frozen=True)
class AylaSlot:
    """A bookable time slot for a specialist on a given date."""

    time: str  # ``HH:MM``
    datetime: str | None  # ISO ``YYYY-MM-DDTHH:MM:SS+ZZ:ZZ`` when Ayla sends one
    duration_s: int | None  # session length in seconds, if known
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AylaBookingRecord:
    """Result of create/reschedule — Ayla's canonical appointment id (UUID)."""

    appointment_id: str
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AylaUserRecord:
    """An existing appointment from ``get_user_appointments`` (me/bookings).

    ``derived_status`` and ``price`` are declared explicitly (rather than left
    to ``raw``) because the customer-facing display policy keys off them:
    DRF-1032 shows only visits that actually happened, and the visit line
    carries the historical price. Reading policy inputs out of ``raw`` hides
    that dependency from anyone reading the display code. Both fields sit at
    the end so existing positional construction keeps working.
    """

    appointment_id: str
    services: list[dict[str, Any]]
    master: dict[str, Any]
    datetime: str
    duration_s: int
    # ``repr=False``: ``get_booking_detail`` puts ``notes``,
    # ``cancellation_reason`` and payment rows in here. Nothing logs the DTO
    # today, but a future ``logger.info("...%s", record)`` would spill all of
    # it verbatim — cheap insurance against a leak nobody meant to write.
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    # Both ``None`` = the field was absent, which is NOT the same as an empty
    # or zero value. Zero is a real price on the payment-free pilot, and a
    # missing ``derived_status`` would silently fail the completed-only filter
    # for every row — indistinguishable from "this customer has no visits"
    # unless the two cases stay separable.
    derived_status: str | None = None
    price: float | None = None


@dataclass(frozen=True)
class AylaBookingPage:
    """One page of ``me/bookings`` — records plus the backend's cursor.

    The cursor is kept because the completed-only display policy filters
    client-side: a page of history may contain cancellations and no-shows, so
    reaching N shown visits can need a second page. That is an internal
    top-up, NOT user-facing pagination (owner decision OD-H3 forbids the
    latter and says nothing about the former).
    """

    records: list[AylaUserRecord]
    next_cursor: str | None = None


@dataclass(frozen=True)
class AylaSpecialistAppointment:
    """What the master's own appointment actions answer (DRF-2785).

    ``acknowledged`` — whether the CURRENT time is acknowledged: a reschedule
    makes an earlier acknowledgement stale. ``recorded`` — only on
    ``acknowledge``: False when the same version was acknowledged already
    (no second event). People are not in the answer by contract — names
    come from the bot's own mirror.
    """

    appointment_id: str
    specialist_id: str
    status: str
    version: int
    start_at: str
    acknowledged: bool
    recorded: bool | None = None


#: The master's actions on their own appointment (DRF-2785), by URL segment.
SPECIALIST_ACTIONS: frozenset[str] = frozenset(
    {"acknowledge", "cancel", "complete", "no-show", "reschedule"}
)


@dataclass(frozen=True)
class AylaAppointmentVersion:
    """The four canonical facts a console needs before acting on a booking.

    Deliberately not a booking card: everything else the salon console
    shows it already has from its own mirror, and this crosses a service
    boundary on every button press.
    """

    id: str
    version: int
    status: str
    start_datetime: str


@dataclass(frozen=True)
class AylaRepeatIntent:
    """Prefill for the «Записаться ещё» CTA (``me/bookings/{id}/repeat-intent/``).

    Historical facts only: the endpoint performs NO eligibility check — it does
    not verify that the service or the specialist is still active, nor that
    they are still linked (verified against ``records_api.py:413-431``). The
    caller must re-validate against current backend state before booking, and
    ``last_price`` must never be used as the price of a new appointment.
    """

    service_id: str
    specialist_id: str
    last_price: float | None
    suggested_slots: list[str]
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AylaReview:
    """A review Ayla stored for a client's own completed visit (DRF-1855)."""

    id: str
    appointment_id: str
    rating: int
    raw: dict[str, Any] = field(default_factory=dict)


# ─── protocol ────────────────────────────────────────────────────────────────


@runtime_checkable
class AylaBookingClient(Protocol):
    """The bot-side seam for canonical booking via Ayla.

    The booking skill's provider-selector (behind ``BOOKING_VIA_AYLA_REST``)
    targets this Protocol; ``FakeAylaBooking`` implements it for tests and
    :class:`AylaBookingHTTPClient` is the production implementation.

    Reads take no ``external_user_id`` — catalog/slots are tenant-public.
    Writes require it so Ayla can bind the action to the consenting client.
    Catalog ids are Ayla UUIDs (strings).
    """

    def get_services(self) -> list[AylaService]: ...

    def get_masters(
        self,
        *,
        specialist_id: str | None = ...,
        lat: float | None = ...,
        lon: float | None = ...,
    ) -> list[AylaMaster]: ...

    def get_available_dates(
        self,
        *,
        specialist_id: str,
        service_id: str,  # #1051: mandatory on the Ayla slots path
        window_days: int = ...,
    ) -> list[str]: ...

    def get_available_times(
        self,
        *,
        specialist_id: str,
        date: str,
        service_id: str,  # #1051: mandatory
    ) -> list[AylaSlot]: ...

    def create_appointment(
        self,
        *,
        external_user_id: str,
        client_id: str,
        specialist_id: str,
        service_id: str,
        start_datetime: str,
        idempotency_key: str | None = ...,
        payment_required: bool = ...,
        quoted_price: str | None = ...,
        quoted_duration_minutes: int | None = ...,
    ) -> AylaBookingRecord: ...

    def cancel_appointment(
        self,
        *,
        external_user_id: str,
        appointment_id: str,
        idempotency_key: str | None = ...,
        specialist_id: str | None = ...,
        service_id: str | None = ...,
        date: str | None = ...,
    ) -> bool: ...

    def reschedule_appointment(
        self,
        *,
        external_user_id: str,
        appointment_id: str,
        new_start_datetime: str,
        expected_version: int | None = ...,
        idempotency_key: str | None = ...,
        specialist_id: str | None = ...,
        service_id: str | None = ...,
        old_date: str | None = ...,
    ) -> AylaBookingRecord: ...

    def get_user_appointments(
        self,
        *,
        external_user_id: str,
    ) -> list[AylaUserRecord]: ...

    def get_specialist_service_edges(
        self,
        *,
        specialist_id: str,
        service_id: str,
    ) -> list[dict[str, Any]]:
        """Active bookable edge rows for ONE (specialist, salon service) pair.

        DRF-1067 widened this Protocol with the narrow read that already
        existed on the concrete client: the quote path needs the edge's own
        ``price`` (what Ayla stamps onto a new appointment) and the catalog
        reads drop it. Raw dicts, not a DTO — the edge payload is a catalog
        row, and the two consumers (quote, repeat) pick single fields off it.
        """

    # NOTE: ``get_appointment_version`` (DRF-1233) is deliberately NOT a
    # member of this Protocol. This seam exists for the booking skill's
    # provider-selector, and the canonical version read belongs to the
    # salon console, which holds a concrete client. Declaring it here
    # would oblige every fake of the booking skill to implement a method
    # that skill never calls — which is exactly what happened when it was
    # first written this way, and what mypy caught.


# ─── wire → DTO mappers ───────────────────────────────────────────────────────


def _unwrap(body: Any) -> Any:
    """Unwrap the ``{"data": ...}`` envelope where present.

    Ayla is inconsistent by design: ``success_response`` wraps in ``{"data"}``
    (create/reschedule, services catalog), while the inherited ``slots`` /
    ``services`` actions return the payload raw. This tolerates both.
    """
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def _as_rows(payload: Any) -> list[dict[str, Any]]:
    """Normalise a list payload — handles raw lists and paginated ``results``."""
    if isinstance(payload, dict) and "results" in payload:
        rows = payload.get("results")
    else:
        rows = payload
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _service_from_wire(d: dict[str, Any]) -> AylaService:
    # DRF-1004: the canonical catalog (``catalog/salon-services/``) exposes the
    # price as ``base_price`` (string); the legacy feed used ``price``. Prefer
    # the canonical field, tolerate the old one. ``is not None`` (not truthiness)
    # so a numeric zero price can't fall through to the legacy field.
    raw_price = d.get("base_price")
    if raw_price is None:
        raw_price = d.get("price")
    # DRF-1727: no price on either field is absence, not a zero-rouble
    # service. A numeric ``"0.00"`` stays ``0.0`` — that one is a real price.
    price = None if raw_price is None or raw_price == "" else float(raw_price)
    # DRF-2705: the resolved salon-level duration when the catalog sends it,
    # the raw one for an older catalog. No usable value is ``None`` — this
    # used to be ``int(... or 0)``, which reported an unknown duration as a
    # zero-second service. Not a positive ``int`` (a string, a float, a
    # bool) is unknown, not coerced — same rule as ``duration_from_edge``.
    dur_min = salon_service_duration_field(d)
    if isinstance(dur_min, bool) or not isinstance(dur_min, int) or dur_min <= 0:
        dur_min = None
    category = d.get("category")
    return AylaService(
        id=str(d.get("id") or ""),
        title=str(d.get("name") or d.get("title") or ""),
        price_min=price,
        price_max=price,
        duration_s=dur_min * 60 if dur_min is not None else None,
        category_id=str(category) if category else None,
        raw=d,
    )


def _distance_meters_from_wire(value: Any) -> int | None:
    """``distance_meters`` с провода: целое или ``None``; всё иное — ``None``.

    Каталог шлёт целое либо ``null`` (DISTANCE_UNKNOWN). Строка, дробь или
    отрицательное число — не «примерно столько», а не-расстояние.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _master_from_wire(d: dict[str, Any]) -> AylaMaster:
    return AylaMaster(
        id=str(d.get("id") or ""),
        name=str(d.get("display_name") or d.get("name") or ""),
        specialization=str(d.get("specialization") or ""),
        rating=float(d.get("rating") or 0.0),
        position=str(d.get("position") or ""),
        raw=d,
        distance_meters=_distance_meters_from_wire(d.get("distance_meters")),
    )


def _slot_from_wire(item: Any) -> AylaSlot:
    """Map one slot entry.

    The merged contract sends bare ISO-8601 local strings
    (``compute_specialist_day_slots`` → ``{"slots": [<iso>, ...]}``); tolerate
    a dict shape too for forward-compat.
    """
    if isinstance(item, dict):
        iso = item.get("datetime")
        dur = item.get("duration_s")
        return AylaSlot(
            time=str(item.get("time") or _iso_hhmm(iso)),
            datetime=iso,
            duration_s=int(dur) if dur is not None else None,
            raw=item,
        )
    iso = str(item)
    return AylaSlot(time=_iso_hhmm(iso), datetime=iso, duration_s=None, raw={"datetime": iso})


def _iso_hhmm(iso: Any) -> str:
    """Extract ``HH:MM`` from an ISO-8601 datetime string, best-effort."""
    if not iso:
        return ""
    text = str(iso)
    if "T" in text and len(text) >= text.index("T") + 6:
        return text[text.index("T") + 1 : text.index("T") + 6]
    return ""


def _iso_date(iso: Any) -> str:
    """Extract ``YYYY-MM-DD`` from an ISO-8601 datetime string, best-effort."""
    if not iso:
        return ""
    text = str(iso)
    if "T" in text:
        return text.split("T", 1)[0]
    return text[:10] if len(text) >= 10 else text


def _parse_price(value: Any) -> float | None:
    """Best-effort price parse, tolerant of number and string.

    The records views build plain dicts and hand them to ``success_response``,
    so DRF's serializers never run and its encoder maps ``Decimal`` → float —
    the wire carries a NUMBER even though the declared schema says string.
    Accept both rather than betting on either. Unparseable → ``None`` (absent),
    never ``0.0``: a silent zero would read as "free" in the UI.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # ``inf``/``nan`` would render as "inf ₽" in a chat message. Unreachable
    # from a ``DecimalField(max_digits=10)`` today, but the cost of the guard
    # is one call and the cost of missing it is a nonsense price.
    return parsed if math.isfinite(parsed) else None


def _user_record_from_wire(d: dict[str, Any]) -> AylaUserRecord:
    start = str(d.get("start_datetime") or d.get("datetime") or "")
    end = str(d.get("end_datetime") or "")
    service = d.get("service") or {}
    specialist = d.get("specialist") or {}
    services = [service] if isinstance(service, dict) and service else list(d.get("services") or [])
    return AylaUserRecord(
        appointment_id=str(d.get("id") or d.get("appointment_id") or ""),
        services=services,
        master=specialist if isinstance(specialist, dict) else {},
        datetime=start,
        duration_s=_duration_s(start, end),
        raw=d,
        derived_status=(str(raw_status) if (raw_status := d.get("derived_status")) else None),
        price=_parse_price(d.get("price")),
    )


def _duration_s(start_iso: str, end_iso: str) -> int:
    """Best-effort duration in seconds between two ISO-8601 datetimes."""
    from django.utils.dateparse import parse_datetime

    if not start_iso or not end_iso:
        return 0
    start = parse_datetime(start_iso)
    end = parse_datetime(end_iso)
    if start is None or end is None:
        return 0
    return max(int((end - start).total_seconds()), 0)


# ─── HTTP implementation ──────────────────────────────────────────────────────


class AylaBookingHTTPClient:
    """Production client for the Ayla booking bridge (#1016).

    Sync ``httpx`` — the booking skill calls it synchronously through the
    provider adapter. An optional ``transport`` makes the wire fakeable in
    tests (``httpx.MockTransport``). The inline circuit breaker + singleton
    lifecycle match the nutrition client.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("AYLA_BASE_URL is empty — booking client cannot start")
        if not api_token:
            raise ValueError("AYLA_INTERNAL_API_TOKEN is empty — booking client cannot start")
        # Single URL seam (#1049): the builder owns host-only validation + the
        # ``/api/v1`` prefix so this client never hand-builds an f-string URL.
        self._urls = AylaUrlBuilder(base_url)
        self._base_url = self._urls.origin
        self._token = api_token
        self._timeout_s = timeout_s
        self._transport = transport
        #: Автомат ЗАПИСИ (DRF-2627): только путь клиента к записи.
        self._circuit = _Circuit()
        #: Автомат чтений и правок каталога и кабинета мастера (DRF-2627): их
        #: таймауты не открывают автомат записи и его состояния не читают.
        self._read_circuit = _Circuit(name=_READ_BREAKER_NAME)
        #: Каким автоматом ``_request`` пропустил ответ: 5xx и успех засчитывают
        #: ``_fail_status``/``_ok`` уже ПОСЛЕ ``_request``, и назначения вызова
        #: они не знают. Слабые ключи — ответ не живёт дольше разбора.
        self._circuit_of: weakref.WeakKeyDictionary[httpx.Response, _Circuit] = (
            weakref.WeakKeyDictionary()
        )
        # DRF-2618 — картинки мастера ходят мимо ``_circuit``: их таймауты и 5xx
        # не открывают автомат записи (см. ``specialist_media_file``).
        self._media_circuit = _Circuit(name=_MEDIA_BREAKER_NAME)
        # CR-SF1: one persistent httpx.Client reused across calls so the
        # ``get_available_dates`` fan-out (one request per day) shares a
        # connection pool instead of building/tearing one client per HTTP
        # call. The client is a singleton (``get_ayla_booking_client``), so
        # the pool lives for the process lifetime.
        self._http: httpx.Client | None = None

    def _breaker(self, purpose: Purpose) -> _Circuit:
        """Автомат по назначению вызова — единственное место выбора (DRF-2627)."""
        return self._circuit if purpose == "booking" else self._read_circuit

    def _client(self) -> httpx.Client:
        """Lazily build + reuse the connection-pooled HTTP client (CR-SF1)."""
        if self._http is None or self._http.is_closed:
            self._http = httpx.Client(timeout=self._timeout_s, transport=self._transport)
        return self._http

    def close(self) -> None:
        """Close the pooled client. Optional — for tests / graceful shutdown."""
        if self._http is not None and not self._http.is_closed:
            self._http.close()
        self._http = None

    def _headers(self, *, external_user_id: str | None = None) -> dict[str, str]:
        """Build auth headers per #1016.

        Bearer for every call (``IsInternalBearer``); ``X-External-User-ID``
        added for writes / ``me`` reads so Ayla binds the action to the
        consenting client (``IsBotServiceWithVerifiedClient``).
        """
        headers = with_request_id(
            {
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )
        if external_user_id is not None:
            headers["X-External-User-ID"] = external_user_id
        return headers

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        external_user_id: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        files: dict[str, Any] | None = None,
        purpose: Purpose,
    ) -> httpx.Response:
        """Issue one request through the breaker. Maps network/timeout to
        :class:`BookingUnavailableError`; 429 is retried with backoff.

        Status handling for non-429 responses is the caller's.

        .. note::

            The bounded 429 retry uses ``time.sleep``, which blocks the
            calling thread. This client is synchronous and is invoked from
            async skill code, so the sleep blocks the caller's coroutine
            for up to :data:`RATE_LIMIT_MAX_WAIT_S` s per attempt. The total
            synchronous sleep budget is ≤{RATE_LIMIT_MAX_RETRIES * RATE_LIMIT_MAX_WAIT_S:.1f} s
            ({RATE_LIMIT_MAX_RETRIES} retries × {RATE_LIMIT_MAX_WAIT_S} s cap), which keeps the
            single-threaded pilot consumer responsive. The proper long-term fix
            is to make the client async or run it in a thread pool; that
            refactor is out of scope for DRF-997.
        """
        now = time.monotonic()
        circuit = self._breaker(purpose)
        if circuit.is_open(now=now):
            raise BookingUnavailableError(
                "circuit_open" if purpose == "booking" else "read_circuit_open"
            )

        url = self._urls.build(f"internal/{endpoint.lstrip('/')}")
        headers = self._headers(external_user_id=external_user_id)
        if files is not None:
            # DRF-1813: multipart — границу ставит httpx; навязанный JSON-тип
            # сделал бы тело неразборчивым для каталога.
            headers.pop("Content-Type", None)
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key

        try:
            http = self._client()
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            # Client construction only touches local state; treat as network.
            circuit.record_failure(now=now)
            logger.warning("booking_client.%s.network err=%s", endpoint, type(exc).__name__)
            raise BookingUnavailableError(f"network: {type(exc).__name__}") from exc

        for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
            try:
                resp = http.request(
                    method, url, headers=headers, params=params, json=json_body, files=files
                )
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                circuit.record_failure(now=now)
                logger.warning("booking_client.%s.network err=%s", endpoint, type(exc).__name__)
                raise BookingUnavailableError(f"network: {type(exc).__name__}") from exc

            if resp.status_code != 429:
                self._circuit_of[resp] = circuit
                return resp

            retry_after = _parse_retry_after(resp.headers.get("retry-after"))
            wait = max(retry_after, RATE_LIMIT_BACKOFF_BASE_S * (2**attempt))
            wait = min(wait, RATE_LIMIT_MAX_WAIT_S)
            # DRF-997: jitter the exponential backoff so concurrent workers do
            # not stampede the backend the moment Retry-After / cap expires.
            wait = random.uniform(0.75, 1.0) * wait
            logger.warning(
                "booking_client.429 attempt=%d/%d retry_after=%.2f wait=%.2f endpoint=%s",
                attempt,
                RATE_LIMIT_MAX_RETRIES,
                retry_after,
                wait,
                endpoint,
            )
            if attempt < RATE_LIMIT_MAX_RETRIES and wait:
                # Sync sleep — blocks the caller's thread/coroutine. See the
                # method docstring for the async-refactor caveat.
                time.sleep(wait)

        # All retries consumed — surface as transient unavailability without
        # opening the breaker. The provider layer maps this to a user-facing
        # "schedule service unavailable" message instead of a handoff.
        raise BookingRateLimitedError(f"rate_limited_{resp.status_code}")

    def _fail_status(self, resp: httpx.Response, *, now: float) -> NoReturn:
        """Map a non-success status to an error (CR-SF2 — single source).

        5xx → :class:`BookingUnavailableError` (trips the breaker); any other
        (4xx) → :class:`BookingBadRequestError` (no trip). Shared by
        :meth:`_ok` and :meth:`cancel_appointment` so the mapping can't drift.
        """
        circuit = self._circuit_of_response(resp)
        if resp.status_code >= 500:
            circuit.record_failure(now=now)
            logger.warning("booking_client.5xx status=%d", resp.status_code)
            raise BookingUnavailableError(f"http_{resp.status_code}")
        # Structured status_code/code ride along (dev C1 — the provider
        # maps 409 SUBSCRIPTION_PAST_DUE to the neutral
        # specialist_unavailable surface without string-parsing).
        raise BookingBadRequestError(
            f"http_{resp.status_code}_{_err_code(resp)}",
            status_code=resp.status_code,
            code=_err_code(resp),
            handoff=_err_handoff(resp),
            details=_err_details(resp),
        )

    def _circuit_of_response(self, resp: httpx.Response) -> _Circuit:
        """Автомат, которым ``_request`` пропустил ответ (DRF-2627). Ответ не
        из ``_request`` — автомат записи: прежнее поведение, а не догадка."""
        return self._circuit_of.get(resp, self._circuit)

    def _ok(self, resp: httpx.Response, *, success: tuple[int, ...] = (200, 201)) -> Any:
        """Validate status + unwrap the body. Maps 5xx→Unavailable (trips),
        4xx→BadRequest (no trip). A successful status with unparseable JSON
        is treated as unavailable so it can never be silently read as "empty".
        """
        circuit = self._circuit_of_response(resp)
        now = time.monotonic()
        if resp.status_code in success:
            circuit.record_success()
            try:
                return _unwrap(resp.json())
            except ValueError as exc:
                logger.warning("booking_client.malformed_json status=%d", resp.status_code)
                raise BookingUnavailableError("malformed_response") from exc
        self._fail_status(resp, now=now)

    # ── reads ────────────────────────────────────────────────────────────────

    def get_services(self) -> list[AylaService]:
        """The tenant's whole active service catalog (DRF-1004).

        The legacy ``services/`` feed is dead upstream (legacy ``Service``
        queryset is globally empty); the live catalog is
        ``catalog/salon-services/``. The read is scoped by the active
        tenant — a call without tenant scope is an error, not an empty
        catalog.

        Whole-catalog on purpose (DRF-1019). This used to take a
        ``specialist_id`` that fetched the tenant's bookable edges as a
        SECOND full page-walk and intersected the two lists in memory. No
        caller ever passed it: the bot's single call site
        (``apps/skills/booking/skill.py``) wants the whole catalog, because
        it builds the service-id allow-set and the name lookup for the whole
        dialog. The branch was removed rather than wired up, because both
        readers that genuinely need "what does this master do" are already
        cheaper than it was:

        * one (specialist, service) pair → :meth:`get_specialist_service_edges`
          — a single narrow request that also keeps the edge ``price``;
        * a master's whole roster → the local ``catalog.MasterService``
          mirror, joined in SQL (``apps/orchestrator/handoff.py``), no HTTP
          at all.
        """
        tenant_id = _require_tenant_id()
        rows = self._get_all_rows(
            "catalog/salon-services/",
            params={"tenant": tenant_id, "is_active": "true"},
            purpose="booking",
        )
        return [_service_from_wire(r) for r in rows]

    def _get_all_rows(
        self, endpoint: str, *, params: dict[str, Any], purpose: Purpose
    ) -> list[dict[str, Any]]:
        """Walk a paginated DRF list endpoint to completion.

        Never returns a partial catalog silently: when the envelope advertises
        ``count``, a mismatch with the collected rows raises
        :class:`BookingUnavailableError` (DRF-1004 — a truncated catalog reads
        downstream as spurious ``unknown_service`` on ``pick_slot``, the exact
        defect class being fixed).
        """
        rows: list[dict[str, Any]] = []
        advertised: int | None = None
        page = 1
        for _ in range(MAX_CATALOG_PAGES):
            payload = self._ok(
                self._request("GET", endpoint, params={**params, "page": page}, purpose=purpose)
            )
            if not (isinstance(payload, dict) and "results" in payload):
                # Non-paginated payload (raw list) — nothing to walk.
                return _as_rows(payload)
            batch = [r for r in payload.get("results") or [] if isinstance(r, dict)]
            if advertised is None:
                count = payload.get("count")
                try:
                    advertised = int(count) if count is not None else None
                except (TypeError, ValueError):
                    advertised = None
            rows.extend(batch)
            if not payload.get("next") or not batch:
                break
            page += 1
        else:
            # Page ceiling hit with ``next`` still set — treat as incomplete.
            raise BookingUnavailableError("catalog_incomplete")
        if advertised is not None and advertised != len(rows):
            logger.warning(
                "booking_client.catalog_incomplete endpoint=%s advertised=%d collected=%d",
                endpoint,
                advertised,
                len(rows),
            )
            raise BookingUnavailableError("catalog_incomplete")
        return rows

    def get_masters(
        self,
        *,
        specialist_id: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
    ) -> list[AylaMaster]:
        """One specialist by id, or the ACTIVE TENANT's whole roster (DRF-1473).

        ``lat``/``lon`` (DRF-1707): одноразовые координаты клиента, только
        для этого запроса — каталог считает по ним ``distance_meters`` до
        точки предложения. Здесь они не сохраняются и не пишутся в журнал
        (решение владельца D3: координаты не хранятся).

        DRF-2755 / DRF-2762: ветка одного мастера тоже передаёт координаты —
        раньше она их молча роняла, и карточка мастера не могла получить
        расстояние, хотя каталог отвечает им и на ``specialists/{id}/``.

        The roster read is the origin of the pilot's «Контекст записи
        устарел» dead-end. ``internal/specialists/`` is a paginated DRF list
        (page size 20 on the pilot contour, 31 specialists on the feed) and
        this method used to read page ONE and stop. The booking skill builds
        its ``allowed_master_ids`` allow-set from exactly this list, so every
        specialist past row 20 was invisible to the guard: the flow drew
        their cards, drew their dates, drew their free slots — and then
        refused the slot tap as unknown. Live evidence 04.09.2026: «Сазонова
        Инна» (``d66b5a6f…``) and «SPAtrium» (``2398e6b9…``) are both on
        page 2; the refusal logged ``allowed=[…]`` with exactly 20 ids.

        Two changes, and the second is why the first is cheap:

        * the walk is now :meth:`_get_all_rows`, the same reader
          ``get_services`` uses — so a partial page-walk raises
          ``catalog_incomplete`` (a handoff) instead of silently shrinking
          the allow-set into a lie about the user's context;
        * the walk is scoped to the active tenant. Unscoped, the feed mixes
          every tenant's specialists into one list, which is both the reason
          the page filled up and a false ownership check: the skill
          documents this lookup as «tenant-scoped, so this is also the
          tenant-ownership check» (``_handle_pick_slot_callback``) and it
          was not. ``get_services`` has always scoped its read this way.
        """
        geo: dict[str, Any] = {}
        if lat is not None and lon is not None:
            geo = {"lat": f"{lat:.6f}", "lon": f"{lon:.6f}"}
        if specialist_id:
            resp = self._request(
                "GET", f"specialists/{specialist_id}/", params=geo or None, purpose="booking"
            )
            payload = self._ok(resp)
            return [_master_from_wire(payload)] if isinstance(payload, dict) and payload else []
        tenant_id = _require_tenant_id()
        params: dict[str, Any] = {"tenant": tenant_id, **geo}
        rows = self._get_all_rows("specialists/", params=params, purpose="booking")
        return [_master_from_wire(r) for r in rows]

    def get_available_times(
        self,
        *,
        specialist_id: str,
        date: str,
        service_id: str,
    ) -> list[AylaSlot]:
        # #1051: Ayla's slots action REQUIRES service_id — without it the
        # endpoint returns 400 MISSING_PARAM. Fail fast with a clear, non-
        # retryable error (BookingBadRequestError → YClientsAPIError) BEFORE the
        # HTTP call, so a service-less query never hits the wire (and, via the
        # get_available_dates fan-out, never repeats per day). NOTE: whether the
        # Ayla booking flow guarantees service-before-slots or needs a
        # service-less fallback is decided in #1016 — this guard only makes the
        # service-less case fail cleanly, it does not itself order the flow.
        if not service_id:
            raise BookingBadRequestError("service_id_required")

        cache_key = _slots_cache_key(specialist_id, service_id, date)
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        params: dict[str, Any] = {"date": date, "service_id": service_id}
        resp = self._request(
            "GET", f"specialists/{specialist_id}/slots/", params=params, purpose="booking"
        )
        payload = self._ok(resp)
        slots = payload.get("slots") if isinstance(payload, dict) else payload
        result = [_slot_from_wire(s) for s in slots] if isinstance(slots, list) else []
        cache.set(cache_key, result, SLOT_CACHE_TTL_S)
        return result

    def get_available_dates(
        self,
        *,
        specialist_id: str,
        service_id: str,
        window_days: int = AVAILABLE_DATES_WINDOW_DAYS,
    ) -> list[str]:
        """Derive the free-day calendar by fanning out over a date window.

        Ayla exposes no range endpoint; the single-day ``slots`` action is
        called per day and days with at least one slot are returned. The S2
        slot cache keeps the fan-out cheap.

        #1051: ``service_id`` is REQUIRED — validated once up front so a
        service-less request fails immediately (one clear BookingBadRequestError,
        zero HTTP) rather than entering the per-day fan-out loop at all.

        DRF-997: failures during the fan-out are propagated instead of being
        silently dropped from the calendar (no "error day" == "busy day").
        """
        if not service_id:
            raise BookingBadRequestError("service_id_required")

        cache_key = _dates_cache_key(specialist_id, service_id, window_days)
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        today = date_cls.today()
        out: list[str] = []
        clamped_window = min(max(window_days, 0), MAX_AVAILABLE_DATES_WINDOW_DAYS)
        for offset in range(clamped_window):
            day = (today + timedelta(days=offset)).isoformat()
            # get_available_times is cached; any failure raises and stops the
            # fan-out so we never present a partial/error result as "no slots".
            times = self.get_available_times(
                specialist_id=specialist_id, date=day, service_id=service_id
            )
            if times:
                out.append(day)
        cache.set(cache_key, out, SLOT_CACHE_TTL_S)
        return out

    # ── writes ───────────────────────────────────────────────────────────────

    def create_appointment(
        self,
        *,
        external_user_id: str,
        client_id: str,
        specialist_id: str,
        service_id: str,
        start_datetime: str,
        idempotency_key: str | None = None,
        payment_required: bool = True,
        quoted_price: str | None = None,
        quoted_duration_minutes: int | None = None,
        provenance: dict[str, Any] | None = None,
        consent: dict[str, str] | None = None,
    ) -> AylaBookingRecord:
        # AMD-002 (D6): payment_required=false → запись без предоплаты,
        # Ayla подтверждает сразу (CONFIRMED + booking.confirmed), Payment
        # не создаётся. default true — обратная совместимость контракта.
        body: dict[str, Any] = {
            "client_id": client_id,
            "specialist_id": specialist_id,
            "service_id": service_id,
            "start_datetime": start_datetime,
            "payment_required": payment_required,
        }
        # DRF-1708: what the person SAW rides to the create; Ayla compares
        # it with what would apply inside the transaction and refuses with
        # 409 QUOTE_CHANGED on a mismatch. Absent = the old contract (no
        # comparison) — callers that never quoted are untouched.
        if quoted_price is not None:
            body["quoted_price"] = quoted_price
        if quoted_duration_minutes is not None:
            body["quoted_duration_minutes"] = quoted_duration_minutes
        # DRF-2885 — запись от шага плана. ``provenance`` несёт, от какого
        # шага запись и при каком состоянии безопасности человек действовал;
        # каталог по нему сам проверяет допуск шага и связывает запись с шагом
        # в той же операции. ``consent`` — основание обработки (DRF-2967),
        # рядом с блоком, не внутри него. Без блока — прежний вызов.
        if provenance is not None:
            body["provenance"] = provenance
        if consent is not None:
            body["consent"] = consent
        # GH #2499: ключ вызывающих собран из содержания намерения (человек,
        # мастер, услуга, время), а каталог ищет запись по ключу без срока
        # давности и без оглядки на статус. «Записался → отменил → записался
        # туда же» возвращал первую запись, уже отменённую, и её объявляли
        # созданной. Запись в конечном статусе только что созданной не бывает:
        # такой ответ значит «ключ потрачен». Тогда создание повторяется с
        # ключом, выведенным из прежнего и из вернувшейся записи, — повтор
        # всей операции пройдёт ту же цепочку и получит ту же новую запись.
        key = idempotency_key
        for _ in range(CREATE_KEY_CHAIN_LIMIT):
            resp = self._request(
                "POST",
                "appointments/",
                external_user_id=external_user_id,
                json_body=body,
                idempotency_key=key,
                purpose="booking",
            )
            data = self._ok(resp, success=(200, 201))
            spent_id = _spent_appointment_id(data) if key else None
            if spent_id is None or not key:
                break
            logger.info(
                "booking_client.create.key_spent appointment=%s status=%s",
                spent_id,
                data.get("status"),
            )
            key = _next_create_key(key, spent_id)
        else:
            # Столько раз отменённая запись на одно и то же — не то, что можно
            # молча объявить созданным. Отказ: ни записи, ни «записал».
            logger.error("booking_client.create.key_chain_exhausted")
            raise BookingAPIError("create_key_chain_exhausted")
        # DRF-997: a successful write may consume the slot we cached, so
        # drop the affected date(s) from the short-lived slot/dates cache.
        _invalidate_slot_date_caches(
            specialist_id=specialist_id,
            service_id=service_id,
            dates=[_iso_date(start_datetime)],
            window_days=AVAILABLE_DATES_WINDOW_DAYS,
        )
        return AylaBookingRecord(
            appointment_id=str(data.get("id") or "") if isinstance(data, dict) else "",
            raw=data if isinstance(data, dict) else {},
        )

    def cancel_appointment(
        self,
        *,
        external_user_id: str,
        appointment_id: str,
        idempotency_key: str | None = None,
        specialist_id: str | None = None,
        service_id: str | None = None,
        date: str | None = None,
    ) -> bool:
        resp = self._request(
            "POST",
            f"appointments/{appointment_id}/cancel/",
            external_user_id=external_user_id,
            json_body={},
            idempotency_key=idempotency_key,
            purpose="booking",
        )
        now = time.monotonic()
        if resp.status_code in (200, 204):
            self._circuit.record_success()
            succeeded = True
        elif resp.status_code == 404:
            # Already gone — idempotent from the caller's perspective.
            self._circuit.record_success()
            succeeded = False
        else:
            self._fail_status(resp, now=now)

        # DRF-997: the cancelled slot is free again; invalidate it when the
        # caller supplies enough context to build the cache key.
        if specialist_id and service_id and date:
            _invalidate_slot_date_caches(
                specialist_id=specialist_id,
                service_id=service_id,
                dates=[date],
                window_days=AVAILABLE_DATES_WINDOW_DAYS,
            )
        return succeeded

    def reschedule_appointment(
        self,
        *,
        external_user_id: str,
        appointment_id: str,
        new_start_datetime: str,
        expected_version: int | None = None,
        idempotency_key: str | None = None,
        specialist_id: str | None = None,
        service_id: str | None = None,
        old_date: str | None = None,
    ) -> AylaBookingRecord:
        json_body: dict[str, Any] = {"new_start_datetime": new_start_datetime}
        if expected_version is not None:
            json_body["expected_version"] = expected_version
        resp = self._request(
            "POST",
            f"appointments/{appointment_id}/reschedule/",
            external_user_id=external_user_id,
            json_body=json_body,
            idempotency_key=idempotency_key,
            purpose="booking",
        )
        data = self._ok(resp, success=(200, 201))
        # DRF-997: both the old and new dates may have changed occupancy.
        if specialist_id and service_id:
            dates = {d for d in (_iso_date(new_start_datetime), old_date) if d}
            _invalidate_slot_date_caches(
                specialist_id=specialist_id,
                service_id=service_id,
                dates=sorted(dates),
                window_days=AVAILABLE_DATES_WINDOW_DAYS,
            )
        # Native reschedule preserves the canonical appointment id; fall back
        # to the id we moved if the body omits it.
        return AylaBookingRecord(
            appointment_id=str(data.get("id") or appointment_id)
            if isinstance(data, dict)
            else appointment_id,
            raw=data if isinstance(data, dict) else {},
        )

    def create_specialist_time_off(
        self,
        *,
        specialist_id: str,
        tenant_id: str,
        start_at: str,
        end_at: str,
        reason: str = "",
        external_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Block a specialist's time in Ayla (DRF-1062).

        Ayla owns the schedule, so an approved day-off has to land there:
        written into the bot's own store it would change nothing a
        customer can see, while telling the administrator it worked.

        ``tenant_id`` is mandatory — the route treats it as a claim and
        404s if the specialist does not belong to it, so a leaked bearer
        cannot block time across tenants by iterating specialist ids.

        Raises :class:`ScheduleBlockConflictError` when live bookings
        overlap the period, which is a decision for a human rather than a
        retry: somebody is booked into the time being closed.
        """
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/time-off/",
            json_body={
                "tenant_id": tenant_id,
                "start_at": start_at,
                "end_at": end_at,
                "reason": reason,
            },
            # §117, attribution. Закрытие графика — операция с последствиями,
            # и она обязана быть приписана человеку: три остальные записи
            # этого клиента (создание, отмена, перенос) человека несут, эта
            # была единственной без него.
            external_user_id=external_user_id,
            purpose="read",
        )
        if resp.status_code == 409:
            # Distinct from a generic 4xx: the request was well-formed and
            # the caller is allowed — the time simply is not free.
            raise ScheduleBlockConflictError("has_active_appointments")
        return self._ok(resp, success=(200, 201))

    # ── DRF-1816 (M24): the master's own weekly hours, written by the master ─

    def get_working_hours(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/working-hours/`` — the subject's
        own weekly template (7 rows) plus the profile ``timezone``.

        ``external_user_id`` names the SUBJECT, not an administrator: the
        route is guarded by the catalog's subject check (DRF-1815) — the
        profile in the URL must be the caller's own. A master whose bot
        identity is not yet linked in the catalog gets 403 there, and it
        surfaces here as :class:`BookingBadRequestError` with status 403.
        """
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/working-hours/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def put_working_hours(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        schedule: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """``PUT internal/specialists/{id}/working-hours/`` — replace all 7 days.

        The catalog validates (``start < end``, break inside the shift, all
        seven days) and refuses to shrink over live bookings with 409
        ``HAS_ACTIVE_APPOINTMENTS`` — raised here as
        :class:`ScheduleBlockConflictError`, the same class the time-off
        write uses for the same situation. The response is the catalog's
        readback of what it stored, not an echo of the request.
        """
        resp = self._request(
            "PUT",
            f"specialists/{specialist_id}/working-hours/",
            json_body={"schedule": schedule},
            external_user_id=external_user_id,
            purpose="read",
        )
        if resp.status_code == 409:
            raise ScheduleBlockConflictError("has_active_appointments")
        return self._ok(resp, success=(200,))

    # ── DRF-2254: вид тенанта — единственный источник «чьё место и кто ведёт услуги»

    def get_tenant_kind(
        self,
        *,
        tenant_id: Any,
        timeout: httpx.Timeout | float | None = None,
        feeds_circuit: bool = True,
    ) -> str | None:
        """``GET internal/tenants/{id}/kind/`` — ``salon`` | ``solo`` каталога.

        ``None`` — тенанта в каталоге нет (404). ``timeout`` — свой таймаут
        вызова (``httpx.Timeout`` с долями фаз или число — на КАЖДУЮ фазу);
        ``feeds_circuit=False`` — ТАЙМАУТ этого вызова не пишется в автомат.
        После DRF-2627 вызов стережёт автомат ЧТЕНИЙ (``ayla.booking.read``),
        и первая причина флага — «не открывать breaker для всей брони» —
        снята разводом. Вторая остаётся: единственный вызывающий (``/me``,
        ``identity.services.workspace_kind``) ставит НАРОЧНО короткий таймаут
        (read 1 с, connect 0,5 с), и его таймаут говорит о нетерпении пробы, а
        не о болезни каталога. Без флага медленный, но живой каталог открывал
        бы автомат чтений и на 30 с гасил профиль, портфолио и публикацию
        мастера. Прочие сетевые отказы и 5xx считаются как обычно.

        Raises:
            BookingUnavailableError: circuit / таймаут / сеть / 5xx.
            BookingBadRequestError: прочие 4xx.
        """
        now = time.monotonic()
        if self._read_circuit.is_open(now=now):
            raise BookingUnavailableError("read_circuit_open")

        url = self._urls.build(f"internal/tenants/{tenant_id}/kind/")
        per_call = self._timeout_s if timeout is None else timeout
        try:
            resp = self._client().get(url, headers=self._headers(), timeout=per_call)
        except httpx.TimeoutException as exc:
            if feeds_circuit:
                self._read_circuit.record_failure(now=now)
            raise BookingUnavailableError(f"network: {type(exc).__name__}") from exc
        except httpx.NetworkError as exc:
            self._read_circuit.record_failure(now=now)
            raise BookingUnavailableError(f"network: {type(exc).__name__}") from exc

        if resp.status_code == 404:
            return None
        data = self._ok(resp, success=(200,))
        kind = data.get("kind") if isinstance(data, dict) else None
        return kind if isinstance(kind, str) else None

    # ── DRF-1811 (M19): место работы соло-мастера — прокси к M11 (#502) и M12 (#476)

    def get_service_locations(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/service-locations/`` — своё место и зоны.

        Субъект — мастер (как у часов): профиль в URL обязан быть его
        собственным, иначе каталог отвечает 403 → :class:`BookingBadRequestError`.
        Ответ — ``{specialist_id, city, places[], areas[]}`` каталога как есть.
        """
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/service-locations/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def create_service_location(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        """``POST internal/specialists/{id}/service-locations/`` — место или зона.

        Тело — как ввёл мастер (``kind`` + ``address``/``label``/``note_for_client``
        для места, ``kind=mobile`` + ``coverage`` для зоны); проверяет каталог,
        а не бот — лишнее поле, ``tenant_id`` или ``status`` он отвергает 400 по
        имени. 409 (второе место, чужой workspace, мастер салона) — по коду
        каталога в ``BookingBadRequestError.code``.
        """
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/service-locations/",
            json_body=fields,
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200, 201))

    def patch_service_location(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        item_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        """``PATCH internal/specialists/{id}/service-locations/{item_id}/``."""
        resp = self._request(
            "PATCH",
            f"specialists/{specialist_id}/service-locations/{item_id}/",
            json_body=fields,
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def suggest_address(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        q: str,
    ) -> dict[str, Any]:
        """``POST internal/specialists/{id}/geocoding/suggest/`` — подсказки адреса.

        Строка — в теле, не в URL (M12a, #476): адрес мастера не должен оседать
        в журналах доступа. Здесь она тоже не логируется.

        Каталог отвечает 503 (``misconfigured`` / ``suggest_not_supported`` /
        ``unavailable``), когда геокодер не настроен или лёг — на стенде
        пилота это ПОСТОЯННОЕ состояние (ключ пуст). Такой 503 — не падение
        каталога, и выключатель :class:`BookingUnavailableError` он не
        дёргает: иначе один ввод адреса гасил бы весь клиент бронирования.
        Возвращается ``{"available": False, "reason": <код>, "suggestions": []}``;
        экран падает в ручной ввод. 409 ``no_city`` — тем же способом.
        """
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/geocoding/suggest/",
            json_body={"q": q},
            external_user_id=external_user_id,
            purpose="read",
        )
        if resp.status_code in (503, 409):
            # Причина — в ``error.details.reason`` (misconfigured / no_city / …),
            # ``error.code`` там общий (SERVICE_UNAVAILABLE / CONFLICT).
            details = _err_details(resp) or {}
            reason = str(details.get("reason") or "") or _err_code(resp).lower()
            logger.info("booking_client.suggest_address.unavailable reason=%s", reason)
            return {"available": False, "reason": reason, "suggestions": []}
        data = self._ok(resp, success=(200,))
        return {
            "available": True,
            "reason": None,
            "city": data.get("city") if isinstance(data, dict) else None,
            "suggestions": data.get("suggestions", []) if isinstance(data, dict) else [],
        }

    # ── DRF-1802 (M10): «своя услуга» мастера = заявка о разрыве канона (M9) ─

    def list_canon_gap_requests(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/canon-gap-requests/`` — свои заявки.

        Субъект — мастер (как у часов, DRF-1815): профиль в URL обязан быть
        его собственным, иначе каталог отвечает 403 → :class:`BookingBadRequestError`.
        """
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/canon-gap-requests/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def create_canon_gap_request(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        name: str,
        description: str,
        duration_minutes: int,
        price: str,
    ) -> dict[str, Any]:
        """``POST internal/specialists/{id}/canon-gap-requests/`` — завести PENDING.

        Каталог ничего не создаёт в каноне и возвращает заявку плюс подсказку
        «похожая услуга» без связи. Решения из бота нет — только владелец в
        Django-admin каталога.
        """
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/canon-gap-requests/",
            json_body={
                "name": name,
                "description": description,
                "duration_minutes": duration_minutes,
                "price": price,
            },
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(201,))

    def similar_canon_templates(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        name: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/canon-gap-requests/similar/?name=`` — только чтение."""
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/canon-gap-requests/similar/",
            params={"name": name},
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def get_canon_gap_request(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/canon-gap-requests/{request_id}/``.

        Чужая заявка неотличима от несуществующей: 404 приходит как
        :class:`BookingBadRequestError` со ``status_code=404``.
        """
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/canon-gap-requests/{request_id}/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def get_accepting_bookings(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/availability/`` — «Принимаю записи».

        DRF-1845. ``external_user_id`` names the SUBJECT: the catalog lets a
        master read only their own profile's flag, as with working hours.
        """
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/availability/",
            external_user_id=external_user_id,
            purpose="booking",
        )
        return self._ok(resp, success=(200,))

    def set_accepting_bookings(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        accepting: bool,
    ) -> dict[str, Any]:
        """``PATCH internal/specialists/{id}/availability/`` — pause or resume.

        DRF-1845. The catalog writes ``SpecialistProfile.is_booking_enabled``
        and answers with its readback. A profile that is not published is
        refused with 409 ``PROFILE_NOT_ACTIVE`` — raised here as
        :class:`BookingBadRequestError` with that code; 403 = not the subject.
        """
        if not isinstance(accepting, bool):
            raise ValueError(f"accepting must be a bool, got {accepting!r}")
        resp = self._request(
            "PATCH",
            f"specialists/{specialist_id}/availability/",
            json_body={"accepting_bookings": accepting},
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def set_specialist_archived(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        archived: bool,
    ) -> dict[str, Any]:
        """``PATCH internal/specialists/{id}/archive/`` — мастер выведен из работы / возвращён.

        DRF-2984 B2b. Каталог ставит ``SpecialistProfile.is_available``:
        архивный профиль выходит из пула — не продаётся и не входит в счёт
        подписки. Пауза мастера (``accepting_bookings``) не трогается.
        ``external_user_id`` — АДМИН салона, который нажал (активный TUR
        admin тенанта этого мастера), а не сам мастер; чужой салон → 404.
        """
        if not isinstance(archived, bool):
            raise ValueError(f"archived must be a bool, got {archived!r}")
        resp = self._request(
            "PATCH",
            f"specialists/{specialist_id}/archive/",
            json_body={"archived": archived},
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def get_specialist_reviews(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/reviews/`` — «Мои отзывы».

        DRF-1857. ``external_user_id`` names the SUBJECT: the catalog lets a
        master read only reviews of their own profile (403 otherwise). The
        answer carries visible reviews only, the client as «Имя Ф.» / «Клиент»
        / ``null`` for an anonymous review, and a rating only when a review
        exists; the catalog journals the read.
        """
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/reviews/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def get_specialist_service_edges(
        self,
        *,
        specialist_id: str,
        service_id: str,
    ) -> list[dict[str, Any]]:
        """Active bookable edges for ONE (specialist, salon service) pair.

        Narrow on purpose, and — since DRF-1019 removed ``get_services``'s
        unreachable per-specialist branch — the ONLY reader of
        ``catalog/specialist-services/`` on this client. The removed branch
        walked the whole tenant edge list, needed an active tenant scope, and
        kept only the ids: the row's own ``price`` (the amount Ayla stamps
        onto a new appointment) was dropped. The quote (DRF-1067) and repeat
        need that price and work on the tenant-less global path, so they ask
        for the single row instead of filtering a catalog.

        No tenant filter: ``(specialist, salon_service)`` is unique upstream
        (``specialistservice_specialist_salon_uniq``), so the pair already
        names at most one row.
        """
        return self._get_all_rows(
            "catalog/specialist-services/",
            params={
                "specialist": specialist_id,
                "salon_service": service_id,
                "is_active": "true",
            },
            purpose="read",
        )

    # ── M21 профиль мастера (DRF-1813; каталог #455) ─────────────────────────
    # Субъект — сам мастер. Лимиты и отказы — у каталога: имя ≥ 2 символов,
    # «о себе» ≤ 500, аватар JPEG/PNG/WebP ≤ 5 МБ и квадрат ±2 %.

    def patch_specialist_profile(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        display_name: str | None = None,
        bio: str | None = None,
    ) -> dict[str, Any]:
        """``PATCH internal/specialists/{id}/profile/`` — только переданные поля."""
        body: dict[str, Any] = {}
        if display_name is not None:
            body["display_name"] = display_name
        if bio is not None:
            body["bio"] = bio
        resp = self._request(
            "PATCH",
            f"specialists/{specialist_id}/profile/",
            json_body=body,
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def upload_specialist_avatar(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        """``POST internal/specialists/{id}/media/avatar/`` — multipart ``image``."""
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/media/avatar/",
            files={"image": (filename, content, content_type)},
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def specialist_media_file(
        self,
        *,
        specialist_id: str,
        item_id: str | None = None,
    ) -> tuple[bytes, str] | None:
        """Байты фото мастера (или работы портфолио) — ``None``, если их нет.

        DRF-2539, вариант 3 владельца: каталог отдаёт файл, а не адрес
        хранилища. ``GET internal/specialists/{id}/media/avatar/file/`` или
        ``…/portfolio/{item}/file/``. Субъекта нет: это публичное лицо мастера,
        каталог пускает сервисный токен (``IsInternalBearer``). 404 — «фото
        нет» (мастера нет, файла нет, объект пропал или пуст — каталог
        отвечает одинаково).

        DRF-2618 — мимо ``_request`` и мимо автомата записи:

        * свой автомат ``_media_circuit``: таймаут, сеть и 5xx картинок его
          открывают, автомат записи (``_circuit``) не трогают и его
          состояния не читают;
        * 429 каталога — сразу :class:`BookingRateLimitedError`, без
          повторов и без ``time.sleep``: картинок на экране десятки, и поток
          воркера спал бы до ~3 с за каждую, пока ждёт запись.

        Raises:
            BookingUnavailableError: автомат картинок открыт / таймаут / сеть / 5xx.
            BookingRateLimitedError: каталог ответил 429.
            BookingBadRequestError: прочие 4xx.
        """
        endpoint = (
            f"specialists/{specialist_id}/media/avatar/file/"
            if item_id is None
            else f"specialists/{specialist_id}/portfolio/{item_id}/file/"
        )
        now = time.monotonic()
        if self._media_circuit.is_open(now=now):
            raise BookingUnavailableError("media_circuit_open")
        url = self._urls.build(f"internal/{endpoint}")
        try:
            resp = self._client().get(url, headers=self._headers())
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            self._media_circuit.record_failure(now=now)
            logger.warning("booking_client.media.network err=%s", type(exc).__name__)
            raise BookingUnavailableError(f"network: {type(exc).__name__}") from exc
        if resp.status_code == 429:
            raise BookingRateLimitedError("media_rate_limited_429")
        if resp.status_code >= 500:
            self._media_circuit.record_failure(now=now)
            logger.warning("booking_client.media.5xx status=%d", resp.status_code)
            raise BookingUnavailableError(f"http_{resp.status_code}")
        if resp.status_code not in (200, 404):
            raise BookingBadRequestError(
                f"http_{resp.status_code}_{_err_code(resp)}",
                status_code=resp.status_code,
                code=_err_code(resp),
            )
        self._media_circuit.record_success()
        if resp.status_code == 404:
            return None
        return resp.content, resp.headers.get("content-type", "")

    # ── M22 карточка профиля и портфолио (DRF-1814; каталог #471, #455) ────────
    # Тот же субъект и тот же bearer, что у PATCH выше. Лимиты (``limits``)
    # приходят из каталога и нигде здесь не повторяются: один источник для
    # экрана профиля (DRF-1960). Портфолио: до ``limit`` фото — число тоже
    # каталога; 11-е он отклоняет 400 ``portfolio_limit_exceeded``.

    def get_specialist_profile(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/profile/`` — состояние + ``limits``."""
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/profile/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def list_specialist_portfolio(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/portfolio/`` — ``{items, count, limit}``."""
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/portfolio/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def upload_specialist_portfolio_item(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        filename: str,
        content: bytes,
        content_type: str,
    ) -> dict[str, Any]:
        """``POST internal/specialists/{id}/portfolio/`` — multipart ``image``, 201."""
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/portfolio/",
            files={"image": (filename, content, content_type)},
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(201,))

    def delete_specialist_portfolio_item(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        item_id: str,
    ) -> dict[str, Any]:
        """``DELETE internal/specialists/{id}/portfolio/{item}/`` — ``{count, limit}``."""
        resp = self._request(
            "DELETE",
            f"specialists/{specialist_id}/portfolio/{item_id}/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    # ── M8 выбор услуг мастера и его цена (DRF-1895; каталог #443 / #444) ─────
    # Субъект — сам мастер: профиль в URL обязан быть его собственным, иначе
    # каталог отвечает 403 → BookingBadRequestError. Счётчики selected /
    # configured считает каталог; клиент их не трогает.

    def get_service_selection(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/services/selection/`` — состояние выбора."""
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/services/selection/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def select_services(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        template_ids: list[str],
    ) -> dict[str, Any]:
        """``POST internal/specialists/{id}/services/selection/`` — выбрать канон.

        Всё или ничего: неизвестный шаблон — 404 с ``template_ids``. 201 —
        создана хотя бы одна строка, 200 — всё уже было; число — в ``created``.
        """
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/services/selection/",
            json_body={"template_ids": list(template_ids)},
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200, 201))

    def put_service_offer(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        salon_service_id: str,
        price: str,
        duration_minutes: int,
    ) -> dict[str, Any]:
        """``PUT internal/specialists/{id}/services/{salon_service_id}/offer/``.

        Первая цена создаёт предложение мастера (201), повтор обновляет его
        (200). Этот факт у каталога есть только в статусе ответа, поэтому он
        возвращается рядом с телом как ``created``.
        """
        resp = self._request(
            "PUT",
            f"specialists/{specialist_id}/services/{salon_service_id}/offer/",
            json_body={"price": price, "duration_minutes": duration_minutes},
            external_user_id=external_user_id,
            purpose="read",
        )
        data = self._ok(resp, success=(200, 201))
        return {**data, "created": resp.status_code == 201}

    def remove_service(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        salon_service_id: str,
    ) -> dict[str, Any]:
        """``DELETE internal/specialists/{id}/services/{salon_service_id}/`` — убрать.

        Будущая запись — 409 ``HAS_APPOINTMENTS`` с ``count``; иначе строка
        удалена или выключена (``removal``).
        """
        resp = self._request(
            "DELETE",
            f"specialists/{specialist_id}/services/{salon_service_id}/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    # ── M4 публикация соло-мастера (DRF-1797; каталог #453) ──────────────────
    # Субъект — сам мастер: профиль в URL обязан быть его собственным, иначе
    # каталог отвечает 403 → BookingBadRequestError. Готовность считает
    # каталог; клиент её не трогает.

    def get_publication_readiness(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/publication/readiness/`` — READY / NOT_READY."""
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/publication/readiness/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def publish(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
        command_id: str,
    ) -> dict[str, Any]:
        """``POST internal/specialists/{id}/publication/`` ``{command_id}`` — «Опубликовать».

        201 — каталог сделал переход DRAFT → PENDING; 200 — повтор той же
        команды или «уже на проверке / опубликован». Факт перехода у каталога
        есть только в статусе ответа, поэтому он возвращается рядом с телом
        как ``created``.
        """
        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/publication/",
            json_body={"command_id": command_id},
            external_user_id=external_user_id,
            purpose="read",
        )
        data = self._ok(resp, success=(200, 201))
        return {**data, "created": resp.status_code == 201}

    def get_publication_status(
        self,
        *,
        specialist_id: str,
        external_user_id: str,
    ) -> dict[str, Any]:
        """``GET internal/specialists/{id}/publication/status/`` — статус, готовность, последняя команда."""
        resp = self._request(
            "GET",
            f"specialists/{specialist_id}/publication/status/",
            external_user_id=external_user_id,
            purpose="read",
        )
        return self._ok(resp, success=(200,))

    def get_service_directions(self) -> Any:
        """``GET internal/services/directions/`` — направления канона (DRF-1799, M7).

        Корни глобальной таксономии (каталог M6). Общий Bearer, субъекта нет:
        канон не принадлежит мастеру. Форму ответа проверяет вызывающий —
        пустой список вместо непрочитанного ответа был бы выдуманной пустотой.
        """
        resp = self._request("GET", "services/directions/", purpose="read")
        return self._ok(resp, success=(200,))

    def get_service_templates(self, *, direction_id: str) -> Any:
        """``GET internal/services/templates/?direction_id=`` — шаблоны направления (DRF-1799, M7).

        Всё поддерево корня на любой глубине, у каждого шаблона — его
        подкатегория. Не корень — 400 ``NOT_A_DIRECTION``, неизвестный — 404,
        оба как :class:`BookingBadRequestError` со своим кодом.
        """
        resp = self._request(
            "GET", "services/templates/", params={"direction_id": direction_id}, purpose="read"
        )
        return self._ok(resp, success=(200,))

    def get_user_bookings_page(
        self,
        *,
        external_user_id: str,
        section: str = "upcoming",
        limit: int | None = None,
        cursor: str | None = None,
    ) -> AylaBookingPage:
        """One page of the customer's bookings (DRF-1032).

        ``section`` is ALWAYS sent. Omitting it makes the backend default to
        ``upcoming`` (``records_api.py:295``), so a history read would silently
        answer with future bookings — a wrong answer, not an error.

        Note what ``section="history"`` means upstream: terminal statuses OR
        anything already in the past (``records_api.py:331-337``). Cancellations,
        no-shows and stale ``confirmed`` rows all land here. Selecting the
        visits that actually happened is the CALLER's job, via
        ``AylaUserRecord.derived_status`` — this client does not editorialise.
        """
        if section not in _ME_BOOKINGS_SECTIONS:
            raise ValueError(
                f"section must be one of {sorted(_ME_BOOKINGS_SECTIONS)}, got {section!r}"
            )
        params: dict[str, Any] = {"section": section}
        if limit is not None:
            try:
                # Not clamped to the backend's MAX_LIMIT: the ceiling is Ayla's
                # rule to own (it silently caps at 100, ``records_api.py:308``),
                # and duplicating it here would drift the day it changes.
                params["limit"] = int(limit)
            except (TypeError, ValueError):
                raise ValueError(f"limit must be an integer, got {limit!r}") from None
        if cursor:
            params["cursor"] = cursor
        resp = self._request(
            "GET",
            "me/bookings/",
            external_user_id=external_user_id,
            params=params,
            purpose="booking",
        )
        payload = self._ok(resp)
        # Canonical shape after the ``{"data": ...}`` envelope is stripped:
        # ``{"items": [...], "next_cursor": "<iso>"|null}``. A bare list is
        # tolerated defensively.
        #
        # ANY other shape is an outage, not an empty result. That includes the
        # ``{upcoming, history}`` shape this client used to expect: returning
        # ``[]`` for an unrecognised body is exactly the failure this change
        # exists to remove — the customer is told "you have no bookings" while
        # the backend is answering with data, and nothing anywhere goes red.
        # Same reasoning as ``_ok`` applies to unparseable JSON: a 200 we
        # cannot read must never be silently read as "empty".
        next_cursor: str | None = None
        if isinstance(payload, list):
            rows = [r for r in payload if isinstance(r, dict)]
        elif isinstance(payload, dict) and isinstance(payload.get("items"), list):
            raw_items = payload["items"]
            rows = [r for r in raw_items if isinstance(r, dict)]
            raw_cursor = payload.get("next_cursor")
            next_cursor = str(raw_cursor) if raw_cursor else None
        else:
            logger.warning(
                "booking_client.me_bookings_unexpected_shape section=%s type=%s keys=%s",
                section,
                type(payload).__name__,
                sorted(payload)[:10] if isinstance(payload, dict) else None,
            )
            raise BookingUnavailableError("malformed_response")
        return AylaBookingPage(
            records=[_user_record_from_wire(r) for r in rows],
            next_cursor=next_cursor,
        )

    def get_user_appointments(
        self,
        *,
        external_user_id: str,
        section: str = "upcoming",
        limit: int | None = None,
        cursor: str | None = None,
    ) -> list[AylaUserRecord]:
        """Records of one page, cursor dropped — the ``AylaBookingClient`` seam.

        The defaults keep ``AylaYClientsAdapter.get_user_records``
        (``provider.py:273-276``) reading upcoming bookings and receiving a
        plain list, exactly as before.

        Worth stating precisely, because it explains how the parsing defect
        survived: with ``BOOKING_VIA_AYLA_REST`` **on** — the pilot
        configuration, and the only one in which this adapter is selected —
        that method has no reachable caller at all. Both call sites branch
        away first (``tools.py:1698-1703`` to ``_proxy_master_service``,
        ``tools.py:2710-2712`` to ``_show_my_bookings_ayla``). So "unchanged
        behaviour" here means the seam is preserved for the flag-off path and
        for tests, not that live traffic depends on it.

        The methods DRF-1032 adds (``get_user_bookings_page``,
        ``get_booking_detail``, ``get_repeat_intent``) are deliberately absent
        from the ``AylaBookingClient`` Protocol: widening it would break the
        typed fakes in suites this change is scoped out of. A later change that
        wants records through the seam has to widen the Protocol and update
        those fakes together.
        """
        return self.get_user_bookings_page(
            external_user_id=external_user_id,
            section=section,
            limit=limit,
            cursor=cursor,
        ).records

    def get_booking_detail(
        self,
        *,
        external_user_id: str,
        booking_id: str,
    ) -> AylaUserRecord:
        """One booking's full card (``GET me/bookings/{id}/``).

        The response carries more than a customer should see — ``notes``,
        ``cancellation_reason``, payment rows, tenant ids. They stay in ``raw``;
        picking the customer-relevant subset is the display layer's job.
        A booking belonging to someone else answers 404, identically to one
        that does not exist (info-hidden), and surfaces as a 4xx error here.
        """
        resp = self._request(
            "GET",
            f"me/bookings/{booking_id}/",
            external_user_id=external_user_id,
            purpose="booking",
        )
        payload = self._ok(resp)
        if not isinstance(payload, dict):
            # Same rule as the list read: a 200 we cannot read is an outage,
            # not an empty card. Building a record out of ``{}`` would show the
            # customer a visit with no service, no master and no date.
            logger.warning(
                "booking_client.me_booking_detail_unexpected_shape type=%s",
                type(payload).__name__,
            )
            raise BookingUnavailableError("malformed_response")
        return _user_record_from_wire(payload)

    def act_as_specialist(
        self,
        *,
        external_user_id: str,
        specialist_id: str,
        appointment_id: str,
        action: str,
        expected_version: int | None = None,
        reason: str | None = None,
        new_start_datetime: str | None = None,
    ) -> AylaSpecialistAppointment:
        """The master acts on THEIR OWN appointment (DRF-2785).

        ``POST internal/specialists/{specialist_id}/appointments/{id}/{action}/``
        with the master as ``X-External-User-ID``. The catalog admits only a
        linked master, on their own record, with a live link to the record's
        salon; anything else is 403 (subject) or 404 (not theirs —
        deliberately indistinguishable from missing).

        ``expected_version`` is required by the catalog for every action but
        ``cancel``; it is never invented here. A missing one is refused
        before the network, like the salon surface does.

        Errors are the client's usual two: 5xx / network →
        :class:`BookingUnavailableError`; 4xx → :class:`BookingBadRequestError`
        carrying ``status_code`` and ``code`` (``STALE_VERSION``,
        ``INVALID_STATUS``, ``CANCELLATION_NOT_ALLOWED``, …).
        """

        if action not in SPECIALIST_ACTIONS:
            raise ValueError(f"unknown specialist action: {action!r}")
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise ValueError("expected_version must be a positive integer")
        if action != "cancel" and expected_version is None:
            raise ValueError(f"{action} requires expected_version")

        body: dict[str, Any] = {}
        if expected_version is not None:
            body["expected_version"] = expected_version
        if reason:
            body["reason"] = reason
        if action == "reschedule":
            if not new_start_datetime:
                raise ValueError("reschedule requires new_start_datetime")
            body["new_start_datetime"] = new_start_datetime

        resp = self._request(
            "POST",
            f"specialists/{specialist_id}/appointments/{appointment_id}/{action}/",
            external_user_id=external_user_id,
            json_body=body,
            purpose="booking",
        )
        payload = self._ok(resp)
        if not isinstance(payload, dict):
            raise BookingUnavailableError("malformed_response")
        try:
            recorded = payload.get("recorded")
            return AylaSpecialistAppointment(
                appointment_id=str(payload["appointment_id"]),
                specialist_id=str(payload["specialist_id"]),
                status=str(payload["status"]),
                version=int(payload["version"]),
                start_at=str(payload.get("start_at") or ""),
                acknowledged=bool(payload.get("acknowledged")),
                recorded=None if recorded is None else bool(recorded),
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "booking_client.specialist_action_unexpected_shape action=%s keys=%s",
                action,
                sorted(payload),
            )
            raise BookingUnavailableError("malformed_response") from exc

    def get_appointment_version(
        self,
        *,
        external_user_id: str,
        booking_id: str,
    ) -> AylaAppointmentVersion:
        """The canonical `version` of one booking (``GET appointments/{id}/``).

        DRF-1233. Exists because Ayla requires ``expected_version`` on every
        reschedule and closure — deliberately, since it is what stops two
        people acting on the same booking with the second silently winning —
        and the bot had nowhere to read it. The day journal here is built
        from ``RemoteBookingProxy``, whose
        ``last_applied_appointment_version`` is NULL unless a canonical
        ``appointment.rescheduled`` event happened to be applied; measured on
        the pilot 2026-08-21, two of twenty-three mirrored bookings carried a
        version and the single future confirmed booking carried none.

        The value must reach the write **through the operator**: read it, show
        the operator what it describes, and send back what they saw. Reading
        it inside the write instead would make the guard unfireable by
        construction — the same defect DRF-1232 fixed, where a fresh
        idempotency key was invented per request and a unique constraint
        stood but never triggered.

        A booking this actor may not see answers 404 identically to one that
        does not exist (info-hidden upstream), surfacing here as a 4xx.
        """
        resp = self._request(
            "GET",
            f"appointments/{booking_id}/",
            external_user_id=external_user_id,
            purpose="booking",
        )
        payload = self._ok(resp)
        if not isinstance(payload, dict):
            # A 200 we cannot read is an outage, not «no version». Returning
            # a default would send a guess into a concurrency guard.
            logger.warning(
                "booking_client.appointment_version_unexpected_shape type=%s",
                type(payload).__name__,
            )
            raise BookingUnavailableError("malformed_response")
        try:
            version = int(payload["version"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "booking_client.appointment_version_missing payload_keys=%s",
                sorted(payload) if isinstance(payload, dict) else "?",
            )
            raise BookingUnavailableError("version_missing") from exc
        return AylaAppointmentVersion(
            id=str(payload.get("id") or booking_id),
            version=version,
            status=str(payload.get("status") or ""),
            start_datetime=str(payload.get("start_datetime") or ""),
        )

    def get_repeat_intent(
        self,
        *,
        external_user_id: str,
        booking_id: str,
    ) -> AylaRepeatIntent:
        """Prefill for «Записаться ещё» (``POST me/bookings/{id}/repeat-intent/``).

        Guards the known upstream defect (DRF-1049): the endpoint reads only the
        marketplace ``service_id`` and ignores the salon one, even though the two
        are XOR at the schema level. For a salon booking — every booking the bot
        creates — it answers HTTP 200 carrying the literal string ``"None"``.
        Both ids are therefore validated as UUIDs, and a malformed one raises
        :class:`RepeatIntentUnusableError` instead of travelling further: a
        caller that got an object back may trust its ids.
        """
        resp = self._request(
            "POST",
            f"me/bookings/{booking_id}/repeat-intent/",
            external_user_id=external_user_id,
            purpose="booking",
        )
        payload = self._ok(resp)
        data = payload if isinstance(payload, dict) else {}
        ids: dict[str, str] = {}
        for field_name in ("service_id", "specialist_id"):
            value = str(data.get(field_name) or "")
            try:
                # Normalised: ``uuid.UUID`` also accepts braced and dash-less
                # forms, and passing those through unchanged would hand the
                # booking flow an id shaped differently from every other one.
                ids[field_name] = str(uuid.UUID(value))
            except ValueError:
                logger.warning(
                    "booking_client.repeat_intent_unusable booking_id=%s field=%s value=%r",
                    booking_id,
                    field_name,
                    value,
                )
                raise RepeatIntentUnusableError(field_name, value=value) from None
        slots = data.get("suggested_slots")
        return AylaRepeatIntent(
            service_id=ids["service_id"],
            specialist_id=ids["specialist_id"],
            last_price=_parse_price(data.get("last_price")),
            # Only strings: the field is typed as ISO-8601 slots, and
            # stringifying whatever arrives would put ``"None"`` or
            # ``"{'a': 1}"`` into a list the booking flow reads as timestamps.
            suggested_slots=[s for s in slots if isinstance(s, str)]
            if isinstance(slots, list)
            else [],
            raw=data,
        )

    # ── reviews ──────────────────────────────────────────────────────────────

    def create_review(
        self,
        *,
        external_user_id: str,
        ayla_user_id: str,
        appointment_id: str,
        rating: int,
        text: str = "",
        is_anonymous: bool = False,
    ) -> AylaReview:
        """A client's review of their own visit (``POST users/{id}/reviews/``).

        DRF-1855. Until this route the only door to a review was the client
        app with the person's own JWT, so an answer given to Ayla in the chat
        had nowhere to go. Upstream applies the app door's rules through the
        same service: the visit must be this client's and ``completed``; one
        review per visit.

        **Subject.** The path names the Ayla user; ``X-External-User-ID``
        names who is acting; upstream refuses (403) unless they are the same
        person. The review is written *as* that person, so there is no body
        field through which a caller could name somebody else.

        **Refusals** surface as :class:`BookingBadRequestError` with the wire
        code: ``REVIEW_EXISTS`` (409) — already reviewed, which a caller may
        treat as done; ``APPOINTMENT_NOT_COMPLETED`` (400); ``NOT_FOUND``
        (404) — not this client's visit, indistinguishable from none.

        **No idempotency key.** The one-review-per-visit rule is the dedup:
        a repeat after a lost response answers ``REVIEW_EXISTS`` and never
        creates a second row.
        """
        # A caller bug fails before the wire: bool is an int in Python, and
        # ``True`` would otherwise travel as a one-star review.
        if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
            raise ValueError(f"rating must be an int in 1..5, got {rating!r}")
        resp = self._request(
            "POST",
            f"users/{ayla_user_id}/reviews/",
            external_user_id=external_user_id,
            json_body={
                "appointment_id": appointment_id,
                "rating": rating,
                "text": text,
                "is_anonymous": is_anonymous,
            },
            purpose="read",
        )
        payload = self._ok(resp, success=(201,))
        data = payload if isinstance(payload, dict) else {}
        review_id = str(data.get("id") or "")
        if not review_id:
            # A 201 we cannot read is not «saved»: the caller would tell the
            # person their review is in while nobody can point at it.
            logger.warning("booking_client.review_unexpected_shape type=%s", type(payload).__name__)
            raise BookingUnavailableError("malformed_response")
        return AylaReview(
            id=review_id,
            appointment_id=appointment_id,
            rating=rating,
            raw=data,
        )


def _err_code(resp: httpx.Response) -> str:
    """Pull the ``error.code`` from a 4xx body, best-effort."""
    try:
        return (resp.json().get("error") or {}).get("code", "") or "unknown"
    except (ValueError, AttributeError):
        return "unknown"


def _err_details(resp: httpx.Response) -> dict[str, Any] | None:
    """Pull ``error.details`` from a 4xx body verbatim, or None if absent."""
    try:
        details = (resp.json().get("error") or {}).get("details")
    except (ValueError, AttributeError):
        return None
    return details if isinstance(details, dict) else None


def _err_handoff(resp: httpx.Response) -> bool | None:
    """Pull ``error.details.handoff`` from a 4xx body, or None if absent.

    Three-valued on purpose (DRF-1614). ``True``/``False`` are Ayla's
    answer to «will somebody get back to this person»; ``None`` means the
    field was not there at all, and a caller that collapsed it to
    ``False`` would turn our silence into Ayla's «no».
    """
    try:
        details = ((resp.json().get("error") or {}).get("details")) or {}
        value = details.get("handoff")
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, bool) else None


def _parse_retry_after(value: str | None) -> float:
    """Parse a Retry-After header.

    First tries an integer/decimal second delta. If that fails, tries an
    HTTP-date string (e.g. ``Retry-After: Wed, 21 Oct 2025 07:28:00 GMT``)
    and returns the seconds until that instant. Non-parseable values fall
    back to 0.0 so the caller uses exponential backoff.
    """
    if not value:
        return 0.0
    try:
        return max(float(value), 0.0)
    except (ValueError, TypeError):
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=tz.utc)
        delta = when.timestamp() - time.time()
        return max(delta, 0.0)
    except (ValueError, TypeError, OverflowError):
        # Non-parseable values are treated as "no hint".
        return 0.0


#: Сколько раз создание идёт дальше по цепочке ключей (GH #2499). Звено — одна
#: ранее созданная и завершённая запись на те же мастера, услугу и время.
CREATE_KEY_CHAIN_LIMIT = 6

#: Статусы каталога, в которых запись закончена (``Appointment.TERMINAL_STATUSES``).
_SPENT_STATUSES = frozenset({"cancelled", "completed", "no_show"})


def _spent_appointment_id(data: Any) -> str | None:
    """Идентификатор записи, если ответ создания — запись в конечном статусе.

    ``None`` — ответ похож на только что созданную запись (или статус не
    прочитан: неизвестное не читается как «потрачен» — второй запрос на то же
    время был бы вторым визитом).
    """
    if not isinstance(data, dict):
        return None
    status = data.get("status")
    appointment_id = data.get("id")
    if not isinstance(status, str) or status.strip().lower() not in _SPENT_STATUSES:
        return None
    if not appointment_id:
        # Законченная запись без идентификатора: ни объявить её созданной, ни
        # вывести из неё следующий ключ нельзя.
        logger.warning("booking_client.create.spent_without_id status=%s", status)
        raise BookingAPIError("create_answer_unusable")
    return str(appointment_id)


def _next_create_key(key: str, spent_appointment_id: str) -> str:
    """Следующий ключ цепочки: из прежнего ключа и потраченной на него записи."""
    seed = f"{key}|after|{spent_appointment_id}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def _tenant_id_for_cache() -> str:
    """Return the current tenant id for cache-key scoping, or a sentinel.

    Lazy-imported to avoid a circular import: ``apps.tenancy.context`` is
    cross-cutting and this module is imported from booking provider/tests.
    """
    from apps.tenancy.context import current_tenant

    tenant = current_tenant()
    return str(tenant.id) if tenant is not None else "_none_"


def _require_tenant_id() -> str:
    """Active tenant id for catalog scoping — or a loud call error.

    Unlike :func:`_tenant_id_for_cache` (cache keys, where a sentinel is
    harmless), a catalog read without a tenant must not degrade to anything
    silent: an unscoped/empty catalog is exactly the DRF-1004 defect.
    """
    from apps.tenancy.context import current_tenant

    tenant = current_tenant()
    if tenant is None:
        raise BookingBadRequestError("tenant_scope_required")
    return str(tenant.id)


def _slots_cache_key(specialist_id: str, service_id: str, date: str) -> str:
    """Cache key for a single day's slots.

    Isolation invariant: the key is scoped by ``tenant.id`` *and* by the
    specialist/service/date tuple. On the Ayla path those identifiers are
    UUIDs, so two tenants that happen to share a numeric-looking YClients id
    cannot collide. The ``_none_`` sentinel keeps the key deterministic when
    no tenant context is active (tests / management commands).
    """
    tenant_id = _tenant_id_for_cache()
    return f"{SLOT_CACHE_KEY_PREFIX}:times:{tenant_id}:{specialist_id}:{service_id}:{date}"


def _dates_cache_key(specialist_id: str, service_id: str, window_days: int) -> str:
    """Cache key for the free-day calendar over a window.

    Same tenant-scoping invariant as :func:`_slots_cache_key`.
    """
    tenant_id = _tenant_id_for_cache()
    return f"{SLOT_CACHE_KEY_PREFIX}:dates:{tenant_id}:{specialist_id}:{service_id}:{window_days}"


def _invalidate_slot_date_caches(
    *,
    specialist_id: str,
    service_id: str,
    dates: list[str],
    window_days: int | None = None,
) -> None:
    """DRF-997: drop stale slot/dates cache entries after a write.

    ``dates`` are the ISO ``YYYY-MM-DD`` strings whose per-day slot cache
    may now be wrong. ``window_days`` controls which dates-cache key is
    cleared; callers commonly use :data:`AVAILABLE_DATES_WINDOW_DAYS`.
    Other window sizes may leave stale entries — that is accepted because
    the cache TTL is short (60 s) and non-default windows are rare.
    """
    for day in dates:
        cache.delete(_slots_cache_key(specialist_id, service_id, day))
    if window_days is not None:
        cache.delete(_dates_cache_key(specialist_id, service_id, window_days))


# ─── singleton ─────────────────────────────────────────────────────────────


_SINGLETON: AylaBookingHTTPClient | None = None


def get_ayla_booking_client() -> AylaBookingHTTPClient:
    """Module-level singleton. Lazy — fails loudly when env is unset."""
    global _SINGLETON
    if _SINGLETON is None:
        _SINGLETON = AylaBookingHTTPClient(
            base_url=getattr(settings, "AYLA_BASE_URL", ""),
            api_token=getattr(settings, "AYLA_INTERNAL_API_TOKEN", ""),
        )
    return _SINGLETON


def reset_ayla_booking_client() -> None:
    """Drop the singleton — used by tests to reset state between cases."""
    global _SINGLETON
    _SINGLETON = None
