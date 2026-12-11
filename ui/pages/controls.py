"""Kids & Controls: what each protection profile blocks, and who is on it.

A protection profile is a list of blocked sites. On the router it is an
address list, filled with the address of each guest given that profile when
they log in, and firewall rules that turn away those sites for it (see
sync_protection in function/app/main.py). A guest gets a profile at
check-in, "This WiFi is for a child", or later from the Rooms page.

This page edits the profiles in the hifi-protection table itself, with no
deadline, and marks them "not sent yet". "Push to Router" asks the function
to bring the router's rules in line; it works in batches inside the hook's
deadline, so the page asks again while the function says some are left.
"""
from workpeg import *

from components import (
    EmptyState, ErrorState, LoadingState, PageBody, PageHeader, Roomy,
)

PROTECTION_NS = "hifi-protection"
ROUTER_NS = "hifi-router"
ROOMS_NS = "hifi-guest-rooms"


class ControlsPage(App):
    prot_t = State("")
    router_t = State("")
    rooms_t = State("")
    status_id = State(0)
    loading = State(True)
    error = State("")
    needs_setup = State(False)      # Hi-Fi itself is not set up
    no_profiles = State(False)      # the protection table is not there yet
    busy = State(False)
    pushing = State(False)
    unsent = State(False)           # edits the router does not have yet
    rows = State([])
    profiles = State([])
    checked = State("")

    dialog = State("")              # "", "edit", "new"
    edit_id = State(0)
    edit_key = State("")
    edit_name = State("")
    edit_desc = State("")
    edit_sites = State([])          # one site per row in the editor

    async def on_mount(self):
        set_title("Hi-Fi · Kids & Controls")
        on_table_change(self.changed)
        await self.settle()           # first draw done; see settle()
        store.page_title = "Kids & Controls"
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
        """Wait one tick: a state change while the first draw is running
        blanks the page (see DashboardPage.settle)."""
        return None

    async def changed(self, event):
        if event["table"] == "" or event["table"] == self.prot_t or \
                event["table"] == self.router_t:
            await self.load()

    # ---- reading ------------------------------------------------------------

    async def load(self):
        try:
            if self.router_t == "":
                self.router_t = self.pick(await workpeg.get_tables(ROUTER_NS))
                self.rooms_t = self.pick(await workpeg.get_tables(ROOMS_NS))
                self.needs_setup = self.router_t == "" or self.rooms_t == ""
            if self.prot_t == "":
                self.prot_t = self.pick(await workpeg.get_tables(PROTECTION_NS))
            self.no_profiles = self.prot_t == ""
            if not self.needs_setup:
                srows = await workpeg.get_rows(self.router_t, limit=1)
                status = srows[0]["data"] if len(srows) > 0 else {}
                if len(srows) > 0:
                    self.status_id = srows[0]["id"]
                at = status.get("checked_at", "")
                self.checked = (clock.format(dates.to_epoch(at[:19], "UTC"),
                                             "relative") if at else "")
                rooms = await workpeg.get_rows(self.rooms_t, limit=500)
                if self.prot_t != "":
                    self.rows = await workpeg.get_rows(self.prot_t, limit=100)
                self.derive(json.loads(status.get("devices_json", "")
                                       or "{}"), rooms)
            self.error = ""
        except Exception as e:
            if self.error != self.friendly(e.message):      # once per new error
                toast(self.friendly(e.message), kind="danger")
            self.error = self.friendly(e.message)
        self.loading = False

    async def retry(self):
        self.loading = True
        await self.load()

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

    def slug_of(self, name):
        """A profile name as Hi-Fi stores it: "Homework Time" ->
        homework-time."""
        out = ""
        for ch in name.strip().lower():
            if ch in "abcdefghijklmnopqrstuvwxyz0123456789":
                out = out + ch
            elif out != "" and out[-1:] != "-":
                out = out + "-"
        if out[-1:] == "-":
            out = out[:-1]
        return out

    def sites_of(self, text):
        """Sites from a text: one per line, or separated by commas or
        spaces."""
        sites = []
        word = ""
        for ch in f"{text} ":
            if ch in ", \n\t;":
                w = word.strip().lower()
                if w != "" and w not in sites:
                    sites.append(w)
                word = ""
            else:
                word = word + ch
        return sites

    def derive(self, devices, rooms):
        guest_of = {}
        for r in rooms:
            d = r["data"]
            guest_of[d.get("room_number", "")] = d.get("guest_name", "")
        on = {}
        for number in devices:
            key = devices[number].get("protection", "unrestricted") or \
                "unrestricted"
            line = f"{number} {guest_of.get(number, '')}".strip()
            on[key] = on.get(key, []) + [line]
        items = []
        for r in self.rows[::-1]:
            d = r["data"]
            key = d.get("profile_name", "")
            sites = self.sites_of(d.get("blocked_domains", "") or "")
            guests = on.get(key, [])
            items.append({
                "id": r["id"], "key": key, "label": self.pretty(key),
                "description": d.get("description", "") or "",
                "sites": ", ".join(sites[:8]) +
                (f" and {len(sites) - 8} more" if len(sites) > 8 else ""),
                "count": f"{len(sites)} site(s) blocked" if len(sites) > 0
                else "Nothing blocked",
                "is_default": d.get("is_default", False) == True,  # noqa
                "guests": ", ".join(guests) if len(guests) > 0
                else "No guests on this profile right now",
                "n_guests": len(guests),
                "created_at": d.get("created_at", "") or "",
                "raw_sites": "\n".join(sites),
                "site_list": sites,
            })
        self.profiles = items

    # ---- changing -----------------------------------------------------------

    async def router_command(self, pending):
        """One command for the function; returns its message, or "" when it
        did not run (that is toasted)."""
        saved = await workpeg.update_row(self.router_t, self.status_id, {
            "data": {"kind": "router", "pending_action": pending}})
        d = saved["data"]
        if d.get("pending_action", "") != "":
            toast("Can't reach the router right now. Please try "
                  "again in a moment.", kind="danger")
            return ""
        return d.get("last_result", "") or "Done."

    async def push(self, first):
        """Send the profiles to the router, asking again (a few rounds at
        most) while the function says some changes are still to send."""
        if self.pushing or self.status_id == 0:
            return
        self.pushing = True
        try:
            message = await self.router_command(first)
            rounds = 0
            for attempt in range(4):
                if message != "" and "again" in message:
                    message = await self.router_command("push_protection")
                    rounds += 1
            if message != "":
                toast(message, kind="success")
                if "again" not in message:
                    self.unsent = False
            await self.load()
        except Exception as e:
            toast(f"Couldn't update the router. {self.friendly(e.message)}",
                  kind="danger")
        self.pushing = False

    async def set_up(self):
        await self.push("setup_protection")

    async def push_now(self):
        await self.push("push_protection")

    def open_new(self):
        self.edit_id = 0
        self.edit_key = ""
        self.edit_name = ""
        self.edit_desc = ""
        self.edit_sites = [""]
        self.dialog = "new"

    def open_edit(self, row_id):
        p = next((x for x in self.profiles if x["id"] == row_id), None)
        if p is None:
            return
        self.edit_id = row_id
        self.edit_key = p["key"]
        self.edit_name = p["label"]
        self.edit_desc = p["description"]
        self.edit_sites = p["site_list"] + [""]   # a blank row to type in
        self.dialog = "edit"

    def close_dialog(self):
        self.dialog = ""

    def set_name(self, value):
        self.edit_name = value

    def set_desc(self, value):
        self.edit_desc = value

    def set_site(self, index, value):
        self.edit_sites = [value if i == index else x
                           for i, x in enumerate(self.edit_sites)]

    def add_site(self):
        self.edit_sites = self.edit_sites + [""]

    def remove_site(self, index):
        left = [x for i, x in enumerate(self.edit_sites) if i != index]
        self.edit_sites = left if len(left) > 0 else [""]

    def typed_sites(self):
        """Every site in the rows, tidied and without repeats. A row may
        hold a pasted list ("a.com, b.com"): each one counts."""
        out = []
        for row in self.edit_sites:
            for site in self.sites_of(row):
                if site not in out:
                    out.append(site)
        return out

    def row_data(self, key, desc, sites, is_default, created):
        return {"profile_name": key, "description": desc,
                "blocked_domains": ",".join(sites),
                "is_default": is_default, "created_at": created}

    async def save(self):
        if self.busy:
            return
        key = self.edit_key if self.dialog == "edit" else \
            self.slug_of(self.edit_name)
        if key == "":
            toast("Please give the profile a name.", kind="warning")
            return
        if self.dialog == "new" and any(p["key"] == key
                                        for p in self.profiles):
            toast(f"There is already a profile called {self.pretty(key)}.",
                  kind="warning")
            return
        sites = self.typed_sites()
        self.busy = True
        try:
            if self.dialog == "edit":
                p = next((x for x in self.profiles
                          if x["id"] == self.edit_id), None)
                await workpeg.update_row(self.prot_t, self.edit_id, {
                    "data": self.row_data(
                        key, self.edit_desc.strip(), sites,
                        p["is_default"] if p is not None else False,
                        p["created_at"] if p is not None else "")})
            else:
                await workpeg.add_row(self.prot_t, {
                    "data": self.row_data(key, self.edit_desc.strip(), sites,
                                          False, dates.now("UTC", True)),
                    "position": clock.now()})
            self.dialog = ""
            self.unsent = True
            toast(f"Saved {self.pretty(key)}. Press Push to Router to send "
                  f"it to the router.", kind="success")
            await self.load()
        except Exception as e:
            toast(f"Couldn't save the profile. {self.friendly(e.message)}",
                  kind="danger")
        self.busy = False

    async def make_default(self, row_id):
        """One default: the chosen profile becomes it, the rest stop being
        it. New check-ins with no choice get the default."""
        if self.busy:
            return
        self.busy = True
        try:
            for p in self.profiles:
                want = p["id"] == row_id
                if want != p["is_default"]:
                    await workpeg.update_row(self.prot_t, p["id"], {
                        "data": self.row_data(
                            p["key"], p["description"],
                            self.sites_of(p["raw_sites"]), want,
                            p["created_at"])})
            toast("Default changed. New check-ins get it unless you choose "
                  "another.", kind="success")
            await self.load()
        except Exception as e:
            toast(f"Couldn't change the default. {self.friendly(e.message)}",
                  kind="danger")
        self.busy = False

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
                PageHeader(
                    "mood-kid", "Kids & Controls",
                    "Protect children's internet. Each profile is a list of "
                    "sites to block; give it to a guest at check-in or on "
                    "the Rooms page.",
                    Wrap(
                        Button("New Profile", icon="plus",
                               variant="outline-gray", on_click=self.open_new,
                               visible=not self.no_profiles
                               and not self.needs_setup),
                        self.push_button(),
                        spacing=8, run_spacing=8,
                    ),
                ),
                Container(
                    Row(
                        Icon("cloud-upload", size=20,
                             color="var(--color-warning-icon)"),
                        Expanded(Text("You have changes the router does not "
                                      "have yet. Press Push to Router to "
                                      "send them.")),
                        gap=16, align="center",
                    ),
                    variant="card", padding=16,
                    style={"background": "var(--color-warning-bg)",
                           "borderColor": "var(--color-warning-border)"},
                    visible=self.unsent,
                ),
                self.body(),
                Modal(self.dialog_body(), open=self.dialog != "",
                      on_close=self.close_dialog, width=560,
                      title="New protection profile" if self.dialog == "new"
                      else f"Edit {self.edit_name}"),
                gap=16,
            ),
        )

    def push_button(self):
        if self.pushing:
            return Button("Sending to the router…", disabled=True)
        else:
            return Button("Push to Router", icon="cloud-upload",
                          on_click=self.push_now,
                          visible=not self.no_profiles
                          and not self.needs_setup)

    def body(self):
        if self.loading:
            return LoadingState("Loading protection profiles…")
        elif self.error != "":
            return ErrorState(
                Button("Try again", variant="outline-gray", icon="refresh",
                       on_click=self.retry),
            )
        elif self.needs_setup:
            return EmptyState(
                "settings", "Hi-Fi isn't set up here yet",
                "Finish setting up Hi-Fi first.",
                Link("Set up Hi-Fi", href=biz_url("/setup"), icon="settings"),
            )
        elif self.no_profiles and self.pushing:
            return EmptyState(
                "mood-kid", "Setting up kids' protection",
                "Adding the three starter profiles and sending them to the "
                "router.",
                Button("Setting up…", disabled=True),
            )
        elif self.no_profiles:
            return EmptyState(
                "mood-kid", "Set up kids' protection",
                "This adds three profiles you can change later: "
                "Unrestricted, Child Safe (blocks adult sites, social media, "
                "gambling and dating) and Teen Safe (blocks adult sites and "
                "gambling). Then it sends them to the router.",
                Button("Set Up Kids' Protection", icon="mood-kid",
                       on_click=self.set_up),
            )
        else:
            return Column(
                Text(f"Guests shown as of the last router check, "
                     f"{self.checked}." if self.checked != ""
                     else "Guests show here after the router is checked.",
                     variant="caption"),
                Wrap(
                    *[self.card(p) for p in self.profiles],
                    spacing=16, run_spacing=16,
                ),
                Text("Blocking works on the site's name, so a determined "
                     "guest with a VPN can get around it. It is a guard for "
                     "children, not a lock.", variant="caption"),
                gap=16,
            )

    def card(self, p):
        return Container(
            Column(
                Row(
                    Icon("shield-check" if p["count"] != "Nothing blocked"
                         else "shield", size=24,
                         color="var(--color-brand-primary)"),
                    Expanded(Text(p["label"], weight="semibold")),
                    Tag("Default", tone="accent", visible=p["is_default"]),
                    gap=8, align="center",
                ),
                Text(p["description"] or "No description", variant="muted"),
                Text(p["count"], weight="semibold"),
                Text(p["sites"], variant="caption",
                     visible=p["sites"] != ""),
                Roomy(Row(
                    Icon("users", size=16,
                         color="var(--color-icon-secondary)"),
                    Text(p["guests"], variant="muted"),
                    gap=8, align="center",
                )),
                Wrap(
                    Button("Edit", icon="pencil", variant="outline-gray",
                           on_click=lambda: self.open_edit(p["id"])),
                    Button("Make Default", variant="ghost-gray",
                           on_click=lambda: self.make_default(p["id"]),
                           visible=not p["is_default"]),
                    spacing=8, run_spacing=8,
                ),
                gap=8,
            ),
            variant="card", padding=16,
            style={"flex": "1", "minWidth": "300px"},
        )

    def dialog_body(self):
        return Column(
            Input(TextInput(value=self.edit_name, on_change=self.set_name,
                            placeholder="Homework Time", autofocus=True),
                  label="Profile name",
                  visible=self.dialog == "new"),
            Input(TextInput(value=self.edit_desc, on_change=self.set_desc,
                            placeholder="What this profile is for"),
                  label="Description"),
            Column(
                Row(
                    Expanded(Text("Sites to block", weight="semibold")),
                    Text(f"{len(self.typed_sites())} site(s)",
                         variant="caption"),
                    align="center",
                ),
                Text("Type one site per row, like tiktok.com. Pages inside "
                     "a site are blocked too.", variant="muted"),
                Container(
                    Column(
                        *[self.site_row(i, site)
                          for i, site in enumerate(self.edit_sites)],
                        gap=8,
                    ),
                    # A long list scrolls here; the dialog stays on screen.
                    style={"maxHeight": "320px", "overflowY": "auto",
                           "paddingRight": "4px"},
                ),
                Button("Add a site", icon="plus", variant="outline-gray",
                       on_click=self.add_site),
                gap=8,
            ),
            Row(Spacer(),
                Button("Cancel", variant="outline-gray",
                       on_click=self.close_dialog),
                self.save_button(),
                gap=8),
            gap=16,
        )

    def site_row(self, i, site):
        return Row(
            Expanded(Input(TextInput(
                value=site,
                on_change=lambda v: self.set_site(i, v),
                on_submit=lambda v: self.add_site(),
                placeholder="example.com", key=f"site-{i}"),
                label="")),
            Button("", icon="trash", variant="ghost-gray",
                   aria_label="Remove this site", title="Remove this site",
                   on_click=lambda: self.remove_site(i)),
            gap=8, align="center",
        )

    def save_button(self):
        if self.busy:
            return Button("Saving…", disabled=True)
        else:
            return Button("Save", on_click=self.save)
