import os
from typing import List, Optional

def _default_dir(path: str, fallback_relative: str) -> str:
    """Helper to use system path if writable, or fallback to relative project dir."""
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except (PermissionError, OSError):
        rel = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", fallback_relative))
        os.makedirs(rel, exist_ok=True)
        return rel

class Settings:
    # Telegram Bot
    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_ALLOWED_USERS: List[int] = [
        int(uid.strip()) for uid in os.getenv("TELEGRAM_ALLOWED_USERS", "").split(",") if uid.strip().isdigit()
    ]

    # AI / LLM Engine
    # LLM_PROVIDER: "gemini" (Google API) or "lmstudio" (any OpenAI-compatible server, e.g. LM Studio on the home Mac)
    LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
    # Optional second provider tried when the first one fails ("gemini" or empty for none)
    LLM_FALLBACK_PROVIDER: str = os.getenv("LLM_FALLBACK_PROVIDER", "").strip().lower()
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL_NAME: str = os.getenv("GEMINI_MODEL_NAME", "gemini-3.1-flash-lite")
    MAX_CHAT_HISTORY_TURNS: int = int(os.getenv("MAX_CHAT_HISTORY_TURNS", "4")) # Only send last 4 turns to AI

    # Local model (LM Studio's OpenAI-compatible server). From inside Docker on a Mac, use
    # http://host.docker.internal:1234/v1 to reach LM Studio running on the host.
    LLM_BASE_URL: str = os.getenv("LLM_BASE_URL", "http://localhost:1234/v1")
    LLM_MODEL: str = os.getenv("LLM_MODEL", "google/gemma-4-e4b-qat")
    LLM_API_KEY: str = os.getenv("LLM_API_KEY", "lm-studio")  # LM Studio ignores it unless auth is enabled
    LLM_TEMPERATURE: float = float(os.getenv("LLM_TEMPERATURE", "0.6"))
    # Thinking tokens count towards this, so leave room for them
    LLM_MAX_TOKENS: int = int(os.getenv("LLM_MAX_TOKENS", "4096"))
    LLM_TIMEOUT_SECONDS: float = float(os.getenv("LLM_TIMEOUT_SECONDS", "120"))
    LLM_MAX_TOOL_ROUNDS: int = int(os.getenv("LLM_MAX_TOOL_ROUNDS", "4"))
    # Retry (with thinking on) when a reply claims an action but no tool was called
    LLM_ACTION_GUARD: bool = os.getenv("LLM_ACTION_GUARD", "true").strip().lower() in ("1", "true", "yes", "on")
    # Thinking per channel: slower but more accurate. Voice is latency-sensitive, so off by default.
    LLM_THINKING_TELEGRAM: bool = os.getenv("LLM_THINKING_TELEGRAM", "true").strip().lower() in ("1", "true", "yes", "on")
    LLM_THINKING_VOICE: bool = os.getenv("LLM_THINKING_VOICE", "false").strip().lower() in ("1", "true", "yes", "on")

    def thinking_enabled(self, channel: str) -> bool:
        return bool(getattr(self, f"LLM_THINKING_{channel.upper()}", False))

    # Storage Paths & SQLite Database
    SCRATCH_DIR: str = os.getenv("SCRATCH_DIR", _default_dir("/var/blaine/scratch", "data/scratch"))
    ORGANIZED_DIR: str = os.getenv("ORGANIZED_DIR", _default_dir("/var/blaine/organized", "data/organized"))
    SQLITE_DB_PATH: str = os.getenv("SQLITE_DB_PATH", os.path.join(_default_dir("/var/blaine", "data"), "blaine.db"))

    # YT-DLP / YouTube Authentication Configuration
    YTDLP_COOKIES_PATH: str = os.getenv("YTDLP_COOKIES_PATH", "/var/blaine/cookies.txt")
    YTDLP_COOKIES_FROM_BROWSER: Optional[str] = os.getenv("YTDLP_COOKIES_FROM_BROWSER", None)

    # Cloud Remotes (Rclone names for MEGA S3 & Google Drive)
    MEGA_S3_REMOTE: str = os.getenv("MEGA_S3_REMOTE", "mega-s3:blaine-archives")
    GDRIVE_REMOTE: str = os.getenv("GDRIVE_REMOTE", "gdrive:BlaineMedia")

    # Redis Queue
    REDIS_HOST: str = os.getenv("REDIS_HOST", "redis")
    REDIS_PORT: int = int(os.getenv("REDIS_PORT", "6379"))

    # Web Search API (Brave Search)
    BRAVE_API_KEY: str = os.getenv("BRAVE_API_KEY", "")

settings = Settings()
