"""SQLITE_PATH default: the container path when it is usable, else ./data.

Walking the README run steps outside a container (no SQLITE_PATH set) used to
crash at startup with ``OSError: [Errno 30] Read-only file system: '/data'``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import default_sqlite_path

REPO_ROOT = Path(__file__).resolve().parent.parent

needs_non_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root bypasses directory permission bits",
)


def test_writable_container_dir_is_used(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    assert default_sqlite_path(data, cwd=tmp_path / "elsewhere") == data / "metrics.sqlite"


def test_creatable_container_dir_is_used(tmp_path):
    # Not there yet, but its parent is writable, so startup can create it.
    data = tmp_path / "data"
    assert default_sqlite_path(data, cwd=tmp_path / "elsewhere") == data / "metrics.sqlite"


@needs_non_root
def test_read_only_container_dir_falls_back_to_cwd(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o500)
    try:
        assert default_sqlite_path(data, cwd=tmp_path / "work") == tmp_path / "work" / "data" / "metrics.sqlite"
    finally:
        data.chmod(0o700)


@needs_non_root
def test_uncreatable_container_dir_falls_back_to_cwd(tmp_path):
    # /data on a developer machine: absent, and "/" is not writable.
    root = tmp_path / "ro-root"
    root.mkdir()
    root.chmod(0o500)
    try:
        assert default_sqlite_path(root / "data", cwd=tmp_path) == tmp_path / "data" / "metrics.sqlite"
    finally:
        root.chmod(0o700)


def _env_without(*names: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in names}
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def test_explicit_sqlite_path_always_wins(tmp_path):
    target = tmp_path / "custom" / "m.sqlite"
    env = {**_env_without(), "SQLITE_PATH": str(target)}
    out = subprocess.run(
        [sys.executable, "-c", "from app.config import Config; print(Config.SQLITE_PATH)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == str(target)


_CONTAINER_DATA = Path("/data")
_container_data_usable = os.access(_CONTAINER_DATA, os.W_OK) or (
    not _CONTAINER_DATA.exists() and os.access(_CONTAINER_DATA.parent, os.W_OK)
)


@pytest.mark.skipif(_container_data_usable, reason="this host can write /data, so no fallback happens")
def test_unset_sqlite_path_starts_outside_a_container(tmp_path):
    """The README run steps, with SQLITE_PATH unset: startup succeeds and the
    database lands in ./data under the working directory."""
    script = (
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "from app.config import Config\n"
        "with TestClient(app) as c:\n"
        "    r = c.get('/health')\n"
        "    print(r.status_code, Config.SQLITE_PATH)\n"
    )
    env = _env_without("SQLITE_PATH")
    env["EVENT_ROUTER_URL"] = ""  # pull ingest off: no router call from this subprocess
    out = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    status, path = out.stdout.strip().splitlines()[-1].split(" ", 1)
    assert status == "200"
    assert Path(path) == tmp_path / "data" / "metrics.sqlite"
    assert (tmp_path / "data" / "metrics.sqlite").is_file()
