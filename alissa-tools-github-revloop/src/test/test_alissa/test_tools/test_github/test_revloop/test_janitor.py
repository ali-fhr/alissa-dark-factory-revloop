"""The workspace janitor (issue #167): stale `main/.review-scratch-*` and
`REVIEW-*` folders under each hub are removed, unless a live session or an
open ledger round holds them; nothing else under a hub is ever touched;
dry-run removes nothing; a full volume warns once; fleet vitals carry
`diskUsedPct`. Issue #177: a `REVIEW-*` checkout made INSIDE `<hub>/main` is
reaped too, the grace shrinks under disk pressure, and a pressure episode
records one `janitor.volume_pressure` loop event. Issue #232: holds are per
folder -- a round records its own folder at spawn (`REVIEW-pr<N>` when it has
no review task), no round holds a whole hub, sustained pressure (three sweeps
freeing nothing) opens the episode, and a low volume or an unwritable ledger
reaches the operator's Needs-you through the fleet vitals."""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path

import pytest

from alissa.tools.github.revloop import fleet_vitals
from alissa.tools.github.revloop import janitor as janitor_mod
from alissa.tools.github.revloop.alissa import ManagedSession
from alissa.tools.github.revloop.alissa_client import AlissaError
from alissa.tools.github.revloop.config import Config
from alissa.tools.github.revloop.fleet_vitals import FleetVitalsPusher
from alissa.tools.github.revloop.janitor import Guard, sweep
from alissa.tools.github.revloop.loop import (
    DISCOVERY_LIGHT_DIRECTIVE,
    PLAN_ROUND_1_DIRECTIVE,
    PLAN_ROUND_K_DIRECTIVE,
    ROUND_1_DIRECTIVE,
    ROUND_K_DIRECTIVE,
    _REVIEWER_RULE,
    ReviewWatcher,
    _task_less_reviewer_rule,
    _with_task_less_reviewer_rule,
    task_less_checkout,
)
from alissa.tools.github.revloop.proc import CommandError
from alissa.tools.github.revloop.state import State
from test_fleet_vitals import WALL, FakeSources, FakeVitalsClient
from test_loop import FakeAlissa, FakeGitHub, make_pr, review, watcher

NOW = 1_800_000_000.0
DAY = 24 * 3600
GRACE = DAY


def make_hub(root: Path, name: str = "widgets") -> Path:
    hub = root / name
    (hub / ".source").mkdir(parents=True)
    (hub / "main").mkdir()
    return hub


def folder(path: Path, *, age: float, files=("pr.diff",)) -> Path:
    """A folder (with a few direct children) whose newest mtime is `age`
    seconds before NOW."""
    path.mkdir(parents=True, exist_ok=True)
    for name in files:
        (path / name).write_text("x" * 4096)
    stamp = NOW - age
    for child in path.iterdir():
        os.utime(child, (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp))
    return path


class Runner:
    """A fake `proc.run`: records argv, optionally fails."""

    def __init__(self, fail=False):
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if self.fail:
            raise CommandError(argv, 128, "fatal: not a git repository")
        return ""


def run_sweep(hubs, guard=None, *, dry_run=False, runner=None):
    return sweep(
        hubs, guard or Guard(), grace_seconds=GRACE, now=NOW,
        dry_run=dry_run, runner=runner or Runner(),
    )


# -- what is removed, what is kept --------------------------------------------


def test_stale_scratch_and_review_checkout_are_removed_fresh_ones_kept(tmp_path):
    hub = make_hub(tmp_path)
    old_scratch = folder(hub / "main" / ".review-scratch-pr7-r2", age=GRACE + 60)
    old_review = folder(hub / "REVIEW-TASK-70", age=GRACE + 60)
    new_scratch = folder(hub / "main" / ".review-scratch-pr8-r1", age=GRACE - 60)
    new_review = folder(hub / "REVIEW-TASK-80", age=60)

    result = run_sweep([hub])

    assert not old_scratch.exists() and not old_review.exists()
    assert new_scratch.is_dir() and new_review.is_dir()
    assert {p for p, _ in result.removed} == {old_scratch, old_review}
    assert result.freed > 0
    assert result.fresh == 2


def test_a_fresh_file_inside_an_old_folder_renews_it(tmp_path):
    hub = make_hub(tmp_path)
    scratch = folder(hub / "main" / ".review-scratch-pr7-r2", age=GRACE + 60)
    (scratch / "envelope.md").write_text("still writing")
    os.utime(scratch, (NOW - GRACE - 60, NOW - GRACE - 60))
    os.utime(scratch / "envelope.md", (NOW - 30, NOW - 30))

    run_sweep([hub])

    assert scratch.is_dir()


def test_nothing_outside_the_two_patterns_is_ever_touched(tmp_path):
    hub = make_hub(tmp_path)
    stale = GRACE * 10
    keep = [
        folder(hub / "main" / "src", age=stale),
        folder(hub / "main" / ".review-notes", age=stale),
        folder(hub / "main" / "node_modules", age=stale),
        folder(hub / "main" / "review-lowercase", age=stale),
        folder(hub / "main" / "src" / "REVIEW-TASK-1", age=stale),  # nested under main/
        folder(hub / "TASK-12-SOME-WORK", age=stale),
        folder(hub / "review-lowercase", age=stale),
        folder(hub / ".review-scratch-pr7-r1", age=stale),  # scratch beside main/
        folder(hub / ".source" / "worktrees" / "REVIEW-TASK-2", age=stale),
        folder(hub / "main" / "sub" / ".review-scratch-pr7-r1", age=stale),  # nested
    ]
    (hub / "main" / ".review-scratch-file").write_text("a file, not a folder")
    (hub / "REVIEW-TASK-3").write_text("a file, not a folder")
    outside = folder(tmp_path / "elsewhere", age=stale)
    (hub / "main" / ".review-scratch-pr9-r1").symlink_to(outside)
    (hub / "REVIEW-TASK-4").symlink_to(outside)
    (hub / "main" / "REVIEW-TASK-5").symlink_to(outside)
    (hub / "main" / "REVIEW-TASK-6").write_text("a file, not a folder")

    result = run_sweep([hub])

    assert result.removed == []
    for path in keep + [outside]:
        assert path.is_dir(), path
    assert (hub / "main" / ".review-scratch-file").is_file()
    assert (hub / "REVIEW-TASK-3").is_file()
    assert (hub / "main" / ".review-scratch-pr9-r1").is_symlink()
    assert (hub / "main" / "REVIEW-TASK-5").is_symlink()
    assert (hub / "main" / "REVIEW-TASK-6").is_file()
    assert (outside / "pr.diff").is_file()


def test_discover_hubs_finds_only_directories_with_a_source(tmp_path):
    hub = make_hub(tmp_path, "widgets")
    other = make_hub(tmp_path, "studio.alissa.app")
    (tmp_path / ".revloop").mkdir()
    (tmp_path / "plain").mkdir()
    (tmp_path / "linked").symlink_to(hub)

    assert janitor_mod.discover_hubs(tmp_path) == [other, hub]


# -- the guard: live sessions and open rounds ----------------------------------


def test_a_held_pr_keeps_its_scratch_and_its_tasks_checkout(tmp_path):
    hub = make_hub(tmp_path)
    stale = GRACE * 2
    held_scratch = folder(hub / "main" / ".review-scratch-pr7-r2", age=stale)
    held_other_round = folder(hub / "main" / ".review-scratch-pr7-r1", age=stale)
    held_review = folder(hub / "REVIEW-TASK-70", age=stale)
    free_scratch = folder(hub / "main" / ".review-scratch-pr8-r1", age=stale)
    free_review = folder(hub / "REVIEW-TASK-80", age=stale)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")

    result = run_sweep([hub], guard)

    assert held_scratch.is_dir() and held_other_round.is_dir() and held_review.is_dir()
    assert not free_scratch.exists() and not free_review.exists()
    assert len(result.held) == 3


def test_a_round_without_a_task_ref_holds_only_its_own_folders(tmp_path):
    """Issue #232: no hub-wide hold. A round with no review task holds its
    PR's `REVIEW-pr<N>` (any `-r<k>`) and its recorded folder in its own hub
    -- and no other checkout there or anywhere."""
    hub = make_hub(tmp_path, "widgets")
    other = make_hub(tmp_path, "gadgets")
    stale = GRACE * 2
    own = folder(hub / "REVIEW-pr7", age=stale)
    own_round = folder(hub / "main" / "REVIEW-pr7-r2", age=stale)
    recorded = folder(hub / "REVIEW-renamed-by-hand", age=stale)
    unrelated = folder(hub / "REVIEW-TASK-80", age=stale)
    other_pr = folder(hub / "REVIEW-pr8", age=stale)
    theirs = folder(other / "REVIEW-pr7", age=stale)
    guard = Guard()
    guard.hold("acme/widgets", 7, None, folder=recorded)

    result = run_sweep([hub, other], guard)

    assert own.is_dir() and own_round.is_dir() and recorded.is_dir()
    assert not unrelated.exists() and not other_pr.exists() and not theirs.exists()
    assert dict(result.held)[recorded] == janitor_mod.RECORDED_FOLDER_HOLD


def test_a_task_checkout_with_a_round_suffix_is_held_by_its_task(tmp_path):
    hub = make_hub(tmp_path)
    suffixed = folder(hub / "REVIEW-TASK-70-r3", age=GRACE * 2)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")

    run_sweep([hub], guard)

    assert suffixed.is_dir()


def test_a_nameless_session_holds_its_pr_in_every_hub(tmp_path):
    hub = make_hub(tmp_path, "widgets")
    other = make_hub(tmp_path, "gadgets")
    stale = GRACE * 2
    a = folder(hub / "main" / ".review-scratch-pr7-r1", age=stale)
    b = folder(other / "main" / ".review-scratch-pr7-r1", age=stale)
    c = folder(other / "main" / ".review-scratch-pr9-r1", age=stale)
    guard = Guard()
    guard.hold(None, 7)

    run_sweep([hub, other], guard)

    assert a.is_dir() and b.is_dir()
    assert not c.exists()


def test_hubs_match_a_dotted_repo_through_the_session_slug(tmp_path):
    hub = make_hub(tmp_path, "studio.alissa.app")
    scratch = folder(hub / "main" / ".review-scratch-pr2005-r3", age=GRACE * 2)
    guard = Guard()
    guard.hold("studio-alissa-app", 2005, "TASK-1")  # a session-name slug

    run_sweep([hub], guard)

    assert scratch.is_dir()


# -- dry run, prune ------------------------------------------------------------


def test_dry_run_logs_the_would_be_removals_and_deletes_nothing(tmp_path, caplog):
    hub = make_hub(tmp_path)
    scratch = folder(hub / "main" / ".review-scratch-pr7-r2", age=GRACE * 2)
    review = folder(hub / "REVIEW-TASK-70", age=GRACE * 2)
    runner = Runner()

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = run_sweep([hub], dry_run=True, runner=runner)

    assert scratch.is_dir() and review.is_dir()
    assert result.removed == []
    assert {p for p, _ in result.would_remove} == {scratch, review}
    assert runner.calls == [], "dry-run prunes nothing either"
    lines = [r.getMessage() for r in caplog.records if "[dry-run]" in r.getMessage()]
    assert any(str(scratch) in line for line in lines)
    assert any(str(review) in line for line in lines)


def test_each_hub_is_pruned_in_its_source(tmp_path):
    hubs = [make_hub(tmp_path, "widgets"), make_hub(tmp_path, "gadgets")]
    runner = Runner()

    result = run_sweep(hubs, runner=runner)

    assert runner.calls == [
        ["git", "-C", str(h / ".source"), "worktree", "prune"] for h in hubs
    ]
    assert result.pruned == 2


def test_a_failed_prune_is_a_warning_not_a_raise(tmp_path, caplog):
    hub = make_hub(tmp_path)
    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        result = run_sweep([hub], runner=Runner(fail=True))
    assert result.pruned == 0
    assert any("worktree prune failed" in r.getMessage() for r in caplog.records)


def _git(*args, cwd):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
    )


def test_real_git_the_removed_worktrees_records_are_pruned(tmp_path):
    """Against real git: a scratch folder's `wt/` worktree and a REVIEW-
    checkout, both off the hub's bare `.source`, are removed and their
    records pruned; `main/` stays registered."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    (seed / "README.md").write_text("hi")
    _git("add", "README.md", cwd=seed)
    _git("commit", "-q", "-m", "seed", cwd=seed)
    root = tmp_path / "ws"
    hub = root / "widgets"
    hub.mkdir(parents=True)
    _git("clone", "-q", "--bare", str(seed), str(hub / ".source"), cwd=tmp_path)
    source = hub / ".source"
    _git("worktree", "add", "-q", str(hub / "main"), "main", cwd=source)
    scratch = hub / "main" / ".review-scratch-pr7-r2"
    scratch.mkdir()
    _git("worktree", "add", "-q", "--detach", str(scratch / "wt"), "main", cwd=source)
    _git("worktree", "add", "-q", "--detach", str(hub / "REVIEW-TASK-70"), "main", cwd=source)
    (hub / "REVIEW-TASK-70" / "untracked.txt").write_text("a reviewer's note")
    old = time.time() - GRACE * 2
    for path in (scratch, scratch / "wt", hub / "REVIEW-TASK-70",
                 hub / "REVIEW-TASK-70" / "untracked.txt", hub / "REVIEW-TASK-70" / ".git",
                 hub / "REVIEW-TASK-70" / "README.md"):
        os.utime(path, (old, old), follow_symlinks=False)

    result = sweep(
        janitor_mod.discover_hubs(root), Guard(),
        grace_seconds=GRACE, now=time.time(),
    )

    assert {p.name for p, _ in result.removed} == {scratch.name, "REVIEW-TASK-70"}
    listed = subprocess.run(
        ["git", "-C", str(source), "worktree", "list", "--porcelain"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert "REVIEW-TASK-70" not in listed and ".review-scratch" not in listed
    assert f"worktree {hub / 'main'}" in listed
    assert (hub / "main" / "README.md").is_file()


# -- the watcher: guard from the roster and the ledger, interval, disk ---------


@pytest.fixture
def ws(tmp_path, monkeypatch):
    # The volume reads under the warn line unless a test says otherwise, so
    # the pressure grace (issue #177) never depends on the CI machine's disk.
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 50.0)
    root = tmp_path / "ws"
    hub = make_hub(root, "widgets")
    config = Config(
        workspace_root=root,
        hub_template="{root}/{repo}/main",
        state_path=tmp_path / "state.db",
        janitor_interval_minutes=10,
    )
    alissa = FakeAlissa()
    w = ReviewWatcher(
        config, github=FakeGitHub(make_pr(), []), alissa=alissa,
        state=State(config.state_db),
    )
    return w, alissa, hub


def stale_pair(hub, number, task_ref):
    now = time.time()
    scratch = hub / "main" / f".review-scratch-pr{number}-r1"
    review = hub / f"REVIEW-{task_ref}"
    for path in (scratch, review):
        path.mkdir()
        (path / "pr.diff").write_text("diff")
        old = now - GRACE * 2
        os.utime(path / "pr.diff", (old, old))
        os.utime(path, (old, old))
    return scratch, review


def test_a_live_session_holds_its_round_through_the_ledger(ws):
    w, alissa, hub = ws
    session = "review-widgets-pr7-r2-abc123"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=2, head_sha="s",
                         session=session, task_ref="TASK-70")
    # An old spawn row (past the stale window): only the LIVE session holds it.
    w.state._db.execute("UPDATE spawns SET spawned_at = ?", (int(time.time()) - DAY,))
    w.state._db.commit()
    alissa.sessions = [ManagedSession(name=session, status="busy")]
    held = stale_pair(hub, 7, "TASK-70")
    free = stale_pair(hub, 8, "TASK-80")

    result = w._run_janitor()

    assert all(p.is_dir() for p in held)
    assert not any(p.exists() for p in free)
    assert result is not None and len(result.removed) == 2


def test_a_skill_session_without_a_ledger_row_holds_by_name(ws):
    w, alissa, hub = ws
    alissa.sessions = [ManagedSession(name="review-pr-7", status="busy")]
    scratch, review = stale_pair(hub, 7, "TASK-70")

    own = hub / "REVIEW-pr7"
    own.mkdir()
    old = time.time() - GRACE * 2
    os.utime(own, (old, old))

    w._run_janitor()

    assert scratch.is_dir() and own.is_dir(), "the PR's own folders stay held"
    assert not review.exists(), "no task ref known: the hub is NOT held (issue #232)"


def test_an_open_ledger_round_holds_with_no_session_listed(ws):
    w, _, hub = ws
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session="review-widgets-pr7-r1-aaaaaa", task_ref="TASK-70")
    held = stale_pair(hub, 7, "TASK-70")

    w._run_janitor()

    assert all(p.is_dir() for p in held)


def test_a_reaped_round_holds_nothing(ws):
    w, _, hub = ws
    session = "review-widgets-pr7-r1-aaaaaa"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session=session, task_ref="TASK-70")
    w.state.record_reap(session)
    pair = stale_pair(hub, 7, "TASK-70")

    w._run_janitor()

    assert not any(p.exists() for p in pair)


def test_an_owed_verdict_post_holds_its_round(ws):
    w, _, hub = ws
    session = "review-widgets-pr7-r1-aaaaaa"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session=session, task_ref="TASK-70")
    w.state.record_reap(session)
    w.state.note_verdict_post_owed("acme/widgets", 7, 1, "s")
    held = stale_pair(hub, 7, "TASK-70")

    w._run_janitor()

    assert all(p.is_dir() for p in held)


def test_an_unlistable_roster_skips_the_sweep(ws, caplog):
    w, alissa, hub = ws

    def boom():
        raise CommandError(["alissa", "tmux", "ls"], 1, "no server")

    alissa.list_review_sessions = boom
    pair = stale_pair(hub, 7, "TASK-70")

    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        assert w._run_janitor() is None

    assert all(p.is_dir() for p in pair)
    assert any("skipping this sweep" in r.getMessage() for r in caplog.records)


def test_the_sweep_runs_once_per_interval_and_logs_one_info_line(ws, caplog):
    w, _, hub = ws
    stale_pair(hub, 7, "TASK-70")

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        first = w._run_janitor()
        second = w._run_janitor()

    assert first is not None and second is None
    lines = [r for r in caplog.records if r.getMessage().startswith("janitor: removed")]
    assert len(lines) == 1 and lines[0].levelno == logging.INFO
    assert "removed 2 folder(s)" in lines[0].getMessage()

    w._janitor_last -= 10 * 60
    assert w._run_janitor() is not None


def test_a_disabled_janitor_never_sweeps(ws):
    w, _, hub = ws
    w.config = Config(workspace_root=w.config.workspace_root,
                      state_path=w.config.state_db, janitor_enabled=False)
    pair = stale_pair(hub, 7, "TASK-70")

    assert w._run_janitor() is None
    assert all(p.is_dir() for p in pair)


def test_the_watcher_dry_run_removes_nothing_and_says_what_it_would(ws, caplog):
    w, _, hub = ws
    w.config = Config(workspace_root=w.config.workspace_root,
                      state_path=w.config.state_db, dry_run=True)
    pair = stale_pair(hub, 7, "TASK-70")

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert all(p.is_dir() for p in pair)
    assert result is not None and len(result.would_remove) == 2
    assert any(r.getMessage().startswith("[dry-run] janitor: would remove 2 folder(s)")
               for r in caplog.records)


@pytest.mark.parametrize("pct, warns", [(69.9, False), (70.0, True), (97.5, True)])
def test_disk_at_or_above_the_threshold_logs_one_warning(ws, caplog, monkeypatch, pct, warns):
    w, _, _ = ws
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: pct)

    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        w._run_janitor()

    disk = [r for r in caplog.records if "workspace volume" in r.getMessage()]
    assert len(disk) == (1 if warns else 0)
    if warns:
        assert disk[0].levelno == logging.WARNING
        assert f"{pct:.1f}% used (warn at 70%)" in disk[0].getMessage()


def test_a_zero_threshold_never_warns(ws, caplog, monkeypatch):
    w, _, _ = ws
    w.config = Config(workspace_root=w.config.workspace_root,
                      state_path=w.config.state_db, janitor_warn_pct=0)
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 99.0)
    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        w._run_janitor()
    assert not [r for r in caplog.records if "workspace volume" in r.getMessage()]


def test_disk_used_pct_reads_the_real_volume(tmp_path):
    pct = janitor_mod.disk_used_pct(tmp_path)
    assert pct is not None and 0.0 <= pct <= 100.0
    assert janitor_mod.disk_used_pct(tmp_path / "missing") is None


# -- fleet vitals --------------------------------------------------------------


def _vitals_config(tmp_path):
    return Config(workspace_root=tmp_path, state_path=tmp_path / "state.db",
                  fleet_vitals_enabled=True)


def test_fleet_vitals_carry_disk_used_pct(tmp_path, monkeypatch):
    seen = []

    def fake(path):
        seen.append(Path(path))
        return 42.5

    monkeypatch.setattr(fleet_vitals, "volume_used_pct", fake)
    client = FakeVitalsClient()
    pusher = FleetVitalsPusher(_vitals_config(tmp_path), FakeSources(), client,
                               clock=lambda: float(WALL))

    pusher.push_once(heartbeat_at=WALL)

    (sent,) = client.snapshots
    assert sent["diskUsedPct"] == 42.5
    assert seen == [tmp_path.resolve()]


def test_fleet_vitals_disk_used_pct_is_real_and_null_when_unreadable(tmp_path, monkeypatch):
    client = FakeVitalsClient()
    pusher = FleetVitalsPusher(_vitals_config(tmp_path), FakeSources(), client)
    pusher.push_once(heartbeat_at=WALL)
    assert isinstance(client.snapshots[0]["diskUsedPct"], float)

    monkeypatch.setattr(fleet_vitals, "volume_used_pct", lambda path: None)
    pusher.push_once(heartbeat_at=WALL)
    assert client.snapshots[1]["diskUsedPct"] is None


def test_a_studio_refusing_disk_used_pct_gets_the_snapshot_without_it(tmp_path):
    class Refusing(FakeVitalsClient):
        def post_fleet_vitals(self, snapshot):
            if "diskUsedPct" in snapshot:
                self.calls.append("refused")
                raise AlissaError(400, {"error": "unknown key: diskUsedPct"})
            return super().post_fleet_vitals(snapshot)

    client = Refusing()
    pusher = FleetVitalsPusher(_vitals_config(tmp_path), FakeSources(), client)

    assert pusher.push_once(heartbeat_at=WALL) == fleet_vitals.VITALS_PUSHED

    assert client.calls == ["refused", "vitals"]
    assert "diskUsedPct" not in client.snapshots[0]


# -- the hub layout: only {root}/{repo}/main is swept (issue #175) ------------


def _with_template(w, template):
    w.config = Config(workspace_root=w.config.workspace_root,
                      hub_template=template, state_path=w.config.state_db,
                      janitor_interval_minutes=10)


@pytest.mark.parametrize("template", [
    "{root}/{owner}-{repo}/main",
    "{root}/{owner}/{repo}/main",
])
def test_a_non_default_hub_template_sweeps_nothing_and_warns_once(
    ws, caplog, monkeypatch, template
):
    w, _, hub = ws
    _with_template(w, template)
    pair = stale_pair(hub, 7, "TASK-70")
    pruned = []
    monkeypatch.setattr(janitor_mod, "prune_worktrees",
                        lambda hub, runner=None: pruned.append(hub))

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        assert w._run_janitor() is None
        w._janitor_last -= 10 * 60
        assert w._run_janitor() is None

    assert all(p.is_dir() for p in pair)
    assert pruned == [], "no git worktree prune"
    warned = [r for r in caplog.records
              if r.levelno == logging.WARNING and "is not supported" in r.getMessage()]
    assert len(warned) == 1
    assert repr(template) in warned[0].getMessage()
    assert "supports only {root}/{repo}/main" in warned[0].getMessage()
    assert not [r for r in caplog.records if r.getMessage().startswith("janitor: removed")]


def test_the_default_hub_template_is_accepted_and_sweeps_as_before(ws, caplog):
    w, _, hub = ws
    _with_template(w, "{root}/{repo}/main")
    pair = stale_pair(hub, 7, "TASK-70")

    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert result is not None and len(result.removed) == 2
    assert not any(p.exists() for p in pair)
    assert not [r for r in caplog.records if "is not supported" in r.getMessage()]


def test_layout_supported_probes_hub_for(tmp_path):
    def check(template, root=tmp_path):
        config = Config(workspace_root=root, hub_template=template)
        return janitor_mod.layout_supported(config.hub_for, root)

    assert check("{root}/{repo}/main")
    assert check("{root}//{repo}/main/")
    assert not check("{root}/{owner}-{repo}/main")
    assert not check("{root}/{owner}/{repo}/main")
    assert not check("{root}/{repo}")
    assert not check("{root}/hubs/{repo}/main")
    assert not check("{root}/{repo}/{unknown}/main"), "an unformattable template"
    assert not check(str(tmp_path / "elsewhere" / "{repo}" / "main"))


def test_under_a_refused_template_the_disk_warning_still_fires(ws, caplog, monkeypatch):
    w, _, _ = ws
    _with_template(w, "{root}/{owner}-{repo}/main")
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 91.0)

    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        assert w._run_janitor() is None

    disk = [r for r in caplog.records if "workspace volume" in r.getMessage()]
    assert len(disk) == 1 and "91.0% used (warn at 70%)" in disk[0].getMessage()


# -- the per-sweep bound (issue #175) ------------------------------------------


def thirty_stale(hub):
    return [folder(hub / f"REVIEW-TASK-{n:02d}", age=GRACE + 60) for n in range(30)]


def test_the_default_bound_removes_25_and_defers_5_to_the_next_sweep(tmp_path):
    hub = make_hub(tmp_path)
    folders = thirty_stale(hub)
    runner = Runner()

    first = run_sweep([hub], runner=runner)

    assert len(first.removed) == janitor_mod.MAX_REMOVALS == 25
    assert first.deferred == 5
    assert sum(p.exists() for p in folders) == 5
    assert len(runner.calls) == 1, "the scanned hub is still pruned"

    second = run_sweep([hub])

    assert len(second.removed) == 5 and second.deferred == 0
    assert not any(p.exists() for p in folders)


def test_the_time_budget_stops_the_sweep_after_one_removal(tmp_path):
    hub = make_hub(tmp_path)
    folders = thirty_stale(hub)
    runner = Runner()

    def clock():
        # The budget is spent the moment the first folder is gone.
        return 0.0 if all(p.exists() for p in folders) else janitor_mod.MAX_SWEEP_SECONDS

    result = sweep([hub], Guard(), grace_seconds=GRACE, now=NOW,
                   runner=runner, clock=clock)

    assert len(result.removed) == 1 and result.deferred == 29
    assert sum(p.exists() for p in folders) == 29
    assert len(runner.calls) == 1


def test_the_bound_spans_hubs_and_every_scanned_hub_is_pruned(tmp_path):
    hubs = [make_hub(tmp_path, "alpha"), make_hub(tmp_path, "beta")]
    for hub in hubs:
        for n in range(3):
            folder(hub / f"REVIEW-TASK-{n}", age=GRACE + 60)
    runner = Runner()

    result = sweep(hubs, Guard(), grace_seconds=GRACE, now=NOW,
                   runner=runner, max_removals=4)

    assert len(result.removed) == 4 and result.deferred == 2
    assert len(runner.calls) == 2


def test_held_and_fresh_folders_are_not_counted_as_deferred(tmp_path):
    hub = make_hub(tmp_path)
    folder(hub / "REVIEW-TASK-1", age=GRACE + 60)
    folder(hub / "REVIEW-TASK-2", age=GRACE + 60)
    folder(hub / "REVIEW-TASK-3", age=60)
    guard = Guard()
    guard.hold("acme/widgets", 9, "TASK-2")

    result = sweep([hub], guard, grace_seconds=GRACE, now=NOW,
                   runner=Runner(), max_removals=0)

    assert result.removed == [] and result.deferred == 1
    assert len(result.held) == 1 and result.fresh == 1


def test_a_dry_run_applies_the_same_bound(tmp_path, caplog):
    hub = make_hub(tmp_path)
    folders = thirty_stale(hub)
    runner = Runner()

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = run_sweep([hub], dry_run=True, runner=runner)

    assert len(result.would_remove) == 25 and result.deferred == 5
    assert result.removed == [] and all(p.is_dir() for p in folders)
    assert runner.calls == []
    assert len([r for r in caplog.records
                if r.getMessage().startswith("[dry-run] janitor would remove")]) == 25


def test_the_summary_lines_state_the_deferred_count(ws, caplog):
    w, _, hub = ws
    for n in range(30):
        path = hub / f"REVIEW-TASK-{n:02d}"
        path.mkdir()
        old = time.time() - GRACE * 2
        os.utime(path, (old, old))

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        live = w._run_janitor()

    assert live is not None and live.deferred == 5
    assert any(r.getMessage().startswith("janitor: removed 25 folder(s)")
               and "5 deferred to the next interval" in r.getMessage()
               for r in caplog.records)

    caplog.clear()
    w.config = Config(workspace_root=w.config.workspace_root,
                      state_path=w.config.state_db, dry_run=True)
    w._janitor_last = None
    for n in range(30, 60):
        path = hub / f"REVIEW-TASK-{n:02d}"
        path.mkdir()
        old = time.time() - GRACE * 2
        os.utime(path, (old, old))

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        dry = w._run_janitor()

    assert dry is not None and len(dry.would_remove) == 25 and dry.deferred == 10
    assert any(r.getMessage().startswith("[dry-run] janitor: would remove 25 folder(s)")
               and "10 deferred to the next interval" in r.getMessage()
               for r in caplog.records)


# -- REVIEW-* checkouts INSIDE <hub>/main (issue #177 c1) ---------------------


def test_a_review_checkout_inside_main_is_a_candidate_like_one_beside_it(tmp_path):
    hub = make_hub(tmp_path)
    stale = GRACE * 2
    inside = folder(hub / "main" / "REVIEW-TASK-71", age=stale)
    beside = folder(hub / "REVIEW-TASK-72", age=stale)
    fresh_inside = folder(hub / "main" / "REVIEW-TASK-73", age=60)
    held_inside = folder(hub / "main" / "REVIEW-TASK-74", age=stale)
    main_file = hub / "main" / "README.md"
    main_file.write_text("main's own file")
    guard = Guard()
    guard.hold("acme/widgets", 9, "TASK-74")

    result = run_sweep([hub], guard)

    assert not inside.exists() and not beside.exists()
    assert fresh_inside.is_dir() and held_inside.is_dir()
    assert main_file.is_file()
    assert {p for p, _ in result.removed} == {inside, beside}
    assert [p for p, _ in result.held] == [held_inside]
    kinds = {c.path.name: c.kind for c in janitor_mod.scan_hub(hub)}
    assert kinds["REVIEW-TASK-73"] == janitor_mod.KIND_REVIEW


def test_a_linked_worktree_checkout_goes_through_git_worktree_remove(tmp_path):
    """A `.git` FILE marks a linked worktree: git removes it (here the fake
    runner refuses to, so the folder falls back to rmtree); a plain folder
    and a scratch folder never ask git."""
    hub = make_hub(tmp_path)
    stale = GRACE * 2
    linked = folder(hub / "main" / "REVIEW-TASK-71", age=stale, files=(".git", "a.txt"))
    plain = folder(hub / "REVIEW-TASK-72", age=stale)
    scratch = folder(hub / "main" / ".review-scratch-pr7-r1", age=stale, files=(".git",))
    runner = Runner(fail=True)

    result = run_sweep([hub], runner=runner)

    assert not linked.exists() and not plain.exists() and not scratch.exists()
    assert len(result.removed) == 3 and result.failed == []
    removes = [c for c in runner.calls if "remove" in c]
    assert removes == [[
        "git", "-C", str(hub / ".source"), "worktree", "remove", "--force", str(linked),
    ]]


def test_real_git_a_checkout_made_inside_main_is_removed_and_unregistered(tmp_path):
    """Against real git, the incident's shape: a reviewer in `<hub>/main`
    runs `git worktree add REVIEW-TASK-71`, which lands INSIDE `main/`. The
    sweep removes it through `git worktree remove --force` (its record goes
    with it), and `main/` -- its files, its registration -- is untouched."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    (seed / "README.md").write_text("hi")
    _git("add", "README.md", cwd=seed)
    _git("commit", "-q", "-m", "seed", cwd=seed)
    root = tmp_path / "ws"
    hub = root / "widgets"
    hub.mkdir(parents=True)
    _git("clone", "-q", "--bare", str(seed), str(hub / ".source"), cwd=tmp_path)
    source = hub / ".source"
    _git("worktree", "add", "-q", str(hub / "main"), "main", cwd=source)
    _git("worktree", "add", "-q", "--detach", "REVIEW-TASK-71", "main", cwd=hub / "main")
    checkout = hub / "main" / "REVIEW-TASK-71"
    (checkout / "node_modules").mkdir()
    (checkout / "node_modules" / "dep.js").write_text("module.exports = 1")
    old = time.time() - GRACE * 2
    for path in (checkout, checkout / ".git", checkout / "README.md", checkout / "node_modules"):
        os.utime(path, (old, old), follow_symlinks=False)
    calls = []

    def recording(argv, **kwargs):
        calls.append(list(argv))
        return janitor_mod.run(argv, **kwargs)

    result = sweep(
        janitor_mod.discover_hubs(root), Guard(),
        grace_seconds=GRACE, now=time.time(), runner=recording,
    )

    assert [p for p, _ in result.removed] == [checkout]
    assert not checkout.exists()
    assert any(c[3:6] == ["worktree", "remove", "--force"] for c in calls)
    listed = subprocess.run(
        ["git", "-C", str(source), "worktree", "list", "--porcelain"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert "REVIEW-TASK-71" not in listed
    assert f"worktree {hub / 'main'}" in listed
    assert (hub / "main" / "README.md").is_file()


def test_the_reviewer_rule_says_where_the_checkout_goes():
    """c4: the rule names the place beside `main/` -- the name trust seeds --
    and the janitor reaps that name in both places."""
    from alissa.tools.github.revloop.trust import review_checkout_name

    assert "BESIDE `main/`, never inside it" in _REVIEWER_RULE
    assert "git worktree add ../REVIEW-<review task ref>" in _REVIEWER_RULE
    assert review_checkout_name("TASK-71") == "REVIEW-TASK-71"


# -- the pressure grace (issue #177 c2) ----------------------------------------

HOUR = 3600
PRESSURE_GRACE = 2 * HOUR


def pressure_sweep(hubs, guard=None, *, under_pressure, dry_run=False, **kw):
    return sweep(
        hubs, guard or Guard(), grace_seconds=GRACE, now=NOW, runner=Runner(),
        dry_run=dry_run, pressure_grace_seconds=PRESSURE_GRACE,
        under_pressure=under_pressure, **kw,
    )


def test_without_pressure_the_day_grace_holds(tmp_path):
    hub = make_hub(tmp_path)
    young = folder(hub / "main" / "REVIEW-TASK-1", age=5 * HOUR)

    result = pressure_sweep([hub], under_pressure=lambda: False)

    assert young.is_dir() and result.removed == [] and result.fresh == 1
    assert result.pressure is False


def test_under_pressure_the_grace_drops_and_held_folders_stay(tmp_path):
    hub = make_hub(tmp_path)
    past = folder(hub / "main" / "REVIEW-TASK-1", age=3 * HOUR)
    scratch = folder(hub / "main" / ".review-scratch-pr8-r1", age=3 * HOUR)
    inside = folder(hub / "REVIEW-TASK-2", age=1 * HOUR)
    held = folder(hub / "main" / "REVIEW-TASK-3", age=10 * HOUR)
    held_scratch = folder(hub / "main" / ".review-scratch-pr9-r1", age=GRACE * 3)
    guard = Guard()
    guard.hold("acme/widgets", 9, "TASK-3")

    result = pressure_sweep([hub], guard, under_pressure=lambda: True)

    assert not past.exists() and not scratch.exists()
    assert inside.is_dir(), "younger than the pressure grace"
    assert held.is_dir() and held_scratch.is_dir(), "held is never removed"
    assert result.pressure is True and result.pressure_removed == 2
    assert result.fresh == 1 and len(result.held) == 2


def test_under_pressure_the_oldest_go_first_until_the_volume_recovers(tmp_path):
    hub = make_hub(tmp_path)
    other = make_hub(tmp_path, "gadgets")
    oldest = folder(other / "main" / "REVIEW-TASK-9", age=8 * HOUR)
    middle = folder(hub / "REVIEW-TASK-5", age=6 * HOUR)
    newest = folder(hub / "main" / "REVIEW-TASK-1", age=4 * HOUR)
    stale = folder(hub / "main" / ".review-scratch-pr7-r1", age=GRACE + 60)

    # Pressed until two folders are gone.
    def pressed():
        return sum(p.exists() for p in (oldest, middle, newest, stale)) > 2

    result = pressure_sweep([hub, other], under_pressure=pressed)

    assert not stale.exists(), "past the day grace: removed whatever the volume"
    assert not oldest.exists()
    assert middle.is_dir() and newest.is_dir()
    assert [p for p, _ in result.removed] == [stale, oldest]
    assert result.pressure_removed == 1 and result.fresh == 2
    assert result.left == 2


def test_a_dry_run_under_pressure_reports_every_eligible_folder(tmp_path):
    hub = make_hub(tmp_path)
    a = folder(hub / "main" / "REVIEW-TASK-1", age=3 * HOUR)
    b = folder(hub / "REVIEW-TASK-2", age=4 * HOUR)
    asked = []

    def pressed():
        asked.append(1)
        return True

    result = pressure_sweep([hub], under_pressure=pressed, dry_run=True)

    assert a.is_dir() and b.is_dir()
    assert [p for p, _ in result.would_remove] == [b, a]
    assert result.pressure_removed == 2 and len(asked) == 1


def test_the_pressure_grace_never_exceeds_the_normal_grace(tmp_path):
    hub = make_hub(tmp_path)
    young = folder(hub / "REVIEW-TASK-1", age=2 * HOUR)

    result = sweep([hub], Guard(), grace_seconds=HOUR, now=NOW, runner=Runner(),
                   pressure_grace_seconds=5 * HOUR, under_pressure=lambda: True)

    assert not young.exists() and result.pressure_removed == 0


def test_the_pressure_grace_config_default_env_and_floor(tmp_path, monkeypatch):
    from alissa.tools.github.revloop import config as config_mod

    assert Config(workspace_root=tmp_path).janitor_pressure_grace_minutes == 120
    assert config_mod.DEFAULT_JANITOR_PRESSURE_GRACE_MINUTES == 120
    assert config_mod.env_janitor(
        {"ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES": "45"}
    ) == {"janitor_pressure_grace_minutes": 45}
    assert config_mod.env_janitor(
        {"ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES": ""}
    ) == {}
    with pytest.raises(ValueError, match="ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES"):
        config_mod.env_janitor({"ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES": "soon"})
    with pytest.raises(ValueError, match="janitor_pressure_grace_minutes must be >= 1"):
        Config.build(tmp_path, {"janitor_pressure_grace_minutes": 0}, environ={})
    assert Config.build(
        tmp_path, {"janitor_pressure_grace_minutes": 30},
        environ={"ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES": "45"},
    ).janitor_pressure_grace_minutes == 45, "the env outranks the file"


# -- the watcher under pressure: grace, one event per episode (c2, c3) --------


def young_checkout(hub, name="REVIEW-TASK-71", hours=3):
    path = hub / "main" / name
    path.mkdir()
    (path / "pr.diff").write_text("x" * 4096)
    old = time.time() - hours * HOUR
    for each in (path / "pr.diff", path):
        os.utime(each, (old, old))
    return path


def volume_pings(w):
    return [r for r in w.state.read_pings()
            if str(r["kind"]).startswith("volume-pressure:")]


def test_the_watcher_shrinks_the_grace_while_the_volume_is_pressed(ws, monkeypatch, caplog):
    w, _, hub = ws
    checkout = young_checkout(hub)
    # Pressed while the checkout is on disk; its removal frees the volume.
    monkeypatch.setattr(janitor_mod, "disk_used_pct",
                        lambda path: 95.0 if checkout.exists() else 70.0)
    beside = hub / "REVIEW-TASK-72"
    beside.mkdir()

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert result is not None and result.pressure is True
    assert not checkout.exists()
    assert beside.is_dir(), "fresh even under pressure"
    assert any("the grace dropped to 120 minute(s)" in r.getMessage()
               for r in caplog.records)
    assert volume_pings(w) == [], "a sweep that frees bytes is no incident"
    assert w._janitor_pressure_since is None and w._janitor_pressed_sweeps == 0


def pressed_sweeps(w, count, start, step=600):
    """Run `count` janitor sweeps `step` seconds apart from `start`."""
    for n in range(count):
        if w._janitor_last is not None:
            w._janitor_last -= 10 * 60
        w._run_janitor(now=start + n * step)


def test_one_volume_pressure_event_after_three_sweeps_that_free_nothing(ws, monkeypatch):
    """Issue #232: sustained pressure -- PRESSURE_SWEEPS sweeps in a row at
    or above the warn line that freed nothing -- opens the episode: ONE row,
    carrying the held-size breakdown. More sweeps add nothing; a reading
    under the line closes it, and a new run of three is a new event."""
    w, alissa, hub = ws
    pct = {"now": 97.5}
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: pct["now"])
    session = "review-widgets-pr7-r1-abc123"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session=session, task_ref="TASK-70")
    alissa.sessions = [ManagedSession(name=session, status="busy")]
    stale_pair(hub, 7, "TASK-70")  # held: nothing the janitor may free
    t0 = int(time.time())

    pressed_sweeps(w, 2, t0)
    assert volume_pings(w) == [] and w._janitor_pressed_sweeps == 2
    pressed_sweeps(w, 1, t0 + 1200)
    rows = volume_pings(w)
    assert len(rows) == 1 and rows[0]["repo"] == "" and rows[0]["number"] == 0
    started, used, warn, freed, left = rows[0]["kind"].split(":")[1:6]
    assert (started, used, warn, freed, left) == (str(t0 + 1200), "97.5", "70", "0", "2")

    from alissa.tools.github.revloop.loop_events import derive_events
    (event,) = [e for e in derive_events(w.state)
                if e["kind"] == "janitor.volume_pressure"]
    assert event["data"]["heldBytes"] > 0
    assert {h["reason"] for h in event["data"]["held"]} == {
        "widgets: PR #7 has a live session or open round",
        "widgets: TASK-70 has a live session or open round",
    }
    assert sum(h["bytes"] for h in event["data"]["held"]) == event["data"]["heldBytes"]

    pressed_sweeps(w, 3, t0 + 1800)
    assert len(volume_pings(w)) == 1, "one event per episode, not per sweep"

    pct["now"] = 60.0
    pressed_sweeps(w, 1, t0 + 4000)
    assert w._janitor_pressure_since is None and w._janitor_pressed_sweeps == 0

    pct["now"] = 85.0
    pressed_sweeps(w, 3, t0 + 5000)
    assert len(volume_pings(w)) == 2, "a new episode is a new event"


def test_a_sweep_that_frees_bytes_restarts_the_count(ws, monkeypatch):
    w, _, hub = ws
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 95.0)
    t0 = int(time.time())

    pressed_sweeps(w, 2, t0)
    young_checkout(hub)  # three hours old: removable under pressure
    pressed_sweeps(w, 1, t0 + 1200)
    assert w._janitor_pressed_sweeps == 0
    pressed_sweeps(w, 2, t0 + 1800)

    assert volume_pings(w) == [] and w._janitor_pressed_sweeps == 2


def test_the_event_is_recorded_even_when_the_sweep_cannot_run(ws, monkeypatch):
    w, alissa, _ = ws
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 99.1)

    def boom():
        raise CommandError(["alissa", "tmux", "ls"], 1, "no server")

    alissa.list_review_sessions = boom

    pressed_sweeps(w, 3, NOW)

    rows = volume_pings(w)
    assert len(rows) == 1 and rows[0]["kind"].endswith(":0:"), "no held tail"


def test_a_dry_run_records_no_volume_pressure_row(ws, monkeypatch, caplog):
    w, _, _ = ws
    w.config = Config(workspace_root=w.config.workspace_root,
                      state_path=w.config.state_db, dry_run=True)
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 95.0)

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        pressed_sweeps(w, 3, NOW)

    assert volume_pings(w) == []
    assert any(r.getMessage().startswith("[dry-run] janitor: would record volume-pressure:")
               for r in caplog.records)


def test_a_zero_warn_line_never_presses_or_records(ws, monkeypatch):
    w, _, hub = ws
    # The critical floor (issue #253) is its own line; off here, so only the
    # warn line's zero is under test.
    w.config = Config(workspace_root=w.config.workspace_root,
                      state_path=w.config.state_db, janitor_warn_pct=0,
                      janitor_critical_pct=0)
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 99.0)
    checkout = young_checkout(hub)

    result = w._run_janitor(now=time.time())

    assert result is not None and result.pressure is False
    assert checkout.is_dir() and volume_pings(w) == []


def test_a_failed_ledger_write_leaves_the_episode_unopened(ws, monkeypatch, caplog):
    w, _, _ = ws
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 95.0)
    real = w.state.record_ping

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(w.state, "record_ping", broken)
    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        pressed_sweeps(w, 3, time.time())
    assert w._janitor_pressure_since is None
    assert any("could not record the volume-pressure episode" in r.getMessage()
               for r in caplog.records)

    monkeypatch.setattr(w.state, "record_ping", real)
    w._janitor_last -= 10 * 60
    w._run_janitor(now=time.time())
    assert len(volume_pings(w)) == 1, "the next sweep records it"


# -- per-folder holds, never a hub-wide one (issue #232) ------------------------


def test_one_task_less_live_round_never_holds_forty_stale_checkouts(tmp_path):
    """AC 1: the 2026-11-08 shape -- one live round with no review task in
    the hub, forty dead REVIEW-* checkouts past the (pressure) grace. The
    forty go (over two bounded sweeps); the round's recorded folder and its
    PR's folders stay."""
    hub = make_hub(tmp_path, "studio.alissa.app")
    pressure_grace = 120 * 60
    stale = [folder(hub / f"REVIEW-TASK-{n:03d}", age=pressure_grace + 60 + n)
             for n in range(20)]
    stale += [folder(hub / "main" / f"REVIEW-TASK-{n:03d}", age=pressure_grace + 60 + n)
              for n in range(20, 40)]
    own = folder(hub / "REVIEW-pr4491", age=pressure_grace + 600)
    scratch = folder(hub / "main" / ".review-scratch-pr4491-r1", age=pressure_grace + 600)
    guard = Guard()
    guard.hold("ali-fhr/studio.alissa.app", 4491, None, folder=own)

    def once():
        return sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
                     pressure_grace_seconds=pressure_grace,
                     under_pressure=lambda: True)

    first = once()
    second = once()

    assert not any(path.exists() for path in stale)
    assert len(first.removed) + len(second.removed) == 40
    assert own.is_dir() and scratch.is_dir()
    assert {path for path, _ in second.held} == {own, scratch}
    assert not any("names no review task" in why for _, why in second.held)


def test_a_folder_no_live_round_names_is_kept_only_by_the_grace(tmp_path):
    hub = make_hub(tmp_path)
    young = folder(hub / "REVIEW-TASK-81", age=GRACE - 60)
    old = folder(hub / "REVIEW-TASK-82", age=GRACE + 60)
    guard = Guard()
    guard.hold("acme/widgets", 7, None)

    result = run_sweep([hub], guard)

    assert young.is_dir() and not old.exists()
    assert result.held == [] and result.fresh == 1


def test_an_unnamed_scratch_folder_is_not_held_by_a_live_round(tmp_path):
    hub = make_hub(tmp_path)
    unnamed = folder(hub / "main" / ".review-scratch-notes", age=GRACE * 2)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")

    run_sweep([hub], guard)

    assert not unnamed.exists()


def test_round_folder_names_the_task_checkout_or_the_prs_own():
    hub = Path("/ws/widgets")
    assert janitor_mod.round_folder(hub, "TASK-70", 7) == hub / "REVIEW-TASK-70"
    assert janitor_mod.round_folder(hub, None, 7) == hub / "REVIEW-pr7"
    assert janitor_mod.round_folder(hub, "  ", 7) == hub / "REVIEW-pr7"


def test_held_bytes_are_counted_per_hub_and_reason_and_cached(tmp_path, monkeypatch):
    hub = make_hub(tmp_path)
    folder(hub / "REVIEW-TASK-70", age=3 * DAY, files=("a", "b"))
    folder(hub / "REVIEW-pr8", age=2 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    guard.hold("acme/widgets", 8, None)
    sizes: dict = {}
    walks = []
    real = janitor_mod.held_bytes_of
    monkeypatch.setattr(janitor_mod, "held_bytes_of",
                        lambda p, stop, progress=None: walks.append(p) or real(p, stop, progress))

    first = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(), sizes=sizes)

    assert set(first.held_bytes) == {
        "widgets: TASK-70 has a live session or open round",
        "widgets: PR #8 has a live session or open round",
    }
    assert all(size > 0 for size in first.held_bytes.values())
    assert first.top_held(1)[0][0].startswith("widgets: TASK-70"), "two files outweigh one"
    assert len(walks) == 2 and len(sizes) == 2

    second = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(), sizes=sizes)
    assert second.held_bytes == first.held_bytes
    assert len(walks) == 2, "an unchanged held folder is not walked again"
    assert second.held_cached == 2 and first.held_cached == 0
    assert "widgets: TASK-70" in janitor_mod.held_summary(second)
    assert "2 held size(s) cached, up to 60 min old" in janitor_mod.held_summary(second)
    assert "cached" not in janitor_mod.held_summary(first)


def test_held_folders_past_the_time_budget_go_unsized(tmp_path):
    hub = make_hub(tmp_path)
    folder(hub / "REVIEW-TASK-70", age=3 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")

    result = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
                   max_seconds=0.0)

    assert len(result.held) == 1 and result.held_unsized == 1 and result.held_bytes == {}
    assert "1 held folder(s) not sized" in janitor_mod.held_summary(result)


def test_held_sizes_are_re_walked_once_the_cache_entry_ages_out(tmp_path):
    hub = make_hub(tmp_path)
    held = folder(hub / "REVIEW-TASK-70", age=3 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    sizes: dict = {}
    first = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(), sizes=sizes)
    # An `npm ci` deep in the tree: the folder's newest mtime does not move.
    deep = held / "node_modules" / "pkg"
    deep.mkdir(parents=True)
    (deep / "index.js").write_text("x" * 65536)
    os.utime(held / "node_modules", (NOW - 3 * DAY, NOW - 3 * DAY))
    os.utime(held, (NOW - 3 * DAY, NOW - 3 * DAY))

    fresh = sweep([hub], guard, grace_seconds=GRACE, now=NOW + 60, runner=Runner(),
                  sizes=sizes)
    assert fresh.held_bytes == first.held_bytes and fresh.held_cached == 1

    aged = sweep([hub], guard, grace_seconds=GRACE,
                 now=NOW + janitor_mod.SIZE_CACHE_SECONDS, runner=Runner(), sizes=sizes)
    assert aged.held_cached == 0
    assert aged.held_total > first.held_total, "an aged entry is walked again"
    assert next(iter(sizes.values()))[2] == NOW + janitor_mod.SIZE_CACHE_SECONDS


def test_held_folders_are_sized_after_removals_so_sizing_never_defers_one(tmp_path, monkeypatch):
    hub = make_hub(tmp_path)
    folder(hub / "REVIEW-TASK-70", age=5 * DAY)  # held, and oldest: first in line
    stale = folder(hub / "REVIEW-TASK-81", age=3 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    now = [0.0]
    events = []

    def slow_walk(path, stop, progress=None):
        events.append(("size", path.name))
        now[0] += 1000.0  # one walk eats the whole budget
        return 4096

    real_remove = janitor_mod._remove

    def remove(candidate, runner):
        events.append(("remove", candidate.path.name))
        real_remove(candidate, runner)

    monkeypatch.setattr(janitor_mod, "held_bytes_of", slow_walk)
    monkeypatch.setattr(janitor_mod, "_remove", remove)

    result = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
                   max_seconds=120.0, clock=lambda: now[0])

    assert not stale.exists() and result.deferred == 0
    assert events == [("remove", "REVIEW-TASK-81"), ("size", "REVIEW-TASK-70")]
    assert result.held_total == 4096 and result.held_unsized == 0


def test_held_sizing_gets_only_the_budget_the_removals_left(tmp_path):
    hub = make_hub(tmp_path)
    folder(hub / "REVIEW-TASK-70", age=3 * DAY)
    folder(hub / "REVIEW-TASK-81", age=4 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    ticks = iter([0.0, 0.0, 200.0, 200.0, 200.0])  # the removal runs the budget out

    result = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
                   max_seconds=120.0, clock=lambda: next(ticks, 200.0))

    assert len(result.removed) == 1
    assert result.held_unsized == 1 and result.held_bytes == {}


def test_a_held_walk_stops_mid_tree_at_the_budget(tmp_path):
    root = tmp_path / "big"
    for i in range(5):
        (root / f"d{i}" / "deeper").mkdir(parents=True)
        (root / f"d{i}" / "deeper" / "f").write_text("x" * 4096)
    asked = []

    def stop():
        asked.append(1)
        return len(asked) > 3

    assert janitor_mod.held_bytes_of(root, stop) is None, "no partial figure"
    assert len(asked) == 4
    assert janitor_mod.held_bytes_of(root, lambda: False) == janitor_mod.dir_bytes(root) > 0


def tree(path: Path, dirs: int) -> Path:
    """A held checkout with `dirs` subdirectories, one file each, so a walk
    asks its stop question once per directory."""
    for i in range(dirs):
        (path / f"d{i}").mkdir(parents=True)
        (path / f"d{i}" / "f").write_text("x" * 4096)
    return path


class Ticks:
    """A clock that moves one second each time it is read, so the sweep's
    budget buys a fixed number of directory reads."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def test_an_abandoned_held_walk_no_longer_starves_the_folders_behind_it(tmp_path):
    # Issue #189, the review probe of PR #188: `big` (oldest, so first in
    # line) needs more than one sweep's budget, `small` queues behind it.
    hub = make_hub(tmp_path)
    big = folder(tree(hub / "REVIEW-TASK-70", 30), age=4 * DAY)
    small = folder(hub / "REVIEW-TASK-81", age=2 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    guard.hold("acme/widgets", 8, "TASK-81")
    big_key = "widgets: TASK-70 has a live session or open round"
    small_key = "widgets: TASK-81 has a live session or open round"
    sizes: dict = {}
    clock = Ticks()

    def one_sweep():
        return sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
                     max_seconds=10.0, clock=clock, sizes=sizes)

    first = one_sweep()
    assert first.held_bytes == {} and first.held_unsized == 2
    assert first.held_resuming == 1, "big's walk is kept, small never began"
    assert isinstance(sizes[big], janitor_mod.HeldWalk) and small not in sizes
    assert "(1 walk(s) resume next sweep)" in janitor_mod.held_summary(first)
    kept = sizes[big].total
    assert kept > 0

    second = one_sweep()
    assert second.held_bytes == {small_key: janitor_mod.dir_bytes(small)}, \
        "small is sized ahead of the walk that was cut short"
    assert second.held_unsized == 1 and second.held_resuming == 1
    assert sizes[big].total > kept, "big's walk carried on, it did not restart"

    sweeps = [first, second]
    while isinstance(sizes.get(big), janitor_mod.HeldWalk):
        sweeps.append(one_sweep())
        assert len(sweeps) < 10, "big's walk never finished"
    done = sweeps[-1]
    assert done.held_bytes[big_key] == janitor_mod.dir_bytes(big)
    assert done.held_unsized == 0 and done.held_resuming == 0
    assert sizes[big] == (NOW - 4 * DAY, janitor_mod.dir_bytes(big), NOW, NOW)
    assert all(sw.held_bytes.get(small_key) for sw in sweeps[1:]), \
        "small stays sized (from the cache) on every sweep after the first"


def test_two_held_walks_cut_short_take_turns_so_neither_starves(tmp_path):
    # Issue #191, the review probe of PR #190: `big` needs more than
    # SIZE_CACHE_SECONDS of sweeps, so its figure expires the sweep after it
    # lands and its walk starts over. `young` must still get its turns.
    hub = make_hub(tmp_path)
    big = folder(tree(hub / "REVIEW-TASK-70", 60), age=4 * DAY)
    young = folder(tree(hub / "REVIEW-TASK-81", 20), age=2 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    guard.hold("acme/widgets", 8, "TASK-81")
    big_key = "widgets: TASK-70 has a live session or open round"
    young_key = "widgets: TASK-81 has a live session or open round"
    sizes: dict = {}
    clock = Ticks()
    sweeps = []
    for i in range(25):
        sweeps.append(sweep([hub], guard, grace_seconds=GRACE, now=NOW + 600 * i,
                            runner=Runner(), max_seconds=10.0, clock=clock, sizes=sizes))

    assert any(sw.held_bytes.get(young_key) for sw in sweeps), "young was never sized"
    young_at = next(i for i, sw in enumerate(sweeps) if sw.held_bytes.get(young_key))
    assert young_at < 8, "young waits only its share of turns, not big's whole walk"
    assert sweeps[young_at].held_bytes[young_key] == janitor_mod.dir_bytes(young)
    assert any(sw.held_bytes.get(big_key) == janitor_mod.dir_bytes(big) for sw in sweeps), \
        "taking turns still lets big finish"


def test_kept_walks_go_least_recently_advanced_first(tmp_path, monkeypatch):
    hub = make_hub(tmp_path)
    old = folder(hub / "REVIEW-TASK-70", age=4 * DAY)
    new = folder(hub / "REVIEW-TASK-81", age=2 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    guard.hold("acme/widgets", 8, "TASK-81")
    sizes: dict = {
        old: janitor_mod.HeldWalk(NOW - 4 * DAY, NOW - 600, 0, [os.fspath(old)], advanced=NOW - 60),
        new: janitor_mod.HeldWalk(NOW - 2 * DAY, NOW - 600, 0, [os.fspath(new)], advanced=NOW - 600),
    }
    walked = []
    monkeypatch.setattr(janitor_mod, "held_bytes_of",
                        lambda p, stop, progress=None: walked.append(p.name))

    sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(), sizes=sizes)

    assert walked == ["REVIEW-TASK-81", "REVIEW-TASK-70"], "the walk that waited longest goes first"
    assert sizes[old].advanced == sizes[new].advanced == NOW


def test_a_finished_long_walk_restarts_behind_the_folders_never_cut_short(tmp_path):
    # Issue #197, the review probe of PR #192: every kept walk now finishes
    # in turn, and its figure expires an hour on. Its restart must not sort
    # to the front and take the leftover budget from the small folder `d`.
    hub = make_hub(tmp_path)
    folder(tree(hub / "REVIEW-TASK-70", 60), age=4 * DAY)
    folder(tree(hub / "REVIEW-TASK-71", 40), age=3 * DAY)
    folder(tree(hub / "REVIEW-TASK-72", 20), age=2 * DAY)
    d = folder(hub / "REVIEW-TASK-73", age=1 * DAY)
    guard = Guard()
    for number, ref in enumerate(("TASK-70", "TASK-71", "TASK-72", "TASK-73"), 1):
        guard.hold("acme/widgets", number, ref)
    d_key = "widgets: TASK-73 has a live session or open round"
    sizes: dict = {}
    clock = Ticks()
    sweeps = [sweep([hub], guard, grace_seconds=GRACE, now=NOW + 600 * i, runner=Runner(),
                    max_seconds=10.0, clock=clock, sizes=sizes) for i in range(40)]

    unsized = [i for i, sw in enumerate(sweeps) if not sw.held_bytes.get(d_key)]
    # The first three sweeps each walk one big tree before any is known to be
    # long; at PR #192's head d was also unsized on sweeps 9, 16, 29 and 36.
    assert unsized == [0, 1, 2]
    assert sweeps[-1].held_bytes[d_key] == janitor_mod.dir_bytes(d)
    for ref in ("TASK-70", "TASK-71", "TASK-72"):
        key = f"widgets: {ref} has a live session or open round"
        size = janitor_mod.dir_bytes(hub / f"REVIEW-{ref}")
        assert any(sw.held_bytes.get(key) == size for sw in sweeps), f"{ref}'s walk still finishes"


def test_an_expired_figure_from_a_walk_cut_short_keeps_a_kept_walks_place(tmp_path, monkeypatch):
    hub = make_hub(tmp_path)
    long_one = folder(hub / "REVIEW-TASK-70", age=4 * DAY)
    quick = folder(hub / "REVIEW-TASK-71", age=3 * DAY)
    young = folder(hub / "REVIEW-TASK-81", age=2 * DAY)
    guard = Guard()
    for number, ref in enumerate(("TASK-70", "TASK-71", "TASK-81"), 1):
        guard.hold("acme/widgets", number, ref)
    expired = NOW - janitor_mod.SIZE_CACHE_SECONDS - 1
    sizes: dict = {
        # began three sweeps before the one it finished in: cut short
        long_one: (NOW - 4 * DAY, 4096, expired - 1800, expired),
        # began and finished in one sweep: never cut short
        quick: (NOW - 3 * DAY, 4096, expired, expired),
    }
    walked = []
    monkeypatch.setattr(janitor_mod, "held_bytes_of",
                        lambda p, stop, progress=None: walked.append(p.name) or 4096)

    sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(), sizes=sizes)

    assert walked == ["REVIEW-TASK-71", "REVIEW-TASK-81", "REVIEW-TASK-70"], \
        "the long walk's restart goes behind the folders never cut short"
    assert sizes[long_one] == (NOW - 4 * DAY, 4096, NOW, NOW), "finished in one sweep this time"


def test_a_restart_of_a_walk_cut_short_is_kept_when_no_budget_is_left(tmp_path):
    hub = make_hub(tmp_path)
    big = folder(hub / "REVIEW-TASK-70", age=4 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    expired = NOW - janitor_mod.SIZE_CACHE_SECONDS - 1
    sizes: dict = {big: (NOW - 4 * DAY, 4096, expired - 1800, expired)}

    starved = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
                    max_seconds=0.0, sizes=sizes)

    assert starved.held_unsized == 1 and starved.held_resuming == 1
    kept = sizes[big]
    assert isinstance(kept, janitor_mod.HeldWalk), "it stays at the back, not dropped to the front"
    assert kept.total == 0 and kept.stack == [os.fspath(big)] and kept.advanced == expired


def test_a_held_walk_cut_short_restarts_when_its_folder_mtime_moves(tmp_path):
    hub = make_hub(tmp_path)
    big = folder(tree(hub / "REVIEW-TASK-70", 30), age=4 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    sizes: dict = {}
    sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
          max_seconds=10.0, clock=Ticks(), sizes=sizes)
    assert isinstance(sizes[big], janitor_mod.HeldWalk)
    sizes[big].total += 10 ** 9  # a stale partial figure must not survive
    folder(big, age=3 * DAY, files=("new.diff",))

    later = sweep([hub], guard, grace_seconds=GRACE, now=NOW + 60, runner=Runner(),
                  sizes=sizes)

    assert later.held_total == janitor_mod.dir_bytes(big)
    assert sizes[big] == (NOW - 3 * DAY, janitor_mod.dir_bytes(big), NOW + 60, NOW + 60)


def test_a_held_walk_cut_short_is_kept_when_no_budget_is_left_to_resume_it(tmp_path):
    hub = make_hub(tmp_path)
    big = folder(tree(hub / "REVIEW-TASK-70", 30), age=4 * DAY)
    guard = Guard()
    guard.hold("acme/widgets", 7, "TASK-70")
    sizes: dict = {}
    sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
          max_seconds=10.0, clock=Ticks(), sizes=sizes)
    kept = sizes[big]

    starved = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner(),
                    max_seconds=0.0, sizes=sizes)

    assert starved.held_unsized == 1 and starved.held_resuming == 1
    assert sizes[big] is kept, "the walk keeps its place for a sweep with budget"


def test_a_held_walk_resumes_from_its_progress(tmp_path):
    root = tree(tmp_path / "big", 6)
    progress = janitor_mod.HeldWalk(0.0, NOW, 0, [os.fspath(root)])
    asked = []

    def stop():
        asked.append(1)
        return len(asked) > 3

    assert janitor_mod.held_bytes_of(root, stop, progress) is None
    assert progress.total > 0 and progress.stack, "the walk left its place"
    assert janitor_mod.held_bytes_of(root, lambda: False, progress) == janitor_mod.dir_bytes(root)


# -- a task-less round's own folder, end to end (issue #232) --------------------


@pytest.fixture
def spawn_ws(tmp_path, monkeypatch):
    monkeypatch.setattr(janitor_mod, "disk_used_pct", lambda path: 50.0)
    root = tmp_path / "ws"
    hub = make_hub(root, "widgets")
    config = Config(
        workspace_root=root,
        hub_template="{root}/{repo}/main",
        state_path=tmp_path / "state.db",
        janitor_interval_minutes=10,
        round_cap=3,
    )
    return config, hub


def test_a_task_less_round_spawns_into_its_own_recorded_folder(spawn_ws, caplog):
    """AC 2: a CR2 round (no review task) gets `<hub>/REVIEW-pr<N>`, made by
    the daemon, named in its directive and its spawn log line, and recorded
    on its spawn row with the spawn time. The janitor holds it while the
    session lives -- whatever its age -- and removes it once the round is
    over."""
    config, hub = spawn_ws
    w, _, al = watcher(config, make_pr(), [], task=None)
    before = int(time.time())

    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        decision = w.evaluate("acme", "widgets", 7)

    own = hub / "REVIEW-pr7"
    assert decision.session and own.is_dir()
    (enqueued,) = al.enqueued
    directive = enqueued["directive"]
    assert str(own) in directive
    # One checkout location, not two (round 1 of PR #233): the standing
    # `../REVIEW-<review task ref>` rule is replaced, not contradicted.
    assert _task_less_reviewer_rule(own, 1) in directive
    assert _REVIEWER_RULE not in directive
    assert "../REVIEW-<review task ref> <the PR head>" not in directive
    assert f"git worktree add --detach {own}/wt-r1 <the PR head>" in directive
    assert enqueued["cwd"] == hub / "main", "the session still starts in main/"
    assert any("no open Alissa review task (CR2)" in r.getMessage()
               and str(own) in r.getMessage() for r in caplog.records)
    row = w.state.find_spawn_by_session(decision.session)
    assert row["folder"] == str(own) and row["task_ref"] is None
    assert row["spawned_at"] >= before

    # Live, and older than any grace: held by its recorded folder.
    (own / "notes.md").write_text("scratch")
    old = time.time() - GRACE * 3
    for each in (own / "notes.md", own):
        os.utime(each, (old, old))
    stranger = young_checkout(hub, "REVIEW-TASK-99", hours=GRACE * 3 / HOUR)
    al.sessions = [ManagedSession(name=decision.session, status="busy")]

    result = w._run_janitor()

    assert own.is_dir(), "held while its session lives"
    assert not stranger.exists(), "the live round does not hold the hub"
    assert result is not None and [p for p, _ in result.held] == [own]

    # The round ends: its session is reaped and gone from the roster.
    al.sessions = []
    w.state.record_reap(decision.session)
    w._janitor_last -= 10 * 60
    w._run_janitor()

    assert not own.exists(), "removable once the round is over"


def test_a_task_round_records_its_review_checkout_and_makes_nothing(spawn_ws):
    config, hub = spawn_ws
    w, _, al = watcher(config, make_pr(), [])

    decision = w.evaluate("acme", "widgets", 7)

    row = w.state.find_spawn_by_session(decision.session)
    assert row["folder"] == str(hub / "REVIEW-TASK-500")
    assert not (hub / "REVIEW-TASK-500").exists(), "the reviewer makes its checkout"
    directive = al.enqueued[0]["directive"]
    assert _REVIEWER_RULE in directive, "a task round keeps the standing rule"
    assert "REVIEW-pr7" not in directive


@pytest.mark.parametrize("template", [
    ROUND_1_DIRECTIVE, ROUND_K_DIRECTIVE, PLAN_ROUND_1_DIRECTIVE,
    PLAN_ROUND_K_DIRECTIVE, DISCOVERY_LIGHT_DIRECTIVE,
])
def test_every_reviewer_template_swaps_in_the_task_less_rule(template):
    """Every reviewer template embeds `_REVIEWER_RULE` verbatim, so the
    task-less swap lands in each, exactly once, and leaves no second
    checkout location behind."""
    assert template.count(_REVIEWER_RULE) == 1
    own = Path("/ws/widgets/REVIEW-pr7")

    out = _with_task_less_reviewer_rule(template, own, 2)

    assert out.count(_task_less_reviewer_rule(own, 2)) == 1
    assert "../REVIEW-<review task ref>" not in out.replace(
        "the `../REVIEW-<review task ref>` location", "")
    assert "This replaces the `../REVIEW-<review task ref>` location" in out


def test_the_task_less_rule_is_appended_when_a_template_lacks_the_rule():
    own = Path("/ws/widgets/REVIEW-pr7")
    out = _with_task_less_reviewer_rule("Review it.", own, 1)
    assert out == "Review it. " + _task_less_reviewer_rule(own, 1)


def test_each_task_less_round_gets_its_own_checkout_leaf():
    """Issue #234: `REVIEW-pr<N>` is shared by every task-less round of a PR
    and reviewers never delete, so a single `<folder>/wt` collided on the
    second round. Each round names its own leaf inside the held folder, adds
    it detached, and reuses it when a re-spawn of the same round finds it."""
    own = Path("/ws/widgets/REVIEW-pr7")
    first, second = task_less_checkout(own, 1), task_less_checkout(own, 2)

    assert first != second
    assert first.parent == own and second.parent == own, "still inside the held folder"
    rule = _task_less_reviewer_rule(own, 2)
    assert f"git worktree add --detach {second} <the PR head>" in rule
    assert f"git -C {second} checkout --detach <the PR head>" in rule
    assert str(first) not in rule
    assert f"{own}/wt " not in rule and f"{own}/wt`" not in rule


def test_a_second_task_less_round_does_not_name_the_first_rounds_checkout(spawn_ws):
    """Issue #234, end to end: round 1's checkout is still on disk in
    `REVIEW-pr<N>` when a second task-less round spawns; the new round's
    directive names a fresh leaf, so `git worktree add` never meets it."""
    config, hub = spawn_ws
    own = hub / "REVIEW-pr7"
    stale = task_less_checkout(own, 1)
    stale.mkdir(parents=True)
    (stale / "README.md").write_text("round 1's checkout")
    w, _, al = watcher(config, make_pr(sha="def456"), [review("CHANGES_REQUESTED")], task=None)

    decision = w.evaluate("acme", "widgets", 7)

    assert decision.session and decision.round == 2
    directive = al.enqueued[0]["directive"]
    fresh = task_less_checkout(own, 2)
    assert f"git worktree add --detach {fresh} <the PR head>" in directive
    assert not fresh.exists(), "the reviewer makes its checkout"
    assert f"worktree add --detach {stale} " not in directive
    assert (stale / "README.md").is_file(), "the daemon leaves round 1's checkout alone"


def test_a_dry_run_task_less_spawn_makes_no_folder(spawn_ws):
    config, hub = spawn_ws
    config = Config(workspace_root=config.workspace_root, hub_template=config.hub_template,
                    state_path=config.state_db, round_cap=3, dry_run=True)
    w, _, _ = watcher(config, make_pr(), [], task=None)

    w.evaluate("acme", "widgets", 7)

    assert not (hub / "REVIEW-pr7").exists()


# -- escalation: Needs-you rows in the fleet vitals (issue #232) ------------------


def test_seat_inbox_rows_flag_a_volume_under_two_gb_free():
    low = fleet_vitals.seat_inbox_rows(
        "/workspace", free_bytes=fleet_vitals.VOLUME_LOW_BYTES - 1, used_pct=99.0,
    )
    enough = fleet_vitals.seat_inbox_rows(
        "/workspace", free_bytes=fleet_vitals.VOLUME_LOW_BYTES, used_pct=95.0,
    )
    unreadable = fleet_vitals.seat_inbox_rows("/workspace", free_bytes=None)

    assert enough == [] and unreadable == []
    (row,) = low
    assert row["kind"] == "volume-low" and row["isPr"] is False
    assert row["repo"] is None and row["number"] is None
    assert "/workspace" in row["subject"] and "99.0% used" in row["subject"]
    assert row["lever"]


def test_the_daemon_pushes_both_needs_you_rows_ahead_of_the_pr_pages(tmp_path, monkeypatch):
    """AC 3: under 2 GB free the snapshot carries `volume-low`, and while the
    ledger refuses passes `ledger-unwritable` (with its age) -- ahead of the
    per-PR rows, so the list cap never drops them."""
    monkeypatch.setattr(fleet_vitals, "disk_free_bytes", lambda path: 700 * 1024 ** 2)
    monkeypatch.setattr(fleet_vitals, "volume_used_pct", lambda path: 99.0)
    sources = FakeSources()
    page = {"kind": "stalled", "repo_slug": "acme/widgets", "number": 7,
            "age_seconds": 60, "url": "https://github.com/acme/widgets/pull/7"}
    sources.inbox = lambda: {"live": [page] * (fleet_vitals.LIST_CAP + 5)}
    unwritable = {"for": 125.0}
    pusher = FleetVitalsPusher(
        Config(workspace_root=tmp_path, state_path=tmp_path / "state.db"),
        sources, FakeVitalsClient(), clock=lambda: WALL,
        ledger_reader=lambda: unwritable["for"],
    )

    body = pusher.build(heartbeat_at=WALL, queue_depth=0)

    kinds = [row["kind"] for row in body["inbox"]]
    assert kinds[:2] == ["ledger-unwritable", "volume-low"]
    assert len(kinds) == fleet_vitals.LIST_CAP
    assert body["inbox"][0]["ageS"] == 125
    assert "700.0 MiB free" in body["inbox"][1]["subject"]

    unwritable["for"] = None
    monkeypatch.setattr(fleet_vitals, "disk_free_bytes", lambda path: 30 * 1024 ** 3)
    body = pusher.build(heartbeat_at=WALL, queue_depth=0)
    assert {row["kind"] for row in body["inbox"]} == {"stalled"}


def test_the_watcher_wires_its_ledger_streak_into_the_vitals(ws, monkeypatch):
    w, _, _ = ws
    seen = {}

    def fake_build_pusher(config, **kwargs):
        seen.update(kwargs)
        return None

    from alissa.tools.github.revloop import loop as loop_module
    monkeypatch.setattr(loop_module, "build_pusher", fake_build_pusher)
    config = Config(workspace_root=w.config.workspace_root,
                    state_path=w.config.state_db, fleet_vitals_enabled=True)
    fresh = ReviewWatcher(config, github=FakeGitHub(make_pr(), []), alissa=FakeAlissa(),
                          state=w.state)

    assert seen["ledger_reader"]() is None
    fresh._note_ledger_unwritable()
    assert seen["ledger_reader"]() is not None


def test_an_unwritable_ledger_still_sweeps_and_pushes_vitals_on_the_first_pass(
    ws, monkeypatch, caplog
):
    """AC 3: the ledger-unwritable condition escalates on its FIRST pass --
    an ERROR line, the vitals push (whose snapshot carries the row) and a
    janitor sweep, the one part of a pass that frees space -- and the pass is
    still refused."""
    from alissa.tools.github.revloop.loop import LedgerUnwritable

    w, _, hub = ws
    monkeypatch.setattr(w.state, "writable", lambda: False)
    pushed = []
    monkeypatch.setattr(w, "_push_fleet_vitals",
                        lambda completed_at: pushed.append(w._ledger_unwritable_for()))
    scratch, review = stale_pair(hub, 7, "TASK-70")

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        with pytest.raises(LedgerUnwritable):
            w.poll_once()

    (line,) = [r for r in caplog.records if "cannot be written" in r.getMessage()]
    assert line.levelno == logging.ERROR
    assert pushed == [pytest.approx(0.0, abs=5)]
    assert not scratch.exists() and not review.exists(), "the janitor ran"


# -- a finished review needs no grace (studio issue #4761) ---------------------

FLEET_GRACE = 180 * 60  # the fleet's ALISSA_REVIEW_JANITOR_GRACE_MINUTES


class PrStates:
    """A fake `pr_state`: answers from a dict (True = merged or closed),
    counting every read."""

    def __init__(self, states, error=None):
        self.states = dict(states)
        self.error = error
        self.reads: list[tuple[str, int]] = []

    def __call__(self, full_name, number):
        self.reads.append((full_name, number))
        if self.error is not None:
            raise self.error
        return self.states.get((full_name, number))


def spawn_row(number, round_=1, task_ref=None, folder_=None, repo="acme/widgets"):
    return {"repo": repo, "number": number, "round": round_, "task_ref": task_ref,
            "folder": None if folder_ is None else str(folder_)}


def finished_sweep(hubs, rows, states, guard=None, **kw):
    finished = janitor_mod.FinishedReviews(rows, states)
    result = sweep(hubs, guard or Guard(), grace_seconds=FLEET_GRACE, now=NOW,
                   runner=Runner(), finished=finished, **kw)
    return result, finished


def test_a_merged_prs_folders_go_on_the_next_pass_inside_the_grace(tmp_path):
    """AC 1: the 2026-11-10 shape -- r1, r2 and r3 folders of a PR merged an
    hour ago, all inside the fleet's 180-minute grace, no live round: every
    one is reclaimed on the next pass, counted as a finished review."""
    hub = make_hub(tmp_path)
    young = HOUR
    r1 = folder(hub / "REVIEW-pr4727", age=young)
    r2 = folder(hub / "REVIEW-TASK-70", age=young)
    r3 = folder(hub / "main" / "REVIEW-TASK-70-r3", age=young)
    scratch = folder(hub / "main" / ".review-scratch-pr4727-r2", age=young)
    rows = [spawn_row(4727, 1, None, hub / "REVIEW-pr4727"),
            spawn_row(4727, 2, "TASK-70", hub / "REVIEW-TASK-70"),
            spawn_row(4727, 3, "TASK-70", hub / "REVIEW-TASK-70")]
    states = PrStates({("acme/widgets", 4727): True})

    result, finished = finished_sweep([hub], rows, states)

    assert not any(p.exists() for p in (r1, r2, r3, scratch))
    assert result.reclaimed == {"widgets": {janitor_mod.RECLAIM_FINISHED: 4}}
    assert result.fresh == 0
    assert states.reads == [("acme/widgets", 4727)], "one read per PR per pass"
    assert finished.lookups == 1


def test_an_open_prs_folder_inside_the_grace_is_kept(tmp_path):
    """AC 1: the grace keeps protecting an open PR's folders between rounds;
    an unreadable state (None) is not finished either."""
    hub = make_hub(tmp_path)
    open_pr = folder(hub / "REVIEW-TASK-80", age=HOUR)
    unknown = folder(hub / "REVIEW-pr9", age=HOUR)
    rows = [spawn_row(8, 2, "TASK-80"), spawn_row(9)]
    states = PrStates({("acme/widgets", 8): False})

    result, _ = finished_sweep([hub], rows, states)

    assert open_pr.is_dir() and unknown.is_dir()
    assert result.removed == [] and result.fresh == 2 and result.reclaimed == {}


def test_a_merged_pr_with_a_live_round_keeps_its_folder(tmp_path):
    """'And its round has ended': a held folder is never reclaimed, finished
    PR or not -- the guard decides first and the PR state is not read."""
    hub = make_hub(tmp_path)
    own = folder(hub / "REVIEW-pr7", age=HOUR)
    guard = Guard()
    guard.hold("acme/widgets", 7, None, folder=own)
    states = PrStates({("acme/widgets", 7): True})

    result, _ = finished_sweep([hub], [spawn_row(7, 1, None, own)], states, guard)

    assert own.is_dir() and result.removed == []
    assert states.reads == []


def test_a_folder_the_ledger_cannot_attribute_keeps_the_grace(tmp_path):
    """No guessing: a folder no row names, a hub whose slug two owners
    share, and a task ref two PRs carry all stay under the grace."""
    hub = make_hub(tmp_path)
    nameless = folder(hub / "REVIEW-TASK-99", age=HOUR)
    shared_slug = folder(hub / "main" / ".review-scratch-pr5-r1", age=HOUR)
    shared_task = folder(hub / "REVIEW-TASK-55", age=HOUR)
    rows = [spawn_row(5, repo="acme/widgets"), spawn_row(5, repo="other/widgets"),
            spawn_row(6, 2, "TASK-55"), spawn_row(16, 2, "TASK-55")]
    states = PrStates({("acme/widgets", n): True for n in (5, 6, 16)}
                      | {("other/widgets", 5): True})

    result, _ = finished_sweep([hub], rows, states)

    assert nameless.is_dir() and shared_slug.is_dir() and shared_task.is_dir()
    assert result.removed == [] and states.reads == []


def test_pr_state_reads_are_capped_and_a_failure_stops_them(tmp_path, caplog):
    hub = make_hub(tmp_path)
    paths = [folder(hub / f"REVIEW-pr{n}", age=HOUR) for n in (1, 2, 3)]
    rows = [spawn_row(n) for n in (1, 2, 3)]
    states = PrStates({("acme/widgets", n): True for n in (1, 2, 3)})

    result, _ = finished_sweep([hub], rows, states)
    assert len(result.removed) == 3

    capped = janitor_mod.FinishedReviews(rows, states, max_lookups=1)
    paths = [folder(hub / f"REVIEW-pr{n}", age=HOUR) for n in (1, 2, 3)]
    result = sweep([hub], Guard(), grace_seconds=FLEET_GRACE, now=NOW,
                   runner=Runner(), finished=capped)
    assert len(result.removed) == 1 and capped.lookups == 1
    assert sum(p.is_dir() for p in paths) == 2

    failing = PrStates({}, error=RuntimeError("API rate limit exceeded"))
    with caplog.at_level(logging.WARNING, logger="alissa.tools.github"):
        result, _ = finished_sweep([hub], rows, failing)
    assert result.removed == [] and len(failing.reads) == 1, "no read after a failure"
    assert any("no more PR states are read" in r.getMessage() for r in caplog.records)


def test_review_task_cache_rows_attribute_a_round_one_checkout(tmp_path):
    """A round-1-only PR: its spawn row has no task ref, but the CR2 cache
    maps the PR to the review task its reviewer created."""
    hub = make_hub(tmp_path)
    checkout = folder(hub / "REVIEW-TASK-71", age=HOUR)
    rows = [spawn_row(7), {"repo": "acme/widgets", "number": 7, "task_ref": "TASK-71"}]

    result, _ = finished_sweep([hub], rows, PrStates({("acme/widgets", 7): True}))

    assert not checkout.exists()
    assert result.reclaimed_count(janitor_mod.RECLAIM_FINISHED) == 1


def test_a_task_less_round_one_holds_exactly_its_own_folder(tmp_path):
    """AC 2: a live task-less r1 (its spawn row records `REVIEW-pr<N>`, no
    task ref) holds its own folder -- found by its session's ledger row --
    and never a sibling's: the sibling round's folder of another, merged PR
    in the same hub is reclaimed inside the grace."""
    hub = make_hub(tmp_path, "studio.alissa.app")
    own = folder(hub / "REVIEW-pr4761", age=HOUR)
    sibling = folder(hub / "REVIEW-pr4760", age=HOUR)
    sibling_task = folder(hub / "REVIEW-TASK-1029981026", age=HOUR)
    repo = "ali-fhr/studio.alissa.app"
    rows = [spawn_row(4761, 1, None, own, repo=repo),
            spawn_row(4760, 1, None, sibling, repo=repo),
            spawn_row(4760, 2, "TASK-1029981026", hub / "REVIEW-TASK-1029981026", repo=repo)]
    guard = Guard()
    guard.hold(repo, 4761, None, folder=own)  # the live r1's spawn row
    states = PrStates({(repo, 4761): True, (repo, 4760): True})

    result, _ = finished_sweep([hub], rows, states, guard)

    assert own.is_dir()
    assert not sibling.exists() and not sibling_task.exists()
    assert (repo, 4761) not in states.reads


def test_the_default_warn_pct_is_70_below_the_hosting_alert():
    """AC 3: the pressure grace starts before the hosting provider's 75%
    notice."""
    from alissa.tools.github.revloop import config as config_mod

    assert config_mod.DEFAULT_JANITOR_WARN_PCT == 70
    assert Config(workspace_root=Path("/ws")).janitor_warn_pct == 70


def test_the_per_hub_counts_name_finished_past_grace_and_held(tmp_path):
    """AC 3: the sweep line's per-hub tail -- reclaimed as finished review,
    reclaimed past the grace, held."""
    widgets = make_hub(tmp_path, "widgets")
    gadgets = make_hub(tmp_path, "gadgets")
    folder(widgets / "REVIEW-pr1", age=HOUR)                   # finished
    folder(widgets / "REVIEW-pr2", age=FLEET_GRACE + 60)       # past grace
    held = folder(widgets / "REVIEW-pr3", age=FLEET_GRACE + 60)
    folder(gadgets / "REVIEW-pr4", age=HOUR)                   # finished
    rows = [spawn_row(1), spawn_row(4, repo="acme/gadgets")]
    guard = Guard()
    guard.hold("acme/widgets", 3, None, folder=held)
    states = PrStates({("acme/widgets", 1): True, ("acme/gadgets", 4): True})

    result, _ = finished_sweep([widgets, gadgets], rows, states, guard)

    assert janitor_mod.hub_summary(result) == (
        "; per hub: gadgets 1 finished review, 0 past grace, 0 held; "
        "widgets 1 finished review, 1 past grace, 1 held"
    )
    assert janitor_mod.hub_summary(janitor_mod.SweepResult()) == ""


def test_the_watcher_reclaims_a_merged_prs_folder_and_logs_the_counts(ws, caplog):
    """End to end: a reaped round of a PR GitHub reports merged, its folder an
    hour old under a 180-minute grace -- reclaimed by the next sweep through
    the seat's GitHub client, and the INFO line counts it per hub."""
    from test_loop import FakeGitHub as _FakeGitHub

    w, _, hub = ws
    w.config = Config(workspace_root=w.config.workspace_root,
                      hub_template="{root}/{repo}/main",
                      state_path=w.config.state_db, janitor_grace_minutes=180)
    w.github = _FakeGitHub(make_pr(state="closed", merged=True), [])
    session = "review-widgets-pr7-r1-aaaaaa"
    own = hub / "REVIEW-pr7"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session=session, task_ref=None, folder=str(own))
    w.state.record_reap(session)
    young_checkout(hub, "REVIEW-pr7", hours=1).rename(own)
    open_left = hub / "REVIEW-TASK-80"
    open_left.mkdir()

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert result is not None and not own.exists()
    assert open_left.is_dir(), "a folder no row names keeps the grace"
    assert w.github.pr_fetches == 1
    (line,) = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("janitor: removed")]
    assert "removed 1 folder(s)" in line
    assert "(1 finished review, 0 past grace)" in line
    assert "; per hub: widgets 1 finished review, 0 past grace, 0 held" in line


def test_the_watcher_keeps_an_open_prs_folder_inside_the_grace(ws):
    w, _, hub = ws
    w.config = Config(workspace_root=w.config.workspace_root,
                      hub_template="{root}/{repo}/main",
                      state_path=w.config.state_db, janitor_grace_minutes=180)
    session = "review-widgets-pr7-r1-aaaaaa"
    own = hub / "REVIEW-pr7"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session=session, task_ref=None, folder=str(own))
    w.state.record_reap(session)
    young_checkout(hub, "REVIEW-pr7", hours=1).rename(own)

    result = w._run_janitor()

    assert own.is_dir() and result is not None and result.removed == []


# -- an ended round stops holding (issue #249) ---------------------------------


def ended_round_ws(ws, *, merged=True, spawned_ago=30 * 60):
    """The 2026-11-19 seat shape: a 60-minute grace, one round of PR 7 spawned
    `spawned_ago` seconds ago with no `reaps` row, its recorded `REVIEW-pr7`
    folder 20 minutes old -- inside the grace."""
    from test_loop import FakeGitHub as _FakeGitHub

    w, alissa, hub = ws
    w.config = Config(workspace_root=w.config.workspace_root,
                      hub_template="{root}/{repo}/main",
                      state_path=w.config.state_db, janitor_grace_minutes=60)
    w.github = _FakeGitHub(
        make_pr(state="closed", merged=True) if merged else make_pr(), []
    )
    session = "review-widgets-pr7-r1-aaaaaa"
    own = hub / "REVIEW-pr7"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=1, head_sha="s",
                         session=session, task_ref=None, folder=str(own))
    w.state._db.execute("UPDATE spawns SET spawned_at = ?",
                        (int(time.time() - spawned_ago),))
    w.state._db.commit()
    young_checkout(hub, "REVIEW-pr7", hours=1 / 3).rename(own)
    return w, alissa, own, session


def test_a_gone_session_with_no_reap_row_no_longer_holds_a_merged_prs_folder(ws, caplog):
    """AC 1: no `reaps` row (the session ended by itself), not in the roster,
    no owed post, PR merged -- reclaimed as a finished review on the next
    sweep, the 60-minute grace unexpired."""
    w, _, own, session = ended_round_ws(ws)
    assert not w.state.is_reaped(session)

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert result is not None and not own.exists()
    assert result.reclaimed_count(janitor_mod.RECLAIM_FINISHED) == 1
    assert result.held == []
    (line,) = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("janitor: removed")]
    assert "(1 finished review, 0 past grace)" in line


def test_a_listed_session_still_holds_and_is_counted_as_held(ws, caplog):
    """AC 2/3: the same round with its session in the roster -- held, and
    counted (and named) as held on the sweep line, not as inside the grace."""
    w, alissa, own, session = ended_round_ws(ws)
    alissa.sessions = [ManagedSession(name=session, status="busy")]

    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert own.is_dir()
    assert result is not None and result.fresh == 0
    assert result.held == [(own, "PR #7 has a live session or open round")]
    assert result.held_by_hub == {"widgets": 1}
    assert w.github.pr_fetches == 0, "a held folder's PR is not read"
    (line,) = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("janitor: removed")]
    assert "1 held by a live round" in line and "0 inside the grace" in line
    assert "widgets: PR #7 has a live session or open round" in line
    assert "; per hub: widgets 0 finished review, 0 past grace, 1 held" in line


def test_an_owed_verdict_post_still_holds_an_ended_round(ws):
    """AC 2: no session, but a verdict post is still owed -- held."""
    w, _, own, _ = ended_round_ws(ws)
    w.state.note_verdict_post_owed("acme/widgets", 7, 1, "s")

    result = w._run_janitor()

    assert own.is_dir()
    assert result is not None and [p for p, _ in result.held] == [own]


def test_a_spawn_inside_the_spawn_window_holds_with_no_session_listed(ws):
    """AC 2: enqueued a minute ago, no session listed yet -- held; the same
    row past SPAWN_HOLD_SECONDS holds nothing."""
    assert janitor_mod.SPAWN_HOLD_SECONDS < 60 * 60, "minutes, not 90"
    w, _, own, _ = ended_round_ws(ws, spawned_ago=60)

    result = w._run_janitor()

    assert own.is_dir()
    assert result is not None and [p for p, _ in result.held] == [own]

    w.state._db.execute("UPDATE spawns SET spawned_at = ?",
                        (int(time.time() - janitor_mod.SPAWN_HOLD_SECONDS - 60),))
    w.state._db.commit()
    w._janitor_last -= 10 * 60
    result = w._run_janitor()

    assert not own.exists() and result is not None and result.held == []


def test_an_open_prs_folder_with_an_ended_round_keeps_the_grace(ws):
    """AC 2: the grace still protects folders between rounds."""
    w, _, own, _ = ended_round_ws(ws, merged=False)

    result = w._run_janitor()

    assert own.is_dir()
    assert result is not None and result.held == [] and result.fresh == 1
    assert w.github.pr_fetches == 1


def test_the_sweep_line_counts_pr_states_read_and_unreadable(ws, caplog):
    """AC 3: one count on the INFO line -- how many PR states were read and
    how many could not be; the per-PR line stays at DEBUG."""
    w, _, own, _ = ended_round_ws(ws)

    def unreadable(owner, repo, number):
        raise CommandError(["gh", "api"], 1, "HTTP 502")

    w.github.pull_request = unreadable
    with caplog.at_level(logging.DEBUG, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert own.is_dir() and result is not None and result.fresh == 1
    (line,) = [r for r in caplog.records
               if r.getMessage().startswith("janitor: removed")]
    assert line.levelno == logging.INFO
    assert line.getMessage().endswith(
        "; 1 folder(s) asked about (0 unattributed, 0 over the read cap); "
        "1 PR read(s): 0 open, 0 merged, 0 closed, 1 failed"
    )
    assert any(r.levelno == logging.DEBUG and "acme/widgets#7 unreadable"
               in r.getMessage() for r in caplog.records)

    caplog.clear()
    w.github = FakeGitHub(make_pr(state="closed", merged=True), [])
    w._janitor_last -= 10 * 60
    with caplog.at_level(logging.INFO, logger="alissa.tools.github"):
        w._run_janitor()
    (line,) = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("janitor: removed")]
    assert line.endswith(
        "; 1 folder(s) asked about (0 unattributed, 0 over the read cap); "
        "1 PR read(s): 0 open, 1 merged, 0 closed, 0 failed"
    )


def test_finished_reviews_counts_unreadable_answers_and_raises(tmp_path):
    hub = make_hub(tmp_path)
    for n in (1, 2, 3):
        folder(hub / f"REVIEW-pr{n}", age=HOUR)
    rows = [spawn_row(n) for n in (1, 2, 3)]
    states = PrStates({("acme/widgets", 1): True, ("acme/widgets", 3): False})

    _, finished = finished_sweep([hub], rows, states)

    assert finished.lookups == 3 and finished.unreadable == 1
    assert finished.read_summary() == (
        "; 3 folder(s) asked about (0 unattributed, 0 over the read cap); "
        "3 PR read(s): 1 open, 0 merged, 1 closed, 1 failed"
    )

    failing = PrStates({}, error=RuntimeError("API rate limit exceeded"))
    _, finished = finished_sweep([hub], rows, failing)
    assert finished.lookups == 1 and finished.unreadable == 1


def test_a_held_folder_inside_the_grace_is_held_not_fresh(tmp_path):
    """AC 3, at the sweep: a guard-held young folder lands in `held` and
    `held_by_hub` with its reason, and is sized like any held folder."""
    hub = make_hub(tmp_path)
    own = folder(hub / "REVIEW-pr7", age=HOUR)
    guard = Guard()
    guard.hold("acme/widgets", 7, None, folder=own)

    result = sweep([hub], guard, grace_seconds=GRACE, now=NOW, runner=Runner())

    assert own.is_dir() and result.fresh == 0
    assert result.held == [(own, "PR #7 has a live session or open round")]
    assert result.held_by_hub == {"widgets": 1}
    assert result.held_total > 0


# -- a queued round holds its folder (issue #251) ------------------------------


def live_queue(session, *, dispatched=False, items=1):
    """One queue as `alissa tmux queue ls --json` lists it (keys read live
    on the seat): `session` on the queue, its items the waiting prompts."""
    now_ms = int(time.time() * 1000)
    return {
        "agent": "claude", "claudeSessionId": None, "cwd": "/w", "repo": None,
        "respawn": False, "respawnHistory": [], "session": session,
        "items": [
            {"id": f"q{i}", "text": "prompt", "attempts": 1 if dispatched else 0,
             "createdAt": now_ms, "lastDispatchedAt": now_ms if dispatched else None}
            for i in range(items)
        ],
    }


def queued_round_ws(ws, *, dispatched=False, prefixed=True):
    """PR 7's round 2, queued past SPAWN_HOLD_SECONDS and not in the live
    roster yet; its reused `REVIEW-pr7` (holding round 1's `wt-r1`) is
    20 minutes old and the PR is merged -- the shape the review of #250
    named. The queue lists the session (as `ali-<name>` unless
    `prefixed=False`) in the live `queue ls --json` shape -- `session` on
    the queue, prompt items without one -- undispatched unless
    `dispatched`."""
    w, alissa, own, _ = ended_round_ws(ws)
    (own / "wt-r1").mkdir()
    session = "review-widgets-pr7-r2-bbbbbb"
    w.state.record_spawn(repo="acme/widgets", number=7, round_=2, head_sha="t",
                         session=session, task_ref=None, folder=str(own))
    w.state._db.execute(
        "UPDATE spawns SET spawned_at = ?",
        (int(time.time() - janitor_mod.SPAWN_HOLD_SECONDS - 5 * 60),),
    )
    w.state._db.commit()
    alissa.queues = [live_queue(f"ali-{session}" if prefixed else session,
                                dispatched=dispatched)]
    return w, alissa, own, session


@pytest.mark.parametrize("prefixed", [True, False])
def test_a_round_waiting_in_the_queue_holds_its_reused_folder(ws, prefixed):
    """Past the spawn window, absent from the roster, no owed post -- but
    still queued: held, and its PR state is not read."""
    w, _, own, _ = queued_round_ws(ws, prefixed=prefixed)

    result = w._run_janitor()

    assert own.is_dir() and (own / "wt-r1").is_dir()
    assert result is not None
    assert result.held == [(own, "PR #7 has a live session or open round")]
    assert w.github.pr_fetches == 0


def test_a_dispatched_queue_item_no_longer_holds(ws):
    """A dispatched item stays listed; its session is then in the roster or
    gone, so the queue entry itself holds nothing."""
    w, _, own, _ = queued_round_ws(ws, dispatched=True)

    result = w._run_janitor()

    assert not own.exists() and result is not None and result.held == []
    assert result.reclaimed_count(janitor_mod.RECLAIM_FINISHED) == 1


def test_a_queued_round_stops_holding_once_it_leaves_the_queue(ws):
    w, alissa, own, session = queued_round_ws(ws)
    assert w._run_janitor() is not None and own.is_dir()

    alissa.queues = [live_queue(f"ali-{session}", items=0)]
    w._janitor_last -= 10 * 60
    result = w._run_janitor()

    assert not own.exists() and result is not None and result.held == []


def test_an_unreadable_queue_holds_nothing_extra_and_still_sweeps(ws, caplog):
    """`list_queues` None (the CLI did not answer): the sweep runs as before
    issue #251 -- the guard holds no queued round, said at DEBUG."""
    w, alissa, own, _ = queued_round_ws(ws)
    alissa.queues = None

    with caplog.at_level(logging.DEBUG, logger="alissa.tools.github"):
        result = w._run_janitor()

    assert result is not None and not own.exists()
    assert any("tmux queue could not be listed" in r.getMessage()
               for r in caplog.records)


def test_a_queued_session_with_no_spawn_row_holds_nothing(ws):
    """Another lane's queued session (no ledger row) is not ours to hold."""
    w, alissa, own, _ = ended_round_ws(ws)
    alissa.queues = [live_queue("ali-develop-acme-widgets-i7-a1")]

    result = w._run_janitor()

    assert not own.exists() and result is not None and result.held == []


def test_queued_sessions_reads_the_queue_session_with_an_undispatched_item():
    """The live shape: the name is the QUEUE's `session`; a queue counts
    while any of its items is undispatched."""
    mixed = live_queue("ali-review-d", dispatched=True)
    mixed["items"].append(live_queue("x")["items"][0])
    queues = [
        live_queue("ali-review-a"),
        live_queue("ali-review-b", dispatched=True),
        live_queue("ali-review-e", items=0),
        mixed,
        live_queue("c"),
        {**live_queue("ali-x"), "session": ""},
        {**live_queue("ali-y"), "session": 7},
        {"items": [{"session": "ali-item-only", "id": "q", "text": "t"}]},
        {**live_queue("ali-z"), "items": ["junk"]},
        "junk",
    ]
    assert janitor_mod.queued_sessions(queues) == {
        "ali-review-a", "review-a", "ali-review-d", "review-d", "c"}
    assert janitor_mod.queued_sessions([]) == set()
    assert janitor_mod.queued_sessions(None) is None
    assert janitor_mod.queued_sessions({"items": []}) is None
