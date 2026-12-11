"""Reusable pieces every Hi-Fi page draws with.

Each is built from the SDK's own widgets, variants and tokens. Tag(tone=)
takes a literal, so every status is its own branch.
"""
from workpeg import *


class PageBody(Component):
    """Every page's outer box, and the thing that scrolls.

    The Scaffold's chrome (scaffold.js, SDK 0.160 to 0.163) wraps the app in
    a host of `height:100vh; overflow:hidden` while its main column grows
    with the content (`min-height:100vh`), so anything below the first
    screen is clipped and the document never scrolls. A peg cannot restyle
    that host, so each page scrolls itself: this box is exactly the height
    left under the top bar (whose height the Scaffold publishes as
    --pg-topbar-height) and main's 8px bottom padding, and scrolls inside.
    Modals and toasts are position:fixed, so this box never clips them.

    The content is inset 24, the page step on the spacing ladder.
    """

    def __init__(self, child):
        self.child = child

    def build(self):
        return Container(
            Padding(self.child, all=24),
            style={
                "height": "calc(100vh - var(--pg-topbar-height, 56px) - 8px)",
                "overflowY": "auto",
                "boxSizing": "border-box",
            },
        )


class IconTile(Component):
    """An icon on a soft brand-coloured square: the mark at the start of a
    page title, a step or a stat, so every page reads as one product."""

    def __init__(self, icon):
        self.icon = icon

    def build(self):
        return Container(
            Icon(self.icon, size=20, color="var(--color-brand-primary)"),
            padding=8,
            style={"background": "var(--color-brand-primary-subtle)",
                   "borderRadius": "var(--radius)",
                   "lineHeight": "0"},
        )


class PageHeader(Component):
    """A page's mark, title, one line under it, and its actions. The title
    sits in Expanded, so on a phone it wraps instead of pushing the actions
    off the screen."""

    def __init__(self, icon, title, subtitle, action):
        self.icon = icon
        self.title = title
        self.subtitle = subtitle
        self.action = action

    def build(self):
        return Row(
            IconTile(self.icon),
            Expanded(
                Column(
                    Text(self.title, variant="heading"),
                    Text(self.subtitle, variant="muted"),
                    gap=4,
                ),
            ),
            self.action,
            align="center", gap=16,
        )


class StatCard(Component):
    """One KPI: its label, the number, a line of context, and an optional
    way on (a small link button, or Text("") for none). Labels are in
    sentence case; the number is the biggest thing on the card."""

    def __init__(self, icon, label, value, detail, action):
        self.icon = icon
        self.label = label
        self.value = value
        self.detail = detail
        self.action = action

    def build(self):
        return Container(
            Column(
                Row(
                    Expanded(Text(self.label, variant="muted",
                                  weight="medium")),
                    Icon(self.icon, size=20,
                         color="var(--color-icon-tertiary)"),
                    gap=8, align="center",
                ),
                Text(self.value, variant="heading"),
                Text(self.detail, variant="caption"),
                self.action,
                gap=8, align="start",
            ),
            variant="card", padding=16,
            style={"minWidth": "200px", "flex": "1"},
        )


class StatusBadge(Component):
    """A room's state for the front desk: green online, amber occupied but
    offline, grey vacant, red past checkout, outlined when the front desk
    turned the guest's WiFi off."""

    def __init__(self, status, online, overdue, wifi_on):
        self.status = status
        self.online = online
        self.overdue = overdue
        self.wifi_on = wifi_on

    def build(self):
        if self.status == "vacant":
            return Tag("Empty", tone="neutral")
        elif self.overdue:
            return Tag("Overdue", tone="critical", dot=True)
        elif not self.wifi_on:
            return Tag("WiFi off", tone="neutral", fill="outline",
                       icon="wifi-off")
        elif self.online:
            return Tag("Connected", tone="success", dot=True)
        else:
            return Tag("Not connected", tone="warning", dot=True)


class CredentialBadge(Component):
    def __init__(self, status):
        self.status = status

    def build(self):
        if self.status == "active":
            return Tag("Working", tone="success", dot=True)
        elif self.status == "expired":
            return Tag("Expired", tone="warning", dot=True)
        else:
            return Tag("Turned off", tone="neutral", dot=True)


class SeverityBadge(Component):
    def __init__(self, severity):
        self.severity = severity

    def build(self):
        if self.severity == "critical":
            return Tag("Urgent", tone="critical", fill="filled",
                       icon="alert-octagon")
        elif self.severity == "warning":
            return Tag("Important", tone="warning", icon="alert-triangle")
        else:
            return Tag("Note", tone="info", icon="info-circle")


class RoomTypeBadge(Component):
    """A room type, named by the hotel. Types are the hotel's own, so the
    colour comes from the type's place in its list (tone 0 to 5), and -1
    marks a room whose type no longer exists."""

    def __init__(self, name, tone):
        self.name = name
        self.tone = tone

    def build(self):
        if self.tone == -1:
            return Tag(self.name or "No type", tone="critical", size="sm",
                       icon="alert-triangle")
        elif self.tone == 0:
            return Tag(self.name, tone="info", size="sm")
        elif self.tone == 1:
            return Tag(self.name, tone="purple", size="sm")
        elif self.tone == 2:
            return Tag(self.name, tone="success", size="sm")
        elif self.tone == 3:
            return Tag(self.name, tone="orange", size="sm")
        elif self.tone == 4:
            return Tag(self.name, tone="pink", size="sm")
        else:
            return Tag(self.name, tone="accent", size="sm")


class StepIntro(Component):
    """The top of an onboarding step: an icon, its question, one line."""

    def __init__(self, icon, title, detail):
        self.icon = icon
        self.title = title
        self.detail = detail

    def build(self):
        return Row(
            IconTile(self.icon),
            Expanded(Column(
                Text(self.title, weight="semibold"),
                Text(self.detail, variant="muted"),
                gap=4,
            )),
            gap=16, align="center",
        )


class RouterBadge(Component):
    """The router health indicator: reachable, unreachable, or not checked
    (also what shows when the function never answered)."""

    def __init__(self, state):
        self.state = state

    def build(self):
        if self.state == "up":
            return Tag("Router working", tone="success", dot=True)
        elif self.state == "down":
            return Tag("Can't reach router", tone="critical", dot=True)
        elif self.state == "no_function":
            return Tag("Can't reach router", tone="warning", dot=True)
        else:
            return Tag("Checking the router…", tone="neutral", dot=True)


class LoadingState(Component):
    """While a page waits for its first answer."""

    def __init__(self, label):
        self.label = label

    def build(self):
        return Center(
            Column(
                Spinner(size=24),
                Text(self.label, variant="muted"),
                gap=16, align="center",
            ),
        )


class EmptyState(Component):
    """Nothing here yet: an icon, a line, a hint and one action."""

    def __init__(self, icon, title, detail, action):
        self.icon = icon
        self.title = title
        self.detail = detail
        self.action = action

    def build(self):
        return Container(
            Column(
                Container(
                    Icon(self.icon, size=24,
                         color="var(--color-icon-secondary)"),
                    padding=16,
                    style={"background": "var(--color-surface-sunken)",
                           "borderRadius": "var(--radius-lg)",
                           "lineHeight": "0"},
                ),
                Text(self.title, weight="semibold"),
                Text(self.detail, variant="muted",
                     style={"textAlign": "center"}),
                self.action,
                gap=8, align="center",
            ),
            variant="card", padding=40,
        )


class ErrorState(Component):
    """A read failed: what stands in for the content, with a way on.

    Errors are told in a toast, everywhere in Hi-Fi (the page raises it
    when the read fails), so this holds no error text of its own: only the
    place the content would be, and Try again."""

    def __init__(self, action):
        self.action = action

    def build(self):
        return Container(
            Column(
                Container(
                    Icon("cloud-off", size=24,
                         color="var(--color-icon-secondary)"),
                    padding=16,
                    style={"background": "var(--color-surface-sunken)",
                           "borderRadius": "var(--radius-lg)",
                           "lineHeight": "0"},
                ),
                Text("Couldn't load this just now", weight="semibold"),
                self.action,
                gap=8, align="center",
            ),
            variant="card", padding=40,
        )


class ProtectionBadge(Component):
    """A guest's kids' protection, by its name ("child-safe" reads "Child
    Safe"). Nothing for an unprotected guest: no badge is the normal case."""

    def __init__(self, label, guarded):
        self.label = label
        self.guarded = guarded

    def build(self):
        if self.guarded:
            return Tag(self.label, tone="purple", icon="mood-kid")
        else:
            return Text("")


class Roomy(Component):
    """A table cell's content with a little air above and below, so rows
    are comfortable to read and to press at a busy desk."""

    def __init__(self, child):
        self.child = child

    def build(self):
        return Container(self.child, style={"paddingBlock": "4px"})
