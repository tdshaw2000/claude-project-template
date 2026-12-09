# claude-project-template

Starting point for new Claude Code projects, with the review loop built in.

    gh repo create <name> --template tdshaw2000/claude-project-template --private --clone

Then fill in the `<placeholders>` in `CLAUDE.md` (project description and the Checks commands).

- `.claude/agents/reviewer.md`: read-only reviewer subagent (skips openspec docs)
- `.claude/hooks/review_gate.py` + `.claude/settings.json`: gate that blocks ready/merge until the reviewer passes the pushed commit, and keeps OpenSpec-only PRs for the owner
- `.claude/hooks/test_review_gate.py`: tests for the gate (`python3 -B -m unittest discover -s .claude/hooks -p 'test_*.py'`)
- `CLAUDE.md`: the review loop Claude follows
- `.gitattributes`: forces LF line endings so WSL and Windows agree
