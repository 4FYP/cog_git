"""
DeepSeek agentic loop — stateless, session history managed by the caller.

Receives a list of messages, calls DeepSeek with tool definitions, executes
tool calls via OdooClient, and loops until a final text answer is produced.
"""
from __future__ import annotations
import json
import logging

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

# Global session — created once, shared across ALL agent instances and requests.
# This keeps the SSL connection to DeepSeek alive so we never pay the handshake
# cost again, and the 22 KB tool payload is sent over an already-open socket.
_SESSION: requests.Session | None = None

# Last DeepSeek call (for debug): {"payload_preview": ..., "headers": ..., "response_preview": ...}
# Populated only when server debug is enabled.
_LAST_DEEPSEEK_CALL: dict | None = None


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
                 system_prompt: str, use_tools: bool = True, schema_db: str = "",
                 extra_cfg: dict = None):
        self.api_key        = api_key
        self.api_base       = api_base.rstrip("/")
        self.model          = model
        self.temperature    = temperature
        self.max_tokens     = max_tokens
        self.max_iterations = max_iterations
        self.client         = client
        self.allow_mutations = allow_mutations
        self.blocked_models = blocked_models
        self.system_prompt  = system_prompt
        self.use_tools      = use_tools
        self.schema_db      = schema_db  # db name for schema RAG lookup
        self.extra_cfg      = extra_cfg or {}  # per-user config (addons_path, github_token, …)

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

        # Build system prompt — enriched with full schema RAG context
        system_content = self.system_prompt or ""
        if self.schema_db:
            last_user = next(
                (m["content"] for m in reversed(messages)
                 if isinstance(m, dict) and m.get("role") == "user"
                 and isinstance(m.get("content"), str)),
                "",
            )
            if last_user:
                try:
                    from .schema_indexer import search_schema, schema_count, get_all_models_summary
                    total = schema_count(self.schema_db)
                    if total > 0:
                        # Primary: semantic search — top 12 most relevant models
                        hits = search_schema(last_user, self.schema_db, n=12)
                        if hits:
                            ctx = (
                                "\n\n═══════════════════════════════════════════════════════════\n"
                                f"ODOO SCHEMA CONTEXT (live database — {total} models indexed):\n"
                                "CRITICAL: Use ONLY these exact model names and field names.\n"
                                "NEVER guess a model or field — if not listed here, call odoo_get_fields first.\n"
                                "═══════════════════════════════════════════════════════════\n\n"
                            )
                            # Group hits by relevance score
                            high  = [h for h in hits if h["score"] >= 0.6]
                            medium = [h for h in hits if 0.4 <= h["score"] < 0.6]
                            low   = [h for h in hits if h["score"] < 0.4]

                            if high:
                                ctx += "── HIGHLY RELEVANT MODELS ──\n\n"
                                ctx += "\n\n---\n\n".join(h["text"] for h in high)
                            if medium:
                                ctx += "\n\n── POSSIBLY RELEVANT MODELS ──\n\n"
                                ctx += "\n\n---\n\n".join(h["text"] for h in medium)
                            if low and not high and not medium:
                                # Only show low-relevance if nothing better found
                                ctx += "\n\n---\n\n".join(h["text"] for h in low)

                            # Always append a compact model directory so DeepSeek
                            # knows ALL available models (not just the top hits)
                            summary = get_all_models_summary(self.schema_db)
                            if summary:
                                ctx += (
                                    "\n\n═══════════════════════════════════════════════════════════\n"
                                    "ALL AVAILABLE ODOO MODELS (model_name: Label):\n"
                                    "If the model you need is not in the detailed list above,\n"
                                    "call odoo_get_fields(model) to get its full field list.\n"
                                    "═══════════════════════════════════════════════════════════\n\n"
                                )
                                ctx += summary

                            system_content = system_content + ctx
                except Exception as _e:
                    _log.debug("Schema RAG inject failed: %s", _e)

        full_messages = []
        if system_content:
            full_messages.append({"role": "system", "content": system_content})
        full_messages.extend(messages)

        tool_log        = []
        iterations      = 0
        _repeat_counts: dict = {}   # tool_name → call count
        _MAX_TOOL_CALLS = 12        # hard cap on total tool calls per request

        while iterations < self.max_iterations:
            iterations += 1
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
                    extra_cfg=self.extra_cfg,
                )

                tool_log.append({
                    "tool":    fn_name,
                    "args":    fn_args,
                    "result":  result,
                    "elapsed": elapsed,
                })
                _log.debug("Tool %s → %s  (%.3fs)", fn_name,
                           str(result)[:120], elapsed)

                # ── Early ask: 6 search calls, no mutation yet ────────────────
                _search_names = {"odoo_search", "odoo_get_fields", "odoo_list_models",
                                 "search_products", "get_stock_levels", "search_partners",
                                 "search_employees", "search_invoices", "search_tasks"}
                _search_count = sum(1 for t in tool_log if t["tool"] in _search_names)
                _mut_names    = {"odoo_adjust_stock", "odoo_create", "odoo_write",
                                 "odoo_delete", "import_records"}
                _mut_count    = sum(1 for t in tool_log if t["tool"] in _mut_names)
                if _search_count >= 6 and _mut_count == 0:
                    return {
                        "content": (
                            "I've done several searches but I'm not confident I have the right "
                            "information to complete your request safely.\n\n"
                            "To help me do this correctly, could you confirm:\n"
                            "- **Exact name or reference** of the record (e.g. RM314, not just the product name)?\n"
                            "- **Exact quantity or value** to change?\n"
                            "- **Location / warehouse** if this is a stock operation?\n\n"
                            "With these details I can complete it in one step."
                        ),
                        "reasoning":       None,
                        "tool_calls_made": tool_log,
                        "iterations":      iterations,
                        "error":           "needs_clarification",
                    }

                # ── Total tool-call cap ───────────────────────────────────────
                if len(tool_log) >= _MAX_TOOL_CALLS:
                    # Check if any mutations succeeded — if yes, get final answer from DeepSeek
                    _mutation_keywords = ("adjust", "create", "write", "delete", "unlink")
                    _mutations_done = [
                        t for t in tool_log
                        if any(k in t["tool"] for k in _mutation_keywords)
                        and isinstance(t.get("result"), dict)
                        and t["result"].get("success")
                    ]
                    if _mutations_done:
                        # Ask DeepSeek to give a clean final summary (no tools)
                        try:
                            _summary_messages = full_messages + [{
                                "role": "user",
                                "content": (
                                    "The operations are done. "
                                    "Give a short 2-3 line confirmation to the user "
                                    "summarising exactly what was completed. "
                                    "No extra questions. Plain language."
                                )
                            }]
                            _final = self._call_api_no_tools(_summary_messages)
                            _final_text = (_final["choices"][0]["message"].get("content") or "").strip()
                            if _final_text:
                                return {
                                    "content":         _final_text,
                                    "reasoning":       None,
                                    "tool_calls_made": tool_log,
                                    "iterations":      iterations,
                                    "error":           None,
                                }
                        except Exception as _fe:
                            _log.debug("Final summary call failed: %s", _fe)
                    # No mutations — ask user for clarification
                    return {
                        "content": (
                            "I'm having trouble completing this automatically.\n\n"
                            "Could you help with:\n"
                            "- **Exact product name** as it appears in Odoo?\n"
                            "- **Warehouse / location name** where stock should change?\n"
                            "- **Quantity** to add or remove?\n\n"
                            "Once you confirm, I'll complete it in one step."
                        ),
                        "reasoning":       None,
                        "tool_calls_made": tool_log,
                        "iterations":      iterations,
                        "error":           "tool_call_limit",
                    }

                # ── Per-tool repeat detection ─────────────────────────────────
                _SEARCH_TOOLS = {"odoo_search", "odoo_get_fields", "odoo_list_models",
                                 "search_products", "get_stock_levels"}
                _threshold = 2 if fn_name in _SEARCH_TOOLS else 3
                _repeat_counts[fn_name] = _repeat_counts.get(fn_name, 0) + 1
                if _repeat_counts[fn_name] >= _threshold:
                    return {
                        "content": (
                            "I'm having trouble completing this automatically.\n\n"
                            "Could you help me with one of these:\n"
                            "- **Product name** as it appears in Odoo (exact spelling)?\n"
                            "- **Warehouse / location name** where stock should be adjusted?\n"
                            "- Or the **quantity to reduce** if you already know it?\n\n"
                            "Once you confirm, I'll do it in one step."
                        ),
                        "reasoning":       None,
                        "tool_calls_made": tool_log,
                        "iterations":      iterations,
                        "error":           "loop_detected",
                    }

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

        # Max iterations reached — try to get a clean final answer if work was done
        _mutation_keywords = ("adjust", "create", "write", "delete", "unlink")
        _mutations_done = [
            t for t in tool_log
            if any(k in t["tool"] for k in _mutation_keywords)
            and isinstance(t.get("result"), dict)
            and t["result"].get("success")
        ]
        if _mutations_done:
            try:
                _summary_messages = full_messages + [{
                    "role": "user",
                    "content": (
                        "The operations are done. "
                        "Give a short 2-3 line confirmation to the user "
                        "summarising exactly what was completed. "
                        "No extra questions. Plain language."
                    )
                }]
                _final = self._call_api_no_tools(_summary_messages)
                _final_text = (_final["choices"][0]["message"].get("content") or "").strip()
                if _final_text:
                    return {
                        "content":         _final_text,
                        "reasoning":       None,
                        "tool_calls_made": tool_log,
                        "iterations":      iterations,
                        "error":           None,
                    }
            except Exception as _fe:
                _log.debug("Final summary call failed: %s", _fe)
        return {
            "content": (
                "I wasn't able to complete your request fully.\n\n"
                "Please try again with more details:\n"
                "- Exact record name or ID\n"
                "- Specific quantity or value\n"
                "- Location or warehouse name"
            ),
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
            headers = {"Authorization": f"Bearer {self.api_key}",
                       "Content-Type": "application/json"}
            # Sanitize headers for logging (do not include the API key)
            safe_headers = {k: v for k, v in headers.items() if k != "Authorization"}
            try:
                _log.debug("DeepSeek request headers (sanitized): %s", safe_headers)
                # Log a preview of the messages to help compare chat vs command payloads
                preview_msgs = payload.get("messages", [])[:5]
                _log.debug("DeepSeek payload keys: %s; messages preview: %s",
                           list(payload.keys()), json.dumps(preview_msgs, ensure_ascii=False)[:2000])
                # Save a small debug copy for retrieval via the debug endpoint
                global _LAST_DEEPSEEK_CALL
                _LAST_DEEPSEEK_CALL = {
                    "payload_keys": list(payload.keys()),
                    "messages_preview": preview_msgs,
                    "sanitized_headers": safe_headers,
                    "response_preview": None,
                    "status": "sent",
                }
            except Exception:
                # best-effort logging — don't fail the request if logging breaks
                pass

            resp = _get_session().post(
                url,
                headers=headers,
                json=payload,
                timeout=(45, 300),
            )
            try:
                _log.debug("DeepSeek response status: %s", resp.status_code)
                _log.debug("DeepSeek response preview: %s", resp.text[:20000])
                # Update stored debug copy
                try:
                    _LAST_DEEPSEEK_CALL["response_preview"] = resp.text[:20000]
                    _LAST_DEEPSEEK_CALL["status_code"] = resp.status_code
                    _LAST_DEEPSEEK_CALL["status"] = "received"
                except Exception:
                    pass
            except Exception:
                pass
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

    def _call_api_no_tools(self, messages: list) -> dict:
        """Single API call without tool definitions — for final summary responses."""
        url = f"{self.api_base}/chat/completions"
        resp = _get_session().post(
            url,
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"},
            json={
                "model":       self.model,
                "messages":    messages,
                "temperature": self.temperature,
                "max_tokens":  512,
            },
            timeout=(45, 120),
        )
        resp.raise_for_status()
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
