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


# … (중략) …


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


# … (중략) …


@pytest.fixture
def fake_post_upload(monkeypatch):
    """돌려주는 list 에 부를 때마다 watermark 값이 쌓인다 — "소식이면 찍으라고 했나" 를 여기서 본다."""
    counter = {"n": 0}
    watermarks: list[bool] = []

    def _fake(raw: bytes, *, watermark: bool) -> str:  # 진짜와 같은 모양 — 키워드 전용 · 기본값 없음
        counter["n"] += 1
        watermarks.append(watermark)
        return f"posts/fake-{counter['n']}.jpg"

    monkeypatch.setattr("community.service.upload_post_image", _fake)
    return watermarks


def upload(client, tab: str = "notice") -> dict:
    # tab 은 워터마크만 정한다 — 글을 어느 탭에 저장하든 상관없어서 기존 테스트는 기본값으로 둔다
    return client.post(
        "/community/uploads", params={"tab": tab}, files={"file": ("x.jpg", b"not-checked-when-faked", "image/jpeg")}
    ).json()


def doc_with_image(key: str) -> dict:
    return {"type": "doc", "content": [{"type": "image", "attrs": {"key": key}}]}


# … (중략) …


def make_parent(db, n: int = 1, **overrides) -> User:
    """학부모 여럿 — 이메일·열쇠가 겹치면 unique 에 걸리므로 번호로 가른다."""
    return make_user(db, email=f"p{n}@example.com", provider_id=f"uid-p{n}", nickname=f"지민맘{n}", **overrides)


# … (중략) …


def comment(client, post_id: str, text: str = "감사합니다", **extra):
    return client.post(f"/community/posts/{post_id}/comments", json={"body": doc(text), **extra})


# … (중략) …


def react(client, post_id: str, emoji: str = "❤️"):
    return client.post(f"/community/posts/{post_id}/reactions", json={"emoji": emoji})


# … (중략) …


def make_student(db, n: int = 1, **overrides) -> User:
    return make_user(db, email=f"s{n}@example.com", provider_id=f"uid-s{n}", role="student", **overrides)


# … (중략) …


def post_talk(client, title: str = "선생님께", text: str = "할 말이 있어요", private: bool = False):
    return client.post(
        "/community/posts", json={"tab": "talk", "title": title, "body": doc(text), "isPrivate": private}
    )


# … (중략) …


# ── 비밀글 ───────────────────────────────────────────────


@pytest.fixture
def secret(db, client, sent):
    """학생 A 가 talk 비밀글 하나 · 선생님 댓글 하나. (작성자, 글 id, 댓글 id, 선생님)"""
    teacher = make_user(db, email="d@example.com", provider_id="uid-d", name="선생님", role="director")
    author = make_student(db, 1)
    login_as(client, author)
    pid = post_talk(client, title="친구랑 싸웠어요", text="속상해요", private=True).json()["publicId"]
    login_as(client, teacher)
    cid = comment(client, pid, "괜찮아, 내일 얘기하자").json()["publicId"]
    return author, pid, cid, teacher


@pytest.mark.parametrize("who", ["other_parent", "other_student"])
def test_secret_every_door_is_404(db, client, secret, who):
    """문 5곳(+댓글·반응의 쓰기·떼기) 전부 404 — 문은 서로 독립이라 하나만 막으면 다른 문으로 들어온다."""
    _, pid, cid, _ = secret
    viewer = make_parent(db, 9) if who == "other_parent" else make_student(db, 9)
    login_as(client, viewer)
    base = f"/community/posts/{pid}"
    assert client.get(base).status_code == 404                          # ① 글 열기
    assert client.post(f"{base}/read").status_code == 404               # ② 읽음
    assert client.get(f"{base}/comments").status_code == 404            # ③ 댓글 보기
    assert comment(client, pid).status_code == 404                      #    댓글 쓰기
    assert client.get(f"{base}/reactions").status_code == 404           # ④ 반응 보기
    assert react(client, pid).status_code == 404                        #    반응 달기
    assert client.delete(f"{base}/reactions").status_code == 404        #    반응 떼기
    assert client.delete(base).status_code == 404                       # ⑤ 글 삭제
    assert client.delete(f"/community/comments/{cid}").status_code == 404  # 댓글 삭제


def test_secret_list_sends_only_a_shell(db, client, secret):
    """목록엔 🔒 줄로 남지만 **내용은 응답에 없다** — 화면이 가리는 건 방어가 아니다 (F12 로 보인다)."""
    _, pid, _, _ = secret
    login_as(client, make_parent(db, 9))
    rows = client.get("/community/posts", params={"tab": "talk"}).json()["posts"]
    assert len(rows) == 1
    row = rows[0]
    assert row["publicId"] == pid and row["isPrivate"] is True
    assert row["title"] == "" and row["authorName"] == ""  # 누가 썼는지도 안 보인다
    assert row["body"] == {"type": "doc", "content": []}
    assert row["mediaUrls"] == {} and row["mine"] is False
    # 픽스처가 댓글 하나를 달아뒀다 — 진짜 값은 1인데 껍데기라 0
    assert row["reactions"] == {} and row["commentCount"] == 0
    assert "속상" not in str(row) and "싸웠" not in str(row)


def test_secret_photo_url_is_not_issued(db, client, sent, fake_post_upload):
    """사진 주소는 서명돼서 15분간 누구나 연다 — 남의 비밀글엔 만들지도 않는다."""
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
    """부모도 ✗ — 아이가 쓴 비밀글 포함. 서버엔 "누구 부모" 가 아니라
    "쓴 사람인가" 만 있어서 다른 학부모와 같은 답이 나온다."""
    _, pid, _, _ = secret
    login_as(client, make_parent(db, 9))
    assert client.get(f"/community/posts/{pid}").status_code == 404


def test_public_talk_post_is_open(db, client, sent):
    """비밀글이 아니면 can_read 와 같은 답 — 새 함수가 일반 글을 막지 않는다."""
    login_as(client, make_student(db, 1))
    pid = post_talk(client).json()["publicId"]
    login_as(client, make_parent(db, 9))
    res = client.get(f"/community/posts/{pid}")
    assert res.status_code == 200 and res.json()["isPrivate"] is False
