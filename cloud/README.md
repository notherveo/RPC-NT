# RPC-NT Cloud — 24/7 Rich Presence from a VPS (official Social SDK)

Run your Discord Rich Presence 24/7 from an always-on Linux VPS, without keeping
your PC or the Discord desktop app open.

It works the same way Roxy RPC Pro and Discord games do:

1. You create your own Discord **Application**.
2. You click **Authorize** once on Discord's real consent screen (OAuth2, PKCE).
   The app gets a scoped OAuth token for **only** `openid sdk.social_layer_presence`
   — no password, no raw user token, no self-bot, no friends/messages permissions.
3. `rpc-cloud` connects headlessly with the **official Discord Social SDK**
   (`Client::Connect`) and calls `UpdateRichPresence()` on a loop. Access tokens
   are refreshed automatically (they last ~7 days) and `cloud/tokens.json` keeps
   the rotated tokens.

> ⚠️ **Read the risk note at the bottom before using this.** It is low-risk and
> uses official Discord pieces, but server-side rich presence is not an officially
> documented use of the Social SDK, so nothing is guaranteed forever.

---

## What you need

- A VPS: **Linux x64**, glibc 2.31+ (the SDK minimum), with `cmake` 3.16+, a
  **C++20** compiler (e.g. `g++` 11+), `git`, and outbound internet. Ubuntu
  22.04/24.04 LTS or Debian 12+ is the easiest choice. (Linux support in the
  Social SDK is marked *Experimental* by Discord.)
- Your existing Discord Application ID — you can reuse the one in `presence.json`.
- About 5 minutes in the [Discord Developer Portal](https://discord.com/developers/applications).

## 1. Enable the Discord Social SDK for your app

The Social SDK binaries are only downloadable while logged into the Developer Portal.

1. Open your app at <https://discord.com/developers/applications>.
2. In the sidebar, open **Discord Social SDK → Getting Started**.
3. Fill out the short form (game/app details) and click **Submit**. Once enabled,
   a **Downloads** link appears under **Discord Social SDK**.
4. On the app's **OAuth2** page:
   - Enable **Public Client** (needed for PKCE + refresh without a client secret).
   - Add this redirect URI exactly: `http://127.0.0.1:53682/callback`
   - Save changes.
5. Go to **Discord Social SDK → Downloads**, pick the latest version, and
   download the **C++** archive for **Linux** (x64).

You do **not** need a bot token, bot user, or any bot permissions for this.

## 2. Pull the repo on your VPS and place the SDK

```bash
sudo git clone https://github.com/notherveo/RPC-NT.git /opt/RPC-NT
sudo chown -R "$USER":"$USER" /opt/RPC-NT
cd /opt/RPC-NT
```

(Running as root/`$USER` is fine for setup; the systemd unit below runs as your
normal user.)

Copy the Social SDK archive to the VPS and unzip it so the layout is:

```text
cloud/lib/discord_social_sdk/include/discordpp.h
cloud/lib/discord_social_sdk/include/cdiscord.h
cloud/lib/discord_social_sdk/lib/release/libdiscord_partner_sdk.so
```

Example (adjust the zip filename/path):

```bash
mkdir -p cloud/lib
unzip ~/discord_social_sdk_linux.zip -d cloud/lib
# make sure cloud/lib/discord_social_sdk/... exists; if the zip unpacked
# directly into cloud/lib/, move it into cloud/lib/discord_social_sdk/.
```

The SDK archive is not committed to this repo (it's Discord's binary download).

## 3. Create your config on the VPS

`presence.json` is gitignored (it holds your Application ID / custom presence).
Copy the example and fill in your Application ID and text:

```bash
cp presence.example.json presence.json
nano presence.json
```

All the fields work like the local [RPC-NT config](../README.md#config-reference-presencejson):
`details`, `state`, `large_image`, `small_image`, `buttons`, `party_size`,
`elapsed`, `activity_type`, `status_display_type`, URLs, etc. Editing
`presence.json` later while `rpc-cloud` is running reloads live (rate-limited
by Discord to once per 15 s).

Two Social SDK differences from the local tool:

- The title line ("Playing **App Name**") comes from your application's name in
  the Developer Portal on most client surfaces. You can also set `"name"` in
  `presence.json` (calls `activity.SetName`), though Discord's Social SDK may
  override it with the Developer Portal app name.
- The SDK docs note that only the `playing` activity type is really used by
  Social SDK integrations; other `activity_type` values are still sent, but may
  render as "Playing".

## 4. Authorize once (`auth.py`)

Run from the repo root on the VPS (Python 3.9+, standard library only):

```bash
python3 cloud/auth.py
```

It prints a `https://discord.com/oauth2/authorize?...` URL:

1. Open it in the browser on your PC/phone (you're not typing any password into
   the script — it's Discord's real screen).
2. Sign in if needed and click **Authorize**. The consent screen should only
   list the social/activity permissions for your own app (this is the same kind
   of modal Roxy shows).
3. Your browser redirects to `http://127.0.0.1:53682/callback?code=...&state=...`
   which will *fail to load* on the VPS — that's expected.
4. Copy the **full URL** from the address bar and paste it into the script.

It exchanges the code and writes `cloud/tokens.json` with mode `600`.

> **Keep `cloud/tokens.json` private.** It is gitignored. Anyone with it can
> update your activity (only the scopes you granted) until you revoke the app.
> If using a private repo/fork, never commit it. Never share it.

To revoke later: Discord **User Settings → Authorized Apps → your app → Deauthorize**,
then stop the service and delete `cloud/tokens.json` (or re-run `auth.py`).

## 5. Build

```bash
cd cloud
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j
```

This produces `cloud/build/rpc-cloud` and copies the SDK `.so` next to it
(executable-relative `$ORIGIN` rpath, so you can run it from anywhere).

If CMake can't find the SDK, pass its location explicitly:
`cmake -S . -B build -DDISCORD_SDK_ROOT=/path/to/discord_social_sdk`

## 6. Run

From the repo root:

```bash
./cloud/build/rpc-cloud --config presence.json --tokens cloud/tokens.json
```

Expected log:

```text
[rpc-cloud] Starting headless Rich Presence (application 123...).
[rpc-cloud] Token accepted, connecting to Discord...
[rpc-cloud] Connection status: Connecting
[rpc-cloud] Connection status: Connected
[rpc-cloud] Connection status: Ready
[rpc-cloud] Connected to Discord as your authorized user. Applying Rich Presence...
[rpc-cloud] Rich Presence is live. Press Ctrl+C to stop.
```

Verify: **completely quit Discord on your PC**, then view your profile from
another account/phone — the activity card should still be there.

Useful options:

| Flag | Meaning |
| --- | --- |
| `--config PATH` | presence JSON (default `presence.json`) |
| `--tokens PATH` | tokens file (default `cloud/tokens.json`) |
| `--client-id ID` | override `client_id` from config |
| `--status online\|idle\|dnd\|invisible` | also set your Discord status while connected (optional; default leaves it alone) |
| `--verbose` | print SDK info logs (useful for debugging) |

Tokens refresh automatically ~5 minutes before expiry and whenever the SDK says
the token is expiring. `cloud/tokens.json` is rewritten (0600) with the new
rotated tokens. If the refresh token gets revoked/expired, the process exits
with code 2 and tells you to run `python3 cloud/auth.py` again.

## 7. Keep it running with systemd

Edit `cloud/deploy/rpc-cloud.service` (User, paths), then:

```bash
sudo cp cloud/deploy/rpc-cloud.service /etc/systemd/system/rpc-cloud.service
sudo nano /etc/systemd/system/rpc-cloud.service   # set User= and paths
sudo systemctl daemon-reload
sudo systemctl enable --now rpc-cloud
systemctl status rpc-cloud
journalctl -u rpc-cloud -f
```

`Restart=on-failure` restarts on crashes/network errors. The unit also sets
`RestartPreventExitStatus=2`, so if `auth.py` must be run again (revoked or
invalid OAuth tokens) the service stops cleanly instead of spamming Discord.

## Troubleshooting

- **CMake says `discordpp.h` or the SDK library was not found**
  - Check the layout is `cloud/lib/discord_social_sdk/include/discordpp.h` and
    `cloud/lib/discord_social_sdk/lib/release/libdiscord_partner_sdk.so`, or
    pass `-DDISCORD_SDK_ROOT=/path/to/discord_social_sdk`.
- **`libdiscord_partner_sdk.so: cannot open shared object file`**
  - Re-run the build so the `.so` is copied next to `rpc-cloud`, check with
    `ldd cloud/build/rpc-cloud`, or run with
    `LD_LIBRARY_PATH=cloud/lib/discord_social_sdk/lib/release`.
- **`GLIBC_2.xx not found` when starting**
  - The VPS OS is too old for the SDK; use Ubuntu 20.04+ / Debian 11+ (or newer).
- **`auth.py` fails with `invalid_client` / `invalid_grant` / `redirect_uri`**
  - Make sure **Public Client** is enabled on the OAuth2 page (or pass
    `--client-secret` for a confidential app), the redirect URI
    `http://127.0.0.1:53682/callback` is listed exactly, and **Discord Social
    SDK** is enabled for the app. If a token was already revoked, re-run
    `python3 cloud/auth.py`.
- **Service exits with code 2**
  - The refresh token was revoked/expired (or the account was actioned).
    Check Discord **User Settings → Authorized Apps**, then re-run
    `python3 cloud/auth.py` and `sudo systemctl restart rpc-cloud`.
- **Connected, but you see no activity card**
  - Make sure activity sharing is enabled in Discord (same setting as the local
    tool), your status isn't invisible, and try `--status online` once. If you
    only see it in some places, remember Rich Presence is an activity card, not
    a Custom Status. Run with `--verbose` and watch `journalctl -u rpc-cloud -f`.
- **Activity updates seem slow**
  - Discord rate-limits presence updates (~1 per 15 s); config edits are queued
    and sent as soon as allowed.

---

## How it differs from the local tool

| | Local `rpc_nt.py` | Cloud `rpc-cloud` |
| --- | --- | --- |
| Where it runs | Your PC next to Discord desktop | Any Linux VPS |
| Discord desktop needed | Yes | No |
| Auth | None (local IPC) | OAuth2 user consent, minimal presence scopes |
| 24/7 with PC off | No | Yes (VPS stays on) |
| Token stored | None | Scoped OAuth token in `cloud/tokens.json` |
| Transport | Local IPC `SET_ACTIVITY` | Official Social SDK (`Client::Connect` + `UpdateRichPresence`) |

## Risk / ToS note

- **Not a self-bot.** There is no user-token gateway connection, no QR login, no
  password. This uses Discord's official Social SDK and the same OAuth consent
  screen as games/Roxy RPC Pro. The scopes requested are only the default
  presence scopes (`openid sdk.social_layer_presence`), not friends list,
  messages, or bot permissions.
- **Still a gray area / unofficial use.** Discord documents the Social SDK for
  native apps/games running on the player's device; running the SDK headlessly
  on a VPS is the undocumented "headless session" pattern (see discord-api-docs
  discussion #8760). Roxy RPC Pro ships this exact architecture commercially,
  which suggests Discord tolerates it, but Discord could change SDK behavior or
  restrict it at any time. Linux Social SDK support itself is labeled
  *Experimental*.
- **Ban risk is low but not zero.** You are authorizing your own app for your
  own account with real Discord consent. Don't use it to spam invites, automate
  messages/friends, run many accounts, or resell it as a bot service. Use at
  your own risk and comply with the [Discord Social SDK Terms](https://support-dev.discord.com/hc/en-us/articles/30225844245271-Discord-Social-SDK-Terms)
  and Discord's Terms of Service.
- If you want **zero** third-party/SDK gray-area risk, keep using the local
  `rpc_nt.py` on a machine that stays on — that path is documented and
  token-free.
