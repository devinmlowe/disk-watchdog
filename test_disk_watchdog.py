"""Tests for disk_watchdog (pure functions; no disk or network touched)."""

import importlib.util
import json
import os
import tempfile
import time

import pytest

import disk_watchdog as dw


def test_df_boot_gb_returns_numbers():
    used, free = dw.df_boot_gb("/")
    assert used > 0 and free > 0


def test_check_healthy_is_silent():
    now = 1_000_000_000.0
    assert dw.check([{"ts": now - 6 * 86400, "used_gb": 100.0}],
                    free_gb=80.0, used_gb=100.0, now=now) == []


def test_check_low_free():
    assert dw.check([], free_gb=10.0, used_gb=100.0, now=0) != []


def test_check_growth_alarm_and_quiet_path():
    now = 1_000_000_000.0
    base = [{"ts": now - 6 * 86400, "used_gb": 100.0}]
    assert any("grew" in a for a in dw.check(base, 80.0, 112.0, now))
    assert dw.check(base, 80.0, 105.0, now) == []
    # too little span -> no growth alarm
    short = [{"ts": now - 2 * 86400, "used_gb": 100.0}]
    assert dw.check(short, 80.0, 120.0, now) == []


def test_state_roundtrip_and_prune():
    fd, path = tempfile.mkstemp()
    os.close(fd)
    try:
        os.unlink(path)
        now = time.time()
        dw.save_state(path, [{"ts": now - 20 * 86400, "used_gb": 1.0},
                             {"ts": now - 86400, "used_gb": 2.0}])
        kept = dw.load_state(path, keep_days=14)
        assert len(kept) == 1 and kept[0]["used_gb"] == 2.0
        with open(path) as fh:
            assert isinstance(json.load(fh), list)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def test_check_tolerates_corrupt_state():
    # load_state returns [] on garbage rather than raising
    fd, path = tempfile.mkstemp()
    with os.fdopen(fd, "w") as fh:
        fh.write("not json at all{{{")
    assert dw.load_state(path, keep_days=14) == []
    os.unlink(path)
