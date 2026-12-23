"""Coordinator for P2000 integration"""

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import P2000ApiError

_LOGGER = logging.getLogger(__name__)

# Consecutive failed polls before the sensor is marked unavailable, so a single
# slow response does not make it flap.
MAX_FAILED_POLLS = 3


class P2000DataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for fetching P2000 data periodically."""

    def __init__(
        self,
        hass: Any,
        api: Any,
        api_filter: dict[str, Any],
        update_interval: timedelta,
    ) -> None:
        self.api = api
        self.api_filter = api_filter
        self.last_valid_data: dict[str, Any] | None = None
        self.last_update_success_time: datetime | None = None
        self.failed_polls = 0

        super().__init__(
            hass,
            _LOGGER,
            name="p2000_nl",
            update_interval=update_interval,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        start = time.time()
        try:
            raw = await self.hass.async_add_executor_job(self.api.get_data, self.api_filter)
            data: dict[str, Any] | None = cast(dict[str, Any] | None, raw)
        except P2000ApiError as err:
            return self._handle_failure(err)
        except Exception as err:
            _LOGGER.exception("P2000: Unexpected error fetching data: %s", err)
            return self._handle_failure(err)

        self.failed_polls = 0

        duration = round(time.time() - start, 2)

        if data is None:
            _LOGGER.debug(
                "P2000: No new data (filter=%s) after %.2fs; returning cached.",
                self.api_filter,
                duration,
            )
            return self.last_valid_data or {}

        self.last_valid_data = data
        self.last_update_success_time = datetime.now(UTC)
        _LOGGER.debug(
            "P2000: Updated data in %.2fs: %s",
            duration,
            data.get("melding", "<no message>"),
        )
        return data

    def _handle_failure(self, err: Exception) -> dict[str, Any]:
        """Return cached data for short hiccups, raise once the outage persists."""
        self.failed_polls += 1
        if self.failed_polls < MAX_FAILED_POLLS:
            return self.last_valid_data or {}
        raise UpdateFailed(f"AlarmeringDroid unreachable: {err}") from err
