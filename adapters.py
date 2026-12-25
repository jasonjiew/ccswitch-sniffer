"""Translate CC Switch provider records into benchmark request settings."""
import json
from urllib.parse import quote, urlsplit

APPS = {"codex": "Codex", "claude": "Claude Code", "claude-desktop": "Claude Desktop",
        "opencode": "OpenCode", "dsh": "DSH", "zcode": "ZCode", "gemini": "Gemini CLI"}

FORMATS = {
    "anthropic": "messages", "anthropic-messages": "messages",
    "openai_responses": "responses", "openai-responses": "responses",
    "openai_chat": "chat", "openai": "chat", "openai-compatible": "chat",
    "openai-completions": "chat", "gemini": "gemini", "google": "gemini",
}


def _extract_model_names(raw):
    out = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict) and isinstance(v.get("model"), str) and v["model"].strip():
                out.append(v["model"])
            elif isinstance(k, str) and k.strip():
                out.append(k)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append(item)
            elif isinstance(item, dict):
                m = item.get("model") or item.get("id") or item.get("slug") or item.get("name")
                if isinstance(m, str) and m.strip():
                    out.append(m)
    return out


def _first_nonempty_str(*vals):
    for v in vals:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def read_provider(app, row, config, private):
    config = config if isinstance(config, dict) else {}
    env = config.get("env") if isinstance(config.get("env"), dict) else {}
    opts = config.get("options") if isinstance(config.get("options"), dict) else {}
    try:
        meta = json.loads(row["meta"] or "{}")
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    model_catalog = config.get("modelCatalog") if isinstance(config.get("modelCatalog"), dict) else {}
    headers = {}
    auth = "api_key"
    models = []
    if app in ("claude", "claude-desktop"):
        fmt = meta.get("apiFormat") or "anthropic"
        url = _first_nonempty_str(env.get("ANTHROPIC_BASE_URL")) or "https://api.anthropic.com"
        auth_tok = env.get("ANTHROPIC_AUTH_TOKEN")
        if isinstance(auth_tok, str) and auth_tok.strip():
            key = auth_tok.strip()
            auth = "bearer"
        else:
            api_key = env.get("ANTHROPIC_API_KEY")
            key = api_key.strip() if isinstance(api_key, str) else ""
        models.append(env.get("ANTHROPIC_MODEL"))
        models += [v for k, v in env.items() if k.endswith("_MODEL") and
                   k.startswith(("ANTHROPIC_DEFAULT_", "CLAUDE_CODE_SUBAGENT"))]
        models += _extract_model_names(meta.get("claudeDesktopModelRoutes"))
        models += _extract_model_names(model_catalog.get("models"))
        models += _extract_model_names(config.get("models"))
        if not any(isinstance(m, str) and m.strip() for m in models):
            models.append("claude-sonnet-4-6")
    elif app == "gemini":
        fmt = "gemini"
        url = _first_nonempty_str(env.get("GOOGLE_GEMINI_BASE_URL")) or "https://generativelanguage.googleapis.com"
        key = _first_nonempty_str(env.get("GEMINI_API_KEY"), env.get("GOOGLE_API_KEY"))
        gcfg = config.get("config") if isinstance(config.get("config"), dict) else {}
        models = [env.get("GEMINI_MODEL"), gcfg.get("model"), config.get("model")]
        models += _extract_model_names(config.get("models"))
        if not any(isinstance(m, str) and m.strip() for m in models):
            models.append("gemini-2.5-flash")
    else:
        raw_npm = config.get("npm")
        fmt = config.get("api") or config.get("kind") or (
            raw_npm.removeprefix("@ai-sdk/") if isinstance(raw_npm, str) else ""
        )
        url = _first_nonempty_str(opts.get("baseURL"), config.get("baseURL"))
        raw_key = opts.get("apiKey")
        key = raw_key.strip() if isinstance(raw_key, str) else ""
        raw_headers = opts.get("headers")
        headers = raw_headers if isinstance(raw_headers, dict) else {}
        models = _extract_model_names(config.get("models"))
        models += _extract_model_names(model_catalog.get("models"))
    wire = FORMATS.get(fmt.strip().lower()) if isinstance(fmt, str) else None
    catalog = list(dict.fromkeys(m.strip().removesuffix("[1m]") for m in models
                                 if isinstance(m, str) and m.strip()))
    bad_url = False
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        parts = None
        bad_url = True
    issue = ""
    if not wire:
        issue = "暂不支持此接口协议"
    elif not key or key.startswith(("{env:", "${", "PROXY_MANAGED")):
        issue = "无可用 API 密钥"
    elif bad_url or parts is None or parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query or parts.fragment:
        issue = "请检查接口地址"
        url = ""
    elif not catalog:
        issue = "未配置模型"
    item = dict(id=row["id"], name=row["name"], is_current=bool(row["is_current"]),
                category=row["category"] or "custom", base_url=url if not issue else "",
                wire_api=wire, default_model=next(iter(catalog), ""), catalog_models=catalog,
                reasoning_effort="", has_credential=not issue, auth_type=auth,
                unavailable=issue, custom_header_keys=list(headers))
    if private:
        item["_secrets"] = {"api_key": key, "http_headers": headers}
    return item


def endpoints(base, wire, model):
    base = (base or "").rstrip("/")
    if wire == "gemini":
        root = base if base.endswith(("/v1beta", "/v1")) else base + "/v1beta"
        return [root + "/models/" + quote((model or "").removeprefix("models/"), safe="") +
                ":streamGenerateContent?alt=sse"]
    suffix = "/messages" if wire == "messages" else "/chat/completions"
    if base.endswith(suffix):
        return [base]
    if base.endswith("/v1"):
        return [base + suffix]
    return [base + "/v1" + suffix, base + suffix]


def models_endpoints(base, wire):
    base = (base or "").rstrip("/")
    if not base:
        return []
    if wire == "gemini":
        root = base if base.endswith(("/v1beta", "/v1")) else base + "/v1beta"
        return [root + "/models"]
    for tail in ("/responses", "/chat/completions", "/messages"):
        if base.endswith(tail):
            base = base[:-len(tail)].rstrip("/")
            break
    if base.endswith("/v1"):
        return [base + "/models"]
    return [base + "/v1/models", base + "/models"]


def parse_models_response(data, wire):
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        raw = data.get("data") if isinstance(data.get("data"), list) else data.get("models")
    else:
        raw = None
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            if wire == "gemini":
                methods = item.get("supportedGenerationMethods")
                if isinstance(methods, list) and methods and not any(
                    m in ("generateContent", "streamGenerateContent") for m in methods
                ):
                    continue
            raw_mid = item.get("id") or item.get("slug") or item.get("model") or item.get("name")
            mid = raw_mid.strip() if isinstance(raw_mid, str) else ""
        else:
            continue
        if wire == "gemini":
            mid = mid.removeprefix("models/")
        if not mid or mid in ("codex-auto-review", "gpt-reserve"):
            continue
        if mid not in out:
            out.append(mid)
    return out


def payload_for(wire, model, instructions, prompt, max_tokens=4096, include_usage=True):
    if wire == "messages":
        body = dict(model=model, max_tokens=max_tokens, stream=True,
                    messages=[dict(role="user", content=prompt)])
        if instructions:
            body["system"] = instructions
        return body
    if wire == "gemini":
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if instructions:
            body["systemInstruction"] = {"parts": [{"text": instructions}]}
        if max_tokens:
            body["generationConfig"] = {"maxOutputTokens": max_tokens}
        return body
    msgs = []
    if instructions:
        msgs.append(dict(role="system", content=instructions))
    msgs.append(dict(role="user", content=prompt))
    body = dict(model=model, stream=True, messages=msgs)
    if include_usage:
        body["stream_options"] = {"include_usage": True}
    return body


def _is_real_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def gemini_chunk(obj):
    if not isinstance(obj, dict):
        return ("", "", dict(input_tokens=None, output_tokens=None))
    candidates = obj.get("candidates") if isinstance(obj.get("candidates"), list) else []
    first = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    usage = obj.get("usageMetadata") if isinstance(obj.get("usageMetadata"), dict) else {}
    out_usage = dict(
        input_tokens=usage.get("promptTokenCount") if _is_real_int(usage.get("promptTokenCount")) else None,
        output_tokens=usage.get("candidatesTokenCount") if _is_real_int(usage.get("candidatesTokenCount")) else None,
    )
    cached_tok = usage.get("cachedContentTokenCount")
    if _is_real_int(cached_tok) and cached_tok >= 0:
        out_usage["input_tokens_details"] = {"cached_tokens": cached_tok}
    thoughts = usage.get("thoughtsTokenCount")
    total_tok = usage.get("totalTokenCount")
    if _is_real_int(thoughts) and thoughts > 0:
        out_usage["output_tokens_details"] = {"reasoning_tokens": thoughts}
        cand_tok = out_usage["output_tokens"]
        prompt_tok = out_usage["input_tokens"] if _is_real_int(out_usage["input_tokens"]) else 0
        # Avoid double-counting when a compatible relay already folded thoughts into candidatesTokenCount.
        already_included = (
            _is_real_int(total_tok) and _is_real_int(cand_tok)
            and total_tok >= prompt_tok and (prompt_tok + cand_tok) >= total_tok
        )
        if cand_tok is None:
            if not (_is_real_int(total_tok) and total_tok == prompt_tok):
                out_usage["output_tokens"] = thoughts
        elif not already_included:
            out_usage["output_tokens"] = cand_tok + thoughts
    text_out = "".join(p["text"] for p in parts if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str))
    thought_out = "".join(p["text"] for p in parts if isinstance(p, dict) and p.get("thought") and isinstance(p.get("text"), str))
    return (text_out, thought_out, out_usage)
