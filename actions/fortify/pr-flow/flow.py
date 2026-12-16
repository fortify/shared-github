#!/usr/bin/env python3
"""PR changelog validation and merge commands for the pr-flow action (see README.md).

Requires git, an authenticated gh CLI (GH_TOKEN) and GITHUB_REPOSITORY. Options default to
FLOW_* environment variables (set by action.yml) and to values from the triggering event
(GITHUB_EVENT_PATH). Expected failures are reported as '::error::' annotations with exit code 1.
Commands that need git history use a treeless bare clone, so PR code is never checked out.

Run 'flow.py <command> --help' for command options.
"""
import argparse
import collections
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

import changelog

RELEASE_PR_PREFIX = "release-please--branches--"
OK_CONCLUSIONS = {"success", "skipped", "neutral"}
WRITE_PERMISSIONS = {"admin", "maintain", "write"}
# Posted by a reviewer (or review tooling) to mark a PR head commit as reviewed
REVIEW_MARKER_RE = re.compile(r"<!--\s*pr-reviewed:\s*([0-9a-f]{40})\s*-->")
# Branches that suggest separate development and release branches
LAYOUT_HINTS = ("dev/*", "develop", "development", "rel/*", "release", "release/*", "releases/*")
DEFAULT_TAG_PATTERN = "v[0-9]*.[0-9]*.[0-9]*"

Plan = collections.namedtuple("Plan", "method description message")


class Refused(Exception):
    """Expected failure; each error is reported separately."""

    def __init__(self, *errors):
        super().__init__("; ".join(errors))
        self.errors = list(errors)


# ---- Helpers -----------------------------------------------------------------------

def run(cmd, check=True):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError("'%s' failed (exit %d): %s" % (" ".join(cmd[:3]), p.returncode, p.stderr.strip()))
    return p


_git_clone = None


def git_dir():
    """Treeless bare clone of the repository, created on first use; contains commits and tags but
    no file contents."""
    global _git_clone
    if _git_clone is None:
        clone = tempfile.TemporaryDirectory(prefix="pr-flow-", dir=os.environ.get("RUNNER_TEMP"))
        path = os.path.join(clone.name, "repo.git")
        run(["gh", "repo", "clone", repo(), path, "--", "--bare", "--filter=tree:0", "--quiet"])
        _git_clone = clone
    return os.path.join(_git_clone.name, "repo.git")


def git(*args):
    return run(["git", "--git-dir", git_dir(), *args]).stdout.strip()


def repo():
    return os.environ["GITHUB_REPOSITORY"]


def gh_api(path, *args):
    return run(["gh", "api", "repos/%s%s" % (repo(), "/" + path if path else ""), *args]).stdout


def gh_json(path, *args):
    return json.loads(gh_api(path, *args))


def gh_list(path, key=None):
    """All items of a paginated list endpoint; key selects the array in object responses."""
    out = gh_api(path, "--paginate", "--jq", ".%s[] | tojson" % (key or ""))
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def event():
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path or not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def comment(number, body):
    gh_api("issues/%s/comments" % number, "-f", "body=" + body)


def permission(user):
    return gh_json("collaborators/%s/permission" % user)["permission"]


def has_write_permission(user):
    try:
        return permission(user) in WRITE_PERMISSIONS
    except RuntimeError as e:
        if str(e).endswith("(HTTP 404)"):
            return False
        raise


def require_permission(user, allowed, what):
    perm = permission(user)
    if perm not in allowed:
        raise Refused("%s has '%s' permission; %s required" % (user, perm, what))


def run_url():
    return "%s/%s/actions/runs/%s" % (os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
                                     repo(), os.environ.get("GITHUB_RUN_ID", "?"))


def summary(markdown):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(markdown + "\n")
    else:
        print(markdown)


def output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write("%s=%s\n" % (name, value))


def annotate(level, msg):
    if os.environ.get("GITHUB_ACTIONS"):
        msg = msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print("::%s::%s" % (level, msg), file=sys.stderr)
    else:
        print("%s: %s" % (level.upper(), msg), file=sys.stderr)


def code_block(text):
    text = text or "<none>"
    fence = "`" * max(3, max((len(t) for t in re.findall(r"`+", text)), default=0) + 1)
    return "%s\n%s\n%s" % (fence, text, fence)


def bullets(items):
    return "\n".join("- " + i for i in items)


def split_list(value):
    return [v.strip() for v in re.split(r"[\n,]", value or "") if v.strip()]


def merged_prs(commit):
    """PRs that were merged as the given commit (squash merge or merge commit)."""
    return [pr for pr in gh_list("commits/%s/pulls" % commit) if pr.get("merge_commit_sha") == commit]


def get_pr(number):
    return gh_json("pulls/%s" % number)


def admin_override(errors, actor, reason, what):
    """Turn errors into warnings if an admin provided an override reason; raise otherwise."""
    if not errors:
        return []
    if not reason:
        raise Refused(*errors)
    require_permission(actor, {"admin"}, "admin permission to override " + what)
    for e in errors:
        annotate("warning", "Overridden by %s: %s" % (actor, e))
    summary("### :warning: %s overridden by @%s\nReason: %s\n\n%s" % (what, actor, reason, bullets(errors)))
    return errors


# ---- Branch configuration ----------------------------------------------------------

def release_pr_target(head_ref):
    """Target branch of a release-please PR with the given head branch, or None for other PRs.
    Release-please names these 'release-please--branches--<target>[--components--<name>]'."""
    if not head_ref or not head_ref.startswith(RELEASE_PR_PREFIX):
        return None
    return head_ref[len(RELEASE_PR_PREFIX):].split("--components--", 1)[0]


def release_pr(pr):
    head, base = pr["head"], pr["base"]
    return (head.get("repo") is not None and head["repo"]["id"] == base["repo"]["id"]
            and release_pr_target(head["ref"]) == base["ref"])


class Config:
    """Branch layout. Dev branches receive regular PRs, which require a ```changelog block, and their
    commits are checked by check-commits. Release-please PRs target release branches or, in
    single-branch mode (no release branches configured), the dev branch itself. PRs into other
    branches (like feature branches) may optionally contain a ```changelog block.

    Patterns use '*' as wildcard (matching '/'; '**' is treated as '*'). Dev and release patterns are
    paired by position: dev 'dev/*' and release 'rel/*' map dev/v3.x to rel/v3.x."""

    def __init__(self, dev, rel, default_branch, branches=()):
        self.dev = [re.sub(r"\*+", "*", p) for p in dev] or [default_branch]
        self.rel = [re.sub(r"\*+", "*", p) for p in rel]
        self.default_branch = default_branch
        self.branches = list(branches)

    @property
    def single(self):
        return not self.rel

    @staticmethod
    def matches(branch, patterns):
        return any(fnmatch.fnmatchcase(branch, p) for p in patterns)

    def is_dev(self, branch):
        return self.matches(branch, self.dev)

    def is_rel(self, branch):
        return not self.single and self.matches(branch, self.rel)

    def release_branch(self, dev):
        """Branch that release-please PRs for the given dev branch target."""
        if self.single:
            return dev
        for p, r in zip(self.dev, self.rel):
            m = re.fullmatch(re.escape(p).replace(r"\*", "(.*)"), dev)
            if m:
                return r.replace("*", m.group(1), 1) if m.groups() else r
        return None

    def is_release_pr(self, pr):
        base = pr["base"]["ref"]
        return release_pr(pr) and (self.is_dev(base) if self.single else self.is_rel(base))

    def describe(self):
        if self.single:
            return "dev branches %s; single-branch mode (release PRs target dev branches)" % ", ".join(self.dev)
        return "dev branches %s; release branches %s" % (", ".join(self.dev), ", ".join(self.rel))

    def check(self, release_prs=()):
        """Returns (errors, warnings) for mismatches between this configuration and the repository
        branches and release-please PRs (dicts with 'target' and 'open')."""
        errors, warnings = [], []
        branches = self.branches
        for p in self.dev:
            if not any(fnmatch.fnmatchcase(b, p) for b in branches):
                errors.append("dev-branches pattern '%s' doesn't match any branch" % p)
        if not self.single:
            for r in self.rel:
                if not self.matches_any_branch(r):
                    errors.append("release-branches pattern '%s' doesn't match any branch" % r)
            for b in branches:
                if self.is_dev(b) and self.is_rel(b):
                    errors.append("branch %s matches both development and release patterns" % b)
            if len(self.rel) != len(self.dev):
                errors.append("release-branches must have the same number of patterns as dev-branches")
            for p, r in zip(self.dev, self.rel):
                if p.count("*") > 1 or r.count("*") != p.count("*"):
                    errors.append("paired dev/release patterns '%s'/'%s' must both contain either no or "
                                  "one wildcard" % (p, r))
            if not errors:
                for b in branches:
                    if self.is_dev(b) and self.release_branch(b) not in branches:
                        warnings.append("release branch %s for dev branch %s doesn't exist yet"
                                        % (self.release_branch(b), b))
        if not self.is_dev(self.default_branch) and not self.is_rel(self.default_branch):
            warnings.append("default branch %s is neither a dev nor a release branch; check dev-branches"
                            % self.default_branch)
        if self.single:
            hints = sorted(b for b in branches if self.matches(b, LAYOUT_HINTS) and not self.is_dev(b))
            if hints:
                warnings.append("branches %s suggest separate development and release branches; if so, "
                                "configure dev-branches and release-branches" % ", ".join(hints))
        expected = "dev-branches (single-branch mode)" if self.single else "release-branches"
        checked = set()
        for p in release_prs:
            target = p["target"]
            if (target, p["open"]) in checked:
                continue
            checked.add((target, p["open"]))
            ok = self.is_dev(target) if self.single else self.is_rel(target)
            if not ok:
                msg = "%s release-please PRs target %s, which doesn't match %s" % (
                    "open" if p["open"] else "recent", target, expected)
                (errors if p["open"] else warnings).append(msg)
        return errors, warnings

    def matches_any_branch(self, pattern):
        return any(self.matches(b, [pattern]) for b in self.branches)


def load_config(a):
    info = gh_json("")
    branches = [b["name"] for b in gh_list("branches")]
    cfg = Config(split_list(a.dev_branches), split_list(a.release_branches), info["default_branch"], branches)
    release_prs = []
    for p in gh_list("pulls?state=open&per_page=100"):
        if release_pr(p):
            release_prs.append({"target": p["base"]["ref"], "open": True})
    errors, warnings = cfg.check(release_prs)
    print("Branch configuration: " + cfg.describe())
    for w in warnings:
        annotate("warning", "Branch configuration: " + w)
    if errors:
        raise Refused(*["Branch configuration: " + e for e in errors])
    return cfg


# ---- Checks ------------------------------------------------------------------------

def workflow_file(run):
    """Workflow file name (like 'ci.yml') of a run. Unlike run names, which may include run-name
    details like the triggering event, file names identify workflows reliably."""
    return os.path.basename(run["path"].split("@", 1)[0])


def workflow_states(sha, events=None, branch=None):
    """State ('success', 'pending' or 'failure') of the most recent run of each workflow file for
    sha, optionally only considering runs for the given events and branch."""
    latest = {}
    for r in gh_list("actions/runs?head_sha=%s&per_page=100" % sha, "workflow_runs"):
        if (events and r["event"] not in events) or (branch and r["head_branch"] != branch):
            continue
        name = workflow_file(r)
        if name not in latest or r["created_at"] > latest[name]["created_at"]:
            latest[name] = r
    states = {}
    for name, r in latest.items():
        if r["status"] != "completed" or r["conclusion"] == "action_required":
            states[name] = "pending"
        else:
            states[name] = "success" if r["conclusion"] in OK_CONCLUSIONS else "failure"
    return states


def verify_checks(sha, events=None, branch=None, workflows=(), all_workflows=False, ignore=None,
                  timeout=0, on_wait=None):
    """Require workflow runs (the given workflow files, or all for the given events and branch except
    those matching ignore) to have succeeded on sha, waiting up to timeout seconds for pending or
    missing ones. Returns a list of errors."""
    ignore_re = re.compile(ignore) if ignore else None
    deadline = time.monotonic() + timeout
    while True:
        wf = workflow_states(sha, events, branch)
        relevant = {n: s for n, s in wf.items() if all_workflows and not (ignore_re and ignore_re.search(n))}
        relevant.update({n: wf.get(n, "missing") for n in workflows})
        failed = sorted(n for n, s in relevant.items() if s == "failure")
        pending = sorted("%s (%s)" % (n, s) for n, s in relevant.items() if s in ("pending", "missing"))
        errors = ["Failed on %s: %s" % (sha[:10], ", ".join(failed))] if failed else []
        if not errors and not pending:
            print("Passed on %s: %s" % (sha[:10], ", ".join(sorted(relevant)) or "<no workflows>"))
            return []
        if errors or time.monotonic() >= deadline:
            if pending:
                errors.append("Not completed on %s%s: %s"
                              % (sha[:10], " after %ds" % timeout if timeout else "", ", ".join(pending)))
            return errors
        print("Waiting for: " + ", ".join(pending), flush=True)
        time.sleep(20)
        if on_wait:
            on_wait()


def review_status(pr, sha):
    """Return the reviewer of the PR head, if any, and any active change-request errors."""
    latest = {}
    # GitHub lists reviews in chronological order. Drafts and comments do not replace decisions.
    for r in gh_list("pulls/%s/reviews" % pr["number"]):
        if r["user"] and r["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[r["user"]["login"]] = r
    changes_requested = ["@" + user for user, r in latest.items()
                         if r["state"] == "CHANGES_REQUESTED" and has_write_permission(user)]
    if changes_requested:
        return None, ["PR #%s has active changes requested by %s" % (pr["number"], ", ".join(changes_requested))]
    for user, r in latest.items():
        if r["state"] == "APPROVED" and r["commit_id"] == sha and has_write_permission(user):
            return user, []
    for c in reversed(gh_list("issues/%s/comments" % pr["number"])):
        m = REVIEW_MARKER_RE.search(c["body"] or "")
        if m and m.group(1) == sha and has_write_permission(c["user"]["login"]):
            return c["user"]["login"], []
    return None, []


def commit_errors(rng):
    """Validate first-parent commits in rng: each must be a commit created by the merge command,
    or a release-please release commit."""
    errors = []
    for c in git("rev-list", "--first-parent", "--reverse", rng).split():
        msg = git("log", "-1", "--format=%B", c)
        subject = msg.split("\n", 1)[0]
        number = changelog.pr_number_from_subject(subject)
        prs = merged_prs(c) if number is not None else []
        if changelog.is_release_commit(msg) or any(release_pr(p) for p in prs):
            print("%s: release commit, skipped" % c[:10])
            continue
        parents = git("rev-list", "--parents", "-n1", c).split()[1:]
        errs = changelog.check_commit_message(msg, len(parents))
        if number is not None and number not in [pr["number"] for pr in prs]:
            errs.append("commit is not the merge commit of PR #%s" % number)
        print("%s: %s" % (c[:10], "FAILED" if errs else "OK"))
        errors += ["%s: %s" % (c[:10], e) for e in errs]
    return errors


def override_errors(rng):
    """Report PRs merged in rng that have a BEGIN_COMMIT_OVERRIDE block."""
    errors = []
    for c in git("rev-list", "--first-parent", rng).split():
        for pr in merged_prs(c):
            ov = changelog.extract_override(pr["body"])
            if ov:
                errors.append("PR #%s has a changelog override that replaces the message of commit %s"
                              % (pr["number"], c[:10]))
                summary("### PR #%s overrides commit %s\nCommit message:\n%s\nOverride used by release-please:\n%s"
                        % (pr["number"], c[:10], code_block(git("log", "-1", "--format=%B", c)), code_block(ov)))
    return errors


def scan_overrides(ref, tag_pattern):
    """Errors for PRs with a BEGIN_COMMIT_OVERRIDE block, merged since the latest release tag
    (or in the full history if there is none)."""
    ref = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    result = run(["git", "--git-dir", git_dir(), "describe", "--tags", "--match", tag_pattern, "--abbrev=0", ref],
                 check=False)
    if result.returncode and not any(s in result.stderr for s in
                                    ("No names found", "No tags can describe")):
        raise Refused("Could not find release tag for %s: %s" % (ref, result.stderr.strip()))
    tag = result.stdout.strip()
    rng = "%s..%s" % (tag, ref) if tag else ref
    print("Scanning %s for changelog overrides" % rng)
    return override_errors(rng), rng


# ---- Commands ----------------------------------------------------------------------

def back_merge_source(base, head, cfg):
    """The dev branch whose commits a PR with the given head would bring into its base branch,
    if any. Such PRs (like merging a dev branch into a feature branch) need a merge commit, as
    squashing would lose the ancestry and cause the same changes to conflict on every subsequent
    back-merge."""
    for name in cfg.branches:
        if not cfg.is_dev(name) or name == base:
            continue
        try:
            merge_base = gh_json("compare/%s...%s?per_page=1" % (quote(name, safe=""), head))["merge_base_commit"]["sha"]
            status = gh_json("compare/%s...%s?per_page=1" % (merge_base, quote(base, safe="")))["status"]
        except RuntimeError as e:
            if str(e).endswith("(HTTP 404)"):  # no common history
                continue
            raise
        if status not in ("ahead", "identical"):
            return name
    return None


def merge_plan(pr, cfg):
    """Returns the Plan for merging a PR:
    - PRs into dev branches: squash merge, using the required ```changelog block as commit body
    - other PRs (like into feature branches): commit body from the ```changelog block if it has
      entries, or the PR description; squash merge unless the PR brings dev branch commits into
      the base branch"""
    base = pr["base"]["ref"]
    if release_pr(pr):
        raise Refused("Release-please PRs are merged by the repository's release process")
    if cfg.is_rel(base):
        raise Refused("Only release-please PRs can be merged into release branch %s" % base)
    is_dev = cfg.is_dev(base)
    msg, errors = changelog.build_pr_message(pr["title"], pr["number"], pr["body"], require_block=is_dev)
    if errors:
        raise Refused(*errors)
    source = None if is_dev else back_merge_source(base, pr["head"]["sha"], cfg)
    if source:
        return Plan("merge", "merge commit, as this PR brings %s commits into %s" % (source, base), msg)
    return Plan("squash", "squash merge into %s" % base, msg)


def pr_number(a):
    ev = event()
    number = a.pr or (ev.get("pull_request") or ev.get("issue") or {}).get("number")
    if not re.fullmatch(r"[1-9][0-9]*", str(number)):
        raise Refused("Expected a positive PR number as input or in the triggering event")
    return str(number)


def changelog_proposal(log):
    entries, without = [], []
    for record in filter(None, (r.strip() for r in log.split("\x1e"))):
        short, message = record.split("\x00", 1)
        found = changelog.commit_entries(message)
        entries += [entry for entry in found if entry not in entries]
        if not found:
            without.append("%s %s" % (short, message.split("\n", 1)[0]))
    return entries, without


def show_changelog_proposal(title, log, empty_message):
    entries, without = changelog_proposal(log)
    proposed = "\n\n".join(entries) or empty_message
    text = ("### %s\n````markdown\n```changelog\n%s\n```\n````" % (title, proposed))
    if without:
        text += ("\n\nCommits without conventional changelog entries; check whether they need one:\n%s"
                 % code_block("\n".join(without)))
    summary(text)


def propose_pr_changelog(pr):
    """Summarize changelog entries from a PR's first-parent commits for a missing-block hint."""
    number = pr["number"]
    ref = "refs/pr-flow/pull-%s/head" % number
    git("fetch", "--quiet", "origin", "refs/pull/%s/head:%s" % (number, ref))
    log = git("log", "--reverse", "--first-parent", "--no-merges", "--format=%h%x00%B%x1e",
              "%s..%s" % (pr["base"]["sha"], ref))
    show_changelog_proposal(
        "Suggested changelog block for PR #%s" % number, log,
        "_No conventional changelog entries found in the PR commits._")


def cmd_pr_message(a):
    """Validate a PR and preview the commit message and merge method used by merge-pr."""
    cfg = load_config(a)
    plan = merge_plan(get_pr(pr_number(a)), cfg)
    summary("### Merge preview\nMerge method: %s\n\nCommit message:\n%s" % (plan.description, code_block(plan.message)))


def cmd_check_pr(a):
    """Check a PR, depending on the triggering pull_request event: validate open PRs (pr-message),
    scan for changelog overrides on release-please PRs (scan-overrides), and report override block
    changes on merged PRs (override-diff)."""
    ev = event()
    pr = ev.get("pull_request")
    if pr and pr.get("merged"):
        if ev.get("action") == "edited":
            cmd_override_diff(a)
        return
    pr = get_pr(pr_number(a))
    if pr["state"] != "open":
        print("PR #%s is %s; nothing to check" % (pr["number"], pr["state"]))
        return
    cfg = load_config(a)
    if cfg.is_release_pr(pr):
        errors, rng = scan_overrides(pr["base"]["sha"], a.tag_pattern)
        if errors:
            raise Refused(*errors)
        summary("Release PR: no changelog overrides found in %s" % rng)
        return
    if cfg.is_dev(pr["base"]["ref"]):
        _, block_errors = changelog.pr_entries(pr.get("body") or "", required=True)
        if block_errors and not changelog.BLOCK_RE.findall(changelog.normalize(pr.get("body") or "")):
            try:
                propose_pr_changelog(pr)
            except RuntimeError as e:
                annotate("warning", "Could not propose a changelog block for PR #%s: %s" % (pr["number"], e))
    plan = merge_plan(pr, cfg)
    summary("### Merge preview\nMerge method: %s\n\nCommit message:\n%s" % (plan.description, code_block(plan.message)))


def wait_mergeable(number):
    # GitHub computes mergeability asynchronously; null/unknown means not computed yet
    for _ in range(10):
        pr = get_pr(number)
        if pr["mergeable"] is not None and pr["mergeable_state"] != "unknown":
            break
        time.sleep(3)
    if pr["mergeable"] is True:
        return
    if pr["mergeable_state"] == "dirty":
        raise Refused("PR #%s has merge conflicts; update the PR branch first" % number)
    raise Refused("PR #%s is not mergeable (mergeable=%s, state=%s)" % (number, pr["mergeable"], pr["mergeable_state"]))


def parse_merge_command(text):
    """Returns the force flag for a '/merge [force]' comment."""
    words = (text or "/merge").strip().split("\n", 1)[0].split()
    if not words or words[0] != "/merge" or len(words) > 2 or (len(words) == 2 and words[1] != "force"):
        raise Refused("Usage: '/merge' or (admins only) '/merge force'")
    return len(words) == 2


def merge_on_wait(number, sha):
    def check():
        if get_pr(number)["head"]["sha"] != sha:
            raise Refused("PR #%s was updated while waiting for checks; re-run /merge" % number)
    return check


def merge(number, sha, *fields, attempts=3):
    """Merge a PR, returning the merge commit sha. Retries on errors, as the merge API
    occasionally fails with an empty response; checks whether the PR got merged anyway."""
    args = [x for f in ("sha=" + sha,) + fields for x in ("-f", f)]
    for attempt in range(1, attempts + 1):
        try:
            return gh_json("pulls/%s/merge" % number, "-X", "PUT", *args)["sha"]
        except RuntimeError as e:
            time.sleep(10)
            pr = get_pr(number)
            if pr["merged"]:
                return pr["merge_commit_sha"]
            if pr["state"] != "open" or pr["head"]["sha"] != sha or attempt == attempts:
                raise
            annotate("warning", "Merge attempt %d failed, retrying: %s" % (attempt, e))


def cmd_merge_pr(a):
    """Merge a PR as described by merge_plan, after verifying permissions, review, mergeability,
    and pull_request workflow results. Admins can override review and workflow requirements."""
    ev = event()
    if os.environ.get("GITHUB_ACTIONS") and os.environ.get("GITHUB_EVENT_NAME") not in (
            "issue_comment", "workflow_dispatch"):
        raise Refused("merge-pr requires a trusted issue_comment or workflow_dispatch event")
    if a.command is None and "comment" in ev:
        a.command = ev["comment"]["body"]
        if not ev.get("issue", {}).get("pull_request") or not a.command.lstrip().startswith("/merge"):
            print("Not a /merge comment on a PR; nothing to do")
            return
    number = pr_number(a)
    try:
        force = a.force or parse_merge_command(a.command)
        require_permission(a.actor, {"admin"} if force else WRITE_PERMISSIONS,
                           "admin permission for '/merge force'" if force else "write access")
        cfg = load_config(a)
        if os.environ.get("GITHUB_ACTIONS") and os.environ.get("GITHUB_REF") != "refs/heads/" + cfg.default_branch:
            raise Refused("merge-pr must run from the repository default branch")
        pr = get_pr(number)
        sha = pr["head"]["sha"]
        if pr["state"] != "open" or pr.get("draft"):
            raise Refused("PR #%s is closed or a draft" % number)
        plan = merge_plan(pr, cfg)
        wait_mergeable(number)
        if not force:
            _, review_errors = review_status(pr, sha)
            if review_errors:
                raise Refused(*review_errors)
        errors = verify_checks(sha, events=("pull_request",), branch=pr["head"]["ref"], workflows=a.require,
                               all_workflows=True, ignore=a.ignore, timeout=0 if force else a.timeout,
                               on_wait=merge_on_wait(number, sha))
        by, review_errors = review_status(pr, sha)
        if not by and not review_errors:
            review_errors = ["PR #%s head %s has not been reviewed (approving review or review marker comment)"
                             % (number, sha[:10])]
        overridden = admin_override(review_errors + errors, a.actor, "/merge force" if force else None,
                                    "merge requirements")
        latest = get_pr(number)
        if (latest["state"] != "open" or latest.get("draft") or latest["head"]["sha"] != sha
                or latest["base"]["ref"] != pr["base"]["ref"]
                or any(latest[k] != pr[k] for k in ("title", "body"))):
            raise Refused("PR #%s changed while preparing to merge; re-run /merge" % number)
        title, _, body = plan.message.partition("\n\n")
        merged = merge(number, sha, "merge_method=" + plan.method, "commit_title=" + title, "commit_message=" + body)
    except Refused as e:
        report_refusal(number, bullets(e.errors))
        raise
    except RuntimeError as e:
        report_refusal(number, "A Git or GitHub operation failed.")
        raise Refused(str(e)) from e
    output("merge-sha", merged)
    report = "Merged as %s using %s (reviewed by %s):\n%s" % (merged, plan.description, "@" + by if by else "nobody",
                                                          code_block(plan.message))
    if overridden:
        report += "\n:warning: Forced by @%s, ignoring:\n%s" % (a.actor, bullets(overridden))
    summary(report)
    comment(number, report)


def report_refusal(number, reason):
    try:
        comment(number, "Merge refused:\n%s\n\nSee %s" % (reason, run_url()))
    except RuntimeError as e:
        annotate("warning", "Could not post merge refusal: %s" % e)


def cmd_check_commits(a):
    """Validate first-parent commits pushed to a dev branch (see commit_errors); pushes to other
    branches are ignored unless --range is given."""
    if a.range:
        rng = a.range
    else:
        ref = os.environ.get("GITHUB_REF", "")
        branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else None
        cfg = load_config(a)
        if not branch or not cfg.is_dev(branch):
            print("%s is not a dev branch; nothing to check" % (branch or ref))
            return
        ev = event()
        before, after = ev.get("before", ""), ev.get("after") or os.environ.get("GITHUB_SHA", "HEAD")
        rng = "%s..%s" % (before, after) if before.strip("0") else "%s~1..%s" % (after, after)
    errors = commit_errors(rng)
    if errors:
        raise Refused(*errors)


def cmd_override_diff(a):
    """Report changes to the BEGIN_COMMIT_OVERRIDE block of a merged PR, based on the triggering
    pull_request 'edited' event."""
    ev = event()
    old = changelog.extract_override((ev.get("changes", {}).get("body") or {}).get("from"))
    new = changelog.extract_override((ev.get("pull_request") or {}).get("body"))
    if "body" not in ev.get("changes", {}) or old == new:
        print("Override block unchanged")
        return
    number = pr_number(a)
    report = ("> [!WARNING]\n> @%s changed the `BEGIN_COMMIT_OVERRIDE` block of this merged PR. Release-please "
              "will use it instead of the commit message in the next release's changelog.\n\n"
              "Previous override:\n%s\nNew override:\n%s" % (a.actor, code_block(old), code_block(new)))
    summary(report)
    try:
        comment(number, report)
    except RuntimeError as e:  # Read-only token for fork PRs; the failed check and summary remain
        annotate("warning", "Could not comment on PR #%s: %s" % (number, e))
    raise Refused("Changelog override changed on merged PR #%s" % number)


def cmd_scan_overrides(a):
    """Fail if any PR merged since the latest release tag has a BEGIN_COMMIT_OVERRIDE block."""
    errors, rng = scan_overrides(a.ref, a.tag_pattern)
    if errors:
        raise Refused(*errors)
    summary("No changelog overrides found in %s" % rng)


def cmd_check_config(a):
    """Check the branch configuration against the repository branches and release-please PRs."""
    summary("Branch configuration OK: " + load_config(a).describe())


def cmd_feature_changelog(a):
    """Propose a ```changelog block for merging a feature branch into a dev branch, based on the
    changelog entries in the commits merged into the feature branch since it was created
    (back-merged dev branch commits are skipped). Review and consolidate before use."""
    if not a.head:
        raise Refused("feature-changelog requires a feature branch (head)")
    if a.base:
        base = a.base
    else:
        cfg = load_config(a)
        base = next(b for b in [cfg.default_branch] + cfg.branches if cfg.is_dev(b))
    for branch in (base, a.head):
        git("show-ref", "--verify", "refs/heads/" + branch)
    log = git("log", "--reverse", "--first-parent", "--no-merges", "--format=%h%x00%B%x1e",
              "refs/heads/%s..refs/heads/%s" % (base, a.head))
    show_changelog_proposal("Proposed changelog block for %s → %s" % (a.head, base), log,
                            "_No conventional changelog entries found._")


def main(argv):
    env = os.environ.get
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dev-branches", default=env("FLOW_DEV_BRANCHES", ""),
                        help="dev branch patterns (default: repository default branch)")
    common.add_argument("--release-branches", default=env("FLOW_RELEASE_BRANCHES", ""),
                        help="release branch patterns, paired with dev branch patterns (default: none, "
                             "single-branch mode)")
    common.add_argument("--tag-pattern", default=env("FLOW_TAG_PATTERN") or DEFAULT_TAG_PATTERN,
                        help="glob matching release tags")
    common.add_argument("--actor", default=env("GITHUB_ACTOR"))
    common.add_argument("--pr", default=env("FLOW_PR") or None, help="PR number (default: from event)")

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command_name", required=True)

    def add(name, func):
        sp = sub.add_parser(name, help=func.__doc__, description=func.__doc__, parents=[common])
        sp.set_defaults(func=func)
        return sp

    add("check-config", cmd_check_config)
    add("pr-message", cmd_pr_message)
    add("check-pr", cmd_check_pr)
    sp = add("merge-pr", cmd_merge_pr)
    sp.add_argument("--command", default=None, help="PR comment that triggered the merge (default: from event)")
    sp.add_argument("--force", action="store_true", default=env("FLOW_FORCE", "false") == "true",
                    help="admins only; skip review and workflow requirements")
    sp.add_argument("--require", action="append", default=split_list(env("FLOW_REQUIRE_WORKFLOWS")),
                    help="workflow file (like ci.yml) that must have run (repeatable)")
    sp.add_argument("--ignore", default=env("FLOW_IGNORE_WORKFLOWS") or None,
                    help="regex of workflow file names that may fail or be pending")
    sp.add_argument("--timeout", type=int, default=int(env("FLOW_TIMEOUT") or 1800),
                    help="seconds to wait for pending workflows")
    add("check-commits", cmd_check_commits).add_argument("--range", default=env("FLOW_RANGE") or None)
    add("scan-overrides", cmd_scan_overrides).add_argument("--ref", default=env("FLOW_REF") or "HEAD")
    sp = add("feature-changelog", cmd_feature_changelog)
    sp.add_argument("--head", default=env("FLOW_HEAD"), help="feature branch")
    sp.add_argument("--base", default=env("FLOW_BASE"),
                    help="dev branch (default: default branch if it is a dev branch, otherwise the first dev branch)")

    a = p.parse_args(argv)
    try:
        a.func(a)
    except Refused as e:
        for err in e.errors:
            annotate("error", err)
        return 1
    except RuntimeError as e:
        annotate("error", str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
