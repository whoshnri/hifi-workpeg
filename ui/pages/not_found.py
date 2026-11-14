from workpeg.ui import App, Column, Text, Link, location

from components import PageBody


class NotFoundPage(App):
    def build(self):
        return PageBody(
            Column(
                Text("Page not found", variant="heading"),
                Text(f"Nothing lives at {location.pathname}.",
                     variant="muted"),
                Link("Go home", href="/", icon="arrow-left"),
                gap=16, align="start",
            ),
        )
