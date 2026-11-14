"""Hi-Fi's chrome. The platform Scaffold draws sign-in, the rail, search,
Workpeg AI, the business switcher and the phone layout; this fills its
slots with Hi-Fi's pages. Add a NavItem here when you add a Route."""
from workpeg import *
from workpeg.ui.scaffold import Scaffold, NavItem, NavSection, NavFixed


class HiFiShell(Shell):

    async def on_mount(self):
        set_color_scheme("system")

    def build(self):
        return Scaffold(
            NavSection(
                "Front desk",
                NavItem("Rooms", biz_url("/rooms"), icon="bed"),
                NavItem("Kids & Controls", biz_url("/controls"),
                        icon="mood-kid"),
            ),
            NavSection(
                "Security",
                NavItem("WiFi History", biz_url("/credentials"), icon="key"),
                NavItem("Security Check", biz_url("/audit"),
                        icon="shield-lock"),
            ),
            NavSection(
                "Setup",
                NavItem("Settings", biz_url("/setup"), icon="settings"),
            ),
            fixed=NavFixed(NavItem("Dashboard", biz_url("/"),
                                   icon="layout-dashboard")),
            top_nav=Row(
                Icon("wifi", size=20, color="var(--color-brand-primary)"),
                Text(store.page_title, weight="semibold"),
                gap=8, align="center",
            ),
            main=Outlet(),
        )
