"""Tests for disk_watchdog. No real alert is sent and no network is touched."""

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


class Sent(list):
    """notify() calls made during a test; set .result["rc"] to fail them."""


class FakeRun:
    """Stand-in for subprocess.run's result."""

    def __init__(self, returncode=0, stderr=""):
        self.returncode = returncode
        self.stderr = stderr


@pytest.fixture
def sent(monkeypatch):
    """Capture notify() calls instead of sending anything."""
    calls = Sent()
    result = {"rc": 0}

    def fake_notify(subject, text):
        calls.append((subject, text))
        return FakeRun(result["rc"], "shim failed\n" if result["rc"] else "")

    monkeypatch.setattr(dw, "notify", fake_notify)
    calls.result = result
    return calls


def test_notify_calls_shim_with_subject_and_text(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return FakeRun(0)

    monkeypatch.setattr(dw.subprocess, "run", fake_run)
    assert dw.notify("subj", "body").returncode == 0
    assert seen["cmd"] == [dw.CONDUIT_SEND, "--subject", "subj", "body"]
    assert seen["kw"].get("timeout")


def test_main_healthy_is_silent_and_records_sample(monkeypatch, tmp_path,
                                                   capsys, sent):
    state = tmp_path / "state.json"
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 200.0))
    assert dw.main(["--state", str(state)]) == 0
    assert sent == []
    assert capsys.readouterr().out == ""
    samples = json.loads(state.read_text())
    assert len(samples) == 1 and samples[0]["free_gb"] == 200.0


def test_main_low_free_alerts(monkeypatch, tmp_path, capsys, sent):
    state = tmp_path / "state.json"
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 20.0))
    assert dw.main(["--state", str(state)]) == 0
    assert len(sent) == 1
    subject, text = sent[0]
    assert subject == "disk-watchdog" and "free space" in text
    assert "free space" in capsys.readouterr().out


def test_main_growth_alerts_from_recorded_history(monkeypatch, tmp_path, sent):
    state = tmp_path / "state.json"
    now = time.time()
    dw.save_state(str(state), [{"ts": now - 6 * 86400, "used_gb": 100.0,
                                "free_gb": 200.0}])
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (115.0, 185.0))
    assert dw.main(["--state", str(state)]) == 0
    assert len(sent) == 1 and "grew" in sent[0][1]
    assert len(json.loads(state.read_text())) == 2


def test_main_alert_send_failure_exits_1(monkeypatch, tmp_path, capsys, sent):
    sent.result["rc"] = 1
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 20.0))
    assert dw.main(["--state", str(tmp_path / "s.json")]) == 1
    assert "shim failed" in capsys.readouterr().err


def test_main_test_alert(monkeypatch, tmp_path, capsys, sent):
    state = tmp_path / "state.json"
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 200.0))
    assert dw.main(["--test-alert", "--state", str(state)]) == 0
    assert len(sent) == 1 and sent[0][0] == "disk-watchdog TEST"
    assert "accepted" in capsys.readouterr().out
    assert not state.exists()  # canary does not record a sample
    sent.result["rc"] = 1
    assert dw.main(["--test-alert", "--state", str(state)]) == 1
