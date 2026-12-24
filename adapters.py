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


def read_provider(app, row, config, private):
    env = config.get("env") or {}
    opts = config.get("options") or {}
    meta = json.loads(row["meta"] or "{}")
    headers = {}
    auth = "api_key"
    models = []
    if app in ("claude", "claude-desktop"):
        fmt = meta.get("apiFormat") or "anthropic"
        url = env.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        key = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")
        if env.get("ANTHROPIC_AUTH_TOKEN"):
            auth = "bearer"
        models.append(env.get("ANTHROPIC_MODEL"))
        models += [v for k, v in env.items() if k.endswith("_MODEL") and
                   k.startswith(("ANTHROPIC_DEFAULT_", "CLAUDE_CODE_SUBAGENT"))]
        models += _extract_model_names(meta.get("claudeDesktopModelRoutes"))
        models += _extract_model_names((config.get("modelCatalog") or {}).get("models"))
        models += _extract_model_names(config.get("models"))
        if not any(isinstance(m, str) and m.strip() for m in models):
            models.append("claude-sonnet-4-6")
    elif app == "gemini":
        fmt = "gemini"
        url = env.get("GOOGLE_GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com"
        key = env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY")
        gcfg = config.get("config") if isinstance(config.get("config"), dict) else {}
        models = [env.get("GEMINI_MODEL"), gcfg.get("model"), config.get("model")]
        models += _extract_model_names(config.get("models"))
        if not any(isinstance(m, str) and m.strip() for m in models):
            models.append("gemini-2.5-flash")
    else:
        fmt = config.get("api") or config.get("kind") or config.get("npm", "").removeprefix("@ai-sdk/")
        url = opts.get("baseURL") or config.get("baseURL") or ""
        key = opts.get("apiKey")
        headers = opts.get("headers") or {}
        models = _extract_model_names(config.get("models"))
        models += _extract_model_names((config.get("modelCatalog") or {}).get("models"))
    wire = FORMATS.get(fmt)
    catalog = list(dict.fromkeys(m.strip().removesuffix("[1m]") for m in models
                                 if isinstance(m, str) and m.strip()))
    parts = urlsplit(url)
    issue = ""
    if not wire:
        issue = "暂不支持此接口协议"
    elif not isinstance(key, str) or not key.strip() or key.startswith(("{env:", "${", "PROXY_MANAGED")):
        issue = "无可用 API 密钥"
    elif parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query or parts.fragment:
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
    if wire == "gemini":
        root = base if base.endswith(("/v1beta", "/v1")) else base + "/v1beta"
        return [root + "/models/" + quote(model.removeprefix("models/"), safe="") +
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
            mid = str(item.get("id") or item.get("slug") or item.get("model") or item.get("name") or "").strip()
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
        return dict(model=model, system=instructions, max_tokens=max_tokens, stream=True,
                    messages=[dict(role="user", content=prompt)])
    if wire == "gemini":
        body = {"systemInstruction": {"parts": [{"text": instructions}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if max_tokens:
            body["generationConfig"] = {"maxOutputTokens": max_tokens}
        return body
    body = dict(model=model, stream=True, messages=[
        dict(role="system", content=instructions), dict(role="user", content=prompt)])
    if include_usage:
        body["stream_options"] = {"include_usage": True}
    return body


def gemini_chunk(obj):
    candidates = obj.get("candidates") or []
    parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
    usage = obj.get("usageMetadata") or {}
    out_usage = dict(
        input_tokens=usage.get("promptTokenCount"),
        output_tokens=usage.get("candidatesTokenCount"),
    )
    cached_tok = usage.get("cachedContentTokenCount")
    if isinstance(cached_tok, int) and not isinstance(cached_tok, bool) and cached_tok >= 0:
        out_usage["input_tokens_details"] = {"cached_tokens": cached_tok}
    thoughts = usage.get("thoughtsTokenCount")
    total_tok = usage.get("totalTokenCount")
    if isinstance(thoughts, int) and not isinstance(thoughts, bool) and thoughts > 0:
        out_usage["output_tokens_details"] = {"reasoning_tokens": thoughts}
        cand_tok = out_usage["output_tokens"]
        prompt_tok = out_usage["input_tokens"] if isinstance(out_usage["input_tokens"], int) else 0
        # Avoid double-counting when a compatible relay already folded thoughts into candidatesTokenCount.
        already_included = (
            isinstance(total_tok, int) and isinstance(cand_tok, int)
            and total_tok >= prompt_tok and (prompt_tok + cand_tok) >= total_tok
        )
        if isinstance(cand_tok, int) and not already_included:
            out_usage["output_tokens"] = cand_tok + thoughts
    return ("".join(p.get("text", "") for p in parts if not p.get("thought")),
            "".join(p.get("text", "") for p in parts if p.get("thought")),
            out_usage)
