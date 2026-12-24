"""Review 3.14: our charge A runs, the link drops, the window ends while the link
is down. During the outage A ends (StopTransaction for A never delivered - the
charger is known to lose StopTransaction, charger.py _on_StopTransaction) and the
owner re-plugs; the charger starts its own charge offline (no StartTransaction,
logic.parse_frame). The link comes back: Boot + Charging. That charge began after
the window: the schedule must not stop it (base: no stop)."""
import asyncio
from datetime import UTC, datetime

import pytest
from gnlt_charger.charger import ChargerSettings
from gnlt_charger.logic import Schedule

from sim import Bench, FakeStation, fast, meter

ONE = {"L1": 9.0, "L2": 0.0, "L3": 0.0}
SCHEDULE = Schedule(enabled=True, start_min=60, end_min=360, days="all", stop_at_end=True)
OPEN = datetime(2026, 12, 23, 4, 59, tzinfo=UTC)
CLOSED = datetime(2026, 12, 23, 5, 0, 30, tzinfo=UTC)
LATER = datetime(2026, 12, 23, 6, 30, 30, tzinfo=UTC)
BOOT = {"chargePointModel": "Home OCPP", "chargePointVendor": "AEFA", "firmwareVersion": "SW:A3C_3.1-HW:B07_0.4"}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    fast(monkeypatch)


def test_offline_own_charge_after_window_not_stopped():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        b = Bench(s)
        async with b as (c, st):
            await st.send("StartTransaction", {"connectorId": 1, "idTag": "HomeAssistant", "meterStart": 0})
            await st.status("Charging")
            await st.meter(meter(500, ONE))
            await c.schedule_tick(OPEN)
            await st.close()
            await asyncio.sleep(0.2)
            await c.schedule_tick(CLOSED)  # window ends, link down
            st2 = FakeStation(b.port)
            await st2.connect()
            b.station = st2
            await st2.send("BootNotification", BOOT)
            await st2.status("Charging")  # the charger's own charge, begun 06:10 local
            await asyncio.sleep(0.2)
            await c.schedule_tick(LATER)
            await asyncio.sleep(0.2)
            assert st2.actions().count("RemoteStopTransaction") == 0

    asyncio.run(go())
