"""End-to-end tests for rpc_nt against a fake Discord IPC server.

These run the real CLI in a subprocess, pointed (via TMPDIR) at a temporary
Unix socket that speaks Discord's local IPC protocol. No real Discord app,
token or Application ID is involved.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "rpc_nt.py"
TEST_CLIENT_ID = "123456789012345678"


def _send_frame(conn: socket.socket, op: int, payload: dict) -> None:
    raw = json.dumps(payload).encode("utf-8")
    conn.sendall(struct.pack("<II", op, len(raw)) + raw)


class FakeDiscordIPC:
    """A minimal Discord IPC server: handshake, SET_ACTIVITY, close."""

    def __init__(self, sock_path: Path):
        self.records: "queue.Queue[tuple]" = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._current: socket.socket | None = None
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(sock_path))
        self._server.listen(5)
        self._server.settimeout(0.1)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._current = conn
            try:
                self._serve(conn)
            finally:
                with self._lock:
                    self._current = None
                try:
                    conn.close()
                except OSError:
                    pass
                self.records.put(("disconnected", None))

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(0.05)
        buffer = b""
        while not self._stop.is_set():
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            while len(buffer) >= 8:
                op, length = struct.unpack("<II", buffer[:8])
                if len(buffer) < 8 + length:
                    break
                raw, buffer = buffer[8 : 8 + length], buffer[8 + length :]
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = None
                self.records.put((op, payload))
                try:
                    if op == 0:  # HANDSHAKE -> READY
                        _send_frame(
                            conn,
                            1,
                            {
                                "cmd": "DISPATCH",
                                "evt": "READY",
                                "data": {
                                    "v": 1,
                                    "user": {"id": "1", "username": "tester", "discriminator": "0"},
                                },
                            },
                        )
                    elif op == 1 and isinstance(payload, dict):
                        args = payload.get("args") or {}
                        _send_frame(
                            conn,
                            1,
                            {
                                "cmd": payload.get("cmd"),
                                "evt": None,
                                "data": args.get("activity"),
                                "nonce": payload.get("nonce"),
                            },
                        )
                    elif op == 2:  # CLOSE
                        return
                except OSError:
                    return

    def drop_client(self) -> None:
        """Simulate Discord quitting/restarting by closing the active connection."""
        with self._lock:
            conn = self._current
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        self.drop_client()
        try:
            self._server.close()
        except OSError:
            pass
        self._thread.join(timeout=3)


def _wait_for(records: "queue.Queue[tuple]", predicate, timeout: float = 10.0):
    """Wait for a record matching predicate. Returns (record, all_records_seen)."""
    deadline = time.monotonic() + timeout
    seen = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"timed out waiting for IPC record; saw: {seen!r}")
        try:
            record = records.get(timeout=min(remaining, 0.25))
        except queue.Empty:
            continue
        seen.append(record)
        if predicate(record):
            return record, seen


def _is_activity(record, details: str) -> bool:
    op, payload = record
    if op != 1 or not isinstance(payload, dict) or payload.get("cmd") != "SET_ACTIVITY":
        return False
    activity = (payload.get("args") or {}).get("activity") or {}
    return activity.get("details") == details


def _drain(records: "queue.Queue[tuple]", seconds: float) -> list:
    collected = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            collected.append(records.get(timeout=min(0.05, max(0.0, deadline - time.monotonic()))))
        except queue.Empty:
            continue
    return collected


class IpcIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.socket_dir = self.tmp / "ipc"
        self.socket_dir.mkdir()
        self.work_dir = self.tmp / "work"
        self.work_dir.mkdir()
        self.config_path = self.work_dir / "presence.json"
        self.server = FakeDiscordIPC(self.socket_dir / "discord-ipc-0")
        self.proc: subprocess.Popen | None = None

    def tearDown(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc is not None and self.proc.stdout is not None:
            self.proc.stdout.close()
        self.server.close()
        self._tmp.cleanup()

    def _test_env(self) -> dict[str, str]:
        env = dict(os.environ)
        for key in ("XDG_RUNTIME_DIR", "TMP", "TEMP", "DISCORD_CLIENT_ID"):
            env.pop(key, None)
        env["TMPDIR"] = str(self.socket_dir)
        env["RPC_NT_UPDATE_INTERVAL"] = "0.3"
        env["RPC_NT_REFRESH_INTERVAL"] = "999"
        env["RPC_NT_RECONNECT_DELAY"] = "0.1"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _start(self, *extra_args: str) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--config", str(self.config_path), *extra_args],
            cwd=str(PROJECT_ROOT),
            env=self._test_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def _write_config(self, **fields) -> None:
        config = {"client_id": TEST_CLIENT_ID, **fields}
        self.config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

    def _extra_server(self, index: int) -> FakeDiscordIPC:
        """Start another fake Discord IPC socket, like a second logged-in account."""
        server = FakeDiscordIPC(self.socket_dir / f"discord-ipc-{index}")
        self.addCleanup(server.close)
        return server

    def test_multi_account_default_uses_lowest_socket(self):
        # Discord listens on ipc-0 and ipc-1 (two accounts logged in): the tool
        # must pick discord-ipc-0 by default, not whichever socket os.scandir
        # happens to list first.
        other = self._extra_server(1)
        self._write_config(details="Main account presence")
        self._start()
        _wait_for(self.server.records, lambda r: _is_activity(r, "Main account presence"))
        time.sleep(0.4)
        other_records = _drain(other.records, 0.1)
        self.assertFalse(
            any(record[0] == 0 for record in other_records),
            f"tool should not handshake on the alt account's socket: {other_records!r}",
        )

    def test_socket_flag_targets_other_account(self):
        other = self._extra_server(1)
        self._write_config(details="Alt account presence")
        self._start("--socket", "1")
        _wait_for(other.records, lambda r: _is_activity(r, "Alt account presence"))
        time.sleep(0.4)
        main_records = _drain(self.server.records, 0.1)
        self.assertFalse(
            any(record[0] == 0 for record in main_records),
            f"--socket 1 should not connect to discord-ipc-0: {main_records!r}",
        )

    def test_missing_socket_index_exits_with_hint(self):
        self._write_config(details="Nope")
        self._start("--socket", "7")
        output, _ = self.proc.communicate(timeout=8)
        self.assertEqual(self.proc.returncode, 2, output)
        self.assertIn("discord-ipc-7 does not exist", output)
        self.assertIn("discord-ipc-0", output)

    def test_full_session(self):
        self._write_config(
            details="First presence",
            state="Initial state",
            large_image="icon",
            large_text="Icon tooltip",
            buttons=[{"label": "Website", "url": "https://example.com"}],
            elapsed=True,
        )
        self._start()

        # 1. Handshake: only the version and the Application ID, never a token.
        (op, handshake), _ = _wait_for(self.server.records, lambda r: r[0] == 0)
        self.assertEqual(handshake, {"v": 1, "client_id": TEST_CLIENT_ID})
        self.assertNotIn("token", json.dumps(handshake).lower())

        # 2. First activity.
        (_, first), seen = _wait_for(
            self.server.records, lambda r: _is_activity(r, "First presence")
        )
        for record in seen:
            text = json.dumps(record[1]).lower()
            self.assertNotIn("token", text)
            self.assertNotIn("authorization", text)
        activity = first["args"]["activity"]
        self.assertEqual(activity["details"], "First presence")
        self.assertEqual(activity["state"], "Initial state")
        self.assertEqual(activity["assets"]["large_image"], "icon")
        self.assertEqual(activity["assets"]["large_text"], "Icon tooltip")
        self.assertEqual(activity["buttons"], [{"label": "Website", "url": "https://example.com"}])
        self.assertEqual(activity["type"], 0)
        self.assertEqual(activity["status_display_type"], 0)
        start_ms = activity["timestamps"]["start"]
        self.assertIsInstance(start_ms, int)
        self.assertLess(abs(start_ms - int(time.time() * 1000)), 60_000, "start must be in ms")
        self.assertGreater(start_ms, 10**12)
        self.assertTrue(first["args"]["pid"] > 0)

        # 3. Editing the config live reloads it (and keeps the same elapsed timer).
        time.sleep(0.5)  # let the update rate-limit window pass
        self._write_config(details="Second presence", state="Updated state", elapsed=True)
        (_, second), _ = _wait_for(
            self.server.records, lambda r: _is_activity(r, "Second presence")
        )
        second_activity = second["args"]["activity"]
        self.assertEqual(second_activity["state"], "Updated state")
        self.assertEqual(second_activity["timestamps"]["start"], start_ms)
        self.assertNotIn("large_image", second_activity.get("assets", {}))

        # 4. Invalid JSON is rejected without killing the process or clearing presence.
        self.config_path.write_text("{ not valid json", encoding="utf-8")
        records = _drain(self.server.records, 0.8)
        self.assertFalse(
            any(_is_activity(r, "Second presence") for r in records),
            "invalid config should not trigger an update",
        )
        self.assertIsNone(self.proc.poll(), "process should keep running after a config typo")

        # 5. Fixing the config applies again.
        self._write_config(details="Third presence", elapsed=False)
        (_, third), _ = _wait_for(
            self.server.records, lambda r: _is_activity(r, "Third presence")
        )
        self.assertNotIn("timestamps", third["args"]["activity"])

        # 6. Changing client_id in the config does not switch apps mid-session.
        self._write_config(client_id="999999999999999999", details="Fourth presence")
        (_, fourth), _ = _wait_for(
            self.server.records, lambda r: _is_activity(r, "Fourth presence")
        )
        self.assertEqual(fourth["args"]["activity"]["details"], "Fourth presence")

        # 7. Discord restart (pipe drops) -> reconnect + re-send current activity.
        self.server.drop_client()
        _wait_for(
            self.server.records,
            lambda r: r[0] == 0 and r[1] == {"v": 1, "client_id": TEST_CLIENT_ID},
        )
        _wait_for(self.server.records, lambda r: _is_activity(r, "Fourth presence"))

        # 8. SIGTERM clears the presence and exits cleanly.
        self.proc.terminate()
        output, _ = self.proc.communicate(timeout=8)
        self.assertEqual(self.proc.returncode, 0, output)
        self.assertIn("Rich Presence is live", output)
        self.assertIn("Config reloaded.", output)
        self.assertIn("keeping the current presence", output)
        self.assertIn('"client_id" changed in the config', output)
        self.assertIn("Presence cleared. Bye!", output)
        close_records = _drain(self.server.records, 0.2)
        self.assertTrue(
            any(
                r[0] == 2
                or (
                    r[0] == 1
                    and isinstance(r[1], dict)
                    and r[1].get("cmd") == "SET_ACTIVITY"
                    and "activity" not in (r[1].get("args") or {})
                )
                for r in close_records
            ),
            f"expected a clear/close frame on shutdown, saw {close_records!r}",
        )

    def test_waits_for_discord_when_none_is_running(self):
        empty_dir = self.tmp / "no-discord-here"
        empty_dir.mkdir()
        self.config_path.write_text(
            json.dumps({"client_id": TEST_CLIENT_ID, "details": "Waiting"}),
            encoding="utf-8",
        )
        env = self._test_env()
        env["TMPDIR"] = str(empty_dir)
        env["RPC_NT_RECONNECT_DELAY"] = "0.2"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--config", str(self.config_path)],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            time.sleep(1.2)
            self.assertIsNone(proc.poll(), "should keep waiting for Discord instead of exiting")
            proc.terminate()
            output, _ = proc.communicate(timeout=8)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("Discord desktop app not detected", output)

    def test_invalid_client_id_is_reported_and_exits(self):
        # Talks to the fake server, which accepts any handshake, so instead check
        # the local validation path: a non-numeric ID fails before connecting.
        self.config_path.write_text(
            json.dumps({"client_id": "not-a-number", "details": "Nope"}), encoding="utf-8"
        )
        self._start()
        output, _ = self.proc.communicate(timeout=8)
        self.assertEqual(self.proc.returncode, 2, output)
        self.assertIn("not a Discord Application ID", output)


if __name__ == "__main__":
    unittest.main()
