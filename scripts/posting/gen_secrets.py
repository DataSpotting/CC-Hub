#!/usr/bin/env python3
"""Generate the three secrets the app needs, ready to paste into .env.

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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
        "\n# Only if you use the news curator (CC-news-curator); put the same\n"
        "# value in its curator/.env. Leave it out to keep that API switched off."
    )
    print(f"CURATOR_API_TOKEN={secrets.token_urlsafe(32)}")
    print(
        "\n# Only if you use the metrics app (CC-CypherMetrics); put the same value\n"
        "# in its settings. Must differ from CURATOR_API_TOKEN."
    )
    print(f"METRICS_API_TOKEN={secrets.token_urlsafe(32)}")
    print(
        "\n# Keep CREDENTIAL_ENCRYPTION_KEY safe: changing it makes every stored\n"
        "# platform credential unreadable and you would re-enter them in /settings."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
