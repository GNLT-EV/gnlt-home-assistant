"""3.14: the stop at the end of the HA schedule window is repeated until the
charge ends. Stand 24.12.2026 11:43 (A3C_3.1): RemoteStop at the window end got
no answer, the station dropped the link and came back 22 s later still
Charging; Home Assistant never tried again."""

import asyncio
from datetime import UTC, datetime

import pytest
from gnlt_charger.charger import ChargerSettings
from gnlt_charger.logic import Schedule

from sim import Bench, FakeStation, fast, meter, ts

ONE = {"L1": 9.0, "L2": 0.0, "L3": 0.0}
SCHEDULE = Schedule(enabled=True, start_min=60, end_min=360, days="all", stop_at_end=True)  # 01:00-06:00 Warsaw
OPEN = datetime(2026, 12, 23, 4, 59, tzinfo=UTC)
CLOSED = datetime(2026, 12, 23, 5, 0, 30, tzinfo=UTC)
LATER = datetime(2026, 12, 23, 5, 1, 30, tzinfo=UTC)
LATER2 = datetime(2026, 12, 23, 5, 2, 30, tzinfo=UTC)
BOOT = {"chargePointModel": "Home OCPP", "chargePointVendor": "AEFA", "firmwareVersion": "SW:A3C_3.1-HW:B07_0.4"}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    fast(monkeypatch)


async def tx_meter(st, tx, wh):
    """MeterValues of a numbered transaction, as the charger sends them."""
    await st.send("MeterValues", {"connectorId": 1, "transactionId": tx, "meterValue": [{"timestamp": ts(), "sampledValue": meter(wh, ONE)}]})


def stops(st):
    return st.actions().count("RemoteStopTransaction")


async def _charging(c, st):
    await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
    await st.status("Charging")
    await st.meter(meter(500, ONE))
    await c.schedule_tick(OPEN)


def test_link_down_at_window_end_stop_sent_after_reconnect():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        b = Bench(s)
        async with b as (c, st):
            await _charging(c, st)
            await st.close()
            await asyncio.sleep(0.2)
            await c.schedule_tick(CLOSED)  # window end while the link is down
            st2 = FakeStation(b.port)
            await st2.connect()
            b.station = st2
            await st2.send("BootNotification", BOOT)
            await st2.status("Charging")
            await asyncio.sleep(0.2)
            await c.schedule_tick(LATER)  # nothing from that charge yet: no stop
            await asyncio.sleep(0.2)
            assert stops(st2) == 0
            await tx_meter(st2, c.tx_id, 600)  # the same charge goes on
            await c.schedule_tick(LATER2)
            await asyncio.sleep(0.2)
            assert stops(st2) == 1

    asyncio.run(go())


@pytest.mark.parametrize("status", ["Faulted", "Unavailable"])
def test_stop_repeated_while_our_charge_runs_on(status):
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            await _charging(c, st)
            await st.status(status)
            st.answer = lambda a, p: {"status": "Rejected"} if a == "RemoteStopTransaction" else {"status": "Accepted"}
            await c.schedule_tick(CLOSED)
            await asyncio.sleep(0.2)
            assert stops(st) == 1
            await st.status("Charging")  # the fault cleared, same transaction
            await tx_meter(st, c.tx_id, 600)
            await c.schedule_tick(LATER)
            await asyncio.sleep(0.2)
            assert stops(st) == 2

    asyncio.run(go())


def test_no_repeat_after_the_charge_ended_and_a_new_start_is_not_stopped():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            await _charging(c, st)
            await c.schedule_tick(CLOSED)
            await asyncio.sleep(0.2)
            assert stops(st) == 1
            await st.send("StopTransaction", {"transactionId": c.tx_id or 1, "meterStop": 500, "timestamp": "2026-12-23T05:00:35Z"})
            await st.status("Finishing")
            # the owner starts by hand after the window: not stopped by the schedule
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 500})
            await st.status("Charging")
            await c.schedule_tick(LATER)
            await c.schedule_tick(LATER2)
            await asyncio.sleep(0.2)
            assert stops(st) == 1

    asyncio.run(go())


def test_nothing_charging_at_window_end_no_stop_later():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            await st.status("Preparing")
            await c.schedule_tick(OPEN)
            await st.status("Available")
            await c.schedule_tick(CLOSED)
            await st.status("Charging")  # the charger's own charge starts later
            await c.schedule_tick(LATER)
            await asyncio.sleep(0.2)
            assert stops(st) == 0

    asyncio.run(go())
