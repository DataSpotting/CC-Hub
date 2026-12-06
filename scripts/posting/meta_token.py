#!/usr/bin/env python3
"""Get Meta tokens that last: a Facebook Page token, or a 60-day Threads one.

A token copied out of Graph API Explorer is a *user* token that lasts about an
hour, and a Page token taken from it dies with it -- so a poster set up that
way works on the afternoon it is configured and fails that evening. This
exchanges it for a long-lived user token and prints each Page's token derived
from that, which does not expire.

Nothing is stored. It prints; you paste the Page id and token into Settings.

Usage:
    python scripts/meta_token.py --app-id 1234567890      # Facebook Page
    python scripts/meta_token.py --threads                # Threads

For Threads, generate a token in the app dashboard (Threads use case ->
User Token Generator); it lasts an hour. This swaps it for one that lasts 60
days, which the app then renews on its own every week.

You are prompted for the app secret and the short-lived user token, so
neither ends up in your shell history. Get the user token from Graph API
Explorer with your app selected and these permissions ticked:
pages_manage_posts, pages_read_engagement, pages_show_list,
pages_manage_engagement (for the news curator's link-in-first-comment), and
read_insights (views and reach on the Results page). Run it again after adding
a permission: a Page token keeps the permissions its user token had when it
was made.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hub.posting.services.platforms import facebook, threads
from hub.posting.services.platforms.base import PlatformError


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


async def run_threads(app_secret: str, short_token: str) -> int:
    async with threads.build_client() as client:
        try:
            result = await threads.exchange_for_long_lived(
                client, app_secret=app_secret, short_token=short_token
            )
        except PlatformError as exc:
            print(f"\n{exc.message}", file=sys.stderr)
            return 1

    days = int(result.get("expires_in") or 0) // 86400
    print(f"\nToken:   {result['access_token']}")
    print(f"Expires: in {days} days (renewed automatically once it is saved)")
    print("\nPaste the token into Settings -> Threads, then click Test connection.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--app-id", help="Your Meta app's App ID (Facebook Page).")
    target.add_argument(
        "--threads", action="store_true", help="Exchange a Threads token instead."
    )
    args = parser.parse_args()

    if args.threads:
        # The Threads use case has its own app secret, shown under its settings.
        secret = os.environ.get("THREADS_APP_SECRET") or getpass.getpass(
            "Threads app secret: "
        )
        token = os.environ.get("THREADS_USER_TOKEN") or getpass.getpass(
            "Short-lived Threads token: "
        )
        return asyncio.run(run_threads(secret.strip(), token.strip()))

    app_secret = os.environ.get("META_APP_SECRET") or getpass.getpass("App secret: ")
    user_token = os.environ.get("META_USER_TOKEN") or getpass.getpass(
        "Short-lived user token from Graph API Explorer: "
    )
    return asyncio.run(run(args.app_id, app_secret.strip(), user_token.strip()))


if __name__ == "__main__":
    raise SystemExit(main())
