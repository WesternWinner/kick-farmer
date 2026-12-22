# Kick Farmer

Farms Kick drops, daily rewards and viewer XP around the clock, and shows everything in a local
dashboard at <http://127.0.0.1:8787/>.

- **No video, no browser while farming.** Kick credits watch time from "watch" events on its
  presence websocket. The farmer sends exactly what the web player sends: one socket, a few small
  frames a minute. Expect ~0% CPU and a few tens of MB of RAM.
- **One stream at a time, by priority.** Kick splits drop minutes across streams watched at the
  same time, so watching two streams just halves each one. Order campaigns in the dashboard by
  drag-and-drop. A higher campaign takes over as soon as one of its streams goes live.
- **Switches on its own.** It re-checks the watched stream every minute and moves on when it
  goes offline, changes category, or restarts. A stream that gives no drop progress for 20
  minutes is skipped for 2 hours. With nothing to farm, it watches a followed or popular stream so
  XP and the daily reward keep counting.
- **Never miss a reward.** Finished drops and reward chests (daily, weekly, event cases) are
  claimed right away, or, if you'd rather claim them on Kick yourself, left for you
  and claimed just before they'd be lost (Settings → Claiming rewards).
- **XP tracking.** Level, time to the next level, and daily charts of watch time and XP, split
  into XP from watching and XP from rewards (Logs → Trends). History is kept in `data/xp_history.jsonl`.
- **Inventory.** One searchable, sortable list of your Kick emotes, badges and skins, the
  in-game drops Kick's own inventory leaves out (Rust skins and the like), and the Kick
  collection with what you're still missing.
- **Several accounts.** Add another Kick account with the faint **+** at the top of the dashboard.
  They farm at the same time, each with its own tab, settings, logs and inventory.
- **Widget mode.** Move the mouse over the left panel and click the small key at the top right of
  it to shrink the window to just that panel.

## Download and install

Go to the **[Releases page](../../releases/latest)** and download the file for your computer:

| Your computer | Download |
|---|---|
| Mac with Apple silicon (M1 or newer) | `KickFarmer-Mac-AppleSilicon.zip` |
| Older Intel Mac | `KickFarmer-Mac-Intel.zip` |
| Windows 10 or 11 | `KickFarmer-Windows.zip` |

Not sure which Mac? Apple menu → **About This Mac**. "Chip: Apple M…" is Apple silicon.

### Mac

1. Open the downloaded zip. Drag **Kick Farmer** into your **Applications** folder.
2. Double-click it. The first time, macOS says it can't verify the app (it isn't from the App
   Store). Click **Done**.
3. Open **System Settings → Privacy & Security**, scroll down, and click **Open Anyway** next to
   "Kick Farmer", then confirm. You only do this once.
4. A Kick sign-in window opens (Chrome, Brave or Edge must be installed). Sign in to your own
   Kick account. It closes by itself and farming starts.

### Windows

1. Right-click the downloaded zip → **Extract All…** and pick a folder you'll keep, such as
   Documents. (Don't run it from inside the zip.)
2. Open the **Kick Farmer** folder and double-click **Kick Farmer.exe**.
3. If Windows shows "Windows protected your PC", click **More info → Run anyway**. Once only.
4. Sign in to your Kick account in the Edge window that opens. It closes by itself.

### Using it

A droplet icon appears in the menu bar (Mac, top right) or the system tray (Windows, bottom
right; it may be under the **^** arrow). **Green** = farming, **grey** = paused or idle,
**amber** = waiting for you to sign in, **red** = signed out. Click it for the dashboard, pause,
and quitting. It starts by itself when you log in to your computer (turn that
off with **Open at login**). When a new version is out, the menu shows **Update available**.
Download it and replace the old app; your sign-in and settings are kept.

> Kick Farmer is an unofficial fan tool, not made or approved by Kick. Automated watching may be
> against Kick's rules, and Kick could restrict accounts that use it. Use it at your own risk.
> Your Kick password only ever goes into Kick's own sign-in page; the app keeps a login token
> on your computer and sends it nowhere except Kick.

## Run from source (macOS / Linux, Python 3.9+)

```bash
./setup.sh
```

```bash
./run.sh
```

On first run a separate browser window (Chrome, Brave or Edge, using its own profile in
`data/browser-profile`) opens on kick.com. **Sign in there yourself.** The farmer reads only the
`session_token` cookie over the local DevTools port and closes the window. You can also paste the
token by hand in the dashboard (DevTools → Application → Cookies → `session_token`).

### The desktop app (recommended)

`Kick Farmer.app` puts a droplet icon in the menu bar: green while farming, grey when paused or
idle, amber while waiting for you to sign in, red when signed out. Its menu shows what it's doing
and has Open Dashboard (the dashboard in its own window), Pause/Resume, Switch stream, Open at
login (on by default) and Quit. Opening the app again also shows the dashboard. It keeps the
computer from idle-sleeping while farming. Data lives in `~/Library/Application Support/kickfarm`.

Build it with `./build_app.sh` (output: `dist/Kick Farmer.app`), then drag it into Applications.

### Headless 24/7 service (alternative, macOS)

`./install_service.sh` installs a LaunchAgent with no menu-bar icon instead. Don't run both: they
share port 8787. Remove it with `./install_service.sh uninstall`.

## Campaigns that need a linked game account

Some campaigns (Arkheron, ROG Journey, Rust and others) only deliver the item once you link your
game account on the campaign's connect page. The dashboard marks these with a link. Minutes still
count while unlinked; turn on *Skip campaigns needing an unlinked game account* in Settings if
you'd rather not spend time on them.

## How it works

| What | Endpoint |
|---|---|
| Auth | `Authorization: Bearer <session_token>` on kick.com, web.kick.com and websockets.kick.com |
| Presence | `GET websockets.kick.com/viewer/v1/token` → `wss://websockets.kick.com/viewer/v1/connect?token=…`; handshake every 15s, ping every 30s, `tracking.user.watch.livestream` every 120s (from `/api/internal/settings/global`) |
| Drops | `web.kick.com/api/v1/drops/campaigns`, `/v1/drops/progress`, `POST /v1/drops/claim` |
| Daily reward | `/v1/gamification/challenges`, `POST /v1/gamification/challenges/{id}/claim` |
| XP | `/v1/gamification/user/level` |
| Inventory | `/v2/rewards` (with `obtained_at`; `/v1/rewards` as a fallback), `/v1/rewards/boxed`, `POST /v1/rewards/mark-unboxed`, `/v1/gamification/collectibles` |
| Streams | `/v1/livestreams?category_id=…`, `kick.com/api/v2/channels/{slug}/info` |

Kick's firewall blocks plain HTTP clients, so requests go through `curl_cffi` with a Chrome TLS
fingerprint. Protocol details come from [jakeayy/kick-level-farm](https://github.com/jakeayy/kick-level-farm)'s
research notes and [Rotograph/kickdropfarmer](https://github.com/Rotograph/kickdropfarmer).

```
kickfarm/api.py      HTTP client
kickfarm/watcher.py  presence websocket
kickfarm/planner.py  campaign merge, priority, stream ranking, XP math (pure, tested)
kickfarm/engine.py   main loop: select / verify / switch / claim / track
kickfarm/login.py    browser sign-in helper
kickfarm/web.py      dashboard API (loopback only)
kickfarm/static/     dashboard UI
```

Tests: `.venv/bin/python -m unittest discover -s tests -t .`

## Caveats

- This uses Kick's private web API, which can change without notice. Automated viewing is likely
  against Kick's Terms of Service. Use it at your own risk with your own account.
- Your session token lives in `data/session.json` (mode 600). Anyone with it can act as you on
  Kick, so don't share the `data` folder.
