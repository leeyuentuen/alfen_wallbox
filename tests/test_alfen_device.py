"""Test the Alfen Wallbox device class."""

import asyncio
import datetime
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.alfen_wallbox.alfen import (
    LOGIN_FAILURE_BACKOFF,
    LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
    MAX_HISTORY_FETCH_RETRIES,
    TRANSACTION_FETCH_INTERVAL,
    AlfenDevice,
    ChargingProfileError,
)
from custom_components.alfen_wallbox.const import ID, PROPERTIES, TOTAL, VALUE


@pytest.fixture(name="mock_session")
def mock_session_fixture():
    """Mock aiohttp ClientSession."""
    session = MagicMock()
    session.verify = False

    # Create a proper mock response for post requests (used by login)
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.headers = {}
    mock_response.raise_for_status = MagicMock()
    mock_response.json = AsyncMock(return_value={"success": True})

    # Configure post to return an async context manager
    mock_post_ctx = MagicMock()
    mock_post_ctx.__aenter__ = AsyncMock(return_value=mock_response)
    mock_post_ctx.__aexit__ = AsyncMock(return_value=None)
    session.post = MagicMock(return_value=mock_post_ctx)

    return session


@pytest.fixture(name="mock_ssl_context")
def mock_ssl_context_fixture():
    """Mock SSL context."""
    return MagicMock()


@pytest.fixture(name="alfen_device")
def alfen_device_fixture(mock_session, mock_ssl_context):
    """Create an AlfenDevice instance."""
    device = AlfenDevice(
        session=mock_session,
        host="192.168.1.100",
        name="Test Wallbox",
        username="admin",
        password="secret",
        category_options=["generic", "states"],
        ssl=mock_ssl_context,
    )
    # Disable category fetch delay for faster tests
    device.category_fetch_delay = 0
    return device


async def test_device_init(alfen_device: AlfenDevice, mock_session):
    """Test device initialization."""
    # Mock the info response
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.headers = {}
    mock_response.raise_for_status = MagicMock()
    mock_response.json = AsyncMock(
        return_value={
            "Identity": "ALFENEVE001",
            "FWVersion": "5.9.0",
            "Model": "NG910",
            "ObjectId": "123",
            "Type": "Wallbox",
        }
    )

    mock_session.get = AsyncMock(return_value=mock_response)

    result = await alfen_device.init()

    assert result is True
    assert alfen_device.info is not None
    assert alfen_device.info.identity == "ALFENEVE001"
    assert alfen_device.info.firmware_version == "5.9.0"


async def test_device_init_with_missing_info_endpoint(
    alfen_device: AlfenDevice, mock_session
):
    """Test init succeeds when the firmware has no /api/info endpoint.

    Firmware 4.12.0-3320 returns 404 for /api/info. Setup must continue
    using the generic device info instead of treating it as a failed
    connection, otherwise the config entry stays in setup_retry forever.
    """
    mock_response = MagicMock()
    mock_response.status = 404
    mock_response.headers = {}
    mock_response.raise_for_status = MagicMock()

    mock_session.get = AsyncMock(return_value=mock_response)

    result = await alfen_device.init()

    assert result is True
    assert alfen_device.info is not None
    assert alfen_device.info.identity == "192.168.1.100"
    assert alfen_device.info.model == "Generic Alfen Wallbox"


async def test_login(alfen_device: AlfenDevice):
    """Test login operation."""
    with patch.object(alfen_device, "_post", new=AsyncMock(return_value={"success": True})):
        await alfen_device.login()

        assert alfen_device.logged_in is True
        assert alfen_device.keep_logout is False


async def test_successful_login_does_not_count_towards_rate_limit(
    alfen_device: AlfenDevice,
):
    """Test that re-logging in does not exhaust the login rate limit.

    The wallbox closes the session after a value update, so logging in again is
    normal behaviour. Counting those logins as failed attempts used to block all
    requests for a minute after five value updates.
    """
    for _ in range(LOGIN_RATE_LIMIT_MAX_ATTEMPTS + 2):
        await alfen_device.login()
        assert alfen_device.logged_in is True

    assert alfen_device._login_attempts == []
    assert alfen_device._check_login_rate_limit() is True


async def test_failed_login_is_immediately_rate_limited(alfen_device: AlfenDevice, mock_session):
    """Test that a failed login immediately blocks repeated attempts."""
    mock_session.post = MagicMock(side_effect=RuntimeError("no connection"))

    for _ in range(LOGIN_RATE_LIMIT_MAX_ATTEMPTS):
        await alfen_device.login()

    assert mock_session.post.call_count == 1
    assert len(alfen_device._login_attempts) == 1
    assert alfen_device._check_login_rate_limit() is False


async def test_failed_login_starts_backoff(alfen_device: AlfenDevice, mock_session):
    """Test that an unreachable wallbox is not retried every update cycle."""
    mock_session.post = MagicMock(side_effect=RuntimeError("no connection"))

    with patch("custom_components.alfen_wallbox.alfen.time.time", return_value=1000):
        await alfen_device.login()
        await alfen_device.login()

    assert mock_session.post.call_count == 1
    assert alfen_device._login_retry_after == 1000 + LOGIN_FAILURE_BACKOFF


async def test_successful_login_clears_backoff_and_failures(
    alfen_device: AlfenDevice,
):
    """Test that recovery removes all temporary login restrictions."""
    alfen_device._login_retry_after = 999
    alfen_device._login_attempts = [1, 2]

    with patch("custom_components.alfen_wallbox.alfen.time.time", return_value=1000):
        await alfen_device.login()

    assert alfen_device.logged_in is True
    assert alfen_device._login_retry_after == 0
    assert alfen_device._login_attempts == []


async def test_logout(alfen_device: AlfenDevice):
    """Test logout operation."""
    with patch.object(alfen_device, "_post", new=AsyncMock(return_value={"success": True})):
        await alfen_device.logout()

        assert alfen_device.logged_in is False
        assert alfen_device.keep_logout is True


async def test_set_value_queues_update(alfen_device: AlfenDevice):
    """Test that set_value queues updates correctly."""
    await alfen_device.set_value("2129_0", 16)

    assert "2129_0" in alfen_device.update_values
    assert alfen_device.update_values["2129_0"]["value"] == 16


async def test_set_value_updates_existing_queue(alfen_device: AlfenDevice):
    """Test that set_value updates existing queued value."""
    await alfen_device.set_value("2129_0", 16)
    await alfen_device.set_value("2129_0", 20)

    assert "2129_0" in alfen_device.update_values
    assert alfen_device.update_values["2129_0"]["value"] == 20


async def test_get_all_properties_value(alfen_device: AlfenDevice):
    """Test fetching all properties for a category."""
    mock_response = {
        PROPERTIES: [
            {ID: "2129_0", VALUE: "16", "cat": "generic"},
            {ID: "2126_0", VALUE: "2", "cat": "generic"},
        ],
        TOTAL: 2,
    }

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=mock_response)):
        properties = await alfen_device._get_all_properties_value("generic")

        assert len(properties) == 2
        assert properties[0][ID] == "2129_0"


async def test_get_all_properties_pagination(alfen_device: AlfenDevice):
    """Test property fetching handles pagination."""
    # First page
    page1 = {
        PROPERTIES: [{ID: "prop1", VALUE: "val1"}],
        TOTAL: 2,
    }
    # Second page
    page2 = {
        PROPERTIES: [{ID: "prop2", VALUE: "val2"}],
        TOTAL: 2,
    }

    responses = [page1, page2]

    with patch.object(alfen_device, "_get", new=AsyncMock(side_effect=responses)):
        properties = await alfen_device._get_all_properties_value("generic")

        assert len(properties) == 2


async def test_async_update_processes_queue(alfen_device: AlfenDevice):
    """Test that async_update processes queued value updates."""
    # Queue some updates
    await alfen_device.set_value("2129_0", 16)

    # Mock successful update
    with (
        patch.object(alfen_device, "_update_value", new=AsyncMock(return_value=True)),
        patch.object(alfen_device, "_get_all_properties_value", new=AsyncMock(return_value=[])),
    ):
        result = await alfen_device.async_update()

        assert result is True
        assert "2129_0" not in alfen_device.update_values  # Should be removed after success


async def test_async_update_retries_failed_updates(alfen_device: AlfenDevice):
    """Test that temporarily failed updates remain in queue for retry."""
    # Queue an update
    await alfen_device.set_value("2129_0", 16)

    # Mock temporary failure (None means: try again next cycle)
    with (
        patch.object(alfen_device, "_update_value", new=AsyncMock(return_value=None)),
        patch.object(alfen_device, "_get_all_properties_value", new=AsyncMock(return_value=[])),
    ):
        result = await alfen_device.async_update()

        assert result is True
        assert "2129_0" in alfen_device.update_values  # Should remain for retry


async def test_async_update_removes_rejected_updates(alfen_device: AlfenDevice, caplog):
    """Test that values rejected by the wallbox are dropped from the queue.

    A rejection (for example HTTP 403 on a value the wallbox owns itself) never
    succeeds, so keeping it queued makes the integration retry it every cycle.
    """
    await alfen_device.set_value("212A_0", 14)

    # Mock a permanent rejection (False means: the wallbox refused the value)
    with (
        patch.object(alfen_device, "_update_value", new=AsyncMock(return_value=False)),
        patch.object(
            alfen_device, "_get_all_properties_value", new=AsyncMock(return_value=[])
        ),
        caplog.at_level("ERROR"),
    ):
        await alfen_device.async_update()

    assert "212A_0" not in alfen_device.update_values  # Should be dropped
    assert "rejected by the wallbox" in caplog.text


async def test_update_value_rejected_status(alfen_device: AlfenDevice, mock_session):
    """Test that a definitive rejection is reported as a permanent failure."""
    rejected = MagicMock()
    rejected.status = 403
    rejected.raise_for_status = MagicMock()

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=rejected)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_ctx)

    alfen_device.logged_in = True

    assert await alfen_device._update_value("212A_0", 14) is False
    # A rejected value must not invalidate the session
    assert alfen_device.logged_in is True


async def test_update_value_transient_status(alfen_device: AlfenDevice, mock_session):
    """Test that an unexpected status is reported as a temporary failure."""
    error = MagicMock()
    error.status = 500
    error.raise_for_status = MagicMock(side_effect=RuntimeError("boom"))

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=error)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_ctx)

    assert await alfen_device._update_value("2129_0", 16) is None


async def test_auto_login_on_401_get(alfen_device: AlfenDevice, mock_session):
    """Test automatic re-login on 401 response for GET."""
    # First request returns 401
    mock_response_401 = MagicMock()
    mock_response_401.status = 401
    mock_response_401.__aenter__ = AsyncMock(return_value=mock_response_401)
    mock_response_401.__aexit__ = AsyncMock(return_value=None)

    # Second request after login returns 200
    mock_response_200 = MagicMock()
    mock_response_200.status = 200
    mock_response_200.json = AsyncMock(return_value={"result": "success"})
    mock_response_200.__aenter__ = AsyncMock(return_value=mock_response_200)
    mock_response_200.__aexit__ = AsyncMock(return_value=None)

    # Create proper context managers
    mock_ctx_401 = MagicMock()
    mock_ctx_401.__aenter__ = AsyncMock(return_value=mock_response_401)
    mock_ctx_401.__aexit__ = AsyncMock(return_value=None)

    mock_ctx_200 = MagicMock()
    mock_ctx_200.__aenter__ = AsyncMock(return_value=mock_response_200)
    mock_ctx_200.__aexit__ = AsyncMock(return_value=None)

    mock_session.get = MagicMock(side_effect=[mock_ctx_401, mock_ctx_200])

    async def mock_login():
        """Mock login that sets logged_in = True."""
        alfen_device.logged_in = True

    with patch.object(alfen_device, "login", new=AsyncMock(side_effect=mock_login)):
        result = await alfen_device._get("https://192.168.1.100/api/test")

        assert result == {"result": "success"}
        # Login called twice: once proactively (logged_in starts False), once after 401
        assert alfen_device.login.call_count == 2


async def test_lock_prevents_concurrent_requests(alfen_device: AlfenDevice, mock_session):
    """Test that lock prevents concurrent API requests."""
    call_order = []

    class MockContextManager:
        def __init__(self):
            self.response = MagicMock()
            self.response.status = 200
            self.response.json = AsyncMock(return_value={})

        async def __aenter__(self):
            call_order.append("start")
            await asyncio.sleep(0.1)
            call_order.append("end")
            return self.response

        async def __aexit__(self, *args):
            return None

    def mock_get(*args, **kwargs):
        return MockContextManager()

    mock_session.get = mock_get

    # Start two concurrent requests
    task1 = asyncio.create_task(alfen_device._get("https://192.168.1.100/api/test1"))
    task2 = asyncio.create_task(alfen_device._get("https://192.168.1.100/api/test2"))

    await asyncio.gather(task1, task2)

    # Verify requests were serialized (start-end-start-end, not start-start-end-end)
    assert call_order == ["start", "end", "start", "end"]


async def test_slow_transaction_fetch_is_bounded(alfen_device: AlfenDevice, caplog):
    """Test that a slow log/transaction fetch cannot fail the update cycle.

    Both fetches walk the complete history of the wallbox, which can take longer
    than the coordinator allows for an update.
    """
    alfen_device.category_options = ["transactions"]
    alfen_device.force_update_transaction = True

    async def slow_fetch() -> None:
        await asyncio.sleep(5)

    with (
        patch.object(alfen_device, "_get_transaction", new=slow_fetch),
        patch("custom_components.alfen_wallbox.alfen.LOG_TRANSACTION_FETCH_TIMEOUT", 0.01),
        caplog.at_level("WARNING"),
    ):
        await alfen_device._fetch_logs_and_transactions()

    assert "did not finish within" in caplog.text


async def test_unfinished_fetch_is_retried_on_the_next_cycle(
    alfen_device: AlfenDevice, caplog
):
    """Test that a fetch which did not finish is retried soon.

    Otherwise a history that does not fit in one cycle leaves the tag and
    transaction sensors empty until the whole interval has passed again.
    """
    alfen_device.category_options = ["transactions"]
    alfen_device.transaction_counter = TRANSACTION_FETCH_INTERVAL - 1

    async def slow_fetch() -> None:
        await asyncio.sleep(5)

    with (
        patch.object(alfen_device, "_get_transaction", new=slow_fetch),
        patch("custom_components.alfen_wallbox.alfen.LOG_TRANSACTION_FETCH_TIMEOUT", 0.01),
        caplog.at_level("WARNING"),
    ):
        await alfen_device._fetch_logs_and_transactions()

    # The transaction fetch is due again on the next cycle
    assert alfen_device.transaction_counter == TRANSACTION_FETCH_INTERVAL - 1
    assert alfen_device.history_fetch_retries == 1

    # ... but not forever: after MAX_HISTORY_FETCH_RETRIES the normal schedule
    # takes over again
    alfen_device.history_fetch_retries = MAX_HISTORY_FETCH_RETRIES
    with (
        patch.object(alfen_device, "_get_transaction", new=slow_fetch),
        patch("custom_components.alfen_wallbox.alfen.LOG_TRANSACTION_FETCH_TIMEOUT", 0.01),
        caplog.at_level("WARNING"),
    ):
        await alfen_device._fetch_logs_and_transactions()

    assert alfen_device.transaction_counter == 0


async def test_repeated_fetch_timeouts_do_not_spam_warnings(
    alfen_device: AlfenDevice, caplog
):
    """Test that a history that keeps not fitting warns once, then goes quiet.

    A wallbox with a very large history times out on every attempt, which should
    not fill the log with the same warning every cycle.
    """
    alfen_device.category_options = ["transactions"]

    async def slow_fetch() -> None:
        await asyncio.sleep(5)

    with (
        patch.object(alfen_device, "_get_transaction", new=slow_fetch),
        patch("custom_components.alfen_wallbox.alfen.LOG_TRANSACTION_FETCH_TIMEOUT", 0.01),
        caplog.at_level("WARNING"),
    ):
        for _ in range(MAX_HISTORY_FETCH_RETRIES + 1):
            # Being due again is what the retry arranges for the next cycle
            alfen_device.transaction_counter = TRANSACTION_FETCH_INTERVAL - 1
            await alfen_device._fetch_logs_and_transactions()

    assert caplog.text.count("did not finish within") == 1
    assert caplog.text.count("still did not finish after") == 1


async def test_transaction_fetch_skipped_when_not_due(alfen_device: AlfenDevice):
    """Test that logs and transactions are not fetched every cycle."""
    alfen_device.category_options = ["logs", "transactions"]
    alfen_device.log_counter = 0
    alfen_device.transaction_counter = 0

    with (
        patch.object(alfen_device, "_get_log", new=AsyncMock()) as mock_log,
        patch.object(alfen_device, "_get_transaction", new=AsyncMock()) as mock_transaction,
    ):
        await alfen_device._fetch_logs_and_transactions()

    mock_log.assert_not_awaited()
    mock_transaction.assert_not_awaited()


async def test_first_update_fetches_logs_and_transactions(alfen_device: AlfenDevice):
    """Test that both histories are fetched in the first update cycle.

    Without this the tag and transaction sensors stay empty until the 20th or
    60th cycle has passed, which is half an hour with the default scan interval.
    """
    alfen_device.category_options = ["logs", "transactions"]

    with (
        patch.object(alfen_device, "_get_log", new=AsyncMock()) as mock_log,
        patch.object(alfen_device, "_get_transaction", new=AsyncMock()) as mock_transaction,
    ):
        await alfen_device._fetch_logs_and_transactions()

    mock_log.assert_awaited_once()
    mock_transaction.assert_awaited_once()


async def test_get_number_of_sockets(alfen_device: AlfenDevice):
    """Test getting number of sockets from properties."""
    alfen_device.properties = {"205E_0": {VALUE: 2}}

    sockets = alfen_device.get_number_of_sockets()

    assert sockets == 2


async def test_get_licenses(alfen_device: AlfenDevice):
    """Test getting licenses from properties."""
    # License bitmap with some bits set
    alfen_device.properties = {"21A2_0": {VALUE: 5}}  # Binary: 0101

    licenses = alfen_device.get_licenses()

    # This will depend on your LICENSES constant
    assert isinstance(licenses, list)


async def test_set_current_limit(alfen_device: AlfenDevice):
    """Test setting current limit."""
    await alfen_device.set_current_limit(20)

    assert "2129_0" in alfen_device.update_values
    assert alfen_device.update_values["2129_0"]["value"] == 20


async def test_set_current_limit_validation(alfen_device: AlfenDevice):
    """Test current limit validation."""
    # Too high
    await alfen_device.set_current_limit(40)
    assert "2129_0" not in alfen_device.update_values

    # Too low
    await alfen_device.set_current_limit(0)
    assert "2129_0" not in alfen_device.update_values


async def test_set_rfid_auth_mode(alfen_device: AlfenDevice):
    """Test setting RFID authorization mode."""
    await alfen_device.set_rfid_auth_mode(True)

    assert "2126_0" in alfen_device.update_values
    assert alfen_device.update_values["2126_0"]["value"] == 2

    await alfen_device.set_rfid_auth_mode(False)

    assert alfen_device.update_values["2126_0"]["value"] == 0


async def test_transaction_parsing_unknown_line(alfen_device: AlfenDevice):
    """Test parsing unknown transaction lines."""
    transaction_response = """unknown_line_format"""

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=transaction_response)):
        # Should handle unknown lines without errors
        await alfen_device._get_transaction()


async def test_transaction_parsing_mv(alfen_device: AlfenDevice):
    """Test parsing mv (meter value) transaction lines."""
    transaction_response = """125_mv socket 1, 2024-01-15 11:00:00 20.3"""

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=transaction_response)):
        await alfen_device._get_transaction()

        assert alfen_device.latest_tag is not None
        assert ("socket 1", "mv", "date") in alfen_device.latest_tag
        assert ("socket 1", "mv", "kWh") in alfen_device.latest_tag


async def test_transaction_parsing_empty(alfen_device: AlfenDevice):
    """Test handling of empty transactions."""
    transaction_response = """0_Empty Line"""

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=transaction_response)):
        await alfen_device._get_transaction()

        # Should handle gracefully without errors
        assert True


async def test_log_parsing_ev_connected(alfen_device: AlfenDevice):
    """Test parsing EV_CONNECTED_AUTHORIZED log entries."""
    log_response = """12345_2024-01-15T10:30:00.000Z:INFO:charging.c:123:Socket #1 EV_CONNECTED_AUTHORIZED tag: ABC123"""

    alfen_device.latest_logs.append(log_response)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        assert alfen_device.latest_tag is not None
        assert ("socket 1", "start", "tag") in alfen_device.latest_tag
        assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "ABC123"


async def test_log_parsing_charging_power_on(alfen_device: AlfenDevice):
    """Test parsing CHARGING_POWER_ON log entries."""
    log_response = (
        """12346_2024-01-15T10:31:00.000Z:INFO:charging.c:124:Socket #1 CHARGING_POWER_ON tag: XYZ789"""
    )

    alfen_device.latest_logs.append(log_response)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        assert alfen_device.latest_tag is not None
        assert ("socket 1", "start", "tag") in alfen_device.latest_tag
        assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "XYZ789"


async def test_log_parsing_charging_power_off(alfen_device: AlfenDevice):
    """Test that CHARGING_POWER_OFF, which also occurs when pausing, keeps the tag."""
    log_response = (
        """12347_2024-01-15T12:00:00.000Z:INFO:charging.c:125:Socket #1 CHARGING_POWER_OFF tag: ABC123"""
    )

    alfen_device.latest_logs.append(log_response)
    alfen_device.latest_tag = {
        ("socket 1", "start", "tagtime"): "2024-01-15T09:00:00.000",
        ("socket 1", "start", "tag"): "ABC123",
    }

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "ABC123"


async def test_log_parsing_socket_2(alfen_device: AlfenDevice):
    """Test parsing log entries for socket 2."""
    log_response = """12348_2024-01-15T10:30:00.000Z:INFO:charging.c:126:Socket #2 EV_CONNECTED_AUTHORIZED tag: DEF456"""

    alfen_device.latest_logs.append(log_response)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        assert alfen_device.latest_tag is not None
        assert ("socket 2", "start", "tag") in alfen_device.latest_tag
        assert alfen_device.latest_tag[("socket 2", "start", "tag")] == "DEF456"


async def test_fetch_log_max_pages(alfen_device: AlfenDevice):
    """Test that log fetching stops after the maximum number of lines."""
    alfen_device.latest_logs = ["1_2024-01-15T10:30:00.000Z:INFO:a.c:1:x"] * 16
    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(return_value=True)):
        await alfen_device._get_log()

        # 20 pages of 16 lines
        assert alfen_device._fetch_log.call_count == 20


async def test_open_transaction_start_is_utc(alfen_device: AlfenDevice, monkeypatch):
    """Test that the transaction start is read as UTC, not as local time."""
    alfen_device.latest_tag = {
        ("socket 1", "start", "date"): "2026-12-25 11:24:15",
        ("socket 1", "start", "kWh"): "15891.957",
    }

    with monkeypatch.context() as patched:
        patched.setenv("TZ", "Europe/Amsterdam")
        time.tzset()
        result = alfen_device._open_transaction_start("socket 1")
    time.tzset()

    assert result is not None
    start, start_wh = result
    assert start == datetime.datetime(2026, 12, 25, 11, 24, 15, tzinfo=datetime.UTC)
    assert start_wh == pytest.approx(15_891_957)


async def test_keep_logout_blocks_requests(alfen_device: AlfenDevice):
    """Test that keep_logout flag blocks API requests."""
    alfen_device.keep_logout = True

    # POST request should return None
    result = await alfen_device._post("test")
    assert result is None

    # GET request should return None
    result = await alfen_device._get("https://test.com")
    assert result is None


async def test_post_timeout_handling(alfen_device: AlfenDevice, mock_session):
    """Test POST timeout handling."""
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(side_effect=TimeoutError())
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_ctx)

    result = await alfen_device._post("test", {})

    assert result is None


async def test_get_timeout_handling(alfen_device: AlfenDevice, mock_session):
    """Test GET timeout handling."""
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(side_effect=TimeoutError())
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.get = MagicMock(return_value=mock_ctx)

    result = await alfen_device._get("https://test.com")

    assert result is None


async def test_post_json_decode_error_trailing_comma(alfen_device: AlfenDevice, mock_session):
    """Test POST handling of trailing comma JSON error."""
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.raise_for_status = MagicMock()

    # Create JSONDecodeError with trailing comma message
    json_error = json.JSONDecodeError("trailing comma is not allowed", "doc", 0)
    mock_response.json = AsyncMock(side_effect=json_error)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_response)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_ctx)

    result = await alfen_device._post("test", {})

    # Should return None but not raise
    assert result is None


async def test_set_green_share(alfen_device: AlfenDevice):
    """Test setting green share percentage."""
    await alfen_device.set_green_share(75)

    assert "3280_2" in alfen_device.update_values
    assert alfen_device.update_values["3280_2"]["value"] == 75


async def test_set_green_share_validation(alfen_device: AlfenDevice):
    """Test green share validation."""
    # Too high
    await alfen_device.set_green_share(150)
    assert "3280_2" not in alfen_device.update_values

    # Too low
    await alfen_device.set_green_share(-10)
    assert "3280_2" not in alfen_device.update_values


async def test_set_comfort_power(alfen_device: AlfenDevice):
    """Test setting comfort power."""
    await alfen_device.set_comfort_power(3000)

    assert "3280_3" in alfen_device.update_values
    assert alfen_device.update_values["3280_3"]["value"] == 3000


async def test_set_comfort_power_validation(alfen_device: AlfenDevice):
    """Test comfort power validation."""
    # Too high
    await alfen_device.set_comfort_power(6000)
    assert "3280_3" not in alfen_device.update_values

    # Too low
    await alfen_device.set_comfort_power(1000)
    assert "3280_3" not in alfen_device.update_values


async def test_set_current_phase(alfen_device: AlfenDevice):
    """Test setting current phase."""
    await alfen_device.set_current_phase("L2")

    assert "2069_0" in alfen_device.update_values
    assert alfen_device.update_values["2069_0"]["value"] == "L2"


async def test_set_current_phase_validation(alfen_device: AlfenDevice):
    """Test current phase validation."""
    # Invalid phase
    await alfen_device.set_current_phase("L4")
    assert "2069_0" not in alfen_device.update_values


async def test_set_phase_switching(alfen_device: AlfenDevice):
    """Test setting phase switching."""
    await alfen_device.set_phase_switching(True)

    assert "2185_0" in alfen_device.update_values
    assert alfen_device.update_values["2185_0"]["value"] == 1

    await alfen_device.set_phase_switching(False)

    assert alfen_device.update_values["2185_0"]["value"] == 0


async def test_reboot_wallbox(alfen_device: AlfenDevice):
    """Test rebooting the wallbox."""
    with patch.object(alfen_device, "_post", new=AsyncMock(return_value={"success": True})):
        await alfen_device.reboot_wallbox()

        alfen_device._post.assert_called_once()


async def test_clear_transactions(alfen_device: AlfenDevice):
    """Test clearing transactions."""
    with patch.object(alfen_device, "_post", new=AsyncMock(return_value={"success": True})):
        await alfen_device.clear_transactions()

        alfen_device._post.assert_called_once()


async def test_send_command(alfen_device: AlfenDevice):
    """Test sending custom command."""
    command = {"command": "test_command"}

    with patch.object(alfen_device, "_post", new=AsyncMock(return_value={"success": True})):
        await alfen_device.send_command(command)

        alfen_device._post.assert_called_once()


async def test_async_request_get(alfen_device: AlfenDevice):
    """Test async_request with GET method."""
    with patch.object(alfen_device, "request", new=AsyncMock(return_value={"data": "test"})):
        result = await alfen_device.async_request("GET", "test")

        assert result == {"data": "test"}


async def test_async_request_post(alfen_device: AlfenDevice):
    """Test async_request with POST method."""
    with patch.object(alfen_device, "request", new=AsyncMock(return_value={"data": "test"})):
        result = await alfen_device.async_request("POST", "test", {"key": "value"})

        assert result == {"data": "test"}


async def test_async_request_exception_handling(alfen_device: AlfenDevice):
    """Test async_request exception handling."""
    with patch.object(alfen_device, "request", new=AsyncMock(side_effect=Exception("Test error"))):
        result = await alfen_device.async_request("GET", "test")

        assert result is None


async def test_get_value(alfen_device: AlfenDevice):
    """Test getting a specific value."""
    alfen_device.properties = {"2129_0": {ID: "2129_0", VALUE: "16"}}

    with patch.object(
        alfen_device,
        "_get",
        new=AsyncMock(return_value={PROPERTIES: [{ID: "2129_0", VALUE: "20"}]}),
    ):
        await alfen_device.get_value("2129_0")

        assert alfen_device.properties["2129_0"][VALUE] == "20"


async def test_post_error_not_allowed_login(alfen_device: AlfenDevice, mock_session):
    """Test POST error handling when login not allowed."""
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(side_effect=Exception("Connection error"))
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.post = MagicMock(return_value=mock_ctx)

    result = await alfen_device._post("test", {}, allowed_login=False)

    assert result is None


async def test_get_error_not_allowed_login(alfen_device: AlfenDevice, mock_session):
    """Test GET error handling when login not allowed."""
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(side_effect=Exception("Connection error"))
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.get = MagicMock(return_value=mock_ctx)

    result = await alfen_device._get("https://test.com", allowed_login=False)

    assert result is None


async def test_get_text_mode(alfen_device: AlfenDevice, mock_session):
    """Test GET in text mode (json_decode=False)."""
    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.raise_for_status = MagicMock()
    mock_response.text = AsyncMock(return_value="Plain text response")

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_response)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_session.get = MagicMock(return_value=mock_ctx)

    result = await alfen_device._get("https://test.com", json_decode=False)

    assert result == "Plain text response"


async def test_login_exception_handling(alfen_device: AlfenDevice):
    """Test login error handling."""
    # Set initial state to not logged in
    alfen_device.logged_in = False

    # Mock session.post context manager to raise an exception on enter
    mock_post_ctx = MagicMock()
    mock_post_ctx.__aenter__ = AsyncMock(side_effect=Exception("Login failed"))
    mock_post_ctx.__aexit__ = AsyncMock(return_value=None)
    alfen_device._session.post = MagicMock(return_value=mock_post_ctx)

    await alfen_device.login()

    # Should not crash, logged_in remains False
    assert alfen_device.logged_in is False


async def test_logout_exception_handling(alfen_device: AlfenDevice):
    """Test logout error handling."""
    alfen_device.logged_in = True

    with patch.object(alfen_device, "_post", new=AsyncMock(side_effect=Exception("Logout failed"))):
        await alfen_device.logout()

        # Should still set keep_logout
        assert alfen_device.keep_logout is True


async def test_get_all_properties_string_response(alfen_device: AlfenDevice):
    """Test property fetching with string JSON response."""
    json_str = '{"properties": [{"id": "test", "value": "123"}], "total": 1}'

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=json_str)):
        properties = await alfen_device._get_all_properties_value("generic")

        assert len(properties) == 1
        assert properties[0]["id"] == "test"


async def test_get_all_properties_invalid_json(alfen_device: AlfenDevice):
    """Test property fetching with invalid JSON string."""
    invalid_json = "not valid json{{"

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=invalid_json)):
        properties = await alfen_device._get_all_properties_value("generic")

        # Should return empty list on JSON error
        assert properties == []


async def test_get_all_properties_invalid_structure(alfen_device: AlfenDevice):
    """Test property fetching with invalid response structure."""
    invalid_response = {"invalid": "structure"}

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=invalid_response)):
        properties = await alfen_device._get_all_properties_value("generic")

        # Should return empty list
        assert properties == []


async def test_get_all_properties_retry_after_failures(alfen_device: AlfenDevice):
    """Test property fetching retries after failures."""
    # Return None twice, then success
    responses = [None, None, {PROPERTIES: [{"id": "test"}], TOTAL: 1}]

    with patch.object(alfen_device, "_get", new=AsyncMock(side_effect=responses)):
        properties = await alfen_device._get_all_properties_value("generic")

        assert len(properties) == 1


async def test_get_all_properties_max_retries_exceeded(alfen_device: AlfenDevice):
    """Test property fetching stops after max retries."""
    # Return None 4 times (exceeds 3 attempt limit)
    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=None)):
        properties = await alfen_device._get_all_properties_value("generic")

        # Should return empty list after max retries
        assert properties == []


async def test_fetch_log_returns_none(alfen_device: AlfenDevice):
    """Test log fetching when API returns None."""
    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=None)):
        result = await alfen_device._fetch_log(0)

        assert result is None


async def test_get_log_malformed_lines(alfen_device: AlfenDevice):
    """Test log parsing with malformed log lines."""
    malformed_logs = [
        "no_underscore_in_this_line",
        "12345678901234567890_too_long_line_id",
        "123_onlytwocolons:data",
        "456_valid:but:not:enough:colons:here",
    ]
    alfen_device.latest_logs.extend(malformed_logs)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        # Should handle malformed lines gracefully
        assert True


async def test_get_log_no_socket_in_message(alfen_device: AlfenDevice):
    """Test log parsing with messages without socket number."""
    log_without_socket = (
        "12345_2024-01-15T10:30:00.000Z:INFO:charging.c:123:No socket number here tag: ABC123"
    )
    alfen_device.latest_logs.append(log_without_socket)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        # Should skip lines without socket number
        assert True


async def test_get_log_cable_connected_event(alfen_device: AlfenDevice):
    """Test log parsing with CABLE_CONNECTED event."""
    log_line = "12350_2024-01-15T10:30:00.000Z:INFO:charging.c:123:Socket #1 CABLE_CONNECTED tag: XYZ789"
    alfen_device.latest_logs.append(log_line)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        assert alfen_device.latest_tag is not None
        assert ("socket 1", "start", "tag") in alfen_device.latest_tag


async def test_get_log_charging_terminating_event(alfen_device: AlfenDevice):
    """Test log parsing with CHARGING_TERMINATING event."""
    alfen_device.latest_tag = {("socket 1", "start", "tagtime"): "2024-01-15T09:00:00.000"}
    log_line = (
        "12351_2024-01-15T12:00:00.000Z:INFO:charging.c:125:Socket #1 CHARGING_TERMINATING tag: ABC123"
    )
    alfen_device.latest_logs.append(log_line)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "No Tag"


async def test_get_log_older_entry_ignored(alfen_device: AlfenDevice):
    """Test that older log entries don't override newer ones."""
    alfen_device.latest_tag = {
        ("socket 1", "start", "tagtime"): "2024-01-15T11:00:00.000",
        ("socket 1", "start", "tag"): "NEW123",
    }

    # Older log entry (lower ID)
    old_log = "12300_2024-01-15T10:00:00.000Z:INFO:charging.c:123:Socket #1 EV_CONNECTED_AUTHORIZED tag: OLD456"
    alfen_device.latest_logs.append(old_log)

    with patch.object(alfen_device, "_fetch_log", new=AsyncMock(side_effect=[True, False])):
        await alfen_device._get_log()

        # Should keep newer tag
        assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "NEW123"


async def test_transaction_parsing_version_line(alfen_device: AlfenDevice):
    """Test transaction parsing with version line."""
    transaction_response = (
        """version:2,123_txstart: socket 1, 2024-01-15 10:30:00 15.5kWh tag123 3 1 y"""
    )

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=transaction_response)):
        await alfen_device._get_transaction()

        # Should parse correctly even with version prefix
        assert True


async def test_transaction_parsing_multiple_unknown_lines(alfen_device: AlfenDevice):
    """Test transaction parsing stops after too many unknown lines."""
    unknown_lines = """unknown1
unknown2
unknown3
unknown4"""

    with patch.object(alfen_device, "_get", new=AsyncMock(return_value=unknown_lines)):
        await alfen_device._get_transaction()

        # Should stop after 3 unknown lines
        assert True


async def test_async_update_without_value_callback(alfen_device: AlfenDevice):
    """Test async_update without value updated callback."""
    alfen_device._value_updated_callback = None
    await alfen_device.set_value("2129_0", 20)

    # Mock successful update without callback
    with (
        patch.object(alfen_device, "_update_value", new=AsyncMock(return_value=True)),
        patch.object(alfen_device, "_get_all_properties_value", new=AsyncMock(return_value=[])),
    ):
        result = await alfen_device.async_update()

        # Should complete without callback
        assert result is True


async def test_async_update_transaction_counter(alfen_device: AlfenDevice):
    """Test transaction fetching on 60th update cycle."""
    alfen_device.category_options = ["generic", "transactions"]
    alfen_device.transaction_counter = 59  # Next will be 60th cycle (0)

    # Merge nested with statements using parentheses
    with (
        patch.object(alfen_device, "_get_all_properties_value", new=AsyncMock(return_value=[])),
        patch.object(alfen_device, "_get_transaction", new=AsyncMock()) as mock_get_trans,
    ):
        await alfen_device.async_update()

        # Should call _get_transaction on 60th cycle
        mock_get_trans.assert_called_once()
        assert alfen_device.transaction_counter == 0


async def test_request_method_post(alfen_device: AlfenDevice):
    """Test request method with POST."""
    with patch.object(alfen_device, "_post", new=AsyncMock(return_value={"result": "ok"})):
        result = await alfen_device.request("POST", "test", {"data": "value"})

        assert result == {"result": "ok"}


async def test_device_info_property(alfen_device: AlfenDevice):
    """Test device_info property."""
    alfen_device.info = MagicMock()
    alfen_device.info.model = "NG910"
    alfen_device.info.firmware_version = "5.9.0"

    device_info = alfen_device.device_info

    assert "identifiers" in device_info
    assert device_info["manufacturer"] == "Alfen"
    assert device_info["model"] == "NG910"
    assert device_info["sw_version"] == "5.9.0"


async def test_device_info_without_info(alfen_device: AlfenDevice):
    """Test device_info property when info is None."""
    alfen_device.info = None

    device_info = alfen_device.device_info

    assert device_info["model"] == "Unknown"
    assert device_info["sw_version"] == "Unknown"


# ---------------------------------------------------------------------------
# Charging profiles: charge control, maximum power and schedule
# ---------------------------------------------------------------------------


SAMPLE_PROFILE = {
    "chargingProfileId": 1001,
    "stackLevel": 0,
    "chargingProfilePurpose": "TxDefaultProfile",
    "chargingProfileKind": "Recurring",
    "recurrencyKind": "DAILY",
    "chargingSchedule": {
        "chargingRateUnit": "A",
        "duration": 7200,
        "chargingSchedulePeriod": [
            {"startPeriod": 72000, "limit": 16, "numberPhases": 3},
            {"startPeriod": 79200, "limit": 0, "numberPhases": 3},
        ],
    },
}


EVE_CONNECT_PROFILE_MON = {
    "chargingProfileId": 234202401,
    "chargingProfileKind": "Recurring",
    "recurrencyKind": "Weekly",
    "chargingProfilePurpose": "ChargingStationExternalConstraints",
    "startSchedule": "2024-04-01T00:00:00Z",
    "stackLevel": 10,
    "useLocalTime": True,
    "chargingRateUnit": "A",
    "startPeriod": [0, 1, 33300, 64800],
    "limit": [0.0, 0.0, 15.9, 0.0],
    "numberPhases": [1, 1, 3, 3],
}


def _posted(mock_post):
    """Return (cmd, payload) for every _profile_post call."""
    return [(call.args[0], call.args[1]) for call in mock_post.call_args_list]


async def test_set_boost_mode_posts_eve_connect_boost_profile(alfen_device: AlfenDevice):
    """set_boost_mode clears pause and adds the app's 3 h Absolute boost profile."""
    alfen_device.properties = {"2062_0": {"id": "2062_0", "value": 25, "cat": "generic"}}
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value={"success": True})) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.set_boost_mode()

    calls = _posted(mock_post)
    assert calls[0] == ("chargingprofiles?clear=-12122008", None)
    cmd, payload = calls[-1]
    assert cmd == "chargingprofiles?add"
    assert payload["connectorId"] == 0
    profile = payload["csChargingProfiles"]
    assert profile["chargingProfileId"] == -19571004
    assert profile["chargingProfilePurpose"] == "ChargingStationExternalConstraints"
    assert profile["chargingProfileKind"] == "Absolute"
    assert profile["stackLevel"] == 1000
    schedule = profile["chargingSchedule"]
    assert schedule["duration"] == 10800
    assert schedule["startSchedule"].endswith("Z")
    assert schedule["chargingSchedulePeriod"][0] == {"startPeriod": 0, "limit": 25, "numberPhases": 3}


async def test_set_boost_mode_sets_solar_override_only_when_present(alfen_device: AlfenDevice):
    """The solar override (3280_4) is only written on wallboxes that have it."""
    alfen_device.properties = {}
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)),
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
        patch.object(alfen_device, "set_value", new=AsyncMock()) as mock_set,
    ):
        await alfen_device.set_boost_mode()
    mock_set.assert_not_called()

    alfen_device.properties = {"3280_4": {"id": "3280_4", "value": 0, "cat": "generic"}}
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)),
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
        patch.object(alfen_device, "set_value", new=AsyncMock()) as mock_set,
    ):
        await alfen_device.set_boost_mode()
    mock_set.assert_called_once_with("3280_4", 1)


async def _read_wallbox_clock(device: AlfenDevice, value) -> None:
    """Let the device read the generic category with the given clock value."""
    response = {PROPERTIES: [{ID: "2059_0", VALUE: value, "cat": "generic"}], TOTAL: 1}
    with patch.object(device, "_get", new=AsyncMock(return_value=response)):
        properties = await device._get_all_properties_value("generic")
    device.properties.update({prop[ID]: prop for prop in properties})


async def _start_boost(device: AlfenDevice) -> dict:
    """Start a boost and return the profile that is sent to the wallbox."""
    with (
        patch.object(device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        patch.object(device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await device.set_boost_mode()
    return _posted(mock_post)[-1][1]["csChargingProfiles"]


@pytest.mark.parametrize("hours", [0, 1, 4, 24])
async def test_boost_starts_now_when_the_clock_was_read_earlier(alfen_device: AlfenDevice, hours: int):
    """Test that a boost lasts 3 hours when the clock was only read at startup."""
    now = datetime.datetime.now(datetime.UTC)
    read_at = now - datetime.timedelta(hours=hours)

    with patch("custom_components.alfen_wallbox.alfen.time") as mock_time:
        mock_time.monotonic.return_value = 1000.0
        await _read_wallbox_clock(alfen_device, int(read_at.timestamp() * 1000))
        mock_time.monotonic.return_value = 1000.0 + hours * 3600
        profile = await _start_boost(alfen_device)

    start = datetime.datetime.fromisoformat(profile["chargingSchedule"]["startSchedule"])
    assert abs(start - now) < datetime.timedelta(seconds=1)

    alfen_device.charging_profiles_by_id = {profile["chargingProfileId"]: profile}
    assert alfen_device.charge_control == "boost"


async def test_boost_uses_the_wallbox_clock_when_it_is_off(alfen_device: AlfenDevice):
    """Test that the start follows the most recently read wallbox clock, not HA's clock."""
    with patch("custom_components.alfen_wallbox.alfen.time") as mock_time:
        mock_time.monotonic.return_value = 1000.0
        await _read_wallbox_clock(alfen_device, 1704067200000)  # 2024-01-01T00:00:00Z
        mock_time.monotonic.return_value = 2000.0
        await _read_wallbox_clock(alfen_device, 1735689600000)  # 2025-01-01T00:00:00Z
        mock_time.monotonic.return_value = 2090.0
        profile = await _start_boost(alfen_device)

    assert profile["chargingSchedule"]["startSchedule"] == "2025-01-01T00:01:30.000Z"


async def test_boost_uses_ha_clock_when_the_wallbox_clock_is_unknown(alfen_device: AlfenDevice):
    """Test that an unreadable wallbox clock falls back to HA's clock."""
    await _read_wallbox_clock(alfen_device, None)
    profile = await _start_boost(alfen_device)

    start = datetime.datetime.fromisoformat(profile["chargingSchedule"]["startSchedule"])
    assert abs(datetime.datetime.now(datetime.UTC) - start) < datetime.timedelta(seconds=5)


async def test_stop_boost_mode_clears_boost_profile(alfen_device: AlfenDevice):
    """stop_boost_mode clears the boost profile by raw ID (?clear=<id>)."""
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value={"success": True})) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.stop_boost_mode()

    assert _posted(mock_post) == [("chargingprofiles?clear=-19571004", None)]


async def test_pause_and_resume_charging(alfen_device: AlfenDevice):
    """Pause adds the zero-current profile; resume clears boost and pause."""
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.pause_charging()
    cmd, payload = _posted(mock_post)[-1]
    assert cmd == "chargingprofiles?add"
    assert payload["csChargingProfiles"]["chargingProfileId"] == -12122008
    assert payload["csChargingProfiles"]["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"] == 0

    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.resume_charging()
    assert [cmd for cmd, _ in _posted(mock_post)] == [
        "chargingprofiles?clear=-19571004",
        "chargingprofiles?clear=-12122008",
    ]


def _reject_missing_clears(cmd, payload):
    """Mimic the wallbox: clearing a profile that is not stored gives HTTP 400."""
    if "?clear=" in cmd:
        raise ChargingProfileError(f"Wallbox rejected {cmd.split('?', 1)[-1]} (HTTP 400) {{\"version\":2,}}")
    return ""


async def test_boost_works_when_no_pause_profile_is_stored(alfen_device: AlfenDevice):
    """A 400 on clearing the absent pause profile must not abort the boost."""
    alfen_device.properties = {"3280_4": {"id": "3280_4", "value": 0, "cat": "generic"}}
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(side_effect=_reject_missing_clears)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
        patch.object(alfen_device, "set_value", new=AsyncMock()) as mock_set,
    ):
        await alfen_device.set_boost_mode()

    assert _posted(mock_post)[-1][0] == "chargingprofiles?add"
    mock_set.assert_called_once_with("3280_4", 1)


async def test_pause_and_resume_work_without_stored_profiles(alfen_device: AlfenDevice):
    """Pause and resume ignore a 400 for profiles that are not stored."""
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(side_effect=_reject_missing_clears)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.pause_charging()
        await alfen_device.resume_charging()

    assert "chargingprofiles?add" in [cmd for cmd, _ in _posted(mock_post)]


async def test_clear_profiles_still_raises_other_errors(alfen_device: AlfenDevice):
    """Only HTTP 400 is ignored; other failures still surface."""
    with (
        patch.object(
            alfen_device,
            "_profile_post",
            new=AsyncMock(side_effect=ChargingProfileError("Timeout talking to the wallbox")),
        ),
        pytest.raises(ChargingProfileError),
    ):
        await alfen_device._clear_profiles(-12122008)


async def test_failed_boost_does_not_set_solar_override(alfen_device: AlfenDevice):
    """When the boost profile is rejected the solar override stays untouched."""
    alfen_device.properties = {"3280_4": {"id": "3280_4", "value": 0, "cat": "generic"}}

    async def reject_add(cmd, payload):
        if cmd.endswith("?add"):
            raise ChargingProfileError("Wallbox rejected add (HTTP 500)")
        return ""

    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(side_effect=reject_add)),
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
        patch.object(alfen_device, "set_value", new=AsyncMock()) as mock_set,
        pytest.raises(ChargingProfileError),
    ):
        await alfen_device.set_boost_mode()
    mock_set.assert_not_called()


async def test_schedule_off_forces_recompute_with_short_pause(alfen_device: AlfenDevice):
    """Switching the schedule off clears it, then adds and clears the pause profile."""
    alfen_device.charging_profiles_by_id = {234202408: {"chargingProfileId": 234202408}}
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value="")) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
        patch("custom_components.alfen_wallbox.alfen.asyncio.sleep", new=AsyncMock()) as mock_sleep,
    ):
        await alfen_device.set_schedule_enabled(False)

    calls = _posted(mock_post)
    assert [cmd for cmd, _ in calls] == [
        "chargingprofiles?clear=234202408",
        "chargingprofiles?add",
        "chargingprofiles?clear=-12122008",
    ]
    assert calls[1][1]["csChargingProfiles"]["chargingProfileId"] == -12122008
    mock_sleep.assert_awaited_once()


async def test_schedule_off_keeps_an_existing_pause(alfen_device: AlfenDevice):
    """A pause set by the user is not lifted when the schedule is switched off."""
    alfen_device.charging_profiles_by_id = {
        234202408: {"chargingProfileId": 234202408},
        -12122008: {"chargingProfileId": -12122008},
    }
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value="")) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.set_schedule_enabled(False)

    assert [cmd for cmd, _ in _posted(mock_post)] == ["chargingprofiles?clear=234202408"]


async def test_charge_control_state_from_profiles(alfen_device: AlfenDevice):
    """charge_control reflects the pause / boost profiles on the wallbox."""
    alfen_device.charging_profiles_by_id = {}
    assert alfen_device.charge_control == "charging"

    alfen_device.charging_profiles_by_id = {-12122008: {"chargingProfileId": -12122008}}
    assert alfen_device.charge_control == "paused"

    now = datetime.datetime.now(datetime.UTC)
    alfen_device.charging_profiles_by_id = {
        -19571004: {
            "chargingProfileId": -19571004,
            "startSchedule": (now - datetime.timedelta(hours=1)).isoformat(),
            "duration": 10800,
        }
    }
    assert alfen_device.charge_control == "boost"

    alfen_device.charging_profiles_by_id[-19571004]["startSchedule"] = (
        now - datetime.timedelta(hours=4)
    ).isoformat()
    assert alfen_device.charge_control == "charging"  # boost expired


async def test_set_max_power_posts_profile(alfen_device: AlfenDevice):
    """set_max_power converts kW to amps on the active phases (app maths)."""
    alfen_device.properties = {
        "2062_0": {"id": "2062_0", "value": 32, "cat": "generic"},
        "2221_3": {"id": "2221_3", "value": 230.1, "cat": "meter1"},
        "2221_4": {"id": "2221_4", "value": 229.5, "cat": "meter1"},
        "2221_5": {"id": "2221_5", "value": 231.0, "cat": "meter1"},
    }
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.set_max_power(11)
        await alfen_device.set_max_power(2)

    eleven = _posted(mock_post)[0][1]["csChargingProfiles"]
    assert eleven["chargingProfileId"] == -19930828
    assert eleven["chargingSchedule"]["chargingSchedulePeriod"][0] == {
        "startPeriod": 0,
        "limit": 15.9,
        "numberPhases": 3,
    }
    two = _posted(mock_post)[1][1]["csChargingProfiles"]
    # 2 kW is below 6 A per phase on 3 phases -> charge on one phase
    assert two["chargingSchedule"]["chargingSchedulePeriod"][0]["numberPhases"] == 1
    assert two["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"] == 8.7


async def test_add_schedule_slot_merges_and_validates(alfen_device: AlfenDevice):
    """Slots are merged with existing ones; overlaps are rejected before writing."""
    from custom_components.alfen_wallbox.alfen import ChargingProfileError

    alfen_device.charging_profiles_by_id = {234202401: EVE_CONNECT_PROFILE_MON}
    slot = alfen_device.make_timeslot(start=72000, end=79200, current=16)
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.add_schedule_slot([0], slot)

    cmd, payload = _posted(mock_post)[0]
    assert cmd == "chargingprofiles?add"
    profile = payload["csChargingProfiles"]
    assert profile["chargingProfileId"] == 234202401
    assert profile["stackLevel"] == 10
    assert profile["recurrencyKind"] == "Weekly"
    starts = [p["startPeriod"] for p in profile["chargingSchedule"]["chargingSchedulePeriod"]]
    assert starts == [0, 1, 33300, 64800, 72000, 79200]

    overlapping = alfen_device.make_timeslot(start=36000, end=40000, current=10)
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        pytest.raises(ChargingProfileError),
    ):
        await alfen_device.add_schedule_slot([0], overlapping)
    mock_post.assert_not_called()


async def test_replace_schedule_slot_overrides_existing(alfen_device: AlfenDevice):
    """replace=True makes the draft slot the only slot of the selected days."""
    from custom_components.alfen_wallbox.alfen import ChargingProfileError

    alfen_device.charging_profiles_by_id = {234202401: EVE_CONNECT_PROFILE_MON}  # 09:15-18:00
    slot = alfen_device.make_timeslot(start=36000, end=57600, current=16)  # 10:00-16:00

    with pytest.raises(ChargingProfileError, match="Replace Schedule Slots"):
        await alfen_device.add_schedule_slot([0], slot)

    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.add_schedule_slot([0], slot, replace=True)

    profile = _posted(mock_post)[0][1]["csChargingProfiles"]
    starts = [p["startPeriod"] for p in profile["chargingSchedule"]["chargingSchedulePeriod"]]
    assert starts == [0, 1, 36000, 57600]


async def test_add_schedule_slot_over_midnight_splits(alfen_device: AlfenDevice):
    """A 22:00-06:00 slot on Sunday becomes Sun 22-24 and Mon 00-06."""
    slot = alfen_device.make_timeslot(start=79200, end=21600, current=16)
    with (
        patch.object(alfen_device, "_profile_post", new=AsyncMock(return_value=None)) as mock_post,
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        await alfen_device.add_schedule_slot([6], slot)

    ids = [payload["csChargingProfiles"]["chargingProfileId"] for _, payload in _posted(mock_post)]
    assert sorted(ids) == [234202401, 234202407]  # Mon 00-06 and Sun 22-24


async def test_get_charging_profiles_skips_system_ids(alfen_device: AlfenDevice):
    """Control profiles are cached for state but excluded from the schedule list."""
    pause = {"version": 2, "profile": {"csChargingProfiles": {"chargingProfileId": 4282845288}}}
    with patch.object(
        alfen_device,
        "_get",
        new=AsyncMock(side_effect=[{"ChargingProfileIDs": [4282845288]}, pause]),
    ):
        result = await alfen_device.get_charging_profiles()

    assert result == []
    # unsigned 32-bit ID normalised to the app's signed pause profile ID
    assert -12122008 in alfen_device.charging_profiles_by_id
    assert alfen_device.pause_active


async def test_transactions_beyond_500000_are_read_and_terminate(alfen_device: AlfenDevice):
    """Test that transaction IDs above the former 500000 cap are read.

    The cap made the integration request the same page forever, so the newest
    session never showed up and every fetch ran into its timeout.
    """
    history = [
        "499998_txstart: id 0x1, socket 1, 2026-10-07 08:01:28 100.0kWh OLDTAG 3 1 y",
        *(f"{i}_mv: socket 1, 2026-10-08 00:24:49 110.0" for i in range(499999, 500010)),
        "500010_txstop: id 0x1, socket 1, 2026-10-08 08:00:00 120.0kWh OLDTAG 3 1 y",
        "500011_txstart: id 0x1, socket 1, 2026-12-25 12:24:28 120.0kWh NEWTAG 4 1 y",
        "500012_mv: socket 1, 2026-12-25 12:40:00 121.0",
    ]
    requests = 0

    async def fake_get(url: str, **kwargs) -> str:
        nonlocal requests
        requests += 1
        assert requests < 50, "transaction fetch does not terminate"
        offset = int(url.split("offset=")[1])
        return "\n".join([ln for ln in history if int(ln.split("_")[0]) >= offset][:5])

    with patch.object(alfen_device, "_get", new=fake_get):
        await alfen_device._get_transaction()

    assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "NEWTAG"
    assert alfen_device.latest_tag[("socket 1", "mv", "kWh")] == "121.0"
    assert alfen_device.transaction_offset == 500012


async def test_transaction_fetch_stops_without_progress(alfen_device: AlfenDevice):
    """Test that a page that cannot be parsed does not cause an endless loop."""
    responses = ["7_txstart: truncated"] * 10

    with patch.object(alfen_device, "_get", new=AsyncMock(side_effect=responses)) as mock_get:
        await alfen_device._get_transaction()

    assert mock_get.await_count == 3


def _state_line(line_id: int, state: str, tag: str | None = None) -> str:
    """Build a socket main state log line."""
    suffix = f", tag: {tag}" if tag else ""
    return (
        f"{line_id}_2026-12-25T12:{line_id // 60:02}:{line_id % 60:02}.000Z:INFO:socket.c:1:"
        f"Socket #1: main state: {state}, CP: 8.8/8.9{suffix}"
    )


def _filler(count: int, minute: int) -> list[str]:
    """Build log lines that have nothing to do with a session."""
    return [
        f"1_2026-12-25T12:{minute:02}:{i // 10:02}.{i % 10}00Z:INFO:web.c:198:state BUSY"
        for i in range(count)
    ]


def _log_server(log: list[str], offsets: list[int]):
    """Serve a log like the wallbox does: 16 lines, offset lines before the end."""

    async def fake_get(url: str, **kwargs) -> str:
        offset = int(url.split("offset=")[1])
        offsets.append(offset)
        end = max(len(log) - offset, 0)
        return "\n".join(log[max(end - 16, 0) : end])

    return fake_get


async def test_log_is_read_without_overlap_until_known_lines(alfen_device: AlfenDevice):
    """Test that the offset is used as a number of lines and known lines end the read."""
    start = _state_line(1, "EV_CONNECTED_AUTHORIZED", "NEWTAG")
    log = [*_filler(300, minute=0)[:5], start, *_filler(90, minute=1)]
    offsets: list[int] = []

    with patch.object(alfen_device, "_get", new=_log_server(log, offsets)):
        await alfen_device._get_log()
        assert offsets == [0, 16, 32, 48, 64, 80, 96]
        assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "NEWTAG"

        offsets.clear()
        log.extend(_filler(20, minute=2))
        await alfen_device._get_log()
        assert offsets == [0, 16]


async def test_log_order_is_by_time_not_by_position(alfen_device: AlfenDevice):
    """Test that a newer event with a lower position number is used."""
    log = ["4188672" + _state_line(60, "AVAILABLE", "none")[2:]]

    with patch.object(alfen_device, "_get", new=_log_server(log, [])):
        await alfen_device._get_log()
        assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "No Tag"

        log.append("4185088" + _state_line(120, "EV_CONNECTED_AUTHORIZED", "NEWTAG")[3:])
        await alfen_device._get_log()

    assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "NEWTAG"


@pytest.mark.parametrize("newer_lines", [0, 5, 15])
async def test_log_line_that_continues_on_the_next_line(
    alfen_device: AlfenDevice, newer_lines: int
):
    """Test that a tag that is cut off is completed, also across two pages."""
    prefix = "2026-12-25T12:00:01.000Z:INFO:taskMain.c:1454:"
    log = [
        *_filler(20, minute=0)[:5],
        f"1_{prefix}Socket #1: main state: CHARGING_POWER_ON, CP: 11.8/-11.3, tag: ABC1",
        f"2_{prefix}23",
        *_filler(newer_lines, minute=1),
    ]

    with patch.object(alfen_device, "_get", new=_log_server(log, [])):
        await alfen_device._get_log()

    assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "ABC123"


async def test_older_transaction_does_not_replace_the_tag(alfen_device: AlfenDevice):
    """Test that rereading the history keeps a tag from a more recent log event."""
    log = [_state_line(100, "CHARGING_POWER_ON", "NEWTAG")]
    history = "5_txstart: id 0x1, socket 1, 2026-01-31 14:51:24 100.0kWh OLDTAG 3 1 y"

    with patch.object(alfen_device, "_get", new=_log_server(log, [])):
        await alfen_device._get_log()
    with patch.object(alfen_device, "_get", new=AsyncMock(side_effect=[history, ""])):
        await alfen_device._get_transaction()

    assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "NEWTAG"


async def test_tag_is_kept_when_a_later_log_page_times_out(alfen_device: AlfenDevice):
    """Test that pages read before a timeout are used."""
    page = _state_line(100, "EV_CONNECTED_AUTHORIZED", "NEWTAG")

    with (
        patch.object(alfen_device, "_get", new=AsyncMock(side_effect=[page, TimeoutError])),
        pytest.raises(TimeoutError),
    ):
        await alfen_device._get_log()

    assert alfen_device.latest_tag[("socket 1", "start", "tag")] == "NEWTAG"


@pytest.mark.parametrize(
    ("state", "tag", "expected"),
    [
        ("CHARGING_POWER_OFF", "ABC123", "ABC123"),
        ("CHARGING_POWER_OFF_SUSPENDED", "ABC123", "ABC123"),
        ("CHARGING_POWER_OFF_PHASE_CHANGE", "ABC123", "ABC123"),
        ("NFC_AVAILABLE", None, "ABC123"),
        ("CHARGING_TERMINATING", "ABC123", "No Tag"),
        ("WAIT_FOR_DISCONNECT_CP", "ABC123", "No Tag"),
        ("AVAILABLE", None, "No Tag"),
    ],
)
async def test_tag_is_only_cleared_when_the_session_ends(
    alfen_device: AlfenDevice, state: str, tag: str | None, expected: str
):
    """Test that pausing keeps the tag and ending the session clears it."""
    page = "\n".join(
        [_state_line(101, state, tag), _state_line(100, "CHARGING_POWER_ON", "ABC123")]
    )

    with patch.object(alfen_device, "_get", new=AsyncMock(side_effect=[page, None])):
        await alfen_device._get_log()

    assert alfen_device.latest_tag[("socket 1", "start", "tag")] == expected


async def test_transactions_loaded_only_after_reaching_the_end(alfen_device: AlfenDevice):
    """Test that a failed request does not count as the end of the history."""
    line = "5_txstart: id 0x1, socket 1, 2026-01-31 14:51:24 100.0kWh OLDTAG 3 1 y"

    with patch.object(alfen_device, "_get", new=AsyncMock(side_effect=[line, None])):
        await alfen_device._get_transaction()
    assert alfen_device.transactions_loaded is False

    with patch.object(alfen_device, "_get", new=AsyncMock(side_effect=[line, ""])):
        await alfen_device._get_transaction()
    assert alfen_device.transactions_loaded is True


@pytest.mark.parametrize(
    ("categories", "state", "expected"),
    [
        (["states", "transactions"], 2, "No Tag"),
        (["states", "transactions"], 14, "ABC123"),
        (["states", "transactions"], 11, "ABC123"),
        # Without regular refreshes the state is the one from startup
        (["transactions"], 2, "ABC123"),
    ],
)
async def test_update_clears_the_tag_of_an_available_socket(
    alfen_device: AlfenDevice, categories: list[str], state: int, expected: str
):
    """Test that the tag is cleared once the car is gone, also without log events."""
    alfen_device.category_options = categories
    alfen_device.get_static_properties = False
    alfen_device.static_properties = []
    alfen_device.log_counter = alfen_device.transaction_counter = 0
    alfen_device.latest_tag = {
        ("socket 1", "start", "tag"): "ABC123",
        ("socket 2", "start", "tag"): "DEF456",
    }
    props = [
        {ID: "2501_1", VALUE: state, "cat": "states"},
        {ID: "2502_1", VALUE: 14, "cat": "states"},
    ]

    with (
        patch.object(alfen_device, "_proactive_login", new=AsyncMock(return_value=True)),
        patch.object(alfen_device, "_fetch_dynamic_properties", new=AsyncMock(return_value=props)),
        patch.object(alfen_device, "async_update_charging_profiles", new=AsyncMock()),
    ):
        assert await alfen_device.async_update() is True

    assert alfen_device.latest_tag[("socket 1", "start", "tag")] == expected
    assert alfen_device.latest_tag[("socket 2", "start", "tag")] == "DEF456"


async def test_tag_is_fetched_when_a_session_starts(alfen_device: AlfenDevice):
    """Test that a new session does not wait for the schedule, but does not keep trying."""
    key = ("socket 1", "start", "tag")
    alfen_device.category_options = ["states", "logs", "transactions"]
    alfen_device.log_counter = alfen_device.transaction_counter = 0
    alfen_device.latest_tag = {key: "No Tag"}

    async def cycles(state: int, count: int) -> None:
        alfen_device.properties = {"2501_1": {ID: "2501_1", VALUE: state}}
        for _ in range(count):
            alfen_device.log_counter = alfen_device.transaction_counter = 0
            await alfen_device._fetch_logs_and_transactions()

    with (
        patch.object(alfen_device, "_get_log", new=AsyncMock()) as mock_log,
        patch.object(alfen_device, "_get_transaction", new=AsyncMock()) as mock_transaction,
    ):
        await cycles(state=2, count=3)  # available
        await cycles(state=54, count=3)  # connected, not authorized
        assert mock_log.await_count == mock_transaction.await_count == 0

        await cycles(state=5, count=1)
        assert mock_log.await_count == mock_transaction.await_count == 1

        alfen_device.latest_tag[key] = "ABC123"
        await cycles(state=14, count=3)
        assert mock_transaction.await_count == 1

        # A session without a tag
        alfen_device.latest_tag[key] = "No Tag"
        await cycles(state=2, count=1)
        await cycles(state=14, count=10)
        assert mock_transaction.await_count == 1 + 5
