# Changelog

Releases of `alissa-tools-github-revloop`. The version of record is the
plain-text `version` file next to `version.py`; entries here start at 0.30.1
(earlier releases are described by their merge commits).

A merge is not a release (issue #220). A pull request that changes the
package or `docker/**` adds its line under `## Unreleased` and leaves the
version alone. The release train (`.github/workflows/release-train.yaml`,
16:00Z and 23:00Z) opens one `release/X.Y.Z` pull request that moves those
lines under a dated heading. It bumps the patch number, or the minor number
when a bullet starts with `[minor]`. Merging that pull request publishes the
release. A `release:critical` fix is released from its own
`release/X.Y.Z` branch cut from the last `vX.Y.Z` tag (see the workflow's
header).

## Unreleased

- **A ledger write that fails mid-pass says so** (issue #255; origin
  TASK-761006641, implementation TASK-1773583340). The volume-pressure write
  failing on a full volume now logs its own ERROR (`a write failed mid-pass …
  this pass was not skipped`) instead of the gate's "skipping this pass
  entirely", and is not folded into the ledger-unwritable streak a second time
  when the gate already refused the pass; the recovery line counts mid-pass
  failures apart from skipped passes. The README's sweep INFO-line format now
  matches the line the janitor prints.
- **The janitor reclaims a full volume** (issue #253; origin TASK-159618460,
  implementation TASK-360081187). At or above `janitor_critical_pct`
  (`ALISSA_REVIEW_JANITOR_CRITICAL_PCT`, default 92; 0 = off) a sweep runs at
  once and removes every folder no live round holds, oldest first, regardless
  of grace, until the volume is back under the line, with one WARNING naming
  the count and the bytes; no round is spawned while the volume stays above
  it (the round stays owed). A failed ledger write on the full volume raises
  the `ledger-unwritable` Needs-you at once. The finished-review test now
  compares repos case-insensitively, so two ledger spellings of one repo no
  longer leave its folders unattributed, and the sweep line counts the folders
  asked about and the PR reads by answer (open / merged / closed / failed).
- **A round still waiting in `alissa tmux queue` holds its janitor folder**
  (issue #251, a finding on the review of #250; origin TASK-287894903,
  implementation TASK-2068387803). Past the 10-minute spawn window the
  janitor's guard also holds every spawn row whose session is a queue in
  `alissa tmux queue ls --json` with an undispatched item
  (`janitor.queued_sessions`), so a queued round 2+ keeps its reused
  `REVIEW-pr<N>` / `REVIEW-<task>` folder. An unreadable queue listing holds
  nothing extra and the sweep runs as before.
- **A round whose session is gone and that owes no verdict post no longer
  holds its folder** (issue #249; origin TASK-253960196, implementation
  TASK-9299698). The janitor's guard holds a spawn row only while its session
  is in the live roster, a verdict post is owed, or it is younger than the
  10-minute spawn window (`janitor.SPAWN_HOLD_SECONDS`), with or without a
  `reaps` row, so a merged PR's folder is reclaimed as `finished review`
  inside the grace. A guard-held folder inside the grace is now counted as
  held on the sweep line, and the line ends with how many PR states were read
  and how many were unreadable.
- **A 400 that quotes `'used'` or `'login'` drops the vitals identity fields
  only when it also names `rate`** (issue #247, a harvest note on PR #206;
  origin TASK-937452889, implementation TASK-815122640). Another object's
  `'login'` key no longer costs the identity fields for an hour; `rate.used`
  and `ghCallsLastHour` still match on their own.
- **A later round is no longer blocked by an origin task the reviewer cannot
  read** (issue #243; origin TASK-29986387, implementation TASK-920232837).
  When the stamped `alissa tmux queue add` fails on the CLI's `--task`
  resolve (`404 … Task not found or not accessible`), `enqueue_reviewer`
  retries once without `--task`, keeping `--repo`, and the round's activity
  comment gains one line saying so. Any other failure still raises. And an
  evaluation that fails with the same error on `evaluate_failure_escalate_after`
  consecutive polls (new config key, default 5) is escalated once per
  (PR, round, error) with a comment on the PR.
- **A repeating evaluation failure that echoes the reviewer session name
  still escalates** (issue #245, a review finding on PR #244; origin
  TASK-876035066, implementation TASK-186251343). `session_name()` mints a
  fresh nonce per spawn attempt, so the error text changed every poll and the
  repeat count never passed 1. The `-r<k>-<hex>` nonce of a daemon reviewer
  session name is now normalized out before the count and the ping-ledger
  hash; the comment still shows the latest raw error.

## 0.31.43 (2026-11-12)

- **The image builds on loopwork base 0.6.2, whose claude-code knows Claude
  Fable 5.2** (issue #241; origin TASK-1050507154, implementation
  TASK-2011768533). `claude-fable-5-2`, what the `fable` alias now resolves
  to, needs claude-code 2.1.321 or newer; base 0.6.1 froze 2.1.316. The
  `FROM` moves to `alissa-loopwork-base:0.6.2` by index digest, and
  `tests-image-contract.sh` raises its claude-code floor from 2.1.280 to
  2.1.321, which still covers the fleet's `claude-opus-5-5`. The image config
  and the reviewer model default are unchanged.
- **The janitor reclaims a finished review's folders without waiting out the
  grace** (studio issue #4761; origin TASK-350460367, implementation
  TASK-785320528). On 2026-11-10 ten `REVIEW-*` folders of PRs merged 1–4 h
  earlier sat inside the fleet's 180-minute grace while the volume crossed the
  hosting provider's 75% alert. Each sweep now attributes a folder to its PR
  through the ledger (the spawn row's recorded folder, `REVIEW-pr<N>` and
  scratch names, or the review task a spawn row or the CR2 cache carries) and
  removes it at once when no live round holds it and GitHub reports the PR
  merged or closed. Each PR is read once per sweep, at most 30 reads per
  sweep, on the seat's own GitHub client. The default `janitor_warn_pct` is
  now 70, so the pressure grace starts before the 75% alert. The sweep's INFO
  line counts `finished review` and `past grace` removals and adds a
  `per hub:` tail with reclaimed and held counts.
- **Fleet vitals list the review sessions for the lane doctor** (issue #236;
  origin TASK-1677220016, implementation TASK-711160084). Studio's lane
  doctor (lane-doctor design §1.4, lane LR-1) needs to know a lane has live
  work before it calls the lane stalled. Each snapshot now carries
  `laneSessions`: at most 20 rows of `name`, `taskNumber`, `role`
  (`"review"`), `live` and `paneChangedAt`, the last one in epoch ms. The
  rows cover this daemon's own review sessions only, live ones first.
  `paneChangedAt` is the roster's tmux `lastActivity`, the same stamp the
  prompt responder's quiet gate reads. `taskNumber` is the origin task the
  spawn ledger recorded. The block has its own key because `sessions` is
  already the `{live, managed}` counts. A Studio that does not know the key
  yet gets the snapshot without it, and the daemon offers it again an hour
  later.
- **A second task-less round of a PR no longer collides on its checkout**
  (issue #234; origin TASK-2131779786, implementation TASK-1564326312). Every
  task-less (CR2) round of a PR shares `REVIEW-pr<N>` and reviewers never
  delete, so round 2's `git worktree add <folder>/wt` met `already exists`.
  The directive now names a per-round leaf, `REVIEW-pr<N>/wt-r<round>`, added
  `--detach`, and tells a re-spawn of the same round to reuse it
  (`git -C <leaf> checkout --detach <the PR head>`). Templates and their
  pinned digests are unchanged.
- **The janitor holds folders, never a hub; sustained pressure and an
  unwritable ledger reach the operator** (issue #232; origin TASK-1486193834,
  implementation TASK-1931317059). On 2026-11-08 one review-task-less (CR2)
  round held every `REVIEW-*` checkout in its hub, 44 dead ones (33.6 GiB)
  stayed for hours, the volume reached 99% and the ledger went unwritable.
  Every spawn row now records its round's folder (`folder` column, beside
  `spawned_at`): `REVIEW-<review task>`, or `REVIEW-pr<N>` for a round with
  no review task, which the daemon makes and names in the directive and the
  spawn log line. The janitor's hold is per folder (the PR's scratch, the
  review task's checkout, `REVIEW-pr<N>`, the recorded folder); the hub-wide
  hold and its 95% backstop are gone. `janitor.volume_pressure` now fires
  once three sweeps at or above the warn line freed nothing and carries
  `heldBytes` and `held`. The fleet vitals' `inbox` carries `volume-low`
  (under 2 GiB free) and `ledger-unwritable` rows for Needs-you, and the
  ledger-unwritable condition logs at ERROR from its first pass, still
  pushing vitals and running the janitor.

## 0.31.42 (2026-11-06)

- **A content error in a discovery findings file is a change request**
  (issue #227; origin TASK-501260812, implementation TASK-946384037). A
  findings file cannot change after the merge, so `DISCOVERY_LIGHT_DIRECTIVE`
  now tells the reviewer to request changes on any finding that says the file
  is false, contradicts the code it cites, or leaves a listed risk with no
  task, whatever its tag. An approve may carry only wording nits, says they
  will not be followed up, and records `Content-Errors: <n>` in its envelope.
  When the daemon posts the verdict itself, an approve envelope with a count
  above 0 posts as `REQUEST_CHANGES`. The round cap and code PR reviews are
  unchanged.
- **The discovery approve is exclusive and its post-time gate fails closed**
  (issue #229, follow-up to the review of #228; origin TASK-824053788,
  implementation TASK-256600314). `DISCOVERY_LIGHT_DIRECTIVE` now says an
  approve may carry nothing above a wording or style `[nit]`: any other open
  finding is a change request, content error or not. When the daemon posts
  the verdict itself on a marked discovery PR, a files read that fails or a
  head that moved past the judged round keeps the content gate in force, so
  an approve envelope with `Content-Errors` above 0 still posts as
  `REQUEST_CHANGES`. Before, either case read the PR as a code PR and posted
  the approve.

## 0.31.41 (2026-11-06)

- **A merge is no longer a release** (issue #220, fleet upgrade safety
  UR-3, design §4.2; origin TASK-950356071, implementation TASK-810645209).
  `check-version-bump.yaml` now requires a line here for a package or
  `docker/**` change. It refuses a version change except from a
  `release/X.Y.Z` branch or with the `release:critical` label, and still
  refuses a version PyPI already has. `package-publish.yaml` and
  `image-publish.yaml` publish only when the merge changes the version
  file, also on `release/**` branches, and the package publish tags
  `vX.Y.Z`. `release-train.yaml` opens the release pull request twice a
  day.

## 0.31.40

- **A seat whose rollback could not reinstall no longer reads as rolled
  back, and is no longer stuck until something restarts it** (issue #218,
  the `[minor]` left on the approving review of PR #217; origin
  TASK-532050004, implementation TASK-854842980).
  - The boot step's `rollback_failed` (either kind: a Studio-asked
    rollback or an unconfirmed upgrade) adds the version it failed to
    leave to `skip` and records `lastError`, but leaves NO `upgradeFailed`
    report. The seat still runs that version, and Studio would read a
    report for it as a rollback that landed. An undelivered report already
    in the file is kept. The report is left when a retry lands
    (`rolled_back`).
  - The daemon retries the reinstall itself. A self-hosted seat
    (`autoUpgrade` on, not paused) that runs the version a `rollback_failed`
    file names as the one to leave keeps reviewing for 30 min
    (`ROLLBACK_RETRY_AFTER_S`, counted from when the process first saw the
    state), then drains (hold `rollback_retry`) and, at idle, writes
    `state: rollback_retry` with `rollbackRetries` counted and exits. The
    exit tail restarts the container (exit 75) on that state, and the boot
    step treats it as `rollback_failed`. A Studio-asked rollback is
    retried only while Studio still names the running version in
    `rollback.from`. A newer upgrade target beats the retry.
  - At most 2 retry exits per failed rollback (`ROLLBACK_RETRY_EXITS`),
    then one WARNING and the seat stays where it is. A new rollback
    request resets the count.
  - Excursion beyond the issue's declared scope: `self_upgrade.py` (the
    daemon half of the retry) and its test file.

## 0.31.39

- **A self-hosted seat rolls back when Studio's vitals answer names its
  running version in `upgrade.rollback`** (issue #216, fleet-upgrade-safety
  UR-2, design §3.2; origin TASK-505232846, implementation TASK-1310229269).
  Until now a self-hosted seat rolled back only when its upgrade was never
  confirmed. A version that booted but broke a key path stayed.
  - `self_upgrade.parse_upgrade` reads the new
    `rollback: {from, reason} | null` field. When the field is absent, null
    or malformed, there is no rollback and the rest of the block stands.
    An older Studio therefore changes nothing.
  - Rollback needs `from` equal to the running version, a self-hosted
    seat, `autoUpgrade` on and the pause switch off. When all four hold,
    the seat drains like an upgrade (hold `rollback`): no new reviewer
    session starts, and running ones finish. At idle it rewrites the
    request file with `target = previous`, where `previous` comes from the
    confirmed upgrade to the running version. It also adds the running
    version to `skip`, records `rollback: {from, reason}` and exits.
  - A `rollback` naming another version is ignored, and so is one with no
    confirmed upgrade to name `previous` (one WARNING). A rollback is
    asked for once per version. If a boot step never served the request,
    or a reinstall failed (`rollback_failed`, retried at the next boot),
    the seat does not drain again.
  - The entrypoint's boot step has a rollback branch ahead of the
    never-a-downgrade guard. It installs `previous`, marks the failed
    version skipped and leaves `upgradeFailed: {version, reason}`. The
    daemon on `previous` sends that report on exactly one snapshot.

## 0.31.38

- **No re-review of an unchanged head on the author's own re-request, and a
  CI red the PR inherited is a `[minor]` note, not a blocker** (issue #214;
  origin TASK-195848449, implementation TASK-1208425148). On 4R7e
  `4r7-fhr/4r7-engine-workers#102` the PR only added a workflow. It got four
  identical `CHANGES_REQUESTED` reviews on one head, each blocking on old
  workflows that had been red for weeks.
  - Round admission: on a head that already has a verdict, a fresh
    `review_requested` event from the PR's own AUTHOR no longer starts a
    round. The skip is logged once per (head, verdict). A push re-arms, and
    so does a request from anyone else or from an `operators` login. The
    timeline read now carries the event's `actor`
    (`GitHub.newest_review_request`). The refusal also pages the operator
    once per (head, verdict) (`UNCHANGED_HEAD_PAGE`, ledger kind
    `unchanged-head:`), so a triage-only fix round or a re-run-green red does
    not strand silently. The unsettled-checks lead and page now give the
    same push-or-operator wording (PR #215 round 1).
  - New `ci.py`. A failing check is PRE-EXISTING when the base branch head
    fails the same check name, or, for a `pull_request`-only workflow, when
    the latest completed run of that workflow on an earlier PR (created
    before this PR's first commit) failed the same job. That cut-off is the
    earlier of the oldest commit's author date and the PR's `created_at`,
    since neither moves on a rebase; with neither readable the red stays
    blocking. In both cases the
    diff must not touch the workflow file behind it. A check with no known
    workflow file counts only when the diff touches nothing under
    `.github/`. Any read failure leaves every red blocking.
  - The spawn directive gets a PRE-EXISTING REDS clause: report each one as
    a `[minor]` finding linking where it already failed, never as a blocker
    or a reason to request changes. A PR that is otherwise clean is approved
    with an unclassed `operator` Merge-Readiness line naming the reds. The
    daemon's own verdict gate does the same: an approve whose only reds are
    pre-existing posts as an APPROVE with a `[minor]` lead, and an `auto`
    envelope line becomes `operator — pre-existing CI reds …`. Real new reds
    still block.
  - The red-head lead no longer says a same-head re-run plus re-request
    reopens the round. It says to push, or to have an operator re-request.

## 0.31.37

- **Boot probe R1: the seat reports, once per boot, whether a review can be
  requested** (issue #212, fleet-upgrade-safety lane UR-1; origin
  TASK-60109621, implementation TASK-1262885983). This is the first release
  carrying the probe, so it is revloop's `PROBES_SINCE`.
  - New `probes.py`. R1 runs on the first completed poll and is held for the
    process. It reads the review edge's own discovery search
    (`ReviewWatcher._review_requests`, which `poll_once` now calls too). An
    empty answer is `ok`, a 401/403 is `failed` with the status quoted. It
    reads the first fed repo under the reviewer token (`permissions.pull`).
    It also checks the spawn preconditions: `claude --version`,
    `claude auth status`, a temporary file created and removed in the hub,
    and tmux `start-server ; list-sessions`. No fed repo is `not_applicable`.
    Details are one line, ≤ 300 chars, with held credentials and GitHub
    token shapes redacted.
  - `fleet_vitals.py` sends the §2.2 `probes` block on every daemon post
    once the set has run. `probes` joins `OPTIONAL_BLOCKS`, so a Studio that
    refuses it gets the snapshot without it. The console's push leaves it
    out.
  - Read-only: no review, comment, issue, PR, branch, label, task or session
    is written. Runs only with `fleet_vitals_enabled` on, and in dry-run too.

## 0.31.36

- **The seat image moves to loopwork base 0.6.1, which ships alissa CLI
  0.3.1, and the image contract asserts that CLI floor** (issue #210; origin
  TASK-1210078186, implementation TASK-1933796616). With CLI ≥ 0.3.1 a
  reviewer's own `alissa tmux kill`, or the reaper's, reaches the CLI's
  SIGHUP handler, which ends the session and uploads its transcript. The
  0.2.3 base froze an older CLI that died on the signal first.
  - `docker/claude/Dockerfile`: `FROM` re-pinned from
    `0.2.3@sha256:9c20da05…` to `0.6.1@sha256:26af11fe…` (index digest,
    read back from GHCR). The jump also brings loopwork 0.3–0.6: the
    polyglot toolchains are only in the separate `-polyglot` tag, which is
    not adopted here. 0.6.0 adds a pinned headless Chromium (Playwright
    1.64.1, about +135 MB compressed) to the slim tag this image uses.
    Snapshot: claude-code 2.1.316, codex 0.166.0, pi 0.73.1, alissa 0.3.1.
  - `docker/claude/tests-image-contract.sh` prints `alissa --version` in
    the image and fails below 0.3.1. An empty or unreadable answer also
    fails.
  - Deploying this image redeploys the revloop seat and kills live
    sessions. The operator rolls it out at idle windows.

## 0.31.35

- **A reviewer uploads its transcript right before its own self-kill**
  (issue #208; origin TASK-1332408435, implementation TASK-1532871162).
  `alissa tmux kill {session}` raises SIGHUP on the reviewer's own pane and
  the seat's CLI dies on it before its end-of-session upload runs, so only
  about 2% of review transcripts reached Alissa. The shared closing step of
  every review directive (code rounds 1 and k, plan rounds 1 and k, the
  discovery light round) now runs `alissa session logs --push` once the round
  is closed, best-effort — a failure or a hang past about a minute is
  abandoned, never retried — and the kill stays the last act ("Do nothing
  after it"). The five directive digests in `test_directives.py` are
  re-pinned. Stopgap until the CLI 0.3.1 → loopwork 0.6.1 re-pin.

## 0.31.34

- **Fleet vitals carry the reviewer identity's `rate.used` and
  `rate.login`, and `ghCallsLastHour`** (issue #205, GI-1r; origin
  TASK-235408228, implementation TASK-1081456907). Studio's
  fleet-github-identity design watches the reviewer like every other user.
  - `rate.used` comes off the same cached `gh api rate_limit` read as the
    rest of `rate` (free, under the `reviewer_token_env` token, never
    `GH_TOKEN`); `rate.login` is the login the boot identity check
    asserted (`GitHub.asserted_login`). No new GitHub call.
  - `ghCallsLastHour` is `GitHub.calls_last_hour()`: every `gh` call the
    client places (`_api`, `token_login`, `comment`, failed ones included)
    over a rolling 60-minute in-memory window.
  - The console's out-of-pass push holds no GitHub client and sends
    `rate.login` and `ghCallsLastHour` as `null`.
  - A Studio 400 naming `ghCallsLastHour`, `rate.used`/`rate.login` or a
    quoted `'used'`/`'login'` drops all three and resends once, then leaves
    them out for an hour — the `diskUsedPct` treatment.

## 0.31.33

- **The reviewer seat's git guard reads a scheme of one to three slashes**
  (issue #203, the `[minor]` finding left on PR #202's approve; origin
  TASK-1681352611, implementation TASK-1113899137). curl normalises
  `https:/api.github.com/…` and `https:///api.github.com/…` to
  `https://api.github.com/…` (curl 7.88.1 answers 200 for both; four
  slashes is a malformed URL, exit 3), so the API URL pattern's scheme is
  now `(https?:/{1,3})?` and `curl -X PUT https:/…/pulls/7/merge` and
  `https:///…` are denied like the two-slash form. 0.31.32's "whatever
  the URL's shape" left these two out.

## 0.31.32

- **The reviewer seat's git guard closes two bypass classes** (issue #201,
  the two `[minor]` findings left on PR #196's approve; origin
  TASK-1358559635, implementation TASK-668775912).
  - Every `gh alias set` is now refused, beside `gh alias import`. gh
    appends the call's own words to an alias's expansion, so an alias to a
    command group (`gh alias set m pr`, then `gh m merge 7`; `gh alias set
    a api`, then `gh a -X PUT …/merge`) or with a `$1` placeholder rebuilt
    every gh deny, and `gh alias set s -` read the expansion from stdin.
    `gh alias list` and `gh alias delete` still pass.
  - curl / wget to the API is recognised whatever the URL's shape: any case
    (`HTTPS://API.GITHUB.COM/…`), with userinfo (`https://x:$TOKEN@api.github.com/…`,
    which curl sends as Basic auth), with a port, as `--url=…`, and without
    a scheme — the host now comes off the path either way, so
    `api.github.com/graphql` is judged as GraphQL. The command prefilter
    matches the host in any case too.

## 0.31.31

- **The self-upgrade request lives on the workspace volume** (issue #199,
  the `[minor]` finding left on PR #194's approve; origin TASK-835303932,
  implementation TASK-1803682860). The entrypoint now exports
  `ALISSA_UPGRADE_DIR="${ALISSA_UPGRADE_DIR:-${WORKSPACE_ROOT}/.alissa-upgrade}"`
  right after it resolves `WORKSPACE_ROOT`, so the daemon, the boot step
  (0a) and the exit-75 check all use `<ALISSA_WORKSPACE_ROOT>/.alissa-upgrade`.
  Before, a deploy that moved the volume off `/workspace` wrote the request
  to the image's `/workspace` on the container's ephemeral filesystem; a
  restart into a fresh container lost it, and the seat drained and asked
  again for ever. The default layout is unchanged, and an explicit
  `ALISSA_UPGRADE_DIR` still wins.

## 0.31.30

- **A finished long walk restarts at the back of the held-sizing queue**
  (issue #197, the `[minor]` finding left on PR #192's approve; origin
  TASK-1769748153, implementation TASK-791106161).
  - A finished held walk's cache entry now also records the sweep it
    finished in: `(mtime, bytes, started, finished)`. One that started
    before the sweep it finished in was cut short at least once, and when
    its figure expires (or its mtime moves) its restart sorts with the kept
    walks, as last advanced in the sweep it finished in, instead of ahead of
    every folder never cut short. Without budget, the restart is kept as a
    `HeldWalk` rather than dropped. Before, since every kept walk finishes
    in turn (issue #191), each finish cost the younger folders one sweep an
    hour later: on the review's probe a small held folder went unsized on 7
    of 40 sweeps, now on 3 (the first three, before any walk is known to be
    long).

## 0.31.29

- **Push safety: reviewers never push or merge** (issue #195, MDF M7 GP-3;
  origin TASK-376772128, implementation TASK-267850458). A stricter port of
  devloop's GP-2: the reviewer seat has no push to judge, so none is allowed.
  - **`docker/claude/hooks/guard-git.py`**, a `PreToolUse` hook registered
    next to `guard-shell.py` (whose tokenizer it imports): denies every
    `git push` and the other remote-writing verbs, `gh pr merge`, `gh api`
    merges (`…/merges`, a non-GET `…/pulls/<n>/merge`, GraphQL merge
    mutations), and the hook bypasses (`commit --no-verify`,
    `core.hooksPath` via `-c` / `--config-env` / `git config`,
    `GIT_CONFIG_NOSYSTEM`). The reason says to record findings in the review
    instead. Fails open.
  - Review round 1 (PR #196): the guard also denies pushes by API — a non-GET
    `gh api` on `…/git/(refs|commits|trees|blobs|tags)` or `…/contents/…`,
    `gh pr update-branch` and `…/update-branch`, the GraphQL ref and commit
    mutations, and a `gh api graphql` query it cannot read (`-F
    query=@file`, `--input`, `$VAR`) — and a `git config alias.<x>` write
    that runs a push. The pre-push header and the README name the gap both
    layers share: a `--no-verify` push the guard cannot read in the command.
  - Review round 2 (PR #196): gh's flags may come before the subcommand
    (`gh -R o/r pr merge 7`, `gh -X PUT api …`), so the guard finds the
    subcommand the way gh (cobra) does; a `gh alias set` standing for a
    denied command and `gh alias import` are denied; and the API writes are
    denied when sent by `curl` / `wget` to a literal `api.github.com` URL.
  - **`docker/claude/git-hooks/pre-push`** refuses every push, installed as
    every repository's hook by `git config --system core.hooksPath
    /usr/local/share/alissa/git-hooks` (Dockerfile).
  - **Entrypoint**: the root pass re-asserts the system `core.hooksPath` and
    logs `push guard: ON (reviewer — every push refused)`; the executor role
    (Studio queue jobs, not reviews) removes it and skips the git guard.
    No off lever in the daemon role.

## 0.31.28

- **Fleet auto-upgrade, the revloop self-hosted path** (issue #193, MDF M6
  AU-6; origin TASK-832158417, implementation TASK-1202294679). A port of
  devloop's AU-4 and orcloop's AU-5, so the three seats behave the same way.
  - **The vitals answer is read.** `fleet_vitals.py` parses the answer's
    `upgrade` block (`mode`, `target`, `autoUpgrade`, `paused`, `drain`) and
    keeps the last one. An answer without it (an older Studio) changes
    nothing. A malformed block is ignored, never read as a partial one.
  - **Drain, through the seat-drain gate.** While `drain` is true, or while
    a self-hosted seat has a target to move to (`autoUpgrade`, not
    `paused`, `target.version` strictly newer than the running version and
    not on the skip list), `_claim_spawn` stands every round down as the
    QUEUED `drained` stage a parking drain gives, on the first claim and on
    the post-hub re-claim. Running reviews finish. One INFO line per change
    of state.
  - **Self-upgrade at idle** (new `self_upgrade.py`, self-hosted only).
    After two consecutive polls with no live reviewer session and no
    undispatched item in `alissa tmux queue ls`, the daemon writes
    `/workspace/.alissa-upgrade/revloop.json` (`ALISSA_UPGRADE_DIR`
    overrides the directory) and exits 0. The entrypoint then exits 75, so
    "on failure" restart policies restart the container too.
  - **Boot-time install, confirm, roll back** (`entrypoint.sh` step 0a,
    root pass, daemon role, before the firewall). An unconfirmed target is
    `pip install`ed with 3 tries. The daemon confirms it after its first
    answered poll. A failed install, or a request still unconfirmed after 2
    boots or 10 min, reinstalls `previous`, puts the target on the skip list
    and leaves an `upgradeFailed: {version, reason}` report that the next
    vitals post carries once. A newer target clears the skip list. A failed
    step only warns; the installed version boots.
  - **Never a downgrade.** A target at or below the running version (numeric
    `X.Y.Z`; unparseable counts as not newer) never drains nor writes a
    request, and the entrypoint refuses one too (`not_newer`).
  - Never while `paused`, never in `managed` mode, never with a live
    session.

## 0.31.27

- **Two held walks that each need several sweeps take turns** (issue #191,
  the `[minor]` finding left on PR #190's approve; origin TASK-720091232,
  implementation TASK-1488007433).
  - A kept `HeldWalk` now records `advanced`, the sweep it last read a
    directory, and kept walks resume least-recently-advanced first instead
    of oldest first. Before, a walk needing more than an hour of sweeps
    finished, expired the next sweep, started over and kept every sweep's
    leftover budget, so a younger kept walk was never sized. Folders whose
    walk was not cut short still go first, oldest first.

## 0.31.26

- **A held folder too big for one sweep no longer starves the held folders
  behind it** (issue #189, the `[minor]` finding left on PR #188's approve;
  origin TASK-1654535453, implementation TASK-964751730).
  - A held-size walk cut short by the sweep's leftover budget is kept in the
    size cache (`HeldWalk`: the bytes counted so far and the directories
    still to read). The next sweep sizes every other held folder first, then
    resumes that walk where it stopped instead of starting over, so the big
    tree gets its figure after a few sweeps and no sweep's budget is spent
    re-reading what an earlier one already counted.
  - The walk restarts from scratch if the folder's newest mtime moved. A
    finished resumed walk is cached as of the sweep it began in, so the
    hourly re-walk counts from the oldest directory it read.
  - The sweep summary's unsized count says how many of those walks resume
    next sweep (`N held folder(s) not sized this sweep (M walk(s) resume
    next sweep)`).
- **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.26.

## 0.31.25

- **Held-folder sizing no longer competes with removals, and its cache
  ages out** (issue #187, the two `[minor]` findings left on PR #186's
  approve; origin TASK-1331742477, implementation TASK-196835529).
  - The janitor sizes held folders AFTER its removal loop, on whatever is
    left of the sweep's 120 s budget, so an old known-ref checkout or another
    hub's unbounded hold no longer spends budget a removable folder needed.
    A held walk is also abandoned mid-tree once the budget is spent; that
    folder counts as unsized, never as a partial figure.
  - A cached held size is reused only while the folder's newest mtime is
    unchanged AND the entry is under an hour old (`SIZE_CACHE_SECONDS`):
    that mtime does not see writes deeper in the tree (`node_modules`,
    `dist/`), so a growing checkout is re-walked at least hourly.
  - The sweep summary says how many held sizes came from the cache and how
    old they may be (`N held size(s) cached, up to 60 min old`).
- **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.25.

## 0.31.24

- **The janitor no longer holds a whole hub for a round with no review-task
  ref** (issue #185; origin TASK-1698733224, implementation TASK-1008949501).
  On 2026-10-21 the fleet's 46 GB volume hit 100%: every fresh round starts
  with no task ref, and such a round held every `REVIEW-*` checkout in its
  hub, so with studio reviews running near-continuously 78 dead checkouts
  (~44 GB) were "held by a live round" forever.
  - `Guard.hold(..., since=)` carries the round's spawn time (the ledger's
    `spawned_at`); a round with no task ref now holds only the checkouts in
    its hub whose newest mtime is at or after that time less a 5-minute
    skew. A roster session with no ledger row (the CLI reports no start
    time) keeps the old hub-wide hold.
  - **Backstop**: at or above 95% used, a hub-wide hold is void for
    checkouts older than the stale-round window (90 min), and one WARNING
    per sweep names how many it released and the reasons holding the most
    bytes. Known-ref and PR-number holds are never voided.
  - The sweep summary now states the bytes held, per hub and reason
    (largest ten), from a per-process size cache re-walked only when a held
    folder's mtime changes; sizing stops at the sweep's time budget.
- **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.24.

## 0.31.23

- **The package README covers integration-check PRs** (issue #183, the
  approving-round minor of PR #182; origin TASK-1750048544, implementation
  TASK-1865261244). `alissa-tools-github-revloop/README.md` is the PyPI
  `long_description`; it gains an *Integration-check PRs are not reviewed*
  section beside the discovery one, naming the `integration_check_review`
  flag. Documentation only — no behaviour change.
- **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.23.

## 0.31.22

- **No review round on integration-check PRs** (issue #181; Alissa Build
  integration-check design §3.6, lane IC-4; origin TASK-822721872,
  implementation TASK-802195744). A PR in a `plan_repos` repository whose
  body carries `<!-- alissa-integration-check v1 -->` on a line of its own and
  whose every changed path is under `integration-check/` is `SKIPPED` beside
  the discovery skip, with one activity line per head (ledger kind
  `activity-integration-check-skip:<head>`). No light round. A marked PR that
  touches anything else, or whose files cannot be read in full, is reviewed
  under the code directive.
  - New fleet flag `integration_check_review`
    (`ALISSA_REVIEW_INTEGRATION_CHECK_REVIEW`, default off) reviews every one
    under the code directive.
  - The discovery and integration-check skips share one per-head cache of
    the changed paths (`_changed_paths`, was `_discovery_outside`) and one
    activity-line helper (`_skip_marked`, was `_skip_discovery`).

## 0.31.21

- **One light review round for discovery PRs whose `plan-lint` line reads
  light** (issue #179; build-discovery design §3.3, §3.6, lane DS-13; origin
  TASK-554389731, implementation TASK-856656579). A discovery PR (plans
  repository, `<!-- alissa-discovery v1 -->`, diff confined to
  `knowledge-base/`) is now classified by the `Discovery-Review:` line its
  `plan-lint` check run's summary ends with: `none` keeps the issue #171 skip;
  `light` — and a missing or unreadable line, the safe reading — starts round
  1 under the new `DISCOVERY_LIGHT_DIRECTIVE` (rubric quoted by path as
  `alissa-code-review:references/discovery-light.md`, cap 1, nothing
  mechanical is the reviewer's, `Merge-Readiness: auto` on an approve). Once a
  round is recorded the PR is skipped — no second round after the fix push,
  no cap-out escalation. A `plan-lint` run that has not reported holds the
  round up to `checks_spawn_wait_seconds`; a light head whose lint concluded
  anything but success holds unbounded. `discovery_review: true` is unchanged.
- **`CheckContext.summary`**: `check_rollup` keeps each check run's
  `output.summary` (empty for statuses and the Actions fallback).
- The code directives are byte-identical, and now pinned by digest in
  `test_directives.py` beside the light directive.

## 0.31.20

- **The janitor also reaps `REVIEW-*` checkouts made INSIDE `<hub>/main`**
  (issue #177; origin TASK-1577229494, implementation TASK-442322546). On
  2026-10-18 121 of them filled the fleet's 46 GB volume to 100% while every
  sweep looked only at `<hub>/REVIEW-*`. `scan_hub` now lists `REVIEW-*`
  direct children of both the hub and `main/` (never deeper, never a
  symlink); the containment check accepts either parent. A review checkout
  that is a linked worktree is removed with `git worktree remove --force` in
  the hub's `.source`, falling back to `rmtree` when git refuses. Candidates
  are now taken oldest first across every hub, and every hub is pruned after
  the removals.
- **The grace shrinks under disk pressure**: at or above `janitor_warn_pct`
  it drops to the new `janitor_pressure_grace_minutes` (default 120;
  `ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES`), oldest first, re-reading
  the volume before each removal only that grace allows and stopping once it
  is back under the line. Held folders are never removed. `SweepResult`
  gains `pressure`, `pressure_removed` and `left`.
- **A pressure episode is a loop event**: the first sweep at or above the line
  records one `volume-pressure:` ping (anchor `('', 0)`), derived into one
  `janitor.volume_pressure` event (`usedPct`, `warnPct`, `freedBytes`,
  `foldersLeft`), deduped on the episode's start; a reading back under the
  line closes the episode. Dry-run records nothing.
- **The reviewer rule says where the checkout goes**: `_REVIEWER_RULE` now
  tells a reviewer to make it beside `main/` (`git worktree add
  ../REVIEW-<review task ref> <the PR head>`). Both plan directives embed the
  rule, so their digests in `test_directives.py` are re-pinned.
- **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.20.

## 0.31.19

- **The janitor sweeps only under the default `hub_template`** (issue #175, the
  approving-round minors of PR #168; origin TASK-1584347043, implementation
  TASK-2029470268). `janitor.layout_supported` probes `Config.hub_for` with two
  owners and accepts only when both resolve to `<root>/<repo>/main`, the one
  layout `discover_hubs` and `scan_hub` read and the one whose hub name is the
  slug the `Guard` holds. Under any other template `_sweep_workspace` removes
  and prunes nothing and logs one WARNING per process naming the template; the
  disk-usage WARNING still fires.
- **One sweep is bounded**: at most `janitor.MAX_REMOVALS` (25) removals and
  `janitor.MAX_SWEEP_SECONDS` (120 s, by an injectable monotonic clock),
  checked before each removal. The remaining unheld stale folders are counted
  in the new `SweepResult.deferred` and left for the next interval; every
  scanned hub is still pruned. A dry run applies the same bound to
  `would_remove`. Both summary INFO lines state the deferred count.
- **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.19.

## 0.31.18

- **The round spawn re-claims after the hub add** (issue #173, the seat-parking
  follow-ups from PR #158; origin TASK-810139812, implementation
  TASK-1822716511). `_spawn_claimed` re-takes the spawn claim between
  `_ensure_hub` and `enqueue_reviewer`, refreshing it and re-reading the drain
  flag in one immediate transaction. A drain that landed while the hub was
  provisioned (a first-round clone can outlast `SPAWN_CLAIM_TTL`) now stands
  the round down there: a `QUEUED` `drained` decision, no ledger row, no round
  number burnt, the round still owed. A `sqlite3.Error` on the re-claim stands
  it down the same way. `_drain_gated`'s docstring now says the late re-check
  can stand a round down after its hub is provisioned.
- **`POST /action/undrain` answers `"drained": null` on its 503** when the
  ledger raises `sqlite3.Error` (was `true`): the flag's state is unknown.
- **One spawn-claim TTL.** `State.set_drain`'s `claim_ttl` defaults to
  `parking.SPAWN_CLAIM_TTL`; `state.py` carries no copy of it.
- **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.18.

## 0.31.17

- **Discovery PRs get no review round** (issue #171, lane DS-7b; origin
  TASK-1999507595, implementation TASK-864600647). A PR in a `plan_repos`
  repository whose body carries `<!-- alissa-discovery v1 -->` on a line of
  its own and whose every changed path is under `knowledge-base/` is a
  `SKIPPED` decision: no reviewer session, so no review task. One
  activity-comment line per head says why (ledger kind
  `activity-discovery-skip:<head>`).
  - The skip sits beside the `authors` filter in `evaluate`: below every
    branch that finishes a started round, above every one that numbers or
    starts one.
  - A marked PR touching anything else, an empty diff, or a file list that
    cannot be read in full (error, or GitHub's 3000-file cap) is reviewed
    under the **code directive**, unchanged. Throttling still backs the poll
    off.
  - New `GitHub.pull_request_files` (paged, renames count both names,
    `TruncatedListing` at the cap).
  - New fleet flag `discovery_review` (`ALISSA_REVIEW_DISCOVERY_REVIEW`,
    default off): on, every discovery PR is reviewed like any other.
  - Code, plan and fix directives are byte-identical.
  - **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.17.

## 0.31.16

- **A container restart no longer crash-loops on the worker's pidfile, and a
  failed fork is named** (issue #169; origin TASK-1697240747, implementation
  TASK-440003550). Port of the devloop outage of 2026-10-13, where a poll's
  `gh` fork hit the cgroup's `pids.max` (`BlockingIOError: [Errno 11]`) and
  every restart then died on `✗ A worker is already running (pid 240)`.
  - **Entrypoint step 4** removes `worker.pid` and `worker.root` under
    `${XDG_STATE_HOME:-$HOME/.local/state}/alissa` before
    `alissa worker start` (daemon role only), unconditionally and never
    fatally, with one log line naming the pid the file held. A restart keeps
    the container filesystem, and the old pid is often live again in the new
    pid namespace. New `docker/claude/tests-entrypoint-worker.sh`, run by
    `check-entrypoint`.
  - **`proc.run` folds an `OSError` from `subprocess.run`** (a child that
    could not be started: `EAGAIN`, `ENOENT`, …) into
    `CommandError(argv, -1, "could not start <argv0>: <ERRNO>: <message>")`,
    the original kept as `__cause__`. `run_forever` already survived it
    (issue #62); now the poll-failure line and the firewall streak name it.
  - **Version**: `version` and `ARG REVLOOP_VERSION` move to 0.31.16.

## 0.31.15

- **The workspace janitor** (issue #167; origin TASK-1483369441,
  implementation TASK-1683832168). Reviewers write scratch under their own
  checkout and never delete it, and nothing else did either: on 2026-10-12
  the Alissa fleet's shared volume was 76% full with 169
  `main/.review-scratch-pr<N>-r<round>/` folders (27 GB) and ~5 GB of
  `REVIEW-*` checkouts.
  - **`janitor.py`, on by default**, runs at the end of a pass every
    `janitor_interval_minutes` (10; `0` = every pass). Under each hub (a
    workspace child holding `.source`) it removes `main/.review-scratch-*`
    and `REVIEW-*` directories — direct children, never symlinks, nothing
    else — whose newest mtime (folder or a direct child) is older than
    `janitor_grace_minutes` (1440), then runs `git worktree prune` in
    `.source`.
  - **Never a live round's folders**: a PR with a live reviewer session or an
    open ledger round (unreaped spawn inside the stale-round window, or an
    owed verdict post) keeps its scratch folders and its review task's
    `REVIEW-<task>` checkout; a held round with no known review task keeps
    every `REVIEW-*` in its hub; an unlistable roster skips the sweep.
  - **One INFO line per sweep** (count and bytes freed) and **one WARNING**
    when the workspace volume is at or above `janitor_warn_pct` (80; `0` =
    never). `dry_run` removes and prunes nothing and logs each would-be
    removal.
  - **Config**: `janitor_enabled`, `janitor_grace_minutes`,
    `janitor_interval_minutes`, `janitor_warn_pct` — file, CLI
    (`--janitor`/`--no-janitor`, `--janitor-grace-minutes`,
    `--janitor-interval-minutes`, `--janitor-warn-pct`) and environment
    (`ALISSA_REVIEW_JANITOR_*`, which wins; blank falls through).
  - **Fleet vitals carry `diskUsedPct`** (the workspace volume's used
    percent, `null` when unreadable); a Studio whose schema predates it is
    resent the snapshot without it, like `idle` and `config`.
  - The comment above `_REVIEWER_RULE` now describes the janitor instead of a
    prune that did not exist; the rule's text is unchanged.

## 0.31.14

- **Round events carry the PR's closing issue and origin task** (issue #165;
  origin TASK-1605699690, implementation TASK-1038246216). Studio's fleet
  smoke links loop events to the canary through `issueNumber` /
  `taskNumber`, and revloop's round events carried only `prNumber`, so a
  reviewer giving up on the canary (`round.capped`, `round.abandoned`) was
  invisible to SM8 until its 2-hour timeout.
  - **Read once, at spawn, onto the `spawns` row** (two new nullable
    columns, `issue_number` and `task_number`, ALTERed into an existing
    ledger on open): the same-repo issue the PR body closes, and the origin
    task its `Origin task: TASK-<n>` line names. A mention, a cross-repo
    close or two different closes is no issue — never a guess.
  - **Stamped on `round.spawned`, `round.verdict`, `round.abandoned`,
    `round.capped` and `checks.held`** as top-level `issueNumber` /
    `taskNumber` (the loop-ingest API's own correlates), from the event's
    round's spawn row or else the PR's newest. Omitted when unknown, so a PR
    naming neither emits the same payload as before; dedupe keys are
    unchanged, so a backfill lands as duplicates.

## 0.31.13

- **The console binds dual-stack** (issue #163; origin TASK-386369234,
  implementation TASK-264038985). Railway's private network resolves
  `<service>.railway.internal` to IPv6 only, and the container's console
  listened on `0.0.0.0` (IPv4), so orcloop's flow watchdog and seat parking
  got `Connection refused` while the public URL kept working.
  - **`make_server` takes an IPv6 literal**: a host containing `:` gets an
    `AF_INET6` socket, with `IPV6_V6ONLY` cleared so `::` also accepts IPv4
    clients (as v4-mapped peers) whatever the host's
    `net.ipv6.bindv6only`. An IPv4 address or hostname keeps the stdlib
    `AF_INET` default, so `0.0.0.0` behaves exactly as before.
  - **The entrypoint binds `::` by default**, overridable at runtime with
    `ALISSA_UI_HOST` (`0.0.0.0` restores the IPv4-only bind). Both its log
    lines and the sidecar's `serving on` line print the real bind, IPv6
    literals bracketed (`[::]:8080`).
  - An image pinned below 0.31.13 must set `ALISSA_UI_HOST=0.0.0.0`: the
    older sidecar cannot bind `::` and exits at start (logged by the
    entrypoint's monitor).

## 0.31.12

- **The `config` block on the fleet-vitals snapshot** (issue #159; origin
  TASK-1127468277, implementation TASK-427421490) — the revloop part of lane
  L9 of the Studio design `docs/design/managed-dark-factory-provisioner.md`
  (§1.4, §2.7), mirroring devloop 0.8.38. The smoke's SM2–SM4 compare what
  Studio provisioned with what each seat derived; this release gives the
  reviewer seat's word.
  - **`{feedOwnerActorId, repos, reviewersRequested, ghLogin}`**: the
    bodies-of-work authority under `repos_source: bows` (null in static
    mode, or when several owners are trusted), the effective allowlist the
    last feed refresh bound (sorted case-insensitively), an empty
    `reviewersRequested` (the reviewer seat requests no reviewer; the key
    keeps the block one shape across seats) and the reviewer identity's
    own GitHub login. Read off the config the watcher RUNS on, not the boot
    config the pusher was built with.
  - **No secret.** The block is built from typed config fields, and any
    value carrying a credential the process holds (`GH_TOKEN`,
    `GITHUB_TOKEN`, `ALISSA_API_TOKEN`, `ALISSA_UI_PASSCODE`, the
    Anthropic/Claude credentials, and the variable `reviewer_token_env`
    names) is blanked before sending, with a WARNING naming the field only.
  - **Daemon only.** The console's out-of-pass push (the drain handshake)
    leaves the block out: that process never resolves the feed authority
    nor refreshes the allowlist. A derivation that fails costs the block,
    never the snapshot.
  - **An old Studio still gets its vitals.** Until Studio's schema carries
    the block (lane L5), a strict 400 naming `config` is answered like the
    `idle` one: resent without it, left out for an hour, then offered again.
    A 400 naming both blocks drops both in one resend; the match is on the
    whole word, so a message merely containing "configuration" is an
    ordinary failure.

## 0.31.11

- **Seat parking for the reviewer seat** (issue #157; origin TASK-1827515064,
  implementation TASK-193024056) — lane L5 of the Studio design
  `docs/design/managed-dark-factory-seat-parking.md` (§2.1, §2.2, §2.4), the
  devloop L4 contract for rounds. A leaf: nothing changes in production until
  orcloop (lane L6) calls the drain and reads the block.
  - **The idle block** `{asOf, passAt, owed, live, managed, queued, timers,
    drainedAt}` on the console's `GET /api/state` (`idle`) and in the
    fleet-vitals snapshot. Every `Decision` now carries an owed verdict and an
    optional seat-owned timer, recorded on the poll snapshot's stage, so the
    block costs no GitHub call. Owed: a round spawned, queued for a slot,
    held on CI (`checks_hold` timer), held by the drain or in flight inside
    its stale window (`stale_window` timer); a verdict still to post
    natively; an escalation posted this pass; the post-verdict cooldown
    (`stale_window` timer); a round with no hub or no review task; an
    evaluation that failed. Settled: converged, capped, already
    stability-held, waiting on a fresh re-request, out of scope. Unknown is
    never idle: no pass yet is `owed: null`, an unlistable roster or queue is
    a null count. `live` / `managed` follow the vitals `sessions` rule;
    `queued` counts undispatched `alissa tmux queue` items.
  - **The drain.** `POST /action/drain {ttlS, reason}` and
    `POST /action/undrain`, behind the passcode session and the CSRF token,
    audited. The drain raises the flag first, then reads the block; if D2 is
    broken or a round spawn holds a claim it lowers the flag and answers
    `drained: false` with `refusals`. If it holds, it pushes a vitals
    snapshot carrying `idle.drainedAt` before it answers (`vitals:
    pushed|failed|skipped`). `ttlS` defaults to 300 and is capped at 900; a
    bad `ttlS`/`reason` is a 400, an unreachable `state.db` a 503.
  - **Round spawning honours it.** The one spawn path (`_spawn`) passes the
    drain gate before any side effect — hub add, `alissa tmux queue add`,
    census, ledger row, activity line. A drained round is `QUEUED` with the
    `drained` stage: owed, no spawn row, no round number burned, and kept out
    of the slot-gate stall summary. Claim and drain are serialised by one
    `BEGIN IMMEDIATE` transaction on each side (`spawn_claims`,
    `seat_drain`). Dry-run reads the flag and claims nothing.
  - **TTL and boot.** The flag is one `seat_drain` row with an absolute
    expiry; `run_forever` clears it and every spawn claim at boot (never in
    dry-run, and not in the `--once` / `--pr` one-shots).
  - **Studio compatibility.** Until Studio's strict vitals schema carries
    `idle` (lane L3), a 400 naming `idle` makes the pusher resend without the
    block and leave it out for an hour.

## 0.31.10

- **`round.verdict` is posted for every verdict of record** (issue #155;
  origin TASK-934123099, implementation TASK-1627052337) — lane L10 of the
  Studio design `docs/design/loop-operator-surface.md` (§1.3, §6.4). Until
  now the kind derived only from `verdict_posts`, the native-fallback
  obligation record, so a fleet whose sessions post their own reviews
  emitted none. Every `round.verdict` now carries the six data keys
  `verdict`, `headSha`, `readiness`, `readinessClass`, `contractVersion`
  and `taskRef` (null where unknown) and is keyed on
  `(repo, pr, round, head)`.
  - **The ledger row** is one `round-verdict:` ping per (PR, round)
    (`loop_events.round_verdict_kind`), written by the native post at post
    time and, for a round the SESSION closed, on the first pass that sees
    the envelope and the session's review together. First record wins; a
    dry run writes none. A native post's `verdict_posts` row and its ping
    derive ONE event.
  - **Session-closed rounds are found off the spawn ledger**, not only
    through the review-requested search: a session's own review consumes the
    request, so its PR leaves the search as the round closes, and a terminal
    round (the final approve, an un-re-requested `request_changes`) would
    never be seen. `sweep_round_verdicts` runs every poll after the evaluate
    loop over the newest spawn row per PR within 24 h that has no
    `round-verdict:` row and that the search did not return. It reads the
    review task by the ledger's ref (a validated task is still readable), and
    fetches the PR and its reviews only once the round's envelope has landed.
    Telemetry only: never fatal to the pass.
  - **The head** of a session-closed round is the review the round count
    reaches (`countable_rounds`), not the newest review — which is the next
    round's while its session has reviewed but not yet written its envelope.
  - **`verdict` is what GitHub holds**: a native approve the CI gate
    downgraded reports `request_changes` or `comment`, not `approve`.
  - **Readiness** is what the approve carries: the native post's trailer
    read back with the trailer grammar, or the session envelope mapped
    through the same fail-closed rule — so an approve whose envelope names
    no readiness is `operator` with `readinessClass: "unclassed"`. A
    `request_changes` (or an approve the CI gate downgraded) carries null.
    A plan PR reads its `Commit-Readiness`.
  - **`contractVersion`** is the envelope's `Contract: v<n>` line — the `v`
    required, so prose like `Contract 3 criteria` sets nothing
    (`alissa.parse_contract_version`, on `VerdictEnvelope.contract_version`);
    null until reviewers record it (design lane L11). `TaskDetail` now carries
    the newest envelope whole, so the session path costs no extra task read.
  - `taskRef` is the review task, as on `round.spawned`.
  - A `verdict_posts` row that predates the verdict column now carries
    `data.verdict: null` instead of omitting the key.

## 0.31.9

- **Every reviewer spawn is stamped with the origin task and the repo**
  (issue #153; origin TASK-98337484, implementation TASK-1158257469) — the
  revloop part of the Studio loop cost meter's lane L4
  (`docs/design/loop-cost-meter.md` §2.3, §2.4), mirroring devloop's merged
  lane (devloop issue #149, PR #150). The enqueue is `alissa tmux queue add …
  --task TASK-<origin> --repo <owner/name>` (repo lowercased), so the Studio
  session row carries the origin as `focusTask` and the repo from its first
  second; the reviewer's own `current_task` write of its review task may
  follow and win, which the meter already resolves.
  - **`Alissa.enqueue_reviewer`** gains `repo`, and its `task_ref` now means
    the ORIGIN (it used to carry the review task as `--task`, unconditionally).
    The flags go only on a CLI whose `queue add --help` lists BOTH
    (`accepts_spawn_stamps`: probed once per process and memoized; a probe
    that cannot run is not memoized and that spawn goes unstamped). A CLI
    with the older `--task` but no `--repo` — 0.3.0 — gets neither. A dry run
    runs nothing, the probe included, and logs the stamps it would pass.
  - **Origin** (`loop.review_origin_task_ref`): the review task's CR2 title
    (`Review PR <org>/<repo>#<n> (TASK-<origin>)`) first, then the PR body's
    `Alissa-Task:` or `Origin [Alissa] task:` line — never the
    `Implementation task:`. None found (a plan PR, a bare body): `--repo` alone.
  - Ledger rows (the spawn row keeps the review task) and the `round.*` loop
    events derived from them are unchanged.
  - `ARG REVLOOP_VERSION` follows the version file (the `dockerfile-pin-sync`
    rule since 0.31.8).

## 0.31.8

- **The seat image is published to GHCR on every release** (issue #151;
  origin TASK-1046190284, implementation TASK-234076312) — the pilot for the
  fleet's published images, written to be copied by orcloop, devloop and
  genloop (seat-specific values at the top of the workflow).
  - **`image-publish.yaml`.** On a pull request merged into `main` that
    touches `alissa-tools-github-revloop/**`, `docker/**` or the workflow:
    read the version file at the merge commit; wait (bounded, 15 min, loud
    on timeout) until PyPI serves `alissa-tools-github-revloop==<version>`;
    exit green without pushing if `ghcr.io/ali-fhr/alissa-dark-factory-revloop:<version>`
    already exists (an unclassifiable registry answer fails the run rather
    than risk an overwrite); build `docker/claude/Dockerfile` for
    `linux/amd64` with `--build-arg REVLOOP_VERSION=<version>` and the OCI
    `source` / `version` / `revision` / `title` / `description` / `licenses`
    labels; run `tests-image-contract.sh` against that image; push
    `:X.Y.Z`, `:X.Y`, `:X`; read the digest back and write it with the
    ready-to-paste `<tag>@sha256:<digest>` pin to the job summary.
    `packages: write` on the publishing job only; `GITHUB_TOKEN` the only
    credential; nothing runs on unmerged code.
  - **One version axis.** `check-version-bump.yaml` now requires a version
    bump for `docker/**` changes (the image is published under that number
    and an existing tag is never overwritten), and its new
    `dockerfile-pin-sync` job fails any pull request on which the
    Dockerfile's `ARG REVLOOP_VERSION` default differs from the version
    file. The ARG moves from `0.29.0` to the version file's value.
  - **`check-image.yaml`** builds the pull request's Dockerfile at the
    newest *published* release when the pinned one is not on PyPI yet (a
    release pull request), and says so; the release build is
    image-publish's. `tests-image-contract.sh` gains two env overrides for
    that: `REVLOOP_VERSION` (build-arg + expected installed version) and
    `IMAGE_PREBUILT=1` (assert an existing image instead of building one).
    `tests-entrypoint-config.sh` now asserts the ARG equals the version
    file, where it used to assert a feature PR left the pin alone.
  - **Docs.** `docker/claude/README.md` gains *Published image* — image
    name, tag scheme, labels, the publish order of events, `docker run`
    with the runtime env contract, and the operator lever: pin Railway to
    `ghcr.io/ali-fhr/alissa-dark-factory-revloop:<version>@sha256:<digest>`
    instead of bumping `REVLOOP_VERSION`.
  - **Publish ordering (review round 1).** `:X.Y` / `:X` are pushed before
    `:X.Y.Z`, so the version tag the existence check keys on is the commit
    marker and a re-run after a partial push re-pushes all three; the
    `concurrency` group sits on the `publish` job (the PyPI wait and unmerged
    closes stay out of it) and its one-pending-run limit is documented.
    `check-version-bump.yaml` ignores an empty `image_prefix` instead of
    matching every path. README *On Railway* and the Dockerfile name the
    release-merge race of a Dockerfile-source deploy against PyPI.
  - **Operator, after merge:** confirm the first *Container Image Publish*
    run; set the GHCR package `alissa-dark-factory-revloop` to public;
    verify an anonymous manifest pull; switch `dark-revloop-shared` to the
    image source pinned by digest. Out of scope here by design.

## 0.31.7

- **Plan PRs get a plan directive, a plan-lint gate and a `Commit-Readiness`
  trailer** (issue #148; genloop design `docs/design/genloop.md` v0.2 in
  `ali-fhr/studio.alissa.app`, D8, D18, §6, §7.1, lane L4; origin
  TASK-2001160633, implementation TASK-1824369549).
  - **Four signals, or it is code.** A PR is a plan PR only when its
    repository is in `plan_repos`, its author in `plan_authors`, its head ref
    matches `^PLAN-\d{8}T\d{6}Z-[a-z0-9-]+$` and its body carries
    `<!-- alissa-genloop:plan v1 -->` on a line of its own
    (`loop.plan_signals` / `loop.is_plan_pr`). Any other PR keeps the code
    directive, trailer and events byte for byte.
  - **The plans repository is configuration.** `plan_repos`
    (`ALISSA_REVIEW_PLAN_REPOS`, default `<owner>/alissa-dark-factory-plans`
    — the repository name under any owner) and `plan_authors`
    (`ALISSA_REVIEW_PLAN_AUTHORS`, default empty = **no plan PRs**,
    fail-closed); `|`/`,`-separated env rails that win over the file, blank
    falls through, malformed entries refused at load. A test proves no
    plans-repository literal survives in the package outside `config.py`.
  - **The round waits for `plan-lint`.** A plan round is held as the
    ordinary pre-spawn `checks.held` until the `plan-lint` check run on the
    head concluded `success` — missing, running, failed, skipped, neutral or
    unreadable all hold, unbounded — and no session spawns
    (`ReviewWatcher._gate_spawn_on_plan_lint`). `CheckRollup` now carries
    every context it read (`contexts`).
  - **The plan directives.** `PLAN_ROUND_1_DIRECTIVE` /
    `PLAN_ROUND_K_DIRECTIVE` beside the code ones in `loop.py`: the
    `alissa-code-review` protocol with the plan rubric of
    `alissa-code-review:references/plan-directive.md` (quoted by path), the
    six questions in order (`PLAN_RUBRIC`, byte-pinned; both templates pinned
    by digest), no automatic rule (the mechanics are the lint's), target code
    read with `gh api` / `gh search code` / `gh issue list` / `gh pr list` and
    never cloned, wrong scopes and dependencies as `[major]`, and the review
    task titled `Review plan <owner>/<repo>#<n> (<plan id>)` downstream of
    nothing (the id from a body `Alissa-Plan:` line in the id grammar, never
    quoted otherwise). The task search and `alissa-pr-review` match
    `Review plan …` titles (`alissa.review_task_title_pattern`).
  - **`Commit-Readiness`.** `alissa.COMMIT_READINESS_CLASSES` (eleven, in
    severity order, the first six never auto-commit), `parse_commit_trailer`
    / `parse_commit_readiness` (the Merge-Readiness grammar with the other
    key; a class on an `auto` line is refused whole), the envelope's
    `commit_readiness` pair, and `loop.commit_readiness_trailer`: a plan PR's
    native approve carries `Commit-Readiness:` and never `Merge-Readiness:`,
    and an envelope with no line posts the unclassed
    `operator — envelope carries no Commit-Readiness line`. A session-posted
    plan approve is observed for the same trailer.
  - **`data.kind: "plan"`.** The gate records a `plan-round:<n>` ping, and
    every round event of that round (`round.spawned`, `round.verdict`,
    `round.abandoned`, `round.capped`, `checks.held`) carries
    `data.kind: "plan"`; code rounds carry no `kind`.
  - **Operator, after merge:** re-pin `REVLOOP_VERSION`; set
    `ALISSA_REVIEW_PLAN_REPOS=ali-fhr/alissa-dark-factory-plans` and
    `ALISSA_REVIEW_PLAN_AUTHORS=<genloop login>` once that login exists.

## 0.31.6

- **A reviewer refused by Claude is a named `auth.rejected` loop event, not
  a silent stale round** (issue #146, devloop #140's lane ported; Studio
  design `managed-dark-factory-claude-auth.md` §2.6, lane L5; origin
  TASK-2055621468, implementation TASK-1389509388). Two detectors feed one
  signal:
  - **The pane detector.** `prompts._AUTH_REJECTED_RE` beside
    `_LOGIN_EXPIRED_RE` matches the five documented 401 wordings
    (`API Error: 401`, `Invalid authentication credentials`, `Invalid API
    key`, `OAuth token has expired`, `OAuth token revoked`) as a new
    `auth_rejected` account kind, with `matched` (`api_error_401` /
    `invalid_api_key` / `oauth_expired` / `oauth_revoked`); the existing
    `login_expired` banner is the same signal (`matched: "login_expired"`).
    The classifier is devloop's byte for byte, including its two review
    rounds' rules for telling Claude Code's own `⎿ API Error: 401` row from
    a reviewer quoting the wording.
  - **The first-turn death check.** A reviewer session this ledger spawned
    inside its round's first stale window whose pane's current command is a
    shell (`alissa.SHELL_COMMANDS`, read with `Alissa.pane_command`) has its
    last lines captured **once** and read by `prompts.classify_exit`
    (`source: "exit"`); a match is re-asserted from memory while the pane
    stays a shell, and no match is the ordinary "died, not auth" and emits
    nothing new.
  - Either finding runs the `login_expired` row: the PR is paged once per
    kind per six hours (the page names the `auth_rejected` remedy), new
    reviewer spawns are held, and the one-hour expiry kills the session and
    ages its spawn row so the stale-round edge re-enters **the same round**
    — no verdict was submitted, so an auth death never burns a round number.
  - **The event.** One `auth-rejected:` ping row per session, written at
    observation, derives `auth.rejected` (`seat: "revloop"`, `prNumber`,
    `round`, `session`, a fixed `reason`, dedupe key
    `revloop:auth.rejected:<session>`) with devloop's `data: { status: 401,
    source, matched, envName, tokenSuffix }`. `envName` is which of
    `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` the container carries,
    read by name; `tokenSuffix` is its last four characters and nothing
    more, captured when the refusal is seen so a later backfill still names
    the token that was refused. `observe` mode and dry-run write no row.
  - No config key. After merge the operator re-pins `REVLOOP_VERSION` on
    `dark-revloop-shared`.

## 0.31.5

- **The directive says what to do when no class row fits, and the envelope
  keeps the class in one place** (follow-up to PR #143 round 1, issue #142;
  origin TASK-173324447, implementation TASK-1831487098). The class enum is
  closed, and the round-1 review noted that a directive which makes the class
  mandatory but never says what to do when **no row applies** would push a
  reviewer to shoehorn such a hold — a dependency change, a deleted or
  renamed public surface, a waived `[major]`, a judgment residual, an
  operator gate that is a human action — into the nearest row, which for a
  vague reason is one of the `unverified-*` pair the merge policy may merge
  unattended. Both round directives now name the way out: **no row, no
  class** — an unclassed operator line is the correct hard hold, never a
  failure. `test_readiness` pins the sentence and its named triggers next to
  the exactly-once enum check; the README (*The operator class*) and
  `docker/claude/README.md` carry the rule.
  - `VerdictEnvelope.readiness_class` is removed. Nothing read it: the
    native trailer copies the reason whole, and the narration re-derives the
    class from the emitted line with `parse_trailer`, so the field was a
    second copy of one fact with no consumer. The class is a function of the
    reason (`classify_readiness_reason`); `parse_readiness` and
    `parse_trailer` still return `(value, reason, klass | None)`. No config
    key; the grammar, the enum and the consumer regex are unchanged.

## 0.31.4

- **Classed `Merge-Readiness`: `operator — <class>: <reason>`** (issue #142,
  origin TASK-173324447). The reviewer's operator judgment was binary in
  effect — `auto`, or `operator` with a prose reason the merge edge could
  not act on. Of 14 operator verdicts on the last ~40 studio PRs, 3 named
  real merge risk and 11 named validation work the human does at gate 2
  anyway; the orchestrator held all 14 alike. The operator reason now
  **leads with one token from a closed, severity-ordered enum** —
  `schema-migration`, `data-backfill`, `secrets-env`, `infra-deploy`,
  `billing`, `security`, `unverified-ux`, `unverified-runtime`,
  `release-act` — so the orchestrator's forthcoming merge policy (its own
  task) can merge the second kind and keep holding the first. Rules: exactly
  one class, the **most severe** applicable row (top of the table wins);
  `auto` never carries a class; an operator line whose reason leads with no
  recognised token is still valid grammar and reads as **unclassed** — the
  consumer's hard hold (fail closed), so a reviewer that forgets the class
  loses throughput, never safety. The consumer regex is unchanged: the class
  rides inside the reason group.
  - `parse_readiness` and `parse_trailer` (`alissa.py`) return
    `(value, reason, klass | None)`; `READINESS_CLASSES` is the enum in
    severity order, `classify_readiness_reason` reads the class off the
    cleaned reason, and `clean_readiness_reason` keeps the prefix intact so
    the native trailer stays byte-equal to the envelope's line, class
    included. `VerdictEnvelope` gains `readiness_class`. The envelope-less
    fallback (`operator — envelope carries no Merge-Readiness line`) carries
    no class.
  - Both round directives (`_MERGE_READINESS_LINE`) state the operator form,
    the compact table (each token exactly once — pinned by test), the
    most-severe rule and the reasoning that makes honest classification the
    reviewer's interest ("unverified-* holds are validation work, not merge
    risk"); the envelope-less fallback is named as `operator` with no class.
  - The round-close log line and activity row (daemon-posted path) and the
    session-posted observation (issue #134) name the class:
    `class=<token>` on a classed operator, `class=unclassed` on one without,
    nothing on `auto`.
  - README (*The `Merge-Readiness` trailer on a native approve* → *The
    operator class*) and `docker/claude/README.md` (*The `Merge-Readiness`
    class the reviewer writes*) document the enum, the most-severe rule and
    unclassed = hard hold. New `test_readiness.py`: every class through both
    parsers and both dash separators, the unclassed and near-miss shapes,
    the directive's one-statement table, byte-equality of the copied native
    line, the class-free fallback, and the class on every narration surface.
  - Not in this release: the `alissa-code-review` skill's own envelope line
    (`references/verdict-envelope.md`, `references/merge-readiness.md`) still
    reads `operator — <reason>`; it lives outside this repository and is the
    operator's follow-up. No config key.

## 0.31.3

- **The shell guard, the waiting marker and the prompt responder on the
  reviewer seat** (issue #138, origin TASK-1910446095; the reviewer-side port
  of devloop W1 — PR #126 / issue #125 — and W2 — PR #128 / issue #127 — with
  the seat difference the issue names and nothing else invented). A reviewer
  parked on an interactive Claude Code prompt read ALIVE forever: the
  stale-round probe declined to respawn over a live session every poll (the
  sentinel's corpus records `wedge-dialog:revloop:pr808-r10`), and the only
  responder was a human over `railway ssh` + `tmux send-keys`.
  - **Prevention (W1, byte for byte).** The image ships devloop's three
    Claude Code hooks at `/usr/local/share/alissa/hooks/`: `guard-shell.py`
    (`PreToolUse` on `Bash`; denies, with an instructive reason, an
    `rm`/`rmdir` on a glob, a variable, a substitution, `~`, `/`, `.`,
    `..`, an outside-cwd operand, the workspace root, a hub, a hub's
    `.source` subtree or `main/`, across compound commands and reserved
    words, fail-open), `note-waiting.py` (`Notification`
    `permission_prompt|idle_prompt` → `${ALISSA_WAITING_DIR:-/workspace/.waiting}/<tmux
    session>.json`) and `clear-waiting.py` (`UserPromptSubmit`,
    `PostToolUse`). The entrypoint's 3a seeding MERGES them into
    `~/.claude/settings.json` and `$CLAUDE_CONFIG_DIR/settings.json` —
    idempotent, foreign hooks kept in place, stale registrations under the
    image-owned dir pruned, `ALISSA_SHELL_GUARD=off` skips the guard AND
    removes one a previous boot persisted. The image contract asserts the
    hook bytes, mode, owner, one deny + one pass in the image's python and
    both registrations; `tests-hooks-guard.sh` (the same deny/pass table)
    runs as the new `hooks-guard` CI job. Both round directives carry
    devloop's shell rule word for word plus the reviewer's own line: *"You
    never push and never delete: a reviewer that needs scratch files writes
    them under its own checkout and leaves them."*
  - **Cure (W2, same kinds, verbs, keys and knob names).** New `prompts.py`
    (classifier + policy, devloop's verbatim); `Alissa.capture_pane` /
    `pane_path` / `send_keys` over raw `tmux -S $TMUX_TMPDIR/tmux-<uid>/default`
    with the allowlisted key enum (`Enter`, `Escape`, `1`, `2`, `3`, `Down`,
    `Up`) and the console's session-name rule (`alissa.SAFE_SESSION`, stated
    once); the roster's real tmux name rides on `ManagedSession.session`.
    Every poll, on the sweep's post-reap roster (every ALIVE session of this
    daemon's own grammar — its spawns and the skill's `review-pr-<n>`
    rounds — never a foreign session), a waiting marker OR a session quiet
    past `prompt_quiet_seconds` triggers capture → classify → decide → act;
    re-capture after 3 s; `prompt_responder` = `on` | `observe` | `off`;
    `prompt_quiet_seconds`, `prompt_kill_minutes`, `prompt_max_answers`,
    `waiting_dir` with devloop's floors. **The seat difference:** the
    "own worktree" a `dangerous_rm` target is measured against is the
    reviewer's `REVIEW-<task>` checkout (marker cwd — an observation, so a
    cwd anywhere else, `main/` included, declines outright; then the spawn
    row's task ref — an assumption, so it contains an absolute target only
    and never serves as the base of a relative one; then the pane path) —
    inside it `accept`, anything else `decline`; the reason strings stay
    devloop's so the sentinel reads one vocabulary. Narration is one line
    on the PR's marker-identified
    **Review-loop activity** comment (`prompt-answered: dangerous_rm →
    accept (target inside worktree) · target REVIEW-TASK-9/build · 14 s
    after it appeared`) and one `escalation.prompt` loop event (`prompt:`
    ping rows; `escalation.prompt_page` for `prompt-page:` rows) — never
    pane text beyond the scrubbed signature. Account-level kinds
    (`login_expired`, `usage_limit`, `out_of_credits`) press nothing: one
    operator page per kind per 6 h on the session's PR and a **hold on new
    review spawns** through the spawn gate (`prompt-held` stage; live
    rounds keep running; the hold expires into a kill after 1 h on one
    pane). **A reviewer killed by the ladder never consumes a round**
    (pinned): the kill ages the round's spawn row past the stale window, so
    the stale-round edge re-enters THE SAME round next pass, and the cap
    counts verdicts (`completed`), not attempts. The stalled comment now
    ends with what the responder classified the pane as. Dry-run
    classifies and logs, sends nothing, kills nothing, pages nobody, and
    keeps its sighting ladder in memory (the `_dry_run_drift` split) so a
    diagnostic pass can never advance production's clock.
  - **Console parity.** `GET /api/pane?session=<name>` (last 40 lines,
    scrubbed, plus the classification) and `POST /action/answer {session,
    verb}` with `verb` ∈ `accept | decline | escape` (`409 not_waiting`, `409
    not_answerable`), both behind the existing passcode + CSRF gate;
    `/api/state` gains `waiting: [{session, kind, since, sightings,
    answers}]`; a *Waiting on a prompt* panel with Pane / accept / decline /
    escape buttons, a Pane button on every roster row, and `prompt-page`
    rows in the operator inbox (linked to the PR). Scope as devloop's: any
    managed session for the operator, own sessions only for the daemon; the
    `answer` audit line records `managed` like the kill trail does.
  - **Review round 1 (PR #139).** A marker cwd outside a `REVIEW-` checkout
    now settles a `dangerous_rm` as `decline` instead of yielding to the
    named checkout (the spawn cwd `main/` was resolving relative targets
    into the shared mirror); the named leg contains absolute targets only.
    `prompt_responder = off` clears the sighting ladder, so the waiting
    panel empties instead of freezing. The per-act `prompt:` ping rows of a
    session that left the roster are dropped once per pass
    (`State.prune_pings`); the hooks join the style matrix.
  - **Container.** `ALISSA_PROMPT_RESPONDER`, `ALISSA_PROMPT_QUIET_SECONDS`,
    `ALISSA_PROMPT_KILL_MINUTES`, `ALISSA_PROMPT_MAX_ANSWERS` and
    `ALISSA_WAITING_DIR` render pass-through (skew-gated on this release)
    into `revloop.config.json`; `ALISSA_SHELL_GUARD` and `ALISSA_WAITING_DIR`
    are read by the entrypoint/hooks at run time. Docker README, README
    (*Behaviour* rows, *The prompt responder*, settings and telemetry
    tables, console, tests), example config.
  - **Tests.** `test_hooks_guard.py` + `tests-hooks-guard.sh` (96 shell
    assertions: devloop's table, the reviewer's `REVIEW-*` cwd rows),
    `test_entrypoint_hooks.py`, `test_prompts.py` (devloop's fixtures
    verbatim, the checkout as the worktree), `test_alissa.py` (the raw tmux
    surface), the responder wiring in `test_loop.py` (marker/quiet
    triggers, foreign sessions never read, observe/dry-run send nothing,
    narration + event rows, the account hold through `poll_once` and its
    expiry, the ladder and the cap ending in the daemon's kill, **the
    round-cap pin**), console (`/api/pane`, `/action/answer`, CSRF, 409s,
    `waiting`, the inbox split), state, loop-events, config, directives,
    and the renderer's shell suite.

## 0.31.2

- **Pre-trust hubs in bows mode; classify the first-run dialog as a wedge**
  (issue #136, origin TASK-683998090; the reviewer-side sibling of devloop PR
  #124 / issue #123). The entrypoint pre-trusts Claude Code's per-directory
  *"trust this folder?"* gate only for hubs it can name at boot, and under
  `repos_source: bows` `ALISSA_REVIEW_REPOS` is empty — so the first review on
  a repo the daemon hub-ifies at review time started claude in an untrusted
  `{hub}/main`, parked on the dialog, and the stale-round probe read the live
  tmux session as *"still active — not respawning over a live reviewer"* every
  poll. Three closures, the shape of devloop 0.8.24 with the reviewer's paths:
  - **Seed from the derived list.** New `trust.py`. After every refresh the
    daemon records the derived allowlist at
    `{workspace_root}/.alissa-derived-repos` (one `owner/repo` per line;
    `ALISSA_DERIVED_REPOS_FILE` relocates it) and pre-trusts `{root}/{repo}`
    and `{root}/{repo}/main` for each, hub-ified or not. The entrypoint's 3a
    seeding reads that file (and now trusts root + `main/` for the static
    list and every hub on disk, plus any `REVIEW-*` checkout), and its log line
    counts the derived repos it read.
  - **Seed at hub-ify time and before every spawn.** `_ensure_hub` trusts the
    hub root, `main/` (the spawn cwd) and the `REVIEW-<task>` checkout the
    review skill may create — immediately after `alissa code workspace add`
    and, for a hub that already exists, on every spawn. Load-then-update into
    both `~/.claude.json` and `$CLAUDE_CONFIG_DIR/.claude.json`, only ever
    adds `hasTrustDialogAccepted: true`, atomic, compare-and-swap against a
    concurrent claude rewrite (bounded retries, then one WARNING), rewrites
    nothing when every entry is present, never raises (a failed seed never
    costs the spawn), seeds nothing under dry-run.
  - **`wedged:first-run-dialog`.** On the stale-round branch, only when a
    successful listing names the round's session and it is not idle-finished,
    the pane is read (`alissa tmux tail`, 40 lines; new
    `Alissa.tail_session`). A pane *parked* on a gate — the accept option
    among the last non-blank lines, nothing but the gate's chrome below it,
    the question strictly above — is one WARNING per episode (ping kind
    `first-run-dialog:<session>` in production, a process-lifetime set under
    dry-run; a failed kill retries next poll at INFO),
    the round's own session killed, its hub seeded, one activity-comment
    line, and the round re-queued in the same pass exactly as a dead
    session's is (`reenqueued`, the `stale_reenqueued` bucket; the respawn
    site logs at INFO so the episode is one WARNING). Every other
    alive-but-idle pane — including one that merely quotes the gate's words —
    keeps the existing defer and `stalled` ping; the capture stays at DEBUG.
  - **Docs.** README (*Behaviour* row, *Sitting on the first-run dialog*, the
    bows-mode trust rule under *Deriving the allowlist*, *Tests*) and the
    docker README (trust rule under *claude auth*, the bows checklist, boot
    step 2b).
  - **Tests.** `test_trust.py` (merge, idempotence, never-remove, atomic
    write, compare-and-swap, derived-repos record, the reviewer path shape,
    the pane classifier with devloop #124's fixtures verbatim — boxed,
    numbered, accept-first, footer); loop tests (hub-ify seeds root / main /
    checkout before the enqueue, re-trust before every spawn, idempotent,
    dry-run, failed seed never costs the spawn; dialog → kill + seed +
    re-queue with one WARNING and the `stale_reenqueued` accounting; other
    panes, untailable panes, dead / unprobeable / idle-finished / fresh rows
    unchanged; failed kill retries; new episode warns again; dry-run; bows
    refresh records and trusts, failed first refresh and dry-run record
    nothing); `tests-entrypoint-config.sh` boots the real entrypoint with an
    empty `ALISSA_REVIEW_REPOS` and three derived repos (six trusted paths in
    both state files, an on-disk hub still trusted, the env override); the
    image contract runs the shipped seeding with one derived repo. A
    `conftest.py` autouse fixture points `HOME` / `CLAUDE_CONFIG_DIR` at
    scratch dirs for every test.
  - **Review round 1 (PR #137).** The wedge's one-WARNING gate recorded its
    ping-ledger row *before* the dry-run guard, so a `--once --dry-run` pass
    over the default state path silenced the WARNING production owed for the
    same episode; it now takes the identity-drift split (durable in
    production, process-lifetime in dry-run). The classifier's third leg read
    the option line itself and `Yes, I trust this folder` contains the old
    `trust this folder` marker, so for the trust gate the leg was
    self-satisfied; the markers are now the gates' question text (`quick
    safety check` / `is this a project you created` / the older `trust the
    files in this folder` / `bypass permissions mode`) and must stand
    strictly above the option line — stricter than devloop's `hubs.py`
    until devloop follows. `trust.read_derived_repos` (no production caller;
    the entrypoint parses the file inline) is dropped.

## 0.31.1

- **Session-posted verdicts carry the `Merge-Readiness` trailer too** (issue
  #134). 0.31.0 put the trailer on the native review only on the rounds where
  the daemon posts the verdict itself; on the normal path — the reviewer
  session submitting its own review — the body passes through nothing, and
  two post-0.31.0 approves (studio#1258, orcloop#111) reached the merge edge
  with no parseable line. Both round directives now require the session's
  OWN native review (every `gh pr review` form and the reviews-API POST) to
  END with the bare `Merge-Readiness: auto` or `Merge-Readiness: operator —
  <one-line reason>` line as its last non-empty line, byte-equal to the
  envelope's; `auto` only on an APPROVE of the reviewed head. The daemon now
  SEES it: the first poll that finds a reviewer-identity `APPROVE` on the
  current head reads the body with the trailer grammar and logs
  `readiness=auto|operator`, or — when no bare line parses (backticked, bold,
  bulleted or mid-sentence forms included) — one `WARNING` per (PR, head)
  (`… carries no Merge-Readiness trailer — the merge edge will hold it; the
  session must end its review body with the line (see directive)`) and a
  `readiness=missing` activity row. Observation only: no review is posted or
  edited and no round re-runs; a missing trailer is a hold on the merge edge,
  not a review failure. `REQUEST_CHANGES` never warns. The observer reads the
  newest reviewer-identity APPROVE on the head (a later `--comment` write-up
  by the same login does not hide it), emits before it records — the
  once-per-head flag lands only after the activity row did, so a failed row
  is retried next poll — and writes nothing under `--dry-run`. The guard is a
  nullable `readiness` column on the `verdicts` ledger row, migrated in
  place, stamped only with the review's own GitHub time (an unreadable stamp
  keeps the WARNING and skips the row rather than inventing a verdict at
  "now"). The trailer grammar (`parse_trailer`, `alissa.py`) is one regex shared
  by the emitter and the check; the daemon-posted path is otherwise unchanged.
  No config key.

## 0.31.0

- **`Merge-Readiness` trailer on native approves** (issue #130). Every native
  `APPROVE` review the daemon posts now ends with one line-anchored
  `Merge-Readiness: auto` or `Merge-Readiness: operator — <reason>` line, the
  last non-empty line before the hidden verdict marker, carried from the
  `- **Merge-Readiness:**` line of the reviewer's verdict envelope. An envelope
  without a parseable line posts `operator — envelope carries no
  Merge-Readiness line` (fail closed; the daemon never invents `auto`);
  `REQUEST_CHANGES`/`COMMENT` events — including an approve the checks gate
  downgraded — carry no trailer. Reasons are flattened to one backtick-free
  line of at most 200 characters. Both reviewer directives now ask for the
  envelope line; the round-close log line carries `readiness=…` and the
  activity row names it. No new config key.

## 0.30.1

- **Round admission: one round per re-request** (issue #128). A round on a
  head that already carries a verdict of record is queued only on a
  `review_requested` timeline event for the reviewer login **newer than that
  verdict**, and never inside the new `verdict_cooldown_s` (default 120 s) of
  it — the PR's `requested_reviewers` snapshot is a hint, no longer the
  trigger. Fixes the phantom round 2 on studio #1243, where the poll ten
  seconds after a `request_changes` verdict re-read the not-yet-consumed
  request and queued a second round on the same head. A push re-arms exactly
  as before. New ledger table `verdicts` (PR, head, posted_at) stamped from
  the daemon's native posts and from every reviewer-identity review observed
  on the current head; one INFO line per ignored request; the timeline is
  read at most once per candidate PR per poll, and a timeline that cannot be
  read — or runs past the 2,000-event bound — admits on the snapshot alone
  with a warning rather than wedging the PR. New config key
  `verdict_cooldown_s` / flag `--verdict-cooldown-s`.
