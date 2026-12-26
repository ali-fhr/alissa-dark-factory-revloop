"""The janitor on a full volume (issue #253).

On 2026-12-26 the 4R7e fleet's revloop seat reached 100%: four merged PRs'
`REVIEW-pr<N>` folders (~7 GB apiece) sat "inside the grace" for three
sweeps, and nothing stopped a new round from adding another. Here:

* a merged PR's folder inside the grace is reclaimed as a finished review --
  also on a hub whose directory differs in case from the repo slug, and with
  the ledger spelling the repo two ways -- and a round whose session ended by
  itself an hour ago (no `reaps` row) no longer hides it as "inside the
  grace" (the 0.31.43 hold that the seat was running);
* every sweep counts the folders it asked about and the PR reads by answer
  (open / merged / closed / failed), and a failed read keeps its folder;
* at or above `janitor_critical_pct` (92 by default) every folder no guard
  holds goes, oldest first, regardless of grace, at once, until the volume is
  back under the line -- and no round is spawned above it;
* a ledger write that fails on the full volume raises the ledger-unwritable
  Needs-you at once."""

from __future__ import annotations

import logging
import sqlite3
import time

import pytest

from alissa.tools.github.revloop import janitor as janitor_mod
from alissa.tools.github.revloop.alissa import ManagedSession
from alissa.tools.github.revloop.config import Config
from alissa.tools.github.revloop.janitor import Guard, sweep
from alissa.tools.github.revloop.loop import Action, ReviewWatcher
from alissa.tools.github.revloop.state import State
from test_janitor import (
    FLEET_GRACE, HOUR, NOW, PrStates, Runner, folder, make_hub, spawn_row,
    young_checkout,
)
from test_loop import NUMBER, OWNER, REPO, FakeAlissa, FakeGitHub, make_pr, watcher

MINUTE = 60


@pytest.fixture
def disk(monkeypatch):
    """The workspace volume's used percentage, as every janitor read sees it:
    set `disk.pct`, or `disk.fn` for a reading that moves."""

    class Disk:
        pct = 50.0
        fn = None

        def __call__(self, path):
            return self.fn() if self.fn is not None else self.pct

    reading = Disk()
    monkeypatch.setattr(janitor_mod, "disk_used_pct", reading)
    return reading


def seat(tmp_path, *, hub_name="widgets", **config):
    root = tmp_path / "ws"
    hub = make_hub(root, hub_name)
    cfg = Config(workspace_root=root, hub_template="{root}/{repo}/main",
                 state_path=tmp_path / "state.db", **config)
    alissa = FakeAlissa()
    w = ReviewWatcher(cfg, github=FakeGitHub(make_pr(), []), alissa=alissa,
                      state=State(cfg.state_db))
    return w, alissa, hub


def sweep_line(caplog):
    (line,) = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("janitor: removed")]
    return line


# -- 1. the finished-review miss ----------------------------------------------


def test_the_2026_12_26_shape_a_merged_prs_folder_goes_as_a_finished_review(
    tmp_path, disk, caplog
):
    """The seat's shape: hub `4R7-Engine-Workers` (the slug is lowercase), a
    60-minute grace, PR #488 merged, its round-1 session gone by itself an
    hour ago with no `reaps` row -- inside 0.31.43's 90-minute
    STALE_ROUND_SECONDS hold, which counted the folder as "inside the grace"
    and never asked whether the review was finished. Reclaimed now, and the
    sweep line says which read decided it."""
    w, _, hub = seat(tmp_path, hub_name="4R7-Engine-Workers", janitor_grace_minutes=60)
    w.github = FakeGitHub(make_pr(state="closed", merged=True), [])
    own = hub / "REVIEW-pr488"
    session = "review-4r7-engine-workers-pr488-r1-aaaaaa"
    w.state.record_spawn(repo="acme/4R7-Engine-Workers", number=488, round_=1,
                         head_sha="s", session=session, task_ref=None,
                         folder=str(own))
    w.state._db.execute("UPDATE spawns SET spawned_at = ?", (int(time.time() - HOUR),))
    w.state._db.commit()
    young_checkout(hub, "REVIEW-pr488", hours=1 / 3).rename(own)
    assert not w.state.is_reaped(session)

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert result is not None and not own.exists()
    assert result.reclaimed == {
        "4r7-engine-workers": {janitor_mod.RECLAIM_FINISHED: 1}
    }
    line = sweep_line(caplog)
    assert "(1 finished review, 0 past grace)" in line
    assert line.endswith(
        "; 1 folder(s) asked about (0 unattributed, 0 over the read cap); "
        "1 PR read(s): 0 open, 1 merged, 0 closed, 0 failed"
    )


def test_a_hub_whose_case_differs_and_two_ledger_spellings_still_attribute(tmp_path):
    """GitHub names are case-insensitive, the ledger is not: a row spelled
    `acme/4R7-Engine-Workers` and one spelled `acme/4r7-engine-workers`
    (a recorded folder under a lowercase hub path too) are ONE PR. Before
    issue #253 the two spellings made each PR ambiguous, so every folder of
    the hub stayed under the grace."""
    hub = make_hub(tmp_path, "4R7-Engine-Workers")
    lower_hub = tmp_path / "4r7-engine-workers"
    checkout = folder(hub / "REVIEW-pr488", age=20 * MINUTE)
    scratch = folder(hub / "main" / ".review-scratch-pr494-r2", age=20 * MINUTE)
    rows = [
        spawn_row(488, 1, None, lower_hub / "REVIEW-pr488", repo="acme/4R7-Engine-Workers"),
        spawn_row(488, 2, None, lower_hub / "REVIEW-pr488", repo="acme/4r7-engine-workers"),
        spawn_row(494, 1, None, None, repo="acme/4R7-Engine-Workers"),
        spawn_row(494, 2, None, None, repo="ACME/4r7-engine-workers"),
    ]
    states = PrStates({("acme/4R7-Engine-Workers", 488): "merged",
                       ("acme/4R7-Engine-Workers", 494): "closed"})
    finished = janitor_mod.FinishedReviews(rows, states)

    result = sweep([hub], Guard(), grace_seconds=FLEET_GRACE, now=NOW,
                   runner=Runner(), finished=finished)

    assert not checkout.exists() and not scratch.exists()
    assert result.reclaimed == {"4r7-engine-workers": {janitor_mod.RECLAIM_FINISHED: 2}}
    assert sorted(states.reads) == [("acme/4R7-Engine-Workers", 488),
                                    ("acme/4R7-Engine-Workers", 494)]
    assert finished.answered(janitor_mod.PR_MERGED) == 1
    assert finished.answered(janitor_mod.PR_CLOSED) == 1


def test_two_owners_sharing_a_slug_are_still_unattributed(tmp_path):
    """The case fold merges spellings of ONE repo, never two owners."""
    hub = make_hub(tmp_path, "widgets")
    scratch = folder(hub / "main" / ".review-scratch-pr5-r1", age=20 * MINUTE)
    rows = [spawn_row(5, repo="acme/widgets"), spawn_row(5, repo="other/Widgets")]
    states = PrStates({("acme/widgets", 5): "merged", ("other/Widgets", 5): "merged"})
    finished = janitor_mod.FinishedReviews(rows, states)

    sweep([hub], Guard(), grace_seconds=FLEET_GRACE, now=NOW, runner=Runner(),
          finished=finished)

    assert scratch.is_dir() and states.reads == []
    assert finished.read_summary().startswith(
        "; 1 folder(s) asked about (1 unattributed, 0 over the read cap); 0 PR read(s)"
    )


# -- 2. the per-sweep PR-read counts --------------------------------------------


def test_each_read_is_counted_by_answer_and_a_failed_read_keeps_its_folder(tmp_path):
    hub = make_hub(tmp_path)
    paths = {n: folder(hub / f"REVIEW-pr{n}", age=20 * MINUTE) for n in (1, 2, 3, 4)}
    nameless = folder(hub / "REVIEW-TASK-99", age=20 * MINUTE)
    rows = [spawn_row(n) for n in (1, 2, 3, 4)]
    states = PrStates({("acme/widgets", 1): "open", ("acme/widgets", 2): "merged",
                       ("acme/widgets", 3): "closed"})  # 4: None, a failed read
    finished = janitor_mod.FinishedReviews(rows, states)

    result = sweep([hub], Guard(), grace_seconds=FLEET_GRACE, now=NOW,
                   runner=Runner(), finished=finished)

    assert paths[1].is_dir(), "open: the grace keeps protecting it"
    assert not paths[2].exists() and not paths[3].exists()
    assert paths[4].is_dir(), "a failed read is not finished"
    assert nameless.is_dir()
    assert result.fresh == 3
    assert finished.asked == 5
    assert [finished.answered(a) for a in (janitor_mod.PR_OPEN, janitor_mod.PR_MERGED,
                                           janitor_mod.PR_CLOSED, janitor_mod.PR_FAILED)
            ] == [1, 1, 1, 1]
    assert finished.read_summary() == (
        "; 5 folder(s) asked about (1 unattributed, 0 over the read cap); "
        "4 PR read(s): 1 open, 1 merged, 1 closed, 1 failed"
    )


def test_reads_past_the_cap_are_counted_not_silent(tmp_path):
    hub = make_hub(tmp_path)
    for n in (1, 2, 3):
        folder(hub / f"REVIEW-pr{n}", age=20 * MINUTE)
    finished = janitor_mod.FinishedReviews(
        [spawn_row(n) for n in (1, 2, 3)],
        PrStates({("acme/widgets", n): "open" for n in (1, 2, 3)}),
        max_lookups=1,
    )

    sweep([hub], Guard(), grace_seconds=FLEET_GRACE, now=NOW, runner=Runner(),
          finished=finished)

    assert finished.read_summary() == (
        "; 3 folder(s) asked about (0 unattributed, 2 over the read cap); "
        "1 PR read(s): 1 open, 0 merged, 0 closed, 0 failed"
    )


def test_the_watcher_reads_merged_and_closed_apart(tmp_path, disk):
    w, _, _ = seat(tmp_path)
    finished = w._janitor_finished(time.time())
    for pr, answer in ((make_pr(state="closed", merged=True), janitor_mod.PR_MERGED),
                       (make_pr(state="closed"), janitor_mod.PR_CLOSED),
                       (make_pr(), janitor_mod.PR_OPEN)):
        w.github = FakeGitHub(pr, [])
        assert finished._pr_state("acme/widgets", 7) == answer


# -- 3. the critical floor ------------------------------------------------------


def floor_sweep(hubs, guard, *, readings, **kw):
    """A sweep whose volume reads `readings` in turn (the last repeats)."""
    seq = list(readings)

    def critical():
        return seq.pop(0) if len(seq) > 1 else seq[0]

    return sweep(hubs, guard, grace_seconds=FLEET_GRACE, now=NOW, runner=Runner(),
                 under_critical=critical, **kw)


def test_at_the_critical_line_unheld_folders_go_oldest_first_and_held_stay(tmp_path):
    hub = make_hub(tmp_path)
    held = folder(hub / "REVIEW-pr7", age=50 * MINUTE)  # the oldest, but held
    oldest = folder(hub / "REVIEW-pr1", age=40 * MINUTE)
    middle = folder(hub / "main" / ".review-scratch-pr2-r1", age=30 * MINUTE)
    youngest = folder(hub / "main" / "REVIEW-TASK-3", age=10 * MINUTE)
    guard = Guard()
    guard.hold("acme/widgets", 7, None, folder=held)

    # Critical at the start and before the first two removals; under the line
    # before the third.
    result = floor_sweep([hub], guard, readings=[True, True, True, False])

    assert held.is_dir()
    assert not oldest.exists() and not middle.exists()
    assert youngest.is_dir(), "back under the line: the grace holds again"
    assert result.critical is True
    assert [p for p, _ in result.removed] == [oldest, middle]
    assert result.reclaimed == {"widgets": {janitor_mod.RECLAIM_CRITICAL: 2}}
    assert result.critical_bytes == result.freed > 0
    assert result.fresh == 1 and [p for p, _ in result.held] == [held]
    assert janitor_mod.hub_summary(result) == (
        "; per hub: widgets 0 finished review, 0 past grace, 2 critical floor, 1 held"
    )


def test_under_the_critical_line_the_floor_removes_nothing(tmp_path):
    hub = make_hub(tmp_path)
    young = folder(hub / "REVIEW-pr1", age=10 * MINUTE)

    result = floor_sweep([hub], Guard(), readings=[False])

    assert young.is_dir() and result.critical is False and result.fresh == 1


def test_a_dry_run_at_the_critical_line_reports_every_unheld_folder(tmp_path):
    hub = make_hub(tmp_path)
    paths = [folder(hub / f"REVIEW-pr{n}", age=n * MINUTE) for n in (1, 2, 3)]

    result = floor_sweep([hub], Guard(), readings=[True, False], dry_run=True)

    assert all(p.is_dir() for p in paths)
    assert [p for p, _ in result.would_remove] == paths[::-1], "oldest first"
    assert result.reclaimed_count(janitor_mod.RECLAIM_CRITICAL) == 3


def test_the_floor_keeps_the_per_sweep_bound(tmp_path):
    hub = make_hub(tmp_path)
    for n in range(4):
        folder(hub / f"REVIEW-pr{n}", age=(n + 1) * MINUTE)

    result = floor_sweep([hub], Guard(), readings=[True], max_removals=3)

    assert len(result.removed) == 3 and result.deferred == 1


def test_the_watcher_sweeps_at_once_and_warns_with_count_and_bytes(tmp_path, disk, caplog):
    """Above the line, ahead of the 10-minute interval: the sweep runs on the
    pass that reads it, removes the unheld folders whatever their age (a day's
    grace here, the pressure grace two hours), keeps a live round's folder,
    and says so in one WARNING with the count and the bytes."""
    w, alissa, hub = seat(tmp_path)
    session = "review-widgets-pr7-r1-aaaaaa"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session=session, task_ref=None, folder=str(hub / "REVIEW-pr7"))
    alissa.sessions = [ManagedSession(name=session, status="busy")]
    held = young_checkout(hub, "REVIEW-pr7", hours=1)
    held.rename(hub / "REVIEW-pr7")
    held = hub / "REVIEW-pr7"

    disk.pct = 50.0
    assert w._run_janitor() is not None, "the first sweep, under every line"
    first = young_checkout(hub, "REVIEW-pr1", hours=0.5)
    second = young_checkout(hub, "REVIEW-pr2", hours=0.25)
    assert w._run_janitor() is None, "inside the interval, under the line: no sweep"

    disk.pct = 95.0
    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert result is not None and result.critical
    assert not first.exists() and not second.exists() and held.is_dir()
    (line,) = [r for r in caplog.records if "critical line" in r.getMessage()
               and "folder(s)" in r.getMessage()]
    assert line.levelno == logging.WARNING
    message = line.getMessage()
    assert "the 92% critical line — removed 2 folder(s) (8.0 KiB)" in message
    assert "1 held by a live round kept" in message

    # It freed bytes, so the next pass may sweep at once again; one that
    # frees nothing waits for the interval.
    assert w._run_janitor() is not None
    assert w._run_janitor() is None


def test_the_floor_stops_once_the_volume_is_back_under_the_line(tmp_path, disk):
    w, _, hub = seat(tmp_path)
    folders = [young_checkout(hub, f"REVIEW-pr{n}", hours=h)
               for n, h in ((1, 0.5), (2, 0.4), (3, 0.3))]
    # Each removal frees two points: 94 -> 92 -> 90.
    disk.fn = lambda: 88.0 + 2 * sum(p.exists() for p in folders)

    result = w._run_janitor()

    assert result is not None
    assert [p.exists() for p in folders] == [False, False, True]
    assert result.reclaimed_count(janitor_mod.RECLAIM_CRITICAL) == 2


def test_a_zero_critical_line_is_off(tmp_path, disk):
    w, _, hub = seat(tmp_path, janitor_critical_pct=0)
    young = young_checkout(hub, "REVIEW-pr1", hours=0.5)
    disk.pct = 99.0

    result = w._run_janitor()

    assert young.is_dir() and result is not None and result.critical is False
    assert w._critical_volume_pct() is None


# -- 4. admission: no spawn above the line --------------------------------------


def spawn_watcher(tmp_path, **config):
    (tmp_path / REPO / "main").mkdir(parents=True)
    cfg = Config(workspace_root=tmp_path, hub_template="{root}/{repo}/main",
                 state_path=tmp_path / "state.db", round_cap=3, **config)
    return watcher(cfg, make_pr(), [])


def test_no_round_is_spawned_above_the_critical_line(tmp_path, disk, caplog):
    w, _, al = spawn_watcher(tmp_path)
    disk.pct = 92.0

    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        first = w.evaluate(OWNER, REPO, NUMBER)
        second = w.evaluate(OWNER, REPO, NUMBER)

    for d in (first, second):
        assert d.action is Action.QUEUED and d.drained
        assert "92.0% used, at or above the 92% critical line" in d.reason
    assert al.enqueued == []
    assert w.state.read_spawns(since=0) == [], "no spawn row, no round burned"
    lines = [r for r in caplog.records if "no round is spawned this pass" in r.getMessage()]
    assert len(lines) == 1, "one line per pass"

    # The next pass (poll_once resets the flag) logs again; under the line the
    # same round spawns.
    w._pass_floor_logged = False
    disk.pct = 91.9
    d = w.evaluate(OWNER, REPO, NUMBER)
    assert d.action is Action.SPAWNED and len(al.enqueued) == 1


def test_poll_once_resets_the_per_pass_floor_line(tmp_path, disk):
    w, _, _ = spawn_watcher(tmp_path)
    w._pass_floor_logged = True
    w.state.writable = lambda: False  # stop the pass right after the resets
    try:
        w.poll_once()
    except Exception:  # noqa: BLE001 -- LedgerUnwritable, by design
        pass
    assert w._pass_floor_logged is False


def test_a_zero_critical_line_never_holds_a_spawn(tmp_path, disk):
    w, _, al = spawn_watcher(tmp_path, janitor_critical_pct=0)
    disk.pct = 99.0

    assert w.evaluate(OWNER, REPO, NUMBER).action is Action.SPAWNED


# -- the ledger on a full volume -----------------------------------------------


def test_a_ledger_write_failing_on_a_full_volume_raises_the_needs_you_at_once(
    tmp_path, disk, monkeypatch
):
    """2026-12-26: `could not record the volume-pressure episode
    (OperationalError: database or disk is full)` and nothing else said so.
    Now that failure starts the ledger-unwritable streak, which the fleet
    vitals carry as their Needs-you row."""
    w, _, _ = seat(tmp_path)

    def full(*args):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(w.state, "record_ping", full)
    disk.pct = 99.0
    assert w._ledger_unwritable_for() is None
    for step in range(janitor_mod.PRESSURE_SWEEPS):
        w._note_volume(99.0, None, NOW + step)

    assert w._ledger_unwritable_for() is not None
    assert w._janitor_pressure_since is None, "the episode stays unopened"


def _full(*args):
    raise sqlite3.OperationalError("database or disk is full")


def test_a_mid_pass_ledger_failure_does_not_claim_the_pass_was_skipped(
    tmp_path, disk, monkeypatch, caplog
):
    """Issue #255 (1): the gate's probe let this pass through, so the pass
    is NOT skipped -- the line must say a write failed mid-pass, never the
    gate's "skipping this pass entirely", and the recovery line must not
    count it as a skipped pass."""
    caplog.set_level(logging.INFO)
    w, _, _ = seat(tmp_path)
    monkeypatch.setattr(w.state, "record_ping", _full)
    w._janitor_pressed_sweeps = janitor_mod.PRESSURE_SWEEPS - 1

    w._note_volume(99.0, None, NOW)

    assert w._ledger_unwritable_for() is not None, "the Needs-you row is raised"
    (line,) = [r for r in caplog.records if "mid-pass" in r.getMessage()]
    assert line.levelno == logging.ERROR
    assert "this pass was not skipped" in line.getMessage()
    assert "database or disk is full" in line.getMessage()
    assert "skipping this pass entirely" not in caplog.text

    w._note_ledger_writable()
    assert w._ledger_unwritable_for() is None
    assert "writable again after 1 mid-pass write failure(s)" in caplog.text
    assert "skipped pass(es)" not in caplog.text


def test_the_recovery_line_counts_skipped_passes_and_mid_pass_failures_apart(
    tmp_path, disk, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    w, _, _ = seat(tmp_path)
    monkeypatch.setattr(w.state, "record_ping", _full)
    w._note_ledger_unwritable()
    w._note_ledger_unwritable()
    w._janitor_pressed_sweeps = janitor_mod.PRESSURE_SWEEPS - 1
    w._note_volume(99.0, None, NOW)

    w._note_ledger_writable()
    assert ("writable again after 2 skipped pass(es) and 1 mid-pass write "
            "failure(s)") in caplog.text


def test_a_pass_the_gate_refused_counts_once_when_its_janitor_write_fails(
    tmp_path, disk, monkeypatch, caplog
):
    """Issue #255 (2): `poll_once` -> gate -> `_run_janitor` -> `_note_volume`
    failing its pressure write used to record the streak a second time in
    the same pass, inflating "N consecutive" / "N skipped pass(es)"."""
    from alissa.tools.github.revloop.loop import LedgerUnwritable

    caplog.set_level(logging.INFO)
    w, _, _ = seat(tmp_path)
    monkeypatch.setattr(w.state, "writable", lambda: False)
    monkeypatch.setattr(w.state, "record_ping", _full)
    disk.pct = 99.0
    w._janitor_pressed_sweeps = janitor_mod.PRESSURE_SWEEPS - 1
    pressed = []
    real = w._note_volume
    monkeypatch.setattr(
        w, "_note_volume", lambda *a: (pressed.append(a), real(*a))[1]
    )

    with pytest.raises(LedgerUnwritable):
        w.poll_once()

    assert pressed, "the gate's janitor run reached the pressure write"
    assert w._ledger_streak.count == 1
    assert "mid-pass" not in caplog.text
    assert "skipping this pass entirely (1 consecutive" in caplog.text

    # The next pass resets the flag: a mid-pass failure there counts again.
    w._pass_ledger_refused = False
    w._janitor_pressed_sweeps = janitor_mod.PRESSURE_SWEEPS - 1
    real(99.0, None, NOW)
    assert w._ledger_streak.count == 2
