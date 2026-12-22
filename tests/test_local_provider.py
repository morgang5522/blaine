import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.ai_engine import BlaineAIEngine
from src.config import settings
from src.llm.openai_compat import OpenAICompatibleProvider, strip_thinking


def text_response(text):
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def tool_response(*calls, content=None):
    tool_calls = [
        SimpleNamespace(id=f"call-{i}", function=SimpleNamespace(name=name, arguments=args))
        for i, (name, args) in enumerate(calls)
    ]
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def make_provider(*responses, max_tool_rounds=4):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=list(responses))
    return OpenAICompatibleProvider(base_url="http://x", model="m", client=client, max_tool_rounds=max_tool_rounds), client


SCHEMAS = [
    {"name": "schedule_reminder", "description": "d", "parameters": {"type": "object", "properties": {}}},
    {"name": "archive_media", "description": "d", "parameters": {"type": "object", "properties": {}}},
]


class TestOpenAICompatibleProvider(unittest.TestCase):

    def run_respond(self, provider, executor=None, thinking=True):
        executor = executor or AsyncMock(return_value={"status": "SUCCESS"})
        result = asyncio.run(provider.respond(
            system_prompt="sys", messages=[{"role": "user", "content": "hi"}],
            tool_schemas=SCHEMAS, execute_tool=executor, user_id=42, thinking=thinking,
        ))
        return result, executor

    def test_plain_reply(self):
        provider, client = make_provider(text_response("Hello!"))
        (reply, calls), executor = self.run_respond(provider)
        self.assertEqual(reply, "Hello!")
        self.assertEqual(calls, [])
        executor.assert_not_called()
        sent = client.chat.completions.create.call_args.kwargs
        self.assertEqual(sent["messages"][0], {"role": "system", "content": "sys"})
        self.assertEqual(sent["tools"][0]["function"]["name"], "schedule_reminder")

    def test_thinking_flag(self):
        provider, client = make_provider(text_response("a"), text_response("b"))
        self.run_respond(provider, thinking=True)
        self.assertNotIn("extra_body", client.chat.completions.create.call_args.kwargs)
        self.run_respond(provider, thinking=False)
        self.assertEqual(client.chat.completions.create.call_args.kwargs["extra_body"], {"reasoning_effort": "none"})

    def test_tool_loop_runs_tool_and_feeds_result_back(self):
        provider, client = make_provider(
            tool_response(("schedule_reminder", '{"reminder_text": "call mum"}')),
            text_response("Done, I'll remind you."),
        )
        executor = AsyncMock(return_value={"status": "SUCCESS", "id": 7})
        (reply, calls), _ = self.run_respond(provider, executor)

        self.assertEqual(reply, "Done, I'll remind you.")
        executor.assert_awaited_once_with("schedule_reminder", {"reminder_text": "call mum", "user_id": 42})
        self.assertEqual(calls, [{"name": "schedule_reminder", "arguments": {"reminder_text": "call mum", "user_id": 42}}])

        second = client.chat.completions.create.call_args_list[1].kwargs["messages"]
        self.assertEqual(second[-2]["role"], "assistant")
        self.assertEqual(second[-2]["tool_calls"][0]["function"]["name"], "schedule_reminder")
        self.assertEqual(second[-1], {"role": "tool", "tool_call_id": "call-0", "content": json.dumps({"status": "SUCCESS", "id": 7})})

    def test_chained_tools_across_rounds(self):
        provider, client = make_provider(
            tool_response(("schedule_reminder", "{}")),
            tool_response(("schedule_reminder", "{}")),
            text_response("Both set."),
        )
        (reply, calls), executor = self.run_respond(provider)
        self.assertEqual(reply, "Both set.")
        self.assertEqual(len(calls), 2)
        self.assertEqual(executor.await_count, 2)

    def test_archive_media_is_deferred_not_executed(self):
        provider, client = make_provider(
            tool_response(("archive_media", '{"url": "https://youtu.be/x"}')),
            text_response("Saving that now."),
        )
        (reply, calls), executor = self.run_respond(provider)
        executor.assert_not_called()
        self.assertEqual(calls[0]["name"], "archive_media")
        self.assertEqual(calls[0]["arguments"]["url"], "https://youtu.be/x")
        fed_back = json.loads(client.chat.completions.create.call_args.kwargs["messages"][-1]["content"])
        self.assertEqual(fed_back["status"], "QUEUED")

    def test_invalid_arguments_are_reported_to_model(self):
        provider, client = make_provider(
            tool_response(("schedule_reminder", "{not json")),
            text_response("Sorry, something went wrong."),
            tool_response(("schedule_reminder", '{"reminder_text": "bins", "duration_minutes": 45}')),
            text_response("Set for 45 minutes from now."),
        )
        (reply, calls), executor = self.run_respond(provider)
        convo = client.chat.completions.create.call_args.kwargs["messages"]
        tool_results = [json.loads(m["content"]) for m in convo if m["role"] == "tool"]
        self.assertEqual(tool_results[0]["status"], "ERROR")     # bad JSON fed back to the model
        self.assertIn("Invalid arguments", tool_results[0]["message"])
        # Giving up after the error triggers one guarded retry, which fixes the call.
        self.assertEqual(provider.guard_retries, 1)
        self.assertEqual(executor.await_count, 1)
        self.assertEqual([c["arguments"]["reminder_text"] for c in calls], ["bins"])
        self.assertEqual(reply, "Set for 45 minutes from now.")

    def test_round_limit_forces_final_text_reply(self):
        provider, client = make_provider(
            tool_response(("schedule_reminder", "{}")),
            tool_response(("schedule_reminder", "{}")),
            text_response("Here's where things stand."),
            max_tool_rounds=2,
        )
        (reply, calls), _ = self.run_respond(provider)
        self.assertEqual(reply, "Here's where things stand.")
        self.assertEqual(client.chat.completions.create.call_args.kwargs["tool_choice"], "none")

    def test_action_guard_retries_with_thinking_when_claim_has_no_tool(self):
        provider, client = make_provider(
            text_response("Got it, I've noted that you're vegetarian!"),
            tool_response(("remember_user_fact", '{"fact": "User is vegetarian"}')),
            text_response("Saved: you're vegetarian."),
        )
        (reply, calls), executor = self.run_respond(provider, thinking=False)
        self.assertEqual(reply, "Saved: you're vegetarian.")
        self.assertEqual(calls[0]["name"], "remember_user_fact")
        self.assertEqual(provider.guard_retries, 1)
        retry_kwargs = client.chat.completions.create.call_args_list[1].kwargs
        self.assertNotIn("extra_body", retry_kwargs)  # retry runs with thinking on
        guard_msgs = [m for m in retry_kwargs["messages"] if m["role"] == "user" and "Automatic check" in (m["content"] or "")]
        self.assertEqual(len(guard_msgs), 1)

    def test_action_guard_keeps_retry_reply_when_no_action_needed(self):
        provider, _ = make_provider(
            text_response("I'll keep that in mind!"),
            text_response("Enjoy your lunch!"),
        )
        (reply, calls), _ = self.run_respond(provider, thinking=False)
        self.assertEqual(reply, "Enjoy your lunch!")
        self.assertEqual(calls, [])

    def test_action_guard_ignores_replies_without_claims_and_turns_with_tools(self):
        provider, client = make_provider(text_response("Happy to help, Morgan!"))
        self.run_respond(provider)
        self.assertEqual(provider.guard_retries, 0)
        provider, client = make_provider(tool_response(("schedule_reminder", "{}")), text_response("I've set it."))
        self.run_respond(provider)
        self.assertEqual(provider.guard_retries, 0)
        self.assertEqual(client.chat.completions.create.await_count, 2)

    def test_error_guard_retries_when_model_gives_up_after_tool_error(self):
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[
            tool_response(("amend_reminder", '{"shift_minutes": 60}')),
            text_response("Sorry, the tool needs an ID. Which reminder?"),
            tool_response(("amend_reminder", '{"reminder_id": 7, "shift_minutes": 60}')),
            text_response("Moved it to 16:00."),
        ])
        provider = OpenAICompatibleProvider(base_url="x", model="m", client=client)
        results = iter([{"status": "ERROR", "message": "Which reminder? [7] 'Dentist'"}, {"status": "SUCCESS"}])
        executor = AsyncMock(side_effect=lambda name, args: next(results))
        reply, calls = asyncio.run(provider.respond("sys", [{"role": "user", "content": "push the dentist back"}], [], executor, user_id=1, thinking=False))
        self.assertEqual(reply, "Moved it to 16:00.")
        self.assertEqual(calls[-1]["arguments"]["reminder_id"], 7)
        self.assertEqual(provider.guard_retries, 1)

    def test_error_guard_not_triggered_when_model_recovers_itself(self):
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[
            tool_response(("amend_reminder", "{}")),
            tool_response(("amend_reminder", '{"reminder_id": 7}')),
            text_response("Done."),
        ])
        provider = OpenAICompatibleProvider(base_url="x", model="m", client=client)
        results = iter([{"status": "ERROR", "message": "which?"}, {"status": "SUCCESS"}])
        executor = AsyncMock(side_effect=lambda name, args: next(results))
        asyncio.run(provider.respond("sys", [{"role": "user", "content": "x"}], [], executor, user_id=1, thinking=False))
        self.assertEqual(provider.guard_retries, 0)

    def test_action_guard_catches_claim_after_read_only_call(self):
        provider, _ = make_provider(
            tool_response(("manage_list", '{"action": "view", "list_name": "shopping"}')),
            text_response("Your list has apples, and I've added bread to it."),
            tool_response(("manage_list", '{"action": "add", "list_name": "shopping", "items": ["bread"]}')),
            text_response("Added bread. Your list: apples, bread."),
        )
        (reply, calls), _ = self.run_respond(provider, thinking=False)
        self.assertEqual(provider.guard_retries, 1)
        self.assertEqual([c["arguments"]["action"] for c in calls], ["view", "add"])
        self.assertEqual(reply, "Added bread. Your list: apples, bread.")

    def test_read_only_classification(self):
        from src.llm.openai_compat import is_read_only
        self.assertTrue(is_read_only({"name": "manage_list", "arguments": {"action": "view"}}))
        self.assertTrue(is_read_only({"name": "web_search", "arguments": {}}))
        self.assertFalse(is_read_only({"name": "manage_list", "arguments": {"action": "add"}}))
        self.assertFalse(is_read_only({"name": "remember_user_fact", "arguments": {}}))

    def test_action_guard_can_be_disabled(self):
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[text_response("I've set a reminder.")])
        provider = OpenAICompatibleProvider(base_url="x", model="m", client=client, action_guard=False)
        (reply, _), _ = self.run_respond(provider)
        self.assertEqual(reply, "I've set a reminder.")

    def test_claim_detection_on_real_e4b_replies(self):
        from src.llm.openai_compat import claims_action
        for claimed in [
            "Okay, I've set a reminder for you to take the bins out in 45 minutes. 😊",
            "Got it, I've noted that you're vegetarian! I'll keep that in mind for future recommendations.",
            "Got it! I'll keep that in mind. 😊",
            "Got it! I'll remember that you're vegetarian from now on. 😊",
            "I can definitely push that back for you!",
            "I can check your shopping list for you! What is the name of the list?",
            "Got it! I'll keep in mind that you're vegetarian now. 😊",
            "Hey! Just got your request. I can definitely save that YouTube link for you.",
        ]:
            self.assertTrue(claims_action(claimed), claimed)
        for plain in ["Happy to help!", "You're welcome, Morgan 😊", "Lando Norris won it this year.", ""]:
            self.assertFalse(claims_action(plain), plain)

    def test_strip_thinking(self):
        self.assertEqual(strip_thinking("<think>hmm</think> Hi"), "Hi")
        self.assertEqual(strip_thinking("<|channel>thought\nplan<channel|>Hello"), "Hello")
        self.assertEqual(strip_thinking(None), "")


@patch("src.ai_engine.memory_manager")
class TestEngineLocalPath(unittest.TestCase):

    def setUp(self):
        self.orig = (settings.LLM_PROVIDER, settings.LLM_FALLBACK_PROVIDER)

    def tearDown(self):
        settings.LLM_PROVIDER, settings.LLM_FALLBACK_PROVIDER = self.orig

    def make_engine(self, provider="lmstudio", fallback=""):
        settings.LLM_PROVIDER, settings.LLM_FALLBACK_PROVIDER = provider, fallback
        engine = BlaineAIEngine()
        engine.local = MagicMock()
        engine.local.respond = AsyncMock(return_value=("Hi Morgan!", []))
        return engine

    def prime(self, mem, history):
        mem.get_chat_history.return_value = history
        mem.get_user_facts_summary.return_value = "- name: Morgan"
        mem.get_user_timezone.return_value = None
        mem.get_active_reminders.return_value = [{"id": 3, "reminder_text": "Bins", "trigger_at": "2026-12-23 07:00:00"}]

    def test_prompt_is_stable_and_context_rides_on_latest_message(self, mem):
        self.prime(mem, [
            {"role": "model", "content": "orphan reply"},
            {"role": "user", "content": "I like jazz"},
            {"role": "model", "content": "Noted!"},
            {"role": "user", "content": "What's on tomorrow?"},
        ])
        engine = self.make_engine()
        result = asyncio.run(engine.parse_and_respond("What's on tomorrow?", user_id=1))

        self.assertEqual(result["reply_text"], "Hi Morgan!")
        self.assertTrue(result["tools_executed"])
        kwargs = engine.local.respond.call_args.kwargs
        self.assertIn("name: Morgan", kwargs["system_prompt"])
        self.assertNotIn("Current UTC Time", kwargs["system_prompt"])  # volatile text kept out of the cached prefix
        self.assertNotIn("Bins", kwargs["system_prompt"])

        msgs = kwargs["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])  # leading model reply dropped
        self.assertEqual(msgs[0]["content"], "I like jazz")
        self.assertTrue(msgs[-1]["content"].startswith("<context>"))
        self.assertIn("Current UTC Time", msgs[-1]["content"])
        self.assertIn("[ID 3] 'Bins'", msgs[-1]["content"])
        self.assertTrue(msgs[-1]["content"].endswith("What's on tomorrow?"))
        mem.add_chat_message.assert_any_call(1, "model", "Hi Morgan!")

    def test_thinking_follows_channel_setting(self, mem):
        self.prime(mem, [{"role": "user", "content": "hey"}])
        engine = self.make_engine()
        with patch.object(settings, "LLM_THINKING_TELEGRAM", True), patch.object(settings, "LLM_THINKING_VOICE", False):
            asyncio.run(engine.parse_and_respond("hey", user_id=1, channel="telegram"))
            self.assertTrue(engine.local.respond.call_args.kwargs["thinking"])
            asyncio.run(engine.parse_and_respond("hey", user_id=1, channel="voice"))
            self.assertFalse(engine.local.respond.call_args.kwargs["thinking"])

    def test_falls_back_to_gemini_when_local_fails(self, mem):
        self.prime(mem, [{"role": "user", "content": "hey"}])
        engine = self.make_engine(fallback="gemini")
        engine.local.respond = AsyncMock(side_effect=ConnectionError("LM Studio is down"))
        engine.client = MagicMock()
        with patch.object(engine, "_process_with_gemini", AsyncMock(return_value={"reply_text": "from gemini", "tool_calls": []})) as gem:
            result = asyncio.run(engine.parse_and_respond("hey", user_id=1))
        gem.assert_awaited_once()
        self.assertEqual(result["reply_text"], "from gemini")

    def test_falls_back_to_rule_engine_without_fallback_provider(self, mem):
        self.prime(mem, [{"role": "user", "content": "hey"}])
        engine = self.make_engine()
        engine.local.respond = AsyncMock(side_effect=ConnectionError("LM Studio is down"))
        result = asyncio.run(engine.parse_and_respond("hey", user_id=1))
        self.assertIn("I'm Blaine", result["reply_text"])
        self.assertFalse(result.get("tools_executed", False))


class TestListNameNormalization(unittest.TestCase):
    def test_variants_map_to_one_list(self):
        from src.tools.lists import normalize_list_name
        for variant in ["shopping", "Shopping List", "shopping list", " shopping-list ", "shopping_list"]:
            self.assertEqual(normalize_list_name(variant), "shopping")
        self.assertEqual(normalize_list_name("to do list"), "to do")
        self.assertEqual(normalize_list_name("list"), "todo")
        self.assertEqual(normalize_list_name(""), "todo")


class TestThinkingSetting(unittest.TestCase):
    def test_unknown_channel_defaults_off(self):
        self.assertFalse(settings.thinking_enabled("carrier-pigeon"))


if __name__ == "__main__":
    unittest.main()
