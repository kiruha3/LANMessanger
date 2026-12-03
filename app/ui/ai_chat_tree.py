from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QHeaderView, QTreeWidget, QTreeWidgetItem


class AIChatTreeItem(QTreeWidgetItem):
    order = 0

    def __lt__(self, other):
        return self.order < other.order


class AIChatTree(QTreeWidget):
    def __init__(self):
        super().__init__()
        self.items = {}
        self.setUniformRowHeights(True)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
