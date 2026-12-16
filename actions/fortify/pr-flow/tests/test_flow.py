"""Unit tests for flow.py; run with 'python3 -m unittest discover -s actions/fortify/pr-flow/tests'."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import flow  # noqa: E402

SHA = "1234567890abcdef"
BLOCK = "```changelog\nfix: A\n```"


def run(file, event="push", branch="main", name=None, conclusion="success", created="2025-01-01T00:00:00Z"):
    return {"name": name or file, "path": ".github/workflows/" + file, "event": event, "head_branch": branch,
            "status": "completed", "conclusion": conclusion, "created_at": created}


def pr(base, head="feature", number=42, title="Add things", body=BLOCK):
    return {"number": number, "title": title, "body": body, "state": "open",
            "base": {"ref": base, "sha": "base-sha", "repo": {"id": 1}},
            "head": {"ref": head, "sha": SHA, "repo": {"id": 1}}}


def single(branches=("main", "feature")):
    return flow.Config([], [], "main", branches)


def dual(branches=("dev/v3.x", "rel/v3.x", "dev/v2.x", "rel/v2.x", "feature")):
    return flow.Config(["dev/**"], ["rel/**"], "dev/v3.x", branches)


class ConfigTest(unittest.TestCase):
    def test_single_branch_defaults_to_default_branch(self):
        cfg = single()
        self.assertTrue(cfg.single)
        self.assertTrue(cfg.is_dev("main"))
        self.assertFalse(cfg.is_dev("feature"))
        self.assertEqual("main", cfg.release_branch("main"))

    def test_paired_wildcard_patterns(self):
        cfg = dual()
        self.assertTrue(cfg.is_dev("dev/v3.x"))
        self.assertTrue(cfg.is_rel("rel/v3.x"))
        self.assertEqual("rel/v2.x", cfg.release_branch("dev/v2.x"))

    def test_paired_literal_patterns(self):
        cfg = flow.Config(["develop"], ["main"], "develop", ["develop", "main"])
        self.assertEqual("main", cfg.release_branch("develop"))

    def test_release_pr_target(self):
        self.assertEqual("main", flow.release_pr_target("release-please--branches--main"))
        self.assertEqual("rel/v3.x", flow.release_pr_target("release-please--branches--rel/v3.x--components--x"))
        self.assertIsNone(flow.release_pr_target("feature"))

    def test_is_release_pr(self):
        self.assertTrue(single().is_release_pr(pr("main", "release-please--branches--main")))
        self.assertFalse(dual().is_release_pr(pr("dev/v3.x", "release-please--branches--dev/v3.x")))
        self.assertTrue(dual().is_release_pr(pr("rel/v3.x", "release-please--branches--rel/v3.x")))


class ConfigCheckTest(unittest.TestCase):
    def test_valid_single_branch(self):
        self.assertEqual(([], []), single().check([{"target": "main", "open": True}]))

    def test_valid_dual(self):
        self.assertEqual(([], []), dual().check([{"target": "rel/v3.x", "open": False}]))

    def test_dev_pattern_without_branch(self):
        errors, _ = flow.Config(["develop"], [], "main", ["main"]).check()
        self.assertEqual(["dev-branches pattern 'develop' doesn't match any branch"], errors)

    def test_layout_hint_in_single_branch_mode(self):
        errors, warnings = single(["main", "dev/v2.x", "rel/v2.x"]).check()
        self.assertEqual([], errors)
        self.assertIn("branches dev/v2.x, rel/v2.x suggest separate development and release branches", warnings[0])

    def test_open_release_pr_for_other_branch_is_error(self):
        errors, warnings = single(["main", "rel/v1.x"]).check(
            [{"target": "rel/v1.x", "open": True}, {"target": "rel/v1.x", "open": False}])
        self.assertEqual(["open release-please PRs target rel/v1.x, which doesn't match "
                          "dev-branches (single-branch mode)"], errors)
        self.assertIn("recent release-please PRs target rel/v1.x, which doesn't match dev-branches "
                      "(single-branch mode)", warnings)

    def test_release_pr_into_dev_branch_in_dual_mode(self):
        errors, _ = dual().check([{"target": "dev/v3.x", "open": True}])
        self.assertEqual(["open release-please PRs target dev/v3.x, which doesn't match release-branches"], errors)

    def test_release_pattern_without_branch(self):
        cfg = flow.Config(["dev/*"], ["rel/*"], "main", ["main", "dev/v3.x"])
        errors, warnings = cfg.check()
        self.assertEqual(["release-branches pattern 'rel/*' doesn't match any branch"], errors)
        self.assertEqual(["default branch main is neither a dev nor a release branch; check dev-branches"],
                         warnings)

    def test_overlapping_patterns_are_rejected(self):
        cfg = flow.Config(["dev/*"], ["dev/*"], "dev/x", ["dev/x"])
        self.assertIn("branch dev/x matches both development and release patterns", cfg.check()[0])

    def test_unpaired_patterns(self):
        errors, _ = flow.Config(["dev/*", "main"], ["rel/*"], "main", ["main", "dev/x"]).check()
        self.assertIn("release-branches must have the same number of patterns as dev-branches", errors)
        errors, _ = flow.Config(["dev/*"], ["rel"], "dev/x", ["dev/x", "rel"]).check()
        self.assertIn("paired dev/release patterns 'dev/*'/'rel' must both contain either no or one wildcard",
                      errors)


class MergePlanTest(unittest.TestCase):
    def test_dev_branch_requires_block(self):
        with self.assertRaisesRegex(flow.Refused, "exactly one ```changelog block"):
            flow.merge_plan(pr("main", body="no block"), single())

    def test_dev_branch_squash(self):
        plan = flow.merge_plan(pr("main"), single())
        self.assertEqual(("squash", "chore: Add things (#42)\n\nfix: A"),
                         (plan.method, plan.message))

    def test_only_configured_development_targets_require_a_block(self):
        branches = ["main", "dev/v3.x", "rel/v3.x", "dev/experiment", "fix/retry"]
        cfg = flow.Config(["dev/v3.x"], ["rel/v3.x"], "main", branches)
        with self.assertRaisesRegex(flow.Refused, "exactly one"):
            flow.merge_plan(pr("dev/v3.x", head="fix/retry", body="Just prose"), cfg)
        with mock.patch.object(flow, "back_merge_source", return_value=None):
            for base in ("main", "dev/experiment", "fix/retry"):
                with self.subTest(base=base):
                    plan = flow.merge_plan(pr(base, body="Just prose"), cfg)
                    self.assertEqual(("squash", "chore: Add things (#42)\n\nJust prose"),
                                     (plan.method, plan.message))

    def test_release_pr_single_branch(self):
        with self.assertRaisesRegex(flow.Refused, "repository's release process"):
            flow.merge_plan(pr("main", "release-please--branches--main", body="notes"), single())

    def test_release_pr_dual(self):
        with self.assertRaisesRegex(flow.Refused, "repository's release process"):
            flow.merge_plan(pr("rel/v3.x", "release-please--branches--rel/v3.x", body="notes"), dual())

    def test_release_named_fork_pr_is_not_a_release_pr(self):
        fork_pr = pr("main", "release-please--branches--main", body="no block")
        fork_pr["head"]["repo"]["id"] = 2
        with self.assertRaisesRegex(flow.Refused, "exactly one"):
            flow.merge_plan(fork_pr, single())

    def test_other_pr_into_release_branch(self):
        with self.assertRaisesRegex(flow.Refused, "Only release-please PRs"):
            flow.merge_plan(pr("rel/v3.x"), dual())

    def test_feature_branch_back_merge_uses_merge_commit(self):
        compare = [{"merge_base_commit": {"sha": "ancestor"}}, {"status": "diverged"}]
        with mock.patch.object(flow, "gh_json", side_effect=compare):
            plan = flow.merge_plan(pr("feature", "sync", body="Sync"), dual(("dev/v3.x", "rel/v3.x", "feature")))
        self.assertEqual(("merge", "chore: Add things (#42)\n\nSync"), (plan.method, plan.message))

    def test_feature_branch_squashes_when_common_ancestor_is_already_in_base(self):
        compare = [{"merge_base_commit": {"sha": "ancestor"}}, {"status": "ahead"}]
        with mock.patch.object(flow, "gh_json", side_effect=compare):
            plan = flow.merge_plan(pr("feature", body="Feature notes"), single())
        self.assertEqual(("squash", "chore: Add things (#42)\n\nFeature notes"), (plan.method, plan.message))


class ChangelogSuggestionTest(unittest.TestCase):
    def test_check_pr_suggests_entries_when_development_block_is_missing(self):
        pull = pr("main", body="Feature description")
        log = "abc123\x00chore: PR title (#1)\n\nfix: Preserve output\n\x1e"
        args = mock.Mock(pr=None, tag_pattern="v*")
        with mock.patch.object(flow, "event", return_value={"pull_request": {"number": 42}}), \
                mock.patch.object(flow, "get_pr", return_value=pull), \
                mock.patch.object(flow, "load_config", return_value=single()), \
                mock.patch.object(flow, "git", side_effect=[None, log]) as git, \
                mock.patch.object(flow, "summary") as summary:
            with self.assertRaisesRegex(flow.Refused, "exactly one ```changelog block"):
                flow.cmd_check_pr(args)
        git.assert_any_call("fetch", "--quiet", "origin", "refs/pull/42/head:refs/pr-flow/pull-42/head")
        self.assertIn("fix: Preserve output", summary.call_args.args[0])

    def test_changelog_suggestion_deduplicates_entries_and_lists_unparsed_commits(self):
        log = ("abc123\x00chore: first (#1)\n\nfix: Preserve output\n\x1e"
               "def456\x00chore: second (#2)\n\nfix: Preserve output\n\x1e"
               "fed987\x00docs: old commit\n\x1e")
        with mock.patch.object(flow, "git", side_effect=[None, log]), \
                mock.patch.object(flow, "summary") as summary:
            flow.propose_pr_changelog(pr("main"))
        rendered = summary.call_args.args[0]
        self.assertEqual(1, rendered.count("fix: Preserve output"))
        self.assertIn("fed987 docs: old commit", rendered)


class CommitErrorsTest(unittest.TestCase):
    def test_squashed_release_pr_detected_by_head_branch(self):
        log = {("rev-list", "--first-parent", "--reverse", "a..b"): "c1",
               ("log", "-1", "--format=%B", "c1"): "chore: release main (#7)"}
        prs = [dict(pr("main", "release-please--branches--main", number=7), merge_commit_sha="c1")]
        with mock.patch.object(flow, "git", side_effect=lambda *a: log[a]), \
                mock.patch.object(flow, "gh_list", return_value=prs), mock.patch("builtins.print"):
            self.assertEqual([], flow.commit_errors("a..b"))


class CheckCommitsCommandTest(unittest.TestCase):
    def test_push_checks_only_the_pushed_range(self):
        args = mock.Mock(range=None)
        with mock.patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main", "GITHUB_SHA": "after"}), \
                mock.patch.object(flow, "load_config", return_value=single()), \
                mock.patch.object(flow, "event", return_value={"before": "before", "after": "after"}), \
                mock.patch.object(flow, "commit_errors", return_value=["bad message"]) as check:
            with self.assertRaisesRegex(flow.Refused, "bad message"):
                flow.cmd_check_commits(args)
        check.assert_called_once_with("before..after")


class VerifyChecksTest(unittest.TestCase):
    def verify(self, runs, **kwargs):
        with mock.patch.object(flow, "gh_list", return_value=runs), mock.patch("builtins.print"):
            return flow.verify_checks(SHA, **kwargs)

    def test_matches_workflow_file_rather_than_run_name(self):
        runs = [run("ci.yml", name="Build and release (push)")]
        self.assertEqual(self.verify(runs, workflows=["ci.yml"]), [])

    def test_missing_workflow(self):
        errors = self.verify([run("other.yml")], workflows=["ci.yml"])
        self.assertEqual(errors, ["Not completed on %s: ci.yml (missing)" % SHA[:10]])

    def test_failure_in_other_workflow_not_masked(self):
        runs = [run("tests.yml", event="pull_request", conclusion="failure"),
                run("pr-check.yml", event="pull_request", created="2025-01-02T00:00:00Z")]
        errors = self.verify(runs, events=("pull_request",), all_workflows=True)
        self.assertEqual(errors, ["Failed on %s: tests.yml" % SHA[:10]])

    def test_ignore_matches_workflow_file(self):
        runs = [run("fod.yml", event="pull_request", conclusion="failure")]
        self.assertEqual(self.verify(runs, events=("pull_request",), all_workflows=True, ignore=r"^fod\.yml$"), [])


class ReviewStatusTest(unittest.TestCase):
    def review(self, user, state, commit_id=SHA):
        return {"user": {"login": user}, "state": state, "commit_id": commit_id}

    def test_requires_write_access_for_current_head_approval(self):
        reviews = [self.review("reader", "APPROVED"), self.review("maintainer", "APPROVED")]
        with mock.patch.object(flow, "gh_list", return_value=reviews), \
                mock.patch.object(flow, "permission", side_effect={"reader": "read", "maintainer": "write"}.get):
            self.assertEqual(flow.review_status({"number": 42}, SHA), ("maintainer", []))

    def test_approval_for_an_older_head_does_not_count(self):
        reviews = [self.review("maintainer", "APPROVED", commit_id="old-head")]
        with mock.patch.object(flow, "gh_list", side_effect=[reviews, []]), \
                mock.patch.object(flow, "permission") as permission:
            self.assertEqual(flow.review_status({"number": 42}, SHA), (None, []))
        permission.assert_not_called()

    def test_review_marker_comment(self):
        marker = {"user": {"login": "maintainer"}, "body": "OK <!-- pr-reviewed: %s -->" % ("a" * 40)}
        with mock.patch.object(flow, "gh_list", side_effect=[[], [marker]]), \
                mock.patch.object(flow, "permission", return_value="write"):
            self.assertEqual(flow.review_status({"number": 42}, "a" * 40), ("maintainer", []))

    def test_latest_write_access_review_must_not_request_changes(self):
        reviews = [self.review("maintainer", "APPROVED"),
                   self.review("maintainer", "CHANGES_REQUESTED", commit_id="old-head")]
        with mock.patch.object(flow, "gh_list", return_value=reviews), \
                mock.patch.object(flow, "permission", return_value="write"):
            self.assertEqual(flow.review_status({"number": 42}, SHA),
                             (None, ["PR #42 has active changes requested by @maintainer"]))


class MergePrTest(unittest.TestCase):
    def setUp(self):
        context = mock.patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "issue_comment",
            "GITHUB_REF": "refs/heads/main", "GITHUB_OUTPUT": "",
        })
        context.start()
        self.addCleanup(context.stop)

    def args(self, **kwargs):
        defaults = dict(pr="42", force=False, command="/merge", actor="maintainer", require=["pr-check.yml"],
                        ignore=None, timeout=0, tag_pattern="v*")
        defaults.update(kwargs)
        return mock.Mock(**defaults)

    def merge_pr(self, the_pr, cfg, review=("maintainer", []), latest=None, **kwargs):
        with mock.patch.dict(os.environ, {"GITHUB_REF": "refs/heads/" + cfg.default_branch}), \
                mock.patch.object(flow, "event", return_value={}), \
                mock.patch.object(flow, "require_permission"), \
                mock.patch.object(flow, "load_config", return_value=cfg), \
                mock.patch.object(flow, "get_pr", side_effect=[the_pr, latest or the_pr]), \
                mock.patch.object(flow, "wait_mergeable"), \
                mock.patch.object(flow, "review_status", return_value=review), \
                mock.patch.object(flow, "verify_checks", return_value=[]) as verify, \
                mock.patch.object(flow, "merge", return_value="merged") as merge, \
                mock.patch.object(flow, "comment") as comment, \
                mock.patch.object(flow, "summary"), mock.patch.object(flow, "annotate"), \
                mock.patch.object(flow, "run_url", return_value="run"):
            try:
                flow.cmd_merge_pr(self.args(**kwargs))
            finally:
                self.calls = dict(verify=verify, merge=merge, comment=comment)

    def test_squash_merge_into_dev_branch(self):
        self.merge_pr(pr("dev/v3.x"), dual())
        self.calls["merge"].assert_called_once_with(
            "42", SHA, "merge_method=squash", "commit_title=chore: Add things (#42)", "commit_message=fix: A")
        self.assertEqual(["pr-check.yml"], self.calls["verify"].call_args.kwargs["workflows"])

    def test_release_pr_is_not_merged(self):
        with self.assertRaisesRegex(flow.Refused, "repository's release process"):
            self.merge_pr(pr("main", "release-please--branches--main"), single())
        self.calls["merge"].assert_not_called()

    def test_edited_message_requires_new_merge_request(self):
        pending = pr("main")
        with self.assertRaisesRegex(flow.Refused, "changed while preparing to merge"):
            self.merge_pr(pending, single(), latest=dict(pending, body="Updated"))
        self.calls["merge"].assert_not_called()

    def test_unreviewed_pr_is_refused_with_comment(self):
        with self.assertRaisesRegex(flow.Refused, "has not been reviewed"):
            self.merge_pr(pr("main"), single(), review=(None, []))
        self.calls["merge"].assert_not_called()
        self.assertIn("Merge refused", self.calls["comment"].call_args.args[1])

    def test_force_merge_reports_overridden_requirements(self):
        reason = "PR #42 has active changes requested by @maintainer"
        with mock.patch.object(flow, "permission", return_value="admin"):
            self.merge_pr(pr("main"), single(), review=(None, [reason]), command="/merge force", actor="admin")
        self.calls["merge"].assert_called_once()
        self.assertIn("Forced by @admin, ignoring:\n- " + reason, self.calls["comment"].call_args.args[1])

    def test_ignores_other_comments(self):
        ev = {"comment": {"body": "LGTM"}, "issue": {"number": 42, "pull_request": {}}}
        with mock.patch.object(flow, "event", return_value=ev), \
                mock.patch.object(flow, "require_permission") as perm, mock.patch("builtins.print"):
            flow.cmd_merge_pr(self.args(command=None))
        perm.assert_not_called()

    def test_merge_refuses_pull_request_event(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}), \
                mock.patch.object(flow, "require_permission") as perm:
            with self.assertRaisesRegex(flow.Refused, "trusted issue_comment or workflow_dispatch"):
                flow.cmd_merge_pr(self.args())
        perm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
