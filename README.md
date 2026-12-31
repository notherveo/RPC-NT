# RPC-NT — token-free Discord Rich Presence

A small Python tool that shows a custom Rich Presence on your Discord profile
**without ever asking for your Discord account token or bot token**.

It works the same way games, Spotify and VS Code do: it connects to your
locally running **Discord desktop** app over its IPC socket (the official
"Rich Presence without authentication" path) using a free **Application ID**
from the Discord Developer Portal. Nothing is logged in, no token is stored,
and nothing leaves your machine except the presence Discord itself publishes.

> Discord's own docs: [Rich Presence Without Authentication](https://docs.discord.com/developers/discord-social-sdk/development-guides/setting-rich-presence)
> and [RPC over IPC](https://docs.discord.com/developers/topics/rpc).

---

## What you need

- **Discord desktop app** running on the same computer (the web/browser
  version can't host Rich Presence).
- Activity sharing enabled in Discord: **Settings → Activity Privacy** →
  enable sharing your current activity / "Display current activity as a status
  message" (the wording varies slightly between Discord versions).
- **Python 3.9+**.
- A **Discord Application ID** — free, takes ~30 seconds to create (below).

## Setup (once)

### 1. Get an Application ID

1. Open <https://discord.com/developers/applications> and click **New Application**.
2. Give it a name — **this is the title Discord shows** (e.g. "Coding" or
   whatever you want people to see; you can rename it later).
3. On **General Information**, copy the **Application ID** (a long number).
   Do **not** copy the Client Secret / Public Key — those are not used and
   shouldn't be shared.

### 2. (Optional) Add images

In your application: **Rich Presence → Art Assets → Add Image(s)**. Upload a
square PNG (e.g. 1024×1024) and give it an asset key like `icon` or
`python`. Use that key in `large_image` / `small_image`. Newly uploaded
assets can take a few minutes to appear. Image fields also accept direct
`https://` image URLs on current Discord builds.

### 3. Install dependencies

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

(A `.venv` with `pypresence` is already set up in this project folder, so you
can skip this step if you're using the bundled one.)

### 4. Create your config

```bash
cp presence.example.json presence.json
```

Edit `presence.json` and replace `YOUR_APPLICATION_ID` with your Application
ID. Adjust the text, buttons, and optional image keys.

## Run it

```bash
.venv/bin/python rpc_nt.py --config presence.json
```

- The presence appears immediately and stays while the tool is running.
- **Edit `presence.json` while it runs** and it reloads live (updates are
  rate-limited by Discord to once every 15 seconds).
- If Discord restarts or quits and reopens, the tool reconnects on its own.
- Press **Ctrl+C** to clear the presence and exit.

You can also pass everything on the command line (no config file needed):

```bash
.venv/bin/python rpc_nt.py \
  --client-id YOUR_APPLICATION_ID \
  --details "Coding in Python" \
  --state "Building something cool" \
  --large-image icon --large-text "My icon" \
  --button "GitHub=https://github.com/"
```

Or keep the ID in an environment variable:

```bash
export DISCORD_CLIENT_ID=YOUR_APPLICATION_ID
.venv/bin/python rpc_nt.py --details "Coding" --state "In RPC-NT"
```

Useful flags:

| Flag | What it does |
| --- | --- |
| `--dry-run` | Validate everything and print the activity as JSON **without** connecting to Discord. |
| `--type playing\|listening\|watching\|competing` | The verb before the title ("Playing …", "Listening to …"). |
| `--display name\|state\|details` | Which text shows next to your name in the member list (default `name` = app name). |
| `--button "Label=https://…"` | Add up to 2 link buttons (repeat the flag). |
| `--party-size 1/4` | Shows "(1 of 4)" — `playing` activities only. |
| `--no-elapsed` | Hide the elapsed timer. |
| `--no-watch` | Don't live-reload the config file. |
| `--config PATH` | Use a specific config file (default: `./presence.json` if present). |
| `--socket N` | Which Discord IPC socket to use (`discord-ipc-N`). Default: lowest available (`discord-ipc-0`, usually your main account). Only needed when several Discord accounts are logged in at once — see below. |

Run `.venv/bin/python rpc_nt.py --help` for the full list.

### Several Discord accounts logged in at once

Newer Discord desktop builds let multiple accounts be logged in at the same
time. Each account gets its **own** local socket, in account order:

- `discord-ipc-0` → your first / main account
- `discord-ipc-1` → second account, `discord-ipc-2` → third, and so on

RPC-NT always connects to the **lowest-numbered** socket it finds, so by
default your presence goes to `discord-ipc-0`. If your main account is on a
different socket, pick it explicitly:

```bash
.venv/bin/python rpc_nt.py --config presence.json --socket 1
```

The startup log tells you which socket is in use:
`Connected to Discord over local IPC (application …, socket discord-ipc-0).`
If you pass `--socket N` for a socket Discord isn't listening on, the tool
exits with an error listing the sockets that do exist.

## Config reference (`presence.json`)

All fields except `client_id` are optional; empty strings are treated as "not
set". CLI flags override config values.

| Field | Type / limit | Notes |
| --- | --- | --- |
| `client_id` | numeric ID | Required unless passed via `--client-id` or `DISCORD_CLIENT_ID`. |
| `activity_type` | `"playing"`, `"listening"`, `"watching"`, `"competing"` | Default `"playing"`. |
| `status_display_type` | `"name"`, `"state"`, `"details"` | Default `"name"` (your app's name). |
| `name` | string, ≤ 256 chars | Optional activity name override. Discord may ignore this for unverified apps — renaming the app in the portal is the reliable way to change the title. |
| `details` | string, ≤ 128 UTF-8 bytes, 2+ chars | Top line. |
| `details_url` | http(s) URL, ≤ 256 chars | Makes `details` clickable. Requires `details`. |
| `state` | string, ≤ 128 UTF-8 bytes, 2+ chars | Second line. |
| `state_url` | http(s) URL, ≤ 256 chars | Makes `state` clickable. Requires `state`. |
| `large_image` | asset key or image URL, ≤ 256 chars | Key from Art Assets, or `https://…`. |
| `large_text` | string, ≤ 128 UTF-8 bytes, 2+ chars | Tooltip for the large image. Requires `large_image`. |
| `large_url` | http(s) URL, ≤ 256 chars | Makes the large image clickable. Requires `large_image`. |
| `small_image` | asset key or image URL, ≤ 256 chars | Small overlay image. |
| `small_text` | string, ≤ 128 UTF-8 bytes, 2+ chars | Tooltip for the small image. Requires `small_image`. |
| `small_url` | http(s) URL, ≤ 256 chars | Makes the small image clickable. Requires `small_image`. |
| `buttons` | list of up to 2 `{"label", "url"}` | Label 2–31 UTF-8 bytes; URL ≤ 512 chars, http(s). |
| `party_size` | `[current, max]` | Whole numbers ≥ 1, `current ≤ max`; only with `playing`. |
| `elapsed` | `true` / `false` | Default `true`: shows elapsed time since you started the tool. |

Text limits are counted in **UTF-8 bytes** (emoji take 4 bytes each), which is
how Discord measures them. URLs missing a scheme get `https://` added
automatically. Unknown fields and typos are rejected with a hint.

## Where your presence appears

Rich Presence is an **activity card**, not the "Custom Status" text box. With the
example config it looks roughly like this on your profile popout (click your
avatar → **Profile**, or right-click your name in a server → **Profile**):

```
PLAYING
┌──────────┐   blink                        <- your app's name in the portal
│  image   │   Coding in Python             <- details
│          │   Building something cool      <- state
└──────────┘   00:12 elapsed                <- elapsed timer
              [ RPC docs ]  [ Example ]     <- buttons (best viewed by others)
```

- In a server's member list it shows the field chosen with `--display` /
  `status_display_type` (here: `Coding in Python`) under your name, depending
  on Discord's activity settings.
- It is **not** shown in the bottom-left status / Custom Status text.
- While your status is **Invisible**, activity is shown to nobody. Activity
  sharing must also be enabled (see below).

## Cloud / VPS (24/7, official Social SDK)

Want the presence to stay on when your PC and Discord desktop app are off?
There is an optional `cloud/` client that runs headlessly on a Linux VPS using
Discord's **official Social SDK**, authorized once through Discord's normal
OAuth2 consent screen (minimal `openid sdk.social_layer_presence` scopes — no
password, no account token, no self-bot).

It needs a few one-time steps in the Developer Portal (enable **Discord Social
SDK**, enable **Public Client**, download the Linux SDK archive) and a quick
build. Full walkthrough, systemd unit, and the honest risk/ToS note are in
**[`cloud/README.md`](cloud/README.md)**.

Quick summary once you're on the VPS:

```bash
# 1. Developer Portal: enable Social SDK + Public Client, add redirect URI
#    http://127.0.0.1:53682/callback, download Linux SDK -> cloud/lib/discord_social_sdk/
# 2. Config + one-time authorization
cp presence.example.json presence.json   # edit: your Application ID + text
python3 cloud/auth.py                    # approve in browser, paste redirect URL
# 3. Build + run
cmake -S cloud -B cloud/build -DCMAKE_BUILD_TYPE=Release && cmake --build cloud/build -j
./cloud/build/rpc-cloud --config presence.json --tokens cloud/tokens.json
```

`cloud/tokens.json`, `cloud/lib/`, `cloud/build/`, and `presence.json` are all
gitignored. Only run this on your own account — using it for spam, automation,
or multiple accounts is not intended and is against Discord's terms.

## Troubleshooting

- **Nothing shows up**
  - Are you using the **Discord desktop app** (not the browser)? Is it
    actually running while `rpc_nt.py` runs? The log should say
    `Connected to Discord over local IPC`.
  - **Multiple accounts logged in?** Check the `socket discord-ipc-N` part of
    the log. If it isn't the account you're looking at, restart with
    `--socket N` (0 = first/main account, 1 = second, …). This is the most
    common cause: the presence is showing on another logged-in account.
  - Check **Settings → Activity Privacy** — activity sharing / "Display
    current activity as a status message" must be enabled. Some privacy
    settings hide activities from others; check your own profile popout.
  - Try fully quitting and reopening Discord after creating a new application
    or uploading new art assets.
  - Run with `--dry-run` first to confirm your config is valid.
- **`Discord rejected the Application ID (Invalid Client ID)`**
  - You copied the wrong value. Use **General Information → Application ID**
    (digits only), not the Client Secret, Public Key, or bot token.
- **`Discord desktop app not detected`**
  - The tool is waiting — open the Discord desktop app and it will connect
    automatically. It retries every few seconds.
- **Images don't show**
  - The asset key must match the name in **Rich Presence → Art Assets**
    (not necessarily the filename). New assets can take a few minutes.
  - Image URLs must be publicly reachable `https://` links; some hosts/CDNs
    (including Discord's own CDN) may not render.
- **`Config error: ... (keeping the current presence)`**
  - You edited `presence.json` into something invalid while running — fix the
    JSON and save again; the old presence stays until then.
- **Updates feel slow**
  - That's Discord: activity updates are rate-limited (about once per 15 s).
    The tool queues your latest change and sends it as soon as allowed.

## Why this is safe (and why no token is needed)

Discord exposes a local IPC endpoint (`discord-ipc-0` … `discord-ipc-9`) in
your user temp directory on macOS/Linux (a named pipe on Windows). Applications
identify themselves with an Application ID and send `SET_ACTIVITY` frames over
that local socket; the running Discord client handles everything else.

- No Discord login, user token, bot token, or OAuth flow is involved.
- `rpc_nt.py` only talks to a local socket; it makes no network requests of
  its own.
- Using a user token in third-party tools is against Discord's Terms of
  Service — this tool deliberately avoids that design entirely.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

The suite includes unit tests for config validation plus end-to-end tests
that run the real CLI against a temporary fake Discord IPC socket (handshake,
`SET_ACTIVITY` payloads, live config reload, bad-config handling, reconnect
after Discord restarts, and clean shutdown). No real Discord app or token is
needed for the tests.

## Project layout

```
rpc_nt.py                 the tool (single file)
presence.example.json     starter config — copy to presence.json
requirements.txt          pypresence
tests/                    unit + fake-IPC integration tests
cloud/                    optional 24/7 VPS client (Discord Social SDK + OAuth, C++20)
  auth.py                 one-time OAuth2 PKCE helper (stdlib only)
  src/main.cpp            headless Rich Presence client
  CMakeLists.txt          builds rpc-cloud (expects SDK in cloud/lib/discord_social_sdk)
  deploy/rpc-cloud.service  systemd unit
  README.md               full VPS setup, ban-risk / ToS notes
```
