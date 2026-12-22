import logging
import datetime
import re
from typing import Dict, Any, Optional
from src.tools.base import BaseTool
from src.memory import memory_manager

logger = logging.getLogger("blaine.tools.reminders")

UTC = datetime.timezone.utc

LOCAL_TIME_DESCRIPTION = (
    "When it should fire, as a clock time in the USER'S LOCAL time: 'YYYY-MM-DD HH:MM' "
    "(e.g. '9am tomorrow' -> tomorrow's date + ' 09:00'). Do NOT convert to UTC: Blaine converts "
    "using the user's saved timezone. Preferred for any clock time or date."
)


def _user_tz(user_id: int):
    res = memory_manager.get_user_timezone(user_id)
    if res and isinstance(res, tuple) and len(res) == 2:
        return res
    return UTC, "UTC"


def _parse_naive(value: Any) -> Optional[datetime.datetime]:
    """Parses 'YYYY-MM-DD HH:MM[:SS]' (a 'T', a trailing 'Z' or an offset are tolerated and dropped)."""
    try:
        clean = str(value).strip().replace("T", " ").replace("Z", "")
        if "+" in clean:
            clean = clean.split("+")[0].strip()
        return datetime.datetime.fromisoformat(clean).replace(tzinfo=None, microsecond=0)
    except (ValueError, TypeError):
        return None


def local_to_utc(user_id: int, local_value: Any) -> Optional[datetime.datetime]:
    """Interprets a naive date-time in the user's own timezone (handling daylight saving) and returns UTC."""
    naive = _parse_naive(local_value)
    if naive is None:
        return None
    tz, _ = _user_tz(user_id)
    return naive.replace(tzinfo=tz).astimezone(UTC)


_FILLER = {"reminder", "reminders", "the", "my", "a", "an", "to", "about", "for", "of", "that", "this", "one", "please", "me"}


def find_reminder(user_id: int, reminder_id: Optional[int] = None, reminder_text: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Finds one active reminder by ID, else by description. Models describe reminders loosely
    ("the dentist reminder" for "Dentist appointment"), so after an exact substring match this
    matches on the meaningful words, and returns nothing when two reminders match equally well.
    """
    active = memory_manager.get_active_reminders(user_id)
    if reminder_id is not None:
        for r in active:
            if r["id"] == reminder_id:
                return r
    if not reminder_text:
        return None
    needle = reminder_text.strip().lower()
    exact = [r for r in active if needle in r["reminder_text"].lower()]
    if len(exact) == 1:
        return exact[0]
    words = [w for w in re.findall(r"[a-z0-9']+", needle) if w not in _FILLER]
    if not words:
        return None
    scored = sorted(
        ((sum(w in r["reminder_text"].lower() for w in words), r) for r in active),
        key=lambda pair: pair[0], reverse=True,
    )
    if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return None


def which_reminder_error(user_id: int, action: str) -> Dict[str, Any]:
    """Tells the model which reminders exist so it can call again with an ID, rather than guessing."""
    active = memory_manager.get_active_reminders(user_id)
    if not active:
        return {"status": "SUCCESS", "message": "The user has no active reminders."}
    listing = "; ".join(f"[{r['id']}] '{r['reminder_text']}' due {r['trigger_at']} UTC" for r in active)
    return {
        "status": "ERROR",
        "message": f"Which reminder should I {action}? Active reminders: {listing}. "
                   f"Call this tool again with reminder_id set to the matching ID.",
    }


def describe_time(user_id: int, trigger_utc: datetime.datetime) -> str:
    """'2026-12-23 14:00 UTC (09:00 America/New_York, Wed 23 Dec)' so the model can read back the result."""
    tz, tz_name = _user_tz(user_id)
    text = trigger_utc.strftime("%Y-%m-%d %H:%M UTC")
    if tz_name != "UTC":
        local = trigger_utc.astimezone(tz)
        text += f" ({local.strftime('%H:%M')} {tz_name}, {local.strftime('%a %d %b')})"
    return text

class ScheduleReminderTool(BaseTool):
    @property
    def name(self) -> str:
        return "schedule_reminder"

    @property
    def description(self) -> str:
        return "Schedules a reminder for a user that will trigger a Telegram notification after a specified duration in minutes."

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "integer",
                    "description": "Telegram user ID."
                },
                "reminder_text": {
                    "type": "string",
                    "description": "The text of the reminder (e.g. 'Check the oven', 'Call Mom')."
                },
                "duration_minutes": {
                    "type": "number",
                    "description": "Use for relative times: minutes from now (e.g. 45 for 'in 45 minutes', 120 for 'in 2 hours')."
                },
                "local_time": {
                    "type": "string",
                    "description": LOCAL_TIME_DESCRIPTION
                },
                "target_time_iso": {
                    "type": "string",
                    "description": "Legacy: UTC 'YYYY-MM-DD HH:MM:SS'. Use local_time instead."
                }
            },
            "required": ["user_id", "reminder_text"]
        }

    async def execute(self, **kwargs) -> Dict[str, Any]:
        user_id = kwargs.get("user_id", 0)
        chat_id = kwargs.get("chat_id", user_id)
        reminder_text = kwargs.get("reminder_text", "")
        local_time = kwargs.get("local_time")
        target_time_iso = kwargs.get("target_time_iso")
        duration = kwargs.get("duration_minutes")

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        trigger_utc = None

        if local_time:
            trigger_utc = local_to_utc(user_id, local_time)
            if trigger_utc is None:
                return {"status": "ERROR", "message": f"Couldn't read local_time '{local_time}'. Use 'YYYY-MM-DD HH:MM'."}

        if not trigger_utc and target_time_iso:
            try:
                clean_str = str(target_time_iso).strip().replace("T", " ").replace("Z", "")
                if "+" in clean_str:
                    clean_str = clean_str.split("+")[0].strip()
                dt_naive = datetime.datetime.fromisoformat(clean_str)
                trigger_utc = dt_naive.replace(tzinfo=datetime.timezone.utc)
            except Exception as e:
                logger.warning(f"Failed to parse target_time_iso '{target_time_iso}': {e}")

        if not trigger_utc and duration is not None:
            try:
                dur = float(duration)
                trigger_utc = now_utc + datetime.timedelta(minutes=dur)
            except ValueError:
                pass

        if not trigger_utc:
            # Fallback default to 5 minutes if unparsable
            trigger_utc = now_utc + datetime.timedelta(minutes=5)

        # If computed target time is in the past, adjust to next day
        if trigger_utc <= now_utc:
            trigger_utc += datetime.timedelta(days=1)

        trigger_iso = trigger_utc.strftime("%Y-%m-%d %H:%M:%S")
        duration_mins = max(1, int((trigger_utc - now_utc).total_seconds() / 60.0))

        reminder_id = memory_manager.add_reminder(user_id, chat_id, reminder_text, trigger_iso)
        if not reminder_id:
            logger.info(f"Reminder '{reminder_text}' is already active. Skipping duplicate creation.")
            return {
                "status": "SUCCESS",
                "message": f"Reminder for '{reminder_text}' is already active.",
                "is_duplicate": True
            }

        logger.info(f"Scheduled reminder [{reminder_id}] for user {user_id} at UTC {trigger_iso}: '{reminder_text}'")

        display_time = describe_time(user_id, trigger_utc)

        return {
            "status": "SUCCESS",
            "message": f"Reminder scheduled for {display_time} (in {duration_mins} min): '{reminder_text}'",
            "reminder_id": reminder_id,
            "is_duplicate": False
        }


class CancelReminderTool(BaseTool):
    @property
    def name(self) -> str:
        return "cancel_reminder"

    @property
    def description(self) -> str:
        return "Cancels an active pending reminder for a user by reminder ID or matching text."

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "integer",
                    "description": "Telegram user ID."
                },
                "reminder_id": {
                    "type": "integer",
                    "description": "Optional specific ID of the reminder to cancel."
                },
                "reminder_text": {
                    "type": "string",
                    "description": "Optional text or snippet of the reminder to cancel if ID is unknown."
                }
            },
            "required": ["user_id"]
        }

    async def execute(self, **kwargs) -> Dict[str, Any]:
        user_id = kwargs.get("user_id", 0)
        reminder_id = kwargs.get("reminder_id")
        reminder_text = kwargs.get("reminder_text")

        if reminder_id is not None:
            try:
                reminder_id = int(reminder_id)
            except ValueError:
                reminder_id = None

        if reminder_id is None and not (reminder_text or "").strip():
            return which_reminder_error(user_id, "cancel")

        cancelled = memory_manager.cancel_reminder(user_id, reminder_id, reminder_text)
        if not cancelled and reminder_text:
            # The exact-phrase match missed; try matching on the meaningful words instead.
            match = find_reminder(user_id, None, reminder_text)
            if match:
                cancelled = memory_manager.cancel_reminder(user_id, match["id"], None)
        if not cancelled:
            target_str = f"ID {reminder_id}" if reminder_id else f"'{reminder_text}'" if reminder_text else "specified filter"
            return {
                "status": "SUCCESS",
                "message": f"No active pending reminder found matching {target_str}."
            }

        if len(cancelled) == 1:
            msg = f"Cancelled reminder [{cancelled[0]['id']}]: '{cancelled[0]['reminder_text']}'."
        else:
            items_str = ", ".join([f"[{r['id']}] '{r['reminder_text']}'" for r in cancelled])
            msg = f"Cancelled {len(cancelled)} reminders: {items_str}."

        logger.info(f"Cancelled reminder(s) for user {user_id}: {msg}")
        return {
            "status": "SUCCESS",
            "message": msg,
            "cancelled": cancelled
        }


class ListRemindersTool(BaseTool):
    @property
    def name(self) -> str:
        return "list_reminders"

    @property
    def description(self) -> str:
        return "Lists all active pending reminders for the user."

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "integer",
                    "description": "Telegram user ID."
                }
            },
            "required": ["user_id"]
        }

    async def execute(self, **kwargs) -> Dict[str, Any]:
        user_id = kwargs.get("user_id", 0)
        reminders = memory_manager.get_active_reminders(user_id)
        if not reminders:
            return {
                "status": "SUCCESS",
                "message": "You have no active pending reminders.",
                "reminders": []
            }

        lines = ["<b>Your active reminders:</b>"]
        user_tz_res = memory_manager.get_user_timezone(user_id)
        for r in reminders:
            due_str = f"{r['trigger_at']} UTC"
            if user_tz_res and isinstance(user_tz_res, tuple) and len(user_tz_res) == 2:
                try:
                    dt_naive = datetime.datetime.fromisoformat(r['trigger_at'])
                    dt_utc = dt_naive.replace(tzinfo=datetime.timezone.utc)
                    dt_local = dt_utc.astimezone(user_tz_res[0])
                    due_str += f" ({dt_local.strftime('%H:%M')} {user_tz_res[1]})"
                except Exception:
                    pass
            lines.append(f"• <b>[{r['id']}]</b> {r['reminder_text']} (due at {due_str})")

        return {
            "status": "SUCCESS",
            "message": "\n".join(lines),
            "reminders": reminders
        }


class AmendReminderTool(BaseTool):
    @property
    def name(self) -> str:
        return "amend_reminder"

    @property
    def description(self) -> str:
        return "Amends/modifies an existing active pending reminder's text, trigger duration/time, or both."

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "integer",
                    "description": "Telegram user ID."
                },
                "reminder_id": {
                    "type": "integer",
                    "description": "Optional specific ID of the reminder to amend."
                },
                "reminder_text": {
                    "type": "string",
                    "description": "Optional current text of the reminder to locate if ID is not provided."
                },
                "new_reminder_text": {
                    "type": "string",
                    "description": "Optional new text for the reminder."
                },
                "shift_minutes": {
                    "type": "number",
                    "description": "Move the reminder relative to its CURRENT time: positive = later, negative = earlier (e.g. 60 for 'push it back an hour', -30 for 'half an hour earlier'). Blaine does the arithmetic."
                },
                "new_local_time": {
                    "type": "string",
                    "description": "New time as a clock time in the USER'S LOCAL time: 'YYYY-MM-DD HH:MM'. Do NOT convert to UTC."
                },
                "new_duration_minutes": {
                    "type": "number",
                    "description": "New time as minutes from NOW (e.g. 20 for 'remind me in 20 minutes instead')."
                },
                "new_target_time_iso": {
                    "type": "string",
                    "description": "Legacy: new UTC time 'YYYY-MM-DD HH:MM:SS'. Use new_local_time or shift_minutes instead."
                }
            },
            "required": ["user_id"]
        }

    async def execute(self, **kwargs) -> Dict[str, Any]:
        user_id = kwargs.get("user_id", 0)
        reminder_id = kwargs.get("reminder_id")
        reminder_text = kwargs.get("reminder_text")
        new_reminder_text = kwargs.get("new_reminder_text")
        new_target_time_iso = kwargs.get("new_target_time_iso")
        new_duration_minutes = kwargs.get("new_duration_minutes")
        new_local_time = kwargs.get("new_local_time")
        shift_minutes = kwargs.get("shift_minutes")

        if reminder_id is not None:
            try:
                reminder_id = int(reminder_id)
            except ValueError:
                reminder_id = None

        new_trigger_iso = None
        display_time = ""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        trigger_utc = None

        # Resolve the reminder up front with the forgiving matcher, then work by ID.
        target = find_reminder(user_id, reminder_id, reminder_text)
        if target:
            reminder_id, reminder_text = target["id"], None
        else:
            return which_reminder_error(user_id, "change")

        if shift_minutes is not None:
            try:
                current = datetime.datetime.fromisoformat(target["trigger_at"]).replace(tzinfo=UTC)
                trigger_utc = current + datetime.timedelta(minutes=float(shift_minutes))
            except (ValueError, TypeError) as e:
                return {"status": "ERROR", "message": f"Couldn't apply shift_minutes '{shift_minutes}': {e}"}
        elif new_local_time:
            trigger_utc = local_to_utc(user_id, new_local_time)
            if trigger_utc is None:
                return {"status": "ERROR", "message": f"Couldn't read new_local_time '{new_local_time}'. Use 'YYYY-MM-DD HH:MM'."}

        if trigger_utc:
            new_trigger_iso = trigger_utc.strftime("%Y-%m-%d %H:%M:%S")
            display_time = trigger_utc.strftime('%Y-%m-%d %H:%M UTC')

        if not new_trigger_iso and new_target_time_iso:
            try:
                clean_str = str(new_target_time_iso).strip().replace("T", " ").replace("Z", "")
                if "+" in clean_str:
                    clean_str = clean_str.split("+")[0].strip()
                dt_naive = datetime.datetime.fromisoformat(clean_str)
                trigger_utc = dt_naive.replace(tzinfo=datetime.timezone.utc)
                new_trigger_iso = trigger_utc.strftime("%Y-%m-%d %H:%M:%S")
                display_time = trigger_utc.strftime('%Y-%m-%d %H:%M UTC')
            except Exception as e:
                logger.warning(f"Failed to parse new_target_time_iso '{new_target_time_iso}': {e}")

        if not new_trigger_iso and new_duration_minutes is not None:
            duration = float(new_duration_minutes)
            trigger_utc = now_utc + datetime.timedelta(minutes=duration)
            new_trigger_iso = trigger_utc.strftime("%Y-%m-%d %H:%M:%S")
            display_time = trigger_utc.strftime('%Y-%m-%d %H:%M UTC')

        if trigger_utc:
            display_time = describe_time(user_id, trigger_utc)

        updated = memory_manager.amend_reminder(
            user_id=user_id,
            reminder_id=reminder_id,
            reminder_text=reminder_text,
            new_reminder_text=new_reminder_text,
            new_trigger_at_iso=new_trigger_iso
        )

        if not updated:
            target_str = f"ID {reminder_id}" if reminder_id else f"'{reminder_text}'" if reminder_text else "specified filter"
            return {
                "status": "SUCCESS",
                "message": f"No active pending reminder found matching {target_str} to amend."
            }

        if new_trigger_iso:
            msg = f"Amended reminder [{updated['id']}]: '{updated['reminder_text']}' now due {display_time}."
        else:
            msg = f"Amended reminder [{updated['id']}]: text updated to '{updated['reminder_text']}' (time unchanged)."

        logger.info(f"Amended reminder for user {user_id}: {msg}")
        return {
            "status": "SUCCESS",
            "message": msg,
            "reminder": updated
        }
