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
