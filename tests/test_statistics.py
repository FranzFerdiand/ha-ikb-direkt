"""Regressions for delayed IKB deliveries, cumulative corrections and tariffs."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.ikb_direkt.api import Reading
from custom_components.ikb_direkt.coordinator import (
    calculate_hourly_costs, delivered_hourly_readings, reconcile_statistics,
)

START = datetime(2024, 6, 1, 8, tzinfo=timezone.utc)


def intervals(hour=START, values=(0.25, 0.25, 0.25, 0.25)):
    ts = int(hour.timestamp())
    return [Reading(ts + i * 900, ts + (i + 1) * 900, v) for i, v in enumerate(values)]


def test_partial_hour_then_delivery_then_correction_is_idempotent():
    first = reconcile_statistics([], delivered_hourly_readings(intervals()[:1]))
    assert first == []
    second = reconcile_statistics(first, delivered_hourly_readings(intervals()))
    assert second[-1]["sum"] == 1
    third = reconcile_statistics(second, delivered_hourly_readings(intervals()))
    assert third == second
    changed = reconcile_statistics(third, delivered_hourly_readings(intervals(values=(.5,) * 4)))
    assert changed[-1]["sum"] == 2


def test_correction_propagates_to_later_hours_and_retains_missing_history():
    old = reconcile_statistics([], {START: 1, START + timedelta(hours=2): 2})
    fixed = reconcile_statistics(old, {START: 3, START + timedelta(hours=1): .5})
    assert [s["sum"] for s in fixed] == [3, 3.5, 5.5]
    assert reconcile_statistics(fixed, {}) == fixed


def test_old_partial_hour_is_repaired():
    old = [{"start": START.timestamp(), "state": .25, "sum": .25}]
    fixed = reconcile_statistics(old, delivered_hourly_readings(intervals()))
    assert fixed[-1]["sum"] == 1


def test_placeholder_zero_hours_are_not_confirmed_by_age():
    assert delivered_hourly_readings(intervals(values=(0,) * 4)) == {}
    readings = intervals() + intervals(START + timedelta(hours=1), (0,) * 4)
    assert len(delivered_hourly_readings(readings)) == 1
    readings += intervals(START + timedelta(hours=2))
    assert delivered_hourly_readings(readings)[START + timedelta(hours=1)] == 0


def test_missing_interval_and_unfinished_hour_not_finalized():
    assert delivered_hourly_readings(intervals()[1:]) == {}
    assert delivered_hourly_readings(intervals(), now=START + timedelta(minutes=30)) == {}


def test_cost_backfill_over_1000_hours_and_price_correction():
    readings = [Reading(int((START + timedelta(hours=i)).timestamp()),
                        int((START + timedelta(hours=i + 1)).timestamp()), 1) for i in range(1500)]
    old = calculate_hourly_costs(readings, "fixed", 0, .1, 0, confirmed=True)
    new = calculate_hourly_costs(readings, "fixed", 0, .2, 0, confirmed=True)
    assert len(new) == 1500
    assert old[-1]["sum"] == 150
    assert new[-1]["sum"] == 300


@pytest.mark.parametrize("year,hours", [(2024, 8784), (2025, 8760)])
def test_base_fee_for_confirmed_zero_hour_and_leap_year(year, hours):
    start = int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp())
    rows = calculate_hourly_costs([Reading(start, start + 3600, 0)], "fixed", hours, .2, 0, confirmed=True)
    assert rows[0]["state"] == 1


@pytest.mark.parametrize("utc_hour,expected", [(7, .2), (8, 0), (13, 0), (14, .2)])
def test_free_offpeak_uses_austrian_timezone(utc_hour, expected):
    start = int(START.replace(hour=utc_hour).timestamp())
    rows = calculate_hourly_costs([Reading(start, start + 3600, 1)], "dual_summer_noon", 0, .2, 0)
    assert rows[0]["state"] == expected


def test_custom_offpeak_window():
    start = int(START.timestamp())  # 10:00 Vienna, outside 12-14.
    rows = calculate_hourly_costs([Reading(start, start + 3600, 1)], "dual_summer_noon", 0, .2, .1,
                                 offpeak_start_hour=12, offpeak_end_hour=14)
    assert rows[0]["state"] == .2


@pytest.mark.parametrize("baseline", [0.0, 10.0])
def test_reconcile_does_not_restore_pruned_hours(baseline):
    pruned_head = [{"start": START + timedelta(hours=2), "state": 2.0, "sum": baseline + 2.0}]
    delivered = {START: 3.0, START + timedelta(hours=2): 2.0, START + timedelta(hours=3): 1.0}
    rows = reconcile_statistics(pruned_head, delivered)
    assert [r["start"] for r in rows] == [START + timedelta(hours=2), START + timedelta(hours=3)]
    assert [r["sum"] for r in rows] == [baseline + 2.0, baseline + 3.0]


def test_cumulative_sum_does_not_drift_across_reload():
    readings = (
        intervals(START, (0.000035,) * 4)
        + intervals(START + timedelta(hours=1), (0.000035,) * 4)
    )
    first = reconcile_statistics([], delivered_hourly_readings(readings))
    reloaded = reconcile_statistics(first, {})
    assert [r["state"] for r in first] == pytest.approx([0.00014, 0.00014])
    assert [r["sum"] for r in first] == pytest.approx([0.00014, 0.00028])
    assert reloaded == first


def test_legacy_sums_survive_refresh_and_receive_corrections():
    next_hour = START + timedelta(hours=1)
    legacy = [
        {"start": START, "state": 0.0001, "sum": 0.0001},
        {"start": next_hour, "state": 0.0001, "sum": 0.0003},
    ]
    assert reconcile_statistics(legacy, {}) == legacy
    assert reconcile_statistics(legacy, {START: 0.00014, next_hour: 0.00014}) == legacy
    corrected = reconcile_statistics(legacy, {START: 0.0003})
    assert [row["sum"] for row in corrected] == pytest.approx([0.0003, 0.0005])
    assert reconcile_statistics(corrected, {}) == corrected


def test_annual_base_fee_keeps_full_total():
    start = int(datetime(2025, 1, 1, tzinfo=ZoneInfo("Europe/Vienna")).timestamp())
    readings = [Reading(ts, ts + 3600, 0) for ts in range(start, start + 8760 * 3600, 3600)]
    rows = calculate_hourly_costs(readings, "fixed", 100, 0, 0, confirmed=True)
    assert rows[-1]["sum"] == 100


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_tariff_prices_rejected(bad):
    with pytest.raises(ValueError, match="finite"):
        calculate_hourly_costs([Reading(int(START.timestamp()), int(START.timestamp()) + 3600, 1)],
                               "fixed", 0.0, bad, 0.0, confirmed=True)
    with pytest.raises(ValueError, match="finite"):
        calculate_hourly_costs([Reading(int(START.timestamp()), int(START.timestamp()) + 3600, 1)],
                               "fixed", 0.0, 0.1, 0.0, grid_energy_price=bad, confirmed=True)


def test_grid_fees_added_to_hourly_and_annual_costs():
    summer_noon = int(datetime(2026, 6, 15, 12, 0, tzinfo=ZoneInfo("Europe/Vienna")).timestamp())
    winter_hour = int(datetime(2026, 11, 15, 12, 0, tzinfo=ZoneInfo("Europe/Vienna")).timestamp())
    readings = [
        Reading(summer_noon, summer_noon + 3600, 2.0),
        Reading(winter_hour, winter_hour + 3600, 3.0),
    ]
    rows = calculate_hourly_costs(
        readings,
        "dual_summer_noon",
        base_price_year=26.40,
        energy_price=0.11995,
        offpeak_price=0.05998,
        grid_base_price_year=87.60,
        grid_energy_price=0.10,
        confirmed=True,
    )
    base_per_hour = (26.40 + 87.60) / 8760
    assert rows[0]["state"] == pytest.approx(round(2.0 * (0.05998 + 0.10) + base_per_hour, 4))
    assert rows[1]["state"] == pytest.approx(round(3.0 * (0.11995 + 0.10) + base_per_hour, 4))


@pytest.mark.parametrize("field", ["base_price_year", "grid_base_price_year"])
def test_negative_annual_base_prices_rejected(field):
    reading = [Reading(int(START.timestamp()), int(START.timestamp()) + 3600, 1)]
    kwargs = {"base_price_year": 0.0, "grid_base_price_year": 0.0, field: -10.0}
    with pytest.raises(ValueError, match="negative"):
        calculate_hourly_costs(
            reading,
            "fixed",
            kwargs["base_price_year"],
            0.1,
            0.0,
            grid_base_price_year=kwargs["grid_base_price_year"],
            confirmed=True,
        )
