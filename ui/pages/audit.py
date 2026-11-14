"""Security audit: the router cross-checked against the tables.

The function works the issues out on every router sync (see audit_flags in
function/app/main.py) and records each one as a row of hifi-audit-issues:
open while it lasts, then resolved with when and how ("Fixed by Hi-Fi" or
"No longer found"). So the list survives a reload, and Resolved is the
audit's history. "Run audit" asks for a fresh sync; each Fix asks the
function to fix that issue, then audits again.
"""
from workpeg import *

from components import (
    EmptyState, ErrorState, LoadingState, PageBody, PageHeader, Roomy,
    SeverityBadge, StatCard,
)

ROUTER_NS = "hifi-router"
ISSUES_NS = "hifi-audit-issues"


class AuditPage(App):
    router_t = State("")
    issues_t = State("")
    history = State([])
    status_id = State(0)
    loading = State(True)
    error = State("")
    needs_setup = State(False)
    running = State(False)
    revoking = State(False)
    confirming = State(False)
    working = State(False)         # a fix or demo seeding is running
    confirm_seed = State(False)
    n_fixable = State(0)
    raw_flags = State([])          # the last sync's findings, as sent
    status_ok = State(False)       # that sync reached the router
    recording = State(False)

    flags = State([])
    shown = State([])
    severity = State("all")
    checked_ms = State(0)
    reachable = State(True)
    fn_missing = State(False)
    last_error = State("")
    told = State("")              # the router problem last put in a toast
    last_result = State("")
    n_critical = State(0)
    n_warning = State(0)
    n_info = State(0)
    n_expired = State(0)
    n_unknown = State(0)
    n_orphan = State(0)

    async def on_mount(self):
        set_title("Hi-Fi · Security Check")
        on_table_change(self.changed)
        await self.settle()           # first draw done; see settle()
        store.page_title = "Security Check"
        await self.load()

    async def settle(self):
        """Wait one tick. A state change while the page's first draw is
        still running re-renders the shell, which clears the outlet, and the
        runtime then refuses to redraw this page into it (it is mid-render),
        so the page stays blank until a reload. Every on_mount awaits this
        before it changes any state."""
        return None

    async def changed(self, event):
        if event["table"] == "" or event["table"] == self.router_t or \
                event["table"] == self.issues_t:
            await self.load()

    async def load(self):
        try:
            if self.router_t == "":
                t = await workpeg.get_tables(ROUTER_NS)
                self.router_t = t[0]["uuid"] if len(t) > 0 else ""
                self.needs_setup = self.router_t == ""
            if self.router_t != "":
                rows = await workpeg.get_rows(self.router_t, limit=1)
                if len(rows) > 0:
                    self.status_id = rows[0]["id"]
                    self.apply(rows[0]["data"])
                await self.record([])
                await self.load_issues()
            self.error = ""
        except Exception as e:
            if self.error != self.friendly(e.message):      # once per new error
                toast(self.friendly(e.message), kind="danger")
            self.error = self.friendly(e.message)
        self.loading = False

    def issue_data(self, d):
        """Every issues column: an update replaces data whole."""
        return {
            "issue_key": d.get("issue_key", ""), "type": d.get("type", ""),
            "severity": d.get("severity", ""),
            "room_number": d.get("room_number", ""),
            "login": d.get("login", ""), "detail": d.get("detail", ""),
            "status": d.get("status", ""),
            "first_seen": d.get("first_seen", ""),
            "updated_at": d.get("updated_at", ""),
            "resolved_at": d.get("resolved_at", ""),
            "resolution": d.get("resolution", ""),
        }

    async def find_or_make_issues(self):
        if self.issues_t == "":
            t = await workpeg.get_tables(ISSUES_NS)
            if len(t) > 0:
                self.issues_t = t[0]["uuid"]
            else:
                cols = ["issue_key", "type", "severity", "room_number",
                        "login", "detail", "status", "first_seen",
                        "updated_at", "resolved_at", "resolution"]
                made = await workpeg.create_table({
                    "name": "Hi-Fi audit issues", "namespace": ISSUES_NS,
                    "alias": "audit_issues", "permission": "760",
                    "columns": [{"id": c, "name": c, "type": "text",
                                 "position": 1000 * (i + 1)}
                                for i, c in enumerate(cols)],
                })
                self.issues_t = made["uuid"]

    async def record(self, fixed_keys):
        """Write the last sync's findings into the issue history: one row
        per issue, ever. New issues are added, a resolved one that is back
        reopens, an open one is updated only if its detail or severity
        changed, and an open one the sync no longer found is resolved: as
        fixed by Hi-Fi when this page just fixed it, else as no longer
        found. An audit that finds what the last one found writes nothing.

        The page does this, not the function, so the function's call stays
        small and inside its deadline whatever the number of issues."""
        if self.recording or not self.status_ok:
            return
        self.recording = True
        try:
            await self.find_or_make_issues()
            rows = await workpeg.get_rows(self.issues_t, limit=500)
            now = dates.now("UTC", True)
            # One row per issue: two overlapping audits can both have added
            # one. Keep the oldest; drop the rest; stay open if any was.
            keep = {}
            live = {}
            extras = []
            for r in rows:
                key = r["data"].get("issue_key", "")
                if r["data"].get("status", "") == "open":
                    live[key] = r["data"]
                cur = keep.get(key, None)
                if cur is None:
                    keep[key] = r
                elif r["data"].get("first_seen", "") < \
                        cur["data"].get("first_seen", ""):
                    extras.append(cur)
                    keep[key] = r
                else:
                    extras.append(r)
            for x in extras:
                try:
                    await workpeg.delete_row(self.issues_t, x["id"])
                except Exception as e:
                    # A delete answers 204, which this SDK's helper still
                    # parses as JSON; that error means it worked.
                    if "JSON" not in e.message:
                        print(f"duplicate issue not removed: {e.message}")
            found = {}
            for f in self.raw_flags:
                found[self.key_of(f)] = f
            fresh = []
            for key in found:
                f = found[key]
                row = keep.get(key, None)
                if row is None:
                    fresh.append({"data": {
                        "issue_key": key, "type": f.get("type", ""),
                        "severity": f.get("severity", ""),
                        "room_number": f.get("room", ""),
                        "login": f.get("user", ""),
                        "detail": f.get("detail", ""), "status": "open",
                        "first_seen": now, "updated_at": now,
                        "resolved_at": "", "resolution": ""},
                        "position": clock.now()})
                else:
                    d = self.issue_data(row["data"])
                    # Write when the stored row is not open (resolved, or a
                    # duplicate that was open got dropped) or it changed.
                    if row["data"].get("status", "") != "open" or \
                            d["detail"] != f.get("detail", "") or \
                            d["severity"] != f.get("severity", ""):
                        d["status"] = "open"
                        d["resolved_at"] = ""
                        d["resolution"] = ""
                        d["detail"] = f.get("detail", "")
                        d["severity"] = f.get("severity", "")
                        d["updated_at"] = now
                        await workpeg.update_row(self.issues_t, row["id"],
                                                 {"data": d})
            for key in keep:
                row = keep[key]
                if (row["data"].get("status", "") == "open"
                        or key in live) and key not in found:
                    d = self.issue_data(row["data"])
                    d["status"] = "resolved"
                    d["resolved_at"] = now
                    d["resolution"] = ("Fixed by Hi-Fi" if key in fixed_keys
                                       else "Went away by itself")
                    await workpeg.update_row(self.issues_t, row["id"],
                                             {"data": d})
            if len(fresh) > 0:
                await workpeg.add_rows(self.issues_t, fresh)
        except Exception as e:
            toast(f"Couldn't save the list of problems. "
                  f"{self.friendly(e.message)}", kind="danger")
        self.recording = False

    async def load_issues(self):
        """Open issues and the resolved history, from the issues table. The
        first audit after an update creates it; until then the findings
        come from the status row (apply)."""
        if self.issues_t == "":
            t = await workpeg.get_tables(ISSUES_NS)
            self.issues_t = t[0]["uuid"] if len(t) > 0 else ""
        if self.issues_t == "":
            return
        rows = await workpeg.get_rows(self.issues_t, limit=300)
        found = []
        done = []
        for r in rows:
            d = r["data"]
            item = {"type": d.get("type", ""),
                    "severity": d.get("severity", "info"),
                    "room": d.get("room_number", ""),
                    "user": d.get("login", ""),
                    "detail": d.get("detail", ""),
                    "since": self.when(d.get("first_seen", "")),
                    "resolution": d.get("resolution", ""),
                    "resolved": self.when(d.get("resolved_at", ""))}
            if d.get("status", "") == "open":
                found.append(item)
            else:
                done.append(item)
        self.set_findings(found)
        self.history = [{
            "title": self.title_of(x["type"]),
            "room": x["room"] or "—", "user": x["user"] or "—",
            "resolution": x["resolution"], "resolved": x["resolved"],
            "since": x["since"], "severity": x["severity"],
        } for x in done]

    def when(self, value):
        if value:
            return clock.format(dates.to_epoch(value[:19], "UTC"), "relative")
        return ""

    def title_of(self, kind):
        titles = {
            "expired_active": "Expired password still works",
            "unknown_session": "Unknown device online",
            "vacant_with_credentials": "WiFi on in an empty room",
            "orphan_router_user": "WiFi with no guest on record",
            "device_limit_exceeded": "Too many devices",
            "overdue_checkout": "Guest past checkout",
            "stale_credential": "Old password (over 7 days)",
            "disabled_user": "Old switched-off password",
        }
        return titles.get(kind, kind)

    async def retry(self):
        self.loading = True
        await self.load()

    def apply(self, d):
        at = d.get("checked_at", "")
        self.checked_ms = dates.to_epoch(at[:19], "UTC") if at else 0
        self.reachable = d.get("reachable", False) or self.checked_ms == 0
        self.fn_missing = d.get("pending_action", "") != ""
        self.last_error = d.get("last_error", "") or ""
        # Errors are toasts; a reload repeats none, a new problem is told.
        if not self.reachable and not self.fn_missing:
            problem = self.last_error or ("Can't reach the router. Check "
                                          "that it is turned on.")
            if problem != self.told:
                toast(f"{problem} The list below may be out of date.",
                      kind="danger")
            self.told = problem
        else:
            self.told = ""
        self.last_result = d.get("last_result", "") or ""
        self.raw_flags = json.loads(d.get("flags_json", "") or "[]")
        # Only a sync that reached the router says what is (and is not)
        # wrong; an unreachable one carries no findings at all.
        self.status_ok = (d.get("reachable", False) == True  # noqa: E712
                          and self.checked_ms > 0 and not self.fn_missing)
        if self.issues_t == "":
            self.set_findings([{
                "type": f.get("type", ""), "severity": f.get("severity", ""),
                "room": f.get("room", ""), "user": f.get("user", ""),
                "detail": f.get("detail", ""), "since": "",
            } for f in json.loads(d.get("flags_json", "") or "[]")])

    def set_findings(self, raw):
        self.flags = [{
            "severity": f["severity"] or "info",
            "title": self.title_of(f["type"]),
            "type": f["type"],
            "room": f["room"] or "—",
            "user": f["user"] or "—",
            "detail": f["detail"],
            "since": f"First spotted {f['since']}" if f["since"] else "",
            # Fix by room when there is one, else by login.
            "target": f["room"] or f["user"],
            "fix_label": ("Check out" if f["type"] == "overdue_checkout"
                          else "New password"
                          if f["type"] == "stale_credential" else "Fix"),
            # A vacant room in its auto-revoke-off grace period is fine.
            "fixable": not (f["type"] == "vacant_with_credentials"
                            and f["severity"] == "info"),
        } for f in raw]
        self.n_fixable = len([f for f in self.flags if f["fixable"]
                              and f["type"] != "overdue_checkout"])
        self.n_critical = len([f for f in raw if f["severity"] == "critical"])
        self.n_warning = len([f for f in raw if f["severity"] == "warning"])
        self.n_info = len([f for f in raw if f["severity"] == "info"])
        self.n_expired = len([f for f in raw
                              if f["type"] == "expired_active"])
        self.n_unknown = len([f for f in raw
                              if f["type"] == "unknown_session"])
        self.n_orphan = len([f for f in raw if f["type"] in [
            "vacant_with_credentials", "orphan_router_user"]])
        self.refilter()

    def refilter(self):
        self.shown = [f for f in self.flags
                      if self.severity == "all"
                      or f["severity"] == self.severity]

    def set_severity(self, value):
        self.severity = value or "all"
        self.refilter()

    async def command(self, pending):
        self.told = ""                # a press always hears how it went
        saved = await workpeg.update_row(self.router_t, self.status_id, {
            "data": {"kind": "router", "pending_action": pending},
        })
        self.apply(saved["data"])
        await self.record([])
        await self.load_issues()
        if self.fn_missing:
            toast("Can't reach the router right now. Please try "
                  "again in a moment.", kind="danger")
        elif not self.reachable:
            pass                      # apply() has just told it
        else:
            toast(self.last_result or "Audit complete.", kind="success")

    async def run_audit(self):
        if self.running or self.status_id == 0:
            return
        self.running = True
        try:
            await self.command("audit")
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.running = False

    async def act(self, pendings, fixed_keys):
        """Fixes or demo seeding (one command each, in order), then a fresh
        audit and the history written from it: the issues this page asked to
        fix are resolved as fixed by Hi-Fi. A refusal is toasted."""
        if self.working or self.status_id == 0:
            return
        self.working = True
        ok = True
        message = ""
        try:
            for pending in pendings:
                if ok:
                    saved = await workpeg.update_row(
                        self.router_t, self.status_id,
                        {"data": {"kind": "router",
                                  "pending_action": pending}})
                    d = saved["data"]
                    if d.get("pending_action", "") != "":
                        ok = False
                        toast("Can't reach the router right now. Please try "
                              "again in a moment.", kind="danger")
                    else:
                        message = d.get("last_result", "") or "Done."
            if ok:
                toast(message, kind="success")
                saved = await workpeg.update_row(
                    self.router_t, self.status_id,
                    {"data": {"kind": "router", "pending_action": "audit"}})
                self.apply(saved["data"])
                await self.record(fixed_keys)
                await self.load_issues()
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.working = False

    def key_of(self, f):
        return f"{f.get('type', '')}|{f.get('room', '')}|{f.get('user', '')}"

    async def fix_all(self):
        keys = [self.key_of(f) for f in self.raw_flags
                if f.get("type", "") != "overdue_checkout"]
        await self.act(["fix"], keys)

    async def fix_one(self, kind, target):
        keys = [self.key_of(f) for f in self.raw_flags
                if f.get("type", "") == kind
                and (f.get("room", "") == target
                     or f.get("user", "") == target)]
        await self.act([f"fix:{kind}:{target}"], keys)

    def ask_seed(self):
        self.confirm_seed = True

    def cancel_seed(self):
        self.confirm_seed = False

    async def seed(self):
        self.confirm_seed = False
        await self.act(["seed_demo", "seed_demo_overdue"], [])

    def ask_revoke(self):
        self.confirming = True

    def cancel_revoke(self):
        self.confirming = False

    async def revoke(self):
        if self.revoking or self.status_id == 0:
            return
        self.revoking = True
        try:
            await self.command("revoke_expired")
            self.confirming = False
        except Exception as e:
            toast(self.friendly(e.message), kind="danger")
        self.revoking = False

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
                    "Security Check",
                    "Hi-Fi compares the router with your rooms to find WiFi "
                    "that should not be on.",
                    Wrap(
                        Button("Add Practice Problems", icon="flask",
                               variant="ghost-gray",
                               on_click=self.ask_seed,
                               visible=not self.needs_setup),
                        Button("Turn Off Expired", icon="key-off",
                               variant="outline-gray",
                               on_click=self.ask_revoke,
                               visible=self.n_expired > 0),
                        self.fix_all_button(),
                        self.run_button(),
                        spacing=8, run_spacing=8,
                    ),
                ),
                self.body(),
                Modal(
                    Column(
                        Text(f"This turns off {self.n_expired} expired "
                             f"password(s) and disconnects those devices. "
                             f"Guests stay checked in; use Add More Time on "
                             f"the Rooms page to give WiFi back.",
                             variant="muted"),
                        Row(Spacer(),
                            Button("Cancel", variant="outline-gray",
                                   on_click=self.cancel_revoke),
                            self.revoke_button(),
                            gap=8),
                        gap=16,
                    ),
                    open=self.confirming, on_close=self.cancel_revoke,
                    title="Turn off expired passwords?",
                ),
                Modal(
                    Column(
                        Text("This adds a few practice problems, so you can "
                             "try fixing them: WiFi with no guest, an old "
                             "and an expired password, WiFi left on in an "
                             "empty room, and a guest past checkout. They "
                             "are real changes on your router, all named "
                             "demo, and fixing them removes them."),
                        Text("Use it on a test router, not a live hotel.",
                             variant="muted"),
                        Row(Spacer(),
                            Button("Cancel", variant="outline-gray",
                                   on_click=self.cancel_seed),
                            Button("Add Practice Problems", icon="flask",
                                   on_click=self.seed),
                            gap=8),
                        gap=16,
                    ),
                    open=self.confirm_seed, on_close=self.cancel_seed,
                    title="Add practice problems?",
                ),
                gap=16,
            ),
        )

    def fix_all_button(self):
        if self.working:
            return Button("Working…", disabled=True)
        else:
            return Button("Fix All", icon="tool", variant="outline-gray",
                          on_click=self.fix_all,
                          visible=self.n_fixable > 0)

    def run_button(self):
        if self.running:
            return Button("Checking…", disabled=True)
        else:
            return Button("Check Now", icon="shield-search",
                          on_click=self.run_audit,
                          visible=not self.needs_setup)

    def revoke_button(self):
        if self.revoking:
            return Button("Turning off…", disabled=True)
        else:
            return Button("Turn Off Expired", error=True,
                          on_click=self.revoke)

    def body(self):
        if self.loading:
            return LoadingState("Loading the last check…")
        elif self.error != "":
            return ErrorState(
                Button("Try again", variant="outline-gray", icon="refresh",
                       on_click=self.retry),
            )
        elif self.needs_setup:
            return EmptyState(
                "shield-lock", "Nothing to check yet",
                "Hi-Fi isn't set up in this business, or you cannot see its "
                "tables. Setup takes a few minutes.",
                Link("Set up Hi-Fi", href=biz_url("/setup"), icon="settings"),
            )
        else:
            return Column(
                Wrap(
                    StatCard("clock-x", "EXPIRED PASSWORDS",
                             f"{self.n_expired}", "ran out but still work"),
                    StatCard("device-unknown", "UNKNOWN DEVICES",
                             f"{self.n_unknown}", "online, not a guest"),
                    StatCard("key", "WIFI WITH NO GUEST", f"{self.n_orphan}",
                             "on, but nobody is staying"),
                    StatCard("shield-exclamation", "ALL PROBLEMS",
                             f"{len(self.flags)}",
                             f"{self.n_critical} urgent · {self.n_warning} "
                             f"important · {self.n_info} notes"),
                    spacing=16, run_spacing=16,
                ),
                self.findings(),
                gap=16,
            )

    def findings(self):
        if self.checked_ms == 0 and len(self.history) == 0:
            return EmptyState(
                "shield-search", "No check has run yet",
                "Press Check Now to compare the router with your rooms.",
                Text("It takes a few seconds.", variant="caption"),
            )
        else:
            return Column(
                Row(
                    ToggleGroup(
                        ToggleButton(Text("All problems"), value="all"),
                        ToggleButton(Text("Urgent"), value="critical"),
                        ToggleButton(Text("Important"), value="warning"),
                        ToggleButton(Text("Notes"), value="info"),
                        ToggleButton(Icon("history"), Text("Fixed"),
                                     value="resolved"),
                        value=self.severity, on_change=self.set_severity,
                        label="Show",
                    ),
                    Spacer(),
                    Text(f"Checked "
                         f"{clock.format(self.checked_ms, 'relative')}",
                         variant="caption", visible=self.checked_ms > 0),
                    align="center",
                ),
                self.issue_list(),
                gap=16,
            )

    def issue_list(self):
        if self.severity == "resolved":
            return self.history_table()
        elif len(self.flags) == 0:
            return EmptyState(
                "shield-check", "All clear",
                f"No problems found. Last checked "
                f"{clock.format(self.checked_ms, 'relative')}.",
                Button("Add Practice Problems", icon="flask",
                       variant="outline-gray", on_click=self.ask_seed),
            )
        elif len(self.shown) == 0:
            return EmptyState(
                "filter", "Nothing here",
                "Other problems are under All problems.",
                Text("", variant="caption"),
            )
        else:
            return Table(
                TableHeader(
                    TableCell(title="How serious"),
                    TableCell(title="Problem"),
                    TableCell(title="Room"),
                    TableCell(title="Username"),
                    TableCell(title="What we found"),
                    TableCell(title=""),
                ),
                *[TableRow(
                    TableCell(Roomy(SeverityBadge(f["severity"]))),
                    TableCell(Text(f["title"], weight="medium")),
                    TableCell(title=f["room"]),
                    TableCell(Text(f["user"],
                                   style={"fontFamily":
                                          "ui-monospace, monospace"})),
                    TableCell(Column(
                        Text(f["detail"], variant="muted"),
                        Text(f["since"], variant="caption",
                             visible=f["since"] != ""),
                        gap=4)),
                    TableCell(Button(
                        f["fix_label"], icon="tool", variant="outline-gray",
                        visible=f["fixable"],
                        on_click=lambda: self.fix_one(f["type"],
                                                      f["target"]))),
                ) for f in self.shown],
                key="audit-table",
            )

    def history_table(self):
        if len(self.history) == 0:
            return EmptyState(
                "history", "Nothing fixed yet",
                "Problems you fix, and ones that go away, are kept here.",
                Text("", variant="caption"),
            )
        else:
            return Table(
                TableHeader(
                    TableCell(title="How serious"),
                    TableCell(title="Problem"),
                    TableCell(title="Room"),
                    TableCell(title="Username"),
                    TableCell(title="What happened"),
                ),
                *[TableRow(
                    TableCell(Roomy(SeverityBadge(h["severity"]))),
                    TableCell(Text(h["title"], weight="medium")),
                    TableCell(title=h["room"]),
                    TableCell(Text(h["user"],
                                   style={"fontFamily":
                                          "ui-monospace, monospace"})),
                    TableCell(Column(
                        Text(h["resolution"]),
                        Text(f"{h['resolved']} · first spotted {h['since']}",
                             variant="caption"),
                        gap=4)),
                ) for h in self.history],
                page_size=25,
                key="audit-history",
            )
