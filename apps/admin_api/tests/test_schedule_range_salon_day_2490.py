"""GH #2490 — окно расписания без ``from`` начинается с дня салона.

Экран «Рабочее время» может не прислать ``from``; тогда окно открывалось от
``timezone.localdate()`` — дня сервера (UTC). После полуночи в салоне экран
показывал вчерашний день первым.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from django.test import Client

from apps.catalog.models import CatalogMaster
from apps.identity.models import BotUser
from apps.tenancy.models import Tenant
from tests.support.catalog_mirror import sync_shaped

from . import test_master_exceptions as exceptions_view
from . import test_master_schedule as schedule_view

pytestmark = pytest.mark.django_db

AFTER_MOSCOW_MIDNIGHT = datetime(2027, 3, 10, 22, 30, tzinfo=UTC)
AFTER_URAL_MIDNIGHT = datetime(2027, 3, 10, 20, 0, tzinfo=UTC)

CASES = [
    pytest.param("Europe/Moscow", AFTER_MOSCOW_MIDNIGHT, "2027-03-11", id="moscow-after-midnight"),
    pytest.param("Asia/Yekaterinburg", AFTER_URAL_MIDNIGHT, "2027-03-11", id="ural-after-midnight"),
    pytest.param("Europe/Moscow", AFTER_URAL_MIDNIGHT, "2027-03-10", id="moscow-before-midnight"),
]


def _at(monkeypatch: pytest.MonkeyPatch, tenant: Tenant, zone: str, moment: datetime) -> None:
    Tenant.objects.filter(pk=tenant.pk).update(timezone=zone)
    monkeypatch.setattr("django.utils.timezone.now", lambda: moment)


@pytest.fixture
def exceptions_master(tenant: Tenant) -> CatalogMaster:
    return sync_shaped(
        CatalogMaster.all_tenants.create(
            tenant=tenant,
            external_id=2490,
            external_updated_at=datetime.now(tz=UTC),
            name="Ольга Синхронная",
            ayla_user_id=uuid.uuid4(),
        )
    )


@pytest.fixture
def schedule_master(tenant: Tenant) -> CatalogMaster:
    # DRF-1933: строка как у синка — id каталога равен первичному ключу.
    row_id = uuid.uuid4()
    return CatalogMaster.all_tenants.create(
        id=row_id,
        catalog_specialist_id=row_id,
        tenant=tenant,
        external_id=2491,
        external_updated_at=datetime.now(tz=UTC),
        name="Ольга Синхронная",
        ayla_user_id=uuid.uuid4(),
    )


@pytest.fixture
def day_view_reads_ayla(monkeypatch: pytest.MonkeyPatch, settings) -> None:
    """Кадр расписания — из заглушки каталога (оба адреса, см. test_master_schedule)."""
    settings.BOOKING_VIA_AYLA_REST = True
    fake = schedule_view._FakeSalonClient(schedule_view._wire_week())
    monkeypatch.setattr("apps.integrations.ayla.salon_client.get_salon_client", lambda: fake)
    monkeypatch.setattr("apps.master_api.services.schedule_frame.get_salon_client", lambda: fake)


@pytest.mark.parametrize(("zone", "moment", "first_day"), CASES)
def test_the_exceptions_window_opens_on_the_salons_day(
    client: Client,
    owner_bot_user: BotUser,
    tenant: Tenant,
    exceptions_master: CatalogMaster,
    monkeypatch: pytest.MonkeyPatch,
    settings,
    zone: str,
    moment: datetime,
    first_day: str,
) -> None:
    settings.BOOKING_VIA_AYLA_REST = True
    fake = exceptions_view._FakeSalonClient()
    monkeypatch.setattr("apps.admin_api.views_master_exceptions.get_salon_client", lambda: fake)
    _at(monkeypatch, tenant, zone, moment)

    answer = exceptions_view._get(client, exceptions_master)

    assert answer.status_code == 200, answer.content[:200]
    assert answer.json()["from"] == first_day


def test_a_named_from_is_kept(
    client: Client,
    owner_bot_user: BotUser,
    tenant: Tenant,
    exceptions_master: CatalogMaster,
    monkeypatch: pytest.MonkeyPatch,
    settings,
) -> None:
    settings.BOOKING_VIA_AYLA_REST = True
    fake = exceptions_view._FakeSalonClient()
    monkeypatch.setattr("apps.admin_api.views_master_exceptions.get_salon_client", lambda: fake)
    _at(monkeypatch, tenant, "Europe/Moscow", AFTER_MOSCOW_MIDNIGHT)

    answer = exceptions_view._get(client, exceptions_master, **{"from": "2027-03-01"})

    assert answer.json()["from"] == "2027-03-01"


@pytest.mark.parametrize(("zone", "moment", "first_day"), CASES)
def test_the_day_view_window_opens_on_the_salons_day(
    client: Client,
    owner_bot_user: BotUser,
    tenant: Tenant,
    schedule_master: CatalogMaster,
    day_view_reads_ayla: None,
    monkeypatch: pytest.MonkeyPatch,
    zone: str,
    moment: datetime,
    first_day: str,
) -> None:
    _at(monkeypatch, tenant, zone, moment)

    answer = schedule_view._get_day(client, schedule_master)

    assert answer.status_code == 200, answer.content[:200]
    body = answer.json()
    assert body["from"] == first_day
    assert body["days"][0]["date"] == first_day
