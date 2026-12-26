"""Daemon configuration.

Settings come from three layers, later winning over earlier:

1. the defaults on `Config`
2. a JSON config file (see `resolve_config_path`)
3. CLI arguments

Two keys add a fourth layer above them all — the environment. `task_list_bow_id`
(`ALISSA_REVIEW_TASK_BOW`, see `env_task_list_bow_id`) has it because it is the
one key a second entry point needs: `alissa-pr-review` builds its own `Alissa`
client with no config file and no argv of the daemon's, so an id that lives only
in the file or the flags reaches the poll loop and silently misses that call
site. `loop_events_enabled` (`ALISSA_REV_LOOP_EVENTS_ENABLED`, see
`env_loop_events_enabled`) has it because a container deployment toggles
telemetry with one variable and no config-file edit (issue #112); the env wins
over both other layers so the two env-backed keys share one precedence story.
`fleet_vitals_enabled` (`ALISSA_REV_FLEET_VITALS_ENABLED`, see
`env_fleet_vitals_enabled`) is the second Studio push and rides the same rail
through the same boolean reader (issue #126).
The three `repos_source: bows` keys (issue #119) ride the same rail for the
same container reason: `repos_source` (`ALISSA_REVIEW_REPOS_SOURCE`),
`bows_refresh_polls` (`ALISSA_REVIEW_BOWS_REFRESH_POLLS`) and `bow_owners`
(`ALISSA_REVIEW_BOW_OWNERS`). A **blank** env value falls through on every one
of them — an unset platform variable reference renders as `""`, and that must
not fail boot on a mode of `''`.

`workspace_root` is deliberately **not** a config key — it is a property of the
running process, not of the settings. That lets one config file drive several
daemons over different workspaces on the same machine, each pointed with
`--workspace-root` and narrowed with `--repo`.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# A POSIX-ish environment variable name -- what `reviewer_token_env` must be.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# The per-character half of the same rule, used to name the offending
# characters in an error without echoing the value (see _describe).
_ENV_CHAR_RE = re.compile(r"[A-Za-z0-9_]")

# ...which, on its own, accepts every GitHub credential format: `ghp_`, `gho_`,
# `ghu_`, `ghs_`, `ghr_` and `github_pat_` tokens are `[A-Za-z0-9_]` throughout
# and therefore valid identifiers. So the shape has to be rejected explicitly,
# or the one mistake this validation exists to catch -- pasting the token where
# its variable's NAME belongs -- sails through.
_TOKEN_SHAPE_RE = re.compile(r"^(gh[pousr]_|github_pat_)", re.IGNORECASE)

# Generous on purpose. A tighter ceiling (32 was tried) rejects names an
# operator can plausibly write -- `REVLOOP_REVIEWER_GITHUB_TOKEN_ENV` is 33 --
# and this bound is NOT what catches credentials: MIN_SECRET_RUN_LENGTH is,
# and it catches a 40-character hex token on its shape whatever the ceiling
# says. So the ceiling exists only to refuse the obviously absurd, and it is
# deliberately kept OUT of `_is_credential_shaped` (see there).
MAX_ENV_NAME_LENGTH = 40

# Length is not the whole discriminator, because a secret can be short enough
# to fit under the ceiling. The shape is: a long, undifferentiated run of
# alphanumerics. Names are conventionally SCREAMING_SNAKE and separated -- the
# underscore is what a legacy 40-hex token and a generic alnum API key lack.
MIN_SECRET_RUN_LENGTH = 20


def _is_credential_shaped(value: str) -> bool:
    """Whether a `reviewer_token_env` value looks like a pasted secret.

    A heuristic, and deliberately one that errs toward accusing: the cost of a
    false positive is renaming a variable, and the cost of a false negative is
    a live credential sitting in a config file on a shared volume.

    Length is deliberately NOT one of the clauses. It was, and it made a merely
    LONG name get classified as a credential -- rejected, redacted, and told to
    rotate itself. Over-length is a separate refusal with its own message; only
    an actual credential SHAPE drives redaction.
    """
    return bool(
        _TOKEN_SHAPE_RE.match(value)
        or (
            len(value) >= MIN_SECRET_RUN_LENGTH
            and "_" not in value
            and value.isalnum()
        )
    )


def _describe(value: str) -> str:
    """Say what is wrong with a rejected value without reprinting a secret.

    `__main__` prints this to stderr as `config error: …`, straight into the
    container log, so a pasted credential must never be echoed there. But the
    other way to fail this check is an ordinary typo
    (`REVLOOP-REVIEWER-GH-TOKEN`), and there the value IS the diagnostic.

    Redacting everything loses the typo case; echoing whatever the GitHub-shape
    heuristic does not recognise hands back the container-log disclosure for
    every non-GitHub secret (`sk-proj-…`, `xoxb-…`, `glpat-…` all carry
    punctuation and match no clause above). So neither branch prints the value:
    what an operator needs is WHICH CHARACTERS were rejected, and those can be
    named with their positions and nothing else.
    """
    if _is_credential_shaped(value):
        return f"a {len(value)}-character value that looks like a credential"
    offenders = sorted({c for c in value if not _ENV_CHAR_RE.match(c)})
    if offenders:
        where = ", ".join(
            f"{c!r} at {', '.join(str(i) for i, ch in enumerate(value) if ch == c)}"
            for c in offenders
        )
        return f"a {len(value)}-character value containing {where}"
    return f"a {len(value)}-character value"


# What to do when a PR has a pending review request but no matching Alissa
# review task (CR2 is implementer-side, so a third-party PR may not have one).
ON_MISSING_SPAWN = "spawn_anyway"  # review anyway, PR URL carries the context
ON_MISSING_SKIP = "skip"  # ignore the PR until a review task appears
ON_MISSING_CREATE = "warn_and_spawn"  # spawn, but log loudly

_MISSING_MODES = {ON_MISSING_SPAWN, ON_MISSING_SKIP, ON_MISSING_CREATE}

# What to do when a review arrives for a repo that has no worktree hub yet.
HUB_SKIP = "skip"
HUB_ADD = "add"  # `alissa code workspace add <org>/<repo>`

_HUB_MODES = {HUB_SKIP, HUB_ADD}

# Where the repos allowlist comes from (issue #119). `static` is the `repos` key
# alone -- today's behaviour bit for bit, and no Alissa HTTP call exists to
# fail. `bows` unions that list with the repos named by the operator's active
# `autodev: <owner>/<repo>` feed Bodies of Work (see bows.py), so enrolling a
# repo is creating the feed, not redeploying the reviewer.
REPOS_STATIC = "static"
REPOS_BOWS = "bows"

_REPOS_SOURCES = {REPOS_STATIC, REPOS_BOWS}

# What an Alissa actor id looks like: a 32-character opaque handle of
# lower-case letters and digits (`j5706fv7xe5jy1k5wdwzacab9s8axcd2`). Every id
# the API mints has this shape, and `bow_owners` is checked against it so a
# username or display name cannot be mistaken for one. SHAPE only: it says
# "this could be an id", never "this actor exists" -- a wrong-but-well-formed
# id already fails loudly as a feed nobody owns. Mirrors devloop's and
# orcloop's constant of the same name, so the three daemons refuse the same
# entries.
ACTOR_ID_LENGTH = 32
_ACTOR_ID_ALPHABET = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
# `\Z`, not `$`: `$` also matches just before a trailing newline, so
# `"<id>\n"` would pass. Callers strip, but a gate that only holds because
# its caller normalised is not a gate.
_ACTOR_ID_RE = re.compile(rf"^[a-z0-9]{{{ACTOR_ID_LENGTH}}}\Z")

# Separators a single `bow_owners` entry may itself carry: `|` is the
# daemon-family convention (shared with ALISSA_REVIEW_REPOS, so one platform
# variable can feed several services) and `,` is accepted alongside it.
_OWNER_SEPARATORS = re.compile(r"[|,]")

CONFIG_FILENAME = "revloop.config.json"

# Keys accepted in the config file. workspace_root is excluded on purpose.
CONFIG_KEYS = (
    "hub_template",
    "poll_interval",
    "round_cap",
    "stability_rounds",
    "stability_nonshipped_globs",
    "repos",
    "repos_source",
    "bows_refresh_polls",
    "bow_owners",
    "authors",
    "plan_repos",
    "plan_authors",
    "discovery_review",
    "integration_check_review",
    "operators",
    "agent_profile",
    "reviewer_login",
    "reviewer_token_env",
    "state_path",
    "on_missing_review_task",
    "on_missing_hub",
    "reap_grace_seconds",
    "reap_session_cap",
    "max_concurrent_sessions",
    "checks_wait_seconds",
    "checks_spawn_wait_seconds",
    "verdict_cooldown_s",
    "evaluate_failure_escalate_after",
    "review_task_miss_ttl_polls",
    "task_list_self_scope",
    "task_list_bow_id",
    "loop_events_enabled",
    "fleet_vitals_enabled",
    "prompt_responder",
    "prompt_quiet_seconds",
    "prompt_kill_minutes",
    "prompt_max_answers",
    "waiting_dir",
    "janitor_enabled",
    "janitor_grace_minutes",
    "janitor_interval_minutes",
    "janitor_warn_pct",
    "janitor_pressure_grace_minutes",
    "janitor_critical_pct",
    "alissa_endpoint",
    "dry_run",
)

# The environment variable carrying the review BOW id (issue #100). It outranks
# both the config file and the CLI flag -- see the module docstring for why this
# one key gets a layer the others do not.
TASK_LIST_BOW_ENV = "ALISSA_REVIEW_TASK_BOW"


# The environment variable toggling loop telemetry (issue #112). Like
# TASK_LIST_BOW_ENV it outranks both the config file and the CLI flag — see the
# module docstring for the shared precedence story.
LOOP_EVENTS_ENV = "ALISSA_REV_LOOP_EVENTS_ENABLED"

# The environment variable toggling the fleet-vitals push (issue #126): one
# snapshot of this daemon's live state per completed pass, to Studio's
# `POST /v1/loop/fleet-vitals`. Same rail and same reader as LOOP_EVENTS_ENV.
FLEET_VITALS_ENV = "ALISSA_REV_FLEET_VITALS_ENABLED"

# The three `repos_source: bows` rails (issue #119). Same precedence as the two
# above -- env > file > flag -- and the same blank-falls-through rule, because
# the container bakes every knob as an ENV that renders `""` when unset.
REPOS_SOURCE_ENV = "ALISSA_REVIEW_REPOS_SOURCE"
BOWS_REFRESH_POLLS_ENV = "ALISSA_REVIEW_BOWS_REFRESH_POLLS"
BOW_OWNERS_ENV = "ALISSA_REVIEW_BOW_OWNERS"

# The workspace janitor's four rails (issue #167). Same precedence and the
# same blank-falls-through rule as the bows rails, so a container can tune
# (or switch off) the janitor without a file edit on its volume.
JANITOR_ENABLED_ENV = "ALISSA_REVIEW_JANITOR_ENABLED"
JANITOR_GRACE_MINUTES_ENV = "ALISSA_REVIEW_JANITOR_GRACE_MINUTES"
JANITOR_INTERVAL_MINUTES_ENV = "ALISSA_REVIEW_JANITOR_INTERVAL_MINUTES"
JANITOR_WARN_PCT_ENV = "ALISSA_REVIEW_JANITOR_WARN_PCT"
# The fifth (issue #177): the grace under disk pressure.
JANITOR_PRESSURE_GRACE_MINUTES_ENV = "ALISSA_REVIEW_JANITOR_PRESSURE_GRACE_MINUTES"
# The sixth (issue #253): the critical floor.
JANITOR_CRITICAL_PCT_ENV = "ALISSA_REVIEW_JANITOR_CRITICAL_PCT"

# The plan directive's two allowlists (issue #148; genloop design §6.1, D12).
# A PR gets the PLAN directive only when all four signals hold, and two of
# them are fleet configuration: the repository is one of `plan_repos` and the
# author one of `plan_authors`. Same `|`/`,` rail as the bows keys, same
# env > file > default precedence, same blank-falls-through rule.
#
# The plans repository is CONFIGURATION, never a literal in the code (the
# operator's decision on issue #148 -- the design's own name for it is
# superseded): the default names the repository by NAME under the
# `<owner>` placeholder, which matches that name under any owner, and a
# deployment names its own with the variable. A test proves no plans-repo
# literal survives outside this module.
#
# FAIL-CLOSED, and deliberately unlike `authors`: an EMPTY `plan_authors`
# means NO PR is a plan PR -- every PR, the plans repository's included, is
# reviewed under the code directive. The plan directive is a different
# contract (no code rubric, a Commit-Readiness trailer the plan close edge
# commits on), so it must be switched on by naming the generator's login,
# never by default. An empty `plan_repos` (the variable set to a lone
# separator, say) means the same.
PLAN_REPOS_ENV = "ALISSA_REVIEW_PLAN_REPOS"
PLAN_AUTHORS_ENV = "ALISSA_REVIEW_PLAN_AUTHORS"
PLAN_REPO_OWNER_PLACEHOLDER = "<owner>"

# The discovery fleet flag (issue #171; build-discovery design §3.3, DS-7).
# OFF by default: a DISCOVERY PR -- a plans repository, the discovery marker,
# every changed path under `knowledge-base/` (loop.discovery_skip_reason) --
# gets no review round at all, because its defence is the knowledge-base lint
# of record, staleness, the plan refuter and the user's acceptance. ON, every
# discovery PR is reviewed under the code directive like any other PR. Same
# env > file > default precedence and boolean spellings as the janitor's rail.
DISCOVERY_REVIEW_ENV = "ALISSA_REVIEW_DISCOVERY_REVIEW"

# The integration-check fleet flag (issue #181; integration-check design §3.6,
# IC-4). OFF by default: an INTEGRATION-CHECK PR -- a plans repository, the
# integration-check marker, every changed path under `integration-check/`
# (loop.ReviewWatcher._integration_check_skip) -- gets no review round,
# because its defences are the lint (I3-I6), the evidence it must cite and the
# person reading the report at Validate. ON, every one is reviewed under the
# code directive like any other PR. Same rail as the discovery flag.
INTEGRATION_CHECK_REVIEW_ENV = "ALISSA_REVIEW_INTEGRATION_CHECK_REVIEW"
DEFAULT_PLAN_REPO_NAME = "alissa-dark-factory-plans"
DEFAULT_PLAN_REPOS: "tuple[str, ...]" = (
    f"{PLAN_REPO_OWNER_PLACEHOLDER}/{DEFAULT_PLAN_REPO_NAME}",
)
# `owner/repo`, or `<owner>/repo`; GitHub's own character sets.
_PLAN_REPO_RE = re.compile(
    r"^(?:" + re.escape(PLAN_REPO_OWNER_PLACEHOLDER)
    + r"|[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/[A-Za-z0-9._-]{1,100}\Z"
)
# A GitHub login, or a GitHub App's `<slug>[bot]` login.
_GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?\Z")
_LIST_SEPARATORS = re.compile(r"[|,]")

# The default Studio API base the loop-events client posts to. Mirrors
# alissa_client.DEFAULT_ENDPOINT (a test pins the two together); defined here
# too so config stays importable without the client module.
DEFAULT_ALISSA_ENDPOINT = "https://api.alissa.app"

# The boolean spellings the env layer accepts, matching the container
# renderer's contract for its other boolean (ALISSA_TASK_LIST_SELF_SCOPE):
# anything else is REFUSED rather than read as false, because a silently-false
# typo is indistinguishable from the default it was trying to change.
_ENV_TRUE = frozenset({"1", "true", "yes", "on"})
_ENV_FALSE = frozenset({"0", "false", "no", "off"})

# Hosts a cleartext `alissa_endpoint` is allowed to name. The loop-events
# client sends a bearer token with every POST, so a non-https endpoint puts
# that token on the wire — refused at load, except toward the machine itself
# (a local stub or port-forward, which is how the client is tested against a
# fake ingest).
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _validate_alissa_endpoint(endpoint: str) -> str:
    """`endpoint`, or a ValueError naming why it cannot carry a credential.

    https is the rule; http is allowed only toward loopback. Anything else —
    a bare host, another scheme, an unparsable value — is refused at load,
    where the operator reads `config error`, rather than discovered as a
    token on a cleartext hop (PR #113 round 1, minor).
    """
    parts = urlsplit(endpoint)
    # A host is required on BOTH branches (PR #113 round 2, nit): a bare
    # "https://" parses with the right scheme and no host, and would then
    # fail on the wire as a per-pass transient WARN — the exact symptom this
    # load-time check exists to prevent.
    if parts.scheme == "https" and parts.hostname:
        return endpoint
    if parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS:
        return endpoint
    raise ValueError(
        f"alissa_endpoint must be an https:// URL with a host (or http:// "
        f"toward loopback — localhost, 127.0.0.1, ::1 — for a local stub): "
        f"the loop-events client sends a bearer token with every request, "
        f"and a cleartext endpoint puts it on the wire. Got {endpoint!r}"
    )


def _env_bool(
    name: str, environ: "Mapping[str, str] | None" = None,
) -> "bool | None":
    """One boolean env rail: True/False, or None when unset.

    Shared by every boolean the environment can set (`LOOP_EVENTS_ENV`,
    `FLEET_VITALS_ENV`) so the accepted spellings and the refusal are one
    rule, not two copies that drift (issue #126). None and empty are the SAME
    answer — an exported-but-empty variable is how a container renders
    "unset" (the Dockerfile bakes empty ENV defaults), and it must fall
    through to the file/CLI layers rather than read as false. A non-boolean
    spelling raises, naming the variable: the startup phase turns a
    ValueError into `config error` + exit 2, which is where a typo belongs.
    """
    raw = (os.environ if environ is None else environ).get(name)
    value = (raw or "").strip().lower()
    if not value:
        return None
    if value in _ENV_TRUE:
        return True
    if value in _ENV_FALSE:
        return False
    raise ValueError(
        f"{name} must be a boolean "
        f"(1/0, true/false, yes/no, on/off), got {raw!r}"
    )


def env_loop_events_enabled(
    environ: "Mapping[str, str] | None" = None,
) -> "bool | None":
    """The loop-events toggle from the environment, or None when unset —
    `_env_bool` over LOOP_EVENTS_ENV."""
    return _env_bool(LOOP_EVENTS_ENV, environ)


def env_fleet_vitals_enabled(
    environ: "Mapping[str, str] | None" = None,
) -> "bool | None":
    """The fleet-vitals toggle from the environment, or None when unset —
    `_env_bool` over FLEET_VITALS_ENV (issue #126)."""
    return _env_bool(FLEET_VITALS_ENV, environ)


def env_task_list_bow_id(environ: "Mapping[str, str] | None" = None) -> "str | None":
    """The review BOW id from the environment, or None when it is not set.

    `environ` is passed in rather than read from `os.environ` at every call site
    so the precedence is a pure function the tests can drive (the same shape
    `webui.auth.require_passcode` uses). None and empty are the SAME answer: an
    exported-but-empty variable is how a container renders "unset", and reading
    it as an id would send `--bow ""` -- a call the CLI would take and answer
    with nobody's tasks.
    """
    raw = (os.environ if environ is None else environ).get(TASK_LIST_BOW_ENV)
    return (raw or "").strip() or None


def _env_text(name: str, environ: "Mapping[str, str] | None") -> "str | None":
    """One env rail's raw value, or None when unset OR blank.

    Blank and unset are the same answer on every rail here: an exported-but-
    empty variable is how a container renders "unset", and it must fall
    through to the file / CLI layers rather than be validated as a value.
    """
    raw = (os.environ if environ is None else environ).get(name)
    return (raw or "").strip() or None


def env_repos_source(environ: "Mapping[str, str] | None" = None) -> "str | None":
    """`ALISSA_REVIEW_REPOS_SOURCE`, or None when unset/blank. NOT validated
    here: `Config.build` refuses an unknown mode by name, and says which layer
    it came from."""
    return _env_text(REPOS_SOURCE_ENV, environ)


def env_bows_refresh_polls(
    environ: "Mapping[str, str] | None" = None,
) -> "int | None":
    """`ALISSA_REVIEW_BOWS_REFRESH_POLLS` as an int, or None when unset/blank.
    A non-integer raises -- the startup phase turns that into `config error`,
    which is where a typo belongs."""
    raw = _env_text(BOWS_REFRESH_POLLS_ENV, environ)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ValueError(
            f"{BOWS_REFRESH_POLLS_ENV} must be an integer number of poll "
            f"passes, got {raw!r}"
        ) from None


def _env_int(name: str, what: str, environ: "Mapping[str, str] | None") -> "int | None":
    """One integer env rail, or None when unset/blank. A non-integer raises,
    naming the variable -- the startup phase turns that into `config error`."""
    raw = _env_text(name, environ)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer {what}, got {raw!r}") from None


def env_janitor(environ: "Mapping[str, str] | None" = None) -> "dict[str, Any]":
    """The janitor keys the environment sets (issue #167), as config-key ->
    value; a key whose variable is unset or blank is absent."""
    out: "dict[str, Any]" = {}
    enabled = _env_bool(JANITOR_ENABLED_ENV, environ)
    if enabled is not None:
        out["janitor_enabled"] = enabled
    for key, name, what in (
        ("janitor_grace_minutes", JANITOR_GRACE_MINUTES_ENV, "number of minutes"),
        ("janitor_interval_minutes", JANITOR_INTERVAL_MINUTES_ENV, "number of minutes"),
        ("janitor_warn_pct", JANITOR_WARN_PCT_ENV, "percentage"),
        (
            "janitor_pressure_grace_minutes", JANITOR_PRESSURE_GRACE_MINUTES_ENV,
            "number of minutes",
        ),
        ("janitor_critical_pct", JANITOR_CRITICAL_PCT_ENV, "percentage"),
    ):
        value = _env_int(name, what, environ)
        if value is not None:
            out[key] = value
    return out


def env_bow_owners(environ: "Mapping[str, str] | None" = None) -> "str | None":
    """`ALISSA_REVIEW_BOW_OWNERS` verbatim, or None when unset/blank. The
    `|`/`,` splitting and the actor-id check happen in `normalize_bow_owners`,
    so the env, the file and the flag are validated by exactly one rule."""
    return _env_text(BOW_OWNERS_ENV, environ)


def env_plan_list(name: str, environ: "Mapping[str, str] | None" = None) -> "list[str] | None":
    """One plan allowlist rail (`PLAN_REPOS_ENV` / `PLAN_AUTHORS_ENV`) split on
    `|` and `,`, or None when unset/blank. A value of separators only is an
    EMPTY list, not None: the operator said something, and what they said is
    "nothing" -- which for these keys is the fail-closed answer."""
    raw = _env_text(name, environ)
    if raw is None:
        return None
    return [part.strip() for part in _LIST_SEPARATORS.split(raw) if part.strip()]


def _plan_list(value: Any, key: str, what: str, shape: "re.Pattern[str]") -> "tuple[str, ...]":
    """A plan allowlist as a tuple of validated entries. A malformed entry is
    refused at load, naming it -- a typo in a trust gate must not read as an
    entry that silently matches nothing."""
    entries = _string_list(value, key, what)
    bad = [entry for entry in entries if not shape.match(entry)]
    if bad:
        raise ValueError(
            f"{key} must be a list of {what}, got {', '.join(repr(b) for b in bad)}"
        )
    return entries


def normalize_bow_owners(values: "Any") -> "tuple[str, ...]":
    """Validate the `bow_owners` layer value into the authority list.

    Accepts a list of strings OR one string (a platform variable, or one
    `--bow-owner` flag, arrives as a single string); each element may itself
    carry a `|`- and/or `,`-separated list. Whitespace is stripped and
    empties dropped, so a trailing separator is harmless. Duplicates collapse
    EXACTLY, with no casefolding: unlike `repos`, actor ids are opaque, and
    folding two spellings together could only widen a trust gate.

    Emptiness is fine and means "not overridden" -- boot resolves the
    authority to this token's own actor. It is not a fail-open state either
    way: `trusts_feed_owner` refuses every owner on an empty list.
    """
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        raise ValueError(
            f"bow_owners must be a list of Alissa actor ids (or one `|`/`,`-"
            f"separated string), got a {type(values).__name__}"
        )
    out: "list[str]" = []
    seen: "set[str]" = set()
    for value in values:
        for part in _OWNER_SEPARATORS.split(str(value)):
            entry = part.strip()
            if not entry:
                continue
            _validate_actor_id(entry)
            if entry not in seen:
                seen.add(entry)
                out.append(entry)
    return tuple(out)


def _validate_actor_id(entry: str) -> None:
    """Reject anything that is not an Alissa actor id, naming the entry.

    Ownership is checked against a container's `ownerActorId`, which is opaque
    and immutable. A username or display name is neither: it is operator-facing
    text the owning account can CHANGE, so an allowlist written in those terms
    grants authority to whoever holds the name when the check runs rather than
    to the actor the operator meant.

    Worse, getting it wrong would not be loud. Nothing on the wire ever equals
    a name, so a name in this list matches no container and the symptom is an
    allowlist that derives nothing -- indistinguishable from "no feed created
    yet". Failing here, at load time, with the offending entry named, is the
    only point where the mistake is visible.
    """
    if _ACTOR_ID_RE.match(entry):
        return
    lowered = entry.lower()
    if _ACTOR_ID_RE.match(lowered):
        # The one near-miss with a mechanical fix, so it gets its own message.
        # NOT lowered silently: ids are opaque, and quietly rewriting one makes
        # a config stop meaning what it says.
        hint = f" — actor ids are lower-case; did you mean {lowered!r}?"
    else:
        # LENGTH FIRST: a short name is a length problem before it is an
        # alphabet one, and telling someone their 8-character username
        # "contains 'ADHMORTZ'" buries the useful observation.
        problems = []
        if len(entry) != ACTOR_ID_LENGTH:
            problems.append(f"it is {len(entry)} characters, not {ACTOR_ID_LENGTH}")
        offending = "".join(sorted(set(entry) - _ACTOR_ID_ALPHABET))
        if offending:
            problems.append(f"it contains {offending!r}, which no actor id does")
        hint = (
            " — " + " and ".join(problems)
            + "; that looks like a username or a display name"
        )
    raise ValueError(
        f"bow_owners entry {entry!r} is not an Alissa actor id{hint}. Use the "
        f"opaque id — the `ownerActorId` on the container's row in "
        f"GET /v1/bodies-of-work, or `actorId` from GET /v1/ping — never a "
        f"username or display name: names are renameable, so an ownership "
        f"check against one is a spoof surface. Several ids are separated by "
        f"`|` or `,`. Leave bow_owners unset to trust this token's own actor, "
        f"which needs no id at all."
    )


MIN_POLL_INTERVAL = 10  # the search API allows 30 req/min

# The prompt responder's master switch (issue #138; devloop #127's names):
# `on` answers, `observe` classifies and narrates but sends nothing, `off`
# never captures a pane.
PROMPT_ON = "on"
PROMPT_OBSERVE = "observe"
PROMPT_OFF = "off"
_PROMPT_MODES = frozenset((PROMPT_ON, PROMPT_OBSERVE, PROMPT_OFF))

# Where the container's hooks leave the "this session is waiting for input"
# marker (`docker/claude/hooks/note-waiting.py`): `${ALISSA_WAITING_DIR}/<tmux
# session>.json`. The daemon reads the same directory, so the two halves
# agree by construction on a default deployment.
DEFAULT_WAITING_DIR = "/workspace/.waiting"

# A reviewer session that has not submitted after this long is presumed dead
# (skill failure mode: "reviewer session stalls"). The round is re-enqueued --
# but only with a second signal agreeing: the timer alone cannot tell a dead
# session from a slow one, and a timer-only re-enqueue double-spends the round
# (two sessions review it, both submit -- observed live twice: double round-2
# approves on devloop's PR #11, double approves on this repo's PR #19). See
# loop._defer_stale_round for the liveness signal.
#
# It lives here rather than in `loop` (which re-exports it, so every import
# site is unchanged) because `reap_grace_seconds` is validated against it, and
# config cannot import loop without a cycle.
STALE_ROUND_SECONDS = 90 * 60

# How long a reviewer session must have been idle AND quiet (no tmux activity)
# before the sweep may reap it, and before the stale-round liveness probe
# reads it as finished rather than working.
#
# Both readings need the same number because they ask the same question -- "is
# this session done?" -- and a claude session parked at its prompt between
# turns reports "idle", so only the absence of activity can answer it. The
# default is generous on purpose: a just-merged PR's reviewer still has
# in-session close-out to do (CR6 envelope, task move, its own self-kill), and
# reaping under it loses that work for nothing. Configurable because the right
# value tracks how long a round's close-out takes on a given deployment.
DEFAULT_REAP_GRACE_SECONDS = 30 * 60

# Post-sweep alarm threshold: more live reviewer sessions than this and the
# sweep logs page-worthy, because the reaper is not keeping up with the spawn
# rate. Each idle agent session holds hundreds of MB forever, and the worker
# container is shared -- the 2026-07-28 incident was this exact drift, climbing
# past 10 GB with every review session idle and its PR long merged. A healthy
# loop runs a couple of concurrent rounds, so the default is a threshold no
# healthy deployment reaches, not a capacity limit.
DEFAULT_REAP_SESSION_CAP = 6

# The spawn gate: how many reviewer sessions of THIS daemon's own grammar may be
# live before an owed round waits for a slot instead of spawning (issue #70).
#
# Distinct from `reap_session_cap` above in kind, not just in number: that one is
# an ALARM on a condition the loop cannot fix (sessions the sweep could not
# reap), this one is a LIMIT the loop enforces on itself before it acts. Nothing
# bounded concurrency before it -- `round_cap` bounds rounds per PR, and the
# alarm only logs -- so a merge wave spawned one interactive claude session per
# PR, all at once, against a fixed container budget. On 2026-07-29 the 18:45-19:00Z
# burst pegged the deployment's 2 vCPU ceiling with 4+ concurrent reviewers plus
# the poll loop; throttled sessions review slower, hold their round slots longer,
# and widen the very burst that is starving them.
#
# 4 is the deployed shape's honest ceiling: two vCPUs, and a reviewer session is
# a full interactive agent. It is deliberately BELOW the reap alarm (6) so the
# steady state never pages -- and `Config.build` refuses a config where the alarm
# sits under the limit, which would page on healthy load.
DEFAULT_MAX_CONCURRENT_SESSIONS = 4

# How long a round holds its APPROVE while the head's CI rollup is still
# running (or unreadable) before it gives up and records the verdict as a
# COMMENT instead. An approve from the reviewer identity is the operator's cue
# to merge, so it must never claim a head whose checks this loop did not see
# conclude -- but the round cannot hold open forever either, or a CI system that
# never reports strands the PR outside the loop.
#
# 30 minutes is the trade: longer than any check suite in this fleet (the studio
# runs finish in single-digit minutes), short enough that a stuck rollup
# surfaces as a comment within the same working hour instead of the following
# day. Configurable because the right value is a property of a deployment's CI,
# not of the daemon.
DEFAULT_CHECKS_WAIT_SECONDS = 30 * 60

# How long an owed round waits for the head's checks to CONCLUDE before its
# reviewer is queued at all (issue #84). The bound above protects the verdict
# the DAEMON posts; this one protects the verdict the reviewer SESSION posts,
# which is the normal path and the one that has no gate anywhere else: on
# studio #560 a session approved a head 29 seconds before that same head's
# `test` job failed, and the red PR carried a green approval for two hours. A
# session that has not started cannot approve early, so the wait is applied to
# the spawn.
#
# 15 minutes, not the 30 above, and the asymmetry is deliberate: this bound is
# paid as LATENCY on every round of every PR whose checks are running, while the
# verdict bound is paid only by a round that has already finished reviewing. CI
# in this fleet concludes in 3-5 minutes, so 15 is several times the normal wait
# and still bounded well inside one review round. 0 disables the pre-spawn wait
# entirely -- the round is queued immediately and its directive carries the
# still-running rollup, which is the directive-only posture.
DEFAULT_CHECKS_SPAWN_WAIT_SECONDS = 15 * 60

# How long, after a verdict lands on a head, NO round may be queued on that same
# head -- whatever the PR's `requested_reviewers` snapshot says (issue #128).
#
# GitHub consumes a review request the moment the requested identity submits a
# review, but not atomically with the daemon's reads: on studio #1243 a
# `request_changes` verdict landed at 14:35:32 and the poll ten seconds later
# still saw the reviewer in `requested_reviewers`, queued round 2 on the SAME
# head, and that phantom round bounced on the CR8 triage gate -- which made the
# devloop spawn a second fix session on one branch. The cooldown is the blunt
# guard against that propagation lag: two polls' worth at the default cadence,
# long enough for the request the verdict consumed to be gone from every read.
# The precise guard is the timeline check in loop._admit_round, which admits a
# same-head round only on a `review_requested` event NEWER than the verdict;
# the cooldown spares that check a GitHub call in exactly the window where the
# stale snapshot is most likely. 0 disables the cooldown and leaves the timeline
# check to decide alone.
DEFAULT_VERDICT_COOLDOWN_SECONDS = 120

# How many CONSECUTIVE polls a PR's evaluation may fail with the same error
# text before the loop posts ONE escalation comment on the PR (issue #243). A
# failing evaluation is logged and retried every poll, so without this a PR
# whose round can never start says nothing on GitHub at all. A different error
# or a success resets the count.
DEFAULT_EVALUATE_FAILURE_ESCALATE_AFTER = 5

# How many polls a PR with NO review task may be taken on trust before the
# daemon searches the task corpus for one again (issue #87).
#
# The review-task cache can only remember an answer that EXISTS, so a PR with no
# review task -- a third-party PR, one whose task was validated or retitled --
# missed it on every pass and paid the widest read this daemon makes for the
# same answer every time: at a 60s poll, 1,440 full-corpus reads a day from one
# unmapped PR, forever.
#
# 10 is the trade, and the thing being traded is LATENCY, not correctness: a
# review task created while the window is open is picked up on the next search
# rather than the next poll, so the cost of the default is up to ten minutes
# before that PR's round 1 is queued -- against a 99% cut in the reads. Tune it
# down on a deployment where review tasks appear after their PR does and the
# wait is felt; tune it up on one where they are created up front.
#
# There is no "off" value: the floor is 1 (suppress one poll), because 0 would
# not disable a cache, it would write rows nothing ever reads.
DEFAULT_REVIEW_TASK_MISS_TTL_POLLS = 10


# -- the workspace janitor (issue #167) ---------------------------------------
#
# How old a `.review-scratch-*` or `REVIEW-*` folder must be (by mtime) before
# the janitor may remove it. A day: far past any round's life (the stale-round
# window is 90 minutes), so the janitor only ever takes what every round that
# could want it has long finished with -- and the live-session / open-round
# guard holds anything a slow round is still using regardless.
DEFAULT_JANITOR_GRACE_MINUTES = 24 * 60

# How often the janitor sweeps, at the end of a pass. 0 = every pass.
DEFAULT_JANITOR_INTERVAL_MINUTES = 10

# The workspace volume's used percentage at or above which a sweep logs one
# WARNING and the pressure grace applies. 0 = never warn. 70, not devloop's
# 80 (studio issue #4761): the hosting provider alerts at 75%, so the
# pressure grace must start BEFORE its notice, not after.
DEFAULT_JANITOR_WARN_PCT = 70

# The grace UNDER PRESSURE (issue #177): while the volume is at or above
# `janitor_warn_pct`, a folder older than this many minutes is removable too,
# oldest first, until the volume is back under the line. Two hours: past the
# stale-round window (90 minutes), so a round that could still want its
# folder has ended -- and the live-session / open-round guard holds the rest.
# On 2026-10-18 a day's grace kept 119 dead checkouts on a full volume.
DEFAULT_JANITOR_PRESSURE_GRACE_MINUTES = 120

# The CRITICAL floor (issue #253): at or above this used percentage a sweep
# removes every folder no live round holds, oldest first, whatever its age,
# until the volume is back under the line -- and it runs on the pass that
# reads it, not at the next interval. While the volume is at or above it no
# round is spawned (the round stays owed). 0 = off. 92: on 2026-12-26 two
# rounds of a ~7 GB-per-folder hub took a 50 GB volume from 70.7% to 100% in
# one sweep interval, and a full volume makes the ledger unwritable.
DEFAULT_JANITOR_CRITICAL_PCT = 92


# -- the product-stability guard (issue #105) ---------------------------------
#
# How many consecutive `request_changes` rounds must move NOTHING outside
# `stability_nonshipped_globs` before the loop stops spending rounds on a PR
# whose shipped product has converged. Measured on the live fleet: of the PRs
# sampled on 2026-08-28/29, none that was still unapproved at round 5 ever
# needed a shipped-code change again -- studio #847 ran eleven further rounds
# (~7 h, ~22 agent sessions) moving only `tests/**`.
#
# 3 rather than 1 because ONE empty round is ordinary: a round that only asked
# for a comment to be reworded is a normal round, and holding on it would turn
# the guard into a second cap. Three consecutive ones is a pattern.
#
# 0 disables the guard, and disables it COMPLETELY: no compare call, no
# directive block, no hold, every decision bit-identical to the world before
# this key existed. That is the escape hatch a deployment that dislikes the
# guard uses, and it is why the gate is skipped whole rather than degraded into
# a no-op.
DEFAULT_STABILITY_ROUNDS = 3

# Path globs whose movement is NOT product movement. Deliberately conservative:
# a file that is not obviously a test, a doc or a generated artifact counts as
# shipped, because the guard's two failure directions are not symmetric --
# calling shipped code non-shipped can hold a PR that still needs work, while
# calling a test file shipped only costs another round.
DEFAULT_STABILITY_NONSHIPPED_GLOBS = (
    "tests/**",
    "test/**",
    "**/*.test.*",
    "**/*.spec.*",
    "**/*.md",
    "docs/**",
    "**/__snapshots__/**",
    "**/_generated/**",
)


def glob_matches(path: str, pattern: str) -> bool:
    """Does `path` match `pattern`, with `**` crossing directory separators?

    Neither obvious implementation does what these globs mean:

    * `pathlib.PurePosixPath.match` treats `**` as a single component, so
      `**/*.test.*` misses `src/a/b/x.test.ts` -- the exact nesting the guard
      has to recognise, and the miss is silent (the file reads as shipped and
      the PR simply never stabilises);
    * bare `fnmatch` goes the other way -- its `*` crosses `/` too, so `docs/*`
      would swallow `docs/a/b/c` -- and, worse for the defaults here, `**/*.md`
      then REQUIRES a `/` and does not match a top-level `README.md`.

    So the pattern is matched SEGMENT by segment: `**` matches zero or more
    whole segments (which is what makes `**/*.md` cover both `README.md` and
    `docs/a/b.md`), and every other segment is an ordinary `fnmatch` pattern
    that cannot cross a separator. A trailing `**` matches the whole remainder,
    including none of it.

    Case-SENSITIVE (`fnmatchcase`): `fnmatch.fnmatch` normalises by platform, so
    the same config would classify `Docs/x.MD` one way on a developer's macOS
    checkout and another in the Linux container. Repo paths are case-sensitive
    on the side that matters -- GitHub's.
    """
    return _match_segments(
        tuple(part for part in str(path).split("/") if part != ""),
        tuple(str(pattern).split("/")),
    )


def _match_segments(
    path_parts: "tuple[str, ...]", pat_parts: "tuple[str, ...]"
) -> bool:
    """The recursion behind `glob_matches`. Branching is bounded by the pattern:
    only a `**` branches, the defaults carry at most one, and a pattern is
    operator-written config rather than repo-controlled text."""
    if not pat_parts:
        return not path_parts
    head, rest = pat_parts[0], pat_parts[1:]
    if head == "**":
        if not rest:
            return True  # the whole remainder, including nothing
        return any(
            _match_segments(path_parts[i:], rest) for i in range(len(path_parts) + 1)
        )
    if not path_parts:
        return False
    if not fnmatch.fnmatchcase(path_parts[0], head):
        return False
    return _match_segments(path_parts[1:], rest)


def is_nonshipped(path: str, globs: "tuple[str, ...]") -> bool:
    """Whether a changed path is one the stability guard ignores.

    An EMPTY glob tuple means nothing is non-shipped, so every changed file is
    product movement and the guard can never hold -- the same fail-toward-rounds
    direction every other unknown in the guard takes.
    """
    return any(glob_matches(path, pattern) for pattern in globs)


def default_state_path(workspace_root: Path) -> Path:
    return Path(workspace_root) / ".revloop" / "state.db"


@dataclass(frozen=True)
class Config:
    # A property of the process, supplied by --workspace-root (default: cwd).
    workspace_root: Path

    hub_template: str = "{root}/{repo}/main"
    poll_interval: int = 60
    round_cap: int = 10  # CR9 default

    # How many consecutive request_changes rounds with an EMPTY shipped-product
    # diff make the loop stop spawning plain rounds; see
    # DEFAULT_STABILITY_ROUNDS. 0 disables the guard entirely.
    stability_rounds: int = DEFAULT_STABILITY_ROUNDS

    # The path globs that count as non-shipped when the guard measures that
    # diff; see DEFAULT_STABILITY_NONSHIPPED_GLOBS and `glob_matches`.
    stability_nonshipped_globs: tuple[str, ...] = DEFAULT_STABILITY_NONSHIPPED_GLOBS

    # Under `static` (the default) an empty tuple means "every repo that
    # requests a review from me". Under `bows` this is the EFFECTIVE allowlist
    # -- the static seed unioned with what the last feed refresh derived, which
    # the loop writes back here -- and empty means NOTHING (see `watches`).
    repos: tuple[str, ...] = ()

    # Where `repos` comes from: REPOS_STATIC (the key alone, unchanged) or
    # REPOS_BOWS (unioned with the operator's active `autodev: <owner>/<repo>`
    # feed Bodies of Work every `bows_refresh_polls` passes; see bows.py).
    repos_source: str = REPOS_STATIC

    # bows mode: re-derive the allowlist every N poll passes. The enrollment-
    # latency knob -- at the default pair (60s poll, 5) a new feed enrolls its
    # repo within ~5 minutes for one API call per five passes. Floor 1.
    bows_refresh_polls: int = 5

    # bows mode: the actor id(s) whose Bodies of Work may act as feeds. An
    # EMPTY tuple here is resolved AT BOOT to the token's own actor
    # (`__main__.resolve_feed_authority`), which is what an operator running
    # their own fleet wants; set it explicitly when the feed containers belong
    # to an actor this token is not. Ids only: a display name is refused at
    # load, because names are renameable and this list is a trust gate.
    bow_owners: tuple[str, ...] = ()

    # `repos`, casefolded, for the bows-mode membership test. Derived in
    # __post_init__ so a `dataclasses.replace(config, repos=...)` re-derives
    # it -- the loop rebinds the allowlist that way on every refresh.
    _repo_match: frozenset[str] = field(
        default=frozenset(), init=False, repr=False, compare=False
    )

    # GitHub logins whose PRs this loop will spend rounds on. A SCOPE FILTER,
    # not a capability grant -- so, like `repos` and unlike `operators`, empty
    # (the default) means EVERY author, and an existing deployment with no
    # `authors` key behaves exactly as it did before the key existed.
    #
    # The distinction is worth keeping straight: `operators` empty means NOBODY
    # because honouring an ack is a power being handed out, and a grant that
    # defaults to everyone is a hole. Serving a review request is not a power
    # the daemon hands to the author -- summoning the loop already costs repo
    # write access (to request the reviewer) plus a place on the `repos`
    # allowlist. This key only narrows which of those already-authorised PRs are
    # worth the rounds: skip dependabot/renovate, or a teammate who does not
    # want agent reviews.
    authors: tuple[str, ...] = ()

    # The plan directive's repository and author allowlists (issue #148); see
    # PLAN_REPOS_ENV above. `plan_repos` entries are `owner/repo` or
    # `<owner>/repo` (any owner); `plan_authors` EMPTY means no PR is a plan
    # PR -- fail closed, the opposite of `authors`.
    plan_repos: tuple[str, ...] = DEFAULT_PLAN_REPOS
    plan_authors: tuple[str, ...] = ()

    # Review discovery PRs after all (issue #171); see DISCOVERY_REVIEW_ENV.
    # False -- the default -- skips them.
    discovery_review: bool = False

    # Review integration-check PRs after all (issue #181); see
    # INTEGRATION_CHECK_REVIEW_ENV. False -- the default -- skips them.
    integration_check_review: bool = False

    # GitHub logins whose re-entry ack may raise a capped PR's effective cap
    # (loop.parse_reentry_ack). Empty -- the default -- means NO ack is ever
    # honoured: the lever fails closed, because anyone who can comment on a PR
    # could otherwise buy it more rounds. The reviewer identity itself is never
    # an operator however it is configured (the daemon's own escalation quotes
    # the grammar, and self-granting would defeat CR9's cap outright).
    operators: tuple[str, ...] = ()

    agent_profile: str = "claude"
    reviewer_login: str | None = None  # None -> resolve once via `gh api user`

    # NAME of the environment variable holding the reviewer identity's GitHub
    # token -- never the token itself, which has no business in a config file
    # on a mounted volume. Set it and every `gh` call the daemon makes runs
    # under that credential explicitly, with the container's inherited
    # GH_TOKEN/GITHUB_TOKEN stripped; leave it None and the daemon inherits,
    # which is the pre-#51 behaviour and warns loudly at preflight because a
    # shared container is exactly where inheritance picks the wrong identity.
    reviewer_token_env: str | None = None

    # None means "derive from the workspace" -- read `state_db` for the
    # resolved location, never this field.
    state_path: Path | None = None

    on_missing_review_task: str = ON_MISSING_SPAWN
    on_missing_hub: str = HUB_SKIP

    # The reap sweep's two knobs -- see the constants above for what each one
    # buys and why it is tunable rather than pinned.
    reap_grace_seconds: int = DEFAULT_REAP_GRACE_SECONDS
    reap_session_cap: int = DEFAULT_REAP_SESSION_CAP

    # The spawn gate's limit -- see DEFAULT_MAX_CONCURRENT_SESSIONS. At or above
    # it an owed round defers to a later poll instead of spawning; it burns no
    # round number and no attempt while it waits.
    max_concurrent_sessions: int = DEFAULT_MAX_CONCURRENT_SESSIONS

    # The bound on holding a round's approve for a rollup that has not settled;
    # see DEFAULT_CHECKS_WAIT_SECONDS. 0 is legal and means "never hold": a
    # rollup that is not already green degrades the verdict to a comment on the
    # first poll that would have posted it.
    checks_wait_seconds: int = DEFAULT_CHECKS_WAIT_SECONDS

    # The bound on holding an owed round's SPAWN while the head's rollup is
    # still running; see DEFAULT_CHECKS_SPAWN_WAIT_SECONDS. 0 is legal and means
    # "never hold the spawn": the round is queued at once and told what the
    # rollup was. The re-check cadence is `poll_interval` -- a held round is
    # re-decided by the poll like every other owed round, so there is no second
    # timer to configure.
    checks_spawn_wait_seconds: int = DEFAULT_CHECKS_SPAWN_WAIT_SECONDS

    # How long after a verdict lands on a head no round may be queued on that
    # same head, regardless of the PR's `requested_reviewers` snapshot; see
    # DEFAULT_VERDICT_COOLDOWN_SECONDS. 0 is legal and means "no cooldown": the
    # timeline check alone decides whether a same-head round is admitted.
    verdict_cooldown_s: int = DEFAULT_VERDICT_COOLDOWN_SECONDS

    # Consecutive identical evaluation failures before the one PR escalation;
    # see DEFAULT_EVALUATE_FAILURE_ESCALATE_AFTER. Must be >= 1.
    evaluate_failure_escalate_after: int = DEFAULT_EVALUATE_FAILURE_ESCALATE_AFTER

    # How many polls a PR with no review task is taken on trust before the
    # corpus is searched again; see DEFAULT_REVIEW_TASK_MISS_TTL_POLLS. Floor 1
    # -- there is no value that turns the negative cache off.
    review_task_miss_ttl_polls: int = DEFAULT_REVIEW_TASK_MISS_TTL_POLLS

    # Whether `alissa task list` may be narrowed to THIS actor's own rows
    # (`--self`), dropping the sponsor's corpus. Off by default because on the
    # live fleet a small minority of review tasks are NOT owned by the actor the
    # daemon runs as, and a review task it cannot see is a round it cannot count
    # -- see alissa.TASK_LIST_SELF_FLAG for the measurement. Turn it on only
    # where every review task is created by this daemon's own sessions. Ignored
    # when the installed CLI does not advertise the flag.
    task_list_self_scope: bool = False

    # The Convex `_id` of the body of work review tasks are created into. Set it
    # and `alissa task list` is scoped to that BOW's junction rows (`--bow`)
    # instead of the operator's whole involvement index; leave it None -- the
    # default -- and the call shape is exactly what it has always been.
    #
    # Off by default because a review task OUTSIDE the configured BOW is
    # invisible to the daemon, which is a missed round rather than a slower one,
    # and nothing creates review tasks into a BOW until the operator's review
    # protocol says to. Ignored when the installed CLI does not advertise the
    # flag. See alissa.TASK_LIST_BOW_FLAG, and the README for the two ways to
    # get the id wrong (a repo's `autodev:` feed BOW; a `mirrorInstanceId`).
    task_list_bow_id: str | None = None

    # Whether the loop pushes its telemetry — rounds spawned, verdicts posted,
    # cap-outs, stability holds, stalls, checks holds, grants, reaps — to
    # Studio's `POST /v1/loop-events` once per poll pass (issue #112). OFF by
    # default: telemetry is an outbound write to an external service, and an
    # existing deployment must not start posting because it upgraded. Toggled
    # by the env var LOOP_EVENTS_ENV above the file and the CLI. Best-effort
    # when on: a failed push is one WARN and the pass completes.
    loop_events_enabled: bool = False

    # Whether the loop pushes one FLEET-VITALS snapshot — heartbeat, poll
    # durations, the reviewer-session roster, rate, memory, queue depth, the
    # operator inbox — to Studio's `POST /v1/loop/fleet-vitals` at the end
    # of every completed pass (issue #126), so a Factory with no console URL
    # for this seat can still render its card. OFF by default for the same
    # reason `loop_events_enabled` is; toggled by FLEET_VITALS_ENV above the
    # file and the CLI; best-effort when on (one WARN per failed pass).
    fleet_vitals_enabled: bool = False

    # The Alissa/Studio API base the loop-events client posts to. One knob so
    # a staging deployment can point telemetry somewhere else; everything else
    # about the client (its bearer token) comes from the environment.
    alissa_endpoint: str = DEFAULT_ALISSA_ENDPOINT

    # The prompt responder (issue #138; devloop #127's knobs under the same
    # names): every poll, for every ALIVE reviewer session this daemon owns,
    # a waiting marker from the container's hook OR a session quiet for
    # `prompt_quiet_seconds` triggers a pane capture, the classifier and the
    # policy table (`prompts.py`), and the answer lands in seconds -- no
    # SSH, no LLM in the loop. `on` (the default) answers; `observe`
    # classifies and narrates but sends no key, kills nothing and pages
    # nobody; `off` never captures a pane. Every side effect honours dry_run
    # (a dry pass classifies and logs, sends nothing).
    prompt_responder: str = PROMPT_ON

    # How long a reviewer session must have been quiet (`lastActivity` in
    # the roster) before its pane is read WITHOUT a waiting marker. The
    # marker is the fast path (seconds); this is the net under it, for a
    # hook that did not fire. Floored at 30 so a session between two tool
    # calls is not read as parked.
    prompt_quiet_seconds: int = 90

    # The unknown-dialog ladder's last rung: a dialog no signature knows is
    # waited out one poll, dismissed with Escape on its second sighting, and
    # after this many minutes still on screen the session is killed so the
    # ordinary stale-round re-entry takes over. Floored at 1.
    prompt_kill_minutes: int = 10

    # The per-session answer cap: after this many keystroke answers the
    # session is killed and its round re-queued -- a reviewer that keeps
    # producing prompts is diverging, and the narration says so. Floored at 1.
    prompt_max_answers: int = 5

    # Where the waiting markers are (see DEFAULT_WAITING_DIR). The hooks
    # read ALISSA_WAITING_DIR at run time; the container's config renderer
    # writes the same value here so the daemon looks where the hooks wrote.
    waiting_dir: str = DEFAULT_WAITING_DIR

    # The workspace janitor (issue #167; janitor.py): every
    # `janitor_interval_minutes` (0 = every pass), at the end of a pass, remove
    # each hub's `main/.review-scratch-*` and `REVIEW-*` folders older than
    # `janitor_grace_minutes` that no live session or open ledger round holds,
    # prune `.source`'s worktree records, and WARN once when the workspace
    # volume is at or above `janitor_warn_pct` (0 = never). ON by default: the
    # disk it reclaims fills a shared volume within weeks without it. At or
    # above that line the grace drops to `janitor_pressure_grace_minutes`
    # (issue #177), oldest first, until the volume is back under it.
    janitor_enabled: bool = True
    janitor_grace_minutes: int = DEFAULT_JANITOR_GRACE_MINUTES
    janitor_interval_minutes: int = DEFAULT_JANITOR_INTERVAL_MINUTES
    janitor_warn_pct: int = DEFAULT_JANITOR_WARN_PCT
    janitor_pressure_grace_minutes: int = DEFAULT_JANITOR_PRESSURE_GRACE_MINUTES
    # At or above `janitor_critical_pct` (issue #253; 0 = off) the sweep
    # ignores every grace for unheld folders, runs at once, and no round is
    # spawned.
    janitor_critical_pct: int = DEFAULT_JANITOR_CRITICAL_PCT

    dry_run: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "workspace_root", Path(self.workspace_root).expanduser().resolve()
        )
        object.__setattr__(
            self, "_repo_match", frozenset(r.casefold() for r in self.repos)
        )

    @property
    def state_db(self) -> Path:
        """Where the spawn ledger lives. Defaults inside the workspace so two
        daemons watching different workspaces never share one."""
        if self.state_path is None:
            return default_state_path(self.workspace_root)
        return Path(self.state_path).expanduser()

    @property
    def manifest_path(self) -> Path:
        return self.workspace_root / "alissa-workspace.yaml"

    @property
    def prompt_kill_seconds(self) -> int:
        """The unknown-dialog kill rung in seconds, floored at one minute
        here as well as in `build()` so a Config assembled without it can
        never kill a session on its first sighting."""
        return max(1, self.prompt_kill_minutes) * 60

    @property
    def prompt_quiet_floor(self) -> int:
        """`prompt_quiet_seconds` with the 30 s floor applied again
        (`build()` clamps, and so does the read)."""
        return max(30, self.prompt_quiet_seconds)

    @property
    def prompt_answer_cap(self) -> int:
        return max(1, self.prompt_max_answers)

    def hub_for(self, owner: str, repo: str) -> Path:
        return Path(
            self.hub_template.format(
                root=str(self.workspace_root), owner=owner, repo=repo
            )
        ).expanduser()

    def watches(self, full_name: str) -> bool:
        """Whether a PR in this repo is in scope.

        Two rules, deliberately different, and the difference is documented
        in the README because it is the one place the two modes disagree:

        * `static`: empty means EVERY repo that requests this reviewer, and a
          non-empty list matches exactly as it always has (unchanged, bit for
          bit -- this is the pre-#119 body).
        * `bows`: empty means NOTHING. The effective set is derived∪static,
          and an empty feed set must not widen to "every PR that requests
          me" -- for a self-run fleet the correct bound is the lanes. Matched
          case-insensitively, because a derived name is operator-typed feed
          text while GitHub's `repository_url` is canonical, and an exact
          compare would silently skip a repo whose feed title differs from
          the API by case alone.
        """
        if self.repos_source == REPOS_BOWS:
            return full_name.casefold() in self._repo_match
        return not self.repos or full_name in self.repos

    def trusts_feed_owner(self, actor_id: "str | None") -> bool:
        """May a Body of Work owned by this actor act as a repo feed?

        Fail-closed on a MISSING owner: a container whose provenance the
        payload does not state cannot be attributed, and an unattributable
        feed is exactly what the gate exists to refuse. Fail-closed on an
        EMPTY authority too, which is what makes the boot-time default safe to
        resolve outside this class -- before boot fills the list in (or when
        something skipped that step) every owner is untrusted and nothing is a
        feed, so a missing authority makes the mode INERT rather than open.
        Comparison is EXACT: actor ids are opaque, so normalising them could
        only ever widen the match."""
        return bool(actor_id) and actor_id in self.bow_owners

    def serves_author(self, login: str) -> bool:
        """Whether a PR by this login is in scope for the loop.

        Empty list = every author (the filter pattern, see the field). Otherwise
        membership case-insensitively, because GitHub logins are: a config
        saying `Alissa-App` must match the `alissa-app` the API returns, or the
        allowlist silently serves nobody -- the same failure mode `_string_list`
        exists to prevent. Mirrors `loop.ReviewWatcher._is_operator`.

        This is not the self-review guard and cannot stand in for it: an author
        listed here is still refused if it is the reviewer identity, because
        that check runs first and independently (see `loop.evaluate`).
        """
        if not self.authors:
            return True
        return login.lower() in {a.lower() for a in self.authors}

    def is_plan_repo(self, full_name: str) -> bool:
        """Whether `owner/repo` is a plans repository -- signal one of four.

        Case-insensitive, like `watches` under bows: GitHub names are. An
        entry whose owner is the `<owner>` placeholder matches its repository
        name under any owner, which is how the default names the plans
        repository without naming a fleet."""
        owner, _, name = full_name.partition("/")
        for entry in self.plan_repos:
            want_owner, _, want_name = entry.partition("/")
            if want_name.casefold() != name.casefold():
                continue
            if want_owner == PLAN_REPO_OWNER_PLACEHOLDER:
                return True
            if want_owner.casefold() == owner.casefold():
                return True
        return False

    def is_plan_author(self, login: str) -> bool:
        """Whether a PR by this login may be a plan PR -- signal two of four.
        EMPTY means NOBODY (fail closed; see the field)."""
        return bool(login) and login.lower() in {a.lower() for a in self.plan_authors}

    @classmethod
    def build(
        cls,
        workspace_root: Path,
        file_data: Mapping[str, Any] | None = None,
        overrides: Mapping[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> "Config":
        """Merge the layers and validate. `overrides` entries that are None mean
        "not specified on the CLI" and fall through to the file / defaults.

        `environ` is the fourth layer and applies to the env-backed keys
        (`task_list_bow_id`, `loop_events_enabled`, `fleet_vitals_enabled`,
        `repos_source`, `bows_refresh_polls`, `bow_owners`, the `janitor_*` keys); it wins over both of the others
        (see the module docstring). Defaults to the real environment, so
        callers that do not care pass nothing.
        """
        raw: dict[str, Any] = dict(file_data or {})

        if "workspace_root" in raw:
            raise ValueError(
                "workspace_root is not a config key — it is a property of the "
                "running process. Pass --workspace-root (or run the daemon from "
                "the workspace), and remove it from the config file."
            )

        # Allow "_"-prefixed keys as inline comments, since JSON has none.
        unknown = {k for k in set(raw) - set(CONFIG_KEYS) if not k.startswith("_")}
        if unknown:
            raise ValueError(
                f"unknown config key(s): {', '.join(sorted(unknown))}. "
                f"Valid keys: {', '.join(CONFIG_KEYS)}"
            )

        for key, value in (overrides or {}).items():
            if value is not None:
                raw[key] = value

        # Applied AFTER the CLI overrides, which is the whole of "file < CLI <
        # env": the variable is how a container hands the daemon an id that no
        # file on its volume and no argv in its unit carries, so it has to be
        # able to say something the other two do not.
        env_bow = env_task_list_bow_id(environ)
        if env_bow is not None:
            raw["task_list_bow_id"] = env_bow
        bow_id = raw.get("task_list_bow_id")
        if bow_id is not None and not isinstance(bow_id, str):
            # Deliberately NOT the `int(...)`/`bool(...)` coercion the numeric
            # keys around here use. Those coerce into a value the validation
            # below them then checks; there is nothing downstream to check an
            # id against, so `0` would coerce to a well-formed `--bow 0` that
            # can never resolve -- landing the deployment in the empty-answer
            # path instead of telling it anything. A misspelled KEY already
            # fails loudly at load; a mistyped VALUE should too.
            raise ValueError(
                f"task_list_bow_id must be the review BOW's Convex _id as a "
                f"string (or null for unset), got a {type(bow_id).__name__}"
            )
        # Normalised the same way the env layer is, so `""` from a config file
        # or a flag means "unset" too rather than `--bow ""` -- a call the CLI
        # takes and answers with nobody's tasks.
        bow_id = (bow_id or "").strip() or None

        # The loop-events toggle's env layer, applied after the CLI overrides
        # like the BOW id's above and for the same reason: the variable is how
        # a container flips telemetry without editing a file on its volume.
        env_events = env_loop_events_enabled(environ)
        if env_events is not None:
            raw["loop_events_enabled"] = env_events
        # ...and the fleet-vitals toggle (issue #126), the same rail through
        # the same reader.
        env_vitals = env_fleet_vitals_enabled(environ)
        if env_vitals is not None:
            raw["fleet_vitals_enabled"] = env_vitals

        # The three bows rails (issue #119), same layer and same reason: the
        # container hands the daemon its mode with one variable. Each is
        # applied only when NON-BLANK, so an unset platform variable reference
        # (which renders as "") leaves the file / CLI value standing.
        env_source = env_repos_source(environ)
        if env_source is not None:
            raw["repos_source"] = env_source
        env_polls = env_bows_refresh_polls(environ)
        if env_polls is not None:
            raw["bows_refresh_polls"] = env_polls
        env_owners = env_bow_owners(environ)
        if env_owners is not None:
            raw["bow_owners"] = env_owners
        # The janitor's rails (issue #167), same layer, same reason.
        raw.update(env_janitor(environ))
        # The plan allowlists (issue #148), same rail, same reason.
        env_plan_repos = env_plan_list(PLAN_REPOS_ENV, environ)
        if env_plan_repos is not None:
            raw["plan_repos"] = env_plan_repos
        env_plan_authors = env_plan_list(PLAN_AUTHORS_ENV, environ)
        if env_plan_authors is not None:
            raw["plan_authors"] = env_plan_authors
        # The discovery flag (issue #171), same layer, same reason.
        env_discovery = _env_bool(DISCOVERY_REVIEW_ENV, environ)
        if env_discovery is not None:
            raw["discovery_review"] = env_discovery
        discovery_review = raw.get("discovery_review", cls.discovery_review)
        if not isinstance(discovery_review, bool):
            # A JSON string "false" is truthy; refused rather than read as on.
            raise ValueError(
                f"discovery_review must be true or false, got {discovery_review!r}"
            )
        # The integration-check flag (issue #181), same layer, same reason.
        env_ic = _env_bool(INTEGRATION_CHECK_REVIEW_ENV, environ)
        if env_ic is not None:
            raw["integration_check_review"] = env_ic
        integration_check_review = raw.get(
            "integration_check_review", cls.integration_check_review
        )
        if not isinstance(integration_check_review, bool):
            raise ValueError(
                "integration_check_review must be true or false, "
                f"got {integration_check_review!r}"
            )

        source = raw.get("repos_source", cls.repos_source)
        if source not in _REPOS_SOURCES:
            raise ValueError(
                f"repos_source must be one of {sorted(_REPOS_SOURCES)}, got "
                f"{source!r}"
                + (f" (from {REPOS_SOURCE_ENV})" if env_source is not None else "")
            )

        refresh_polls = int(raw.get("bows_refresh_polls", cls.bows_refresh_polls))
        if refresh_polls < 1:
            raise ValueError(
                f"bows_refresh_polls must be >= 1 (1 = refresh every poll), "
                f"got {refresh_polls}"
            )

        bow_owners = normalize_bow_owners(raw.get("bow_owners", cls.bow_owners))

        endpoint = raw.get("alissa_endpoint", cls.alissa_endpoint)
        if not isinstance(endpoint, str):
            raise ValueError(
                f"alissa_endpoint must be a URL string, got a "
                f"{type(endpoint).__name__}"
            )
        # "" falls back to the default rather than building a client with an
        # empty base — the same unset-means-default reading every optional
        # string key here has.
        endpoint = _validate_alissa_endpoint(
            endpoint.strip() or cls.alissa_endpoint
        )

        mode = raw.get("on_missing_review_task", ON_MISSING_SPAWN)
        if mode not in _MISSING_MODES:
            raise ValueError(
                f"on_missing_review_task must be one of {sorted(_MISSING_MODES)}, got {mode!r}"
            )

        hub_mode = raw.get("on_missing_hub", HUB_SKIP)
        if hub_mode not in _HUB_MODES:
            raise ValueError(
                f"on_missing_hub must be one of {sorted(_HUB_MODES)}, got {hub_mode!r}"
            )

        repos = _string_list(raw.get("repos", ()), "repos", "owner/repo entries")
        authors = _string_list(
            raw.get("authors", ()), "authors", "GitHub logins"
        )
        operators = _string_list(
            raw.get("operators", ()), "operators", "GitHub logins"
        )
        plan_repos = _plan_list(
            raw.get("plan_repos", cls.plan_repos), "plan_repos",
            f"owner/repo (or {PLAN_REPO_OWNER_PLACEHOLDER}/repo) entries",
            _PLAN_REPO_RE,
        )
        plan_authors = _plan_list(
            raw.get("plan_authors", cls.plan_authors), "plan_authors",
            "GitHub logins", _GITHUB_LOGIN_RE,
        )
        if hub_mode == HUB_ADD and not repos and source == REPOS_STATIC:
            # Anyone who can request a review could otherwise cause an arbitrary
            # repo to be cloned onto this machine and opened as an agent's cwd.
            # Under `bows` an empty static list is the ORDINARY setup (the
            # whole point is that enrollment is not a config edit), and the
            # blast radius is bounded by the feed-authority gate instead: only
            # an allowlisted actor's container can enroll a repo at all, and
            # `watches` reads an empty derived∪static set as NOTHING.
            raise ValueError(
                "on_missing_hub='add' requires a non-empty repos allowlist "
                "(config `repos`, or one or more --repo flags) — auto-cloning "
                "whatever repo requests a review is unbounded. Under "
                "repos_source='bows' the feed-authority gate bounds it "
                "instead, and an empty static list is fine"
            )

        cap = int(raw.get("round_cap", cls.round_cap))
        if cap < 1:
            raise ValueError(f"round_cap must be >= 1, got {cap}")

        stability = int(raw.get("stability_rounds", cls.stability_rounds))
        if stability < 0:
            # 0 is legal and means "off", unlike round_cap's floor of 1: the
            # guard is an ADDITION to the loop, so switching it off has to be
            # expressible, and the value that expresses it is the one asking
            # for zero stable rounds.
            raise ValueError(f"stability_rounds must be >= 0, got {stability}")

        nonshipped = _string_list(
            raw.get("stability_nonshipped_globs", cls.stability_nonshipped_globs),
            "stability_nonshipped_globs",
            "path globs",
        )

        interval = int(raw.get("poll_interval", 60))
        if interval < MIN_POLL_INTERVAL:
            raise ValueError(
                f"poll_interval must be >= {MIN_POLL_INTERVAL} seconds, got {interval}"
            )

        grace = int(raw.get("reap_grace_seconds", cls.reap_grace_seconds))
        if grace < 0:
            raise ValueError(f"reap_grace_seconds must be >= 0, got {grace}")
        if grace >= STALE_ROUND_SECONDS:
            # The same number answers the stale-round liveness probe, whose
            # own window is STALE_ROUND_SECONDS. At or above it the
            # "idle-finished -> dead -> respawn" branch is unreachable: a
            # session can never have been quiet longer than the grace by the
            # time its round goes stale, so every stale round defers forever
            # and only the operator ping ever fires. Loud here rather than
            # silently wedged there.
            raise ValueError(
                f"reap_grace_seconds must be well under the {STALE_ROUND_SECONDS}s "
                f"stale-round window (it also gates the stale-round liveness "
                f"probe, whose respawn branch it would make unreachable), "
                f"got {grace}"
            )

        session_cap = int(raw.get("reap_session_cap", cls.reap_session_cap))
        if session_cap < 1:
            # 0 would page on every single live reviewer, which is the normal
            # state of a working loop -- an alarm that always fires is noise.
            raise ValueError(f"reap_session_cap must be >= 1, got {session_cap}")

        max_sessions = int(
            raw.get("max_concurrent_sessions", cls.max_concurrent_sessions)
        )
        if max_sessions < 1:
            # 0 would defer every round forever: no session may spawn, so no
            # slot ever frees. "Review nothing" is not a tuning value.
            raise ValueError(
                f"max_concurrent_sessions must be >= 1, got {max_sessions}"
            )
        if session_cap < max_sessions:
            # The alarm would then fire on load the gate considers healthy --
            # every poll of a fully-loaded, correctly-behaving daemon pages the
            # operator, and a page that fires in the steady state trains people
            # to ignore the one that matters. Refused at load rather than
            # discovered at 3am.
            raise ValueError(
                f"reap_session_cap ({session_cap}) must be >= "
                f"max_concurrent_sessions ({max_sessions}): the cap is the "
                f"page-worthy alarm and the gate is the spawn limit, so an "
                f"alarm below the limit pages on healthy load"
            )

        checks_wait = int(raw.get("checks_wait_seconds", cls.checks_wait_seconds))
        if checks_wait < 0:
            raise ValueError(f"checks_wait_seconds must be >= 0, got {checks_wait}")

        spawn_wait = int(
            raw.get("checks_spawn_wait_seconds", cls.checks_spawn_wait_seconds)
        )
        if spawn_wait < 0:
            raise ValueError(
                f"checks_spawn_wait_seconds must be >= 0, got {spawn_wait}"
            )

        cooldown = int(raw.get("verdict_cooldown_s", cls.verdict_cooldown_s))
        if cooldown < 0:
            raise ValueError(f"verdict_cooldown_s must be >= 0, got {cooldown}")

        escalate_after = int(raw.get(
            "evaluate_failure_escalate_after", cls.evaluate_failure_escalate_after
        ))
        if escalate_after < 1:
            raise ValueError(
                f"evaluate_failure_escalate_after must be >= 1, got {escalate_after}"
            )

        miss_ttl = int(
            raw.get("review_task_miss_ttl_polls", cls.review_task_miss_ttl_polls)
        )
        if miss_ttl < 1:
            # Refused rather than clamped: 0 reads as "turn the negative cache
            # off", but the cache is what bounds the widest read this daemon
            # makes, and a 0 would keep writing ledger rows nothing consults. An
            # operator who means "search every poll" has said something the
            # daemon cannot do, and should hear that at load rather than
            # discover it in the I/O bill.
            raise ValueError(
                f"review_task_miss_ttl_polls must be >= 1 (it is a number of "
                f"polls to suppress, and there is no value that disables the "
                f"negative cache), got {miss_ttl}"
            )

        token_env = raw.get("reviewer_token_env")
        if token_env is not None:
            token_env = str(token_env).strip()
            # The overwhelmingly likely way to get here is pasting the TOKEN in
            # place of the variable's name, which would leave a live credential
            # in a config file on a shared volume and then fail as "unset
            # variable" — an error that reads as though the secret were missing
            # rather than exposed. So the check is two-sided: it must LOOK like
            # a name, and it must not look like a credential. The value itself
            # is never echoed back (see _redact).
            if (
                not _ENV_NAME_RE.match(token_env)
                or _is_credential_shaped(token_env)
                or len(token_env) > MAX_ENV_NAME_LENGTH
            ):
                rotate = (
                    " If that is a credential, rotate it: it is now in a config file."
                    if _is_credential_shaped(token_env)
                    else ""
                )
                raise ValueError(
                    f"reviewer_token_env must be an environment variable NAME "
                    f"(e.g. 'REVLOOP_REVIEWER_GH_TOKEN') of at most "
                    f"{MAX_ENV_NAME_LENGTH} characters, not a value or a "
                    f"token — got {_describe(token_env)}.{rotate}"
                )

        # The prompt responder's knobs (issue #138). The mode is an enum
        # validated by NAME like repos_source (a typo must not read as
        # "off"); the three numbers have FLOORS rather than 0-sentinels --
        # none of them has a meaningful "off" value, and each floor is the
        # smallest value that cannot answer a session that is merely between
        # two tool calls -- and are clamped up with a warning, because none of
        # them is worth failing a boot.
        prompt_mode = str(raw.get("prompt_responder", cls.prompt_responder)).strip()
        if prompt_mode not in _PROMPT_MODES:
            raise ValueError(
                f"prompt_responder must be one of {sorted(_PROMPT_MODES)}, "
                f"got {prompt_mode!r}"
            )
        prompt_quiet = int(raw.get("prompt_quiet_seconds", cls.prompt_quiet_seconds))
        if prompt_quiet < 30:
            log.warning(
                "prompt_quiet_seconds=%d is below the 30 s floor — a shorter "
                "window would read a session between two tool calls as "
                "parked; clamping up to 30", prompt_quiet,
            )
            prompt_quiet = 30
        prompt_kill = int(raw.get("prompt_kill_minutes", cls.prompt_kill_minutes))
        if prompt_kill < 1:
            log.warning(
                "prompt_kill_minutes=%d is below the 1 min floor — the "
                "unknown-dialog ladder needs at least one poll between the "
                "dismissal and the kill; clamping up to 1", prompt_kill,
            )
            prompt_kill = 1
        prompt_answers = int(raw.get("prompt_max_answers", cls.prompt_max_answers))
        if prompt_answers < 1:
            log.warning(
                "prompt_max_answers=%d is below the floor of 1 — a cap of 0 "
                "would kill every session on its first prompt; clamping up "
                "to 1", prompt_answers,
            )
            prompt_answers = 1
        waiting_dir = str(raw.get("waiting_dir", cls.waiting_dir)).strip()
        if not waiting_dir:
            raise ValueError("waiting_dir must be a non-empty path")

        janitor_grace = int(
            raw.get("janitor_grace_minutes", cls.janitor_grace_minutes)
        )
        if janitor_grace < 1:
            # No 0-means-off here: `janitor_enabled` is the off switch, and a
            # zero grace would make a scratch folder removable the minute a
            # guard misses it.
            raise ValueError(
                f"janitor_grace_minutes must be >= 1, got {janitor_grace}"
            )
        janitor_interval = int(
            raw.get("janitor_interval_minutes", cls.janitor_interval_minutes)
        )
        if janitor_interval < 0:
            raise ValueError(
                f"janitor_interval_minutes must be >= 0 (0 = every pass), "
                f"got {janitor_interval}"
            )
        janitor_warn = int(raw.get("janitor_warn_pct", cls.janitor_warn_pct))
        if not 0 <= janitor_warn <= 100:
            raise ValueError(
                f"janitor_warn_pct must be between 0 and 100 (0 = never warn), "
                f"got {janitor_warn}"
            )
        janitor_pressure_grace = int(raw.get(
            "janitor_pressure_grace_minutes", cls.janitor_pressure_grace_minutes
        ))
        if janitor_pressure_grace < 1:
            # Same floor as the normal grace, for the same reason.
            raise ValueError(
                f"janitor_pressure_grace_minutes must be >= 1, "
                f"got {janitor_pressure_grace}"
            )
        janitor_critical = int(raw.get("janitor_critical_pct", cls.janitor_critical_pct))
        if not 0 <= janitor_critical <= 100:
            raise ValueError(
                f"janitor_critical_pct must be between 0 and 100 (0 = off), "
                f"got {janitor_critical}"
            )

        state_path = raw.get("state_path")
        return cls(
            workspace_root=Path(workspace_root),
            hub_template=raw.get("hub_template", cls.hub_template),
            poll_interval=interval,
            round_cap=cap,
            stability_rounds=stability,
            stability_nonshipped_globs=nonshipped,
            repos=repos,
            repos_source=source,
            bows_refresh_polls=refresh_polls,
            bow_owners=bow_owners,
            authors=authors,
            plan_repos=plan_repos,
            plan_authors=plan_authors,
            discovery_review=discovery_review,
            integration_check_review=integration_check_review,
            operators=operators,
            agent_profile=raw.get("agent_profile", "claude"),
            reviewer_login=raw.get("reviewer_login"),
            reviewer_token_env=token_env or None,
            state_path=Path(state_path).expanduser() if state_path else None,
            on_missing_review_task=mode,
            on_missing_hub=hub_mode,
            reap_grace_seconds=grace,
            reap_session_cap=session_cap,
            max_concurrent_sessions=max_sessions,
            checks_wait_seconds=checks_wait,
            checks_spawn_wait_seconds=spawn_wait,
            verdict_cooldown_s=cooldown,
            evaluate_failure_escalate_after=escalate_after,
            review_task_miss_ttl_polls=miss_ttl,
            task_list_self_scope=bool(raw.get("task_list_self_scope", False)),
            task_list_bow_id=bow_id,
            loop_events_enabled=bool(raw.get("loop_events_enabled", False)),
            fleet_vitals_enabled=bool(raw.get("fleet_vitals_enabled", False)),
            prompt_responder=prompt_mode,
            prompt_quiet_seconds=prompt_quiet,
            prompt_kill_minutes=prompt_kill,
            prompt_max_answers=prompt_answers,
            waiting_dir=waiting_dir,
            janitor_enabled=bool(raw.get("janitor_enabled", cls.janitor_enabled)),
            janitor_grace_minutes=janitor_grace,
            janitor_interval_minutes=janitor_interval,
            janitor_warn_pct=janitor_warn,
            janitor_pressure_grace_minutes=janitor_pressure_grace,
            janitor_critical_pct=janitor_critical,
            alissa_endpoint=endpoint,
            dry_run=bool(raw.get("dry_run", False)),
        )


def _string_list(value: Any, key: str, what: str) -> tuple[str, ...]:
    """A config list key as a tuple of non-empty, stripped strings.

    The guard is the point: JSON makes `"repos": "org/repo"` an easy typo, and
    Python would iterate it into single CHARACTERS -- an allowlist of 30-odd
    one-character names, which `watches()` then matches against nothing and the
    daemon quietly reviews no PR at all. Every list key goes through here so
    none of them can grow the footgun back.
    """
    if isinstance(value, str):
        raise ValueError(
            f"{key} must be a list of {what}, not a string (got {value!r})"
        )
    return tuple(str(item).strip() for item in value if str(item).strip())


def load_config_file(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).expanduser().read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object, got {type(data).__name__}")
    return data


def resolve_config_path(
    explicit: Path | None, workspace_root: Path, cwd: Path | None = None
) -> Path | None:
    """Find the config file: explicit path, then cwd, then the workspace root.

    Returns None when no config file exists — CLI arguments and defaults alone
    are a valid way to run. An explicit path that does not exist is an error.
    """
    if explicit is not None:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"config file not found: {path}")
        return path

    cwd = Path.cwd() if cwd is None else Path(cwd)
    for candidate in (cwd / CONFIG_FILENAME, Path(workspace_root) / CONFIG_FILENAME):
        if candidate.is_file():
            return candidate
    return None
