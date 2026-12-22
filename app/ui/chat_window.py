import html
import subprocess
import threading
import time

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAbstractTextDocumentLayout, QColor, QDesktopServices, QImage, QKeySequence, QPainter, QTextCursor, QTextDocument
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from ..core.engine import Engine
from . import theme
from .chat_links import PREVIEW_LABEL, link_markup, show_link_preview, web_url

STATUS_WORDS = {"sending": "Отправляется", "sent": "Отправлено",
                "delivered": "Доставлено", "read": "Прочитано",
                "failed": "Ошибка"}
MAX_BUBBLE_RATIO = 0.65
PAD_X, PAD_Y = 12, 8
SEP_HEIGHT = 24
QUOTE_BAR = 8  # отступ слева под полоску цитаты


class ChatInput(QLineEdit):
    """Поле ввода: Ctrl+V с картинкой из буфера отправляет её как сообщение."""

    image_pasted = pyqtSignal(object)  # QImage

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Paste):
            img = QApplication.clipboard().image()
            if not img.isNull():
                self.image_pasted.emit(img)
                return
        super().keyPressEvent(event)


def _layout(msg, avail_w: int):
    """Единый расчёт: документы, ширина и высота пузыря.
    msg: (direction, author, text, ts, status, img, reply, id);
    reply — (автор, сниппет) цитируемого сообщения или None."""
    direction, author, text, ts, status, img = msg[:6]
    reply = msg[6] if len(msg) > 6 else None
    colors = theme.bubbles()
    ts_col = colors["ts"]
    time_str = time.strftime("%H:%M", time.localtime(ts))
    body = link_markup(text, colors["accent"])
    if img:
        path = Engine.img_path(img).replace("\\", "/")
        body += f'<br><img src="file:///{path}" width="280">'
    mark = ""
    if direction == "out":
        word = STATUS_WORDS.get(status, "")
        if word:
            mark = f" · {word}"
    meta = f' <span style="color:{ts_col}; font-size:8pt">{time_str}{mark}</span>'
    if direction == "in":
        body = f'<b style="color:{colors["accent"]}">{html.escape(author)}</b><br>' + body

    max_w = max(120, int(avail_w * MAX_BUBBLE_RATIO))
    reply_doc = None
    reply_h = 0
    if reply:
        r_author, r_text = reply
        snippet = html.escape((r_text or "[картинка]").replace("\n", " "))[:80]
        reply_doc = QTextDocument()
        reply_doc.setDocumentMargin(0)
        reply_doc.setHtml(
            f'<b style="color:{colors["accent"]}; font-size:8pt">'
            f'{html.escape(r_author)}</b><br>'
            f'<span style="color:{ts_col}; font-size:8pt">{snippet}</span>')
        reply_doc.setTextWidth(max_w - 2 * PAD_X - QUOTE_BAR)
    doc = QTextDocument()
    doc.setDocumentMargin(0)
    doc.setHtml(f'<span style="color:{colors["text"]}">{body}</span>{meta}')
    doc.setTextWidth(max_w - 2 * PAD_X)
    ideal = doc.idealWidth()
    if reply_doc:
        ideal = max(ideal, reply_doc.idealWidth() + QUOTE_BAR)
    content_w = min(max_w, int(ideal + 0.5) + 2 * PAD_X)
    doc.setTextWidth(content_w - 2 * PAD_X)
    if reply_doc:
        reply_doc.setTextWidth(content_w - 2 * PAD_X - QUOTE_BAR)
        reply_h = int(reply_doc.size().height() + 0.5) + 6
    content_h = int(doc.size().height() + 0.5) + 2 * PAD_Y + reply_h
    return reply_doc, doc, content_w, content_h, reply_h


class ChatHistory(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._selection_message = None
        self._anchor = self._position = 0
        self._dragging = False
        self._pressed_link = None

    def selection_for(self, msg):
        if self._selection_message and self._selection_message[7] == msg[7]:
            self._selection_message = msg
            return min(self._anchor, self._position), max(self._anchor, self._position)
        return None

    def selected_text(self):
        if not self._selection_message or self._anchor == self._position:
            return ""
        _, doc, *_ = _layout(self._selection_message, self.viewport().width())
        cursor = QTextCursor(doc)
        end = doc.characterCount() - 1
        cursor.setPosition(min(self._anchor, end))
        cursor.setPosition(min(self._position, end), QTextCursor.MoveMode.KeepAnchor)
        return cursor.selectedText().replace("\u2029", "\n").replace("\u2028", "\n")

    def clear_text_selection(self):
        self._selection_message = None
        self._anchor = self._position = 0
        self._dragging = False
        self._pressed_link = None
        self.viewport().update()

    def _text_position(self, item, pos, clamp=False):
        msg = item.data(Qt.ItemDataRole.UserRole)
        rect = self.visualItemRect(item)
        _, doc, width, _, reply_h = _layout(msg, rect.width())
        left = rect.right() - width - 8 if msg[0] == "out" else rect.left() + 8
        point = QPointF(pos.x() - left - PAD_X, pos.y() - rect.top() - 2 - PAD_Y - reply_h)
        if not clamp and not QRectF(0, 0, doc.textWidth(), doc.size().height()).contains(point):
            return None
        position = doc.documentLayout().hitTest(point, Qt.HitTestAccuracy.FuzzyHit)
        if position < 0:
            position = 0 if point.y() < 0 else doc.characterCount() - 1
        position = max(0, min(position, doc.characterCount() - 1))
        if not clamp and doc.characterAt(position) == "\ufffc":
            return None
        return doc, position, doc.documentLayout().anchorAt(point)

    def link_at(self, item, pos):
        msg = item.data(Qt.ItemDataRole.UserRole) if item else None
        if msg and msg[0] != "sep" and msg[2]:
            hit = self._text_position(item, pos)
            if hit is not None:
                return web_url(hit[2])
        return None

    def _selection_item(self):
        if self._selection_message:
            for index in range(self.count()):
                item = self.item(index)
                msg = item.data(Qt.ItemDataRole.UserRole)
                if msg and msg[0] != "sep" and msg[7] == self._selection_message[7]:
                    return item
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            item = self.itemAt(event.position().toPoint())
            msg = item.data(Qt.ItemDataRole.UserRole) if item else None
            self._selection_message = None
            self._anchor = self._position = 0
            self._pressed_link = None
            self.viewport().update()
            if msg and msg[0] != "sep" and msg[2]:
                hit = self._text_position(item, event.position())
                if hit is not None:
                    self._selection_message = msg
                    self._anchor = self._position = hit[1]
                    self._pressed_link = web_url(hit[2])
                    self._dragging = True
                    self.setFocus(Qt.FocusReason.MouseFocusReason)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging:
            item = self._selection_item()
            if item:
                self._position = self._text_position(item, event.position(), clamp=True)[1]
                if self._position != self._anchor:
                    self._pressed_link = None
                self.viewport().update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            url, self._pressed_link = self._pressed_link, None
            if url is not None:
                item = self.itemAt(event.position().toPoint())
                msg = item.data(Qt.ItemDataRole.UserRole) if item else None
                if msg and msg[0] != "sep" and msg[7] == self._selection_message[7] and self.link_at(item, event.position()) == url:
                    QDesktopServices.openUrl(url)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        msg = item.data(Qt.ItemDataRole.UserRole) if item else None
        if event.button() == Qt.MouseButton.LeftButton and msg and msg[0] != "sep" and msg[2]:
            hit = self._text_position(item, event.position())
            if hit is not None:
                doc, position, _ = hit
                cursor = QTextCursor(doc)
                cursor.setPosition(position)
                cursor.select(QTextCursor.SelectionType.WordUnderCursor)
                self._selection_message = msg
                self._anchor, self._position = cursor.selectionStart(), cursor.selectionEnd()
                self._dragging = False
                self._pressed_link = None
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self.viewport().update()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy) and self.selected_text():
            QApplication.clipboard().setText(self.selected_text())
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            self._selection_message = None
            self._dragging = False
            self.viewport().update()
        super().keyPressEvent(event)


class BubbleDelegate(QStyledItemDelegate):
    """Рисует сообщение как пузырь Telegram: свои справа, чужие слева."""

    def paint(self, painter: QPainter, option, index):
        msg = index.data(Qt.ItemDataRole.UserRole)
        direction = msg[0]
        if direction == "sep":
            # разделитель дат: серый центрированный текст без пузыря
            painter.save()
            color = QColor(theme.bubbles()["ts"])
            painter.setPen(color)
            painter.drawText(option.rect.adjusted(0, 4, 0, 0),
                             Qt.AlignmentFlag.AlignHCenter, f"— {msg[1]} —")
            painter.restore()
            return
        colors = theme.bubbles()
        rect = option.rect
        reply_doc, doc, content_w, content_h, reply_h = _layout(
            msg, rect.width())

        if direction == "out":
            bx = rect.right() - content_w - 8
            bg = colors["out"]
        else:
            bx = rect.left() + 8
            bg = colors["in"]

        bubble = QRectF(bx, rect.top() + 2, content_w, content_h)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipRect(bubble.adjusted(-1, -1, 1, 1))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(bubble, 10, 10)
        if reply_doc:
            # полоска цитаты + блок «автор / сниппет» над текстом
            painter.setBrush(QColor(colors["accent"]))
            painter.drawRoundedRect(
                QRectF(bubble.left() + 5, bubble.top() + PAD_Y + 1,
                       3, max(6, reply_h - 8)), 1.5, 1.5)
            painter.save()
            painter.translate(bubble.left() + PAD_X + QUOTE_BAR,
                              bubble.top() + PAD_Y)
            reply_doc.drawContents(painter)
            painter.restore()
        painter.translate(bubble.left() + PAD_X,
                          bubble.top() + PAD_Y + reply_h)
        selection = self.parent().selection_for(msg)
        if selection and selection[0] != selection[1]:
            context = QAbstractTextDocumentLayout.PaintContext()
            selected = QAbstractTextDocumentLayout.Selection()
            selected.cursor = QTextCursor(doc)
            selected.cursor.setPosition(min(selection[0], doc.characterCount() - 1))
            selected.cursor.setPosition(min(selection[1], doc.characterCount() - 1), QTextCursor.MoveMode.KeepAnchor)
            selected.format.setBackground(QColor(colors["accent"]))
            selected.format.setForeground(QColor("#ffffff"))
            context.selections = [selected]
            doc.documentLayout().draw(painter, context)
        else:
            doc.drawContents(painter)
        painter.restore()

    def sizeHint(self, option, index) -> QSize:
        msg = index.data(Qt.ItemDataRole.UserRole)
        # ширина строго по вьюпорту — иначе всплывает горизонтальный скролл
        view = self.parent()
        vw = view.viewport().width() if view and view.viewport() else 0
        w = vw or option.rect.width() or 400
        if msg[0] == "sep":
            return QSize(w, SEP_HEIGHT)
        *_, content_h, _ = _layout(msg, w)
        return QSize(w, content_h + 6)


class ChatPanel(QWidget):
    """Правая панель: переписка с выбранным узлом (как чат в Telegram)."""

    def __init__(self, engine):
        super().__init__()
        self.engine = engine
        self.key: str | None = None
        self._rendered = None

        self.header = QLabel("Выберите чат слева")
        self.header.setStyleSheet("font-weight:bold; padding:6px;")
        self.invite_btn = QPushButton("Пригласить")
        self.invite_btn.setToolTip("Код-приглашение в комнату для пересылки")
        self.invite_btn.setVisible(False)
        self.invite_btn.clicked.connect(self._show_invite)
        self.rdp_btn = QPushButton()
        self.rdp_btn.setToolTip("Удалённый рабочий стол")
        self.rdp_btn.setEnabled(False)
        self.rdp_btn.clicked.connect(self._toggle_rdp)
        self._rdp_icon_active = None  # кэш состояния иконки (True/False/None)
        self._set_rdp_icon(False)
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.addWidget(self.header, 1)
        header_row.addWidget(self.invite_btn)
        header_row.addWidget(self.rdp_btn)

        self.history = ChatHistory()
        self.history.setItemDelegate(BubbleDelegate(self.history))
        self.history.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.history.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.history.setSpacing(2)
        self.history.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.history.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.history.customContextMenuRequested.connect(self._history_menu)

        self.input = ChatInput()
        self.input.setPlaceholderText("Сообщение… (Enter — отправить, Ctrl+V — картинка)")
        self.input.image_pasted.connect(self._send_image)
        self.send_btn = QPushButton("Отправить")

        # панель «Ответ на …» над полем ввода
        self._reply_to: tuple | None = None  # (id, автор, сниппет)
        self.reply_bar = QWidget()
        reply_lay = QHBoxLayout(self.reply_bar)
        reply_lay.setContentsMargins(8, 2, 8, 2)
        self.reply_label = QLabel("")
        self.reply_cancel = QPushButton("✕")
        self.reply_cancel.setFixedWidth(26)
        self.reply_cancel.setToolTip("Отменить ответ")
        self.reply_cancel.clicked.connect(self._clear_reply)
        reply_lay.addWidget(self.reply_label, 1)
        reply_lay.addWidget(self.reply_cancel)
        self.reply_bar.setVisible(False)

        bottom = QHBoxLayout()
        bottom.addWidget(self.input, 1)
        bottom.addWidget(self.send_btn)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(header_row)
        layout.addWidget(self.history, 1)
        layout.addWidget(self.reply_bar)
        layout.addLayout(bottom)

        self.input.returnPressed.connect(self._send)
        self.send_btn.clicked.connect(self._send)
        self._set_enabled(False)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(400)

        from .image_viewer import ImageViewer

        self.viewer = ImageViewer(self)
        self.history.itemClicked.connect(self._maybe_open_image)

    def _maybe_open_image(self, item):
        msg = item.data(Qt.ItemDataRole.UserRole)
        if msg and msg[0] != "sep" and msg[5]:  # img
            self.viewer.open_image(Engine.img_path(msg[5]))

    # --- меню сообщения: копировать / ответить ---

    def _history_menu(self, pos):
        item = self.history.itemAt(pos)
        if not item:
            return
        msg = item.data(Qt.ItemDataRole.UserRole)
        if not msg or msg[0] == "sep":
            return
        menu = QMenu(self)
        selection = self.history.selection_for(msg)
        selected = self.history.selected_text() if selection else ""
        copy_act = menu.addAction("Копировать выделенное" if selected else "Копировать")
        reply_act = menu.addAction("Ответить")
        url = self.history.link_at(item, pos)
        preview_act = menu.addAction(PREVIEW_LABEL) if url is not None else None
        act = menu.exec(self.history.viewport().mapToGlobal(pos))
        if act is copy_act:
            if selected:
                QApplication.clipboard().setText(selected)
            else:
                self._copy_message(msg)
        elif act is reply_act:
            self._set_reply(msg)
        elif preview_act is not None and act is preview_act:
            show_link_preview(url, self)

    def _copy_message(self, msg):
        cb = QApplication.clipboard()
        if msg[5]:  # сообщение-картинка — копируем саму картинку
            img = QImage(Engine.img_path(msg[5]))
            if not img.isNull():
                cb.setImage(img)
                return
        cb.setText(msg[2])

    def _set_reply(self, msg):
        author = msg[1]
        snippet = (msg[2] or "[картинка]").replace("\n", " ")[:60]
        self._reply_to = (msg[7], author, snippet)
        self.reply_label.setText(f"Ответ для {author}: {snippet}")
        self.reply_bar.setVisible(True)
        self.input.setFocus()

    def _clear_reply(self):
        self._reply_to = None
        self.reply_bar.setVisible(False)

    def _take_reply_id(self):
        reply_id = self._reply_to[0] if self._reply_to else None
        self._clear_reply()
        return reply_id

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # ширина пузырей зависит от вьюпорта — пересчитываем размеры итемов
        if hasattr(self, "history"):
            self.history.doItemsLayout()
        if hasattr(self, "viewer"):
            self.viewer.dock()

    def set_key(self, key: str | None):
        if key != self.key:
            self.history.clear_text_selection()
        self.key = key
        self._rendered = None
        self._clear_reply()
        if key:
            self.engine.mark_read(key)
            self._set_enabled(True)
        self._refresh(force=True)

    def show_hint(self, text: str):
        self.history.clear_text_selection()
        self.key = None
        self._clear_reply()
        self.header.setText(text)
        self.history.clear()
        self._set_enabled(False)
        self.rdp_btn.setEnabled(False)
        self.invite_btn.setVisible(False)

    def _set_rdp_icon(self, active: bool):
        """Иконка-монитор: бирюзовая при активном туннеле, серая иначе."""
        state = (active, theme.current())
        if self._rdp_icon_active == state:
            return
        self._rdp_icon_active = state
        color = theme.ACCENT if active else theme.bubbles()["ts"]
        self.rdp_btn.setIcon(theme.make_monitor_icon(color))
        self.rdp_btn.setIconSize(QSize(20, 20))

    def _set_enabled(self, on: bool):
        self.input.setEnabled(on)
        self.send_btn.setEnabled(on)
        self.rdp_btn.setEnabled(on and self._room_parts() is None)

    def _room_parts(self):
        """Для ключа room:<hub_key>/<room> вернуть (hub_key, room), иначе None."""
        if self.key and self.key.startswith("room:"):
            rest = self.key[len("room:"):]
            if "/" in rest:
                hub_key, room = rest.rsplit("/", 1)
                return hub_key, room
        return None

    def _node(self):
        if not self.key or self.key.startswith("room:"):
            return None
        return self.engine.node_by_key(self.key)

    def _room_info(self) -> dict | None:
        """Запись текущей комнаты из engine.my_rooms (или None)."""
        parts = self._room_parts()
        if not parts:
            return None
        hub_key, room = parts
        return next(
            (r for r in getattr(self.engine, "my_rooms", [])
             if r.get("hub_key") == hub_key and r.get("room") == room),
            None)

    # --- приглашение в комнату ---

    def _show_invite(self):
        parts = self._room_parts()
        if not parts:
            return
        hub_key, room = parts
        info = self._room_info() or {}
        password = info.get("password") or None
        ip = hub_key.rpartition(":")[0]
        code = f"{room}:{password}@{ip}" if password else f"{room}@{ip}"
        box = QMessageBox(self)
        box.setWindowTitle("Приглашение в комнату")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(
            "Перешлите этот код — по нему можно войти в комнату "
            f"«{room}» (строка входа слева в главном окне):")
        edit = QLineEdit(code, box)
        edit.setReadOnly(True)
        edit.selectAll()
        box.layout().addWidget(edit, 1, 0, 1, box.layout().columnCount())
        box.exec()

    # --- RDP-туннель ---

    def _toggle_rdp(self):
        node = self._node()
        if not node:
            return
        if not node.online:
            QMessageBox.warning(
                self, "RDP",
                f"{node.name} сейчас не в сети — компьютер выключен "
                f"или приложение там не запущено.")
            return
        active_port = self.engine.tunnel.rdp_port(self.key)
        if active_port:
            self.engine.tunnel.close_rdp(self.key)
            self._refresh(force=True)
            return
        ok, info, session_id = self.engine.tunnel.open_rdp(
            self.key, node.ip, node.tcp_port, shadow=self.engine.shadow_rdp)
        if not ok:
            if "нет соединения" in str(info):
                info = (f"не удалось подключиться к {node.ip}:{node.tcp_port} — "
                        f"компьютер выключен, приложение не запущено "
                        f"или сеть недоступна")
            QMessageBox.warning(self, "RDP", f"Не удалось открыть туннель: {info}")
            return
        self._refresh(force=True)
        QMessageBox.information(
            self, "RDP",
            f"Туннель открыт к {node.name}: mstsc на 127.0.0.1:{info}")
        if session_id:
            args = ["mstsc", f"/shadow:{session_id}", "/control",
                    f"/v:127.0.0.1:{info}"]
        else:
            args = ["mstsc", f"/v:127.0.0.1:{info}"]
        try:
            subprocess.Popen(args)
        except OSError:
            QMessageBox.information(
                self, "RDP",
                f"Туннель открыт. Подключитесь вручную: {' '.join(args)}")

    def _send(self):
        text = self.input.text().strip()
        if not text or not self.key:
            return
        reply_id = self._take_reply_id()
        parts = self._room_parts()
        if parts:
            hub_key, room = parts
            self.input.clear()
            threading.Thread(
                target=self.engine.send_room,
                args=(hub_key, room, text),
                kwargs={"reply_to": reply_id},
                daemon=True,
            ).start()
            self._refresh(force=True)
            return
        node = self._node()
        if not node:
            return
        self.input.clear()
        msg = self.engine.add_outgoing(self.key, text, reply_to=reply_id)
        threading.Thread(
            target=self.engine.deliver,
            args=(self.key, msg, node.ip, node.tcp_port),
            daemon=True,
        ).start()
        self._refresh(force=True)

    def _send_image(self, qimg):
        if qimg.isNull() or not self.key:
            return
        parts = self._room_parts()
        node = None if parts else self._node()
        if not parts and not node:
            return
        if max(qimg.width(), qimg.height()) > 1600:
            qimg = qimg.scaled(1600, 1600, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
        import os
        from ..net import protocol
        from ..core.history import base_dir

        name = f"{protocol.new_id()}.png"
        os.makedirs(os.path.join(base_dir(), "images"), exist_ok=True)
        qimg.save(Engine.img_path(name), "PNG")
        reply_id = self._take_reply_id()
        if parts:
            hub_key, room = parts
            threading.Thread(
                target=self.engine.send_room,
                args=(hub_key, room, ""),
                kwargs={"img": name, "reply_to": reply_id},
                daemon=True,
            ).start()
        else:
            msg = self.engine.add_outgoing(self.key, "", img=name,
                                           reply_to=reply_id)
            threading.Thread(
                target=self.engine.deliver,
                args=(self.key, msg, node.ip, node.tcp_port),
                daemon=True,
            ).start()
        self._refresh(force=True)

    def _refresh(self, force: bool = False):
        if not self.key:
            return
        parts = self._room_parts()
        if parts:
            hub_key, room = parts
            info = self._room_info()
            count = len(info.get("members") or []) if info else 0
            hub_name = info.get("hub_name") if info else None
            title = f"[комната] {room} — {count} участников"
            if hub_name:
                title += f" (хаб: {hub_name})"
            if info and info.get("password"):
                title += " [закрытая]"
            self.header.setText(title)
            self.rdp_btn.setVisible(False)
            self.invite_btn.setVisible(True)
        else:
            node = self._node()
            name = node.name if node else self.key
            status = "в сети" if (node and node.online) else "не в сети"
            self.header.setText(f"{name}  —  {status}")
            port = self.engine.tunnel.rdp_port(self.key)
            self._set_rdp_icon(bool(port))
            self.rdp_btn.setToolTip(
                "Закрыть туннель" if port else "Удалённый рабочий стол")
            self.rdp_btn.setVisible(self.engine.rdp_enabled)
            self.invite_btn.setVisible(False)

        msgs = self.engine.chat(self.key)
        signature = (len(msgs), tuple(m.status for m in msgs))
        if force or signature != self._rendered:
            new_messages = self._rendered is None or len(msgs) > self._rendered[0]
            bar = self.history.verticalScrollBar()
            at_bottom = bar.value() >= bar.maximum() - 20
            prev_value = bar.value()
            self._rendered = signature
            self._rebuild(msgs)
            if force or new_messages or at_bottom:
                bar.setValue(bar.maximum())
                QTimer.singleShot(0, self.history.scrollToBottom)
            else:
                bar.setValue(prev_value)  # не дёргаем скролл при чтении выше
        if self.window().isActiveWindow():
            self.engine.mark_read(self.key)

    def _rebuild(self, msgs):
        self.history.clear()
        by_id = {m.id: m for m in msgs}
        last_day = None
        for m in msgs:
            day = time.localtime(m.timestamp)[:3]
            if day != last_day:
                sep = QListWidgetItem()
                sep.setFlags(Qt.ItemFlag.NoItemFlags)  # неселектируемый
                sep.setData(Qt.ItemDataRole.UserRole,
                            ("sep", _day_label(m.timestamp)))
                self.history.addItem(sep)
                last_day = day
            reply = None
            if m.reply_to:
                orig = by_id.get(m.reply_to)
                if orig:
                    reply = (orig.author, orig.text or "[картинка]")
                else:
                    reply = ("", "сообщение не найдено")
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole,
                         (m.direction, m.author, m.text, m.timestamp,
                          m.status, m.img, reply, m.id))
            self.history.addItem(item)
        if self.history._selection_item() is None:
            self.history.clear_text_selection()


def _day_label(ts: float) -> str:
    """«Сегодня» / «Вчера» / «02.10.2026» по дате сообщения."""
    day = time.localtime(ts)[:3]
    if day == time.localtime()[:3]:
        return "Сегодня"
    if day == time.localtime(time.time() - 86400)[:3]:
        return "Вчера"
    return time.strftime("%d.%m.%Y", time.localtime(ts))
