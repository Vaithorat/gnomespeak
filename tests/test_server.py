"""Tests for the HTTP server: auth, action dispatch, and injection regressions."""


import asyncio

import pytest
from aiohttp import FormData, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from vt.actions import execute_app_action, match_window, shell_error
from vt.server import VoiceTalkServer


def make_server(tmp_path, **kwargs) -> VoiceTalkServer:
    """A server whose credential files live under tmp_path.

    Without this every test would read -- and pairing tests would write -- the
    developer's real ~/.config/gnomespeak/devices.json.
    """
    kwargs.setdefault("token", "test-token")
    return VoiceTalkServer(
        "127.0.0.1", 0,
        devices_path=tmp_path / "devices.json",
        audit_path=tmp_path / "audit.log",
        codes_path=tmp_path / "pairing.json",
        **kwargs,
    )


@pytest.fixture
async def client(tmp_path):
    server = make_server(tmp_path)
    async with TestClient(TestServer(server.make_app())) as c:
        c.vt = server
        yield c


@pytest.fixture
async def unlock_client(tmp_path, monkeypatch):
    """Opted-in server reached through its trusted loopback HTTPS proxy."""
    monkeypatch.setattr("vt.server.pam_unlock.readiness", lambda: (True, ""))
    monkeypatch.setattr("vt.sources.system.screen_locked", lambda: True)
    server = make_server(
        tmp_path,
        allow_password_unlock=True,
        trust_proxy=True,
    )
    device_id, secret = server.auth.devices.register("Owner", scope="full")
    async with TestClient(TestServer(server.make_app())) as c:
        c.vt = server
        c.unlock_headers = {
            "X-VT-Device": device_id,
            "X-VT-Secret": secret,
            "X-Forwarded-Proto": "https",
        }
        yield c


@pytest.fixture
async def terminal_client(tmp_path, monkeypatch):
    """Opted-in terminal server with a fake PTY that never starts a shell."""

    class FakeTerminal:
        instances = []

        def __init__(self, cols=80, rows=24):
            self.cols = cols
            self.rows = rows
            self.started = False
            self.closed = False
            self.writes = []
            self.interrupts = 0
            self.resizes = []
            self.output = asyncio.Queue()
            self.__class__.instances.append(self)

        async def start(self):
            self.started = True
            await self.output.put(b"$ ")

        async def read(self):
            return await self.output.get()

        async def write(self, text):
            self.writes.append(text)
            return True

        async def interrupt(self):
            self.interrupts += 1
            return True

        def resize(self, cols, rows):
            self.resizes.append((cols, rows))

        async def close(self):
            if not self.closed:
                self.closed = True
                await self.output.put(None)

    monkeypatch.setattr("vt.server.PtyTerminal", FakeTerminal)
    server = make_server(tmp_path, allow_terminal=True, trust_proxy=True)
    device_id, secret = server.auth.devices.register("Owner", scope="full")
    async with TestClient(TestServer(server.make_app())) as c:
        c.vt = server
        c.fake_terminal = FakeTerminal
        c.terminal_headers = {
            "X-VT-Device": device_id,
            "X-VT-Secret": secret,
            "X-Forwarded-Proto": "https",
        }
        yield c


# --- auth -------------------------------------------------------------------

async def test_state_requires_token(client):
    resp = await client.get("/api/state")
    assert resp.status == 401


async def test_state_rejects_wrong_token(client):
    resp = await client.get("/api/state", headers={"X-VT-Token": "wrong"})
    assert resp.status == 401


async def test_state_accepts_token(client):
    resp = await client.get("/api/state", headers={"X-VT-Token": "test-token"})
    assert resp.status == 200
    assert "targets" in await resp.json()


async def test_do_requires_token(client):
    resp = await client.post("/api/do", json={"target": "system:audio", "action": "mute"})
    assert resp.status == 401


async def test_no_token_mode_allows_everything(tmp_path):
    server = make_server(tmp_path, token="")
    assert server.token == ""
    async with TestClient(TestServer(server.make_app())) as c:
        assert (await c.get("/api/state")).status == 200


async def test_apps_requires_token(client):
    resp = await client.get("/api/apps")
    assert resp.status == 401


# --- installed apps ---------------------------------------------------------

async def test_apps_lists_installed_applications(client, monkeypatch):
    from vt.model import Action, Target

    fake = [
        Target(id="launcher:firefox", kind="launcher", title="Firefox",
               subtitle="Web Browser", actions=[Action(id="launch", label="Launch")]),
    ]
    monkeypatch.setattr("vt.server.get_installed_targets", lambda q="": fake)

    resp = await client.get("/api/apps", headers={"X-VT-Token": "test-token"})
    assert resp.status == 200
    body = await resp.json()
    assert body["apps"][0]["id"] == "launcher:firefox"
    assert body["apps"][0]["actions"][0]["id"] == "launch"


async def test_apps_passes_the_query_through(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        "vt.server.get_installed_targets", lambda q="": seen.update(q=q) or []
    )
    await client.get("/api/apps", params={"q": "brow ser"},
                     headers={"X-VT-Token": "test-token"})
    assert seen["q"] == "brow ser"


async def test_installed_apps_stay_out_of_the_snapshot(client):
    """They are hundreds of rows that never move; /api/state polls at 1 Hz."""
    resp = await client.get("/api/state", headers={"X-VT-Token": "test-token"})
    kinds = {t["kind"] for t in (await resp.json())["targets"]}
    assert "launcher" not in kinds


# --- request validation -----------------------------------------------------

async def test_do_rejects_bad_json(client):
    resp = await client.post(
        "/api/do", data="not json", headers={"X-VT-Token": "test-token"}
    )
    assert resp.status == 400


async def test_do_requires_target_and_action(client):
    resp = await client.post(
        "/api/do", json={"target": "system:audio"}, headers={"X-VT-Token": "test-token"}
    )
    assert resp.status == 400


async def test_do_rejects_unknown_kind(client):
    resp = await client.post(
        "/api/do",
        json={"target": "bogus:thing", "action": "run"},
        headers={"X-VT-Token": "test-token"},
    )
    body = await resp.json()
    assert body["ok"] is False
    assert "Unknown target kind" in body["message"]


async def test_do_rejects_target_without_kind(client):
    resp = await client.post(
        "/api/do",
        json={"target": "nokind", "action": "run"},
        headers={"X-VT-Token": "test-token"},
    )
    assert (await resp.json())["ok"] is False


# --- reflected-XSS regression (fix 1) --------------------------------------

async def test_token_page_does_not_reflect_the_query(client):
    """?t= must never be interpolated into the page.

    "?t=');alert(1)//" used to close the JS string and run attacker script on
    this origin, where the API token lives in localStorage.
    """
    payload = "');alert(document.domain);//"
    resp = await client.get("/", params={"t": payload})
    body = await resp.text()
    assert resp.status == 200
    assert "alert(document.domain)" not in body
    assert payload not in body
    assert "localStorage.setItem" in body  # still the token-capture page


async def test_token_page_has_no_closing_script_injection(client):
    resp = await client.get("/", params={"t": "</script><img src=x onerror=alert(1)>"})
    body = await resp.text()
    assert "<img" not in body
    assert body.count("</script>") == 1


# --- app quit no longer needs D-Bus (fix 3) --------------------------------

@pytest.fixture
def installed(monkeypatch):
    """Pin the installed-app index so quit tests do not read the real machine.

    execute_app_action now resolves the app name against this index, so without
    the stub these tests would pass or fail depending on whether the developer
    happens to have Firefox or VS Code installed.
    """

    def use(*binaries: str):
        index = {b: {"binary": b, "name": b} for b in binaries}
        monkeypatch.setattr("vt.sources.apps.get_binary_index", lambda: index)

    return use


def test_quit_does_not_require_dbus(monkeypatch, installed):
    """pkill needs no D-Bus, so a missing python-dbus must not block quit."""
    installed("firefox")
    monkeypatch.setattr("vt.actions.HAS_DBUS", False)
    calls = []

    class Result:
        returncode = 0

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return Result()

    monkeypatch.setattr("vt.actions.subprocess.run", fake_run)
    result = execute_app_action("firefox", "quit")

    assert result["ok"] is True
    assert "not importable" not in result["message"]
    assert calls, "pkill was never invoked"


def test_quit_matches_the_executable_exactly(monkeypatch, installed):
    """-x -U, not -f: matching the whole command line killed bystanders."""
    installed("code")
    seen = {}

    class Result:
        returncode = 0

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return Result()

    monkeypatch.setattr("vt.actions.subprocess.run", fake_run)
    execute_app_action("code", "quit")

    assert "-f" not in seen["argv"]
    assert "-x" in seen["argv"]
    assert "-U" in seen["argv"]
    assert seen["argv"][-1] == "code"


def test_quit_reports_when_nothing_matched(monkeypatch, installed):
    class Result:
        returncode = 1  # pkill: no process matched

    installed("ghost")  # installed, but not currently running
    monkeypatch.setattr("vt.actions.subprocess.run", lambda argv, **kw: Result())
    result = execute_app_action("ghost", "quit")
    assert result["ok"] is False
    assert "No running process" in result["message"]


def test_quit_rejects_names_that_are_pkill_options(monkeypatch, installed):
    """"app:-9" must never reach pkill.

    pkill would read the -9 as the signal and -U as the only match criterion
    left, so the argv that was meant to quit one app would SIGKILL every
    process this user owns. The name is resolved against the installed index
    first, which a leading-dash name can never be in.
    """
    installed("firefox")

    def fake_run(argv, **kwargs):
        raise AssertionError(f"pkill was invoked with {argv}")

    monkeypatch.setattr("vt.actions.subprocess.run", fake_run)
    for name in ("-9", "-f", "--signal=KILL"):
        result = execute_app_action(name, "quit")
        assert result["ok"] is False


# --- extension error reporting (fix from the focus bug) --------------------

class _FakeDBusError(Exception):
    def __init__(self, name, message=""):
        super().__init__(message or name)
        self._name = name

    def get_dbus_name(self):
        return self._name


def test_missing_extension_reads_as_unavailable():
    e = _FakeDBusError("org.freedesktop.DBus.Error.ServiceUnknown")
    assert shell_error(e) == "GNOME extension not available"


def test_extension_js_error_is_surfaced_not_hidden():
    """A live extension throwing must not read as 'not installed'."""
    e = _FakeDBusError(
        "org.gnome.gjs.JSError.TypeError",
        "workspace.get_active_window is not a function",
    )
    msg = shell_error(e)
    assert "not available" not in msg
    assert "get_active_window" in msg


# --- window matching --------------------------------------------------------

def test_match_window_prefers_wm_class_over_title():
    windows = [
        {"id": 1, "title": "firefox notes", "wm_class": "Gedit"},
        {"id": 2, "title": "GitHub - Mozilla Firefox", "wm_class": "firefox"},
    ]
    assert match_window(windows, "firefox")["id"] == 2


def test_match_window_accepts_reverse_dns_class():
    windows = [{"id": 7, "title": "Files", "wm_class": "org.gnome.Nautilus"}]
    assert match_window(windows, "nautilus")["id"] == 7


def test_match_window_returns_none_when_absent():
    assert match_window([{"id": 1, "title": "x", "wm_class": "y"}], "firefox") is None


# --- clipboard, input, files, notifications ---------------------------------
# Every one of these endpoints reaches the desktop through a source module, so
# the source is faked and what is tested here is the HTTP contract: who may
# call it, what it does with a malformed body, and what it writes to the audit
# log.

AUTH = {"X-VT-Token": "test-token"}


@pytest.mark.parametrize("method,path", [
    ("get", "/api/clipboard"),
    ("post", "/api/clipboard"),
    ("post", "/api/input"),
    ("get", "/api/notifications"),
    ("get", "/api/files"),
    ("post", "/api/upload"),
    ("get", "/api/files/anything.txt"),
    ("post", "/api/files/open"),
    ("post", "/api/notifications/dismiss"),
    ("get", "/api/screenshot"),
    ("get", "/api/art"),
    ("get", "/api/audit"),
    ("post", "/api/ws-ticket"),
    ("post", "/api/terminal-ticket"),
    ("post", "/api/unlock"),
    ("get", "/ws"),
    ("get", "/terminal/ws"),
])
async def test_remote_endpoints_require_a_credential(client, method, path):
    resp = await getattr(client, method)(path)
    assert resp.status == 401


async def test_every_api_route_is_in_the_auth_matrix(client):
    """A new endpoint that nobody added here is a new endpoint nobody checked."""
    covered = {"/api/session", "/api/pair", "/api/pair/self", "/api/devices",
               "/api/devices/revoke", "/api/state", "/api/apps", "/api/youtube",
               "/api/youtube/related", "/api/clipboard", "/api/input",
               "/api/notifications", "/api/notifications/dismiss", "/api/files",
               "/api/upload", "/api/files/open", "/api/files/{name}", "/api/do",
               "/api/unlock", "/api/terminal-ticket",
               "/api/ws-ticket", "/api/screenshot", "/api/art", "/api/audit",
               "/api/probe", "/api/open", "/api/clipboard/history", "/api/files/wallpaper", "/api/wake",
               "/api/notifications/mute", "/api/push/key", "/api/push/subscribe",
               "/api/push/unsubscribe",
               "/api/diagnostics", "/ws", "/terminal/ws"}
    routes = {
        r.resource.canonical for r in client.vt.make_app().router.routes()
        if r.resource is not None and (
            r.resource.canonical.startswith("/api/") or
            r.resource.canonical in ("/ws", "/terminal/ws")
        )
    }
    assert routes <= covered, f"not in the auth matrix: {sorted(routes - covered)}"


# --- interactive terminal ---------------------------------------------------

async def test_terminal_is_disabled_without_explicit_opt_in(client):
    resp = await client.post(
        "/api/terminal-ticket",
        headers={**AUTH, "X-Forwarded-Proto": "https"},
    )
    assert resp.status == 403
    assert (await resp.json())["error"] == "terminal_unavailable"


async def test_terminal_requires_paired_full_device_and_https(terminal_client):
    token = await terminal_client.post(
        "/api/terminal-ticket",
        headers={"X-VT-Token": "test-token", "X-Forwarded-Proto": "https"},
    )
    assert token.status == 403

    device_id, secret = terminal_client.vt.auth.devices.register("Guest", scope="guest")
    guest = await terminal_client.post(
        "/api/terminal-ticket",
        headers={
            "X-VT-Device": device_id,
            "X-VT-Secret": secret,
            "X-Forwarded-Proto": "https",
        },
    )
    assert guest.status == 403

    insecure_headers = {
        key: value for key, value in terminal_client.terminal_headers.items()
        if key != "X-Forwarded-Proto"
    }
    insecure = await terminal_client.post(
        "/api/terminal-ticket", headers=insecure_headers
    )
    assert insecure.status == 403


async def test_session_reports_terminal_eligibility_per_request(terminal_client):
    eligible = await terminal_client.get(
        "/api/session", headers=terminal_client.terminal_headers
    )
    assert (await eligible.json())["terminal"] == {
        "enabled": True,
        "available": True,
        "reason": "",
    }

    token = await terminal_client.get(
        "/api/session",
        headers={"X-VT-Token": "test-token", "X-Forwarded-Proto": "https"},
    )
    assert (await token.json())["terminal"]["available"] is False


async def test_terminal_ticket_cannot_cross_websocket_channels(terminal_client):
    terminal_reply = await terminal_client.post(
        "/api/terminal-ticket", headers=terminal_client.terminal_headers
    )
    terminal_ticket = (await terminal_reply.json())["ticket"]
    wrong_live = await terminal_client.get(f"/ws?ticket={terminal_ticket}")
    assert wrong_live.status == 401

    live_reply = await terminal_client.post(
        "/api/ws-ticket", headers=terminal_client.terminal_headers
    )
    live_ticket = (await live_reply.json())["ticket"]
    wrong_terminal = await terminal_client.get(
        f"/terminal/ws?ticket={live_ticket}",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert wrong_terminal.status == 401


async def test_terminal_websocket_streams_and_controls_fake_pty(terminal_client):
    reply = await terminal_client.post(
        "/api/terminal-ticket", headers=terminal_client.terminal_headers
    )
    ticket = (await reply.json())["ticket"]
    ws = await terminal_client.ws_connect(
        f"/terminal/ws?ticket={ticket}&cols=90&rows=30",
        headers={"X-Forwarded-Proto": "https"},
    )

    opening = await asyncio.wait_for(ws.receive(), timeout=2)
    assert opening.type == WSMsgType.BINARY
    assert opening.data == b"$ "
    fake = terminal_client.fake_terminal.instances[-1]
    assert fake.started

    command = "printf private-value\n"
    await ws.send_json({"type": "input", "data": command})
    await ws.send_json({"type": "interrupt"})
    await ws.send_json({"type": "resize", "cols": 120, "rows": 40})
    await ws.send_json({"type": "ping"})
    assert (await asyncio.wait_for(ws.receive_json(), timeout=2))["type"] == "pong"

    assert fake.writes == [command]
    assert fake.interrupts == 1
    assert fake.resizes == [(120, 40)]
    await fake.output.put(None)
    await asyncio.wait_for(ws.receive(), timeout=2)
    for _ in range(20):
        if fake.closed:
            break
        await asyncio.sleep(0.01)
    assert fake.closed

    audit = terminal_client.vt.auth.audit.path.read_text()
    assert "terminal.open" in audit
    assert "terminal.close" in audit
    assert command.strip() not in audit
    assert "private-value" not in audit


async def test_terminal_ticket_is_single_use(terminal_client):
    reply = await terminal_client.post(
        "/api/terminal-ticket", headers=terminal_client.terminal_headers
    )
    ticket = (await reply.json())["ticket"]
    ws = await terminal_client.ws_connect(
        f"/terminal/ws?ticket={ticket}",
        headers={"X-Forwarded-Proto": "https"},
    )
    await ws.receive()
    await ws.close()

    reused = await terminal_client.get(
        f"/terminal/ws?ticket={ticket}",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert reused.status == 401


async def test_terminal_ticket_is_bound_to_the_client_ip(terminal_client):
    ticket = terminal_client.vt.terminal_tickets.issue({
        "kind": "device",
        "id": "stolen-device",
        "name": "Stolen",
        "ip": "192.0.2.10",
        "scope": "full",
    })
    response = await terminal_client.get(
        f"/terminal/ws?ticket={ticket}",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert response.status == 401


async def test_terminal_enforces_device_and_global_session_limits(terminal_client):
    owner = terminal_client.vt.auth.devices.list_devices()[0]["id"]
    marker = {"ws": None, "terminal": object()}
    terminal_client.vt._terminal_sessions[owner] = marker
    reply = await terminal_client.post(
        "/api/terminal-ticket", headers=terminal_client.terminal_headers
    )
    ticket = (await reply.json())["ticket"]
    same_device = await terminal_client.get(
        f"/terminal/ws?ticket={ticket}",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert same_device.status == 409

    terminal_client.vt._terminal_sessions.clear()
    terminal_client.vt._terminal_sessions.update({"one": marker, "two": marker})
    reply = await terminal_client.post(
        "/api/terminal-ticket", headers=terminal_client.terminal_headers
    )
    ticket = (await reply.json())["ticket"]
    global_limit = await terminal_client.get(
        f"/terminal/ws?ticket={ticket}",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert global_limit.status == 503
    terminal_client.vt._terminal_sessions.clear()


# --- password-protected unlock ----------------------------------------------

async def test_unlock_is_disabled_without_explicit_opt_in(client):
    resp = await client.post(
        "/api/unlock",
        json={"password": "never checked"},
        headers=AUTH,
    )
    assert resp.status == 403
    assert (await resp.json())["error"] == "disabled"


async def test_unlock_requires_a_paired_full_device(unlock_client):
    token_headers = {
        "X-VT-Token": "test-token",
        "X-Forwarded-Proto": "https",
    }
    resp = await unlock_client.post(
        "/api/unlock",
        json={"password": "never checked"},
        headers=token_headers,
    )
    assert resp.status == 403
    assert (await resp.json())["error"] == "paired_device_required"

    device_id, secret = unlock_client.vt.auth.devices.register(
        "Visitor", scope="guest"
    )
    guest_headers = {
        "X-VT-Device": device_id,
        "X-VT-Secret": secret,
        "X-Forwarded-Proto": "https",
    }
    resp = await unlock_client.post(
        "/api/unlock",
        json={"password": "never checked"},
        headers=guest_headers,
    )
    assert resp.status == 403
    assert (await resp.json())["error"] == "forbidden"


async def test_unlock_rejects_forged_forwarded_https(tmp_path, monkeypatch):
    monkeypatch.setattr("vt.server.pam_unlock.readiness", lambda: (True, ""))
    server = make_server(tmp_path, allow_password_unlock=True, trust_proxy=False)
    device_id, secret = server.auth.devices.register("Owner", scope="full")
    headers = {
        "X-VT-Device": device_id,
        "X-VT-Secret": secret,
        "X-Forwarded-Proto": "https",
    }
    async with TestClient(TestServer(server.make_app())) as c:
        resp = await c.post(
            "/api/unlock",
            json={"password": "never checked"},
            headers=headers,
        )
        body = await resp.json()
    assert resp.status == 403
    assert body["error"] == "https_required"


async def test_session_reports_per_request_unlock_eligibility(unlock_client):
    resp = await unlock_client.get(
        "/api/session", headers=unlock_client.unlock_headers
    )
    assert resp.status == 200
    info = (await resp.json())["password_unlock"]
    assert info == {"enabled": True, "available": True, "reason": ""}

    insecure = {
        key: value for key, value in unlock_client.unlock_headers.items()
        if key != "X-Forwarded-Proto"
    }
    info = (await (
        await unlock_client.get("/api/session", headers=insecure)
    ).json())["password_unlock"]
    assert info["enabled"] is True
    assert info["available"] is False
    assert "HTTPS" in info["reason"]


async def test_unlock_does_not_check_a_password_when_screen_is_not_locked(
    unlock_client, monkeypatch
):
    attempted = []
    monkeypatch.setattr("vt.sources.system.screen_locked", lambda: False)
    monkeypatch.setattr(
        "vt.server.pam_unlock.authenticate",
        lambda password: attempted.append(password) or True,
    )
    resp = await unlock_client.post(
        "/api/unlock",
        json={"password": "never checked"},
        headers=unlock_client.unlock_headers,
    )
    assert resp.status == 409
    assert (await resp.json())["error"] == "not_locked"
    assert attempted == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"data": "not json", "headers": {"Content-Type": "text/plain"}},
        {"json": {"password": "secret", "extra": True}},
        {"json": {"password": ""}},
        {"json": {"password": "x" * 5000}},
    ],
)
async def test_unlock_rejects_malformed_or_oversize_bodies(
    unlock_client, monkeypatch, kwargs
):
    called = []
    monkeypatch.setattr(
        "vt.server.pam_unlock.authenticate",
        lambda password: called.append(password) or True,
    )
    request_kwargs = dict(kwargs)
    headers = {
        **unlock_client.unlock_headers,
        **request_kwargs.pop("headers", {}),
    }
    resp = await unlock_client.post(
        "/api/unlock", headers=headers, **request_kwargs
    )
    assert resp.status == 400
    assert called == []


async def test_wrong_unlock_password_is_generic_and_never_audited(
    unlock_client, monkeypatch
):
    secret = "do-not-record-this"
    monkeypatch.setattr("vt.server.pam_unlock.authenticate", lambda password: False)

    resp = await unlock_client.post(
        "/api/unlock",
        json={"password": secret},
        headers=unlock_client.unlock_headers,
    )
    body = await resp.json()
    assert resp.status == 403
    assert body == {
        "ok": False,
        "error": "authentication_failed",
        "message": "Authentication failed.",
    }
    audit_text = unlock_client.vt.auth.audit.path.read_text()
    assert secret not in audit_text
    assert unlock_client.vt.auth.audit.tail(1)[0]["event"] == "unlock.reject"


async def test_authenticated_unlock_calls_the_sanctioned_source(
    unlock_client, monkeypatch
):
    seen = []
    monkeypatch.setattr(
        "vt.server.pam_unlock.authenticate",
        lambda password: seen.append(("pam", password)) or True,
    )
    monkeypatch.setattr(
        "vt.sources.system.request_unlock",
        lambda: seen.append(("unlock",)) or {
            "ok": True,
            "message": "Unlock requested",
        },
    )

    resp = await unlock_client.post(
        "/api/unlock",
        json={"password": "desktop secret"},
        headers=unlock_client.unlock_headers,
    )
    assert resp.status == 200
    assert await resp.json() == {"ok": True, "message": "Unlock requested"}
    assert seen == [("pam", "desktop secret"), ("unlock",)]
    audit = unlock_client.vt.auth.audit.tail(1)[0]
    assert audit["event"] == "unlock.ok"
    assert "password" not in audit


async def test_unlock_failures_rate_limit_each_device(unlock_client, monkeypatch):
    attempts = []
    monkeypatch.setattr(
        "vt.server.pam_unlock.authenticate",
        lambda password: attempts.append(password) or False,
    )

    statuses = []
    for _ in range(4):
        resp = await unlock_client.post(
            "/api/unlock",
            json={"password": "wrong"},
            headers=unlock_client.unlock_headers,
        )
        statuses.append(resp.status)
    assert statuses == [403, 403, 429, 429]
    assert len(attempts) == 3


async def test_generic_action_endpoint_cannot_bypass_unlock(client):
    resp = await client.post(
        "/api/do",
        json={"target": "system:power", "action": "unlock"},
        headers=AUTH,
    )
    assert resp.status == 403
    assert (await resp.json())["error"] == "password_required"


async def test_clipboard_read(client, monkeypatch):
    monkeypatch.setattr(
        "vt.sources.clipboard.read_text",
        lambda: {"ok": True, "text": "from the PC", "message": ""},
    )
    resp = await client.get("/api/clipboard", headers=AUTH)
    assert resp.status == 200
    assert (await resp.json())["text"] == "from the PC"


async def test_clipboard_write_is_audited(client, monkeypatch):
    written = {}

    def fake_write(text):
        written["text"] = text
        return {"ok": True, "message": "Copied"}

    monkeypatch.setattr("vt.sources.clipboard.write_text", fake_write)
    resp = await client.post("/api/clipboard", json={"text": "hello"}, headers=AUTH)
    assert resp.status == 200
    assert written["text"] == "hello"
    assert any(e["event"] == "clipboard.set" for e in client.vt.auth.audit.tail(5))


async def test_input_dispatches_to_the_source(client, monkeypatch):
    seen = {}

    def fake_execute(op, payload):
        seen["op"] = op
        seen["payload"] = payload
        return {"ok": True, "message": ""}

    monkeypatch.setattr("vt.sources.remote_input.execute", fake_execute)
    resp = await client.post("/api/input", json={"op": "move", "dx": 5, "dy": -3}, headers=AUTH)
    assert resp.status == 200
    assert seen["op"] == "move"
    assert seen["payload"]["dx"] == 5


async def test_pointer_moves_are_not_audited(client, monkeypatch):
    """20 Hz of pointer deltas would bury every other line in the log."""
    monkeypatch.setattr(
        "vt.sources.remote_input.execute", lambda op, payload: {"ok": True, "message": ""}
    )
    await client.post("/api/input", json={"op": "move", "dx": 1, "dy": 1}, headers=AUTH)
    await client.post("/api/input", json={"op": "keys", "keys": "ctrl+c"}, headers=AUTH)
    events = [e for e in client.vt.auth.audit.tail(10) if e["event"] == "input"]
    assert [e["op"] for e in events] == ["keys"]


async def test_input_rejects_a_non_object_body(client):
    resp = await client.post("/api/input", data="[]", headers=AUTH)
    assert resp.status == 400


def upload_form(filename: str, payload: bytes) -> FormData:
    """One multipart file field, the way a phone's <input type="file"> sends it."""
    form = FormData()
    form.add_field("file", payload, filename=filename, content_type="application/octet-stream")
    return form


@pytest.fixture
def transfers(tmp_path, monkeypatch):
    monkeypatch.setenv("GNOMESPEAK_TRANSFER_DIR", str(tmp_path / "incoming"))
    from vt.sources.transfer import transfer_dir

    return transfer_dir()


async def test_upload_then_list_then_download(client, transfers):
    resp = await client.post("/api/upload", data=upload_form("hello.txt", b"phone bytes"), headers=AUTH)
    assert resp.status == 200
    body = await resp.json()
    assert body["ok"] and body["name"] == "hello.txt"
    assert (transfers / "hello.txt").read_bytes() == b"phone bytes"

    listing = await (await client.get("/api/files", headers=AUTH)).json()
    assert [f["name"] for f in listing["files"]] == ["hello.txt"]

    download = await client.get("/api/files/hello.txt", headers=AUTH)
    assert download.status == 200
    assert await download.read() == b"phone bytes"


async def test_upload_cannot_write_outside_the_transfer_dir(client, transfers):
    resp = await client.post(
        "/api/upload", data=upload_form("../../escaped.txt", b"nope"), headers=AUTH
    )
    assert (await resp.json())["ok"] is True
    # Whatever the name arrives as -- aiohttp percent-encodes the separators on
    # the way out, a hand-rolled client would not -- it lands in the transfer
    # directory and nowhere else. safe_name's own handling of a literal
    # "../../" is covered in tests/test_remote_features.py.
    written = list(transfers.iterdir())
    assert len(written) == 1
    assert written[0].parent == transfers
    assert not (transfers.parent / "escaped.txt").exists()
    assert not (transfers.parent.parent / "escaped.txt").exists()


async def test_upload_without_a_file_is_a_400(client, transfers):
    resp = await client.post("/api/upload", data={"notafile": "x"}, headers=AUTH)
    assert resp.status == 400


async def test_download_of_a_missing_file_is_a_404(client, transfers):
    resp = await client.get("/api/files/nothing-here.txt", headers=AUTH)
    assert resp.status == 404


async def test_notifications_report_why_they_are_empty(client, monkeypatch):
    class FakeMirror:
        error = "dbus-monitor is not installed"
        running = False
        # The real mirror carries the push callback the server sets on it.
        on_entry = None

        def muted(self):
            return []

        def start(self):
            return False

        def entries(self, since):
            return []

    monkeypatch.setattr("vt.sources.notifications_mirror.mirror", lambda: FakeMirror())
    body = await (await client.get("/api/notifications", headers=AUTH)).json()
    assert body["ok"] is False
    assert body["error"] == "dbus-monitor is not installed"
