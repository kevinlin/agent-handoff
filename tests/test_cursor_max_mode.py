from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "cursor-max-mode.py"
SPEC = importlib.util.spec_from_file_location("cursor_max_mode_under_test", SCRIPT)
cursor_max_mode = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = cursor_max_mode
SPEC.loader.exec_module(cursor_max_mode)

MaxModeError = cursor_max_mode.MaxModeError


def cursor_text(data: dict) -> str:
    """The file the way Cursor writes it: two-space JSON, trailing newline."""

    return json.dumps(data, indent=2) + "\n"


class HelperCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.dir = self.root / "cursor"
        self.dir.mkdir()
        self.config = self.dir / "cli-config.json"
        self.env = {"CURSOR_CONFIG_DIR": str(self.dir)}

    def seed(self, data, path=None) -> Path:
        path = path or self.config
        path.write_text(data if isinstance(data, str) else cursor_text(data), encoding="utf-8")
        return path

    def leftovers(self, directory=None):
        return sorted(p.name for p in (directory or self.dir).iterdir() if p.name != "cli-config.json")


class PathRuleTests(HelperCase):
    def test_cursor_config_dir_is_used_as_given(self):
        self.assertEqual(str(self.config), cursor_max_mode.config_path(self.env))

    def test_blank_and_whitespace_only_cursor_config_dir_fall_through(self):
        xdg = self.root / "xdg"
        for value in ("", "   ", "\t "):
            with self.subTest(value=value):
                env = {"CURSOR_CONFIG_DIR": value, "XDG_CONFIG_HOME": str(xdg), "HOME": str(self.root / "h")}
                self.assertEqual(str(xdg / "cursor" / "cli-config.json"), cursor_max_mode.config_path(env))
                env = {"CURSOR_CONFIG_DIR": value, "HOME": str(self.root / "h")}
                self.assertEqual(str(self.root / "h" / ".cursor" / "cli-config.json"), cursor_max_mode.config_path(env))

    def test_xdg_config_home_gives_cursor_under_it_and_blank_xdg_falls_to_home(self):
        xdg = self.root / "xdg"
        env = {"XDG_CONFIG_HOME": str(xdg), "HOME": str(self.root / "h")}
        self.assertEqual(str(xdg / "cursor" / "cli-config.json"), cursor_max_mode.config_path(env))
        env["XDG_CONFIG_HOME"] = "  "
        self.assertEqual(str(self.root / "h" / ".cursor" / "cli-config.json"), cursor_max_mode.config_path(env))

    def test_home_comes_from_the_passed_env_not_the_process(self):
        other = self.root / "elsewhere"
        self.assertNotEqual(os.environ.get("HOME"), str(other))
        self.assertEqual(
            str(other / ".cursor" / "cli-config.json"), cursor_max_mode.config_path({"HOME": str(other)}))

    def test_a_relative_path_is_refused_and_the_message_says_to_make_it_absolute(self):
        for env, variable in (
            ({"CURSOR_CONFIG_DIR": "rel/cursor", "XDG_CONFIG_HOME": "/abs"}, "CURSOR_CONFIG_DIR"),
            ({"XDG_CONFIG_HOME": "rel-xdg", "HOME": "/abs"}, "XDG_CONFIG_HOME"),
        ):
            with self.subTest(variable=variable):
                with self.assertRaises(MaxModeError) as refusal:
                    cursor_max_mode.reset_off(env)
                message = str(refusal.exception)
                self.assertIn(f"{variable} is the relative path", message)
                self.assertIn(f"make {variable} an absolute path", message)

    def test_a_relative_value_that_does_not_decide_the_path_is_ignored(self):
        env = {"CURSOR_CONFIG_DIR": str(self.dir), "XDG_CONFIG_HOME": "relative"}
        self.assertEqual(str(self.config), cursor_max_mode.config_path(env))


class WriteTests(HelperCase):
    def test_max_mode_true_alone_is_turned_off(self):
        self.seed({"maxMode": True})
        self.assertEqual(("reset", str(self.config)), cursor_max_mode.reset_off(self.env))
        self.assertEqual({"maxMode": False}, json.loads(self.config.read_text()))

    def test_max_mode_true_with_auto_enabled_true_turns_both_off(self):
        self.seed({"maxMode": True, "maxModeAutoEnabled": True})
        self.assertEqual("reset", cursor_max_mode.reset_off(self.env)[0])
        self.assertEqual({"maxMode": False, "maxModeAutoEnabled": False}, json.loads(self.config.read_text()))

    def test_auto_enabled_true_with_max_mode_false_is_left_alone(self):
        text = cursor_text({"maxMode": False, "maxModeAutoEnabled": True})
        self.seed(text)
        self.assertEqual(("off", str(self.config)), cursor_max_mode.reset_off(self.env))
        self.assertEqual(text, self.config.read_text())

    def test_only_an_exact_true_triggers_a_write(self):
        for label, data in (
            ("false", {"maxMode": False}),
            ("absent", {"model": "x"}),
            ('"true"', {"maxMode": "true"}),
            ("1", {"maxMode": 1}),
            ("null", {"maxMode": None}),
        ):
            with self.subTest(label):
                raw = cursor_text(data)
                self.config.write_bytes(raw.encode())
                before = self.config.stat().st_mtime_ns
                self.assertEqual(("off", str(self.config)), cursor_max_mode.reset_off(self.env))
                self.assertEqual(raw.encode(), self.config.read_bytes())
                self.assertEqual(before, self.config.stat().st_mtime_ns)
                self.assertEqual([], self.leftovers())

    def test_a_missing_file_writes_nothing(self):
        self.assertEqual(("off", str(self.config)), cursor_max_mode.reset_off(self.env))
        self.assertFalse(self.config.exists())
        self.assertEqual([], self.leftovers())

    def test_a_missing_directory_is_not_created(self):
        missing = self.root / "never-made"
        result = cursor_max_mode.reset_off({"CURSOR_CONFIG_DIR": str(missing)})
        self.assertEqual(("off", str(missing / "cli-config.json")), result)
        self.assertFalse(missing.exists())

    def test_other_keys_order_indent_trailing_newline_and_mode_are_kept(self):
        data = {
            "version": 1,
            "authInfo": {"email": "a@b.c", "nested": [1, {"k": None}], "empty": {}, "list": []},
            "maxMode": True,
            "model": {"name": "né", "maxMode": True},
            "permissions": {"allow": ["Shell(ls)"], "deny": []},
            "maxModeAutoEnabled": True,
        }
        self.seed(data)
        self.config.chmod(0o640)
        cursor_max_mode.reset_off(self.env)
        expected = dict(data, maxMode=False, maxModeAutoEnabled=False)
        self.assertEqual(cursor_text(expected).replace("\\u00e9", "é"), self.config.read_text(encoding="utf-8"))
        self.assertTrue(self.config.read_text(encoding="utf-8").endswith("}\n"))
        self.assertEqual(["version", "authInfo", "maxMode", "model", "permissions", "maxModeAutoEnabled"],
                         list(json.loads(self.config.read_text())))
        self.assertEqual(0o640, stat.S_IMODE(self.config.stat().st_mode))
        self.assertEqual([], self.leftovers())


class RefusalTests(HelperCase):
    def test_invalid_json_is_refused_naming_the_path_and_left_alone(self):
        self.seed("{not json")
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env)
        self.assertIn(f"{self.config} is not valid JSON", str(refusal.exception))
        self.assertEqual("{not json", self.config.read_text())

    def test_a_json_array_is_refused_naming_the_path(self):
        self.seed("[1, 2]\n")
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env)
        self.assertIn(f"{self.config} is not a JSON object", str(refusal.exception))

    def test_invalid_utf8_is_refused_as_invalid_json(self):
        self.config.write_bytes(b"\xff\xfe{")
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env)
        self.assertIn(f"{self.config} is not valid JSON", str(refusal.exception))

    def test_an_unreadable_file_is_refused_naming_the_path(self):
        self.seed({"maxMode": True})
        self.config.chmod(0)
        self.addCleanup(self.config.chmod, 0o600)
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env)
        self.assertIn(f"cannot read {self.config}", str(refusal.exception))

    def test_dry_run_refuses_the_same_files_too(self):
        self.seed("{not json")
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env, dry_run=True)
        self.assertIn("is not valid JSON", str(refusal.exception))


class ConcurrentChangeTests(HelperCase):
    def test_content_changed_before_the_rename_is_re_read_and_kept(self):
        self.seed({"maxMode": True, "authInfo": {"token": "old"}})
        calls = []

        def other_process_writes():
            calls.append(1)
            if len(calls) == 1:
                self.seed({"maxMode": True, "authInfo": {"token": "new"}, "permissions": {"deny": ["x"]}})

        self.assertEqual("reset", cursor_max_mode.reset_off(self.env, after_temp=other_process_writes)[0])
        self.assertEqual(2, len(calls))
        self.assertEqual(
            {"maxMode": False, "authInfo": {"token": "new"}, "permissions": {"deny": ["x"]}},
            json.loads(self.config.read_text()),
        )
        self.assertEqual([], self.leftovers())

    def test_repeated_changes_refuse_after_three_tries_with_the_last_content_untouched(self):
        self.seed({"maxMode": True, "n": 0})
        calls = []

        def always_changing():
            calls.append(1)
            self.seed({"maxMode": True, "n": len(calls)})

        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env, after_temp=always_changing)
        self.assertEqual(3, len(calls))
        self.assertIn(f"{self.config} kept changing", str(refusal.exception))
        self.assertIn("3 tries", str(refusal.exception))
        self.assertEqual({"maxMode": True, "n": 3}, json.loads(self.config.read_text()))
        self.assertEqual([], self.leftovers())

    def test_a_change_that_turns_the_flag_off_ends_the_loop_without_a_write(self):
        self.seed({"maxMode": True})

        def other_process_turns_it_off():
            self.seed({"maxMode": False, "model": "m"})

        self.assertEqual("off", cursor_max_mode.reset_off(self.env, after_temp=other_process_turns_it_off)[0])
        self.assertEqual({"maxMode": False, "model": "m"}, json.loads(self.config.read_text()))
        self.assertEqual([], self.leftovers())


class LinkAndPermissionTests(HelperCase):
    def test_a_symlinked_file_keeps_the_link_and_the_target_is_rewritten(self):
        real_dir = self.root / "dotfiles"
        real_dir.mkdir()
        target = self.seed({"maxMode": True, "x": 1}, real_dir / "cli-config.json")
        self.config.symlink_to(target)
        result = cursor_max_mode.reset_off(self.env)
        self.assertEqual(("reset", str(self.config)), result)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(str(target), os.readlink(self.config))
        self.assertEqual({"maxMode": False, "x": 1}, json.loads(target.read_text()))
        self.assertEqual([], self.leftovers())
        self.assertEqual(["cli-config.json"], sorted(p.name for p in real_dir.iterdir()))

    def test_a_read_only_file_with_max_mode_true_is_refused_and_unchanged(self):
        text = cursor_text({"maxMode": True})
        self.seed(text)
        self.config.chmod(0o444)
        self.addCleanup(self.config.chmod, 0o600)
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env)
        self.assertIn(f"{self.config} has maxMode set and is not writable", str(refusal.exception))
        self.assertEqual(text, self.config.read_text())
        self.assertEqual([], self.leftovers())

    def test_a_read_only_file_with_false_is_not_refused(self):
        self.seed({"maxMode": False})
        self.config.chmod(0o444)
        self.addCleanup(self.config.chmod, 0o600)
        self.assertEqual(("off", str(self.config)), cursor_max_mode.reset_off(self.env))

    def test_a_directory_that_refuses_the_temp_file_leaves_the_original_and_no_temp(self):
        text = cursor_text({"maxMode": True})
        self.seed(text)
        self.dir.chmod(0o555)
        self.addCleanup(self.dir.chmod, 0o700)
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env)
        self.assertIn(f"cannot create a temporary file next to {self.config}", str(refusal.exception))
        self.assertEqual(text, self.config.read_text())
        self.assertEqual([], self.leftovers())

    def test_a_failed_rename_leaves_the_original_and_removes_the_temp(self):
        text = cursor_text({"maxMode": True})
        self.seed(text)
        original = os.replace

        def refuse(*arguments, **keywords):
            raise PermissionError(1, "Operation not permitted")

        os.replace = refuse
        self.addCleanup(setattr, os, "replace", original)
        with self.assertRaises(MaxModeError) as refusal:
            cursor_max_mode.reset_off(self.env)
        self.assertIn(f"cannot write {self.config}", str(refusal.exception))
        self.assertEqual(text, self.config.read_text())
        self.assertEqual([], self.leftovers())


class DryRunTests(HelperCase):
    def test_dry_run_writes_nothing_and_reports_on_for_a_saved_true(self):
        text = cursor_text({"maxMode": True, "maxModeAutoEnabled": True})
        self.seed(text)
        self.assertEqual(("on", str(self.config)), cursor_max_mode.reset_off(self.env, dry_run=True))
        self.assertEqual(text, self.config.read_text())
        self.assertEqual([], self.leftovers())

    def test_dry_run_reports_off_otherwise(self):
        self.seed({"maxMode": False})
        self.assertEqual(("off", str(self.config)), cursor_max_mode.reset_off(self.env, dry_run=True))
        self.config.unlink()
        self.assertEqual(("off", str(self.config)), cursor_max_mode.reset_off(self.env, dry_run=True))


class CommandLineTests(HelperCase):
    def run_off(self, *arguments, env=None):
        child = {"PATH": os.environ.get("PATH", ""), **(env or self.env)}
        return subprocess.run(
            [sys.executable, str(SCRIPT), "off", *arguments],
            env=child, text=True, capture_output=True, check=False,
        )

    def test_off_prints_reset_and_the_path(self):
        self.seed({"maxMode": True})
        result = self.run_off()
        self.assertEqual((0, f"reset {self.config}\n", ""), (result.returncode, result.stdout, result.stderr))
        self.assertIs(False, json.loads(self.config.read_text())["maxMode"])

    def test_off_prints_off_when_nothing_to_do(self):
        self.seed({"maxMode": False})
        result = self.run_off()
        self.assertEqual((0, f"off {self.config}\n"), (result.returncode, result.stdout))

    def test_dry_run_prints_on_for_a_saved_true_and_writes_nothing(self):
        text = cursor_text({"maxMode": True})
        self.seed(text)
        result = self.run_off("--dry-run")
        self.assertEqual((0, f"on {self.config}\n"), (result.returncode, result.stdout))
        self.assertEqual(text, self.config.read_text())

    def test_a_refusal_exits_1_with_the_reason_on_stderr_only(self):
        self.seed("[]")
        result = self.run_off()
        self.assertEqual(1, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertEqual(f"{self.config} is not a JSON object; fix it (it also holds your Cursor permission rules), then retry\n", result.stderr)


if __name__ == "__main__":
    unittest.main()
