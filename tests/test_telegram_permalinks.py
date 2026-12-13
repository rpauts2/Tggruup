"""Telegram publication evidence must include a Bot API-backed permalink."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tgfarm import s7_publish


PUBLIC_CHAT_ID = -1001234567890
MESSAGE_ID = 321


def _message(*, chat_id=PUBLIC_CHAT_ID, chat_type="channel", username=None):
    return SimpleNamespace(
        message_id=MESSAGE_ID,
        chat=SimpleNamespace(id=chat_id, type=chat_type, username=username),
    )


@pytest.mark.parametrize(
    ("chat_type", "username", "expected"),
    [
        ("channel", "news_channel", f"https://t.me/news_channel/{MESSAGE_ID}"),
        ("supergroup", None, f"https://t.me/c/1234567890/{MESSAGE_ID}"),
    ],
)
def test_permalink_comes_from_the_returned_bot_api_message(chat_type, username, expected):
    receipt = s7_publish._telegram_publish_receipt(
        _message(chat_type=chat_type, username=username), PUBLIC_CHAT_ID
    )

    assert receipt.message_id == MESSAGE_ID
    assert receipt.chat_id == PUBLIC_CHAT_ID
    assert receipt.url == expected


@pytest.mark.parametrize(
    "message",
    [
        _message(chat_type="group"),
        _message(chat_id=-1001234567891),
        SimpleNamespace(message_id=MESSAGE_ID, chat=None),
        SimpleNamespace(message_id=MESSAGE_ID),
    ],
    ids=["basic-group", "wrong-chat", "missing-chat", "missing-chat-field"],
)
def test_unverifiable_message_chat_never_gets_a_permalink(message):
    receipt = s7_publish._telegram_publish_receipt(message, PUBLIC_CHAT_ID)

    assert receipt.message_id == MESSAGE_ID
    assert receipt.url is None


def test_unknown_chat_id_or_username_cannot_be_interpolated_into_a_link():
    invalid_id = s7_publish._telegram_publish_receipt(
        _message(chat_id=-42, chat_type="channel"), -42
    )
    invalid_username = s7_publish._telegram_publish_receipt(
        _message(username="bad/name"), PUBLIC_CHAT_ID
    )

    assert invalid_id.url is None
    assert invalid_username.url is None


def test_media_group_receipt_uses_the_primary_message_only():
    following_message = SimpleNamespace(
        message_id=MESSAGE_ID + 1,
        chat=SimpleNamespace(id=PUBLIC_CHAT_ID, type="channel", username="news_channel"),
    )
    receipt = s7_publish._telegram_publish_receipt(
        [_message(username="news_channel"), following_message], PUBLIC_CHAT_ID
    )

    assert receipt.message_id == MESSAGE_ID
    assert receipt.url == f"https://t.me/news_channel/{MESSAGE_ID}"


@pytest.mark.parametrize(
    "url",
    [
        f"https://t.me/news_channel/{MESSAGE_ID + 1}",
        f"https://t.me//news_channel/{MESSAGE_ID}",
        f"https://t.me/c/1234567890/{MESSAGE_ID}/extra",
        f"http://t.me/news_channel/{MESSAGE_ID}",
        f"https://t.me.evil.example/news_channel/{MESSAGE_ID}",
        f"https://t.me/news_channel/{MESSAGE_ID}?start=elsewhere",
    ],
)
def test_permalink_validator_rejects_urls_not_exactly_bound_to_the_message(url):
    assert s7_publish._verified_telegram_permalink(url, MESSAGE_ID) is None
