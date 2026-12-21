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


# A price from a sensor is taken only when its unit is surely a price of
# energy in the currency of Home Assistant: "PLN/kWh", "zł/MWh", "gr/kWh",
# "EUR/kWh incl. VAT", no unit at all (an input_number: per kWh). Anything
# else - money, °C, kWh, another currency, a spelling not known here - is
# never read as a price: the options form refuses it with its unit shown.
# Names are written lower-case, without spaces and a final dot.
_CENTS = ("c", "ct", "cts", "cent", "cents", "¢")
CURRENCY_NAMES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # code: (names of the currency, names of its hundredth)
    "EUR": (("€", "euro"), _CENTS + ("€ct", "eurct", "€c", "c€", "eurocent", "eurocents", "eurcent", "snt")),
    "PLN": (("zł", "zl"), ("gr", "grosz", "groszy", "grosze")),
    "GBP": (("£",), ("p", "pence", "penny")),
    "SEK": (("kr",), ("öre", "ore")),
    "NOK": (("kr",), ("øre", "ore")),  # not "öre": that is the Swedish one
    "DKK": (("kr",), ("øre", "ore")),
    "ISK": (("kr",), ()),
    "CZK": (("kč", "kc"), ("hal", "haléř", "haléřů", "haler")),
    "HUF": (("ft",), ("fillér",)),
    "RON": (("lei", "leu"), ("bani", "ban")),
    "BGN": (("лв", "lv"), ("ст", "стотинки", "st")),
    "CHF": (("fr", "sfr"), ("rp", "rappen") + _CENTS),
    "USD": (("$",), _CENTS),
    "CAD": (("$",), _CENTS),
    "AUD": (("$",), _CENTS),
    "NZD": (("$",), _CENTS),
    "BWP": (("p",), ("t", "thebe")),
    "UAH": (("₴", "грн"), ("коп",)),
    "RUB": (("₽", "руб", "р"), ("коп",)),
    "BYN": (("руб", "br"), ("коп",)),
}
# After the slash: the energy, then nothing, a note in brackets or words of
# tax only - "/kWh", "/MWh (spot)", "/kWh incl. VAT", "/кВт·ч". Anything else
# ("/kWh/h", "/kWh per day") is not surely a price of energy.
_ENERGY = re.compile(r"(kwh|mwh|wh|квт[·⋅]?ч|мвт[·⋅]?ч|вт[·⋅]?ч)(.*)")
_PER = {"kwh": 1.0, "mwh": 0.001, "wh": 1000.0, "квт": 1.0, "мвт": 0.001, "вт": 1000.0}
_TAX_WORDS = frozenset(
    "netto brutto net gross incl excl inkl exkl vat moms mwst btw tva iva dph áfa afa ust gst tax"
    " z bez ндс пдв с без".split()
)
_NOTE = re.compile(r"\([^()/]*\)")
_SEPARATORS = re.compile(r"[\s.,+\-]+")


def _per_energy(energy: str) -> float | None:
    found = _ENERGY.fullmatch(energy)
    if found is None:
        return None
    name, rest = found.groups()
    rest = rest.strip()
    if rest and not _NOTE.fullmatch(rest):
        words = [w for w in _SEPARATORS.split(rest) if w]
        if not words or any(w not in _TAX_WORDS for w in words):
            return None
    return _PER[re.sub(r"[·⋅]?ч$", "", name)]


def price_factor(unit: str | None, currency: str | None) -> float | None:
    """What turns a sensor's value into the price of 1 kWh in ``currency``;
    None when the unit is not surely that."""
    raw = " ".join(str(unit or "").split())  # any spaces, tabs, no-break spaces
    if not raw:
        return 1.0
    money, slash, energy = raw.partition("/")
    if not slash or not currency:
        return None
    per = _per_energy(energy.strip().lower())
    if per is None:
        return None
    money = money.replace(" ", "").rstrip(".")
    code = currency.upper()
    # Finance spelling of a hundredth: the code with its last letter small ("GBp"), or GBX.
    if len(money) == len(code) == 3 and money[:2] == code[:2] and money[2] == code[2].lower() != code[2]:
        return per / 100
    if (code, money) == ("GBP", "GBX"):
        return per / 100
    money = money.lower()
    names, hundredths = CURRENCY_NAMES.get(code, ((), ()))
    if money in (code.lower(), *names):
        return per
    if money in hundredths:
        return per / 100
    return None


def _sensor(hass: HomeAssistant, entity_id: str) -> tuple[bool, float | None]:
    """(the sensor shows a number, the price of 1 kWh it gives or None)."""
    state = hass.states.get(entity_id)
    if state is None:
        return False, None
    try:
        value = float(state.state)
    except ValueError:
        return False, None
    if not math.isfinite(value):
        return False, None
    factor = price_factor(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), hass.config.currency)
    return True, None if factor is None else value * factor


def sensor_price(hass: HomeAssistant, entity_id: str) -> float | None:
    """Price of 1 kWh from a sensor (spot prices, a supplier, a template, an
    input_number); None without a number or with a unit not surely a price
    of energy in the currency of Home Assistant. Negative prices are real."""
    return _sensor(hass, entity_id)[1]


def live_inputs(hass: HomeAssistant, tariff: Tariff) -> LiveInputs | None:
    """The sensors read at the moment of every priced portion of energy.

    * Price sensor without a value (unknown after a restart, a broken
      integration): its last good value, kept across changes of the options;
      none yet, or a number in a wrong unit - the base price and the periods.
    * Workday sensor: it tells about the day it was last written (today,
      once Workday has updated at midnight), so every day it was seen is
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
            number, value = _sensor(hass, tariff.price_entity)
            if value is not None:
                memory[tariff.price_entity] = value
            elif number:  # a number in a wrong unit: not that price any more
                memory.pop(tariff.price_entity, None)
            price = memory.get(tariff.price_entity)
        day_off = False
        if tariff.workday_entity:
            state = hass.states.get(tariff.workday_entity)
            today = datetime.now(local.tzinfo).date()
            if state is not None and state.state in (STATE_ON, STATE_OFF):
                # The state tells about the day it was last written (Workday writes
                # at 00:00): just before that write it is still yesterday's.
                seen = getattr(state, "last_reported", None) or state.last_updated
                days_off[min(today, seen.astimezone(local.tzinfo).date())] = state.state == STATE_OFF
                for old in [d for d in days_off if d < today - timedelta(days=7)]:
                    del days_off[old]
            day_off = days_off.get(local.date(), False)
        return price, day_off

    return inputs


def bind(hass: HomeAssistant, tariff: Tariff) -> Tariff:
    tariff.live = live_inputs(hass, tariff)
    return tariff
