"""The welcome card: a guest's WiFi, drawn on Canvas, to show or print.

Everything on the card is a Canvas op: the gradient header with its WiFi
glyph, the guest's name, the credential block (a Group with a rounded box),
the QR placeholder and the help line. "Print or save" exports the canvas as
a PNG and shows it, so the browser can print or save the image; a page
cannot open the print dialog itself.

The QR is a placeholder on purpose: drawing a real one needs an encoder the
compiled subset doesn't have. It is labelled as one.
"""
from workpeg import *

from components import (
    EmptyState, ErrorState, LoadingState, PageBody, PageHeader,
)

ROOMS_NS = "hifi-guest-rooms"
TYPES_NS = "hifi-room-types"
CONFIG_NS = "hifi-config"
# The characters a room password can use, in the order the function's
# scramble() counts them (chr 33 to 126). The compiled subset has no chr().
PRINTABLE = ("!\"#$%&'()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ"
             "[\\]^_`abcdefghijklmnopqrstuvwxyz{|}~")


class WelcomePage(App):
    room_number = State("")
    rooms_t = State("")
    loading = State(True)
    error = State("")
    needs_setup = State(False)
    found = State(False)
    guest = State("")
    username = State("")
    password = State("")
    valid_until = State("")
    room_label = State("")
    perks = State("")
    ssid = State("the hotel WiFi")
    shot = State(False)
    png = State("")
    show_png = State(False)

    async def on_mount(self):
        number = route.room_number                # before the first await
        set_title(f"Hi-Fi · Room {number}")
        on_table_change(self.changed)
        await self.settle()           # first draw done; see settle()
        self.room_number = number
        store.page_title = f"WiFi card · Room {number}"
        await self.load()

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
        if event["table"] == "" or event["table"] == self.rooms_t:
            await self.load()

    async def load(self):
        try:
            if self.rooms_t == "":
                self.rooms_t = self.pick(await workpeg.get_tables(ROOMS_NS))
                self.needs_setup = self.rooms_t == ""
            if self.rooms_t != "":
                rows = await workpeg.get_rows(self.rooms_t, limit=500)
                row = next((r for r in rows if r["data"].get(
                    "room_number", "") == self.room_number), None)
                self.found = row is not None
                if row is not None:
                    await self.read_hotel(row["data"])
                    self.show_room(row["data"])
            self.error = ""
        except Exception as e:
            if self.error != self.friendly(e.message):      # once per new error
                toast(self.friendly(e.message), kind="danger")
            self.error = self.friendly(e.message)
        self.loading = False

    async def retry(self):
        self.loading = True
        await self.load()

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

    def show_room(self, d):
        self.guest = d.get("guest_name", "")
        self.username = d.get("wifi_username", "")
        self.password = self.plain(d.get("wifi_password", ""))
        until = d.get("check_out_time", "")
        self.valid_until = (clock.format(dates.to_epoch(until[:19], "UTC"),
                                         "datetime") if until else "—")
        kind = d.get("room_type", "") or ""
        self.room_label = (f"Room {self.room_number} · {kind}" if kind
                           else f"Room {self.room_number}")

    async def read_hotel(self, d):
        """The network name from the hotel's config, and the room's speed
        and device cap from its room type."""
        t = await workpeg.get_tables(CONFIG_NS)
        if len(t) > 0:
            cfg = await workpeg.get_rows(self.pick(t), limit=1)
            if len(cfg) > 0:
                self.ssid = cfg[0]["data"].get("wifi_network", "") or \
                    "the hotel WiFi"
        kind = (d.get("room_type", "") or "").lower()
        self.perks = ""
        t = await workpeg.get_tables(TYPES_NS)
        if len(t) > 0:
            types = await workpeg.get_rows(self.pick(t), limit=200)
            spec = next((x["data"] for x in types if
                         (x["data"].get("name", "") or "").lower() == kind),
                        None)
            if spec is not None:
                rate = spec.get("rate_limit", "") or ""
                speed = "Unlimited speed"
                if rate != "":
                    speed = f"Up to {rate} bits/s"
                self.perks = (f"{speed} · up to "
                              f"{spec.get('max_devices', 1) or 1} devices")

    def copy_password(self):
        copy(self.password)
        toast("Password copied", kind="success")

    def show_to_guest(self):
        fullscreen.toggle()

    def export(self):
        self.shot = True

    def exported(self, url):
        self.png = url
        self.shot = False
        self.show_png = True

    def close_png(self):
        self.show_png = False

    def back(self):
        navigate(biz_url("/rooms"))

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
                Row(
                    Button("Back to Rooms", icon="arrow-left",
                           variant="link-gray", on_click=self.back),
                    align="center",
                ),
                PageHeader(
                    "id-badge-2", f"Room {self.room_number}'s WiFi card",
                    "Show it to the guest, print it, or copy the password.",
                    Wrap(
                        Button("", icon="copy", variant="outline-gray",
                               aria_label="Copy the password",
                               title="Copy the password",
                               on_click=self.copy_password,
                               visible=self.found and self.guest != ""),
                        Button("Print or Save", icon="printer",
                               variant="outline-gray",
                               on_click=self.export,
                               visible=self.found and self.guest != ""),
                        Button("Show to Guest", icon="maximize",
                               on_click=self.show_to_guest,
                               visible=self.found and self.guest != ""),
                        spacing=8, run_spacing=8,
                    ),
                ),
                self.body(),
                Modal(
                    Column(
                        Image(self.png, alt=f"WiFi card for room "
                                            f"{self.room_number}",
                              radius=16),
                        Text(f"To save it: right-click the card and choose "
                             f"Save. To print: press "
                             f"{'Cmd' if platform() == 'mac' else 'Ctrl'}+P.",
                             variant="muted"),
                        gap=16,
                    ),
                    open=self.show_png, on_close=self.close_png,
                    title="The guest's WiFi card", width=640,
                ),
                gap=16,
            ),
        )

    def body(self):
        if self.loading:
            return LoadingState("Getting the WiFi card…")
        elif self.error != "":
            return ErrorState(
                Button("Try again", variant="outline-gray", icon="refresh",
                       on_click=self.retry),
            )
        elif self.needs_setup:
            return EmptyState(
                "id-badge-2", "Hi-Fi isn't set up here",
                "Finish setting up Hi-Fi, then give a guest WiFi.",
                Link("Set up Hi-Fi", href=biz_url("/setup"), icon="settings"),
            )
        elif not self.found:
            return EmptyState(
                "door-off", f"There is no room {self.room_number}",
                "Choose a room on the Rooms page.",
                Button("Go to Rooms", variant="outline-gray",
                       on_click=self.back),
            )
        elif self.guest == "":
            return EmptyState(
                "door", f"Room {self.room_number} has no guest",
                "Give a guest WiFi first, and their card appears here.",
                Button("Go to Rooms", variant="outline-gray",
                       on_click=self.back),
            )
        else:
            return Center(self.card())

    def card(self):
        return Canvas(
            # the card and its shadow
            Rect(x=20, y=20, w=560, h=820, radius=16, fill="#ffffff",
                 shadow="rgba(15,23,42,0.22)", shadow_blur=32, shadow_y=12),
            # gradient header: rounded on top, squared where it meets the body
            Rect(x=20, y=20, w=560, h=250, radius=16,
                 fill={"linear": [20, 20, 580, 270],
                       "stops": [[0, "#0e7490"], [0.55, "#0891b2"],
                                 [1, "#4f46e5"]]}),
            Rect(x=20, y=210, w=560, h=60,
                 fill={"linear": [20, 20, 580, 270],
                       "stops": [[0, "#0e7490"], [0.55, "#0891b2"],
                                 [1, "#4f46e5"]]}),
            Circle(x=520, y=58, r=96, fill="#ffffff", opacity=0.08),
            Circle(x=96, y=236, r=54, fill="#ffffff", opacity=0.07),
            Circle(x=470, y=210, r=18, fill="#ffffff", opacity=0.1),
            # the WiFi glyph: three arcs over a dot
            Group(
                Arc(x=0, y=0, r=48, start=-2.36, end=-0.785,
                    stroke="#ffffff", width=7, opacity=0.55),
                Arc(x=0, y=0, r=32, start=-2.36, end=-0.785,
                    stroke="#ffffff", width=7, opacity=0.8),
                Arc(x=0, y=0, r=16, start=-2.36, end=-0.785,
                    stroke="#ffffff", width=7),
                Circle(x=0, y=0, r=6, fill="#ffffff"),
                x=300, y=132,
            ),
            CanvasText("WELCOME TO", x=300, y=180, align="center",
                       fill="#cffafe", font="600 13px sans-serif"),
            CanvasText(store.business or "Our Hotel", x=300, y=224,
                       align="center", fill="#ffffff",
                       font="bold 30px Georgia, 'Times New Roman', serif"),

            # the guest
            CanvasText("Here's your WiFi!", x=300, y=328,
                       align="center", fill="#0f172a",
                       font="bold 32px sans-serif"),
            CanvasText(f"Welcome, {self.guest[:26]} · {self.room_label}",
                       x=300, y=362, align="center",
                       fill="#64748b", font="16px sans-serif"),

            # the credential block
            Group(
                Rect(x=0, y=0, w=460, h=212, radius=12, fill="#f1f5f9",
                     stroke="#e2e8f0", width=1),
                Rect(x=0, y=0, w=6, h=212, radius=3, fill="#0891b2"),
                CanvasText("WiFi network", x=28, y=42, fill="#64748b",
                           font="14px sans-serif"),
                CanvasText(self.ssid[:24], x=432, y=42, align="right",
                           fill="#0f172a",
                           font="bold 17px sans-serif"),
                Line(x1=24, y1=62, x2=436, y2=62, stroke="#cbd5e1",
                     width=1, dash=[4, 6]),
                CanvasText("Username", x=28, y=92, fill="#64748b",
                           font="14px sans-serif"),
                CanvasText(self.username, x=432, y=92, align="right",
                           fill="#0f172a",
                           font="bold 17px ui-monospace, monospace"),
                Line(x1=24, y1=112, x2=436, y2=112, stroke="#cbd5e1",
                     width=1, dash=[4, 6]),
                CanvasText("Password", x=28, y=146, fill="#64748b",
                           font="14px sans-serif"),
                CanvasText(self.password, x=432, y=148, align="right",
                           fill="#0e7490",
                           font="bold 26px ui-monospace, monospace"),
                Line(x1=24, y1=166, x2=436, y2=166, stroke="#cbd5e1",
                     width=1, dash=[4, 6]),
                CanvasText("Works until", x=28, y=194, fill="#64748b",
                           font="14px sans-serif"),
                CanvasText(self.valid_until, x=432, y=194, align="right",
                           fill="#0f172a", font="bold 15px sans-serif"),
                x=70, y=392,
            ),
            CanvasText(self.perks, x=300, y=634, align="center",
                       fill="#64748b", font="13px sans-serif"),

            # QR placeholder (not scannable, and says so)
            Group(
                Rect(x=0, y=0, w=128, h=128, radius=8, fill="#ffffff",
                     stroke="#94a3b8", width=2, dash=[6, 5]),
                *[Rect(x=p[0], y=p[1], w=30, h=30, radius=4,
                       fill="#0f172a", opacity=0.75)
                  for p in [[12, 12], [86, 12], [12, 86]]],
                *[Rect(x=p[0] + 7, y=p[1] + 7, w=16, h=16, radius=3,
                       fill="#ffffff") for p in [[12, 12], [86, 12],
                                                 [12, 86]]],
                *[Rect(x=p[0] + 11, y=p[1] + 11, w=8, h=8, radius=2,
                       fill="#0f172a", opacity=0.75)
                  for p in [[12, 12], [86, 12], [12, 86]]],
                CanvasText("QR", x=101, y=106, align="center",
                           fill="#94a3b8", font="bold 14px sans-serif"),
                x=70, y=656,
            ),
            CanvasText("How to connect", x=226, y=678,
                       fill="#0f172a", font="bold 17px sans-serif"),
            CanvasText(f"1. Join {self.ssid[:24]}", x=226, y=708,
                       fill="#475569", font="14px sans-serif"),
            CanvasText("2. A page opens by itself", x=226, y=732,
                       fill="#475569", font="14px sans-serif"),
            CanvasText("3. Type the username and password", x=226, y=756,
                       fill="#475569", font="14px sans-serif"),
            CanvasText("Scan code coming soon", x=226, y=780,
                       fill="#94a3b8", font="italic 12px sans-serif"),

            # help line
            Line(x1=60, y1=804, x2=540, y2=804, stroke="#e2e8f0", width=1),
            CanvasText("Need help? Just ask us at the front desk. Enjoy "
                       "your stay!", x=300, y=826, align="center",
                       fill="#64748b", font="13px sans-serif"),
            width=600, height=860,
            capture=self.shot, on_export=self.exported,
        )
