"""Timer list entity: the panel's voice timers, kept by Home Assistant and shown on its edge light."""

from __future__ import annotations

import logging
import math
from typing import Any

from homeassistant.components.timer_list import (
    InMemoryTimerListEntity,
    TimerListEvent,
    TimerListEventType,
    TimerStatus,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import SlateConfigEntry
from .client import SlateError
from .const import TIMER_LIST_KEY
from .device import SlateDevice
from .entity import SlateEntity

_LOGGER = logging.getLogger(__name__)

# The panel has one event for every change to a running timer.
_EVENTS = {
    TimerListEventType.CREATED: "started",
    TimerListEventType.PAUSED: "updated",
    TimerListEventType.UNPAUSED: "updated",
    TimerListEventType.TIME_CHANGED: "updated",
    TimerListEventType.CANCELLED: "cancelled",
    TimerListEventType.FINISHED: "finished",
}


async def async_setup_entry(
    hass: HomeAssistant, entry: SlateConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the panel's timer list entity."""
    async_add_entities([SlateTimerList(entry.runtime_data)])


class SlateTimerList(SlateEntity, InMemoryTimerListEntity):
    """The timers set on the panel, by voice or from Home Assistant.

    Assist puts a timer set at the panel in this list, since it's on the panel's
    device. Each change is sent to the panel, which shows the countdown and rings.
    Timers are lost when Home Assistant restarts or the entry reloads.
    """

    _attr_translation_key = "timers"

    def __init__(self, device: SlateDevice) -> None:
        """Create the panel's empty timer list."""
        InMemoryTimerListEntity.__init__(self)
        SlateEntity.__init__(self, device, TIMER_LIST_KEY)

    @property
    def available(self) -> bool:
        """Always available: Home Assistant keeps the timers, so they run on while the panel is away."""
        return True

    async def async_added_to_hass(self) -> None:
        """Send every change to the panel, until removed."""
        await super().async_added_to_hass()
        self.async_on_remove(self.async_subscribe_updates(self._async_send_event))

    @callback
    def _async_send_event(self, event: TimerListEvent) -> None:
        """Send a timer's change to the panel; it misses those made while it's away."""
        timer = event.item
        if event.event_type is TimerListEventType.REMOVED:
            if timer.status not in (TimerStatus.ACTIVE, TimerStatus.PAUSED):
                return  # already finished or cancelled on the panel
            name, seconds_left, active = "cancelled", 0, False
        else:
            name = _EVENTS[event.event_type]
            seconds_left = math.ceil(timer.remaining_at(dt_util.utcnow()).total_seconds())
            active = timer.status is TimerStatus.ACTIVE
        self._send(
            {
                "type": "timer",
                "event": name,
                "timer_id": timer.timer_id,
                "name": timer.name,
                "total_seconds": math.ceil(timer.total_duration.total_seconds()),
                "seconds_left": seconds_left,
                "is_active": active,
            }
        )

    @callback
    def _send(self, msg: dict[str, Any]) -> None:
        async def _go() -> None:
            try:
                await self.device.async_send(msg)
            except SlateError as err:
                _LOGGER.debug("Dropped timer event: %s", err)

        self.device.entry.async_create_background_task(self.hass, _go(), f"{self.entity_id} send")
