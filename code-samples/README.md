# Code samples

> The service code stays private. This folder holds a few excerpts whose logic is unchanged from production.

The rest of this repository explains the system in words. This folder shows **what those decisions look like in code.**

## Why these files

Grimsup is small, but the people using it are real: the parents, students, and teacher of one art academy. The hard parts were never about scale. They were places where **the obvious code was quietly wrong** — it passed the tests and still let the wrong person in, lost a record, or turned a parent away at the door.

Each file here is one of those places. I picked them by two rules:

- Publishing it does not affect operations or security.
- The design decision is visible in the code, and the comment next to it says **why**.

## What is here

| File | Comes from | The problem | What the code does |
|---|---|---|---|
| `community_permissions.py` | `community/service.py` — the permission block | A private post must be visible to its author and the teacher only. Not even the author's parent. But a post is reached through many routes, and blocking one leaves the others open. | Role whitelists per tab, and one function, `can_view_post`, that **every** route calls. The rule lives in one place. |
| `test_private_posts.py` | `tests/test_community.py` — the private post tests, with the helpers they need | "It is hidden on screen" is not a defense. | Knocks on every door and expects 404. Checks that the list response carries only an empty shell, and that no photo URL is issued. |
| `community_reactions.py` | `community/service.py` — read marks, counts, reactions | Two quick taps race each other and the second one is a 500. A push should go out only the first time someone reacts. Counting three tables in one JOIN multiplies the rows. | `ON CONFLICT DO NOTHING … RETURNING` lets the database decide atomically. Removing a reaction empties the emoji and keeps the row. One query per table. |
| `test_community_reactions.py` | `tests/test_community.py` — the reaction and list-count tests, with the helpers they need | | Set, change, remove. Push only when new. Counts skip deleted comments and removed reactions. |
| `audit_log.py` | `models/audit_log.py` (the model) and `gallery/service.py` (`record_room_open`) | The developer owns the database and can read every conversation between a parent and the teacher. That cannot be prevented. | So it is not prevented: **seeing leaves a trace.** Append-only, and if the record fails, the request fails too. Its tests exist in the private repository and are not excerpted here. |
| `signup_picture_guard.py` | `auth/service.py` — `MAX_PICTURE_LEN` and `_safe_picture` | [Incident #1](../docs/incidents.md): on launch day a parent could not sign up because a profile picture URL was longer than the column. | A decorative field must not be able to block signup. Two layers: a wider column, and a guard that drops the picture and keeps the account. |
| `test_signup_picture_guard.py` | `tests/test_user_create.py` — the regression tests, with the fake Google client they need | The tests had passed because the fake Google only ever returned a short URL. | Feeds the real length that broke, 1,132 characters. |
| `gallery_changes.py` | `gallery/service.py` — `get_changes`, `SAFE_MARGIN`, and the empty-poll sampling constants | The gallery polls every 3 seconds. A cursor on send time catches new messages only, so deletes and reactions never arrive. And a timestamp cursor silently drops a row whose transaction was still open when the poll ran. | A second channel on `updated_at` that also carries deleted rows, as tombstones. The cursor is always issued by the database, and each query looks back 5 seconds from it. Empty polls are logged one in ten. The picture is in [Gallery](../docs/features/gallery.md). |
| `test_gallery_changes.py` | `tests/test_gallery.py` — the `/changes` tests up to the reaction tests, with the helpers they need | | Cursor issue and round trip. 400 for a time with no offset. 404 for someone else's room. Tombstones carry nothing else. Reactions arrive per viewer. |
| `updated_at_trigger_migration.py` | The Alembic migration that added `messages.updated_at`, whole file | `updated_at` has to move on every UPDATE, including one that does not go through the ORM. Otherwise the change is never propagated, and no error is raised. | Column, backfill, index, trigger, in that order, and each step says why it is there. |
| `test_updated_at_trigger.py` | `tests/test_gallery.py` — one test, with the helpers it needs | | A regression guard for the app path. Its docstring says what the test cannot prove. |
| `post_body_validator.py` | `community/schemas.py` — the post body validator | A post body is JSON from the editor. If the server accepts what the screen does not draw, a post exists and does not show. And a deeply nested body can end in a 500. | One depth-first walk with allow lists that match the renderer. Depth and node count are checked before going down. No dedicated tests yet. |

## How to read them

- **These are excerpts.** They import modules that are not in this folder, so they do not run on their own.
- The logic is unchanged from production and identical in both folders. en/ is the code with its comments translated into English; ko/ is the same code with the original Korean comments as they were written, with internal references, date and decision-maker marks, and notes on problems not yet fixed removed.
- Where something was left out, it is marked `… (omitted)`. Those marks, and the header lines in `audit_log.py` that name the two original files it combines, are the only lines that are not in the original.
- Korean strings inside the code — error messages and test data — are code, so they are the same in both folders.
