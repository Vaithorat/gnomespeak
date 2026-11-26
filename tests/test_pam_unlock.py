"""Password-unlock helper tests.

Every PAM and subprocess boundary is replaced here. These tests must never
authenticate the developer or change the desktop's lock state.
"""

import io
import subprocess
import sys
from types import SimpleNamespace

from vt import pam_unlock


def test_readiness_requires_gdm_policy_and_pamela(tmp_path, monkeypatch):
    policy = tmp_path / "gdm-password"
    monkeypatch.setattr(pam_unlock, "PAM_SERVICE_PATH", policy)

    ready, reason = pam_unlock.readiness()
    assert ready is False
    assert str(policy) in reason

    policy.write_text("auth required pam_unix.so\n")
    monkeypatch.setattr(pam_unlock.importlib.util, "find_spec", lambda name: None)
    ready, reason = pam_unlock.readiness()
    assert ready is False
    assert "gnomespeak[unlock]" in reason

    monkeypatch.setattr(
        pam_unlock.importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(name=name),
    )
    assert pam_unlock.readiness() == (True, "")


def test_authenticate_sends_password_only_on_stdin(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["password"] = bytes(kwargs["input"])
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pam_unlock.subprocess, "run", fake_run)
    assert pam_unlock.authenticate("correct horse") is True

    assert seen["argv"] == [sys.executable, "-m", "vt.pam_unlock", "--helper"]
    assert seen["password"] == b"correct horse"
    assert "correct horse" not in " ".join(seen["argv"])
    assert "env" not in seen["kwargs"]
    assert seen["kwargs"]["stdout"] is subprocess.DEVNULL
    assert seen["kwargs"]["stderr"] is subprocess.DEVNULL


def test_authenticate_fails_closed_for_bad_input_and_helper_errors(monkeypatch):
    calls = []
    monkeypatch.setattr(
        pam_unlock.subprocess,
        "run",
        lambda *a, **k: calls.append((a, k)) or SimpleNamespace(returncode=1),
    )

    assert pam_unlock.authenticate("") is False
    assert pam_unlock.authenticate("bad\x00value") is False
    assert pam_unlock.authenticate("x" * (pam_unlock.MAX_PASSWORD_BYTES + 1)) is False
    assert calls == []

    assert pam_unlock.authenticate("wrong") is False
    assert len(calls) == 1

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], pam_unlock.AUTH_TIMEOUT)

    monkeypatch.setattr(pam_unlock.subprocess, "run", timeout)
    assert pam_unlock.authenticate("secret") is False


def test_helper_uses_current_user_and_one_pam_answer(monkeypatch):
    seen = {}

    def fake_authenticate(username, password, **kwargs):
        seen.update(username=username, password=password, kwargs=kwargs)

    monkeypatch.setitem(
        sys.modules,
        "pamela",
        SimpleNamespace(authenticate=fake_authenticate),
    )
    monkeypatch.setattr(
        pam_unlock.sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(b"desktop password")),
    )
    monkeypatch.setattr(pam_unlock.os, "getuid", lambda: 1000)
    monkeypatch.setattr(
        pam_unlock.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_name="desktop-user"),
    )

    assert pam_unlock._helper() == 0
    assert seen["username"] == "desktop-user"
    assert seen["password"] == ("desktop password",)
    assert seen["kwargs"] == {
        "service": "gdm-password",
        "resetcred": 0,
        "check": True,
    }


def test_helper_rejects_extra_large_or_invalid_input(monkeypatch):
    monkeypatch.setattr(
        pam_unlock.sys,
        "stdin",
        SimpleNamespace(
            buffer=io.BytesIO(b"x" * (pam_unlock.MAX_PASSWORD_BYTES + 1))
        ),
    )
    assert pam_unlock._helper() == 1

    monkeypatch.setattr(
        pam_unlock.sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(b"\xff")),
    )
    assert pam_unlock._helper() == 1
