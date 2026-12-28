from __future__ import annotations

import contextlib
import http.client
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from pathlib import Path
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cursor_support  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "handoff-setup-ui.py"
PAGE = ROOT / "assets" / "setup-ui.html"
SPEC = importlib.util.spec_from_file_location("handoff_setup_ui", SCRIPT)
handoff_setup_ui = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = handoff_setup_ui
SPEC.loader.exec_module(handoff_setup_ui)


class CopilotRedirectTests(unittest.TestCase):
    def test_catalogue_does_not_forward_bearer_on_redirect(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.path)
                if self.path.startswith("/redirect/"):
                    self.send_response(int(self.path.rsplit("/", 1)[1]))
                    self.send_header("Location", f"http://localhost:{self.server.server_port}/capture")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(COPILOT_CATALOGUE).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with mock.patch.object(handoff_setup_ui, "_github_token", return_value="synthetic-test-bearer"):
                for code in (301, 302, 303, 307, 308):
                    with self.subTest(code=code), mock.patch.object(
                        handoff_setup_ui, "COPILOT_MODELS_URL",
                        f"http://127.0.0.1:{server.server_port}/redirect/{code}",
                    ):
                        options, message = handoff_setup_ui._copilot_model_options({})
                        self.assertEqual([], options)
                        self.assertIn(str(code), message)
                self.assertNotIn("/capture", received)
                with mock.patch.object(handoff_setup_ui, "COPILOT_MODELS_URL",
                                       f"http://127.0.0.1:{server.server_port}/models"):
                    options, _ = handoff_setup_ui._copilot_model_options({})
                    self.assertTrue(options)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


class SetupUITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        self.codex_home = self.root / "codex-home"
        self.xdg = self.root / "xdg"
        self.bin = self.root / "bin"
        for path in (self.repo, self.home, self.codex_home, self.xdg, self.bin):
            path.mkdir()
        claude = self.bin / "claude"
        claude.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"--help\" ]; then\n"
            "  printf '%s\\n' '--effort <level>  Effort level for the current session'\n"
            "  printf '%s\\n' '                  (low, medium, high, xhigh, max)'\n"
            "  printf \"Provide\\n  an alias for the latest model (e.g.\\n  'fable', 'opus', or 'sonnet').\\n\"\n"
            "else\n"
            "  printf 'Claude Code 9.9\\n'\n"
            "fi\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)
        codex = self.bin / "codex"
        codex.write_text(
            f"#!{sys.executable}\n"
            "import json\n"
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('codex-cli 8.8')\n"
            "elif len(sys.argv) > 1 and sys.argv[1] == 'app-server':\n"
            "    for line in sys.stdin:\n"
            "        message = json.loads(line)\n"
            "        if message.get('id') == 1:\n"
            "            print(json.dumps({'id': 1, 'result': {'userAgent': 'test'}}), flush=True)\n"
            "        elif message.get('id') == 2:\n"
            "            models = [\n"
            "                {'model': 'gpt-catalog', 'displayName': 'GPT Catalog', "
            "'description': 'Account model', 'isDefault': True, "
            "'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, "
            "{'reasoningEffort': 'high'}, {'reasoningEffort': 'none'}]},\n"
            "                {'model': 'gpt-catalog-fast', 'displayName': 'GPT Catalog Fast', "
            "'description': 'Fast model', 'isDefault': False, "
            "'supportedReasoningEfforts': [{'reasoningEffort': 'medium'}]},\n"
            "            ]\n"
            "            print(json.dumps({'id': 2, 'result': {'data': models, "
            "'nextCursor': None}}), flush=True)\n",
            encoding="utf-8",
        )
        codex.chmod(0o755)
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-detected"\nmodel_reasoning_effort = "xhigh"\n',
            encoding="utf-8",
        )
        self.env = os.environ.copy()
        self.env.pop("HANDOFF_CURSOR_BIN", None)
        self.env.pop("HANDOFF_COPILOT_BIN", None)
        self.env.pop("HANDOFF_ANTIGRAVITY_BIN", None)
        # Smoke calls `delegate-job.sh submit --dry-run`, which refuses inside
        # Codex's sandbox. The suite also runs inside one, as a Codex worker.
        for name in ("CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
            self.env.pop(name, None)
        # A developer's Cursor login and config never reach a test. The keychain read
        # and the model API are the two seams: nothing here runs `security` or opens a
        # connection, and a page that lists Cursor models reads a fake API.
        cursor_support.drop_cursor_env(self.env)
        cursor_support.block_cursor_reach(self, handoff_setup_ui.engine)
        self.env["CURSOR_AUTH_TOKEN"] = cursor_support.TOKEN
        self.cursor_api = cursor_support.install_cursor_api(
            self, cursor_support.CursorApi(), handoff_setup_ui.engine)
        # No test reaches npm or cursor.com: a test that needs a release
        # version patches this itself, and the lookups are tested through
        # _release_urlopen instead.
        latest = mock.patch.object(handoff_setup_ui, "_latest_version", return_value=None)
        latest.start()
        self.addCleanup(latest.stop)
        self.env.update(
            {
                "HOME": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "XDG_CONFIG_HOME": str(self.xdg),
                "PATH": f"{self.bin}:/usr/bin:/bin",
                "HANDOFF_CODEX_BIN": str(self.bin / "codex"),
            }
        )

    def payload(self, controller, mode="balanced"):
        state = controller.state()
        identities = {
            identity: {
                field: state["presets"][mode][identity][field]
                for field in ("backend", "model", "effort")
            }
            for identity in handoff_setup_ui.engine.IDENTITIES
        }
        return {
            "mode": mode,
            "review": dict(state["initial_review"]),
            "identities": identities,
            "scope": "project",
            "exclude_choice": "track",
            "routing_action": "none",
            "write_agents": False,
            "smoke": False,
        }

    def test_permission_payload_presets_page_and_reload(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        raw = self.payload(controller)
        normalized = handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)
        self.assertTrue(all(v["permission_mode"] == "default" for v in normalized["identities"].values()))
        raw["identities"]["fast_worker"]["permission_mode"] = "allow-all"
        with self.assertRaisesRegex(handoff_setup_ui.UIError, "custom"):
            handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)
        raw["mode"] = "custom"
        normalized = handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)
        args = handoff_setup_ui.engine_arguments(normalized, "--preview")
        self.assertIn("--role-permission-mode", args)
        self.assertIn("fast_worker=allow-all", args)
        self.assertTrue(controller.preview(raw)["ok"])
        applied = controller.apply(raw)
        self.assertTrue(applied["ok"], applied)
        state = handoff_setup_ui.SetupController(self.repo, self.env).state()
        self.assertEqual("allow-all", state["initial_matrix"]["fast_worker"]["permission_mode"])
        self.assertEqual(["default", "allow-all"], state["permission_modes"])
        raw["identities"]["fast_worker"]["permission_mode"] = "unsafe"
        with self.assertRaisesRegex(handoff_setup_ui.UIError, "permission_mode"):
            handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)
        page = PAGE.read_text()
        self.assertIn('data-field="permission_mode"', page)
        self.assertIn("permission_mode: matrix[identity].permission_mode", page)
        self.assertIn("state.permission_labels[p]", page)
        self.assertIn("values.permission_mode || 'default'", page)
        self.assertIn('role="switch"', page)
        self.assertIn("event.target.checked ? 'allow-all' : 'default'", page)

    def test_state_shows_exact_detected_models_and_full_presets(self):
        state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertEqual("default", state["config_source"])
        self.assertEqual("gpt-detected", state["detected"]["codex_model"])
        self.assertEqual("xhigh", state["detected"]["codex_effort"])
        self.assertEqual("Claude Code 9.9", state["clis"]["claude"]["version"])
        self.assertEqual(
            ("codex", "gpt-detected", "high", "detected"),
            tuple(
                state["presets"]["balanced"]["fast_worker"][field]
                for field in ("backend", "model", "effort", "model_source")
            ),
        )
        self.assertEqual(
            ("claude", "opus", "high"),
            tuple(
                state["presets"]["quality"]["fast_worker"][field]
                for field in ("backend", "model", "effort")
            ),
        )
        self.assertEqual(
            ["gpt-catalog", "gpt-catalog-fast", "gpt-detected"],
            [option["value"] for option in state["model_options"]["codex"]],
        )
        self.assertEqual(
            ["low", "high"], state["model_options"]["codex"][0]["efforts"]
        )
        self.assertEqual(
            ["fable", "opus", "sonnet", "haiku"],
            [option["value"] for option in state["model_options"]["claude"]],
        )
        self.assertEqual(
            ["low", "medium", "high", "xhigh", "max"],
            state["model_options"]["claude"][0]["efforts"],
        )
        self.assertEqual(
            {
                "claude": ["low", "medium", "high", "xhigh", "max"],
                "codex": ["minimal", "low", "medium", "high", "xhigh", "max", "ultra"],
                "copilot": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
                "cursor": ["model"],
                "antigravity": ["model"],
            },
            state["efforts_by_backend"],
        )
        self.assertEqual("Read from Codex CLI", state["model_discovery"]["codex"])

    def test_claude_context_variants_are_normalized_and_deduplicated(self):
        options, _ = handoff_setup_ui._claude_model_options(
            str(self.bin / "claude"),
            self.env,
            {
                "opus": "claude-opus-4-6[1m] 1M",
                "opus_duplicate": "claude-opus-4-6",
                "haiku": "haiku 1M",
            },
        )
        values = [option["value"] for option in options]
        self.assertEqual(1, values.count("haiku"))
        self.assertEqual(1, values.count("claude-opus-4-6"))
        self.assertNotIn("claude-opus-4-6[1m] 1M", values)

    def test_preview_is_zero_write_and_apply_requires_the_same_payload(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        payload = self.payload(controller)
        preview = controller.preview(payload)
        self.assertTrue(preview["ok"], preview)
        self.assertIn("fast_worker: backend=codex", preview["output"])
        config = self.repo / ".handoff" / "config.toml"
        self.assertFalse(config.exists())

        changed = dict(payload)
        changed["scope"] = "global"
        with self.assertRaisesRegex(handoff_setup_ui.UIError, "exact preview"):
            controller.apply(changed)

        applied = controller.apply(payload)
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(config.is_file())
        status = handoff_setup_ui.engine.handoff_config.resolve_config(
            self.repo, env=self.env
        )
        self.assertEqual("gpt-detected", status["fast_worker"]["model"])

    def test_parse_preview_files_stops_at_first_non_file_line(self):
        output = (
            "Selections:\n"
            f"  [WRITE] {self.repo / '.handoff/config.toml'}\n"
            "Files:\n"
            f"  [WRITE] {self.repo / '.handoff/config.toml'}\n"
            f"  [DELETE] {self.repo / '.claude/agents/handoff-fast_worker.md'}\n"
            f"  [UNCHANGED] {self.home / '.config/handoff/config.toml'}\n"
            "  [REFUSED] /outside/handoff.md\n"
            "Diff: next file\n"
            "  [WRITE] /outside/ignored.md\n"
        )
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            files = handoff_setup_ui.parse_preview_files(output, self.repo)
        self.assertEqual(["WRITE", "DELETE", "UNCHANGED", "REFUSED"], [f["state"] for f in files])
        self.assertEqual([str(self.repo / '.handoff/config.toml'), str(self.repo / '.claude/agents/handoff-fast_worker.md'), str(self.home / '.config/handoff/config.toml'), '/outside/handoff.md'], [f["path"] for f in files])
        self.assertEqual([".handoff/config.toml", ".claude/agents/handoff-fast_worker.md", "~/.config/handoff/config.toml", "/outside/handoff.md"], [f["display"] for f in files])
        self.assertEqual([], handoff_setup_ui.parse_preview_files("Selections:\nDiff: no files\n", self.repo))

    def test_preview_returns_engine_file_list(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        preview = controller.preview(self.payload(controller))
        self.assertTrue(preview["ok"], preview)
        self.assertTrue(preview["files"])
        self.assertIn(".handoff/config.toml", [f["display"] for f in preview["files"]])

    def test_preview_returns_refused_file_on_engine_failure(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        output = f"Files:\n  [REFUSED] {self.repo / '.handoff/config.toml'}\n\nDiff: blocked\n"
        with mock.patch.object(controller, "_run", return_value=subprocess.CompletedProcess([], 1, output, "blocked")):
            preview = controller.preview(self.payload(controller))
        self.assertFalse(preview["ok"])
        self.assertEqual("REFUSED", preview["files"][0]["state"])

    def test_page_renders_engine_files_and_failure_title(self):
        page = PAGE.read_text()
        self.assertIn("data.files", page)
        self.assertIn("Preview failed", page)
        self.assertNotIn("Save the three roles", page)

    def test_manual_matrix_requires_custom_mode(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        payload = self.payload(controller)
        payload["identities"]["fast_worker"]["effort"] = "low"
        with self.assertRaisesRegex(handoff_setup_ui.UIError, "custom mode"):
            handoff_setup_ui.normalize_payload(
                payload,
                repo=self.repo,
                env=self.env,
            )
        payload["mode"] = "custom"
        normalized = handoff_setup_ui.normalize_payload(
            payload,
            repo=self.repo,
            env=self.env,
        )
        self.assertEqual("low", normalized["identities"]["fast_worker"]["effort"])

    def test_payload_rejects_effort_not_supported_by_backend_or_model(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        payload = self.payload(controller)
        payload["mode"] = "custom"
        payload["identities"]["deep_reasoner"]["effort"] = "minimal"
        with self.assertRaisesRegex(handoff_setup_ui.UIError, "claude/opus"):
            handoff_setup_ui.normalize_payload(
                payload,
                repo=self.repo,
                env=self.env,
                model_options=controller.initial_state["model_options"],
            )

        payload = self.payload(controller)
        payload["mode"] = "custom"
        payload["identities"]["fast_worker"]["model"] = "gpt-catalog-fast"
        payload["identities"]["fast_worker"]["effort"] = "high"
        with self.assertRaisesRegex(handoff_setup_ui.UIError, "allowed values: medium"):
            handoff_setup_ui.normalize_payload(
                payload,
                repo=self.repo,
                env=self.env,
                model_options=controller.initial_state["model_options"],
            )

    def serve(self, token="test-token"):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), handoff_setup_ui.make_handler(controller, token)
        )
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server.server_port

    def request(self, port, method, path, headers=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            connection.close()

    def test_server_refuses_anything_without_the_local_token(self):
        port = self.serve()
        status, body = self.request(port, "GET", "/?token=test-token")
        self.assertEqual(200, status)
        self.assertIn("<!doctype html>", body)

        self.assertEqual(403, self.request(port, "GET", "/")[0])
        self.assertEqual(403, self.request(port, "GET", "/?token=wrong")[0])
        self.assertEqual(403, self.request(port, "GET", "/api/state")[0])
        self.assertEqual(
            403, self.request(port, "POST", "/api/preview?token=wrong", body=b"{}")[0]
        )

    def test_unauthorized_post_with_a_body_still_returns_readable_403_json(self):
        port = self.serve()
        body = json.dumps({"mode": "custom", "pad": "x" * 65536}).encode("utf-8")
        for headers in (
            {},
            {"X-Handoff-Token": "wrong"},
            {"X-Handoff-Token": "test-token", "Host": "attacker.example"},
        ):
            with self.subTest(headers=headers):
                status, payload = self.request(
                    port,
                    "POST",
                    "/api/apply",
                    headers={"Content-Type": "application/json", **headers},
                    body=body,
                )
                self.assertEqual(403, status)
                self.assertEqual("Invalid local access token", json.loads(payload)["error"])

    def test_server_refuses_a_non_loopback_host_header(self):
        port = self.serve()
        status, _ = self.request(
            port, "GET", "/?token=test-token", headers={"Host": "attacker.example"}
        )
        self.assertEqual(403, status)

    def test_server_rejects_an_oversized_or_unparsable_body(self):
        port = self.serve()
        headers = {"X-Handoff-Token": "test-token", "Content-Type": "application/json"}
        status, body = self.request(
            port,
            "POST",
            "/api/preview",
            headers={**headers, "Content-Length": "999999"},
        )
        self.assertEqual(400, status)
        self.assertIn("Invalid request size", body)

        status, body = self.request(port, "POST", "/api/preview", headers=headers, body=b"not json")
        self.assertEqual(400, status)
        self.assertIn("not valid JSON", body)

    def test_ui_keeps_its_accessibility_and_theme_contract(self):
        html = handoff_setup_ui.HTML
        for required in (
            'role="status" aria-live="polite"',
            'aria-describedby="${identity}-source"',
            "prefers-reduced-motion:reduce",
            ':root[data-theme="dark"]',
            "prefers-color-scheme: dark",
            'id="themeSwitch"',
        ):
            self.assertIn(required, html)

    def test_identity_meta_covers_every_identity(self):
        self.assertEqual(
            set(handoff_setup_ui.engine.IDENTITIES),
            set(handoff_setup_ui.IDENTITY_META),
        )
        self.assertEqual(
            {"deep_reasoner", "fast_worker", "arbiter", "e2e_tester", "operator"},
            set(handoff_setup_ui.IDENTITY_META),
        )

    def test_payload_without_the_flags_ignores_optional_identities(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        raw = self.payload(controller)
        normalized = handoff_setup_ui.normalize_payload(
            raw, repo=self.repo, env=self.env
        )
        self.assertFalse(normalized["with_e2e"])
        self.assertFalse(normalized["with_operator"])
        self.assertNotIn("e2e_tester", normalized["identities"])
        self.assertNotIn("operator", normalized["identities"])

    def test_payload_with_a_flag_keeps_only_that_optional_identity(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        for with_e2e, with_operator in ((True, False), (False, True), (True, True)):
            with self.subTest(with_e2e=with_e2e, with_operator=with_operator):
                raw = self.payload(controller)
                raw["with_e2e"] = with_e2e
                raw["with_operator"] = with_operator
                normalized = handoff_setup_ui.normalize_payload(
                    raw, repo=self.repo, env=self.env
                )
                self.assertEqual(with_e2e, normalized["with_e2e"])
                self.assertEqual(with_operator, normalized["with_operator"])
                self.assertEqual(
                    list(handoff_setup_ui.engine.identities_for(with_e2e, with_operator)),
                    list(normalized["identities"]),
                )

    def test_payload_with_a_flag_rejects_a_missing_optional_identity(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        for flag, identity in (("with_e2e", "e2e_tester"), ("with_operator", "operator")):
            with self.subTest(flag=flag):
                raw = self.payload(controller)
                raw[flag] = True
                del raw["identities"][identity]
                with self.assertRaisesRegex(handoff_setup_ui.UIError, identity):
                    handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)

    def test_engine_arguments_always_state_both_flags(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        for with_e2e, with_operator in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(with_e2e=with_e2e, with_operator=with_operator):
                raw = self.payload(controller)
                raw["with_e2e"] = with_e2e
                raw["with_operator"] = with_operator
                normalized = handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)
                args = handoff_setup_ui.engine_arguments(normalized, "preview")
                self.assertIn("--with-e2e" if with_e2e else "--no-with-e2e", args)
                self.assertIn("--with-operator" if with_operator else "--no-with-operator", args)
                self.assertNotIn("--no-with-e2e" if with_e2e else "--with-e2e", args)
                self.assertNotIn("--no-with-operator" if with_operator else "--with-operator", args)

    def test_payload_carries_both_review_caps(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        normalized = handoff_setup_ui.normalize_payload(
            self.payload(controller), repo=self.repo, env=self.env
        )
        self.assertEqual({"spec_max_rounds": 1, "implementation_max_rounds": 3}, normalized["review"])

    def test_payload_rejects_bad_caps(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        for bad in (0, -1, True, "2", None, 2.5):
            raw = self.payload(controller)
            raw["review"]["spec_max_rounds"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(handoff_setup_ui.UIError, "spec_max_rounds"):
                handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)
        raw = self.payload(controller)
        del raw["review"]
        with self.assertRaisesRegex(handoff_setup_ui.UIError, "review"):
            handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env)

    def test_engine_arguments_state_both_caps(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        raw = self.payload(controller)
        raw["review"] = {"spec_max_rounds": 2, "implementation_max_rounds": 5}
        args = handoff_setup_ui.engine_arguments(
            handoff_setup_ui.normalize_payload(raw, repo=self.repo, env=self.env), "apply"
        )
        self.assertEqual("2", args[args.index("--spec-max-rounds") + 1])
        self.assertEqual("5", args[args.index("--implementation-max-rounds") + 1])
        self.assertNotIn("--spec-review", args)
        self.assertNotIn("--no-spec-review", args)

    def test_state_seeds_the_caps_from_the_written_config(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        self.assertEqual(
            {"spec_max_rounds": 1, "implementation_max_rounds": 3}, controller.state()["initial_review"]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            handoff_setup_ui.engine.main(
                ["--apply", "--repo", str(self.repo), "--exclude-choice", "track",
                 "--no-write-agents", "--spec-max-rounds", "2"],
                env=self.env,
            )
        seeded = handoff_setup_ui.SetupController(self.repo, self.env).state()
        self.assertEqual({"spec_max_rounds": 2, "implementation_max_rounds": 3}, seeded["initial_review"])

    def test_the_page_wires_the_caps(self):
        source = PAGE.read_text(encoding="utf-8")
        self.assertIn('id="specMaxRounds"', source)
        self.assertIn('id="implementationMaxRounds"', source)
        self.assertIn("spec_max_rounds: Number($('specMaxRounds').value)", source)
        self.assertIn("implementation_max_rounds: Number($('implementationMaxRounds').value)", source)
        self.assertNotIn("specReview", source)

    def test_state_names_the_core_and_optional_identities(self):
        state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertEqual(["deep_reasoner", "fast_worker", "arbiter"], state["core_identities"])
        self.assertEqual(["e2e_tester", "operator"], state["optional_identities"])
        self.assertEqual(
            state["core_identities"] + state["optional_identities"], list(state["identity_meta"])
        )

    def test_the_page_has_one_toggle_and_one_card_row_per_optional_identity(self):
        source = PAGE.read_text(encoding="utf-8")
        for required in (
            'id="withE2e"',
            'id="withOperator"',
            'id="e2eCards"',
            'id="operatorCards"',
            "e2e_tester: {toggle:'withE2e', cards:'e2eCards'}",
            "operator: {toggle:'withOperator', cards:'operatorCards'}",
            "state.optional_identities.filter(optionalOn)",
            "with_e2e: $('withE2e').checked",
            "with_operator: $('withOperator').checked",
            "['withE2e', 'withOperator'].forEach(id => $(id).addEventListener('change'",
        ):
            self.assertIn(required, source)
        self.assertNotIn("Adds two identities", source)
        self.assertNotIn("e2e_specifier", source)
        self.assertNotIn("e2e_verifier", source)

    def test_state_fills_unconfigured_optional_identities_from_balanced(self):
        with contextlib.redirect_stdout(io.StringIO()):
            handoff_setup_ui.engine.main(
                ["--apply", "--repo", str(self.repo), "--exclude-choice", "track", "--no-write-agents"],
                env=self.env,
            )
        state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertEqual("custom", state["initial_mode"])
        for identity in state["optional_identities"]:
            self.assertEqual(state["presets"]["balanced"][identity], state["initial_matrix"][identity])

COPILOT_FAKE = """#!/bin/sh
printf '%s\\n' "$@" >> "$HANDOFF_TEST_COPILOT_ARGS"
case "$1" in
  --version) printf 'GitHub Copilot CLI 1.0.83.\\n'; exit 0 ;;
esac
printf 'HANDOFF_SMOKE_OK\\n'
"""


# The shape the Copilot entitlement endpoint returns, trimmed to the fields the
# wizard reads. The last two entries are the ones that must not be offered.
COPILOT_CATALOGUE = {
    "data": [
        {
            "id": "gpt-5.6-sol",
            "name": "GPT-5.6 Sol",
            "vendor": "OpenAI",
            "model_picker_enabled": True,
            "policy": {"state": "enabled"},
            "capabilities": {
                "supports": {
                    "reasoning_effort": ["none", "low", "medium", "high", "xhigh", "max"]
                }
            },
        },
        {
            "id": "mai-code-1.1-flash",
            "name": "MAI Code 1.1 Flash",
            "vendor": "Microsoft",
            "model_picker_enabled": True,
            "capabilities": {"supports": {"reasoning_effort": ["low", "medium", "high"]}},
        },
        {
            "id": "claude-haiku-4.5",
            "name": "Claude Haiku 4.5",
            "vendor": "Anthropic",
            "model_picker_enabled": True,
            "policy": {"state": "enabled"},
            "capabilities": {"supports": {}},
        },
        {"id": "text-embedding-3-small", "model_picker_enabled": False},
        {
            "id": "policy-blocked",
            "model_picker_enabled": True,
            "policy": {"state": "unconfigured"},
            "capabilities": {"supports": {"reasoning_effort": ["low"]}},
        },
    ]
}

GH_FAKE = "#!/bin/sh\nprintf 'stub-bearer\\n'\nexit 0\n"


class CopilotSetupUITests(SetupUITests):
    """Task 5: the Copilot model is picked from the entitlement catalogue."""

    def setUp(self):
        super().setUp()
        self.copilot_log = self.root / "copilot-ui-args.txt"
        copilot = self.bin / "copilot"
        copilot.write_text(COPILOT_FAKE, encoding="utf-8")
        copilot.chmod(0o755)
        self.env["HANDOFF_TEST_COPILOT_ARGS"] = str(self.copilot_log)

    @contextlib.contextmanager
    def catalogue(self, payload=COPILOT_CATALOGUE):
        """Serve one entitlement response, with a `gh` that hands over a bearer."""

        body = json.dumps(payload).encode("utf-8")
        with self.gh(), mock.patch.object(
            handoff_setup_ui, "_copilot_urlopen", lambda *a, **k: io.BytesIO(body)
        ):
            yield

    @contextlib.contextmanager
    def gh(self, body=None):
        """Put a `gh` on PATH for the duration, and take it away after.

        Leaving it behind is how a test meaning to run offline ends up making a
        real request with the stub bearer.
        """

        path = self.bin / "gh"
        path.write_text(body or GH_FAKE, encoding="utf-8")
        path.chmod(0o755)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)

    @contextlib.contextmanager
    def unreachable(self):
        """No route to the catalogue, and a urlopen that fails if one is tried."""

        def refuse(*args, **kwargs):
            raise AssertionError("the catalogue must not be read here")

        with mock.patch.object(handoff_setup_ui, "_copilot_urlopen", refuse):
            yield

    def copilot_options(self):
        return handoff_setup_ui.build_state(self.repo, self.env)["model_options"]["copilot"]

    def copilot_payload(self, model="mai-code-1.1-flash", effort="medium"):
        return {
            "mode": "custom",
            "identities": {
                "deep_reasoner": {"backend": "claude", "model": "opus", "effort": "high"},
                "fast_worker": {"backend": "copilot", "model": model, "effort": effort},
                "arbiter": {"backend": "codex", "model": "gpt-detected", "effort": "xhigh"},
            },
            "review": {"spec_max_rounds": 1, "implementation_max_rounds": 3},
            "scope": "project",
            "exclude_choice": "track",
            "routing_action": "none",
            "write_agents": False,
            "smoke": False,
        }

    def copilot_session_args(self):
        """Logged copilot lines other than `--version`.

        COPILOT_FAKE logs one argument per line, so a `-p` session of any kind
        shows up here, and a `--version` identity check does not.
        """

        lines = self.copilot_log.read_text(encoding="utf-8").splitlines() if self.copilot_log.exists() else []
        return [line for line in lines if line != "--version"]

    def test_opening_the_wizard_runs_copilot_version_and_nothing_else(self):
        # The catalogue is read over HTTP, not by running the CLI, which is what
        # keeps opening the page free of a premium request. Only `--version`
        # runs, to find the binary and read its release.
        with self.catalogue():
            state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertEqual([], self.copilot_session_args())
        self.assertIn("--version", self.copilot_log.read_text(encoding="utf-8").splitlines())
        self.assertIn("copilot", state["clis"])
        self.assertEqual("GitHub Copilot CLI 1.0.83.", state["clis"]["copilot"]["version"])
        self.assertIn("copilot", state["model_options"])
        self.assertIn("copilot", state["model_discovery"])
        self.assertEqual(
            {"claude", "codex", "copilot", "cursor", "antigravity"},
            set(state["efforts_by_backend"]),
        )

    def test_the_wizard_offers_only_the_models_the_account_can_use(self):
        with self.catalogue():
            options = self.copilot_options()
        # the embedding model and the one no policy enabled are both absent
        self.assertEqual(
            ["gpt-5.6-sol", "mai-code-1.1-flash", "claude-haiku-4.5"],
            [option["value"] for option in options],
        )
        by_value = {option["value"]: option for option in options}
        self.assertEqual("copilot models", by_value["gpt-5.6-sol"]["source"])
        self.assertEqual("GPT-5.6 Sol", by_value["gpt-5.6-sol"]["label"])
        # each model carries the efforts it accepts, which is what the effort
        # control reads and what normalize_payload checks against
        self.assertEqual(
            ["low", "medium", "high"], by_value["mai-code-1.1-flash"]["efforts"]
        )
        # a model reporting no reasoning efforts keeps the CLI superset rather
        # than becoming unconfigurable
        self.assertEqual(
            list(handoff_setup_ui.engine.COPILOT_EFFORTS),
            by_value["claude-haiku-4.5"]["efforts"],
        )

    def test_an_effort_the_chosen_model_rejects_is_refused_before_anything_is_written(self):
        # This is what replaced the apply-time probe: the catalogue already
        # says mai-code-1.1-flash stops at high, so max never reaches the CLI.
        with self.catalogue():
            controller = handoff_setup_ui.SetupController(self.repo, self.env)
            with self.assertRaises(handoff_setup_ui.UIError) as refusal:
                controller.preview(
                    self.copilot_payload(model="mai-code-1.1-flash", effort="max")
                )
        message = str(refusal.exception)
        self.assertIn("not supported by copilot/mai-code-1.1-flash", message)
        self.assertIn("low, medium, high", message)
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())
        # refused from the catalogue: no request was spent finding out
        self.assertEqual([], self.copilot_session_args())

    def test_no_catalogue_offers_no_model_and_names_the_fix(self):
        # No `gh` on PATH, so there is no bearer, and nothing is requested.
        with self.unreachable():
            state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertEqual([], state["model_options"]["copilot"])
        discovery = state["model_discovery"]["copilot"]
        self.assertIn("gh auth login", discovery)
        # the page holds the snapshot it opened with, so "refresh" would be
        # the wrong instruction
        self.assertIn("start the wizard again", discovery)
        self.assertEqual([], self.copilot_session_args())

    def test_each_catalogue_failure_names_what_to_do_about_it(self):
        def refuse(*args, **kwargs):
            raise handoff_setup_ui.HTTPError(
                handoff_setup_ui.COPILOT_MODELS_URL, 401, "Unauthorized", {}, None
            )

        with self.gh(), mock.patch.object(handoff_setup_ui, "_copilot_urlopen", refuse):
            state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertEqual([], state["model_options"]["copilot"])
        self.assertIn("401", state["model_discovery"]["copilot"])
        self.assertIn("gh auth status", state["model_discovery"]["copilot"])

        def unreachable(*args, **kwargs):
            raise OSError("no route to host")

        with self.gh(), mock.patch.object(handoff_setup_ui, "_copilot_urlopen", unreachable):
            state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertIn("network", state["model_discovery"]["copilot"])

        with self.gh(), mock.patch.object(
            handoff_setup_ui, "_copilot_urlopen", lambda *a, **k: io.BytesIO(b"not json")
        ):
            state = handoff_setup_ui.build_state(self.repo, self.env)
        self.assertIn("unreadable", state["model_discovery"]["copilot"])

    def test_a_gh_that_fails_or_says_nothing_yields_no_bearer(self):
        for body in (
            "#!/bin/sh\nexit 1\n",
            "#!/bin/sh\nprintf ''\nexit 0\n",
            "#!/bin/sh\nprintf '   \\n'\nexit 0\n",
        ):
            with self.subTest(body=body), self.gh(body):
                self.assertIsNone(handoff_setup_ui._github_token(self.env))

    def test_one_malformed_entry_costs_that_entry_and_not_the_page(self):
        # build_state runs during controller construction, so an exception here
        # would take Claude and Codex down with Copilot.
        payload = {
            "data": [
                {"id": "sound-model", "model_picker_enabled": True,
                 "capabilities": {"supports": {"reasoning_effort": ["high"]}}},
                {"id": "listy-capabilities", "model_picker_enabled": True,
                 "capabilities": [1]},
                {"id": "stringy-supports", "model_picker_enabled": True,
                 "capabilities": {"supports": "invalid"}},
                {"id": "stringy-picker", "model_picker_enabled": "false"},
                {"id": "stringy-policy", "model_picker_enabled": True,
                 "policy": "disabled",
                 "capabilities": {"supports": {"reasoning_effort": ["high"]}}},
                {"id": "no-usable-effort", "model_picker_enabled": True,
                 "capabilities": {"supports": {"reasoning_effort": ["ultra"]}}},
                "not-even-a-dict",
            ]
        }
        with self.catalogue(payload):
            state = handoff_setup_ui.build_state(self.repo, self.env)
        offered = [option["value"] for option in state["model_options"]["copilot"]]
        # a truthy string is not True, a policy in an unknown shape is not an
        # approval, and reported efforts Handoff cannot pass are not a reason
        # to offer every effort instead
        self.assertEqual(["sound-model"], offered)
        self.assertEqual(
            ["antigravity", "claude", "codex", "copilot", "cursor"], sorted(state["model_options"]))

    def test_the_bearer_never_reaches_the_served_state(self):
        with self.catalogue():
            state = handoff_setup_ui.SetupController(self.repo, self.env).state()
        self.assertNotIn("stub-bearer", json.dumps(state))

    def test_an_unreadable_catalogue_keeps_a_configured_copilot_model(self):
        # Reopening the page offline must not quietly drop a working config.
        with self.catalogue():
            controller = handoff_setup_ui.SetupController(self.repo, self.env)
            payload = self.copilot_payload()
            controller.preview(payload)
            controller.apply(payload)
        with self.unreachable():
            options = self.copilot_options()
        kept = {option["value"]: option for option in options}
        self.assertIn("mai-code-1.1-flash", kept)
        # kept, but not widened: preserving a working config is not permission
        # to configure a pair nothing checked
        self.assertEqual(["medium"], kept["mai-code-1.1-flash"]["efforts"])

    def test_a_model_outside_the_catalogue_is_refused_before_anything_is_written(self):
        with self.catalogue():
            controller = handoff_setup_ui.SetupController(self.repo, self.env)
            with self.assertRaises(handoff_setup_ui.UIError) as refusal:
                controller.preview(self.copilot_payload(model="invented-model"))
        self.assertIn("not in your Copilot model list", str(refusal.exception))
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())
        self.assertEqual([], self.copilot_session_args())

    def test_controller_construction_makes_no_copilot_subprocess_call(self):
        # No session: `--version` is the one call construction may make.
        handoff_setup_ui.SetupController(self.repo, self.env)
        self.assertEqual([], self.copilot_session_args())

    def test_the_page_picks_the_copilot_model_from_a_list(self):
        source = PAGE.read_text(encoding="utf-8")
        self.assertNotIn("TYPED_MODEL_BACKENDS", source)
        self.assertNotIn("'typed'", source)
        # a typed Cursor slug must match the catalogue; no other backend has a text field
        self.assertIn('list="${identity}-models"', source)
        self.assertIn('<datalist', source)
        self.assertIn("values.backend === 'cursor'", source)
        self.assertIn('Not in `cursor-agent models`. Pick a slug from the list.', source)
        self.assertIn("'copilot models':'Read from your Copilot entitlement',", source)
        self.assertIn("copilot:'GitHub Copilot'", source)
        # the CLI check is the tile's, not the picker's: the picker stays backed by the catalogue
        self.assertIn("cliHelp('copilot')", source)
        # an empty list explains itself with the reason the server recorded
        self.assertIn("state.model_discovery[values.backend]", source)

    def test_page_has_review_errors_custom_mode_and_preset_undo(self):
        source = PAGE.read_text(encoding="utf-8")
        for text in ('aria-invalid', 'specMaxRoundsError', 'implementationMaxRoundsError',
                     "'cost','custom'", 'preset replaced your custom settings.', 'id="undoPreset"'):
            self.assertIn(text, source)

    def test_preview_refuses_auto_with_the_engine_message_and_writes_nothing(self):
        with self.catalogue():
            controller = handoff_setup_ui.SetupController(self.repo, self.env)
            result = controller.preview(self.copilot_payload(model="auto"))
        self.assertFalse(result["ok"], result)
        self.assertIn("'auto', which is refused on copilot", result["error"])
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())
        # the refusal is the engine's; the UI process ran no validation itself
        self.assertEqual([], self.copilot_session_args())

    def test_apply_is_blocked_without_a_matching_preview(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        with self.assertRaises(handoff_setup_ui.UIError):
            controller.apply(self.copilot_payload())

    def test_normalize_accepts_the_full_copilot_effort_enum(self):
        for effort in handoff_setup_ui.engine.COPILOT_EFFORTS:
            payload = handoff_setup_ui.normalize_payload(
                self.copilot_payload(effort=effort), repo=self.repo, env=self.env
            )
            self.assertEqual(effort, payload["identities"]["fast_worker"]["effort"])
        with self.assertRaises(handoff_setup_ui.UIError):
            handoff_setup_ui.normalize_payload(
                self.copilot_payload(effort="ultra"), repo=self.repo, env=self.env
            )


CURSOR_UI_FAKE = """#!/bin/sh
printf '%s\\n' "$*" >> "$HANDOFF_TEST_CURSOR_ARGS"
if [ "$1" = "--version" ]; then
  printf '2026.10.01-e373342\\n'
  exit 0
fi
if [ "$1" = "models" ]; then
  if [ -n "${HANDOFF_TEST_CURSOR_MODELS_ERROR:-}" ]; then
    printf '%s\\n' "$HANDOFF_TEST_CURSOR_MODELS_ERROR" >&2
    exit 1
  fi
  printf 'Available models\\n\\nauto - Auto (default)\\ngpt-5.4-mini-low - GPT-5.4 Mini Low\\nclaude-opus-5-5-high - Claude Opus 5.5 1M High\\ncomposer-2.5 - Composer 2.5\\n\\nTip: use --model <id> to switch.\\n'
  exit 0
fi
exit 0
"""

RETAINED_CURSOR_CONFIG = (
    "schema_version = 2\nrevision = 0\n\n"
    "[deep_reasoner]\n"
    'backend = "claude"\nmodel = "opus"\neffort = "high"\n\n'
    "[fast_worker]\n"
    'backend = "cursor"\nmodel = "gpt-5.2-retired"\neffort = "model"\n\n'
    "[arbiter]\n"
    'backend = "codex"\nmodel = "gpt-detected"\neffort = "xhigh"\n'
)


class CursorSetupUITests(SetupUITests):
    """The Cursor model is picked from `cursor-agent models`, read at page load."""

    def setUp(self):
        super().setUp()
        self.cursor_log = self.root / "cursor-ui-args.txt"
        fake = self.bin / "cursor-agent"
        fake.write_text(CURSOR_UI_FAKE, encoding="utf-8")
        fake.chmod(0o755)
        self.env["HANDOFF_TEST_CURSOR_ARGS"] = str(self.cursor_log)

    def cursor_calls(self):
        return self.cursor_log.read_text(encoding="utf-8").splitlines() if self.cursor_log.exists() else []

    def state(self):
        return handoff_setup_ui.build_state(self.repo, self.env)

    def cursor_payload(self, model="gpt-5.4-mini-low", effort="model"):
        return {
            "mode": "custom",
            "identities": {
                "deep_reasoner": {"backend": "claude", "model": "opus", "effort": "high"},
                "fast_worker": {"backend": "cursor", "model": model, "effort": effort},
                "arbiter": {"backend": "codex", "model": "gpt-detected", "effort": "xhigh"},
            },
            "review": {"spec_max_rounds": 1, "implementation_max_rounds": 3},
            "scope": "project",
            "exclude_choice": "track",
            "routing_action": "none",
            "write_agents": False,
            "smoke": False,
        }

    def test_opening_the_wizard_runs_cursor_agent_models_and_nothing_else(self):
        state = self.state()
        # `--version` reads the installed release; `models` reads the catalogue.
        self.assertEqual(["--version", "models"], sorted(self.cursor_calls()))
        # ... plus exactly one model API request, which classifies the slugs.
        self.assertEqual(1, len(self.cursor_api.requests))
        self.assertEqual(handoff_setup_ui.engine.CURSOR_MODELS_URL, self.cursor_api.requests[0].full_url)
        options = state["model_options"]["cursor"]
        # Only the slugs that run without Max Mode: claude-opus-5-5-high needs it, and auto is never offered.
        self.assertEqual(["gpt-5.4-mini-low", "composer-2.5"], [o["value"] for o in options])
        self.assertEqual("GPT-5.4 Mini Low", options[0]["label"])
        self.assertEqual("Composer 2.5 (runs at 200K)", options[1]["label"])
        self.assertNotIn("requires_max_mode", {key for option in options for key in option})
        self.assertEqual({"cursor-agent models"}, {o["source"] for o in options})
        self.assertEqual(["model"], state["efforts_by_backend"]["cursor"])
        self.assertEqual("Read from cursor-agent models", state["model_discovery"]["cursor"])
        self.assertFalse(state["model_discovery_failed"]["cursor"])
        self.assertIn("cursor", state["clis"])
        self.assertEqual("2026.10.01-e373342", state["clis"]["cursor"]["version"])

    def test_the_only_effort_is_model(self):
        options = self.state()["model_options"]
        payload = handoff_setup_ui.normalize_payload(
            self.cursor_payload(), repo=self.repo, env=self.env, model_options=options)
        self.assertEqual("model", payload["identities"]["fast_worker"]["effort"])
        with self.assertRaises(handoff_setup_ui.UIError) as refusal:
            handoff_setup_ui.normalize_payload(
                self.cursor_payload(effort="high"), repo=self.repo, env=self.env,
                model_options=options)
        self.assertIn("allowed values: model", str(refusal.exception))

    def test_a_model_the_catalogue_does_not_offer_is_refused(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        with self.assertRaises(handoff_setup_ui.UIError) as refusal:
            controller.preview(self.cursor_payload(model="gpt-5.4-mini"))
        self.assertIn("not in `cursor-agent models`", str(refusal.exception))
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())

    def test_a_missing_cli_offers_no_model_and_names_the_fix(self):
        (self.bin / "cursor-agent").unlink()
        state = self.state()
        self.assertEqual([], state["model_options"]["cursor"])
        self.assertIn("HANDOFF_CURSOR_BIN", state["model_discovery"]["cursor"])
        self.assertTrue(state["model_discovery_failed"]["cursor"])

    def test_a_logged_out_cli_names_cursor_agent_login(self):
        self.env["HANDOFF_TEST_CURSOR_MODELS_ERROR"] = "Error: Authentication required."
        state = self.state()
        self.assertEqual([], state["model_options"]["cursor"])
        self.assertIn("cursor-agent login", state["model_discovery"]["cursor"])

    def write_retained(self, slug="gpt-5.2-retired"):
        config = self.repo / ".handoff" / "config.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(RETAINED_CURSOR_CONFIG.replace("gpt-5.2-retired", slug), encoding="utf-8")

    def api_down(self):
        self.cursor_api.fail(HTTPError(
            handoff_setup_ui.engine.CURSOR_MODELS_URL, 401, "Unauthorized", {}, io.BytesIO(b"")))

    def test_a_retained_slug_is_kept_marked_and_a_failure_still_shows(self):
        # The API cannot be read, so nothing is known about the slug: today's retention.
        self.write_retained()
        self.api_down()
        kept = {o["value"]: o for o in self.state()["model_options"]["cursor"]}
        self.assertEqual("Not in the current catalogue", kept["gpt-5.2-retired"]["label"])
        self.assertEqual(["model"], kept["gpt-5.2-retired"]["efforts"])
        self.assertNotIn("requires_max_mode", kept["gpt-5.2-retired"])
        self.env["HANDOFF_TEST_CURSOR_MODELS_ERROR"] = "Error: Authentication required."
        state = self.state()
        self.assertEqual(["gpt-5.2-retired"], [o["value"] for o in state["model_options"]["cursor"]])
        self.assertTrue(state["model_discovery_failed"]["cursor"])
        self.assertIn("cursor-agent login", state["model_discovery"]["cursor"])

    def test_an_unreadable_model_api_offers_no_cursor_model_and_shows_why(self):
        for label, failure, fix in (
            ("401", HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b"")), "cursor-agent login"),
            ("500", HTTPError("u", 500, "Server Error", {}, io.BytesIO(b"")), "check your network"),
            ("timeout", TimeoutError("timed out"), "timed out after 10 seconds"),
        ):
            with self.subTest(label):
                self.cursor_api.fail(failure)
                state = self.state()
                self.assertEqual([], state["model_options"]["cursor"])
                self.assertTrue(state["model_discovery_failed"]["cursor"])
                self.assertIn("Cursor's Max Mode flags could not be read", state["model_discovery"]["cursor"])
                self.assertIn(fix, state["model_discovery"]["cursor"])
                self.assertNotIn(cursor_support.TOKEN, json.dumps(state))
        self.env.pop("CURSOR_AUTH_TOKEN")
        # No env token: the keychain has no item (macOS) and HOME holds no auth.json (Linux).
        no_item = subprocess.CompletedProcess([], 44, "", "could not be found")
        with mock.patch.object(handoff_setup_ui.engine, "_cursor_security_run", return_value=no_item):
            state = self.state()
        self.assertEqual([], state["model_options"]["cursor"])
        self.assertIn("no Cursor access token found", state["model_discovery"]["cursor"])

    def test_an_api_with_no_non_max_slug_offers_none_and_says_so(self):
        self.cursor_api.models = [cursor_support.api_model(
            "Claude Opus 5.5", [cursor_support.api_variant("claude-opus-5-5-high")], non_max=False)]
        state = self.state()
        self.assertEqual([], state["model_options"]["cursor"])
        self.assertTrue(state["model_discovery_failed"]["cursor"])
        self.assertIn("no slug that runs without Max Mode", state["model_discovery"]["cursor"])

    def test_a_retained_slug_that_requires_max_mode_is_shown_marked_and_refused(self):
        for slug, reason in (
            ("claude-opus-5-5-high", "Max-only"),
            ("gpt-5.2-retired", "unclassifiable: no variant names it"),
        ):
            with self.subTest(reason):
                self.write_retained(slug)
                state = self.state()
                kept = {o["value"]: o for o in state["model_options"]["cursor"]}
                self.assertEqual(["gpt-5.4-mini-low", "composer-2.5", slug], list(kept))
                self.assertTrue(kept[slug]["requires_max_mode"])
                self.assertEqual("Requires Max Mode", kept[slug]["label"])
                self.assertEqual(["model"], kept[slug]["efforts"])
                self.assertNotIn("requires_max_mode", kept["gpt-5.4-mini-low"])
                self.assertEqual(slug, state["initial_matrix"]["fast_worker"]["model"])
                controller = handoff_setup_ui.SetupController(self.repo, self.env)
                raw = self.cursor_payload(model=slug)
                raw["mode"] = "custom"
                expected = (f"model {slug} for fast_worker requires Cursor Max Mode, and Handoff runs cursor "
                            "jobs with Max Mode off; pick a model the list offers")
                for action in (
                    lambda: handoff_setup_ui.normalize_payload(
                        raw, repo=self.repo, env=self.env, model_options=state["model_options"]),
                    lambda: controller.preview(raw),
                    lambda: controller.apply(raw),
                ):
                    with self.assertRaises(handoff_setup_ui.UIError) as refusal:
                        action()
                    self.assertEqual(expected, str(refusal.exception))
                self.assertEqual(RETAINED_CURSOR_CONFIG.replace("gpt-5.2-retired", slug),
                                 (self.repo / ".handoff" / "config.toml").read_text(encoding="utf-8"))

    def test_a_retained_slug_the_api_classifies_as_runnable_is_kept_as_before_and_accepted(self):
        self.cursor_api.models.append(cursor_support.api_model(
            "GPT-5.2", [cursor_support.api_variant("gpt-5.2-retired")]))
        self.write_retained()
        state = self.state()
        kept = {o["value"]: o for o in state["model_options"]["cursor"]}
        self.assertEqual("Not in the current catalogue", kept["gpt-5.2-retired"]["label"])
        self.assertNotIn("requires_max_mode", kept["gpt-5.2-retired"])
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        raw = self.cursor_payload(model="gpt-5.2-retired")
        self.assertTrue(controller.preview(raw)["ok"])

    def test_a_retained_slug_unclassified_because_the_api_was_down_still_passes_preview(self):
        self.write_retained("claude-opus-5-5-high")
        self.api_down()
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        self.assertNotIn(
            "requires_max_mode", {k for o in controller.state()["model_options"]["cursor"] for k in o})
        raw = self.cursor_payload(model="claude-opus-5-5-high")
        result = controller.preview(raw)
        self.assertTrue(result["ok"], result)

    def test_the_page_does_not_treat_a_max_mode_slug_as_ready_or_valid(self):
        source = PAGE.read_text(encoding="utf-8")
        self.assertIn(
            "return !!option && !option.requires_max_mode;", source)
        # Readiness, the field's validity and the default model on a backend change all go
        # through the same check, so a retained Max-only slug can never enable Preview.
        self.assertIn("|| cursorSlugUsable(values.model));", source)
        self.assertIn("&& !cursorSlugUsable(matrix[identity].model);", source)
        self.assertIn("option.value === matrix[identity].model && option.requires_max_mode", source)
        self.assertIn("Requires Max Mode, which Handoff runs cursor jobs without.", source)
        self.assertIn("options.filter(option => !option.requires_max_mode)", source)
        self.assertIn("that run without Max Mode", source)

    def test_the_page_wires_the_cursor_backend(self):
        source = PAGE.read_text(encoding="utf-8")
        self.assertIn("cursor:'Cursor'", source)
        self.assertIn("'cursor-agent models':'Read from cursor-agent models',", source)
        self.assertIn("model:'From model'", source)
        # The discovery failure shows beside a retained slug, not only on an
        # empty list, and survives a model change.
        self.assertIn("state.model_discovery_failed[backend]", source)
        self.assertIn(".textContent = sourceText(", source)
        # The effort field is locked on cursor.
        self.assertIn("values.backend !== 'cursor'", source)
        # That line also matches the readiness check, so the lock itself is pinned through the
        # set both cursor and antigravity belong to.
        self.assertIn("const MODEL_EFFORT_BACKENDS = ['cursor','antigravity'];", source)
        self.assertIn("MODEL_EFFORT_BACKENDS.includes(values.backend)", source)


AGY_UI_FAKE = """#!/bin/sh
printf '%s\\n' "$*" >> "$HANDOFF_TEST_AGY_ARGS"
if [ "$1" = "--version" ]; then
  printf '1.3.5\\n'
  exit 0
fi
if [ "$1" = "--help" ]; then
  printf '  --conversation                  Resume a previous conversation by ID\\n' >&2
  printf '  --dangerously-skip-permissions  Auto-approve all tool permission requests\\n' >&2
  exit 0
fi
if [ "$1" = "--output-format" ] && [ "$2" = "json" ] && [ "$3" = "models" ]; then
  printf 'Fetching available models...\\n' >&2
  if [ -n "${HANDOFF_TEST_AGY_MODELS_ERROR:-}" ]; then
    printf '%s\\n' "$HANDOFF_TEST_AGY_MODELS_ERROR" >&2
    exit 1
  fi
  if [ -n "${HANDOFF_TEST_AGY_MODELS_STDOUT:-}" ]; then
    printf '%s\\n' "$HANDOFF_TEST_AGY_MODELS_STDOUT"
    exit 0
  fi
  printf '%s\\n' '{"status":"SUCCESS","command":{"name":"models","data":{"models":[{"id":"gemini-3.8-flash-low","label":"Gemini 3.8 Flash (Low)"},{"id":"claude-sonnet-4-6","label":"Claude Sonnet 4.6 (Thinking)"}]}}}'
  exit 0
fi
exit 0
"""

# An IDE launcher linked as `agy`: it answers --help without agy's two flags.
AGY_UI_LAUNCHER = """#!/bin/sh
printf '%s\\n' "$*" >> "$HANDOFF_TEST_AGY_DECOY_ARGS"
if [ "$1" = "--help" ]; then
  printf 'Usage: antigravity [options] [paths...]\\n'
fi
exit 0
"""

RETAINED_ANTIGRAVITY_CONFIG = (
    "schema_version = 2\nrevision = 0\n\n"
    "[deep_reasoner]\n"
    'backend = "claude"\nmodel = "opus"\neffort = "high"\n\n'
    "[fast_worker]\n"
    'backend = "antigravity"\nmodel = "gemini-3.5-retired"\neffort = "model"\n\n'
    "[arbiter]\n"
    'backend = "codex"\nmodel = "gpt-detected"\neffort = "xhigh"\n'
)


class AntigravitySetupUITests(unittest.TestCase):
    """The Antigravity model is picked from `agy --output-format json models`, read at page load."""

    def setUp(self):
        # The same sandbox as SetupUITests, without re-running its tests.
        SetupUITests.setUp(self)
        self.agy_log = self.root / "agy-ui-args.txt"
        self.decoy_log = self.root / "agy-decoy-args.txt"
        self.install("agy", AGY_UI_FAKE)
        self.env["HANDOFF_TEST_AGY_ARGS"] = str(self.agy_log)
        self.env["HANDOFF_TEST_AGY_DECOY_ARGS"] = str(self.decoy_log)

    def install(self, name, script):
        path = self.bin / name
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path

    def agy_calls(self):
        return self.agy_log.read_text(encoding="utf-8").splitlines() if self.agy_log.exists() else []

    def state(self):
        return handoff_setup_ui.build_state(self.repo, self.env)

    def antigravity_payload(self, model="gemini-3.8-flash-low", effort="model"):
        return {
            "mode": "custom",
            "identities": {
                "deep_reasoner": {"backend": "claude", "model": "opus", "effort": "high"},
                "fast_worker": {"backend": "antigravity", "model": model, "effort": effort},
                "arbiter": {"backend": "codex", "model": "gpt-detected", "effort": "xhigh"},
            },
            "review": {"spec_max_rounds": 1, "implementation_max_rounds": 3},
            "scope": "project",
            "exclude_choice": "track",
            "routing_action": "none",
            "write_agents": False,
            "smoke": False,
        }

    def test_opening_the_wizard_runs_version_help_and_the_catalogue_once_each(self):
        self.state()
        # `--help` is the identity check, run once and not again for the catalogue read.
        self.assertEqual(
            ["--help", "--output-format json models", "--version"], sorted(self.agy_calls()))

    def test_the_catalogue_becomes_the_model_options_and_the_tile_probe(self):
        state = self.state()
        options = state["model_options"]["antigravity"]
        self.assertEqual(["gemini-3.8-flash-low", "claude-sonnet-4-6"], [o["value"] for o in options])
        self.assertEqual(
            ["Gemini 3.8 Flash (Low)", "Claude Sonnet 4.6 (Thinking)"], [o["label"] for o in options])
        self.assertEqual({"agy models"}, {o["source"] for o in options})
        self.assertEqual([["model"]] * 2, [o["efforts"] for o in options])
        self.assertEqual(["model"], state["efforts_by_backend"]["antigravity"])
        self.assertEqual("Read from agy models", state["model_discovery"]["antigravity"])
        self.assertFalse(state["model_discovery_failed"]["antigravity"])
        entry = state["clis"]["antigravity"]
        self.assertEqual({"available", "path", "version", "source"}, set(entry))
        self.assertTrue(entry["available"])
        self.assertEqual(str(self.bin / "agy"), entry["path"])
        self.assertEqual("1.3.5", entry["version"])
        self.assertEqual("PATH", entry["source"])

    def test_the_tile_has_no_release_lookup(self):
        asked = []
        with mock.patch.object(
                handoff_setup_ui, "_latest_version", side_effect=lambda name: asked.append(name)):
            state = self.state()
        self.assertEqual(["codex", "copilot", "cursor"], sorted(asked))
        self.assertNotIn("antigravity", handoff_setup_ui.CLI_RELEASES)
        self.assertNotIn("status", state["clis"]["antigravity"])
        self.assertNotIn("latest", state["clis"]["antigravity"])

    def test_a_configured_override_is_the_source_of_the_tile(self):
        self.env["HANDOFF_ANTIGRAVITY_BIN"] = str(self.bin / "agy")
        entry = self.state()["clis"]["antigravity"]
        self.assertEqual("HANDOFF_ANTIGRAVITY_BIN", entry["source"])
        self.assertTrue(entry["available"])

    def test_the_only_effort_is_model(self):
        options = self.state()["model_options"]
        payload = handoff_setup_ui.normalize_payload(
            self.antigravity_payload(), repo=self.repo, env=self.env, model_options=options)
        self.assertEqual("antigravity", payload["identities"]["fast_worker"]["backend"])
        self.assertEqual("model", payload["identities"]["fast_worker"]["effort"])
        with self.assertRaises(handoff_setup_ui.UIError) as refusal:
            handoff_setup_ui.normalize_payload(
                self.antigravity_payload(effort="high"), repo=self.repo, env=self.env,
                model_options=options)
        self.assertIn("allowed values: model", str(refusal.exception))

    def test_a_model_the_catalogue_does_not_offer_is_refused(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        with self.assertRaises(handoff_setup_ui.UIError) as refusal:
            controller.preview(self.antigravity_payload(model="gemini-3.8-flash"))
        self.assertIn("not in `agy models`", str(refusal.exception))
        self.assertFalse((self.repo / ".handoff" / "config.toml").exists())

    def test_a_missing_cli_offers_no_model_and_names_the_fix(self):
        (self.bin / "agy").unlink()
        state = self.state()
        self.assertEqual([], state["model_options"]["antigravity"])
        self.assertIn("HANDOFF_ANTIGRAVITY_BIN", state["model_discovery"]["antigravity"])
        self.assertTrue(state["model_discovery_failed"]["antigravity"])
        entry = state["clis"]["antigravity"]
        self.assertFalse(entry["available"])
        self.assertIsNone(entry["path"])
        self.assertEqual("PATH", entry["source"])

    def test_an_override_that_points_at_nothing_names_its_variable(self):
        self.env["HANDOFF_ANTIGRAVITY_BIN"] = str(self.bin / "no-such-agy")
        state = self.state()
        self.assertEqual("HANDOFF_ANTIGRAVITY_BIN", state["clis"]["antigravity"]["source"])
        self.assertFalse(state["clis"]["antigravity"]["available"])
        self.assertEqual([], state["model_options"]["antigravity"])
        # the catalogue is never asked of a binary that was refused
        self.assertEqual([], self.agy_calls())

    def test_an_ide_launcher_named_agy_is_not_the_cli_and_is_never_asked_for_models(self):
        self.install("agy", AGY_UI_LAUNCHER)
        state = self.state()
        self.assertEqual([], state["model_options"]["antigravity"])
        self.assertIn("HANDOFF_ANTIGRAVITY_BIN", state["model_discovery"]["antigravity"])
        self.assertTrue(state["model_discovery_failed"]["antigravity"])
        self.assertFalse(state["clis"]["antigravity"]["available"])
        self.assertEqual(["--help"], self.decoy_log.read_text(encoding="utf-8").splitlines())

    def test_a_failing_catalogue_shows_the_fix_and_offers_nothing(self):
        self.env["HANDOFF_TEST_AGY_MODELS_ERROR"] = "error: not signed in"
        state = self.state()
        self.assertEqual([], state["model_options"]["antigravity"])
        self.assertIn("error: not signed in", state["model_discovery"]["antigravity"])
        self.assertIn("running `agy`", state["model_discovery"]["antigravity"])
        # agy's progress line is not part of the error the tile shows
        self.assertNotIn("Fetching available models", state["model_discovery"]["antigravity"])
        self.assertTrue(state["model_discovery_failed"]["antigravity"])
        # the CLI itself was found, so its tile is not read as missing
        self.assertTrue(state["clis"]["antigravity"]["available"])

    def test_a_catalogue_that_is_not_json_is_an_error_and_not_an_empty_list(self):
        self.env["HANDOFF_TEST_AGY_MODELS_STDOUT"] = "gemini-3.8-flash-low - Gemini"
        state = self.state()
        self.assertEqual([], state["model_options"]["antigravity"])
        self.assertIn("something other than JSON", state["model_discovery"]["antigravity"])
        self.assertTrue(state["model_discovery_failed"]["antigravity"])

    def test_a_retained_id_is_kept_marked_and_a_failure_still_shows(self):
        config = self.repo / ".handoff" / "config.toml"
        config.parent.mkdir()
        config.write_text(RETAINED_ANTIGRAVITY_CONFIG, encoding="utf-8")
        kept = {o["value"]: o for o in self.state()["model_options"]["antigravity"]}
        self.assertEqual("Not in `agy models`", kept["gemini-3.5-retired"]["label"])
        self.assertEqual(["model"], kept["gemini-3.5-retired"]["efforts"])
        self.assertIn("gemini-3.8-flash-low", kept)
        self.env["HANDOFF_TEST_AGY_MODELS_ERROR"] = "error: not signed in"
        state = self.state()
        self.assertEqual(
            ["gemini-3.5-retired"], [o["value"] for o in state["model_options"]["antigravity"]])
        self.assertTrue(state["model_discovery_failed"]["antigravity"])
        self.assertIn("running `agy`", state["model_discovery"]["antigravity"])

    def test_the_page_wires_the_antigravity_backend(self):
        source = PAGE.read_text(encoding="utf-8")
        self.assertIn("antigravity:'Antigravity'", source)
        self.assertIn("BACKEND_LABELS_ORDER = ['claude','codex','copilot','cursor','antigravity']", source)
        self.assertIn("backendIcon('antigravity') + 'Antigravity'", source)
        self.assertIn("antigravity: 'M21.751 22.607", source)
        self.assertIn("'agy models':'Read from agy models',", source)
        self.assertIn("antigravity:'agy models'", source)
        self.assertIn("const MODEL_EFFORT_BACKENDS = ['cursor','antigravity'];", source)
        self.assertIn("model:'From model'", source)
        self.assertIn("Antigravity skips permission checks either way", source)
        self.assertIn("identities run'} on Antigravity", source)
        self.assertIn("Antigravity models from <code>agy models</code>", source)
        # six tiles: six columns wide, three on a middle width, so none sits alone
        self.assertIn("grid-template-columns:repeat(6,minmax(0,1fr))", source)
        self.assertIn("@media (min-width:781px) and (max-width:1180px)", source)
        # a missing Antigravity CLI has no status field, so the tile reads `available`
        self.assertIn("!state.clis[name].available", source)


def probe(version, available=True):
    return {"available": available, "path": "/x/cli" if available else None,
            "version": version, "source": "PATH"}


class CliStatusTests(unittest.TestCase):
    """_version_tuple and _cli_status: the comparison behind UPDATE."""

    def test_the_spec_examples_hold(self):
        for installed, latest, expected in (
            ("codex-cli 0.147.0", "0.162.1", "outdated"),
            ("GitHub Copilot CLI 1.0.83.", "1.0.83", "current"),
            ("2026.10.01-e373342", "2026.10.01-aaaaaaa", "current"),
            ("2026.10.01-e373342", "2026.10.02-bbbbbbb", "outdated"),
            ("1.2", "1.2.0", "current"),
            ("1.2.0", "1.2", "current"),
            ("0.163.0-alpha.1", "0.162.1", "current"),
            ("Found, version unreadable", "0.162.1", "unknown"),
            ("codex-cli 0.147.0", None, "unknown"),
            ("codex-cli 0.147.0", "latest", "unknown"),
        ):
            with self.subTest(installed=installed, latest=latest):
                self.assertEqual(expected, handoff_setup_ui._cli_status(probe(installed), latest))

    def test_versions_compare_as_numbers_not_text(self):
        self.assertEqual("current", handoff_setup_ui._cli_status(probe("1.10.0"), "1.9.0"))
        self.assertEqual("outdated", handoff_setup_ui._cli_status(probe("1.9.0"), "1.10.0"))
        self.assertEqual("outdated", handoff_setup_ui._cli_status(probe("1.2"), "1.2.1"))

    def test_a_missing_cli_is_missing_whatever_the_latest_says(self):
        for latest in ("9.9.9", None):
            self.assertEqual("missing", handoff_setup_ui._cli_status(probe(None, available=False), latest))

    def test_version_tuple_takes_the_first_dotted_number(self):
        self.assertEqual((0, 147, 0), handoff_setup_ui._version_tuple("codex-cli 0.147.0"))
        self.assertEqual((1, 0, 83), handoff_setup_ui._version_tuple("GitHub Copilot CLI 1.0.83."))
        self.assertEqual((2026, 10, 1), handoff_setup_ui._version_tuple("2026.10.01-e373342"))
        self.assertEqual((1, 2), handoff_setup_ui._version_tuple("v 1.2 then 3.4.5"))
        for text in ("Found, version unreadable", "7", "", None, 3):
            self.assertIsNone(handoff_setup_ui._version_tuple(text), text)


class LatestVersionTests(unittest.TestCase):
    """_latest_version reads fixed endpoints, anonymously, and never raises."""

    def fetch(self, backend, body=b"", error=None):
        seen = []

        class Response(io.BytesIO):
            reads = []

            def read(self, size=-1):
                self.reads.append(size)
                return super().read(size)

        response = Response(body)

        def fake(request, timeout=None):
            seen.append((request, timeout))
            if error is not None:
                raise error
            return response

        def no_bearer(*args, **kwargs):
            raise AssertionError("a release lookup must never look for or use the Copilot bearer")

        with mock.patch.object(handoff_setup_ui, "_release_urlopen", fake), \
                mock.patch.object(handoff_setup_ui, "_copilot_urlopen", no_bearer), \
                mock.patch.object(handoff_setup_ui, "_github_token", no_bearer):
            result = handoff_setup_ui._latest_version(backend)
        return result, seen, response.reads

    def test_npm_json_yields_the_version(self):
        for backend in ("codex", "copilot"):
            with self.subTest(backend=backend):
                body = json.dumps({"name": "x", "version": "1.2.3", "dist": {}}).encode()
                result, seen, reads = self.fetch(backend, body)
                self.assertEqual("1.2.3", result)
                (request, timeout), = seen
                self.assertEqual(handoff_setup_ui.CLI_RELEASES[backend]["latest_url"], request.full_url)
                self.assertEqual(3, timeout)
                self.assertFalse(request.has_header("Authorization"))
                self.assertEqual("handoff-setup", request.get_header("User-agent"))
                self.assertEqual([1_000_000], reads)

    def test_a_reply_without_a_usable_version_is_none(self):
        for body in (
            b'{"name": "x"}',
            b'{"version": 3}',
            b'{"version": "latest"}',
            b'{"version": null}',
            b'["version"]',
            b'"version"',
            b"not json at all",
            b"<html>502</html>",
            b"\xff\xfe\x00",
            b"",
        ):
            with self.subTest(body=body):
                self.assertIsNone(self.fetch("codex", body)[0])

    def test_every_failure_to_fetch_is_none_and_the_error_is_closed(self):
        fp = io.BytesIO(b"gone")
        http_error = handoff_setup_ui.HTTPError("https://example.invalid", 503, "Unavailable", {}, fp)
        for error in (
            http_error,
            URLError("no route"),
            OSError("reset"),
            TimeoutError("slow"),
            HTTPException("bad status line"),
        ):
            for backend in ("codex", "cursor"):
                with self.subTest(error=repr(error), backend=backend):
                    self.assertIsNone(self.fetch(backend, error=error)[0])
        self.assertTrue(fp.closed)

    def test_cursor_script_naming_one_build_yields_that_build(self):
        script = (
            b"#!/bin/bash\nVERSION=x\n"
            b'URL="https://downloads.cursor.com/lab/2026.10.01-e373342/${OS}/${ARCH}/agent-cli-package.tar.gz"\n'
            b'echo "fetching https://downloads.cursor.com/lab/2026.10.01-e373342/darwin/arm64/x.tar.gz"\n'
            b"# https://example.com/lab/1.1.1/ is another host and does not count\n"
        )
        result, seen, reads = self.fetch("cursor", script)
        self.assertEqual("2026.10.01-e373342", result)
        (request, timeout), = seen
        self.assertEqual("https://cursor.com/install", request.full_url)
        self.assertFalse(request.has_header("Authorization"))
        self.assertEqual("handoff-setup", request.get_header("User-agent"))
        self.assertEqual(3, timeout)
        self.assertEqual([1_000_000], reads)

    def test_cursor_script_without_exactly_one_build_is_none(self):
        two = (b"https://downloads.cursor.com/lab/2026.10.01-e373342/a\n"
               b"https://downloads.cursor.com/lab/2026.10.02-bbbbbbb/b\n")
        for label, body in (
            ("two distinct builds", two),
            ("no match", b"#!/bin/bash\necho nothing to see\n"),
            ("empty", b""),
            ("builds only under another path", b"https://downloads.cursor.com/stable/2026.10.01/x\n"),
            ("not utf-8", b"\xff\xfe https://downloads.cursor.com/lab/1.0/x"),
        ):
            with self.subTest(label):
                self.assertIsNone(self.fetch("cursor", body)[0])

    def test_the_commands_and_links_are_fixed_text(self):
        releases = handoff_setup_ui.CLI_RELEASES
        self.assertEqual(["codex", "copilot", "cursor"], sorted(releases))
        self.assertEqual(
            {
                "codex": ("Codex", "https://registry.npmjs.org/@openai/codex/latest",
                          "npm install -g @openai/codex", "codex update",
                          "https://developers.openai.com/codex/cli"),
                "copilot": ("GitHub Copilot", "https://registry.npmjs.org/@github/copilot/latest",
                            "npm install -g @github/copilot", "copilot update",
                            "https://docs.github.com/en/copilot/how-tos/set-up/install-copilot-cli"),
                "cursor": ("Cursor", "https://cursor.com/install",
                           "curl https://cursor.com/install -fsS | bash", "cursor-agent update",
                           "https://cursor.com/docs/cli/installation"),
            },
            {name: tuple(entry[field] for field in ("label", "latest_url", "install", "update", "docs"))
             for name, entry in releases.items()},
        )


class CliInstallStatusTests(unittest.TestCase):
    """build_state reports whether each backend CLI is installed and current."""

    def setUp(self):
        # The same sandbox as SetupUITests, without re-running its tests.
        SetupUITests.setUp(self)
        self.copilot_log = self.root / "copilot-ui-args.txt"
        self.cursor_log = self.root / "cursor-ui-args.txt"
        self.env["HANDOFF_TEST_COPILOT_ARGS"] = str(self.copilot_log)
        self.env["HANDOFF_TEST_CURSOR_ARGS"] = str(self.cursor_log)

    def install(self, name, script):
        path = self.bin / name
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path

    def install_all(self):
        self.install("copilot", COPILOT_FAKE)
        self.install("cursor-agent", CURSOR_UI_FAKE)

    def state(self, latest=None):
        """build_state with chosen release versions; a backend not named has none."""

        latest = latest or {}
        with mock.patch.object(handoff_setup_ui, "_latest_version", side_effect=latest.get):
            return handoff_setup_ui.build_state(self.repo, self.env)

    def test_clis_carry_status_latest_and_the_fixed_commands(self):
        self.install_all()
        state = self.state({"codex": "8.8", "copilot": "1.0.83", "cursor": "2026.10.01-aaaaaaa"})
        self.assertEqual(
            {"available", "path", "version", "source"}, set(state["clis"]["claude"]))
        for name in ("codex", "copilot", "cursor"):
            with self.subTest(name=name):
                entry = state["clis"][name]
                for field in ("status", "latest", "install", "update", "docs", "label", "available", "version"):
                    self.assertIn(field, entry)
                for field in ("install", "update", "docs", "label"):
                    self.assertEqual(handoff_setup_ui.CLI_RELEASES[name][field], entry[field])
                self.assertEqual("current", entry["status"])
        self.assertEqual("codex-cli 8.8", state["clis"]["codex"]["version"])
        self.assertEqual("GitHub Copilot CLI 1.0.83.", state["clis"]["copilot"]["version"])
        self.assertEqual("2026.10.01-e373342", state["clis"]["cursor"]["version"])

    def test_a_newer_codex_release_makes_codex_outdated(self):
        self.install_all()
        state = self.state({"codex": "9.0.0", "copilot": "1.0.83", "cursor": "2026.10.01-e373342"})
        self.assertEqual("outdated", state["clis"]["codex"]["status"])
        self.assertEqual("9.0.0", state["clis"]["codex"]["latest"])
        self.assertEqual("current", state["clis"]["copilot"]["status"])

    def test_an_unanswered_lookup_is_unknown_and_leaves_the_others_computed(self):
        self.install_all()
        state = self.state({"codex": "9.0.0", "copilot": "1.0.84", "cursor": None})
        self.assertEqual("outdated", state["clis"]["codex"]["status"])
        self.assertEqual("outdated", state["clis"]["copilot"]["status"])
        self.assertEqual("unknown", state["clis"]["cursor"]["status"])
        self.assertIsNone(state["clis"]["cursor"]["latest"])
        # no lookup answered at all: installed CLIs are unknown, none is called current
        state = self.state()
        self.assertEqual({"unknown"}, {state["clis"][n]["status"] for n in ("codex", "copilot", "cursor")})

    def test_a_cli_that_is_not_installed_is_missing(self):
        self.install("cursor-agent", CURSOR_UI_FAKE)
        state = self.state({"codex": "9.0.0", "copilot": "9.0.0", "cursor": "2026.10.02-bbbbbbb"})
        copilot = state["clis"]["copilot"]
        self.assertEqual("missing", copilot["status"])
        self.assertFalse(copilot["available"])
        self.assertIsNone(copilot["path"])
        self.assertEqual("PATH", copilot["source"])
        self.assertEqual("9.0.0", copilot["latest"])
        self.assertEqual("outdated", state["clis"]["cursor"]["status"])

    def test_an_override_that_points_at_nothing_says_which_variable(self):
        self.install_all()
        self.env["HANDOFF_COPILOT_BIN"] = str(self.bin / "no-such-copilot")
        self.env["HANDOFF_CURSOR_BIN"] = str(self.bin / "no-such-cursor")
        state = self.state()
        for name, variable in (("copilot", "HANDOFF_COPILOT_BIN"), ("cursor", "HANDOFF_CURSOR_BIN")):
            with self.subTest(name=name):
                self.assertEqual("missing", state["clis"][name]["status"])
                self.assertEqual(variable, state["clis"][name]["source"])
        # a set override that works is the source and is the binary probed
        self.env["HANDOFF_COPILOT_BIN"] = str(self.bin / "copilot")
        state = self.state()
        self.assertEqual("HANDOFF_COPILOT_BIN", state["clis"]["copilot"]["source"])
        self.assertEqual(str(self.bin / "copilot"), state["clis"]["copilot"]["path"])

    def test_a_cli_that_prints_nothing_for_version_is_found_but_unknown(self):
        silent = "#!/bin/sh\nexit 0\n"
        for name, variable in (("codex", "HANDOFF_CODEX_BIN"), ("cursor-agent", "HANDOFF_CURSOR_BIN")):
            with self.subTest(name=name):
                path = self.install(f"silent-{name}", silent)
                self.env[variable] = str(path)
                controller = handoff_setup_ui.SetupController(self.repo, self.env)
                with mock.patch.object(handoff_setup_ui, "_latest_version", return_value="9.9.9"):
                    state = handoff_setup_ui.build_state(self.repo, self.env)
                self.assertEqual(
                    {"claude", "codex", "copilot", "cursor", "antigravity"},
                    set(controller.state()["clis"]))
                entry = state["clis"]["cursor" if name == "cursor-agent" else name]
                self.assertTrue(entry["available"])
                self.assertEqual("Found, version unreadable", entry["version"])
                self.assertEqual("unknown", entry["status"])

    def test_binary_version_takes_the_first_line_and_survives_blank_output(self):
        for body, expected in (
            ("printf 'tool 1.2.3\\nmore\\n'", "tool 1.2.3"),
            ("printf 'tool 4.5.6\\n' >&2", "tool 4.5.6"),
            ("printf ''", "Found, version unreadable"),
            ("printf '\\n  \\n' >&2", "Found, version unreadable"),
        ):
            with self.subTest(body=body):
                path = self.install("probe", f"#!/bin/sh\n{body}\n")
                result = handoff_setup_ui._binary_version(str(path), self.env, "PATH")
                self.assertEqual(expected, result["version"])
                self.assertTrue(result["available"])

    def test_release_lookups_start_before_the_probes_and_are_collected_after(self):
        self.install_all()
        started, probes_done = threading.Event(), threading.Event()
        waits = {"started": [], "collected_after_probes": []}

        def lookup(backend):
            started.set()
            waits["collected_after_probes"].append(probes_done.wait(5))
            return None

        real_probe = handoff_setup_ui._binary_version
        real_cursor_options = handoff_setup_ui._cursor_model_options

        def first_probe_waits_for_a_lookup(path, env, source):
            if not waits["started"]:
                waits["started"].append(started.wait(2))
            return real_probe(path, env, source)

        def last_step(env):
            probes_done.set()
            return real_cursor_options(env)

        with mock.patch.object(handoff_setup_ui, "_latest_version", side_effect=lookup), \
                mock.patch.object(handoff_setup_ui, "_binary_version", side_effect=first_probe_waits_for_a_lookup), \
                mock.patch.object(handoff_setup_ui, "_cursor_model_options", side_effect=last_step):
            handoff_setup_ui.build_state(self.repo, self.env)
        self.assertEqual([True], waits["started"])
        self.assertEqual([True, True, True], waits["collected_after_probes"])


class CliHelpPageTests(unittest.TestCase):
    """The page contract for the install/update popover, read from the source."""

    @classmethod
    def setUpClass(cls):
        cls.source = PAGE.read_text(encoding="utf-8")

    def test_the_popover_is_native_and_its_link_is_safe(self):
        for text in (
            "popovertarget", "popover>", 'popovertargetaction="hide"',
            'target="_blank" rel="noopener noreferrer"',
            "How to install", "How to update", "Then start the wizard again.",
            "Not found on this machine.", "Official install guide",
            "cliHelp('codex')", "cliHelp('copilot')", "cliHelp('cursor')",
        ):
            with self.subTest(text=text):
                self.assertIn(text, self.source)

    def test_the_error_fallback_still_renders_through_detect_item(self):
        self.assertIn(
            "detectItem('Environment read failed', 'FAILED', 'bad', error.message, ' failed')",
            self.source,
        )

    def test_the_old_tile_rules_are_gone(self):
        self.assertNotIn("CLI checked at smoke", self.source)
        self.assertNotIn(".detect .pill { justify-self:end; }", self.source)
        self.assertIn(".detect .status-line { justify-self:end;", self.source)
        self.assertIn('<div class="status-line"><span class="pill ${tone}">', self.source)
        # three tiles can show the same trigger text, so each names its CLI
        self.assertIn("aria-label=\"${outdated ? 'How to update' : 'How to install'} ${esc(cli.label)}\"", self.source)

    def test_every_value_in_the_help_markup_goes_through_esc(self):
        start = self.source.index("function cliHelp(name)")
        body = self.source[start:self.source.index("async function load()", start)]
        allowed = {
            "id", "facts", "override",
            "outdated ? 'How to update' : 'How to install'",
            "outdated ? 'Update' : 'Install'",
        }
        for expression in re.findall(r"\$\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", body):
            with self.subTest(expression=expression):
                self.assertTrue(
                    expression in allowed or re.fullmatch(r"esc\([^()]*(?:\([^()]*\)[^()]*)*\)", expression),
                    expression,
                )

    def test_a_closed_popover_stays_closed(self):
        # a display of our own on .cli-help would override the UA's [popover]:not(:popover-open)
        rule = re.search(r"\n\s*\.cli-help \{([^}]*)\}", self.source)
        self.assertIsNotNone(rule)
        self.assertNotIn("display", rule.group(1))
        self.assertIn("max-width:min(28rem, calc(100vw - 32px))", rule.group(1))


RETIRED_SPECIFIER = (
    'backend = "codex"\nmodel = "gpt-spec"\neffort = "xhigh"\npermission_mode = "allow-all"\n'
)
RETIRED_VERIFIER = 'backend = "claude"\nmodel = "sonnet"\neffort = "high"\n'


def v312_config(sections: str = "", legacy: bool = False) -> str:
    prefix = "hosts.claude_code.identities." if legacy else ""
    return (
        "schema_version = 2\nrevision = 3\n\n"
        f'[{prefix}deep_reasoner]\nbackend = "claude"\nmodel = "opus"\neffort = "high"\n\n'
        f'[{prefix}fast_worker]\nbackend = "codex"\nmodel = "gpt-detected"\neffort = "medium"\n\n'
        f'[{prefix}arbiter]\nbackend = "codex"\nmodel = "gpt-detected"\neffort = "xhigh"\n\n'
        + sections
        + "[review]\nspec_max_rounds = 1\nimplementation_max_rounds = 3\n"
    )


class RetiredSectionSetupUITests(unittest.TestCase):
    """The page opens on a v3.12 project and keeps what the config already has.

    Reuses SetupUITests' fixture without re-running its tests.
    """

    def setUp(self):
        SetupUITests.setUp(self)
        fake = self.bin / "cursor-agent"
        fake.write_text(CURSOR_UI_FAKE, encoding="utf-8")
        fake.chmod(0o755)
        self.env["HANDOFF_TEST_CURSOR_ARGS"] = str(self.root / "cursor-ui-args.txt")

    payload = SetupUITests.payload

    def write_config(self, text: str) -> Path:
        path = self.repo / ".handoff" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
        return path

    def state(self):
        return handoff_setup_ui.build_state(self.repo, self.env)

    def served_payload(self, controller):
        """What the page would submit for the state it was just served."""

        state = controller.state()
        present = state["optional_present"]
        return {
            "mode": "custom",
            "identities": {
                identity: {
                    field: state["initial_matrix"][identity][field]
                    for field in ("backend", "model", "effort", "permission_mode")
                }
                for identity in [*state["core_identities"], *present]
            },
            "with_e2e": "e2e_tester" in present,
            "with_operator": "operator" in present,
            "review": dict(state["initial_review"]),
            "scope": "project",
            "exclude_choice": "track",
            "routing_action": "none",
            "write_agents": False,
            "smoke": False,
        }

    def test_a_retired_file_pre_checks_e2e_and_fills_e2e_tester_from_the_specifier(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.write_config(v312_config(
                    f"[{'hosts.claude_code.identities.' if legacy else ''}e2e_specifier]\n{RETIRED_SPECIFIER}\n"
                    f"[{'hosts.claude_code.identities.' if legacy else ''}e2e_verifier]\n{RETIRED_VERIFIER}\n",
                    legacy,
                ))
                state = self.state()
                self.assertEqual(["e2e_tester"], state["optional_present"])
                self.assertEqual("custom", state["initial_mode"])
                tester = state["initial_matrix"]["e2e_tester"]
                self.assertEqual(
                    ("codex", "gpt-spec", "xhigh", "allow-all", "existing config"),
                    (tester["backend"], tester["model"], tester["effort"], tester["permission_mode"],
                     tester["model_source"]),
                )
                # The retired model is not in the Codex catalogue, and stays selectable.
                self.assertIn("gpt-spec", [option["value"] for option in state["model_options"]["codex"]])
                # The core identities are untouched, and the retired sections are no identity.
                self.assertEqual("opus", state["initial_matrix"]["deep_reasoner"]["model"])
                self.assertNotIn("e2e_specifier", state["initial_matrix"])

    def test_a_lone_verifier_fills_e2e_tester(self):
        self.write_config(v312_config(f"[e2e_verifier]\n{RETIRED_VERIFIER}\n"))
        state = self.state()
        self.assertEqual(["e2e_tester"], state["optional_present"])
        tester = state["initial_matrix"]["e2e_tester"]
        self.assertEqual(("claude", "sonnet", "high", "default"), (
            tester["backend"], tester["model"], tester["effort"], tester["permission_mode"]))

    def test_an_e2e_tester_section_of_its_own_beats_the_retired_ones(self):
        own = 'backend = "codex"\nmodel = "gpt-own"\neffort = "high"\n'
        self.write_config(v312_config(f"[e2e_tester]\n{own}\n[e2e_specifier]\n{RETIRED_SPECIFIER}\n"))
        state = self.state()
        self.assertEqual(["e2e_tester"], state["optional_present"])
        self.assertEqual("gpt-own", state["initial_matrix"]["e2e_tester"]["model"])

    def test_the_operator_section_pre_checks_operator_and_a_file_with_neither_checks_nothing(self):
        operator = 'backend = "codex"\nmodel = "gpt-op"\neffort = "medium"\n'
        self.write_config(v312_config(f"[operator]\n{operator}\n"))
        state = self.state()
        self.assertEqual(["operator"], state["optional_present"])
        self.assertEqual("gpt-op", state["initial_matrix"]["operator"]["model"])
        self.write_config(v312_config(f"[e2e_specifier]\n{RETIRED_SPECIFIER}\n[operator]\n{operator}\n"))
        self.assertEqual(["e2e_tester", "operator"], self.state()["optional_present"])
        self.write_config(v312_config())
        self.assertEqual([], self.state()["optional_present"])
        (self.repo / ".handoff" / "config.toml").unlink()
        self.assertEqual([], self.state()["optional_present"])

    def test_a_filled_cursor_model_outside_the_catalogue_stays_selectable(self):
        retired = 'backend = "cursor"\nmodel = "gpt-5.2-retired"\neffort = "model"\n'
        self.write_config(v312_config(f"[e2e_specifier]\n{retired}\n"))
        # With the model API unreadable the slug cannot be classified, and keeps the
        # retention that lets a page opened offline rewrite a working config.
        self.cursor_api.fail(HTTPError(
            handoff_setup_ui.engine.CURSOR_MODELS_URL, 401, "Unauthorized", {}, io.BytesIO(b"")))
        state = self.state()
        kept = {option["value"]: option for option in state["model_options"]["cursor"]}
        self.assertEqual("Not in the current catalogue", kept["gpt-5.2-retired"]["label"])
        self.assertEqual(["model"], kept["gpt-5.2-retired"]["efforts"])
        self.assertEqual(["gpt-5.2-retired"], list(kept))
        self.assertEqual("gpt-5.2-retired", state["initial_matrix"]["e2e_tester"]["model"])
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        # The page can submit it: normalize_payload refuses a Cursor slug that is not offered.
        result = controller.preview(self.served_payload(controller))
        self.assertTrue(result["ok"], result)

    def test_a_retired_section_setup_cannot_read_stops_the_page_and_names_the_header(self):
        self.write_config(v312_config('[e2e_specifier]\nbackend = "gemini"\n'))
        with self.assertRaises(handoff_setup_ui.engine.SetupError) as raised:
            self.state()
        self.assertIn("[e2e_specifier]", str(raised.exception))

    def test_preview_and_install_migrate_the_retired_sections_and_a_reload_shows_the_result(self):
        path = self.write_config(v312_config(
            f"[e2e_specifier]\n{RETIRED_SPECIFIER}\n[e2e_verifier]\n{RETIRED_VERIFIER}\n"
        ))
        original = path.read_bytes()
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        raw = self.served_payload(controller)
        self.assertTrue(raw["with_e2e"])
        preview = controller.preview(raw)
        self.assertTrue(preview["ok"], preview)
        self.assertEqual("", preview["error"])
        self.assertIn("-[e2e_specifier]\n", preview["output"])
        self.assertIn("-[e2e_verifier]\n", preview["output"])
        self.assertIn("+[e2e_tester]\n", preview["output"])
        self.assertEqual(original, path.read_bytes())
        applied = controller.apply(raw)
        self.assertTrue(applied["ok"], applied)
        self.assertEqual("", applied["error"])
        self.assertIn("NOTE: retired sections removed: [e2e_specifier], [e2e_verifier]", applied["output"])
        text = path.read_text(encoding="utf-8")
        self.assertEqual([], handoff_setup_ui.engine.handoff_config.retired_headers(text))
        reloaded = controller.state()
        self.assertEqual(["e2e_tester"], reloaded["optional_present"])
        self.assertEqual("gpt-spec", reloaded["initial_matrix"]["e2e_tester"]["model"])
        self.assertEqual("allow-all", reloaded["initial_matrix"]["e2e_tester"]["permission_mode"])
        # A restarted page reads the same.
        self.assertEqual(reloaded["initial_matrix"], self.state()["initial_matrix"])

    def test_a_reload_after_an_install_that_adds_operator_shows_it_and_the_next_apply_keeps_it(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        self.assertEqual([], controller.state()["optional_present"])
        raw = self.payload(controller)
        raw["with_operator"] = True
        self.assertTrue(controller.preview(raw)["ok"])
        applied = controller.apply(raw)
        self.assertTrue(applied["ok"], applied)
        state = controller.state()
        self.assertEqual(["operator"], state["optional_present"])
        self.assertEqual("codex", state["initial_matrix"]["operator"]["backend"])
        # What a reloaded page submits keeps the identity: nothing would be removed.
        second = self.served_payload(controller)
        self.assertTrue(second["with_operator"])
        preview = controller.preview(second)
        self.assertTrue(preview["ok"], preview)
        config = [item for item in preview["files"] if item["path"].endswith(".handoff/config.toml")]
        self.assertEqual(["UNCHANGED"], [item["state"] for item in config])
        self.assertIn("operator", (self.repo / ".handoff" / "config.toml").read_text(encoding="utf-8"))

    def test_the_state_is_rebuilt_after_apply_and_smoke_and_not_after_a_failed_apply(self):
        controller = handoff_setup_ui.SetupController(self.repo, self.env)
        events = []
        real_run, real_build = controller._run, handoff_setup_ui.build_state

        def run(arguments, **keywords):
            for action in ("--apply", "--smoke"):
                if action in arguments:
                    events.append(action.strip("-"))
                    code = outcomes[action]
                    return subprocess.CompletedProcess(list(arguments), code, "", "")
            return real_run(arguments, **keywords)

        def build(*arguments):
            events.append("build")
            return real_build(*arguments)

        for label, smoke, outcomes, expected in (
            ("apply only", False, {"--apply": 0}, ["apply", "build"]),
            ("apply then smoke", True, {"--apply": 0, "--smoke": 1}, ["apply", "smoke", "build"]),
            ("a failed apply", True, {"--apply": 2}, ["apply"]),
        ):
            with self.subTest(label):
                del events[:]
                raw = self.payload(controller)
                raw["smoke"] = smoke
                with mock.patch.object(controller, "_run", side_effect=run), \
                        mock.patch.object(handoff_setup_ui, "build_state", side_effect=build):
                    self.assertTrue(controller.preview(raw)["ok"])
                    controller.apply(raw)
                self.assertEqual(expected, events)

    def test_the_page_checks_the_present_toggles_and_opens_the_block_before_it_draws(self):
        source = PAGE.read_text(encoding="utf-8")
        load = source[source.index("async function load()"):]
        checked = "for (const identity of state.optional_present) $(OPTIONAL_CONTROLS[identity].toggle).checked = true;"
        opened = "if (state.optional_present.length) $('e2eAddOn').open = true;"
        for line in (checked, opened):
            self.assertIn(line, load)
        self.assertLess(load.index(checked), load.index("renderIdentities();"))
        self.assertLess(load.index(opened), load.index("renderIdentities();"))
        self.assertIn('<details id="e2eAddOn" class="e2e-addon">', source)


if __name__ == "__main__":
    unittest.main()
