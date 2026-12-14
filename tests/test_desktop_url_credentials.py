"""Desktop navigation never needs the standing admin credential in a URL."""

from __future__ import annotations

import json
import re
import sys
from types import SimpleNamespace

from tgfarm import desktop
from tgfarm.core import apiauth


def test_open_browser_uses_only_the_dashboard_origin(monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url))
    app = desktop.DesktopApp()
    app.server = desktop.RunningServer(43121, "desktop-sentinel-credential", None)

    app._menu_open_browser()

    assert opened == ["http://127.0.0.1:43121/"]


def test_webview_starts_on_a_credential_free_dashboard_url(monkeypatch, tmp_path):
    windows = []
    starts = []

    class ClosingEvent:
        def __iadd__(self, handler):
            return self

    def create_window(title, url, **kwargs):
        windows.append((title, url))
        return SimpleNamespace(events=SimpleNamespace(closing=ClosingEvent()))

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(
        create_window=create_window,
        start=lambda *args, **kwargs: starts.append(kwargs),
    ))
    monkeypatch.setattr(desktop, "ensure_bootstrapped", lambda: None)
    monkeypatch.setattr(desktop, "get_settings", lambda: SimpleNamespace(data_root=lambda: tmp_path))
    monkeypatch.setattr(desktop, "SingleInstance", lambda path: SimpleNamespace(acquire=lambda: True))
    monkeypatch.setattr(desktop, "start_server", lambda **kwargs: desktop.RunningServer(
        43121, "desktop-sentinel-credential", None,
    ))
    monkeypatch.setattr(desktop.threading, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(desktop, "app_icon_path", lambda: None)
    app = desktop.DesktopApp(port=43121, with_scheduler=False)
    monkeypatch.setattr(app, "_start_tray", lambda: None)
    monkeypatch.setattr(app, "_build_menu", lambda: [])

    assert app.run() == 0

    assert windows == [(desktop.APP_NAME, "http://127.0.0.1:43121/")]
    assert len(starts) == 1


def test_clean_dashboard_url_bootstraps_authenticated_api_and_media():
    from fastapi.testclient import TestClient

    from tgfarm.api import create_app

    with TestClient(create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        assert client.get("/api/status").status_code == 401
        response = client.get("/")
        assert response.status_code == 200
        assert str(response.url) == "http://127.0.0.1/"
        match = re.search(r"window\.__TGFARM__ = (\{.*?\});</script>", response.text)
        assert match is not None
        boot = json.loads(match.group(1))
        assert boot["token"] == apiauth.ensure_token()
        assert boot["tokenRequired"] is True
        assert boot["tokenHeader"] == apiauth.HEADER
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        # Media uses the cookie; dashboard fetch() uses the injected header.
        assert client.get("/api/status").status_code == 200
        client.cookies.clear()
        assert client.get("/api/status", headers={boot["tokenHeader"]: boot["token"]}).status_code == 200
