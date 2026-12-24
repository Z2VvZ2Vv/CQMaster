from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


LOCAL_PROVIDERS = {
    "llama.cpp": "http://localhost:8080/v1",
    "LM Studio": "http://localhost:1234/v1",
    "Ollama": "http://localhost:11434/v1",
}
HOSTED_PROVIDERS = {
    "OpenAI": "https://api.openai.com/v1",
    "Google Gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "OpenRouter": "https://openrouter.ai/api/v1",
    "Mistral AI": "https://api.mistral.ai/v1",
    "Groq": "https://api.groq.com/openai/v1",
}
PROVIDERS = {**LOCAL_PROVIDERS, **HOSTED_PROVIDERS}
DEFAULT_API = LOCAL_PROVIDERS["llama.cpp"]
DEFAULT_MODEL = ""
MAX_ANSWER_DELAY = 300
REASONING_MODES = ("auto", "low", "xhigh")
SESSION_REASONING_MODES = ("", *REASONING_MODES)
GOALS = {"goal": "Complete every module in the open course.",
         "auto": "Finish the open quiz and verify its result."}
LEGACY_GOALS = {
    "Valider tous les modules du parcours ouvert sur le site.": GOALS["goal"],
    "Terminer le QCM ouvert et constater son résultat.": GOALS["auto"],
}
DATA_DIR = Path(os.environ.get("CQMASTER_DATA_DIR") or
                Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CQMaster")


def web_url(value):
    value = value.strip()
    if "://" not in value:
        value = "https://" + value
    parts = urlsplit(value)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or any(char.isspace() or char == "\\" for char in parts.netloc)):
        raise ValueError("Enter a valid HTTP or HTTPS address without credentials.")
    if not origin(value):
        raise ValueError("Enter a valid host and port.")
    return value


def origin(value):
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return None
        host = parts.hostname.encode("idna").decode("ascii")
        return (parts.scheme, host, parts.port or (443 if parts.scheme == "https" else 80))
    except (ValueError, UnicodeError):
        return None


@dataclass
class Settings:
    api: str = DEFAULT_API
    model: str = DEFAULT_MODEL
    api_key: str = field(default="", repr=False)
    parallel_requests: int = 1
    reasoning: str = "auto"

    @property
    def base(self):
        address = web_url(self.api)
        parts = urlsplit(address)
        if parts.query or parts.fragment:
            raise ValueError("Enter the API address without query parameters or a fragment.")
        return address.rstrip("/") + ("/v1" if parts.path in {"", "/"} else "")

    @property
    def provider(self):
        try:
            base = self.base
        except ValueError:
            # Keep the settings editor accessible for malformed saved URLs.
            return "Custom"
        return next((name for name, url in PROVIDERS.items() if url == base), "Custom")

    @property
    def setup_error(self):
        if not self.model:
            return "Choose a vision model in AI settings before starting automation."
        if self.provider in HOSTED_PROVIDERS and not self.api_key:
            return f"Enter your {self.provider} API key in AI settings before starting automation."
        return ""


@dataclass
class Mission:
    name: str
    url: str
    mode: str = "goal"
    goal: str = GOALS["goal"]
    max_steps: int = 150
    extra_sites: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    answer_delay: int = 0
    login_origin: str = ""
    login_secret: str = field(default="", repr=False)
    reasoning: str = ""

    @property
    def batch_delay(self):
        return max(1, self.answer_delay)

    @property
    def scope(self):
        return {origin(web_url(url)) for url in [self.url, *self.extra_sites.split()]}

    def allows(self, url):
        location = origin(url)
        return location is not None and location in self.scope


def load_config():
    try:
        data = json.loads((DATA_DIR / "config.json").read_text(encoding="utf-8"))
        stored = data.get("settings", {})
        limit = stored.get("parallel_requests", 1)
        reasoning = stored.get("reasoning", "auto")
        settings = Settings(api=stored.get("api", DEFAULT_API), model=stored.get("model", DEFAULT_MODEL),
                            parallel_requests=limit if type(limit) is int and 1 <= limit <= 8 else 1,
                            reasoning=reasoning if reasoning in REASONING_MODES else "auto")
        missions = [Mission(**entry) for entry in data.get("missions", [])]
        for mission in missions:
            mission.goal = LEGACY_GOALS.get(mission.goal, mission.goal)
            if mission.reasoning not in SESSION_REASONING_MODES:
                mission.reasoning = ""
            if type(mission.answer_delay) is not int or not 0 <= mission.answer_delay <= MAX_ANSWER_DELAY:
                mission.answer_delay = 0
        if any(len(entry.id) != 32 or any(char not in "0123456789abcdef" for char in entry.id)
               for entry in missions):
            raise ValueError("Invalid session identifier.")
        return settings, missions
    except FileNotFoundError:
        return Settings(), []


def save_config(settings, missions):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    stored_settings = asdict(settings)
    stored_settings.pop("api_key")
    temporary = DATA_DIR / "config.tmp"
    temporary.write_text(json.dumps({"settings": stored_settings, "missions": [asdict(m) for m in missions]},
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(DATA_DIR / "config.json")
