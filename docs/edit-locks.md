# Edit Locks in tg-submission-bot

## Purpose

Optimistic locks (edit locks) prevent two moderators from editing the same resource at the same time. Implemented in `services/edit_lock.py` via the `edit_locks` table.

---

## Инварианты

- **Статуса `in_review` не существует.** Открытие поста по `/start review_<id>` берёт лок и перерисовывает карточку в топике, но `submissions.status` остаётся `pending` — «занято прямо сейчас» живёт исключительно в `edit_locks`. Попытка завести отдельный статус занятости разъедет очередь, дашборд и подсчёты, которые фильтруют по `pending`.
- **Edit-локи защищают только от гонки двух РАЗНЫХ модераторов.** Локи ключуются на `moderator_id`, поэтому двойной клик одного и того же модератора проходит `extend_lock` дважды без препятствий — от него защищает исключительно атомарный переход состояния (`transition_submission_status` и соседние guard-запросы): проигравший гонку получает `False` и не выполняет ни одного побочного эффекта.

---

## Table `edit_locks`

| Field | Type | Description |
|------|-----|----------|
| resource_type | VARCHAR(64) PK | Resource type (see below) |
| resource_id | VARCHAR(128) PK | Resource ID (see below) |
| moderator_id | BIGINT NOT NULL | Telegram ID of the lock holder |
| acquired_at | TIMESTAMPTZ NOT NULL | Acquisition time |
| expires_at | TIMESTAMPTZ NOT NULL | Expiration time (UTC) |

**Composite PK:** (`resource_type`, `resource_id`)

---

## Resource types

| resource_type | resource_id | What it protects | TTL |
|---------------|-------------|--------------|-----|
| `submission` | `str(submission.id)` | Viewing/editing a specific post | `config.edit_lock_ttl_seconds` (default 300s) |
| `management` | `presets` | CRUD on tag sections and presets | `config.edit_lock_ttl_seconds` (default 300s) |
| `management` | `banned` | Banned-user list + unban | `config.edit_lock_ttl_seconds` (default 300s) |
| `management` | `moderators` | Moderator roster (grant/revoke roles, invites) | `config.edit_lock_ttl_seconds` (default 300s) |

Locks are **forcibly released** only when a moderator is fully demoted: `remove_moderator()` calls `release_moderator_locks()`, which deletes every lock held by that user — both `submission` locks (keyed on `moderator_id = User.id`) and `management` locks (keyed on `moderator_id = telegram_id`). The affected submission cards are then repainted in their own short sessions after the role-change transaction commits (see `services/roles.py`, `repaint_released_cards`). `revoke_admin()` leaves the target's locks untouched — the user remains a moderator, so their ongoing edit sessions keep working.

The same split applies wherever a lock owner is resolved for display: `services/dashboard.py::_build_locks_block` looks the owner up via `get_user_by_telegram_id` for `management` locks and via `get_user_by_id` for `submission` locks.

---

## API (`services/edit_lock.py`)

```python
acquire_lock(resource_type, resource_id, moderator_id, ttl_seconds) -> bool
```
Attempts to acquire the lock. Returns `True` on success. If someone else's lock is active, returns `False` (does not raise). Uses `INSERT ... ON CONFLICT DO UPDATE` — atomic.

```python
extend_lock(resource_type, resource_id, moderator_id, ttl_seconds) -> bool
```
Extends the TTL of an existing lock held by the same moderator. Returns `False` if the lock has expired or belongs to another moderator.

```python
release_lock(resource_type, resource_id, moderator_id) -> None
```
Releases the lock. Only if `moderator_id` matches; leaves other moderators' locks untouched.

```python
cleanup_edit_locks_job(session) -> None
```
APScheduler job: deletes all records with `expires_at < NOW()`. Runs periodically. The deletion is committed **before** iterating over Telegram: each submission lock's card is then updated afterward by `services/roles.py::repaint_released_cards` (shared with forced release on demotion), in its own short per-lock session, so the network call doesn't hold a transaction open with the write (see `docs/architecture.md`).

---

## Lifecycle scenarios

### submission lock

```
handler review.py (/start review_<id>)
  → acquire_lock("submission", str(sub_id), mod_id, ttl=300)
  → if False → "Пост сейчас редактирует другой модератор" ("Another moderator is currently editing this post")

During an active session (FSM viewing_post):
  → every handler starts with _ensure_submission_lock(...) (handlers/moderator/_helpers.py)
  → if False → optional tracked-message cleanup → FSM clear → MODERATOR_LOCK_LOST
    (alert for callbacks, plain reply for text messages) → handler returns, no side effects

Cancel paths (publish_now cancel, schedule «Отмена»):
  → _extend_submission_lock_from_state(...) — best effort, result ignored

Terminal actions (publish / reject / ban):
  → release_lock after a successful action

handle_close:
  → release_lock explicitly

APScheduler cleanup_edit_locks_job:
  → cleans up expired records and commits; then for each submission lock
    updates the card in the forum topic (removes the "being edited" indicator)
    with no notifications — each card in its own short session
```

### management lock

```
handle_presets_menu / handle_banned_users / handle_moderators_menu
  → acquire_lock("management", "presets"|"banned"|"moderators", mod_id, ttl=300)
  → if False → "Раздел сейчас редактирует @other" ("This section is currently being edited by @other")

Every CRUD callback (add/edit/delete preset, add/edit/delete section, unban,
roster list/card/add/invite):
  → extend_lock("management", "presets"|"banned"|"moderators", mod_id, ttl=300)
  → if False → alert "Сессия истекла, войдите снова" ("Session expired, please re-enter")

handle_close_management / handle_home / _cancel_management:
  → release_lock("management", "presets"|"banned"|"moderators", mod_id)
```

---

## Behavior on lock loss

On `extend_lock → False` (the lock expired or was taken over), `_ensure_submission_lock` in `handlers/moderator/_helpers.py` is the one place that reacts:
- The moderator receives the `MODERATOR_LOCK_LOST` message from `core/messages.py` — as a callback alert or a plain reply, depending on the `alert` flag
- The FSM is cleared (`state.clear()`)
- All temporary preview messages are deleted where the place passes `delete_tracked=True`; the triggering message itself is deleted with `delete_event_message=True`

`_ensure_submission_lock(event, session, state, moderator_id, *, sub_id=None, alert, delete_tracked=False, delete_event_message=False)` is the single implementation of "extend the lock, or tell the moderator it is lost"; it extends `sub_id` (or the id stored in FSM when `None`) and returns `bool`. Every difference between call sites is a flag, not a separate copy of the block, so a new handler must go through it. For a `CallbackQuery` the chat used for tracked-message cleanup comes from `event.message.chat` — the callback itself has no `chat`.

---

## Configuration

```env
EDIT_LOCK_TTL_SECONDS=300   # Lock TTL in seconds (default 5 minutes)
```

Available via `config.edit_lock_ttl_seconds`.

---

## /cancel and locks

The behavior of the `/cancel` command depends on the current FSM state:

| State | `/cancel` behavior |
|-----------|---------------------|
| No state | "Нет активного действия" ("No active action") |
| management_* | Releases `management/presets`, `management/banned` and `management/moderators` → returns to the home screen |
| `viewing_post` | Releases `submission/<id>` + updates the card → FSM is reset |
| editing_*, picking_*, confirm_* (sub-state) | Extends the lock: if we still hold it — deletes sub-state messages, returns to `viewing_post`; if the lock was lost — FSM is reset, `MODERATOR_LOCK_LOST` message |

**Key principle:** leaving a sub-state (`/cancel`) does NOT release the lock — the moderator
remains the post's "owner". Only leaving `viewing_post` (or closing via "Close")
releases the lock.

The «Связаться с автором» composer (`ContactViewer.writing_message`) counts as a sub-state: `handle_contact_start` stores the post's `sub_id` in FSM, so `/cancel` there extends the lock and returns to `viewing_post` with the media preview and action buttons kept. If a contact button of another post is pressed while a review is already open, the open post's `sub_id` is left untouched, so `/cancel` reverts to the post the moderator actually has open.

---

## noop callback (locked post button)

When another moderator has opened a post for editing, the card in the forum topic shows a
`✏️ Редактирует @mod` ("Being edited by @mod") button with `callback_data="noop"`.

The lock indicator is **always computed from `edit_locks`** inside `topics._resolve_card_lock_owner()`,
rather than being passed in by the caller: `update_submission_card()` and `probe_submission_card()` don't
accept `lock_owner`. Otherwise, any call site that forgot to pass the owner through (the tag wizard,
caption editing, scheduling) would redraw a locked post as free — with the
"New" status and a live "Edit" button. A moderator without an `@username` yields `locked_by=""`
(the generic "Редактируется модератором" ("Being edited by a moderator") label), but the card remains locked.

The `handle_noop` handler in `handlers/moderator/__init__.py`:
1. Finds the submission by `topic_card_message_id == callback.message.message_id`
2. Gets the active lock via `edit_lock.get_active_lock`
3. **If the clicker holds the lock** (`active.moderator_id == db_user.id`) — answers with
   `callback.answer(url="https://t.me/<bot>?start=review_<id>")`, which Telegram turns into a
   redirect back into the moderator's DM with the bot (`answerCallbackQuery` only accepts
   `t.me/<bot>?start=…` links, which is exactly the deep link `cmd_start_review` already handles;
   re-entering re-acquires the same lock via `acquire_lock`'s same-owner branch). If the bot
   username is unavailable, falls back to the `LOCK_NOOP_SELF` alert.
   `cmd_start_review` guards against the resulting duplicate views: its cleanup+render section runs
   under a per-chat `asyncio.Lock` (`review._render_locks`), because a render deletes the previously
   tracked messages and only records the new ids *after* Telegram accepted the album — two concurrent
   renders would both read an id-less state and leave a second copy behind. Inside the lock, a repeat
   within `_RENDER_DEDUP_SECONDS` (10s) of the last finished render of the same `sub_id` is skipped
   (`view_rendered_at` in FSM data) so a double tap does not make the view flicker; a later re-entry
   still redraws, which is how a moderator recovers a view whose messages are gone.
4. Otherwise responds with `callback.answer(LOCK_NOOP_HELD_BY.format(mod=...), show_alert=True)`
