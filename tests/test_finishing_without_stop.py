"""A charge the charger ended without StopTransaction (customer log 23.12.2026,
A3C_2.7, integration 0.2.11).

The charge ran from 01:00, last reading 01:59:01 (8660 Wh), then
StatusNotification Finishing (01:59:04) and Reserved (02:02:04) and NO
StopTransaction. RemoteStopTransaction for that number was answered Rejected
(06:00, 06:12). 0.2.11 kept the session open, which is right for the energy:
the charger still holds the number - after a reboot it charged on under it
(22.12.2026: 10300 Wh, register from zero, 380 Wh more, StopTransaction of the
same number). What was wrong: the switch read "on", every stop failed with
"rejected", every start - also the schedule's - was refused with
"already_charging" without asking the charger.

So: the session and its energy stay as they were; the charge only stops being
taken for a running one.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest
from gnlt_charger.charger import ChargerError, ChargerSettings
from gnlt_charger.logic import Schedule
from gnlt_charger.switch import ChargingSwitch

from sim import Bench, fast, meter, wait_for

THREE = {"L1": 14.0, "L2": 14.0, "L3": 14.0}
SCHEDULE = Schedule(enabled=True, start_min=60, end_min=360, days="all", stop_at_end=True)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    fast(monkeypatch)


def run(coro):
    return asyncio.run(coro)


def refuse(st, *actions):
    """From now on the charger answers Rejected to these commands."""
    orig = st.answer
    st.answer = lambda action, payload: {"status": "Rejected"} if action in actions else orig(action, payload)


async def charged(st, wh=8660, at=None):
    res = await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
    await st.status("Charging")
    await st.meter(meter(wh, THREE), at=at)
    return res[2]["transactionId"]


async def held(st, wh=8660, at=None):
    """The customer sequence: a real charge, Finishing, Reserved, no StopTransaction."""
    tx = await charged(st, wh, at)
    await st.status("Finishing")
    await st.status("Reserved")
    refuse(st, "RemoteStopTransaction")
    return tx


def test_switch_reads_off_while_the_charger_holds_the_ended_charge():
    async def go():
        async with Bench() as (c, st):
            switch = ChargingSwitch(c)
            tx = await charged(st)
            assert switch.is_on
            await st.status("Finishing")
            assert not switch.is_on  # 0.2.11: on
            await st.status("Reserved")
            assert not switch.is_on
            # The session and its energy are kept: the charger holds the number.
            assert c.tx_id == tx and c.held_after_charge
            assert c.energy.open_record is not None and c.session_wh == 8660

    run(go())


def test_refused_stop_of_a_held_charge_is_no_error_but_still_one_while_charging():
    async def go():
        async with Bench() as (c, st):
            tx = await charged(st)
            refuse(st, "RemoteStopTransaction")
            with pytest.raises(ChargerError) as err:
                await c.stop()  # a real running charge refused: still an error
            assert err.value.code == "rejected"
            await st.status("Finishing")
            await st.status("Reserved")
            await c.stop()  # 0.2.11: ChargerError("rejected")
            assert st.actions().count("RemoteStopTransaction") == 2
            assert c.tx_id == tx  # nothing closed on a refusal

    run(go())


def test_start_of_a_held_charge_is_sent_to_the_charger():
    async def go():
        async with Bench() as (c, st):
            await charged(st)
            with pytest.raises(ChargerError) as err:
                await c.start()  # charging: still refused here
            assert err.value.code == "already_charging"
            await st.status("Finishing")
            await st.status("Reserved")
            await c.start()  # 0.2.11: ChargerError("already_charging"), nothing sent
            assert "RemoteStartTransaction" in st.actions()

    run(go())


def test_start_refused_by_the_charger_after_a_restart_of_home_assistant():
    """After a restart the cable sensor is unknown in Reserved; the held charge
    means the cable is in, so the refusal gets the text about the car/cable."""

    async def go():
        b1 = Bench()
        async with b1 as (c, st):
            await held(st)
            await asyncio.sleep(0.1)
        async with Bench(stored=dict(b1.saved)) as (c2, st2):
            refuse(st2, "RemoteStopTransaction", "RemoteStartTransaction")
            await st2.status("Reserved")
            assert c2.cable_connected is None
            with pytest.raises(ChargerError) as err:
                await c2.start()  # 0.2.11: already_charging
            assert err.value.code == "start_rejected"

    run(go())


def test_new_transaction_after_a_held_charge_shows_it_as_the_last_one():
    async def go():
        async with Bench() as (c, st):
            last = (datetime.now(UTC) - timedelta(hours=4)).replace(microsecond=0)
            tx = await held(st, at=last.isoformat())
            month = c.totals.month_wh
            res = await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            tx2 = res[2]["transactionId"]
            assert c.tx_id == tx2 != tx
            # 0.2.11: last_session stayed None - the held charge was never shown.
            assert c.last_session is not None and c.last_session["energy_kwh"] == 8.66
            assert abs((datetime.fromisoformat(c.last_session["finished"]) - last).total_seconds()) < 2
            assert c.totals.month_wh == month  # nothing counted twice
            # A late final figure of the held charge corrects it once.
            await st.status("Charging")
            await st.meter(meter(300, THREE))
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": 8700,
                                              "timestamp": last.isoformat()})
            await asyncio.sleep(0.1)
            assert c.tx_id == tx2
            assert c.last_session["energy_kwh"] == 8.7
            assert c.totals.month_wh == pytest.approx(month + 300 + 40)

    run(go())


def test_charger_charging_on_under_the_held_number_counts_once():
    """What the charger did on 22.12.2026. A fix that closed the session on
    Reserved counted 20660 Wh here instead of the charger's 12000."""

    async def go():
        async with Bench() as (c, st):
            switch = ChargingSwitch(c)
            base = c.totals.month_wh
            tx = await held(st)
            assert not switch.is_on  # 0.2.11: on
            await st.status("Charging")
            assert switch.is_on
            for wh in (9000, 10000, 12000):
                await st.meter(meter(wh, THREE))
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": 12000,
                                              "timestamp": datetime.now(UTC).isoformat()})
            await st.status("Finishing")
            assert await wait_for(lambda: c.tx_id is None)
            assert c.totals.month_wh - base == pytest.approx(12000)
            assert c.last_session["energy_kwh"] == 12.0

    run(go())


def test_window_opening_starts_from_a_held_charge_once_also_after_a_restart():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=3, schedule=SCHEDULE)
        b1 = Bench(s)
        async with b1 as (c, st):
            await held(st)
            await asyncio.sleep(0.1)
        async with Bench(s, stored=dict(b1.saved)) as (c2, st2):
            await st2.status("Reserved")
            assert c2.cable_connected is None
            c2._last_auto_start = float("-inf")  # (a fresh test machine is < 180 s up)
            await c2.schedule_tick(datetime(2026, 12, 23, 23, 59, tzinfo=UTC))  # 00:59 Warsaw, closed
            await c2.schedule_tick(datetime(2026, 12, 24, 0, 0, 30, tzinfo=UTC))  # 01:00, opens
            assert await wait_for(lambda: "RemoteStartTransaction" in st2.actions())  # 0.2.11: never
            c2._last_auto_start = float("-inf")
            await c2.schedule_tick(datetime(2026, 12, 24, 0, 1, 30, tzinfo=UTC))  # 01:01, still open
            await asyncio.sleep(0.2)
            assert st2.actions().count("RemoteStartTransaction") == 1  # at the opening only

    run(go())


def test_window_end_sends_no_stop_to_a_held_charge():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=3, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            await held(st)
            await c.schedule_tick(datetime(2026, 12, 23, 4, 59, tzinfo=UTC))  # 05:59 Warsaw
            await c.schedule_tick(datetime(2026, 12, 23, 5, 0, 30, tzinfo=UTC))  # 06:00, closed
            await asyncio.sleep(0.2)
            assert "RemoteStopTransaction" not in st.actions()  # 0.2.11: sent, Rejected
            assert c.tx_id is not None

    run(go())


def test_window_opening_in_reserved_after_a_normal_stop():
    """The charger waits for its own schedule in Reserved: the Home Assistant
    window starts once (a start from Reserved was accepted, EVB bench
    25.09.2026). Without the cable nothing is sent."""

    async def go():
        s = ChargerSettings(max_current_a=16, phases=3, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            tx = await charged(st)
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": 8660,
                                              "timestamp": datetime.now(UTC).isoformat()})
            await st.status("Finishing")
            await st.status("Reserved")
            c._last_auto_start = float("-inf")
            await c.schedule_tick(datetime(2026, 12, 23, 23, 59, tzinfo=UTC))
            await c.schedule_tick(datetime(2026, 12, 24, 0, 0, 30, tzinfo=UTC))
            assert await wait_for(lambda: "RemoteStartTransaction" in st.actions())  # 0.2.11: never
        async with Bench(s) as (c, st):
            await st.status("Available")
            await st.status("Reserved")
            c._last_auto_start = float("-inf")
            await c.schedule_tick(datetime(2026, 12, 23, 23, 59, tzinfo=UTC))
            await c.schedule_tick(datetime(2026, 12, 24, 0, 0, 30, tzinfo=UTC))
            await asyncio.sleep(0.2)
            assert "RemoteStartTransaction" not in st.actions()

    run(go())


def test_held_charge_is_logged_once(caplog):
    async def go():
        async with Bench() as (c, st):
            with caplog.at_level(logging.WARNING, logger="gnlt_charger.charger"):
                # A normal end first: StopTransaction, then Finishing - no line.
                tx = await charged(st, 500)
                await st.send("StopTransaction", {"transactionId": tx, "meterStop": 500,
                                                  "timestamp": datetime.now(UTC).isoformat()})
                await st.status("Finishing")
                await st.status("Reserved")
                assert not [r for r in caplog.records if "keeps its number" in r.getMessage()]
                await held(st)
                await st.status("Reserved")  # the same status again: no new line
            lines = [r for r in caplog.records if "keeps its number" in r.getMessage()]
            assert len(lines) == 2, [r.getMessage() for r in lines]  # Finishing, Reserved

    run(go())


def test_empty_session_is_not_a_held_charge():
    """Guard (passes on 0.2.11 too): a start the car never took is not held -
    the charger may still charge in it when the car wakes up."""

    async def go():
        async with Bench() as (c, st):
            switch = ChargingSwitch(c)
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Preparing")
            await st.status("Finishing")
            assert switch.is_on
            refuse(st, "RemoteStopTransaction")
            with pytest.raises(ChargerError):
                await c.stop()
            with pytest.raises(ChargerError) as err:
                await c.start()
            assert err.value.code == "already_charging"

    run(go())


def test_held_charge_that_goes_to_preparing_is_held_too():
    """A held session went Finishing -> Preparing after a long idle (partner's
    bench 25.09.2026); without a reboot of the charger it is no running charge."""

    async def go():
        async with Bench() as (c, st):
            switch = ChargingSwitch(c)
            await charged(st)
            await st.status("Finishing")
            await st.status("Preparing")
            assert not switch.is_on  # 0.2.11: on
            await c.start()  # 0.2.11: already_charging
            assert "RemoteStartTransaction" in st.actions()

    run(go())


def test_stop_of_the_held_number_after_the_next_start_ends_the_held_charge():
    """After a start over a held charge the charger may close the old number
    only then: that stop is the held charge's end, not the new one's."""

    async def go():
        async with Bench() as (c, st):
            base = c.totals.month_wh
            tx = await held(st)
            res = await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            tx2 = res[2]["transactionId"]
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": 8700,
                                              "timestamp": datetime.now(UTC).isoformat()})
            await st.status("Preparing")
            await st.status("Charging")
            await asyncio.sleep(0.2)
            assert c.tx_id == tx2  # 0.2.11: closed as a foreign stop
            assert c.totals.month_wh - base == pytest.approx(8700)  # 0.2.11: 8660 + 8700
            assert c.last_session["energy_kwh"] == 8.7

    run(go())


def test_next_charge_run_under_the_held_number_keeps_the_old_rule():
    """Guard (passes on 0.2.11 too): the charger runs the new charge under the
    old number (partner's bench 25.09.2026) - its stop ends the running one."""

    async def go():
        async with Bench() as (c, st):
            base = c.totals.month_wh
            tx = await held(st)
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Charging")
            await st.meter(meter(3000, THREE))
            await st.send("StopTransaction", {"transactionId": tx, "meterStop": 3000,
                                              "timestamp": datetime.now(UTC).isoformat()})
            await st.status("Finishing")
            assert await wait_for(lambda: c.tx_id is None)
            assert c.totals.month_wh - base == pytest.approx(8660 + 3000)
            assert c.last_session["energy_kwh"] == 3.0

    run(go())
