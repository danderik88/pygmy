"""Devices added from the app: a key per device, handed over by QR, link or 6-digit code.

Only the SHA-256 of a key is stored (state.db settings, key "devices"). Codes live in memory for 10 minutes.
"""
import hashlib
import hmac
import json
import secrets
import threading
import time
from urllib.parse import urlsplit

import segno

CODE_S = 600
MAX_FAILS = 10
REQUEST_S = 120
MAX_PENDING = 3
MAX_REQUESTS = 10  # new requests per CODE_S window
REQUESTS = {}  # poll token (secret, only the requester has it) -> {"aid" (public id for the app), "name", "ip", "expires", "state": pending|allowed|denied, "key"}
REQUEST_TIMES = []  # timestamps of new requests within the last CODE_S seconds
PENDING = {}  # code -> (key, name, expires)
FAILS = []  # timestamps of wrong codes within the last CODE_S seconds
UNKNOWN = object()  # sentinel: the device cache is not loaded yet
CACHE = [None]  # in-memory {name: {"hash": ...}}: loaded from the db on first use
LOCK = threading.Lock()  # ponytail: one lock for codes and the devices row; a handful of devices


def _all(db):
    if CACHE[0] is None:
        row = db.execute("SELECT value FROM settings WHERE printer='*' AND key='devices'").fetchone()
        CACHE[0] = json.loads(row[0]) if row else {}
    return dict(CACHE[0])  # a copy: callers edit it, the cache changes only in _save


def _save(db, devs):
    db.execute("INSERT OR REPLACE INTO settings (printer, key, value) VALUES ('*', 'devices', ?)", (json.dumps(devs),))
    db.commit()
    CACHE[0] = devs


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def check(db, key):
    """Name of the stored device owning this key, or None."""
    h = _hash(key)
    found = None
    for name, dev in _all(db).items():
        if hmac.compare_digest(dev["hash"], h):
            found = name
    return found


def cached_check(key):
    """Device name for key using only the cache: None if absent, UNKNOWN if not loaded."""
    if CACHE[0] is None:
        return UNKNOWN
    h = _hash(key)
    for name, dev in list(CACHE[0].items()):
        if hmac.compare_digest(dev["hash"], h):
            return name
    return None


def _clean_name(name):
    name = name.strip() if isinstance(name, str) else ""
    if not 1 <= len(name) <= 32 or not name.isprintable():
        raise ValueError("name: 1 to 32 printable characters")
    return name


def add(db, name, builtin, origin, now=None):
    now = time.time() if now is None else now
    name = _clean_name(name)
    with LOCK:
        return _add(db, name, builtin, origin, now)


def _add(db, name, builtin, origin, now):
    devs = _all(db)
    if name.lower() in {n.lower() for n in devs}:
        raise ValueError(f"a device named {name} already exists")
    # Agent keys are invisible in the list: say where the name comes from, or the user sees "already exists" for nothing.
    if name.lower() in {n.lower() for n in builtin}:
        raise ValueError(f"{name} is already an agent key on the server: choose another name")
    url = urlsplit(origin or "")
    if url.scheme not in ("http", "https") or not url.netloc:
        raise ValueError("origin: http(s) address needed")
    key = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(10**6):06d}"
    devs[name] = {"hash": _hash(key), "created": int(now)}
    _save(db, devs)
    for old in [c for c, p in PENDING.items() if p[2] < now]:
        del PENDING[old]
    PENDING[code] = (key, name, now + CODE_S)
    link = f"{url.scheme}://{url.netloc}/app#p={code}"
    return {"name": name, "code": code, "link": link, "expires_in": CODE_S,
            "qr": segno.make(link, error="m").svg_data_uri(scale=6, border=2)}


def redeem(code, now=None):
    """Key for a valid code (same key every time within 10 minutes), else None."""
    now = time.time() if now is None else now
    with LOCK:
        hit = PENDING.get(code) if isinstance(code, str) else None
        if hit is None or hit[2] < now:
            FAILS[:] = [t for t in FAILS if t >= now - CODE_S]
            FAILS.append(now)
            if len(FAILS) >= MAX_FAILS:  # brute force guard: cancel every pending code
                PENDING.clear()
                FAILS.clear()
            return None
        FAILS.clear()
        return hit[0]


def listing(db, builtin, me=None):
    return ([{"name": n, "builtin": True, "me": n == me} for n in builtin]
            + [{"name": n, "builtin": False, "me": n == me} for n in _all(db)])


def remove(db, name, builtin):
    if name in builtin:
        raise ValueError("built-in keys are changed on the server, not here")
    with LOCK:
        devs = _all(db)
        if devs.pop(name, None) is None:
            raise ValueError(f"no device named {name}")
        _save(db, devs)
        for code in [c for c, p in PENDING.items() if p[1] == name]:
            del PENDING[code]


def cancel(name):
    """Remove PENDING codes for this device name."""
    with LOCK:
        for code in [c for c, p in PENDING.items() if p[1] == name]:
            del PENDING[code]


def _prune(now):
    for rid in [r for r, v in REQUESTS.items() if v["expires"] < now - CODE_S]:
        del REQUESTS[rid]


def request(name, ip, now=None):
    """A pairing request from a device on the network (Home Assistant): the app allows or denies it. Returns the secret poll token."""
    now = time.time() if now is None else now
    name = _clean_name(name)
    with LOCK:
        _prune(now)
        REQUEST_TIMES[:] = [t for t in REQUEST_TIMES if t >= now - CODE_S]
        if len(REQUEST_TIMES) >= MAX_REQUESTS:
            raise ValueError("too many requests: try again in a few minutes")
        if sum(v["state"] == "pending" and v["expires"] >= now for v in REQUESTS.values()) >= MAX_PENDING:
            raise ValueError("too many pending requests: answer them in the Pygmy app first")
        REQUEST_TIMES.append(now)
        rid = secrets.token_urlsafe(16)
        REQUESTS[rid] = {"aid": secrets.token_urlsafe(8), "name": name, "ip": ip, "expires": now + REQUEST_S, "state": "pending", "key": None}
        return rid


def poll(rid, now=None):
    """State of a request; an allowed one hands over its key once. None = unknown id."""
    now = time.time() if now is None else now
    with LOCK:
        req = REQUESTS.get(rid) if isinstance(rid, str) else None
        if req is None:
            return None
        if req["expires"] < now:
            req["state"], req["key"] = "expired", None
        if req["state"] == "allowed":
            key, req["key"], req["state"] = req["key"], None, "expired"
            return {"state": "allowed", "key": key}
        return {"state": req["state"]}


def answer(db, aid, allow, builtin, me=None, now=None):
    """Allow or deny by public id; me = name of the device answering (it can't be replaced)."""
    now = time.time() if now is None else now
    with LOCK:
        req = next((v for v in REQUESTS.values() if v["aid"] == aid), None) if isinstance(aid, str) else None
        if req is None:
            raise ValueError("unknown request")
        if req["state"] == "pending" and req["expires"] < now:
            req["state"] = "expired"
        if req["state"] == "expired":
            raise ValueError("this request expired: start again from Home Assistant")
        if req["state"] != "pending":
            raise ValueError("this request was already answered")
        if not allow:
            req["state"] = "denied"
            return {"ok": True}
        name = req["name"]
        if name.lower() in {n.lower() for n in builtin}:
            raise ValueError(f"{name} is already an agent key on the server: choose another name")
        if me and name.lower() == me.lower():
            raise ValueError("you can't replace the device you are using: remove it first or use another name")
        key = secrets.token_urlsafe(32)
        devs = {n: d for n, d in _all(db).items() if n.lower() != name.lower()}  # a new key replaces the old one
        devs[name] = {"hash": _hash(key), "created": int(now)}
        _save(db, devs)
        for code in [c for c, p in PENDING.items() if p[1].lower() == name.lower()]:
            del PENDING[code]
        req.update(state="allowed", key=key, expires=now + REQUEST_S)
        return {"ok": True}


def pending(now=None, db=None):
    """Open pairing requests. "replaces" names the existing device an allowed request would overwrite (needs db)."""
    now = time.time() if now is None else now
    with LOCK:
        known = {n.lower(): n for n in (_all(db) if db is not None else [])}  # built-in names are refused by answer(), never replaced
        return [{"id": v["aid"], "name": v["name"], "ip": v["ip"], "expires_in": int(v["expires"] - now),
                 "replaces": known.get(v["name"].lower())}
                for v in REQUESTS.values() if v["state"] == "pending" and v["expires"] >= now]
