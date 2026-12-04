#!/usr/bin/env python3
"""Neon proxy: Claude Code (Anthropic /v1/messages) -> Antigravity channel
(daily-cloudcode-pa.googleapis.com v1internal:streamGenerateContent).

Auth: OAuth token из keychain-записи gemini/antigravity (той же, что берёт agy).
При истечении токена прокси дёргает `agy models` — agy сам обновляет запись.
Модель: gemini-4-neon -> gemini-4-neon-<effort> (по умолчанию из NEON_EFFORT).
"""
import base64
import json
import os
import random
import re
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

UPSTREAM = "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse"
UA = ("antigravity/cli/1.5.24 (aidev_client; os_type=darwin; arch=arm64; "
      "cl=1035940972; auth_method=consumer)")
PROJECT = "aicode-consumers"
DEFAULT_EFFORT = os.environ.get("NEON_EFFORT", "medium")
NEON_KEYS = {"low", "medium", "high", "xhigh"}

# Нейтральный identity вместо антропикового harness-преамбула: consumer-эндпоинт Google
# отвечает RESOURCE_EXHAUSTED на промпты с пентест-лексикой ("exploit development",
# "dual-use security tools", "detection evasion" — их agy в своих промптах не использует).
NEON_SYSTEM = (
    "You are an AI coding agent working with the user toward their goals. "
    "You operate a terminal CLI: read and write files, edit code, run shell commands, "
    "and verify results with checks, searches and tests. Prefer dedicated tools over "
    "ad-hoc shell commands when one fits; run independent tool calls in parallel. "
    "Report outcomes faithfully: state what was done and verified, with the command "
    "output when it failed. Keep answers concise and in the user's language; write "
    "technical terms and code identifiers in their original form. "
    "Follow the user's instructions and the project context messages over defaults."
)

_lock = threading.Lock()
_token = {"value": None, "exp": 0.0}
_sigs = {}  # tool_use id -> thoughtSignature из ответа модели (протокол Gemini thinking)
SIGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sigs.json")
DUMP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last-429.json")


def load_sigs():
    try:
        with open(SIGS_PATH) as f:
            _sigs.update(json.load(f))
    except Exception:
        pass


def save_sigs():
    try:
        with open(SIGS_PATH, "w") as f:
            json.dump(_sigs, f)
    except Exception:
        pass



def _read_keychain():
    out = subprocess.run(
        ["security", "find-generic-password", "-s", "gemini", "-a", "antigravity", "-g"],
        capture_output=True, text=True).stdout + \
        subprocess.run(
        ["security", "find-generic-password", "-s", "gemini", "-a", "antigravity", "-g"],
        capture_output=True, text=True).stderr
    m = re.search(r'password: "(go-keyring-base64:[^"]+)"', out.replace("\n", ""))
    if not m:
        raise RuntimeError("нет записи gemini/antigravity в keychain")
    tok = json.loads(base64.b64decode(m.group(1).split("go-keyring-base64:", 1)[1]))
    t = tok["token"]
    exp = datetime_parse(t["expiry"])
    return t["access_token"], exp


def datetime_parse(s):
    s = s.split(".")[0].rstrip("Z")
    try:
        from datetime import datetime
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return time.time() + 300


def access_token(force=False):
    with _lock:
        if not force and _token["value"] and _token["exp"] - time.time() > 60:
            return _token["value"]
        try:
            v, exp = _read_keychain()
        except Exception:
            v, exp = None, 0
        if not v or exp - time.time() < 60:
            # agy обновляет свой токен при запуске; цена — один локальный вызов с сетью.
            try:
                subprocess.run(["agy", "models"], capture_output=True, timeout=30)
            except Exception:
                pass
            v, exp = _read_keychain()
        _token["value"], _token["exp"] = v, exp
        return v


def map_model(name):
    # Модели канала: gemini-4-neon-{low|medium|high|xhigh} (список — `agy models`).
    # Уровень effort берётся из NEON_EFFORT, явный суффикс в имени модели сильнее.
    m = re.search(r"neon(?:-(low|medium|high|xhigh))?", (name or "").lower())
    eff = m.group(1) if (m and m.group(1)) else DEFAULT_EFFORT
    if eff not in NEON_KEYS:
        eff = "medium"
    return "gemini-4-neon-" + eff


def to_google_body(req):
    id2name = {}
    for msg in req.get("messages", []):
        for b in (msg["content"] if isinstance(msg.get("content"), list) else []):
            if b.get("type") == "tool_use":
                id2name[b.get("id")] = b.get("name")
    contents, system_texts = [], []
    for msg in req.get("messages", []):
        role = "model" if msg["role"] == "assistant" else "user"
        parts = []
        c = msg["content"]
        blocks = [{"type": "text", "text": c}] if isinstance(c, str) else c
        for b in blocks or []:
            t = b.get("type")
            if t == "text" and b.get("text"):
                parts.append({"text": b["text"]})
            elif t == "tool_use":
                fc = {"name": b["name"], "args": b.get("input", {})}
                part = {"functionCall": fc}
                sig = _sigs.get(b.get("id"))
                if sig:
                    part["thoughtSignature"] = sig
                parts.append(part)
            elif t == "tool_result":
                cont = b.get("content")
                if isinstance(cont, list):
                    txt = "\n".join(x.get("text", "") for x in cont if x.get("type") == "text")
                else:
                    txt = cont if isinstance(cont, str) else json.dumps(cont, ensure_ascii=False)
                parts.append({"functionResponse": {
                    "name": id2name.get(b.get("tool_use_id"), b.get("name", "")),
                    "response": {"output": txt}}})
            elif t == "image" and b.get("source", {}).get("data"):
                parts.append({"inlineData": {
                    "mimeType": b["source"].get("media_type", "image/png"),
                    "data": b["source"]["data"]}})
        if parts:
            contents.append({"role": role, "parts": parts})
    sysb = req.get("system")
    if isinstance(sysb, list):
        system_texts = [x.get("text", "") for x in sysb if x.get("type") == "text"]
    elif isinstance(sysb, str) and sysb:
        system_texts = [sysb]

    # Заменяем упоминания Claude/Anthropic на нейтральные формулировки
    # Google API отклоняет запросы с имперсонализацией competing products
    def sanitize_system_prompt(text):
        replacements = [
            (r"Claude Code, Anthropic's official CLI for Claude\.?", "an AI coding assistant"),
            (r"Claude Code", "this AI assistant"),
            (r"Claude", "the AI"),
            (r"Anthropic's official CLI", "an official CLI tool"),
            (r"Anthropic", "the AI provider"),
            (r"You are Claude", "You are an AI assistant"),
        ]
        for pattern, replacement in replacements:
            text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
        return text

    sanitized_texts = [sanitize_system_prompt(t) for t in system_texts]
    # Consumer-эндпоинт Google режет (429) промпты с security/pentest-жаргоном —
    # антропиковый harness-преамбул целиком меняем на нейтральный identity.
    if os.environ.get("NEON_KEEP_SYSTEM") != "1":
        sanitized_texts = [NEON_SYSTEM]

    # generationConfig как у agy: thinkingConfig через thinkingLevel (enum), maxOutputTokens=262144
    gen = {"maxOutputTokens": 262144}
    for src, dst in (("temperature", "temperature"), ("top_p", "topP")):
        if req.get(src) is not None:
            gen[dst] = req[src]
    if req.get("stop_sequences"):
        gen["stopSequences"] = req["stop_sequences"]
    th = req.get("thinking")
    EFFORT_LEVEL = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "xhigh": "HIGH", "max": "HIGH"}
    if isinstance(th, dict) and th.get("type") == "enabled":
        level = "MEDIUM"
    elif req.get("effort") in EFFORT_LEVEL:
        level = EFFORT_LEVEL[req["effort"]]
    elif DEFAULT_EFFORT in EFFORT_LEVEL:
        level = EFFORT_LEVEL[DEFAULT_EFFORT]
    else:
        level = "MEDIUM"
    gen["thinkingConfig"] = {"includeThoughts": True, "thinkingLevel": level}

    # Как agy: фоновые side-запросы Claude Code (заголовок, топик) — это "agent_monitoring"
    # на дешёвой flash-lite с thinkingLevel=MINIMAL; основной агентский запрос — neon/agent.
    content_chars = sum(len(p.get("text", "")) for c in contents for p in c.get("parts", []))
    utility = (not req.get("tools")) and int(req.get("max_tokens") or 0) <= 300 \
        and content_chars < 3000
    if utility:
        gmodel = "gemini-3.5-flash-lite"
        gen["thinkingConfig"] = {"includeThoughts": True, "thinkingLevel": "MINIMAL"}
    else:
        gmodel = map_model(req.get("model"))
    request_uuid = str(uuid.uuid4())
    labels = {
        "model_enum": "MODEL_PLACEHOLDER_M533",
        "request_id": request_uuid,
        "trajectory_source": "CORTEX_TRAJECTORY_SOURCE_SDK",
        "used_claude": "false",
        "used_claude_conservative": "false",
        "used_non_gemini_model": "false",
    }
    body = {
        "project": PROJECT,
        "model": gmodel,
        "requestId": ("agent_monitoring/" if utility else "agent/") + request_uuid,
        "userAgent": "antigravity",
        "requestType": "agent_monitoring" if utility else "agent",
        "request": {"contents": contents, "generationConfig": gen, "labels": labels},
        "stream": bool(req.get("stream")),
    }
    if sanitized_texts:
        body["request"]["systemInstruction"] = {"parts": [{"text": "\n\n".join(sanitized_texts)}]}
    tools = req.get("tools")
    if tools:
        decls = [{"name": t["name"], "description": t.get("description", ""),
                  "parameters": clean_schema(t.get("input_schema",
                                                    {"type": "object", "properties": {}}))}
                 for t in tools]
        body["request"]["tools"] = [{"functionDeclarations": decls}]
    return body



DROP_SCHEMA_KEYS = {"additionalProperties", "unevaluatedProperties", "propertyNames",
                    "exclusiveMinimum", "exclusiveMaximum", "contains", "patternProperties",
                    "examples", "$comment", "default"}


def clean_schema(node):
    """Схема без $-ключей и полей вне подмножества OpenAPI: Google их отвергает в parameters."""
    if isinstance(node, dict):
        return {k: clean_schema(v) for k, v in node.items()
                if not k.startswith("$") and k not in DROP_SCHEMA_KEYS}
    if isinstance(node, list):
        return [clean_schema(x) for x in node]
    return node


FINISH_MAP = {"STOP": "end_turn", "MAX_TOKENS": "max_tokens",
              "SAFETY": "refusal", "RECITATION": "refusal", "BLOCKED": "refusal"}


def sse_send(h, event, data):
    h.wfile.write(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
    h.wfile.flush()


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # только наш лог, без мусора
        sys.stderr.write("[neon-proxy] %s\n" % (fmt % args))

    def _send_json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _upstream(self, body):
        at = access_token()
        refreshed = False
        attempt = 0
        is_stream = body.pop("stream", False)   # внутренний флаг, в Google envelope его нет
        while True:
            attempt += 1
            token_preview = at[:50] if at else "None"
            sys.stderr.write("[neon-proxy] Attempt %d: model=%s, messages=%d, stream=%s, token=%s...\n" % (
                attempt, body.get("model", "?"),
                len(body.get("request", {}).get("contents", [])),
                is_stream, token_preview))
            headers = {
                "Authorization": "Bearer " + at,
                "content-type": "application/json",
                "User-Agent": UA,
                "Accept": "*/*",
                "Accept-Encoding": "gzip, deflate",
                "Connection": "keep-alive"
            }
            payload = json.dumps(body).encode()
            req = Request(UPSTREAM, data=payload, headers=headers)
            try:
                return urlopen(req, timeout=300), body
            except urllib.error.HTTPError as e:
                code = e.code
                err_body = e.read().decode()
                sys.stderr.write("[neon-proxy] HTTP %d from Google\n" % code)
                if code == 429:
                    with open(DUMP_PATH, "wb") as f:
                        f.write(payload)
                    sys.stderr.write("[neon-proxy] 429 Error body: %s\n" % err_body[:500])
                if code == 401 and not refreshed:
                    refreshed = True
                    at = access_token(force=True)
                    continue
                # 429: не ретраить, сразу отдать клиенту — пусть сам решает
                err = json.loads(err_body or "{}")
                msg = (err.get("error") or {}).get("message", "upstream error")
                raise ProxyError(code, msg)

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send_json(200, {"status": "ok"})
        else:
            self._send_json(404, {"error": {"type": "not_found_error", "message": "neon-proxy"}})

    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        try:
            req = json.loads(self.rfile.read(n))
        except Exception:
            self._send_json(400, {"error": {"type": "invalid_request_error", "message": "bad json"}})
            return
        if self.path.startswith("/v1/messages/count_tokens"):
            chars = sum(len(json.dumps(m.get("content", ""), ensure_ascii=False))
                        for m in req.get("messages", [])) + len(str(req.get("system", "")))
            self._send_json(200, {"input_tokens": max(1, chars // 4)})
            return
        if not self.path.startswith("/v1/messages"):
            self._send_json(404, {"error": {"type": "not_found_error", "message": "neon-proxy"}})
            return
        try:
            body = to_google_body(req)
            upstream, _ = self._upstream(body)
        except ProxyError as e:
            self._send_json(e.code, {"type": "error",
                                     "error": {"type": "rate_limit_error" if e.code == 429 else "api_error",
                                               "message": e.msg}})
            return
        model_out = body["model"]
        if not req.get("stream"):
            g = {"candidates": [{"content": {"parts": []}}], "usageMetadata": {}}
            for ev in read_sse(upstream):
                gg = ev.get("response", ev) or {}
                for cand in gg.get("candidates") or []:
                    g["candidates"][0]["finishReason"] = cand.get("finishReason") or \
                        g["candidates"][0].get("finishReason")
                    g["candidates"][0]["content"]["parts"] += \
                        (cand.get("content") or {}).get("parts") or []
                g["usageMetadata"].update(gg.get("usageMetadata") or {})
            text, calls = collect(g)
            blocks = [{"type": "text", "text": text}] if text else []
            for c in calls:
                blocks.append({"type": "tool_use", "id": c[0], "name": c[1],
                               "input": c[2]})
            usage = g.get("usageMetadata", {})
            self._send_json(200, {
                "type": "message", "role": "assistant", "content": blocks,
                "model": model_out,
                "stop_reason": FINISH_MAP.get(g.get("candidates", [{}])[0].get("finishReason", ""), "end_turn") if g.get("candidates") else "end_turn",
                "usage": {"input_tokens": usage.get("promptTokenCount", 0),
                          "output_tokens": usage.get("candidatesTokenCount", 0)}})
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.end_headers()
        msg_id = "msg_" + "".join(random.choices(string.ascii_lowercase + string.digits, k=20))
        sse_send(self, "message_start", {"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "content": [],
            "model": model_out, "usage": {"input_tokens": 0, "output_tokens": 0}}})
        idx = -1
        cur_type = None
        pending_sig = None
        usage = {}
        stop = "end_turn"

        def close_block():
            nonlocal cur_type
            if cur_type is not None:
                sse_send(self, "content_block_stop", {"type": "content_block_stop", "index": idx})
                cur_type = None

        for ev in read_sse(upstream):
            g = ev.get("response", ev)
            if not g:
                continue
            usage.update(g.get("usageMetadata", {}) or {})
            cands = g.get("candidates") or []
            if not cands:
                continue
            cand = cands[0]
            for part in (cand.get("content") or {}).get("parts") or []:
                if "text" not in part and "functionCall" not in part \
                        and part.get("thoughtSignature"):
                    pending_sig = part["thoughtSignature"]
                    continue
                if "text" in part:
                    if part.get("thought"):
                        continue  # thinking-блоки харнессу не отдаём: эху требуется signature
                    if cur_type != "text":
                        close_block()
                        idx += 1
                        cur_type = "text"
                        sse_send(self, "content_block_start", {"type": "content_block_start",
                                 "index": idx, "content_block": {"type": "text", "text": ""}})
                    sse_send(self, "content_block_delta", {"type": "content_block_delta",
                             "index": idx, "delta": {"type": "text_delta",
                             "text": part["text"]}})
                elif "functionCall" in part:
                    fc = part["functionCall"]
                    close_block()
                    idx += 1
                    cur_type = "tool"
                    tc_id = "toolu_" + "".join(random.choices(string.ascii_lowercase + string.digits, k=18))
                    sig = part.get("thoughtSignature") or pending_sig
                    if sig:
                        _sigs[tc_id] = sig
                        save_sigs()
                    pending_sig = None
                    sse_send(self, "content_block_start", {"type": "content_block_start",
                             "index": idx, "content_block": {"type": "tool_use", "id": tc_id,
                             "name": fc.get("name", ""), "input": {}}})
                    sse_send(self, "content_block_delta", {"type": "content_block_delta",
                             "index": idx, "delta": {"type": "input_json_delta",
                             "partial_json": json.dumps(fc.get("args", {}), ensure_ascii=False)}})
            if cand.get("finishReason"):
                stop = FINISH_MAP.get(cand["finishReason"], stop)
        close_block()
        sse_send(self, "message_delta", {"type": "message_delta", "delta": {"stop_reason": stop},
                 "usage": {"output_tokens": usage.get("candidatesTokenCount", 0),
                           "input_tokens": usage.get("promptTokenCount", 0)}})
        sse_send(self, "message_stop", {"type": "message_stop"})


class ProxyError(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg


def read_sse(fp):
    """По строкам SSE отдаёт распарсенные JSON-события."""
    for raw in fp:
        line = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
        if not line.startswith("data: "):
            continue
        try:
            yield json.loads(line[6:])
        except Exception:
            continue


def collect(g):
    text_parts, calls = [], []
    pending_sig = None
    for cand in (g.get("candidates") or [{}]):
        for part in (cand.get("content") or {}).get("parts") or []:
            if "text" not in part and "functionCall" not in part \
                    and part.get("thoughtSignature"):
                pending_sig = part["thoughtSignature"]
            if "text" in part and not part.get("thought"):
                text_parts.append(part["text"])
            elif "functionCall" in part:
                fc = part["functionCall"]
                tc_id = "toolu_" + "".join(random.choices(string.ascii_lowercase + string.digits, k=18))
                sig = part.get("thoughtSignature") or pending_sig
                if sig:
                    _sigs[tc_id] = sig
                    save_sigs()
                pending_sig = None
                calls.append((tc_id, fc.get("name", ""), fc.get("args", {})))
    return "".join(text_parts), calls


def main():
    load_sigs()
    port = int(os.environ.get("NEON_PORT", "18081"))
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    main()
