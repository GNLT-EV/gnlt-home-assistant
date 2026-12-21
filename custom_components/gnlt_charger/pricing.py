"""The electricity price, as the owner set it in Home Assistant.

* options <-> ``logic.Tariff`` (base price, price periods, optional sensors);
* what Home Assistant knows now: the price sensor and the Workday sensor;
* settings of 0.2.11 and older (one night price) become one price period.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback

from .const import (
    CONF_PRICE,
    CONF_PRICE_ENTITY,
    CONF_PRICE_PERIODS,
    CONF_WORKDAY_ENTITY,
    DOMAIN,
    LEGACY_NIGHT_END,
    LEGACY_NIGHT_END_DEFAULT,
    LEGACY_NIGHT_PRICE,
    LEGACY_NIGHT_START,
    LEGACY_NIGHT_START_DEFAULT,
)
from .logic import PERIOD_DAYS, WEEKDAYS, LiveInputs, PricePeriod, Tariff

_LOGGER = logging.getLogger(__name__)


def minutes(value: Any, default: str) -> int:
    """"23:00" or "23:00:00" -> 1380."""
    text = str(value or default)
    try:
        hh, mm = (int(x) for x in text.split(":")[:2])
    except ValueError:
        hh, mm = (int(x) for x in default.split(":"))
    return (hh % 24) * 60 + mm % 60


def hhmm(value: Any) -> str:
    m = minutes(value, "00:00")
    return f"{m // 60:02d}:{m % 60:02d}"


def period_from_option(item: Mapping[str, Any]) -> PricePeriod:
    days = tuple(d for d in PERIOD_DAYS if d in item["days"])  # the order of the week
    if not days:
        raise ValueError("no days")
    return PricePeriod(days, minutes(item["start"], "00:00"), minutes(item["end"], "00:00"), float(item["price"]))


def tariff_from_options(opts: Mapping[str, Any]) -> Tariff:
    periods = []
    for item in opts.get(CONF_PRICE_PERIODS) or []:
        try:
            periods.append(period_from_option(item))
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("price period %s skipped: not readable", item)
    return Tariff(
        price=float(opts.get(CONF_PRICE) or 0.0),
        periods=tuple(periods),
        price_entity=opts.get(CONF_PRICE_ENTITY) or None,
        workday_entity=opts.get(CONF_WORKDAY_ENTITY) or None,
    )


def migrate_options(opts: Mapping[str, Any]) -> dict[str, Any]:
    """0.2.11 and older: "night price" in one window, every day -> one period
    on every day. The window means the same in both: the hours of each
    calendar day (``end < start`` - evening and morning; ``start == end`` -
    the whole day), so every Wh is priced exactly as before.

    The old keys stay: nothing reads them any more, and a downgrade to 0.2.11
    keeps its night price."""
    out = dict(opts)
    night = out.get(LEGACY_NIGHT_PRICE)
    if night in (None, "") or CONF_PRICE_PERIODS in out:
        return out
    out[CONF_PRICE_PERIODS] = [
        {
            "days": list(WEEKDAYS),
            "start": hhmm(out.get(LEGACY_NIGHT_START) or LEGACY_NIGHT_START_DEFAULT),
            "end": hhmm(out.get(LEGACY_NIGHT_END) or LEGACY_NIGHT_END_DEFAULT),
            "price": float(night),
        }
    ]
    return out


# A price from a sensor - the rule of Home Assistant's Energy dashboard
# (a price per Wh, kWh or MWh), plus one check Energy does not make: the
# money is the currency of Home Assistant, by its code or its sign.
# "PLN/kWh", "zł/kWh", "EUR/MWh", "€/kWh", no unit (an input_number: per kWh).
# Anything else - cents, another currency, money, °C - is refused in the
# options form with the unit shown, and never read as a price.
CURRENCY_SIGNS: dict[str, tuple[str, ...]] = {
    "EUR": ("€",), "GBP": ("£",), "USD": ("$",), "CAD": ("$",), "AUD": ("$",), "NZD": ("$",),
    "PLN": ("zł",), "SEK": ("kr",), "NOK": ("kr",), "DKK": ("kr",), "CZK": ("kč",), "HUF": ("ft",),
    "RON": ("lei",), "BGN": ("лв",), "CHF": ("fr.",), "JPY": ("¥",), "UAH": ("₴",),
}
_PER_ENERGY = {"wh": 1000.0, "kwh": 1.0, "mwh": 0.001}


def price_factor(unit: str | None, currency: str | None) -> float | None:
    """What turns a sensor's value into the price of 1 kWh in ``currency``;
    None when the unit is not that."""
    text = "".join(str(unit or "").split()).lower()
    if not text:
        return 1.0
    money, _, energy = text.partition("/")
    code = (currency or "").lower()
    if not code or money not in (code, *CURRENCY_SIGNS.get(code.upper(), ())):
        return None
    return _PER_ENERGY.get(energy)


def sensor_price(hass: HomeAssistant, entity_id: str) -> float | None:
    """Price of 1 kWh from a sensor (spot prices, a supplier, a template, an
    input_number); None without a finite number or with a unit that is not a
    price of energy in the currency of Home Assistant. Negative prices are real."""
    state = hass.states.get(entity_id)
    if state is None:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    factor = price_factor(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), hass.config.currency)
    if factor is None or not math.isfinite(value):
        return None
    return value * factor


def live_inputs(hass: HomeAssistant, tariff: Tariff) -> LiveInputs | None:
    """The sensors, read at the moment of every priced portion of energy.

    * Price sensor unavailable for a while: its last good value, kept across
      changes of the options; none yet, or a number in a wrong unit - the base
      price and the periods. Logged once each time.
    * Workday sensor "off" - a day off; anything else - a working day.
    """
    if not tariff.price_entity and not tariff.workday_entity:
        return None
    memory: dict[str, Any] = hass.data.setdefault(f"{DOMAIN}_live_prices", {})

    def inputs(_local: datetime) -> tuple[float | None, bool]:
        price = None
        if tariff.price_entity:
            value = sensor_price(hass, tariff.price_entity)
            state = hass.states.get(tariff.price_entity)
            if value is not None:
                memory[tariff.price_entity] = value
                memory.pop(f"warned:{tariff.price_entity}", None)
            elif state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                memory.pop(tariff.price_entity, None)  # a value in a wrong unit: not that price any more
            if value is None and not memory.get(f"warned:{tariff.price_entity}"):
                memory[f"warned:{tariff.price_entity}"] = True
                _LOGGER.warning(
                    "%s gives no price per kWh in %s now: %s",
                    tariff.price_entity,
                    hass.config.currency,
                    "its last price is used" if tariff.price_entity in memory else "own prices are used",
                )
            price = memory.get(tariff.price_entity)
        state = hass.states.get(tariff.workday_entity) if tariff.workday_entity else None
        return price, state is not None and state.state == STATE_OFF

    return inputs


def watch_inputs(hass: HomeAssistant, tariff_now: Callable[[], Tariff], changed: Callable[[], None]) -> CALLBACK_TYPE:
    """Call ``changed`` when the price or Workday sensor of the current tariff
    changes (Workday writes the new day at 00:00): "Current price" follows at
    once. Price periods begin and end on the minute tick."""

    @callback
    def _ours(data: Any) -> bool:
        tariff = tariff_now()
        return data["entity_id"] in (tariff.price_entity, tariff.workday_entity)

    @callback
    def _changed(_event: Event) -> None:
        changed()

    return hass.bus.async_listen(EVENT_STATE_CHANGED, _changed, event_filter=_ours)


def bind(hass: HomeAssistant, tariff: Tariff) -> Tariff:
    tariff.live = live_inputs(hass, tariff)
    return tariff
