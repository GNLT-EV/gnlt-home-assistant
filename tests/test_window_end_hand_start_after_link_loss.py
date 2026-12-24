"""Review 3.14: nothing charges when the link drops inside the window; the window
ends while the link is down; the owner starts a charge by hand (RFID) after the
window; the link comes back. The schedule must not stop that charge."""
import asyncio
from datetime import UTC, datetime

import pytest
from gnlt_charger.charger import ChargerSettings
from gnlt_charger.logic import Schedule

from sim import Bench, FakeStation, fast

SCHEDULE = Schedule(enabled=True, start_min=60, end_min=360, days="all", stop_at_end=True)
OPEN = datetime(2026, 12, 23, 4, 59, tzinfo=UTC)
CLOSED = datetime(2026, 12, 23, 5, 0, 30, tzinfo=UTC)
LATER = datetime(2026, 12, 23, 6, 30, 30, tzinfo=UTC)
BOOT = {"chargePointModel": "Home OCPP", "chargePointVendor": "AEFA", "firmwareVersion": "SW:A3C_3.1-HW:B07_0.4"}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    fast(monkeypatch)


def test_hand_start_after_window_end_during_link_loss_not_stopped():
    async def go():
        s = ChargerSettings(max_current_a=16, phases=1, schedule=SCHEDULE)
        b = Bench(s)
        async with b as (c, st):
            await st.status("Available")
            await c.schedule_tick(OPEN)
            await st.close()
            await asyncio.sleep(0.2)
            await c.schedule_tick(CLOSED)  # window ends, link down, nothing charging
            st2 = FakeStation(b.port)
            await st2.connect()
            b.station = st2
            await st2.send("BootNotification", BOOT)
            await st2.status("Preparing")
            await st2.send("StartTransaction", {"connectorId": 1, "idTag": "RFID1", "meterStart": 0})
            await st2.status("Charging")
            await asyncio.sleep(0.2)
            await c.schedule_tick(LATER)
            await asyncio.sleep(0.2)
            assert st2.actions().count("RemoteStopTransaction") == 0

    asyncio.run(go())
