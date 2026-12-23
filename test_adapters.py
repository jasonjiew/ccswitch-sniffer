"""Offline protocol regression tests. Never contacts a provider."""
import json
import threading
import time
import http.server
import urllib.request
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

import server


class ProtocolTests(unittest.TestCase):
    def check_stream(self, wire, events, path, auth, field, kind="api_key"):
        provider = dict(id="test", name="test", default_model="demo", auth_type=kind,
                        base_url="https://example.invalid", wire_api=wire,
                        has_credential=True, _secrets={"api_key": "dummy"})
        data = "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in events).encode()
        chunks = iter([bytes([b]) for b in data] + [b""])
        response = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                   chunked=False, read1=lambda _, **kw: next(chunks), release_conn=lambda: None)
        results = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "")
            pool.request.return_value = response
            server.run_provider_benchmark(provider, {"probe_id": "speed_fast"}, results.append)
            args, kwargs = pool.request.call_args
            self.assertTrue(args[1].endswith(path))
            self.assertIn(auth, kwargs["headers"])
            self.assertIn(field, json.loads(kwargs["body"]))
        result = results[-1]
        self.assertEqual(result["type"], "done", result)
        self.assertEqual(result["output_text"], "你好")
        self.assertEqual(result["returned_model"], "demo")
        self.assertEqual(result["metrics"]["output_tokens"], 5)
        self.assertNotIn("dummy", str(results))

    def test_messages(self):
        for kind, auth in [("api_key", "x-api-key"), ("bearer", "Authorization")]:
            self.check_stream("messages", [
                dict(type="message_start", message=dict(model="demo", usage=dict(input_tokens=2))),
                dict(type="content_block_delta", delta=dict(thinking="想")),
                dict(type="content_block_delta", delta=dict(text="你好")),
                dict(type="message_delta", usage=dict(output_tokens=5)), dict(type="message_stop")
            ], "/v1/messages", auth, "messages", kind)

    def test_responses(self):
        self.check_stream("responses", [
            dict(type="response.output_text.delta", delta="你好"),
            dict(type="response.completed", response=dict(model="demo", usage=dict(output_tokens=5)))
        ], "/responses", "Authorization", "input")

    def test_chat(self):
        self.check_stream("chat", [
            dict(model="demo", choices=[dict(delta=dict(content="你好"))]),
            dict(choices=[], usage=dict(completion_tokens=5))
        ], "/v1/chat/completions", "Authorization", "messages")

    def test_gemini(self):
        self.check_stream("gemini", [
            dict(modelVersion="demo", candidates=[dict(content=dict(parts=[dict(text="你好")]))],
                 usageMetadata=dict(candidatesTokenCount=5))
        ], "/v1beta/models/demo:streamGenerateContent?alt=sse", "x-goog-api-key", "contents")




    def test_http11_404_fallback_reuses_pool_cleanly(self):
        class FallbackHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a):
                pass
            def do_POST(self):
                cl = int(self.headers.get("Content-Length") or 0)
                if cl:
                    self.rfile.read(cl)
                if self.path == "/responses":
                    body = b'{"error":"not found"}'
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                sse = (
                    'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                    'data: {"type":"response.completed","response":{"model":"demo","usage":{"output_tokens":3}}}\n\n'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FallbackHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            provider = dict(
                id="fallback-test",
                name="fallback-test",
                default_model="demo",
                auth_type="api_key",
                base_url=f"http://127.0.0.1:{port}",
                wire_api="responses",
                has_credential=True,
                _secrets={"api_key": "dummy"},
            )
            results = []
            server.run_provider_benchmark(
                provider,
                {"probe_id": "speed_fast", "proxy_mode": "direct"},
                results.append,
            )
            result = results[-1]
            self.assertEqual(result["type"], "done", result)
            self.assertTrue(result["endpoint"].endswith("/v1/responses"))
            self.assertEqual(result["output_text"], "ok")
        finally:
            srv.shutdown()
            srv.server_close()


class LifecycleTests(unittest.TestCase):
    def _start_server(self, *, auto_shutdown=True, grace=0.25):
        srv = server.BenchmarkHTTPServer(
            ("127.0.0.1", 0),
            server.BenchmarkHandler,
            auto_shutdown=auto_shutdown,
            idle_shutdown_grace=grace,
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t, f"http://127.0.0.1:{srv.server_address[1]}"

    def _open_sse(self, base_url, client_id):
        resp = urllib.request.urlopen(f"{base_url}/api/lifecycle?client_id={client_id}", timeout=3)
        line = resp.readline()
        self.assertIn(b"connected", line)
        return resp

    def test_auto_shutdown_after_last_window_closes(self):
        srv, t, base = self._start_server(auto_shutdown=True, grace=0.2)
        try:
            sse = self._open_sse(base, "win1")
            with urllib.request.urlopen(f"{base}/api/health", timeout=2) as r:
                self.assertEqual(r.status, 200)
            req = urllib.request.Request(f"{base}/api/client-leave?client_id=win1", method="POST", data=b"")
            with urllib.request.urlopen(req, timeout=2) as r:
                self.assertEqual(r.status, 204)
            sse.close()
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive(), "Server should exit automatically after window closes")
        finally:
            srv.shutdown_event.set()
            srv.cancel_timers()
            srv.shutdown()
            srv.server_close()

    def test_reload_cancels_auto_shutdown(self):
        srv, t, base = self._start_server(auto_shutdown=True, grace=0.35)
        try:
            sse1 = self._open_sse(base, "win1")
            req = urllib.request.Request(f"{base}/api/client-leave?client_id=win1", method="POST", data=b"")
            urllib.request.urlopen(req, timeout=2).close()
            sse1.close()
            time.sleep(0.1)
            sse2 = self._open_sse(base, "win2")
            time.sleep(0.45)
            with urllib.request.urlopen(f"{base}/api/health", timeout=2) as r:
                self.assertEqual(r.status, 200)
            req2 = urllib.request.Request(f"{base}/api/client-leave?client_id=win2", method="POST", data=b"")
            urllib.request.urlopen(req2, timeout=2).close()
            sse2.close()
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
        finally:
            srv.shutdown_event.set()
            srv.cancel_timers()
            srv.shutdown()
            srv.server_close()

    def test_multiple_windows_stay_alive_until_last_closes(self):
        srv, t, base = self._start_server(auto_shutdown=True, grace=0.2)
        try:
            sse1 = self._open_sse(base, "win1")
            sse2 = self._open_sse(base, "win2")
            req1 = urllib.request.Request(f"{base}/api/client-leave?client_id=win1", method="POST", data=b"")
            urllib.request.urlopen(req1, timeout=2).close()
            sse1.close()
            time.sleep(0.35)
            with urllib.request.urlopen(f"{base}/api/health", timeout=2) as r:
                self.assertEqual(r.status, 200)
            req2 = urllib.request.Request(f"{base}/api/client-leave?client_id=win2", method="POST", data=b"")
            urllib.request.urlopen(req2, timeout=2).close()
            sse2.close()
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
        finally:
            srv.shutdown_event.set()
            srv.cancel_timers()
            srv.shutdown()
            srv.server_close()

    def test_api_shutdown_does_not_hang_with_open_sse(self):
        srv, t, base = self._start_server(auto_shutdown=True, grace=5.0)
        sse = None
        try:
            sse = self._open_sse(base, "win1")
            req = urllib.request.Request(f"{base}/api/shutdown", method="POST", data=b"")
            with urllib.request.urlopen(req, timeout=2) as r:
                self.assertEqual(r.status, 200)
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive(), "Server should exit cleanly even with active SSE")
            srv.server_close()
        finally:
            if sse is not None:
                sse.close()
            srv.shutdown_event.set()
            srv.cancel_timers()
            srv.shutdown()
            srv.server_close()



class ModelSyncTests(unittest.TestCase):
    def test_claude_desktop_reads_model_routes_without_hardcoded_fallback(self):
        row = dict(id="p1", name="TestRelay", is_current=1, category="custom",
                   meta=json.dumps({
                       "apiFormat": "anthropic",
                       "claudeDesktopModelRoutes": {
                           "claude-sonnet-4-6": {"model": "glm-5.2"},
                           "claude-opus-4-8": {"model": "glm-5.2"},
                       },
                   }))
        cfg = {"env": {"ANTHROPIC_BASE_URL": "https://relay.invalid", "ANTHROPIC_API_KEY": "sk-test"}}
        item = server.adapters.read_provider("claude-desktop", row, cfg, private=False)
        self.assertEqual(item["default_model"], "glm-5.2")
        self.assertEqual(item["catalog_models"], ["glm-5.2"])

    def test_fetch_models_openai_anthropic_gemini(self):
        class ModelsHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a):
                pass
            def do_GET(self):
                if self.path == "/v1/models":
                    if self.headers.get("anthropic-version"):
                        # Simulate relay requiring Bearer instead of x-api-key on /v1/models
                        if self.headers.get("Authorization") != "Bearer sk-anth":
                            self.send_response(401)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        body = json.dumps({"data": [{"id": "claude-opus-5-5"}, {"id": "claude-sonnet-4-6"}]}).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    # Force 404 on /v1/models to test fallback to /models for OpenAI
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/models":
                    body = json.dumps({"data": [{"id": "gpt-6.3-astra"}, {"id": "gpt-6.1-sol"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/v1beta/models":
                    if self.headers.get("x-goog-api-key") != "sk-gem":
                        self.send_response(401)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    body = json.dumps({
                        "models": [
                            {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": ["generateContent"]},
                            {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
                        ]
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ModelsHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            p_oai = dict(id="o1", base_url=f"http://127.0.0.1:{port}", wire_api="responses",
                         auth_type="api_key", has_credential=True, _secrets={"api_key": "sk-oai"})
            r_oai = server.fetch_provider_models(p_oai, proxy_mode="direct")
            self.assertTrue(r_oai["ok"], r_oai)
            self.assertEqual(r_oai["models"], ["gpt-6.3-astra", "gpt-6.1-sol"])

            p_anth = dict(id="a1", base_url=f"http://127.0.0.1:{port}", wire_api="messages",
                          auth_type="api_key", has_credential=True, _secrets={"api_key": "sk-anth"})
            r_anth = server.fetch_provider_models(p_anth, proxy_mode="direct")
            self.assertTrue(r_anth["ok"], r_anth)
            self.assertEqual(r_anth["models"], ["claude-opus-5-5", "claude-sonnet-4-6"])

            p_gem = dict(id="g1", base_url=f"http://127.0.0.1:{port}", wire_api="gemini",
                         auth_type="api_key", has_credential=True, _secrets={"api_key": "sk-gem"})
            r_gem = server.fetch_provider_models(p_gem, proxy_mode="direct")
            self.assertTrue(r_gem["ok"], r_gem)
            self.assertEqual(r_gem["models"], ["gemini-2.5-pro"])
        finally:
            srv.shutdown()
            srv.server_close()




class PelicanSvgAndBugfixTests(unittest.TestCase):
    def test_pelican_svg_rich_vs_degraded_and_edge_cases(self):
        rich_svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 450">
          <defs>
            <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stop-color="#87ceeb"/>
              <stop offset="100%" stop-color="#e0f2fe"/>
            </linearGradient>
          </defs>
          <rect width="600" height="450" fill="url(#sky)"/>
          <rect y="360" width="600" height="90" fill="#94a3b8"/>
          <g id="bike">
            <circle cx="180" cy="340" r="60" fill="none" stroke="#1e293b" stroke-width="8"/>
            <circle cx="420" cy="340" r="60" fill="none" stroke="#1e293b" stroke-width="8"/>
            <circle cx="180" cy="340" r="8" fill="#475569"/>
            <circle cx="420" cy="340" r="8" fill="#475569"/>
            <line x1="180" y1="280" x2="180" y2="400" stroke="#64748b"/>
            <line x1="120" y1="340" x2="240" y2="340" stroke="#64748b"/>
            <line x1="420" y1="280" x2="420" y2="400" stroke="#64748b"/>
            <line x1="360" y1="340" x2="480" y2="340" stroke="#64748b"/>
            <path d="M180 340 L280 250 L390 250 L420 340 Z" fill="none" stroke="#dc2626" stroke-width="6"/>
            <path d="M280 250 L300 340 L180 340" fill="none" stroke="#b91c1c" stroke-width="5"/>
            <path d="M390 250 C400 220 420 210 445 215" fill="none" stroke="#334155" stroke-width="5"/>
            <ellipse cx="265" cy="242" rx="22" ry="7" fill="#0f172a"/>
          </g>
          <g id="pelican">
            <path d="M220 230 C210 180 260 150 310 175 C350 195 340 245 280 250 C245 253 225 245 220 230 Z" fill="#f8fafc" stroke="#334155" stroke-width="3"/>
            <path d="M245 190 C270 175 305 182 325 205 C300 218 265 215 245 190 Z" fill="#cbd5e1" stroke="#475569" stroke-width="2"/>
            <path d="M300 175 C310 140 330 120 355 125 C372 128 375 148 360 162 C345 175 320 180 300 175 Z" fill="#ffffff" stroke="#334155" stroke-width="3"/>
            <path d="M362 132 C410 128 455 136 472 146 C440 150 398 150 362 146 Z" fill="#f59e0b" stroke="#b45309" stroke-width="2"/>
            <path d="M362 146 C395 148 438 148 468 148 C452 182 402 192 365 170 C358 164 358 154 362 146 Z" fill="#fbbf24" stroke="#d97706" stroke-width="2"/>
            <circle cx="352" cy="138" r="5" fill="#0f172a"/>
            <circle cx="354" cy="136" r="1.5" fill="#ffffff"/>
            <path d="M285 250 Q295 295 305 335 Q318 338 326 332" fill="none" stroke="#ea580c" stroke-width="5"/>
            <path d="M268 250 Q275 290 292 315 Q305 318 312 312" fill="none" stroke="#ea580c" stroke-width="5"/>
            <path d="M318 190 Q365 202 428 214" fill="none" stroke="#e2e8f0" stroke-width="10"/>
          </g>
        </svg>"""
        rich_meta = server.extract_and_analyze_svg(rich_svg)
        self.assertTrue(rich_meta["has_svg"])
        self.assertTrue(rich_meta["valid_xml"])
        self.assertTrue(rich_meta["has_viewbox"])
        self.assertGreaterEqual(rich_meta["score"], 85, rich_meta)
        self.assertEqual(rich_meta["tier_class"], "green")
        checks = server.evaluate_probe_checks("pelican_svg", rich_svg)
        self.assertEqual(len(checks), 6)
        self.assertTrue(all(c["passed"] for c in checks), checks)

        # Degraded / overly simplistic SVG should score low and warn
        dumb_svg = '<svg viewBox="0 0 100 100"><circle cx="25" cy="70" r="10"/><circle cx="75" cy="70" r="10"/><line x1="25" y1="70" x2="75" y2="70" stroke="black"/></svg>'
        dumb_meta = server.extract_and_analyze_svg(dumb_svg)
        self.assertTrue(dumb_meta["valid_xml"])
        self.assertLess(dumb_meta["score"], 50, dumb_meta)
        self.assertIn("降智", dumb_meta["tier"])

        # Markdown-fenced SVG still extracts cleanly
        fenced = "```svg\n" + dumb_svg + "\n```"
        fenced_meta = server.extract_and_analyze_svg(fenced)
        self.assertTrue(fenced_meta["has_svg"])
        self.assertFalse(fenced_meta["no_markdown_fence"])

        # Truncated SVG without closing tag
        trunc = '<svg viewBox="0 0 600 450"><circle cx="100" cy="100" r="20"'
        trunc_meta = server.extract_and_analyze_svg(trunc)
        self.assertFalse(trunc_meta["has_svg"])
        self.assertTrue(trunc_meta["truncated"])
        self.assertEqual(trunc_meta["score"], 5)

        # Malformed XML SVG
        broken = '<svg viewBox="0 0 600 450"><path d="M0 0"></svg>'
        broken_meta = server.extract_and_analyze_svg(broken)
        self.assertTrue(broken_meta["has_svg"])
        self.assertFalse(broken_meta["valid_xml"])
        self.assertLessEqual(broken_meta["score"], 25)

    def test_pelican_svg_benchmark_attaches_svg_meta(self):
        provider = dict(id="pel1", name="pel1", default_model="demo", auth_type="api_key",
                        base_url="https://example.invalid", wire_api="responses",
                        has_credential=True, _secrets={"api_key": "dummy"})
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 450"><circle cx="180" cy="340" r="50" fill="none" stroke="#111"/><circle cx="420" cy="340" r="50" fill="none" stroke="#111"/></svg>'
        events = [
            dict(type="response.output_text.delta", delta=svg[:60]),
            dict(type="response.output_text.delta", delta=svg[60:]),
            dict(type="response.completed", response=dict(model="demo", usage=dict(output_tokens=42))),
        ]
        data = "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in events).encode()
        chunks = iter([data, b""])
        response = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                   chunked=False, read1=lambda _, **kw: next(chunks), release_conn=lambda: None)
        results = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = response
            server.run_provider_benchmark(provider, {"probe_id": "pelican_svg"}, results.append)
        done = results[-1]
        self.assertEqual(done["type"], "done", done)
        self.assertEqual(done["probe_id"], "pelican_svg")
        self.assertIsNotNone(done["fingerprint"]["svg_meta"])
        self.assertTrue(done["fingerprint"]["svg_meta"]["valid_xml"])

    def test_mid_stream_timeout_and_sse_error_have_error_tag(self):
        provider = dict(id="err1", name="err1", default_model="demo", auth_type="api_key",
                        base_url="https://example.invalid", wire_api="responses",
                        has_credential=True, _secrets={"api_key": "dummy"})

        # Case 1: mid-stream TimeoutError after receiving partial output
        calls = {"n": 0}
        def flaky_read1(_, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n'
            raise TimeoutError("read timed out")

        resp1 = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                chunked=False, read1=flaky_read1, release_conn=lambda: None)
        res1 = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp1
            server.run_provider_benchmark(provider, {"probe_id": "speed_fast"}, res1.append)
        err1 = res1[-1]
        self.assertEqual(err1["type"], "error")
        self.assertEqual(err1["error_tag"], "请求超时")
        self.assertIn("已接收 5 字符", err1["error"])

        # Case 2: SSE error event with rate_limit gets classified error_tag
        sse_err = b'data: {"type":"error","error":{"message":"rate_limit exceeded"}}\n\n'
        chunks2 = iter([sse_err, b""])
        resp2 = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                chunked=False, read1=lambda _, **kw: next(chunks2), release_conn=lambda: None)
        res2 = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp2
            server.run_provider_benchmark(provider, {"probe_id": "speed_fast"}, res2.append)
        err2 = res2[-1]
        self.assertEqual(err2["type"], "error")
        self.assertEqual(err2["error_tag"], "触发限流 (429)")

    def test_gemini_thinking_tokens_and_chat_empty_usage_guard(self):
        # Gemini with thoughtsTokenCount
        p_gem = dict(id="g-think", name="g-think", default_model="gemini-2.5-pro", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="gemini",
                     has_credential=True, _secrets={"api_key": "dummy"})
        g_events = [
            dict(modelVersion="gemini-2.5-pro",
                 candidates=[dict(content=dict(parts=[dict(text="思考", thought=True), dict(text="答案")]))],
                 usageMetadata=dict(promptTokenCount=12, candidatesTokenCount=10, thoughtsTokenCount=40)),
        ]
        g_data = "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in g_events).encode()
        g_chunks = iter([g_data, b""])
        g_resp = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                 chunked=False, read1=lambda _, **kw: next(g_chunks), release_conn=lambda: None)
        g_res = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = g_resp
            server.run_provider_benchmark(p_gem, {"probe_id": "speed_fast"}, g_res.append)
        g_done = g_res[-1]
        self.assertEqual(g_done["metrics"]["output_tokens"], 50)
        self.assertEqual(g_done["metrics"]["reasoning_tokens"], 40)
        self.assertEqual(g_done["metrics"]["visible_tokens"], 10)

        # Chat Completions with empty usage: {} trailing chunk should not clobber earlier real usage
        p_chat = dict(id="c-usage", name="c-usage", default_model="demo", auth_type="api_key",
                      base_url="https://example.invalid", wire_api="chat",
                      has_credential=True, _secrets={"api_key": "dummy"})
        c_events = [
            dict(model="demo", choices=[dict(delta=dict(content="ok"))]),
            dict(choices=[], usage=dict(prompt_tokens=8, completion_tokens=15)),
            dict(choices=[], usage={}),
        ]
        c_data = "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in c_events).encode()
        c_chunks = iter([c_data, b""])
        c_resp = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                 chunked=False, read1=lambda _, **kw: next(c_chunks), release_conn=lambda: None)
        c_res = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = c_resp
            server.run_provider_benchmark(p_chat, {"probe_id": "speed_fast"}, c_res.append)
        c_done = c_res[-1]
        self.assertEqual(c_done["metrics"]["output_tokens"], 15)
        self.assertEqual(c_done["metrics"]["token_source"], "usage")



    def test_classify_error_proxy_vs_http_status_and_invalid_app(self):
        self.assertEqual(server.classify_error(502, "Bad Gateway from upstream proxy"), "上游服务端异常 (502)")
        self.assertEqual(server.classify_error(403, "proxy access denied"), "拒绝访问 (403)")
        self.assertEqual(server.classify_error(407, "Proxy Authentication Required"), "代理连接失败")
        self.assertEqual(server.classify_error(None, "ProxyError: Cannot connect to proxy"), "代理连接失败")

        # Invalid app query returns HTTP 400
        srv = server.BenchmarkHTTPServer(("127.0.0.1", 0), server.BenchmarkHandler, auto_shutdown=False)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with self.assertRaises(urllib.request.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/providers?app=nonexistent_app", timeout=3)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fetch_models_anthropic_bearer_falls_back_to_x_api_key(self):
        class AnthBearerFallbackHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a):
                pass
            def do_GET(self):
                if self.path == "/v1/models" and self.headers.get("x-api-key") == "sk-tok":
                    body = json.dumps({"data": [{"id": "claude-sonnet-4-6"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AnthBearerFallbackHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            p_anth = dict(id="a-bearer", base_url=f"http://127.0.0.1:{port}", wire_api="messages",
                          auth_type="bearer", has_credential=True, _secrets={"api_key": "sk-tok"})
            res = server.fetch_provider_models(p_anth, proxy_mode="direct")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["models"], ["claude-sonnet-4-6"])
        finally:
            srv.shutdown()
            srv.server_close()



    def test_cc_switch_db_custom_dir_and_missing_graceful_api(self):
        import sqlite3, tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_dir = root / "portable #1"
            db_dir.mkdir()
            db_file = db_dir / "cc-switch.db"
            conn = sqlite3.connect(db_file)
            conn.execute(
                "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, category TEXT, "
                "is_current INTEGER, sort_index INTEGER, created_at TEXT, website_url TEXT, "
                "notes TEXT, icon TEXT, icon_color TEXT, settings_config TEXT, meta TEXT, provider_type TEXT)"
            )
            sc_json = json.dumps({
                "auth": {"OPENAI_API_KEY": "sk-demo"},
                "config": 'model = "gpt-5.3-codex"\n',
            })
            conn.execute(
                "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("p1", "codex", "Demo", "custom", 1, 0, "2026-01-01", "", "", "", "", sc_json, "{}", "custom"),
            )
            conn.commit()
            conn.close()

            cfg_file = root / "app_config.json"
            missing_db = root / "does-not-exist" / "cc-switch.db"
            with patch.object(server, "APP_CONFIG_PATH", cfg_file), patch.object(server, "CC_SWITCH_DB", missing_db):
                # Passing directory automatically resolves cc-switch.db inside it (even with '#' in path)
                info = server.set_custom_cc_switch_db(str(db_dir))
                self.assertTrue(info["exists"])
                self.assertEqual(info["source"], "custom")
                self.assertEqual(info["provider_count"], 1)
                provs = server.load_providers("codex")
                self.assertEqual(len(provs), 1)
                self.assertEqual(provs[0]["name"], "Demo")

                # Resetting custom path falls back to auto/missing gracefully
                with patch.object(server, "discover_cc_switch_dbs", return_value=[]):
                    reset_info = server.set_custom_cc_switch_db("")
                    self.assertFalse(reset_info["exists"])
                    self.assertEqual(reset_info["source"], "missing")

if __name__ == "__main__":
    unittest.main()

