"""Master Mini App HTTP views — PR 1 / M0 onboarding.

Endpoints under ``/api/v1/master/``:

* ``POST /onboarding/claim``  — token → master profile preview (Step 1)
* ``POST /onboarding/accept`` — bind BotUser, transition PENDING→ACCEPTED,
                                issue session token (Step 2/3 gate)
* ``POST /onboarding/reject`` — transition PENDING→CANCELLED (no linkage)
* ``PATCH /onboarding/profile`` — Step 3 bio + photo, idempotent
* ``GET  /me``                — bootstrap state for a linked master

The first three accept init-data WITHOUT a linked master (the master
account isn't bound until accept succeeds). The latter two require a
linked + active master via :func:`require_master_init_data`.

### Idempotency

* ``claim``  — pure read; safe to call repeatedly.
* ``accept`` — if the master is already accepted AND linked to the
  current BotUser, returns the same 200 shape (and re-issues a session
  token so the client can refresh). Wrong BotUser → 403.
* ``reject`` — once CANCELLED, calling reject again returns 409
  (already-used invite). Symmetric with accept.
* ``profile`` — last-write-wins on each call. Always idempotent.

### Tenant safety

All endpoints resolve tenant from the BotUser (HMAC-verified init-data
→ unique (channel, channel_user_id) lookup → BotUser → Tenant). The
caller can't forge a different tenant: init-data is signed by MAX's
HMAC and the BotUser FK is tenant-scoped at the DB level. Invite
token lookup is filtered by tenant explicitly as defence-in-depth.

The one exception is ``claim`` / ``accept`` / ``reject`` for an invitee
the SALON bot signed who has no working row yet (DRF-1503): there is no
BotUser to take the tenant from, so the TOKEN names the salon (DRF-1784,
:func:`_invitee`) and every later read and write is scoped to it.
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any
from collections.abc import Callable
from functools import wraps

from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone as dj_timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from apps.audit.services import write_audit
from apps.catalog.handles import canonical_handle
from apps.catalog.specialist_ref import CatalogSpecialistUnresolved, catalog_specialist_id
from apps.catalog.models import CatalogMaster, CatalogService, MasterService
from apps.catalog.master_state import sale_block
from apps.catalog.services.schedule_confirmation import (
    ScheduleConfirmationError,
    confirm_schedule,
)
from apps.admin_api.services.availability import (
    AvailabilityDecisionError,
    approve_availability_request,
)
from apps.identity.services.solo_onboarding import is_solo_provider
from apps.integrations.ayla.booking_client import (
    BookingAPIError,
    BookingBadRequestError,
    BookingUnavailableError,
    ScheduleBlockConflictError,
    get_ayla_booking_client,
)
from apps.integrations.ayla.salon_client import SalonAPIError
from apps.integrations.ayla.user_proxy import external_user_id_for
from apps.master_api.services.catalog import list_master_services
from apps.master_api.services.customers import list_master_customers
from apps.master_api.services.onboarding_readiness import build_readiness, identity_facts
from apps.master_api.services.permissions import permissions_from_facts
from apps.master_api.services.dashboard import build_dashboard
from apps.master_api.services.billing import (
    BillingProxyResult,
    ProxyStatus,
    billing_status_for_master,
    card_setup_for_master,
    pay_debt_for_master,
    payout_preview_for_master,
)
from apps.master_api.services.notification_prefs import (
    NotificationPrefsError,
    get_or_create_prefs,
    serialise_prefs,
    update_prefs,
)
from apps.master_api.services.schedule import (
    AvailabilityRequestError,
    DEFAULT_RANGE_DAYS,
    MAX_RANGE_DAYS,
    TEMPLATE_CONFLICT_HORIZON_DAYS,
    build_schedule,
    conflicting_bookings_for_template,
    list_pending_requests,
    request_availability_change,
)
from apps.events.services import emit
from apps.events.vocabulary import (
    MASTER_AVAILABILITY_CHANGE_REQUESTED,
    MASTER_ONBOARDING_ACCEPTED,
    MASTER_ONBOARDING_REJECTED,
    MASTER_ONBOARDING_STARTED,
    MASTER_PROFILE_INITIALIZED,
)
from apps.identity.models import BotUser
from apps.identity.services.resolver import resolve_or_create_bot_user
from apps.master_api.auth import (
    INVITE_TOKEN_SLUG_TO_STATUS,
    InviteTokenError,
    issue_master_session_token,
    require_init_data_only,
    require_master_init_data,
    validate_invite_token,
)
from apps.miniapp_api.master_media import master_photo_path
from apps.tenancy.billing_gate import (
    MasterAddRefused,
    assert_can_add_master,
    master_add_refusal_response,
)
from apps.tenancy.context import tenant_scope
from apps.tenancy.models import Tenant

logger = logging.getLogger(__name__)


"""Per master-mobile §M0 Step 3 — twitter-length bio limit."""


# --- helpers ---------------------------------------------------------------


def _error(slug: str, detail: str, status: int) -> JsonResponse:
    return JsonResponse({"error": slug, "detail": detail}, status=status)


def _parse_json_body(request: HttpRequest) -> dict[str, Any] | JsonResponse:
    if not request.body:
        return {}
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return _error("bad_request", "invalid JSON body", 400)
    if not isinstance(data, dict):
        return _error("bad_request", "JSON body must be an object", 400)
    return data


_PHONE_TAIL_RE = re.compile(r"(\d{2})$")


def _mask_phone(phone: str) -> str:
    """E.164-style phone → ``+7 ••• ••• ••67`` (last two digits visible).

    Used in the M0 Step 1 identity-confirm card. Defensive: empty input
    returns empty string; short input returns ``•••``.
    """

    if not phone:
        return ""
    tail = _PHONE_TAIL_RE.search(phone)
    if tail is None:
        return "•••"
    return f"+• ••• ••• ••{tail.group(1)}"


def _services_for_master(master: CatalogMaster) -> list[dict[str, Any]]:
    """Resolved services this master performs.

    Driven by ``MasterService`` mapping rows — same surface used by the
    customer-side master_detail endpoint (apps/miniapp_api/views.py).
    Inactive services are excluded; the master's own profile screen
    shouldn't show services they can't be booked for.
    """

    # DRF-1989 — кабинет мастера показывает непродаваемое с причиной.
    sale_state = {
        service_id: (sellable, unsellable_reason or None)
        for service_id, sellable, unsellable_reason in MasterService.all_tenants.filter(
            master_id=master.id, tenant=master.tenant
        ).values_list("service_id", "sellable", "unsellable_reason")
    }
    services = CatalogService.all_tenants.filter(
        id__in=list(sale_state),
        tenant=master.tenant,
        is_active=True,
    ).order_by("name")
    return [
        {
            "id": str(s.id),
            "name": s.name,
            "duration_min": s.duration_min,
            "sellable": sale_state[s.id][0],
            "unsellable_reason": sale_state[s.id][1],
        }
        for s in services
    ]


def _master_card(master: CatalogMaster, *, include_services: bool = True) -> dict[str, Any]:
    """Compact master payload for M0 screens.

    ``include_services`` is False for the reject path's audit context
    where we deliberately don't leak the master profile.
    """

    payload: dict[str, Any] = {
        "id": str(master.id),
        "name": master.name,
        "specialization": master.specialization,
        "bio": master.bio,
        "photo_url": master_photo_path(master.id, master.photo_url),
    }
    if include_services:
        payload["services"] = _services_for_master(master)
        # Working hours editing is a separate PR; expose a hardcoded
        # one-line summary so the M0 Step 1 card has something to render.
        # TODO(master PR 4+): real schedule summary from ScheduleException
        # + WorkingHours.
        payload["working_hours_summary"] = "Расписание уточнит салон"
    return payload


def _audit_payload(
    master: CatalogMaster, bot_user: BotUser | None, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Standard audit-row payload for master.onboarding_* events.

    ``bot_user`` is ``None`` for an invitee the platform has no row for yet
    (DRF-1503, :func:`_invitee`): claim and reject create none.
    """

    out: dict[str, Any] = {
        "tenant_id": str(master.tenant_id),
        "master_id": str(master.id),
        "bot_user_id": str(bot_user.id) if bot_user is not None else None,
    }
    if extra:
        out.update(extra)
    return out


def _as_uuid(value: object) -> uuid.UUID | None:
    """``UUID`` или ``None``. SQLite отдаёт UUIDField строкой, Postgres — UUID.

    Сравнивать ``str`` с ``UUID`` можно бесконечно и всегда получать False,
    поэтому приведение здесь, а не в вызывающем.
    """

    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _init_data_handle(request: HttpRequest) -> str:
    """MAX-хэндл предъявителя из HMAC-подписанного ``initData``.

    ``user.username`` входит в подписанную часть (``apps/miniapp_api/auth.py``
    §Trust model), поэтому значению можно верить так же, как ``user.id``.
    MAX отдаёт его без ведущей ``@`` — приводим к той форме, которую пишет
    владелец, чтобы повторное приглашение нашло эту строку.
    """

    verified = getattr(request, "verified_init_data", None)
    if verified is None:
        return ""
    raw = verified.user.get("username") if isinstance(verified.user, dict) else None
    return canonical_handle(raw if isinstance(raw, str) else "")


def _glue_target(
    *,
    tenant_id: uuid.UUID,
    ayla_user_id: uuid.UUID | None,
    exclude_pk: uuid.UUID,
) -> CatalogMaster | None:
    """Строка того же салона, на которой ``ayla_user_id`` человека УЖЕ стоит.

    DRF-1507, пункт 4 — и порядок здесь важнее самого заполнения.

    До этой правки ни один из путей приёма не проставлял ``ayla_user_id``:
    его писала только синхронизация (``apps/catalog/services/upserter.py``).
    Как только приём начинает его проставлять, он упирается в ограничение
    ``uq_catalog_master_tenant_ayla_user_id`` (миграция
    ``catalog/0016_master_dedup_keys``, PR #1401): DRF-1510 привела пять
    салонов синхронизацией, и мастера этих салонов уже лежат строками с
    заполненным ``ayla_user_id``. Наивная реализация — «записать в свою
    инвайт-строку» — даёт этому человеку **500 вместо приземления**, и
    только на живых данных подключённого салона: на чистой локальной базе
    второй строки нет и всё зелено.

    Поэтому сначала ищем, потом пишем. Нашли — приземляемся в найденную
    строку; не нашли — заполняем свою.

    ``ayla_user_id is None`` — это не отказ, а «моста с Ayla ещё нет»:
    склеивать не по чему и конфликтовать тоже не с чем.

    DRF-1649 — здесь раньше стояло «заполняет единственный писатель
    (``apps/identity/services/ayla_link.py``)». Писателей **два**:
    ``ayla_link`` и ``apps/identity/services/resolver.py:192``
    (``get_or_create(defaults=...)`` на sentinel-тенанте), и второй получает
    идентификатор от вызывающего, то есть сорта не знает. Отсюда же и
    трёхзначность ``BotUser.ayla_user_id_is_proxy``: ``NULL`` — это не «ещё
    не дошли руки», а честное «этот писатель знать не мог».
    """

    if ayla_user_id is None:
        return None
    return (
        CatalogMaster.all_tenants.filter(tenant_id=tenant_id, ayla_user_id=ayla_user_id)
        .exclude(pk=exclude_pk)
        .select_related("tenant")
        .first()
    )


def _land_on_glue_row(
    *,
    invite_row: CatalogMaster,
    glue_row: CatalogMaster,
    bot_user: BotUser,
    handle: str,
) -> CatalogMaster:
    """Приземлить человека в его существующую строку, инвайт-строку погасить.

    ### Что делает со второй строкой и почему именно это

    Инвайт-строка **остаётся** и переводится в ``CANCELLED`` с пометкой в
    ``raw`` о том, чем она замещена. Три рассмотренных варианта:

    * *осиротить* (оставить ``PENDING``) — это ровно фантом из разрыва Р5:
      строка навсегда висит в ростере «ждёт ответа», и ни мастер, ни
      владелец об этом не узнают. Отвергнуто;
    * *удалить* — на инвайт-строке уже висят ``MasterService``, засеянные
      при создании приглашения, и ссылается ``AuditLog``. Удаление — это
      слияние дублей, а слияние по границе задачи отдельный обоснованный
      шаг с замером, а не побочный эффект приземления. Отвергнуто;
    * *пометить* — то, что здесь. Ни одного FK не тронуто, строка видна
      владельцу как отменённая, а не как вечно ожидающая, и настоящее
      слияние (перенос услуг, архивация) остаётся возможным и обратимым.

    ``invite_token`` обнуляется: приглашение потрачено, и оставлять
    работающий токен на погашенной строке значило бы держать дверь,
    которая ведёт в отменённое.

    Услуги, выбранные владельцем в приглашении, остаются на погашенной
    строке — их перенос это то самое слияние. Названо в отчёте DRF-1507.
    """

    glue_row.linked_bot_user = bot_user
    glue_row.invite_status = CatalogMaster.InviteStatus.ACCEPTED
    glue_row.mode = CatalogMaster.Mode.INVITE
    update_fields = ["linked_bot_user", "invite_status", "mode"]
    # ``max_handle`` синхронизация не пишет вовсе — на склеенной строке он
    # пуст, а у владельца он есть. Blank-fill, не перезапись.
    if not glue_row.max_handle and handle:
        glue_row.max_handle = handle
        update_fields.append("max_handle")
    # Тот же ``archived_at``-guard, что и на обычном приёме: отозванный
    # мастер не возвращается в продажу через приглашение.
    if glue_row.archived_at is None and not glue_row.is_active:
        glue_row.is_active = True
        update_fields.append("is_active")
    glue_row.save(update_fields=update_fields)

    invite_row.invite_token = None
    invite_row.invite_status = CatalogMaster.InviteStatus.CANCELLED
    invite_row.raw = {
        **(invite_row.raw or {}),
        "superseded_by_master_id": str(glue_row.id),
        "superseded_reason": "drf1507_glue_ayla_user_id",
    }
    invite_row.save(update_fields=["invite_token", "invite_status", "raw"])

    logger.info(
        "master_api.onboarding.accept.glued bot_user=%s invite_master=%s "
        "glue_master=%s ayla_user_id=%s — приземление в существующую строку "
        "салона; инвайт-строка погашена (DRF-1507).",
        bot_user.id,
        invite_row.id,
        glue_row.id,
        glue_row.ayla_user_id,
    )
    return glue_row


# --- the invitee: salon signature, no working row (DRF-1503) --------------


def _invitee(
    request: HttpRequest, token: str | uuid.UUID
) -> tuple[Tenant, BotUser | None] | JsonResponse:
    """Name the salon by the TOKEN and find this person's row there — without writing.

    The decorator hands over ``bot_user=None`` when the SALON bot signed and
    the person has no working row — a master invited by link whom the bot
    only delivered the invitation to (``require_init_data_only``). The token
    says which salon (DRF-1784, the bot already reads it so,
    ``salon_handler._handle_master_invite``).

    The person may well HAVE a row in that salon: ``/me`` creates a customer
    row in ``MAX_BOT_TENANT_SLUG`` on every Mini App open (on the pilot that
    is the salon the invitations come from). Such a row goes through the ordinary path
    with all its checks (an archived card linked to it, the DRF-1507 glue,
    ``wrong_recipient``) — skipping them would be a 500 on the OneToOne
    ``linked_bot_user`` or on the ``ayla_user_id`` uniqueness. A deleted
    row is refused here, by READING: the resolver would refill its blanked
    name into an account erased under 152-ФЗ.

    Returns ``(tenant, row_or_None)`` or the refusal response.
    """

    try:
        with transaction.atomic():
            master = validate_invite_token(token)
    except InviteTokenError as exc:
        return _error(exc.slug, exc.detail, INVITE_TOKEN_SLUG_TO_STATUS.get(exc.slug, 400))

    verified = request.verified_init_data  # type: ignore[attr-defined]
    row = (
        BotUser.all_tenants.filter(
            tenant=master.tenant, channel="max", channel_user_id=verified.user_id
        )
        .select_related("tenant")
        .first()
    )
    if row is not None and row.deleted_at is not None:
        return _error("user_deleted", "this account was deleted", 403)
    return master.tenant, row


def _new_invitee_row(request: HttpRequest, tenant: Tenant) -> BotUser:
    """The invitee's row in the invitation's salon — born on ACCEPT only.

    The same moment the staff-code path creates its row
    (``staff_invites.redeem_staff_invite_by_identity``): redemption is the
    proof, so the row and the role appear together. Claim and reject leave
    nothing behind (D2→(б): no row for a stranger before a proven path).
    Name, chat and the salon's time zone as
    ``miniapp_api.views._lazy_register_bot_user`` does; unlike it, the
    resolver also applies the §2 classification to the person's other rows.
    """

    verified = request.verified_init_data  # type: ignore[attr-defined]
    user = verified.user or {}
    first = str(user.get("first_name") or "").strip()
    last = str(user.get("last_name") or "").strip()
    raw_chat_id = (verified.chat or {}).get("id")
    chat_id = "" if raw_chat_id is None else str(raw_chat_id).strip()[:128]
    with tenant_scope(tenant):
        row = resolve_or_create_bot_user(
            channel="max",
            channel_user_id=verified.user_id,
            display_name=f"{first} {last}".strip()[:200],
            chat_id=chat_id,
        )
    if not row.timezone and tenant.timezone:
        # Как ``_lazy_register_bot_user``: часовой пояс салона, пока свой не задан.
        row.timezone = tenant.timezone
        row.save(update_fields=["timezone"])
    logger.info("master_api.onboarding.invitee_row bot_user=%s", row.pk)
    return row


# --- POST /onboarding/claim -----------------------------------------------


@csrf_exempt
@require_http_methods(["POST"])
@require_init_data_only
def onboarding_claim(request: HttpRequest) -> HttpResponse:
    """Validate token + return the M0 Step 1 identity-confirm payload.

    Idempotent — no DB mutation. The caller can hit this endpoint
    multiple times during step 1 (e.g. if the user backs out and
    re-opens the deeplink).

    Cross-tenant safety: for a person with a working row,
    ``validate_invite_token`` filters by that row's tenant. A token from
    another tenant returns 404 (deliberate information-leak suppression).
    For an invitee without a working row (DRF-1503) the token names the
    salon — :func:`_invitee`.

    Wrong-recipient guard: if the master is already linked to a DIFFERENT
    BotUser, returns 403 — someone forwarded the deeplink. We do NOT
    consume the token in this case; the rightful owner can still claim.
    """

    bot_user: BotUser | None = request.bot_user  # type: ignore[attr-defined]
    body = _parse_json_body(request)
    if isinstance(body, JsonResponse):
        return body

    token = body.get("token") or ""
    if not token:
        return _error("bad_request", "token is required", 400)

    if bot_user is None:
        found = _invitee(request, token)
        if isinstance(found, JsonResponse):
            return found
        tenant, bot_user = found
        request.tenant = tenant  # type: ignore[attr-defined]
        with tenant_scope(tenant):
            return _claim(request, bot_user, token, tenant)
    return _claim(request, bot_user, token, bot_user.tenant)


def _claim(
    request: HttpRequest, bot_user: BotUser | None, token: str, tenant: Tenant
) -> HttpResponse:
    """The claim itself; ``bot_user`` is ``None`` for an invitee with no row yet.

    ``tenant`` — the salon the token is looked up in: the row's, or the one
    :func:`_invitee` named by the token. One source for the lookup and for
    the scope the audit lands in.
    """

    try:
        with transaction.atomic():
            master = validate_invite_token(token, tenant)
    except InviteTokenError as exc:
        return _error(
            exc.slug,
            exc.detail,
            INVITE_TOKEN_SLUG_TO_STATUS.get(exc.slug, 400),
        )

    # Wrong-recipient guard. A linked master here means the row's owner
    # already accepted; if the current BotUser isn't them, it's a
    # forwarded link. (Note: validate_invite_token rejects already-used
    # invites already, so a linked master with status=PENDING is an
    # impossible state — defence-in-depth check anyway.)
    if master.linked_bot_user_id is not None and (
        bot_user is None or master.linked_bot_user_id != bot_user.id
    ):
        return _error(
            "wrong_recipient",
            "this invite was sent to a different MAX account",
            403,
        )

    write_audit(
        MASTER_ONBOARDING_STARTED,
        target="catalog.CatalogMaster",
        target_id=master.id,
        payload=_audit_payload(master, bot_user),
        actor_id=bot_user.id if bot_user is not None else None,
    )
    emit(MASTER_ONBOARDING_STARTED, properties=_audit_payload(master, bot_user))

    max_user = {
        "first_name": (bot_user.display_name if bot_user is not None else "")
        or request.verified_init_data.user.get("first_name", ""),  # type: ignore[attr-defined]
        "phone_masked": _mask_phone(bot_user.phone if bot_user is not None else ""),
        "max_handle": master.max_handle,
    }
    return JsonResponse(
        {
            "master": _master_card(master),
            "salon": {
                "tenant_id": str(master.tenant_id),
                "name": master.tenant.name,
            },
            "max_user": max_user,
        }
    )


# --- POST /onboarding/accept ----------------------------------------------


@csrf_exempt
@require_http_methods(["POST"])
@require_init_data_only
def onboarding_accept(request: HttpRequest) -> HttpResponse:
    """Bind BotUser, transition PENDING → ACCEPTED, issue session token.

    Atomic via ``transaction.atomic`` + ``select_for_update`` (inside
    :func:`validate_invite_token`). The transition + linkage + token
    nulling happen as one DB write.

    Idempotency: if the master is ALREADY linked to the calling
    BotUser AND status == ACCEPTED, returns the same 200 shape with a
    freshly-minted session token. This lets the Mini App safely retry
    the call (network blip, user double-tapped). A DIFFERENT BotUser →
    403.

    DRF-1507 — the retry branch is now gated on the presented token: a
    token that belongs to a DIFFERENT master row of the same salon is
    not a retry, it is somebody else's invite, and it answers 403
    ``wrong_recipient`` instead of silently handing back the caller's
    own session while the other row stays PENDING forever.

    Side effects:
      * ``invite_token = None`` (one-shot consumption)
      * ``invite_status = ACCEPTED``
      * ``mode = INVITE`` (this master now has login access)
      * ``is_active = True`` unless the row is archived (DRF-1080)
      * ``linked_bot_user = current bot_user``
      * ``accepted_at = now()`` — стамп ставит ``CatalogMaster.save()``,
        а не этот код: приземление пишут три места, и просить каждое
        помнить про столбец — ровно тот способ, которым определений
        «мастер приземлился» стало пять (DRF-1506).
      * Audit row + event ``master.onboarding_accepted``
    """

    bot_user: BotUser | None = request.bot_user  # type: ignore[attr-defined]
    body = _parse_json_body(request)
    if isinstance(body, JsonResponse):
        return body

    token = body.get("token") or ""
    if not token:
        return _error("bad_request", "token is required", 400)

    try:
        token_uuid = uuid.UUID(str(token))
    except (TypeError, ValueError):
        return _error("invalid_invite_token", "token is not a valid UUID", 404)

    if bot_user is None:
        # DRF-1503 — приглашённый без рабочей строки под подписью салонного
        # бота: салон называет токен, строка этого человека там — если есть —
        # идёт обычным путём со всеми проверками (:func:`_invitee`).
        found = _invitee(request, token_uuid)
        if isinstance(found, JsonResponse):
            return found
        tenant, bot_user = found
        request.tenant = tenant  # type: ignore[attr-defined]
        with tenant_scope(tenant):
            return _accept(request, bot_user, token_uuid, tenant)
    return _accept(request, bot_user, token_uuid, bot_user.tenant)


def _accept(
    request: HttpRequest, bot_user: BotUser | None, token_uuid: uuid.UUID, tenant: Tenant
) -> HttpResponse:
    """The acceptance itself.

    ``bot_user`` is ``None`` only for an invitee who has no row in the
    invitation's salon yet (DRF-1503). Then there is nothing to repeat and
    nothing to glue by, and the row is created inside the landing
    transaction AFTER every refusal below — so a refused accept leaves no
    row behind (D2→(б)), and the row and the role appear together, like the
    staff-code redemption does it.
    """

    # Idempotency probe — if the SAME bot_user already accepted, reuse
    # the existing row + re-issue a session token. We look up by
    # linked_bot_user (NOT invite_token, which is cleared on accept).
    existing = (
        CatalogMaster.all_tenants.filter(
            linked_bot_user=bot_user,
            tenant=bot_user.tenant,
            invite_status=CatalogMaster.InviteStatus.ACCEPTED,
        )
        .select_related("tenant")
        .first()
        if bot_user is not None
        else None
    )
    if existing is not None:
        assert bot_user is not None  # проба ищет по строке: без строки existing нет
        # DRF-1507 — проба смотрит на предъявленный токен, а не только на
        # связанного пользователя.
        #
        # Было: любой токен от уже связанного человека читался как повтор.
        # Человек, привязанный к строке А, предъявлял валидный токен строки Б
        # и получал HTTP 200 и сессию А. Строка Б оставалась PENDING навсегда
        # — фантом в ростере, о котором не узнавал ни он, ни владелец салона.
        #
        # Стало: если предъявленный токен принадлежит ДРУГОЙ строке этого
        # салона — это не повтор, а чужое приглашение, и оно получает ту же
        # честную ошибку, что и приглашение, адресованное другому аккаунту
        # MAX (``wrong_recipient``, 403). Слуг переиспользован намеренно: с
        # точки зрения предъявителя утверждение верное — приглашение выписано
        # не на него — а Mini App уже умеет его показывать
        # (``MasterOnboardingScreen``), и вводить второй слуг ради того же
        # смысла значило бы просить фронт научиться ещё одному тексту.
        #
        # Свой токен по-прежнему идемпотентен: ``invite_token`` обнуляется на
        # приёме (one-shot), поэтому собственный уже использованный токен ни
        # в одной строке не находится, и проба ниже его не ловит. Ровно так
        # же ведёт себя произвольный UUID — различить их невозможно в
        # принципе, и молчаливый успех на повторе тут дешевле отказа на
        # честном ретрае из-за сетевого сбоя.
        foreign = (
            CatalogMaster.all_tenants.filter(
                tenant=bot_user.tenant,
                invite_token=token_uuid,
            )
            .exclude(pk=existing.pk)
            .first()
        )
        if foreign is not None:
            logger.warning(
                "master_api.onboarding.accept.foreign_token bot_user=%s "
                "linked_master=%s token_master=%s — предъявлен токен другой "
                "строки мастера; раньше это молча возвращало сессию своей "
                "(DRF-1507).",
                bot_user.id,
                existing.id,
                foreign.id,
            )
            return _error(
                "wrong_recipient",
                "this invite was sent to a different MAX account",
                403,
            )

        # The accepted row may have cleared invite_token already, so we
        # can't match on the wire token. We trust the linkage: the
        # SAME BotUser arriving with ANY token after accepting is a
        # retry. Spec says "return same shape (200), do not error".
        #
        # DRF-1080 — repair on retry, not only on first accept. Every
        # master who accepted before this fix landed is already past the
        # branch below and would stay at 403 ``master_inactive`` forever:
        # the token is consumed, so there is no second first-accept. The
        # same ``archived_at`` guard applies — see the comment at the
        # fresh-accept write.
        if not existing.is_active and existing.archived_at is None:
            # DRF-2984 B2 — починка на повторе тоже делает мастера активным.
            try:
                assert_can_add_master(existing.tenant, master_id=existing.id)
            except MasterAddRefused as exc:
                return master_add_refusal_response(exc)
            existing.is_active = True
            existing.save(update_fields=["is_active"])
            logger.info(
                "master_api.onboarding.accept.reactivated_on_retry master_id=%s",
                existing.id,
            )
        new_token, exp = issue_master_session_token(
            master_id=existing.id,
            tenant_id=existing.tenant_id,
            bot_user_id=bot_user.id,
        )
        return JsonResponse(
            {
                "master_id": str(existing.id),
                "session_token": new_token,
                "expires_at": datetime.fromtimestamp(exp, tz=dt_timezone.utc).isoformat(),
            }
        )

    # Fresh accept path. Atomic + locked.
    landed: CatalogMaster
    try:
        with transaction.atomic():
            master = validate_invite_token(token_uuid, tenant)

            # Wrong-recipient guard (mirrors claim's check; can't happen
            # with status=PENDING but defence-in-depth — see claim's
            # comment).
            if master.linked_bot_user_id is not None and (
                bot_user is None or master.linked_bot_user_id != bot_user.id
            ):
                return _error(
                    "wrong_recipient",
                    "this invite was sent to a different MAX account",
                    403,
                )

            # DRF-1507, пункт 4 — СНАЧАЛА ищем строку этого человека,
            # потом пишем. Обоснование порядка — в докстринге
            # :func:`_glue_target`; коротко: обратный порядок даёт 500 на
            # живых данных подключённого салона и зелёные тесты локально.
            # DRF-1649. The key on a ``BotUser`` may be Ayla's isolated proxy,
            # and that is correct there: booking needs it and
            # ``ensure_ayla_link`` is right to write it. It is NOT correct one
            # layer out — ``apps/catalog/master_state.py:464-471`` forbids a
            # proxy id in ``CatalogMaster.ayla_user_id`` because "он занял бы
            # ключ значением, по которому совпадения не будет никогда", and the
            # same applies to searching by it: looking a master up by a proxy id
            # is as pointless as storing one.
            #
            # Fail closed on BOTH unusable sorts. ``None`` is not "probably a
            # real account": it is a row written by a path that never learned
            # the sort (``apps/identity/services/resolver.py:192`` takes the id
            # from its caller) or one linked before the column existed. Reading
            # it as permission would turn an honest gap into a silent one — and
            # the honest gap already has a correct downstream behaviour, because
            # an empty ``CatalogMaster.ayla_user_id`` is a named state
            # (``ayla_unlinked``), not a crash.
            #
            # DRF-1503: an invitee with no row yet has no key — nothing to glue by.
            person_ayla_user_id = (
                _as_uuid(bot_user.ayla_user_id)
                if bot_user is not None and bot_user.ayla_user_id_is_proxy is False
                else None
            )
            glue = _glue_target(
                tenant_id=master.tenant_id,
                ayla_user_id=person_ayla_user_id,
                exclude_pk=master.pk,
            )
            # Закрыто по умолчанию (DRF-1503): связанная карточка склейки чужая,
            # если строки у человека ещё нет вовсе — иначе тихо забрали бы её.
            if (
                glue is not None
                and glue.linked_bot_user_id is not None
                and (bot_user is None or glue.linked_bot_user_id != bot_user.id)
            ):
                # Один ``ayla_user_id`` на двух разных ``BotUser`` в одном
                # салоне — расхождение личности, а не ретрай. Молча забрать
                # чужую строку было бы ровно тем перенаправлением, которое
                # эта же задача чинит в идемпотентной пробе выше.
                logger.warning(
                    "master_api.onboarding.accept.glue_conflict bot_user=%s "
                    "invite_master=%s glue_master=%s linked_bot_user=%s — строка "
                    "с тем же ayla_user_id уже связана с другим MAX-аккаунтом "
                    "(DRF-1507).",
                    bot_user.id if bot_user is not None else None,
                    master.id,
                    glue.id,
                    glue.linked_bot_user_id,
                )
                return _error(
                    "wrong_recipient",
                    "this invite was sent to a different MAX account",
                    403,
                )

            handle = canonical_handle(master.max_handle) or _init_data_handle(request)

            # DRF-2984 B2 — приземление делает мастера активным в салоне.
            # Отказ до записи: токен не погашен, сработает после оплаты.
            try:
                assert_can_add_master(
                    master.tenant, master_id=glue.id if glue is not None else master.id
                )
            except MasterAddRefused as exc:
                return master_add_refusal_response(exc)

            # DRF-1503 — the invitee's row is born HERE: after the last refusal
            # above (no ``return`` follows inside this transaction), together
            # with the landing that gives it its role.
            if bot_user is None:
                bot_user = _new_invitee_row(request, master.tenant)

            if glue is not None:
                landed = _land_on_glue_row(
                    invite_row=master,
                    glue_row=glue,
                    bot_user=bot_user,
                    handle=handle,
                )
                audit_extra = {"glued_from_master_id": str(master.id)}
            else:
                landed = master
                audit_extra = None
                # Склеивать не с чем — заполняем свою строку. Оба
                # столбца blank-fill: их же пишут синхронизация и
                # владелец, и перезапись чужого непустого значения
                # превратила бы приземление в тихий редактор чужих
                # данных.
                extra_fields: list[str] = []
                if master.ayla_user_id is None and person_ayla_user_id is not None:
                    master.ayla_user_id = person_ayla_user_id
                    extra_fields.append("ayla_user_id")
                if not master.max_handle and handle:
                    master.max_handle = handle
                    extra_fields.append("max_handle")
                master.linked_bot_user = bot_user
                master.invite_status = CatalogMaster.InviteStatus.ACCEPTED
                master.mode = CatalogMaster.Mode.INVITE
                master.invite_token = None  # one-shot consumption
                # DRF-1080 — activate on accept.
                #
                # ``master_invite_create`` writes the row with
                # ``is_active=False`` (apps/admin_api/views_invite.py) and
                # deliberately so: an invited master who has not answered
                # yet must not appear in the booking surface. Nothing
                # flipped it back, so accepting produced a master whom
                # ``resolve_role`` reports as a master while
                # ``require_master_init_data`` answers 403
                # ``master_inactive`` on every master endpoint
                # (apps/master_api/auth.py:369). A person holding a valid
                # one-shot token is active by definition — the same
                # reasoning and the same write as the code path in
                # ``apps.identity.services.staff_invites._link_master``.
                #
                # Guarded on ``archived_at``: deactivation writes
                # ``is_active=False`` **together with** ``archived_at``
                # (apps/admin_api/services/master_deactivation.py), so the
                # pair distinguishes "never activated" from "taken out of
                # service". Flipping an archived master back would put
                # them into ``_MasterManager.bookable()`` again — a
                # revoked master silently back on sale.
                if master.archived_at is None:
                    master.is_active = True
                master.save(
                    update_fields=[
                        "linked_bot_user",
                        "invite_status",
                        "mode",
                        "invite_token",
                        "is_active",
                        *extra_fields,
                    ]
                )

            write_audit(
                MASTER_ONBOARDING_ACCEPTED,
                target="catalog.CatalogMaster",
                target_id=landed.id,
                payload=_audit_payload(landed, bot_user, audit_extra),
                actor_id=bot_user.id,
            )
            emit(
                MASTER_ONBOARDING_ACCEPTED,
                properties=_audit_payload(landed, bot_user, audit_extra),
            )
    except InviteTokenError as exc:
        return _error(
            exc.slug,
            exc.detail,
            INVITE_TOKEN_SLUG_TO_STATUS.get(exc.slug, 400),
        )

    # DRF-2442 — сказать КАТАЛОГУ, что эта личность и есть тот мастер.
    #
    # Всё выше — бот-сторона: ``linked_bot_user``, погашенный токен, статус.
    # Каталог об этом не знает, и без связи ``users_user.linked_user_id`` его
    # сторож субъекта отвечает 403 ``subject_unresolved`` на всех ручках
    # кабинета. Записать связь мог только человек-оператор, и операторов ноль —
    # отсюда «мастер принял приглашение и никуда не попал».
    #
    # Доказательство владения — ровно то гашение, которое уже случилось выше:
    # ссылка одноразовая, и открыть её мог только тот, кому её передали.
    #
    # ПОСЛЕ коммита и НЕ ломая приём: мастер уже принял, токен уже погашен, и
    # откат ради недоступного каталога потерял бы одноразовое приглашение. Отказ
    # уходит в лог по имени; дозвонить можно командой ``link_master_identities``.
    assert bot_user is not None  # создан в транзакции приземления выше
    _link_identity_in_catalog(landed, bot_user)

    session_token, exp_ts = issue_master_session_token(
        master_id=landed.id,
        tenant_id=landed.tenant_id,
        bot_user_id=bot_user.id,
    )
    return JsonResponse(
        {
            "master_id": str(landed.id),
            "session_token": session_token,
            "expires_at": datetime.fromtimestamp(exp_ts, tz=dt_timezone.utc).isoformat(),
        }
    )


def _link_identity_in_catalog(master: CatalogMaster, bot_user: BotUser) -> None:
    """Связь личности мастера в каталоге — лучшая попытка, приём не рушит (DRF-2442).

    Нет ``catalog_specialist_id`` — связывать не с чем: строка ещё не привязана
    к каталогу (``apps.catalog.identity``), её дозаводит подметальщик и сам же
    ставит связь (``link_unlinked_salon_masters``); вручную — команда
    ``link_master_identities``. Это отдельная
    ветвь, а не отказ: у неё своя строка журнала, чтобы «не с чем связывать» не
    читалось как «каталог отказал».
    """

    from apps.identity.services.specialist_identity_link import (
        ACTOR_INVITE_ACCEPT,
        SpecialistIdentityLinkRefused,
        bind_accepted_master,
    )

    specialist_id = getattr(master, "catalog_specialist_id", None)
    if not specialist_id:
        logger.warning(
            "master_api.onboarding_accept.identity_link_skipped reason=catalog_unlinked "
            "master=%s — строка ещё не привязана к каталогу; связь поставит "
            "подметальщик link_unlinked_salon_masters после привязки",
            master.id,
        )
        return
    try:
        master.linked_bot_user = bot_user
        outcome = bind_accepted_master(master, actor_label=ACTOR_INVITE_ACCEPT)
    except SpecialistIdentityLinkRefused as exc:
        logger.warning(
            "master_api.onboarding_accept.identity_link_refused reason=%s master=%s "
            "correlation_id=%s hint=%s",
            exc.reason,
            master.id,
            exc.correlation_id,
            exc.hint,
        )
        return
    logger.info(
        "master_api.onboarding_accept.identity_linked master=%s specialist=%s created=%s",
        master.id,
        outcome.specialist_id,
        outcome.created,
    )


# --- POST /onboarding/reject ----------------------------------------------


@csrf_exempt
@require_http_methods(["POST"])
@require_init_data_only
def onboarding_reject(request: HttpRequest) -> HttpResponse:
    """Transition PENDING → CANCELLED. No BotUser linkage.

    Returns 204. We deliberately do NOT echo any master profile data —
    a malicious actor with a token shouldn't be able to learn the
    master's name by rejecting on someone else's behalf.

    Audit captures the bot_user_id of whoever clicked reject — useful
    for ops if a master complains their invite was rejected before they
    saw it. An invitee with no row in the salon yet (DRF-1503) rejects
    without one: no row is created for «Это не я», so the audit row has no
    actor — the salon and the master card are still recorded (the token
    stays on the card).
    """

    bot_user: BotUser | None = request.bot_user  # type: ignore[attr-defined]
    body = _parse_json_body(request)
    if isinstance(body, JsonResponse):
        return body

    token = body.get("token") or ""
    if not token:
        return _error("bad_request", "token is required", 400)

    if bot_user is None:
        found = _invitee(request, token)
        if isinstance(found, JsonResponse):
            return found
        tenant, bot_user = found
        request.tenant = tenant  # type: ignore[attr-defined]
        with tenant_scope(tenant):
            return _reject(bot_user, token, tenant)
    return _reject(bot_user, token, bot_user.tenant)


def _reject(bot_user: BotUser | None, token: str, tenant: Tenant) -> HttpResponse:
    """The rejection itself; ``bot_user`` is ``None`` for an invitee with no row yet."""

    try:
        with transaction.atomic():
            master = validate_invite_token(token, tenant)
            master.invite_status = CatalogMaster.InviteStatus.CANCELLED
            # Keep invite_token populated on reject — ops may want to
            # forensically tie the cancellation to the original token in
            # the audit row. The unique constraint still holds because
            # subsequent invites get fresh UUIDs.
            master.save(update_fields=["invite_status"])

            write_audit(
                MASTER_ONBOARDING_REJECTED,
                target="catalog.CatalogMaster",
                target_id=master.id,
                payload=_audit_payload(master, bot_user),
                actor_id=bot_user.id if bot_user is not None else None,
            )
            emit(
                MASTER_ONBOARDING_REJECTED,
                properties=_audit_payload(master, bot_user),
            )
    except InviteTokenError as exc:
        return _error(
            exc.slug,
            exc.detail,
            INVITE_TOKEN_SLUG_TO_STATUS.get(exc.slug, 400),
        )

    return HttpResponse(status=204)


# --- PATCH /onboarding/profile --------------------------------------------


def _profile_refusal(exc: BookingBadRequestError) -> HttpResponse:
    """Отказы каталога на запись профиля — по имени, данные под ``details``."""
    details = exc.details or {}
    if exc.status_code == 403:
        return _error("not_linked", "Профиль ещё не связан с каталогом.", 403)
    if exc.status_code == 404:
        if exc.code == "SPECIALIST_NOT_FOUND":
            return _error("specialist_not_found", "Профиль мастера не найден в каталоге.", 404)
        return _error("not_found", "Не найдено.", 404)
    if exc.status_code == 400:
        # Не ``_error_with``: у него третий параметр назван ``status`` — ответ
        # собран напрямую, чтобы поле каталога с тем же именем не столкнулось.
        return JsonResponse(
            {
                "error": "validation_error",
                "detail": "Каталог не принял профиль.",
                "details": dict(details),
            },
            status=400,
        )
    return _error("catalog_refused", "Каталог отказал.", exc.status_code or 400)


@csrf_exempt
def _catalog_profile_required(
    view_func: Callable[..., HttpResponse],
) -> Callable[..., HttpResponse]:
    """DRF-1933: прокси мастерской зовут каталог по id его профиля.

    Id берёт :func:`apps.catalog.specialist_ref.catalog_specialist_id` прямо
    в аргументах вызова клиента; пустая колонка поднимает отказ ДО вызова,
    и здесь он становится ответом по имени. Первичный ключ зеркала в
    каталог не уходит: у соло-мастера и склеенного приглашения это uuid4.
    """

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            return view_func(request, *args, **kwargs)
        except CatalogSpecialistUnresolved:
            master = getattr(request, "master", None)
            logger.warning(
                "master_api.catalog_profile_unresolved master=%s", getattr(master, "pk", None)
            )
            return _error(
                "catalog_profile_unresolved",
                "Профиль мастера ещё не заведён в каталоге.",
                409,
            )

    return wrapper


@csrf_exempt
@require_http_methods(["PATCH"])
@require_master_init_data
@_catalog_profile_required
def onboarding_profile(request: HttpRequest) -> HttpResponse:
    """«О себе» и фото мастера — прокси в каталог (DRF-1813, M21; каталог #455).

    Принимает multipart (с фото) или JSON (только текст). Владелец полей —
    каталог: «о себе» уходит в ``PATCH …/profile/``, фото — в
    ``POST …/media/avatar/``. Лимиты и отказы — его (имя ≥ 2, «о себе» ≤ 500,
    форматы, квадрат); бот своих не держит и файлов не пишет. Зеркало
    ``CatalogMaster`` берёт ОТВЕТ каталога сразу — кабинет видит правку, не
    дожидаясь синхронизации. Аудит ``master.profile_initialized`` — только
    после успешной записи.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]

    bio: Any = None
    display_name: Any = None
    photo_file = None

    content_type = request.headers.get("Content-Type", "")
    if content_type.startswith("multipart/form-data"):
        # Django only auto-parses multipart on POST; on PATCH we drive
        # MultiPartParser manually so request.FILES / request.POST get
        # populated. See django/http/request.py::_load_post_and_files.
        from django.http.multipartparser import MultiPartParser

        try:
            post, files = MultiPartParser(
                request.META, request, request.upload_handlers, request.encoding
            ).parse()
        except Exception:  # noqa: BLE001 — malformed multipart → 400
            return _error("bad_request", "malformed multipart body", 400)
        if "bio" in post:
            bio = str(post["bio"])
        if "display_name" in post:
            display_name = str(post["display_name"])
        photo_file = files.get("photo")
    else:
        body = _parse_json_body(request)
        if isinstance(body, JsonResponse):
            return body
        bio = body.get("bio")
        display_name = body.get("display_name")

    if bio is not None and not isinstance(bio, str):
        return _error("bad_request", "bio must be a string", 400)
    if display_name is not None and not isinstance(display_name, str):
        return _error("bad_request", "display_name must be a string", 400)

    client = get_ayla_booking_client()
    actor = external_user_id_for(bot_user)
    fields_populated: list[str] = []
    update_fields: list[str] = []
    try:
        if bio is not None or display_name is not None:
            state = client.patch_specialist_profile(
                specialist_id=catalog_specialist_id(master),
                external_user_id=actor,
                display_name=display_name,
                bio=bio,
            )
            if bio is not None:
                master.bio = str(state.get("bio") or "")
                update_fields.append("bio")
                if master.bio.strip():
                    fields_populated.append("bio")
            if display_name is not None:
                master.name = str(state.get("display_name") or master.name)
                update_fields.append("name")
                fields_populated.append("name")
        if photo_file is not None:
            state = client.upload_specialist_avatar(
                specialist_id=catalog_specialist_id(master),
                external_user_id=actor,
                filename=photo_file.name or "photo",
                content=photo_file.read(),
                content_type=photo_file.content_type or "application/octet-stream",
            )
            master.photo_url = str(state.get("avatar_url") or "")
            update_fields.append("photo_url")
            fields_populated.append("photo")
    except BookingBadRequestError as exc:
        # Что каталог уже принял до отказа — в зеркало; аудита нет.
        if update_fields:
            master.save(update_fields=update_fields)
        return _profile_refusal(exc)
    except BookingUnavailableError:
        if update_fields:
            master.save(update_fields=update_fields)
        return _error("catalog_unavailable", "Каталог сейчас недоступен — попробуйте позже.", 503)

    if update_fields:
        master.save(update_fields=update_fields)
        write_audit(
            MASTER_PROFILE_INITIALIZED,
            target="catalog.CatalogMaster",
            target_id=master.id,
            payload=_audit_payload(master, bot_user, {"fields_populated": fields_populated}),
            actor_id=bot_user.id,
        )
        emit(
            MASTER_PROFILE_INITIALIZED,
            properties=_audit_payload(master, bot_user, {"fields_populated": fields_populated}),
        )

    return JsonResponse(
        {
            "master": {
                "id": str(master.id),
                "name": master.name,
                "bio": master.bio,
                "photo_url": master_photo_path(master.id, master.photo_url),
            }
        }
    )


# --- GET /me ---------------------------------------------------------------


@require_http_methods(["GET"])
@require_master_init_data
def me(request: HttpRequest) -> HttpResponse:
    """Bootstrap state for a linked master.

    Read-only — no audit row. The Mini App calls this on launch to
    rebuild local state after the session token is loaded from
    DeviceStorage.

    Permissions block (DRF-1805): из фактов проводки — право есть ровно
    тогда, когда в URLconf стоит маршрут, принимающий действие
    (:mod:`apps.master_api.services.permissions`); ``can_edit_services``
    ложно, пока нет ручки M10. Права роли/тенанта — не этот срез.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    # DRF-1794: мастер видит своё состояние продажи тем же словом, что
    # витрина и ростер (один ``sale_block``); до этого кабинет молчал о
    # том, что человек не опубликован.
    block = sale_block(master)
    return JsonResponse(
        {
            "master": {
                "id": str(master.id),
                "name": master.name,
                "specialization": master.specialization,
                "bio": master.bio,
                "photo_url": master_photo_path(master.id, master.photo_url),
                "services": _services_for_master(master),
            },
            "salon": {
                "tenant_id": str(master.tenant_id),
                "name": master.tenant.name,
            },
            "permissions": permissions_from_facts(),
            "setup_state": "READY" if block is None else "SETUP_PENDING",
            "sale_block": block,
            "identity": identity_facts(master),
        }
    )


# --- GET/PUT /working-hours (DRF-1816, M24) --------------------------------


@csrf_exempt
@require_http_methods(["GET", "PUT"])
@require_master_init_data
@_catalog_profile_required
def working_hours(request: HttpRequest) -> HttpResponse:
    """The master's own weekly template — read and written in the catalog.

    Макет 7.1–7.5 (M24). Прокси в ``/internal/specialists/{id}/working-hours/``
    каталога (DRF-1815): часы живут там и только там — второго хранилища в
    боте нет (§16 «Source of truth»), ответ — то, что каталог ПРОЧИТАЛ
    после записи, не эхо запроса.

    Субъект — сам мастер: ``X-External-User-ID`` несёт его bot-личность, и
    каталог пускает только к его собственному профилю. До связи в
    каталоге (LINKED) записывать некуда — 403 ``not_linked`` честно, а не
    «сохранено» в никуда.

    Соло (§83): владелец = мастер, поэтому после удачной записи
    расписание подтверждается тем же человеком — иначе он застрял бы в
    ``schedule_unconfirmed`` при включённом гейте, ожидая владельца,
    которым сам и является. Подтверждение читает часы ЗАНОВО из источника
    (readback), а не берёт их из ответа: ``schedule_confirmed_at`` обязан
    описывать то, что лежит в каталоге.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()

    if request.method == "GET":
        try:
            data = client.get_working_hours(
                specialist_id=catalog_specialist_id(master), external_user_id=actor
            )
        except BookingBadRequestError as exc:
            return _working_hours_refusal(exc)
        except BookingUnavailableError:
            return _error("schedule_unavailable", "Расписание сейчас недоступно.", 503)
        return JsonResponse(_working_hours_payload(data))

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return _error("invalid_json", "Body must be JSON.", 400)
    schedule = body.get("schedule") if isinstance(body, dict) else None
    if not isinstance(schedule, list):
        return _error("validation_error", "schedule must be a list of 7 days.", 400)

    try:
        data = client.put_working_hours(
            specialist_id=catalog_specialist_id(master), external_user_id=actor, schedule=schedule
        )
    except ScheduleBlockConflictError:
        # DRF-2200 (макет DRF-1186, экран 4): каталог говорит «есть записи», но
        # не говорит какие — экран без них показывает тупик. Состав берётся из
        # того же вычислителя, что рисует «Расписание» (build_schedule), чтобы
        # мастер не увидел конфликт, которого в его расписании нет.
        try:
            conflicts = conflicting_bookings_for_template(master, schedule)
        except Exception:  # noqa: BLE001 — украшение отказа, а не сам отказ
            # Ловим широко намеренно: 409 сказал каталог, и он правда. Любая
            # поломка сборщика карточек (нечитаемая дата, чужая форма тела,
            # молчащий каталог) не имеет права превратить честный отказ в 500.
            logger.warning(
                "master_api.working_hours.conflicts_unreadable master=%s",
                master.id,
                exc_info=True,
            )
            conflicts = []
        return _error_with(
            "has_active_appointments",
            "В это время уже есть записи. Сначала разберитесь с ними.",
            409,
            conflicts=conflicts,
            # Горизонт поиска — чтобы экран назвал его словами, а не делал
            # вид, что показал всё будущее (DRF-2200).
            horizon_days=TEMPLATE_CONFLICT_HORIZON_DAYS,
        )
    except BookingBadRequestError as exc:
        return _working_hours_refusal(exc)
    except BookingUnavailableError:
        return _error("schedule_unavailable", "Расписание сейчас недоступно.", 503)

    confirmed = False
    if is_solo_provider(master.tenant):
        # §83 — соло: подтверждает тот же человек, и только после того,
        # как каталог прочёл записанное (readback внутри confirm_schedule).
        try:
            confirm_schedule(master, by=bot_user)
            confirmed = True
        except ScheduleConfirmationError as exc:
            # Например, ни одного рабочего дня: часы сохранены, подтверждать
            # нечего — и это не ошибка сохранения.
            logger.info(
                "master_api.working_hours.not_confirmed master=%s reason=%s",
                master.id,
                exc.args[0] if exc.args else "",
            )
        except (BookingAPIError, SalonAPIError):
            # Часы сохранены; подтвердить не удалось прочитать заново —
            # экран увидит schedule_confirmed=false и «Расписание верно»
            # останется доступным.
            logger.warning(
                "master_api.working_hours.confirm_readback_failed master=%s",
                master.id,
                exc_info=True,
            )

    payload = _working_hours_payload(data)
    payload["schedule_confirmed"] = confirmed
    return JsonResponse(payload)


def _working_hours_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Форма для экрана — ровно то, что прислал каталог, без дорисовки."""
    return {
        "specialist_id": data.get("specialist_id"),
        "timezone": data.get("timezone"),
        "schedule": data.get("schedule") or [],
    }


def _working_hours_refusal(exc: BookingBadRequestError) -> HttpResponse:
    if exc.status_code == 403:
        return _error(
            "not_linked",
            "Профиль ещё не связан с каталогом — сохранить часы пока некуда.",
            403,
        )
    if exc.status_code == 400:
        return _error(
            "validation_error", "Проверьте время: начало раньше конца, перерыв внутри смены.", 400
        )
    return _error("schedule_unavailable", "Расписание сейчас недоступно.", 502)


# --- /service-locations, /geocoding/suggest (DRF-1811, M19) -----------------
#
# Место работы соло-мастера (макет 5). Всё живёт в каталоге (M11, #502) — бот
# не хранит ни места, ни зоны выезда; ответ каждой ручки — readback каталога
# ПОСЛЕ записи, не эхо запроса. Проверяет ввод каталог: лишнее поле,
# ``tenant_id`` или ``status`` он отвергает 400 по имени, второе место —
# 409 ``place_already_set``; здесь коды каталога отдаются экрану как есть,
# чтобы отказ читался по имени, а не «что-то не так».

#: Отказы каталога, которые экран показывает по имени (M11, tenants/master_places.py).
_LOCATION_REFUSALS: dict[str, str] = {
    "salon_place_owner_managed": "Место работы мастера салона ведёт владелец салона.",
    # DRF-2378: роли «оператор» в системе нет — ни группы, ни роли, ни
    # поля. Текст утверждён владельцем (§77 п. 27, 24.09); адресат на
    # экране — студия, и дверь к ней рисует `StudioCallout`.
    "no_workspace_tenant": "Профиль пока не подключён — место работы пока не указать.",
    "place_already_set": "Место уже указано — измените его, а не добавляйте второе.",
    "place_outside_workspace": "Это место не из вашего рабочего пространства.",
    "area_already_set": "Зона выезда уже указана — измените её.",
}


def _location_refusal(exc: BookingBadRequestError) -> HttpResponse:
    """Отказ каталога → ответ экрану тем же именем; 5xx сюда не приходит."""
    if exc.status_code == 403:
        return _error(
            "not_linked",
            "Профиль ещё не связан с каталогом — сохранить место пока некуда.",
            403,
        )
    if exc.status_code == 404:
        return _error("not_found", "Такого места или зоны у вас нет.", 404)
    code = (exc.code or "").lower()
    if exc.status_code == 409 and code in _LOCATION_REFUSALS:
        return _error(code, _LOCATION_REFUSALS[code], 409)
    if exc.status_code == 400:
        # Текст каталога — про поле по имени (``details``); экрану — как есть.
        detail = ""
        if isinstance(exc.details, dict):
            detail = str(exc.details.get("detail") or exc.details.get("field") or "")
        return _error("validation_error", detail or "Проверьте введённое.", 400)
    return _error("locations_unavailable", "Место работы сейчас недоступно.", 502)


def _read_json_object(request: HttpRequest) -> dict[str, Any] | HttpResponse:
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return _error("invalid_json", "Body must be JSON.", 400)
    if not isinstance(body, dict):
        return _error("validation_error", "Body must be a JSON object.", 400)
    return body


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_master_init_data
@_catalog_profile_required
def service_locations(request: HttpRequest) -> HttpResponse:
    """Своё место и зоны выезда — чтение и создание (макет 5, кадры 5.1–5.4).

    ``GET`` → ``{specialist_id, city, places[], areas[]}`` каталога как есть:
    у места — ``status`` (CONFIRMED / REVIEW_REQUIRED / INACTIVE), координаты
    либо ``null``, ``shown_to_clients_after_publication`` — только при
    CONFIRMED; у зоны — ``coverage`` (whole_city / later) и ``configured``.
    ``POST`` → место (``kind`` + ``address``, ``label``, ``note_for_client``)
    или зона (``kind=mobile`` + ``coverage``); ответ — readback.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()

    if request.method == "GET":
        try:
            data = client.get_service_locations(
                specialist_id=catalog_specialist_id(master), external_user_id=actor
            )
        except BookingBadRequestError as exc:
            return _location_refusal(exc)
        except BookingUnavailableError:
            return _error("locations_unavailable", "Место работы сейчас недоступно.", 503)
        return JsonResponse(_locations_payload(data))

    body = _read_json_object(request)
    if isinstance(body, HttpResponse):
        return body
    try:
        data = client.create_service_location(
            specialist_id=catalog_specialist_id(master), external_user_id=actor, fields=body
        )
    except BookingBadRequestError as exc:
        return _location_refusal(exc)
    except BookingUnavailableError:
        return _error("locations_unavailable", "Место работы сейчас недоступно.", 503)
    return JsonResponse(_locations_payload(data), status=201)


@csrf_exempt
@require_http_methods(["PATCH"])
@require_master_init_data
@_catalog_profile_required
def service_location_detail(request: HttpRequest, item_id: str) -> HttpResponse:
    """Изменить поля своего места или охват своей зоны — ``PATCH``; ответ — readback."""
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()

    body = _read_json_object(request)
    if isinstance(body, HttpResponse):
        return body
    try:
        data = client.patch_service_location(
            specialist_id=catalog_specialist_id(master),
            external_user_id=actor,
            item_id=str(item_id),
            fields=body,
        )
    except BookingBadRequestError as exc:
        return _location_refusal(exc)
    except BookingUnavailableError:
        return _error("locations_unavailable", "Место работы сейчас недоступно.", 503)
    return JsonResponse(_locations_payload(data))


def _locations_payload(data: Any) -> dict[str, Any]:
    """Форма для экрана — ровно то, что прислал каталог, без дорисовки."""
    if not isinstance(data, dict):
        return {"specialist_id": None, "city": "", "places": [], "areas": []}
    return {
        "specialist_id": data.get("specialist_id"),
        "city": data.get("city") or "",
        "places": [p for p in (data.get("places") or []) if isinstance(p, dict)],
        "areas": [a for a in (data.get("areas") or []) if isinstance(a, dict)],
    }


@csrf_exempt
@require_http_methods(["POST"])
@require_master_init_data
@_catalog_profile_required
def address_suggest(request: HttpRequest) -> HttpResponse:
    """Подсказки адреса (M12a, #476) — ``POST`` с телом ``{"q": "..."}``.

    Строка адреса — в теле, не в URL, и не в логе: это адрес мастера, часто
    домашний. Когда геокодер не настроен (стенд пилота: ключ пуст) или лёг,
    каталог отвечает 503 — здесь это ``{"available": false, "reason": …,
    "suggestions": []}`` с тем же 503, и экран падает в ручной ввод. Не 500
    и не выключатель клиента бронирования (см. ``suggest_address`` клиента).
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()

    body = _read_json_object(request)
    if isinstance(body, HttpResponse):
        return body
    q = body.get("q")
    if not isinstance(q, str) or not q.strip():
        return _error("validation_error", "q is required.", 400)
    try:
        data = client.suggest_address(
            specialist_id=catalog_specialist_id(master), external_user_id=actor, q=q.strip()
        )
    except BookingBadRequestError as exc:
        return _location_refusal(exc)
    except BookingUnavailableError:
        return JsonResponse(
            {"available": False, "reason": "unavailable", "suggestions": []}, status=503
        )
    if not data.get("available"):
        return JsonResponse(
            {"available": False, "reason": data.get("reason"), "suggestions": []},
            status=503 if data.get("reason") != "no_city" else 409,
        )
    return JsonResponse(
        {
            "available": True,
            "city": data.get("city"),
            "suggestions": [
                {"value": s.get("value"), "unrestricted_value": s.get("unrestricted_value")}
                for s in data.get("suggestions", [])
                if isinstance(s, dict)
            ],
        }
    )


# --- /canon-gap-requests (DRF-1802, M10) ----------------------------------


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_master_init_data
@_catalog_profile_required
def canon_gap_requests(request: HttpRequest) -> HttpResponse:
    """«Своя услуга» мастера = заявка о разрыве канона к владельцу (G6 / D6).

    Прокси в ``/internal/specialists/{id}/canon-gap-requests/`` каталога
    (M9): заявка живёт там и только там, второго хранилища в боте нет;
    ответ — то, что вернул каталог. Решает заявку только владелец в
    Django-admin каталога — у этого прокси нет ни PATCH, ни PUT, ни DELETE.

    Субъект — сам мастер (``X-External-User-ID`` его bot-личности), профиль —
    его ``CatalogMaster.id``; каталог пускает только к своему профилю.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()

    if request.method == "GET":
        try:
            data = client.list_canon_gap_requests(
                specialist_id=catalog_specialist_id(master), external_user_id=actor
            )
        except BookingBadRequestError as exc:
            return _canon_gap_refusal(exc)
        except BookingUnavailableError:
            return _error("catalog_unavailable", "Каталог сейчас недоступен.", 503)
        return JsonResponse({"requests": data.get("requests") or []})

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return _error("invalid_json", "Body must be JSON.", 400)
    if not isinstance(body, dict):
        return _error("validation_error", "Body must be an object.", 400)
    # DRF-2666: название и описание уходят в каталог как чужие данные —
    # нестроковое значение не превращается в текст ``"{'a': 1}"``, а
    # получает отказ этой же двери, до вызова каталога.
    for field in ("name", "description"):
        if body.get(field) is not None and not isinstance(body.get(field), str):
            return _error("validation_error", f"{field} must be a string.", 400)
    name = str(body.get("name") or "").strip()
    duration = body.get("duration_minutes")
    price = body.get("price")
    if (
        not name
        or not isinstance(duration, int)
        or isinstance(duration, bool)
        or duration < 1
        or price in (None, "")
    ):
        return _error("validation_error", "Нужны название, длительность в минутах и цена.", 400)

    try:
        data = client.create_canon_gap_request(
            specialist_id=catalog_specialist_id(master),
            external_user_id=actor,
            name=name,
            description=str(body.get("description") or ""),
            duration_minutes=duration,
            price=str(price),
        )
    except BookingBadRequestError as exc:
        return _canon_gap_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", "Каталог сейчас недоступен.", 503)
    return JsonResponse(
        {"request": data.get("request"), "similar": data.get("similar") or []}, status=201
    )


@require_http_methods(["GET"])
@require_master_init_data
@_catalog_profile_required
def canon_gap_similar(request: HttpRequest) -> HttpResponse:
    """Подсказка «похожая услуга» — канон по подтверждённым синонимам и имени.

    Только чтение: выбор «Выбрать эту услугу» / «Добавить мою» делает мастер
    на экране, связь здесь не создаётся.
    """
    name = (request.GET.get("name") or "").strip()
    if not name:
        return _error("validation_error", "name is required.", 400)
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    try:
        data = get_ayla_booking_client().similar_canon_templates(
            specialist_id=catalog_specialist_id(master),
            external_user_id=external_user_id_for(bot_user),
            name=name,
        )
    except BookingBadRequestError as exc:
        return _canon_gap_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", "Каталог сейчас недоступен.", 503)
    return JsonResponse({"similar": data.get("similar") or []})


@require_http_methods(["GET"])
@require_master_init_data
@_catalog_profile_required
def canon_gap_request_detail(request: HttpRequest, request_id: uuid.UUID) -> HttpResponse:
    """Одна своя заявка; чужая неотличима от несуществующей (404)."""
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    try:
        data = get_ayla_booking_client().get_canon_gap_request(
            specialist_id=catalog_specialist_id(master),
            external_user_id=external_user_id_for(bot_user),
            request_id=str(request_id),
        )
    except BookingBadRequestError as exc:
        return _canon_gap_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", "Каталог сейчас недоступен.", 503)
    return JsonResponse({"request": data.get("request")})


def _canon_gap_refusal(exc: BookingBadRequestError) -> HttpResponse:
    if exc.status_code == 403:
        return _error(
            "not_linked", "Профиль ещё не связан с каталогом — заявку пока некуда отправить.", 403
        )
    if exc.status_code == 404:
        return _error("not_found", "Заявка не найдена.", 404)
    if exc.status_code == 400:
        return _error("validation_error", "Проверьте название, длительность и цену.", 400)
    return _error("catalog_unavailable", "Каталог сейчас недоступен.", 502)


# --- GET/PATCH /accepting-bookings (DRF-1845) -------------------------------

_ACCEPTING_UNAVAILABLE = "Настройка приёма записей сейчас недоступна."


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_master_init_data
@_catalog_profile_required
def accepting_bookings(request: HttpRequest) -> HttpResponse:
    """«Принимаю записи / Не принимаю» — прокси в каталог (DRF-1845).

    Флаг живёт в каталоге (``SpecialistProfile.is_booking_enabled``) и только
    там — второй копии в боте нет; ответ — то, что каталог прочёл после
    записи. Субъект — сам мастер, как у часов (``working_hours``).

    Бот узнаёт о паузе на следующем синке каталога (≤15 мин): до этого
    мастер ещё виден клиентам в боте — экран говорит это словами, а не
    обещает мгновенного эффекта. Не путать с ``availability`` — там заявка
    на выходной.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()

    if request.method == "GET":
        try:
            data = client.get_accepting_bookings(
                specialist_id=catalog_specialist_id(master), external_user_id=actor
            )
        except BookingBadRequestError as exc:
            return _accepting_bookings_refusal(exc)
        except BookingUnavailableError:
            return _error("accepting_bookings_unavailable", _ACCEPTING_UNAVAILABLE, 503)
        return _accepting_bookings_response(data)

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return _error("invalid_json", "Body must be JSON.", 400)
    value = body.get("accepting_bookings") if isinstance(body, dict) else None
    if not isinstance(value, bool):
        return _error("validation_error", "accepting_bookings must be true or false.", 400)

    try:
        data = client.set_accepting_bookings(
            specialist_id=catalog_specialist_id(master), external_user_id=actor, accepting=value
        )
    except BookingBadRequestError as exc:
        return _accepting_bookings_refusal(exc)
    except BookingUnavailableError:
        return _error("accepting_bookings_unavailable", _ACCEPTING_UNAVAILABLE, 503)
    return _accepting_bookings_response(data)


def _accepting_bookings_response(data: dict[str, Any]) -> HttpResponse:
    """Ровно то, что прочёл каталог. Без флага в ответе — не «не принимаю»,
    а непрочитанный ответ: экран не должен нарисовать паузу, которой нет."""
    value = data.get("accepting_bookings") if isinstance(data, dict) else None
    if not isinstance(value, bool):
        return _error("accepting_bookings_unavailable", _ACCEPTING_UNAVAILABLE, 502)
    return JsonResponse({"accepting_bookings": value, "status": data.get("status")})


def _accepting_bookings_refusal(exc: BookingBadRequestError) -> HttpResponse:
    if exc.status_code == 403:
        return _error(
            "not_linked",
            "Профиль ещё не связан с каталогом — настроить приём записей пока нельзя.",
            403,
        )
    if exc.status_code == 409:
        return _error(
            "profile_not_active",
            "Профиль ещё не опубликован — принимать записи можно после проверки.",
            409,
        )
    if exc.status_code == 400:
        return _error("validation_error", "accepting_bookings must be true or false.", 400)
    return _error("accepting_bookings_unavailable", _ACCEPTING_UNAVAILABLE, 502)


# --- GET /reviews (DRF-1857) -----------------------------------------------

_REVIEWS_UNAVAILABLE = "Отзывы сейчас недоступны."

#: What a review row may carry to the screen. Anything else the catalog adds is
#: dropped here — the bot's own boundary, not a trust in the upstream shape.
_REVIEW_FIELDS = ("id", "rating", "text", "client_name", "service_name", "created_at")


@csrf_exempt
@require_http_methods(["GET"])
@require_master_init_data
@_catalog_profile_required
def reviews(request: HttpRequest) -> HttpResponse:
    """«Мои отзывы» — прокси в каталог (DRF-1857, карта кабинета K14).

    Отзывы живут в каталоге и только там — копии в боте нет. Субъект — сам
    мастер, как у часов и «Принимаю записи»: каталог отдаёт отзывы только
    своего профиля и журналирует чтение. Клиент в ответе — «Имя Ф.» /
    «Клиент» / ``null`` для анонимного; поля строки — белым списком
    :data:`_REVIEW_FIELDS`. Оценки нет, пока нет ни одного отзыва: ноль —
    это «нет данных», а не 0.0.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()
    try:
        data = client.get_specialist_reviews(
            specialist_id=catalog_specialist_id(master), external_user_id=actor
        )
    except BookingBadRequestError as exc:
        return _reviews_refusal(exc)
    except BookingUnavailableError:
        return _error("reviews_unavailable", _REVIEWS_UNAVAILABLE, 503)
    return _reviews_response(data)


def _reviews_response(data: dict[str, Any]) -> HttpResponse:
    """Число, оценка и строки ровно из ответа каталога — или 502, если его не прочесть.

    Без числа или списка это не «отзывов нет», а непрочитанный ответ: экран не
    должен нарисовать пустоту, которой нет."""
    count = data.get("review_count") if isinstance(data, dict) else None
    rows = data.get("reviews") if isinstance(data, dict) else None
    if not isinstance(count, int) or isinstance(count, bool) or not isinstance(rows, list):
        return _error("reviews_unavailable", _REVIEWS_UNAVAILABLE, 502)
    return JsonResponse(
        {
            "review_count": count,
            "rating": data.get("rating") if count > 0 else None,
            "reviews": [
                {field: row.get(field) for field in _REVIEW_FIELDS}
                for row in rows
                if isinstance(row, dict)
            ],
        }
    )


def _reviews_refusal(exc: BookingBadRequestError) -> HttpResponse:
    if exc.status_code == 403:
        return _error(
            "not_linked", "Профиль ещё не связан с каталогом — отзывы пока не прочесть.", 403
        )
    if exc.status_code == 404:
        return _error("not_found", "Профиль мастера не найден в каталоге.", 404)
    return _error("reviews_unavailable", _REVIEWS_UNAVAILABLE, 502)


# --- GET /onboarding/readiness --------------------------------------------


@require_http_methods(["GET"])
@require_master_init_data
def onboarding_readiness(request: HttpRequest) -> HttpResponse:
    """Чек-лист «Осталось настроить» — проекция по фактам (DRF-1794, M2).

    Read-only, без аудита и без хранимого состояния: см.
    :mod:`apps.master_api.services.onboarding_readiness`. Экран 01 и карточка
    «продолжить настройку» в ``/solo/my-day`` читают только это.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    # DRF-2370: место работы каталог отдаёт только под субъектом мастера.
    return JsonResponse(build_readiness(master, actor=external_user_id_for(bot_user)).as_dict())


# --- /publication/readiness, /publication, /publication/status (DRF-1797, M5) ---

_PUBLICATION_UNAVAILABLE = "Каталог сейчас недоступен — попробуйте позже."
_PUBLICATION_REFUSED_REASONS = frozenset(
    {"command_id_reused", "salon_publication_owner_managed", "no_workspace_tenant"}
)


def _publication_refusal(exc: BookingBadRequestError) -> HttpResponse:
    """Один перевод отказов публикации каталога (M4) на имена экрана — с их данными."""
    details = exc.details or {}
    if exc.status_code == 403:
        return _error("not_linked", "Профиль ещё не связан с каталогом.", 403)
    if exc.status_code == 404:
        if exc.code == "SPECIALIST_NOT_FOUND":
            return _error("specialist_not_found", "Профиль мастера не найден в каталоге.", 404)
        return _error("not_found", "Не найдено.", 404)
    if exc.status_code == 409:
        if exc.code == "PUBLICATION_NOT_READY":
            # Не ``_error_with``: у него третий параметр называется ``status``,
            # а готовность каталога несёт своё поле ``status`` (READY /
            # NOT_READY) — та же форма ответа, собранная без столкновения имён.
            return JsonResponse(
                {
                    "error": "not_ready",
                    "detail": "Профиль ещё не готов к публикации.",
                    "details": {
                        "status": details.get("status"),
                        "missing": list(details.get("missing") or []),
                    },
                },
                status=409,
            )
        if exc.code == "PUBLICATION_REFUSED":
            reason = details.get("reason")
            slug = reason if reason in _PUBLICATION_REFUSED_REASONS else "publication_refused"
            return _error_with(slug, "Публикация сейчас недоступна.", 409, reason=reason)
    if exc.status_code == 400:
        return _error("validation_error", "Каталог не принял запрос.", 400)
    return _error("catalog_refused", "Каталог отказал.", exc.status_code or 400)


@require_http_methods(["GET"])
@require_master_init_data
@_catalog_profile_required
def publication_readiness(request: HttpRequest) -> HttpResponse:
    """«Готов к публикации?» — прокси готовности каталога (M5; каталог M4 #453).

    Ответ — как его прислал каталог: READY / NOT_READY и поимённый ``missing``;
    бот его не пересчитывает. Субъект — сам мастер, профиль — его
    ``CatalogMaster.id``.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    try:
        data = get_ayla_booking_client().get_publication_readiness(
            specialist_id=catalog_specialist_id(master),
            external_user_id=external_user_id_for(bot_user),
        )
    except BookingBadRequestError as exc:
        return _publication_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _PUBLICATION_UNAVAILABLE, 503)
    return JsonResponse(data)


@csrf_exempt
@require_http_methods(["POST"])
@require_master_init_data
@_catalog_profile_required
def publication_publish(request: HttpRequest) -> HttpResponse:
    """«Опубликовать» — прокси команды каталога (M5; каталог M4 #453).

    ``command_id`` (UUID) присылает экран: повтор с тем же ключом безопасен,
    каталог вернёт ту же команду. Без ключа — 400 без вызова каталога.
    201 — только когда каталог сделал переход; повтор и «уже на проверке» — 200.
    ACTIVE ставит модератор — не эта команда.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    body = _json_object(request)
    command_id = body.get("command_id") if body is not None else None
    if not _is_uuid(command_id):
        return _error("validation_error", "Нужен command_id (UUID) — ключ повтора команды.", 400)
    try:
        data = get_ayla_booking_client().publish(
            specialist_id=catalog_specialist_id(master),
            external_user_id=external_user_id_for(bot_user),
            command_id=str(command_id),
        )
    except BookingBadRequestError as exc:
        return _publication_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _PUBLICATION_UNAVAILABLE, 503)
    created = bool(data.pop("created", False))
    return JsonResponse(data, status=201 if created else 200)


@require_http_methods(["GET"])
@require_master_init_data
@_catalog_profile_required
def publication_status(request: HttpRequest) -> HttpResponse:
    """«Проверить статус» — прокси статуса публикации каталога (M5; каталог M4 #453)."""
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    try:
        data = get_ayla_booking_client().get_publication_status(
            specialist_id=catalog_specialist_id(master),
            external_user_id=external_user_id_for(bot_user),
        )
    except BookingBadRequestError as exc:
        return _publication_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _PUBLICATION_UNAVAILABLE, 503)
    return JsonResponse(data)


# --- /services/selection, /services/<id>/offer, /services/<id> (DRF-1895, M10b) ---

_SELECTION_UNAVAILABLE = "Каталог сейчас недоступен."
#: Пределы каталога (#443 / #444) — проверяются здесь, чтобы заведомо
#: неверное тело не уходило в каталог; решает всё равно каталог.
_MAX_TEMPLATES_PER_CALL = 200
_OFFER_MIN_PRICE = Decimal("1")
_OFFER_DURATION_RANGE = (5, 480)
_SELECTION_REFUSED_REASONS = frozenset(
    {"salon_catalog_owner_managed", "no_workspace_tenant", "service_removed"}
)


@csrf_exempt
@require_http_methods(["GET", "POST"])
@require_master_init_data
@_catalog_profile_required
def service_selection(request: HttpRequest) -> HttpResponse:
    """«Выберите услуги» мастера-соло — прокси в каталог (M8a).

    Выбор живёт в каталоге и только там; ответ — состояние выбора, как его
    прислал каталог, со счётчиками ``selected`` / ``configured`` — бот их не
    пересчитывает. Субъект — сам мастер, профиль — его ``CatalogMaster.id``.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    actor = external_user_id_for(bot_user)
    client = get_ayla_booking_client()
    if request.method == "GET":
        try:
            data = client.get_service_selection(
                specialist_id=catalog_specialist_id(master), external_user_id=actor
            )
        except BookingBadRequestError as exc:
            return _selection_refusal(exc)
        except BookingUnavailableError:
            return _error("catalog_unavailable", _SELECTION_UNAVAILABLE, 503)
        return JsonResponse(data)
    body = _json_object(request)
    template_ids = body.get("template_ids") if body is not None else None
    if (
        not isinstance(template_ids, list)
        or not 1 <= len(template_ids) <= _MAX_TEMPLATES_PER_CALL
        or not all(_is_uuid(value) for value in template_ids)
    ):
        return _error("validation_error", "Нужен список template_ids: от 1 до 200 UUID.", 400)
    try:
        data = client.select_services(
            specialist_id=catalog_specialist_id(master),
            external_user_id=actor,
            template_ids=[str(value) for value in template_ids],
        )
    except BookingBadRequestError as exc:
        return _selection_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _SELECTION_UNAVAILABLE, 503)
    return JsonResponse(data, status=201 if data.get("created") else 200)


@csrf_exempt
@require_http_methods(["PUT"])
@require_master_init_data
@_catalog_profile_required
def service_offer(request: HttpRequest, salon_service_id: uuid.UUID) -> HttpResponse:
    """Цена и длительность выбранной услуги — прокси в каталог (M8b).

    Первая цена создаёт предложение мастера (201), следующие обновляют (200).
    Цена >= 1 (не больше двух знаков после запятой), длительность 5..480 минут.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    body = _json_object(request)
    price = body.get("price") if body is not None else None
    duration = body.get("duration_minutes") if body is not None else None
    low, high = _OFFER_DURATION_RANGE
    if (
        not _is_offer_price(price)
        or not isinstance(duration, int)
        or isinstance(duration, bool)
        or not low <= duration <= high
    ):
        return _error("validation_error", "Нужны цена от 1 и длительность от 5 до 480 минут.", 400)
    try:
        data = get_ayla_booking_client().put_service_offer(
            specialist_id=catalog_specialist_id(master),
            external_user_id=external_user_id_for(bot_user),
            salon_service_id=str(salon_service_id),
            price=str(price),
            duration_minutes=duration,
        )
    except BookingBadRequestError as exc:
        return _selection_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _SELECTION_UNAVAILABLE, 503)
    payload = dict(data)
    created = bool(payload.pop("created", False))
    return JsonResponse(payload, status=201 if created else 200)


@csrf_exempt
@require_http_methods(["DELETE"])
@require_master_init_data
@_catalog_profile_required
def selected_service(request: HttpRequest, salon_service_id: uuid.UUID) -> HttpResponse:
    """«Убрать из моих услуг» — прокси в каталог (M8b)."""
    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    try:
        data = get_ayla_booking_client().remove_service(
            specialist_id=catalog_specialist_id(master),
            external_user_id=external_user_id_for(bot_user),
            salon_service_id=str(salon_service_id),
        )
    except BookingBadRequestError as exc:
        return _selection_refusal(exc)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _SELECTION_UNAVAILABLE, 503)
    return JsonResponse(data)


def _json_object(request: HttpRequest) -> dict | None:
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _is_uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _is_offer_price(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return False
    exponent = amount.as_tuple().exponent
    return (
        amount.is_finite()
        and isinstance(exponent, int)
        and exponent >= -2
        and amount >= _OFFER_MIN_PRICE
    )


def _selection_refusal(exc: BookingBadRequestError) -> HttpResponse:
    """Один перевод отказов каталога M8 на имена экрана — с их данными."""
    details = exc.details or {}
    reason = details.get("reason")
    if exc.status_code == 403:
        return _error("not_linked", "Профиль ещё не связан с каталогом.", 403)
    if exc.status_code == 404:
        if exc.code == "SPECIALIST_NOT_FOUND":
            return _error("specialist_not_found", "Профиль мастера не найден в каталоге.", 404)
        if reason == "template_not_found":
            return _error_with(
                "template_not_found",
                "Некоторых услуг нет в каталоге.",
                404,
                template_ids=list(details.get("template_ids") or []),
            )
        if reason == "service_not_selected":
            return _error("service_not_selected", "Эта услуга не выбрана.", 404)
        return _error("not_found", "Не найдено.", 404)
    if exc.status_code == 409:
        if exc.code == "HAS_APPOINTMENTS":
            return _error_with(
                "has_future_appointments",
                "У услуги есть будущие записи.",
                409,
                count=details.get("count"),
            )
        if exc.code == "SERVICE_SELECTION_REFUSED":
            slug = reason if reason in _SELECTION_REFUSED_REASONS else "selection_refused"
            return _error_with(slug, "Выбор услуг сейчас недоступен.", 409, reason=reason)
    if exc.status_code == 400:
        return _error("validation_error", "Проверьте цену и длительность.", 400)
    return _error("catalog_unavailable", _SELECTION_UNAVAILABLE, 502)


def _error_with(slug: str, detail: str, status: int, **details: object) -> JsonResponse:
    """Отказ с данными — под ``details``, как их читает ``ApiError`` Mini App (DRF-1708)."""
    return JsonResponse({"error": slug, "detail": detail, "details": details}, status=status)


# --- GET /services/directions, /services/templates (DRF-1799, M7) -----------

_CANON_UNAVAILABLE = "Каталог услуг сейчас недоступен."

#: Строки направления и шаблона — белым списком. Экран 03 выбирает услуги
#: без цен и минут, поэтому ни цена, ни длительность из каталога до него не
#: доходят; что бы каталог ни добавил, экран получает только это.
_DIRECTION_FIELDS = ("id", "name", "slug", "icon", "sort_order")
_TEMPLATE_FIELDS = ("id", "name", "name_short", "is_popular", "category_id", "category_name")


def _pick(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: row.get(field) for field in fields}


@csrf_exempt
@require_http_methods(["GET"])
@require_master_init_data
def service_directions(request: HttpRequest) -> HttpResponse:
    """Направления канона для экрана 03 — прокси в каталог (DRF-1799, M7).

    Список — ровно ответ каталога ``/internal/services/directions/``: ни числа
    направлений, ни их кодов бот не знает и не держит. Оговорка #454 / G7:
    сегодня это корни канона, а не шесть направлений экрана 02; ответ G7 меняет
    данные каталога, а не этот прокси. Не прочитался — 502/503, а не пустой
    список.
    """
    client = get_ayla_booking_client()
    try:
        data = client.get_service_directions()
    except BookingBadRequestError:
        return _error("catalog_unavailable", _CANON_UNAVAILABLE, 502)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _CANON_UNAVAILABLE, 503)
    if not isinstance(data, list):
        return _error("catalog_unavailable", _CANON_UNAVAILABLE, 502)
    return JsonResponse(
        {"directions": [_pick(row, _DIRECTION_FIELDS) for row in data if isinstance(row, dict)]}
    )


@csrf_exempt
@require_http_methods(["GET"])
@require_master_init_data
def service_templates(request: HttpRequest) -> HttpResponse:
    """Шаблоны одного направления для экрана 03 — прокси в каталог (DRF-1799, M7).

    Каталог отдаёт всё поддерево направления одним запросом (M7a) — логики
    дерева в боте нет. Без ``direction_id`` (UUID) — 400 без вызова каталога;
    не направление — ``not_a_direction``, неизвестное — ``direction_not_found``.
    """
    direction_id = request.GET.get("direction_id")
    if not _is_uuid(direction_id):
        return _error("validation_error", "Нужен direction_id — UUID направления.", 400)
    client = get_ayla_booking_client()
    try:
        data = client.get_service_templates(direction_id=str(direction_id))
    except BookingBadRequestError as exc:
        if exc.status_code == 404:
            return _error("direction_not_found", "Направление не найдено в каталоге.", 404)
        if exc.status_code == 400 and exc.code == "NOT_A_DIRECTION":
            return _error("not_a_direction", "Это не направление каталога.", 400)
        return _error("catalog_unavailable", _CANON_UNAVAILABLE, 502)
    except BookingUnavailableError:
        return _error("catalog_unavailable", _CANON_UNAVAILABLE, 503)
    templates = data.get("templates") if isinstance(data, dict) else None
    if not isinstance(templates, list):
        return _error("catalog_unavailable", _CANON_UNAVAILABLE, 502)
    return JsonResponse(
        {
            "direction_id": str(direction_id),
            "templates": [
                _pick(row, _TEMPLATE_FIELDS) for row in templates if isinstance(row, dict)
            ],
        }
    )


# --- GET /dashboard --------------------------------------------------------


@require_http_methods(["GET"])
@require_master_init_data
def dashboard(request: HttpRequest) -> HttpResponse:
    """M1 master-mobile home aggregator (master-mobile §M1).

    Spec quote (§M1 layout block):

        «Screen M1 — Master mobile dashboard (home) … СЕЙЧАС … СЛЕДУЮЩИЙ
        КЛИЕНТ … ТРЕБУЮТ ВНИМАНИЯ (2) … СЕГОДНЯ … [🏠] [📅] [💬 2] [👤]»

    Single GET — composes :func:`apps.master_api.services.dashboard.build_dashboard`.
    Read-only; no audit row. Tenant TZ taken from
    :attr:`apps.tenancy.models.Tenant.timezone` (default Europe/Moscow,
    fallback UTC on invalid IANA names).
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    snapshot = build_dashboard(master, dj_timezone.now())
    return JsonResponse(snapshot.to_dict())


# --- M3 schedule + availability (PR Tier1.2) -------------------------------


def _parse_iso_date(raw: str):  # type: ignore[no-untyped-def]
    """Parse YYYY-MM-DD. Returns ``datetime.date | None`` (lazy import)."""

    from datetime import date

    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _parse_iso_datetime(raw: str) -> datetime | None:
    """Parse ISO datetime. Accepts trailing 'Z' (UTC). Returns None on bad input."""

    if not isinstance(raw, str) or not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # Naive — treat as UTC. Production clients always include TZ
        # via Mini App's locale-aware Date.toISOString().
        dt = dt.replace(tzinfo=dt_timezone.utc)
    return dt


def _maybe_send_manager_dm(*, tenant: Any, master: CatalogMaster, request_id: uuid.UUID) -> None:
    """DM «Анна просит выходной» управляющим салона — от салонного бота.

    Тонкая обёртка над
    :func:`apps.master_api.services.schedule.notify_manager_of_availability_request`:
    до DRF-2128 здесь жила своя копия той же логики (вьюхи были заняты
    DRF-1507), теперь копия одна. Имя оставлено — его держат
    ``transaction.on_commit`` ниже и подмены в тестах.
    """

    from apps.master_api.services.schedule import notify_manager_of_availability_request

    notify_manager_of_availability_request(tenant=tenant, master=master, request_id=request_id)


@csrf_exempt
@require_http_methods(["GET"])
@require_master_init_data
def schedule(request: HttpRequest) -> HttpResponse:
    """M3 schedule read — own bookings + free windows + conflicts over a range.

    Spec quote (master-mobile §M3 line 474):

        «`GET /api/master/schedule?from=...&to=...` — returns bookings
        + free/blocked slots + work hours for master»

    Spec quote (§M3 line 466):

        «Conflict (admin double-booked you): «⚠ Конфликт расписания —
        посмотрите» + tap → conversation with admin / banner with
        «уточнить у админа» button»

    Query params:
      from: YYYY-MM-DD (tenant-local). Defaults to today.
      to:   YYYY-MM-DD inclusive. Defaults to from + 7 days.

    Max range 31 days; wider → 400. ``from > to`` → 400.

    Cross-master + cross-tenant isolation enforced via
    :func:`require_master_init_data` + the service helper's explicit
    master_id + tenant_id filters.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    tenant = request.tenant  # type: ignore[attr-defined]

    # Resolve defaults in tenant-local TZ so «today» means today for
    # the master, not for UTC.
    from apps.tenancy.timezones import salon_zone

    tz = salon_zone(tenant)
    today_local = dj_timezone.now().astimezone(tz).date()

    raw_from = request.GET.get("from", "").strip()
    raw_to = request.GET.get("to", "").strip()

    if raw_from:
        from_date = _parse_iso_date(raw_from)
        if from_date is None:
            return _error("bad_request", "'from' must be YYYY-MM-DD", 400)
    else:
        from_date = today_local

    if raw_to:
        to_date = _parse_iso_date(raw_to)
        if to_date is None:
            return _error("bad_request", "'to' must be YYYY-MM-DD", 400)
    else:
        to_date = from_date + timedelta(days=DEFAULT_RANGE_DAYS - 1)

    if from_date > to_date:
        return _error("bad_request", "'from' must be <= 'to'", 400)
    if (to_date - from_date).days >= MAX_RANGE_DAYS:
        return _error(
            "bad_request",
            f"range exceeds {MAX_RANGE_DAYS} days",
            400,
        )

    # DRF-2902 — рамку расписания держит каталог, и он вправе отказать: нет
    # прав у того, от чьего имени читаем, салон не настроен, каталог недоступен.
    # Дашборд и заявка на доступность этот отказ разбирают; здесь его не ловил
    # никто, и мастер получал 500. Причина — в журнал, наружу одно имя.
    try:
        payload = build_schedule(
            master,
            from_date=from_date,
            to_date=to_date,
            now=dj_timezone.now(),
        )
    except SalonAPIError as exc:
        logger.warning(
            "master.schedule.frame_unreadable master=%s reason=%s",
            master.id,
            type(exc).__name__,
        )
        return _error("schedule_unavailable", "Расписание сейчас недоступно.", 503)
    return JsonResponse(payload.to_dict())


@csrf_exempt
@require_http_methods(["POST"])
@require_master_init_data
def availability_request(request: HttpRequest) -> HttpResponse:
    """M3 «Помечу как недоступно» — master proposes an off-time window.

    Spec quote (master-mobile §M3 line 458):

        «Mark unavailable / off-day: master taps empty slot → sheet
        `Помечу как недоступно` → confirmation → server marks slot
        blocked → owner notified (audit + bot DM)»

    Body:
      {
        "start": "<iso datetime>",
        "end":   "<iso datetime>",
        "reason_class": "vacation"|"sick"|"personal"|"other",
        "reason_text": ""  // optional, ≤200 chars
      }

    Returns 201 on success with the created request_id. Conflict
    against an existing approved exception → 400 «overlap». Invalid
    body → 400.

    Side effects:
      * Audit row: ``master.availability_change_requested``.
      * Event emit (same slug) for analytics fanout.
      * MAX DM to the salon manager's address post-commit. No-op when
        empty (degraded mode, matches reminder-escalation pattern).
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]
    tenant = request.tenant  # type: ignore[attr-defined]

    body = _parse_json_body(request)
    if isinstance(body, JsonResponse):
        return body

    start = _parse_iso_datetime(body.get("start") or "")
    end = _parse_iso_datetime(body.get("end") or "")
    if start is None or end is None:
        return _error("bad_request", "start + end must be ISO datetimes", 400)

    reason_class = (body.get("reason_class") or "").strip()
    reason_text = (body.get("reason_text") or "").strip()

    try:
        with transaction.atomic():
            req = request_availability_change(
                master,
                start=start,
                end=end,
                reason_class=reason_class,
                reason_text=reason_text,
                actor=bot_user,
            )
            payload = {
                "tenant_id": str(master.tenant_id),
                "master_id": str(master.id),
                "request_id": str(req.id),
                "bot_user_id": str(bot_user.id),
                "requested_start": (
                    req.requested_start.isoformat() if req.requested_start else None
                ),
                "requested_end": (req.requested_end.isoformat() if req.requested_end else None),
                "reason_class": req.reason_class,
            }
            write_audit(
                MASTER_AVAILABILITY_CHANGE_REQUESTED,
                target="scheduling.ScheduleChangeRequest",
                target_id=req.id,
                payload=payload,
                actor_id=bot_user.id,
            )
            emit(
                MASTER_AVAILABILITY_CHANGE_REQUESTED,
                properties=payload,
            )

            request_id = req.id
            solo = is_solo_provider(tenant)
            if not solo:
                transaction.on_commit(
                    lambda: _maybe_send_manager_dm(
                        tenant=tenant,
                        master=master,
                        request_id=request_id,
                    )
                )
    except AvailabilityRequestError as exc:
        return _error(exc.slug, exc.detail, 400)

    if solo:
        # DRF-1816 (M24, карта P69/P71) — соло: владелец = мастер, и
        # «заявка владельцу» была бы заявкой самому себе. Выходной ставится
        # одним действием: та же материализация, что у одобрения владельцем
        # (в Ayla при включённом флаге, локально при выключенном), с тем же
        # автором в аудите. Отказ (записи в это время, Ayla недоступна) —
        # честно наружу, заявка при этом не остаётся висеть «на решении».
        try:
            approve_availability_request(
                request_id=req.id,
                tenant_id=master.tenant_id,
                actor=None,
                actor_bot_user_id=bot_user.id,
                actor_bot_user=bot_user,
                actor_role="owner",
            )
        except AvailabilityDecisionError as exc:
            req.delete()
            return _error(exc.slug, exc.detail, exc.status)
        req.refresh_from_db()

    return JsonResponse(
        {
            "request_id": str(req.id),
            "status": req.status,
            "requested_start": (req.requested_start.isoformat() if req.requested_start else None),
            "requested_end": (req.requested_end.isoformat() if req.requested_end else None),
            "reason_class": req.reason_class,
            "created_at": req.created_at.isoformat(),
            # DRF-1816 — соло: выходной уже стоит, ждать некого.
            "applied": bool(solo),
        },
        status=201,
    )


@require_http_methods(["GET"])
@require_master_init_data
def availability_pending(request: HttpRequest) -> HttpResponse:
    """M3 list of master's own pending + recently-decided requests.

    Spec quote (master-mobile §M3 line 476):

        «`GET /api/master/availability/pending` — list of pending
        availability changes»

    Filter: pending OR (decided within last 14 days). Ordered
    created_at desc. Read-only — no audit, no event emit.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    items = list_pending_requests(master, now=dj_timezone.now())
    return JsonResponse({"items": items})


# --- DRF-1528: переписка мастер↔клиент снята ------------------------------


@csrf_exempt
def conversations_retired(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
    """Девять прежних ручек переписки отвечают 410 Gone.

    Почему не 404: молчание неотличимо от опечатки в адресе, и следующий,
    кто увидит его в логе, пойдёт искать маршрут. Почему не 500: он зовёт
    повторить запрос, хотя повторять нечего — ручки больше нет.
    Прецедент — ``apps.integrations.yookassa_retired`` (#732): 410 ради
    громкости в логах и соответствия RFC 9110 §15.5.11.

    Личность не разбирается: ручка снята для всех, и 401 вместо 410 только
    отправил бы звонящего чинить не то.
    """

    logger.info(
        "master_api.conversations.retired path=%s method=%s",
        request.path,
        request.method,
    )
    return JsonResponse(
        {
            "error": "master_client_chat_retired",
            "detail": (
                "Прямой переписки мастера с клиентом нет (OD-7). "
                "Поверхность снята в DRF-1255, ручки — в DRF-1528."
            ),
        },
        status=410,
    )


# --- M7 notification preferences (Bundle B / item 3) -----------------------


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
@require_master_init_data
def notification_prefs(request: HttpRequest) -> HttpResponse:
    """M7 per-master notification toggles + quiet-hours window.

    Spec quote (master-mobile §M7 line 835):

        «Settings persisted server-side (also writes to MAX bot
        subscription DB)»

    Spec quote (master-mobile §M7 line 805):

        «Срочно (HUMAN_LOCKED) … нельзя выключить»

    * ``GET``   — returns the master's prefs. First call lazily
      creates the row with §M7 defaults; second call returns the
      existing row without duplicate insert. No audit (read-only).
    * ``PATCH`` — partial update with a JSON body. Validation:
      - unknown keys → 400 ``bad_request``
      - non-bool toggle / non-``HH:MM`` time → 400 ``bad_request`` /
        ``time_invalid``
      - ``urgent=False`` → 400 ``urgent_forced_on``
      - quiet hours enabled + ``quiet_start == quiet_end`` → 400
        ``time_invalid``
      - quiet hours enabled + ``quiet_start > quiet_end`` is LEGAL
        (overnight window per §M7 default 21:00 → 09:00)
      Successful PATCH writes one ``master.notification_prefs_updated``
      audit row with a ``changes`` diff. No-op PATCH (caller sent
      only unchanged values) returns 200 without audit churn.

    The MAX bot subscription DB write hinted at by §835 is deferred —
    bot-platform does not own the out-of-band push channel; MAX has no
    push beyond chat per the platform capabilities memo.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    bot_user: BotUser = request.bot_user  # type: ignore[attr-defined]

    if request.method == "GET":
        prefs = get_or_create_prefs(master)
        return JsonResponse({"prefs": serialise_prefs(prefs)})

    # PATCH
    body = _parse_json_body(request)
    if isinstance(body, JsonResponse):
        return body

    try:
        prefs = update_prefs(master, patch=body, actor=bot_user)
    except NotificationPrefsError as exc:
        return _error(exc.slug, exc.detail, 400)

    return JsonResponse({"prefs": serialise_prefs(prefs)})


# --- Tier 2 read-only Клиенты / Услуги (master-solo-surface §4.3 / §4.4) ---


@require_http_methods(["GET"])
@require_master_init_data
def customers_list(request: HttpRequest) -> HttpResponse:
    """Read-only customer roster for the calling master (Tau §4.3 P0 tab).

    Aggregates the master's attended visits in the booking mirror
    (:class:`apps.booking.RemoteBookingProxy`, DRF-1138) grouped by
    ``bot_user_id``. See :func:`apps.master_api.services.customers.list_master_customers`
    for the field shape + counting rules. Tenant scope is enforced by
    :func:`require_master_init_data`; the service layer adds an explicit
    ``tenant_id`` filter as defence-in-depth.

    Phase 1 Tier 2 scope:
      * Read-only — no notes CRUD, no detail screen.
      * No pagination — Phase 1 pilot rosters are bounded.

    **No customer phone, in any form** — not full, not masked, not the
    last N digits (owner decision OD-W2-2 / DRF-1360). A phone-reveal
    endpoint is out of scope, not deferred: it must not be built without a
    new separate owner decision on PII. Enforced across the whole master
    surface by ``apps/master_api/tests/test_pii_boundary.py``.

    Response shape (always 200 on auth pass):

    .. code-block:: json

        {"customers": [...]}

    Empty array when the master has no bookings yet.

    With ``?q=`` (DRF-2154) the same route answers the booking-flow search
    instead: ``{"results": [{id, name «Анна П.», last_visit_date, named}]}``
    — see :func:`apps.master_api.views_bookings.search_customers`.
    """

    query = (request.GET.get("q") or "").strip()
    if query:
        # DRF-2154 (М-2): поиск клиента для записи — имя + инициал + дата
        # последнего визита у этого мастера; телефона нет ни на входе, ни
        # на выходе. Один маршрут на ростер и поиск.
        from apps.master_api.views_bookings import search_customers

        return search_customers(request, query)

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    items = list_master_customers(master=master)
    return JsonResponse({"customers": items})


@require_http_methods(["GET"])
@require_master_init_data
def catalog_list(request: HttpRequest) -> HttpResponse:
    """Read-only services list for the calling master (Tau §4.4 P0 tab).

    Sourced from the :class:`apps.catalog.models.MasterService` mapping
    (PR #518). See :func:`apps.master_api.services.catalog.list_master_services`
    for the field shape + filtering rules.

    Phase 1 Tier 2 scope:
      * Read-only — no edit / add / archive. Mutations belong to Ayla per
        ADR-0009 §Hard rule #4 (no new transactional domains here).
      * Inactive (archived) services hidden.
      * Categories derived from slug prefix (best-effort).

    Response shape (always 200 on auth pass):

    .. code-block:: json

        {"services": [...]}

    Empty array when the master has no service mappings.
    """

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    items = list_master_services(master=master)
    return JsonResponse({"services": items})


# --- Billing status (C2) + payout preview (C3) proxies (pilot 2026-08-15) ---


def _billing_proxy_response(result: BillingProxyResult) -> JsonResponse:
    """Map a :class:`BillingProxyResult` onto HTTP.

    OK passes the contract ``data`` through verbatim (C2/C3 frozen
    field set — the proxy adds and reshapes nothing). Failure slugs:

    * ``specialist_mapping_unavailable`` → 503 (mirror carries no
      SpecialistProfile id yet — open contract gap, see
      :mod:`apps.master_api.services.billing`);
    * ``specialist_not_found`` → 404 (upstream contract 404);
    * ``billing_upstream_unavailable`` → 502 (5xx / network / auth).
    """
    if result.status is ProxyStatus.OK:
        return JsonResponse({"data": result.payload})
    if result.status is ProxyStatus.MAPPING_UNAVAILABLE:
        return _error(
            "specialist_mapping_unavailable",
            "specialist id mapping is not synced yet",
            503,
        )
    if result.status is ProxyStatus.NOT_FOUND:
        return _error(
            "specialist_not_found",
            "specialist not found or not accessible",
            404,
        )
    if result.status is ProxyStatus.CLIENT_ERROR:
        return _error(
            "validation_error",
            "request rejected by billing upstream",
            400,
        )
    if result.status is ProxyStatus.CONFLICT:
        return _error(
            "no_debt",
            "no outstanding debt",
            409,
        )
    return _error(
        "billing_upstream_unavailable",
        "billing upstream is temporarily unavailable",
        502,
    )


@require_http_methods(["GET"])
@require_master_init_data
def billing_status(request: HttpRequest) -> HttpResponse:
    """C2 proxy — subscription status / fees / last invoice for the
    session master (frozen contract PILOT_CONTRACTS §3)."""

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    return _billing_proxy_response(billing_status_for_master(master))


@require_http_methods(["GET"])
@require_master_init_data
def payout_preview(request: HttpRequest) -> HttpResponse:
    """C3 proxy — pending payout amount + per-appointment breakdown
    for the session master (frozen contract PILOT_CONTRACTS §4)."""

    master: CatalogMaster = request.master  # type: ignore[attr-defined]
    return _billing_proxy_response(payout_preview_for_master(master))


@csrf_exempt
@require_http_methods(["POST"])
@require_master_init_data
def billing_pay_debt(request: HttpRequest) -> HttpResponse:
    """One-shot debt collection (past_due CTA) — proxy to Ayla pay-debt.

    Body: ``{"return_url": "<https url>"}`` — optional here: upstream
    requires it ONLY when no payment method is saved (redirect
    re-binding), and the bot can't know which case applies. Response:
    verbatim ``{payment_id, invoice_id, confirmation_url, amount,
    status, subscription_status}``.

    Verified binding (AMD-005): the ayla key resolves from the SESSION
    master; a client-supplied specialist_id/ayla_user_id that does not
    match is 403. 409 ``no_debt`` when there's nothing to pay.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return _error("malformed", "body is not valid JSON", 400)
    if not isinstance(body, dict):
        return _error("malformed", "body must be a JSON object", 400)

    supplied = body.get("specialist_id") or body.get("ayla_user_id")
    if supplied and str(supplied) != str(master.ayla_user_id or ""):
        logger.warning(
            "master_api.billing.pay_debt.foreign_specialist master_id=%s",
            master.pk,
        )
        return _error("forbidden", "specialist_id does not match the session identity", 403)

    # DRF-2681: значение уходит в платёжный контур каталога — нестроковое
    # получает отказ этой двери, а не становится текстом "{'a': 1}".
    if body.get("return_url") is not None and not isinstance(body.get("return_url"), str):
        return _error("malformed", "return_url must be a string", 400)
    return_url = str(body.get("return_url") or "").strip()

    return _billing_proxy_response(pay_debt_for_master(master, return_url=return_url))


@csrf_exempt
@require_http_methods(["POST"])
@require_master_init_data
def billing_card_setup(request: HttpRequest) -> HttpResponse:
    """D7 card binding start — proxy to Ayla card-setup (money path).

    Body: ``{"tariff": "solo"|"salon", "return_url": "<https url>"}``.
    Response: verbatim ``{confirmation_url}`` — the miniapp opens it in
    a webview to finish the first payment with save_payment_method.

    Verified binding: the ayla key resolves from the SESSION master
    (AMD-005); a client-supplied specialist_id/ayla_user_id that does
    not match the session is 403. Local pre-validation mirrors the
    upstream contract (tariff choices + non-empty return_url) so a
    caller bug fails before the wire.
    """
    master: CatalogMaster = request.master  # type: ignore[attr-defined]

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return _error("malformed", "body is not valid JSON", 400)
    if not isinstance(body, dict):
        return _error("malformed", "body must be a JSON object", 400)

    supplied = body.get("specialist_id") or body.get("ayla_user_id")
    if supplied and str(supplied) != str(master.ayla_user_id or ""):
        logger.warning(
            "master_api.billing.card_setup.foreign_specialist master_id=%s",
            master.pk,
        )
        return _error("forbidden", "specialist_id does not match the session identity", 403)

    # DRF-2681: значение уходит в платёжный контур каталога — нестроковое
    # получает отказ этой двери, а не становится текстом "{'a': 1}".
    if body.get("return_url") is not None and not isinstance(body.get("return_url"), str):
        return _error("validation_error", "return_url must be a string", 400)
    tariff = str(body.get("tariff") or "")
    return_url = str(body.get("return_url") or "").strip()
    if tariff not in ("solo", "salon") or not return_url:
        return _error(
            "validation_error",
            "body must include tariff (solo|salon) and return_url",
            400,
        )

    return _billing_proxy_response(
        card_setup_for_master(master, tariff=tariff, return_url=return_url)
    )
