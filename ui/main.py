"""Hi-Fi's Router: every route, the app-wide Store and the brand.

The bare "/" sends the person into a business; every real page sits under
the /b/[business_id] shell, because the workpeg.* table helpers read the
business from the URL.

How the page reaches the router: a page cannot call a function, and the
browser cannot reach a MikroTik with a self-signed certificate. So a page
writes a command onto a row (pending_action = "check_in", "sync", ...) and
the peg's pre-save hook on that table does the router work during the save,
handing back the row's new data. See function/app/main.py.
"""
from workpeg import *

from shell import HiFiShell
from components import EmptyState, ErrorState, LoadingState
from pages.dashboard import DashboardPage
from pages.rooms import RoomsPage
from pages.welcome import WelcomePage
from pages.audit import AuditPage
from pages.credentials import CredentialsPage
from pages.setup import SetupPage
from pages.controls import ControlsPage
from pages.not_found import NotFoundPage


class Landing(App):
    """The bare "/": open the person's last business, or their first."""

    no_business = State(False)
    error = State("")

    async def on_mount(self):
        cached = cookie.get("cachedBusiness")
        if cached:
            navigate("/b/" + cached)
        else:
            try:
                biz = await workpeg.first_business()
                if biz:
                    navigate("/b/" + biz)
                else:
                    self.no_business = True
            except Exception as e:
                problem = ("Can't open Hi-Fi right now. Check your internet "
                           "connection and try again.")
                if self.error != problem:        # once per new error
                    toast(problem, kind="danger")
                self.error = problem

    def again(self):
        reload()

    def build(self):
        return Authenticated(self.body())

    def body(self):
        if self.error != "":
            return Padding(
                ErrorState(Button("Try again", variant="outline-gray",
                                  icon="refresh", on_click=self.again)),
                all=24,
            )
        elif self.no_business:
            return Padding(
                EmptyState("building", "You are not in a business yet",
                           "Ask an owner to add you, then check again.",
                           Button("Check again", variant="outline-gray",
                                  icon="refresh", on_click=self.again)),
                all=24,
            )
        else:
            return LoadingState("Opening Hi-Fi…")


class Main(Router):
    # page_title feeds the Scaffold's top bar; business is the business's
    # name, which the Scaffold writes. Never a table uuid: those are per page.
    store = Store(business="", page_title="")
    # 8px corners and quicker hover and focus changes: softer and more
    # current than the old 4px, still calm for a front desk. The teal is
    # Hi-Fi's brand and passes contrast with white in both schemes.
    theme = Theme(primary="#0e7490", primary_fg="#ffffff", radius="8px",
                  transition="150ms ease")
    routes = [
        Route("/", Landing),
        Shell(HiFiShell, "/b/[business_id]", [
            Route("/", DashboardPage),
            Route("/rooms", RoomsPage),
            Route("/credentials", CredentialsPage),
            Route("/audit", AuditPage),
            Route("/setup", SetupPage),
            Route("/controls", ControlsPage),
            Route("/welcome/[room_number]", WelcomePage),
        ]),
    ]
    not_found = NotFoundPage
