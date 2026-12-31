"""Unit tests for rpc_nt (no Discord connection needed)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rpc_nt  # noqa: E402
from pypresence import ActivityType, StatusDisplayType  # noqa: E402


class ValidationTests(unittest.TestCase):
    def test_minimal_activity_builds_kwargs(self):
        activity = rpc_nt.validate_activity({"details": "Coding"})
        kwargs = rpc_nt.build_update_kwargs(
            activity, base_start_ms=1_700_000_000_000, party_id="party"
        )
        self.assertEqual(kwargs["details"], "Coding")
        self.assertEqual(kwargs["start"], 1_700_000_000_000)
        self.assertNotIn("state", kwargs)
        self.assertNotIn("buttons", kwargs)
        self.assertNotIn("party_id", kwargs)

    def test_elapsed_false_hides_timer(self):
        activity = rpc_nt.validate_activity({"details": "Hi", "elapsed": False})
        kwargs = rpc_nt.build_update_kwargs(
            activity, base_start_ms=1_700_000_000_000, party_id="party"
        )
        self.assertNotIn("start", kwargs)

    def test_competing_activity_omits_timer(self):
        activity = rpc_nt.validate_activity({"details": "Race", "activity_type": "competing"})
        kwargs = rpc_nt.build_update_kwargs(
            activity, base_start_ms=1_700_000_000_000, party_id="party"
        )
        self.assertNotIn("start", kwargs)

    def test_elapsed_must_be_bool(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "elapsed"):
            rpc_nt.validate_activity({"details": "Hi", "elapsed": "yes"})

    def test_activity_type_and_display_mapping(self):
        activity = rpc_nt.validate_activity(
            {
                "details": "Song",
                "activity_type": "Listening",
                "status_display_type": "STATE",
            }
        )
        self.assertEqual(activity["activity_type"], ActivityType.LISTENING)
        self.assertEqual(activity["status_display_type"], StatusDisplayType.STATE)

    def test_invalid_choice(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "playing, listening, watching, competing"):
            rpc_nt.validate_activity({"details": "Hi", "activity_type": "dancing"})
        with self.assertRaisesRegex(rpc_nt.ConfigError, "name, state, details"):
            rpc_nt.validate_activity({"details": "Hi", "status_display_type": "avatar"})

    def test_text_is_trimmed_and_empty_is_unset(self):
        activity = rpc_nt.validate_activity({"details": "  Coding  ", "state": "   "})
        self.assertEqual(activity["details"], "Coding")
        self.assertNotIn("state", activity)

    def test_single_character_text_rejected(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "at least 2 characters"):
            rpc_nt.validate_activity({"details": "x"})
        with self.assertRaisesRegex(rpc_nt.ConfigError, "at least 2 characters"):
            rpc_nt.validate_activity({"details": "Ok", "name": "A"})

    def test_text_limit_counts_utf8_bytes(self):
        # 64 * 2 bytes = 128 bytes -> allowed; 65 * 2 bytes = 130 bytes -> rejected.
        ok = rpc_nt.validate_activity({"details": "é" * 64})
        self.assertEqual(ok["details"], "é" * 64)
        with self.assertRaisesRegex(rpc_nt.ConfigError, "130 bytes in UTF-8"):
            rpc_nt.validate_activity({"details": "é" * 65})

    def test_name_limit_counts_characters(self):
        ok = rpc_nt.validate_activity({"name": "n" * 256, "details": "Hi"})
        self.assertEqual(len(ok["name"]), 256)
        with self.assertRaisesRegex(rpc_nt.ConfigError, "allows at most 256"):
            rpc_nt.validate_activity({"name": "n" * 257, "details": "Hi"})

    def test_non_string_text_rejected(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "must be a string"):
            rpc_nt.validate_activity({"details": 123})

    def test_buttons_valid_and_url_gets_scheme(self):
        activity = rpc_nt.validate_activity(
            {
                "details": "Hi",
                "buttons": [
                    {"label": "Site", "url": "example.com/page"},
                    {"label": "Two", "url": "https://two.example/"},
                ],
            }
        )
        self.assertEqual(
            activity["buttons"],
            [
                {"label": "Site", "url": "https://example.com/page"},
                {"label": "Two", "url": "https://two.example/"},
            ],
        )

    def test_buttons_limits(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "at most 2 buttons"):
            rpc_nt.validate_activity(
                {
                    "details": "Hi",
                    "buttons": [
                        {"label": "One", "url": "https://a.example"},
                        {"label": "Two", "url": "https://b.example"},
                        {"label": "Three", "url": "https://c.example"},
                    ],
                }
            )
        with self.assertRaisesRegex(rpc_nt.ConfigError, "needs both"):
            rpc_nt.validate_activity({"details": "Hi", "buttons": [{"label": "One"}]})
        with self.assertRaisesRegex(rpc_nt.ConfigError, "at least 2 characters"):
            rpc_nt.validate_activity(
                {"details": "Hi", "buttons": [{"label": "X", "url": "https://x.example"}]}
            )
        with self.assertRaisesRegex(rpc_nt.ConfigError, "32 bytes in UTF-8"):
            rpc_nt.validate_activity(
                {"details": "Hi", "buttons": [{"label": "é" * 16, "url": "https://x.example"}]}
            )
        with self.assertRaisesRegex(rpc_nt.ConfigError, "http"):
            rpc_nt.validate_activity(
                {"details": "Hi", "buttons": [{"label": "FTP", "url": "ftp://x.example"}]}
            )
        with self.assertRaisesRegex(rpc_nt.ConfigError, "unknown field"):
            rpc_nt.validate_activity(
                {"details": "Hi", "buttons": [{"label": "Ok", "url": "https://x.example", "x": 1}]}
            )

    def test_party_size(self):
        activity = rpc_nt.validate_activity({"details": "Hi", "party_size": [1, 4]})
        kwargs = rpc_nt.build_update_kwargs(activity, base_start_ms=1, party_id="p1")
        self.assertEqual(kwargs["party_size"], [1, 4])
        self.assertEqual(kwargs["party_id"], "p1")

        for bad, pattern in [
            ([5, 4], "cannot be bigger"),
            ([0, 4], "at least 1"),
            ([1], r"\[current, max\]"),
            ([True, 4], r"\[current, max\]"),
            ("1/4", r"\[current, max\]"),
        ]:
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(rpc_nt.ConfigError, pattern):
                    rpc_nt.validate_activity({"details": "Hi", "party_size": bad})

        with self.assertRaisesRegex(rpc_nt.ConfigError, "only shown on \"playing\""):
            rpc_nt.validate_activity(
                {"details": "Hi", "activity_type": "watching", "party_size": [1, 2]}
            )

    def test_unknown_fields_get_suggestions(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, 'did you mean "details"'):
            rpc_nt.validate_activity({"detials": "Oops"})

    def test_empty_activity_rejected(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "No activity content set"):
            rpc_nt.validate_activity({})
        with self.assertRaisesRegex(rpc_nt.ConfigError, "No activity content set"):
            rpc_nt.validate_activity({"elapsed": True})

    def test_dependent_fields(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, '"details_url" needs "details"'):
            rpc_nt.validate_activity({"state": "Hi", "details_url": "https://example.com"})
        with self.assertRaisesRegex(rpc_nt.ConfigError, '"large_text" needs "large_image"'):
            rpc_nt.validate_activity({"details": "Hi", "large_text": "Tooltip"})
        activity = rpc_nt.validate_activity(
            {"details": "Hi", "large_image": "icon", "large_text": "Tooltip"}
        )
        self.assertEqual(activity["large_text"], "Tooltip")

    def test_image_asset_key_and_url(self):
        activity = rpc_nt.validate_activity(
            {
                "details": "Hi",
                "large_image": "my_icon",
                "small_image": "cdn.example.com/small.png",
            }
        )
        self.assertEqual(activity["large_image"], "my_icon")
        self.assertEqual(activity["small_image"], "https://cdn.example.com/small.png")
        with self.assertRaisesRegex(rpc_nt.ConfigError, "whitespace"):
            rpc_nt.validate_activity({"details": "Hi", "large_image": "my icon"})

    def test_url_validation(self):
        activity = rpc_nt.validate_activity({"details": "Hi", "details_url": "github.com/me"})
        self.assertEqual(activity["details_url"], "https://github.com/me")
        with self.assertRaisesRegex(rpc_nt.ConfigError, "http\\(s\\) URL"):
            rpc_nt.validate_activity({"details": "Hi", "details_url": "ftp://example.com"})
        with self.assertRaisesRegex(rpc_nt.ConfigError, "whitespace"):
            rpc_nt.validate_activity({"details": "Hi", "details_url": "https://example.com/a b"})

    def test_preview_is_json_friendly_and_readable(self):
        activity = rpc_nt.validate_activity(
            {
                "details": "Listening",
                "activity_type": "listening",
                "status_display_type": "details",
                "buttons": [{"label": "Site", "url": "https://example.com"}],
            }
        )
        preview = rpc_nt.preview_payload(
            "123456789012345678", activity, base_start_ms=1_700_000_000_000, party_id="p"
        )
        json.dumps(preview)
        self.assertEqual(preview["client_id"], "123456789012345678")
        self.assertEqual(preview["activity_type"], "listening")
        self.assertEqual(preview["status_display_type"], "details")
        self.assertEqual(preview["start"], 1_700_000_000_000)
        self.assertNotIn("party_size", preview)


class ClientIdAndConfigTests(unittest.TestCase):
    def test_normalize_client_id(self):
        self.assertEqual(rpc_nt.normalize_client_id(" 123456789012345678 "), "123456789012345678")
        self.assertEqual(rpc_nt.normalize_client_id(123456789012345678), "123456789012345678")
        for bad in ("abc", "", "12345678901234567890", True, 1.5, None):
            with self.subTest(bad=bad):
                with self.assertRaises(rpc_nt.ConfigError):
                    rpc_nt.normalize_client_id(bad)

    def test_pop_client_id_does_not_mutate_input(self):
        raw = {"client_id": "123456789012345678", "details": "Hi"}
        rest, client_id = rpc_nt.pop_client_id(raw)
        self.assertEqual(client_id, "123456789012345678")
        self.assertNotIn("client_id", rest)
        self.assertIn("client_id", raw)

    def test_parse_config_bytes(self):
        parsed = rpc_nt.parse_config_bytes(b"\xef\xbb\xbf" + b'{"details": "Hi"}', "test.json")
        self.assertEqual(parsed, {"details": "Hi"})
        with self.assertRaisesRegex(rpc_nt.ConfigError, "invalid JSON.*line 1"):
            rpc_nt.parse_config_bytes(b"{ nope", "test.json")
        with self.assertRaisesRegex(rpc_nt.ConfigError, "top level must be a JSON object"):
            rpc_nt.parse_config_bytes(b"[]", "test.json")
        with self.assertRaisesRegex(rpc_nt.ConfigError, "not valid UTF-8"):
            rpc_nt.parse_config_bytes(b"\xff\xfe", "test.json")

    def test_config_watcher_reports_changes_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "presence.json"
            first = b'{"details": "One"}'
            path.write_bytes(first)
            watcher = rpc_nt.ConfigWatcher(path, initial_digest=hashlib.sha256(first).hexdigest())
            self.assertIsNone(watcher.poll())
            path.write_bytes(b'{"details": "Two"}')
            self.assertEqual(watcher.poll(), b'{"details": "Two"}')
            self.assertIsNone(watcher.poll())
            path.unlink()
            self.assertIsNone(watcher.poll())
            path.write_bytes(b'{"details": "Three"}')
            self.assertEqual(watcher.poll(), b'{"details": "Three"}')


class CliTests(unittest.TestCase):
    def _args(self, *argv):
        return rpc_nt.build_parser().parse_args(list(argv))

    def test_cli_overrides_config(self):
        config = {
            "details": "From config",
            "state": "Old state",
            "elapsed": True,
            "buttons": [{"label": "Old", "url": "https://old.example"}],
        }
        args = self._args(
            "--details",
            "From CLI",
            "--button",
            "My Site=https://example.com/?a=1&b=2",
            "--no-elapsed",
        )
        activity = rpc_nt.build_activity_from_config(config, args)
        self.assertEqual(activity["details"], "From CLI")
        self.assertEqual(activity["state"], "Old state")
        self.assertFalse(activity["elapsed"])
        self.assertEqual(
            activity["buttons"],
            [{"label": "My Site", "url": "https://example.com/?a=1&b=2"}],
        )

    def test_cli_type_display_party_size(self):
        args = self._args(
            "--details",
            "Hi",
            "--type",
            "playing",
            "--display",
            "state",
            "--party-size",
            "2/5",
        )
        activity = rpc_nt.build_activity_from_config({}, args)
        self.assertEqual(activity["activity_type"], ActivityType.PLAYING)
        self.assertEqual(activity["status_display_type"], StatusDisplayType.STATE)
        self.assertEqual(activity["party_size"], [2, 5])

    def test_cli_bad_button_and_party_size(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "LABEL=URL"):
            rpc_nt.build_activity_from_config(
                {"details": "Hi"}, self._args("--button", "no-equals-sign")
            )
        with self.assertRaisesRegex(rpc_nt.ConfigError, "CURRENT/MAX"):
            rpc_nt.build_activity_from_config({"details": "Hi"}, self._args("--party-size", "1-5"))

    def test_cli_party_size_with_listening_rejected(self):
        with self.assertRaisesRegex(rpc_nt.ConfigError, "playing"):
            rpc_nt.build_activity_from_config(
                {"details": "Hi"},
                self._args("--type", "listening", "--party-size", "1/2"),
            )


class SocketSelectionTests(unittest.TestCase):
    def _make_listener(self, path: Path) -> socket.socket:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        srv.listen(1)
        return srv

    def test_available_ipc_sockets_sorted_and_skips_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            listeners = []
            try:
                for index in (3, 0, 1):
                    listeners.append(self._make_listener(tmp_path / f"discord-ipc-{index}"))
                # A stale file with a valid name must be ignored.
                (tmp_path / "discord-ipc-2").write_text("not a socket")
                (tmp_path / "unrelated").write_text("x")
                with mock.patch.object(rpc_nt, "_ipc_search_dirs", return_value=[str(tmp_path)]):
                    sockets = rpc_nt.available_ipc_sockets()
            finally:
                for srv in listeners:
                    srv.close()
        self.assertEqual([index for index, _ in sockets], [0, 1, 3])
        self.assertEqual(sockets[0][1], str(tmp_path / "discord-ipc-0"))

    def test_pick_ipc_socket_prefers_lowest_unless_requested(self):
        sockets = [(0, "/tmp/discord-ipc-0"), (1, "/tmp/discord-ipc-1")]
        self.assertEqual(rpc_nt.pick_ipc_socket(sockets, None), (0, "/tmp/discord-ipc-0"))
        self.assertEqual(rpc_nt.pick_ipc_socket(sockets, 1), (1, "/tmp/discord-ipc-1"))
        self.assertIsNone(rpc_nt.pick_ipc_socket(sockets, 4))
        self.assertIsNone(rpc_nt.pick_ipc_socket([], None))

    def test_socket_flag_validation(self):
        self.assertEqual(rpc_nt.build_parser().parse_args(["--socket", "3"]).socket, 3)
        for bad in ("abc", "10", "-1"):
            with self.subTest(bad=bad):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        rpc_nt.build_parser().parse_args(["--socket", bad])


class MainDryRunTests(unittest.TestCase):
    def _run(self, argv, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        patched_env = {"DISCORD_CLIENT_ID": ""}
        if env:
            patched_env.update(env)
        with mock.patch.dict(os.environ, patched_env, clear=False):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = rpc_nt.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_dry_run_with_flags(self):
        code, out, err = self._run(
            ["--dry-run", "--client-id", "123456789012345678", "--details", "Coding", "--state", "In Python"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run", out)
        json_text = out[out.index("{") :]
        payload = json.loads(json_text)
        self.assertEqual(payload["client_id"], "123456789012345678")
        self.assertEqual(payload["details"], "Coding")
        self.assertEqual(payload["state"], "In Python")
        self.assertIn("start", payload)

    def test_missing_client_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)  # no ./presence.json here to supply an id
            try:
                code, out, err = self._run(["--dry-run", "--details", "Coding"])
            finally:
                os.chdir(old_cwd)
        self.assertEqual(code, 2)
        self.assertIn("no Discord Application ID", err)
        self.assertIn("discord.com/developers/applications", err)

    def test_invalid_client_id_from_env(self):
        code, out, err = self._run(
            ["--dry-run", "--details", "Coding"], env={"DISCORD_CLIENT_ID": "not-an-id"}
        )
        self.assertEqual(code, 2)
        self.assertIn("DISCORD_CLIENT_ID", err)

    def test_cli_beats_env_and_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "presence.json"
            cfg.write_text(
                json.dumps({"client_id": 111111111111111111, "details": "From config"}),
                encoding="utf-8",
            )
            code, out, err = self._run(
                [
                    "--dry-run",
                    "--config",
                    str(cfg),
                    "--client-id",
                    "222222222222222222",
                    "--details",
                    "From CLI",
                ],
                env={"DISCORD_CLIENT_ID": "333333333333333333"},
            )
        self.assertEqual(code, 0, err)
        payload = json.loads(out[out.index("{") :])
        self.assertEqual(payload["client_id"], "222222222222222222")
        self.assertEqual(payload["details"], "From CLI")

    def test_config_client_id_used_when_no_flag_or_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "presence.json"
            cfg.write_text(
                json.dumps({"client_id": 123456789012345678, "details": "From config"}),
                encoding="utf-8",
            )
            code, out, err = self._run(["--dry-run", "--config", str(cfg)])
        self.assertEqual(code, 0, err)
        payload = json.loads(out[out.index("{") :])
        self.assertEqual(payload["client_id"], "123456789012345678")

    def test_placeholder_client_id_gives_friendly_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "presence.json"
            cfg.write_text(
                json.dumps({"client_id": "YOUR_APPLICATION_ID", "details": "Hi"}),
                encoding="utf-8",
            )
            code, out, err = self._run(["--dry-run", "--config", str(cfg)])
        self.assertEqual(code, 2)
        self.assertIn("not a Discord Application ID", err)

    def test_default_presence_json_is_auto_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "presence.json"
            cfg.write_text(
                json.dumps({"client_id": "123456789012345678", "details": "Auto loaded"}),
                encoding="utf-8",
            )
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                code, out, err = self._run(["--dry-run"])
            finally:
                os.chdir(old_cwd)
        self.assertEqual(code, 0, err)
        payload = json.loads(out[out.index("{") :])
        self.assertEqual(payload["details"], "Auto loaded")

    def test_bad_config_field_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "presence.json"
            cfg.write_text(json.dumps({"client_id": "123456789012345678", "detials": "x"}))
            code, out, err = self._run(["--dry-run", "--config", str(cfg)])
        self.assertEqual(code, 2)
        self.assertIn('did you mean "details"', err)

    def test_missing_config_file_exits_cleanly(self):
        code, out, err = self._run(["--dry-run", "--config", "/nonexistent/presence.json"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read config file", err)


if __name__ == "__main__":
    unittest.main()
