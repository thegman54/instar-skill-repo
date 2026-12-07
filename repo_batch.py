"""
repo_batch — merge several of the fleet's open PRs into one PR for an environment, so a person
merges once and the environment deploys once.

WHY. EFDL's deploy workflow has no concurrency group: merging N testing PRs by button runs N
deploys in parallel, and the last one to FINISH wins, which can be an older commit (2026-11-18,
done by hand as EFDL #157 for 8 PRs). Alex, 2026-11-29: build it into the harness, so the
coordinator can offer it when asked, and test it on the open testing PRs.

WHAT IT DOES, in a scratch worktree so no checkout is touched (the same shape as land_merge):
  1. fetch every branch; read each PR from GitHub: it must be OPEN, into <env>, from a fleet
     branch (bot/...) in this repository, and its head on GitHub must equal origin/<head>;
  2. cut a detached HEAD at origin/<env> and `git merge --no-ff` each PR HEAD in the order given,
     with GitHub's own merge message. A PR that conflicts is NOT resolved: its merge is aborted,
     it is left out and named, and the batch goes on without it. It lands on its own, as before;
  3. build the merged tree with the repo's verify commands in the expert runner. A failed build
     pushes nothing;
  4. push batch/<env>-<stamp> and open ONE PR into <env> whose body lists every PR it carries.

WHY MERGES OF THE PR HEADS, NEVER CHERRY-PICKS. A merge keeps each PR's head commit, so once the
batch PR is merged with a MERGE COMMIT, GitHub marks every included PR merged by itself, and the
fleet's landing poll records each ticket as if it had been merged alone. A cherry-pick makes new
commits: the originals stay open and no ticket ever advances. For the same reason the batch PR
must not be squashed or rebased, and its body says so.

It merges nothing into an environment. Merging the batch PR stays a person's act.
"""

import json
import os
import shutil
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

from .base import git_env, git_identity, git_run
from .repo_land import ENVS, _blob, _git, _verify_in_runner
from .repo_git import _defuse_keys

BATCH_PREFIX = "batch/"
MIN_PRS = 2
MAX_PRS = 30


def _gh(token: str):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "instar-repo-git",
               "Content-Type": "application/json"}

    def call(url, data=None, method="GET"):
        req = urllib.request.Request(
            url, data=(json.dumps(data).encode() if data is not None else None),
            headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode() or "null")
    return call


def _read_prs(gh, repo: str, env: str, numbers: list, scrub) -> tuple:
    """(prs, refused): each PR checked against the rules in the module note, in the order given."""
    api = f"https://api.github.com/repos/{repo}"
    prs, refused = [], []
    for n in numbers:
        try:
            pr = gh(f"{api}/pulls/{n}")
        except Exception as exc:                                        # noqa: BLE001
            refused.append({"number": n, "why": f"could not read it: {scrub(str(exc))[:160]}"})
            continue
        head = (pr.get("head") or {})
        head_ref, head_sha = head.get("ref", ""), head.get("sha", "")
        head_repo = ((head.get("repo") or {}).get("full_name") or "")
        why = ""
        if pr.get("state") != "open":
            why = f"it is {pr.get('state')}" + (" (already merged)" if pr.get("merged") else "")
        elif (pr.get("base") or {}).get("ref") != env:
            why = f"it targets {(pr.get('base') or {}).get('ref')!r}, not {env!r}"
        elif not head_ref.startswith("bot/"):
            why = f"it comes from {head_ref!r}, not a fleet branch (bot/...); a person's PR is theirs"
        elif head_repo != repo:
            why = f"its head lives in {head_repo!r}, not {repo}"
        if why:
            refused.append({"number": n, "why": why})
            continue
        prs.append({"number": n, "head": head_ref, "sha": head_sha,
                    "title": (pr.get("title") or "")[:120], "url": pr.get("html_url", "")})
    return prs, refused


async def batch(path: str, auth: str, scrub, token: str, repo: str, env: str, numbers: list,
                profile_slug: str) -> tuple:
    """(ok, payload). See the module note."""
    if env not in ENVS:
        return False, f"batch targets testing or staging, not {env!r}"
    try:
        numbers = [int(n) for n in (numbers or [])]
    except (TypeError, ValueError):
        return False, "numbers must be pull request numbers, e.g. [224, 225]"
    numbers = list(dict.fromkeys(n for n in numbers if n > 0))
    if not MIN_PRS <= len(numbers) <= MAX_PRS:
        return False, (f"batch needs {MIN_PRS} to {MAX_PRS} distinct PR numbers (got {len(numbers)}); "
                       "one PR is merged on its own")

    r = git_run(["git", "-C", path, "fetch", "--prune", auth, "+refs/heads/*:refs/remotes/origin/*"],
                timeout=300)
    if r.returncode != 0:
        return False, f"fetch failed: {scrub(r.stderr)[-400:]}"

    gh = _gh(token)
    prs, refused = _read_prs(gh, repo, env, numbers, scrub)
    for p in list(prs):
        local = _blob(path, f"refs/remotes/origin/{p['head']}")
        if local != p["sha"]:
            # The PR on GitHub is not what was fetched: merging the fetched tip would batch a
            # commit nobody reviewed, or miss one that was pushed after.
            prs.remove(p)
            refused.append({"number": p["number"],
                            "why": f"GitHub's head {p['sha'][:10]} is not origin/{p['head']} "
                                   f"({(local or 'missing')[:10]}); fetch raced a push, run again"})
    if len(prs) < MIN_PRS:
        return False, {"error": f"fewer than {MIN_PRS} PRs can be batched; nothing was done.",
                       "refused": refused}

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    branch = f"{BATCH_PREFIX}{env}-{stamp}"
    # In the WORKSPACE, not /tmp: the expert runner builds it and sees /projects/workspaces at
    # the same path (repo_land.land_merge, the same reason).
    wt = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(path))),
                      f".batch-{uuid.uuid4().hex[:12]}")
    ident = git_env(git_identity(profile_slug))
    owner = repo.split("/")[0]
    merged, conflicted = [], []
    try:
        r = git_run(["git", "-C", path, "worktree", "add", "--detach", wt, f"origin/{env}"])
        if r.returncode != 0:
            return False, f"could not cut from origin/{env}: {scrub(r.stderr)[-300:]}"
        base = _git(wt, "rev-parse", "HEAD").stdout.strip()
        for p in prs:
            msg = f"Merge pull request #{p['number']} from {owner}/{p['head']}\n\n{p['title']}"
            m = _git(wt, "merge", "--no-ff", "-m", msg, p["sha"], env=ident)
            if m.returncode != 0:
                paths = _git(wt, "diff", "--name-only", "--diff-filter=U").stdout.split()
                _git(wt, "merge", "--abort")
                conflicted.append({"number": p["number"], "head": p["head"], "files": paths[:20],
                                   "with": [x["number"] for x in merged]})
                continue
            merged.append(p)
        if len(merged) < MIN_PRS:
            return False, {"error": f"only {len(merged)} PR(s) merge cleanly together; nothing "
                                    "was pushed. Merge them on their own.",
                           "merged_cleanly": [p["number"] for p in merged],
                           "conflicts": conflicted, "refused": refused}
        tip = _git(wt, "rev-parse", "HEAD").stdout.strip()
        net = _git(wt, "diff", "--name-only", base, tip).stdout.split()
        os.chmod(wt, 0o777)
        for d, subdirs, _f in os.walk(wt):
            for n in subdirs:
                if n != ".git":
                    os.chmod(os.path.join(d, n), 0o777)
        verified_ok, verify_report = await _verify_in_runner(wt, path, repo, profile_slug)
        if not verified_ok:
            return False, {"error": ("the batched tree could not be built "
                                     f"({verify_report.get('error')})" if verify_report.get("error")
                                     else "the batched tree does not pass the repo's verify")
                                    + "; nothing was pushed.",
                           "merged_verify": verify_report,
                           "merged": [p["number"] for p in merged], "conflicts": conflicted}
        r = _git(wt, "branch", "-f", branch, tip)
        if r.returncode != 0:
            return False, f"could not name the batch branch: {scrub(r.stderr)[-300:]}"
    finally:
        git_run(["git", "-C", path, "worktree", "remove", "--force", wt])
        shutil.rmtree(wt, ignore_errors=True)

    # A new name every time (timestamped), so the lease is "must not exist yet".
    r = git_run(["git", "-C", path, "push", f"--force-with-lease=refs/heads/{branch}:", auth,
                 f"{branch}:refs/heads/{branch}"], timeout=300)
    if r.returncode != 0:
        return False, f"push of {branch} failed: {scrub((r.stderr or '') + (r.stdout or ''))[-400:]}"
    git_run(["git", "-C", path, "branch", "-D", branch])

    lines = [f"One PR for {len(merged)} fleet PRs into `{env}`: a single merge and a single deploy.",
             "", "**Merge this with a MERGE COMMIT (not squash, not rebase).** Then GitHub marks "
             "every PR below merged by itself and the fleet records each ticket's landing. A squash "
             "or rebase leaves them all open.", "", "**Carried (each PR's head merged with --no-ff, in "
             "this order):**"]
    lines += [f"- #{p['number']} `{p['head']}` @ {p['sha'][:10]}: {p['title']}" for p in merged]
    if conflicted:
        lines += ["", "**Left out, they conflict with the PRs above (merge them on their own after "
                  "this one):**"]
        lines += [f"- #{c['number']} `{c['head']}`: {', '.join(c['files'][:6])}" for c in conflicted]
    if refused:
        lines += ["", "**Not eligible:**"] + [f"- #{x['number']}: {x['why']}" for x in refused]
    lines += ["", "---", "**Batch record (fleet)**",
              f"- `{env}` @ {base[:12]}; batch head `{branch}` @ {tip[:12]}",
              f"- files this changes on `{env}` ({len(net)}): " + ", ".join(net[:40])
              + (" …" if len(net) > 40 else ""),
              "- merged tree verified: passed ("
              + "; ".join(f"{o['cmd']} exit {o['exit']}" for o in verify_report.get("ran") or []) + ")",
              f"- built by: {profile_slug or 'unknown'}"]
    title = f"Batch into {env}: " + ", ".join(f"#{p['number']}" for p in merged)
    try:
        created = gh(f"https://api.github.com/repos/{repo}/pulls",
                     # No ticket keys in a batch: a key in a merged PR moves that ticket in
                     # Jira (repo_git._defuse_keys).
                     {"title": _defuse_keys(title[:250]), "head": branch, "base": env,
                      "body": _defuse_keys("\n".join(lines)[:60000])}, "POST")
    except urllib.error.HTTPError as err:
        detail = ""
        try:
            detail = err.read().decode()[:400]
        except Exception:                                               # noqa: BLE001
            pass
        return False, {"error": f"{branch} was pushed but the PR could not be opened ({err.code}): "
                                f"{scrub(detail)}", "branch": branch}
    except Exception as exc:                                            # noqa: BLE001
        return False, {"error": f"{branch} was pushed but the PR could not be opened: "
                                f"{scrub(str(exc))[:300]}", "branch": branch}
    return True, {"op": "batch", "base": env, "branch": branch, "head_sha": tip[:12],
                  "env_sha": base[:12], "pr": {"number": created.get("number"),
                                               "url": created.get("html_url", "")},
                  "merged": [{"number": p["number"], "head": p["head"]} for p in merged],
                  "conflicts": conflicted, "refused": refused, "net_files": len(net),
                  "merged_verify": {"ok": True, "ran": [{"cmd": o["cmd"], "exit": o["exit"]}
                                                        for o in verify_report.get("ran", [])]},
                  "next": ("A person merges the batch PR with a MERGE COMMIT; GitHub then marks "
                           "every carried PR merged and each ticket's landing is recorded. Left-out "
                           "PRs are merged on their own afterwards.")}
