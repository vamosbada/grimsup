"""커뮤니티 입력 스키마 + 본문 JSON 검사기.

본문은 Tiptap 이 내보내는 JSON 문서다 (HTML 저장은 dangerouslySetInnerHTML 을 부르고
XSS 방어 1겹이 사라진다). 화면(lib/docRender.tsx)은 **아는 노드만 그리고**, 여기는
**아는 노드만 받는다.** 두 겹이 같은 목록을 본다 — 화면이 안 그리는 걸 서버가 받아 저장하면
"서버엔 있는데 화면엔 안 보이는" 글이 생기고, 서버가 거부하는 걸 화면이 만들면 선생님이 올리기를
눌렀는데 422 가 난다. 그래서 아래 상수는 docRender.tsx 와 **글자 단위로 같아야** 하고, 한쪽을
바꾸면 다른 쪽도 같은 커밋에서 바꾼다.

왜 라이브러리(JSON Schema · Pydantic 재귀 모델)가 아니라 DFS 한 함수인가:
  · 허용 목록이 유한하다 (노드 13 · 마크 7 · 색 11 · 크기 3). 규칙이 수십 개로 늘면 그때 재고
  · "전체 글자 합 · 전체 노드 수 · 깊이" 는 나무를 다 돌아야 알고, JSON Schema 는 그걸 표현 못 한다
    → 어차피 DFS 가 필요하고, 그 DFS 가 노드마다 들르니 type·attrs·marks 도 그 자리에서 보면 된다
  · 화면의 toStoredDoc·measureDoc 이 같은 모양의 DFS 라 나란히 읽힌다

무한재귀는 생길 수 없다 — JSON 은 문법 자체가 나무라 고리를 표현할 수 없고, json.loads 가 만든
dict 도 노드마다 새 객체다. 진짜 위험은 **깊이 폭탄**(수천 겹 중첩 → RecursionError → 500)이고,
그건 자식으로 **내려가기 전에** 깊이를 보고 끊는다 (아무리 깊은 JSON 이 와도 재귀는 최대 MAX_DEPTH+1).
노드 수도 같은 방식 — 2001 번째를 만나는 순간 끊지, 다 돌고 세지 않는다. 악의적인 1MB JSON 에
CPU 를 쓰지 않기 위해서다.
"""
import re
import uuid
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

# ── 허용 목록 ── 🔴 frontend/src/lib/docRender.tsx 와 같아야 한다 ──────────────

# 노드 13종. doc 은 뿌리로만 온다.
NODE_TYPES = frozenset({
    "doc", "paragraph", "text", "hardBreak",
    "bulletList", "orderedList", "listItem",
    "image", "table", "tableRow", "tableCell", "tableHeader", "youtube",
})

# 마크 7종 — text 노드에만 붙는다.
MARK_TYPES = frozenset({"bold", "italic", "underline", "strike", "link", "ink", "size"})

# 글자 색 11개. 저장되는 건 **이름**이고 실제 색은 화면의 --ink-* 토큰이 정한다.
# 그래서 팔레트를 바꿔도 옛 글이 따라온다. 색을 추가하면 여기 + docRender.tsx INK_COLORS + globals.css.
INK_COLORS = frozenset({
    "pink", "red", "orange", "yellow", "green", "teal",
    "sky", "blue", "purple", "gray", "slate",
})

# 글자 크기 3단. 기본은 마크 없음.
SIZES = frozenset({"small", "large", "xlarge"})

# 부모 → 올 수 있는 자식. 잎(text · hardBreak · image · youtube)은 content 가 없어야 한다.
# 이 표가 없으면 "표 안에 바로 글자" 같은 걸 받게 된다 — 화면 렌더러는 그려주지만 Tiptap 이
# 다시 열 땐 스키마 위반으로 깨진다.
CHILDREN: dict[str, frozenset[str]] = {
    "doc": frozenset({"paragraph", "bulletList", "orderedList", "image", "table", "youtube"}),
    "paragraph": frozenset({"text", "hardBreak"}),
    "bulletList": frozenset({"listItem"}),
    "orderedList": frozenset({"listItem"}),
    "listItem": frozenset({"paragraph", "bulletList", "orderedList"}),
    "table": frozenset({"tableRow"}),
    "tableRow": frozenset({"tableCell", "tableHeader"}),
    "tableCell": frozenset({"paragraph", "bulletList", "orderedList"}),
    "tableHeader": frozenset({"paragraph", "bulletList", "orderedList"}),
}
LEAF_TYPES = NODE_TYPES - CHILDREN.keys()

# 한도 — depth 는 doc 을 0 으로 두고 자식마다 +1 (text 까지 센다). nodes 는 doc 을 뺀 전부.
# chars 는 text 노드 글자 합 — Python len 은 코드포인트라 화면의 [...text].length 와 같다
# (JS .length 는 UTF-16 이라 이모지를 2 로 세서 어긋난다 — 화면이 맞춰 뒀다).
# 깊이 10 인 이유: 6 이면 "표 칸 안의 목록"(doc›table›row›cell›list›item›p›text = 7)이 막힌다.
# 10 이면 목록 두 번 접기·표 안 목록이 다 되고, 재귀 한도(1000)와는 백 배 차이다.
MAX_DEPTH = 10
MAX_NODES = 2000
MAX_CHARS = 10_000

YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
HREF_MAX = 2048

# 사람이 읽을 이유 — Pydantic 이 422 detail 에 그대로 싣고, 화면이 그 문구를 띄운다.
ERR_TOO_LONG = "글이 너무 길어요. 조금 줄여주세요"
ERR_TOO_MANY = "글에 들어간 조각(문단·칸·사진)이 너무 많아요. 조금 줄여주세요"
ERR_TOO_DEEP = "글 구조가 너무 깊어요 (표 안의 목록, 겹겹이 접힌 목록 등). 조금 펴주세요"
ERR_BLANK = "내용을 적어주세요"
ERR_SHAPE = "글 형식이 올바르지 않아요"  # 화면이 안 만드는 모양 — 손으로 만든 요청이거나 버그


class _Counter:
    """DFS 한 번의 집계. 함수 인자로 돌리면 재귀마다 네 값을 주고받아야 해서 묶었다."""
    __slots__ = ("nodes", "chars", "blank", "has_text")

    def __init__(self) -> None:
        self.nodes = 0
        self.chars = 0
        self.blank = True  # 글자(공백 제외)·사진·유튜브 중 하나라도 있으면 False
        # 공백 아닌 **글자**가 있나. blank 는 사진만 있어도 False 라 "사진 + 글 필수"(works)를 못 가른다
        self.has_text = False


def _is_https(value: object) -> bool:
    return isinstance(value, str) and value.startswith("https://") and len(value) <= HREF_MAX


def _check_mark(mark: object) -> None:
    """마크 하나 — type 과 attrs. 허용 밖은 전부 ERR_SHAPE."""
    if not isinstance(mark, dict):
        raise ValueError(ERR_SHAPE)
    mtype = mark.get("type")
    if mtype not in MARK_TYPES:
        raise ValueError(ERR_SHAPE)
    attrs = mark.get("attrs")

    if mtype == "link":
        if not isinstance(attrs, dict) or set(attrs) != {"href"} or not _is_https(attrs["href"]):
            raise ValueError(ERR_SHAPE)
    elif mtype == "ink":
        if not isinstance(attrs, dict) or set(attrs) != {"color"} or attrs["color"] not in INK_COLORS:
            raise ValueError(ERR_SHAPE)
    elif mtype == "size":
        if not isinstance(attrs, dict) or set(attrs) != {"size"} or attrs["size"] not in SIZES:
            raise ValueError(ERR_SHAPE)
    elif attrs is not None:
        # bold · italic · underline · strike 는 attrs 가 없어야 한다
        raise ValueError(ERR_SHAPE)


def _check_attrs(ntype: str, attrs: object) -> None:
    """노드 attrs — image{key} · youtube{videoId} 만 있고, 나머지는 없어야 한다."""
    if ntype == "image":
        if not isinstance(attrs, dict) or set(attrs) != {"key"}:
            raise ValueError(ERR_SHAPE)
        key = attrs["key"]
        if not isinstance(key, str) or not key:
            raise ValueError(ERR_SHAPE)
        # key 가 **이 사람이 올린 파일**인지는 여기서 모른다 (DB 를 봐야 한다) — service 가 post_media 로 본다
    elif ntype == "youtube":
        if not isinstance(attrs, dict) or set(attrs) != {"videoId"}:
            raise ValueError(ERR_SHAPE)
        if not isinstance(attrs["videoId"], str) or not YOUTUBE_ID_RE.match(attrs["videoId"]):
            raise ValueError(ERR_SHAPE)
    elif attrs is not None:
        raise ValueError(ERR_SHAPE)


def _walk(node: object, depth: int, parent: str | None, c: _Counter) -> None:
    """노드 하나 검사하고 자식으로. 🔴 깊이·개수는 **내려가기 전에** 본다 (머리 주석)."""
    if depth > MAX_DEPTH:
        raise ValueError(ERR_TOO_DEEP)
    if not isinstance(node, dict):
        raise ValueError(ERR_SHAPE)

    ntype = node.get("type")
    if ntype not in NODE_TYPES:
        raise ValueError(ERR_SHAPE)
    if parent is None:
        if ntype != "doc":
            raise ValueError(ERR_SHAPE)
    elif ntype not in CHILDREN.get(parent, frozenset()):
        raise ValueError(ERR_SHAPE)

    # 허용 키만. Tiptap 이 내보내는 여분 attrs(colspan 등)는 화면 toStoredDoc 이 이미 깎는다.
    if not set(node) <= {"type", "attrs", "content", "marks", "text"}:
        raise ValueError(ERR_SHAPE)

    if ntype != "doc":
        c.nodes += 1
        if c.nodes > MAX_NODES:
            raise ValueError(ERR_TOO_MANY)

    _check_attrs(ntype, node.get("attrs"))

    if ntype == "text":
        text = node.get("text")
        if not isinstance(text, str) or not text:  # ProseMirror 는 빈 text 를 거부한다
            raise ValueError(ERR_SHAPE)
        c.chars += len(text)
        if c.chars > MAX_CHARS:
            raise ValueError(ERR_TOO_LONG)
        if text.strip():
            c.blank = False
            c.has_text = True
        for mark in node.get("marks") or []:
            _check_mark(mark)
    elif "marks" in node or "text" in node:
        raise ValueError(ERR_SHAPE)  # 마크·글자는 text 노드에만

    if ntype in ("image", "youtube"):
        c.blank = False

    content = node.get("content")
    if ntype in LEAF_TYPES:
        if content is not None:
            raise ValueError(ERR_SHAPE)
        return
    # 컨테이너 — content 가 없거나 빈 배열인 건 허용 (빈 문단 = 빈 줄 한 칸)
    if content is None:
        return
    if not isinstance(content, list):
        raise ValueError(ERR_SHAPE)
    for child in content:
        _walk(child, depth + 1, ntype, c)


def validate_doc(doc: object, *, max_chars: int = MAX_CHARS, allow_blank: bool = False) -> _Counter:
    """본문 JSON 전체 검사. 통과하면 집계(_Counter)를 돌려주고, 아니면 ValueError(사람이 읽을 한 문장).
    집계를 돌려주는 이유: works 의 "글자 필수" 를 보려고 나무를 한 번 더 돌지 않기 위해서.

    순서: 모양·허용 목록·한도는 돌면서, "빈 글" 은 다 돌고 나서 — 글자가 어디 있을지 모르니까.

    댓글용 두 옵션:
      max_chars    댓글은 500 (COMMENT_MAX_CHARS). 도는 중엔 글 한도(10,000)로 끊고 — 그게 폭탄 방어선이다 —
                   댓글 한도는 다 돈 뒤에 본다. 10,000 안쪽이라 순회 비용은 이미 묶여 있다.
      allow_blank  GIF 만 단 댓글은 본문이 비어도 된다. "본문도 GIF 도 없음" 은 CommentCreate 가 막는다.
    """
    c = _Counter()
    _walk(doc, 0, None, c)
    if c.chars > max_chars:
        raise ValueError(ERR_TOO_LONG)
    if c.blank and not allow_blank:
        raise ValueError(ERR_BLANK)
    return c


# … (중략) …
