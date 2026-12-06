#!/usr/bin/env python3
"""Generate the secrets the hub needs, ready to paste into its one .env.

Usage:
    python scripts/gen_secrets.py                 # prompts for a password
    python scripts/gen_secrets.py --password pw   # non-interactive
"""

from __future__ import annotations

import argparse
import getpass
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from argon2 import PasswordHasher
from cryptography.fernet import Fernet


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--password",
        help="Dashboard password. Omit to be prompted (does not echo).",
    )
    args = parser.parse_args()

    password = args.password
    if not password:
        password = getpass.getpass("Dashboard password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match.", file=sys.stderr)
            return 1

    if len(password) < 12:
        print(
            "Warning: this dashboard can post to your live accounts and holds "
            "your platform tokens. Use at least 12 characters.",
            file=sys.stderr,
        )

    encryption_key = Fernet.generate_key().decode()
    session_secret = secrets.token_urlsafe(48)
    password_hash = PasswordHasher().hash(password)

    print("\n# Paste these into your .env file:\n")
    print(f"CREDENTIAL_ENCRYPTION_KEY={encryption_key}")
    print(f"SESSION_SECRET={session_secret}")
    print(f"ADMIN_PASSWORD_HASH={password_hash}")
    print(
        "\n# The curator's key to posting and the metrics part's to the exports (until\n"
        "# phase 4 makes them direct calls). Two different values; blank turns each off."
    )
    print(f"CURATOR_API_TOKEN={secrets.token_urlsafe(32)}")
    print(f"METRICS_API_TOKEN={secrets.token_urlsafe(32)}")
    print("\n# Encrypts the keys saved on the metrics admin page.")
    print(f"METRICS_SECRET_KEY={Fernet.generate_key().decode()}")
    print(
        "\n# Keep CREDENTIAL_ENCRYPTION_KEY and METRICS_SECRET_KEY safe: a new one makes\n"
        "# what it encrypted unreadable (platform credentials; the admin page's keys)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
