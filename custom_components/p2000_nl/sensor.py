"""P2000 sensor entity."""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity

from .api import P2000Api, is_announcement
from .coordinator import P2000DataUpdateCoordinator
from .const import (
    CONF_CAPCODES,
    CONF_DIENSTEN,
    CONF_GEMEENTEN,
    CONF_GRIP,
    CONF_LIFE,
    CONF_MELDING,
    CONF_NAME,
    CONF_PRIO1,
    CONF_REGIOS,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

DIENST_ICON = {
    "1": "mdi:police-badge",
    "2": "mdi:fire-truck",
    "3": "mdi:ambulance",
    "4": "mdi:ship",
    "5": "mdi:helicopter",
    "7": "mdi:radio-tower",
}

DEFAULT_ICON = "mdi:alert"

# Home Assistant rejects states longer than this.
MAX_STATE_LENGTH = 255


def truncate_state(text: Any) -> str | None:
    """Shorten a message so it fits in a sensor state."""
    if text is None:
        return None
    value = str(text)
    if len(value) <= MAX_STATE_LENGTH:
        return value
    return value[: MAX_STATE_LENGTH - 1] + "\u2026"


def detect_service_from_text(text: str | None) -> str | None:
    """Detect a dienst ID from free-form alert text."""
    if not text:
        return None
    t = text.lower()
    if "ambulance" in t or "ambu" in t:
        return "3"
    if "brw" in t or "brand" in t or "brandweer" in t:
        return "2"
    if "politie" in t or "prio 2 politie" in t:
        return "1"
    if "lifeliner" in t or "heli" in t or "traumahelikopter" in t or "mmt" in t:
        return "5"
    if "knrm" in t or "redding" in t:
        return "4"
    return None


async def async_setup_entry(
    hass: Any, entry: Any, async_add_entities: Any
) -> None:
    # Options flow changes are stored separately on entry.options and must
    # be merged with entry.data here so saved changes actually take effect.
    conf = {**entry.data, **entry.options}
    name = str(conf.get(CONF_NAME, ""))

    api_filter = {}
    for f in (CONF_GEMEENTEN, CONF_CAPCODES, CONF_DIENSTEN, CONF_REGIOS):
        if conf.get(f):
            api_filter[f] = conf[f]

    if conf.get(CONF_PRIO1):
        api_filter[CONF_PRIO1] = "1"
    if conf.get(CONF_LIFE):
        api_filter[CONF_LIFE] = "1"

    # CONF_MELDING is stored as a list of keywords; pass the full list so
    # api.py can apply AND-logic filtering (all keywords must match).
    if conf.get(CONF_MELDING):
        v = conf[CONF_MELDING]
        api_filter[CONF_MELDING] = v if isinstance(v, list) else [v]

    # GRIP is a local-only filter (see api.py); only include if set.
    if conf.get(CONF_GRIP):
        api_filter[CONF_GRIP] = conf[CONF_GRIP]

    scan_interval_seconds = conf.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    scan_interval = timedelta(seconds=scan_interval_seconds)

    api = P2000Api()
    coordinator = P2000DataUpdateCoordinator(hass, api, api_filter, scan_interval)
    await coordinator.async_refresh()

    # Store the coordinator on the entry so diagnostics.py (and any future
    # platform) can access the latest fetched data without a separate
    # hass.data registry.
    entry.runtime_data = coordinator

    async_add_entities(
        [P2000Sensor(hass, coordinator, name, api_filter, entry.entry_id)],
        True,
    )


class P2000Sensor(SensorEntity, RestoreEntity):
    _attr_should_poll = False

    def __init__(
        self,
        hass: Any,
        coordinator: Any,
        name: str,
        api_filter: dict[str, Any],
        entry_id: str,
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self._name = name
        self._api_filter = api_filter

        # Cached values, only written from _handle_coordinator_update.
        # Property accessors below are pure reads with no side effects.
        self._cached_state: str | None = None
        self._last_updated: str | None = None
        self._attributes: dict = {}
        self._dienstid_fallback: str | None = None

        # Forced icon when exactly one dienst is configured.
        forced_icon = None
        diensten = api_filter.get(CONF_DIENSTEN)
        if diensten:
            if not isinstance(diensten, (list, tuple)):
                diensten = [diensten]
            if len(diensten) == 1:
                d = str(diensten[0]).strip()
                forced_icon = DIENST_ICON.get(d)
        self._forced_icon = forced_icon

        unique_str = name + json.dumps(api_filter, sort_keys=True, ensure_ascii=False) + entry_id
        self._attr_unique_id = f"p2000_nl_{hashlib.md5(unique_str.encode()).hexdigest()}"

        slug = name.lower().replace(" ", "_")
        self._attr_suggested_object_id = slug
        self._attr_name = f"P2000 {name}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={("p2000_nl", "p2000_nl_device")},
            name="P2000",
            manufacturer="AlarmeringDroid",
            model="Live Alerts",
            configuration_url="https://beta.alarmeringdroid.nl",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        # Restore previous state so the sensor isn't blank on HA restart.
        # A stored announcement (saved by 2.4.3 or older) is not restored.
        last_state = await self.async_get_last_state()
        if (
            last_state is not None
            and last_state.state not in ("unknown", "unavailable")
            and not is_announcement(dict(last_state.attributes))
        ):
            self._cached_state = last_state.state
            self._last_updated = last_state.attributes.get("last_updated")
            self._attributes = dict(last_state.attributes or {})
            helpers = self._attributes.get("helpers", {})
            if helpers:
                prev = helpers.get("dienst_id_normalized")
                if prev:
                    self._dienstid_fallback = str(prev)

        # The first poll ran before this entity was added; show its result now.
        self._apply_data()

        # Register the coordinator update callback.
        self.async_on_remove(
            self.coordinator.async_add_listener(self._handle_coordinator_update)
        )

    def _handle_coordinator_update(self) -> None:
        """Called by the coordinator whenever new data arrives.

        All mutable state is updated here, never inside property accessors.
        """
        self._apply_data()
        self.async_write_ha_state()

    def _apply_data(self) -> None:
        """Copy the coordinator data into the cached state."""
        data = self.coordinator.data
        if not data:
            return
        # Only move last_updated for a different message, not for every poll.
        if self._last_updated is None or data.get("id") != self._attributes.get("id"):
            self._last_updated = datetime.now(UTC).isoformat()
        self._cached_state = truncate_state(data.get("melding"))
        self._attributes = dict(data)
        dienstid = data.get("dienstid")
        if dienstid is not None:
            self._dienstid_fallback = str(dienstid)

    @property
    def available(self) -> bool:
        return bool(self.coordinator.last_update_success)

    # ------------------------------------------------------------------
    # Icon resolution
    # ------------------------------------------------------------------

    def _resolve_icon(self) -> str:
        """Determine the most appropriate icon for the current alert."""
        # After a restart only the restored attributes may be available.
        data = self.coordinator.data or self._attributes

        # 1) Forced icon from config (single dienst filter).
        if self._forced_icon:
            return self._forced_icon

        if not data:
            return DEFAULT_ICON

        # 2) Direct dienstid from API response.
        if data.get("dienstid"):
            return DIENST_ICON.get(str(data["dienstid"]), DEFAULT_ICON)

        # 3) dienstid inside subitems.
        subitems = data.get("subitems") or []
        if isinstance(subitems, list):
            for si in subitems:
                if not isinstance(si, dict):
                    continue
                sid = si.get("dienstid")
                if sid:
                    icon = DIENST_ICON.get(str(sid))
                    if icon:
                        return icon

        # 4) Detect service from tekstmelding.
        detected = detect_service_from_text(data.get("tekstmelding"))
        if detected:
            return DIENST_ICON.get(detected, DEFAULT_ICON)

        # 5) Detect service from melding text.
        detected = detect_service_from_text(data.get("melding"))
        if detected:
            return DIENST_ICON.get(detected, DEFAULT_ICON)

        # 6) Fall back to last known dienstid (restored from state).
        if self._dienstid_fallback:
            return DIENST_ICON.get(self._dienstid_fallback, DEFAULT_ICON)

        return DEFAULT_ICON

    @property
    def icon(self) -> str:
        return self._resolve_icon()

    # ------------------------------------------------------------------
    # State and attributes: pure reads, no side effects.
    # ------------------------------------------------------------------

    @property
    def native_value(self) -> str | None:
        return self._cached_state

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        out: dict = {}

        if data:
            out.update(data)
        else:
            out.update(self._attributes)
            if self._cached_state is None:
                out.setdefault("status", "Nog geen meldingen")
            else:
                out.pop("status", None)

        # Helpers block: consistent dienstid source.
        dienstid_val = None
        if data:
            dienstid_val = data.get("dienstid")
        if dienstid_val is None:
            dienstid_val = self._dienstid_fallback

        resolved_icon = self._resolve_icon()

        out["helpers"] = {
            "dienst_id_normalized": dienstid_val,
            "icon_used": resolved_icon,
        }

        out["filter"] = self._api_filter
        out["icon"] = resolved_icon
        out["last_updated"] = self._last_updated

        return out
