"""In-process command client for the desktop viewer."""


class DesktopClient:
    def __init__(self, session):
        self._session = session

    def command(self, action, *, export_notify=None, **payload):
        return self._session.handle({"action": action, **payload}, export_notify=export_notify)

    def submit_refresh(self, action, *, check_sources=True, **payload):
        return self._session.submit_refresh_command({"action": action, **payload}, check_sources=check_sources)

    def refresh_now(self, settings, **options):
        return self._session.refresh_settings(settings, **options)

    def advance(self, direction):
        return self._session.advance(direction)

    def jump_to_index_row(self, view, index, context):
        return self._session.jump_to_index_row(view, index, context)
