# Contributing to Pygmy

Pygmy is a LAN-first web app and MCP server for Bambu Lab and Klipper printers. The
server is pure Python standard library, and the web app is a single HTML file
(`src/pygmy/app.html`) served by it.

## Layout of the repo

| Path | Role |
|---|---|
| `src/pygmy/` | The server, a package per area: see [How the server is built](#how-the-server-is-built) |
| `src/pygmy/app/`, `src/pygmy/app.html` | The phone app: the parts, and the single file built from them |
| `src/pygmy/data/` | The error texts Bambu publishes |
| `tests/` | `unittest` modules, one per area |
| `tools/build_app.py` | Builds `app.html` |
| `tools/slicer/` | The slicer container's service |
| `Dockerfile`, `docker-compose.yml`, `deploy/`, `install.sh` | Deployment |
| `profiles/` | Printer profiles and `filaments.json` (Orca catalogue from `tools/filament_catalog.py`) |

## Quick start

**Server locally** (stdlib only, no install step):

```bash
cd src/pygmy
PYGMY_MCP_TOKENS="me=<token of at least 32 chars>" \
PYGMY_MCP_BIND=<lan ip> \
PYGMY_MCP_PORT=8765 \
PYGMY_MCP_CONTROL=1 \
STATE_DIRECTORY=<state dir> \
PYGMY_MCP_PROFILES=../../profiles \
python3 server.py
```

From `src/`, `python3 -m pygmy` does the same (then `PYGMY_MCP_PROFILES=../profiles`).

Main env vars (`main` in `src/pygmy/core/runtime.py` reads them; all keys are `PYGMY_*`):

- `PYGMY_MCP_TOKENS` — `machine=token,...` machine bearer tokens (each token ≥ 32 chars).
- `PYGMY_MCP_BIND` — bind address, mandatory, never a wildcard.
- `PYGMY_MCP_PORT` — HTTP port, default 8765.
- `PYGMY_MCP_CONTROL=1` — enables commands that change the printer; without it only
  read-only tools are listed.
- `PYGMY_MCP_PROFILES` — printer profiles directory.
- `STATE_DIRECTORY` — where state lives: `state.db` (SQLite), `printers.json`
  (printers added from the app), `fingerprints/`, `files/`.
- Others used in deployment: `PYGMY_PUBLIC_URL`, `PYGMY_SLICER_URL`/`PYGMY_SLICER_SECRET`,
  `PYGMY_RTSP_USER`/`PYGMY_RTSP_PASS`, `PYGMY_STREAM_TOKEN`, `PYGMY_OBICO_*`,
  `PYGMY_EXPERT_MODELS`, `PYGMY_FILES_DIR`.

Container deployment uses `docker-compose.yml` (services `app` and `slicer`); `./install.sh` writes `.env` and prints the app link `http://<host>:8765/app#k=TOKEN`.

**Tests:** see the Tests section below.

## How the server is built

Everything is in `src/pygmy/`. In the Docker image that folder is `/app`, so the modules import each other by their flat
names: `from core import commands`, `from tools import status`, `import ftps`.

### How a request flows

```
phone app, MCP client          Home Assistant: the pygmy-ha integration
        | POST /mcp                    | POST /ha/command
        v                              v
pygmy_http/handler.py -> routes.py (path, key check in auth.py)
        |                              |
        v                              v
pygmy_http/rpc.py: dispatch        ha/bridge.py: ha_action
        |                              |
        +--------------+---------------+
                       v
        tools/<area>.py: tool_x(app, args)      reads: core/lookup.py -> link.snapshot()
                       | a command
                       v
        core/commands.py: execute, run_direct   key, lock, token, limits
                       |
                       v
        printer_link.py (Bambu, MQTT + ftps.py) or moonraker_link.py (Klipper, HTTP)
```

- With MQTT instead of the integration, `ha/mqtt.py` receives the command and calls the same `ha_action`.
- `core/commands.py` is the only way to a printer for a command that needs a key, a token or a limit. `execute` sends, waits
  for the effect and locks the printer when it does not see it; `run_direct` sends and reports `sent`. The moves in
  `tools/motion.py` use the same pieces (`replay_of`, `assert_unlocked`, `consume_token`, `save`) in `run_motion`.
- Direct sends with no key: the light (`set_light`), the plate detection switch of Home Assistant, a Klipper filament sensor.
- A print start has more to send (upload, spools), so `execute` hands it to `tools/print_send.py`.

### The state: `App`

`core/context.py` defines `App`, the one object that owns the shared state: config, database, printer links, Home Assistant
bridge, accessories, notifier, locks and caches, each with a comment. `server.py` creates it, `core/runtime.py` fills in what
the environment says. Every function that needs state takes it first: `def tool_x(app, args)`. New shared state is a new
field on `App`, never a module global.

### Entry point

| Module | What it holds |
|---|---|
| `server.py` | Entry point (`python server.py`): builds the `App`, takes in the tools of every area (`AREAS`), the two listener classes; the old `server.<name>` names for the tests |
| `__main__.py` | The same with `python -m pygmy`, from `src/` |

### `core/`: the base

| Module | What it holds |
|---|---|
| `core/context.py` | `App` |
| `core/commands.py` | The command core: `execute`, `run_direct`, `send_command`, `wait_for_outcome`; confirm tokens (`issue_token`, `consume_token`, `peek_token`); idempotency (`save`, `finish`, `replay_of`); the lock (`assert_unlocked`, `settle_lock`, `blocked_reason`, `observed`); the profile and its limits (`load_profile`, `require_support`, `check_temperature`, `check_chamber`) |
| `core/runtime.py` | `main`: environment, links, background threads, listeners. It imports the areas; no area imports it |
| `core/db.py` | `SCHEMA`, `open_db` (with the columns added since), `LockedDB`, `migrate_blobs` |
| `core/settings.py` | The `settings` table (`ha_rows`, `ha_mode`, `ha_shared`, `switch_on`) and two helpers for the environment (`parse_pairs`, `env_public_url`) |
| `core/lookup.py` | `printer_id`, `alias_of`, `link_of`, `read_status`, `is_bambu` |
| `core/schema.py` | What a tool declares and returns: `schema`, `optional_props`, `KEY`, `TOKEN`; `as_text`, `image_content` |
| `core/registry.py` | `Registry` behind `@registry.tool(...)`, `bind` |
| `core/tool_order.py` | The order `tools/list` has always had; clients see it |

### `tools/`: one module per area

| Module | What it holds |
|---|---|
| `tools/status.py` | `status_dict`, `tool_status`, `tool_printer_info`; faults: `hms_handling`, `attention`, `tool_hms_diagnose`, `tool_error_log` |
| `tools/printers.py` | Printers added from the app: the store (`store_path`), models and profiles (`profile_of`, `envelope_of`), live links (`add_link`, `drop_link`, `start_links`), discovery, camera streams |
| `tools/print_start.py` | The plate to clear (`track_plate`, `watch_plates`), the confirm sheet (`tool_prepare_print_start`, `start_sheet`), `tool_prepare_reprint`, `tool_confirm_print_start` |
| `tools/print_send.py` | How a confirmed start reaches the printer: `send_start`, `send_reprint`, `start_klipper`; `start_not_seen_note`. Called only by `core/commands.py` |
| `tools/requests.py` | Ready files and the queue, print requests, uploaded models, the slice worker, raw G-code, `tool_recheck` |
| `tools/filament.py` | Whether a file fits, which spool feeds each colour, what is loaded, the spool catalog; nozzle, spool, plate type, AMS drying |
| `tools/options.py` | Pause, resume, ignore, stop, temperatures, speed, fans, detectors, print options, skip objects, calibration, printer prompts, load and unload |
| `tools/motion.py` | Home, move, jog, motors off, and where the axes are (`axes_of`) |
| `tools/files.py` | Print history, the files on each printer, pictures, the objects of the running print (`read_objects`) |
| `tools/camera.py` | The light (`set_light`, `with_light`), the latest frame (`feed_of`, `latest_frame`), the plate photo (`plate_shot`, `store_photo`), the live view |
| `tools/spaghetti.py` | The spaghetti watch: its switches, `watch_spaghetti`, `note_spaghetti` (may pause a print), `tool_dismiss_spaghetti` |
| `tools/accessories.py` | Heaters, dryers and power relays of Home Assistant: `AccessoryLink`, `accessory_view`, every `tool_accessory_*` |
| `tools/power.py` | The state of the power relay and auto power off: `auto_off_due`, `watch_power` |
| `tools/orca.py` | The user's Orca presets and the Orca Cloud account |
| `tools/devices.py` | Devices that hold a key, answers to pairing requests, Pygmy's own alerts (`tool_notify`, `start_notify`) |

### `ha/`: Home Assistant

| Module | What it holds |
|---|---|
| `ha/bridge.py` | The mode, sharing, `start_ha`, what the integration polls (`ha_snapshot`, `ha_events`, `ha_photo`), its commands (`ha_action`) |
| `ha/mqtt.py` | `HaBridge`: the MQTT client, the topic store, publishing the state topics |
| `ha/discovery.py` | The entities Home Assistant creates (MQTT Discovery): add a sensor here |
| `ha/state.py` | `flat_state`: the values those entities read |
| `ha/events.py` | What is worth a notification, and its wording |
| `ha/commands.py` | Parsing what Home Assistant sends |
| `ha/const.py` | Names and limits shared by the above |
| `ha/text.py` | `ha_english`: refusals worded in English |

### `pygmy_http/`: HTTP

| Module | What it holds |
|---|---|
| `pygmy_http/routes.py` | One function per route, and at the end of the file the tables from path to function: `GET_PAGES`, `GET_UNDER`, `PUT_UNDER`, `POST_OPEN`, `POST_HA` |
| `pygmy_http/handler.py` | `Handler`: how an answer is written; `StreamOnlyHandler` for the LAN and loopback listeners |
| `pygmy_http/auth.py` | `machine` (whose key it is), `refuse` (401 or 405) |
| `pygmy_http/pairing.py` | The routes a device uses before it has a key |
| `pygmy_http/rpc.py` | JSON-RPC: `dispatch`, `call_tool`, `visible_tools`, `parse_model_put` |

It is not called `http`: with `src/pygmy/` on `sys.path` that name would hide the stdlib package.

### Top-level modules: no `App` in here

| Module | What it holds |
|---|---|
| `printer_link.py` | A Bambu printer: MQTT, `build_command`, certificate pinning |
| `moonraker_link.py` | A Klipper printer: Moonraker, behind the same surface as `PrinterLink` |
| `ftps.py` | Upload, list and download on a Bambu printer |
| `camera.py`, `go2rtc.py` | JPEG frames from each kind of camera; RTSP and WebRTC streams |
| `spaghetti.py` | `Watch`, the state of one print's check, and the call to Obico |
| `onboard.py` | Adding printers: discovery, probe, the `printers.json` store, models, profiles |
| `motion.py` | Motion math: `ENVELOPES`, `plan_move`, `crosses`. `from motion import ...` always means this one |
| `threemf.py`, `preview.py` | Reading a 3MF; a plate picture drawn from G-code |
| `library.py` | Sliced files on disk |
| `slicer.py`, `fetch.py` | Client of the slicer container; model links from Printables and Thingiverse |
| `accessory_views.py` | Accessory kinds and what is shown of them |
| `devices.py`, `notify.py`, `announce.py` | Device keys and pairing codes; Web Push and Telegram; mDNS announce |
| `errors.py` | `ToolError`: a refusal with its reason, shown to the user |

### Rules that keep it safe

- **The command core.** `app.command_lock` is not reentrant: what `execute`, `run_direct` or a prepare calls while holding it
  must not take it again. The lock row is written before sending. Pause and stop are never refused by the lock.
  `tests/test_command_core.py` pins every rule (tokens, keys, lock, temperatures, refusals) with its words: when you change one,
  break it on purpose first and see its test fail.
- **Import order.** `core/` (without `core/runtime.py`) is at the bottom; its one import from the areas is `tools/printers.py`, in
  `core/commands.py`, for the profile. Then `tools/printers.py`, `tools/files.py`, `tools/filament.py`, `tools/camera.py`;
  `tools/status.py` is near the top. `core/commands.py` imports `tools/print_send.py` inside the function, because the
  tools it needs import the command core.
- **Call through the module** for the command core (`commands.execute(app, ...)`), so a test can patch it in one place.
- **Secrets.** Access codes and API keys enter through `tools/printers.py` and go only into `printers.json` and the printer's
  link, never into a tool result or a log line. Status is built from allowlisted fields (`STATUS_FIELDS`).
- **Contracts.** `/ha/snapshot`, the topics and the entity ids belong to the `pygmy-ha` integration and to every installed Home
  Assistant; paths, codes and headers belong to the installed apps, go2rtc and Obico; tool names and schemas to the MCP clients.

DB tables (`SCHEMA` in `core/db.py`): `commands`, `locks`, `tokens`, `uploads`, `files`, `settings`, `print_requests`, `queue`,
`models`, `prints`, `error_codes`.

## The test kit

Build the state with `tests/testkit.py`:

```python
from testkit import installed, make_app

class MyTest(unittest.TestCase):
    def setUp(self):
        self.app = make_app(cfg={"printers": {"p1": 1}, "tokens": {}, "control": False})
        self.enterContext(installed(self.app))  # server.APP is this app until the test ends
```

`make_app()` gives an in-memory database with the current schema, no printers and a fake clock for the accessories
(`app.acc.clock.now += 5`); `make_app(clock=...)` is also the clock the moves read (`app.clock`). Any `App` field can be passed
as a keyword; `links={"p1": FakeLink({"state": "IDLE"})}` is a printer that reports that status, and `set_ha_mode(app, "mqtt")`
changes the Home Assistant setting. A function that takes the App needs no `installed`: `status.status_dict(app, {...})`.

Many tests still say `server.<name>`, from when everything was in one file. `server.py` keeps exactly the names they use
(`OLD_STATE`, `OLD_BOUND`, `OLD_PLAIN`), and a test fails when one is no longer needed. In a new test import the module that
owns the function. Patch where the name is used: `mock.patch.object(commands, "load_profile", ...)`; patching `server.<name>`
reaches nothing.

**Golden tests** compare everything an area answers and sends with a file in `tests/data/`. Rewrite a golden file only for a
wanted change, by running the test as a script (`python tests/test_print_golden.py`), and read the diff.

| Test | What it walks |
|---|---|
| `tests/test_print_golden.py` | Print start, reprint, queue, requests, slicing, Orca profiles |
| `tests/test_commands_golden.py` | Moves, options, stop, skip objects, answers, filament, on Bambu and Klipper printers |
| `tests/test_files_golden.py` | Status, printer info, faults, files, pictures, print objects, camera |
| `tests/test_printers_golden.py` | Adding, renaming and removing printers; the store of an older Pygmy still loads |
| `tests/test_ha_golden.py` | The snapshot, the topics and the entities of Home Assistant |
| `tests/test_http_golden.py` | Every route on a real loopback server, with a good, a wrong and no key |

## Map of `app.html` by area

`src/pygmy/app.html` is generated. Edit the parts in `src/pygmy/app/`, run
`python3 tools/build_app.py`, and commit both (a test fails if `app.html` is stale).
The parts are concatenated in the order of `PARTS` in `tools/build_app.py`, all JS
inside one `<script>`, so top-level scope is shared.

| Part | Content |
|---|---|
| `head.html`, `style.css` | document head and the stylesheet |
| `body.html` | markup: header, tabs, sheets |
| `crash-guard.html`, `main-open.html`, `tail.html` | error-guard script, main `<script>` opener, closing tags |
| `js/01-core.js` | state, pairing, toast, `key` |
| `js/02-rpc-en.js` | `rpc`, `rpcReal`, IT to EN table |
| `js/03-status-overview.js` | `render`, overview cards |
| `js/04-poll-camera.js` | polling, pairing requests, camera |
| `js/05-controls-spools.js` | preview, alerts, `act`, `ask`, spools |
| `js/06-skip-objects.js` | skip objects |
| `js/07-files-sheet.js` | files sheet, thumbnails, reprint |
| `js/08-filament-editor.js` | filament editor, Orca Cloud, temperatures |
| `js/09-print-now.js` | Print now steps, requests, plates |
| `js/10-lists-printers.js` | ready/queue/files lists, printer menu, add printer |
| `js/11-motion.js` | home and jog, fullscreen camera zoom |
| `js/12-options-fans.js` | extra options, fans |
| `js/13-accessories.js` | accessories, dryer, power |
| `js/14-settings.js` | HA, notifications, devices, options sheet |
| `js/15-expert-ams-boot.js` | Expert mode, AMS, prompts, boot |

| Area | Key names |
|---|---|
| CSS, markup, sheets, tabs | dark/teal theme; sheets `accsheet`, `filesheet`, `skipsheet`, `speeds`, `fans`, `lights`, `opts`, `xyz`, `platesheet`, `dry`, `drysheet`, `orcasheet`; tabs Print now, Files, Filament, Overview; Settings, printers, add printer |
| JS core | state `PRINTER`, `token`; pairing `#k=`/`#p=`; `rpc`, `rpcReal` (send `X-Pygmy-App: 1`); IT→EN table `EN` |
| Status and overview | `render`, `paintFil`, `ovCardHtml`, `ovPaint`, `ovFetch`, `ovTick` |
| Polling, camera | `poll`, `pairPoll`, `webrtcStart`, `watchFrames`, `camera`, `xyzFrame`, `camApply` |
| Controls, alerts, spools | `act`, `ask`, `paintSpools`, `spoolChoice`, `confirmStart` |
| Skip objects | `paintSkip`, `toggleSkip` |
| Files sheet | `fileThumbs`, `loadPrinterFiles`, `reprint` |
| Filament editor | `paintProfiles`, `loadFil`, `HEAD`, `paintHead`, `paintEditor` |
| Print now | `paintSteps`, `paintPrinterOptions`, `loadPnInfo`, `putFile`, `pnAutoSlice`, `watchRequests`, `askPlate`, `pnReady`, `pnSliced`, `pnApply`, `pnPoll`, `pnStartPrint`, `pnReset` |
| Lists and printer menu | `loadReady`, `loadQueue`, `loadFiles`, `selectPrinter`, `syncPrinters`, `openAdd` |
| Motion | `kstep`, `khome` |
| Extra options, fans | `OPT_NAMES`, `optList`, `paintExtra`, `paintFans` |
| Accessories | `ACC_KINDS`, `accAdd`, `accOptions`, `accLoad`, `accClick`, `bayLine`, `openDry`, `powerOn`, `powerOff`, `accSend`, `paintAccTiles`, `paintAccSheet` |
| Settings | HA entities, push/notifications, devices, `paintOpts`, Expert mode |
| AMS rendering, prompts, boot | `paintAms`, `spoolSvg`, `dryLeft`, `answerTap`, `ovCmd` |

## How to add a tool end to end

1. **Server function.** In the `tools/` module of its area:

   ```python
   @registry.tool("x", "What it does, for the agent.", schema(**KEY), control=True)
   def tool_x(app, args):
       printer_id(app.cfg["printers"], args)  # refuses an unknown printer
       ...
       return as_text({...})
   ```

   Raise `ToolError("...")` to refuse, saying why. Never include serials, IPs or tokens in results.
   - Visible to agents: `@registry.tool(name, description, schema, control=...)`. Build the schema with `schema()`,
     `optional_props()` and the shared `KEY`/`TOKEN`. `control=True` hides the tool unless `PYGMY_MCP_CONTROL=1`.
   - App only (no agent): `@registry.tool(name, "", control=True, app_only=True)`. `call_tool` accepts it only with the
     `X-Pygmy-App: 1` header.
   - Both: stack the two decorators. The same name twice in one table raises at import.
2. **If it commands a printer**, send it through `core/commands.py`: `commands.execute` when the printer shows the effect in
   its state (add the action to `ACTIONS`), `commands.run_direct` when sent is all you can know. What cannot be undone gets a
   `prepare_x` that returns `commands.issue_token(...)` and a `confirm_x` that takes the token.
3. **Nothing else to register.** `server.py` builds the tables from the decorators. Only a new `tools/` module needs a line:
   add it to `AREAS` in `server.py`. `core/tool_order.py` keeps the order `tools/list` already has; a new tool goes after those by
   itself. When you remove or rename a tool, update its name there.
4. **App call.** In the app's part (`src/pygmy/app/js/`), call `rpc("name", { args })`. It sends `tools/call` with the bearer
   token and `X-Pygmy-App: 1`; `rpcReal` adds `printer: PRINTER` automatically. New strings are in English, with any IT→EN
   mapping in `EN`. Then run `python3 tools/build_app.py`.
5. **Test.** `tests/test_<area>.py` with `unittest` and the test kit; assert on the refusal text, not on a generic `isError`.
   Add the tool to the golden test of its area.

## How to add a route

1. Write a function in `pygmy_http/routes.py` that takes the handler first: `def photo(h, photo_id)`. The state is `h.app`, looked
   up at each use, because one connection serves many requests.
2. Add a line to the table of its method at the end of the file (`GET_PAGES` for a whole path, `GET_UNDER` for a prefix).
3. Decide who may call it. Each `GET` route checks its own credential: a bearer key (`h.machine()`), the stream token, or an
   id that cannot be guessed.
4. Add it to `tests/test_http_golden.py`.

## How to add an accessory kind

1. **Server kind.** In `accessory_views.py`, register the kind in `KINDS` and its allowed
   commands in `ACC_ACTIONS`. Add its Home Assistant entity rendering in
   `accessory_view` (`tools/accessories.py`), so `accessories_status` returns the state the app and HA need.
2. **Tool surface.** Expose it through the existing `tool_accessory_*` tools (no new
   tool needed unless the kind has a command the generic ones cannot express).
   Remember: accessories go through the Home Assistant integration (`pygmy-ha`),
   never raw printer commands.
3. **App kind.** In `src/pygmy/app/js/13-accessories.js`, add the matching entry to `ACC_KINDS` (picker labels,
   options, tile rendering) next to the existing heater, dryer and power kinds.
4. **Test.** Add cases in `tests/test_accessories.py` for `accessory_view` /
   `ACC_ACTIONS`, and in `tests/test_app_accessories.py` for `ACC_KINDS`.

## Tests

All tests use stdlib `unittest`, with no `__init__.py` in `tests/`. The shared helpers are in `tests/testkit.py` (above); the data in
`tests/data/` and `tests/fixtures/`.

- Run one module: `python3 -m unittest tests.test_auto_off` (or
  `python3 -m unittest discover -s tests -p 'test_auto_off.py'`).
- Run one case: `python3 -m unittest tests.test_auto_off.ClassName.test_name`.
- Full suite: `python3 -m unittest discover -s tests`. It takes roughly 20 minutes,
  so run it in the background, and the maintainer's `tools/publish.py` runs it on the
  public copy too. Prefer targeted tests per change and save the full suite for the end.

## Conventions

- App text, tool descriptions and commit messages in **English**. Error messages and
  refusals returned to the user are English too.
- Never commit access codes, printer serials, IP addresses, tokens or other personal
  data. They live in gitignored files (`.env`, `secrets/`, `output/`).
- Never return a generic error: always say why something was refused and what the
  missing choice is.
- One commit per change, with a clear English message.
- Keep new dependencies to a minimum: the server runs on the Python standard library.

## Private working copy vs this public repo

The public repository is generated: the maintainer's `tools/publish.py` builds it
from the private working copy (swapping private names and stripping private notes). Because
of that, changes are not committed here directly — when you open a pull request, the
maintainer applies it by hand to the private copy, and it then appears in the next
public build. Please keep PRs small and focused, and don't be surprised if a PR is
closed rather than merged here. Thanks for contributing.
