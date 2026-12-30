"""Constants for the Kumo Cloud integration."""

DOMAIN = "kumo_cloud"

# Configuration constants
CONF_SITE_ID = "site_id"

# API constants
API_BASE_URL = "https://app-prod.kumocloud.com"
API_VERSION = "v3"
API_APP_VERSION = "3.2.4"
SOCKET_URL = "https://socket-prod.kumocloud.com"

# Token refresh constants
TOKEN_REFRESH_INTERVAL = 1200  # 20 minutes in seconds
TOKEN_EXPIRY_MARGIN = 300  # 5 minutes margin in seconds

# Operation modes
OPERATION_MODE_OFF = "off"
OPERATION_MODE_COOL = "cool"
OPERATION_MODE_HEAT = "heat"
OPERATION_MODE_DRY = "dry"
OPERATION_MODE_VENT = "vent"
OPERATION_MODE_AUTO = "auto"
OPERATION_MODE_AUTO_COOL = "autoCool"
OPERATION_MODE_AUTO_HEAT = "autoHeat"

# Default scan interval in seconds
DEFAULT_SCAN_INTERVAL = 60

# The cloud can report connected=False for a unit that is working. Such a unit
# stays available while its device record changed within this many seconds,
# and after the disconnect (coordinator._reporting_age).
DEVICE_TELEMETRY_MAX_AGE = 5 * DEFAULT_SCAN_INTERVAL
# updatedAt is the cloud's clock: a record this far in the future still counts
# as current, so a small clock difference does not flip a unit unavailable.
DEVICE_TELEMETRY_CLOCK_SKEW = 5

# Cloud push (Socket.IO). The 60 s poll keeps running as the fallback.
PUSH_RECONNECT_MIN = 2  # seconds
# A connection that lasts PUSH_RECONNECT_MAX seconds resets the backoff.
PUSH_RECONNECT_MAX = 60  # seconds
PUSH_CONNECT_TIMEOUT = 10  # seconds
# Device fields the entities read. Other pushed fields are dropped, and a null
# value never replaces a polled one (pushes send humidity as null).
PUSH_DEVICE_FIELDS = (
    "roomTemp",
    "spCool",
    "spHeat",
    "spAuto",
    "operationMode",
    "power",
    "fanSpeed",
    "airDirection",
    "humidity",
    "connected",
    "updatedAt",
)

# Monotonically increasing log version — bump this when deploying a new build
# so log output identifies which code version is running
# 19: the PR #26 review fixes, unreleased and not yet tested on real units (CHANGELOG).
LOG_VERSION = 19
