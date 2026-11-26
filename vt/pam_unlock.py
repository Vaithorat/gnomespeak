"""Password verification for remote unlock.

The web server never authenticates a desktop password itself. A short-lived
helper process asks PAM to apply the same ``gdm-password`` policy GNOME uses,
then exits. The password travels to that helper only over stdin -- never in an
argument, environment variable, URL, log, or persistent file.
"""

import importlib.util
import os
import pwd
import subprocess
import sys
from pathlib import Path

PAM_SERVICE = "gdm-password"
PAM_SERVICE_PATH = Path("/etc/pam.d") / PAM_SERVICE
MAX_PASSWORD_BYTES = 1024
AUTH_TIMEOUT = 25.0


def readiness() -> tuple[bool, str]:
    """Whether the explicitly opted-in password flow can run."""
    if not PAM_SERVICE_PATH.is_file():
        return False, (
            f"Password unlock requires {PAM_SERVICE_PATH}; "
            "this system does not expose GNOME's PAM policy."
        )
    if importlib.util.find_spec("pamela") is None:
        return False, (
            "Password unlock requires Pamela. Install it with: "
            "pip install 'gnomespeak[unlock]'"
        )
    return True, ""


def authenticate(password: str) -> bool:
    """Verify one password in an isolated helper process.

    False deliberately covers a wrong password, account-policy rejection,
    helper failure, and timeout. Callers must not reveal which one occurred.
    """
    if not isinstance(password, str) or not password or "\x00" in password:
        return False
    try:
        encoded = bytearray(password.encode("utf-8"))
    except UnicodeError:
        return False
    if len(encoded) > MAX_PASSWORD_BYTES:
        encoded[:] = b"\x00" * len(encoded)
        return False

    try:
        result = subprocess.run(
            [sys.executable, "-m", "vt.pam_unlock", "--helper"],
            input=encoded,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=AUTH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        # This cannot erase the caller's immutable Python string, but it keeps
        # our mutable transport copy from retaining the password afterwards.
        encoded[:] = b"\x00" * len(encoded)
    return result.returncode == 0


def _helper() -> int:
    """Child-process entry point. Its exit code is its only output."""
    payload = bytearray(sys.stdin.buffer.read(MAX_PASSWORD_BYTES + 1))
    if not payload or len(payload) > MAX_PASSWORD_BYTES or b"\x00" in payload:
        payload[:] = b"\x00" * len(payload)
        return 1
    try:
        password = payload.decode("utf-8")
    except UnicodeError:
        payload[:] = b"\x00" * len(payload)
        return 1

    try:
        import pamela

        username = pwd.getpwuid(os.getuid()).pw_name
        # One supplied answer means an unexpected second secret prompt fails
        # closed instead of replaying the account password into an MFA prompt.
        pamela.authenticate(
            username,
            (password,),
            service=PAM_SERVICE,
            resetcred=0,
            check=True,
        )
    except Exception:
        return 1
    finally:
        password = None
        payload[:] = b"\x00" * len(payload)
    return 0


def main() -> int:
    if sys.argv[1:] != ["--helper"]:
        return 2
    return _helper()


if __name__ == "__main__":
    raise SystemExit(main())
