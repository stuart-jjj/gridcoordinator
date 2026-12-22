# Grid Coordinator — Configuration Reference

## Setup overview

Configuration is split across three steps in the UI (Settings → Integrations → Add Integration → Grid Coordinator):

1. **Controller parameters** — tunable values that control how the loop behaves
2. **Entity IDs** — which HA entities the coordinator reads and writes (skipped in testing mode)
3. **Solax entity IDs** — Solax-specific entities; leave `entity_solax_soc` blank to disable Solax entirely

All parameters are editable after setup via the integration's **Configure** button (options flow). Python source changes require a full HA restart; options-only changes only need an integration reload.

---

## Sign conventions

Before configuring, understand the sign conventions used throughout:

| Signal | Positive means |
|---|---|
| Grid power sensor | Importing from grid |
| `mpc_grid_power` (EMHASS) | Importing from grid (default) |
| `mpc_battery_power` (EMHASS) | Discharging battery (default) |
| Voltx command | Discharging (battery → AC) |
| Solax `remotecontrol_active_power` | **Charging** (opposite of coordinator convention — negated automatically on write) |

If your EMHASS instance uses the opposite convention (positive = export / positive = charge), enable the relevant sign-invert flags below.

---

## External dependency: EMHASS runner

This integration **consumes** the EMHASS MPC plan — it reads `sensor.mpc_grid_power` and `sensor.mpc_batt_power` (see [Entity IDs](#entity-ids)) every 10 s and tracks them. It does **not** produce them. You must run EMHASS yourself and publish the result into those `sensor.mpc_*` entities on a schedule. The integration only applies `plan_stale_minutes` if those sensors stop updating.

A typical setup is a time-pattern automation that calls a script, which calls a [pyscript](https://github.com/custom-components/pyscript) function to build the forecasts, run the EMHASS optimiser, and publish the sensors:

```
automation (time_pattern /5 min)  →  script  →  pyscript.generate_emhass_mpc  →  sensor.mpc_*
```

### Startup-race guard

pyscript registers its `pyscript.<function>` services *dynamically*, only once the pyscript integration has finished loading. If your runner fires during the Home Assistant startup window — before pyscript is ready — HA reports:

> The automation … has an unknown action: `pyscript.generate_emhass_mpc`.

This is a benign timing race: the service appears a few seconds later and the runner works for the rest of the session. The goal is to skip the call cleanly until the service exists.

There is **no template function to test for a service/action** (`has_service` does not exist — a `condition: template` that references it throws, which HA scores as `false`, so the runner would skip *every* time). `continue_on_error: true` does **not** help either: `ServiceNotFound` is on Home Assistant's explicit re-raise list and is never suppressed.

The reliable signal is one pyscript sets itself. Add a readiness sentinel at the top level of the `.py` file that defines `generate_emhass_mpc` (module-level code runs the moment pyscript finishes compiling the file — i.e. exactly when the service becomes callable):

```python
state.set("pyscript.emhass_runner_ready", "on")
```

Then guard the **script** (this protects every caller) with a `condition` as its first step — a script stops without error when a sequence condition is false, and `states()` of a not-yet-created entity returns `unknown`:

```yaml
sequence:
  - condition: template
    value_template: "{{ states('pyscript.emhass_runner_ready') == 'on' }}"
    alias: Skip until pyscript has loaded (avoids startup race)
  # … remaining steps (read settings, call pyscript.generate_emhass_mpc, publish) …
```

Missing one cycle during boot is harmless — the next scheduled run fires once pyscript is up, and `plan_stale_minutes` (default 20 min) tolerates several missed solves.

> **Cleaner alternative:** move the schedule *into* pyscript with a `@time_trigger` decorator and drop the HA automation/script. A pyscript time-trigger cannot fire until pyscript has loaded, so the race disappears by construction.

---

## Controller parameters

### Grid limits

**`import_limit`** (default: 12000 W)
Hard ceiling on grid import. The coordinator will never write a Voltx command that would cause projected import to exceed this value. Also bounds Solax commands in priority-2 mode.

**`export_limit`** (default: 10000 W)
Hard ceiling on grid export. Same role as `import_limit` on the export side.

Both limits act as a final safety clamp that overrides all other logic — they are non-negotiable and always applied last.

---

### EMHASS plan

**`plan_stale_minutes`** (default: 20 min)
How long without an update from the EMHASS MPC sensor before the plan is treated as stale. When stale, the grid target and battery setpoint are both zeroed and the coordinator reports `stale_plan` mode, which falls through to self-consumption if both are within `self_consumption_deadband`. 20 minutes covers 4 missed 5-minute EMHASS solve cycles.

**`mpc_sign_inverted`** (default: false)
Set true if your `mpc_grid_power` sensor uses injection convention (positive = export). Negates the value before use.

**`mpc_batt_sign_inverted`** (default: false)
Set true if your `mpc_battery_power` sensor uses charging convention (positive = charge). Negates the value before use.

---

### Two-tier control

The coordinator runs a two-tier control loop every 10 seconds:

```
raw_cmd = mpc_batt_cmd + tier2_gain × (grid_actual − grid_target)
```

**Tier 1** (`mpc_batt_cmd`) executes the EMHASS optimiser's battery decision variable directly. **Tier 2** adds a proportional correction for the gap between the EMHASS forecast and actual grid conditions this tick.

**`tier2_gain`** (default: 0.5)
Scales the tier-2 grid-error correction. At 1.0, the full instantaneous error is applied each tick, which can cause a 2-tick oscillation when the ramp step is the binding constraint. At 0.5 (default), the error halves each tick and converges smoothly in 3–4 ticks (~30 s). Lower values converge more slowly but are more stable. Raise it if grid tracking feels sluggish; lower it if you see hunting.

**`ramp_step`** (default: 1500 W/tick)
Maximum change in the Voltx command between ticks (10 s). Smooths large step changes in the EMHASS plan or tier-2 correction. The grid-safety clamp can override the ramp if needed to stay within `import_limit` / `export_limit`.

---

### Grid priority (deadbeat tracking)

The two-tier controller anchors the battery to the EMHASS battery setpoint (`mpc_batt_cmd`) and applies only a *damped* fraction of the grid error. This makes battery tracking accurate but leaves a **steady-state grid offset** when actual load deviates from the forecast:

```
residual grid error = forecast_error / (1 + tier2_gain)
```

At `tier2_gain = 0.5` that is one third of any forecast error persisting as grid import — undesirable in high-price periods when EMHASS targets zero import.

**Grid priority** replaces the two-tier blend with **deadbeat grid tracking**:

```
raw_cmd = uncontrolled − grid_target
```

This anchors on uncontrolled power instead of the battery setpoint, driving grid to `grid_target` in a single ramp-limited step with **zero steady-state offset and no hunting** (the `+prev_cmd` inside `uncontrolled` cancels the `−cmd` feedback term, giving eigenvalue 0). The battery absorbs whatever the load actually is; the EMHASS battery plan is ignored while active.

It engages two ways (OR):

**`grid_priority_band`** (default: 0 W = auto-trigger disabled)
When > 0, grid priority engages automatically whenever `|grid_target| ≤ band`. Set to e.g. 50 W to activate during EMHASS zero-import periods.

**`entity_grid_priority`** (optional entity ID)
When the referenced boolean entity is `on`, grid priority is forced regardless of the band. Wire it to a manual `input_boolean` or a price-derived template binary sensor (e.g. "on when import price > X"). Leave blank to rely only on the band.

While active, the coordinator reports mode `grid_priority`. SOC, inverter, ramp, and grid-safety constraints still apply, and Solax behaves exactly as in normal tracking (tier-1 share, or priority-2 if Voltx hits a constraint).

---

### Deadbands

There are four distinct deadbands, each serving a different purpose:

#### `self_consumption_deadband` (default: 50 W)

**Purpose:** Whole-coordinator off-switch when nothing meaningful needs to happen.

When `|grid_target|` is within this threshold of zero, the coordinator hands control to the Voltx inverter's native self-consumption firmware and reports `self_consumption` mode. This also fires when the plan is stale (both targets are forced to zero first).

Setting this to 0 W means the coordinator always tries to track even tiny targets. Raising it reduces unnecessary Modbus activity during periods when EMHASS is effectively saying "do nothing."

#### Self-consumption handoff

The handoff to native self-consumption depends **only on the grid target**: whenever `|grid_target|` is within `self_consumption_deadband` (plus a 25 W exit margin once active) the Voltx runs its native mode, whatever the EMHASS battery plan is — charging, idle or discharging, and whether or not the battery is actually keeping up with a charging plan. At a ~0 W target native self-consumption absorbs surplus solar and covers the load, and unlike tracking it never imports from the grid to fill the battery (a cloud that cuts PV below a planned charge used to cost a few minutes of multi-kW import).

**`sc_min_dwell_seconds`** (default 120 s). After the handoff turns on or off it is locked for this long, so one noisy EMHASS republish cannot flip it and flip it straight back. A grid limit breach, Voltx control being switched off, an EV charging, or a stale plan bypasses the lock (an EV charging also keeps the handoff off, so the car is served from the grid rather than by draining the battery).

**Solax during the handoff.** Solax's own native self-consumption mode does not work, so while Voltx is handed off the coordinator keeps commanding Solax as a share of the combined battery power (`solax_mode` = `follow_voltx`), using the same SOC-balance share as normal tracking and the existing grid-safety, SOC and inverter limits. It always has the same sign as Voltx. It needs the Voltx battery power sensor (`entity_voltx_battery_power`, default `sensor.voltx_battery_battery_power`, positive = discharge); if that sensor is unavailable, or Solax control is off, Solax is released.

**Trade-off.** Nothing hands control back to tracking because the battery is far from its plan while the target stays near zero, so SOC can drift from the EMHASS trajectory; EMHASS re-plans every 2 minutes and is expected to correct it.

**Removed in 2026.10.2:** `sc_battery_tolerance`, `sc_discharge_handoff` and `sc_power_smoothing_seconds` no longer exist (the handoff no longer looks at the battery); values stored in an existing entry are ignored.

#### `tracking_deadband` (default: 200 W)

**Purpose:** Suppress Voltx command chatter from measurement noise.

When the grid error (`|grid_actual − grid_target|`) is within this band **and** `mpc_batt_cmd` hasn't moved significantly from the previous command, the coordinator holds the current Voltx command unchanged. This avoids re-writing the inverter register every 10 seconds due to sensor noise when the grid is already near target.

The deadband is skipped when:
- The monitored load headroom feature is active (a large load may have just fired)
- `mpc_batt_cmd` has changed significantly (a new EMHASS plan must be acted on immediately)

If Voltx is at a SOC boundary while in the deadband, the correct `soc_floor` / `soc_ceiling` mode is still reported so Solax can respond.

#### `solax_cmd_deadband` (default: 50 W)

**Purpose:** Reduce Modbus write traffic to the Solax inverter.

Only updates the `remotecontrol_active_power` register when the new command differs from the last written value by more than this amount. The autorepeat trigger button is still pressed every tick regardless (needed to keep the inverter in remote-control mode). This is purely about reducing unnecessary register writes — it does not affect the commanded power once it has been written.

#### `solax_zero_deadband` (default: 0 W, disabled)

**Purpose:** Suppress small Solax commands and release it to self-consumption.

If the computed Solax command is within ±`solax_zero_deadband` watts of zero, the coordinator treats it as zero and releases Solax to self-consumption mode. This avoids driving the Solax inverter for residual errors too small to be worth acting on.

Example: with `solax_zero_deadband = 50`, any computed command in the range −50 W to +50 W is suppressed to zero.

Default is 0 (disabled) — all non-zero computed commands are written.

---

### Self-consumption mode name

**`self_consumption_mode`** (default: `"Self-consumption"`)
The Voltx work-mode string written to `entity_voltx_work_mode` when the coordinator hands off to the inverter's native mode. Must match exactly what the inverter's select entity reports. Check your inverter integration's select options if the coordinator fails to release correctly.

---

### Solax parameters

**`solax_max_charge`** (default: 2400 W)
Physical charge power limit for the Solax inverter. Clamps the computed Solax command. Set to your hardware's actual maximum.

**`solax_max_discharge`** (default: 2400 W)
Physical discharge power limit. Same role as `solax_max_charge` on the discharge side.

**`soc_balance_sensitivity`** (default: 0.01)
Controls how aggressively the coordinator adjusts Solax's tier-1 share to equalise state-of-charge between the two batteries. Units are share fraction per percent SOC difference.

The base share (no adjustment) is `solax_capacity / (voltx_capacity + solax_capacity)` — the fraction at which both batteries' SOC changes at equal rate (`dSOC/dt = power / rated_kWh`). When Solax is ahead of Voltx in SOC, its share is nudged upward during discharging (make the fuller battery work harder) and downward during charging (give the emptier battery more charge work). The correction is symmetric — it always drives the SOC gap toward zero.

Example: with a 10% SOC gap and sensitivity 0.01, the share shifts by 0.10 (10 percentage points) beyond the base. Raise sensitivity if SOC alignment is sluggish; lower it if you see oscillation. Set to 0.0 to use the pure capacity ratio with no imbalance correction.

The SOC deadband (below) prevents adjustment for small gaps, and Solax's physical power limits (`solax_max_charge` / `solax_max_discharge`) naturally cap the effective share regardless of the computed value.

**`soc_balance_deadband`** (default: 5 %)
Minimum SOC difference required before the sensitivity adjustment is applied. Within this band the base capacity-ratio share is used unchanged. Prevents micro-hunting when the batteries are nearly balanced. Requires both capacity entities to be configured (see [Solax entity IDs](#solax-entity-ids)).

When either capacity entity is absent or reads zero, the feature falls back to Solax residual-only (no tier-1 share) — the same behaviour as before this feature was added.

When Voltx hits a constraint (SOC floor/ceiling or physical inverter limit) regardless of the computed share, Solax automatically switches to priority-2 residual mode and covers the tracking error instead.

---

### EV charge awareness

**`entity_ev_charger`** (optional)
Entity ID of a power sensor monitoring the EV charger circuit. Leave blank to disable.

**`ev_charger_threshold`** (default: 500 W)
When the EV charger draws above this level, the effective SOC floor is raised to `soc + 1%`, preventing the battery from discharging to compensate for EV load. Grid import naturally absorbs the EV load up to `import_limit`.

During a price window **hold** the EV is treated differently: the car gets the solar first, the grid supplies only the part of its draw that solar can't cover, and the batteries charge only with what the car leaves (never discharging into it). See "What a hold does" in the README (since 2026.12.5).

---

### Monitored load headroom

Reserves import capacity for a large transient load (e.g. an oven or heat pump) so the battery doesn't try to compensate for it and cause an import spike when it switches off.

**`entity_monitored_load_1`** (optional)
Power sensor for the load to monitor. Leave blank to disable.

**`monitored_load_1_threshold`** (default: 10 W)
Load is considered "on" when it exceeds this level.

**`monitored_load_1_headroom`** (default: 6000 W)
Watts of import capacity to reserve while the load is on. Tightens the effective `import_limit` seen by the Voltx charging calculation by this amount, so the battery charges less aggressively and leaves room for the load.

**`monitored_load_1_holdoff_minutes`** (default: 5 min)
How long after the load drops below threshold before headroom is released. Prevents the battery from ramping back up immediately after a cyclic load (e.g. oven thermostat) briefly switches off.

---

## Entity IDs

Configured in step 2 of the setup flow. All have production defaults; only change what differs in your installation.

| Config key | What it reads/writes | Default |
|---|---|---|
| `entity_grid_power` | Grid import/export sensor (W) | `sensor.iammeter_power_a` |
| `entity_mpc_grid_power` | EMHASS grid target (W) | `sensor.mpc_grid_power` |
| `entity_mpc_batt_power` | EMHASS battery setpoint (W) | `sensor.mpc_batt_power` |
| `entity_voltx_soc` | Voltx battery state of charge (%) | `sensor.battery_state_of_charge` |
| `entity_voltx_capacity` | Voltx rated battery capacity (kWh) — used for SOC-balance share computation | `input_number.voltx_plant_rated_energy_capacity` |
| `entity_voltx_max_charge` | Voltx max charge limit (W) | `input_number.voltx_battery_max_charging_limit` |
| `entity_voltx_max_discharge` | Voltx max discharge limit (W) | `input_number.voltx_battery_max_discharging_limit` |
| `entity_soc_min` | SOC floor below which discharging is suppressed (%) | `number.soc_min` |
| `entity_soc_max` | SOC ceiling above which charging is suppressed (%) | `number.soc_max` |
| `entity_enabled` | On/off gate — coordinator is dormant when off | `input_boolean.emhass_control_active` |
| `entity_voltx_cmd` | Written each tick: charge/discharge setpoint (W) | `number.voltx_battery_battery_charge_discharge_power` |
| `entity_voltx_work_mode` | Written to switch between Custom and self-consumption | `select.voltx_inverter_work_mode` |
| `entity_ev_charger` | EV charger power (optional) | `sensor.iammeter_power_c` |
| `entity_monitored_load_1` | Monitored load power (optional) | `sensor.oven_energy_monitor_power` |
| `entity_grid_priority` | Boolean — forces deadbeat grid tracking when `on` (optional) | _(blank)_ |

`entity_soc_min` and `entity_soc_max` can be set to a numeric literal (e.g. `"20"`) instead of an entity ID if you want a fixed value.

---

## Solax entity IDs

Configured in step 3. Leave `entity_solax_soc` blank to disable Solax entirely — all other Solax fields are then ignored.

| Config key | What it reads/writes | Default |
|---|---|---|
| `entity_solax_soc` | Solax battery state of charge (%) | `sensor.solax_battery_capacity` |
| `entity_solax_capacity` | Solax rated battery capacity (kWh) — used for SOC-balance share computation | `input_number.solax_plant_rated_energy_capacity` |
| `entity_solax_soc_min` | Solax SOC floor (%, entity or literal) | `number.solax_selfuse_discharge_min_soc` |
| `entity_solax_soc_max` | Solax SOC ceiling (%, entity or literal) | `number.solax_battery_charge_upper_soc` |
| `entity_solax_rc_power_control` | Remote-control enable/disable select | `select.solax_remotecontrol_power_control` |
| `entity_solax_rc_active_power` | Written each tick: charge/discharge setpoint (W, Solax convention) | `number.solax_remotecontrol_active_power` |
| `entity_solax_rc_autorepeat_duration` | Autorepeat window (s) — keeps inverter in RC mode between ticks | `number.solax_remotecontrol_autorepeat_duration` |
| `entity_solax_rc_trigger` | Button pressed every tick to keep autorepeat alive | `button.solax_remotecontrol_trigger_gen3` |

The Solax `remotecontrol_active_power` sign convention is **inverted** relative to the coordinator: positive = charging. The coordinator negates automatically on write.

---

## Testing mode

Enable `test_mode` in the options flow to switch all entity IDs to simulated virtual entities (`grid_coordinator_sim_*`) that the integration creates itself. This lets you exercise the control loop manually without physical hardware. In testing mode the entity ID step is skipped and all simulated IDs are assigned automatically.

---

## Manual overrides

The coordinator exposes a `grid_coordinator.set_mode` service call and a select entity on the device card for manual overrides (force charge, force export, hold SOC, self-consume, disabled). Overrides are in-memory only and expire after a configurable duration (default 60 min); they are cleared on HA restart or integration reload.

See [service-calls.md](service-calls.md) for the full service call reference.
