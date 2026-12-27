from __future__ import annotations

import base64
import hashlib
import importlib.util
import urllib.parse
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "auth.py"
spec = importlib.util.spec_from_file_location("auth_script", SCRIPT)
assert spec and spec.loader
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)


def test_pkce_challenge_is_s256_of_verifier():
    verifier, challenge = auth.make_pkce()
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert challenge == expected
    assert 43 <= len(verifier) <= 128
    assert "=" not in verifier and "=" not in challenge
    assert auth.make_pkce() != (verifier, challenge)


def test_authorization_url_requests_only_required_scopes_and_offline_access():
    url = auth.build_authorization_url(
        "client id", "http://127.0.0.1:1234/", "state-value", "challenge-value"
    )
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "accounts.google.com"
    assert query["scope"][0].split() == [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["state-value"]
    assert query["redirect_uri"] == ["http://127.0.0.1:1234/"]


def test_auth_script_does_not_contain_file_writes_or_client_libraries():
    import re

    source = SCRIPT.read_text()
    assert re.search(r"(?<![\w.])open\(", source) is None
    assert "write_text" not in source
    assert "google_auth_oauthlib" not in source
