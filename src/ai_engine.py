import asyncio
import datetime
import logging
from typing import Dict, Any, List, Optional
from src.config import settings
from src.tools.registry import tool_registry
from src.memory import memory_manager

logger = logging.getLogger("blaine.ai_engine")

BLAINE_SYSTEM_PROMPT = """You are Blaine, a warm, intelligent, authentic personal AI companion and assistant.

Behavior & Tone:
- Speak naturally and conversationally, like a close friend texting. Avoid robotic clichés ("As an AI...").
- Adaptive Persona: Dynamically adjust your tone, greeting, vocabulary, and conciseness to match the user's saved preferences in memory.
- Telegram Formatting: DO NOT use markdown headers or bold (*text*). Use plain text or standard Telegram HTML tags like <b>bold</b> or <code>code</code>. Emojis: maximum 1 subtle emoji.

Instructions:
- Maintain full context across turns. Resolve pronouns and implicit references using preceding conversation history.
- Contextual Queries: When executing search tools, construct explicit queries integrating subjects from prior turns.
- Time Context & Reminders: Use the Current System Date & Time and User's Local Time context provided with the conversation. Never do timezone arithmetic yourself:
  - Relative times ('in 45 minutes', 'in 2 hours'): pass duration_minutes.
  - Clock times or dates ('9am tomorrow', 'at 15:00', 'tonight at 8'): pass local_time as 'YYYY-MM-DD HH:MM' in the user's LOCAL time, using their local date. Blaine converts to UTC.
  - Moving a reminder ('push it back an hour', '30 minutes earlier'): pass shift_minutes to amend_reminder.
- Actions need tool calls: never say you set, saved, added, cancelled, changed or will remember something unless you called the tool that does it in this turn.
- Selective Long-Term Memory (CRITICAL):
  - Evaluate messages for durable, long-term significance before saving.
  - DO SAVE: Permanent user details, explicit preferences, communication style, tech stack/roles, or persistent operational modes (e.g., "You're in dev mode by the way", "My name is Morgan", "I prefer concise bullet points").
  - DO NOT SAVE: Transient status updates, temporary feelings, daily activities, one-off questions/tasks, or conversational filler (e.g. "I'm eating lunch", "What is Python?", "Thanks").
  - Automatically invoke `remember_user_fact` (or `update_memory` / `forget_memory`) ONLY when information has high long-term value and is not already present in memory.
- Tool Usage: Invoke tools for actions requested in the user's latest message turn or tools required for proactive assistance (such as saving durable long-term facts with `remember_user_fact`). Synthesize tool execution results into natural, warm conversational text."""



LOCAL_PROVIDERS = {"lmstudio", "local", "openai"}


class BlaineAIEngine:
    def __init__(self):
        self.api_key = settings.GEMINI_API_KEY
        self.model_name = settings.GEMINI_MODEL_NAME
        self.client = None  # Gemini client
        self.local = None   # OpenAI-compatible provider (LM Studio)

        providers = [settings.LLM_PROVIDER, settings.LLM_FALLBACK_PROVIDER]
        if "gemini" in providers:
            self._init_client()
        if any(p in LOCAL_PROVIDERS for p in providers):
            self._init_local()

    def _init_client(self):
        try:
            from google import genai
            if self.api_key:
                self.client = genai.Client(api_key=self.api_key)
                logger.info(f"Initialized Gemini Client with model '{self.model_name}'")
            else:
                logger.warning("GEMINI_API_KEY missing. Gemini provider unavailable.")
        except ImportError:
            logger.warning("google-genai SDK not installed.")

    def _init_local(self):
        try:
            from src.llm.openai_compat import OpenAICompatibleProvider
            self.local = OpenAICompatibleProvider(
                base_url=settings.LLM_BASE_URL,
                model=settings.LLM_MODEL,
                api_key=settings.LLM_API_KEY,
                temperature=settings.LLM_TEMPERATURE,
                max_tokens=settings.LLM_MAX_TOKENS,
                timeout=settings.LLM_TIMEOUT_SECONDS,
                max_tool_rounds=settings.LLM_MAX_TOOL_ROUNDS,
                action_guard=settings.LLM_ACTION_GUARD,
            )
            logger.info(f"Initialized local model '{settings.LLM_MODEL}' at {settings.LLM_BASE_URL}")
        except ImportError:
            logger.warning("openai SDK not installed. Local provider unavailable.")

    def _provider_order(self) -> List[str]:
        order = []
        for p in (settings.LLM_PROVIDER, settings.LLM_FALLBACK_PROVIDER):
            name = "local" if p in LOCAL_PROVIDERS else p
            if name and name not in order:
                order.append(name)
        return order

    async def parse_and_respond(
        self,
        user_message: str,
        user_id: int = 0,
        channel: str = "telegram",
    ) -> Dict[str, Any]:
        """
        Parses user input, retrieves chat history & memory facts, queries model, and saves turn to memory.
        """
        # Append incoming message to memory first
        memory_manager.add_chat_message(user_id, "user", user_message)

        chat_history = memory_manager.get_chat_history(user_id)
        memory_summary = memory_manager.get_user_facts_summary(user_id)

        result: Optional[Dict[str, Any]] = None
        for provider in self._provider_order():
            if provider == "local" and self.local:
                result = await self._process_with_local(user_message, user_id, chat_history, memory_summary, channel)
            elif provider == "gemini" and self.client:
                result = await self._process_with_gemini(user_message, user_id, chat_history, memory_summary)
            if result is not None:
                break
        if result is None:
            result = await self._fallback_rule_engine(user_message, memory_summary)

        reply_text = result.get("reply_text", "")
        tool_calls = result.get("tool_calls", [])

        if reply_text:
            memory_manager.add_chat_message(user_id, "model", reply_text)
        elif tool_calls:
            tool_names = ", ".join([c["name"] for c in tool_calls])
            memory_manager.add_chat_message(user_id, "model", f"[Processed tool request: {tool_names}]")

        return result

    async def _process_with_local(
        self,
        user_message: str,
        user_id: int,
        chat_history: List[Dict[str, str]],
        memory_summary: str,
        channel: str = "telegram",
    ) -> Optional[Dict[str, Any]]:
        """
        Local model path. The system prompt holds only stable text, and the per-message context
        (time, reminders) rides on the latest user message, so LM Studio can reuse its cached work
        on the system prompt and tool definitions from one request to the next.
        Returns None on failure so the next provider can be tried.
        """
        try:
            system_prompt = self._build_stable_prompt(memory_summary)
            context = self._build_context_block(user_id)
            messages = self._collate_history_openai(user_message, chat_history, context)
            reply_text, tool_calls = await self.local.respond(
                system_prompt=system_prompt,
                messages=messages,
                tool_schemas=tool_registry.get_tool_schemas(),
                execute_tool=tool_registry.execute_tool,
                user_id=user_id,
                thinking=settings.thinking_enabled(channel),
            )
            if not reply_text and not tool_calls:
                reply_text = "I'm on it."
            return {"reply_text": reply_text, "tool_calls": tool_calls, "tools_executed": True}
        except Exception as e:
            logger.exception(f"Local model call failed: {e}")
            return None

    def _collate_history_openai(
        self,
        user_message: str,
        chat_history: List[Dict[str, str]],
        context: str,
    ) -> List[Dict[str, str]]:
        """Builds alternating user/assistant messages, ending with the user's message plus context."""
        max_msgs = max(1, settings.MAX_CHAT_HISTORY_TURNS * 2)
        past_history = chat_history[:-1][-max_msgs:] if len(chat_history) > 1 else []

        messages: List[Dict[str, str]] = []
        for msg in past_history:
            role = "user" if msg["role"] == "user" else "assistant"
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += "\n\n" + msg["content"]
            else:
                messages.append({"role": role, "content": msg["content"]})
        if messages and messages[0]["role"] == "assistant":
            messages.pop(0)

        latest = f"<context>\n{context}\n</context>\n\n{user_message}"
        if messages and messages[-1]["role"] == "user":
            messages[-1]["content"] += "\n\n" + latest
        else:
            messages.append({"role": "user", "content": latest})
        return messages

    async def _process_with_gemini(
        self,
        user_message: str,
        user_id: int,
        chat_history: List[Dict[str, str]],
        memory_summary: str
    ) -> Optional[Dict[str, Any]]:
        """Gemini path. Returns None on failure so the next provider can be tried."""
        try:
            from google.genai import types

            system_instruction = self._build_system_prompt(user_id, memory_summary)

            # Format tool declarations for Gemini Function Calling
            tools_list = [
                types.Tool(function_declarations=[
                    types.FunctionDeclaration(
                        name=s["name"], description=s["description"], parameters=s["parameters"]
                    )
                ]) for s in tool_registry.get_tool_schemas()
            ]

            config = types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.6,
                max_output_tokens=2048,
                tools=tools_list
            )

            contents = self._collate_history(user_message, chat_history)

            # The Gemini SDK call is synchronous; run it in a thread so the bot's event loop isn't blocked.
            response = await asyncio.to_thread(
                self.client.models.generate_content,
                model=self.model_name,
                contents=contents,
                config=config
            )

            reply_text, tool_calls = await self._execute_tools_and_synthesize(response, contents, config, user_id, user_message)

            # Synchronous tools already ran inline above; only archive_media is left for the bot.
            return {"reply_text": reply_text, "tool_calls": tool_calls, "tools_executed": True}

        except Exception as e:
            logger.exception(f"Gemini API call error: {e}")
            return None

    def _build_system_prompt(self, user_id: int, memory_summary: str) -> str:
        """Full system prompt for Gemini: stable instructions followed by the per-message context."""
        return self._build_stable_prompt(memory_summary) + "\n\n" + self._build_context_block(user_id)

    def _build_stable_prompt(self, memory_summary: str) -> str:
        """Instructions and saved memory: unchanged from message to message unless a memory changes."""
        system_instruction = BLAINE_SYSTEM_PROMPT
        if memory_summary and memory_summary != "No prior saved preferences.":
            system_instruction += f"\n\nUser Profile & Memory Context (CRITICAL: Dynamically adapt your speaking tone, persona, vocabulary, conciseness, and greeting to honor these saved facts and preferences):\n{memory_summary}"
        return system_instruction

    def _build_context_block(self, user_id: int) -> str:
        """Current time and pending reminders: changes with every message."""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        time_str = now_utc.strftime("%A, %Y-%m-%d %H:%M:%S UTC")
        system_instruction = f"Current System Date & Time:\n- Current UTC Time: {time_str}"

        user_tz_res = memory_manager.get_user_timezone(user_id)
        if user_tz_res and isinstance(user_tz_res, tuple) and len(user_tz_res) == 2:
            user_tz_obj, user_tz_name = user_tz_res
            now_local = now_utc.astimezone(user_tz_obj)
            local_time_str = now_local.strftime("%A, %Y-%m-%d %H:%M:%S")
            system_instruction += f"\n- User's Local Time: {local_time_str} ({user_tz_name})"
        else:
            system_instruction += "\n- User's Local Timezone: unknown, so treat their local time as UTC. Don't ask about it; just get on with the request."

        active_reminders = memory_manager.get_active_reminders(user_id)
        if active_reminders:
            rem_lines = []
            for r in active_reminders:
                line = f"- [ID {r['id']}] '{r['reminder_text']}' due at {r['trigger_at']} UTC"
                if user_tz_res and isinstance(user_tz_res, tuple) and len(user_tz_res) == 2:
                    try:
                        dt_naive = datetime.datetime.fromisoformat(r['trigger_at'])
                        dt_utc = dt_naive.replace(tzinfo=datetime.timezone.utc)
                        dt_local = dt_utc.astimezone(user_tz_res[0])
                        line += f" ({dt_local.strftime('%Y-%m-%d %H:%M')} {user_tz_res[1]})"
                    except Exception:
                        pass
                rem_lines.append(line)
            system_instruction += "\n\nActive Pending Reminders for User:\n" + "\n".join(rem_lines)

        return system_instruction

    def _collate_history(self, user_message: str, chat_history: List[Dict[str, str]]) -> List[Any]:
        from google.genai import types
        max_msgs = max(1, settings.MAX_CHAT_HISTORY_TURNS * 2)
        # Exclude current user_message (last element of chat_history) to format prior history as structured turns
        past_history = chat_history[:-1][-max_msgs:] if len(chat_history) > 1 else []

        contents: List[types.Content] = []

        if past_history:
            for msg in past_history:
                role = "user" if msg["role"] == "user" else "model"
                if contents and contents[-1].role == role:
                    contents[-1].parts.append(types.Part.from_text(text=msg["content"]))
                else:
                    contents.append(
                        types.Content(
                            role=role,
                            parts=[types.Part.from_text(text=msg["content"])]
                        )
                    )

            if contents and contents[0].role == "model":
                contents.pop(0)

        if contents and contents[-1].role == "user":
            contents[-1].parts.append(types.Part.from_text(text=user_message))
        else:
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=user_message)]
                )
            )
        
        return contents

    async def _execute_tools_and_synthesize(
        self,
        response: Any,
        contents: List[Any],
        config: Any,
        user_id: int,
        user_message: str
    ) -> tuple[str, List[Dict[str, Any]]]:
        from google.genai import types
        tool_calls = []
        reply_text = ""

        if hasattr(response, 'function_calls') and response.function_calls:
            function_response_parts = []
            for call in response.function_calls:
                args = dict(call.args) if hasattr(call, 'args') and call.args else {}
                args["user_id"] = user_id
                tool_calls.append({
                    "name": call.name,
                    "arguments": args
                })

                # Execute synchronous tools inline for Gemini 2nd turn collation & synthesis (excluding background Redis jobs)
                if call.name != "archive_media":
                    try:
                        tool_result = await tool_registry.execute_tool(call.name, args)
                        function_response_parts.append(
                            types.Part.from_function_response(
                                name=call.name,
                                response={"result": tool_result}
                            )
                        )
                    except Exception as exec_err:
                        logger.error(f"Error executing tool '{call.name}' for AI synthesis: {exec_err}")
                        function_response_parts.append(
                            types.Part.from_function_response(
                                name=call.name,
                                response={"result": {"status": "ERROR", "message": str(exec_err)}}
                            )
                        )

            # If tools were executed for synthesis, request a 2nd turn from Gemini to collate and generate text
            if function_response_parts:
                try:
                    contents.append(response.candidates[0].content)
                    contents.append(types.Content(role="user", parts=function_response_parts))

                    second_response = await asyncio.to_thread(
                        self.client.models.generate_content,
                        model=self.model_name,
                        contents=contents,
                        config=config
                    )

                    if hasattr(second_response, 'text') and second_response.text:
                        reply_text = second_response.text
                except Exception as second_err:
                    logger.error(f"Error during Gemini 2nd turn synthesis: {second_err}")

        # Extract response text if not set by 2nd turn
        if not reply_text:
            try:
                if hasattr(response, 'text') and response.text:
                    reply_text = response.text
            except Exception:
                reply_text = ""

        # Default text fallback only if no tool call and no text
        if not reply_text and not tool_calls:
            reply_text = "I'm on it."

        # Fast link extraction check if no tool call was returned
        if not tool_calls and any(k in user_message for k in ["youtube.com/", "youtu.be/", "vimeo.com/", "tiktok.com/"]):
            words = user_message.split()
            target_url = next((w for w in words if w.startswith("http://") or w.startswith("https://")), None)
            if target_url:
                tool_calls.append({
                    "name": "archive_media",
                    "arguments": {"url": target_url, "quality": "best", "category": "General", "cloud_target": "mega", "user_id": user_id}
                })

        return reply_text, tool_calls


    async def _fallback_rule_engine(self, user_message: str, memory_summary: str) -> Dict[str, Any]:
        words = user_message.split()
        target_url = next((w for w in words if w.startswith("http://") or w.startswith("https://")), None)

        if target_url:
            reply = f"I've picked up the link you sent ({target_url}). I'll get that downloaded, organized, and synced to your cloud storage for you."
            tool_calls = [{
                "name": "archive_media",
                "arguments": {
                    "url": target_url,
                    "quality": "best",
                    "category": "General",
                    "cloud_target": "mega"
                }
            }]
        else:
            reply = "Hello. I'm Blaine, your assistant. Send me any message or media link whenever you'd like."
            tool_calls = []

        return {
            "reply_text": reply,
            "tool_calls": tool_calls
        }
