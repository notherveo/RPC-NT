#!/usr/bin/env python3
"""One-time OAuth2 (PKCE) authorization for RPC-NT Cloud.

This is the same "legit authorize" flow games/Activities use: you approve your
own Discord application in the real Discord consent screen, and we save the
resulting scoped OAuth tokens for rpc-cloud. No password, no user token, no
self-bot.

Requires on the Discord app (Developer Portal):
  - Discord Social SDK enabled
  - Public Client enabled on the OAuth2 page
  - The redirect URI below registered on the OAuth2 page

Uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

DEFAULT_REDIRECT_URI = "http://127.0.0.1:53682/callback"
SCOPES = "openid sdk.social_layer_presence"
TOKEN_URL = "https://discord.com/api/v10/oauth2/token"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
APP_ID_KEY = "client_id"


def log(msg: str) -> None:
    print(f"[rpc-cloud auth] {msg}", flush=True)


def die(msg: str, code: int = 1) -> None:
    print(f"[rpc-cloud auth] ERROR: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(code)


def read_client_id(config_path: Path, override: str | None) -> str:
    if override:
        value = override.strip()
    else:
        if not config_path.exists():
            die(
                f"config not found: {config_path}\n"
                "Pass --client-id YOUR_APPLICATION_ID or create presence.json first."
            )
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            die(f"could not parse {config_path}: {exc}")
        raw = data.get(APP_ID_KEY) if isinstance(data, dict) else None
        if raw is None:
            die(
                f'"{APP_ID_KEY}" is missing from {config_path}. '
                "Pass --client-id or add it to the config."
            )
        value = str(raw).strip()
    if not value.isdigit():
        die(
            "Application ID must be a numeric ID (General Information -> Application ID), "
            "not a client secret or token."
        )
    return value


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)  # 86 URL-safe chars, within 43-128
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def extract_code(pasted: str, expected_state: str) -> str:
    pasted = pasted.strip()
    if not pasted:
        die("nothing pasted.")
    if pasted.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(pasted)
        params = urllib.parse.parse_qs(parsed.query)
        if "error" in params:
            desc = params.get("error_description", [""])[0]
            die(f"Discord returned an error: {params['error'][0]} {desc}".strip())
        state = params.get("state", [""])[0]
        if state and state != expected_state:
            die("state mismatch — this redirect URL is from a different auth attempt.")
        code = params.get("code", [""])[0]
        if not code:
            die("no ?code= found in that URL.")
        return code
    # Allow pasting the raw code value as a fallback.
    if pasted.startswith("code="):
        pasted = pasted.split("=", 1)[1]
    return pasted.split("&", 1)[0]


def post_token(data: dict[str, str]) -> dict:
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "RPC-NT-Cloud/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
            err = payload.get("error", raw)
            desc = payload.get("error_description", "")
        except Exception:  # noqa: BLE001
            err, desc = raw, ""
        hints = []
        if "invalid_client" in str(err) or "invalid_client" in desc:
            hints.append(
                "For a confidential app, pass --client-secret (or set DISCORD_CLIENT_SECRET), "
                "or enable 'Public Client' on the app's OAuth2 page."
            )
        if "redirect_uri" in desc:
            hints.append(
                f"Register this exact redirect URI on the OAuth2 page: {data.get('redirect_uri')}"
            )
        if "scope" in desc.lower() or "invalid_scope" in str(err):
            hints.append(
                "Make sure Discord Social SDK is enabled for your app and you approved "
                "the scopes on the consent screen."
            )
        msg = f"token request failed (HTTP {exc.code}): {err} {desc}".strip()
        if hints:
            msg += "\n  " + "\n  ".join(hints)
        die(msg)
    except urllib.error.URLError as exc:
        die(f"could not reach Discord: {exc.reason}")


def save_tokens(path: Path, payload: dict, client_id: str) -> None:
    expires_in = int(payload.get("expires_in", 0) or 0)
    tokens = {
        "client_id": client_id,
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token", ""),
        "token_type": payload.get("token_type", "Bearer"),
        "scope": payload.get("scope", SCOPES),
        "expires_at": int(time.time()) + expires_in,
        "expires_in": expires_in,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except (AttributeError, OSError):
        pass
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(tokens, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Authorize RPC-NT Cloud once and save scoped OAuth tokens.",
    )
    parser.add_argument(
        "--config",
        default=str(REPO_ROOT / "presence.json"),
        help="presence config to read client_id from (default: repo presence.json)",
    )
    parser.add_argument(
        "--tokens",
        default=str(SCRIPT_DIR / "tokens.json"),
        help="where to write tokens (default: cloud/tokens.json)",
    )
    parser.add_argument(
        "--client-id",
        default=None,
        help="Discord Application ID (overrides config / not needed if config has it)",
    )
    parser.add_argument(
        "--redirect-uri",
        default=DEFAULT_REDIRECT_URI,
        help=f"OAuth2 redirect URI registered on the app (default: {DEFAULT_REDIRECT_URI})",
    )
    parser.add_argument(
        "--client-secret",
        default=os.environ.get("DISCORD_CLIENT_SECRET", ""),
        help="only for confidential apps; public clients don't need it",
    )
    parser.add_argument(
        "--scope",
        default=SCOPES,
        help=f"OAuth2 scopes (default: {SCOPES!r}; keep it minimal)",
    )
    args = parser.parse_args(argv)

    client_id = read_client_id(Path(args.config).expanduser(), args.client_id)
    tokens_path = Path(args.tokens).expanduser()
    redirect_uri = args.redirect_uri

    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(16)

    params = {
        "response_type": "code",
        "client_id": client_id,
        "scope": args.scope,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "prompt": "consent",
    }
    url = f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}"

    print()
    log("Open this URL in a browser (on your PC/phone is fine) and click Authorize:")
    print()
    print(url)
    print()
    log("Only the scopes you see on the consent screen are granted:")
    log("  openid, sdk.social_layer_presence (profile + update activity status).")
    log("Your password / account token are never seen by this script.")
    print()
    log("After approving, Discord redirects to:")
    log(f"  {redirect_uri}?code=...&state=...")
    log("The page may fail to load on a headless VPS — that's expected.")
    log("Copy the FULL redirected URL from the browser address bar and paste it below.")
    print()

    try:
        pasted = input("Redirect URL (or code): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        die("cancelled.")

    code = extract_code(pasted, state)

    form = {
        "client_id": client_id,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    if args.client_secret:
        form["client_secret"] = args.client_secret

    log("Exchanging authorization code for tokens...")
    payload = post_token(form)
    if "access_token" not in payload:
        keys = ", ".join(sorted(payload)) if isinstance(payload, dict) else type(payload).__name__
        die(f"Discord did not return an access_token (response keys: {keys}).")
    if not payload.get("refresh_token"):
        log("Warning: Discord did not return a refresh_token; 24/7 refresh may not work.")

    save_tokens(tokens_path, payload, client_id)
    log(f"Saved OAuth tokens to {tokens_path} (permissions 600).")
    log("Keep that file private — anyone with it can update your activity while valid.")
    log("Next: build cloud/ and run rpc-cloud. See cloud/README.md.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
