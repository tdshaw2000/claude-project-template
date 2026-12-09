"""Tests for review_gate.py. Run with:

    python3 -B -m unittest discover -s .claude/hooks -p 'test_*.py'

Each test builds a throwaway git repo with a bare "origin", a feature branch with a pushed
commit, and pipes a hook event to `python3 review_gate.py <mode>`.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "review_gate.py"
ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}
BRANCH = "feature/x"


class Repo:
    """A work repo on BRANCH, cloned from a bare origin whose default branch is main."""

    def __init__(self, files=("src/x.py",)):
        self.root = Path(tempfile.mkdtemp(prefix="gate-test-"))
        self.origin = self.root / "origin.git"
        self.path = self.root / "work"
        self.git("init", "--bare", "-b", "main", str(self.origin), cwd=self.root)
        self.git("init", "-b", "main", str(self.path), cwd=self.root)
        self.git("remote", "add", "origin", str(self.origin))
        self.write("README.md", "hello\n")
        self.commit("initial")
        self.git("push", "-u", "origin", "main")
        self.git("checkout", "-b", BRANCH)
        for name in files:
            self.write(name, "change\n")
        self.commit("feature")
        self.git("push", "-u", "origin", BRANCH)

    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", *args], cwd=cwd or self.path, env=ENV, capture_output=True, text=True
        )
        if result.returncode != 0:
            raise RuntimeError(f"git {args} failed: {result.stderr}")
        return result.stdout.strip()

    def write(self, name, text):
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    @property
    def head(self):
        return self.git("rev-parse", "HEAD")

    def review(self, blocking=0, commit=None):
        """Record a round for commit (HEAD by default) the way record() stores it."""
        folder = self.path / ".git" / "claude-review"
        folder.mkdir(exist_ok=True)
        path = folder / (BRANCH.replace("/", "__") + ".json")
        rounds = json.loads(path.read_text())["rounds"] if path.exists() else []
        rounds.append(
            {
                "commit": commit or self.head,
                "blocking": blocking,
                "suggestions": 0,
                "judgment_calls": 0,
            }
        )
        path.write_text(json.dumps({"rounds": rounds}))

    def run(self, mode, event):
        event = {"cwd": str(self.path), **event}
        return subprocess.run(
            [sys.executable, str(HOOK), mode],
            input=json.dumps(event),
            env=ENV,
            capture_output=True,
            text=True,
        )

    def bash(self, command):
        return self.run("gate", {"tool_name": "Bash", "tool_input": {"command": command}})

    def tool(self, name, args):
        return self.run("gate", {"tool_name": name, "tool_input": args})

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


class GateTest(unittest.TestCase):
    files = ("src/x.py",)

    def setUp(self):
        self.repo = Repo(self.files)
        self.addCleanup(self.repo.cleanup)

    def assertAllowed(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)

    def assertBlocked(self, result, text):
        self.assertEqual(result.returncode, 2, f"expected a block, stderr: {result.stderr!r}")
        self.assertIn(text, result.stderr)

    def rest_merge(self, *fields, path="repos/o/r/pulls/7/merge", method="-X PUT"):
        return f"gh api {method} {path} " + " ".join(fields)


class RestMergeAllowed(GateTest):
    def setUp(self):
        super().setUp()
        self.repo.review()

    def test_plain(self):
        cmd = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}")
        self.assertAllowed(self.repo.bash(cmd))

    def test_method_flag(self):
        cmd = self.rest_merge(
            "-f merge_method=merge", f"-f sha={self.repo.head}", method="--method PUT"
        )
        self.assertAllowed(self.repo.bash(cmd))

    def test_method_equals_and_attached(self):
        for method in ("--method=PUT", "-XPUT", "-X put"):
            cmd = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}", method=method)
            self.assertAllowed(self.repo.bash(cmd))

    def test_capital_f_and_long_fields(self):
        cmd = self.rest_merge("-F merge_method=merge", f"--field sha={self.repo.head}")
        self.assertAllowed(self.repo.bash(cmd))
        cmd = self.rest_merge("--raw-field=merge_method=merge", f"--field=sha={self.repo.head}")
        self.assertAllowed(self.repo.bash(cmd))

    def test_quoted_values(self):
        cmd = self.rest_merge("-f 'merge_method=merge'", f'-f sha="{self.repo.head}"')
        self.assertAllowed(self.repo.bash(cmd))
        cmd = self.rest_merge("-f merge_method='merge'", f"-f \"sha={self.repo.head}\"")
        self.assertAllowed(self.repo.bash(cmd))

    def test_leading_slash_and_placeholders(self):
        cmd = self.rest_merge(
            "-f merge_method=merge", f"-f sha={self.repo.head}", path="/repos/o/r/pulls/7/merge"
        )
        self.assertAllowed(self.repo.bash(cmd))
        cmd = self.rest_merge(
            "-f merge_method=merge",
            f"-f sha={self.repo.head}",
            path="repos/{owner}/{repo}/pulls/7/merge",
        )
        self.assertAllowed(self.repo.bash(cmd))

    def test_extra_fields_and_continuation(self):
        cmd = (
            "gh api -X PUT repos/o/r/pulls/7/merge \\\n  -f merge_method=merge \\\n"
            f"  -f sha={self.repo.head} -f commit_title='Merge it' -H 'Accept: x'"
        )
        self.assertAllowed(self.repo.bash(cmd))

    def test_get_merged_status_is_not_a_merge(self):
        self.assertAllowed(self.repo.bash("gh api repos/o/r/pulls/7/merge"))


class RestMergeBlocked(GateTest):
    def setUp(self):
        super().setUp()
        self.repo.review()

    def merge(self, *fields, **kwargs):
        return self.repo.bash(self.rest_merge(*fields, **kwargs))

    def test_squash_and_rebase(self):
        for method in ("squash", "rebase"):
            result = self.merge(f"-f merge_method={method}", f"-f sha={self.repo.head}")
            self.assertBlocked(result, "merge commit")

    def test_missing_method(self):
        self.assertBlocked(self.merge(f"-f sha={self.repo.head}"), "merge commit")

    def test_missing_sha(self):
        self.assertBlocked(self.merge("-f merge_method=merge"), "Pin the merge")

    def test_wrong_sha(self):
        self.assertBlocked(self.merge("-f merge_method=merge", "-f sha=" + "a" * 40), "Pin the merge")

    def test_substituted_sha(self):
        result = self.merge("-f merge_method=merge", "-f sha=$(git rev-parse HEAD)")
        self.assertBlocked(result, "literally")

    def test_short_sha(self):
        self.assertBlocked(
            self.merge("-f merge_method=merge", f"-f sha={self.repo.head[:7]}"), "Pin the merge"
        )

    def test_input_body(self):
        self.assertBlocked(self.merge("--input body.json"), "can't check this merge")
        self.assertBlocked(
            self.merge("-f merge_method=merge", f"-f sha={self.repo.head}", "--input=b.json"),
            "can't check this merge",
        )

    def test_two_merges(self):
        one = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}")
        two = one.replace("pulls/7", "pulls/8")
        self.assertBlocked(self.repo.bash(f"{one} && {two}"), "can't check this merge")
        gh = f"gh pr merge --merge --match-head-commit {self.repo.head}"
        self.assertBlocked(self.repo.bash(f"{one}; {gh}"), "can't check this merge")

    def test_duplicate_field(self):
        result = self.merge("-f merge_method=merge", "-f merge_method=squash", f"-f sha={self.repo.head}")
        self.assertBlocked(result, "can't check this merge")

    def test_post(self):
        result = self.merge("-f merge_method=merge", f"-f sha={self.repo.head}", method="")
        self.assertBlocked(result, "can't check this merge")

    def test_bash_c(self):
        inner = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}")
        self.assertBlocked(self.repo.bash(f'bash -c "{inner}"'), "can't check this merge")

    def test_eval_and_env_prefix(self):
        inner = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}")
        self.assertBlocked(self.repo.bash(f"eval {inner}"), "can't check this merge")
        self.assertBlocked(self.repo.bash(f"GH_HOST=x {inner}"), "can't check this merge")

    def test_curl(self):
        cmd = (
            "curl -X PUT https://api.github.com/repos/o/r/pulls/7/merge "
            f"-d '{{\"merge_method\":\"merge\",\"sha\":\"{self.repo.head}\"}}'"
        )
        self.assertBlocked(self.repo.bash(cmd), "can't check this merge")

    def test_variable(self):
        cmd = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}", path="repos/o/r/pulls/$N/merge")
        self.assertBlocked(self.repo.bash(cmd), "can't check this merge")
        cmd = (
            "U=repos/o/r/pulls/7/merge; "
            f"gh api -X PUT $U -f merge_method=merge -f sha={self.repo.head}"
        )
        self.assertBlocked(self.repo.bash(cmd), "can't check this merge")

    def test_other_merge_routes_still_blocked(self):
        for cmd in (
            "gh api repos/o/r/merges -f base=main -f head=x",
            "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
            "gh api graphql -f query='mutation { mergeBranch(input: {}) { clientMutationId } }'",
        ):
            self.assertBlocked(self.repo.bash(cmd), "can't check this merge")


class RestMergeNeedsReview(GateTest):
    def merge(self):
        cmd = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}")
        return self.repo.bash(cmd)

    def test_not_reviewed(self):
        self.assertBlocked(self.merge(), "hasn't been reviewed")

    def test_review_of_older_commit(self):
        self.repo.review()
        self.repo.write("src/y.py", "more\n")
        self.repo.commit("more")
        self.repo.git("push")
        self.assertBlocked(self.merge(), "hasn't been reviewed")

    def test_blocking_findings(self):
        self.repo.review(blocking=1)
        self.assertBlocked(self.merge(), "found 1 blocking")

    def test_unpushed(self):
        self.repo.write("src/y.py", "more\n")
        self.repo.commit("more")
        self.repo.review()
        self.assertBlocked(self.merge(), "isn't pushed")

    def test_dirty(self):
        self.repo.review()
        self.repo.write("src/x.py", "dirty\n")
        self.assertBlocked(self.merge(), "uncommitted")

    def test_round_limit(self):
        for i in range(3):
            self.repo.review(blocking=1, commit=f"{i}" * 40)
        self.repo.review()
        self.assertBlocked(self.merge(), "Stop: 3")


class GhAndMcpMerge(GateTest):
    def setUp(self):
        super().setUp()
        self.repo.review()

    def test_gh_pr_merge(self):
        self.assertAllowed(self.repo.bash(f"gh pr merge 7 --merge --match-head-commit {self.repo.head}"))

    def test_gh_pr_merge_blocked_forms(self):
        head = self.repo.head
        self.assertBlocked(self.repo.bash(f"gh pr merge --squash --match-head-commit {head}"), "merge commit")
        self.assertBlocked(self.repo.bash(f"gh pr merge --merge --auto --match-head-commit {head}"), "auto-merge")
        self.assertBlocked(self.repo.bash(f"gh pr merge --merge --admin --match-head-commit {head}"), "--admin")
        self.assertBlocked(self.repo.bash("gh pr merge --merge"), "Pin the merge")

    def test_mcp_merge(self):
        tool = "mcp__github__merge_pull_request"
        head = self.repo.head
        self.assertAllowed(self.repo.tool(tool, {"merge_method": "merge", "expectedHeadSha": head}))
        self.assertBlocked(self.repo.tool(tool, {"merge_method": "squash", "expectedHeadSha": head}), "merge commit")
        self.assertBlocked(self.repo.tool(tool, {"merge_method": "merge"}), "Pin the merge")
        self.assertBlocked(self.repo.tool("mcp__github__enable_pr_auto_merge", {}), "auto-merge")


class Ready(GateTest):
    ROUTES = (
        "gh api -X POST repos/o/r/pulls/7/ccr/ready_for_review",
        "gh api -X POST repos/o/r/pulls/7/ready_for_review",
        "gh api -X PATCH repos/o/r/pulls/7 -F draft=false",
        "gh api -X PATCH repos/o/r/pulls/7 --input body.json",
        "gh pr ready 7",
    )

    def test_blocked_when_unreviewed(self):
        for cmd in self.ROUTES:
            self.assertBlocked(self.repo.bash(cmd), "hasn't been reviewed")
        result = self.repo.tool("mcp__github__update_pull_request", {"draft": False})
        self.assertBlocked(result, "hasn't been reviewed")

    def test_allowed_when_reviewed(self):
        self.repo.review()
        for cmd in self.ROUTES:
            self.assertAllowed(self.repo.bash(cmd))

    def test_back_to_draft_always_allowed(self):
        self.assertAllowed(self.repo.bash("gh api -X POST repos/o/r/pulls/7/ccr/convert_to_draft"))
        self.assertAllowed(self.repo.bash("gh pr ready 7 --undo"))

    def test_patch_title_allowed(self):
        self.assertAllowed(self.repo.bash("gh api -X PATCH repos/o/r/pulls/7 -f title=New"))


class Create(GateTest):
    def test_rest_create_needs_draft(self):
        base = "gh api repos/o/r/pulls -f title=T -f head=b -f base=main"
        self.assertBlocked(self.repo.bash(base), "as a draft")
        self.assertBlocked(self.repo.bash("gh api -X POST /repos/o/r/pulls -f title=T"), "as a draft")
        self.assertBlocked(self.repo.bash("gh api repos/o/r/pulls/ -f title=T"), "as a draft")
        self.assertBlocked(self.repo.bash("gh api 'repos/o/r/pulls' -f title=T"), "as a draft")
        self.assertBlocked(self.repo.bash(base + " -F draft=false"), "as a draft")
        self.assertBlocked(self.repo.bash("gh api repos/o/r/pulls --input pr.json"), "as a draft")
        self.assertBlocked(self.repo.bash(f"bash -c '{base} -F draft=true'"), "as a draft")
        self.assertAllowed(self.repo.bash(base + " -F draft=true"))
        self.assertAllowed(self.repo.bash(base + " -f draft=true"))

    def test_rest_list_allowed(self):
        self.assertAllowed(self.repo.bash("gh api repos/o/r/pulls"))
        self.assertAllowed(self.repo.bash("gh api 'repos/o/r/pulls?state=open'"))
        self.assertAllowed(self.repo.bash("gh api repos/o/r/pulls/7/comments -f body=hi"))

    def test_gh_pr_create(self):
        self.assertAllowed(self.repo.bash("gh pr create --draft --title T --body B"))
        self.assertBlocked(self.repo.bash("gh pr create --title T --body B"), "as a draft")

    def test_mcp_create(self):
        self.assertAllowed(self.repo.tool("mcp__github__create_pull_request", {"draft": True}))
        self.assertBlocked(self.repo.tool("mcp__github__create_pull_request", {}), "as a draft")


class AutoMerge(GateTest):
    def setUp(self):
        super().setUp()
        self.repo.review()

    def test_blocked(self):
        for cmd in (
            "gh api -X PUT repos/o/r/pulls/7/ccr/auto_merge -f merge_method=squash",
            "gh api -X PUT repos/o/r/pulls/7/ccr/auto_merge -f merge_method=merge",
            "gh api -X PUT repos/o/r/pulls/7/auto_merge",
            "gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }'",
            "bash -c 'gh api -X DELETE repos/o/r/pulls/7/ccr/auto_merge'",
        ):
            self.assertBlocked(self.repo.bash(cmd), "auto-merge")

    def test_disable_allowed(self):
        self.assertAllowed(self.repo.bash("gh api -X DELETE repos/o/r/pulls/7/ccr/auto_merge"))


class SpecOnly(GateTest):
    files = ("openspec/changes/a/proposal.md", "openspec/changes/a/tasks.md")

    def setUp(self):
        super().setUp()
        self.repo.review()

    def test_blocked_every_route(self):
        head = self.repo.head
        for cmd in (
            self.rest_merge("-f merge_method=merge", f"-f sha={head}"),
            f"gh pr merge --merge --match-head-commit {head}",
            "gh api -X POST repos/o/r/pulls/7/ccr/ready_for_review",
            "gh pr ready 7",
        ):
            self.assertBlocked(self.repo.bash(cmd), "only changes OpenSpec documents")
        result = self.repo.tool(
            "mcp__github__merge_pull_request", {"merge_method": "merge", "expectedHeadSha": head}
        )
        self.assertBlocked(result, "only changes OpenSpec documents")
        result = self.repo.tool("mcp__github__update_pull_request", {"draft": False})
        self.assertBlocked(result, "only changes OpenSpec documents")

    def test_draft_create_allowed(self):
        self.assertAllowed(self.repo.bash("gh pr create --draft --title T --body B"))
        self.assertAllowed(self.repo.bash("gh api repos/o/r/pulls -f title=T -F draft=true"))

    def test_with_origin_head_set(self):
        self.repo.git("remote", "set-head", "origin", "main")
        result = self.repo.bash("gh api -X POST repos/o/r/pulls/7/ccr/ready_for_review")
        self.assertBlocked(result, "only changes OpenSpec documents")


class Mixed(GateTest):
    files = ("src/x.py", "openspec/changes/a/tasks.md")

    def test_allowed_after_review(self):
        self.repo.review()
        cmd = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}")
        self.assertAllowed(self.repo.bash(cmd))
        self.assertAllowed(self.repo.bash("gh api -X POST repos/o/r/pulls/7/ccr/ready_for_review"))

    def test_still_needs_review(self):
        cmd = self.rest_merge("-f merge_method=merge", f"-f sha={self.repo.head}")
        self.assertBlocked(self.repo.bash(cmd), "hasn't been reviewed")


class NoMergeBase(GateTest):
    def test_blocks(self):
        self.repo.review()
        self.repo.git("update-ref", "-d", "refs/remotes/origin/main")
        result = self.repo.bash("gh api -X POST repos/o/r/pulls/7/ccr/ready_for_review")
        self.assertBlocked(result, "git fetch --depth=500 origin main")


class Unrelated(GateTest):
    def test_ordinary_commands(self):
        for cmd in ("ls -la", "git status", "gh api repos/o/r/pulls/7/comments", "gh pr view 7"):
            self.assertAllowed(self.repo.bash(cmd))


class Dispatch(GateTest):
    def test_misnamed_reviewer(self):
        result = self.repo.tool(
            "Agent", {"subagent_type": "general-purpose", "description": "Review the PR", "prompt": "x"}
        )
        self.assertBlocked(result, 'subagent_type: "reviewer"')

    def test_reviewer_allowed(self):
        result = self.repo.tool(
            "Agent", {"subagent_type": "reviewer", "description": "Review the PR", "prompt": "x"}
        )
        self.assertAllowed(result)


class QuoteSplitEndpoints(GateTest):
    """An endpoint split by quotes (merg''e) reads differently in the raw text and as a word."""

    def test_blocked(self):
        self.repo.review()
        self.assertBlocked(
            self.repo.bash("gh api -X PUT repos/o/r/pulls/7/merg''e -f merge_method=squash"),
            "merge commit",
        )
        self.assertBlocked(
            self.repo.bash("gh api -X PUT repos/o/r/pulls/7/merg''e --input b.json"),
            "can't check this merge",
        )
        self.assertBlocked(
            self.repo.bash("gh api -X PUT repos/o/r/pulls/7/ccr/auto_mer''ge"), "auto-merge"
        )
        self.assertBlocked(
            self.repo.bash("gh api repos/o/r/pu''lls -f title=T"), "as a draft"
        )

    def test_ready_blocked(self):
        result = self.repo.bash("gh api -X POST repos/o/r/pulls/7/ccr/ready_for_revi''ew")
        self.assertBlocked(result, "hasn't been reviewed")


class TemplateRepo(unittest.TestCase):
    """Running these tests writes bytecode next to them; it must never dirty the tree, or the
    gate's clean-tree check blocks ready and merge."""

    def test_bytecode_ignored_and_untracked(self):
        root = HOOK.parent.parent.parent
        run = lambda *a: subprocess.run(["git", *a], cwd=root, capture_output=True, text=True)
        tracked = run("ls-files", "*.pyc", "**/__pycache__/**").stdout.split()
        self.assertEqual(tracked, [])
        ignored = run("check-ignore", "-q", ".claude/hooks/__pycache__/x.cpython-312.pyc")
        self.assertEqual(ignored.returncode, 0, "__pycache__/ is not ignored")


class Record(GateTest):
    def verdict(self, commit):
        body = {"commit": commit, "blocking": [], "suggestions": [{}], "judgment_calls": []}
        return "Looks fine.\n\n```json\n" + json.dumps(body) + "\n```"

    def saved(self):
        path = self.repo.path / ".git" / "claude-review" / (BRANCH.replace("/", "__") + ".json")
        return json.loads(path.read_text())["rounds"]

    def test_last_assistant_message(self):
        result = self.repo.run(
            "record", {"agent_type": "reviewer", "last_assistant_message": self.verdict(self.repo.head)}
        )
        self.assertAllowed(result)
        self.assertEqual(
            self.saved(),
            [{"commit": self.repo.head, "blocking": 0, "suggestions": 1, "judgment_calls": 0}],
        )

    def test_transcript_handback(self):
        transcript = self.repo.root / "t.jsonl"
        lines = [
            {"message": {"content": [{"type": "text", "text": "working"}]}},
            {
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "SubagentHandback",
                            "input": {"message": self.verdict(self.repo.head)},
                        }
                    ]
                }
            },
        ]
        transcript.write_text("\n".join(json.dumps(line) for line in lines))
        result = self.repo.run(
            "record",
            {"agent_type": "reviewer", "last_assistant_message": "", "agent_transcript_path": str(transcript)},
        )
        self.assertAllowed(result)
        self.assertEqual(self.saved()[0]["commit"], self.repo.head)

    def test_missing_verdict_sent_back(self):
        result = self.repo.run("record", {"agent_type": "reviewer", "last_assistant_message": "no json"})
        self.assertBlocked(result, "```json block")


if __name__ == "__main__":
    unittest.main()
