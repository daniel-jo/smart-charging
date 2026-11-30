"""Constants for the Smart Charging custom integration."""

DOMAIN = "smart_charging"
NAME = "Smart Charging"
VERSION = "1.0.0"
PLATFORMS = ["sensor", "calendar", "select"]

# --- modes ------------------------------------------------------------------
MODE_OFF = "off"
MODE_PLAN = "plan"
MODE_LIVE = "live"
MODE_OPTIONS = [MODE_OFF, MODE_PLAN, MODE_LIVE]

MODE_LABELS = {
    MODE_OFF: "Av",
    MODE_PLAN: "Planläge (test)",
    MODE_LIVE: "Live",
}

# --- config keys ------------------------------------------------------------
CONF_MODE = "mode"  # persisted operating mode (off / plan / live)
CONF_SPOT_PRICES_ENTITY = "spot_prices_entity"
CONF_SOC_ENTITY = "soc_entity"
CONF_CAR_CHARGE_SWITCH = "car_charge_switch_entity"  # car's own on/off switch
CONF_CHARGER_MODE_SENSOR = "charger_mode_sensor_entity"  # home box: guard + write gate
CONF_CHARGER_ENERGY_SENSOR = "charger_energy_sensor_entity"
# --- usage (continuous usage / away-window) -------------------------------------
CONF_USAGE_ENABLED = "usage_enabled"
CONF_USAGE_DAYS = "usage_days"
CONF_USAGE_AWAY_START = "usage_away_start"
CONF_USAGE_AWAY_END = "usage_away_end"
USAGE_DAY_OPTIONS = ["weekdays", "all_days"]

DEFAULT_USAGE_ENABLED = False
DEFAULT_USAGE_DAYS = "weekdays"


CONF_MIN_SOC = "min_soc"
CONF_MAX_SOC = "max_soc"
CONF_BATTERY_CAPACITY_KWH = "battery_capacity_kwh"
CONF_DAILY_CONSUMPTION_PCT = "daily_consumption_pct"
CONF_AUTO_DAILY_CONSUMPTION = "auto_daily_consumption"
CONF_CHARGER_MAX_KW = "charger_max_kw"
CONF_WEEKLY_FULL_CHARGE = "weekly_full_charge"
CONF_MIN_DAYS_BETWEEN_FULL = "min_days_between_full"
CONF_MAX_DAYS_BETWEEN_FULL = "max_days_between_full"
CONF_LAST_FULL_CHARGE = "last_full_charge"  # persisted ISO timestamp
CONF_SOC_STALE_HOURS = "soc_stale_hours"  # max age (h) of a remembered SOC
CONF_ASSUMED_SOC = "assumed_soc"  # assumed level (%) when no SOC is known
CONF_CURRENCY = "currency"

# --- currency ---------------------------------------------------------------
# The price currency is a required user choice. Prices are never converted —
# they are assumed to already be in the configured currency.
CURRENCY_OPTIONS = ["EUR", "SEK", "NOK", "DKK", "GBP", "USD"]
DEFAULT_CURRENCY = "SEK"

# --- defaults ---------------------------------------------------------------
DEFAULT_MIN_SOC = 20.0
DEFAULT_MAX_SOC = 80.0
DEFAULT_BATTERY_CAPACITY_KWH = 77.0
DEFAULT_DAILY_CONSUMPTION_PCT = 15.0
# Learn the daily consumption from SOC drops; the configured value is the
# seed/fallback until enough days have been observed.
DEFAULT_AUTO_DAILY_CONSUMPTION = True
DEFAULT_CHARGER_MAX_KW = 11.0
DEFAULT_WEEKLY_FULL_CHARGE = False
DEFAULT_MIN_DAYS_BETWEEN_FULL = 5.0
DEFAULT_MAX_DAYS_BETWEEN_FULL = 0.0
DEFAULT_UPDATE_INTERVAL_MINUTES = 15
# Max age (hours) of a remembered SOC reading before the plan refuses again.
DEFAULT_SOC_STALE_HOURS = 12.0
# Assumed battery level (%) when no SOC reading (fresh or remembered) exists.
DEFAULT_ASSUMED_SOC = 50.0
# How often the live energy sensor is sampled while charging is active.
DEFAULT_STATS_SAMPLE_SECONDS = 60

# --- charger_mode sensor states ------------------------------------------------
# The home charger's ``sensor.*_charger_mode`` uses the native Zaptec values in
# lower case (Zaptec integration >= 0.8):
#   disconnected, connected_requesting, connected_charging,
#   connected_finished, unknown, ...
# In v2+ the box is no longer controlled; this sensor is read-only proof that
# a car is home and plugged into the home box. The mapping to a boolean lives
# in ``helper.connected_from_mode_state`` — cable in
# (``connected_requesting`` / ``connected_charging`` /
# ``connected_finished``) counts as connected; ``unknown`` / ``unavailable``
# keep the last known value instead of flipping to "not connected".
#
# The car's own charging state is no longer used — a car integration polls
# the maker's cloud minutes apart and gives stale/wrong data, so the guard
# and the write gate run on the always-online home charger box only.

# --- plug-in guard (Live) ----------------------------------------------------
# Grace (seconds) after a plug-in edge (disconnected -> plugged) during which
# an appearing charge is treated as the car's own auto-start rather than a
# manual user start. Wide enough to absorb a slow handshake and box polling
# latency.
DEFAULT_PLUG_IN_GRACE_SECONDS = 300.0
# Retry window (seconds) after a stop attempt: while the box still shows a
# charge and the deadline is alive, the guard keeps re-issuing the stop.
# Covers a rejected command and a cloud-lagged charge switch (a car
# integration may poll the maker's cloud minutes apart — e.g. Tesla Fleet
# every ~10 minutes — so the switch can still read "off" while the car is
# actually charging).
DEFAULT_STOP_RETRY_SECONDS = 600.0
# How often the box is re-checked while a stop is still needed (seconds):
# the 60 s retry beat catches a late auto-start and re-issues a stop that
# did not stick, instead of waiting for the next state-change event or the
# 15-minute periodic tick.
DEFAULT_STOP_RETRY_TICK_SECONDS = 60.0
