"""Run the coordinator against Home Assistant and a real SQLite Recorder."""
from datetime import datetime, timedelta, timezone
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
