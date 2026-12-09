import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from shutil import rmtree
from tempfile import TemporaryDirectory

from PySide6.QtCore import QMetaObject, QObject, QThread, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWebEngineCore import (
    QWebEnginePage, QWebEngineProfile, QWebEngineSettings, QWebEngineUrlRequestInterceptor,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QSplitter, QToolButton, QVBoxLayout, QWidget,
)

from browser.page.page_loader import LoadCancelled, PageLoader, PageResult, local_document
from browser.ui.inspector_panel import InspectorPanel


WINDOW_STYLE = """
QMainWindow, QWidget#surface { background: #edf2f8; color: #17283b; }
QFrame#toolbar { background: #18334f; }
QLineEdit#address { background: #fbfdff; color: #17283b; border: 1px solid #b9c8d7;
                   border-radius: 7px; padding: 7px 10px; selection-background-color: #226a98; }
QLineEdit#address:focus { border: 2px solid #58aede; padding: 6px 9px; }
QToolButton, QPushButton#go, QPushButton#inspect { color: #f2f7fb; border: 1px solid #50718e;
              background: #254764; border-radius: 7px; min-height: 30px; padding: 1px 10px; }
QToolButton { min-width: 32px; padding: 1px; font-size: 17px; }
QPushButton#go, QPushButton#inspect:checked { background: #d6eaff; color: #102d48; border-color: #9cc3e9; }
QPushButton#go:hover, QPushButton#inspect:checked:hover { background: #eaf5ff; }
QToolButton:hover, QPushButton#inspect:hover { background: #345b7d; }
QToolButton:focus, QPushButton#go:focus, QPushButton#inspect:focus { border-color: #a8d7f6; }
QToolButton:disabled, QPushButton#go:disabled { color: #9cafa7; background: #25405a; border-color: #445d73; }
QFrame#inspector { background: #f4f7fb; }
QFrame#inspector QLabel { color: #17283b; }
QLabel#inspectorHeading { color: #18334f; font-size: 18px; font-weight: bold; }
QLabel#inspectorSummary, QLabel#peer, QLabel#status { color: #39526b; }
QLabel#participant { color: #18334f; font-weight: bold; }
QTabWidget::pane, QListWidget, QPlainTextEdit { border: 1px solid #cbd7e4; background: #fbfdff; }
QTabBar::tab { background: #e4edf6; color: #233b55; border: 1px solid #cbd7e4; padding: 6px 13px; }
QTabBar::tab:selected { background: #fbfdff; color: #123c58; font-weight: bold; }
QListWidget { color: #17283b; outline: none; }
QListWidget::item { padding: 5px; }
QListWidget::item:selected { background: #d6eaff; color: #162e49; }
QPlainTextEdit { color: #17283b; }
QFrame#exchange, QFrame#localEvent { background: #edf3fa; border-radius: 5px; }
QFrame#localEvent { background: #f0f1f4; }
QLabel#errorLabel { color: #963229; }
QSplitter::handle { background: #cbd7e4; }
"""


def is_session_file(url: QUrl, directory: Path) -> bool:
    if not url.isLocalFile() or url.host():
        return False
    path = Path(url.toLocalFile())
    try:
        return path.is_relative_to(directory) and path.resolve().is_relative_to(directory)
    except (OSError, ValueError):
        return False


class LocalRequests(QWebEngineUrlRequestInterceptor):
    def __init__(self, directory: Path, parent: QObject) -> None:
        super().__init__(parent)
        self.directory = directory

    def interceptRequest(self, info) -> None:
        url = info.requestUrl()
        if url.scheme() in {"data", "about"} or is_session_file(url, self.directory):
            return
        info.block(True)


class LocalPage(QWebEnginePage):
    open_link = Signal(str)

    def __init__(self, profile: QWebEngineProfile, directory: Path, parent: QObject) -> None:
        super().__init__(profile, parent)
        self.directory = directory

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame) -> bool:
        if is_main_frame and navigation_type == self.NavigationType.NavigationTypeLinkClicked:
            if url.scheme() in {"http", "https"}:
                self.open_link.emit(bytes(url.toEncoded()).decode("ascii"))
                return False
        return is_session_file(url, self.directory) or url.toString() == "about:blank"


@dataclass(slots=True)
class AuthPrompt:
    host: str
    realm: str
    reply: Queue = field(default_factory=Queue)


class PageWorker(QObject):
    finished = Signal(object)
    failed = Signal(str)
    authenticate = Signal(object)

    def __init__(self, directory: Path) -> None:
        super().__init__()
        self.loader = PageLoader(directory)

    @Slot(str, bool)
    def load(self, address: str, reload: bool) -> None:
        try:
            result = self.loader.load(address, reload=reload, credentials=self._ask, cancelled=self._cancelled)
        except LoadCancelled:
            return
        except Exception as exc:
            logging.exception("Unable to process page")
            self.failed.emit(str(exc))
        else:
            self.finished.emit(result)

    @staticmethod
    def _cancelled() -> bool:
        return QThread.currentThread().isInterruptionRequested()

    def _ask(self, host: str, realm: str) -> tuple[str, str] | None:
        prompt = AuthPrompt(host, realm)
        self.authenticate.emit(prompt)
        while not self._cancelled():
            try:
                return prompt.reply.get(timeout=0.15)
            except Empty:
                pass
        return None

    @Slot()
    def shutdown(self) -> None:
        try:
            self.loader.close()
        finally:
            QThread.currentThread().quit()


class BrowserWindow(QMainWindow):
    requested = Signal(str, bool)

    def __init__(self, directory: Path, initial_address: str = "") -> None:
        super().__init__()
        self.directory = directory.resolve()
        self._history: list[str] = []
        self._index = -1
        self._pending_index: int | None = None
        self._busy = False
        self._closing = False
        self._prior_directory: Path | None = None
        self._result: PageResult | None = None
        self.auth_dialog: QDialog | None = None
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Course Browser")
        self.resize(1160, 750)
        self.setMinimumSize(670, 380)
        self.setStyleSheet(WINDOW_STYLE)

        surface = QWidget(objectName="surface")
        self.setCentralWidget(surface)
        layout = QVBoxLayout(surface)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._toolbar())

        splitter = QSplitter(Qt.Orientation.Horizontal, surface)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(4)
        self.view = QWebEngineView(splitter)
        self.inspector = InspectorPanel()
        splitter.addWidget(self.view)
        splitter.addWidget(self.inspector)
        splitter.setStretchFactor(0, 1)
        splitter.setSizes([720, 435])
        self.inspector.hide()
        layout.addWidget(splitter, 1)

        self.status = QLabel("Ready", objectName="status")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setContentsMargins(12, 5, 12, 5)
        layout.addWidget(self.status)

        self.profile = QWebEngineProfile(surface)
        self.interceptor = LocalRequests(self.directory, self.profile)
        self.profile.setUrlRequestInterceptor(self.interceptor)
        self.page = LocalPage(self.profile, self.directory, self.view)
        self.view.setPage(self.page)
        self.view.setAccessibleName("Web page")
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.page.open_link.connect(self.navigate)
        settings = self.page.settings()
        for attribute in ("JavascriptEnabled", "JavascriptCanOpenWindows", "LocalContentCanAccessRemoteUrls",
                          "PluginsEnabled", "DnsPrefetchEnabled", "NavigateOnDropEnabled", "PdfViewerEnabled"):
            settings.setAttribute(getattr(QWebEngineSettings.WebAttribute, attribute), False)
        self.profile.downloadRequested.connect(lambda item: item.cancel())

        self.thread = QThread(self)
        self.worker = PageWorker(self.directory)
        self.worker.moveToThread(self.thread)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.close)
        self.requested.connect(self.worker.load)
        self.worker.finished.connect(self._display)
        self.worker.failed.connect(self._failed)
        self.worker.authenticate.connect(self._prompt)
        self.thread.start()

        self._refresh_controls()
        if initial_address:
            self.navigate(initial_address)
        else:
            home = self.directory / "home.html"
            home.write_text(local_document("Course Browser", "<h1>Course Browser</h1>"
                                           "<p>Enter an HTTP or HTTPS address to open a page. Use <strong>What happened?</strong> to inspect its network exchanges.</p>"), encoding="utf-8")
            self.view.load(QUrl.fromLocalFile(str(home)))
            self.address.setFocus()

    def _toolbar(self) -> QFrame:
        toolbar = QFrame(objectName="toolbar")
        row = QHBoxLayout(toolbar)
        row.setContentsMargins(10, 8, 10, 8)
        row.setSpacing(7)
        self.back = self._tool_button("←", "Back (Alt+Left)", lambda: self._history_move(-1))
        self.forward = self._tool_button("→", "Forward (Alt+Right)", lambda: self._history_move(1))
        self.reload = self._tool_button("⟳", "Reload (F5)", self._reload)
        self.address = QLineEdit(objectName="address")
        self.address.setAccessibleName("Web address")
        self.address.setPlaceholderText("Enter an HTTP or HTTPS address")
        self.address.returnPressed.connect(self._submit)
        self.go = QPushButton("Go", objectName="go")
        self.go.clicked.connect(self._submit)
        self.inspect_button = QPushButton("What happened?", objectName="inspect")
        self.inspect_button.setCheckable(True)
        self.inspect_button.toggled.connect(self._toggle_inspector)
        for widget in (self.back, self.forward, self.reload, self.address, self.go, self.inspect_button):
            row.addWidget(widget, 1 if widget is self.address else 0)
        for keys, callback in (("Ctrl+L", self._focus_address), ("F5", self._reload), ("Ctrl+R", self._reload),
                               ("Alt+Left", lambda: self._history_move(-1)), ("Alt+Right", lambda: self._history_move(1)),
                               ("Ctrl+Shift+I", self.inspect_button.toggle)):
            QShortcut(QKeySequence(keys), self, activated=callback)
        return toolbar

    @staticmethod
    def _tool_button(symbol, label, callback) -> QToolButton:
        button = QToolButton()
        button.setText(symbol)
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.clicked.connect(callback)
        return button

    def _toggle_inspector(self, shown: bool) -> None:
        self.inspector.setVisible(shown)

    def _focus_address(self) -> None:
        self.address.setFocus()
        self.address.selectAll()

    def _submit(self) -> None:
        self.navigate(self.address.text())

    def _reload(self) -> None:
        if self._index >= 0:
            self.navigate(self._history[self._index], reload=True, history_index=self._index)

    def _history_move(self, direction: int) -> None:
        index = self._index + direction
        if 0 <= index < len(self._history):
            self.navigate(self._history[index], history_index=index)

    def navigate(self, address: str, *, reload: bool = False, history_index: int | None = None) -> None:
        if self._busy or self._closing or not address.strip():
            return
        self.address.setText(address)
        self._busy = True
        self._pending_index = history_index
        self.status.setText("Loading…")
        self._refresh_controls()
        self.requested.emit(address, reload)

    def _refresh_controls(self) -> None:
        available = not self._busy and not self._closing
        self.go.setEnabled(available)
        self.back.setEnabled(available and self._index > 0)
        self.forward.setEnabled(available and 0 <= self._index < len(self._history) - 1)
        self.reload.setEnabled(available and self._index >= 0)

    @Slot(object)
    def _display(self, result: PageResult) -> None:
        if self._closing:
            return
        if self._prior_directory:
            rmtree(self._prior_directory, ignore_errors=True)
        self._prior_directory = self._result.file.parent if self._result else None
        self._result = result
        self.address.setText(result.address)
        self.setWindowTitle(f"{result.title[:100]} — Course Browser")
        self.status.setText(f"{result.status}  ·  {result.source}")
        self.inspector.show_trace(result.trace, result.source, result.status)
        local = QUrl.fromLocalFile(str(result.file))
        if "#" in result.address:
            local.setFragment(result.address.partition("#")[2], QUrl.ParsingMode.TolerantMode)
        self.view.load(local)

        if self._pending_index is not None:
            self._index = self._pending_index
            self._history[self._index] = result.address
        elif self._index == -1 or self._history[self._index] != result.address:
            del self._history[self._index + 1:]
            self._history.append(result.address)
            self._index += 1
        self._pending_index = None
        self._busy = False
        self._refresh_controls()

    @Slot(str)
    def _failed(self, message: str) -> None:
        if not self._closing:
            self._busy = False
            self.status.setText(f"Load failed: {message}")
            self._refresh_controls()

    @Slot(object)
    def _prompt(self, prompt: AuthPrompt) -> None:
        if self._closing:
            prompt.reply.put(None)
            return
        dialog = QDialog(self)
        self.auth_dialog = dialog
        dialog.setWindowTitle("HTTP authentication")
        dialog.setMinimumWidth(325)
        label = QLabel(f"Sign in to {prompt.host}" + (f"\n{prompt.realm}" if prompt.realm else ""))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        username = QLineEdit()
        password = QLineEdit()
        password.setEchoMode(QLineEdit.EchoMode.Password)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Sign in")
        username.textChanged.connect(lambda value: ok.setEnabled(":" not in value))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form = QFormLayout(dialog)
        form.addRow(label)
        form.addRow("&Username", username)
        form.addRow("&Password", password)
        form.addRow(buttons)

        def respond(code: int) -> None:
            accepted = code == QDialog.DialogCode.Accepted and ":" not in username.text()
            prompt.reply.put((username.text(), password.text()) if accepted else None)
            self.auth_dialog = None
            dialog.deleteLater()

        dialog.finished.connect(respond)
        username.setFocus()
        dialog.open()

    def closeEvent(self, event) -> None:
        if self.thread.isRunning():
            event.ignore()
            if not self._closing:
                self._closing = True
                self.status.setText("Closing…")
                self._refresh_controls()
                self.thread.requestInterruption()
                if self.auth_dialog is not None:
                    self.auth_dialog.reject()
                QMetaObject.invokeMethod(self.worker, "shutdown", Qt.ConnectionType.QueuedConnection)
            return
        super().closeEvent(event)


def main() -> int:
    application = QApplication(sys.argv[:1])
    application.setApplicationName("Course Browser")
    with TemporaryDirectory(prefix="course-browser-", ignore_cleanup_errors=True) as directory:
        window = BrowserWindow(Path(directory), sys.argv[1] if len(sys.argv) > 1 else "")
        window.show()
        return application.exec()
