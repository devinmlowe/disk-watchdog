# disk-watchdog

Minimal disk-space watchdog for a macOS host (the mini). One stdlib-only
Python script, Python 3.9+ compatible, no dependencies.

## Alarms

1. **Low free space** — free below `--min-free-gb` (default 50 GB).
2. **Growth-rate** — used space grew more than `--max-growth-gb`
 (default 10 GB) across a window of at least `--min-span-days`
 (default 5) of recorded samples. This is the alarm that catches a
 regression in its first week, before free space gets critical.

Default mount: `/System/Volumes/Data` (the APFS Data volume — the read-only
system snapshot at `/` does not reflect real usage).

## Behavior

- Healthy → exit 0, no output, no message.
- Alarmed → posts a Telegram alert via the fleet's existing delivery shim
  (`~/.hermes/scripts/fleet/conduit-send.sh`; credentials live in the local
  Conduit plugin config — **no secrets in this repo, ever**).
- Alarmed → the alert also lists the top 5 consumers by `du -skx` from a
  built-in list (Content Caching's AssetCache, Library caches and developer
  data, Downloads, Trash, …) plus any `--consumer PATH`. du is used rather
  than Content Caching's own CacheUsed figure, which APFS clones inflate.
  All du calls share a 60 s budget; a path du can't fully read is marked
  `partial` or `unreadable` (AssetCache may need root or Full Disk Access
  under cron) and is always listed, even outside the top N, so a blind
  spot stays visible. A du failure never stops the alert. Healthy runs never
  call du.
- State: a small local JSON file (`disk-state.json`, gitignored) of
  `{timestamp, used_gb, free_gb}` samples, pruned to 14 days. No hostnames,
  no paths.

## Usage

```sh
python3 disk_watchdog.py                  # real thresholds, cron-friendly
python3 disk_watchdog.py --test-alert     # canary message through Telegram
python3 disk_watchdog.py --min-free-gb 10000   # impossible threshold: force alarm
python3 disk_watchdog.py --demo           # assert-based self-check
python3 -m pytest -q                      # tests
ruff check .                              # lint (rules pinned in ruff.toml)
```

Options: `--min-free-gb --max-growth-gb --window-days --min-span-days
--keep-days --state PATH --mount PATH --consumer PATH (repeatable)
--top N (0 turns the breakdown off)`.

## Deployment on the mini

Hermes cron job (`no_agent`, every 6h), script symlinked under
`~/.hermes/scripts/` pointing at the working clone in `~/src/disk-watchdog`:

```sh
hermes cron create --name disk-watchdog --script disk-watchdog.py \
  --no-agent --deliver local --failure-deliver telegram:<chat-id from existing local config> 'every 6h'
```

## CI

Dustin-simulator pattern: `pr-title` + `scan` (pii-guard) + `test` +
`agent-review` (reads PR diffs via a model; `pull_request_target` gated by a
repo Actions policy). No container, no release job.
