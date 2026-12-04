from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea,
                            QVBoxLayout, QWidget)

from ..core.ai_mcp import FILES_PACKAGE, FILES_TOOL, FILES_VERSION, load_files_plugin
from ..core.ai_plugins import PLUGINS
from . import theme


def panel_title(text):
    label = QLabel(text)
    label.setStyleSheet("font-size: 18px; font-weight: bold;")
    label.setWordWrap(True)
    return label


class AIPluginCatalog(QWidget):
    configure = pyqtSignal(str)
    open_chat_tools = pyqtSignal()

    def __init__(self, parent=None, files_owner=None):
        super().__init__(parent)
        self.files_owner = files_owner
        self.selected = None
        self._adding_files = False
        self.entries = dict(PLUGINS)
        if files_owner is not None:
            self.entries["files"] = ("Files", "Чтение списка файлов из выбранной папки", "Внешние", (FILES_TOOL,))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(16)
        colors = theme.bubbles()
        panel = "#202a35" if theme.current() == "dark" else "#f4f7fa"
        self.setStyleSheet(f"QFrame[pluginPanel=true] {{ background: {panel}; border: 1px solid {colors['in']}; border-radius: 9px; }}")

        navigation = QFrame()
        navigation.setProperty("pluginPanel", True)
        navigation.setFixedWidth(180)
        nav = QVBoxLayout(navigation)
        nav.addWidget(panel_title("Плагины"))
        self.filters = {}
        categories = ("Каталог", "Изображения", "Чаты")
        if files_owner is not None:
            categories += ("Внешние",)
        for category in categories:
            button = QPushButton(category)
            button.setCheckable(True)
            button.clicked.connect(lambda _checked, current=category: self._filter(current))
            self.filters[category] = button
            nav.addWidget(button)
        if files_owner is not None:
            self.add_mcp_btn = QPushButton("Подключить MCP…")
            self.add_mcp_btn.clicked.connect(self._open_files_setup)
            nav.addWidget(self.add_mcp_btn)
        nav.addStretch(1)
        nav.addWidget(QLabel(f"Встроено: {len(PLUGINS)}"))
        layout.addWidget(navigation)

        center = QVBoxLayout()
        center.addWidget(panel_title("Инструменты для ваших задач"))
        subtitle = QLabel("Выберите, какие инструменты агент может использовать в каждом чате.")
        subtitle.setWordWrap(True)
        center.addWidget(subtitle)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Найти плагин…")
        self.search.setAccessibleName("Поиск плагинов")
        self.search.textChanged.connect(lambda _text: self._filter(self.category))
        center.addWidget(self.search)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        cards = QWidget()
        cards_layout = QVBoxLayout(cards)
        cards_layout.setContentsMargins(0, 4, 2, 4)
        self.cards = {}
        for plugin_id, (title, summary, category, _tools) in self.entries.items():
            card = QFrame()
            card.setProperty("pluginPanel", True)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 12, 14, 12)
            card_layout.addWidget(panel_title(title))
            description = QLabel(summary)
            description.setWordWrap(True)
            card_layout.addWidget(description)
            action_row = QHBoxLayout()
            badge = QLabel("Внешний · MCP" if plugin_id == "files" else f"Встроенный · {category}")
            badge.setWordWrap(True)
            action_row.addWidget(badge, 1)
            action = QPushButton("Подробнее")
            action.setAccessibleName(f"Подробнее: {title}")
            action.clicked.connect(lambda _checked, key=plugin_id: self._select(key))
            action_row.addWidget(action)
            card_layout.addLayout(action_row)
            cards_layout.addWidget(card)
            self.cards[plugin_id] = card
        self.empty = QLabel("Ничего не найдено")
        cards_layout.addWidget(self.empty)
        cards_layout.addStretch(1)
        scroll.setWidget(cards)
        center.addWidget(scroll, 1)
        layout.addLayout(center, 1)

        details = QFrame()
        details.setProperty("pluginPanel", True)
        details.setFixedWidth(245)
        detail_layout = QVBoxLayout(details)
        detail_layout.setContentsMargins(14, 14, 14, 14)
        self.detail_title = panel_title("")
        self.detail_text = QLabel()
        self.detail_text.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_text.setWordWrap(True)
        detail_layout.addWidget(self.detail_title)
        detail_layout.addWidget(self.detail_text)
        detail_layout.addStretch(1)
        self.settings_button = QPushButton("Аккаунт и модель")
        self.settings_button.clicked.connect(lambda: self.configure.emit(self.selected))
        detail_layout.addWidget(self.settings_button)
        if files_owner is not None:
            self.files_panel = QWidget()
            files_layout = QVBoxLayout(self.files_panel)
            files_layout.setContentsMargins(0, 0, 0, 0)
            self.files_status = QLabel()
            self.files_status.setTextFormat(Qt.TextFormat.PlainText)
            self.files_status.setWordWrap(True)
            files_layout.addWidget(self.files_status)
            self.files_package_btn = QPushButton("Выбрать пакет…")
            self.files_package_btn.clicked.connect(lambda: self._choose_files_directory("package"))
            files_layout.addWidget(self.files_package_btn)
            self.files_folder_btn = QPushButton("Выбрать папку…")
            self.files_folder_btn.clicked.connect(lambda: self._choose_files_directory("folder"))
            files_layout.addWidget(self.files_folder_btn)
            self.files_review_btn = QPushButton("Подключить…")
            self.files_review_btn.clicked.connect(self._review_files)
            files_layout.addWidget(self.files_review_btn)
            self.files_disconnect_btn = QPushButton("Отключить")
            self.files_disconnect_btn.clicked.connect(self._disconnect_files)
            files_layout.addWidget(self.files_disconnect_btn)
            detail_layout.addWidget(self.files_panel)
            self.files_paths = dict(files_owner.store.files_plugin) if files_owner.store else {}
            self.files_dialog = None
            files_owner.files_changed.connect(self._refresh_files)
        open_tools = QPushButton("Инструменты текущего чата")
        open_tools.clicked.connect(self.open_chat_tools.emit)
        detail_layout.addWidget(open_tools)
        layout.addWidget(details)
        self._filter("Каталог")
        self._select("images")

    def _filter(self, category):
        self.category = category
        for label, button in self.filters.items():
            button.setChecked(label == category)
        search = self.search.text().strip().casefold()
        registered = bool(self.files_owner and self.files_owner.store and self.files_owner.store.files_plugin)
        if self.files_owner is not None:
            self.add_mcp_btn.setVisible(not registered)
            self.add_mcp_btn.setEnabled(bool(self.files_owner.store))
        found = False
        for plugin_id, card in self.cards.items():
            title, summary, group, _tools = self.entries[plugin_id]
            visible = ((plugin_id != "files" or registered) and category in ("Каталог", group)
                       and search in f"{title} {summary} {group}".casefold())
            card.setVisible(visible)
            found |= visible
        setup_visible = self._adding_files and category in ("Каталог", "Внешние")
        if self.selected and self.cards[self.selected].isHidden() and not setup_visible:
            self._select(None)
        self.empty.setText("Подключённых внешних плагинов нет" if category == "Внешние" and not registered
                           else "Ничего не найдено")
        self.empty.setVisible(not found)

    def _open_files_setup(self):
        self.search.clear()
        self._filter("Внешние")
        self._select("files", adding=True)

    def _select(self, plugin_id, adding=False):
        self._adding_files = adding
        self.selected = plugin_id
        title, summary, _group, _tools = self.entries.get(plugin_id, ("", "", "", ()))
        self.detail_title.setText("Подключить Files" if adding else title)
        hint = ("Аккаунт и модель задаются для текущего текстового подключения. Ручная генерация работает отдельно."
                if plugin_id == "images" else "Агент обращается к другим чатам только по вашему запросу.")
        if plugin_id == "files":
            hint = f"{FILES_PACKAGE}@{FILES_VERSION}\nMCP через stdio. Доступный инструмент — {FILES_TOOL}."
        self.detail_text.setText(f"{summary}.\n\n{hint}" if plugin_id else "")
        self.settings_button.setVisible(plugin_id == "images")
        if self.files_owner is not None:
            self.files_panel.setVisible(plugin_id == "files")
            if plugin_id == "files":
                self._refresh_files()

    def _choose_files_directory(self, part):
        title = "Папка установленного пакета Files" if part == "package" else "Папка, доступная Files"
        path = QFileDialog.getExistingDirectory(self, title, self.files_paths.get(part, ""))
        if path:
            self.files_paths[part] = path
            self._refresh_files()

    def _refresh_files(self):
        owner = self.files_owner
        client = owner.files_mcp
        settings = owner.store.files_plugin if owner.store else {}
        if settings and self._adding_files:
            self._adding_files = False
            self.detail_title.setText("Files")
        self._filter(self.category)
        self.files_package_btn.setToolTip(self.files_paths.get("package", "Папка с package.json пакета Files"))
        self.files_folder_btn.setToolTip(self.files_paths.get("folder", "Папка для просмотра"))
        state = {"offline": "Сервер отключён", "connecting": "Подключается…", "ready": "Подключён",
                 "error": client.detail}[client.status]
        if settings and client.status == "offline":
            state = "Подключение разрешено. Сервер запустится при вызове."
        if client.tools:
            state += f" · инструментов {len(client.tools)}, разрешён 1"
        self.files_status.setText(state)
        self.files_status.setToolTip(", ".join(client.tools))
        self.files_review_btn.setEnabled(bool(owner.store and self.files_paths.get("package")
                                              and self.files_paths.get("folder") and client.status != "connecting"))
        self.files_disconnect_btn.setVisible(bool(settings or client.status in ("connecting", "error")))
        self.files_disconnect_btn.setText("Отменить подключение" if not settings and client.status == "connecting"
                                          else "Отключить")

    def _disconnect_files(self):
        if self.files_owner.disconnect_files():
            self._select(None)
        else:
            self._select("files", adding=True)

    def _review_files(self):
        if self.files_dialog is not None:
            self.files_dialog.raise_()
            return
        try:
            approval = load_files_plugin(self.files_paths["package"], self.files_paths["folder"])
        except (OSError, ValueError, RuntimeError) as exc:
            self.files_status.setText(f"Не удалось проверить Files. {exc}")
            return
        dialog = self.files_dialog = QDialog(self)
        dialog.setWindowTitle("Подключение Files")
        dialog.setMinimumWidth(420)
        layout = QVBoxLayout(dialog)
        detail = QLabel(f"Node.js запустит внешний MCP-сервер. Агент получает список файлов из выбранной папки.\n\n"
                        f"Программа: {approval.program}\nПакет: {approval.entry}\nПапка: {approval.folder}")
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setWordWrap(True)
        detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(detail)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        allow = buttons.addButton("Разрешить подключение", QDialogButtonBox.ButtonRole.AcceptRole)
        layout.addWidget(buttons)
        buttons.rejected.connect(dialog.reject)

        def connect_files():
            try:
                self.files_owner.connect_files(approval)
            except (OSError, ValueError, RuntimeError) as exc:
                detail.setText(f"Не удалось подключить Files. {exc}")
                allow.setEnabled(False)
            else:
                dialog.accept()

        buttons.accepted.connect(connect_files)
        dialog.finished.connect(self._close_files_review)
        dialog.show()

    def _close_files_review(self):
        dialog, self.files_dialog = self.files_dialog, None
        dialog.deleteLater()
