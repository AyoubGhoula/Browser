from pathlib import Path
from time import monotonic

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLineEdit

from browser.ui.browser_app import BrowserWindow


def wait_for(predicate, timeout=12):
    end = monotonic() + timeout
    while monotonic() < end:
        if predicate():
            return
        QTest.qWait(20)
    assert predicate(), "The browser did not reach the expected state before timeout."


@pytest.fixture(scope="module")
def application():
    existing = QApplication.instance()
    app = existing if existing is not None else QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(application, tmp_path: Path):
    window = BrowserWindow(tmp_path)
    window.show()
    yield window
    closed = []
    window.destroyed.connect(lambda: closed.append(True))
    window.close()
    wait_for(lambda: closed)


def test_real_window_renders_routes_links_and_shows_trace(window, site, origin):
    rendered = []
    window.view.loadFinished.connect(lambda ok: rendered.append((ok, window.view.url().toString())))
    window.address.setText(site + "/start")
    QTest.keyClick(window.address, Qt.Key.Key_Return)
    wait_for(lambda: window.status.text() == "200 OK  ·  Network" and rendered and "page.html" in rendered[-1][1])
    assert rendered[-1][0]
    assert window.address.text() == site + "/course/page"
    plain = []
    window.page.toPlainText(plain.append)
    wait_for(lambda: plain)
    assert "français, café" in plain[0]
    assert all(path != "/blocked" for path, _ in origin.requests)

    QTest.mouseClick(window.inspect_button, Qt.MouseButton.LeftButton)
    assert window.inspector.isVisible()
    assert window.inspector.tabs.tabText(0) == "Details"
    assert window.inspector.tabs.tabText(1) == "Schema"
    row = next(i for i in range(window.inspector.timeline.count()) if "GET /start" in window.inspector.timeline.item(i).text())
    window.inspector.timeline.setCurrentRow(row)
    assert "GET /start HTTP/1.1" in window.inspector.raw.toPlainText()

    view_target = window.view.focusProxy() or window.view
    QTest.mouseClick(view_target, Qt.MouseButton.LeftButton, pos=QPoint(48, 27))
    wait_for(lambda: window.address.text() == site + "/course/next" and window.go.isEnabled())
    QTest.mouseClick(window.back, Qt.MouseButton.LeftButton)
    wait_for(lambda: window.address.text() == site + "/course/page" and window.go.isEnabled())
    assert window.forward.isEnabled()


def test_basic_auth_dialog(window, site):
    window.navigate(site + "/protected")
    wait_for(lambda: window.auth_dialog is not None and window.auth_dialog.isVisible())
    dialog = window.auth_dialog
    username, password = dialog.findChildren(QLineEdit)
    assert password.echoMode() == QLineEdit.EchoMode.Password
    username.setText("ayoub")
    password.setText("demo")
    ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
    QTest.mouseClick(ok, Qt.MouseButton.LeftButton)
    wait_for(lambda: window.status.text() == "200 OK  ·  Network")


def test_qt_renders_a_file_larger_than_two_mebibytes(window, site):
    rendered = []
    window.view.loadFinished.connect(lambda ok: rendered.append((ok, window.view.url().fileName())))
    window.navigate(site + "/large")
    wait_for(lambda: rendered and rendered[-1] == (True, "page.html"))
    plain = []
    window.page.toPlainText(plain.append)
    wait_for(lambda: plain)
    assert "La leçon" in plain[0]
