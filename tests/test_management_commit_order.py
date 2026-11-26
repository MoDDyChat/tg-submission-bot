"""Preset/section mutations in management.py commit before Telegram I/O.

`docs/architecture.md` (transaction boundary invariant): external I/O is never
performed inside an open transaction that has already written something. The
management handlers mutate a preset/section and then notify admins — the write
must be committed before `notify_admins` hits the network.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from handlers.moderator import management
from keyboards.callbacks import TagPresetCB
from tests.helpers import FakeState, make_callback, make_message, make_user

PRESET_TYPE = "art"
PRESET_ID = 5


# ── helpers ───────────────────────────────────────────────────────────

def _patch_management(monkeypatch, *, section, preset=None) -> None:
    """Silence everything around the mutation; only commit/notify order matters."""
    monkeypatch.setattr(management, "_guard_management_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(management, "_delete_user_message", AsyncMock())
    monkeypatch.setattr(management, "get_tag_preset_section", AsyncMock(return_value=section))
    monkeypatch.setattr(
        management, "get_tag_preset_section_by_label", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(management, "get_tag_preset", AsyncMock(return_value=preset))
    monkeypatch.setattr(management, "_validate_preset_values", AsyncMock(return_value=None))
    monkeypatch.setattr(management, "_render_preset_sections", AsyncMock())
    monkeypatch.setattr(management, "_render_preset_list", AsyncMock())
    monkeypatch.setattr(management, "_render_preset_item", AsyncMock())


def _record_order(monkeypatch, session: AsyncMock) -> MagicMock:
    """One manager records both `session.commit` and `notify_admins` calls."""
    manager = MagicMock()
    manager.attach_mock(session.commit, "commit")
    notify = AsyncMock()
    manager.attach_mock(notify, "notify_admins")
    monkeypatch.setattr(management.admin_notifications, "notify_admins", notify)
    return manager


def _assert_commit_before_notify(manager: MagicMock, session: AsyncMock) -> None:
    names = [name for name, _args, _kwargs in manager.mock_calls]
    assert "commit" in names, "mutation was never committed before admin notification"
    assert "notify_admins" in names
    assert names.index("commit") < names.index("notify_admins")
    session.commit.assert_awaited_once()
    management.admin_notifications.notify_admins.assert_awaited_once()


def _section():
    return SimpleNamespace(key=PRESET_TYPE, label="Раздел")


def _preset():
    return SimpleNamespace(id=PRESET_ID, preset_type=PRESET_TYPE, label="Метка", tag="tag")


# ── runners: one per mutating handler ─────────────────────────────────

async def _run_create_section(monkeypatch, session: AsyncMock) -> None:
    section = _section()
    _patch_management(monkeypatch, section=section)
    monkeypatch.setattr(
        management, "create_tag_preset_section", AsyncMock(return_value=section),
    )
    await management.handle_add_section_label_input(
        make_message(text="Раздел"), session, FakeState(), make_user(),
    )


async def _run_update_section(monkeypatch, session: AsyncMock) -> None:
    _patch_management(monkeypatch, section=_section())
    monkeypatch.setattr(management, "update_tag_preset_section", AsyncMock())
    await management.handle_edit_section_label_input(
        make_message(text="Новый раздел"),
        session,
        FakeState({"management_preset_type": PRESET_TYPE}),
        make_user(),
    )


async def _run_delete_section(monkeypatch, session: AsyncMock) -> None:
    _patch_management(monkeypatch, section=_section())
    monkeypatch.setattr(management, "delete_tag_preset_section", AsyncMock())
    callback = make_callback()
    callback_data = TagPresetCB(action="delete_section_confirm", preset_type=PRESET_TYPE)
    await management.handle_delete_section_confirm(
        callback, callback_data, session, FakeState(), make_user(),
    )


async def _run_create_preset(monkeypatch, session: AsyncMock) -> None:
    preset = _preset()
    _patch_management(monkeypatch, section=_section(), preset=preset)
    monkeypatch.setattr(management, "create_tag_preset", AsyncMock(return_value=preset))
    await management.handle_add_preset_label_input(
        make_message(text="Метка | #tag"),
        session,
        FakeState({"management_preset_type": PRESET_TYPE}),
        make_user(),
    )


async def _run_update_preset_label(monkeypatch, session: AsyncMock) -> None:
    _patch_management(monkeypatch, section=_section(), preset=_preset())
    monkeypatch.setattr(management, "update_tag_preset", AsyncMock())
    await management.handle_edit_label_input(
        make_message(text="Новая метка"),
        session,
        FakeState({"management_preset_type": PRESET_TYPE, "management_preset_id": PRESET_ID}),
        make_user(),
    )


async def _run_update_preset_tag(monkeypatch, session: AsyncMock) -> None:
    _patch_management(monkeypatch, section=_section(), preset=_preset())
    monkeypatch.setattr(management, "update_tag_preset", AsyncMock())
    await management.handle_edit_tag_input(
        make_message(text="#newtag"),
        session,
        FakeState({"management_preset_type": PRESET_TYPE, "management_preset_id": PRESET_ID}),
        make_user(),
    )


async def _run_delete_preset(monkeypatch, session: AsyncMock) -> None:
    _patch_management(monkeypatch, section=_section(), preset=_preset())
    monkeypatch.setattr(management, "delete_tag_preset", AsyncMock())
    callback = make_callback()
    callback_data = TagPresetCB(
        action="delete_confirm", preset_type=PRESET_TYPE, preset_id=PRESET_ID,
    )
    await management.handle_delete_confirm(
        callback, callback_data, session, FakeState(), make_user(),
    )


# ── tests ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "runner",
    [
        _run_create_section,
        _run_update_section,
        _run_delete_section,
        _run_create_preset,
        _run_update_preset_label,
        _run_update_preset_tag,
        _run_delete_preset,
    ],
    ids=[
        "create_section",
        "update_section",
        "delete_section",
        "create_preset",
        "update_preset_label",
        "update_preset_tag",
        "delete_preset",
    ],
)
async def test_preset_mutation_commits_before_notify_admins(monkeypatch, runner) -> None:
    session = AsyncMock()
    manager = _record_order(monkeypatch, session)

    await runner(monkeypatch, session)

    _assert_commit_before_notify(manager, session)
