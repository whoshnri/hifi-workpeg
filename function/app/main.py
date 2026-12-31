"""Hi-Fi's function: guest WiFi on a MikroTik router, kept in step with the
peg's tables.

Workpeg calls ``main(context, payload)`` two ways, and both land on the same
operations below:

* **A manifest action** (Workpeg AI): ``context["action"]`` names it and
  ``payload`` holds the model's arguments. The operation loads the room row,
  does the work, writes the row back with ``context["token"]`` and returns a
  result the model can read. Failures come back as ``{"success": False}`` so
  the model can say what went wrong.

* **A pre-save hook** on the ``rooms`` and ``router_status`` tables (the
  page). A page cannot call a function, so it writes a command instead: it
  saves a row with ``pending_action`` set ("check_in", "sync", ...). The
  hook runs before the save, does the work, and returns the row's new data,
  which the platform saves in place of what the page sent. The page gets the
  new password back from its own save. Raising refuses the save and the page
  sees the message. The hook decides on the row as stored, not on the page's
  copy (see room_hook): a room save without a command may change only the
  room's number, floor and type, and this function's own room writes carry
  a tag only it can make.

Nothing about a hotel is in this file. The router's address and login, the
hotspot server, the password rules and checkout behaviour come from the one
row of ``hifi-config``; each room type's speed and device cap from ``hifi-room-types``;
the rooms from ``hifi-rooms``. The page's onboarding writes all three.

The router is reached over its REST API (RouterOS 7, ``/rest``) with HTTP
basic auth, as a limited router user Hi-Fi makes (no admin rights). Its
certificate is self-signed, so it is pinned instead: its SHA-256 is saved at
Setup and every connection must present that one (PinnedAdapter). The login
and the pin are sealed with Workpeg Vault in the config row (see seal()).
"""
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import ssl
import sys
import tempfile
import time
from urllib.parse import quote, urlencode
from datetime import datetime, timedelta, timezone

import requests
import urllib3
from requests.adapters import HTTPAdapter

try:
    # Workpeg Vault (SDK 0.174+): a secret per business that only this
    # function can read. Missing only when this file runs outside the base
    # image (a plain `python` in tests), where every seal says Vault is off.
    from workpeg import vault
except ImportError:                       # pragma: no cover
    vault = None

SETUP_REQUIRED = "Please complete Hi-Fi setup first"

# TEST_ENV: which hotspot login methods Hi-Fi keeps on the router.
#   True  (a test router): plain-password logins (http-pap) are accepted as
#         well as http-chap, so any browser can log in, even one that does
#         not run the login page's JavaScript.
#   False (a real hotel): http-pap is removed, so a password never crosses
#         the network unscrambled. Set this before you release the peg.
# A constant, not an environment variable, because nothing can set one: the
# dev runner hands a function only PATH, HOME, LANG and PYTHON*, Docker mode
# hands it none, and the released platform has no settings for functions.
TEST_ENV = False
# (connect, read) seconds. Short, because a pre-save hook has a deadline (8 s
# in dev, the table reads and the runner's round trip included) and an
# unreachable router must fail inside it: a mistyped host that never answers
# should come back as "Can't reach ...", not as the API's bare timeout 400.
# A router on the hotel's LAN connects in well under a second; one reached
# through a tunnel (ngrok, for a demo) needs ~2 s for its first handshake,
# so the connect part allows 5.
ROUTER_TIMEOUT = (5, 6)

API = "https://api.workpeg.com"
PEG_HOST = "https://hi-fi.workpeg.com"

# Each table's own namespace label, which the page also uses to find them.
TABLES = {
    "rooms": "hifi-guest-rooms",
    "room_types": "hifi-room-types",
    "credentials": "hifi-credentials",
    "usage_snapshots": "hifi-usage",
    "router_status": "hifi-router",
    "config": "hifi-config",
    "audit_issues": "hifi-audit-issues",
    "protection": "hifi-protection",
}

# Fallbacks for a config row that leaves a preference out. Not hotel data:
# what a fresh install starts from.
DEFAULTS = {
    "router_port": 443,
    "hotspot_server": "all",
    "default_checkout_hours": 72,
    "password_length": 8,
    "password_charset": "lower",
    "auto_revoke": True,
}

# Password alphabets. No 0/O or 1/l/I in the readable ones: a guest copies
# the password off a card.
CHARSETS = {
    # The default: lowercase only, so no Shift key is needed anywhere: on a
    # phone, a TV remote, or a VNC session that drops Shift. Still no l/o/0/1.
    "lower": "abcdefghijkmnpqrstuvwxyz23456789",
    "alnum": "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789",
    "letters": "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ",
    "digits": "0123456789",
    "symbols": "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
               "!@#$%*-+=?",
}
STALE_DAYS = 7
MAX_HOURS = 24 * 30

ROOM_DEFAULTS = {
    "room_number": "",
    "floor": "",
    "room_type": "",
    "guest_name": "",
    "status": "vacant",
    "wifi_username": "",
    "wifi_password": "",
    "check_in_time": "",
    "check_out_time": "",
    "validity_hours": 0,
    "pending_action": "",
    "action_arg": "",
    # From 1.0.2: the guest's protection as asked for (kept when WiFi is
    # turned off and back on), and the row id of the room's active
    # credential, so a room command reads that one row and not the whole
    # history. Installs made before 1.0.2 get both columns when the owner
    # presses "Update Hi-Fi's tables" in Settings; until then they are left
    # out of every write (see Ctx.fit_room).
    "protection": "",
    "credential_id": "",
}

# The room fields only Hi-Fi's function writes. A page's save of a room
# keeps them as stored (see run_hook): a guest, a password or a checkout
# time comes only from a check-in, a new password, an extension and so on.
ROOM_MANAGED = ("guest_name", "status", "wifi_username", "wifi_password",
                "check_in_time", "check_out_time", "validity_hours",
                "protection", "credential_id")
# What a check-in takes from the page besides the command.
CHECK_IN_INPUTS = ("guest_name", "validity_hours", "room_type")

# Router logins Hi-Fi makes carry this at the start of their comment, so
# Hi-Fi only ever removes or reports its own logins (a login some other
# tool made, named "room..." or not, is left alone). 1.0.1 marked its
# logins "Hi-Fi: <guest>"; those still count as Hi-Fi's.
LOGIN_MARK = "hifi-room:"
LEGACY_MARK = "Hi-Fi: "

# Short histories. The credential history and the usage snapshots keep their
# newest rows only; older ones are removed a few at a time by the regular
# check (see prune_history). Snapshots are written once per USAGE_EVERY,
# however many Dashboards are open, and the router is read once per
# SYNC_EVERY: a check that arrives sooner gets the last one back.
CREDENTIAL_KEEP = 500
USAGE_KEEP = 3000
USAGE_EVERY = timedelta(minutes=15)
SYNC_EVERY = timedelta(seconds=45)
PRUNE_BATCH = 20


# Every outbound request of this call, as (label, seconds). Printed to
# stderr when the call ends: the dev runner shows a function's output under
# the call's line, so a slow step names itself.
TIMINGS = []


def timed(label, started):
    TIMINGS.append((label, time.monotonic() - started))


def report_timings(what, started):
    total = time.monotonic() - started
    steps = " · ".join(f"{label} {secs:.2f}s" for label, secs in TIMINGS)
    print(f"hi-fi {what}: {total:.2f}s total · {steps}", file=sys.stderr)


class HiFiError(Exception):
    """A failure worth telling a person about, in their words."""


# --------------------------------------------------------------------------
# Time. Every timestamp in the tables is UTC, "YYYY-MM-DDTHH:MM:SS", no zone
# suffix, so the page can read it with dates.to_epoch(value[:19], "UTC").
# --------------------------------------------------------------------------

def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def hours_left(expires, now):
    """Whole hours until *expires*, at least one: the router's limit-uptime
    for a login that should last until then."""
    if expires is None:
        return 1
    return max(1, math.ceil((expires - now).total_seconds() / 3600))


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_bool(value, default):
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:40]


# --------------------------------------------------------------------------
# Secrets, kept with Workpeg Vault
#
# The router's login never sits in a table in words. The config row's
# router_password column holds a sealed blob instead: the login (address,
# port, user, password) and the router's certificate fingerprint, encrypted
# and authenticated with a key only this function can derive
# (vault.derive). Staff who can read the table see only that a password is
# set. The blob is bound to the address, port and user it was made for, so
# changing the address in the table cannot send the password elsewhere.
#
# The cipher is the standard library's: HMAC-SHA256 as a key stream (CTR
# mode with a random 16-byte nonce) and HMAC-SHA256 over the result
# (encrypt-then-MAC), with separate keys derived from the Vault key. The
# base image has no third-party crypto package, and Workpeg builds the image
# without a network.
# --------------------------------------------------------------------------

SEAL_PREFIX = "hifi-sealed:v1:"
SEAL_LABEL = "hi-fi router login"

VAULT_OFF = ("Hi-Fi keeps the router's password in Workpeg Vault, which is "
             "off for this business. Please ask the owner to turn Workpeg "
             "Vault on, then enter the router password again in Hi-Fi's "
             "Settings.")
VAULT_CHANGED = ("Workpeg changed this business's Vault key, so Hi-Fi can "
                 "no longer read the router password it saved. Please ask "
                 "the owner or an admin to enter the router password again "
                 "in Hi-Fi's Settings.")
LOGIN_MOVED = ("The router's address, port or username changed since its "
               "password was saved. Please ask the owner or an admin to "
               "enter the router password again in Hi-Fi's Settings.")


def _b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _vault_key(context):
    """(key bytes, key id) for sealing, or HiFiError when Vault is off."""
    if vault is None:
        raise HiFiError(VAULT_OFF)
    try:
        return (bytes.fromhex(vault.derive(context, SEAL_LABEL)),
                str(vault.kid(context)))
    except vault.VaultUnavailable:
        raise HiFiError(VAULT_OFF)


def _subkeys(key):
    return (hmac.new(key, b"hi-fi enc", hashlib.sha256).digest(),
            hmac.new(key, b"hi-fi mac", hashlib.sha256).digest())


def _keystream(key, nonce, length):
    out, block = bytearray(), 0
    while len(out) < length:
        out += hmac.new(key, nonce + block.to_bytes(4, "big"),
                        hashlib.sha256).digest()
        block += 1
    return bytes(out[:length])


def seal(context, value):
    """value (JSON-able) -> "hifi-sealed:v1:<kid>:<nonce>:<data>:<tag>"."""
    key, kid = _vault_key(context)
    enc, mac = _subkeys(key)
    nonce = secrets.token_bytes(16)
    plain = json.dumps(value, separators=(",", ":")).encode()
    data = bytes(a ^ b for a, b in
                 zip(plain, _keystream(enc, nonce, len(plain))))
    body = f"{SEAL_PREFIX}{_b64(kid.encode())}:{_b64(nonce)}:{_b64(data)}"
    tag = hmac.new(mac, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}:{tag}"


def is_sealed(text):
    return str(text or "").startswith(SEAL_PREFIX)


def unseal(context, text):
    """The value seal() was given. Raises HiFiError when Vault is off, the
    key changed, or the blob was altered."""
    key, kid = _vault_key(context)
    parts = str(text)[len(SEAL_PREFIX):].split(":")
    if len(parts) != 4:
        raise HiFiError(VAULT_CHANGED)
    kid_part, nonce_part, data_part, tag = parts
    try:
        sealed_kid = _unb64(kid_part).decode()
    except (ValueError, UnicodeDecodeError):
        raise HiFiError(VAULT_CHANGED)
    if sealed_kid != kid:
        raise HiFiError(VAULT_CHANGED)
    enc, mac = _subkeys(key)
    body = str(text)[:-(len(tag) + 1)]
    want = hmac.new(mac, body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, tag):
        raise HiFiError(VAULT_CHANGED)
    nonce, data = _unb64(nonce_part), _unb64(data_part)
    plain = bytes(a ^ b for a, b in
                  zip(data, _keystream(enc, nonce, len(data))))
    return json.loads(plain.decode())


SIGNED = "hifi-signed:"


def is_signed(context, row_id, data):
    """Whether a room save is this function's own (see Ctx.save_room)."""
    arg = str((data or {}).get("action_arg") or "")
    if not arg.startswith(SIGNED):
        return False
    try:
        want = sign_write(context, row_id, data)
    except HiFiError:
        return False
    return hmac.compare_digest(arg[len(SIGNED):], want)


def sign_write(context, row_id, data):
    """A tag only this function can make, for a row it writes itself: the
    rooms hook keeps a page's save to what a page may change, and lets this
    function's own writes through whole when the tag matches."""
    key, _ = _vault_key(context)

    def same(v):
        # 24 and 24.0, None and "", read the same both ways
        if v is None:
            return ""
        if isinstance(v, float) and v.is_integer():
            return int(v)
        return v
    body = json.dumps({"row": str(row_id or ""), "data": {
        k: same(v) for k, v in sorted((data or {}).items())
        if k not in ("pending_action", "action_arg")}},
        separators=(",", ":"), sort_keys=True, default=str)
    return hmac.new(key, b"hi-fi row " + body.encode(),
                    hashlib.sha256).hexdigest()[:40]


# --------------------------------------------------------------------------
# Guest passwords out of search
#
# Workpeg's universal search indexes every cell of every row a person can
# read, and has no way to leave a column out. The room row still has to
# carry the guest's current WiFi password, because the desk hands it over.
# So it is stored scrambled ("~1" + a shift + the characters, each moved
# along the printable range by the shift and its position): a search for a
# password never matches it and a search hit never shows it. This is not
# encryption (the desk's own pages unscramble it, see components.py); the
# router's login, which nobody at the desk should see, is sealed with Vault
# above. The credential history keeps no passwords at all.
# --------------------------------------------------------------------------

SCRAMBLE_PREFIX = "~1"
PRINTABLE = "".join(chr(c) for c in range(33, 127))


def scramble(password):
    password = str(password or "")
    if not password or password.startswith(SCRAMBLE_PREFIX):
        return password
    n = len(PRINTABLE)
    shift = secrets.randbelow(n - 1) + 1
    out = [PRINTABLE[shift]]
    for i, ch in enumerate(password):
        at = PRINTABLE.find(ch)
        out.append(ch if at < 0 else PRINTABLE[(at + shift + i) % n])
    return SCRAMBLE_PREFIX + "".join(out)


def unscramble(text):
    text = str(text or "")
    if not text.startswith(SCRAMBLE_PREFIX) or len(text) < 3:
        return text
    n = len(PRINTABLE)
    shift = PRINTABLE.find(text[2])
    out = []
    for i, ch in enumerate(text[3:]):
        at = PRINTABLE.find(ch)
        out.append(ch if at < 0 else PRINTABLE[(at - shift - i) % n])
    return "".join(out)


# --------------------------------------------------------------------------
# Who is asking
#
# context["staff"]["role"] (SDK 0.176) is owner, admin, member or guest.
# The owner and admins run Setup. Managers are the owner, admins, and any
# staff member the owner lets write the Hi-Fi configuration table (an
# individual permission on that table, which is owner-written from 1.0.2).
# Router-wide commands need a manager; room commands stay open to the desk.
# --------------------------------------------------------------------------

def staff_role(context):
    staff = (context or {}).get("staff")
    if isinstance(staff, dict):
        return str(staff.get("role") or "")
    return ""


def is_owner_or_admin(context):
    return staff_role(context) in ("owner", "admin")


NOT_SETUP_ROLE = ("Only the business owner or an admin can set up Hi-Fi or "
                  "change how it reaches the router.")
NOT_MANAGER = ("Only a manager can do that: it changes guest WiFi for the "
               "whole hotel. Please ask the owner, an admin or a manager.")


# --------------------------------------------------------------------------
# Configuration, from the tables
# --------------------------------------------------------------------------

def router_host(value):
    host = str(value or "").strip()
    for prefix in ("https://", "http://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix):]
    return host.strip("/").strip()


def hotel_config(raw, login=None):
    """The config row, tidied, with defaults for anything left out. Raises
    SETUP_REQUIRED when the router part is missing. A host typed as a URL
    ("https://10.0.0.1/") is reduced to the host. *login* is the unsealed
    router login (see Ctx.config); without one, router_password is a login
    saved in words by 1.0.1, which Ctx.router seals on first use."""
    raw = raw if isinstance(raw, dict) else {}
    host = router_host(raw.get("router_host"))
    user = str(raw.get("router_username") or "").strip()
    password = str(raw.get("router_password") or "")
    port = as_int(raw.get("router_port"), 0) or DEFAULTS["router_port"]
    pin = ""
    if login is not None:
        # The sealed login answers only for the address, port and user it
        # was made for (see seal()).
        if (str(login.get("h", "")) != host or as_int(login.get("o")) != port
                or str(login.get("u", "")) != user):
            raise HiFiError(LOGIN_MOVED)
        password = str(login.get("p") or "")
        pin = str(login.get("fp") or "")
    elif is_sealed(password):
        raise HiFiError(VAULT_CHANGED)
    if not host or not user or not password:
        raise HiFiError(SETUP_REQUIRED)
    if port < 1 or port > 65535:
        raise HiFiError(f"Router port {port} is not a port number.")
    length = as_int(raw.get("password_length"), 0) or \
        DEFAULTS["password_length"]
    charset = str(raw.get("password_charset") or DEFAULTS["password_charset"])
    return {
        "router_host": host,
        "router_port": port,
        "router_username": user,
        "router_password": password,
        "cert_sha256": pin,
        "hotspot_server": (str(raw.get("hotspot_server") or "").strip()
                           or DEFAULTS["hotspot_server"]),
        "default_checkout_hours": (as_int(raw.get("default_checkout_hours"), 0)
                                   or DEFAULTS["default_checkout_hours"]),
        "password_length": min(32, max(6, length)),
        "password_charset": charset if charset in CHARSETS else "lower",
        "auto_revoke": as_bool(raw.get("auto_revoke"),
                               DEFAULTS["auto_revoke"]),
    }


def room_type_record(data):
    """A room type row as the router needs it. rate_limit is RouterOS's
    "rx/tx" in bits ("20M/20M"); empty means no limit."""
    name = str(data.get("name") or "").strip()
    return {
        "name": name,
        "rate_limit": str(data.get("rate_limit") or "").strip(),
        "speed": str(data.get("speed") or ""),
        "devices": max(1, as_int(data.get("max_devices"), 1)),
        "profile": f"hifi-{slug(name) or 'room'}",
    }


def speed_text(spec):
    rate = spec["rate_limit"]
    if not rate or rate in ("0", "0/0"):
        return "unlimited"
    return rate.split("/")[0].replace("M", " Mbps").replace("k", " kbps")


# The three protection profiles setup starts a hotel with. Starting points,
# not complete blocklists: staff edit them on the Kids & Controls page.
STARTER_PROTECTION = [
    {"profile_name": "unrestricted", "description": "No sites blocked",
     "blocked_domains": "", "is_default": True},
    {"profile_name": "child-safe",
     "description": "Blocks adult sites, social media, gambling and dating",
     "blocked_domains": ",".join([
         "pornhub.com", "xvideos.com", "xnxx.com", "xhamster.com",
         "redtube.com", "youporn.com", "onlyfans.com", "chaturbate.com",
         "facebook.com", "instagram.com", "tiktok.com", "snapchat.com",
         "x.com", "twitter.com", "reddit.com", "discord.com",
         "bet365.com", "pokerstars.com", "draftkings.com", "stake.com",
         "williamhill.com", "tinder.com", "bumble.com", "hinge.co",
         "grindr.com", "match.com"]),
     "is_default": False},
    {"profile_name": "teen-safe",
     "description": "Blocks adult sites and gambling",
     "blocked_domains": ",".join([
         "pornhub.com", "xvideos.com", "xnxx.com", "xhamster.com",
         "redtube.com", "youporn.com", "onlyfans.com", "chaturbate.com",
         "bet365.com", "pokerstars.com", "draftkings.com", "stake.com",
         "williamhill.com"]),
     "is_default": False},
]

PROTECTION_TABLE = {
    "name": "Hi-Fi protection profiles", "namespace": "hifi-protection",
    "alias": "protection_profiles", "permission": "740",
    "columns": [
        {"id": "profile_name", "name": "Profile", "type": "text",
         "position": 1000, "required": True},
        {"id": "description", "name": "Description", "type": "text",
         "position": 2000},
        {"id": "blocked_domains", "name": "Blocked sites", "type": "text",
         "position": 3000},
        {"id": "is_default", "name": "Default", "type": "boolean",
         "position": 4000},
        {"id": "created_at", "name": "Created", "type": "text",
         "position": 5000},
    ],
}


def protection_from_profile(profile_name):
    """"hifi-deluxe--child-safe" is protected by child-safe; "hifi-deluxe"
    by nothing."""
    name = str(profile_name or "")
    return name.split("--", 1)[1] if "--" in name else ""


def domain_list(value):
    """Blocked sites from a comma-, space- or line-separated text or a list,
    tidied: lower case, no scheme, path or leading "*." or "www."."""
    items = value if isinstance(value, list) else \
        re.split(r"[,\s]+", str(value or ""))
    out = []
    for d in items:
        d = str(d).strip().lower()
        d = re.sub(r"^[a-z]+://", "", d).split("/")[0]
        for lead in ("*.", "www."):
            if d.startswith(lead):
                d = d[len(lead):]
        if d and "." in d and d not in out:
            out.append(d)
    return out


def generate_password(config):
    alphabet = CHARSETS[config["password_charset"]]
    return "".join(secrets.choice(alphabet)
                   for _ in range(config["password_length"]))


# --------------------------------------------------------------------------
# MikroTik REST
# --------------------------------------------------------------------------

class PinnedAdapter(HTTPAdapter):
    """HTTPS that trusts exactly one certificate: the one whose SHA-256 was
    saved at Setup. A MikroTik's certificate is self-signed, so there is no
    authority to check it against; pinning it is what stops anyone between
    Workpeg and the hotel from posing as the router and collecting its
    login. urllib3 checks the fingerprint on every new connection."""

    def __init__(self, fingerprint, **kwargs):
        self.fingerprint = fingerprint
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self.fingerprint
        return super().init_poolmanager(*args, **kwargs)


def cert_sha256(host, port):
    """The SHA-256 of the certificate the router presents, as hex. Read at
    Setup (and when the owner enters the password again) and saved with the
    login; every later call must meet the same certificate."""
    started = time.monotonic()
    tls = ssl.create_default_context()
    tls.check_hostname = False
    tls.verify_mode = ssl.CERT_NONE           # self-signed: pinned instead
    try:
        with socket.create_connection((host, port),
                                      timeout=ROUTER_TIMEOUT[0]) as raw:
            raw.settimeout(ROUTER_TIMEOUT[1])
            with tls.wrap_socket(raw, server_hostname=host) as conn:
                der = conn.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError):
        timed("router certificate FAILED", started)
        raise HiFiError(
            f"Can't reach the router at {host}:{port}. Check that it is "
            f"turned on and plugged in, then try again.")
    timed("router certificate", started)
    if not der:
        raise HiFiError("The router didn't show a security certificate, so "
                        "Hi-Fi can't check it is talking to your router.")
    return hashlib.sha256(der).hexdigest()


def pin_text(fingerprint):
    """"AB:CD:..." for people: the first 8 bytes, enough to compare."""
    f = str(fingerprint or "").upper()
    return ":".join(f[i:i + 2] for i in range(0, min(len(f), 16), 2))


class Router:
    def __init__(self, config):
        self.host = config["router_host"]
        self.port = config["router_port"]
        self.server = config["hotspot_server"]
        self.address = (self.host if self.port == 443
                        else f"{self.host}:{self.port}")
        self.base = f"https://{self.host}:{self.port}/rest"
        self.auth = (config["router_username"], config["router_password"])
        self.pin = str(config.get("cert_sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", self.pin):
            # Never send the login to a router whose certificate is unknown.
            raise HiFiError("Hi-Fi hasn't checked this router's security "
                            "certificate yet. Please ask the owner or an "
                            "admin to enter the router password again in "
                            "Hi-Fi's Settings.")
        self.http = self.session()            # one TLS handshake per call

    def session(self):
        s = requests.Session()
        s.mount("https://", PinnedAdapter(self.pin))
        return s

    def request(self, method, path, data=None, http=None):
        started = time.monotonic()
        try:
            # verify=False only skips the certificate authority, which a
            # self-signed router has none of; PinnedAdapter still refuses
            # any certificate but the one saved at Setup.
            r = (http or self.http).request(
                method, f"{self.base}{path}", json=data,
                auth=self.auth, verify=False, timeout=ROUTER_TIMEOUT)
        except requests.exceptions.SSLError as e:
            timed(f"router {path} REFUSED", started)
            print(f"hi-fi: router TLS refused: {e}", file=sys.stderr)
            raise HiFiError(
                f"The router at {self.address} showed a different security "
                f"certificate from the one saved at Setup, so Hi-Fi didn't "
                f"send it anything. If the router or its certificate was "
                f"replaced, ask the owner or an admin to enter the router "
                f"password again in Settings.")
        except requests.RequestException as e:
            timed(f"router {path} FAILED", started)
            raise HiFiError(
                f"Can't reach the router at {self.address}. Check that it "
                f"is turned on and plugged in, then try again.")
        timed(f"router {path.split('?')[0]}", started)
        if r.status_code == 401:
            raise HiFiError("The router did not accept Hi-Fi's username or "
                            "password. Check them in Settings.")
        if r.status_code >= 400:
            detail = r.text
            try:
                body = r.json()
                detail = body.get("detail") or body.get("message") or detail
            except ValueError:
                pass
            # The router's own words are for whoever debugs it, not the
            # front desk: they go to the log.
            print(f"hi-fi: router refused {method} {path.split('?')[0]}: "
                  f"{detail}", file=sys.stderr)
            raise HiFiError("The router didn't accept that change. Please "
                            "try again. If it keeps happening, ask whoever "
                            "looks after your router.")
        if not r.content:
            return {}
        try:
            return r.json()
        except ValueError:
            return {}

    def users(self):
        return self.request("GET", "/ip/hotspot/user") or []

    def find_users(self, name):
        return self.request("GET", f"/ip/hotspot/user?name={name}") or []

    def active(self):
        return self.request("GET", "/ip/hotspot/active") or []

    def active_for(self, name):
        return self.request("GET", f"/ip/hotspot/active?user={name}") or []

    def ensure_profile(self, spec, protection=""):
        """The guest profile for a room type, and for a protection when one
        is given, created or brought in line: the type's speed and device cap
        and, for a protected guest, the protection's address list, which the
        router fills with that guest's address once they log in and which
        the protection's firewall rules match on. "0/0" is no speed limit.

        A guest has one profile, so a protected guest's is named for both:
        "hifi-deluxe--child-safe"."""
        name = spec["profile"] + (f"--{protection}" if protection else "")
        want_list = f"hifi-protect-{protection}" if protection else ""
        rate = spec["rate_limit"] or "0/0"
        body = {"rate-limit": rate, "shared-users": str(spec["devices"]),
                "address-list": want_list}
        found = self.request(
            "GET", f"/ip/hotspot/user/profile?name={name}") or []
        if found:
            p = found[0]
            if (p.get("rate-limit", "") != rate
                    or p.get("shared-users") != str(spec["devices"])
                    or p.get("address-list", "") != want_list):
                self.request("PATCH", f"/ip/hotspot/user/profile/{p['.id']}",
                             body)
        else:
            body["name"] = name
            self.request("PUT", "/ip/hotspot/user/profile", body)
        return name

    def protection_of(self, username):
        """A guest's protection, read off their profile's name ("" when
        none). The router is where protection is enforced, so it is also
        where Hi-Fi reads it back."""
        users = self.find_users(username)
        return protection_from_profile(users[0].get("profile", "")) \
            if users else ""

    def set_user_profile(self, username, profile):
        """Move a guest to another profile without touching their password,
        then drop their live sessions so it applies now: their devices sign
        straight back in with the login cookie, under the new profile. Their
        open connections go too, because the protection rules only see a
        site's name when a connection starts: a page opened before the
        change would otherwise keep working until the browser closed it."""
        users = self.find_users(username)
        for u in users:
            self.request("PATCH", f"/ip/hotspot/user/{u['.id']}",
                         {"profile": profile})
        addresses = []
        for s in self.active_for(username):
            if s.get("address"):
                addresses.append(s["address"])
            self.request("DELETE", f"/ip/hotspot/active/{s['.id']}")
        self.forget_connections(addresses)
        return len(users)

    def forget_connections(self, addresses):
        """Clear the router's open connections from these device addresses,
        in one call (a guest can hold dozens). Best effort: the profile has
        changed either way, and the connections end by themselves later.
        Returns how many were cleared."""
        try:
            ids = [c[".id"] for a in addresses
                   for c in self.request(
                       "GET", f"/ip/firewall/connection?src-address={a}"
                              f"&.proplist=.id") or []]
            if ids:
                self.request("POST", "/ip/firewall/connection/remove",
                             {".id": ",".join(ids)})
            return len(ids)
        except HiFiError:
            return 0

    def sync_protection(self, slug, domains, deadline=None):
        """Bring the router's firewall rules for one protection in line with
        its blocked sites: one rule per site name and per sub-site
        (example.com and *.example.com), rejecting HTTPS to it for guests on
        the protection's address list, plus one dropping QUIC so browsers
        fall back to connections the rules can see. Rules are recognised by
        their comment; others are never touched. With a *deadline*
        (time.monotonic()), stops changing rules once it passes. Returns
        (added, removed, finished)."""
        prefix = f"Hi-Fi protect {slug}: "
        source = f"hifi-protect-{slug}"
        want = {}
        if domains:
            want[prefix + "quic"] = {
                "chain": "forward", "src-address-list": source,
                "protocol": "udp", "dst-port": "443", "action": "drop"}
        for d in domains:
            for host in (d, f"*.{d}"):
                want[prefix + host] = {
                    "chain": "forward", "src-address-list": source,
                    "protocol": "tcp", "tls-host": host,
                    "action": "reject", "reject-with": "tcp-reset"}
        have = {r.get("comment", ""): r
                for r in self.request("GET", "/ip/firewall/filter") or []
                if str(r.get("comment", "")).startswith(prefix)}
        added = removed = 0
        todo = [("add", c, rule) for c, rule in want.items()
                if c not in have] + \
               [("remove", c, r) for c, r in have.items() if c not in want]
        for verb, comment, rule in todo:
            if deadline is not None and time.monotonic() > deadline:
                return added, removed, False
            if verb == "add":
                self.request("PUT", "/ip/firewall/filter",
                             dict(rule, comment=comment))
                added += 1
            else:
                self.request("DELETE", f"/ip/firewall/filter/{rule['.id']}")
                removed += 1
        return added, removed, True

    def create_user(self, name, password, profile, hours, comment):
        return self.request("PUT", "/ip/hotspot/user", {
            "name": name,
            "password": password,
            "server": self.server,
            "profile": profile,
            "limit-uptime": f"{hours}h",
            "comment": comment,
        })

    def set_uptime(self, name, hours):
        users = self.find_users(name)
        for u in users:
            self.request("PATCH", f"/ip/hotspot/user/{u['.id']}",
                         {"limit-uptime": f"{hours}h"})
        return len(users)

    def remove_user(self, name):
        """Delete the login, drop its live sessions and forget its saved
        login cookies, so turning WiFi off (or a new password) really
        disconnects the guest's devices. Without the cookies going too, a
        device that knew the OLD password would be signed straight back in
        by its cookie after a new one was issued. Returns how many logins
        were removed."""
        users = self.find_users(name)
        for u in users:
            self.request("DELETE", f"/ip/hotspot/user/{u['.id']}")
        for s in self.active_for(name):
            self.request("DELETE", f"/ip/hotspot/active/{s['.id']}")
        for c in self.request("GET", f"/ip/hotspot/cookie?user={name}") or []:
            self.request("DELETE", f"/ip/hotspot/cookie/{c['.id']}")
        return len(users)

    def apply_login_mode(self, test_env):
        """Bring the login methods of the hotspot server profiles Hi-Fi uses
        (one server, or every one for "all") in line with TEST_ENV: add or
        remove http-pap, and leave every other method as it is. Returns the
        profiles it changed."""
        servers = self.request("GET", "/ip/hotspot") or []
        used = {s.get("profile") for s in servers
                if self.server == "all" or s.get("name") == self.server}
        changed = []
        for p in self.request("GET", "/ip/hotspot/profile") or []:
            if p.get("name") not in used:
                continue
            have = [m for m in str(p.get("login-by", "")).split(",") if m]
            if test_env:
                want = have + ([] if "http-pap" in have else ["http-pap"])
            else:
                want = [m for m in have if m != "http-pap"] or ["http-chap"]
            if want != have:
                self.request("PATCH", f"/ip/hotspot/profile/{p['.id']}",
                             {"login-by": ",".join(want)})
                changed.append(p.get("name", ""))
        return changed

    def read_many(self, paths):
        """Several reads at once, each on its own connection. Through a
        tunnel every answer takes ~0.7 s, so the regular check's five reads
        in a row cost ~3.5 s of a pre-save's 8; at once, about one. Returns
        {path: answer}; any failure raises, as a single read would."""
        from concurrent.futures import ThreadPoolExecutor

        def one(path):
            return path, self.request("GET", path, http=self.session())
        with ThreadPoolExecutor(max_workers=len(paths)) as pool:
            return dict(pool.map(one, paths))

    def health(self):
        res = self.request("GET", "/system/resource") or {}
        ident = self.request("GET", "/system/identity") or {}
        return self.health_from(res, ident)

    @staticmethod
    def health_from(res, ident):
        res, ident = res or {}, ident or {}
        return {
            "identity": ident.get("name", ""),
            "board": res.get("board-name", ""),
            "version": res.get("version", ""),
            "uptime": res.get("uptime", ""),
            "cpu_load": as_int(res.get("cpu-load")),
            "free_memory": as_int(res.get("free-memory")),
            "total_memory": as_int(res.get("total-memory")),
        }


# --------------------------------------------------------------------------
# Workpeg Tables, with this call's token
# --------------------------------------------------------------------------

CHANGED_MEANWHILE = ("Someone else saved this at the same moment, so Hi-Fi "
                     "changed nothing. Please reload the page and try "
                     "again.")


class TablesError(HiFiError):
    """A refused Tables API call, keeping the status so a remembered table
    uuid that stopped answering can be told from any other refusal."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


#: Table uuids already found, per business, for the life of this process.
#: A long-running function server keeps them across calls; a runner that
#: starts a process per call (`project serve --with process`) has the file
#: copy instead (see Tables._cache_file).
_UUIDS = {}


# table uuid -> its column ids, for the life of the container.
_COLUMNS = {}


class Tables:
    def __init__(self, token, business):
        if not token or not business:
            raise HiFiError("Hi-Fi could not sign in to save your changes. "
                            "Please reload the page and try again.")
        self.base = f"{API}/v1/businesses/{business}/tables"
        self.headers = {"Authorization": f"Bearer {token}"}
        self.business = business
        self.uuids = None
        self.from_cache = False       # uuids remembered, not listed this call
        self.listed = False
        # One connection for every Tables call this run makes: a new TLS
        # handshake per request cost ~0.9 s each, and a sync makes about
        # ten, past the 8 s a pre-save hook gets.
        self.http = requests.Session()

    def _req(self, method, path, body=None, http=None, headers=None):
        started = time.monotonic()
        r = (http or self.http).request(method, f"{self.base}{path}",
                                        json=body,
                                        headers=dict(self.headers,
                                                     **(headers or {})),
                                        timeout=10)
        name = next((k for k, ns in TABLES.items()
                     if self.uuids and self.uuids.get(ns)
                     and self.uuids[ns] in path), "tables")
        timed(f"api {method} {name}", started)
        if r.status_code >= 400:
            # What to do first; the detail after, for whoever debugs it.
            print(f"hi-fi: tables {r.status_code} on {method} {name}: "
                  f"{r.text[:200]}", file=sys.stderr)
            raise TablesError("Hi-Fi couldn't save that just now. Please "
                              "try again in a moment.", r.status_code)
        if not r.content:
            return {}
        return r.json()

    @staticmethod
    def _items(body):
        if isinstance(body, dict):
            return body.get("results", [])
        return body or []

    # ---- finding the tables -------------------------------------------------
    #
    # Every Hi-Fi table is found with ONE listing, and the uuids are then
    # remembered between calls: the listing is a whole round trip (2.3 s of a
    # 5 s sync when the API is slow) before any real read can start, and the
    # answer only changes when a table is deleted and made again. A
    # remembered uuid that is refused is forgotten, listed afresh and tried
    # once more (see _on), so a stale one costs one retry, never a failure.

    def _cache_file(self):
        safe = re.sub(r"[^A-Za-z0-9-]", "", str(self.business))[:64]
        folder = os.environ.get("HIFI_TABLE_CACHE_DIR") or \
            tempfile.gettempdir()
        return os.path.join(folder, f"hifi-tables-{safe}.json")

    def _load_cache(self):
        if self.business in _UUIDS:
            return dict(_UUIDS[self.business])
        try:
            with open(self._cache_file()) as f:
                got = json.load(f)
            if isinstance(got, dict):
                return {str(k): str(v) for k, v in got.items()}
        except (OSError, ValueError):
            pass
        return {}

    def _save_cache(self):
        _UUIDS[self.business] = dict(self.uuids or {})
        path = self._cache_file()
        try:
            with open(path + ".tmp", "w") as f:
                json.dump(self.uuids, f)
            os.replace(path + ".tmp", path)
        except OSError:
            pass                       # a read-only disk: memory only

    def forget(self):
        """Drop the remembered uuids: the next lookup lists afresh."""
        _UUIDS.pop(self.business, None)
        try:
            os.remove(self._cache_file())
        except OSError:
            pass
        self.uuids = {}
        self.from_cache = False
        self.listed = False

    def _list(self):
        """Every Hi-Fi table by namespace. A namespace is only a label that
        anyone who can make a table can give theirs, so when two tables
        carry one of Hi-Fi's, the one made first (at setup) is Hi-Fi's and
        a later look-alike is ignored."""
        self.listed = True
        self.from_cache = False
        fresh, made = {}, {}
        for t in self._items(self._req("GET", "/")):
            ns = t.get("namespace", "")
            when = str(t.get("created_at") or "")
            if ns and (ns not in fresh or (when and when < made[ns])):
                fresh[ns], made[ns] = t["uuid"], when
            if t.get("uuid") and isinstance(t.get("columns"), list):
                _COLUMNS[t["uuid"]] = [str(c.get("id") or "")
                                       for c in t["columns"]]
        self.uuids = fresh
        self._save_cache()

    def uuid(self, key):
        """A table's uuid by its namespace label."""
        if self.uuids is None:
            self.uuids = self._load_cache()
            self.from_cache = bool(self.uuids)
        ns = TABLES[key]
        if ns not in self.uuids and not self.listed:
            self._list()
        if ns not in self.uuids:
            found = self._items(self._req("GET", f"/?namespace={ns}"))
            if found:
                found.sort(key=lambda t: str(t.get("created_at") or "~"))
                self.uuids[ns] = found[0]["uuid"]
            elif key == "audit_issues":
                # Added after setup existed: made the first time an audit
                # needs it, so no install has to run setup again.
                self.uuids[ns] = self._req("POST", "/", ISSUES_TABLE)["uuid"]
            else:
                raise HiFiError(SETUP_REQUIRED)
            self._save_cache()
        return self.uuids[ns]

    def _on(self, key, call):
        """call(uuid) on a table. A remembered uuid that is refused (the
        table was deleted and made again, or this cache belongs to another
        install) is forgotten, listed afresh, and tried once more."""
        try:
            return call(self.uuid(key))
        except TablesError as e:
            if not self.from_cache or e.status not in (401, 403, 404):
                raise
            print(f"hi-fi: remembered table for {key} refused "
                  f"({e.status}); listing again", file=sys.stderr)
            self.forget()
            return call(self.uuid(key))

    def rows(self, key, http=None):
        def read(uuid):
            out, offset, page = [], 0, 500
            while True:
                batch = self._items(self._req(
                    "GET", f"/{uuid}/rows/?limit={page}&offset={offset}",
                    http=http))
                out.extend(batch)
                if len(batch) < page:
                    return out
                offset += page
        return self._on(key, read)

    def add(self, key, data):
        return self._on(key, lambda u: self._req(
            "POST", f"/{u}/rows/",
            {"data": data, "position": now_utc().timestamp()}))

    def add_many(self, key, items):
        if not items:
            return []
        base = now_utc().timestamp()
        return self._on(key, lambda u: self._req(
            "POST", f"/{u}/bulk-create/", [
                {"data": d, "position": base + i / 1000}
                for i, d in enumerate(items)]))

    def delete(self, key, row_id):
        return self._on(key, lambda u: self._req(
            "DELETE", f"/{u}/rows/{row_id}/"))

    def get_row(self, key, row_id):
        return self._on(key, lambda u: self._req(
            "GET", f"/{u}/rows/{row_id}/"))

    def update(self, key, row_id, data, if_match=None):
        """data is replaced whole on PATCH: callers pass every column. With
        if_match (the row's fingerprint as read), the API writes only if
        nobody saved the row since; otherwise 409, and this raises
        CHANGED_MEANWHILE."""
        headers = {"If-Match": str(if_match)} if if_match else None
        try:
            return self._on(key, lambda u: self._req(
                "PATCH", f"/{u}/rows/{row_id}/", {"data": data},
                headers=headers))
        except TablesError as e:
            if e.status == 409:
                raise TablesError(CHANGED_MEANWHILE, 409)
            raise

    def table(self, key):
        """The table object (permission, owner, columns)."""
        got = self._on(key, lambda u: self._req("GET", f"/{u}/"))
        if isinstance(got, dict) and isinstance(got.get("columns"), list):
            _COLUMNS[got.get("uuid") or self.uuid(key)] = [
                str(c.get("id") or "") for c in got["columns"]]
        return got

    def columns(self, key):
        """A table's column ids, read once per container."""
        uuid = self.uuid(key)
        if uuid not in _COLUMNS:
            self.table(key)
        return _COLUMNS.get(uuid) or []

    def page(self, key, limit, offset=0):
        """One page of rows, newest first (rows come back by position, and
        Hi-Fi adds rows with the time as their position)."""
        return self._on(key, lambda u: self._items(self._req(
            "GET", f"/{u}/rows/?limit={limit}&offset={offset}")))


# Audit findings as records: one row per issue, open until a later audit no
# longer finds it, then resolved with when and how. The audit's history.
ISSUES_TABLE = {
    "name": "Hi-Fi audit issues", "namespace": "hifi-audit-issues",
    "alias": "audit_issues", "permission": "760",
    "columns": [
        {"id": c, "name": c, "type": "text", "position": 1000 * (i + 1)}
        for i, c in enumerate([
            "issue_key", "type", "severity", "room_number", "login",
            "detail", "status", "first_seen", "updated_at", "resolved_at",
            "resolution"])],
}
ISSUE_FIELDS = ISSUES_TABLE["columns"]


def issue_key(f):
    return f"{f['type']}|{f.get('room', '')}|{f.get('user', '')}"


def issue_record(data):
    return {c["id"]: (data or {}).get(c["id"]) or "" for c in ISSUE_FIELDS}


# --------------------------------------------------------------------------
# One call's state: config, router, tables, and what has been read once
# --------------------------------------------------------------------------

class Ctx:
    def __init__(self, context):
        self.context = context
        self.business = context.get("business") or ""
        self._token = context.get("token")
        self._tables = None
        self._config = None
        self._router = None
        self._types = None
        self._rooms = None
        self._creds = None
        self._issues = None
        self._config_rows = None
        self._type_rows = None

    @property
    def tables(self):
        if self._tables is None:
            self._tables = Tables(self._token, self.business)
        return self._tables

    def config_row(self):
        """The one hifi-config row ({"id", "data", "fingerprint"}), or None."""
        rows = self._config_rows if self._config_rows is not None \
            else self.tables.rows("config")
        self._config_rows = rows
        return rows[0] if rows else None

    @property
    def config(self):
        if self._config is None:
            row = self.config_row()
            raw = row["data"] if row else {}
            sealed = str(raw.get("router_password") or "")
            login = unseal(self.context, sealed) if is_sealed(sealed) \
                else None
            self._config = hotel_config(raw, login)
        return self._config

    @property
    def router(self):
        if self._router is None:
            config = self.config
            if not config["cert_sha256"]:
                # A login 1.0.1 saved in words: pin the certificate the
                # router shows now, then seal both, so the password leaves
                # the table on the first call after the update.
                config = dict(config)
                config["cert_sha256"] = cert_sha256(
                    config["router_host"], config["router_port"])
                self.save_login(config)
                self._config = config
            self._router = Router(config)
        return self._router

    def save_login(self, config, must=False):
        """Seal the router login into the config row (If-Match, so a newer
        save is never overwritten). With must=False a refusal is only
        logged: the call goes on with the login it has."""
        row = self.config_row()
        if row is None:
            raise HiFiError(SETUP_REQUIRED)
        data = dict(row["data"])
        data["router_host"] = config["router_host"]
        data["router_port"] = config["router_port"]
        data["router_username"] = config["router_username"]
        try:
            data["router_password"] = seal(self.context, {
                "h": config["router_host"], "o": config["router_port"],
                "u": config["router_username"],
                "p": config["router_password"],
                "fp": config["cert_sha256"]})
            saved = self.tables.update("config", row["id"], data,
                                       if_match=row.get("fingerprint"))
        except HiFiError as e:
            if must:
                raise
            print(f"hi-fi: router login not sealed yet: {e}",
                  file=sys.stderr)
            return False
        row["data"] = data
        if isinstance(saved, dict) and saved.get("fingerprint"):
            row["fingerprint"] = saved["fingerprint"]
        return True

    def is_manager(self):
        """The owner, an admin, or someone the owner lets write the Hi-Fi
        configuration table. That last is asked of the platform itself: a
        save of the config row as it is, If-Match, with this caller's
        token, which the API refuses unless they may write the table. A
        table still open to all staff (an install from before 1.0.2 whose
        owner hasn't updated its tables) has no managers but the owner and
        admins."""
        if getattr(self, "_manager", None) is None:
            self._manager = is_owner_or_admin(self.context) or \
                self._can_write_config()
        return self._manager

    def _can_write_config(self):
        try:
            table = self.tables.table("config")
            perm = str(table.get("permission") or "")
            if len(perm) != 3 or int(perm[1]) & 2:
                return False                  # every staff member can write
            row = self.config_row()
            if row is None:
                return False
            # Straight to the API: a refusal here is the answer, not a
            # remembered table gone stale (Tables._on would list again).
            self.tables._req(
                "PATCH", f"/{self.tables.uuid('config')}/rows/{row['id']}/",
                {"data": dict(row["data"])},
                headers={"If-Match": str(row.get("fingerprint") or "")})
            self._config_rows = None          # the fingerprint moved
            return True
        except TablesError as e:
            if e.status in (401, 403, 404, 409):
                return False
            raise

    def require_manager(self):
        if not self.is_manager():
            raise HiFiError(NOT_MANAGER)

    def require_setup_role(self):
        if not is_owner_or_admin(self.context):
            raise HiFiError(NOT_SETUP_ROLE)

    def room_types(self):
        """name (lower case) -> room type, from hifi-room-types."""
        if self._types is None:
            self._types = {}
            rows = self._type_rows if self._type_rows is not None \
                else self.tables.rows("room_types")
            for r in rows:
                spec = room_type_record(r["data"])
                if spec["name"]:
                    self._types[spec["name"].lower()] = spec
        return self._types

    def protections(self):
        """slug -> {"name", "description", "domains", "is_default", "id"},
        from hifi-protection. Empty when the table is not set up yet."""
        if getattr(self, "_protections", None) is None:
            self._protections = {}
            self._protections_error = ""
            try:
                rows = self.tables.rows("protection")
            except HiFiError as e:
                # No table yet means no protection set up: everyone is
                # unrestricted, as before. A table that is there but could
                # not be read is different: a check-in must not quietly
                # leave a child's room unprotected (see protection_for).
                rows = []
                if str(e) != SETUP_REQUIRED:
                    self._protections_error = str(e)
            for r in rows:
                d = r["data"]
                key = slug(d.get("profile_name", ""))
                if key:
                    self._protections[key] = {
                        "id": r["id"], "name": key,
                        "description": d.get("description", "") or "",
                        "domains": domain_list(d.get("blocked_domains", "")),
                        "is_default": bool(d.get("is_default")),
                        "created_at": d.get("created_at", "") or ""}
        return self._protections

    def protection_for(self, wanted):
        """The protection slug a check-in or reassignment gets: the one
        asked for, else the hotel's default; "" when it blocks nothing."""
        profiles = self.protections()
        if getattr(self, "_protections_error", ""):
            raise HiFiError("Hi-Fi couldn't read the protection profiles "
                            "just now, so it changed nothing: a guest who "
                            "should be protected would not have been. "
                            "Please try again in a moment.")
        key = slug(wanted) if wanted else ""
        if key and key not in profiles and key != "unrestricted":
            known = ", ".join(profiles) or "none yet"
            raise HiFiError(f"There is no protection called {wanted}. "
                            f"Choose one of: {known}.")
        if not key:
            key = next((k for k, p in profiles.items() if p["is_default"]),
                       "")
        chosen = profiles.get(key)
        return key if chosen and chosen["domains"] else ""

    def room_type(self, name):
        types = self.room_types()
        spec = types.get(str(name or "").strip().lower())
        if spec is None:
            known = ", ".join(t["name"] for t in types.values()) or "none yet"
            raise HiFiError(f"{name or 'This room'} has no room type Hi-Fi "
                            f"knows. Room types: {known}.")
        return spec

    def type_or_none(self, name):
        return self.room_types().get(str(name or "").strip().lower())

    def prefetch(self, keys):
        """Read several tables at once, each on its own connection: one
        listing finds every uuid, then the reads overlap instead of queuing
        (four reads in ~0.3 s rather than ~1.2 s)."""
        from concurrent.futures import ThreadPoolExecutor
        for key in keys:                     # remembered, or one listing,
            self.tables.uuid(key)            # before any thread starts

        def read(key):
            return key, self.tables.rows(key, http=requests.Session())

        with ThreadPoolExecutor(max_workers=len(keys)) as pool:
            got = dict(pool.map(read, keys))
        if "config" in got:
            self._config_rows = got["config"]
        if "rooms" in got:
            self._rooms = got["rooms"]
        if "credentials" in got:
            self._creds = got["credentials"]
        if "room_types" in got:
            self._type_rows = got["room_types"]

    def rooms(self):
        if self._rooms is None:
            self._rooms = self.tables.rows("rooms")
        return self._rooms

    def room_row(self, number):
        number = str(number).strip()
        row = next((r for r in self.rooms()
                    if str(r["data"].get("room_number", "")).lower()
                    == number.lower()), None)
        if row is None:
            raise HiFiError(f"Room {number} isn't in Hi-Fi's room list.")
        return row

    def fit_room(self, data):
        """Room data with only the columns this install's rooms table has:
        the API refuses a key that is not a column, and tables made before
        1.0.2 have no protection or credential_id until the owner updates
        them."""
        try:
            have = set(self.tables.columns("rooms"))
        except HiFiError:
            have = set()
        if not have:
            have = set(ROOM_DEFAULTS) - {"protection", "credential_id"}
        return {k: v for k, v in data.items() if k in have}

    def has_room_column(self, name):
        return name in self.fit_room({name: ""})

    def save_room(self, row, data):
        """Write a room as this function: the save carries a tag only this
        function can make (sign_write), so the rooms hook takes it whole,
        and If-Match with the fingerprint the row was read with, so it never
        undoes a save someone made in between (that is refused, and the
        command fails with "please reload")."""
        data = self.fit_room(room_record(data))
        data["pending_action"] = ""
        data["action_arg"] = SIGNED + sign_write(self.context, row["id"],
                                                 data)
        got = self.tables.update("rooms", row["id"], data,
                                 if_match=row.get("fingerprint"))
        data["action_arg"] = ""
        saved = (got or {}).get("data") if isinstance(got, dict) else None
        if isinstance(saved, dict) and any(
                str(saved.get(k) or "") != str(data.get(k) or "")
                for k in ("guest_name", "status", "wifi_username")
                if k in data):
            raise HiFiError("Hi-Fi couldn't save room "
                            f"{data.get('room_number', '')} just now. Please "
                            "reload the page and try again.")
        row["data"] = data
        if isinstance(got, dict) and got.get("fingerprint"):
            row["fingerprint"] = got["fingerprint"]
        return data

    def add_room(self, data):
        data = self.fit_room(room_record(data))
        data["pending_action"] = ""
        data["action_arg"] = SIGNED + sign_write(self.context, "", data)
        made = self.tables.add("rooms", data)
        data["action_arg"] = ""
        return made, data

    # ---- router logins ------------------------------------------------------

    def login_owner(self, name, but=""):
        """The room number of another guest (not room *but*) whose WiFi is
        the login *name*, or ""."""
        for r in self.rooms():
            d = room_record(r["data"])
            if (d["wifi_username"] == name and d["guest_name"]
                    and d["status"] != "vacant"
                    and d["room_number"] != str(but)):
                return d["room_number"]
        return ""

    def free_login_name(self, number):
        """The login a room's guest gets: "room" + the room's name, unless
        another room's guest already has that one (rooms "1-01" and "101"
        would both be room101); then the name gets a short suffix made from
        this room's own name."""
        name = login_name(number)
        if not self.login_owner(name, but=number):
            return name
        tail = hashlib.sha256(str(number).encode()).hexdigest()[:6]
        return f"{name[:24]}-{tail}"

    def remove_login(self, name, number):
        """Take a room's login off the router, but only Hi-Fi's own login,
        and never one that another room's guest is using. Returns how many
        were removed."""
        if not name:
            return 0
        other = self.login_owner(name, but=number)
        if other:
            print(f"hi-fi: kept login {name}: room {other}'s guest uses it",
                  file=sys.stderr)
            return 0
        return self.router.remove_user(name)

    def credentials(self):
        if self._creds is None:
            self._creds = self.tables.rows("credentials")
        return self._creds

    def retire_credential(self, room, to_status="revoked"):
        """Mark the room's active credential revoked (or expired). Reads
        that one row when the room knows its id; on tables made before
        1.0.2 (no credential_id), the room's rows in the history instead."""
        cid = str(room.get("credential_id") or "")
        if not cid:
            n = self.set_credential_status(room["room_number"], "active",
                                           to_status)
            if to_status == "revoked":
                n += self.set_credential_status(room["room_number"],
                                                "expired", "revoked")
            return n
        try:
            row = self.tables.get_row("credentials", cid)
        except TablesError as e:
            if e.status == 404:          # trimmed from the history already
                room["credential_id"] = ""
                return 0
            raise
        d = credential_record(row.get("data") or {})
        room["credential_id"] = ""
        if d["status"] in ("active", "expired") and d["status"] != to_status:
            d["status"] = to_status
            self.tables.update("credentials", cid, d)
            return 1
        return 0

    def set_credential_status(self, room_number, from_status, to_status):
        n = 0
        for c in self.credentials():
            d = c["data"]
            if (str(d.get("room_number", "")) == str(room_number)
                    and d.get("status") == from_status):
                new = credential_record(d)
                new["status"] = to_status
                self.tables.update("credentials", c["id"], new)
                c["data"] = new
                n += 1
        return n

    def record_credential(self, room, username, created, expires):
        """Add a password to the history and point the room at it. The
        history keeps no password (the room row has the current one,
        scrambled): it is a record of who had WiFi when."""
        data = {
            "room_number": room["room_number"],
            "username": username,
            "password": "",
            "created_at": iso(created),
            "expires_at": iso(expires),
            "status": "active",
            "guest_name": room["guest_name"],
        }
        row = self.tables.add("credentials", data)
        if self._creds is not None:
            self._creds.insert(0, {"id": row.get("id"), "data": data})
        if self.has_room_column("credential_id"):
            room["credential_id"] = str(row.get("id") or "")
        return data

    def issue_rows(self):
        """issue_key -> its ONE row, open or resolved, read once per call.

        One row per issue, ever: an issue that comes back reopens its row.
        Two audits that overlap (the dashboard's sync and a Run audit) can
        both add the same new issue; the copies collapse here into the
        oldest, which stays open if any copy was, and the rest are deleted."""
        if self._issues is None:
            groups = {}
            for r in self.tables.rows("audit_issues"):
                d = issue_record(r["data"])
                groups.setdefault(d["issue_key"], []).append(
                    {"id": r["id"], "data": d})
            self._issues = {}
            for key, rows in groups.items():
                rows.sort(key=lambda x: (x["data"]["first_seen"],
                                         as_int(x["id"])))
                keep = rows[0]
                live = next((x for x in rows
                             if x["data"]["status"] == "open"), None)
                if len(rows) > 1:
                    if live is not None and live is not keep:
                        d = dict(live["data"])
                        d["first_seen"] = keep["data"]["first_seen"]
                        keep["data"] = d
                        self.tables.update("audit_issues", keep["id"], d)
                    for extra in rows[1:]:
                        self.tables.delete("audit_issues", extra["id"])
                self._issues[key] = keep
        return self._issues

    def resolve_issue(self, key, how):
        row = self.issue_rows().get(key)
        if row is not None and row["data"]["status"] == "open":
            d = dict(row["data"])
            d.update({"status": "resolved", "resolved_at": iso(now_utc()),
                      "resolution": how})
            self.tables.update("audit_issues", row["id"], d)
            row["data"] = d

    def welcome_link(self, room_number):
        return f"{PEG_HOST}/b/{self.business}/welcome/{room_number}"


def room_record(data):
    """Every rooms column, defaults filled in: a PATCH replaces data whole."""
    out = {}
    for k, default in ROOM_DEFAULTS.items():
        v = (data or {}).get(k)
        out[k] = default if v is None else v
    out["room_number"] = str(out["room_number"]).strip()
    out["validity_hours"] = as_int(out["validity_hours"])
    return out


def credential_record(data):
    keys = ("room_number", "username", "password", "created_at",
            "expires_at", "status", "guest_name")
    return {k: (data or {}).get(k) or "" for k in keys}


def login_name(room_number):
    """A router login for a room: "room" + the room's name, cut to what a
    hotspot user name can be. Ctx.free_login_name picks the one a guest
    gets, which differs when two rooms' names would make the same one."""
    return "room" + (slug(room_number).replace("-", "") or "x")[:28]


def login_comment(number, guest):
    """The comment on a login Hi-Fi makes: its mark, the room, the guest."""
    return f"{LOGIN_MARK}{number} {guest}"[:200]


def is_hifi_login(user):
    """Whether a router login is one Hi-Fi made (by its comment's mark)."""
    comment = str((user or {}).get("comment", ""))
    return comment.startswith(LOGIN_MARK) or comment.startswith(LEGACY_MARK)


def vacate(room):
    room.update({"guest_name": "", "status": "vacant", "wifi_username": "",
                 "wifi_password": "", "check_in_time": "",
                 "check_out_time": "", "validity_hours": 0,
                 "protection": "", "credential_id": ""})
    return room


def require_occupied(room, verb):
    if room["status"] == "vacant" or not room["guest_name"]:
        raise HiFiError(f"Room {room['room_number']} has no guest right "
                        f"now, so there is nothing to {verb}.")


def guard_of(ctx, room):
    """The protection a guest keeps across a new password, a move or an
    extension: the one saved on their room (from 1.0.2), else what their
    login on the router has (rooms checked in under 1.0.1)."""
    saved = slug(room.get("protection") or "")
    if saved == "unrestricted":
        return ""
    if saved:
        if saved in ctx.protections():
            return saved
        raise HiFiError(f"Room {room['room_number']}'s protection "
                        f"({saved}) is no longer a profile. Choose its "
                        f"protection again on the Rooms page first.")
    if not room["wifi_username"]:
        return ""
    return ctx.router.protection_of(room["wifi_username"])


def apply_guard(ctx, guard):
    """Make sure the router has a protection's blocks now. True only when
    every rule is in place, which is when Hi-Fi says a guest is
    protected."""
    if not guard:
        return True
    _, _, finished = ctx.router.sync_protection(
        guard, ctx.protections()[guard]["domains"], time.monotonic() + 3.0)
    return finished


def guard_words(guard, ready):
    if not guard:
        return ""
    if ready:
        return f" Protected: {guard}."
    return (f" {guard} is set for this room, but the router doesn't have "
            f"all its blocks yet, so the guest is not protected yet. Press "
            f"Push to Router on Kids & Controls.")


def keep_guard(ctx, room, guard):
    """Save a guest's protection on their room ("unrestricted" for none),
    where the table has the column."""
    room["protection"] = guard or "unrestricted"


def wifi_password(room):
    """The guest's password as typed: the room row keeps it scrambled."""
    return unscramble(room.get("wifi_password") or "")


# --------------------------------------------------------------------------
# The operations. Each takes the room's data as stored, does the router and
# credential work, and returns (new room data, a result for people and the
# model).
# --------------------------------------------------------------------------

def do_check_in(ctx, room, guest, hours, room_type, protection=""):
    guest = (guest or "").strip()
    number = room["room_number"]
    if not guest:
        raise HiFiError("Please enter the guest's name.")
    if room["status"] != "vacant" and room["guest_name"]:
        raise HiFiError(f"Room {number} already has a guest "
                        f"({room['guest_name']}). Check them out or move them "
                        f"first.")
    hours = as_int(hours, 0) or ctx.config["default_checkout_hours"]
    if hours < 1 or hours > MAX_HOURS:
        raise HiFiError(f"WiFi time must be between 1 and {MAX_HOURS} "
                        f"hours.")
    spec = ctx.room_type(room_type or room["room_type"])
    guard = ctx.protection_for(protection)    # refuses when unreadable
    ready = apply_guard(ctx, guard)

    profile = ctx.router.ensure_profile(spec, guard)
    username = ctx.free_login_name(number)
    password = generate_password(ctx.config)
    ctx.remove_login(username, number)        # a stale login from before
    ctx.router.create_user(username, password, profile, hours,
                           login_comment(number, guest))
    now = now_utc()
    expires = now + timedelta(hours=hours)
    room.update({"guest_name": guest, "status": "occupied",
                 "wifi_username": username,
                 "wifi_password": scramble(password),
                 "check_in_time": iso(now), "check_out_time": iso(expires),
                 "validity_hours": hours, "room_type": spec["name"]})
    keep_guard(ctx, room, guard)
    try:
        ctx.retire_credential(room)
        ctx.record_credential(room, username, now, expires)
    except Exception:
        ctx.router.remove_user(username)      # no login without a record
        raise
    return room, {
        "success": True,
        "room": number,
        "guest": guest,
        "username": username,
        "password": password,
        "room_type": spec["name"],
        "bandwidth": speed_text(spec),
        "device_limit": spec["devices"],
        "protection": guard or "unrestricted",
        "protected": bool(guard) and ready,
        "expires_at": iso(expires),
        "welcome_card": ctx.welcome_link(number),
        "message": (f"WiFi is ready for {guest} in room {number}. "
                    f"Username {username}, password {password}, for "
                    f"{hours} hours." + guard_words(guard, ready)),
    }


def do_check_out(ctx, room):
    """Free the room. With auto-revoke on (the default) the login goes and
    devices drop now; with it off the login lives out its expiry, a grace
    period for a guest still in the lobby."""
    number, guest = room["room_number"], room["guest_name"]
    username = room["wifi_username"] or login_name(number)
    removed = 0
    if ctx.config["auto_revoke"]:
        removed = ctx.remove_login(username, number)
        ctx.retire_credential(room)
    ends = room["check_out_time"]
    vacate(room)
    if not guest:
        msg = f"Room {number} was already vacant."
        if removed:
            msg += " Old WiFi left on the room was turned off."
    elif ctx.config["auto_revoke"]:
        msg = f"{guest} has checked out of room {number}. Their WiFi is off."
    else:
        until = parse_time(ends)
        when = until.strftime("%b %d %H:%M UTC") if until else "its expiry"
        msg = (f"{guest} checked out of room {number}. Their WiFi keeps "
               f"working until {when}.")
    return room, {"success": True, "room": number, "message": msg}


def do_rotate(ctx, room):
    require_occupied(room, "give a new password to")
    number = room["room_number"]
    now = now_utc()
    expires = parse_time(room["check_out_time"]) or (
        now + timedelta(hours=max(1, room["validity_hours"])))
    spec = ctx.room_type(room["room_type"])
    guard = guard_of(ctx, room)               # kept even if WiFi was off
    ready = apply_guard(ctx, guard)
    profile = ctx.router.ensure_profile(spec, guard)
    username = room["wifi_username"] or ctx.free_login_name(number)
    password = generate_password(ctx.config)
    ctx.remove_login(username, number)
    ctx.router.create_user(username, password, profile,
                           hours_left(expires, now),
                           login_comment(number, room["guest_name"]))
    ctx.retire_credential(room)
    room["wifi_username"], room["wifi_password"] = username, \
        scramble(password)
    keep_guard(ctx, room, guard)
    ctx.record_credential(room, username, now, expires)
    return room, {
        "success": True, "room": number, "username": username,
        "password": password, "expires_at": iso(expires),
        "protection": guard or "unrestricted",
        "protected": bool(guard) and ready,
        "welcome_card": ctx.welcome_link(number),
        "message": (f"Room {number} has a new WiFi password: {password}. "
                    f"The guest's devices need to sign in again."
                    + guard_words(guard, ready)),
    }


def do_revoke_wifi(ctx, room):
    """Turn a guest's WiFi off now, without checking them out: the login
    leaves the router (dropping their devices) and the credential is
    revoked. Their protection stays on the room, so a new password later
    brings it back."""
    require_occupied(room, "turn off")
    number, guest = room["room_number"], room["guest_name"]
    if room["wifi_username"] and not room.get("protection"):
        # A 1.0.1 room: read its protection while the login still says it.
        keep_guard(ctx, room, ctx.router.protection_of(room["wifi_username"]))
    removed = ctx.remove_login(room["wifi_username"] or login_name(number),
                               number)
    ctx.retire_credential(room)
    room["wifi_username"], room["wifi_password"] = "", ""
    return room, {
        "success": True, "room": number, "removed_logins": removed,
        "message": (f"WiFi is off for {guest} in room {number}. They are "
                    f"still checked in. Use New Password to turn it back "
                    f"on."),
    }


def do_protect(ctx, room, wanted):
    """Change a guest's protection without changing their password: their
    router profile switches, and their devices reconnect under it."""
    number = room["room_number"]
    if room["status"] == "vacant" or not room["guest_name"]:
        raise HiFiError(f"Room {number} has no guest right now.")
    key = slug(wanted) if wanted else "unrestricted"
    guard = ctx.protection_for(key) if key != "unrestricted" else ""
    if not room["wifi_username"]:
        # WiFi is off: remember the choice; New Password applies it.
        keep_guard(ctx, room, guard)
        return room, {
            "success": True, "room": number,
            "protection": guard or "unrestricted", "protected": False,
            "message": (f"Room {number} will have "
                        f"{guard or 'no protection'} when its WiFi is "
                        f"turned back on with New Password."),
        }
    ready = apply_guard(ctx, guard)
    spec = ctx.room_type(room["room_type"])
    profile = ctx.router.ensure_profile(spec, guard)
    if not ctx.router.set_user_profile(room["wifi_username"], profile):
        raise HiFiError(f"Room {number}'s WiFi was not found on the router. "
                        f"Give a new password to set it up again.")
    keep_guard(ctx, room, guard)
    if not guard:
        message = (f"Room {number} now has no protection. Their devices "
                   f"reconnect by themselves; the password is the same.")
    elif ready:
        message = (f"Room {number} is now protected: {guard}. Their devices "
                   f"reconnect by themselves; the password is the same.")
    else:
        message = (f"Room {number} is set to {guard}, but the router "
                   f"doesn't have all its blocks yet, so the guest is not "
                   f"protected yet. Press Push to Router on Kids & "
                   f"Controls.")
    return room, {
        "success": True, "room": number,
        "protection": guard or "unrestricted",
        "protected": bool(guard) and ready, "message": message,
    }


def do_push_protection(ctx, budget_s=None):
    """Every protection profile's firewall rules, brought in line with its
    blocked sites. With *budget_s*, stops when that time is spent and says
    so ("press again"), so a pre-save stays inside its deadline; running it
    again carries on where it stopped. Returns a sentence."""
    profiles = ctx.protections()
    if not profiles:
        raise HiFiError("There are no protection profiles yet. Set them up "
                        "on the Kids & Controls page.")
    deadline = time.monotonic() + budget_s if budget_s else None
    added = removed = 0
    finished = True
    for key, p in profiles.items():
        if finished:
            a, r, finished = ctx.router.sync_protection(key, p["domains"],
                                                        deadline)
            added += a
            removed += r
    note = "" if finished else " Some changes are still to send: press " \
                               "Push to Router again."
    return (f"Router updated: {len(profiles)} protection profile(s), "
            f"{added} rule(s) added, {removed} removed.{note}")


def setup_protection(ctx, budget_s=None, only=None):
    """The protection table and its three starter profiles (only those not
    there yet), then their rules on the router. With *only* (profile names),
    just those starters, plus Unrestricted, which every hotel has: it is
    "no protection", the default."""
    try:
        ctx.tables.uuid("protection")
    except HiFiError:
        made = ctx.tables._req("POST", "/", PROTECTION_TABLE)
        ctx.tables.uuids[TABLES["protection"]] = made["uuid"]
        ctx.tables._save_cache()
    have = ctx.protections()
    fresh = [dict(p, created_at=iso(now_utc())) for p in STARTER_PROTECTION
             if p["profile_name"] not in have
             and (only is None or p["profile_name"] in only
                  or p["profile_name"] == "unrestricted")]
    ctx.tables.add_many("protection", fresh)
    ctx._protections = None
    return (f"Added {len(fresh)} starter profile(s). "
            + do_push_protection(ctx, budget_s))


def update_protection(ctx, name, domains, description, make_default):
    """Change or create a protection profile, then its router rules."""
    key = slug(name)
    if not key:
        raise HiFiError("Please give the profile a name.")
    profiles = ctx.protections()
    old = profiles.get(key)
    data = {
        "profile_name": key,
        "description": (description if description is not None
                        else (old or {}).get("description", "")) or "",
        "blocked_domains": ",".join(
            domain_list(domains) if domains is not None
            else (old or {}).get("domains", [])),
        "is_default": bool(make_default) if make_default is not None
        else bool((old or {}).get("is_default")),
        "created_at": (old or {}).get("created_at") or iso(now_utc()),
    }
    if data["is_default"]:      # one default: the others give it up
        for k, p in profiles.items():
            if k != key and p["is_default"]:
                ctx.tables.update("protection", p["id"], {
                    "profile_name": k, "description": p["description"],
                    "blocked_domains": ",".join(p["domains"]),
                    "is_default": False, "created_at": p["created_at"]})
    if old:
        ctx.tables.update("protection", old["id"], data)
    else:
        ctx.tables.add("protection", data)
    ctx._protections = None
    a, r, _ = ctx.router.sync_protection(key, domain_list(
        data["blocked_domains"]))
    verb = "Updated" if old else "Created"
    return (f"{verb} {key}: {len(domain_list(data['blocked_domains']))} "
            f"site(s) blocked. Router: {a} rule(s) added, {r} removed.")


def do_extend(ctx, room, extra_hours):
    require_occupied(room, "add time to")
    number = room["room_number"]
    extra = as_int(extra_hours, 0) or 24
    if extra < 1 or extra > MAX_HOURS:
        raise HiFiError(f"Extra time must be between 1 and {MAX_HOURS} "
                        f"hours.")
    now = now_utc()
    old_end = parse_time(room["check_out_time"]) or now
    new_end = max(old_end, now) + timedelta(hours=extra)
    check_in = parse_time(room["check_in_time"]) or now
    total = hours_left(new_end, check_in)
    if not room["wifi_username"]:
        # WiFi was revoked on purpose: move the checkout, leave it off.
        room.update({"check_out_time": iso(new_end), "validity_hours": total,
                     "status": "occupied"})
        return room, {
            "success": True, "room": number,
            "check_out_time": iso(new_end),
            "message": (f"Added {extra} hours to room {number}. Its WiFi "
                        f"is still off; use New Password to turn it on."),
        }
    username = room["wifi_username"]

    if not ctx.router.set_uptime(username, total):
        # The login was revoked as expired: put it back with the same
        # password and the same protection, so the guest's card still works.
        guard = guard_of(ctx, room)
        apply_guard(ctx, guard)
        profile = ctx.router.ensure_profile(
            ctx.room_type(room["room_type"]), guard)
        password = wifi_password(room) or generate_password(ctx.config)
        room["wifi_password"] = scramble(password)
        keep_guard(ctx, room, guard)
        ctx.router.create_user(username, password, profile,
                               hours_left(new_end, now),
                               login_comment(number, room["guest_name"]))

    if room.get("credential_id"):
        try:
            row = ctx.tables.get_row("credentials", room["credential_id"])
            d = credential_record(row.get("data") or {})
            d["expires_at"], d["status"] = iso(new_end), "active"
            ctx.tables.update("credentials", room["credential_id"], d)
        except TablesError as e:
            if e.status != 404:
                raise
            ctx.record_credential(room, username, now, new_end)
    else:
        updated = False
        for c in ctx.credentials():         # a room checked in under 1.0.1
            d = c["data"]
            if (str(d.get("room_number", "")) == number
                    and d.get("status") in ("active", "expired")
                    and d.get("username") == username):
                new = credential_record(d)
                new["expires_at"], new["status"] = iso(new_end), "active"
                ctx.tables.update("credentials", c["id"], new)
                c["data"] = new
                updated = True
                break
        if not updated:
            ctx.record_credential(room, username, now, new_end)
    room.update({"check_out_time": iso(new_end), "validity_hours": total,
                 "status": "occupied"})
    return room, {
        "success": True, "room": number, "check_out_time": iso(new_end),
        "message": (f"Added {extra} hours to room {number}. WiFi now works "
                    f"until {new_end.strftime('%b %d %H:%M')} UTC."),
    }


def do_transfer(ctx, room, target_number):
    require_occupied(room, "move")
    number = room["room_number"]
    target_number = str(target_number or "").strip()
    if not target_number or target_number == number:
        raise HiFiError("Please choose a different room to move the guest "
                        "to.")
    target_row = ctx.room_row(target_number)
    target = room_record(target_row["data"])
    if target["status"] != "vacant" or target["guest_name"]:
        raise HiFiError(f"Room {target_number} already has a guest: "
                        f"{target['guest_name'] or 'another guest'}.")

    now = now_utc()
    expires = parse_time(room["check_out_time"]) or (
        now + timedelta(hours=ctx.config["default_checkout_hours"]))
    password = wifi_password(room) or generate_password(ctx.config)
    guard = guard_of(ctx, room)
    ready = apply_guard(ctx, guard)
    profile = ctx.router.ensure_profile(ctx.room_type(target["room_type"]),
                                        guard)
    new_user = ctx.free_login_name(target_number)
    if new_user == room["wifi_username"]:     # the old room's own login
        new_user = f"{new_user[:24]}-" + hashlib.sha256(
            target_number.encode()).hexdigest()[:6]
    ctx.remove_login(new_user, target_number)
    ctx.router.create_user(new_user, password, profile,
                           hours_left(expires, now),
                           login_comment(target_number, room["guest_name"]))
    ctx.remove_login(room["wifi_username"] or login_name(number), number)

    target.update({"guest_name": room["guest_name"], "status": "occupied",
                   "wifi_username": new_user,
                   "wifi_password": scramble(password),
                   "check_in_time": room["check_in_time"] or iso(now),
                   "check_out_time": iso(expires),
                   "validity_hours": room["validity_hours"]})
    keep_guard(ctx, target, guard)
    ctx.retire_credential(room)
    ctx.record_credential(target, new_user, now, expires)
    ctx.save_room(target_row, target)
    guest = room["guest_name"]
    vacate(room)
    return room, {
        "success": True, "from_room": number, "to_room": target_number,
        "username": new_user, "password": password,
        "protection": guard or "unrestricted",
        "protected": bool(guard) and ready,
        "welcome_card": ctx.welcome_link(target_number),
        "message": (f"{guest} moved from room {number} to {target_number}. "
                    f"Same password, new username {new_user}."
                    + guard_words(guard, ready)),
    }


def do_remove_room(ctx, room):
    """Take a vacant room out of Hi-Fi: its leftover login goes from the
    router. The page deletes the row after this succeeds."""
    number = room["room_number"]
    if room["guest_name"] or room["status"] != "vacant":
        raise HiFiError(f"Room {number} has a guest. Check them out or move "
                        f"them before removing the room.")
    removed = ctx.remove_login(login_name(number), number)
    room["status"] = "removed"
    return room, {"success": True, "room": number, "removed_logins": removed,
                  "message": f"Room {number} is removed from Hi-Fi."}


def room_status(ctx, room):
    number = room["room_number"]
    username = room["wifi_username"] or login_name(number)
    sessions = ctx.router.active_for(username)
    on_router = bool(ctx.router.find_users(username))
    now = now_utc()
    end = parse_time(room["check_out_time"])
    spec = ctx.type_or_none(room["room_type"])
    return {
        "success": True,
        "room": number,
        "floor": room["floor"],
        "room_type": room["room_type"],
        "bandwidth": speed_text(spec) if spec else "",
        "device_limit": spec["devices"] if spec else None,
        "guest": room["guest_name"],
        "status": room["status"],
        "wifi_on": bool(room["wifi_username"]),
        "username": room["wifi_username"],
        "password": wifi_password(room),
        "protection": room.get("protection") or "",
        "check_in_time": room["check_in_time"],
        "check_out_time": room["check_out_time"],
        "overdue": bool(room["guest_name"] and end and end < now),
        "login_on_router": on_router,
        "is_connected": len(sessions) > 0,
        "devices": [{
            "ip_address": s.get("address", ""),
            "mac_address": s.get("mac-address", ""),
            "uptime": s.get("uptime", ""),
            "bytes_in": as_int(s.get("bytes-in")),
            "bytes_out": as_int(s.get("bytes-out")),
        } for s in sessions],
        "welcome_card": ctx.welcome_link(number) if room["guest_name"] else "",
    }


# --------------------------------------------------------------------------
# Router sync and the audit
# --------------------------------------------------------------------------

def latest_credentials(creds):
    """username -> its newest active-or-expired credential."""
    out = {}
    for c in creds:
        d = c["data"]
        if d.get("status") not in ("active", "expired"):
            continue
        u = d.get("username", "")
        if u not in out or d.get("created_at", "") > out[u].get(
                "created_at", ""):
            out[u] = d
    return out


def audit_flags(rooms, creds, users, sessions, now, types, auto_revoke):
    """The eight checks. Each flag names its room or login and says what is
    wrong in a sentence a front desk can act on. *types* is the hotel's
    room types, for device caps; *auto_revoke* says whether a vacant room
    with a live login is a leak or a grace period."""
    flags = []

    def flag(kind, severity, room, user, detail):
        flags.append({"type": kind, "severity": severity, "room": room,
                      "user": user, "detail": detail})

    user_names = {u.get("name", "") for u in users}
    per_user = {}
    for s in sessions:
        per_user[s.get("user", "")] = per_user.get(s.get("user", ""), 0) + 1
    latest = latest_credentials(creds)
    room_by_user = {}
    room_data = [room_record(r["data"]) for r in rooms]
    for d in room_data:
        room_by_user[d["wifi_username"] or login_name(d["room_number"])] = d
    # Logins a guest has now. A vacant room whose plain login name is one of
    # these is not leaking: another room's guest has that name.
    in_use = {d["wifi_username"] for d in room_data
              if d["wifi_username"] and d["guest_name"]
              and d["status"] != "vacant"}

    # 1. expired credential, login still on the router
    for name in sorted(user_names):
        cred = latest.get(name)
        end = parse_time(cred.get("expires_at")) if cred else None
        if end and end < now:
            online = per_user.get(name, 0)
            extra = f", with {online} device(s) online" if online else ""
            flag("expired_active", "critical", cred.get("room_number", ""),
                 name, f"This WiFi password ran out on "
                       f"{end.strftime('%b %d %H:%M')} UTC but still "
                       f"works{extra}.")

    # 2. session for a login the router doesn't list
    for name in sorted(per_user):
        if name and name not in user_names:
            flag("unknown_session", "critical", "", name,
                 f"{per_user[name]} device(s) online with a name Hi-Fi did "
                 f"not create.")

    # 3. vacant room still holding WiFi
    vacant_flagged = set()
    for d in room_data:
        if d["status"] != "vacant":
            continue
        name = login_name(d["room_number"])
        cred = next((c["data"] for c in creds
                     if c["data"].get("status") == "active"
                     and str(c["data"].get("room_number", ""))
                     == d["room_number"]), None)
        if cred or (name in user_names and name not in in_use):
            vacant_flagged.add(name)
            if not auto_revoke and cred:
                flag("vacant_with_credentials", "info", d["room_number"],
                     name, "Checked out; WiFi runs out its grace period "
                           "because checkout leaves WiFi on.")
            else:
                where = "a WiFi password" if cred else "WiFi turned on"
                flag("vacant_with_credentials", "warning", d["room_number"],
                     name, f"Room is vacant but still has {where}.")

    # 4. Hi-Fi login on the router with no credential behind it
    for u in users:
        name = u.get("name", "")
        if is_hifi_login(u) and name not in latest \
                and name not in in_use and name not in vacant_flagged:
            flag("orphan_router_user", "warning",
                 room_by_user.get(name, {}).get("room_number", ""), name,
                 "WiFi on the router that Hi-Fi has no record of.")

    # 5. more devices than the room type allows
    for name, count in per_user.items():
        d = room_by_user.get(name)
        spec = types.get(d["room_type"].lower()) if d else None
        if spec and count > spec["devices"]:
            flag("device_limit_exceeded", "warning", d["room_number"], name,
                 f"{count} devices online; a {spec['name']} room allows "
                 f"{spec['devices']}.")

    # 6. guest past their checkout time
    for d in room_data:
        end = parse_time(d["check_out_time"])
        if d["guest_name"] and d["status"] != "vacant" and end and end < now:
            hours = int((now - end).total_seconds() // 3600)
            flag("overdue_checkout", "warning", d["room_number"],
                 d["wifi_username"], f"{d['guest_name']} is {hours}h past "
                                     f"checkout.")

    # 7. long-lived credentials
    for c in creds:
        d = c["data"]
        made = parse_time(d.get("created_at"))
        if d.get("status") == "active" and made and (
                now - made).days >= STALE_DAYS:
            flag("stale_credential", "info", d.get("room_number", ""),
                 d.get("username", ""), f"Password unchanged for "
                                        f"{(now - made).days} days.")

    # 8. disabled logins left behind
    for u in users:
        if str(u.get("disabled", "")).lower() == "true":
            flag("disabled_user", "info",
                 room_by_user.get(u.get("name", ""), {}).get(
                     "room_number", ""),
                 u.get("name", ""), "This password is switched off but "
                                    "still saved on the router. Nobody can "
                                    "use it; removing it tidies up.")

    order = {"critical": 0, "warning": 1, "info": 2}
    flags.sort(key=lambda f: (order[f["severity"]], f["room"]))
    return flags


# --------------------------------------------------------------------------
# Router Setup: a fresh router made into a guest hotspot, one step at a time
# --------------------------------------------------------------------------

#: What Router Setup builds. Fixed, so the page can show it before each step
#: and the steps can recognise their own work when run again.
GUEST = {
    "network": "10.5.50.0/24",
    "gateway": "10.5.50.1",
    "address": "10.5.50.1/24",
    "pool": "hifi-pool",
    "range": "10.5.50.2-10.5.50.254",
    "dhcp": "hifi-dhcp",
    "dns_servers": "1.1.1.1,8.8.8.8",
    "nat_comment": "Hi-Fi guest internet",
    "profile": "hifi_profile",
    "dns_name": "wifi.hotel.local",
    "server": "hifi",
    "garden_host": "*.workpeg.com",
    "garden_comment": "Hi-Fi: allow Workpeg before login",
}

SETUP_STEPS = ("connect", "ports", "address", "pool", "dhcp", "dhcp_network",
               "dns", "nat", "profile", "server", "walled_garden", "verify")


def ensure(router, path, match, body):
    """Make one router entry unless it is already there: a look-up, then
    one write only when it is missing, so pressing Continue twice (or
    resuming after a half-finished visit) never doubles anything. Returns
    the entry that was found, or None when it was made."""
    # %20 for a space, never "+": RouterOS reads "+" as itself, so a
    # comment with spaces ("Hi-Fi guest internet") was never found and the
    # rule was added again on every run.
    found = router.request(
        "GET", f"{path}?{urlencode(match, quote_via=quote)}") or []
    if found:
        return found[0]
    router.request("PUT", path, body)
    return None


def setup_step(ctx, step, interface=""):
    """One Router Setup step. Each makes at most one change on the router.
    Returns (message, data): a sentence for the person, and anything the
    page needs next (the ports list, the router's name)."""
    r = ctx.router
    g = GUEST
    if step == "connect":
        health = r.health()
        name = health["identity"] or "the router"
        return (f"Connected to {name}: {health['board'] or 'MikroTik'}, "
                f"RouterOS {health['version'] or 'unknown version'}.", health)

    if step == "ports":
        # Read only: the ports, which already carry a hotspot, and which
        # brings the internet in (a DHCP client), so the page can steer the
        # person away from the uplink.
        ports = r.request("GET", "/interface") or []
        servers = r.request("GET", "/ip/hotspot") or []
        uplinks = {c.get("interface") for c in
                   r.request("GET", "/ip/dhcp-client") or []}
        dhcp = {d.get("interface"): d.get("name", "") for d in
                r.request("GET", "/ip/dhcp-server") or []
                if d.get("name") != g["dhcp"]}
        on = {s.get("interface"): s.get("name", "") for s in servers}
        items = [{
            "name": i.get("name", ""), "type": i.get("type", ""),
            "running": str(i.get("running", "")) == "true",
            "uplink": i.get("name") in uplinks,
            "hotspot": on.get(i.get("name"), ""),
            # another DHCP server already on it: Hi-Fi's could not start
            "dhcp": dhcp.get(i.get("name"), ""),
        } for i in ports if i.get("type") not in ("loopback",)]
        hotspots = [{"name": s.get("name", ""),
                     "interface": s.get("interface", ""),
                     "disabled": str(s.get("disabled", "")) == "true"}
                    for s in servers]
        return (f"Found {len(items)} port(s) and {len(hotspots)} hotspot(s).",
                {"ports": items, "hotspots": hotspots})

    needs_port = ("address", "dhcp", "server")
    if step in needs_port and not interface:
        raise HiFiError("Please choose the port for guest WiFi first.")

    if step == "address":
        had = ensure(r, "/ip/address", {"address": g["address"]}, {
            "address": g["address"], "interface": interface,
            "comment": "Hi-Fi guest WiFi"})
        if had and had.get("interface") != interface:
            raise HiFiError(f"{g['gateway']} is already used on "
                            f"{had.get('interface')}. Choose that port, or "
                            f"remove the address on the router first.")
        return (f"{interface} now has the address {g['gateway']}.", {})
    if step == "pool":
        ensure(r, "/ip/pool", {"name": g["pool"]},
               {"name": g["pool"], "ranges": g["range"]})
        return (f"Guest addresses {g['range']} are set aside.", {})
    if step == "dhcp":
        other = next((d for d in r.request(
            "GET", f"/ip/dhcp-server?interface={interface}") or []
            if d.get("name") != g["dhcp"]), None)
        if other:
            raise HiFiError(f"{interface} already hands out addresses with "
                            f"another DHCP server ({other.get('name')}). "
                            f"Remove it on the router, then press Continue "
                            f"again.")
        ensure(r, "/ip/dhcp-server", {"name": g["dhcp"]}, {
            "name": g["dhcp"], "interface": interface,
            "address-pool": g["pool"], "lease-time": "1h",
            "disabled": "false"})
        return (f"Devices on {interface} now get an address by themselves.",
                {})
    if step == "dhcp_network":
        ensure(r, "/ip/dhcp-server/network", {"address": g["network"]}, {
            "address": g["network"], "gateway": g["gateway"],
            "dns-server": g["gateway"]})
        return ("Guests are told the way out to the internet.", {})
    if step == "dns":
        # A setting, not an entry: one write, the same every time.
        r.request("POST", "/ip/dns/set", {
            "servers": g["dns_servers"], "allow-remote-requests": "true"})
        return ("The router looks up website names for guests.", {})
    if step == "nat":
        ensure(r, "/ip/firewall/nat", {"comment": g["nat_comment"]}, {
            "chain": "srcnat", "action": "masquerade",
            "src-address": g["network"], "comment": g["nat_comment"]})
        return ("Guests share the hotel's internet connection.", {})
    if step == "profile":
        methods = "cookie,http-chap" + (",http-pap" if TEST_ENV else "")
        ensure(r, "/ip/hotspot/profile", {"name": g["profile"]}, {
            "name": g["profile"], "dns-name": g["dns_name"],
            "hotspot-address": g["gateway"], "login-by": methods})
        return (f"The login page will be at {g['dns_name']}.", {})
    if step == "server":
        other = next((h for h in r.request(
            "GET", f"/ip/hotspot?interface={interface}") or []
            if h.get("name") != g["server"]), None)
        if other:
            raise HiFiError(f"{interface} already has guest WiFi "
                            f"({other.get('name')}). Remove it on the "
                            f"router, then press Continue again.")
        # address-pool "none": guests get a 10.5.50.x address from the DHCP
        # step. With a pool, the hotspot also catches every device on the
        # port that has some OTHER address (a staff PC, a management
        # laptop), answers for that address itself and blocks it until it
        # logs in, which cut a lab's laptop off from its own test VM.
        ensure(r, "/ip/hotspot", {"name": g["server"]}, {
            "name": g["server"], "interface": interface,
            "address-pool": "none", "profile": g["profile"],
            "disabled": "false"})
        return (f"Guest WiFi is on, on {interface}.", {})
    if step == "walled_garden":
        ensure(r, "/ip/hotspot/walled-garden",
               {"comment": g["garden_comment"]}, {
                   "dst-host": g["garden_host"], "server": g["server"],
                   "action": "allow", "comment": g["garden_comment"]})
        return ("Guests can open Workpeg pages before they log in.", {})
    if step == "verify":
        found = r.request("GET", f"/ip/hotspot?name={g['server']}") or []
        if not found:
            raise HiFiError("Guest WiFi was not found on the router. Please "
                            "go back to \"Turn on guest WiFi\" and try again.")
        s = found[0]
        if str(s.get("disabled", "")) == "true":
            raise HiFiError("Guest WiFi is set up but switched off. Turn it "
                            "on from the Dashboard, or check the router.")
        if str(s.get("invalid", "")) == "true":
            raise HiFiError(f"The router says guest WiFi on "
                            f"{s.get('interface')} isn't working. Check that "
                            f"the port exists and isn't used by another "
                            f"hotspot.")
        return (f"Your router is ready: guest WiFi is running on "
                f"{s.get('interface')}.", {"server": g["server"]})
    raise HiFiError("Hi-Fi didn't understand that request. Please reload "
                    "the page and try again.")


def hotspot_servers(router):
    """The hotspot servers Hi-Fi runs guests on: the configured one, or
    every one for "all"."""
    return [s for s in router.request("GET", "/ip/hotspot") or []
            if router.server == "all" or s.get("name") == router.server]


def hotspot_power_state(ctx):
    """"on", "off", or "none" when the router has no guest WiFi to switch.
    Uses the hotspot list the regular check already read, when it has one.
    Never fails the check it rides on."""
    servers = getattr(ctx, "hotspots", None)
    if servers is not None:
        mine = [s for s in servers if ctx.router.server == "all"
                or s.get("name") == ctx.router.server]
        if not mine:
            return "none"
        return ("on" if any(str(s.get("disabled", "")) != "true"
                            for s in mine) else "off")
    try:
        return "on" if do_hotspot_power(ctx)["enabled"] else "off"
    except HiFiError:
        return "none"


def do_hotspot_power(ctx, want=None):
    """Guest WiFi on or off, for every guest. *want* True turns it on,
    False pauses it, None only reads it. One look-up, then one change per
    server whose state differs (a hotel has one). Returns
    {"enabled", "servers", "message"}."""
    servers = hotspot_servers(ctx.router)
    if not servers:
        raise HiFiError("This router has no guest WiFi yet. Run Router "
                        "Setup in Settings first.")
    if want is not None:
        for s in servers:
            if (str(s.get("disabled", "")) == "true") == want:
                ctx.router.request("PATCH", f"/ip/hotspot/{s['.id']}",
                                   {"disabled": "false" if want else "true"})
                s["disabled"] = "false" if want else "true"
    enabled = any(str(s.get("disabled", "")) != "true" for s in servers)
    names = ", ".join(s.get("name", "") for s in servers)
    return {"enabled": enabled, "servers": names,
            "message": ("Guest WiFi is on." if enabled else
                        "Guest WiFi is paused. Guests can't connect until "
                        "it is turned back on.")}


# The router user Hi-Fi makes for itself when it is handed an admin login:
# it can read and change the router's configuration over the API (guest
# logins, profiles, the hotspot, firewall rules), and nothing else: no
# managing users or groups ("policy"), no reading secrets ("sensitive"), no
# reboot, files, terminals or Winbox. The admin password is used once, to
# make this user, and never saved.
LIMITED_USER = "hifi"
LIMITED_GROUP = "hifi"
LIMITED_POLICIES = ("read,write,api,rest-api", "read,write,api,web")
ADMIN_POLICIES = {"policy", "password", "sensitive", "reboot", "ftp", "ssh",
                  "telnet", "winbox", "local", "sniff", "romon"}


def login_policies(router, user):
    """The policies the router grants this user's group, and the group."""
    me = router.request("GET", f"/user?name={quote(user)}") or []
    group = str(me[0].get("group", "")) if me else ""
    if not group:
        return group, set()
    rows = router.request("GET", f"/user/group?name={quote(group)}") or []
    policy = str(rows[0].get("policy", "")) if rows else ""
    return group, {p for p in policy.split(",") if p and p[0] != "!"}


def make_limited_user(router):
    """Create (or reset) Hi-Fi's own router user in a group without admin
    rights, with a new random password. Returns (user, password)."""
    password = "".join(secrets.choice(CHARSETS["alnum"]) for _ in range(24))
    groups = router.request(
        "GET", f"/user/group?name={LIMITED_GROUP}") or []
    made = False
    for policy in LIMITED_POLICIES:     # "rest-api" is RouterOS 7.x's name
        try:
            if groups:
                router.request("PATCH", f"/user/group/{groups[0]['.id']}",
                               {"policy": policy})
            else:
                router.request("PUT", "/user/group", {
                    "name": LIMITED_GROUP, "policy": policy,
                    "comment": "Hi-Fi guest WiFi: no admin rights"})
            made = True
            break
        except HiFiError:
            continue
    if not made:
        raise HiFiError("The router didn't let Hi-Fi make a user without "
                        "admin rights. Please ask whoever looks after your "
                        "router to make one with the read, write and api "
                        "policies, then enter that user here.")
    users = router.request("GET", f"/user?name={LIMITED_USER}") or []
    body = {"group": LIMITED_GROUP, "password": password}
    if users:
        router.request("PATCH", f"/user/{users[0]['.id']}",
                       dict(body, disabled="false"))
    else:
        router.request("PUT", "/user", dict(
            body, name=LIMITED_USER,
            comment="Hi-Fi guest WiFi. Made by Hi-Fi; no admin rights."))
    return LIMITED_USER, password


def do_set_login(ctx, status, password):
    """Settings' or Setup's "Test connection" with a password typed in: the
    only way a router password reaches Hi-Fi. It never touches a table in
    words: the page sends it in this command, and what is saved is sealed.

    1. Read the certificate the router shows and pin it.
    2. Sign in with what was typed. If that user can manage users or read
       secrets (an admin), make Hi-Fi's own limited user and switch to it;
       the admin password is dropped here.
    3. Seal the login with the pin into the config row, then test."""
    ctx.require_setup_role()
    row = ctx.config_row()
    if row is None:
        raise HiFiError(SETUP_REQUIRED)
    raw = row["data"]
    host = router_host(raw.get("router_host"))
    port = as_int(raw.get("router_port"), 0) or DEFAULTS["router_port"]
    user = str(raw.get("router_username") or "").strip()
    if not host or not user:
        raise HiFiError("Please enter the router's address and username.")
    if not password:
        raise HiFiError("Please enter the router's password.")
    pin = cert_sha256(host, port)
    login = {"h": host, "o": port, "u": user, "p": password, "fp": pin}
    config = hotel_config(raw, login)
    router = Router(config)
    group, granted = login_policies(router, user)
    note = ""
    if group == "full" or granted & ADMIN_POLICIES:
        new_user, new_password = make_limited_user(router)
        login.update({"u": new_user, "p": new_password})
        config = hotel_config(dict(raw, router_username=new_user), login)
        Router(config).request("GET", "/system/identity")   # it works
        note = (f" Hi-Fi made its own router user, \"{new_user}\", without "
                f"admin rights, and signs in as that. Your admin password "
                f"was not saved.")
    ctx.save_login(config, must=True)
    ctx._config = config
    ctx._router = Router(config)
    status = do_test(ctx, status)
    if status.get("reachable"):
        status["last_result"] = (f"{status.get('last_result', '')}{note} "
                                 f"Certificate {pin_text(pin)} saved.")
    return status


def do_test(ctx, status):
    """Onboarding's "Test connection": the router's health and nothing
    else, so it works before there is a single room."""
    now = now_utc()
    status = dict(status or {})
    status.update({"kind": "router", "pending_action": "",
                   "checked_at": iso(now)})
    try:
        health = ctx.router.health()
        users = ctx.router.users()
    except HiFiError as e:
        status.update({"reachable": False, "last_error": str(e),
                       "last_result": ""})
        return status
    name = health["identity"] or "the router"
    note = login_mode(ctx)
    status.update(health)
    status.update({"reachable": True, "last_error": "",
                   "router_users": len(users),
                   "last_result": f"Connected to {name} at "
                                  f"{ctx.router.address}.{note}"})
    return status


def login_mode(ctx):
    """Apply TEST_ENV to the router. Never fails the call it rides on: a
    router that refuses the change still works for everything else."""
    try:
        changed = ctx.router.apply_login_mode(TEST_ENV)
    except HiFiError as e:
        print(f"hi-fi: hotspot login methods not set: {e}", file=sys.stderr)
        return ""
    if not changed:
        return ""
    mode = ("plain-password logins allowed (TEST_ENV)" if TEST_ENV
            else "plain-password logins turned off")
    return f" Hotspot {', '.join(changed)}: {mode}."


def do_sync(ctx, status, snapshots=False, housekeeping=False):
    """Read the router and the tables, and work out device counts and the
    audit. Never raises for an unreachable router or unfinished setup: the
    status row says so instead, which is what the health indicator shows.

    Without *housekeeping* (the page's buttons and polls) this WRITES NO
    TABLE ROWS: its cost is fixed, one listing, four reads in parallel and a
    handful of router calls (~1.5 s), however many guests or issues there
    are. The page does the bookkeeping that follows from the result itself:
    the Audit page records the issue history, the dashboard writes the usage
    snapshot, and expiry and overdue are read off the clock where shown.

    With *housekeeping* (Workpeg AI's tools, which have no page behind them)
    it also does that bookkeeping here: expired credentials, overdue rooms,
    the issue history and, with *snapshots*, a usage snapshot."""
    now = now_utc()
    status = dict(status or {})
    status.update({"kind": "router", "pending_action": "",
                   "checked_at": iso(now)})
    try:
        # The router's login is in the config row, so that comes first;
        # then the other tables and every router read go out together, and
        # the check takes as long as the slower of the two, not both.
        # (Login methods are not re-checked here every minute: Test
        # Connection and the Security Check do that.)
        from concurrent.futures import ThreadPoolExecutor
        ctx.prefetch(["config"])
        router = ctx.router
        with ThreadPoolExecutor(max_workers=2) as pool:
            tables = pool.submit(ctx.prefetch,
                                 ["rooms", "credentials", "room_types"])
            reads = pool.submit(router.read_many, [
                "/system/resource", "/system/identity", "/ip/hotspot/user",
                "/ip/hotspot/active", "/ip/hotspot"])
            got = reads.result()
            tables.result()
        health = Router.health_from(got["/system/resource"],
                                    got["/system/identity"])
        users = got["/ip/hotspot/user"] or []
        sessions = got["/ip/hotspot/active"] or []
        ctx.hotspots = got["/ip/hotspot"] or []
    except HiFiError as e:
        status.update({"reachable": False, "last_error": str(e)})
        return status, [], {}

    rooms, creds = ctx.rooms(), ctx.credentials()

    devices = {}
    for s in sessions:
        name = s.get("user", "")
        d = devices.setdefault(name, {"devices": 0, "bytes_in": 0,
                                      "bytes_out": 0, "uptime": "",
                                      "addresses": []})
        d["devices"] += 1
        d["bytes_in"] += as_int(s.get("bytes-in"))
        d["bytes_out"] += as_int(s.get("bytes-out"))
        d["uptime"] = d["uptime"] or s.get("uptime", "")
        d["addresses"].append(s.get("address", ""))

    profile_of = {u.get("name", ""): u.get("profile", "") for u in users}
    by_room = {}
    for r in rooms:
        d = room_record(r["data"])
        if d["guest_name"]:
            name = d["wifi_username"] or login_name(d["room_number"])
            live = dict(devices.get(name) or {
                "devices": 0, "bytes_in": 0, "bytes_out": 0, "uptime": "",
                "addresses": []})
            # The guest's protection, as the router enforces it.
            live["protection"] = protection_from_profile(
                profile_of.get(name, "")) or "unrestricted"
            # Whether the router knows this guest. A room can keep a guest's
            # name after their login is gone (deleted on the router, or the
            # router reset); the dashboard then leaves them out. A guest
            # whose WiFi the front desk turned off has no login on purpose.
            live["on_router"] = (not d["wifi_username"]
                                 or d["wifi_username"] in profile_of)
            by_room[d["room_number"]] = live

    flags = audit_flags(rooms, creds, users, sessions, now,
                        ctx.room_types(), ctx.config["auto_revoke"])
    if housekeeping:
        do_housekeeping(ctx, now, flags, by_room, snapshots)
    status.update(health)
    status.update({
        "reachable": True, "last_error": "",
        "router_users": len(users), "active_sessions": len(sessions),
        "devices_json": json.dumps(by_room, separators=(",", ":")),
        "flags_json": json.dumps(flags, separators=(",", ":")),
    })
    return status, flags, health


def do_housekeeping(ctx, now, flags, by_room, snapshots):
    """The table side of a sync, for callers with no page to do it: what
    the Audit page and dashboard do after a sync from the browser."""
    for c in ctx.credentials():                 # deadline on read
        d = c["data"]
        end = parse_time(d.get("expires_at"))
        if d.get("status") == "active" and end and end < now:
            new = credential_record(d)
            new["status"] = "expired"
            ctx.tables.update("credentials", c["id"], new)
            c["data"] = new
    for r in ctx.rooms():
        d = room_record(r["data"])
        end = parse_time(d["check_out_time"])
        if d["status"] == "occupied" and d["guest_name"] and end and end < now:
            d["status"] = "checking_out"
            ctx.save_room(r, d)
    if snapshots:
        keep_usage(ctx, {"devices_json": json.dumps(by_room)}, budget_s=3.0)
    try:
        record_issues(ctx, flags, now)
    except HiFiError as e:          # the sync still stands without history
        print(f"hi-fi: audit issues not recorded: {e}", file=sys.stderr)


def keep_usage(ctx, status, budget_s=1.5):
    """At most one usage snapshot per USAGE_EVERY for the whole hotel, from
    the check just made: one row per guest room, however many Dashboards are
    open. Then the histories are trimmed a little. Never raises: the check
    stands without them."""
    started = time.monotonic()
    try:
        newest = ctx.tables.page("usage_snapshots", 1)
        last = parse_time(newest[0]["data"].get("timestamp")) \
            if newest else None
        now = now_utc()
        if last and now - last < USAGE_EVERY:
            return
        devices = json.loads(status.get("devices_json") or "{}")
        ctx.tables.add_many("usage_snapshots", [{
            "room_number": number, "timestamp": iso(now),
            "bytes_in": live.get("bytes_in", 0),
            "bytes_out": live.get("bytes_out", 0),
            "uptime": live.get("uptime", ""),
            "is_connected": live.get("devices", 0) > 0,
        } for number, live in devices.items()])
        left = budget_s - (time.monotonic() - started)
        if left > 0.3:
            prune_history(ctx, left)
    except (HiFiError, ValueError, KeyError, TypeError) as e:
        print(f"hi-fi: usage snapshot not written: {e}", file=sys.stderr)


def prune_history(ctx, budget_s):
    """Keep the credential history and the usage snapshots short: rows past
    the newest CREDENTIAL_KEEP / USAGE_KEEP are removed, a few per check,
    within *budget_s*. Only Hi-Fi's own history rows, never a room, a
    setting or a table. An active credential is never removed."""
    started = time.monotonic()
    for key, keep in (("credentials", CREDENTIAL_KEEP),
                      ("usage_snapshots", USAGE_KEEP)):
        for r in ctx.tables.page(key, PRUNE_BATCH, keep):
            if time.monotonic() - started > budget_s:
                return
            if key == "credentials" and \
                    (r.get("data") or {}).get("status") == "active":
                continue
            ctx.tables.delete(key, r["id"])


def record_issues(ctx, flags, now):
    """Upsert this audit's findings, one row per issue: an issue never seen
    is added, a resolved one that is back is reopened, an open one is
    updated only when its detail or severity changed, and an open one this
    audit no longer finds is resolved. An audit that finds what the last one
    found writes nothing."""
    found = {issue_key(f): f for f in flags}
    rows = ctx.issue_rows()
    fresh = []
    for key, f in found.items():
        row = rows.get(key)
        if row is None:
            fresh.append(issue_record({
                "issue_key": key, "type": f["type"],
                "severity": f["severity"], "room_number": f.get("room", ""),
                "login": f.get("user", ""), "detail": f["detail"],
                "status": "open", "first_seen": iso(now),
                "updated_at": iso(now)}))
            continue
        d = row["data"]
        if d["status"] != "open":                     # back again: reopen
            d = dict(d)
            d.update({"status": "open", "resolved_at": "", "resolution": "",
                      "detail": f["detail"], "severity": f["severity"],
                      "updated_at": iso(now)})
        elif d["detail"] != f["detail"] or d["severity"] != f["severity"]:
            d = dict(d)
            d.update({"detail": f["detail"], "severity": f["severity"],
                      "updated_at": iso(now)})
        else:
            continue                                  # unchanged: no write
        ctx.tables.update("audit_issues", row["id"], d)
        row["data"] = d
    for key in [k for k, r in rows.items()
                if r["data"]["status"] == "open" and k not in found]:
        ctx.resolve_issue(key, "Went away by itself")
    ctx.tables.add_many("audit_issues", fresh)


def do_revoke_expired(ctx):
    now = now_utc()
    latest = latest_credentials(ctx.credentials())
    revoked = []
    for u in ctx.router.users():
        name = u.get("name", "")
        cred = latest.get(name)
        end = parse_time(cred.get("expires_at")) if cred else None
        if end and end < now and is_hifi_login(u):
            if ctx.remove_login(name, cred.get("room_number", "")):
                revoked.append(name)
            ctx.set_credential_status(cred.get("room_number", ""), "active",
                                      "expired")
    return revoked


# --------------------------------------------------------------------------
# Fixing audit issues
# --------------------------------------------------------------------------

# What each flag's fix does, in the words a result reports. Overdue
# checkouts are fixed only when asked for by room: checking a guest out is
# a person's decision, so "fix everything" leaves them and says so.
FIX_WORDS = {
    "expired_active": "turned off the expired password",
    "unknown_session": "disconnected the unknown device",
    "vacant_with_credentials": "turned off the empty room's WiFi",
    "orphan_router_user": "turned off WiFi with no record",
    "device_limit_exceeded": "disconnected the extra devices",
    "disabled_user": "removed the switched-off password",
    "stale_credential": "gave a new password",
    "overdue_checkout": "checked the guest out",
}


def drop_sessions(ctx, user, keep):
    """Disconnect a login's sessions beyond the first *keep*."""
    sessions = [s for s in ctx.router.active() if s.get("user") == user]
    for s in sessions[keep:]:
        ctx.router.request("DELETE", f"/ip/hotspot/active/{s['.id']}")
    return max(0, len(sessions) - keep)


def fix_flag(ctx, f, record=True):
    """Fix one audit flag. Returns a sentence, or raises HiFiError."""
    kind, user, number = f["type"], f.get("user", ""), f.get("room", "")
    if kind in ("expired_active", "orphan_router_user", "disabled_user"):
        ctx.remove_login(user, number)
        for c in ctx.credentials():
            if c["data"].get("username") == user and \
                    c["data"].get("status") == "active":
                new = credential_record(c["data"])
                new["status"] = "expired" if kind == "expired_active" \
                    else "revoked"
                ctx.tables.update("credentials", c["id"], new)
                c["data"] = new
    elif kind == "unknown_session":
        drop_sessions(ctx, user, 0)
    elif kind == "vacant_with_credentials":
        ctx.remove_login(user or login_name(number), number)
        ctx.set_credential_status(number, "active", "revoked")
    elif kind == "device_limit_exceeded":
        row = ctx.room_row(number)
        spec = ctx.room_type(room_record(row["data"])["room_type"])
        drop_sessions(ctx, user, spec["devices"])
    elif kind == "stale_credential":
        row = next((r for r in ctx.rooms() if room_record(r["data"])[
            "room_number"] == number), None)
        room = room_record(row["data"]) if row else None
        if row and room["guest_name"] and room["wifi_username"] == user:
            room, _ = do_rotate(ctx, room)        # the guest keeps WiFi
            ctx.save_room(row, room)
        else:                                     # nobody's: retire it
            ctx.remove_login(user, number)
            ctx.set_credential_status(number, "active", "revoked")
    elif kind == "overdue_checkout":
        row = ctx.room_row(number)
        room, _ = do_check_out(ctx, room_record(row["data"]))
        ctx.save_room(row, room)
    else:
        raise HiFiError("Hi-Fi can't fix this one by itself. Please sort "
                        "it out on the Rooms page.")
    where = f"room {number}" if number else user
    try:
        if record:                  # the Audit page records it otherwise
            ctx.resolve_issue(issue_key(f),
                              f"Fixed by Hi-Fi: {FIX_WORDS[kind]}")
    except HiFiError:
        pass                        # the fix stands; the next audit records it
    return f"{where}: {FIX_WORDS[kind]}"


def do_fix(ctx, kind="", target="", record=True, budget_s=None):
    """Fix audit issues: every fixable one, one *kind*, or the issues of one
    room or login (*target*). Returns (fixed, skipped, failed). With
    *budget_s* it stops starting fixes once that much time has gone, and
    says how many it did not reach, so a pre-save stays inside its
    deadline; pressing Fix again carries on."""
    started = time.monotonic()
    ctx.prefetch(["config", "rooms", "credentials", "room_types"])
    users = ctx.router.users()
    sessions = ctx.router.active()
    flags = audit_flags(ctx.rooms(), ctx.credentials(), users, sessions,
                        now_utc(), ctx.room_types(),
                        ctx.config["auto_revoke"])
    if kind:
        flags = [f for f in flags if f["type"] == kind]
    if target:
        t = target.strip().lower()
        flags = [f for f in flags if str(f.get("room", "")).lower() == t
                 or str(f.get("user", "")).lower() == t]
    fixed, skipped, failed = [], [], []
    left = 0
    for f in flags:
        if budget_s is not None and time.monotonic() - started > budget_s:
            left += 1               # out of time: the next press carries on
            continue
        if f["type"] == "overdue_checkout" and not target:
            skipped.append(f"room {f['room']}: overdue; check them out or "
                           f"extend the stay")
            continue
        if f["severity"] == "info" and f["type"] == "vacant_with_credentials":
            skipped.append(f"room {f['room']}: in its grace period")
            continue
        try:
            fixed.append(fix_flag(ctx, f, record))
        except HiFiError as e:
            failed.append(f"{f.get('room') or f.get('user')}: {e}")
    if left:
        skipped.append(f"{left} not reached in time; press Fix all again")
    return fixed, skipped, failed


def fix_summary(fixed, skipped, failed):
    parts = [f"Fixed {len(fixed)} issue(s)."]
    if skipped:
        parts.append(f"{len(skipped)} need a decision.")
    if failed:
        parts.append(f"{len(failed)} could not be fixed: {failed[0]}")
    return " ".join(parts)


# --------------------------------------------------------------------------
# Upserts: rooms, room types, configuration
# --------------------------------------------------------------------------

# The speed choices the setup wizard offers, as RouterOS rx/tx rate limits.
# Choices, not hotel data: which tier a type gets is the hotel's.
SPEED_TIERS = {"basic": "10M/10M", "standard": "20M/20M", "fast": "50M/50M",
               "premium": "100M/100M", "unlimited": ""}


def do_lowercase_sweep(ctx, budget_s=5.0):
    """Make every current guest's password lowercase, and new ones too.

    The password keeps its characters and only loses its capitals, so a
    guest's card still works once they type it in lowercase. Each room's
    router login, room row and active credential change together. Stops
    when *budget_s* is spent, so a pre-save never runs past its deadline,
    and says how many are left: running it again carries on."""
    started = time.monotonic()
    rows = ctx.tables.rows("config")
    if rows:
        cfg = dict(rows[0]["data"])
        if cfg.get("password_charset") != "lower":
            cfg["password_charset"] = "lower"
            ctx.tables.update("config", rows[0]["id"], cfg)
    todo = [r for r in ctx.rooms()
            if wifi_password(room_record(r["data"]))
            != wifi_password(room_record(r["data"])).lower()]
    done = []
    for r in todo:
        if time.monotonic() - started > budget_s:
            break
        room = room_record(r["data"])
        number = room["room_number"]
        new = wifi_password(room).lower()
        for u in ctx.router.find_users(room["wifi_username"]):
            if is_hifi_login(u):
                ctx.router.request("PATCH", f"/ip/hotspot/user/{u['.id']}",
                                   {"password": new})
        room["wifi_password"] = scramble(new)
        ctx.save_room(r, room)
        done.append(number)
    left = len(todo) - len(done)
    message = (f"Lowercased {len(done)} guest password(s)"
               + (f"; {left} left, run it again to finish." if left else ".")
               + " New passwords are lowercase.")
    return done, left, message


def upsert_room(ctx, number, floor, room_type):
    """Add a room, or change an existing one's floor or type. A guest in it
    is never touched."""
    number = str(number or "").strip()
    if not number:
        raise HiFiError("A room needs a number or name.")
    spec = ctx.room_type(room_type) if room_type else None
    row = next((r for r in ctx.rooms() if room_record(r["data"])[
        "room_number"].lower() == number.lower()), None)
    if row is None:
        if spec is None:
            raise HiFiError(f"Room {number} is new, so it needs a room type.")
        data = room_record({"room_number": number,
                            "floor": str(floor or "").strip() or
                            (number[:-2] if len(number) > 2 and
                             number.isdigit() else ""),
                            "room_type": spec["name"]})
        made, data = ctx.add_room(data)
        ctx.rooms().insert(0, {"id": made.get("id"), "data": data,
                               "fingerprint": made.get("fingerprint")})
        return f"Added room {number} ({spec['name']})."
    data = room_record(row["data"])
    if floor not in (None, ""):
        data["floor"] = str(floor).strip()
    if spec is not None:
        data["room_type"] = spec["name"]
    ctx.save_room(row, data)
    return f"Updated room {number}: floor {data['floor'] or '-'}, " \
           f"{data['room_type']}."


def upsert_room_type(ctx, name, speed, rate_limit, max_devices):
    name = str(name or "").strip()
    if not name:
        raise HiFiError("A room type needs a name.")
    rows = ctx.tables.rows("room_types")
    row = next((r for r in rows if str(r["data"].get("name", "")).strip()
                .lower() == name.lower()), None)
    old = row["data"] if row else {}
    if speed:
        speed = str(speed).lower()
        if speed not in SPEED_TIERS:
            raise HiFiError(f"Speed must be one of {', '.join(SPEED_TIERS)}.")
        rate = SPEED_TIERS[speed]
    elif rate_limit is not None:
        rate, speed = str(rate_limit).strip(), "custom"
    else:
        rate = old.get("rate_limit", "20M/20M" if not row else "")
        speed = old.get("speed", "standard")
    devices = as_int(max_devices, 0) or as_int(old.get("max_devices"), 3)
    if devices < 1 or devices > 50:
        raise HiFiError("Max devices must be from 1 to 50.")
    data = {"name": old.get("name") or name, "speed": speed,
            "rate_limit": rate, "max_devices": devices}
    if row:
        ctx.tables.update("room_types", row["id"], data)
    else:
        ctx.tables.add("room_types", data)
    ctx._types = None
    note = ""
    try:                       # bring the router's profile in line now
        ctx.router.ensure_profile(room_type_record(data))
    except HiFiError as e:
        note = f" The router profile will update on the next check-in ({e})"
    verb = "Updated" if row else "Added"
    return (f"{verb} room type {data['name']}: "
            f"{speed_text(room_type_record(data))}, {devices} devices."
            + note)


CONFIG_FIELDS = ("hotspot_server", "wifi_network",
                 "default_checkout_hours", "password_length",
                 "password_charset", "auto_revoke")
# The router's address and login change only in Hi-Fi's Settings, where the
# owner or an admin types the password and it is sealed (do_set_login).
ROUTER_FIELDS = ("router_host", "router_port", "router_username",
                 "router_password")


def update_settings(ctx, changes):
    """Change the given configuration fields and keep the rest."""
    if any(changes.get(k) not in (None, "") for k in ROUTER_FIELDS):
        raise HiFiError("The router's address and password can only be "
                        "changed in Hi-Fi's Settings page, by the owner or "
                        "an admin.")
    row = ctx.config_row()
    rows = [row] if row else []
    data = dict(rows[0]["data"]) if rows else {}
    given = {k: changes[k] for k in CONFIG_FIELDS
             if k in changes and changes[k] is not None}
    if not given:
        raise HiFiError("Say which settings to change.")
    data.update(given)
    if "password_charset" in given and \
            given["password_charset"] not in CHARSETS:
        raise HiFiError(f"Password characters must be one of "
                        f"{', '.join(CHARSETS)}.")
    if "password_length" in given and not (
            6 <= as_int(given["password_length"]) <= 32):
        raise HiFiError("Password length must be from 6 to 32.")
    if "default_checkout_hours" in given and not (
            1 <= as_int(given["default_checkout_hours"]) <= MAX_HOURS):
        raise HiFiError(f"Default checkout must be from 1 to {MAX_HOURS} "
                        f"hours.")
    if not rows:
        raise HiFiError(SETUP_REQUIRED)
    ctx.tables.update("config", rows[0]["id"], data,
                      if_match=rows[0].get("fingerprint"))
    ctx._config = ctx._router = ctx._config_rows = None
    shown = list(given)
    result = {"success": True, "changed": shown,
              "message": f"Updated {', '.join(shown)}."}
    if "hotspot_server" in given:
        try:
            h = ctx.router.health()
            result["router"] = f"Connected to {h['identity'] or 'the router'}"
            result["message"] += f" {result['router']} at " \
                                 f"{ctx.router.address}."
        except HiFiError as e:
            result["router"] = str(e)
            result["message"] += f" But: {e}"
    return result


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------

def main(context, payload):
    # The certificate authority check is off for the router (self-signed);
    # the pinned fingerprint is checked instead (PinnedAdapter).
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    context = context or {}
    action = context.get("action")
    started = time.monotonic()
    TIMINGS.clear()
    what = action or (str(payload.get("pending_action") or "save")
                      if isinstance(payload, dict) else "save")
    try:
        if action:
            try:
                return run_action(Ctx(context), action, payload or {})
            except HiFiError as e:
                return {"success": False, "error": str(e)}
        return run_hook(context, payload)
    finally:
        if TIMINGS:
            report_timings(what, started)


# Router commands that change guest WiFi for the whole hotel: a manager's.
ROUTER_WIDE = ("hotspot_on", "hotspot_off", "push_protection",
               "setup_protection", "lowercase_sweep", "fix")


def hook_row_id(context):
    """The id of the row being saved, or None for a new row. The platform
    sends {"row": {"id": ...}} on an update and no row on a create."""
    row = (context or {}).get("row")
    return row.get("id") if isinstance(row, dict) else None


def table_is(ctx, context, key):
    """Whether this save is on one of Hi-Fi's own tables, by uuid. A save
    from a table that only borrows Hi-Fi's hook, or names itself like one,
    is not."""
    table = (context or {}).get("table")
    uuid = table.get("uuid") if isinstance(table, dict) else table
    if not uuid:
        return False
    try:
        return str(uuid) == ctx.tables.uuid(key)
    except HiFiError:
        return False


def run_hook(context, payload):
    """A pre-save on rooms or router_status. Returns the row's new data, or
    raises to refuse the save with a message the page shows.

    Which table is being saved is read from the hook's context (the table's
    uuid), never from what the row says about itself."""
    if not isinstance(payload, dict):
        return payload
    if context.get("actor") == "inbound":
        raise HiFiError("Hi-Fi's tables don't take rows from outside "
                        "services.")
    event = str(context.get("event") or "")
    if event == "post_delete":
        return None                     # nothing to do once the row is gone
    ctx = Ctx(context)
    if event == "pre_delete":
        return room_delete_hook(ctx, context, payload)
    pending = str(payload.get("pending_action") or "").strip()
    if table_is(ctx, context, "rooms"):
        return room_hook(ctx, context, payload, pending)
    if not table_is(ctx, context, "router_status"):
        raise HiFiError("This table isn't one of Hi-Fi's, so Hi-Fi won't "
                        "save it. Please remove Hi-Fi's hook from it.")
    if not pending:
        # A save with no command (the status row being made, or tidied by
        # hand) changes nothing Hi-Fi relies on: the next check rewrites it.
        return payload

    # A router command is a save of the one router_status row. Every
    # command but "sync" and "audit" is answered from the row as stored
    # (the page sends only the command, and what this returns replaces
    # the row's data whole), so a command never wipes the last audit,
    # health and devices. A router password typed in Setup rides the
    # "set_login" command in last_result and is never saved in words.
    status = dict(payload)
    typed_password = ""
    if pending == "set_login":
        typed_password = str(status.get("last_result") or "")
        status["last_result"] = ""
    row_id = hook_row_id(context)
    stored = {}
    if row_id:
        try:
            stored = dict(ctx.tables.get_row(
                "router_status", row_id).get("data") or {})
        except HiFiError:
            stored = {}
    if stored and pending not in ("sync", "sync_now", "audit"):
        status = dict(stored)
        status.update(payload)
        status["last_result"] = ""
    status["kind"] = "router"
    if pending == "sync" and stored.get("reachable") \
            and stored.get("last_result"):
        # Every open Dashboard and Rooms page asks every minute; the
        # router is read once per SYNC_EVERY and the others get that
        # answer back. "Check now" sends sync_now and always reads.
        last = parse_time(stored.get("checked_at"))
        if last and now_utc() - last < SYNC_EVERY:
            out = dict(stored)
            out.update({"kind": "router", "pending_action": ""})
            return out
    if pending == "sync_now":
        pending = "sync"
    # Who may ask. Setup (Router Setup and the router's login) is the
    # owner's or an admin's; what changes guest WiFi for the whole hotel
    # is a manager's; reading the router (sync, audit, power state) and
    # turning off passwords that already expired stay open to the desk.
    if pending == "set_login" or pending.startswith("rs_"):
        ctx.require_setup_role()
    elif pending in ROUTER_WIDE or pending.startswith("fix") or \
            pending.startswith("setup_protection"):
        ctx.require_manager()
    if pending == "set_login":
        return do_set_login(ctx, status, typed_password)
    if pending == "test":
        return do_test(ctx, status)
    if pending.startswith("rs_"):
        # Router Setup: "rs_<step>" or "rs_<step>:<port>". The answer
        # rides last_result as JSON, read once by the page that asked.
        step, _, port = pending[3:].partition(":")
        message, data = setup_step(ctx, step, port)
        status.update({"pending_action": "", "reachable": True,
                       "last_error": "", "last_result": json.dumps(
                           {"step": step, "message": message,
                            "data": data}, separators=(",", ":"))})
        if step == "connect":
            status.update(data)
        return status
    if pending in ("hotspot_status", "hotspot_on", "hotspot_off"):
        power = do_hotspot_power(ctx, None if pending == "hotspot_status"
                                 else pending == "hotspot_on")
        status.update({"pending_action": "", "last_result": json.dumps(
            power, separators=(",", ":"))})
        return status
    if pending in ("push_protection", "setup_protection") or \
            pending.startswith("setup_protection:"):
        # "setup_protection:child-safe,teen-safe" makes just those.
        only = ([x for x in pending.split(":", 1)[1].split(",") if x]
                if ":" in pending else None)
        message = (do_push_protection(ctx, budget_s=5.0)
                   if pending == "push_protection"
                   else setup_protection(ctx, 4.0, only))
        status.update({"pending_action": "", "last_result": message})
        return status
    if pending == "lowercase_sweep":
        _, _, message = do_lowercase_sweep(ctx)
        status.update({"pending_action": "", "last_result": message})
        return status
    if pending == "fix" or pending.startswith("fix:"):
        # No sync here: fixing plus a full sync can run past a
        # pre-save's 8 s. The page runs the audit as its next save.
        # A HiFiError refuses the save, and the page toasts it.
        parts = pending.split(":", 2) + ["", ""]
        fixed, skipped, failed = do_fix(ctx, parts[1], parts[2],
                                        record=False, budget_s=5.0)
        message = fix_summary(fixed, skipped, failed)
        status.update({"pending_action": "", "last_result": message})
        return status
    if pending == "revoke_expired":
        try:
            revoked = do_revoke_expired(ctx)
        except HiFiError as e:
            status.update({"pending_action": "", "reachable": False,
                           "last_error": str(e)})
            return status
        status, _, _ = do_sync(ctx, status)
        status["last_result"] = (
            f"Turned off {len(revoked)} expired password(s)." if revoked
            else "No expired passwords were still working.")
    elif pending in ("sync", "audit"):
        # Router and reads, then at most one usage snapshot per
        # USAGE_EVERY for the whole hotel (see keep_usage); the Audit
        # page writes the issue history that follows. See do_sync.
        status, flags, _ = do_sync(ctx, status)
        status["last_result"] = f"{len(flags)} issue(s) found."
        if status.get("reachable"):
            keep_usage(ctx, status, budget_s=1.5)
        if pending == "audit" and status.get("reachable"):
            login_mode(ctx)          # TEST_ENV, kept in line here
        if pending == "sync" and status.get("reachable"):
            # The Dashboard's and Rooms' regular check also says whether
            # guest WiFi is on (one more look-up), so the power button
            # follows the same check as the router card. Only "sync":
            # the Security Check's "audit" shows last_result as words.
            status["last_result"] = json.dumps(
                {"power": hotspot_power_state(ctx),
                 "message": status["last_result"]},
                separators=(",", ":"))
    else:
        raise HiFiError("Hi-Fi didn't understand that request. Please "
                        "reload the page and try again.")
    return status


def room_hook(ctx, context, payload, pending):
    """A save of a room row. Decides on the row as stored, never on the
    page's copy of it: the page sends a command (and, for a check-in, the
    guest's name, hours and room type); everything else comes from the
    table. A save that is this function's own (signed, see Ctx.save_room)
    is taken whole. Any other save without a command may change only the
    room's number, floor and type, and never Hi-Fi's fields (guest, WiFi
    login and password, times, protection)."""
    row_id = hook_row_id(context)
    if is_signed(context, row_id, payload):
        out = dict(payload)
        out["action_arg"] = ""
        out["pending_action"] = ""
        return out
    stored = None
    if row_id:
        stored = room_record(ctx.tables.get_row("rooms", row_id).get("data")
                             or {})
    if not pending:
        room = stored or vacate(room_record({}))
        if stored is None:
            room["room_number"] = str(payload.get("room_number") or "")
        for k in ("room_number", "floor", "room_type"):
            if k in payload and payload[k] is not None:
                if k == "room_number" and stored is not None and \
                        str(payload[k]).strip() != stored["room_number"] \
                        and stored["guest_name"]:
                    raise HiFiError(f"Room {stored['room_number']} has a "
                                    f"guest. Check them out or move them "
                                    f"before renaming the room.")
                room[k] = payload[k]
        room = room_record(room)
        room["pending_action"] = ""
        room["action_arg"] = str(payload.get("action_arg") or "")[:200] \
            if stored is None else stored["action_arg"]
        return ctx.fit_room(room)
    if stored is None:
        raise HiFiError("Please save the room first, then try again.")
    room = stored
    arg = str(payload.get("action_arg") or "")
    if pending == "check_in":
        # A protection chosen at check-in arrives as "protect:<name>" in
        # action_arg. Only that shape counts: the field also holds the last
        # action's message, which a client may send back as it found it.
        room, result = do_check_in(
            ctx, room, payload.get("guest_name"),
            payload.get("validity_hours"),
            payload.get("room_type") or room["room_type"],
            arg[8:] if arg.startswith("protect:") else "")
    elif pending == "protect":
        room, result = do_protect(ctx, room, arg)
    elif pending == "check_out":
        room, result = do_check_out(ctx, room)
    elif pending == "rotate":
        room, result = do_rotate(ctx, room)
    elif pending == "revoke_wifi":
        room, result = do_revoke_wifi(ctx, room)
    elif pending == "extend":
        room, result = do_extend(ctx, room, arg)
    elif pending == "transfer":
        room, result = do_transfer(ctx, room, arg)
    elif pending == "remove_room":
        ctx.require_manager()
        room, result = do_remove_room(ctx, room)
    else:
        raise HiFiError("Hi-Fi didn't understand that request. Please "
                        "reload the page and try again.")
    room["pending_action"] = ""
    room["action_arg"] = result["message"]     # the page toasts this
    return ctx.fit_room(room)


def room_delete_hook(ctx, context, payload):
    """A pre-delete on the rooms table. With this hook a manager can delete
    a vacant room, not only the table's owner; nobody can delete a room
    that has a guest. The room's leftover login goes from the router first.
    A room the page already took out ("remove_room") goes as it is. The row
    is locked while this runs, so nothing here writes it."""
    if not table_is(ctx, context, "rooms"):
        raise HiFiError("Hi-Fi doesn't delete rows from this table. Please "
                        "remove Hi-Fi's delete hook from it.")
    ctx.require_manager()
    room = room_record(payload)
    if room["status"] == "removed":
        return None
    do_remove_room(ctx, room)
    return None


def status_row(ctx):
    rows = ctx.tables.rows("router_status")
    if rows:
        return rows[0]
    data = {"kind": "router", "pending_action": ""}
    made = ctx.tables.add("router_status", data)
    return {"id": made["id"], "data": data}


def save_status(ctx, row, status):
    status["pending_action"] = ""
    ctx.tables.update("router_status", row["id"], status)


# Workpeg AI's actions that change the hotel's setup or guest WiFi for
# everyone: a manager's (see Ctx.is_manager). Room actions stay open.
MANAGER_ACTIONS = ("update_settings", "setup_protection_profiles",
                   "update_protection_profile", "fix_audit_issues",
                   "upsert_room_type", "upsert_room", "add_room_range")


def run_action(ctx, action, args):
    if action in MANAGER_ACTIONS:
        ctx.require_manager()
    if action == "set_hotspot_power":
        state = str(args.get("state") or "status").lower()
        if state not in ("on", "off", "status"):
            raise HiFiError("Say on, off or status.")
        if state != "status":
            ctx.require_manager()
        power = do_hotspot_power(ctx, None if state == "status"
                                 else state == "on")
        return dict(power, success=True)

    if action == "check_in_guest":
        row = ctx.room_row(args.get("room_number"))
        room, result = do_check_in(ctx, room_record(row["data"]),
                                   args.get("guest_name"),
                                   args.get("validity_hours"),
                                   args.get("room_type"),
                                   args.get("protection_profile") or "")
        ctx.save_room(row, room)
        return result

    if action == "setup_protection_profiles":
        return {"success": True, "message": setup_protection(ctx)}

    if action == "update_protection_profile":
        message = update_protection(
            ctx, args.get("profile_name"), args.get("blocked_domains"),
            args.get("description"), args.get("is_default"))
        return {"success": True, "message": message}

    if action == "assign_protection_profile":
        row = ctx.room_row(args.get("room_number"))
        room, result = do_protect(ctx, room_record(row["data"]),
                                  args.get("profile_name") or "")
        ctx.save_room(row, room)
        return result

    if action == "check_out_guest":
        row = ctx.room_row(args.get("room_number"))
        room, result = do_check_out(ctx, room_record(row["data"]))
        ctx.save_room(row, room)
        return result

    if action == "revoke_wifi":
        row = ctx.room_row(args.get("room_number"))
        room, result = do_revoke_wifi(ctx, room_record(row["data"]))
        ctx.save_room(row, room)
        return result

    if action == "rotate_password":
        row = ctx.room_row(args.get("room_number"))
        room, result = do_rotate(ctx, room_record(row["data"]))
        ctx.save_room(row, room)
        return result

    if action == "get_room_status":
        row = ctx.room_row(args.get("room_number"))
        return room_status(ctx, room_record(row["data"]))

    if action == "upsert_room":
        message = upsert_room(ctx, args.get("room_number"), args.get("floor"),
                              args.get("room_type"))
        return {"success": True, "message": message}

    if action == "add_room_range":
        first = as_int(args.get("from_number"), 0)
        last = as_int(args.get("to_number"), 0)
        if first < 1 or last < first or last - first > 99:
            raise HiFiError("Give a range like 101 to 110, at most 100 "
                            "rooms.")
        known = {room_record(r["data"])["room_number"].lower()
                 for r in ctx.rooms()}
        added, skipped = [], []
        for n in range(first, last + 1):
            number = f"{args.get('prefix') or ''}{n}"
            if number.lower() in known:
                skipped.append(number)
                continue
            upsert_room(ctx, number, args.get("floor"), args.get("room_type"))
            added.append(number)
        return {"success": True, "added": added, "skipped": skipped,
                "message": f"Added {len(added)} room(s)"
                           + (f", skipped {len(skipped)} already listed"
                              if skipped else "") + "."}

    if action == "upsert_room_type":
        message = upsert_room_type(ctx, args.get("name"), args.get("speed"),
                                   args.get("rate_limit"),
                                   args.get("max_devices"))
        return {"success": True, "message": message}

    if action == "update_settings":
        return update_settings(ctx, args)

    if action == "fix_audit_issues":
        fixed, skipped, failed = do_fix(ctx, args.get("issue_type") or "",
                                        args.get("room_or_login") or "")
        return {"success": not failed, "fixed": fixed,
                "needs_decision": skipped, "failed": failed,
                "message": fix_summary(fixed, skipped, failed)}

    if action == "list_room_types":
        counts = {}
        for r in ctx.rooms():
            d = room_record(r["data"])
            c = counts.setdefault(d["room_type"].lower(),
                                  {"rooms": 0, "vacant": 0})
            c["rooms"] += 1
            if d["status"] == "vacant":
                c["vacant"] += 1
        types = [{
            "name": t["name"], "bandwidth": speed_text(t),
            "rate_limit": t["rate_limit"] or "unlimited",
            "max_devices": t["devices"],
            "rooms": counts.get(key, {}).get("rooms", 0),
            "vacant": counts.get(key, {}).get("vacant", 0),
        } for key, t in ctx.room_types().items()]
        return {"success": True, "room_types": types,
                "message": f"{len(types)} room type(s)."}

    if action == "bulk_check_in":
        guests = args.get("guests") or []
        if not isinstance(guests, list) or not guests:
            raise HiFiError("bulk_check_in needs a list of guests.")
        done, failed = [], []
        for g in guests:
            number = str((g or {}).get("room_number", "")).strip()
            try:
                row = ctx.room_row(number)
                room, result = do_check_in(
                    ctx, room_record(row["data"]), g.get("guest_name"),
                    g.get("validity_hours") or args.get("validity_hours"),
                    g.get("room_type"), g.get("protection_profile") or "")
                ctx.save_room(row, room)
                done.append(result)
            except HiFiError as e:
                failed.append({"room": number, "error": str(e)})
        return {
            "success": not failed,
            "checked_in": len(done),
            "failed": failed,
            "results": done,
            "message": (f"Checked in {len(done)} of {len(guests)} guests."
                        + (f" {len(failed)} failed." if failed else "")),
        }

    if action == "transfer_guest":
        row = ctx.room_row(args.get("from_room"))
        room, result = do_transfer(ctx, room_record(row["data"]),
                                   args.get("to_room"))
        ctx.save_room(row, room)
        return result

    if action == "extend_stay":
        row = ctx.room_row(args.get("room_number"))
        room, result = do_extend(ctx, room_record(row["data"]),
                                 args.get("extra_hours", 24))
        ctx.save_room(row, room)
        return result

    if action in ("security_audit", "get_router_health", "revoke_expired"):
        ctx.config                         # SETUP_REQUIRED before anything
        row = status_row(ctx)
        revoked = do_revoke_expired(ctx) if action == "revoke_expired" else []
        # No page behind an AI tool: do the bookkeeping here too.
        status, flags, health = do_sync(ctx, row["data"], housekeeping=True)
        save_status(ctx, row, status)
        if not status.get("reachable"):
            return {"success": False, "reachable": False,
                    "error": status.get("last_error", "")}
        if action == "get_router_health":
            return dict(health, success=True, reachable=True,
                        router_users=status["router_users"],
                        active_sessions=status["active_sessions"],
                        message=(f"Router {health['identity'] or ctx.router.address} "
                                 f"is up ({health['uptime']}), CPU "
                                 f"{health['cpu_load']}%, "
                                 f"{status['active_sessions']} active "
                                 f"session(s)."))
        if action == "revoke_expired":
            return {"success": True, "revoked": revoked,
                    "message": f"Turned off {len(revoked)} expired "
                               f"password(s)."}
        counts = {s: sum(1 for f in flags if f["severity"] == s)
                  for s in ("critical", "warning", "info")}
        return {"success": True, "flags": flags, "counts": counts,
                "router_users": status["router_users"],
                "active_sessions": status["active_sessions"],
                "message": (f"Audit complete: {counts['critical']} critical, "
                            f"{counts['warning']} warning, {counts['info']} "
                            f"info.")}

    return {"success": False, "error": f"Unknown action: {action}"}
