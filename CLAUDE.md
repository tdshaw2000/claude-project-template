# <project name>

<One or two lines: what this is, and where the spec lives (e.g. `openspec/specs/`).>

Open PRs as drafts. Once review and CI pass, Claude marks the PR ready and merges it with a
merge commit (never squash or rebase). The owner is told what shipped but does not merge.

## Checks

The reviewer runs these before giving a verdict. Replace with this project's real commands
(keep in step with CI):

- lint: `<command>`
- tests: `<command>`

## Review loop

Every code PR is reviewed by the `reviewer` subagent (.claude/agents/reviewer.md) before it is
marked ready or merged. A hook (.claude/hooks/review_gate.py) enforces this. It blocks opening
a PR that isn't a draft. It blocks marking ready or merging until the pushed HEAD commit has a
passing review. Merges are allowed only as merge commits pinned to that reviewed commit,
through `gh api .../pulls/<n>/merge` (one plain command), `gh pr merge --merge
--match-head-commit`, or the MCP merge tool. Auto-merge, --admin merges and every other merge
route (GraphQL, curl, `gh api` calls the hook can't read) are blocked. It does not stop direct
pushes to main. Its tests: `python3 -B -m unittest discover -s .claude/hooks -p 'test_*.py'`.

**OpenSpec PRs.** PRs that only change OpenSpec documents (explorations, proposals, designs,
specs, tasks) are never reviewed by the reviewer and never marked ready or merged by an agent.
Open them as drafts and tell the owner; the owner reviews and merges them. Everything else,
including code PRs that also tick boxes in `openspec/changes/<x>/tasks.md`, is reviewed and
merged by Claude without waiting for the owner (the reviewer ignores the spec files). The hook
enforces this: it blocks marking ready or merging when every changed file is under `openspec/`
(`SPEC_PATHS` in the hook; add other spec folders there).

1. Finish the work, commit, push, and open the PR as a draft.
2. Run the `reviewer` subagent. Give it the PR number and one line on what the change is for.
   Don't tell it what to conclude. Its verdict is recorded automatically when it stops.
3. **Blocking findings**: fix each one test-first, push, and run the reviewer again. The hook
   allows 3 rounds with blocking findings. After the third, stop: leave the PR open and
   unmerged and tell the owner what is still blocking and why. If you think a blocking finding
   is wrong, give the reviewer your evidence on the next round; it still counts as a round.
4. **Once it passes**, post the suggestions as one PR review with event COMMENT and one inline
   comment per suggestion. Don't act on suggestions unless they are trivial.
5. **Judgment calls** take the reviewer's recommendation (the owner chose this). List each one,
   with the choice made, in the PR review body and in the message to the owner.
6. Wait for CI to be green on the reviewed commit. Don't rely only on GitHub's completion
   notice: check again every 10 to 15 minutes until it's done. Then mark the PR ready and
   merge it with merge method "merge" and the head pinned to the reviewed commit. In a cloud
   session (only `gh api` REST works there):
   - mark ready: `gh api -X POST repos/{owner}/{repo}/pulls/{n}/ccr/ready_for_review`
   - merge: `gh api -X PUT repos/{owner}/{repo}/pulls/{n}/merge -f merge_method=merge -f sha=<reviewed sha>`

   Alternatives where they work: `gh pr ready` and `gh pr merge --merge --match-head-commit
   <sha>`, or the MCP tools (update_pull_request with draft false, merge_pull_request with
   merge_method merge and expectedHeadSha).
7. If merging deploys anything, follow that run until it is green before saying anything shipped.
8. Tell the owner, in plain words, what shipped and any judgment calls taken.

Limits, on purpose: the hook only runs inside Claude Code sessions, so a PR pushed by hand is
not reviewed. It checks the branch you are on, so mark ready and merge from the PR's own
branch. It does not check CI; step 6 does. It guards against mistakes, not against an agent
that edits its state.

The hook fails closed on text, so a command that only *mentions* a gated endpoint or command is
blocked too: a `git commit -m` or heredoc quoting `pulls/<n>/merge`, `/auto_merge` or
`gh pr merge`, or a `grep ready_for_review` before the branch is reviewed. Put such text in a
file with the Write tool and use `git commit -F <file>` or `-F body=@<file>`. Write shas out
literally in merge commands, never as `$(git rev-parse HEAD)`.

Verdicts live in .git/claude-review/, one file per branch, and are never committed. Rounds are
counted per commit reviewed. To start a branch's count again (only when the owner says so):
`rm .git/claude-review/<branch>.json`, with any / in the branch name written as __.
