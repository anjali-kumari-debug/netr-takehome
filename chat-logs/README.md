# AI chat logs

Claude Code transcripts for this take-home: the main session, plus each parallel agent it ran. Each transcript is here twice: raw (`raw/*.jsonl`) and as readable Markdown (`*.md`).

| File | Who |
|---|---|
| `main-7796b638…` | The orchestrating session: planning, contracts, merges, reviews, Part 1 discovery |
| `subagent-agent-a6deeace…` | Agent A: crawler |
| `subagent-agent-a9eb52e8…` | Agent B: checks and metrics |
| `subagent-agent-a3fffaac…` | Agent C: FastAPI and React page |
| `subagent-agent-a6946842…` | Agent D: ask-box and evals |
| `subagent-agent-a7143802…` | Agent E: test harness and chaos/kill-restart |
| `subagent-agent-a66c8ada…` | Audit pass over the full diff |

**Redactions** (exported copies only): email → `<email>`, home path → `~`, OS username → `user`, AWS account id, IAM user name and a second GitHub account name → placeholders. Nothing else was changed. Re-export with `python chat-logs/export.py`.
