# Contributing to Pygmy

Pygmy is a LAN-first web app and MCP server for Bambu Lab and Klipper printers. The
server is pure Python standard library, and the web app is a single HTML file
(`src/pygmy/app.html`) served by it.

## Overview and layout of the repo

| Path | Role |
|---|---|
| `src/pygmy/server.py` | MCP / JSON-RPC over HTTP, database, printer commands, watchers, tools, HTTP handlers |
| `src/pygmy/app.html` | Single-file PWA (CSS + markup + JS); talks only JSON-RPC with a bearer token |
| `src/pygmy/printer_link.py` | Direct Bambu LAN link (MQTT/FTPS, `build_command`, fingerprint) |
| `src/pygmy/moonraker_link.py` | Klipper link via Moonraker |
| `src/pygmy/camera.py`, `go2rtc.py`, `spaghetti.py` | Camera JPEG frames, WebRTC/RTSP streams, spaghetti detection (Obico) |
| `src/pygmy/ftps.py`, `preview.py`, `library.py`, `slicer.py`, `fetch.py` | File upload, 3MF previews, local file store, slicer client, Printables/Thingiverse download |
| `src/pygmy/onboard.py`, `devices.py`, `announce.py`, `notify.py`, `ha_mqtt.py` | Device pairing, printer discovery, alerts, Web Push/Telegram, Home Assistant bridge |
| `tests/` | `unittest` modules, one per area |
| `tools/publish.py` | Maintainer tool that builds the public copy from a clean tree |
| `Dockerfile`, `docker-compose.yml`, `deploy/`, `install.sh` | Container deployment |
| `profiles/` | Printer profiles and `filaments.json` (Orca catalogue from `tools/filament_catalog.py`) |
| `docs/`, `.beads/` | Private notes, not in the public copy |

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

Main env vars (`main()` reads them; all keys are `PYGMY_*`):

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

## Map of `server.py` by area

| Area | Key names |
|---|---|
| Imports, globals, SQL schema | `CFG`, `LINKS`, `DB`, `COMMAND_LOCK`, `SLICE_WAKE`, `STATUS_FIELDS`, `ACTIONS`, `SCHEMA` |
| Printer helpers and print tracking | `printer_id`, `link_of`, `alias_of`, `status_of`, `track_plate`, `print_history`, `tool_printer_files`, `tool_printer_file_thumb` |
| Plates, power, spaghetti, lights, errors, status | `watch_plates`, `auto_off_get`, `auto_off_set`, `power_tick`, `watch_power`, `watch_spaghetti`, `tool_set_light`, `hms_handling`, `attention`, `tool_status`, `status_dict`, `tool_error_log`, `plate_photo` |
| Database | `LockedDB`, `open_db`, `migrate_blobs` |
| Profiles, safety locks, idempotency, confirm tokens, command send | `load_profile`, `check_temperature`, `check_chamber`, `assert_unlocked`, `settle_lock`, `blocked_reason`, `save`, `finish`, `wait_for_outcome`, `issue_token`, `consume_token`, `send_command`, `execute`, `simple_command` |
| Small command tools | `tool_ignore`, `tool_prepare_stop`, `tool_confirm_stop`, `tool_set_temperature`, `tool_prepare_temperature` |
| 3MF previews and plate objects (the pure 3MF reading lives in `threemf.py`) | `tool_plate_preview`, `tool_file_preview`, `read_objects`, `tool_print_objects` |
| Upload, AMS slots, compatibility, filaments | `upload_file`, `plate_mismatch`, `pick_slot`, `multi_feed`, `check_compatible`, `printer_filaments`, `stored_spool` |
| Printers list, Orca, printer info | `tool_list_printers`, `tool_rename_printer`, `orca_file`, `tool_orca_profiles`, `tool_orca_cloud`, `tool_printer_info` |
| Print start | `plate_state`, `store_photo`, `tool_prepare_print_start`, `start_sheet`, `tool_prepare_reprint`, `tool_confirm_print_start` |
| Motion | `home_gcode`, `axes_of`, `plan_move`, `run_motion`, `tool_prepare_home`, `tool_confirm_home`, `tool_move`, `tool_jog`, `tool_home`, `tool_motors_off`, `run_direct` |
| Options and maintenance | `tool_set_print_speed`, `tool_set_fan`, `tool_set_detector`, `tool_set_print_option`, `tool_clear_errors`, `tool_prepare_skip_objects`, `tool_prepare_answer`, `tool_prepare_load_filament` |
| Spools, drying, queue, files | `spool_catalog`, `tool_set_nozzle`, `tool_set_spool`, `tool_read_filament`, `tool_ams_dry`, `tool_set_plate`, `tool_ready_files`, `tool_queue_add`, `tool_delete_file`, `tool_rename_file` |
| Print requests and slicing | `cancel_request`, `request_print`, `upload_model`, `reply_request`, `slice_request`, `_slice_request`, `slice_worker`, `tool_print_requests`, `tool_prepare_gcode`, `tool_recheck` |
| MCP tool schemas | `schema`, `optional_props`, `optional_axes`, `TOOLS`, `visible_tools` |
| JSON-RPC | `rpc_result`, `rpc_error`, `call_tool`, `dispatch`, `parse_model_put` |
| HTTP handler | `Handler`, `reply`, `packed`, `pair`, `pair_request`, `pair_poll`, `machine`, `refuse`, `do_GET`, `ha_get`, `do_PUT`, `do_POST` |
| Home Assistant bridge, notify, devices | `ha_english`, `ha_mqtt_get`, `ha_mqtt_set`, `start_ha`, `tool_devices`, `tool_pair_*`, `tool_notify`, `start_notify`, `start_links` |
| Printers added from the app | `store_path`, `fingerprint_dir`, `register_stream`, `keep_streams`, `add_link`, `drop_link`, `watch_profiles`, `tool_discover_printers`, `tool_identify_printer`, `add_klipper`, `tool_add_printer`, `tool_set_access_code`, `tool_remove_printer` |
| Accessories | `AccessoryLink`, `accessories_status`, `tool_accessory_link`, `tool_accessory_entities`, `tool_accessory_add`, `tool_accessory_command` |
| Snapshots and streams | `ha_snapshot`, `tool_camera_webrtc`, `APP_TOOLS`, `StreamOnlyHandler` |
| Entry point | `main` |

DB tables in `SCHEMA`: `commands`, `locks`, `tokens`, `uploads`, `files`, `settings`,
`print_requests`, `queue`, `models`, `prints`, `error_codes`.

Modules split out of `server.py` (pure code, no server state; `server.py` re-exports every name, so `server.<name>` still works):

| Module | What it holds |
|---|---|
| `errors.py` | `ToolError`, shared without import cycles |
| `threemf.py` | 3MF reading: `inspect_3mf`, `sliced_plate`, `plate_png`, `objects_of_3mf`, `plate_map`, `filaments_of` |
| `motion.py` | Motion math: `ENVELOPES`, `MODEL_ENVELOPE`, `plan_move`, `crosses`, `parked` |
| `accessory_views.py` | Pure accessory views: `KINDS`, `ACC_ACTIONS`, `heater_view`, `dryer_fill`, `dryer_suggest`, `DRY_PROFILES` |
| `ha_text.py` | `ha_english`, `HA_ENGLISH`: Italian refusals worded in English for Home Assistant |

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

1. **Server function.** In `server.py`, write `def tool_x(args):` that returns
   `as_text({...})` and raises `ToolError("...")` on failure. Never include serials,
   IPs or tokens in results.
2. **Register it.**
   - Visible to agents: add an entry to `TOOLS` as `name: (fn, description, schema,
     requires_control)`. Build the schema with `schema()`, `optional_props()`,
     `optional_axes()` and the shared `KEY`/`TOKEN` constants. `visible_tools()`
     hides control-only tools unless `PYGMY_MCP_CONTROL=1`.
   - App only (no agent): add an entry to `APP_TOOLS` as `name: (fn, "", schema, True)`.
     `call_tool` accepts it only with the `X-Pygmy-App: 1` header.
   - No change to `dispatch`: `tools/list` and `tools/call` read these dictionaries.
3. **App call.** In `app.html`, call `rpc("name", { args })`. It sends `tools/call`
   with the bearer token and `X-Pygmy-App: 1`; `rpcReal` adds `printer: PRINTER`
   automatically. Add any new user-facing strings in English and any IT→EN mapping
   in `EN`.
4. **Test.** Add `tests/test_<area>.py` with `unittest`. For DB/HA tools, reuse
   `Fixture` and `call()` from `tests/test_accessories.py`; otherwise call
   `server.TOOLS[name][0](args)` (patch dependencies with `mock.patch.object`).
   For HTTP tests use the `ThreadingHTTPServer` pattern from `tests/test_web_app.py`.
   Assert on the refusal text, not on a generic `isError`.

## How to add an accessory kind

1. **Server kind.** In `server.py`, register the kind in `KINDS` and its allowed
   commands in `ACC_ACTIONS`. Add its Home Assistant entity rendering in
   `accessory_view`, so `accessories_status` returns the state the app and HA need.
2. **Tool surface.** Expose it through the existing `tool_accessory_*` tools (no new
   tool needed unless the kind has a command the generic ones cannot express).
   Remember: accessories go through the Home Assistant integration (`pygmy-ha`),
   never raw printer commands.
3. **App kind.** In `app.html`, add the matching entry to `ACC_KINDS` (picker labels,
   options, tile rendering) next to the existing heater, dryer and power kinds.
4. **Test.** Add cases in `tests/test_accessories.py` for `accessory_view` /
   `ACC_ACTIONS`, and in `tests/test_app_accessories.py` for `ACC_KINDS`.

## Tests

All tests use stdlib `unittest`, with no `__init__.py` in `tests/`. Each module puts
`src` and `src/pygmy` on `sys.path` itself. Shared helpers: `Fixture` and `call()`
in `tests/test_accessories.py`; data in `tests/data/` and `tests/fixtures/`.

- Run one module: `python3 -m unittest tests.test_auto_off` (or
  `python3 -m unittest discover -s tests -p 'test_auto_off.py'`).
- Run one case: `python3 -m unittest tests.test_auto_off.ClassName.test_name`.
- Full suite: `python3 -m unittest discover -s tests`. It takes roughly 19 minutes,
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
