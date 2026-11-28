# Code samples

> 🇰🇷 한국어: [README.ko.md](./README.ko.md)

> The service code stays private. This folder holds a few excerpts whose logic is unchanged from production.

The rest of this repository explains the system in words. This folder shows **what those decisions look like in code.**

1. [Private post permissions](#private-post-permissions)
2. [Reactions and read marks](#reactions-and-read-marks)
3. [Audit log](#audit-log)
4. [Signup picture guard](#signup-picture-guard)
5. [Gallery change sync](#gallery-change-sync)
6. [The updated_at trigger](#the-updated_at-trigger)
7. [Post body validator](#post-body-validator)

## Why these files

Grimsup is small, but the people using it are real: the parents, students, and teacher of one art academy. The hard parts were never about scale. They were places where **the obvious code was quietly wrong** — it passed the tests and still let the wrong person in, lost a record, or turned a parent away at the door.

Each file here is one of those places. I picked them by two rules:

- Publishing it does not affect operations or security.
- The design decision is visible in the code, and the comment next to it says **why**.

## What is here

### Private post permissions

- **Problem:** A private post must be visible to its author and the teacher only. Not even the author's parent. But a post is reached through many routes, and blocking one leaves the others open.
- **What the code does:** Role whitelists per tab, and one function, `can_view_post`, that **every** route calls. The rule lives in one place.
- **Tests:** "It is hidden on screen" is not a defense, so the tests knock on every door and expect 404. They check that the list response carries only an empty shell, and that no photo URL is issued.
- **Comes from:** `community/service.py` — the permission block. `tests/test_community.py` — the private post tests, with the helpers they need.
- **Files:** `community_permissions.py` [en](./en/community_permissions.py) · [ko](./ko/community_permissions.py) · `test_private_posts.py` [en](./en/test_private_posts.py) · [ko](./ko/test_private_posts.py)

### Reactions and read marks

- **Problem:** Two quick taps race each other and the second one is a 500. A push should go out only the first time someone reacts. Counting three tables in one JOIN multiplies the rows.
- **What the code does:** `ON CONFLICT DO NOTHING … RETURNING` lets the database decide atomically. Removing a reaction empties the emoji and keeps the row. Counts take one query per table.
- **Tests:** Set, change, remove. Push only when new. Counts skip deleted comments and removed reactions.
- **Comes from:** `community/service.py` — read marks, counts, reactions. `tests/test_community.py` — the reaction and list-count tests, with the helpers they need.
- **Files:** `community_reactions.py` [en](./en/community_reactions.py) · [ko](./ko/community_reactions.py) · `test_community_reactions.py` [en](./en/test_community_reactions.py) · [ko](./ko/test_community_reactions.py)

### Audit log

- **Problem:** The developer owns the database and can read every conversation between a parent and the teacher. That cannot be prevented.
- **What the code does:** So it is not prevented: **seeing leaves a trace.** The table is append-only, and if the record fails, the request fails too.
- **Tests:** They exist in the private repository and are not excerpted here.
- **Comes from:** `models/audit_log.py` (the model) and `gallery/service.py` (`record_room_open`).
- **Files:** `audit_log.py` [en](./en/audit_log.py) · [ko](./ko/audit_log.py)

### Signup picture guard

- **Problem:** [Incident #1](../docs/incidents.md): on launch day a parent could not sign up because a profile picture URL was longer than the column.
- **What the code does:** A decorative field must not be able to block signup. Two layers: a wider column, and a guard that drops the picture and keeps the account.
- **Tests:** The tests had passed because the fake Google only ever returned a short URL. The regression tests feed the real length that broke, 1,132 characters.
- **Comes from:** `auth/service.py` — `MAX_PICTURE_LEN` and `_safe_picture`. `tests/test_user_create.py` — the regression tests, with the fake Google client they need.
- **Files:** `signup_picture_guard.py` [en](./en/signup_picture_guard.py) · [ko](./ko/signup_picture_guard.py) · `test_signup_picture_guard.py` [en](./en/test_signup_picture_guard.py) · [ko](./ko/test_signup_picture_guard.py)

### Gallery change sync

- **Problem:** The gallery polls every 3 seconds. A cursor on send time catches new messages only, so deletes and reactions never arrive. And a timestamp cursor silently drops a row whose transaction was still open when the poll ran.
- **What the code does:** A second channel on `updated_at` that also carries deleted rows, as tombstones. The cursor is always issued by the database, and each query looks back 5 seconds from it. Empty polls are logged one in ten. The picture is in [Gallery](../docs/features/gallery.md).
- **Tests:** Cursor issue and round trip. 400 for a time with no offset. 404 for someone else's room. Tombstones carry nothing else. Reactions arrive per viewer.
- **Comes from:** `gallery/service.py` — `get_changes`, `SAFE_MARGIN`, and the empty-poll sampling constants. `tests/test_gallery.py` — the `/changes` tests up to the reaction tests, with the helpers they need.
- **Files:** `gallery_changes.py` [en](./en/gallery_changes.py) · [ko](./ko/gallery_changes.py) · `test_gallery_changes.py` [en](./en/test_gallery_changes.py) · [ko](./ko/test_gallery_changes.py)

### The updated_at trigger

- **Problem:** `updated_at` has to move on every UPDATE, including one that does not go through the ORM. Otherwise the change is never propagated, and no error is raised.
- **What the code does:** Column, backfill, index, trigger, in that order. Each step says why it is there.
- **Tests:** A regression guard for the app path. Its docstring says what the test cannot prove.
- **Comes from:** The Alembic migration that added `messages.updated_at`, whole file. `tests/test_gallery.py` — one test, with the helpers it needs.
- **Files:** `updated_at_trigger_migration.py` [en](./en/updated_at_trigger_migration.py) · [ko](./ko/updated_at_trigger_migration.py) · `test_updated_at_trigger.py` [en](./en/test_updated_at_trigger.py) · [ko](./ko/test_updated_at_trigger.py)

### Post body validator

- **Problem:** A post body is JSON from the editor. If the server accepts what the screen does not draw, a post exists and does not show. And a deeply nested body can end in a 500.
- **What the code does:** One depth-first walk with allow lists that match the renderer. Depth and node count are checked before going down.
- **Tests:** No dedicated tests yet.
- **Comes from:** `community/schemas.py` — the post body validator.
- **Files:** `post_body_validator.py` [en](./en/post_body_validator.py) · [ko](./ko/post_body_validator.py)

## How to read them

- **These are excerpts** that import modules not in this folder, so they do not run on their own.
- The logic is unchanged from production and identical in both folders: en/ has the comments translated into English, and ko/ has the original Korean comments with internal references, date and decision-maker marks, and notes on problems not yet fixed removed.
- The only lines that are not in the original are the `… (omitted)` marks where something was left out, and the header lines in `audit_log.py` that name the two original files it combines.
- Korean strings inside the code — error messages and test data — are code, so they are the same in both folders.
