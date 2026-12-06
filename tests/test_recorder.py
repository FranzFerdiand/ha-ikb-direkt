"""Run the coordinator against Home Assistant and a real SQLite Recorder."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntries
from homeassistant.setup import async_setup_component
from homeassistant import loader
from homeassistant.helpers.recorder import async_initialize_recorder, session_scope
from homeassistant.helpers import frame
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import Statistics, StatisticsMeta
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    list_statistic_ids,
    statistics_during_period,
)
from sqlalchemy import delete, select

from custom_components.ikb_direkt.api import MeterPoint
from custom_components.ikb_direkt.coordinator import IKBDirektCoordinator, UpdateFailed
from tests.test_statistics import intervals


@pytest.fixture
async def recorder_hass(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.config.time_zone = "Europe/Vienna"
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    loader.async_setup(hass)
    frame.async_setup(hass)
    async_initialize_recorder(hass)
    assert await async_setup_component(hass, "recorder", {
        "recorder": {"db_url": f"sqlite:///{tmp_path / 'test.db'}"}
    })
    await hass.async_start()
    await hass.async_block_till_done()
    await hass.async_add_executor_job(get_instance(hass).block_till_done)
    yield hass
    await hass.async_stop()


async def read_rows(hass, ids):
    await hass.async_add_executor_job(get_instance(hass).block_till_done)
    return await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, datetime(1970, 1, 1, tzinfo=timezone.utc),
        None, set(ids), "hour", {"energy": "kWh"}, {"state", "sum"})


async def test_real_recorder_corrections_costs_and_empty_response(recorder_hass):
    hass = recorder_hass
    meter = MeterPoint("AT1", "M1", "Verbrauch", "", "", "{}", "Test")
    client = SimpleNamespace(get_meters=AsyncMock(return_value=[meter]), get_load_profile=AsyncMock())
    entry = SimpleNamespace(
        data={},
        options={"tariff_model": "fixed", "energy_price": .2},
        async_on_unload=lambda *_: None,
    )
    coordinator = IKBDirektCoordinator(hass, client, meter, entry)
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(days=2)
    client.get_load_profile.return_value = intervals(hour)
    data = await coordinator._async_update_data()
    rows = await read_rows(hass, [coordinator.statistic_id, coordinator.cost_statistic_id])
    assert data["total_imported_kwh"] == rows[coordinator.statistic_id][-1]["sum"] == 1
    assert rows[coordinator.cost_statistic_id][-1]["sum"] == .2

    meta = {
        m["statistic_id"]: m
        for m in await get_instance(hass).async_add_executor_job(
            list_statistic_ids, hass, {coordinator.statistic_id, coordinator.cost_statistic_id}
        )
    }
    assert meta[coordinator.statistic_id]["unit_class"] == "energy"
    assert meta[coordinator.statistic_id]["mean_type"] == StatisticMeanType.NONE
    assert meta[coordinator.cost_statistic_id]["unit_class"] is None
    assert meta[coordinator.cost_statistic_id]["mean_type"] == StatisticMeanType.NONE

    client.get_load_profile.return_value = intervals(hour, (.5,) * 4) + intervals(hour + timedelta(hours=1))
    data = await coordinator._async_update_data()
    rows = await read_rows(hass, [coordinator.statistic_id, coordinator.cost_statistic_id])
    assert len(rows[coordinator.statistic_id]) == 2
    assert data["total_imported_kwh"] == rows[coordinator.statistic_id][-1]["sum"] == 3
    assert rows[coordinator.cost_statistic_id][-1]["sum"] == .6

    # The same response must neither double-count nor create extra rows.
    assert (await coordinator._async_update_data())["total_imported_kwh"] == 3
    await hass.async_add_executor_job(get_instance(hass).block_till_done)
    # Prices change even when the portal has no data; use persisted energy.
    entry.options["energy_price"] = .4
    client.get_load_profile.return_value = []
    data = await coordinator._async_update_data()
    rows = await read_rows(hass, [coordinator.cost_statistic_id])
    assert rows[coordinator.cost_statistic_id][-1]["sum"] == 1.2
    assert data["total_imported_kwh"] == 3
    assert data["yesterday_data_delivered"] is False
    assert data["latest_reading_time"] is None

    # A recorder read error must not become a reset-to-zero import.
    with patch("custom_components.ikb_direkt.coordinator.statistics_during_period", side_effect=RuntimeError("DB offline")):
        with pytest.raises(UpdateFailed, match="Cannot read"):
            await coordinator._async_update_data()


async def test_real_recorder_preserves_cost_prefix_and_recovers_invalid_tariff(recorder_hass):
    hass = recorder_hass
    meter = MeterPoint("AT1", "M1", "Verbrauch", "", "", "{}", "Test")
    client = SimpleNamespace(get_meters=AsyncMock(return_value=[meter]), get_load_profile=AsyncMock())
    entry = SimpleNamespace(
        data={}, options={"tariff_model": "fixed", "energy_price": .2},
        async_on_unload=lambda *_: None,
    )
    coordinator = IKBDirektCoordinator(hass, client, meter, entry)
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(days=2)
    second_hour = hour + timedelta(hours=1)
    third_hour = hour + timedelta(hours=2)
    ids = [coordinator.statistic_id, coordinator.cost_statistic_id]
    client.get_load_profile.return_value = intervals(hour) + intervals(second_hour)
    await coordinator._async_update_data()
    initial = await read_rows(hass, ids)

    def prune_first_hour(statistic_id):
        with session_scope(hass=hass) as session:
            metadata_id = select(StatisticsMeta.id).where(
                StatisticsMeta.statistic_id == statistic_id
            ).scalar_subquery()
            session.execute(delete(Statistics).where(
                Statistics.metadata_id == metadata_id,
                Statistics.start_ts == hour.timestamp(),
            ))

    await get_instance(hass).async_add_executor_job(prune_first_hour, coordinator.statistic_id)
    client.get_load_profile.return_value = intervals(hour, (2.0,) * 4) + intervals(second_hour)
    assert (await coordinator._async_update_data())["total_imported_kwh"] == 2
    after_pruning = await read_rows(hass, ids)
    assert len(after_pruning[coordinator.statistic_id]) == 1
    assert after_pruning[coordinator.cost_statistic_id] == initial[coordinator.cost_statistic_id]

    client.get_load_profile.return_value += intervals(third_hour)
    for bad_price in (None, float("nan")):
        entry.options["energy_price"] = bad_price
        assert (await coordinator._async_update_data())["total_imported_kwh"] == 3
        rows = await read_rows(hass, ids)
        assert rows[coordinator.statistic_id][-1]["sum"] == 3
        assert rows[coordinator.cost_statistic_id] == initial[coordinator.cost_statistic_id]

    entry.options["energy_price"] = .4
    await coordinator._async_update_data()
    rows = await read_rows(hass, ids)
    assert [row["sum"] for row in rows[coordinator.cost_statistic_id]] == [.2, .6, 1.0]

    await get_instance(hass).async_add_executor_job(prune_first_hour, coordinator.cost_statistic_id)
    entry.options["energy_price"] = .5
    await coordinator._async_update_data()
    rows = await read_rows(hass, ids)
    assert [row["sum"] for row in rows[coordinator.cost_statistic_id]] == [.7, 1.2]


async def test_legacy_metadata_without_unit_class_omits_unit_class(recorder_hass):
    from typing import TypedDict

    class LegacyMeta(TypedDict):
        has_mean: bool
        has_sum: bool
        name: str
        source: str
        statistic_id: str
        unit_of_measurement: str

    meter = MeterPoint("AT1", "M1", "Verbrauch", "", "", "{}", "Test")
    entry = SimpleNamespace(data={}, options={}, async_on_unload=lambda *_: None)
    coordinator = IKBDirektCoordinator(recorder_hass, SimpleNamespace(), meter, entry)
    row = {"start": datetime(2026, 1, 1, tzinfo=timezone.utc), "state": 1.0, "sum": 1.0}

    with (
        patch("custom_components.ikb_direkt.coordinator.StatisticMetaData", LegacyMeta),
        patch("custom_components.ikb_direkt.coordinator.async_add_external_statistics") as add_stats,
    ):
        coordinator._write_changed(coordinator.statistic_id, "kWh", "energy", [row], [])

    metadata = add_stats.call_args.args[1]
    assert "unit_class" not in metadata


@pytest.mark.parametrize(
    ("yesterday", "hours"),
    [(date(2026, 12, 5), 24), (date(2026, 3, 29), 23), (date(2026, 10, 25), 25)],
)
async def test_skips_portal_fetch_until_midnight_once_yesterday_complete(recorder_hass, yesterday, hours):
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Vienna")
    hass = recorder_hass
    meter = MeterPoint("AT1", "M1", "Verbrauch", "", "", "{}", "Test")
    client = SimpleNamespace(get_meters=AsyncMock(return_value=[meter]), get_load_profile=AsyncMock())
    entry = SimpleNamespace(data={}, options={}, async_on_unload=lambda *_: None)
    coordinator = IKBDirektCoordinator(hass, client, meter, entry)
    assert coordinator.update_interval == timedelta(hours=6)

    today = yesterday + timedelta(days=1)
    y_start = datetime.combine(yesterday, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
    full_yesterday = [
        r
        for h in range(hours)
        for r in intervals(y_start + timedelta(hours=h))
    ]
    client.get_load_profile.return_value = full_yesterday

    noon = datetime.combine(today, datetime.min.time(), tzinfo=tz) + timedelta(hours=12)
    with (
        patch("custom_components.ikb_direkt.coordinator.dt_util.DEFAULT_TIME_ZONE", tz),
        patch("custom_components.ikb_direkt.coordinator.dt_util.now", return_value=noon),
    ):
        data = await coordinator._async_update_data()
    coordinator.data = data
    await hass.async_add_executor_job(get_instance(hass).block_till_done)
    assert client.get_meters.call_count == 1
    assert client.get_load_profile.call_count == 1
    assert data["yesterday_data_delivered"] is True
    assert data["yesterday_consumption_kwh"] == hours
    assert coordinator.update_interval == timedelta(hours=12, minutes=5)

    # Same day later: yesterday is already complete in Recorder -> skip portal requests.
    evening = noon + timedelta(hours=6)
    with (
        patch("custom_components.ikb_direkt.coordinator.dt_util.DEFAULT_TIME_ZONE", tz),
        patch("custom_components.ikb_direkt.coordinator.dt_util.now", return_value=evening),
    ):
        data2 = await coordinator._async_update_data()
    assert client.get_meters.call_count == 1
    assert client.get_load_profile.call_count == 1
    assert data2["yesterday_data_delivered"] is True
    assert data2["yesterday_consumption_kwh"] == hours
    assert data2["latest_reading_kwh"] == data["latest_reading_kwh"]
    assert data2["latest_reading_time"] == data["latest_reading_time"]
    assert coordinator.update_interval == timedelta(hours=6, minutes=5)

    # A failed first poll after midnight must retry on the normal interval.
    client.get_load_profile.side_effect = OSError("portal offline")
    after_midnight = noon + timedelta(hours=12, minutes=5)
    with (
        patch("custom_components.ikb_direkt.coordinator.dt_util.DEFAULT_TIME_ZONE", tz),
        patch("custom_components.ikb_direkt.coordinator.dt_util.now", return_value=after_midnight),
        pytest.raises(UpdateFailed, match="portal offline"),
    ):
        await coordinator._async_update_data()
    assert coordinator.update_interval == timedelta(hours=6)

    client.get_load_profile.side_effect = None
    client.get_load_profile.return_value = []
    with (
        patch("custom_components.ikb_direkt.coordinator.dt_util.DEFAULT_TIME_ZONE", tz),
        patch("custom_components.ikb_direkt.coordinator.dt_util.now", return_value=after_midnight),
    ):
        data3 = await coordinator._async_update_data()
    assert client.get_meters.call_count == 3
    assert client.get_load_profile.call_count == 3
    assert data3["yesterday_data_delivered"] is False
    assert coordinator.update_interval == timedelta(hours=6)


async def test_manual_refresh_and_reload_fetch_corrections_with_complete_yesterday(recorder_hass):
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Vienna")
    now = datetime(2026, 12, 6, 12, tzinfo=tz)
    first_hour = datetime(2026, 12, 5, tzinfo=tz).astimezone(timezone.utc)
    meter = MeterPoint("AT1", "M1", "Verbrauch", "", "", "{}", "Test")
    client = SimpleNamespace(get_meters=AsyncMock(return_value=[meter]), get_load_profile=AsyncMock())
    entry = SimpleNamespace(data={}, options={}, async_on_unload=lambda *_: None)
    coordinator = IKBDirektCoordinator(recorder_hass, client, meter, entry)
    client.get_load_profile.return_value = [
        r for hour in range(24) for r in intervals(first_hour + timedelta(hours=hour))
    ]

    with (
        patch("custom_components.ikb_direkt.coordinator.dt_util.DEFAULT_TIME_ZONE", tz),
        patch("custom_components.ikb_direkt.coordinator.dt_util.now", return_value=now),
    ):
        await coordinator.async_refresh()
        await read_rows(recorder_hass, [coordinator.statistic_id])
        client.get_load_profile.return_value[-4:] = intervals(
            first_hour + timedelta(hours=23), (0.5,) * 4
        )
        await coordinator.async_request_refresh()
        assert client.get_load_profile.await_count == 2
        assert coordinator.data["yesterday_consumption_kwh"] == 25.0

        await read_rows(recorder_hass, [coordinator.statistic_id])
        entry.options["historical_days"] = 100
        reloaded = IKBDirektCoordinator(recorder_hass, client, meter, entry)
        await reloaded.async_refresh()
        assert client.get_load_profile.await_count == 3
        assert client.get_load_profile.await_args.args[1] == now.date() - timedelta(days=100)
        assert reloaded.data["latest_reading_kwh"] == 0.5
        assert reloaded.data["latest_reading_time"] == coordinator.data["latest_reading_time"]


async def test_real_recorder_includes_grid_fees_in_cost_statistics(recorder_hass):
    hass = recorder_hass
    meter = MeterPoint("AT1", "M1", "Verbrauch", "", "", "{}", "Test")
    client = SimpleNamespace(get_meters=AsyncMock(return_value=[meter]), get_load_profile=AsyncMock())
    entry = SimpleNamespace(
        data={},
        options={
            "tariff_model": "fixed",
            "base_price_year": 0.0,
            "energy_price": 0.12,
            "grid_base_price_year": 87.60,
            "grid_energy_price": 0.10,
        },
        async_on_unload=lambda *_: None,
    )
    coordinator = IKBDirektCoordinator(hass, client, meter, entry)
    hour = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
    client.get_load_profile.return_value = intervals(hour)  # 1.0 kWh
    await coordinator._async_update_data()
    rows = await read_rows(hass, [coordinator.cost_statistic_id])
    # 1.0 * (0.12 + 0.10) + 87.60 / 8760 = 0.22 + 0.01 = 0.23 EUR
    assert rows[coordinator.cost_statistic_id][-1]["sum"] == pytest.approx(0.23)
