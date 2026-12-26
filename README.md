# Alissa — GitHub Review Daemon

A GitHub watcher that drives the [`alissa-code-review`](https://skills.alissa.app/)
adversarial review loop (CR1-CR9) to convergence.

The skill lists trigger automation as a planned tier ("a CI job on
`pull_request.ready_for_review` ... is not part of this skill's contract"). This
is that tier, as a polling daemon instead of a webhook.

Shipped as the module `alissa.tools.github.revloop`, in the distribution
`alissa-tools-github-revloop/`. `alissa.tools.github` is a PEP 420 namespace
other repos can extend — see that package's README.

## What it does

One poll pass:

1. Ask GitHub for PRs with a review pending from you.
2. For each, work out which round is owed.
3. Enqueue a **fresh** reviewer session for that round via `alissa tmux queue add`.
4. Stop at `approve`, or escalate at the round cap.

```
gh api search/issues            →  PRs awaiting my review (draft:false → CR1)
  ↓
alissa task list                →  find the review task (CR2 dedupe) — cached,
                                   memoized and negative-cached, so this is the
                                   rare path (Bounding the task-list read)
  ↓
alissa task get  (its verdicts) →  how many rounds are done? → round k
  ↓
alissa tmux queue add           →  fresh reviewer, round k (CR3)
```

## The key design decision: GitHub triggers, the task counts

GitHub **clears** a pending review request the moment you submit a review, and
**re-adds** it when the implementer re-requests after fixes. So
`review-requested:@me` is already an edge-trigger for CR9 rounds — no webhook and
no diffing needed. That is what fires a round.

The round *number* is derived from the **review task's verdict envelopes** — one
append-only envelope per round (CR7), the authoritative round record:
`round = (verdict envelopes on the review task) + 1`. Before the review task
exists (round 1) it falls back to the GitHub substantive-review count.

> Earlier this counted GitHub reviews directly (`round = substantive reviews + 1`).
> That is a fragile proxy: a round whose review has an empty top-level body
> undercounts (the round number *repeats* → the session name collides → the worker
> wedges), and two reviews in one cycle overcount. The verdict envelope is exactly
> one-per-round, so counting it can't drift.

The local SQLite ledger holds only what neither can: which round is currently *in
flight* (so a 60s poll doesn't spawn the same reviewer twice), which cap-outs were
escalated, and which finished sessions were reaped.

CR3's "fresh instance per round" falls out for free — each trigger spawns a new
`ali-*` session, named `review-<repo>-pr<n>-r<k>-<nonce>`. The `<nonce>` makes the
name unique per spawn, so even a miscounted round can never collide with a
still-live session.

## Setup

```sh
python -m venv venv && source venv/bin/activate
pip install -r requirements-develop.txt
pip install -e ./alissa-tools-github-revloop

cd <your-workspace>
alissa-revloop --once --dry-run -v      # runs on defaults; no config needed
```

`alissa worker` must be running or queued sessions never spawn — the daemon warns
at startup if it isn't.

```sh
alissa-revloop         # foreground; tip: run it in its own tmux session
```

### In a container

To run the whole loop unattended in Docker — the poller, an `alissa worker`, and
the `claude` reviewer it spawns, bundled in one image — see
[`docker/claude/`](./docker/claude/README.md).

That image also serves a second, separate role: `CONTAINER_ROLE=executor` runs
`alissa bridge start` (an Alissa Studio queue executor) instead of the review
loop, deployed as its own service so hours-long queue jobs never share a restart
domain with the daemon. See
[Bridge executor role](./docker/claude/README.md#bridge-executor-role-a-second-service-from-this-same-image).

One image rule worth knowing before reading a session transcript: the image runs
claude with `CLAUDE_CONFIG_DIR` pointed at the persistent volume (so the
`claude /login` survives redeploys), and with that variable set Claude Code reads
personal skills from `$CLAUDE_CONFIG_DIR/skills/` *instead of* `~/.claude/skills/`
— where the alissa CLI installs them by default. The entrypoint therefore pins
the CLI's `skillsDir` to `$CLAUDE_CONFIG_DIR/skills` at boot (merged into the
CLI config, the directory created, a stop-gap symlink converted into a real
directory, stale `installed` records dropped so the CLI reinstalls there), so
`Skill(alissa-code-review)` resolves on the first call instead of
failing with `Unknown skill`. Details and the test suite that pins it:
[the image README](./docker/claude/README.md#claude-auth-log-in-once-persisted-on-the-volume-recommended).

### Settings

Three layers, each winning over the one before: **defaults → config file → CLI**.

`workspace_root` is **not** a config key — it is a property of the running
process, given by `--workspace-root` and defaulting to the current directory.
That is what lets one config file drive several daemons over different
workspaces on the same machine:

```sh
alissa-revloop --workspace-root ~/ws/alpha --repo org/alpha-api &
alissa-revloop --workspace-root ~/ws/beta  --repo org/beta-web &
```

Every key below also exists as a CLI flag (`--poll-interval`, `--repo`, …), and
the flag wins. `--repo` is repeatable and *replaces* the config list rather than
extending it. `--dry-run` / `--no-dry-run` override the config in both directions.
Twelve keys have a third layer above both, the environment: `task_list_bow_id`
(`ALISSA_REVIEW_TASK_BOW`; see *Naming the review BOW* for why),
`loop_events_enabled` (`ALISSA_REV_LOOP_EVENTS_ENABLED`; see *Loop telemetry*),
`fleet_vitals_enabled` (`ALISSA_REV_FLEET_VITALS_ENABLED`; see *Fleet vitals*),
and the three `repos_source: bows` keys — `repos_source`
(`ALISSA_REVIEW_REPOS_SOURCE`), `bows_refresh_polls`
(`ALISSA_REVIEW_BOWS_REFRESH_POLLS`) and `bow_owners`
(`ALISSA_REVIEW_BOW_OWNERS`; see *Deriving the allowlist from feed Bodies of
Work*), and the two plan-directive allowlists — `plan_repos`
(`ALISSA_REVIEW_PLAN_REPOS`) and `plan_authors` (`ALISSA_REVIEW_PLAN_AUTHORS`;
see *Plan PRs*), the discovery flag `discovery_review`
(`ALISSA_REVIEW_DISCOVERY_REVIEW`; see *Discovery PRs*), the integration-check flag `integration_check_review`
(`ALISSA_REVIEW_INTEGRATION_CHECK_REVIEW`; see *Integration-check PRs*), and the five workspace-janitor keys — `janitor_enabled`
(`ALISSA_REVIEW_JANITOR_ENABLED`), `janitor_grace_minutes`
(`ALISSA_REVIEW_JANITOR_GRACE_MINUTES`), `janitor_interval_minutes`
(`ALISSA_REVIEW_JANITOR_INTERVAL_MINUTES`), `janitor_warn_pct`
(`ALISSA_REVIEW_JANITOR_WARN_PCT`) and `janitor_pressure_grace_minutes`
(`ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES`; see *The workspace janitor*). The
environment wins over the file **and** the flags for all twelve, but a
**blank** value falls through — an unset platform variable reference renders as
`""`, and that must not fail boot on a mode of `''`. The three boolean rails
share one reader: `1`/`true`/`yes`/`on` and `0`/`false`/`no`/`off`, anything
else refused by name.

| key / flag | default | meaning |
| --- | --- | --- |
| `--workspace-root` | cwd | root of the worktree-hub workspace (**CLI only**) |
| `hub_template` | `{root}/{repo}/main` | reviewer cwd — the pristine `main/` mirror (CR6: reviewers never write) |
| `poll_interval` | `60` | seconds; must be ≥10 |
| `round_cap` | `10` | CR9 cap; never queues round cap+1 |
| `stability_rounds` | `3` | **product-stability guard** (CR9 converged-by-stability): once the shipped-product diff between the head judged this many `request_changes` rounds ago and the current head is *empty*, the next round is queued carrying a **PRODUCT-STABILITY NOTICE**; if that grace round comes back `request_changes` with the product still unmoved, no further round is queued, the operator is paged once per head, and the same `alissa-review: re-enter +N` ack lifts it. A push that moves a shipped file clears the hold by itself. `0` disables the guard entirely — no comparison call, no notice, no hold |
| `stability_nonshipped_globs` | `tests/**`, `test/**`, `**/*.test.*`, `**/*.spec.*`, `**/*.md`, `docs/**`, `**/__snapshots__/**`, `**/_generated/**` | what the guard above does **not** count as product movement. `**` crosses directory separators (so `**/*.test.*` matches `src/a/b/x.test.ts`, and `**/*.md` matches a top-level `README.md`); every other segment is an ordinary `fnmatch` pattern that cannot. Anything unmatched is **shipped** — a shipped file that changed *at all* is movement, comment-only hunks included |
| `repos` | `[]` | allowlist of `owner/repo`; under `static`, empty = **all**. Under `bows` this is the static *seed* the derived set is unioned with, and empty derived∪static = **nothing** — see *Deriving the allowlist from feed Bodies of Work* |
| `repos_source` | `static` | where the allowlist comes from: `static` (the `repos` key alone — today's behaviour, bit for bit; no Alissa HTTP call exists to fail) or `bows` (that list **unioned** with the repos named by the operator's active `autodev: <owner>/<repo>` Bodies of Work). Anything else is refused by name at load. `ALISSA_REVIEW_REPOS_SOURCE` wins over `--repos-source`, which wins over this key — but a **blank** env var falls through |
| `bows_refresh_polls` | `5` | `bows` only: re-derive every N poll passes; must be ≥1 (`1` = every pass). The **enrollment-latency** knob: at the default pair (60 s poll, 5) a new feed enrolls its repo within ~5 minutes, for one API call per five passes; `--bows-refresh-polls` / `ALISSA_REVIEW_BOWS_REFRESH_POLLS` |
| `bow_owners` | `[]` | `bows` only, and an **optional override**: the actor id(s) whose Bodies of Work may enroll a repo. Empty resolves at boot to the token's **own** actor (`GET /v1/ping` → `actorId`), and a failed whoami is **fatal** — never a fallback to trusting everything, nor to trusting nothing. Ids only — a username or display name is refused at load naming the entry; entries may be `\|`- or `,`-separated, and are compared and de-duplicated **exactly** (no casefolding, which could only widen a trust gate); `--bow-owner` (repeatable; replaces the list) / `ALISSA_REVIEW_BOW_OWNERS` |
| `authors` | `[]` | allowlist of GitHub logins whose PRs are reviewed; empty = all. A **scope filter, not the security boundary** — see *Who the loop serves* |
| `plan_repos` | `["<owner>/alissa-dark-factory-plans"]` | the **plans repositories** — signal one of the four that make a PR a *plan PR* (see *Plan PRs*). `owner/repo`, or `<owner>/repo` for that repository name under **any** owner (the default names the repository by name only; a deployment names its own). Matched case-insensitively; a malformed entry is refused at load. No CLI flag; `ALISSA_REVIEW_PLAN_REPOS` (`\|`/`,`-separated) wins over the file, blank falls through |
| `plan_authors` | `[]` | the **plan generator's login(s)** — signal two of four. **Fail-closed, unlike `authors`: empty means NO PR is a plan PR**, so every PR is reviewed under the code directive until the generator's login is named. GitHub logins (`<app>[bot]` accepted), case-insensitive; a malformed entry is refused at load. No CLI flag; `ALISSA_REVIEW_PLAN_AUTHORS` (`\|`/`,`-separated) wins over the file, blank falls through |
| `discovery_review` | `false` | review **discovery PRs** after all (see *Discovery PRs*). Off: a PR in a `plan_repos` repository whose body carries `<!-- alissa-discovery v1 -->` on a line of its own and whose every changed path is under `knowledge-base/` gets no review round when its `plan-lint` run reads `Discovery-Review: none`, and exactly one light round otherwise. On: every discovery PR is reviewed under the code directive like any other. A non-boolean is refused at load. No CLI flag; `ALISSA_REVIEW_DISCOVERY_REVIEW` (`1/0`, `true/false`, `yes/no`, `on/off`) wins over the file, blank falls through |
| `integration_check_review` | `false` | review **integration-check PRs** after all (see *Integration-check PRs*). Off: a PR in a `plan_repos` repository whose body carries `<!-- alissa-integration-check v1 -->` on a line of its own and whose every changed path is under `integration-check/` gets no review round. On: every integration-check PR is reviewed under the code directive like any other. A non-boolean is refused at load. No CLI flag; `ALISSA_REVIEW_INTEGRATION_CHECK_REVIEW` (`1/0`, `true/false`, `yes/no`, `on/off`) wins over the file, blank falls through |
| `operators` | `[]` | GitHub logins whose re-entry ack may re-open a capped PR; empty = none |
| `agent_profile` | `claude` | agent the worker launches for reviewer sessions |
| `reviewer_login` | `null` | the identity every verdict is posted under; resolved from `gh api user` when null |
| `reviewer_token_env` | `null` | **name** of the env var holding the reviewer's GitHub token (never the token). Set it and every `gh` call runs under that credential explicitly; leave it null and the daemon inherits — and warns |
| `state_path` | `<workspace-root>/.revloop/state.db` | spawn ledger; per-workspace by default so parallel daemons never share one |
| `on_missing_review_task` | `spawn_anyway` | `spawn_anyway` \| `warn_and_spawn` \| `skip` |
| `on_missing_hub` | `skip` | `skip` \| `add` — see *Provisioning new repos* |
| `reap_grace_seconds` | `1800` | how long a reviewer session must be idle **and** quiet before the sweep reaps it (and before a stale round reads it as dead); must be **well under** the 90-minute stale-round window, which the loader enforces |
| `reap_session_cap` | `6` | more live reviewer sessions than this after a sweep and the daemon logs page-worthy; an alarm threshold, not a capacity limit |
| `max_concurrent_sessions` | `4` | **spawn gate**: at this many live reviewer sessions of this daemon's own grammar, an owed round *waits* instead of spawning and is retried next poll. Deferral burns no round number and no attempt, trips no stale-round respawn, and pages nobody. Must be **≤ `reap_session_cap`**, which the loader enforces — the cap is the alarm, this is the limit |
| `checks_wait_seconds` | `1800` | how long a round holds its **approve** while the judged head's CI rollup is still running (or unreadable) before recording the verdict as a `COMMENT` instead. Applies **per condition waited on**: an unreadable hold that becomes a genuine *pending* one restarts the clock once, so the worst-case hold is **twice** this. A **red** rollup never waits and never approves — see *Never approve a red head* |
| `checks_spawn_wait_seconds` | `900` | **pre-spawn CI gate**: how long an owed round waits for the head's checks to *conclude* before its reviewer is queued at all. The key above gates the verdict the *daemon* posts; this is the only structural gate on the verdict a reviewer *session* posts. Past the bound the round is queued anyway, told it may not approve. `0` disables the *hold* and relies on the directive alone. **It also bounds the reviewer session's own in-round wait**: the same number is written into every directive as how long a session may wait for a running check before submitting, floored at 5 minutes so a `0` here cannot read as "do not wait at all" — see *Never approve a red head* |
| `verdict_cooldown_s` | `120` | **post-verdict cooldown**: after a verdict lands on a head, no round is queued on that *same* head for this long, whatever the PR's `requested_reviewers` snapshot says. Past it, a same-head round still needs a `review_requested` timeline event **newer than the verdict**. `0` disables the cooldown and leaves the timeline check to decide alone — see *Round admission: one round per re-request* |
| `evaluate_failure_escalate_after` | `5` | **repeating-failure page**: how many consecutive polls a PR's evaluation may fail with the *same* error before the daemon posts ONE comment on the PR naming the error and the round that cannot start (once per PR, round and error; a different error or a success resets the count). Must be `>= 1` |
| `review_task_miss_ttl_polls` | `10` | how many polls a PR with **no** review task is taken on trust before the task corpus is searched for one again. Trades **latency** for reads: a review task created mid-window is picked up at the re-arm rather than the next poll. Floor `1` — there is no value that turns it off — see *Bounding the task-list read* |
| `task_list_self_scope` | `false` | narrow `alissa task list` to this actor's own rows (`--self`). **Off by default on evidence**: a small minority of review tasks on the live fleet are owned by another actor, and a review task the list cannot see is a round the daemon cannot count — see *Bounding the task-list read* |
| `task_list_bow_id` | `null` | scope `alissa task list` to one body of work (`--bow`), so candidates come from that BOW's junction rows instead of the operator's whole involvement index. The **only key the environment can set** (`ALISSA_REVIEW_TASK_BOW`, which wins over both the file and `--task-list-bow`). Off by default: a review task **outside** the configured BOW is invisible to the daemon, which on the default `on_missing_review_task` means a round spawned *untethered from its task* — see *Bounding the task-list read* for the id's contract, the two ways to get it wrong, and what `--bow` does to the other narrowing flags |
| `loop_events_enabled` | `false` | push loop telemetry (rounds spawned, verdicts posted, cap-outs, stability holds, stalls, checks holds, grants, reaps) to Studio's `POST /v1/loop-events` **once per poll pass** — one idempotent, ledger-derived batch, best-effort and never fatal. Settable by the environment (`ALISSA_REV_LOOP_EVENTS_ENABLED`, which wins over the file and `--loop-events`/`--no-loop-events`) — see *Loop telemetry (Studio ingest)* |
| `fleet_vitals_enabled` | `false` | push **one fleet-vitals snapshot** of this daemon's live state — heartbeat, poll durations, the reviewer-session roster with each session's PR and round, the reviewer identity's cached GitHub rate, the container's memory split, the spawn-gate queue depth and the live operator inbox — to Studio's `POST /v1/loop/fleet-vitals` at the end of **every completed poll pass**, after the loop-events push. Studio keeps only the latest snapshot per seat, so a Factory with no console URL for this seat renders its revloop card from it. Best-effort and never fatal; nothing is sent in `--dry-run`. Settable by the environment (`ALISSA_REV_FLEET_VITALS_ENABLED`, which wins over the file and `--fleet-vitals`/`--no-fleet-vitals`) — see *Fleet vitals (Studio ingest)* |
| `prompt_responder` | `on` | the **prompt responder** (issue #138): `on` answers a reviewer session parked on a Claude Code dialog within one poll under the policy table (see *The prompt responder*); `observe` classifies and narrates but sends no key, kills nothing and pages nobody; `off` never reads a pane. A typo is refused at load by name. Container: `ALISSA_PROMPT_RESPONDER` |
| `prompt_quiet_seconds` | `90` | how long a reviewer session must have been quiet (the roster's `lastActivity`) before the responder reads its pane **without** a waiting marker; the marker is the fast path, this is the net under it. Floored at 30 (clamped up with a warning). Container: `ALISSA_PROMPT_QUIET_SECONDS` |
| `prompt_kill_minutes` | `10` | the unknown-dialog ladder's last rung: a dialog no signature knows is waited out one poll, dismissed with Escape on its second sighting, and after this many minutes still on screen the session is killed so the stale-round edge re-enters the **same** round. Floored at 1. Container: `ALISSA_PROMPT_KILL_MINUTES` |
| `prompt_max_answers` | `5` | the per-session answer cap: after this many keystroke answers (sent, whether or not the pane moved) the session is killed and its round re-entered — a reviewer that keeps producing prompts is diverging, and the activity line says so. Floored at 1. Container: `ALISSA_PROMPT_MAX_ANSWERS` |
| `waiting_dir` | `/workspace/.waiting` | where the container's `note-waiting.py` hook leaves the `<tmux session>.json` waiting markers; must be a non-empty path (a directory that does not exist means no markers, and the quiet-session net still applies). Container: `ALISSA_WAITING_DIR`, the same variable the hooks read |
| `janitor_enabled` | `true` | the **workspace janitor**: at the end of a pass, every `janitor_interval_minutes`, remove each hub's stale `main/.review-scratch-*` and `REVIEW-*` folders that no live session or open round holds, `git worktree prune` the hub's `.source`, and warn on a full volume — see *The workspace janitor*. `--janitor` / `--no-janitor`; environment `ALISSA_REVIEW_JANITOR_ENABLED` |
| `janitor_grace_minutes` | `1440` | how old (newest mtime of the folder and its direct children) a scratch folder or `REVIEW-` checkout must be before the janitor may remove it. `>= 1`. `--janitor-grace-minutes`; environment `ALISSA_REVIEW_JANITOR_GRACE_MINUTES` |
| `janitor_interval_minutes` | `10` | how often the janitor sweeps; `0` = every pass. The first sweep runs at the end of the first pass. `--janitor-interval-minutes`; environment `ALISSA_REVIEW_JANITOR_INTERVAL_MINUTES` |
| `janitor_warn_pct` | `70` | workspace-volume usage at or above which a sweep logs one WARNING, shrinks the grace to `janitor_pressure_grace_minutes` and, once three sweeps in a row free nothing, records one `janitor.volume_pressure` loop event per episode; `0` = never, at most `100`. `--janitor-warn-pct`; environment `ALISSA_REVIEW_JANITOR_WARN_PCT` |
| `janitor_pressure_grace_minutes` | `120` | the grace **under disk pressure**: while the volume is at or above `janitor_warn_pct`, a folder older than this is removable too, oldest first, until the volume is back under the line. `>= 1`; never longer than `janitor_grace_minutes`. File or environment `ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES` (no CLI flag) |
| `janitor_critical_pct` | `92` | the **critical floor**: at or above this volume usage a sweep runs at once and removes every folder no live round holds, oldest first, regardless of grace, until the volume is back under the line (one WARNING with the count and the bytes), and no round is spawned while the volume stays at or above it; `0` = off, at most `100`. File or environment `ALISSA_REVIEW_JANITOR_CRITICAL_PCT` (no CLI flag) |
| `alissa_endpoint` | `https://api.alissa.app` | the Alissa API base the loop-events and fleet-vitals clients post to **and** the feed listing is read from under `bows` (`GET /v1/ping`, `GET /v1/bodies-of-work?includeShared=true`); the token is the CLI's own `ALISSA_API_TOKEN` from the environment |

#### Who the loop serves

`repos` and `authors` are both **scope filters**, and both read the same way:
**empty means everything**, so a config with neither key reviews every PR that
requests this reviewer. `operators` is the odd one out and deliberately so — it
is a *grant* (whose ack may lift CR9's cap), and empty there means **nobody**.

`authors` is a **policy knob, not the security boundary**. Summoning this loop
already costs repo write access — someone has to request the reviewer — plus a
place on the `repos` allowlist. What `authors` decides is which of those
already-authorised PRs are worth spending rounds on: only the devloop
identity's, say, or everything except Dependabot and renovate.

- Matching is **case-insensitive** (GitHub logins are).
- A filtered PR is skipped **before any round bookkeeping** — no reviewer, no
  round number, no attempt record, and **no comment on the PR**. Silence, like
  an unwatched repo: an author this loop does not serve should not be handed an
  interaction surface.
- It gates *starting* rounds only, and sits below the branches that *close* a
  round for exactly that reason. Drop an author from the list mid-round and the
  round already in flight still finishes: its session is not reaped, its verdict
  still becomes a review of record, and a converged PR still has its dangling
  review request withdrawn. What it costs is that a filtered PR is not the
  cheapest possible skip — it pays one review-list fetch and the (cached)
  review-task lookup per poll before the gate is reached.
- No entry in it can override the **self-review** skip: listing the reviewer's
  own login narrows the loop to a PR GitHub then forbids it to review.
- `--author` is repeatable and *replaces* the config list, exactly like
  `--repo`.
- A non-empty `authors` list must also name the plan generator's login for
  its plan PRs to be reviewed at all: `plan_authors` decides which directive
  a PR gets, `authors` still decides whether it gets one.

### Deriving the allowlist from feed Bodies of Work (`repos_source: bows`)

A Dark Factory customer runs orcloop / devloop / revloop themselves and
onboards a repo by creating a lane in Studio, which mints the
`autodev: <owner>/<repo>` feed Body of Work. orcloop (`repos_source=bows`,
≥ 0.13.0) and devloop (≥ 0.8.9) already derive their allowlists from those
feeds. Set `repos_source` to `bows` and this daemon does too, so **creating the
lane enrolls the repo** — no `ALISSA_REVIEW_REPOS` edit, no redeploy of the
review service.

`static` (the default) is unchanged bit for bit: nothing below happens, and no
Alissa HTTP call exists to fail.

**What is derived.** Every `bows_refresh_polls` passes the daemon lists the
Bodies of Work its Alissa token can see (`GET /v1/bodies-of-work?includeShared=true`
on `alissa_endpoint`) and keeps the ones that are `active`, whose title is
`autodev: <owner>/<repo>` (prefix matching is case-insensitive; the repo half
must look like `owner/repo`, and a malformed one is **skipped with a WARNING
naming it**, never fatal), and whose owner passes the authority gate below. The
results are de-duplicated case-insensitively and **unioned** with `repos` — a
static entry is always watched and is never dropped by a refresh, in either
mode. The startup line names the mode and the authority (`bow feed authority:
self (<actorId>)`, or the configured ids); each refresh logs the derived set,
and `-v` names the source container behind each repo. The reviewer console's
`/api/state` config block renders `repos_source` and the derived set beside
`repos`, read from the daemon's own state — no new calls. The title grammar,
the status gate and the repo-shape check are the same as devloop's, so the two
daemons agree about which containers are feeds.

**The feed-authority gate is the security boundary.** The listing is read with
`includeShared=true`, which is load-bearing (a feed container is the operator's,
with the daemon merely a collaborator — without the flag the mode is silently
inert) and which is also what makes the gate necessary: **sharing is
unilateral**. Any actor in the tenant can add this daemon as a collaborator on
a Body of Work of their own, with no acceptance step on this side. So a
feed-shaped *title* is not a claim to be a feed — only an allowlisted
**owner's** container is. A prefix-matching Body of Work owned by anyone else
is visible but **not authoritative**: one aggregate WARNING per refresh with
the count (`-v` names them), and it never enrolls a repo. The allowlist bounds
where reviewer sessions spawn — and, with `on_missing_hub: add`, where code is
cloned and opened as an agent's cwd — so a third party must not be able to
widen it. The doctrine mirrors orcloop's and devloop's `bow_owners` verbatim.

**Two fail-safe rules**, because the allowlist bounds where sessions spawn:

- *Never shrink on failure.* A refresh that could not list keeps the last
  successfully derived set and WARNs — the allowlist never shrinks because the
  API blinked. A failure on the **first** refresh has no set to keep, so the
  daemon starts on `repos` alone (empty `repos` ⇒ watch nothing) and says so at
  ERROR.
- *Never drop mid-round.* A feed that completes, is cancelled or disappears
  drops its repo on the next successful refresh — **unless** a round is in
  flight for a PR in that repo: a live reviewer session of this daemon's own
  grammar for it (`review-<repo>-pr<n>-r<k>-<nonce>`, or a skill-shaped
  `review-pr-<n>` the spawn ledger attributes), a spawn younger than the
  stale-round window whose session the sweep has not reaped, or an owed native
  verdict the ledger has not posted or abandoned — then it stays watched until
  that round finishes. A session list that cannot be read drops nothing that
  refresh. Dropping a repo out from under a running round would strand it: the
  sweep, the spawn gate and the verdict poster all read the allowlist.

**Empty means nothing under `bows` — deliberately unlike `static`.** Under
`static`, empty `repos` means *every* PR that requests this reviewer, anywhere
the token reaches. Under `bows` an empty derived∪static set watches **nothing**
and logs one WARN per refresh (`bows mode derived 0 repos`): for a self-run
fleet the correct bound is *the lanes* ∩ *review-requested*, and an empty feed
set must not widen to "every PR that requests me". Matching is
case-insensitive under `bows` (a feed title is operator-typed text; GitHub's
`repository_url` is canonical) and exact under `static`, as it always was.

**Interplay with `on_missing_hub`.** The load-time guard *`on_missing_hub='add'`
requires a non-empty `repos` allowlist* applies **under `static` only**: under
`bows` an empty static list is the ordinary configuration, and the
feed-authority gate bounds the blast radius instead. The container's baked
`add` default is then what self-hubs each derived repo on its first review
request (`alissa code workspace add`), so a lane created in Studio is reviewed
on its first request with no operator action on the review service.

**The bows-mode trust rule (issue #136).** Claude Code asks, once per
directory, whether to trust the folder a session starts in, and the container
entrypoint pre-answers it at boot only for hubs it can *name* at boot —
`ALISSA_REVIEW_REPOS` plus hubs already on disk. Under `bows` that static list
is empty, so a hub created at review time met the dialog and its session hung.
The daemon now closes the gap itself, in three places: after every
**successful refresh** it records the derived list at
`{workspace_root}/.alissa-derived-repos` (one `owner/repo` per line;
`ALISSA_DERIVED_REPOS_FILE` relocates it on both sides) for the *next* boot's
entrypoint seeding and pre-trusts the derived hubs right away — `{root}/{repo}`
and `{root}/{repo}/main` each, hub-ified or not; at **hub-ify time and before
every spawn** (`_ensure_hub`) it trusts the hub root, `main/` (the reviewer's
cwd) and the `REVIEW-<task>` checkout the review skill may create; and a stale
round found **sitting on the dialog** is `wedged:first-run-dialog` (see
*Sitting on the first-run dialog*). The merge is load-then-update into both
`~/.claude.json` and `$CLAUDE_CONFIG_DIR/.claude.json`, only ever adds
`hasTrustDialogAccepted: true`, rewrites nothing when every entry is already
there, and is best-effort — a failed write is one WARNING and the spawn goes
ahead. Claude Code rewrites the same file while sessions run, so the write is
a compare-and-swap (the file must still hold the bytes the merge read)
followed by a re-read; a merge another writer moved the file under is
restarted on the newer content a bounded number of times, then it is one
WARNING — never a lost login or a dropped `projects` entry of another
session's. Dry-run seeds nothing.

### Config file discovery

`--config-path PATH`, else `./revloop.config.json`, else
`<workspace-root>/revloop.config.json`. If none exists the daemon runs on
defaults plus CLI arguments — a config file is optional. An explicit
`--config-path` that does not exist is an error rather than a silent fallback.

Copy `revloop.config.example.json` to start from a documented template.

## Identity

Everything is **relative to the gh token**. `review-requested:@me` resolves
server-side from whoever `gh` is authenticated as, and `reviewer_login` defaults
to `gh api user`. Re-authenticating gh, or setting `GH_TOKEN` in the daemon's
environment, silently changes whose review queue is watched.

Your two identities are independent and nothing keeps them in sync:

| | identity | used for |
| --- | --- | --- |
| `gh` | `alissa-app` | the review queue, PR comments, the GitHub-side convergence signal |
| `alissa` | Alissa by Fahera | tasks, session queue, verdicts |

Because of that, a `reviewer_login` that disagrees with the token is **fatal at
startup**, not a warning: the search would follow the token while round counting
followed the config, so every round would look like round 1 and respawn forever.

A **third GitHub login** matters to this seat without being one of its own: the
plan generator's (genloop design D12), which opens plan PRs in the plans
repository. The reviewer never shares its context — the refuter is this
daemon's ordinary container and session, hydrated from the PR alone — and the
generator's login is named in `plan_authors`, the allowlist that selects the
plan directive. Empty, it selects nothing; see *Plan PRs*.

### The verdict of record, and whose credential writes it

A round is **not complete until its verdict exists as a native GitHub review
submitted by the reviewer identity** — `approve` → `APPROVE`,
`request_changes` → `REQUEST_CHANGES`. Anything else a session writes is a
transcript artifact, however complete: only a review by the *requested*
reviewer expresses the verdict on GitHub and consumes the pending review
request.

That is not a formality. On studio #298 the round's only artifact was a
`COMMENTED` review by the **implementer** identity, because the reviewer
session's `gh` inherited the container's default credential. Consequences, all
silent: the PR showed no verdict, the ready-flip review request was never
consumed, and the daemon re-verified the closed round on every poll.

So the daemon owns that post itself. When a review task carries more verdict
envelopes than the PR has reviewer reviews, the daemon submits the missing one
after a short grace window (long enough for the session to submit its own
review first, if it is going to):

- the posting path re-reads `GET /user` and **refuses** to submit under any
  login other than the configured reviewer — a wrong-identity post is worse
  than a late one;
- a post that fails is retried on a growing backoff, and pages the PR after
  five attempts. The round stays **open** throughout: no convergence, no next
  round, no cap-out — a missing verdict of record stalls the loop visibly
  rather than closing it invisibly. The one exception is a post that can never
  succeed: if a force-push removed the commit the verdict judged, the post is
  **abandoned** (recorded, and logged in the activity comment) and the round is
  released, so a fresh round runs against the new head instead of the PR
  stalling out of the loop forever;
- each daemon post carries a hidden `round=k` marker, so a session's own review
  and the daemon's post for the same round count as **one** round against the
  cap.

`reviewer_token_env` is the other half. It names the environment variable
holding the reviewer's token, and with it set every `gh` call the daemon makes
runs under an environment built from that variable with the inherited
`GH_TOKEN`/`GITHUB_TOKEN` stripped — no ordering by which a container default
can win. Reviewer *sessions* are told the variable's name in their directive
(`GH_TOKEN="$VAR" gh …`), since `alissa tmux queue add` has no env-injection
flag and a session otherwise inherits the worker's environment; the daemon's own
post is the guarantee either way.

In the container, set `ALISSA_REVIEWER_TOKEN_ENV` to the variable name and
inject the token at runtime like any other secret. The entrypoint resolves the
login at boot and refuses to start if the variable is empty, the token is
rejected, or it belongs to someone other than `ALISSA_REVIEWER_LOGIN`.

#### The `Merge-Readiness` trailer on a native approve

Every native **APPROVE** the daemon posts ends with one line-anchored,
plain-text trailer — the last non-empty line before the hidden
`<!-- alissa-revloop:verdict round=N -->` marker:

```
Merge-Readiness: auto
Merge-Readiness: operator — <class>: <one-line reason>
```

The judgment is the reviewer session's, not the daemon's: the
`alissa-code-review` verdict envelope carries a
`- **Merge-Readiness:** auto | operator — <class>: <reason>` line, and the
trailer **carries** it onto the native review so a consumer (orcloop's opt-in
merge edge, which merges only on an approve of the current head that reads
`auto`) can parse it without reading Alissa. The grammar a consumer should use,
and the one this daemon's tests pin, is
`^Merge-Readiness:[ \t]*(auto|operator)(?:[ \t]*[—-][ \t]*(.+))?[ \t]*$` —
first match wins, value case-sensitive. The class rides inside the reason
group, so a consumer written against that regex keeps parsing unchanged.

##### The operator class (issue #142)

An `operator` reason **leads with one class**: a token from the closed enum
below, lowercase and hyphenated, followed by a colon and the one-line reason.
The class exists so the merge edge can apply a **policy** to the hold instead
of holding every `operator` alike: on the last ~40 closed studio PRs, 14
verdicts were `operator`, and 11 of those named validation work the human does
at gate 2 anyway (an unverified item in the PR body) — not merge risk. Prose
could not tell the two apart; the class can.

| class | when the reviewer uses it |
| --- | --- |
| `schema-migration` | schema shape changes that need a migration, removal or rename on live data |
| `data-backfill` | one-off writes over existing rows (backfills, version bumps of stored shapes) |
| `secrets-env` | new or changed env vars, secrets or credentials the deploy must carry |
| `infra-deploy` | Dockerfiles, workflows, Railway config, base-image pins — anything that changes what runs |
| `billing` | credit charging, pricing, tiers, quotas |
| `security` | auth, permission gates, redaction, sandboxing — anything the rubric's security dimension flagged as operator-worthy |
| `unverified-ux` | the PR body's operator gate is a human look at a screen, copy or mockup |
| `unverified-runtime` | the PR body's operator gate is a live smoke, real-model run or replay the worker could not run |
| `release-act` | the merge itself is a release (VERSION bump → publish, tag, npm) |

The rules, which both round directives state to the reviewer:

- **exactly one class**, and it is the **most severe** applicable row — the
  table is in severity order, top wins. The rows below it belong in the
  envelope's side-effects line or summary, not on the trailer;
- **`auto` never carries a class**. A class-looking prefix on an `auto` line
  is just reason text; the parser reports no class for it;
- **an unclassed operator line is still valid grammar, and a hard hold.** An
  `operator` reason that does not lead with a recognised token — prose, a
  capitalised or misspelt token, the token without its colon — parses as
  `operator` with its reason whole and **no class** (`klass=None` from
  `parse_readiness` / `parse_trailer`). The merge edge treats unclassed as the
  strictest hold (fail closed): a reviewer that forgets the class loses
  throughput, never safety. Tokens are matched exactly as written above, for
  the same reason `Auto` is not a value the daemon carries;
- **classify honestly, not defensively.** The `unverified-*` rows are the
  reviewer saying "the human still has validation work" — the policy may
  merge those while it keeps holding every row above them, so naming
  `unverified-runtime` when that is the truth is what makes the throughput
  gain real; naming `security` for a gate that is really a smoke run only
  moves the hold back to a human;
- **when no row fits, write no class.** The skill's merge-readiness
  checklist has operator triggers the enum does not name — a dependency
  change, a deleted or renamed public surface, a waived `[major]`, a
  judgment residual, an operator gate that is a human *action* rather than
  a look or a smoke run. Both directives tell the reviewer to leave such a
  reason unclassed on purpose: that is the correct hard hold, never a
  failure. Shoehorning it into the nearest row — for a vague reason,
  usually one of the `unverified-*` pair — is the one misclassification
  the policy cannot recover from, because those are the rows it may merge
  unattended;
- the daemon **never adds, drops or rewrites a class**: the native trailer is
  the envelope's value, class and reason byte for byte, and the envelope-less
  fallback (`operator — envelope carries no Merge-Readiness line`) carries no
  class by construction. The round-close log line, the activity row and the
  session-posted observation all name it — `class=<token>` on a classed
  operator, `class=unclassed` on one without, nothing on `auto`.

The orchestrator's policy over these classes is its own task; this daemon
owns the grammar and the enum, and the orchestrator copies them verbatim.

There are **two paths** onto the review, and which one a round takes decides
who writes the line (issue #134):

- **session-posted** — the normal path. The reviewer session submits its own
  native review (`gh pr review`, or the reviews-API POST), and that body passes
  through nothing in this daemon. The session writes the trailer itself, per
  the skill and per both round directives: the bare `Merge-Readiness: auto` or
  `Merge-Readiness: operator — <class>: <one-line reason>` line as the review
  body's **last non-empty line**, plain text at the start of the line — not
  inside backticks, not bold, not mid-sentence — and byte-equal in value,
  class and reason to the envelope's line. The daemon **verifies and warns**: the first poll
  that sees a reviewer-identity `APPROVE` on the current head reads the body
  of the **newest such approve** — the review the merge edge reads, whatever
  the identity posted after it — with that same grammar and logs
  `readiness=auto|operator` (log line and an activity-comment row, with
  `class=<token>` or `class=unclassed` after an `operator`) when it
  parses. When it does not, it logs **one `WARNING` per (PR, head)** —

  ```
  <owner>/<repo>#<n> approve at <head7> by <login> carries no Merge-Readiness trailer — the merge edge will hold it; the session must end its review body with the line (see directive)
  ```

  — and appends one `readiness=missing` row to the activity comment. That is
  the whole of it: the daemon never posts a review on the session's behalf,
  never edits the session's review, never re-runs the round. A missing
  trailer is a **hold on the merge edge**, not a review failure — the approve
  stands, the PR converges, and the merge waits for an operator. The
  observation is made once per head (a flag beside the verdict's row in the
  `verdicts` ledger table, written only after the activity row landed, so a
  failed row is retried next poll rather than lost — and never under
  `--dry-run`, which reports but touches no ledger); a push re-arms it, a
  re-poll of the same head is silent. `REQUEST_CHANGES` and `COMMENT` reviews are never checked — `auto`
  on anything but an `APPROVE` is nothing a consumer should see, so nothing
  but an `APPROVE` owes the line;
- **daemon-posted** — the rounds where the session did not submit its own
  review and the daemon closes the round natively from the envelope. The
  daemon **copies the envelope's line** onto its native review as the trailer,
  and emits exactly one such line, per the rules below.

The emitter and the check share one regex (`parse_trailer`), so a line the
daemon writes is by construction a line it — and the consumer — reads back.
On the daemon-posted path:

- **carried from the envelope; missing = operator, unclassed.** An envelope
  with no parseable line (absent, `Auto` capitalised, any other word) posts
  `Merge-Readiness: operator — envelope carries no Merge-Readiness line` — no
  class, so the merge edge's hard hold. The daemon never invents `auto`, and
  never invents a class;
- **approve events only.** A `request_changes` envelope carries no trailer
  whatever it says, and neither does an approve the CI checks gate downgraded
  to `REQUEST_CHANGES` or `COMMENT` — `auto` on anything but an APPROVE is the
  one thing a consumer must never see;
- the reason is flattened to one line, stripped of backticks and bounded to 200
  characters at the parser, so it can never fence the marker away;
- there is no config key. The trailer is information the reviewer already
  produced, not a lever. The round-close log line carries `readiness=…` and
  the activity comment's round row names it, exactly as the session-posted
  observation does.

### Plan PRs: the plan directive and the `Commit-Readiness` trailer (issue #148)

A **plan PR** is a generated plan — one new directory under `plans/` holding
`plan.md` and one `tasks/<id>.md` per task — that the plan generator opens in
the plans repository (genloop design, lane L4). Merging it **commits** its
tasks, so its reviewer is the refuter that makes a merged plan trustworthy,
and the code rubric would review that prose as if it were code. A PR gets the
plan directive when **all four** signals hold, and only then:

1. its repository is in `plan_repos`;
2. its author is in `plan_authors` (empty = nobody — fail-closed);
3. its head ref matches `^PLAN-\d{8}T\d{6}Z-[a-z0-9-]+$`;
4. its body carries `<!-- alissa-genloop:plan v1 -->` on a line of its own.

Any other PR — a `TASK-` lane on the plans repository's linter or README, a
PR by the generator's login anywhere else — is reviewed under the **code**
directive, unchanged: a plan author never pushes code, and if it did, the code
rubric is the safer reading.

**The round waits for `plan-lint`.** A plan round is not queued until the
check run named `plan-lint` on the head has concluded `success`. Missing (the
workflow is not installed yet), still running, `failure`, `skipped`,
`neutral`, or an unreadable rollup all **hold** the round as `checks.held` —
the ordinary pre-spawn hold, one `spawn_checks_holds` row per (PR, round,
head), one INFO line per (PR, head) — and **unbounded**, unlike the CI wait:
a failure is not the reviewer's to explain, the generator reads it on its
next pass and pushes a new head. Once the lint is green the ordinary CI gate
still runs, so another red check still reaches the directive as the
no-approve clause.

**The plan directives** (`PLAN_ROUND_1_DIRECTIVE`, `PLAN_ROUND_K_DIRECTIVE`
in `loop.py`, beside the code ones, byte-pinned by `test_directives.py`)
load the same `alissa-code-review` protocol — fresh instance, CR1–CR9, one
review task, severity-tagged comments, one envelope — and walk the plan rubric
of `alissa-code-review:references/plan-directive.md` (quoted by path, never
inlined): six questions, in order — worth doing? correctly split into tasks?
scopes honest and narrow? dependencies right? duplicates an open task?
consistent with the accepted design docs and the operator's direction? They
carry **no automatic rule**: every deterministic predicate is `plan-lint`'s,
and the directive says so instead of restating any. The session's checkout is
the plans repository; the target code a plan names is read with `gh api
repos/<repo>/contents/<path>`, `gh search code`, `gh issue list --repo` and
`gh pr list --repo` — never cloned. A wrong scope or dependency is a
`[major]` (the design-lane cap on prose findings does not apply). The review
task is titled `Review plan <owner>/<repo>#<n> (<plan id>)` and created by
the round-1 reviewer downstream of nothing — a plan has no origin task — so a
plan PR under `on_missing_review_task: skip` is never reviewed; the id comes
from the body's `Alissa-Plan: <id>` line when it matches
`<yyyy-mm-dd>-<slug>`, and is otherwise read from `plan.md`. The daemon's
task search matches both `Review PR …` and `Review plan …` titles.

**The `Commit-Readiness` trailer.** A plan PR's approve carries

```
Commit-Readiness: auto
Commit-Readiness: operator — <class>: <one-line reason>
```

— the Merge-Readiness grammar with the other key
(`^Commit-Readiness:[ \t]*(auto|operator)(?:[ \t]*[—-][ \t]*(.+))?[ \t]*$`,
first match wins, value case-sensitive) — as the first line under the
envelope's `## Summary` and as the last non-empty line of the native review,
and **never** a Merge-Readiness line: a plan PR is not a code merge candidate.
The class is one of eleven (`alissa.COMMIT_READINESS_CLASSES`, severity order,
the enum orcloop's plan close edge copies verbatim):

| class | may auto-commit |
| --- | --- |
| `unanchored`, `schema-migration`, `auth-secrets`, `pricing-billing`, `customer-promise`, `product-surface` | never |
| `gate-verification`, `drift-fix`, `flaky-test`, `exhaust-followup`, `doc-correction` | yes |

The rules are the merge enum's — exactly one class, the most severe; an
unclassed `operator` parses and is the hardest hold; a misspelt or
capitalised token is not a class — plus one stricter rule: **a class on an
`auto` line is refused whole** (the line reads as missing), where the merge
grammar only ignores it. On the daemon-posted path the envelope's line is
copied byte for byte, and an envelope with no parseable line posts the
unclassed fallback `Commit-Readiness: operator — envelope carries no
Commit-Readiness line`. The round-close log line says `commit-readiness=…`,
and a session-posted approve on a plan PR is observed for the
`Commit-Readiness:` trailer (a Merge-Readiness line alone reads as missing).

**Telemetry.** Every round event of a plan round carries `data.kind: "plan"`
(see *Loop telemetry*). The plan directive is out of the code directives'
way entirely: a code PR's directive, trailer and events are unchanged byte
for byte.

### Discovery PRs: no review round (issue #171)

A **discovery PR** is a discovery task's output — findings written into the
plans repository's `knowledge-base/` (build-discovery design §3.2). Its
defence is the knowledge-base lint of record, staleness, the plan refuter and
the user's acceptance (§3.3), so a judgment review per discovery task would
only double the subscription cost. revloop therefore **starts no round** on
it — no reviewer session, and so no review task — when all three signals hold:

1. the repository is in `plan_repos` (`ALISSA_REVIEW_PLAN_REPOS`);
2. the PR body carries `<!-- alissa-discovery v1 -->` on a line of its own;
3. **every** changed path is under `knowledge-base/` — read from the PR's
   files listing, paged to the end. A rename counts both names; an empty
   diff is not "confined"; a listing at GitHub's 3000-file cap, or one that
   cannot be read, is not proof either.

Anything short of that is **reviewed under the code directive, unchanged** —
the safe reading: a marked PR that touches anything outside
`knowledge-base/`, or whose files cannot be read in full, is a code PR. The
code, plan and fix directives are byte-identical to before.

A skip is a `SKIPPED` decision, and it sits where the `authors` filter does:
below every branch that finishes a round already started (a discovery PR
reviewed while `discovery_review` was on still reaches its verdict of record)
and above every branch that numbers, records or starts one — a skipped PR
burns no round number and holds no slot. The review request stays on the PR,
so the skip is re-decided every poll; the files are read once per head, and
the activity comment gets **one line per head**:

```
- 2026-10-13 14:00:00 UTC — skipped at `abc12345` — discovery PR — plans repository, `<!-- alissa-discovery v1 -->` marker, every changed path under `knowledge-base/`; no review round (discovery_review is off)
```

(ledger kind `activity-discovery-skip:<head>`, recorded only once the line
lands; a dry run logs it and records nothing). Set `discovery_review: true`
(or `ALISSA_REVIEW_DISCOVERY_REVIEW=1`) to review every discovery PR under the
code directive like any other PR. Merging discovery PRs is orcloop's lane
(DS-6), and the devloop discovery directive is DS-7a's.

#### The light review round (issue #179)

Since build-discovery design v1.1 (§3.6, lane DS-13) the skip holds only for
findings the knowledge-base lint vouches for in full. The linter is the one
classifier: the `plan-lint` check run on the head ends its output summary
with `Discovery-Review: none` or `Discovery-Review: light — <reasons>`
(`external cites: <n>`, `high impact: <question ids>`), and revloop reads
that line off the run (`CheckContext.summary`, from `check_rollup`) — never
its own reading of `findings.md`. For a discovery PR (all three signals,
`discovery_review` off):

| The head's `plan-lint` line | What revloop does |
|---|---|
| `Discovery-Review: none` | the skip above, unchanged — no round, one activity line per head |
| `Discovery-Review: light — …` | **round 1 under `DISCOVERY_LIGHT_DIRECTIVE`**, cap 1 |
| missing or unreadable — no `plan-lint` run, a summary whose last non-empty line is neither shape, an unreadable rollup, the Actions fallback (which carries no output) | light, the safe reading |
| not reported yet — the `plan-lint` run still running, or absent while other checks run | held (`QUEUED`, `checks.held`) up to `checks_spawn_wait_seconds`, then light; with the bound at 0, light at once |
| light, but the `plan-lint` run concluded anything but `success` | held, unbounded: the one round is not spent on a head the lint refused (devloop's fix edge pushes a new one) |

The light directive quotes its rubric **by path** —
`alissa-code-review:references/discovery-light.md` (skills lane DS-17) holds
the five questions, the read budget and the severity rule — and states only
what the daemon relies on: the rubric replaces `rubric.md`, the round's cap
is 1, everything K1–K8 check is the lint's, target code is read with `gh api`
at the pinned SHA and never cloned, and an approve carries
`Merge-Readiness: auto` (a request_changes carries `operator — verdict is
request_changes`). The shell, reviewer, cap, CI-gate and close-the-round
clauses are the code directive's. It creates one review task, as any round
does; the activity line reads `round 1 of 1`.

**No second round.** Once a round is recorded on a discovery PR — its
verdict in, at the reviewed head or after the fix push — the PR is skipped
with `… round(s) already recorded and the light round's cap is 1 — no second
round`, with no rollup read and no cap-out escalation: orcloop merges the fix
head on the lint of record (§3.5). A round 1 already spawned (in flight, or
stale and re-enqueued) stays the light round whatever a later head's line
says. The line is read once per head once its run has completed;
`discovery_review: true` still sends every discovery PR through the code
directive, unchanged. The code, plan and fix directives are byte-identical
(both code templates are now pinned by digest beside the light one).

### Integration-check PRs

An **integration-check PR** (issue #181; Alissa Build integration-check design
§3.6, lane IC-4) carries an integration check's report: one run directory
`integration-check/<YYYY>/<MM>/<DD>/<milestone>/` (`report.md` plus
`evidence/**`) in the plans repository. Its defences are the lint (I3–I6),
the evidence the report must cite, and the person reading it at Validate — a
judgment review would only add a session per check. revloop therefore
**starts no round** on it when all three signals hold:

1. the repository is in `plan_repos` (`ALISSA_REVIEW_PLAN_REPOS`);
2. the PR body carries `<!-- alissa-integration-check v1 -->` on a line of
   its own;
3. **every** changed path is under `integration-check/` — the same paged
   files read as the discovery skip (a rename counts both names; an empty or
   unreadable listing is not "confined").

Anything short of that is **reviewed under the code directive, unchanged**.
The skip sits beside the discovery skip — the same place in the decision,
the same one activity line per head:

```
- 2026-10-19 14:00:00 UTC — skipped at `abc12345` — integration-check PR — plans repository, `<!-- alissa-integration-check v1 -->` marker, every changed path under `integration-check/`; no review round (integration_check_review is off)
```

(ledger kind `activity-integration-check-skip:<head>`). There is **no light
round**: the skip holds whatever rounds are recorded and reads no check run.
A round already running (started while the flag was on) still reaches its
verdict of record. Set `integration_check_review: true` (or
`ALISSA_REVIEW_INTEGRATION_CHECK_REVIEW=1`) to review every integration-check
PR under the code directive; the two flags are independent. Merging these PRs
on the lint of record is orcloop's lane (IC-5), and the devloop directive
that writes them is IC-3's.

### Never approve a red head: the CI checks gate

An `APPROVE` from the reviewer identity is the operator's cue to merge, so it
has to mean **reviewed AND green**. On studio #323 it did not: the head's `test`
check failed at 15:27Z and the round approved at 18:50Z — 3.4 hours later —
because nothing consulted the checks. The operator's merge gate received an
"approved, ready" PR that was unmergeable-red, and the failure sat unaddressed
until a human noticed.

So before a round concludes with an approve, the daemon reads the rollup **of
the commit the verdict is pinned to** (`GET /commits/<sha>/check-runs` plus
`/status` — never "the PR's checks", because approving commit A on commit B's
rollup is the same error as stamping an old verdict onto a new head):

| rollup at the judged head | what the round does |
| --- | --- |
| success — including `skipped`/`neutral` contexts (path-filtered matrix jobs) and commits with no checks at all | approves exactly as before |
| still running, or unreadable | **holds** the round open, re-checking each poll, up to `checks_wait_seconds`; one log line per poll and **one** note in the activity comment, no comment of its own |
| still unsettled at that bound | records the verdict as a `COMMENT` saying the checks never concluded — never an approve on an unverified head — **and pages the operator once**, see below |
| failure/error | posts `REQUEST_CHANGES` leading with the failing check names and run URLs, and no approve |

> **The bound is per condition, so the worst case is 2×.** An unreadable rollup
> and a genuinely pending one are different waits: a transient read error must
> not eat the bound a real check suite is entitled to (that was a review finding
> against the first version), so the clock restarts **once** when an `unknown`
> hold is promoted to a `pending` one — and never again, because a reader
> flapping between the two would otherwise push the bound out forever. With the
> 30-minute default, a rollup that is unreadable for 29 minutes and then starts
> reporting a running suite is held ~59 minutes, not ~30. The daemon reports both
> numbers (this condition, and total held) in its log line and in the degraded
> verdict body, so the record never claims the shorter one.

Three consequences worth stating:

- a non-approve verdict the daemon posted at the current head **outranks the
  approve envelope behind it** for convergence, so a gated round does not
  converge the loop: **on a re-request**, a later round approves the same code
  once CI is green (no new commit required);
- **a degraded `COMMENT` cannot re-enter the loop by itself, so it pages.**
  GitHub consumes a pending review request when the requested identity submits
  *any* review, comment-mode included — that is the same edge-trigger the whole
  loop is built on — so the PR leaves `review-requested:@me` the moment the
  degraded verdict lands, and a `COMMENT` is not what the DEV fix flow keys on.
  The daemon therefore posts one operator comment per (round, head) naming the
  rollup, the fact that nothing further is queued, and the two ways back in
  (conclude/fix the checks and re-request review, or merge with a recorded
  waiver). The red path needs none of this: `REQUEST_CHANGES` *is* the signal
  that flow consumes;
- the gate only ever shapes revloop's **own verdict**. It adds and removes no
  labels — `alissa:maintain` and every other cross-daemon trigger stays an
  operator/devloop concern — and `REQUEST_CHANGES` verdicts are not gated at
  all, since they are already a "not ready" signal.

#### The other half: the round that has not started yet

Everything above gates the verdict **the daemon posts** — and the daemon posts
one only for a round whose reviewer session did *not* submit its own. On the
ordinary round the session submits, and that approve travels from an agent
straight to the reviews API with no daemon-side check between it and GitHub.

studio #560, 2026-08-15, is what that costs: the worker pushed at 20:04:53, CI
started six seconds later, the round **approved** at 20:07:22, and that same
head's `test` job **failed** at 20:07:51. Nothing was wrong with the review — the
verdict simply preceded the evidence, and the red PR carried a green approval for
two hours. (The failure happened to be an unrelated flake. Irrelevant: the
approve was written before any outcome existed.)

A session that has not been queued cannot do that, so the wait moves to the
spawn. Before an owed round is enqueued the daemon reads the rollup **of the PR's
current head** — the commit that round will actually review:

| rollup at the head about to be reviewed | what the daemon does |
| --- | --- |
| still running | **does not queue the round**, re-checking each poll up to `checks_spawn_wait_seconds`. It writes no ledger row: the round burns no round number, no attempt, and the stale-round probe cannot see it |
| green | queues it, and the directive says what was seen — a round told "the head was green" still has to re-read it, which makes that a comparison rather than a chore |
| red | queues it **now**, with the failing jobs and their run URLs and a directive that forbids the approve. Waiting would be pointless (only a push or a re-run can change the answer) and the failure is real review material — it belongs in the round as a blocking finding |
| unreadable | queues it, saying so. Deliberately **not** a hold, which is where this gate parts company with the verdict one: an unreadable rollup there blocks one finished verdict, while here it would delay *every* round of *every* PR for as long as a credential lacks `checks: read` |
| still running at the bound | queues it anyway, with a directive that forbids the approve and names the checks that never settled — a CI system that never reports must delay a review, never cancel it |

A push mid-wait starts a fresh wait against the new commit: the old commit's
checks say nothing about the code the reviewer will now open.

The bound does double duty, and deliberately: the same
`checks_spawn_wait_seconds` is written into every directive as how long a
*session* may wait for a running check before it submits (floored at 5 minutes,
so the `0` that disables the hold cannot read as "do not wait at all"). One
number answers one question — how long is this loop willing to wait for this
head's CI — on both sides of the spawn. It is deliberately **not**
`checks_wait_seconds`: that one bounds the daemon holding a verdict it has
already finished, while a session waiting is holding one of
`max_concurrent_sessions` worker slots.

And because the daemon cannot intercept what a session submits, every directive
also carries the rule itself: **confirm the head you reviewed is still the head**
(`.head.sha`), then read that sha's rollup, and approve only once every context
has concluded and none failed — running, red or never-settled is
`request_changes`, naming the job and linking the run. The gate makes the common
case impossible to get wrong; the clause covers a check that goes red *while* the
review is running.

> **Two waiting states, one column.** A round waiting for a session slot and a
> round waiting for CI are both `queued` in the poll snapshot — owed, nothing
> started, no session consumed — but the console's per-PR stage tells them apart
> (`queued` vs `checks-held`), because "free a session" and "look at CI" are
> opposite actions. The spawn gate's own summary line and its stall escalation
> ignore CI holds entirely: a fleet with slow CI must not page as a review
> outage.

> **Version floor.** `ALISSA_REVIEWER_LOGIN` and `ALISSA_REVIEWER_TOKEN_ENV`
> need `REVLOOP_VERSION >= 0.16.3` in the image. The entrypoint renders them
> into `revloop.config.json` and the daemon rejects unknown config keys, so
> setting either against an older pin fails config load with `unknown config
> key(s): reviewer_token_env` — *after* a successful reviewer-identity
> preflight, which makes a version skew read like a library bug. Bump the pin
> first.

## Provisioning new repos

By default a review for a repo with no worktree hub is **skipped**, with the
`alissa code workspace add` command to fix it in the log.

Set `on_missing_hub: "add"` and the daemon hub-ifies the repo itself (bare clone
+ `main/` worktree + manifest entry) before spawning the reviewer. This is
deliberately gated, because hub-ifying clones code onto the machine and opens it
as an agent's working directory — and the trigger is an *inbound* request from
someone else:

- it requires a non-empty `repos` allowlist (config load fails otherwise) —
  under `repos_source: bows` only, where the feed-authority gate bounds it
  instead, an empty static list is allowed (see *Deriving the allowlist from
  feed Bodies of Work*);
- it refuses to run outside a real workspace (no `alissa-workspace.yaml`);
- if the CLI reports success but the hub still isn't there, it reports that
  rather than spawning an agent into a missing directory.

Leave it on `skip` unless you want unattended clones.

## Behaviour

| situation | action |
| --- | --- |
| pending request, no prior review | spawn round 1 |
| pending request, k−1 reviews submitted | spawn round k (round-k directive: verify triage, verify fixes, sweep delta) |
| round already enqueued | in-flight, no-op |
| a verdict landed on the current head less than `verdict_cooldown_s` ago | **not queued**, whatever `requested_reviewers` says — see *Round admission: one round per re-request* |
| a verdict stands on the current head and the newest `review_requested` for the reviewer login predates it | **not queued** — the request is the one that opened the finished round; one INFO line says so, and a fresh re-request (or a push) opens the next round |
| a round is owed but `max_concurrent_sessions` reviewer sessions are live | **deferred** — the round waits for a slot and is retried next poll; it burns no round number and no attempt — see *Spawn back-pressure* |
| a round is owed but the head's CI has not concluded | **held** — the reviewer is not queued until the checks settle, bounded by `checks_spawn_wait_seconds`; a session that has not started cannot approve ahead of its evidence — see *Never approve a red head* |
| a round is owed and the head's CI is red | queued **now**, with the failing jobs and run URLs in its directive and no approve permitted |
| round enqueued >90 min, still no review | reviewer presumed stalled, re-enqueue |
| round enqueued >90 min, session still alive | **deferred** behind the live session (floored `stalled` ping, which now says what the prompt responder classified the pane as) — **unless** its pane is parked on claude's first-run dialog: `wedged:first-run-dialog`, kill + seed trust + re-queue, one WARNING — see *Sitting on the first-run dialog* |
| a live reviewer session is parked on a Claude Code dialog (a waiting marker from the container's hook, or a pane quiet past `prompt_quiet_seconds`) | **answered within one poll** from the policy table — accept an `rm` inside the reviewer's own `REVIEW-<task>` checkout, decline every other permission prompt, accept the trust gate under `/workspace`, dismiss the resume picker, wait → Escape → kill an unknown dialog, kill after `prompt_max_answers` answers; one line on the activity comment and one `escalation.prompt` event — see *The prompt responder* |
| a reviewer's screen shows an expired login, a hit usage limit or an empty credit balance | **no keys** — one operator page per kind per 6 h and a **hold on new review spawns** (`prompt-held`; live rounds keep running); the hold lifts when the notice leaves the screen, and in any case after 1 h on one pane (kill + re-entry) |
| a reviewer session the responder killed | its round is **re-entered by the stale-round edge next poll under the same round number** — the cap counts verdicts, not attempts, so the kill costs no round |
| a round's review has landed | its reviewer session is reaped (freed) — see below |
| a round's verdict envelope exists but no reviewer-identity review does | the daemon submits it natively after a short grace; the round is **not** closed until it lands |
| that post keeps failing | retried with a growing backoff, paged after 5 attempts — the round stays open |
| the head that round judged is gone (force-push) | the post is abandoned and the round released — a fresh round is owed against the new head |
| an approve verdict, but the judged head's CI rollup is red | `REQUEST_CHANGES` leading with the failing checks — never an approve on a red head |
| an approve verdict, but the checks are still running | the round is held open (bounded by `checks_wait_seconds` **per condition waited on** — up to 2× it if an unreadable hold is promoted), then recorded as a `COMMENT` if they never conclude — plus one operator page, since a comment-mode verdict consumes the review request and nothing re-enters on its own |
| approve (GitHub state or verdict envelope) **for the current head** | converged, no-op |
| approve, but new commits landed since it was written | **not** converged — the approval is head-bound, so the next round is owed |
| converged, and the daemon's own review request is *still* pending | that request is withdrawn, so the closed round leaves the poll set — see below |
| the shipped diff has been empty for `stability_rounds` `request_changes` rounds | the round still spawns, carrying the **product-stability notice**: approve, or name the shipped `file:line` that is still wrong |
| …and that grace round comes back `request_changes`, product still unmoved | **held** — no further round, one operator page per head, `stability-held` in the console; a shipped-file push or a re-entry ack lifts it |
| `round_cap` reviews, no approve | comment cap-out on the PR, escalate, stop |
| new commits after a cap-out | re-escalate (head moved, decision is about the new state) |
| operator ack on a capped PR | grant N more rounds, log it, append to the activity comment |
| a granted re-entry consumed without approve | one fresh cap-out naming the ack, then capped again |
| PR is a draft | skip (CR1) |
| PR authored by the reviewer identity | skip — GitHub forbids self-review |
| PR author not on a non-empty `authors` list | skip, silently (log-only; no round, no comment) |
| repo has no worktree hub | skip, or hub-ify first if `on_missing_hub: "add"` |

`COMMENTED` reviews close a round, not just `APPROVED`/`CHANGES_REQUESTED` —
single-operator workspaces post comment-mode reviews per CR5, and the loop must
still advance.

### Round admission: one round per re-request

The loop's edge trigger has always been GitHub consuming the review request
when the requested identity submits a review — but that consumption is not
atomic with the daemon's reads. On studio #1243 round 1 posted
`request_changes` on head `0d9d66b7` at 14:35:32; the poll ten seconds later
still found the PR in `review-requested:@me` with `alissa-app` in
`requested_reviewers`, and queued **round 2 on the same head**. Nobody had
asked for it (the timeline's next `review_requested` came at 14:44:02). That
phantom round bounced on the CR8 triage gate, which made the devloop spawn a
second fix session on one branch: a reviewer round and a developer session
wasted, plus a push-collision risk.

`requested_reviewers` is therefore a **hint, never the verdict**. A round on
head `H` is admitted only when

- **(a)** no verdict of record exists for `(PR, H)` — a push re-arms exactly as
  before, since the newest reviewer-identity review then judges an older
  commit; or
- **(b)** the issue timeline (`GET /repos/{owner}/{repo}/issues/{n}/timeline`)
  shows a `review_requested` event for the reviewer login **newer than the
  last verdict on `H`** — the request that opened the finished round cannot be
  the request for the next one;
- **and, since 0.31.38 (issue #214),** that newer request was not made by the
  PR's own author. The implementer re-requests as the last step of every fix
  round, pushed or not, and on an unchanged head that is no new evidence:
  4R7e #102 got four identical verdicts on one head that way. A push, a
  request from anyone else, or one from an `operators` login re-arms. An event
  with no `actor` admits, as an unreadable timeline does. A refused request
  pages the operator ONCE per (head, verdict): a triage-only fix round or a
  CI re-run that went green on the same code still owes a round, and only a
  push or an operator re-request starts it.

And inside `verdict_cooldown_s` (default 120 s) of that verdict **nothing** is
queued on `H`, whatever the timeline says. The cooldown alone would have
prevented #1243; (b) is what makes the gate correct rather than merely rare, and
the cooldown spares (b) a GitHub call in exactly the window where the stale
snapshot is most likely.

The verdict's timestamp is the newer of GitHub's own review record and the
ledger's `verdicts` table: the daemon stamps its native posts the moment they
land (so the cooldown holds even while GitHub's reviews list still lags the
POST), and stamps every reviewer-identity review it observes on the current
head (a session's own `gh pr review` never passes through the daemon). The
same row carries the `Merge-Readiness` observation flag for a session-posted
approve (see the trailer section above). The
timeline is read **once per candidate PR per poll**, memoised for the pass,
and only for a PR that already carries a verdict on its head past the
cooldown. A timeline that cannot be read — an error, or more than 2,000
events, past which the endpoint's oldest-first paging leaves precisely the
newest requests unread — admits on the snapshot alone, with a warning: a
wedged loop on every read error is the worse trade, and the cooldown still
covers the incident's window. Two clocks are kept apart: the cooldown is a
duration on the daemon host's wall clock, while (b) compares the timeline's
`created_at` with GitHub's own `submitted_at`, so a host running ahead of
GitHub cannot make its own native post look newer than a genuine re-request
that followed it (the ledger's local stamp stands in only while GitHub's
reviews list has not yet shown the verdict at all).

A refused round is `skipped` in the poll snapshot and holds no place in the
spawn queue. Each ignored request is announced **once at INFO** —
`round N: request seen at T is older than the last verdict at V on head H —
waiting for a fresh re-request` — and repeated at debug while the same request
keeps being seen, so an operator can tell *stale request* from *idle*.

### Round close-out: withdrawing a dangling self review request

The poll's attention set *is* `review-requested:@me`, and GitHub clears a
review request when the **requested** login submits a review. So the normal
closed round drops out of the search by itself.

It does not when the round's review was posted under some other login — studio
#298 again. Nothing ever consumes the request, the PR stays in the search
forever, and every poll pays a full re-verification (PR fetch, reviews, review
task, envelope count) to reach the same no-op.

So close-out withdraws it. Strictly in the **converged** branch — a verdict of
record standing at the current head, where no further round can be owed — and
never from any branch that could still open one: a moved head, a
`request_changes` round, a round still owing its native verdict, an in-flight
round, or a **capped** PR (a capped PR is precisely where an operator ack can
still grant rounds, and the ack scan only runs while the PR is in the search).

- **Only the daemon's own login is ever removed.** The DELETE names one
  reviewer, so a human reviewer or a second bot in the same
  `requested_reviewers` array is untouched.
- One `INFO` line records the removal with its evidence: the PR, the head, the
  verdict review's URL, why the round is closed, and who was left in place.
- A failed DELETE is logged and dropped — never raised, not even on a
  throttle. The decision is already made; the PR simply stays in the set and
  the next poll retries. Withdrawing a request needs write/triage permission on
  the repo, which is more than reviewing needs: a reviewer identity that only
  has read access will see the DELETE 403 every poll and keep the pre-0.16.5
  behaviour, with the failure named in the log rather than silent.
- Round accounting, verdict envelopes, the cap and re-entry semantics are all
  untouched. A re-request **against a new head** surfaces the PR and opens a
  round normally — the head move is what makes the approve stale.
- A re-request at the **unchanged** head does not open one, and the request is
  withdrawn again: the approve still stands at that commit, and re-reviewing
  code that already carries one is the stale-approve latch pointed the other
  way. That second withdrawal logs at `WARNING` rather than `INFO`, naming the
  head and saying the approve still stands, so an operator clicking the button
  by hand can see why their request keeps vanishing. Push a commit to reopen
  the loop.

**Identity drift.** If the round's newest review carries a different login than
the one the request is held against, the daemon logs one loud warning naming
both. That mismatch means GitHub-native request consumption can never work for
that deployment's configuration — every closed round will leave a dangling
request behind. It is deduped once per PR per pair of logins (durable, so a
restart does not re-announce it, and a *changed* drift does), and the read it
needs runs at most once per PR per head. It is emitted in `--dry-run` too —
that is the mode an operator reaches for to diagnose exactly this — where
**neither bound is durable**: both are held for the life of the process
instead, so a diagnostic pass cannot silence production and a production pass
cannot silence the diagnostic, while a daemon left running in dry-run still
says it only once.

### Operator re-entry after a cap-out

A cap-out is deliberately terminal: the loop never runs past the cap and never
silently merges. But the interesting case is a PR whose *fixes are already
pushed* — the loop capped out, the implementer then landed the very changes the
last verdict asked for, and that head now sits unreviewable. Raising `round_cap`
would raise it for every PR, and only after a daemon restart.

So one lever exists, per PR, and only for an operator:

```
alissa-review: re-enter +1
```

Posted as a comment on the PR (its own line; backticks optional, prose around it
is fine), by a login listed in `operators`, it raises **that PR's** effective cap
by N. `N` runs from 1 to 5 — a bigger re-entry is a second comment, not a bigger
number.

- **Counted, never inferred.** One grant per ack comment, keyed by comment id:
  the ack sits on the PR forever and grants exactly once. A second grant needs a
  second comment.
- **Auditable.** The grant is logged loudly (`RE-ENTRY GRANT …`) and appended to
  the review-loop activity comment with the author, the comment id, and the
  before/after cap.
- **Fails closed.** No `operators` allowlist, no honoured acks. The reviewer
  identity is never an operator, however it is configured — the cap-out comment
  itself quotes the grammar, and a daemon that could ack its own page would lift
  CR9's cap with nobody in the loop. The PR *author* is not excluded — an
  operator who opened the PR by hand is the ordinary case — so putting an agent
  identity on the allowlist is a deliberate choice, not something the daemon
  does for you. Malformed directives, out-of-range `N`,
  contradictory lines in one comment, quoted (`>`) lines and non-operator
  authors are all ignored, each with one log line.
- **Escalation stays once-only.** When the granted rounds are consumed without
  an `approve`, exactly one fresh cap-out fires — naming the ack that granted
  them — and the PR is capped again until the next ack.

The cap-out comment teaches all of this at the moment it is needed, and when the
head has moved past the head the last verdict was written against it says so and
recommends a single verification round: the reviewer re-checks the fix against
its own final findings and flips to `approve` (or re-requests, consuming the
grant).

### Sitting on the first-run dialog (`wedged:first-run-dialog`)

Alive is a process, not a reviewer. The stale-round probe defers a respawn
behind any session that shows life — that liveness signal is what stops a
round being double-spent — and one alive-but-idle cause is mechanical enough to
classify and cheap enough to fix: Claude Code's per-directory **"trust this
folder?"** dialog (and its one-time bypass-permissions gate), which
`--dangerously-skip-permissions` does **not** suppress. A session started in a
directory nobody pre-trusted sits on that prompt — the directive typed into the
pane is swallowed by it — registers tmux activity, and reads alive forever:
*"round 1 is stale (91 min) but session … is still active — not respawning
over a live reviewer"*, every poll. The container entrypoint seeds trust at
boot for every hub it can *name* at boot — `ALISSA_REVIEW_REPOS` plus hubs
already on disk — and under `repos_source: bows` the static list is empty, so a
hub the daemon created at review time was never trusted (see *Deriving the
allowlist* for the bows-mode trust rule that now closes the gap; devloop's
image met the same wedge on `ali-fhr/docs.alissa.app#10`, 108 minutes).

The stale-round branch therefore adds one probe, **only after a successful
listing names the round's session and only when it is not idle-finished**
(an unprobeable listing defers as before; an idle session past
`reap_grace_seconds` respawns as before; neither reads a pane): it reads the
session's terminal (`alissa tmux tail`, 40 lines) and, when the pane is
**parked on the gate** — its accept option (`Yes, I trust this folder` /
`Yes, I accept`) among the last non-blank lines with nothing below it but the
gate's own chrome (`No, exit`, `Enter to confirm …`), and the gate's question
(`Quick safety check` / `Is this a project you created` / `Bypass Permissions
mode`) *strictly* above it — the accept option's own words never corroborate
it — classifies the round `wedged:first-run-dialog`:

- **one WARNING per episode** (keyed `first-run-dialog:<session>` in the ping
  ledger; a kill that fails is retried next poll at INFO), naming the session,
  the hub being trusted, the round it re-queues and the operator lever. Under
  `--dry-run` the classification is logged once per process lifetime and
  nothing is killed, seeded or re-queued — and **no ledger row is written**,
  the identity-drift split, so a diagnostic pass cannot silence the WARNING a
  production pass owes for the same episode;
- **kill** the round's own session (`alissa tmux kill <name>`, never a sweep);
- **seed trust** for the hub the session started in — the hub root, `main/`
  (the reviewer's cwd) and the `REVIEW-<task>` checkout the review skill may
  create — into `~/.claude.json` and `$CLAUDE_CONFIG_DIR/.claude.json`, so the
  re-queued round does not meet the same prompt;
- one `wedged:first-run-dialog` line on the activity comment, and **re-queue
  the round in the same pass**, counted exactly as a dead session's respawn
  (`reenqueued`, the `stale_reenqueued` bucket, the same round number) — the
  respawn site logs that re-enqueue at INFO, so the episode is one WARNING.

A pane not parked on a gate — a thorough round running long, an expired
login, a usage limit, any *other* permission prompt — keeps the existing
*"not respawning over a live reviewer"* defer and its floored `stalled` ping,
unchanged; this classification deliberately covers only the dialog. So does a
pane that merely *mentions* a gate: this README, the CHANGELOG, `trust.py` and
issue #136 all quote its words, so a reviewer that cats or diffs them has them
on screen while at work — and it has printed something of its own below them
(a spinner, a tool call, its input prompt), which a gated session never does.
The words alone never kill a session. Dry-run classifies and logs but kills
nothing. Only the classification reaches the log: the pane capture itself
stays at DEBUG, for the reason the reaper gives about third-party terminal
content.

**Operator lever** for a pane found on the dialog by hand:
`alissa tmux tail <session>` (or `tmux capture-pane -p -t <session>`) to see
the prompt, then `tmux send-keys -t <session> Down Enter` to accept it in
place — or `alissa tmux kill <session>` and seed the hub's trust
(`projects["<hub>"].hasTrustDialogAccepted: true` for the hub root and
`<hub>/main` in both state files), and let the next poll's dead-session read
respawn the round.

### The prompt responder (a parked reviewer is answered within one poll)

The image's shell guard (docker README, *The shell guard, the waiting marker
and the prompt responder*) stops the KNOWN `rm` prompt from appearing. This
is the cure for whatever still appears (issue #138; devloop W2's design,
ported with one seat difference): a reviewer parked on a dialog reads ALIVE
forever — the stale-round probe correctly declines to respawn over a live
session, every poll (the sentinel's corpus records
`wedge-dialog:revloop:pr808-r10`) — and until 0.31.3 the only responder was
a human over `railway ssh` + `tmux send-keys`. The tmux server is LOCAL to
the daemon (same container, same user), it already lists the sessions every
poll, and it can act in seconds from a table — no SSH, no LLM in the loop.

Every poll, on the reaper's post-reap roster, for every ALIVE session of
this daemon's own grammar (its `review-<repo>-pr<n>-r<k>-<nonce>` spawns
and the review skill's hand-driven `review-pr-<n>` rounds; a foreign
session is never captured, let alone answered), a **waiting marker** left by
the container's `note-waiting.py` hook (`<waiting_dir>/<tmux session>.json`)
OR a session **quiet** past `prompt_quiet_seconds` triggers: capture the
last 40 pane lines over raw tmux → `prompts.classify` → `prompts.decide` →
act. A dialog is a question AND its options at the bottom of the pane with
only chrome below them; a pane that merely quotes a signature (this README,
a diff — and a reviewer reads diffs for a living) is not parked, a spinner
or "esc to interrupt" in the tail is working, and the bare input prompt is
idle. The account-level notices are held to the same bar in their own
shape: a banner is a line of its own at the **bottom** of the pane, its
signature anchored at the start of the line, never a `●` tool-call or `⎿`
tool-output row.

| kind | signature | policy |
| --- | --- | --- |
| `dangerous_rm` | `Dangerous rm operation on statically-unresolvable target: <path>` + `❯ 1. Yes` | **the seat difference:** target (globs stripped, `..` resolved, relative paths resolved against the checkout) inside the reviewer's OWN `<hub>/REVIEW-<task>` checkout → **accept** (Enter); anything else — `main/`, the hub, another round's checkout, a developer's `TASK-*` worktree, `/tmp`, an escape, an unresolvable target, a session whose checkout could not be named → **decline** (the numbered "No" + Enter, else Escape); the reviewer reads the refusal and adapts. The reason strings are devloop's verbatim (`target inside worktree`, `lane worktree unknown`) so the sentinel reads one vocabulary |
| `permission` | any other `Do you want to proceed?` | **decline** — bypass mode means a prompt here is an explicit ask-rule or a critical path; never auto-accepted |
| `trust` | the workspace-trust / bypass-permissions gate | **accept** only for a path under `/workspace` (read from the dialog's own body, never from scrollback), else decline; a gate that names no path (the bypass gate) declines |
| `resume_picker` | `Resume Session` | Escape |
| `login_expired`, `usage_limit`, `out_of_credits` | `Login expired · Please run /login`, `You've hit your weekly limit`, `You're out of usage credits` | **no keys** — one operator page per kind per 6 h (a `prompt-page:` ping, an inbox row on the session's PR) and a **hold on new review spawns** while the notice stands: every owed round defers `prompt-held` (`spawns held by the prompt responder — <kind> on <session>`), burning no round number and no attempt; live sessions keep running; the hold lifts on the first pass that no longer sees the notice and **in any case after 1 h on the same pane** (`prompts.ACCOUNT_HOLD_SECONDS`): the session is then killed and the stale-round re-entry re-confirms — a fresh pane showing the banner re-arms the hold, a working one proves the account is back |
| `unknown_dialog` | a parked dialog no signature knows | first sighting → wait one poll; the same pane again → Escape; still there after `prompt_kill_minutes` → kill |
| any | — | at most `prompt_max_answers` answers per session, then kill — a reviewer that keeps producing prompts is diverging, and the line says so |

Keys are an **allowlisted enum** — `Enter`, `Escape`, `1`, `2`, `3`,
`Down`, `Up` — and `Alissa.send_keys` refuses anything else before a process
is spawned: the responder presses a dialog's buttons and can never type into
a reviewer. Every keystroke answer is re-captured after 3 s; a pane that did
not change counts as unanswered (it still counts toward the cap).

The reviewer's own checkout is resolved from the marker's `cwd` (Claude
Code's tracked cwd, which follows the reviewer into the checkout it
created) — an observation, so a marker whose cwd is anywhere else (`main/`,
the spawn cwd, is the common case) settles it: **decline**; only a marker
with no cwd falls through — then the spawn row's task ref (the review skill
names the checkout `REVIEW-<task ref>`, deterministically — an assumption,
so it serves the containment of an *absolute* target only, never as the
base a relative target is resolved against), then the pane's current path;
when none names a `REVIEW-*` child of the hub the dangerous-rm rule
**declines**, because it cannot tell this round's checkout from another's.

**A kill never consumes a round.** The responder's kill (the ladder's last
rung, the answer cap, an expired account hold) is the session's own
`alissa tmux kill`, followed by aging the round's spawn row past the stale
window — the console's own retry-now lever — so the **next** pass's
stale-round probe reads the session gone and re-enqueues **the same round**
(`reenqueued`, the `stale_reenqueued` bucket). The cap counts verdicts
(`completed` substantive reviews), and a killed session submitted none, so
a reviewer killed by the ladder re-enters through the existing stale edge at
no cost to `round_cap`; pinned by `test_loop.py`.

Narration: every finding and action is ONE line on the PR's **Review-loop
activity** comment — `prompt-answered: dangerous_rm → accept (target inside
worktree) · target REVIEW-TASK-500/build · 14 s after it appeared` — and one
`escalation.prompt` loop event carrying `kind`, `action` and `session`,
never pane text beyond the matched signature line (secrets-scrubbed), paths
relative to the hub. The 3-line excerpt around the signature goes to DEBUG
only. `prompt_responder` = `on` (default) | `observe` (classify + narrate,
send nothing, kill nothing, page nobody) | `off` (reads no pane and clears
the sighting ladder, so the console's *Waiting on a prompt* panel empties
rather than freezing on the last thing an earlier mode saw); `--dry-run`
classifies and logs, sends nothing, and keeps its sighting ladder in memory
so a diagnostic pass never advances production's clock. The `prompt:` ping
rows of a session that has left the roster are dropped once per pass (the
act stays on the activity comment and was emitted as a loop event); every
other ping family is a dedupe key and is never pruned. The 40-minute stalled
comment now ends with what the responder classified the pane as (`working`
| `<kind>` | `unreadable` | `responder off`).

The console gains the same surface with bounded verbs (see *Reviewer
console*): `GET /api/pane?session=<name>` and `POST /action/answer
{session, verb}` with `verb` ∈ `accept | decline | escape`, refused with
`409 not_waiting` when the pane is not parked on a dialog and `409
not_answerable` for an account-level notice; `/api/state` lists `waiting:
[{session, kind, since, sightings, answers}]` and the inbox carries the
`prompt-page` rows. Scope, deliberately: the console reaches **any**
well-formed managed session — like `/action/kill`, the Sessions panel offers
Pane and Kill on every roster row — while the daemon's own responder
captures only sessions it can name as its reviewers; the console is the
operator acting, the responder acts unattended.

### Reaping finished reviewer sessions

Reviewers are one-shot per round (CR3), but a finished `claude` sits idle at its
prompt — the session is not *empty*, so `alissa tmux cleanup` (which only reaps
empty sessions after a long idle) never frees it, and slots pile up. Three things
prevent that:

- **Fast path — the reviewer self-kills.** Its directive's final action, once the
  round is fully closed, is `alissa tmux kill <its own session>`.
- **Backstop — the daemon reaps its own finished rounds.** On each poll it kills
  the session of any round whose verdict has already landed (round ≤ completed
  rounds), read off the spawn ledger, idempotently (a per-session `reaps`
  ledger), skipped in `--dry-run`. This covers the case where the reviewer
  forgets to self-kill.
- **Terminal-PR reaper — the daemon reaps rounds it never spawned.** The
  alissa-code-review procedures also spawn reviewers *by hand*
  (`review-pr-<n>`, `review-pr-<n>-r<k>`); no ledger knows them, and until
  0.16.2 nothing reaped them. Those are reaped once their **PR is merged or
  closed**, which ends every round on it without needing any round accounting.

`enqueue_reviewer` sets the reviewer queue's `respawn off`, so a kill (from either
path) can never trigger a respawn loop.

**What the sweep may touch.** Only sessions whose *name parses* as one of the two
reviewer shapes above — the worker container is shared with other lanes
(`develop-*`, `fix-*`, `maintain-*`, …) and a prefix is not a strong enough claim
of ownership to kill on. Names that do not parse are never even enumerated. For a
session with no ledger row the number in the name is resolved against the `repos`
allowlist: a name carrying a repo picks its entry, a bare `review-pr-<n>` is
probed across the allowlist and must hit **exactly one** PR — zero or several is
a guess, and the sweep spares rather than guesses. An empty allowlist can never
resolve a bare name at all. The probe is paid once per session name, not once per
poll (its answer, including "unresolvable", is cached for the session's lifetime).

**Known v1 limits of bare-name resolution.** The allowlist *bounds the search*; it
does not prove ownership, because a bare `review-pr-<n>` carries no repo. Two
consequences, both worth knowing before you widen `repos`:

- **Over-reap.** A session reviewing a PR in a repo that is *not* watched is
  reapable if exactly one watched repo happens to have a terminal PR of the same
  number. Requiring a unique hit bounds the blast radius; it does not remove it.
- **Under-reap, and this is the one you will hit.** Once two watched repos both
  have a PR `#n` — inevitable as a newer repo's numbering catches up with an
  older one's — every bare `review-pr-<n>` in the overlap resolves to two hits
  and is spared *forever*. The symptom is the reviewer-session count quietly
  ceasing to fall while the cap alarm keeps firing.

The durable fix is out of scope for the daemon: it needs the repo *in the session
name* (a skill-side change to `spawn-a-reviewer-session.md`) or a ledger row for
hand-spawned sessions. Sessions this daemon spawns are unaffected — they carry
both a repo and a ledger row.

**Guards, all of which must hold before anything is killed.**

| guard | why |
| --- | --- |
| the session is **idle** | a busy reviewer is never killed, *even on a merged PR* — scoped post-merge re-reviews of fold commits are an established pattern; busy is logged, not reaped |
| quiet for `reap_grace_seconds` | a claude session between turns also reports "idle"; the grace period leaves a just-merged PR's reviewer time to finish its close-out (CR6 envelope, task move) |
| terminal PR, for a ledger-less session | the name's `-r<k>` cannot tell a superseded round from an in-flight one, and an operator re-entry may still want the earlier context — superseded-round reaping on an *open* PR is out of scope |

Kills are always **per session** (`alissa tmux kill <name>`), never a server-wide
kill: the container is shared, and a test pins that no other kill verb exists
anywhere in the package. Reaps are logged with evidence (name, PR state, idle
duration) at `INFO`; a failed fetch or kill is logged and skipped, never fatal to
the walk. Per-session *holdout* lines are `debug` — they repeat every poll for the
whole life of a spared session, and the container runs at `INFO`, so they are not
the operator's channel; the cap alarm below is, and it carries each survivor's
spare reason inline.
Reaping is bookkeeping-only as far as the loop is concerned — rounds are counted
from CR6 verdict envelopes and the effective cap from the grants table, so a PR
whose earlier sessions were reaped decides exactly like one whose were not.

**When the sweep cannot keep up**, i.e. more than `reap_session_cap` reviewer
sessions are still live after a pass, the daemon logs page-worthy (`ERROR`) with
each surviving session and *why* it was spared. Deduped in-process on the set of
survivors, so a standing over-cap condition pages once per episode rather than
once per poll; it re-fires when the set changes, and clears when the count falls
back inside the cap. Each idle agent session holds hundreds of MB forever; the 2026-07-28
incident was this drift, past 10 GB, with every review session idle and its PR
long merged.

### The workspace janitor

A reviewer never deletes (CR6): it writes its scratch under its own checkout
and leaves it. Two kinds of folder pile up under every hub that way — a
round's `<hub>/main/.review-scratch-pr<N>-r<round>/` (the diff, the envelope,
payload files and often a `wt/` worktree off `.source` with its own
`node_modules`, 250–950 MB apiece) and the throwaway `<hub>/REVIEW-<task>`
checkout the review skill lets a reviewer create. On 2026-10-12 the Alissa
fleet's shared volume was 76% full with 169 scratch folders (27 GB) and ~5 GB
of `REVIEW-*` checkouts. On 2026-10-18 it hit 100%: 121 `REVIEW-*` checkouts
(0.6–1.2 GB each) sat INSIDE `<hub>/main/`, where a reviewer's bare
`git worktree add REVIEW-<task>` from its start directory lands, and the
janitor of the day looked only beside `main/` (issue #177). The reviewer
rule now says the checkout goes beside `main/` (`git worktree add
../REVIEW-<review task ref> <head>`), and the janitor reaps both places.

The janitor (`janitor.py`, on by default) runs at the end of a pass, every
`janitor_interval_minutes` (default 10; `0` = every pass):

- **Hubs** are the workspace root's direct children that hold a `.source`
  directory — read off the disk, so a hub whose repo left the allowlist is
  still swept.
- **Only the default layout is swept.** The janitor reads hubs at
  `<root>/<repo>` and the session cwd at `<hub>/main`, so under any
  `hub_template` other than `{root}/{repo}/main` (e.g.
  `{root}/{owner}-{repo}/main`, `{root}/{owner}/{repo}/main`) it removes and
  prunes nothing — a hub named another way would not be held by its live
  rounds — and logs **one WARNING per process** naming the template. The
  disk-usage WARNING below still fires.
- **Candidates** are only `<hub>/main/.review-scratch-*`, `<hub>/REVIEW-*`
  and `<hub>/main/REVIEW-*` directories, direct children, never symlinks.
  Nothing else under a hub (`main/`'s own files and `node_modules`, `.source`,
  task worktrees, an operator's clone) is ever considered. A `REVIEW-*`
  checkout that is a linked git worktree (its `.git` is a file) is removed
  with `git worktree remove --force` in the hub's `.source`, so its record
  goes with it; when git refuses (another repository's worktree, a locked
  one) the folder is removed directly and the prune below drops the record.
- **Removed** when the folder's age — the newest mtime of the folder and its
  direct children — is past `janitor_grace_minutes` (default 1440, a day) and
  nothing **holds** it. A PR is held by a live reviewer session (the roster;
  the session's spawn row names its repo, PR and review task, and a
  skill-shaped `review-pr-<n>` with no row holds PR `<n>` in every hub) or by
  an open ledger round (a verdict post still owed, or an unreaped spawn
  younger than the 10-minute spawn window, while its session may not be
  listed yet). **A round holds only while it is really open** (issue #249):
  past the spawn window, a spawn row whose session is absent from the live
  roster and that owes no verdict post holds nothing, with or without a
  `reaps` row — the live list is the authority, and only the reap sweep's own
  kill writes a `reaps` row, so a session that ended by itself used to hold
  its folders for the whole 90-minute stale-round window, past a 60-minute
  grace, and the finished-review rule below never fired. The stale-round
  window keeps its meaning for round accounting. Holds are **per folder,
  never per hub** (issue #232): a held PR keeps every one of its scratch
  folders, its review task's `REVIEW-<task>` checkout (in either place, a
  `-r<k>` suffix allowed), its own `REVIEW-pr<N>` folder, and the folder its
  spawn row recorded. A round with no review task (a CR2 round) is spawned
  with a folder of its own, `<hub>/REVIEW-pr<N>`, which the daemon makes,
  names in the directive and the spawn log line, and records on the round's
  ledger row with its spawn time; such a round holds that folder and nothing
  else in its hub. A folder no live round names is protected only by the
  grace. If the roster cannot be listed the removal half is skipped that
  interval.
- **A finished review needs no grace** (studio issue #4761). A folder that
  nothing holds and that is still inside the grace is removed on the next
  sweep when its PR is **merged or closed** on GitHub. The janitor finds the
  PR through the ledger only: the spawn row that recorded the folder, the
  PR number in a `REVIEW-pr<N>` or `.review-scratch-pr<N>-*` name (with the
  hub's repo taken from its spawn rows), or the review task in a
  `REVIEW-<task>[-r<k>]` name (from a spawn row or the CR2 review-task
  cache). A folder it cannot tie to exactly one PR keeps the grace, and so
  does the folder of an open PR between rounds. Each PR's state is read once
  per sweep through the daemon's own GitHub client, so the reads share the
  poller's hourly budget. A sweep reads at most 30 PR states, and after a
  failed read (throttling, for example) it reads no more until the next
  sweep. These removals share the per-sweep bound below.
- **Under disk pressure the grace shrinks.** When the workspace volume is at
  or above `janitor_warn_pct` as a sweep starts, the grace drops to
  `janitor_pressure_grace_minutes` (default 120 — past the 90-minute
  stale-round window). Candidates are taken **oldest first** across every hub,
  and before each removal only the shorter grace allows, the volume is read
  again: the sweep stops shrinking the grace the moment it is back under the
  line, or when nothing unheld is left. Held folders are never removed, and
  folders past the normal grace go as always. A dry run reports every folder
  the shorter grace would allow.
- **At the critical line every grace is off** (issue #253). When the volume
  is at or above `janitor_critical_pct` (default 92) the sweep runs on that
  pass instead of waiting for the interval, and removes every folder no live
  round holds, oldest first, whatever its age, re-reading the volume before
  each such removal and stopping once it is back under the line. One WARNING
  gives the count and the bytes. A critical sweep that frees nothing waits for
  the interval before the next. While the volume stays at or above the line
  no round is spawned: the round stays owed (stage `drained`), with one
  WARNING per pass. A ledger write that fails there (`database or disk is
  full`) raises the `ledger-unwritable` Needs-you row at once, with an ERROR
  of its own (`a write failed mid-pass … this pass was not skipped`) — not
  the gate's "skipping this pass entirely", and never counted twice when the
  gate already refused the pass (issue #255). The recovery line counts such
  failures apart from skipped passes.
- **Every sweep counts its PR-state questions**: the line ends with how many
  folders were asked about (and how many could not be tied to one PR, or were
  past the read cap) and how the reads answered — open, merged, closed,
  failed. Repos compare case-insensitively, as GitHub's names do.
- **One sweep is bounded** to 25 removals and 120 seconds, checked before
  each removal. Unheld stale folders past the bound are **deferred** to the
  next interval, so a large backlog drains over several sweeps instead of
  stalling one pass; every hub scanned is still pruned.
- **Then** `git worktree prune` runs in each hub's `.source` as the daemon's
  own user, dropping the records of the `wt/` worktrees and checkouts just
  removed.
- **One INFO line per sweep**: `janitor: removed N folder(s), freed X across H
  hub(s) (F finished review, P past grace); K held by a live round (B), …
  inside the grace, … failed, … deferred to the next interval; per hub: <hub>
  F finished review, P past grace, L critical floor, K held; …; <hub>:
  <reason> = <size>, …; N folder(s) asked about (U unattributed, C over the
  read cap); R PR read(s): o open, m merged, c closed, f failed`.
  `finished review` counts the
  removals of merged or closed PRs' folders inside the grace. `past grace`
  counts the rest, including the pressure grace's. `critical floor` appears
  in a hub's tail only when the critical line removed something there.
  `held` counts every
  folder a round holds, inside the grace or past it (issue #249 — a held
  folder inside the grace used to be counted as `inside the grace`, which
  hid a hold that outlived its round). The per-hub tail lists
  each hub that reclaimed or held anything; the held-bytes tail after it
  (largest first) is absent when nothing is held. The last tail is always
  present: it counts the folders whose PR the sweep asked about and this
  sweep's PR-state reads by answer (each read that could not be answered is
  a DEBUG line naming the PR). When the
  workspace volume is at or above `janitor_warn_pct` (default 70, below the
  hosting alert at 75%; `0` = never)
  the sweep also logs **one WARNING** with the percentage, and an INFO line
  saying the grace dropped and how many folders went only under it.
- **Sustained pressure is a loop event.** Once three sweeps in a row at or
  above the line have freed nothing (issue #232), one `volume-pressure:`
  ledger row is recorded, which the loop-events emitter sends as
  **`janitor.volume_pressure`** (no repo, no PR; `data: { usedPct, warnPct,
  freedBytes, foldersLeft, heldBytes, held }`, `foldersLeft`, `heldBytes` and
  `held` null when the sweep could not run, `held` the largest held reasons
  as `[{reason, bytes}]`; deduped on the episode's start second) — so the
  operator surface sees a full volume, not only a log line. One event per
  episode: the first reading back under the line closes it, and the next
  crossing opens a new one. The episode is held in memory, so a restart
  while still over the line reports a new episode. A dry run records nothing
  and logs `[dry-run] janitor: would record volume-pressure:…`.
- **`--dry-run` removes and prunes nothing**: it logs each folder it would
  remove (`[dry-run] janitor would remove <path> (<size>, <age>)`) and a
  `[dry-run] janitor: would remove N folder(s)` summary, under the same
  per-sweep bound (and with the same deferred count).

The volume's used percentage also rides on every fleet-vitals snapshot as
`diskUsedPct` (see *Fleet vitals*). Two conditions reach the operator's
**Needs-you** as rows of the snapshot's `inbox` (issue #232), sent on every
push while they hold: `volume-low` when the workspace volume has less than
2 GiB free, and `ledger-unwritable` while the ledger refuses passes. The
ledger-unwritable condition logs at ERROR from its first pass, and a refused
pass still pushes the vitals and runs the janitor — the one part of a pass
that frees space — before it is skipped.

### Spawn back-pressure: `max_concurrent_sessions`

Nothing used to bound how many reviewer sessions ran at once. `round_cap` bounds
*rounds per PR*; `reap_session_cap` is an alarm the daemon logs and cannot act
on. So a merge wave spawned one interactive agent per PR, simultaneously, against
a fixed container: on 2026-07-29 the 18:45–19:00Z burst pegged the deployment's
2 vCPU ceiling with 4+ concurrent reviewers plus the poll loop. Throttled
sessions review *slower*, hold their round slots longer, and widen the very burst
that is starving them.

The gate closes that. Immediately before spawning — past every branch that
decides whether a round is owed — the daemon counts the live sessions matching
**its own grammar** and, at or above `max_concurrent_sessions`, defers:

- **Deferral is not failure.** No spawn-ledger row is written, so the round
  number is untouched (the next poll computes the same one), no attempt is
  spent, and the stale-round probe cannot see the round at all — a round can sit
  gated for hours without ever being "in flight 90 minutes". Nothing is posted:
  no PR comment, no operator page, no escalation.
- **Oldest waiter first.** `review_requests` is a `search/issues` query sorted by
  *relevance* and not stable between calls, so the walk is re-ordered: everything
  already deferred goes first, in the order it was first deferred, then everything
  else in the search's own order. A round that has waited two passes takes the
  next free slot ahead of one that has waited none. The queue is in memory — it
  is a fairness order, not a decision the daemon must remember, and a restart
  costs it one pass of ordering and nothing else.
- **Own grammar only.** Both shapes count: this daemon's
  `review-<repo>-pr<n>-r<k>-<nonce>` spawns *and* the skill's hand-spawned
  `review-pr-<n>` — they burn the same CPU, and a gate blind to them would let a
  hand-driven round and a daemon round each think it held the last slot. Other
  lanes' sessions in the shared container are invisible, exactly as they are to
  the reaper.
- **One line per pass**, at `INFO`, summarizing every deferral
  (`spawn gate: 2 round(s) deferred — 4/4 reviewer sessions live …`),
  streak-limited like the poll firewall. A queue that keeps *moving* never
  escalates however long it holds: a full container handing out freed slots is
  the gate working, and paging on it would make normal load look like a leak.
- **A gate that spawns nothing does escalate.** Deferrals across consecutive
  passes with **no spawn at all**, for longer than the 30-minute
  `POLL_ESCALATE_SECONDS` window, switch the line to `WARNING` naming how long
  nothing has started. That is a different subject from a deferred round (which
  still pages nobody): it is a review outage, and the reap alarm can miss it
  entirely — a **busy** session is never reaped whatever its PR's state, a
  hand-spawned `review-pr-<n>` on an **open** PR is outside the reaper's scope
  by design, and an undecidable session is spared every poll. Four such sessions
  against the shipped defaults is a permanently shut gate under a silent alarm
  (`reap_session_cap` 6 > 4), and the gated rounds write no ledger row, so the
  stale-round probe cannot see them either. Any single spawn clears it.
- **Alarm coherence.** `Config.build` refuses a config whose `reap_session_cap`
  sits below `max_concurrent_sessions` — an alarm under the limit pages on
  healthy load. **Upgrade note:** a config that already sets `reap_session_cap`
  below `4` now fails to load; lower `max_concurrent_sessions` with it.
- **Failure mode: open.** If `alissa tmux ls` cannot be read the spawn proceeds,
  logged once per pass. That list is also the reaper's only input, so a CLI that
  cannot answer it means nothing is being reaped either — refusing every spawn
  would turn one broken subprocess into a review outage with the container idle.

The gate bounds what the *daemon* starts. Hand-spawned sessions can still push
the live count past `reap_session_cap`, and that is exactly when the alarm should
fire.

### Bounding the task-list read

`alissa task list` is the widest query this daemon issues — the calling actor's
entire live task corpus, sponsor-union scoped, several hundred rows — and it is
the *only* way to FIND a review task, because the mapping is by title. Between
2026-08-12 and 08-16 this loop was the largest single contributor to the Alissa
deployment's top database-I/O endpoint. Four mechanisms bound it, innermost
first:

| mechanism | what it removes |
| --- | --- |
| the PR → review-task **mapping** (`review_tasks`) | the fetch, for every PR whose review task is known: the task is read back by ref instead |
| the per-pass **memo** | duplicate fetches inside one pass — every PR that misses the cache shares one list |
| the **negative cache** (`review_task_misses`) | the fetch, for a PR that has *no* review task, for `review_task_miss_ttl_polls` polls |
| the **narrowed call** | rows and columns on the wire, wherever the installed CLI can filter server-side |

The negative cache is the one that closed the hole. The mapping table can only
remember an answer that exists, so a PR with no review task — a third-party PR,
or one whose task was validated or retitled — missed every pass and re-fetched
the whole corpus for the same answer, 1,440 times a day at a 60-second poll,
indefinitely. Now a search that *completes and finds nothing* is recorded, and
the next `review_task_miss_ttl_polls` polls of that PR skip the fetch and answer
from the ledger.

What that trades is latency, not correctness:

- a review task created mid-window is picked up at the **re-arm**, not the next
  poll (10 polls ≈ 10 minutes at the default cadence);
- recording a mapping clears the negative row immediately, so the two can never
  both speak for one PR;
- only a search that **ran** may record one — a search that raised propagates,
  and the pass turns it into that PR's `skipped` decision as before;
- a ledger that cannot record or spend the answer suppresses **nothing**: the
  daemon searches every pass, exactly as it did before the table existed. A
  suppression is granted only when the countdown's decrement actually persisted,
  which is what keeps a volume that flips read-only from answering "no review
  task" forever;
- `alissa-revloop --pr OWNER/REPO#N` re-arms the PR before deciding, so the
  one-shot diagnostic always reports what a search finds.

The **narrowing** is probe-gated. At boot the daemon reads `alissa task list
--help` and sends only what that output advertises as an option — an issue's (or
a docs page's) claim about a flag is not evidence, and a non-zero `alissa` exit
becomes a skipped review, not a slower one. Of the four narrowings below, the
CLI installed on 2026-08-28 offers `--self` and `--bow` — and still reports
itself as version `0.1.0`, the same string it reported on 08-16 when it offered
neither `--bow` nor `--digest`. So `alissa --version` is not a capability signal
for this CLI, and the help output is re-read rather than remembered. Both of the
flags it does offer are opt-in per deployment, so a deployment that sets neither
key still makes exactly the call the daemon always made:

- **status filter** — sent as exactly the daemon's own open-status set, so it
  cannot change which task resolves; adopted automatically when the CLI grows a
  `--status`. That set holds only *canonical* Alissa statuses, because the CLI
  validates `--status` against exactly the seven of them (`draft`, `committed`,
  `in_progress`, `blocked`, `pending_validation`, `validated`, `cancelled`) and
  refuses the whole call over one unknown value — losing the digest view and
  `--self` with it. So a non-canonical status in the open set drops the status
  filter rather than being sent: wide but complete, the direction everything
  else on this path degrades in;
- **`--view digest`** — a lean projection of each row; the daemon keeps only
  `taskNumber`/`title`/`status`, so it is adopted automatically too, with no key.
  (0.1.0 does ship a boolean `--digest` spelling of the same projection. The
  probe looks for `--view`, so that spelling is not adopted today — a narrowing
  question, not a correctness one, and untouched here.)
- **`--self`** — off unless `task_list_self_scope` says otherwise. On the live
  fleet corpus it removes 4% of the payload, and 3 of the 371 review tasks in
  that corpus are among the rows it removes: they are owned by another actor, not
  by the agent actor whose sessions write the rest. A review task the list cannot
  see is a round the daemon cannot count. Turn it on only where every review task
  is created by this daemon's own reviewer sessions.
- **`--bow <id>`** — off unless `task_list_bow_id` names a body of work. The only
  one of the four that changes the **candidate set** rather than filtering it, and
  the only one worth more than bytes: candidates come from that BOW's junction
  rows, which carry a denormalized status, so a non-matching row never costs a
  task-document read — and a BOW-scoped query's cache is invalidated only by
  writes *inside* that BOW, so the operator's unrelated task churn stops
  re-billing every 30-second poll. It does **not** compose the way the other
  three do — see below.

A narrowed call that fails, or that answers with an *empty* corpus, is retried
once unnarrowed — both are how a CLI that advertises a flag its API does not
serve would present, and either would otherwise read as "this actor has no review
tasks". A **failure** then drops the narrowing for the rest of the process. An
**empty answer** drops it too, *except* when the call was BOW-scoped: there only
`--bow` is dropped and the other three are kept, because an empty answer is a
legitimate result for a flag that replaces the corpus rather than filtering it —
see *Naming the review BOW* below for the whole of that carve-out.

#### What `--bow` actually does to the other flags

Measured against the installed CLI on **2026-08-28**, because the wire semantics
are the CLI's and not this daemon's, and the docs previously asserted the
convenient reading of them:

- **It replaces the actor's corpus; it does not intersect it.** Across five real
  bodies of work, *no* BOW-scoped answer was a subset of the plain 1335-row one,
  and every row outside it was non-terminal. So a BOW-scoped list can surface
  tasks the actor's own involvement index does not contain.
- **`--self` is ignored under `--bow`.** `--bow X --self` returns exactly what
  `--bow X` returns. A deployment running `task_list_self_scope` *and* a BOW gets
  the body of work's whole membership, actor-owned or not — **wider** than
  `--self`, never narrower.
- **`--include-terminal` is ignored too.** A BOW holding 52 tasks, 17 of them
  `validated`, answers 35 rows either way: the default non-terminal filter is
  applied server-side, but the flag that lifts it is not.
- **`--digest` / `--view` still applies** — it is a projection, not a filter.
- **`--status` could not be probed**, because the installed CLI has none. On the
  `--include-terminal` evidence, do not assume it composes.

None of that is a correctness risk, which is why the flags are still sent: a
filter the server ignores makes the answer *wider*, the daemon's own `is_open`
predicate still runs client-side, and the argv is one the CLI accepts. It costs
bytes, not reviews. Treat the list as a **dated snapshot rather than a
contract** — this CLI has now grown flags twice without moving off version
`0.1.0`.

#### Naming the review BOW

`task_list_bow_id` is opt-in per deployment, and the reason is sharper than the
one behind `--self`: every other narrowing on this page trades **wire bytes**,
while this one trades **visibility**. A review task that is not attached to the
configured BOW is invisible to the daemon — and what that costs depends on
`on_missing_review_task`, so it is worth being exact:

- `skip` — the PR is passed over: a genuinely **missed** round;
- `spawn_anyway` (the **default**) and `warn_and_spawn` — the round is spawned
  **untethered from its task**. The reviewer session has no task to hydrate and
  nowhere to record its verdict envelope; the second mode at least logs loudly.

Round *counting* survives either way — `completed` is derived from the PR's own
review records, not from the task — so the CR9 cap still holds.

Nothing creates review tasks into a BOW until the operator's review protocol says
to (upstream studio `TASK-703031741` gives `create_downstream_task` a create-time
`bodyOfWorkId`), so a deployment that sets this key before that is true lists an
empty corpus.

The id itself has a contract, and two ways to get it wrong:

- it must be the **Convex `_id`** of the BOW review tasks are created into. A
  BOW's `_id` is **not** its `mirrorInstanceId`, and passing the latter is a
  well-formed id that resolves to nothing;
- it must **not** be a repo's `autodev:` feed BOW. That one carries the *issue*
  feed, not this daemon's review tasks, so it lists rows and still finds none.

Both mistakes present identically — an empty answer — and both are caught rather
than believed: an empty *narrowed* corpus is never taken at face value, so the
call is retried plain and the daemon degrades to seeing every review task, not
none. That is a safety net for a mistyped id, not a licence to guess one.

**A BOW that is merely empty costs the BOW narrowing until the next restart, and
that is deliberate.** A wrong id and a correct-but-empty BOW are indistinguishable
— a swap has no smaller answer to compare against — so the first poll pass that
gets an empty BOW answer drops `--bow` for the life of the process. The other
three narrowings are **kept**: they filter the same corpus, so an empty answer
from them really is anomalous, while for `--bow` it is a legitimate answer, and
condemning them on that evidence would drop the whole optimization on precisely
the state a rollout starts in. Holding the BOW instead would mean paying two list
calls every pass, for ever, on a typo. So: set the key *after* the review
protocol starts attaching tasks, and if you set it earlier, restart the daemon
once the body of work is populated. The warning in the log says so at the time.

Three layers set it, later winning over earlier: the config file, the
`--task-list-bow` flag, and the environment variable `ALISSA_REVIEW_TASK_BOW`.
It is the only key with that third layer, and the reason is `alissa-pr-review`:
the implementer-side driver lists tasks too, and it runs in a task worktree with
neither the daemon's config file nor its argv, so the variable is the only
channel that reaches both call sites. An **empty** variable means unset — it does
not blank an id the file or the flag already set.

### Poll snapshots (console exhaust)

Every poll pass persists one row to a `poll_snapshots` table in the same SQLite
state DB — a self-contained record of what that pass *observed*, so the
console sidecar below can render live daemon state without spending any GitHub API
budget of its own (the UI-1 pattern ported from the devloop). Each row carries
the timestamp, the pass duration in ms, the candidate count, the decision-summary
counts (`spawned`, `stale_reenqueued`, `in_flight`, `deferred`, `queued`,
`converged`, `capped`, `escalated`, `skipped`) and the reap count, plus a JSON
column of the pass's per-item stages (PR slug and number, round, session name,
current stage, reason, task ref). It is built entirely from the per-PR decisions
already in hand — **no extra GitHub calls** — and the table is self-bounding:
the newest 1,000 rows are kept and older ones pruned on every write.

A snapshot **observes** a pass; it is not an action the daemon takes, so it is
written in `--dry-run` too (where the counts and stages reflect what *would* have
happened, and the reap count is `0`). `State.read_snapshots()` is the reader the
console consumes — newest first, with the `stages` JSON decoded back to a
list. Nothing in the decision logic reads a snapshot, so persisting it can never
change which reviewers spawn.

### Loop telemetry (Studio ingest)

With `loop_events_enabled` on, the end of every poll pass derives **loop
events** from the local ledger and pushes them to the Alissa API's
`POST /v1/loop-events` (`seat: "revloop"`) — the Factory console's source for
rounds-to-approve, verdict mix, cap-outs and holds over time. One batch per
pass, split at the ingest cap of 200; authenticated with the same
`ALISSA_API_TOKEN` the `alissa` CLI reads (the CLI itself has no loop-events
command, so this is the package's one direct REST write — `alissa_client.py`).

The kinds, each carrying the **ledger's** timestamp as `at` and a dedupe key
built from the ledger's own keys:

| kind | ledger source | payload |
| --- | --- | --- |
| `round.spawned` | `spawns` | `session`, `round`, `data.headSha`, `data.taskRef` |
| `round.verdict` | **every verdict of record** (issue #155): the `round-verdict:` ping the loop records once per (PR, round) — on the daemon's native fallback post, or on the first pass that sees a round the reviewer SESSION closed with its own review (a search-independent sweep off the spawn ledger, since that review drops the PR out of the review-requested search) — joined with `verdict_posts` once `posted_at` is set | `round`; always the six keys `data.verdict` (`approve` \| `request_changes`, or `comment` for a native approve the CI gate downgraded to one — the word GitHub holds), `data.headSha`, `data.readiness` (`auto` \| `operator`; null on a `request_changes` or a gate-downgraded approve), `data.readinessClass` (the class token, `unclassed` on an `operator` that names none, null otherwise), `data.contractVersion` (the envelope's `Contract: v<n>`; null when it records none) and `data.taskRef` (the review task) — null where the ledger does not know one. A native post adds `data.reviewUrl`, `data.attempts` and `data.checksHeldMs` when the round was held. One event per `(repo, pr, round, head)`. The readiness is what the approve carries: the session's envelope mapped through the same fail-closed rule as the native trailer, so an approve whose envelope names no readiness reads `operator` / `unclassed`. **Coverage bound**: rounds closed before 0.31.10 ran are not backfilled — the ledger never recorded them |
| `round.abandoned` | `verdict_posts` once `abandoned_at` is set | `round`, `reason` (= `last_error`), `data.headSha`. Only the daemon's own fallback post can be abandoned, so a fleet whose sessions post every review emits none |
| `round.capped` | `escalations` (CR9 cap-outs) | `round` (the newest spawn **at or before** `escalated_at` — the round in flight when the cap was recorded; omitted when no spawn row qualifies), `data.headSha` |
| `stability.hold` | `stability:` pings, enriched from `stability_notices` | `data.headSha`, `data.rcRounds`, `data.grantsSeen` |
| `stalled` | `stalled:<session>` pings | `session` |
| `checks.held` | `checks-unsettled:` pings **and** `spawn_checks_holds` | `round`, `data.headSha`, `data.gate` (`verdict` \| `spawn`) |
| `escalation.prompt` | `prompt:<kind>:<verb>@<session>#<seq>` pings | `session`, `data.kind`, `data.action`, `data.session`, `data.ledgerKind`, `reason` (`<kind> → <verb>`) — one per responder act, never pane text |
| `escalation.prompt_page` | `prompt-page:<kind>@<session>#<bucket>` pings | `session`, `data.kind`, `data.action` = `page` — one per account-level kind per 6 h |
| `grant` | `grants` (operator re-entry acks) | `data.author`, `data.rounds` |
| `reap` | `reaps` | `session` |

**Plan rounds** (issue #148) are marked, not a kind of their own: when the
plan-lint gate first sees round `<n>` of a plan PR it records one
`plan-round:<n>` ping, and every `round.spawned`, `round.verdict`,
`round.abandoned`, `round.capped` and `checks.held` event of that (repo, PR,
round) carries `data.kind: "plan"`. A code round carries no `kind`, so its
payloads and dedupe keys are unchanged.

**What the PR serves** (issue #165): the same five round kinds also carry
the top-level correlates `issueNumber` and `taskNumber`, so Studio can link
a review to its issue and task. When the daemon spawns a round it reads the
PR body once onto that round's `spawns` row: `issueNumber` is the issue the
body **closes** in the PR's own repo — a closing keyword before `#<n>`,
`<owner>/<repo>#<n>` or the issue's URL; a bare mention, a close in another
repo, or two different same-repo closes yield none — and `taskNumber` is the
origin task the body names (`Origin task: TASK-<n>`, the line devloop
writes; an `Alissa-Task:` trailer is read first, as for the spawn's
`--task`). An event takes both from its own round's spawn row, else from the
PR's newest one (a pre-spawn `checks.held`). Each is **omitted** when
unknown, never null, so a PR whose body names neither — and every round
spawned before 0.31.14 — keeps its payload byte for byte.

**Best-effort, never fatal, no retry queue.** A failed push is one WARN and the
pass completes. The emitter keeps an in-memory watermark of the newest ledger
stamp it sent: a failure leaves it put, so the next pass re-derives and
re-sends, and the deterministic dedupe keys make the overlap land as silent
server-side duplicates (the ingest is idempotent on `(user, dedupeKey)`). A
daemon restart resets the watermark, so the first enabled pass re-sends the
whole ledger — that is the **backfill**, batched and deduped, not a bug. No
events are pushed in `--dry-run` (an outbound POST is an act), and none are
derived from vitals.

### Fleet vitals (Studio ingest)

The Factory's `/fleet` screen **pulls** each daemon console's `/api/state`
over private networking with passcodes held on the hosted Factory — which is
per-deployment by construction, so a self-run revloop with no
`FACTORY_REVLOOP_URL` on the Factory side renders `not_configured`. With
`fleet_vitals_enabled` on, the daemon **pushes** instead: at the end of every
completed poll pass, **after** the loop-events push, it POSTs one snapshot of
its live state to the Alissa API's `POST /v1/loop/fleet-vitals`
(`seat: "revloop"`, `schemaVersion: 1`). Studio keeps only the **latest**
snapshot per user×seat, and the Factory renders it whenever it has no console
URL for the seat — so the revloop card shows live sessions with their rounds
and the operator inbox with `ALISSA_UI_ENABLED` unset and no inbound network
path at all. Same client, same `ALISSA_API_TOKEN`, same `alissa_endpoint` as
loop events; no new secret.

The snapshot is built **in-process from the same builders the reviewer
console uses** (`webui/sources.py` and `webui/sysinfo.py`), so the card and
the console can never disagree, and the console sidecar need not be running:

| snapshot field | source |
| --- | --- |
| `heartbeatAt` / `asOf` | the completion time of the pass that produced it / the build time |
| `pollIntervalS` | `poll_interval` |
| `version` / `drift` | the running version, and the newer PyPI version when the console's drift read says *behind* (else `null`) |
| `pollDurationsMs` | the last 60 pass durations from `poll_snapshots`, oldest first |
| `sessions` / `sessionList` | the `alissa tmux ls` roster: `{live, managed}` counts and up to 50 rows `{name, edge: "review", repo, number, round, attempt: null, ageS, cpu, rssBytes, live, managed, url}`. The PR and round come from the spawn ledger, or from the session **name** (`review-<repo>-pr<n>-r<k>-…`) when no ledger row pairs it. **Both are `null` when the roster cannot be listed** — never `{0, 0}` for "could not list" |
| `rate` | the console's **cached** `gh api rate_limit` read (60 s), run under the reviewer identity's credential (the token `reviewer_token_env` names, never the container's `GH_TOKEN`) — never an extra call per pass. Beside `remaining`/`limit`/`resetAt` it carries `used` (the same read's) and `login`, the reviewer login the boot identity check asserted; the console's out-of-pass push sends `login: null` |
| `ghCallsLastHour` | every `gh` call the daemon's GitHub client placed in the last 60 minutes — a rolling in-memory window, so a restart starts at 0; the free `rate_limit` read is not one of them. `null` on the console's push. A Studio whose strict schema refuses `ghCallsLastHour`, `rate.used` or `rate.login` gets the `idle`/`config` treatment for all three together: resent without them, offered again after an hour |
| `memory` | the cgroup v2 split — `residentBytes`, `reclaimableBytes`, `limitBytes` (`memory.max`) — or `null` off a host without cgroup v2 |
| `queueDepth` | owed rounds waiting on the spawn gate (`max_concurrent_sessions`) at the end of the pass |
| `inbox` | the console's **live** inbox (cap-outs, stalled episodes, stability holds), newest first, ≤ 50: `{kind, subject, repo, number, isPr: true, ageS, url, lever}` |
| `kpis` | `null` (orcloop-only) |
| `diskUsedPct` | the workspace volume's used percent (one `statvfs` of the workspace root, to a tenth), or `null` when it cannot be read. A Studio whose strict schema predates it gets the `idle`/`config` treatment: resent without it, offered again after an hour |
| `probes` | the **boot probe** block (issue #212, fleet-upgrade-safety §2.2): `{version, at, results: [{id: "R1", state, detail}]}`. R1 — *a review can be requested* — runs **once per boot**, on the first completed pass, and rides on every post until the next boot: the review edge's own review-requested search (any answer, an empty one included, passes; a 401/403 is `failed` with the status quoted), the reviewer token's `pull` on the first fed repo (or the first requested repo in static every-repo mode), and the spawn preconditions — `claude --version`, `claude auth status`, a temporary file created and removed in that repo's worktree hub, tmux `start-server ; list-sessions` on the reviewers' socket. No fed repo is `not_applicable`, never `ok`. `state` is `ok`, `failed` or `not_applicable`; `detail` is one scrubbed line ≤ 300 chars. Read-only: no review, comment, issue, PR, branch, label, task or session is written. Left out of the console's push; a Studio whose strict schema predates it gets the `idle`/`config` treatment |

The API is **strict** (unknown keys are refused, lists cap at 50, the body at
64 KB), so the builder emits only the contract's keys and trims `sessionList`
and `inbox` until the body fits before sending.

**Best-effort, never fatal, no retry queue.** A failed push is **one WARNING**
per pass naming the status and error, and the pass completes — the API keeps
only the latest snapshot, so the next pass's push *is* the retry. A
`403 not_activated` (the token's user has not activated the loop app) warns
**once per boot** with the activate URL and logs at DEBUG after; the pass
after activation lands on its own. In `--dry-run` the snapshot is still built
and described (`[dry-run] would push fleet vitals (…)`) but nothing is sent.
Every pass ends with a one-line `poll summary: … vitals: pushed|skipped|failed`
(`skipped` = disabled or dry-run). Unset, no request is ever made.

## Reviewer console (`alissa-revloop-ui`)

A second console script ships in the same distribution: a **stdlib-only operator
dashboard sidecar** that renders live reviewer-daemon state and offers two
actions. It runs as its own process alongside the daemon and shares nothing but
the daemon's own local exhaust — so it spends **zero** GitHub API budget of its
own beyond two cached checks. (Ported from the devloop's worker console and
adapted to reviewer semantics; the two are deliberate copies, not a shared
package — a shared-webui refactor is a separate lane.)

```sh
export ALISSA_UI_PASSCODE='…'          # required — no passcode, no boot (fail-closed)
alissa-revloop-ui --workspace-root /path/to/workspace   # serves 127.0.0.1:8788
```

- **Read-only, and it says so when there is nothing to read.** Reads open the
  ledger through sqlite's `mode=ro`, so the console can never create or migrate
  the daemon's `state.db`; a workspace that has never run the daemon renders a
  banner naming the path instead of an empty dashboard that looks like an idle
  daemon (`--workspace-root` defaults to the cwd, so that is the easy mistake).
- **Data, no polling of GitHub.** Every panel reads the daemon's `poll_snapshots`
  table (the per-pass exhaust — pipeline board, sparklines, review-queue depth),
  the spawn ledger (which session is on which PR round), the escalation table and
  the ping ledger (the operator inbox), all read-only; plus local
  `alissa tmux ls` + a `/proc` walk of each session's pane PID for CPU%/RSS. The
  only network calls are `gh api rate_limit` (60s cache) and the PyPI version
  JSON (10m cache, for the running-vs-latest drift chip).
- **Reviewer semantics.** The pipeline board is PR-centric — PR ref → **round k
  of the cap** → session → stage (`spawned` / `in-flight` / `deferred` /
  `queued` / `checks-held` / `stale-re-enqueued` / `converged` / `capped` /
  `escalated` / `skipped`). The
  inbox pages the four things the daemon pages a human about: CR9 **cap-outs**
  (from `escalations`), **stalled** deferral episodes, **stability holds** and
  the prompt responder's **account pages** (`prompt-page`; all three from
  `pings`, under their own kind prefixes), all linking to the PR.
  There is no worker-tasks panel — reviewers create no tasks — and no
  maintenance edge.
- **Settled pages are filed away, not deleted.** `escalations` and `pings` are
  dedupe key stores the daemon must keep, so they are never pruned — and an
  inbox bounded only by row count therefore fills with pages whose PR merged
  days ago, until an operator learns to skim past it and misses the live rows
  too. The console splits them at read time, from the daemon's own exhaust and
  still without a single GitHub call: a page is **live** while its PR is in the
  newest poll snapshot's items, and **settled** once that pass no longer lists
  it — ordinarily because the trigger cleared (merged, closed, or the review
  request withdrawn), so nothing the console offers can act on it any more. A
  capped or stability-held PR that is still open keeps its review request, so
  its page stays live: that is exactly the one owed a re-entry ack. Settled rows
  move behind a collapsed `N settled — show` footer — which stays open across
  the ten-second refresh once an operator expands it, since the half exists to
  be audited — and `Inbox clear.` is the empty state of the live half only.
  Four guards keep the split from hiding real work: a page raised within the
  last two poll intervals is live whatever the snapshot says (it may simply
  predate the pass); when there is no snapshot at all — a fresh boot, an
  unreadable `state.db` — every row is live; a row the console cannot key at
  all is live, because that is missing evidence about the row; and the ledgers
  are read several windows deeper than the panel renders, so a run of settled
  rows cannot squeeze the live half out. When a read does come back at its
  bound the payload says so, and the panel both drops the `Inbox clear.` claim
  — which must mean *no live pages* and never *none among the rows I read* —
  and marks a non-empty list as short, which would otherwise read as complete.
  The footer's own count is what expanding it reveals, with anything the
  per-half cap left out named beside it (`+N not shown`) rather than folded
  into it. Missing evidence never hides a page. One caveat the split inherits
  rather than creates: the daemon's own candidate listing is a single
  unpaginated search, so past its page size a pass sees an arbitrary subset —
  TASK-1796886433 covers closing that ceiling.
- **Fail-closed auth.** `ALISSA_UI_PASSCODE` unset ⇒ refuse to start. Login is a
  constant-time compare behind a throttle; the session cookie is HMAC-signed with
  a key derived from the passcode **and** a per-boot nonce (so a restart logs
  everyone out), and every action POST additionally needs a CSRF token bound to
  that cookie.
- **Actions (audit-logged to stdout).** *Kill* runs exactly
  `alissa tmux kill <session>` (never `kill-server`); *Retry-now* ages the round's
  newest spawn row past the stale window — an `UPDATE`, reusing the daemon's own
  retry semantics, never a new retry path. Aging is necessary but not sufficient:
  the daemon still defers a respawn behind a session that shows life (that
  liveness signal is what stops a round being double-spent), so kill the wedged
  session first, then retry. *Pane* (`GET /api/pane?session=<name>`) shows the
  last 40 lines of a session's terminal, secrets-scrubbed server-side, with what
  the daemon's classifier makes of it; *accept* / *decline* / *escape*
  (`POST /action/answer {session, verb}`) press a parked dialog's buttons by a
  bounded verb — the keys are resolved server-side against the dialog on
  screen through the same allowlisted `send-keys` argv the daemon uses, `409
  not_waiting` when nothing is parked, `409 not_answerable` for an
  account-level notice (issue #138). A *Waiting on a prompt* panel lists the
  sessions the responder sees parked (`waiting` in `/api/state`), and the inbox
  carries its `prompt-page` rows.
- **Studio design system**, both themes (parchment/ink light + glass-dark), one
  gold accent on the drift chip, status colours kept separate.

The daemon is a **read-only consumer's** data source here — `alissa-revloop-ui`
never drives the loop, and the daemon is unaware of it. The log-tail panel reads
`--log-file` (or `$ALISSA_REVLOOP_LOG`). The default port is **8788**, not the
devloop console's 8787: the two daemons routinely run on one machine.
`ALISSA_UI_SECURE_COOKIE=1` adds `Secure` to the cookie for a TLS-terminated
(reverse-proxied) posture.

**In the container.** The reviewer image wires the sidecar in: set
`ALISSA_UI_ENABLED=1` **and** `ALISSA_UI_PASSCODE`, and the entrypoint starts the
console alongside the worker and daemon on dual-stack `[::]:${PORT:-8080}`
(`ALISSA_UI_HOST` overrides the address; off by
default; enabled-without-a-passcode dies at boot; `/healthz` is the platform
healthcheck path). Enabling it behind a public URL puts the dashboard — kill and
retry-now included — on the internet behind that one passcode. See
[`docker/claude/README.md`](./docker/claude/README.md#reviewer-console-runtime-env-only--alissa_ui_enabled-alissa_ui_passcode-port).

## Scope

The daemon (`alissa-revloop`) is the **reviewer side**. It reacts to review
requests and spawns reviewers; it never pushes, merges, or changes PR state — it
only enqueues reviewers and, on cap-out, comments. Reviewer posture (CR6) is
enforced in every directive.

The **implementer side** — triaging findings (CR8), fixing, re-requesting — stays
with the implementer per the `alissa-code-review` skill's
`procedures/run-the-review-loop.md`. The `alissa-pr-review` command below is a
thin driver for it.

## Closing the loop: `alissa-pr-review` (implementer side)

The daemon closes the *reviewer* half autonomously, but nothing tells the **dev**
when a review lands. `alissa-pr-review` is the counterpart the dev session runs
after finishing the work: it fires the trigger and blocks on the verdict, so the
loop closes without a second always-on daemon.

```sh
alissa-pr-review --reviewer alissa-app --branch TASK-123-FIX-THING --timeout 2700
```

One invocation = **one round**:

1. resolve the PR from the branch (or the current branch);
2. flip it **ready-for-review** (from draft);
3. **request the reviewer** — this is exactly the daemon's `review-requested:@me`
   edge-trigger, so the reviewer daemon takes it from here;
4. block until a new review round lands, then read the verdict — from the **review
   task envelope**, never GitHub's review state (reviewers comment-mode, so the
   state is always `COMMENTED`). It reuses the daemon's `latest_verdict` /
   round-counting, so the two halves can't disagree.

Exit codes drive the loop: **`0` approve** (converged), **`1` request_changes**,
**`2` timeout / no verdict**, **`3` usage or setup error** (including the
self-review guard — GitHub forbids requesting review from the PR author, so the
dev's `gh` account must differ from `--reviewer`).

### The loop (HOW-TO)

The command is one round; the loop and the cap live around it:

```sh
CAP=3
for round in $(seq 1 "$CAP"); do
  alissa-pr-review --reviewer alissa-app --branch "$(git branch --show-current)"
  case $? in
    0) echo "converged (approve)"; break ;;
    1) # triage every finding on its PR thread ([triage:pursue|ignore|later|answer],
       # reasoning mandatory), fix the pursued ones, commit, push — then loop.
       echo "round $round: request_changes — triage, fix, push, re-enter" ;;
    2) echo "no verdict yet (timeout) — reviewer may be slow; re-run or check the worker"; break ;;
    *) echo "setup error"; break ;;
  esac
done
```

The `2700`s (45 min) timeout is shorter than the daemon's 90-min stall
re-enqueue, so a timeout means *"no verdict yet,"* not *"failed."* The triage
taxonomy and cap-out escalation are defined in the `alissa-code-review` skill.

The daemon never pushes, merges, or changes PR state; it only enqueues reviewers
and, on cap-out, comments. Reviewer posture (CR6) is enforced in every directive.

## Migration: `reviewloop` → `revloop`

This repo adopted the three-letter loop-family naming (devloop / orcloop /
revloop). The rename is name-only — no behaviour changed:

| Was | Now |
| --- | --- |
| module `alissa.tools.github.reviewloop` | `alissa.tools.github.revloop` |
| dist `alissa-tools-github-reviewloop` | `alissa-tools-github-revloop` |
| CLI `alissa-reviewloop` | `alissa-revloop` |
| Dockerfile ARG `REVIEWLOOP_VERSION` | `REVLOOP_VERSION` |
| config file `reviewloop.config.json` | `revloop.config.json` |
| state dir `<workspace>/.reviewloop/` | `<workspace>/.revloop/` |

The loop-closer console script `alissa-pr-review` keeps its name — it names the
action, not the loop — only its home module path moved to `…github.revloop`.

**Old dist is frozen.** `alissa-tools-github-reviewloop` stays on PyPI at its
last published version (**0.11.0**) and receives no further releases. Install
`alissa-tools-github-revloop` instead; the new line continues monotonically from
**0.12.0** (its first release, i.e. `0.12.0 > 0.11.0`).

**Operators must migrate a mounted config.** In env-driven mode the container
entrypoint regenerates `revloop.config.json` on every boot, so nothing to do.
If you *mount* a config file, rename `reviewloop.config.json` →
`revloop.config.json`; the old `.reviewloop/` spawn ledger is simply re-created
as `.revloop/` on first poll (a fresh container clears the ledger anyway).

**On-merge operator follow-up (not performed on this branch):** the Railway
reviewer service exposes the ARG-matched build variable `REVIEWLOOP_VERSION`.
Rename it to `REVLOOP_VERSION` with the new release value (0.12.0) and rebuild in
the same step, so the from-Dockerfile build resolves the ARG.

**Cross-repo consumer follow-up (separate, in the OTHER repo):** the devloop
image installs this project's *old* dist purely for the `alissa-pr-review`
loop-closer. Repointing it to `alissa-tools-github-revloop` is a follow-up owned
by the devloop repo — it is **not** touched from this branch.

## Environment notes

- `gh` 2.4.0 (Ubuntu 2022 build) predates `gh search`, so all queries go through
  `gh api`. Nothing else here depends on a newer gh.
- Search API allows 30 req/min; one pass costs 1 search + 2 core calls per PR.
  Rate limits trigger exponential backoff to a 15 min ceiling.
- No third-party dependencies; `pytest` only for tests.

## Tests

```sh
bash tests-unit.sh alissa-tools-github-revloop
bash tests-coverage.sh alissa-tools-github-revloop
bash check-style.sh alissa-tools-github-revloop
bash check-types.sh alissa-tools-github-revloop
```

The container entrypoint has its own shell suites (no docker needed — the CLIs it
shells out to are stubbed, and the entrypoint under test is the real one):

```sh
bash docker/claude/tests-entrypoint-config.sh    # config renderer pass-through, bows-mode trust seeding
bash docker/claude/tests-entrypoint-identity.sh  # reviewer-identity preflight
bash docker/claude/tests-entrypoint-auth.sh      # alissa auth failure triage
bash docker/claude/tests-entrypoint-executor.sh  # bridge-executor role + gates
bash docker/claude/tests-entrypoint-ui.sh        # reviewer-console wiring
bash docker/claude/tests-hooks-guard.sh          # the Claude Code hooks: rm guard deny/pass table, waiting marker
```

815 tests cover the decision state machine, the config layering (including the
`authors` scope filter: default-empty, replace-not-extend, the string guard,
case-insensitive matching, the pre-bookkeeping skip and the self-review guard's
precedence over it), the two CI
gates (pre-spawn hold, verdict hold — pending→green, pending→red, both
timeouts, a head that moves under either), the task-list bounds (the negative
cache's window, its re-arm, its per-PR countdown and every way it fails open;
the CLI flag probe against the real help text of each CLI generation, and the
runtime disproof of a flag the API does not serve), the
`poll_snapshots` exhaust buffer (record/read round-trip, retention pruning,
in-place migration, one-snapshot-per-poll, dry-run capture), the
`alissa-pr-review` round/verdict/timeout logic, the claude trust seeding
(`test_trust.py`: the merge into both state files, its idempotence and
never-remove contract, the compare-and-swap under a concurrent writer, the
derived-repos record, and the first-run-dialog pane classifier with devloop
PR #124's fixtures verbatim; loop tests for hub-ify seeding before the spawn
and the `wedged:first-run-dialog` kill + seed + re-queue), the prompt
responder (`test_prompts.py`: devloop's fixtures verbatim with the review
checkout as the worktree; `test_alissa.py`: the raw tmux surface and its
allowlist; loop tests for the marker/quiet triggers, foreign sessions never
read, observe and dry-run sending nothing, the narration line and the
`escalation.prompt` row, the account hold through `poll_once` and its
expiry, the ladder and the cap ending in the daemon's kill, and the
round-cap pin — a killed session's round re-enters under the same number;
`test_hooks_guard.py` / `test_entrypoint_hooks.py` for the shipped hooks and
their idempotent settings merge), and the reviewer console (auth
matrix, endpoint payload shapes off a seeded state.db, `/proc` parsing with
vanished PIDs, pinned action argv, `/api/pane` and `/action/answer` with
their 409s, HTML token presence), with GitHub, Alissa,
tmux and `/proc` faked.

**Verified live:** the search query, login resolution, PR/review fetching,
`alissa task list` parsing, review-task title matching, worker detection, the
identity-mismatch guard, and the workspace preflight.

**Not verified live:** the trigger firing on a real review request, and the spawn
actually reaching a tmux session. Both need a PR authored by an account *other*
than the reviewer identity — GitHub forbids requesting review from the PR author,
so a self-authored PR never fires the trigger at all. Run `--once --dry-run -v`
against the first real request before letting it run unattended.

## License

Licensed under the [Apache License 2.0](LICENSE) — the same license applies to
the published `alissa-tools-github-revloop` distribution, which ships `LICENSE`
and [`NOTICE`](NOTICE) alongside the code.

"Alissa" and "Fahera" are trademarks of CORE FAHERA ENTERPRISE HOLDINGS S. DE
R.L.; the license does not grant permission to use them.
