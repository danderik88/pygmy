"""The App context: the one object that owns the server's shared, mutable state."""
import threading
import time
from dataclasses import dataclass, field


@dataclass(eq=False)
class App:
    """One running Pygmy. server.py builds it, core/runtime.py fills in what the environment says."""

    cfg: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)  # alias -> PrinterLink or MoonrakerLink
    clock: object = time.monotonic  # what the busy guard of a move reads: tools/motion.py; tests pass a fake one

    # Set at startup; None (False) until then, or for good without control mode.
    db: object = None         # LockedDB
    db_path: str = None       # state.db, for threads that open their own connection
    ha: object = None         # ha.mqtt.HaBridge
    instance_id: str = None   # ha.bridge.instance_id without a database; with one it is a settings row
    announcer: object = None  # announce.Announcer: Pygmy on the local network, for the integration
    notifier: object = None   # notify.Notifier
    spaghetti_running: bool = False  # the detector thread is up; the app says so when it is not

    # name -> (fn, description, schema, control): what tools/call reaches, built once from the registry at import.
    tools: dict = field(default_factory=dict)      # agents; the control ones only in control mode
    app_tools: dict = field(default_factory=dict)  # only with the app header, never in tools/list

    acc: object = None        # tools.accessories.AccessoryLink

    # Locks shared by more than one module.
    add_lock: threading.Lock = field(default_factory=threading.Lock)  # changes to printers.json
    pf_lock: threading.Lock = field(default_factory=threading.Lock)   # printer_files
    feeds_lock: threading.Lock = field(default_factory=threading.Lock)  # feeds
    ftps_guard: threading.Lock = field(default_factory=threading.Lock)  # ftps_locks: tools/files.py
    light_lock: threading.Lock = field(default_factory=threading.Lock)  # one plate photo with the light on at a time: tools/camera.py
    # ponytail: one lock for all printers, so a slow command delays the others by up to the timeout. Per-printer locks if that hurts.
    command_lock: threading.Lock = field(default_factory=threading.Lock)
    slice_wake: threading.Event = field(default_factory=threading.Event)  # wakes requests.slice_worker: a request appeared or its state changed

    # Per request, one value per HTTP thread.
    # `on` when the phone app calls (X-Pygmy-App: 1): its user watches the live camera, so prepares skip the plate photo.
    app_call: threading.local = field(default_factory=threading.local)
    request: threading.local = field(default_factory=threading.local)  # `host` (its Host header) and `machine` (whose key it is)

    # In-memory caches and watches: a restart forgets them on purpose.
    axes: dict = field(default_factory=dict)  # alias -> {"homed", "pos", "drops", "busy_until"}
    watches: dict = field(default_factory=dict)  # alias -> spaghetti.Watch of the running print
    feeds: dict = field(default_factory=dict)  # alias -> its camera reader: tools/status.py
    chamber_seen: set = field(default_factory=set)  # aliases of unlisted models that once sent a real chamber reading
    error_code_writes: dict = field(default_factory=dict)  # (alias, code) -> when it was last written to error_codes
    printer_files: dict = field(default_factory=dict)  # alias -> {"files", "error", "at", "gen", "running", "run", "started"}: the printer-side listing, read in the background
    ftps_locks: dict = field(default_factory=dict)  # alias -> Lock: one FTPS session at a time per printer (the listing read and a reprint download)
    photos: dict = field(default_factory=dict)  # photo id -> (expiry, jpeg): a photo must not outlive its confirm token
    previews: dict = field(default_factory=dict)  # (printer, job) -> {"png": base64|None, "name": job}: the app polls it, one fetch per job
    objects_cache: dict = field(default_factory=dict)  # (printer, job) -> (objects, png, note), read once from the file, dropped when the job changes
    skipped: dict = field(default_factory=dict)  # (printer, job) -> ids Pygmy sent to skip; merged with what the printer reports (s_obj)
    last_state: dict = field(default_factory=dict)  # alias -> the last state seen: print_start.track_plate
    spool_catalogs: dict = field(default_factory=dict)  # profiles folder -> its spool catalog, read once: tools/filament.py
    orca_cloud_digest: dict = field(default_factory=dict)  # {"bundle": sha256} of the last Orca Cloud bundle saved: tools/orca.py
    power_watch: dict = field(default_factory=dict)  # alias -> {"idle_since", "seen_print", "cut_at", "why"}: tools/power.py
