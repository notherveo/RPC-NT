#!/usr/bin/env python3
"""RPC-NT: token-free Discord Rich Presence.

Connects to the Discord desktop client over its local IPC socket -- the same
channel games and music apps use. No user token, no bot token, no login.

All you need is a Discord Application ID (free, from the Developer Portal):
    https://discord.com/developers/applications
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import select
import signal
import socket
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    from pypresence import ActivityType, Presence, StatusDisplayType
    from pypresence.exceptions import (
        DiscordNotFound,
        InvalidID,
        InvalidPipe,
        PipeClosed,
        PyPresenceException,
        ResponseTimeout,
        ServerError,
    )
except ImportError as exc:  # pragma: no cover
    print(
        "Missing dependency: pypresence.\n"
        "Install it with: pip install -r requirements.txt\n"
        f"({exc})",
        file=sys.stderr,
    )
    raise SystemExit(2)


VERSION = "1.0.0"
DEFAULT_CONFIG_NAME = "presence.json"


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# Discord rate-limits activity updates (safe minimum: 15 seconds between sends).
MIN_UPDATE_INTERVAL = _env_float("RPC_NT_UPDATE_INTERVAL", 15.0)
# Periodically re-send the same activity to recover from stale/cleared state.
REFRESH_INTERVAL = _env_float("RPC_NT_REFRESH_INTERVAL", 60.0)
RECONNECT_DELAY = _env_float("RPC_NT_RECONNECT_DELAY", 3.0)
POLL_INTERVAL = 0.25
SERVER_ERROR_BACKOFF = 30.0

ACTIVITY_TYPES: dict[str, ActivityType] = {
    "playing": ActivityType.PLAYING,
    "listening": ActivityType.LISTENING,
    "watching": ActivityType.WATCHING,
    "competing": ActivityType.COMPETING,
}
STATUS_DISPLAY_TYPES: dict[str, StatusDisplayType] = {
    "name": StatusDisplayType.NAME,
    "state": StatusDisplayType.STATE,
    "details": StatusDisplayType.DETAILS,
}

# Limits Discord applies to activity fields.
# Text fields below are limited in UTF-8 bytes; URLs, names and asset keys in characters.
_TEXT_FIELDS: dict[str, int] = {
    "name": 256,
    "details": 128,
    "state": 128,
    "large_text": 128,
    "small_text": 128,
}
_BYTE_LIMITED = {"details", "state", "large_text", "small_text"}
_MIN_TWO_CHARS = {"name", "details", "state", "large_text", "small_text"}
_URL_FIELDS: dict[str, int] = {
    "details_url": 256,
    "state_url": 256,
    "large_url": 256,
    "small_url": 256,
}
_IMAGE_FIELDS: dict[str, int] = {
    "large_image": 256,
    "small_image": 256,
}
_BUTTON_LABEL_LIMIT = 31  # UTF-8 bytes
_BUTTON_URL_LIMIT = 512   # characters
_URL_KEYS = tuple(_URL_FIELDS) + ("button_url",)

ACTIVITY_KEYS = (
    "activity_type",
    "status_display_type",
    "name",
    "details",
    "details_url",
    "state",
    "state_url",
    "large_image",
    "large_text",
    "large_url",
    "small_image",
    "small_text",
    "small_url",
    "buttons",
    "party_size",
    "elapsed",
)

EPILOG = """\
how it works:
  RPC-NT talks to the Discord desktop app over its local IPC socket, the same
  way games and music apps do. It only needs an Application ID from
  https://discord.com/developers/applications -- never your account token.

examples:
  python rpc_nt.py --client-id 123456789012345678 --details "Coding" --state "in RPC-NT"
  python rpc_nt.py --config presence.json          # live-reloads when you edit the file
  DISCORD_CLIENT_ID=123456789012345678 python rpc_nt.py --details "Coding"
  python rpc_nt.py --config presence.json --socket 1   # target the 2nd Discord account

  The app needs the Discord *desktop* app running, with activity sharing enabled
  (Discord Settings -> Activity Privacy).

  If several Discord accounts are logged in at once, each account gets its own
  local socket (discord-ipc-0, discord-ipc-1, ...). By default RPC-NT uses the
  lowest one (discord-ipc-0, usually your main account); --socket N picks another.
"""


class ConfigError(ValueError):
    """A user-facing configuration problem."""


def log(message: str) -> None:
    print(f"[rpc-nt] {message}", flush=True)


# ---------------------------------------------------------------------------
# Validation / payload building
# ---------------------------------------------------------------------------


def _unknown_fields_message(unknown: list[str], allowed: tuple[str, ...]) -> str:
    parts = []
    for key in unknown:
        suggestion = difflib.get_close_matches(key, allowed, n=1, cutoff=0.6)
        hint = f' (did you mean "{suggestion[0]}"?)' if suggestion else ""
        parts.append(f'"{key}"{hint}')
    label = "field" if len(parts) == 1 else "fields"
    return f"Unknown {label}: {', '.join(parts)}"


def _clean_text(
    value: Any,
    key: str,
    *,
    limit: int,
    byte_limited: bool,
    min_two: bool,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f'"{key}" must be a string, got {type(value).__name__}')
    value = value.strip()
    if not value:
        return None
    if min_two and len(value) == 1:
        raise ConfigError(
            f'"{key}" must be at least 2 characters (Discord rejects 1-character text)'
        )
    if byte_limited:
        size = len(value.encode("utf-8"))
        if size > limit:
            raise ConfigError(
                f'"{key}" is {size} bytes in UTF-8; Discord allows at most {limit}'
            )
    elif len(value) > limit:
        raise ConfigError(
            f'"{key}" is {len(value)} characters long; Discord allows at most {limit}'
        )
    return value


def _normalize_url(value: Any, key: str, *, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f'"{key}" must be a URL string')
    value = value.strip()
    if not value:
        return None
    if any(ch.isspace() for ch in value):
        raise ConfigError(f'"{key}" is not a valid URL (contains whitespace): {value!r}')
    candidate = value if "://" in value else f"https://{value}"
    parsed = urlparse(candidate)
    try:
        host = parsed.hostname
    except ValueError as exc:
        raise ConfigError(f'"{key}" is not a valid URL: {value!r}') from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not host:
        raise ConfigError(f'"{key}" must be an http(s) URL, got {value!r}')
    if len(candidate) > limit:
        raise ConfigError(
            f'"{key}" is {len(candidate)} characters long; Discord allows at most {limit}'
        )
    return candidate


def _normalize_image(value: Any, key: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f'"{key}" must be an image asset key or URL string')
    value = value.strip()
    if not value:
        return None
    limit = _IMAGE_FIELDS[key]
    if "://" in value or "/" in value or "." in value:
        return _normalize_url(value, key, limit=limit)
    if any(ch.isspace() for ch in value):
        raise ConfigError(f'"{key}" asset keys cannot contain whitespace: {value!r}')
    if len(value) > limit:
        raise ConfigError(
            f'"{key}" is {len(value)} characters long; Discord allows at most {limit}'
        )
    return value


def _normalize_buttons(value: Any) -> list[dict[str, str]] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ConfigError('"buttons" must be a list of {"label": ..., "url": ...} objects')
    if not value:
        return None
    if len(value) > 2:
        raise ConfigError(f'"buttons" supports at most 2 buttons, got {len(value)}')
    buttons: list[dict[str, str]] = []
    for index, item in enumerate(value, start=1):
        where = f"buttons[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f'"{where}" must be an object with "label" and "url"')
        unknown = sorted(set(item) - {"label", "url"})
        if unknown:
            raise ConfigError(f'"{where}" has unknown field(s): {", ".join(unknown)}')
        if "label" not in item or "url" not in item:
            raise ConfigError(f'"{where}" needs both "label" and "url"')
        label = _clean_text(
            item["label"],
            f"{where}.label",
            limit=_BUTTON_LABEL_LIMIT,
            byte_limited=True,
            min_two=True,
        )
        if label is None:
            raise ConfigError(f'"{where}.label" is required')
        url = _normalize_url(item["url"], f"{where}.url", limit=_BUTTON_URL_LIMIT)
        if url is None:
            raise ConfigError(f'"{where}.url" is required')
        buttons.append({"label": label, "url": url})
    return buttons


def _normalize_party_size(value: Any) -> list[int] | None:
    if value is None:
        return None
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or any(isinstance(v, bool) or not isinstance(v, int) for v in value)
    ):
        raise ConfigError('"party_size" must be [current, max] with whole numbers, e.g. [1, 4]')
    current, maximum = value
    if current < 1 or maximum < 1:
        raise ConfigError('"party_size" values must both be at least 1')
    if current > maximum:
        raise ConfigError(
            f'"party_size" current ({current}) cannot be bigger than max ({maximum})'
        )
    return [current, maximum]


def _normalize_choice(value: Any, key: str, choices: dict[str, Any]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f'"{key}" must be one of: {", ".join(choices)}')
    chosen = value.strip().lower()
    if not chosen:
        return None
    if chosen not in choices:
        raise ConfigError(f'"{key}" must be one of: {", ".join(choices)} (got {value!r})')
    return chosen


def _normalize_elapsed(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, bool):
        raise ConfigError('"elapsed" must be true or false')
    return value


def validate_activity(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate a raw activity mapping and return a normalized copy."""
    if not isinstance(raw, dict):
        raise ConfigError("activity config must be a JSON object")
    unknown = sorted(set(raw) - set(ACTIVITY_KEYS))
    if unknown:
        raise ConfigError(_unknown_fields_message(unknown, ACTIVITY_KEYS))

    activity: dict[str, Any] = {}

    type_name = _normalize_choice(raw.get("activity_type"), "activity_type", ACTIVITY_TYPES)
    if type_name is not None:
        activity["activity_type"] = ACTIVITY_TYPES[type_name]

    display_name = _normalize_choice(
        raw.get("status_display_type"), "status_display_type", STATUS_DISPLAY_TYPES
    )
    if display_name is not None:
        activity["status_display_type"] = STATUS_DISPLAY_TYPES[display_name]

    for key, limit in _TEXT_FIELDS.items():
        text = _clean_text(
            raw.get(key),
            key,
            limit=limit,
            byte_limited=key in _BYTE_LIMITED,
            min_two=key in _MIN_TWO_CHARS,
        )
        if text is not None:
            activity[key] = text

    for key, limit in _URL_FIELDS.items():
        url = _normalize_url(raw.get(key), key, limit=limit)
        if url is not None:
            activity[key] = url

    for key in _IMAGE_FIELDS:
        image = _normalize_image(raw.get(key), key)
        if image is not None:
            activity[key] = image

    buttons = _normalize_buttons(raw.get("buttons"))
    if buttons is not None:
        activity["buttons"] = buttons

    party_size = _normalize_party_size(raw.get("party_size"))
    if party_size is not None:
        effective_type = activity.get("activity_type", ActivityType.PLAYING)
        if effective_type != ActivityType.PLAYING:
            raise ConfigError('"party_size" is only shown on "playing" activities')
        activity["party_size"] = party_size

    activity["elapsed"] = _normalize_elapsed(raw.get("elapsed"))

    dependencies = (
        ("details_url", "details"),
        ("state_url", "state"),
        ("large_text", "large_image"),
        ("large_url", "large_image"),
        ("small_text", "small_image"),
        ("small_url", "small_image"),
    )
    for dependent, required in dependencies:
        if dependent in activity and required not in activity:
            raise ConfigError(f'"{dependent}" needs "{required}" to be set too')

    if not any(
        key in activity
        for key in ("name", "details", "state", "large_image", "small_image", "buttons")
    ):
        raise ConfigError(
            "No activity content set. Add at least one of: details, state, "
            "large_image, small_image, buttons (or name). Run with --help for examples."
        )
    return activity


def build_update_kwargs(
    activity: dict[str, Any], *, base_start_ms: int, party_id: str
) -> dict[str, Any]:
    """Turn a validated activity into keyword arguments for Presence.update()."""
    kwargs: dict[str, Any] = {
        "activity_type": activity.get("activity_type"),
        "status_display_type": activity.get("status_display_type"),
        "name": activity.get("name"),
        "details": activity.get("details"),
        "details_url": activity.get("details_url"),
        "state": activity.get("state"),
        "state_url": activity.get("state_url"),
        "large_image": activity.get("large_image"),
        "large_text": activity.get("large_text"),
        "large_url": activity.get("large_url"),
        "small_image": activity.get("small_image"),
        "small_text": activity.get("small_text"),
        "small_url": activity.get("small_url"),
        "buttons": activity.get("buttons"),
    }
    if activity.get("party_size") is not None:
        kwargs["party_size"] = list(activity["party_size"])
        kwargs["party_id"] = party_id
    if activity.get("elapsed", True) and activity.get("activity_type") != ActivityType.COMPETING:
        # pypresence (and Discord's RPC) expect timestamps in milliseconds.
        kwargs["start"] = int(base_start_ms)
    return {key: value for key, value in kwargs.items() if value is not None}


def preview_payload(
    client_id: str, activity: dict[str, Any], *, base_start_ms: int, party_id: str
) -> dict[str, Any]:
    """A JSON-friendly summary of what would be sent, for --dry-run."""
    kwargs = build_update_kwargs(activity, base_start_ms=base_start_ms, party_id=party_id)
    preview: dict[str, Any] = {"client_id": client_id}
    if "activity_type" in kwargs:
        preview["activity_type"] = kwargs["activity_type"].name.lower()
    if "status_display_type" in kwargs:
        preview["status_display_type"] = kwargs["status_display_type"].name.lower()
    for key in (
        "name",
        "details",
        "details_url",
        "state",
        "state_url",
        "large_image",
        "large_text",
        "large_url",
        "small_image",
        "small_text",
        "small_url",
        "buttons",
        "party_size",
        "start",
    ):
        if key in kwargs:
            preview[key] = kwargs[key]
    return preview


def normalize_client_id(value: Any, origin: str = "client_id") -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ConfigError(f"{origin} must be your numeric Discord Application ID")
    text = str(value).strip()
    if not re.fullmatch(r"\d{1,19}", text):
        raise ConfigError(
            f"{origin} ({value!r}) is not a Discord Application ID. "
            "It is the numeric ID under General Information in the Developer Portal "
            "(not the client secret or public key)."
        )
    return text


def pop_client_id(raw: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    """Return (config without client_id, raw client_id value or None)."""
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    config = dict(raw)
    return config, config.pop("client_id", None)


def parse_config_bytes(data: bytes, source: str) -> dict[str, Any]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{source}: file is not valid UTF-8") from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{source}: invalid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})"
        ) from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"{source}: top level must be a JSON object")
    return parsed


class ConfigWatcher:
    """Polls a config file and returns its bytes whenever the content changes."""

    def __init__(self, path: Path, initial_digest: str | None = None):
        self.path = path
        self._digest = initial_digest

    def poll(self) -> bytes | None:
        try:
            data = self.path.read_bytes()
        except OSError:
            return None
        digest = hashlib.sha256(data).hexdigest()
        if digest == self._digest:
            return None
        self._digest = digest
        return data


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_SIMPLE_CLI_FIELDS = (
    "details",
    "details_url",
    "state",
    "state_url",
    "large_image",
    "large_text",
    "large_url",
    "small_image",
    "small_text",
    "small_url",
    "name",
    "activity_type",
    "status_display_type",
)


def _socket_index(value: str) -> int:
    try:
        index = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a socket number like 0, got {value!r}")
    if not 0 <= index <= 9:
        raise argparse.ArgumentTypeError(f"socket number must be between 0 and 9, got {index}")
    return index


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rpc_nt.py",
        description=(
            "Token-free Discord Rich Presence. Talks to your local Discord desktop "
            "app over IPC using only an Application ID."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument(
        "--client-id",
        metavar="ID",
        help="Discord Application ID (falls back to $DISCORD_CLIENT_ID, then config).",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help=f"JSON activity config (default: ./{DEFAULT_CONFIG_NAME} if it exists).",
    )
    parser.add_argument("--details", metavar="TEXT", help="First line of the activity (max 128 bytes).")
    parser.add_argument("--details-url", metavar="URL", help="Make --details clickable.")
    parser.add_argument("--state", metavar="TEXT", help="Second line of the activity (max 128 bytes).")
    parser.add_argument("--state-url", metavar="URL", help="Make --state clickable.")
    parser.add_argument(
        "--large-image", metavar="KEY_OR_URL", help="Large image: uploaded art asset key or image URL."
    )
    parser.add_argument("--large-text", metavar="TEXT", help="Tooltip for the large image.")
    parser.add_argument("--large-url", metavar="URL", help="Make the large image clickable.")
    parser.add_argument(
        "--small-image", metavar="KEY_OR_URL", help="Small image: uploaded art asset key or image URL."
    )
    parser.add_argument("--small-text", metavar="TEXT", help="Tooltip for the small image.")
    parser.add_argument("--small-url", metavar="URL", help="Make the small image clickable.")
    parser.add_argument(
        "--name", metavar="TEXT", help="Optional activity name override (otherwise your app name is used)."
    )
    parser.add_argument(
        "--type",
        dest="activity_type",
        choices=tuple(ACTIVITY_TYPES),
        help="Activity verb (default: playing).",
    )
    parser.add_argument(
        "--display",
        dest="status_display_type",
        choices=tuple(STATUS_DISPLAY_TYPES),
        help="What the member list shows: name (default), state or details.",
    )
    parser.add_argument(
        "--button",
        action="append",
        metavar="LABEL=URL",
        help="Add a link button (up to 2; repeat the flag).",
    )
    parser.add_argument(
        "--party-size",
        metavar="CURRENT/MAX",
        help="Show a party size, e.g. 1/4 (only with --type playing).",
    )
    parser.add_argument(
        "--socket",
        type=_socket_index,
        metavar="N",
        help=(
            "Discord IPC socket to use: discord-ipc-N. Default: lowest available "
            "(discord-ipc-0, usually your main account). Use 1, 2, ... for other "
            "accounts when several are logged in at once."
        ),
    )
    parser.add_argument("--no-elapsed", action="store_true", help="Hide the elapsed-time counter.")
    parser.add_argument(
        "--no-watch", action="store_true", help="Do not live-reload the config file while running."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate everything and print the activity without connecting to Discord.",
    )
    return parser


def apply_cli_overrides(raw: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    merged = dict(raw)
    for key in _SIMPLE_CLI_FIELDS:
        value = getattr(args, key)
        if value is not None:
            merged[key] = value
    if args.button is not None:
        buttons = []
        for item in args.button:
            if "=" not in item:
                raise ConfigError(f"--button expects LABEL=URL, got {item!r}")
            label, url = item.split("=", 1)
            buttons.append({"label": label, "url": url})
        merged["buttons"] = buttons
    if args.party_size is not None:
        match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", args.party_size)
        if not match:
            raise ConfigError(
                f"--party-size expects CURRENT/MAX (e.g. 1/4), got {args.party_size!r}"
            )
        merged["party_size"] = [int(match.group(1)), int(match.group(2))]
    if args.no_elapsed:
        merged["elapsed"] = False
    return merged


def build_activity_from_config(
    config_without_client_id: dict[str, Any], args: argparse.Namespace
) -> dict[str, Any]:
    return validate_activity(apply_cli_overrides(config_without_client_id, args))


# ---------------------------------------------------------------------------
# IPC session
# ---------------------------------------------------------------------------


def _ipc_search_dirs() -> list[str]:
    """Directories Discord may expose its IPC sockets in (same order as pypresence)."""
    if sys.platform == "win32":
        return []
    tempdir = os.environ.get("XDG_RUNTIME_DIR") or (
        f"/run/user/{os.getuid()}"
        if os.path.exists(f"/run/user/{os.getuid()}")
        else tempfile.gettempdir()
    )
    candidates = [
        ".",
        "..",
        "snap.discord",
        "app/com.discordapp.Discord",
        "app/com.discordapp.DiscordCanary",
    ]
    return [os.path.abspath(os.path.join(tempdir, rel)) for rel in candidates]


def _socket_connectable(path: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            probe.connect(path)
        return True
    except OSError:
        return False


def available_ipc_sockets() -> list[tuple[int, str]]:
    """Listening Discord IPC sockets as (index, path), lowest index first.

    Discord exposes one socket per logged-in account (discord-ipc-0,
    discord-ipc-1, ...). pypresence blindly takes the first directory entry,
    whose order is filesystem-dependent; sorting numerically keeps multi-account
    setups on the primary account (discord-ipc-0) instead of a random alt.
    """
    if sys.platform == "win32":
        found: list[tuple[int, str]] = []
        for index in range(10):
            name = rf"\\.\pipe\discord-ipc-{index}"
            try:
                with open(name):
                    pass
            except OSError:
                continue
            found.append((index, name))
        return found

    for directory in _ipc_search_dirs():
        if not os.path.isdir(directory):
            continue
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        found = []
        for entry in entries:
            match = re.fullmatch(r"discord-ipc-(\d+)", entry.name)
            if match and _socket_connectable(entry.path):
                found.append((int(match.group(1)), entry.path))
        if found:
            found.sort(key=lambda item: item[0])
            return found
    return []


def pick_ipc_socket(
    sockets: list[tuple[int, str]], requested: int | None
) -> tuple[int, str] | None:
    """Pick the requested socket index, or the lowest available one by default."""
    if requested is not None:
        for index, path in sockets:
            if index == requested:
                return index, path
        return None
    return sockets[0] if sockets else None


def _safe_close(rpc: Presence) -> None:
    try:
        rpc.close()
    except Exception:
        pass
    loop = getattr(rpc, "loop", None)
    try:
        if loop is not None and not loop.is_closed():
            loop.close()
    except Exception:
        pass


def _shutdown(rpc: Presence) -> None:
    try:
        rpc.clear()
    except Exception:
        pass
    _safe_close(rpc)


def _connection_alive(rpc: Presence) -> bool:
    """Check whether the Discord IPC pipe is still open (best effort)."""
    writer = getattr(rpc, "sock_writer", None)
    if writer is None:
        return False
    try:
        if writer.is_closing():
            return False
    except Exception:
        pass
    try:
        sock = writer.get_extra_info("socket")
    except Exception:
        return True
    if sock is None:
        return True
    try:
        readable, _, _ = select.select([sock], [], [], 0)
    except (ValueError, OSError, TypeError):
        return True  # cannot probe on this platform; send failures will catch it
    # Discord sends nothing unsolicited for plain Rich Presence, so readable == closed.
    return not readable


def run_presence(
    *,
    client_id: str,
    activity: dict[str, Any],
    watcher: ConfigWatcher | None,
    args: argparse.Namespace,
    config_id_fixed_by_cli_or_env: bool,
) -> int:
    base_start_ms = int(time.time() * 1000)
    party_id = f"rpcnt-{uuid.uuid4().hex[:16]}"
    requested_socket: int | None = getattr(args, "socket", None)

    rpc: Presence | None = None
    last_send = 0.0
    pending = True
    not_before = 0.0
    waiting_logged = False
    sent_once = False
    stopping = False

    def _handle_stop(signum: int, frame: Any) -> None:
        nonlocal stopping
        stopping = True

    try:
        previous_sigterm: Any = signal.getsignal(signal.SIGTERM)
    except (ValueError, OSError):
        previous_sigterm = None
    try:
        signal.signal(signal.SIGTERM, _handle_stop)
    except (ValueError, OSError):
        previous_sigterm = None  # not main thread / unsupported platform

    try:
        while not stopping:
            if rpc is None:
                sockets = available_ipc_sockets()
                chosen = pick_ipc_socket(sockets, requested_socket)
                if chosen is None:
                    if not waiting_logged:
                        if requested_socket is not None and sockets:
                            found = ", ".join(f"discord-ipc-{index}" for index, _ in sockets)
                            log(
                                f"discord-ipc-{requested_socket} is not available "
                                f"(Discord is listening on: {found}). Waiting for it to appear..."
                            )
                        else:
                            log("Discord desktop app not detected. Open Discord and I'll connect automatically...")
                        waiting_logged = True
                    time.sleep(RECONNECT_DELAY)
                    continue
                chosen_index = chosen[0]
                candidate = Presence(client_id, pipe=str(chosen_index))
                try:
                    candidate.connect()
                except InvalidID:
                    _safe_close(candidate)
                    log("Discord rejected the Application ID (Invalid Client ID).")
                    log(
                        "Copy it from https://discord.com/developers/applications -> your app "
                        "-> General Information -> Application ID."
                    )
                    return 2
                except (DiscordNotFound, InvalidPipe):
                    _safe_close(candidate)
                    if not waiting_logged:
                        log("Discord desktop app not detected. Open Discord and I'll connect automatically...")
                        waiting_logged = True
                    time.sleep(RECONNECT_DELAY)
                    continue
                except (PyPresenceException, OSError) as exc:
                    _safe_close(candidate)
                    log(f"Could not connect ({exc}). Retrying in {RECONNECT_DELAY:g}s...")
                    time.sleep(RECONNECT_DELAY)
                    continue
                rpc = candidate
                waiting_logged = False
                last_send = 0.0
                not_before = 0.0
                pending = True
                log(
                    f"Connected to Discord over local IPC "
                    f"(application {client_id}, socket discord-ipc-{chosen_index})."
                )

            if not _connection_alive(rpc):
                log("Connection to Discord was lost (Discord closed or restarted). Reconnecting...")
                _safe_close(rpc)
                rpc = None
                continue

            if watcher is not None:
                changed = watcher.poll()
                if changed is not None:
                    try:
                        raw_reload = parse_config_bytes(changed, watcher.path.name)
                        raw_reload, reloaded_client_id = pop_client_id(raw_reload)
                        new_activity = build_activity_from_config(raw_reload, args)
                    except ConfigError as exc:
                        log(f"Config error: {exc} (keeping the current presence)")
                    else:
                        activity = new_activity
                        pending = True
                        not_before = 0.0
                        log("Config reloaded.")
                        if not config_id_fixed_by_cli_or_env:
                            if reloaded_client_id in (None, ""):
                                log(
                                    f'Note: "client_id" was removed from the config; '
                                    f"still using {client_id} until restart."
                                )
                            elif str(reloaded_client_id).strip() != client_id:
                                log(
                                    f'Note: "client_id" changed in the config; restart the tool '
                                    f"to switch to {reloaded_client_id}."
                                )

            now = time.monotonic()
            throttled = last_send != 0.0 and (now - last_send) < MIN_UPDATE_INTERVAL
            pending_due = pending and not throttled
            refresh_due = (
                not pending and last_send != 0.0 and (now - last_send) >= REFRESH_INTERVAL
            )
            if (pending_due or refresh_due) and now >= not_before:
                was_pending = pending
                try:
                    kwargs = build_update_kwargs(
                        activity, base_start_ms=base_start_ms, party_id=party_id
                    )
                    rpc.update(**kwargs)
                except ConfigError as exc:
                    log(f"Config error: {exc}")
                    pending = False
                except ServerError as exc:
                    log(f"Discord rejected the activity: {exc}")
                    pending = True
                    last_send = time.monotonic()
                    not_before = last_send + SERVER_ERROR_BACKOFF
                except (PipeClosed, ResponseTimeout, BrokenPipeError, ConnectionResetError, OSError) as exc:
                    log(f"Lost connection to Discord while updating ({exc}). Reconnecting...")
                    _safe_close(rpc)
                    rpc = None
                    continue
                except Exception as exc:  # pypresence can raise odd asyncio errors when the pipe dies
                    log(f"Update failed ({exc.__class__.__name__}: {exc}). Reconnecting...")
                    _safe_close(rpc)
                    rpc = None
                    continue
                else:
                    last_send = time.monotonic()
                    pending = False
                    not_before = 0.0
                    if not sent_once:
                        sent_once = True
                        log("Rich Presence is live. Press Ctrl+C to stop.")
                    elif was_pending:
                        log("Presence updated.")

            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        log("Stopping...")
    finally:
        if previous_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, previous_sigterm)
            except (ValueError, OSError, TypeError):
                pass
        if rpc is not None:
            _shutdown(rpc)
            log("Presence cleared. Bye!")
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # 1. Load the config file (explicit --config, or ./presence.json if present).
    config_path: Path | None = None
    config_bytes: bytes | None = None
    config_raw: dict[str, Any] = {}
    if args.config is not None:
        config_path = Path(args.config).expanduser()
        try:
            config_bytes = config_path.read_bytes()
        except OSError as exc:
            print(f"error: cannot read config file {config_path}: {exc.strerror or exc}", file=sys.stderr)
            return 2
        try:
            config_raw = parse_config_bytes(config_bytes, str(config_path))
        except ConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    else:
        default_path = Path(DEFAULT_CONFIG_NAME)
        if default_path.is_file():
            config_path = default_path
            try:
                config_bytes = config_path.read_bytes()
                config_raw = parse_config_bytes(config_bytes, str(config_path))
            except (OSError, ConfigError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2

    # 2. Resolve the Application ID: --client-id > $DISCORD_CLIENT_ID > config.
    config_without_id, config_client_id = pop_client_id(config_raw)
    env_client_id = os.environ.get("DISCORD_CLIENT_ID", "").strip()
    id_from_cli_or_env = False
    client_id: str | None = None
    try:
        if args.client_id is not None:
            client_id = normalize_client_id(args.client_id, "--client-id")
            id_from_cli_or_env = True
        elif env_client_id:
            client_id = normalize_client_id(env_client_id, "DISCORD_CLIENT_ID")
            id_from_cli_or_env = True
        elif config_client_id not in (None, ""):
            client_id = normalize_client_id(config_client_id, "config client_id")
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if client_id is None:
        print(
            "error: no Discord Application ID provided.\n"
            "  Pass --client-id <ID>, set DISCORD_CLIENT_ID, or put \"client_id\" in presence.json.\n"
            "  Create a free application at https://discord.com/developers/applications\n"
            "  and copy General Information -> Application ID (not the client secret).",
            file=sys.stderr,
        )
        return 2

    # 3. Merge CLI flags over the config and validate the activity.
    try:
        activity = build_activity_from_config(config_without_id, args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if config_path is not None:
        log(f"Using config: {config_path}")

    if args.dry_run:
        preview = preview_payload(
            client_id,
            activity,
            base_start_ms=int(time.time() * 1000),
            party_id="dry-run",
        )
        print("Dry run: nothing was sent to Discord. This is the activity that would be set:")
        print(json.dumps(preview, indent=2, ensure_ascii=False))
        return 0

    if args.socket is not None:
        sockets = available_ipc_sockets()
        if sockets and all(index != args.socket for index, _ in sockets):
            available = ", ".join(f"discord-ipc-{index}" for index, _ in sockets)
            print(
                f"error: --socket {args.socket}: discord-ipc-{args.socket} does not exist. "
                f"Discord is listening on: {available}.",
                file=sys.stderr,
            )
            print(
                "  Sockets are numbered by account; discord-ipc-0 is usually your main account.",
                file=sys.stderr,
            )
            return 2

    watcher: ConfigWatcher | None = None
    if config_path is not None and not args.no_watch:
        digest = hashlib.sha256(config_bytes).hexdigest() if config_bytes is not None else None
        watcher = ConfigWatcher(config_path, initial_digest=digest)
        log("Live reload is on: edit the config file while this runs to update your presence.")

    return run_presence(
        client_id=client_id,
        activity=activity,
        watcher=watcher,
        args=args,
        config_id_fixed_by_cli_or_env=id_from_cli_or_env,
    )


if __name__ == "__main__":
    sys.exit(main())
