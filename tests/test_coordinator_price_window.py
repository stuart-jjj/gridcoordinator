"""Price window wiring in the coordinator tick (no running HA required).

A real GridCoordinator runs against a dict of fake states; the inverter writes are
mocks.  Each test sets up prices and batteries, runs ticks, and checks what was
commanded and reported.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from custom_components.grid_coordinator.const import (
    CONF_ENTITY_ENABLED,
    CONF_ENTITY_EV_CHARGER,
    CONF_ENTITY_GRID_POWER,
    CONF_ENTITY_MON_LOAD_1,
    CONF_ENTITY_MPC_BATT_POWER,
    CONF_ENTITY_MPC_GRID_POWER,
    CONF_ENTITY_PW_ENABLE,
    CONF_ENTITY_PW_FEED_IN,
    CONF_ENTITY_PW_GENERAL,
    CONF_ENTITY_PW_HOUSE_LOAD,
    CONF_ENTITY_PW_SHADOW,
    CONF_ENTITY_SOC_MAX,
    CONF_ENTITY_SOC_MIN,
    CONF_ENTITY_SOLAX_BATTERY_POWER,
    CONF_ENTITY_SOLAX_CAPACITY,
    CONF_ENTITY_SOLAX_SOC,
    CONF_ENTITY_SOLAX_SOC_MAX,
    CONF_ENTITY_SOLAX_SOC_MIN,
    CONF_ENTITY_VOLTX_BATTERY_POWER,
    CONF_ENTITY_VOLTX_CAPACITY,
    CONF_ENTITY_VOLTX_CONTROL_ENABLE,
    CONF_ENTITY_VOLTX_MAX_CHARGE,
    CONF_ENTITY_VOLTX_MAX_DISCHARGE,
    CONF_ENTITY_VOLTX_SOC,
    CONF_PW_CHARGE_BELOW_BUY_PRICE,
    CONF_PW_MAX_CHARGE_BUY_PRICE,
    CONF_PW_RESERVE_UNTIL,
    CONF_PW_SPIKE_THRESHOLD,
    ENTITY_ID_DEFAULTS,
)
from custom_components.grid_coordinator.coordinator import GridCoordinator
from custom_components.grid_coordinator.models import CoordinatorMode, SolaxMode

E = ENTITY_ID_DEFAULTS
FEED = "sensor.amber_express_home_feed_in_price"
GENERAL = "sensor.amber_express_home_general_price"
LOAD = "sensor.house_load_expected"
ENABLE = "input_boolean.price_window_enabled"
SHADOW = "input_boolean.price_window_shadow"
EV = "sensor.ev_charger_power"


class _States:
    def __init__(self) -> None:
        self.values: dict[str, SimpleNamespace] = {}

    def set(self, entity_id, state, attributes=None, age_s=0.0):
        self.values[entity_id] = SimpleNamespace(
            state=str(state),
            attributes=attributes or {},
            last_updated=datetime.now(UTC) - timedelta(seconds=age_s),
        )

    def get(self, entity_id):
        return self.values.get(entity_id)


def _forecast(prices, *, confirmed_first=True, high=None):
    """detailedForecast for 5-minute intervals starting at the current one."""
    now = datetime.now(UTC)
    start = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    entries = []
    for index, price in enumerate(prices):
        begin = start + timedelta(minutes=5 * index)
        estimate = not (confirmed_first and index == 0)
        entry = {
            "per_kwh": price,
            "start_time": (begin + timedelta(seconds=1)).isoformat(),
            "end_time": (begin + timedelta(minutes=5)).isoformat(),
            "spike_status": "none",
            "estimate": estimate,
        }
        if estimate:
            entry["advanced_price_predicted"] = {
                "low": price / 2, "predicted": price, "high": price if high is None else high,
            }
        entries.append(entry)
    return {"detailedForecast": entries}


_RIGS: list["Rig"] = []


@pytest.fixture(autouse=True)
def _close_rig_loops():
    """Close every Rig's private event loop when its test ends."""
    yield
    while _RIGS:
        _RIGS.pop()._loop.close()


class Rig:
    """A GridCoordinator on fake states, with the inverter writes mocked."""

    def __init__(self, *, options=None, sell=(10.48, 0.64, 10.0), buy=None, high=None,
                 confirmed_first=True, shadow="off", solax=True):
        self.states = _States()
        s = self.states.set
        s(E[CONF_ENTITY_ENABLED], "on")
        s(E[CONF_ENTITY_GRID_POWER], 800)
        s(E[CONF_ENTITY_MPC_GRID_POWER], 0)
        s(E[CONF_ENTITY_MPC_BATT_POWER], 800)
        s(E[CONF_ENTITY_VOLTX_SOC], 80)
        s(E[CONF_ENTITY_SOC_MIN], 20)
        s(E[CONF_ENTITY_SOC_MAX], 95)
        s(E[CONF_ENTITY_VOLTX_CAPACITY], 50)
        s(E[CONF_ENTITY_VOLTX_MAX_CHARGE], 9600)
        s(E[CONF_ENTITY_VOLTX_MAX_DISCHARGE], 10000)
        s(E[CONF_ENTITY_VOLTX_BATTERY_POWER], 0)
        s(E[CONF_ENTITY_SOLAX_SOC], 80)
        s(E[CONF_ENTITY_SOLAX_SOC_MIN], 20)
        s(E[CONF_ENTITY_SOLAX_SOC_MAX], 95)
        s(E[CONF_ENTITY_SOLAX_CAPACITY], 10)
        s(LOAD, 1000)
        s(ENABLE, "on")
        s(SHADOW, shadow)
        s(EV, 0)
        self.prices(sell, buy=buy, high=high, confirmed_first=confirmed_first)
        opts = {
            CONF_ENTITY_PW_ENABLE: ENABLE,
            CONF_ENTITY_PW_SHADOW: SHADOW,
            CONF_ENTITY_PW_FEED_IN: FEED,
            CONF_ENTITY_PW_GENERAL: GENERAL,
            CONF_ENTITY_PW_HOUSE_LOAD: LOAD,
            CONF_ENTITY_EV_CHARGER: EV,
            CONF_ENTITY_MON_LOAD_1: "",
            CONF_ENTITY_SOLAX_SOC: E[CONF_ENTITY_SOLAX_SOC] if solax else "",
        }
        opts.update(options or {})
        hass = SimpleNamespace(
            states=self.states,
            config=SimpleNamespace(time_zone="Australia/Sydney"),
            services=SimpleNamespace(async_call=AsyncMock()),
        )
        # The real DataUpdateCoordinator needs a running Home Assistant; none of what
        # it sets up is used by a tick, so skip it (the bare-interpreter stub is a no-op).
        with patch.object(DataUpdateCoordinator, "__init__", lambda self, *a, **k: None):
            c = GridCoordinator(hass, SimpleNamespace(options=opts, data={}))
        c.hass = hass
        self.voltx = c._async_write_voltx = AsyncMock()
        self.native = c._async_enter_self_consumption = AsyncMock()
        c._async_set_work_mode = AsyncMock(return_value=False)
        c._async_enter_solax_self_consumption = AsyncMock()
        c._async_release_ev_throttle = AsyncMock()
        c._async_ev_emergency_throttle = AsyncMock(return_value=(None, False))

        async def write_solax(command):
            c._solax_last_written_cmd = command
            c._solax_active = command != 0.0

        self.solax = c._async_write_solax = AsyncMock(side_effect=write_solax)
        self.c = c
        self.clock = 0.0  # the price window's clock: 10 s a tick
        c._pw_monotonic = lambda: self.clock
        self._loop = asyncio.new_event_loop()
        _RIGS.append(self)

    def prices(self, sell, *, buy=None, high=None, confirmed_first=True, age_s=0.0):
        buy = [p + 0.11 for p in sell] if buy is None else buy
        self.states.set(FEED, sell[0], _forecast(sell, confirmed_first=confirmed_first, high=high), age_s)
        self.states.set(GENERAL, buy[0], _forecast(buy, confirmed_first=confirmed_first, high=high), age_s)

    def tick(self):
        # A private loop: asyncio.run() leaves the thread with no current event loop on
        # Python 3.14, which breaks later tests when HA's pytest plugins are installed.
        self.clock += 10.0
        return self._loop.run_until_complete(self.c._async_update_data())

    def settle(self, data):
        """Pretend the inverters did what they were told: move the grid reading."""
        house = 800.0
        self.states.set(E[CONF_ENTITY_GRID_POWER], house - data.voltx_command - data.solax_command)
        self.states.set(E[CONF_ENTITY_VOLTX_BATTERY_POWER], data.voltx_command)


# ── who is in control ─────────────────────────────────────────────────────────


def test_no_window_follows_emhass():
    rig = Rig(sell=(0.33, 0.31, 0.30))
    data = rig.tick()
    assert data.price_window.code == "no_window"
    assert data.grid_target == 0
    assert data.mode in (CoordinatorMode.SELF_CONSUMPTION, CoordinatorMode.EMHASS_TRACKING)


def test_shadow_reports_but_leaves_the_grid_target_alone():
    rig = Rig(shadow="on")
    data = rig.tick()
    assert data.price_window.code == "export_allocated"
    assert data.price_window.shadow is True
    assert data.price_window.would_command_w == -10000
    assert data.grid_target == 0  # the EMHASS target
    assert data.mode == CoordinatorMode.SELF_CONSUMPTION
    rig.voltx.assert_not_awaited()


def test_shadow_is_on_when_no_shadow_entity_is_configured():
    rig = Rig(options={CONF_ENTITY_PW_SHADOW: ""})
    assert rig.tick().price_window.shadow is True


def test_shadow_is_on_when_the_shadow_entity_is_unavailable():
    rig = Rig(shadow="unavailable")
    assert rig.tick().price_window.shadow is True


def test_manual_override_still_wins():
    rig = Rig()
    rig.c.set_override("hold_soc")
    data = rig.tick()
    assert data.mode == CoordinatorMode.OVERRIDE_HOLD_SOC
    assert data.override_mode == "hold_soc"
    assert data.price_window.code == "export_allocated"  # still reported


def test_disabled_gate_still_wins():
    rig = Rig()
    rig.states.set(E[CONF_ENTITY_ENABLED], "off")
    data = rig.tick()
    assert data.mode == CoordinatorMode.DISABLED
    rig.voltx.assert_not_awaited()


def test_switched_off_reports_disabled():
    rig = Rig()
    rig.states.set(ENABLE, "off")
    data = rig.tick()
    assert data.price_window.code == "disabled"
    assert data.grid_target == 0


@pytest.mark.parametrize("missing", [CONF_ENTITY_PW_ENABLE, CONF_ENTITY_PW_FEED_IN,
                                     CONF_ENTITY_PW_GENERAL, CONF_ENTITY_PW_HOUSE_LOAD])
def test_unconfigured_reports_disabled(missing):
    assert Rig(options={missing: ""}).tick().price_window.code == "disabled"


# ── stale data stands down to EMHASS ──────────────────────────────────────────


def _stale_cases():
    def unavailable(rig):
        rig.states.set(FEED, "unavailable")

    def missing_attribute(rig):
        rig.states.set(GENERAL, 0.75, {})

    def old(rig):
        rig.prices((10.48, 0.64, 10.0), age_s=11 * 60)

    def gone(rig):
        del rig.states.values[FEED]

    def no_load(rig):
        rig.states.set(LOAD, "unknown")

    def garbage(rig):
        rig.states.set(FEED, 10.48, {"detailedForecast": [{"start_time": 5}, "x", None]})

    return [unavailable, missing_attribute, old, gone, no_load, garbage]


@pytest.mark.parametrize("breakage", _stale_cases(), ids=lambda f: f.__name__)
def test_stale_amber_express_data_falls_through_to_tracking(breakage):
    rig = Rig()
    breakage(rig)
    data = rig.tick()
    assert data.price_window.code == "data_stale"
    assert data.price_window.action is None
    assert data.grid_target == 0  # the EMHASS target, not the price window's


def test_data_ten_minutes_old_is_still_used():
    rig = Rig()
    rig.prices((10.48, 0.64, 10.0), age_s=9 * 60)
    assert rig.tick().price_window.code == "export_allocated"


# ── settings ──────────────────────────────────────────────────────────────────


def test_house_reserve_follows_a_load_forecast_on_the_house_load_entity():
    # EMHASS's sensor.mpc_load_power: state = this slot, `forecasts` = the slots ahead.
    # The reserve integrates the forecast, so the live reading no longer swings it.
    live = Rig().tick().price_window.house_reserve_kwh
    rig = Rig()
    now = datetime.now(UTC)
    start = now.replace(minute=now.minute - now.minute % 10, second=0, microsecond=0)
    slots = [{"date": (start + timedelta(minutes=10 * i)).isoformat(), "mpc_load_power": "100"}
             for i in range(36)]
    rig.states.set(LOAD, 5000, {"forecasts": slots})
    reserve = rig.tick().price_window.house_reserve_kwh
    assert 0 < reserve < live / 5


def test_settings_accept_a_literal_or_a_helper_entity():
    # 64c now with nothing above $1 ahead: no window at the default threshold...
    rig = Rig(sell=(0.64, 0.70, 0.70))
    assert rig.tick().price_window.code == "no_window"
    # ...a literal 0.5 opens one...
    rig = Rig(sell=(0.64, 0.70, 0.70), options={CONF_PW_SPIKE_THRESHOLD: "0.5"})
    assert rig.tick().price_window.action == "export"
    # ...and so does a helper entity holding 0.5.
    rig = Rig(sell=(0.64, 0.70, 0.70), options={CONF_PW_SPIKE_THRESHOLD: "input_number.spike"})
    rig.states.set("input_number.spike", 0.5)
    assert rig.tick().price_window.action == "export"


def test_unreadable_setting_helper_falls_back_to_the_default():
    rig = Rig(sell=(0.64, 0.70, 0.70), options={CONF_PW_SPIKE_THRESHOLD: "input_number.spike"})
    rig.states.set("input_number.spike", "unavailable")
    assert rig.tick().price_window.code == "no_window"


@pytest.mark.parametrize("setting, state", [
    ("06:30", None),
    ("input_datetime.reserve_until", "06:30:00"),
    ("input_datetime.reserve_until", "2026-10-14 06:30:00"),
])
def test_reserve_until_accepts_a_time_or_an_input_datetime(setting, state):
    rig = Rig(options={CONF_PW_RESERVE_UNTIL: setting})
    if state is not None:
        rig.states.set(setting, state)
    decision = rig.tick().price_window
    assert decision.reserve_basis == "clock_time"
    assert (decision.reserve_horizon.hour, decision.reserve_horizon.minute) == (6, 30)
    assert str(decision.reserve_horizon.tzinfo) == "Australia/Sydney"


def test_unreadable_reserve_until_falls_back_to_the_margin():
    rig = Rig(options={CONF_PW_RESERVE_UNTIL: "input_datetime.missing"})
    assert rig.tick().price_window.reserve_basis == "forecast_margin"


# ── logging ───────────────────────────────────────────────────────────────────


def test_each_change_of_reason_code_is_logged_once(caplog):
    rig = Rig()
    with caplog.at_level("INFO", logger="custom_components.grid_coordinator"):
        rig.tick()
        rig.tick()
        rig.prices((0.17, 10.0, 10.0), high=12.0)
        rig.tick()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("price window:")]
    assert len(lines) == 2
    assert lines[0].startswith("price window: export_allocated — Exporting: $10.48 now")
    assert lines[1].startswith("price window: hold_below_min_price")


# ── export ────────────────────────────────────────────────────────────────────


def test_export_commands_both_batteries_on_the_first_tick():
    rig = Rig()
    data = rig.tick()
    assert data.price_window.code == "export_allocated"
    assert data.grid_target == -10000
    # 800 W of house plus 10 kW of export, split by capacity: no ramp from zero.
    assert data.voltx_command == 9000
    assert data.solax_command == 1800
    assert data.solax_mode == SolaxMode.FORCE_DISCHARGE
    assert data.mode == CoordinatorMode.PRICE_WINDOW_EXPORT
    rig.voltx.assert_awaited_once_with(9000)
    rig.solax.assert_awaited_once_with(1800)


def test_export_holds_the_limit_once_there():
    rig = Rig()
    rig.settle(rig.tick())
    data = rig.tick()
    assert (data.voltx_command, data.solax_command) == (9000, 1800)
    assert data.grid_actual == -10000


def test_export_without_solax_uses_voltx_alone():
    rig = Rig(solax=False)
    data = rig.tick()
    assert data.voltx_command == 10000  # all it has; 10.8 kW would reach the limit
    assert data.solax_command == 0


def test_binding_constraint_is_still_the_reported_mode():
    rig = Rig()
    rig.states.set(E[CONF_ENTITY_VOLTX_SOC], 20)  # Voltx at its floor
    rig.states.set(E[CONF_ENTITY_SOLAX_SOC], 90)
    data = rig.tick()
    assert data.price_window.action == "export"
    assert data.mode == CoordinatorMode.SOC_FLOOR
    assert data.voltx_command == 0
    assert data.solax_command == 3000  # Solax takes what it can


# ── hold ──────────────────────────────────────────────────────────────────────


def test_hold_hands_the_house_to_native_self_consumption():
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    data = rig.tick()
    assert data.price_window.code == "hold_below_min_price"
    assert data.grid_target == 0
    assert data.mode == CoordinatorMode.PRICE_WINDOW_HOLD
    rig.native.assert_awaited()
    rig.voltx.assert_not_awaited()


def test_spike_after_hold_exports_at_once_despite_the_handoff_dwell():
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    rig.tick()  # hold: handoff starts, 120 s dwell begins
    rig.states.set(E[CONF_ENTITY_GRID_POWER], 0)
    rig.states.set(E[CONF_ENTITY_VOLTX_BATTERY_POWER], 800)  # Voltx carrying the house
    for _ in range(6):  # a minute of hold: the readings are settled and can be trusted
        held = rig.tick()
    rig.prices((10.48, 0.64, 10.0))
    data = rig.tick()
    assert data.price_window.action == "export"
    # Full export on the first tick: the limit, plus what the batteries already carry
    # (Voltx 800 W measured, and the Solax following it during the handoff).
    # The Solax's small following share may or may not be counted, depending on how
    # long its command has stood.
    assert held.solax_command > 0
    assert 10800 <= data.voltx_command + data.solax_command <= 10800 + held.solax_command + 2


def test_hold_while_the_ev_charges_keeps_the_house_off_the_grid():
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    rig.states.set(EV, 7000)
    rig.states.set(E[CONF_ENTITY_GRID_POWER], 7800)  # 7 kW car + 800 W house
    data = rig.tick()
    assert data.price_window.action == "hold"
    assert data.grid_target == 7000
    assert data.voltx_command + data.solax_command == 800
    assert data.mode == CoordinatorMode.PRICE_WINDOW_HOLD


def test_hold_while_the_ev_charges_on_solar_does_not_take_its_solar():
    # 2026-12-22 15:10-15:20: the car took 3.9 kW of solar with 600 W left over.  The
    # hold put the car on the grid (target 3.9 kW) and charged the batteries at 4.5 kW,
    # buying at 50c.  The batteries should take only the 600 W the car leaves.
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    rig.states.set(EV, 3900)
    rig.states.set(E[CONF_ENTITY_MPC_BATT_POWER], 0)
    _grid(rig, -600, voltx_power=0)
    data = rig.tick()
    assert data.price_window.action == "hold"
    assert data.grid_target == 0
    assert data.voltx_command + data.solax_command == pytest.approx(-600, abs=2)
    for _ in range(8):  # the meter shows the charge; the hold stays put
        total = data.voltx_command + data.solax_command
        _grid(rig, -600 - total, voltx_power=data.voltx_command)
        data = rig.tick()
        assert data.grid_target == pytest.approx(0, abs=2)
        assert data.voltx_command + data.solax_command == pytest.approx(-600, abs=50)


def test_hold_does_not_buy_the_plan_charge_the_plan_expected_from_solar():
    # 2026-12-22 16:20: the car drew what Amber left it, the house needed 600 W more
    # from the grid, and the plan charged 1.1 kW expecting zero grid.  The hold passed
    # the charge through and imported it at 47c.
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    rig.states.set(EV, 2700)
    rig.states.set(E[CONF_ENTITY_MPC_BATT_POWER], -1100)
    rig.states.set(E[CONF_ENTITY_MPC_GRID_POWER], 0)
    _grid(rig, 600, voltx_power=0)
    data = rig.tick()
    assert data.price_window.code == "hold_below_min_price"
    assert data.grid_target == pytest.approx(600, abs=2)
    assert data.voltx_command + data.solax_command == pytest.approx(0, abs=2)
    for _ in range(8):
        total = data.voltx_command + data.solax_command
        _grid(rig, 600 - total, voltx_power=data.voltx_command)
        data = rig.tick()
        assert data.voltx_command + data.solax_command == pytest.approx(0, abs=50)


def _plan_charge(rig, battery=-6000, grid=6800, age_s=0.0):
    """EMHASS plans to charge `battery` W (- = charge), importing `grid` W."""
    rig.states.set(E[CONF_ENTITY_MPC_BATT_POWER], battery, age_s=age_s)
    rig.states.set(E[CONF_ENTITY_MPC_GRID_POWER], grid, age_s=age_s)


def test_hold_lets_the_plan_charge_the_batteries():
    # ADO 333: a hold for a spike froze charging toward an interim SOC target.
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    _plan_charge(rig)
    data = rig.tick()
    assert data.price_window.code == "hold_below_min_price"
    assert data.mode == CoordinatorMode.PRICE_WINDOW_HOLD
    assert data.grid_target == 6800
    assert data.voltx_command + data.solax_command == pytest.approx(-6000, abs=2)
    rig.native.assert_not_awaited()
    assert data.price_window.plan_charge_passed_w == pytest.approx(6000, abs=2)
    assert data.price_window.plan_charge_blocked_w == 0


def test_hold_keeps_charging_with_the_plan_once_the_meter_shows_it():
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    _plan_charge(rig)
    data = rig.tick()
    for _ in range(8):
        rig.settle(data)
        data = rig.tick()
        assert data.voltx_command + data.solax_command == pytest.approx(-6000, abs=2)
        assert data.grid_target == 6800


def test_hold_with_a_plan_discharge_still_carries_only_the_house():
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    data = rig.tick()  # the rig's plan discharges 800 W
    assert data.grid_target == 0
    assert data.price_window.plan_charge_passed_w == 0


def test_hold_for_dear_buying_still_blocks_the_plan_charge():
    rig = _short_rig(options={CONF_PW_MAX_CHARGE_BUY_PRICE: "input_number.max_buy"})
    rig.states.set("input_number.max_buy", 0.20)
    _plan_charge(rig)
    data = rig.tick()
    assert data.price_window.code == "hold_charge_too_dear"
    assert data.grid_target == 0
    rig.native.assert_awaited()
    assert data.price_window.plan_charge_passed_w == 0
    assert data.price_window.plan_charge_blocked_w == 6000


def test_hold_when_buying_is_not_worth_it_for_the_spike_lets_the_plan_charge():
    # 2026-12-04: buying at 19c was not worth it for the one spike the window could see,
    # and that hold stopped EMHASS charging toward 100% by 3 pm for a 44-60c evening sale.
    rig = Rig(sell=(0.17, 0.40, 0.40), high=12.0)  # buying at 28c costs 49c; predicted 40c
    rig.states.set(E[CONF_ENTITY_VOLTX_SOC], 21)
    rig.states.set(E[CONF_ENTITY_SOLAX_SOC], 21)
    _plan_charge(rig)
    data = rig.tick()
    assert data.price_window.code == "hold_charge_uneconomic"
    assert data.mode == CoordinatorMode.PRICE_WINDOW_HOLD
    assert data.grid_target == 6800
    assert data.voltx_command + data.solax_command == pytest.approx(-6000, abs=2)
    assert data.price_window.plan_charge_passed_w == pytest.approx(6000, abs=2)
    assert data.price_window.plan_charge_blocked_w == 0


def test_hold_ignores_a_stale_plan_charge():
    rig = Rig(sell=(0.17, 10.0, 10.0), high=12.0)
    _plan_charge(rig, age_s=3600)
    data = rig.tick()
    assert data.grid_target == 0
    assert data.price_window.plan_charge_passed_w == 0
    assert data.price_window.plan_charge_blocked_w == 0


# ── charge ────────────────────────────────────────────────────────────────────


def _short_rig(**kwargs):
    """Cheap now, spikes predicted ahead, batteries just above their floors."""
    rig = Rig(sell=(0.17, 9.80, 10.20), **kwargs)
    rig.states.set(E[CONF_ENTITY_VOLTX_SOC], 21)
    rig.states.set(E[CONF_ENTITY_SOLAX_SOC], 21)
    return rig


def test_charge_fills_the_import_limit_on_the_first_tick():
    rig = _short_rig()
    data = rig.tick()
    assert data.price_window.code == "charge_shortfall"
    assert data.grid_target == 12000
    # 12 kW import limit less the 800 W house, split by capacity.
    assert data.voltx_command + data.solax_command == pytest.approx(-11200, abs=2)
    assert data.voltx_command == pytest.approx(-9333, abs=2)
    assert data.mode == CoordinatorMode.PRICE_WINDOW_CHARGE


def test_charge_reports_the_import_it_expects_not_the_limit():
    # The batteries can take only 6 + 3 kW, so the house imports 800 W + 9 kW, well
    # short of the 12 kW limit the charge is allowed to reach.
    rig = _short_rig()
    rig.states.set(E[CONF_ENTITY_VOLTX_MAX_CHARGE], 6000)
    data = rig.tick()
    assert data.price_window.code == "charge_shortfall"
    charge = -(data.voltx_command + data.solax_command)
    assert charge == pytest.approx(9000, abs=2)
    assert data.grid_target == pytest.approx(800 + charge, abs=2)
    rig.settle(data)
    data = rig.tick()  # tracking: the setpoint now moves on the meter alone
    assert -(data.voltx_command + data.solax_command) == pytest.approx(9000, abs=2)
    assert data.grid_target == pytest.approx(data.grid_actual, abs=2)
    assert data.grid_target == pytest.approx(9800, abs=2)


def test_charge_is_not_clamped_to_zero_by_grid_priority():
    rig = _short_rig(options={"grid_priority_band": 20000})
    assert rig.tick().voltx_command < -9000


def test_maximum_charge_buy_price_from_a_helper_entity_blocks_charging():
    rig = _short_rig(options={CONF_PW_MAX_CHARGE_BUY_PRICE: "input_number.max_buy"})
    rig.states.set("input_number.max_buy", 0.20)  # buying at 28c is over it
    data = rig.tick()
    assert data.price_window.code == "hold_charge_too_dear"
    assert data.grid_target == 0


# ── negative price charge ─────────────────────────────────────────────────────


def _negative_rig(**kwargs):
    """2026-12-04 17:40: buying at -76c, selling at -$1.05, no shortfall to charge for."""
    return Rig(sell=(-1.05, 0.10, 0.10), buy=(-0.76, 0.20, 0.20), **kwargs)


def test_negative_buy_price_charges_as_hard_as_the_import_limit_allows():
    rig = _negative_rig()  # the setting's default: -5c
    data = rig.tick()
    assert data.price_window.code == "charge_negative_price"
    assert data.mode == CoordinatorMode.PRICE_WINDOW_CHARGE
    # 12 kW import limit less the 800 W house; the batteries could take 12.6 kW.
    assert data.voltx_command + data.solax_command == pytest.approx(-11200, abs=2)


def test_negative_price_threshold_from_a_helper_entity():
    rig = _negative_rig(options={CONF_PW_CHARGE_BELOW_BUY_PRICE: "input_number.charge_below"})
    rig.states.set("input_number.charge_below", -0.80)  # -76c is not low enough
    assert rig.tick().price_window.code != "charge_negative_price"
    rig.states.set("input_number.charge_below", -0.50)
    assert rig.tick().price_window.code == "charge_negative_price"


@pytest.mark.parametrize("setting", ["", "input_number.charge_below"])
def test_negative_price_rule_is_off_when_blank_or_unreadable(setting):
    rig = _negative_rig(options={CONF_PW_CHARGE_BELOW_BUY_PRICE: setting})
    rig.states.set("input_number.charge_below", "unavailable")
    assert rig.tick().price_window.code == "no_window"


def test_a_small_import_overshoot_trims_the_charge_not_the_whole_solax():
    # 2026-12-04 16:31:20: the meter read 93 W over the import limit, the Voltx took
    # the cut and reported import_ceiling, and that zeroed the Solax's 3 kW charge.
    rig = _short_rig()
    data = rig.tick()
    voltx, solax = data.voltx_command, data.solax_command
    assert solax < -1000
    _grid(rig, 12093, voltx_power=voltx)
    data = rig.tick()
    # Trimmed by about the excess (the Voltx's clamp allows for the Solax as it was,
    # and the Solax's share eases a few watts as well), never by the Solax's charge.
    cut = (data.voltx_command + data.solax_command) - (voltx + solax)
    assert 93 - 2 <= cut <= 93 + 50
    assert data.solax_command == pytest.approx(solax, abs=100)


def test_charge_closes_a_gap_at_once_when_the_solax_reads_what_it_was_told():
    # 2026-12-04 16:31-16:33: the Solax reached each command within 2 s, but with no
    # reading of it the controller allowed for it still being on its way for a minute
    # and raised the charge in small steps.
    rig = _short_rig()
    data = rig.tick()
    total = data.voltx_command + data.solax_command
    assert total == pytest.approx(-11200, abs=2)

    def show(grid):
        _grid(rig, grid, voltx_power=data.voltx_command)
        # The Solax sensor reads + while charging.
        rig.states.set(E[CONF_ENTITY_SOLAX_BATTERY_POWER], -data.solax_command)

    for _ in range(3):  # the house now leaves 1 kW of the import limit unused
        show(11000)
        data = rig.tick()  # two ticks for the commands to stand, then the step
    assert data.voltx_command + data.solax_command == pytest.approx(total - 1000, abs=2)


def test_a_solax_reading_that_disagrees_keeps_the_cautious_step():
    rig = _short_rig()
    data = rig.tick()
    total = data.voltx_command + data.solax_command
    for _ in range(3):
        _grid(rig, 11000, voltx_power=data.voltx_command)
        rig.states.set(E[CONF_ENTITY_SOLAX_BATTERY_POWER], 0)  # not charging yet
        data = rig.tick()
    # The Solax's 1.9 kW charge may still arrive, more than the 1 kW gap: nothing more is asked.
    assert data.voltx_command + data.solax_command == pytest.approx(total, abs=2)


# ── review fixes ──────────────────────────────────────────────────────────────


def test_export_gives_voltx_what_solax_cannot_deliver():
    # Solax is the fuller battery, so SOC balancing asks it for more than its 3 kW.
    rig = Rig()
    rig.states.set(E[CONF_ENTITY_VOLTX_SOC], 60)
    rig.states.set(E[CONF_ENTITY_SOLAX_SOC], 85)
    data = rig.tick()
    assert data.price_window.code == "export_allocated"
    assert (data.voltx_command, data.solax_command) == (7800, 3000)


def test_export_with_solax_at_its_floor_runs_voltx_flat_out():
    rig = Rig()
    rig.states.set(E[CONF_ENTITY_VOLTX_SOC], 33)
    rig.states.set(E[CONF_ENTITY_SOLAX_SOC], 30)
    rig.states.set(E[CONF_ENTITY_SOLAX_SOC_MIN], 30)
    data = rig.tick()
    assert data.price_window.code == "export_allocated"
    assert (data.voltx_command, data.solax_command) == (10000, 0)


def test_charge_gives_voltx_what_solax_cannot_take():
    rig = _short_rig()
    rig.states.set(E[CONF_ENTITY_VOLTX_SOC], 60)  # Solax is much the emptier battery
    rig.states.set(LOAD, 20000)  # so the house reserve still leaves a shortfall
    data = rig.tick()
    assert data.price_window.code == "charge_shortfall"
    assert data.solax_command == -3000
    assert data.voltx_command + data.solax_command == pytest.approx(-11200, abs=2)


def test_unreadable_maximum_charge_buy_price_helper_blocks_charging():
    rig = _short_rig(options={CONF_PW_MAX_CHARGE_BUY_PRICE: "input_number.max_buy"})
    rig.states.set("input_number.max_buy", "unavailable")
    data = rig.tick()
    assert data.price_window.code == "hold_charge_too_dear"
    assert "cannot be read" in data.price_window.sentence
    assert data.grid_target == 0


# ── never over the grid limits while the batteries or the meter catch up ──────


def _grid(rig, watts, voltx_power=None):
    rig.states.set(E[CONF_ENTITY_GRID_POWER], watts)
    if voltx_power is not None:
        rig.states.set(E[CONF_ENTITY_VOLTX_BATTERY_POWER], voltx_power)


def test_export_does_not_climb_while_the_meter_still_shows_the_old_reading():
    rig = Rig()
    first = rig.tick()
    assert (first.voltx_command, first.solax_command) == (9000, 1800)
    for _ in range(4):  # the Voltx took 18 to 38 s to respond on 2026-10-12
        data = rig.tick()  # grid still reads 800 W import, Voltx power still 0
        assert (data.voltx_command, data.solax_command) == (9000, 1800)
    rig.settle(data)
    data = rig.tick()
    assert (data.voltx_command, data.solax_command) == (9000, 1800)
    assert data.grid_actual == -10000


def test_export_over_the_limit_is_cut_on_the_next_tick():
    rig = Rig()
    rig.settle(rig.tick())
    _grid(rig, -11500)  # a 1.5 kW load switched off
    data = rig.tick()
    # At least the full 1.5 kW excess comes off at once (the Voltx export ceiling takes
    # it all while the Solax also sheds its share: slightly more, on the safe side).
    assert 9000 <= data.voltx_command + data.solax_command <= 9300


def test_export_makes_up_for_a_voltx_that_under_delivers_without_overshooting():
    rig = Rig()
    data = rig.tick()
    worst = 0.0
    for _ in range(20):
        delivered = max(0.0, data.voltx_command - 500)  # Voltx gives 500 W less than asked
        _grid(rig, 800 - delivered - data.solax_command, voltx_power=delivered)
        data = rig.tick()
        worst = min(worst, data.grid_actual)
    assert worst >= -10000 - 1
    assert data.grid_actual == pytest.approx(-10000, abs=50)


def test_a_quick_return_to_export_does_not_trust_readings_from_the_last_export():
    rig = Rig()
    rig.settle(rig.tick())  # exporting at the limit, Voltx measured at 9000 W
    rig.prices((0.17, 10.0, 10.0), high=12.0)
    rig.tick()  # hold
    _grid(rig, 0)  # the meter has caught up; the Voltx power reading has not (still 9000)
    rig.prices((10.48, 0.64, 10.0))
    data = rig.tick()
    assert data.price_window.action == "export"
    # True uncontrolled load is 800 W: anything over 10 800 W would export past the limit.
    assert data.voltx_command + data.solax_command <= 10800


def test_charge_does_not_climb_while_the_meter_still_shows_the_old_reading():
    rig = _short_rig()
    first = rig.tick()
    total = first.voltx_command + first.solax_command
    assert total == pytest.approx(-11200, abs=2)
    for _ in range(4):
        data = rig.tick()
        assert data.voltx_command + data.solax_command == pytest.approx(total, abs=2)


def test_hold_with_the_ev_does_not_swing_to_charging_while_the_meter_lags():
    rig = Rig()
    rig.states.set(EV, 7000)
    _grid(rig, 7800)
    rig.tick()  # export step; the meter does not move yet
    data = rig.tick()
    _grid(rig, 7800 - data.voltx_command - data.solax_command, voltx_power=data.voltx_command)
    rig.prices((0.17, 10.0, 10.0), high=12.0)
    data = rig.tick()  # hold: the batteries step down to the house load
    assert data.price_window.action == "hold"
    held = data.voltx_command + data.solax_command
    assert held == pytest.approx(800, abs=2)
    data = rig.tick()  # the meter still shows the export
    assert data.voltx_command + data.solax_command == pytest.approx(held, abs=2)


# ── closed loop: slow batteries, lagging readings, quick changes of decision ──

HOUSE = 800.0
EXPORT_PRICES = (10.48, 0.64, 10.0)
HOLD_PRICES = (0.17, 10.0, 10.0)


def _closed_loop(rig, script, *, voltx_delay, solax_delay, meter_lag, shortfall=0.0):
    """Run the rig against batteries that respond late and readings that lag.

    `script` lists the prices for each tick.  The Voltx reaches a command
    `voltx_delay` ticks after it is written and delivers `shortfall` W less than a
    discharge command; in the native handoff it carries the house.  The meter and the
    Voltx and Solax power readings show the state `meter_lag` ticks ago.  Returns the
    true grid power after each tick.
    """
    voltx_cmds, solax_cmds, truth = [0.0], [0.0], [(HOUSE, 0.0, 0.0)]
    grids = []
    for prices in script:
        rig.prices(prices, high=12.0 if prices is HOLD_PRICES else None)
        seen_grid, seen_voltx, seen_solax = truth[max(0, len(truth) - 1 - meter_lag)]
        _grid(rig, seen_grid, voltx_power=seen_voltx)
        rig.states.set(E[CONF_ENTITY_SOLAX_BATTERY_POWER], -seen_solax)  # + = charging
        data = rig.tick()
        voltx_cmds.append(None if rig.c._sc_state.active else data.voltx_command)
        solax_cmds.append(data.solax_command)
        solax = solax_cmds[max(0, len(solax_cmds) - 1 - solax_delay)]
        asked = voltx_cmds[max(0, len(voltx_cmds) - 1 - voltx_delay)]
        if asked is None:
            voltx = HOUSE - solax  # native self-consumption
        else:
            voltx = asked - shortfall if asked > shortfall else asked
        truth.append((HOUSE - voltx - solax, voltx, solax))
        grids.append(truth[-1][0])
    return grids


@pytest.mark.parametrize("voltx_delay", [0, 1, 3, 4])
@pytest.mark.parametrize("solax_delay", [0, 2])
@pytest.mark.parametrize("meter_lag", [0, 1, 2])
@pytest.mark.parametrize("shortfall", [0.0, 500.0])
def test_export_never_passes_the_limit_and_still_reaches_it(voltx_delay, solax_delay, meter_lag, shortfall):
    grids = _closed_loop(
        Rig(), [EXPORT_PRICES] * 40,
        voltx_delay=voltx_delay, solax_delay=solax_delay, meter_lag=meter_lag, shortfall=shortfall,
    )
    assert min(grids) >= -10000 - 20  # whole-watt command rounding
    assert grids[-1] == pytest.approx(-10000, abs=100)


@pytest.mark.parametrize("voltx_delay", [0, 1, 3])
@pytest.mark.parametrize("meter_lag", [0, 1, 2])
@pytest.mark.parametrize("hold_ticks", [1, 2, 7])
def test_export_hold_export_never_passes_the_limit(voltx_delay, meter_lag, hold_ticks):
    # After a minute of hold the readings are settled and export is back at the limit
    # within a few ticks.  After a hold of seconds the first step is a cautious one
    # (commanded and measured power disagree) and the rest is made up at the ramp.
    recovery = 20 if hold_ticks >= 7 else 60
    script = [EXPORT_PRICES] * 6 + [HOLD_PRICES] * hold_ticks + [EXPORT_PRICES] * recovery
    grids = _closed_loop(Rig(), script, voltx_delay=voltx_delay, solax_delay=1, meter_lag=meter_lag)
    assert min(grids) >= -10000 - 20  # whole-watt command rounding
    assert grids[-1] == pytest.approx(-10000, abs=100)


@pytest.mark.parametrize("voltx_delay", [0, 1, 3])
@pytest.mark.parametrize("solax_delay", [0, 1, 2])
@pytest.mark.parametrize("meter_lag", [0, 1, 2])
def test_charge_never_passes_the_import_limit(voltx_delay, solax_delay, meter_lag):
    rig = _short_rig()
    grids = _closed_loop(
        rig, [(0.17, 9.80, 10.20)] * 12,
        voltx_delay=voltx_delay, solax_delay=solax_delay, meter_lag=meter_lag,
    )
    assert max(grids) <= 12000 + 20
    assert grids[-1] == pytest.approx(12000, abs=100)


@pytest.mark.parametrize("voltx_delay", [0, 1, 3, 4])
@pytest.mark.parametrize("solax_delay", [0, 2])
@pytest.mark.parametrize("meter_lag", [0, 1, 2])
def test_hold_charges_with_the_plan_through_late_batteries_and_meters(voltx_delay, solax_delay, meter_lag):
    # ADO 333: under late batteries and lagging readings the hold must settle on the
    # plan's charge, not swing between it and the native handoff.
    rig = Rig()
    _plan_charge(rig)
    grids = _closed_loop(
        rig, [HOLD_PRICES] * 30, voltx_delay=voltx_delay, solax_delay=solax_delay, meter_lag=meter_lag,
    )
    assert rig.c._pw_decision.code == "hold_below_min_price"
    assert max(grids) <= 12000 + 20
    assert grids[-10:] == pytest.approx([HOUSE + 6000] * 10, abs=20)
    assert not rig.c._sc_state.active


@pytest.mark.parametrize("voltx_delay", [0, 1, 3])
@pytest.mark.parametrize("meter_lag", [0, 1, 2])
def test_hold_with_a_plan_charge_at_the_import_limit_never_passes_it(voltx_delay, meter_lag):
    # PR 52 review: a plan that charges 12 kW with an 800 W house would import 12.8 kW.
    rig = Rig()
    _plan_charge(rig, battery=-12000, grid=12800)
    # The import-heavy estimate dips the charge while readings lag; it settles in ~30 ticks.
    grids = _closed_loop(rig, [HOLD_PRICES] * 40, voltx_delay=voltx_delay, solax_delay=1, meter_lag=meter_lag)
    assert max(grids) <= 12000 + 20
    assert grids[-1] == pytest.approx(12000, abs=100)


# ── a brief hold does not interrupt export ────────────────────────────────────


def test_export_carries_on_through_a_hold_on_an_unconfirmed_price():
    rig = Rig()
    first = rig.tick()
    rig.settle(first)
    rig.prices(HOLD_PRICES, confirmed_first=False)  # new interval at 17c, not confirmed yet
    for _ in range(3):  # 30 s
        data = rig.tick()
        assert data.price_window.action == "export"
        assert data.price_window.code == "export_carried"
        assert "Still exporting" in data.price_window.sentence
        assert (data.voltx_command, data.solax_command) == (first.voltx_command, first.solax_command)
    data = rig.tick()  # 40 s: the hold is real
    assert data.price_window.action == "hold"


def test_export_stops_at_once_for_a_confirmed_price_under_the_minimum():
    rig = Rig()
    rig.settle(rig.tick())
    rig.prices(HOLD_PRICES, high=12.0)  # 17c, confirmed
    data = rig.tick()
    assert (data.price_window.action, data.price_window.code) == ("hold", "hold_below_min_price")


def test_export_carries_on_through_a_gap_in_amber_express_data():
    rig = Rig()
    first = rig.tick()
    rig.settle(first)
    rig.states.set(FEED, "unavailable")
    data = rig.tick()
    assert data.price_window.code == "export_carried"
    assert (data.voltx_command, data.solax_command) == (first.voltx_command, first.solax_command)
    for _ in range(3):
        data = rig.tick()
    assert data.price_window.code == "data_stale"  # after 30 s it stands down


def test_a_carried_export_in_shadow_still_does_not_control():
    rig = Rig(shadow="on")
    rig.tick()
    rig.states.set(FEED, "unavailable")
    data = rig.tick()
    assert data.price_window.code == "export_carried"
    assert data.price_window.shadow is True
    assert data.grid_target == 0  # the EMHASS plan


def test_no_carry_without_a_recent_export():
    rig = Rig(sell=HOLD_PRICES, confirmed_first=False)
    assert rig.tick().price_window.action == "hold"


# ── PR review (Copilot) ───────────────────────────────────────────────────────

VOLTX_CTL = "input_boolean.voltx_control"


def _voltx_off(rig):
    rig.states.set(VOLTX_CTL, "off")
    return rig


@pytest.mark.parametrize("make", [Rig, _short_rig])
def test_no_battery_under_control_leaves_the_price_window_out(make):
    # Voltx control switched off and no Solax: nothing to export from or charge.
    rig = _voltx_off(make(solax=False, options={CONF_ENTITY_VOLTX_CONTROL_ENABLE: VOLTX_CTL}))
    data = rig.tick()
    assert data.price_window.action is None
    assert data.price_window.code == "disabled"
    assert "No battery" in data.price_window.sentence
    assert data.grid_target == 0  # the EMHASS plan


def test_an_export_forecast_blocked_by_the_enable_gate_is_not_carried_afterwards():
    rig = Rig()
    rig.states.set(E[CONF_ENTITY_ENABLED], "off")
    rig.tick()  # the forecast says export, but the coordinator is disabled
    rig.states.set(E[CONF_ENTITY_ENABLED], "on")
    rig.prices(HOLD_PRICES, confirmed_first=False)
    data = rig.tick()
    assert data.price_window.action == "hold"  # not export_carried: nothing was exporting


def test_solax_alone_closes_a_small_gap_to_the_export_limit():
    rig = _voltx_off(Rig(options={CONF_ENTITY_VOLTX_CONTROL_ENABLE: VOLTX_CTL}))
    _grid(rig, -8500)  # solar is already exporting 8.5 kW
    data = rig.tick()
    assert (data.voltx_command, data.solax_command) == (0, 1500)
    _grid(rig, -9900)  # the Solax delivered 100 W less than asked
    for _ in range(8):  # its command has to stand for a minute before that is believed
        data = rig.tick()
    assert data.solax_command == 1600
