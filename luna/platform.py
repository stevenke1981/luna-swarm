"""Direct OpenAI Responses API. Fixed origin, no automatic retries or redirects."""
import http.client
import os
import socket
import threading
import time

from . import MODEL, EFFORT
from .common import HarnessError, dumps, loads


def has_key():
    return bool(os.getenv("OPENAI_API_KEY", "").strip())


def usage_stats(response):
    usage = response.get("usage") or {}
    stats = {k: v for k, v in usage.items() if type(v) is int and v >= 0}
    for group, name in (("input_tokens_details", "cached_tokens"),
                        ("input_tokens_details", "cache_write_tokens"),
                        ("output_tokens_details", "reasoning_tokens")):
        n = (usage.get(group) or {}).get(name)
        if type(n) is int and n >= 0:
            stats[name] = n
    return stats


def parse_response(response, *, tools=False):
    if not isinstance(response, dict):
        raise HarnessError("API_PROTOCOL", "Expected a Responses object.")
    actual = response.get("model")
    if actual != MODEL and not (isinstance(actual, str) and actual.startswith(MODEL + "-")):
        raise HarnessError("MODEL_MISMATCH", "Unexpected model in Responses result.")
    if response.get("status") != "completed":
        reason = (response.get("incomplete_details") or {}).get("reason")
        if response.get("status") != "incomplete":
            raise HarnessError("API_STATUS", "Response failed or was cancelled.", {"usage": usage_stats(response)})
        raise HarnessError("INCOMPLETE", "No completed response. Check output limit and provider status.",
                           {"reason": reason if reason in ("max_output_tokens", "content_filter") else "unknown",
                            "usage": usage_stats(response)})
    messages = []
    calls = []
    for item in response.get("output") or []:
        if tools and item.get("type") == "function_call":
            calls.append({"name": item["name"], "arguments": item["arguments"], "call_id": item["call_id"]})
            continue
        if item.get("type") != "message" or item.get("role") != "assistant":
            continue
        for part in item.get("content", []):
            if part.get("type") == "refusal":
                raise HarnessError("REFUSAL", "The model declined this task.", {"usage": usage_stats(response)})
            if part.get("type") == "output_text":
                messages.append(part.get("text", ""))
    answer = "".join(messages).strip()
    if not answer and not calls:
        raise HarnessError("INCOMPLETE", "No final output text.", {"usage": usage_stats(response)})
    stats = usage_stats(response)
    result = {"answer": answer, "usage": stats, "resolved_model": actual}
    if calls:
        result["calls"] = calls
    return result


def infer(prompt, cancel, timeout, max_output_tokens=None, *, tools=None, choice="auto"):
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise HarnessError("NO_KEY", "Set OPENAI_API_KEY in the launching environment.")
    payload = {"model": MODEL, "reasoning": {"effort": EFFORT}, "store": False, "input": prompt}
    if isinstance(prompt, list) and prompt and isinstance(prompt[0].get("content"), list):
        # Workers append tool results to the same history. A one-shot lead or run
        # needs only the explicit shared boundaries, not a write of its unique tail.
        picked = choice.get("mode") if isinstance(choice, dict) else choice
        mode = "implicit" if tools and picked == "auto" else "explicit"
        payload["prompt_cache_options"] = {"mode": mode}
    if tools:
        payload.update(tools=tools, tool_choice=choice, parallel_tool_calls=False)
    if max_output_tokens is not None:
        payload["max_output_tokens"] = max_output_tokens
    if cancel.is_set():
        raise HarnessError("CANCELLED", "Cancelled before contacting OpenAI.")
    conn = http.client.HTTPSConnection("api.openai.com", timeout=timeout)
    stop = threading.Event()
    done = threading.Event()
    result = []
    deadline = time.monotonic() + timeout

    def request():
        try:
            conn.connect()
            # DNS and TLS may outlive the caller. Never submit a queued task after cancellation.
            if stop.is_set() or cancel.is_set() or time.monotonic() >= deadline:
                return
            conn.request("POST", "/v1/responses", dumps(payload).encode(),
                         {"Content-Type": "application/json", "Authorization": "Bearer " + key})
            res = conn.getresponse()
            if res.status != 200:
                hint = {401: "Check OPENAI_API_KEY.", 403: "Check project permissions.",
                        404: "Check GPT-6 Luna availability.", 429: "Check rate and usage limits."}
                raise HarnessError(f"HTTP_{res.status}", hint.get(res.status, "OpenAI request failed. No retry."))
            raw = res.read(16_000_001)
            if len(raw) > 16_000_000:
                raise HarnessError("API_PROTOCOL", "Response exceeded 16 MB.")
            result.append(parse_response(loads(raw), tools=bool(tools)))
        except HarnessError as exc:
            result.append(exc)
        except TimeoutError:
            result.append(HarnessError("TIMEOUT", "OpenAI request timed out. Usage may count."))
        except Exception:
            result.append(HarnessError("API_IO", "Check network, TLS, API key format and response schema."))
        finally:
            conn.close()
            done.set()

    threading.Thread(target=request, daemon=True).start()
    while not done.wait(0.05):
        if cancel.is_set() or time.monotonic() >= deadline:
            stop.set()
            sock = conn.sock
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            break
    if not result:
        code = "CANCELLED" if cancel.is_set() else "TIMEOUT"
        raise HarnessError(code, "OpenAI request stopped. Usage may count.")
    if isinstance(result[0], HarnessError):
        raise result[0]
    return result[0]
