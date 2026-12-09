"""Claude Code hook: no pull request is marked ready for review until the reviewer passes it.

    review_gate.py record   SubagentStop, for the reviewer subagent. Saves its verdict
                            against the commit it reviewed.
    review_gate.py gate     PreToolUse. Blocks opening a PR that isn't a draft, and blocks
                            marking a PR ready or merging it until the current commit has
                            passed review. Merges must be merge commits of that exact commit.
                            PRs that only change OpenSpec documents are never marked ready or
                            merged by an agent: the owner does that by hand.

The forms the gate understands, for each step. The gh api form comes first because it is the
one that works in a Claude Code cloud session, where GraphQL (and so most of `gh pr`) is
blocked and there is usually no GitHub MCP merge tool:

    open as draft  gh api repos/<o>/<r>/pulls -f title=... -f head=... -f base=... -F draft=true
                   gh pr create --draft, or MCP create_pull_request with draft: true
    mark ready     gh api -X POST repos/<o>/<r>/pulls/<n>/ccr/ready_for_review
                   gh pr ready, or MCP update_pull_request with draft: false
    merge          gh api -X PUT repos/<o>/<r>/pulls/<n>/merge -f merge_method=merge -f sha=<HEAD>
                   gh pr merge --merge --match-head-commit <HEAD>, or MCP merge_pull_request
                   with merge_method: merge and expectedHeadSha: <HEAD>

A gh api merge is allowed only as one plain `gh api` command the gate can read: no --input,
no bash -c, eval, curl or shell variables. Auto-merge, --admin merges and every other merge
route (GraphQL, repos/<o>/<r>/merges, curl) are blocked. Turning auto-merge off, and turning
a PR back into a draft, are allowed.

Claude Code sends the event as JSON on stdin. Exit code 2 blocks, and stderr tells Claude why.
Any other failure would let the tool call through, so the gate turns its own errors into blocks.
Verdicts are kept in .git/claude-review/, so they are never committed. Standard library only,
so the hook runs with any python3.
"""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

MAX_ROUNDS = 3
BLOCK = 2
REVIEWER = "reviewer"
LOOP = "See 'Review loop' in CLAUDE.md."
MERGE_FORMS = (
    "Merge with `gh api -X PUT repos/<o>/<r>/pulls/<n>/merge -f merge_method=merge "
    "-f sha=<HEAD sha>` as one plain command, or `gh pr merge --merge --match-head-commit "
    "<sha>`, or the MCP merge_pull_request tool."
)

# Pull requests whose every changed file is under one of these are the owner's to review and
# merge by hand. A project can add its own spec or proposal folders here.
SPEC_PATHS = ("openspec/",)

# Fail closed: anything that looks like marking ready is gated, even a quoted mention.
# A false block only costs a retry; a missed one skips the review.
# Each "pr ready" is exempt only if its own part of the command (up to ; & | or #) says --undo.
# gh accepts -R/--repo between "pr" and the subcommand.
PR = r"\bpr\s+(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*"
GH_READY = re.compile(PR + r"ready\b([^;&|#\n]*)")
GRAPHQL_READY = "markPullRequestReadyForReview"
# REST: pulls/<n>/ccr/ready_for_review (cloud sessions) or pulls/<n>/ready_for_review, both
# caught by the bare name; and a PATCH of the pull request with draft=false.
REST_READY = "ready_for_review"
DRAFT_FALSE = re.compile(r"\bdraft[\"']?\s*[=:]\s*[\"']?false\b")
PR_PATH = re.compile(r"/?repos/[^/\s]+/[^/\s]+/pulls/\d+/?")
GH_MERGE = re.compile(PR + r"merge\b([^;&|#\n]*)")
# Merges the gate can't check for method and pinned head, so they are always blocked.
API_MERGE = re.compile(r"mergePullRequest|mergeBranch|repos/[^/\s]+/[^/\s]+/merges\b")
# Every mention of a pull request's REST merge endpoint, and the one form of it the gate reads.
REST_MERGE = re.compile(r"pulls/[^/\s]+/merge\b")
REST_MERGE_PATH = re.compile(r"/?repos/[^/\s]+/[^/\s]+/pulls/\d+/merge")
GRAPHQL_AUTO_MERGE = "enablePullRequestAutoMerge"
REST_AUTO_MERGE = re.compile(r"/auto_merge")
REST_AUTO_MERGE_PATH = re.compile(r"/?repos/[^/\s]+/[^/\s]+/pulls/\d+/(?:ccr/)?auto_merge")
# Every mention of the REST pulls collection (POST there opens a PR), and the form the gate reads.
REST_CREATE = re.compile(r"\brepos/[^/\s\"']+/[^/\s\"']+/pulls\b(?!/[^\s\"'?])")
REST_CREATE_PATH = re.compile(r"/?repos/[^/\s]+/[^/\s]+/pulls/?(?:\?.*)?")
GH_CREATE = re.compile(r"\bgh\b.*\bpr\s+create\b", re.DOTALL)
PUNCTUATION = ";&|()\n"
SEPARATORS = {";", "&", "&&", "|", "||", "\n", "(", ")"}
DRAFT_FLAGS = {"--draft", "-d", "--draft=true"}
# gh api flags that take a value, so the word after them is not the endpoint.
GH_API_VALUE_FLAGS = {
    "-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header", "--input",
    "-q", "--jq", "-t", "--template", "--hostname", "-p", "--preview", "--cache",
}  # fmt: skip
GH_API_FIELD_FLAGS = {"-f", "--raw-field", "-F", "--field"}
VERDICT = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)
# A dispatch that does the reviewer's job under some other subagent_type (typically
# "general-purpose", with "reviewer" only in the free-text description or prompt) is never
# recorded: record() only saves a verdict when agent_type is exactly "reviewer". Fail closed
# on the word appearing anywhere in the dispatch, same tradeoff as everywhere else in this
# file - a false block only costs a retry; a missed one skips the review silently.
DISPATCH_TOOLS = ("Agent", "Task")
REVIEW_WORD = re.compile(r"review", re.IGNORECASE)


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def block(message):
    print(message, file=sys.stderr)
    sys.exit(BLOCK)


def state_file(cwd):
    branch = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    folder = Path(git(cwd, "rev-parse", "--absolute-git-dir")) / "claude-review"
    return folder / (branch.replace("/", "__") + ".json")


def load_rounds(cwd):
    path = state_file(cwd)
    return json.loads(path.read_text())["rounds"] if path.exists() else []


def save_round(cwd, round_):
    path = state_file(cwd)
    rounds = load_rounds(cwd) + [round_]
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"rounds": rounds}, indent=2))


# --- record ---


def parse_verdict(message):
    blocks = VERDICT.findall(message or "")
    if not blocks:
        return None
    try:
        verdict = json.loads(blocks[-1])
    except json.JSONDecodeError:
        return None
    keys = ("blocking", "suggestions", "judgment_calls")
    if not isinstance(verdict, dict) or not all(isinstance(verdict.get(k), list) for k in keys):
        return None
    return verdict


def transcript_report(path):
    """The reviewer's final report, read from its own transcript. In a cloud session, the
    reviewer runs through a generic Agent tool rather than Claude Code's own subagent
    mechanism: SubagentStop still fires, but last_assistant_message is empty, and the
    reviewer hands its report back through a SubagentHandback tool call instead of a closing
    text message. That is read here as the fallback, in transcript order so the latest one
    found (a plain closing text message or a SubagentHandback) wins."""
    if not path:
        return None
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return None
    message = None
    for line in lines:
        try:
            content = json.loads(line).get("message", {}).get("content")
        except json.JSONDecodeError:
            continue
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                message = item["text"]
            elif item.get("type") == "tool_use" and item.get("name") == "SubagentHandback":
                text = (item.get("input") or {}).get("message")
                if isinstance(text, str):
                    message = text
    return message


def record(event):
    if event.get("agent_type") != REVIEWER:
        return
    cwd = event.get("cwd")
    message = event.get("last_assistant_message") or transcript_report(
        event.get("agent_transcript_path")
    )
    verdict = parse_verdict(message)
    problem = None
    if verdict is None:
        problem = (
            "Your review must end with a ```json block holding commit, blocking, "
            "suggestions and judgment_calls (see your instructions)."
        )
    else:
        # The verdict counts for the commit it names. If HEAD has moved on since, the gate
        # simply won't find a review for HEAD; the reviewer must never relabel its verdict.
        named = verdict.get("commit")
        commit = None
        if isinstance(named, str) and re.fullmatch(r"[0-9a-f]{40}", named):
            commit = git(cwd, "rev-parse", "--verify", "--quiet", f"{named}^{{commit}}")
        if commit is None:
            problem = (
                f"The verdict names commit {verdict.get('commit')}, which isn't a full sha of a "
                f"commit here. Name the commit you actually reviewed (HEAD is "
                f"{git(cwd, 'rev-parse', 'HEAD')} now; if that isn't what you reviewed, say so "
                "and review it from scratch)."
            )
    if problem:
        if event.get("stop_hook_active"):
            return  # Already sent back once; don't loop. Nothing is recorded, so the gate holds.
        block(problem)
    save_round(
        cwd,
        {
            "commit": commit,
            "blocking": len(verdict["blocking"]),
            "suggestions": len(verdict["suggestions"]),
            "judgment_calls": len(verdict["judgment_calls"]),
        },
    )


# --- reading commands ---


def segments(command):
    """The simple commands in a shell command line, each a list of shell words, or None if
    the quotes don't balance. Words inside bash -c "..." stay one word, so what runs there
    is never read as a command of its own."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return None
    result, current = [], []
    for word in words + [";"]:
        if word in SEPARATORS or (word and set(word) <= set(PUNCTUATION)):
            result.append(current)
            current = []
        else:
            current.append(word)
    return result


def gh_api_call(words):
    """A simple command that is `gh api ...`, read into its parts, or None for any other
    command. readable is False if any word can't be accounted for (a flag missing its value,
    a field without =, more or fewer than one endpoint), so callers can fail closed."""
    if words[:2] != ["gh", "api"]:
        return None
    method, fields, has_input, readable, positional = None, [], False, True, []
    rest = iter(words[2:])
    for word in rest:
        if word.startswith("--") and "=" in word:
            flag, value = word.split("=", 1)
        elif word in GH_API_VALUE_FLAGS:
            flag, value = word, next(rest, None)
        elif len(word) > 2 and word[:2] in GH_API_VALUE_FLAGS:  # -XPUT, -fkey=value
            flag, value = word[:2], word[2:]
        elif word.startswith("-") and word != "-":
            continue  # a flag without a value, such as --paginate or --silent
        else:
            positional.append(word)
            continue
        if flag in GH_API_VALUE_FLAGS and value is None:
            readable = False
        elif flag in ("-X", "--method"):
            method = value.upper()
        elif flag in GH_API_FIELD_FLAGS:
            key, eq, field = value.partition("=")
            if eq:
                fields.append((key, field))
            else:
                readable = False
        elif flag == "--input":
            has_input = True
    if method is None:  # gh api's own default
        method = "POST" if fields or has_input else "GET"
    return {
        "method": method,
        "endpoint": positional[0] if positional else "",
        "fields": fields,
        "input": has_input,
        "readable": readable and len(positional) == 1,
    }


def gh_api_calls(command):
    return [
        call for call in (gh_api_call(seg) for seg in segments(command) or []) if call is not None
    ]


def to(calls, path):
    return [call for call in calls if path.fullmatch(call["endpoint"])]


def mentions(command, calls, pattern):
    """How many times the command names an endpoint: the raw text and the parsed gh api
    endpoints are both counted, and the larger wins, so quote-splitting (pulls/7/merg''e)
    alone or hiding it from the parser (bash -c) alone doesn't make it vanish. Both at once
    (a quote-split path inside bash -c) does: the gate guards against mistakes, not evasion."""
    parsed = sum(len(pattern.findall(call["endpoint"])) for call in calls)
    return max(len(pattern.findall(command)), parsed)


# --- gate ---


def marks_ready(command, calls):
    if GRAPHQL_READY in command or REST_READY in command or DRAFT_FALSE.search(command):
        return True
    if any(REST_READY in c["endpoint"] for c in calls):
        return True
    # A PATCH of the pull request whose body the gate can't read could set draft: false.
    if any(c["method"] == "PATCH" and (c["input"] or not c["readable"]) for c in to(calls, PR_PATH)):
        return True
    return any(
        "--undo" not in match.group(1).split()
        for line in command.split("\n")
        if re.search(r"\bgh\b", line)
        for match in GH_READY.finditer(line)
    )


def creates_without_draft(command):
    """True if any gh pr create in the command lacks its own --draft. Unsure means True."""
    if not GH_CREATE.search(command):
        return False
    segs = segments(command)
    if segs is None:
        return True  # unbalanced quotes
    creates = [
        seg
        for seg in segs
        if any(seg[i : i + 2] == ["pr", "create"] and "gh" in seg[:i] for i in range(len(seg)))
    ]
    if not creates:
        return True  # gh pr create is in there somewhere we can't read, such as bash -c "..."
    return any(not DRAFT_FLAGS & set(seg) for seg in creates)


def rest_creates_without_draft(command, calls):
    """True if a gh api POST to repos/<o>/<r>/pulls lacks draft=true. A mention of that
    endpoint the gate can't read as a gh api call (bash -c, curl) also counts."""
    named = mentions(command, calls, REST_CREATE)
    if not named:
        return False
    targets = to(calls, REST_CREATE_PATH)
    if len(targets) != named:
        return True
    return any(
        c["input"] or not c["readable"] or ("draft", "true") not in c["fields"]
        for c in targets
        if c["method"] != "GET"
    )


def disables_auto_merge_only(command, calls):
    """True if every auto_merge mention is a readable gh api DELETE, which turns it off."""
    if GRAPHQL_AUTO_MERGE in command:
        return False
    deletes = [
        c for c in to(calls, REST_AUTO_MERGE_PATH) if c["method"] == "DELETE" and c["readable"]
    ]
    return len(deletes) == mentions(command, calls, REST_AUTO_MERGE)


def gh_merges(command):
    """(method, head sha) for each gh pr merge in the command, or 'auto' or 'admin' if any
    uses those flags."""
    merges = []
    for line in command.split("\n"):
        if not re.search(r"\bgh\b", line):
            continue
        for match in GH_MERGE.finditer(line):
            flags = match.group(1).split()
            if any(f == "--auto" or f.startswith("--auto=") for f in flags):
                return "auto"
            if any(f == "--admin" or f.startswith("--admin=") for f in flags):
                return "admin"
            method = next(
                (
                    m
                    for m in ("merge", "squash", "rebase")
                    if f"--{m}" in flags or f"-{m[0]}" in flags
                ),
                None,
            )
            sha = None
            for i, flag in enumerate(flags):
                if flag == "--match-head-commit" and i + 1 < len(flags):
                    sha = flags[i + 1].strip("'\"")
                elif flag.startswith("--match-head-commit="):
                    sha = flag.split("=", 1)[1].strip("'\"")
            merges.append((method, sha))
    return merges


def rest_merges(command, calls):
    """(merge_method, sha) for a gh api PUT to repos/<o>/<r>/pulls/<n>/merge, [] if the command
    doesn't mention that endpoint, or None if it does in any way the gate can't check: more
    than one merge, --input, a duplicated field, another method, or a mention that isn't a
    plain gh api call (bash -c, eval, curl, a shell variable in the path). A plain GET, which
    only asks whether the PR is merged, is not a merge."""
    named = mentions(command, calls, REST_MERGE)
    if not named:
        return []
    targets = to(calls, REST_MERGE_PATH)
    if len(targets) != named:
        return None
    writes = [c for c in targets if c["method"] != "GET" or not c["readable"]]
    if len(writes) > 1:
        return None
    for c in writes:
        keys = [key for key, _ in c["fields"]]
        if c["method"] != "PUT" or c["input"] or not c["readable"] or len(keys) != len(set(keys)):
            return None
    return [(dict(c["fields"]).get("merge_method"), dict(c["fields"]).get("sha")) for c in writes]


def wants(event):
    """What the tool call does, as (action, detail). action is 'ready', 'merge', 'auto-merge',
    'admin-merge', 'api-merge', 'create-not-draft', 'misnamed-reviewer', or None for anything
    else. A merge's detail is [(method, head sha)]."""
    tool, args = event.get("tool_name") or "", event.get("tool_input") or {}
    if tool in DISPATCH_TOOLS and args.get("subagent_type") != REVIEWER:
        text = " ".join(str(args.get(key) or "") for key in ("description", "prompt"))
        if REVIEW_WORD.search(text):
            return "misnamed-reviewer", None
    if tool.startswith("mcp__") and tool.endswith("__update_pull_request"):
        return ("ready" if args.get("draft") is False else None), None
    if tool.startswith("mcp__") and tool.endswith("__create_pull_request"):
        return (None if args.get("draft") is True else "create-not-draft"), None
    if tool.startswith("mcp__") and tool.endswith("__merge_pull_request"):
        return "merge", [(args.get("merge_method"), args.get("expectedHeadSha"))]
    if tool.startswith("mcp__") and tool.endswith("__enable_pr_auto_merge"):
        return "auto-merge", None
    if tool == "Bash":
        command = str(args.get("command") or "").replace("\\\n", " ")  # join continuations
        calls = gh_api_calls(command)
        if (
            GRAPHQL_AUTO_MERGE in command or mentions(command, calls, REST_AUTO_MERGE)
        ) and not disables_auto_merge_only(command, calls):
            return "auto-merge", None
        if API_MERGE.search(command):
            return "api-merge", None
        merges = gh_merges(command)
        if merges in ("auto", "admin"):
            return f"{merges}-merge", None
        rest = rest_merges(command, calls)
        if rest is None or (rest and merges):
            return "api-merge", None
        if rest or merges:
            return "merge", rest or merges
        if creates_without_draft(command) or rest_creates_without_draft(command, calls):
            return "create-not-draft", None
        if marks_ready(command, calls):
            return "ready", None
    return None, None


def check_merge(cwd, merges):
    head = git(cwd, "rev-parse", "HEAD")
    for method, sha in merges:
        if method != "merge":
            block(
                "Merge with a merge commit (-f merge_method=merge with gh api, gh pr merge "
                "--merge, or merge_method: merge in the MCP tool) so the red/green history "
                "survives. " + MERGE_FORMS + " " + LOOP
            )
        if sha != head:
            block(
                f"Pin the merge to the reviewed commit, HEAD {head}: -f sha=<HEAD> with gh api, "
                "--match-head-commit <HEAD> with gh pr merge, or expectedHeadSha in the MCP "
                "tool. Write the full sha out literally, not as $(git rev-parse HEAD) or a "
                "shell variable: the gate reads the command before the shell runs it. " + LOOP
            )


def default_branch(cwd):
    ref = git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return ref.split("/", 1)[1] if ref and "/" in ref else "main"


def check_not_spec_only(cwd):
    """Block if every file the branch changes is an OpenSpec document (see SPEC_PATHS)."""
    default = default_branch(cwd)
    base = git(cwd, "merge-base", f"origin/{default}", "HEAD")
    if base is None:
        block(
            f"Can't find where this branch leaves origin/{default} (often a shallow clone), so "
            "the gate can't tell whether the PR only changes OpenSpec documents. Run "
            f"`git fetch --depth=500 origin {default}` and try again. " + LOOP
        )
    # -z so unusual file names aren't quoted; --no-renames so a file moved into openspec/
    # counts on both sides.
    changed = git(cwd, "diff", "--name-only", "-z", "--no-renames", base, "HEAD")
    if changed is None:
        block("The gate couldn't list the files this branch changes. " + LOOP)
    files = [name for name in changed.split("\0") if name]
    if files and all(name.startswith(SPEC_PATHS) for name in files):
        block(
            "This PR only changes OpenSpec documents. The owner reviews and merges those by "
            "hand: leave it as a draft and tell the owner. " + LOOP
        )


def check_ready(cwd):
    if git(cwd, "rev-parse", "--abbrev-ref", "HEAD") in (None, "HEAD"):
        block("Not on a git branch here, so the review state can't be checked. " + LOOP)
    if git(cwd, "status", "--porcelain"):
        block("There are uncommitted changes. Commit and push them, then review. " + LOOP)
    commit = git(cwd, "rev-parse", "HEAD")
    upstream = git(cwd, "rev-parse", "@{upstream}")
    if upstream is None:
        block("This branch has no upstream. git push -u origin HEAD, then try again. " + LOOP)
    if upstream != commit:
        block("HEAD isn't pushed. git push, then review that commit. " + LOOP)

    rounds = load_rounds(cwd)
    failed = len({r["commit"] for r in rounds if r["blocking"] > 0})
    if failed >= MAX_ROUNDS:
        block(
            f"Stop: {failed} review rounds found blocking issues. Leave the PR as a draft and "
            "tell the user what is still blocking. " + LOOP
        )
    this = [r for r in rounds if r["commit"] == commit]
    if this and this[-1]["blocking"] == 0:
        return
    if this:
        block(
            f"Review round {failed} of {MAX_ROUNDS} found {this[-1]['blocking']} blocking "
            "issue(s). Fix them (red/green), push, and run the reviewer subagent again. " + LOOP
        )
    block(f"Commit {commit[:7]} hasn't been reviewed. Run the reviewer subagent first. " + LOOP)


def gate(event):
    # Every check below is about the branch checked out in cwd, not the PR number the
    # command names. For a merge that is safe because the merge is pinned to this branch's
    # reviewed HEAD sha: GitHub refuses it unless the PR's head is exactly that commit.
    action, detail = wants(event)
    if action is None:
        return
    if action == "misnamed-reviewer":
        block(
            "This dispatch does the reviewer's job but subagent_type isn't \"reviewer\" - set "
            'subagent_type: "reviewer" exactly (not a free-text description), or its verdict '
            "will never be recorded. " + LOOP
        )
    if action == "create-not-draft":
        block(
            "Open the pull request as a draft (-F draft=true with gh api, gh pr create --draft, "
            "or draft: true in the MCP tool). It is marked ready only after review. If this "
            "command doesn't open a PR, run it as a plain gh api call the gate can read. " + LOOP
        )
    if action == "auto-merge":
        block("No auto-merge: merge directly once review and CI have passed. " + LOOP)
    if action == "admin-merge":
        block("No --admin merges: they skip GitHub's own checks. " + LOOP)
    if action == "api-merge":
        block("The review gate can't check this merge. " + MERGE_FORMS + " " + LOOP)
    cwd = event.get("cwd")
    try:
        check_not_spec_only(cwd)
        if action == "merge":
            check_merge(cwd, detail)
        check_ready(cwd)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        block(f"The review gate failed ({error!r}), so it is blocking to be safe. " + LOOP)


def main():
    event = json.load(sys.stdin)
    {"record": record, "gate": gate}[sys.argv[1]](event)


if __name__ == "__main__":
    main()
