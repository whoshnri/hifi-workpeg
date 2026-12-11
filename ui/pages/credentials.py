"""Credential history: every WiFi login Hi-Fi has issued, newest first.

Read a page of 100 at a time with limit/offset; the search box narrows the
page that is loaded. Passwords are not kept here (1.0.2): a room's current
password is on its row, shown on Rooms and its WiFi card, and the history
keeps who had which login and when.
"""
from workpeg import *

from components import (
    CredentialBadge, EmptyState, ErrorState, LoadingState, PageBody,
    PageHeader, Roomy,
)

CREDS_NS = "hifi-credentials"
PAGE = 100


class CredentialsPage(App):
    creds_t = State("")
    rows = State([])
    view = State([])
    shown = State([])
    offset = State(0)
    more = State(False)
    loading = State(True)
    error = State("")
    needs_setup = State(False)
    query = State("")

    async def on_mount(self):
        set_title("Hi-Fi · WiFi History")
        on_table_change(self.changed)
        await self.settle()           # first draw done; see settle()
        store.page_title = "WiFi History"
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
        if event["table"] == "" or event["table"] == self.creds_t:
            await self.load()

    async def load(self):
        try:
            if self.creds_t == "":
                self.creds_t = self.pick(await workpeg.get_tables(CREDS_NS))
                self.needs_setup = self.creds_t == ""
            if self.creds_t != "":
                rows = await workpeg.get_rows(self.creds_t, limit=PAGE,
                                              offset=self.offset)
                self.rows = rows
                self.more = len(rows) == PAGE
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

    def when(self, value):
        if value:
            return clock.format(dates.to_epoch(value[:19], "UTC"), "datetime")
        return "—"

    def status_of(self, d, now):
        """Deadline on read: an active credential past its expiry shows as
        expired whether or not anything wrote that down yet."""
        status = d.get("status", "revoked") or "revoked"
        until = d.get("expires_at", "")
        if status == "active" and until and \
                dates.to_epoch(until[:19], "UTC") < now:
            return "expired"
        return status

    def derive(self):
        now = clock.now()
        self.view = [{
            "room": r["data"].get("room_number", ""),
            "guest": r["data"].get("guest_name", "") or "—",
            "username": r["data"].get("username", ""),
            "created": self.when(r["data"].get("created_at", "")),
            "expires": self.when(r["data"].get("expires_at", "")),
            "status": self.status_of(r["data"], now),
        } for r in self.rows]
        self.refilter()

    def refilter(self):
        q = self.query.strip().lower()
        self.shown = [v for v in self.view
                      if q == "" or q in v["room"].lower()
                      or q in v["guest"].lower()
                      or q in v["username"].lower()]

    def set_query(self, value):
        self.query = value
        self.refilter()


    async def prev_page(self):
        if self.offset == 0:
            return
        self.offset = max(0, self.offset - PAGE)
        await self.load()

    async def next_page(self):
        if not self.more:
            return
        self.offset = self.offset + PAGE
        await self.load()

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

    def go_rooms(self):
        navigate(biz_url("/rooms"))

    def build(self):
        return PageBody(
            Column(
                PageHeader(
                    "key", "WiFi History",
                    "Every WiFi login Hi-Fi has given out, newest first.",
                    Button("Rooms", icon="bed", variant="outline-gray",
                           on_click=self.go_rooms,
                           visible=not self.needs_setup),
                ),
                self.body(),
                gap=16,
            ),
        )

    def body(self):
        if self.loading:
            return LoadingState("Loading WiFi history…")
        elif self.error != "":
            return ErrorState(
                Button("Try again", variant="outline-gray", icon="refresh",
                       on_click=self.retry),
            )
        elif self.needs_setup:
            return EmptyState(
                "key", "No WiFi history here yet",
                "Hi-Fi isn't set up in this business, or you cannot see its "
                "tables. Setup takes a few minutes.",
                Link("Set up Hi-Fi", href=biz_url("/setup"), icon="settings"),
            )
        elif len(self.rows) == 0 and self.offset == 0:
            return EmptyState(
                "key", "No WiFi passwords given out yet",
                "Every time a guest gets WiFi, or a new password, it is "
                "listed here.",
                Link("Go to Rooms", href=biz_url("/rooms"), icon="bed"),
            )
        else:
            return Table(
                TableHeader(
                    TableCell(title="Room"),
                    TableCell(title="Guest"),
                    TableCell(title="Username"),
                    TableCell(title="Given"),
                    TableCell(title="Works until"),
                    TableCell(title="Status"),
                ),
                *[TableRow(
                    TableCell(Roomy(Text(v["room"], weight="semibold"))),
                    TableCell(Text(v["guest"], weight="medium")),
                    TableCell(Text(v["username"], style={
                        "fontFamily": "ui-monospace, monospace"})),
                    TableCell(title=v["created"], nowrap=True),
                    TableCell(title=v["expires"], nowrap=True),
                    TableCell(CredentialBadge(v["status"])),
                ) for v in self.shown],
                toolbar=Row(
                    Input(Icon("search"),
                          TextInput(value=self.query,
                                    on_change=self.set_query,
                                    placeholder="Find a room, guest or "
                                                "username"),
                          label=""),
                    align="center",
                ),
                footer=Row(
                    Text(f"Showing {self.offset + 1}–"
                         f"{self.offset + len(self.rows)}", variant="caption"),
                    Spacer(),
                    Button("Previous", icon="chevron-left",
                           variant="outline-gray",
                           on_click=self.prev_page),
                    Button("Next", icon="chevron-right",
                           icon_position="right", variant="outline-gray",
                           on_click=self.next_page),
                    gap=8, align="center",
                ),
                key="creds-table",
            )
