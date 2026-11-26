"""Tests for the shared edit-or-send tracked-message helper."""

from __future__ import annotations

from aiogram.exceptions import TelegramBadRequest

from handlers.moderator._helpers import edit_or_send_tracked
from tests.helpers import FakeState, make_bot, make_sent_message

WARNING = "Не удалось обновить management message: %s"


def _bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=None, message=message)  # type: ignore[arg-type]


async def test_edits_tracked_message_and_keeps_id() -> None:
    bot = make_bot()
    state = FakeState({"management_message_id": 42})
    reply_markup = object()

    message_id = await edit_or_send_tracked(
        bot,
        77,
        state,
        "text",
        reply_markup,
        state_key="management_message_id",
        warning=WARNING,
    )

    assert message_id == 42
    assert state.data["management_message_id"] == 42
    bot.edit_message_text.assert_awaited_once_with(
        "text",
        chat_id=77,
        message_id=42,
        parse_mode="HTML",
        reply_markup=reply_markup,
    )
    bot.send_message.assert_not_awaited()


async def test_explicit_message_id_wins_over_state() -> None:
    bot = make_bot()
    state = FakeState({"wizard_message_id": 42})

    message_id = await edit_or_send_tracked(
        bot,
        77,
        state,
        "text",
        None,
        state_key="wizard_message_id",
        message_id=55,
        warning=WARNING,
    )

    assert message_id == 55
    assert state.data["wizard_message_id"] == 55
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 55


async def test_sends_new_message_when_no_target_is_tracked() -> None:
    bot = make_bot()
    bot.send_message.return_value = make_sent_message(99, chat_id=77)
    state = FakeState()

    message_id = await edit_or_send_tracked(
        bot,
        77,
        state,
        "text",
        None,
        state_key="wizard_message_id",
        warning=WARNING,
    )

    assert message_id == 99
    assert state.data["wizard_message_id"] == 99
    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_awaited_once_with(77, "text", parse_mode="HTML", reply_markup=None)


async def test_not_modified_keeps_existing_message() -> None:
    bot = make_bot()
    bot.edit_message_text.side_effect = _bad_request("Bad Request: message is not modified")
    state = FakeState({"wizard_message_id": 55})

    message_id = await edit_or_send_tracked(
        bot,
        77,
        state,
        "text",
        None,
        state_key="wizard_message_id",
        warning=WARNING,
    )

    assert message_id == 55
    assert state.data["wizard_message_id"] == 55
    bot.send_message.assert_not_awaited()


async def test_missing_message_falls_back_to_send() -> None:
    bot = make_bot()
    bot.edit_message_text.side_effect = _bad_request("Bad Request: message to edit not found")
    bot.send_message.return_value = make_sent_message(99, chat_id=77)
    state = FakeState({"wizard_message_id": 55})

    message_id = await edit_or_send_tracked(
        bot,
        77,
        state,
        "text",
        None,
        state_key="wizard_message_id",
        warning=WARNING,
    )

    assert message_id == 99
    assert state.data["wizard_message_id"] == 99
    bot.send_message.assert_awaited_once()


async def test_other_bad_request_logs_warning_and_sends(caplog) -> None:
    bot = make_bot()
    error = _bad_request("Bad Request: chat not found")
    bot.edit_message_text.side_effect = error
    bot.send_message.return_value = make_sent_message(99, chat_id=77)
    state = FakeState({"management_message_id": 42})

    with caplog.at_level("WARNING"):
        message_id = await edit_or_send_tracked(
            bot,
            77,
            state,
            "text",
            None,
            state_key="management_message_id",
            warning=WARNING,
        )

    assert message_id == 99
    assert state.data["management_message_id"] == 99
    bot.send_message.assert_awaited_once()
    assert WARNING % error in caplog.text
