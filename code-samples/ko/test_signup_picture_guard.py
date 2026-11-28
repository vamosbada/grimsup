import uuid

import pytest
from fastapi.testclient import TestClient

from main import app
from models.user import User


# 테스트 전체에서 쓸 가짜 구글 계정. id 가 provider_id(구글 sub) 자리다.
GOOGLE_USER = {
    "id": "google-uid-777",
    "email": "parent777@example.com",
    "name": "김학부모",
}


@pytest.fixture
def client():
    """테스트마다 새 TestClient. follow_redirects=False 이유는 test_auth.py 참고.

    (test_auth.py 에도 같은 fixture 가 있다. 세 번째 파일이 필요해지면 conftest 로 옮긴다.)
    """
    return TestClient(app, follow_redirects=False)


class _FakeResponse:
    """httpx 응답 흉내 — 라우터가 쓰는 status_code 와 json() 만 있으면 충분."""

    def __init__(self, status_code: int, json_data: dict):
        self.status_code = status_code
        self._json = json_data

    def json(self):
        return self._json


class _FakeGoogle:
    """httpx.AsyncClient 흉내.

    test_auth.py 의 _FakeAsyncClient 와 달리 **응답할 user_info 를 주입받는다.**
    같은 사람이 이름만 바꿔서 다시 로그인하는 상황(3번 시나리오)을 만들어야 하기 때문.
    """

    def __init__(self, user_info: dict):
        self.user_info = user_info

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, data=None, **kwargs):
        # 교환권(code) → 출입카드(access_token) 교환 단계
        return _FakeResponse(200, {"access_token": "fake_google_access_token"})

    async def get(self, url, headers=None, **kwargs):
        # userinfo 창구 — 신원 조회 단계
        return _FakeResponse(200, self.user_info)


def _login(client, monkeypatch, user_info: dict):
    """구글 로그인 콜백을 정상 흐름으로 한 번 통과시킨다.

    - 네트워크를 안 타도록 httpx.AsyncClient 를 가짜로 바꿔치기
    - state 를 쿠키와 URL 양쪽에 같게 넣어 CSRF 검증을 통과시킴
    """
    monkeypatch.setattr("auth.router.httpx.AsyncClient", lambda: _FakeGoogle(user_info))

    state = "state_for_test"
    client.cookies.set("oauth_state", state)

    return client.get(
        "/auth/google/callback",
        params={"code": "fake_code", "state": state},
    )


# … (중략) …


# ──────────────────────────────────────────────────────────────────────
# 🔴 인시던트 회귀 테스트 — 긴 프사 URL 로 가입이 막혔던 자리
#
# 공개 첫날 학부모 한 분이 구글 로그인에서 500 을 받았다. 구글이 준 프사 URL 이
# 1,132자였고 컬럼이 varchar(500) 이라 INSERT 가 거부됐다. 트랜잭션이 롤백되어
# **users 행이 아예 안 만들어졌다** = 가입 실패.
#
# 여기서 확인하는 것은 두 가지고, **둘째가 본질이다**:
#   ① 긴 URL 이 와도 가입이 끝까지 간다   (컬럼 Text + 가드)
#   ② 상한을 넘으면 프사를 버리고 계정은 만든다 (장식이 본체를 못 막는다)
#
# ⚠️ 왜 pytest 가 원래 이걸 못 잡았나: 테스트의 가짜 구글이 늘 짧은 URL 만 줬다.
#    **바깥 시스템을 흉내 낼 때 "정상값"만 흉내 내면 그 흉내가 곧 사각지대**가 된다.
# ──────────────────────────────────────────────────────────────────────


def test_long_google_picture_does_not_block_signup(client, db, monkeypatch):
    """구글 프사 URL 이 상한을 넘어도 **가입은 성공**하고, 프사만 비워진다."""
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
    """500자를 넘되 상한 안쪽인 URL 은 **그대로 저장**된다 (컬럼이 Text 여야 통과).

    위 테스트만 있으면 "전부 None 으로 버리기" 로도 통과해버린다.
    실제로 터진 값(1,132자)이 정상 저장되는 것까지 봐야 컬럼 수리가 검증된다.
    """
    real_world_len = 1132
    url = "https://lh3.googleusercontent.com/a-/" + "B" * (real_world_len - 37)
    assert len(url) == real_world_len

    _login(client, monkeypatch, {**GOOGLE_USER, "picture": url})

    db.expire_all()
    users = db.query(User).all()
    assert len(users) == 1
    assert users[0].picture == url, "1,132자 URL 이 저장되지 않았다 (컬럼이 아직 varchar?)"
