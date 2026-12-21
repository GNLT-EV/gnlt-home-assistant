"""The electricity price, as the owner set it in Home Assistant.

* options <-> ``logic.Tariff`` (base price, price periods, optional sensors);
* what Home Assistant knows now: the price sensor and the Workday sensor;
* settings of 0.2.11 and older (one night price) become one price period.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant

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


# Units of a price in hundredths of a currency (cents, groszy, öre...): read
# as they are they would be 100 times too high. The options form refuses them;
# a sensor switched to them later is still read in main units.
# A bare "p" is left out: it is also the Botswana pula, a main unit.
MINOR_UNITS = (
    "c", "ct", "cts", "cent", "cents", "¢", "c€", "eurcent", "eurocent", "gr", "öre", "øre", "snt", "rp",
    "pence", "bani", "kop", "kopecks", "коп", "haléř", "fillér",
)
# Energy after the slash: "PLN/kWh", "EUR/MWh", "PLN/MWh (brutto)".
_PER_ENERGY = re.compile(r"/([km]?)wh\b")
_PER = {"": 1000.0, "k": 1.0, "m": 0.001}


def _unit(unit: str | None) -> str:
    return str(unit or "").replace(" ", "").lower()


def minor_unit(unit: str | None) -> bool:
    return _unit(unit).split("/")[0].rstrip(".") in MINOR_UNITS


def price_factor(unit: str | None) -> float | None:
    """What turns a sensor's value into a price of 1 kWh in main currency
    units; None when the unit is not a price of energy (money, °C, kWh...).
    No unit at all (an input_number) is taken as per kWh."""
    text = _unit(unit)
    if not text:
        return 1.0
    found = _PER_ENERGY.search(text)
    if found is None:
        return None
    return _PER[found.group(1)] / (100 if minor_unit(text) else 1)


def sensor_price(hass: HomeAssistant, entity_id: str) -> float | None:
    """Price of 1 kWh from any sensor (spot-price integrations, a template, an
    input_number). A price per MWh is turned into per kWh; anything not a
    finite number (unknown, unavailable) and a unit that is not a price of
    energy are None. Negative prices are real."""
    state = hass.states.get(entity_id)
    if state is None:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    factor = price_factor(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))
    return None if factor is None else value * factor


def live_inputs(hass: HomeAssistant, tariff: Tariff) -> LiveInputs | None:
    """The sensors read at the moment of every priced portion of energy.

    * Price sensor without a value (unknown after a restart, a broken
      integration): its last good value, kept across changes of the options;
      none yet - the base price and the periods.
    * Workday sensor: it tells about TODAY only, so every day it was seen is
      remembered - a late final reading of the charge is priced by its own day
      (not across a restart of Home Assistant: then a weekday).
    """
    if not tariff.price_entity and not tariff.workday_entity:
        return None
    memory: dict[str, Any] = hass.data.setdefault(f"{DOMAIN}_live_prices", {})
    days_off: dict[date, bool] = memory.setdefault(f"days_off:{tariff.workday_entity}", {})

    def inputs(local: datetime) -> tuple[float | None, bool]:
        price = None
        if tariff.price_entity:
            value = sensor_price(hass, tariff.price_entity)
            if value is not None:
                memory[tariff.price_entity] = value
            price = memory.get(tariff.price_entity)
        day_off = False
        if tariff.workday_entity:
            state = hass.states.get(tariff.workday_entity)
            today = datetime.now(local.tzinfo).date()
            if state is not None and state.state in (STATE_ON, STATE_OFF):
                days_off[today] = state.state == STATE_OFF
                for old in [d for d in days_off if d < today - timedelta(days=7)]:
                    del days_off[old]
            day_off = days_off.get(local.date(), False)
        return price, day_off

    return inputs


def bind(hass: HomeAssistant, tariff: Tariff) -> Tariff:
    tariff.live = live_inputs(hass, tariff)
    return tariff
