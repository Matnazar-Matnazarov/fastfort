"""The parts of `Notifications` that are about addressing, with no database.

Who a notification goes to is decided before anything is written, so getting
it wrong is silent: a message to the wrong key is a row nobody ever sees.
"""

from __future__ import annotations

from typing import Any

import pytest

from fastfort.auth.notifications import Notifications


class _NoFort:
    """Addressing by key must not touch the fort at all."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"touched fort.{name}")


def service() -> Notifications:
    notifications = Notifications.__new__(Notifications)
    notifications.fort = _NoFort()
    return notifications


def test_a_primary_key_is_its_own_address() -> None:
    assert service().user_key(7) == "7"
    assert service().user_key("a~b") == "a~b"


def test_nobody_is_no_address() -> None:
    assert service().user_key(None) == ""


def test_several_recipients_are_each_addressed_once() -> None:
    assert list(dict.fromkeys(service()._keys([1, "1", 2, None]))) == ["1", "2"]


def test_a_string_is_one_recipient_not_its_characters() -> None:
    assert list(service()._keys("42")) == ["42"]


async def test_an_unknown_level_is_refused_before_anything_is_written() -> None:
    with pytest.raises(ValueError, match="info, success, warning or error"):
        await service().send(1, "Odd", level="loud")  # type: ignore[arg-type]
