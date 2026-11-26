from __future__ import annotations

from string import Formatter

import core.messages as msg
from core.config import config


def _fields(template: str) -> set[str]:
    return {f for _, f, _, _ in Formatter().parse(template) if f}


def test_media_too_many_items_renders_numbers() -> None:
    text = msg.MEDIA_TOO_MANY_ITEMS.format(limit=10, current=9, adding=2)
    assert "10" in text
    assert "9" in text
    assert "2" in text


def test_media_too_many_items_placeholders() -> None:
    assert _fields(msg.MEDIA_TOO_MANY_ITEMS) == {"limit", "current", "adding"}


def test_detached_description_keys_have_no_placeholders() -> None:
    for name in ("TOPIC_CARD_DESCRIPTION_DETACHED", "CONFIRM_DESCRIPTION_DETACHED"):
        template = getattr(msg, name)
        assert isinstance(template, str)
        assert template.strip()
        assert _fields(template) == set()
        assert template.format() == template


def test_new_keys_are_in_defaults_and_exported() -> None:
    merged = msg._load(config.messages_path)
    for name in (
        "MEDIA_TOO_MANY_ITEMS",
        "TOPIC_CARD_DESCRIPTION_DETACHED",
        "CONFIRM_DESCRIPTION_DETACHED",
    ):
        assert name in msg._DEFAULTS
        assert getattr(msg, name) == merged[name]
