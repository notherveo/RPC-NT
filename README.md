# RPC-NT

Token-free Discord Rich Presence — no user token, no bot token, no password.

> # Free 24/7 Hosting — Join `/blush`
> Don't want to keep your PC on or rent a VPS?  
> **Host your Rich Presence 24/7 for free with bloom** — authorized via official Discord OAuth2 (zero user token, zero password), managed live inside Discord with `/panel`.
>
> **[→ Join /blush for Free Hosting](https://discord.gg/bJwEeK4wuZ)** &nbsp;&nbsp;|&nbsp;&nbsp; **[bloom.theveo.wtf](https://bloom.theveo.wtf)**

---

## Local Setup (PC / Mac)

Runs over Discord's local IPC socket using a free **Application ID** from the [Discord Developer Portal](https://discord.com/developers/applications) (desktop app required; enable **Settings → Activity Privacy**).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp presence.example.json presence.json   # set your numeric client_id
.venv/bin/python rpc_nt.py --config presence.json
```

Editing `presence.json` reloads live (Discord rate-limits updates to once every 15 s). Press **Ctrl+C** to exit.

### CLI flags

| Flag | Description |
| --- | --- |
| `--dry-run` | Validate config and print JSON without connecting. |
| `--type playing\|listening\|watching\|competing` | Activity verb. |
| `--display name\|state\|details` | Field shown in the member list. |
| `--button "Label=https://…"` | Add up to 2 link buttons (repeatable). |
| `--party-size 1/4` | Party count (`playing` only). |
| `--no-elapsed` | Hide elapsed timer. |
| `--no-watch` | Disable live config reload. |
| `--config PATH` | Config file path (default: `./presence.json`). |
| `--socket N` | IPC socket index (`discord-ipc-N`) for multi-account desktop setups. |

## Config (`presence.json`)

| Field | Limit / notes |
| --- | --- |
| `client_id` | Numeric Application ID (required). |
| `activity_type` | `"playing"`, `"listening"`, `"watching"`, `"competing"`. |
| `status_display_type` | `"name"`, `"state"`, `"details"`. |
| `name` | Optional title override (≤ 256 chars). |
| `details` / `state` | Text lines (≤ 128 UTF-8 bytes, 2+ chars). |
| `details_url` / `state_url` | Clickable underlined URLs (requires matching text). |
| `large_image` / `small_image` | Art Asset key or direct non-Discord `https://` URL (≤ 256 chars). |
| `large_text` / `small_text` | Hover tooltips (requires matching image). |
| `large_url` / `small_url` | Clickable image URLs (requires matching image). |
| `buttons` | Up to 2 `{"label", "url"}` (label 2–31 bytes, URL ≤ 512 chars). |
| `party_size` | `[current, max]` (`playing` only). |
| `elapsed` | `true` / `false` (default `true`). |

## Self-Host 24/7 (VPS)

Optional headless C++ client using the official **Discord Social SDK** (`openid sdk.social_layer_presence`). Full guide in [`cloud/README.md`](cloud/README.md).

```bash
cp presence.example.json presence.json
python3 cloud/auth.py
cmake -S cloud -B cloud/build -DCMAKE_BUILD_TYPE=Release && cmake --build cloud/build -j
./cloud/build/rpc-cloud --config presence.json --tokens cloud/tokens.json
```

*(Don't want to manage a VPS? **[Join /blush](https://discord.gg/bJwEeK4wuZ)** for free 24/7 hosting.)*

## Troubleshooting

- **Nothing shows up:** Use the Discord desktop app (not browser), enable **Activity Privacy**, or pass `--socket N` if multiple accounts are open.
- **Images don't show:** Use an Art Asset key or a direct public image URL (Discord CDN attachment links don't work in Rich Presence).
- **Buttons hidden:** Check your profile from another account — Discord hides your own RPC buttons on some activity types.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Layout

```text
rpc_nt.py                 local IPC client
presence.example.json     starter config
requirements.txt          pypresence
tests/                    unit + fake-IPC tests
cloud/                    optional 24/7 VPS client (Social SDK, C++20)
```
