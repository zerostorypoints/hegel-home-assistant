"""State coordinator: a periodic full refresh plus push events from the amp."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import UTC, datetime
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import (
    PATH_PLAY_TIME,
    PATH_PLAYER_DATA,
    PATH_POWER,
    HegelClient,
    HegelConnectionError,
    HegelDeviceInfo,
    HegelError,
    HegelQueueExpiredError,
    HegelState,
)
from .const import (
    CONF_SOURCES,
    DOMAIN,
    EVENT_POLL_TIMEOUT,
    FAVORITES_INTERVAL,
    RECONNECT_INTERVAL,
    SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# After a track change the amp keeps answering with the previous track's play time for a while
# (seen on an H400 with Spotify: 128 s into a new track, right after the change). Until it
# answers with something else, the new track's position counts from the change.
TRACK_RECHECK = 3  # seconds after a change, read the play time again
STALE_TOLERANCE_MS = 2000  # a read this close to the old counter still is the old counter


def _track(player: dict | None) -> tuple | None:
    """What identifies the playing track: title, artist and album."""
    track = (player or {}).get("trackRoles") or {}
    if not track.get("title"):
        return None
    meta = (track.get("mediaData") or {}).get("metaData") or {}
    return (track.get("title"), meta.get("artist"), meta.get("album"))


type HegelConfigEntry = ConfigEntry[HegelCoordinator]


class HegelCoordinator(DataUpdateCoordinator[HegelState]):
    """Holds the amp state.

    An amp that does not answer is not an error here: it is reported as a state with
    reachable=False, so entities stay available and show the amp as off.
    """

    config_entry: HegelConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HegelConfigEntry,
        client: HegelClient,
        device: HegelDeviceInfo,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {device.name}",
            update_interval=SCAN_INTERVAL,
            always_update=False,
        )
        self.client = client
        self.device = device
        # Inputs as the amp names them, cached in the entry so they are known while it is off.
        self.sources: dict[int, str] = {
            int(index): name for index, name in entry.data.get(CONF_SOURCES, {}).items()
        }
        self._sources_fresh = False
        # airable radio favourites, {station name: path}, read while the amp is on.
        self.radio_favorites: dict[str, str] = {}
        self._favorites_read_at: float | None = None
        self._was_reachable = True
        # (play time in ms, when it was read, when the track changed) of the previous track's
        # counter, while the amp may still answer with it.
        self._stale_play_time: tuple[int, datetime, datetime] | None = None

    def _play_time_from_change(self, state: HegelState) -> None:
        """Replace a read that continues the previous track's counter with the time since
        the change; forget that counter once the amp answers with another value."""
        if self._stale_play_time is None:
            return
        if state.play_time_ms is None:
            return
        read_at = state.play_time_at or datetime.now(UTC)
        stale_ms, stale_at, changed_at = self._stale_play_time
        continued = stale_ms + (read_at - stale_at).total_seconds() * 1000
        if abs(state.play_time_ms - continued) > STALE_TOLERANCE_MS:
            self._stale_play_time = None
            return
        state.play_time_ms = round((read_at - changed_at).total_seconds() * 1000)
        state.play_time_at = read_at

    async def _async_recheck_play_time(self, _now: datetime | None = None) -> None:
        if not self.data or not self.data.is_on:
            return
        state = replace(self.data)
        try:
            state.apply(PATH_PLAY_TIME, await self.client.get(PATH_PLAY_TIME))
        except HegelError:
            return
        self._play_time_from_change(state)
        self.async_set_updated_data(state)

    async def _async_update_data(self) -> HegelState:
        try:
            state = await self.client.get_state()
            if not self._sources_fresh and state.is_on:
                self._async_set_sources(await self.client.get_sources())
            if state.is_on:
                await self.async_read_favorites()
        except HegelConnectionError as err:
            if self._was_reachable:
                _LOGGER.info("%s is not responding, reporting it as off: %s", self.device.name, err)
            self._was_reachable = False
            return HegelState(reachable=False)
        except HegelError as err:
            _LOGGER.warning("Unexpected answer from %s: %s", self.device.name, err)
            return self.data or HegelState(reachable=False)
        if not self._was_reachable:
            _LOGGER.info("%s is responding again", self.device.name)
        self._was_reachable = True
        self._play_time_from_change(state)
        return state

    @callback
    def _async_set_sources(self, sources: dict[int, str]) -> None:
        if not sources:
            return
        self._sources_fresh = True
        self.sources = sources
        cached = {str(index): name for index, name in sources.items()}
        if self.config_entry.data.get(CONF_SOURCES) != cached:
            self.hass.config_entries.async_update_entry(
                self.config_entry, data={**self.config_entry.data, CONF_SOURCES: cached}
            )

    async def async_read_favorites(self, force: bool = False) -> None:
        """Read the radio favourites, at most every FAVORITES_INTERVAL unless forced."""
        now = time.monotonic()
        if (
            not force
            and self._favorites_read_at is not None
            and now - self._favorites_read_at < FAVORITES_INTERVAL.total_seconds()
        ):
            return
        try:
            self.radio_favorites = await self.client.get_radio_favorites()
        except HegelConnectionError:
            raise
        except HegelError as err:
            # The list comes from airable's servers through the amp, which may not be ready
            # right after power on. Keep the last list and try again with the next refresh.
            _LOGGER.debug("Could not read the radio favourites of %s: %s", self.device.name, err)
            return
        self._favorites_read_at = now

    async def async_run_event_loop(self) -> None:
        """Long-poll the amp's event queue for as long as the entry is loaded."""
        queue_id: str | None = None
        while True:
            try:
                if queue_id is None:
                    queue_id = await self.client.create_queue()
                    # Catch anything that changed while there was no queue.
                    await self.async_refresh()
                events = await self.client.poll_queue(queue_id, EVENT_POLL_TIMEOUT)
            except HegelQueueExpiredError:
                queue_id = None
                continue
            except HegelError as err:
                _LOGGER.debug("Event queue for %s failed: %s", self.device.name, err)
                queue_id = None
                if isinstance(err, HegelConnectionError) and self.data and self.data.reachable:
                    await self.async_refresh()
                await asyncio.sleep(RECONNECT_INTERVAL)
                continue
            if events:
                await self._async_handle_events(events)

    async def _async_handle_events(self, events: list[dict]) -> None:
        previous_track = _track(self.data.player) if self.data else None
        state = replace(self.data) if self.data else HegelState(reachable=True)
        state.reachable = True
        changed_paths: set[str] = set()
        for event in events:
            path = event.get("path")
            if event.get("itemType") != "update" or not path:
                continue
            if state.apply(path, event.get("itemValue")):
                changed_paths.add(path)
        if not changed_paths:
            return
        if PATH_PLAYER_DATA in changed_paths and state.is_on:
            try:
                state.apply(PATH_PLAY_TIME, await self.client.get(PATH_PLAY_TIME))
            except HegelError:
                state.play_time_ms = None
            track = _track(state.player)
            if track is not None and previous_track is not None and track != previous_track:
                now = datetime.now(UTC)
                self._stale_play_time = (
                    (state.play_time_ms, state.play_time_at or now, now)
                    if state.play_time_ms is not None
                    else None
                )
                state.play_time_ms, state.play_time_at = 0, now
                async_call_later(self.hass, TRACK_RECHECK, self._async_recheck_play_time)
        if PATH_POWER in changed_paths and state.is_on:
            with contextlib.suppress(HegelError):
                if not self._sources_fresh:
                    self._async_set_sources(await self.client.get_sources())
                await self.async_read_favorites(force=True)
        self._was_reachable = True
        self.async_set_updated_data(state)
