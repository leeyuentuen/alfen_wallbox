"""Alfen Wallbox API."""

from __future__ import annotations

import asyncio
from asyncio import timeout
from collections.abc import Callable
import datetime
import hashlib
from itertools import pairwise
import json
import logging
import re
from ssl import SSLContext
import time
from typing import Any
from urllib.parse import urlencode

from aiohttp import ClientSession, ClientTimeout

from . import charging
from .charging import TimeSlot
from .charging_insights import ChargingSession
from .const import (
    ALFEN_PRODUCT_MAP,
    CAT,
    CAT_GENERIC,
    CAT_LOGS,
    CAT_STATES,
    CAT_TRANSACTIONS,
    CATEGORIES,
    CHARGE_CONTROL_BOOST,
    CHARGE_CONTROL_CHARGING,
    CHARGE_CONTROL_PAUSED,
    CHARGING_PROFILES,
    CMD,
    COMMAND_CLEAR_TRANSACTIONS,
    COMMAND_REBOOT,
    DEFAULT_TIMEOUT,
    DOMAIN,
    ID,
    INFO,
    LICENSES,
    LOGIN,
    LOGOUT,
    MAX_TIMESLOTS_PER_DAY,
    METHOD_GET,
    MIN_CHARGING_POWER_KW,
    OFFSET,
    PARAM_COMMAND,
    PARAM_DISPLAY_NAME,
    PARAM_PASSWORD,
    PARAM_USERNAME,
    PROFILE_ID_APPLY_SCHEDULE,
    PROFILE_ID_BOOST,
    PROFILE_ID_MAX_POWER,
    PROFILE_ID_PAUSE,
    PROFILE_IDS_SCHEDULE_DAYS,
    PROP,
    PROP_DATE_TIME,
    PROP_MAX_ALLOWED_PHASES,
    PROP_MAX_STATION_CURRENT,
    PROP_SOLAR_OVERRIDE_SOCKET_1,
    PROP_VOLTAGES_SOCKET_1,
    PROPERTIES,
    SYSTEM_PROFILE_IDS,
    TOTAL,
    VALUE,
)

POST_HEADER_JSON = {"Content-Type": "application/json"}

# Charging profiles are refreshed every this many update cycles (~5 min at 20 s)
PROFILE_REFRESH_INTERVAL = 15
# Length of the pause used to make the wallbox recompute its limit after the
# schedule is switched off
SCHEDULE_OFF_PAUSE_SECONDS = 3


class ChargingProfileError(Exception):
    """Raised when a charging-profile request cannot be fulfilled."""

_LOGGER = logging.getLogger(__name__)

# Pattern for extracting socket number from log messages
SOCKET_PATTERN = re.compile(r"Socket #(\d+)")
# Pattern for extracting tag from log messages
TAG_PATTERN = re.compile(r"tag:\s*(\S+)")
# Log line: <position>_<UTC time>Z:<level>:<source file>:<line number>:<message>
# The position is not an ID: it shifts when the wallbox drops its oldest lines.
LOG_LINE_PATTERN = re.compile(
    r"^\d+_(?P<time>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)Z?"
    r"(?P<source>:\w+:[^:]*:\d+):(?P<message>.*)$"
)
# How far to read back in the log at most, in lines
MAX_LOG_LINES = 320
# Socket main states in the log that mean the charging session is over. The
# CHARGING_POWER_OFF states are deliberately not included: the wallbox also passes
# through those before charging starts and while charging is paused.
SESSION_END_PATTERN = re.compile(
    r"\bCHARGING_TERMINATING\b"
    r"|main state: (?:AVAILABLE|WAIT_FOR_DISCONNECT\w*|WAIT_FOR_RELEASE_AUTHORIZATION)\b"
)

# Main state property per socket, and its value when nothing is connected
SOCKET_MAIN_STATE_PROPS = {"socket 1": "2501_1", "socket 2": "2502_1"}
MAIN_STATE_AVAILABLE = 2
# Main states from authorization until the end of the session, where a tag is known
SESSION_MAIN_STATES = frozenset({5, 10, 11, 12, 13, 14, 15, 16, 44})
# How many cycles per session to look for its tag before waiting for the schedule
MAX_TAG_FETCHES = 5

# Stop reading transactions after this many pages in a row without progress
MAX_STALLED_TRANSACTION_PAGES = 3

# Rate limiting constants for failed login attempts
LOGIN_RATE_LIMIT_WINDOW = 60  # seconds
LOGIN_RATE_LIMIT_MAX_ATTEMPTS = 5  # max failed attempts per window
# Avoid retrying an unreachable wallbox on every coordinator update. Besides
# adding load while the device is offline, that used to emit several warnings
# every scan interval and quickly flood the Home Assistant log.
LOGIN_FAILURE_BACKOFF = 300  # seconds

# HTTP statuses with which the wallbox rejects a value update permanently.
# Retrying those keeps the update queue busy forever and, on wallboxes that
# only allow one session at a time, it also breaks every other request.
REJECTED_VALUE_STATUSES = frozenset({400, 403, 404, 405, 409, 422})

# Reading the complete log and transaction history of the wallbox walks all
# pages of those categories, which can take longer than an update cycle allows.
# The fetch gets its own budget so that a slow wallbox cannot fail the update.
#
# The budget is spent inside the same update cycle as the property fetches, so it
# has to leave room for those as well: measured cycles take 3-7s without the
# fetch, which leaves a worst case of about 10s here instead of the 16s that a
# 10s budget produced. A shorter budget only means the walk covers less of the
# history per attempt, which the retries below make up for; the log is read from
# its most recent lines, so that part is not affected.
LOG_TRANSACTION_FETCH_TIMEOUT = 5  # seconds

# How often the log and transaction histories are fetched, in update cycles
LOG_FETCH_INTERVAL = 20
TRANSACTION_FETCH_INTERVAL = 60

# How many cycles in a row a fetch that did not finish may be retried before it
# falls back to its normal interval. The walk of the history continues where the
# previous attempt stopped, so this is also how much time a wallbox with a large
# history gets to work through the part it has not read yet: measured, one 5s
# attempt covers about 45k lines of a transaction log that holds hundreds of
# thousands of them, so this is enough for such a log and leaves room for larger
# ones.
MAX_HISTORY_FETCH_RETRIES = 20

# Valid characters for API parameter IDs (alphanumeric, underscore, hyphen)
API_PARAM_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


class AlfenDevice:
    """Alfen Device."""

    def __init__(
        self,
        session: ClientSession,
        host: str,
        name: str,
        username: str,
        password: str,
        category_options: list,
        ssl: SSLContext,
        value_updated_callback: Callable[[], Any] | None = None,
        categories_per_cycle: int = 3,
        category_fetch_delay: float = 2.0,
    ) -> None:
        """Init."""

        self.host = host
        self.name = name
        # Create unique identifier for logging (e.g., "MyWallbox@192.168.1.100")
        self.log_id = f"{name}@{host}"
        self._session = session
        self.username = username
        self.category_options = category_options
        self.categories_per_cycle = categories_per_cycle
        self.info: AlfenDeviceInfo | None = None
        self.id: str | None = None
        self.username = username if username is not None else "admin"
        self.password = password
        self.properties: dict[str, Any] = {}
        # SSL verification is handled via ssl parameter in each request, not session attribute
        self.keep_logout = False
        self.max_allowed_phases = 1
        self.latest_tag: dict[tuple[str, str, str], Any] | None = None
        # Charging profiles: charging_profiles_by_id holds every profile on the
        # wallbox, charging_profiles only the schedule (time slot) profiles.
        self.charging_profiles_by_id: dict[int, dict] = {}
        self.charging_profiles: list[dict] = []
        self.profile_refresh_counter = -1  # -1: fetch in the first update cycle
        # Timezone used to anchor the weekly schedule profiles (set by the coordinator)
        self.timezone: datetime.tzinfo = datetime.UTC
        # Callback to push profile changes to entities without a full update cycle
        self._state_changed_callback: Callable[[], Any] | None = None
        # Current (or last) charging session of socket 1
        self.session = ChargingSession()
        self.transaction_offset = 0
        # Whether the transaction history has been read up to its end
        self.transactions_loaded = False
        # Fetch both histories once in the first update cycle, so the sensors
        # built from them are filled after a restart instead of staying empty
        # until the 20th/60th cycle has passed.
        self.transaction_counter = TRANSACTION_FETCH_INTERVAL - 1
        self.log_counter = LOG_FETCH_INTERVAL - 1
        self.history_fetch_retries = 0
        self.category_rotation_index = 0
        self.ssl = ssl
        self.static_properties: list[dict[str, Any]] = []
        self.get_static_properties = True
        # Start logged out - proactive login will authenticate before first request
        self.logged_in = False
        # JWT access token from the login response (needed on firmware with token auth)
        self._access_token: str | None = None
        # Delay between category fetches to spread API load (configurable, 0-5 seconds)
        self.category_fetch_delay = category_fetch_delay
        self.last_updated: datetime.datetime | None = None
        self.latest_logs: list[str] = []  # the most recently read log page
        self.latest_log_time = ""  # up to where the log has been read
        self.tag_fetches: dict[str, int] = {}  # extra fetches in this session per socket
        # prevent multiple call to wallbox
        self._lock = asyncio.Lock()
        self.update_values: dict[str, dict[str, Any]] = {}
        self._updating_lock = asyncio.Lock()
        self._update_values_lock = asyncio.Lock()
        # Callback to trigger immediate refresh after value updates
        self._value_updated_callback = value_updated_callback
        # Callback to recreate session after logout closes the connection
        self._session_recreate_callback: Callable[[], Any] | None = None
        # Rate limiting for login attempts (security)
        self._login_attempts: list[float] = []
        self._login_retry_after = 0.0
        # Last read wallbox clock and the monotonic time at which it was read
        self._clock_reading: tuple[datetime.datetime, float] | None = None
        # force update transaction
        self.force_update_transaction = False

    async def init(self) -> bool:
        """Initialize the Alfen API."""
        # Proactively login before first API call
        if not self.logged_in:
            _LOGGER.debug("[%s] Not logged in - logging in before init", self.log_id)
            await self.login()
            if not self.logged_in:
                _LOGGER.debug("[%s] Login failed - init cannot continue", self.log_id)
                return False

        result = await self.get_info()
        if not self.name and self.info:
            self.name = f"{self.info.identity} ({self.host})"
        self.id = f"alfen_{self.name}"

        return result

    def get_number_of_sockets(self) -> int | None:
        """Get number of sockets from the properties."""
        sockets = 1
        if "205E_0" in self.properties:
            sockets = self.properties["205E_0"][VALUE]
        return sockets

    def get_licenses(self) -> list[str]:
        """Get licenses from the properties."""
        licenses: list[str] = []
        if "21A2_0" in self.properties:
            prop = self.properties["21A2_0"]
            for key, value in LICENSES.items():
                if int(prop[VALUE]) & int(value):
                    licenses.append(key)
        return licenses

    async def get_info(self) -> bool:
        """Get info from the API.

        The info endpoint is optional metadata. Some firmware versions
        (for example 4.12.0-3320) do not implement /api/info and return
        404. The generic fallback below contains everything needed to
        continue setting up, so a missing endpoint is not a failure.
        """
        response = await self._session.get(
            url=self.__get_url(INFO), headers=self._auth_headers(), ssl=self.ssl
        )
        _LOGGER.debug("[%s] Response %s", self.log_id, str(response))

        if response.status == 200:
            resp = await response.json(content_type=None)
            self.info = AlfenDeviceInfo(resp)

            return True

        _LOGGER.debug("[%s] Info API not available, use generic info", self.log_id)
        generic_info = {
            "Identity": self.host,
            "FWVersion": "?",
            "Model": "Generic Alfen Wallbox",
            "ObjectId": "?",
            "Type": "?",
        }
        self.info = AlfenDeviceInfo(generic_info)
        return True

    @property
    def device_info(self) -> dict[str, Any]:
        """Return a device description for device registry."""
        return {
            "identifiers": {(DOMAIN, self.name)},
            "manufacturer": "Alfen",
            "model": self.info.model if self.info else "Unknown",
            "name": self.name,
            "sw_version": self.info.firmware_version if self.info else "Unknown",
        }

    async def _proactive_login(self) -> bool:
        """Proactively login if not logged in to avoid 401 warnings.

        Returns:
            True if logged in successfully or already logged in, False otherwise
        """
        if not self.logged_in:
            _LOGGER.debug("[%s] Not logged in - logging in proactively", self.log_id)
            try:
                # Use 10-second timeout for proactive login to prevent hanging
                async with timeout(10):
                    await self.login()
            except TimeoutError:
                _LOGGER.warning(
                    "[%s] Proactive login timed out after 10s - aborting update cycle",
                    self.log_id,
                )
                self.logged_in = False
                self._login_retry_after = time.time() + LOGIN_FAILURE_BACKOFF
            except Exception as e:
                _LOGGER.warning(
                    "[%s] Proactive login failed: %s - aborting update cycle",
                    self.log_id,
                    str(e),
                )
                self.logged_in = False

            return self.logged_in
        return True

    async def _process_value_updates(self) -> bool:
        """Process pending value updates from the update queue.

        Returns:
            True if any values were updated successfully, False otherwise
        """
        # Copy the values to avoid dict changed size error
        async with self._update_values_lock:
            values = self.update_values.copy()

        # Process pending value updates
        value_was_updated = False
        updated_categories = set()  # Track which categories had updates
        successfully_processed_keys = set()  # Track which keys were successfully processed
        rejected_keys = set()  # Track which keys the wallbox refused

        if values:
            _LOGGER.debug("[%s] Processing %d pending value updates", self.log_id, len(values))

        for key, value in values.items():
            response = await self._update_value(value["api_param"], value["value"])

            if response is True:
                # Update the value in the properties dict
                if value["api_param"] in self.properties:
                    prop = self.properties[value["api_param"]]
                    _LOGGER.debug(
                        "[%s] Set %s value %s",
                        self.log_id,
                        str(value["api_param"]),
                        str(value["value"]),
                    )
                    prop[VALUE] = value["value"]
                    self.properties[value["api_param"]] = prop
                    # Track which category this property belongs to
                    if CAT in prop:
                        updated_categories.add(prop[CAT])
                # Track this key for deletion (but don't delete yet to avoid race condition)
                successfully_processed_keys.add(key)
                value_was_updated = True
            elif response is False:
                # The wallbox refused this value permanently, so retrying it never
                # succeeds. Drop it so it does not keep the update cycle (and on
                # wallboxes with a single session: every other request) busy.
                _LOGGER.error(
                    "[%s] %s = %s was rejected by the wallbox, removing it from the update queue",
                    self.log_id,
                    value["api_param"],
                    value["value"],
                )
                rejected_keys.add(key)
            else:
                # Log failure but don't remove from update_values so it will retry
                _LOGGER.warning(
                    "[%s] Failed to update %s to %s - will retry on next update cycle",
                    self.log_id,
                    value["api_param"],
                    value["value"],
                )

        # Remove all successfully processed and rejected keys in a single locked
        # operation. This prevents race condition where new values are added during
        # processing.
        if successfully_processed_keys or rejected_keys:
            async with self._update_values_lock:
                for key in successfully_processed_keys | rejected_keys:
                    # Check key still exists and has same value we processed
                    # If value changed, keep it in queue for next cycle
                    if key in self.update_values:
                        if self.update_values[key]["value"] == values[key]["value"]:
                            del self.update_values[key]
                        else:
                            _LOGGER.debug(
                                "[%s] Value for %s changed during processing - will process new value next cycle",
                                self.log_id,
                                key,
                            )

        # After updating values, wallbox closes the connection
        if value_was_updated:
            # Mark as not logged in - next request will automatically re-authenticate
            self.logged_in = False
            _LOGGER.debug(
                "[%s] Value updated - marked as logged out (wallbox closes connection after updates)",
                self.log_id,
            )

            # Fetch categories that contain updated properties to confirm changes
            await self._fetch_post_update_categories(updated_categories)

        return value_was_updated

    async def _fetch_post_update_categories(self, updated_categories: set[str]) -> None:
        """Fetch categories after value updates to confirm changes.

        Args:
            updated_categories: Set of category names that had property updates
        """
        # Also include CAT_STATES for status information if not already included
        categories_to_fetch = list(updated_categories)
        if CAT_STATES not in categories_to_fetch and CAT_STATES in self.category_options:
            categories_to_fetch.append(CAT_STATES)

        # Filter to only categories that are in category_options
        categories_to_fetch = [cat for cat in categories_to_fetch if cat in self.category_options]

        if categories_to_fetch:
            _LOGGER.debug(
                "[%s] Fetching %d categories after value update: %s",
                self.log_id,
                len(categories_to_fetch),
                categories_to_fetch,
            )
            try:
                for idx, cat in enumerate(categories_to_fetch):
                    props = await self._get_all_properties_value(cat)
                    # Update properties dict with fresh data
                    for prop in props:
                        if ID in prop:
                            self.properties[prop[ID]] = prop

                    # Add delay between category fetches
                    if idx < len(categories_to_fetch) - 1 and self.category_fetch_delay > 0:
                        await asyncio.sleep(self.category_fetch_delay)
            except Exception as e:
                _LOGGER.warning(
                    "[%s] Failed to fetch categories after value update: %s",
                    self.log_id,
                    str(e),
                )

    async def _fetch_static_properties(self) -> list[dict[str, Any]]:
        """Fetch static properties (one-time load at startup).

        Returns:
            List of property dictionaries from static categories
        """
        static_properties = []

        # Always include CAT_GENERIC in static load - it contains critical config
        # (licenses, socket count, etc.) that entities depend on during setup
        static_cats = [
            cat
            for cat in CATEGORIES
            if cat not in (CAT_TRANSACTIONS, CAT_LOGS) and cat not in self.category_options
        ]
        # Ensure generic is always loaded first, even if it's in refresh categories
        if CAT_GENERIC not in static_cats and CAT_GENERIC in CATEGORIES:
            static_cats.insert(0, CAT_GENERIC)

        _LOGGER.debug(
            "[%s] Loading static properties from %d categories (this may take a while)",
            self.log_id,
            len(static_cats),
        )

        for idx, cat in enumerate(static_cats):
            props = await self._get_all_properties_value(cat)
            static_properties.extend(props)

            # Add delay between static category fetches to reduce initial load
            if idx < len(static_cats) - 1 and self.category_fetch_delay > 0:
                await asyncio.sleep(self.category_fetch_delay)

        _LOGGER.debug("[%s] Static properties loaded successfully", self.log_id)
        return static_properties

    async def _fetch_dynamic_properties(self) -> list[dict[str, Any]]:
        """Fetch dynamic properties using rotating categories to reduce load.

        Returns:
            List of property dictionaries from fetched categories
        """
        dynamic_properties: list[dict] = []

        # Filter out logs/transactions (handled separately with their own schedule)
        regular_categories = [
            cat for cat in self.category_options if cat not in (CAT_TRANSACTIONS, CAT_LOGS)
        ]

        if not regular_categories:
            return dynamic_properties

        # Number of categories to fetch per cycle (configurable in HA options)
        total_categories = len(regular_categories)

        # Calculate start index for this cycle's categories
        start_idx = (self.category_rotation_index * self.categories_per_cycle) % total_categories

        # Get the categories to fetch this cycle (wraps around if needed)
        categories_to_fetch = []
        for i in range(self.categories_per_cycle):
            idx = (start_idx + i) % total_categories
            categories_to_fetch.append(regular_categories[idx])

        _LOGGER.debug(
            "[%s] Rotating fetch: cycle %d, fetching categories %s (out of %d total)",
            self.log_id,
            self.category_rotation_index,
            categories_to_fetch,
            total_categories,
        )

        # Fetch only the selected categories for this cycle
        # Add delay between fetches to reduce wallbox load and prevent crashes
        for idx, cat in enumerate(categories_to_fetch):
            props = await self._get_all_properties_value(cat)
            dynamic_properties.extend(props)

            # Add delay between category fetches (but not after the last one)
            # This spreads out API load and gives wallbox time to process
            if idx < len(categories_to_fetch) - 1 and self.category_fetch_delay > 0:
                await asyncio.sleep(self.category_fetch_delay)

        # Increment rotation index for next cycle (wrap around to prevent unbounded growth)
        self.category_rotation_index = (self.category_rotation_index + 1) % total_categories

        return dynamic_properties

    def _build_properties_dict(self, dynamic_properties: list[dict[str, Any]]) -> None:
        """Build/update properties dict from static and dynamic properties.

        Args:
            dynamic_properties: List of property dicts from dynamic categories
        """
        # Build/update properties dict
        # Static properties are loaded once at startup, dynamic properties update via rotation
        # With rotation: preserve existing properties and only update newly fetched ones
        if not self.properties:
            # First run: initialize with static properties
            self.properties = {str(prop[ID]): prop for prop in self.static_properties}

        # Update properties from the categories we just fetched (rotation or full)
        # This preserves properties from categories we didn't fetch this cycle
        for prop in dynamic_properties:
            self.properties[str(prop[ID])] = prop

    async def _fetch_logs_and_transactions(self) -> None:
        """Fetch logs and transactions according to their schedules."""
        # Only fetch logs every LOG_FETCH_INTERVAL cycles (reduces API load)
        # With 30s scan interval, this means every ~10 minutes
        logs_due = False
        if CAT_LOGS in self.category_options:
            self.log_counter = (self.log_counter + 1) % LOG_FETCH_INTERVAL
            logs_due = self.log_counter == 0

        # Only fetch transactions every TRANSACTION_FETCH_INTERVAL cycles
        # (reduces API load). With 30s scan interval, this means every ~30 minutes
        transactions_due = False
        if CAT_TRANSACTIONS in self.category_options:
            self.transaction_counter = (
                self.transaction_counter + 1
            ) % TRANSACTION_FETCH_INTERVAL
            transactions_due = (
                self.transaction_counter == 0 or self.force_update_transaction is True
            )
            self.force_update_transaction = False

        # Do not wait for the schedule when the tag of a new session is unknown
        if self._is_tag_missing():
            logs_due = CAT_LOGS in self.category_options
            transactions_due = CAT_TRANSACTIONS in self.category_options

        if not logs_due and not transactions_due:
            return

        # Both fetches walk the complete history of the wallbox, which can take
        # longer than an update cycle allows. They get their own budget so a slow
        # wallbox cannot fail the whole update; the rest is fetched in a next cycle.
        try:
            async with timeout(LOG_TRANSACTION_FETCH_TIMEOUT):
                if logs_due:
                    await self._get_log()

                if transactions_due:
                    await self._get_transaction()
        except TimeoutError:
            # Retry on the following cycles instead of waiting for the whole
            # interval again, so a history that does not fit in one cycle is
            # fetched in parts. Give up after a few attempts to avoid fetching
            # part of the history on every single cycle.
            self.history_fetch_retries += 1
            if self.history_fetch_retries == 1:
                _LOGGER.warning(
                    "[%s] Fetching logs/transactions did not finish within %ds, "
                    "keeping the current data - the rest is fetched in a next cycle",
                    self.log_id,
                    LOG_TRANSACTION_FETCH_TIMEOUT,
                )
            elif self.history_fetch_retries > MAX_HISTORY_FETCH_RETRIES:
                _LOGGER.warning(
                    "[%s] Fetching logs/transactions still did not finish after %d "
                    "attempts, keeping the current data and returning to the normal "
                    "schedule",
                    self.log_id,
                    MAX_HISTORY_FETCH_RETRIES,
                )
            else:
                _LOGGER.debug(
                    "[%s] Retrying the log/transaction fetch (attempt %d of %d)",
                    self.log_id,
                    self.history_fetch_retries,
                    MAX_HISTORY_FETCH_RETRIES,
                )

            if self.history_fetch_retries <= MAX_HISTORY_FETCH_RETRIES:
                if logs_due:
                    self.log_counter = LOG_FETCH_INTERVAL - 1
                if transactions_due:
                    self.transaction_counter = TRANSACTION_FETCH_INTERVAL - 1
        else:
            self.history_fetch_retries = 0

    def _is_tag_missing(self) -> bool:
        """Return whether to look for the tag of a session that has just started."""
        if CAT_STATES not in self.category_options:
            return False
        missing = False
        for socket, prop_id in SOCKET_MAIN_STATE_PROPS.items():
            if self.properties.get(prop_id, {}).get(VALUE) not in SESSION_MAIN_STATES:
                self.tag_fetches[socket] = 0
                continue
            tag = (self.latest_tag or {}).get((socket, "start", "tag"))
            if tag in (None, "No Tag") and self.tag_fetches.get(socket, 0) < MAX_TAG_FETCHES:
                self.tag_fetches[socket] = self.tag_fetches.get(socket, 0) + 1
                missing = True
        return missing

    def _clear_tag_of_available_sockets(self) -> None:
        """Clear the tag of every socket that is available again.

        Not every wallbox logs the end of a session in a way that is recognized,
        and the transactions are only read once in a while. The socket state is
        refreshed all the time, provided that its category is.
        """
        if not self.latest_tag or CAT_STATES not in self.category_options:
            return
        for socket, prop_id in SOCKET_MAIN_STATE_PROPS.items():
            tag_key = (socket, "start", "tag")
            state = self.properties.get(prop_id, {}).get(VALUE)
            if state == MAIN_STATE_AVAILABLE and tag_key in self.latest_tag:
                self.latest_tag[tag_key] = "No Tag"

    async def async_update(self) -> bool:
        """Update the device properties.

        This is the main update loop that coordinates all data fetching operations.
        The method is refactored into smaller helper methods for better maintainability.
        """
        if self.keep_logout:
            return True

        update_start = datetime.datetime.now()

        # Use a proper lock to prevent concurrent updates
        async with self._updating_lock:
            # 1. Proactively login if not logged in
            if not await self._proactive_login():
                update_duration = (datetime.datetime.now() - update_start).total_seconds()
                _LOGGER.debug(
                    "[%s] Update cycle FAILED (login failed) after %.2fs",
                    self.log_id,
                    update_duration,
                )
                return False

            # 2. Process pending value updates
            await self._process_value_updates()

            # 3. Update timestamp
            self.last_updated = datetime.datetime.now()

            # 4. Fetch static properties (one-time load at startup)
            if self.get_static_properties:
                self.static_properties = await self._fetch_static_properties()
                self.get_static_properties = False

            # 5. Fetch dynamic properties (rotating categories)
            dynamic_properties = await self._fetch_dynamic_properties()

            # 6. Build/update properties dict
            self._build_properties_dict(dynamic_properties)

            # 7. Refresh the charging profiles (charge control, max power, schedule)
            self.profile_refresh_counter = (
                self.profile_refresh_counter + 1
            ) % PROFILE_REFRESH_INTERVAL
            if self.profile_refresh_counter == 0:
                await self.async_update_charging_profiles()

            # 7b. Fetch logs and transactions (according to schedule)
            await self._fetch_logs_and_transactions()

            # 7c. A socket without a car has no tag
            self._clear_tag_of_available_sockets()

            # 8. Track the current charging session
            self.session.update(
                self.properties,
                datetime.datetime.now(datetime.UTC),
                resume_from=self._open_transaction_start("socket 1"),
                history_pending=(
                    CAT_TRANSACTIONS in self.category_options and not self.transactions_loaded
                ),
            )

            # 9. Log total update time for monitoring
            update_duration = (datetime.datetime.now() - update_start).total_seconds()
            _LOGGER.debug("[%s] Update cycle completed in %.2fs", self.log_id, update_duration)

            return True

    # Charging profiles (Eve Connect compatible)
    # ------------------------------------------------------------------

    async def _fetch_all_charging_profiles(self) -> dict[int, dict] | None:
        """Fetch every charging profile stored on the wallbox, keyed by ID."""
        id_list_response = await self._get(url=self.__get_url(f"{CHARGING_PROFILES}?id_list"))
        if not isinstance(id_list_response, dict):
            return None

        profiles: dict[int, dict] = {}
        for raw_id in id_list_response.get("ChargingProfileIDs", []):
            profile_id = charging.normalize_profile_id(raw_id)
            if profile_id is None:
                continue
            response = await self._get(url=self.__get_url(f"{CHARGING_PROFILES}?cpid={profile_id}"))
            profile = charging.unwrap_profile(response)
            if profile is not None:
                profile.setdefault("chargingProfileId", profile_id)
                profiles[profile_id] = profile
                _LOGGER.debug("[%s] Charging profile %s: %s", self.log_id, profile_id, json.dumps(profile))
        return profiles

    async def get_charging_profiles(self) -> list[dict]:
        """Return the schedule profiles (time slots), excluding control profiles.

        Control profiles (max power, boost, pause, apply-schedule) are kept in
        ``charging_profiles_by_id`` and exposed through dedicated properties.
        """
        profiles = await self._fetch_all_charging_profiles()
        if profiles is None:
            return []
        self.charging_profiles_by_id = profiles
        return self._schedule_profiles()

    def _schedule_profiles(self) -> list[dict]:
        return [
            profile
            for profile_id, profile in self.charging_profiles_by_id.items()
            if profile_id not in SYSTEM_PROFILE_IDS
        ]

    async def async_update_charging_profiles(self) -> None:
        """Fetch and cache all charging profiles."""
        try:
            self.charging_profiles = await self.get_charging_profiles()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("[%s] Failed to fetch charging profiles", self.log_id, exc_info=True)

    async def _refresh_after_profile_change(self) -> None:
        """Re-read profiles after a change and push the new state to entities."""
        await self.async_update_charging_profiles()
        if self._state_changed_callback:
            self._state_changed_callback()

    async def _profile_post(self, cmd: str, payload: dict[str, Any] | None) -> str:
        """POST a charging-profile request and report the real outcome.

        Unlike ``_post`` (which returns None both on success with an empty body
        and on failure), this raises ChargingProfileError when the wallbox does
        not accept the request. A 401 (the wallbox drops the session after a
        burst of writes) triggers one re-login and a retry.
        """
        if self.keep_logout:
            raise ChargingProfileError("Logged out from the wallbox (press HTTPS API Login)")
        _LOGGER.debug("[%s] POST %s %s", self.log_id, cmd, json.dumps(payload) if payload else "")
        last_status, last_body = 0, ""
        for attempt in range(3):
            if not self.logged_in:
                await self.login()
                if not self.logged_in:
                    raise ChargingProfileError("Could not log in to the wallbox")
            try:
                async with self._lock, self._session.post(
                    url=self.__get_url(cmd),
                    json=payload,
                    headers=self._auth_headers(POST_HEADER_JSON),
                    timeout=ClientTimeout(total=DEFAULT_TIMEOUT),
                    ssl=self.ssl,
                ) as response:
                    last_status = response.status
                    last_body = (await response.text())[:300]
            except TimeoutError as err:
                raise ChargingProfileError("Timeout talking to the wallbox") from err
            except Exception as err:  # pylint: disable=broad-except
                raise ChargingProfileError(
                    f"Request to the wallbox failed: {self._sanitize_exception(err)}"
                ) from err
            _LOGGER.debug(
                "[%s] POST %s -> %s %s (attempt %d)", self.log_id, cmd, last_status, last_body, attempt + 1
            )
            if 200 <= last_status < 300:
                return last_body
            if last_status == 401:
                self.logged_in = False
                continue
            if last_status == 400 and attempt == 0:
                # Seen on the first request after a re-login: retry once
                await asyncio.sleep(1)
                continue
            break
        raise ChargingProfileError(
            f"Wallbox rejected {cmd.split('?', 1)[-1]} (HTTP {last_status}) {last_body}".strip()
        )

    async def add_charging_profile(self, profile: dict[str, Any]) -> str:
        """Add (or replace, when the ID exists) a charging profile."""
        return await self._profile_post(
            f"{CHARGING_PROFILES}?add", charging.wrap_profile_request(profile)
        )

    async def clear_charging_profile(self, profile_id: int) -> None:
        """Remove a single charging profile by ID."""
        await self._profile_post(f"{CHARGING_PROFILES}?clear={int(profile_id)}", None)

    async def clear_charging_profiles(self) -> None:
        """Clear ALL charging profiles (schedule, max power, boost and pause)."""
        await self._profile_post(f"{CHARGING_PROFILES}?clear=all", None)
        await self._refresh_after_profile_change()

    async def _clear_profiles(self, *profile_ids: int) -> None:
        """Clear several profiles by ID.

        The wallbox answers HTTP 400 when the profile does not exist (for
        example clearing the pause profile before a boost). The profile is
        gone either way, so that is not treated as an error.
        """
        for profile_id in profile_ids:
            try:
                await self.clear_charging_profile(profile_id)
            except ChargingProfileError as err:
                if "(HTTP 400)" not in str(err):
                    raise
                _LOGGER.debug("[%s] Profile %s not present, nothing to clear", self.log_id, profile_id)

    async def _set_solar_override(self, enabled: bool) -> None:
        """Boost sets the solar override (3280_4), charge / pause clear it."""
        prop = self.properties.get(PROP_SOLAR_OVERRIDE_SOCKET_1)
        if prop is None:
            return  # no solar charging on this wallbox; never queue unknown props
        target = 1 if enabled else 0
        try:
            if int(prop[VALUE]) == target:
                return
        except (TypeError, ValueError):
            pass
        await self.set_value(PROP_SOLAR_OVERRIDE_SOCKET_1, target)

    # --- charge control (charging / paused / boost) --------------------

    @property
    def boost_profile(self) -> dict | None:
        """Return the boost profile when one is stored on the wallbox."""
        return self.charging_profiles_by_id.get(PROFILE_ID_BOOST)

    @property
    def boost_active(self) -> bool:
        """Return True while a (non-expired) boost is running."""
        if PROFILE_ID_BOOST not in self.charging_profiles_by_id:
            return False
        end = charging.boost_end(self.boost_profile)
        return end is None or end > datetime.datetime.now(datetime.UTC)

    @property
    def boost_ends_at(self) -> datetime.datetime | None:
        """Return when the active boost ends (UTC)."""
        return charging.boost_end(self.boost_profile) if self.boost_active else None

    @property
    def pause_active(self) -> bool:
        """Return True while charging is paused."""
        return PROFILE_ID_PAUSE in self.charging_profiles_by_id

    @property
    def charge_control(self) -> str:
        """Return the charge-control state: charging, paused or boost."""
        if self.pause_active:
            return CHARGE_CONTROL_PAUSED
        if self.boost_active:
            return CHARGE_CONTROL_BOOST
        return CHARGE_CONTROL_CHARGING

    def _boost_current(self) -> float:
        """Return the boost current: the station maximum (fallback 32 A)."""
        prop = self.properties.get(PROP_MAX_STATION_CURRENT)
        try:
            value = float(prop[VALUE]) if prop else 0
        except (TypeError, ValueError):
            value = 0
        return value if value > 0 else 32

    def _wallbox_time(self) -> datetime.datetime:
        """Return the current time on the wallbox clock, or HA's UTC clock if unknown.

        The clock is only read at startup when the generic category is not
        refreshed, so add the time that has passed since it was read.
        """
        if self._clock_reading is None:
            return datetime.datetime.now(datetime.UTC)
        wallbox_time, read_at = self._clock_reading
        return wallbox_time + datetime.timedelta(seconds=time.monotonic() - read_at)

    def _remember_wallbox_clock(self, properties: list[dict[str, Any]]) -> None:
        """Store the wallbox clock (2059_0, ms since epoch) when it was just read."""
        for prop in properties:
            if prop[ID] != PROP_DATE_TIME:
                continue
            try:
                wallbox_time = datetime.datetime.fromtimestamp(
                    int(prop[VALUE]) / 1000, tz=datetime.UTC
                )
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                return
            self._clock_reading = (wallbox_time, time.monotonic())
            return

    async def set_boost_mode(self) -> None:
        """Charge at full power for 3 hours, overriding solar and schedule limits."""
        await self._clear_profiles(PROFILE_ID_PAUSE)
        await self.add_charging_profile(
            charging.build_boost_request(self._boost_current(), self._wallbox_time())
        )
        # Only set the solar override once the boost profile is stored, so a
        # failed boost does not leave it on.
        await self._set_solar_override(True)
        await self._refresh_after_profile_change()

    async def stop_boost_mode(self) -> None:
        """Stop boosting and return to the preferred / scheduled power."""
        await self._set_solar_override(False)
        await self._clear_profiles(PROFILE_ID_BOOST)
        await self._refresh_after_profile_change()

    async def pause_charging(self) -> None:
        """Pause the current charging session."""
        await self._set_solar_override(False)
        await self._clear_profiles(PROFILE_ID_BOOST)
        await self.add_charging_profile(charging.build_pause_request())
        await self._refresh_after_profile_change()

    async def resume_charging(self) -> None:
        """Resume charging: clear pause and boost."""
        await self._set_solar_override(False)
        await self._clear_profiles(PROFILE_ID_BOOST, PROFILE_ID_PAUSE)
        await self._refresh_after_profile_change()

    async def set_charge_control(self, mode: str) -> None:
        """Switch between charging, paused and boost."""
        if mode == CHARGE_CONTROL_PAUSED:
            await self.pause_charging()
        elif mode == CHARGE_CONTROL_BOOST:
            await self.set_boost_mode()
        elif mode == CHARGE_CONTROL_CHARGING:
            await self.resume_charging()
        else:
            raise ValueError(f"Unknown charge control mode: {mode}")

    # --- preferred maximum power  ---------------------------

    @property
    def active_phases(self) -> int:
        """Return the number of phases present at socket 1."""
        voltages = [
            self.properties[prop_id][VALUE]
            for prop_id in PROP_VOLTAGES_SOCKET_1
            if prop_id in self.properties
        ]
        fallback = self.properties.get(PROP_MAX_ALLOWED_PHASES, {}).get(VALUE)
        return charging.active_phases(voltages, fallback)

    @property
    def max_station_power(self) -> float:
        """Return the station's maximum power in kW."""
        return charging.current_to_power(self._boost_current(), self.active_phases)

    @property
    def min_station_power(self) -> float:
        """Return the lowest power that still allows charging (6 A, one phase)."""
        return MIN_CHARGING_POWER_KW

    @property
    def max_power(self) -> float | None:
        """Return the preferred maximum power in kW (None = not limited)."""
        return charging.max_power_from_profile(self.charging_profiles_by_id.get(PROFILE_ID_MAX_POWER))

    async def set_max_power(self, power_kw: float) -> None:
        """Store the preferred maximum charging power, like the app's slider."""
        power_kw = max(self.min_station_power, min(float(power_kw), self.max_station_power))
        amps, phases = charging.power_to_current(power_kw, self.active_phases)
        await self.add_charging_profile(charging.build_max_power_request(amps, phases))
        await self._refresh_after_profile_change()

    # --- weekly schedule  --------------------------------

    @property
    def schedule_enabled(self) -> bool:
        """Return True when charging is restricted to the scheduled time slots."""
        return PROFILE_ID_APPLY_SCHEDULE in self.charging_profiles_by_id

    def get_schedule(self) -> dict[int, list[TimeSlot]]:
        """Return the time slots per weekday (0=Monday)."""
        return charging.schedule_from_profiles(self._schedule_profiles())

    def _schedule_day_slots(self, weekday: int) -> list[TimeSlot]:
        profile = self.charging_profiles_by_id.get(PROFILE_IDS_SCHEDULE_DAYS[weekday])
        return charging.profile_slots(profile) if profile else []

    async def set_schedule_enabled(self, enabled: bool) -> None:
        """Enable / disable the schedule (the app's "Apply schedule" toggle)."""
        if enabled:
            await self.add_charging_profile(charging.build_apply_schedule_request())
        else:
            await self._clear_profiles(PROFILE_ID_APPLY_SCHEDULE)
            # Removing the apply-schedule profile does not always make the
            # wallbox recompute its current limit: a waiting or running session
            # stays at 0 A or at the slot power. A short pause + resume (what
            # "resume" in the Eve Connect app achieves) forces the recompute.
            if PROFILE_ID_PAUSE not in self.charging_profiles_by_id:
                await self.add_charging_profile(charging.build_pause_request())
                await asyncio.sleep(SCHEDULE_OFF_PAUSE_SECONDS)
                await self._clear_profiles(PROFILE_ID_PAUSE)
        await self._refresh_after_profile_change()

    async def set_schedule_day(self, weekday: int, slots: list[TimeSlot], refresh: bool = True) -> None:
        """Replace all time slots of one weekday (empty list clears the day)."""
        validate_slots(slots)
        if slots:
            await self.add_charging_profile(
                charging.build_schedule_day_request(weekday, slots, self.timezone)
            )
        elif PROFILE_IDS_SCHEDULE_DAYS[weekday] in self.charging_profiles_by_id:
            await self.clear_charging_profile(PROFILE_IDS_SCHEDULE_DAYS[weekday])
        if refresh:
            await self._refresh_after_profile_change()

    def make_timeslot(
        self,
        start: int,
        end: int,
        power_kw: float | None = None,
        current: float | None = None,
    ) -> TimeSlot:
        """Create a slot from a power (kW, like the app) or a current (A).

        The current is capped at the station maximum (2062_0), like the app's
        power slider, so a slot never asks for more than the station allows.
        """
        if end == 0:
            end = charging.SECONDS_PER_DAY
        max_current = self._boost_current()
        if current is not None:
            phases = self.active_phases
            if current < 6:
                phases = 1
            return TimeSlot(start=start, end=end, amps=min(float(current), max_current), phases=phases)
        power = self.max_station_power if power_kw is None else float(power_kw)
        amps, phases = charging.power_to_current(power, self.active_phases)
        return TimeSlot(start=start, end=end, amps=min(amps, max_current), phases=phases)

    async def add_schedule_slot(
        self, weekdays: list[int], slot: TimeSlot, replace: bool = False
    ) -> None:
        """Add a time slot to each given weekday.

        By default the existing slots are kept (overlaps are rejected). With
        ``replace=True`` the given weekdays get only this slot.

        A slot crossing midnight is split into an evening part and a part on the
        next day, which is how the app's "extend to the next day" works. That
        next-day part is merged with the next day's slots unless that day is
        being replaced too.
        """
        parts = [part for weekday in weekdays for part in charging.split_slot(weekday, slot)]

        new_slots: dict[int, list[TimeSlot]] = {}
        for weekday, part in parts:
            existing = [] if replace and weekday in weekdays else self._schedule_day_slots(weekday)
            new_slots.setdefault(weekday, list(existing)).append(part)
        for slots in new_slots.values():
            try:
                validate_slots(slots)  # validate everything before writing anything
            except ChargingProfileError as err:
                if "conflicts" in str(err) and not replace:
                    raise ChargingProfileError(
                        f"{err}. Use 'Replace Schedule Slots' (or clear the day first) "
                        "to change an existing time slot"
                    ) from err
                raise
        await self.apply_schedule(new_slots)

    def schedule_day_slots(self, weekday: int) -> list[TimeSlot]:
        """Return the slots of one weekday's Eve Connect day profile."""
        return self._schedule_day_slots(weekday)

    async def apply_schedule(self, days: dict[int, list[TimeSlot]]) -> None:
        """Write new slot lists for several weekdays.

        Everything is validated before the first write, so an invalid change
        never leaves the schedule half-updated. Unchanged days are skipped.
        """
        for slots in days.values():
            validate_slots(slots)
        for weekday, slots in sorted(days.items()):
            if sorted(slots, key=lambda s: s.start) == self._schedule_day_slots(weekday):
                continue
            await self.set_schedule_day(weekday, slots, refresh=False)
        await self._refresh_after_profile_change()

    async def clear_schedule(self, weekdays: list[int] | None = None) -> None:
        """Remove the slots of the given weekdays (all days and the toggle if None)."""
        days = range(7) if weekdays is None else weekdays
        for weekday in days:
            await self.clear_charging_profile(PROFILE_IDS_SCHEDULE_DAYS[weekday])
        if weekdays is None:
            await self.clear_charging_profile(PROFILE_ID_APPLY_SCHEDULE)
        await self._refresh_after_profile_change()
    def _open_transaction_start(self, socket: str) -> tuple[datetime.datetime, float] | None:
        """Return (start, meter Wh) of an open transaction found in the log, if any.

        Used when a session is already running when tracking starts (e.g. after a
        restart), so the session energy and duration cover the whole session.
        """
        if not self.latest_tag:
            return None
        start_date = self.latest_tag.get((socket, "start", "date"))
        stop_date = self.latest_tag.get((socket, "stop", "date"))
        start_kwh_raw = self.latest_tag.get((socket, "start", "kWh"))
        if not isinstance(start_date, str) or start_kwh_raw is None:
            return None
        try:
            start_kwh = float(start_kwh_raw)
            start = datetime.datetime.strptime(start_date, "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return None
        if stop_date and stop_date >= start_date:
            return None  # the last transaction already ended
        # The wallbox logs its transactions in UTC
        return start.replace(tzinfo=datetime.UTC), start_kwh * 1000

    async def _post(
        self,
        cmd: str,
        payload: dict[str, Any] | None = None,
        allowed_login: bool = True,
    ) -> Any | None:
        """Send a POST request to the API."""
        if self.keep_logout:
            return None

        # If not logged in, authenticate first (e.g., after value updates close connection)
        if not self.logged_in and allowed_login:
            _LOGGER.debug("[%s] Not logged in, authenticating before POST", self.log_id)
            await self.login()
            # If login failed, don't attempt the request
            if not self.logged_in:
                _LOGGER.debug("[%s] Login failed - skipping POST request", self.log_id)
                return None

        needs_auth = False
        async with self._lock:
            try:
                # Debug: Log connector state before request
                connector = getattr(self._session, "connector", None)
                if connector:
                    _LOGGER.debug(
                        "[%s] POST request - connector open=%s, limit=%s, limit_per_host=%s",
                        self.log_id,
                        not connector.closed,
                        connector.limit,
                        connector.limit_per_host,
                    )

                async with self._session.post(
                    url=self.__get_url(cmd),
                    json=payload,
                    headers=self._auth_headers(POST_HEADER_JSON),
                    timeout=ClientTimeout(total=DEFAULT_TIMEOUT),
                    ssl=self.ssl,
                ) as response:
                    if response.status == 401 and allowed_login:
                        self.logged_in = False
                        _LOGGER.warning(
                            "[%s] POST returned 401 Unauthorized - connection may have been closed by wallbox",
                            self.log_id,
                        )
                        needs_auth = True
                    else:
                        response.raise_for_status()
                        # Process response inside context manager
                        try:
                            result = await response.json(content_type=None)
                            return result
                        except json.JSONDecodeError as e:
                            # skip tailing comma error from alfen (known API issue with malformed JSON)
                            if e.msg == "trailing comma is not allowed":
                                _LOGGER.debug(
                                    "[%s] Ignoring malformed JSON response (trailing comma) - request succeeded",
                                    self.log_id,
                                )
                                return None
                            _LOGGER.error(
                                "[%s] JSONDecodeError error on POST %s",
                                self.log_id,
                                str(e),
                            )
                            raise
            except TimeoutError:
                _LOGGER.warning("[%s] Timeout on POST", self.log_id)
                return None
            except Exception as e:  # pylint: disable=broad-except
                if not allowed_login:
                    _LOGGER.error(
                        "[%s] Unexpected error on POST: %s",
                        self.log_id,
                        self._sanitize_exception(e),
                    )
                return None

        # After lock is released, handle reauth if needed
        if needs_auth:
            await self.login()
            # Only retry if login succeeded
            if self.logged_in:
                return await self._post(cmd, payload, False)
            else:
                _LOGGER.debug("[%s] Re-authentication failed - skipping retry", self.log_id)
                return None

        return None

    async def _get(
        self, url: str, allowed_login: bool = True, json_decode: bool = True
    ) -> Any | None:
        """Send a GET request to the API."""
        if self.keep_logout:
            return None

        # If not logged in, authenticate first (e.g., after value updates close connection)
        if not self.logged_in and allowed_login:
            _LOGGER.debug("[%s] Not logged in, authenticating before GET", self.log_id)
            await self.login()
            # If login failed, don't attempt the request
            if not self.logged_in:
                _LOGGER.debug("[%s] Login failed - skipping GET request", self.log_id)
                return None

        needs_auth = False
        async with self._lock:
            try:
                # Debug: Log connector state before request
                connector = getattr(self._session, "connector", None)
                if connector:
                    # Extract path from full URL (remove scheme and host)
                    # e.g., https://charger.local/api/prop?cat=generic&offset=0 -> /api/prop?cat=generic&offset=0
                    url_path = url
                    if "://" in url:
                        url_path = (
                            "/" + url.split("://", 1)[1].split("/", 1)[1]
                            if "/" in url.split("://", 1)[1]
                            else url
                        )

                    _LOGGER.debug(
                        "[%s] GET request %s - connector open=%s, limit=%s, limit_per_host=%s",
                        self.log_id,
                        url_path,
                        not connector.closed,
                        connector.limit,
                        connector.limit_per_host,
                    )

                async with self._session.get(
                    url,
                    headers=self._auth_headers(),
                    timeout=ClientTimeout(total=DEFAULT_TIMEOUT),
                    ssl=self.ssl,
                ) as response:
                    if response.status == 401 and allowed_login:
                        self.logged_in = False
                        _LOGGER.warning(
                            "[%s] GET returned 401 Unauthorized - connection may have been closed by wallbox",
                            self.log_id,
                        )
                        needs_auth = True
                    else:
                        response.raise_for_status()
                        # Process response inside context manager
                        if json_decode:
                            result = await response.json(content_type=None)
                        else:
                            result = await response.text()
                        return result
            except TimeoutError:
                _LOGGER.warning("[%s] Timeout on GET", self.log_id)
                return None
            except Exception as e:  # pylint: disable=broad-except
                if not allowed_login:
                    _LOGGER.error(
                        "[%s] Unexpected error on GET: %s",
                        self.log_id,
                        self._sanitize_exception(e),
                    )
                return None

        # After lock is released, handle reauth if needed
        if needs_auth:
            await self.login()
            # Only retry if login succeeded
            if self.logged_in:
                return await self._get(url=url, allowed_login=False, json_decode=json_decode)
            _LOGGER.debug("[%s] Re-authentication failed - skipping retry", self.log_id)
            return None

        return None

    def _check_login_rate_limit(self) -> bool:
        """Check if login attempts are within rate limit.

        Returns:
            True if login is allowed, False if rate limited

        """
        current_time = time.time()
        if current_time < self._login_retry_after:
            _LOGGER.debug(
                "[%s] Login deferred for another %.0fs after previous failure",
                self.log_id,
                self._login_retry_after - current_time,
            )
            return False

        # Remove old attempts outside the window
        self._login_attempts = [
            t for t in self._login_attempts if current_time - t < LOGIN_RATE_LIMIT_WINDOW
        ]
        # Check if we've exceeded the limit
        if len(self._login_attempts) >= LOGIN_RATE_LIMIT_MAX_ATTEMPTS:
            _LOGGER.warning(
                "[%s] Login rate limited: %d attempts in %ds window",
                self.log_id,
                len(self._login_attempts),
                LOGIN_RATE_LIMIT_WINDOW,
            )
            self._login_retry_after = current_time + LOGIN_FAILURE_BACKOFF
            return False
        return True

    def _record_login_attempt(self) -> None:
        """Record a login attempt for rate limiting."""
        self._login_attempts.append(time.time())

    @staticmethod
    def _sanitize_exception(exc: Exception) -> str:
        """Sanitize exception message to avoid leaking sensitive information.

        Args:
            exc: The exception to sanitize

        Returns:
            A sanitized error message safe for logging

        """
        # Get exception type and message
        exc_type = type(exc).__name__
        exc_msg = str(exc)

        # Remove potential file paths (Unix and Windows)
        exc_msg = re.sub(r"(/[^\s:]+)+", "<path>", exc_msg)
        exc_msg = re.sub(r"([A-Za-z]:\\[^\s:]+)+", "<path>", exc_msg)

        # Remove IP addresses (but keep hostname references generic)
        exc_msg = re.sub(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", "<ip>", exc_msg)

        # Remove potential credentials or tokens (long alphanumeric strings)
        exc_msg = re.sub(r"\b[A-Za-z0-9]{32,}\b", "<redacted>", exc_msg)

        # Truncate if too long
        if len(exc_msg) > 200:
            exc_msg = exc_msg[:200] + "..."

        return f"{exc_type}: {exc_msg}"

    def _validate_api_param(self, api_param: str) -> bool:
        """Validate API parameter ID format.

        Args:
            api_param: The API parameter ID to validate

        Returns:
            True if valid, False otherwise

        """
        if not api_param or not isinstance(api_param, str):
            return False
        # API params should be alphanumeric with underscores (e.g., "2129_0")
        return bool(API_PARAM_PATTERN.match(api_param))

    def _sanitize_tag_for_logging(self) -> dict[str, Any]:
        """Create a sanitized version of latest_tag for safe logging.

        Returns:
            A dict with RFID tags hashed for privacy

        """
        if self.latest_tag is None:
            return {}

        sanitized = {}
        for key, value in self.latest_tag.items():
            key_str = str(key)
            # Hash actual RFID tag values (key[2] == "tag")
            if isinstance(key, tuple) and len(key) >= 3 and key[2] == "tag":
                if value and value not in (None, "No Tag", ""):
                    # Create short hash for identification
                    hash_val = hashlib.sha256(str(value).encode()).hexdigest()[:8]
                    sanitized[key_str] = f"<tag:{hash_val}>"
                else:
                    sanitized[key_str] = value
            else:
                sanitized[key_str] = value
        return sanitized

    def _validate_properties_response(self, response: Any) -> bool:
        """Validate the structure of a properties API response.

        Args:
            response: The API response to validate

        Returns:
            True if valid structure, False otherwise

        """
        if not isinstance(response, dict):
            return False

        # Check required keys
        if PROPERTIES not in response or TOTAL not in response:
            return False

        # Validate PROPERTIES is a list
        if not isinstance(response[PROPERTIES], list):
            return False

        # Validate TOTAL is an integer
        if not isinstance(response[TOTAL], int):
            return False

        # Validate each property has required structure
        for prop in response[PROPERTIES]:
            if not isinstance(prop, dict):
                return False
            if ID not in prop:
                return False

        return True

    def _auth_headers(self, base: dict[str, str] | None = None) -> dict[str, str]:
        """Build request headers, adding the Bearer token if we have one."""
        headers = dict(base) if base else {}
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    async def login(self):
        """Login to the API."""
        self.keep_logout = False

        # Check rate limiting before attempting login
        if not self._check_login_rate_limit():
            _LOGGER.debug("[%s] Login postponed by retry limiter", self.log_id)
            return

        # Check if session/connector needs recreation (e.g., after logout)
        if self._session.closed or (
            hasattr(self._session, "connector")
            and self._session.connector
            and self._session.connector.closed
        ):
            _LOGGER.debug(
                "[%s] Session or connector is closed, recreating before login",
                self.log_id,
            )
            if self._session_recreate_callback:
                await self._session_recreate_callback()
            else:
                _LOGGER.warning(
                    "[%s] Session is closed but no recreation callback available",
                    self.log_id,
                )

        try:
            _LOGGER.debug("[%s] Attempting login for user %s", self.log_id, self.username)

            # Capture response headers to understand authentication mechanism
            response = None
            async with self._lock:
                try:
                    async with self._session.post(
                        url=self.__get_url(LOGIN),
                        json={
                            PARAM_USERNAME: self.username,
                            PARAM_PASSWORD: self.password,
                            # Use friendly name (truncated to 32 chars) as session display name
                            PARAM_DISPLAY_NAME: self.name[:32] if self.name else "HomeAssistant",
                        },
                        headers=POST_HEADER_JSON,
                        timeout=ClientTimeout(total=DEFAULT_TIMEOUT),
                        ssl=self.ssl,
                    ) as http_response:
                        _LOGGER.debug(
                            "[%s] Login response status: %d",
                            self.log_id,
                            http_response.status,
                        )

                        # Log headers for debugging (convert to dict safely)
                        try:
                            headers_dict = dict(http_response.headers)
                            _LOGGER.debug(
                                "[%s] Login response headers: %s",
                                self.log_id,
                                headers_dict,
                            )
                        except Exception:
                            _LOGGER.debug("[%s] Could not log response headers", self.log_id)

                        http_response.raise_for_status()
                        try:
                            response = await http_response.json(content_type=None)
                        except Exception:
                            response = None
                except Exception as e:
                    _LOGGER.debug(
                        "[%s] Login request failed: %s",
                        self.log_id,
                        self._sanitize_exception(e),
                    )
                    # Don't set logged_in = True if login failed
                    raise

            # Only set logged_in = True if we got here without exception
            self.logged_in = True
            self._login_retry_after = 0.0
            self._login_attempts.clear()
            self.last_updated = datetime.datetime.now()

            if response is None:
                _LOGGER.debug(
                    "[%s] Login successful (no response body or malformed JSON)",
                    self.log_id,
                )
            else:
                _LOGGER.debug("[%s] Login successful: %s", self.log_id, response)
                if isinstance(response, dict) and "access" in response:
                    self._access_token = response["access"]
                    _LOGGER.debug(
                        "[%s] Stored JWT access token from login response", self.log_id
                    )
        except Exception as e:  # pylint: disable=broad-except
            _LOGGER.error(
                "[%s] Unexpected error on LOGIN: %s",
                self.log_id,
                self._sanitize_exception(e),
            )
            # Only failed logins count towards the rate limit: logging in again
            # after the wallbox closed the connection is normal behaviour.
            self._record_login_attempt()
            # Ensure logged_in stays False on error
            self.logged_in = False
            self._login_retry_after = time.time() + LOGIN_FAILURE_BACKOFF
            return

    async def logout(self):
        """Logout from the API."""
        self.keep_logout = True

        try:
            response = await self._post(cmd=LOGOUT, allowed_login=False)
            self.logged_in = False
            self._access_token = None
            self.last_updated = datetime.datetime.now()

            if response is None:
                _LOGGER.debug(
                    "[%s] Logout successful (no response body or malformed JSON)",
                    self.log_id,
                )
            else:
                _LOGGER.debug("[%s] Logout successful: %s", self.log_id, response)

            # Close the TCP connection after logout (connection-based auth)
            # This ensures the wallbox knows we've disconnected and allows other clients to connect
            if hasattr(self._session, "connector") and self._session.connector:
                # Close all connections in the connector (should only be 1)
                await self._session.connector.close()
                _LOGGER.debug("[%s] Closed TCP connection after logout", self.log_id)

        except Exception as e:  # pylint: disable=broad-except
            _LOGGER.error(
                "[%s] Unexpected error on LOGOUT: %s",
                self.log_id,
                self._sanitize_exception(e),
            )
            return

    async def _update_value(
        self, api_param: str, value: Any, allowed_login: bool = True
    ) -> bool | None:
        """Update a value on the API.

        Returns:
            True if the wallbox accepted the value, False if the wallbox rejected
            it permanently (the queued value is then dropped instead of retried)
            and None if the update failed temporarily and should be retried.

        """
        if self.keep_logout:
            return None

        needs_auth = False
        async with self._lock:
            try:
                async with self._session.post(
                    url=self.__get_url(PROP),
                    json={api_param: {ID: api_param, VALUE: str(value)}},
                    headers=self._auth_headers(POST_HEADER_JSON),
                    timeout=ClientTimeout(total=DEFAULT_TIMEOUT),
                    ssl=self.ssl,
                ) as response:
                    if response.status == 401 and allowed_login:
                        self.logged_in = False
                        _LOGGER.debug(
                            "[%s] POST(Update) with login - will retry after lock release",
                            self.log_id,
                        )
                        needs_auth = True
                    elif response.status in REJECTED_VALUE_STATUSES:
                        # The wallbox refuses this value, so retrying it is pointless
                        _LOGGER.error(
                            "[%s] Wallbox rejected %s = %s with HTTP %d, not retrying",
                            self.log_id,
                            api_param,
                            value,
                            response.status,
                        )
                        return False
                    else:
                        response.raise_for_status()
                        # Note: Wallbox may close connection after value updates
                        # Next request will get 401 and automatically re-authenticate
                        # Return True to indicate success
                        return True
            except TimeoutError:
                _LOGGER.warning("[%s] Timeout on UPDATE VALUE", self.log_id)
                return None
            except Exception as e:  # pylint: disable=broad-except
                if not allowed_login:
                    _LOGGER.error(
                        "[%s] Unexpected error on UPDATE VALUE: %s",
                        self.log_id,
                        self._sanitize_exception(e),
                    )
                return None

        # After lock is released, handle reauth if needed
        if needs_auth:
            await self.login()
            return await self._update_value(api_param, value, False)

        return None

    async def _get_value(self, api_param: str) -> None:
        """Get a value from the API."""
        # Validate API parameter format
        if not self._validate_api_param(api_param):
            _LOGGER.warning(
                "[%s] Invalid API parameter format: %s",
                self.log_id,
                api_param[:50] if api_param else "None",
            )
            return

        # Use urlencode for safe URL construction
        query = urlencode({ID: api_param})
        cmd = f"{PROP}?{query}"
        response = await self._get(url=self.__get_url(cmd))
        # _LOGGER.debug("Status Response %s: %s", cmd, str(response))

        if response is not None:
            for resp in response[PROPERTIES]:
                if resp[ID] in self.properties:
                    self.properties[str(resp[ID])] = resp

    async def _get_all_properties_value(self, category: str) -> list[dict[str, Any]]:
        """Get all properties from the API."""
        properties: list[dict[str, Any]] = []
        tx_start = datetime.datetime.now()
        nextRequest = True
        offset = 0
        attempt = 0

        while nextRequest:
            attempt += 1
            # Use urlencode for safe URL construction
            query = urlencode({CAT: category, OFFSET: offset})
            cmd = f"{PROP}?{query}"
            response = await self._get(url=self.__get_url(cmd))

            if response is not None:
                attempt = 0
                # if response is a string, convert it to json
                if isinstance(response, str):
                    try:
                        response = json.loads(response)
                    except json.JSONDecodeError:
                        _LOGGER.error(
                            "[%s] Failed to parse JSON response for category %s",
                            self.log_id,
                            category,
                        )
                        break

                # Validate response structure using comprehensive validation
                if not self._validate_properties_response(response):
                    _LOGGER.warning(
                        "[%s] Invalid response structure for category %s",
                        self.log_id,
                        category,
                    )
                    break

                # merge the properties with response properties
                properties.extend(response[PROPERTIES])
                self._remember_wallbox_clock(response[PROPERTIES])
                nextRequest = response[TOTAL] > (offset + len(response[PROPERTIES]))
                offset += len(response[PROPERTIES])
            elif attempt >= 3:
                # This only possible in case of series of timeouts or unknown exceptions in self._get()
                # It's better to break completely, otherwise we can provide partial data in self.properties.
                _LOGGER.warning(
                    "[%s] Failed to fetch %s after %d attempts, returning partial data",
                    self.log_id,
                    category,
                    attempt,
                )
                break
            else:
                # Brief backoff before retry
                await asyncio.sleep(2)

        runtime = (datetime.datetime.now() - tx_start).total_seconds()
        if properties:
            # Log at INFO level if category fetch is slow (>5s), otherwise DEBUG
            if runtime > 5:
                _LOGGER.info(
                    "[%s] Fetched %d properties from %s in %.2fs (SLOW)",
                    self.log_id,
                    len(properties),
                    category,
                    runtime,
                )
            else:
                _LOGGER.debug(
                    "[%s] Fetched %d properties from %s in %.2fs",
                    self.log_id,
                    len(properties),
                    category,
                    runtime,
                )
        else:
            _LOGGER.warning(
                "[%s] No properties fetched from %s (took %.2fs)",
                self.log_id,
                category,
                runtime,
            )

        return properties

    async def reboot_wallbox(self):
        """Reboot the wallbox."""
        response = await self._post(cmd=CMD, payload={PARAM_COMMAND: COMMAND_REBOOT})
        _LOGGER.debug("[%s] Reboot response %s", self.log_id, str(response))

    async def clear_transactions(self):
        """Clear the transactions."""
        response = await self._post(cmd=CMD, payload={PARAM_COMMAND: COMMAND_CLEAR_TRANSACTIONS})
        _LOGGER.debug("[%s] Clear Transactions response %s", self.log_id, str(response))

    async def send_command(self, command: dict[str, Any]) -> None:
        """Run a command."""
        response = await self._post(cmd=CMD, payload=command)
        _LOGGER.debug("[%s] Run Command response %s", self.log_id, str(response))

    async def _fetch_log(self, log_offset: int) -> bool | None:
        """Fetch one page of the log into latest_logs."""
        # Validate and cap offset to prevent unbounded values
        if not isinstance(log_offset, int) or log_offset < 0:
            log_offset = 0
        log_offset = min(log_offset, 100000)

        # Use urlencode for safe URL construction
        query = urlencode({OFFSET: log_offset})
        response = await self._get(
            url=self.__get_url(f"log?{query}"),
            json_decode=False,
        )
        if response is None:
            return None

        self.latest_logs = [line for line in response.splitlines() if line]
        return True

    async def _get_log(self) -> None:
        """Read the log back to where the previous read ended.

        The offset counts lines back from the newest one and every response holds
        a fixed number of lines, oldest first. Every page is processed right away,
        so the newest lines are not lost when a later page is slow or times out.
        """
        log_offset = 0
        newest = self.latest_log_time
        newer_line: list[str] = []

        while log_offset < MAX_LOG_LINES:
            if not await self._fetch_log(log_offset):
                return  # failed: read the same part again next time
            lines = self.latest_logs
            # Include the line after this page, it can be the rest of the last line
            self._process_log_lines(lines + newer_line)

            times = [match["time"] for line in lines if (match := LOG_LINE_PATTERN.match(line))]
            if not times:
                break
            newest = max(newest, *times)
            if min(times) <= self.latest_log_time:
                break
            log_offset += len(lines)
            newer_line = lines[:1]

        self.latest_log_time = newest

    def _process_log_lines(self, lines: list[str]) -> None:
        """Update the tag per socket from consecutive log lines, oldest first."""
        if self.latest_tag is None:
            self.latest_tag = {}

        # Long messages continue on a next line with the same time and source
        entries: list[tuple[str, str, str]] = []
        for line in lines:
            if not (match := LOG_LINE_PATTERN.match(line)):
                continue
            log_time, source, message = match["time"], match["source"], match["message"]
            if entries and entries[-1][:2] == (log_time, source) and "Socket #" not in message:
                message = entries.pop()[2] + message
            entries.append((log_time, source, message))

        # Newest first, so that it wins from another event at the same time
        for log_time, _, message in reversed(entries):
            socket_match = SOCKET_PATTERN.search(message)
            if not socket_match:
                continue
            socket = "socket " + socket_match.group(1)

            if SESSION_END_PATTERN.search(message):
                self._set_tag(socket, log_time, "No Tag")
            elif any(
                event in message
                for event in (
                    "EV_CONNECTED_AUTHORIZED",
                    "CHARGING_POWER_ON",
                    "CABLE_CONNECTED",
                )
            ) and (tag_match := TAG_PATTERN.search(message)):
                tag = tag_match.group(1)
                self._set_tag(socket, log_time, "No Tag" if tag == "none" else tag)

    def _set_tag(self, socket: str, event_time: str, tag: str) -> None:
        """Set the tag of a socket, unless a more recent event did so already."""
        if self.latest_tag is None:
            self.latest_tag = {}
        event_time = event_time.replace(" ", "T")
        if event_time > self.latest_tag.get((socket, "start", "tagtime"), ""):
            self.latest_tag[socket, "start", "tagtime"] = event_time
            self.latest_tag[socket, "start", "tag"] = tag

    async def _get_transaction(self) -> None:
        """Get transaction data."""
        _LOGGER.debug("[%s] Get Transaction", self.log_id)
        offset = self.transaction_offset
        transactionLoop = True
        counter = 0
        unknownLine = 0
        highest_offset = -1
        stalled_pages = 0
        while transactionLoop:
            if not isinstance(offset, int) or offset < 0:
                offset = 0

            # The offset is a transaction line ID, which keeps growing over the
            # lifetime of the wallbox. It must not be capped: that would request
            # the same page forever once the IDs pass the cap. Stop when the
            # pages no longer bring anything new instead.
            if offset > highest_offset:
                highest_offset = offset
                stalled_pages = 0
            else:
                stalled_pages += 1
                if stalled_pages >= MAX_STALLED_TRANSACTION_PAGES:
                    break

            # Use urlencode for safe URL construction
            query = urlencode({OFFSET: offset})
            response = await self._get(
                url=self.__get_url(f"transactions?{query}"),
                json_decode=False,
            )
            if response is None:
                # The request failed, so the end of the history was not reached
                return

            # _LOGGER.debug(response)
            # split this text into lines with \n
            lines = str(response).splitlines()

            # if the lines are empty, break the loop
            if not lines or not response:
                transactionLoop = False
                break

            for line in lines:
                # _LOGGER.debug("Line: %s", line)
                if not line:
                    transactionLoop = False
                    break

                try:
                    if "version" in line:
                        # _LOGGER.debug("Version line" + line)
                        line = line.split(":2,", 2)[1]

                    splitline = line.split(" ")

                    tid_str = ""
                    if "txstart" in line:
                        # _LOGGER.debug("start line: " + line)
                        tid_str = line.split(":", 2)[0].split("_", 2)[0]

                        tid_str = splitline[0].split("_", 2)[0]
                        socket = splitline[3] + " " + splitline[4].split(",", 2)[0]

                        date = splitline[5] + " " + splitline[6]
                        kWh = splitline[7].split("kWh", 2)[0]
                        tag = splitline[8]

                        # 3: transaction id
                        # 9: 1
                        # 10: y

                        if self.latest_tag is None:
                            self.latest_tag = {}
                        self._set_tag(socket, date, tag)
                        self.latest_tag[socket, "start", "date"] = date
                        self.latest_tag[socket, "start", "kWh"] = kWh

                    elif "txstop" in line:
                        # _LOGGER.debug("stop line: " + line)

                        tid_str = splitline[0].split("_", 2)[0]
                        socket = splitline[3] + " " + splitline[4].split(",", 2)[0]

                        date = splitline[5] + " " + splitline[6]
                        kWh = splitline[7].split("kWh", 2)[0]
                        tag = splitline[8]

                        # 2: transaction id
                        # 9: y

                        if self.latest_tag is None:
                            self.latest_tag = {}
                        self.latest_tag[socket, "stop", "tag"] = tag
                        self.latest_tag[socket, "stop", "date"] = date
                        self.latest_tag[socket, "stop", "kWh"] = kWh

                        # store the latest start kwh and date
                        for key in list(self.latest_tag):
                            if key[0] == socket and key[1] == "start" and key[2] == "kWh":
                                self.latest_tag[socket, "last_start", "kWh"] = self.latest_tag[
                                    socket, "start", "kWh"
                                ]
                            if key[0] == socket and key[1] == "start" and key[2] == "date":
                                self.latest_tag[socket, "last_start", "date"] = self.latest_tag[
                                    socket, "start", "date"
                                ]

                    elif "mv" in line:
                        # _LOGGER.debug("mv line: " + line)
                        tid_str = splitline[0].split("_", 2)[0]
                        socket = splitline[1] + " " + splitline[2].split(",", 2)[0]
                        date = splitline[3] + " " + splitline[4]
                        kWh = splitline[5]

                        if self.latest_tag is None:
                            self.latest_tag = {}
                        self.latest_tag[socket, "mv", "date"] = date
                        self.latest_tag[socket, "mv", "kWh"] = kWh

                        # _LOGGER.debug(self.latest_tag)

                    elif "dto" in line:
                        # get the value from begin till _dto
                        tid = int(splitline[0].split("_", 2)[0])
                        if tid > offset:
                            offset = tid
                            continue
                        offset = offset + 1
                        continue
                    elif "0_Empty" in line:
                        # break if the transaction is empty
                        transactionLoop = False
                        break
                    else:
                        # _LOGGER.debug("[%s] Unknown line: %s", self.log_id, str(line))
                        offset = offset + 1
                        unknownLine += 1
                        if unknownLine > 2:
                            transactionLoop = False
                        continue
                except IndexError:
                    break

                # check if tid_str is integer
                try:
                    offset = int(tid_str)
                    if self.transaction_offset == offset:
                        counter += 1
                    else:
                        self.transaction_offset = offset
                        counter = 0

                    if counter == 2:
                        _LOGGER.debug(
                            "[%s] Transaction tags: %s",
                            self.log_id,
                            self._sanitize_tag_for_logging(),
                        )
                        transactionLoop = False
                        break
                except ValueError:
                    continue

                # check if last line is reached
                if line == lines[-1]:
                    break

        self.transactions_loaded = True

    async def async_request(
        self, method: str, cmd: str, json_data: dict[str, Any] | None = None
    ) -> Any | None:
        """Send a request to the API."""
        try:
            return await self.request(method, cmd, json_data)
        except Exception as e:  # pylint: disable=broad-except
            _LOGGER.error(
                "[%s] Unexpected error async request: %s",
                self.log_id,
                self._sanitize_exception(e),
            )
            return None

    async def request(self, method: str, cmd: str, json_data: dict[str, Any] | None = None) -> Any:
        """Send a request to the API."""
        if method == METHOD_GET:
            response = await self._get(url=self.__get_url(cmd))
        else:  # METHOD_POST
            response = await self._post(cmd=cmd, payload=json_data)

        _LOGGER.debug("[%s] Request response %s", self.log_id, str(response))
        return response

    async def set_value(self, api_param: str, value: Any) -> None:
        """Set a value on the API.

        Note: This queues the value and triggers an immediate coordinator update.
        Check logs for "Failed to update" warnings if updates are not applied.
        """
        # Use lock to prevent race conditions when modifying update_values
        async with self._update_values_lock:
            # check if the api_param is already in the update_values, update the value
            if api_param in self.update_values:
                self.update_values[api_param]["value"] = value
                _LOGGER.debug(
                    "[%s] Updated queued value for %s to %s (triggering immediate update)",
                    self.log_id,
                    api_param,
                    value,
                )
            else:
                self.update_values[api_param] = {"api_param": api_param, "value": value}
                _LOGGER.debug(
                    "[%s] Queued value update for %s to %s (triggering immediate update)",
                    self.log_id,
                    api_param,
                    value,
                )

        # Trigger immediate coordinator update to process the queued value
        if self._value_updated_callback:
            _LOGGER.debug(
                "[%s] Triggering immediate coordinator update for queued value",
                self.log_id,
            )
            # Schedule callback as a task to avoid blocking
            task = asyncio.create_task(self._value_updated_callback())
            # Add done callback to log any errors
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    async def get_value(self, api_param: str) -> None:
        """Get a value from the API."""
        return await self._get_value(api_param)

    async def set_current_limit(self, limit: int) -> None:
        """Set the current limit."""
        _LOGGER.debug("[%s] Set current limit %sA", self.log_id, str(limit))
        if limit > 32 or limit < 1:
            return
        await self.set_value("2129_0", limit)

    async def set_rfid_auth_mode(self, enabled: bool) -> None:
        """Set the RFID Auth Mode."""
        _LOGGER.debug("[%s] Set RFID Auth Mode %s", self.log_id, str(enabled))

        value = 2 if enabled else 0
        await self.set_value("2126_0", value)

    async def set_current_phase(self, phase: str) -> None:
        """Set the current phase."""
        _LOGGER.debug("[%s] Set current phase %s", self.log_id, str(phase))
        if phase not in ("L1", "L2", "L3"):
            return
        await self.set_value("2069_0", phase)

    async def set_phase_switching(self, enabled: bool) -> None:
        """Set the phase switching."""
        _LOGGER.debug("[%s] Set Phase Switching %s", self.log_id, str(enabled))

        value = 1 if enabled else 0
        await self.set_value("2185_0", value)

    async def set_green_share(self, value: int) -> None:
        """Set the green share."""
        _LOGGER.debug("[%s] Set green share value %s", self.log_id, str(value))
        if value < 0 or value > 100:
            return
        await self.set_value("3280_2", value)

    async def set_comfort_power(self, value: int) -> None:
        """Set the comfort power."""
        _LOGGER.debug("[%s] Set Comfort Level %sW", self.log_id, str(value))
        if value < 1400 or value > 5000:
            return
        await self.set_value("3280_3", value)

    def __get_url(self, action) -> str:
        """Get the URL for the API."""
        return f"https://{self.host}/api/{action}"


def validate_slots(slots: list[TimeSlot]) -> None:
    """Validate the time slots of one day.

    Raises ChargingProfileError for invalid, overlapping or too many slots.
    """
    if len(slots) > MAX_TIMESLOTS_PER_DAY:
        raise ChargingProfileError(f"A day can have at most {MAX_TIMESLOTS_PER_DAY} time slots")
    ordered = sorted(slots, key=lambda slot: slot.start)
    for slot in ordered:
        if not 0 <= slot.start < slot.end <= charging.SECONDS_PER_DAY:
            raise ChargingProfileError(
                f"Invalid time slot {charging.seconds_to_hhmm(slot.start)}-"
                f"{charging.seconds_to_hhmm(slot.end)}"
            )
        if slot.amps <= 0:
            raise ChargingProfileError("A time slot needs a power above 0")
    for previous, current in pairwise(ordered):
        if previous.overlaps(current):
            raise ChargingProfileError(
                f"Time slot {charging.seconds_to_hhmm(current.start)}-"
                f"{charging.seconds_to_hhmm(current.end)} conflicts with "
                f"{charging.seconds_to_hhmm(previous.start)}-"
                f"{charging.seconds_to_hhmm(previous.end)}"
            )


class AlfenDeviceInfo:
    """Representation of a Alfen device info."""

    def __init__(self, response: dict[str, Any]) -> None:
        """Initialize the Alfen device info."""
        self.identity = response["Identity"]
        self.firmware_version = response["FWVersion"]
        self.model_id = response["Model"]

        self.model = ALFEN_PRODUCT_MAP.get(self.model_id, self.model_id)
        self.object_id = response["ObjectId"]
        self.type = response["Type"]
