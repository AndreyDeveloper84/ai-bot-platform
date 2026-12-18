"""Исключения, недоступность и закрытия салона — показ (DRF-1240, чтение).

``GET /api/v1/admin/masters/<id>/exceptions/?from=&to=``

# Что это и чего здесь нет

Замороженный UX DRF-1240 требует, среди прочего, «отображение уже
существующих исключений». Сегодня салон не видит их **нигде**: день мастера
(срез A1) показывает сегодняшнюю рамку, кадр салона (A2) — сегодняшние
смены, а перечня «что уже назначено на ближайшие дни» нет ни на одном
экране.

**Сам вид только читает.** Отгул и изменение на дату пишутся соседним
модулем ``views_salon_schedule_writes`` от имени человека (DRF-2607: токен
администратора в каталоге, служебный ключ в записи не участвует — три
проверки §117 у каталога). Недельный шаблон и закрытия салона не пишутся
нигде (DRF-2605). Поле ``writable`` говорит экрану «Рабочее время»
(DRF-2936), рисовать ли правку: тот же ответ, что у записи
(``services.salon_write_access.schedule_writable``).

# Почему мягкий разбор, а не строгий как в кадре

``master_api.services.schedule_frame`` на нераспознанной строке **бросает**
``SalonUnavailable``. Там это верно: испорченная строка искажает расчёт
доступности, а неверная доступность хуже отсутствующей.

Здесь предмет другой — показ списка. Спрятать все исключения салона из-за
одной странной строки хуже, чем показать остальные и назвать проблему,
поэтому каждый список отвечает одним из четырёх состояний
(``services/wire_lists``). Разная строгость на разных предметах — не
непоследовательность, а разная цена ошибки.

# Что известно про форму строк, а что нет

``date`` / ``is_working_day`` / ``start_time`` / ``end_time`` у исключений и
``start_at`` / ``end_at`` у отгулов — **проверены живьём**: ровно эти имена
разбирает ``schedule_frame`` на пилоте под включённым флагом.

Форма строки закрытия известна только из докстринга ``list_closures``, то
есть это пересказ, а не провод. Поэтому закрытия читаются тем же мягким
разбором: неопознанная строка даст ``unreadable`` с именами полей, и
следующий читатель узнает форму из ответа, а не из выезда на пилот.

# Кого пускаем

``require_admin_or_reception_read``. Вопрос «вправе ли ресепшн видеть график
мастера» был вынесен владельцу (DRF-1640) и **отвечен 11.09.2026 — §141**:
да, на чтение, включая отгулы и изменения на выбранный день. Это ровно то,
что отдаёт этот вид.

На чтение и только: декоратор пускает ресепшн лишь на безопасном методе, и
вид отдельно объявлен GET-only. Ей ``writable`` всегда ``false``: запись
отгулов и изменений — ``require_admin_role``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date as date_cls
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_http_methods

from apps.catalog.specialist_ref import CatalogSpecialistUnresolved, catalog_specialist_id
from apps.admin_api.auth import require_admin_or_reception_read
from apps.admin_api.services.salon_write_access import schedule_writable
from apps.admin_api.services.wire_lists import UNREADABLE, read_rows
from apps.catalog.models import CatalogMaster
from apps.tenancy.timezones import salon_today, salon_zone
from apps.integrations.ayla.salon_client import (
    SalonAPIError,
    SalonForbidden,
    SalonNotConfigured,
    SalonUnavailable,
    get_salon_client,
)
from apps.integrations.ayla.user_proxy import external_user_id_for
from apps.master_api.services.schedule_frame import _ayla_read_actor

logger = logging.getLogger(__name__)

LIST_KEYS = ("exceptions", "time_off", "closures")


def _error(slug: str, detail: str, status: int) -> JsonResponse:
    return JsonResponse({"error": slug, "detail": detail}, status=status)


def _master_or_none(master_id: str) -> CatalogMaster | None:
    """Мастер ЭТОГО салона; чужой и кривой id отвечают одинаковым «нет»."""

    try:
        mid = uuid.UUID(master_id)
    except (TypeError, ValueError):
        return None
    return CatalogMaster.objects.filter(id=mid).first()


def _iso_date(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date_cls.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _hhmm(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.strptime(value[:5], "%H:%M")
    except ValueError:
        return None
    return parsed.strftime("%H:%M")


def _exception_row(item: dict[str, Any]) -> dict[str, Any] | None:
    """Исключение по дате. Без разобранной даты строка бесполезна."""

    day = _iso_date(item.get("date"))
    if day is None:
        return None
    working = bool(item.get("is_working_day"))
    return {
        "id": str(item.get("id") or f"exc-{day}"),
        "date": day,
        "is_working_day": working,
        # Часы имеют смысл только у рабочего дня: «не работаю» с часами —
        # противоречие, и показывать их значило бы предложить время, которое
        # тем же ответом объявлено нерабочим.
        "start": _hhmm(item.get("start_time")) if working else None,
        "end": _hhmm(item.get("end_time")) if working else None,
        # DRF-2936: перерыв и заметка даты — чем изменение отличается от
        # шаблона кроме часов. Без них «Рабочее время» сочло бы «10–19 без
        # обеда» повтором шаблона и сняло бы изменение вместе с заметкой.
        "break_start": _hhmm(item.get("break_start")) if working else None,
        "break_end": _hhmm(item.get("break_end")) if working else None,
        # Только факт: экрану нужно знать, что заметка есть, а не что в ней
        # написано. Текст заметки — свободная запись салона о дне мастера, и
        # этот ответ читает ресепшн; сама заметка при правке даты сохраняется
        # сервером из его собственного чтения (_prepare_date_exception).
        "has_note": bool(str(item.get("note") or "").strip()),
    }


def _in_zone(raw: str, tz: Any) -> str | None:
    """Момент отгула — тот же, но со смещением САЛОНА (DRF-2601).

    Каталог отдаёт отгулы в UTC (``users/schedule_api.py`` ``_to_to_dict``:
    ``to.start_at.isoformat()`` при ``USE_TZ=True``), а экран дня салона
    берёт из строки и час, и ДАТУ: отгул в 01:00 по салону (22:00 UTC
    накануне) показывался вчерашним днём — пропадал из дня, когда мастер не
    работает, и появлялся в дне, когда работает. Приём — #2156 (DRF-2591):
    момент не меняется; без пояса — пояс салона пришивается без пересчёта.
    Не разбирается как момент — ``None``: строка уходит в ``unreadable`` с
    названными полями, а не на экран как есть.
    """
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=tz).isoformat()
    return moment.astimezone(tz).isoformat()


def _time_off_row(item: dict[str, Any], tz: Any) -> dict[str, Any] | None:
    start = item.get("start_at")
    end = item.get("end_at")
    if not isinstance(start, str) or not isinstance(end, str) or not start or not end:
        return None
    start_local = _in_zone(start, tz)
    end_local = _in_zone(end, tz)
    if start_local is None or end_local is None:
        return None
    return {
        "id": str(item.get("id") or ""),
        "start_at": start_local,
        "end_at": end_local,
        "reason": item.get("reason") or "",
    }


def _closure_row(item: dict[str, Any]) -> dict[str, Any] | None:
    day = _iso_date(item.get("date"))
    if day is None:
        return None
    return {
        "id": str(item.get("id") or f"closed-{day}"),
        "date": day,
        "start": _hhmm(item.get("start_time")),
        "end": _hhmm(item.get("end_time")),
        "reason": item.get("reason") or "",
    }


def _parse_range(request: HttpRequest) -> tuple[date_cls, date_cls] | JsonResponse:
    from apps.master_api.services.schedule import DEFAULT_RANGE_DAYS, MAX_RANGE_DAYS

    def _one(name: str) -> date_cls | None:
        raw = request.GET.get(name)
        if not raw:
            return None
        try:
            return date_cls.fromisoformat(raw)
        except ValueError:
            return None

    from_date = _one("from")
    if from_date is None and request.GET.get("from"):
        return _error("bad_request", "'from' must be YYYY-MM-DD", 400)
    if from_date is None:
        # день салона, а не сервера (GH #2490)
        from_date = salon_today(getattr(request, "tenant", None))

    to_date = _one("to")
    if to_date is None and request.GET.get("to"):
        return _error("bad_request", "'to' must be YYYY-MM-DD", 400)
    if to_date is None:
        to_date = from_date + timedelta(days=DEFAULT_RANGE_DAYS - 1)

    # Пределы берутся из того же модуля, что и расчёт, а не объявляются здесь
    # своими числами: два предела на один диапазон разъехались бы молча.
    if from_date > to_date:
        return _error("bad_request", "'from' must be <= 'to'", 400)
    if (to_date - from_date).days >= MAX_RANGE_DAYS:
        return _error("bad_request", f"range exceeds {MAX_RANGE_DAYS} days", 400)
    return from_date, to_date


@require_http_methods(["GET"])
@require_admin_or_reception_read
def master_exceptions(request: HttpRequest, master_id: str) -> HttpResponse:
    """Что уже назначено мастеру: исключения, недоступность, закрытия салона."""

    master = _master_or_none(master_id)
    if master is None:
        return _error("not_found", "master not found", 404)

    parsed = _parse_range(request)
    if isinstance(parsed, JsonResponse):
        return parsed
    from_date, to_date = parsed

    if not getattr(settings, "BOOKING_VIA_AYLA_REST", False):
        # Флаг выключен — салон правит локальные таблицы, и исключения Ayla
        # его расписания не описывают. Показать их значило бы выдать чужие
        # отмены за свои.
        return _error(
            "frame_source_local_unsupported",
            "BOOKING_VIA_AYLA_REST is off: the salon edits local tables and "
            "Ayla's exceptions do not describe them; this view reads Ayla only",
            503,
        )

    tenant = request.tenant  # type: ignore[attr-defined]
    actor_user = _ayla_read_actor(tenant)
    if actor_user is None:
        return _error(
            "schedule_source_not_configured",
            f"no active owner/admin staff to read the schedule for {tenant.slug}",
            503,
        )

    actor = external_user_id_for(actor_user)
    client = get_salon_client()
    window = {"date_from": from_date.isoformat(), "date_to": to_date.isoformat()}

    # DRF-1933: у строки зеркала нет id профиля в каталоге — звать каталог
    # не с чем; первичный ключ зеркала туда не уходит.
    try:
        catalog_specialist_id(master)
    except CatalogSpecialistUnresolved:
        return _error(
            "catalog_profile_unresolved",
            "master is not set up in the catalog yet",
            409,
        )
    try:
        exceptions = client.list_schedule_exceptions(
            actor_external_id=actor,
            tenant_slug=tenant.slug,
            specialist_id=catalog_specialist_id(master),
            **window,
        )
        time_off = client.list_time_off(
            actor_external_id=actor,
            tenant_slug=tenant.slug,
            specialist_id=catalog_specialist_id(master),
            **window,
        )
        closures = client.list_closures(
            actor_external_id=actor,
            tenant_slug=tenant.slug,
            **window,
        )
    except SalonNotConfigured as exc:
        return _error("schedule_source_not_configured", str(exc), 503)
    except SalonUnavailable as exc:
        # Названная причина, а не пустые списки: пустота читается как «ничего
        # не назначено», и салон спланировал бы день поверх отгула.
        return _error("schedule_unavailable", str(exc), 503)
    except SalonForbidden as exc:
        # DRF-2087 — 403 каталога по имени, как у действий (отмена, поиск
        # клиентов). Это не сбой, а факт настройки: человек, от чьего имени
        # салон читает (владелец/админ, ``_ayla_read_actor``), в каталоге не
        # администратор этого салона. 500 говорило «сломалось» и звало
        # чинить не то; у 403 есть ход оператора, и он назван.
        logger.warning(
            "admin_api.master_exceptions.forbidden actor=%s tenant=%s err=%s",
            actor_user.pk,
            tenant.slug,
            exc,
        )
        return _error(
            "salon_forbidden",
            f"catalog refused the salon actor for {tenant.slug}: the owner/admin "
            "this read is named to is not an administrator of this salon in the "
            "catalog — relink them there (provision_salon_admin) and retry; "
            "nothing was read",
            403,
        )
    except SalonAPIError as exc:
        # DRF-2087 — страховочная сеть. Узкие ловцы выше — про то, что
        # известно сегодня; этот — про следующий подкласс, которого сегодня
        # нет, и про 401/404, которых здесь не ждали: без сети каждый из них
        # — 500 без имени. Класс отказа уходит в лог, экрану — та же
        # названная причина «источник не ответил».
        logger.warning(
            "admin_api.master_exceptions.salon_error class=%s tenant=%s err=%s",
            type(exc).__name__,
            tenant.slug,
            exc,
        )
        return _error(
            "schedule_unavailable",
            f"catalog refused to read the master exceptions ({type(exc).__name__}); nothing was read",
            503,
        )

    zone = salon_zone(tenant)
    payload: dict[str, Any] = {
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "exceptions": read_rows(exceptions, _exception_row),
        # Пояс — одно правило на бот (apps.tenancy.timezones.salon_zone, DRF-2595),
        # тот же, что у /day/ и day-schedule (DRF-2591, DRF-2601).
        "time_off": read_rows(time_off, lambda item: _time_off_row(item, zone)),
        "closures": read_rows(closures, _closure_row),
    }
    unreadable = sorted(k for k in LIST_KEYS if payload[k]["state"] == UNREADABLE)
    if unreadable:
        logger.warning(
            "admin_api.master_exceptions.unreadable tenant=%s master=%s keys=%s",
            tenant.slug,
            master.pk,
            ",".join(unreadable),
        )
    payload["unreadable_lists"] = unreadable

    # Рисовать ли правку — тот же ответ, что даст запись (роль + салонный
    # бот), см. докстринг модуля. Экран не рисует действий, которых сервер не
    # примет.
    payload["writable"] = schedule_writable(request)
    return JsonResponse(payload)


__all__ = ["master_exceptions"]
