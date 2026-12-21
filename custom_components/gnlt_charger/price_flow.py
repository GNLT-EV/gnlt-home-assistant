"""Options: electricity price and price periods.

One mixin for the options flows of every connection: the charger's own
settings stay in the flow's own step, the price lives here.

Every form saves at once: closing the dialog never loses a period already
entered (a list kept until a final "Save" would be lost with the window).
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TimeSelector,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations

from .const import (
    CONF_PRICE,
    CONF_PRICE_ENTITY,
    CONF_PRICE_PERIODS,
    CONF_WORKDAY_ENTITY,
    DOMAIN,
)
from .logic import DAY_OFF, PERIOD_DAYS, WEEKDAYS, periods_clash
from .pricing import hhmm, minor_unit, period_from_option, price_factor

# No upper limit: a kWh costs under 1 in EUR or PLN, tens to thousands in HUF, JPY, KRW, IDR.
PRICE_BOX = NumberSelector(NumberSelectorConfig(min=0, step="any", mode=NumberSelectorMode.BOX))
DAYS = "days"
START = "start"
END = "end"
PERIOD_PRICE = "period_price"
DELETE = "delete"
PERIOD = "period"


def _num(value: float) -> str:
    return f"{value:g}"


class PriceOptionsMixin(OptionsFlow):
    """Steps ``price``, ``periods``, ``period_add``, ``period_pick``, ``period_edit``."""

    _period_index: int | None = None

    # --- helpers ---------------------------------------------------------------

    def _opts(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    def _periods(self) -> list[dict[str, Any]]:
        return list(self._opts().get(CONF_PRICE_PERIODS) or [])

    def _save(self, changes: dict[str, Any], drop: tuple[str, ...] = ()) -> None:
        options = {**self.config_entry.options, **changes}
        for key in drop:
            options.pop(key, None)
        self.hass.config_entries.async_update_entry(self.config_entry, options=options)

    async def _day_names(self) -> dict[str, str]:
        texts = await async_get_translations(self.hass, self.hass.config.language, "selector", [DOMAIN])
        prefix = f"component.{DOMAIN}.selector.price_days.options."
        return {d: texts.get(prefix + d, d) for d in PERIOD_DAYS}

    async def _label(self, item: dict[str, Any]) -> str:
        """"Mon–Fri, Days off · 22:00–06:00 · 0.5"."""
        names = await self._day_names()
        days = [d for d in PERIOD_DAYS if d in item.get(DAYS, ())]
        parts: list[str] = []
        run: list[str] = []
        for d in (*WEEKDAYS, ""):  # "" closes the last run of days
            if d in days:
                run.append(d)
                continue
            if len(run) >= 3:
                parts.append(f"{names[run[0]]}–{names[run[-1]]}")
            else:
                parts.extend(names[r] for r in run)
            run = []
        if DAY_OFF in days:
            parts.append(names[DAY_OFF])
        start, end = hhmm(item.get(START)), hhmm(item.get(END))
        hours = "00:00–24:00" if start == end else f"{start}–{end}"
        return f"{', '.join(parts)} · {hours} · {_num(float(item.get('price', 0)))}"

    # --- electricity price -------------------------------------------------------

    async def async_step_price(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"currency": self.hass.config.currency, "unit": ""}
        # Our own sensors are not a source: "Current price" would freeze the price.
        own = sorted(e.entity_id for e in er.async_get(self.hass).entities.values() if e.platform == DOMAIN)
        if user_input is not None:
            drop = tuple(k for k in (CONF_PRICE_ENTITY, CONF_WORKDAY_ENTITY) if not user_input.get(k))
            sensor = self.hass.states.get(user_input.get(CONF_PRICE_ENTITY) or "")
            unit = sensor.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if sensor else None
            if user_input.get(CONF_PRICE_ENTITY) in own:
                errors[CONF_PRICE_ENTITY] = "price_own_sensor"
            elif sensor and price_factor(unit) is None:
                errors[CONF_PRICE_ENTITY] = "price_not_per_energy"
                placeholders["unit"] = str(unit)
            elif minor_unit(unit):
                errors[CONF_PRICE_ENTITY] = "price_minor_unit"
                placeholders["unit"] = str(unit)
            if CONF_WORKDAY_ENTITY in drop and any(DAY_OFF in p.get(DAYS, ()) for p in self._periods()):
                errors[CONF_WORKDAY_ENTITY] = "workday_in_use"
            if not errors:
                self._save({k: v for k, v in user_input.items() if k not in drop}, drop)
                return self.async_create_entry(data=self.config_entry.options)
        current = {**self._opts(), **(user_input or {})}
        return self.async_show_form(
            step_id="price",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PRICE, default=float(current.get(CONF_PRICE) or 0)): PRICE_BOX,
                    vol.Optional(
                        CONF_PRICE_ENTITY, description={"suggested_value": current.get(CONF_PRICE_ENTITY)}
                    ): EntitySelector(
                        EntitySelectorConfig(domain=["sensor", "input_number", "number"], exclude_entities=own)
                    ),
                    vol.Optional(
                        CONF_WORKDAY_ENTITY, description={"suggested_value": current.get(CONF_WORKDAY_ENTITY)}
                    ): EntitySelector(EntitySelectorConfig(domain="binary_sensor", integration="workday")),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    # --- price periods -----------------------------------------------------------

    async def async_step_periods(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        periods = self._periods()
        if not periods:
            return await self.async_step_period_add()
        lines = [f"- {await self._label(p)}" for p in periods]
        return self.async_show_menu(
            step_id="periods",
            menu_options=["period_add", "period_pick", "periods_done"],
            description_placeholders={"periods": "\n".join(lines), "currency": self.hass.config.currency},
        )

    async def async_step_periods_done(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_create_entry(data=self.config_entry.options)

    async def async_step_period_add(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._period_index = None
        return await self.async_step_period_edit()

    async def async_step_period_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        periods = self._periods()
        if user_input is not None:
            self._period_index = int(user_input[PERIOD])
            return await self.async_step_period_edit()
        options = [SelectOptionDict(value=str(i), label=await self._label(p)) for i, p in enumerate(periods)]
        return self.async_show_form(
            step_id="period_pick",
            data_schema=vol.Schema(
                {
                    vol.Required(PERIOD): SelectSelector(
                        SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
                    )
                }
            ),
        )

    async def async_step_period_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        periods = self._periods()
        index = self._period_index
        editing = index is not None and 0 <= index < len(periods)
        errors: dict[str, str] = {}
        placeholders = {"currency": self.hass.config.currency, "other": ""}
        if user_input is not None:
            if editing and user_input.get(DELETE):
                del periods[index]
                self._save({CONF_PRICE_PERIODS: periods})
                return await self._after_period()
            item = {
                DAYS: [d for d in PERIOD_DAYS if d in user_input.get(DAYS, [])],
                START: hhmm(user_input[START]),
                END: hhmm(user_input[END]),
                "price": float(user_input[PERIOD_PRICE]),
            }
            others = [p for i, p in enumerate(periods) if not (editing and i == index)]
            if not item[DAYS]:
                errors[DAYS] = "period_no_days"
            elif DAY_OFF in item[DAYS] and not self._opts().get(CONF_WORKDAY_ENTITY):
                errors[DAYS] = "period_no_workday"
            else:
                new = period_from_option(item)
                clash = next((p for p in others if periods_clash(new, period_from_option(p))), None)
                if clash is not None:
                    errors["base"] = "period_clash"
                    placeholders["other"] = await self._label(clash)
            if not errors:
                if editing:
                    periods[index] = item
                else:
                    periods.append(item)
                self._save({CONF_PRICE_PERIODS: periods})
                return await self._after_period()
            current = item
        elif editing:
            current = periods[index]
        else:
            current = {DAYS: list(WEEKDAYS[:5]), START: "22:00", END: "06:00", "price": 0.0}
        fields: dict[Any, Any] = {
            vol.Required(DAYS, default=list(current[DAYS])): SelectSelector(
                SelectSelectorConfig(
                    options=list(PERIOD_DAYS),
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                    translation_key="price_days",
                )
            ),
            vol.Required(START, default=hhmm(current[START])): TimeSelector(),
            vol.Required(END, default=hhmm(current[END])): TimeSelector(),
            vol.Required(PERIOD_PRICE, default=float(current["price"])): PRICE_BOX,
        }
        if editing:
            fields[vol.Required(DELETE, default=False)] = BooleanSelector()
        return self.async_show_form(
            step_id="period_edit",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _after_period(self) -> ConfigFlowResult:
        self._period_index = None
        if not self._periods():
            return self.async_create_entry(data=self.config_entry.options)
        return await self.async_step_periods()

