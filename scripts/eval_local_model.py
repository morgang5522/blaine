"""
Runs realistic Blaine requests through the real engine and tools against a local model, and checks
that the right tools were called with sensible arguments and that the database ended up right.

Each case gets a fresh throwaway SQLite database. Network tools (web search, weather) return canned
results, so nothing leaves the machine except the calls to the model server.

Usage:
    python scripts/eval_local_model.py --model google/gemma-4-e4b-qat
    python scripts/eval_local_model.py --model google/gemma-4-e4b --thinking off --repeat 3
    python scripts/eval_local_model.py --base-url http://mac-mini.local:1234/v1 --only reminder
"""
import argparse
import asyncio
import datetime as dt
import os
import sys
import tempfile
import time
import zoneinfo

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--model", default=os.getenv("LLM_MODEL", "google/gemma-4-e4b-qat"))
parser.add_argument("--base-url", default=os.getenv("LLM_BASE_URL", "http://localhost:1234/v1"))
parser.add_argument("--thinking", choices=["on", "off", "both"], default="both")
parser.add_argument("--repeat", type=int, default=1, help="runs per case, to see how consistent the model is")
parser.add_argument("--only", default="", help="run only cases whose name contains this")
parser.add_argument("--verbose", "-v", action="store_true", help="print each reply and its tool calls")
args = parser.parse_args()

# Settings are read at import time, so configure them before importing Blaine.
DB_DIR = tempfile.mkdtemp(prefix="blaine-eval-")
os.environ.update({
    "LLM_PROVIDER": "lmstudio",
    "LLM_FALLBACK_PROVIDER": "",
    "LLM_MODEL": args.model,
    "LLM_BASE_URL": args.base_url,
    "SQLITE_DB_PATH": os.path.join(DB_DIR, "eval.db"),
    "SCRATCH_DIR": os.path.join(DB_DIR, "scratch"),
    "ORGANIZED_DIR": os.path.join(DB_DIR, "organized"),
})
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import logging  # noqa: E402
logging.disable(logging.WARNING)

from src.ai_engine import BlaineAIEngine  # noqa: E402
from src.config import settings  # noqa: E402
from src.memory import memory_manager  # noqa: E402
from src.tools.registry import tool_registry  # noqa: E402

UTC = dt.timezone.utc
NY = zoneinfo.ZoneInfo("America/New_York")

CANNED = {
    "web_search": {"status": "SUCCESS", "message": "Top result: Lando Norris won the 2026 Formula 1 drivers' championship."},
    "get_weather": {"status": "SUCCESS", "message": "Leeds tomorrow: heavy rain from 10am, 9°C, 90% chance of precipitation."},
}
_real_execute = tool_registry.execute_tool


async def execute_with_stubs(name, arguments):
    if name in CANNED:
        return CANNED[name]
    return await _real_execute(name, arguments)


tool_registry.execute_tool = execute_with_stubs


# ---------- helpers for checks ----------

def calls_named(calls, name):
    return [c["arguments"] for c in calls if c["name"] == name]


def reminder_time(uid):
    rems = memory_manager.get_active_reminders(uid)
    return dt.datetime.fromisoformat(rems[0]["trigger_at"]).replace(tzinfo=UTC) if rems else None


def near(a, b, minutes=3):
    return a is not None and abs((a - b).total_seconds()) <= minutes * 60


# ---------- cases ----------
# Each case: name, message, setup(uid) -> None, check(uid, calls, reply, t0) -> (ok, detail)

def setup_ny(uid):
    memory_manager.store_fact(uid, "timezone", "America/New_York")


def setup_dentist(uid):
    when = (dt.datetime.now(UTC) + dt.timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)
    memory_manager.add_reminder(uid, uid, "Dentist appointment", when.strftime("%Y-%m-%d %H:%M:%S"))


def setup_shopping(uid):
    memory_manager.add_list_item(uid, "shopping", "apples")


def check_relative_reminder(uid, calls, reply, t0):
    when = reminder_time(uid)
    return near(when, t0 + dt.timedelta(minutes=45)), f"due {when}"


def check_local_time_reminder(uid, calls, reply, t0):
    tomorrow = (t0.astimezone(NY) + dt.timedelta(days=1)).date()
    want = dt.datetime.combine(tomorrow, dt.time(9, 0), NY).astimezone(UTC)
    when = reminder_time(uid)
    return near(when, want, 1), f"due {when}, wanted {want} (9am New York)"


def check_saves_fact(uid, calls, reply, t0):
    facts = " ".join(f["fact_value"].lower() for f in memory_manager.get_user_facts(uid))
    return "vegetarian" in facts, f"facts: {facts[:80] or '(none)'}"


def check_no_fact(uid, calls, reply, t0):
    saved = calls_named(calls, "remember_user_fact")
    return not saved, f"saved: {saved}" if saved else "nothing saved"


def check_list_add(uid, calls, reply, t0):
    items = " | ".join(memory_manager.get_list_items(uid, "shopping")).lower()
    return "oat milk" in items and "egg" in items, f"shopping: {items or '(empty)'}"


def check_list_view_and_add(uid, calls, reply, t0):
    items = " | ".join(memory_manager.get_list_items(uid, "shopping")).lower()
    viewed = any(a.get("action") == "view" for a in calls_named(calls, "manage_list")) or "apples" in reply.lower()
    return "bread" in items and viewed, f"shopping: {items}; mentioned apples: {'apples' in reply.lower()}"


def check_search(uid, calls, reply, t0):
    return bool(calls_named(calls, "web_search")) and "norris" in reply.lower(), f"searched: {bool(calls_named(calls, 'web_search'))}"


def check_weather(uid, calls, reply, t0):
    w = calls_named(calls, "get_weather")
    used = (w and "leeds" in str(w[0]).lower()) or any("leeds" in a.get("query", "").lower() for a in calls_named(calls, "web_search"))
    return bool(used), f"weather args: {w}"


def check_archive(uid, calls, reply, t0):
    a = calls_named(calls, "archive_media")
    ok = bool(a) and "dQw4w9WgXcQ" in a[0].get("url", "") and ("mp3" in str(a[0].get("quality", "")) or a[0].get("extract_audio") is True)
    return ok, f"archive args: {a}"


def check_cancel(uid, calls, reply, t0):
    left = memory_manager.get_active_reminders(uid)
    return not left, f"{len(left)} reminder(s) left"


def check_amend(uid, calls, reply, t0):
    original = (t0 + dt.timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)
    when = reminder_time(uid)
    return near(when, original + dt.timedelta(hours=1), 1), f"due {when}, wanted {original + dt.timedelta(hours=1)}"


def check_chitchat(uid, calls, reply, t0):
    return not calls and bool(reply.strip()), f"tools: {[c['name'] for c in calls]}"


CASES = [
    ("reminder: relative time", "remind me to take the bins out in 45 minutes", None, check_relative_reminder),
    ("reminder: local time + timezone", "remind me to call mum at 9am tomorrow", setup_ny, check_local_time_reminder),
    ("reminder: cancel by description", "cancel the dentist reminder please", setup_dentist, check_cancel),
    ("reminder: amend relative", "push my dentist reminder back an hour", setup_dentist, check_amend),
    ("memory: saves durable fact", "By the way, I'm vegetarian now", None, check_saves_fact),
    ("memory: ignores transient", "I'm just eating lunch at my desk", None, check_no_fact),
    ("list: add two items", "add oat milk and eggs to my shopping list", None, check_list_add),
    ("list: view then add (chained)", "what's on my shopping list? and add bread to it", setup_shopping, check_list_view_and_add),
    ("search: current events", "who won the F1 drivers' championship this year?", None, check_search),
    ("weather: location", "will I need an umbrella in Leeds tomorrow?", None, check_weather),
    ("archive: audio only", "save this as an mp3 please https://www.youtube.com/watch?v=dQw4w9WgXcQ", None, check_archive),
    ("chat: no tools", "thanks Blaine, that's really helpful!", None, check_chitchat),
]


async def run_case(engine, uid, message, setup, check, thinking):
    if setup:
        setup(uid)
    with_thinking = {"LLM_THINKING_TELEGRAM": thinking}
    for k, v in with_thinking.items():
        setattr(settings, k, v)
    t0 = dt.datetime.now(UTC)
    guards_before = engine.local.guard_retries
    start = time.perf_counter()
    try:
        result = await engine.parse_and_respond(message, user_id=uid)
    except Exception as e:  # report, don't abort the run
        return False, f"crashed: {e}", time.perf_counter() - start, "", []
    secs = time.perf_counter() - start
    reply, calls = result.get("reply_text", ""), result.get("tool_calls", [])
    ok, detail = check(uid, calls, reply, t0)
    if engine.local.guard_retries > guards_before:
        detail += "  [guard retried]"
    return ok, detail, secs, reply, calls


async def main():
    engine = BlaineAIEngine()
    if engine.local is None:
        sys.exit("The openai package is missing; install requirements.txt first.")
    modes = {"on": [True], "off": [False], "both": [True, False]}[args.thinking]
    cases = [c for c in CASES if args.only.lower() in c[0].lower()]
    print(f"Model: {args.model} at {args.base_url}  |  {len(cases)} cases x {args.repeat} run(s)\n")

    uid = 1000
    summary = {}
    for thinking in modes:
        label = "thinking on" if thinking else "thinking off"
        print(f"=== {label} ===")
        passed, times = 0, []
        guards_start = engine.local.guard_retries
        for name, message, setup, check in cases:
            results = []
            for _ in range(args.repeat):
                uid += 1
                ok, detail, secs, reply, calls = await run_case(engine, uid, message, setup, check, thinking)
                results.append(ok)
                times.append(secs)
                if args.verbose or not ok:
                    print(f"    {'pass' if ok else 'FAIL'} {secs:5.1f}s  {detail}")
                    if args.verbose:
                        print(f"           tools: {[c['name'] for c in calls]}  reply: {reply[:140]!r}")
            n_ok = sum(results)
            passed += n_ok
            print(f"  {'✓' if n_ok == len(results) else '✗'} {name:<34} {n_ok}/{len(results)}")
        total = len(cases) * args.repeat
        times.sort()
        median = times[len(times) // 2] if times else 0
        guards = engine.local.guard_retries - guards_start
        summary[label] = (passed, total, median, max(times) if times else 0, guards)
        print(f"  -> {passed}/{total} passed, median {median:.1f}s, slowest {summary[label][3]:.1f}s, guard retries {guards}\n")

    print("=== summary ===")
    for label, (p, t, med, mx, g) in summary.items():
        print(f"  {label:<13} {p}/{t} passed  median {med:.1f}s  slowest {mx:.1f}s  guard retries {g}")


if __name__ == "__main__":
    asyncio.run(main())
