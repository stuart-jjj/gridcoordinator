# Grid Coordinator

Grid Coordinator is a Home Assistant custom integration that runs a 10-second
control loop to steer a Voltx battery inverter so household grid import/export
tracks an EMHASS MPC setpoint.

[![Open your Home Assistant instance and add this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=stuart-jjj&repository=gridcoordinator&category=integration)

## What it does

- Reads live grid power and EMHASS target power.
- Normalizes sign conventions so control logic always uses:
	- positive = importing from grid
	- negative = exporting to grid
- Computes battery charge/discharge command with safety constraints:
	- SOC limits
	- inverter max charge/discharge limits
	- ramp limiting per control tick
	- hard grid import/export limits
- Writes setpoints to Voltx entities in Home Assistant.
- Exposes diagnostic sensors via coordinator data.

## Core behavior

- Update cadence: every 10 seconds.
- If the integration enable entity is off, the coordinator stops active tracking
	and leaves inverter behavior in self-consumption mode.
- If the EMHASS plan is stale, the controller falls back to a safe behavior.
- Around near-zero target, a self-consumption deadband avoids unnecessary
	command chatter.

## Manual override service

The integration provides `grid_coordinator.set_mode` to temporarily override
normal EMHASS tracking.

Supported modes:
- `auto`: cancel override and resume EMHASS tracking
- `self_consume`: force inverter self-consumption behavior
- `hold_soc`: hold battery around 0W charge/discharge
- `force_charge`: force charging (optionally with `power_w`)
- `force_export`: force discharge/export (optionally with `power_w`)
- `disabled`: stop coordinator writes to inverter

Common fields:
- `power_w` (optional for force modes)
- `duration_minutes` (default 60)
- `bypass_soc` (optional, force modes only)

## Price window

During forecast price spikes the coordinator stops following the EMHASS plan and
decides for itself, every tick, whether to export at full power, hold, or charge.
Prices come from the Amber Express integration's `detailedForecast` attribute.

- A *window* opens when an interval within the lookahead (default 4 h) could reach
  the spike threshold (default $1.00/kWh on the top of the feed-in forecast range)
  or is flagged by Amber as a potential or actual spike.
- Energy to run the house until the window ends plus a margin (default 2 h), or
  until a set clock time, is kept back. What is left is the surplus.
- The surplus goes to the best-priced intervals first, each at full export power
  from both batteries. If the current interval is one of them, the coordinator
  exports; otherwise it holds.
- If intervals that could spike are left without energy and buying now is cheap
  enough against their predicted price, it charges at full power.

### What a hold does

A hold keeps the batteries for the spike: they carry the house and are not
drained for anything else.

- **An EV charging.** The car gets the solar first. The grid supplies only the
  part of the car's draw that solar can't cover; the batteries charge only with
  the solar the car leaves, and never discharge into the car. This suits a car
  whose charge rate is set from the solar by someone else (e.g. Amber SmartShift,
  which sets the car to roughly solar minus a house reserve and does not slow the
  car to make room for the batteries). Since 2026.12.5; before, a hold put the
  car's whole draw on the grid and gave its solar to the batteries (2026-12-22:
  the batteries charged at 4.5 kW while the car bought 3.9 kW at 50c).
- **An EMHASS plan that charges.** For most hold reasons (below the minimum sell
  price, outranked, no surplus, uneconomic) a fresh plan's charge is let through,
  so a hold doesn't freeze charging toward an SOC target. The charge never pushes
  the grid past the import the plan itself expects (or the hold's own target, if
  larger): a plan charging "from solar" at zero grid that the solar doesn't cover
  is not bought at the peak price, while a plan that means to import still gets
  its charge. Since 2026.12.6; before, it was capped only by the import limit
  (2026-12-22: 1.1 kW bought at 47c). `hold_charge_too_dear` and
  `hold_soc_ceiling` still block the plan's charge.

The reason sensor's `plan_charge_passed_w` / `plan_charge_blocked_w` attributes
show how much of the plan's charge a hold let through or stopped.

Every decision carries a reason: `sensor.grid_coordinator_price_window_reason`
holds a code (`export_allocated`, `hold_outranked`, `charge_shortfall`, ...) and
its attributes hold a sentence with the figures and the per-interval working.

The feature is off until its enable entity, both Amber Express entities and an
expected house load entity are set in the options flow's Price Window step. It
starts in **shadow mode** (reports, does not control) until the shadow entity is
turned off. The manual override and the enable gate still take precedence.

## Configuration

Configured from the UI config flow and options flow.

Main controller options include:
- import limit (W)
- export limit (W)
- ramp step (W per tick)
- plan stale timeout (minutes)
- MPC sign inversion toggle
- self-consumption mode name
- self-consumption deadband (W)
- tracking deadband (W)
- testing mode toggle

Entity IDs are configurable for all required inputs and outputs, including grid
power, MPC target, battery SOC/limits, enable gate, inverter command entity,
and inverter work mode entity.

## Installation

Install as a custom integration in Home Assistant, then add Grid Coordinator
from Settings > Devices & Services.

HACS custom repository quick link:

[Add repository to HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=stuart-jjj&repository=gridcoordinator&category=integration)

If you are developing this repo locally, see the devcontainer setup notes in `CLAUDE.md` (not tracked in the repo — available in the local workspace).

## Development

Run inside the devcontainer:

```bash
scripts/setup
scripts/develop
scripts/lint
```

Notes:
- Python source changes require a full Home Assistant restart.
- Config/options and translation changes can be picked up with integration
	reload.
