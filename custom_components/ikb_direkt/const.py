"""Constants for the IKB Direkt Smart Meter integration."""

DOMAIN = "ikb_direkt"
MANUFACTURER = "Innsbrucker Kommunalbetriebe (IKB)"

# Configuration keys
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_METER_ID = "meter_id"
CONF_HISTORICAL_DAYS = "historical_days"

# Tariff & Cost configuration keys
CONF_TARIFF_MODEL = "tariff_model"
CONF_BASE_PRICE_YEAR = "base_price_year"
CONF_ENERGY_PRICE = "energy_price"
CONF_OFFPEAK_PRICE = "offpeak_price"
CONF_OFFPEAK_START_HOUR = "offpeak_start_hour"
CONF_OFFPEAK_END_HOUR = "offpeak_end_hour"
CONF_GRID_BASE_PRICE_YEAR = "grid_base_price_year"
CONF_GRID_ENERGY_PRICE = "grid_energy_price"
TARIFF_PRICE_KEYS = (
    CONF_BASE_PRICE_YEAR,
    CONF_ENERGY_PRICE,
    CONF_OFFPEAK_PRICE,
    CONF_GRID_BASE_PRICE_YEAR,
    CONF_GRID_ENERGY_PRICE,
)

TARIFF_MODEL_NONE = "none"
TARIFF_MODEL_FIXED = "fixed"
TARIFF_MODEL_DUAL_SUMMER_NOON = "dual_summer_noon"

# Defaults
DEFAULT_SCAN_INTERVAL = 6 * 60 * 60  # Seconds between automatic polls while data is pending
DEFAULT_HISTORICAL_DAYS = 35  # Rolling correction and initial import window

# Portal URLs
PORTAL_BASE_URL = "https://direkt.ikb.at"
PORTAL_LOGIN_URL = f"{PORTAL_BASE_URL}/index.php?page=login&action=login&ajax=y"
PORTAL_LOADPROFILE_PAGE_URL = f"{PORTAL_BASE_URL}/index.php?page=loadprofile"
PORTAL_LOADPROFILE_AJAX_URL = f"{PORTAL_BASE_URL}/index.php?page=loadprofile&ajax=y"
PORTAL_DATA_SERVICE_URL = f"{PORTAL_BASE_URL}/index.php"

# Resolutions supported by IKB Direkt portal
RESOLUTION_15MIN = "ResOpt1"
RESOLUTION_HOUR = "ResOpt2"
RESOLUTION_DAY = "ResOpt3"
RESOLUTION_WEEK = "ResOpt4"
RESOLUTION_MONTH = "ResOpt5"


def meter_key(counting_point: str, reading_type: str) -> str:
    """Identify a meter series independently of the portal account."""
    return f"{counting_point.lower()}_{reading_type.lower()}"
