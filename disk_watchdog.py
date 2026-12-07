#!/usr/bin/env python3
"""disk-watchdog — alert when the boot volume is low on space or growing fast.

Two alarms (defaults):
  1. free space below  --min-free-gb   (default 50 GB)
  2. used space grew more than --max-growth-gb (default 10 GB) across a
     window of at least --min-span-days (default 5) of recorded samples
     (the growth-rate alarm that would have caught the Nov-2026 disk
     regression in its first week).

State: a tiny local JSON file of {timestamp, used_gb, free_gb} samples,
pruned to --keep-days (default 14) and capped at MAX_SAMPLES. Malformed
samples are dropped on load. No hostnames, no paths.

Delivery: the fleet's existing Telegram mechanism,
~/.hermes/scripts/fleet/conduit-send.sh (credentials live in the Conduit
plugin's local config — nothing secret in this repo).

Exit 0 and silent when healthy. Exit 1 on alert-send failure or usage error.
Python 3.9+, stdlib only.
"""

import argparse
import json
import os
import subprocess
import sys
import time

CONDUIT_SEND = os.path.expanduser(
    "~/.hermes/scripts/fleet/conduit-send.sh")
DEFAULT_STATE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "disk-state.json")

# Where space usually goes on the mini. Measured with du only when an alarm
# fires. Content Caching's own CacheUsed figure is not used: APFS clones make
# it overcount, while du agrees with the df numbers the alarms are based on.
DEFAULT_CONSUMERS = (
    "/Library/Application Support/Apple/AssetCache",
    "/Library/Developer",
    "/private/var/folders",
    "~/Library/Caches",
    "~/Library/Developer",
    "~/Library/Containers",
    "~/Library/Application Support",
    "~/Downloads",
    "~/.Trash",
)
DU_BUDGET_S = 60.0          # total time for all du calls in one alert
MIN_PARTIAL_GB = 0.1        # a partial read below this is reported unreadable


def df_boot_gb(mount="/"):
    """Return (used_gb, free_gb) for the mount from `df -k`."""
    out = subprocess.run(["df", "-k", mount], capture_output=True,
                         text=True, check=True).stdout
    lines = out.strip().splitlines()
    if len(lines) < 2:
        raise ValueError("unexpected df output for %r" % mount)
    cols = lines[-1].split()
    # macOS/Linux df -k: Filesystem N-blocks Used Avail Capacity ...
    used, avail = int(cols[2]), int(cols[3])
    gb = 1024 ** 3
    return round(used * 1024 / gb, 2), round(avail * 1024 / gb, 2)


MAX_SAMPLES = 2000          # ~500 days at one run every 6 h
CLOCK_SKEW_S = 3600         # tolerate a sample this far in the future


def _is_num(x):
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and x == x and x not in (float("inf"), float("-inf")))


def _valid_sample(s, cutoff, latest):
    return (isinstance(s, dict)
            and _is_num(s.get("ts")) and _is_num(s.get("used_gb"))
            and cutoff <= s["ts"] <= latest)


def load_state(path, keep_days, now=None, max_samples=MAX_SAMPLES):
    """Load samples, oldest first.

    Drops anything malformed (a corrupt file or a corrupt sample is
    ignored, never fatal), samples older than keep_days, and samples
    stamped in the future. Keeps at most the newest max_samples.
    """
    samples = []
    if os.path.exists(path):
        try:
            with open(path) as fh:
                samples = json.load(fh)
        except (ValueError, OSError):
            samples = []
    if not isinstance(samples, list):
        samples = []
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400
    kept = [s for s in samples
            if _valid_sample(s, cutoff, now + CLOCK_SKEW_S)]
    kept.sort(key=lambda s: s["ts"])
    return kept[-max_samples:] if max_samples > 0 else []


def save_state(path, samples):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(samples, fh)
    os.replace(tmp, path)


def check(samples, free_gb, used_gb, now,
          min_free_gb=50.0, max_growth_gb=10.0,
          window_days=7.0, min_span_days=5.0):
    """Return list of alarm strings for the current reading."""
    alarms = []
    if free_gb < min_free_gb:
        alarms.append("free space %.1f GB < %.0f GB" % (free_gb, min_free_gb))
    # growth-rate: compare against the oldest sample within the window that
    # is at least min_span_days old (falls back to oldest known sample so a
    # fresh state file still converges once enough history exists).
    lo = now - window_days * 86400
    candidates = [s for s in samples if lo <= s.get("ts", 0) <= now]
    if candidates:
        base = None
        for s in candidates:  # oldest first (state is append-ordered)
            if now - s["ts"] >= min_span_days * 86400:
                base = s
                break
        if base is None:
            base = candidates[0]
        span_days = (now - base["ts"]) / 86400
        if span_days >= min_span_days:
            growth = used_gb - base["used_gb"]
            if growth > max_growth_gb:
                alarms.append(
                    "used space grew +%.1f GB over %.1f days "
                    "(> %.0f GB/%dd)" % (growth, span_days, max_growth_gb,
                                         int(window_days)))
    return alarms


def du_gb(path, timeout, runner=subprocess.run):
    """Return (size_gb, note) for path via `du -skx`.

    note is "" for a clean read, "partial" when du could not read part of
    the tree (the size is then a lower bound; "partial: permission denied"
    when that is why), or a reason ("unreadable", "timed out") with size_gb
    None. Never raises.
    """
    try:
        r = runner(["du", "-skx", path], capture_output=True, text=True,
                   timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timed out"
    except (OSError, ValueError):
        return None, "unreadable"
    try:
        kb = int(r.stdout.strip().splitlines()[-1].split()[0])
    except (IndexError, ValueError, AttributeError):
        return None, "unreadable"
    if r.returncode == 0:
        return round(kb / (1024 ** 2), 1), ""
    denied = "permission denied" in (getattr(r, "stderr", "") or "").lower()
    return (round(kb / (1024 ** 2), 1),
            "partial: permission denied" if denied else "partial")


def top_consumers(paths, top=5, budget_s=DU_BUDGET_S, runner=subprocess.run,
                  clock=time.monotonic):
    """Alert lines for the largest of paths, biggest first. Never raises.

    Missing paths are skipped. Every path du could not fully read is listed
    whatever its size: a partial read in the top entries keeps its rank, the
    rest follow them, and a partial read of almost nothing is reported as
    unreadable. So a cache cron cannot see is never silently left out.
    """
    deadline = clock() + budget_s
    sized, failed, seen = [], [], set()
    for label in paths:
        path = os.path.realpath(os.path.expanduser(label))
        if path in seen or not os.path.exists(path):
            continue
        seen.add(path)
        left = deadline - clock()
        if left <= 0:
            failed.append((label, "skipped, time budget used"))
            continue
        gb, note = du_gb(path, left, runner)
        if gb is None:
            failed.append((label, note))
        elif note and gb < MIN_PARTIAL_GB:
            failed.append((label, note.replace("partial", "unreadable", 1)))
        else:
            sized.append((gb, label, note))
    sized.sort(key=lambda x: -x[0])
    n = max(top, 0)
    shown = sized[:n] + [e for e in sized[n:] if e[2]]
    lines = ["%7.1f GB  %s%s" % (gb, label, " (%s)" % note if note else "")
             for gb, label, note in shown]
    lines += ["      ?     %s (%s)" % (label, why) for label, why in failed]
    return lines


def notify(subject, text):
    """Send via the fleet's conduit-send shim (Telegram delivery)."""
    return subprocess.run([CONDUIT_SEND, "--subject", subject, text],
                          capture_output=True, text=True, timeout=60)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--min-free-gb", type=float, default=50.0)
    p.add_argument("--max-growth-gb", type=float, default=10.0)
    p.add_argument("--window-days", type=float, default=7.0)
    p.add_argument("--min-span-days", type=float, default=5.0)
    p.add_argument("--keep-days", type=float, default=14.0)
    p.add_argument("--state", default=DEFAULT_STATE)
    p.add_argument("--mount", default="/System/Volumes/Data")
    p.add_argument("--test-alert", action="store_true",
                   help="send a canary alert to Telegram and exit")
    p.add_argument("--consumer", action="append", default=[],
                   metavar="PATH",
                   help="extra directory to size in alerts (repeatable)")
    p.add_argument("--top", type=int, default=5,
                   help="largest consumers to list in an alert (0 = off)")
    args = p.parse_args(argv)
    need = max(args.window_days, args.min_span_days)
    if args.keep_days < need:
        p.error("--keep-days (%g) must be at least --window-days and "
                "--min-span-days (%g), or the growth alarm can never fire"
                % (args.keep_days, need))

    if args.test_alert:
        used, free = df_boot_gb(args.mount)
        r = notify("disk-watchdog TEST",
                   "Canary from disk-watchdog: delivery path works. "
                   "Free %.1f GB / used %.1f GB on %s."
                   % (free, used, args.mount))
        if r.returncode != 0:
            sys.stderr.write(r.stderr or "conduit-send failed\n")
            return 1
        print("test alert accepted")
        return 0

    used, free = df_boot_gb(args.mount)
    now = time.time()
    samples = load_state(args.state, args.keep_days, now=now)
    alarms = check(samples, free, used, now,
                   min_free_gb=args.min_free_gb,
                   max_growth_gb=args.max_growth_gb,
                   window_days=args.window_days,
                   min_span_days=args.min_span_days)
    samples.append({"ts": now, "used_gb": used, "free_gb": free})
    samples = samples[-MAX_SAMPLES:]
    save_state(args.state, samples)

    if alarms:
        text = ("disk-watchdog on the mini:\n" +
                "\n".join("- " + a for a in alarms) +
                "\nCurrent: %.1f GB free / %.1f GB used." % (free, used))
        if args.top > 0:
            try:
                lines = top_consumers(
                    list(DEFAULT_CONSUMERS) + args.consumer, top=args.top)
            except Exception as e:  # the alert must go out regardless
                lines = ["unavailable (%s)" % type(e).__name__]
            if lines:
                text += "\nTop consumers (du):\n" + "\n".join(lines)
        r = notify("disk-watchdog", text)
        if r.returncode != 0:
            sys.stderr.write(r.stderr or "conduit-send failed\n")
            return 1
        print("\n".join(alarms))
    return 0


def demo():
    """Assert-based self-check: thresholds, growth window, state pruning."""
    now = time.time()
    day = 86400.0
    # healthy
    assert check([{"ts": now - 6 * day, "used_gb": 100.0}],
                 free_gb=80.0, used_gb=100.0, now=now) == []
    # low free space
    assert check([], free_gb=40.0, used_gb=100.0, now=now) != []
    # fast growth over 6 days
    a = check([{"ts": now - 6 * day, "used_gb": 100.0}],
              free_gb=80.0, used_gb=112.0, now=now)
    assert any("grew" in x for x in a), a
    # slow growth over 6 days -> no growth alarm
    assert check([{"ts": now - 6 * day, "used_gb": 100.0}],
                 free_gb=80.0, used_gb=105.0, now=now) == []
    # too little history (2 days) -> no growth alarm even if +20 GB
    assert check([{"ts": now - 2 * day, "used_gb": 100.0}],
                 free_gb=80.0, used_gb=120.0, now=now) == []
    # state pruning
    import tempfile
    fd, path = tempfile.mkstemp()
    os.close(fd)
    try:
        os.unlink(path)
        save_state(path, [{"ts": now - 20 * day, "used_gb": 1.0},
                          {"ts": now - 1 * day, "used_gb": 2.0}])
        assert len(load_state(path, keep_days=14)) == 1
    finally:
        if os.path.exists(path):
            os.unlink(path)
    print("demo: all self-checks passed")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--demo":
        demo()
    else:
        sys.exit(main())
