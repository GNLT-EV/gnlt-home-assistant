"""Two charger entries set up at the same time (Home Assistant starts all
entries of one integration together): one shared OCPP server and one
DomainData, never a second bind of the same port."""

import asyncio
import socket
from types import SimpleNamespace

import gnlt_charger as integ


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SlowStore:
    """Store whose first load yields to the loop, like the real disk read."""

    def __init__(self, hass, version, key):
        pass

    async def async_load(self):
        await asyncio.sleep(0.01)
        return {}


def run_many(monkeypatch, n):
    monkeypatch.setattr(integ, "Store", SlowStore)
    hass = SimpleNamespace(data={}, config=SimpleNamespace(time_zone="Europe/Warsaw", country="PL"))
    port = free_port()

    async def main():
        results = await asyncio.gather(
            *(integ.async_ensure_server(hass, port) for _ in range(n)),
            return_exceptions=True,
        )
        data = hass.data.get(integ.DOMAIN)
        if data is not None and data.server is not None:
            await data.server.stop()
        for r in results:
            if isinstance(r, integ.DomainData) and r is not data and r.server is not None:
                await r.server.stop()
        return results, data

    return asyncio.run(main())


def check(results, data):
    errors = [r for r in results if isinstance(r, BaseException)]
    assert not errors, f"a setup failed: {errors!r}"
    assert all(r is data for r in results)
    assert data.server is not None


def test_two_setups_share_one_server(monkeypatch):
    check(*run_many(monkeypatch, 2))


def test_ten_setups_share_one_server(monkeypatch):
    check(*run_many(monkeypatch, 10))


class DiskStore:
    """Store over one shared "disk" dict; load and save yield to the loop."""

    disk: dict = {}

    def __init__(self, hass, version, key):
        pass

    async def async_load(self):
        await asyncio.sleep(0.01)
        return dict(DiskStore.disk)

    async def async_save(self, data):
        await asyncio.sleep(0)
        DiskStore.disk = dict(data)

    def async_delay_save(self, data_func, delay):
        DiskStore.disk = dict(data_func())


def run_remove_with_setup(monkeypatch, remove_first):
    """The last entry was unloaded and removed (shared data already dropped)
    while another entry sets up, e.g. a removal during a restart."""
    monkeypatch.setattr(integ, "Store", DiskStore)
    DiskStore.disk = {"A": {"kwh": 1}, "B": {"kwh": 2}}
    hass = SimpleNamespace(data={}, config=SimpleNamespace(time_zone="Europe/Warsaw", country="PL"))
    port = free_port()
    entry = SimpleNamespace(data={integ.CONF_IDENTITY: "A"})

    async def main():
        remove = integ.async_remove_entry(hass, entry)
        setup = integ.async_ensure_server(hass, port)
        await asyncio.gather(*((remove, setup) if remove_first else (setup, remove)))
        data = hass.data[integ.DOMAIN]
        await data.server.stop()
        return data

    return asyncio.run(main())


def check_removed(data):
    # The live copy is saved again on the next counter change: if it still
    # holds the removed charger, its counters come back.
    assert "A" not in data.stored, "removed charger is back in the shared data"
    assert "A" not in DiskStore.disk
    assert "B" in data.stored


def test_remove_while_setup_starts(monkeypatch):
    check_removed(run_remove_with_setup(monkeypatch, remove_first=True))


def test_setup_while_remove_starts(monkeypatch):
    check_removed(run_remove_with_setup(monkeypatch, remove_first=False))


class FakeServer:
    port = 9000
    stopped = False

    async def stop(self):
        self.stopped = True


def test_unload_last_entry_while_a_new_charger_connects():
    """A charger connects while the last entry is unloading: the server still
    listens while the known chargers close their sockets one by one."""
    hass = SimpleNamespace(
        data={},
        config=SimpleNamespace(time_zone="Europe/Warsaw", country="PL"),
    )

    async def unload_platforms(entry, platforms):
        return True

    hass.config_entries = SimpleNamespace(async_unload_platforms=unload_platforms)
    DiskStore.disk = {}
    data = integ.DomainData(store=DiskStore(hass, 1, "k"), stored={}, server=FakeServer(), entries=1)
    hass.data[integ.DOMAIN] = data
    connect = integ._charger_factory(hass, data)

    class ClosingCharger:
        async def shutdown(self):
            await asyncio.sleep(0)  # ws.close() waits for the charger's answer
            connect("NEW-CHARGER")  # what OcppServer._handle does on a connect

    data.chargers["A"] = ClosingCharger()
    data.chargers["B"] = ClosingCharger()
    entry = SimpleNamespace(runtime_data=SimpleNamespace(adopted=True))

    async def main():
        return await integ.async_unload_entry(hass, entry)

    assert asyncio.run(main()) is True
    assert data.server.stopped
    assert integ.DOMAIN not in hass.data
