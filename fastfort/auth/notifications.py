"""Notifications: what the application wants a particular person to know.

An export that finished, an order flagged for review, a sign-in from a new
place. The admin had messages -- the banner after a save -- but those belong to
the request that caused them. A notification outlives it: it waits behind the
bell until the person it is for has seen it.

Turned on the way every FastFort feature that needs a table is::

    class Notification(NotificationMixin, Base):
        __tablename__ = "admin_notification"


    fort.enable_notifications(Notification)

and sent from anywhere in the application -- a background job, a webhook, a
`ModelAdmin` action::

    await fort.notify(user, "Export ready", url="/admin/exports/42", level="success")

## Cost

The bell is on every page, so its query is on every page: one list of the
newest unread rows, whose total is the number on the badge. It runs only when
notifications are enabled and only for a page, never for a form post or a
JSON endpoint. Nothing polls: the count is as fresh as the page.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from fastfort.core.exceptions import ConfigurationError
from fastfort.core.registry import default_model_key
from fastfort.spec import Filter, FilterOperator, ListQuery, SortSpec

__all__ = ["Inbox", "Level", "Note", "Notifications"]

Level = Literal["info", "success", "warning", "error"]

REQUIRED_FIELDS = ("user_key", "title", "body", "url", "level", "read_at")

#: How many the bell's panel shows. The page shows the rest.
RECENT = 6

#: The page's length. An inbox past this is history, and history has a list
#: view of its own if the project registers the model.
PAGE = 50

#: A title longer than the column is cut rather than refused: the sender is
#: usually a background job, and a job that crashes on a long product name
#: loses the notification and whatever it was doing.
TITLE_LENGTH = 200


@dataclass(frozen=True, slots=True)
class Note:
    """One notification, read out of its row while the row was still live."""

    id: str
    title: str
    body: str
    url: str
    level: str
    created_at: dt.datetime | None
    read: bool


@dataclass(frozen=True, slots=True)
class Inbox:
    """What the bell needs: the unread count and the newest few."""

    unread: int
    recent: tuple[Note, ...]


class Notifications:
    """Send, list and mark notifications against the project's own table."""

    def __init__(self, fort: Any, model: type[Any]) -> None:
        self.fort = fort
        self.model = model
        self.key = default_model_key(model)

    def check(self) -> None:
        """Fail at start-up, naming the column, if the model cannot hold one."""
        spec = self.fort.backend.introspect(self.model, key=self.key)
        available = {field.name for field in spec}
        missing = [name for name in REQUIRED_FIELDS if name not in available]
        if missing:
            raise ConfigurationError(
                f"{self.model.__name__} cannot hold notifications: it has no "
                f"{', '.join(missing)} column.",
                hint=(
                    "Inherit fastfort.orm.sqlalchemy.NotificationMixin, which declares all of them."
                ),
            )

    # -- sending ------------------------------------------------------------

    async def send(
        self,
        to: Any,
        title: str,
        *,
        body: str = "",
        url: str = "",
        level: Level = "info",
    ) -> int:
        """Notify one account or several. Returns how many rows were written.

        `to` is a user object, a primary key, or an iterable of either. One
        transaction for all of them: a message to a team arrives for all of it
        or for none of it.
        """
        if level not in ("info", "success", "warning", "error"):
            raise ValueError(f"level must be info, success, warning or error, not {level!r}")
        keys = list(dict.fromkeys(self._keys(to)))
        if not keys:
            return 0
        now = dt.datetime.now(dt.UTC)
        async with self.fort.backend.unit_of_work() as uow:
            adapter = self.fort.backend.adapter(self.model, uow, key=self.key)
            for user_key in keys:
                await adapter.create(
                    {
                        "user_key": user_key,
                        "title": title[:TITLE_LENGTH],
                        "body": body,
                        "url": url,
                        "level": level,
                        "created_at": now,
                        "read_at": None,
                    }
                )
            await uow.commit()
        return len(keys)

    # -- reading ------------------------------------------------------------

    async def inbox(self, user: Any) -> Inbox:
        """The bell: unread count and the newest unread. One list query."""
        user_key = self.user_key(user)
        if not user_key:
            return Inbox(0, ())
        async with self.fort.backend.unit_of_work() as uow:
            adapter = self.fort.backend.adapter(self.model, uow, key=self.key)
            page = await adapter.list(self._query(user_key, unread=True, size=RECENT))
            return Inbox(page.total, tuple(self._note(adapter, row) for row in page.items))

    async def page_for(self, user: Any) -> tuple[Note, ...]:
        """The newest `PAGE` notifications, read and unread, newest first."""
        user_key = self.user_key(user)
        if not user_key:
            return ()
        async with self.fort.backend.unit_of_work() as uow:
            adapter = self.fort.backend.adapter(self.model, uow, key=self.key)
            page = await adapter.list(self._query(user_key, unread=False, size=PAGE))
            return tuple(self._note(adapter, row) for row in page.items)

    # -- marking ------------------------------------------------------------

    async def open(self, user: Any, note_id: str) -> str | None:
        """Mark one read and return where it points, or `None` if it is not theirs.

        Not theirs and not there are the same answer, so the caller can make
        both a 404 -- a 403 would confirm somebody else's notification exists.
        """
        user_key = self.user_key(user)
        if not user_key:
            return None
        async with self.fort.backend.unit_of_work() as uow:
            adapter = self.fort.backend.adapter(self.model, uow, key=self.key)
            page = await adapter.list(
                ListQuery(
                    filters=(
                        Filter("user_key", FilterOperator.EXACT, user_key),
                        Filter(adapter.spec.primary_key[0], FilterOperator.EXACT, note_id),
                    ),
                    page_size=1,
                )
            )
            if not page.items:
                return None
            row = page.items[0]
            url = str(row.url or "")
            if row.read_at is None:
                await adapter.update(row, {"read_at": dt.datetime.now(dt.UTC)})
            await uow.commit()
            return url

    async def mark_all_read(self, user: Any) -> int:
        """Clear the bell. Returns how many were unread."""
        user_key = self.user_key(user)
        if not user_key:
            return 0
        async with self.fort.backend.unit_of_work() as uow:
            adapter = self.fort.backend.adapter(self.model, uow, key=self.key)
            changed: int = await adapter.bulk_update(
                ListQuery(
                    filters=(
                        Filter("user_key", FilterOperator.EXACT, user_key),
                        Filter("read_at", FilterOperator.ISNULL, "true"),
                    )
                ),
                {"read_at": dt.datetime.now(dt.UTC)},
            )
            await uow.commit()
            return changed

    # -- internals ----------------------------------------------------------

    def user_key(self, user: Any) -> str:
        """An account's primary key as text; a string or number passes through."""
        if user is None:
            return ""
        if isinstance(user, (str, int)):
            return str(user)
        config = self.fort.user_config
        spec = self.fort.backend.introspect(config.model, key=default_model_key(config.model))
        return "~".join(str(getattr(user, name, "")) for name in spec.primary_key)

    def _keys(self, to: Any) -> Iterable[str]:
        many = isinstance(to, Iterable) and not isinstance(to, (str, bytes))
        for one in to if many else (to,):
            key = self.user_key(one)
            if key:
                yield key

    def _query(self, user_key: str, *, unread: bool, size: int) -> ListQuery:
        filters = [Filter("user_key", FilterOperator.EXACT, user_key)]
        if unread:
            filters.append(Filter("read_at", FilterOperator.ISNULL, "true"))
        return ListQuery(
            filters=tuple(filters),
            ordering=(SortSpec("created_at", descending=True),),
            page_size=size,
        )

    @staticmethod
    def _note(adapter: Any, row: Any) -> Note:
        # Every attribute read here, inside the unit of work: past it the row
        # is detached and an expired attribute is a crash, not a value.
        return Note(
            id="~".join(str(part) for part in adapter.primary_key_of(row)),
            title=str(row.title or ""),
            body=str(row.body or ""),
            url=str(row.url or ""),
            level=str(row.level or "info"),
            created_at=getattr(row, "created_at", None),
            read=row.read_at is not None,
        )
