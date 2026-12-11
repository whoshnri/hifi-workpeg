"""The dashboard: hotel WiFi at a glance.

Router health, four KPIs, floor occupancy and per-room data use drawn on
Canvas, guests past checkout, and recent activity. Every 60 s (while the page
is open; pegs have no cron) it asks the function to sync with the router by
saving `pending_action = "sync"` on the router_status row. The function reads
the router at most once per interval however many pages ask, and writes the
usage history itself (one snapshot per room every 15 minutes, kept short), so
an open page writes nothing. "Check now" sends "sync_now", which always
reads the router.

First run: until onboarding has finished (the hotel's router, room types
and rooms are in the tables), the dashboard sends the person to /setup. An
install whose tables already hold a router, room types and rooms counts as
finished, so a hotel that set up by hand is never sent back through it.
"""
from workpeg import *

from components import (
    EmptyState, ErrorState, LoadingState, PageBody, PageHeader, Roomy,
    RouterBadge,
    StatCard, StatusBadge,
)

ROOMS_NS = "hifi-guest-rooms"
CREDS_NS = "hifi-credentials"
USAGE_NS = "hifi-usage"
ROUTER_NS = "hifi-router"
TYPES_NS = "hifi-room-types"
CONFIG_NS = "hifi-config"
POLL_MS = 60000


class DashboardPage(App):
    rooms_t = State("")
    creds_t = State("")
    usage_t = State("")
    router_t = State("")
    types_t = State("")
    config_t = State("")
    configured = State(False)
    router_address = State("")
    status_id = State(0)
    rows = State([])
    status = State({})
    loading = State(True)
    error = State("")
    needs_setup = State(False)
    syncing = State(False)

    router_state = State("unknown")
    router_line = State("")
    router_error = State("")
    checked_ms = State(0)

    n_occupied = State(0)
    n_vacant = State(0)
    n_online = State(0)
    n_devices = State(0)
    n_alerts = State(0)
    n_critical = State(0)
    floor_bars = State([])
    usage_bars = State([])
    activity = State([])
    overdue_count = State(0)
    overdue_text = State("")
    ghost_count = State(0)
    power = State("unknown")           # guest WiFi: "on", "off", "unknown"
    powering = State(False)
    ghost_text = State("")

    async def on_mount(self):
        set_title("Hi-Fi · Dashboard")
        on_table_change(self.changed)          # before the first await
        set_interval(self.poll, POLL_MS)
        await self.settle()           # first draw done; see settle()
        store.page_title = "Dashboard"
        await self.load()
        await self.poll()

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

    async def changed(self, event):
        # Snapshot and credential writes come in bursts; only the rooms and
        # the router row change what this page draws.
        if event["table"] == "" or event["table"] == self.rooms_t or \
                event["table"] == self.router_t:
            await self.load()

    # ---- data -----------------------------------------------------------

    async def find(self):
        self.rooms_t = self.pick(await workpeg.get_tables(ROOMS_NS))
        self.creds_t = self.pick(await workpeg.get_tables(CREDS_NS))
        self.usage_t = self.pick(await workpeg.get_tables(USAGE_NS))
        self.router_t = self.pick(await workpeg.get_tables(ROUTER_NS))
        self.types_t = self.pick(await workpeg.get_tables(TYPES_NS))
        self.config_t = self.pick(await workpeg.get_tables(CONFIG_NS))
        self.needs_setup = (self.rooms_t == "" or self.creds_t == ""
                            or self.usage_t == "" or self.router_t == ""
                            or self.types_t == "" or self.config_t == "")

    async def load(self):
        try:
            if self.config_t == "" or self.rooms_t == "" or \
                    self.router_t == "":
                await self.find()
            if self.needs_setup:
                navigate(biz_url("/setup"))
                return
            done = await self.read_config()
            self.rows = await workpeg.get_rows(self.rooms_t, limit=500)
            if not done:
                # Tables that already hold a hotel count as set up.
                types = await workpeg.get_rows(self.types_t, limit=1)
                done = (self.configured and len(self.rows) > 0
                        and len(types) > 0)
            if not done:
                navigate(biz_url("/setup"))
                return
            srows = await workpeg.get_rows(self.router_t, limit=1)
            if len(srows) > 0:
                self.status_id = srows[0]["id"]
                self.apply_status(srows[0]["data"])
            self.derive()
            self.error = ""
        except Exception as e:
            if self.error != self.friendly(e.message):      # once per new error
                toast(self.friendly(e.message), kind="danger")
            self.error = self.friendly(e.message)
        self.loading = False

    async def read_config(self):
        """Whether a router is configured, its address for the health card,
        and whether onboarding finished. The password is sealed in the table;
        this page never needs it."""
        cfg = await workpeg.get_rows(self.config_t, limit=1)
        d = cfg[0]["data"] if len(cfg) > 0 else {}
        host = d.get("router_host", "") or ""
        port = d.get("router_port", 443) or 443
        self.configured = (host != "" and d.get("router_username", "") != ""
                           and d.get("router_password", "") != "")
        self.router_address = host if port == 443 else f"{host}:{port}"
        return d.get("onboarding_complete", False) == True  # noqa: E712

    async def retry(self):
        self.loading = True
        await self.load()

    def go_settings(self):
        navigate(biz_url("/setup"))

    async def poll(self):
        await self.ask_router("sync")

    async def ask_router(self, command):
        if self.syncing or self.needs_setup or self.status_id == 0 \
                or not self.configured:
            return
        self.syncing = True
        try:
            saved = await workpeg.update_row(self.router_t, self.status_id, {
                "data": {"kind": "router", "pending_action": command},
            })
            self.apply_status(saved["data"])
            self.rows = await workpeg.get_rows(self.rooms_t, limit=500)
            self.derive()
        except Exception as e:
            self.router_state = "no_function"
            if not self.powering:
                self.power = "unknown"
            self.router_problem(self.friendly(e.message))
        self.syncing = False

    async def check_now(self):
        """The button: always say how it went, even if it's the same."""
        self.router_error = ""
        await self.ask_router("sync_now")

    def router_problem(self, message):
        """Errors are toasts. The 60 s poll would repeat one every minute,
        so a problem is told when it is new, and the badge carries it after."""
        if message != "" and message != self.router_error:
            toast(message, kind="danger")
        self.router_error = message

    def ms(self, value):
        if value:
            return dates.to_epoch(value[:19], "UTC")
        return 0

    def apply_status(self, d):
        self.status = d
        self.checked_ms = self.ms(d.get("checked_at", ""))
        if d.get("pending_action", "") != "":
            # Saved, but the hook never rewrote it: no function answered.
            self.router_state = "no_function"
            self.router_problem("Can't reach the router right now. Please "
                                "try again in a moment.")
        elif self.checked_ms == 0:
            self.router_state = "unknown"
            self.router_error = ""
        elif d.get("reachable", False):
            self.router_state = "up"
            self.router_error = ""
        else:
            self.router_state = "down"
            self.router_problem(d.get("last_error", "") or
                                "Can't reach the router. Check that it is "
                                "turned on and plugged in.")
        # One plain line for the desk; the model and version for whoever
        # looks after the router.
        n = d.get("active_sessions", 0) or 0
        self.router_line = (
            f"{n} device(s) connected right now · router "
            f"{d.get('identity', '') or self.router_address}, "
            f"{d.get('board', '')}")
        if not self.powering:            # a press in flight decides itself
            self.power = self.power_from(d)

    def power_from(self, d):
        """Guest WiFi's state, as the last check saw it: the regular sync
        carries {"power": ...} and a press carries {"enabled": ...} in
        last_result. Anything else, or a router that did not answer, is
        "unknown": the button never shows a colour nobody confirmed."""
        if self.router_state != "up":
            return "unknown"
        text = d.get("last_result", "") or ""
        if text[:1] != "{":
            return "unknown"
        state = "unknown"
        try:
            info = json.loads(text)
            if info.get("power", "") != "":
                state = info["power"]
            elif info.get("message", "") != "" and "enabled" in info:
                state = "on" if info["enabled"] else "off"
        except Exception as e:
            print(f"guest WiFi state not read: {e}")
        return state

    def human_bytes(self, b):
        if b >= 1073741824:
            return f"{int(b / 107374182.4) / 10} GB"
        if b >= 1048576:
            return f"{int(b / 104857.6) / 10} MB"
        if b >= 1024:
            return f"{int(b / 1024)} KB"
        return f"{b} B"

    def derive(self):
        devices = json.loads(self.status.get("devices_json", "") or "{}")
        flags = json.loads(self.status.get("flags_json", "") or "[]")
        now = clock.now()
        occupied = 0
        vacant = 0
        online = 0
        total_devices = 0
        floors = {}
        floor_keys = []
        late = []
        others = []
        usage = []
        ghosts = []
        for r in self.rows:
            d = r["data"]
            num = d.get("room_number", "")
            fl = d.get("floor", "") or "?"
            if fl not in floors:
                floors[fl] = {"total": 0, "online": 0, "offline": 0}
                floor_keys.append(fl)
            f = floors[fl]
            f["total"] = f["total"] + 1
            guest = d.get("guest_name", "")
            status = d.get("status", "vacant")
            # The router is the truth: a guest whose login it does not have
            # is not staying, whatever the room's row still says. (Before
            # the first sync, or from an older function, nothing is known
            # either way, so the row is believed.)
            unknown = devices.get(num, {}).get("on_router", True) == False  # noqa: E712
            if status == "vacant" or guest == "":
                vacant += 1
            elif unknown:
                ghosts.append(f"{num} ({guest})")
            else:
                occupied += 1
                live = devices.get(num, {})
                n = live.get("devices", 0)
                total_devices += n
                if n > 0:
                    online += 1
                    f["online"] = f["online"] + 1
                else:
                    f["offline"] = f["offline"] + 1
                used = live.get("bytes_in", 0) + live.get("bytes_out", 0)
                usage.append({"room": num, "bytes": used})
                in_ms = self.ms(d.get("check_in_time", ""))
                out_ms = self.ms(d.get("check_out_time", ""))
                is_late = out_ms > 0 and out_ms < now
                item = {
                    "id": r["id"], "room": num, "floor": f"Floor {fl}",
                    "guest": guest, "status": status, "online": n > 0,
                    "devices": f"{n}", "overdue": is_late,
                    "wifi_on": d.get("wifi_username", "") != "",
                    "since": clock.format(in_ms, "relative") if in_ms
                    else "—",
                    "checkout": clock.format(out_ms, "datetime") if out_ms
                    else "—",
                }
                if is_late:
                    late.append(item)
                else:
                    others.append(item)

        # Floor occupancy: one stacked bar per floor. Green is online, amber
        # occupied but offline, the track is vacant. Geometry is worked out
        # here so the Canvas ops only read it.
        keys = sorted(floor_keys)
        count = len(keys)
        row_h = 44 if count <= 4 else 176 / count
        bar_h = min(26, row_h - 12)
        bars = []
        for i, k in enumerate(keys):
            f = floors[k]
            total = f["total"]
            busy = f["online"] + f["offline"]
            y = 16 + i * row_h
            pct = int(100 * busy / total + 0.5) if total > 0 else 0
            bars.append({
                "label": f"Floor {k}", "y": y, "h": bar_h,
                "ty": y + bar_h / 2 + 5,
                "w_on": 440 * f["online"] / total if total > 0 else 0,
                "w_busy": 440 * busy / total if total > 0 else 0,
                "text": f"{busy}/{total} · {pct}%",
            })
        self.floor_bars = bars

        # Data use: the eight busiest rooms, picked by hand because the
        # compiled subset has no sorted(key=).
        top = []
        pool = usage
        for step in range(8):
            best = -1
            at = -1
            for j, u in enumerate(pool):
                if u["bytes"] > best:
                    best = u["bytes"]
                    at = j
            if at >= 0:
                top.append(pool[at])
                pool = [u for j2, u in enumerate(pool) if j2 != at]
        peak = top[0]["bytes"] if len(top) > 0 else 0
        ubars = []
        for i, u in enumerate(top):
            h = max(3, 130 * u["bytes"] / peak) if peak > 0 else 3
            x = 28 + i * 76
            ubars.append({"x": x, "cx": x + 24, "y": 160 - h, "h": h,
                          "room": u["room"],
                          "value": self.human_bytes(u["bytes"])})
        self.usage_bars = ubars

        # [*a, *b], not a + b: the compiler turns `list + variable` into
        # JavaScript's +, which makes a string of both lists (SDK 0.163),
        # and the table then drew a row per character of it.
        self.activity = [*late, *others]
        self.overdue_count = len(late)
        self.overdue_text = ", ".join(
            [f"{a['room']} ({a['guest']})" for a in late])
        self.ghost_count = len(ghosts)
        self.ghost_text = ", ".join(ghosts)
        self.n_occupied = occupied
        self.n_vacant = vacant
        self.n_online = online
        self.n_devices = total_devices
        self.n_alerts = len([x for x in flags if x["severity"] != "info"])
        self.n_critical = len([x for x in flags
                               if x["severity"] == "critical"])

    # ---- guest WiFi power ----------------------------------------------

    async def power_call(self, command):
        """One power command; the router's answer, {"enabled", "message"},
        or {"error": <plain words>} when it did not run."""
        try:
            saved = await workpeg.update_row(self.router_t, self.status_id, {
                "data": {"kind": "router", "pending_action": command}})
            d = saved["data"]
            if d.get("pending_action", "") != "":
                return {"error": "Can't reach the router right now. Please "
                                 "try again in a moment."}
            return json.loads(d.get("last_result", "") or "{}")
        except Exception as e:
            return {"error": self.friendly(e.message)}

    async def toggle_power(self):
        """Pause or resume guest WiFi. The button keeps its current state
        and waits while the change is on its way; only the router's answer
        changes it. A change that did not happen changes nothing."""
        if self.powering or (self.power != "on" and self.power != "off"):
            return
        before = self.power
        self.powering = True
        answer = await self.power_call(
            "hotspot_off" if before == "on" else "hotspot_on")
        if answer.get("error", "") != "":
            toast(answer["error"], kind="danger")
        elif answer.get("enabled", False):
            self.power = "on"
            toast(answer.get("message", "") or "Done.", kind="success")
        else:
            self.power = "off"
            toast(answer.get("message", "") or "Done.", kind="info")
        self.powering = False

    def go_check_in(self):
        navigate(biz_url("/rooms?checkin=1"))

    def go_overdue(self):
        navigate(biz_url("/rooms?show=overdue"))

    def go_guests(self):
        navigate(biz_url("/rooms?show=occupied"))

    def go_empty(self):
        navigate(biz_url("/rooms?show=vacant"))

    def go_audit(self):
        navigate(biz_url("/audit"))

    def go_rooms(self):
        navigate(biz_url("/rooms"))

    def open_card(self, room):
        navigate(biz_url(f"/welcome/{room}"))

    # ---- view -----------------------------------------------------------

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
                    "layout-dashboard", "Dashboard",
                    "Your hotel's WiFi right now.",
                    Row(
                        Button("Rooms", icon="bed", variant="outline-gray",
                               on_click=self.go_rooms,
                               visible=not self.needs_setup),
                        Button("Check In Guest", icon="user-plus",
                               on_click=self.go_check_in,
                               visible=not self.needs_setup
                               and self.configured and self.n_vacant > 0),
                        gap=8, align="center",
                    ),
                ),
                self.body(),
                gap=16,
            ),
        )

    def body(self):
        if self.loading:
            return LoadingState("Loading the hotel...")
        elif self.error != "":
            return ErrorState(
                Button("Try again", variant="outline-gray", icon="refresh",
                       on_click=self.retry),
            )
        elif self.needs_setup:
            return LoadingState("Opening setup…")
        elif not self.configured:
            return EmptyState(
                "router", "Connect your router",
                "Hi-Fi needs to know your router before it can give out "
                "WiFi. Please complete Hi-Fi setup first.",
                Button("Open Setup", icon="settings",
                       on_click=self.go_settings),
            )
        else:
            return Column(
                Wrap(
                    self.power_card(),
                    self.health_card(),
                    spacing=16, run_spacing=16,
                ),
                Container(
                    Row(
                        Icon("clock-exclamation", size=24,
                             color="var(--color-critical-icon)"),
                        Expanded(Column(
                            Text(f"{self.overdue_count} guest(s) should "
                                 f"have checked out", weight="semibold"),
                            Text(self.overdue_text, variant="muted"),
                            gap=4,
                        )),
                        Button("Review Overdue", variant="outline-gray",
                               icon="arrow-right", icon_position="right",
                               on_click=self.go_overdue),
                        gap=16, align="center",
                    ),
                    variant="card", padding=16,
                    style={"background": "var(--color-critical-bg)",
                           "borderColor": "var(--color-critical-border)"},
                    visible=self.overdue_count > 0,
                ),
                Container(
                    Row(
                        Icon("user-question", size=24,
                             color="var(--color-warning-icon)"),
                        Expanded(Column(
                            Text(f"{self.ghost_count} room(s) list a guest "
                                 f"the router doesn't know", weight="semibold"),
                            Text(f"{self.ghost_text}. They have no WiFi "
                                 f"login, so they are left out below. Check "
                                 f"them out on the Rooms page, or give them "
                                 f"a new password if they are really "
                                 f"staying.", variant="muted"),
                            gap=4,
                        )),
                        Button("See Rooms", variant="outline-gray",
                               icon="arrow-right", icon_position="right",
                               on_click=self.go_guests),
                        gap=16, align="center",
                    ),
                    variant="card", padding=16,
                    style={"background": "var(--color-warning-bg)",
                           "borderColor": "var(--color-warning-border)"},
                    visible=self.ghost_count > 0,
                ),
                Wrap(
                    StatCard("bed", "Guests", f"{self.n_occupied}",
                             f"in {self.n_occupied + self.n_vacant} rooms",
                             Button("See guests", variant="link-color",
                                    size="sm", icon="arrow-right",
                                    icon_position="right",
                                    on_click=self.go_guests)),
                    StatCard("door", "Empty rooms", f"{self.n_vacant}",
                             "ready for a guest",
                             Button("Check in", variant="link-color",
                                    size="sm", icon="arrow-right",
                                    icon_position="right",
                                    on_click=self.go_check_in,
                                    visible=self.n_vacant > 0)),
                    StatCard("wifi", "Connected", f"{self.n_online}",
                             f"rooms · {self.n_devices} device(s)",
                             Text("")),
                    StatCard("shield-exclamation", "Needs attention",
                             f"{self.n_alerts}",
                             f"{self.n_critical} urgent",
                             Button("Security Check", variant="link-color",
                                    size="sm", icon="arrow-right",
                                    icon_position="right",
                                    on_click=self.go_audit)),
                    spacing=16, run_spacing=16,
                ),
                Wrap(
                    Container(
                        Column(
                            Text("Rooms in use, by floor", weight="semibold"),
                            Text("Green: guest connected. Amber: guest, but "
                                 "nothing connected. Grey: empty.",
                                 variant="muted"),
                            self.occupancy_chart(),
                            gap=8,
                        ),
                        variant="card", padding=16,
                        style={"flex": "1", "minWidth": "320px"},
                    ),
                    Container(
                        Column(
                            Text("Data used", weight="semibold"),
                            Text("The rooms using the most internet right "
                                 "now.", variant="muted"),
                            self.usage_chart(),
                            gap=8,
                        ),
                        variant="card", padding=16,
                        style={"flex": "1", "minWidth": "320px"},
                    ),
                    spacing=16, run_spacing=16,
                ),
                self.activity_table(),
                gap=16,
            )

    def power_card(self):
        return Container(
            Column(
                self.power_button(),
                Text("WiFi Active", weight="semibold", tone="success",
                     visible=self.power == "on"),
                Text("WiFi Paused", weight="semibold", tone="muted",
                     visible=self.power == "off"),
                Text("Checking WiFi…", variant="caption",
                     visible=self.power == "unknown"),
                Text("No guest WiFi yet", variant="caption",
                     visible=self.power == "none"),
                gap=8, align="center",
            ),
            variant="card", padding=16,
            # As wide as the button and its label, no wider.
            style={"flexShrink": "0", "display": "flex",
                   "alignItems": "center", "justifyContent": "center"},
        )

    def power_button(self):
        # A circle, not 4px corners: a power switch is a round control.
        # Green with a soft glow while guests can connect, grey while paused.
        # While a change is on its way the button keeps its current colour
        # and waits; the router's answer is what changes it.
        if self.power == "on" and self.powering:
            return Button("", icon="power", aria_label="Pause guest WiFi",
                          disabled=True,
                          style={"width": "88px", "height": "88px",
                                 "borderRadius": "50%", "padding": "0",
                                 "fontSize": "36px",
                                 "background": "var(--color-success-icon)",
                                 "color": "var(--color-brand-on-primary)",
                                 "border": "none",
                                 "boxShadow": "0 0 0 6px "
                                              "var(--color-success-bg), "
                                              "0 0 24px "
                                              "var(--color-success-border)"})
        elif self.power == "on":
            return Button("", icon="power", aria_label="Pause guest WiFi",
                          title="Pause guest WiFi for every guest",
                          on_click=self.toggle_power,
                          style={"width": "88px", "height": "88px",
                                 "borderRadius": "50%", "padding": "0",
                                 "fontSize": "36px",
                                 "background": "var(--color-success-icon)",
                                 "color": "var(--color-brand-on-primary)",
                                 "border": "none",
                                 "boxShadow": "0 0 0 6px "
                                              "var(--color-success-bg), "
                                              "0 0 24px "
                                              "var(--color-success-border)"})
        elif self.power == "off" and self.powering:
            return Button("", icon="power", aria_label="Turn guest WiFi on",
                          disabled=True,
                          style={"width": "88px", "height": "88px",
                                 "borderRadius": "50%", "padding": "0",
                                 "fontSize": "36px",
                                 "background": "var(--color-surface-sunken)",
                                 "color": "var(--color-icon-tertiary)",
                                 "border": "1px solid "
                                           "var(--color-border-default)",
                                 "boxShadow": "none"})
        elif self.power == "off":
            return Button("", icon="power", aria_label="Turn guest WiFi on",
                          title="Turn guest WiFi back on",
                          on_click=self.toggle_power,
                          style={"width": "88px", "height": "88px",
                                 "borderRadius": "50%", "padding": "0",
                                 "fontSize": "36px",
                                 "background": "var(--color-surface-sunken)",
                                 "color": "var(--color-icon-tertiary)",
                                 "border": "1px solid "
                                           "var(--color-border-default)",
                                 "boxShadow": "none"})
        else:
            return Button("", icon="power", aria_label="Guest WiFi",
                          disabled=True,
                          style={"width": "88px", "height": "88px",
                                 "borderRadius": "50%", "padding": "0",
                                 "fontSize": "36px",
                                 "background": "var(--color-surface-sunken)",
                                 "color": "var(--color-icon-tertiary)",
                                 "border": "1px solid "
                                           "var(--color-border-default)",
                                 "boxShadow": "none"})

    def health_card(self):
        return Container(
            Row(
                Icon("router", size=24, color="var(--color-icon-secondary)"),
                Expanded(Column(
                    RouterBadge(self.router_state),
                    Text(self.router_line, variant="muted",
                         visible=self.router_state == "up"),
                    Text(f"Last checked "
                         f"{clock.format(self.checked_ms, 'relative')}"
                         if self.checked_ms > 0 else "Not checked yet",
                         variant="caption"),
                    gap=4, align="start",
                )),
                Button("Check Now", variant="outline-gray",
                       icon="refresh", on_click=self.check_now,
                       visible=not self.syncing),
                Button("Checking…", variant="outline-gray",
                       disabled=True, visible=self.syncing),
                gap=16, align="center",
            ),
            variant="card", padding=16,
            # Fills the row beside the power card, at the same height, with
            # its content centred top to bottom.
            style={"flex": "1", "minWidth": "320px", "display": "flex",
                   "alignItems": "center"},
        )

    def occupancy_chart(self):
        if len(self.floor_bars) == 0:
            return Container(
                Center(Text("No rooms yet.", variant="muted")),
                padding=24,
            )
        else:
            return Canvas(
                *[Rect(x=90, y=b["y"], w=440, h=b["h"], fill="#94a3b8",
                       opacity=0.25, radius=4) for b in self.floor_bars],
                *[Rect(x=90, y=b["y"], w=b["w_busy"], h=b["h"], fill="#f59e0b",
                       radius=4) for b in self.floor_bars],
                *[Rect(x=90, y=b["y"], w=b["w_on"], h=b["h"], fill="#10b981",
                       radius=4) for b in self.floor_bars],
                *[CanvasText(b["label"], x=0, y=b["ty"], fill="#64748b",
                             font="600 13px sans-serif")
                  for b in self.floor_bars],
                *[CanvasText(b["text"], x=542, y=b["ty"], fill="#64748b",
                             font="13px sans-serif") for b in self.floor_bars],
                Circle(x=96, y=206, r=5, fill="#10b981"),
                CanvasText("Connected", x=106, y=210, fill="#64748b",
                           font="12px sans-serif"),
                Circle(x=186, y=206, r=5, fill="#f59e0b"),
                CanvasText("Guest, not connected", x=196, y=210, fill="#64748b",
                           font="12px sans-serif"),
                Circle(x=354, y=206, r=5, fill="#94a3b8", opacity=0.5),
                CanvasText("Empty", x=364, y=210, fill="#64748b",
                           font="12px sans-serif"),
                width=640, height=220,
            )

    def usage_chart(self):
        if len(self.usage_bars) == 0:
            return Container(
                Center(Text("No guests checked in yet.", variant="muted")),
                padding=24,
            )
        else:
            return Canvas(
                Line(x1=16, y1=160, x2=624, y2=160, stroke="#94a3b8",
                     width=1),
                Line(x1=16, y1=30, x2=624, y2=30, stroke="#94a3b8",
                     width=1, dash=[4, 6], opacity=0.5),
                *[Rect(x=b["x"], y=b["y"], w=48, h=b["h"], radius=4,
                       fill={"linear": [0, 30, 0, 160],
                             "stops": [[0, "#22d3ee"], [1, "#0e7490"]]})
                  for b in self.usage_bars],
                *[CanvasText(b["value"], x=b["cx"], y=b["y"] - 8,
                             fill="#64748b", align="center",
                             font="11px sans-serif")
                  for b in self.usage_bars],
                *[CanvasText(b["room"], x=b["cx"], y=180, fill="#64748b",
                             align="center", font="600 12px sans-serif")
                  for b in self.usage_bars],
                width=640, height=200,
            )

    def activity_table(self):
        if len(self.activity) == 0:
            return EmptyState(
                "bed", "No guests yet",
                "Give a guest WiFi from the Rooms page.",
                Button("Go to Rooms", variant="outline-gray",
                       on_click=self.go_rooms),
            )
        else:
            return Table(
                TableHeader(
                    TableCell(title="Room"),
                    TableCell(title="Guest"),
                    TableCell(title="WiFi"),
                    TableCell(title="Devices"),
                    TableCell(title="Arrived"),
                    TableCell(title="Leaves"),
                    TableCell(title=""),
                ),
                *[TableRow(
                    TableCell(Roomy(Column(
                        Text(a["room"], weight="semibold"),
                        Text(a["floor"], variant="caption"), gap=4))),
                    TableCell(Text(a["guest"], weight="medium")),
                    TableCell(StatusBadge(a["status"], a["online"],
                                          a["overdue"], a["wifi_on"])),
                    TableCell(title=a["devices"]),
                    TableCell(title=a["since"]),
                    TableCell(Text(a["checkout"], variant="muted")),
                    TableCell(
                        Button("WiFi Card", icon="id-badge-2",
                               variant="ghost-gray",
                               title="Show or print the guest's WiFi card",
                               on_click=lambda: self.open_card(a["room"])),
                    ),
                ) for a in self.activity],
                toolbar=Row(Text("Guests staying now", weight="semibold"),
                            Spacer(),
                            Text("Overdue first", variant="caption"),
                            align="center"),
                key="activity-table",
            )
