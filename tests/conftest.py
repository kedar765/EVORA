import atexit
import os
import shutil
import tempfile
from pathlib import Path
import pytest

# ---------------------------------------------------------------------------
# Dedicated Temporary SQLite Database for pytest
# ---------------------------------------------------------------------------
_session_temp_dir = tempfile.mkdtemp(prefix="evora_pytest_session_")
_session_test_db = str(Path(_session_temp_dir) / "evora_test_session.db")
_session_test_uploads = str(Path(_session_temp_dir) / "uploads")
Path(_session_test_uploads).mkdir(parents=True, exist_ok=True)

# Set test environment unconditionally before any application modules are imported
os.environ["EVORA_FORCE_SQLITE"] = "1"
os.environ["EVORA_DB_PATH"] = _session_test_db
os.environ["EVORA_UPLOAD_DIR"] = _session_test_uploads
os.environ["ENVIRONMENT"] = "testing"

def _cleanup_session():
    try:
        shutil.rmtree(_session_temp_dir, ignore_errors=True)
    except Exception:
        pass

atexit.register(_cleanup_session)


def pytest_sessionstart(session):
    """Initializes schema in the isolated temporary test database before test execution."""
    from backend.database import initialize_database
    initialize_database()


@pytest.fixture(autouse=True)
def isolate_test_state():
    """
    Prevents test-state leakage across tests:
    Restores module-level paths and environment variables if altered by any test.
    """
    import backend.auth as auth
    import backend.main as main
    import tools.dataset_tools as dt

    orig_root = getattr(main, "ROOT_DIR", None)
    orig_upload = getattr(main, "UPLOAD_STORAGE_DIR", None)
    orig_dt_root = getattr(dt, "ROOT_DIR", None)
    orig_auth_db = getattr(auth, "DB_PATH", None)
    orig_skip_llm = os.environ.get("EVORA_SKIP_EXTERNAL_LLM")
    orig_db_env = os.environ.get("EVORA_DB_PATH")

    # Ensure DB points to a valid file before running test
    if not Path(os.environ.get("EVORA_DB_PATH", "")).is_file():
        os.environ["EVORA_DB_PATH"] = _session_test_db
    if not Path(str(getattr(auth, "DB_PATH", ""))).is_file():
        auth.DB_PATH = Path(_session_test_db)

    yield

    # Restore module paths
    if orig_root is not None:
        main.ROOT_DIR = orig_root
    if orig_upload is not None:
        main.UPLOAD_STORAGE_DIR = orig_upload
    if orig_dt_root is not None:
        dt.ROOT_DIR = orig_dt_root
    if orig_auth_db is not None and Path(str(orig_auth_db)).is_file():
        auth.DB_PATH = orig_auth_db
    else:
        auth.DB_PATH = Path(_session_test_db)

    # Restore environment state
    if orig_skip_llm is None:
        os.environ.pop("EVORA_SKIP_EXTERNAL_LLM", None)
    else:
        os.environ["EVORA_SKIP_EXTERNAL_LLM"] = orig_skip_llm

    if orig_db_env is not None and Path(orig_db_env).is_file():
        os.environ["EVORA_DB_PATH"] = orig_db_env
    else:
        os.environ["EVORA_DB_PATH"] = _session_test_db
