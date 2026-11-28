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
    """Fake send_push — only collects (user_id, kind, ctx). No real sending or subscription lookup happens.
    The name imported by community.service has to be replaced (not the original in push.service)."""
    calls: list[tuple[int, str, dict]] = []
    monkeypatch.setattr("community.service.send_push", lambda uid, kind, ctx: calls.append((uid, kind, ctx)))
    return calls


def doc(text: str) -> dict:
    """Plain text → a JSON document with one paragraph (body went from a string to a document). Same shape as the USING of migration 16."""
    return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


def write(client, tab="notice", title="10월 휴원 안내", body="5일 월요일 휴원입니다"):
    return client.post("/community/posts", json={"tab": tab, "title": title, "body": doc(body)})


# … (omitted) …


def make_parent(db, n: int = 1, **overrides) -> User:
    """Several parents — a duplicate email or key hits the unique constraint, so they are told apart by number."""
    return make_user(db, email=f"p{n}@example.com", provider_id=f"uid-p{n}", nickname=f"지민맘{n}", **overrides)


def notice_id(client, director) -> str:
    """Write one notice as the teacher and return its publicId. The cookie is still the teacher's afterwards."""
    login_as(client, director)
    return write(client).json()["publicId"]


def comment(client, post_id: str, text: str = "감사합니다", **extra):
    return client.post(f"/community/posts/{post_id}/comments", json={"body": doc(text), **extra})


# … (omitted) …


from models.post_reaction import PostReaction  # noqa: E402 — used only in the reaction block
from push.messages import build  # noqa: E402


def react(client, post_id: str, emoji: str = "❤️"):
    return client.post(f"/community/posts/{post_id}/reactions", json={"emoji": emoji})


def reaction_pushes(sent) -> list[tuple[int, str, dict]]:
    """sent also has new-post alerts mixed in — pick out only the reaction alerts."""
    return [c for c in sent if c[1] == "community.new_reaction"]


def test_reaction_set_change_remove(db, client, director, sent):
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))

    res = react(client, post_id, "❤️")
    assert res.status_code == 200
    assert res.json() == {"counts": {"❤️": 1}, "mine": "❤️"}

    # changing does not add a row, it changes that row — the composite PK enforces one per person
    assert react(client, post_id, "👍").json() == {"counts": {"👍": 1}, "mine": "👍"}
    assert db.query(PostReaction).count() == 1

    url = f"/community/posts/{post_id}/reactions"
    assert client.delete(url).json() == {"counts": {}, "mine": None}
    # after removing, the row stays and only the emoji is empty — the row is the memory of "reacted before"
    row = db.query(PostReaction).one()
    db.refresh(row)
    assert row.emoji is None
    # removing what is already gone is not an error — pressed from two tabs, the result is the single "none"
    again = client.delete(url)
    assert again.status_code == 200 and again.json() == {"counts": {}, "mine": None}


def test_reaction_counts_are_per_person(db, client, director, sent):
    """counts is the same for everyone, mine differs per viewer."""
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
    """🔴 Only the first one pushes — changing, and removing then adding again, stay quiet.
    The recipient is one person, the author."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))

    react(client, post_id, "❤️")
    pushes = reaction_pushes(sent)
    assert len(pushes) == 1
    user_id, _, ctx = pushes[0]
    assert user_id == director.id
    assert ctx["emoji"] == "❤️" and ctx["public_id"] == post_id and ctx["tab"] == "notice"

    react(client, post_id, "👍")
    assert len(reaction_pushes(sent)) == 1  # change → still 1

    client.delete(f"/community/posts/{post_id}/reactions")
    react(client, post_id, "❤️")
    assert len(reaction_pushes(sent)) == 1  # remove then add again → still 1 (turning it off and on does not ring)


def test_own_reaction_is_not_pushed(db, client, director, sent):
    """A reaction I put on my own post is not sent — the teacher's phone must not ring from their own reaction."""
    post_id = notice_id(client, director)
    assert react(client, post_id).status_code == 200
    assert reaction_pushes(sent) == []


def test_emoji_not_in_list_is_422(db, client, director, sent):
    """Anything outside the list is 422 before it reaches the handler — arbitrary characters do not pile up."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))
    assert react(client, post_id, "🔥").status_code == 422
    assert db.query(PostReaction).count() == 0


def test_reactions_hidden_from_who_cannot_read(db, client, director, sent):
    """Someone who cannot read the notice (a parent awaiting approval) gets 404 for reactions too — the same line as hiding the post's existence (same as comments)."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db, status="pending"))
    url = f"/community/posts/{post_id}/reactions"
    assert client.get(url).status_code == 404
    assert react(client, post_id).status_code == 404
    assert client.delete(url).status_code == 404
    assert db.query(PostReaction).count() == 0


def test_guest_can_react_on_news(db, client, director, sent):
    """If you can read it, you can react — on news, guests too. This differs from comments (not on news)."""
    login_as(client, director)
    post_id = write(client, tab="news").json()["publicId"]
    login_as(client, make_user(db, role="guest", email="g@example.com", provider_id="uid-g"))
    assert react(client, post_id).json() == {"counts": {"❤️": 1}, "mine": "❤️"}


# ── Reactions and comment count on list cards (the teacher: "on every community post") ──


def test_list_shows_reactions_and_comment_count(db, client, director, sent):
    """Every post in the list has reactions·commentCount — the same numbers as counts in the detail /reactions.
    There are two posts, so it also checks that numbers do not mix between posts (GROUP BY post_id)."""
    busy = notice_id(client, director)
    quiet = write(client, title="조용한 공지").json()["publicId"]
    p1, p2 = make_parent(db, 1), make_parent(db, 2)
    for user, emoji in ((p1, "❤️"), (p2, "👍")):
        login_as(client, user)
        react(client, busy, emoji)
        comment(client, busy)
    login_as(client, p1)
    root = comment(client, busy, "원댓글").json()["publicId"]
    comment(client, busy, "답글", parentPublicId=root)  # replies are counted too

    rows = {p["publicId"]: p for p in client.get("/community/posts", params={"tab": "notice"}).json()["posts"]}
    assert rows[busy]["reactions"] == {"❤️": 1, "👍": 1}
    assert rows[busy]["commentCount"] == 4
    assert rows[quiet]["reactions"] == {} and rows[quiet]["commentCount"] == 0
    # the detail has the same shape (both use the one post_counts)
    detail = client.get(f"/community/posts/{busy}").json()
    assert detail["reactions"] == {"❤️": 1, "👍": 1} and detail["commentCount"] == 4


def test_list_counts_skip_deleted_comments_and_removed_reactions(db, client, director, sent):
    """Deleted comments · removed reactions (emoji NULL rows) are not counted — what is gone from the detail must not stay in the list numbers."""
    post_id = notice_id(client, director)
    login_as(client, make_parent(db))
    cid = comment(client, post_id).json()["publicId"]
    react(client, post_id, "❤️")
    assert client.delete(f"/community/comments/{cid}").status_code == 204
    client.delete(f"/community/posts/{post_id}/reactions")

    row = client.get("/community/posts", params={"tab": "notice"}).json()["posts"][0]
    assert row["reactions"] == {} and row["commentCount"] == 0
