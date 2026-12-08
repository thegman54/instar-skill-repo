"""
repo_git — every remote git operation, performed where the credential lives.

WHY THIS EXISTS, stated plainly because the previous design read as safe and was not.

git-gate is a script inside the expert's own container, and the expert had `GH_TOKEN` in its
environment plus a global credential helper feeding it to any git command. So `git-gate push`
enforced a careful set of rules that `git push` ignored entirely. Proven by dry-run: an expert
could push an arbitrary ref, and could push `production` directly. git-gate's own header claims
"the expert's shell denies git push" — it did not. The rules were advice.

A rule enforced by the caller is not a rule. So the credential moves here, to a container the
expert cannot reach into, and the ref check runs in the same process that holds the token.
There is no ordering in which the check can be skipped and the push still happen, because they
are the same call.

THE MODEL IS THE COORDINATOR'S, which has always been right: no token, no git binary, no repo
mount — it acts only through tools that execute somewhere else. Applied to experts, that means
local git loses its remote and every network operation becomes a call. The expert keeps a shell
for builds (npm, npx, go — no policy's verify command uses git) and a read-only rootfs it
cannot install a credential helper back into.

WHAT IS ENFORCED, and nothing else is possible:

    fetch            always allowed — reading cannot damage anything
    push bot/<T>     only with an OPEN work unit for that repo and ticket
    push release/<K> only for a repo that is a member of that release group
    push <env>       never here. Promotion goes through the fleet's approval, failing closed
    batch            the coordinator only: pushes a NEW batch/<env>-<stamp> branch of fleet PR
                     heads merged --no-ff, and opens one PR into <env> (repo_batch.py)
    delete           never, at all
    force            only release/*, only with-lease, because it is rebuilt from base by design

The ticket in a bot branch must match a real work unit. That is the check that makes the
namespace mean something: without it `bot/` is a naming convention an expert can type anything
into, which is exactly as enforcing as the old arrangement.

ONE IMPLEMENTATION, TWO CALLERS. The MCP tool and the HTTP route git-gate calls both go through
`remote_op`. A security rule that exists twice is one that will eventually exist in two
versions, and the copy nobody is reading is the one that stays permissive.
"""

import asyncio
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

import structlog

from ..base import BaseTool, ToolResult

# Jira's GitHub automation transitions EVERY CLC key in a merged PR's title or body. 12-07: #271
# (CLC-4699 into testing) quoted CLC-4755 and moved it PROD-DEPLOY -> PROD-QA with no code on
# production. Other tickets are written "CLC 4755"; only the PR's own key stays a key.
_KEY_RE = re.compile(r"\b(CLC)-(\d+)\b", re.I)


def _defuse_keys(text: str, own: str = "") -> str:
    return _KEY_RE.sub(lambda m: m.group(0) if own and m.group(0).upper() == own
                       else f"{m.group(1)} {m.group(2)}", text or "")
from ..registry import register_tool
from .base import git_run, check_repo_access, git_env, sanitize_stderr

log = structlog.get_logger()

BOT_PREFIX = "bot/"
RELEASE_PREFIX = "release/"

# A unit's TESTING LANDING branch: bot/<TICKET>-testing, cut from testing, carrying only the
# unit's commits that testing does not already have, so its PR to testing contains the new
# work and nothing else. Needed the moment a ticket has a second round: round one reached
# testing as conflict-adjusted cherry-picks, so bot/<TICKET> -> testing re-applies it and
# conflicts (CLC-4555 CDS, 2026-11-14: four files, while the round-two commit alone applied
# clean). Same authority as the bot branch it lands — an open unit — and rebuilt from testing
# each round, so it is the one bot ref that may force-with-lease.
LANDING_SUFFIX = "-testing"
# -staging added 2026-11-15 with the staging promotion: a unit whose bot branch conflicts with
# staging lands through bot/<TICKET>-staging, cut from staging, exactly as -testing does.
LANDING_SUFFIXES = ("-testing", "-staging")


COORDINATOR_SLUG = os.environ.get("FLEET_COORDINATOR_SLUG", "fleet_cen_alex")


def tell_coordinator(repo: str, ref: str, sha: str, profile_slug: str) -> None:
    """A landing branch pushed by someone other than the coordinator: she opens its PR, so
    she has to hear about it. CLC-4555, 2026-11-16: the dev pushed bot/CLC-4555-staging and
    nothing told anyone; the PR opened only when a person rang her. Through the fleet's ring
    outbox, so it is retried if it does not land. Never raises."""
    ticket, landing = bot_ticket(ref)
    if not landing or not ticket or profile_slug == COORDINATOR_SLUG:
        return
    env = landing[1:]
    msg = (f"[LANDING BRANCH PUSHED] {profile_slug} pushed {ref} for {ticket} in {repo} at "
           f"{sha[:12]}. It was cut from {env} for the {env} PR. Read the unit notes for what "
           f"was picked and how any conflict was resolved, then open the PR yourself: repo_git "
           f"op=pr ref={ref} base={env}. If a PR into {env} from another branch is open for "
           f"this unit, close it with repo_git op=close and say what replaces it.")
    try:
        req = urllib.request.Request(
            FLEET_API + "/api/fleet/rings", method="POST",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"profile": COORDINATOR_SLUG, "conversation": f"fleet:ticket:{ticket}",
                             "message": msg, "purpose": "landing-pushed"}).encode())
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as exc:                                            # noqa: BLE001
        log.warning("repo_git_tell_coordinator_failed", ref=ref, error=str(exc)[:200])


def bot_ticket(ref: str) -> tuple:
    """(ticket, landing_suffix) for a bot ref — the suffix is "" for the plain bot branch and
    truthy for a landing branch; ("", "") for anything else."""
    if not ref.startswith(BOT_PREFIX):
        return "", ""
    rest = ref[len(BOT_PREFIX):]
    for suffix in LANDING_SUFFIXES:
        if rest.endswith(suffix) and TICKET_RE.match(rest[:-len(suffix)]):
            return rest[:-len(suffix)], suffix
    return (rest, "") if TICKET_RE.match(rest) else ("", "")

# Never pushable here under any argument. Listed by name rather than read from a policy file:
# policy is data, and data the caller can edit is not a guard.
NEVER = {"main", "master", "production", "production-v2", "testing", "staging",
         "develop", "HEAD"}

TICKET_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")

FLEET_API = os.environ.get("FLEET_API", "http://gatekeeper:8090")


async def _units(repo_slug: str, ticket: str) -> tuple:
    """Open work units for this repo and ticket, and the branch the coordinator named.

    Returns (count, named_branch). count is -1 for "could not ask", which the caller must
    fail closed on; named_branch is "" for a unit raised before branches were named.

    NOT over the fleet's HTTP API, which is how this was written first and why it returned
    502. The call arrives here via the gatekeeper's proxy, so asking the gatekeeper a question
    mid-request makes the chain gatekeeper -> tool-executor -> gatekeeper: re-entrant, and it
    deadlocks until something times out. The tables are in the same Postgres either way, so
    the hop bought nothing but a cycle.
    """
    from ...db import get_pool
    pool = get_pool()
    if not pool:
        return -1, ""      # unknown, not zero — the caller must fail closed on this
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT COALESCE(branch, '') AS branch FROM fleet_work_units
                WHERE upper(parent_key) = upper($1) AND repo_slug = $2
                  AND state <> ALL($3::text[])
                ORDER BY created_at""",
            ticket, repo_slug, ["done", "cancelled", "declined"])
    # The named branch comes back with the count because the two answers are one question:
    # "is this ref the work that was assigned". A count alone let any bot/<TICKET> spelling
    # through, which is how a manual that said feat/ went unnoticed for so long.
    named = next((r["branch"] for r in rows if r["branch"]), "")
    return len(rows), named


async def _release_member(repo_slug: str, group_key: str) -> int:
    """1 if this repo is a member of an open group, 0 if not, -1 if unknowable."""
    from ...db import get_pool
    pool = get_pool()
    if not pool:
        return -1
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """SELECT count(*) FROM fleet_release_groups g
                 JOIN fleet_release_members m ON m.group_id = g.id
                WHERE g.group_key = $1 AND m.repo_slug = $2
                  AND g.state NOT IN ('promoted', 'abandoned')""",
            group_key, repo_slug)


async def _eligible(repo_slug: str) -> str:
    """Whether the fleet may write to this repo at all: yes | off | unregistered | unknown.

    FOUR ANSWERS, NOT TWO, because the refusals are not the same refusal and a person reads
    them to decide what to do. "off" is a decision someone made and can revisit on the
    registry row; "unregistered" means the fleet has never been told this repository exists,
    which is usually a wrong remote rather than a policy to change; "unknown" means the guard
    could not ask. Collapsing them sent somebody looking for a flag to flip on a row that
    was not there.

    WHY THIS IS HERE AND WAS NOT. `fleet_eligible` is the flag that answers "may the fleet
    touch this repository", and `fleet_unit.py` has always described it as bounding what an
    expert can PUSH. It did not: nothing on any push path read it. The only reader was the
    PROMOTION check, so an ineligible repo refused the pull request and accepted the branch —
    and a `bot/<TICKET>` push was authorised on one condition, that an open work unit exists
    for the ticket and repo. Units are created by routing, which is a separate decision from
    eligibility, so two units on an ineligible repo were enough to make it pushable.

    Found 2026-11-08, with two open units sitting on `cenora-core-data-services` and
    `cenora-agency-links-api` — both marked ineligible precisely so the fleet would stay off
    them. The branch push would have gone through.

    A MISSING ROW IS A REFUSAL, not a default. A repo with no registry row is a repo the
    fleet was never told about, and the one thing a guard must not do is treat "I have never
    heard of this" as permission.
    """
    from ...db import get_pool
    pool = get_pool()
    if not pool:
        return "unknown"
    async with pool.acquire() as conn:
        # to_regclass first: the repo skill can be installed without the fleet skill, and a
        # failed statement would abort the surrounding transaction and surface as something
        # unrelated. Absent table is unknowable, not permitted.
        if not await conn.fetchval("SELECT to_regclass('fleet_registry') IS NOT NULL"):
            return "unknown"
        row = await conn.fetchrow(
            "SELECT fleet_eligible FROM fleet_registry WHERE repo_slug = $1", repo_slug)
    if row is None:
        return "unregistered"
    return "yes" if row["fleet_eligible"] else "off"


async def _registered_expert(repo_slug: str) -> str:
    """Which profile is the registered expert for this repo, or "" if it cannot be read.

    Read from the registry, like every other rule here, so it is not something the caller
    can assert about itself.
    """
    from ...db import get_pool
    pool = get_pool()
    if not pool:
        return ""
    try:
        async with pool.acquire() as conn:
            if not await conn.fetchval("SELECT to_regclass('fleet_registry') IS NOT NULL"):
                return ""
            return await conn.fetchval(
                "SELECT profile_slug FROM fleet_registry WHERE repo_slug = $1",
                repo_slug) or ""
    except Exception as exc:                                            # noqa: BLE001
        log.warning("registered_expert_lookup_failed", repo=repo_slug, error=str(exc)[:160])
        return ""


async def may_push(repo: str, ref: str) -> tuple:
    """Whether this ref may be published, and why either way.

    Checked against the FLEET, never against anything on disk: a local file is something the
    caller can write, and a guard the guarded party can edit is not a guard.
    """
    repo_slug = repo.split("/")[-1]

    # BEFORE the namespace rules, because eligibility is not about the ref. A repo the fleet
    # is not allowed to write to is not allowed a bot branch OR a release branch, and asking
    # "is this ref well formed" first would answer a narrower question than the one the flag
    # settles. Fails closed, the same rule every other check here follows.
    ok = await _eligible(repo_slug)
    if ok == "unknown":
        return False, ("cannot read the fleet registry to confirm "
                       f"{repo_slug} may be written to. Refusing rather than assuming.")
    if ok == "unregistered":
        return False, (f"{repo_slug} has no fleet registry row, so the fleet has never been "
                       "told this repository exists and nothing is pushed to it. Check the "
                       "remote first — a typo or the wrong owner looks exactly like this. "
                       "If the repository is real and the fleet should work it, a person "
                       "adds the registry row.")
    if ok == "off":
        return False, (f"{repo_slug} is not fleet-eligible, so nothing is pushed to it — not "
                       "a bot branch, not a release branch. An open work unit does not "
                       "override this: routing decides what work exists, eligibility decides "
                       "which repositories the fleet may write to at all, and they are "
                       "separate decisions by design. A person flips fleet_eligible on the "
                       "registry row; do not look for another way round it.")

    if ref.startswith(BOT_PREFIX):
        ticket, landing = bot_ticket(ref)
        if not ticket:
            return False, (f"{ref!r} is in the bot namespace but is not bot/<TICKET> or "
                           f"bot/<TICKET>-testing|-staging, e.g. bot/CLC-4156.")
        n, named = await _units(repo_slug, ticket)
        if n < 0:
            # Fails CLOSED, the same rule the promotion check follows: a gate that cannot
            # confirm it is allowed is not allowed.
            return False, ("cannot reach the database to confirm a work unit exists for "
                           f"{ticket}. Refusing rather than assuming.")
        if n == 0:
            return False, (f"no open work unit for {ticket} in {repo_slug}, so {ref} is not "
                           "work the coordinator asked for. Branches carry assigned work; one "
                           "matching no unit is untraceable by design.")
        # The unit NAMES its branch, so the ref is checked against that name rather than
        # merely against the ticket. Without this, every spelling under bot/<TICKET> passed
        # the same check and the expert was trusted to derive a name it had no reliable
        # source for — which is exactly how a repo manual saying `feat/` stayed invisible.
        # A unit raised before branches were named carries no name; those still pass on the
        # ticket alone rather than becoming unpushable.
        # A unit's recorded branch can already be its landing branch: delivery writes the
        # pushed ref back to the unit, so on CLC-4615 (2026-11-15) the unit read
        # bot/CLC-4615-testing and this check demanded bot/CLC-4615-testing-testing, a branch
        # that cannot exist. Compare base names, then add the landing suffix once.
        _, recorded_landing = bot_ticket(named)
        if recorded_landing:
            named = named[: -len(recorded_landing)]
        expected = (named + landing) if (named and landing) else named
        if expected and ref != expected:
            return False, (f"this unit's branch is {expected!r}, not {ref!r}. The coordinator "
                           "names the branch when it raises the work; use the name it gave "
                           "(a landing branch adds only "
                           f"{landing or '-testing'!r}) rather than composing one, and if that name "
                           "looks wrong say so instead of pushing a different ref.")
        return True, (f"open work unit for {ticket} in {repo_slug}"
                      + (f", branch named {named}" if named else "")
                      + (f" (its {landing[1:]} landing branch)" if landing else ""))

    if ref.startswith(RELEASE_PREFIX):
        group_key = ref[len(RELEASE_PREFIX):]
        n = await _release_member(repo_slug, group_key)
        if n < 0:
            return False, ("cannot reach the database to confirm release group "
                           f"{group_key}. Refusing rather than assuming.")
        if n == 0:
            return False, (f"{repo_slug} is not a member of an open release group "
                           f"{group_key!r}, so {ref} composes nothing for it.")
        return True, f"{repo_slug} is a member of release group {group_key}"

    return False, (f"{ref} is outside every namespace this can publish. Expert work is "
                   f"{BOT_PREFIX}<TICKET>; a composed release is {RELEASE_PREFIX}<KEY>. "
                   "Nothing else is pushable, including branches that merely look similar.")



async def _record(repo: str, op: str, ref: str, decision: str, reason: str,
                  profile_slug: str = "") -> None:
    """Write the decision down. Never raises.

    Best-effort on purpose, and in the opposite direction to the checks: a check that cannot
    confirm it is allowed refuses, but a RECORD that cannot be written must not turn a
    legitimate push into a failure. Losing a row costs visibility; refusing here would cost
    work that was properly authorised.
    """
    try:
        from ...db import get_pool
        pool = get_pool()
        if not pool:
            return
        ticket = bot_ticket(ref)[0]
        if not ticket and ref.startswith(RELEASE_PREFIX):
            ticket = ref[len(RELEASE_PREFIX):]
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO repo_git_decisions
                       (repo, op, ref, decision, reason, profile_slug, ticket)
                   VALUES ($1,$2,$3,$4,$5,$6,$7)""",
                repo, op, ref, decision, (reason or "")[:2000], profile_slug, ticket)
    except Exception as exc:
        log.warning("repo_git_record_failed", repo=repo, op=op, error=str(exc)[:200])


async def _report_pr(repo: str, ref: str, base: str, url: str, profile_slug: str) -> str:
    """Tell the fleet which PR this unit now holds. Returns "" or why it did not.

    WHY THIS HAS TO HAPPEN HERE. The landing poll — the only thing that moves a delivery
    rung — reads units where testing_pr/staging_pr/prod_pr is set. It does NOT discover
    pull requests; it refreshes the ones a unit already names. So a PR that is opened and
    not reported is invisible for ever: the ladder stays dark, nobody can tell whether the
    work landed, and the unit looks untouched. Measured on CLC-4555, where the branches were
    pushed and nothing could say so.

    `git-gate pr` has always reported, and its own endpoint's docstring says why it belongs
    in the same operation that created the request: "a coordinator doing it as a second tool
    call can forget the second call, and the panel would then offer a promote button beside
    a branch with no diff to read." This path was added later and never did it.

    Best effort, like report_gate: a PR that exists must not be rolled back because the
    fleet was unreachable. The failure is returned so the caller can say it out loud rather
    than let it pass as success.
    """
    ticket = bot_ticket(ref)[0]
    if not (ticket and url):
        return "no ticket in the ref, or no url" if not ticket else "the PR has no url"
    # The fleet names targets by environment, not by branch. A base that is not an
    # environment branch is a legitimate PR and simply has no rung to move.
    target = {"testing": "testing", "staging": "staging",
              "production": "prod", "prod": "prod", "master": "", "main": ""}.get(base, "")
    if not target:
        return ""
    import json as _j
    import urllib.request as _u
    body = _j.dumps({"repo_slug": repo.split("/")[-1], "parent_key": ticket,
                     "target": target, "url": url}).encode()
    req = _u.Request(FLEET_API + "/api/fleet/units/pr", data=body,
                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: _u.urlopen(req, timeout=10).read())
    except Exception as exc:                                            # noqa: BLE001
        log.warning("repo_git_pr_report_failed", repo=repo, ticket=ticket,
                    target=target, error=str(exc)[:200])
        return f"{type(exc).__name__}: {str(exc)[:160]}"
    log.info("repo_git_pr_reported", repo=repo, ticket=ticket, target=target)
    return ""


async def _fleet_pr_text(repo: str, ref: str) -> tuple:
    """(title, body) composed by the fleet for this unit, or ("", "") if it cannot say.

    WHY THE CALLER DOES NOT WRITE THIS. The defaults below produced two real pull requests
    titled "bot/CLC-4555: bot/CLC-4555" with the body "Opened by the repo expert gate",
    because nothing was passed and nothing asked. A request to merge has to say what the
    change is, what was proven about it, and what is still unchecked — and every one of
    those facts belongs to the fleet already: the unit's summary with its fidelity, the gate
    attestation and its sha, the changed files, the evidence recorded against the unit, the
    sibling units, and whether any post-deploy operation is even declared for the repo.

    A summary retyped by a model is a summary that drifts from the record, so this asks for
    the rendered one. Best effort: a fleet that cannot answer leaves the defaults in place
    rather than refusing to open the request.
    """
    ticket = bot_ticket(ref)[0]
    if not ticket:
        return "", ""
    import json as _j
    import urllib.request as _u
    url = (FLEET_API + "/api/fleet/units/" + urllib.parse.quote(repo.split("/")[-1])
           + "/" + urllib.parse.quote(ticket) + "/pr-body")
    try:
        raw = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _u.urlopen(url, timeout=15).read())
        out = _j.loads(raw.decode() or "{}")
    except Exception as exc:                                            # noqa: BLE001
        log.warning("pr_body_unavailable", repo=repo, ticket=ticket, error=str(exc)[:200])
        return "", ""
    if out.get("error"):
        log.info("pr_body_declined", repo=repo, ticket=ticket, why=out["error"][:160])
        return "", ""
    return (out.get("title") or ""), (out.get("body") or "")


async def remote_op(repo: str, op: str, ref: str = "", profile_slug: str = "",
                    token: str = None, ticket_hint: str = "", base: str = "",
                    title: str = "", body: str = "", draft: bool = False,
                    commits: list = None, verified: str = "", number: int = 0,
                    reason: str = "", numbers: list = None) -> tuple:
    """Validate, perform, and RECORD one remote operation. Returns (ok, payload_or_reason).

    Recording happens here, around the whole decision, rather than at each return. A dozen
    exits each responsible for remembering to log is a design where one of them eventually
    does not, and the one that forgets is never the boring one.
    """
    ok, payload = await _decide(repo, op, ref, profile_slug, token, ticket_hint,
                                base, title, body, draft, commits, verified, number, reason,
                                numbers=numbers)
    if ok:
        why = payload.get("why_allowed") or f"{op} performed"
        await _record(repo, op, ref, "allowed", why, profile_slug)
    else:
        # A rule saying no and git falling over are different events with different
        # follow-ups, so they are not collapsed into one status.
        failed = any(m in str(payload) for m in ("failed:", "could not", "timed out"))
        await _record(repo, op, ref, "failed" if failed else "refused",
                      str(payload), profile_slug)
    return ok, payload


async def _decide(repo: str, op: str, ref: str = "", profile_slug: str = "",
                  token: str = None, ticket_hint: str = "", base: str = "",
                  title: str = "", body: str = "", draft: bool = False,
                  commits: list = None, verified: str = "", number: int = 0,
                  reason: str = "", via_land: bool = False, numbers: list = None) -> tuple:
    """The decision itself, with no knowledge of how it gets recorded. `via_land` is set only
    by op=land's own PR call (D15), never from the tool's input."""
    if op not in ("fetch", "push", "promote", "pr", "land", "close", "update_base", "batch"):
        return False, (f"unknown op {op!r} — expected fetch, push, promote, pr, land, close, "
                       "update_base or batch")

    valid, path, _access, error, _branch = await check_repo_access(
        repo, "read" if op == "fetch" else "push", profile_slug)
    if not valid:
        return False, error

    ref = (ref or "").strip()
    if ref and not REF_RE.match(ref):
        # Refused on SHAPE before the value is interpolated anywhere. A ref reaches a command
        # line; the place to stop a strange one is before it is used, not after.
        return False, f"{ref!r} is not a usable branch name"

    if not token:
        from ...credentials import CredentialFetcher
        creds = await CredentialFetcher().get_credentials("repo_git", ["GITHUB_TOKEN"])
        token = creds.get("GITHUB_TOKEN")
    if not token:
        return False, "no GITHUB_TOKEN available — refusing rather than attempting unauth'd"

    auth = f"https://x-access-token:{token}@github.com/{repo}.git"

    def scrub(text):
        return sanitize_stderr(text or "").replace(token, "***")

    if op == "fetch":
        # `git fetch <url> --all` is rejected by git: --all means "every configured remote",
        # which cannot be combined with naming one.
        #
        # AN EXPLICIT REFSPEC IS LOAD-BEARING, and its absence was a silent defect. Fetching a
        # URL rather than a named remote carries no configured refspec, so git writes
        # FETCH_HEAD and updates NO remote-tracking ref. `origin/<branch>` therefore never
        # moved, no matter how many times anything fetched: the testbed's `origin/production`
        # sat at the clone's commit while the remote was a commit ahead, and `git-gate sync`
        # read that stale ref and reported the checkout current. Everything downstream
        # inherited it — "is this commit published" compared against a ref frozen at clone
        # time, so pushed work read as unpushed.
        #
        # Forced (`+`) because these refs mirror the remote and are never edited locally;
        # a non-fast-forward there means the remote branch moved, which is the case this
        # exists to notice.
        remote_name = (git_run(["git", "-C", path, "remote"], capture_output=True,
                                      text=True, timeout=30).stdout.split() or ["origin"])[0]
        refspec = (f"+refs/heads/{ref}:refs/remotes/{remote_name}/{ref}" if ref
                   else f"+refs/heads/*:refs/remotes/{remote_name}/*")
        args = ["fetch", auth, refspec]
        r = git_run(["git", "-C", path, *args], capture_output=True, text=True,
                           timeout=180)
        if r.returncode != 0:
            return False, f"fetch failed: {scrub(r.stderr)[-500:]}"
        return True, {"repo": repo, "op": "fetch", "ref": ref or "(all)",
                      "output": scrub(r.stderr or r.stdout)[-600:]}


    # ---------------------------------------------------------------- close
    # Close a pull request the FLEET opened (head bot/...), with the reason posted on it.
    # CLC-4615/4555, 2026-11-16: three wrong or replaced PRs (#142, #143, #267) needed a
    # person to close them, because the fleet could open a PR and never take one back.
    # Merging stays a person's; closing only withdraws a request, and it can be reopened.
    if op == "close":
        reason = (reason or "").strip()
        try:
            number = int(number or 0)
        except (TypeError, ValueError):
            number = 0
        if number <= 0 or len(reason) < 15:
            return False, ("close needs the PR `number` and a `reason` (at least a sentence: "
                           "what replaces it, or why it is withdrawn). The reason is posted "
                           "on the PR.")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "instar-repo-git",
                   "Content-Type": "application/json"}

        def _gh(url, data=None, method="GET"):
            req = urllib.request.Request(
                url, data=(json.dumps(data).encode() if data is not None else None),
                headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode() or "null")
        api = f"https://api.github.com/repos/{repo}"
        try:
            pr = _gh(f"{api}/pulls/{number}")
        except Exception as exc:                                        # noqa: BLE001
            return False, f"could not read PR #{number}: {scrub(str(exc))[:200]}"
        head = ((pr or {}).get("head") or {}).get("ref", "")
        if not head.startswith(BOT_PREFIX):
            return False, (f"PR #{number} comes from {head!r}, not a fleet branch "
                           f"({BOT_PREFIX}...). Only a request the fleet opened may be "
                           "closed here; anyone else's is a person's call.")
        if pr.get("merged"):
            return False, f"PR #{number} is already merged; there is nothing to close."
        if pr.get("state") == "closed":
            return True, {"repo": repo, "op": "close", "number": number, "already": True,
                          "why_allowed": "it was already closed"}
        try:
            _gh(f"{api}/issues/{number}/comments", {"body": f"Closed by the fleet: {reason}"},
                "POST")
            _gh(f"{api}/pulls/{number}", {"state": "closed"}, "PATCH")
        except Exception as exc:                                        # noqa: BLE001
            return False, f"closing PR #{number} failed: {scrub(str(exc))[:300]}"
        log.info("repo_git_close", repo=repo, number=number, head=head)
        return True, {"repo": repo, "op": "close", "number": number, "head": head,
                      "why_allowed": f"a fleet PR ({head}), closed with its reason posted"}

    # ---------------------------------------------------------------- batch
    # Several fleet PRs into one PR for an environment: one merge, one deploy (repo_batch.py).
    # The coordinator's, like opening a PR, and only when a person asks for it. It pushes only
    # batch/<env>-<stamp>, a new name each time, and merges nothing into the environment.
    if op == "batch":
        env = (ref or "").strip()
        slug = repo.split("/")[-1]
        eligible = await _eligible(slug)
        if eligible != "yes":
            return False, f"{slug} is not fleet-eligible ({eligible}); nothing is pushed to it"
        expert = await _registered_expert(slug)
        if not expert:
            return False, (f"cannot read which profile is the registered expert for {slug}, so "
                           "whether you may open this request cannot be decided. Refusing.")
        if profile_slug and profile_slug == expert:
            return False, (f"{profile_slug} is the registered expert for {slug}; a batch PR is "
                           "the coordinator's to open, like any PR.")
        from .repo_batch import batch                                   # noqa: PLC0415
        ok, payload = await batch(path, auth, scrub, token, repo, env, numbers or [],
                                  profile_slug)
        if ok and isinstance(payload, dict):
            payload.update({"repo": repo,
                            "why_allowed": json.dumps({"batch": payload.get("branch"),
                                                       "pr": (payload.get("pr") or {}).get("url"),
                                                       "carried": [m["number"] for m in
                                                                   payload.get("merged") or []]})[:1900]})
            log.info("repo_git_batch", repo=repo, env=env, branch=payload.get("branch"),
                     carried=len(payload.get("merged") or []))
        return ok, payload

    # ---------------------------------------------------------------- land
    # Cut bot/<TICKET>-<env> from <env> and cherry-pick the ticket's commits (repo_land.py).
    # Same authority as pushing that landing branch: an open unit for the ticket.
    if op == "update_base":
        # One Track R2: a branch that has landed anywhere is brought up to date by MERGING
        # production into it, never by rebase (its commits are already in an environment).
        ticket = (ticket_hint or bot_ticket(ref)[0] or "").strip().upper()
        if not TICKET_RE.match(ticket):
            return False, "update_base needs `ticket` (or ref=bot/<TICKET>)"
        allowed, why = await may_push(repo, f"bot/{ticket}")
        if not allowed:
            return False, why
        # Alex's rule: the env never merges into the branch. update_base runs only on his
        # one-time approval for this ticket (fleet_update_base_approval, migration 107);
        # running it consumes the approval. 2026-12-08, after CLC-4590.
        from ...db import get_pool                                      # noqa: PLC0415
        pool = get_pool()
        if not pool:
            return False, "update_base refused: cannot check Alex's approval (no database)"
        async with pool.acquire() as conn:
            approval = await conn.fetchval(
                """UPDATE fleet_update_base_approval SET used_at = now(), used_by = $2
                    WHERE id = (SELECT id FROM fleet_update_base_approval
                                 WHERE upper(ticket) = $1 AND used_at IS NULL
                                 ORDER BY approved_at LIMIT 1)
                RETURNING id""", ticket, profile_slug or "")
        if not approval:
            return False, (f"update_base refused for {ticket}: it merges production INTO the ticket "
                           "branch, which Alex allows only case by case. A follow-up is a new commit "
                           "on bot/<TICKET>, and land carries only the commits you name. If you "
                           "really need production in the branch, ask with fleet_escalate and say "
                           "why; Alex's approval is recorded for this ticket, then run it once.")
        from .repo_land import update_base                              # noqa: PLC0415
        ok, payload = await update_base(path, auth, scrub, ticket, repo, profile_slug)
        if ok and isinstance(payload, dict):
            payload.update({"repo": repo, "why_allowed": why})
        return ok, payload

    if op == "land":
        ticket = (ticket_hint or "").strip().upper()
        if not TICKET_RE.match(ticket):
            return False, "land needs `ticket`, e.g. CLC-4615"
        landing = f"bot/{ticket}-{ref}"
        allowed, why = await may_push(repo, landing)
        if not allowed:
            return False, why
        from .repo_land import land                                     # noqa: PLC0415
        ok, payload = await land(path, auth, scrub, ref, ticket, commits or [], verified,
                                 profile_slug, repo=repo)
        if not ok:
            return ok, payload
        payload.update({"repo": repo, "why_allowed": why})
        log.info("repo_git_land", repo=repo, ticket=ticket, env=ref,
                 mode=(payload.get("landing_decision") or {}).get("chosen"))
        # D15: landing OPENS the PR. The person's merge is the one gate, so the request has to
        # carry everything needed to audit it: how it landed and why, the exact commits, and
        # any recipe with who approved it. Composed from the fleet's record, plus this.
        head = payload.get("pr_head") or payload.get("branch") or landing
        _t, _b = await _fleet_pr_text(repo, head)
        dec = payload.get("landing_decision") or {}
        audit = [
            "", "---", "**Landing record (fleet)**",
            f"- mode: `{payload.get('mode') or dec.get('chosen')}` (policy landing `{(dec.get('policy') or {}).get('landing')}`, "
            f"drift {dec.get('drift')} on `{ref}` vs `{dec.get('prod_branch')}`)",
            f"- head: `{head}` @ {payload.get('head_sha') or payload.get('head')}, "
            f"`{ref}` @ {payload.get('env_sha') or payload.get('cut_from')}",
        ]
        for a in payload.get("recipes_applied") or []:
            audit.append(f"- recipe `{a['recipe']}` for `{a['path']}`, approved by {a['approved_by']}")
        if dec.get("policy_problems"):
            audit.append("- policy fell back to safest: " + "; ".join(dec["policy_problems"]))
        files = payload.get("files") or []
        audit.append(f"- the ticket's files ({len(files)}): " + ", ".join(
            (f if isinstance(f, str) else f.get("path", "")) for f in files[:40]))
        if "net_files" in payload:
            net = payload["net_files"] or []
            audit.append(f"- what this PR changes on `{ref}` ({len(net)}): "
                         + (", ".join(net[:40]) or "nothing (already identical)"))
        mv = payload.get("merged_verify")
        if mv:
            audit.append("- merged tree verified: "
                         + ("passed" if mv.get("ok") else "FAILED") + " ("
                         + "; ".join(f"{o['cmd']} exit {o['exit']}" for o in mv.get("ran") or [])
                         + ")")
        audit.append("- landed by: " + (profile_slug or "unknown"))
        pr_ok, pr = await _decide(repo, "pr", head, profile_slug, token, ticket, ref,
                                  _t, (_b or "") + "\n".join(audit), via_land=True)
        payload["pr"] = pr if pr_ok else {"error": pr}
        if not pr_ok:
            log.warning("repo_git_land_pr_failed", repo=repo, ticket=ticket, error=str(pr)[:200])
        # What repo_git_decisions keeps for this land (remote_op records why_allowed).
        payload["why_allowed"] = json.dumps({
            "allowed": why, "mode": dec.get("chosen"), "drift": dec.get("drift"),
            "head": head, "head_sha": payload.get("head_sha") or payload.get("head"),
            "recipes": [a.get("recipe") for a in payload.get("recipes_applied") or []],
            "pr": (pr.get("url") if pr_ok and isinstance(pr, dict) else f"FAILED: {str(pr)[:160]}"),
        })[:1900]
        return ok, payload

    # ---------------------------------------------------------------- pr
    #
    # WHY THIS IS HERE AT ALL, 2026-11-07. Creating a pull request was the one remote
    # operation that never moved. On 2026-09-23 the GitHub credential was taken out of the
    # expert-runner container and put here, in the same process as the ref check, because a
    # credential helper in that container meant these rules were advice `git push` ignored.
    # fetch, push and promote came with it; `gh pr create` stayed behind, shelling out in a
    # container that from then on had no credential and no `gh` login. It therefore failed
    # every time -- not only for `git-gate pr staging`, but for the DRAFT PR that every push
    # tries to open, which is the artifact a person is supposed to read before approving a
    # promotion. The promote button had no diff beside it, and the only trace was a warning
    # on stderr that nothing collected.
    #
    # OPENING A PR NEEDS NO FLEET APPROVAL, unlike promote. A pull request is a REQUEST for
    # review; it changes no environment and merging it is a human act performed in GitHub.
    # Requiring an approval to ask for one would invert the order the whole flow depends on:
    # the PR is the thing the approval is granted ON.
    #
    # The REST API rather than `gh`: this process holds the token and must not hand it to a
    # subprocess environment, and nothing here should depend on a CLI being installed and
    # logged in. One POST, one documented response shape.
    if op == "pr":
        if not ref:
            return False, "pr needs a head ref — name the branch to open the request from"
        base = (base or "").strip()
        if not base:
            return False, "pr needs a base — the branch the request is opened against"
        if not REF_RE.match(base):
            return False, f"{base!r} is not a usable branch name"

        # The head is held to the SAME rule as push: a pull request from a branch that is not
        # traceable work is not something this path opens, and a branch that was never
        # pushable cannot have reached the remote to be PR'd anyway.
        if ref in NEVER or ref.split("/")[-1] in NEVER:
            return False, (f"{ref} is an environment branch; a pull request is opened FROM "
                           "work and INTO an environment, not the other way round.")
        allowed, why = await may_push(repo, ref)
        if not allowed:
            return False, why

        # AN EXPERT PUSHES BRANCHES. IT DOES NOT OPEN PULL REQUESTS.
        #
        # The division is the point of having two profiles: the expert works one repository
        # and can attest its own build; the coordinator sees the ticket, the sibling units,
        # the preflight against testing and what has to be run after a deploy, and is
        # therefore the only party that can write a request a human can act on. An expert
        # opening its own PR produces exactly what it produced on 2026-11-10 — title
        # "bot/CLC-4555: bot/CLC-4555", body "Opened by the repo expert gate" — because it
        # is being asked to summarise a decision it did not make.
        #
        # Checked here rather than left to the tool belt because repo_git is ONE tool and
        # both profiles hold it: the expert needs fetch and push from the same surface.
        # Exposing the pr op on 2026-11-10 therefore handed the expert a capability the
        # belts had deliberately withheld — the coordinator carries repo_pr and repo_push,
        # the expert carries neither — and it opened two requests within minutes.
        #
        # Unknown does not pass. If the registry cannot be read, nobody is named as the
        # expert and this cannot tell whether the caller is it.
        # One exception (D15, 2026-11-25): op=land opens the PR itself, with a body the FLEET
        # composes (_fleet_pr_text) plus the landing record. Nobody is summarising a decision
        # they did not make, which is what this rule guards against.
        expert = "" if via_land else await _registered_expert(repo.split("/")[-1])
        if not expert and not via_land:
            return False, ("cannot read which profile is the registered expert for "
                           f"{repo.split('/')[-1]}, so whether you are allowed to open this "
                           "request cannot be decided. Refusing rather than assuming.")
        if profile_slug and profile_slug == expert:
            return False, (
                f"{profile_slug} is the registered expert for {repo.split('/')[-1]}, and an "
                "expert pushes branches rather than opening pull requests. Push the branch "
                "and say it is ready; the coordinator opens the request, because the body "
                "has to say how to test it and what to run afterwards — which needs the "
                "ticket, the sibling units and the preflight, none of which you can see.")

        # And the base must BE an environment. This path exists to reach staging and
        # production by review; a PR between two ordinary branches is not its business and
        # would be a way to route work somewhere nobody is watching.
        if base not in NEVER:
            return False, (f"{base!r} is not an environment branch. A pull request here is "
                           "how work reaches an environment for a person to merge.")

        # A landing branch is cut from ONE environment and goes back into that one only.
        # CLC-4615, 2026-11-16: bot/CLC-4615-testing (cut from testing) was opened into
        # staging and carried all of testing with it: 529 files, +18,881/-3,458.
        # ONE TRACK, production (rule R3/R5): production receives only a ticket's own branch,
        # and only once everything on it has passed through staging. A landing branch (cut
        # from testing or staging) or any other head would carry that environment's history.
        from .repo_land import _policy_value, _git as _lgit             # noqa: PLC0415
        prod = _policy_value(repo, "prod_branch", "production")
        if base == prod:
            t, lsuffix = bot_ticket(ref)
            if not t or lsuffix:
                return False, (f"into {prod}, the head must be bot/<TICKET> itself (got {ref}). "
                               "Landing branches carry an environment's history.")
            git_run(["git", "-C", path, "fetch", auth, "+refs/heads/*:refs/remotes/origin/*"],
                    timeout=300)
            missing = _lgit(path, "rev-list", "--no-merges", f"origin/staging..origin/{ref}"
                            ).stdout.split()
            if missing:
                return False, (f"{len(missing)} commit(s) on {ref} are not on staging "
                               f"({', '.join(m[:10] for m in missing[:5])}). Production takes "
                               "only what staging has tested: land on staging first.")

        _, landing = bot_ticket(ref)
        if landing and landing != f"-{base}":
            return False, (f"{ref} is the {landing[1:]} landing branch: it was cut from "
                           f"{landing[1:]} and carries {landing[1:]}'s history, so a PR into "
                           f"{base} would bring all of {landing[1:]} with it. Open {base} "
                           f"from bot/<TICKET>, or, if that conflicts with {base}, have the "
                           f"dev cut bot/<TICKET>-{base} from origin/{base} with only the "
                           "unit's commits.")

        owner = repo.split("/")[0]
        api = f"https://api.github.com/repos/{repo}/pulls"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "instar-repo-git",
            "Content-Type": "application/json",
        }

        def _api(url, data=None, method="GET"):
            req = urllib.request.Request(
                url, data=(json.dumps(data).encode() if data is not None else None),
                headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode() or "null")

        # Composed from the record when the caller passes nothing, which is the normal
        # case: the facts are the fleet's, not the caller's recollection.
        if not (title and body):
            _t, _b = await _fleet_pr_text(repo, ref)
            title = title or _t
            body = body or _b
        own_key = (ticket_hint or bot_ticket(ref)[0] or "").strip().upper()
        payload = {
            "title": _defuse_keys((title or f"{ticket_hint or ref}: {ref}")[:250], own_key),
            "head": ref,
            "base": base,
            "body": _defuse_keys((body or "Opened by the repo expert gate. Merging is a human "
                                          "decision.")[:60000], own_key),
            "draft": bool(draft),
        }
        try:
            _status, created = _api(api, payload, "POST")
            log.info("repo_git_pr", repo=repo, ref=ref, base=base,
                     number=created.get("number"), draft=bool(draft))
            reported = await _report_pr(repo, ref, base, created.get("html_url", ""),
                                        profile_slug)
            return True, {"repo": repo, "op": "pr", "ref": ref, "base": base,
                          "url": created.get("html_url", ""),
                          "number": created.get("number"), "existing": False,
                          "reported_to_fleet": not reported,
                          "report_error": reported,
                          "why_allowed": why}
        except urllib.error.HTTPError as err:
            detail = ""
            try:
                detail = err.read().decode()[:600]
            except Exception:                                           # noqa: BLE001
                pass
            # ALREADY OPEN IS NOT A FAILURE. Re-running the flow -- which the gate does on
            # every push -- must not break because the request it would create is already
            # there. GitHub answers 422 for that, so the existing one is looked up and
            # returned, making this idempotent rather than merely tolerant.
            if err.code == 422 and "pull request already exists" in detail.lower():
                try:
                    _s, found = _api(
                        f"{api}?state=open&base={urllib.parse.quote(base)}"
                        f"&head={urllib.parse.quote(owner + ':' + ref)}")
                    if found:
                        # Reported on the idempotent path too: the first attempt may have
                        # created the PR and failed to report it, and this is the retry.
                        reported = await _report_pr(
                            repo, ref, base, found[0].get("html_url", ""), profile_slug)
                        return True, {"repo": repo, "op": "pr", "ref": ref, "base": base,
                                      "url": found[0].get("html_url", ""),
                                      "number": found[0].get("number"), "existing": True,
                                      "reported_to_fleet": not reported,
                                      "report_error": reported,
                                      "why_allowed": "a pull request was already open"}
                except Exception as exc:                                # noqa: BLE001
                    return False, (f"a pull request from {ref} into {base} already exists, "
                                   f"and it could not be looked up ({scrub(str(exc))[:200]})")
                return True, {"repo": repo, "op": "pr", "ref": ref, "base": base,
                              "url": "", "number": None, "existing": True,
                              "why_allowed": "a pull request was already open"}
            return False, (f"opening a pull request from {ref} into {base} failed "
                           f"({err.code}): {scrub(detail)[:400]}")
        except Exception as exc:                                        # noqa: BLE001
            return False, (f"opening a pull request from {ref} into {base} failed: "
                           f"{scrub(str(exc))[:400]}")

    # ---------------------------------------------------------------- promote
    #
    # The ONE path that may push an environment branch, and it is not a hole in the NEVER list
    # — it is a different question with a different answer. `push` asks "is this a ref an
    # expert may publish"; `promote` asks "has a person approved this reaching an environment",
    # which only the fleet can answer and which fails closed when it cannot.
    #
    # The merge itself already happened locally, where it costs nothing and can be abandoned.
    # What is privileged is publishing the result.
    if op == "promote":
        env = ref or "testing"
        if env not in NEVER:
            return False, (f"{env!r} is not an environment branch; promote publishes an "
                           "environment, and ordinary refs go through push.")
        ticket = (ticket_hint or "").strip()
        if not TICKET_RE.match(ticket):
            return False, ("promote needs the ticket whose promotion was approved — without "
                           "it there is nothing to check an approval against.")
        # Asked over HTTP deliberately, unlike the checks above: "is this promotion approved"
        # is a decision the fleet composes from several tables plus the release group's order,
        # and duplicating that reasoning here is how two answers to one question appear.
        # The re-entrancy that broke the work-unit check does not apply — promote is called by
        # git-gate directly, not through the gatekeeper's proxy of this route.
        try:
            answer = json.loads(urllib.request.urlopen(
                FLEET_API + f"/api/fleet/units/{repo.split('/')[-1]}/{ticket}/promotion",
                timeout=20).read())
        except Exception as exc:
            return False, (f"could not reach the fleet to check whether promoting {ticket} is "
                           f"approved ({exc}). Refusing: a gate that cannot confirm it is "
                           "allowed is not allowed.")
        if not answer.get("allowed"):
            return False, f"promotion not approved — {answer.get('reason', 'no reason given')}"

        r = git_run(["git", "-C", path, "push", auth, f"{env}:{env}"],
                           capture_output=True, text=True, timeout=300)
        out = scrub((r.stderr or "") + (r.stdout or ""))
        if r.returncode != 0:
            return False, f"promotion push of {env} failed: {out[-600:]}"
        log.info("repo_git_promote", repo=repo, env=env, ticket=ticket)
        return True, {"repo": repo, "op": "promote", "ref": env, "ticket": ticket,
                      "why_allowed": answer.get("reason", ""), "output": out[-600:]}

    # ---------------------------------------------------------------- push
    if not ref:
        return False, "push needs a ref — name the branch to publish"

    # Both the whole ref and its last segment, so refs/heads/production and
    # bot/../../production are caught by the same rule rather than by a special case each.
    if ref in NEVER or ref.split("/")[-1] in NEVER:
        return False, (f"{ref} is an environment branch and is never pushed here. Reaching an "
                       "environment goes through the fleet's promotion approval, which a "
                       "person grants.")

    allowed, why = await may_push(repo, ref)
    if not allowed:
        return False, why

    # --force-with-lease only for release branches, which are rebuilt from base by design and
    # so are legitimately non-fast-forward. Everything else fast-forwards or fails; an expert
    # that needs history rewritten has a problem a force push would hide.
    cmd = ["push", auth, f"{ref}:{ref}"]
    if ref.startswith(RELEASE_PREFIX) or bot_ticket(ref)[1]:
        # THE LEASE NEEDS AN EXPLICIT EXPECTED VALUE. A bare --force-with-lease compares with
        # the remote-tracking ref, and a push to an authenticated URL has none, so git refused
        # every push to a bot branch that already existed on GitHub: "! [rejected] (stale
        # info)" (CLC-4665, 2026-11-18: the dev's fix c04c75f3 could not reach PR #270, two
        # fetches did not help). The expected value is what the remote holds right now, read
        # over the same URL; a branch the remote does not have yet is leased as absent.
        ls = git_run(["git", "-C", path, "ls-remote", auth, f"refs/heads/{ref}"],
                     capture_output=True, text=True, timeout=60)
        if ls.returncode != 0:
            return False, (f"could not read {ref} on the remote to lease it: "
                           f"{scrub(ls.stderr or '')[-300:]}")
        expect = (ls.stdout.split() or [""])[0]
        cmd.insert(1, f"--force-with-lease=refs/heads/{ref}:{expect}")

    r = git_run(["git", "-C", path, *cmd], capture_output=True, text=True,
                       timeout=300)
    out = scrub((r.stderr or "") + (r.stdout or ""))
    if r.returncode != 0:
        return False, f"push of {ref} failed: {out[-600:]}"

    log.info("repo_git_push", repo=repo, ref=ref, profile=profile_slug)
    if bot_ticket(ref)[1]:
        head = git_run(["git", "-C", path, "rev-parse", ref]).stdout.strip()
        tell_coordinator(repo, ref, head, profile_slug)
    return True, {"repo": repo, "op": "push", "ref": ref, "why_allowed": why,
                  "output": out[-600:]}


@register_tool
class RepoGitTool(BaseTool):
    """Remote git operations, with the ref check in the same process as the credential."""

    @property
    def name(self) -> str:
        return "repo_git"

    @property
    def description(self) -> str:
        return (
            "Remote git for a repository you work in (One Track: the SAME commits reach every "
            "environment, by merge). Your container has no credential; this is the only path "
            "to a remote.\n\n"
            "  fetch — always.\n"
            "  push ref=bot/<TICKET> — needs an OPEN work unit for this repo and ticket. Never "
            "rebase or force-push it once it has landed anywhere.\n"
            "  update_base ticket=<KEY> — REFUSED unless Alex approved it for <KEY> (one-time). Brings bot/<KEY> up to date by MERGING production into "
            "it (never rebase). A conflict stops and names the files and commits: escalate.\n"
            "  land ref=<testing|staging> ticket=<KEY> — deliver the ticket to that environment "
            "AND open its PR (with the landing record in the body). The repo's policy decides "
            "how: a clean merge opens the PR from bot/<KEY> itself; a conflict is resolved only "
            "by a person-approved recipe for that exact conflict (see repo_recipe), else it "
            "stops and names the other tickets; a hunk changed by someone outside the fleet "
            "always stops. If the environment has drifted from production, it falls back to "
            "carrying only the ticket's commits (commits=[...] optional). It builds nothing: "
            "attest the build on bot/<KEY> first.\n"
            "  pr ref=<head> base=<env> — open a PR yourself only when land cannot (e.g. into "
            "production: head must be bot/<KEY> and every commit already on staging). "
            "Merging is always a person's.\n"
            "  close number=<PR> reason=<why> — close a PR the fleet opened; never a person's.\n"
            "  batch ref=<testing|staging> numbers=[PR, ...] — ONLY when a person asks: merge "
            "those open fleet PRs (heads, --no-ff, in order) into one batch/<env>-<stamp> branch, "
            "build it, and open ONE PR into the environment: one merge, one deploy. A PR that "
            "conflicts is left out and named, never resolved. The person merges the batch with a "
            "MERGE COMMIT; GitHub then marks every carried PR merged and each ticket's landing is "
            "recorded as usual. Never cherry-pick instead: the originals would stay open.\n"
            "Always refused: pushing environment branches, deleting refs, force-pushing a ticket "
            "branch. A refusal names the rule and what would satisfy it: it is an answer, not "
            "something to route around."
        )

    @property
    def short_description(self) -> str:
        return ("Fetch, push, update from production, land on an environment (opens the PR), "
                "close, batch several PRs into one")

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "repo": {"type": "string",
                         "description": "owner/repo, e.g. cenora-llc/cenora-core-data-services"},
                "op": {"type": "string", "enum": ["fetch", "push", "pr", "land", "close",
                                                  "update_base", "batch"]},
                "ref": {"type": "string",
                        "description": "Branch to push, e.g. bot/CLC-4156. For fetch, the "
                                       "branch to fetch (optional; defaults to all). For "
                                       "pr, the HEAD branch the request comes from."},
                "base": {"type": "string",
                         "description": "pr only: the branch to merge INTO, e.g. testing. "
                                        "Opening the request is allowed; merging it stays a "
                                        "human decision."},
                "title": {"type": "string", "description": "pr only: the request's title."},
                "body": {"type": "string", "description": "pr only: the request's body."},
                "draft": {"type": "boolean",
                          "description": "pr only: open it as a draft. Default false."},
                "ticket": {"type": "string",
                           "description": "land / update_base: the ticket, e.g. CLC-4615."},
                "number": {"type": "integer",
                           "description": "close only: the pull request number."},
                "numbers": {"type": "array", "items": {"type": "integer"},
                            "description": "batch only: the open fleet PRs into ref, merged in "
                                           "this order (2 to 30)."},
                "reason": {"type": "string",
                           "description": "close only: why, posted on the PR (what replaces "
                                          "it, e.g. 'replaced by #268')."},
                "commits": {"type": "array", "items": {"type": "string"},
                            "description": "land only, optional: the ticket's commit shas, "
                                           "used only when the landing falls back to "
                                           "carrying commits (drift)."},
                "verified": {"type": "string",
                             "description": "land only: the environment where this work is "
                                            "already verified (default testing when landing "
                                            "on staging). A conflict is resolved from it only "
                                            "when that is provably exact."},
            },
            "required": ["repo", "op"],
        }

    def credential_keys(self) -> list[str]:
        return ["GITHUB_TOKEN"]

    async def execute(self, repo: str, op: str, ref: str = "", base: str = "",
                      title: str = "", body: str = "", draft: bool = False,
                      ticket: str = "", commits: list = None, verified: str = "",
                      number: int = 0, reason: str = "", numbers: list = None,
                      **kwargs) -> ToolResult:
        # `pr` WAS IMPLEMENTED HERE AND NOT EXPOSED, which cost CLC-4555 an afternoon. The
        # expert was told to open a pull request, had no way to, said so correctly, and
        # blocked. remote_op has handled pr since 2026-11-07 — the header above explains why
        # PR creation moved into the same process as the ref check — but this schema still
        # offered only fetch and push, so the capability existed and was unreachable. The
        # legacy `repo_pr` tool has its own copy with no ref rules and no PR reporting, and
        # is deliberately NOT the answer: one implementation, one place the rules live.
        ok, payload = await remote_op(repo, op, ref, self._profile_slug,
                                      token=self.get_credential("GITHUB_TOKEN"),
                                      ticket_hint=ticket, base=base, title=title, body=body,
                                      draft=bool(draft), commits=commits, verified=verified,
                                      number=number, reason=reason, numbers=numbers)
        return ToolResult.ok(payload) if ok else ToolResult.fail(payload)
