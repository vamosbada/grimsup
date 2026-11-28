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


# … (omitted) …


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


# … (omitted) …


@pytest.fixture
def fake_post_upload(monkeypatch):
    """The returned list collects the watermark value on every call — "was it told to stamp when it is news" is checked here."""
    counter = {"n": 0}
    watermarks: list[bool] = []

    def _fake(raw: bytes, *, watermark: bool) -> str:  # same shape as the real one — keyword-only · no default
        counter["n"] += 1
        watermarks.append(watermark)
        return f"posts/fake-{counter['n']}.jpg"

    monkeypatch.setattr("community.service.upload_post_image", _fake)
    return watermarks


def upload(client, tab: str = "notice") -> dict:
    # tab only decides the watermark — it does not matter which tab the post is saved in, so existing tests keep the default
    return client.post(
        "/community/uploads", params={"tab": tab}, files={"file": ("x.jpg", b"not-checked-when-faked", "image/jpeg")}
    ).json()


def doc_with_image(key: str) -> dict:
    return {"type": "doc", "content": [{"type": "image", "attrs": {"key": key}}]}


# … (omitted) …


def make_parent(db, n: int = 1, **overrides) -> User:
    """Several parents — a duplicate email or key hits the unique constraint, so they are told apart by number."""
    return make_user(db, email=f"p{n}@example.com", provider_id=f"uid-p{n}", nickname=f"지민맘{n}", **overrides)


# … (omitted) …


def comment(client, post_id: str, text: str = "감사합니다", **extra):
    return client.post(f"/community/posts/{post_id}/comments", json={"body": doc(text), **extra})


# … (omitted) …


def react(client, post_id: str, emoji: str = "❤️"):
    return client.post(f"/community/posts/{post_id}/reactions", json={"emoji": emoji})


# … (omitted) …


def make_student(db, n: int = 1, **overrides) -> User:
    return make_user(db, email=f"s{n}@example.com", provider_id=f"uid-s{n}", role="student", **overrides)


# … (omitted) …


def post_talk(client, title: str = "선생님께", text: str = "할 말이 있어요", private: bool = False):
    return client.post(
        "/community/posts", json={"tab": "talk", "title": title, "body": doc(text), "isPrivate": private}
    )


# … (omitted) …


# ── Private posts ────────────────────────────────────────


@pytest.fixture
def secret(db, client, sent):
    """Student A writes one private talk post · the teacher writes one comment. (author, post id, comment id, teacher)"""
    teacher = make_user(db, email="d@example.com", provider_id="uid-d", name="선생님", role="director")
    author = make_student(db, 1)
    login_as(client, author)
    pid = post_talk(client, title="친구랑 싸웠어요", text="속상해요", private=True).json()["publicId"]
    login_as(client, teacher)
    cid = comment(client, pid, "괜찮아, 내일 얘기하자").json()["publicId"]
    return author, pid, cid, teacher


@pytest.mark.parametrize("who", ["other_parent", "other_student"])
def test_secret_every_door_is_404(db, client, secret, who):
    """All 5 doors (+ writing and removing comments and reactions) are 404 — the doors are independent, so blocking only one lets them in through another."""
    _, pid, cid, _ = secret
    viewer = make_parent(db, 9) if who == "other_parent" else make_student(db, 9)
    login_as(client, viewer)
    base = f"/community/posts/{pid}"
    assert client.get(base).status_code == 404                          # ① open the post
    assert client.post(f"{base}/read").status_code == 404               # ② mark read
    assert client.get(f"{base}/comments").status_code == 404            # ③ see comments
    assert comment(client, pid).status_code == 404                      #    write a comment
    assert client.get(f"{base}/reactions").status_code == 404           # ④ see reactions
    assert react(client, pid).status_code == 404                        #    add a reaction
    assert client.delete(f"{base}/reactions").status_code == 404        #    remove a reaction
    assert client.delete(base).status_code == 404                       # ⑤ delete the post
    assert client.delete(f"/community/comments/{cid}").status_code == 404  # delete a comment


def test_secret_list_sends_only_a_shell(db, client, secret):
    """It stays in the list as a 🔒 row, but **the content is not in the response** — hiding it on screen is not a defense (F12 shows it)."""
    _, pid, _, _ = secret
    login_as(client, make_parent(db, 9))
    rows = client.get("/community/posts", params={"tab": "talk"}).json()["posts"]
    assert len(rows) == 1
    row = rows[0]
    assert row["publicId"] == pid and row["isPrivate"] is True
    assert row["title"] == "" and row["authorName"] == ""  # who wrote it is not shown either
    assert row["body"] == {"type": "doc", "content": []}
    assert row["mediaUrls"] == {} and row["mine"] is False
    # the fixture left one comment — the real value is 1, but it is a shell so 0
    assert row["reactions"] == {} and row["commentCount"] == 0
    assert "속상" not in str(row) and "싸웠" not in str(row)


def test_secret_photo_url_is_not_issued(db, client, sent, fake_post_upload):
    """A photo URL is signed and anyone can open it for 15 minutes — for someone else's private post it is not even created."""
    login_as(client, make_student(db, 1))
    key = upload(client)["key"]
    client.post(
        "/community/posts",
        json={"tab": "talk", "title": "그림", "body": doc_with_image(key), "isPrivate": True},
    )
    login_as(client, make_parent(db, 9))
    row = client.get("/community/posts", params={"tab": "talk"}).json()["posts"][0]
    assert row["mediaUrls"] == {} and row["body"]["content"] == []


@pytest.mark.parametrize("who", ["author", "teacher"])
def test_secret_author_and_teacher_see_everything(db, client, secret, who):
    author, pid, _, teacher = secret
    login_as(client, author if who == "author" else teacher)
    res = client.get(f"/community/posts/{pid}")
    assert res.status_code == 200 and res.json()["title"] == "친구랑 싸웠어요"
    assert client.get(f"/community/posts/{pid}/comments").status_code == 200
    row = client.get("/community/posts", params={"tab": "talk"}).json()["posts"][0]
    assert row["title"] == "친구랑 싸웠어요" and row["authorName"] != ""


def test_secret_hidden_from_authors_parent(db, client, secret):
    """Not parents either — including a private post their child wrote. The server has no "whose parent",
    only "is this the author", so the answer is the same as for any other parent."""
    _, pid, _, _ = secret
    login_as(client, make_parent(db, 9))
    assert client.get(f"/community/posts/{pid}").status_code == 404


def test_public_talk_post_is_open(db, client, sent):
    """If it is not a private post, the answer is the same as can_read — the new function does not block ordinary posts."""
    login_as(client, make_student(db, 1))
    pid = post_talk(client).json()["publicId"]
    login_as(client, make_parent(db, 9))
    res = client.get(f"/community/posts/{pid}")
    assert res.status_code == 200 and res.json()["isPrivate"] is False
