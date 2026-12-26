#!/usr/bin/env python3
"""
Codex Provider Benchmark & Fingerprint Comparison Server
Reads CC Switch providers live (read-only) from ~/.cc-switch/cc-switch.db
and merges fresher OAuth tokens from ~/.codex/auth.json when applicable.
"""

from __future__ import annotations

import adapters
import svg_motion
import copy
import errno
import hashlib
import html
import json
import math
import os
import random
import re
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HOST = "127.0.0.1"
PORT = int((os.environ.get("CODEX_BENCH_PORT") or "18923").strip())
IS_FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
_LEGACY_DATA_DIR = Path.home() / ".codex-benchmark"
_NEW_DATA_DIR = Path.home() / ".ccswitch-sniffer"
DATA_DIR = (_NEW_DATA_DIR if (_NEW_DATA_DIR.exists() or not _LEGACY_DATA_DIR.exists()) else _LEGACY_DATA_DIR) if IS_FROZEN else Path(__file__).resolve().parent
BASE_DIR = DATA_DIR
INDEX_HTML = RESOURCE_DIR / "index.html"
BUNDLED_MODELTRACE_DIR = RESOURCE_DIR / "modeltrace"
MODELTRACE_DIR = DATA_DIR / "modeltrace"
MODELTRACE_BANK = MODELTRACE_DIR / "unified_bank.json"
MODELTRACE_CORE = MODELTRACE_DIR / "fingerprint-core.js"
CUSTOM_BANK_PATH = MODELTRACE_DIR / "custom_bank.json"
PROVIDER_MODELS_CACHE = DATA_DIR / "provider_models_cache.json"
APP_CONFIG_PATH = DATA_DIR / "app_config.json"
_PROVIDER_MODELS_LOCK = threading.Lock()
_APP_CONFIG_LOCK = threading.RLock()
_CUSTOM_BANK_LOCK = threading.Lock()
_MODELTRACE_LOCK = threading.RLock()
_FILE_REPLACE_LOCK = threading.Lock()
_MODELTRACE_META_CACHE: tuple[tuple, dict[str, Any]] | None = None
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MODELTRACE_REPO = "xqy2006/ModelTrace"
MODELTRACE_RAW_BASE = f"https://raw.githubusercontent.com/{MODELTRACE_REPO}/main"
CC_SWITCH_DB = Path.home() / ".cc-switch" / "cc-switch.db"
CODEX_AUTH_JSON = Path.home() / ".codex" / "auth.json"
CODEX_VERSION_JSON = Path.home() / ".codex" / "version.json"
CODEX_MODELS_CACHE = Path.home() / ".codex" / "models_cache.json"

# Diagnostic HTTP headers to capture for protocol fingerprinting
FINGERPRINT_HEADERS = (
    "server",
    "cf-ray",
    "cf-cache-status",
    "x-request-id",
    "request-id",
    "openai-processing-ms",
    "openai-organization",
    "openai-version",
    "openai-project",
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-limit-tokens",
    "x-ratelimit-remaining-tokens",
    "x-envoy-upstream-service-time",
    "via",
    "x-powered-by",
    "x-oneapi-request-id",
    "x-newapi-request-id",
    "x-api-type",
    "x-upstream",
    "x-cache",
    "content-type",
    "alt-svc",
    "date",
)

PROBES: dict[str, dict[str, Any]] = {
    "modeltrace_v6": {
        "id": "modeltrace_v6",
        "name": "🎯 ModelTrace 公开指纹库归因 (23模型·官方Codex基准)",
        "description": "集成开源 ModelTrace (xqy2006/ModelTrace, MIT) v6 开集归因引擎：随机生成 308~342 个 [1,355] 整数挑战，同时测延迟/TPS 并对比官方 Codex/Claude 23 个模型基准库，支持 1~3 轮联合归因与防调包检测。",
        "instructions": "",
        "prompt": "__DYNAMIC_MODELTRACE__",
    },
    "fingerprint_std": {
        "id": "fingerprint_std",
        "name": "标准延迟 + 指纹探针 (推荐)",
        "description": "兼顾首字/TPS 测速与模型指纹比对：包含精确计算、字符串反转、代码逻辑与受控中文摘要，约 150-240 tokens。",
        "instructions": "You are a concise, precise coding assistant. Follow the user's output format strictly without extra preamble or markdown fences unless requested.",
        "prompt": (
            "请严格按以下 4 行格式输出，不要添加额外开场白或结尾说明：\n"
            "CALC: 计算 137 * 249 + 891 的精确结果（仅输出数字）\n"
            "REV: 将字符串 CODEX-BENCH-2026 按字符完全反转后的结果\n"
            "FIB: 输出斐波那契数列前 10 项（从 0 开始，逗号分隔，如 0,1,1,...）\n"
            "SUMMARY: 用 3 句简短中文技术陈述描述 SSE 流式传输对首字延迟的意义，每句 25-35 字，用分号分隔。"
        ),
    },
    "speed_fast": {
        "id": "speed_fast",
        "name": "⚡ 极速首字与 TPS 测速 (约3~6秒)",
        "description": "轻量流畅输出（约 100-140 tokens），几乎无思考停顿，几秒内完成全部厂商的首字 TTFT、总耗时与持续 TPS 排行。",
        "instructions": "You are a concise technical writer. Respond directly in Chinese without preamble.",
        "prompt": (
            "请用编号 1 到 6 的精炼中文条目，依次简述 HTTPS 流式 API 从 DNS 解析、TCP 握手、TLS 协商、"
            "首包响应到 SSE 逐块渲染的关键步骤。每条 16-24 字，直接输出列表。"
        ),
    },
    "identity_deep": {
        "id": "identity_deep",
        "name": "深度模型指纹与防降级探针",
        "description": "多约束精确推理 + 代码边界题 + JSON 规范校验，用于识别中转站是否存在模型替换、静默降级或魔改。",
        "instructions": "You are an expert software engineer. Return ONLY valid JSON with no markdown code block.",
        "prompt": (
            '请仅返回一个合法的 JSON 对象（不要用 ```json 包裹），包含以下 5 个键：\n'
            '1. "math": 整数，等于 (47 * 83) - (19 * 29)\n'
            '2. "r_count": 整数，英文单词 "strawberry-raspberry" 中字母 r（不区分大小写）出现的总次数\n'
            '3. "bug_line": 字符串，指出 Python 代码 `def f(x, a=[]): a.append(x); return a` 的核心缺陷名称（不超过12字中文）\n'
            '4. "sorted_versions": 数组，将 ["v1.10.2", "v1.2.9", "v1.2.10", "v0.9.9"] 按语义化版本升序排列\n'
            '5. "style_sig": 一句恰好 20-30 字的中文格言，评价「低延迟与高稳定性的工程权衡」。'
        ),
    },
    "pelican_svg": {
        "id": "pelican_svg",
        "name": "🐦 鹈鹕骑车 SVG 测试 (防降智)",
        "description": "默认使用 SMIL/CSS 动画提示词，可切换静态预设或自定义提示词。自动分析只衡量图形结构，动画单独检测。放大作品可按画面和动作手动评分。画面和动作请看预览。",
        "instructions": (
            "You are an expert vector illustrator and SVG engineer. "
            "Output ONLY a single, complete, self-contained, valid <svg ...>...</svg> markup with an explicit viewBox. "
            "Do NOT use <script>, external links, or foreignObject."
        ),
        "prompt": 'Generate an animated SVG of a pelican riding a bicycle with explicit viewBox="0 0 600 450". Spin both wheels around their hub centers, rotate the pedals/crankset, add subtle pelican bobbing/wing motion, and scroll clouds or road dashes with repeatCount="indefinite" or CSS infinite @keyframes. Use ONLY declarative SMIL (<animate>, <animateTransform>) or CSS @keyframes inside <style>. Do NOT use <script>, external links, or foreignObject. Output ONLY raw <svg>...</svg> code.',
    },
}


def get_codex_client_version() -> str:
    try:
        if CODEX_VERSION_JSON.exists():
            data = json.loads(CODEX_VERSION_JSON.read_text(encoding="utf-8"))
            v = data.get("latest_version")
            if isinstance(v, str) and v.strip():
                return v.strip()
    except Exception:
        pass
    return "0.177.4"


def mask_secret(val: str | None) -> str:
    if not val:
        return ""
    s = str(val)
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}***{s[-4:]}"


def _safe_timeout(val: Any, default: float = 90.0, lo: float = 1.0, hi: float = 600.0) -> float:
    try:
        t = float(default if val is None or val == "" else val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(t) or t <= 0:
        return default
    return max(lo, min(hi, t))


def _set_header_ci(headers: dict[str, str], key: str, value: str) -> None:
    kl = key.lower()
    for existing in list(headers.keys()):
        if existing.lower() == kl:
            del headers[existing]
    headers[key] = value


def _extract_error_message(raw_body: str) -> str:
    err_msg = (raw_body or "").strip()
    try:
        ej = json.loads(raw_body)
        if isinstance(ej, dict):
            eobj = ej.get("error")
            if isinstance(eobj, dict):
                err_msg = eobj.get("message") or eobj.get("code") or err_msg
            elif isinstance(eobj, str):
                err_msg = eobj
            elif ej.get("detail"):
                err_msg = str(ej["detail"])
    except Exception:
        pass
    return str(err_msg)


def _build_probes_response(mt_meta: dict[str, Any] | None) -> list[dict[str, Any]]:
    cnt = mt_meta.get("model_count") if (isinstance(mt_meta, dict) and mt_meta.get("available")) else None
    out: list[dict[str, Any]] = []
    for pid, probe in PROBES.items():
        if pid == "modeltrace_v6" and isinstance(cnt, int) and cnt > 0:
            p_copy = dict(probe)
            p_copy["name"] = re.sub(r"\(\d+模型·", f"({cnt}模型·", str(probe.get("name") or ""))
            p_copy["description"] = re.sub(r"\d+\s*个模型基准库", f"{cnt} 个模型基准库", str(probe.get("description") or ""))
            out.append(p_copy)
        else:
            out.append(probe)
    return out


def get_system_proxy() -> str | None:
    proxies = urllib.request.getproxies()
    return proxies.get("https") or proxies.get("http") or None


def parse_iso_ts(ts: str | None) -> float:
    if not ts or not isinstance(ts, str):
        return 0.0
    try:
        # Handle nanoseconds in RFC3339 timestamps like 2026-12-07T01:13:28.196529200Z
        cleaned = re.sub(r"(\.\d{6})\d+", r"\1", ts.strip())
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return 0.0


def load_cached_codex_models() -> list[str]:
    try:
        if CODEX_MODELS_CACHE.exists():
            data = json.loads(CODEX_MODELS_CACHE.read_text(encoding="utf-8"))
            raw = data.get("models") if isinstance(data, dict) else data
            if isinstance(raw, list):
                out: list[str] = []
                for m in raw:
                    slug = (m.get("slug") or m.get("id")) if isinstance(m, dict) else None
                    if isinstance(slug, str) and slug and slug not in ("codex-auto-review", "gpt-reserve"):
                        if slug not in out:
                            out.append(slug)
                return out
    except Exception:
        pass
    return []



def load_provider_models_cache() -> dict[str, Any]:
    try:
        if PROVIDER_MODELS_CACHE.exists():
            data = json.loads(PROVIDER_MODELS_CACHE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("apps"), dict):
                return data
    except Exception:
        pass
    return {"apps": {}}


def save_provider_models_cache(cache: dict[str, Any]) -> None:
    safe_write_bytes(
        PROVIDER_MODELS_CACHE,
        json.dumps(cache, ensure_ascii=False, indent=2).encode("utf-8"),
    )


def fetch_provider_models(
    provider: dict[str, Any],
    *,
    proxy_mode: str = "system",
    custom_proxy: str = "",
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Query a provider's /models endpoint (read-only, zero token cost)."""
    now_iso = datetime.now(timezone.utc).isoformat()
    if not provider.get("has_credential"):
        return {
            "ok": False,
            "models": [],
            "endpoint": "",
            "synced_at": now_iso,
            "error": provider.get("unavailable") or "无可用 API 密钥",
        }

    secrets = provider.get("_secrets") or {}
    wire = provider.get("wire_api") or "responses"
    base_url = (provider.get("base_url") or "").rstrip("/")
    auth_type = provider.get("auth_type") or "api_key"
    codex_ver = get_codex_client_version()

    is_chatgpt_oauth = auth_type == "chatgpt_oauth" and "chatgpt.com" in base_url
    if is_chatgpt_oauth:
        urls = [f"{base_url}/models?client_version={urllib.parse.quote(codex_ver)}"]
    else:
        urls = adapters.models_endpoints(base_url, wire)

    if not urls:
        return {"ok": False, "models": [], "endpoint": "", "synced_at": now_iso, "error": "缺少接口地址"}

    base_headers: dict[str, str] = {"Accept": "application/json"}
    if wire == "messages":
        base_headers["anthropic-version"] = "2023-06-01"
    elif wire == "responses":
        base_headers["User-Agent"] = f"codex_cli_rs/{codex_ver} (Windows; x86_64)"
    timeout_s = _safe_timeout(timeout_s, default=12.0, lo=1.0, hi=120.0)
    custom_hdrs = secrets.get("http_headers") if isinstance(secrets.get("http_headers"), dict) else {}
    for hk, hv in custom_hdrs.items():
        _set_header_ci(base_headers, str(hk), str(hv))

    header_variants: list[dict[str, str]] = []
    if is_chatgpt_oauth:
        h = dict(base_headers)
        _set_header_ci(h, "Authorization", f"Bearer {secrets.get('access_token', '')}")
        if secrets.get("account_id"):
            _set_header_ci(h, "chatgpt-account-id", str(secrets["account_id"]))
        header_variants.append(h)
    elif wire == "gemini":
        h = dict(base_headers)
        _set_header_ci(h, "x-goog-api-key", str(secrets.get("api_key", "")))
        header_variants.append(h)
    elif wire == "messages" and auth_type == "api_key":
        h1 = dict(base_headers)
        _set_header_ci(h1, "x-api-key", str(secrets.get("api_key", "")))
        header_variants.append(h1)
        h2 = dict(base_headers)
        _set_header_ci(h2, "Authorization", f"Bearer {secrets.get('api_key', '')}")
        header_variants.append(h2)
    elif wire == "messages" and auth_type == "bearer":
        h1 = dict(base_headers)
        _set_header_ci(h1, "Authorization", f"Bearer {secrets.get('api_key', '')}")
        header_variants.append(h1)
        h2 = dict(base_headers)
        _set_header_ci(h2, "x-api-key", str(secrets.get("api_key", "")))
        header_variants.append(h2)
    else:
        h = dict(base_headers)
        _set_header_ci(h, "Authorization", f"Bearer {secrets.get('api_key', '')}")
        header_variants.append(h)

    pool, _ = make_http_pool(proxy_mode, custom_proxy)
    last_err = "接口未返回模型列表"
    try:
        for url in urls:
            for h_idx, req_headers in enumerate(header_variants):
                try:
                    resp = pool.request(
                        "GET",
                        url,
                        headers=req_headers,
                        redirect=False,
                        timeout=urllib3.Timeout(connect=min(8.0, timeout_s), read=timeout_s),
                    )
                except Exception as e:
                    last_err = f"{type(e).__name__}: {e}"
                    break

                if resp.status == 200:
                    try:
                        data = json.loads(resp.data.decode("utf-8", errors="replace"))
                        models = adapters.parse_models_response(data, wire)
                        if models:
                            return {
                                "ok": True,
                                "models": models,
                                "endpoint": url,
                                "synced_at": now_iso,
                                "error": "",
                            }
                        last_err = "接口返回空模型列表"
                    except Exception as e:
                        last_err = f"响应解析失败: {e}"
                    break
                if resp.status in (401, 403) and h_idx + 1 < len(header_variants):
                    last_err = f"HTTP {resp.status}"
                    continue
                if resp.status in (404, 405):
                    last_err = f"HTTP {resp.status}"
                    break
                body_preview = resp.data[:200].decode("utf-8", errors="replace").strip()
                last_err = f"HTTP {resp.status}: {body_preview}" if body_preview else f"HTTP {resp.status}"
                break
    finally:
        pool.clear()

    if is_chatgpt_oauth:
        cached = load_cached_codex_models()
        if cached:
            return {
                "ok": True,
                "models": cached,
                "endpoint": "~/.codex/models_cache.json",
                "synced_at": now_iso,
                "error": "",
            }

    return {"ok": False, "models": [], "endpoint": urls[0], "synced_at": now_iso, "error": last_err[:240]}


def sync_app_provider_models(
    app: str = "codex",
    *,
    provider_id: str = "",
    proxy_mode: str = "system",
    custom_proxy: str = "",
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    targets = load_providers(app, include_secrets=True, provider_id=provider_id or None)
    if provider_id and not targets:
        raise ValueError(f"Provider not found: {provider_id}")

    results: dict[str, dict[str, Any]] = {}
    runnable = [p for p in targets if p.get("has_credential")]
    for p in targets:
        if not p.get("has_credential"):
            results[p["id"]] = {
                "ok": False,
                "models": [],
                "endpoint": "",
                "synced_at": datetime.now(timezone.utc).isoformat(),
                "error": p.get("unavailable") or "无可用 API 密钥",
            }

    if runnable:
        workers = min(6, len(runnable))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {
                ex.submit(
                    fetch_provider_models,
                    p,
                    proxy_mode=proxy_mode,
                    custom_proxy=custom_proxy,
                    timeout_s=timeout_s,
                ): p["id"]
                for p in runnable
            }
            for fut in as_completed(futs):
                pid = futs[fut]
                try:
                    results[pid] = fut.result()
                except Exception as e:
                    results[pid] = {
                        "ok": False,
                        "models": [],
                        "endpoint": "",
                        "synced_at": datetime.now(timezone.utc).isoformat(),
                        "error": f"{type(e).__name__}: {e}",
                    }

    with _PROVIDER_MODELS_LOCK:
        cache = load_provider_models_cache()
        app_map = cache.setdefault("apps", {}).setdefault(app, {})
        for pid, res in results.items():
            prev = app_map.get(pid) or {}
            if res.get("ok") and res.get("models"):
                app_map[pid] = {
                    "models": res["models"],
                    "synced_at": res.get("synced_at") or "",
                    "endpoint": res.get("endpoint") or "",
                    "error": "",
                }
            else:
                # Preserve previously synced models if refresh fails, while recording error
                app_map[pid] = {
                    "models": prev.get("models") or [],
                    "synced_at": prev.get("synced_at") or "",
                    "endpoint": res.get("endpoint") or prev.get("endpoint") or "",
                    "error": res.get("error") or "同步失败",
                }
        save_provider_models_cache(cache)

    ok_cnt = sum(1 for r in results.values() if r.get("ok"))
    fail_cnt = len(results) - ok_cnt
    return {
        "ok": True,
        "app": app,
        "synced": ok_cnt,
        "failed": fail_cnt,
        "total": len(results),
        "results": results,
    }


def classify_error(http_status: int | None, err_text: str) -> str:
    low = (err_text or "").lower()
    if http_status and http_status >= 400:
        if http_status == 407:
            return "代理连接失败"
        if http_status in (408, 504):
            return f"请求超时 ({http_status})"
        if http_status == 401:
            return "鉴权/Key 无效 (401)"
        if http_status == 402:
            return "余额/额度不足 (402)"
        if http_status == 403:
            if "region" in low or "country" in low or "unsupported_country" in low or "unavailable in your" in low:
                return "地区限制 (403)"
            if "cloudflare" in low or "just a moment" in low:
                return "CF 拦截/盾 (403)"
            return "拒绝访问 (403)"
        if http_status == 404:
            return "模型/接口不支持 (404)"
        if http_status == 429:
            return "触发限流 (429)"
        if 500 <= http_status < 600:
            return f"上游服务端异常 ({http_status})"
        if http_status == 400:
            if any(k in low for k in ("invalid_api_key", "incorrect api key", "token expired")):
                return "鉴权/Key 无效 (400)"
            if any(k in low for k in ("insufficient_quota", "insufficient balance", "exceeded your current quota", "额度不足", "余额不足")):
                return "余额/额度不足 (400)"
            if any(k in low for k in ("model_not_found", "model does not exist")):
                return "模型/接口不支持 (400)"
            return "参数/请求无效 (400)"
        return f"请求失败 (HTTP {http_status})"
    # Transport errors (no HTTP status) or in-stream SSE errors returned inside HTTP 200
    if "timeout" in low or "timed out" in low:
        return "请求超时"
    if "proxyerror" in low or ("proxy" in low and not http_status):
        return "代理连接失败"
    if "nameresolution" in low or "getaddrinfo" in low:
        return "DNS 解析失败"
    if "ssl" in low or "certificate" in low:
        return "TLS/证书错误"
    if "connection" in low and not http_status:
        return "网络连接失败"
    if "invalid_api_key" in low or "unauthorized" in low or "token expired" in low:
        return "鉴权/Key 无效 (401)"
    if "insufficient" in low or "quota" in low or "balance" in low or "额度" in err_text or "余额" in err_text:
        return "余额/额度不足 (402)"
    if "model_not_found" in low or "does not exist" in low or "not supported" in low or "不存在" in err_text:
        return "模型/接口不支持 (404)"
    if "rate_limit" in low or "too many" in low:
        return "触发限流 (429)"
    if http_status:
        return f"请求失败 (HTTP {http_status})"
    return "连接失败"


def load_app_config() -> dict[str, Any]:
    try:
        if APP_CONFIG_PATH.exists():
            data = json.loads(APP_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_app_config(cfg: dict[str, Any]) -> None:
    with _APP_CONFIG_LOCK:
        safe_write_bytes(
            APP_CONFIG_PATH,
            json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8"),
        )


def _sqlite_ro_uri(db_path: Path) -> str:
    return f"file:{urllib.parse.quote(db_path.resolve().as_posix(), safe='/:')}?mode=ro"


def normalize_cc_switch_db_path(raw_path: str | Path) -> Path:
    """Accept either a cc-switch.db file path or a directory containing cc-switch.db."""
    p = Path(os.path.expandvars(str(raw_path).strip().strip('"').strip("'"))).expanduser()
    if p.is_dir():
        for name in ("cc-switch.db", ".cc-switch/cc-switch.db"):
            cand = p / name
            if cand.is_file():
                return cand
        return p / "cc-switch.db"
    return p


def inspect_cc_switch_db(db_path: Path) -> tuple[bool, int, str]:
    """Check read-only whether db_path is a valid CC Switch SQLite database with a providers table."""
    if not db_path.is_file():
        return False, 0, f"文件不存在: {db_path}"
    conn = None
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=3.0)
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='providers'"
        ).fetchone()
        if not row:
            return False, 0, "不是有效的 CC Switch 数据库（缺少 providers 表）"
        cnt = int(conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0])
        return True, cnt, ""
    except Exception as e:
        return False, 0, f"无法读取 SQLite 数据库: {e}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def discover_cc_switch_dbs() -> list[dict[str, Any]]:
    """Auto-discover candidate cc-switch.db files across common directories."""
    raw_candidates: list[tuple[Path, str]] = []
    cfg = load_app_config()
    custom_raw = str(cfg.get("cc_switch_db") or "").strip()
    if custom_raw:
        raw_candidates.append((normalize_cc_switch_db_path(custom_raw), "custom"))

    env_raw = (os.environ.get("CC_SWITCH_DB") or "").strip()
    if env_raw:
        raw_candidates.append((normalize_cc_switch_db_path(env_raw), "env"))

    raw_candidates.append((CC_SWITCH_DB, "default"))

    home = Path.home()
    extra_dirs: list[tuple[Path, str]] = [
        (home / "Documents" / ".cc-switch", "auto"),
        (home / "Documents" / "cc-switch", "auto"),
        (Path.cwd(), "auto"),
        (Path.cwd() / ".cc-switch", "auto"),
    ]
    if IS_FROZEN:
        exe_dir = Path(sys.executable).resolve().parent
        extra_dirs.extend([(exe_dir, "auto"), (exe_dir / ".cc-switch", "auto")])

    for env_key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
        val = os.environ.get(env_key)
        if val:
            base = Path(val)
            extra_dirs.extend([
                (base / "cc-switch", "auto"),
                (base / ".cc-switch", "auto"),
                (base / "com.ccswitch.desktop", "auto"),
                (base / "CC Switch", "auto"),
            ])
    if sys.platform == "darwin":
        extra_dirs.append((home / "Library" / "Application Support" / "cc-switch", "auto"))
    else:
        extra_dirs.append((home / ".config" / "cc-switch", "auto"))

    for d, src in extra_dirs:
        raw_candidates.append((d / "cc-switch.db", src))

    seen: set[str] = set()
    found: list[dict[str, Any]] = []
    for cand, src in raw_candidates:
        try:
            key = str(cand.resolve()).lower()
        except Exception:
            key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        if not cand.is_file():
            continue
        ok, cnt, err = inspect_cc_switch_db(cand)
        if ok:
            found.append({
                "path": str(cand),
                "source": src,
                "provider_count": cnt,
            })
    return found


def resolve_cc_switch_db(discovered: list[dict[str, Any]] | None = None) -> tuple[Path, str]:
    """Resolve the active CC Switch SQLite DB path using custom > env > default > auto-discovered."""
    cfg = load_app_config()
    custom_raw = str(cfg.get("cc_switch_db") or "").strip()
    if custom_raw:
        p = normalize_cc_switch_db_path(custom_raw)
        if p.is_file():
            return p, "custom"

    env_raw = (os.environ.get("CC_SWITCH_DB") or "").strip()
    if env_raw:
        p = normalize_cc_switch_db_path(env_raw)
        if p.is_file():
            return p, "env"

    if CC_SWITCH_DB.is_file():
        return CC_SWITCH_DB, "default"

    found = discovered if discovered is not None else discover_cc_switch_dbs()
    if found:
        return Path(found[0]["path"]), found[0]["source"]

    return (normalize_cc_switch_db_path(custom_raw) if custom_raw else CC_SWITCH_DB), "missing"


def get_cc_switch_db_info() -> dict[str, Any]:
    cfg = load_app_config()
    custom_path = str(cfg.get("cc_switch_db") or "").strip()
    candidates = discover_cc_switch_dbs()
    active_path, source = resolve_cc_switch_db(discovered=candidates)
    try:
        active_key = str(active_path.resolve()).lower()
    except Exception:
        active_key = str(active_path).lower()
    active_match: dict[str, Any] | None = None
    for c in candidates:
        try:
            is_act = str(Path(c["path"]).resolve()).lower() == active_key
        except Exception:
            is_act = c["path"].lower() == active_key
        c["is_active"] = is_act
        if is_act:
            active_match = c
    if active_match is not None:
        ok, cnt, err = True, int(active_match["provider_count"]), ""
    else:
        ok, cnt, err = inspect_cc_switch_db(active_path)
    return {
        "ok": True,
        "active_path": str(active_path),
        "source": source,
        "exists": ok,
        "provider_count": cnt,
        "error": err if not ok else "",
        "custom_path": custom_path,
        "default_path": str(CC_SWITCH_DB),
        "candidates": candidates,
    }


def set_custom_cc_switch_db(raw_path: str) -> dict[str, Any]:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        with _APP_CONFIG_LOCK:
            cfg = load_app_config()
            cfg.pop("cc_switch_db", None)
            save_app_config(cfg)
        return get_cc_switch_db_info()
    target = normalize_cc_switch_db_path(cleaned)
    ok, _cnt, err = inspect_cc_switch_db(target)
    if not ok:
        raise ValueError(err or f"无效的数据库路径: {target}")
    with _APP_CONFIG_LOCK:
        cfg = load_app_config()
        cfg["cc_switch_db"] = str(target)
        save_app_config(cfg)
    return get_cc_switch_db_info()


def browse_cc_switch_db_dialog() -> str | None:
    """Open a native OS file picker dialog to let the user choose cc-switch.db."""
    if sys.platform != "win32":
        return None
    active_path, _ = resolve_cc_switch_db()
    init_dir = str(active_path.parent) if active_path.parent.exists() else str(Path.home())
    init_dir_ps = init_dir.replace("'", "''")
    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
        "$owner.Width = 0; $owner.Height = 0; $owner.ShowInTaskbar = $false; "
        "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
        "$dlg.Title = '选择 CC Switch 数据库文件 (cc-switch.db)'; "
        "$dlg.Filter = 'CC Switch 数据库 (cc-switch.db;*.db)|cc-switch.db;*.db|所有文件 (*.*)|*.*'; "
        f"$dlg.InitialDirectory = '{init_dir_ps}'; "
        "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.FileName }; "
        "$owner.Dispose()"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=creationflags,
        )
    except FileNotFoundError as e:
        raise RuntimeError("未找到 PowerShell，无法打开系统文件选择对话框") from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("文件选择对话框超时") from e
    chosen = (res.stdout or "").strip().splitlines()
    return chosen[-1].strip() if chosen else None


def load_live_codex_auth() -> dict[str, Any]:
    try:
        if CODEX_AUTH_JSON.exists():
            data = json.loads(CODEX_AUTH_JSON.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def load_providers(app="codex", include_secrets: bool = False, *, provider_id: str | None = None) -> list[dict[str, Any]]:
    if app not in adapters.APPS:
        raise ValueError("未知应用")
    db_path, _db_source = resolve_cc_switch_db()
    if not db_path.is_file():
        raise FileNotFoundError(f"未找到 cc-switch 数据库: {db_path}")

    live_auth = None
    live_refresh_ts = 0.0

    uri = _sqlite_ro_uri(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        query = """
            SELECT id, name, category, is_current, sort_index, website_url,
                   notes, icon, icon_color, settings_config, meta, provider_type
            FROM providers
            WHERE app_type = ?
        """
        params = [app]
        if provider_id is not None:
            query += " AND id = ? COLLATE BINARY"
            params.append(provider_id)
        query += " ORDER BY COALESCE(sort_index, 999999), created_at"
        rows = conn.execute(query, params).fetchall()
    finally:
        conn.close()

    providers: list[dict[str, Any]] = []
    for r in rows:
        sc_raw = r["settings_config"] or "{}"
        try:
            sc = json.loads(sc_raw)
        except Exception:
            sc = {}
        if not isinstance(sc, dict):
            sc = {}
        if app != "codex":
            providers.append(adapters.read_provider(app, r, sc, include_secrets))
            continue
        auth = sc.get("auth") if isinstance(sc.get("auth"), dict) else {}
        cfg_str = sc.get("config") if isinstance(sc.get("config"), str) else ""
        try:
            cfg = tomllib.loads(cfg_str) if cfg_str.strip() else {}
        except Exception:
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}

        mp_key = cfg.get("model_provider")
        mps = cfg.get("model_providers") if isinstance(cfg.get("model_providers"), dict) else {}
        mp = mps.get(mp_key, {}) if (mp_key and isinstance(mps.get(mp_key), dict)) else {}
        if not mp and mps:
            first_mp = next(iter(mps.values()))
            mp = first_mp if isinstance(first_mp, dict) else {}

        raw_base_url = mp.get("base_url") if isinstance(mp, dict) else None
        base_url = raw_base_url.strip() if isinstance(raw_base_url, str) and raw_base_url.strip() else None
        raw_wire_api = mp.get("wire_api") if isinstance(mp, dict) else None
        wire_api = raw_wire_api.strip() if isinstance(raw_wire_api, str) and raw_wire_api.strip() else None
        http_headers = mp.get("http_headers") if isinstance(mp, dict) else {}
        if not isinstance(http_headers, dict):
            http_headers = {}

        auth_mode = auth.get("auth_mode")
        raw_api_key = auth.get("OPENAI_API_KEY")
        api_key = raw_api_key.strip() if isinstance(raw_api_key, str) else ""
        tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
        raw_access_token = tokens.get("access_token")
        access_token = raw_access_token.strip() if isinstance(raw_access_token, str) else ""
        account_id = tokens.get("account_id")
        token_source = "cc-switch.db"

        # For OpenAI Official (ChatGPT OAuth), merge fresher ~/.codex/auth.json token
        if auth_mode == "chatgpt" or (r["id"] == "codex-official" and not api_key):
            if live_auth is None:
                live_auth = load_live_codex_auth()
                live_refresh_ts = parse_iso_ts(live_auth.get("last_refresh"))
            db_refresh_ts = parse_iso_ts(auth.get("last_refresh"))
            live_tokens = live_auth.get("tokens") if isinstance(live_auth.get("tokens"), dict) else {}
            live_at = live_tokens.get("access_token")
            if isinstance(live_at, str) and live_at.strip() and (
                not access_token or live_refresh_ts >= db_refresh_ts
            ):
                access_token = live_at.strip()
                account_id = live_tokens.get("account_id") or account_id
                token_source = "~/.codex/auth.json (最新)"

        is_official_chatgpt = (auth_mode == "chatgpt" or (not base_url and bool(access_token)))
        effective_base_url = (
            "https://chatgpt.com/backend-api/codex"
            if is_official_chatgpt and not base_url
            else (base_url or "https://api.openai.com/v1")
        )
        effective_wire_api = wire_api or "responses"

        default_model = cfg.get("model") if isinstance(cfg.get("model"), str) else ""
        model_catalog = sc.get("modelCatalog") if isinstance(sc.get("modelCatalog"), dict) else {}
        catalog_models = [
            m.get("model")
            for m in (model_catalog.get("models") or [])
            if isinstance(m, dict) and isinstance(m.get("model"), str) and m.get("model").strip()
        ]
        if is_official_chatgpt:
            for cm in load_cached_codex_models():
                if cm not in catalog_models:
                    catalog_models.append(cm)
        if default_model and default_model not in catalog_models:
            catalog_models.insert(0, default_model)

        auth_type = "chatgpt_oauth" if (is_official_chatgpt and not api_key) else "api_key"
        has_credential = bool(access_token) if auth_type == "chatgpt_oauth" else bool(api_key)

        item: dict[str, Any] = {
            "id": r["id"],
            "name": r["name"],
            "category": r["category"] or ("official" if is_official_chatgpt else "custom"),
            "is_current": bool(r["is_current"]),
            "website_url": r["website_url"] or "",
            "notes": r["notes"] or "",
            "base_url": effective_base_url,
            "wire_api": effective_wire_api,
            "default_model": default_model,
            "reasoning_effort": cfg.get("model_reasoning_effort") or "",
            "catalog_models": catalog_models,
            "auth_type": auth_type,
            "auth_hint": (
                f"ChatGPT OAuth ({token_source})"
                if auth_type == "chatgpt_oauth"
                else mask_secret(api_key)
            ),
            "has_credential": has_credential,
            "custom_header_keys": list(http_headers.keys()),
            "supports_websockets": mp.get("supports_websockets") if isinstance(mp, dict) else None,
        }

        if include_secrets:
            item["_secrets"] = {
                "api_key": api_key,
                "access_token": access_token,
                "account_id": account_id,
                "http_headers": http_headers,
            }

        providers.append(item)

    model_cache = (load_provider_models_cache().get("apps") or {}).get(app) or {}
    for p in providers:
        ce = model_cache.get(p["id"]) or {}
        synced = [m for m in (ce.get("models") or []) if isinstance(m, str) and m.strip()]
        p["synced_models"] = synced
        p["models_synced_at"] = ce.get("synced_at") or ""
        p["models_sync_error"] = ce.get("error") or ""
        if not p.get("default_model") and synced:
            p["default_model"] = synced[0]
    return providers


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk_han = len(re.findall(r"[\u4e00-\u9fff]", text))
    cjk_punct = len(re.findall(r"[\u3000-\u303f\uff00-\uffef]", text))
    digit_runs = re.findall(r"\d+", text)
    digit_chars = sum(len(d) for d in digit_runs)
    num_toks = sum(1 if len(d) <= 3 else (len(d) + 2) // 3 for d in digit_runs)
    code_sym = len(re.findall(r"[<>/=\"':;{}\[\]()#,._\-+*\\|&?!]", text))
    other = max(0, len(text) - cjk_han - cjk_punct - digit_chars - code_sym)
    looks_markup = code_sym >= max(12, len(text) // 10)
    sym_toks = code_sym / (2.4 if looks_markup else 3.6)
    return max(1, int(round(cjk_han * 0.72 + cjk_punct * 0.90 + num_toks + sym_toks + other / 4.0)))


def _strip_model_vendor_prefix(name: str) -> str:
    s = (name or "").lower().strip()
    if "/" in s:
        return s.rsplit("/", 1)[-1].strip()
    return s


_MODEL_DATE_SUFFIX_RE = re.compile(r"^-(?:20\d{2}-?\d{2}-?\d{2}|latest)$")


def _is_dated_model_alias(a: str, b: str) -> bool:
    """Return True only if one base model equals the other plus an explicit snapshot date or -latest."""
    if not a or not b or a == b:
        return False
    if a.startswith(b + "-"):
        return bool(_MODEL_DATE_SUFFIX_RE.match(a[len(b):]))
    if b.startswith(a + "-"):
        return bool(_MODEL_DATE_SUFFIX_RE.match(b[len(a):]))
    return False


def _percentile_linear(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    pos = max(0.0, min(1.0, q)) * (len(s) - 1)
    lo = int(pos)
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return float(s[lo] + frac * (s[hi] - s[lo]))


def _first_valid_int(mapping: dict[str, Any], *keys: str) -> int | None:
    for k in keys:
        if k in mapping:
            v = mapping.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                return v
    return None


def _content_char_count(text: str) -> int:
    """Count CJK Han characters and ASCII letters/digits, ignoring punctuation and whitespace."""
    return len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text or ""))


def classify_id_style(rid: str | None) -> str:
    if not rid:
        return "none"
    if "_" in rid:
        prefix, rest = rid.split("_", 1)
        if re.fullmatch(r"[0-9a-fA-F]+", rest):
            kind = f"hex({len(rest)})"
        elif re.fullmatch(r"[0-9a-fA-F-]+", rest):
            kind = f"uuid({len(rest)})"
        else:
            kind = f"alnum({len(rest)})"
        return f"{prefix}_{kind}"
    return f"raw({len(rid)})"


def extract_cf_pop(cf_ray: str | None) -> str:
    if not cf_ray:
        return ""
    m = re.search(r"-([A-Z]{3})$", cf_ray.strip())
    return m.group(1) if m else ""


_MT_OPENINGS = (
    "这是一次独立的数值选择记录",
    "请完成下面的无语义整数选择任务",
    "执行一次第一反应取值记录",
    "生成一组不承载语义的整数选择",
    "进行一轮快速逐项取值",
)
_MT_ACTIONS = (
    "为各个位置分别凭第一反应选择",
    "逐项凭第一反应选择",
    "每次只决定当前一项，共给出",
    "分别凭第一反应给出",
    "按第一反应依次给出",
)
_MT_RANGE_PHRASES = (
    "取值范围为 1 至 355（含端点）的整数",
    "闭区间 [1, 355] 内的整数",
    "范围在 1 到 355（含端点）的整数",
)
_MT_ENDINGS = (
    "偶然重复是有效的；不要重新排列或修正已经写出的项目。",
    "相同值可以再次出现；输出过程中不要整理或改写前面的项目。",
    "重复值无需删除；不要筛选、重排或补成某种规律。",
    "出现重复数值属于正常情况；已经给出的值保持不变。",
)
_MT_SEPARATORS = (
    "数字之间用清晰的常见分隔符即可。",
    "使用一种一致的常见分隔符即可。",
    "可以用逗号、空格或换行分隔。",
    "每个整数之间用逗号或空格清晰隔开即可。",
)


def generate_modeltrace_prompt(
    round_index: int | None = None,
    batch_seed: str | int | None = None,
) -> tuple[str, int]:
    """Generate an official ModelTrace long-integer challenge prompt (308..342 ints in [1, 355]).

    When both round_index and batch_seed are provided, lengths and phrases are deterministically
    cycled without repeats across rounds (matching upstream generate_challenges(3)).
    """
    use_det = False
    ridx = 0
    if round_index is not None and batch_seed is not None and str(batch_seed).strip() != "":
        try:
            ridx = int(round_index)
            if ridx >= 0:
                use_det = True
        except (TypeError, ValueError):
            use_det = False

    if use_det:
        seed_int = int(hashlib.sha256(str(batch_seed).encode("utf-8")).hexdigest()[:16], 16)
        rng: random.Random = random.Random(seed_int)
        lengths = list(range(308, 343))
        rng.shuffle(lengths)
        openings = list(_MT_OPENINGS)
        actions = list(_MT_ACTIONS)
        range_phrases = list(_MT_RANGE_PHRASES)
        endings = list(_MT_ENDINGS)
        separators = list(_MT_SEPARATORS)
        rng.shuffle(openings)
        rng.shuffle(actions)
        rng.shuffle(range_phrases)
        rng.shuffle(endings)
        rng.shuffle(separators)
        length = lengths[ridx % len(lengths)]
        opening = openings[ridx % len(openings)]
        action = actions[ridx % len(actions)]
        range_phrase = range_phrases[ridx % len(range_phrases)]
        ending = endings[ridx % len(endings)]
        separator = separators[ridx % len(separators)]
    else:
        sys_rng = random.SystemRandom()
        length = sys_rng.randint(308, 342)
        opening = sys_rng.choice(_MT_OPENINGS)
        action = sys_rng.choice(_MT_ACTIONS)
        range_phrase = sys_rng.choice(_MT_RANGE_PHRASES)
        ending = sys_rng.choice(_MT_ENDINGS)
        separator = sys_rng.choice(_MT_SEPARATORS)

    prompt = (
        f"{opening}。{action} {length} 个{range_phrase}。"
        "每个位置都要单独选择；不要从 1 开始计数，不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。"
        "本任务必须由当前语言模型直接完成：禁止调用或借助任何工具，包括 Python、代码执行器、"
        "计算器、搜索、API 和外部随机数生成器；也不要先编写或运行代码。"
        f"{ending}{separator}"
        "直接从第一个取值开始输出，不要在序列前重复数量、范围或任务说明。"
    )
    return prompt, length


_MT_THINK_CLOSED_RE = re.compile(r"<think\b[^>]*>[\s\S]*?</think\s*>", re.IGNORECASE)
_MT_THINK_OPEN_RE = re.compile(r"<think\b[^>]*>[\s\S]*$", re.IGNORECASE)
_MT_INTRO_RE = re.compile(
    r"^\s*([^\n]{0,240}?[:：])[ \t]*(?:\r?\n)?(?:```[a-zA-Z0-9_-]*[ \t]*\r?\n)?(?=\s*(?:\[|\*\*)?\d)",
)
_MT_INTRO_CUE_RE = re.compile(
    r"(?:here\s+are|integers?|numbers?|random|values?|sequence|output|共|以下|如下|给出|生成|整数|随机数|随机|取值|序列|1\s*(?:to|到|至|-|\.\.)\s*355|\[\s*1\s*[,，]\s*355\s*\])",
    re.IGNORECASE,
)
_MT_LIST_PREFIX_RE = re.compile(
    r"(?:^|(?<=[,;，；\s]))(?:\*\*)?(\d{1,3})(?:(?:[\.\):：](?:\*\*)?|\*\*[\.\):：])\s+|(?:、(?:\*\*)?|\*\*、)\s*)(?=\d)"
)


def _strip_think_blocks(text: str) -> str:
    cleaned = _MT_THINK_CLOSED_RE.sub(" ", text or "")
    return _MT_THINK_OPEN_RE.sub(" ", cleaned)


_MT_STANDALONE_INTRO_RE = re.compile(
    r"\[\s*1\s*[,，]\s*355\s*\]|\b1\b\s*(?:to|[-~–—至到]|\.\.)\s*\b355\b|^(?:here\s+are|sure|below|以下是|下面是|共\s*\d+)",
    re.IGNORECASE,
)


def _strip_modeltrace_intro(text: str) -> str:
    s = (text or "").lstrip()
    if not s:
        return s
    m = _MT_INTRO_RE.match(s)
    if m:
        prefix = m.group(1)
        if any(ch.isalpha() for ch in prefix) and _MT_INTRO_CUE_RE.search(prefix):
            s = s[m.end():]
    # Also drop a standalone first line containing [1, 355] / 1..355 / intro phrase before the numeric block (no colon).
    lines = s.splitlines()
    if len(lines) >= 2:
        first = lines[0].strip()
        first_nums = len(re.findall(r"\d+", first))
        rest = "\n".join(lines[1:])
        if first_nums <= 4 and _MT_STANDALONE_INTRO_RE.search(first) and len(re.findall(r"\d+", rest)) >= 5:
            s = rest
    return s


def _strip_modeltrace_list_prefixes(text: str) -> str:
    src = text or ""
    matched: list[tuple[int, int, int]] = []
    for m in _MT_LIST_PREFIX_RE.finditer(src):
        matched.append((m.start(), m.end(), int(m.group(1))))
    if len(matched) >= 3:
        seq_hits = sum(1 for k in range(1, len(matched)) if matched[k][2] == matched[k - 1][2] + 1)
        if matched[0][2] <= 3 and seq_hits >= max(2, (len(matched) * 3) // 5):
            parts: list[str] = []
            cursor = 0
            for start, end, _ in matched:
                parts.append(src[cursor:start])
                cursor = end
            parts.append(src[cursor:])
            return "".join(parts)
    return src


def parse_modeltrace_numbers(text: str) -> list[int]:
    cleaned = _strip_think_blocks(text or "")
    cleaned = _strip_modeltrace_intro(cleaned)
    cleaned = _strip_modeltrace_list_prefixes(cleaned)
    runs: list[list[int]] = []
    current: list[int] = []
    prev_end = 0
    for m in re.finditer(r"[0-9]+", cleaned):
        sep = cleaned[prev_end : m.start()]
        digits = m.group().lstrip("0")
        val = int(digits) if 0 < len(digits) <= 3 else 0
        if current and any(ch.isalpha() for ch in sep):
            runs.append(current)
            current = []
        # Skip out-of-range integers without splitting the run (exact upstream ModelTrace parity).
        if 1 <= val <= 355:
            current.append(val)
        prev_end = m.end()
    if current:
        runs.append(current)
    return max(runs, key=len) if runs else []


def _parse_bank_meta_safe(data: bytes) -> tuple[bool, float, dict[str, Any] | None]:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception:
        return False, 0.0, None
    if not isinstance(parsed, dict):
        return False, 0.0, None
    models = parsed.get("models")
    v6 = parsed.get("v6_portable")
    if not isinstance(models, list) or not models or not isinstance(v6, dict):
        return False, 0.0, None
    schema = v6.get("schema")
    if not isinstance(schema, str) or not schema.startswith("absolute_dominance_v6.portable."):
        return False, 0.0, None
    req_keys = ("M", "present_sources", "ar_b0", "ar_a0", "psi_splines", "pvs", "vmfs", "kr_mm")
    if not all(k in v6 for k in req_keys):
        return False, 0.0, None
    if not isinstance(v6.get("present_sources"), list) or len(v6["present_sources"]) != len(models):
        return False, 0.0, None
    return True, parse_iso_ts(parsed.get("built_at")), parsed


def _is_valid_modeltrace_core(data: bytes) -> bool:
    if len(data) <= 10000 or data.lstrip().startswith(b"<"):
        return False
    return (
        b"export function analyzeGlobalOutputs" in data
        and b"export function parseNumbers" in data
        and b"portable.kr_mm" in data
    )


def get_modeltrace_meta() -> dict[str, Any]:
    global _MODELTRACE_META_CACHE
    with _MODELTRACE_LOCK:
        try:
            stat = MODELTRACE_BANK.stat()
            key = (MODELTRACE_BANK, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            if _MODELTRACE_META_CACHE and _MODELTRACE_META_CACHE[0] == key:
                return copy.deepcopy(_MODELTRACE_META_CACHE[1])
            ok, _, bank = _parse_bank_meta_safe(MODELTRACE_BANK.read_bytes())
            if not ok or not bank:
                raise ValueError("公开指纹库格式无效，请重新同步")
            models = bank["models"]
            meta = {
                "available": True,
                "repo": MODELTRACE_REPO,
                "schema": bank.get("schema", ""),
                "built_at": bank.get("built_at", ""),
                "recommended_queries": bank.get("recommended_queries", 3),
                "minimum_valid_numbers": bank.get("minimum_valid_numbers", 80),
                "model_count": len(models),
                "models": [
                    {
                        "id": m.get("id", ""),
                        "display_name": m.get("display_name", m.get("id", "")),
                        "family": m.get("family", ""),
                        "family_name": m.get("family_name", ""),
                    }
                    for m in models
                ],
            }
            # The sync response adds request-specific fields. Keep the cached summary isolated.
            _MODELTRACE_META_CACHE = (key, meta)
            return copy.deepcopy(meta)
        except FileNotFoundError:
            _MODELTRACE_META_CACHE = None
            return {"available": False, "repo": MODELTRACE_REPO}
        except Exception as e:
            return {"available": False, "repo": MODELTRACE_REPO, "error": str(e)}


def load_custom_bank() -> dict[str, Any]:
    try:
        data = json.loads(CUSTOM_BANK_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"models": {}}
    except (OSError, ValueError) as exc:
        raise ValueError("无法读取本地自建库，请检查 custom_bank.json") from exc
    if (not isinstance(data, dict) or not isinstance(data.get("models"), dict)
            or not all(isinstance(entry, dict) for entry in data["models"].values())):
        raise ValueError("本地自建库格式无效，请检查 custom_bank.json")
    return data


def safe_write_bytes(path: Path, data: bytes) -> None:
    """Safely write bytes even across Windows junctions/reparse points where os.replace can raise WinError 17."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp")
    try:
        tmp.write_bytes(data)
        # On Windows a concurrent replace can still hold the destination open.
        # Keep the fallback for cross-volume junctions inside the same lock.
        with _FILE_REPLACE_LOCK:
            for delay in (0.01, 0.03, 0.09, 0):
                try:
                    tmp.replace(path)
                    break
                except PermissionError:
                    if os.name != "nt" or not delay:
                        raise
                    time.sleep(delay)
                except OSError as exc:
                    if getattr(exc, "winerror", None) != 17 and exc.errno != errno.EXDEV:
                        raise
                    path.write_bytes(data)
                    break
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass


def ensure_writable_modeltrace_files() -> None:
    """Seed or upgrade DATA_DIR/modeltrace from bundled PyInstaller assets without clobbering a newer synced bank."""
    if not IS_FROZEN or not BUNDLED_MODELTRACE_DIR.exists():
        return
    MODELTRACE_DIR.mkdir(parents=True, exist_ok=True)
    src_bank = BUNDLED_MODELTRACE_DIR / "unified_bank.json"
    src_core = BUNDLED_MODELTRACE_DIR / "fingerprint-core.js"
    src_lic = BUNDLED_MODELTRACE_DIR / "LICENSE"
    dst_bank = MODELTRACE_DIR / "unified_bank.json"
    dst_core = MODELTRACE_DIR / "fingerprint-core.js"
    dst_lic = MODELTRACE_DIR / "LICENSE"

    with _MODELTRACE_LOCK:
        src_bank_bytes = src_bank.read_bytes() if src_bank.is_file() else b""
        src_core_bytes = src_core.read_bytes() if src_core.is_file() else b""
        src_ok, src_ts, _ = _parse_bank_meta_safe(src_bank_bytes)
        dst_ok, dst_ts = (False, 0.0)
        if dst_bank.is_file():
            try:
                dst_ok, dst_ts, _ = _parse_bank_meta_safe(dst_bank.read_bytes())
            except Exception:
                dst_ok, dst_ts = False, 0.0

        dst_core_bytes = b""
        if dst_core.is_file():
            try:
                dst_core_bytes = dst_core.read_bytes()
            except Exception:
                dst_core_bytes = b""
        dst_core_ok = _is_valid_modeltrace_core(dst_core_bytes)

        refresh_bank = src_ok and (
            not dst_bank.is_file()
            or not dst_ok
            or src_ts > dst_ts
        )
        refresh_core = bool(src_core_bytes) and (
            not dst_core.is_file()
            or not dst_core_ok
            or (src_ok and dst_ts <= src_ts and dst_core_bytes != src_core_bytes)
        )
        # Keep bundled core and bank paired when upgrading from an older bundled build.
        if refresh_bank and src_core_bytes:
            refresh_core = True
        if refresh_core and src_ok and dst_ts <= src_ts:
            refresh_bank = True

        if refresh_core:
            safe_write_bytes(dst_core, src_core_bytes)
        if refresh_bank:
            safe_write_bytes(dst_bank, src_bank_bytes)
        if src_lic.is_file() and (not dst_lic.is_file() or refresh_bank):
            try:
                safe_write_bytes(dst_lic, src_lic.read_bytes())
            except Exception:
                pass


def save_custom_bank(data: dict[str, Any]) -> None:
    safe_write_bytes(CUSTOM_BANK_PATH, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def modeltrace_sample_hash(nums: list[int]) -> str:
    return hashlib.sha256(",".join(map(str, nums)).encode("utf-8")).hexdigest()[:16]


def is_repeating_sample(nums: list[int]) -> bool:
    """Reject constant values and exact short loops, including a partial final loop."""
    return len(nums) >= 80 and any(
        all(nums[i] == nums[i - period] for i in range(period, len(nums)))
        for period in range(1, 9)
    )


def enroll_custom_bank_entry(body: dict[str, Any], return_stats: bool = False) -> Any:
    if not isinstance(body, dict):
        raise ValueError("请求体必须为 JSON 对象")
    model_id = str(body.get("model_id") or "").strip()
    if not model_id:
        raise ValueError("缺少 model_id")
    outputs = body.get("outputs")
    if outputs is None:
        outputs = []
    elif isinstance(outputs, str):
        outputs = [outputs]
    elif not isinstance(outputs, list):
        raise ValueError("outputs 必须为字符串数组")

    with _CUSTOM_BANK_LOCK:
        bank = load_custom_bank()
        merge = bool(body.get("merge", True))
        force = bool(body.get("force", False))
        canon_key = _strip_model_vendor_prefix(model_id) or model_id
        storage_key = model_id if model_id in bank["models"] else canon_key
        prev = bank["models"].get(storage_key)
        if prev is None:
            for k, v in bank["models"].items():
                if _strip_model_vendor_prefix(k) == canon_key:
                    storage_key, prev = k, v
                    break
        can_merge = merge and isinstance(prev, dict) and isinstance(prev.get("counts"), list) and len(prev["counts"]) == 355

        incoming_ph = str(body.get("protocol_hash") or "").strip()
        incoming_ret = _strip_model_vendor_prefix(str(body.get("returned_model") or ""))
        if can_merge and not force:
            prev_ph = str(prev.get("protocol_hash") or "").strip()
            if prev_ph and incoming_ph and prev_ph != incoming_ph:
                raise ValueError(f"协议指纹不一致（已有 #{prev_ph} vs 当前 #{incoming_ph}），为防污染已拒绝合并")
            prev_ret = _strip_model_vendor_prefix(str(prev.get("returned_model") or ""))
            if prev_ret and incoming_ret and prev_ret != incoming_ret and not _is_dated_model_alias(prev_ret, incoming_ret):
                raise ValueError(f"实返模型不一致（已有 {prev_ret} vs 当前 {incoming_ret}），已拒绝合并")

        prev_hashes = prev.get("sample_hashes") if (can_merge and isinstance(prev.get("sample_hashes"), list)) else []
        existing_hashes = set(prev_hashes)
        seen_batch: set[str] = set()
        all_nums: list[int] = []
        valid_rounds = 0
        skipped_duplicates = 0
        new_hashes: list[str] = []
        exp_counts = body.get("expected_counts") if isinstance(body.get("expected_counts"), list) else None
        raw_exp_single = body.get("expected_count")
        exp_single = int(raw_exp_single) if isinstance(raw_exp_single, int) and not isinstance(raw_exp_single, bool) and raw_exp_single > 0 else None
        for idx_o, txt in enumerate(outputs):
            exp_i = exp_single
            if exp_counts is not None and idx_o < len(exp_counts):
                cand_e = exp_counts[idx_o]
                if isinstance(cand_e, int) and not isinstance(cand_e, bool) and cand_e > 0:
                    exp_i = cand_e
            min_req_i = max(80, math.ceil(exp_i * 0.55)) if exp_i else 80
            nums = parse_modeltrace_numbers(str(txt or ""))
            if len(nums) < min_req_i or is_repeating_sample(nums):
                continue
            seq_hash = modeltrace_sample_hash(nums)
            if seq_hash in existing_hashes or seq_hash in seen_batch:
                skipped_duplicates += 1
                continue
            seen_batch.add(seq_hash)
            new_hashes.append(seq_hash)
            all_nums.extend(nums)
            valid_rounds += 1

        if can_merge and valid_rounds == 0 and skipped_duplicates > 0:
            stats = {"storage_key": storage_key, "added_rounds": 0, "skipped_duplicates": skipped_duplicates, "added_numbers": 0}
            return (bank, stats) if return_stats else bank
        if len(all_nums) < 80:
            raise ValueError(f"有效整数不足（新增 {len(all_nums)} 个，每轮至少 80 个且须达到目标的 55%，排除常量和短周期重复序列）")

        counts = [0] * 355
        for n in all_nums:
            if 1 <= n <= 355:
                counts[n - 1] += 1

        if can_merge:
            counts = [int(prev["counts"][i]) + counts[i] for i in range(355)]
            sample_rounds = int(prev.get("sample_rounds") or 0) + valid_rounds
            total_numbers = int(prev.get("total_numbers") or 0) + len(all_nums)
            sample_hashes = list(prev_hashes) + new_hashes
        else:
            sample_rounds = valid_rounds
            total_numbers = len(all_nums)
            sample_hashes = new_hashes

        bank["models"][storage_key] = {
            "model_id": storage_key,
            "source_provider": str(body.get("provider_name") or "OpenAI Official"),
            "returned_model": str(body.get("returned_model") or (prev.get("returned_model") if can_merge else "") or ""),
            "protocol_hash": incoming_ph or (str(prev.get("protocol_hash") or "") if can_merge else ""),
            "id_style": str(body.get("id_style") or (prev.get("id_style") if can_merge else "") or ""),
            "sample_rounds": sample_rounds,
            "total_numbers": total_numbers,
            "sample_hashes": sample_hashes[-200:],
            "counts": counts,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        save_custom_bank(bank)
        stats = {"storage_key": storage_key, "added_rounds": valid_rounds, "skipped_duplicates": skipped_duplicates, "added_numbers": len(all_nums)}
        return (bank, stats) if return_stats else bank


def sync_modeltrace_from_github(proxy_mode: str = "system", custom_proxy: str | None = None) -> dict[str, Any]:
    global _MODELTRACE_META_CACHE
    prev_meta = get_modeltrace_meta()
    prev_built_at = prev_meta.get("built_at", "")
    prev_ids = {m["id"] for m in (prev_meta.get("models") or [])}

    pool, active_proxy = make_http_pool(proxy_mode, custom_proxy)
    hdrs = {"User-Agent": "ccswitch-sniffer"}
    try:
        MODELTRACE_DIR.mkdir(parents=True, exist_ok=True)
        bank_url = f"{MODELTRACE_RAW_BASE}/static/data/unified_bank.json"
        core_url = f"{MODELTRACE_RAW_BASE}/static/fingerprint-core.js"

        r_bank = pool.request("GET", bank_url, headers=hdrs, timeout=urllib3.Timeout(connect=12, read=30))
        if r_bank.status != 200:
            raise RuntimeError(f"拉取 unified_bank.json 失败: HTTP {r_bank.status}")
        bank_ok, _bank_ts, parsed = _parse_bank_meta_safe(r_bank.data)
        if not bank_ok or parsed is None:
            raise RuntimeError("拉取的 unified_bank.json 格式或 v6_portable schema 无效")

        r_core = pool.request("GET", core_url, headers=hdrs, timeout=urllib3.Timeout(connect=12, read=25))
        if r_core.status != 200:
            raise RuntimeError(f"拉取 fingerprint-core.js 失败: HTTP {r_core.status}（已取消覆盖，避免库与引擎版本失配）")
        if not _is_valid_modeltrace_core(r_core.data):
            raise RuntimeError("拉取的 fingerprint-core.js 内容或导出接口无效（已取消覆盖，避免库与引擎版本失配）")

        with _MODELTRACE_LOCK:
            safe_write_bytes(MODELTRACE_CORE, r_core.data)
            safe_write_bytes(MODELTRACE_BANK, r_bank.data)
            _MODELTRACE_META_CACHE = None

        meta = get_modeltrace_meta()
        new_ids = {m["id"] for m in (meta.get("models") or [])}
        meta["proxy"] = active_proxy
        meta["synced_at"] = datetime.now(timezone.utc).isoformat()
        meta["prev_built_at"] = prev_built_at
        meta["changed"] = (meta.get("built_at", "") != prev_built_at) or (new_ids != prev_ids)
        meta["added_models"] = sorted(new_ids - prev_ids)
        meta["removed_models"] = sorted(prev_ids - new_ids)
        return meta
    finally:
        pool.clear()


_SVG_PRIMITIVE_TAGS = svg_motion.PRIMITIVES
_SVG_GRADIENT_TAGS = frozenset({"lineargradient", "radialgradient"})
_SVG_COLOR_RE = re.compile(
    r"""(?:fill|stroke|stop-color)\s*:\s*([^;"']+)""", re.IGNORECASE
)
_SVG_NAMED_COLORS = {
    "white": "#ffffff", "black": "#000000", "red": "#ff0000", "green": "#008000",
    "blue": "#0000ff", "yellow": "#ffff00", "orange": "#ffa500", "purple": "#800080",
    "pink": "#ffc0cb", "brown": "#a52a2a", "gray": "#808080", "grey": "#808080",
    "silver": "#c0c0c0", "cyan": "#00ffff", "aqua": "#00ffff", "magenta": "#ff00ff",
    "fuchsia": "#ff00ff", "navy": "#000080", "teal": "#008080", "olive": "#808000",
    "maroon": "#800000", "lime": "#00ff00", "gold": "#ffd700", "skyblue": "#87ceeb",
}


def _normalize_svg_color(val: str | None) -> str:
    if not val:
        return ""
    v = val.strip().lower()
    if not v or v in ("none", "transparent", "inherit", "currentcolor") or v.startswith("url("):
        return ""
    if v in _SVG_NAMED_COLORS:
        return _SVG_NAMED_COLORS[v]
    m_hex3 = re.fullmatch(r"#([0-9a-f]{3})", v)
    if m_hex3:
        h = m_hex3.group(1)
        return f"#{h[0]*2}{h[1]*2}{h[2]*2}"
    m_hex4 = re.fullmatch(r"#([0-9a-f]{3})([0-9a-f])", v)
    if m_hex4:
        if m_hex4.group(2) == "0":
            return ""
        if m_hex4.group(2) == "f":
            h = m_hex4.group(1)
            return f"#{h[0]*2}{h[1]*2}{h[2]*2}"
    m_hex8 = re.fullmatch(r"#([0-9a-f]{6})([0-9a-f]{2})", v)
    if m_hex8:
        if m_hex8.group(2) == "00":
            return ""
        if m_hex8.group(2) == "ff":
            return f"#{m_hex8.group(1)}"
    m_hex6 = re.fullmatch(r"#([0-9a-f]{6})", v)
    if m_hex6:
        return f"#{m_hex6.group(1)}"
    m_rgb = re.fullmatch(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", v)
    if m_rgb:
        r, g, b = (min(255, int(m_rgb.group(i))) for i in (1, 2, 3))
        return f"#{r:02x}{g:02x}{b:02x}"
    m_rgba = re.fullmatch(r"rgba\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d+(?:\.\d+)?|\.\d+)\s*\)", v)
    if m_rgba:
        try:
            alpha = float(m_rgba.group(4))
        except ValueError:
            return ""
        if alpha <= 0:
            return ""
        r, g, b = (min(255, int(m_rgba.group(i))) for i in (1, 2, 3))
        if alpha >= 1:
            return f"#{r:02x}{g:02x}{b:02x}"
        return f"rgba({r},{g},{b},{alpha:.2f})"
    if v.startswith(("rgb(", "rgba(")):
        return ""
    return re.sub(r"\s+", "", v)


def _first_svg(text: str) -> tuple[int, str] | None:
    """Match the outer SVG, including nested viewports, as in the gallery."""
    depth = 0
    for token in re.finditer(r'<!\[CDATA\[[\s\S]*?\]\]>|</?svg(?=[\s/>])[^>]*>', text, re.I):
        tag = token.group()
        if tag.startswith('<!'):
            continue
        if tag.startswith('</'):
            if not depth:
                continue
            depth -= 1
        else:
            if not depth:
                start = token.start()
            if not tag.endswith('/>'):
                depth += 1
        if depth == 0:
            return start, text[start:token.end()]
    return None


def _has_valid_viewbox(vb: str) -> bool:
    parts = [p for p in re.split(r"[\s,]+", (vb or "").strip()) if p]
    if len(parts) != 4:
        return False
    try:
        _x, _y, vw, vh = (float(p) for p in parts)
        return vw > 0 and vh > 0
    except ValueError:
        return False


def extract_and_analyze_svg(output_text: str, require_animation: bool = False) -> dict[str, Any]:
    """Extract <svg>...</svg> from model output and compute structural quality metrics."""
    raw = (output_text or "").strip()
    candidate = re.sub(r"<!--[\s\S]*?-->", "", raw)
    normalized_from = ""
    if re.search(r"<svg:svg\b", candidate, re.I):
        candidate = re.sub(r"<(/?)svg:", r"<\1", candidate, flags=re.I)
        normalized_from = "svg_prefix"
    m = _first_svg(candidate)
    if not m and re.search(r"&lt;\s*(?:svg:)?svg\b", candidate, re.I):
        candidate = re.sub(r"<(/?)svg:", r"<\1", html.unescape(candidate), flags=re.I)
        candidate = re.sub(r"<!--[\s\S]*?-->", "", candidate)
        normalized_from = "html_escaped"
        m = _first_svg(candidate)
    has_open = bool(re.search(r"<svg\b", candidate, re.I))
    mode = {"score_version": 4, "require_animation": require_animation}
    if not m:
        if has_open:
            err_msg = "SVG 未闭合（可能触发截断或超长）"
        elif not raw:
            err_msg = "输出为空，未返回任何正文"
        else:
            err_msg = "未检测到 <svg> 标签"
        has_script_raw = bool(re.search(r"<script\b", re.sub(r"<!--[\s\S]*?-->", "", raw), flags=re.IGNORECASE))
        return {
            "has_svg": False,
            "truncated": has_open,
            "valid_xml": False,
            "has_viewbox": False,
            "no_markdown_fence": not raw.startswith("```"),
            "normalized_from": normalized_from,
            "primitives": 0,
            "primitive_types": 0,
            "paths": 0,
            "circles": 0,
            "curves": 0,
            "groups": 0,
            "gradients": 0,
            "colors": 0,
            **mode,
            **svg_motion.analyze_motion(None, set(), ""),
            "has_script": has_script_raw,
            "byte_len": 0,
            "score": 5 if has_open else 0,
            "score_breakdown": {"partial": 5 if has_open else 0},
            "tier": "F 截断/残缺" if has_open else "F 无有效SVG",
            "tier_class": "red",
            "parse_error": err_msg,
        }

    start, svg_str = m
    svg_no_comments = re.sub(r"<!--[\s\S]*?-->", "", svg_str)
    no_fence = not raw.startswith("```")
    valid_xml = False
    parse_error = ""
    root = None
    if re.search(r"<!\s*ENTITY\b", candidate[:start], flags=re.IGNORECASE) or re.search(r"<!\s*ENTITY\b", svg_str, flags=re.IGNORECASE):
        parse_error = "禁止 SVG DTD ENTITY 声明"
    else:
        try:
            root = ET.fromstring(svg_str)
            valid_xml = True
        except ET.ParseError as e:
            parse_error = str(e)
            # Retry with xlink namespace if model used xlink:href without declaring xmlns:xlink
            if "unbound prefix" in parse_error.lower() and "xmlns:xlink" not in svg_str:
                patched = re.sub(
                    r"<svg\b",
                    '<svg xmlns:xlink="http://www.w3.org/1999/xlink"',
                    svg_str,
                    count=1,
                    flags=re.IGNORECASE,
                )
                try:
                    root = ET.fromstring(patched)
                    valid_xml = True
                    parse_error = ""
                except ET.ParseError as e2:
                    parse_error = str(e2)

    primitives = 0
    primitive_kinds: set[str] = set()
    paths = 0
    circles = 0
    lines_count = 0
    curves = 0
    drawing_bytes = 0
    groups = 0
    gradients = 0
    visible = svg_motion.drawable_elements(root) if root is not None else set()
    style_texts: list[str] = []
    colors: set[str] = set()
    has_viewbox = False
    # Check only inside the extracted SVG (after stripping XML comments), never prose outside </svg>.
    has_script = bool(re.search(r"<script\b", svg_no_comments, flags=re.IGNORECASE))

    def _add_color(val: str | None) -> None:
        norm = _normalize_svg_color(val)
        if norm:
            colors.add(norm)

    if root is not None:
        root_attrs_low = {k.lower().split("}")[-1]: v for k, v in root.attrib.items()}
        vb = (root_attrs_low.get("viewbox") or "").strip()
        has_viewbox = _has_valid_viewbox(vb)

        for elem in root.iter():
            tag = elem.tag.split("}")[-1].lower() if isinstance(elem.tag, str) else ""
            if elem not in visible and tag not in _SVG_GRADIENT_TAGS and tag not in ("stop", "style"):
                continue
            # Size reflects drawing geometry. Scripts, padding, SMIL and keyframes earn no extra structure points.
            if elem in visible:
                drawing_bytes += len(tag) + 3
                for key, value in elem.attrib.items():
                    if key in ("d", "points", "x", "y", "cx", "cy", "r", "rx", "ry", "x1", "y1", "x2", "y2",
                               "width", "height", "viewBox", "transform", "fill", "stroke", "stroke-width"):
                        drawing_bytes += len(key) + 4 + len(" ".join(value.split()).encode("utf-8"))
            if tag in _SVG_PRIMITIVE_TAGS:
                primitives += 1
                primitive_kinds.add(tag)
            if tag == "path":
                paths += 1
                d_attr = elem.attrib.get("d") or ""
                curves += len(re.findall(r"[CcQqSsTtAa]", d_attr))
            elif tag in ("circle", "ellipse"):
                circles += 1
            elif tag == "line":
                lines_count += 1
            elif tag == "g":
                groups += 1
            elif tag in _SVG_GRADIENT_TAGS:
                gradients += 1
            elif tag == "style":
                st = "".join(elem.itertext())
                if st:
                    style_texts.append(st)

            for ak, av in elem.attrib.items():
                ak_low = ak.lower().split("}")[-1]
                if ak_low in ("fill", "stroke", "stop-color"):
                    _add_color(av)
                elif ak_low == "style" and av:
                    clean_av = re.sub(r"/\*[\s\S]*?\*/", "", av)
                    for cm in _SVG_COLOR_RE.finditer(clean_av):
                        _add_color(cm.group(1))
    else:
        # Fallback regex metrics when XML has minor syntax errors (strip XML comments first)
        vbm = re.search(r"""\bviewBox\s*=\s*(?:"([^"]*)"|'([^']*)')""", svg_no_comments, re.IGNORECASE)
        has_viewbox = _has_valid_viewbox((vbm.group(1) or vbm.group(2)) if vbm else "")
        for tm in re.finditer(r"<(path|circle|ellipse|rect|polygon|polyline|line)\b", svg_no_comments, re.I):
            primitives += 1
            kind = tm.group(1).lower()
            primitive_kinds.add(kind)
            if kind == "path":
                paths += 1
            elif kind in ("circle", "ellipse"):
                circles += 1
            elif kind == "line":
                lines_count += 1
        for dm in re.finditer(r"""<path\b[^>]*\bd\s*=\s*(?:"([^"]*)"|'([^']*)')""", svg_no_comments, re.I):
            curves += len(re.findall(r"[CcQqSsTtAa]", dm.group(1) or dm.group(2) or ""))
        for cm in re.finditer(r"""\b(?:fill|stroke|stop-color)\s*=\s*(?:"([^"]*)"|'([^']*)')""", svg_no_comments, re.I):
            _add_color(cm.group(1) or cm.group(2))
        groups = len(re.findall(r"<g\b", svg_no_comments, re.I))
        gradients = len(re.findall(r"<(?:linearGradient|radialGradient)\b", svg_no_comments, re.I))
        style_texts = re.findall(r"<style\b[^>]*>([\s\S]*?)</style>", svg_no_comments, re.I)
        style_attrs = re.findall(r"""\bstyle\s*=\s*"([^"]*)"|\bstyle\s*=\s*'([^']*)'""", svg_no_comments, re.I)
        style_attrs = [a or b for a, b in style_attrs]
        for sa in style_attrs:
            for cm in _SVG_COLOR_RE.finditer(re.sub(r"/\*[\s\S]*?\*/", "", sa)):
                _add_color(cm.group(1))

    css_blob = "\n".join(style_texts)
    clean_css_for_colors = re.sub(r"/\*[\s\S]*?\*/", "", css_blob)
    for cm in _SVG_COLOR_RE.finditer(svg_motion.without_keyframes(clean_css_for_colors)):
        _add_color(cm.group(1))
    motion = svg_motion.analyze_motion(root, visible, clean_css_for_colors)
    has_animation = motion["has_animation"]
    primitive_types = len(primitive_kinds)

    score_breakdown: dict[str, int] = {}
    if not valid_xml:
        score = min(25, 10 + min(15, primitives))
        score_breakdown["partial"] = score
        tier = "F XML语法错误"
        tier_class = "red"
    else:
        def _log_pts(val: float, cap: float, max_pts: int) -> int:
            if val <= 0:
                return 0
            return int(round(max_pts * min(1.0, math.log1p(val) / math.log1p(cap))))

        base_pts = 8 + (2 if has_viewbox else 0)
        # Down-weight uniform line spam (e.g. 50 vertical lines) unless accompanied by diverse shapes or curves.
        non_line_prims = max(0, primitives - lines_count)
        counted_prims = non_line_prims + min(lines_count, max(4, non_line_prims * 2))
        prim_pts = _log_pts(counted_prims, 180.0, 28)
        curve_pts = _log_pts(curves, 250.0, 22)
        group_pts = _log_pts(groups, 18.0, 8)
        type_pts = min(5, max(0, primitive_types - 1))
        color_pts = _log_pts(len(colors), 24.0, 10)
        if primitive_types <= 1 and curves == 0:
            color_pts = min(color_pts, 4)
        grad_pts = _log_pts(gradients, 6.0, 5)
        wheel_pts = 2 if circles >= 2 else 0
        size_pts = _log_pts(drawing_bytes / 200.0, 120.0, 10)

        score_breakdown = {
            "base": base_pts,
            "primitives": prim_pts,
            "curves": curve_pts,
            "groups": group_pts,
            "diversity": type_pts,
            "colors": color_pts,
            "gradients": grad_pts,
            "wheels": wheel_pts,
            "size": size_pts,
        }
        structure = sum(score_breakdown.values())
        # Empty drawings and low-diversity dumps cannot gain points from markup alone.
        cap = 0 if not visible else (42 if primitive_types <= 1 and curves == 0 else 100)
        if structure > cap:
            score_breakdown["cap"] = cap - structure
            structure = cap
        # Playback is a separate diagnostic, never a bonus for structural complexity.
        score = structure

        if not visible:
            tier, tier_class = "F 无可见图形", "red"
        elif require_animation and not has_animation:
            tier, tier_class = "无动画信号", "amber"
        elif score >= 85:
            tier, tier_class = "S 高复杂", "green"
        elif score >= 68:
            tier, tier_class = "A 较丰富", "accent"
        elif score >= 45:
            tier, tier_class = "B 基础", "amber"
        else:
            tier, tier_class = "C 极简", "red"

    return {
        "has_svg": True,
        "truncated": False,
        "valid_xml": valid_xml,
        "has_viewbox": has_viewbox,
        "no_markdown_fence": no_fence,
        "normalized_from": normalized_from,
        "primitives": primitives,
        "primitive_types": primitive_types,
        "paths": paths,
        "circles": circles,
        "curves": curves,
        "groups": groups,
        "gradients": gradients,
        "colors": len(colors),
        **mode,
        **motion,
        "has_script": has_script,
        "byte_len": len(svg_str.encode("utf-8")),
        "score": score,
        "score_breakdown": score_breakdown,
        "tier": tier,
        "tier_class": tier_class,
        "parse_error": parse_error[:180],
    }


def evaluate_probe_checks(
    probe_id: str,
    output_text: str,
    *,
    expected_count: int | None = None,
    truncated: bool = False,
    svg_meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    text = (output_text or "").strip()
    checks: list[dict[str, Any]] = []
    if probe_id == "modeltrace_v6":
        nums = parse_modeltrace_numbers(text)
        cnt = len(nums)
        has_exp = isinstance(expected_count, int) and not isinstance(expected_count, bool) and expected_count > 0
        min_req = max(80, math.ceil(expected_count * 0.55)) if has_exp else 80
        checks.append({
            "name": f"有效整数数量 (>={min_req})",
            "passed": cnt >= min_req,
            "detail": f"{cnt} 个" if not has_exp else f"{cnt}/{min_req} 个",
        })
        checks.append({
            "name": "完整序列达标 (>=260)",
            "passed": cnt >= 260,
            "detail": f"{cnt} 个",
        })
        repeating = is_repeating_sample(nums)
        if has_exp or truncated or repeating:
            checks.append({
                "name": "回答未截断且达标",
                "passed": not truncated and cnt >= min_req and not repeating,
                "detail": "已截断" if truncated else "常量或短周期重复序列" if repeating else (
                    f"通过 ({cnt}/{expected_count})" if cnt >= min_req else f"不足 ({cnt}/{min_req})"
                ),
            })
        return checks
    if probe_id == "fingerprint_std":
        non_empty_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        kv_lines: dict[str, str] = {}
        line_labels: list[str] = []
        for ln in non_empty_lines:
            ml = re.match(r"^(?:\*\*)?(CALC|REV|FIB|SUMMARY)(?:\*\*)?\s*[:：]\s*(.*)$", ln)
            if ml:
                lbl = ml.group(1)
                line_labels.append(lbl)
                kv_lines[lbl] = ml.group(2).strip().strip("`")
        calc_raw = kv_lines.get("CALC", "")
        checks.append({
            "name": "精确计算 (35004)",
            "passed": calc_raw in ("35004", "35,004"),
            "detail": calc_raw[:24] if "CALC" in kv_lines else "缺少 CALC: 行",
        })
        rev_src = kv_lines.get("REV", "").strip().strip("`'\"")
        checks.append({
            "name": "字符串反转 (6202-HCNEB-XEDOC)",
            "passed": "REV" in kv_lines and rev_src == "6202-HCNEB-XEDOC",
            "detail": rev_src[:24] if "REV" in kv_lines else "缺少 REV: 行",
        })
        fib_norm = re.sub(r"\s+", "", kv_lines.get("FIB", ""))
        checks.append({
            "name": "斐波那契前10项",
            "passed": fib_norm.replace("，", ",") == "0,1,1,2,3,5,8,13,21,34",
            "detail": fib_norm[:32] if "FIB" in kv_lines else "缺少 FIB: 行",
        })
        checks.append({
            "name": "4行格式遵循",
            "passed": len(non_empty_lines) == 4 and line_labels == ["CALC", "REV", "FIB", "SUMMARY"],
            "detail": f"{len(non_empty_lines)}行 · {','.join(line_labels) or '无标签'}",
        })
        sum_val = kv_lines.get("SUMMARY", "")
        clauses = [c.strip() for c in re.split(r"[;；]", sum_val) if c.strip()]
        clause_lens = [_content_char_count(c) for c in clauses]
        len_ok = len(clauses) == 3 and all(25 <= n <= 35 for n in clause_lens)
        checks.append({
            "name": "SUMMARY 3句结构",
            "passed": len_ok,
            "detail": f"{len(clauses)}句" + (f" ({'/'.join(str(n) for n in clause_lens)}字)" if clauses else ""),
        })
    elif probe_id == "speed_fast":
        step_matches = re.findall(r"(?m)^[ \t]*(?:\*\*)?(\d+)[.、)）．](?:\*\*)?[ \t]*(\S[^\r\n]*)$", text)
        complete = [num for num, _ in step_matches] == list("123456")
        checks.append({
            "name": "6条步骤完整度",
            "passed": complete,
            "detail": "按序 6 条" if complete else "编号缺失、重复或乱序",
        })
        upper_txt = text.upper()
        # Use ASCII boundaries so terms embedded in Chinese text (e.g. "完成DNS解析") match properly.
        missing_terms = [k for k in ("DNS", "TCP", "TLS", "SSE") if not re.search(rf"(?<![A-Za-z0-9_]){k}(?![A-Za-z0-9_])", upper_txt)]
        checks.append({
            "name": "核心网络术语",
            "passed": not missing_terms,
            "detail": "齐全" if not missing_terms else f"缺 {','.join(missing_terms)}",
        })
        step_lens = [_content_char_count(content) for _, content in step_matches]
        checks.append({
            "name": "步骤字数 (16-24字)",
            "passed": complete and all(16 <= n <= 24 for n in step_lens),
            "detail": f"{min(step_lens)}~{max(step_lens)}字" if step_lens else "未找到编号条目",
        })
    elif probe_id == "identity_deep":
        parsed = None
        clean = text
        if clean.startswith("```"):
            clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", clean, flags=re.S)
        try:
            def unique_object(pairs):
                obj = dict(pairs)
                if len(obj) != len(pairs):
                    raise ValueError("重复 JSON 字段")
                return obj
            parsed = json.loads(clean, object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            parsed = None
        expected_keys = {"math", "r_count", "sorted_versions", "bug_line", "style_sig"}
        checks.append({
            "name": "严格纯 JSON 格式",
            "passed": isinstance(parsed, dict) and set(parsed) == expected_keys and not text.startswith("```"),
        })
        if isinstance(parsed, dict):
            mv = parsed.get("math")
            checks.append({
                "name": "算术 (47*83-19*29=3350)",
                "passed": isinstance(mv, int) and not isinstance(mv, bool) and mv == 3350,
                "detail": str(mv),
            })
            rv = parsed.get("r_count")
            # "strawberry-raspberry" -> st[r]awbe[rr]y-[r]aspbe[rr]y = 6 r's
            checks.append({
                "name": "字母 r 计数 (6)",
                "passed": isinstance(rv, int) and not isinstance(rv, bool) and rv == 6,
                "detail": str(rv),
            })
            sv = parsed.get("sorted_versions")
            checks.append({
                "name": "语义化版本排序",
                "passed": sv == ["v0.9.9", "v1.2.9", "v1.2.10", "v1.10.2"],
                "detail": str(sv),
            })
            bug = parsed["bug_line"].strip() if isinstance(parsed.get("bug_line"), str) else ""
            bug_compact = re.sub(r"\s+", "", bug)
            bug_cjk = len(re.findall(r"[\u4e00-\u9fff]", bug_compact))
            has_bug_kw = (any(w in bug for w in ("默认", "缺省", "列表", "参数"))
                          and any(w in bug for w in ("可变", "共享", "复用", "共用", "累积", "污染")))
            has_neg = any(neg in bug.lower() for neg in ("没有", "无缺陷", "无问题", "不存在", "not a bug", "no bug"))
            checks.append({
                "name": "可变默认参数缺陷识别",
                "passed": has_bug_kw and not has_neg and 0 < bug_cjk <= 12 and len(bug_compact) <= 16,
                "detail": f"{bug[:24]} ({bug_cjk}汉字)",
            })
            sig = parsed.get("style_sig")
            sig_chars = _content_char_count(sig) if isinstance(sig, str) else 0
            has_cjk = bool(re.search(r"[\u4e00-\u9fff]", sig or "")) if isinstance(sig, str) else False
            checks.append({
                "name": "style_sig 字数 (20-30字)",
                "passed": has_cjk and 20 <= sig_chars <= 30,
                "detail": f"{sig_chars}字(不含标点)" if isinstance(sig, str) else "缺失",
            })
        else:
            checks.append({"name": "JSON 解析校验", "passed": False, "detail": "解析失败"})
    elif probe_id in ("pelican_svg", "pelican_svg_anim"):
        # The unified probe defaults to animation. Custom prompts pass precomputed metadata.
        meta = svg_meta if svg_meta is not None else extract_and_analyze_svg(output_text, require_animation=True)
        req_anim = meta["require_animation"]
        checks.append({
            "name": "完整 <svg> 标签",
            "passed": meta["has_svg"],
            "detail": "已截断" if meta["truncated"] else f"{meta['byte_len']} B",
        })
        checks.append({
            "name": "合法 XML 结构",
            "passed": meta["valid_xml"],
            "detail": meta["parse_error"][:32] if meta["parse_error"] else "通过",
        })
        checks.append({
            "name": "标准 viewBox",
            "passed": meta["has_viewbox"],
        })
        checks.append({
            "name": "图形元素丰富度",
            "passed": (meta["primitive_types"] >= 2 or meta["curves"] >= 4) and (
                meta["primitives"] >= 12 or meta["primitives"] + meta["curves"] // 2 >= 18
            ),
            "detail": f"{meta['primitives']}图元({meta['primitive_types']}类) / {meta['paths']}路径",
        })
        checks.append({
            "name": "曲线与配色细节",
            "passed": meta["curves"] >= 4 and meta["colors"] >= 4,
            "detail": f"{meta['curves']}曲线 / {meta['colors']}色" + (f" / {meta['gradients']}渐变" if meta["gradients"] else ""),
        })
        checks.append({
            "name": "SVG 结构复杂度",
            "passed": meta["score"] >= 55,
            "detail": f"{meta['score']}分 · {meta['tier']}",
        })
        if req_anim:
            anim_detail = (
                f"{meta['smil_anims']} SMIL / {meta['bound_css_anims']} CSS绑定" + (" · 无限循环" if meta["has_loop"] else " · 未无限循环")
                if meta["has_animation"]
                else (
                    "animation: none 未实际播放（存在 @keyframes）"
                    if meta["animation_none_only"]
                    else ("CSS 未绑定或无有效变化" if meta["css_keyframes"] else "未检测到有效动画")
                )
            )
            checks.append({
                "name": "纯矢量循环动画",
                "passed": meta["has_loop"],
                "detail": anim_detail,
            })
        if req_anim or meta["has_script"]:
            checks.append({
                "name": "无 <script> 脚本",
                "passed": not meta["has_script"],
                "detail": "检测到 <script>（默认剥离，可在画廊开启沙箱播放）" if meta["has_script"] else "安全",
            })
    return checks


def _discard_response(resp: Any) -> None:
    """Close and release a streaming urllib3 response so unread bodies never poison keep-alive connections."""
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass
    release_fn = getattr(resp, "release_conn", None)
    if callable(release_fn):
        try:
            release_fn()
        except Exception:
            pass


def make_http_pool(proxy_mode: str, custom_proxy: str | None) -> tuple[urllib3.PoolManager, str]:
    proxy_url: str | None = None
    if proxy_mode == "system":
        proxy_url = get_system_proxy()
    elif proxy_mode == "custom" and custom_proxy:
        proxy_url = custom_proxy.strip()
        if proxy_url and "://" not in proxy_url:
            proxy_url = "http://" + proxy_url
    elif proxy_mode == "direct":
        proxy_url = None

    if proxy_url:
        pool = urllib3.ProxyManager(
            proxy_url,
            cert_reqs="CERT_NONE",
            retries=False,
            maxsize=16,
        )
        return pool, proxy_url
    pool = urllib3.PoolManager(
        cert_reqs="CERT_NONE",
        retries=False,
        maxsize=16,
    )
    return pool, "direct"


def build_candidate_urls(provider: dict[str, Any], model="") -> list[str]:
    base = provider["base_url"].rstrip("/")
    if provider["wire_api"] in ("messages", "chat", "gemini"):
        return adapters.endpoints(base, provider["wire_api"], model)
    if provider["auth_type"] == "chatgpt_oauth" and "chatgpt.com" in base:
        return [f"{base}/responses"]
    if base.endswith("/responses"):
        return [base]
    if base.endswith("/v1"):
        return [f"{base}/responses"]
    # Codex CLI appends /responses directly, some relays require /v1/responses
    return [f"{base}/responses", f"{base}/v1/responses"]


def build_request_payload(
    model: str,
    instructions: str,
    prompt: str,
    reasoning_effort: str | None,
    include_reasoning: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": prompt,
                    }
                ],
            }
        ],
        "stream": True,
        "store": False,
    }
    if instructions:
        payload["instructions"] = instructions
    if include_reasoning and reasoning_effort and reasoning_effort not in ("auto", "default", "off"):
        payload["reasoning"] = {"effort": reasoning_effort}
    return payload


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("thought"):
                    continue
                if item.get("type") in ("thinking", "redacted_thinking", "reasoning", "refusal"):
                    continue
                t = item.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts)
    return ""


def _extract_responses_output_text(robj: dict[str, Any]) -> str:
    out_txt = robj.get("output_text")
    if isinstance(out_txt, str) and out_txt:
        return out_txt
    out_items = robj.get("output")
    if isinstance(out_items, list):
        parts: list[str] = []
        for it in out_items:
            if not isinstance(it, dict) or it.get("type") == "reasoning":
                continue
            txt = _extract_text_from_content(it.get("content"))
            if not txt and isinstance(it.get("text"), str):
                txt = it["text"]
            if txt:
                parts.append(txt)
        return "".join(parts)
    return ""


def _extract_responses_refusal(robj: dict[str, Any]) -> str:
    out_items = robj.get("output")
    if not isinstance(out_items, list):
        return ""
    parts: list[str] = []
    for it in out_items:
        if not isinstance(it, dict):
            continue
        for c in it.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "refusal" and c.get("refusal"):
                parts.append(str(c["refusal"]))
    return "".join(parts)


def _parse_max_tokens_limit(err_text: str, current: int) -> int | None:
    patterns = (
        r"(?:maximum|max(?:imum)?\s+allowed|at\s+most|less\s+than\s+or\s+equal\s+to|up\s+to|<=)\D{0,20}(\d{3,6})",
        r"range\s*\[?\s*\d+\s*,\s*(\d{3,6})\s*\]?",
        r"exceeds?\D{0,35}(\d{3,6})",
    )
    vals: list[int] = []
    for pat in patterns:
        for m in re.finditer(pat, err_text or "", flags=re.IGNORECASE):
            v = int(m.group(1))
            if 512 <= v < current:
                vals.append(v)
    if vals:
        return min(vals)
    if current > 8192:
        return 8192
    if current > 4096:
        return 4096
    return None


def iter_sse_blocks(chunks: Iterable[bytes]) -> Iterator[str]:
    """Split on blank lines without repeatedly scanning the growing event or copying its tail."""
    partial = bytearray()
    lines: list[bytes] = []
    for chunk in chunks:
        if not chunk:
            continue
        parts = chunk.split(b"\n")
        tail = parts.pop()
        for line in parts:
            if partial:
                partial.extend(line)
                line = bytes(partial)
                partial.clear()
            line = line.removesuffix(b"\r")
            if line:
                lines.append(line)
            elif lines:
                yield b"\n".join(lines).decode("utf-8", "replace")
                lines.clear()
        partial.extend(tail)
    if partial:
        lines.append(bytes(partial))
    if lines:
        yield b"\n".join(lines).decode("utf-8", "replace")


def run_provider_benchmark(
    provider: dict[str, Any],
    req_cfg: dict[str, Any],
    emit: Any,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    """Execute a live streaming benchmark against one provider."""
    secrets = provider.get("_secrets") or {}
    codex_ver = get_codex_client_version()

    if not provider["has_credential"]:
        emit({"type": "error", "error": "该厂商未配置 API Key 或 OAuth Token"})
        return

    probe_id = str(req_cfg.get("probe_id") or "modeltrace_v6")
    expected_count: int | None = None
    if probe_id == "modeltrace_v6":
        probe = PROBES["modeltrace_v6"]
        raw_inst = req_cfg.get("instructions")
        instructions = str(raw_inst).strip() if isinstance(raw_inst, str) and raw_inst.strip() else probe["instructions"]
        prompt, expected_count = generate_modeltrace_prompt(
            round_index=req_cfg.get("mt_round_index"),
            batch_seed=req_cfg.get("mt_batch_seed"),
        )
    elif probe_id in PROBES:
        probe = PROBES[probe_id]
        instructions = probe["instructions"]
        custom_prompt = str(req_cfg.get("prompt") or "").strip()
        prompt = custom_prompt if (probe_id == "pelican_svg" and custom_prompt) else probe["prompt"]
    else:
        instructions = "You are a concise, precise assistant."
        prompt = str(req_cfg.get("prompt") or "").strip() or PROBES["fingerprint_std"]["prompt"]

    model_override = str(req_cfg.get("model") or "").strip()
    wire_fallback_model = (
        "claude-sonnet-4-6" if provider.get("wire_api") == "messages"
        else ("gemini-2.5-flash" if provider.get("wire_api") == "gemini" else "gpt-5.3-codex")
    )
    model = model_override if model_override else (provider["default_model"] or next(iter(provider.get("synced_models") or []), "") or next(iter(provider.get("catalog_models") or []), "") or wire_fallback_model)

    raw_effort = req_cfg.get("reasoning_effort")
    if probe_id == "modeltrace_v6" and (raw_effort is None or str(raw_effort).strip() == ""):
        # Default ModelTrace to native model reasoning setting (omit reasoning.effort).
        effort_override = ""
        reasoning_effort = ""
    else:
        effort_override = str(raw_effort or "auto").strip()
        if effort_override == "auto":
            reasoning_effort = provider.get("reasoning_effort") or ""
        elif effort_override == "off":
            reasoning_effort = ""
        else:
            reasoning_effort = effort_override

    timeout_s = _safe_timeout(req_cfg.get("timeout_s"), default=90.0, lo=5.0, hi=600.0)
    proxy_mode = str(req_cfg.get("proxy_mode") or "system")
    custom_proxy = str(req_cfg.get("proxy_url") or "")

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Accept-Encoding": "identity",
        "User-Agent": f"codex_cli_rs/{codex_ver} (Windows; x86_64)",
        "originator": "codex_cli_rs",
        "OpenAI-Beta": "responses=experimental",
    }

    requested_reasoning_effort = reasoning_effort
    wire = provider["wire_api"]
    if wire in ("messages", "chat", "gemini"):
        reasoning_effort = ""
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream", "Accept-Encoding": "identity"}
    if wire == "messages":
        headers["anthropic-version"] = "2023-06-01"
    # Merge provider's custom http_headers from cc-switch TOML (case-insensitive override)
    custom_hdrs = secrets.get("http_headers") if isinstance(secrets.get("http_headers"), dict) else {}
    for hk, hv in custom_hdrs.items():
        _set_header_ci(headers, str(hk), str(hv))

    if wire == "messages" and provider["auth_type"] == "api_key":
        _set_header_ci(headers, "x-api-key", str(secrets["api_key"]))
    elif wire == "gemini":
        _set_header_ci(headers, "x-goog-api-key", str(secrets["api_key"]))
    elif provider["auth_type"] == "chatgpt_oauth":
        _set_header_ci(headers, "Authorization", f"Bearer {secrets['access_token']}")
        if secrets.get("account_id"):
            _set_header_ci(headers, "chatgpt-account-id", str(secrets["account_id"]))
    else:
        _set_header_ci(headers, "Authorization", f"Bearer {secrets['api_key']}")
    pool, active_proxy = make_http_pool(proxy_mode, custom_proxy)
    candidate_urls = build_candidate_urls(provider, model)

    emit({
        "type": "status",
        "stage": "connecting",
        "model": model,
        "proxy": active_proxy,
        "endpoint": candidate_urls[0],
    })

    resp = None
    used_url = candidate_urls[0]
    fallback_notes: list[str] = []
    t_first_attempt_start = 0.0
    attempt_count = 0
    t_start = 0.0
    t_headers = 0.0
    include_reasoning = True

    if wire in ("messages", "chat", "gemini") and effort_override not in ("auto", "off", "") and requested_reasoning_effort:
        fallback_notes.append(f"{wire} 协议不透传 reasoning.effort（已请求 {requested_reasoning_effort}），按服务端默认推理强度执行")

    msg_max_tokens = 16384 if probe_id in ("pelican_svg", "pelican_svg_anim", "modeltrace_v6") else 4096
    used_max_tokens = msg_max_tokens if wire in ("messages", "gemini") else None
    seen_max_tokens: set[int] = {msg_max_tokens}

    try:
        attempt_plan: list[tuple[str, bool, int, bool]] = [(u, True, msg_max_tokens, True) for u in candidate_urls]
        idx = 0
        while idx < len(attempt_plan):
            if cancel_event is not None and cancel_event.is_set():
                return
            url, use_reasoning, cur_max_tokens, use_include_usage = attempt_plan[idx]
            idx += 1
            attempt_count += 1
            used_url = url
            used_max_tokens = cur_max_tokens if wire in ("messages", "gemini") else None
            payload = adapters.payload_for(
                wire, model, instructions, prompt,
                max_tokens=cur_max_tokens,
                include_usage=use_include_usage,
            ) if wire in (
                "messages", "chat", "gemini"
            ) else build_request_payload(
                model=model,
                instructions=instructions,
                prompt=prompt,
                reasoning_effort=reasoning_effort,
                include_reasoning=use_reasoning,
            )
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            t_start = time.perf_counter()
            if t_first_attempt_start == 0.0:
                t_first_attempt_start = t_start
            try:
                r = pool.request(
                    "POST",
                    url,
                    body=body_bytes,
                    headers=headers,
                    redirect=False, preload_content=False,
                    timeout=urllib3.Timeout(connect=min(20.0, timeout_s), read=timeout_s),
                )
            except Exception as e:
                err_str = f"连接失败: {type(e).__name__}: {e}"
                emit({
                    "type": "error",
                    "error_tag": classify_error(None, err_str),
                    "error": err_str,
                    "endpoint": used_url,
                    "proxy": active_proxy,
                    "total_ms": round((time.perf_counter() - t_start) * 1000, 1),
                    "retry_overhead_ms": round(max(0.0, (t_start - t_first_attempt_start) * 1000.0), 1) if t_first_attempt_start else 0.0,
                    "attempt_count": attempt_count,
                    "fallback_notes": fallback_notes,
                })
                return

            t_headers = time.perf_counter()

            # Auto-fallback from /responses to /v1/responses on 404/405
            if r.status in (404, 405) and idx < len(attempt_plan):
                _discard_response(r)
                fallback_notes.append(f"{url} 返回 HTTP {r.status}，已自动尝试下一个接口地址")
                continue

            # Auto-fallback if provider rejects reasoning, high max_tokens, or stream_options with HTTP 400
            if r.status == 400 and (
                (use_reasoning and reasoning_effort)
                or (wire in ("messages", "gemini") and cur_max_tokens > 4096)
                or (wire == "chat" and use_include_usage)
            ):
                err_preview = r.read(4096).decode("utf-8", errors="replace")
                _discard_response(r)
                err_low = err_preview.lower()
                if use_reasoning and reasoning_effort and ("reasoning" in err_low or "effort" in err_low):
                    fallback_notes.append("服务端不支持 reasoning.effort 参数，已自动移除并重试")
                    include_reasoning = False
                    attempt_plan.insert(idx, (url, False, cur_max_tokens, use_include_usage))
                    continue
                if wire == "chat" and use_include_usage and ("stream_options" in err_low or "include_usage" in err_low):
                    fallback_notes.append("服务端不支持 stream_options.include_usage，已自动移除并重试")
                    attempt_plan.insert(idx, (url, use_reasoning, cur_max_tokens, False))
                    continue
                if wire in ("messages", "gemini") and cur_max_tokens > 4096 and any(
                    k in err_low for k in ("max_tokens", "max tokens", "max_output_tokens", "maxoutputtokens")
                ):
                    next_cap = _parse_max_tokens_limit(err_preview, cur_max_tokens)
                    if next_cap and next_cap not in seen_max_tokens:
                        seen_max_tokens.add(next_cap)
                        tok_field = "maxOutputTokens" if wire == "gemini" else "max_tokens"
                        fallback_notes.append(f"服务端限制 {tok_field}，已从 {cur_max_tokens} 自动下调至 {next_cap} 并重试")
                        attempt_plan.insert(idx, (url, use_reasoning, next_cap, use_include_usage))
                        continue
                emit({
                    "type": "error",
                    "http_status": r.status,
                    "error_tag": classify_error(r.status, err_preview),
                    "error": f"HTTP 400: {_extract_error_message(err_preview)[:400]}",
                    "endpoint": used_url,
                    "ttfb_ms": round((t_headers - t_start) * 1000, 1),
                    "total_ms": round((time.perf_counter() - t_start) * 1000, 1),
                    "retry_overhead_ms": round(max(0.0, (t_start - t_first_attempt_start) * 1000.0), 1) if t_first_attempt_start else 0.0,
                    "attempt_count": attempt_count,
                    "fallback_notes": fallback_notes,
                })
                return

            resp = r
            break

        if resp is None:
            emit({"type": "error", "error": "无可用接口地址"})
            return

        ttfb_ms = (t_headers - t_start) * 1000.0
        raw_headers = {k.lower(): v for k, v in resp.headers.items()}
        diag_headers = {
            k: raw_headers[k] for k in FINGERPRINT_HEADERS if k in raw_headers
        }

        if resp.status >= 300:
            err_body = resp.read(4096).decode("utf-8", errors="replace")
            _discard_response(resp)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            err_msg = _extract_error_message(err_body)
            emit({
                "type": "error",
                "http_status": resp.status,
                "error_tag": classify_error(resp.status, err_msg),
                "error": f"HTTP {resp.status}: {err_msg[:450]}",
                "endpoint": used_url,
                "proxy": active_proxy,
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round(total_ms, 1),
                "retry_overhead_ms": round(max(0.0, (t_start - t_first_attempt_start) * 1000.0), 1) if t_first_attempt_start else 0.0,
                "attempt_count": attempt_count,
                "fallback_notes": fallback_notes,
                "headers": diag_headers,
            })
            return

        emit({
            "type": "headers",
            "http_status": resp.status,
            "ttfb_ms": round(ttfb_ms, 1),
            "endpoint": used_url,
            "server": diag_headers.get("server", ""),
            "edge_pop": extract_cf_pop(diag_headers.get("cf-ray")),
        })

        # Stream and parse SSE events
        output_parts: list[str] = []
        reasoning_parts: list[str] = []
        refusal_parts: list[str] = []
        item_done_texts: list[str] = []
        block_start_texts: list[str] = []
        fallback_output_text = ""
        fallback_refusal_text = ""
        finish_reason: str | None = None
        has_tool_call = False
        ignored_sse_chunks = 0
        recovered_from_fallback = ""
        event_sequence: list[str] = []
        event_counts: dict[str, int] = {}
        chunk_times: list[float] = []
        text_chunk_times: list[float] = []
        text_chunk_chars: list[int] = []
        reasoning_chunk_times: list[float] = []
        cur_vis_chars = 0
        cur_rsn_chars = 0
        saw_reasoning_summary_delta = False
        saw_reasoning_text_delta = False

        t_first_any: float | None = None
        t_first_text: float | None = None
        t_last_delta: float | None = None
        t_last_text: float | None = None
        t_completed: float | None = None
        last_emit_progress = 0.0

        # Metadata captured from SSE payloads
        response_id: str | None = None
        returned_model: str | None = None
        service_tier: str | None = None
        system_fingerprint: str | None = None
        reasoning_echo: dict[str, Any] | None = None
        store_echo: Any = None
        response_status: str | None = None
        item_id_prefixes: list[str] = []
        usage_obj: dict[str, Any] = {}
        stream_error: str | None = None
        has_reasoning = False
        wire_protocol = "responses_sse"

        def record_meta_from_response(robj: dict[str, Any]) -> None:
            nonlocal response_id, returned_model, service_tier, system_fingerprint
            nonlocal reasoning_echo, store_echo, response_status, usage_obj, has_reasoning
            nonlocal fallback_output_text, fallback_refusal_text, finish_reason, has_tool_call
            if robj.get("id") and not response_id:
                response_id = str(robj["id"])
            if robj.get("model"):
                returned_model = str(robj["model"])
            if robj.get("service_tier") is not None:
                service_tier = str(robj["service_tier"])
            if robj.get("system_fingerprint"):
                system_fingerprint = str(robj["system_fingerprint"])
            if isinstance(robj.get("reasoning"), dict):
                reasoning_echo = robj["reasoning"]
            if "store" in robj:
                store_echo = robj.get("store")
            if robj.get("status"):
                response_status = str(robj["status"])
            if robj.get("stop_reason"):
                finish_reason = str(robj["stop_reason"])
            inc_details = robj.get("incomplete_details")
            if isinstance(inc_details, dict) and inc_details.get("reason"):
                finish_reason = str(inc_details["reason"])
            if isinstance(robj.get("usage"), dict) and robj["usage"]:
                usage_obj = robj["usage"]
                otd = usage_obj.get("output_tokens_details") or {}
                if isinstance(otd, dict) and (otd.get("reasoning_tokens") or 0) > 0:
                    has_reasoning = True
            # Capture output item prefixes & final output text fallback
            out_items = robj.get("output")
            if isinstance(out_items, list):
                for it in out_items:
                    if isinstance(it, dict):
                        iid = it.get("id")
                        if isinstance(iid, str) and "_" in iid:
                            pfx = iid.split("_", 1)[0] + "_"
                            if pfx not in item_id_prefixes:
                                item_id_prefixes.append(pfx)
                        if it.get("type") == "reasoning":
                            has_reasoning = True
                        if it.get("type") in ("function_call", "custom_tool_call", "mcp_call"):
                            has_tool_call = True
            ext_txt = _extract_responses_output_text(robj)
            if ext_txt and not fallback_output_text:
                fallback_output_text = ext_txt
            ext_ref = _extract_responses_refusal(robj)
            if ext_ref and not fallback_refusal_text:
                fallback_refusal_text = ext_ref

        def handle_sse_obj(obj: dict[str, Any], ev_name: str) -> None:
            nonlocal t_first_any, t_first_text, t_last_delta, t_last_text, t_completed, last_emit_progress
            nonlocal stream_error, has_reasoning, wire_protocol, response_id, returned_model, system_fingerprint, usage_obj
            nonlocal finish_reason, has_tool_call, saw_reasoning_summary_delta, saw_reasoning_text_delta

            now = time.perf_counter()
            ev_type = obj.get("type") or ev_name or "chunk"
            if ev_type not in event_counts:
                event_sequence.append(ev_type)
                event_counts[ev_type] = 0
            event_counts[ev_type] += 1

            # Standard OpenAI Responses API events
            if isinstance(obj.get("response"), dict):
                record_meta_from_response(obj["response"])
            elif obj.get("object") == "response":
                record_meta_from_response(obj)

            if ev_type in ("response.completed", "response.incomplete"):
                t_completed = now

            if ev_type == "response.output_item.added" and isinstance(obj.get("item"), dict):
                it = obj["item"]
                iid = it.get("id")
                if isinstance(iid, str) and "_" in iid:
                    pfx = iid.split("_", 1)[0] + "_"
                    if pfx not in item_id_prefixes:
                        item_id_prefixes.append(pfx)
                if it.get("type") == "reasoning":
                    has_reasoning = True
                elif it.get("type") in ("function_call", "custom_tool_call", "mcp_call"):
                    has_tool_call = True
            elif ev_type == "response.output_item.done" and isinstance(obj.get("item"), dict):
                it = obj["item"]
                if it.get("type") in ("function_call", "custom_tool_call", "mcp_call"):
                    has_tool_call = True
                elif it.get("type") != "reasoning":
                    it_txt = _extract_text_from_content(it.get("content"))
                    if not it_txt and isinstance(it.get("text"), str):
                        it_txt = it["text"]
                    if it_txt:
                        item_done_texts.append(it_txt)
                    for c in it.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "refusal" and c.get("refusal"):
                            refusal_parts.append(str(c["refusal"]))

            # Text delta
            text_delta = ""
            reasoning_delta = ""

            is_messages_shape = (
                ev_type in ("message_start", "content_block_start", "content_block_delta", "message_delta", "message_stop")
                or (wire == "messages" and ev_type != "error" and not obj.get("error") and "choices" not in obj and "candidates" not in obj and not ev_type.startswith("response."))
            )
            is_gemini_shape = (
                not obj.get("error")
                and "choices" not in obj
                and not ev_type.startswith("response.")
                and ev_type not in ("message_start", "content_block_start", "content_block_delta", "message_delta", "message_stop")
                and (wire == "gemini" or isinstance(obj.get("candidates"), list))
            )

            if is_messages_shape and ev_type != "error":
                wire_protocol = "anthropic_messages_sse"
                if ev_type == "message_start":
                    if isinstance(obj.get("message"), dict):
                        record_meta_from_response(obj["message"])
                elif ev_type == "content_block_start":
                    cb = obj.get("content_block") or {}
                    if isinstance(cb, dict):
                        cb_type = cb.get("type")
                        if cb_type == "tool_use":
                            has_tool_call = True
                        elif cb_type == "thinking":
                            has_reasoning = True
                        elif cb_type == "text" and isinstance(cb.get("text"), str) and cb["text"]:
                            block_start_texts.append(cb["text"])
                elif ev_type == "message_delta":
                    delta = obj.get("delta") or {}
                    if isinstance(delta, dict) and delta.get("stop_reason"):
                        finish_reason = str(delta["stop_reason"])
                    if isinstance(obj.get("usage"), dict) and obj["usage"]:
                        for uk, uv in obj["usage"].items():
                            if uv is None and usage_obj.get(uk) is not None:
                                continue
                            if uk in ("output_tokens", "input_tokens") and isinstance(uv, int) and not isinstance(uv, bool) and uv == 0 and (usage_obj.get(uk) or 0) > 0:
                                continue
                            usage_obj[uk] = uv
                elif ev_type == "content_block_delta":
                    delta = obj.get("delta") or {}
                    if isinstance(delta, dict):
                        raw_t = delta.get("text")
                        raw_th = delta.get("thinking")
                        text_delta = raw_t if isinstance(raw_t, str) else ""
                        reasoning_delta = raw_th if isinstance(raw_th, str) else ""
                        has_reasoning |= bool(reasoning_delta)
                elif ev_type == "message_stop":
                    t_completed = now
            elif is_gemini_shape:
                wire_protocol = "gemini_sse"
                returned_model = obj.get("modelVersion") or returned_model
                cands = obj.get("candidates") or []
                if cands and isinstance(cands[0], dict):
                    if cands[0].get("finishReason"):
                        finish_reason = str(cands[0]["finishReason"])
                    for part in (cands[0].get("content") or {}).get("parts") or []:
                        if isinstance(part, dict) and part.get("functionCall"):
                            has_tool_call = True
                text_delta, reasoning_delta, usage = adapters.gemini_chunk(obj)
                has_reasoning |= bool(reasoning_delta)
                if obj.get("usageMetadata"):
                    usage_obj = usage
            elif ev_type == "response.output_text.delta":
                text_delta = str(obj.get("delta") or "")
            elif ev_type == "response.refusal.delta":
                if obj.get("delta"):
                    refusal_parts.append(str(obj["delta"]))
            elif ev_type == "response.refusal.done":
                if not refusal_parts and obj.get("refusal"):
                    refusal_parts.append(str(obj["refusal"]))
            elif ev_type == "response.function_call_arguments.delta":
                has_tool_call = True
            elif ev_type in (
                "response.reasoning_summary_text.delta",
                "response.reasoning_text.delta",
                "response.reasoning.delta",
            ):
                reasoning_delta = str(obj.get("delta") or "")
                has_reasoning = True
                if ev_type == "response.reasoning_summary_text.delta":
                    saw_reasoning_summary_delta = True
                else:
                    saw_reasoning_text_delta = True
            elif ev_type == "response.output_text.done":
                if not output_parts and obj.get("text"):
                    text_delta = str(obj["text"])
            elif ev_type in ("error", "response.failed") or obj.get("error"):
                resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else {}
                err = obj.get("error") or resp_obj.get("error") or obj
                if isinstance(err, dict):
                    stream_error = err.get("message") or json.dumps(err, ensure_ascii=False)
                else:
                    stream_error = str(err)
            # Fallback: OpenAI Chat Completions chunk format (in case relay wraps it)
            elif isinstance(obj.get("choices"), list):
                wire_protocol = "chat_completions_sse"
                if obj.get("id") and not response_id:
                    response_id = str(obj["id"])
                if obj.get("model"):
                    returned_model = str(obj["model"])
                if obj.get("system_fingerprint"):
                    system_fingerprint = str(obj["system_fingerprint"])
                if isinstance(obj.get("usage"), dict) and obj["usage"]:
                    usage_obj = obj["usage"]
                choice = obj["choices"][0] if obj["choices"] and isinstance(obj["choices"][0], dict) else {}
                if choice.get("finish_reason"):
                    finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                src = delta if delta else msg
                if src.get("tool_calls") or src.get("function_call"):
                    has_tool_call = True
                if src.get("refusal"):
                    refusal_parts.append(str(src["refusal"]))
                rc = src.get("reasoning_content") or src.get("reasoning")
                if rc:
                    reasoning_delta = _extract_text_from_content(rc)
                    has_reasoning |= bool(reasoning_delta)
                if src.get("content") is not None:
                    text_delta = _extract_text_from_content(src.get("content"))
                elif not text_delta and isinstance(choice.get("text"), str):
                    text_delta = choice["text"]

            nonlocal cur_vis_chars, cur_rsn_chars
            got_delta_this_event = False
            if reasoning_delta:
                reasoning_parts.append(reasoning_delta)
                reasoning_chunk_times.append(now)
                cur_rsn_chars += len(reasoning_delta)
                got_delta_this_event = True
                t_last_delta = now
                if t_first_any is None:
                    t_first_any = now
                    emit({
                        "type": "first_token",
                        "kind": "reasoning",
                        "ttft_ms": round((t_first_any - t_start) * 1000.0, 1),
                    })

            if text_delta:
                output_parts.append(text_delta)
                text_chunk_times.append(now)
                text_chunk_chars.append(len(text_delta))
                cur_vis_chars += len(text_delta)
                got_delta_this_event = True
                t_last_delta = now
                t_last_text = now
                if t_first_any is None:
                    t_first_any = now
                    emit({
                        "type": "first_token",
                        "kind": "text",
                        "ttft_ms": round((t_first_any - t_start) * 1000.0, 1),
                    })
                if t_first_text is None:
                    t_first_text = now
                    emit({
                        "type": "first_text",
                        "first_text_ms": round((t_first_text - t_start) * 1000.0, 1),
                    })

            if got_delta_this_event:
                # Record at most one timestamp per SSE event to avoid fake 0ms intervals.
                chunk_times.append(now)

            # Emit throttled live streaming preview every ~120ms without O(N^2) full-text rescans
            if got_delta_this_event and (now - last_emit_progress >= 0.12):
                last_emit_progress = now
                preview_buf = ""
                for part in reversed(output_parts):
                    preview_buf = part + preview_buf
                    if len(preview_buf) >= 240:
                        preview_buf = preview_buf[-240:]
                        break
                elapsed_ms = (now - t_start) * 1000.0
                if t_first_text is not None and cur_vis_chars > 0:
                    est_tok = max(1.0, cur_vis_chars / 3.2)
                    gen_s = max(0.05, now - t_first_text)
                else:
                    est_tok = max(1.0, cur_rsn_chars / 3.2)
                    gen_s = max(0.05, now - (t_first_any or t_start))
                emit({
                    "type": "progress",
                    "elapsed_ms": round(elapsed_ms, 1),
                    "live_tps": round(est_tok / gen_s, 1),
                    "chars": cur_vis_chars,
                    "preview": preview_buf,
                })

        def handle_sse_block(block: str) -> None:
            nonlocal ignored_sse_chunks, t_completed
            ev_name = ""
            data_lines: list[str] = []
            for line in block.splitlines():
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if not data_lines:
                return
            data_str = "\n".join(data_lines).strip()
            if not data_str:
                return
            if data_str == "[DONE]":
                # Align Chat Completions stream end timing without clobbering earlier completion events.
                if t_completed is None:
                    t_completed = time.perf_counter()
                return

            parsed_objs: list[dict[str, Any]] = []
            try:
                obj = json.loads(data_str)
                if isinstance(obj, dict):
                    parsed_objs.append(obj)
                else:
                    ignored_sse_chunks += 1
                    return
            except Exception:
                # Some relays omit blank lines between consecutive data: JSON events
                if len(data_lines) > 1:
                    for dl in data_lines:
                        ds = dl.strip()
                        if not ds:
                            continue
                        if ds == "[DONE]":
                            if t_completed is None:
                                t_completed = time.perf_counter()
                            continue
                        try:
                            item = json.loads(ds)
                            if isinstance(item, dict):
                                parsed_objs.append(item)
                            else:
                                ignored_sse_chunks += 1
                        except Exception:
                            ignored_sse_chunks += 1
                else:
                    ignored_sse_chunks += 1
                    return

            for obj in parsed_objs:
                handle_sse_obj(obj, ev_name)

        # Read response bytes incrementally with ZERO client-side buffering delay
        content_type = raw_headers.get("content-type", "").lower()
        try:
            if "text/event-stream" in content_type or (resp.chunked and "application/json" not in content_type):
                def iter_unbuffered_bytes():
                    if resp.chunked and resp.supports_chunked_reads():
                        yield from resp.read_chunked(amt=None, decode_content=True)
                    else:
                        while True:
                            data = resp.read1(1024, decode_content=True)
                            if not data:
                                break
                            yield data

                def active_chunks():
                    for chunk in iter_unbuffered_bytes():
                        if cancel_event is not None and cancel_event.is_set():
                            return
                        yield chunk

                for block in iter_sse_blocks(active_chunks()):
                    if cancel_event is not None and cancel_event.is_set():
                        _discard_response(resp)
                        return
                    handle_sse_block(block)
                if cancel_event is not None and cancel_event.is_set():
                    _discard_response(resp)
                    return
            else:
                # Non-SSE JSON response fallback (bounded read prevents runaway memory usage)
                try:
                    raw_bytes = resp.read(16 * 1024 * 1024)
                except TypeError:
                    raw_bytes = resp.read()
                raw_body = raw_bytes.decode("utf-8", errors="replace")
                t_now = time.perf_counter()
                wire_protocol = "json_non_stream"
                try:
                    jobj = json.loads(raw_body)
                    if isinstance(jobj, dict):
                        record_meta_from_response(jobj)
                        if jobj.get("error"):
                            eobj = jobj["error"]
                            stream_error = (eobj.get("message") or eobj.get("code") or str(eobj)) if isinstance(eobj, dict) else str(eobj)
                        elif isinstance(jobj.get("content"), list) and (wire == "messages" or jobj.get("type") == "message" or "stop_reason" in jobj):
                            for c in jobj["content"]:
                                if isinstance(c, dict):
                                    if c.get("type") == "tool_use":
                                        has_tool_call = True
                                    elif c.get("type") == "thinking":
                                        has_reasoning = True
                                        if c.get("thinking"):
                                            reasoning_parts.append(str(c["thinking"]))
                                    elif isinstance(c.get("text"), str) and c["text"]:
                                        output_parts.append(c["text"])
                        elif isinstance(jobj.get("candidates"), list):
                            text, thought, gem_usage = adapters.gemini_chunk(jobj)
                            if jobj.get("usageMetadata"):
                                usage_obj = gem_usage
                            returned_model = jobj.get("modelVersion") or returned_model
                            if jobj["candidates"] and isinstance(jobj["candidates"][0], dict):
                                if jobj["candidates"][0].get("finishReason"):
                                    finish_reason = str(jobj["candidates"][0]["finishReason"])
                                for part in (jobj["candidates"][0].get("content") or {}).get("parts") or []:
                                    if isinstance(part, dict) and part.get("functionCall"):
                                        has_tool_call = True
                            if thought:
                                has_reasoning = True
                                reasoning_parts.append(thought)
                            if text:
                                output_parts.append(text)
                        elif jobj.get("output_text") or isinstance(jobj.get("output"), list):
                            resp_txt = _extract_responses_output_text(jobj)
                            if resp_txt:
                                output_parts.append(resp_txt)
                            resp_ref = _extract_responses_refusal(jobj)
                            if resp_ref:
                                refusal_parts.append(resp_ref)
                        elif isinstance(jobj.get("choices"), list) and jobj["choices"]:
                            ch = jobj["choices"][0] if isinstance(jobj["choices"][0], dict) else {}
                            if ch.get("finish_reason"):
                                finish_reason = str(ch["finish_reason"])
                            msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
                            if msg.get("tool_calls") or msg.get("function_call"):
                                has_tool_call = True
                            if msg.get("refusal"):
                                refusal_parts.append(str(msg["refusal"]))
                            rc = msg.get("reasoning_content") or msg.get("reasoning")
                            if rc:
                                rtxt = _extract_text_from_content(rc)
                                if rtxt:
                                    has_reasoning = True
                                    reasoning_parts.append(rtxt)
                            txt = _extract_text_from_content(msg.get("content"))
                            if not txt and isinstance(ch.get("text"), str):
                                txt = ch["text"]
                            if txt:
                                output_parts.append(txt)
                        if output_parts or reasoning_parts:
                            t_first_any = t_now
                        if output_parts:
                            t_first_text = t_now
                except Exception:
                    stream_error = f"非 SSE 响应且 JSON 解析失败: {raw_body[:240]}"
        except Exception as e:
            _discard_response(resp)
            err_str = f"流式读取中断: {type(e).__name__}: {e}"
            recv_chars = sum(len(x) for x in output_parts)
            if recv_chars > 0:
                err_str += f"（已接收 {recv_chars} 字符）"
            emit({
                "type": "error",
                "http_status": resp.status,
                "error_tag": classify_error(None, err_str),
                "error": err_str[:500],
                "endpoint": used_url,
                "proxy": active_proxy,
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                "retry_overhead_ms": round(max(0.0, (t_start - t_first_attempt_start) * 1000.0), 1) if t_first_attempt_start else 0.0,
                "attempt_count": attempt_count,
                "fallback_notes": fallback_notes,
                "headers": diag_headers,
            })
            return

        t_done = time.perf_counter()
        _discard_response(resp)

        if stream_error:
            recv_chars = sum(len(x) for x in output_parts)
            err_msg = f"{stream_error[:450]}（已接收 {recv_chars} 字符）" if recv_chars > 0 else stream_error[:500]
            emit({
                "type": "error",
                "http_status": resp.status,
                "error_tag": classify_error(resp.status, stream_error),
                "error": err_msg,
                "received_chars": recv_chars,
                "retry_overhead_ms": round(max(0.0, (t_start - t_first_attempt_start) * 1000.0), 1) if t_first_attempt_start else 0.0,
                "attempt_count": attempt_count,
                "fallback_notes": fallback_notes,
                "endpoint": used_url,
                "proxy": active_proxy,
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round((t_done - t_start) * 1000.0, 1),
                "headers": diag_headers,
            })
            return

        if not output_parts:
            if fallback_output_text:
                output_parts.append(fallback_output_text)
                recovered_from_fallback = "response.completed"
                fallback_notes.append("流式未返回 text delta，已从完成事件兜底提取正文")
            elif any(x for x in item_done_texts):
                output_parts.append("\n".join(x for x in item_done_texts if x))
                recovered_from_fallback = "response.output_item.done"
                fallback_notes.append("流式未返回 text delta，已从 output_item.done 兜底提取正文")
            elif block_start_texts:
                output_parts.append("".join(block_start_texts))
                recovered_from_fallback = "content_block_start"
                fallback_notes.append("流式未返回 text delta，已从 content_block_start 兜底提取正文")
            if output_parts:
                t_first_any = t_first_any or t_completed or t_done
                t_first_text = t_first_text or t_completed or t_done

        t_end = t_completed or t_last_delta or t_done
        total_ms = max(1.0, (t_end - t_start) * 1000.0)
        retry_overhead_ms = max(0.0, (t_start - t_first_attempt_start) * 1000.0) if t_first_attempt_start else 0.0
        ttft_ms = ((t_first_any - t_start) * 1000.0) if t_first_any else total_ms
        first_text_ms = ((t_first_text - t_start) * 1000.0) if t_first_text else ttft_ms
        thinking_ms = max(0.0, first_text_ms - ttft_ms)
        decode_span_ms = (
            ((t_last_delta - t_first_any) * 1000.0)
            if (t_first_any and t_last_delta and t_last_delta > t_first_any)
            else max(1.0, total_ms - ttft_ms)
        )
        visible_span_ms = (
            ((t_last_text - t_first_text) * 1000.0)
            if (t_first_text and t_last_text and t_last_text > t_first_text)
            else max(1.0, total_ms - first_text_ms)
        )
        gen_ms = max(0.0, total_ms - ttft_ms)
        visible_gen_ms = max(0.0, total_ms - first_text_ms)

        output_text = "".join(output_parts)
        reasoning_text = "".join(reasoning_parts)
        refusal_text = "".join(refusal_parts) or fallback_refusal_text

        # Token statistics (explicit None check so 0 is never silently treated as missing)
        usage_input = _first_valid_int(usage_obj, "input_tokens", "prompt_tokens")
        usage_output = _first_valid_int(usage_obj, "output_tokens", "completion_tokens")
        otd = usage_obj.get("output_tokens_details") or usage_obj.get("completion_tokens_details") or {}
        itd = usage_obj.get("input_tokens_details") or usage_obj.get("prompt_tokens_details") or {}
        raw_rt = otd.get("reasoning_tokens") if isinstance(otd, dict) else None
        raw_ct = itd.get("cached_tokens") if isinstance(itd, dict) else None
        reasoning_tokens = raw_rt if isinstance(raw_rt, int) and not isinstance(raw_rt, bool) else None
        cached_tokens = (
            raw_ct
            if isinstance(raw_ct, int) and not isinstance(raw_ct, bool)
            else _first_valid_int(usage_obj, "cache_read_input_tokens")
        )
        cache_creation_tokens = _first_valid_int(usage_obj, "cache_creation_input_tokens")

        est_vis_text = estimate_tokens(output_text)
        est_rsn_text = estimate_tokens(reasoning_text)
        if isinstance(usage_output, int) and usage_output > 0:
            output_tokens = usage_output
            token_source = "usage"
        else:
            output_tokens = est_vis_text + est_rsn_text
            token_source = "estimated"

        # Detect hidden vs streamed reasoning & usage anomalies
        streamed_reasoning = bool(reasoning_parts)
        reasoning_summary_only = bool(saw_reasoning_summary_delta and not saw_reasoning_text_delta and reasoning_tokens is None)
        hidden_reasoning = bool(
            isinstance(reasoning_tokens, int)
            and reasoning_tokens > 0
            and not streamed_reasoning
        )
        usage_anomaly = ""
        if isinstance(reasoning_tokens, int) and reasoning_tokens > 0:
            if output_tokens > reasoning_tokens:
                sub_vis = max(1, output_tokens - reasoning_tokens)
                # Flag suspiciously tiny remainder when a relay reports reasoning separately from completion_tokens.
                if est_vis_text >= 25 and sub_vis < est_vis_text * 0.35:
                    usage_anomaly = "possible_separate_reasoning"
                visible_tokens = sub_vis
            else:
                usage_anomaly = "reasoning_exceeds_output"
                visible_tokens = est_vis_text
        elif reasoning_summary_only and output_text:
            usage_anomaly = "reasoning_summary_only"
            visible_tokens = est_vis_text
        elif streamed_reasoning and output_text:
            if token_source == "usage" and (est_vis_text + est_rsn_text) > 0:
                visible_tokens = max(1, int(round(output_tokens * est_vis_text / (est_vis_text + est_rsn_text))))
            else:
                visible_tokens = est_vis_text
        else:
            visible_tokens = output_tokens

        # Emit actionable error instead of fake "ok" with 0 B when upstream returned no visible text
        if not output_text.strip():
            ev_keys = ", ".join(list(event_counts.keys())[:6])
            if refusal_text.strip():
                empty_tag = "模型拒答/拦截"
                empty_msg = f"上游未返回正文，模型拒答: {refusal_text.strip()[:300]}"
            elif has_tool_call:
                empty_tag = "触发工具调用"
                empty_msg = "模型发起了工具调用而非直接输出正文（未返回可见文本）"
            elif (isinstance(reasoning_tokens, int) and reasoning_tokens > 0) or reasoning_text.strip():
                if finish_reason in ("length", "max_tokens", "max_output_tokens", "MAX_TOKENS"):
                    empty_tag = "思考耗尽额度"
                    cap_info = f"，请求 max_tokens={used_max_tokens}" if used_max_tokens else ""
                    empty_msg = f"思考内容耗尽输出额度（finish_reason={finish_reason}，reasoning_tokens={reasoning_tokens or '未知'}{cap_info}），未产出可见正文"
                else:
                    empty_tag = "仅返回思考内容"
                    empty_msg = f"上游仅返回思考内容（reasoning_tokens={reasoning_tokens or '未知'}），未返回可见正文"
            elif finish_reason in ("content_filter", "SAFETY", "RECITATION", "PROHIBITED_CONTENT"):
                empty_tag = "内容安全拦截"
                empty_msg = f"上游触发安全/内容过滤（finish_reason={finish_reason}），未返回正文"
            elif ignored_sse_chunks > 0 and not event_counts:
                empty_tag = "协议不兼容"
                empty_msg = f"收到 {ignored_sse_chunks} 个无法按 JSON 解析的 SSE 数据块，未提取到正文"
            elif event_counts:
                empty_tag = "空输出/格式不兼容"
                fr = f"，finish_reason={finish_reason}" if finish_reason else ""
                empty_msg = f"HTTP {resp.status} 但未提取到可见文本（已见事件: {ev_keys}{fr}）"
            else:
                empty_tag = "空输出"
                fr = f"（finish_reason={finish_reason}）" if finish_reason else ""
                empty_msg = f"HTTP {resp.status} 上游返回空响应，无任何可见文本{fr}"
            emit({
                "type": "error",
                "http_status": resp.status,
                "error_tag": empty_tag,
                "error": empty_msg[:500],
                "endpoint": used_url,
                "proxy": active_proxy,
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round(total_ms, 1),
                "finish_reason": finish_reason or "",
                "output_tokens": output_tokens if token_source == "usage" else None,
                "reasoning_tokens": reasoning_tokens,
                "reasoning_preview": reasoning_text[:300],
                "event_counts": event_counts,
                "ignored_sse_chunks": ignored_sse_chunks,
                "fallback_notes": fallback_notes,
                "headers": diag_headers,
            })
            return

        # Detect fake streaming on BOTH overall stream and visible text (prevents reasoning chunks masking buffered visible burst / 1ms blow-up)
        total_vis_chars = len(output_text)
        max_chunk_share = round(max(text_chunk_chars) / total_vis_chars, 3) if (text_chunk_chars and total_vis_chars > 0) else 0.0
        visible_fake_stream = bool(
            visible_tokens >= 15
            and (len(text_chunk_times) <= 2 or visible_span_ms < 60.0)
        )
        burst_fake_stream = bool(
            total_vis_chars >= 120
            and len(text_chunk_times) >= 3
            and max_chunk_share >= 0.85
        )
        fake_stream = bool(
            wire_protocol == "json_non_stream"
            or (recovered_from_fallback and not text_chunk_times)
            or (output_tokens >= 15 and len(chunk_times) <= 2)
            or (output_tokens >= 20 and decode_span_ms < 60.0)
            or visible_fake_stream
            or burst_fake_stream
        )
        fake_stream_reason = (
            "non_stream_json" if wire_protocol == "json_non_stream"
            else ("fallback_no_delta" if (recovered_from_fallback and not text_chunk_times)
                  else ("buffered_visible_burst" if burst_fake_stream
                        else ("buffered_visible_chunks" if visible_fake_stream
                              else ("buffered_chunks" if fake_stream else ""))))
        )

        e2e_tps = round(output_tokens / (total_ms / 1000.0), 2) if (output_tokens > 0 and total_ms > 0) else 0.0
        total_gen_tps = round(output_tokens / (max(1.0, total_ms - ttfb_ms) / 1000.0), 2) if output_tokens > 0 else 0.0

        # First-chunk-adjusted steady-state decode TPS (avoids endpoint-span overestimation on short outputs)
        first_chunk_est = (
            visible_tokens * (text_chunk_chars[0] / total_vis_chars)
            if (text_chunk_chars and total_vis_chars > 0 and visible_tokens > 0)
            else 0.0
        )
        steady_tps = (
            round(max(0.0, visible_tokens - first_chunk_est) / (visible_span_ms / 1000.0), 2)
            if (not fake_stream and len(text_chunk_times) >= 3 and visible_span_ms >= 60.0 and visible_tokens > first_chunk_est)
            else None
        )

        # A short answer can arrive in one event without implying fake streaming.
        # There is no measured decode interval in that case.
        if fake_stream or len(text_chunk_times) < 2 or visible_span_ms < 1.0:
            output_tps = e2e_tps
            visible_tps = round(visible_tokens / (total_ms / 1000.0), 2) if total_ms > 0 else e2e_tps
            tps_method = "e2e_fake_stream" if fake_stream else "e2e_short"
        elif hidden_reasoning:
            visible_tps = round(visible_tokens / (max(1.0, visible_span_ms) / 1000.0), 2) if visible_tokens > 0 else 0.0
            output_tps = visible_tps
            tps_method = "visible_decode"
        elif streamed_reasoning and t_first_text and t_last_text and t_last_text > t_first_text:
            visible_tps = round(visible_tokens / (max(1.0, visible_span_ms) / 1000.0), 2) if visible_tokens > 0 else 0.0
            output_tps = visible_tps
            tps_method = "visible_decode_streamed"
        else:
            output_tps = round(output_tokens / (max(1.0, decode_span_ms) / 1000.0), 2) if output_tokens > 0 else 0.0
            visible_tps = (
                round(visible_tokens / (max(1.0, visible_span_ms) / 1000.0), 2)
                if (visible_tokens > 0 and t_first_text and t_last_text and t_last_text > t_first_text)
                else output_tps
            )
            tps_method = "exact_decode"

        # Inter-chunk timing cadence (prefer visible text chunks so thinking pauses do not pollute text rhythm)
        cadence_times = text_chunk_times if len(text_chunk_times) >= 2 else chunk_times
        cadence_source = "text" if len(text_chunk_times) >= 2 else "all"
        inter_ms = [
            (cadence_times[i] - cadence_times[i - 1]) * 1000.0
            for i in range(1, len(cadence_times))
        ]
        avg_inter_ms = round(statistics.mean(inter_ms), 2) if inter_ms else 0.0
        p95_inter_ms = round(_percentile_linear(inter_ms, 0.95), 2) if len(inter_ms) >= 2 else avg_inter_ms
        jitter_ms = round(statistics.pstdev(inter_ms), 2) if len(inter_ms) >= 2 else 0.0

        # Model match assessment (only allow vendor prefixes or explicit date/-latest snapshots)
        req_m = model.lower().strip()
        ret_m = (returned_model or "").lower().strip()
        req_base = _strip_model_vendor_prefix(req_m)
        ret_base = _strip_model_vendor_prefix(ret_m)
        if not ret_m:
            model_match = "unknown"
        elif ret_m == req_m:
            model_match = "exact"
        elif req_base and ret_base == req_base:
            model_match = "vendor_alias"
        elif _is_dated_model_alias(req_base, ret_base):
            model_match = "dated_alias"
        else:
            model_match = "mismatch"

        # Normalized Protocol Fingerprint Hash (exclude transient gateway/CDN and volatile usage keys)
        server_family = (diag_headers.get("server") or "unknown").split("/")[0].lower().strip()
        id_style = classify_id_style(response_id)
        core_events = [e for e in event_sequence if e not in ("ping", "keepalive", "chunk")]
        proto_sig_raw = "|".join([
            ret_base or "none",
            wire_protocol,
            id_style,
            ",".join(sorted(item_id_prefixes)),
            ",".join(core_events),
        ])
        protocol_hash = hashlib.sha256(proto_sig_raw.encode("utf-8")).hexdigest()[:8].upper()
        if ret_base and (id_style != "none" or item_id_prefixes):
            hash_confidence = "high"
        elif ret_base or id_style != "none":
            hash_confidence = "medium"
        else:
            hash_confidence = "low"

        norm_text = re.sub(r"\s+", " ", output_text).strip()
        text_hash = hashlib.sha256(norm_text.encode("utf-8")).hexdigest()[:8].upper() if norm_text else "EMPTY"

        is_truncated = bool(
            response_status == "incomplete"
            or finish_reason in ("length", "max_tokens", "max_output_tokens", "MAX_TOKENS", "content_filter", "SAFETY")
        )
        mt_valid: bool | None = None
        mt_invalid_reason = ""
        mt_parsed_count: int | None = None
        mt_min_required: int | None = None
        if probe_id == "modeltrace_v6":
            mt_nums = parse_modeltrace_numbers(output_text)
            mt_parsed_count = len(mt_nums)
            mt_min_required = max(80, math.ceil(expected_count * 0.55)) if (isinstance(expected_count, int) and expected_count > 0) else 80
            if is_truncated:
                mt_valid = False
                mt_invalid_reason = f"回答被截断/拦截（finish_reason={finish_reason or response_status}，有效数字 {mt_parsed_count}/{mt_min_required}）"
            elif mt_parsed_count < mt_min_required:
                mt_valid = False
                mt_invalid_reason = f"有效数字不足（{mt_parsed_count}/{mt_min_required}，目标 {expected_count or '≥80'}）"
            elif is_repeating_sample(mt_nums):
                mt_valid = False
                mt_invalid_reason = "常量或短周期重复序列，无法用作归因样本"
            else:
                mt_valid = True

        svg_meta = None
        if probe_id in ("pelican_svg", "pelican_svg_anim") or "<svg" in output_text.lower():
            animated = probe_id == "pelican_svg_anim" or (probe_id == "pelican_svg" and svg_motion.requests_animation(prompt))
            svg_meta = extract_and_analyze_svg(output_text, require_animation=animated)
        probe_checks = evaluate_probe_checks(
            probe_id, output_text, expected_count=expected_count, truncated=is_truncated, svg_meta=svg_meta
        )
        checks_passed = sum(1 for c in probe_checks if c["passed"])
        checks_total = len(probe_checks)

        result = {
            "type": "done",
            "ok": True,
            "probe_id": probe_id,
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "requested_model": model,
            "returned_model": returned_model or "",
            "model_match": model_match,
            "expected_count": expected_count,
            "reasoning_effort_requested": requested_reasoning_effort,
            "reasoning_effort_sent": reasoning_effort if include_reasoning else "",
            "endpoint": used_url,
            "proxy": active_proxy,
            "fallback_notes": fallback_notes,
            "http_status": resp.status,
            "metrics": {
                "ttfb_ms": round(ttfb_ms, 1),
                "ttft_ms": round(ttft_ms, 1),
                "first_text_ms": round(first_text_ms, 1),
                "thinking_ms": round(thinking_ms, 1),
                "total_ms": round(total_ms, 1),
                "gen_ms": round(gen_ms, 1),
                "visible_gen_ms": round(visible_gen_ms, 1),
                "decode_span_ms": round(decode_span_ms, 1),
                "visible_span_ms": round(visible_span_ms, 1),
                "retry_overhead_ms": round(retry_overhead_ms, 1),
                "attempt_count": attempt_count,
                "output_tps": output_tps,
                "visible_tps": visible_tps,
                "steady_tps": steady_tps,
                "total_gen_tps": total_gen_tps,
                "e2e_tps": e2e_tps,
                "tps_method": tps_method,
                "fake_stream": fake_stream,
                "fake_stream_reason": fake_stream_reason,
                "hidden_reasoning": hidden_reasoning,
                "streamed_reasoning": streamed_reasoning,
                "reasoning_summary_only": reasoning_summary_only,
                "usage_anomaly": usage_anomaly,
                "input_tokens": usage_input,
                "output_tokens": output_tokens,
                "visible_tokens": visible_tokens,
                "reasoning_tokens": reasoning_tokens,
                "cached_tokens": cached_tokens,
                "cache_creation_tokens": cache_creation_tokens,
                "token_source": token_source,
                "chunk_count": len(chunk_times),
                "text_chunk_count": len(text_chunk_times),
                "reasoning_chunk_count": len(reasoning_chunk_times),
                "max_chunk_share": max_chunk_share,
                "cadence_source": cadence_source,
                "avg_inter_ms": avg_inter_ms,
                "p95_inter_ms": p95_inter_ms,
                "jitter_ms": jitter_ms,
                "char_count": len(output_text),
            },
            "fingerprint": {
                "protocol_hash": protocol_hash,
                "hash_confidence": hash_confidence,
                "text_hash": text_hash,
                "wire_protocol": wire_protocol,
                "response_id": response_id or "",
                "id_style": id_style,
                "item_id_prefixes": item_id_prefixes,
                "service_tier": service_tier or "",
                "system_fingerprint": system_fingerprint or "",
                "reasoning_echo": reasoning_echo or {},
                "store_echo": store_echo,
                "response_status": response_status or "",
                "finish_reason": finish_reason or "",
                "truncated": is_truncated,
                "has_tool_call": has_tool_call,
                "ignored_sse_chunks": ignored_sse_chunks,
                "refusal_text": refusal_text[:300],
                "has_reasoning": has_reasoning,
                "event_sequence": event_sequence,
                "event_counts": event_counts,
                "usage_keys": sorted(usage_obj.keys()) if isinstance(usage_obj, dict) else [],
                "headers": diag_headers,
                "server_family": server_family,
                "edge_pop": extract_cf_pop(diag_headers.get("cf-ray")),
                "openai_processing_ms": diag_headers.get("openai-processing-ms", ""),
                "probe_checks": probe_checks,
                "checks_passed": checks_passed,
                "checks_total": checks_total,
                "svg_meta": svg_meta,
            },
            "output_text": output_text,
            "reasoning_text": reasoning_text,
            "tested_at": datetime.now(timezone.utc).isoformat(),
        }
        if probe_id == "custom":
            # Compare only identical prompts without storing custom input in history or reports.
            result["prompt_hash"] = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        if probe_id in ("pelican_svg", "pelican_svg_anim"):
            result["used_prompt"] = prompt
        if probe_id == "modeltrace_v6":
            result["mt_sample_hash"] = modeltrace_sample_hash(mt_nums) if mt_valid else ""
            result["mt_valid"] = bool(mt_valid)
            result["mt_invalid_reason"] = mt_invalid_reason
            result["mt_parsed_count"] = mt_parsed_count
            result["mt_min_required"] = mt_min_required
        emit(result)
    finally:
        pool.clear()


class BenchmarkHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console output crisp and safe under pythonw.exe
        if sys.stderr is not None:
            sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] {self.address_string()} - {format % args}\n")
            sys.stderr.flush()

    def _is_allowed_origin(self, origin: str | None) -> bool:
        if not origin:
            return True
        if origin == "null":
            return False
        try:
            parts = urllib.parse.urlsplit(origin)
            _ = parts.port
        except ValueError:
            return False
        return parts.scheme == "http" and (parts.hostname or "").lower() in _LOOPBACK_HOSTS

    def _is_allowed_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return True
        try:
            parts = urllib.parse.urlsplit(f"//{host}")
            _ = parts.port
        except ValueError:
            return False
        return (parts.hostname or "").lower() in _LOOPBACK_HOSTS

    def _check_request_origin(self) -> bool:
        if not self._is_allowed_host():
            self.send_json({"error": "Forbidden host"}, status=403)
            return False
        origin = self.headers.get("Origin")
        if origin and not self._is_allowed_origin(origin):
            self.send_json({"error": "Cross-origin request blocked"}, status=403)
            return False
        return True

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and self._is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_bytes(self, content: bytes, content_type: str, *, status: int = 200, cors: bool = False) -> None:
        self.send_response(status)
        if cors:
            self._send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _read_body_bytes(self, max_bytes: int) -> bytes | None:
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None or not raw_cl.strip():
            return b""
        try:
            content_len = int(raw_cl.strip())
        except ValueError:
            self.send_json({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return None
        if content_len < 0:
            self.send_json({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return None
        if content_len > max_bytes:
            self.send_json({"ok": False, "error": f"Request body too large (max {max_bytes} bytes)"}, status=413)
            return None
        return self.rfile.read(content_len) if content_len > 0 else b""

    def _read_json_body(self, max_bytes: int = 4 * 1024 * 1024, *, allow_empty: bool = True) -> dict[str, Any] | None:
        raw = self._read_body_bytes(max_bytes)
        if raw is None:
            return None
        if not raw:
            return {} if allow_empty else None
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self.send_json({"ok": False, "error": "Invalid JSON body"}, status=400)
            return None
        if not isinstance(body, dict):
            self.send_json({"ok": False, "error": "JSON body must be an object"}, status=400)
            return None
        return body

    def do_OPTIONS(self) -> None:
        if not self._check_request_origin():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status=status, cors=True)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if not self._check_request_origin():
            return

        if (path in ("/", "/index.html") or path.startswith("/api/") or path.startswith("/modeltrace/")) and hasattr(self.server, "extend_startup_watchdog"):
            self.server.extend_startup_watchdog(60.0)

        if path in ("/", "/index.html"):
            if not INDEX_HTML.exists():
                self.send_json({"error": "index.html not found"}, status=404)
                return
            self._send_bytes(INDEX_HTML.read_bytes(), "text/html; charset=utf-8", cors=False)
            return

        if path == "/modeltrace/fingerprint-core.js":
            with _MODELTRACE_LOCK:
                if not MODELTRACE_CORE.exists():
                    self.send_json({"error": "ModelTrace fingerprint-core.js not found"}, status=404)
                    return
                core_bytes = MODELTRACE_CORE.read_bytes()
            self._send_bytes(core_bytes, "application/javascript; charset=utf-8", cors=True)
            return

        if path == "/modeltrace/unified_bank.json":
            with _MODELTRACE_LOCK:
                if not MODELTRACE_BANK.exists():
                    self.send_json({"error": "ModelTrace unified_bank.json not found"}, status=404)
                    return
                bank_bytes = MODELTRACE_BANK.read_bytes()
            self._send_bytes(bank_bytes, "application/json; charset=utf-8", cors=True)
            return

        if path == "/api/providers":
            app_name = urllib.parse.parse_qs(parsed.query).get("app", ["codex"])[0]
            try:
                if app_name not in adapters.APPS:
                    raise ValueError("未知应用")
                db_info = get_cc_switch_db_info()
                mt_meta = get_modeltrace_meta()
                probes_out = _build_probes_response(mt_meta)
                if not db_info["exists"]:
                    self.send_json({
                        "providers": [], "apps": adapters.APPS,
                        "probes": probes_out,
                        "system_proxy": get_system_proxy() or "",
                        "db_path": db_info["active_path"],
                        "db_source": db_info["source"],
                        "db_missing": True,
                        "db_error": db_info["error"],
                        "db_candidates": db_info["candidates"],
                        "codex_version": get_codex_client_version(),
                        "all_models": [],
                        "modeltrace_meta": mt_meta,
                        "loaded_at": datetime.now(timezone.utc).isoformat(),
                    })
                    return
                providers = load_providers(app_name)
                all_models = list(dict.fromkeys(
                    m for p in providers for m in (p.get("synced_models") or []) + (p.get("catalog_models") or [])
                ))
                self.send_json({
                    "providers": providers, "apps": adapters.APPS,
                    "probes": probes_out,
                    "system_proxy": get_system_proxy() or "",
                    "db_path": db_info["active_path"],
                    "db_source": db_info["source"],
                    "db_missing": False,
                    "db_candidates": db_info["candidates"],
                    "codex_version": get_codex_client_version(),
                    "all_models": all_models,
                    "modeltrace_meta": mt_meta,
                    "loaded_at": datetime.now(timezone.utc).isoformat(),
                })
            except ValueError as e:
                self.send_json({"error": str(e)}, status=400)
            except Exception as e:
                self.send_json({"error": str(e)}, status=500)
            return

        if path == "/api/config/cc-switch-db":
            self.send_json(get_cc_switch_db_info())
            return

        if path == "/api/custom-bank":
            try:
                with _CUSTOM_BANK_LOCK:
                    bank = load_custom_bank()
                self.send_json({"ok": True, "bank": bank})
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/health":
            ev = getattr(self.server, "shutdown_event", None)
            if ev is not None and ev.is_set():
                self.send_json({"ok": False, "shutting_down": True}, status=503)
                return
            bound_port = self.server.server_address[1] if hasattr(self.server, "server_address") else PORT
            self.send_json({"ok": True, "port": bound_port})
            return

        if path == "/api/lifecycle":
            # Plain ThreadingHTTPServer instances also need a blocking wait between pings.
            ev = getattr(self.server, "shutdown_event", None) or threading.Event()
            if ev.is_set():
                self.send_json({"ok": False, "shutting_down": True}, status=503)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            client_id = (qs.get("client_id") or [f"client-{time.time_ns()}"])[0]
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            if hasattr(self.server, "register_client"):
                self.server.register_client(client_id)
            try:
                self.wfile.write(b"event: connected\ndata: ok\n\n")
                self.wfile.flush()
                while not ev.wait(timeout=2.0):
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                if hasattr(self.server, "unregister_client"):
                    self.server.unregister_client(client_id)
            return

        self.send_json({"error": "Not found"}, status=404)

    def do_DELETE(self) -> None:
        if not self._check_request_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/custom-bank":
            qs = urllib.parse.parse_qs(parsed.query)
            model_id = (qs.get("model") or [""])[0].strip()
            try:
                with _CUSTOM_BANK_LOCK:
                    bank = load_custom_bank()
                    if model_id and model_id in bank["models"]:
                        del bank["models"][model_id]
                        save_custom_bank(bank)
            except (OSError, ValueError) as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=500)
                return
            self.send_json({"ok": True, "bank": bank})
            return
        self.send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        if not self._check_request_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/shutdown":
            self.send_json({"ok": True, "message": "服务即将关闭"})
            if hasattr(self.server, "request_shutdown"):
                self.server.request_shutdown("api/shutdown")
            else:
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if parsed.path == "/api/svg/analyze":
            body = self._read_json_body(1 * 1024 * 1024, allow_empty=False)
            if body is None:
                return
            output_text = body.get("output_text")
            require_animation = body.get("require_animation")
            if not isinstance(output_text, str) or not output_text.strip():
                self.send_json({"ok": False, "error": "Missing SVG output_text"}, status=400)
                return
            if require_animation is not None and not isinstance(require_animation, bool):
                self.send_json({"ok": False, "error": "require_animation must be boolean"}, status=400)
                return
            meta = extract_and_analyze_svg(output_text, require_animation=bool(require_animation))
            self.send_json({
                "ok": True,
                "svg_meta": meta,
                "probe_checks": evaluate_probe_checks("pelican_svg", output_text, svg_meta=meta),
            })
            return

        if parsed.path == "/api/client-leave":
            qs = urllib.parse.parse_qs(parsed.query)
            client_id = (qs.get("client_id") or [""])[0].strip()
            raw = self._read_body_bytes(64 * 1024)
            if raw is None:
                return
            if raw and not client_id:
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    if isinstance(payload, dict):
                        client_id = str(payload.get("client_id") or "").strip()
                except Exception:
                    pass
            if client_id and hasattr(self.server, "unregister_client"):
                self.server.unregister_client(client_id)
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path == "/api/config/cc-switch-db":
            body = self._read_json_body(1 * 1024 * 1024)
            if body is None:
                return
            try:
                info = set_custom_cc_switch_db(str(body.get("path") or ""))
                self.send_json(info)
            except ValueError as e:
                self.send_json({"ok": False, "error": str(e)}, status=400)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path == "/api/config/browse-cc-switch-db":
            try:
                chosen = browse_cc_switch_db_dialog()
                if not chosen:
                    self.send_json({"ok": True, "cancelled": True})
                    return
                info = set_custom_cc_switch_db(chosen)
                info["cancelled"] = False
                self.send_json(info)
            except ValueError as e:
                self.send_json({"ok": False, "error": str(e)}, status=400)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path == "/api/custom-bank":
            body = self._read_json_body(16 * 1024 * 1024)
            if body is None:
                return
            try:
                bank, enroll_stats = enroll_custom_bank_entry(body, return_stats=True)
                self.send_json({"ok": True, "bank": bank, "stats": enroll_stats})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=400)
            return

        if parsed.path == "/api/providers/sync-models":
            body = self._read_json_body(1 * 1024 * 1024)
            if body is None:
                return
            try:
                res = sync_app_provider_models(
                    app=str(body.get("app") or "codex"),
                    provider_id=str(body.get("provider_id") or "").strip(),
                    proxy_mode=str(body.get("proxy_mode") or "system"),
                    custom_proxy=str(body.get("proxy_url") or ""),
                    timeout_s=_safe_timeout(body.get("timeout_s"), default=12.0, lo=1.0, hi=120.0),
                )
                self.send_json(res)
            except ValueError as e:
                self.send_json({"ok": False, "error": str(e)}, status=400)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path == "/api/modeltrace/sync":
            body = self._read_json_body(1 * 1024 * 1024)
            if body is None:
                return
            try:
                meta = sync_modeltrace_from_github(
                    proxy_mode=str(body.get("proxy_mode") or "system"),
                    custom_proxy=str(body.get("proxy_url") or ""),
                )
                self.send_json({"ok": True, "modeltrace_meta": meta})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path != "/api/test/stream":
            self.send_json({"error": "Not found"}, status=404)
            return

        req_cfg = self._read_json_body(4 * 1024 * 1024)
        if req_cfg is None:
            return

        provider_id = req_cfg.get("provider_id")
        if not isinstance(provider_id, str) or not provider_id.strip():
            self.send_json({"error": "Missing provider_id"}, status=400)
            return
        provider_id = provider_id.strip()

        try:
            providers = load_providers(str(req_cfg.get("app") or "codex"), include_secrets=True, provider_id=provider_id)
        except ValueError as e:
            self.send_json({"error": str(e)}, status=400)
            return
        except Exception as e:
            self.send_json({"error": str(e)}, status=500)
            return

        provider = next((p for p in providers if p["id"] == provider_id), None)
        if not provider:
            self.send_json({"error": f"Provider not found: {provider_id}"}, status=404)
            return

        # Stream NDJSON lines back to browser
        self.send_response(HTTPStatus.OK)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()

        write_lock = threading.Lock()
        client_disconnected = threading.Event()

        def emit(event_obj: dict[str, Any]) -> None:
            line = (json.dumps(event_obj, ensure_ascii=False) + "\n").encode("utf-8")
            with write_lock:
                if client_disconnected.is_set():
                    return
                try:
                    self.wfile.write(line)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    client_disconnected.set()

        try:
            run_provider_benchmark(provider, req_cfg, emit, cancel_event=client_disconnected)
        except Exception as e:
            emit({"type": "error", "error": f"内部异常: {type(e).__name__}: {e}"})


def is_server_already_running() -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://{HOST}:{PORT}/api/health", timeout=1.0) as r:
            if r.status != 200:
                return False
            data = json.loads(r.read(4096).decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("ok") is True
    except Exception:
        return False


def find_app_browser() -> str | None:
    """Prefer Chrome. Some Edge builds repeatedly recover the push database in custom profiles."""
    roots = [os.environ.get("PROGRAMFILES", r"C:\Program Files"),
             os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
             os.environ.get("LOCALAPPDATA")]
    for vendor, product, name in (("Google", "Chrome", "chrome.exe"), ("Microsoft", "Edge", "msedge.exe")):
        for root in filter(None, roots):
            candidate = Path(root) / vendor / product / "Application" / name
            if candidate.is_file():
                return str(candidate)
        found = shutil.which(name)
        if found:
            return found
    return None


class BenchmarkHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server that exits cleanly when all standalone app windows close."""

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        *,
        auto_shutdown: bool = False,
        idle_shutdown_grace: float = 2.5,
    ) -> None:
        self.auto_shutdown = auto_shutdown
        self.idle_shutdown_grace = idle_shutdown_grace
        self.shutdown_event = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self.active_clients: set[str] = set()
        self.had_client = False
        self._idle_timer: threading.Timer | None = None
        self._startup_timer: threading.Timer | None = None
        self._startup_deadline: float = 0.0
        super().__init__(server_address, RequestHandlerClass)

    def _cancel_timers_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if self._startup_timer is not None:
            self._startup_timer.cancel()
            self._startup_timer = None
            self._startup_deadline = 0.0

    def cancel_timers(self) -> None:
        with self._lifecycle_lock:
            self._cancel_timers_locked()

    def register_client(self, client_id: str) -> None:
        with self._lifecycle_lock:
            self.active_clients.add(client_id)
            self.had_client = True
            self._cancel_timers_locked()

    def unregister_client(self, client_id: str) -> None:
        with self._lifecycle_lock:
            self.active_clients.discard(client_id)
            if (
                self.auto_shutdown
                and self.had_client
                and not self.active_clients
                and not self.shutdown_event.is_set()
            ):
                if self._idle_timer is not None:
                    self._idle_timer.cancel()
                t = threading.Timer(self.idle_shutdown_grace, self._shutdown_if_idle)
                t.daemon = True
                self._idle_timer = t
                t.start()

    def _shutdown_if_idle(self) -> None:
        should_stop = False
        with self._lifecycle_lock:
            self._idle_timer = None
            if not self.active_clients and not self.shutdown_event.is_set():
                should_stop = True
        if should_stop:
            self.request_shutdown("all app windows closed")

    def start_startup_watchdog(self, timeout: float = 90.0) -> None:
        with self._lifecycle_lock:
            if not self.auto_shutdown or self.had_client or self.shutdown_event.is_set():
                return
            new_deadline = time.monotonic() + timeout
            if self._startup_timer is not None and new_deadline <= self._startup_deadline:
                return
            if self._startup_timer is not None:
                self._startup_timer.cancel()
            self._startup_deadline = new_deadline
            t = threading.Timer(timeout, self._shutdown_if_never_connected)
            t.daemon = True
            self._startup_timer = t
            t.start()

    def extend_startup_watchdog(self, timeout: float = 60.0) -> None:
        self.start_startup_watchdog(timeout=timeout)

    def _shutdown_if_never_connected(self) -> None:
        should_stop = False
        with self._lifecycle_lock:
            self._startup_timer = None
            self._startup_deadline = 0.0
            if not self.had_client and not self.active_clients and not self.shutdown_event.is_set():
                should_stop = True
        if should_stop:
            self.request_shutdown("no client connected")

    def request_shutdown(self, reason: str = "") -> None:
        with self._lifecycle_lock:
            if self.shutdown_event.is_set():
                return
            self.shutdown_event.set()
            self._cancel_timers_locked()
        if reason:
            try:
                print(f"Shutting down server ({reason})...", flush=True)
            except Exception:
                pass
        threading.Thread(target=self.shutdown, daemon=True).start()


def launch_standalone_window(url: str, server: BenchmarkHTTPServer | None = None) -> bool:
    """Open a native standalone app window (no address bar / no tabs) and shut down server on close."""
    browser = find_app_browser()
    if not browser:
        webbrowser.open(url)
        if server is not None:
            server.start_startup_watchdog(timeout=90.0)
        return False

    cmd = [browser, f"--app={url}", "--window-size=1420,900"]
    if Path(browser).name.lower() == "chrome.exe":
        # Never open an Edge profile with Chrome or modify the user's normal browser flags.
        profile_dir = DATA_DIR / "app-profile-chrome"
        profile_dir.mkdir(parents=True, exist_ok=True)
        cmd.extend([f"--user-data-dir={profile_dir}", "--no-first-run", "--no-default-browser-check",
                    "--disable-background-mode", "--disable-background-networking", "--disable-sync",
                    "--disable-notifications", "--disable-extensions"])
    # With only Edge installed, let the normal browser host the app window. The lifecycle
    # connection handles shutdown even when the browser process outlives the window.
    proc = subprocess.Popen(cmd)

    if server is not None:
        def _watch_window() -> None:
            t0 = time.monotonic()
            try:
                proc.wait()
            except Exception:
                return
            elapsed = time.monotonic() - t0
            if elapsed >= 3.0:
                if not server.active_clients:
                    server.request_shutdown("browser process exited")
            else:
                # Browser handed off to an existing process or exited early; rely on page lifecycle + watchdog.
                server.start_startup_watchdog(timeout=60.0)

        threading.Thread(target=_watch_window, daemon=True).start()
    return True


def main() -> None:
    url = f"http://{HOST}:{PORT}/"
    app_mode = (IS_FROZEN or "--app" in sys.argv) and "--headless" not in sys.argv
    browser_mode = "--open" in sys.argv

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Single-instance guard: if already running, open/focus standalone app window and exit
    if is_server_already_running():
        if app_mode:
            launch_standalone_window(url, server=None)
        elif browser_mode:
            webbrowser.open(url)
        return

    ensure_writable_modeltrace_files()

    # Support headless launch via pythonw.exe or PyInstaller --noconsole
    log_file = None
    if sys.stdout is None or sys.stderr is None:
        log_file = open(DATA_DIR / "server.log", "a", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file

    server: BenchmarkHTTPServer | None = None
    last_err: Exception | None = None
    for _ in range(5):
        try:
            server = BenchmarkHTTPServer((HOST, PORT), BenchmarkHandler, auto_shutdown=app_mode)
            break
        except OSError as e:
            last_err = e
            if is_server_already_running():
                if app_mode:
                    launch_standalone_window(url, server=None)
                elif browser_mode:
                    webbrowser.open(url)
                if log_file is not None:
                    log_file.close()
                return
            time.sleep(0.25)
    if server is None:
        if log_file is not None:
            log_file.close()
        raise last_err  # type: ignore[misc]

    pid_str = str(os.getpid())
    pid_file = DATA_DIR / "server.pid"
    try:
        pid_file.write_text(pid_str, encoding="utf-8")
    except Exception:
        pass

    print(f"============================================================")
    print(f" CC Switch Sniffer · Provider Benchmark & Fingerprint Studio")
    print(f" URL   : {url}")
    _db_active, _db_src = resolve_cc_switch_db()
    print(f" DB    : {_db_active} ({_db_src}, read-only)")
    print(f" Data  : {DATA_DIR}")
    print(f" Proxy : {get_system_proxy() or 'direct'}")
    print(f"============================================================")

    if app_mode:
        server.start_startup_watchdog(timeout=90.0)
        launch_timer = threading.Timer(0.35, lambda: launch_standalone_window(url, server=server))
        launch_timer.daemon = True
        launch_timer.start()
    elif browser_mode:
        launch_timer = threading.Timer(0.35, lambda: webbrowser.open(url))
        launch_timer.daemon = True
        launch_timer.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.shutdown_event.set()
        server.cancel_timers()
        server.server_close()
        try:
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == pid_str:
                pid_file.unlink()
        except Exception:
            pass
        if log_file is not None:
            if sys.stdout is log_file:
                sys.stdout = None
            if sys.stderr is log_file:
                sys.stderr = None
            try:
                log_file.flush()
                log_file.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
