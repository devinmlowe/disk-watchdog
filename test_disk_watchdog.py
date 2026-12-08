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

    def __init__(self, returncode=0, stderr="", stdout=""):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


@pytest.fixture
def sent(monkeypatch):
    """Capture notify() calls instead of sending anything."""
    calls = Sent()
    result = {"rc": 0}

    def fake_notify(subject, text):
        calls.append((subject, text))
        return FakeRun(result["rc"], "shim failed\n" if result["rc"] else "")

    monkeypatch.setattr(dw, "notify", fake_notify)
    # no real du in tests: the default candidate list is emptied
    monkeypatch.setattr(dw, "DEFAULT_CONSUMERS", ())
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


# --- state-file hardening (#6) -------------------------------------------

def _write(tmp_path, obj):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(obj))
    return str(path)


def test_load_state_drops_sample_missing_used_gb(tmp_path):
    now = 1_000_000_000.0
    good = {"ts": now - 6 * 86400, "used_gb": 100.0, "free_gb": 80.0}
    path = _write(tmp_path, [{"ts": now - 6 * 86400}, good])
    kept = dw.load_state(path, keep_days=14, now=now)
    assert kept == [good]
    # and check() no longer raises on what load_state returns
    assert any("grew" in a for a in dw.check(kept, 80.0, 112.0, now))


@pytest.mark.parametrize("bad", [
    {"ts": "yesterday", "used_gb": 1.0, "free_gb": 1.0},
    {"ts": None, "used_gb": 1.0, "free_gb": 1.0},
    {"ts": True, "used_gb": 1.0, "free_gb": 1.0},
    {"ts": 1.0, "used_gb": "1", "free_gb": 1.0},
    {"ts": 1.0, "used_gb": float("nan"), "free_gb": 1.0},
    ["not", "a", "dict"],
    42,
])
def test_load_state_drops_malformed_samples(tmp_path, bad):
    now = 1_000_000_000.0
    if isinstance(bad, dict) and isinstance(bad.get("ts"), float):
        bad = dict(bad, ts=now - 86400)
    path = _write(tmp_path, [bad])
    assert dw.load_state(path, keep_days=14, now=now) == []


def test_load_state_non_list_file_is_empty(tmp_path):
    path = _write(tmp_path, {"ts": 1.0})
    assert dw.load_state(path, keep_days=14) == []


def test_load_state_drops_future_samples_and_sorts(tmp_path):
    now = 1_000_000_000.0
    a = {"ts": now - 2 * 86400, "used_gb": 2.0, "free_gb": 1.0}
    b = {"ts": now - 5 * 86400, "used_gb": 1.0, "free_gb": 1.0}
    future = {"ts": now + 2 * 86400, "used_gb": 9.0, "free_gb": 1.0}
    path = _write(tmp_path, [a, future, b])
    assert dw.load_state(path, keep_days=14, now=now) == [b, a]


def test_load_state_caps_sample_count(tmp_path):
    now = 1_000_000_000.0
    samples = [{"ts": now - i, "used_gb": 1.0, "free_gb": 1.0}
               for i in range(50, 0, -1)]
    path = _write(tmp_path, samples)
    kept = dw.load_state(path, keep_days=14, now=now, max_samples=10)
    assert kept == samples[-10:]


def test_main_rejects_keep_days_shorter_than_growth_window(tmp_path, sent):
    with pytest.raises(SystemExit) as exc:
        dw.main(["--keep-days", "3", "--state", str(tmp_path / "s.json")])
    assert exc.value.code == 2
    assert sent == []


def test_main_recovers_from_corrupt_sample(monkeypatch, tmp_path, sent):
    now = time.time()
    path = _write(tmp_path, [{"ts": now - 6 * 86400},
                             {"ts": "bad", "used_gb": 1.0, "free_gb": 1.0}])
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 200.0))
    assert dw.main(["--state", path]) == 0
    assert sent == []
    assert len(json.loads(open(path).read())) == 1


# --- top consumers in alerts (#5) ----------------------------------------

def _du_runner(sizes_kb, rc=None, raise_for=None):
    """Fake subprocess.run for `du -skx PATH`."""
    calls = []

    def run(cmd, **kw):
        path = cmd[-1]
        calls.append((path, kw.get("timeout")))
        if raise_for and path in raise_for:
            raise raise_for[path]
        if path not in sizes_kb:
            return FakeRun(1, "du: %s: Permission denied\n" % path)
        r = FakeRun((rc or {}).get(path, 0))
        r.stdout = "%d\t%s\n" % (sizes_kb[path], path)
        return r

    run.calls = calls
    return run


def _dirs(tmp_path, *names):
    out = []
    for n in names:
        d = tmp_path / n
        d.mkdir()
        out.append(str(d))
    return out


GB_KB = 1024 ** 2


def test_du_gb_parses_and_flags_partial():
    a = _du_runner({"/x": 3 * GB_KB}, rc={"/x": 1})
    assert dw.du_gb("/x", 5, a) == (3.0, "partial")
    b = _du_runner({"/x": GB_KB // 2})
    assert dw.du_gb("/x", 5, b) == (0.5, "")


def test_du_gb_never_raises():
    t = _du_runner({}, raise_for={"/x": dw.subprocess.TimeoutExpired("du", 1)})
    assert dw.du_gb("/x", 1, t) == (None, "timed out")
    o = _du_runner({}, raise_for={"/x": OSError("no du")})
    assert dw.du_gb("/x", 1, o) == (None, "unreadable")
    denied = _du_runner({})  # no stdout at all
    assert dw.du_gb("/x", 1, denied) == (None, "unreadable")


def test_top_consumers_orders_and_limits(tmp_path):
    a, b, c = _dirs(tmp_path, "a", "b", "c")
    run = _du_runner({a: 1 * GB_KB, b: 30 * GB_KB, c: 7 * GB_KB})
    lines = dw.top_consumers([a, b, c, str(tmp_path / "missing")], top=2,
                             runner=run)
    assert len(lines) == 2
    assert lines[0].endswith(b) and "30.0 GB" in lines[0]
    assert lines[1].endswith(c)
    assert [p for p, _ in run.calls] == [a, b, c]  # missing path skipped


def test_top_consumers_lists_unreadable_after_top(tmp_path):
    a, b = _dirs(tmp_path, "a", "b")
    run = _du_runner({a: 2 * GB_KB})  # b: permission denied, no output
    lines = dw.top_consumers([a, b], top=5, runner=run)
    assert lines[0].endswith(a)
    assert lines[1].endswith("%s (unreadable)" % b)


def test_top_consumers_dedupes_paths(tmp_path):
    (a,) = _dirs(tmp_path, "a")
    run = _du_runner({a: GB_KB})
    assert len(dw.top_consumers([a, a + "/"], runner=run)) == 1
    assert len(run.calls) == 1


def test_top_consumers_shares_one_time_budget(tmp_path):
    a, b, c = _dirs(tmp_path, "a", "b", "c")
    ticks = iter([0.0, 0.0, 50.0, 70.0])  # start, a, b, c
    run = _du_runner({a: GB_KB, b: GB_KB, c: GB_KB})
    lines = dw.top_consumers([a, b, c], budget_s=60, runner=run,
                             clock=lambda: next(ticks))
    assert [t for _, t in run.calls] == [60.0, 10.0]
    assert lines[-1].endswith("%s (skipped, time budget used)" % c)


def test_main_alert_includes_top_consumers(monkeypatch, tmp_path, sent):
    a, b = _dirs(tmp_path, "cache", "dev")
    monkeypatch.setattr(dw, "DEFAULT_CONSUMERS", (a,))
    monkeypatch.setattr(dw.subprocess, "run",
                        _du_runner({a: 76 * GB_KB, b: 5 * GB_KB}))
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 20.0))
    assert dw.main(["--state", str(tmp_path / "s.json"),
                    "--consumer", b]) == 0
    text = sent[0][1]
    assert "Top consumers (du):" in text
    assert text.index(a) < text.index(b)


def test_main_alert_still_sends_when_du_breaks(monkeypatch, tmp_path, sent):
    def boom(*a, **kw):
        raise RuntimeError("anything at all")

    monkeypatch.setattr(dw, "top_consumers", boom)
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 20.0))
    assert dw.main(["--state", str(tmp_path / "s.json")]) == 0
    assert len(sent) == 1
    assert "free space" in sent[0][1]
    assert "unavailable (RuntimeError)" in sent[0][1]


def test_main_healthy_and_top_zero_run_no_du(monkeypatch, tmp_path, sent):
    def no_du(*a, **kw):
        raise AssertionError("du must not run")

    monkeypatch.setattr(dw, "top_consumers", no_du)
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 200.0))
    assert dw.main(["--state", str(tmp_path / "h.json")]) == 0  # healthy
    monkeypatch.setattr(dw, "df_boot_gb", lambda mount="/": (100.0, 20.0))
    assert dw.main(["--state", str(tmp_path / "a.json"), "--top", "0"]) == 0
    assert len(sent) == 1 and "Top consumers" not in sent[0][1]


# --- unreadable consumers always shown (#9) ------------------------------

def test_du_gb_names_permission_denied():
    run = _du_runner({"/x": 0}, rc={"/x": 1})
    orig = run

    def with_stderr(cmd, **kw):
        r = orig(cmd, **kw)
        r.stderr = "du: /x/Data: Permission denied\n"
        return r

    assert dw.du_gb("/x", 5, with_stderr) == (0.0, "partial: permission denied")


def test_near_zero_partial_is_listed_as_unreadable(tmp_path):
    big = _dirs(tmp_path, "a", "b", "c", "d", "e", "f")
    (cache,) = _dirs(tmp_path, "AssetCache")
    sizes = {p: (i + 1) * GB_KB for i, p in enumerate(big)}
    sizes[cache] = 12  # a few KB readable, the rest denied
    run = _du_runner(sizes, rc={cache: 1})
    lines = dw.top_consumers([cache] + big, top=5, runner=run)
    assert len(lines) == 6
    assert lines[-1].endswith("%s (unreadable)" % cache)
    assert not any("0.0 GB" in ln for ln in lines)


def test_partial_outside_top_n_is_still_listed(tmp_path):
    a, b, c = _dirs(tmp_path, "a", "b", "c")
    run = _du_runner({a: 30 * GB_KB, b: 20 * GB_KB, c: 2 * GB_KB},
                     rc={c: 1})
    lines = dw.top_consumers([a, b, c], top=2, runner=run)
    assert len(lines) == 3
    assert lines[2].endswith("%s (partial)" % c) and "2.0 GB" in lines[2]


def test_clean_reads_outside_top_n_stay_hidden(tmp_path):
    a, b, c = _dirs(tmp_path, "a", "b", "c")
    run = _du_runner({a: 3 * GB_KB, b: 2 * GB_KB, c: 1 * GB_KB})
    lines = dw.top_consumers([a, b, c], top=2, runner=run)
    assert len(lines) == 2 and not any(ln.endswith(c) for ln in lines)
