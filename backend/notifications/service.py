# Push notification service layer.
# send_push() — sends a single push via Expo's push API.
# send_daily_checkin() — scheduler entry point for the daily task-state notification.

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy.orm import Session

from brain import tools
from brain.state_detection import as_utc
from models import DeviceToken, Task

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"

logger = logging.getLogger(__name__)


def buttons_enabled(user_id: str) -> bool:
    """The rollout switch for the data-only push (env CHECKIN_BUTTONS): unset = off, "all" = everyone whose app
    draws buttons, or a comma-separated list of user ids (to test on one phone first). A phone whose app can't draw
    the push would show nothing, so this stays off until it's been seen working on real phones."""
    value = os.getenv("CHECKIN_BUTTONS", "").strip()
    return value == "all" or user_id in {v.strip() for v in value.split(",") if v.strip()}


def push_payload(
    row: DeviceToken, title: str, body: str, data: dict[str, Any] | None, category_id: str | None,
    force_buttons: bool = False,
) -> dict[str, Any]:
    """
    The Expo push request for one device.

    Android leaves the buttons off a push with a title and text when the app is in the background or closed
    (expo/expo #31503, INTERVIEW_NOTES 4.29). So a device whose app draws check-ins itself (draws_buttons) gets a
    data-only push, and the app draws it with its buttons. Its own key names on purpose: a `title` or `message`
    inside `data` would make Expo show its own notification, without buttons. Older app versions get the
    plain push: still a check-in, just without buttons.
    """
    if row.draws_buttons and (force_buttons or buttons_enabled(row.user_id)):
        return {
            "to": row.expo_push_token,
            "data": {**(data or {}), "buddy_title": title, "buddy_body": body,
                     **({"buddy_category": category_id} if category_id else {})},
            "priority": "high",  # wakes the phone so the app can draw it now
        }
    payload = {
        "to": row.expo_push_token,
        "title": title,
        "body": body,
        "data": data or {},
        "channelId": "buddy-checkin",  # Android notification channel.
        "priority": "high",            # Bypasses Doze mode on Android.
    }
    if category_id:
        payload["categoryId"] = category_id  # matches a category the app registered (no buttons on Android, though)
    return payload


async def send_push(
    db: Session,
    user_id: str,
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
    category_id: str | None = None,
    force_buttons: bool = False,
) -> dict | None:
    # Look up the user's registered Expo push token.
    row = db.query(DeviceToken).filter(DeviceToken.user_id == user_id).first()
    if not row:
        logger.warning("send_push: no token for user_id=%s", user_id)
        return None

    payload = push_payload(row, title, body, data, category_id, force_buttons)

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            EXPO_PUSH_URL,
            json=payload,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=10.0,
        )
        resp.raise_for_status()
        result = resp.json()

    ticket = result.get("data", {})

    # Log DeviceNotRegistered errors so dead tokens can be pruned later.
    if ticket.get("status") == "error":
        details = ticket.get("details", {})
        if details.get("error") == "DeviceNotRegistered":
            logger.error(
                "DeviceNotRegistered for user_id=%s token=%s — mark for pruning",
                user_id,
                row.expo_push_token,
            )
    return ticket


TITLE_IN_BODY = 60  # characters of the task title shown in a check-in
DUE_SOON = timedelta(hours=24)

# The developer's wording (approved 2026-11-08; the draft notes are local only). Each line asks where they are,
# because the buttons (Not yet / On it / Done!) answer that. Only true things: "due soon" means due within a
# day, and nothing ever counts days or ignored check-ins (no guilt). {task} is the quoted task title.
CHECKIN_LINES: dict[str, tuple[str, list[str]]] = {
    "past_due": ("Hey! 🌟", [
        "{task} went past its date. Where are you at with it?",
        "Checking in on {task}. It's past its date, how's it looking?",
    ]),
    "due_soon": ("Heads up 🌟", [
        "{task} is due soon. How's it going?",
        "{task} is coming up! Where are you at with it?",
    ]),
    "waiting": ("Hey! 🌟", [
        "{task} has been waiting a bit. How's it going?",
        "Checking in on {task}! Where are you at?",
        "How's {task} coming along?",
    ]),
}


def quoted_title(title: str | None) -> str | None:
    """The task title in curly quotes, cut to fit a notification; None if there's no title.
    Titles leave our server via Expo's and Google's push services (developer OK, 2026-11-04)."""
    title = " ".join((title or "").split())
    if not title:
        return None
    if len(title) > TITLE_IN_BODY:
        title = title[:TITLE_IN_BODY - 1].rstrip() + "…"
    return f"“{title}”"


def checkin_situation(task: Task, now: datetime) -> str:
    due = as_utc(task.due_date)
    if due is not None and due < now:
        return "past_due"
    if due is not None and due <= now + DUE_SOON:
        return "due_soon"
    return "waiting"


# With their name (onboarding), the title greets them by it: "Hey Nithya! 🌟".
NAMED_TITLES = {"past_due": "Hey {name}! 🌟", "due_soon": "Heads up, {name} 🌟", "waiting": "Hey {name}! 🌟"}


def checkin_message(task: Task | None, now: datetime, person: str | None = None) -> tuple[str, str]:
    """Title and body of the daily check-in. It names the task: a check-in that doesn't say which task gets
    ignored (and Echo counts it as ignored). Variants take turns by day, so the line changes day to day.
    `person` is their name, if they gave one: only its first word goes in the title, to keep it short."""
    first = tools.short_name(person)
    name = quoted_title(task.title if task else None)
    if task is None or name is None:
        return (f"Hey {first}! 🌟" if first else "Hey! 🌟"), "How's your task going today?"
    situation = checkin_situation(task, now)
    title, bodies = CHECKIN_LINES[situation]
    if first:
        title = NAMED_TITLES[situation].format(name=first)
    return title, bodies[now.date().toordinal() % len(bodies)].format(task=name)


async def send_daily_checkin(
    db: Session, user_id: str, task_id: int, now: datetime | None = None, force_buttons: bool = False,
) -> dict | None:
    """
    Scheduler entry point. Sends the initial task-state check-in notification.
    """
    task = db.query(Task).filter(Task.id == task_id, Task.user_id == user_id).first()
    title, body = checkin_message(task, now or datetime.now(timezone.utc), tools.get_name(db, user_id))
    return await send_push(
        db=db,
        user_id=user_id,
        title=title,
        body=body,
        data={
            "stage": "task_state",
            "task_id": task_id,
            # Labels mirror the app's registered category (src/lib/checkin-categories.ts), which draws them.
            "actions": [
                {"label": "Not yet", "value": "not_started"},
                {"label": "On it", "value": "in_progress"},
                {"label": "Done!", "value": "done"},
            ],
        },
        category_id="task_state",
        force_buttons=force_buttons,
    )
