"""The workspace janitor: reclaim the disk review rounds leave behind (issue #167).

A reviewer seat is read-only (CR6) and never deletes: `_REVIEWER_RULE` in
loop.py tells every session to write its scratch files under its own checkout
and LEAVE them. Two kinds of folder accumulate under each repo hub that way,
and nothing removed either before this module:

* `<hub>/main/.review-scratch-pr<N>-r<round>/` -- a round's pr.diff, envelope,
  payload files and, often, a `wt/` git worktree (off `<hub>/.source`) with
  its own `node_modules`: 250-950 MB apiece. On 2026-10-12 the Alissa fleet's
  shared volume held 169 of them, 27 GB of a 46 GB volume.
* `<hub>/REVIEW-<task ref>/` -- the throwaway checkout the review skill lets a
  reviewer create beside `main/` when it must run code (`trust.
  review_checkout_name`). Another ~5 GB on the same day. A reviewer whose
  shell sits in its spawn cwd makes it INSIDE `main/` instead
  (`<hub>/main/REVIEW-<task ref>/`): on 2026-10-18 121 of those, 0.6-1.2 GB
  apiece with their own `node_modules`, filled the fleet's 46 GB volume to
  100% while the janitor looked only beside `main/` (issue #177). Both
  places are swept.

Modeled on devloop's janitor.py, but smaller, because what it removes is
smaller in kind: a reviewer's folders hold no unpushed work by construction
(the seat never pushes and never commits for keeps), so there is no holdout
policy and no branch to delete -- only a folder that is old, and that no live
session and no open ledger round still holds. The HOLD is the caller's
(`loop.ReviewWatcher._janitor_guard`, which owns the roster and the ledger);
this module states what a folder is, whether a `Guard` holds it, and removes
it.

Four properties everything here is written around:

* **Only the two shapes, only where they are made.** A scratch folder is a
  `.review-scratch-*` DIRECT child of `<hub>/main`, a review checkout a
  `REVIEW-*` direct child of the hub or of `<hub>/main`; symlinks are never
  candidates. Nothing else under a hub -- `main/`'s own files and its
  `node_modules`, `.source`, a task worktree, an operator's clone -- is ever
  considered, so it is never at risk. A review checkout that is a linked git
  worktree is removed with `git worktree remove --force`, so its record goes
  with it; anything else with `shutil.rmtree`.
* **Old AND unheld.** Age is the newest mtime of the folder and its direct
  children (so a round that writes a fresh file into an old folder renews it),
  and the grace is a day by default. A held folder is kept whatever its age.
  Under disk PRESSURE (issue #177) the grace drops -- to two hours by default
  -- oldest first, only while the volume is still at or above its warn line.
  A FINISHED review needs no grace at all (studio issue #4761): a folder the
  ledger attributes to a PR that is merged or closed on GitHub, and that no
  live round holds, is reclaimed on the next sweep whatever its age
  (`FinishedReviews`). The grace keeps protecting the folders of open PRs
  between rounds. A round's hold ends with its round (issue #249): a spawn
  row holds only while its session is in the live roster, a verdict post is
  still owed for it, it is younger than SPAWN_HOLD_SECONDS, or its session
  still waits in `alissa tmux queue` for a worker slot (issue #251,
  `queued_sessions`).
* **A critical floor** (issue #253). At or above `janitor_critical_pct`
  (92 by default) every folder no `Guard` holds is removable whatever its
  age, oldest first, re-reading the volume before each such removal and
  stopping once it is back under the line (`RECLAIM_CRITICAL`). The caller
  runs that sweep on the pass that reads the line, not at the next interval,
  and spawns no round while the volume stays above it.
* **Held per folder, never per hub** (issue #232). A live round holds the
  folders it can be shown to own: its PR's scratch folders, the checkout its
  review task names, `REVIEW-pr<N>` for its PR, and the folder the ledger
  recorded for it at spawn (`round_folder`). A round that names none of them
  holds nothing else -- its hub's `main/` and `.source` are never candidates
  anyway, and a folder it made but the ledger cannot name is protected by the
  grace, as every fresh folder is. Before issue #232 such a round held every
  checkout in its hub (issues #185, #232: 44 dead checkouts, 33.6 GiB, kept
  for hours on 2026-11-08 by a steady trickle of review-task-less rounds,
  until the volume reached 99% and the ledger went unwritable).
* **Nothing raises past its own concern.** A folder that vanishes mid-sweep,
  an unreadable hub, a failed removal: logged and skipped, because this runs
  at the end of a poll pass that must complete.

Two more bound it (issue #175). The layout is fixed: hubs are found at
`<root>/<repo>` with the session cwd at `<hub>/main`, so under any other
`hub_template` (`layout_supported` says no) the caller sweeps nothing rather
than mis-key the hold. And one sweep removes at most `MAX_REMOVALS` folders in
`MAX_SWEEP_SECONDS`; the rest wait for the next interval (`deferred`).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .alissa import MANAGED_PREFIX, session_repo_slug
from .proc import CommandError, run
from .trust import REVIEW_CHECKOUT_PREFIX, review_checkout_name

log = logging.getLogger(__name__)

# The scratch folder a reviewer writes under its spawn cwd (`<hub>/main`).
SCRATCH_PREFIX = ".review-scratch-"

# What a scratch folder's name says about its round: `pr<N>` and, usually,
# `-r<round>`. Prefix-matched after SCRATCH_PREFIX, so a suffix a session
# appended (`-2`, `.old`) still names its PR. A name that does not parse
# names no PR, and nothing holds it past the grace (issue #232).
_SCRATCH_PR_RE = re.compile(r"pr(?P<number>\d+)(?:-r(?P<round>\d+))?")

# A review-task-less round's own folder (issue #232): `REVIEW-pr<N>`, beside
# `main/`, named by `round_folder` and recorded on the round's spawn row.
# Matched whole after REVIEW_CHECKOUT_PREFIX (an optional `-r<round>` aside),
# so `REVIEW-pr7` names PR 7 and `REVIEW-project-x` names nothing.
_CHECKOUT_PR_RE = re.compile(r"pr(?P<number>\d+)(?:-r\d+)?")

# A round suffix a checkout name may carry after its task ref
# (`REVIEW-TASK-<n>-r<k>`); the hold compares the ref without it.
_ROUND_SUFFIX_RE = re.compile(r"-r\d+$")

# The hub's bare repository, which every worktree (`main/`, a REVIEW-
# checkout, a scratch folder's `wt/`) points into. Its presence is what makes
# a workspace child a hub.
SOURCE_DIR = ".source"

KIND_SCRATCH = "scratch"
KIND_REVIEW = "review-checkout"

# One sweep's bound (issue #175): at most this many removals, and no removal
# started past this many seconds into the sweep. It runs synchronously at the
# end of a poll pass, so a large backlog is drained over several intervals
# instead of stalling one pass for minutes.
MAX_REMOVALS = 25
MAX_SWEEP_SECONDS = 120.0

# The one hub layout the janitor knows: `discover_hubs` reads the root's
# direct children and `scan_hub` reads `<hub>/main`. Named in the caller's
# refusal WARNING.
SUPPORTED_TEMPLATE = "{root}/{repo}/main"

# What `layout_supported` probes a template with: two owners that differ, so a
# template that puts the owner in the path resolves to two different places.
_PROBE_OWNERS = ("janitor-probe-owner-a", "janitor-probe-owner-b")
_PROBE_REPO = "janitor-probe-repo"

# Sustained pressure (issue #232): this many consecutive sweeps at or above
# `janitor_warn_pct` that freed nothing open the pressure episode -- one
# `janitor.volume_pressure` loop event. A sweep that frees bytes is the
# janitor doing its job, not yet an incident.
PRESSURE_SWEEPS = 3

# How long a held folder's cached size is trusted (issue #187). The cache is
# keyed on the folder's newest mtime, which only sees the folder and its
# direct children: a write deeper down (an `npm ci` filling `node_modules`)
# leaves it unchanged. So an entry is re-walked once it is this old, mtime
# or not.
SIZE_CACHE_SECONDS = 60 * 60

# Why a folder was reclaimed (studio issue #4761), counted per hub in
# `SweepResult.reclaimed` and named on the sweep's INFO line: its PR is
# merged or closed and no live round holds it (`finished review`), or it is
# past the grace -- the normal one, or the pressure grace (`past grace`).
RECLAIM_FINISHED = "finished review"
RECLAIM_PAST_GRACE = "past grace"
# Issue #253: removed only because the volume was at or above the critical
# line, inside every grace and with its review not known to be finished.
RECLAIM_CRITICAL = "critical floor"

# What one PR-state read answered (issue #253), counted per sweep so a
# silent "not finished" is visible on the sweep line: GitHub's open, merged
# or closed-unmerged, or a read that failed (`pr_state` answered None or
# raised).
PR_OPEN = "open"
PR_MERGED = "merged"
PR_CLOSED = "closed"
PR_FAILED = "failed"
_PR_ANSWERS = (PR_OPEN, PR_MERGED, PR_CLOSED)

# At most this many PR-state reads per sweep (studio issue #4761). Each is
# one `GET pulls/<n>` on the seat's own GitHub client, so it counts against
# the same hourly budget as the poller's reads; a sweep every 10 minutes
# reads at most 6 x this an hour, and only for folders inside the grace
# whose PR the ledger names. A folder whose PR was not read this sweep is
# kept by the grace, as before.
MAX_PR_LOOKUPS = 30

# How long a spawn row holds its round's folders with no session listed
# (issue #249): the window in which an enqueued round's session may not be
# in the live roster yet. Past it, a row holds only while its session is in
# the roster, still waits in the queue (issue #251, `queued_sessions`), or a
# verdict post is still owed for it -- the live list is the
# authority, so a round whose session ended by itself (or was killed on any
# path other than the reap sweep's, which alone writes a `reaps` row) stops
# holding. Until issue #249 every unreaped row held for STALE_ROUND_SECONDS
# (90 min), longer than the fleet's 60-minute grace, so the finished-review
# reclaim never fired. STALE_ROUND_SECONDS keeps its meaning everywhere else.
SPAWN_HOLD_SECONDS = 10 * 60


def queued_sessions(queues: object) -> "set[str] | None":
    """The session names still WAITING in the alissa tmux queue (`alissa tmux
    queue ls --json`), each both as listed and without the managed `ali-`
    prefix, so a spawn row's name matches either spelling.

    The listing is one queue object per session: `session` sits on the
    QUEUE, and its `items` are that session's prompts (`id`, `text`,
    `createdAt`, `attempts`, `lastDispatchedAt`, ...) with no `session` key
    of their own -- the shape observed live on the seat (review of PR #252).
    A session is waiting while ANY of its items has no `lastDispatchedAt`; a
    dispatched item stays listed, and its session is in the live roster
    then, or has ended, so it holds nothing here (issue #251). None when the
    listing could not be read (not a list): unknown, not empty -- the same
    reading as `parking.queued_items`."""
    if not isinstance(queues, list):
        return None
    names: "set[str]" = set()
    for queue in queues:
        if not isinstance(queue, Mapping):
            continue
        name = queue.get("session")
        if not isinstance(name, str) or not name:
            continue
        if not any(isinstance(item, Mapping) and not item.get("lastDispatchedAt")
                   for item in queue.get("items") or ()):
            continue
        names.add(name)
        if name.startswith(MANAGED_PREFIX):
            names.add(name[len(MANAGED_PREFIX):])
    return names


@dataclass
class HeldWalk:
    """A held folder's size walk that ran out of budget (issue #189), kept
    so the next sweep resumes it instead of starting over: the folder's
    newest mtime when the walk began, the sweep `now` it began at, the bytes
    counted so far, and the directories still to read. A resumed walk's
    total may count a directory removed since it was read; it never counts a
    directory twice.

    `advanced` is the sweep `now` the walk last read a directory (issue
    #191), 0 until it has. Kept walks resume least-recently-advanced first,
    so two walks that each need several sweeps take turns: the one that just
    had the leftover budget waits behind the one that did not."""

    mtime: float
    started: float
    total: int
    stack: "list[str]"
    advanced: float = 0.0


# One held folder's cached size, by path: either a finished walk, as
# (newest mtime, bytes, the sweep `now` the walk began at, the sweep `now` it
# finished in), or a `HeldWalk` that the time budget cut short (issue #189).
# A finished walk that began before the sweep it finished in was cut short
# at least once (issue #197): its folder keeps a kept walk's place in line.
SizeCache = dict[Path, "tuple[float, int, float, float] | HeldWalk"]

# The reason a live round's recorded folder (issue #232) is held under, when
# its name does not already say which round owns it.
RECORDED_FOLDER_HOLD = "a live round recorded it as its folder at spawn"

Runner = Callable[..., str]


@dataclass(frozen=True)
class Candidate:
    """One folder the janitor may remove: its path, which hub it is under,
    what kind it is, and what its name says it belongs to -- the PR number for
    a scratch folder (None when the name does not parse), the task ref for a
    review checkout, or its PR number for a `REVIEW-pr<N>` one (issue #232)."""

    path: Path
    hub: Path
    kind: str
    number: "int | None" = None
    task_ref: "str | None" = None

    @property
    def hub_slug(self) -> str:
        """The hub's repo as a session name carries it (`session_repo_slug`),
        so a hub, a ledger row and a session name compare on one key."""
        return session_repo_slug(self.hub.name)


@dataclass
class Guard:
    """What the live roster and the open ledger rounds hold, per FOLDER.

    Keyed by the repo SLUG (`session_repo_slug` of the repo name) -- the one
    form a hub directory, a ledger row and a session name all reduce to. Two
    repos sharing a name under different owners share a slug, which only ever
    holds MORE than needed. The key None means "every hub": a skill-shaped
    `review-pr-<n>` session names no repo, and holds its PR number anywhere.

    A held round holds exactly the folders it can be shown to own (issue
    #232): its PR's `.review-scratch-pr<N>-*` folders, the `REVIEW-<task
    ref>` checkout its review task names (a `-r<k>` suffix aside), its PR's
    `REVIEW-pr<N>` folder, and the folder its ledger row recorded at spawn
    (`folders`, absolute paths). There is no hub-wide hold any more: a round
    whose review task is not known yet -- every fresh round, and every round
    of a PR no review task was opened for (CR2) -- holds its recorded folder
    and nothing else, and a folder no live round names is removable once it
    is past the grace. Until issue #232 such a round held every checkout in
    its hub (bounded by its spawn time since issue #185, unbounded without
    one), which on 2026-11-08 kept 44 dead checkouts (33.6 GiB) for hours.
    """

    numbers: "dict[str | None, set[int]]" = field(default_factory=dict)
    tasks: "dict[str | None, set[str]]" = field(default_factory=dict)
    folders: "set[str]" = field(default_factory=set)

    def hold(
        self,
        repo: "str | None",
        number: int,
        task_ref: "str | None" = None,
        folder: "Path | str | None" = None,
    ) -> None:
        """Hold PR `number` of `repo` (`owner/name`, a bare name, or a
        session-name slug; None = any hub), the checkout its task names and
        the round's recorded `folder` (an absolute path), when known."""
        slug = None if repo is None else session_repo_slug(repo.rpartition("/")[2])
        self.numbers.setdefault(slug, set()).add(int(number))
        ref = (task_ref or "").strip()
        if ref:
            self.tasks.setdefault(slug, set()).add(ref)
        if folder:
            self.folders.add(_folder_key(folder))

    def _in(self, table: "dict[str | None, set]", slug: str, value: object) -> bool:
        return value in table.get(slug, ()) or value in table.get(None, ())

    def holds(self, candidate: Candidate) -> "str | None":
        """Why `candidate` must stay, or None when nothing holds it."""
        slug = candidate.hub_slug
        if candidate.kind == KIND_SCRATCH:
            if candidate.number is not None and self._in(
                self.numbers, slug, candidate.number
            ):
                return f"PR #{candidate.number} has a live session or open round"
            return None
        ref = _ROUND_SUFFIX_RE.sub("", candidate.task_ref or "")
        if ref and self._in(self.tasks, slug, ref):
            return f"{ref} has a live session or open round"
        if candidate.number is not None and self._in(self.numbers, slug, candidate.number):
            return f"PR #{candidate.number} has a live session or open round"
        if _folder_key(candidate.path) in self.folders:
            return RECORDED_FOLDER_HOLD
        return None


def _folder_key(path: "Path | str") -> str:
    """A folder path as the Guard compares it: absolute and normalized, never
    resolved (a removed folder must still compare)."""
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def round_folder(hub: "Path | str", task_ref: "str | None", number: int) -> Path:
    """The folder a round records as its own at spawn (issue #232): beside
    `main/` in its hub, `REVIEW-<task ref>` when the round has a review task
    (the checkout the reviewer rule tells it to make) and `REVIEW-pr<N>` when
    it has none (a CR2 round, whose reviewer creates its task later)."""
    name = review_checkout_name(task_ref) or f"{REVIEW_CHECKOUT_PREFIX}pr{int(number)}"
    return Path(hub) / name


class FinishedReviews:
    """Whether a folder's review is FINISHED: its PR is merged or closed on
    GitHub (studio issue #4761). Asked by `sweep` only for a folder inside
    the grace that no `Guard` holds -- so "its round has ended" is the
    guard's answer (no live session, no open ledger round, no owed verdict
    post), and this answers the PR half.

    A folder is attributed to ONE PR, through the ledger only, never by
    guessing an owner: the spawn row that recorded it (`folder`, by path or,
    for one made inside `main/`, by name), else what its name says --
    `.review-scratch-pr<N>-*` and `REVIEW-pr<N>` name PR N of the hub's repo,
    and `REVIEW-<task ref>[-r<k>]` names the PR whose spawn row (or CR2
    cache row) carries that review task. The hub's repo is the `owner/name`
    of the ledger rows in that hub; a slug two owners share, a task ref two
    PRs share, or a folder no row names is UNATTRIBUTED and stays under the
    grace.

    Repos compare CASE-INSENSITIVELY (issue #253), as GitHub's owner and
    repo names do: two ledger spellings of one repo (`Owner/4R7-Engine-
    Workers` and `owner/4r7-engine-workers`) are one PR, not two -- before
    issue #253 they made every folder of that hub's PRs ambiguous, so
    unattributed. Folder paths and names are matched case-folded too, so a
    recorded path whose hub directory differs in case from the one on disk
    still names its folder.

    `pr_state(full_name, number)` answers `PR_OPEN`, `PR_MERGED` or
    `PR_CLOSED` (True / False are read as closed / open), or None when it
    could not tell; it is asked once per PR per sweep (this object lives one
    sweep) and at most `max_lookups` times. `RateLimited`-style failures are
    the caller's to map to None; a raise here is caught and stops further
    lookups this sweep. Every question and every answer is counted
    (`read_summary`, issue #253): folders asked about, unattributed and past
    the read cap, and the reads by answer."""

    def __init__(
        self,
        rows: "Iterable[dict]",
        pr_state: "Callable[[str, int], str | bool | None]",
        *,
        max_lookups: int = MAX_PR_LOOKUPS,
    ) -> None:
        self._pr_state = pr_state
        self._max = max_lookups
        self._answers: "dict[tuple[str, int], bool | None]" = {}
        self._lookups = 0
        self._stopped = False
        # Issue #253: folders asked about, those no PR could be attributed
        # to, those whose PR was not read (cap or stop), and reads by answer.
        self._asked = 0
        self._unattributed = 0
        self._unread = 0
        self._answered: "dict[str, int]" = {
            key: 0 for key in (*_PR_ANSWERS, PR_FAILED)
        }
        # casefolded repo -> the first spelling the ledger used for it.
        self._spelling: "dict[str, str]" = {}
        # folder key -> PRs, folder NAME (per slug) -> PRs, (slug, task ref)
        # -> PRs, slug -> repo full names.
        self._by_folder: "dict[str, set[tuple[str, int]]]" = {}
        self._by_name: "dict[tuple[str, str], set[tuple[str, int]]]" = {}
        self._by_task: "dict[tuple[str, str], set[tuple[str, int]]]" = {}
        self._repos: "dict[str, set[str]]" = {}
        for row in rows:
            repo = str(row.get("repo") or "")
            if "/" not in repo:
                continue
            repo = self._spelling.setdefault(repo.casefold(), repo)
            try:
                pr = (repo, int(row["number"]))
            except (KeyError, TypeError, ValueError):
                continue
            slug = session_repo_slug(repo.rpartition("/")[2])
            self._repos.setdefault(slug, set()).add(repo)
            recorded = row.get("folder")
            if recorded:
                self._by_folder.setdefault(
                    _folder_key(recorded).casefold(), set()
                ).add(pr)
                self._by_name.setdefault(
                    (slug, os.path.basename(os.fspath(recorded)).casefold()), set()
                ).add(pr)
            ref = (row.get("task_ref") or "").strip()
            if ref:
                self._by_task.setdefault((slug, ref), set()).add(pr)

    @property
    def lookups(self) -> int:
        """PR-state reads placed this sweep."""
        return self._lookups

    @property
    def unreadable(self) -> int:
        """PR-state reads placed this sweep that could not tell (issue #249):
        `pr_state` answered None, or raised."""
        return self._answered[PR_FAILED]

    @property
    def asked(self) -> int:
        """Folders asked about this sweep (issue #253)."""
        return self._asked

    def answered(self, answer: str) -> int:
        """Reads this sweep that answered `answer` (`PR_OPEN`, `PR_MERGED`,
        `PR_CLOSED` or `PR_FAILED`)."""
        return self._answered.get(answer, 0)

    def read_summary(self) -> str:
        """The sweep line's PR-state tail (issues #249, #253): `; N folder(s)
        asked about (U unattributed, C over the read cap); R PR read(s): o
        open, m merged, c closed, f failed`. Always present, so a
        sweep that asked about nothing says so too, and a folder kept because
        its PR could not be named or read is counted, never silent."""
        counts = self._answered
        return (
            f"; {self._asked} folder(s) asked about ({self._unattributed} "
            f"unattributed, {self._unread} over the read cap); "
            f"{self._lookups} PR read(s): {counts[PR_OPEN]} open, "
            f"{counts[PR_MERGED]} merged, {counts[PR_CLOSED]} closed, "
            f"{counts[PR_FAILED]} failed"
        )

    def pr_of(self, candidate: Candidate) -> "tuple[str, int] | None":
        """The one PR the ledger attributes `candidate` to, or None."""
        slug = candidate.hub_slug
        prs = self._by_folder.get(_folder_key(candidate.path).casefold())
        if not prs:
            prs = self._by_name.get((slug, candidate.path.name.casefold()))
        if not prs and candidate.number is not None:
            repos = self._repos.get(slug, set())
            prs = {(repo, candidate.number) for repo in repos}
        if not prs and candidate.task_ref:
            ref = _ROUND_SUFFIX_RE.sub("", candidate.task_ref)
            prs = self._by_task.get((slug, ref))
        if not prs or len(prs) != 1:
            return None
        return next(iter(prs))

    def __call__(self, candidate: Candidate) -> bool:
        """Whether `candidate`'s PR is known to be merged or closed."""
        self._asked += 1
        pr = self.pr_of(candidate)
        if pr is None:
            self._unattributed += 1
            return False
        if pr not in self._answers:
            if self._stopped or self._lookups >= self._max:
                self._unread += 1
                return False
            self._lookups += 1
            try:
                answer = _pr_answer(self._pr_state(*pr))
            except Exception as exc:  # noqa: BLE001 -- the sweep must complete
                log.warning(
                    "janitor: could not read %s#%d's state (%s: %s) — no more "
                    "PR states are read this sweep; its folders keep the grace",
                    pr[0], pr[1], type(exc).__name__, exc,
                )
                self._stopped = True
                answer = PR_FAILED
            self._answered[answer] += 1
            self._answers[pr] = answer in (PR_MERGED, PR_CLOSED)
        return self._answers[pr] is True


def _pr_answer(answer: object) -> str:
    """One `pr_state` answer as a `_PR_ANSWERS` member, or PR_FAILED: True
    reads as closed and False as open (the pre-#253 contract)."""
    if answer is True:
        return PR_CLOSED
    if answer is False:
        return PR_OPEN
    if isinstance(answer, str) and answer in _PR_ANSWERS:
        return answer
    return PR_FAILED


@dataclass
class SweepResult:
    """What one sweep did. `removed` and `would_remove` carry (path, bytes);
    `held` and `failed` carry (path, reason)."""

    hubs: int = 0
    removed: "list[tuple[Path, int]]" = field(default_factory=list)
    would_remove: "list[tuple[Path, int]]" = field(default_factory=list)
    held: "list[tuple[Path, str]]" = field(default_factory=list)
    fresh: int = 0
    failed: "list[tuple[Path, str]]" = field(default_factory=list)
    pruned: int = 0
    # Unheld stale candidates the per-sweep bound left for the next interval.
    deferred: int = 0
    # Whether the volume was at or above its warn line when the sweep began,
    # so the pressure grace applied (issue #177), and how many removals (or,
    # in a dry run, would-be removals) only that shorter grace allowed.
    pressure: bool = False
    pressure_removed: int = 0
    # Issue #185: bytes held per "<hub slug>: <reason>", so held growth is
    # visible before it fills the disk, and held folders not sized because
    # the sweep's time budget ran out.
    held_bytes: "dict[str, int]" = field(default_factory=dict)
    held_unsized: int = 0
    # Issue #187: held folders whose size came from the cache, not a walk
    # this sweep, so the summary can say its figure may be up to
    # SIZE_CACHE_SECONDS old.
    held_cached: int = 0
    # Issue #189: unsized held folders whose walk is kept to resume next
    # sweep (a subset of `held_unsized`).
    held_resuming: int = 0
    # Studio issue #4761: per hub slug, how many folders were reclaimed (or,
    # in a dry run, would be) as RECLAIM_FINISHED and as RECLAIM_PAST_GRACE.
    reclaimed: "dict[str, dict[str, int]]" = field(default_factory=dict)
    # Per hub slug, how many folders a live round held this sweep.
    held_by_hub: "dict[str, int]" = field(default_factory=dict)
    # Issue #253: whether the volume was at or above its CRITICAL line when
    # the sweep began, and the bytes the floor alone freed (or, in a dry
    # run, would free); its count is `reclaimed_count(RECLAIM_CRITICAL)`.
    critical: bool = False
    critical_bytes: int = 0

    def _reclaim(self, slug: str, why: str) -> None:
        counts = self.reclaimed.setdefault(slug, {})
        counts[why] = counts.get(why, 0) + 1

    def reclaimed_count(self, why: str) -> int:
        return sum(counts.get(why, 0) for counts in self.reclaimed.values())

    @property
    def freed(self) -> int:
        return sum(size for _, size in self.removed)

    @property
    def held_total(self) -> int:
        return sum(self.held_bytes.values())

    def top_held(self, limit: int = 5) -> "list[tuple[str, int]]":
        """The reasons holding the most bytes, largest first."""
        return sorted(self.held_bytes.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]

    @property
    def left(self) -> int:
        """Candidate folders still on disk after a live sweep: inside the
        grace, held, deferred, or failed."""
        return self.fresh + len(self.held) + self.deferred + len(self.failed)


def held_reasons(pairs: "Iterable[tuple[str, int]]") -> str:
    """`; <hub>: <reason> = <size>, ...` for the log lines, or '' when none."""
    parts = [f"{key} = {human(size)}" for key, size in pairs]
    return ("; " + ", ".join(parts)) if parts else ""


# How many held reasons the sweep summary names before folding the rest.
HELD_REASONS_LOGGED = 10


def held_summary(result: SweepResult) -> str:
    """The sweep summary's held-bytes tail (issue #185): every hub/reason
    holding bytes, largest first, at most HELD_REASONS_LOGGED of them, and
    how many held folders were sized from the cache or went unsized."""
    tail = held_reasons(result.top_held(HELD_REASONS_LOGGED))
    rest = len(result.held_bytes) - HELD_REASONS_LOGGED
    if rest > 0:
        tail += f", +{rest} more reason(s)"
    if result.held_cached:
        tail += (
            f"; {result.held_cached} held size(s) cached, up to "
            f"{SIZE_CACHE_SECONDS // 60} min old"
        )
    if result.held_unsized:
        tail += f"; {result.held_unsized} held folder(s) not sized this sweep"
        if result.held_resuming:
            tail += f" ({result.held_resuming} walk(s) resume next sweep)"
    return tail


def hub_summary(result: SweepResult) -> str:
    """The sweep line's per-hub tail (studio issue #4761): `; per hub: <hub>
    N finished review, M past grace, K held` for every hub that reclaimed or
    held anything, in name order, or '' when none did -- so which rule freed
    (or kept) what is one log read."""
    slugs = sorted(set(result.reclaimed) | set(result.held_by_hub))
    parts = []
    for slug in slugs:
        counts = result.reclaimed.get(slug, {})
        floor = counts.get(RECLAIM_CRITICAL, 0)
        parts.append(
            f"{slug} {counts.get(RECLAIM_FINISHED, 0)} {RECLAIM_FINISHED}, "
            f"{counts.get(RECLAIM_PAST_GRACE, 0)} {RECLAIM_PAST_GRACE}, "
            + (f"{floor} {RECLAIM_CRITICAL}, " if floor else "")
            + f"{result.held_by_hub.get(slug, 0)} held"
        )
    return ("; per hub: " + "; ".join(parts)) if parts else ""


def layout_supported(
    hub_for: "Callable[[str, str], Path]", workspace_root: "Path | str"
) -> bool:
    """Whether `hub_for` (`Config.hub_for`) places every hub at
    `<root>/<repo>` with the session cwd at `<hub>/main` -- the one layout
    `discover_hubs` and `scan_hub` read, and the one in which a hub's
    directory name is the repo slug the `Guard` keys on.

    Probed with two distinct owners and one repo name: both must resolve to
    `workspace_root / repo / "main"`. A template that cannot be formatted is
    unsupported. Pure: nothing is read off the disk."""
    expected = Path(os.fspath(workspace_root)).expanduser() / _PROBE_REPO / "main"
    try:
        return all(
            Path(hub_for(owner, _PROBE_REPO)) == expected for owner in _PROBE_OWNERS
        )
    except (KeyError, IndexError, ValueError, AttributeError, TypeError):
        return False


def discover_hubs(workspace_root: "Path | str") -> "list[Path]":
    """Every worktree hub directly under the workspace root: a non-symlink
    directory holding a `.source` directory. Read off the disk rather than the
    allowlist, so a hub whose repo left the allowlist (or a static `repos: []`
    deployment, which names none) is still swept."""
    root = Path(workspace_root)
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        log.warning("janitor: cannot list workspace %s (%s) — no sweep", root, exc)
        return []
    hubs = []
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            source = child / SOURCE_DIR
            if source.is_dir() and not source.is_symlink():
                hubs.append(child)
        except OSError:
            continue
    return hubs


def _dirs(parent: Path, prefix: str) -> "list[Path]":
    """Non-symlink directories directly under `parent` whose name starts
    with `prefix`, sorted; empty when `parent` cannot be listed."""
    try:
        entries = sorted(parent.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    found = []
    for entry in entries:
        if not entry.name.startswith(prefix) or entry.name == prefix:
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
        except OSError:
            continue
        found.append(entry)
    return found


def scan_hub(hub: Path) -> "list[Candidate]":
    """The janitor's candidates in one hub: `main/.review-scratch-*`,
    `REVIEW-*` and `main/REVIEW-*` (issue #177), direct children only, never
    a walk."""
    found = []
    for path in _dirs(hub / "main", SCRATCH_PREFIX):
        match = _SCRATCH_PR_RE.match(path.name[len(SCRATCH_PREFIX):])
        found.append(Candidate(
            path=path, hub=hub, kind=KIND_SCRATCH,
            number=int(match["number"]) if match else None,
        ))
    for path in _dirs(hub, REVIEW_CHECKOUT_PREFIX) + _dirs(
        hub / "main", REVIEW_CHECKOUT_PREFIX
    ):
        rest = path.name[len(REVIEW_CHECKOUT_PREFIX):]
        match = _CHECKOUT_PR_RE.fullmatch(rest)
        found.append(Candidate(
            path=path, hub=hub, kind=KIND_REVIEW,
            number=int(match["number"]) if match else None,
            task_ref=None if match else rest,
        ))
    return found


def newest_mtime(path: Path) -> "float | None":
    """The newest mtime of `path` and its direct children (lstat, so a
    symlink's target is never read), or None when `path` cannot be read.
    One level, not a walk: a round writing into its folder touches the
    folder or a direct child, and a `node_modules` walk every sweep is the
    cost this avoids."""
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return None
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    continue
    except OSError:
        pass
    return newest


def dir_bytes(path: "Path | str") -> int:
    """Bytes allocated under `path` (st_blocks, the figure `du` reports and a
    removal frees), following no symlinks. Iterative, and every per-entry
    error is skipped -- devloop's `dir_size` walk, counting blocks."""
    return _walk_bytes(path, None) or 0


def held_bytes_of(
    path: "Path | str",
    stop: "Callable[[], bool]",
    progress: "HeldWalk | None" = None,
) -> "int | None":
    """`dir_bytes` for a held folder (issue #187): `stop` is asked before
    each directory is read, and the walk gives up -- None, never a partial
    figure -- the moment it answers True, so one large tree cannot run the
    sweep past its time budget. With `progress` (issue #189) the walk starts
    from its `total` and `stack` rather than from `path`, and an abandoned
    walk leaves its place there, so a later call carries on from it."""
    return _walk_bytes(path, stop, progress)


def _walk_bytes(
    path: "Path | str",
    stop: "Callable[[], bool] | None",
    progress: "HeldWalk | None" = None,
) -> "int | None":
    total = progress.total if progress is not None else 0
    stack = progress.stack if progress is not None else [os.fspath(path)]
    while stack:
        if stop is not None and stop():
            if progress is not None:
                progress.total = total  # `stack` is progress.stack, in place
            return None
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        st = entry.stat(follow_symlinks=False)
                        blocks = getattr(st, "st_blocks", None)
                        total += blocks * 512 if blocks is not None else st.st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def human(size: "int | float") -> str:
    """Bytes as a short binary-unit string (`1.4 GiB`), as `du -h` prints."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(value) < 1024.0:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"


def disk_free_bytes(path: "Path | str") -> "int | None":
    """Bytes free on the volume holding `path` (one statvfs), or None when
    it cannot be read (issue #232: the vitals' low-volume signal)."""
    try:
        return int(shutil.disk_usage(os.fspath(path)).free)
    except OSError:
        return None


def disk_used_pct(path: "Path | str") -> "float | None":
    """Used percent of the volume holding `path` (one statvfs, rounded to a
    tenth), or None when it cannot be read."""
    try:
        usage = shutil.disk_usage(os.fspath(path))
    except OSError:
        return None
    if not usage.total:
        return None
    return round(100.0 * usage.used / usage.total, 1)


def _contained(candidate: Candidate) -> bool:
    """The containment rule, re-asserted at the removal site: the folder is
    a direct child of `<hub>/main` (scratch) or of its hub or `<hub>/main`
    (review checkout), all resolved, and not a symlink."""
    main = candidate.hub / "main"
    parents = (main,) if candidate.kind == KIND_SCRATCH else (candidate.hub, main)
    try:
        if candidate.path.is_symlink():
            return False
        parent = candidate.path.resolve().parent
        return any(parent == allowed.resolve() for allowed in parents)
    except OSError:
        return False


def _is_linked_worktree(path: Path) -> bool:
    """Whether `path` is a linked git worktree: its `.git` is a FILE (the
    `gitdir:` pointer `git worktree add` writes), not a directory."""
    try:
        git = path / ".git"
        return git.is_file() and not git.is_symlink()
    except OSError:
        return False


def _remove(candidate: Candidate, runner: Runner) -> None:
    """Remove one contained candidate. A review checkout that is a linked
    worktree goes through `git worktree remove --force` in its hub's
    `.source` (issue #177), so the record and the folder go together; when
    git refuses (a worktree of another repository, a locked one) or the
    folder is anything else, `shutil.rmtree` removes it and the hub's prune
    drops whatever record is left. Raises OSError when the folder stays."""
    if candidate.kind == KIND_REVIEW and _is_linked_worktree(candidate.path):
        try:
            runner(
                ["git", "-C", str(candidate.hub / SOURCE_DIR), "worktree",
                 "remove", "--force", str(candidate.path)],
                timeout=120,
            )
        except (CommandError, OSError) as exc:
            log.debug(
                "janitor: git worktree remove refused %s (%s) — removing the "
                "folder instead", candidate.path, exc,
            )
        if not os.path.lexists(candidate.path):
            return
    shutil.rmtree(candidate.path)


def prune_worktrees(hub: Path, runner: Runner = run) -> None:
    """`git worktree prune` in the hub's `.source`, as this process's user
    (the seat's own): drops the records of worktrees whose folders are gone
    -- the scratch `wt/`s and REVIEW- checkouts this sweep removed, and any
    an operator removed by hand."""
    runner(["git", "-C", str(hub / SOURCE_DIR), "worktree", "prune"], timeout=120)


def sweep(
    hubs: "Iterable[Path]",
    guard: Guard,
    *,
    grace_seconds: float,
    now: float,
    dry_run: bool = False,
    runner: Runner = run,
    max_removals: int = MAX_REMOVALS,
    max_seconds: float = MAX_SWEEP_SECONDS,
    clock: "Callable[[], float]" = time.monotonic,
    pressure_grace_seconds: "float | None" = None,
    under_pressure: "Callable[[], bool] | None" = None,
    sizes: "SizeCache | None" = None,
    finished: "Callable[[Candidate], bool] | None" = None,
    under_critical: "Callable[[], bool] | None" = None,
) -> SweepResult:
    """Remove every candidate under `hubs` older than `grace_seconds` that
    `guard` does not hold, oldest first, then prune each hub's worktree
    records.

    Under pressure (issue #177): when `under_pressure` is given and answers
    True at the start of the sweep, a candidate younger than `grace_seconds`
    but older than `pressure_grace_seconds` is removable too -- but only
    while `under_pressure()`, asked again before each such removal, still
    answers True. Candidates are taken oldest first across every hub, so the
    oldest go first and the sweep stops shrinking the grace the moment the
    volume is back under its line. A held folder is never removed.

    Bounded (issue #175): before each removal, a sweep that has already
    removed `max_removals` folders, or has run `max_seconds` by `clock`,
    stops removing. Every unheld stale candidate past that point is counted
    in `deferred` and left for the next interval; every hub is still scanned
    and pruned.

    Dry-run removes nothing and prunes nothing: it logs each folder it WOULD
    remove (with its size) and reports them in `would_remove`, under the
    same bound -- so it reports what one live sweep would do (a dry run frees
    nothing, so under pressure it reports every pressure-eligible folder).

    Every held folder is sized into `held_bytes` per hub and reason, AFTER
    the removal loop and on whatever is left of the time budget (issue
    #187): removal never pays for observability. A walk that reaches the
    budget mid-tree is abandoned, and every folder left unsized is counted in
    `held_unsized`. `sizes` (a `SizeCache`), when given, caches those walks
    across sweeps and is re-keyed to this sweep's held folders; an entry is
    reused while the folder's mtime is unchanged AND it is younger than
    SIZE_CACHE_SECONDS by `now`, and each reuse is counted in `held_cached`.
    An abandoned walk is kept there too (issue #189): the next sweep sizes
    every other held folder first and then resumes it where it stopped, so
    one large tree neither starves the folders behind it nor restarts from
    scratch every sweep.

    A finished review needs no grace (studio issue #4761): when `finished`
    (a `FinishedReviews`) is given, a folder that would otherwise be kept
    ONLY by a grace -- the normal one, or the pressure one once the volume
    is back under its line -- and that `guard` does not hold is asked about,
    and removed when its PR is merged or closed. It goes under the same
    per-sweep bound. Every removal is counted per hub in `reclaimed` as
    RECLAIM_FINISHED or RECLAIM_PAST_GRACE, and every held folder in
    `held_by_hub` -- inside the grace or past it (issue #249: a held folder
    inside the grace used to be counted in `fresh`, which hid a hold that
    outlived its round).

    The critical floor (issue #253): when `under_critical` is given and
    answers True at the start of the sweep, a folder `guard` does not hold
    that every other rule would keep -- inside the grace (the pressure one
    included) and not a finished review -- is removable too, while
    `under_critical()`, asked again before each such removal, still answers
    True (a dry run, which frees nothing, reports every one). Oldest first,
    like every removal here, under the same per-sweep bound, counted as
    RECLAIM_CRITICAL and its bytes in `critical_bytes`. A held folder is
    never removed."""
    result = SweepResult()
    started = clock()
    bounded = False
    hub_list = list(hubs)
    shrunk = grace_seconds
    if pressure_grace_seconds is not None and under_pressure is not None:
        result.pressure = under_pressure()
        if result.pressure:
            shrunk = min(grace_seconds, pressure_grace_seconds)
    if under_critical is not None:
        result.critical = under_critical()

    def floor() -> bool:
        """Whether the critical floor removes a folder every grace keeps."""
        return result.critical and (dry_run or bool(under_critical and under_critical()))

    held_queue: "list[tuple[float, Candidate, str]]" = []
    aged: "list[tuple[float, Candidate]]" = []
    for hub in hub_list:
        result.hubs += 1
        for candidate in scan_hub(hub):
            mtime = newest_mtime(candidate.path)
            if mtime is None:
                continue  # vanished mid-sweep
            aged.append((mtime, candidate))
    aged.sort(key=lambda pair: (pair[0], str(pair[1].path)))
    for mtime, candidate in aged:
        age = now - mtime
        slug = candidate.hub_slug
        # The guard decides first, inside the grace or past it (issue #249):
        # a held folder is reported as held, never folded into `fresh`.
        why = guard.holds(candidate)
        if why is not None:
            log.debug("janitor: keeping %s — %s", candidate.path, why)
            result.held.append((candidate.path, why))
            result.held_by_hub[slug] = result.held_by_hub.get(slug, 0) + 1
            held_queue.append((mtime, candidate, f"{slug}: {why}"))
            continue
        if age < shrunk:
            if finished is not None and finished(candidate):
                early, reason = False, RECLAIM_FINISHED
            elif floor():
                early, reason = False, RECLAIM_CRITICAL
            else:
                result.fresh += 1
                continue
        else:
            early = age < grace_seconds
            reason = RECLAIM_PAST_GRACE
            if early and not dry_run and not (under_pressure and under_pressure()):
                # Back under the line: the normal grace holds again -- unless
                # the review is finished, which needs none, or the volume is
                # still at or above its critical line.
                if finished is not None and finished(candidate):
                    early, reason = False, RECLAIM_FINISHED
                elif floor():
                    early, reason = False, RECLAIM_CRITICAL
                else:
                    result.fresh += 1
                    continue
        if not bounded:
            taken = len(result.would_remove if dry_run else result.removed)
            bounded = taken >= max_removals or clock() - started >= max_seconds
        if bounded:
            result.deferred += 1
            continue
        if not _contained(candidate):
            result.failed.append((candidate.path, "not contained in its hub"))
            continue
        size = dir_bytes(candidate.path)
        if dry_run:
            log.info(
                "[dry-run] janitor would remove %s (%s, %.1f h old%s)",
                candidate.path, human(size), age / 3600,
                ", under pressure" if early
                else ", review finished" if reason == RECLAIM_FINISHED
                else ", critical floor" if reason == RECLAIM_CRITICAL else "",
            )
            result.would_remove.append((candidate.path, size))
            result._reclaim(slug, reason)
            if reason == RECLAIM_CRITICAL:
                result.critical_bytes += size
            if early:
                result.pressure_removed += 1
            continue
        try:
            _remove(candidate, runner)
        except OSError as exc:
            log.warning("janitor: could not remove %s (%s)", candidate.path, exc)
            result.failed.append((candidate.path, str(exc)))
            continue
        log.debug("janitor: removed %s (%s, %s)", candidate.path, human(size), reason)
        result.removed.append((candidate.path, size))
        result._reclaim(slug, reason)
        if reason == RECLAIM_CRITICAL:
            result.critical_bytes += size
        if early:
            result.pressure_removed += 1
    _size_held(held_queue, result, sizes, now=now,
               out_of_time=lambda: clock() - started >= max_seconds)
    if dry_run:
        return result
    for hub in hub_list:
        try:
            prune_worktrees(hub, runner)
            result.pruned += 1
        except (CommandError, OSError) as exc:
            log.warning("janitor: git worktree prune failed in %s (%s)", hub, exc)
    return result


def _size_held(
    queue: "list[tuple[float, Candidate, str]]",
    result: SweepResult,
    sizes: "SizeCache | None",
    *,
    now: float,
    out_of_time: "Callable[[], bool]",
) -> None:
    """Size the sweep's held folders into `result.held_bytes`, after the
    removals (issue #187). A fresh cache entry costs nothing and is always
    used; anything else is walked only while `out_of_time()` answers False,
    and a walk is abandoned the moment it does.

    An abandoned walk is kept in `sizes` as a `HeldWalk` (issue #189). Next
    sweep its folder goes to the back of the queue, behind every folder
    whose walk was not cut short, and its walk resumes from where it stopped
    -- from scratch if the folder's mtime moved. So a tree too big for one
    sweep's leftover budget no longer leaves the folders behind it unsized
    on every sweep, and still gets its figure after a few. A finished
    resumed walk is cached as of the sweep it began in, so the hourly
    re-walk counts from the oldest directory it read.

    Kept walks go least-recently-advanced first, not oldest first (issue
    #191). Otherwise a walk that needs more than SIZE_CACHE_SECONDS of
    sweeps -- whose figure has expired by the sweep after it lands, so it
    starts over -- takes every sweep's leftover budget, and a younger kept
    walk never reads a directory.

    A finished walk that was cut short keeps that place once its figure
    expires (issue #197): it sorts with the kept walks, as last advanced in
    the sweep it finished in, not ahead of the folders never cut short. Else
    every kept walk's finish, an hour on, would buy one sweep in which its
    restart takes the leftover budget from the younger folders in front.

    `sizes` is then re-keyed to this sweep's held folders: entries for gone
    folders drop out, and so do unsized folders whose walk never began."""
    previous = sizes or {}

    def turn(item: "tuple[float, Candidate, str]") -> "tuple[bool, float]":
        kept = previous.get(item[1].path)
        if isinstance(kept, HeldWalk):
            return True, kept.advanced
        if kept is not None and kept[2] < kept[3]:
            return True, kept[3]  # cut short, then finished (issue #197)
        return False, 0.0

    seen: SizeCache = {}
    # Stable: oldest first among the folders not cut short and among kept
    # walks that last advanced in the same sweep, as the sweep queued them.
    for mtime, candidate, key in sorted(queue, key=turn):
        cached = previous.get(candidate.path)
        if (isinstance(cached, tuple) and cached[0] == mtime
                and now - cached[2] < SIZE_CACHE_SECONDS):
            size = cached[1]
            seen[candidate.path] = cached
            result.held_cached += 1
            result.held_bytes[key] = result.held_bytes.get(key, 0) + size
            continue
        long_walk, advanced = turn((mtime, candidate, key))
        resumable = long_walk
        if isinstance(cached, HeldWalk) and cached.mtime == mtime:
            progress = cached
        else:
            progress = HeldWalk(mtime, now, 0, [os.fspath(candidate.path)], advanced)
        walked = None
        if not out_of_time():
            progress.advanced = now
            walked = held_bytes_of(candidate.path, out_of_time, progress)
            resumable = resumable or walked is None
        if walked is None:
            result.held_unsized += 1
            if resumable:
                seen[candidate.path] = progress
                result.held_resuming += 1
            continue
        seen[candidate.path] = (mtime, walked, progress.started, now)
        result.held_bytes[key] = result.held_bytes.get(key, 0) + walked
    if sizes is not None:
        sizes.clear()
        sizes.update(seen)
