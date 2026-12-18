"""The booking skill tells the model the SALON's time.

### The defect

The project runs on UTC and no zone is ever activated, so every moment the
booking skill handed the model came out on the server's clock:

* «Сейчас: … (локальное время салона)» in the block of an active scenario was
  UTC under the salon's label — three hours behind Moscow, and for the first
  three hours of every day a date one day behind: «перенеси на завтра» said
  at 00:30 resolved to today;
* the person's visits, in that block and in «ПРЕДСТОЯЩИЕ ЗАПИСИ», were printed
  as they lie in the mirror — a 15:00 Moscow visit as ``…T12:00:00+00:00``.
  The model retold that to the person and echoed the ``+00:00`` in the new
  time of a reschedule.

(The marketplace concierge had the same defect in its «Сегодня» —
``apps/orchestrator/tests/test_concierge.py``.)

### Pinned here

* «Сейчас» is the salon's clock with its offset — through the skill itself,
  for a salon that is not in Moscow;
* a visit the model reads is on the clock of the visit's OWN salon, in both
  blocks, and no UTC string is left in them;
* the words the person reads did not change.
"""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from apps.booking.models import BookingRequest, RemoteBookingProxy
from apps.conversations.models import Conversation
from apps.identity.models import BotUser
from apps.llm.protocol import ToolCall
from apps.skills.base import SkillContext
from apps.skills.booking.skill import _FLOW_STATE_KEY, BookingSkill, _flow_context_payload
from apps.skills.booking.tests.test_skill import (  # noqa: F401 — фикстура и стенд
    _completion,
    _isolated_env,
    _patch_provider_complete,
)
from apps.skills.booking.tools import show_my_bookings
from apps.tenancy.context import tenant_scope
from apps.tenancy.models import Tenant

pytestmark = pytest.mark.django_db

UTC = dt.timezone.utc
AYLA_USER_ID = "f1a2b3c4-d5e6-4789-9abc-def012345678"

#: 18.12.2026: 14:00 в Москве, 16:00 в Екатеринбурге.
NOW = dt.datetime(2026, 12, 18, 11, 0, tzinfo=UTC)
#: Через час: 15:00 в Москве, 17:00 в Екатеринбурге.
VISIT = dt.datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _ayla_path(settings) -> None:
    settings.BOOKING_VIA_AYLA_REST = True


@pytest.fixture(autouse=True)
def _clock():
    # Not the visit's literal date left to the wall clock: the list drops a
    # visit that has started, so such a test goes red the moment it is past.
    with freeze_time(NOW, ignore=["asyncio", "_pytest.timing"]):
        yield


def _salon(slug: str, zone: str, *, name: str = "Салон") -> Tenant:
    return Tenant.objects.create(slug=slug, name=name, timezone=zone)


def _person(tenant: Tenant, *, uid: str = "p-1") -> BotUser:
    return BotUser.all_tenants.create(
        tenant=tenant,
        channel="max",
        channel_user_id=uid,
        chat_id=uid,
        phone="79991234567",
        client_name="Anna",
        ayla_user_id=AYLA_USER_ID,
    )


def _book(tenant: Tenant, bot_user: BotUser, *, service: str = "Маникюр") -> uuid.UUID:
    """A dialog booking as the list reads it: the mirror row and its marker."""
    appointment_id = uuid.uuid4()
    RemoteBookingProxy.all_tenants.create(
        appointment_id=appointment_id,
        tenant=tenant,
        bot_user=bot_user,
        start_at=VISIT,
        end_at=VISIT + dt.timedelta(hours=1),
        status=RemoteBookingProxy.Status.CONFIRMED,
        source=RemoteBookingProxy.Source.AUTOMATION,
    )
    BookingRequest.all_tenants.create(
        tenant=tenant,
        bot_user=bot_user,
        service_name=service,
        master_name="Ольга",
        client_name="Anna",
        client_phone="79991234567",
        comment=f"Bot booking | yclients_record_id={appointment_id}",
        source="bot",
        status=BookingRequest.Status.CONFIRMED,
    )
    return appointment_id


class _NoCatalogue:
    def get_services(self, **_: Any) -> list[Any]:
        return []

    def get_staff(self, **_: Any) -> list[Any]:
        return []


def _turn(tenant: Tenant, bot_user: BotUser, conversation: Conversation, text: str, replies: Any):
    """One turn through the skill; returns the mock that stood in for the model."""
    ctx = SkillContext(
        conversation=conversation, bot_user=bot_user, message_text=text, trace_id="t-clock"
    )
    with (
        patch("apps.skills.booking.provider.get_booking_provider", return_value=_NoCatalogue()),
        _patch_provider_complete(replies) as model,
        tenant_scope(tenant),
    ):
        BookingSkill().handle(ctx)
    return model


def _block(model_call: Any, title: str) -> str:
    system = model_call.args[0][0]["content"]
    blocks = [part for part in system.split("\n\n") if part.startswith(title)]
    assert len(blocks) == 1, system
    return blocks[0]


# ─── «Сейчас» ──────────────────────────────────────────────────────────────


@freeze_time("2026-12-17T21:30:00Z")
@pytest.mark.parametrize(
    ("zone", "salon_now"),
    [
        # Half past midnight: the server still says the 17th.
        pytest.param("Europe/Moscow", "2026-12-18T00:30+03:00", id="moscow"),
        pytest.param("Asia/Yekaterinburg", "2026-12-18T02:30+05:00", id="yekaterinburg"),
        pytest.param("Europe/Kaliningrad", "2026-12-17T23:30+02:00", id="kaliningrad"),
        # No zone set — the rule of ``apps.tenancy.timezones``: Moscow.
        pytest.param("", "2026-12-18T00:30+03:00", id="zone-not-set"),
    ],
)
def test_now_is_the_salons_clock(zone: str, salon_now: str) -> None:
    payload = _flow_context_payload(
        {"flow": "reschedule", "bookings": []},
        tenant=SimpleNamespace(pk=None, timezone=zone),
        query_text="на завтра в 15:00",
    )

    assert payload is not None
    assert payload["now_local"] == salon_now


# ─── the visits the model reads ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("zone", "on_the_salons_clock"),
    [
        pytest.param("Europe/Moscow", "2026-12-18T15:00:00+03:00", id="moscow"),
        pytest.param("Asia/Yekaterinburg", "2026-12-18T17:00:00+05:00", id="yekaterinburg"),
        pytest.param("", "2026-12-18T15:00:00+03:00", id="zone-not-set"),
    ],
)
def test_a_listed_visit_is_on_its_salons_clock(zone: str, on_the_salons_clock: str) -> None:
    tenant = _salon("clock-list", zone)
    me = _person(tenant)
    _book(tenant, me)

    with tenant_scope(tenant):
        result = show_my_bookings(client=None, tenant=tenant, bot_user=me)

    assert [row.visit_at for row in result.bookings] == [on_the_salons_clock]


def test_each_visit_is_on_its_own_salons_clock() -> None:
    """«Мои записи» spans every salon of the person (DRF-2436 B)."""
    moscow = _salon("clock-msk", "Europe/Moscow", name="Формула тела")
    yekaterinburg = _salon("clock-ekb", "Asia/Yekaterinburg", name="Люмина")
    me = _person(moscow)
    _book(moscow, me, service="Маникюр")
    _book(yekaterinburg, _person(yekaterinburg), service="Массаж")

    with tenant_scope(moscow):
        result = show_my_bookings(client=None, tenant=moscow, bot_user=me)

    # By service, not by position: both rows were created in the same frozen
    # instant, and the list is ordered by ``-created_at`` alone.
    assert {row.service_name: row.visit_at for row in result.bookings} == {
        "Маникюр": "2026-12-18T15:00:00+03:00",
        "Массаж": "2026-12-18T17:00:00+05:00",
    }
    # The words for the person and the moment for the model agree, outside
    # Moscow too.
    assert sorted(result.text.splitlines()[1:]) == [
        "• Маникюр — мастер Ольга · Формула тела, 18.12.2026 в 15:00",
        "• Массаж — мастер Ольга · Люмина, 18.12.2026 в 17:00",
    ]


def test_the_words_for_the_person_did_not_change() -> None:
    """A pin, green before this change: the text went by the salon's zone
    already (``visit_time_words``); only what the model reads has moved."""
    tenant = _salon("clock-words", "Europe/Moscow", name="Формула тела")
    me = _person(tenant)
    _book(tenant, me)

    with tenant_scope(tenant):
        result = show_my_bookings(client=None, tenant=tenant, bot_user=me)

    assert result.text.splitlines() == [
        "Твои предстоящие записи:",
        "• Маникюр — мастер Ольга · Формула тела, 18.12.2026 в 15:00",
    ]


def test_the_bookings_block_carries_the_salons_clock() -> None:
    tenant = _salon("clock-block", "Europe/Moscow")
    me = _person(tenant)
    conversation = Conversation.all_tenants.create(tenant=tenant, bot_user=me)
    _book(tenant, me)

    model = _turn(
        tenant,
        me,
        conversation,
        "что у меня там",
        [
            _completion(tool_calls=[ToolCall(id="c1", name="show_my_bookings", arguments={})]),
            _completion(text="У тебя маникюр сегодня в 15:00."),
        ],
    )

    assert model.call_count == 2
    block = _block(model.call_args_list[1], "ПРЕДСТОЯЩИЕ ЗАПИСИ")
    assert "в 2026-12-18T15:00:00+03:00" in block
    assert "+00:00" not in block


def test_now_and_the_visits_share_one_axis() -> None:
    """Through the skill, for a salon that is NOT in Moscow: the scenario
    block is built from the conversation's salon, and a visit an hour ahead
    must read as ahead of «сейчас»."""
    tenant = _salon("clock-flow", "Asia/Yekaterinburg")
    me = _person(tenant)
    conversation = Conversation.all_tenants.create(tenant=tenant, bot_user=me)
    _book(tenant, me)

    _turn(
        tenant,
        me,
        conversation,
        "Перенеси мою запись",
        [
            _completion(tool_calls=[ToolCall(id="c1", name="show_my_bookings", arguments={})]),
            _completion(text="Какую запись перенести?"),
        ],
    )
    conversation.refresh_from_db()
    stored = conversation.skill_state[_FLOW_STATE_KEY]["bookings"]
    assert [row["visit_at"] for row in stored] == ["2026-12-18T17:00:00+05:00"]

    model = _turn(tenant, me, conversation, "Первую", [_completion(text="На какое время?")])

    block = _block(model.call_args_list[0], "АКТИВНЫЙ СЦЕНАРИЙ")
    assert "Сейчас: 2026-12-18T16:00+05:00 (локальное время салона)." in block
    assert ", 2026-12-18T17:00:00+05:00 (record_id=" in block
    assert "+00:00" not in block
    assert "+03:00" not in block
