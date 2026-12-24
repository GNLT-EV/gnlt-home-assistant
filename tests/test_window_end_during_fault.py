"""Review probe: a fault (or Unavailable) with our open transaction across the
end of the HA schedule window. OCPP 1.6 4.9 allows Faulted -> Charging (I3) and
Unavailable -> Charging (H3): the same transaction charges on after the fault."""

import asyncio
from datetime import UTC, datetime

import pytest
from gnlt_charger.charger import ChargerSettings
from gnlt_charger.logic import Schedule

from sim import Bench, fast, meter

ONE = {"L1": 9.0, "L2": 0.0, "L3": 0.0}
SCHEDULE = Schedule(enabled=True, start_min=60, end_min=360, days="all", stop_at_end=True)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    fast(monkeypatch)


@pytest.mark.parametrize("status", ["Faulted", "Unavailable"])
def test_window_end_during_fault_still_stops_our_charge(status):
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        async with Bench(s) as (c, st):
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Charging")
            await st.meter(meter(3000, ONE))
            await st.status(status)  # transaction still open, no StopTransaction
            assert c.tx_id is not None
            await c.schedule_tick(datetime(2026, 12, 23, 4, 59, tzinfo=UTC))  # window open (01:00-06:00 local)
            await c.schedule_tick(datetime(2026, 12, 23, 5, 0, 30, tzinfo=UTC))  # window closed
            await asyncio.sleep(0.2)
            assert "RemoteStopTransaction" in st.actions()

    asyncio.run(go())
