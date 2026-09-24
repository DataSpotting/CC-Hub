#!/usr/bin/env python3
"""Get a Facebook Page token that does not expire.

A token copied out of Graph API Explorer is a *user* token that lasts about an
hour, and a Page token taken from it dies with it -- so a poster set up that
way works on the afternoon it is configured and fails that evening. This
exchanges it for a long-lived user token and prints each Page's token derived
from that, which does not expire.

Nothing is stored. It prints; you paste the Page id and token into Settings.

Usage:
    python scripts/meta_token.py --app-id 1234567890

You are prompted for the app secret and the short-lived user token, so
neither ends up in your shell history. Get the user token from Graph API
Explorer with your app selected and these permissions ticked:
pages_manage_posts, pages_read_engagement, pages_show_list.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.platforms import facebook
from services.platforms.base import PlatformError


async def run(app_id: str, app_secret: str, user_token: str) -> int:
    async with facebook.build_client() as client:
        try:
            pages = await facebook.page_tokens(
                client, app_id=app_id, app_secret=app_secret, user_token=user_token
            )
        except PlatformError as exc:
            print(f"\n{exc.message}", file=sys.stderr)
            return 1

    if not pages:
        print(
            "\nThat token can see no Pages. Check that you are an admin of the "
            "Page and that pages_show_list was ticked when the token was made."
        )
        return 1

    for page in pages:
        print(f"\nPage:    {page['name']}")
        print(f"Page ID: {page['id']}")
        print(f"Expires: {page['expires']}")
        print(f"Token:   {page['access_token']}")

    print(
        "\nPaste the Page ID and token into Settings -> Facebook Page, then "
        "click Test connection."
    )
    if any(page["expires"] != "never" for page in pages):
        print(
            "\nA token above still has an expiry. That usually means the user "
            "token was already long-lived or came from a different app; make a "
            "fresh one in Graph API Explorer and run this again."
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--app-id", required=True, help="Your Meta app's App ID.")
    args = parser.parse_args()

    app_secret = os.environ.get("META_APP_SECRET") or getpass.getpass("App secret: ")
    user_token = os.environ.get("META_USER_TOKEN") or getpass.getpass(
        "Short-lived user token from Graph API Explorer: "
    )
    return asyncio.run(run(args.app_id, app_secret.strip(), user_token.strip()))


if __name__ == "__main__":
    raise SystemExit(main())
