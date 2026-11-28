import uuid

import pytest
from fastapi.testclient import TestClient

from main import app
from models.user import User


# The fake Google account used across the tests. id is the provider_id (Google sub) slot.
GOOGLE_USER = {
    "id": "google-uid-777",
    "email": "parent777@example.com",
    "name": "김학부모",
}


@pytest.fixture
def client():
    """A new TestClient per test. For why follow_redirects=False, see test_auth.py.

    (test_auth.py has the same fixture. When a third file needs it, it moves to conftest.)
    """
    return TestClient(app, follow_redirects=False)


class _FakeResponse:
    """Imitates an httpx response — the status_code and json() the router uses are enough."""

    def __init__(self, status_code: int, json_data: dict):
        self.status_code = status_code
        self._json = json_data

    def json(self):
        return self._json


class _FakeGoogle:
    """Imitates httpx.AsyncClient.

    Unlike _FakeAsyncClient in test_auth.py, **the user_info to respond with is injected.**
    This is because the case of the same person logging in again with only the name changed (scenario 3) has to be created.
    """

    def __init__(self, user_info: dict):
        self.user_info = user_info

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, data=None, **kwargs):
        # the step that exchanges the voucher (code) → the pass (access_token)
        return _FakeResponse(200, {"access_token": "fake_google_access_token"})

    async def get(self, url, headers=None, **kwargs):
        # the userinfo window — the identity lookup step
        return _FakeResponse(200, self.user_info)


def _login(client, monkeypatch, user_info: dict):
    """Passes the Google login callback once through the normal flow.

    - swaps httpx.AsyncClient for a fake so it does not touch the network
    - puts the same state in both the cookie and the URL to pass the CSRF check
    """
    monkeypatch.setattr("auth.router.httpx.AsyncClient", lambda: _FakeGoogle(user_info))

    state = "state_for_test"
    client.cookies.set("oauth_state", state)

    return client.get(
        "/auth/google/callback",
        params={"code": "fake_code", "state": state},
    )


# … (omitted) …


# ──────────────────────────────────────────────────────────────────────
# 🔴 Incident regression tests — where a long profile picture URL blocked signup
#
# On the first day of launch, one parent got a 500 on Google login. The profile picture URL Google sent was
# 1,132 characters and the column was varchar(500), so the INSERT was rejected. The transaction rolled back and
# **the users row was never created** = signup failed.
#
# Two things are checked here, and **the second is the point**:
#   ① signup goes all the way even with a long URL   (Text column + guard)
#   ② over the limit, the picture is dropped and the account is created (decoration cannot block the main thing)
#
# ⚠️ Why pytest did not catch this originally: the fake Google in the tests always gave a short URL.
#    **When imitating an outside system, imitating only "normal values" makes that imitation the blind spot.**
# ──────────────────────────────────────────────────────────────────────


def test_long_google_picture_does_not_block_signup(client, db, monkeypatch):
    """Even if the Google profile picture URL is over the limit, **signup succeeds** and only the picture is emptied."""
    from auth.service import MAX_PICTURE_LEN

    long_url = "https://lh3.googleusercontent.com/a-/" + "A" * (MAX_PICTURE_LEN + 1)
    user_info = {**GOOGLE_USER, "picture": long_url}

    response = _login(client, monkeypatch, user_info)
    assert response.status_code == 302, "긴 프사 URL 때문에 콜백이 끝까지 못 갔다"

    db.expire_all()
    users = db.query(User).all()
    assert len(users) == 1, "가입이 안 됐다 — 이게 8/29 에 실제로 터진 모양이다"
    assert users[0].picture is None, "상한을 넘은 URL 이 그대로 저장됐다"
    assert users[0].email == GOOGLE_USER["email"]


def test_google_picture_over_500_chars_is_stored(client, db, monkeypatch):
    """A URL over 500 characters but inside the limit is **stored as is** (passes only if the column is Text).

    With only the test above, "drop everything to None" would pass too.
    The column fix is verified only when the value that actually broke (1,132 characters) is seen to be stored normally.
    """
    real_world_len = 1132
    url = "https://lh3.googleusercontent.com/a-/" + "B" * (real_world_len - 37)
    assert len(url) == real_world_len

    _login(client, monkeypatch, {**GOOGLE_USER, "picture": url})

    db.expire_all()
    users = db.query(User).all()
    assert len(users) == 1
    assert users[0].picture == url, "1,132자 URL 이 저장되지 않았다 (컬럼이 아직 varchar?)"
