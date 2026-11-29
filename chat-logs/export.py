"""Copy this project's Claude Code transcripts (main session + subagents) into chat-logs/ and render a
readable Markdown version of each. Review before sending: transcripts can contain local paths.

python chat-logs/export.py [~/.claude/projects/-Users-<you>-NETR]
"""
import json
import shutil
import sys
from pathlib import Path

SRC = Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else Path.home() / ".claude/projects/-Users-manishsoni-NETR"
OUT = Path(__file__).resolve().parent


def text_of(content):
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        t = b.get("type")
        if t == "text":
            parts.append(b["text"])
        elif t == "tool_use":
            parts.append(f"**tool call `{b.get('name')}`**\n```json\n{json.dumps(b.get('input'), indent=1)[:4000]}\n```")
        elif t == "tool_result":
            c = b.get("content")
            c = c if isinstance(c, str) else "\n".join(x.get("text", "") for x in (c or []) if isinstance(x, dict))
            parts.append(f"<details><summary>tool result</summary>\n\n```\n{c[:4000]}\n```\n</details>")
    return "\n\n".join(parts)


def render(jsonl: Path, md: Path):
    lines = []
    for raw in jsonl.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(raw)
        except json.JSONDecodeError:
            continue
        msg = e.get("message") or {}
        role = msg.get("role") or e.get("type")
        if role not in ("user", "assistant"):
            continue
        body = text_of(msg.get("content"))
        if body.strip():
            lines.append(f"### {role}\n\n{body}\n")
    md.write_text("\n".join(lines), encoding="utf-8")


def main():
    files = sorted(SRC.glob("*.jsonl")) + sorted(SRC.glob("*/subagents/*.jsonl"))
    raw_dir = OUT / "raw"
    raw_dir.mkdir(exist_ok=True)
    for f in files:
        name = ("main-" if f.parent == SRC else "subagent-") + f.stem + ".jsonl"
        shutil.copy2(f, raw_dir / name)
        render(f, OUT / (Path(name).stem + ".md"))
        print("exported", name)


if __name__ == "__main__":
    main()
