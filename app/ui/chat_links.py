import html
import re
from html.parser import HTMLParser

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PyQt6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout


WEB_LINK = re.compile(r"(?<!\w)https?://[^\s<>\"'`]+", re.IGNORECASE)
TRAILING_PUNCTUATION = ".,;:!?…»”’"
CLOSING_BRACKETS = {")": "(", "]": "[", "}": "{"}
PREVIEW_LABEL = "Показать превью"
PREVIEW_BYTES = 192 * 1024


def web_url(value):
    url = QUrl(value)
    if url.isValid() and url.scheme() in ("http", "https") and url.host() and not url.userInfo():
        return url
    return None


def link_markup(text, color):
    parts = []
    start = 0
    for match in WEB_LINK.finditer(text):
        label = match.group().rstrip(TRAILING_PUNCTUATION)
        if label and label[-1] in CLOSING_BRACKETS:
            excess = {close: label.count(close) - label.count(open_) for close, open_ in CLOSING_BRACKETS.items()}
            end = len(label)
            while end and excess.get(label[end - 1], 0) > 0:
                excess[label[end - 1]] -= 1
                end -= 1
                while end and label[end - 1] in TRAILING_PUNCTUATION:
                    end -= 1
            label = label[:end]
        url = web_url(label)
        if url is not None:
            parts.append(html.escape(text[start:match.start()]))
            href = html.escape(url.toString(QUrl.ComponentFormattingOption.FullyEncoded))
            parts.append(f'<a href="{href}" style="color:{color}">{html.escape(label)}</a>')
            start = match.start() + len(label)
    parts.append(html.escape(text[start:]))
    return "".join(parts).replace("\n", "<br>")


class PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.properties = {}
        self.title_parts = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            attributes = dict(attrs)
            key = (attributes.get("property") or attributes.get("name") or "").lower()
            content = attributes.get("content")
            if key in ("og:title", "og:description", "description") and content:
                self.properties.setdefault(key, content)

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)

    def summary(self):
        title = self.properties.get("og:title") or "".join(self.title_parts)
        description = self.properties.get("og:description") or self.properties.get("description", "")
        return " ".join(title.split())[:180], " ".join(description.split())[:420]


class LinkPreview(QDialog):
    def __init__(self, url, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Превью ссылки")
        self.resize(400, 180)
        self.source = QLabel(url.host())
        self.title = QLabel("Загрузка превью…")
        self.description = QLabel()
        layout = QVBoxLayout(self)
        for label in (self.source, self.title, self.description):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(label)
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        layout.addStretch()
        open_button = QPushButton("Открыть в браузере")
        open_button.clicked.connect(lambda: QDesktopServices.openUrl(url))
        layout.addWidget(open_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self._data = bytearray()
        self._network = QNetworkAccessManager(self)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._unavailable)
        request = QNetworkRequest(url.adjusted(QUrl.UrlFormattingOption.RemoveFragment))
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy)
        request.setAttribute(QNetworkRequest.Attribute.CookieLoadControlAttribute, QNetworkRequest.LoadControl.Manual.value)
        request.setAttribute(QNetworkRequest.Attribute.CookieSaveControlAttribute, QNetworkRequest.LoadControl.Manual.value)
        request.setMaximumRedirectsAllowed(4)
        request.setRawHeader(b"Accept", b"text/html, application/xhtml+xml")
        self._reply = self._network.get(request)
        self._reply.setReadBufferSize(32 * 1024)
        self._reply.readyRead.connect(self._read)
        self._reply.finished.connect(self._received)
        self.finished.connect(self._release_reply)
        self._timer.start(8_000)

    def _read(self):
        if self._reply is not None:
            self._data.extend(self._reply.read(PREVIEW_BYTES - len(self._data)) or b"")
            if len(self._data) == PREVIEW_BYTES:
                self._received()

    def _received(self):
        reply = self._reply
        if reply is None:
            return
        self._data.extend(reply.read(PREVIEW_BYTES - len(self._data)) or b"")
        content_type = bytes(reply.rawHeader(b"Content-Type")).decode("latin-1")
        mime_type = content_type.split(";", 1)[0].strip().lower()
        if reply.error() != QNetworkReply.NetworkError.NoError or mime_type not in ("text/html", "application/xhtml+xml"):
            self._unavailable()
            return
        self.source.setText(reply.url().host())
        self._release_reply()
        charset = re.search(r'charset\s*=\s*["\']?([\w.-]+)', content_type, re.IGNORECASE)
        try:
            text = self._data.decode(charset[1] if charset else "utf-8", errors="replace")
        except (LookupError, UnicodeError):
            text = self._data.decode("utf-8", errors="replace")
        metadata = PageMetadata()
        try:
            metadata.feed(text)
        except (ValueError, AssertionError):
            pass
        title, description = metadata.summary()
        self.title.setText(title or self.source.text())
        self.description.setText(description or ("На странице нет описания." if not title else ""))

    def _unavailable(self):
        self._release_reply()
        self.title.setText("Превью страницы недоступно.")

    def _release_reply(self):
        self._timer.stop()
        reply, self._reply = self._reply, None
        if reply is not None:
            if not reply.isFinished():
                reply.abort()
            reply.deleteLater()


def show_link_preview(url, parent):
    preview = LinkPreview(url, parent.window())
    preview.show()
