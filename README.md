# Smart Charging — plan-based EV charging for Home Assistant

> ⚠️ This integration is the **brain** that decides *when* and *how much* to
> charge your EV based on spot prices and the car's battery state. It writes
> only your car's own charge switch (`switch.<car>_charge`, on/off) and
> **never** the load current (`available_current`) — that is the sole
> domain of your load-balancing automation/blueprint (e.g. the svenakela
> charger-balancing blueprint).

Plan when and how much to charge your EV from hourly spot prices (from your
**spot price forecast** sensor) and the car's battery state. **No manual
price thresholds are needed** — the integration derives "cheap" from the
forecast itself and charges only up to the battery limits you set.

## How it works

- **Battery floor (`min_soc`)** — the plan never lets the *projected* charge
  level drop below this. If cheap hours aren't coming in time, charging is
  forced at whatever price is needed to protect the floor (you arrive at 25 %
  with a 20 % floor and a long trip coming up → it buys the cheapest hours it
  can afford).
- **Charge target (`max_soc`)** — normal upper limit. Regular charging stops
  here, even mid-window: no overcharging to battery-unhealthy levels.
- **Daily consumption (`%`/day)** — your average battery use (e.g. the daily
  commute). Together with the floor, it decides *when* charging is actually
  needed, so you buy as few kWh as possible.
- **Weekly 100 % boost** (optional) — tick the box and the integration
  schedules the **cheapest window in the whole forecast** (up to 14 days) to
  charge the battery to 100 %. It usually lands on the weekend's cheapest
  night; if a mid-week day is cheaper, it "seizes the opportunity" instead.
  A cooldown (default **5 days**) is enforced since the last 100 % charge —
  better to charge to 100 % less often than too often. The cooldown restarts
  automatically when the car reports ~100 %. An optional **deadline**
  (**off by default**, `0`) works the other way: setting e.g. **14** enforces
  "at least one full charge per 14 days", so the cheapest window can never
  slide forward indefinitely — the search is capped at the deadline and an
  already-overdue anchor simply starts a fresh interval from now (no forced
  immediate charge).
- **Derived thresholds** — "cheap hours" are the bottom ~25 % of the forecast
  (capped at the mean). The top-up does not buy them in chronological order:
  the **cheapest** of the cheap hours are selected first (by price, then
  start) until the need is covered, bounded by the survival window (the hours
  the battery survives without charging) and — with a known next departure —
  by that departure. The prices actually paid are exposed as
  `threshold_start` / `threshold_stop` on the plan sensor.
- **Automatic daily-consumption learning** — with "Learn daily consumption
  automatically" on (the default), the integration learns your average daily
  battery use from observed SOC drops (charging is excluded: rising readings
  only move the anchor). The learned value is drained **uniformly over every
  day — weekends included** — when the away-window model is enabled, so the
  plan stays realistic on non-commute days. The configured daily consumption
  acts as the seed and fallback until enough days (at least 3 of the last 14)
  have been observed. What was learned is exposed on the plan sensor as
  `learned_daily_consumption_pct`, `daily_consumption_source` ("learned" or
  "configured") and `consumption_observed_days`.

## Repository layout

```
custom_components/smart_charging/   the Home Assistant integration
tests/test_helper.py                unit tests (pytest)
dryrun.py                           standalone plan check (pure stdlib)
hacs.json                           HACS metadata
```

## Installation via HACS

1. Install **HACS** if you do not have it yet.
2. **HACS → ⋯ (top right) → Custom repositories** → add
   `https://github.com/daniel-jo/smart-charging` → category **Integration** →
   **Add**.
3. **HACS → Integrations → Smart Charging → Download** (use *Redownload* when
   updating) → **Restart Home Assistant**.
4. **Settings → Devices & Services → Add Integration → “Smart Charging”**.
5. Follow the two-step setup:
   1. **Entities** — pick the **Spot price forecast sensor**
      (`sensor.spot_price_<AREA>_forecast`), your **car battery SOC sensor**
      (0–100 %), the **car charge switch** (`switch.<car>_charge`, start/stop)
      and the **home charger mode sensor**
      (`sensor.*_charger_mode`, guard + write gate — required).
   2. **Parameters** — set the battery limits and preferences below.
6. The integration starts in **Planläge (test)** mode — see below.

In Live, nothing is ever written unless **the home charger gate** holds: the
home box reports a car — *home and plugged* (`connected_requesting`,
`connected_charging` or `connected_finished`). Miss it and only the plan
previews; no `switch.turn_on`/`turn_off` happens. The car's own charging
state is never used for this — a car integration polls the maker's cloud
minutes apart and gives stale/wrong data, so the always-online box is the
sole source.

### Parameters

| Field | Meaning |
|---|---|
| Minimum battery level (%) | Floor — never plan below this |
| Maximum battery level (%) | Normal charging target (e.g. 80) |
| Battery capacity (kWh) | Needed to convert kW→% (e.g. 77) |
| Max charger power (kW) | e.g. 11 |
| Price currency | Labels the prices; nothing is converted |
| Charge to 100 % weekly | Enable the cheapest-window boost |
| Min. days between 100 % charges | Cooldown, default 5 |
| Max. days between 100 % charges | Deadline — at least one full charge per interval; **off by default (0)**, e.g. 14 = one full charge per 14 days |
| Continuous usage (checkbox) | The car has regular away-times — see below |
| Applies to | `weekdays` (Mon–Fri) or `all days` — only used when Continuous usage is on |
| Usually away from / until | The window the car is normally gone — the **from** time is the new ready-by |
| Daily battery use (%/day) | Average daily consumption (e.g. 15); spread over the away hours only |
| Use last known battery level (h) | Max age of a remembered SOC (default 12): the plan survives while the car reports no SOC |
| Assumed battery level (%) | Last resort (default 50): used when no SOC is known at all — a plan is always produced |

### Continuous usage (optional)

Ticking **"Continuous usage"** (`Kontinuerlig körning`) replaces the daily
ready-by model with your weekly rhythm. All fields live on the **same
parameters page** (no extra step) — the away-fields are only required and
only used while the checkbox is on:

- **Applies to** — `weekdays` (Mon–Fri) or `all days`.
- **Usually away from / until** — the window the car is normally gone.

- While the car is **home** (`away until` → `away from`) it may charge; while
  it is **away** it never charges.
- The **"from" time is the new "ready by"**: charging must be *complete* before
  it (minute precise), because that is when the car leaves.
- **The daily consumption is used only while the car is away** — parked at home
  the battery stays put, so `daily battery use` is spread over the away hours.
- On **non-applicable days** (weekends with `weekdays`) the car is home all day:
  no consumption.
- While away, the summary reads `Borta t.o.m. HH:MM — …`.

### SOC gaps (car away, sensor offline)

Many car integrations report `unknown`/`unavailable` while the car is gone —
instead of dropping the plan ("Ingen SOC-data"), the integration remembers the
last valid SOC reading and projects it forward through the away-window (the
same drain model as above). The plan — in **both** Plan and Live mode — stays
intact during the daily commute. The new `soc_source` attribute on
`sensor.smart_charging_plan` tells you where the value came from: `sensor`,
`remembered` (unchanged) or `projected` (drained through the away-window).

- The reading expires after **Use last known battery level (h)** (default 12 h).
- When **no SOC was ever seen** (fresh start, sensor never reporting) the
  **Assumed battery level** (default 50 %) is used instead — a guess, not a
  measurement — so a plan is *always* produced in both Plan and Live mode.
  The summary is then prefixed `Antagen N %` and `soc_source` is `"assumed"`;
  a real reading replaces it as soon as it appears.
- The weekly-100 % detection and the measured Live statistics always use the
  fresh sensor reading — only the *planning* input falls back.

## Modes

| Mode | State | Plan calc | Zaptec calls | Use case |
|---|---|---|---|---|
| **Av** | `sensor.smart_charging_plan` = `"Av"` | No | Never | Manual/off |
| **Planläge (test)** | Plan + logbook | Yes | **No** | Verify decisions risk-free; a plan is also built while the car is disconnected |
| **Live** | Plan + logbook | Yes | Yes — only while connected | Enable charging |

The plan is always only *information* — it never touches the charger by
itself, and it is always built (in every mode), even while the car is
disconnected. A disconnected car in **Live** still gets its sessions and
calendar events; only the action is neutralised, and the missing cable stays
visible in the summary (`Ej inkopplad — …`), with the decision sensor at
`none`. Only **Live** writes to the car (its own charge switch on/off), and
only for a car that reports as home-and-connected: the write gate lives
where the writes happen (`_maybe_act` + the plug-in guard), never in the
plan itself.

### Plug-in guard (Live): the car may not auto-start outside the plan

Many cars begin charging the moment the cable goes in — even before the
cheap night window. The plan alone cannot stop that (before the first
session its action is `resume`), so Live keeps a small plug-in guard:

"Home-and-connected" needs the home charger box: it must report a car in
(`connected_requesting`, `connected_charging` **and**
`connected_finished`) for anything — the plan's dispatch and the plug-in
guard alike — to write to the car. The car integrations themselves are
never used for this: they poll the maker's cloud minutes apart and give
stale/wrong data, so both the gate and the guard run on the always-online
box.

### Plug-in guard (Live): the car may not auto-start outside the plan

Many cars begin charging the moment the cable goes in — even before the
cheap night window. The plan alone cannot stop that (before the first
session its action is `resume`), so Live keeps a small plug-in guard driven
by the home charger box (`sensor.*_charger_mode`), which is always online
and reports in near real time:

- On the **plug-in edge** (the box leaves `disconnected`) a **5 min grace
  window** starts.
- Charging that **appears inside the grace window, outside any planned
  session**, is treated as the car's **auto-start** and is **stopped until
  it sticks** (car charge switch off, logged in the logbook). The very
  first `turn_off` is sent **unconditionally** — never gated on the car's
  own charge switch, which may still read `off` from cloud lag while the
  car is actually charging (the box is the proof).
- If the stop **did not stick** (rejected command, or the switch has not
  synced yet), the guard **retries for up to 10 minutes**, re-checking the
  box every **60 s** instead of waiting for the next state-change event or
  the 15-minute periodic tick: switch `on` → stop again, switch `off` →
  all good (nothing sent), unreadable → best-effort try. After 10 minutes
  the retries end and the charge is left alone.
- Charging that appears **after the window** is treated as a **manual user
  start**: `manual_override` (a plan-sensor attribute) is set and the
  integration **backs off entirely** — the plan still previews, but no
  `stop` is executed.
- A charge that ran **inside a planned session** is remembered as the plan's
  own (`plan_charge`), so a charger that keeps running when the window
  closes is **stopped like the plan wants** — it is never misread as a
  manual start at the session boundary. The stop retries on the same 60 s
  beat as an auto-start stop; a manual start made *before* the window keeps
  its manual flag through the session and is still left alone.
- The override clears when **charging stops** (`connected_finished`) or the
  **cable is unplugged** — whichever comes first. Control returns to the
  plan.
- Charging **inside a planned session** is never touched, and nothing is
  ever issued from the very first observation (e.g. right after an HA
  restart), so an ongoing charge is never killed blindly.
- A transient `unknown` / `unavailable` box read keeps the guard's last
  known state (warned once per gap) instead of resetting it, so a later
  plug-in edge is still detected — a sensor blip can no longer turn a
  plug-in auto-start into an untouchable "manual" charge.
- Without a configured home charger mode sensor the guard has nothing to
  stand on and stays hands-off (a warning is logged — once the guard knows
  the sensor exists it also warns while the reading is missing).
- The car's own charging state is never used — car integrations poll the
  maker's cloud (Tesla Fleet: every 10 minutes, 15 when the car sleeps) and
  give stale/wrong data, so the guard would misclassify auto-starts as
  manual starts on car data alone.

A scheduled `resume` is additionally **never executed before its time**
(`next_action.at`). Once the window opens the dispatcher makes sure charging
is **on** for the whole session (the plan then reads `none` with reason
`charging`/`boost`), and never once `max_soc` is reached (the weekly 100 %
boost, which deliberately charges past `max_soc` on its own window, is the
only exception).

Switch modes via `select.smart_charging_mode` or the HA Services → Developer
Tools. The chosen mode is **remembered in the config entry** and survives
Home Assistant restarts, integration reloads and integration updates.

## Entities

| Entity ID | Type | Purpose |
|---|---|---|
| `sensor.smart_charging_plan` | sensor | Human-readable summary + attributes below |
| `sensor.smart_charging_decision` | sensor | `resume`/`stop`/`none` + `reason` |
| `select.smart_charging_mode` | select | Av / Planläge (test) / Live |
| `calendar.smart_charging_plan` | calendar | Every planned session as a calendar event |
| `sensor.smart_charging_plan_energy` | sensor | kWh "charged" in Plan mode (**simulated**) |
| `sensor.smart_charging_plan_saving` | sensor | Money saved vs the day average (simulated) |
| `sensor.smart_charging_plan_avg_price` | sensor | Average price paid per kWh (simulated) |
| `sensor.smart_charging_live_energy` | sensor | kWh actually charged in Live mode |
| `sensor.smart_charging_live_saving` | sensor | Money saved vs the day average (Live) |
| `sensor.smart_charging_live_avg_price` | sensor | Average price paid per kWh (Live) |

### `sensor.smart_charging_plan` attributes

```json
{
  "planned_sessions": [{"start": "...", "end": "...", "power_kw": 11.0,
                          "avg_price_kwh": 0.567, "is_boost": false, "hours": [...]}],
  "planned_hours": [{"s": 1789603200, "p": 0.56, "kw": 11.0, "b": 0},
                    {"s": 1789606800, "p": 0.61, "kw": 11.0, "b": 0}],
  "next_action": {"action": "resume", "at": "...", "reason": "cheap_window"},
  "mode": "plan",
  "currency": "SEK",
  "soc_now": 60.0,
  "soc_source": "sensor",
  "min_soc": 20.0,
  "max_soc": 80.0,
  "daily_consumption_pct": 15.0,
  "threshold_start": 0.55,
  "threshold_stop": 0.95,
  "boost_scheduled": true,
  "last_full_charge": "...",
  "next_boost_after": "...",
  "boost_deadline": "...",
  "usage_enabled": true,
  "usage_days": "weekdays",
  "usage_away_start": "07:00",
  "usage_away_end": "17:00",
  "usage_next": "...",
  "day_prices": [{"date": "2026-09-17", "min_kwh": 0.5, "max_kwh": 1.3, "avg_kwh": 0.9}],
  "updated": "..."
}
```

`planned_hours` is a flat per-hour list of the hours the plan intends to
charge — one entry per hour with the same compact `{"s": epoch, "p": price}`
shape as the spot-price forecast sensor, plus `kw` (charging power) and `b`
(`1` for the weekly boost). It makes the *future* plan trivial to chart.

`threshold_start`/`threshold_stop` are **derived** from the hours actually
selected — they are information, never input.

## Charging statistics — how much you charge, save and at what price

Three numbers are tracked **separately per mode** (`sensor.smart_charging_plan_*`
for the simulated test and `sensor.smart_charging_live_*` for real charging):

- **Energy (kWh)** — with `device_class: energy` + `state_class: total_increasing`,
  so Home Assistant's recorder keeps the history and the Energy dashboard picks
  them up.
- **Saving** — money saved *versus the day's average price* of the same day
  (from the forecast sensor's `days` attribute; falls back to the mean of the
  whole forecast). A forced expensive hour (battery floor) correctly shows a
  *negative* contribution.
- **Average price** — the energy-weighted average of what was paid per kWh.

### Plan mode = simulation

While in **Planläge (test)** the accumulated totals are **simulated**: every
planned hour that passes is counted as charged (`power_kw × duration` at that
hour's price), minute-precise for the currently ongoing hour. This is fully
disconnected from the car — exactly the overview you want before going live.

### Live mode = measurement

In **Live** the energy is **measured**. Configure the optional
**Charging energy sensor** in the options (e.g. your Zaptec charging-energy
sensor in kWh, or a kW power sensor — both units are auto-detected). While the
integration drives a charging session it samples the sensor every 60 seconds
and accrues the measured kWh at the price of the clock hour it is measured in.

Without a configured energy sensor the SOC fallback is used (SOC delta ×
battery capacity per session, same architecture as the energy accrual). The
`source` attribute on the sensors tells you which it was (`energy_sensor`,
`soc` or `simulation`).

> **Note:** with a cumulative energy sensor, the first ~≤15 min of a session
> (between switching the car *on* and the next plan recompute) are usually
> included thanks to a baseline sampled at resume time — but energy consumed
> before the integration first detects the charge may be missed.

### Reset

Use the `smart_charging.reset_statistics` service to zero the counters
(`mode`: `plan`, `live` or `all`), e.g. at the start of every month or after a
test period. Reset does not re-accrue history.

### Dashboard example

```yaml
type: entities
entities:
  - entity: sensor.smart_charging_plan_energy
  - entity: sensor.smart_charging_plan_saving
  - entity: sensor.smart_charging_plan_avg_price
  - entity: sensor.smart_charging_live_energy
  - entity: sensor.smart_charging_live_saving
  - entity: sensor.smart_charging_live_avg_price
```

The `energy` sensors also appear in the Energy dashboard, and the `avg_price`
sensors render a price-per-kWh history from the recorder.

## Price data format

The integration reads the forecast sensor's `hours` attribute in compact
format, one entry per hour:

```json
{"s": 1789603200, "p": 0.8}
```

- `s` — unix epoch (seconds or milliseconds)
- `p` — price per kWh in your chosen currency (never converted)

The optional `days` attribute (`date`, `min_kwh`, `max_kwh`, `avg_kwh`) is
used for the per-day stats on the sensor. The forecast typically covers up to
14 days (a *long* horizon is what lets the boost pick the cheapest day of the
week — your sensor's "forecast period" option).

## Development & testing

```bash
python3 -m pytest tests/ -v              # unit tests
python3 tests/test_helper.py              # standalone (no pytest)
python3 dryrun.py                        # dry-run with a built-in sample
python3 dryrun.py --sample > prices.json  # sample price fixture
python3 dryrun.py --prices prices.json    # dry-run against price data
python3 dryrun.py --weekly-full           # demo the weekly 100 % boost
```

## Contract (do not break)

- Entity IDs: `sensor.smart_charging_plan`, `sensor.smart_charging_decision`,
  `select.smart_charging_mode`, `calendar.smart_charging_plan`.
- **Writes**: only the car's own charge switch (`switch.*_charge`,
  turn_on/off).
- **Never writes**: `number.*_available_current` — that belongs to the
  load-balancing blueprint.

## Releasing

1. Bump `version` in `custom_components/smart_charging/manifest.json` **and**
   `custom_components/smart_charging/const.py`.
2. Commit, tag `v<version>`, push, and create a GitHub Release.

## Support

Open an issue at <https://github.com/daniel-jo/smart-charging/issues>.