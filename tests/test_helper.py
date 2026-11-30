"""Unit tests for the pure logic in helper.py.

Run with pytest (preferred) or directly:  python3 tests/test_helper.py
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "custom_components",
        "smart_charging",
    ),
)

import helper  # noqa: E402

UTC = timezone.utc
EPSILON = 1e-6
BASE = datetime(2026, 9, 17, 0, 0, tzinfo=UTC)  # a Thursday
RATE = 100.0 * 11.0 / 77.0  # SOC % per hour at 11 kW on a 77 kWh battery


def _pts(pairs: list[tuple[float, float]]) -> list[helper.PriceHour]:
    """Build PriceHours from (hour-offset, price) pairs relative to BASE."""
    return [helper.PriceHour(BASE + timedelta(hours=h), p) for h, p in pairs]


def _now(hour: float = 0) -> datetime:
    hours = int(hour)
    mins = int((hour % 1) * 60)
    return datetime(2026, 9, 17, hours, mins, tzinfo=UTC)


def _midnight_next_day() -> datetime:
    """Next-day midnight relative to ``_now()`` (for session-close scenarios)."""
    return _now(0) + timedelta(days=1)


def _day_night_prices(
    days: int = 14,
    night: float = 0.8,
    day: float = 1.4,
    override: dict | None = None,
) -> list[helper.PriceHour]:
    """Night (22:00-06:00) / day price rhythm; optional {index: price}."""
    pts: list[tuple[int, float]] = []
    for d in range(days):
        for hh in range(24):
            is_night = hh >= 22 or hh <= 5
            pts.append((d * 24 + hh, night if is_night else day))
    if override:
        for idx, price in override.items():
            pts[idx] = (idx, price)
    return _pts(pts)


def _cp(**kw) -> helper.Plan:
    """compute_plan with practical defaults, overridable per test."""
    defaults = dict(
        price_hours=_pts([]),
        day_prices=None,
        connected=True,
        mode=helper._MODE_PLAN,
        soc_now=50.0,
        min_soc=20.0,
        max_soc=80.0,
        daily_consumption_pct=0.0,
        charger_max_kw=11.0,
        battery_capacity_kwh=77.0,
        weekly_full_charge=False,
        last_full_charge=None,
        min_days_between_full=5.0,
        max_days_between_full=0.0,
        now=_now(0),
        currency="SEK",
    )
    defaults.update(kw)
    return helper.compute_plan(**defaults)


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


def test_off_mode_returns_empty_plan():
    plan = _cp(mode=helper._MODE_OFF)
    assert plan.sessions == []
    assert plan.next_action.action == "none"
    assert plan.next_action.reason == "off"
    assert plan.summary == "Av"


def test_disconnected_live_still_plans():
    """Live previews the plan for a detached car — only writes are gated.

    The plan is information only in every mode; protecting a detached car
    from writes is the dispatcher's job (``_maybe_act``), never the
    planner's. Sessions and the calendar are still built, but the action is
    neutralised and the missing cable stays visible in the summary.
    """
    plan = _cp(
        price_hours=_day_night_prices(days=2),
        connected=False,
        mode=helper._MODE_LIVE,
        now=_now(0),
    )
    assert plan.sessions
    assert plan.next_action.action == "none"
    assert plan.next_action.reason == "disconnected"
    assert plan.summary.startswith("Ej inkopplad —")
    assert "SEK/kWh" in plan.summary


def test_disconnected_live_inside_session_still_idle():
    """A session covering 'now' still yields no action while detached."""
    prices = _day_night_prices(days=2, override={0: 0.3})
    plan = _cp(
        price_hours=prices,
        connected=False,
        mode=helper._MODE_LIVE,
        soc_now=30.0,
        now=_now(0.5),
    )
    assert plan.sessions
    assert [s.start for s in plan.sessions][0] <= _now(0.5)
    assert plan.next_action.action == "none"
    assert plan.next_action.reason == "disconnected"


def test_connected_from_mode_state():
    """Cable-in states count as connected; gaps stay unknown (None)."""
    assert helper.connected_from_mode_state("connected_requesting") is True
    assert helper.connected_from_mode_state("connected_charging") is True
    assert helper.connected_from_mode_state("connected_finished") is True
    assert helper.connected_from_mode_state("disconnected") is False
    assert helper.connected_from_mode_state("error") is False
    assert helper.connected_from_mode_state("UNKNOWN") is None
    assert helper.connected_from_mode_state("unavailable") is None
    assert helper.connected_from_mode_state("  ") is None
    assert helper.connected_from_mode_state(None) is None


def test_disconnected_plan_mode_still_plans():
    """Planläge (test) previews the plan even without a connection.

    The plan is information only; nothing is ever written to the charger in
    Plan mode, so a detached car must not block the preview.
    """
    plan = _cp(
        price_hours=_day_night_prices(days=2),
        connected=False,
        mode=helper._MODE_PLAN,
        now=_now(0),
    )
    assert plan.sessions
    assert plan.summary != "Ej inkopplad"
    assert all(h["price_kwh"] == 0.8 for s in plan.sessions for h in s.hours)


def test_no_price_data_returns_no_data():
    plan = _cp(price_hours=[])
    assert plan.sessions == []
    assert plan.next_action.reason == "no_data"
    assert plan.summary == "Inga data"


def test_no_future_hours_returns_no_data():
    plan = _cp(price_hours=_pts([(1, 0.5), (2, 0.6)]), now=_now(12))
    assert plan.sessions == []
    assert plan.next_action.reason == "no_data"


def test_no_soc_returns_no_soc():
    plan = _cp(price_hours=_pts([(0, 0.5)]), soc_now=None)
    assert plan.summary == "Ingen SOC-data"
    assert plan.next_action.reason == "no_soc"


def test_invalid_capacity_returns_config_error():
    plan = _cp(price_hours=_pts([(0, 0.5)]), battery_capacity_kwh=0.0)
    assert plan.summary == "Felaktig konfiguration"


def test_min_soc_above_max_soc_returns_config_error():
    plan = _cp(price_hours=_pts([(0, 0.5)]), min_soc=90.0, max_soc=80.0)
    assert plan.summary == "Felaktig konfiguration"


def test_unconstrained_plans_without_window():
    plan = _cp(price_hours=_day_night_prices(days=2))
    assert plan.usage_next is None
    assert plan.sessions


# ---------------------------------------------------------------------------
# Parsing — compact hours format ({"s": epoch, "p": price})
# ---------------------------------------------------------------------------


def test_parse_price_hours_seconds():
    raw = [
        {"s": int(BASE.timestamp()), "p": 0.5},
        {"s": int((BASE + timedelta(hours=1)).timestamp()), "p": 0.9},
    ]
    out = helper.parse_price_hours(raw)
    assert [h.price_kwh for h in out] == [0.5, 0.9]
    assert out[0].start == BASE


def test_parse_price_hours_milliseconds():
    raw = [{"s": int(BASE.timestamp()) * 1000, "p": 0.4}]
    out = helper.parse_price_hours(raw)
    assert len(out) == 1
    assert abs(out[0].price_kwh - 0.4) < EPSILON
    assert out[0].start == BASE


def test_parse_price_hours_skips_bad_rows():
    raw = [
        {"s": int(BASE.timestamp()), "p": 0.3},
        {"s": "not-a-number", "p": 0.4},
        {"s": 0, "p": "bad"},
        {"p": 0.5},  # missing s
        "garbage",
    ]
    out = helper.parse_price_hours(raw)
    assert len(out) == 1
    assert out[0].price_kwh == 0.3


def test_parse_days_best_effort():
    raw = [
        {"date": "2026-09-17", "min_kwh": 0.5, "max_kwh": 1.3, "avg_kwh": 0.9},
        {"date": "2026-09-18", "min_kwh": "bad"},
    ]
    out = helper.parse_days(raw)
    assert len(out) == 2
    assert out[0].date == "2026-09-17"
    assert out[0].max_kwh == 1.3
    assert out[1].date == "2026-09-18"
    assert out[1].avg_kwh is None


# ---------------------------------------------------------------------------
# Core planning — top-up, stop at target, floor forcing
# ---------------------------------------------------------------------------


def test_cheap_top_up_reaches_target_and_stops():
    """50 % -> 80 % needs ceil(30/14.29) = 3 cheap hours, then stop at target."""
    plan = _cp(price_hours=_day_night_prices(days=2))
    assert len(plan.sessions) == 1
    sess = plan.sessions[0]
    assert sess.start == BASE
    assert sess.end == BASE + timedelta(hours=3)
    assert len(sess.hours) == 3
    assert all(h["price_kwh"] == 0.8 for h in sess.hours)
    # Derived thresholds — from the cheapest/expensive selected hours.
    assert plan.threshold_start == 0.8
    assert plan.threshold_stop == 0.8
    assert plan.summary.startswith("Laddning 00:00")
    # Now is inside the first session hour -> keep charging.
    assert plan.next_action.action == "none"
    assert plan.next_action.reason == "charging"


def test_planned_hours_flat_compact_sorted():
    """planned_hours flattens sessions into compact per-hour chart points."""
    plan = _cp(price_hours=_day_night_prices(days=2))
    hrs = helper.planned_hours(plan.sessions)
    assert len(hrs) == sum(len(s.hours) for s in plan.sessions)
    assert hrs == sorted(hrs, key=lambda pt: pt["s"])
    assert set(hrs[0]) == {"s", "p", "kw", "b"}
    assert hrs[0]["s"] == int(BASE.timestamp())
    assert hrs[0]["p"] == 0.8
    assert hrs[0]["kw"] == 11.0
    assert hrs[0]["b"] == 0


def test_no_charging_when_battery_at_target():
    plan = _cp(price_hours=_day_night_prices(days=2), soc_now=80.0)
    assert plan.sessions == []
    assert plan.summary == "Redan laddad (80 %)"
    assert plan.next_action.action == "stop"
    assert plan.next_action.reason == "complete"
    assert plan.threshold_start is None


def test_top_up_skips_expensive_hours():
    plan = _cp(price_hours=_day_night_prices(days=2))
    assert all(
        h["price_kwh"] == 0.8 for s in plan.sessions for h in s.hours
    )


def test_sessions_are_contiguous_and_sorted():
    plan = _cp(price_hours=_day_night_prices(days=2))
    starts = [s.start for s in plan.sessions]
    assert starts == sorted(starts)
    for s in plan.sessions:
        hours = [h["start"] for h in s.hours]
        assert all(
            b == a + timedelta(hours=1)
            for a, b in zip(hours, hours[1:])
        )


def test_floor_forcing_buys_expensive_hours():
    """Heavy use (80 %/day) drains the battery to the floor, so expensive
    hours must be bought to protect it — even above the auto cheap cut."""
    prices = _pts([(0, 0.5), (1, 0.5), (2, 0.5)] + [(h, 1.5) for h in range(3, 24)])
    plan = _cp(price_hours=prices, soc_now=25.0, daily_consumption_pct=80.0)
    assert plan.sessions
    expensive = [
        h["price_kwh"]
        for s in plan.sessions
        for h in s.hours
        if h["price_kwh"] > 1.3
    ]
    assert expensive, "expected forced charging during expensive hours"
    assert plan.threshold_start == 0.5
    assert plan.threshold_stop == 1.5

    # Simulate the trajectory from the plan: SOC must never drop below floor.
    selected_starts = {h["start"] for s in plan.sessions for h in s.hours}
    soc = 25.0
    min_soc_seen = soc
    for h in prices:
        if h.start in selected_starts:
            soc = min(80.0, soc + RATE)
        else:
            soc -= 80.0 / 24.0
        min_soc_seen = min(min_soc_seen, soc)
    assert min_soc_seen >= 20.0 - EPSILON


# ---------------------------------------------------------------------------
# Weekly 100 % boost
# ---------------------------------------------------------------------------

CHEAP_WINDOW = {166: 0.3, 167: 0.3, 168: 0.3, 169: 0.3, 170: 0.3, 171: 0.3}


def test_boost_scheduled_on_cheapest_window():
    """Day-6 22:00-04:00 is the cheapest stretch in the 14-day forecast."""
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
    )
    assert plan.boost_scheduled is True
    boosts = [s for s in plan.sessions if s.is_boost]
    assert len(boosts) == 1
    boost = boosts[0]
    assert boost.start == BASE + timedelta(days=6, hours=22)
    assert boost.end == BASE + timedelta(days=6, hours=28)
    assert all(h["price_kwh"] == 0.3 for h in boost.hours)
    assert round(boost.avg_price_kwh, 4) == 0.3
    # No last full charge -> eligible immediately (cooldown bound = now).
    assert plan.next_boost_after == BASE


def test_boost_not_scheduled_when_disabled():
    plan = _cp(price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW))
    assert plan.boost_scheduled is False
    assert plan.next_boost_after is None
    assert not any(s.is_boost for s in plan.sessions)


def test_boost_blocked_by_cooldown():
    """A full charge one day ago + 5-day cooldown pushes the bound past a
    short 3-day horizon, so no boost can be scheduled."""
    plan = _cp(
        price_hours=_day_night_prices(days=3),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
        last_full_charge=BASE - timedelta(days=1),
    )
    assert plan.boost_scheduled is False
    assert plan.next_boost_after == BASE + timedelta(days=4)
    assert not any(s.is_boost for s in plan.sessions)


def test_boost_eligible_again_after_cooldown():
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
        last_full_charge=BASE - timedelta(days=6),
    )
    assert plan.boost_scheduled is True
    # Bound = max(now, last_full + 5 d) = BASE (the cooldown already elapsed).
    assert plan.next_boost_after == BASE


def test_boost_deadline_none_without_last_full():
    """No last full charge -> no deadline (current floating behaviour)."""
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
    )
    assert plan.boost_deadline is None
    assert plan.boost_scheduled is True


def test_boost_deadline_set_from_last_full():
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
        last_full_charge=BASE - timedelta(days=6),
        max_days_between_full=14.0,
    )
    assert plan.boost_deadline == BASE - timedelta(days=6) + timedelta(days=14)


def test_boost_does_not_slide_past_deadline():
    """The boost must start by the deadline even when a cheaper window
    exists after it (cheap 0.3 nights at day 6, deadline at day 1)."""
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
        last_full_charge=BASE - timedelta(days=13),
        max_days_between_full=14.0,
    )
    assert plan.boost_scheduled is True
    deadline = BASE - timedelta(days=13) + timedelta(days=14)
    assert plan.boost_deadline == deadline
    boosts = [s for s in plan.sessions if s.is_boost]
    assert len(boosts) == 1
    assert boosts[0].start <= deadline
    assert boosts[0].start <= BASE + timedelta(days=1)


def test_boost_overdue_restarts_from_now():
    """An already-overdue anchor restarts the interval from now instead of
    forcing an immediate charge."""
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
        last_full_charge=BASE - timedelta(days=20),
        max_days_between_full=14.0,
    )
    assert plan.boost_scheduled is True
    assert plan.boost_deadline == BASE + timedelta(days=14)
    boosts = [s for s in plan.sessions if s.is_boost]
    assert len(boosts) == 1
    assert boosts[0].start == BASE + timedelta(days=6, hours=22)


def test_boost_max_zero_disables_deadline():
    """max_days_between_full = 0 disables the deadline entirely."""
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=60.0,
        daily_consumption_pct=15.0,
        weekly_full_charge=True,
        last_full_charge=BASE - timedelta(days=20),
        max_days_between_full=0.0,
    )
    assert plan.boost_deadline is None
    boosts = [s for s in plan.sessions if s.is_boost]
    assert len(boosts) == 1
    assert boosts[0].start == BASE + timedelta(days=6, hours=22)


# ---------------------------------------------------------------------------
# Next action & summary
# ---------------------------------------------------------------------------


def test_next_action_resume_before_first_session():
    now = BASE - timedelta(hours=2)  # 2026-09-16 22:00
    plan = _cp(price_hours=_day_night_prices(days=2), now=now)
    assert plan.next_action.action == "resume"
    assert plan.next_action.at == BASE
    assert plan.next_action.reason == "cheap_window"


def test_next_action_resume_boost_reason():
    # Day-6 08:00 — before the boost window (day-6 22:00), after all earlier
    # cheap nights, so the boost is the first scheduled session.
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        weekly_full_charge=True,
        now=BASE + timedelta(days=6, hours=8),
    )
    boosts = [s for s in plan.sessions if s.is_boost]
    assert boosts
    assert plan.sessions[0].is_boost is True
    assert plan.next_action.action == "resume"
    assert plan.next_action.reason == "boost"
    assert plan.next_action.at == boosts[0].start


def test_wants_charging_true_for_future_resume():
    now = BASE - timedelta(hours=2)  # 22:00 → first session at 00:00
    plan = _cp(price_hours=_day_night_prices(days=2), now=now)
    assert plan.next_action.action == "resume"
    assert helper.wants_charging(plan) is True


def test_wants_charging_true_inside_planned_session():
    now = BASE + timedelta(minutes=1)  # inside the 00:00–03:00 session
    plan = _cp(price_hours=_day_night_prices(days=2), now=now)
    assert plan.next_action.action == "none"
    assert plan.next_action.reason == "charging"
    assert helper.wants_charging(plan) is True


def test_wants_charging_false_for_stop_and_none_off():
    plan = _cp(mode=helper._MODE_OFF)
    assert plan.next_action.action == "none"
    assert plan.next_action.reason == "off"
    assert helper.wants_charging(plan) is False
    plan = _cp(price_hours=_day_night_prices(days=2), soc_now=85.0, max_soc=80.0)
    assert plan.next_action.action == "stop"
    assert helper.wants_charging(plan) is False
    assert helper.wants_charging(None) is False


def test_summary_shows_currency():
    plan = _cp(price_hours=_day_night_prices(days=2), currency="SEK")
    assert "SEK/kWh" in plan.summary


def test_summary_boost_marker():
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        weekly_full_charge=True,
    )
    assert "100 %-laddning" in plan.summary


def test_summary_shows_local_timezone():
    """Session UTC times are rendered in the summary in the configured timezone.

    The plan uses UTC internally; this test verifies that ``summary_timezone``
    is applied so the human-readable summary matches the local clock.
    """
    tz_plus2 = timezone(timedelta(hours=2))
    # Single cheap hour at 11:00 UTC (13:00 local +02) surrounded by expensive.
    prices = _pts([
        (10, 2.0),
        (11, 0.5),
        (12, 2.0),
        (13, 2.0),
    ])
    plan = _cp(
        price_hours=prices,
        now=_now(10),  # 10:00 UTC — just before the cheap hour
        summary_timezone=tz_plus2,
    )
    assert plan.sessions, "Expected a session to be planned"
    sess = plan.sessions[0]
    assert sess.start == BASE + timedelta(hours=11), "Session should start at 11:00 UTC"
    # Summary must show local time: 11:00 UTC → 13:00 local (+02)
    assert "13:00" in plan.summary, (
        f"Expected local time 13:00 in summary, got: {plan.summary}"
    )
    assert "11:00" not in plan.summary, (
        f"Did not expect UTC time 11:00 in summary, got: {plan.summary}"
    )


# ---------------------------------------------------------------------------
# Charging statistics (accumulators, plan-hour accrual)
# ---------------------------------------------------------------------------


def _stat_session(
    offsets: list[int],
    prices: list[float] | None = None,
    durations: list[float] | None = None,
    power: float = 11.0,
) -> helper.ChargingSession:
    """Build a ChargingSession with one hour per offset (relative to BASE)."""
    prices = prices or [0.8] * len(offsets)
    durations = durations or [1.0] * len(offsets)
    starts = [BASE + timedelta(hours=h) for h in offsets]
    hours = [
        {"start": starts[i], "price_kwh": prices[i], "duration_hours": durations[i]}
        for i in range(len(starts))
    ]
    return helper.ChargingSession(
        start=starts[0],
        end=starts[-1] + timedelta(hours=durations[-1]),
        power_kw=power,
        avg_price_kwh=round(sum(prices) / len(prices), 4),
        hours=hours,
    )


def test_stats_accrue_charging_and_derived_values():
    stats = helper.accrue_charging(helper.ChargingStats(), 11.0, 0.8, 1.0, at=BASE)
    assert stats.kwh == 11.0
    assert stats.cost == 8.8
    assert stats.cost_at_ref == 11.0
    assert stats.sessions == 0  # windows are bumped separately
    assert stats.first_at == BASE
    assert stats.last_at == BASE
    assert abs(stats.avg_price_kwh - 0.8) < EPSILON
    assert abs(stats.saved - 2.2) < EPSILON

    stats2 = helper.accrue_charging(stats, 11.0, 0.4, 1.0, at=BASE + timedelta(hours=1))
    assert stats2.kwh == 22.0
    assert abs(stats2.avg_price_kwh - 0.6) < EPSILON
    assert stats2.first_at == BASE  # first accrual is sticky
    assert stats2.last_at == BASE + timedelta(hours=1)


def test_stats_accrue_ignores_non_positive_energy():
    stats = helper.accrue_charging(helper.ChargingStats(), 5.0, 0.8, 1.0)
    unchanged = helper.accrue_charging(stats, 0.0, 0.8, 1.0)
    assert unchanged is stats
    assert helper.accrue_charging(stats, -2.0, 0.8, 1.0) is stats


def test_stats_empty_derived_values_are_none():
    empty = helper.ChargingStats()
    assert empty.avg_price_kwh is None
    assert empty.saved is None


def test_start_stat_session_bumps_counter_without_energy():
    stats = helper.start_stat_session(helper.ChargingStats())
    assert stats.sessions == 1 and stats.kwh == 0.0
    stats = helper.accrue_charging(stats, 11.0, 0.8, 1.0)
    stats = helper.start_stat_session(stats)
    assert stats.sessions == 2 and stats.kwh == 11.0


def test_reference_price_kwh_day_lookup_and_fallback():
    days = [helper.DayPrice("2026-09-17", 0.5, 1.3, 0.9)]
    # Matching day -> day average.
    assert helper.reference_price_kwh(days, BASE) == 0.9
    # Unknown day -> fallback.
    assert helper.reference_price_kwh(days, BASE + timedelta(days=1), fallback=1.1) == 1.1
    # No days at all -> fallback.
    assert helper.reference_price_kwh([], BASE, fallback=0.7) == 0.7


def test_price_at_hour_lookup():
    prices = _pts([(0, 0.8), (1, 0.4), (2, 0.6)])
    assert helper.price_at(prices, BASE + timedelta(minutes=30)) == 0.8
    assert helper.price_at(prices, BASE + timedelta(hours=1, minutes=59)) == 0.4
    assert helper.price_at(prices, BASE + timedelta(days=2)) is None


def test_hour_key_is_utc_floor():
    assert helper.hour_key(BASE) == "2026-09-17T00:00"
    assert helper.hour_key(BASE + timedelta(hours=3, minutes=45)) == "2026-09-17T03:00"


def test_stats_serialization_roundtrip():
    stats = helper.start_stat_session(
        helper.accrue_charging(helper.ChargingStats(), 22.0, 0.6, 1.0, at=BASE)
    )
    restored = helper.stats_from_dict(helper.stats_to_dict(stats))
    assert restored.kwh == stats.kwh
    assert restored.cost == stats.cost
    assert restored.cost_at_ref == stats.cost_at_ref
    assert restored.sessions == stats.sessions
    assert restored.first_at == stats.first_at
    assert restored.last_at == stats.last_at
    # Tolerant of missing / malformed payloads.
    assert helper.stats_from_dict(None).kwh == 0.0
    assert helper.stats_from_dict({}).kwh == 0.0


def test_accrue_plan_hours_fully_past_once_and_idempotent():
    stats = helper.ChargingStats()
    accrued = set()
    partial = {}
    sessions = [
        _stat_session([0, 1], prices=[0.8, 0.4]),
    ]
    stats = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=2), [], None, accrued, partial
    )
    assert abs(stats.kwh - 22.0) < EPSILON
    assert abs(stats.cost - (11.0 * 0.8 + 11.0 * 0.4)) < EPSILON
    assert accrued == {helper.hour_key(BASE), helper.hour_key(BASE + timedelta(hours=1))}
    assert partial == {}

    # A later recompute must not double-count.
    again = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=2), [], None, accrued, partial
    )
    assert again.kwh == stats.kwh
    assert again.cost == stats.cost


def test_accrue_plan_hours_ongoing_minute_precise():
    stats = helper.ChargingStats()
    accrued = set()
    partial = {}
    sessions = [_stat_session([5])]

    stats = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=5, minutes=30), [], None, accrued, partial
    )
    assert abs(stats.kwh - 5.5) < EPSILON  # 11 kW * 0.5 h
    assert helper.hour_key(BASE + timedelta(hours=5)) in partial

    stats = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=5, minutes=45), [], None, accrued, partial
    )
    assert abs(stats.kwh - 8.25) < EPSILON  # 11 kW * 0.75 h

    # The hour passes: the remainder is closed and the key archived.
    stats = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=6, minutes=5), [], None, accrued, partial
    )
    assert abs(stats.kwh - 11.0) < EPSILON
    assert partial == {}
    assert helper.hour_key(BASE + timedelta(hours=5)) in accrued


def test_accrue_plan_hours_cut_hour():
    """A cut hour (duration < 1) accrues only the cut portion."""
    stats = helper.ChargingStats()
    accrued = set()
    partial = {}
    sessions = [_stat_session([8], durations=[0.25])]
    stats = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=8, minutes=20), [], None, accrued, partial
    )
    assert abs(stats.kwh - 2.75) < EPSILON  # 11 kW * 0.25 h
    assert helper.hour_key(BASE + timedelta(hours=8)) in accrued


def test_accrue_plan_hours_dropped_partial_is_closed():
    """An ongoing hour that vanishes from the plan stops accruing — nothing more."""
    stats = helper.ChargingStats()
    accrued = set()
    partial = {}
    sessions = [_stat_session([10])]
    stats = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=10, minutes=30), [], None, accrued, partial
    )
    assert len(partial) == 1
    assert abs(stats.kwh - 5.5) < EPSILON

    stats = helper.accrue_plan_hours(
        stats, [], BASE + timedelta(hours=10, minutes=40), [], None, accrued, partial
    )
    assert partial == {}
    assert abs(stats.kwh - 5.5) < EPSILON


def test_accrue_plan_hours_uses_day_reference_price():
    stats = helper.ChargingStats()
    accrued = set()
    partial = {}
    days = [helper.DayPrice("2026-09-17", 0.5, 1.3, 1.0)]
    sessions = [_stat_session([3], prices=[0.8])]
    stats = helper.accrue_plan_hours(
        stats, sessions, BASE + timedelta(hours=4), days, None, accrued, partial
    )
    assert abs(stats.cost_at_ref - 11.0) < EPSILON
    assert abs(stats.saved - 2.2) < EPSILON


# ---------------------------------------------------------------------------
# Continuous usage ("away-window") model
# ---------------------------------------------------------------------------


def test_below_floor_arrival_usage_waits_for_cheap_hours():
    """24 % home under a 35 % floor: wait for the cheap night, not now.

    With continuous usage the next departure is a known ready-by, so the
    plan must restore the floor ahead of it (the cheap night) instead of
    forcing the expensive arrival hour.
    """
    plan = _cp(
        price_hours=_day_night_prices(days=2),
        soc_now=24.0,
        min_soc=35.0,
        max_soc=80.0,
        daily_consumption_pct=15.0,
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="16:00",
        usage_timezone=UTC,
        now=_now(16),
    )
    assert plan.sessions
    assert plan.sessions[0].start == BASE + timedelta(hours=22)
    assert plan.sessions[0].start.hour == 22
    assert plan.next_action.action == "resume"
    assert plan.next_action.at == BASE + timedelta(hours=22)

    # Simulate the trajectory: SOC back at/above the floor by the departure.
    selected = {
        h["start"]: h["duration_hours"]
        for s in plan.sessions
        for h in s.hours
    }
    departure = BASE + timedelta(days=1, hours=7)
    soc = 24.0
    for h in range(16, 31):
        start = BASE + timedelta(hours=h)
        if start in selected:
            frac = selected[start]
            soc = min(80.0, soc + RATE * frac)
        elif 7 <= start.hour < 16:
            soc -= 15.0 / 9.0
    assert soc >= 35.0 - EPSILON


def test_below_floor_arrival_without_usage_charges_now():
    """Without a known departure (usage off) the floor keeps ASAP cover."""
    plan = _cp(
        price_hours=_day_night_prices(days=2),
        soc_now=24.0,
        min_soc=35.0,
        max_soc=80.0,
        daily_consumption_pct=15.0,
        usage_enabled=False,
        now=_now(16),
    )
    assert plan.sessions
    assert plan.sessions[0].start == BASE + timedelta(hours=16)


def test_below_floor_all_expensive_before_departure():
    """Only expensive home hours ahead of the departure: restore the floor.

    The cheapest home hours before the departure must still be bought, even
    though every one of them is expensive.
    """
    prices = [1.9 - 0.01 * h for h in range(24)] + [1.2] * 24
    plan = _cp(
        price_hours=_pts(list(enumerate(prices))),
        soc_now=24.0,
        min_soc=35.0,
        max_soc=80.0,
        daily_consumption_pct=15.0,
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="16:00",
        usage_timezone=UTC,
        now=_now(16),
    )
    assert plan.sessions
    # Home until the 07:00 departure; the expensive evening hours are the
    # only recovery candidates, so the plan must start while still home.
    departure = BASE + timedelta(days=1, hours=7)
    assert plan.sessions[0].start < departure
    # No charging may ever be scheduled inside the away window itself.
    for s in plan.sessions:
        for h in s.hours:
            assert not (7 <= h["start"].hour < 16 and h["start"].date() >= BASE.date())


def test_usage_no_charging_while_away():
    """While the car is away the plan must never schedule charging."""
    plan = _cp(
        price_hours=_day_night_prices(days=2),
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="17:00",
    )
    assert plan.sessions
    for s in plan.sessions:
        for h in s.hours:
            assert not (7 <= h["start"].hour < 17)


def test_usage_ready_by_from_time():
    """The "from" time acts as the ready-by: charging is complete before it."""
    plan = _cp(
        price_hours=_day_night_prices(days=1, night=0.5, day=0.5),
        soc_now=0.0,
        min_soc=20.0,
        max_soc=100.0,
        usage_enabled=True,
        usage_days="all_days",
        usage_away_start="07:00",
        usage_away_end="17:00",
    )
    assert plan.sessions
    # No charging is ever scheduled inside the away window.
    for s in plan.sessions:
        for h in s.hours:
            assert not (7 <= h["start"].hour < 17)
    # The morning session is cut exactly at the leave time.
    assert plan.sessions[0].end == BASE + timedelta(hours=7)


def test_usage_weekend_home_all_day():
    """On a weekend the car is home all day: daytime hours become chargeable."""
    saturday = BASE + timedelta(days=2)
    plan = _cp(
        price_hours=_day_night_prices(days=3, night=1.4, day=0.5),
        soc_now=15.0,
        max_soc=100.0,
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="17:00",
        now=saturday.replace(hour=8),
    )
    day_hours = [
        h
        for s in plan.sessions
        for h in s.hours
        if 9 <= h["start"].hour < 17 and h["start"].weekday() >= 5
    ]
    assert day_hours


def test_usage_next_transition_is_leave_time():
    plan = _cp(
        price_hours=_day_night_prices(days=1),
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:30",
        usage_away_end="17:00",
        now=_now(0),
    )
    assert plan.usage_next == BASE + timedelta(hours=7, minutes=30)


def test_usage_summary_shows_away_until():
    plan = _cp(
        price_hours=_day_night_prices(days=1),
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="17:00",
        soc_now=50.0,
        now=_now(10),
    )
    assert plan.summary.startswith("Borta t.o.m. 17:00")


# ---------------------------------------------------------------------------
# Remembered / projected SOC (commuting gaps without a fresh sensor reading)
# ---------------------------------------------------------------------------


def _proj(last_soc: float, seen_h: float, now_h: float, **kw) -> float:
    """project_soc around BASE/UTC, away 07:00-17:00 weekdays unless told."""
    base = dict(
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="17:00",
        daily_consumption_pct=60.0,
        usage_timezone=UTC,
    )
    base.update(kw)
    return helper.project_soc(
        last_soc, BASE + timedelta(hours=seen_h), BASE + timedelta(hours=now_h),
        **base,
    )


def test_project_soc_drains_away_gap():
    # Plan-model drain: 60 %/day spread over (07:00-17:00 complement) 840 min;
    # 300 away-minutes elapse -> 60 * 300/840 = 150/7 ≈ 21.43 drained.
    assert abs(_proj(50.0, 6.0, 12.0) - (50.0 - 150.0 / 7.0)) < EPSILON


def test_project_soc_no_drain_while_home():
    assert abs(_proj(50.0, 18.0, 23.0) - 50.0) < EPSILON


def test_project_soc_skips_weekend():
    # BASE + 2 d is Saturday: no away-window applies.
    start = BASE + timedelta(days=2, hours=6)
    end = BASE + timedelta(days=2, hours=12)
    got = helper.project_soc(
        50.0, start, end,
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="17:00",
        daily_consumption_pct=60.0,
        usage_timezone=UTC,
    )
    assert abs(got - 50.0) < EPSILON


def test_project_soc_clamps_at_zero():
    assert _proj(5.0, 6.0, 12.0) == 0.0


def test_project_soc_unchanged_without_window():
    got = _proj(50.0, 6.0, 12.0, usage_enabled=False)
    assert abs(got - 50.0) < EPSILON


def test_project_soc_crosses_midnight_window():
    got = _proj(
        50.0, 20.0, 26.0,
        usage_days="all_days",
        usage_away_start="22:00",
        usage_away_end="06:00",
    )
    # Plan-model drain: (22:00-06:00 complement) 960 min; away 22:00-02:00 =
    # 240 min elapse -> 60 * 240/960 = 15 drained.
    assert abs(got - 35.0) < EPSILON


def test_remembered_soc_still_plans():
    # A projected value (20 %) fed back as soc_now yields a real plan.
    plan = _cp(price_hours=_day_night_prices(days=2), soc_now=20.0,
               soc_source="projected")
    assert plan.sessions
    assert plan.soc_now == 20.0
    assert plan.soc_source == "projected"


def test_no_valid_soc_ever_still_no_soc():
    plan = _cp(price_hours=_pts([(0, 0.5)]), soc_now=None)
    assert plan.summary == "Ingen SOC-data"
    assert plan.soc_source == "none"
    assert plan.next_action.reason == "no_soc"


# ---------------------------------------------------------------------------
# Assumed SOC (last-resort fallback when nothing is known at all)
# ---------------------------------------------------------------------------


def test_assumed_soc_produces_plan():
    plan = _cp(
        price_hours=_day_night_prices(days=2), soc_now=50.0, soc_source="assumed"
    )
    assert plan.sessions
    assert plan.soc_now == 50.0
    assert plan.soc_source == "assumed"
    assert plan.summary.startswith("Antagen 50 %")


def test_assumed_soc_above_target_gives_no_charge():
    plan = _cp(
        price_hours=_day_night_prices(days=2), soc_now=95.0, soc_source="assumed"
    )
    assert plan.sessions == []
    assert "Redan laddad" in plan.summary
    assert plan.soc_source == "assumed"


def _guard_step(**kw) -> helper.ConnectionGuardStep:
    """One plug-in guard evaluation (thin wrapper for readability)."""
    return helper.connection_guard_step(**kw)


def test_plug_in_guard_first_observation_never_acts():
    now = _now(12)
    step = _guard_step(
        mode_state="connected_charging",
        prev_mode_state=None,
        now=now,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    assert step.action == helper.GUARD_NONE
    assert (step.plug_in_at, step.manual_override) == (None, False)


def test_plug_in_guard_auto_start_within_grace_stops():
    plugged = _now(12)
    step = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    assert step.action == helper.GUARD_STOP
    assert step.plug_in_at == plugged
    assert step.manual_override is False
    # A recompute 30 s later (same plug-in, still outside the window) holds
    # the stop — the car must not restart on its own.
    again = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(seconds=30),
        in_session=False,
        plug_in_at=step.plug_in_at,
        manual_override=step.manual_override,
    )
    assert again.action == helper.GUARD_STOP


def test_plug_in_guard_charge_inside_session_is_untouched():
    plugged = _now(12)
    step = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=True,
        plug_in_at=None,
        manual_override=False,
    )
    assert step.action == helper.GUARD_NONE
    assert step.manual_override is False


def test_plug_in_guard_manual_start_after_grace_is_allowed():
    plugged = _now(12)
    step = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(minutes=10),
        in_session=False,
        plug_in_at=plugged,
        manual_override=False,
    )
    assert step.action == helper.GUARD_NONE
    assert step.manual_override is True
    # …and the manual charge keeps running without further stops.
    later = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(minutes=20),
        in_session=False,
        plug_in_at=step.plug_in_at,
        manual_override=step.manual_override,
    )
    assert later.action == helper.GUARD_NONE
    assert later.manual_override is True


def test_plug_in_guard_manual_stop_hands_back_to_plan():
    plugged = _now(12)
    step = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(minutes=20),
        in_session=False,
        plug_in_at=plugged,
        manual_override=True,
    )
    assert step.action == helper.GUARD_NONE
    assert step.manual_override is False


def test_plug_in_guard_unplug_resets():
    plugged = _now(12)
    step = _guard_step(
        mode_state="disconnected",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(minutes=5),
        in_session=False,
        plug_in_at=plugged,
        manual_override=True,
    )
    assert step.action == helper.GUARD_NONE
    assert (step.plug_in_at, step.manual_override) == (None, False)


def test_plug_in_guard_unknown_state_never_acts():
    # ``None`` never reaches the step from the coordinator (it keeps the last
    # known state instead) — but if it ever did, it must behave like the very
    # first observation: baseline, never act.
    step = _guard_step(
        mode_state=None,
        prev_mode_state="connected_charging",
        now=_now(12),
        in_session=False,
        plug_in_at=_now(11),
        manual_override=True,
    )
    assert step.action == helper.GUARD_NONE
    assert (step.plug_in_at, step.manual_override) == (None, False)


def test_plug_in_guard_kept_baseline_still_detects_plug_in_edge():
    # The coordinator keeps the last known state across a transient sensor
    # gap: a plug-in right after an ``unknown`` blip must still be caught.
    plugged = _now(12)
    requesting = _guard_step(
        mode_state="connected_requesting",
        prev_mode_state="disconnected",  # kept across the gap, not reset
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    assert requesting.action == helper.GUARD_NONE
    assert requesting.plug_in_at == plugged
    started = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_requesting",
        now=plugged + timedelta(seconds=5),
        in_session=False,
        plug_in_at=requesting.plug_in_at,
        manual_override=requesting.manual_override,
    )
    assert started.action == helper.GUARD_STOP


def test_plug_in_guard_finished_counts_as_plugged_no_action():
    plugged = _now(12)
    step = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(seconds=30),
        in_session=False,
        plug_in_at=plugged,
        manual_override=False,
    )
    assert step.action == helper.GUARD_NONE
    assert step.manual_override is False


def test_plug_in_guard_box_states_run_the_guard():
    """Canonical box states feed the plug-in guard path.

    The guard drives on ``sensor.*_charger_mode``; the state machine sees
    the box's plug-in edge and auto-start, and a stop follows inside the
    grace window.
    """
    plugged = _now(12)
    idle = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    assert idle.action == helper.GUARD_NONE
    assert idle.plug_in_at == plugged
    started = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=plugged + timedelta(seconds=5),
        in_session=False,
        plug_in_at=idle.plug_in_at,
        manual_override=idle.manual_override,
    )
    assert started.action == helper.GUARD_STOP


# ---------------------------------------------------------------------------
# Guard source: the always-online charger box is the guard's sole source
# ---------------------------------------------------------------------------


def test_guard_source_state_is_box_only():
    # The car sensors are never used — they poll the maker's cloud minutes
    # apart and give stale/wrong data.
    assert helper.guard_source_state(True, "connected_charging") == (
        "connected_charging",
        True,
    )
    assert helper.guard_source_state(True, "connected_finished") == (
        "connected_finished",
        True,
    )
    assert helper.guard_source_state(True, "disconnected") == (
        "disconnected",
        False,
    )
    # No box configured: nothing to stand on.
    assert helper.guard_source_state(False, "connected_charging") == (None, None)
    assert helper.guard_source_state(False, None) == (None, None)
    # Box unreadable: nothing to stand on — the guard keeps last known.
    assert helper.guard_source_state(True, None) == (None, None)


def test_plug_in_guard_fallback_keeps_edge_during_car_sensor_gap():
    # Baseline: car away with a known cable reading.
    away = _now(12)
    base = _guard_step(
        mode_state="disconnected",
        prev_mode_state=None,
        now=away,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
        plugged_now=False,
        prev_plugged=None,
    )
    assert base.action == helper.GUARD_NONE
    assert base.plugged is False
    # The car sensor goes dark while the cable goes in: the fallback
    # registers the plug-in edge (but can never stop on its own).
    replug = _guard_step(
        mode_state=None,
        prev_mode_state="disconnected",
        now=away + timedelta(seconds=30),
        in_session=False,
        plug_in_at=None,
        manual_override=False,
        plugged_now=True,
        prev_plugged=False,
    )
    assert replug.action == helper.GUARD_NONE
    assert replug.plugged is True
    assert replug.plug_in_at == away + timedelta(seconds=30)
    # The car sensor returns "charging" inside the grace window: stop.
    started = _guard_step(
        mode_state="connected_charging",
        prev_mode_state=replug and "connected_finished",
        now=away + timedelta(seconds=90),
        in_session=False,
        plug_in_at=replug.plug_in_at,
        manual_override=replug.manual_override,
        plugged_now=True,
        prev_plugged=True,
    )
    assert started.action == helper.GUARD_STOP


def test_plug_in_guard_fallback_alone_never_stops():
    # A plugged cable reading with a dark car sensor confirms the edge but
    # never "charging" — hands off, even inside a missing grace timeout.
    plugged = _now(12)
    step = _guard_step(
        mode_state=None,
        prev_mode_state="connected_finished",
        now=plugged,
        in_session=False,
        plug_in_at=plugged - timedelta(minutes=30),
        manual_override=False,
        plugged_now=True,
        prev_plugged=True,
    )
    assert step.action == helper.GUARD_NONE
    assert step.plugged is True
    assert step.manual_override is False


def test_plug_in_guard_plug_now_false_resets_like_unplug():
    # A cable-out fallback reading counts as unplugged even if the car
    # sensor is stale: override and grace window are cleared.
    step = _guard_step(
        mode_state=None,
        prev_mode_state="connected_charging",
        now=_now(12),
        in_session=False,
        plug_in_at=_now(11),
        manual_override=True,
        plugged_now=False,
        prev_plugged=True,
    )
    assert step.action == helper.GUARD_NONE
    assert (step.plugged, step.plug_in_at, step.manual_override) == (
        False,
        None,
        False,
    )



# ---------------------------------------------------------------------------
# max_soc guard: never resume once the normal cap is reached
# ---------------------------------------------------------------------------


def test_max_soc_reached_needs_no_charge_and_no_resume():
    plan = _cp(price_hours=_day_night_prices(days=2), soc_now=85.0, max_soc=80.0)
    assert plan.sessions == []
    assert plan.next_action.action == "stop"
    assert plan.next_action.reason == "complete"
    assert helper.max_soc_reached(plan) is True
    assert helper.pending_resume_at(plan) is None


def test_max_soc_reached_weekly_boost_is_the_plans_own_intent():
    plan = _cp(
        price_hours=_day_night_prices(days=14, override=CHEAP_WINDOW),
        soc_now=85.0,
        max_soc=80.0,
        weekly_full_charge=True,
        min_days_between_full=5.0,
        last_full_charge=BASE - timedelta(days=6),
    )
    assert plan.boost_scheduled is True
    # The boost deliberately charges past max_soc: exempt, by design.
    assert helper.max_soc_reached(plan) is False


def test_pending_resume_at_gates_future_resume():
    ready = _day_night_prices(days=2)
    now = BASE - timedelta(hours=1)  # 23:00 → first session at 00:00
    plan = _cp(price_hours=ready, now=now)
    assert plan.next_action.action == "resume"
    assert helper.pending_resume_at(plan) == plan.next_action.at
    assert plan.next_action.at > now


def test_session_boundaries_still_future_only():
    ready = _day_night_prices(days=2)
    plan = _cp(price_hours=ready, now=BASE)
    bounds = helper.session_boundaries(plan)
    assert bounds
    # The plan starts right now, so the first start is "now" (not future);
    # every boundary the timer needs lies strictly ahead.
    assert all(b > BASE for b in bounds)
    assert bounds == sorted(bounds)
    assert plan.sessions[-1].end in bounds


# ---------------------------------------------------------------------------
# Stop retries: a stop that has not stuck keeps being re-issued
# ---------------------------------------------------------------------------


def test_stop_retry_deadline_arms_on_first_stop():
    plugged = _now(12)
    step = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    assert step.action == helper.GUARD_STOP
    assert step.stop_pending == plugged + timedelta(seconds=600)


def test_stop_retry_keeps_stopping_past_grace():
    # A rejected command or a cloud-lagged charge switch must not turn an
    # auto-start into an "untouchable" charge: as long as the retry deadline
    # is alive the stop is re-issued even after the grace window (300 s).
    plugged = _now(12)
    first = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    assert first.action == helper.GUARD_STOP
    later = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(minutes=6),
        in_session=False,
        plug_in_at=first.plug_in_at,
        manual_override=first.manual_override,
        stop_pending=first.stop_pending,
    )
    # 6 min > 5 min grace, but the 10 min retry deadline is alive → stop.
    assert later.action == helper.GUARD_STOP
    assert later.stop_pending == first.stop_pending


def test_stop_retry_deadline_never_renews():
    # The deadline is armed once and carried unchanged: after it passes the
    # charge is left alone (manual), never re-armed by another evaluation.
    plugged = _now(12)
    first = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(minutes=11),
        in_session=False,
        plug_in_at=first.plug_in_at,
        manual_override=first.manual_override,
        stop_pending=first.stop_pending,
    )
    assert last.action == helper.GUARD_NONE
    assert last.manual_override is True
    assert last.stop_pending is None


def test_stop_retry_clears_when_charge_gone():
    plugged = _now(12)
    first = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
        stop_pending=plugged + timedelta(seconds=600),
    )
    done = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(seconds=90),
        in_session=False,
        plug_in_at=first.plug_in_at,
        manual_override=first.manual_override,
        stop_pending=first.stop_pending,
    )
    assert done.action == helper.GUARD_NONE
    assert done.stop_pending == first.stop_pending
    # …and the very next charge (no edge, grace long gone) is manual again —
    # retries do not grant a second chance to a new episode.
    again = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=plugged + timedelta(minutes=12),
        in_session=False,
        plug_in_at=done.plug_in_at,
        manual_override=done.manual_override,
        stop_pending=done.stop_pending,
    )
    assert again.action == helper.GUARD_NONE
    assert again.manual_override is True


def test_stop_retry_survives_transient_gap():
    # A ``None`` reading never acts but keeps the retry armed, so a charge
    # hiding behind the gap is still stopped once the box reports again.
    plugged = _now(12)
    first = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    gap = _guard_step(
        mode_state=None,
        prev_mode_state="connected_charging",
        now=plugged + timedelta(seconds=30),
        in_session=False,
        plug_in_at=first.plug_in_at,
        manual_override=first.manual_override,
        stop_pending=first.stop_pending,
    )
    assert gap.action == helper.GUARD_NONE
    assert gap.stop_pending == first.stop_pending
    back = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=plugged + timedelta(seconds=60),
        in_session=False,
        plug_in_at=gap.plug_in_at,
        manual_override=gap.manual_override,
        stop_pending=gap.stop_pending,
    )
    assert back.action == helper.GUARD_STOP


def test_stop_retry_respects_custom_window():
    plugged = _now(12)
    step = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=plugged,
        in_session=False,
        plug_in_at=None,
        manual_override=False,
        stop_retry_seconds=120.0,
    )
    assert step.stop_pending == plugged + timedelta(seconds=120)


# ---------------------------------------------------------------------------
# plan_charge: a planned session's own charge is stopped when the window
# closes — never misread as a manual start
# ---------------------------------------------------------------------------


def test_plan_charge_session_close_stops_instead_of_manual():
    # The reported bug: two planned hours run, then the charge keeps going
    # because the guard latches manual_override at the session end. With
    # plan-cover memory the session's own stop goes out instead.
    off = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="disconnected",
        now=_now(21),
        in_session=False,
        plug_in_at=None,
        manual_override=False,
    )
    assert off.plan_charge is False
    # The plan window opens and the integration drives the switch: charging
    # inside the session is latched as a plan-driven episode.
    started = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=_now(22),
        in_session=True,
        plug_in_at=off.plug_in_at,
        manual_override=off.manual_override,
        plan_charge=off.plan_charge,
    )
    assert started.action == helper.GUARD_NONE
    assert started.plan_charge is True
    # Still inside the window: hands off, memory stays.
    mid = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=_now(23),
        in_session=True,
        plug_in_at=started.plug_in_at,
        manual_override=started.manual_override,
        plan_charge=started.plan_charge,
    )
    assert mid.action == helper.GUARD_NONE
    assert mid.plan_charge is True
    # The window closes with the charge still on: stop (armed retry),
    # never a manual classification.
    closed = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=_midnight_next_day(),
        in_session=False,
        plug_in_at=mid.plug_in_at,
        manual_override=mid.manual_override,
        plan_charge=mid.plan_charge,
    )
    assert closed.action == helper.GUARD_STOP
    assert closed.manual_override is False
    assert closed.plan_charge is True
    assert closed.stop_pending == _midnight_next_day() + timedelta(seconds=600)


def test_plan_charge_manual_start_before_session_stays_manual():
    # A user start outside the window keeps manual intent even if the charge
    # then spans the whole planned session: the session end must NOT kill it.
    manual = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=_now(21),
        in_session=False,
        plug_in_at=_now(12),
        manual_override=False,
    )
    assert manual.manual_override is True
    assert manual.plan_charge is False
    in_window = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=_now(22),
        in_session=True,
        plug_in_at=manual.plug_in_at,
        manual_override=manual.manual_override,
        plan_charge=manual.plan_charge,
    )
    assert in_window.action == helper.GUARD_NONE
    assert in_window.manual_override is True
    assert in_window.plan_charge is False
    closed = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=_midnight_next_day(),
        in_session=False,
        plug_in_at=in_window.plug_in_at,
        manual_override=in_window.manual_override,
        plan_charge=in_window.plan_charge,
    )
    assert closed.action == helper.GUARD_NONE
    assert closed.manual_override is True


def test_plan_charge_cleared_when_charge_ends():
    run = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=_now(22),
        in_session=True,
        plug_in_at=None,
        manual_override=False,
    )
    assert run.plan_charge is True
    done = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="connected_charging",
        now=_now(23),
        in_session=True,
        plug_in_at=run.plug_in_at,
        manual_override=run.manual_override,
        plan_charge=run.plan_charge,
    )
    assert done.action == helper.GUARD_NONE
    assert done.plan_charge is False
    # A user start after the plan charge ended is judged on its own: well
    # past the grace window (12:00 plug-in, next-day 11:00 start) it keeps
    # manual intent.
    later = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=_now(11) + timedelta(days=1),
        in_session=False,
        plug_in_at=done.plug_in_at,
        manual_override=done.manual_override,
        plan_charge=done.plan_charge,
    )
    assert later.manual_override is True
    assert later.plan_charge is False


def test_plan_charge_cleared_on_replug():
    # A fresh plug-in edge starts a clean episode: no plan-cover memory and
    # no manual flag survive it.
    run = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="disconnected",
        now=_now(22),
        in_session=True,
        plug_in_at=None,
        manual_override=False,
    )
    assert run.plan_charge is True
    edge = _guard_step(
        mode_state="connected_requesting",
        prev_mode_state="disconnected",
        now=_now(23),
        in_session=False,
        plug_in_at=run.plug_in_at,
        manual_override=run.manual_override,
        plan_charge=run.plan_charge,
    )
    assert edge.action == helper.GUARD_NONE
    assert edge.plan_charge is False
    assert edge.manual_override is False
    assert edge.plug_in_at == _now(23)


def test_plan_charge_stubborn_stop_retries_on_beat():
    # A stop that does not stick keeps being re-issued on the coordinator's
    # retry beat (carried deadline, never renewed) instead of flipping to
    # manual once the window is over.
    closed = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=_midnight_next_day(),
        in_session=False,
        plug_in_at=_now(21),
        manual_override=False,
        plan_charge=True,
    )
    assert closed.action == helper.GUARD_STOP
    assert closed.manual_override is False
    beat = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=_midnight_next_day() + timedelta(seconds=60),
        in_session=False,
        plug_in_at=closed.plug_in_at,
        manual_override=closed.manual_override,
        plan_charge=closed.plan_charge,
        stop_pending=closed.stop_pending,
    )
    assert beat.action == helper.GUARD_STOP
    assert beat.manual_override is False
    assert beat.stop_pending == closed.stop_pending
    # Once the retry window expires with no charge change, the deadline
    # falls away — but a plan-cover charge never becomes manual, so the
    # next recompute arms a fresh stop instead of backing off.
    expired = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=_midnight_next_day() + timedelta(seconds=601),
        in_session=False,
        plug_in_at=beat.plug_in_at,
        manual_override=beat.manual_override,
        plan_charge=beat.plan_charge,
        stop_pending=beat.stop_pending,
    )
    assert expired.action == helper.GUARD_STOP
    assert expired.manual_override is False
    assert expired.stop_pending == _midnight_next_day() + timedelta(
        seconds=601 + 600
    )


# ---------------------------------------------------------------------------
# End-to-end: compute_plan -> guard at real session boundaries
# ---------------------------------------------------------------------------


def test_e2e_plan_driven_two_hour_charge_stops_at_end():
    # Mirrors the reported bug: SOC sized so the plan builds ~2 h (00-02),
    # the box reports charging through the window, and at the end the plan
    # wants stop while the guard must stop the charge (not call it manual).
    soc0 = 80.0 - 2 * RATE
    ready = _day_night_prices(days=2)
    t0 = _cp(price_hours=ready, now=BASE, soc_now=soc0)
    assert t0.sessions
    end = t0.sessions[-1].end
    assert end - t0.sessions[0].start <= timedelta(hours=2, minutes=1)
    assert end in helper.session_boundaries(t0)
    # Box: plugged long before (grace far behind), not charging before
    # the window.
    plug_in_at = BASE - timedelta(hours=2)
    last = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="disconnected",
        now=BASE,
        in_session=True,
        plug_in_at=plug_in_at,
        manual_override=False,
    )
    assert last.plan_charge is False
    # The window covers now: plan says charge, guard latches the episode.
    plan = _cp(price_hours=ready, now=BASE, soc_now=soc0)
    assert helper.wants_charging(plan) is True
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=BASE,
        in_session=True,
        plug_in_at=plug_in_at,
        manual_override=last.manual_override,
        plan_charge=last.plan_charge,
    )
    assert last.action == helper.GUARD_NONE
    assert last.plan_charge is True
    # An hour into the window: still driving.
    mid = BASE + timedelta(hours=1)
    plan = _cp(price_hours=ready, now=mid, soc_now=min(80.0, soc0 + RATE))
    assert helper.wants_charging(plan) is True
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=mid,
        in_session=True,
        plug_in_at=plug_in_at,
        manual_override=last.manual_override,
        plan_charge=last.plan_charge,
    )
    assert last.action == helper.GUARD_NONE
    # Window over, battery full, charge stuck on: plan says stop/complete,
    # guard issues the stop (the bug was manual_override here).
    done = _cp(price_hours=ready, now=end, soc_now=80.0)
    assert done.sessions == []
    assert done.next_action.action == "stop"
    assert done.next_action.reason == "complete"
    assert helper.wants_charging(done) is False
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=end,
        in_session=False,
        plug_in_at=plug_in_at,
        manual_override=last.manual_override,
        plan_charge=last.plan_charge,
    )
    assert last.action == helper.GUARD_STOP
    assert last.manual_override is False


def test_e2e_stuck_charge_after_max_soc_stopped_not_manual():
    # SOC reaches the cap mid-session (car cloud lags, box still charging):
    # the plan re-derives no sessions and wants stop/complete while the
    # guard still sees a charge outside cover — the plan's stop must win.
    soc0 = 80.0 - 2 * RATE
    ready = _day_night_prices(days=2)
    t0 = _cp(price_hours=ready, now=BASE, soc_now=soc0)
    assert t0.sessions
    plug_in_at = BASE - timedelta(hours=2)
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=BASE,
        in_session=True,
        plug_in_at=plug_in_at,
        manual_override=False,
    )
    assert last.plan_charge is True
    # Car reports full mid-session: plan drops the session and wants
    # stop/complete, even though the box still shows a charge.
    full = _cp(price_hours=ready, now=BASE + timedelta(minutes=30),
               soc_now=80.0)
    assert full.sessions == []
    assert full.next_action.action == "stop"
    assert full.next_action.reason == "complete"
    assert helper.wants_charging(full) is False
    assert helper.max_soc_reached(full) is True
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=BASE + timedelta(minutes=30),
        in_session=False,
        plug_in_at=plug_in_at,
        manual_override=last.manual_override,
        plan_charge=last.plan_charge,
    )
    assert last.action == helper.GUARD_STOP
    assert last.manual_override is False


def test_e2e_gap_between_sessions_stops_plan_charge():
    # Two non-contiguous sessions (00-01, 03-04): a charge bleeding into
    # the gap must be stopped — never mistaken for manual — and the plan
    # resumes the second window afterwards.
    gap_hours = [(0, 0.5), (1, 2.0), (2, 2.0), (3, 0.5), (4, 2.0), (5, 2.0)]
    ready = _pts(gap_hours)
    t0 = _cp(price_hours=ready, now=BASE, soc_now=50.0)
    starts = [s.start for s in t0.sessions]
    ends = [s.end for s in t0.sessions]
    assert (starts, ends) == (
        [BASE, BASE + timedelta(hours=3)],
        [BASE + timedelta(hours=1), BASE + timedelta(hours=4)],
    )
    plug_in_at = BASE - timedelta(hours=2)
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=BASE + timedelta(minutes=30),
        in_session=True,
        plug_in_at=plug_in_at,
        manual_override=False,
    )
    assert last.plan_charge is True
    # The gap opens at 01:00 with the charge stuck on: the plan previews
    # the next window (resume, not stop) — but the bleeding charge is the
    # plan's own episode, so the guard stops it instead of calling it
    # manual. The next window then resumes normally afterwards.
    gap = BASE + timedelta(hours=1)
    plan = _cp(price_hours=ready, now=gap, soc_now=50.0)
    assert plan.next_action.action == "resume"
    assert any(
        s.start <= gap + timedelta(hours=2) < s.end for s in plan.sessions
    )
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_charging",
        now=gap,
        in_session=False,
        plug_in_at=plug_in_at,
        manual_override=last.manual_override,
        plan_charge=last.plan_charge,
    )
    assert last.action == helper.GUARD_STOP
    assert last.manual_override is False
    # Charge ends (box obeys the stop) mid-gap: memory clears, the plan
    # still previews the second window like nothing stuck.
    cleared = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="connected_charging",
        now=gap + timedelta(minutes=2),
        in_session=False,
        plug_in_at=plug_in_at,
        manual_override=last.manual_override,
        plan_charge=last.plan_charge,
    )
    assert cleared.action == helper.GUARD_NONE
    assert cleared.plan_charge is False
    later = _cp(price_hours=ready, now=gap + timedelta(minutes=2),
                soc_now=50.0)
    assert later.next_action.action == "resume"


def test_e2e_manual_start_while_gap_keeps_manual():
    # After a plan charge ends cleanly mid-gap, a late user restart (well
    # past the grace window) keeps manual intent — the integration must
    # back off here, per the documented override contract.
    gap_hours = [(0, 0.5), (1, 2.0), (2, 2.0), (3, 0.5), (4, 2.0), (5, 2.0)]
    ready = _pts(gap_hours)
    plug_in_at = BASE - timedelta(hours=5)
    last = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=BASE + timedelta(minutes=30),
        in_session=True,
        plug_in_at=plug_in_at,
        manual_override=False,
    )
    assert last.plan_charge is True
    done = _guard_step(
        mode_state="connected_finished",
        prev_mode_state="connected_charging",
        now=BASE + timedelta(hours=1, minutes=2),
        in_session=False,
        plug_in_at=plug_in_at,
        manual_override=last.manual_override,
        plan_charge=last.plan_charge,
    )
    assert done.plan_charge is False
    late = _guard_step(
        mode_state="connected_charging",
        prev_mode_state="connected_finished",
        now=BASE + timedelta(hours=2),
        in_session=False,
        plug_in_at=done.plug_in_at,
        manual_override=done.manual_override,
        plan_charge=done.plan_charge,
    )
    assert late.action == helper.GUARD_NONE
    assert late.manual_override is True
    assert late.plan_charge is False


# ---------------------------------------------------------------------------
# Cheapest-hour top-up (deadline-bounded selection)
# ---------------------------------------------------------------------------


def test_top_up_picks_cheapest_hours_not_first_cheap_hour():
    """The top-up buys the *cheapest* cheap hours first, not the earliest.

    Hour 0 is cheap (0.9) but hours 1-3 are cheaper (0.5); the need (~3 h of
    charge) is fully covered by the 0.5 hours, so the 0.9 hour stays unbought.
    """
    prices = _pts([(0, 0.9), (1, 0.5), (2, 0.5), (3, 0.5)] + [(h, 2.0) for h in range(4, 24)])
    plan = _cp(price_hours=prices, soc_now=50.0)
    bought = [h["price_kwh"] for s in plan.sessions for h in s.hours]
    assert bought
    assert 0.9 not in bought, "the more expensive cheap hour must not be bought"
    assert plan.threshold_start == 0.5


def test_top_up_respects_survival_deadline():
    """A cheap hour beyond the survival window is not grabbed for the top-up.

    Heavy drain (80 %/day) collapses the survival window to a few hours; the
    cheap hour deep in the forecast must not be selected — the floor is
    protected by charging the cheap hours inside the window instead, and the
    simulated trajectory never breaches the floor.
    """
    prices = _pts(
        [(h, 0.5) for h in range(0, 7)]
        + [(7, 2.0), (8, 2.0), (9, 2.0), (10, 0.1)]
        + [(h, 2.0) for h in range(11, 24)]
    )
    plan = _cp(
        price_hours=prices,
        soc_now=25.0,
        min_soc=5.0,
        max_soc=80.0,
        daily_consumption_pct=80.0,
    )
    assert plan.sessions
    bought_starts = {h["start"] for s in plan.sessions for h in s.hours}
    # Hour 10 (0.1) lies beyond the survival window (~hour 7): never selected.
    assert BASE + timedelta(hours=10) not in bought_starts
    assert plan.threshold_start == 0.5

    # Simulate the trajectory: the floor is never breached.
    soc = 25.0
    min_soc_seen = soc
    for h in prices:
        if h.start in bought_starts:
            soc = min(80.0, soc + RATE)
        else:
            soc -= 80.0 / 24.0
        min_soc_seen = min(min_soc_seen, soc)
    assert min_soc_seen >= 5.0 - EPSILON


# ---------------------------------------------------------------------------
# Daily consumption learner
# ---------------------------------------------------------------------------


def test_observe_consumption_records_drop_and_ignores_charge():
    """SOC drops are recorded per local day; rises (charging) are ignored."""
    learner = helper.ConsumptionLearner()
    t0 = BASE  # Thursday 00:00 UTC
    learner = helper.observe_consumption(learner, 100.0, t0, UTC)
    learner = helper.observe_consumption(learner, 80.0, t0 + timedelta(hours=10), UTC)
    assert learner.days == {"2026-09-17": 20.0}
    # Rising reading (charging): anchor moves, nothing is recorded.
    learner = helper.observe_consumption(learner, 90.0, t0 + timedelta(hours=20), UTC)
    assert learner.days == {"2026-09-17": 20.0}
    assert learner.last_soc == 90.0
    # Only the drop counts: 20 %/day on the single observed day.
    learned = helper.learned_daily_consumption(learner, min_days=1)
    assert learned is not None
    assert abs(learned - 20.0) < EPSILON


def test_learned_daily_consumption_cold_start_none():
    """Fewer than ``min_days`` observed days -> no learned value yet."""
    learner = helper.ConsumptionLearner()
    assert helper.learned_daily_consumption(learner) is None
    learner.days = {"2026-09-17": 20.0, "2026-09-18": 10.0}
    assert helper.learned_daily_consumption(learner) is None


def test_learned_daily_consumption_rolling_average():
    """The learned value is the mean daily drop over the observed days."""
    learner = helper.ConsumptionLearner()
    t0 = BASE
    # Day 1: 100 -> 90 (drop 10).
    learner = helper.observe_consumption(learner, 100.0, t0, UTC)
    learner = helper.observe_consumption(learner, 90.0, t0 + timedelta(hours=2), UTC)
    # Day 2: charge back to 100 (ignored), then 100 -> 80 (drop 20).
    learner = helper.observe_consumption(learner, 100.0, t0 + timedelta(days=1), UTC)
    learner = helper.observe_consumption(
        learner, 80.0, t0 + timedelta(days=1, hours=4), UTC
    )
    # Day 3: 100 -> 70 (drop 30).
    learner = helper.observe_consumption(learner, 100.0, t0 + timedelta(days=2), UTC)
    learner = helper.observe_consumption(
        learner, 70.0, t0 + timedelta(days=2, hours=5), UTC
    )
    assert len(learner.days) == 3
    learned = helper.learned_daily_consumption(learner)
    assert learned is not None
    assert abs(learned - 20.0) < EPSILON


# ---------------------------------------------------------------------------
# Uniform daily drain (weekends included)
# ---------------------------------------------------------------------------


def test_compute_plan_uniform_drain_on_weekend():
    """With ``daily_drain_uniform`` the battery also drains on weekends.

    ``usage_days="weekdays"`` normally means no drain on Saturday/Sunday; the
    uniform-drain mode drains every hour regardless, so the plan must charge
    during the weekend — while without it nothing is needed at all.
    """
    # Flat cheap prices across the whole weekend (Sat 00:00 + 48 h).
    prices = _pts([(48 + h, 0.5) for h in range(48)])
    saturday_morning = BASE + timedelta(days=2, hours=8)  # Saturday 08:00
    common = dict(
        price_hours=prices,
        soc_now=50.0,
        min_soc=20.0,
        max_soc=50.0,  # already at target: only drain can force charging
        daily_consumption_pct=60.0,
        usage_enabled=True,
        usage_days="weekdays",
        usage_away_start="07:00",
        usage_away_end="17:00",
        usage_timezone=UTC,
        now=saturday_morning,
    )
    uniform = _cp(**common, daily_drain_uniform=True)
    assert uniform.sessions, "uniform drain must force weekend charging"
    assert uniform.sessions[0].start.weekday() >= 5

    plain = _cp(**common, daily_drain_uniform=False)
    assert plain.sessions == [], "no weekend drain -> nothing to charge"


# ---------------------------------------------------------------------------
# Run standalone
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import traceback

    failures = 0
    passed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                passed += 1
                print(f"PASS  {name}")
            except Exception:  # noqa: BLE001
                failures += 1
                print(f"FAIL  {name}")
                traceback.print_exc()
    print(f"\n{passed} passed, {failures} failed")
    sys.exit(1 if failures else 0)