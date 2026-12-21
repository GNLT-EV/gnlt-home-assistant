"""Electricity price: base price, price periods, price sensor, Workday sensor,
the move of 0.2.11 settings (one night price) into a price period, and the
options forms that edit them."""

import asyncio
import tempfile
from datetime import datetime, timedelta
from types import MappingProxyType, SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from homeassistant import bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant

import gnlt_charger as integ
from gnlt_charger import config_flow as cf
from gnlt_charger.logic import DAY_OFF, WEEKDAYS, PricePeriod, Tariff, in_window, periods_clash
from gnlt_charger.pricing import bind, migrate_options, tariff_from_options

WAW = ZoneInfo("Europe/Warsaw")
MONDAY = datetime(2026, 12, 21, tzinfo=WAW)  # a Monday


def week_minutes():
    for m in range(0, 7 * 24 * 60, 5):
        yield MONDAY + timedelta(minutes=m)


# --- 0.2.11 settings keep their prices -----------------------------------------


@pytest.mark.parametrize(
    "start,end",
    [("23:00", "07:00"), ("23:00:00", "07:00:00"), ("13:00", "15:00"), ("22:00", "22:00"), ("00:00", "00:00"), (None, None)],
)
def test_old_night_price_gives_the_same_price_every_minute_of_the_week(start, end):
    old = {"price": 1.1, "night_price": 0.4, "night_start": start, "night_end": end}
    old = {k: v for k, v in old.items() if v is not None}
    new = tariff_from_options(migrate_options(old))
    s, e = (int(x) for x in (start or "23:00").split(":")[:2]), (int(x) for x in (end or "07:00").split(":")[:2])
    s_min, e_min = (lambda h, m: h * 60 + m)(*s), (lambda h, m: h * 60 + m)(*e)
    for local in week_minutes():
        # 0.2.11: Tariff.price_at = night price inside in_window(start, end, "all")
        expected = 0.4 if in_window(s_min, e_min, "all", local) else 1.1
        assert new.price_at(local) == expected, local


def test_single_price_stays_single_and_old_keys_stay_for_a_downgrade():
    assert migrate_options({"price": 0.9}) == {"price": 0.9}
    old = {"price": 0.9, "night_start": "23:00", "night_end": "07:00"}
    assert migrate_options(old) == old
    old = {"price": 0.9, "night_price": 0.5, "night_start": "21:30:00", "night_end": "06:00:00"}
    out = migrate_options(old)
    assert out == {**old, "price_periods": [{"days": list(WEEKDAYS), "start": "21:30", "end": "06:00", "price": 0.5}]}
    assert migrate_options(out) == out  # once


def test_no_tariff_is_not_set():
    assert not Tariff().is_set
    assert Tariff(price=0.5).is_set
    assert Tariff(periods=(PricePeriod(WEEKDAYS, 0, 0, 0.3),)).is_set
    assert Tariff(price_entity="sensor.price").is_set


# --- periods -------------------------------------------------------------------


def g12w(workday=True):
    """A two-zone tariff with cheap middays, nights and days off - entered by
    the owner, not a preset of the integration."""
    periods = [
        {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "13:00", "end": "15:00", "price": 0.5},
        {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "22:00", "end": "06:00", "price": 0.5},
        {"days": ["sat", "sun", DAY_OFF] if workday else ["sat", "sun"], "start": "00:00", "end": "00:00", "price": 0.5},
    ]
    opts = {"price": 1.2, "price_periods": periods}
    if workday:
        opts["workday_entity"] = "binary_sensor.workday"
    return tariff_from_options(opts)


@pytest.mark.parametrize(
    "when,price",
    [
        (datetime(2026, 12, 21, 5, 59, tzinfo=WAW), 0.5),  # Mon morning
        (datetime(2026, 12, 21, 6, 0, tzinfo=WAW), 1.2),
        (datetime(2026, 12, 21, 12, 59, tzinfo=WAW), 1.2),
        (datetime(2026, 12, 21, 13, 0, tzinfo=WAW), 0.5),
        (datetime(2026, 12, 21, 15, 0, tzinfo=WAW), 1.2),
        (datetime(2026, 12, 21, 22, 0, tzinfo=WAW), 0.5),
        (datetime(2026, 12, 26, 14, 0, tzinfo=WAW), 0.5),  # Saturday
        (datetime(2026, 12, 27, 23, 59, tzinfo=WAW), 0.5),  # Sunday
    ],
)
def test_periods_by_day_and_time(when, price):
    assert g12w(workday=False).price_at(when) == price


def test_day_off_comes_first_on_a_public_holiday():
    tariff = g12w()
    holiday = datetime(2026, 12, 24, 10, 0, tzinfo=WAW)  # Thursday
    assert tariff.own_price_at(holiday, day_off=False) == 1.2
    assert tariff.own_price_at(holiday, day_off=True) == 0.5
    # a day-off period that does not cover the hour gives way to the weekday ones
    t = Tariff(
        price=1.0,
        periods=(PricePeriod(("thu",), 9 * 60, 11 * 60, 0.7), PricePeriod((DAY_OFF,), 12 * 60, 14 * 60, 0.2)),
    )
    assert t.own_price_at(holiday, day_off=True) == 0.7
    assert t.own_price_at(holiday.replace(hour=12), day_off=True) == 0.2


def test_clash_only_for_different_prices_on_shared_days_and_minutes():
    a = PricePeriod(("mon", "tue"), 22 * 60, 6 * 60, 0.5)
    assert periods_clash(a, PricePeriod(("tue",), 5 * 60, 8 * 60, 0.9))
    assert not periods_clash(a, PricePeriod(("tue",), 6 * 60, 8 * 60, 0.9))  # touching, not overlapping
    assert not periods_clash(a, PricePeriod(("wed",), 0, 0, 0.9))
    assert not periods_clash(a, PricePeriod(("mon",), 0, 0, 0.5))  # same price
    assert not periods_clash(a, PricePeriod((DAY_OFF,), 0, 0, 0.9))  # days off come first, no order question


# --- sensors -------------------------------------------------------------------


class State:
    def __init__(self, state, unit=None):
        self.state = state
        self.attributes = {"unit_of_measurement": unit} if unit else {}


class States(dict):
    def get(self, key):  # noqa: D102
        return dict.get(self, key)


class FakeHass:
    def __init__(self):
        self.states = States()
        self.data = {}
        self.config = SimpleNamespace(currency="PLN")


def test_price_sensor_wins_and_keeps_its_last_good_value():
    hass = FakeHass()
    tariff = bind(hass, tariff_from_options({"price": 1.0, "price_entity": "sensor.spot"}))
    now = datetime.now(WAW)
    assert tariff.price_at(now) == 1.0  # no value yet: own prices
    hass.states["sensor.spot"] = State("0.62", "PLN/kWh")
    assert tariff.price_at(now) == 0.62
    hass.states["sensor.spot"] = State("unavailable")
    assert tariff.price_at(now) == 0.62
    hass.states["sensor.spot"] = State("-40", "PLN/MWh")
    assert tariff.price_at(now) == pytest.approx(-0.04)
    # options saved again while the sensor is unavailable: the last good value stays
    hass.states["sensor.spot"] = State("unknown")
    again = bind(hass, tariff_from_options({"price": 1.0, "price_entity": "sensor.spot"}))
    assert again.price_at(now) == pytest.approx(-0.04)


# (value, unit, currency of Home Assistant, price of 1 kWh or None = not taken)
UNITS = [
    ("0.62", "PLN/kWh", "PLN", 0.62),
    ("0.62", "zł/kWh", "PLN", 0.62),
    ("0.62", "pln / kwh", "PLN", 0.62),
    ("620", "PLN/MWh", "PLN", 0.62),
    ("0.00062", "PLN/Wh", "PLN", 0.62),
    ("0.62", None, "PLN", 0.62),  # an input_number without a unit
    ("0.62", "", "PLN", 0.62),
    ("-0.05", "PLN/kWh", "PLN", -0.05),  # negative spot prices are real
    # default units of price integrations (Nord Pool, Tibber, ENTSO-e, Octopus, Amber, Energi Data Service)
    ("0.25", "EUR/kWh", "EUR", 0.25),
    ("0.25", "€/kWh", "EUR", 0.25),
    ("1.5", "NOK/kWh", "NOK", 1.5),
    ("1.5", "SEK/kWh", "SEK", 1.5),
    ("2.1", "DKK/kWh", "DKK", 2.1),
    ("0.25", "GBP/kWh", "GBP", 0.25),
    ("0.3", "$/kWh", "AUD", 0.3),
    # refused: the form says so and shows the unit; never read as a price
    ("25", "c/kWh", "EUR", None),  # cents: a template sensor turns them into EUR/kWh
    ("62", "gr/kWh", "PLN", None),
    ("0.25", "EUR/kWh", "PLN", None),  # another currency
    ("37.5", "PLN", "PLN", None),  # money
    ("21.4", "°C", "PLN", None),
    ("1234", "kWh", "PLN", None),  # an energy meter
    ("0.25", "PLN/kW", "PLN", None),  # power
    ("0.25", "PLN/kWh/h", "PLN", None),
    ("0.62", "PLN/kWh", None, None),  # no currency in Home Assistant
    ("nan", "PLN/kWh", "PLN", None),
    ("inf", "PLN/kWh", "PLN", None),
]


@pytest.mark.parametrize("value,unit,currency,price", UNITS)
def test_price_from_a_sensor_in_any_unit(value, unit, currency, price):
    from gnlt_charger.pricing import sensor_price

    hass = FakeHass()
    hass.config.currency = currency
    hass.states["sensor.x"] = State(value, unit)
    got = sensor_price(hass, "sensor.x")
    assert got == (None if price is None else pytest.approx(price))


def test_currency_unknown_to_home_assistant_takes_no_unit_only():
    from gnlt_charger.pricing import price_factor

    assert price_factor("PLN/kWh", None) is None
    assert price_factor(None, None) == 1.0


def test_a_sensor_turned_to_a_wrong_unit_stops_being_used():
    # not the last good value forever: own prices apply until the unit is right again
    hass = FakeHass()
    tariff = bind(hass, tariff_from_options({"price": 1.0, "price_entity": "sensor.spot"}))
    now = datetime.now(WAW)
    hass.states["sensor.spot"] = State("0.62", "PLN/kWh")
    assert tariff.price_at(now) == 0.62
    hass.states["sensor.spot"] = State("0.25", "EUR/kWh")
    assert tariff.price_at(now) == 1.0
    hass.states["sensor.spot"] = State("unavailable")
    assert tariff.price_at(now) == 1.0
    hass.states["sensor.spot"] = State("unavailable")
    assert tariff.price_at(now) == 1.0  # the wrong-unit value was not kept


@pytest.mark.parametrize("price", [0.0, 0.62, 36.5, 250.0, 1500.0])
def test_price_box_takes_prices_of_any_currency(price):
    # a kWh costs tens or hundreds in HUF, JPY, KRW, CLP, thousands in IDR
    from gnlt_charger.price_flow import PRICE_BOX

    assert PRICE_BOX(price) == price


def test_workday_sensor_off_is_a_day_off():
    hass = FakeHass()
    tariff = bind(hass, g12w())
    today = datetime.now(WAW).replace(hour=10, minute=0, second=0, microsecond=0)
    weekend = today.weekday() >= 5
    hass.states["binary_sensor.workday"] = State("off")
    assert tariff.price_at(today) == 0.5
    hass.states["binary_sensor.workday"] = State("on")
    assert tariff.price_at(today) == (0.5 if weekend else 1.2)
    hass.states["binary_sensor.workday"] = State("unavailable")  # unknown: a working day
    assert tariff.price_at(today) == (0.5 if weekend else 1.2)


# --- Home Assistant: migration of the entry and the options forms -------------------


async def make_hass():
    hass = HomeAssistant(tempfile.mkdtemp(prefix="gnlt_tariff_"))
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await bootstrap.async_load_base_functionality(hass)
    await hass.config.async_set_time_zone("Europe/Warsaw")
    hass.config.currency = "PLN"
    hass.config.language = "en"
    return hass


def add_entry(hass, options, minor_version=2):
    entry = config_entries.ConfigEntry(
        data={"identity": "302512189048", "port": 9000},
        discovery_keys=MappingProxyType({}),
        domain=integ.DOMAIN,
        minor_version=minor_version,
        options=options,
        source="user",
        subentries_data=None,
        title="GNLT test",
        unique_id="302512189048",
        version=1,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    return entry


def options_flow(hass, entry):
    flow = cf.GnltConfigFlow.async_get_options_flow(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow.flow_id = "opt"
    return flow


def run(coro):
    return asyncio.run(coro)


def test_entry_of_0_2_11_is_migrated_once():
    async def go():
        hass = await make_hass()
        entry = add_entry(hass, {"price": 1.0, "night_price": 0.5, "night_start": "23:00:00", "night_end": "07:00:00"}, 1)
        assert await integ.async_migrate_entry(hass, entry)
        assert entry.minor_version == 2
        assert entry.options["price_periods"] == [{"days": list(WEEKDAYS), "start": "23:00", "end": "07:00", "price": 0.5}]
        assert tariff_from_options(entry.options).price_at(datetime(2026, 12, 21, 23, 30, tzinfo=WAW)) == 0.5
        await hass.async_stop(force=True)

    run(go())


def test_price_form_refuses_a_sensor_that_is_not_a_price_of_energy_in_ha_currency():
    async def go():
        hass = await make_hass()
        entry = add_entry(hass, {"price": 1.2})
        for eid, value, unit in (("sensor.cost_today", "37.5", "PLN"), ("sensor.temp", "21.4", "°C"),
                                 ("sensor.energy", "1234", "kWh"), ("sensor.eur", "0.25", "EUR/kWh"),
                                 ("sensor.groszy", "62", "gr/kWh")):
            hass.states.async_set(eid, value, {"unit_of_measurement": unit})
            result = await options_flow(hass, entry).async_step_price({"price": 1.2, "price_entity": eid})
            assert result["errors"] == {"price_entity": "price_unit"}, eid
            assert result["description_placeholders"]["unit"] == unit
        assert "price_entity" not in entry.options
        for unit in ("PLN/kWh", "zł/MWh"):
            hass.states.async_set("sensor.spot", "0.6", {"unit_of_measurement": unit})
            result = await options_flow(hass, entry).async_step_price({"price": 1.2, "price_entity": "sensor.spot"})
            assert result["type"] == "create_entry", unit
        await hass.async_stop(force=True)

    run(go())


def test_price_form_hides_sensors_of_this_integration():
    # our own "Current price" as the source would freeze the price at one value
    async def go():
        from homeassistant.helpers import entity_registry as er

        hass = await make_hass()
        entry = add_entry(hass, {"price": 1.2})
        reg = er.async_get(hass)
        own = reg.async_get_or_create("sensor", integ.DOMAIN, "302512189048_price_now", config_entry=entry)
        result = await options_flow(hass, entry).async_step_price()
        picker = next(v for k, v in result["data_schema"].schema.items() if k == "price_entity")
        assert own.entity_id in picker.config["exclude_entities"]
        await hass.async_stop(force=True)

    run(go())


def test_price_form_keeps_a_cleared_sensor_cleared_after_an_error():
    async def go():
        hass = await make_hass()
        hass.states.async_set("sensor.spot", "0.6", {"unit_of_measurement": "PLN/kWh"})
        entry = add_entry(hass, {"price": 1.2, "price_entity": "sensor.spot", "workday_entity": "binary_sensor.workday",
                                 "price_periods": [{"days": ["off"], "start": "00:00", "end": "00:00", "price": 0.5}]})
        result = await options_flow(hass, entry).async_step_price({"price": 1.2})
        assert result["errors"] == {"workday_entity": "workday_in_use"}
        fields = {str(k): k.description for k in result["data_schema"].schema}
        assert not (fields["price_entity"] or {}).get("suggested_value")
        await hass.async_stop(force=True)

    run(go())


def test_options_menu_and_periods_forms():
    async def go():
        hass = await make_hass()
        entry = add_entry(hass, {"price": 1.2})
        result = await options_flow(hass, entry).async_step_init()
        assert result["type"] == "menu"
        assert result["menu_options"] == ["settings", "price", "periods"]

        # no periods yet: straight to a new one
        flow = options_flow(hass, entry)
        result = await flow.async_step_periods()
        assert result["step_id"] == "period_edit"
        result = await flow.async_step_period_edit(
            {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "22:00:00", "end": "06:00:00", "period_price": 0.5}
        )
        assert result["type"] == "menu" and result["step_id"] == "periods"
        assert "Monday–Friday · 22:00–06:00 · 0.5" in result["description_placeholders"]["periods"]
        assert entry.options["price_periods"] == [
            {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "22:00", "end": "06:00", "price": 0.5}
        ]

        # a clash with another price is refused and names the other period
        result = await flow.async_step_period_add()
        result = await flow.async_step_period_edit(
            {"days": ["fri", "sat"], "start": "05:00:00", "end": "07:00:00", "period_price": 0.9}
        )
        assert result["errors"] == {"base": "period_clash"}
        assert result["description_placeholders"]["other"].startswith("Monday–Friday")

        # days off need the Workday sensor
        result = await flow.async_step_period_edit({"days": ["off"], "start": "00:00", "end": "00:00", "period_price": 0.5})
        assert result["errors"] == {"days": "period_no_workday"}

        # the price form: sensors are optional and can be cleared
        result = await flow.async_step_price({"price": 1.3, "workday_entity": "binary_sensor.workday"})
        assert result["type"] == "create_entry"
        assert entry.options["workday_entity"] == "binary_sensor.workday"
        flow = options_flow(hass, entry)
        result = await flow.async_step_price({"price": 1.3})
        assert "workday_entity" not in entry.options
        assert entry.options["price_periods"]  # untouched

        # a price in another currency is refused; a day-off period keeps its Workday sensor
        hass.states.async_set("sensor.spot", "0.25", {"unit_of_measurement": "EUR/kWh"})
        result = await options_flow(hass, entry).async_step_price({"price": 1.3, "price_entity": "sensor.spot"})
        assert result["errors"] == {"price_entity": "price_unit"}
        assert result["description_placeholders"]["unit"] == "EUR/kWh"
        assert "price_entity" not in entry.options
        await options_flow(hass, entry).async_step_price({"price": 1.3, "workday_entity": "binary_sensor.workday"})
        flow = options_flow(hass, entry)
        await flow.async_step_period_add()
        await flow.async_step_period_edit({"days": ["off"], "start": "00:00", "end": "00:00", "period_price": 0.5})
        result = await options_flow(hass, entry).async_step_price({"price": 1.3})
        assert result["errors"] == {"workday_entity": "workday_in_use"}
        entry_periods = entry.options["price_periods"]
        hass.config_entries.async_update_entry(entry, options={**entry.options, "price_periods": entry_periods[:1]})

        # change and delete
        flow = options_flow(hass, entry)
        result = await flow.async_step_period_pick()
        assert result["data_schema"].schema
        result = await flow.async_step_period_pick({"period": "0"})
        assert result["step_id"] == "period_edit"
        result = await flow.async_step_period_edit(
            {"days": ["sat", "sun"], "start": "00:00", "end": "00:00", "period_price": 0.4, "delete": False}
        )
        assert entry.options["price_periods"] == [{"days": ["sat", "sun"], "start": "00:00", "end": "00:00", "price": 0.4}]
        assert "Saturday, Sunday · 00:00–24:00 · 0.4" in result["description_placeholders"]["periods"]
        result = await flow.async_step_period_pick({"period": "0"})
        result = await flow.async_step_period_edit(
            {"days": ["sat"], "start": "00:00", "end": "00:00", "period_price": 0.4, "delete": True}
        )
        assert result["type"] == "create_entry"
        assert entry.options["price_periods"] == []

        # the charger settings form keeps its fields and no longer has prices
        result = await options_flow(hass, entry).async_step_settings()
        keys = {str(k) for k in result["data_schema"].schema}
        assert keys == {"preset", "auto_start", "resume_after_power_loss", "meter_interval"}
        await hass.async_stop(force=True)

    run(go())


def test_current_price_follows_the_minute_without_charger_messages():
    from gnlt_charger.charger import Charger, ChargerSettings

    c = Charger("302512189048", "Europe/Warsaw", None, lambda *_: None, "PL")
    c.adopt(ChargerSettings(tariff=Tariff(price=1.0)))
    seen = []
    c.add_listener(lambda: seen.append(c.price_now()))
    c.refresh_price()
    assert seen == [1.0]
    c.adopt(ChargerSettings(tariff=Tariff(price=0.7)))
    assert seen[-1] == 0.7  # adopt writes the new price at once


def test_current_price_follows_the_price_and_workday_sensors_at_once():
    async def go():
        from gnlt_charger.pricing import watch_inputs

        hass = await make_hass()
        tariff = {"t": tariff_from_options({"price": 1.0, "price_entity": "sensor.spot"})}
        calls = []
        unsub = watch_inputs(hass, lambda: tariff["t"], lambda: calls.append(1))
        hass.states.async_set("sensor.spot", "0.6", {"unit_of_measurement": "PLN/kWh"})
        hass.states.async_set("sensor.other", "5")
        await hass.async_block_till_done()
        assert calls == [1]  # only our sensor
        # options changed: the new Workday sensor is followed, no new subscription needed
        tariff["t"] = tariff_from_options({"price": 1.0, "workday_entity": "binary_sensor.workday"})
        hass.states.async_set("binary_sensor.workday", "off")
        hass.states.async_set("sensor.spot", "0.7", {"unit_of_measurement": "PLN/kWh"})
        await hass.async_block_till_done()
        assert calls == [1, 1]
        unsub()
        hass.states.async_set("binary_sensor.workday", "on")
        await hass.async_block_till_done()
        assert calls == [1, 1]
        await hass.async_stop(force=True)

    run(go())
