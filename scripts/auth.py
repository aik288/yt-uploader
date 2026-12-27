#!/usr/bin/env python3
"""One-shot Google OAuth desktop flow for yt-uploader.

Prompts for the OAuth client ID and secret, opens Google's consent page on a
temporary loopback listener, and prints the refresh token. It writes no files.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

AUTHORIZATION_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorization_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTHORIZATION_ENDPOINT}?{query}"


def exchange_code(
    client_id: str,
    client_secret: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> dict:
    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    ).encode("ascii")
    request = urllib.request.Request(
        TOKEN_ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            code_name = str(payload.get("error", "unknown_error"))
        except (ValueError, UnicodeDecodeError):
            code_name = "unknown_error"
        raise RuntimeError(f"Google rejected the token exchange: {code_name}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("Could not reach Google's token endpoint") from None


def main() -> int:
    print(
        "Create a Google OAuth client of type 'Desktop app' with the YouTube Data API v3 enabled.\n"
        "This flow requests only youtube.upload and youtube.readonly. No files are saved."
    )
    client_id = input("Google OAuth client ID: ").strip()
    client_secret = getpass.getpass("Google OAuth client secret (hidden): ").strip()
    if not client_id or not client_secret:
        print("Client ID and client secret are required.", file=sys.stderr)
        return 2

    state = secrets.token_urlsafe(32)
    verifier, challenge = make_pkce()
    result: dict[str, str] = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib callback name
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/":
                self.send_response(404)
                self.end_headers()
                return
            result.update(
                {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items() if values}
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(
                b"<html><body><h1>Authorization received</h1>"
                b"<p>You can close this window and return to the terminal.</p>"
                b"</body></html>"
            )

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            # Never log callback query strings.
            return

    server = HTTPServer(("127.0.0.1", 0), CallbackHandler)
    server.timeout = 300
    redirect_uri = f"http://127.0.0.1:{server.server_port}/"
    authorization_url = build_authorization_url(
        client_id, redirect_uri, state, challenge
    )
    print("\nOpening the browser for Google authorization...")
    print("If it does not open, visit this URL manually:\n")
    print(authorization_url)
    print()
    try:
        webbrowser.open(authorization_url, new=2)
        server.handle_request()
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    finally:
        server.server_close()

    if not result:
        print("No authorization callback was received.", file=sys.stderr)
        return 1
    if result.get("error"):
        print(f"Google returned an authorization error: {result['error']}", file=sys.stderr)
        return 1
    returned_state = result.get("state", "")
    if not hmac.compare_digest(returned_state, state):
        print("OAuth state did not match; discarded the callback.", file=sys.stderr)
        return 1
    code = result.get("code")
    if not code:
        print("Google did not return an authorization code.", file=sys.stderr)
        return 1

    try:
        payload = exchange_code(
            client_id, client_secret, code, verifier, redirect_uri
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    refresh_token = payload.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        print(
            "Google did not return a refresh token. Remove the app's prior access at "
            "https://myaccount.google.com/permissions and run this script again.",
            file=sys.stderr,
        )
        return 1
    granted = str(payload.get("scope", "")).split()
    unexpected = [scope for scope in granted if scope not in SCOPES]
    missing = [scope for scope in SCOPES if granted and scope not in granted]
    if unexpected or missing:
        print(
            "The granted scopes did not exactly match youtube.upload and youtube.readonly. "
            "Do not use this token; revoke access and try again.",
            file=sys.stderr,
        )
        return 1

    print("\nPaste this line into the server's .env and Portainer stack environment:\n")
    print(f"YOUTUBE_REFRESH_TOKEN={refresh_token}\n")
    print("Keep it secret. You can clear your terminal scrollback after pasting it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
