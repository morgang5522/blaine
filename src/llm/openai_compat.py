"""
Chat provider for OpenAI-compatible servers such as LM Studio.

Runs the full tool-calling loop: the model may call several tools, look at their results and call
more, up to LLM_MAX_TOOL_ROUNDS, before writing its reply.
"""
import json
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("blaine.llm.openai_compat")

# Tools that the bot runs after the reply (background jobs), not inline during the conversation.
DEFERRED_TOOLS = {"archive_media"}

ToolExecutor = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]

# Some model templates leak their reasoning into the reply text instead of a separate field.
_THOUGHT_PATTERNS = [
    re.compile(r"<think>.*?</think>", re.DOTALL),
    re.compile(r"<\|channel>thought.*?<channel\|>", re.DOTALL),
]


# Replies that claim an action was taken ("I've set a reminder", "I'll remember that"). If one of
# these comes back with no tool call, nothing actually happened, so the reply is checked and retried.
_ACTION_CLAIM = re.compile(
    r"\b(?:i(?:'ve| have| just| can)?|i'll|i will|let me|all set|done)\b[^.!?\n]{0,60}?"
    r"\b(?:set|scheduled|added|put|save[ds]?|saving|stored|noted|remember(?:ed)?|cancel(?:l)?ed|cancel|removed|"
    r"deleted|updated|moved|push(?:ed)?|changed|cleared|amended|rescheduled|check|download(?:ed|ing)?|"
    r"archiv(?:e|ed|ing)|queued?|extract|make sure|keep\b[^.!?\n]{0,30}\bin mind|ma(?:k|d)e a note)\b",
    re.IGNORECASE,
)

GUARD_MESSAGE = (
    "[Automatic check, not from the user] Your reply says you did or will do something, but you called no "
    "tool, so nothing was actually set, saved, changed or looked up. If the user's message needs an action "
    "(a reminder, saving a fact about them, a list, cancelling or moving something, checking data), call the "
    "right tool now. If no action is needed, reply again without claiming one."
)


ERROR_GUARD_MESSAGE = (
    "[Automatic check, not from the user] Your last tool call failed: {error} "
    "Fix the call and make it again now (for example with an ID from the list it gave you) instead of "
    "handing the problem to the user. Only ask the user if you truly need information only they have."
)


# Tool calls that only look things up. A turn made only of these hasn't changed anything, so a reply
# claiming "I've added bread" after just viewing the list still needs checking.
READ_ONLY_TOOLS = {"web_search", "get_weather", "list_reminders", "list_memories", "get_system_diagnostics"}


def is_read_only(call: Dict[str, Any]) -> bool:
    name = call.get("name")
    if name == "manage_list":
        return str(call.get("arguments", {}).get("action", "view")).lower() == "view"
    return name in READ_ONLY_TOOLS


def claims_action(text: str) -> bool:
    return bool(text and _ACTION_CLAIM.search(text))


def strip_thinking(text: Optional[str]) -> str:
    if not text:
        return ""
    for pattern in _THOUGHT_PATTERNS:
        text = pattern.sub("", text)
    return text.strip()


def to_openai_tools(schemas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["parameters"],
            },
        }
        for s in schemas
    ]


class OpenAICompatibleProvider:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "lm-studio",
        temperature: float = 0.6,
        max_tokens: int = 4096,
        timeout: float = 120.0,
        max_tool_rounds: int = 4,
        action_guard: bool = True,
        client: Any = None,
    ):
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_tool_rounds = max(1, max_tool_rounds)
        self.action_guard = action_guard
        self.guard_retries = 0  # how often the action guard fired (for logs and the eval)
        if client is None:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=1)
        self.client = client

    async def _complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], thinking: bool, allow_tools: bool = True):
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if tools:
            kwargs["tools"] = tools
            if not allow_tools:
                kwargs["tool_choice"] = "none"
        if not thinking:
            # LM Studio turns reasoning off for thinking models with this; other servers ignore it.
            kwargs["extra_body"] = {"reasoning_effort": "none"}
        return await self.client.chat.completions.create(**kwargs)

    async def respond(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
        tool_schemas: List[Dict[str, Any]],
        execute_tool: ToolExecutor,
        user_id: int,
        thinking: bool = True,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """
        Returns (reply_text, tool_calls). tool_calls lists every tool the model called, with
        user_id added to its arguments; deferred tools (archive_media) were not run here.
        """
        convo: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}, *messages]
        tools = to_openai_tools(tool_schemas)
        tool_calls: List[Dict[str, Any]] = []

        reply, unresolved_error = await self._tool_loop(convo, tools, thinking, execute_tool, user_id, tool_calls)

        # Guards, at most one retry per message, run with thinking on (reasoning first is what makes
        # small models reliable at these):
        # 1. the reply claims an action but no tool was called, so nothing actually happened;
        # 2. the turn ended straight after a failed tool call, so the model gave up instead of fixing it.
        nudge = None
        if self.action_guard and all(is_read_only(c) for c in tool_calls) and claims_action(reply):
            nudge = GUARD_MESSAGE
            logger.warning("Action guard: reply claimed an action with no tool call; retrying with thinking on")
        elif self.action_guard and unresolved_error:
            nudge = ERROR_GUARD_MESSAGE.format(error=unresolved_error)
            logger.warning("Action guard: turn ended after a failed tool call; retrying with thinking on")
        if nudge:
            self.guard_retries += 1
            convo.append({"role": "assistant", "content": reply})
            convo.append({"role": "user", "content": nudge})
            retry, _ = await self._tool_loop(convo, tools, True, execute_tool, user_id, tool_calls)
            reply = retry or reply

        return reply, tool_calls

    async def _tool_loop(
        self,
        convo: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        thinking: bool,
        execute_tool: ToolExecutor,
        user_id: int,
        tool_calls: List[Dict[str, Any]],
    ) -> Tuple[str, Optional[str]]:
        """Returns (reply, error): error is the last tool error if the model stopped right after it."""
        last_error: Optional[str] = None
        for round_number in range(self.max_tool_rounds):
            response = await self._complete(convo, tools, thinking)
            message = response.choices[0].message
            requested = message.tool_calls or []
            if not requested:
                return strip_thinking(message.content), last_error

            logger.info("Round %d: model called %s", round_number + 1, ", ".join(tc.function.name for tc in requested))
            convo.append({
                "role": "assistant",
                "content": strip_thinking(message.content) or None,
                "tool_calls": [
                    {"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}}
                    for tc in requested
                ],
            })
            last_error = None
            for tc in requested:
                result = await self._run_tool(tc, execute_tool, user_id, tool_calls)
                if isinstance(result, dict) and result.get("status") == "ERROR":
                    last_error = str(result.get("message", "unknown error"))
                convo.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result, default=str)})

        # Out of rounds: ask for a plain reply based on what the tools returned.
        logger.warning("Tool round limit (%d) reached; asking for a final reply without tools", self.max_tool_rounds)
        response = await self._complete(convo, tools, thinking, allow_tools=False)
        return strip_thinking(response.choices[0].message.content), None

    async def _run_tool(self, tc: Any, execute_tool: ToolExecutor, user_id: int, tool_calls: List[Dict[str, Any]]) -> Dict[str, Any]:
        name = tc.function.name
        try:
            args = json.loads(tc.function.arguments or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning("Model sent invalid arguments for %s: %s", name, e)
            return {"status": "ERROR", "message": f"Invalid arguments for {name}: {e}. Send a JSON object matching the tool's schema."}

        args["user_id"] = user_id
        tool_calls.append({"name": name, "arguments": args})

        if name in DEFERRED_TOOLS:
            return {"status": "QUEUED", "message": "This job will be queued in the background as soon as you reply. Tell the user it's on its way."}
        try:
            return await execute_tool(name, args)
        except Exception as e:  # the registry already catches tool errors; this guards the executor itself
            logger.exception("Error executing tool %s", name)
            return {"status": "ERROR", "message": str(e)}
