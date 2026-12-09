from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPlainTextEdit, QScrollArea,
    QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

from browser.trace.trace_log import Step, TraceEvent, TraceLog


class ExchangeArrow(QWidget):
    def __init__(self, outgoing: bool) -> None:
        super().__init__()
        self.outgoing = outgoing
        self.setFixedHeight(17)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor("#145b83" if self.outgoing else "#476649")
        painter.setPen(QPen(color, 1.4))
        first, last = (6, self.width() - 7) if self.outgoing else (self.width() - 7, 6)
        direction = 1 if self.outgoing else -1
        painter.drawLine(QPointF(first, 8), QPointF(last, 8))
        painter.setBrush(color)
        painter.drawEllipse(QRectF(first - 2, 6, 4, 4))
        painter.drawPolygon(QPolygonF([
            QPointF(last, 8), QPointF(last - 7 * direction, 4), QPointF(last - 7 * direction, 12),
        ]))


class InspectorPanel(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("inspector")
        self.setMinimumWidth(315)
        self._events: list[TraceEvent] = []

        heading = QLabel("Network inspector")
        heading.setObjectName("inspectorHeading")
        self.summary = QLabel("Load a page to see its exchanges.")
        self.summary.setObjectName("inspectorSummary")
        self.summary.setWordWrap(True)

        self.timeline = QListWidget()
        self.timeline.setAccessibleName("Network events")
        self.timeline.currentRowChanged.connect(self._show_event)
        self.raw = QPlainTextEdit()
        self.raw.setAccessibleName("Selected network event details")
        self.raw.setReadOnly(True)
        self.raw.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.raw.setPlaceholderText("Select an event to see its details.")
        details = QSplitter(Qt.Orientation.Vertical)
        details.setChildrenCollapsible(False)
        details.addWidget(self.timeline)
        details.addWidget(self.raw)
        details.setSizes([210, 270])

        self.diagram = QScrollArea()
        self.diagram.setWidgetResizable(True)
        self.diagram.setFrameShape(QFrame.Shape.NoFrame)
        self.diagram.setAccessibleName("Network sequence diagram")
        self.tabs = QTabWidget()
        self.tabs.addTab(details, "Details")
        self.tabs.addTab(self.diagram, "Schema")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(15, 14, 15, 12)
        layout.setSpacing(9)
        layout.addWidget(heading)
        layout.addWidget(self.summary)
        layout.addWidget(self.tabs, 1)
        self._draw_schema()

    def show_trace(self, trace: TraceLog, source: str, status: str) -> None:
        self._events = trace.events
        self.summary.setText(f"{source}  ·  {status}  ·  {len(self._events)} events")
        self.timeline.clear()
        for event in self._events:
            item = QListWidgetItem(f"{event.step.name}  ·  {event.label}")
            item.setToolTip(f"{event.label}\n{event.millis:.1f} ms")
            self.timeline.addItem(item)
        if self._events:
            self.timeline.setCurrentRow(0)
        else:
            self.raw.clear()
        self._draw_schema()

    def _show_event(self, row: int) -> None:
        if not 0 <= row < len(self._events):
            self.raw.clear()
            return
        event = self._events[row]
        self.raw.setPlainText(f"{event.step.name}   {event.millis:.1f} ms\n\n{event.detail}")

    def _draw_schema(self) -> None:
        contents = QWidget()
        layout = QVBoxLayout(contents)
        layout.setContentsMargins(10, 11, 10, 10)
        layout.setSpacing(8)
        if self._events:
            participants = QHBoxLayout()
            participants.addWidget(QLabel("Client", objectName="participant"))
            participants.addStretch()
            participants.addWidget(QLabel("Server / DNS resolver", objectName="participant"))
            layout.addLayout(participants)
        else:
            layout.addWidget(QLabel("Network messages will appear here."))
        for event in self._events:
            row = QFrame()
            row.setObjectName("exchange" if event.outgoing is not None else "localEvent")
            row_layout = QVBoxLayout(row)
            row_layout.setContentsMargins(8, 6, 8, 6)
            row_layout.setSpacing(2)
            label = QLabel(f"{event.step.name}  ·  {event.label}")
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            row_layout.addWidget(label)
            if event.outgoing is not None:
                row_layout.addWidget(ExchangeArrow(event.outgoing))
                peer = QLabel(f"{event.peer}  ·  {event.millis:.1f} ms")
                peer.setObjectName("peer")
                peer.setTextFormat(Qt.TextFormat.PlainText)
                peer.setWordWrap(True)
                peer.setAlignment(Qt.AlignmentFlag.AlignRight)
                peer.setAccessibleName(f"{'Client to' if event.outgoing else 'Received from'} {event.peer}")
                row_layout.addWidget(peer)
            elif event.step is Step.ERROR:
                label.setObjectName("errorLabel")
            layout.addWidget(row)
        layout.addStretch()
        self.diagram.setWidget(contents)
