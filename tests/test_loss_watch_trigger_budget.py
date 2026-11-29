"""The loss watch must finish INSIDE the harness trigger cap, or fail silently.

Regression guard for the 2026-11-29 false wake.

The cron trigger that runs ``scripts/loss_watch.py`` is hard-capped at 30 s by the
harness (opencrabs ``TriggerRunner::default``, ``src/cron/trigger.rs:88``) and FAILS
OPEN on overrun: the job executes anyway, with the prompt's unconditional
"messages are sitting in real groups unmoderated" text delivered as fact. At
06:15:39Z the unbounded envelope (3 attempts x 90 s + backoff = 277 s per call,
three calls) overran, and a store holding ZERO unmoderated rows produced a wake
costing 242,679 tokens.

Two properties are locked here:

1. The retry envelope fits under the cap, run-wide — not per call. A per-call
   deadline multiplies by the number of remote legs and still overruns.
2. A quiet read emits NOTHING, so the ``non_empty`` trigger gate short-circuits
   and the job costs 0 tokens. A trigger wrapper that echoes on timeout (the
   retired ``[ $rc -eq 124 ] && echo ...`` form) manufactures output from a
   non-event and fires the job.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "loss_watch.py"

# The harness ceiling. Nothing this script does may outlive it.
TRIGGER_CAP_S = 30


@pytest.fixture(scope="module")
def lw():
    sys.path.insert(0, str(REPO / "scripts"))
    import loss_watch

    return loss_watch


def test_envelope_fits_under_the_cap(lw):
    """Nominal worst case and the hard budget both sit inside 30 s."""
    nominal = lw.RETRY_ATTEMPTS * lw.REMOTE_TIMEOUT_S + sum(lw.RETRY_BACKOFF_S)
    assert lw.DEADLINE_S < TRIGGER_CAP_S, (
        f"DEADLINE_S={lw.DEADLINE_S} does not fit the {TRIGGER_CAP_S}s trigger cap"
    )
    assert nominal < TRIGGER_CAP_S, (
        f"nominal envelope {nominal}s does not fit the {TRIGGER_CAP_S}s trigger cap"
    )


def test_budget_is_run_wide_not_per_call(lw, monkeypatch):
    """Three hanging legs must together stay inside the budget, not 3x it.

    The old code applied a deadline per ``remote()`` call, so the worst case was
    the budget multiplied by every leg the script runs. This drives the real
    ``remote()`` against an unroutable host so the transport genuinely fails.
    """
    monkeypatch.setattr(lw, "SSH_TARGET", "192.0.2.1")  # TEST-NET-1
    monkeypatch.setattr(lw, "_RUN_DEADLINE", time.monotonic() + lw.DEADLINE_S)

    started = time.monotonic()
    for _ in range(3):
        rc, _out, _err = lw.remote("true")
        assert rc in (124, 255), f"unexpected rc={rc}"
    elapsed = time.monotonic() - started

    assert elapsed < TRIGGER_CAP_S, (
        f"three legs took {elapsed:.1f}s — the budget is not run-wide"
    )


def test_quiet_read_emits_nothing(tmp_path):
    """rc=1 with zero bytes on BOTH streams: the gate skips, the job costs 0 tokens."""
    state = tmp_path / "state.json"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--state", str(state)],
        capture_output=True,
        text=True,
        timeout=TRIGGER_CAP_S,
    )
    if proc.returncode == 2:  # store unreachable in this environment
        pytest.skip(f"store unreadable: {proc.stderr.strip()[:120]}")
    assert proc.returncode == 1, f"expected quiet (rc=1), got {proc.returncode}"
    assert proc.stdout == "", f"quiet run wrote stdout: {proc.stdout!r}"
    assert proc.stderr == "", f"quiet run wrote stderr: {proc.stderr!r}"


def test_real_loss_still_fires(lw, monkeypatch, tmp_path):
    """POSITIVE CONTROL: a genuine loss must still fire at rc=0 with output.

    The 2026-11-29 fix bounds the retry envelope and makes a read failure report
    itself as BLIND rather than as loss. The failure mode that would be worse
    than the original bug is a fix that silences the alarm. This drives the real
    ``main()`` against a stubbed store that DOES hold an unmoderated row, and
    asserts the job still wakes.

    Also pins the safety property the silence rests on: ``read_losses`` must
    RAISE on a failed read, never return an empty row list, because an empty
    list is indistinguishable from "nothing is unmoderated".
    """
    fake_out = "111|222|1|2026-11-29 06:00:00+00|2026-11-29 06:05:00+00|1|Some Group\n"

    def fake_remote(script, timeout=None, stdin=None):
        return 0, fake_out, ""

    monkeypatch.setattr(lw, "remote", fake_remote)
    monkeypatch.setattr(lw, "read_cause_count", lambda _w: 0)
    monkeypatch.setattr(lw, "DEFAULT_STATE", str(tmp_path / "s.json"))
    monkeypatch.setattr(
        sys,
        "argv",
        ["loss_watch.py", "--state", str(tmp_path / "s.json"), "--force"],
    )

    rc = lw.main()
    assert rc == 0, f"a real loss must wake the job, got rc={rc}"


def test_failed_read_raises_not_empty(lw, monkeypatch):
    """A failed read must RAISE, never return [].

    Returning [] would take the ``if not rows: return 1`` branch — a silent
    all-clear manufactured from a failed observation, which is the exact false
    negative this watchdog exists to prevent.
    """
    monkeypatch.setattr(lw, "remote", lambda *a, **k: (255, "", "ssh: connect failed"))
    with pytest.raises(RuntimeError):
        lw.read_losses(240, 10)


def test_trigger_cmd_carries_no_timeout_echo():
    """The wrapper must not manufacture output from a timeout.

    ``[ $rc -eq 124 ] && echo "TIMEOUT ..."`` under ``trigger_on=non_empty`` turns
    a failed observation into a firing job — the same false-alarm class.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    assert "timeout 1800" not in src
    # The echo-on-timeout pattern belongs to the cron wrapper, so assert on the
    # shipped job definition when it is reachable.
    try:
        import sqlite3

        db = Path.home() / ".opencrabs" / "profiles" / "ops" / "opencrabs.db"
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute(
            "SELECT trigger_cmd FROM cron_jobs WHERE name='ai-antispam-loss-watch'"
        ).fetchone()
        con.close()
    except Exception:  # noqa: BLE001 — DB absent outside the ops host
        pytest.skip("cron DB not readable here")
    if not row:
        pytest.skip("job not present in this DB")
    cmd = row[0] or ""
    assert "echo" not in cmd, f"trigger wrapper still echoes on failure: {cmd}"
    assert "timeout 1800" not in cmd, f"dead-weight timeout under a 30s cap: {cmd}"
