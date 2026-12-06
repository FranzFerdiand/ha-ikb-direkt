"""Config flow checks run against real Home Assistant classes in HA CI."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.data_entry_flow import FlowManagerIndexView
from custom_components.ikb_direkt import async_setup_entry
from custom_components.ikb_direkt.config_flow import (
    IKBDirektConfigFlow,
    IKBDirektOptionsFlow,
)
from custom_components.ikb_direkt.api import MeterPoint


def meter(kind="Verbrauch", raw="{}"):
    return MeterPoint("AT1", "M1", kind, "", "", raw, kind)


def flow():
    obj = IKBDirektConfigFlow()
    obj.hass = MagicMock()
    obj.async_set_unique_id = AsyncMock()
    obj._abort_if_unique_id_configured = MagicMock()
    obj._async_current_entries = MagicMock(return_value=[])
    obj.async_create_entry = MagicMock(side_effect=lambda **kwargs: kwargs)
    obj.async_show_form = MagicMock(side_effect=lambda **kwargs: kwargs)
    return obj


@pytest.mark.asyncio
async def test_meter_selection_preserves_type_days_and_deduplicates_months():
    obj = flow()
    client = MagicMock()
    client.login = AsyncMock()
    client.get_meters = AsyncMock(return_value=[meter(), meter(raw='{"month":2}'), meter("Einspeisung")])
    client.close = AsyncMock()
    with patch("custom_components.ikb_direkt.config_flow.IKBDirektClient", return_value=client):
        result = await obj.async_step_user({"username":"u", "password":"p", "historical_days":100})
    assert result["step_id"] == "meter"
    assert len(obj._meters) == 2
    client.close.assert_awaited_once()
    result = await obj.async_step_meter({"meter_id":"AT1|Einspeisung"})
    assert result["data"]["reading_type"] == "Einspeisung"
    assert result["data"]["historical_days"] == 100
    obj.async_set_unique_id.assert_awaited_once_with("at1_einspeisung")


async def test_meter_series_configured_under_legacy_account_cannot_be_added_twice():
    obj = flow()
    obj._username = "second-account"
    obj._async_current_entries.return_value = [
        SimpleNamespace(data={"meter_id": "at1", "username": "first-account"})
    ]
    obj.async_abort = MagicMock(side_effect=lambda **kwargs: kwargs)

    assert await obj._create_meter_entry(meter()) == {"reason": "already_configured"}
    obj.async_create_entry.assert_not_called()
    assert (await obj._create_meter_entry(meter("Einspeisung")))["data"]["reading_type"] == "Einspeisung"


async def test_legacy_config_entries_cannot_refresh_the_same_meter_concurrently():
    hass = SimpleNamespace(data={})
    entry = SimpleNamespace(
        entry_id="first", data={"username": "first-account", "password": "p", "meter_id": "AT1"}
    )
    duplicate = SimpleNamespace(
        entry_id="second", data={**entry.data, "username": "second-account", "meter_id": "at1"}
    )
    started = asyncio.Event()
    finish = asyncio.Event()

    async def fail_refresh():
        started.set()
        await finish.wait()
        raise RuntimeError("portal offline")

    coordinator = SimpleNamespace(
        statistic_id="ikb_direkt:at1_verbrauch", async_config_entry_first_refresh=fail_refresh
    )
    client = SimpleNamespace(close=AsyncMock())
    with (
        patch("custom_components.ikb_direkt.IKBDirektCoordinator", return_value=coordinator),
        patch("custom_components.ikb_direkt.IKBDirektClient", return_value=client),
    ):
        active = asyncio.create_task(async_setup_entry(hass, entry))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            with pytest.raises(ConfigEntryError, match="already configured"):
                await async_setup_entry(hass, duplicate)
        finally:
            finish.set()
            with pytest.raises(RuntimeError, match="portal offline"):
                await active

    assert not hass.data["ikb_direkt"]
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_setup_closes_temporary_client():
    from custom_components.ikb_direkt.api import IKBAuthenticationError
    obj = flow()
    client = MagicMock()
    client.login = AsyncMock(side_effect=IKBAuthenticationError("bad credentials"))
    client.close = AsyncMock()
    with patch("custom_components.ikb_direkt.config_flow.IKBDirektClient", return_value=client):
        result = await obj.async_step_user({"username":"u", "password":"p"})
    assert result["errors"] == {"base":"invalid_auth"}
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_reauth_checks_meter_and_updates_existing_entry():
    obj = flow()
    entry = SimpleNamespace(entry_id="entry", data={"username":"u", "password":"old", "meter_id":"AT1"})
    obj._reauth_entry = entry
    obj.hass.config_entries.async_reload = AsyncMock()
    obj.async_abort = MagicMock(side_effect=lambda **kwargs: kwargs)
    client = MagicMock()
    client.get_meters = AsyncMock(return_value=[meter()])
    client.close = AsyncMock()
    with patch("custom_components.ikb_direkt.config_flow.IKBDirektClient", return_value=client):
        result = await obj.async_step_reauth_confirm({"password":"new"})
    assert result["reason"] == "reauth_successful"
    assert obj.hass.config_entries.async_update_entry.call_args.kwargs["data"]["password"] == "new"
    obj.hass.config_entries.async_reload.assert_awaited_once_with("entry")
    client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    ["base_price_year", "energy_price", "offpeak_price", "grid_base_price_year", "grid_energy_price"],
)
@pytest.mark.parametrize("bad_value", ["nan", "inf", "-inf"])
async def test_options_flow_rejects_non_finite_tariff_inputs(field, bad_value):
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    options_flow = IKBDirektOptionsFlow(entry)
    options_flow.flow_id = "flow"
    options_flow.handler = "entry"
    options_flow.context = {}
    # Home Assistant supplies coerced prices to the options step.
    result = await options_flow.async_step_init({field: float(bad_value)})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {field: "invalid_tariff_price"}


@pytest.mark.parametrize("stored", [0.25, None, float("nan")])
async def test_tariff_options_render_and_can_be_saved(stored):
    entry = SimpleNamespace(entry_id="entry", data={}, options={"energy_price": stored})
    options_flow = IKBDirektOptionsFlow(entry)
    options_flow.flow_id = "flow"
    options_flow.handler = "entry"
    options_flow.context = {}
    form = await options_flow.async_step_init()

    view = FlowManagerIndexView(MagicMock())
    fields = {field["name"]: field for field in view._prepare_result_json(form)["data_schema"]}
    assert set(fields) >= {
        "base_price_year",
        "energy_price",
        "offpeak_price",
        "grid_base_price_year",
        "grid_energy_price",
    }
    assert fields["grid_base_price_year"]["default"] == 0.0
    assert fields["grid_energy_price"]["default"] == 0.0
    assert fields["tariff_model"]["selector"]["select"]["translation_key"] == "tariff_model"
    assert fields["tariff_model"]["selector"]["select"]["options"] == [
        "none",
        "fixed",
        "dual_summer_noon",
    ]
    assert fields["offpeak_start_hour"]["selector"]["number"] == {
        "min": 0.0,
        "max": 23.0,
        "step": 1.0,
        "mode": "box",
    }
    assert fields["offpeak_end_hour"]["selector"]["number"] == {
        "min": 1.0,
        "max": 24.0,
        "step": 1.0,
        "mode": "box",
    }
    if stored == 0.25:
        assert fields["energy_price"]["default"] == 0.25
        assert form["errors"] == {}
    else:
        assert "default" not in fields["energy_price"]
        assert form["errors"] == {"energy_price": "invalid_tariff_price"}

    import voluptuous as vol
    with pytest.raises(vol.Invalid):
        form["data_schema"]({"grid_base_price_year": "-1"})

    validated = form["data_schema"]({
        "tariff_model": "dual_summer_noon",
        "base_price_year": "12.5",
        "energy_price": "0.25",
        "offpeak_price": "-0.05",
        "grid_base_price_year": "14.4",
        "grid_energy_price": "0.103",
        "offpeak_start_hour": 12,
        "offpeak_end_hour": 15,
    })
    result = await options_flow.async_step_init(validated)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["tariff_model"] == "dual_summer_noon"
    assert result["data"]["base_price_year"] == 12.5
    assert result["data"]["energy_price"] == 0.25
    assert result["data"]["offpeak_price"] == -0.05
    assert result["data"]["grid_base_price_year"] == 14.4
    assert result["data"]["grid_energy_price"] == 0.103
    assert result["data"]["offpeak_start_hour"] == 12
    assert type(result["data"]["offpeak_start_hour"]) is int
    assert result["data"]["offpeak_end_hour"] == 15
    assert type(result["data"]["offpeak_end_hour"]) is int


@pytest.mark.asyncio
async def test_options_flow_rejects_invalid_offpeak_window():
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    options_flow = IKBDirektOptionsFlow(entry)
    options_flow.flow_id = "flow"
    options_flow.handler = "entry"
    options_flow.context = {}
    result = await options_flow.async_step_init(
        {"offpeak_start_hour": 16.0, "offpeak_end_hour": 16.0}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_offpeak_window"}
