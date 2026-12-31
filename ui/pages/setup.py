"""Onboarding: everything Hi-Fi knows about a hotel, asked once.

First time: a welcome screen, then Router Setup, then a wizard, one thing
per step.

Router Setup turns a fresh MikroTik into a guest hotspot, one Continue at a
time: connect, choose the guest port, give it an address, set aside guest
addresses, hand them out (DHCP), point guests to the internet, website
lookups (DNS), share the internet (NAT), the login page settings (hotspot
profile), the hotspot server, the walled garden, and a final check. Each
Continue is ONE function call that makes at most one change on the router
(after a look-up, so a step run twice changes nothing); its success is
saved in the config row's `router_initial_setup` (connected, port_chosen,
... ready), so leaving and coming back resumes at the next step. A router
that already has a hotspot can use it instead ("Use This One").

What Router Setup collected (address, login, hotspot server) is then shown
locked in the wizard's Router step; Settings can still change it. The wizard:

1. Router: host, port, login, hotspot server. "Test connection" saves
   them and asks the function to reach the router; Continue stays locked
   until that works.
2. Room types: the hotel's own (Deluxe, Ocean View...), each with a WiFi
   speed tier and a device cap. These become the router's user profiles.
3. Rooms: one at a time, or a whole range ("101 to 110, floor 1, Deluxe"),
   previewed in a table where each room's type can still be changed.
4. Preferences: default stay, password length and characters, whether
   checkout revokes WiFi at once, and the network name for welcome cards.
5. Kids' protection: "Do you want to add parental control options right
   now?" Yes opens a short form (which starter profiles to offer); No, skip
   finishes without any. Kids & Controls offers it again later.
6. All set: a summary, then the dashboard.

Who: only the business owner or an admin may run Setup (they become the
tables' owner) or change how Hi-Fi reaches the router. The tables are made
with their permissions and hooks from the start: settings, room types and
protection profiles are written by the owner and the managers the owner
grants; rooms and the router status row answer to Hi-Fi's hook from their
first row.

The router password is never saved by this page. "Connect" and "Test
connection" send it once, in the "set_login" command on the router status
row; the function pins the router's certificate, makes its own limited
router user when the login is an admin, and saves the login sealed with the
business's Vault key. The page only learns whether a password is set.

Everything is stored in tables (hifi-config, hifi-room-types,
hifi-guest-rooms), written at the end of each step, so leaving halfway
resumes where it stopped. The rooms step works on a draft: adding,
retyping and removing rooms touch nothing until Save. Once finished, `onboarding_complete` is set and the dashboard no
longer sends people here. Opened again (Settings in the rail), the page is
Settings: a mini nav on the left and the same editors on the right, each
saving on its own button, with no steps, Back or Continue.
"""
from workpeg import *

from components import (
    EmptyState, ErrorState, LoadingState, PageBody, PageHeader, RoomTypeBadge,
    StatCard, StepIntro,
)

ROOMS_NS = "hifi-guest-rooms"
TYPES_NS = "hifi-room-types"
CREDS_NS = "hifi-credentials"
USAGE_NS = "hifi-usage"
ROUTER_NS = "hifi-router"
CONFIG_NS = "hifi-config"
LEGACY_NS = "hifi-settings"
# The peg's own function as a table hook. A dev install runs version 1; see
# docs/dev-install.md#your-function.
HOOK = "custom.hi-fi:1"
# The characters a room password can use, in the order the function's
# scramble() counts them (chr 33 to 126). The compiled subset has no chr().
PRINTABLE = ("!\"#$%&'()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ"
             "[\\]^_`abcdefghijklmnopqrstuvwxyz{|}~")



class SetupPage(App):
    biz = State("")
    can_setup = State(False)          # the owner or an admin
    rooms_t = State("")
    types_t = State("")
    creds_t = State("")
    usage_t = State("")
    router_t = State("")
    config_t = State("")
    config_id = State(0)
    status_id = State(0)

    loading = State(True)
    error = State("")
    missing = State(False)
    table_problem = State("")       # a guarded table without Hi-Fi's columns
    creating = State(False)
    busy = State(False)
    complete = State(False)
    old_tables = State([])          # [{"uuid", "name"}] left by earlier versions
    old_text = State("")
    confirm_old = State(False)
    deleting_old = State(False)
    step = State(0)

    # 0. router setup: progress, and the step on screen
    rs_status = State("")              # router_initial_setup, as saved
    rs_step = State(0)                 # index into rs_steps
    rs_busy = State(False)
    rs_celebrate = State(False)        # "Your router is ready" stays up
    rs_router_line = State("")         # "Connected to ...: CHR, RouterOS ..."
    rs_ports = State([])               # [{"value", "label", "desc"}]
    rs_port_info = State({})           # name -> {"uplink", "hotspot"}
    rs_hotspots = State([])            # the router's existing hotspots
    rs_hotspot_options = State([])
    rs_adopt = State("")
    rs_port = State("")                # the guest port, saved as
                                       # hotspot_interface
    rs_rows = State([])                # what the step on screen will set
    rs_list = State([])                # the checklist: title + state
    rs_label = State("Continue")       # the step's button
    # One entry per step: its command, the status saved when it works, and
    # what the person reads. "PORT" in a row stands for the chosen port.
    rs_steps = State([
        {"key": "connect", "done": "connected", "icon": "plug-connected",
         "title": "Connect to Router",
         "detail": "Hi-Fi signs in to your MikroTik router.",
         "rows": []},
        {"key": "ports", "done": "port_chosen", "icon": "plug",
         "title": "Choose the Guest Port",
         "detail": "The port your guest WiFi access point is plugged into.",
         "rows": []},
        {"key": "address", "done": "address_set", "icon": "map-pin",
         "title": "Give the Port an Address",
         "detail": "The router's own address on the guest network.",
         "rows": [["Port", "PORT"], ["Address", "10.5.50.1/24"]]},
        {"key": "pool", "done": "pool_created", "icon": "list-numbers",
         "title": "Create IP Pool",
         "detail": "The addresses guests' devices will be given.",
         "rows": [["Name", "hifi-pool"],
                  ["Range", "10.5.50.2 to 10.5.50.254"]]},
        {"key": "dhcp", "done": "dhcp_created", "icon": "devices",
         "title": "Hand Out Addresses",
         "detail": "Devices that join get an address by themselves.",
         "rows": [["Name", "hifi-dhcp"], ["Port", "PORT"],
                  ["Pool", "hifi-pool"], ["Lease", "1 hour"]]},
        {"key": "dhcp_network", "done": "dhcp_network_set",
         "icon": "route", "title": "Point Guests to the Internet",
         "detail": "Tells each device which way the internet is.",
         "rows": [["Network", "10.5.50.0/24"], ["Gateway", "10.5.50.1"],
                  ["Name lookups", "10.5.50.1"]]},
        {"key": "dns", "done": "dns_set", "icon": "world-search",
         "title": "Set Up Website Lookups",
         "detail": "The router turns website names into addresses.",
         "rows": [["Servers", "1.1.1.1, 8.8.8.8"],
                  ["Answer guests", "Yes"]]},
        {"key": "nat", "done": "nat_set", "icon": "arrows-exchange",
         "title": "Share the Internet",
         "detail": "Guests use the hotel's internet connection.",
         "rows": [["Guests", "10.5.50.0/24"],
                  ["Shared through", "the router (masquerade)"]]},
        {"key": "profile", "done": "profile_created", "icon": "id",
         "title": "Create Hotspot Profile",
         "detail": "How the login page works.",
         "rows": [["Name", "hifi_profile"],
                  ["Login page", "wifi.hotel.local"],
                  ["Router address", "10.5.50.1"]]},
        {"key": "server", "done": "server_created", "icon": "wifi",
         "title": "Create Hotspot Server",
         "detail": "Turns on guest WiFi with a login page.",
         "rows": [["Name", "hifi"], ["Port", "PORT"],
                  ["Addresses", "from Hand Out Addresses"],
                  ["Profile", "hifi_profile"]]},
        {"key": "walled_garden", "done": "walled_garden_configured",
         "icon": "fence", "title": "Set Up Walled Garden",
         "detail": "Sites guests can open before they log in.",
         "rows": [["Allow", "*.workpeg.com"], ["For", "hifi"]]},
        {"key": "verify", "done": "ready", "icon": "circle-check",
         "title": "Verify Setup",
         "detail": "Hi-Fi checks guest WiFi is running.",
         "rows": [["Checks", "the hifi hotspot is on and working"]]},
    ])

    # 1. router
    host = State("")
    port = State("443")
    username = State("")
    password = State("")              # typed, sent once, never saved here
    saved_password = State("")        # "set" when a login is saved, else ""
    server = State("all")
    tested = State(False)
    test_state = State("")
    test_message = State("")
    router_name = State("")

    # 2. room types
    types = State([])
    removed_types = State([])
    type_options = State([])
    type_tones = State({})

    # 3. rooms
    rooms = State([])
    room_view = State([])
    n_unknown = State(0)
    n_vacant = State(0)
    floors_text = State("")
    one_number = State("")
    one_floor = State("")
    one_type = State("")
    bulk_from = State("")
    bulk_to = State("")
    bulk_floor = State("")
    bulk_type = State("")
    bulk_hint = State("")
    removed_rooms = State([])          # row ids to delete on save
    rooms_dirty = State(False)         # the draft differs from the table
    saving_rooms = State("")           # progress line while saving

    # 4. preferences
    hours = State("72")
    network = State("")
    pw_length = State("8")
    charset = State("lower")
    auto_revoke = State(True)
    sample = State("k9mp2vxq")
    n_upper = State(0)               # current guests with capitals
    sweeping = State(False)

    # 5. kids' protection
    kids_choice = State("")             # "" until asked, "yes" for the form
    kid_child = State(True)
    kid_teen = State(True)

    # settings, once onboarding is done
    just_finished = State(False)        # the wizard's "All set" stays put
    section = State("router")

    async def on_mount(self):
        biz = route.business_id                   # before the first await
        set_title("Hi-Fi · Setup")
        await self.settle()           # first draw done; see settle()
        self.biz = biz
        store.page_title = "Set up Hi-Fi"
        await self.load()

    # ---- reading ------------------------------------------------------------

    def pick(self, tables):
        """Hi-Fi's table among those with its label: the first one made.
        Anyone can make a table with the same label, so the newest is
        never trusted (the function picks the same one)."""
        best = ""
        made = ""
        for x in tables:
            at = x.get("created_at", "") or ""
            if best == "" or (at != "" and (made == "" or at < made)):
                best = x["uuid"]
                made = at
        return best

    async def settle(self):
        """Wait one tick. A state change while the page's first draw is
        still running re-renders the shell, which clears the outlet, and the
        runtime then refuses to redraw this page into it (it is mid-render),
        so the page stays blank until a reload. Every on_mount awaits this
        before it changes any state."""
        return None

    async def find(self):
        self.rooms_t = self.pick(await workpeg.get_tables(ROOMS_NS))
        self.types_t = self.pick(await workpeg.get_tables(TYPES_NS))
        self.creds_t = self.pick(await workpeg.get_tables(CREDS_NS))
        self.usage_t = self.pick(await workpeg.get_tables(USAGE_NS))
        self.router_t = self.pick(await workpeg.get_tables(ROUTER_NS))
        self.config_t = self.pick(await workpeg.get_tables(CONFIG_NS))
        self.missing = (self.rooms_t == "" or self.types_t == ""
                        or self.creds_t == "" or self.usage_t == ""
                        or self.router_t == "" or self.config_t == "")
        await self.find_old()

    async def find_old(self):
        old = []
        # Tables earlier versions made and this one no longer reads: the
        # first version's seeded rooms, and the router settings that came
        # before hifi-config.
        for ns in ["hifi-rooms", LEGACY_NS]:
            t = await workpeg.get_tables(ns)
            for x in t:
                old.append({"uuid": x["uuid"],
                            "name": x.get("name", "") or ns})
        self.old_tables = old
        self.old_text = ", ".join([f"\"{x['name']}\"" for x in old])

    async def who(self):
        """Setup and the router's login are the owner's or an admin's. The
        function checks again on every such command; this only decides what
        the page offers."""
        try:
            me = await workpeg.me()
            role = me.get("role", "") or ""
            self.can_setup = role == "owner" or role == "admin"
        except Exception as e:
            self.can_setup = False

    async def load(self):
        try:
            await self.who()
            await self.find()
            if not self.missing:
                cfg = await workpeg.get_rows(self.config_t, limit=1)
                if len(cfg) > 0:
                    self.config_id = cfg[0]["id"]
                    self.read_config(cfg[0]["data"])
                else:
                    await self.read_legacy()
                srows = await workpeg.get_rows(self.router_t, limit=1)
                if len(srows) > 0:
                    self.status_id = srows[0]["id"]
                await self.load_types()
                await self.load_rooms()
                self.tested = self.complete or self.rs_status == "ready"
                if self.status_id != 0 and not self.complete and \
                        self.rs_status == "connected":
                    await self.rs_load_ports()
                self.step = 5 if self.complete else 0
                if self.complete:
                    store.page_title = "Settings"
                    set_title("Hi-Fi · Settings")
                    self.table_problem = ""
                else:
                    self.table_problem = await self.check_tables()
            self.error = ""
        except Exception as e:
            if self.error != self.friendly(e.message):      # once per new error
                toast(self.friendly(e.message), kind="danger")
            self.error = self.friendly(e.message)
        self.loading = False

    async def retry(self):
        self.loading = True
        await self.load()

    def read_config(self, d):
        self.host = d.get("router_host", "") or ""
        self.port = f"{d.get('router_port', 443) or 443}"
        self.username = d.get("router_username", "") or ""
        self.saved_password = ("set" if (d.get("router_password", "") or "")
                               != "" else "")
        self.server = d.get("hotspot_server", "") or "all"
        self.network = d.get("wifi_network", "") or ""
        self.hours = f"{d.get('default_checkout_hours', 72) or 72}"
        self.pw_length = f"{d.get('password_length', 8) or 8}"
        self.charset = d.get("password_charset", "") or "lower"
        self.auto_revoke = d.get("auto_revoke", True) != False  # noqa: E712
        self.complete = d.get("onboarding_complete", False) == True  # noqa
        self.rs_status = d.get("router_initial_setup", "") or ""
        self.rs_port = d.get("hotspot_interface", "") or ""
        self.update_sample()
        self.rs_resume()

    async def read_legacy(self):
        """An install from before onboarding kept the router in
        hifi-settings: start from it, so nobody types it twice."""
        t = await workpeg.get_tables(LEGACY_NS)
        if len(t) > 0:
            rows = await workpeg.get_rows(self.pick(t), limit=1)
            if len(rows) > 0:
                d = rows[0]["data"]
                self.host = d.get("router_host", "") or ""
                self.port = f"{d.get('router_port', 443) or 443}"
                self.username = d.get("router_username", "") or ""
                # Its password is not carried over: it was saved in words,
                # so it is typed once more and saved sealed.
                self.hours = f"{d.get('default_checkout_hours', 72) or 72}"

    async def load_types(self):
        rows = await workpeg.get_rows(self.types_t, limit=200)
        rows = rows[::-1]                  # oldest first, as they were added
        items = [{
            "id": r["id"],
            "name": r["data"].get("name", "") or "",
            "orig": r["data"].get("name", "") or "",
            "speed": r["data"].get("speed", "") or "standard",
            "devices": f"{r['data'].get('max_devices', 3) or 3}",
        } for r in rows]
        if len(items) == 0:
            items = [{"id": 0, "name": "", "orig": "", "speed": "standard",
                      "devices": "3"}]
        self.types = items
        self.removed_types = []
        self.derive_types()

    def derive_types(self):
        """Options and colours from the SAVED types (an unsaved row is not
        a type yet)."""
        saved = [t for t in self.types if t["id"] != 0 and t["orig"] != ""]
        self.type_options = [{
            "value": t["orig"], "label": t["orig"],
            "desc": f"{self.speed_label(t['speed'])} · {t['devices']} "
                    f"devices",
        } for t in saved]
        tones = {}
        for i, t in enumerate(saved):
            tones[t["orig"].lower()] = i % 6
        self.type_tones = tones
        first = saved[0]["orig"] if len(saved) > 0 else ""
        if self.one_type == "" or self.one_type.lower() not in tones:
            self.one_type = first
        if self.bulk_type == "" or self.bulk_type.lower() not in tones:
            self.bulk_type = first

    async def load_rooms(self):
        """The saved rooms become the step's draft. Everything the step
        does after this changes only the draft, until Save."""
        rows = await workpeg.get_rows(self.rooms_t, limit=500)
        self.rooms = [{"id": r["id"], "data": r["data"],
                       "position": r["position"], "changed": False}
                      for r in rows]
        self.removed_rooms = []
        self.rooms_dirty = False
        self.derive_rooms()

    def derive_rooms(self):
        view = []
        unknown = 0
        vacant = 0
        floors = []
        for i, r in enumerate(self.rooms):
            d = r["data"]
            kind = d.get("room_type", "") or ""
            tone = self.type_tones.get(kind.lower(), -1)
            if tone == -1:
                unknown += 1
            is_vacant = d.get("guest_name", "") == ""
            if is_vacant:
                vacant += 1
            fl = d.get("floor", "") or ""
            if fl != "" and fl not in floors:
                floors.append(fl)
            view.append({
                "i": i, "id": r["id"], "new": r["id"] == 0,
                "room": d.get("room_number", ""),
                "floor": fl or "—", "type": kind, "tone": tone,
                "vacant": is_vacant,
                "guest": d.get("guest_name", "") or "",
            })
        self.room_view = view
        self.n_unknown = unknown
        self.n_vacant = vacant
        self.n_upper = len([r for r in self.rooms
                            if self.plain(r["data"].get("wifi_password", ""))
                            != self.plain(r["data"].get("wifi_password", ""))
                            .lower()])
        self.floors_text = ", ".join(sorted(floors))

    def plain(self, text):
        """A room password as the guest types it. The function stores it as
        "~1", a shift character, then each character moved along PRINTABLE
        by the shift plus its place; this moves each one back. Not
        encryption: it keeps passwords out of the table's search."""
        t = f"{text or ''}"
        if len(t) < 3 or t[:2] != "~1":
            return t
        n = len(PRINTABLE)
        shift = -1
        for k in range(n):
            if shift == -1 and PRINTABLE[k] == t[2]:
                shift = k
        if shift == -1:
            return t
        out = ""
        i = 0
        for ch in t[3:]:
            at = -1
            for k in range(n):
                if at == -1 and PRINTABLE[k] == ch:
                    at = k
            if at == -1:
                out = out + ch
            else:
                out = out + PRINTABLE[(at - shift - i + 2 * n) % n]
            i += 1
        return out

    # ---- checking the guarded tables -----------------------------------------

    def column_problem(self, table, want, optional, what):
        """"" when a guarded table has exactly the columns Hi-Fi expects
        (id:type), else why not. Until Hi-Fi's hook is on a table, anyone
        who can write to it can change its columns, and the hook only judges
        the columns it knows. A table from before 1.0.2 may lack the
        columns in optional; the function handles that."""
        have = []
        names = {}
        for c in table.get("columns", []) or []:
            key = f"{c.get('id', '')}:{c.get('type', '')}"
            have.append(key)
            names[key] = c.get("name", "") or c.get("id", "")
        for w in want:
            if not (w in have) and not (w in optional):
                return (f"Hi-Fi's {what} table is missing a column Hi-Fi "
                        f"needs, or has it as another type, so Setup "
                        f"stopped there. Ask the business owner to remove "
                        f"that table in Workpeg, then run Setup again.")
        for h in have:
            if not (h in want):
                return (f"Hi-Fi's {what} table has a column Hi-Fi didn't "
                        f"make (\"{names[h]}\"), so Setup stopped there. "
                        f"Someone may have changed the table before Hi-Fi's "
                        f"guard was on it. Ask the business owner to remove "
                        f"that table in Workpeg, then run Setup again.")
        return ""

    async def check_tables(self):
        """Check the columns of the two tables that run Hi-Fi's hook, before
        Setup goes on. Returns "" when both are as Hi-Fi made them."""
        if self.rooms_t == "" or self.router_t == "":
            return ""
        rooms = await workpeg.get_table(self.rooms_t)
        problem = self.column_problem(rooms, [
            "room_number:text", "floor:text", "room_type:text",
            "guest_name:text", "status:text", "wifi_username:text",
            "wifi_password:text", "check_in_time:text",
            "check_out_time:text", "validity_hours:number",
            "pending_action:text", "action_arg:text", "protection:text",
            "credential_id:text"],
            ["protection:text", "credential_id:text"], "rooms")
        if problem != "":
            return problem
        router = await workpeg.get_table(self.router_t)
        return self.column_problem(router, [
            "kind:text", "pending_action:text", "identity:text",
            "board:text", "version:text", "uptime:text",
            "devices_json:text", "flags_json:text", "checked_at:text",
            "last_error:text", "last_result:text", "reachable:boolean",
            "cpu_load:number", "free_memory:number", "total_memory:number",
            "router_users:number", "active_sessions:number"],
            [], "router status")

    async def recheck(self):
        if self.busy:
            return
        self.busy = True
        try:
            await self.find()
            self.table_problem = await self.check_tables()
            if self.table_problem == "":
                await self.load()
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.busy = False

    # ---- creating the tables ------------------------------------------------

    def text_cols(self, names):
        return [{"id": n, "name": n, "type": "text",
                 "position": 1000 * (i + 1)} for i, n in enumerate(names)]

    async def get_started(self):
        """Make Hi-Fi's tables. The person who presses this owns them, so
        only the owner or an admin may. Each table is made with its
        permission and hook in place: settings, room types (and the
        protection profiles the function makes later) are 740, written by
        the owner and whoever the owner grants; rooms, history and the
        router status row are 760, and the rooms and router status tables
        answer to Hi-Fi's hook from their first row."""
        if self.creating:
            return
        if not self.can_setup:
            toast("Only the business owner or an admin can set up Hi-Fi.",
                  kind="warning")
            return
        self.creating = True
        try:
            await self.find()
            if self.rooms_t == "":
                await workpeg.create_table({
                    "name": "Hi-Fi rooms", "namespace": ROOMS_NS,
                    "alias": "guest_rooms", "permission": "760",
                    "pre_save_hook": HOOK, "pre_delete_hook": HOOK,
                    "columns": [
                        {"id": "room_number", "name": "Room", "type": "text",
                         "position": 1000, "required": True},
                        {"id": "floor", "name": "Floor", "type": "text",
                         "position": 2000},
                        {"id": "room_type", "name": "Room type",
                         "type": "text", "position": 3000},
                        {"id": "guest_name", "name": "Guest", "type": "text",
                         "position": 4000},
                        {"id": "status", "name": "Status", "type": "text",
                         "position": 5000},
                        {"id": "wifi_username", "name": "WiFi username",
                         "type": "text", "position": 6000},
                        {"id": "wifi_password", "name": "WiFi password",
                         "type": "text", "position": 7000},
                        {"id": "check_in_time", "name": "Checked in",
                         "type": "text", "position": 8000},
                        {"id": "check_out_time", "name": "Checkout due",
                         "type": "text", "position": 9000},
                        {"id": "validity_hours", "name": "Validity (h)",
                         "type": "number", "position": 10000},
                        {"id": "pending_action", "name": "Pending action",
                         "type": "text", "position": 11000},
                        {"id": "action_arg", "name": "Action detail",
                         "type": "text", "position": 12000},
                        {"id": "protection", "name": "Kids' protection",
                         "type": "text", "position": 13000},
                        {"id": "credential_id", "name": "Credential",
                         "type": "text", "position": 14000},
                    ],
                })
            if self.types_t == "":
                await workpeg.create_table({
                    "name": "Hi-Fi room types", "namespace": TYPES_NS,
                    "alias": "room_types", "permission": "740",
                    "columns": [
                        {"id": "name", "name": "Name", "type": "text",
                         "position": 1000, "required": True},
                        {"id": "speed", "name": "Speed tier", "type": "text",
                         "position": 2000},
                        {"id": "rate_limit", "name": "Rate limit (rx/tx)",
                         "type": "text", "position": 3000},
                        {"id": "max_devices", "name": "Max devices",
                         "type": "number", "position": 4000},
                    ],
                })
            if self.creds_t == "":
                await workpeg.create_table({
                    "name": "Hi-Fi credentials", "namespace": CREDS_NS,
                    "alias": "credentials", "permission": "760",
                    "columns": self.text_cols([
                        "room_number", "username", "password", "created_at",
                        "expires_at", "status", "guest_name"]),
                })
            if self.usage_t == "":
                await workpeg.create_table({
                    "name": "Hi-Fi usage snapshots", "namespace": USAGE_NS,
                    "alias": "usage_snapshots", "permission": "760",
                    "columns": [
                        {"id": "room_number", "name": "Room", "type": "text",
                         "position": 1000},
                        {"id": "timestamp", "name": "Time", "type": "text",
                         "position": 2000},
                        {"id": "bytes_in", "name": "Bytes in",
                         "type": "number", "position": 3000},
                        {"id": "bytes_out", "name": "Bytes out",
                         "type": "number", "position": 4000},
                        {"id": "uptime", "name": "Uptime", "type": "text",
                         "position": 5000},
                        {"id": "is_connected", "name": "Connected",
                         "type": "boolean", "position": 6000},
                    ],
                })
            if self.config_t == "":
                await workpeg.create_table({
                    "name": "Hi-Fi configuration", "namespace": CONFIG_NS,
                    "alias": "config", "permission": "740",
                    "columns": self.text_cols([
                        "router_host", "router_username", "router_password",
                        "hotspot_server", "wifi_network",
                        "password_charset", "router_initial_setup",
                        "hotspot_interface"]) + [
                        {"id": "router_port", "name": "router_port",
                         "type": "number", "position": 10000},
                        {"id": "default_checkout_hours",
                         "name": "default_checkout_hours", "type": "number",
                         "position": 11000},
                        {"id": "password_length", "name": "password_length",
                         "type": "number", "position": 12000},
                        {"id": "auto_revoke", "name": "auto_revoke",
                         "type": "boolean", "position": 13000},
                        {"id": "onboarding_complete",
                         "name": "onboarding_complete", "type": "boolean",
                         "position": 14000},
                    ],
                })
            if self.router_t == "":
                made = await workpeg.create_table({
                    "name": "Hi-Fi router status", "namespace": ROUTER_NS,
                    "alias": "router_status", "permission": "760",
                    "pre_save_hook": HOOK,
                    "columns": self.text_cols([
                        "kind", "pending_action", "identity", "board",
                        "version", "uptime", "devices_json", "flags_json",
                        "checked_at", "last_error", "last_result"]) + [
                        {"id": "reachable", "name": "reachable",
                         "type": "boolean", "position": 20000},
                        {"id": "cpu_load", "name": "cpu_load",
                         "type": "number", "position": 21000},
                        {"id": "free_memory", "name": "free_memory",
                         "type": "number", "position": 22000},
                        {"id": "total_memory", "name": "total_memory",
                         "type": "number", "position": 23000},
                        {"id": "router_users", "name": "router_users",
                         "type": "number", "position": 24000},
                        {"id": "active_sessions", "name": "active_sessions",
                         "type": "number", "position": 25000},
                    ],
                })
                # The one status row. The hook lets a row with no command
                # through as it is.
                await workpeg.add_row(made["uuid"], {
                    "data": {"kind": "router", "pending_action": ""},
                    "position": 1000,
                })
            await self.find()
            self.table_problem = await self.check_tables()
            if self.table_problem != "":
                toast(self.table_problem, kind="danger")
            else:
                await self.load()
        except Exception as e:
            await self.find()          # someone may have made it meanwhile
            toast(self.friendly(e.message), kind="danger")
        self.creating = False

    # ---- small helpers ------------------------------------------------------

    def num(self, text, low, high):
        """A whole number from low to high typed in a field, or 0."""
        t = f"{text}".strip()
        if t == "":
            return 0
        n = int(t)
        if n >= low and n <= high:
            return n
        return 0

    def speed_label(self, speed):
        if speed == "basic":
            return "10 Mbps"
        if speed == "fast":
            return "50 Mbps"
        if speed == "premium":
            return "100 Mbps"
        if speed == "unlimited":
            return "Unlimited"
        return "20 Mbps"

    def rate_limit(self, speed):
        """The tier as RouterOS's rx/tx rate-limit. Empty is no limit."""
        if speed == "basic":
            return "10M/10M"
        if speed == "fast":
            return "50M/50M"
        if speed == "premium":
            return "100M/100M"
        if speed == "unlimited":
            return ""
        return "20M/20M"

    def charset_label(self, charset):
        if charset == "lower":
            return "lowercase letters and digits"
        if charset == "letters":
            return "letters only"
        if charset == "digits":
            return "digits only"
        if charset == "symbols":
            return "letters, digits and symbols"
        return "letters and digits"

    def update_sample(self):
        n = self.num(self.pw_length, 6, 32) or 8
        base = "k9mp2vxq7rt4wza3hcne"
        if self.charset == "alnum":
            base = "Xk9mP2vLq7Rt4wZaH3cN"
        elif self.charset == "letters":
            base = "XkmPvLqRtwZaHbNcEfGd"
        elif self.charset == "digits":
            base = "48291573602841739526"
        elif self.charset == "symbols":
            base = "Xk9m!P2v#Lq7=Rt4w%Za"
        self.sample = base[:n]

    def go(self, index):
        if index <= self.step:
            self.step = index

    def back(self):
        if self.step > 0:
            self.step = self.step - 1

    def room_data(self, d):
        """Every rooms column: an update replaces data whole."""
        data = {
            "room_number": d.get("room_number", ""),
            "floor": d.get("floor", ""),
            "room_type": d.get("room_type", ""),
            "guest_name": d.get("guest_name", ""),
            "status": d.get("status", "vacant"),
            "wifi_username": d.get("wifi_username", ""),
            "wifi_password": d.get("wifi_password", ""),
            "check_in_time": d.get("check_in_time", ""),
            "check_out_time": d.get("check_out_time", ""),
            "validity_hours": d.get("validity_hours", 0),
            "pending_action": "",
            "action_arg": "",
        }
        if "protection" in d:
            data["protection"] = d.get("protection", "") or ""
        if "credential_id" in d:
            data["credential_id"] = d.get("credential_id", "") or ""
        return data

    def config_data(self, complete):
        return {
            "router_host": self.host.strip(),
            "router_port": self.num(self.port, 1, 65535) or 443,
            "router_username": self.username.strip(),
            "hotspot_server": self.server.strip() or "all",
            "wifi_network": self.network.strip(),
            "default_checkout_hours": self.num(self.hours, 1, 720) or 72,
            "password_length": self.num(self.pw_length, 6, 32) or 8,
            "password_charset": self.charset,
            "auto_revoke": self.auto_revoke,
            "onboarding_complete": complete,
            "router_initial_setup": self.rs_status,
            "hotspot_interface": self.rs_port,
        }

    async def save_config(self, complete):
        """Write the settings row. The sealed router login in it is the
        function's: it is read fresh and kept as it is, and the write is
        made only if nobody saved the row since that read (If-Match), so
        this never puts back an older login. A change of address, port or
        username makes the saved login stop answering until the password
        is entered again (the function says so)."""
        data = self.config_data(complete)
        if self.config_id == 0:
            data["router_password"] = ""
            made = await workpeg.add_row(self.config_t,
                                         {"data": data, "position": 1000})
            self.config_id = made["id"]
            return
        url = (f"/v1/businesses/{self.biz}/tables/{self.config_t}/rows/"
               f"{self.config_id}/")
        done = False
        for attempt in range(2):
            if not done:
                row = await workpeg.get_row(self.config_t, self.config_id)
                data["router_password"] = \
                    row["data"].get("router_password", "") or ""
                try:
                    await workpeg.patch_protected(
                        url, {"data": data},
                        if_match=row.get("fingerprint", None))
                    done = True
                except Exception as e:
                    # Most often a 409: the function sealed a login
                    # meanwhile. Read again and retry.
                    print(f"settings not saved yet: {e.message}")
        if not done:
            # The last try; a failure here is the caller's to report (the
            # compiled subset has no raise).
            row = await workpeg.get_row(self.config_t, self.config_id)
            data["router_password"] = \
                row["data"].get("router_password", "") or ""
            await workpeg.patch_protected(
                url, {"data": data}, if_match=row.get("fingerprint", None))

    async def send_login(self):
        """The password typed in, sent once in the "set_login" command and
        forgotten here. The function pins the certificate, signs in, makes
        its own limited router user if this is an admin login, seals the
        login into the settings row and tests it. Returns the router status
        row it hands back."""
        typed = self.password
        self.password = ""
        saved = await workpeg.update_row(self.router_t, self.status_id, {
            "data": {"kind": "router", "pending_action": "set_login",
                     "last_result": typed}})
        d = saved["data"]
        if d.get("pending_action", "") != "":
            # Saved without the hook: never leave the password there.
            await workpeg.update_row(self.router_t, self.status_id, {
                "data": {"kind": "router", "pending_action": "",
                         "last_result": ""}})
            return {"reachable": False,
                    "last_error": "Can't reach Hi-Fi right now, so the "
                                  "password was not saved. Please try again "
                                  "in a moment."}
        if d.get("reachable", False):
            self.saved_password = "set"
        return d

    # ---- 1. router ------------------------------------------------------------

    def changed_router(self):
        self.tested = False
        self.test_state = ""

    def set_host(self, value):
        self.host = value
        self.changed_router()

    def set_port(self, value):
        self.port = value
        self.changed_router()

    def set_username(self, value):
        self.username = value
        self.changed_router()

    def set_password(self, value):
        self.password = value
        self.changed_router()

    def set_server(self, value):
        self.server = value
        self.changed_router()

    async def test_connection(self):
        if self.busy:
            return
        if not self.can_setup:
            toast("Only the business owner or an admin can change how Hi-Fi "
                  "reaches the router.", kind="warning")
            return
        if self.host.strip() == "" or self.username.strip() == "":
            toast("Please enter the router's address and username.",
                  kind="warning")
            return
        if self.password == "" and self.saved_password == "":
            toast("Please enter the router's password.", kind="warning")
            return
        if self.num(self.port, 1, 65535) == 0:
            toast("The port should be a number, usually 443.",
                  kind="warning")
            return
        self.busy = True
        self.test_state = ""
        # Two writes, told apart when one fails: saving the details, then
        # the "test" command the function answers.
        try:
            await self.save_config(self.complete)
        except Exception as e:
            self.test_state = "fail"
            self.test_message = (f"Couldn't save the router details. "
                                 f"{self.friendly(e.message)}")
            toast(self.test_message, kind="danger")
            self.busy = False
            return
        try:
            if self.password != "":
                d = await self.send_login()
            else:
                saved = await workpeg.update_row(
                    self.router_t, self.status_id,
                    {"data": {"kind": "router", "pending_action": "test"}})
                d = saved["data"]
            if d.get("pending_action", "") != "":
                self.test_state = "fail"
                self.test_message = ("Can't reach the router right now. "
                                     "Please press Test Connection again "
                                     "in a moment.")
            elif d.get("reachable", False):
                self.test_state = "ok"
                self.tested = True
                self.router_name = d.get("identity", "") or ""
                self.test_message = (
                    f"{d.get('last_result', '')} {d.get('board', '')}, "
                    f"RouterOS {d.get('version', '')}.")
            else:
                self.test_state = "fail"
                self.test_message = d.get("last_error", "") or \
                    "Can't reach the router. Check that it is turned on."
        except Exception as e:
            # A bare 400 here is the API giving up on the function: in dev
            # it waits 8 s, and the first call after a code change spends
            # longer than that rebuilding the Docker image. Hi-Fi's own
            # refusals (not the owner, certificate unreadable) are sentences.
            self.test_state = "fail"
            said = self.friendly(e.message)
            if said == "Something went wrong. Please try again." or \
                    said[:30] == "Can't reach the router right n":
                said = ("Your details are saved, but the router took too "
                        "long to answer. Please enter the password and "
                        "press Test Connection again.")
            self.test_message = said
        if self.test_state == "fail":
            # Errors are toasts, not a box under the form.
            toast(self.test_message, kind="danger")
        self.busy = False

    def router_next(self):
        if not self.tested:
            toast("Please press Test Connection first.", kind="warning")
            return
        self.step = 1

    # ---- 0. router setup ------------------------------------------------------

    def rs_resume(self):
        """The step after the last one saved as done."""
        at = 0
        for i, st in enumerate(self.rs_steps):
            if st["done"] == self.rs_status:
                at = i + 1
        self.rs_show(at)
        if self.rs_status == "ready":
            self.tested = True

    def rs_show(self, index):
        self.rs_step = index
        self.rs_list = [{"title": st["title"],
                         "state": "done" if i < index else
                         ("now" if i == index else "todo")}
                        for i, st in enumerate(self.rs_steps)]
        if index < len(self.rs_steps):
            self.rs_label = ("Check Setup"
                             if self.rs_steps[index]["key"] == "verify"
                             else "Continue")
            self.rs_rows = [{"k": r[0], "v": self.rs_port if r[1] == "PORT"
                             else r[1]}
                            for r in self.rs_steps[index]["rows"]]

    def set_rs_port(self, value):
        self.rs_port = value

    def set_rs_adopt(self, value):
        self.rs_adopt = value

    async def rs_call(self, command):
        """Send one Router Setup command; the step's answer, or None after
        telling the person why not."""
        try:
            saved = await workpeg.update_row(self.router_t, self.status_id, {
                "data": {"kind": "router", "pending_action": command}})
            d = saved["data"]
            if d.get("pending_action", "") != "":
                toast("Can't reach the router right now. Please try again "
                      "in a moment.", kind="danger")
                return None
            return json.loads(d.get("last_result", "") or "{}")
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
            return None

    async def rs_done(self, status):
        """A step worked: save it as the router's progress, then move on."""
        self.rs_status = status
        await self.save_config(False)
        self.rs_show(self.rs_step + 1)

    async def rs_load_ports(self):
        answer = await self.rs_call("rs_ports")
        if answer is None:
            return
        data = answer.get("data", {})
        info = {}
        options = []
        first_free = ""
        for x in data.get("ports", []):
            desc = "Free"
            if x["uplink"]:
                desc = "Internet comes in here: not this one"
            elif x["hotspot"] != "":
                desc = f"Already has guest WiFi ({x['hotspot']})"
            elif x.get("dhcp", "") != "":
                desc = f"Already hands out addresses ({x['dhcp']})"
            elif not x["running"]:
                desc = "Nothing plugged in right now"
            elif first_free == "":
                first_free = x["name"]
            info[x["name"]] = {"uplink": x["uplink"], "hotspot": x["hotspot"],
                               "dhcp": x.get("dhcp", "")}
            options.append({"value": x["name"], "label": x["name"],
                            "desc": desc})
        self.rs_ports = options
        self.rs_port_info = info
        if self.rs_port == "" or self.rs_port not in info:
            self.rs_port = first_free
        self.rs_hotspots = data.get("hotspots", [])
        self.rs_hotspot_options = [{
            "value": h["name"], "label": h["name"],
            "desc": f"on {h['interface']}"
                    + (", switched off" if h["disabled"] else ""),
        } for h in self.rs_hotspots]
        if len(self.rs_hotspots) > 0 and self.rs_adopt == "":
            self.rs_adopt = self.rs_hotspots[0]["name"]

    async def rs_continue(self):
        if self.rs_busy or self.rs_step >= len(self.rs_steps):
            return
        if not self.can_setup:
            toast("Only the business owner or an admin can set up Hi-Fi.",
                  kind="warning")
            return
        key = self.rs_steps[self.rs_step]["key"]
        done = self.rs_steps[self.rs_step]["done"]
        if key == "connect":
            if self.host.strip() == "" or self.username.strip() == "":
                toast("Please enter the router's address and username.",
                      kind="warning")
                return
            if self.password == "" and self.saved_password == "":
                toast("Please enter the router's password.", kind="warning")
                return
            if self.num(self.port, 1, 65535) == 0:
                toast("The port should be a number, usually 443.",
                      kind="warning")
                return
        if key == "ports":
            if self.rs_port != "" and self.rs_port not in self.rs_port_info:
                toast("Hi-Fi hasn't read this router's ports yet. Press "
                      "Look Again first.", kind="warning")
                return
            info = self.rs_port_info.get(self.rs_port, {})
            if self.rs_port == "":
                toast("Please choose the port for guest WiFi.",
                      kind="warning")
                return
            if info.get("uplink", False):
                toast("That port brings the internet in. Please choose "
                      "another one.", kind="warning")
                return
            if info.get("hotspot", "") != "":
                toast("That port already has guest WiFi. Use it above, or "
                      "choose another port.", kind="warning")
                return
            if info.get("dhcp", "") != "":
                toast(f"That port already hands out addresses "
                      f"({info['dhcp']}). Choose another port, or remove "
                      f"that DHCP server on the router and press Look "
                      f"Again.", kind="warning")
                return
        self.rs_busy = True
        try:
            go = True
            if key == "connect":
                # Address, port and username first (the function reads them
                # from the settings row), then the password, sent once.
                await self.save_config(False)
                if self.password != "":
                    d = await self.send_login()
                    if not d.get("reachable", False):
                        go = False
                        toast(d.get("last_error", "") or
                              "Can't reach the router. Check that it is "
                              "turned on.", kind="danger")
            if not go:
                print("router setup: the login didn't work")
            elif key == "ports":
                # Choosing is this step; the router was read on arrival.
                await self.rs_done(done)
            else:
                port = (f":{self.rs_port}"
                        if key in ["address", "dhcp", "server"] else "")
                answer = await self.rs_call(f"rs_{key}{port}")
                if answer is not None:
                    toast(answer.get("message", "") or "Done.",
                          kind="success")
                    if key == "connect":
                        self.rs_router_line = answer.get("message", "")
                    if key == "verify":
                        self.server = "hifi"
                        self.tested = True
                        self.rs_celebrate = True
                    await self.rs_done(done)
                    if key == "connect":
                        await self.rs_load_ports()
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.rs_busy = False

    async def rs_use_existing(self):
        """The router already has guest WiFi: use it, and skip the build."""
        if self.rs_busy or self.rs_adopt == "":
            return
        self.rs_busy = True
        try:
            hs = next((h for h in self.rs_hotspots
                       if h["name"] == self.rs_adopt), None)
            self.server = self.rs_adopt
            self.rs_port = hs["interface"] if hs is not None else ""
            self.rs_status = "ready"
            self.tested = True
            self.rs_celebrate = True
            await self.save_config(False)
            self.rs_show(len(self.rs_steps))
            toast(f"Hi-Fi will use {self.rs_adopt}.", kind="success")
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.rs_busy = False

    async def rs_reload_ports(self):
        if self.rs_busy:
            return
        self.rs_busy = True
        await self.rs_load_ports()
        self.rs_busy = False

    def rs_finish(self):
        """On to the hotel's own setup; its Router step is already done."""
        self.rs_celebrate = False
        self.step = 1

    # ---- 2. room types ------------------------------------------------------

    def add_type(self):
        self.types = self.types + [{"id": 0, "name": "", "orig": "",
                                    "speed": "standard", "devices": "3"}]

    def set_type(self, index, field, value):
        items = []
        for i, t in enumerate(self.types):
            item = {"id": t["id"], "name": t["name"], "orig": t["orig"],
                    "speed": t["speed"], "devices": t["devices"]}
            if i == index:
                item[field] = value
            items.append(item)
        self.types = items

    def remove_type(self, index):
        t = self.types[index]
        if t["id"] != 0:
            used = len([r for r in self.rooms if
                        (r["data"].get("room_type", "") or "").lower()
                        == t["orig"].lower()])
            if used > 0:
                toast(f"{used} room(s) are {t['orig']}. Give them another "
                      f"type first.", kind="warning")
                return
            self.removed_types = self.removed_types + [t["id"]]
        self.types = [x for i, x in enumerate(self.types) if i != index]
        if len(self.types) == 0:
            self.add_type()

    async def save_types(self):
        if self.busy:
            return
        names = []
        for t in self.types:
            name = t["name"].strip()
            if name == "":
                toast("Give every room type a name, or remove the empty "
                      "row.", kind="warning")
                return
            if name.lower() in names:
                toast(f"There are two room types called {name}.",
                      kind="warning")
                return
            if self.num(t["devices"], 1, 50) == 0:
                toast(f"{name}: please choose from 1 to 50 devices.",
                      kind="warning")
                return
            names.append(name.lower())
        self.busy = True
        try:
            for t in self.types:
                name = t["name"].strip()
                data = {"name": name, "speed": t["speed"],
                        "rate_limit": self.rate_limit(t["speed"]),
                        "max_devices": self.num(t["devices"], 1, 50)}
                if t["id"] == 0:
                    await workpeg.add_row(self.types_t, {
                        "data": data, "position": clock.now()})
                else:
                    await workpeg.update_row(self.types_t, t["id"],
                                             {"data": data})
                    if t["orig"] != "" and t["orig"] != name:
                        # A renamed type: its rooms follow the new name, in
                        # the draft, saved with the rooms step.
                        self.retype_draft(t["orig"], name)
            for gone in self.removed_types:
                await workpeg.delete_row(self.types_t, gone)
            await self.load_types()
            self.derive_rooms()
            toast(f"{len(names)} room type(s) saved", kind="success")
            if not self.complete:
                self.step = 2
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
            await self.load_types()
        self.busy = False

    # ---- 3. rooms -----------------------------------------------------------

    def set_one_number(self, value):
        self.one_number = value

    def set_one_floor(self, value):
        self.one_floor = value

    def set_one_type(self, value):
        self.one_type = value

    def set_bulk_from(self, value):
        self.bulk_from = value
        self.update_bulk_hint()

    def set_bulk_to(self, value):
        self.bulk_to = value
        self.update_bulk_hint()

    def set_bulk_floor(self, value):
        self.bulk_floor = value

    def set_bulk_type(self, value):
        self.bulk_type = value

    def update_bulk_hint(self):
        a = self.num(self.bulk_from, 1, 999999)
        b = self.num(self.bulk_to, 1, 999999)
        if a > 0 and b >= a:
            self.bulk_hint = f"Rooms {a} to {b}: {b - a + 1} rooms"
        else:
            self.bulk_hint = ""

    def floor_of(self, number):
        """101 is on floor 1 and 1204 on floor 12: the digits before the
        last two, which is how most hotels number rooms."""
        s = f"{number}"
        if len(s) > 2:
            return s[:len(s) - 2]
        return ""

    def taken(self, number):
        n = f"{number}".strip().lower()
        return any(f"{r['data'].get('room_number', '')}".lower() == n
                   for r in self.rooms)

    def new_room(self, number, floor, kind, position):
        """A draft room: id 0 until it is saved."""
        return {"id": 0, "changed": True, "position": position, "data": {
            "room_number": number, "floor": floor, "room_type": kind,
            "guest_name": "", "status": "vacant", "wifi_username": "",
            "wifi_password": "", "check_in_time": "", "check_out_time": "",
            "validity_hours": 0, "pending_action": "", "action_arg": "",
        }}

    def next_position(self):
        """Rooms list highest position first; a new room goes last, under
        the lowest one so far."""
        low = 1000000
        for r in self.rooms:
            if r["position"] < low:
                low = r["position"]
        return low - 1000

    def touched(self):
        self.rooms_dirty = True
        self.derive_rooms()

    def add_one(self):
        number = self.one_number.strip()
        if number == "":
            toast("Please enter a room number or name.", kind="warning")
            return
        if self.taken(number):
            toast(f"Room {number} is already listed.", kind="warning")
            return
        if self.one_type == "":
            toast("Please pick a room type.", kind="warning")
            return
        floor = self.one_floor.strip() or self.floor_of(number)
        self.rooms = self.rooms + [self.new_room(
            number, floor, self.one_type, self.next_position())]
        self.one_number = ""
        self.touched()

    def add_range(self):
        a = self.num(self.bulk_from, 1, 999999)
        b = self.num(self.bulk_to, 1, 999999)
        if a == 0 or b < a:
            toast("Please enter a range, like 101 to 110.", kind="warning")
            return
        if b - a + 1 > 300:
            toast("Please add up to 300 rooms at a time.", kind="warning")
            return
        if self.bulk_type == "":
            toast("Please pick a room type.", kind="warning")
            return
        batch = []
        skipped = 0
        pos = self.next_position()
        for n in range(a, b + 1):
            number = f"{n}"
            if self.taken(number):
                skipped += 1
            else:
                floor = self.bulk_floor.strip() or self.floor_of(number)
                batch.append(self.new_room(number, floor, self.bulk_type,
                                           pos - len(batch) * 10))
        if len(batch) == 0:
            toast("Every room in that range is already listed.",
                  kind="warning")
            return
        # [*a, *b], not a + b: the compiler turns `list + variable` into
        # JavaScript's +, which makes a string of both lists (SDK 0.163).
        self.rooms = [*self.rooms, *batch]
        self.bulk_from = ""
        self.bulk_to = ""
        self.bulk_hint = ""
        self.touched()
        if skipped:
            toast(f"Skipped {skipped} already listed", kind="info")

    def change_room_type(self, index, value):
        items = []
        for i, r in enumerate(self.rooms):
            if i == index:
                data = self.room_data(r["data"])
                data["room_type"] = value
                items.append({"id": r["id"], "data": data,
                              "position": r["position"], "changed": True})
            else:
                items.append(r)
        self.rooms = items
        self.touched()

    def retype_draft(self, old_name, new_name):
        items = []
        for r in self.rooms:
            if (r["data"].get("room_type", "") or "").lower() == \
                    old_name.lower():
                data = self.room_data(r["data"])
                data["room_type"] = new_name
                items.append({"id": r["id"], "data": data,
                              "position": r["position"], "changed": True})
                self.rooms_dirty = True
            else:
                items.append(r)
        self.rooms = items

    def remove_room(self, index):
        r = self.rooms[index]
        if r["data"].get("guest_name", "") != "":
            toast("That room has a guest. Check them out first.",
                  kind="warning")
            return
        if r["id"] != 0:
            self.removed_rooms = self.removed_rooms + [r["id"]]
        self.rooms = [x for i, x in enumerate(self.rooms) if i != index]
        self.touched()

    def remove_all(self):
        """Every vacant room out of the draft. Saved only with Save; rooms
        with a guest stay."""
        gone = [r["id"] for r in self.rooms
                if r["data"].get("guest_name", "") == "" and r["id"] != 0]
        self.removed_rooms = [*self.removed_rooms, *gone]   # see add_range
        self.rooms = [r for r in self.rooms
                      if r["data"].get("guest_name", "") != ""]
        self.touched()

    async def discard_rooms(self):
        await self.load_rooms()
        toast("Changes discarded", kind="info")

    async def save_rooms(self):
        """Write the draft: deletions, changed rooms, then new ones.

        New rooms go in one bulk call while the table has no hook (first
        setup). Once setup has finished the hook is on, and every saved
        row makes the API wait on the function, so they go one by one: a
        bulk call of many would run past the request's time budget."""
        if self.busy:
            return
        if len(self.rooms) == 0:
            toast("Please add at least one room.", kind="warning")
            return
        if self.n_unknown > 0:
            toast(f"{self.n_unknown} room(s) need a room type. Please "
                  f"pick one for each.", kind="warning")
            return
        if not self.rooms_dirty:
            if not self.complete:
                self.step = 3
            return
        self.busy = True
        doing = ""
        try:
            n = 0
            refused = ""
            for row_id in self.removed_rooms:
                doing = "removing a room"
                problem = await self.remove_room(row_id)
                if problem != "":
                    refused = problem
                n += 1
                self.saving_rooms = f"Removed {n} of " \
                    f"{len(self.removed_rooms)}..."
            for r in self.rooms:
                if r["id"] != 0 and r["changed"]:
                    doing = f"saving room {r['data'].get('room_number', '')}"
                    await workpeg.update_row(self.rooms_t, r["id"],
                                             {"data": self.room_data(
                                                 r["data"])})
            fresh = [{"data": r["data"], "position": r["position"]}
                     for r in self.rooms if r["id"] == 0]
            # One by one: the rooms table answers to Hi-Fi's hook from its
            # first row, and a bulk call of many would run past the
            # request's time budget.
            done = 0
            for r in fresh:
                doing = f"adding room {r['data']['room_number']}"
                await workpeg.add_row(self.rooms_t, r)
                done += 1
                self.saving_rooms = f"Added {done} of {len(fresh)}..."
            self.saving_rooms = ""
            await self.load_rooms()
            if refused != "":
                toast(f"Some rooms weren't removed: {refused}",
                      kind="warning")
            toast(f"{len(self.rooms)} rooms saved", kind="success")
            if not self.complete:
                self.step = 3
        except Exception as e:
            self.saving_rooms = ""
            toast(f"Couldn't finish saving (stopped while {doing}). "
                  f"What was saved is kept; press Save again for the rest.",
                  kind="danger")
            await self.load_rooms()
        self.busy = False

    async def remove_room(self, row_id):
        """Hi-Fi's hook checks first that a manager asked and the room has
        no guest (and takes its WiFi off the router), then the row goes.
        "" when it is gone, else why not, in words for the person.
        A delete answers 204, which the helper may read as JSON: that error
        means it worked."""
        url = (f"/v1/businesses/{self.biz}/tables/{self.rooms_t}/rows/"
               f"{row_id}/")
        try:
            row = await workpeg.get_row(self.rooms_t, row_id)
            d = row["data"]
            data = self.room_data(d)
            data["pending_action"] = "remove_room"
            saved = await workpeg.patch_protected(
                url, {"data": data}, if_match=row.get("fingerprint", None))
            if saved["data"].get("pending_action", "") != "":
                await workpeg.update_row(self.rooms_t, row_id,
                                         {"data": self.room_data(d)})
                return "Can't reach Hi-Fi right now. Please try again."
        except Exception as e:
            return self.friendly(e.message)
        try:
            await workpeg.delete_row(self.rooms_t, row_id)
        except Exception as e:
            if "JSON" not in e.message:
                return self.friendly(e.message)
        return ""

    # ---- 4. preferences -----------------------------------------------------

    def set_hours(self, value):
        self.hours = value

    def set_network(self, value):
        self.network = value

    def set_pw_length(self, value):
        self.pw_length = value
        self.update_sample()

    def set_charset(self, value):
        self.charset = value
        self.update_sample()

    def set_auto_revoke(self, value):
        self.auto_revoke = value

    async def save_prefs(self):
        """In the wizard: saved, on to kids' protection. In Settings: saved."""
        if self.busy:
            return
        if self.num(self.hours, 1, 720) == 0:
            toast("Default checkout should be from 1 to 720 hours.",
                  kind="warning")
            return
        self.busy = True
        try:
            await self.save_config(self.complete)
            if self.complete:
                toast("Preferences saved", kind="success")
            else:
                self.step = 4
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.busy = False

    # ---- 5. kids' protection --------------------------------------------------

    def kids_yes(self):
        self.kids_choice = "yes"

    def set_kid_child(self, value):
        self.kid_child = value

    def set_kid_teen(self, value):
        self.kid_teen = value

    async def finish_with_kids(self):
        picked = []
        if self.kid_child:
            picked.append("child-safe")
        if self.kid_teen:
            picked.append("teen-safe")
        if len(picked) == 0:
            toast("Pick at least one, or choose No, skip.", kind="warning")
            return
        await self.finish(",".join(picked))

    async def skip_kids(self):
        await self.finish("")

    async def finish(self, kids):
        """Setup done: *kids* lists the starter profiles to make ("" for
        none)."""
        if self.busy:
            return
        self.busy = True
        try:
            await self.save_config(True)
            self.complete = True
            self.just_finished = True
            self.step = 5
            toast("Hi-Fi is set up", kind="success")
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        if self.complete and kids != "":
            await self.starter_protection(kids)
        self.busy = False

    async def starter_protection(self, kids):
        """The starter kids' protection profiles picked (*kids*, comma
        separated), made and sent to the router by the function, which
        keeps the starter lists in one place. Sending works in batches, so
        ask again while some are left. Setup is finished either way; Kids &
        Controls offers this again."""
        try:
            pending = f"setup_protection:{kids}"
            for attempt in range(4):
                if pending != "":
                    saved = await workpeg.update_row(
                        self.router_t, self.status_id,
                        {"data": {"kind": "router",
                                  "pending_action": pending}})
                    message = saved["data"].get("last_result", "") or ""
                    pending = "push_protection" if "again" in message else ""
        except Exception as e:
            toast("Hi-Fi is set up, but kids' protection isn't yet. You "
                  "can set it up on the Kids & Controls page.",
                  kind="warning")

    def go_dashboard(self):
        navigate(biz_url("/"))

    def go_controls(self):
        navigate(biz_url("/controls"))

    def set_section(self, key):
        self.section = key

    # ---- clearing what earlier versions left ---------------------------------

    def ask_delete_old(self):
        self.confirm_old = True

    def cancel_delete_old(self):
        self.confirm_old = False

    async def delete_old(self):
        """Delete the tables earlier versions made, rows and all. Only
        those: each is found again by its namespace label just before."""
        if self.deleting_old:
            return
        self.deleting_old = True
        failed = ""
        try:
            await self.find_old()
            before = len(self.old_tables)
            for t in self.old_tables:
                try:
                    await workpeg.delete_table(t["uuid"])
                except Exception as e:
                    # A delete answers 204 with no body, and this SDK's
                    # helper still parses it as JSON: that error means it
                    # worked. Any other is a real refusal.
                    if "JSON" not in e.message:
                        failed = self.friendly(e.message)
            await self.find_old()             # what is really left
            gone = before - len(self.old_tables)
            if len(self.old_tables) == 0:
                toast(f"Deleted {gone} old table(s)", kind="success")
                self.confirm_old = False
            else:
                toast(f"Deleted {gone}, but {len(self.old_tables)} remain: "
                      f"{failed or 'Please try again.'}", kind="danger")
        except Exception as e:
            toast(f"Couldn't delete the old tables. "
                  f"{self.friendly(e.message)}",
                  kind="danger")
            await self.find_old()
        self.deleting_old = False

    # ---- view ---------------------------------------------------------------

    def friendly(self, raw):
        """A failed call's message in words for the front desk. Hi-Fi's own
        sentences come through as they are; the platform's wrapper ("HTTP
        400 Bad Request: ...") is taken off, and network, permission and
        timeout errors become plain advice. (Every page has its own copy:
        the compiled subset has no shared functions.)"""
        text = f"{raw or ''}".strip()
        low = text.lower()
        if "failed to fetch" in low or "networkerror" in low \
                or "load failed" in low or "network request" in low:
            return ("Can't reach Workpeg right now. Check your internet "
                    "connection and try again.")
        code = ""
        rest = text
        if text[:5] == "HTTP ":
            code = text[5:8]
            cut = -1
            for i in range(len(text) - 1):
                if cut == -1 and text[i:i + 2] == ": ":
                    cut = i + 2
            rest = text[cut:] if cut > 0 else ""
            dash = -1
            for i in range(len(rest) - 2):
                if rest[i:i + 3] == " — ":
                    dash = i + 3
            if dash > 0:
                rest = rest[dash:]           # the detail, after the title
        if code == "401" or code == "403":
            return ("You don't have permission to do that here. Ask the "
                    "business owner for access.")
        if code == "404":
            return ("That couldn't be found. It may have been removed; "
                    "please reload the page.")
        if code[:1] == "5":
            return ("Can't reach the router right now. Please try again in "
                    "a moment.")
        rest = rest.strip()
        r = rest.lower()
        # Hi-Fi's own messages are sentences; anything else (a bare status,
        # a column id, a stack trace) is not for the front desk.
        technical = (" " not in rest or "_" in rest or "exception" in r
                     or "traceback" in r or "json" in r or "undefined" in r
                     or "hook" in r or "bad request" in r
                     or "status code" in r)
        if not technical:
            return rest
        if code == "400" and rest == "":
            # A bare 400 is the API giving up on Hi-Fi's router call.
            return ("Can't reach the router right now. Please try again in "
                    "a moment.")
        return "Something went wrong. Please try again."

    def build(self):
        return PageBody(
            Column(
                Container(
                    Row(
                        Icon("archive", size=24,
                             color="var(--color-icon-secondary)"),
                        Expanded(Column(
                            Text("Leftovers from an earlier version",
                                 weight="semibold"),
                            Text(f"{self.old_text}. Hi-Fi no longer uses "
                                 f"them.", variant="muted"),
                            gap=4,
                        )),
                        Button("Delete them", icon="trash",
                               variant="outline-gray", size="sm",
                               on_click=self.ask_delete_old),
                        gap=16, align="center",
                    ),
                    variant="card", padding=16,
                    visible=len(self.old_tables) > 0 and not self.loading,
                ),
                self.body(),
                Modal(
                    Column(
                        Text(f"This permanently deletes {self.old_text} "
                             f"and every row in them. Your current "
                             f"rooms, room types and settings are not "
                             f"touched."),
                        Row(Spacer(),
                            Button("Cancel", variant="outline-gray",
                                   on_click=self.cancel_delete_old),
                            self.delete_old_button(),
                            gap=8),
                        gap=16,
                    ),
                    open=self.confirm_old,
                    on_close=self.cancel_delete_old,
                    title="Delete old tables?",
                ),
                gap=16,
            ),
        )

    def delete_old_button(self):
        if self.deleting_old:
            return Button("Deleting...", disabled=True)
        else:
            return Button("Delete tables", error=True,
                          on_click=self.delete_old)

    def body(self):
        if self.loading:
            return LoadingState("Loading Hi-Fi...")
        elif self.error != "":
            return ErrorState(
                Button("Try again", variant="outline-gray", icon="refresh",
                       on_click=self.retry),
            )
        elif self.table_problem != "":
            return EmptyState(
                "alert-triangle", "Hi-Fi's tables need a look",
                self.table_problem,
                Button("Check again", variant="outline-gray",
                       icon="refresh", on_click=self.recheck),
            )
        elif self.missing and not self.can_setup:
            return self.owner_only("Hi-Fi isn't set up here yet")
        elif self.missing:
            return self.welcome()
        elif self.complete and not self.just_finished:
            return self.settings()
        elif not self.can_setup:
            return self.owner_only("Hi-Fi's setup isn't finished yet")
        elif self.rs_status != "ready" or self.rs_celebrate:
            return self.router_setup()
        else:
            return Wizard(
                Step("Router", self.router_locked()),
                Step("Room types", self.types_step()),
                Step("Rooms", self.rooms_step("wizard")),
                Step("Preferences", self.prefs_step()),
                Step("Kids", self.kids_step()),
                Step("All set", self.done_step()),
                value=self.step, on_change=self.go,
            )

    def owner_only(self, title):
        return EmptyState(
            "lock", title,
            "Only the business owner or an admin can set up Hi-Fi and "
            "connect it to the router. Please ask one of them.",
            Link("Go to the dashboard", href=biz_url("/"),
                 icon="layout-dashboard"),
        )

    # ---- settings -------------------------------------------------------------

    def settings(self):
        return Column(
            PageHeader(
                "settings", "Settings",
                "Change your router, rooms and how WiFi works. Each part "
                "saves on its own.",
                Button("Dashboard", icon="layout-dashboard",
                       variant="outline-gray",
                       on_click=self.go_dashboard),
            ),
            Wrap(
                SizedBox(
                    Container(
                        Column(
                            self.nav_item("router", "router", "Router"),
                            self.nav_item("types", "category", "Room types"),
                            self.nav_item("rooms", "door", "Rooms"),
                            self.nav_item("prefs", "adjustments-horizontal",
                                          "Preferences"),
                            self.nav_item("kids", "mood-kid",
                                          "Kids' protection"),
                            gap=4,
                        ),
                        variant="card", padding=8,
                    ),
                    width=220,
                ),
                Container(
                    self.section_body(),
                    style={"flex": "1", "minWidth": "320px"},
                ),
                spacing=16, run_spacing=16, cross_alignment="start",
            ),
            gap=16,
        )

    def nav_item(self, key, icon, label):
        if self.section == key:
            return Button(label, icon=icon, variant="secondary-color",
                          on_click=lambda: self.set_section(key),
                          style={"width": "100%",
                                 "justifyContent": "flex-start"})
        else:
            return Button(label, icon=icon, variant="ghost-gray",
                          on_click=lambda: self.set_section(key),
                          style={"width": "100%",
                                 "justifyContent": "flex-start"})

    def section_body(self):
        if self.section == "types":
            return self.types_step()
        elif self.section == "rooms":
            return self.rooms_step("settings")
        elif self.section == "prefs":
            return self.prefs_step()
        elif self.section == "kids":
            return self.kids_settings()
        elif not self.can_setup:
            return Column(
                StepIntro("router", "Your router",
                          "How Hi-Fi reaches your MikroTik router."),
                Container(
                    Column(
                        Row(SizedBox(Text("Router", variant="muted"),
                                     width=140),
                            Code(self.host or "—", inline=True), gap=8,
                            align="center"),
                        Row(SizedBox(Text("Username", variant="muted"),
                                     width=140),
                            Code(self.username or "—", inline=True), gap=8,
                            align="center"),
                        Row(SizedBox(Text("Password", variant="muted"),
                                     width=140),
                            Text("Saved" if self.saved_password != ""
                                 else "Not set"), gap=8, align="center"),
                        Text("Only the business owner or an admin can "
                             "change these.", variant="muted"),
                        gap=8, align="start",
                    ),
                    variant="card", padding=16,
                ),
                gap=16,
            )
        else:
            return self.router_step()

    def kids_settings(self):
        return Column(
            StepIntro("mood-kid", "Kids' protection",
                      "Profiles that block sites not right for children, "
                      "given to a guest at check-in."),
            Container(
                Column(
                    Text("Kids' protection has its own page, where you can "
                         "add profiles, change the blocked sites and send "
                         "them to the router.", variant="muted"),
                    Button("Open Kids & Controls", icon="arrow-right",
                           icon_position="right", variant="outline-gray",
                           on_click=self.go_controls),
                    gap=16, align="start",
                ),
                variant="card", padding=16,
            ),
            gap=16,
        )

    def welcome(self):
        return Container(
            Column(
                Container(
                    Icon("wifi", size=32, color="var(--color-brand-primary)"),
                    padding=16,
                    style={"background": "var(--color-brand-primary-subtle)",
                           "borderRadius": "var(--radius)"},
                ),
                Text("Welcome to Hi-Fi", variant="heading"),
                Text("Guest WiFi that sets itself up at check-in: a private "
                     "password per guest, created on your router the moment "
                     "they arrive and gone when they leave.",
                     variant="muted", style={"textAlign": "center"}),
                Wrap(
                    self.feature("key", "A password per guest"),
                    self.feature("id-badge-2", "Printable welcome cards"),
                    self.feature("shield-check", "A security check"),
                    self.feature("sparkles", "Run it by chat with AI"),
                    spacing=16, run_spacing=8,
                ),
                Text("Five short steps: connect your router, describe "
                     "your room types, add your rooms, choose your "
                     "preferences, and kids' protection if you want it.",
                     variant="caption"),
                self.start_button(),
                gap=16, align="center",
            ),
            variant="card", padding=16,
        )

    def feature(self, icon, label):
        return Row(Icon(icon, size=16, color="var(--color-brand-primary)"),
                   Text(label, weight="medium"), gap=8, align="center")

    def start_button(self):
        if self.creating:
            return Button("Setting up...", disabled=True)
        else:
            return Button("Get Started", icon="arrow-right",
                          icon_position="right",
                          on_click=self.get_started)

    # 0 ------------------------------------------------------------------------

    def router_setup(self):
        return Column(
            StepIntro("router", "Set up your router",
                      "Hi-Fi turns your MikroTik router into guest WiFi, one "
                      "step at a time. You can stop and come back: it "
                      "carries on where you left off."),
            Wrap(
                Container(
                    Column(
                        *[self.rs_item(x) for x in self.rs_list],
                        gap=8,
                    ),
                    variant="card", padding=16,
                    style={"width": "260px"},
                ),
                Container(
                    self.rs_screen(),
                    variant="card", padding=16,
                    style={"flex": "1", "minWidth": "320px"},
                ),
                spacing=16, run_spacing=16, cross_alignment="start",
            ),
            gap=16,
        )

    def rs_screen(self):
        if self.rs_step >= len(self.rs_steps):
            return Column(
                Icon("circle-check", size=32,
                     color="var(--color-success-icon)"),
                Text("Your router is ready", variant="heading"),
                Text(f"Guest WiFi runs on {self.rs_port or 'your router'}, "
                     f"server {self.server}. Next, tell Hi-Fi about your "
                     f"rooms.", variant="muted"),
                Button("Continue Setup", icon="arrow-right",
                       icon_position="right", on_click=self.rs_finish),
                gap=8, align="start",
            )
        elif self.rs_steps[self.rs_step]["key"] == "connect":
            return Column(
                Text(self.rs_steps[self.rs_step]["title"],
                     weight="semibold"),
                Text(self.rs_steps[self.rs_step]["detail"], variant="muted"),
                Input(TextInput(value=self.host, on_change=self.set_host,
                                placeholder="192.168.88.1", autofocus=True),
                      label="Router IP address"),
                Wrap(
                    Input(TextInput(value=self.username,
                                    on_change=self.set_username,
                                    placeholder="admin"),
                          label="Admin username"),
                    Input(TextInput(value=self.password,
                                    on_change=self.set_password,
                                    type="password",
                                    placeholder="A password is saved. Leave "
                                                "blank to keep it."
                                    if self.saved_password != "" else ""),
                          label="Admin password",
                          hint="Used once to make Hi-Fi its own limited "
                               "router user. It is not saved."),
                    Input(TextInput(value=self.port, on_change=self.set_port,
                                    type="number", placeholder="443"),
                          label="Port", hint="443 unless www-ssl moved"),
                    spacing=16, run_spacing=8,
                ),
                Row(Spacer(), self.rs_button("Connect"), gap=8),
                gap=16,
            )
        elif self.rs_steps[self.rs_step]["key"] == "ports":
            return Column(
                Text(self.rs_router_line, weight="medium",
                     visible=self.rs_router_line != ""),
                Container(
                    Column(
                        Text("Your router already has guest WiFi",
                             weight="semibold"),
                        Text("Hi-Fi can use it as it is, and skip the rest "
                             "of Router Setup.", variant="muted"),
                        Select(options=self.rs_hotspot_options,
                               value=self.rs_adopt,
                               on_change=self.set_rs_adopt,
                               label="Guest WiFi to use"),
                        self.rs_adopt_button(),
                        gap=8, align="start",
                    ),
                    variant="card", padding=16,
                    visible=len(self.rs_hotspots) > 0,
                ),
                Text(self.rs_steps[self.rs_step]["title"],
                     weight="semibold"),
                Text(self.rs_steps[self.rs_step]["detail"], variant="muted"),
                Select(options=self.rs_ports, value=self.rs_port,
                       on_change=self.set_rs_port, label="Guest port",
                       hint="Not the one your internet comes in on"),
                Row(Button("Look Again", icon="refresh",
                           variant="outline-gray",
                           on_click=self.rs_reload_ports),
                    Spacer(), self.rs_button("Continue"), gap=8),
                gap=16,
            )
        else:
            return Column(
                Text(self.rs_steps[self.rs_step]["title"],
                     weight="semibold"),
                Text(self.rs_steps[self.rs_step]["detail"], variant="muted"),
                Text("Hi-Fi will set:", variant="caption"),
                Column(
                    *[Row(SizedBox(Text(x["k"], variant="muted"), width=140),
                          Code(x["v"], inline=True), gap=8, align="center")
                      for x in self.rs_rows],
                    gap=8,
                ),
                Row(Spacer(),
                    self.rs_button(self.rs_label),
                    gap=8),
                gap=16,
            )

    def rs_item(self, x):
        if x["state"] == "done":
            return Row(Icon("circle-check", size=16,
                            color="var(--color-success-icon)"),
                       Text(x["title"]), gap=8, align="center")
        elif x["state"] == "now":
            return Row(Icon("circle-dot", size=16,
                            color="var(--color-brand-primary)"),
                       Text(x["title"], weight="semibold"), gap=8,
                       align="center")
        else:
            return Row(Icon("circle", size=16,
                            color="var(--color-icon-tertiary)"),
                       Text(x["title"], variant="muted"), gap=8,
                       align="center")

    def rs_button(self, label):
        if self.rs_busy:
            return Button("Working…", disabled=True)
        else:
            return Button(label, icon="arrow-right", icon_position="right",
                          on_click=self.rs_continue)

    def rs_adopt_button(self):
        if self.rs_busy:
            return Button("Working…", disabled=True)
        else:
            return Button("Use This One", icon="check",
                          variant="outline-gray",
                          on_click=self.rs_use_existing)

    def router_locked(self):
        """The wizard's Router step, once Router Setup has done it: what it
        collected, locked. Settings can change it later."""
        return Column(
            StepIntro("router", "Your router",
                      "Set up in Router Setup. You can change these later "
                      "in Settings."),
            Container(
                Column(
                    Row(SizedBox(Text("Router", variant="muted"), width=140),
                        Code(self.host, inline=True), gap=8, align="center"),
                    Row(SizedBox(Text("Username", variant="muted"),
                                 width=140),
                        Code(self.username, inline=True), gap=8,
                        align="center"),
                    Row(SizedBox(Text("Guest WiFi", variant="muted"),
                                 width=140),
                        Code(self.server, inline=True), gap=8,
                        align="center"),
                    Row(SizedBox(Text("Guest port", variant="muted"),
                                 width=140),
                        Code(self.rs_port or "—", inline=True), gap=8,
                        align="center"),
                    Tag("Locked", tone="neutral", icon="lock", size="sm"),
                    gap=8, align="start",
                ),
                variant="card", padding=16,
            ),
            Row(Spacer(),
                Button("Continue", icon="arrow-right", icon_position="right",
                       on_click=self.router_next),
                gap=8),
            gap=16,
        )

    # 1 ------------------------------------------------------------------------

    def router_step(self):
        return Column(
            StepIntro("router", "Connect your router",
                      "Hi-Fi gives each guest their own WiFi password on "
                      "your MikroTik router."),
            Container(
                Column(
                    Input(TextInput(value=self.host, on_change=self.set_host,
                                    placeholder="192.168.88.1",
                                    autofocus=True),
                          label="Router host or IP"),
                    Wrap(
                        Input(TextInput(value=self.port,
                                        on_change=self.set_port,
                                        type="number", placeholder="443"),
                              label="Port", hint="443 unless www-ssl moved"),
                        Input(TextInput(value=self.username,
                                        on_change=self.set_username,
                                        placeholder="admin"),
                              label="Admin username"),
                        Input(TextInput(value=self.password,
                                        on_change=self.set_password,
                                        type="password",
                                        placeholder="A password is saved. "
                                                    "Leave blank to keep it."
                                        if self.saved_password != "" else ""),
                              label="Admin password",
                              hint="Used once to make Hi-Fi its own limited "
                                   "router user. It is not saved."),
                        spacing=16, run_spacing=16,
                    ),
                    Input(TextInput(value=self.server,
                                    on_change=self.set_server,
                                    placeholder="all"),
                          label="Hotspot server",
                          hint="Leave this as \"all\" unless the person who "
                               "set up your router says otherwise."),
                    gap=16,
                ),
                variant="card", padding=16,
            ),
            Container(
                Row(
                    Icon("circle-check", size=24,
                         color="var(--color-success-icon)"),
                    Column(Text("Connected", weight="semibold"),
                           Text(self.test_message, variant="muted"), gap=4),
                    gap=16, align="center",
                ),
                variant="card", padding=16,
                style={"background": "var(--color-success-bg)",
                       "borderColor": "var(--color-success-border)"},
                visible=self.test_state == "ok",
            ),
            Row(
                Spacer(),
                self.router_buttons(),
                gap=8, align="center",
            ),
            gap=16,
        )

    def router_buttons(self):
        if self.busy:
            return Button("Testing...", disabled=True)
        elif self.complete:
            return Button("Save and Test", icon="plug-connected",
                          on_click=self.test_connection)
        elif self.tested:
            return Row(
                Button("Test Again", icon="plug-connected",
                       variant="outline-gray", on_click=self.test_connection),
                Button("Continue", icon="arrow-right", icon_position="right",
                       on_click=self.router_next),
                gap=8,
            )
        else:
            return Button("Test Connection", icon="plug-connected",
                          on_click=self.test_connection)

    # 2 ------------------------------------------------------------------------

    def types_step(self):
        return Column(
            StepIntro("category", "Set up your room types",
                      "Your own names, like Deluxe, Ocean View or Standard "
                      "Twin. Each sets the WiFi speed and how many devices "
                      "a guest can connect."),
            Container(
                Column(
                    *[self.type_row(i, t) for i, t in enumerate(self.types)],
                    Button("Add room type", icon="plus",
                           variant="outline-gray", on_click=self.add_type),
                    gap=16, align="start",
                ),
                variant="card", padding=16,
            ),
            Row(
                Button("Back", icon="arrow-left", variant="outline-gray",
                       on_click=self.back,
                       visible=not self.complete),
                Spacer(),
                self.types_button(),
                gap=8, align="center",
            ),
            gap=16,
        )

    def type_row(self, i, t):
        return Wrap(
            SizedBox(
                Input(TextInput(value=t["name"],
                                on_change=lambda v: self.set_type(i, "name",
                                                                  v),
                                placeholder="Deluxe", key=f"type-name-{i}"),
                      label="Room type"),
                width=260,
            ),
            SizedBox(
                Select(options=[
                    {"value": "basic", "label": "Basic", "desc": "10 Mbps"},
                    {"value": "standard", "label": "Standard",
                     "desc": "20 Mbps"},
                    {"value": "fast", "label": "Fast", "desc": "50 Mbps"},
                    {"value": "premium", "label": "Premium",
                     "desc": "100 Mbps"},
                    {"value": "unlimited", "label": "Unlimited",
                     "desc": "No speed cap"},
                ], value=t["speed"],
                    on_change=lambda v: self.set_type(i, "speed", v),
                    label="WiFi speed",
                    hint="How fast the guest's internet will be",
                    key=f"type-speed-{i}"),
                width=220,
            ),
            SizedBox(
                Input(TextInput(value=t["devices"],
                                on_change=lambda v: self.set_type(
                                    i, "devices", v),
                                type="number", placeholder="3",
                                key=f"type-devices-{i}"),
                      label="Max devices",
                      hint="Phones, laptops and tablets at once"),
                width=120,
            ),
            Button("", icon="trash", variant="ghost-gray",
                   aria_label="Remove room type", title="Remove",
                   on_click=lambda: self.remove_type(i)),
            spacing=16, run_spacing=8,
        )

    def types_button(self):
        if self.busy:
            return Button("Saving...", disabled=True)
        elif self.complete:
            return Button("Save Room Types", icon="device-floppy",
                          on_click=self.save_types)
        else:
            return Button("Save and Continue", icon="arrow-right",
                          icon_position="right", on_click=self.save_types)

    # 3 ------------------------------------------------------------------------

    def rooms_step(self, which):
        return Column(
            StepIntro("door", "Add your rooms",
                      "One at a time, or a whole floor in one go."),
            Wrap(
                Container(
                    Column(
                        Text("Add a range", weight="semibold"),
                        Wrap(
                            SizedBox(Input(TextInput(
                                value=self.bulk_from,
                                on_change=self.set_bulk_from, type="number",
                                placeholder="101"), label="From"),
                                width=110),
                            SizedBox(Input(TextInput(
                                value=self.bulk_to,
                                on_change=self.set_bulk_to, type="number",
                                placeholder="110"), label="To"), width=110),
                            SizedBox(Input(TextInput(
                                value=self.bulk_floor,
                                on_change=self.set_bulk_floor,
                                placeholder="auto"), label="Floor"),
                                width=90),
                            spacing=8, run_spacing=8,
                        ),
                        Select(options=self.type_options,
                               value=self.bulk_type,
                               on_change=self.set_bulk_type,
                               label="Room type"),
                        Text(self.bulk_hint or "Floor blank: 101 goes on "
                             "floor 1, 1204 on floor 12.",
                             variant="caption"),
                        Button("Add rooms", icon="stack-2",
                               variant="outline-gray",
                               on_click=self.add_range),
                        gap=16, align="start",
                    ),
                    variant="card", padding=16,
                    style={"flex": "1", "minWidth": "300px"},
                ),
                Container(
                    Column(
                        Text("Add one room", weight="semibold"),
                        Wrap(
                            SizedBox(Input(TextInput(
                                value=self.one_number,
                                on_change=self.set_one_number,
                                placeholder="101 or Garden Villa"),
                                label="Room number or name"), width=200),
                            SizedBox(Input(TextInput(
                                value=self.one_floor,
                                on_change=self.set_one_floor,
                                placeholder="auto"), label="Floor"),
                                width=90),
                            spacing=8, run_spacing=8,
                        ),
                        Select(options=self.type_options,
                               value=self.one_type,
                               on_change=self.set_one_type,
                               label="Room type"),
                        Text("Names work too, for villas and suites.",
                             variant="caption"),
                        Button("Add room", icon="plus",
                               variant="outline-gray", on_click=self.add_one),
                        gap=16, align="start",
                    ),
                    variant="card", padding=16,
                    style={"flex": "1", "minWidth": "300px"},
                ),
                spacing=16, run_spacing=16,
            ),
            self.rooms_preview(which),
            Row(
                Button("Back", icon="arrow-left", variant="outline-gray",
                       on_click=self.back,
                       visible=not self.complete),
                Spacer(),
                Text(self.saving_rooms, variant="muted",
                     visible=self.saving_rooms != ""),
                Button("Discard changes", variant="outline-gray",
                       on_click=self.discard_rooms,
                       visible=self.rooms_dirty and not self.busy),
                self.save_rooms_button(),
                gap=8, align="center",
            ),
            gap=16,
        )

    def save_rooms_button(self):
        if self.busy:
            return Button("Saving rooms...", disabled=True)
        elif self.complete and self.rooms_dirty:
            return Button("Save Rooms", icon="device-floppy",
                          on_click=self.save_rooms)
        elif self.complete:
            return Button("All saved", icon="check", disabled=True)
        elif self.rooms_dirty:
            return Button("Save Rooms and Continue", icon="device-floppy",
                          on_click=self.save_rooms)
        else:
            return Button("Continue", icon="arrow-right",
                          icon_position="right", on_click=self.save_rooms)

    def rooms_preview(self, which):
        if len(self.room_view) == 0:
            return EmptyState(
                "door", "No rooms yet",
                "Add a range above, like 101 to 110, to fill a floor.",
                Text("Rooms appear here as you add them, and are saved "
                     "when you press Save.", variant="caption"),
            )
        else:
            return Table(
                TableHeader(
                    TableCell(title="Room"),
                    TableCell(title="Floor"),
                    TableCell(title="Room type"),
                    TableCell(title="Change type"),
                    TableCell(title=""),
                ),
                *[TableRow(
                    TableCell(Row(
                        Text(v["room"], weight="medium"),
                        Tag("New", tone="info", size="sm",
                            visible=v["new"]),
                        gap=8, align="center")),
                    TableCell(title=v["floor"]),
                    TableCell(RoomTypeBadge(v["type"], v["tone"])),
                    TableCell(Select(
                        options=self.type_options, value=v["type"],
                        on_change=lambda val: self.change_room_type(
                            v["i"], val),
                        key=f"room-type-{v['i']}")),
                    TableCell(Button(
                        "", icon="trash", variant="ghost-gray", size="sm",
                        aria_label="Remove room", title="Remove room",
                        on_click=lambda: self.remove_room(v["i"]),
                        visible=v["vacant"])),
                ) for v in self.room_view],
                toolbar=Row(
                    Text(f"{len(self.room_view)} rooms", weight="semibold"),
                    Tag(f"{self.n_unknown} need a type", tone="critical",
                        size="sm", visible=self.n_unknown > 0),
                    Tag("Unsaved changes", tone="warning", size="sm",
                        dot=True, visible=self.rooms_dirty),
                    Spacer(),
                    Button("Remove all", icon="trash",
                           variant="outline-gray", size="sm",
                           on_click=self.remove_all,
                           visible=self.n_vacant > 0),
                    gap=8, align="center",
                ),
                page_size=25,
                key=f"setup-rooms-{which}",
            )

    # 4 ------------------------------------------------------------------------

    def prefs_step(self):
        return Column(
            StepIntro("adjustments-horizontal", "Preferences",
                      "How long a stay lasts, what passwords look like, and "
                      "what checkout does."),
            Container(
                Column(
                    Text("Stays", weight="semibold"),
                    Wrap(
                        SizedBox(Input(TextInput(
                            value=self.hours, on_change=self.set_hours,
                            type="number", placeholder="72"),
                            label="Default checkout (hours)",
                            hint="72 is three nights"), width=220),
                        SizedBox(Input(TextInput(
                            value=self.network, on_change=self.set_network,
                            placeholder="Grand-Hotel-Guest"),
                            label="Guest WiFi network name",
                            hint="Printed on welcome cards"), width=300),
                        spacing=16, run_spacing=16,
                    ),
                    gap=16,
                ),
                variant="card", padding=16,
            ),
            Container(
                Column(
                    Text("Passwords", weight="semibold"),
                    Wrap(
                        SizedBox(Select(options=[
                            {"value": "6", "label": "6 characters"},
                            {"value": "8", "label": "8 characters"},
                            {"value": "10", "label": "10 characters"},
                            {"value": "12", "label": "12 characters"},
                            {"value": "16", "label": "16 characters"},
                        ], value=self.pw_length, on_change=self.set_pw_length,
                            label="Length"), width=200),
                        SizedBox(Select(options=[
                            {"value": "lower",
                             "label": "Lowercase letters and digits",
                             "desc": "No Shift key needed, no look-alikes"},
                            {"value": "alnum", "label": "Letters and digits",
                             "desc": "No look-alikes like 0/O or 1/l"},
                            {"value": "letters", "label": "Letters only",
                             "desc": "Easiest to read aloud"},
                            {"value": "digits", "label": "Digits only",
                             "desc": "Easiest to type on a TV or phone"},
                            {"value": "symbols", "label": "With symbols",
                             "desc": "Strongest"},
                        ], value=self.charset, on_change=self.set_charset,
                            label="Characters"), width=300),
                        spacing=16, run_spacing=16,
                    ),
                    Row(
                        Text("A password will look like", variant="muted"),
                        Code(self.sample, inline=True),
                        gap=8, align="center",
                    ),
                    Container(
                        Row(
                            Icon("letter-case-lower", size=20,
                                 color="var(--color-icon-secondary)"),
                            Expanded(Text(
                                f"{self.n_upper} current guest password(s) "
                                f"have capital letters. Lowercase them on "
                                f"the router and their cards: the guest "
                                f"types the same password, minus capitals.",
                                variant="muted")),
                            self.sweep_button(),
                            gap=16, align="center",
                        ),
                        variant="card", padding=16,
                        visible=self.n_upper > 0,
                    ),
                    gap=16,
                ),
                variant="card", padding=16,
            ),
            Container(
                Column(
                    Text("Checkout", weight="semibold"),
                    Switch(checked=self.auto_revoke,
                           on_change=self.set_auto_revoke,
                           label="Turn off WiFi at checkout",
                           description="If this is off, a guest who checks "
                                       "out keeps WiFi until their time runs "
                                       "out: handy in the lobby or on the "
                                       "way to the airport."),
                    gap=16,
                ),
                variant="card", padding=16,
            ),
            Row(
                Button("Back", icon="arrow-left", variant="outline-gray",
                       on_click=self.back,
                       visible=not self.complete),
                Spacer(),
                self.prefs_button(),
                gap=8, align="center",
            ),
            gap=16,
        )

    def sweep_button(self):
        if self.sweeping:
            return Button("Lowercasing...", disabled=True, size="sm")
        else:
            return Button("Make them lowercase", icon="letter-case-lower",
                          variant="outline-gray", size="sm",
                          on_click=self.lowercase_sweep)

    async def lowercase_sweep(self):
        """Ask the function to lowercase every current guest's password. It
        works in batches inside the hook's deadline, so ask again while it
        says some are left (a few rounds at most)."""
        if self.sweeping or self.status_id == 0:
            return
        self.sweeping = True
        try:
            message = ""
            done = False                 # the subset has no `break`
            for attempt in range(5):
                if not done:
                    saved = await workpeg.update_row(
                        self.router_t, self.status_id,
                        {"data": {"kind": "router",
                                  "pending_action": "lowercase_sweep"}})
                    d = saved["data"]
                    if d.get("pending_action", "") != "":
                        message = ""
                        done = True
                        toast("Can't reach the router right now. Please try "
                              "again in a moment.", kind="danger")
                    else:
                        message = d.get("last_result", "") or ""
                        done = "left" not in message
            if message != "":
                toast(message, kind="success")
            self.charset = "lower"
            self.update_sample()
            await self.load_rooms()
        except Exception as e:
            toast(f"Couldn't lowercase the passwords. "
                  f"{self.friendly(e.message)}",
                  kind="danger")
        self.sweeping = False

    def prefs_button(self):
        if self.busy:
            return Button("Saving...", disabled=True)
        elif self.complete:
            return Button("Save Preferences", icon="device-floppy",
                          on_click=self.save_prefs)
        else:
            return Button("Save and Continue", icon="arrow-right",
                          icon_position="right", on_click=self.save_prefs)

    # 5 ------------------------------------------------------------------------

    def kids_step(self):
        return Column(
            StepIntro("mood-kid", "Kids' protection",
                      "Hi-Fi can block sites that are not right for "
                      "children, for the guests you choose at check-in."),
            Container(
                Column(
                    Text("Do you want to add parental control options right "
                         "now?", weight="semibold"),
                    Text("You can always add them later on the Kids & "
                         "Controls page.", variant="muted"),
                    Wrap(
                        self.kids_yes_button(),
                        self.skip_button(),
                        spacing=8, run_spacing=8,
                    ),
                    gap=16, align="start",
                ),
                variant="card", padding=16,
            ),
            Container(
                Column(
                    Text("Which do you want to offer?", weight="semibold"),
                    Switch(checked=self.kid_child,
                           on_change=self.set_kid_child,
                           label="Child Safe",
                           description="Blocks adult sites, social media, "
                                       "gambling and dating. For younger "
                                       "children."),
                    Switch(checked=self.kid_teen,
                           on_change=self.set_kid_teen,
                           label="Teen Safe",
                           description="Blocks adult sites and gambling. "
                                       "For teenagers."),
                    Text("At check-in, tick \"This WiFi is for a child\" to "
                         "give a guest one. Everyone else's WiFi stays "
                         "unrestricted. You can change the blocked sites "
                         "later.", variant="caption"),
                    gap=16,
                ),
                variant="card", padding=16,
                visible=self.kids_choice == "yes",
            ),
            Row(
                Button("Back", icon="arrow-left", variant="outline-gray",
                       on_click=self.back),
                Spacer(),
                self.kids_finish_button(),
                gap=8, align="center",
            ),
            gap=16,
        )

    def kids_yes_button(self):
        if self.kids_choice == "yes":
            return Button("Yes", icon="check", variant="secondary-color",
                          on_click=self.kids_yes)
        else:
            return Button("Yes", icon="check",
                          on_click=self.kids_yes)

    def skip_button(self):
        if self.busy:
            return Button("No, skip", variant="outline-gray",
                          disabled=True)
        else:
            return Button("No, skip", icon="player-skip-forward",
                          variant="outline-gray",
                          on_click=self.skip_kids)

    def kids_finish_button(self):
        if self.busy:
            return Button("Finishing...", disabled=True,
                          visible=self.kids_choice == "yes")
        else:
            return Button("Set Up and Finish", icon="check",
                          on_click=self.finish_with_kids,
                          visible=self.kids_choice == "yes")

    # 6 ------------------------------------------------------------------------

    def done_step(self):
        return Column(
            Container(
                Column(
                    Icon("circle-check", size=48,
                         color="var(--color-success-icon)"),
                    Text("You're all set", variant="heading"),
                    Text("Hi-Fi is ready to hand out WiFi. Here is what it "
                         "will use; you can change any of it in Settings.",
                         variant="muted", style={"textAlign": "center"}),
                    gap=8, align="center",
                ),
                variant="card", padding=16,
            ),
            Wrap(
                StatCard("router", "Router", self.host,
                         self.router_name or f"port {self.port}", Text("")),
                StatCard("category", "Room types",
                         f"{len(self.type_options)}",
                         ", ".join([t["label"] for t in self.type_options]),
                         Text("")),
                StatCard("door", "Rooms", f"{len(self.room_view)}",
                         f"floors {self.floors_text}"
                         if self.floors_text != "" else "no floors set",
                         Text("")),
                StatCard("adjustments-horizontal", "Preferences",
                         f"{self.hours}h stays",
                         f"{self.pw_length}-character passwords · "
                         f"WiFi {'off' if self.auto_revoke else 'kept on'} "
                         f"at checkout", Text("")),
                spacing=16, run_spacing=16,
            ),
            Row(Spacer(),
                Button("Go to Dashboard", icon="arrow-right",
                       icon_position="right",
                       on_click=self.go_dashboard)),
            gap=16,
        )
