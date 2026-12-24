"""Verdict 3 probes: every measured station sequence (facts 1-8 of
facts-status-sequences-2026-12-24.md) against ONE rule, Charger.charge_running."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from gnlt_charger.charger import ChargerError, ChargerSettings
from gnlt_charger.logic import Schedule
from gnlt_charger.switch import ChargingSwitch

from sim import Bench, fast, meter, wait_for

ONE = {"L1": 9.0, "L2": 0.0, "L3": 0.0}
ZERO = {"L1": 0.0, "L2": 0.0, "L3": 0.0}
SCHEDULE = Schedule(enabled=True, start_min=60, end_min=360, days="all", stop_at_end=True)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    fast(monkeypatch)


def run(coro):
    return asyncio.run(coro)


def refuse(st, *actions):
    orig = st.answer
    st.answer = lambda a, p: {"status": "Rejected"} if a in actions else orig(a, p)


def now():
    return datetime.now(UTC).isoformat()


async def station_window(st, wh, idtag="Local_Reserve", preparing=True):
    """Fact 3 / tx 7-9: the station opens the charge itself, ends it with
    Finishing, then Reserved; no StopTransaction; refuses a stop by that number."""
    res = await st.send("StartTransaction", {"connectorId": 1, "idTag": idtag, "meterStart": 0})
    if preparing:
        await st.status("Preparing")
    await st.status("Charging")
    await st.meter(meter(wh, ONE if wh else ZERO))
    await st.status("Finishing")
    await st.status("Reserved")
    refuse(st, "RemoteStopTransaction")
    return res[2]["transactionId"]


# fact 1 -------------------------------------------------------------------
def test_f1_stop_from_ha_closes_by_stoptransaction():
    async def go():
        async with Bench() as (c, st):
            sw = ChargingSwitch(c)
            res = await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            tx = res[2]["transactionId"]
            await st.status("Charging")
            await st.meter(meter(140, ONE))
            assert sw.is_on
            base = c.totals.month_wh
            await c.stop()
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": 140, "timestamp": now(), "reason": "Remote"})
            await st.status("Finishing")
            assert not sw.is_on and c.tx_id is None
            assert c.totals.month_wh - base == pytest.approx(0)
            assert c.last_session["energy_kwh"] == 0.14

    run(go())


# fact 2 / 3 / 6: the lock, with and without energy ------------------------
@pytest.mark.parametrize("wh", [8660, 90, 0], ids=["tomasz-8660Wh", "tx9-90Wh", "tx7-0Wh"])
def test_f2_f3_held_charge_is_not_running(wh):
    async def go():
        async with Bench() as (c, st):
            sw = ChargingSwitch(c)
            tx = await station_window(st, wh)
            assert not sw.is_on  # fix B at 0 Wh: on
            assert c.tx_id == tx and c.energy.open_record is not None  # session kept
            await c.stop()  # fix B at 0 Wh: ChargerError rejected
            await c.start()  # fix B at 0 Wh: already_charging, nothing sent
            assert "RemoteStartTransaction" in st.actions()

    run(go())


def test_f6_ha_start_outside_station_window_0wh():
    """tx 10: RemoteStart Accepted, StartTransaction, Preparing, Charging 2 s, Finishing, 0 Wh."""

    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            sw = ChargingSwitch(c)
            await c.start()
            res = await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Preparing")
            assert sw.is_on  # start phase
            with pytest.raises(ChargerError) as e:
                await c.start()
            assert e.value.code == "already_charging"
            await st.status("Charging")
            await st.status("Finishing")
            refuse(st, "RemoteStopTransaction")
            assert not sw.is_on  # fix B: on (0 Wh)
            await c.stop()  # fix B: rejected error
            # window open, minute ticks: Finishing after Charging is no plug-in -> no start loop
            n = st.actions().count("RemoteStartTransaction")
            c._last_auto_start = float("-inf")
            await c.schedule_tick(datetime(2026, 12, 24, 1, 0, 30, tzinfo=UTC))
            c._last_auto_start = float("-inf")
            await c.schedule_tick(datetime(2026, 12, 24, 1, 1, 30, tzinfo=UTC))
            await asyncio.sleep(0.2)
            assert st.actions().count("RemoteStartTransaction") == n
            assert c.tx_id == res[2]["transactionId"]

    run(go())


# HA schedule on a held 0 Wh charge ----------------------------------------
def test_schedule_window_end_no_stop_and_opening_starts_at_0wh():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            await station_window(st, 0)
            await c.schedule_tick(datetime(2026, 12, 23, 4, 59, tzinfo=UTC))
            await c.schedule_tick(datetime(2026, 12, 23, 5, 0, 30, tzinfo=UTC))
            await asyncio.sleep(0.2)
            assert "RemoteStopTransaction" not in st.actions()  # fix B 0 Wh: sent, Rejected
            c._last_auto_start = float("-inf")
            await c.schedule_tick(datetime(2026, 12, 23, 23, 59, tzinfo=UTC))
            await c.schedule_tick(datetime(2026, 12, 24, 0, 0, 30, tzinfo=UTC))
            assert await wait_for(lambda: "RemoteStartTransaction" in st.actions())  # fix B 0 Wh: never

    run(go())


# fact 4 / 5 -----------------------------------------------------------------
def test_f4_next_station_window_while_0wh_held():
    async def go():
        async with Bench() as (c, st):
            base = c.totals.month_wh
            tx7 = await station_window(st, 0)
            tx8 = await station_window(st, 0, preparing=False)
            assert tx8 != tx7 and c.tx_id == tx8
            assert c.last_session["energy_kwh"] == 0.0
            assert c.totals.month_wh - base == pytest.approx(0)
            assert not ChargingSwitch(c).is_on

    run(go())


def test_f5_ha_start_over_held_charge_with_energy_counts_once():
    async def go():
        async with Bench() as (c, st):
            base = c.totals.month_wh
            await station_window(st, 90)
            await c.start()
            res = await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Preparing")
            await st.status("Charging")
            await st.meter(meter(500, ONE))
            assert ChargingSwitch(c).is_on and c.tx_id == res[2]["transactionId"]
            assert c.last_session["energy_kwh"] == 0.09
            assert c.totals.month_wh - base == pytest.approx(590)

    run(go())


# fact 7 -----------------------------------------------------------------
def test_f7_pauses_are_running_and_refusal_is_an_error():
    async def go():
        async with Bench() as (c, st):
            sw = ChargingSwitch(c)
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Charging")
            await st.meter(meter(300, ONE))
            for pause in ("SuspendedEV", "SuspendedEVSE"):
                await st.status(pause)
                assert sw.is_on
                with pytest.raises(ChargerError) as e:
                    await c.start()
                assert e.value.code == "already_charging"
            refuse(st, "RemoteStopTransaction")
            with pytest.raises(ChargerError) as e:
                await c.stop()
            assert e.value.code == "rejected"

    run(go())


def test_f7_car_did_not_take_the_start_still_caught(monkeypatch):
    import gnlt_charger.charger as cm

    monkeypatch.setattr(cm, "EMPTY_SESSION_S", 0.3)

    async def go():
        async with Bench() as (c, st):
            sw = ChargingSwitch(c)
            refuse(st, "RemoteStopTransaction")
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Finishing")
            assert sw.is_on  # start phase
            assert await wait_for(lambda: c.empty_session)  # the notice state
            assert not sw.is_on
            with pytest.raises(ChargerError) as e:
                await c.start()
            assert e.value.code == "replug"

    run(go())


def test_f7_soft_reset_same_number_charges_on():
    async def go():
        async with Bench() as (c, st):
            base = c.totals.month_wh
            tx = await station_window(st, 0)
            await st.status("Charging")  # same number continues
            assert ChargingSwitch(c).is_on and c.tx_id == tx
            await st.meter(meter(700, ONE))
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": 700, "timestamp": now()})
            await st.status("Finishing")
            assert await wait_for(lambda: c.tx_id is None)
            assert c.totals.month_wh - base == pytest.approx(700)

    run(go())


# fact 8 -----------------------------------------------------------------
@pytest.mark.parametrize("held_wh", [8660, 0])
def test_f8_held_then_charges_on_under_same_number_counts_once(held_wh):
    async def go():
        async with Bench() as (c, st):
            base = c.totals.month_wh
            tx = await station_window(st, held_wh)
            await st.status("Charging")
            for wh in (held_wh + 300, held_wh + 3340):
                await st.meter(meter(wh, ONE))
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": held_wh + 3340, "timestamp": now()})
            await st.status("Finishing")
            await asyncio.sleep(0.3)
            assert c.totals.month_wh - base == pytest.approx(held_wh + 3340)

    run(go())


# HA restart -------------------------------------------------------------
def test_restart_with_held_0wh_charge():
    async def go():
        b1 = Bench()
        async with b1 as (c, st):
            await station_window(st, 0)
            await asyncio.sleep(0.1)
        async with Bench(stored=dict(b1.saved)) as (c2, st2):
            sw = ChargingSwitch(c2)
            assert c2.status is None and sw.is_on  # unknown: the open session is believed
            await st2.status("Reserved")
            assert not sw.is_on  # fix B: on
            await c2.start()
            assert "RemoteStartTransaction" in st2.actions()

    run(go())


def test_restart_mid_charge_and_old_storage():
    async def go():
        b1 = Bench()
        async with b1 as (c, st):
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Charging")
            await st.meter(meter(200, ONE))
            await asyncio.sleep(0.1)
        old = dict(b1.saved)
        old.pop("tx_charged", None)  # storage of 0.2.11 / fix B
        async with Bench(stored=old) as (c2, st2):
            await st2.status("Charging")
            assert ChargingSwitch(c2).is_on
            await st2.status("Finishing")
            assert not ChargingSwitch(c2).is_on  # energy > 0 -> charged

    run(go())


# --- reconcile: the three differences, behaviour only --------------------
async def _charged_then(st, status):
    await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
    await st.status("Charging")
    await st.meter(meter(300, ONE))
    await st.status(status)


def test_d2_restart_inside_start_phase_station_status_decides():
    """Difference 2: after an HA restart a fresh tx in Preparing - read as the station says."""
    async def go():
        b1 = Bench()
        async with b1 as (c, st):
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Preparing")
            assert ChargingSwitch(c).is_on
            await asyncio.sleep(0.1)
        async with Bench(stored=dict(b1.saved)) as (c2, st2):
            assert ChargingSwitch(c2).is_on  # status unknown: session believed
            await st2.status("Preparing")
            on_after = ChargingSwitch(c2).is_on
            await st2.status("Charging")
            assert ChargingSwitch(c2).is_on
            print("\nRESTART_IN_START_PHASE switch_on_in_Preparing=%s" % on_after)

    run(go())


def test_d3_own_charge_paused_start_still_sent():
    """Not one of the three named differences, but in v2: the charger's own
    charge (no tx) paused in SuspendedEVSE - switch and manual start as before fix B."""
    async def go():
        async with Bench() as (c, st):
            await st.status("Preparing")
            await st.status("Charging")  # charger's own charge, no StartTransaction
            await st.status("SuspendedEVSE")
            assert c.tx_id is None
            assert not ChargingSwitch(c).is_on  # before: off
            await c.start()  # before: sent
            assert "RemoteStartTransaction" in st.actions()

    run(go())
