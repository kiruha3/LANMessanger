import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, pyqtSignal

from .ai import JsonLines
from .ai_installer import runtime_folder


FILES_PACKAGE = "@modelcontextprotocol/server-filesystem"
FILES_VERSION = "1.0.0"
FILES_TOOL = "list_directory"
FILES_AGENT_TOOL = "mcp_files_list_directory"
FILES_ENTRY = "dist/index.js"
PROTOCOLS = ("2025-03-26", "2025-06-18", "2025-11-25")
FRAME_LIMIT = 1024 * 1024
RESULT_LIMIT = 12000


@dataclass(frozen=True)
class FilesPlugin:
    program: str
    entry: str
    folder: str
    fingerprint: str

    @property
    def package(self):
        return str(Path(self.entry).parent.parent)


def load_files_plugin(package, folder, program=None):
    package = Path(package).resolve(strict=True)
    folder = Path(folder).resolve(strict=True)
    if not package.is_dir() or not folder.is_dir():
        raise ValueError("Выберите папку пакета Files и папку для просмотра.")
    manifest_path = package / "package.json"
    entry = (package / FILES_ENTRY).resolve(strict=True)
    if not entry.is_relative_to(package) or not entry.is_file():
        raise ValueError("Точка входа Files должна находиться внутри выбранного пакета.")
    if manifest_path.stat().st_size > FRAME_LIMIT or entry.stat().st_size > FRAME_LIMIT:
        raise ValueError("Манифест или точка входа MCP слишком велики.")
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    if (not isinstance(manifest, dict) or manifest.get("name") != FILES_PACKAGE
            or manifest.get("version") != FILES_VERSION
            or manifest.get("bin") != {"mcp-server-filesystem": FILES_ENTRY}):
        raise ValueError(f"Выберите установленный пакет {FILES_PACKAGE}@{FILES_VERSION}.")
    if not program:
        managed = runtime_folder() / "node" / "node.exe"
        program = str(managed) if managed.is_file() else shutil.which("node")
    if not program:
        raise ValueError("Node.js не найден. Установите компоненты ИИ или настройте Node.js.")
    node = Path(program).resolve(strict=True)
    if not node.is_file():
        raise ValueError("Путь Node.js не указывает на исполняемый файл.")
    digest = hashlib.sha256(json.dumps([str(node), str(entry), str(folder)]).encode())
    digest.update(manifest_bytes)
    digest.update(entry.read_bytes())
    return FilesPlugin(str(node), str(entry), str(folder), digest.hexdigest())


class McpStdioClient(QObject):
    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.status = "offline"
        self.detail = ""
        self.tools = ()
        self._process = None
        self._plugin = None
        self._pending = {}
        self._waiting = []
        self._next_id = 0
        self._startup = QTimer(self)
        self._startup.setSingleShot(True)
        self._startup.timeout.connect(lambda: self._fail("Сервер MCP не подтвердил подключение вовремя."))

    def _set_status(self, status, detail=""):
        self.status, self.detail = status, detail
        self.changed.emit()

    def connect_plugin(self, plugin):
        if self._process and self._plugin == plugin:
            return
        self.close()
        self._plugin = plugin
        self._parser = JsonLines(FRAME_LIMIT)
        process = self._process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        minimal = QProcessEnvironment()
        for name in ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR"):
            if environment.contains(name):
                minimal.insert(name, environment.value(name))
        process.setProcessEnvironment(minimal)
        process.setWorkingDirectory(str(Path(plugin.entry).parent))
        process.started.connect(lambda: self._initialize(process))
        process.readyReadStandardOutput.connect(lambda: self._read(process))
        process.readyReadStandardError.connect(process.readAllStandardError)
        process.errorOccurred.connect(lambda _: self._exited(process))
        process.finished.connect(lambda *_: self._exited(process))
        self._set_status("connecting")
        self._startup.start(10000)
        process.start(plugin.program, [plugin.entry, plugin.folder])

    def _initialize(self, process):
        if self._process is process:
            self._request("initialize", {"protocolVersion": PROTOCOLS[-1], "capabilities": {},
                                         "clientInfo": {"name": "LAN Messenger", "version": "1"}}, self._initialized)

    def _initialized(self, result, error):
        capabilities = result.get("capabilities")
        if (error or result.get("protocolVersion") not in PROTOCOLS or not isinstance(capabilities, dict)
                or not isinstance(capabilities.get("tools"), dict)):
            self._fail(error or "Сервер MCP не поддерживает нужную версию протокола или список инструментов.")
            return
        self._write({"method": "notifications/initialized"})
        self._list_tools({}, {})

    def _list_tools(self, tools, cursors, cursor=None):
        def listed(result, error):
            entries = result.get("tools")
            if error or not isinstance(entries, list) or len(entries) + len(tools) > 128:
                self._fail(error or "Некорректный список инструментов MCP.")
                return
            for entry in entries:
                name = entry.get("name") if isinstance(entry, dict) else None
                if not isinstance(name, str) or not (0 < len(name) <= 128) or name in tools:
                    self._fail("Некорректное имя инструмента MCP.")
                    return
                tools[name] = entry
            next_cursor = result.get("nextCursor")
            if next_cursor:
                if not isinstance(next_cursor, str) or next_cursor in cursors or len(cursors) >= 7:
                    self._fail("Сервер MCP вернул слишком много страниц или повторил курсор.")
                    return
                cursors[next_cursor] = True
                self._list_tools(tools, cursors, next_cursor)
                return
            schema = tools.get(FILES_TOOL, {}).get("inputSchema")
            properties = schema.get("properties") if isinstance(schema, dict) else None
            path = properties.get("path") if isinstance(properties, dict) else None
            if not isinstance(path, dict) or path.get("type") != "string" or schema.get("type") != "object":
                self._fail("Сервер MCP не предоставляет совместимый инструмент list_directory.")
                return
            self.tools = tuple(tools)
            self._startup.stop()
            waiting, self._waiting = self._waiting, []
            self._set_status("ready")
            for owner, folder, callback in waiting:
                if self.status == "ready":
                    self._list_directory(owner, folder, callback)
                else:
                    callback({"error": "Соединение MCP закрыто."})

        self._request("tools/list", {"cursor": cursor} if cursor else {}, listed)

    def _write(self, message):
        process = self._process
        if process and process.state() == QProcess.ProcessState.Running:
            process.write((json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n").encode())

    def _request(self, method, params, callback, owner=None):
        self._next_id += 1
        request_id = self._next_id
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self._complete(request_id, {}, "Сервер MCP не ответил вовремя."))
        self._pending[request_id] = (timer, owner, callback)
        timer.start(30000 if owner is not None else 10000)
        self._write({"id": request_id, "method": method, "params": params})

    def _complete(self, request_id, result, error=""):
        pending = self._pending.pop(request_id, None)
        if pending:
            timer, _owner, callback = pending
            timer.stop()
            timer.deleteLater()
            callback(result, error)

    def _read(self, process):
        if process is not self._process:
            return
        try:
            records = self._parser.feed(bytes(process.readAllStandardOutput()))
        except ValueError:
            self._fail("Сервер MCP вернул некорректное сообщение JSON-RPC.")
            return
        for record in records:
            if process is not self._process:
                return
            request_id = record.get("id")
            if type(request_id) is not int or request_id not in self._pending:
                continue
            result = record.get("result")
            if record.get("jsonrpc") != "2.0" or not isinstance(result, dict):
                error = record.get("error")
                message = error.get("message") if isinstance(error, dict) else None
                self._complete(request_id, {}, str(message or "Некорректный ответ MCP.")[:600])
            else:
                self._complete(request_id, result)

    def list_directory(self, plugin, path, owner, callback):
        if not isinstance(path, str) or not path or len(path) > 4096:
            callback({"error": "Укажите путь к папке строкой. Для выбранной папки используйте точку."})
            return
        try:
            folder = Path(plugin.folder)
            location = (folder / path).resolve(strict=True)
            if not location.is_relative_to(folder) or not location.is_dir():
                raise ValueError()
        except (OSError, ValueError, RuntimeError):
            callback({"error": "Папка недоступна или находится за пределами разрешённой папки Files."})
            return
        if len(self._waiting) + len(self._pending) >= 32:
            callback({"error": "Слишком много одновременных запросов к Files."})
            return
        self.connect_plugin(plugin)
        if self.status == "ready":
            self._list_directory(owner, str(location), callback)
        elif self.status == "connecting":
            self._waiting.append((owner, str(location), callback))
        else:
            callback({"error": self.detail or "Сервер MCP недоступен."})

    def _list_directory(self, owner, folder, callback):
        def completed(result, error):
            content = result.get("content")
            if error:
                callback({"error": error})
                return
            if not isinstance(content, list) or any(not isinstance(item, dict) or item.get("type") != "text"
                                                   or not isinstance(item.get("text"), str) for item in content):
                callback({"error": "Files вернул неподдерживаемый тип результата."})
                return
            text = "\n".join(item["text"] for item in content)
            if len(text) > RESULT_LIMIT:
                text = text[:RESULT_LIMIT] + "\n… Результат сокращён."
            callback({"error" if result.get("isError") else "text": text or ("Ошибка Files." if result.get("isError") else "")})

        self._request("tools/call", {"name": FILES_TOOL, "arguments": {"path": folder}}, completed, owner)

    def cancel_owner(self, owner):
        waiting = []
        for entry in self._waiting:
            if entry[0] == owner:
                entry[2]({"error": "Вызов Files отменён."})
            else:
                waiting.append(entry)
        self._waiting = waiting
        for request_id, (_timer, request_owner, _callback) in list(self._pending.items()):
            if request_owner == owner:
                self._complete(request_id, {}, "Вызов Files отменён.")

    def _exited(self, process):
        if process is self._process:
            self._fail("Процесс MCP завершился или не запустился.")

    def _fail(self, error):
        self.close(error)

    def close(self, error=""):
        process, self._process = self._process, None
        self._plugin = None
        self._startup.stop()
        self.tools = ()
        waiting, self._waiting = self._waiting, []
        if process:
            if process.state() == QProcess.ProcessState.NotRunning:
                process.deleteLater()
            else:
                process.finished.connect(process.deleteLater)
                process.kill()
        self._set_status("error" if error else "offline", error)
        for _owner, _folder, callback in waiting:
            callback({"error": error or "Соединение MCP закрыто."})
        for request_id, (timer, owner, _callback) in list(self._pending.items()):
            if owner is not None:
                self._complete(request_id, {}, error or "Соединение MCP закрыто.")
            else:
                self._pending.pop(request_id, None)
                timer.stop()
                timer.deleteLater()
