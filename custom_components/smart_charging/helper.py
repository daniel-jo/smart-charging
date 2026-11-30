"""Pure planning logic for the Smart Charging integration.

This module intentionally has NO Home Assistant imports so it can be unit
tested and dry-run outside of HA (see ``tests/test_helper.py`` and
``dryrun.py``).

Planning model
--------------
The plan is built from the car's battery state instead of manual price
thresholds:

- ``soc_now`` (``%``) — current battery level, from the car integration.
- ``min_soc`` (``%``) — floor: the plan never lets the *projected* SOC go
  below this. If the battery would run dry before a cheap window, charging is
  forced at the cheapest hour within the survival window (floor forcing).
  With continuous usage the car may arrive home already *below* the floor;
  then the cheapest hours before the next departure (away-window leave time)
  restore the floor instead of forcing the expensive current hour. Without a
  known departure the floor is protected ASAP.
- ``max_soc`` (``%``) — normal upper target. Regular charging stops here,
  even mid-window (no overcharging to battery-healthy levels).
- ``daily_consumption_pct`` (``%/day``) — average battery use (e.g. the daily
  commute). Turns into a per-hour drain that decides *when* charging is
  actually needed.
- ``weekly_full_charge`` + ``min_days_between_full`` — schedule the weekly
  100 % boost: the cheapest contiguous window (on/after the cooldown bound)
  that tops the battery up to 100 %. ``max_days_between_full`` adds an
  optional hard deadline: a full charge must *start* at least once every N
  days, so the boost window can never slide forward indefinitely — the
  search is capped at ``last_full_charge + N days``, and an already-overdue
  anchor starts a fresh interval from now instead of forcing an immediate
  charge. ``0`` (the default) disables the deadline.

Price thresholds are *derived*, never configured:

- ``cheap_cut`` — bottom price quantile of the forecast (capped at the mean);
  hours at or below it are candidates for topping up to ``max_soc``. The
  top-up itself is not chronological: the *cheapest* of those hours are
  picked first (by price, then start) until the chargeable fraction covers
  the need, bounded by the survival window (the hours the battery survives
  without charging) and — with a known next departure — by that departure.
  Too few cheap candidates simply fill partially; the floor-forcing backstop
  covers the rest.
- The plan also buys the cheapest hour inside the window the battery can
  survive before hitting the floor.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from math import ceil, isfinite
from statistics import mean
from typing import Any, Optional

_MODE_OFF = "off"
_MODE_PLAN = "plan"
_MODE_LIVE = "live"

# Share of the forecast hours treated as "cheap" for topping up.
CHEAP_QUANTILE = 0.25

# Charger states (Zaptec-style canonical values used by the guard).
# "plugged" means the cable is physically in — even when nothing flows
# (e.g. a session the integration itself stopped, which typically lands on
# ``connected_finished``). Only ``connected_charging`` means energy flows.
PLUGGED_STATES = frozenset(
    {"connected_requesting", "connected_charging", "connected_finished"}
)
CHARGING_STATES = frozenset({"connected_charging"})


def connected_from_mode_state(mode_state: Optional[str]) -> Optional[bool]:
    """Connected tri-state from a raw charger-mode value.

    ``None`` means "no reliable reading" (a missing sensor, ``unknown``,
    ``unavailable`` or an empty value) — callers must keep their last known
    value instead of treating a read gap as "unplugged". Cable-in states
    (``connected_requesting`` / ``connected_charging`` /
    ``connected_finished``) are connected; everything else (``disconnected``,
    errors, ...) is not.
    """
    if mode_state is None:
        return None
    value = mode_state.strip().lower()
    if value in ("", "unknown", "unavailable"):
        return None
    return value in PLUGGED_STATES


def guard_source_state(
    box_configured: bool, box_state: Optional[str]
) -> tuple[Optional[str], Optional[bool]]:
    """The plug-in guard's sole source: the home charger box's state.

    The always-online box never sleeps and reports in near real time. A car
    integration polls the maker's cloud minutes apart and gives stale/wrong
    data, so the car sensors are never used — ``(None, None)`` when no box is
    configured or the box gives no reading. The guard then keeps its last
    known state and never acts on nothing (see ``connection_guard_step``).
    """
    if not box_configured:
        return None, None
    return box_state, connected_from_mode_state(box_state)


# Plug-in guard actions (see ``connection_guard_step``).
GUARD_NONE = "none"
GUARD_STOP = "stop"

# Grace (seconds) after a plug-in edge during which an appearing charge is
# treated as the car's own auto-start rather than a manual user start.
# Wide enough to absorb a slow handshake and box polling latency.
# Mirrors ``DEFAULT_PLUG_IN_GRACE_SECONDS`` in ``const.py``; duplicated here
# so this module stays free of Home Assistant imports (unit-testable,
# dry-run-friendly).
PLUG_IN_GRACE_SECONDS = 300.0

# Seconds after a stop attempt during which a stop that still looks stuck
# (the box still reports ``connected_charging``) may still be retried — the
# car's own charge switch may simply not have synced yet (a car integration
# polls the maker's cloud minutes apart), or the stop command was rejected.
# Mirrors ``DEFAULT_STOP_RETRY_SECONDS`` in ``const.py``; duplicated here
# so this module stays free of Home Assistant imports (unit-testable,
# dry-run-friendly).
STOP_RETRY_SECONDS = 600.0

# How often the coordinator re-checks the box while a stop is still
# needed (seconds). Keeps the gliding 60 s retry beat of the plug-in guard:
# a late auto-start is caught within ~60 s and a stop that did not stick
# is re-issued, instead of waiting for the next state-change event or the
# 15-minute periodic tick.
STOP_RETRY_TICK_SECONDS = 60.0


@dataclass(frozen=True)
class PriceHour:
    """One hourly price per kWh, in the configured currency.

    ``start`` is a timezone-aware UTC datetime, on the hour.
    """

    start: datetime
    price_kwh: float
    duration_hours: float = 1.0  # < 1.0 when an away-window cut shortens the hour


@dataclass(frozen=True)
class DayPrice:
    """Per-day price summary (from the sensor's ``days`` attribute, if any)."""

    date: str
    min_kwh: Optional[float]
    max_kwh: Optional[float]
    avg_kwh: Optional[float]


@dataclass
class ChargingSession:
    """A contiguous block of planned charging hours."""

    start: datetime
    end: datetime  # exclusive end (start + 1h * len(hours))
    power_kw: float
    avg_price_kwh: float
    hours: list[dict] = field(default_factory=list)
    is_boost: bool = False  # True for the weekly 100 % boost window


@dataclass
class NextAction:
    """What the integration should do next."""

    action: str  # "resume" | "stop" | "none"
    at: Optional[datetime] = None  # when to act
    reason: str = ""


@dataclass
class Plan:
    """Complete plan output from ``compute_plan``."""

    sessions: list[ChargingSession] = field(default_factory=list)
    next_action: Optional[NextAction] = None
    summary: str = ""
    updated: Optional[datetime] = None
    currency: str = "SEK"
    # Battery state the plan was built from (exposed as sensor attributes).
    soc_now: Optional[float] = None
    # Where ``soc_now`` came from:
    # "sensor" | "remembered" | "projected" | "assumed" | "none".
    soc_source: str = "sensor"
    min_soc: float = 0.0
    max_soc: float = 100.0
    daily_consumption_pct: float = 0.0
    # Where the daily consumption came from:
    # "configured" | "learned" | "none".
    daily_consumption_source: str = "configured"
    # Learned daily consumption (SOC %/day) from observed drops, if any.
    learned_daily_consumption_pct: Optional[float] = None
    # Number of calendar days with an observed consumption drop.
    consumption_observed_days: int = 0
    # Derived price thresholds (informative only — never configured).
    threshold_start: Optional[float] = None
    threshold_stop: Optional[float] = None
    # Weekly full charge.
    last_full_charge: Optional[datetime] = None
    boost_scheduled: bool = False
    next_boost_after: Optional[datetime] = None
    # Hard latest start for the weekly 100 % boost (last_full_charge +
    # max_days_between_full); ``None`` when no deadline applies.
    boost_deadline: Optional[datetime] = None
    # Per-day price stats for display (best-effort from `days` attribute).
    day_prices: list[DayPrice] = field(default_factory=list)
    # Continuous usage ("away-window") model — when enabled, replaces the
    # The car is away on the configured days in the
    # ``usage_away_start`` → ``usage_away_end`` window and drains only then.
    usage_enabled: bool = False
    usage_days: str = "weekdays"
    usage_away_start: str = ""
    usage_away_end: str = ""
    usage_next: Optional[datetime] = None


def floor_hour(dt: datetime) -> datetime:
    """Round down to the start of the hour (preserving tzinfo)."""
    return dt.replace(minute=0, second=0, microsecond=0)


# ---------------------------------------------------------------------------
# Price parsing — compact `hours` format: {"s": unix epoch, "p": price/kWh}
# ---------------------------------------------------------------------------


def _epoch_to_dt(value: Any) -> Optional[datetime]:
    """Convert a unix epoch (seconds or milliseconds) to a UTC datetime."""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts > 1e11:  # milliseconds
        ts /= 1000.0
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.replace(minute=0, second=0, microsecond=0)


def parse_price_hours(raw_hours: list[dict]) -> list[PriceHour]:
    """Parse a spot-price sensor's ``hours`` attribute into ``PriceHour``.

    Each entry is ``{"s": <unix epoch seconds|ms>, "p": <price per kWh>}``.
    Unparseable entries are skipped; results are normalised to
    timezone-aware UTC datetimes, on the hour.
    """
    out: list[PriceHour] = []
    for hour in raw_hours:
        if not isinstance(hour, dict):
            continue
        start = _epoch_to_dt(hour.get("s"))
        if start is None:
            continue
        try:
            price = float(hour.get("p"))
        except (TypeError, ValueError):
            continue
        out.append(PriceHour(start=start, price_kwh=price))
    return out


def parse_days(raw_days: list[dict]) -> list[DayPrice]:
    """Best-effort parse of the sensor's per-day ``days`` attribute."""
    out: list[DayPrice] = []
    for day in raw_days:
        if not isinstance(day, dict):
            continue

        def _num(key: str) -> Optional[float]:
            try:
                return float(day[key])
            except (KeyError, TypeError, ValueError):
                return None

        out.append(
            DayPrice(
                date=str(day.get("date", "")),
                min_kwh=_num("min_kwh"),
                max_kwh=_num("max_kwh"),
                avg_kwh=_num("avg_kwh"),
            )
        )
    return out


def _parse_time_of_day(value: Optional[str]) -> Optional[tuple[int, int]]:
    """Parse ``"HH:MM"`` (or ``"H:MM"`` / ``"HH:MM:SS"``) into (hour, minute)."""
    if not value:
        return None
    try:
        parts = str(value).strip().split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return (hour, minute)


def _floor_recovery_indices(
    *,
    soc_now: float,
    floor: float,
    rate: float,
    future: list[PriceHour],
    charge_frac: list[float],
    departure: Optional[datetime],
) -> Optional[list[int]]:
    """Cheapest chargeable hours that restore the floor before ``departure``.

    When the car arrives home already *below* the floor with a known next
    departure (continuous usage), charging the expensive current hour makes
    no sense — the battery is already below the floor, and waiting changes
    nothing about that. Instead pick the cheapest home hours ahead of the
    departure so the projected level is back at (at most) the floor when the
    car leaves.

    Returns the hour indices (by price, cheapest first) whose accumulated
    ``rate * charge_frac`` covers ``floor - soc_now``, or ``None`` when no
    chargeable home hours fit ahead of ``departure`` — only then does the
    caller fall back to protecting the floor ASAP.
    """
    if departure is None or rate <= 0:
        return None
    need = floor - soc_now
    if need <= 0:
        return None
    ranked = sorted(
        (
            i
            for i, h in enumerate(future)
            if h.start < departure and charge_frac[i] > 1e-9
        ),
        key=lambda k: (future[k].price_kwh, future[k].start),
    )
    if not ranked:
        return None
    picked: list[int] = []
    acc = 0.0
    for k in ranked:
        picked.append(k)
        acc += rate * charge_frac[k]
        if acc + 1e-9 >= need:
            break
    if acc + 1e-9 < need:
        return None
    return picked


def compute_plan(
    *,
    price_hours: list[PriceHour],
    day_prices: Optional[list[DayPrice]] = None,
    connected: bool,
    mode: str,
    soc_now: Optional[float],
    soc_source: str = "sensor",
    min_soc: float,
    max_soc: float,
    daily_consumption_pct: float = 0.0,
    charger_max_kw: float = 11.0,
    battery_capacity_kwh: float = 77.0,
    weekly_full_charge: bool = False,
    last_full_charge: Optional[datetime] = None,
    min_days_between_full: float = 5.0,
    max_days_between_full: float = 0.0,
    # --- continuous usage ("away-window") model -------------------------------
    usage_enabled: bool = False,
    usage_days: str = "weekdays",  # "weekdays" | "all_days"
    usage_away_start: str = "",  # "HH:MM" — car leaves (the new "ready by")
    usage_away_end: str = "",  # "HH:MM" — car returns
    usage_timezone: Optional[tzinfo] = None,
    # --- daily consumption model ----------------------------------------------
    daily_drain_uniform: bool = False,  # drain every hour, weekends included
    daily_consumption_source: str = "configured",
    learned_daily_consumption_pct: Optional[float] = None,
    consumption_observed_days: int = 0,
    now: datetime,
    currency: str = "SEK",
    summary_timezone: Optional[tzinfo] = None,
) -> Plan:
    """Produce a charging plan from price forecasts and car battery state.

    Parameters
    ----------
    price_hours
        Hourly prices (future + recent past), UTC, on the hour.
    day_prices
        Optional per-day price summaries, used for display only.
    connected
        Whether the charger reports a connection.
    mode
        ``"off"``, ``"plan"`` or ``"live"``.
    soc_now
        Current battery level in percent (0-100). ``None`` if unavailable —
        the coordinator may substitute the last known reading (projected
        forward through the away-window) so the plan survives commuting gaps.
    soc_source
        Where ``soc_now`` came from: ``"sensor"`` | ``"remembered"`` |
        ``"projected"`` | ``"assumed"`` (last-resort configured guess).
        Exposed as a sensor attribute for transparency.
    min_soc
        Battery floor (percent). The plan never lets the projected SOC drop
        below this — charging is forced when needed. When continuous usage
        places the floor at a known next departure and the car already sits
        below the floor at home, the cheapest chargeable hours before that
        departure restore it (see ``_floor_recovery_indices``); without such
        a recovery window it is protected ASAP.
    max_soc
        Normal upper target (percent). Regular charging stops here.
    daily_consumption_pct
        Average battery use per day (percent of the battery).
    charger_max_kw
        Maximum charger power (kW).
    battery_capacity_kwh
        Battery capacity (kWh) — converts charging power (kW) to SOC percent.
    weekly_full_charge
        Allow the weekly 100 % boost.
    last_full_charge
        Timestamp of the last 100 % charge (cooldown anchor).
    min_days_between_full
        Minimum days between two 100 % charges.
    max_days_between_full
        Maximum days between two 100 % charges — the hard deadline by which
        a full charge must *start* (``last_full_charge`` + N days). The
        boost window search is capped at the deadline; an already-overdue
        anchor starts a fresh interval from now instead of forcing an
        immediate charge. ``0`` disables the deadline (the window may slide
        forward indefinitely).
    usage_enabled
        When ``True``, the plan uses the "continuous usage"/away-window model:
        on the selected days (``usage_days``) the car is *away* between
        ``usage_away_start`` and ``usage_away_end``. It can only charge while
        home (``usage_away_end`` → ``usage_away_start``) and drains the battery
        only while away. ``usage_away_start`` acts as the "ready by" —
        charging must be complete before it. ``daily_consumption_pct`` is
        spread over the away hours.
    usage_days
        ``"weekdays"`` (default) — the away-window applies Mon–Fri only; on
        weekends the car is home all day (no drain). ``"all_days"``
        — the window applies every day.
    usage_away_start / usage_away_end
        Times of day (``"HH:MM"``) when the car leaves and returns, interpreted
        in ``usage_timezone``. ``usage_away_start`` is the new "ready by".
    usage_timezone
        Timezone the away-window is interpreted in (defaults to UTC).
    daily_drain_uniform
        When ``True`` (with the away-window enabled) the daily consumption is
        drained uniformly over *every* hour — weekends included — instead of
        only over the away hours. Availability (``charge_frac``) still
        follows home/away and ``usage_away_start`` stays the "ready by".
    daily_consumption_source
        Where ``daily_consumption_pct`` came from: ``"configured"`` |
        ``"learned"`` | ``"none"`` (display only).
    learned_daily_consumption_pct
        The learned daily consumption (SOC %/day), if any (display only).
    consumption_observed_days
        Number of calendar days with an observed consumption drop (display
        only).
    now
        Current time (timezone-aware).
    currency
        Configured price currency, used only for display — prices are never
        converted.

    Returns
    -------
    Plan
    """

    def _plan() -> Plan:
        return Plan(
            updated=now,
            currency=currency,
            soc_now=soc_now,
            soc_source=soc_source,
            min_soc=min_soc,
            max_soc=max_soc,
            daily_consumption_pct=daily_consumption_pct,
            daily_consumption_source=daily_consumption_source,
            learned_daily_consumption_pct=learned_daily_consumption_pct,
            consumption_observed_days=consumption_observed_days,
            last_full_charge=last_full_charge,
            day_prices=list(day_prices) if day_prices else [],
            usage_enabled=usage_enabled,
            usage_days=usage_days,
            usage_away_start=usage_away_start if usage_enabled else "",
            usage_away_end=usage_away_end if usage_enabled else "",
        )

    # --- Guards -------------------------------------------------------------
    if mode == _MODE_OFF:
        plan = _plan()
        plan.summary = "Av"
        plan.next_action = NextAction(action="none", reason="off")
        return plan

    # The plan is pure information and is always built (every mode previews
    # it) — even when the car is not connected. Protecting a detached car
    # from writes is the dispatcher's job (``_maybe_act``), never the
    # planner's: a disconnected car in Live gets its sessions and calendar
    # events, but its ``next_action`` is neutralised below.

    if not price_hours:
        plan = _plan()
        plan.summary = "Inga data"
        plan.next_action = NextAction(action="stop", reason="no_data")
        return plan

    if soc_now is None or not isfinite(soc_now):
        plan = _plan()
        plan.summary = "Ingen SOC-data"
        plan.soc_source = "none"
        plan.next_action = NextAction(action="stop", reason="no_soc")
        return plan

    if battery_capacity_kwh <= 0 or charger_max_kw <= 0:
        plan = _plan()
        plan.summary = "Felaktig konfiguration"
        plan.next_action = NextAction(action="stop", reason="no_data")
        return plan

    soc = max(0.0, min(100.0, soc_now))
    floor = max(0.0, min(100.0, min_soc))
    cap = max(0.0, min(100.0, max_soc))
    if floor > cap:
        plan = _plan()
        plan.summary = "Felaktig konfiguration"
        plan.next_action = NextAction(action="stop", reason="no_data")
        return plan

    rate = charger_max_kw / battery_capacity_kwh * 100.0  # SOC % per hour
    pct_cons_h = max(0.0, daily_consumption_pct) / 24.0  # SOC % per hour

    now_hour = floor_hour(now)
    future = sorted(
        [h for h in price_hours if h.start >= now_hour],
        key=lambda h: h.start,
    )
    if not future:
        plan = _plan()
        plan.summary = "Inga data"
        plan.next_action = NextAction(action="stop", reason="no_data")
        return plan

    plan = _plan()
    n = len(future)

    # --- Away-window availability & drain profile ("continuous usage") --------
    # When enabled, the car can charge only while home (usage_away_end →
    # usage_away_start on the selected days) and drains only while away, so the
    # constant per-hour drain (pct_cons_h) is replaced by a per-hour profile.
    # When disabled the profile degenerates to the legacy behaviour: every hour
    # chargeable at its full duration, uniform drain.
    usage_next: Optional[datetime] = None
    away_start_min = away_end_min = 0
    away_minutes = 0
    if usage_enabled:
        away_start_hm = _parse_time_of_day(usage_away_start)
        away_end_hm = _parse_time_of_day(usage_away_end)
        if away_start_hm is not None and away_end_hm is not None:
            away_start_min = away_start_hm[0] * 60 + away_start_hm[1]
            away_end_min = away_end_hm[0] * 60 + away_end_hm[1]
            away_minutes = (away_start_min - away_end_min) % (24 * 60)
            tz = usage_timezone if usage_timezone is not None else timezone.utc
            usage_next = _usage_next_transition(
                now, tz, usage_days, away_start_min, away_end_min
            )

    if usage_enabled and away_minutes > 0:
        tz = usage_timezone if usage_timezone is not None else timezone.utc
        drain_per_min = max(0.0, daily_consumption_pct) / away_minutes  # SOC %/min
        charge_frac = [0.0] * n
        if daily_drain_uniform:
            # Uniform daily drain: every hour consumes the daily average
            # (weekends included). Availability still follows home/away and
            # the away-window leave time stays the "ready by" deadline.
            drain = [pct_cons_h] * n
        else:
            drain = [0.0] * n
        for idx, h in enumerate(future):
            local = h.start.astimezone(tz)
            if not _usage_day_applies(usage_days, local):
                charge_frac[idx] = 1.0
                continue
            minutes_of_day = local.hour * 60 + local.minute
            away_frac = _usage_away_fraction(minutes_of_day, away_start_min, away_end_min)
            charge_frac[idx] = 1.0 - away_frac
            if not daily_drain_uniform:
                drain[idx] = drain_per_min * away_frac * 60.0
    else:
        charge_frac = [h.duration_hours for h in future]
        drain = [pct_cons_h] * n

    plan.usage_next = usage_next

    # Prefix sums of the drain (SOC %): drain_cum[k] = sum(drain[:k]).
    drain_cum = [0.0] * (n + 1)
    for _k in range(n):
        drain_cum[_k + 1] = drain_cum[_k] + drain[_k]

    # --- Weekly 100 % boost window -----------------------------------------
    # Eligible on/after `bound` (cooldown since the last full charge). Picks
    # the cheapest *contiguous* stretch long enough to reach 100 %, so a
    # cheap mid-week day beats an expensive weekend, but never more often
    # than `min_days_between_full`. `max_days_between_full` adds a hard
    # deadline: the boost must *start* by `last_full_charge + N days`, so
    # the search is capped at the deadline instead of sliding forward
    # indefinitely. An already-overdue anchor (the deadline is in the past)
    # restarts the interval from now, so it does not force an immediate
    # charge. `0` disables the deadline entirely.
    boost_range: Optional[range] = None
    if weekly_full_charge and min_days_between_full > 0 and rate > 0:
        bound = now_hour
        if last_full_charge is not None:
            bound = max(
                bound, last_full_charge + timedelta(days=float(min_days_between_full))
            )
        plan.next_boost_after = bound
        horizon_end: Optional[datetime] = None
        if last_full_charge is not None and max_days_between_full > 0:
            deadline = last_full_charge + timedelta(days=float(max_days_between_full))
            if deadline < now_hour:  # overdue — fresh interval from now
                deadline = now_hour + timedelta(days=float(max_days_between_full))
            plan.boost_deadline = deadline
            horizon_end = max(bound, deadline)
        starts = [
            i
            for i in range(n)
            if future[i].start >= bound
            and (horizon_end is None or future[i].start <= horizon_end)
        ]
        best: Optional[tuple[float, int, int]] = None
        for i in starts:
            est = max(floor, soc - drain_cum[i])
            if est >= 100.0:
                continue
            # Smallest window whose *accumulated chargeable duration* reaches
            # 100 % (the final hour may be partial on an away-window cut).
            need = 100.0 - est
            j = i
            acc = 0.0
            while j < n and acc * rate + 1e-9 < need:
                acc += charge_frac[j]
                j += 1
            if acc * rate + 1e-9 < need:
                continue
            window = future[i:j]
            avg = sum(h.price_kwh for h in window) / (j - i)
            if best is None or avg < best[0]:
                best = (avg, i, j)
        if best is not None:
            _, start_idx, end_idx = best
            boost_range = range(start_idx, end_idx)
            plan.boost_scheduled = True

    # --- Auto cheap threshold (documented, never configured) ----------------
    prices_sorted = sorted(h.price_kwh for h in future)
    quant_idx = max(0, ceil(len(prices_sorted) * CHEAP_QUANTILE) - 1)
    cheap_cut = min(
        prices_sorted[min(len(prices_sorted) - 1, quant_idx)],
        mean(prices_sorted),
    )

    boost_starts = (
        {future[i].start for i in boost_range} if boost_range is not None else set()
    )

    # --- Floor recovery for a below-floor arrival (continuous usage only) ---
    # The car may come home from work already below the floor (e.g. 24 % with
    # a 35 % floor). The generic floor forcing below would then collapse its
    # survival window to zero and charge the expensive current hour — even
    # though waiting changes nothing (the battery is already below the
    # floor). When the next departure is known, recover the floor at the
    # cheapest chargeable hours ahead of it instead. Without a known
    # departure (usage off) the floor keeps its ASAP protection.
    departure: Optional[datetime] = None
    if usage_enabled and away_minutes > 0 and usage_next is not None:
        home_tz = usage_timezone if usage_timezone is not None else timezone.utc
        if not _usage_is_away(
            now, home_tz, usage_days, away_start_min, away_end_min
        ):
            departure = usage_next
    floor_recovery: Optional[list[int]] = None
    if (
        usage_enabled
        and away_minutes > 0
        and departure is not None
        and rate > 0
        and soc < floor - 1e-9
        and charge_frac
        and charge_frac[0] > 1e-9
    ):
        floor_recovery = _floor_recovery_indices(
            soc_now=soc,
            floor=floor,
            rate=rate,
            future=future,
            charge_frac=charge_frac,
            departure=departure,
        )
    floor_starts = (
        {future[i].start for i in floor_recovery}
        if floor_recovery is not None
        else set()
    )

    # --- Top-up hours: cheapest-first, deadline-bounded ----------------------
    # The regular top-up to max_soc no longer buys every cheap hour in
    # chronological order: the *cheapest* cheap hours are selected first
    # (price, then start) until the accumulated chargeable fraction covers
    # the need. Two bounds apply: the survival window (the hours the battery
    # survives without charging — past it the floor, not the price, decides)
    # and, with a known next departure, that departure. Too few cheap
    # candidates simply fill partially; the floor-forcing backstop below
    # covers the rest.
    topup_starts: set[datetime] = set()
    need = cap - soc
    if need > 1e-9:
        # Below-floor arrivals project from the floor itself (the greedy walk
        # clamps there), so the survival bound then only ends where real
        # drain would eat the floor.
        level = max(soc, floor)
        surv_end = 1
        while surv_end <= n and level - drain_cum[surv_end] >= floor - 1e-9:
            surv_end += 1
        candidates = [
            k
            for k in range(min(surv_end, n))
            if charge_frac[k] > 1e-9
            and future[k].price_kwh <= cheap_cut
            and future[k].start not in boost_starts
            and (departure is None or future[k].start < departure)
        ]
        candidates.sort(key=lambda k: (future[k].price_kwh, future[k].start))
        acc = 0.0
        for k in candidates:
            topup_starts.add(future[k].start)
            acc += charge_frac[k]
            if acc * rate >= need - 1e-9:
                break


    # --- Chronological greedy ------------------------------------------------
    # Walk the forecast hour by hour. Charge when:
    #   1. it is a boost hour (mandatory, capped at 100 %) and the car is home;
    #   2. it is a floor-recovery hour (mandatory, capped at max_soc) and the
    #      car is home — the battery arrived below the floor, so the cheapest
    #      hours before the next departure restore it;
    #   3. it is one of the selected top-up hours (the cheapest cheap hours
    #      before the survival/departure deadline), the car is home and the
    #      battery is below the normal cap (top-up, capped at max_soc);
    #   4. the floor is threatened before a chargeable hour is available — then
    #      buy the cheapest chargeable hour inside the survival window (floor
    #      forcing), even if that hour is not "cheap".
    selected: list[PriceHour] = []
    selected_frac: list[float] = []

    def _charge_hour(hour: PriceHour, session_cap: float, frac: float) -> None:
        """Append one charging hour (partial on an away-window cut)."""
        nonlocal soc
        soc = min(session_cap, soc + rate * frac)
        selected.append(hour)
        selected_frac.append(frac)

    def _drain_span(i: int, j: int) -> float:
        """Cumulative SOC % drained over future hours [i, j)."""
        return drain_cum[j] - drain_cum[i]

    i = 0
    while i < n:
        hour = future[i]
        is_boost_hour = hour.start in boost_starts
        is_floor_hour = hour.start in floor_starts
        session_cap = 100.0 if is_boost_hour else cap

        if charge_frac[i] > 1e-9 and (
            is_boost_hour
            or is_floor_hour
            or (hour.start in topup_starts and soc < session_cap)
        ):
            _charge_hour(hour, session_cap, charge_frac[i])
            i += 1
            continue

        # Not charging this hour. Skip it — unless the floor would be breached
        # before any chargeable hour is available (the car may be away).
        # Below the floor while a recovery window stands, the recovery hours
        # above already cover the floor — forcing `now` would only buy an
        # expensive hour for no reason.
        floor_recovery_pending = (
            floor_recovery is not None and soc < floor - 1e-9
        )
        if (
            soc < session_cap
            and not floor_recovery_pending
            and drain_cum[i] < drain_cum[n]
            and drain_cum[n] - drain_cum[i] > (soc - floor) + 1e-9
        ):
            win_end = i + 1
            while win_end <= n and soc - _drain_span(i, win_end) >= floor - 1e-9:
                win_end += 1
            # Cheapest hour the car can actually charge within the survival window.
            j = min(
                (k for k in range(i, win_end) if charge_frac[k] > 1e-9),
                key=lambda k: future[k].price_kwh,
                default=None,
            )
            if j is not None:
                if j > i:
                    # Cheapest usable hour is later — wait for it (drain the way).
                    soc = max(floor, soc - _drain_span(i, j))
                    i = j
                    continue
                # j == i — cheapest hour we can use in time; charge it even though
                # it is above the cheap cut.
                _charge_hour(hour, session_cap, charge_frac[i])
                i += 1
                continue

        # Skip this hour: the battery drains a little, nothing to do.
        soc = max(floor, soc - drain[i])
        i += 1

    # --- Sessions -------------------------------------------------------------
    sessions: list[ChargingSession] = []
    if selected:
        runs: list[list[int]] = []
        run = [0]
        for k in range(1, len(selected)):
            if selected[k].start == selected[k - 1].start + timedelta(hours=1):
                run.append(k)
            else:
                runs.append(run)
                run = [k]
        runs.append(run)
        for run in runs:
            run_hours = [selected[k] for k in run]
            is_boost = any(h.start in boost_starts for h in run_hours)
            avg_price = round(mean(h.price_kwh for h in run_hours), 4)
            total_h = sum(selected_frac[k] for k in run)
            sessions.append(
                ChargingSession(
                    start=run_hours[0].start,
                    end=run_hours[0].start + timedelta(hours=total_h),
                    power_kw=charger_max_kw,
                    avg_price_kwh=avg_price,
                    hours=[
                        {
                            "start": selected[k].start,
                            "price_kwh": selected[k].price_kwh,
                            "duration_hours": selected_frac[k],
                        }
                        for k in run
                    ],
                    is_boost=is_boost,
                )
            )

    plan.sessions = sessions
    if selected:
        plan.threshold_start = min(h.price_kwh for h in selected)
        plan.threshold_stop = max(h.price_kwh for h in selected)

    # --- Next action & summary -------------------------------------------------
    if not sessions:
        if soc >= cap - 1e-9 and not plan.boost_scheduled:
            plan.summary = f"Redan laddad ({soc:.0f} %)"
            plan.next_action = NextAction(action="stop", at=now_hour, reason="complete")
        else:
            plan.summary = "Ingen plan"
            plan.next_action = NextAction(action="stop", at=now_hour, reason="no_schedule")
    else:
        plan.summary = _build_summary(sessions, currency, local_tz=summary_timezone)
        first = sessions[0]
        last = sessions[-1]
        # Minute-precise: a session may end at an arbitrary minute
        # (away-window cut or SOC cap), so compare against ``now``, not the floored hour.
        if first.start <= now < first.end:
            plan.next_action = NextAction(
                action="none",
                reason="boost" if first.is_boost else "charging",
            )
        elif now < first.start:
            plan.next_action = NextAction(
                action="resume",
                at=first.start,
                reason="boost" if first.is_boost else "cheap_window",
            )
        elif now_hour >= last.end:
            plan.next_action = NextAction(action="stop", at=now_hour, reason="complete")
        else:
            plan.next_action = NextAction(action="stop", at=now_hour, reason="gap")

    # Continuous usage: when the car is currently away, tell when it returns.
    if usage_enabled and away_minutes > 0:
        tz = usage_timezone if usage_timezone is not None else timezone.utc
        if _usage_is_away(now, tz, usage_days, away_start_min, away_end_min):
            until = usage_next.strftime("%H:%M") if usage_next is not None else ""
            prefix = f"Borta t.o.m. {until}" if until else "Borta"
            plan.summary = f"{prefix} — {plan.summary}" if plan.summary else prefix

    # Assumed level: make the guess visible in the state itself, next to the
    # "Borta t.o.m." prefix above. Uses the starting soc_now (not `soc`,
    # which the greedy walk mutates).
    if soc_source == "assumed" and soc_now is not None:
        prefix = f"Antagen {soc_now:.0f} %"
        plan.summary = f"{prefix} — {plan.summary}" if plan.summary else prefix

    # Live + a detached car: nothing may be executed, but the plan is still
    # information — keep the sessions/calendar and only neutralise the action.
    # The write gate itself lives in the dispatcher (``_maybe_act``).
    if mode == _MODE_LIVE and not connected:
        plan.next_action = NextAction(action="none", reason="disconnected")
        prefix = "Ej inkopplad"
        plan.summary = f"{prefix} — {plan.summary}" if plan.summary else prefix

    return plan


# ---------------------------------------------------------------------------
# Plug-in guard (Live)
# ---------------------------------------------------------------------------
#
# Charging intent — who is charging and why — is NOT observable from HA. The
# only robust discriminator is *time*: the car normally auto-starts within
# seconds of the cable going in, while a user pressing "start" does so later
# ("you know better"). The guard therefore works like this:
#
# - A plug-in edge (not plugged -> plugged) starts a grace window
#   (``grace_seconds``). Charging that *appears* inside the window, outside
#   any planned session, is treated as the car's auto-start and stopped
#   until it sticks: the first stop attempt is sent unconditionally (never
#   gated on the car's own charge switch — cloud lag may still have it
#   reading "off" while the car is actually charging), and ``stop_pending``
#   carries a retry deadline across evaluations while the box still shows
#   a charge. Retries end once the charge is gone or the retry window
#   (``stop_retry_seconds``) expires.
# - Charging that appears *after* the window, outside any planned session,
#   is treated as a manual user start: ``manual_override`` is set and the
#   integration backs off entirely (no ``stop``) until charging stops or the
#   cable is unplugged (whichever comes first). Clearing ``manual_override``
#   hands control back to the plan. A charge that ran *inside* a planned
#   session is never mistaken for manual: ``plan_charge`` remembers that the
#   episode was covered by the plan, so the session's own stop still goes
#   out when the window closes instead of being classified as a manual start.
# - Charging inside a planned session is never touched.
# - On the very first observation (the coordinator has no previous state,
#   e.g. right after an HA restart) nothing is ever issued — an ongoing,
#   possibly manual, charge must never be killed blindly.
# - A transient ``unknown``/``unavailable`` read keeps the last known state
#   (the coordinator never feeds it into the step), so a later plug-in edge
#   is still detected instead of being swallowed as "first observation".


@dataclass
class ConnectionGuard:
    """Live plug-in guard state, carried across recomputes by the coordinator."""

    prev_mode_state: Optional[str] = None  # last seen raw charger-mode value
    prev_plugged: Optional[bool] = None  # last known box-derived plugged state
    plug_in_at: Optional[datetime] = None  # start of the current grace window
    manual_override: bool = False  # user runs the show until stop/unplug
    # Retry deadline for a stop that has not stuck yet: set the first time
    # the guard wants a stop, shelters the guard from a concurrent switch
    # evaluation, and expires on its own (``None`` once a recompute sees
    # the charge gone, or past the deadline).
    stop_pending: Optional[datetime] = None
    # True while the current charging episode has been covered by a planned
    # session without manual intent: an ongoing charge first seen inside a
    # session (or started by the plan itself) keeps being the plan's charge
    # when the window closes, so the session's own stop — not a manual
    # classification — still goes out. Cleared when charging ends, the
    # cable is unplugged, or a fresh plug-in starts a new episode.
    plan_charge: bool = False


@dataclass
class ConnectionGuardStep:
    """One guard evaluation: action + the state the coordinator must keep."""

    action: str  # GUARD_NONE | GUARD_STOP
    plugged: Optional[bool]  # effective box-derived plugged state after this step
    plug_in_at: Optional[datetime] = None
    manual_override: bool = False
    # Retry deadline for a stop that has not stuck yet: set the first time
    # the guard wants a stop, shelters the guard from a concurrent switch
    # evaluation, and expires on its own (``None`` once a recompute sees
    # the charge gone, or past the deadline).
    stop_pending: Optional[datetime] = None
    # Carried plan-cover memory for the current charging episode (see
    # ``ConnectionGuard.plan_charge``): True while the ongoing charge first
    # ran inside a planned session without manual intent, so the coordinator
    # keeps it across evaluations until the charge ends or the cable is out.
    plan_charge: bool = False


def connection_guard_step(
    *,
    mode_state: Optional[str],
    prev_mode_state: Optional[str],
    now: datetime,
    in_session: bool,
    plug_in_at: Optional[datetime],
    manual_override: bool,
    grace_seconds: float = PLUG_IN_GRACE_SECONDS,
    plugged_now: Optional[bool] = None,
    prev_plugged: Optional[bool] = None,
    stop_pending: Optional[datetime] = None,
    stop_retry_seconds: float = STOP_RETRY_SECONDS,
    plan_charge: bool = False,
) -> ConnectionGuardStep:
    """Decide whether to stop an out-of-window charge.

    ``mode_state`` is the canonical charger-box state (``sensor.*_charger_mode``):
    the box is the guard's sole source, so it is always present here (the
    coordinator keeps its last known state instead of feeding a read gap).
    A ``None`` here behaves exactly like the very first observation: set a
    baseline, never act. ``in_session`` is True while a planned session
    covers the current moment. Never issues ``GUARD_STOP`` for charging that
    is already covered by the plan.

    ``plugged_now`` is the effective box-derived plugged state and
    ``prev_plugged`` its last known value; when a reading is missing the step
    derives them from the box states instead, so plug-in edges survive gaps.

    ``stop_pending`` is the retry deadline the coordinator keeps while a
    stop has not stuck yet (the box still shows a charge after a stop
    attempt): while it is alive the stop keeps being re-issued, even past
    the grace window — a rejected command or a cloud-lagged charge switch
    must not silently turn an auto-start into an "untouchable" one.

    ``plan_charge`` is the coordinator-carried memory of whether the current
    charging episode has run inside a planned session without manual intent
    (see ``ConnectionGuard.plan_charge``): a charge the plan itself is
    driving (or that first appeared inside the window) is still the plan's
    charge when the session ends, so it is stopped — never classified as a
    manual user start the way a charge that *appeared* outside the window
    and the grace gap is.
    """
    sensor_plugged = mode_state in PLUGGED_STATES if mode_state else None
    plugged = plugged_now if plugged_now is not None else sensor_plugged
    charging = bool(mode_state) and mode_state in CHARGING_STATES

    # Previous effective plugged state: prefer the carried bool, else derive
    # it from the previous box state.
    if prev_plugged is not None:
        prev: Optional[bool] = prev_plugged
    elif prev_mode_state is None:
        prev = None
    else:
        prev = prev_mode_state in PLUGGED_STATES

    if plugged is None:
        # Nothing known right now — keep the baseline, never act. The retry
        # stays armed so a charge hiding behind the gap is still stopped as
        # soon as the box reports again.
        return ConnectionGuardStep(
            GUARD_NONE, prev, None, False, stop_pending, plan_charge
        )

    if prev is None:
        # First effective observation: baseline, never act.
        return ConnectionGuardStep(
            GUARD_NONE, plugged, None, False, None, False
        )

    if not plugged:
        # Cable out — control returns to the plan.
        return ConnectionGuardStep(GUARD_NONE, False, None, False, None, False)

    if prev is False:
        # Plug-in edge: restart the grace window, hand control to the plan.
        # A pending stop from a previous episode never survives a fresh
        # plug-in: the new edge arms its own deadline on the first stop.
        plug_in_at = now
        manual_override = False
        stop_pending = None
        plan_charge = False

    effective_grace = grace_seconds if grace_seconds > 0 else 0.0
    within_grace = plug_in_at is not None and (
        now - plug_in_at
    ).total_seconds() <= effective_grace
    # A pending stop keeps the guard armed: while the retry deadline is
    # alive it extends the grace gap, so a rejected command or a
    # cloud-lagged charge switch never turns an auto-start into an
    # "untouchable" charge. Nothing re-arms it once it is gone.
    if stop_pending is not None and now > stop_pending:
        stop_pending = None
    keep_pending = stop_pending is not None

    if not charging:
        if manual_override:
            # The manual charge was stopped — the plan takes over again.
            manual_override = False
        # A charge that has ended is over no matter who drove it: plan-cover
        # memory dies with it, so a later user start in the same episode is
        # still judged on its own (a fresh manual start keeps manual intent).
        return ConnectionGuardStep(
            GUARD_NONE, True, plug_in_at, manual_override, stop_pending, False
        )

    if in_session and not manual_override:
        # A charge running inside a planned session without manual intent is
        # the plan's own episode from now on — remember it, so the session's
        # own stop still goes out when the window closes instead of being
        # misread as a manual start. A manual charge that happens to span
        # the whole session keeps its manual flag (never overwritten here)
        # and stays the user's until it stops.
        plan_charge = True
        return ConnectionGuardStep(
            GUARD_NONE, True, plug_in_at, manual_override, stop_pending, True
        )

    if in_session or manual_override:
        # Inside a planned session, or the user runs the show: hands off.
        return ConnectionGuardStep(
            GUARD_NONE, True, plug_in_at, manual_override, stop_pending,
            plan_charge,
        )

    if within_grace or keep_pending:
        # Auto-start after plug-in: stop it. The first time the guard wants
        # a stop in this episode the retry deadline is armed; it is then
        # carried forward unchanged (never renewed) so retries genuinely
        # end once the window expires (``now > stop_pending`` above).
        if stop_pending is None:
            retry_window = stop_retry_seconds if stop_retry_seconds > 0 else 0.0
            stop_pending = now + timedelta(seconds=retry_window)
        return ConnectionGuardStep(
            GUARD_STOP, True, plug_in_at, False, stop_pending, plan_charge
        )

    if plan_charge:
        # The session just closed on a charge the plan itself drove (or that
        # first appeared inside the window): stop it like the plan wants —
        # never classify it as a manual start. The stop arms the same retry
        # deadline as an auto-start stop, so a stubborn session charge keeps
        # being re-issued on the coordinator's retry beat.
        if stop_pending is None:
            retry_window = stop_retry_seconds if stop_retry_seconds > 0 else 0.0
            stop_pending = now + timedelta(seconds=retry_window)
        return ConnectionGuardStep(
            GUARD_STOP, True, plug_in_at, False, stop_pending, plan_charge
        )

    # Charging appeared long after plug-in: the user started it manually.
    return ConnectionGuardStep(
        GUARD_NONE, True, plug_in_at, True, None, plan_charge
    )


def connection_guard_reset_on_mode() -> ConnectionGuard:
    """Fresh guard state when the operating mode changes (stale intent dies)."""
    return ConnectionGuard()


def max_soc_reached(plan: Plan) -> bool:
    """True when the plan's battery level has reached the normal cap.

    The weekly 100 % boost deliberately charges *past* ``max_soc`` on its own
    window, so a scheduled boost is excluded: it is the plan's own intent,
    not out-of-window charging. Belt-and-braces alongside the plan builder,
    which already emits ``stop``/``complete`` here — the dispatcher must
    never ``resume`` against this.
    """
    if plan is None or plan.soc_now is None or not isfinite(plan.soc_now):
        return False
    if plan.boost_scheduled:
        return False
    return plan.soc_now >= plan.max_soc - 1e-9


def pending_resume_at(plan: Plan) -> Optional[datetime]:
    """Earliest moment the dispatcher may ``resume`` charging.

    ``None`` when there is no scheduled ``resume`` (plan wants ``stop`` or
    ``none``). The planner annotates ``resume`` with the future session's
    start (``next_action.at``); the dispatcher must not act before it —
    otherwise it would undo a plug-in stop (or start charging early).
    """
    if plan is None or plan.next_action is None:
        return None
    if plan.next_action.action != "resume" or plan.next_action.at is None:
        return None
    return plan.next_action.at


def wants_charging(plan: Plan) -> bool:
    """True when the dispatcher should make sure charging is ON.

    The planner expresses "charge now" in two ways: ``resume`` (the next
    session still lies ahead) and ``none`` with reason ``charging``/``boost``
    (``now`` is already inside the first planned session). The dispatcher
    must act on both: a ``resume`` flips to ``none`` the very instant the
    session starts, so listening only for ``resume`` can never start a
    charge on schedule. ``connected``/``manual_override`` gating still lives
    in the dispatcher — this is only the plan's own intent.
    """
    if plan is None or plan.next_action is None:
        return False
    action = plan.next_action.action
    if action == "resume":
        return True
    return action == "none" and plan.next_action.reason in ("charging", "boost")


def session_boundaries(plan: Plan) -> list[datetime]:
    """Starts/ends of planned sessions still in the future (action timers)."""
    if plan is None or not plan.sessions:
        return []
    now = plan.updated
    instants: list[datetime] = []
    for sess in plan.sessions:
        for instant in (sess.start, sess.end):
            if instant is not None and (now is None or instant > now):
                instants.append(instant)
    return instants


def planned_hours(sessions: list[ChargingSession]) -> list[dict]:
    """Flatten planned sessions into per-hour chart points.

    One entry per selected hour, compact: ``{"s": <unix epoch seconds>,
    "p": <price/kWh>, "kw": <charging power kW>, "b": <1 if boost else 0>}``.
    Uses the same ``{"s", "p"}`` shape as the spot-price forecast sensor so
    any chart card (ApexCharts, a custom card, ...) can plot the plan over
    time — including future hours — straight from the sensor attributes.
    """
    out: list[dict] = []
    for sess in sessions:
        for hour in sess.hours:
            start = hour.get("start")
            out.append(
                {
                    "s": int(start.timestamp()) if start is not None else 0,
                    "p": hour.get("price_kwh", 0.0),
                    "kw": sess.power_kw,
                    "b": 1 if sess.is_boost else 0,
                }
            )
    return sorted(out, key=lambda pt: pt["s"])


# ---------------------------------------------------------------------------
# Charging statistics — energy, cost and savings (no HA imports)
#
# These are pure accumulators used by the coordinator for both the simulated
# Plan-mode ledger and the measured Live-mode ledger. The coordinator decides
# *when* to accrue (which planned hours passed / how much the energy sensor
# measured); this module only does the math.
# ---------------------------------------------------------------------------


@dataclass
class ChargingStats:
    """Accumulated charging statistics for one mode (plan / live).

    ``cost`` is what was paid (or would have been paid): the sum of
    ``price_kwh * kwh`` over every accrued charging hour. ``cost_at_ref`` is
    what the same energy would have cost at the *reference* price (the
    day's average) — the difference is ``saved``. ``sessions`` counts separate
    charging windows (plan-mode test runs / live charging sessions), not
    individual accrual events.
    """

    kwh: float = 0.0
    cost: float = 0.0
    cost_at_ref: float = 0.0
    sessions: int = 0
    first_at: Optional[datetime] = None
    last_at: Optional[datetime] = None

    @property
    def avg_price_kwh(self) -> Optional[float]:
        """Energy-weighted average price paid (currency per kWh)."""
        if self.kwh <= 1e-9:
            return None
        return self.cost / self.kwh

    @property
    def saved(self) -> Optional[float]:
        """Money saved versus the reference price (negative = lost)."""
        if self.kwh <= 1e-9:
            return None
        return self.cost_at_ref - self.cost


def accrue_charging(
    stats: ChargingStats,
    kwh: float,
    price_kwh: float,
    ref_price_kwh: float,
    at: Optional[datetime] = None,
) -> ChargingStats:
    """Return a new ``ChargingStats`` with ``kwh`` accrued at the given prices.

    ``price_kwh`` is what was (or would have been) paid per kWh,
    ``ref_price_kwh`` the reference the savings are measured against. Negative
    ``kwh`` is ignored — energy is never un-accrued. ``at`` marks the accrual
    timestamp (first/last are kept for display).
    """
    if kwh <= 0:
        return stats
    return ChargingStats(
        kwh=stats.kwh + kwh,
        cost=stats.cost + kwh * price_kwh,
        cost_at_ref=stats.cost_at_ref + kwh * ref_price_kwh,
        sessions=stats.sessions,
        first_at=stats.first_at if stats.first_at is not None else at,
        last_at=at,
    )


def start_stat_session(stats: ChargingStats) -> ChargingStats:
    """Mark a new charging window (increments the session counter)."""
    return ChargingStats(
        kwh=stats.kwh,
        cost=stats.cost,
        cost_at_ref=stats.cost_at_ref,
        sessions=stats.sessions + 1,
        first_at=stats.first_at,
        last_at=stats.last_at,
    )


def reference_price_kwh(
    day_prices: list[DayPrice],
    at: datetime,
    fallback: Optional[float] = None,
    local_tz: Optional[tzinfo] = None,
) -> Optional[float]:
    """Day-average reference price for ``at`` (best-effort).

    Looks the forecast sensor's ``days`` attribute up by date; ``local_tz``
    (the HA timezone) determines which date an instantaneous ``at`` belongs to.
    Falls back to ``fallback`` (e.g. the mean of all forecast prices) when the
    day is missing.
    """
    local = at.astimezone(local_tz) if local_tz is not None else at
    day_str = local.strftime("%Y-%m-%d")
    for day in day_prices:
        if day.date == day_str and day.avg_kwh is not None:
            return day.avg_kwh
    return fallback


def price_at(price_hours: list[PriceHour], at: datetime) -> Optional[float]:
    """Price per kWh of the forecast hour containing ``at``.

    The price sensor's hours sit on the hour, so the returned price applies to
    the whole clock hour. Returns ``None`` when the hour is outside the
    forecast (e.g. after a long outage).
    """
    hour_start = floor_hour(at)
    for hour in price_hours:
        if hour.start == hour_start:
            return hour.price_kwh
    return None


def hour_key(dt: datetime) -> str:
    """Stable UTC string key identifying an hourly charging slot."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")


def _parse_optional_dt(value: Any) -> Optional[datetime]:
    """Best-effort parse of an ISO timestamp to an aware datetime."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def accrue_plan_hours(
    stats: ChargingStats,
    sessions: list[ChargingSession],
    now: datetime,
    day_prices: list[DayPrice],
    fallback_ref: Optional[float],
    accrued_hours: set,
    partial_hours: dict,
    local_tz: Optional[tzinfo] = None,
) -> ChargingStats:
    """Accrue the plan's elapsed hours into ``stats`` (Plan-mode simulation).

    Fully-past planned hours are accrued whole (``power_kw * duration``);
    the currently ongoing hour is accrued minute-precise through
    ``partial_hours`` (``{"until": <ISO>, "price": ..., "power": ...}`` per
    hourly key) so the simulated total grows in real time. Hour keys in
    ``accrued_hours`` are never accrued twice, which keeps the totals stable
    across recomputes and restarts.

    ``accrued_hours`` and ``partial_hours`` are updated in place; a new
    ``ChargingStats`` is returned (or the same instance when nothing accrued).
    """
    ongoing_keys = set()
    for sess in sessions:
        power = sess.power_kw or 0.0
        for hour in sess.hours:
            start: datetime = hour["start"]
            duration = float(hour.get("duration_hours", 1.0))
            end = start + timedelta(hours=duration)
            key = hour_key(start)
            price = float(hour["price_kwh"])
            if end <= now:
                # Fully-past hour.
                if key in accrued_hours:
                    continue
                partial = partial_hours.pop(key, None)
                if partial is not None:
                    # Close the minute-precise track: accrue the remainder.
                    until = _parse_optional_dt(partial.get("until"))
                    price = float(partial.get("price", price))
                    power = float(partial.get("power", power))
                    if until is not None and until < end:
                        kwh = power * ((end - until).total_seconds() / 3600.0)
                        if kwh > 1e-9:
                            ref = reference_price_kwh(
                                day_prices, until, fallback_ref, local_tz
                            )
                            stats = accrue_charging(stats, kwh, price, ref or 0.0, at=until)
                else:
                    kwh = power * duration
                    if kwh > 1e-9:
                        ref = reference_price_kwh(
                            day_prices, start, fallback_ref, local_tz
                        )
                        stats = accrue_charging(stats, kwh, price, ref or 0.0, at=start)
                accrued_hours.add(key)
            elif start <= now < end:
                # Ongoing hour: accrue minute-precise up to now.
                ongoing_keys.add(key)
                partial = partial_hours.get(key)
                accrue_from = start
                if partial is not None:
                    parsed = _parse_optional_dt(partial.get("until"))
                    if parsed is not None and parsed > accrue_from:
                        accrue_from = parsed
                    price = float(partial.get("price", price))
                    power = float(partial.get("power", power))
                if now > accrue_from:
                    kwh = power * ((now - accrue_from).total_seconds() / 3600.0)
                    if kwh > 1e-9:
                        ref = reference_price_kwh(
                            day_prices, accrue_from, fallback_ref, local_tz
                        )
                        stats = accrue_charging(stats, kwh, price, ref or 0.0, at=accrue_from)
                partial_hours[key] = {
                    "until": now.isoformat(),
                    "price": price,
                    "power": power,
                }

    # Hours that vanished from the plan mid-window: stop at the last accrued
    # point (the simulation reports what the plan intended at the time).
    for key in [k for k in partial_hours if k not in ongoing_keys]:
        partial_hours.pop(key, None)
    return stats


def stats_to_dict(stats: ChargingStats) -> dict:
    """Serialise a ``ChargingStats`` for the HA storage helper."""
    return {
        "kwh": stats.kwh,
        "cost": stats.cost,
        "cost_at_ref": stats.cost_at_ref,
        "sessions": stats.sessions,
        "first_at": stats.first_at.isoformat() if stats.first_at else None,
        "last_at": stats.last_at.isoformat() if stats.last_at else None,
    }


def stats_from_dict(data: Optional[dict]) -> ChargingStats:
    """Rebuild a ``ChargingStats`` from ``stats_to_dict`` output (or ``None``)."""
    if not isinstance(data, dict):
        return ChargingStats()

    def _ts(value: Any) -> Optional[datetime]:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    return ChargingStats(
        kwh=float(data.get("kwh") or 0.0),
        cost=float(data.get("cost") or 0.0),
        cost_at_ref=float(data.get("cost_at_ref") or 0.0),
        sessions=int(data.get("sessions") or 0),
        first_at=_ts(data.get("first_at")),
        last_at=_ts(data.get("last_at")),
    )


# ---------------------------------------------------------------------------
# Daily consumption learner (SOC drops -> %/day)
# ---------------------------------------------------------------------------


@dataclass
class ConsumptionLearner:
    """Learns the average daily battery use (SOC %/day) from SOC readings."""

    last_soc: Optional[float] = None
    last_at: Optional[datetime] = None
    days: dict[str, float] = field(default_factory=dict)  # ISO date -> drop (SOC %)


def _distribute_drop(
    days: dict[str, float],
    start: datetime,
    end: datetime,
    drop: float,
    tz: tzinfo,
) -> None:
    """Split ``drop`` over the local calendar days spanned by ``[start, end)``.

    Each local day gets a share proportional to the seconds of the interval
    that fall on it, so an overnight drop is split at local midnight.
    """
    if drop <= 0 or end <= start:
        return
    total = (end - start).total_seconds()
    if total <= 0:
        return
    cursor = start.astimezone(tz)
    end_local = end.astimezone(tz)
    while cursor < end_local:
        next_midnight = (
            cursor.replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1)
        )
        seg_end = min(next_midnight, end_local)
        seg = (seg_end - cursor).total_seconds()
        if seg > 0:
            key = cursor.date().isoformat()
            days[key] = days.get(key, 0.0) + drop * seg / total
        cursor = seg_end


def _trim_consumption_days(
    days: dict[str, float], tz: tzinfo, keep_days: int = 28
) -> None:
    """Keep only the most recent ``keep_days`` day keys (ISO dates sort)."""
    if len(days) <= keep_days:
        return
    for key in sorted(days)[:-keep_days]:
        del days[key]


def observe_consumption(
    learner: ConsumptionLearner,
    soc: float,
    at: datetime,
    tz: tzinfo,
    *,
    min_drop: float = 0.25,
    max_gap_hours: float = 48.0,
) -> ConsumptionLearner:
    """Feed one SOC reading into the learner and return it.

    A positive drop (previous SOC above the new one) is spread over the local
    calendar days it spans. Rising readings (charging, noise) only move the
    anchor. A gap longer than ``max_gap_hours`` resets the anchor without
    recording — the drop over an unknown stretch is not attributable.
    """
    if learner.last_soc is None or learner.last_at is None:
        learner.last_soc = soc
        learner.last_at = at
        return learner
    if at <= learner.last_at:
        learner.last_soc = soc
        learner.last_at = at
        return learner
    gap_h = (at - learner.last_at).total_seconds() / 3600.0
    if gap_h > max_gap_hours:
        learner.last_soc = soc
        learner.last_at = at
        return learner
    drop = max(0.0, learner.last_soc - soc)
    if drop >= min_drop:
        _distribute_drop(learner.days, learner.last_at, at, drop, tz)
    learner.last_soc = soc
    learner.last_at = at
    _trim_consumption_days(learner.days, tz)
    return learner


def learned_daily_consumption(
    learner: ConsumptionLearner,
    *,
    window_days: int = 14,
    min_days: int = 3,
) -> Optional[float]:
    """Mean daily drop (SOC %/day) over the last ``window_days`` days.

    ``None`` until at least ``min_days`` distinct days have been observed.
    """
    keys = sorted(learner.days)[-window_days:]
    if len(keys) < min_days:
        return None
    value = mean(learner.days[k] for k in keys)
    return max(0.0, min(100.0, value))


def consumption_learner_to_dict(learner: ConsumptionLearner) -> dict:
    """Serialise a ``ConsumptionLearner`` for the HA storage helper."""
    return {
        "last_soc": learner.last_soc,
        "last_at": learner.last_at.isoformat() if learner.last_at else None,
        "days": dict(learner.days),
    }


def consumption_learner_from_dict(data: Optional[dict]) -> ConsumptionLearner:
    """Rebuild a ``ConsumptionLearner`` from ``consumption_learner_to_dict``."""
    learner = ConsumptionLearner()
    if not isinstance(data, dict):
        return learner
    last_soc = data.get("last_soc")
    if isinstance(last_soc, (int, float)) and 0 <= last_soc <= 100:
        learner.last_soc = float(last_soc)
    last_at = data.get("last_at")
    if last_at:
        try:
            parsed = datetime.fromisoformat(str(last_at))
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            learner.last_at = parsed
    days = data.get("days")
    if isinstance(days, dict):
        for key, value in days.items():
            try:
                drop = float(value)
            except (TypeError, ValueError):
                continue
            if isfinite(drop) and drop >= 0:
                learner.days[str(key)] = drop
    return learner


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_summary(
    sessions: list[ChargingSession],
    currency: str,
    local_tz: Optional[tzinfo] = None,
) -> str:
    """Short human-readable state text.

    Parameters
    ----------
    sessions
        Planned charging sessions (timestamps in UTC).
    currency
        Currency symbol for display.
    local_tz
        Timezone to convert session times into for display.  When ``None``
        (or omitted) the raw UTC timestamps are used, keeping existing
        callers unchanged.
    """
    if not sessions:
        return "Ingen plan"

    parts: list[str] = []
    for s in sessions[:2]:
        start_dt = s.start if local_tz is None else s.start.astimezone(local_tz)
        end_dt = s.end if local_tz is None else s.end.astimezone(local_tz)
        start_local = start_dt.strftime("%H:%M")
        end_local = end_dt.strftime("%H:%M")
        if s.is_boost:
            day = start_dt.strftime("%a %d/%m")
            parts.append(
                f"100 %-laddning {day} {start_local}-{end_local} "
                f"({s.power_kw:.0f} kW, {s.avg_price_kwh:.2f} {currency}/kWh)"
            )
        else:
            parts.append(
                f"Laddning {start_local}-{end_local} "
                f"({s.power_kw:.0f} kW, {s.avg_price_kwh:.2f} {currency}/kWh)"
            )
    if len(sessions) > 2:
        parts.append(f"+{len(sessions) - 2} till")
    return " / ".join(parts)


# ---------------------------------------------------------------------------
# Continuous usage ("away-window") helpers
# ---------------------------------------------------------------------------


def _usage_day_applies(usage_days: str, local_dt: datetime) -> bool:
    """True when the away-window applies on the day of ``local_dt``."""
    return usage_days == "all_days" or local_dt.weekday() < 5


def _usage_away_fraction(
    minutes_of_day: int, away_start_min: int, away_end_min: int
) -> float:
    """Fraction of the hour starting at ``minutes_of_day`` that the car is away.

    The away window is ``[away_start, away_end)`` and may cross midnight
    (e.g. away 22:00→06:00, or the common day window 07:00→17:00).
    """
    if away_start_min == away_end_min:
        return 0.0
    if away_start_min < away_end_min:
        intervals = [(away_start_min, away_end_min)]
    else:
        intervals = [(away_start_min, 24 * 60), (0, away_end_min)]
    total = 0.0
    for a, b in intervals:
        total += max(0.0, min(minutes_of_day + 60, b) - max(minutes_of_day, a))
    return total / 60.0


def _usage_is_away(
    now: datetime,
    tz: tzinfo,
    usage_days: str,
    away_start_min: int,
    away_end_min: int,
) -> bool:
    """True when ``now`` falls inside the away-window on an applicable day."""
    local = now.astimezone(tz)
    if not _usage_day_applies(usage_days, local):
        return False
    if away_start_min == away_end_min:
        return False
    minutes_of_day = local.hour * 60 + local.minute
    if away_start_min < away_end_min:
        return away_start_min <= minutes_of_day < away_end_min
    return minutes_of_day >= away_start_min or minutes_of_day < away_end_min


def _usage_next_transition(
    now: datetime,
    tz: tzinfo,
    usage_days: str,
    away_start_min: int,
    away_end_min: int,
) -> Optional[datetime]:
    """Next moment (leave or return) the away-window state changes, or ``None``.

    Used by the coordinator to recompute exactly at the transition.
    """
    local_now = now.astimezone(tz)
    candidates: list[datetime] = []
    for offset in range(14):
        day = local_now + timedelta(days=offset)
        if not _usage_day_applies(usage_days, day):
            continue
        for minutes in (away_start_min, away_end_min):
            candidate = day.replace(
                hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0
            )
            if candidate > now:
                candidates.append(candidate)
    return min(candidates) if candidates else None


def _away_minutes_between(
    start: datetime,
    end: datetime,
    tz: tzinfo,
    usage_days: str,
    away_start_min: int,
    away_end_min: int,
) -> float:
    """Away-minutes spent in ``[start, end)`` across days and midnight.

    Mirrors the away-window the forecast drain model uses (day-filtered
    ``[away_start, away_end)``, which may cross midnight). Pure — the
    projection of a stale SOC reading forward through a commuting gap.
    """
    if end <= start or away_start_min == away_end_min:
        return 0.0
    if away_start_min < away_end_min:
        spans = [(away_start_min, away_end_min)]
    else:
        spans = [(away_start_min, 24 * 60), (0, away_end_min)]
    local_start = start.astimezone(tz)
    local_end = end.astimezone(tz)
    total = 0.0
    day = local_start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < local_end:
        if _usage_day_applies(usage_days, day):
            for a_min, b_min in spans:
                span_start = day + timedelta(minutes=a_min)
                span_end = day + timedelta(minutes=b_min)
                lo = max(span_start, local_start)
                hi = min(span_end, local_end)
                if hi > lo:
                    total += (hi - lo).total_seconds() / 60.0
        day += timedelta(days=1)
    return total


def project_soc(
    last_soc: float,
    last_seen: datetime,
    now: datetime,
    *,
    usage_enabled: bool = False,
    usage_days: str = "weekdays",
    usage_away_start: str = "",
    usage_away_end: str = "",
    daily_consumption_pct: float = 0.0,
    usage_timezone: Optional[tzinfo] = None,
) -> float:
    """Project a stale SOC reading forward to ``now``.

    Subtracts the modelled drain accrued between ``last_seen`` and ``now``
    (the daily consumption spread over the away-minutes — the same model the
    forecast uses). Without a usable away-window the reading is returned
    unchanged. Clamped at 0; charging while home cannot raise the reading, so
    the projection never exceeds ``last_soc``.
    """
    soc = max(0.0, last_soc)
    if now <= last_seen or daily_consumption_pct <= 0:
        return soc
    away_start = _parse_time_of_day(usage_away_start)
    away_end = _parse_time_of_day(usage_away_end)
    if not usage_enabled or away_start is None or away_end is None:
        return soc
    away_start_min = away_start[0] * 60 + away_start[1]
    away_end_min = away_end[0] * 60 + away_end[1]
    if away_start_min == away_end_min:
        return soc
    tz = usage_timezone if usage_timezone is not None else timezone.utc
    # Same divisor the forecast drain model uses (see compute_plan) — mirrored
    # on purpose so the projected start and the forecast drain agree exactly.
    away_minutes = (away_start_min - away_end_min) % (24 * 60)
    if away_minutes <= 0:
        return soc
    drain_per_min = max(0.0, daily_consumption_pct) / away_minutes  # SOC %/min
    elapsed = _away_minutes_between(
        last_seen, now, tz, usage_days, away_start_min, away_end_min
    )
    return max(0.0, soc - drain_per_min * elapsed)