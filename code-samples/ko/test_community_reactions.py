import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from auth.service import create_token
from community.service import display_name
from conftest import build_user
from main import app
from models.post import Post
from models.student import Student
from models.user import User


@pytest.fixture
def client():
    return TestClient(app, follow_redirects=False)


def make_user(db, **overrides) -> User:
    fields = dict(email="p@example.com", name="학부모", provider_id="uid-p", role="parent", status="active")
    fields.update(overrides)
    user = build_user(**fields)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def login_as(client, user: User) -> None:
    client.cookies.set("access_token", create_token({"sub": str(user.public_id)}))


@pytest.fixture
def director(db, client) -> User:
    user = make_user(db, email="d@example.com", provider_id="uid-d", name="선생님", role="director")
    login_as(client, user)
    return user


@pytest.fixture
def sent(monkeypatch) -> list[tuple[int, str, dict]]:
    """send_push 를 가짜로 — (user_id, kind, ctx) 만 모은다. 실제 발송·구독 조회는 안 일어난다.
    community.service 가 import 한 이름을 바꿔야 한다 (push.service 의 원본이 아니라)."""
    calls: list[tuple[int, str, dict]] = []
    monkeypatch.setattr("community.service.send_push", lambda uid, kind, ctx: calls.append((uid, kind, ctx)))
    return calls


def doc(text: str) -> dict:
    """줄글 → 문단 하나짜리 JSON 문서 (body 가 문자열에서 문서로). 마이그레이션 16 의 USING 과 같은 모양."""
    return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


def write(client, tab="notice", title="10월 휴원 안내", body="5일 월요일 휴원입니다"):
    return client.post("/community/posts", json={"tab": tab, "title": title, "body": doc(body)})


# … (중략) …


def make_parent(db, n: int = 1, **overrides) -> User:
    """학부모 여럿 — 이메일·열쇠가 겹치면 unique 에 걸리므로 번호로 가른다."""
    return make_user(db, email=f"p{n}@example.com", provider_id=f"uid-p{n}", nickname=f"지민맘{n}", **overrides)


def notice_id(client, director) -> str:
    """선생님으로 공지 하나 쓰고 publicId. 쓴 뒤에도 쿠키는 선생님 그대로."""
    login_as(client, director)
    return write(client).json()["publicId"]


def comment(client, post_id: str, text: str = "감사합니다", **extra):
    return client.post(f"/community/posts/{post_id}/comments", json={"body": doc(text), **extra})


# … (중략) …


from models.post_reaction import PostReaction  # noqa: E402 — 반응 블록에서만 쓴다
from push.messages import build  # noqa: E402


def react(client, post_id: str, emoji: str = "❤️"):
    return client.post(f"/community/posts/{post_id}/reactions", json={"emoji": emoji})


def reaction_pushes(sent) -> list[tuple[int, str, dict]]:
    """sent 에는 새 글 알림도 섞여 있다 — 반응 알림만 골라낸다."""
    return [c for c in sent if c[1] == "community.new_reaction"]


def test_reaction_set_change_remove(db, client, director, sent):
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))

    res = react(client, post_id, "❤️")
    assert res.status_code == 200
    assert res.json() == {"counts": {"❤️": 1}, "mine": "❤️"}

    # 바꾸면 새 줄이 아니라 그 줄이 바뀐다 — 복합 PK 가 한 사람당 하나를 강제
    assert react(client, post_id, "👍").json() == {"counts": {"👍": 1}, "mine": "👍"}
    assert db.query(PostReaction).count() == 1

    url = f"/community/posts/{post_id}/reactions"
    assert client.delete(url).json() == {"counts": {}, "mine": None}
    # 떼도 줄은 남고 이모지만 빈다 — 줄이 "단 적 있다" 는 기억
    row = db.query(PostReaction).one()
    db.refresh(row)
    assert row.emoji is None
    # 이미 없는 걸 또 떼도 에러가 아니다 — 두 탭에서 눌러도 결과는 "없음" 하나
    again = client.delete(url)
    assert again.status_code == 200 and again.json() == {"counts": {}, "mine": None}


def test_reaction_counts_are_per_person(db, client, director, sent):
    """counts 는 모두에게 같고, mine 은 보는 사람마다 다르다."""
    post_id = notice_id(client, director)
    p1, p2, p3 = make_parent(db, 1), make_parent(db, 2), make_parent(db, 3)
    for user, emoji in ((p1, "❤️"), (p2, "❤️"), (p3, "👍")):
        login_as(client, user)
        react(client, post_id, emoji)

    url = f"/community/posts/{post_id}/reactions"
    login_as(client, p3)
    assert client.get(url).json() == {"counts": {"❤️": 2, "👍": 1}, "mine": "👍"}
    login_as(client, director)
    assert client.get(url).json()["mine"] is None


def test_reaction_push_only_when_new(db, client, director, sent):
    """🔴 처음 단 것만 푸시 — 바꾸기도, 뗐다가 다시 달기도 조용히.
    받는 사람은 글쓴이 한 명."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))

    react(client, post_id, "❤️")
    pushes = reaction_pushes(sent)
    assert len(pushes) == 1
    user_id, _, ctx = pushes[0]
    assert user_id == director.id
    assert ctx["emoji"] == "❤️" and ctx["public_id"] == post_id and ctx["tab"] == "notice"

    react(client, post_id, "👍")
    assert len(reaction_pushes(sent)) == 1  # 바꾸기 → 그대로 1

    client.delete(f"/community/posts/{post_id}/reactions")
    react(client, post_id, "❤️")
    assert len(reaction_pushes(sent)) == 1  # 뗐다가 다시 달기 → 그대로 1 (껐다 켰다 해도 안 울린다)


def test_own_reaction_is_not_pushed(db, client, director, sent):
    """내 글에 내가 단 반응은 안 보낸다 — 선생님 폰이 자기 반응으로 울리면 안 된다."""
    post_id = notice_id(client, director)
    assert react(client, post_id).status_code == 200
    assert reaction_pushes(sent) == []


def test_emoji_not_in_list_is_422(db, client, director, sent):
    """목록 밖은 핸들러에 닿기 전에 422 — 아무 글자나 쌓이지 않는다."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))
    assert react(client, post_id, "🔥").status_code == 422
    assert db.query(PostReaction).count() == 0


def test_reactions_hidden_from_who_cannot_read(db, client, director, sent):
    """공지를 못 읽는 사람(승인 대기 학부모)은 반응도 404 — 글의 존재 은닉과 같은 선 (댓글과 같다)."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db, status="pending"))
    url = f"/community/posts/{post_id}/reactions"
    assert client.get(url).status_code == 404
    assert react(client, post_id).status_code == 404
    assert client.delete(url).status_code == 404
    assert db.query(PostReaction).count() == 0


def test_guest_can_react_on_news(db, client, director, sent):
    """읽을 수 있으면 달 수 있다 — 소식은 게스트도. 댓글(소식 ✗)과 다른 점."""
    login_as(client, director)
    post_id = write(client, tab="news").json()["publicId"]
    login_as(client, make_user(db, role="guest", email="g@example.com", provider_id="uid-g"))
    assert react(client, post_id).json() == {"counts": {"❤️": 1}, "mine": "❤️"}


# ── 목록 카드의 표정·댓글 수 (선생님 "모든 커뮤니티 글에") ──


def test_list_shows_reactions_and_comment_count(db, client, director, sent):
    """목록 글마다 reactions·commentCount — 상세 /reactions 의 counts 와 같은 숫자.
    글이 둘이라 숫자가 글끼리 섞이지 않는지(GROUP BY post_id)도 같이 본다."""
    busy = notice_id(client, director)
    quiet = write(client, title="조용한 공지").json()["publicId"]
    p1, p2 = make_parent(db, 1), make_parent(db, 2)
    for user, emoji in ((p1, "❤️"), (p2, "👍")):
        login_as(client, user)
        react(client, busy, emoji)
        comment(client, busy)
    login_as(client, p1)
    root = comment(client, busy, "원댓글").json()["publicId"]
    comment(client, busy, "답글", parentPublicId=root)  # 대댓글도 센다

    rows = {p["publicId"]: p for p in client.get("/community/posts", params={"tab": "notice"}).json()["posts"]}
    assert rows[busy]["reactions"] == {"❤️": 1, "👍": 1}
    assert rows[busy]["commentCount"] == 4
    assert rows[quiet]["reactions"] == {} and rows[quiet]["commentCount"] == 0
    # 상세도 같은 모양 (post_counts 하나를 같이 쓴다)
    detail = client.get(f"/community/posts/{busy}").json()
    assert detail["reactions"] == {"❤️": 1, "👍": 1} and detail["commentCount"] == 4


def test_list_counts_skip_deleted_comments_and_removed_reactions(db, client, director, sent):
    """지운 댓글 · 뗀 반응(emoji NULL 줄)은 안 센다 — 상세에서 사라진 게 목록 숫자에 남으면 안 맞는다."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))
    cid = comment(client, post_id).json()["publicId"]
    react(client, post_id, "❤️")
    assert client.delete(f"/community/comments/{cid}").status_code == 204
    client.delete(f"/community/posts/{post_id}/reactions")

    row = client.get("/community/posts", params={"tab": "notice"}).json()["posts"][0]
    assert row["reactions"] == {} and row["commentCount"] == 0
