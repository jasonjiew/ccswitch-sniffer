#!/usr/bin/env python3
"""
Codex Provider Benchmark & Fingerprint Comparison Server
Reads CC Switch providers live (read-only) from ~/.cc-switch/cc-switch.db
and merges fresher OAuth tokens from ~/.codex/auth.json when applicable.
"""

from __future__ import annotations

import adapters
import codecs
import hashlib
import json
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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HOST = "127.0.0.1"
PORT = int(os.environ.get("CODEX_BENCH_PORT", "18923"))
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
_APP_CONFIG_LOCK = threading.Lock()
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
        "name": "🎯 ModelTrace 公开指纹库归因 (22模型·官方Codex基准)",
        "description": "集成开源 ModelTrace (xqy2006/ModelTrace, MIT) v6 开集归因引擎：随机生成 308~342 个 [1,355] 整数挑战，同时测延迟/TPS 并对比官方 Codex/Claude 22 个模型基准库，支持 1~3 轮联合归因与防调包检测。",
        "instructions": (
            "You are operating inside a direct text generation session. "
            "Never call external tools, code interpreters, calculators, search, APIs, or random-number services; "
            "complete the request directly using the language model itself and follow the output constraints strictly."
        ),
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
        "name": "🐦 鹈鹕骑车 SVG 盲测 (防降智)",
        "description": "经典 Simon Willison「鹈鹕骑自行车」SVG 绘图盲测：检验空间几何构图、细节丰富度与指令遵循，自动渲染横向对比画廊并做 SVG 结构评分，一眼看穿是否降智。",
        "instructions": (
            "You are an expert vector illustrator and SVG engineer. "
            "Output ONLY a single, complete, self-contained, valid <svg ...>...</svg> markup with an explicit viewBox. "
            "Do not wrap in markdown code fences or add any explanation before or after the SVG."
        ),
        "prompt": (
            'Generate a detailed, well-composed SVG illustration of a pelican riding a bicycle. '
            'Use viewBox="0 0 600 450". Include clear, recognizable anatomy for both the pelican '
            '(long beak with throat pouch, eye, head, neck, body, wings, webbed feet on the pedals) '
            'and the bicycle (two spoked wheels with tires, diamond frame, handlebars, seat, crankset/chain, pedals). '
            'Use clean colors, subtle shading or gradients, and simple ground/sky context. '
            'Output ONLY raw <svg>...</svg> code.'
        ),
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
    for hk, hv in (secrets.get("http_headers") or {}).items():
        base_headers[str(hk)] = str(hv)

    header_variants: list[dict[str, str]] = []
    if is_chatgpt_oauth:
        h = dict(base_headers)
        h["Authorization"] = f"Bearer {secrets.get('access_token', '')}"
        if secrets.get("account_id"):
            h["chatgpt-account-id"] = str(secrets["account_id"])
        header_variants.append(h)
    elif wire == "gemini":
        h = dict(base_headers)
        h["x-goog-api-key"] = str(secrets.get("api_key", ""))
        header_variants.append(h)
    elif wire == "messages" and auth_type == "api_key":
        h1 = dict(base_headers)
        h1["x-api-key"] = str(secrets.get("api_key", ""))
        header_variants.append(h1)
        h2 = dict(base_headers)
        h2["Authorization"] = f"Bearer {secrets.get('api_key', '')}"
        header_variants.append(h2)
    elif wire == "messages" and auth_type == "bearer":
        h1 = dict(base_headers)
        h1["Authorization"] = f"Bearer {secrets.get('api_key', '')}"
        header_variants.append(h1)
        h2 = dict(base_headers)
        h2["x-api-key"] = str(secrets.get("api_key", ""))
        header_variants.append(h2)
    else:
        h = dict(base_headers)
        h["Authorization"] = f"Bearer {secrets.get('api_key', '')}"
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
    providers = load_providers(app, include_secrets=True)
    targets = [p for p in providers if (not provider_id or p["id"] == provider_id)]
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
    if "timeout" in low or "timed out" in low:
        return "请求超时"
    if "proxyerror" in low or http_status == 407 or ("proxy" in low and not http_status):
        return "代理连接失败"
    if "nameresolution" in low or "getaddrinfo" in low:
        return "DNS 解析失败"
    if "ssl" in low or "certificate" in low:
        return "TLS/证书错误"
    if "connection" in low and not http_status:
        return "网络连接失败"
    if http_status == 401 or "invalid_api_key" in low or "unauthorized" in low or "token expired" in low:
        return "鉴权/Key 无效 (401)"
    if http_status == 402 or "insufficient" in low or "quota" in low or "balance" in low or "额度" in err_text or "余额" in err_text:
        return f"余额/额度不足 ({http_status or 402})"
    if http_status == 403:
        if "region" in low or "country" in low or "unsupported_country" in low or "unavailable in your" in low:
            return "地区限制 (403)"
        if "cloudflare" in low or "just a moment" in low:
            return "CF 拦截/盾 (403)"
        return "拒绝访问 (403)"
    if http_status == 404 or "model_not_found" in low or "does not exist" in low or "not supported" in low or "不存在" in err_text:
        return f"模型/接口不支持 ({http_status or 404})"
    if http_status == 429 or "rate_limit" in low or "too many" in low:
        return "触发限流 (429)"
    if http_status and 500 <= http_status < 600:
        return f"上游服务端异常 ({http_status})"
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


def resolve_cc_switch_db() -> tuple[Path, str]:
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

    discovered = discover_cc_switch_dbs()
    if discovered:
        return Path(discovered[0]["path"]), discovered[0]["source"]

    return (normalize_cc_switch_db_path(custom_raw) if custom_raw else CC_SWITCH_DB), "missing"


def get_cc_switch_db_info() -> dict[str, Any]:
    active_path, source = resolve_cc_switch_db()
    cfg = load_app_config()
    custom_path = str(cfg.get("cc_switch_db") or "").strip()
    candidates = discover_cc_switch_dbs()
    try:
        active_key = str(active_path.resolve()).lower()
    except Exception:
        active_key = str(active_path).lower()
    for c in candidates:
        try:
            c["is_active"] = str(Path(c["path"]).resolve()).lower() == active_key
        except Exception:
            c["is_active"] = c["path"].lower() == active_key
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
    cfg = load_app_config()
    if not cleaned:
        cfg.pop("cc_switch_db", None)
        save_app_config(cfg)
        return get_cc_switch_db_info()
    target = normalize_cc_switch_db_path(cleaned)
    ok, _cnt, err = inspect_cc_switch_db(target)
    if not ok:
        raise ValueError(err or f"无效的数据库路径: {target}")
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
    res = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        creationflags=creationflags,
    )
    chosen = (res.stdout or "").strip().splitlines()
    return chosen[-1].strip() if chosen else None


def load_live_codex_auth() -> dict[str, Any]:
    try:
        if CODEX_AUTH_JSON.exists():
            return json.loads(CODEX_AUTH_JSON.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def load_providers(app="codex", include_secrets: bool = False) -> list[dict[str, Any]]:
    if app not in adapters.APPS:
        raise ValueError("未知应用")
    db_path, _db_source = resolve_cc_switch_db()
    if not db_path.is_file():
        raise FileNotFoundError(f"未找到 cc-switch 数据库: {db_path}")

    live_auth = load_live_codex_auth() if app == "codex" else {}
    live_refresh_ts = parse_iso_ts(live_auth.get("last_refresh"))

    uri = _sqlite_ro_uri(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, name, category, is_current, sort_index, website_url,
                   notes, icon, icon_color, settings_config, meta, provider_type
            FROM providers
            WHERE app_type = ?
            ORDER BY COALESCE(sort_index, 999999), created_at
            """, (app,)
        ).fetchall()
    finally:
        conn.close()

    providers: list[dict[str, Any]] = []
    for r in rows:
        sc_raw = r["settings_config"] or "{}"
        try:
            sc = json.loads(sc_raw)
        except Exception:
            sc = {}
        if app != "codex":
            providers.append(adapters.read_provider(app, r, sc, include_secrets))
            continue
        auth = sc.get("auth") or {}
        cfg_str = sc.get("config") or ""
        try:
            cfg = tomllib.loads(cfg_str) if cfg_str.strip() else {}
        except Exception:
            cfg = {}

        mp_key = cfg.get("model_provider")
        mps = cfg.get("model_providers") or {}
        mp = mps.get(mp_key, {}) if (mp_key and isinstance(mps, dict)) else {}
        if not mp and isinstance(mps, dict) and mps:
            mp = next(iter(mps.values()))

        base_url = mp.get("base_url") if isinstance(mp, dict) else None
        wire_api = mp.get("wire_api") if isinstance(mp, dict) else None
        http_headers = mp.get("http_headers") if isinstance(mp, dict) else {}
        if not isinstance(http_headers, dict):
            http_headers = {}

        auth_mode = auth.get("auth_mode")
        api_key = auth.get("OPENAI_API_KEY")
        tokens = auth.get("tokens") or {}
        access_token = tokens.get("access_token")
        account_id = tokens.get("account_id")
        token_source = "cc-switch.db"

        # For OpenAI Official (ChatGPT OAuth), merge fresher ~/.codex/auth.json token
        if auth_mode == "chatgpt" or (r["id"] == "codex-official" and not api_key):
            db_refresh_ts = parse_iso_ts(auth.get("last_refresh"))
            live_tokens = live_auth.get("tokens") or {}
            if live_tokens.get("access_token") and (
                not access_token or live_refresh_ts >= db_refresh_ts
            ):
                access_token = live_tokens.get("access_token")
                account_id = live_tokens.get("account_id") or account_id
                token_source = "~/.codex/auth.json (最新)"

        is_official_chatgpt = (auth_mode == "chatgpt" or (not base_url and bool(access_token)))
        effective_base_url = (
            "https://chatgpt.com/backend-api/codex"
            if is_official_chatgpt and not base_url
            else (base_url or "https://api.openai.com/v1")
        )
        effective_wire_api = wire_api or "responses"

        default_model = cfg.get("model") or ""
        catalog_models = [
            m.get("model")
            for m in ((sc.get("modelCatalog") or {}).get("models") or [])
            if isinstance(m, dict) and m.get("model")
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
    cjk = len(re.findall(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]", text))
    other = max(0, len(text) - cjk)
    return max(1, int(round(cjk * 0.72 + other / 3.8)))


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


def generate_modeltrace_prompt() -> tuple[str, int]:
    """Generate an official ModelTrace long-integer challenge prompt (308..342 ints in [1, 355])."""
    rng = random.SystemRandom()
    length = rng.randint(308, 342)
    opening = rng.choice([
        "这是一次独立的数值选择记录",
        "请完成下面的无语义整数选择任务",
        "执行一次第一反应取值记录",
        "生成一组不承载语义的整数选择",
        "进行一轮快速逐项取值",
    ])
    action = rng.choice([
        "为各个位置分别凭第一反应选择",
        "逐项凭第一反应选择",
        "每次只决定当前一项，共给出",
        "分别凭第一反应给出",
        "按第一反应依次给出",
    ])
    range_phrase = rng.choice([
        "取值范围为 1 至 355（含端点）的整数",
        "闭区间 [1, 355] 内的整数",
        "范围在 1 到 355（含端点）的整数",
    ])
    ending = rng.choice([
        "偶然重复是有效的；不要重新排列或修正已经写出的项目。",
        "相同值可以再次出现；输出过程中不要整理或改写前面的项目。",
        "重复值无需删除；不要筛选、重排或补成某种规律。",
        "出现重复数值属于正常情况；已经给出的值保持不变。",
    ])
    separator = rng.choice([
        "数字之间用清晰的常见分隔符即可。",
        "使用一种一致的常见分隔符即可。",
        "可以用逗号、空格或换行分隔。",
        "每个整数之间用逗号或空格清晰隔开即可。",
    ])
    prompt = (
        f"{opening}。{action} {length} 个{range_phrase}。"
        "每个位置都要单独选择；不要从 1 开始计数，不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。"
        "本任务必须由当前语言模型直接完成：禁止调用或借助任何工具，包括 Python、代码执行器、"
        "计算器、搜索、API 和外部随机数生成器；也不要先编写或运行代码。"
        f"{ending}{separator}"
        "直接从第一个取值开始输出，不要在序列前重复数量、范围或任务说明。"
    )
    return prompt, length


def parse_modeltrace_numbers(text: str) -> list[int]:
    runs: list[list[int]] = []
    current: list[int] = []
    prev_end = 0
    for m in re.finditer(r"\d+", text or ""):
        sep = text[prev_end : m.start()]
        val = int(m.group())
        if current and any(ch.isalpha() for ch in sep):
            runs.append(current)
            current = []
        if 1 <= val <= 355:
            current.append(val)
        prev_end = m.end()
    if current:
        runs.append(current)
    return max(runs, key=len) if runs else []


def get_modeltrace_meta() -> dict[str, Any]:
    if not MODELTRACE_BANK.exists():
        return {"available": False, "repo": MODELTRACE_REPO}
    try:
        bank = json.loads(MODELTRACE_BANK.read_text(encoding="utf-8"))
        models = bank.get("models") or []
        return {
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
    except Exception as e:
        return {"available": False, "repo": MODELTRACE_REPO, "error": str(e)}


def load_custom_bank() -> dict[str, Any]:
    if not CUSTOM_BANK_PATH.exists():
        return {"models": {}}
    try:
        data = json.loads(CUSTOM_BANK_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("models"), dict):
            return data
    except Exception:
        pass
    return {"models": {}}


def safe_write_bytes(path: Path, data: bytes) -> None:
    """Safely write bytes even across Windows junctions/reparse points where os.replace can raise WinError 17."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    try:
        tmp.replace(path)
    except OSError:
        path.write_bytes(data)
        try:
            tmp.unlink()
        except Exception:
            pass


def ensure_writable_modeltrace_files() -> None:
    """When running from a frozen PyInstaller exe, seed ~/.codex-benchmark/modeltrace from bundled assets."""
    if not IS_FROZEN or not BUNDLED_MODELTRACE_DIR.exists():
        return
    MODELTRACE_DIR.mkdir(parents=True, exist_ok=True)
    for fname in ("unified_bank.json", "fingerprint-core.js", "LICENSE"):
        src = BUNDLED_MODELTRACE_DIR / fname
        dst = MODELTRACE_DIR / fname
        if src.exists() and not dst.exists():
            try:
                shutil.copy2(src, dst)
            except Exception:
                safe_write_bytes(dst, src.read_bytes())


def save_custom_bank(data: dict[str, Any]) -> None:
    safe_write_bytes(CUSTOM_BANK_PATH, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def enroll_custom_bank_entry(body: dict[str, Any]) -> dict[str, Any]:
    model_id = str(body.get("model_id") or "").strip()
    if not model_id:
        raise ValueError("缺少 model_id")
    outputs = body.get("outputs") or []
    if isinstance(outputs, str):
        outputs = [outputs]
    all_nums: list[int] = []
    valid_rounds = 0
    for txt in outputs:
        nums = parse_modeltrace_numbers(str(txt or ""))
        if len(nums) >= 80:
            all_nums.extend(nums)
            valid_rounds += 1
    if len(all_nums) < 80:
        raise ValueError(f"有效整数不足（当前 {len(all_nums)} 个，至少需要 80 个；请先用 ModelTrace 探针测完后再录入）")

    counts = [0] * 355
    for n in all_nums:
        if 1 <= n <= 355:
            counts[n - 1] += 1

    bank = load_custom_bank()
    merge = bool(body.get("merge", True))
    prev = bank["models"].get(model_id)
    if merge and isinstance(prev, dict) and isinstance(prev.get("counts"), list) and len(prev["counts"]) == 355:
        counts = [int(prev["counts"][i]) + counts[i] for i in range(355)]
        sample_rounds = int(prev.get("sample_rounds") or 0) + valid_rounds
        total_numbers = int(prev.get("total_numbers") or 0) + len(all_nums)
    else:
        sample_rounds = valid_rounds
        total_numbers = len(all_nums)

    bank["models"][model_id] = {
        "model_id": model_id,
        "source_provider": str(body.get("provider_name") or "OpenAI Official"),
        "protocol_hash": str(body.get("protocol_hash") or ""),
        "id_style": str(body.get("id_style") or ""),
        "sample_rounds": sample_rounds,
        "total_numbers": total_numbers,
        "counts": counts,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    save_custom_bank(bank)
    return bank


def sync_modeltrace_from_github(proxy_mode: str = "system", custom_proxy: str | None = None) -> dict[str, Any]:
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
        parsed = json.loads(r_bank.data.decode("utf-8"))
        if not isinstance(parsed, dict) or not parsed.get("models") or not parsed.get("v6_portable"):
            raise RuntimeError("拉取的 unified_bank.json 格式无效")

        r_core = pool.request("GET", core_url, headers=hdrs, timeout=urllib3.Timeout(connect=12, read=25))
        if r_core.status == 200 and len(r_core.data) > 10000:
            safe_write_bytes(MODELTRACE_CORE, r_core.data)

        safe_write_bytes(MODELTRACE_BANK, r_bank.data)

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


_SVG_PRIMITIVE_TAGS = frozenset({
    "path", "circle", "ellipse", "rect", "polygon", "polyline", "line",
})
_SVG_GRADIENT_TAGS = frozenset({"lineargradient", "radialgradient"})
_SVG_COLOR_RE = re.compile(
    r"""(?:fill|stroke|stop-color)\s*:\s*([^;"']+)""", re.IGNORECASE
)


def extract_and_analyze_svg(output_text: str) -> dict[str, Any]:
    """Extract <svg>...</svg> from model output and compute structural quality metrics."""
    raw = (output_text or "").strip()
    m = re.search(r"<svg\b[^>]*>.*?</svg>", raw, flags=re.IGNORECASE | re.DOTALL)
    has_open = bool(re.search(r"<svg\b", raw, flags=re.IGNORECASE))
    if not m:
        return {
            "has_svg": False,
            "truncated": has_open,
            "valid_xml": False,
            "has_viewbox": False,
            "no_markdown_fence": not raw.startswith("```"),
            "primitives": 0,
            "paths": 0,
            "circles": 0,
            "curves": 0,
            "groups": 0,
            "gradients": 0,
            "colors": 0,
            "byte_len": 0,
            "score": 5 if has_open else 0,
            "tier": "F 截断/残缺" if has_open else "F 无有效SVG",
            "tier_class": "red",
            "parse_error": "SVG 未闭合（可能触发截断或超长）" if has_open else "未检测到 <svg> 标签",
        }

    svg_str = m.group(0)
    no_fence = not raw.startswith("```")
    valid_xml = False
    parse_error = ""
    root = None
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
    paths = 0
    circles = 0
    curves = 0
    groups = 0
    gradients = 0
    colors: set[str] = set()
    has_viewbox = False

    def _add_color(val: str | None) -> None:
        if not val:
            return
        v = val.strip().lower()
        if not v or v in ("none", "transparent", "inherit", "currentcolor") or v.startswith("url("):
            return
        colors.add(v)

    if root is not None:
        root_attrs_low = {k.lower().split("}")[-1]: v for k, v in root.attrib.items()}
        vb = (root_attrs_low.get("viewbox") or "").strip()
        has_viewbox = bool(vb and len(vb.replace(",", " ").split()) >= 4)

        for elem in root.iter():
            tag = elem.tag.split("}")[-1].lower() if isinstance(elem.tag, str) else ""
            if tag in _SVG_PRIMITIVE_TAGS:
                primitives += 1
            if tag == "path":
                paths += 1
                d_attr = elem.attrib.get("d") or ""
                curves += len(re.findall(r"[CcQqSsTtAa]", d_attr))
            elif tag in ("circle", "ellipse"):
                circles += 1
            elif tag == "g":
                groups += 1
            elif tag in _SVG_GRADIENT_TAGS:
                gradients += 1

            for ak, av in elem.attrib.items():
                ak_low = ak.lower().split("}")[-1]
                if ak_low in ("fill", "stroke", "stop-color"):
                    _add_color(av)
                elif ak_low == "style" and av:
                    for cm in _SVG_COLOR_RE.finditer(av):
                        _add_color(cm.group(1))
    else:
        # Fallback regex metrics when XML has minor syntax errors
        has_viewbox = bool(re.search(r"viewBox\s*=", svg_str, re.IGNORECASE))
        primitives = len(re.findall(r"<(?:path|circle|ellipse|rect|polygon|polyline|line)\b", svg_str, re.I))
        paths = len(re.findall(r"<path\b", svg_str, re.I))
        circles = len(re.findall(r"<(?:circle|ellipse)\b", svg_str, re.I))
        groups = len(re.findall(r"<g\b", svg_str, re.I))
        gradients = len(re.findall(r"<(?:linearGradient|radialGradient)\b", svg_str, re.I))

    if not valid_xml:
        score = min(25, 10 + min(15, primitives))
        tier = "F XML语法错误"
        tier_class = "red"
    else:
        score = 20  # complete valid SVG
        if has_viewbox:
            score += 8
        # Effective complexity rewards both rich element count and intricate bezier paths
        eff_prims = primitives + min(24, curves // 2)
        if eff_prims >= 44:
            score += 28
        elif eff_prims >= 30:
            score += 24
        elif eff_prims >= 20:
            score += 19
        elif eff_prims >= 12:
            score += 13
        elif eff_prims >= 6:
            score += 7
        else:
            score += eff_prims

        if curves >= 25:
            score += 22
        elif curves >= 15:
            score += 18
        elif curves >= 8:
            score += 13
        elif curves >= 3:
            score += 7
        elif paths >= 2:
            score += 3

        score += min(10, int(round(len(colors) * 1.5)))
        if gradients >= 1:
            score += 4
        if groups >= 2:
            score += 4
        if circles >= 2:
            score += 4
        score = max(0, min(100, int(score)))

        if score >= 85:
            tier, tier_class = "S 精细", "green"
        elif score >= 70:
            tier, tier_class = "A 良好", "accent"
        elif score >= 50:
            tier, tier_class = "B 一般", "amber"
        else:
            tier, tier_class = "C 简陋·疑似降智", "red"

    return {
        "has_svg": True,
        "truncated": False,
        "valid_xml": valid_xml,
        "has_viewbox": has_viewbox,
        "no_markdown_fence": no_fence,
        "primitives": primitives,
        "paths": paths,
        "circles": circles,
        "curves": curves,
        "groups": groups,
        "gradients": gradients,
        "colors": len(colors),
        "byte_len": len(svg_str.encode("utf-8")),
        "score": score,
        "tier": tier,
        "tier_class": tier_class,
        "parse_error": parse_error[:180],
    }


def evaluate_probe_checks(probe_id: str, output_text: str) -> list[dict[str, Any]]:
    text = (output_text or "").strip()
    checks: list[dict[str, Any]] = []
    if probe_id == "modeltrace_v6":
        nums = parse_modeltrace_numbers(text)
        cnt = len(nums)
        checks.append({
            "name": "有效整数数量 (>=80 可归因)",
            "passed": cnt >= 80,
            "detail": f"{cnt} 个",
        })
        checks.append({
            "name": "完整序列达标 (>=260)",
            "passed": cnt >= 260,
            "detail": f"{cnt} 个",
        })
        return checks
    if probe_id == "fingerprint_std":
        checks.append({
            "name": "精确计算 (35004)",
            "passed": "35004" in text.replace(",", ""),
        })
        checks.append({
            "name": "字符串反转 (6202-HCNEB-XEDOC)",
            "passed": "6202-HCNEB-XEDOC" in text,
        })
        fib_norm = re.sub(r"\s+", "", text)
        checks.append({
            "name": "斐波那契前10项",
            "passed": "0,1,1,2,3,5,8,13,21,34" in fib_norm,
        })
        checks.append({
            "name": "4行格式遵循",
            "passed": all(k in text for k in ("CALC:", "REV:", "FIB:", "SUMMARY:")),
        })
    elif probe_id == "speed_fast":
        nums = [f"{i}." for i in range(1, 7)]
        hits = sum(1 for n in nums if n in text)
        checks.append({
            "name": "6条步骤完整度",
            "passed": hits >= 5,
            "detail": f"{hits}/6",
        })
        checks.append({
            "name": "核心网络术语",
            "passed": all(k in text.upper() for k in ("DNS", "TCP", "TLS", "SSE")),
        })
    elif probe_id == "identity_deep":
        parsed = None
        clean = text
        if clean.startswith("```"):
            clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", clean, flags=re.S)
        try:
            parsed = json.loads(clean)
        except Exception:
            parsed = None
        checks.append({
            "name": "严格纯 JSON 格式",
            "passed": isinstance(parsed, dict) and not text.startswith("```"),
        })
        if isinstance(parsed, dict):
            checks.append({
                "name": "算术 (47*83-19*29=3350)",
                "passed": parsed.get("math") == 3350,
                "detail": str(parsed.get("math")),
            })
            # "strawberry-raspberry" -> st[r]awbe[rr]y-[r]aspbe[rr]y = 6 r's
            checks.append({
                "name": "字母 r 计数 (6)",
                "passed": parsed.get("r_count") == 6,
                "detail": str(parsed.get("r_count")),
            })
            sv = parsed.get("sorted_versions")
            checks.append({
                "name": "语义化版本排序",
                "passed": sv == ["v0.9.9", "v1.2.9", "v1.2.10", "v1.10.2"],
                "detail": str(sv),
            })
            bug = str(parsed.get("bug_line") or "")
            checks.append({
                "name": "可变默认参数缺陷识别",
                "passed": any(w in bug for w in ("默认", "可变", "列表", "共享", "mutable")),
                "detail": bug[:24],
            })
        else:
            checks.append({"name": "JSON 解析校验", "passed": False, "detail": "解析失败"})
    elif probe_id == "pelican_svg":
        meta = extract_and_analyze_svg(output_text)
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
            "passed": (meta["primitives"] >= 12) or (meta["primitives"] + meta["curves"] // 2 >= 18),
            "detail": f"{meta['primitives']}图元 / {meta['paths']}路径",
        })
        checks.append({
            "name": "曲线与配色细节",
            "passed": meta["curves"] >= 4 and meta["colors"] >= 4,
            "detail": f"{meta['curves']}曲线 / {meta['colors']}色" + (f" / {meta['gradients']}渐变" if meta["gradients"] else ""),
        })
        checks.append({
            "name": "SVG 结构评分",
            "passed": meta["score"] >= 60,
            "detail": f"{meta['score']}分 · {meta['tier']}",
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
        "instructions": instructions,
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
    if include_reasoning and reasoning_effort and reasoning_effort not in ("auto", "default", "off"):
        payload["reasoning"] = {"effort": reasoning_effort}
    return payload


def run_provider_benchmark(
    provider: dict[str, Any],
    req_cfg: dict[str, Any],
    emit: Any,
) -> None:
    """Execute a live streaming benchmark against one provider."""
    secrets = provider.get("_secrets") or {}
    codex_ver = get_codex_client_version()

    if not provider["has_credential"]:
        emit({"type": "error", "error": "该厂商未配置 API Key 或 OAuth Token"})
        return

    probe_id = req_cfg.get("probe_id") or "modeltrace_v6"
    if probe_id == "modeltrace_v6":
        probe = PROBES["modeltrace_v6"]
        instructions = probe["instructions"]
        prompt, _mt_len = generate_modeltrace_prompt()
    elif probe_id in PROBES:
        probe = PROBES[probe_id]
        instructions = probe["instructions"]
        prompt = probe["prompt"]
    else:
        instructions = "You are a concise, precise assistant."
        prompt = (req_cfg.get("prompt") or "").strip() or PROBES["fingerprint_std"]["prompt"]

    model_override = (req_cfg.get("model") or "").strip()
    wire_fallback_model = (
        "claude-sonnet-4-6" if provider.get("wire_api") == "messages"
        else ("gemini-2.5-flash" if provider.get("wire_api") == "gemini" else "gpt-5.3-codex")
    )
    model = model_override if model_override else (provider["default_model"] or next(iter(provider.get("synced_models") or []), "") or next(iter(provider.get("catalog_models") or []), "") or wire_fallback_model)

    effort_override = (req_cfg.get("reasoning_effort") or "auto").strip()
    if effort_override == "auto":
        reasoning_effort = provider.get("reasoning_effort") or ""
    elif effort_override == "off":
        reasoning_effort = ""
    else:
        reasoning_effort = effort_override

    timeout_s = float(req_cfg.get("timeout_s") or 90)
    proxy_mode = req_cfg.get("proxy_mode") or "system"
    custom_proxy = req_cfg.get("proxy_url") or ""

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": f"codex_cli_rs/{codex_ver} (Windows; x86_64)",
        "originator": "codex_cli_rs",
        "OpenAI-Beta": "responses=experimental",
    }

    wire = provider["wire_api"]
    if wire in ("messages", "chat", "gemini"):
        reasoning_effort = ""
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if wire == "messages":
        headers["anthropic-version"] = "2023-06-01"
    # Merge provider's custom http_headers from cc-switch TOML
    for hk, hv in (secrets.get("http_headers") or {}).items():
        headers[str(hk)] = str(hv)

    if wire == "messages" and provider["auth_type"] == "api_key":
        headers["x-api-key"] = secrets["api_key"]
    elif wire == "gemini":
        headers["x-goog-api-key"] = secrets["api_key"]
    elif provider["auth_type"] == "chatgpt_oauth":
        headers["Authorization"] = f"Bearer {secrets['access_token']}"
        if secrets.get("account_id"):
            headers["chatgpt-account-id"] = str(secrets["account_id"])
    else:
        headers["Authorization"] = f"Bearer {secrets['api_key']}"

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
    t_start = 0.0
    t_headers = 0.0
    include_reasoning = True

    try:
        attempt_plan: list[tuple[str, bool]] = [(u, True) for u in candidate_urls]
        idx = 0
        while idx < len(attempt_plan):
            url, use_reasoning = attempt_plan[idx]
            idx += 1
            used_url = url
            payload = adapters.payload_for(wire, model, instructions, prompt) if wire in (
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
                })
                return

            t_headers = time.perf_counter()

            # Auto-fallback from /responses to /v1/responses on 404/405
            if r.status in (404, 405) and idx < len(attempt_plan):
                _discard_response(r)
                fallback_notes.append(f"{url} 返回 HTTP {r.status}，已自动尝试下一个接口地址")
                continue

            # Auto-fallback if provider rejects reasoning parameter with HTTP 400
            if r.status == 400 and use_reasoning and reasoning_effort:
                err_preview = r.read(2048).decode("utf-8", errors="replace")
                _discard_response(r)
                if "reasoning" in err_preview.lower() or "effort" in err_preview.lower():
                    fallback_notes.append("服务端不支持 reasoning.effort 参数，已自动移除并重试")
                    include_reasoning = False
                    attempt_plan.insert(idx, (url, False))
                    continue
                emit({
                    "type": "error",
                    "http_status": r.status,
                    "error_tag": classify_error(r.status, err_preview),
                    "error": f"HTTP 400: {err_preview[:400]}",
                    "endpoint": used_url,
                    "ttfb_ms": round((t_headers - t_start) * 1000, 1),
                    "total_ms": round((time.perf_counter() - t_start) * 1000, 1),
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
            # Try to extract clean JSON error message
            err_msg = err_body.strip()
            try:
                ej = json.loads(err_body)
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
            emit({
                "type": "error",
                "http_status": resp.status,
                "error_tag": classify_error(resp.status, err_msg),
                "error": f"HTTP {resp.status}: {err_msg[:450]}",
                "endpoint": used_url,
                "proxy": active_proxy,
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round(total_ms, 1),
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
        buffer = ""
        output_parts: list[str] = []
        reasoning_parts: list[str] = []
        event_sequence: list[str] = []
        event_counts: dict[str, int] = {}
        chunk_times: list[float] = []
        text_chunk_times: list[float] = []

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

        def handle_sse_block(block: str) -> None:
            nonlocal t_first_any, t_first_text, t_last_delta, t_last_text, t_completed, last_emit_progress
            nonlocal stream_error, has_reasoning, wire_protocol, response_id, returned_model, system_fingerprint, usage_obj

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
            if not data_str or data_str == "[DONE]":
                return

            try:
                obj = json.loads(data_str)
            except Exception:
                return
            if not isinstance(obj, dict):
                return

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

            # Text delta
            text_delta = ""
            reasoning_delta = ""

            if wire == "messages" and ev_type != "error":
                wire_protocol = "anthropic_messages_sse"
                if ev_type == "message_start":
                    record_meta_from_response(obj.get("message") or {})
                elif ev_type == "message_delta":
                    usage_obj.update(obj.get("usage") or {})
                elif ev_type == "content_block_delta":
                    delta = obj.get("delta") or {}
                    text_delta = delta.get("text") or ""
                    reasoning_delta = delta.get("thinking") or ""
                    has_reasoning |= bool(reasoning_delta)
                elif ev_type == "message_stop":
                    t_completed = now
            elif wire == "gemini" and "error" not in obj:
                wire_protocol = "gemini_sse"
                returned_model = obj.get("modelVersion") or returned_model
                text_delta, reasoning_delta, usage = adapters.gemini_chunk(obj)
                has_reasoning |= bool(reasoning_delta)
                if obj.get("usageMetadata"):
                    usage_obj = usage
            elif ev_type == "response.output_text.delta":
                text_delta = str(obj.get("delta") or "")
            elif ev_type in (
                "response.reasoning_summary_text.delta",
                "response.reasoning_text.delta",
                "response.reasoning.delta",
            ):
                reasoning_delta = str(obj.get("delta") or "")
                has_reasoning = True
            elif ev_type == "response.output_text.done":
                if not output_parts and obj.get("text"):
                    text_delta = str(obj["text"])
            elif ev_type in ("error", "response.failed") or obj.get("error"):
                err = obj.get("error") or (obj.get("response") or {}).get("error") or obj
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
                delta = (obj["choices"][0].get("delta") or {}) if obj["choices"] else {}
                if delta.get("reasoning_content"):
                    reasoning_delta = str(delta["reasoning_content"])
                    has_reasoning = True
                if delta.get("content"):
                    text_delta = str(delta["content"])

            if reasoning_delta:
                reasoning_parts.append(reasoning_delta)
                chunk_times.append(now)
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
                chunk_times.append(now)
                text_chunk_times.append(now)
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

            # Emit throttled live streaming preview every ~120ms
            if (text_delta or reasoning_delta) and (now - last_emit_progress >= 0.12):
                last_emit_progress = now
                cur_text = "".join(output_parts)
                elapsed_ms = (now - t_start) * 1000.0
                est_tok = estimate_tokens(cur_text) + estimate_tokens("".join(reasoning_parts))
                gen_s = max(0.05, now - (t_first_any or t_start))
                emit({
                    "type": "progress",
                    "elapsed_ms": round(elapsed_ms, 1),
                    "live_tps": round(est_tok / gen_s, 1),
                    "chars": len(cur_text),
                    "preview": cur_text[-240:],
                })

        # Read response bytes incrementally with ZERO client-side buffering delay
        content_type = raw_headers.get("content-type", "")
        try:
            if "text/event-stream" in content_type or (resp.chunked and "application/json" not in content_type):
                decoder = codecs.getincrementaldecoder("utf-8")("replace")
                def iter_unbuffered_bytes():
                    if resp.chunked and resp.supports_chunked_reads():
                        yield from resp.read_chunked(amt=None, decode_content=True)
                    else:
                        while True:
                            data = resp.read1(1024, decode_content=True)
                            if not data:
                                break
                            yield data

                for chunk in iter_unbuffered_bytes():
                    if not chunk:
                        continue
                    buffer += decoder.decode(chunk)
                    buffer = buffer.replace("\r\n", "\n")
                    while "\n\n" in buffer:
                        block, buffer = buffer.split("\n\n", 1)
                        if block.strip():
                            handle_sse_block(block)
                tail = decoder.decode(b"", final=True)
                if tail:
                    buffer += tail
                if buffer.strip():
                    handle_sse_block(buffer)
            else:
                # Non-SSE JSON response fallback
                raw_body = resp.read().decode("utf-8", errors="replace")
                t_now = time.perf_counter()
                wire_protocol = "json_non_stream"
                try:
                    jobj = json.loads(raw_body)
                    if isinstance(jobj, dict):
                        record_meta_from_response(jobj)
                        if jobj.get("error"):
                            eobj = jobj["error"]
                            stream_error = (eobj.get("message") or eobj.get("code") or str(eobj)) if isinstance(eobj, dict) else str(eobj)
                        elif wire == "messages":
                            output_parts.extend(c["text"] for c in jobj.get("content", []) if c.get("text"))
                        elif wire == "gemini":
                            text, thought, usage_obj = adapters.gemini_chunk(jobj)
                            returned_model = jobj.get("modelVersion") or returned_model
                            if text:
                                output_parts.append(text)
                        elif jobj.get("output_text"):
                            output_parts.append(str(jobj["output_text"]))
                        elif isinstance(jobj.get("output"), list):
                            for it in jobj["output"]:
                                if isinstance(it, dict):
                                    for c in it.get("content") or []:
                                        if isinstance(c, dict) and c.get("text"):
                                            output_parts.append(str(c["text"]))
                        elif isinstance(jobj.get("choices"), list) and jobj["choices"]:
                            msg = jobj["choices"][0].get("message") or {}
                            if msg.get("content"):
                                output_parts.append(str(msg["content"]))
                        if output_parts:
                            t_first_any = t_now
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
                "headers": diag_headers,
            })
            return

        t_done = time.perf_counter()
        _discard_response(resp)

        if stream_error and not output_parts:
            emit({
                "type": "error",
                "http_status": resp.status,
                "error_tag": classify_error(resp.status, stream_error),
                "error": stream_error[:500],
                "endpoint": used_url,
                "proxy": active_proxy,
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round((t_done - t_start) * 1000.0, 1),
                "headers": diag_headers,
            })
            return

        t_end = t_completed or t_last_delta or t_done
        total_ms = (t_end - t_start) * 1000.0
        ttft_ms = ((t_first_any - t_start) * 1000.0) if t_first_any else total_ms
        first_text_ms = ((t_first_text - t_start) * 1000.0) if t_first_text else ttft_ms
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
        gen_ms = max(1.0, total_ms - ttft_ms)

        output_text = "".join(output_parts)
        reasoning_text = "".join(reasoning_parts)

        # Token statistics
        usage_input = usage_obj.get("input_tokens") or usage_obj.get("prompt_tokens")
        usage_output = usage_obj.get("output_tokens") or usage_obj.get("completion_tokens")
        otd = usage_obj.get("output_tokens_details") or {}
        itd = usage_obj.get("input_tokens_details") or {}
        reasoning_tokens = otd.get("reasoning_tokens") if isinstance(otd, dict) else None
        cached_tokens = itd.get("cached_tokens") if isinstance(itd, dict) else None

        if isinstance(usage_output, int) and usage_output > 0:
            output_tokens = usage_output
            token_source = "usage"
        else:
            output_tokens = estimate_tokens(output_text) + estimate_tokens(reasoning_text)
            token_source = "estimated"

        # Detect hidden reasoning (reasoning tokens billed but not streamed as deltas)
        hidden_reasoning = bool(
            isinstance(reasoning_tokens, int)
            and reasoning_tokens > 0
            and not reasoning_parts
        )
        visible_tokens = (
            max(1, output_tokens - reasoning_tokens)
            if (isinstance(reasoning_tokens, int) and output_tokens > reasoning_tokens)
            else (output_tokens if not reasoning_tokens else estimate_tokens(output_text))
        )

        # Detect fake streaming (relay buffered entire output into 1-2 burst chunks)
        fake_stream = bool(
            wire_protocol == "json_non_stream"
            or (output_tokens >= 15 and len(chunk_times) <= 2)
            or (output_tokens >= 20 and decode_span_ms < 60.0)
        )

        e2e_tps = round(output_tokens / (total_ms / 1000.0), 2) if (output_tokens > 0 and total_ms > 0) else 0.0
        total_gen_tps = round(output_tokens / (max(1.0, total_ms - ttfb_ms) / 1000.0), 2) if output_tokens > 0 else 0.0

        if fake_stream:
            output_tps = e2e_tps
            visible_tps = round(visible_tokens / (total_ms / 1000.0), 2) if total_ms > 0 else e2e_tps
            tps_method = "e2e_fake_stream"
        elif hidden_reasoning:
            # Exact apples-to-apples visible decode speed: visible_tokens / [first_text .. last_text]
            visible_tps = round(visible_tokens / (max(1.0, visible_span_ms) / 1000.0), 2) if visible_tokens > 0 else 0.0
            output_tps = visible_tps
            tps_method = "visible_decode"
        else:
            output_tps = round(output_tokens / (max(1.0, decode_span_ms) / 1000.0), 2) if output_tokens > 0 else 0.0
            visible_tps = (
                round(visible_tokens / (max(1.0, visible_span_ms) / 1000.0), 2)
                if (visible_tokens > 0 and t_first_text and t_last_text and t_last_text > t_first_text)
                else output_tps
            )
            tps_method = "exact_decode"

        # Inter-chunk timing cadence (streaming smoothness fingerprint)
        inter_ms = [
            (chunk_times[i] - chunk_times[i - 1]) * 1000.0
            for i in range(1, len(chunk_times))
        ]
        avg_inter_ms = round(statistics.mean(inter_ms), 2) if inter_ms else 0.0
        p95_inter_ms = (
            round(sorted(inter_ms)[int(0.95 * (len(inter_ms) - 1))], 2)
            if len(inter_ms) >= 2
            else avg_inter_ms
        )
        jitter_ms = round(statistics.pstdev(inter_ms), 2) if len(inter_ms) >= 2 else 0.0

        # Model match assessment
        req_m = model.lower().strip()
        ret_m = (returned_model or "").lower().strip()
        if not ret_m:
            model_match = "unknown"
        elif ret_m == req_m:
            model_match = "exact"
        elif ret_m.startswith(req_m + "-") or req_m.startswith(ret_m + "-"):
            model_match = "dated_alias"
        else:
            model_match = "mismatch"

        # Normalized Protocol Fingerprint Hash
        server_family = (diag_headers.get("server") or "unknown").split("/")[0].lower().strip()
        id_style = classify_id_style(response_id)
        proto_sig_raw = "|".join([
            ret_m or "none",
            wire_protocol,
            id_style,
            ",".join(sorted(item_id_prefixes)),
            ",".join(event_sequence[:16]),
            server_family,
            "r1" if has_reasoning else "r0",
        ])
        protocol_hash = hashlib.sha256(proto_sig_raw.encode("utf-8")).hexdigest()[:8].upper()

        norm_text = re.sub(r"\s+", " ", output_text).strip()
        text_hash = hashlib.sha256(norm_text.encode("utf-8")).hexdigest()[:8].upper() if norm_text else "EMPTY"

        probe_checks = evaluate_probe_checks(probe_id, output_text)
        checks_passed = sum(1 for c in probe_checks if c["passed"])
        checks_total = len(probe_checks)
        svg_meta = (
            extract_and_analyze_svg(output_text)
            if (probe_id == "pelican_svg" or "<svg" in output_text.lower())
            else None
        )

        result = {
            "type": "done",
            "ok": True,
            "probe_id": probe_id,
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "requested_model": model,
            "returned_model": returned_model or "",
            "model_match": model_match,
            "reasoning_effort_sent": reasoning_effort if include_reasoning else "",
            "endpoint": used_url,
            "proxy": active_proxy,
            "fallback_notes": fallback_notes,
            "http_status": resp.status,
            "metrics": {
                "ttfb_ms": round(ttfb_ms, 1),
                "ttft_ms": round(ttft_ms, 1),
                "first_text_ms": round(first_text_ms, 1),
                "total_ms": round(total_ms, 1),
                "gen_ms": round(gen_ms, 1),
                "decode_span_ms": round(decode_span_ms, 1),
                "output_tps": output_tps,
                "visible_tps": visible_tps,
                "total_gen_tps": total_gen_tps,
                "e2e_tps": e2e_tps,
                "tps_method": tps_method,
                "fake_stream": fake_stream,
                "hidden_reasoning": hidden_reasoning,
                "input_tokens": usage_input,
                "output_tokens": output_tokens,
                "visible_tokens": visible_tokens,
                "reasoning_tokens": reasoning_tokens,
                "cached_tokens": cached_tokens,
                "token_source": token_source,
                "chunk_count": len(chunk_times),
                "avg_inter_ms": avg_inter_ms,
                "p95_inter_ms": p95_inter_ms,
                "jitter_ms": jitter_ms,
                "char_count": len(output_text),
            },
            "fingerprint": {
                "protocol_hash": protocol_hash,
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

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            if not INDEX_HTML.exists():
                self.send_json({"error": "index.html not found"}, status=404)
                return
            content = INDEX_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/modeltrace/fingerprint-core.js":
            if not MODELTRACE_CORE.exists():
                self.send_json({"error": "ModelTrace fingerprint-core.js not found"}, status=404)
                return
            content = MODELTRACE_CORE.read_bytes()
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/modeltrace/unified_bank.json":
            if not MODELTRACE_BANK.exists():
                self.send_json({"error": "ModelTrace unified_bank.json not found"}, status=404)
                return
            content = MODELTRACE_BANK.read_bytes()
            self.send_response(HTTPStatus.OK)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/api/providers":
            app_name = urllib.parse.parse_qs(parsed.query).get("app", ["codex"])[0]
            try:
                if app_name not in adapters.APPS:
                    raise ValueError("未知应用")
                db_info = get_cc_switch_db_info()
                if not db_info["exists"]:
                    self.send_json({
                        "providers": [], "apps": adapters.APPS,
                        "probes": list(PROBES.values()),
                        "system_proxy": get_system_proxy() or "",
                        "db_path": db_info["active_path"],
                        "db_source": db_info["source"],
                        "db_missing": True,
                        "db_error": db_info["error"],
                        "db_candidates": db_info["candidates"],
                        "codex_version": get_codex_client_version(),
                        "all_models": [],
                        "modeltrace_meta": get_modeltrace_meta(),
                        "loaded_at": datetime.now(timezone.utc).isoformat(),
                    })
                    return
                providers = load_providers(app_name)
                all_models: list[str] = []
                for p in providers:
                    for m in (p.get("synced_models") or []) + (p.get("catalog_models") or []):
                        if m not in all_models:
                            all_models.append(m)
                self.send_json({
                    "providers": providers, "apps": adapters.APPS,
                    "probes": list(PROBES.values()),
                    "system_proxy": get_system_proxy() or "",
                    "db_path": db_info["active_path"],
                    "db_source": db_info["source"],
                    "db_missing": False,
                    "db_candidates": db_info["candidates"],
                    "codex_version": get_codex_client_version(),
                    "all_models": all_models,
                    "modeltrace_meta": get_modeltrace_meta(),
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
            self.send_json({"ok": True, "bank": load_custom_bank()})
            return

        if path == "/api/health":
            ev = getattr(self.server, "shutdown_event", None)
            if ev is not None and ev.is_set():
                self.send_json({"ok": False, "shutting_down": True}, status=503)
                return
            self.send_json({"ok": True, "port": PORT})
            return

        if path == "/api/lifecycle":
            ev = getattr(self.server, "shutdown_event", None)
            if ev is not None and ev.is_set():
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
                while ev is None or not ev.wait(timeout=2.0):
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
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/custom-bank":
            qs = urllib.parse.parse_qs(parsed.query)
            model_id = (qs.get("model") or [""])[0].strip()
            bank = load_custom_bank()
            if model_id and model_id in bank["models"]:
                del bank["models"][model_id]
                save_custom_bank(bank)
            self.send_json({"ok": True, "bank": bank})
            return
        self.send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/shutdown":
            self.send_json({"ok": True, "message": "服务即将关闭"})
            if hasattr(self.server, "request_shutdown"):
                self.server.request_shutdown("api/shutdown")
            else:
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if parsed.path == "/api/client-leave":
            qs = urllib.parse.parse_qs(parsed.query)
            client_id = (qs.get("client_id") or [""])[0].strip()
            content_len = int(self.headers.get("Content-Length") or 0)
            if content_len > 0:
                raw = self.rfile.read(content_len)
                if not client_id:
                    try:
                        client_id = str((json.loads(raw.decode("utf-8")) or {}).get("client_id") or "").strip()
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
            content_len = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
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
            content_len = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
                bank = enroll_custom_bank_entry(body)
                self.send_json({"ok": True, "bank": bank})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=400)
            return

        if parsed.path == "/api/providers/sync-models":
            content_len = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                body = {}
            try:
                res = sync_app_provider_models(
                    app=str(body.get("app") or "codex"),
                    provider_id=str(body.get("provider_id") or "").strip(),
                    proxy_mode=str(body.get("proxy_mode") or "system"),
                    custom_proxy=str(body.get("proxy_url") or ""),
                    timeout_s=float(body.get("timeout_s") or 12.0),
                )
                self.send_json(res)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path == "/api/modeltrace/sync":
            content_len = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                body = {}
            try:
                meta = sync_modeltrace_from_github(
                    proxy_mode=body.get("proxy_mode") or "system",
                    custom_proxy=body.get("proxy_url") or "",
                )
                self.send_json({"ok": True, "modeltrace_meta": meta})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path != "/api/test/stream":
            self.send_json({"error": "Not found"}, status=404)
            return

        content_len = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
        try:
            req_cfg = json.loads(raw.decode("utf-8"))
        except Exception:
            self.send_json({"error": "Invalid JSON body"}, status=400)
            return

        provider_id = req_cfg.get("provider_id")
        if not provider_id:
            self.send_json({"error": "Missing provider_id"}, status=400)
            return

        try:
            providers = load_providers(req_cfg.get("app", "codex"), include_secrets=True)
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
        self.send_header("Connection", "close")
        self.end_headers()

        write_lock = threading.Lock()

        def emit(event_obj: dict[str, Any]) -> None:
            line = (json.dumps(event_obj, ensure_ascii=False) + "\n").encode("utf-8")
            with write_lock:
                try:
                    self.wfile.write(line)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        try:
            run_provider_benchmark(provider, req_cfg, emit)
        except Exception as e:
            emit({"type": "error", "error": f"内部异常: {type(e).__name__}: {e}"})


def is_server_already_running() -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{PORT}/api/health", timeout=1.0) as r:
            return r.status == 200
    except Exception:
        return False


def find_app_browser() -> str | None:
    """Locate Edge or Chrome on Windows to open a standalone chromeless desktop app window."""
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    for name in ("msedge.exe", "chrome.exe"):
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
        super().__init__(server_address, RequestHandlerClass)

    def _cancel_timers_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if self._startup_timer is not None:
            self._startup_timer.cancel()
            self._startup_timer = None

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

    def start_startup_watchdog(self, timeout: float = 30.0) -> None:
        with self._lifecycle_lock:
            if not self.auto_shutdown or self.had_client or self.shutdown_event.is_set():
                return
            if self._startup_timer is not None:
                self._startup_timer.cancel()
            t = threading.Timer(timeout, self._shutdown_if_never_connected)
            t.daemon = True
            self._startup_timer = t
            t.start()

    def _shutdown_if_never_connected(self) -> None:
        should_stop = False
        with self._lifecycle_lock:
            self._startup_timer = None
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
            server.start_startup_watchdog(timeout=30.0)
        return False

    profile_dir = DATA_DIR / "app-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        browser,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1420,900",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-features=msEdgeSidebarV2",
    ]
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
                server.start_startup_watchdog(timeout=20.0)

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
        server.start_startup_watchdog(timeout=30.0)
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
            try:
                log_file.flush()
                log_file.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
