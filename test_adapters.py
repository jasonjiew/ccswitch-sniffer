"""Offline protocol regression tests. Never contacts a provider."""
import json
import tempfile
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
    def test_sse_framing_across_bytes_and_event_boundaries(self):
        data = "\r\nevent: update\r\ndata: 测试\r\n\r\ndata: 2\n\ndata: 3\n\ndata: 末尾".encode()
        expected = ["event: update\ndata: 测试", "data: 2", "data: 3", "data: 末尾"]
        for n in (1, 2, 7, len(data)):
            self.assertEqual(list(server.iter_sse_blocks(data[i:i+n] for i in range(0, len(data), n))), expected)
        chunks = iter([b"data: one\n\n", b"data: two\n\n"])
        self.assertEqual(next(server.iter_sse_blocks(chunks)), "data: one")
        self.assertEqual(next(chunks), b"data: two\n\n")
        self.assertEqual(list(server.iter_sse_blocks([b"x" * 256] * 1600 + [b"\r", b"", b"\n\r\n"])), ["x" * 409600])
        self.assertEqual(list(server.iter_sse_blocks([b"data: x\n\n" * 4000])), ["data: x"] * 4000)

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
        self.assertEqual(result["metrics"]["tps_method"], "e2e_short")
        self.assertEqual(result["metrics"]["output_tps"], result["metrics"]["e2e_tps"])
        self.assertFalse(result["metrics"]["fake_stream"])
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
    def test_app_prefers_chrome_and_keeps_edge_profile_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chrome = root / "Google/Chrome/Application/chrome.exe"
            edge = root / "Microsoft/Edge/Application/msedge.exe"
            for browser in (chrome, edge):
                browser.parent.mkdir(parents=True)
                browser.touch()
            with (patch.dict(server.os.environ, {"PROGRAMFILES": tmp, "PROGRAMFILES(X86)": tmp,
                                                 "LOCALAPPDATA": tmp}),
                  patch.object(server.shutil, "which", return_value=None),
                  patch.object(server, "DATA_DIR", root),
                  patch.object(server.subprocess, "Popen") as launch):
                url = "http://127.0.0.1:18923/"
                self.assertTrue(server.launch_standalone_window(url))
                args = launch.call_args.args[0]
                self.assertEqual(args[0], str(chrome))
                self.assertIn(f"--app={url}", args)
                self.assertIn(f"--user-data-dir={root / 'app-profile-chrome'}", args)
                self.assertIn("--disable-background-mode", args)
                self.assertIn("--disable-background-networking", args)
                chrome.unlink()
                self.assertTrue(server.launch_standalone_window(url))
                args = launch.call_args.args[0]
                self.assertEqual(args[0], str(edge))
                self.assertIn(f"--app={url}", args)
                self.assertFalse(any(arg.startswith("--user-data-dir") for arg in args))
                self.assertFalse((root / "app-profile").exists())

    def test_lifecycle_without_shutdown_event_waits_between_pings(self):
        # The alternate server has no shutdown_event. A busy loop would send the
        # first ping immediately after connecting, flooding the idle client.
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.BenchmarkHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            with self._open_sse(f"http://127.0.0.1:{srv.server_port}", "plain") as sse:
                self.assertEqual(sse.readline(), b"data: ok\n")
                self.assertEqual(sse.readline(), b"\n")
                start = time.monotonic()
                self.assertEqual(sse.readline(), b": ping\n")
                self.assertGreater(time.monotonic() - start, 1.0)
        finally:
            srv.shutdown()
            srv.server_close()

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
        # Logarithmic complexity curve should avoid saturating moderate SVGs near 100
        self.assertGreaterEqual(rich_meta["score"], 55, rich_meta)
        self.assertLess(rich_meta["score"], 85, rich_meta)
        self.assertEqual(sum(rich_meta["score_breakdown"].values()), rich_meta["score"])
        default_checks = server.evaluate_probe_checks("pelican_svg", rich_svg)
        self.assertFalse(next(c["passed"] for c in default_checks if c["name"] == "纯矢量循环动画"))
        checks = server.evaluate_probe_checks("pelican_svg", rich_svg, svg_meta=rich_meta)
        self.assertEqual(len(checks), 6)
        self.assertTrue(all(c["passed"] for c in checks if c["name"] != "SVG ????"), checks)

        # A much more detailed SVG should clearly outscore the baseline rich_svg
        extra_paths = "".join(
            f'<g id="d{i}"><path d="M{i*5} 10 C{i*5+3} 20 {i*5+7} 30 {i*5+10} 40 Q{i*5+12} 50 {i*5+15} 60" fill="#{i%15:x}{(i*3)%15:x}{(i*7)%15:x}" stroke="#{(i*5)%15:x}2233"/></g>'
            for i in range(45)
        )
        detailed_svg = rich_svg.replace("</svg>", f'<defs><radialGradient id="g2"/><linearGradient id="g3"/></defs>{extra_paths}</svg>')
        detailed_meta = server.extract_and_analyze_svg(detailed_svg)
        self.assertGreater(detailed_meta["score"], rich_meta["score"] + 15, (rich_meta["score"], detailed_meta["score"]))
        self.assertEqual(detailed_meta["tier_class"], "green")

        # Degraded / overly simplistic SVG should score low and warn
        dumb_svg = '<svg viewBox="0 0 100 100"><circle cx="25" cy="70" r="10"/><circle cx="75" cy="70" r="10"/><line x1="25" y1="70" x2="75" y2="70" stroke="black"/></svg>'
        dumb_meta = server.extract_and_analyze_svg(dumb_svg)
        self.assertTrue(dumb_meta["valid_xml"])
        self.assertLess(dumb_meta["score"], 45, dumb_meta)
        self.assertIn("极简", dumb_meta["tier"])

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
        self.assertTrue(done["fingerprint"]["svg_meta"]["require_animation"])
        self.assertEqual(done["fingerprint"]["svg_meta"]["score_breakdown"]["animation"], 0)
        self.assertEqual(done["used_prompt"], server.PROBES["pelican_svg"]["prompt"])
        self.assertFalse(next(c["passed"] for c in done["fingerprint"]["probe_checks"] if c["name"] == "纯矢量循环动画"))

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

    def test_messages_pelican_max_tokens_and_400_downgrade(self):
        provider = dict(id="m-cap", name="m-cap", default_model="claude-sonnet-4-6", auth_type="api_key",
                        base_url="https://example.invalid", wire_api="messages",
                        has_credential=True, _secrets={"api_key": "dummy"})
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 450"><circle cx="100" cy="100" r="30"/></svg>'
        sse = (
            'data: ' + json.dumps({"type": "message_start", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 10}}}) + '\n\n'
            'data: ' + json.dumps({"type": "content_block_delta", "delta": {"text": svg}}) + '\n\n'
            'data: ' + json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 25}}) + '\n\n'
            'data: {"type": "message_stop"}\n\n'
        ).encode()
        seen_caps = []
        chunks = iter([sse, b""])
        err_resp = SimpleNamespace(
            status=400, headers={},
            read=lambda n=-1: b'{"error":{"message":"max_tokens exceeds model maximum allowed 8192"}}',
            close=lambda: None, release_conn=lambda: None,
        )
        ok_resp = SimpleNamespace(
            status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
            read1=lambda _, **kw: next(chunks), close=lambda: None, release_conn=lambda: None,
        )

        def fake_request(method, url, body=None, **kw):
            payload = json.loads(body.decode("utf-8"))
            seen_caps.append(payload.get("max_tokens"))
            return err_resp if len(seen_caps) == 1 else ok_resp

        res = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.side_effect = fake_request
            server.run_provider_benchmark(provider, {"probe_id": "pelican_svg"}, res.append)
        self.assertEqual(seen_caps, [16384, 8192])
        done = res[-1]
        self.assertEqual(done["type"], "done", done)
        self.assertTrue(done["fingerprint"]["svg_meta"]["has_svg"])
        self.assertEqual(done["fingerprint"]["finish_reason"], "end_turn")
        self.assertTrue(any("8192" in n for n in done["fallback_notes"]))

    def test_responses_completed_fallback_and_svg_normalization(self):
        # Responses relay emits only response.completed with output[].content[].text
        provider = dict(id="resp-fb", name="resp-fb", default_model="demo", auth_type="api_key",
                        base_url="https://example.invalid", wire_api="responses",
                        has_credential=True, _secrets={"api_key": "dummy"})
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 450"><circle cx="200" cy="200" r="40"/></svg>'
        ev = {
            "type": "response.completed",
            "response": {
                "model": "demo",
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": svg}]}],
                "usage": {"input_tokens": 5, "output_tokens": 30},
            },
        }
        data = ("data: " + json.dumps(ev) + "\n\n").encode()
        chunks = iter([data, b""])
        resp = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                               read1=lambda _, **kw: next(chunks), release_conn=lambda: None)
        res = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp
            server.run_provider_benchmark(provider, {"probe_id": "pelican_svg"}, res.append)
        done = res[-1]
        self.assertEqual(done["type"], "done", done)
        self.assertTrue(done["metrics"]["fake_stream"])
        self.assertTrue(done["fingerprint"]["svg_meta"]["valid_xml"])
        self.assertTrue(any("兜底" in n for n in done["fallback_notes"]))

        # HTML-escaped SVG and svg: prefix normalization
        esc_svg = "&lt;svg viewBox=&quot;0 0 600 450&quot;&gt;&lt;circle cx=&quot;50&quot; cy=&quot;50&quot; r=&quot;20&quot;/&gt;&lt;/svg&gt;"
        esc_meta = server.extract_and_analyze_svg(esc_svg)
        self.assertTrue(esc_meta["has_svg"], esc_meta)
        self.assertTrue(esc_meta["valid_xml"], esc_meta)
        self.assertEqual(esc_meta["normalized_from"], "html_escaped")

        pfx_svg = '<svg:svg viewBox="0 0 600 450"><svg:circle cx="50" cy="50" r="20"/></svg:svg>'
        pfx_meta = server.extract_and_analyze_svg(pfx_svg)
        self.assertTrue(pfx_meta["has_svg"], pfx_meta)
        self.assertTrue(pfx_meta["valid_xml"], pfx_meta)
        self.assertEqual(pfx_meta["normalized_from"], "svg_prefix")

        # Empty string gives explicit empty parse_error
        empty_meta = server.extract_and_analyze_svg("")
        self.assertFalse(empty_meta["has_svg"])
        self.assertIn("空", empty_meta["parse_error"])

    def test_cross_wire_concat_sse_and_empty_output_diagnostics(self):
        # 1. Cross-wire: messages config receiving OpenAI choices SSE with list content blocks & no blank line separator
        p_msg = dict(id="xw", name="xw", default_model="demo", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="messages",
                     has_credential=True, _secrets={"api_key": "dummy"})
        concat = (
            'data: ' + json.dumps({"model": "demo", "choices": [{"delta": {"content": [{"type": "text", "text": "<svg viewBox=\"0 0 100 100\">"}]}}]}) + '\n'
            'data: ' + json.dumps({"choices": [{"delta": {"content": "</svg>"}, "finish_reason": "stop"}], "usage": {"completion_tokens": 9}}) + '\n\n'
        ).encode()
        ch1 = iter([concat, b""])
        r1 = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                             read1=lambda _, **kw: next(ch1), release_conn=lambda: None)
        out1 = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = r1
            server.run_provider_benchmark(p_msg, {"probe_id": "pelican_svg"}, out1.append)
        d1 = out1[-1]
        self.assertEqual(d1["type"], "done", d1)
        self.assertEqual(d1["output_text"], '<svg viewBox="0 0 100 100"></svg>')
        self.assertEqual(d1["fingerprint"]["finish_reason"], "stop")

        # 2. Reasoning exhausts budget -> explicit error instead of fake "ok" with 0 B
        think_sse = (
            'data: ' + json.dumps({"type": "content_block_delta", "delta": {"thinking": "deep thinking"}}) + '\n\n'
            'data: ' + json.dumps({"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 16384}}) + '\n\n'
            'data: {"type": "message_stop"}\n\n'
        ).encode()
        ch2 = iter([think_sse, b""])
        r2 = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                             read1=lambda _, **kw: next(ch2), release_conn=lambda: None)
        out2 = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = r2
            server.run_provider_benchmark(p_msg, {"probe_id": "pelican_svg"}, out2.append)
        e2 = out2[-1]
        self.assertEqual(e2["type"], "error", e2)
        self.assertEqual(e2["error_tag"], "思考耗尽额度")
        self.assertEqual(e2["finish_reason"], "max_tokens")
        self.assertIn("message_delta", e2["event_counts"])

        # 3. Non-SSE chat JSON with list content blocks
        p_chat = dict(id="ns", name="ns", default_model="demo", auth_type="api_key",
                      base_url="https://example.invalid", wire_api="chat",
                      has_credential=True, _secrets={"api_key": "dummy"})
        body3 = json.dumps({
            "model": "demo",
            "choices": [{"finish_reason": "stop", "message": {"content": [{"type": "text", "text": "ok-list"}]}}],
            "usage": {"completion_tokens": 4},
        }).encode()
        r3 = SimpleNamespace(status=200, headers={"Content-Type": "application/json"}, chunked=False,
                             read=lambda: body3, release_conn=lambda: None)
        out3 = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = r3
            server.run_provider_benchmark(p_chat, {"probe_id": "speed_fast"}, out3.append)
        d3 = out3[-1]
        self.assertEqual(d3["type"], "done", d3)
        self.assertEqual(d3["output_text"], "ok-list")

        # 4. Refusal, tool call, and unrecognized SSE events
        p_resp = dict(id="rf", name="rf", default_model="demo", auth_type="api_key",
                      base_url="https://example.invalid", wire_api="responses",
                      has_credential=True, _secrets={"api_key": "dummy"})
        cases = [
            ('data: ' + json.dumps({"type": "response.refusal.delta", "delta": "cannot draw"}) + '\n\n', "模型拒答/拦截"),
            ('data: ' + json.dumps({"type": "response.output_item.added", "item": {"type": "function_call", "id": "fc_1"}}) + '\n\n', "触发工具调用"),
            ('data: ' + json.dumps({"type": "custom.unknown.event"}) + '\n\n', "空输出/格式不兼容"),
        ]
        for payload_s, expected_tag in cases:
            ch = iter([payload_s.encode(), b""])
            rr = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                 read1=lambda _, **kw: next(ch), release_conn=lambda: None)
            out = []
            with patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.return_value = rr
                server.run_provider_benchmark(p_resp, {"probe_id": "pelican_svg"}, out.append)
            self.assertEqual(out[-1]["type"], "error", out[-1])
            self.assertEqual(out[-1]["error_tag"], expected_tag, out[-1])


    def test_animated_pelican_probe_scoring_and_script_detection(self):
        base_svg_inner = """
          <defs><linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#87ceeb"/><stop offset="100%" stop-color="#e0f2fe"/></linearGradient></defs>
          <rect width="600" height="450" fill="url(#sky)"/>
          <g id="bike">
            <circle cx="180" cy="340" r="60" fill="none" stroke="#1e293b" stroke-width="8"/>
            <circle cx="420" cy="340" r="60" fill="none" stroke="#1e293b" stroke-width="8"/>
            <line x1="180" y1="280" x2="180" y2="400" stroke="#64748b"/>
            <line x1="420" y1="280" x2="420" y2="400" stroke="#64748b"/>
            <path d="M180 340 L280 250 L390 250 L420 340 Z" fill="none" stroke="#dc2626" stroke-width="6"/>
            <path d="M280 250 L300 340 L180 340" fill="none" stroke="#b91c1c" stroke-width="5"/>
            <ellipse cx="265" cy="242" rx="22" ry="7" fill="#0f172a"/>
          </g>
          <g id="pelican">
            <path d="M220 230 C210 180 260 150 310 175 C350 195 340 245 280 250 Z" fill="#f8fafc" stroke="#334155" stroke-width="3"/>
            <path d="M245 190 C270 175 305 182 325 205 C300 218 265 215 245 190 Z" fill="#cbd5e1" stroke="#475569" stroke-width="2"/>
            <path d="M300 175 C310 140 330 120 355 125 C372 128 375 148 360 162 Z" fill="#ffffff" stroke="#334155" stroke-width="3"/>
            <path d="M362 132 C410 128 455 136 472 146 C440 150 398 150 362 146 Z" fill="#f59e0b" stroke="#b45309" stroke-width="2"/>
            <path d="M362 146 C395 148 438 148 468 148 C452 182 402 192 365 170 Z" fill="#fbbf24" stroke="#d97706" stroke-width="2"/>
            <circle cx="352" cy="138" r="5" fill="#0f172a"/>
            <path d="M285 250 Q295 295 305 335 Q318 338 326 332" fill="none" stroke="#ea580c" stroke-width="5"/>
            <path d="M268 250 Q275 290 292 315 Q305 318 312 312" fill="none" stroke="#ea580c" stroke-width="5"/>
            <path d="M318 190 Q365 202 428 214" fill="none" stroke="#e2e8f0" stroke-width="10"/>
          </g>
        """
        smil_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 450">' + base_svg_inner + (
            '<animateTransform attributeName="transform" type="rotate" from="0 180 340" to="360 180 340" dur="1.2s" repeatCount="indefinite"/>'
            '<animateTransform attributeName="transform" type="rotate" from="0 420 340" to="360 420 340" dur="1.2s" repeatCount="indefinite"/>'
            '</svg>'
        )
        smil_meta = server.extract_and_analyze_svg(smil_svg, require_animation=True)
        self.assertTrue(smil_meta["has_animation"], smil_meta)
        self.assertEqual(smil_meta["smil_anims"], 2)
        self.assertFalse(smil_meta["has_script"])
        self.assertGreater(smil_meta["score_breakdown"].get("animation", 0), 0, smil_meta)
        checks = server.evaluate_probe_checks("pelican_svg_anim", smil_svg)
        self.assertEqual(len(checks), 8, checks)
        self.assertTrue(all(c["passed"] for c in checks[:5] + checks[6:]), checks)

        # Static SVG under pelican_svg_anim is capped at 65, flagged as static, and scores below SMIL version
        static_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 450">' + base_svg_inner + '</svg>'
        st_anim_meta = server.extract_and_analyze_svg(static_svg, require_animation=True)
        self.assertFalse(st_anim_meta["has_animation"])
        self.assertLessEqual(st_anim_meta["score"], 55)
        self.assertIn("无动画", st_anim_meta["tier"])
        self.assertGreater(smil_meta["score"], st_anim_meta["score"])
        st_plain_meta = server.extract_and_analyze_svg(static_svg, require_animation=False)
        self.assertGreaterEqual(st_plain_meta["score"], 55)

        # CSS @keyframes bound vs unbound
        css_bound = '<svg viewBox="0 0 600 450"><style>@keyframes spin{to{transform:rotate(360deg)}} .w{animation:spin 1s linear infinite}</style><circle class="w" cx="100" cy="100" r="20"/></svg>'
        self.assertTrue(server.extract_and_analyze_svg(css_bound, require_animation=True)["has_animation"])
        css_unbound = '<svg viewBox="0 0 600 450"><style>@keyframes spin{to{transform:rotate(360deg)}}</style><circle cx="100" cy="100" r="20"/></svg>'
        ub_meta = server.extract_and_analyze_svg(css_unbound, require_animation=True)
        self.assertFalse(ub_meta["has_animation"])
        self.assertEqual(ub_meta["css_keyframes"], 1)
        ub_checks = server.evaluate_probe_checks("pelican_svg_anim", css_unbound)
        self.assertTrue(any("未绑定" in c.get("detail", "") for c in ub_checks), ub_checks)

        # Script detection flags warning
        js_svg = '<svg viewBox="0 0 600 450"><circle cx="100" cy="100" r="20"/><script>console.log(1)</script></svg>'
        js_checks = server.evaluate_probe_checks("pelican_svg_anim", js_svg)
        self.assertTrue(any(c["name"] == "无 <script> 脚本" and not c["passed"] for c in js_checks), js_checks)

        # Unified pelican_svg probe: minimal default prompt, editable override, 16384 max_tokens on messages, no separate anim probe
        self.assertNotIn("pelican_svg_anim", server.PROBES)
        self.assertEqual(server.PROBES["pelican_svg"]["prompt"], 'Generate an animated SVG of a pelican riding a bicycle with explicit viewBox="0 0 600 450". Spin both wheels around their hub centers, rotate the pedals/crankset, add subtle pelican bobbing/wing motion, and scroll clouds or road dashes with repeatCount="indefinite" or CSS infinite @keyframes. Use ONLY declarative SMIL (<animate>, <animateTransform>) or CSS @keyframes inside <style>. Do NOT use <script>, external links, or foreignObject. Output ONLY raw <svg>...</svg> code.')
        provider = dict(id="anim1", name="anim1", default_model="claude-sonnet-4-6", auth_type="api_key",
                        base_url="https://example.invalid", wire_api="messages",
                        has_credential=True, _secrets={"api_key": "dummy"})
        def run_pel(cfg):
            sse = (
                'data: ' + json.dumps({"type": "message_start", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 8}}}) + '\n\n'
                'data: ' + json.dumps({"type": "content_block_delta", "delta": {"text": smil_svg}}) + '\n\n'
                'data: ' + json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 90}}) + '\n\n'
                'data: {"type": "message_stop"}\n\n'
            ).encode()
            chunks = iter([sse, b""])
            resp = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                   read1=lambda _, **kw: next(chunks), release_conn=lambda: None)
            out_l = []
            with patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.return_value = resp
                server.run_provider_benchmark(provider, cfg, out_l.append)
                sent_p = json.loads(pool.request.call_args.kwargs["body"].decode("utf-8"))
            return out_l[-1], sent_p
        d_def, p_def = run_pel({"probe_id": "pelican_svg"})
        self.assertEqual(p_def.get("max_tokens"), 16384)
        self.assertEqual(p_def["messages"][0]["content"], 'Generate an animated SVG of a pelican riding a bicycle with explicit viewBox="0 0 600 450". Spin both wheels around their hub centers, rotate the pedals/crankset, add subtle pelican bobbing/wing motion, and scroll clouds or road dashes with repeatCount="indefinite" or CSS infinite @keyframes. Use ONLY declarative SMIL (<animate>, <animateTransform>) or CSS @keyframes inside <style>. Do NOT use <script>, external links, or foreignObject. Output ONLY raw <svg>...</svg> code.')
        self.assertTrue(d_def["fingerprint"]["svg_meta"]["has_animation"])
        _, p_ovr = run_pel({"probe_id": "pelican_svg", "prompt": "Draw an animated SVG pelican"})
        self.assertEqual(p_ovr["messages"][0]["content"], "Draw an animated SVG pelican")
        self.assertTrue(d_def["fingerprint"]["svg_meta"]["has_loop"])
        self.assertEqual(d_def["fingerprint"]["checks_total"], 8)
        for prompt, expected in [("Generate an SVG of a pelican riding a bicycle", False),
                                 ("No animation, draw an SVG", False), ("不要动画", False),
                                 ("画一张静态 SVG", False), ("画鹈鹕骑车动图", True),
                                 ("Make both wheels spin", True)]:
            with self.subTest(prompt=prompt), patch.object(server, "extract_and_analyze_svg", wraps=server.extract_and_analyze_svg) as analyze:
                done, _ = run_pel({"probe_id": "pelican_svg", "prompt": prompt})
                self.assertEqual(analyze.call_count, 1)
                self.assertEqual(done["used_prompt"], prompt)
                self.assertEqual(done["fingerprint"]["checks_total"], 8 if expected else 6)
                self.assertEqual(done["fingerprint"]["svg_meta"]["require_animation"], expected)

    def test_probe_scoring_requires_complete_answers(self):
        def check(probe, output):
            return {c["name"]: c["passed"] for c in server.evaluate_probe_checks(probe, output)}

        std = check("fingerprint_std", "CALC: -35004\nFIB: 9,0,1,1,2,3,5,8,13,21,34")
        self.assertFalse(std["精确计算 (35004)"])
        self.assertFalse(std["斐波那契前10项"])
        self.assertFalse(check("fingerprint_std", "CALC: 35004 or 123")["精确计算 (35004)"])
        self.assertTrue(check("fingerprint_std", "CALC: 35,004")["精确计算 (35004)"])
        for nums in ("123456", "1234566", "1234567", "213456", "12346", ""):
            speed = check("speed_fast", "\n".join(f"{n}、中文条目" for n in nums))
            self.assertEqual(speed["6条步骤完整度"], nums == "123456")
            self.assertEqual(len(speed), 3)
        for bad in ('{"math":1,"math":3350}', '{"math":3350}', '{"bug_line":"列表"}', '{"bug_line":["可变默认参数"]}'):
            result = check("identity_deep", bad)
            self.assertFalse(result["严格纯 JSON 格式"])
            self.assertFalse(result.get("可变默认参数缺陷识别", False))
        self.assertEqual(server.parse_modeltrace_numbers("9" * 10000 + " 3 4 5"), [3, 4, 5])

    def test_svg_motion_targets_loops_and_breakdown(self):
        def score(content):
            source = '<!-- <svg></svg> --><svg viewBox="0 0 80 60"><svg>' + content + '</svg></svg>'
            meta = server.extract_and_analyze_svg(source, require_animation=True)
            self.assertTrue(meta["valid_xml"], meta)
            self.assertEqual(meta["score"], sum(meta["score_breakdown"].values()))
            return meta

        anim = '<animate attributeName="cx" values="10;40;10" dur="1s" repeatCount="indefinite"/>'
        def circle(tween):
            return '<circle cx="10" cy="30" r="6">' + tween + '</circle>'

        for bad in (anim.replace(' dur="1s"', ''), anim.replace('1s', '0s'), anim.replace('40', '10'),
                    anim.replace('values=', 'begin="indefinite" values='), anim.replace('values=', 'href="#missing" values='),
                    '<animate attributeName="cx" dur="1s"/>', '<animate attributeName="cx" to="10" dur="1s"/>',
                    '<animateMotion dur="1s"/>'):
            with self.subTest(bad=bad):
                self.assertFalse(score(circle(bad))["has_animation"])
        self.assertEqual(score('<defs>' + circle(anim) * 100 + '</defs>')["score"], 0)
        self.assertFalse(score('<g style="display:none">' + circle(anim) + '</g>')["has_animation"])
        self.assertTrue(score('<defs><path id="p" d="M0 0 L1 2"/></defs>' + circle(
            '<animateMotion dur="2s"><mpath href="#p"/></animateMotion>'))["has_animation"])
        once = score(circle(anim.replace('indefinite', '1')))
        loop = score(circle(anim))
        self.assertTrue(once["has_animation"])
        self.assertFalse(once["has_loop"])
        self.assertEqual(once["score_breakdown"]["loop"], 0)
        self.assertGreater(loop["score"], once["score"])
        self.assertEqual(score(circle(anim * 4))["score_breakdown"]["targets"], 0)
        self.assertEqual(score(circle(anim * 40))["score"], loop["score"])
        self.assertEqual(loop["score_breakdown"]["structure"], score(circle(''))["score_breakdown"]["structure"])
        self.assertEqual(score(circle(anim) * 3)["score_breakdown"]["targets"], 4)
        self.assertLessEqual(score(circle(anim) * 100)["score"], 73)
        for src in ('', '<svg>', '<svg><g></svg>', '<svg></svg>', '<svg>' + circle('') * 300 + '</svg>'):
            for animated in (True, False):
                meta = server.extract_and_analyze_svg(src, require_animation=animated)
                self.assertEqual(meta["score"], sum(meta["score_breakdown"].values()), meta)

    def test_svg_css_binding_is_effective(self):
        def css(style, selector='.wheel', frames='from{opacity:0}to{opacity:1}', inline=''):
            src = ('<svg><style>@keyframes k{' + frames + '}' + selector + '{' + style + '}</style>'
                   '<g class="wheel" style="' + inline + '"><circle r="10"/></g></svg>')
            return server.extract_and_analyze_svg(src, require_animation=True)
        run = 'animation:k 1s linear infinite'
        for style in ('animation:k', 'animation:k 0s infinite', run + ' paused', run + ';animation:none',
                      run + ';animation-iteration-count:0', 'animation-name:k'):
            self.assertFalse(css(style)["has_animation"], style)
        self.assertFalse(css(run, selector='.missing')["has_animation"])
        self.assertFalse(css(run, selector='.missing .wheel')["has_animation"])
        self.assertTrue(css(run, selector='svg > g.wheel')["has_animation"])
        self.assertFalse(css(run, frames='from{opacity:1}to{opacity:1}')["has_animation"])
        self.assertFalse(css(run, inline='animation-play-state:paused')["has_animation"])
        self.assertTrue(css(run, selector='g.wheel')["has_loop"])
        self.assertTrue(css('', inline='animation-name:k;animation-duration:500ms')["has_animation"])
        self.assertTrue(css('animation:x 0s, 2s cubic-bezier(0,.2,.8,1) infinite k')["has_loop"])


    def test_accuracy_fixes_usage_probe_checks_and_fingerprint(self):
        # 1. Chat stream_options include_usage + HTTP 400 fallback
        p_chat = dict(id="so1", name="so1", default_model="demo", auth_type="api_key",
                      base_url="https://example.invalid", wire_api="chat",
                      has_credential=True, _secrets={"api_key": "dummy"})
        sse_chat = (
            'data: ' + json.dumps({"id": "chatcmpl_123456", "model": "demo", "choices": [{"delta": {"content": "hello"}}]}) + '\n\n'
            'data: ' + json.dumps({
                "choices": [],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 50,
                    "prompt_tokens_details": {"cached_tokens": 4},
                    "completion_tokens_details": {"reasoning_tokens": 30},
                },
            }) + '\n\n'
        ).encode()
        seen_opts = []
        ch = iter([sse_chat, b""])
        err_400 = SimpleNamespace(
            status=400, headers={},
            read=lambda n=-1: b'{"error":{"message":"Unknown parameter: stream_options"}}',
            close=lambda: None, release_conn=lambda: None,
        )
        ok_200 = SimpleNamespace(
            status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
            read1=lambda _, **kw: next(ch), close=lambda: None, release_conn=lambda: None,
        )

        def fake_req(method, url, body=None, **kw):
            payload = json.loads(body.decode("utf-8"))
            seen_opts.append("stream_options" in payload)
            return err_400 if len(seen_opts) == 1 else ok_200

        out = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.side_effect = fake_req
            server.run_provider_benchmark(p_chat, {"probe_id": "speed_fast", "reasoning_effort": "low"}, out.append)
        self.assertEqual(seen_opts, [True, False])
        done = out[-1]
        self.assertEqual(done["type"], "done", done)
        self.assertTrue(done["metrics"]["hidden_reasoning"])
        self.assertEqual(done["metrics"]["reasoning_tokens"], 30)
        self.assertEqual(done["metrics"]["cached_tokens"], 4)
        self.assertEqual(done["metrics"]["visible_tokens"], 20)
        self.assertTrue(any("stream_options" in n for n in done["fallback_notes"]))
        self.assertTrue(any("reasoning.effort" in n for n in done["fallback_notes"]))

        # 2. estimate_tokens handles numeric sequences much closer to BPE
        self.assertGreaterEqual(server.estimate_tokens("1 2 3 4 5 6 7 8 9 10"), 10)

        # 3. parse_modeltrace_numbers strips sequential list prefixes
        numbered = "\n".join(f"{i}. {200 + i}" for i in range(1, 6))
        self.assertEqual(server.parse_modeltrace_numbers(numbered), [201, 202, 203, 204, 205])

        # 4. model_match vendor_alias + protocol_hash ignores server_family + hash_confidence
        def run_with_server(srv_hdr, req_model, ret_model, rid):
            prov = dict(id="ph", name="ph", default_model=req_model, auth_type="api_key",
                        base_url="https://example.invalid", wire_api="chat",
                        has_credential=True, _secrets={"api_key": "dummy"})
            ev = (
                'data: ' + json.dumps({"id": rid, "model": ret_model, "choices": [{"delta": {"content": "hi"}}]}) + '\n\n'
                'data: ' + json.dumps({"choices": [], "usage": {"completion_tokens": 3}}) + '\n\n'
            ).encode()
            cc = iter([ev, b""])
            rr = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream", "Server": srv_hdr},
                                 chunked=False, read1=lambda _, **kw: next(cc), release_conn=lambda: None)
            res_l = []
            with patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.return_value = rr
                server.run_provider_benchmark(prov, {"probe_id": "speed_fast"}, res_l.append)
            return res_l[-1]

        r_cf = run_with_server("cloudflare", "openai/gpt-5.4", "gpt-5.4", "chatcmpl_abc123")
        r_ng = run_with_server("nginx/1.24", "gpt-5.4", "gpt-5.4", "chatcmpl_abc123")
        self.assertEqual(r_cf["model_match"], "vendor_alias")
        self.assertEqual(r_cf["fingerprint"]["protocol_hash"], r_ng["fingerprint"]["protocol_hash"])
        self.assertEqual(r_cf["fingerprint"]["hash_confidence"], "high")
        r_low = run_with_server("nginx", "gpt-5.4", "", "")
        self.assertEqual(r_low["fingerprint"]["hash_confidence"], "low")

        # 5. modeltrace_v6 attaches expected_count
        p_mt = dict(id="mt1", name="mt1", default_model="gpt-5.4", auth_type="api_key",
                    base_url="https://example.invalid", wire_api="responses",
                    has_credential=True, _secrets={"api_key": "dummy"})
        mt_ev = (
            'data: ' + json.dumps({"type": "response.output_text.delta", "delta": "12 34 56"}) + '\n\n'
            'data: ' + json.dumps({"type": "response.completed", "response": {"model": "gpt-5.4", "usage": {"output_tokens": 6}}}) + '\n\n'
        ).encode()
        ch_mt = iter([mt_ev, b""])
        rr_mt = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                read1=lambda _, **kw: next(ch_mt), release_conn=lambda: None)
        out_mt = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = rr_mt
            server.run_provider_benchmark(p_mt, {"probe_id": "modeltrace_v6"}, out_mt.append)
        self.assertTrue(308 <= out_mt[-1]["expected_count"] <= 342, out_mt[-1]["expected_count"])

        # 6. Tightened checks: fingerprint_std, speed_fast, identity_deep
        fp_bad = "CALC: 135004\nREV: 6202-HCNEB-XEDOC\nFIB: 0,1,1,2,3,5,8,13,21,34,55\nSUMMARY: 只有一句\n多余说明"
        fp_bad_map = {c["name"]: c["passed"] for c in server.evaluate_probe_checks("fingerprint_std", fp_bad)}
        self.assertFalse(fp_bad_map["精确计算 (35004)"])
        self.assertFalse(fp_bad_map["斐波那契前10项"])
        self.assertFalse(fp_bad_map["4行格式遵循"])
        self.assertFalse(fp_bad_map["SUMMARY 3句结构"])

        fp_good = "CALC: 35004\nREV: 6202-HCNEB-XEDOC\nFIB: 0,1,1,2,3,5,8,13,21,34\nSUMMARY: 流式传输能够在模型生成初期立刻推送首个数据块以显著缩短等待体感;客户端在首包到达后即可开始逐字渐进渲染内容并稳定改善整体交互响应;相较于整包阻塞返回该方式可有效降低长回复场景下用户的中途中断概率。"
        fp_good_checks = server.evaluate_probe_checks("fingerprint_std", fp_good)
        self.assertTrue(all(c["passed"] for c in fp_good_checks), fp_good_checks)

        sf_false = "使用 HTTP/1.1. 和 2.0，以及 12. 3. 4. 5. 6. 说明 dns tcp tls sse"
        sf_map = {c["name"]: c["passed"] for c in server.evaluate_probe_checks("speed_fast", sf_false)}
        self.assertFalse(sf_map["6条步骤完整度"])

        id_bad = json.dumps({
            "math": "3350",
            "r_count": 6,
            "sorted_versions": ["v0.9.9", "v1.2.9", "v1.2.10", "v1.10.2"],
            "bug_line": "没有可变默认参数问题",
            "style_sig": "太短",
        }, ensure_ascii=False)
        id_bad_map = {c["name"]: c["passed"] for c in server.evaluate_probe_checks("identity_deep", id_bad)}
        self.assertFalse(id_bad_map["算术 (47*83-19*29=3350)"])
        self.assertFalse(id_bad_map["可变默认参数缺陷识别"])
        self.assertFalse(id_bad_map["style_sig 字数 (20-30字)"])

        id_good = json.dumps({
            "math": 3350,
            "r_count": 6,
            "sorted_versions": ["v0.9.9", "v1.2.9", "v1.2.10", "v1.10.2"],
            "bug_line": "可变默认参数共享",
            "style_sig": "以可控的低延迟换取敏锐交互体验，用高稳定性守住工程系统底线。",
        }, ensure_ascii=False)
        id_good_checks = server.evaluate_probe_checks("identity_deep", id_good)
        self.assertTrue(all(c["passed"] for c in id_good_checks), id_good_checks)

        # 7. Anthropic streamed reasoning splits visible_tokens & excludes thinking span
        p_msg = dict(id="m-vis", name="m-vis", default_model="claude-sonnet-4-6", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="messages",
                     has_credential=True, _secrets={"api_key": "dummy"})
        m_chunks = [
            ('data: ' + json.dumps({"type": "message_start", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 5}}}) + '\n\n').encode(),
            ('data: ' + json.dumps({"type": "content_block_delta", "delta": {"thinking": "x" * 120}}) + '\n\n').encode(),
            ('data: ' + json.dumps({"type": "content_block_delta", "delta": {"text": "hello "}}) + '\n\n').encode(),
            ('data: ' + json.dumps({"type": "content_block_delta", "delta": {"text": "world!"}}) + '\n\n').encode(),
            ('data: ' + json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}}) + '\n\n').encode(),
            b'data: {"type": "message_stop"}\n\n',
            b'',
        ]
        idx_c = {"i": 0}
        def slow_read1(_, **kw):
            v = m_chunks[idx_c["i"]]
            idx_c["i"] += 1
            if idx_c["i"] == 3:
                time.sleep(0.08)
            elif idx_c["i"] == 4:
                time.sleep(0.08)
            return v
        rr_m = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                               read1=slow_read1, release_conn=lambda: None)
        out_m = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = rr_m
            server.run_provider_benchmark(p_msg, {"probe_id": "speed_fast"}, out_m.append)
        dm = out_m[-1]
        self.assertEqual(dm["type"], "done", dm)
        self.assertTrue(dm["metrics"]["streamed_reasoning"])
        self.assertEqual(dm["metrics"]["tps_method"], "visible_decode_streamed")
        self.assertLess(dm["metrics"]["visible_tokens"], dm["metrics"]["output_tokens"])


    def test_statistics_audit_regressions(self):
        # 1. classify_error: HTTP status >= 400 takes precedence over body keywords
        self.assertEqual(server.classify_error(400, "reasoning parameter is not supported"), "参数/请求无效 (400)")
        self.assertEqual(server.classify_error(400, "unknown field: timeout"), "参数/请求无效 (400)")
        self.assertEqual(server.classify_error(400, "quota_id field invalid"), "参数/请求无效 (400)")
        self.assertEqual(server.classify_error(504, "Gateway Timeout"), "请求超时 (504)")
        self.assertEqual(server.classify_error(408, "Request Timeout"), "请求超时 (408)")
        self.assertEqual(server.classify_error(400, "insufficient_quota: exceeded"), "余额/额度不足 (400)")

        # 2. _is_dated_model_alias rejects distinct sibling/minor model versions
        self.assertTrue(server._is_dated_model_alias("gpt-5.4", "gpt-5.4-2026-03-05"))
        self.assertTrue(server._is_dated_model_alias("claude-haiku-4-5-20251001", "claude-haiku-4-5"))
        self.assertTrue(server._is_dated_model_alias("gpt-5.4", "gpt-5.4-latest"))
        self.assertFalse(server._is_dated_model_alias("claude-opus-5", "claude-opus-5-5"))
        self.assertFalse(server._is_dated_model_alias("claude-sonnet-5", "claude-sonnet-5-5"))
        self.assertFalse(server._is_dated_model_alias("gpt-6", "gpt-6-luna"))

        # 3. _percentile_linear never swallows a 5% tail spike
        self.assertAlmostEqual(server._percentile_linear([10.0] * 19 + [1000.0], 0.95), 59.5, places=1)
        self.assertAlmostEqual(server._percentile_linear([10.0] * 38 + [1000.0, 1000.0], 0.95), 59.5, places=1)
        self.assertAlmostEqual(server._percentile_linear([10.0] * 18 + [1000.0, 1000.0], 0.95), 1000.0, places=1)
        self.assertAlmostEqual(server._percentile_linear([10.0] * 10 + [1000.0], 0.95), 505.0, places=1)

        # 4. parse_modeltrace_numbers skips out-of-range integers without splitting (upstream ModelTrace parity)
        self.assertEqual(server.parse_modeltrace_numbers("12, 400, 34, 56, 78"), [12, 34, 56, 78])
        self.assertEqual(server.parse_modeltrace_numbers("10, 0, 20, 30"), [10, 20, 30])

        # 5. Gemini thoughtsTokenCount is not double-counted when already inside candidatesTokenCount
        _, _, u_std = server.adapters.gemini_chunk({
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 20, "thoughtsTokenCount": 30, "totalTokenCount": 60}
        })
        self.assertEqual(u_std["output_tokens"], 50)
        _, _, u_dup = server.adapters.gemini_chunk({
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 50, "thoughtsTokenCount": 30, "totalTokenCount": 60}
        })
        self.assertEqual(u_dup["output_tokens"], 50)
        gem_payload = server.adapters.payload_for("gemini", "gemini-2.5-pro", "sys", "hi", max_tokens=16384)
        self.assertEqual(gem_payload["generationConfig"]["maxOutputTokens"], 16384)

        # 6. Probe checks: Chinese inline ASCII terms, strict labels, SUMMARY length, punctuation-free style_sig
        sf_cjk = server.evaluate_probe_checks(
            "speed_fast",
            "1. 客户端发起域名DNS解析获取目标服务器地址\n"
            "2. 与目标主机完成三次TCP握手建立可靠字节通道\n"
            "3. 执行TLS协商校验证书并完成加密会话密钥交换\n"
            "4. 发送流式请求头并等待上游返回首个响应数据包\n"
            "5. 解析SSE事件流并将到达的正文分块实时渐进渲染\n"
            "6. 接收结束标记并关闭响应流同时汇总测速统计信息"
        )
        self.assertTrue(all(c["passed"] for c in sf_cjk), sf_cjk)
        sf_five = {c["name"]: c["passed"] for c in server.evaluate_probe_checks("speed_fast", "1. DNS\n2. TCP\n3. TLS\n4. 首包\n5. SSE")}
        self.assertFalse(sf_five["6条步骤完整度"])
        fp_short_sum = {c["name"]: c["passed"] for c in server.evaluate_probe_checks(
            "fingerprint_std",
            "CALC: 35004\nREV: 6202-HCNEB-XEDOC\nFIB: 0,1,1,2,3,5,8,13,21,34\nSUMMARY: 短;短;短"
        )}
        self.assertFalse(fp_short_sum["SUMMARY 3句结构"])
        fp_nolabel = {c["name"]: c["passed"] for c in server.evaluate_probe_checks("fingerprint_std", "答案是 35004")}
        self.assertFalse(fp_nolabel["精确计算 (35004)"])
        id_punct = {c["name"]: c["passed"] for c in server.evaluate_probe_checks(
            "identity_deep",
            json.dumps({
                "math": 3350, "r_count": 6,
                "sorted_versions": ["v0.9.9", "v1.2.9", "v1.2.10", "v1.10.2"],
                "bug_line": "可变默认参数",
                "style_sig": "一二三四五六七八九十一二三四五六七八九十一二三四五，。？！；：",
            }, ensure_ascii=False)
        )}
        self.assertTrue(id_punct["style_sig 字数 (20-30字)"])

        # 7. SVG scoring: anti-spam lines, animation:none, CSS comments, color norm, has_script scope, fallback curves/colors
        spam_lines = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">' + "".join(
            f'<line x1="{i}" y1="0" x2="{i}" y2="100" stroke="#{i:02x}0000"/>' for i in range(50)
        ) + "</svg>"
        spam_meta = server.extract_and_analyze_svg(spam_lines)
        self.assertLess(spam_meta["score"], 50, spam_meta)
        spam_checks = {c["name"]: c["passed"] for c in server.evaluate_probe_checks("pelican_svg", spam_lines)}
        self.assertFalse(spam_checks["图形元素丰富度"])

        anim_none = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><style>@keyframes k1{} .a{animation:none;}</style><circle cx="5" cy="5" r="5"/></svg>'
        an_meta = server.extract_and_analyze_svg(anim_none, require_animation=True)
        self.assertFalse(an_meta["has_animation"])
        self.assertEqual(an_meta["bound_css_anims"], 0)
        self.assertTrue(an_meta["animation_none_only"])
        self.assertTrue(any("animation: none" in c.get("detail", "") for c in server.evaluate_probe_checks("pelican_svg_anim", anim_none)))

        css_cmt = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><style>/* @keyframes z{} .x{animation:z 1s;} */</style><circle cx="5" cy="5" r="5"/></svg>'
        cmt_meta = server.extract_and_analyze_svg(css_cmt, require_animation=True)
        self.assertFalse(cmt_meta["has_animation"])
        self.assertEqual(cmt_meta["css_keyframes"], 0)

        col_norm = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect fill="#fff"/><rect fill="#FFFFFF"/><rect fill="white"/><rect fill="rgb(255, 255, 255)"/></svg>'
        self.assertEqual(server.extract_and_analyze_svg(col_norm)["colors"], 1)

        prose_script = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="5" cy="5" r="5"/></svg>\nNo <script> used.'
        self.assertFalse(server.extract_and_analyze_svg(prose_script)["has_script"])

        bad_xml = '<svg viewBox="0 0 100 100"><path d="M0 0 C1 1 2 2 3 3" fill="#f00"><unclosed></svg>'
        bad_meta = server.extract_and_analyze_svg(bad_xml)
        self.assertFalse(bad_meta["valid_xml"])
        self.assertEqual(bad_meta["curves"], 1)
        self.assertEqual(bad_meta["colors"], 1)

        # 8. Streamed reasoning followed by 1 buffered visible text chunk triggers fake_stream (no 1ms TPS blow-up!)
        p_burst = dict(id="b1", name="b1", default_model="claude-sonnet-4-6", auth_type="api_key",
                       base_url="https://example.invalid", wire_api="messages",
                       has_credential=True, _secrets={"api_key": "dummy"})
        burst_chunks = [
            ("data: " + json.dumps({"type": "message_start", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 5}}}) + "\n\n").encode(),
            ("data: " + json.dumps({"type": "content_block_delta", "delta": {"thinking": "a" * 30}}) + "\n\n").encode(),
            ("data: " + json.dumps({"type": "content_block_delta", "delta": {"thinking": "b" * 30}}) + "\n\n").encode(),
            ("data: " + json.dumps({"type": "content_block_delta", "delta": {"thinking": "c" * 30}}) + "\n\n").encode(),
            ("data: " + json.dumps({"type": "content_block_delta", "delta": {"text": "final answer " * 20}}) + "\n\n").encode(),
            ("data: " + json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 120}}) + "\n\n").encode(),
            b'data: {"type": "message_stop"}\n\n',
            b"",
        ]
        bi = {"i": 0}
        def burst_read1(_, **kw):
            v = burst_chunks[bi["i"]]
            bi["i"] += 1
            if bi["i"] in (2, 3, 4):
                time.sleep(0.05)
            return v
        resp_b = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                 read1=burst_read1, release_conn=lambda: None)
        out_b = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp_b
            server.run_provider_benchmark(p_burst, {"probe_id": "speed_fast"}, out_b.append)
        db = out_b[-1]
        self.assertEqual(db["type"], "done", db)
        self.assertTrue(db["metrics"]["fake_stream"], db["metrics"])
        self.assertEqual(db["metrics"]["tps_method"], "e2e_fake_stream")
        self.assertLess(db["metrics"]["output_tps"], 2000)

        # 9. Single SSE event carrying both reasoning and content appends chunk_times only once & model_match rejects sibling versions
        p_dual = dict(id="d1", name="d1", default_model="claude-opus-5", auth_type="api_key",
                      base_url="https://example.invalid", wire_api="chat",
                      has_credential=True, _secrets={"api_key": "dummy"})
        dual_ev = (
            "data: " + json.dumps({"id": "chatcmpl_x1", "model": "claude-opus-5-5",
                                   "choices": [{"delta": {"reasoning_content": "think", "content": "answer"}}]}) + "\n\n"
            "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 0, "completion_tokens": 10}}) + "\n\n"
            "data: [DONE]\n\n"
        ).encode()
        dch = iter([dual_ev, b""])
        resp_d = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                 read1=lambda _, **kw: next(dch), release_conn=lambda: None)
        out_d = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp_d
            server.run_provider_benchmark(p_dual, {"probe_id": "speed_fast"}, out_d.append)
        dd = out_d[-1]
        self.assertEqual(dd["metrics"]["chunk_count"], 1)
        self.assertEqual(dd["metrics"]["input_tokens"], 0)
        self.assertEqual(dd["model_match"], "mismatch")

        # 10. Responses reasoning_summary_text.delta without reasoning_tokens flags summary-only anomaly
        p_sum = dict(id="s1", name="s1", default_model="gpt-5.4", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="responses",
                     has_credential=True, _secrets={"api_key": "dummy"})
        sum_ev = (
            "data: " + json.dumps({"type": "response.reasoning_summary_text.delta", "delta": "brief summary"}) + "\n\n"
            "data: " + json.dumps({"type": "response.output_text.delta", "delta": "hello world " * 5}) + "\n\n"
            "data: " + json.dumps({"type": "response.completed", "response": {"model": "gpt-5.4", "usage": {"output_tokens": 200}}}) + "\n\n"
        ).encode()
        sch = iter([sum_ev, b""])
        resp_s = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                 read1=lambda _, **kw: next(sch), release_conn=lambda: None)
        out_s = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp_s
            server.run_provider_benchmark(p_sum, {"probe_id": "speed_fast"}, out_s.append)
        ds = out_s[-1]
        self.assertTrue(ds["metrics"]["reasoning_summary_only"])
        self.assertEqual(ds["metrics"]["usage_anomaly"], "reasoning_summary_only")

        # 11. Custom bank deduplicates repeated rounds and rejects mismatched protocol_hash
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tmp_bank = Path(td) / "custom_bank.json"
            seq_txt = " ".join(str((i * 7) % 300 + 1) for i in range(100))
            with patch.object(server, "CUSTOM_BANK_PATH", tmp_bank):
                _, st1 = server.enroll_custom_bank_entry({
                    "model_id": "gpt-test", "provider_name": "Official", "returned_model": "gpt-test",
                    "protocol_hash": "AAAA1111", "outputs": [seq_txt], "merge": True,
                }, return_stats=True)
                self.assertEqual(st1["added_rounds"], 1)
                self.assertEqual(st1["skipped_duplicates"], 0)
                bank2, st2 = server.enroll_custom_bank_entry({
                    "model_id": "gpt-test", "provider_name": "Official", "returned_model": "gpt-test",
                    "protocol_hash": "AAAA1111", "outputs": [seq_txt], "merge": True,
                }, return_stats=True)
                self.assertEqual(st2["added_rounds"], 0)
                self.assertEqual(st2["skipped_duplicates"], 1)
                self.assertEqual(bank2["models"]["gpt-test"]["sample_rounds"], 1)
                with self.assertRaises(ValueError):
                    server.enroll_custom_bank_entry({
                        "model_id": "gpt-test", "provider_name": "Relay", "returned_model": "gpt-test",
                        "protocol_hash": "BBBB2222", "outputs": [" ".join(str((i * 11) % 300 + 1) for i in range(100))],
                        "merge": True,
                    })

        # 12. protocol_hash ignores volatile usage keys (e.g. cache-hit details) and keeps all core events
        def run_usage(usage_dict):
            prov = dict(id="pu", name="pu", default_model="demo", auth_type="api_key",
                        base_url="https://example.invalid", wire_api="chat",
                        has_credential=True, _secrets={"api_key": "dummy"})
            ev = (
                "data: " + json.dumps({"id": "chatcmpl_same", "model": "demo", "choices": [{"delta": {"content": "hi"}}]}) + "\n\n"
                "data: " + json.dumps({"choices": [], "usage": usage_dict}) + "\n\n"
            ).encode()
            cc = iter([ev, b""])
            rr = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                 read1=lambda _, **kw: next(cc), release_conn=lambda: None)
            out_l = []
            with patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.return_value = rr
                server.run_provider_benchmark(prov, {"probe_id": "speed_fast"}, out_l.append)
            return out_l[-1]
        u1 = run_usage({"prompt_tokens": 5, "completion_tokens": 3})
        u2 = run_usage({"prompt_tokens": 5, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 4}})
        self.assertEqual(u1["fingerprint"]["protocol_hash"], u2["fingerprint"]["protocol_hash"])


    def test_pass2_stream_error_truncation_svg_and_cache_fixes(self):
        # 1. Mid-stream SSE error AFTER partial text MUST fail (never fake ok: True)
        p_err = dict(id="pe", name="pe", default_model="demo", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="responses",
                     has_credential=True, _secrets={"api_key": "dummy"})
        ev_err = (
            "data: " + json.dumps({"type": "response.output_text.delta", "delta": "partial"}) + "\n\n"
            "data: " + json.dumps({"type": "error", "error": {"message": "rate_limit exceeded"}}) + "\n\n"
        ).encode()
        ech = iter([ev_err, b""])
        rr_err = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                 read1=lambda _, **kw: next(ech), release_conn=lambda: None)
        out_err = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = rr_err
            server.run_provider_benchmark(p_err, {"probe_id": "speed_fast"}, out_err.append)
        de = out_err[-1]
        self.assertEqual(de["type"], "error")
        self.assertEqual(de["received_chars"], 7)
        self.assertIn("已接收 7 字符", de["error"])

        # 2. SSE requests send Accept-Encoding: identity + Anthropic cache_read_input_tokens + truncated flag
        p_anth = dict(id="pa", name="pa", default_model="claude-sonnet-4-6", auth_type="api_key",
                      base_url="https://example.invalid", wire_api="messages",
                      has_credential=True, _secrets={"api_key": "dummy"})
        a_ev = (
            "data: " + json.dumps({"type": "message_start", "message": {
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 128, "cache_creation_input_tokens": 32},
            }}) + "\n\n"
            "data: " + json.dumps({"type": "content_block_delta", "delta": {"text": "cut off"}}) + "\n\n"
            "data: " + json.dumps({"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 50}}) + "\n\n"
            "data: {\"type\": \"message_stop\"}\n\n"
        ).encode()
        ach = iter([a_ev, b""])
        rr_a = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                               read1=lambda _, **kw: next(ach), release_conn=lambda: None)
        out_a = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = rr_a
            server.run_provider_benchmark(p_anth, {"probe_id": "speed_fast"}, out_a.append)
            sent_hdrs = pool.request.call_args.kwargs["headers"]
        self.assertEqual(sent_hdrs.get("Accept-Encoding"), "identity")
        da = out_a[-1]
        self.assertEqual(da["type"], "done", da)
        self.assertEqual(da["metrics"]["cached_tokens"], 128)
        self.assertEqual(da["metrics"]["cache_creation_tokens"], 32)
        self.assertTrue(da["fingerprint"]["truncated"])

        # 3. Gemini cachedContentTokenCount & maxOutputTokens HTTP 400 downgrade
        _, _, u_gem = server.adapters.gemini_chunk({
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 20, "cachedContentTokenCount": 7}
        })
        self.assertEqual(u_gem["input_tokens_details"]["cached_tokens"], 7)

        p_gem = dict(id="pg", name="pg", default_model="gemini-2.5-pro", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="gemini",
                     has_credential=True, _secrets={"api_key": "dummy"})
        seen_caps = []
        g_400 = SimpleNamespace(
            status=400, headers={},
            read=lambda n=-1: b'{"error":{"message":"maxOutputTokens exceeds maximum allowed 8192"}}',
            close=lambda: None, release_conn=lambda: None,
        )
        g_sse = (
            "data: " + json.dumps({"modelVersion": "gemini-2.5-pro",
                                   "candidates": [{"content": {"parts": [{"text": "<svg viewBox=\"0 0 10 10\"></svg>"}]}}],
                                   "usageMetadata": {"candidatesTokenCount": 10}}) + "\n\n"
        ).encode()
        gch = iter([g_sse, b""])
        g_200 = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"}, chunked=False,
                                read1=lambda _, **kw: next(gch), close=lambda: None, release_conn=lambda: None)
        def fake_gem(method, url, body=None, **kw):
            seen_caps.append(json.loads(body.decode("utf-8"))["generationConfig"]["maxOutputTokens"])
            return g_400 if len(seen_caps) == 1 else g_200
        out_g = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.side_effect = fake_gem
            server.run_provider_benchmark(p_gem, {"probe_id": "pelican_svg"}, out_g.append)
        self.assertEqual(seen_caps, [16384, 8192])
        self.assertEqual(out_g[-1]["type"], "done")

        # 4. SVG: skip commented <svg>, validate numeric viewBox, count <style> colors, ignore dur=0s & <set>
        cmt_first = '<!-- <svg viewBox="0 0 10 10"></svg> --><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 0 0"><style>.p{fill:#ff0000;stroke:blue;}</style><circle class="p" cx="5" cy="5" r="3"/><animate attributeName="r" dur="0s" repeatCount="indefinite"/><set attributeName="opacity" to="1"/></svg>'
        cm = server.extract_and_analyze_svg(cmt_first, require_animation=True)
        self.assertTrue(cm["has_svg"])
        self.assertFalse(cm["has_viewbox"])
        self.assertEqual(cm["colors"], 2)
        self.assertFalse(cm["has_animation"])
        self.assertEqual(cm["smil_anims"], 0)

        # 5. Custom bank canonicalizes vendor-prefixed model_id keys
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tmp_bank = Path(td) / "custom_bank.json"
            seq1 = " ".join(str((i * 7) % 300 + 1) for i in range(100))
            seq2 = " ".join(str((i * 13) % 300 + 1) for i in range(100))
            with patch.object(server, "CUSTOM_BANK_PATH", tmp_bank):
                server.enroll_custom_bank_entry({
                    "model_id": "openai/gpt-6.3-test", "provider_name": "Official",
                    "returned_model": "openai/gpt-6.3-test", "protocol_hash": "CCCC3333",
                    "outputs": [seq1], "merge": True,
                })
                bank_m, st_m = server.enroll_custom_bank_entry({
                    "model_id": "gpt-6.3-test", "provider_name": "Official",
                    "returned_model": "gpt-6.3-test", "protocol_hash": "CCCC3333",
                    "outputs": [seq2], "merge": True,
                }, return_stats=True)
                self.assertEqual(list(bank_m["models"].keys()), ["gpt-6.3-test"])
                self.assertEqual(bank_m["models"]["gpt-6.3-test"]["sample_rounds"], 2)
                self.assertEqual(st_m["added_rounds"], 1)



class BackendAuditRegressionTests(unittest.TestCase):
    def test_adapters_defensive_parsing_and_gemini_thoughts_only(self):
        # Malformed meta, non-dict config, bad URL port, whitespace auth token, case-variant format
        row = dict(id="a1", name="BadMeta", is_current=0, category="", meta="{not-json")
        self.assertEqual(server.adapters.read_provider("claude", row, "not-a-dict", False)["has_credential"], False)

        row_ws = dict(id="a2", name="WSAuth", is_current=1, category="custom", meta=json.dumps({"apiFormat": "Anthropic"}))
        cfg_ws = {"env": {"ANTHROPIC_BASE_URL": " https://relay.invalid ", "ANTHROPIC_AUTH_TOKEN": "   ", "ANTHROPIC_API_KEY": " sk-valid "}}
        p_ws = server.adapters.read_provider("claude", row_ws, cfg_ws, private=True)
        self.assertTrue(p_ws["has_credential"], p_ws)
        self.assertEqual(p_ws["auth_type"], "api_key")
        self.assertEqual(p_ws["_secrets"]["api_key"], "sk-valid")
        self.assertEqual(p_ws["base_url"], "https://relay.invalid")

        row_bad_port = dict(id="a3", name="BadPort", is_current=0, category="custom", meta="{}")
        cfg_bad_port = {"api": "openai_chat", "npm": None, "options": {"baseURL": "http://example.com:abc/v1", "apiKey": "sk-x"}, "models": ["m1"]}
        p_bp = server.adapters.read_provider("opencode", row_bad_port, cfg_bad_port, private=False)
        self.assertFalse(p_bp["has_credential"])
        self.assertEqual(p_bp["unavailable"], "请检查接口地址")

        # parse_models_response skips non-string ids
        parsed_models = server.adapters.parse_models_response([{"id": 123}, {"id": {"nested": True}}, {"id": "real-model"}, "str-model"], "chat")
        self.assertEqual(parsed_models, ["real-model", "str-model"])

        # gemini_chunk handles thoughts-only (candidatesTokenCount omitted), None content/parts, and bool tokens
        txt, th, usage = server.adapters.gemini_chunk({
            "candidates": [{"content": None}],
            "usageMetadata": {"promptTokenCount": 10, "thoughtsTokenCount": 42, "totalTokenCount": 52},
        })
        self.assertEqual((txt, th), ("", ""))
        self.assertEqual(usage["output_tokens"], 42)
        self.assertEqual(usage["output_tokens_details"]["reasoning_tokens"], 42)

        txt2, th2, usage2 = server.adapters.gemini_chunk({
            "candidates": [None, {"content": {"parts": [{"text": None}, "bad", {"text": "ok"}]}}],
            "usageMetadata": {"promptTokenCount": True, "candidatesTokenCount": False, "thoughtsTokenCount": True},
        })
        self.assertEqual((txt2, th2), ("", ""))
        self.assertIsNone(usage2["input_tokens"])
        self.assertIsNone(usage2["output_tokens"])

    def test_messages_untyped_error_uppercase_ct_null_error_and_headers(self):
        # 1. Messages SSE error object WITHOUT "type":"error" must NOT be swallowed
        p_msg = dict(id="me", name="me", default_model="claude-sonnet-4-6", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="messages",
                     has_credential=True, _secrets={"api_key": "sk-real", "http_headers": {"accept-encoding": "gzip", "authorization": "Bearer stale"}})
        sse_err = ('data: ' + json.dumps({"error": {"type": "overloaded_error", "message": "server overloaded"}}) + '\n\n').encode()
        ch = iter([sse_err, b""])
        resp = SimpleNamespace(status=200, headers={"Content-Type": "TEXT/EVENT-STREAM; charset=utf-8"},
                               chunked=False, read1=lambda _, **kw: next(ch), close=lambda: None, release_conn=lambda: None)
        out = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp
            server.run_provider_benchmark(p_msg, {"probe_id": "speed_fast"}, out.append)
            sent_hdrs = pool.request.call_args.kwargs["headers"]
        self.assertEqual(out[-1]["type"], "error", out[-1])
        self.assertIn("overloaded", out[-1]["error"])
        self.assertIn("fallback_notes", out[-1])
        self.assertIn("attempt_count", out[-1])
        self.assertIn("retry_overhead_ms", out[-1])
        # Case-insensitive custom header dedup check
        self.assertEqual([k for k in sent_hdrs if k.lower() == "accept-encoding"], ["accept-encoding"])

        # 2. Messages message_delta with input_tokens: null preserves message_start input_tokens
        sse_ok = (
            'data: ' + json.dumps({"type": "message_start", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 17}}}) + '\n\n'
            'data: ' + json.dumps({"type": "content_block_delta", "delta": {"text": "hello"}}) + '\n\n'
            'data: ' + json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"input_tokens": None, "output_tokens": 9}}) + '\n\n'
            'data: {"type": "message_stop"}\n\n'
        ).encode()
        ch2 = iter([sse_ok, b""])
        resp2 = SimpleNamespace(status=200, headers={"Content-Type": "TEXT/EVENT-STREAM"},
                                chunked=False, read1=lambda _, **kw: next(ch2), close=lambda: None, release_conn=lambda: None)
        out2 = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp2
            server.run_provider_benchmark(p_msg, {"probe_id": "speed_fast"}, out2.append)
        self.assertEqual(out2[-1]["type"], "done", out2[-1])
        self.assertEqual(out2[-1]["metrics"]["input_tokens"], 17)
        self.assertEqual(out2[-1]["metrics"]["output_tokens"], 9)

        # 3. Gemini chunk with "error": null is still parsed normally
        p_gem = dict(id="gn", name="gn", default_model="gemini-2.5-pro", auth_type="api_key",
                     base_url="https://example.invalid", wire_api="gemini",
                     has_credential=True, _secrets={"api_key": "sk-g"})
        g_sse = ('data: ' + json.dumps({
            "error": None, "modelVersion": "gemini-2.5-pro",
            "candidates": [{"content": {"parts": [{"text": "gem-ok"}]}}],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4},
        }) + '\n\n').encode()
        gch = iter([g_sse, b""])
        resp_g = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                 chunked=False, read1=lambda _, **kw: next(gch), close=lambda: None, release_conn=lambda: None)
        out_g = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp_g
            server.run_provider_benchmark(p_gem, {"probe_id": "speed_fast"}, out_g.append)
        self.assertEqual(out_g[-1]["type"], "done", out_g[-1])
        self.assertEqual(out_g[-1]["output_text"], "gem-ok")

        # 4. cancel_event aborts streaming read cleanly without emitting done
        cancel = threading.Event()
        calls = {"n": 0}
        def cancellable_read1(_, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                cancel.set()
                return b'data: {"type":"response.output_text.delta","delta":"part"}\n\n'
            raise AssertionError("should have stopped reading after cancel_event")
        p_resp = dict(id="cx", name="cx", default_model="demo", auth_type="api_key",
                      base_url="https://example.invalid", wire_api="responses",
                      has_credential=True, _secrets={"api_key": "dummy"})
        resp_c = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                 chunked=False, read1=cancellable_read1, close=lambda: None, release_conn=lambda: None)
        out_c = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = resp_c
            server.run_provider_benchmark(p_resp, {"probe_id": "speed_fast"}, out_c.append, cancel_event=cancel)
        self.assertFalse(any(e.get("type") == "done" for e in out_c))
        self.assertEqual(calls["n"], 1)

        # 5. Connection error and HTTP 500 include consistent diagnostic fields
        out_ce = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.side_effect = OSError("boom")
            server.run_provider_benchmark(p_resp, {"probe_id": "speed_fast"}, out_ce.append)
        self.assertEqual(out_ce[-1]["attempt_count"], 1)
        self.assertEqual(out_ce[-1]["fallback_notes"], [])
        self.assertEqual(out_ce[-1]["retry_overhead_ms"], 0.0)

        err_500 = SimpleNamespace(status=500, headers={}, read=lambda n=-1: b'{"error":{"message":"boom500"}}', close=lambda: None, release_conn=lambda: None)
        out_500 = []
        with patch.object(server, "make_http_pool") as pool:
            pool.return_value = (pool, "direct")
            pool.request.return_value = err_500
            server.run_provider_benchmark(p_resp, {"probe_id": "speed_fast"}, out_500.append)
        self.assertEqual(out_500[-1]["attempt_count"], 1)
        self.assertEqual(out_500[-1]["fallback_notes"], [])
        self.assertIn("boom500", out_500[-1]["error"])

    def test_svg_security_colors_and_smil_edge_cases(self):
        # DTD ENTITY rejected cleanly
        bomb = '<!DOCTYPE svg [<!ENTITY x "a">]><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="50" cy="50" r="10"/></svg>'
        bm = server.extract_and_analyze_svg(bomb)
        self.assertFalse(bm["valid_xml"])
        self.assertIn("ENTITY", bm["parse_error"])

        # Transparent hex8/hex4 ignored; malformed rgba does not crash; repeatCount="0.0" ignored
        edge = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
            '<rect fill="#ff000000"/><rect fill="#0f00"/><rect fill="rgba(10,20,30,1.2.3)"/>'
            '<rect fill="#00ff00ff"/><circle cx="10" cy="10" r="5"/>'
            '<animate attributeName="r" dur="1s" repeatCount="0.0"/></svg>'
        )
        em = server.extract_and_analyze_svg(edge, require_animation=True)
        self.assertTrue(em["valid_xml"])
        self.assertEqual(em["colors"], 1)
        self.assertFalse(em["has_animation"])
        self.assertEqual(em["smil_anims"], 0)

    def test_custom_bank_storage_key_validation_and_safe_sync(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tmp_bank = root / "custom_bank.json"
            seq = " ".join(str((i * 7) % 300 + 1) for i in range(100))
            with patch.object(server, "CUSTOM_BANK_PATH", tmp_bank):
                with self.assertRaises(ValueError):
                    server.enroll_custom_bank_entry({"model_id": "m", "outputs": {"bad": 1}})
                _, st1 = server.enroll_custom_bank_entry({
                    "model_id": "openai/gpt-z", "outputs": [seq], "protocol_hash": "AAAA1111",
                }, return_stats=True)
                self.assertEqual(st1["storage_key"], "gpt-z")
                _, st2 = server.enroll_custom_bank_entry({
                    "model_id": "gpt-z", "outputs": [seq], "protocol_hash": "AAAA1111",
                }, return_stats=True)
                self.assertEqual(st2["storage_key"], "gpt-z")
                self.assertEqual(st2["skipped_duplicates"], 1)

            # safe_write_bytes concurrent writes leave no .tmp files
            target = root / "concurrent.json"
            errs = []
            def writer(i):
                try:
                    for j in range(10):
                        server.safe_write_bytes(target, json.dumps({"w": i, "j": j}).encode("utf-8"))
                except Exception as e:
                    errs.append(e)
            threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(errs, [])
            self.assertEqual(list(root.glob("concurrent.json.*.tmp")), [])
            self.assertIn("w", json.loads(target.read_text(encoding="utf-8")))

            # sync_modeltrace_from_github refuses to overwrite bank when core fetch fails
            mt_bank = root / "unified_bank.json"
            mt_core = root / "fingerprint-core.js"
            mt_bank.write_text('{"schema":"orig","models":[{"id":"m1"}],"v6_portable":{}}', encoding="utf-8")
            mt_core.write_text("export const ORIG = 1;\n", encoding="utf-8")
            good_bank = json.dumps({"schema": "new", "models": [{"id": "m2"}], "v6_portable": {}}).encode("utf-8")
            def fake_sync(method, url, **kw):
                if url.endswith("unified_bank.json"):
                    return SimpleNamespace(status=200, data=good_bank)
                return SimpleNamespace(status=500, data=b"error")
            with patch.object(server, "MODELTRACE_DIR", root), \
                 patch.object(server, "MODELTRACE_BANK", mt_bank), \
                 patch.object(server, "MODELTRACE_CORE", mt_core), \
                 patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.side_effect = fake_sync
                with self.assertRaises(RuntimeError):
                    server.sync_modeltrace_from_github("direct")
            self.assertEqual(json.loads(mt_bank.read_text(encoding="utf-8"))["schema"], "orig")

    def test_http_security_health_port_probes_count_and_watchdog(self):
        srv = server.BenchmarkHTTPServer(("127.0.0.1", 0), server.BenchmarkHandler, auto_shutdown=True, idle_shutdown_grace=1.0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # Watchdog: extend(60) must NOT shorten an existing 90s deadline
            srv.start_startup_watchdog(timeout=90.0)
            dl_90 = srv._startup_deadline
            srv.extend_startup_watchdog(60.0)
            self.assertEqual(srv._startup_deadline, dl_90)
            srv.cancel_timers()
            # Watchdog: extend(60) DOES extend when shorter deadline is active
            srv.start_startup_watchdog(timeout=10.0)
            dl_10 = srv._startup_deadline
            srv.extend_startup_watchdog(60.0)
            self.assertGreater(srv._startup_deadline, dl_10 + 40.0)
            srv.cancel_timers()

            # /api/health returns actual bound ephemeral port
            with urllib.request.urlopen(f"{base}/api/health", timeout=2) as r:
                data = json.loads(r.read().decode("utf-8"))
                self.assertEqual(data["port"], port)
                self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))

            # Loopback Origin is echoed with Vary: Origin
            req_ok = urllib.request.Request(f"{base}/api/health", headers={"Origin": base})
            with urllib.request.urlopen(req_ok, timeout=2) as r:
                self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), base)
                self.assertEqual(r.headers.get("Vary"), "Origin")

            # Non-loopback Origin, Origin: null, and non-loopback Host are blocked (403)
            for hdrs in (
                {"Origin": "https://evil.example"},
                {"Origin": "null"},
                {"Host": f"evil.example:{port}"},
            ):
                req_bad = urllib.request.Request(f"{base}/api/health", headers=hdrs)
                with self.assertRaises(urllib.request.HTTPError) as ctx:
                    urllib.request.urlopen(req_bad, timeout=2)
                self.assertEqual(ctx.exception.code, 403, hdrs)

            # Invalid Content-Length and non-object JSON body return 400; huge returns 413
            import http.client
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("POST", "/api/custom-bank", body=b"[]", headers={"Content-Type": "application/json"})
            self.assertEqual(conn.getresponse().status, 400)
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.putrequest("POST", "/api/custom-bank")
            conn.putheader("Content-Length", "999999999")
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 413)
            conn.close()

            # Invalid app on /api/test/stream returns 400 (not 500)
            req_app = urllib.request.Request(
                f"{base}/api/test/stream",
                method="POST",
                data=json.dumps({"app": "bad_app", "provider_id": "x"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.request.HTTPError) as ctx:
                urllib.request.urlopen(req_app, timeout=2)
            self.assertEqual(ctx.exception.code, 400)

            # _build_probes_response reflects live model_count (23 for current bank)
            meta = server.get_modeltrace_meta()
            probes = {p["id"]: p for p in server._build_probes_response(meta)}
            self.assertIn(f"({meta['model_count']}模型·", probes["modeltrace_v6"]["name"])
            self.assertIn(f"{meta['model_count']} 个模型基准库", probes["modeltrace_v6"]["description"])
            self.assertEqual(meta["model_count"], 23)

            # is_server_already_running verifies ok=True JSON and binds to ephemeral port when patched
            with patch.object(server, "PORT", port):
                self.assertTrue(server.is_server_already_running())
        finally:
            srv.shutdown_event.set()
            srv.cancel_timers()
            srv.shutdown()
            srv.server_close()

    def test_load_single_provider_is_live_and_app_scoped(self):
        import sqlite3
        pid = "demo's ?"
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "mock.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE providers (id TEXT COLLATE NOCASE, app_type TEXT, name TEXT, category TEXT, "
                         "is_current INTEGER, sort_index INTEGER, created_at TEXT, website_url TEXT, notes TEXT, "
                         "icon TEXT, icon_color TEXT, settings_config TEXT, meta TEXT, provider_type TEXT)")
            for app, key in [("codex", pid), ("codex", "other"), ("claude", pid)]:
                config = {"config": 'model="demo"', "auth": {"OPENAI_API_KEY": "dummy"},
                          "env": {"ANTHROPIC_API_KEY": "dummy"}}
                conn.execute("INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (key, app, app, "custom", 0, 0, "", "", "", "", "", json.dumps(config), "{}", "custom"))
            conn.commit()
            with patch.object(server, "resolve_cc_switch_db", return_value=(db, "test")), \
                 patch.object(server, "load_live_codex_auth") as auth, \
                 patch.object(server, "load_provider_models_cache", return_value={"apps": {"codex": {pid: {"models": ["mock"]}}}}):
                for app in ("codex", "claude"):
                    target = next(p for p in server.load_providers(app, True) if p["id"] == pid)
                    with patch.object(server.tomllib, "loads", wraps=server.tomllib.loads) as parse:
                        self.assertEqual(server.load_providers(app, True, provider_id=pid), [target])
                        self.assertEqual(parse.call_count, int(app == "codex"))
                self.assertFalse(server.load_providers(provider_id=pid.upper()))
                conn.execute("UPDATE providers SET settings_config='{}' WHERE id=?", (pid,))
                conn.commit()
                fresh = server.load_providers(provider_id=pid)[0]
                self.assertFalse(fresh["has_credential"])
                self.assertEqual(fresh["default_model"], "mock")
                auth.assert_not_called()
            conn.close()

    def test_load_providers_handles_malformed_codex_record(self):
        import sqlite3, tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_file = root / "cc-switch.db"
            conn = sqlite3.connect(db_file)
            conn.execute(
                "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, category TEXT, "
                "is_current INTEGER, sort_index INTEGER, created_at TEXT, website_url TEXT, "
                "notes TEXT, icon TEXT, icon_color TEXT, settings_config TEXT, meta TEXT, provider_type TEXT)"
            )
            conn.execute(
                "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("p1", "codex", "BadList", "custom", 0, 0, "2026-01-01", "", "", "", "", "[]", "{}", "custom"),
            )
            conn.execute(
                "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("p2", "codex", "WSKey", "custom", 1, 1, "2026-01-02", "", "", "", "",
                 json.dumps({"auth": {"OPENAI_API_KEY": "   "}, "config": 123, "modelCatalog": None}), "{}", "custom"),
            )
            conn.commit()
            conn.close()
            cfg_file = root / "app_config.json"
            with patch.object(server, "APP_CONFIG_PATH", cfg_file), patch.object(server, "CC_SWITCH_DB", db_file):
                provs = server.load_providers("codex")
                self.assertEqual(len(provs), 2)
                self.assertFalse(provs[0]["has_credential"])
                self.assertFalse(provs[1]["has_credential"])



class ModelTraceAccuracyFixTests(unittest.TestCase):
    def test_broken_custom_bank_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td, patch.object(server, "CUSTOM_BANK_PATH", Path(td) / "custom.json"):
            self.assertEqual(server.load_custom_bank(), {"models": {}})
            for raw in ('{"models":', '{"models":[]}', '{"models":{"demo":null}}'):
                server.CUSTOM_BANK_PATH.write_text(raw, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "自建库"):
                    server.enroll_custom_bank_entry({"model_id": "new", "outputs": ["1 " * 200]})
                self.assertEqual(server.CUSTOM_BANK_PATH.read_text(encoding="utf-8"), raw)

    def test_meta_cache_follows_bank_and_isolates_mutations(self):
        with tempfile.TemporaryDirectory() as td:
            bank = Path(td) / "bank.json"
            with patch.object(server, "MODELTRACE_BANK", bank):
                self.assertFalse(server.get_modeltrace_meta()["available"])
                bank.write_bytes(self._make_bank_bytes("2026-01-01"))
                with patch.object(server.json, "loads", wraps=json.loads) as parse:
                    meta = server.get_modeltrace_meta()
                    meta["models"][0]["id"] = "mutated"
                    meta["synced_at"] = "changed"
                    second = server.get_modeltrace_meta()
                    self.assertEqual(second["models"][0]["id"], "m1")
                    self.assertNotIn("synced_at", second)
                    self.assertEqual(parse.call_count, 1)
                other = Path(td) / "other.json"
                other.write_bytes(self._make_bank_bytes("2026-01-02", "m2"))
                with patch.object(server, "MODELTRACE_BANK", other):
                    self.assertEqual(server.get_modeltrace_meta()["models"][0]["id"], "m2")
                self.assertEqual(server.get_modeltrace_meta()["models"][0]["id"], "m1")
                other.replace(bank)
                self.assertEqual(server.get_modeltrace_meta()["models"][0]["id"], "m2")
                bank.unlink()
                self.assertFalse(server.get_modeltrace_meta()["available"])

    def _make_bank_bytes(self, built_at, model_id="m1", schema="absolute_dominance_v6.portable.1"):
        return json.dumps({
            "schema": "absolute-dominance-v6-bank",
            "built_at": built_at,
            "models": [{"id": model_id, "display_name": model_id, "family": "gpt", "counts": [0] * 355}],
            "v6_portable": {
                "schema": schema, "M": 1, "present_sources": [model_id],
                "ar_b0": "", "ar_a0": "", "psi_splines": {}, "pvs": [], "vmfs": [], "kr_mm": {},
            },
        }).encode("utf-8")

    def _make_core_bytes(self, marker="v1"):
        return (
            "export function analyzeGlobalOutputs() { return portable.kr_mm; }\n"
            "export function parseNumbers() { return []; }\n"
            f"// {marker}\n" + ("x" * 10200)
        ).encode("utf-8")

    def test_ensure_writable_modeltrace_upgrades_stale_preserves_newer(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundled = root / "bundled"
            writable = root / "writable"
            bundled.mkdir()
            writable.mkdir()
            (bundled / "unified_bank.json").write_bytes(self._make_bank_bytes("2026-12-23T00:00:00Z", "new-bundled"))
            (bundled / "fingerprint-core.js").write_bytes(self._make_core_bytes("bundled-core-v2"))
            (bundled / "LICENSE").write_text("MIT", encoding="utf-8")

            # Case 1: older cached bank + old core -> refreshed from bundled
            (writable / "unified_bank.json").write_bytes(self._make_bank_bytes("2026-11-25T00:00:00Z", "old-cached"))
            (writable / "fingerprint-core.js").write_bytes(self._make_core_bytes("old-core-v1"))
            with patch.object(server, "IS_FROZEN", True), \
                 patch.object(server, "BUNDLED_MODELTRACE_DIR", bundled), \
                 patch.object(server, "MODELTRACE_DIR", writable):
                server.ensure_writable_modeltrace_files()
            self.assertEqual(json.loads((writable / "unified_bank.json").read_text("utf-8"))["models"][0]["id"], "new-bundled")
            self.assertIn("bundled-core-v2", (writable / "fingerprint-core.js").read_text("utf-8"))

            # Case 2: newer user-synced bank -> NOT overwritten by older bundled assets
            (writable / "unified_bank.json").write_bytes(self._make_bank_bytes("2027-01-10T00:00:00Z", "user-synced"))
            (writable / "fingerprint-core.js").write_bytes(self._make_core_bytes("user-core-v3"))
            with patch.object(server, "IS_FROZEN", True), \
                 patch.object(server, "BUNDLED_MODELTRACE_DIR", bundled), \
                 patch.object(server, "MODELTRACE_DIR", writable):
                server.ensure_writable_modeltrace_files()
            self.assertEqual(json.loads((writable / "unified_bank.json").read_text("utf-8"))["models"][0]["id"], "user-synced")
            self.assertIn("user-core-v3", (writable / "fingerprint-core.js").read_text("utf-8"))

            # Case 3: corrupt cached bank -> restored from bundled
            (writable / "unified_bank.json").write_text("{broken", encoding="utf-8")
            with patch.object(server, "IS_FROZEN", True), \
                 patch.object(server, "BUNDLED_MODELTRACE_DIR", bundled), \
                 patch.object(server, "MODELTRACE_DIR", writable):
                server.ensure_writable_modeltrace_files()
            self.assertEqual(json.loads((writable / "unified_bank.json").read_text("utf-8"))["models"][0]["id"], "new-bundled")

            # Case 4: same built_at with updated bundled core -> refreshed
            (writable / "unified_bank.json").write_bytes(self._make_bank_bytes("2026-12-23T00:00:00Z", "same-ts"))
            (writable / "fingerprint-core.js").write_bytes(self._make_core_bytes("old-core-same-ts"))
            with patch.object(server, "IS_FROZEN", True), \
                 patch.object(server, "BUNDLED_MODELTRACE_DIR", bundled), \
                 patch.object(server, "MODELTRACE_DIR", writable):
                server.ensure_writable_modeltrace_files()
            self.assertIn("bundled-core-v2", (writable / "fingerprint-core.js").read_text("utf-8"))

    def test_default_empty_instructions_and_effort_across_all_wires(self):
        self.assertEqual(server.PROBES["modeltrace_v6"]["instructions"], "")
        seq = " ".join(str((i * 11) % 300 + 1) for i in range(320))

        def run_wire(wire, extra_cfg=None, prov_effort="high"):
            prov = dict(id=f"p-{wire}", name=wire, default_model="demo", auth_type="api_key",
                        base_url="https://example.invalid", wire_api=wire,
                        reasoning_effort=prov_effort,
                        has_credential=True, _secrets={"api_key": "dummy"})
            if wire == "responses":
                ev = [
                    dict(type="response.output_text.delta", delta=seq),
                    dict(type="response.completed", response=dict(model="demo", usage=dict(output_tokens=320))),
                ]
            elif wire == "chat":
                ev = [dict(model="demo", choices=[dict(delta=dict(content=seq), finish_reason="stop")])]
            elif wire == "messages":
                ev = [
                    dict(type="message_start", message=dict(model="demo", usage=dict(input_tokens=5))),
                    dict(type="content_block_delta", delta=dict(text=seq)),
                    dict(type="message_delta", delta=dict(stop_reason="end_turn"), usage=dict(output_tokens=320)),
                    dict(type="message_stop"),
                ]
            else:
                ev = [dict(modelVersion="demo", candidates=[dict(content=dict(parts=[dict(text=seq)]), finishReason="STOP")])]
            data = "".join("data: " + json.dumps(e) + "\n\n" for e in ev).encode()
            ch = iter([data, b""])
            resp = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                   chunked=False, read1=lambda _, **kw: next(ch), close=lambda: None, release_conn=lambda: None)
            out = []
            cfg = {"probe_id": "modeltrace_v6"}
            if extra_cfg:
                cfg.update(extra_cfg)
            with patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.return_value = resp
                server.run_provider_benchmark(prov, cfg, out.append)
                sent = json.loads(pool.request.call_args.kwargs["body"].decode("utf-8"))
            return out[-1], sent

        d_r, p_r = run_wire("responses")
        self.assertNotIn("instructions", p_r)
        self.assertNotIn("reasoning", p_r)
        self.assertTrue(d_r["mt_valid"])

        _, p_c = run_wire("chat")
        self.assertFalse(any(m.get("role") == "system" for m in p_c["messages"]))

        _, p_m = run_wire("messages")
        self.assertNotIn("system", p_m)
        self.assertEqual(p_m["max_tokens"], 16384)

        _, p_g = run_wire("gemini")
        self.assertNotIn("systemInstruction", p_g)
        self.assertEqual(p_g["generationConfig"]["maxOutputTokens"], 16384)

        # Explicit user overrides are preserved
        _, p_ovr = run_wire("responses", {"instructions": "custom sys", "reasoning_effort": "medium"})
        self.assertEqual(p_ovr["instructions"], "custom sys")
        self.assertEqual(p_ovr["reasoning"], {"effort": "medium"})

        _, p_auto = run_wire("responses", {"reasoning_effort": "auto"}, prov_effort="high")
        self.assertEqual(p_auto["reasoning"], {"effort": "high"})

    def test_distinct_deterministic_multi_round_challenges(self):
        rounds = [server.generate_modeltrace_prompt(round_index=i, batch_seed="seed-abc") for i in range(3)]
        lengths = [r[1] for r in rounds]
        prompts = [r[0] for r in rounds]
        self.assertEqual(len(set(lengths)), 3, lengths)
        self.assertEqual(len(set(prompts)), 3)
        self.assertTrue(all(308 <= n <= 342 for n in lengths))
        # Deterministic replay
        self.assertEqual(rounds[1], server.generate_modeltrace_prompt(round_index=1, batch_seed="seed-abc"))
        # Backward compatible 0-arg call
        p0, n0 = server.generate_modeltrace_prompt()
        self.assertTrue(308 <= n0 <= 342 and len(p0) > 50)

    def test_parse_modeltrace_numbers_cleaning_and_skip_oor(self):
        # Single out-of-range slip at pos 161 in 320-number sequence -> 319 (not 160!)
        vals = [(i * 7) % 355 + 1 for i in range(320)]
        vals[160] = 356
        self.assertEqual(len(server.parse_modeltrace_numbers(", ".join(map(str, vals)))), 319)

        # <think> closed & unclosed
        self.assertEqual(server.parse_modeltrace_numbers("<think>1 2 3 4 5 6 7 8 9 10</think>100, 200, 300"), [100, 200, 300])
        self.assertEqual(server.parse_modeltrace_numbers("100, 200, 300 <think>1 2 3 4 5 6 7 8"), [100, 200, 300])

        # List prefixes: colon, bold, inline
        self.assertEqual(server.parse_modeltrace_numbers("1: 42\n2: 108\n3: 215\n4: 99"), [42, 108, 215, 99])
        self.assertEqual(server.parse_modeltrace_numbers("**1.** 42\n**2.** 108\n**3.** 215\n**4.** 99"), [42, 108, 215, 99])
        self.assertEqual(server.parse_modeltrace_numbers("**1)** 42\n**2)** 108\n**3)** 215"), [42, 108, 215])
        self.assertEqual(server.parse_modeltrace_numbers("**1:** 42\n**2:** 108\n**3:** 215"), [42, 108, 215])
        self.assertEqual(server.parse_modeltrace_numbers("1. 42, 2. 108, 3. 215, 4. 99"), [42, 108, 215, 99])

        # Intro/range text stripping
        self.assertEqual(server.parse_modeltrace_numbers("Here are 318 integers from 1 to 355:\n142, 87, 291"), [142, 87, 291])
        self.assertEqual(server.parse_modeltrace_numbers("共325个 [1, 355]：\n142, 87, 291"), [142, 87, 291])
        self.assertEqual(server.parse_modeltrace_numbers("共325个 [1, 355]\n142, 87, 291, 55, 66, 77"), [142, 87, 291, 55, 66, 77])
        self.assertEqual(server.parse_modeltrace_numbers("Here are 325 random numbers from 1 to 355\n142, 87, 291, 55, 66, 77"), [142, 87, 291, 55, 66, 77])

    def test_mt_valid_truncated_short_and_custom_bank_threshold(self):
        prov = dict(id="mtv", name="mtv", default_model="demo", auth_type="api_key",
                    base_url="https://example.invalid", wire_api="responses",
                    has_credential=True, _secrets={"api_key": "dummy"})

        def run_mt(text, finish_reason="completed", status="completed"):
            ev = [
                dict(type="response.output_text.delta", delta=text),
                dict(type="response.completed" if status == "completed" else "response.incomplete",
                     response=dict(model="demo", status=status,
                                   incomplete_details=({"reason": finish_reason} if status != "completed" else None),
                                   usage=dict(output_tokens=100))),
            ]
            data = "".join("data: " + json.dumps(e) + "\n\n" for e in ev).encode()
            ch = iter([data, b""])
            resp = SimpleNamespace(status=200, headers={"Content-Type": "text/event-stream"},
                                   chunked=False, read1=lambda _, **kw: next(ch), close=lambda: None, release_conn=lambda: None)
            out = []
            with patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.return_value = resp
                server.run_provider_benchmark(prov, {"probe_id": "modeltrace_v6", "mt_round_index": 0, "mt_batch_seed": "s1"}, out.append)
            return out[-1]

        # Short output (< ceil(expected * 0.55)) -> mt_valid=False
        short_d = run_mt(" ".join(str((i * 5) % 300 + 1) for i in range(95)))
        self.assertFalse(short_d["mt_valid"])
        self.assertIn("有效数字不足", short_d["mt_invalid_reason"])
        self.assertTrue(any(c["name"] == "回答未截断且达标" and not c["passed"] for c in short_d["fingerprint"]["probe_checks"]))

        # Truncated even with 300 ints -> mt_valid=False
        full_seq = " ".join(str((i * 5) % 300 + 1) for i in range(300))
        trunc_d = run_mt(full_seq, finish_reason="max_tokens", status="incomplete")
        self.assertFalse(trunc_d["mt_valid"])
        self.assertIn("截断", trunc_d["mt_invalid_reason"])

        for repeated in ("42 " * 300, "8 3 1 " * 99 + "8 3"):
            result = run_mt(repeated)
            self.assertFalse(result["mt_valid"])
            self.assertIn("重复序列", result["mt_invalid_reason"])
            self.assertFalse(result["mt_sample_hash"])
            self.assertFalse(result["fingerprint"]["probe_checks"][-1]["passed"])
        self.assertTrue(run_mt(full_seq)["mt_valid"])

        # Custom bank enforces expected_count * 0.55 when provided, stays >=80 when omitted
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tb = Path(td) / "custom_bank.json"
            seq100 = " ".join(str((i * 7) % 300 + 1) for i in range(100))
            with patch.object(server, "CUSTOM_BANK_PATH", tb):
                with self.assertRaisesRegex(ValueError, "重复序列"):
                    server.enroll_custom_bank_entry({"model_id": "m1", "outputs": ["42 " * 300]})
                with self.assertRaises(ValueError):
                    server.enroll_custom_bank_entry({"model_id": "m1", "outputs": [seq100], "expected_counts": [320]})
                bank, st = server.enroll_custom_bank_entry({"model_id": "m1", "outputs": [seq100]}, return_stats=True)
                self.assertEqual(st["added_rounds"], 1)
                self.assertEqual(bank["models"]["m1"]["total_numbers"], 100)

    def test_sync_modeltrace_schema_validation_and_lock(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mt_bank = root / "unified_bank.json"
            mt_core = root / "fingerprint-core.js"
            orig_bank = self._make_bank_bytes("2026-12-01T00:00:00Z", "orig")
            orig_core = self._make_core_bytes("orig-core")
            mt_bank.write_bytes(orig_bank)
            mt_core.write_bytes(orig_core)

            bad_schema_bank = self._make_bank_bytes("2026-12-25T00:00:00Z", "v7", schema="unknown_v7.1")
            good_core = self._make_core_bytes("new-core")
            def fake_bad_schema(method, url, **kw):
                return SimpleNamespace(status=200, data=bad_schema_bank if url.endswith(".json") else good_core)
            with patch.object(server, "MODELTRACE_DIR", root), \
                 patch.object(server, "MODELTRACE_BANK", mt_bank), \
                 patch.object(server, "MODELTRACE_CORE", mt_core), \
                 patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.side_effect = fake_bad_schema
                with self.assertRaises(RuntimeError):
                    server.sync_modeltrace_from_github("direct")
            self.assertEqual(mt_bank.read_bytes(), orig_bank)
            self.assertEqual(mt_core.read_bytes(), orig_core)

            # Good bank + JS missing required export -> rejected without overwriting bank
            good_bank = self._make_bank_bytes("2026-12-25T00:00:00Z", "good-v6")
            bad_core = ("export const nope = 1;\n" + ("y" * 10200)).encode("utf-8")
            def fake_bad_core(method, url, **kw):
                return SimpleNamespace(status=200, data=good_bank if url.endswith(".json") else bad_core)
            with patch.object(server, "MODELTRACE_DIR", root), \
                 patch.object(server, "MODELTRACE_BANK", mt_bank), \
                 patch.object(server, "MODELTRACE_CORE", mt_core), \
                 patch.object(server, "make_http_pool") as pool:
                pool.return_value = (pool, "direct")
                pool.request.side_effect = fake_bad_core
                with self.assertRaises(RuntimeError):
                    server.sync_modeltrace_from_github("direct")
            self.assertEqual(mt_bank.read_bytes(), orig_bank)
            self.assertEqual(mt_core.read_bytes(), orig_core)


if __name__ == "__main__":
    unittest.main()

