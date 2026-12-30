"""Local Pi process, isolated AI history, runtime discovery and protected API keys."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unicodedata
import uuid

from PyQt6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, pyqtSignal

from .ai_images import HORDE_MODEL, HORDE_URL
from .agent_roles import SCHEMA_VERSION, default_role, migrate_file, child_capabilities


PI_VERSION = "0.73.1"
RESPONSE_STYLES = {
    'with_explanations': ('С пояснениями', 'Перед началом работы и при переходе к новому этапу кратко сообщай пользователю, что собираешься сделать и зачем. Между этапами сообщай существенные результаты. Не комментируй каждую мелочь. В конце кратко опиши результат и проверку.'),
    'without_explanations': ('Без пояснений', 'Выполняй задачу без промежуточных пояснений к действиям. В конце кратко сообщи результат и важные ограничения. Если без уточнения пользователя продолжить невозможно, задай вопрос.'),
}
THINKING_LEVELS = {"auto": "Авто", "off": "Выключены", "minimal": "Минимальный",
                   "low": "Низкий", "medium": "Средний", "high": "Высокий", "xhigh": "Очень высокий"}
PROVIDERS = {
    "openai": ("OpenAI — API", "OPENAI_API_KEY"),
    "openai-codex": ("OpenAI — аккаунт ChatGPT", ""),
    "anthropic": ("Anthropic", "ANTHROPIC_API_KEY"),
    "google": ("Google — API", "GEMINI_API_KEY"),
    "github-copilot": ("GitHub Copilot — аккаунт", ""),
    "lanmessenger-api": ("Совместимый API", "LANMESSENGER_AI_KEY"),
    "lanmessenger-images": ("Совместимый API — картинки", "LANMESSENGER_AI_KEY"),
    "ai-horde": ("AI Horde — бесплатные картинки", "AI_HORDE_API_KEY"),
    "cloudflare-images": ("Cloudflare — картинки, бесплатная квота", "CLOUDFLARE_API_TOKEN"),
}
AUTH_ENVIRONMENT = {
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_OAUTH_TOKEN", "GEMINI_API_KEY",
    "GOOGLE_API_KEY", "LANMESSENGER_AI_KEY", "GITHUB_TOKEN", "GH_TOKEN",
    "COPILOT_GITHUB_TOKEN", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "NODE_OPTIONS", "AI_HORDE_API_KEY", "CLOUDFLARE_API_TOKEN",
    "LANMESSENGER_MODEL_CONFIG", "LANMESSENGER_IMAGE_ACCOUNTS", "LANMESSENGER_SHELL",
}


def default_config():
    return {"provider": "openai-codex", "model": "", "endpoint": "", "runtime": "", "thinking": "auto",
            "response_style": "with_explanations", "image_account": "", "image_model": "",
            **{"instructions_" + key: prompt for key, (_label, prompt) in RESPONSE_STYLES.items()}}


def process_environment(overrides):
    environment = QProcessEnvironment.systemEnvironment()
    for name in AUTH_ENVIRONMENT:
        environment.remove(name)
    for name, value in overrides.items():
        environment.insert(name, value)
    return environment


def application_folder() -> str:
    if not getattr(sys, "frozen", False):
        return str(Path.cwd().resolve())
    executable = Path(sys.executable).resolve()
    if sys.platform == "darwin":
        for parent in executable.parents:
            if parent.suffix == ".app":
                return str(parent.parent)
    return str(executable.parent)


class JsonLines:
    def __init__(self, limit=32 * 1024 * 1024):
        self.buffer = b""
        self.limit = limit

    def feed(self, data: bytes) -> list[dict]:
        self.buffer += data
        if len(self.buffer) > self.limit:
            raise ValueError("Слишком большой ответ Pi")
        records = []
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                item = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Некорректный JSONL от Pi") from exc
            if not isinstance(item, dict):
                raise ValueError("Pi вернул не объект JSON")
            records.append(item)
        return records


class AIStore:
    def __init__(self, root: str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "state.json"
        if self.path.exists():
            migrated, _backup = migrate_file(self.path)
        else:
            migrated = None
        self.config = default_config()
        self.chats = []
        self.agent_links = {}
        self.files_plugin = {}
        self.audit = []
        self.profiles = []
        self.active_profile = "default"
        self.active_chat = ""
        migrated = None
        if self.path.exists():
            try:
                data = migrated or json.loads(self.path.read_text(encoding="utf-8"))
                self.config.update({k: str(v) for k, v in data["config"].items() if k in self.config})
                self.chats = data["chats"]
                role = data.get("role") or default_role()
                self.role = role
                for chat in self.chats:
                    chat.setdefault("role_id", role["role_id"])
                    chat.setdefault("role_version", role["role_version"])
                    chat.setdefault("prompt_revision", role["prompt_revision"])
                    chat.setdefault("policy_version", role["policy_version"])
                    chat.setdefault("role_snapshot", dict(role))
                self.active_chat = data.get("active_chat", "")
                if not isinstance(self.active_chat, str):
                    raise ValueError("Invalid active chat")
                if not isinstance(self.chats, list):
                    raise ValueError("Invalid chat list")
                for chat in self.chats:
                    if (not isinstance(chat.get("messages"), list)
                            or not all(isinstance(chat.get(field), str) and chat[field] for field in ("id", "title", "folder", "session"))
                            or not isinstance(chat.get("archived_messages", []), list)):
                        raise ValueError("Invalid chat")
                    was_running = bool(chat.get("running"))
                    if was_running:
                        chat["interrupted"] = True
                        chat["running"] = False
                    self.restore_outbox(chat)
                    for message in chat["messages"]:
                        if (was_running and isinstance(message, dict) and message.get("role") in ("assistant", "thinking", "tool")
                                and message.get("status") in ("queued", "running")):
                            message.update(status="interrupted", end_cause="restart")
                        if (isinstance(message, dict) and message.get("role") == "image_activity"
                                and message.get("status") in ("submitting", "queued", "processing")):
                            message["status"] = "interrupted"
                            message["text"] = message.get("model", "") + " · Последний статус не подтверждён после запуска."
                chat_ids = {chat["id"] for chat in self.chats}
                links = data.get("agent_links", [])
                for link in links if isinstance(links, list) else []:
                    if (isinstance(link, dict) and isinstance(link.get("id"), str)
                            and isinstance(link.get("source"), str) and isinstance(link.get("target"), str)
                            and link["source"] in chat_ids and link["target"] in chat_ids
                            and link["source"] != link["target"]
                            and link.get("status") in ("waiting", "completed", "failed", "timeout", "stopped", "interrupted")
                            and isinstance(link.get("question"), str)):
                        if link.get("status") == "waiting":
                            link["status"] = "interrupted"
                        self.agent_links[link["id"]] = link
                self.audit = data.get("audit", []) if isinstance(data.get("audit", []), list) else []
                files = data.get("files_plugin")
                file_fields = ("package", "folder", "fingerprint", "grant")
                if isinstance(files, dict) and all(isinstance(files.get(key), str) and files[key] for key in file_fields):
                    self.files_plugin = {key: files[key] for key in file_fields}
                self.profiles = data.get("profiles", [])
                self.active_profile = data.get("active_profile", "default")
                if not isinstance(self.profiles, list):
                    raise ValueError("Invalid profile list")
                seen = set()
                for profile in self.profiles:
                    profile_id = profile["id"]
                    if (profile_id != "default" and str(uuid.UUID(profile_id)) != profile_id) or profile_id in seen:
                        raise ValueError("Invalid profile identity")
                    if not isinstance(profile["name"], str) or not profile["name"].strip() or not isinstance(profile["config"], dict):
                        raise ValueError("Invalid profile")
                    profile["config"] = {**default_config(), **{k: str(v) for k, v in profile["config"].items() if k in self.config}}
                    for field, required in (("models", ("id", "provider")), ("api_models", ("id",))):
                        models = profile.get(field, [])
                        if (not isinstance(models, list) or any(not isinstance(m, dict)
                                or not all(isinstance(m.get(k), str) and m[k] for k in required)
                                or not isinstance(m.get("owner", ""), str) for m in models)):
                            raise ValueError("Invalid model catalog")
                    seen.add(profile_id)
                if self.profiles:
                    selected = next(p for p in self.profiles if p["id"] == self.active_profile)
                    self.config.update({k: str(v) for k, v in selected["config"].items() if k in self.config})
            except (ValueError, KeyError, TypeError, AttributeError, StopIteration) as exc:
                raise ValueError(f"Не удалось прочитать историю ИИ: {self.path}. Файл сохранён без изменений.") from exc
        if not hasattr(self, "role"):
            self.role = default_role()
        if not self.profiles:
            self.profiles = [{"id": "default", "name": "Основной", "config": dict(self.config)}]
            self.active_profile = "default"
        self.ensure_horde_profile()

    def ensure_horde_profile(self):
        profile = next((p for p in self.profiles if p["config"]["provider"] == "ai-horde"), None)
        if profile is None:
            profile_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://aihorde.net/lanmessenger/default-images"))
            if any(p["id"] == profile_id for p in self.profiles):
                profile_id = str(uuid.uuid4())
            profile = {"id": profile_id, "name": "Картинки бесплатно — AI Horde",
                       "config": {**default_config(), "provider": "ai-horde", "model": HORDE_MODEL, "endpoint": HORDE_URL},
                       "api_models": [{"id": HORDE_MODEL, "owner": "AI Horde"}]}
            self.profiles.append(profile)
        for name, fallback in (("model", HORDE_MODEL), ("endpoint", HORDE_URL)):
            if not profile["config"].get(name, "").strip():
                profile["config"][name] = fallback
                if profile["id"] == self.active_profile:
                    self.config[name] = fallback
        return profile

    def profile_root(self, profile_id=None):
        root = self.root
        if (profile_id or self.active_profile) != "default":
            root = root / "profiles" / (profile_id or self.active_profile)
        if profile_id is None:
            root.mkdir(parents=True, exist_ok=True)
        return root

    def select_profile(self, profile_id):
        selected = next(p for p in self.profiles if p["id"] == profile_id)
        self.save()
        self.active_profile = profile_id
        self.config = {**default_config(), **selected["config"]}
        self.save()

    def add_profile(self, name):
        name = name.strip()
        if not name or len(name) > 80:
            raise ValueError("Название аккаунта должно содержать от 1 до 80 символов")
        self.save()
        config = default_config()
        for key in ("provider", "runtime"):
            config[key] = self.config[key]
        profile = {"id": str(uuid.uuid4()), "name": name, "config": config}
        self.profiles.append(profile)
        return profile

    @staticmethod
    def restore_outbox(chat):
        if not isinstance(chat.get("draft"), str):
            chat["draft"] = ""
        stored = chat.get("outbox")
        restored = {}
        if isinstance(stored, dict):
            for request_id, entry in stored.items():
                if not isinstance(entry, dict) or not isinstance(entry.get("text"), str) or not entry["text"].strip():
                    continue
                status = entry.get("status")
                if status == "rejected":
                    restored_status = "rejected"
                elif status in ("queued", "redirecting", "restored"):
                    restored_status = "restored"
                elif status in ("steering", "sending", "unknown"):
                    restored_status = "unknown"
                else:
                    continue
                recovered = {"text": entry["text"], "status": restored_status}
                if chat.get("mode") == "text" and entry.get("kind") == "plain_text":
                    recovered["kind"] = "plain_text"
                    selection = entry.get("selection")
                    if isinstance(selection, dict):
                        fields = {"profile_id": str, "provider": str, "endpoint": str, "model": str,
                                  "answers": int, "requires_key": bool}
                        recovered["selection"] = {key: selection[key] for key, value_type in fields.items()
                                                  if type(selection.get(key)) is value_type}
                    if isinstance(entry.get("attempt"), str):
                        recovered["attempt"] = entry["attempt"]
                restored[request_id] = recovered
        chat["outbox"] = restored
        if restored:
            chat["messages"][:] = [message for message in chat["messages"] if not (
                isinstance(message, dict) and message.get("role") == "user" and message.get("id") in restored)]

    def new_chat(self, folder: str, mode="agent") -> dict:
        chat_id = str(uuid.uuid4())
        sessions = self.root / "sessions"
        sessions.mkdir(exist_ok=True)
        chat = {"id": chat_id, "folder": str(Path(folder).resolve()), "title": "Новый чат", "mode": mode,
                "role_id": self.role["role_id"], "role_version": self.role["role_version"],
                "prompt_revision": self.role["prompt_revision"], "policy_version": self.role["policy_version"],
                "role_snapshot": dict(self.role),
                "capabilities": list(self.role["capabilities"]),
                "delegated_capabilities": list(self.role["delegated_capabilities"]),
                "session": str(sessions / f"{chat_id}.jsonl"), "messages": [],
                "ai_selection": {"profile_id": self.active_profile, "model": self.config["model"]},
                 "running": False, "interrupted": False, "last_activity": time.time(), "draft": "", "outbox": {}}
        self.chats.insert(0, chat)
        self.active_chat = chat_id
        self.save()
        return chat

    def audit_event(self, event, **details):
        self.audit.append({"id": str(uuid.uuid4()), "time": time.time(), "event": event, **details})
        self.audit = self.audit[-1000:]
        self.save()

    def rename_chat(self, chat_id, title):
        chat = next((c for c in self.chats if c["id"] == chat_id), None)
        if chat is None:
            raise ValueError("ИИ-чат не найден.")
        if not isinstance(title, str) or any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in title):
            raise ValueError("Название должно быть одной строкой без управляющих символов.")
        title = title.strip()
        if not 1 <= len(title) <= 80:
            raise ValueError("Название должно содержать от 1 до 80 символов.")
        previous = {key: chat[key] for key in ("title", "title_custom") if key in chat}
        chat.update(title=title, title_custom=True)
        try:
            self.save()
        except OSError:
            chat.pop("title_custom", None)
            chat.update(previous)
            raise ValueError("Не удалось сохранить название чата.") from None
        return chat

    def rename_agent_chat(self, caller, chat_id, title):
        # Ownership follows stored delegation, not the most recent ask_agent link.
        if caller is None or not any(chat is caller for chat in self.chats):
            raise ValueError("Вызывающий ИИ-чат не определён.")
        target = next((chat for chat in self.chats if chat["id"] == chat_id), None)
        if target is None or (target is not caller and not (
                target.get("delegated") is True and target.get("parent_chat_id") == caller["id"])):
            raise ValueError("Можно переименовать только свой или непосредственно подчинённый ИИ-чат.")
        return self.rename_chat(target["id"], title)

    def save(self):
        for profile in self.profiles:
            if profile["id"] == self.active_profile:
                profile["config"] = dict(self.config)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"schema_version": SCHEMA_VERSION, "role": self.role,
                                         "config": self.config, "chats": self.chats, "profiles": self.profiles,
                                         "audit": self.audit[-1000:],
                                         "agent_links": list(self.agent_links.values()),
                                         "files_plugin": self.files_plugin,
                                         "active_profile": self.active_profile, "active_chat": self.active_chat}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)


class KeyVault:
    """DPAPI on Windows; session-only credentials on other platforms."""
    def __init__(self, root: Path):
        self.path = root / "api-key.dpapi"

    @staticmethod
    def _crypt(raw: bytes, decrypt=False) -> bytes:
        class Blob(ctypes.Structure):
            _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_ubyte))]
        buffer = ctypes.create_string_buffer(raw)
        source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
        output = Blob()
        dll = ctypes.windll.crypt32
        if decrypt:
            ok = dll.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
        else:
            ok = dll.CryptProtectData(ctypes.byref(source), "LANMessenger AI", None, None, None, 1, ctypes.byref(output))
        if not ok:
            raise OSError("Не удалось защитить API-ключ средствами Windows")
        try:
            return ctypes.string_at(output.data, output.size)
        finally:
            ctypes.windll.kernel32.LocalFree(output.data)

    def save(self, provider: str, key: str):
        if sys.platform != "win32":
            raise OSError("На этой системе ключ доступен только до выхода")
        self.path.write_bytes(self._crypt(json.dumps({"provider": provider, "key": key}).encode()))

    def load(self) -> dict:
        if sys.platform != "win32" or not self.path.exists():
            return {}
        try:
            return json.loads(self._crypt(self.path.read_bytes(), True))
        except (OSError, ValueError, UnicodeError):
            return {}

    def clear(self):
        self.path.unlink(missing_ok=True)


def runtime_command(configured: str = "") -> tuple[str, list[str], Path]:
    """Resolve node and the actual JS entry, never execute a .cmd through a shell."""
    from .ai_installer import runtime_folder
    managed = runtime_folder()
    node = str(managed / 'node/node.exe') if (managed / 'node/node.exe').is_file() else shutil.which("node")
    if not node:
        raise ValueError("Не найдены компоненты ИИ. Нажмите «Установить компоненты ИИ» во вкладке ИИ.")
    candidates = []
    if configured.strip():
        selected = Path(configured.strip()).expanduser()
        candidates.extend([selected / "dist" / "cli.js", selected / "node_modules/@mariozechner/pi-coding-agent/dist/cli.js", selected])
    candidates.append(managed / 'node_modules/@mariozechner/pi-coding-agent/dist/cli.js')
    home = Path(application_folder())
    for base in (home, Path(__file__).resolve().parents[2], Path(os.environ.get("APPDATA", str(Path.home()))) / "npm"):
        candidates.extend([base / "ai-runtime/node_modules/@mariozechner/pi-coding-agent/dist/cli.js",
                           base / "dist/ai-runtime/node_modules/@mariozechner/pi-coding-agent/dist/cli.js",
                           base / "node_modules/@mariozechner/pi-coding-agent/dist/cli.js"])
    pi = shutil.which("pi")
    if pi:
        candidates.append(Path(pi).parent / "node_modules/@mariozechner/pi-coding-agent/dist/cli.js")
    for candidate in candidates:
        if candidate.is_file() and candidate.name == "cli.js":
            return node, [str(candidate.resolve())], candidate.resolve().with_name("index.js")
    raise ValueError("Не найден Pi. Нажмите «Установить компоненты ИИ» или укажите папку установленного Pi в подключении.")


def rpc_command(configured=""):
    program, _args, module = runtime_command(configured)
    return program, [str(Path(__file__).with_name("ai_rpc.mjs")), str(module)], module


def api_conversation_id(chat_id: str) -> str:
    try:
        return str(uuid.UUID(chat_id))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"lanmessenger:chat:{chat_id}"))


def prepare_environment(root: Path, config: dict, key: str, *, chat_id: str = "") -> dict:
    from .ai_installer import managed_shell, runtime_environment
    agent = root / "pi"
    agent.mkdir(exist_ok=True)
    if sys.platform == "win32":
        shell = managed_shell()
        if not shell.is_file():
            shell = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        if not shell.exists() and not shutil.which("bash"):
            raise ValueError("Не найден Git Bash. Нажмите «Установить компоненты ИИ» во вкладке ИИ.")
        if shell.is_file():
            settings_path = agent / 'settings.json'
            settings = json.loads(settings_path.read_text(encoding='utf-8')) if settings_path.exists() else {}
            settings['shellPath'] = str(shell)
            settings_path.write_text(json.dumps(settings), encoding='utf-8')
    auth_path = agent / "auth.json"
    if key and auth_path.exists():
        try:
            stored = json.loads(auth_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise ValueError("Не удалось прочитать подключённый аккаунт Pi") from exc
        if config["provider"] in stored:
            raise ValueError("Для использования API-ключа сначала нажмите «Выйти из аккаунта» у этого провайдера: сохранённый аккаунт Pi имеет приоритет.")
    env = {"PI_CODING_AGENT_DIR": str(agent), **runtime_environment()}
    if sys.platform == "win32" and shell.is_file():
        env["LANMESSENGER_SHELL"] = str(shell)
    variable = PROVIDERS.get(config["provider"], ("", ""))[1]
    if key and variable:
        env[variable] = key
    if config["provider"] == "lanmessenger-api":
        from urllib.parse import urlsplit
        endpoint = config.get("endpoint", "").strip().rstrip("/")
        parsed = urlsplit(endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("Укажите HTTP(S)-адрес совместимого API, например https://server/v1")
        model = config.get("model", "").strip()
        if not model:
            raise ValueError("Укажите идентификатор модели")
        thinking = config.get("thinking", "auto")
        if thinking not in THINKING_LEVELS:
            raise ValueError("Неизвестный уровень размышлений")
        model_definition = {"id": model, "name": model, "input": ["text", "image"],
                            "reasoning": False, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                            "contextWindow": 128000, "maxTokens": 16384}
        if thinking != "auto":
            model_definition.update(reasoning=True, thinkingLevelMap={"off": "none", "xhigh": "xhigh"})
        models = {"providers": {"lanmessenger-api": {"baseUrl": endpoint, "api": "openai-completions",
                  "apiKey": "LANMESSENGER_AI_KEY", "authHeader": True,
                  "models": [model_definition]}}}
        (agent / "models.json").write_text(json.dumps(models), encoding="utf-8")
        provider = models["providers"]["lanmessenger-api"]
        if chat_id:
            provider["headers"] = {"X-Conversation-Id": api_conversation_id(chat_id)}
        env["LANMESSENGER_MODEL_CONFIG"] = json.dumps(provider)
    return env


class PiProcess(QObject):
    received = pyqtSignal(dict)
    error = pyqtSignal(str)
    busy_changed = pyqtSignal(bool)
    ready_changed = pyqtSignal(bool)
    context_usage = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.started.connect(self._started)
        self.process.readyReadStandardOutput.connect(self._read)
        self.process.readyReadStandardError.connect(self._read_stderr)
        self.process.errorOccurred.connect(self._process_error)
        self.process.finished.connect(self._finished)
        self.ready = self.busy = False
        self._closing = False
        self._parser = JsonLines()
        self._stderr = ""
        self._secrets = []
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._timeout)
        self._stopping = False
        self._abort_request = None
        self._replacement = None

    def start(self, program: str, args: list[str], cwd: str, env: dict):
        self.shutdown()
        self._launch(program, args, cwd, env)

    def replace_idle(self, program, args, cwd, env):
        if self.busy or self.process.state() != QProcess.ProcessState.Running:
            raise RuntimeError("Агент должен быть свободен для смены набора инструментов.")
        self._replacement = (program, args, cwd, env)
        self._closing = True
        self._deadline.stop()
        self._set_ready(False)
        self.process.kill()

    def _launch(self, program, args, cwd, env):
        self._closing = False
        self._parser = JsonLines()
        self._stderr = ""
        self._stopping = False
        self._abort_request = None
        self._secrets = [v for k, v in env.items() if "KEY" in k and v]
        environment = process_environment(env)
        self.process.setProcessEnvironment(environment)
        self.process.setWorkingDirectory(cwd)
        self.process.start(program, args)
        self._deadline.start(30000)

    def _started(self):
        # Pi can emit agent_end before automatic retry/compaction continues.
        self.command({"type": "set_auto_retry", "enabled": False})

    def command(self, value: dict):
        if self.process.state() != QProcess.ProcessState.Running:
            raise RuntimeError("Pi не запущен")
        if value.get("type") == "get_messages":
            self._deadline.start(15000)
        self.process.write((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))

    def send_prompt(self, text: str, images=None, request_id=None):
        if not self.ready or self.busy:
            raise RuntimeError("Дождитесь готовности или остановки агента")
        self._set_busy(True)
        self._stopping = False
        self.command({"id": request_id or str(uuid.uuid4()), "type": "prompt", "message": text, **({"images": images} if images else {})})
        self._deadline.start(45000)

    def steer(self, request_id: str, text: str):
        if not self.ready or not self.busy or self._stopping:
            raise RuntimeError("Агент уже не принимает дополнения. Отправьте сообщение новым запросом.")
        self.command({"id": request_id, "type": "steer", "message": text})

    def abort(self, request_id=None):
        if self.busy and not self._stopping:
            self.command({"type": "abort", **({"id": request_id} if request_id else {})})
            self._stopping = True
            self._abort_request = request_id
            self._deadline.start(5000)

    def _set_busy(self, value):
        if self.busy != value:
            self.busy = value
            self.busy_changed.emit(value)

    def _set_ready(self, value):
        if self.ready != value:
            self.ready = value
            self.ready_changed.emit(value)

    def redact(self, text):
        for key in self._secrets:
            text = text.replace(key, "<ключ скрыт>")
        return text

    def _read(self):
        chunk = bytes(self.process.readAllStandardOutput())
        if self._closing:
            return
        try:
            records = self._parser.feed(chunk)
        except ValueError as exc:
            self.error.emit(str(exc))
            self.shutdown()
            return
        for record in records:
            if self._closing:
                return
            kind = record.get("type")
            if kind == "response" and record.get("command") != "steer":
                command = record.get("command")
                if command == "abort" and self._abort_request and record.get("id") == self._abort_request:
                    self._abort_request = None
                    self._stopping = False
                    self._deadline.stop()
                    self.received.emit(record)
                    continue
                if not record.get("success", False):
                    self._deadline.stop()
                    self._set_busy(False)
                    if command == "prompt":
                        self.received.emit(record)
                    self.error.emit(self.redact(str(record.get("error", "Ошибка Pi"))))
                    if command == "prompt":
                        continue
                elif command == "set_auto_retry":
                    self.command({"type": "set_auto_compaction", "enabled": False})
                elif command == "set_auto_compaction":
                    self.command({"type": "get_state"})
                elif command == "get_state":
                    self._deadline.stop()
                    self._set_ready(True)
                    # Pi's authoritative context accounting is exposed by this RPC command.
                    self.command({"id": str(uuid.uuid4()), "type": "get_session_stats"})
                elif command == "get_session_stats":
                    self._deadline.stop()
                    self.context_usage.emit(record.get("data", {}).get("contextUsage"))
                elif command == "get_messages":
                    self._deadline.stop()
                elif command == "prompt" and not self._stopping:
                    self._deadline.stop()
            elif kind == "agent_end":
                if not self._abort_request:
                    self._deadline.stop()
                    self._stopping = False
                self._set_busy(False)
            elif kind == "agent_start" and not self._stopping:
                self._deadline.stop()
            self.received.emit(record)

    def _read_stderr(self):
        self._stderr = (self._stderr + bytes(self.process.readAllStandardError()).decode("utf-8", "replace"))[-4000:]

    def _process_error(self, _error):
        if not self._closing:
            self._deadline.stop()
            self._set_ready(False)
            self._set_busy(False)
            self.error.emit(self.redact(self.process.errorString()))

    def _finished(self, code, _status):
        self._read_stderr()
        self._deadline.stop()
        self._set_ready(False)
        self._set_busy(False)
        replacement, self._replacement = self._replacement, None
        if replacement is not None:
            self._launch(*replacement)
            return
        if not self._closing:
            detail = self.redact(self._stderr.strip())
            self.error.emit(f"Pi завершился (код {code}). {detail}".strip())

    def _timeout(self):
        message = "Остановка Pi превысила время ожидания; процесс завершён." if self._stopping else "Pi не подтвердил команду за отведённое время."
        self.shutdown()
        self.error.emit(message)

    def shutdown(self):
        self._closing = True
        self._replacement = None
        self._deadline.stop()
        self._abort_request = None
        if self.process.state() != QProcess.ProcessState.NotRunning:
            if self.busy:
                try:
                    self.command({"type": "abort"})
                except RuntimeError:
                    pass
            pid = self.process.processId()
            if sys.platform == "win32" and pid:
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                                   creationflags=subprocess.CREATE_NO_WINDOW, timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self.process.kill()
            self.process.waitForFinished(2000)
        self._set_ready(False)
        self._set_busy(False)


def auth_helper_path() -> Path:
    return Path(__file__).with_name("ai_auth.mjs")
