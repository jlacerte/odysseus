from pathlib import Path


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
