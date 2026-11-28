"""Community input schemas + the body JSON validator.

The body is the JSON document Tiptap emits (storing HTML calls for dangerouslySetInnerHTML and
the one layer of XSS defense is gone). The screen (lib/docRender.tsx) **draws only the nodes it knows**, and here
**only the known nodes are accepted.** Both layers look at the same list — if the server accepts and stores what the screen
does not draw, there is a post that "is on the server but does not show on screen", and if the screen makes what the server
rejects, the teacher presses upload and gets a 422. So the constants below have to be **the same character for character**
as docRender.tsx, and when one side changes the other side changes in the same commit.

Why one DFS function and not a library (JSON Schema · a recursive Pydantic model):
  · The allow list is finite (13 nodes · 7 marks · 11 colors · 3 sizes). If the rules grow into dozens, reconsider then
  · "total characters · total nodes · depth" are known only after walking the whole tree, and JSON Schema cannot express that
    → a DFS is needed anyway, and that DFS visits every node, so type·attrs·marks can be checked right there
  · toStoredDoc·measureDoc on the screen are DFS of the same shape, so they read side by side

Infinite recursion cannot happen — JSON is a tree by its grammar and cannot express a cycle, and the dict json.loads
builds is a new object per node too. The real danger is the **depth bomb** (thousands of nested levels → RecursionError → 500), and
that is cut by looking at the depth **before going down** into a child (however deep the JSON, recursion is at most MAX_DEPTH+1).
The node count works the same way — it cuts the moment it meets the 2001st, it does not walk everything and then count. This is
so that no CPU is spent on a malicious 1MB JSON.
"""
import re
import uuid
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

# ── Allow lists ── 🔴 must be the same as frontend/src/lib/docRender.tsx ──────────────

# 13 node types. doc comes only as the root.
NODE_TYPES = frozenset({
    "doc", "paragraph", "text", "hardBreak",
    "bulletList", "orderedList", "listItem",
    "image", "table", "tableRow", "tableCell", "tableHeader", "youtube",
})

# 7 mark types — they attach only to text nodes.
MARK_TYPES = frozenset({"bold", "italic", "underline", "strike", "link", "ink", "size"})

# 11 text colors. What is stored is the **name**, and the actual color is decided by the screen's --ink-* tokens.
# So even if the palette changes, old posts follow. To add a color: here + docRender.tsx INK_COLORS + globals.css.
INK_COLORS = frozenset({
    "pink", "red", "orange", "yellow", "green", "teal",
    "sky", "blue", "purple", "gray", "slate",
})

# 3 text sizes. The default is no mark.
SIZES = frozenset({"small", "large", "xlarge"})

# Parent → the children that can come. Leaves (text · hardBreak · image · youtube) must have no content.
# Without this table, things like "text directly inside a table" get accepted — the screen renderer draws it, but when Tiptap
# opens it again it breaks as a schema violation.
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

# Limits — depth puts doc at 0 and adds +1 per child (counted down to text). nodes is everything except doc.
# chars is the sum of text node characters — Python len is code points, so it equals [...text].length on the screen
# (JS .length is UTF-16, so it counts an emoji as 2 and drifts — the screen was matched to this).
# Why depth 10: at 6, "a list inside a table cell" (doc›table›row›cell›list›item›p›text = 7) is blocked.
# At 10, a list folded twice and a list inside a table all work, and it is a hundred times away from the recursion limit (1000).
MAX_DEPTH = 10
MAX_NODES = 2000
MAX_CHARS = 10_000

YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
HREF_MAX = 2048

# The reason a person will read — Pydantic carries it as is in the 422 detail, and the screen shows that text.
ERR_TOO_LONG = "글이 너무 길어요. 조금 줄여주세요"
ERR_TOO_MANY = "글에 들어간 조각(문단·칸·사진)이 너무 많아요. 조금 줄여주세요"
ERR_TOO_DEEP = "글 구조가 너무 깊어요 (표 안의 목록, 겹겹이 접힌 목록 등). 조금 펴주세요"
ERR_BLANK = "내용을 적어주세요"
ERR_SHAPE = "글 형식이 올바르지 않아요"  # a shape the screen does not make — a hand-made request or a bug


class _Counter:
    """The tally of one DFS. Passed as function arguments, four values would go back and forth on every recursion, so they are bundled."""
    __slots__ = ("nodes", "chars", "blank", "has_text")

    def __init__(self) -> None:
        self.nodes = 0
        self.chars = 0
        self.blank = True  # False if there is any one of text (excluding whitespace)·photo·YouTube
        # Is there non-whitespace **text**. blank is False with only a photo, so it cannot tell "photo + text required" (works)
        self.has_text = False


def _is_https(value: object) -> bool:
    return isinstance(value, str) and value.startswith("https://") and len(value) <= HREF_MAX


def _check_mark(mark: object) -> None:
    """One mark — type and attrs. Anything outside the allow list is ERR_SHAPE."""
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
        # bold · italic · underline · strike must have no attrs
        raise ValueError(ERR_SHAPE)


def _check_attrs(ntype: str, attrs: object) -> None:
    """Node attrs — only image{key} · youtube{videoId} have them, and the rest must have none."""
    if ntype == "image":
        if not isinstance(attrs, dict) or set(attrs) != {"key"}:
            raise ValueError(ERR_SHAPE)
        key = attrs["key"]
        if not isinstance(key, str) or not key:
            raise ValueError(ERR_SHAPE)
        # Whether key is **a file this person uploaded** is not known here (the DB has to be checked) — service checks it with post_media
    elif ntype == "youtube":
        if not isinstance(attrs, dict) or set(attrs) != {"videoId"}:
            raise ValueError(ERR_SHAPE)
        if not isinstance(attrs["videoId"], str) or not YOUTUBE_ID_RE.match(attrs["videoId"]):
            raise ValueError(ERR_SHAPE)
    elif attrs is not None:
        raise ValueError(ERR_SHAPE)


def _walk(node: object, depth: int, parent: str | None, c: _Counter) -> None:
    """Check one node and go to its children. 🔴 Depth·count are checked **before going down** (see the head comment)."""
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

    # Allowed keys only. The extra attrs Tiptap emits (colspan etc.) are already trimmed by toStoredDoc on the screen.
    if not set(node) <= {"type", "attrs", "content", "marks", "text"}:
        raise ValueError(ERR_SHAPE)

    if ntype != "doc":
        c.nodes += 1
        if c.nodes > MAX_NODES:
            raise ValueError(ERR_TOO_MANY)

    _check_attrs(ntype, node.get("attrs"))

    if ntype == "text":
        text = node.get("text")
        if not isinstance(text, str) or not text:  # ProseMirror rejects an empty text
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
        raise ValueError(ERR_SHAPE)  # marks·text only on text nodes

    if ntype in ("image", "youtube"):
        c.blank = False

    content = node.get("content")
    if ntype in LEAF_TYPES:
        if content is not None:
            raise ValueError(ERR_SHAPE)
        return
    # Container — no content or an empty array is allowed (an empty paragraph = one blank line)
    if content is None:
        return
    if not isinstance(content, list):
        raise ValueError(ERR_SHAPE)
    for child in content:
        _walk(child, depth + 1, ntype, c)


def validate_doc(doc: object, *, max_chars: int = MAX_CHARS, allow_blank: bool = False) -> _Counter:
    """Check the whole body JSON. If it passes, return the tally (_Counter); if not, ValueError (one sentence a person will read).
    Why the tally is returned: so the tree is not walked once more to check "text required" for works.

    Order: shape·allow lists·limits while walking, "blank post" after walking everything — because there is no knowing where the text will be.

    Two options for comments:
      max_chars    A comment is 500 (COMMENT_MAX_CHARS). While walking it cuts at the post limit (10,000) — that is the bomb defense line —
                   and the comment limit is checked after the walk is done. It is inside 10,000, so the traversal cost is already bounded.
      allow_blank  A comment with only a GIF may have an empty body. "No body and no GIF" is blocked by CommentCreate.
    """
    c = _Counter()
    _walk(doc, 0, None, c)
    if c.chars > max_chars:
        raise ValueError(ERR_TOO_LONG)
    if c.blank and not allow_blank:
        raise ValueError(ERR_BLANK)
    return c


# … (omitted) …
