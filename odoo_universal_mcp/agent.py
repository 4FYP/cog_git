"""
DeepSeek agentic loop — stateless, session history managed by the caller.

Receives a list of messages, calls DeepSeek with tool definitions, executes
tool calls via OdooClient, and loops until a final text answer is produced.
"""
import json
import logging
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .tools import TOOL_DEFINITIONS, execute_tool

_log = logging.getLogger(__name__)

# Max messages kept in history (excludes system prompt).
_MAX_HISTORY = 20

# Max characters for a single tool result stored in history.
# ~4 chars ≈ 1 token; 8000 chars ≈ 2000 tokens — keeps one result well inside limits.
_MAX_TOOL_RESULT_CHARS = 8_000

# Wall-clock time limit for the entire agentic loop (seconds).
# Prevents runaway loops from keeping a browser request open indefinitely.
_MAX_WALL_SECONDS = 480  # 8 minutes

# Global session — created once, shared across ALL agent instances and requests.
# This keeps the SSL connection to DeepSeek alive so we never pay the handshake
# cost again, and the 22 KB tool payload is sent over an already-open socket.
_SESSION: requests.Session | None = None


def _get_session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        retry = Retry(
            total=5,
            connect=3,          # retry connection-level failures (ProtocolError)
            read=3,
            backoff_factor=2,   # 2s, 4s, 8s …
            status_forcelist=[429, 502, 503, 504],
            allowed_methods=["POST"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=2,
            pool_maxsize=4,
        )
        s = requests.Session()
        s.mount("https://", adapter)
        s.mount("http://",  adapter)
        _SESSION = s
        _log.info("DeepSeek HTTP session created (singleton)")
    return _SESSION


class DeepSeekAgent:
    def __init__(self, api_key: str, api_base: str, model: str,
                 temperature: float, max_tokens: int, max_iterations: int,
                 client, allow_mutations: bool, blocked_models: list,
                 system_prompt: str, use_tools: bool = True):
        self.api_key         = api_key
        self.api_base        = api_base.rstrip("/")
        self.model           = model
        self.temperature     = temperature
        self.max_tokens      = max_tokens
        self.max_iterations  = max_iterations
        self.client          = client
        self.allow_mutations = allow_mutations
        self.blocked_models  = blocked_models
        self.system_prompt   = system_prompt
        self.use_tools       = use_tools

    def chat(self, messages: list) -> dict:
        """
        Run the agentic loop.

        Args:
            messages: Full message history including the new user message.
                      Each item: {"role": "user"|"assistant"|"tool", "content": ..., ...}

        Returns:
            {
                "content":        str,       # final assistant text
                "reasoning":      str|None,  # R1 chain-of-thought if available
                "tool_calls_made": list,     # log of all tool calls
                "iterations":     int,
                "error":          str|None,
            }
        """
        # Truncate history to keep payload manageable; always keep system prompt.
        if len(messages) > _MAX_HISTORY:
            messages = messages[-_MAX_HISTORY:]

        full_messages = []
        if self.system_prompt:
            full_messages.append({"role": "system", "content": self.system_prompt})
        full_messages.extend(messages)

        tool_log   = []
        iterations = 0
        deadline   = time.time() + _MAX_WALL_SECONDS

        while iterations < self.max_iterations:
            iterations += 1
            if time.time() > deadline:
                return {
                    "content": (
                        f"⏱ Request timed out after {_MAX_WALL_SECONDS // 60} minutes "
                        f"({iterations - 1} iterations completed). "
                        "The task is too complex for a single request. "
                        "Try breaking it into smaller steps."
                    ),
                    "reasoning": None,
                    "tool_calls_made": tool_log,
                    "iterations": iterations,
                    "error": "timeout",
                }
            raw    = self._call_api(full_messages)
            choice = raw["choices"][0]
            msg    = choice["message"]

            reasoning   = msg.get("reasoning_content")
            tool_calls  = msg.get("tool_calls") or []

            if not tool_calls:
                content = msg.get("content") or ""
                return {
                    "content": content,
                    "reasoning": reasoning,
                    "tool_calls_made": tool_log,
                    "iterations": iterations,
                    "error": None,
                }

            # Append assistant's tool-call message
            assistant_msg = {"role": "assistant", "tool_calls": tool_calls}
            if msg.get("content"):
                assistant_msg["content"] = msg["content"]
            full_messages.append(assistant_msg)

            # Execute each tool and append results
            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                try:
                    fn_args = json.loads(tc["function"].get("arguments", "{}"))
                except json.JSONDecodeError:
                    fn_args = {}

                result, elapsed = execute_tool(
                    fn_name, fn_args, self.client,
                    allow_mutations=self.allow_mutations,
                    blocked_models=self.blocked_models,
                )

                tool_log.append({
                    "tool":    fn_name,
                    "args":    fn_args,
                    "result":  result,
                    "elapsed": elapsed,
                })
                _log.debug("Tool %s → %s  (%.3fs)", fn_name,
                           str(result)[:120], elapsed)

                tool_content = json.dumps(result, default=str)
                if len(tool_content) > _MAX_TOOL_RESULT_CHARS:
                    tool_content = (
                        tool_content[:_MAX_TOOL_RESULT_CHARS]
                        + f"\n... [truncated — {len(tool_content)} chars total, "
                        f"showing first {_MAX_TOOL_RESULT_CHARS}]"
                    )
                full_messages.append({
                    "role":         "tool",
                    "tool_call_id": tc["id"],
                    "content":      tool_content,
                })

        return {
            "content":         "Maximum iterations reached. Please refine your request.",
            "reasoning":       None,
            "tool_calls_made": tool_log,
            "iterations":      iterations,
            "error":           "max_iterations_exceeded",
        }

    def _call_api(self, messages: list) -> dict:
        global _SESSION
        url = f"{self.api_base}/chat/completions"
        payload = {
            "model":       self.model,
            "messages":    messages,
            "temperature": self.temperature,
            "max_tokens":  self.max_tokens,
        }
        if self.use_tools:
            payload["tools"]       = TOOL_DEFINITIONS
            payload["tool_choice"] = "auto"
        try:
            # (connect_timeout, read_timeout) — global session keeps SSL alive
            resp = _get_session().post(
                url,
                headers={"Authorization": f"Bearer {self.api_key}",
                         "Content-Type": "application/json"},
                json=payload,
                timeout=(45, 300),
            )
        except Exception as e:
            # Drop the stale session so the next request gets a fresh connection
            _SESSION = None
            _log.warning("DeepSeek connection failed, session reset: %s", e)
            raise RuntimeError(
                "DeepSeek API is temporarily unreachable. "
                "This is usually a brief network issue — please try again in a few seconds."
            ) from e
        if not resp.ok:
            err = resp.json().get("error", {}) if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.status_code == 400 and "maximum context length" in err.get("message", ""):
                raise RuntimeError(
                    "The conversation history is too long for DeepSeek to process. "
                    "Please start a new session (click 'New session') and try again."
                )
            raise RuntimeError(
                f"DeepSeek API error {resp.status_code}: {resp.text[:300]}"
            )
        return resp.json()

    def test_connection(self) -> dict:
        resp = _get_session().post(
            f"{self.api_base}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"},
            json={"model": self.model,
                  "messages": [{"role": "user", "content": "ping"}],
                  "max_tokens": 5},
            timeout=(10, 30),
        )
        resp.raise_for_status()
        return {"status": "ok", "model": self.model}
