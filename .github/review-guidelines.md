# Review guidelines for disk-watchdog

The agent reviewer reads this file from main. It describes what this
project cares about. A pull request cannot change it for its own review.

## What the project is

One stdlib-only Python script, `disk_watchdog.py`, that a scheduler on a
macOS host runs every 6 hours. It records a disk sample to a small local
state file and sends an alert through the fleet's existing delivery shim
when free space is low or used space grows too fast. Tests are in
`test_disk_watchdog.py`; `python3 disk_watchdog.py --demo` is a self-check.

## Blockers

Report these as blockers when you can point at the lines:

- **Missed alarm.** A change that lets a low-free or fast-growth reading
  pass without an alert, or makes an alert failure exit 0.
- **Noise when healthy.** A healthy run must exit 0 and print nothing, so
  the scheduler stays quiet. Any new output, alert or nonzero exit on the
  healthy path is a blocker.
- **Secrets or endpoints in the repo.** Tokens, API keys, chat IDs,
  hostnames, IP addresses, tailnet names, email addresses or home-directory
  paths of a real user. Real values live only in gitignored local files or
  the host's existing config. Placeholders such as `<chat-id>` are fine.
- **New dependencies.** Anything outside the Python standard library,
  including in tests beyond `pytest`.
- **Python 3.9 incompatibility.** The host runs the system Python 3.9.
  `match`, `X | Y` type unions at runtime, `zip(strict=...)`, and other
  3.10+ features are blockers, even though CI runs 3.10.
- **Losing or corrupting state.** Writes to the state file must stay
  atomic (write a temp file, then `os.replace`), and an unreadable state
  file must not crash the run.
- **Tests that touch the real world.** Tests must not send a real alert,
  call the real delivery shim, or write outside a temp directory.

## Concerns

- Behaviour changes without a test.
- Changes to default thresholds (50 GB free, 10 GB growth, 7-day window,
  5-day minimum span) that the description does not explain.
- New scheduler or service units (LaunchAgents, launchd plists, systemd
  units). Deployment is a single scheduler entry on the host, kept outside
  this repo.

## Not findings

- Style that ruff accepts.
- `%`-formatting versus f-strings.
