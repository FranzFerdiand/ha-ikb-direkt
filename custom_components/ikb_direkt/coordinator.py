"""DataUpdateCoordinator for IKB Direkt Smart Meter."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import calendar
import logging
import math
from zoneinfo import ZoneInfo
from typing import Any

try:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.exceptions import ConfigEntryAuthFailed
    from homeassistant.components.recorder import get_instance
    from homeassistant.const import UnitOfEnergy
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
    import homeassistant.util.dt as dt_util
except ImportError:
    class ConfigEntryAuthFailed(Exception):
        pass
    ConfigEntry = Any  # type: ignore[assignment, misc]
    HomeAssistant = Any  # type: ignore[assignment, misc]
    class UnitOfEnergy:  # type: ignore[no-redef]
        KILO_WATT_HOUR = "kWh"
    class UpdateFailed(Exception):  # type: ignore[no-redef]
        pass
    class DataUpdateCoordinator:  # type: ignore[no-redef, type-arg]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.hass = args[0]
            self.data = None
        def __class_getitem__(cls, item: Any) -> Any:
            return cls

    class DtUtil:
        DEFAULT_TIME_ZONE = timezone.utc
        @staticmethod
        def now() -> datetime:
            return datetime.now(timezone.utc)
    dt_util = DtUtil()  # type: ignore[assignment]


try:
    from homeassistant.components.recorder.models import (
        StatisticData,
        StatisticMetaData,
        StatisticMeanType,
    )
    from homeassistant.components.recorder.statistics import (
        async_add_external_statistics,
        statistics_during_period,
    )
    HAVE_RECORDER = True
except ImportError:
    try:
        from homeassistant.components.recorder.models import (
            StatisticData,
            StatisticMetaData,
        )
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
            statistics_during_period,
        )
        HAVE_RECORDER = True
        StatisticMeanType = None
    except ImportError:
        HAVE_RECORDER = False
        StatisticMeanType = None
        from dataclasses import dataclass
        from typing import TypedDict

        class StatisticData(TypedDict, total=False):  # type: ignore[no-redef]
            start: datetime
            state: float
            sum: float


        @dataclass
        class StatisticMetaData:  # type: ignore[no-redef]
            has_mean: bool
            has_sum: bool
            name: str
            source: str
            statistic_id: str
            unit_of_measurement: str
            unit_class: str | None = None
            mean_type: Any = None


from .api import IKBAuthenticationError, IKBDirektClient, MeterPoint, Reading
from .const import (
    CONF_BASE_PRICE_YEAR,
    CONF_ENERGY_PRICE,
    CONF_GRID_BASE_PRICE_YEAR,
    CONF_GRID_ENERGY_PRICE,
    CONF_HISTORICAL_DAYS,
    CONF_OFFPEAK_PRICE,
    CONF_TARIFF_MODEL,
    DEFAULT_HISTORICAL_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    RESOLUTION_15MIN,
    TARIFF_MODEL_DUAL_SUMMER_NOON,
    TARIFF_MODEL_FIXED,
    TARIFF_MODEL_NONE,
    meter_key,
)

_LOGGER = logging.getLogger(__name__)


def _parse_statistic_start(s: Any) -> datetime:
    """Parse start timestamp or datetime from recorder statistic."""
    if isinstance(s, (int, float)):
        return datetime.fromtimestamp(s, tz=timezone.utc)
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def parse_tariff_price(value: Any) -> float:
    """Convert a configuration value to a finite price."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as err:
        raise ValueError("Tariff prices must be finite numbers") from err
    if not math.isfinite(number):
        raise ValueError("Tariff prices must be finite numbers")
    return number


def _supports_unit_class() -> bool:
    """Return True if Home Assistant's StatisticMetaData accepts unit_class."""
    if StatisticMetaData is None:
        return False
    keys = (
        getattr(StatisticMetaData, "__required_keys__", frozenset())
        | getattr(StatisticMetaData, "__optional_keys__", frozenset())
    )
    if keys:
        return "unit_class" in keys
    return "unit_class" in getattr(StatisticMetaData, "__annotations__", {})


class IKBDirektCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Reconcile delivered intervals with the complete persisted hourly history."""

    def __init__(self, hass, client, meter, config_entry) -> None:
        kwargs = {
            "name": f"IKB Direkt ({meter.counting_point})",
            "update_interval": timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        }
        try:
            super().__init__(hass, _LOGGER, config_entry=config_entry, **kwargs)
        except TypeError:
            super().__init__(hass, _LOGGER, **kwargs)
        self.client = client
        self.meter = meter
        self.config_entry = config_entry
        self._last_portal_fetch_date: date | None = None
        self._force_portal_fetch = False
        self.statistic_id = f"{DOMAIN}:{meter_key(meter.counting_point, meter.reading_type)}"
        self.cost_statistic_id = f"{self.statistic_id}_kosten"

    def _option(self, key, default):
        return self.config_entry.options.get(key, self.config_entry.data.get(key, default))

    async def async_request_refresh(self) -> None:
        """Allow explicit entity updates to fetch during the automatic pause."""
        self._force_portal_fetch = True
        await super().async_request_refresh()

    async def _async_update_data(self) -> dict[str, Any]:
        # Home Assistant also uses this interval when a refresh fails.
        self.update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
        force_portal_fetch = self._force_portal_fetch
        self._force_portal_fetch = False
        now = dt_util.now()
        local_tz = dt_util.DEFAULT_TIME_ZONE
        local_now = now.astimezone(local_tz)
        today = local_now.date()
        yesterday = today - timedelta(days=1)
        day_start = datetime.combine(yesterday, datetime.min.time(), tzinfo=local_tz)
        day_end = datetime.combine(today, datetime.min.time(), tzinfo=local_tz)
        expected_hours = int((day_end.timestamp() - day_start.timestamp()) / 3600)
        days = self._option(CONF_HISTORICAL_DAYS, DEFAULT_HISTORICAL_DAYS)
        existing = {}
        if HAVE_RECORDER:
            # A failed read must never be mistaken for an empty DB and reset sums.
            try:
                existing = await get_instance(self.hass).async_add_executor_job(
                    statistics_during_period, self.hass,
                    datetime(1970, 1, 1, tzinfo=timezone.utc), None,
                    {self.statistic_id, self.cost_statistic_id}, "hour",
                    {"energy": "kWh"}, {"state", "sum"},
                )
            except Exception as err:
                raise UpdateFailed(f"Cannot read IKB statistics: {err}") from err

        old_energy = existing.get(self.statistic_id, [])
        existing_yesterday = sum(
            1 for s in old_energy
            if day_start <= _parse_statistic_start(s["start"]).astimezone(local_tz) < day_end
        )
        skipped_portal_fetch = (
            not force_portal_fetch
            and self._last_portal_fetch_date == today
            and existing_yesterday == expected_hours
        )
        if skipped_portal_fetch:
            _LOGGER.debug(
                "Yesterday (%s) already complete for %s; skipping portal request until midnight",
                yesterday.isoformat(),
                self.meter.counting_point,
            )
            readings = []
        else:
            fetch_start = today - timedelta(days=days)
            if old_energy:
                # After a long outage, fill the entire gap as well as the correction window.
                last_start = max(_parse_statistic_start(s["start"]) for s in old_energy)
                fetch_start = min(fetch_start, last_start.astimezone(local_tz).date())
            try:
                discovered = await self.client.get_meters()
                matching = [m for m in discovered if m.counting_point == self.meter.counting_point
                            and m.reading_type == self.meter.reading_type]
                readings = await self.client.get_load_profile(
                    matching or [self.meter], fetch_start, today, RESOLUTION_15MIN)
            except IKBAuthenticationError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except Exception as err:
                raise UpdateFailed(f"Error communicating with IKB Direkt: {err}") from err

        # Only complete, closed hours up to delivery evidence are eligible.
        delivered = delivered_hourly_readings(readings, now)
        energy = reconcile_statistics(old_energy, delivered)
        if HAVE_RECORDER:
            self._write_changed(self.statistic_id, "kWh", "energy", energy, old_energy)
            model = self._option(CONF_TARIFF_MODEL, TARIFF_MODEL_NONE)
            if model != TARIFF_MODEL_NONE and energy:
                # Reprice every retained energy hour and carry forward costs for any
                # earlier hours whose energy was pruned.
                hourly = [Reading(int(s["start"].timestamp()),
                                  int(s["start"].timestamp()) + 3600, s["state"])
                          for s in energy]
                old_costs = existing.get(self.cost_statistic_id, [])
                try:
                    costs = calculate_hourly_costs(
                        hourly,
                        model,
                        self._option(CONF_BASE_PRICE_YEAR, 0),
                        self._option(CONF_ENERGY_PRICE, 0),
                        self._option(CONF_OFFPEAK_PRICE, 0),
                        last_cost_sum=_cost_baseline(old_costs, energy[0]["start"]),
                        offpeak_start_hour=self._option("offpeak_start_hour", 10),
                        offpeak_end_hour=self._option("offpeak_end_hour", 16),
                        grid_base_price_year=self._option(CONF_GRID_BASE_PRICE_YEAR, 0),
                        grid_energy_price=self._option(CONF_GRID_ENERGY_PRICE, 0),
                        confirmed=True,
                    )
                except ValueError as err:
                    _LOGGER.warning("Skipping IKB cost statistics for %s: %s", self.statistic_id, err)
                else:
                    self._write_changed(self.cost_statistic_id, "EUR", None, costs, old_costs)

        yesterday_hours = [s for s in energy
                           if day_start <= s["start"].astimezone(local_tz) < day_end]
        # A single positive reading does not prove a full day has arrived.
        yesterday_complete = len(yesterday_hours) == expected_hours
        if yesterday_complete:
            next_run = day_end + timedelta(days=1, minutes=5)
            self.update_interval = timedelta(
                seconds=max(1.0, next_run.timestamp() - dt_util.now().timestamp())
            )
        if not skipped_portal_fetch:
            self._last_portal_fetch_date = today
        latest = max(
            (r for r in readings if r.kwh > 0 and r.end_datetime <= now),
            key=lambda r: r.start_timestamp,
            default=None,
        )
        previous_data = self.data or {}
        daily = {}
        for s in energy:
            d = s["start"].astimezone(local_tz).date()
            if d < today:
                daily[d] = daily.get(d, 0) + s["state"]
        last_day = max(daily) if daily else None
        return {
            "latest_reading_time": (
                latest.end_datetime.isoformat() if latest else previous_data.get("latest_reading_time")
            ),
            "latest_reading_kwh": (
                round(latest.kwh, 4) if latest else previous_data.get("latest_reading_kwh")
            ),
            "yesterday_consumption_kwh": round(sum(s["state"] for s in yesterday_hours), 3)
                if yesterday_complete else None,
            "yesterday_date": yesterday.isoformat(),
            "yesterday_data_delivered": yesterday_complete,
            "last_reported_date": last_day.isoformat() if last_day else None,
            "last_reported_kwh": round(daily[last_day], 3) if last_day else None,
            "total_imported_kwh": energy[-1]["sum"] if energy else 0.0,
        }

    def _write_changed(self, statistic_id, unit, unit_class, rows, previous):
        old = {_parse_statistic_start(s["start"]): s for s in previous}
        changed = [s for s in rows if s["start"] not in old or any(
            old[s["start"]].get(k) != s[k] for k in ("state", "sum"))]
        if not changed:
            return
        metadata = dict(
            source=DOMAIN,
            statistic_id=statistic_id,
            name=f"IKB {self.meter.meter_number} {self.meter.reading_type}"
                 + (" Kosten" if unit == "EUR" else ""),
            has_sum=True,
            unit_of_measurement=unit,
        )
        if _supports_unit_class():
            metadata["unit_class"] = unit_class
        if StatisticMeanType is not None:
            metadata["mean_type"] = StatisticMeanType.NONE
        else:
            metadata["has_mean"] = False
        async_add_external_statistics(self.hass, metadata, changed)


def delivered_hourly_readings(readings: list[Reading], now: datetime | None = None) -> dict[datetime, float]:
    """IKB zeros are ambiguous: never confirm trailing zeros by age alone.

    Zero hours preceding a later positive value are treated as delivered. Require
    full interval coverage; later responses can correct every accepted hour.
    """
    now = now or datetime.now(timezone.utc)
    valid = [r for r in readings if r.end_datetime <= now]
    positive = [r for r in valid if r.kwh > 0]
    if not positive:
        return {}
    horizon = max(r.start_datetime for r in positive).replace(minute=0, second=0, microsecond=0)
    buckets = {}
    for r in valid:
        hour = r.start_datetime.replace(minute=0, second=0, microsecond=0)
        if hour <= horizon and hour + timedelta(hours=1) <= now:
            buckets.setdefault(hour, {})[r.start_timestamp] = r
    delivered = {}
    for hour, intervals in buckets.items():
        cursor = int(hour.timestamp())
        for r in sorted(intervals.values(), key=lambda r: r.start_timestamp):
            if r.start_timestamp != cursor or r.end_timestamp <= cursor:
                break
            cursor = r.end_timestamp
        else:
            if cursor == int(hour.timestamp()) + 3600:
                delivered[hour] = sum(r.kwh for r in intervals.values())
    return delivered


def reconcile_statistics(previous, delivered) -> list[StatisticData]:
    """Replace hours and propagate corrections through every subsequent sum."""
    old = {_parse_statistic_start(s["start"]): s for s in previous}
    if old:
        # A zero baseline is also possible after pruning zero-consumption hours.
        first_retained = min(old)
        delivered = {hour: value for hour, value in delivered.items() if hour >= first_retained}

    result = []
    previous_sum = 0.0
    correction = 0.0
    for hour in sorted(old.keys() | delivered.keys()):
        if (row := old.get(hour)) is None:
            value = delivered[hour]
            correction += value
        else:
            state = float(row["state"])
            previous_sum = float(row["sum"])
            value = delivered.get(hour, state)
            # Legacy Recorder rows rounded state independently of the running sum.
            # A matching rounded reading supplies no evidence of a correction.
            if round(value, 4) == state:
                value = state
            correction += value - state
        result.append(StatisticData(start=hour, state=value, sum=previous_sum + correction))
    return result


def _cost_baseline(previous, first_energy_hour):
    """Keep the cost total that precedes the retained energy history."""
    ordered = sorted(previous, key=lambda row: _parse_statistic_start(row["start"]))
    baseline = None
    for row in ordered:
        hour = _parse_statistic_start(row["start"])
        if hour > first_energy_hour:
            break
        total = row["sum"]
        if total is None or not math.isfinite(total):
            continue
        if hour < first_energy_hour:
            baseline = total
        elif baseline is None:
            state = row["state"]
            if state is not None and math.isfinite(state):
                baseline = round(total - state, 4)
    return baseline if baseline is not None else 0.0


def _cumulative_statistics(hours, baseline=0.0, *, precision=None):
    result = []
    running = baseline
    for hour, value in sorted(hours.items()):
        running += value
        state = value if precision is None else round(value, precision)
        total = running if precision is None else round(running, precision)
        result.append(StatisticData(start=hour, state=state, sum=total))
    return result


def aggregate_readings_to_hourly_statistics(readings, last_stat_sum=0.0, last_stat_start=None):
    """Aggregate only delivered complete hours; coordinator handles reconciliation."""
    hours = delivered_hourly_readings(readings)
    if last_stat_start is not None:
        hours = {h: value for h, value in hours.items() if h > last_stat_start}
    return _cumulative_statistics(hours, last_stat_sum)


def calculate_hourly_costs(readings, tariff_model, base_price_year, energy_price,
                           offpeak_price, last_cost_sum=0.0, last_cost_start=None,
                           *, offpeak_start_hour=10, offpeak_end_hour=16,
                           grid_base_price_year=0.0, grid_energy_price=0.0, confirmed=False):
    """Calculate costs in Austrian civil time, including zero-energy confirmed hours."""
    if tariff_model == TARIFF_MODEL_NONE:
        return []
    base_price_year, energy_price, offpeak_price, grid_base_price_year, grid_energy_price = map(
        parse_tariff_price,
        (base_price_year, energy_price, offpeak_price, grid_base_price_year, grid_energy_price),
    )
    if base_price_year < 0 or grid_base_price_year < 0:
        raise ValueError("Annual base prices cannot be negative")
    if confirmed:
        hours = {r.start_datetime: r.kwh for r in readings}
    else:
        hours = delivered_hourly_readings(readings)
    costs = {}
    total_base_year = base_price_year + grid_base_price_year
    for hour, kwh in hours.items():
        if last_cost_start is not None and hour <= last_cost_start:
            continue
        local = hour.astimezone(ZoneInfo("Europe/Vienna"))
        price = energy_price
        if tariff_model == TARIFF_MODEL_DUAL_SUMMER_NOON and 4 <= local.month <= 9:
            if offpeak_start_hour <= local.hour < offpeak_end_hour:
                price = offpeak_price
        hours_in_year = (366 if calendar.isleap(local.year) else 365) * 24
        costs[hour] = kwh * (price + grid_energy_price) + total_base_year / hours_in_year
    statistics = _cumulative_statistics(costs, last_cost_sum, precision=4)
    if statistics and not math.isfinite(statistics[-1]["sum"]):
        raise ValueError("Hourly costs exceed the supported numeric range")
    return statistics
