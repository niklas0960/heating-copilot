"""Constants for Heating Copilot & Techem Manager."""

DOMAIN = "heating_copilot"
STORAGE_KEY = f"{DOMAIN}_ml_state"
STORAGE_VERSION = 2  # v2.4: adds annual_archives, archive-import state, auto-rollover flag

CONF_OUTDOOR_SENSOR = "outdoor_sensor"
CONF_UNIT_PRICE = "unit_price"
CONF_MONTHLY_FIXED_COST = "monthly_fixed_cost"
CONF_MONTHLY_PREPAYMENT = "monthly_prepayment"
CONF_KWH_PER_UNIT = "kwh_per_unit"
CONF_REMINDER_DAYS = "reminder_days"
CONF_NOTIFY_SERVICE = "notify_service"
CONF_ROOMS = "rooms"

CONF_ROOM_NAME = "name"
CONF_ROOM_CLIMATE = "climate_entity"
CONF_ROOM_POWERCALC = "powercalc_entity"
CONF_ROOM_WINDOW = "window_entity"
CONF_ROOM_WINDOWS = "window_entities"
CONF_ROOM_BASELINE = "baseline_reading"
CONF_ROOM_CURRENT = "current_reading"

DEFAULT_UNIT_PRICE = 0.165715
DEFAULT_MONTHLY_FIXED_COST = 13.50
DEFAULT_MONTHLY_PREPAYMENT = 85.0
DEFAULT_KWH_PER_UNIT = 2.2
DEFAULT_REMINDER_DAYS = 7
DEFAULT_NOTIFY_SERVICE = ""

# Techem hardware counter maximum (overflow detection)
MAX_TECHEM_COUNTER = 4400.0

# Auto-rollover thresholds (Silvester-Schutz)
AUTO_ROLLOVER_MIN_OLD = MAX_TECHEM_COUNTER - 100.0   # 4300
AUTO_ROLLOVER_MAX_NEW = 10.0                          # ~0

# VDI 2067 degree days per month (Jan..Dec, sum = 1000) from Techem bill
VDI_MONTHLY_WEIGHTS = (
    170.0, 150.0, 130.0, 80.0, 40.0, 13.04,
    13.48, 13.48, 30.0, 80.0, 120.0, 160.0,
)

TIME_BLOCKS = (
    ("Morgen (05-10)", 5, 10),
    ("Tag (10-17)", 10, 17),
    ("Abend (17-22)", 17, 22),
    ("Nacht (22-05)", 22, 5),
)

MONTH_NAMES = (
    "Januar", "Februar", "Maerz", "April", "Mai", "Juni",
    "Juli", "August", "September", "Oktober", "November", "Dezember",
)

MONTH_SHORT = (
    "Jan", "Feb", "Mar", "Apr", "Mai", "Jun",
    "Jul", "Aug", "Sep", "Okt", "Nov", "Dez",
)
