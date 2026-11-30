"""Coordinator for the Smart Charging integration.

Event-driven: listens to state changes on the configured input entities
(spot prices forecast, car switch, charger mode, mode select) plus a
periodic tick, throttles recomputes, and updates the plan. In
Live mode it calls the car's charge switch services when the desired next
action changes.

Only service written: switch.turn_on/off on the car's charge entity. The
integration NEVER writes available_current. It also registers its own
``smart_charging.reset_statistics`` service for the accumulated
statistics (Plan-mode simulation / Live-mode measurement).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Optional

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_START
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import event as ha_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import helper
from .const import (
    CONF_ASSUMED_SOC,
    CONF_AUTO_DAILY_CONSUMPTION,
    CONF_BATTERY_CAPACITY_KWH,
    CONF_CAR_CHARGE_SWITCH,
    CONF_CHARGER_ENERGY_SENSOR,
    CONF_CHARGER_MAX_KW,
    CONF_CHARGER_MODE_SENSOR,
    CONF_CURRENCY,
    CONF_DAILY_CONSUMPTION_PCT,
    CONF_LAST_FULL_CHARGE,
    CONF_MAX_SOC,
    CONF_MAX_DAYS_BETWEEN_FULL,
    CONF_MIN_DAYS_BETWEEN_FULL,
    CONF_MIN_SOC,
    CONF_MODE,
    CONF_SOC_ENTITY,
    CONF_SOC_STALE_HOURS,
    CONF_SPOT_PRICES_ENTITY,
    CONF_USAGE_AWAY_END,
    CONF_USAGE_AWAY_START,
    CONF_USAGE_DAYS,
    CONF_USAGE_ENABLED,
    CONF_WEEKLY_FULL_CHARGE,
    DEFAULT_ASSUMED_SOC,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_CHARGER_MAX_KW,
    DEFAULT_CURRENCY,
    DEFAULT_DAILY_CONSUMPTION_PCT,
    DEFAULT_AUTO_DAILY_CONSUMPTION,
    DEFAULT_MAX_SOC,
    DEFAULT_MAX_DAYS_BETWEEN_FULL,
    DEFAULT_MIN_DAYS_BETWEEN_FULL,
    DEFAULT_MIN_SOC,
    DEFAULT_PLUG_IN_GRACE_SECONDS,
    DEFAULT_STOP_RETRY_SECONDS,
    DEFAULT_STOP_RETRY_TICK_SECONDS,
    DEFAULT_SOC_STALE_HOURS,
    DEFAULT_STATS_SAMPLE_SECONDS,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DEFAULT_USAGE_DAYS,
    DEFAULT_USAGE_ENABLED,
    DEFAULT_WEEKLY_FULL_CHARGE,
    DOMAIN,
    MODE_LIVE,
    MODE_OFF,
    MODE_PLAN,
)

_LOGGER = logging.getLogger(__name__)

SERVICE_RESET_STATISTICS = "reset_statistics"
SERVICE_RESET_STATISTICS_SCHEMA = vol.Schema(
    {vol.Optional("mode", default="all"): vol.In(["all", MODE_PLAN, MODE_LIVE])}
)


def _to_bool(value: Any, default: bool) -> bool:
    """Tolerant boolean parsing (config values may arrive as strings)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "ja")
    return default


def _as_float(value: Any, default: float) -> float:
    """Tolerant float parsing (config values may arrive as strings)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def resolve_options(entry: ConfigEntry) -> dict:
    """Resolve effective options (entry data first, options override).

    Runtime-owned keys (``mode`` and ``last_full_charge``, persisted by the
    coordinator into ``entry.data``) are never honoured from the ``options``
    mapping: the options flow snapshots ``entry.data`` on every save, so an
    older ``options`` snapshot would otherwise shadow the fresher value with
    a stale one (e.g. a saved ``plan`` mode shadowing a live one).
    """
    options = {
        CONF_SPOT_PRICES_ENTITY: entry.data.get(CONF_SPOT_PRICES_ENTITY, ""),
        CONF_SOC_ENTITY: entry.data.get(CONF_SOC_ENTITY, ""),
        CONF_CAR_CHARGE_SWITCH: entry.data.get(CONF_CAR_CHARGE_SWITCH, ""),
        CONF_CHARGER_MODE_SENSOR: entry.data.get(CONF_CHARGER_MODE_SENSOR, ""),
        CONF_CHARGER_ENERGY_SENSOR: entry.data.get(CONF_CHARGER_ENERGY_SENSOR, ""),
        CONF_USAGE_ENABLED: entry.data.get(CONF_USAGE_ENABLED, DEFAULT_USAGE_ENABLED),
        CONF_USAGE_DAYS: entry.data.get(CONF_USAGE_DAYS, DEFAULT_USAGE_DAYS),
        CONF_USAGE_AWAY_START: entry.data.get(CONF_USAGE_AWAY_START, ""),
        CONF_USAGE_AWAY_END: entry.data.get(CONF_USAGE_AWAY_END, ""),
        CONF_MIN_SOC: entry.data.get(CONF_MIN_SOC, DEFAULT_MIN_SOC),
        CONF_MAX_SOC: entry.data.get(CONF_MAX_SOC, DEFAULT_MAX_SOC),
        CONF_BATTERY_CAPACITY_KWH: entry.data.get(
            CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH
        ),
        CONF_DAILY_CONSUMPTION_PCT: entry.data.get(
            CONF_DAILY_CONSUMPTION_PCT, DEFAULT_DAILY_CONSUMPTION_PCT
        ),
        CONF_AUTO_DAILY_CONSUMPTION: entry.data.get(
            CONF_AUTO_DAILY_CONSUMPTION, DEFAULT_AUTO_DAILY_CONSUMPTION
        ),
        CONF_CHARGER_MAX_KW: entry.data.get(CONF_CHARGER_MAX_KW, DEFAULT_CHARGER_MAX_KW),
        CONF_WEEKLY_FULL_CHARGE: entry.data.get(
            CONF_WEEKLY_FULL_CHARGE, DEFAULT_WEEKLY_FULL_CHARGE
        ),
        CONF_MIN_DAYS_BETWEEN_FULL: entry.data.get(
            CONF_MIN_DAYS_BETWEEN_FULL, DEFAULT_MIN_DAYS_BETWEEN_FULL
        ),
        CONF_MAX_DAYS_BETWEEN_FULL: entry.data.get(
            CONF_MAX_DAYS_BETWEEN_FULL, DEFAULT_MAX_DAYS_BETWEEN_FULL
        ),
        CONF_CURRENCY: entry.data.get(CONF_CURRENCY, DEFAULT_CURRENCY),
    }
    options.update(entry.options)
    # Runtime-owned keys live in ``entry.data`` only (see docstring).
    options.pop(CONF_MODE, None)
    options.pop(CONF_LAST_FULL_CHARGE, None)
    return options


class SmartChargingCoordinator(DataUpdateCoordinator):
    """Recompute the charging plan and (in Live mode) act on it."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._entry = entry
        # NB: this must NOT be called `_listeners` — DataUpdateCoordinator
        # already uses that name as a dict for CoordinatorEntity subscriptions.
        self._listener_unsubs: list[CALLBACK_TYPE] = []
        # Home Assistant start listener — tracked separately (not in
        # _listener_unsubs) so it can unsubscribe itself exactly once, which
        # makes reload/unload idempotent after HOMEASSISTANT_START has fired.
        self._hass_start_unsub: Optional[CALLBACK_TYPE] = None
        self._last_action_signature: Optional[str] = None
        self._last_summary: Optional[str] = None
        # --- Live plug-in guard -------------------------------------------
        # The car auto-starts on plug-in; without this the auto-start outside
        # the planned window is never stopped (the plan says "resume" before
        # the first session). ``_guard`` tracks plug-in edges, the
        # post-plug-in grace window and the manual override (user runs the
        # show until stop/unplug).
        self._guard = helper.ConnectionGuard()
        # True once this episode has seen a guard stop command (or a
        # command attempt): the first attempt is sent unconditionally, but
        # later retries are gated on the car's charge switch ("on" → stop
        # again, anything else → hold). Cleared on unplug / charge end /
        # manual-override hand-back (next to the guard state) so every
        # episode starts fresh.
        self._guard_stop_sent = False
        # Short-interval re-check of the box while a stop is still needed
        # (a pending guard retry or a freshly seen plug-in): the 60 s retry
        # beat catches a late auto-start and re-issues a stop that did not
        # stick, instead of waiting for the next state-change event or the
        # 15-minute periodic tick. Cancelled as soon as the stop sticks (or
        # its deadline passes) and on unload.
        self._guard_retry_timer: Optional[CALLBACK_TYPE] = None
        # Latched "warned about the sensor gap" flag: a transient
        # ``unknown``/``unavailable`` box read keeps the guard's last
        # known state (so a later plug-in edge is still detected), but the
        # warning is logged only once per gap, not on every recompute.
        self._guard_gap_warned: bool = False
        # Last known connection status (``True`` when nothing is known yet):
        # a transient ``unknown``/``unavailable`` read on the home
        # charger's mode sensor keeps this
        # instead of flipping to "not connected".
        self._last_connected: bool = True
        self._mode: str = str(entry.data.get(CONF_MODE, MODE_PLAN))
        _LOGGER.info(
            "Smart charging initialised in mode %s (entry %s)",
            self._mode,
            entry.entry_id,
        )
        self._boundary_timer: Optional[CALLBACK_TYPE] = None
        self._last_full_charge: Optional[datetime] = self._parse_ts(
            entry.data.get(CONF_LAST_FULL_CHARGE)
        )
        # Last valid SOC reading (+ timestamp): keeps the plan intact while the
        # car (and its SOC sensor) is away, until soc_stale_hours expires.
        self._last_soc: Optional[float] = None
        self._last_soc_at: Optional[datetime] = None
        # Learns the daily consumption (SOC %/day) from observed SOC drops.
        self._consume_learner = helper.ConsumptionLearner()
        # --- Charging statistics (simulated in Plan mode, measured in Live) ---
        # Persisted via the HA storage helper so the totals survive restarts.
        self._stats_store: Optional[Store] = Store(
            hass, 1, f"{DOMAIN}.stats.{entry.entry_id}"
        )
        self._stats_loaded = False
        self._stats: dict[str, helper.ChargingStats] = {
            MODE_PLAN: helper.ChargingStats(),
            MODE_LIVE: helper.ChargingStats(),
        }
        # Fully-accrued planned hour keys + currently-partial hour bookkeeping
        # (prevent double counting across recomputes and restarts).
        self._stats_accrued_hours: set[str] = set()
        self._stats_partial: dict[str, dict] = {}
        self._stats_active_modes: set[str] = set()
        # Live window sampling state (energy sensor / SOC fallback).
        self._live_window = False
        self._live_prev: Optional[float] = None
        self._live_prev_at: Optional[datetime] = None
        self._live_sample_job: Optional[CALLBACK_TYPE] = None
        self._service_unsub: Optional[CALLBACK_TYPE] = None
        # Last forecast, needed by the off-recompute live sampling loop.
        self._last_price_hours: list[helper.PriceHour] = []
        self._last_day_prices: list[helper.DayPrice] = []
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=DEFAULT_UPDATE_INTERVAL_MINUTES),
        )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------
    @property
    def options(self) -> dict:
        return resolve_options(self._entry)

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def manual_override(self) -> bool:
        """True while the user runs the show (Live manual charge outside the
        plan). Control returns to the plan when charging stops or the cable
        is unplugged. Exposed on the plan sensor as ``manual_override``."""
        return self._guard.manual_override

    @property
    def entry(self) -> ConfigEntry:
        """The config entry this coordinator is bound to."""
        return self._entry

    @property
    def now(self) -> datetime:
        return dt_util.utcnow()

    @property
    def plan(self) -> Optional[helper.Plan]:
        return self.data if isinstance(self.data, helper.Plan) else None

    @property
    def stats(self) -> dict[str, helper.ChargingStats]:
        """The accumulated statistics ledgers (``plan`` and ``live``)."""
        return self._stats

    def stats_source(self, mode: str) -> str:
        """Where the statistics for a mode are measured from."""
        if mode == MODE_PLAN:
            return "simulation"
        opts = self.options
        if opts.get(CONF_CHARGER_ENERGY_SENSOR, ""):
            return "energy_sensor"
        if opts.get(CONF_SOC_ENTITY, ""):
            return "soc"
        return "none"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        """Subscribe to entity changes and the periodic tick."""
        for entity_id in self._entity_ids():
            if entity_id:
                self._listener_unsubs.append(
                    ha_event.async_track_state_change_event(
                        self.hass,
                        [entity_id],
                        self._on_entity_change,
                    )
                )
        self._hass_start_unsub = self.hass.bus.async_listen(
            EVENT_HOMEASSISTANT_START, self._async_first_refresh
        )
        # Note: older HA core used async_set_update_interval() here, but that
        # method no longer exists — update_interval is a settable property.
        self.update_interval = timedelta(minutes=self._update_interval_minutes())
        # Statistics reset via a service (developer tools / automation).
        self._service_unsub = self.hass.services.async_register(
            DOMAIN,
            SERVICE_RESET_STATISTICS,
            self._async_reset_statistics,
            schema=SERVICE_RESET_STATISTICS_SCHEMA,
        )

    def async_unload(self) -> None:
        """Remove listeners."""
        # The start listener may already have removed itself (event fired) —
        # the None guard makes this safe to call at any point after setup.
        if self._hass_start_unsub is not None:
            self._hass_start_unsub()
            self._hass_start_unsub = None
        if self._guard_retry_timer is not None:
            self._guard_retry_timer()
            self._guard_retry_timer = None
        if self._boundary_timer is not None:
            self._boundary_timer()
            self._boundary_timer = None
        self._close_live_window()
        if self._service_unsub is not None:
            self._service_unsub()
            self._service_unsub = None
        for listener in self._listener_unsubs:
            listener()
        self._listener_unsubs = []
        # Flush any pending delayed stats save.
        if self._stats_store is not None and self._stats_loaded:
            self.hass.async_create_task(
                self._stats_store.async_save(self._stats_snapshot())
            )

    async def _async_first_refresh(self, _event: Any) -> None:
        """Recompute once HA has fully started (HOMEASSISTANT_START).

        An async coroutine so the refresh is awaited directly on the event
        loop — HA may otherwise invoke a sync listener off-loop and
        ``hass.async_create_task`` there is thread-unsafe (a hard error in
        newer HA).

        Unsubscribes itself first so a later config-entry reload (which runs
        while HA is already started) never tries to remove this listener twice.
        """
        if self._hass_start_unsub is not None:
            self._hass_start_unsub()
            self._hass_start_unsub = None
        await self.async_request_refresh()

    async def _on_entity_change(self, _event: Any) -> None:
        """Recompute when one of the watched entities changes."""
        await self.async_request_refresh()

    def _schedule_boundary_timer(self, plan: helper.Plan) -> None:
        """Wake at the next plan/action boundary so resume/stop land on time.

        Apart from the away-window transition this now includes the planned
        session starts/ends: a ``resume`` annotated with a future ``at`` must
        not be executed early, so the recompute has to land exactly when the
        window opens (and closes).
        """
        if self._boundary_timer is not None:
            self._boundary_timer()
            self._boundary_timer = None
        instants = []
        if plan.usage_next is not None:
            instants.append(plan.usage_next)
        instants.extend(helper.session_boundaries(plan))
        future_instants = [
            dt_util.as_utc(t)
            for t in instants
            if t is not None and t > self.now
        ]
        if not future_instants:
            return
        when = min(future_instants)
        self._boundary_timer = ha_event.async_track_point_in_utc_time(
            self.hass, self._on_boundary, when
        )

    async def _on_boundary(self, _point_in_time: Any) -> None:
        """A plan/action boundary passed — recompute so the plan flips state."""
        self._boundary_timer = None
        await self.async_request_refresh()

    async def async_shutdown(self) -> None:
        self.async_unload()
        await super().async_shutdown()
# ------------------------------------------------------------------
    # Recompute
    # ------------------------------------------------------------------
    async def _async_update_data(self) -> helper.Plan:
        opts = self.options
        # Load persisted state (statistics + last SOC) before it is read below.
        await self._ensure_stats_loaded()

        price_hours = self._price_hours(opts.get(CONF_SPOT_PRICES_ENTITY, ""))
        day_prices = self._day_prices(opts.get(CONF_SPOT_PRICES_ENTITY, ""))
        connected = self._is_connected(opts)
        usage_tz = dt_util.get_time_zone(self.hass.config.time_zone)
        if usage_tz is None:
            usage_tz = dt_util.UTC
        soc_fresh = self._soc(opts.get(CONF_SOC_ENTITY, ""))
        if soc_fresh is not None:
            self._consume_learner = helper.observe_consumption(
                self._consume_learner, soc_fresh, self.now, usage_tz
            )
            self._last_soc = soc_fresh
            self._last_soc_at = self.now
            self._save_stats()
            soc_now: Optional[float] = soc_fresh
            soc_source = "sensor"
        else:
            # No fresh reading (car away / sensor offline): fall back to the
            # last known SOC, projected through the away-window, so the plan
            # survives the daily commute.
            soc_now, soc_source = self._remembered_soc(opts, usage_tz)
            if soc_now is None:
                # No SOC was ever seen (or it expired): assume a level so a
                # plan is produced immediately instead of "Ingen SOC-data".
                # A real reading always wins as soon as it appears.
                soc_now, soc_source = self._assumed_soc(opts)
        currency = str(opts.get(CONF_CURRENCY, DEFAULT_CURRENCY))

        effective_daily, daily_source = self._effective_daily_consumption(opts)

        plan = helper.compute_plan(
            price_hours=price_hours,
            day_prices=day_prices,
            connected=connected,
            mode=self._mode,
            soc_now=soc_now,
            soc_source=soc_source,
            min_soc=float(opts.get(CONF_MIN_SOC, DEFAULT_MIN_SOC)),
            max_soc=float(opts.get(CONF_MAX_SOC, DEFAULT_MAX_SOC)),
            daily_consumption_pct=effective_daily,
            charger_max_kw=float(opts.get(CONF_CHARGER_MAX_KW, DEFAULT_CHARGER_MAX_KW)),
            battery_capacity_kwh=float(
                opts.get(CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH)
            ),
            weekly_full_charge=_to_bool(
                opts.get(CONF_WEEKLY_FULL_CHARGE, DEFAULT_WEEKLY_FULL_CHARGE),
                DEFAULT_WEEKLY_FULL_CHARGE,
            ),
            last_full_charge=self._last_full_charge,
            min_days_between_full=float(
                opts.get(CONF_MIN_DAYS_BETWEEN_FULL, DEFAULT_MIN_DAYS_BETWEEN_FULL)
            ),
            max_days_between_full=float(
                opts.get(CONF_MAX_DAYS_BETWEEN_FULL, DEFAULT_MAX_DAYS_BETWEEN_FULL)
            ),
            usage_enabled=_to_bool(
                opts.get(CONF_USAGE_ENABLED, DEFAULT_USAGE_ENABLED),
                DEFAULT_USAGE_ENABLED,
            ),
            usage_days=str(opts.get(CONF_USAGE_DAYS, DEFAULT_USAGE_DAYS)),
            usage_away_start=str(opts.get(CONF_USAGE_AWAY_START, "")),
            usage_away_end=str(opts.get(CONF_USAGE_AWAY_END, "")),
            usage_timezone=usage_tz,
            daily_drain_uniform=_to_bool(
                opts.get(CONF_AUTO_DAILY_CONSUMPTION, DEFAULT_AUTO_DAILY_CONSUMPTION),
                DEFAULT_AUTO_DAILY_CONSUMPTION,
            ),
            daily_consumption_source=daily_source,
            learned_daily_consumption_pct=helper.learned_daily_consumption(
                self._consume_learner
            ),
            consumption_observed_days=len(self._consume_learner.days),
            now=self.now,
            currency=currency,
            summary_timezone=usage_tz,
        )

        # The car reports ~100 %: the week's boost has (or just) finished.
        # Remember it so the cooldown survives restarts. Fresh readings only —
        # a remembered SOC must not re-trigger this on every recompute.
        if soc_fresh is not None and soc_fresh >= 99.5:
            if self._last_full_charge is None or self.now - self._last_full_charge > (
                timedelta(minutes=1)
            ):
                self._persist_last_full_charge(self.now)
                plan.last_full_charge = self._last_full_charge

        if plan.summary != self._last_summary:
            self._logbook(plan)
            self._last_summary = plan.summary

        # Plug-in guard (Live only): stop a plug-in auto-start outside the
        # planned window once, and let a later manual start through. Runs
        # before the regular dispatch so the guard-stop is not mixed up with
        # the plan's own next-action handling.
        #
        # Writes are best-effort: a rejected/failed switch command must never
        # fail the whole coordinator refresh — that sets last_update_success
        # to False and blanks every entity at once (Plan, Decision, Mode,
        # calendar, stats) until the next successful refresh. The individual
        # write paths already swallow HomeAssistantError; this is the last
        # line of defence.
        try:
            await self._enforce_plug_in_guard(plan)
            await self._maybe_act(plan, opts)
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Charge-switch action failed; plan kept (mode=%s, entry=%s)",
                self._mode,
                self._entry.entry_id,
            )
        self._schedule_boundary_timer(plan)

        # Remember the forecast for the off-recompute live sampling loop, then
        # accrue statistics for the active mode.
        self._last_price_hours = price_hours
        self._last_day_prices = day_prices
        await self._ensure_stats_loaded()
        self._update_statistics(plan, connected)
        return plan

    async def async_set_mode(self, mode: str) -> None:
        """Set the operating mode and trigger a recompute."""
        if mode not in (MODE_OFF, MODE_PLAN, MODE_LIVE):
            _LOGGER.warning("Unknown mode %r ignored", mode)
            return
        if mode != self._mode:
            _LOGGER.info(
                "Smart charging mode: %s -> %s (entry %s)",
                self._mode,
                mode,
                self._entry.entry_id,
            )
            # Mode switch ends the current plan-mode test run / live window so
            # the next engagement counts as a new "session".
            self._stats_active_modes.clear()
            self._close_live_window()
            # Stale intent dies: a manual override from another mode must
            # never leak in, and an unknown guard state keeps hands off.
            self._guard = helper.connection_guard_reset_on_mode()
            self._guard_stop_sent = False
            if self._guard_retry_timer is not None:
                self._guard_retry_timer()
                self._guard_retry_timer = None
            # A mode switch starts a fresh guard episode: re-arm the
            # once-per-gap warning so Live warns again if needed.
            self._guard_gap_warned = False
        self._mode = mode
        self._persist_mode(mode)
        await self.async_request_refresh()

    def _entity_ids(self) -> list[str]:
        """All watched entity IDs from the config.

        The charging energy sensor is deliberately NOT watched — it updates far
        too often and would spam recomputes. It is sampled by a dedicated loop
        while live charging is active instead.
        """
        opts = self.options
        return [
            opts.get(CONF_SPOT_PRICES_ENTITY, ""),
            opts.get(CONF_SOC_ENTITY, ""),
            opts.get(CONF_CAR_CHARGE_SWITCH, ""),
            opts.get(CONF_CHARGER_MODE_SENSOR, ""),
        ]

    def _update_interval_minutes(self) -> int:
        return DEFAULT_UPDATE_INTERVAL_MINUTES

    # ------------------------------------------------------------------
    # Charging statistics (simulated in Plan mode, measured in Live mode)
    # ------------------------------------------------------------------
    async def _ensure_stats_loaded(self) -> None:
        """Load the persisted statistics ledgers exactly once.

        Also restores the last valid SOC reading (timestamped) so the plan
        survives a restart while the car — and its SOC sensor — is away.
        """
        if self._stats_loaded or self._stats_store is None:
            return
        self._stats_loaded = True
        data = await self._stats_store.async_load()
        if not isinstance(data, dict):
            return
        self._stats[MODE_PLAN] = helper.stats_from_dict(data.get(MODE_PLAN))
        self._stats[MODE_LIVE] = helper.stats_from_dict(data.get(MODE_LIVE))
        self._stats_accrued_hours = set(data.get("accrued_hours") or [])
        partial = data.get("partial_hours")
        self._stats_partial = partial if isinstance(partial, dict) else {}
        last_soc = data.get("last_soc")
        if isinstance(last_soc, (int, float)) and 0 <= last_soc <= 100:
            self._last_soc = float(last_soc)
            self._last_soc_at = self._parse_ts(data.get("last_soc_at"))
        self._consume_learner = helper.consumption_learner_from_dict(
            data.get("consumption_learner")
        )

    def _stats_snapshot(self) -> dict:
        """Serialise the statistics state for the HA storage helper.

        Carries the last valid SOC reading (timestamped) along with the
        ledgers — the away-projection needs it across restarts.
        """
        return {
            MODE_PLAN: helper.stats_to_dict(self._stats[MODE_PLAN]),
            MODE_LIVE: helper.stats_to_dict(self._stats[MODE_LIVE]),
            "accrued_hours": sorted(self._stats_accrued_hours),
            "partial_hours": self._stats_partial,
            "last_soc": self._last_soc,
            "last_soc_at": (
                dt_util.as_utc(self._last_soc_at).isoformat()
                if self._last_soc_at is not None
                else None
            ),
            "consumption_learner": helper.consumption_learner_to_dict(
                self._consume_learner
            ),
        }

    def _save_stats(self) -> None:
        """Queue a debounced write of the statistics state."""
        if self._stats_store is not None:
            self._stats_store.async_delay_save(self._stats_snapshot, 5)

    def _update_statistics(self, plan: helper.Plan, connected: bool) -> None:
        """Accrue statistics for the active mode (and stop a stray live window)."""
        now = self.now
        if self._mode == MODE_PLAN:
            self._accrue_plan(plan, now)
            self._close_live_window()
        elif self._mode == MODE_LIVE:
            active = connected and self._charging_active(plan)
            if active and not self._live_window:
                self._begin_live_window(plan)
            elif active:
                self._sample_live(plan, now)
            elif self._live_window:
                self._sample_live(plan, now)
                self._close_live_window()
        else:  # MODE_OFF
            self._close_live_window()

    # ------------------------------------------------------------------
    # Plan-mode simulation
    # ------------------------------------------------------------------
    def _accrue_plan(self, plan: helper.Plan, now: datetime) -> None:
        """Simulated accrual: count planned hours as they pass (Plan mode).

        The hour-across-time logic lives in ``helper.accrue_plan_hours``
        (pure, unit-tested); this wrapper tracks the mode's session counter and
        persists the result.
        """
        if plan is None or not plan.sessions:
            return
        before_kwh = self._stats[MODE_PLAN].kwh
        fallback_ref = self._mean_price(self._last_price_hours)
        local_tz = dt_util.get_time_zone(self.hass.config.time_zone)
        stats = helper.accrue_plan_hours(
            self._stats[MODE_PLAN],
            plan.sessions,
            now,
            self._last_day_prices,
            fallback_ref,
            self._stats_accrued_hours,
            self._stats_partial,
            local_tz,
        )
        if stats.kwh > before_kwh:
            if MODE_PLAN not in self._stats_active_modes:
                stats = helper.start_stat_session(stats)
                self._stats_active_modes.add(MODE_PLAN)
            self._stats[MODE_PLAN] = stats
            self._save_stats()

    # ------------------------------------------------------------------
    # Live-mode measurement
    # ------------------------------------------------------------------
    def _charging_active(self, plan: helper.Plan) -> bool:
        """True while a planned session covers the current moment (Live mode)."""
        if plan is None or not plan.sessions:
            return False
        now = self.now
        return any(sess.start <= now < sess.end for sess in plan.sessions)

    def _begin_live_window(self, plan: helper.Plan) -> None:
        """Mark the start of a measured charging window (Live mode)."""
        now = self.now
        self._live_window = True
        if self._live_prev is not None and self._live_prev_at is not None:
            # Keep a recently primed baseline (e.g. from the resume moment) so
            # the energy consumed between resume and this first active sample is
            # not lost. Only an absurdly old reading is discarded.
            if now - self._live_prev_at > timedelta(hours=12):
                self._live_prev = None
                self._live_prev_at = None
        else:
            self._live_prev = None
            self._live_prev_at = None
        self._stats[MODE_LIVE] = helper.start_stat_session(self._stats[MODE_LIVE])
        self._sample_live(plan, now)  # baseline read (or first delta after resume)
        self._schedule_live_sample()
        self._save_stats()

    def _prime_live_energy(self) -> None:
        """Sample the live energy source without accruing (resume/stop baseline)."""
        opts = self.options
        value: Optional[float] = None
        energy_entity = opts.get(CONF_CHARGER_ENERGY_SENSOR, "")
        soc_entity = opts.get(CONF_SOC_ENTITY, "")
        if energy_entity:
            value, _is_power = self._energy_entity_value(energy_entity)
        elif soc_entity:
            capacity = _as_float(
                opts.get(CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH),
                DEFAULT_BATTERY_CAPACITY_KWH,
            )
            soc = self._soc(soc_entity)
            if soc is not None:
                value = soc * capacity / 100.0  # SOC % -> battery kWh
        if value is not None or self._live_prev is None:
            self._live_prev = value
        self._live_prev_at = self.now

    def _sample_live(self, plan: helper.Plan, now: datetime) -> None:
        """Read the energy source and accrue energy measured since the last read.

        The price used for the measured kWh is the forecast price of the clock
        hour the energy was measured in (fallback: the active session's average
        price). The savings reference is the day average of that date.
        """
        stats = self._stats[MODE_LIVE]
        opts = self.options
        value: Optional[float] = None
        is_power = False

        energy_entity = opts.get(CONF_CHARGER_ENERGY_SENSOR, "")
        soc_entity = opts.get(CONF_SOC_ENTITY, "")
        if energy_entity:
            value, is_power = self._energy_entity_value(energy_entity)
        elif soc_entity:
            capacity = _as_float(
                opts.get(CONF_BATTERY_CAPACITY_KWH, DEFAULT_BATTERY_CAPACITY_KWH),
                DEFAULT_BATTERY_CAPACITY_KWH,
            )
            soc = self._soc(soc_entity)
            if soc is not None:
                value = soc * capacity / 100.0  # SOC % -> battery kWh

        delta_kwh = 0.0
        if value is not None:
            if self._live_prev is None:
                delta_kwh = 0.0
            elif is_power:
                dt_h = (
                    (now - self._live_prev_at).total_seconds() / 3600.0
                    if self._live_prev_at is not None
                    else 0.0
                )
                if dt_h > 0:
                    delta_kwh = max(0.0, value * dt_h)
            elif value >= self._live_prev:
                delta_kwh = value - self._live_prev
            self._live_prev = value
        self._live_prev_at = now

        if delta_kwh > 1e-9:
            price = helper.price_at(self._last_price_hours, now)
            if price is None:
                price = self._session_avg_price(plan, now)
            fallback_ref = self._mean_price(self._last_price_hours)
            local_tz = dt_util.get_time_zone(self.hass.config.time_zone)
            ref = helper.reference_price_kwh(
                self._last_day_prices, now, fallback_ref, local_tz
            )
            self._stats[MODE_LIVE] = helper.accrue_charging(
                stats, delta_kwh, price or 0.0, ref or 0.0, at=now
            )
            self._save_stats()

    def _energy_entity_value(self, entity_id: str) -> tuple[Optional[float], bool]:
        """Read a charging energy (kWh) or power (kW / W) sensor.

        Returns ``(value, is_power)`` — ``value`` is in kWh for cumulative
        energy sensors and in kW for power sensors (``W`` is converted).
        """
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (None, "unknown", "unavailable"):
            return None, False
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None, False
        unit = str(state.attributes.get("unit_of_measurement") or "").lower()
        is_power = unit in ("w", "kw")
        if is_power and unit == "w":
            value /= 1000.0
        return value, is_power

    @staticmethod
    def _session_avg_price(plan: helper.Plan, now: datetime) -> Optional[float]:
        """Fallback price: the average of the planned session covering ``now``."""
        if plan is not None:
            for sess in plan.sessions:
                if sess.start <= now < sess.end:
                    return sess.avg_price_kwh
        return None

    def _schedule_live_sample(self) -> None:
        """Wake periodically while a live charging window is active."""
        if self._live_sample_job is not None:
            return
        self._live_sample_job = ha_event.async_track_point_in_utc_time(
            self.hass,
            self._live_sample_tick,
            self.now + timedelta(seconds=DEFAULT_STATS_SAMPLE_SECONDS),
        )

    async def _live_sample_tick(self, _point_in_time: Any) -> None:
        """Periodic energy read while live charging is active."""
        self._live_sample_job = None
        if self._mode != MODE_LIVE or not self._live_window:
            return
        await self._ensure_stats_loaded()
        plan = self.plan
        if plan is None:
            self._close_live_window()
            return
        self._sample_live(plan, self.now)
        if self._live_window:
            self._schedule_live_sample()

    def _close_live_window(self) -> None:
        """Stop a measured live charging window (timer + sampling state)."""
        self._live_window = False
        if self._live_sample_job is not None:
            self._live_sample_job()
            self._live_sample_job = None
        self._live_prev = None
        self._live_prev_at = None

    async def _async_reset_statistics(self, call: Any) -> None:
        """Reset statistics for one mode (``plan`` / ``live`` / ``all``)."""
        mode = call.data.get("mode", "all")
        if mode in (MODE_PLAN, MODE_LIVE):
            self._stats[mode] = helper.ChargingStats()
            if mode == MODE_PLAN:
                # Keep consumed hour keys so a reset does not re-accrue history.
                self._stats_partial = {}
        else:
            self._stats[MODE_PLAN] = helper.ChargingStats()
            self._stats[MODE_LIVE] = helper.ChargingStats()
            self._stats_accrued_hours = set()
            self._stats_partial = {}
        self._save_stats()
        self.async_update_listeners()

    @staticmethod
    def _mean_price(price_hours: list[helper.PriceHour]) -> Optional[float]:
        """Mean forecast price (savings-reference fallback)."""
        if not price_hours:
            return None
        return sum(h.price_kwh for h in price_hours) / len(price_hours)
    # ------------------------------------------------------------------
    def _price_hours(self, entity_id: str) -> list[helper.PriceHour]:
        """Extract hourly prices from the spot-price forecast sensor.

        The sensor's ``hours`` attribute uses the compact format
        ``{"s": <unix epoch seconds|ms>, "p": <price per kWh>}``.
        """
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (None, "unknown", "unavailable"):
            return []
        hours = state.attributes.get("hours") or []
        parsed = helper.parse_price_hours(hours)
        if hours and not parsed:
            _LOGGER.warning(
                "No hourly prices parsed from %s — expected compact entries "
                "{'s': <unix epoch>, 'p': <price>} under the 'hours' attribute",
                entity_id,
            )
        return parsed

    def _charger_mode_state(self, entity_id: str) -> Optional[str]:
        """Raw charger-mode sensor value (lower-cased) or ``None``.

        ``None`` covers "not configured", missing state, ``unknown`` and
        ``unavailable`` — all cases where the guard has nothing to stand on
        and must keep its hands off the charger.
        """
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state is None:
            return None
        value = str(state.state).strip().lower()
        if value in ("", "unknown", "unavailable"):
            return None
        return value

    def _is_connected(self, opts: dict) -> bool:
        """Home-and-connected: safe to control this car at all?

        The home charger box is the sole gate: a car on the home box counts
        as "home"; a box that reports anything but ``disconnected`` means a
        car is plugged in. The car's own sensors are never used — they poll
        the maker's cloud minutes apart and give stale/wrong data.

        - No home box sensor: assume connected (unchanged behaviour — the
          same optimism the planner has always relied on).
        - Home box sensor configured: ``unknown`` / ``unavailable`` / empty
          (a transient read gap) keeps the last known value.
        - Anything else (``disconnected``, errors, ...) is not connected —
          nothing may be written.
        """
        home_entity = opts.get(CONF_CHARGER_MODE_SENSOR, "")
        if not home_entity:
            return True
        if self.hass.states.get(home_entity) is None:
            return True
        home_mapping = helper.connected_from_mode_state(
            self._charger_mode_state(home_entity)
        )
        if home_mapping is None:
            return self._last_connected
        self._last_connected = home_mapping
        return home_mapping

    def _day_prices(self, entity_id: str) -> list[helper.DayPrice]:
        """Best-effort per-day price summaries from the ``days`` attribute."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (None, "unknown", "unavailable"):
            return []
        return helper.parse_days(state.attributes.get("days") or [])

    def _soc(self, entity_id: str) -> Optional[float]:
        """Read the battery SOC in percent (0-100) from the car sensor."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (None, "unknown", "unavailable"):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        if value < 0 or value > 100:
            return None
        return value

    def _effective_daily_consumption(self, opts: dict) -> tuple[float, str]:
        """Daily consumption actually used by the plan: learned or configured.

        With ``auto_daily_consumption`` on and enough observed days, the
        learned value wins; otherwise the configured value acts as the
        seed/fallback. Returns ``(pct, source)`` where source is
        ``"learned"`` or ``"configured"``.
        """
        auto = _to_bool(
            opts.get(CONF_AUTO_DAILY_CONSUMPTION, DEFAULT_AUTO_DAILY_CONSUMPTION),
            DEFAULT_AUTO_DAILY_CONSUMPTION,
        )
        configured = _as_float(
            opts.get(CONF_DAILY_CONSUMPTION_PCT, DEFAULT_DAILY_CONSUMPTION_PCT),
            DEFAULT_DAILY_CONSUMPTION_PCT,
        )
        learned = helper.learned_daily_consumption(self._consume_learner)
        if auto and learned is not None:
            return learned, "learned"
        return configured, "configured"

    def _remembered_soc(
        self, opts: dict, usage_tz: Any
    ) -> tuple[Optional[float], str]:
        """Last known SOC, projected forward — or ``(None, "none")``.

        Used when the sensor has no fresh reading (the car is away): returns
        the last valid reading if it is younger than ``soc_stale_hours``,
        projected through the away-window (same drain model as the plan).
        The source is ``"remembered"`` when nothing was drained, else
        ``"projected"``.
        """
        if self._last_soc is None or self._last_soc_at is None:
            return None, "none"
        age_h = (self.now - self._last_soc_at).total_seconds() / 3600.0
        if age_h < 0:
            return None, "none"
        stale_h = _as_float(
            opts.get(CONF_SOC_STALE_HOURS, DEFAULT_SOC_STALE_HOURS),
            DEFAULT_SOC_STALE_HOURS,
        )
        if stale_h <= 0 or age_h > stale_h:
            return None, "none"
        projected = helper.project_soc(
            self._last_soc,
            self._last_soc_at,
            self.now,
            usage_enabled=_to_bool(
                opts.get(CONF_USAGE_ENABLED, DEFAULT_USAGE_ENABLED),
                DEFAULT_USAGE_ENABLED,
            ),
            usage_days=str(opts.get(CONF_USAGE_DAYS, DEFAULT_USAGE_DAYS)),
            usage_away_start=str(opts.get(CONF_USAGE_AWAY_START, "")),
            usage_away_end=str(opts.get(CONF_USAGE_AWAY_END, "")),
            daily_consumption_pct=self._effective_daily_consumption(opts)[0],
            usage_timezone=usage_tz,
        )
        source = "remembered" if projected >= self._last_soc - 1e-9 else "projected"
        return projected, source

    @staticmethod
    def _assumed_soc(opts: dict) -> tuple[Optional[float], str]:
        """Last-resort SOC so a plan is produced even when nothing is known.

        Uses the configured ``assumed_soc`` (default 50 %) — a guess, not a
        measurement — so the plan is never left at "Ingen SOC-data". Always
        replaced by a fresh or remembered reading as soon as one exists.
        Returns ``(None, "none")`` only when the option itself is unusable.
        """
        value = _as_float(opts.get(CONF_ASSUMED_SOC, DEFAULT_ASSUMED_SOC), float("nan"))
        if value != value or value < 0 or value > 100:  # NaN or out of range
            return None, "none"
        return value, "assumed"

    @staticmethod
    def _parse_ts(value: Any) -> Optional[datetime]:
        """Parse a persisted ISO timestamp (or None)."""
        if not value:
            return None
        parsed = dt_util.parse_datetime(str(value))
        if parsed is None:
            return None
        return dt_util.as_utc(parsed)

    def _persist_last_full_charge(self, when: datetime) -> None:
        """Remember the last 100 % charge (memory + config entry)."""
        self._last_full_charge = when
        data = dict(self._entry.data)
        data[CONF_LAST_FULL_CHARGE] = dt_util.as_utc(when).isoformat()
        # NB: ``async_update_entry`` is a synchronous ``@callback`` (it
        # returns a bool) — it must NOT be wrapped in ``async_create_task``
        # (which needs a coroutine and would raise ``TypeError``).
        try:
            self.hass.config_entries.async_update_entry(self._entry, data=data)
        except Exception:  # noqa: BLE001
            # Persistence must never break the plan update that called us.
            _LOGGER.exception("Failed to persist last full charge")

    def _persist_mode(self, mode: str) -> None:
        """Remember the operating mode across restarts (memory + config entry).

        Without this the choice made in the UI (e.g. Live) would be lost on
        every HA restart / integration reload / HACS update: the coordinator
        is rebuilt from ``entry.data`` and would silently fall back to Plan
        mode, leaving the car's auto-start outside the plan unstopped. There
        is no config-entry update listener registered, so this write causes
        no reload of its own — it is a plain persistence save.

        NB: ``async_update_entry`` is a synchronous ``@callback`` (it
        returns a bool) — it must NOT be wrapped in ``async_create_task``
        (which needs a coroutine and would raise ``TypeError``, aborting
        the mode switch and leaving the select entity in a stale state).
        """
        if self._entry.data.get(CONF_MODE) == mode:
            return
        data = dict(self._entry.data)
        data[CONF_MODE] = mode
        try:
            self.hass.config_entries.async_update_entry(self._entry, data=data)
        except Exception:  # noqa: BLE001
            # Persistence must never break the mode switch that called us.
            _LOGGER.exception("Failed to persist mode %r", mode)

    # ------------------------------------------------------------------
    # Live actions & logbook
    # ------------------------------------------------------------------
    def _car_switch_state(self, entity_id: str) -> Optional[str]:
        """Current state of the car's charge switch (None when unreadable).

        Read before every write so a redundant ``turn_on``/``turn_off`` is
        never sent: some car integrations (notably Tesla Fleet) *reject* a
        start command while the car is already charging
        (``HomeAssistantError: Command was unsuccessful: is_charging``)
        instead of no-op'ing it, and an unhandled rejection failed the whole
        coordinator refresh — blanking every entity at once.
        """
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        return state.state

    async def _press_stop(self, opts: dict, force: bool = False) -> bool:
        """Turn off the car's own charge switch. Shared by all callers.

        Returns True when a ``turn_off`` command was actually sent (or the
        switch already reads ``off`` and the box agrees nothing is
        charging), False when nothing was sent or the write failed. The
        plug-in guard path calls with ``force=True``: the first stop is
        sent *unconditionally* — never gated on the car's own charge
        switch, which may still read "off" from cloud lag while the car is
        actually charging (the box is the proof). Retries are gated
        elsewhere (see ``_enforce_plug_in_guard``): switch "on" → stop
        again, switch "off" → all good, nothing sent.
        """
        car_switch = opts.get(CONF_CAR_CHARGE_SWITCH, "")
        if not car_switch:
            _LOGGER.warning(
                "No car charge switch configured — refusing to stop charging "
                "(mode=%s, entry=%s)",
                self._mode,
                self._entry.entry_id,
            )
            return False
        if not force and self._car_switch_state(car_switch) == "off":
            # Already stopped — a redundant turn_off is a no-op at best and a
            # rejected command at worst; either way there is nothing to do.
            return True
        try:
            await self.hass.services.async_call(
                "switch", "turn_off", {"entity_id": car_switch}, blocking=True
            )
        except HomeAssistantError as err:
            # The stop did not go through (car cloud hiccup, rejected
            # command, ...). Log it — but never let a write failure fail the
            # whole coordinator refresh (which blanks every entity at once).
            _LOGGER.warning("Could not stop charging via %s: %s", car_switch, err)
            return False
        # No priming here: the final sample in ``_update_statistics`` (right
        # after this) captures the interval since the last timer read.
        self._logbook_action("stop_charging")
        return True

    async def _enforce_plug_in_guard(self, plan: helper.Plan) -> None:
        """In Live mode, stop a plug-in auto-start outside the planned window.

        The plan itself cannot do this: before the first planned session its
        ``next_action`` is ``resume``, so the auto-start would be blessed
        rather than stopped. The guard steps the plug-in state machine
        (pure — see ``helper.connection_guard_step``) and executes the one
        resulting stop, in Live mode only.

        The state machine uses the always-online home charger box as its sole
        source: the box never sleeps and reports in near real time, while a
        car integration polls the maker's cloud minutes apart and gives
        stale/wrong data — so the car's own sensors are never used.
        ``_is_connected`` must also hold: the car has to be home and plugged
        into the home box for anything — guard stops included — to be
        written.
        """
        if self._mode != MODE_LIVE:
            return
        opts = self.options
        box_entity = opts.get(CONF_CHARGER_MODE_SENSOR, "")
        mode_state, plug_now = helper.guard_source_state(
            bool(box_entity), self._charger_mode_state(box_entity)
        )

        if self._guard.prev_mode_state is None:
            # First known state ever (or nothing configured yet): set the
            # baseline and report, never act. A baseline that is nothing but
            # a fallback gap-fill is blind (no car identity — a foreign car
            # could be on the box), so report only "not configured" here.
            # The gap latches are re-armed only once a baseline exists: a
            # persistent no-baseline episode must warn once, not on every
            # recompute.
            baseline = mode_state
            if baseline is not None:
                self._guard_gap_warned = False
            if baseline is not None and plug_now is not None:
                self._guard.prev_plugged = plug_now
            self._guard.prev_mode_state = baseline
            if baseline is None and not self._guard_gap_warned:
                if not box_entity:
                    _LOGGER.warning(
                        "Plug-in guard idle: no charger-mode (box) sensor "
                        "configured (entry %s) — auto-start outside the plan "
                        "is never stopped until one is set",
                        self._entry.entry_id,
                    )
                else:
                    _LOGGER.warning(
                        "Plug-in guard idle: charger-mode (box) sensor %r is "
                        "unreadable — keeping no baseline, auto-start "
                        "outside the plan is not stopped while the gap lasts "
                        "(mode=%s, entry=%s)",
                        box_entity,
                        self._mode,
                        self._entry.entry_id,
                    )
                self._guard_gap_warned = True
            return

        if mode_state is None and plug_now is None:
            # Transient box gap: keep the guard's last known state instead of
            # resetting it. Resetting would make the next valid read look
            # like "first observation ever", which swallows the plug-in edge
            # — and a later auto-start would then be misread as a manual
            # start instead of being stopped.
            if not self._guard_gap_warned:
                _LOGGER.warning(
                    "Plug-in guard idle: charger-mode (box) sensor %r (entry "
                    "%s) is unreadable — keeping last known state, "
                    "auto-start outside the plan is not stopped while the "
                    "gap lasts (mode=%s)",
                    box_entity,
                    self._entry.entry_id,
                    self._mode,
                )
                self._guard_gap_warned = True
            return
        self._guard_gap_warned = False
        prev_manual_override = self._guard.manual_override

        step = helper.connection_guard_step(
            mode_state=mode_state,
            prev_mode_state=self._guard.prev_mode_state,
            now=self.now,
            in_session=self._charging_active(plan),
            plug_in_at=self._guard.plug_in_at,
            manual_override=self._guard.manual_override,
            grace_seconds=DEFAULT_PLUG_IN_GRACE_SECONDS,
            plugged_now=plug_now,
            prev_plugged=self._guard.prev_plugged,
            stop_pending=self._guard.stop_pending,
            stop_retry_seconds=DEFAULT_STOP_RETRY_SECONDS,
            plan_charge=self._guard.plan_charge,
        )
        self._guard.prev_mode_state = mode_state
        self._guard.prev_plugged = step.plugged
        self._guard.plug_in_at = step.plug_in_at
        self._guard.manual_override = step.manual_override
        self._guard.stop_pending = step.stop_pending
        self._guard.plan_charge = step.plan_charge
        if self._guard.manual_override and not prev_manual_override:
            self._logbook_action("manual_override_outside_plan")
            _LOGGER.info(
                "Plug-in guard: charging appeared outside the plan and the "
                "grace window (mode=%s, entry=%s) — treating it as a manual "
                "start, backing off until charging stops or the cable is "
                "unplugged",
                self._mode,
                self._entry.entry_id,
            )
        # A pending retry, an unplug / a charge end, or a manual-override
        # hand-back all end the "stop was already sent" memory: the next
        # GUARD_STOP is a new episode whose first attempt goes out
        # unconditionally again.
        if (
            self._guard.stop_pending is None
            or step.plugged is False
            or not self._guard.manual_override
            and prev_manual_override
        ) and step.action != helper.GUARD_STOP:
            self._guard_stop_sent = False
        # A fresh plug-in edge (or a still-running charge the box reports)
        # needs a look soon even without further state changes: the 60 s
        # retry beat catches a late auto-start and re-issues a stop that
        # did not stick, instead of waiting for the next state-change event
        # or the 15-minute periodic tick.
        self._schedule_guard_retry()
        if step.action == helper.GUARD_STOP:
            await self._guard_stop_attempt(opts, mode_state)

    def _schedule_guard_retry(self) -> None:
        """Re-check the box on the 60 s retry beat while a stop is pending.

        Armed exactly while the guard says a stop is still needed
        (``stop_pending`` set — an auto-start that has not stuck yet, or a
        charge the box still reports). Never runs the callback twice: a
        live timer is left alone. The timer single-fires per tick; each
        visit re-arms it while the guard still asks for it, and the guard
        state itself dies with the charge, the cable, or the retry
        deadline — so the beat stops on its own.
        """
        if self._guard_retry_timer is not None:
            return
        if self._guard.stop_pending is None:
            return
        if self.now >= self._guard.stop_pending:
            return
        self._guard_retry_timer = ha_event.async_track_point_in_utc_time(
            self.hass,
            self._on_guard_retry,
            dt_util.as_utc(self.now)
            + timedelta(seconds=DEFAULT_STOP_RETRY_TICK_SECONDS),
        )

    async def _on_guard_retry(self, _point_in_time: Any) -> None:
        """A guard retry beat passed — re-read the box and re-evaluate."""
        self._guard_retry_timer = None
        await self.async_request_refresh()

    async def _guard_stop_attempt(self, opts: dict, mode_state: str) -> None:
        """Execute one guard stop: the first attempt always, retries gated.

        The very first attempt (nothing sent yet in this episode) is sent
        *unconditionally* — the car's charge switch is never consulted: it
        may still read "off" from cloud lag while the car is actually
        charging (the box is the proof). Once an attempt has been sent, the
        switch decides whether another command is worth sending: "on" →
        try again, "off" → all good (nothing sent), unreadable →
        best-effort try. When the retry deadline has passed (or the charge
        is gone) there is no attempt at all — after that the charge is
        left alone.
        """
        if not self._is_connected(self.options):
            # Not our car on the home box (away, on a foreign charger, or
            # another car plugged in): never stop it.
            self._guard.prev_mode_state = mode_state
            _LOGGER.info(
                "Plug-in guard: auto-start outside the plan, but the car "
                "does not report as home-and-connected — refusing to "
                "stop (mode=%s, entry=%s)",
                self._mode,
                self._entry.entry_id,
            )
            return
        car_switch = opts.get(CONF_CAR_CHARGE_SWITCH, "")
        first_attempt = not self._guard_stop_sent
        switch_state = self._car_switch_state(car_switch) if car_switch else "on"
        if not first_attempt and switch_state != "on":
            # A stop was already attempted in this episode. The car reports
            # stopped already ("off") — or nothing readable yet that proves
            # otherwise: hold the beat, send nothing.
            _LOGGER.info(
                "Plug-in guard: box still shows a charge but %s reads %r — "
                "holding the stop (mode=%s, entry=%s)",
                car_switch,
                switch_state,
                self._mode,
                self._entry.entry_id,
            )
            return
        sent = await self._press_stop(opts, force=True)
        self._guard_stop_sent = True
        if self._guard.plan_charge:
            what = "planned-session charge whose window just closed"
        else:
            what = "auto-started charge outside the plan"
        _LOGGER.info(
            "Plug-in guard: %s %s (mode=%s, entry=%s)",
            "stopped" if sent else "could not stop",
            what,
            self._mode,
            self._entry.entry_id,
        )

    async def _maybe_act(self, plan: helper.Plan, opts: dict) -> None:
        """In Live mode, drive the car's charge switch toward the desired next action.

        The plan itself is always built (every mode previews it), so this is
        the single safety gate for writes: a car that does not report as
        home-and-connected (away, on a foreign charger, another car on the
        home box, or no cable in) never sees a ``turn_on``/``turn_off`` — the
        plan simply previews until our car is home and plugged in.
        """
        if self._mode != MODE_LIVE:
            return
        if not self._is_connected(opts):
            return
        na = plan.next_action
        if na is None:
            return

        if self._guard.manual_override:
            # The user started charging manually outside the plan — hands off
            # until charging stops or the cable is unplugged (whichever comes
            # first). The plan still previews; nothing is executed.
            if na.action == "stop":
                _LOGGER.debug(
                    "Manual override: skipping plan-driven stop "
                    "(action=stop reason=%s), waiting for manual stop/unplug",
                    na.reason,
                )
            return

        # The plan wants charging ON both *before* the window (``resume``) and
        # *inside* it (``none`` with reason ``charging``/``boost``). A resumed
        # plan flips ``resume`` -> ``none`` the very instant the session
        # starts, so driving only off ``resume`` can never start a charge on
        # schedule (the boundary timer fires exactly then).
        want_on = helper.wants_charging(plan)

        if want_on:
            # Belt-and-braces: never resume once the normal cap is reached
            # (the plan builder already emits stop/complete here). The weekly
            # 100 % boost is the plan's own intent and is exempt.
            if helper.max_soc_reached(plan):
                _LOGGER.warning(
                    "Not resuming: battery at/above max_soc %.0f %% (soc %.1f %%)",
                    plan.max_soc,
                    plan.soc_now if plan.soc_now is not None else float("nan"),
                )
                return
            # A resume annotated with a future time must wait for it — never
            # undo a plug-in stop (or start early) before the window opens.
            resume_at = helper.pending_resume_at(plan)
            if resume_at is not None and self.now < resume_at:
                _LOGGER.debug(
                    "Deferring resume until %s (now %s)",
                    resume_at.isoformat(),
                    self.now.isoformat(),
                )
                return

        signature = f"{na.action}|{na.at and na.at.isoformat() or ''}|{na.reason}"
        if signature == self._last_action_signature:
            return

        car_switch = opts.get(CONF_CAR_CHARGE_SWITCH, "")

        if want_on:
            if not car_switch:
                _LOGGER.warning(
                    "Plan wants charging but no car charge switch is "
                    "configured — refusing to start charging (mode=%s, "
                    "entry=%s)",
                    self._mode,
                    self._entry.entry_id,
                )
                return
            if self._car_switch_state(car_switch) == "on":
                # Already charging (car auto-start, manual start, or a write
                # from an earlier run) — do not re-send turn_on. Some car
                # integrations reject a redundant start with HomeAssistantError
                # (Tesla Fleet: "Command was unsuccessful: is_charging"), and
                # that rejection must never fail the whole refresh.
                _LOGGER.debug(
                    "Charging already on (%s) — skipping redundant turn_on",
                    car_switch,
                )
                self._last_action_signature = signature
                return
            try:
                await self.hass.services.async_call(
                    "switch", "turn_on", {"entity_id": car_switch}, blocking=True
                )
            except HomeAssistantError as err:
                # The start did not go through (car cloud hiccup, rejected
                # command, ...). Log it and leave the signature unset so the
                # next recompute retries — but never fail the refresh (which
                # blanks every entity at once).
                _LOGGER.warning(
                    "Could not start charging via %s: %s", car_switch, err
                )
                return
            self._last_action_signature = signature
            # Baseline the energy source now so the first live sample after the
            # charger starts (up to one recompute period later) can accrue the
            # energy consumed in between.
            self._prime_live_energy()
            self._logbook_action("resume_charging")
        elif na.action == "stop":
            await self._press_stop(opts)
            self._last_action_signature = signature

    def _logbook(self, plan: helper.Plan) -> None:
        """Write a plan recompute line to the logbook."""
        message = f"PLAN ({self._mode}): {plan.summary}"
        if plan.next_action and plan.next_action.action in ("resume", "stop"):
            at_str = (
                plan.next_action.at.isoformat() if plan.next_action.at else "nu"
            )
            message += (
                f" — {plan.next_action.action} {at_str} "
                f"({plan.next_action.reason})"
            )
        self.hass.bus.async_fire(
            "logbook",
            {
                "name": DOMAIN,
                "message": message,
                "domain": DOMAIN,
            },
        )
        self.hass.create_task(
            self.hass.services.async_call(
                "logbook",
                "log",
                {"name": DOMAIN, "message": message, "domain": DOMAIN},
            )
        )

    def _logbook_action(self, action: str) -> None:
        """Write an action line to the logbook (Live mode only)."""
        self.hass.async_create_task(
            self.hass.services.async_call(
                "logbook",
                "log",
                {
                    "name": DOMAIN,
                    "message": f"ÅTGÄRD: {action}",
                    "domain": DOMAIN,
                },
            )
        )