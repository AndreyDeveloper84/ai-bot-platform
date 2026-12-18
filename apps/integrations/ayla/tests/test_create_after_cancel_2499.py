"""GH #2499 — запись после отмены на то же время: ключ потрачен, а не запись создана.

Ключ идемпотентности создания у вызывающих собран из содержания намерения:
человек, мастер, услуга, время. Каталог ищет запись по ключу без срока
давности и без оглядки на статус. «Записался → отменил → записался туда же»
возвращал первую запись, уже отменённую, — и её объявляли созданной: человек
получал «записал», а в расписании салона визита не было.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from apps.integrations.ayla import booking_client as bc


@pytest.fixture(autouse=True)
def _clear_django_cache() -> None:
    from django.core.cache import cache

    cache.clear()


def _appointment(appointment_id: str, status: Any = "confirmed") -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": appointment_id,
        "start_datetime": "2027-03-11T14:00:00+03:00",
        "end_datetime": "2027-03-11T15:00:00+03:00",
        "service": {"id": "svc-1"},
        "specialist": {"id": "spec-1"},
    }
    if status is not None:
        row["status"] = status
    return row


class _Catalog:
    """Каталог, каким его видит создание: ключ → запись, без срока давности."""

    def __init__(self, answers: list[httpx.Response] | None = None) -> None:
        self.by_key: dict[str, dict[str, Any]] = {}
        self.keys: list[str | None] = []
        self.bodies: list[dict[str, Any]] = []
        self._answers = answers

    def book(self, key: str, appointment_id: str, status: str) -> None:
        self.by_key[key] = _appointment(appointment_id, status)

    def handler(self, req: httpx.Request) -> httpx.Response:
        key = req.headers.get("X-Idempotency-Key")
        self.keys.append(key)
        self.bodies.append(json.loads(req.content))
        if self._answers is not None:
            return self._answers[len(self.keys) - 1]
        if key is not None and key in self.by_key:
            # Каталог отвечает 201 и на возврат прежней записи — по статусу
            # ответа «новая» от «прежней» не отличить, только по телу.
            return httpx.Response(201, json={"data": self.by_key[key]})
        fresh = _appointment(f"new-{len(self.by_key) + 1}")
        if key is not None:
            self.by_key[key] = fresh
        return httpx.Response(201, json={"data": fresh})

    def create(self, key: str | None = "idem-1") -> bc.AylaBookingRecord:
        client = bc.AylaBookingHTTPClient(
            base_url="https://ayla.test",
            api_token="secret-tok",
            transport=httpx.MockTransport(self.handler),
        )
        return client.create_appointment(
            external_user_id="bot:telegram:42",
            client_id="client-uuid",
            specialist_id="spec-1",
            service_id="svc-1",
            start_datetime="2027-03-11T14:00:00+03:00",
            idempotency_key=key,
        )


def test_a_cancelled_booking_under_the_key_is_not_the_new_booking() -> None:
    catalog = _Catalog()
    catalog.book("idem-1", "old-1", "cancelled")

    record = catalog.create()

    assert record.appointment_id == "new-2"
    assert record.raw["status"] == "confirmed"
    assert len(catalog.keys) == 2
    assert catalog.keys[0] == "idem-1"
    assert catalog.keys[1] not in (None, "", "idem-1")
    assert catalog.bodies[0] == catalog.bodies[1]


def test_a_repeat_of_the_whole_operation_gets_the_same_new_booking() -> None:
    """Повтор хода после потерянного ответа не создаёт второй визит: цепочка
    ключей выводится из ответов каталога, а не из случая."""
    catalog = _Catalog()
    catalog.book("idem-1", "old-1", "cancelled")

    first = catalog.create()
    again = catalog.create()

    assert again.appointment_id == first.appointment_id == "new-2"
    assert catalog.keys[2:] == catalog.keys[:2]
    assert len(catalog.by_key) == 2


def test_every_spent_booking_moves_the_key_one_link_further() -> None:
    catalog = _Catalog()
    catalog.book("idem-1", "old-1", "cancelled")

    second = catalog.create()
    second_key = catalog.keys[1]
    assert second_key
    catalog.by_key[second_key]["status"] = "cancelled"
    third = catalog.create()

    assert (second.appointment_id, third.appointment_id) == ("new-2", "new-3")
    assert catalog.keys[2:4] == catalog.keys[:2]
    assert len(set(catalog.keys[2:])) == 3


@pytest.mark.parametrize(
    "status", ["cancelled", "completed", "no_show", "CANCELLED", " cancelled "]
)
def test_a_finished_booking_spends_the_key(status: str) -> None:
    catalog = _Catalog()
    catalog.book("idem-1", "old-1", status)

    assert catalog.create().appointment_id == "new-2"


@pytest.mark.parametrize("status", ["pending", "awaiting_payment", "confirmed", "", None, 7, "?"])
def test_a_live_or_unread_status_is_the_booking_itself(status: Any) -> None:
    """Повтор того же нажатия возвращает ту же живую запись — второго запроса
    нет. Статус не прочитан — тоже: неизвестное не читается как «потрачен»,
    иначе второй запрос на то же время стал бы вторым визитом."""
    catalog = _Catalog()
    catalog.by_key["idem-1"] = _appointment("mine-1", status)

    record = catalog.create()

    assert record.appointment_id == "mine-1"
    assert catalog.keys == ["idem-1"]


def test_an_ordinary_creation_is_one_request_with_the_callers_key() -> None:
    catalog = _Catalog()

    record = catalog.create()

    assert record.appointment_id == "new-1"
    assert catalog.keys == ["idem-1"]


def test_a_refusal_on_the_next_link_is_the_refusal() -> None:
    """Время уже занято другим — отказ каталога, а не «записал» старой записью."""
    catalog = _Catalog(
        answers=[
            httpx.Response(201, json={"data": _appointment("old-1", "cancelled")}),
            httpx.Response(409, json={"error": {"code": "SLOT_NOT_AVAILABLE"}}),
        ]
    )

    with pytest.raises(bc.BookingBadRequestError) as refused:
        catalog.create()

    assert refused.value.status_code == 409
    assert len(catalog.keys) == 2


def test_a_chain_that_never_ends_is_refused_not_declared_created() -> None:
    cancelled = httpx.Response(201, json={"data": _appointment("old", "cancelled")})
    catalog = _Catalog(answers=[cancelled] * (bc.CREATE_KEY_CHAIN_LIMIT + 2))

    with pytest.raises(bc.BookingAPIError, match="create_key_chain_exhausted"):
        catalog.create()

    assert len(catalog.keys) == bc.CREATE_KEY_CHAIN_LIMIT
    # Каждое звено — новый ключ: один и тот же не спрашивается дважды.
    assert len(set(catalog.keys)) == bc.CREATE_KEY_CHAIN_LIMIT


def test_a_finished_booking_without_an_id_is_an_error_not_a_booking() -> None:
    answer = _appointment("", "cancelled")
    catalog = _Catalog(answers=[httpx.Response(201, json={"data": answer})])

    with pytest.raises(bc.BookingAPIError, match="create_answer_unusable"):
        catalog.create()

    assert len(catalog.keys) == 1


def test_without_a_key_there_is_no_chain() -> None:
    """Без ключа каталог не ищет прежнюю запись — искать потраченный ключ не в чем."""
    catalog = _Catalog(
        answers=[httpx.Response(200, json={"data": _appointment("odd", "cancelled")})]
    )

    assert catalog.create(key=None).appointment_id == "odd"
    assert catalog.keys == [None]


def test_the_next_key_depends_on_both_the_key_and_the_spent_booking() -> None:
    one = bc._next_create_key("idem-1", "old-1")

    assert one == bc._next_create_key("idem-1", "old-1")
    assert len(one) == 32
    assert (
        len({one, bc._next_create_key("idem-2", "old-1"), bc._next_create_key("idem-1", "old-2")})
        == 3
    )
