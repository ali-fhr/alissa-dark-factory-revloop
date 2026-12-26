"""Shared fixtures for the revloop test package."""

import pytest


@pytest.fixture(autouse=True)
def isolated_claude_home(tmp_path_factory, monkeypatch):
    """Point Claude Code's state files at scratch directories for EVERY test.

    Issue #136: the loop pre-trusts hub directories for claude by merging
    into `$HOME/.claude.json` and `$CLAUDE_CONFIG_DIR/.claude.json` before
    each spawn and at hub-ify time. Without this fixture a spawn in a test
    would write the test's scratch hubs into the developer's (or the CI
    runner's) REAL claude state. Tests that drive a shell helper build their
    own subprocess env explicitly and are unaffected."""
    home = tmp_path_factory.mktemp("claude-home")
    ccdir = tmp_path_factory.mktemp("claude-config-dir")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ccdir))
    return home, ccdir


@pytest.fixture(autouse=True)
def scratch_upgrade_dir(tmp_path_factory, monkeypatch):
    """Point the self-upgrade request file (issue #193) at a scratch
    directory for EVERY test.

    Every `ReviewWatcher` builds a `SelfUpgrader` whose default directory is
    the container's `/workspace/.alissa-upgrade`; a test that feeds it a
    vitals answer must never read or write the seat's real request file."""
    root = tmp_path_factory.mktemp("alissa-upgrade")
    monkeypatch.setenv("ALISSA_UPGRADE_DIR", str(root))
    return root


@pytest.fixture(autouse=True)
def isolated_boot_probes(monkeypatch):
    """Keep the boot probes (issue #212) off the host for EVERY test.

    A watcher with fleet vitals on runs R1 on its first completed pass, and
    R1's spawn legs shell out to `claude` and to tmux on the reviewers' own
    socket. A test that is not about the probe must not start the
    developer's (or the CI runner's) tmux server or read its Claude login, so
    the probe's default runner refuses; `test_probes.py` passes its own."""
    from alissa.tools.github.revloop import probes
    from alissa.tools.github.revloop.proc import CommandError

    def refuse(argv, **kwargs):
        raise CommandError(argv, -1, "not run in tests")

    monkeypatch.setattr(probes, "proc_run", refuse)


@pytest.fixture(autouse=True)
def isolated_volume_floor(request, monkeypatch):
    """Keep the spawn gate's critical-volume read (issue #253) off the host
    for EVERY test but the floor's own.

    `ReviewWatcher._claim_spawn` stands a round down while the workspace
    volume is at or above `janitor_critical_pct` (92 by default), and it
    reads the volume the test's `workspace_root` sits on -- the runner's own
    disk. A spawn test must not pass or fail on how full the CI machine
    is, so the reading is "under the line" here; `test_janitor_floor.py`
    drives it through `janitor.disk_used_pct` itself."""
    if request.module.__name__.endswith("test_janitor_floor"):
        return
    from alissa.tools.github.revloop.loop import ReviewWatcher

    monkeypatch.setattr(ReviewWatcher, "_critical_volume_pct", lambda self: None)
