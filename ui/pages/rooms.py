"""Rooms: every room, and every front-desk action on it, by hand.

An action saves the room's row through the Tables API with
`pending_action` set ("check_in", "check_out", "rotate", "revoke_wifi",
"extend", "transfer", "protect", "remove_room"). Hi-Fi's pre-save hook
decides on the row as it is stored, not on this page's copy, does the router
work during that save and hands back the new row, with a sentence for the
toast in `action_arg`. A refusal (room taken, router down, setup unfinished,
not a manager) comes back as the save's error and is shown as one.

Each command is sent with If-Match set to the row's fingerprint as this page
read it, so a command made from an old copy (an "Add More Time" on a room
someone just checked out) is refused instead of undoing the newer change.

Room passwords are stored scrambled (see plain()) so they don't show up in
search; this page unscrambles them for the front desk.
"""
from workpeg import *

from components import (
    EmptyState, ErrorState, LoadingState, PageBody, PageHeader,
    ProtectionBadge, RoomTypeBadge, Roomy, StatusBadge,
)

ROOMS_NS = "hifi-guest-rooms"
ROUTER_NS = "hifi-router"
TYPES_NS = "hifi-room-types"
CONFIG_NS = "hifi-config"
PROTECTION_NS = "hifi-protection"
POLL_MS = 60000
# The characters a room password can use, in the order the function's
# scramble() counts them (chr 33 to 126). The compiled subset has no chr().
PRINTABLE = ("!\"#$%&'()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ"
             "[\\]^_`abcdefghijklmnopqrstuvwxyz{|}~")


class RoomsPage(App):
    biz = State("")
    rooms_t = State("")
    router_t = State("")
    types_t = State("")
    config_t = State("")
    type_specs = State({})
    type_options = State([])
    prot_t = State("")
    protect_options = State([])    # protections a child can be given
    protect_all = State([])        # and "No protection", for reassigning
    stay_options = State([])
    status_id = State(0)
    rows = State([])
    devices = State({})
    view = State([])
    shown = State([])
    floor_options = State([])
    vacant_options = State([])
    default_hours = State("72")
    loading = State(True)
    error = State("")
    needs_setup = State(False)
    syncing = State(False)
    busy = State(False)

    query = State("")
    floor = State("all")
    status_filter = State("all")
    reveal = State(False)
    n_occupied = State(0)
    n_overdue = State(0)

    dialog = State("")
    dialog_title = State("")
    target_id = State(0)
    target_room = State("")
    target_guest = State("")
    checkin_room = State("")
    guest_name = State("")
    hours = State("72")
    room_type = State("")
    extra = State("24")
    transfer_to = State("")
    for_child = State(False)
    child_profile = State("")
    protect_choice = State("")

    async def on_mount(self):
        biz = route.business_id                   # before the first await
        set_title("Hi-Fi · Rooms")
        on_table_change(self.changed)
        set_interval(self.poll, POLL_MS)
        await self.settle()           # first draw done; see settle()
        self.biz = biz
        store.page_title = "Rooms"
        await self.load()

    async def settle(self):
        """Wait one tick. A state change while the page's first draw is
        still running re-renders the shell, which clears the outlet, and the
        runtime then refuses to redraw this page into it (it is mid-render),
        so the page stays blank until a reload. Every on_mount awaits this
        before it changes any state."""
        return None

    async def changed(self, event):
        if event["table"] == "" or event["table"] == self.rooms_t or \
                event["table"] == self.router_t:
            await self.load()

    # ---- data -----------------------------------------------------------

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

    async def find(self):
        self.rooms_t = self.pick(await workpeg.get_tables(ROOMS_NS))
        self.router_t = self.pick(await workpeg.get_tables(ROUTER_NS))
        self.types_t = self.pick(await workpeg.get_tables(TYPES_NS))
        self.config_t = self.pick(await workpeg.get_tables(CONFIG_NS))
        self.prot_t = self.pick(await workpeg.get_tables(PROTECTION_NS))
        self.needs_setup = self.rooms_t == "" or self.router_t == ""

    async def load(self):
        try:
            if self.rooms_t == "" or self.router_t == "":
                await self.find()
            if not self.needs_setup:
                self.rows = await workpeg.get_rows(self.rooms_t, limit=500)
                srows = await workpeg.get_rows(self.router_t, limit=1)
                if len(srows) > 0:
                    self.status_id = srows[0]["id"]
                    self.devices = json.loads(
                        srows[0]["data"].get("devices_json", "") or "{}")
                if self.config_t != "":
                    cfg = await workpeg.get_rows(self.config_t, limit=1)
                    if len(cfg) > 0:
                        h = cfg[0]["data"].get("default_checkout_hours", 72)
                        self.default_hours = f"{h or 72}"
                if self.types_t != "":
                    self.read_types(
                        await workpeg.get_rows(self.types_t, limit=200))
                if self.prot_t != "":
                    self.read_protections(
                        await workpeg.get_rows(self.prot_t, limit=100))
                self.stay_options = self.stays(self.default_hours)
                self.derive()
            self.error = ""
        except Exception as e:
            if self.error != self.friendly(e.message):      # once per new error
                toast(self.friendly(e.message), kind="danger")
            self.error = self.friendly(e.message)
        self.loading = False

    async def retry(self):
        self.loading = True
        await self.load()

    async def poll(self):
        """Ask the function for fresh device counts from the router."""
        if self.syncing or self.needs_setup or self.status_id == 0:
            return
        self.syncing = True
        try:
            saved = await workpeg.update_row(self.router_t, self.status_id, {
                "data": {"kind": "router", "pending_action": "sync"},
            })
            self.devices = json.loads(
                saved["data"].get("devices_json", "") or "{}")
            self.rows = await workpeg.get_rows(self.rooms_t, limit=500)
            self.derive()
        except Exception as e:
            print(f"router sync failed: {e.message}")
        self.syncing = False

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

    def ms(self, value):
        if value:
            return dates.to_epoch(value[:19], "UTC")
        return 0

    def read_types(self, rows):
        """The hotel's room types, oldest first: each one's device cap and
        badge colour by name, and the check-in form's options."""
        specs = {}
        options = []
        for i, r in enumerate(rows[::-1]):
            d = r["data"]
            name = d.get("name", "") or ""
            if name != "":
                devices = d.get("max_devices", 1) or 1
                rate = d.get("rate_limit", "") or ""
                specs[name.lower()] = {"name": name, "devices": devices,
                                       "tone": len(options) % 6}
                options.append({
                    "value": name, "label": name,
                    "desc": f"{rate or 'No speed cap'} · {devices} devices"})
        self.type_specs = specs
        self.type_options = options

    def pretty(self, key):
        """child-safe -> Child Safe, without .split() or .title()."""
        out = ""
        up = True
        for ch in key:
            if ch == "-":
                out = out + " "
                up = True
            elif up:
                out = out + ch.upper()
                up = False
            else:
                out = out + ch
        return out

    def read_protections(self, rows):
        kids = []
        for r in rows[::-1]:
            key = r["data"].get("profile_name", "") or ""
            sites = r["data"].get("blocked_domains", "") or ""
            if key != "" and key != "unrestricted" and sites != "":
                kids.append({"value": key, "label": self.pretty(key),
                             "desc": r["data"].get("description", "") or ""})
        self.protect_options = kids
        self.protect_all = [{"value": "unrestricted",
                             "label": "No protection",
                             "desc": "Nothing blocked"}] + kids

    def stays(self, usual):
        """How long WiFi lasts, in nights a front desk thinks in. Values
        are hours; the hotel's usual stay is always one of them."""
        options = [{"value": "12", "label": "Today only (12 hours)"}]
        for n in range(1, 15):
            options.append({"value": f"{n * 24}",
                            "label": "1 night" if n == 1 else f"{n} nights"})
        if not any(o["value"] == usual for o in options):
            options.append({"value": usual, "label": f"{usual} hours"})
        return options

    def device_limit(self, room_type):
        """0 when the room's type isn't one the hotel has."""
        return self.type_specs.get(room_type.lower(), {}).get("devices", 0)

    def type_tone(self, room_type):
        return self.type_specs.get(room_type.lower(), {}).get("tone", -1)

    def derive(self):
        now = clock.now()
        items = []
        floors = []
        vacant_rooms = []
        occupied = 0
        overdue = 0
        for r in self.rows:
            d = r["data"]
            if d.get("status", "") == "removed":
                continue          # being removed; its row goes next
            num = d.get("room_number", "")
            fl = d.get("floor", "")
            if fl not in floors:
                floors.append(fl)
            kind = d.get("room_type", "") or ""
            guest = d.get("guest_name", "")
            status = d.get("status", "vacant")
            vacant = status == "vacant" or guest == ""
            out_ms = self.ms(d.get("check_out_time", ""))
            late = (not vacant) and out_ms > 0 and out_ms < now
            wifi_on = d.get("wifi_username", "") != ""
            n = self.devices.get(num, {}).get("devices", 0)
            # The room's own record of its protection is the truth: it is
            # saved only once the router has the rules. 1.0.1 tables have
            # no such column, so the router's last report stands in.
            guard = d.get("protection", "") or ""
            if guard == "":
                guard = self.devices.get(num, {}).get(
                    "protection", "unrestricted") or "unrestricted"
            limit = self.device_limit(kind)
            if vacant:
                vacant_rooms.append({"value": num, "label": f"Room {num}",
                                     "desc": f"{kind} · floor {fl}"})
            else:
                occupied += 1
            if late:
                overdue += 1
            checkout = "—"
            if not vacant and out_ms > 0:
                checkout = clock.format(out_ms, "datetime")
            items.append({
                "id": r["id"], "room": num, "floor": fl,
                "tone": self.type_tone(kind),
                "floor_text": f"Floor {fl}", "type": kind, "guest": guest,
                "status": status, "vacant": vacant, "overdue": late,
                "wifi_on": wifi_on, "online": n > 0,
                "over_limit": limit > 0 and n > limit,
                "devices": "—" if vacant or not wifi_on else f"{n} / {limit}",
                "password": self.plain(d.get("wifi_password", "")),
                "checkout": checkout,
                "late_by": clock.format(out_ms, "relative") if late else "",
                "protection": guard,
                "protected": (not vacant) and guard != "unrestricted",
                "protection_label": self.pretty(guard),
            })
        self.view = items
        self.vacant_options = vacant_rooms
        self.n_occupied = occupied
        self.n_overdue = overdue
        self.floor_options = [{"value": "all", "label": "All floors"}] + [
            {"value": f, "label": f"Floor {f}"} for f in sorted(floors)]
        self.refilter()

    def refilter(self):
        q = self.query.strip().lower()
        self.shown = [
            v for v in self.view
            if (q == "" or q in v["room"].lower() or q in v["guest"].lower())
            and (self.floor == "all" or v["floor"] == self.floor)
            and (self.status_filter == "all"
                 or (self.status_filter == "occupied" and not v["vacant"])
                 or (self.status_filter == "vacant" and v["vacant"])
                 or (self.status_filter == "overdue" and v["overdue"]))
        ]

    def set_query(self, value):
        self.query = value
        self.refilter()

    def set_floor(self, value):
        self.floor = value
        self.refilter()

    def set_status_filter(self, value):
        self.status_filter = value or "all"
        self.refilter()

    def set_reveal(self, value):
        self.reveal = value

    # ---- dialogs --------------------------------------------------------

    def copy_pw(self, room, password):
        copy(password)
        toast(f"Copied room {room}'s password", kind="success")

    def open_card(self, room):
        navigate(biz_url(f"/welcome/{room}"))

    def room_row(self, number):
        return next((r for r in self.rows
                     if r["data"].get("room_number", "") == number), None)

    def open_check_in(self, number):
        """The check-in form, for a given room or (from the header) the
        first vacant one."""
        # A new local, not the parameter reassigned: the compiler (0.160)
        # re-declares an assigned parameter, which is invalid JavaScript.
        pick = number
        if pick == "" and len(self.vacant_options) > 0:
            pick = self.vacant_options[0]["value"]
        if pick == "":
            toast("Every room has a guest right now.", kind="warning")
            return
        self.guest_name = ""
        self.hours = self.default_hours
        self.for_child = False
        self.child_profile = (self.protect_options[0]["value"]
                              if len(self.protect_options) > 0 else "")
        self.set_check_in_room(pick)
        self.dialog_title = "Give WiFi to a guest"
        self.dialog = "check_in"

    def set_check_in_room(self, value):
        self.checkin_room = value
        row = self.room_row(value)
        if row is not None:
            # The room's own type fills in; it can still be changed.
            self.room_type = row["data"].get("room_type", "") or ""

    def open_dialog(self, kind, row_id):
        row = next((r for r in self.rows if r["id"] == row_id), None)
        if row is None:
            return
        d = row["data"]
        self.target_id = row_id
        self.target_room = d.get("room_number", "")
        self.target_guest = d.get("guest_name", "")
        self.extra = "24"
        self.transfer_to = (self.vacant_options[0]["value"]
                            if len(self.vacant_options) > 0 else "")
        current = d.get("protection", "") or ""
        if current == "":
            current = self.devices.get(self.target_room, {}).get(
                "protection", "unrestricted") or "unrestricted"
        self.protect_choice = current
        if kind == "check_out":
            self.dialog_title = f"Check out room {self.target_room}?"
        elif kind == "revoke_wifi":
            self.dialog_title = f"Turn off WiFi for room {self.target_room}?"
        elif kind == "rotate":
            self.dialog_title = f"New password for room {self.target_room}"
        elif kind == "extend":
            self.dialog_title = f"Add more time to room {self.target_room}"
        elif kind == "protect":
            self.dialog_title = f"Kids' protection for room {self.target_room}"
        elif kind == "remove_room":
            self.dialog_title = f"Remove room {self.target_room}?"
        else:
            self.dialog_title = f"Move {self.target_guest} to another room"
        self.dialog = kind

    def close_dialog(self):
        self.dialog = ""

    def set_guest(self, value):
        self.guest_name = value

    def set_hours(self, value):
        self.hours = value

    def set_room_type(self, value):
        self.room_type = value

    def set_extra(self, value):
        self.extra = value

    def set_transfer_to(self, value):
        self.transfer_to = value

    def set_for_child(self, value):
        self.for_child = value

    def set_child_profile(self, value):
        self.child_profile = value

    def set_protect_choice(self, value):
        self.protect_choice = value

    def hours_value(self, text):
        """Whole hours from 1 to 720 typed in a field, or 0 when it isn't."""
        t = f"{text}".strip()
        if t == "":
            return 0
        h = int(t)
        if h >= 1 and h <= 720:
            return h
        return 0

    # ---- the one write every action makes -------------------------------

    async def send(self, pending):
        if self.busy:
            return
        if pending == "check_in":
            row = self.room_row(self.checkin_room)
        else:
            row = next((r for r in self.rows
                        if r["id"] == self.target_id), None)
        if row is None:
            toast("That room is no longer on the list. Please reload the "
                  "page.", kind="warning")
            return
        d = row["data"]
        # data is replaced whole on update: send every column. The hook
        # decides on the stored row and returns the whole new row; these
        # copies only matter if the platform ever saved without it.
        data = {
            "room_number": d.get("room_number", ""),
            "floor": d.get("floor", ""),
            "room_type": d.get("room_type", "") or "",
            "guest_name": d.get("guest_name", ""),
            "status": d.get("status", "vacant"),
            "wifi_username": d.get("wifi_username", ""),
            "wifi_password": d.get("wifi_password", ""),
            "check_in_time": d.get("check_in_time", ""),
            "check_out_time": d.get("check_out_time", ""),
            "validity_hours": d.get("validity_hours", 0),
            "pending_action": pending,
            "action_arg": "",
        }
        if "protection" in d:
            data["protection"] = d.get("protection", "") or ""
        if "credential_id" in d:
            data["credential_id"] = d.get("credential_id", "") or ""
        if pending == "check_in":
            h = self.hours_value(self.hours)
            if self.guest_name.strip() == "":
                toast("Please enter the guest's name.", kind="warning")
                return
            if h == 0:
                toast("Please choose how long the WiFi should work.",
                      kind="warning")
                return
            if self.for_child and self.child_profile == "":
                toast("Please choose a protection for the child, or set up "
                      "protection on the Kids & Controls page.",
                      kind="warning")
                return
            data["guest_name"] = self.guest_name.strip()
            data["validity_hours"] = h
            data["room_type"] = self.room_type
            if self.for_child:
                data["action_arg"] = f"protect:{self.child_profile}"
        elif pending == "extend":
            h = self.hours_value(self.extra)
            if h == 0:
                toast("Please choose how much time to add.", kind="warning")
                return
            data["action_arg"] = f"{h}"
        elif pending == "transfer":
            if self.transfer_to == "":
                toast("There is no empty room to move to.", kind="warning")
                return
            data["action_arg"] = self.transfer_to
        elif pending == "protect":
            data["action_arg"] = self.protect_choice
        self.busy = True
        room = d.get("room_number", "")
        url = (f"/v1/businesses/{self.biz}/tables/{self.rooms_t}/rows/"
               f"{row['id']}/")
        try:
            saved = await workpeg.patch_protected(
                url, {"data": data}, if_match=row.get("fingerprint", None))
            out = saved["data"]
            if out.get("pending_action", "") != "":
                # The platform saved it without running the hook: put the
                # row back as it was, so nothing claims WiFi that isn't on.
                await workpeg.update_row(self.rooms_t, row["id"],
                                         {"data": d})
                toast("Can't reach the router right now, so nothing was "
                      "changed. Please try again in a moment.",
                      kind="danger")
            else:
                if pending == "remove_room":
                    # The hook checked it is empty and that a manager asked;
                    # now the row itself goes.
                    await self.delete_room(row["id"], room)
                else:
                    toast(out.get("action_arg", "") or "Done.",
                          kind="success")
                self.dialog = ""
                if pending == "check_in" or pending == "rotate":
                    self.open_card(room)
                elif pending == "transfer":
                    self.open_card(self.transfer_to)
            await self.load()
        except Exception as e:
            if e.status == 409:
                toast(f"Someone changed room {room} a moment ago, so "
                      f"nothing was done. Here is the room as it is now; "
                      f"please try again if you still need to.",
                      kind="warning")
                self.dialog = ""
                await self.load()
            else:
                toast(self.friendly(e.message), kind="danger")
        self.busy = False

    async def delete_room(self, row_id, room):
        try:
            await workpeg.delete_row(self.rooms_t, row_id)
            toast(f"Room {room} removed", kind="success")
        except Exception as e:
            # A delete answers 204 with no body, which the helper may try to
            # read as JSON: that error means it worked.
            if "JSON" in e.message:
                toast(f"Room {room} removed", kind="success")
            else:
                toast(f"Room {room} is marked removed, but its row couldn't "
                      f"be deleted: {self.friendly(e.message)}",
                      kind="danger")

    # ---- view -----------------------------------------------------------

    async def refresh(self):
        """The Refresh button: read the router now, not the shared answer
        the minute's poll gets."""
        if self.syncing or self.needs_setup or self.status_id == 0:
            return
        self.syncing = True
        try:
            saved = await workpeg.update_row(self.router_t, self.status_id, {
                "data": {"kind": "router", "pending_action": "sync_now"},
            })
            self.devices = json.loads(
                saved["data"].get("devices_json", "") or "{}")
            self.rows = await workpeg.get_rows(self.rooms_t, limit=500)
            self.derive()
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.syncing = False

    def refresh_button(self):
        if self.syncing:
            return Button("Refreshing…", disabled=True,
                          visible=not self.needs_setup)
        else:
            return Button("Refresh", icon="refresh", variant="outline-gray",
                          on_click=self.refresh,
                          visible=not self.needs_setup)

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
                PageHeader(
                    "Rooms",
                    f"{len(self.view)} rooms · {self.n_occupied} with guests "
                    f"· {self.n_overdue} overdue",
                    Wrap(
                        self.refresh_button(),
                        Button("Give WiFi", icon="wifi",
                               on_click=lambda: self.open_check_in(""),
                               visible=not self.needs_setup),
                        spacing=8, run_spacing=8,
                    ),
                ),
                self.body(),
                Modal(self.dialog_body(), open=self.dialog != "",
                      on_close=self.close_dialog, title=self.dialog_title),
                gap=16,
            ),
        )

    def body(self):
        if self.loading:
            return LoadingState("Loading rooms…")
        elif self.error != "":
            return ErrorState(
                Button("Try again", variant="outline-gray", icon="refresh",
                       on_click=self.retry),
            )
        elif self.needs_setup:
            return EmptyState(
                "bed", "No rooms here yet",
                "Hi-Fi isn't set up in this business yet. Setup takes a few "
                "minutes.",
                Link("Set up Hi-Fi", href=biz_url("/setup"), icon="settings"),
            )
        elif len(self.view) == 0:
            return EmptyState(
                "door", "No rooms yet",
                "Add your rooms in Settings: one at a time, or a whole floor "
                "at once.",
                Link("Add rooms", href=biz_url("/setup"), icon="plus"),
            )
        else:
            return Table(
                TableHeader(
                    TableCell(title="Room"),
                    TableCell(title="Guest"),
                    TableCell(title="WiFi"),
                    TableCell(title="Devices"),
                    TableCell(title="Password"),
                    TableCell(title="Leaves"),
                    TableCell(title=""),
                ),
                *[TableRow(
                    TableCell(Roomy(Column(
                        Text(v["room"], weight="semibold"),
                        RoomTypeBadge(v["type"], v["tone"]),
                        gap=4))),
                    TableCell(Column(
                        Text(v["guest"] or "—", weight="medium"),
                        ProtectionBadge(v["protection_label"],
                                        v["protected"]),
                        gap=4)),
                    TableCell(StatusBadge(v["status"], v["online"],
                                          v["overdue"], v["wifi_on"])),
                    TableCell(self.devices_cell(v)),
                    TableCell(self.password_cell(v)),
                    TableCell(self.checkout_cell(v)),
                    TableCell(self.actions(v)),
                ) for v in self.shown],
                toolbar=Wrap(
                    Input(TextInput(value=self.query,
                                    on_change=self.set_query,
                                    placeholder="Find a room or guest"),
                          label=""),
                    Select(options=self.floor_options, value=self.floor,
                           on_change=self.set_floor),
                    ToggleGroup(
                        ToggleButton(Text("All"), value="all"),
                        ToggleButton(Text("Guests"), value="occupied"),
                        ToggleButton(Text("Empty"), value="vacant"),
                        ToggleButton(Dot(), Text("Overdue"), value="overdue"),
                        value=self.status_filter,
                        on_change=self.set_status_filter,
                        label="Show",
                    ),
                    Switch(checked=self.reveal, on_change=self.set_reveal,
                           label="Show passwords"),
                    spacing=16, run_spacing=8,
                ),
                footer=Text(f"Showing {len(self.shown)} of {len(self.view)} "
                            f"rooms", variant="caption"),
                key="rooms-table",
            )

    def devices_cell(self, v):
        if v["over_limit"]:
            return Tag(v["devices"], tone="critical", icon="devices")
        else:
            return Text(v["devices"], variant="muted")

    def password_cell(self, v):
        if v["vacant"] or v["password"] == "":
            return Text("—", variant="muted")
        else:
            return Row(
                Text(v["password"] if self.reveal else "••••••••",
                     style={"fontFamily": "ui-monospace, monospace"}),
                Button("Copy", icon="copy", variant="ghost-gray",
                       title="Copy the password",
                       on_click=lambda: self.copy_pw(v["room"],
                                                     v["password"])),
                gap=4, align="center",
            )

    def checkout_cell(self, v):
        if v["overdue"]:
            return Column(
                Text(v["checkout"], weight="medium"),
                Tag(f"Should have left {v['late_by']}", tone="critical"),
                gap=4,
            )
        else:
            return Text(v["checkout"], variant="muted")

    def actions(self, v):
        """An empty room's one action, or an occupied room's actions in a
        dropdown: the everyday ones first, the two that end something after
        a divider. Each opens its own dialog, so nothing happens from the
        menu alone."""
        if v["vacant"]:
            return Row(
                Button("Give WiFi", icon="wifi", variant="outline-gray",
                       on_click=lambda: self.open_check_in(v["room"])),
                Button("Remove", icon="trash", variant="ghost-gray",
                       title="Remove this room (managers only)",
                       on_click=lambda: self.open_dialog("remove_room",
                                                         v["id"])),
                gap=4, align="center",
            )
        else:
            return Menu(
                Button("Manage", icon="chevron-down", icon_position="right",
                       variant="outline-gray"),
                Button("WiFi Card", icon="id-badge-2", variant="ghost-gray",
                       full_width=True,
                       on_click=lambda: self.open_card(v["room"]),
                       visible=v["wifi_on"]),
                Button("Add More Time", icon="clock-plus",
                       variant="ghost-gray", full_width=True,
                       on_click=lambda: self.open_dialog("extend", v["id"])),
                Button("Move to Another Room", icon="arrows-exchange",
                       variant="ghost-gray", full_width=True,
                       on_click=lambda: self.open_dialog("transfer",
                                                         v["id"])),
                Button("New Password", icon="key", variant="ghost-gray",
                       full_width=True,
                       on_click=lambda: self.open_dialog("rotate", v["id"]),
                       visible=v["wifi_on"]),
                Button("Turn WiFi Back On", icon="wifi", variant="ghost-gray",
                       full_width=True,
                       on_click=lambda: self.open_dialog("rotate", v["id"]),
                       visible=not v["wifi_on"]),
                Button("Kids' Protection", icon="mood-kid",
                       variant="ghost-gray", full_width=True,
                       on_click=lambda: self.open_dialog("protect", v["id"]),
                       visible=v["wifi_on"]),
                Divider(),
                Button("Turn Off WiFi", icon="wifi-off", variant="ghost-gray",
                       error=True, full_width=True,
                       on_click=lambda: self.open_dialog("revoke_wifi",
                                                         v["id"]),
                       visible=v["wifi_on"]),
                Button("Check Out", icon="logout", variant="ghost-gray",
                       full_width=True,
                       on_click=lambda: self.open_dialog("check_out",
                                                         v["id"])),
                placement="bottom",
            )

    def go_button(self, label, pending):
        if self.busy:
            return Button("Working…", disabled=True)
        else:
            return Button(label,
                          on_click=lambda: self.send(pending))

    def danger_button(self, label, pending):
        if self.busy:
            return Button("Working…", disabled=True)
        else:
            return Button(label, error=True,
                          on_click=lambda: self.send(pending))

    def cancel_button(self):
        return Button("Cancel", variant="outline-gray",
                      on_click=self.close_dialog)

    def dialog_body(self):
        if self.dialog == "check_in":
            return Column(
                Select(options=self.vacant_options, value=self.checkin_room,
                       on_change=self.set_check_in_room, label="Room",
                       search=True),
                Input(TextInput(value=self.guest_name,
                                on_change=self.set_guest,
                                placeholder="Guest's full name",
                                autofocus=True),
                      label="Guest name"),
                Select(options=self.stay_options, value=self.hours,
                       on_change=self.set_hours,
                       label="How long is the stay?"),
                Select(options=self.type_options, value=self.room_type,
                       on_change=self.set_room_type, label="Room type",
                       hint="Sets how fast the guest's internet is and how "
                            "many devices they can use."),
                Checkbox(checked=self.for_child, on_change=self.set_for_child,
                         label="This WiFi is for a child"),
                Select(options=self.protect_options, value=self.child_profile,
                       on_change=self.set_child_profile,
                       label="Kids' protection",
                       hint="Blocks sites that are not right for children. "
                            "Change the lists on the Kids & Controls page.",
                       visible=self.for_child),
                Text("Hi-Fi makes a password and turns the WiFi on when you "
                     "press Give WiFi.", variant="muted"),
                Row(Spacer(), self.cancel_button(),
                    self.go_button("Give WiFi", "check_in"), gap=8),
                gap=16,
            )
        elif self.dialog == "extend":
            return Column(
                Text(f"{self.target_guest}'s stay and WiFi both get longer.",
                     variant="muted"),
                Select(options=[
                    {"value": "12", "label": "12 hours"},
                    {"value": "24", "label": "1 more night"},
                    {"value": "48", "label": "2 more nights"},
                    {"value": "72", "label": "3 more nights"},
                    {"value": "168", "label": "1 more week"},
                ], value=self.extra, on_change=self.set_extra,
                    label="How much more time?"),
                Row(Spacer(), self.cancel_button(),
                    self.go_button("Add More Time", "extend"), gap=8),
                gap=16,
            )
        elif self.dialog == "transfer":
            return Column(
                Text(f"{self.target_guest} keeps the same password. Only the "
                     f"username changes, to the new room's.",
                     variant="muted"),
                Select(options=self.vacant_options, value=self.transfer_to,
                       on_change=self.set_transfer_to, label="New room",
                       search=True),
                Row(Spacer(), self.cancel_button(),
                    self.go_button("Move Guest", "transfer"), gap=8),
                gap=16,
            )
        elif self.dialog == "rotate":
            return Column(
                Text(f"{self.target_guest} gets a new WiFi password. Their "
                     f"phones and laptops will need the new password to "
                     f"connect again.", variant="muted"),
                Row(Spacer(), self.cancel_button(),
                    self.go_button("New Password", "rotate"), gap=8),
                gap=16,
            )
        elif self.dialog == "protect":
            return Column(
                Text(f"Choose what {self.target_guest}'s WiFi blocks. The "
                     f"password stays the same; their devices reconnect by "
                     f"themselves.", variant="muted"),
                Select(options=self.protect_all, value=self.protect_choice,
                       on_change=self.set_protect_choice,
                       label="Kids' protection"),
                Row(Spacer(), self.cancel_button(),
                    self.go_button("Save", "protect"), gap=8),
                gap=16,
            )
        elif self.dialog == "revoke_wifi":
            return Column(
                Text(f"{self.target_guest}'s devices are disconnected now "
                     f"and the password stops working. They stay checked in "
                     f"to room {self.target_room}. You can turn the WiFi back "
                     f"on later.", variant="muted"),
                Row(Spacer(), self.cancel_button(),
                    self.danger_button("Turn Off WiFi", "revoke_wifi"),
                    gap=8),
                gap=16,
            )
        elif self.dialog == "remove_room":
            return Column(
                Text(f"Room {self.target_room} leaves Hi-Fi's list. Only a "
                     f"manager can remove a room, and only while it has no "
                     f"guest. You can add it again in Settings.",
                     variant="muted"),
                Row(Spacer(), self.cancel_button(),
                    self.danger_button("Remove Room", "remove_room"),
                    gap=8),
                gap=16,
            )
        elif self.dialog == "check_out":
            return Column(
                Text(f"This turns off {self.target_guest}'s WiFi and frees "
                     f"room {self.target_room} for the next guest.",
                     variant="muted"),
                Row(Spacer(), self.cancel_button(),
                    self.go_button("Check Out", "check_out"), gap=8),
                gap=16,
            )
        else:
            return Text("")
