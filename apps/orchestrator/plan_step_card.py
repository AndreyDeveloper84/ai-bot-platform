"""Шаг плана → услуга → время → запись, в чате (DRF-2885, часть А).

Задание владельца: человек может «выполнить доступное действие … через подбор
услуги и запись»; приёмка, действие 5 — «перейти от разрешённого шага к
услуге и создать тестовую запись».

### Путь

1. под сохранённым планом («мой план») — кнопка на каждый шаг;
2. тап по шагу → каталог отдаёт услуги, которыми шаг можно выполнить
   (:func:`_show_offers`); кнопка — на каждую пару «услуга × мастер»;
3. тап по услуге → сначала читается свободное время мастера, и только если
   оно есть — выбор фиксируется в каталоге и показывается ближайший день
   (:func:`_choose_offer`);
4. тап по времени → запись в каталоге с блоком происхождения «шаг плана»
   (:func:`_book_slot`).

Выбор услуги и времени — всегда нажатие человека на КОНКРЕТНУЮ кнопку: модель
здесь не участвует вовсе, и ничего не выбирается за человека.

### Зеркало каталога не участвует в выборе и записи

Существующие пути записи бота ищут услугу и мастера в зеркале каталога; для
шага плана этого делать нельзя — услуга может быть помечена синтетической и в
зеркало не попадает по построению. Все идентификаторы (услуга салона, мастер)
и все слова для показа (услуга, салон, мастер, цена, длительность, адрес)
берутся из ответа каталога о кандидатах и держатся в состоянии разговора.
Единственное чтение зеркала — салон настоящей услуги ради правила предоплаты
и кнопка обычной записи (раздел «Деньги»); синтетической услуги оно не касается.

### Что едет с каждым вызовом

* гейт согласия (DRF-2967) — первой строкой каждого входа;
* четвёрка безопасности: тройка вердикта ЭТОГО хода и длительное ограничение
  S1 (``none`` / ``open`` / ``stop``). Каталог закрывает по нему услугу и
  запись; сборка и просмотр плана им не закрыты;
* основание обработки (``consent``).

### Деньги

Запись от шага создаётся только БЕЗ предоплаты (решение владельца 08.11.2026,
вариант А, DRF-2868): карточка шага не умеет вести запись, ждущую оплаты.

* синтетическая услуга — без предоплаты всегда («реальные списания не
  выполнять», решение 08.10);
* настоящая услуга — решает то же правило, что у обычной записи
  (``apps.skills.booking.tools._resolve_payment_required``): салон из
  ``BOOKING_NO_PREPAYMENT_TENANTS`` записывается без предоплаты. Салон варианта
  читается из зеркала по идентификатору услуги каталога — это единственное
  место ветки, где зеркало участвует, и только ради настройки салона;
* салон вне списка, либо услуги нет в зеркале (салон неизвестен) — запись от
  шага не создаётся и выбор в каталоге не фиксируется: человеку предлагается
  обычная запись на ту же услугу (:data:`PLAN_STEP_BOOKING_VIA_REGULAR`).
  Неизвестное не читается как «без предоплаты».

### Слова

Слова каталога показываются как есть. Всё остальное — имя исхода с пометкой
«тест»: слов владельца для этих мест нет. Пометка синтетики — пример
владельца (решение 08.10): «Допущено для теста · синтетические данные».
Слова переадресации на обычную запись — из решения владельца 08.11.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from apps.skills.base import SkillResult

logger = logging.getLogger(__name__)

CB_STEP_PREFIX = "cb:plan:step:"
CB_OFFER_PREFIX = "cb:plan:offer:"
CB_SLOT_PREFIX = "cb:plan:slot:"
CB_DAY_PREFIX = "cb:plan:day:"
STEP_CALLBACK_RE = re.compile(r"^cb:plan:(step|offer|slot|day):([0-9a-f]{8}):([0-9]{1,2})$")

#: Свой ключ в ``Conversation.skill_state``.
STATE_KEY = "plan_engine_step"

#: Пометка синтетической услуги — пример владельца (решение 08.10, п.4).
SYNTHETIC_MARK = "Допущено для теста · синтетические данные"

#: Имена исходов, которые рождаются здесь.
PLAN_STEP_OFFERS = "PLAN_STEP_OFFERS"
PLAN_STEP_SLOTS = "PLAN_STEP_SLOTS"
PLAN_STEP_NO_SLOTS = "PLAN_STEP_NO_SLOTS"
PLAN_STEP_BOOKED = "PLAN_STEP_BOOKED"
PLAN_STEP_EXPIRED = "PLAN_STEP_EXPIRED"
PLAN_STEP_BOOKING_VIA_REGULAR = "PLAN_STEP_BOOKING_VIA_REGULAR"
PLAN_STEP_BOOKING_FAILED = "PLAN_STEP_BOOKING_FAILED"
HEALTH_CHECK_REQUIRED = "HEALTH_CHECK_REQUIRED"
AYLA_LINK_UNAVAILABLE = "AYLA_LINK_UNAVAILABLE"

#: Переадресация на обычную запись — слова решения владельца 08.11 (вариант А).
REGULAR_BOOKING_TEXT = (
    "Запись через план пока доступна не во всех салонах. "
    "Записаться на эту услугу можно обычным способом."
)
REGULAR_BOOKING_BUTTON = "Записаться обычным способом"

#: Сколько вариантов и времён показывается кнопками за раз.
MAX_OFFERS = 8
MAX_SLOTS = 8
#: Сколько дней со свободным временем предлагается на выбор.
MAX_DAYS = 7
#: На сколько дней вперёд ищется ближайший день со свободным временем.
SLOT_HORIZON_DAYS = 14

#: Отказ каталога по основанию обработки в ручке записи → имя гейта плана.
_BASIS_REFUSALS = {
    "DELETION_IN_PROGRESS": "PLAN_DELETION_REQUESTED",
    "CONSENT_REQUIRED": "PLAN_CONSENT_REQUIRED",
}

TurnSafetyProvider = Callable[[], Any]


def is_step_callback(text: str) -> bool:
    return bool(STEP_CALLBACK_RE.match((text or "").strip()))


def _hex8(value: Any) -> str:
    return str(value or "").replace("-", "")[:8].lower()


def step_buttons(plan: dict[str, Any], labels: dict[str, str]) -> list[dict[str, str]]:
    """Кнопки шагов под сохранённым планом: подпись — слова каталога.

    Кнопка есть только у шага, у которого есть подпись и который ещё не
    доведён до записи; у плана без идентификатора кнопок нет.
    """
    token = _hex8(plan.get("plan_id"))
    raw_revision = plan.get("revision")
    steps = raw_revision.get("steps") if isinstance(raw_revision, dict) else None
    if len(token) != 8 or not isinstance(steps, list):
        return []
    out: list[dict[str, str]] = []
    for index, step in enumerate(steps[:MAX_OFFERS]):
        key = str(step.get("capability_ref") or "") if isinstance(step, dict) else ""
        label = labels.get(key)
        if label:
            out.append({"label": label, "callback": f"{CB_STEP_PREFIX}{token}:{index}"})
    return out


# ─── состояние ───────────────────────────────────────────────────────────


def _read(conversation: Any) -> dict[str, Any] | None:
    state = getattr(conversation, "skill_state", None)
    row = state.get(STATE_KEY) if isinstance(state, dict) else None
    return row if isinstance(row, dict) else None


def _write(conversation: Any, value: dict[str, Any] | None) -> None:
    from apps.orchestrator.open_question import write_conversation_state

    if value is None and _read(conversation) is None:
        return
    write_conversation_state(conversation, STATE_KEY, value)


# ─── общее для входов ────────────────────────────────────────────────────


def _named(outcome: str) -> SkillResult:
    from apps.orchestrator.plan_engine_card import _named as named

    return named(outcome)


def _reply(lines: list[str], outcome: str, buttons: list[dict[str, str]]) -> SkillResult:
    from apps.orchestrator.discovery import keyboard_envelope
    from apps.orchestrator.next_steps import menu_button, next_step_action_data
    from apps.orchestrator.plan_engine_card import TEST_MARK

    kind = "plan_engine_step"
    return SkillResult(
        reply_text="\n".join([*lines, "", f"{outcome} · {TEST_MARK}"]),
        action_type=kind,
        action_data=keyboard_envelope(buttons) or next_step_action_data(menu_button()),
        meta={"reply_kind": kind, "plan_outcome": outcome},
    )


def s1_restriction_of(bot_user: Any) -> str:
    """Длительное ограничение S1 этого ЧЕЛОВЕКА словом каталога.

    ``none`` — ограничения нет; иначе ``open`` или ``stop``. Сбой чтения —
    ``stop``: молчание об ограничении не читается как его отсутствие.

    Ограничение хранится на записи, а записей у человека несколько: чат пишет
    на глобальную, экран Mini App несёт запись салона приложения. Поэтому
    читаются все записи человека — тем же списком, что у гейта согласия, — и
    побеждает более строгое: ``stop`` на любой записи — ``stop``, иначе
    ``open`` на любой — ``open``. Запись запроса сама по себе ответом «нет»
    не является (H5: ограничение не снимается сменой поверхности).
    """
    try:
        from apps.consent.services import person_channel_shells
        from apps.orchestrator.safety.s1_restriction import restriction

        found = [restriction(record) for record in person_channel_shells(bot_user)]
    except Exception:  # noqa: BLE001 — не прочитали → закрыто
        logger.warning("orchestrator.plan_step_card.s1_read_failed", exc_info=True)
        return "stop"
    statuses = {one.status for one in found if one is not None}
    if not statuses:
        return "none"
    return "stop" if "stop" in statuses else "open"


def _four(bot_user: Any, turn_safety: TurnSafetyProvider | None) -> dict[str, Any] | None:
    """Четвёрка безопасности шага — или ``None``, если тройки хода нет."""
    safety = turn_safety() if turn_safety is not None else None
    if safety is None:
        return None
    return {
        "safety_state": safety.safety_state,
        "safety_policy_version": safety.safety_policy_version,
        "evaluated_at_revision": safety.evaluated_at_revision,
        "s1_restriction": s1_restriction_of(bot_user),
    }


def _basis(bot_user: Any) -> dict[str, str] | None:
    from apps.orchestrator.plan_gate import plan_consent_basis

    return plan_consent_basis(bot_user)


def _gate(bot_user: Any) -> SkillResult | None:
    from apps.orchestrator.plan_gate import plan_processing_refusal

    outcome = plan_processing_refusal(bot_user)
    return None if outcome is None else _named(outcome)


def _plan_refusal(exc: Exception, trace_id: str, door: str) -> SkillResult:
    """Отказ клиента плана → исход по имени. Имена — каталога, где они есть."""
    from apps.integrations.ayla.plan_engine_client import (
        PlanConsentRequiredError,
        PlanDeletionInProgressError,
        PlanEngineContractError,
        PlanNotFoundError,
        PlanStepNotExecutableError,
        PlanStepResolutionRefusedError,
    )
    from apps.orchestrator.plan_engine_card import PLAN_ENGINE_UNAVAILABLE
    from apps.orchestrator.plan_gate import PLAN_CONSENT_REQUIRED, PLAN_DELETION_REQUESTED

    if isinstance(exc, PlanDeletionInProgressError):
        return _named(PLAN_DELETION_REQUESTED)
    if isinstance(exc, PlanConsentRequiredError):
        return _named(PLAN_CONSENT_REQUIRED)
    if isinstance(exc, PlanStepNotExecutableError):
        return _named(f"PLAN_STEP_NOT_EXECUTABLE:{exc.reason}")
    if isinstance(exc, PlanStepResolutionRefusedError):
        return _named(f"PLAN_STEP_RESOLUTION_REFUSED:{exc.reason}")
    if isinstance(exc, PlanNotFoundError):
        return _named(PLAN_STEP_EXPIRED)
    if isinstance(exc, PlanEngineContractError):
        logger.error(
            "orchestrator.plan_step_card.contract_violation door=%s trace=%s reason=%s",
            door,
            trace_id,
            exc.reason,
        )
        return _named("PLAN_CONTRACT_VIOLATION")
    logger.warning(
        "orchestrator.plan_step_card.failed door=%s trace=%s class=%s",
        door,
        trace_id,
        type(exc).__name__,
    )
    return _named(PLAN_ENGINE_UNAVAILABLE)


# ─── вход ────────────────────────────────────────────────────────────────


def try_handle_plan_step(
    *,
    text: str,
    bot_user: Any,
    conversation: Any,
    trace_id: str,
    turn_safety: TurnSafetyProvider | None,
) -> SkillResult | None:
    """Тапы шага, услуги и времени; ``None`` — не наше (форма / механизм выключен)."""
    from apps.orchestrator.plan_engine_card import plan_open_for

    match = STEP_CALLBACK_RE.match((text or "").strip())
    if match is None or not plan_open_for(bot_user):
        return None
    return _dispatch(
        kind=match.group(1),
        token=match.group(2),
        index=int(match.group(3)),
        bot_user=bot_user,
        conversation=conversation,
        trace_id=trace_id,
        turn_safety=turn_safety,
    )


def _dispatch(
    *,
    kind: str,
    token: str,
    index: int,
    bot_user: Any,
    conversation: Any,
    trace_id: str,
    turn_safety: TurnSafetyProvider | None,
) -> SkillResult:
    """Одно ядро на чат и экран: гейт, состояние, четвёрка, действие.

    ``kind`` — ``step`` (услуги для шага), ``offer`` (выбор услуги), ``day``
    (другой день для времени), ``slot`` (запись на время). Порядок проверок общий: гейт согласия — первым; затем
    состояние разговора («устарело» раньше, чем читается вердикт); затем
    четвёрка безопасности; затем каталог.
    """
    from apps.orchestrator.plan_engine_card import SAFETY_INPUT_UNAVAILABLE

    refusal = _gate(bot_user)
    if refusal is not None:
        return refusal

    if kind == "step":
        four = _four(bot_user, turn_safety)
        if four is None:
            return _named(SAFETY_INPUT_UNAVAILABLE)
        return _show_offers(bot_user, conversation, trace_id, four, token, index)

    waiting = _read(conversation)
    if waiting is None or _hex8(waiting.get("search_id")) != token:
        return _named(PLAN_STEP_EXPIRED)
    four = _four(bot_user, turn_safety)
    if four is None:
        return _named(SAFETY_INPUT_UNAVAILABLE)
    if kind == "offer":
        return _choose_offer(bot_user, conversation, trace_id, four, waiting, index)
    if kind == "day":
        return _choose_day(conversation, trace_id, waiting, index)
    return _book_slot(bot_user, conversation, trace_id, four, waiting, index)


@dataclass(frozen=True, slots=True)
class StepAction:
    """Чем кончилось действие с шагом — для показа вне чата.

    ``name`` — имя исхода (``PLAN_STEP_OFFERS`` / ``PLAN_STEP_SLOTS`` /
    ``PLAN_STEP_BOOKED`` или имя отказа, в том числе причина каталога).
    ``state`` — состояние пути после действия: варианты, выбранный вариант,
    времена и опознаватель подбора; ``None`` — пути нет.
    """

    name: str
    state: dict[str, Any] | None

    @property
    def token(self) -> str:
        return _hex8((self.state or {}).get("search_id"))


def step_action(
    *,
    kind: str,
    token: str,
    index: int,
    bot_user: Any,
    conversation: Any,
    trace_id: str,
    safety: Any,
) -> StepAction:
    """То же действие с шагом, что нажатие в чате, — для экрана Mini App.

    Экран и чат идут одним ядром (:func:`_dispatch`) и делят одно состояние
    разговора: начатое на экране можно продолжить в чате и наоборот.

    ``safety`` — тройка вердикта, которую несёт экран: последнего хода
    разговора; ``None`` — каталог не спрашивается.
    """
    from apps.orchestrator.plan_engine_card import PLAN_ENGINE_UNAVAILABLE, plan_open_for

    if not plan_open_for(bot_user) or kind not in ("step", "offer", "day", "slot"):
        return StepAction(PLAN_ENGINE_UNAVAILABLE, None)
    result = _dispatch(
        kind=kind,
        token=token,
        index=index,
        bot_user=bot_user,
        conversation=conversation,
        trace_id=trace_id,
        turn_safety=lambda: safety,
    )
    meta = result.meta if isinstance(result.meta, dict) else {}
    return StepAction(str(meta.get("plan_outcome") or PLAN_ENGINE_UNAVAILABLE), _read(conversation))


def option_view(option: dict[str, Any]) -> dict[str, Any]:
    """Вариант «услуга × мастер» для показа: только слова каталога.

    Идентификаторы услуги и мастера экрану не нужны и не уходят — запись
    делает сервер по состоянию разговора.
    """
    keys = (
        "service_name",
        "salon_name",
        "salon_city",
        "master_name",
        "price",
        "duration_minutes",
        "place_address",
    )
    return {**{key: option.get(key) for key in keys}, "synthetic": option.get("synthetic") is True}


# ─── шаг → услуги ────────────────────────────────────────────────────────


def _option_lines(option: dict[str, Any]) -> list[str]:
    """Вариант словами каталога: услуга и салон, мастер с ценой, адрес."""
    place = ", ".join(x for x in (option.get("salon_name"), option.get("salon_city")) if x)
    first = " — ".join(x for x in (option.get("service_name"), place) if x)
    facts = [str(option.get("master_name") or "")]
    if option.get("price"):
        facts.append(f"{option['price']} ₽")
    if option.get("duration_minutes"):
        facts.append(f"{option['duration_minutes']} мин")
    lines = [first, " · ".join(x for x in facts if x)]
    if option.get("place_address"):
        lines.append(str(option["place_address"]))
    if option.get("synthetic"):
        lines.append(SYNTHETIC_MARK)
    return [line for line in lines if line]


def _options(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Кандидаты каталога → варианты «услуга × мастер» для кнопок.

    Вариант без идентификаторов услуги или мастера, либо без названия услуги
    или имени мастера, не показывается: человеку нечем его назвать, а боту —
    нечем записать.
    """
    out: list[dict[str, Any]] = []
    for candidate in candidates:
        display = candidate.get("display")
        if not isinstance(display, dict):
            continue
        raw_salon = display.get("salon")
        salon: dict[str, Any] = raw_salon if isinstance(raw_salon, dict) else {}
        raw_masters = display.get("masters")
        masters: list[Any] = raw_masters if isinstance(raw_masters, list) else []
        for master in masters:
            if not isinstance(master, dict):
                continue
            option = {
                "tenant_offer_ref": candidate.get("tenant_offer_ref"),
                "canonical_service_ref": candidate.get("canonical_service_ref"),
                "specialist_ref": master.get("specialist_ref"),
                "service_name": display.get("service_name"),
                "salon_name": salon.get("name"),
                "salon_city": salon.get("city"),
                "master_name": master.get("name"),
                "price": master.get("price"),
                "duration_minutes": master.get("duration_minutes"),
                # Адрес — только подтверждённого места; пустое значение любого
                # вида значит «адреса нет», вместо него ничего не подставляется.
                "place_address": master.get("place_address") or None,
                "health_check": candidate.get("health_check"),
                "synthetic": candidate.get("synthetic") is True,
            }
            required = ("tenant_offer_ref", "canonical_service_ref", "specialist_ref")
            named = ("service_name", "master_name")
            if all(isinstance(option[k], str) and option[k] for k in (*required, *named)):
                out.append(option)
    return out[:MAX_OFFERS]


def _show_offers(
    bot_user: Any,
    conversation: Any,
    trace_id: str,
    four: dict[str, Any],
    plan_token: str,
    step_index: int,
) -> SkillResult:
    from apps.integrations.ayla import external_user_id_for
    from apps.integrations.ayla.plan_engine_client import PlanEngineError, PlanEngineHttpClient

    client = PlanEngineHttpClient()
    external_user_id = external_user_id_for(bot_user)
    try:
        plan = client.get_plan(external_user_id=external_user_id)
        raw_revision = plan.get("revision") if isinstance(plan, dict) else None
        steps = raw_revision.get("steps") if isinstance(raw_revision, dict) else None
        if (
            not isinstance(plan, dict)
            or _hex8(plan.get("plan_id")) != plan_token
            or not isinstance(steps, list)
            or step_index >= len(steps)
            or not isinstance(steps[step_index], dict)
            or not isinstance(steps[step_index].get("step_id"), str)
        ):
            # План сменился, или кнопка от другого плана: шаг по номеру из
            # чужого плана — не «ближайший подходящий».
            return _named(PLAN_STEP_EXPIRED)
        plan_id = str(plan["plan_id"])
        step_id = steps[step_index]["step_id"]
        found = client.step_candidates(
            external_user_id=external_user_id,
            plan_id=plan_id,
            step_id=step_id,
            consent=_basis(bot_user),
            **four,
        )
    except PlanEngineError as exc:
        return _plan_refusal(exc, trace_id, "candidates")

    options = _options(found["candidates"])
    if not options:
        _write(conversation, None)
        # Причина каталога — как есть; нет причины (кандидаты были, но ни
        # одного нечем показать) — своё имя.
        return _named(str(found.get("nothing_because") or "PLAN_STEP_OFFER_UNSHOWABLE"))

    search_id = str(found["search_id"])
    _write(
        conversation,
        {"plan_id": plan_id, "step_id": step_id, "search_id": search_id, "options": options},
    )
    token = _hex8(search_id)
    lines: list[str] = []
    for option in options:
        lines.extend([*_option_lines(option), ""])
    buttons = [
        {
            "label": f"{option['service_name']} · {option['master_name']}",
            "callback": f"{CB_OFFER_PREFIX}{token}:{index}",
        }
        for index, option in enumerate(options)
    ]
    return _reply(lines[:-1], PLAN_STEP_OFFERS, buttons)


# ─── деньги: предоплата и обычная запись ─────────────────────────────────


def _mirror_service(option: dict[str, Any]) -> Any | None:
    """Строка зеркала для услуги варианта — ради салона, которому она принадлежит.

    Идентификатор услуги каталога (``tenant_offer_ref``) в зеркале — это
    ``ayla_service_id``. ``None`` — услуги в зеркале нет, идентификатор не
    разобран, либо строк больше одной: салон по такому ответу не называется.
    Само чтение — в ``apps.marketplace.discovery``: салон здесь ещё не
    известен, а межтенантное чтение зеркала разрешено только там (MKT1).
    """
    import uuid

    from apps.marketplace.discovery import service_by_catalog_id

    try:
        offer_id = uuid.UUID(str(option.get("tenant_offer_ref")))
    except ValueError:
        return None
    return service_by_catalog_id(offer_id)


def _prepayment_required(option: dict[str, Any]) -> bool:
    """Нужна ли предоплата записи на этот вариант — правилом обычной записи.

    Синтетическая услуга — никогда. Настоящая — по настройке салона
    (``BOOKING_NO_PREPAYMENT_TENANTS``) тем же резолвером, что у обычной
    записи. Салон не найден — «нужна»: неизвестное не читается как
    разрешение записать без предоплаты.
    """
    if option.get("synthetic") is True:
        return False
    service = _mirror_service(option)
    if service is None:
        return True
    from apps.skills.booking.tools import _resolve_payment_required

    return _resolve_payment_required(service.tenant, {})


def _regular_booking_button(option: dict[str, Any]) -> dict[str, str] | None:
    """Кнопка обычной записи на ту же услугу у того же мастера — или ``None``.

    Тот же вход, что у карточки мастера в поиске
    (``cb:discover:book:<салон>:<мастер>:<услуга>``): идентификаторы — строк
    зеркала. Мастер ищется по ``catalog_specialist_id``: ``specialist_ref``
    каталога — id профиля, а не человека. Нет услуги или мастера в зеркале —
    кнопки нет: вести в запись «на что-нибудь похожее» нельзя.
    """
    import uuid

    from apps.marketplace.discovery import master_by_specialist_id
    from apps.orchestrator.discovery import CALLBACK_DISCOVER_BOOK_PREFIX

    service = _mirror_service(option)
    if service is None or not getattr(service, "is_active", False):
        return None
    try:
        specialist_id = uuid.UUID(str(option.get("specialist_ref")))
    except ValueError:
        return None
    master = master_by_specialist_id(service.tenant_id, specialist_id)
    if master is None:
        return None
    return {
        "label": REGULAR_BOOKING_BUTTON,
        "callback": f"{CALLBACK_DISCOVER_BOOK_PREFIX}{service.tenant_id}:{master.id}:{service.id}",
    }


def _regular_booking_reply(option: dict[str, Any]) -> SkillResult:
    """Запись от шага не создаётся — человеку предлагается обычная запись."""
    button = _regular_booking_button(option)
    return _reply(
        [*_option_lines(option), "", REGULAR_BOOKING_TEXT],
        PLAN_STEP_BOOKING_VIA_REGULAR,
        [button] if button is not None else [],
    )


# ─── услуга → время ──────────────────────────────────────────────────────


def _today(tenant: Any | None = None) -> date:
    """«Сегодня» салона, в который идёт запись, — не день сервера (GH #2490)."""
    from apps.tenancy.timezones import salon_today

    return salon_today(tenant)


def _salon_of(option: dict[str, Any]) -> Any | None:
    """Салон услуги варианта; ``None`` — не назван (см. :func:`_mirror_service`).

    Синтетической услуги в зеркале нет — зеркало о ней не спрашивается, как и
    в :func:`_prepayment_required`.
    """
    if option.get("synthetic") is True:
        return None
    service = _mirror_service(option)
    return None if service is None else service.tenant


def _slot_label(iso: str) -> str:
    """«ДД.ММ ЧЧ:ММ» — время как его прислал каталог (местное время мастера)."""
    moment = datetime.fromisoformat(iso)
    return moment.strftime("%d.%m %H:%M")


def _day_label(day: str) -> str:
    """«ДД.ММ» — день без слов: подписи для кнопки дня владелец не давал."""
    return date.fromisoformat(day).strftime("%d.%m")


def _day_slots(option: dict[str, Any], day: str) -> list[str]:
    """Свободное время мастера в этот день — как его прислал каталог."""
    from apps.integrations.ayla.booking_client import get_ayla_booking_client

    slots = get_ayla_booking_client().get_available_times(
        specialist_id=option["specialist_ref"],
        date=day,
        service_id=option["tenant_offer_ref"],
    )
    return [s.datetime for s in slots if isinstance(s.datetime, str) and s.datetime][:MAX_SLOTS]


def _free_days(option: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Дни горизонта со свободным временем и время ближайшего из них.

    У каталога нет ручки «свободные дни» — день спрашивается по одному, как в
    ``booking_client.get_available_dates``. Дней берётся не больше
    :data:`MAX_DAYS`; ``([], [])`` — свободного времени в горизонте нет.

    Горизонт отсчитывается от дня САЛОНА услуги: у сервера (UTC) после
    полуночи в салоне ещё вчера, и первым спрашивался бы прошедший день.
    Салон не назван — запасной пояс правила ``salon_zone``.
    """
    start = _today(_salon_of(option))
    days: list[str] = []
    nearest: list[str] = []
    for offset in range(SLOT_HORIZON_DAYS):
        day = (start + timedelta(days=offset)).isoformat()
        found = _day_slots(option, day)
        if not found:
            continue
        if not days:
            nearest = found
        days.append(day)
        if len(days) == MAX_DAYS:
            break
    return days, nearest


def _slots_reply(waiting: dict[str, Any]) -> SkillResult:
    """Времена выбранного дня кнопками, под ними — остальные дни датами."""
    option = waiting["options"][waiting["chosen"]]
    slots = [s for s in waiting.get("slots") or [] if isinstance(s, str)]
    days = [d for d in waiting.get("days") or [] if isinstance(d, str)]
    token = _hex8(waiting["search_id"])
    buttons = [
        {"label": _slot_label(iso), "callback": f"{CB_SLOT_PREFIX}{token}:{k}"}
        for k, iso in enumerate(slots)
    ]
    buttons += [
        {"label": _day_label(day), "callback": f"{CB_DAY_PREFIX}{token}:{n}"}
        for n, day in enumerate(days)
        if day != waiting.get("day")
    ]
    outcome = PLAN_STEP_SLOTS if slots else PLAN_STEP_NO_SLOTS
    return _reply(_option_lines(option), outcome, buttons)


def _no_slots_reply(waiting: dict[str, Any], index: int) -> SkillResult:
    """У выбранного варианта времени нет: он назван, остальные — кнопками.

    Выбор в каталоге не зафиксирован, поэтому остальные варианты того же
    подбора по-прежнему можно выбрать — без повторного открытия шага.
    """
    options = waiting["options"]
    token = _hex8(waiting["search_id"])
    buttons = [
        {
            "label": f"{option['service_name']} · {option['master_name']}",
            "callback": f"{CB_OFFER_PREFIX}{token}:{n}",
        }
        for n, option in enumerate(options)
        if n != index and isinstance(option, dict)
    ]
    return _reply(_option_lines(options[index]), PLAN_STEP_NO_SLOTS, buttons)


def _choose_day(
    conversation: Any, trace_id: str, waiting: dict[str, Any], index: int
) -> SkillResult:
    """Другой день из показанных: его время читается у каталога заново.

    Каталогу здесь ничего не пишется — это чтение расписания; гейт согласия и
    вердикт хода проверены до входа, как у остальных действий с шагом.
    """
    from apps.integrations.ayla.booking_client import BookingAPIError
    from apps.orchestrator.plan_engine_card import PLAN_ENGINE_UNAVAILABLE

    options = waiting.get("options")
    chosen = waiting.get("chosen")
    days = waiting.get("days")
    if (
        not isinstance(options, list)
        or not isinstance(chosen, int)
        or isinstance(chosen, bool)
        or chosen >= len(options)
        or not isinstance(options[chosen], dict)
        or not isinstance(days, list)
        or index >= len(days)
        or not isinstance(days[index], str)
    ):
        return _named(PLAN_STEP_EXPIRED)
    try:
        slots = _day_slots(options[chosen], days[index])
    except BookingAPIError as exc:
        logger.warning(
            "orchestrator.plan_step_card.day_slots_failed trace=%s class=%s",
            trace_id,
            type(exc).__name__,
        )
        return _named(PLAN_ENGINE_UNAVAILABLE)
    state = {**waiting, "day": days[index], "slots": slots}
    _write(conversation, state)
    return _slots_reply(state)


def _choose_offer(
    bot_user: Any,
    conversation: Any,
    trace_id: str,
    four: dict[str, Any],
    waiting: dict[str, Any],
    index: int,
) -> SkillResult:
    from apps.integrations.ayla import external_user_id_for
    from apps.integrations.ayla.booking_client import BookingAPIError
    from apps.integrations.ayla.plan_engine_client import PlanEngineError, PlanEngineHttpClient
    from apps.orchestrator.plan_engine_card import PLAN_ENGINE_UNAVAILABLE

    options = waiting.get("options")
    if (
        not isinstance(options, list)
        or index >= len(options)
        or not isinstance(options[index], dict)
    ):
        return _named(PLAN_STEP_EXPIRED)
    option = options[index]
    if option.get("health_check") != "not_required":
        # Услуге нужен расспрос о здоровье (или ответ каталога о нём не
        # разобран): запись от шага не идёт. Неизвестное не читается как
        # «не нужен».
        return _named(HEALTH_CHECK_REQUIRED)
    if _prepayment_required(option):
        # Запись от шага в этот салон не создаётся — выбор не фиксируется и
        # время не читается: показать времена, а на нажатии отказать, было
        # бы тупиком.
        return _regular_booking_reply(option)

    # Время — ДО фиксации выбора. Зафиксированный уровень каталог не
    # откатывает (§4.3): выбор, закреплённый за мастером без свободного
    # времени, оставлял шаг мёртвым до новой ревизии плана. Принятый риск:
    # время может исчезнуть между этим чтением и записью — тогда запись
    # откажет именем каталога (слот занят), а «другой день» перечитает время.
    try:
        days, slots = _free_days(option)
    except BookingAPIError as exc:
        logger.warning(
            "orchestrator.plan_step_card.slots_failed trace=%s class=%s",
            trace_id,
            type(exc).__name__,
        )
        return _named(PLAN_ENGINE_UNAVAILABLE)
    if not slots:
        # Состояние не трогаем: варианты подбора остаются открытыми.
        return _no_slots_reply(waiting, index)

    try:
        PlanEngineHttpClient().resolve_step(
            external_user_id=external_user_id_for(bot_user),
            plan_id=str(waiting["plan_id"]),
            step_id=str(waiting["step_id"]),
            canonical_service_ref=option["canonical_service_ref"],
            tenant_offer_ref=option["tenant_offer_ref"],
            resolver_decision_id=str(waiting["search_id"]),
            consent=_basis(bot_user),
            **four,
        )
    except PlanEngineError as exc:
        return _plan_refusal(exc, trace_id, "resolution")

    state = {
        **waiting,
        "chosen": index,
        "days": days,
        "day": days[0],
        "slots": slots,
    }
    _write(conversation, state)
    return _slots_reply(state)


# ─── время → запись ──────────────────────────────────────────────────────


def _idempotency_key(
    external_user_id: str, waiting: dict[str, Any], option: dict[str, Any], iso: str
) -> str:
    """Один ключ на «этот человек · этот шаг · эта услуга · это время».

    Повторное нажатие той же кнопки шлёт тот же ключ — каталог вернёт ту же
    запись, второй не будет.
    """
    seed = "|".join(
        [
            external_user_id,
            "plan-step",
            str(waiting["plan_id"]),
            str(waiting["step_id"]),
            str(option["specialist_ref"]),
            str(option["tenant_offer_ref"]),
            iso,
        ]
    )
    return hashlib.sha256(seed.encode()).hexdigest()[:48]


def _book_slot(
    bot_user: Any,
    conversation: Any,
    trace_id: str,
    four: dict[str, Any],
    waiting: dict[str, Any],
    slot_index: int,
) -> SkillResult:
    from apps.identity.services.ayla_link import ensure_ayla_link
    from apps.integrations.ayla import external_user_id_for
    from apps.integrations.ayla.booking_client import (
        BookingAPIError,
        BookingBadRequestError,
        get_ayla_booking_client,
    )
    from apps.orchestrator.plan_engine_card import PLAN_ENGINE_UNAVAILABLE

    options = waiting.get("options")
    chosen = waiting.get("chosen")
    slots = waiting.get("slots")
    if (
        not isinstance(options, list)
        or not isinstance(chosen, int)
        or isinstance(chosen, bool)
        or chosen >= len(options)
        or not isinstance(slots, list)
        or slot_index >= len(slots)
        or not isinstance(slots[slot_index], str)
    ):
        return _named(PLAN_STEP_EXPIRED)
    option = options[chosen]
    iso = slots[slot_index]
    if option.get("health_check") != "not_required":
        return _named(HEALTH_CHECK_REQUIRED)
    if _prepayment_required(option):
        # Второй рубеж после выбора услуги: настройка салона могла смениться
        # между выбором и нажатием времени. Запись, ждущую оплаты, карточка
        # шага вести не умеет — её не создаём, предлагаем обычную запись.
        return _regular_booking_reply(option)

    ayla_user_id = ensure_ayla_link(bot_user, trigger="plan_step_booking")
    if not ayla_user_id:
        return _named(AYLA_LINK_UNAVAILABLE)
    external_user_id = external_user_id_for(bot_user)
    try:
        get_ayla_booking_client().create_appointment(
            external_user_id=external_user_id,
            client_id=str(ayla_user_id),
            specialist_id=option["specialist_ref"],
            service_id=option["tenant_offer_ref"],
            start_datetime=iso,
            idempotency_key=_idempotency_key(external_user_id, waiting, option, iso),
            # Сюда доходит только запись без предоплаты: синтетическая услуга
            # (решение 08.10) либо салон из списка «без предоплаты» (08.11).
            payment_required=False,
            quoted_price=str(option["price"]) if option.get("price") else None,
            quoted_duration_minutes=option["duration_minutes"]
            if isinstance(option.get("duration_minutes"), int)
            else None,
            provenance={
                "entry_point": "PLAN_STEP",
                "plan_id": str(waiting["plan_id"]),
                "step_id": str(waiting["step_id"]),
                **four,
            },
            consent=_basis(bot_user),
        )
    except BookingBadRequestError as exc:
        # Отказ каталога — его именем: слот занят, котировка изменилась, шаг
        # не допущен, нужна проверка здоровья, гейт согласия.
        code = str(exc.code or PLAN_STEP_BOOKING_FAILED)
        # Отказ по основанию обработки — тем же именем, что у остальных
        # входов плана (DRF-2967): для человека это одна причина, и двух
        # имён на один отказ быть не должно.
        if code in _BASIS_REFUSALS:
            return _named(_BASIS_REFUSALS[code])
        reason = (exc.details or {}).get("reason") if isinstance(exc.details, dict) else None
        logger.info(
            "orchestrator.plan_step_card.booking_refused trace=%s code=%s reason=%s",
            trace_id,
            code,
            reason,
        )
        return _named(f"{code}:{reason}" if isinstance(reason, str) and reason else code)
    except BookingAPIError as exc:
        logger.warning(
            "orchestrator.plan_step_card.booking_failed trace=%s class=%s",
            trace_id,
            type(exc).__name__,
        )
        return _named(PLAN_ENGINE_UNAVAILABLE)

    # Состояние оставляем: повторное нажатие того же времени шлёт тот же ключ,
    # и каталог отвечает той же записью.
    return _reply([*_option_lines(option), _slot_label(iso)], PLAN_STEP_BOOKED, [])


__all__ = [
    "CB_OFFER_PREFIX",
    "CB_SLOT_PREFIX",
    "CB_STEP_PREFIX",
    "STATE_KEY",
    "SYNTHETIC_MARK",
    "StepAction",
    "is_step_callback",
    "option_view",
    "step_action",
    "s1_restriction_of",
    "step_buttons",
    "try_handle_plan_step",
]
