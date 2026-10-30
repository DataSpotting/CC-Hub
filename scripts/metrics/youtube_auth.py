#!/usr/bin/env python3
"""Get a YouTube refresh token for CC-CypherMetrics. Run this ONCE, on your own computer.

It opens your browser to Google's consent page, catches the answer on a local
address (127.0.0.1) that only your computer can reach, and prints a refresh
token. Standard library only: no pip install, any Python 3.9+.

Before you run it, in the Google Cloud console you need a project with the
"YouTube Data API v3" and "YouTube Analytics API" enabled, and an OAuth client
of type "Desktop app". You'll be asked for that client's ID and secret.

The token lets this app READ your channel's data (youtube.readonly and
yt-analytics.readonly). It cannot post, edit or delete. Treat it like a
password: put it in metrics.env on the server (YOUTUBE_REFRESH_TOKEN) and
nowhere else. If you ever want to cut it off, remove the app's access at
https://myaccount.google.com/permissions
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import http.server
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = (
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)


def pkce_challenge(verifier: str) -> str:
    """RFC 7636 S256: base64url(sha256(verifier)) with no padding."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def auth_url(client_id: str, redirect_uri: str, state: str, verifier: str) -> str:
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(SCOPES), "state": state,
        "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256",
        # offline + consent: without both, Google may not hand back a refresh token.
        "access_type": "offline", "prompt": "consent",
    })


class _Catcher(http.server.BaseHTTPRequestHandler):
    result: dict[str, str] = {}

    def do_GET(self):  # noqa: N802 - the name http.server looks for
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        if "code" in query or "error" in query:
            type(self).result = query
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<h3>You can close this tab and go back to the terminal.</h3>")

    def log_message(self, *args):  # keep the code out of the terminal
        pass


def exchange(client_id: str, client_secret: str, code: str, redirect_uri: str, verifier: str) -> dict:
    data = urllib.parse.urlencode({
        "client_id": client_id, "client_secret": client_secret, "code": code, "redirect_uri": redirect_uri,
        "grant_type": "authorization_code", "code_verifier": verifier}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=data), timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise SystemExit(f"Google refused the code (HTTP {exc.code}): {detail}") from exc


def main() -> int:
    print(__doc__.split("\n\n")[0], "\n")
    client_id = input("OAuth client ID: ").strip()
    client_secret = getpass.getpass("OAuth client secret (typing is hidden): ").strip()
    if not client_id or not client_secret:
        print("Both are needed.", file=sys.stderr)
        return 1

    server = http.server.HTTPServer(("127.0.0.1", 0), _Catcher)
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    url = auth_url(client_id, redirect_uri, state, verifier)
    print("\nOpening your browser. If it does not open, copy this address into it:\n\n" + url + "\n")
    print("Choose the Google account that owns the channel. If it asks which channel, pick the one to measure.")
    print("An 'app isn't verified' warning is expected for your own app: Advanced, then continue.\n")
    webbrowser.open(url)
    server.timeout = 5  # wake up regularly so the deadline below is honoured
    deadline = time.monotonic() + 300
    while not _Catcher.result and time.monotonic() < deadline:
        server.handle_request()
    got = _Catcher.result
    server.server_close()

    if not got:
        print("Nothing came back in time. Run it again.", file=sys.stderr)
        return 1
    if got.get("error"):
        print(f"Google said: {got['error']}. Nothing was changed.", file=sys.stderr)
        return 1
    if got.get("state") != state:
        print("The answer did not match this request (state). Nothing was used. Run it again.", file=sys.stderr)
        return 1

    tokens = exchange(client_id, client_secret, got["code"], redirect_uri, verifier)
    refresh = tokens.get("refresh_token")
    granted = set(tokens.get("scope", "").split())
    if not refresh:
        print("Google did not return a refresh token. Remove this app at "
              "https://myaccount.google.com/permissions and run this again.", file=sys.stderr)
        return 1
    missing = [s.rsplit("/", 1)[1] for s in SCOPES if s not in granted]
    if missing:
        print(f"WARNING: these permissions were not granted: {', '.join(missing)}. "
              "Tick every box on the consent page and run this again.", file=sys.stderr)
        return 1
    print("\nSuccess. Put these three lines in /srv/stacks/metrics/metrics.env on the server:\n")
    print(f"YOUTUBE_CLIENT_ID={client_id}")
    print("YOUTUBE_CLIENT_SECRET=<the client secret you just typed>")
    print(f"YOUTUBE_REFRESH_TOKEN={refresh}")
    print("\nThe refresh token is a password. Do not paste it into a chat or commit it anywhere.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
