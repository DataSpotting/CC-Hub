#!/usr/bin/env python3
"""Set (or change) the dashboard password. Run ON THE SERVER, with the settings file's path:

    sudo python3 scripts/dashboard_setup.py /srv/stacks/metrics/metrics.env

It asks for the password twice (nothing is shown as you type) and writes these into the
settings file itself, so no secret is ever printed:

- METRICS_PASSWORD_HASH: the password's scrypt hash (cypher_metrics/auth.py), never the password;
- METRICS_SESSION_SECRET: signs the login cookie; a new one logs every browser out;
- METRICS_SECRET_KEY: encrypts keys saved on the admin page. Added only if missing and never
  replaced, because keys already saved could not be read with a new one.

Running it again changes the password (and logs every browser out). Standard library only, so
the server's own python3 runs it; the file keeps its owner and permissions (chmod 600).
"""
from __future__ import annotations

import base64
import getpass
import os
import secrets
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True  # run with sudo: leave no root-owned cache files in the checkout
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cypher_metrics.auth import MIN_PASSWORD, hash_password  # noqa: E402  (standard library only)

REPLACED = ("METRICS_PASSWORD_HASH", "METRICS_SESSION_SECRET")
KEEP = "METRICS_SECRET_KEY"


def ask_password() -> str | None:
    for _ in range(3):
        first = getpass.getpass(f"New dashboard password (at least {MIN_PASSWORD} characters): ")
        if len(first) < MIN_PASSWORD:
            print(f"Too short: at least {MIN_PASSWORD} characters.")
            continue
        if getpass.getpass("Same password again: ") != first:
            print("The two did not match.")
            continue
        return first
    return None


def updated(lines: list[str], password_hash: str) -> tuple[list[str], list[str]]:
    """The file's lines with the new values, and the names written."""
    def name(line: str) -> str:
        return line.split("=", 1)[0].strip() if "=" in line else ""

    has_key = any(name(line) == KEEP and line.split("=", 1)[1].strip() for line in lines)
    out = [line for line in lines if name(line) not in REPLACED and not (name(line) == KEEP and not has_key)]
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    new = {"METRICS_PASSWORD_HASH": password_hash, "METRICS_SESSION_SECRET": secrets.token_urlsafe(48)}
    if not has_key:
        # A Fernet key: 32 random bytes, URL-safe base64 (what Fernet.generate_key makes).
        new[KEEP] = base64.urlsafe_b64encode(os.urandom(32)).decode()
    out += [f"{k}={v}\n" for k, v in new.items()]
    return out, list(new)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    path = Path(sys.argv[1])
    if not path.is_file():
        print(f"{path} does not exist (or is not a file).")
        return 1
    try:
        lines = path.read_text().splitlines(keepends=True)
    except PermissionError:
        print(f"Cannot read {path}: run it with sudo.")
        return 1
    password = ask_password()
    if password is None:
        print("Nothing changed.")
        return 1
    out, written = updated(lines, hash_password(password))
    info = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".metrics-env-")
    try:
        with os.fdopen(fd, "w") as f:
            f.writelines(out)
        os.chmod(tmp, info.st_mode & 0o777)
        os.chown(tmp, info.st_uid, info.st_gid)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    print(f"Written to {path}: {', '.join(written)}.")
    print("Now recreate the dashboard so it reads them: docker compose up -d --force-recreate web")
    return 0


if __name__ == "__main__":
    sys.exit(main())
