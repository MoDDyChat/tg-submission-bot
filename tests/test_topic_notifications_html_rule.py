"""HTML rule of topic notifications: HTML input is inserted as-is.

The ``reason``/``text`` argument of the three notification functions below is
already HTML (``utils.html_entities.get_html_text``), so it must reach the
message without an extra ``html.escape`` — otherwise ``<b>x</b>`` becomes
visible ``&lt;b&gt;x&lt;/b&gt;`` and ``a &lt; b`` becomes ``a &amp;lt; b``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from db.models import UserTopic
from services import topic_notifications
from tests.helpers import make_bot, make_submission, make_user


def _make_topic(user_id: int = 1, topic_id: int = 42) -> UserTopic:
    topic = UserTopic()
    topic.user_id = user_id
    topic.topic_id = topic_id
    topic.current_status_key = "pending"
    return topic


async def test_notify_rejected_keeps_reason_html() -> None:
    bot = make_bot()
    sub = make_submission(sub_id=4)
    mod = make_user(username="judge")

    with patch.object(
        topic_notifications, "get_user_topic", AsyncMock(return_value=_make_topic(topic_id=9))
    ):
        await topic_notifications.notify_rejected(
            bot, AsyncMock(), sub, mod, reason="<b>NSFW</b>", silent=False
        )

    text = bot.send_message.call_args.kwargs["text"]
    assert "<b>NSFW</b>" in text
    assert "&lt;b&gt;" not in text


async def test_notify_rejected_does_not_double_escape() -> None:
    bot = make_bot()
    sub = make_submission(sub_id=4)
    mod = make_user(username="judge")

    with patch.object(
        topic_notifications, "get_user_topic", AsyncMock(return_value=_make_topic(topic_id=9))
    ):
        await topic_notifications.notify_rejected(
            bot, AsyncMock(), sub, mod, reason="a &lt; b", silent=False
        )

    text = bot.send_message.call_args.kwargs["text"]
    assert "a &lt; b" in text
    assert "&amp;lt;" not in text


async def test_notify_contact_from_viewer_keeps_text_html() -> None:
    bot = make_bot()
    sub = make_submission(sub_id=2)

    with patch.object(
        topic_notifications, "get_user_topic", AsyncMock(return_value=_make_topic(topic_id=4))
    ):
        await topic_notifications.notify_contact_from_viewer(
            bot, AsyncMock(), sub, text="<b>hi</b>"
        )

    text = bot.send_message.call_args.kwargs["text"]
    assert "<b>hi</b>" in text
    assert "&lt;" not in text


async def test_notify_direct_from_viewer_keeps_text_html() -> None:
    bot = make_bot()
    user = make_user(user_id=1)

    with patch.object(
        topic_notifications, "get_user_topic", AsyncMock(return_value=_make_topic(topic_id=7))
    ):
        await topic_notifications.notify_direct_from_viewer(bot, AsyncMock(), user, text="<i>x</i>")

    text = bot.send_message.call_args.kwargs["text"]
    assert "<i>x</i>" in text
    assert "&lt;i&gt;" not in text
