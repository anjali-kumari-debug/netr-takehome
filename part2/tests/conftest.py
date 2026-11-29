"""Shared fixtures: port picker, mock-server launcher, lazy access to crawl/checks.

Live tests spawn their own QuickShelf (optionally a variant, see tests/variant_mock.py) on a free
port from NETR_TEST_PORTS (default 8773-8779), so they never collide with a mock you run by hand.
"""
from __future__ import annotations

import contextlib
import importlib
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

PART2 = Path(__file__).resolve().parents[1]
TESTS = PART2 / "tests"
for p in (str(PART2), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _port_range():
    spec = os.environ.get("NETR_TEST_PORTS", "8773-8779")
    lo, _, hi = spec.partition("-")
    return range(int(lo), int(hi or lo) + 1)


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def free_port() -> int:
    for port in _port_range():
        if _port_free(port):
            return port
    raise RuntimeError("no free port in NETR_TEST_PORTS=%s" % os.environ.get("NETR_TEST_PORTS", "8773-8779"))


def wait_health(base_url: str, timeout: float = 15.0, proc: subprocess.Popen | None = None) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("mock exited early with code %s" % proc.returncode)
        try:
            r = httpx.get(base_url + "/health", timeout=1.0)
            if r.status_code == 200:
                return r.json()
        except httpx.HTTPError as e:
            last = e
        time.sleep(0.1)
    raise RuntimeError("mock at %s not healthy after %.0fs (%s)" % (base_url, timeout, last))


@contextlib.contextmanager
def mock_server(port: int | None = None, variant: str | None = None):
    """Spawn QuickShelf (or a variant) in a subprocess; yield its base URL; kill it on exit."""
    port = port or free_port()
    if variant in (None, "", "default"):
        cmd = [sys.executable, str(PART2 / "quickshelf_mock.py"), "--port", str(port)]
    else:
        cmd = [sys.executable, str(TESTS / "variant_mock.py"), "--variant", variant, "--port", str(port)]
    # stderr to a file, never a PIPE: the mock prints a traceback per client that hung up (slow store),
    # and an undrained pipe would eventually block the server.
    log = tempfile.NamedTemporaryFile("w+", prefix="quickshelf-%s-" % (variant or "default"), suffix=".log", delete=False)
    proc = subprocess.Popen(cmd, cwd=str(PART2), stdout=log, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    try:
        wait_health(base, proc=proc)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log.close()
        with contextlib.suppress(OSError):
            os.unlink(log.name)


def health(base_url: str) -> dict:
    return httpx.get(base_url + "/health", timeout=2.0).json()


# ---------------------------------------------------------------- lazy product imports

def _require(modname: str, attr: str):
    try:
        mod = importlib.import_module(modname)
    except ImportError as e:
        pytest.skip("%s not importable yet: %s" % (modname, e))
    fn = getattr(mod, attr, None)
    if fn is None:
        pytest.skip("%s.%s not implemented yet" % (modname, attr))
    return fn


def run_crawl(db_path: str, base_url: str, days: list[str], **kw) -> dict:
    crawl = _require("netr.crawl", "crawl")
    try:
        return crawl(db_path, base_url, days=days, **kw)
    except NotImplementedError:
        pytest.skip("netr.crawl.crawl raises NotImplementedError")


def run_checks(db_path: str) -> dict:
    fn = _require("netr.checks", "run_checks")
    from netr.db import connect
    conn = connect(db_path)
    try:
        return fn(conn)
    except NotImplementedError:
        pytest.skip("netr.checks.run_checks raises NotImplementedError")
    finally:
        conn.close()


def load_script(name: str):
    """Import part2/scripts/<name>.py as a module (scripts/ is not a package)."""
    import importlib.util
    modname = "netr_script_" + name
    if modname in sys.modules:
        return sys.modules[modname]
    spec = importlib.util.spec_from_file_location(modname, PART2 / "scripts" / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules[modname] = m  # dataclasses need the module registered
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def tmp_db(tmp_path):
    return str(tmp_path / "netr.db")
