"""One provider-agnostic LLM interface for the ask-box.

    provider.complete(system, messages, tools, tool_choice="auto")
        -> {"text": str|None, "tool_calls": [{"id","name","input"}], "stop": str, "raw": Any, "model": str}

Neutral message format (what agent.py keeps in history):
    {"role": "user", "content": "..."}
    {"role": "assistant", "content": "..."|None, "tool_calls": [...], "raw": <provider-native, optional>}
    {"role": "tool", "results": [{"id", "name", "content": "<json>", "is_error": bool}]}

`raw` lets AnthropicProvider replay its own content blocks verbatim (thinking blocks carry signatures and
must be passed back unchanged). `tools` are neutral specs: [{"name","description","input_schema"}].

Providers (env LLM_PROVIDER): "anthropic" (default) | "claude-cli".
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from typing import Any, Callable

DEFAULT_MODEL = "claude-sonnet-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMConfigError(RuntimeError):
    """No usable model configuration (e.g. missing API key)."""


class LLMError(RuntimeError):
    """The provider failed to produce a usable reply."""


# ------------------------------------------------------------------ Anthropic Messages API

class AnthropicProvider:
    name = "anthropic"

    def __init__(self, client: Any = None, model: str | None = None, fallbacks: str | None = None,
                 effort: str | None = None, max_tokens: int = 16000):
        self.model = model or os.environ.get("NETR_MODEL") or DEFAULT_MODEL
        self.fallbacks = (fallbacks or os.environ.get("NETR_FALLBACKS") or "default").lower()
        self.effort = effort or os.environ.get("NETR_EFFORT") or "medium"
        self.max_tokens = max_tokens
        if client is None:
            if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
                raise LLMConfigError("Set ANTHROPIC_API_KEY to use the ask-box (or set LLM_PROVIDER=claude-cli to use "
                                     "a logged-in local `claude` CLI).")
            import anthropic
            client = anthropic.Anthropic()
        self.client = client

    @staticmethod
    def to_api_messages(messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                if m.get("raw"):
                    out.append({"role": "assistant", "content": m["raw"]})
                    continue
                blocks: list[dict] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for c in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["input"]})
                out.append({"role": "assistant", "content": blocks or m.get("content") or ""})
            elif m["role"] == "tool":
                out.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"],
                     **({"is_error": True} if r.get("is_error") else {})} for r in m["results"]]})
        return out

    def complete(self, system: str, messages: list[dict], tools: list[dict], tool_choice: str = "auto") -> dict:
        params: dict = {
            "model": self.model, "max_tokens": self.max_tokens, "system": system,
            "messages": self.to_api_messages(messages),
            "tools": [{**t, "strict": True} for t in tools],
            # forced tool_choice (any/tool) is a 400 on current models; "none" makes the last round answer
            "tool_choice": {"type": tool_choice},
            "output_config": {"effort": self.effort},
        }
        if not getattr(self, "_plain", False):
            try:
                if self.fallbacks != "off":
                    resp = self.client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks=self.fallbacks, **params)
                else:
                    resp = self.client.messages.create(**params)
                return self.parse_response(resp)
            except Exception as e:  # noqa: BLE001
                # Graders run with their own key/account: if an optional feature (beta fallbacks, strict tools,
                # effort) is rejected with a 400, degrade once to the plain, long-stable request shape.
                if getattr(e, "status_code", None) != 400:
                    raise
                self._plain = True
        plain = {k: v for k, v in params.items() if k != "output_config"}
        plain["tools"] = tools
        return self.parse_response(self.client.messages.create(**plain))

    @staticmethod
    def parse_response(resp: Any) -> dict:
        stop = getattr(resp, "stop_reason", None) or "end_turn"
        blocks = list(getattr(resp, "content", None) or [])
        raw = [b.model_dump(mode="json", exclude_none=True) if hasattr(b, "model_dump") else dict(b) for b in blocks]
        if stop == "refusal":
            return {"text": "I can't help with that request.", "tool_calls": [], "stop": "refusal",
                    "raw": raw, "model": getattr(resp, "model", None)}
        texts = [getattr(b, "text", "") for b in blocks if getattr(b, "type", None) == "text"]
        calls = [{"id": b.id, "name": b.name, "input": dict(b.input or {})}
                 for b in blocks if getattr(b, "type", None) == "tool_use"]
        return {"text": "\n".join(t for t in texts if t).strip() or None, "tool_calls": calls, "stop": stop,
                "raw": raw, "model": getattr(resp, "model", None)}


# ------------------------------------------------------------------ local `claude -p` CLI

CLI_PROTOCOL = """
# How to reply (you are driven by a program, not a person)
You cannot call tools directly. To use tools, reply with ONLY this JSON object and nothing else:
{"tool_calls": [{"name": "<tool name>", "input": {<arguments>}}]}
(several calls in one reply are allowed). Results come back in the next message under TOOL RESULTS.
When you are ready to answer the user, reply with ONLY:
{"final": "<your answer in markdown>"}
No prose outside the JSON object, no code fences.

# Tools (JSON schemas)
"""


def _render_transcript(messages: list[dict]) -> str:
    parts = []
    for m in messages:
        if m["role"] == "user":
            parts.append(f"### USER\n{m['content']}")
        elif m["role"] == "assistant":
            if m.get("tool_calls"):
                parts.append("### ASSISTANT\n" + json.dumps(
                    {"tool_calls": [{"name": c["name"], "input": c["input"]} for c in m["tool_calls"]]}))
            else:
                parts.append("### ASSISTANT\n" + json.dumps({"final": m.get("content") or ""}))
        elif m["role"] == "tool":
            parts.append("### TOOL RESULTS\n" + "\n".join(
                f"[{r['name']}{' ERROR' if r.get('is_error') else ''}] {r['content']}" for r in m["results"]))
    return "\n\n".join(parts)


def parse_envelope(text: str) -> dict | None:
    """Find the first JSON object with tool_calls or final in a model reply (tolerates fences / chatter)."""
    if not text:
        return None
    t = re.sub(r"```(?:json)?", "", text)
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(t[i:])
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("final"), str):
            return {"final": obj["final"]}
        if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list):
            calls = [c for c in obj["tool_calls"] if isinstance(c, dict) and isinstance(c.get("name"), str)]
            if calls and all(isinstance(c.get("input", {}), dict) for c in calls):
                return {"tool_calls": [{"name": c["name"], "input": c.get("input") or {}} for c in calls]}
    return None


class ClaudeCliProvider:
    """Drives `claude -p` as a plain text model. --bare was tried and dropped: it disables OAuth login
    ("Not logged in"). --safe-mode is used instead so user CLAUDE.md / skills / plugins are not injected,
    and the subprocess runs in an empty temp dir."""
    name = "claude-cli"

    def __init__(self, model: str | None = None, timeout: float | None = None,
                 runner: Callable[[list[str], str, str, float], str] | None = None):
        self.model = model or os.environ.get("NETR_CLI_MODEL") or "sonnet"
        self.timeout = timeout or float(os.environ.get("NETR_CLI_TIMEOUT", "180"))
        self.runner = runner or self._run
        self.last_model: str | None = None

    def command(self, system: str) -> list[str]:
        return ["claude", "-p", "--safe-mode", "--output-format", "json", "--no-session-persistence",
                "--strict-mcp-config", "--tools", "", "--model", self.model, "--system-prompt", system]

    @staticmethod
    def _run(cmd: list[str], prompt: str, cwd: str, timeout: float) -> str:
        try:
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout)
        except FileNotFoundError:
            raise LLMConfigError("LLM_PROVIDER=claude-cli but the `claude` CLI is not installed / not on PATH") from None
        except subprocess.TimeoutExpired:
            raise LLMError(f"claude CLI timed out after {timeout:.0f}s") from None
        if not p.stdout.strip():
            raise LLMError(f"claude CLI failed (exit {p.returncode}): {p.stderr.strip()[:300]}")
        return p.stdout

    def _call(self, system: str, prompt: str) -> str:
        with tempfile.TemporaryDirectory(prefix="netr-ask-") as d:
            out = self.runner(self.command(system), prompt, d, self.timeout)
        try:
            data = json.loads(out)
        except ValueError:
            raise LLMError(f"claude CLI returned non-JSON output: {out[:200]}") from None
        if data.get("is_error"):
            msg = str(data.get("result") or data.get("subtype"))
            if "login" in msg.lower() or "logged in" in msg.lower():
                raise LLMConfigError(f"claude CLI is not logged in: {msg} (run `claude` and /login)")
            raise LLMError(f"claude CLI error: {msg[:300]}")
        mu = data.get("modelUsage") or {}
        self.last_model = next(iter(mu), None) or self.model
        return data.get("result") or ""

    def complete(self, system: str, messages: list[dict], tools: list[dict], tool_choice: str = "auto") -> dict:
        sys_prompt = system + "\n" + CLI_PROTOCOL + json.dumps(tools, indent=None)
        prompt = _render_transcript(messages) + "\n\n### NOW\n"
        prompt += ('Tool budget used up: reply with {"final": ...} now, using only the results above.'
                   if tool_choice == "none" else "Reply with one JSON object (tool_calls or final).")
        reply = self._call(sys_prompt, prompt)
        env = parse_envelope(reply)
        if env is None:  # one retry with a reminder
            reply2 = self._call(sys_prompt, prompt + "\n\nYour previous reply was not a valid JSON object of the required "
                                "form. Reply again with ONLY {\"tool_calls\": [...]} or {\"final\": \"...\"}.")
            env = parse_envelope(reply2)
            if env is None:
                return {"text": reply2.strip() or reply.strip(), "tool_calls": [], "stop": "invalid_envelope",
                        "raw": None, "model": self.last_model}
        if "final" in env or tool_choice == "none":
            return {"text": env.get("final") or reply.strip(), "tool_calls": [], "stop": "end_turn", "raw": None,
                    "model": self.last_model}
        calls = [{"id": f"cli_{uuid.uuid4().hex[:10]}", **c} for c in env["tool_calls"]]
        return {"text": None, "tool_calls": calls, "stop": "tool_use", "raw": None, "model": self.last_model}


class BedrockProvider(AnthropicProvider):
    """Claude on Amazon Bedrock via the SDK's Mantle (Messages-API) client.

    Auth is the standard AWS credential chain (env vars, ~/.aws, SSO, instance role) - no key is read here.
    Model ids carry the `anthropic.` prefix. Server-side refusal fallbacks are a first-party beta, so they are off."""
    name = "bedrock"

    def __init__(self, client: Any = None, model: str | None = None, region: str | None = None, **kw):
        region = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
        model = model or os.environ.get("NETR_BEDROCK_MODEL") or "us.anthropic.claude-opus-5-5"
        if client is None:
            # Cross-region inference-profile ids ("us.", "global.", ...) are served by the InvokeModel API;
            # plain "anthropic.*" ids by the Messages-API (Mantle) endpoint. Which ids an account can call varies.
            from anthropic import AnthropicBedrock, AnthropicBedrockMantle
            if model.split(".", 1)[0] in ("us", "eu", "apac", "global", "jp", "au"):
                client = AnthropicBedrock(aws_region=region)
            else:
                client = AnthropicBedrockMantle(aws_region=region)
        super().__init__(client=client, model=model, fallbacks="off", **kw)


def get_provider(name: str | None = None):
    name = (name or os.environ.get("LLM_PROVIDER") or "anthropic").lower()
    if name == "anthropic":
        return AnthropicProvider()
    if name in ("bedrock", "aws-bedrock"):
        return BedrockProvider()
    if name in ("claude-cli", "claude_cli", "cli"):
        return ClaudeCliProvider()
    raise LLMConfigError(f"unknown LLM_PROVIDER {name!r}; use 'anthropic', 'bedrock' or 'claude-cli'")
