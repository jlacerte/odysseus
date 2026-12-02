import asyncio
from pathlib import Path
from unittest.mock import patch, AsyncMock

import pytest


def test_periodic_sync_function_exists():
    """caldav_periodic_sync_loop must be importable from src.caldav_sync."""
    source = Path("src/caldav_sync.py").read_text()
    assert "async def caldav_periodic_sync_loop" in source


def test_periodic_sync_wired_in_app():
    """app.py must reference caldav_periodic_sync_loop in startup."""
    source = Path("app.py").read_text()
    assert "caldav_periodic_sync_loop" in source


def test_periodic_sync_env_var_in_app():
    """The interval env var must be read in app.py."""
    source = Path("app.py").read_text()
    assert "ODYSSEUS_CALDAV_SYNC_INTERVAL_SECONDS" in source


def test_periodic_sync_handles_no_accounts():
    """The loop must gracefully handle owners with no CalDAV accounts."""
    source = Path("src/caldav_sync.py").read_text()
    assert "_owners_with_caldav_accounts" in source


def test_periodic_sync_logs_errors_no_crash():
    """Errors in periodic sync must be logged, not re-raised."""
    source = Path("src/caldav_sync.py").read_text()
    assert "logger.warning" in source


# ---------------------------------------------------------------------------
# Runtime tests -- exercise the actual async loop with mocked dependencies
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_periodic_sync_loop_calls_sync_for_each_owner():
    """Loop should call sync_caldav_direction('both') for every owner with CalDAV accounts."""
    with patch("src.caldav_sync._owners_with_caldav_accounts", return_value=["alice", "bob"]) as mock_owners, \
         patch("src.caldav_sync.sync_caldav_direction", new_callable=AsyncMock) as mock_sync, \
         patch("src.caldav_sync.asyncio.sleep", new_callable=AsyncMock, side_effect=[None, None, asyncio.CancelledError]):
        from src.caldav_sync import caldav_periodic_sync_loop
        with pytest.raises(asyncio.CancelledError):
            await caldav_periodic_sync_loop(interval_seconds=60)
    mock_owners.assert_called()
    mock_sync.assert_any_call("alice", "both")
    mock_sync.assert_any_call("bob", "both")


def test_interval_floor_60s_in_app():
    """app.py must enforce a minimum floor of 60 s on the sync interval."""
    source = Path("app.py").read_text()
    assert "max(int(_caldav_interval), 60)" in source


@pytest.mark.asyncio
async def test_periodic_sync_loop_survives_per_owner_error():
    """A failure for one owner must not skip remaining owners."""
    call_log = []

    async def fake_sync(owner, direction):
        call_log.append(owner)
        if owner == "alice":
            raise RuntimeError("fail")

    with patch("src.caldav_sync._owners_with_caldav_accounts", return_value=["alice", "bob"]), \
         patch("src.caldav_sync.sync_caldav_direction", side_effect=fake_sync), \
         patch("src.caldav_sync.asyncio.sleep", new_callable=AsyncMock, side_effect=[None, None, asyncio.CancelledError]):
        from src.caldav_sync import caldav_periodic_sync_loop
        with pytest.raises(asyncio.CancelledError):
            await caldav_periodic_sync_loop(interval_seconds=60)
    assert "bob" in call_log


@pytest.mark.asyncio
async def test_periodic_sync_loop_sleeps_with_given_interval():
    """The loop must pass interval_seconds to asyncio.sleep between cycles."""
    sleep_args = []

    async def track_sleep(seconds):
        sleep_args.append(seconds)
        if len(sleep_args) >= 2:
            raise asyncio.CancelledError

    with patch("src.caldav_sync._owners_with_caldav_accounts", return_value=[]), \
         patch("src.caldav_sync.asyncio.sleep", side_effect=track_sleep):
        from src.caldav_sync import caldav_periodic_sync_loop
        with pytest.raises(asyncio.CancelledError):
            await caldav_periodic_sync_loop(interval_seconds=120)
    # First sleep is the 30s startup delay, second is the configured interval
    assert sleep_args == [30, 120]
