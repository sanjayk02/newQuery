# --------------------------------------------------------------------------
# PPITRACKER-48: MainWindow used to fetch columns and entity data (and, via
# Service()/State(), thumbnails and role data) synchronously during
# construction, blocking the window from appearing for several seconds.
#
# What changed:
#   - MainWindow.__init__ no longer calls _rebuildColumns()/_refresh()
#     directly; QTimer.singleShot(0, self._startInitialLoad) defers all
#     data loading until after the window's first paint (see showEvent()).
#   - New background tasks: LoadColumnsTask, LoadEntitiesTask,
#     LoadRoleDataTask (mirrors the pre-existing LoadThumbnailTask pattern
#     in service.py) - each runs on a QThreadPool worker thread and reports
#     back via a Qt signal, safely queued onto the main thread.
#   - Load order on startup: Columns -> Assets rows -> Assets thumbnails ->
#     Shots rows -> Shots thumbnails, staged one after another via
#     DataWidget's dataLoaded signal. Role data loads independently, in
#     parallel with columns, since it doesn't share a widget.
#   - DataWidget.refreshData()/_onEntitiesLoaded() now fetch via
#     LoadEntitiesTask instead of calling ApiClient.searchEntities()
#     directly; TableWidget/TreeWidget's old refreshData() bodies became
#     _applyEntities(), fed already-fetched data.
#   - showEvent()/_logElapsed() log window-open time and each load stage's
#     elapsed time to the real application logger, for verification on
#     every future launch (see ppiTracker.log).
#
# Unrelated, pre-existing code in this file is unchanged.
# --------------------------------------------------------------------------
from collections import OrderedDict
import csv
import json
import time
from logging import getLogger
from typing import Any, Callable, Iterator

from ppilib.core.launcher import AppInfo
from ppilib.core.phase.structure2 import Group
from ppui.PySide.QtCore import (
    QAbstractItemModel,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QRect,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Signal,
)
from ppui.PySide.QtGui import (
    QAction,
    QColor,
    QIcon,
    QImage,
    QPaintEvent,
    QPainter,
    QPalette,
    QPixmap,
    QShowEvent,
    QStandardItem,
    QStandardItemModel,
)
from ppui.PySide.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMenuBar,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpacerItem,
    QStyle,
    QStyleOptionViewItem,
    QTableView,
    QTreeView,
    QToolButton,
    QWidget,
    QWidgetAction,
    QVBoxLayout,
)

from .apiClient import ApiClient, EditLockConflictError
from .cellWrap import WrapTextDelegate
from .centralClient import Sections
from .columnManagerDialog import ColumnListDialog
from .config import CsvEntityData
from .confirmImportDialog import ConfirmImportDialog
from .entityEditorDialog import (
    AutocompleteComboBox,
    CheckableComboBox,
    EntityEditorDialog,
    WidePopupComboBox,
)
from .editLockManager import EditLock, EditLockManager, LockTarget
from .recentEditWarning import excludeOwnRecentChanges, recentFieldChanges
from .filterHistory import FilterHistoryButton
from .historyDialog import HistoryDialog
from .roleManagerDialog import RoleManagerDialog
from .service import (
    LoadRowValuesTask, LoadThumbnailPathsTask, LoadThumbnailTask, Service, ThreadPool,
    ThumbnailPaths,
)
from .state import State
from .tableData import Column, Entity, DataRepository
from .ui.mainWindow import Ui_MainWindow
from .userRole import Permission, Role

_logger = getLogger(__name__)

READ_ONLY_COLUMN_KEYS = ('name', 'thumbnail', 'cut_number', 'allAssets')
GENERATED_COLUMN_KEYS = ('cut_number',)
ALWAYS_VISIBLE_COLUMN_KEYS = ('thumbnail', 'name')
THUMBNAIL_DEFAULT_SIZE = 90
THUMBNAIL_MAX_SIZE = 220
ROW_DEFAULT_HEIGHT = 70
ROW_HEIGHT_PADDING = 12
THUMBNAIL_COLUMN_PADDING = 60
COLUMN_DIVIDER_COLOR = QColor('#708295')
ASSIGNMENT_COLUMN_DISPLAY_NAMES = {
    'modeling_assigned_to': 'MDL Assign to',
    'rigging_assigned_to': 'RIG Assign to',
    'lookdev_assigned_to': 'LDV Assign to',
    'layout_assigned_to': 'LAY Assign to',
    'animation_assigned_to': 'ANM Assign to',
    'genzu_assigned_to': 'GNZ Assign to',
    'fx_assigned_to': 'FX Assign to',
    'display_assigned_to': 'DSP Assign to',
    'compositing_assigned_to': 'CMP Assign to',
}
ASSIGNMENT_COLUMN_ORDER = (
    'dsn_assign_to',
    'modeling_assigned_to',
    'rigging_assigned_to',
    'lookdev_assigned_to',
    'layout_assigned_to',
    'animation_assigned_to',
    'genzu_assigned_to',
    'mat_assign_to',
    'fx_assigned_to',
    'display_assigned_to',
    'compositing_assigned_to',
    'cloth_assign_to',
    'cfhair_assign_to',
    'rtcgnz_assign_to',
    'rtcmat_assign_to',
    'crd_assign_to',
    'drw_assign_to',
    'rtcdrw_assign_to',
)
ASSIGNMENT_COLUMN_ORDER_INDEX = {
    key: index for index, key in enumerate(ASSIGNMENT_COLUMN_ORDER)
}


class LoadColumnsTask(QObject):  # PPITRACKER-48 (new)
    """Fetches column definitions and role overrides off the main thread."""

    columnsLoaded: Signal = Signal(list, dict, str)  # type: ignore

    def __init__(self, api: ApiClient, state: State) -> None:
        super().__init__()
        self._api = api
        self._state = state

    def run(self) -> None:
        dbColumns = self._api.getColumns()
        roleOverridesByRoot = {
            root: self._state.columnRoleOverrides(root) for root in ('assets', 'shots')
        }
        error = ''
        try:
            self._state.loadArrayOptions()
        except Exception as ex:
            error = str(ex) or type(ex).__name__
        self.columnsLoaded.emit(dbColumns, roleOverridesByRoot, error)


class LoadRoleDataTask(QObject):  # PPITRACKER-48 (new)
    """Fetches role preference data off the main thread."""

    roleDataLoaded: Signal = Signal(object)  # type: ignore

    def __init__(self, state: State) -> None:
        super().__init__()
        self._state = state

    def run(self) -> None:
        roleData = self._state.loadRolePreference()
        self.roleDataLoaded.emit(roleData)


class LoadEntitiesTask(QObject):  # PPITRACKER-48 (new)
    """Fetches entity search results for a single root off the main thread."""

    entitiesLoaded: Signal = Signal(str, list, int)  # type: ignore

    def __init__(
        self,
        api: ApiClient,
        root: str,
        sortKey: str,
        sortDirection: int,
        generation: int,
    ) -> None:
        super().__init__()
        self._api = api
        self._root = root
        self._sortKey = sortKey
        self._sortDirection = sortDirection
        self._generation = generation

    def run(self) -> None:
        rawEntities = self._api.searchEntities(
            '',
            self._root,
            self._sortKey,
            self._sortDirection,
        )
        self.entitiesLoaded.emit(self._root, rawEntities, self._generation)


class InlineCellEditDelegate(WrapTextDelegate):
    def __init__(self, owner: 'DataWidget', view: QTableView | QTreeView) -> None:
        super().__init__(view)
        self._owner = owner

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        super().initStyleOption(option, index)
        value = option.text.lower()
        if value not in ('true', 'false', '1', '0'):
            return
        column = self._owner.columnForIndex(index)
        if column is None or column.dataType() != 'bool':
            return

        # Draw the indicator without making the model item user-checkable.
        option.text = ''
        option.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        option.checkState = (
            Qt.CheckState.Checked if value in ('true', '1') else Qt.CheckState.Unchecked
        )

    def _cellWidth(self, index: QModelIndex) -> int:
        if isinstance(self._view, QTableView):
            return super()._cellWidth(index)
        width = self._view.columnWidth(index.column())
        treeColumn = self._view.treePosition()
        if treeColumn < 0:
            treeColumn = self._view.header().logicalIndex(0)
        if index.column() == treeColumn:
            levels = int(self._view.rootIsDecorated())
            parent = index.parent()
            while parent.isValid() and parent != self._view.rootIndex():
                levels += 1
                parent = parent.parent()
            width -= levels * self._view.indentation()
        return width

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        mainView = self._owner._getView()
        if self._view.wordWrap() and isinstance(mainView, QTreeView) and self._view != mainView:
            # The frozen tree hides most columns but must use the full row's height.
            delegate = mainView.itemDelegate()
            opt = QStyleOptionViewItem(option)
            opt.widget = mainView
            height = max(
                (
                    delegate.sizeHint(opt, index.siblingAtColumn(col)).height()
                    for col in range(mainView.header().count())
                    if not mainView.isColumnHidden(col)
                ),
                default=0,
            )
            return QSize(0, height)
        return super().sizeHint(option, index)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        column = self._owner.columnForIndex(index)
        if column is None or column.key() != 'thumbnail':
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        iconData = index.data(Qt.ItemDataRole.DecorationRole)
        icon = opt.icon
        pixmap = QPixmap()
        if isinstance(iconData, QIcon):
            icon = iconData
        elif isinstance(iconData, QPixmap):
            pixmap = iconData
        elif isinstance(iconData, QImage):
            pixmap = QPixmap.fromImage(iconData)
        opt.icon = QIcon()
        featureContainer = getattr(QStyleOptionViewItem, 'ViewItemFeature', QStyleOptionViewItem)
        opt.features &= ~featureContainer.HasDecoration
        opt.text = ''
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        controlElement = getattr(QStyle, 'CE_ItemViewItem', None)
        if controlElement is None:
            controlElement = QStyle.ControlElement.CE_ItemViewItem
        style.drawControl(controlElement, opt, painter, widget)

        # Fit within the actual cell, including when a row or column is resized.
        contentRect = option.rect.adjusted(4, 4, -4, -4)
        iconSize = self._owner.thumbnailIconSize().boundedTo(contentRect.size())
        if iconSize.isEmpty():
            return
        if pixmap.isNull() and not icon.isNull():
            pixmap = icon.pixmap(iconSize, QIcon.Mode.Normal, QIcon.State.Off)
        if pixmap.isNull():
            return
        devicePixelRatio = pixmap.devicePixelRatio()
        pixelSize = QSize(
            int(iconSize.width() * devicePixelRatio),
            int(iconSize.height() * devicePixelRatio),
        )
        if pixmap.width() > pixelSize.width() or pixmap.height() > pixelSize.height():
            pixmap = pixmap.scaled(
                pixelSize,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        pixmapSize = QSize(
            int(pixmap.width() / devicePixelRatio),
            int(pixmap.height() / devicePixelRatio),
        )
        iconRect = QRect(
            contentRect.x() + (contentRect.width() - pixmapSize.width()) // 2,
            contentRect.y() + (contentRect.height() - pixmapSize.height()) // 2,
            pixmapSize.width(),
            pixmapSize.height(),
        )
        painter.save()
        try:
            painter.setClipRect(contentRect, Qt.ClipOperation.IntersectClip)
            painter.drawPixmap(iconRect, pixmap)
        finally:
            painter.restore()

    def createEditor(
        self,
        parent: QWidget,
        _: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> QWidget | None:
        column = self._owner.columnForIndex(index)
        if column is None or not self._owner.canDirectEditCell(index, showWarning=False):
            return None

        dtype = column.dataType()
        if dtype in ('array', 'assets', 'shots'):
            isGeneratedSelect = dtype in ('assets', 'shots')
            options = (
                self._owner.suggestionValues(dtype)
                if isGeneratedSelect
                else column.config().get('options', [])
            )
            if not options:
                if isGeneratedSelect:
                    return None
                editor = QLineEdit(parent)
                self._watchEditor(editor, index, column)
                return editor
            if isGeneratedSelect or column.config().get('multi_select', False):
                editor = CheckableComboBox(parent)
            else:
                editor = WidePopupComboBox(parent)
                editor.addItem('')
            editor.addItems(options)
            self._watchEditor(editor, index, column)
            return editor
        if dtype in ('int', 'float'):
            editor = QLineEdit(parent)
            self._watchEditor(editor, index, column)
            return editor
        if dtype == 'bool':
            editor = QCheckBox(parent)
            self._watchEditor(editor, index, column)
            return editor
        if dtype == 'string':
            source = column.config().get('autocomplete_source')
            if column.config().get('autocomplete') and source in ('assets', 'shots'):
                editor = AutocompleteComboBox(self._owner.suggestionValues(source), parent)
            else:
                editor = QLineEdit(parent)
            self._watchEditor(editor, index, column)
            return editor
        return None

    def _watchEditor(self, editor: QWidget, index: QModelIndex, column: Column) -> None:
        """Release the cell lock if Qt closes an editor without saving it."""
        group = index.data(self._owner.GROUPPATH_ROLE)
        if group:
            editor.destroyed.connect(
                lambda *_: self._owner.releaseDirectCellLock(str(group), column.key())
            )

    def setEditorData(self, editor: QWidget, index: QModelIndex) -> None:
        column = self._owner.columnForIndex(index)
        if column is None:
            return

        value = self._owner.valueForIndex(index, column)
        if isinstance(editor, CheckableComboBox):
            values = [val.strip() for val in str(value or '').split(',') if val.strip()]
            for row in range(editor.model().rowCount()):
                item = editor.model().item(row)
                if item.text() in values:
                    item.setCheckState(Qt.CheckState.Checked)
            editor.updateDisplayText()
        elif isinstance(editor, QComboBox):
            editor.setCurrentText(str(value or ''))
        elif isinstance(editor, QCheckBox):
            editor.setChecked(
                str(value).lower() in ('true', '1')
                if isinstance(value, str)
                else bool(value)
            )
        elif isinstance(editor, QLineEdit):
            editor.setText(str(value or ''))

    def setModelData(
        self,
        editor: QWidget,
        _: QAbstractItemModel,
        index: QModelIndex,
    ) -> None:
        column = self._owner.columnForIndex(index)
        if column is None:
            return

        if isinstance(editor, CheckableComboBox):
            value = ', '.join(editor.getCheckedItems())
        elif isinstance(editor, QComboBox):
            value = editor.currentText()
        elif isinstance(editor, QCheckBox):
            value = editor.isChecked()
        elif isinstance(editor, QLineEdit):
            text = editor.text()
            if column.dataType() == 'int':
                try:
                    value = int(text)
                except ValueError:
                    QMessageBox.warning(editor, 'Invalid Value', 'Please enter a valid integer.')
                    return
            elif column.dataType() == 'float':
                try:
                    value = float(text)
                except ValueError:
                    QMessageBox.warning(editor, 'Invalid Value', 'Please enter a valid number.')
                    return
            else:
                value = text
        else:
            return

        self._owner.saveDirectCellEdit(index, column, value)


class KeywordFilterProxyModel(QSortFilterProxyModel):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._pattern = ''
        self._keywords: list[tuple[str | None, str]] = []
        self._columnFilterNames: list[set[str]] = []

    def setKeywordFilterPattern(self, text: str):
        self._pattern = text.lower()
        self._keywords = [
            parsed
            for k in self._iterKeywordTokens(self._pattern)
            if k
            for parsed in (self._parseKeywordToken(k),)
            if parsed[1]
        ]
        self.invalidateFilter()

    def setColumnFilterNames(self, columns: list[Column]) -> None:
        self._columnFilterNames = [
            {
                self._normalizeColumnName(column.key()),
                self._normalizeColumnName(column.displayName()),
            }
            for column in columns
        ]
        self.invalidateFilter()

    @staticmethod
    def _normalizeColumnName(name: str) -> str:
        return name.strip().lower()

    @staticmethod
    def _iterKeywordTokens(text: str) -> Iterator[str]:
        token = ''
        bracketDepth = 0
        for char in text:
            if char == '[':
                bracketDepth += 1
            elif char == ']' and bracketDepth > 0:
                bracketDepth -= 1

            if char.isspace() and bracketDepth == 0:
                if token:
                    yield token
                    token = ''
                continue

            token += char

        if token:
            yield token

    def _parseKeywordToken(self, token: str) -> tuple[str | None, str]:
        if token.startswith('['):
            colEnd = token.find(']:')
            if colEnd > 1:
                columnName = self._normalizeColumnName(token[1:colEnd])
                keyword = token[colEnd + 2:]
                return columnName, keyword
        return None, token

    def _matchesColumnName(self, source_col: int, columnName: str) -> bool:
        if 0 <= source_col < len(self._columnFilterNames):
            return columnName in self._columnFilterNames[source_col]

        model = self.sourceModel()
        headerData = model.headerData(
            source_col,
            Qt.Orientation.Horizontal,
            Qt.ItemDataRole.DisplayRole,
        )
        return columnName == self._normalizeColumnName(str(headerData or ''))

    def filterAcceptsRow(
        self,
        source_row: int,
        source_parent: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        if not self._keywords:
            return True

        model = self.sourceModel()
        cols = model.columnCount(source_parent)

        for columnName, kw in self._keywords:
            kwFound = False
            for col in range(cols):
                if columnName is not None and not self._matchesColumnName(col, columnName):
                    continue
                index = model.index(source_row, col, source_parent)
                data = model.data(index, Qt.ItemDataRole.UserRole + 3)
                if data is not None and kw in str(data).lower():
                    kwFound = True
                    break
            if not kwFound:
                return False
        return True


class ColumnVisibilityComboBox(QToolButton):
    columnVisibilityChanged: Signal = Signal(str, bool)  # type: ignore

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._isUpdatingColumns = False
        self._columns: list[Column] = []
        self._hiddenColumnKeys: set[str] = set()
        self._checkboxes: dict[str, QCheckBox] = {}
        self._menu = QMenu(self)
        self.setMenu(self._menu)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setMinimumWidth(150)
        self.setText('Columns (0/0)')

    def setColumns(self, columns: list[Column], hiddenColumnKeys: set[str]) -> None:
        self._isUpdatingColumns = True
        try:
            self._columns = [
                column
                for column in columns
                if column.key() not in ALWAYS_VISIBLE_COLUMN_KEYS
            ]
            self._hiddenColumnKeys = set(hiddenColumnKeys)
            self._rebuildMenu()
        finally:
            self._isUpdatingColumns = False
        self._updateButtonText()

    def _rebuildMenu(self) -> None:
        self._menu.clear()
        self._checkboxes.clear()

        panel = QWidget(self._menu)
        panelLayout = QVBoxLayout(panel)
        panelLayout.setContentsMargins(10, 8, 10, 8)
        panelLayout.setSpacing(6)

        scrollArea = QScrollArea(panel)
        scrollArea.setWidgetResizable(True)
        scrollArea.setFrameShape(QFrame.Shape.NoFrame)
        scrollArea.setMinimumWidth(220)
        scrollArea.setMaximumHeight(360)

        scrollContent = QWidget(scrollArea)
        scrollLayout = QVBoxLayout(scrollContent)
        scrollLayout.setContentsMargins(0, 0, 0, 0)
        scrollLayout.setSpacing(4)

        if self._columns:
            for column in self._columns:
                checkbox = QCheckBox(column.displayName(), scrollContent)
                checkbox.setChecked(column.key() not in self._hiddenColumnKeys)
                checkbox.toggled.connect(
                    lambda checked, key=column.key(): self._onColumnToggled(key, checked)
                )
                scrollLayout.addWidget(checkbox)
                self._checkboxes[column.key()] = checkbox
        else:
            emptyLabel = QLabel('No optional columns', scrollContent)
            emptyLabel.setEnabled(False)
            scrollLayout.addWidget(emptyLabel)

        scrollLayout.addStretch(1)
        scrollArea.setWidget(scrollContent)
        panelLayout.addWidget(scrollArea)

        buttonsLayout = QHBoxLayout()
        hideAllButton = QPushButton('Hide All', panel)
        showAllButton = QPushButton('Show All', panel)
        hideAllButton.setEnabled(bool(self._columns))
        showAllButton.setEnabled(bool(self._columns))
        hideAllButton.clicked.connect(lambda: self._setAllVisible(False))
        showAllButton.clicked.connect(lambda: self._setAllVisible(True))
        buttonsLayout.addWidget(hideAllButton)
        buttonsLayout.addWidget(showAllButton)
        panelLayout.addLayout(buttonsLayout)

        action = QWidgetAction(self._menu)
        action.setDefaultWidget(panel)
        self._menu.addAction(action)

    def _onColumnToggled(self, key: str, visible: bool) -> None:
        if self._isUpdatingColumns:
            return
        if visible:
            self._hiddenColumnKeys.discard(key)
        else:
            self._hiddenColumnKeys.add(key)
        self._updateButtonText()
        self.columnVisibilityChanged.emit(key, visible)

    def _setAllVisible(self, visible: bool) -> None:
        for checkbox in self._checkboxes.values():
            checkbox.setChecked(visible)
        self._updateButtonText()

    def _updateButtonText(self) -> None:
        columnCount = len(self._columns)
        checkedCount = len(
            [column for column in self._columns if column.key() not in self._hiddenColumnKeys]
        )
        self.setText(f'Columns ({checkedCount}/{columnCount})')


class CornerWidget(QWidget):
    def __init__(self, text: str, menuBar: QMenuBar) -> None:
        super(CornerWidget, self).__init__(parent=menuBar)
        self._layout = QVBoxLayout()
        self._layout.setContentsMargins(9, 3, 9, 3)
        self._label = QLabel(text, parent=self)
        self._layout.addWidget(self._label)
        self.setLayout(self._layout)

    def setText(self, text: str) -> None:
        self._label.setText(text)


class StatusProgressWidget(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._startedAt = time.perf_counter()
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)
        self._progressBar = QProgressBar(self)
        self._progressBar.setRange(0, 100)
        self._progressBar.setFixedWidth(220)
        self._progressBar.setTextVisible(True)
        self._label = QLabel('', self)
        self._label.setMinimumWidth(420)
        self._layout.addWidget(self._progressBar)
        self._layout.addWidget(self._label)
        self._hideTimer = QTimer(self)
        self._hideTimer.setSingleShot(True)
        self._hideTimer.timeout.connect(self.hide)
        self.hide()

    def begin(self, message: str) -> None:
        self._hideTimer.stop()
        self._startedAt = time.perf_counter()
        self.setProgress(0, message)
        self.show()

    def setProgress(self, percent: int, message: str) -> None:
        percent = max(0, min(100, percent))
        self._progressBar.setValue(percent)
        remaining = self._remainingText(percent)
        suffix = f' - {remaining} remaining' if remaining else ''
        self._label.setText(f'{message}{suffix}')

    def finish(self, message: str) -> None:
        self.setProgress(100, message)
        self._hideTimer.start(5000)

    def _remainingText(self, percent: int) -> str:
        if percent <= 0 or percent >= 100:
            return ''
        elapsed = time.perf_counter() - self._startedAt
        remaining = elapsed * (100 - percent) / percent
        if remaining < 1:
            return '<1s'
        if remaining < 60:
            return f'{remaining:.0f}s'
        minutes = int(remaining // 60)
        seconds = int(remaining % 60)
        return f'{minutes}m {seconds:02d}s'


class MainWindow(QMainWindow, Ui_MainWindow):
    def __init__(
        self,
        appInfo: AppInfo,
        state: State,
        isDev: bool,
        parent: QWidget | None = None,
    ) -> None:
        # PPITRACKER-48 (new): captured before super().__init__ so showEvent()
        # can report true end-to-end window-open time.
        self._initStartTime = time.perf_counter()
        self._openTimeReported = False
        super().__init__(parent)
        self._appInfo = appInfo
        self._state = state
        self._pipelineSetting = state.pipelineSetting()
        self._service = Service(self._pipelineSetting)
        self._isDev = isDev
        _project = self._pipelineSetting.project()
        assert _project is not None, 'No project selected in pipeline setting.'
        self._project = _project
        _studio = self._pipelineSetting.studio()
        assert _studio is not None, 'No studio selected in pipeline setting.'
        self._studio = _studio

        self._api = ApiClient(self._pipelineSetting, isDev=self._isDev)
        self._dataRepo = DataRepository(self._isDev)
        self._roleManager = state.roleManager()
        self._threadPool = ThreadPool()

        self._columns: list[Column] = []
        self._assetsEntities: dict[str, Entity | None] = {}
        self._assetsHeaderMap: list[str] = []
        self._shotsEntities: dict[str, Entity | None] = {}
        self._shotsHeaderMap: list[str] = []
        self._thumbnailPathsTasks: dict[str, LoadThumbnailPathsTask] = {}
        self._thumbnailTasks: dict[str, LoadThumbnailTask] = {}
        self._columnsTask: LoadColumnsTask | None = None
        self._roleDataTask: LoadRoleDataTask | None = None
        self._thumbnailCache: dict[str, dict[str, QIcon]] = {
            'assets': {},
            'shots': {},
        }

        self.setupUi(self)
        self._statusProgressWidget = StatusProgressWidget(self.statusbar)
        self.statusbar.addPermanentWidget(self._statusProgressWidget, 1)
        self._progressMode: str | None = None
        self._progressRootRanges: dict[str, tuple[int, int]] = {}
        self._refreshPendingRoots: set[str] = set()

        self._rootsButtonGroup = QButtonGroup(self)
        self._assetsButton = CheckableButton(' Assets', QIcon(':/child_w.png'), self)
        self._shotsButton = CheckableButton(' Shots', QIcon(':/film_w.png'), self)
        self._rootsButtonGroup.addButton(self._assetsButton)
        self._rootsButtonGroup.addButton(self._shotsButton)
        self._spacer = QSpacerItem(1, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.rootButtonHLayout.insertWidget(0, self._assetsButton)
        self.rootButtonHLayout.insertWidget(1, self._shotsButton)
        self.rootButtonHLayout.addItem(self._spacer)

        self._exportCsvButton = QPushButton(' Export CSV')
        self._exportCsvButton.setIcon(QIcon(':/export.png'))
        self._exportCsvButton.setMinimumWidth(120)
        self._importCsvButton = QPushButton(' Import CSV')
        self._importCsvButton.setIcon(QIcon(':/import.png'))
        self._importCsvButton.setMinimumWidth(120)
        self.rootButtonHLayout.addWidget(self._importCsvButton)
        self.rootButtonHLayout.addWidget(self._exportCsvButton)

        self._assetsTableWidget = TableWidget(
            self._service,
            self._api,
            self._state,
            self._columns,
            self._thumbnailCache['assets'],
            'assets',
            self,
        )
        self._shotsTreeWidget = TreeWidget(
            self._service,
            self._api,
            self._state,
            self._columns,
            self._thumbnailCache['shots'],
            'shots',
            self,
        )
        self.verticalLayout.addWidget(self._assetsTableWidget)
        self.verticalLayout.addWidget(self._shotsTreeWidget)

        self._currentSortKey = 'name'
        self._currentSortDirection = 1
        self._currentRoot = 'assets'
        self._dataWidgets: dict[str, 'DataWidget'] = {
            'assets': self._assetsTableWidget,
            'shots': self._shotsTreeWidget,
        }
        self._toolbarButtons = (self.refreshButton, self._assetsButton, self._shotsButton)
        self._toolbarButtonLabels = [button.text() for button in self._toolbarButtons]
        self._toolbarButtonMinWidths = [button.minimumWidth() for button in self._toolbarButtons]
        self._toolbarToggle = QToolButton(self)
        self._toolbarToggle.clicked.connect(self._toggleToolbar)
        self._loadedRoots: set[str] = set()
        self._loadingRoots: set[str] = set()
        for widget in self._dataWidgets.values():
            widget.dataProgressChanged.connect(self._onDataProgressChanged)

        self._aboutDialog = None
        self._cornerWidget = None

        self.refreshButton.clicked.connect(self._onRefreshClicked)
        self._rootsButtonGroup.buttonToggled.connect(self.changeRootButtonToggled)
        self.columnManagerButton.clicked.connect(self._manageColumns)
        self.roleManagerButton.clicked.connect(self._manageRoles)

        self._exportCsvButton.clicked.connect(self._onExportCsvClicked)
        self._importCsvButton.clicked.connect(self._onImportCsvClicked)

        self._genaratedMenu()

        self._assetsTableWidget.setVisible(self._currentRoot == 'assets')
        self._shotsTreeWidget.setVisible(self._currentRoot == 'shots')
        self._setRootButton(self._currentRoot)
        self.roleManagerButton.setVisible(self._state.isAdmin())
        self._applyToolbarLayout()

        # PPITRACKER-48: this replaced the old synchronous
        # `self._rebuildColumns(); self._refresh(True)` call that used to sit
        # here and blocked window construction. Data (columns, entities,
        # thumbnails) is now fetched asynchronously so the window can be
        # shown immediately; QTimer.singleShot(0, ...) defers this until
        # after the event loop starts, i.e. after the first paint.
        QTimer.singleShot(0, self._startInitialLoad)

    def _toggleToolbar(self) -> None:
        prefs = self._state.appPrefs()
        prefs.setToolbarCollapsed(not prefs.toolbarCollapsed())
        self._applyToolbarLayout()
        self._state.savePrefsToFile()

    def _applyToolbarLayout(self) -> None:
        collapsed = self._state.appPrefs().toolbarCollapsed()
        filterLayout = self._dataWidgets[self._currentRoot].filterLayout()
        focused = QApplication.focusWidget()

        # Move the existing buttons so their actions and selected root stay in sync.
        if collapsed:
            for index, button in enumerate(self._toolbarButtons):
                filterLayout.insertWidget(index, button)
        else:
            self.horizontalLayout.insertWidget(0, self.refreshButton)
            self.rootButtonHLayout.insertWidget(0, self._assetsButton)
            self.rootButtonHLayout.insertWidget(1, self._shotsButton)

        for button, label, minimumWidth in zip(
            self._toolbarButtons, self._toolbarButtonLabels, self._toolbarButtonMinWidths,
        ):
            button.setText('' if collapsed else label)
            button.setMinimumWidth(0 if collapsed else minimumWidth)
            button.setAccessibleName(label.strip())
            button.setToolTip(label.strip() if collapsed else '')
            button.show()

        self.widget.setVisible(not collapsed)
        self.selectRootWidget.setVisible(not collapsed)
        filterLayout.addWidget(self._toolbarToggle)
        self._toolbarToggle.setArrowType(
            Qt.ArrowType.DownArrow if collapsed else Qt.ArrowType.UpArrow,
        )
        toggleLabel = 'Expand toolbar' if collapsed else 'Collapse toolbar'
        self._toolbarToggle.setAccessibleName(toggleLabel)
        self._toolbarToggle.setToolTip(toggleLabel)
        self._toolbarToggle.show()
        if focused in (*self._toolbarButtons, self._toolbarToggle):
            focused.setFocus()

    def _logElapsed(self, label: str) -> None:  # PPITRACKER-48 (new)
        elapsed = time.perf_counter() - self._initStartTime
        _logger.info('%s at %.2fs', label, elapsed)

    def _beginProgress(
        self,
        message: str,
        mode: str,
        rootRanges: dict[str, tuple[int, int]] | None = None,
    ) -> None:
        self._progressMode = mode
        self._progressRootRanges = rootRanges or {}
        self._statusProgressWidget.begin(message)

    def _setProgress(self, percent: int, message: str) -> None:
        self._statusProgressWidget.setProgress(percent, message)

    def _finishProgress(self, message: str) -> None:
        self._statusProgressWidget.finish(message)
        self._progressMode = None
        self._progressRootRanges = {}

    def _onDataProgressChanged(
        self,
        root: str,
        current: int,
        total: int,
        message: str,
    ) -> None:
        rootRange = self._progressRootRanges.get(root)
        if rootRange is None:
            return

        start, end = rootRange
        if total > 0:
            percent = start + round((end - start) * current / total)
        else:
            percent = start
        self._setProgress(percent, message)

    def showEvent(self, event: QShowEvent) -> None:  # PPITRACKER-48 (new)
        super().showEvent(event)
        if not self._openTimeReported:
            self._openTimeReported = True
            elapsed = time.perf_counter() - self._initStartTime
            _logger.info('MainWindow opened in %.2fs', elapsed)
            statusBar = self.statusBar()
            if statusBar is not None:
                statusBar.showMessage(f'UI opened in {elapsed:.2f}s', 5000)

    def _startInitialLoad(self) -> None:
        self._logElapsed('Initial async load started')
        self._beginProgress(
            'Starting update...',
            'initial',
            {
                'assets': (20, 45),
                'shots': (60, 90),
            },
        )
        self._loadColumnsAsync()
        self._loadRoleDataAsync()

    def _loadRoleDataAsync(self) -> None:
        task = LoadRoleDataTask(self._state)
        task.roleDataLoaded.connect(self._onRoleDataLoaded)
        self._roleDataTask = task
        self._threadPool.start(task)

    def _onRoleDataLoaded(self, roleData: 'OrderedDict[Role, list[str]]') -> None:
        self._roleDataTask = None
        self._state.applyRoleData(roleData)
        self._roleManager = self._state.roleManager()
        self._refreshRoleDependentUi()
        self._logElapsed('Role data loaded')

    def _refreshRoleDependentUi(self) -> None:
        if self._cornerWidget is not None:
            text = (
                f'{self._studio.displayName()}'
                f' / {self._roleManager.userName()}'
                f' / {self._roleManager.currentRoleName()}'
            )
            self._cornerWidget.setText(text)
        self.roleManagerButton.setVisible(self._state.isAdmin())

    def _loadColumnsAsync(self) -> None:
        self._setProgress(5, 'Loading column settings...')
        task = LoadColumnsTask(self._api, self._state)
        task.columnsLoaded.connect(self._onColumnsLoaded)
        self._columnsTask = task
        self._threadPool.start(task)

    def _onColumnsLoaded(
        self,
        dbColumns: list[Any],
        roleOverridesByRoot: dict[str, dict[str, str]],
        arrayError: str,
    ) -> None:
        self._columnsTask = None
        if arrayError:
            QMessageBox.warning(
                self, 'Project Array Options',
                f'Could not load project options. Using global lists.\n{arrayError}',
            )
        self._rebuildColumns(dbColumns, roleOverridesByRoot)
        self._logElapsed('Columns loaded')
        self._setProgress(20, 'Column settings loaded.')
        self._beginStagedInitialLoad()

    def _beginStagedInitialLoad(self) -> None:
        # Headers are cheap/local, so set them for both roots immediately -
        # switching tabs looks correct even before any row data has arrived.
        self._assetsTableWidget.refreshColumns(list(self._collectColumns('assets')))
        self._shotsTreeWidget.refreshColumns(list(self._collectColumns('shots')))

        # Keep Assets visible first, then preload Shots so the Shots tab is
        # ready when the user opens it.
        nextRoot = 'shots' if self._currentRoot == 'assets' else None
        self._loadRootStaged(self._currentRoot, nextRoot=nextRoot)

    def _loadRootStaged(self, root: str, nextRoot: str | None) -> None:
        if root in self._loadedRoots or root in self._loadingRoots:
            return

        self._loadingRoots.add(root)
        widget = self._dataWidgets[root]

        def _onStageDone() -> None:
            widget.dataLoaded.disconnect(_onStageDone)
            self._loadingRoots.discard(root)
            self._loadedRoots.add(root)
            self._logElapsed(f'{root.capitalize()} rows loaded')
            # Rows for this root are in; now load its thumbnails.
            self._resetTasks(root)
            thumbStart, thumbEnd = (45, 60) if root == 'assets' else (90, 100)
            self._setProgress(thumbStart, f'Loading {root} thumbnails...')
            thumbnailCount = self._loadThumbnail(root)
            thumbMessage = (
                f'Dispatched {thumbnailCount} {root} thumbnail update(s).'
                if thumbnailCount
                else f'No {root} thumbnails to update.'
            )
            self._setProgress(thumbEnd, thumbMessage)
            self._logElapsed(f'{root.capitalize()} thumbnails dispatched')
            if nextRoot is not None:
                self._loadRootStaged(nextRoot, nextRoot=None)
            else:
                self._finishProgress('Update complete.')

        widget.dataLoaded.connect(_onStageDone)
        rangeStart, _ = self._progressRootRanges.get(root, (0, 100))
        self._setProgress(rangeStart, f'Loading {root} data...')
        widget.refreshData()

    def _genaratedMenu(self):
        # PipelineParameter repository
        self._menuFile = QMenu('File', self)
        self.menuBar().insertMenu(self.menuHelp.menuAction(), self._menuFile)
        self._useCentralWebAction = QAction('Use CentralWeb Repository', self)
        self._useCentralWebAction.setCheckable(True)
        self._useCentralWebAction.setChecked(False)
        self._menuFile.addAction(self._useCentralWebAction)
        self._useCentralWebAction.toggled.connect(
            self._onCentralWebRepositoryToggled
        )

        editMenu = QMenu('Edit', self)
        self.menuBar().insertMenu(self.menuHelp.menuAction(), editMenu)
        self._wrapTextAction = QAction('Wrap Text', self)
        self._wrapTextAction.setCheckable(True)
        self._wrapTextAction.setChecked(self._state.appPrefs().wrapText())
        editMenu.addAction(self._wrapTextAction)
        self._wrapTextAction.toggled.connect(self._onWrapTextToggled)
        self._applyWrapText(self._wrapTextAction.isChecked())

        # Help Menu
        self._actionAboutPpiBreakdown = QAction('About PPI Breakdown...', self)
        self.menuHelp.addAction(self._actionAboutPpiBreakdown)
        self._actionAboutPpiBreakdown.triggered.connect(self._showAboutDialog)
        self._ppiBreakdownHelp = QAction('PPI Breakdown Help', self)
        self.menuHelp.addAction(self._ppiBreakdownHelp)
        self._ppiBreakdownHelp.triggered.connect(self._showHelpDocument)

        # Corner Widget
        text = (
            f'{self._studio.displayName()}'
            f' / {self._roleManager.userName()}'
            f' / {self._roleManager.currentRoleName()}'
        )
        self._cornerWidget = CornerWidget(text, self.menuBar())
        self.menuBar().setCornerWidget(self._cornerWidget)

    def _applyWrapText(self, enabled: bool) -> None:
        for widget in self._dataWidgets.values():
            widget.setWrapText(enabled)

    def _onWrapTextToggled(self, enabled: bool) -> None:
        self._applyWrapText(enabled)
        self._state.appPrefs().setWrapText(enabled)
        self._state.savePrefsToFile()

    def _onCentralWebRepositoryToggled(self, checked: bool) -> None:
        self._service.setUseCentralWebRepository(checked)
        for root in tuple(self._loadedRoots):
            if root != self._currentRoot:
                self._loadedRoots.discard(root)

        sourceName = 'CentralWeb' if checked else 'SQLite'
        self._beginProgress(
            f'Switching PipelineParameter source to {sourceName}...',
            'repository-switch',
            {self._currentRoot: (10, 100)},
        )
        self._refresh()

    def _showAboutDialog(self):
        if self._aboutDialog is None:
            from ppui.desktop.widget.aboutDialog import AboutDialog

            self._aboutDialog = AboutDialog(self._appInfo, self)
        self._aboutDialog.show()

    def _showHelpDocument(self):
        import webbrowser

        url = self._pipelineSetting.preference().get('/ppiToolsDocument/url')
        if url:
            webbrowser.open(url + '/toolList/ppiBreakdown/')

    def _onRefreshClicked(self) -> None:
        for cache in self._thumbnailCache.values():
            cache.clear()
        root = self._currentRoot
        self._beginProgress(
            f'Refreshing {root}...',
            'refresh',
            {root: (10, 85)},
        )
        self._refresh()

    def _onExportCsvClicked(self) -> None:
        widget = self._dataWidgets.get(self._currentRoot)
        if widget:
            widget.exportCsv()

    def _onImportCsvClicked(self) -> None:
        widget = self._dataWidgets.get(self._currentRoot)
        if widget:
            widget.importCsv()

    def _refresh(self, force: bool = False) -> None:
        roots: list[str] = []
        if force or self._currentRoot == 'assets':
            roots.append('assets')
        if force or self._currentRoot == 'shots':
            roots.append('shots')

        if self._progressMode is None:
            rootRanges = {root: (10, 85) for root in roots}
            self._beginProgress('Refreshing data...', 'refresh', rootRanges)

        root = None if force else self._currentRoot
        self._resetTasks(root)
        self._refreshPendingRoots = set(roots)

        for root in roots:
            widget = self._dataWidgets[root]

            def _onRowsLoaded(root: str = root, widget: 'DataWidget' = widget) -> None:
                try:
                    widget.dataLoaded.disconnect(_onRowsLoaded)
                except (RuntimeError, TypeError):
                    pass
                self._refreshPendingRoots.discard(root)
                self._setProgress(90, f'Loading {root} thumbnails...')
                thumbnailCount = self._loadThumbnail(root)
                if thumbnailCount:
                    self._setProgress(
                        95,
                        f'Dispatched {thumbnailCount} {root} thumbnail update(s).',
                    )
                if not self._refreshPendingRoots:
                    self._finishProgress('Refresh complete.')

            widget.dataLoaded.connect(_onRowsLoaded)
            _columns = list(self._collectColumns(root))
            widget.refresh(_columns)

    def _setRootButton(self, root: str) -> None:
        isBlocked = self._rootsButtonGroup.blockSignals(True)
        try:
            if root == 'assets':
                self._assetsButton.setChecked(True)
            elif root == 'shots':
                self._shotsButton.setChecked(True)
        finally:
            self._rootsButtonGroup.blockSignals(isBlocked)

    def _rebuildColumns(
        self,
        dbColumns: list[Any] | None = None,
        roleOverridesByRoot: dict[str, dict[str, str]] | None = None,
    ) -> None:
        # PPITRACKER-48: dbColumns/roleOverridesByRoot are new optional params.
        # They may be prefetched on a background thread (see LoadColumnsTask).
        # When omitted, falls back to the original synchronous fetch, for call
        # sites that run after user interaction (e.g. column manager dialog).
        project = self._project.keyName()
        tempColumns = list(self._dataRepo.loadTemplateColumns(project))
        if dbColumns is None:
            dbColumns = self._api.getColumns()
        tempExistKeys = {col.key() for col in tempColumns}
        for dbCol in dbColumns:
            column = Column.fromDict(dbCol)
            if dbCol['key'] not in tempExistKeys:
                tempColumns.append(column)
            else:
                for i, tempCol in enumerate(tempColumns):
                    if tempCol.key() == dbCol['key']:
                        tempColumns[i] = column
                        break
        if roleOverridesByRoot is None:
            roleOverridesByRoot = {
                root: self._state.columnRoleOverrides(root) for root in ('assets', 'shots')
            }
        for root in ('assets', 'shots'):
            roleOverrides = roleOverridesByRoot.get(root)
            if not roleOverrides:
                continue
            tempColumns = [
                col.withRole(roleOverrides[col.key()])
                if col.key() in roleOverrides and col.root() in ('common', root)
                else col
                for col in tempColumns
            ]
        tempColumns = [self._normalizeAssignmentColumn(col) for col in tempColumns]
        self._columns = sorted(tempColumns, key=lambda c: c.createdAtUtc() or '0')

    def _normalizeAssignmentColumn(self, column: Column) -> Column:
        displayName = ASSIGNMENT_COLUMN_DISPLAY_NAMES.get(column.key())
        if displayName is None or column.displayName() == displayName:
            return column
        data = column.asDict()
        data['display_name'] = displayName
        return Column.fromDict(data)

    def _collectColumns(self, root: str) -> Iterator[Column]:
        columns = [
            col
            for col in self._columns
            if col.visibled() and col.root() in ('common', root)
        ]
        columns = sorted(
            columns,
            key=lambda col: (
                1 if col.key() in ASSIGNMENT_COLUMN_ORDER_INDEX else 0,
                ASSIGNMENT_COLUMN_ORDER_INDEX.get(col.key(), 0),
            ),
        )
        for col in columns:
            if not col.visibled() or col.root() not in ('common', root):
                continue
            yield self._state.displayColumn(col)

    def _manageColumns(self):
        currentWidget = self._dataWidgets.get(self._currentRoot)
        cols = [
            col
            for col in self._columns
            if col.root() in ('common', self._currentRoot)
            and col.key() not in READ_ONLY_COLUMN_KEYS
        ]
        dlg = ColumnListDialog(
            self._api,
            self._project.keyName(),
            self._studio.keyName(),
            self._currentRoot,
            cols,
            currentWidget.getColumnOrder() if currentWidget else [],
            self._dataRepo,
            self._state,
            self,
        )
        dlg.exec()
        if dlg.isChanged():
            self._rebuildColumns()
            # The inactive tab keeps its rows and column objects across tab switches.
            other = 'shots' if self._currentRoot == 'assets' else 'assets'
            self._dataWidgets[other].refreshCommonArrays(self._collectColumns(other))
            self._refresh()

    def _manageRoles(self):
        dlg = RoleManagerDialog(self._state, self)
        dlg.exec()

    def _resetTasks(self, root: str | None = None) -> None:
        for path, task in self._thumbnailPathsTasks.items():
            if root is not None and not path.startswith(root + '/'):
                continue
            task.thumbnailPathsLoaded.disconnect(self._loadThumbnailTask)
        self._thumbnailPathsTasks.clear()
        for path, task in self._thumbnailTasks.items():
            if root is not None and not path.startswith(root + '/'):
                continue
            task.thumbnailLoaded.disconnect(self._updateThumbnailLabel)
        self._thumbnailTasks.clear()

    def _updateThumbnailLabel(self, path: str, image: QImage) -> None:
        pathParts = path.split('/')
        if len(pathParts) < 2:
            return
        root = pathParts[0]
        scaledImage = image.scaled(
            THUMBNAIL_MAX_SIZE,
            THUMBNAIL_MAX_SIZE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        icon = QIcon(QPixmap.fromImage(scaledImage))

        if root in self._thumbnailCache:
            self._thumbnailCache[root][path] = icon

        if path in self._thumbnailTasks:
            self._thumbnailTasks.pop(path)

        widget = self._dataWidgets.get(root)
        if widget is None:
            return

        groupPath = '/'.join(pathParts[1:])
        widget.onThumbnailUpdated(groupPath, icon)

    def _loadThumbnailTask(self, path: str, thumbPaths: ThumbnailPaths) -> None:
        if path not in self._thumbnailPathsTasks:
            return
        self._thumbnailPathsTasks.pop(path)

        pathParts = path.split('/')
        root = pathParts[0]
        if root in self._thumbnailCache and path in self._thumbnailCache[root]:
            widget = self._dataWidgets.get(root)
            if widget is not None:
                groupPath = '/'.join(pathParts[1:])
                widget.onThumbnailUpdated(groupPath, self._thumbnailCache[root][path])
            return

        task = LoadThumbnailTask(
            path,
            thumbPaths,
        )
        task.thumbnailLoaded.connect(self._updateThumbnailLabel)
        self._thumbnailTasks[path] = task
        self._service.threadStart(task)

    def _loadThumbnail(self, root: str | None = None) -> int:
        loadCount = 0
        for value in self._service.iterLatestThumbnailValues():
            if root is not None and not value.location().startswith(root + '/'):
                continue
            groupPath = self._service.valueLocationToGroupPath(value)
            if groupPath is None:
                continue
            _logger.debug('Loading thumbnail for %s', groupPath)
            pathRoot = groupPath.split('/')[0]
            if pathRoot in self._thumbnailCache and groupPath in self._thumbnailCache[pathRoot]:
                widget = self._dataWidgets.get(pathRoot)
                if widget is not None:
                    widgetGroupPath = '/'.join(groupPath.split('/')[1:])
                    widget.onThumbnailUpdated(
                        widgetGroupPath, self._thumbnailCache[pathRoot][groupPath]
                    )  # noqa: E501
                continue

            task = LoadThumbnailPathsTask(
                self._service,
                value,
            )
            task.thumbnailPathsLoaded.connect(self._loadThumbnailTask)
            self._thumbnailPathsTasks[groupPath] = task
            self._service.threadStart(task)
            loadCount += 1
        return loadCount

    def changeRootButtonToggled(self, button: QPushButton, checked: bool) -> None:
        if checked:
            root = 'assets' if button == self._assetsButton else 'shots'
            _logger.debug('Root changed to %s', root)
            if root != self._currentRoot:
                self._currentRoot = root
                self._assetsTableWidget.setVisible(root == 'assets')
                self._shotsTreeWidget.setVisible(root == 'shots')
                self._applyToolbarLayout()
                if root not in self._loadedRoots and root not in self._loadingRoots:
                    self._beginProgress(
                        f'Loading {root}...',
                        'initial-load',
                        {root: (20, 100)},
                    )
                    self._loadRootStaged(root, nextRoot=None)


class CheckableButton(QPushButton):
    def __init__(self, text: str, icon: QIcon | None = None, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCheckable(True)
        self.setMinimumWidth(120)

        if icon is not None:
            self.setIcon(icon)


class DataWidget(QWidget):
    GROUPPATH_ROLE = Qt.ItemDataRole.UserRole + 1
    SORT_ROLE = Qt.ItemDataRole.UserRole + 2
    FILTER_ROLE = Qt.ItemDataRole.UserRole + 3

    dataLoaded: Signal = Signal()  # type: ignore  # PPITRACKER-48 (new)
    dataProgressChanged: Signal = Signal(str, int, int, str)  # type: ignore

    def __init__(
        self,
        service: Service,
        api: ApiClient,
        state: State,
        columns: list[Column],
        thumbnailCache: dict[str, QIcon],
        root: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._api = api
        self._state = state
        self._columns = columns
        self._thumbnailCache = thumbnailCache
        self._root = root
        self._editLocks = EditLockManager(api, self)
        self._directCellLocks: dict[tuple[str, str], EditLock] = {}

        self._vLayout = QVBoxLayout(self)
        self._vLayout.setContentsMargins(0, 0, 0, 0)

        self._model = QStandardItemModel(self)
        self._proxyModel = KeywordFilterProxyModel(self)
        self._proxyModel.setSourceModel(self._model)
        self._proxyModel.setRecursiveFilteringEnabled(True)
        self._proxyModel.setSortRole(self.SORT_ROLE)
        self._proxyModel.setFilterRole(self.FILTER_ROLE)

        self._currentSortKey = 'name'
        self._currentSortDirection = 1
        self._headerMap: list[str] = []
        self._hiddenColumnKeys: set[str] = set()
        self._entities: dict[str, Entity | None] = {}
        self._thumbnailSize = THUMBNAIL_DEFAULT_SIZE

        self._thumbnailItems: dict[str, QStandardItem] = {}
        self._entitiesTask: LoadEntitiesTask | None = None
        self._pendingSelection: list[str] = []
        self._applyGeneration = 0  # PPITRACKER-48 (new): guards batched row population
        self._rowValuesTask: LoadRowValuesTask | None = None
        self._rowValueSnapshot: dict[str, Any] | None = None
        self._rowBuildStarted = 0.0
        self._treeBranchItems: dict[str, QStandardItem] = {}
        self._pipelineItems: list[tuple[QStandardItem, Column, str]] = []

        defaultImg = self._service.defaultThumbnail()
        self._defaultThumbnailIcon = self._buildDefaultThumbnailIcon(defaultImg)
        self._service.defaultThumbnailChanged.connect(self._onDefaultThumbnailChanged)

    def _buildDefaultThumbnailIcon(self, image: QImage) -> QIcon:
        scaledDefault = image.scaled(
            THUMBNAIL_MAX_SIZE,
            THUMBNAIL_MAX_SIZE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        return QIcon(QPixmap.fromImage(scaledDefault))

    def _onDefaultThumbnailChanged(self, image: QImage) -> None:
        # Any rows already rendered before this fires will have used the cheap
        # placeholder; only rows drawn from this point on pick up the styled
        # version, since a full model repaint isn't worth it for a placeholder
        # that's rarely still visible once real thumbnails start arriving.
        self._defaultThumbnailIcon = self._buildDefaultThumbnailIcon(image)

    def _getView(self) -> QAbstractItemView:
        raise NotImplementedError

    def _getHorizontalHeader(self) -> QHeaderView:
        raise NotImplementedError

    def _getVisibleColumns(self) -> list[Column]:
        raise NotImplementedError

    def _updateFrozenColumns(self) -> None:
        raise NotImplementedError

    def _applyThumbnailSize(self) -> None:
        raise NotImplementedError

    def _buildProgressMessage(self, groupKeyNames: list[str], endIdx: int) -> str:
        fallback = f'Building {self._root} rows ({endIdx}/{len(groupKeyNames)})...'
        if self._root not in ('assets', 'shots') or not groupKeyNames or endIdx <= 0:
            return fallback

        currentGroup = groupKeyNames[min(endIdx - 1, len(groupKeyNames) - 1)]
        groupParts = [part for part in currentGroup.split('/') if part]
        if len(groupParts) < 2:
            return fallback

        return (
            f'Building {self._root} rows: '
            f'{groupParts[0]}/{groupParts[1]}'
        )

    def _rowHeight(self) -> int:
        # Keep space for the full thumbnail and padding at every slider value.
        return max(ROW_DEFAULT_HEIGHT, self._thumbnailSize + ROW_HEIGHT_PADDING)

    def _rowSizeHint(self) -> QSize:
        return QSize(0, self._rowHeight())

    def _setupWrappedRows(self, frozenView: QTableView | QTreeView) -> None:
        self._frozenWrapView = frozenView
        self._wrapLayoutTimer = QTimer(self)
        self._wrapLayoutTimer.setSingleShot(True)
        self._wrapLayoutTimer.timeout.connect(self._layoutWrappedRows)
        self._getHorizontalHeader().sectionResized.connect(self._scheduleWrappedRows)
        self._proxyModel.rowsInserted.connect(self._scheduleWrappedRows)
        self._proxyModel.rowsRemoved.connect(self._scheduleWrappedRows)
        self._proxyModel.layoutChanged.connect(self._scheduleWrappedRows)
        self._proxyModel.modelReset.connect(self._scheduleWrappedRows)
        self._proxyModel.dataChanged.connect(self._onWrappedDataChanged)

    def _onWrappedDataChanged(self, _topLeft, _bottomRight, roles) -> None:
        if not roles or any(
            role in roles for role in (
                Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.FontRole, Qt.ItemDataRole.SizeHintRole,
            )
        ):
            self._scheduleWrappedRows()

    def _scheduleWrappedRows(self, *_args) -> None:
        if self._getView().wordWrap():
            self._wrapLayoutTimer.start(0)

    def setWrapText(self, enabled: bool) -> None:
        view = self._getView()
        view.setWordWrap(enabled)
        self._frozenWrapView.setWordWrap(enabled)
        if isinstance(view, QTableView):
            mode = (
                QHeaderView.ResizeMode.ResizeToContents if enabled
                else QHeaderView.ResizeMode.Interactive
            )
            view.verticalHeader().setSectionResizeMode(mode)
            if not enabled:
                for row in range(view.model().rowCount()):
                    view.setRowHeight(row, self._rowHeight())
        self._layoutWrappedRows()

    def _layoutWrappedRows(self) -> None:
        view = self._getView()
        if isinstance(view, QTreeView):
            view.doItemsLayout()
            self._frozenWrapView.doItemsLayout()
        elif view.wordWrap():
            view.resizeRowsToContents()
        self._updateFrozenColumns()
        view.viewport().update()
        self._frozenWrapView.viewport().update()

    def thumbnailIconSize(self) -> QSize:
        return QSize(self._thumbnailSize, self._thumbnailSize)

    def suggestionValues(self, root: str) -> list[str]:
        mainWindow = self.window()
        dataWidgets = getattr(mainWindow, '_dataWidgets', {})
        sourceWidget = dataWidgets.get(root)
        if sourceWidget is None:
            return []
        return sorted(sourceWidget._entities, key=str.casefold)

    def _thumbnailColumnWidth(self) -> int:
        return max(150, self._thumbnailSize + THUMBNAIL_COLUMN_PADDING)

    def _thumbnailColumnIndex(self) -> int | None:
        try:
            return self._headerMap.index('thumbnail')
        except ValueError:
            return None

    def setThumbnailSize(self, size: int) -> None:
        self._thumbnailSize = size
        self._applyThumbnailSize()

    def _updateThumbnailSizeLabel(self) -> None:
        label = getattr(self, '_thumbnailSizeValueLabel', None)
        if label is not None:
            label.setText(f'{self._thumbnailSize}px')

    def _getTypedValue(self, val: Any, dtype: str) -> Any:
        if val == '' or val is None:
            if dtype == 'int':
                return -999999999
            elif dtype == 'float':
                return -999999999.0
            return ''

        try:
            if dtype == 'int':
                return int(val)
            elif dtype == 'float':
                return float(val)
            elif dtype == 'bool':
                return str(val).lower() in ('true', '1')
        except (ValueError, TypeError):
            if dtype == 'int':
                return -999999999
            elif dtype == 'float':
                return -999999999.0

        return str(val).lower()

    def enableCustomSorting(self):
        header = self._getHorizontalHeader()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.sectionClicked.connect(self.onHeaderSectionClicked)

    def enableColumnReordering(self):
        header = self._getHorizontalHeader()
        header.setSectionsMovable(True)

        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self.showHeaderContextMenu)

    def showHeaderContextMenu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        saveUserAction = menu.addAction('Save Column Order for User')
        saveProjectAction = menu.addAction('Save Column Order for Project')
        _canSaveProjectOrder = self._state.hasPermission(Permission.CanSaveProjectColumnOrder)
        saveProjectAction.setVisible(_canSaveProjectOrder)
        resetAction = menu.addAction('Reset User Column Order')

        action = menu.exec(self._getHorizontalHeader().mapToGlobal(pos))
        if action == saveUserAction:
            self._onSaveUserColumnOrder()
        elif action == saveProjectAction:
            self._onSaveProjectColumnOrder()
        elif action == resetAction:
            self._onResetColumnOrder()

    def _visibleColumnCount(self) -> int:
        return len([key for key in self._headerMap if key not in self._hiddenColumnKeys])

    def _setColumnVisible(self, key: str, visible: bool) -> None:
        if key in ALWAYS_VISIBLE_COLUMN_KEYS:
            return
        if visible:
            self._hiddenColumnKeys.discard(key)
        elif self._visibleColumnCount() > 1:
            self._hiddenColumnKeys.add(key)
        self._applyColumnVisibility()

    def _showAllColumns(self) -> None:
        self._hiddenColumnKeys.clear()
        self._applyColumnVisibility()

    def _applyColumnVisibility(self) -> None:
        hiddenKeys = self._hiddenColumnKeys.intersection(self._headerMap)
        hiddenKeys = hiddenKeys.difference(ALWAYS_VISIBLE_COLUMN_KEYS)
        self._hiddenColumnKeys = hiddenKeys
        view = self._getView()
        for idx, key in enumerate(self._headerMap):
            view.setColumnHidden(idx, key in hiddenKeys)
        self._updateFrozenColumns()

    def _refreshColumnVisibilityCombo(self) -> None:
        combo = getattr(self, '_columnVisibilityCombo', None)
        if combo is not None:
            combo.setColumns(self._getVisibleColumns(), self._hiddenColumnKeys)

    def getColumnOrder(self) -> list[str]:
        header = self._getHorizontalHeader()
        orderKeys: list[str] = []
        for visualIdx in range(header.count()):
            logicalIdx = header.logicalIndex(visualIdx)
            if 0 <= logicalIdx < len(self._headerMap):
                orderKeys.append(self._headerMap[logicalIdx])
        return orderKeys

    def _onResetColumnOrder(self) -> None:
        reply = QMessageBox.question(
            self,
            'Confirm Reset',
            'Are you sure you want to reset the data?\nThis action cannot be undone.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.saveColumnOrder([], str(Sections.USER), self._root)
            self.refresh()

    def _onSaveUserColumnOrder(self) -> None:
        self.saveColumnOrder(self.getColumnOrder(), str(Sections.USER), self._root)

    def _onSaveProjectColumnOrder(self) -> None:
        self.saveColumnOrder(self.getColumnOrder(), str(Sections.PROJECT), self._root)

    def saveColumnOrder(
        self,
        columnKeys: list[str],
        section: str,
        root: str,
    ) -> None:
        self._state.setColumnOrder(columnKeys, section, root)

    def applyColumnOrder(self, columnKeys: list[str]) -> None:
        if not columnKeys:
            return

        header = self._getHorizontalHeader()
        keyToLogical = {key: i for i, key in enumerate(self._headerMap)}

        header.blockSignals(True)
        try:
            currentVisualIdx = 0
            for key in columnKeys:
                if key in keyToLogical:
                    logicalIdx = keyToLogical[key]
                    oldVisualIdx = header.visualIndex(logicalIdx)
                    if oldVisualIdx != currentVisualIdx:
                        header.moveSection(oldVisualIdx, currentVisualIdx)
                    currentVisualIdx += 1
        finally:
            header.blockSignals(False)

    def getSavedColumnOrder(self, root: str) -> list[str]:
        return self._state.columnOrder(root)

    def onHeaderSectionClicked(self, logicalIndex: int):
        if logicalIndex < 0 or logicalIndex >= len(self._headerMap):
            return

        desc = Qt.SortOrder.DescendingOrder
        asc = Qt.SortOrder.AscendingOrder
        colKey = self._headerMap[logicalIndex]

        if colKey == 'thumbnail':
            if self._currentSortKey in self._headerMap:
                prevIdx = self._headerMap.index(self._currentSortKey)
                prevOrder = asc if self._currentSortDirection == 1 else desc
                self._getHorizontalHeader().setSortIndicator(prevIdx, prevOrder)
                _logger.debug(
                    'Set sort indicator: index=%d, order=%s',
                    prevIdx,
                    'asc' if prevOrder == asc else 'desc',
                )
            return

        header = self._getHorizontalHeader()

        if self._currentSortKey == colKey:
            new_order = desc if self._currentSortDirection == 1 else asc
        else:
            new_order = asc

        self._currentSortKey = colKey
        self._currentSortDirection = 1 if new_order == asc else -1

        header.setSortIndicator(logicalIndex, new_order)
        self._proxyModel.sort(logicalIndex, new_order)
        _logger.debug(
            'Header clicked: index=%d, key=%s, new_order=%s',
            logicalIndex,
            colKey,
            'asc' if new_order == asc else 'desc',
        )

    def setupFilterWidget(self):
        self._filterWidget = QWidget(self)
        self._filterLayout = QHBoxLayout(self._filterWidget)
        self._filterLayout.setContentsMargins(0, 0, 0, 0)
        self._filterSpacer = QSpacerItem(
            1,
            0,
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum,
        )
        self._filterLabel = QLabel('Filter keyword: ', self)
        self._filterLineEdit = QLineEdit(self)
        self._filterLineEdit.setPlaceholderText('Space separated for AND search')
        self._filterLineEdit.setMinimumWidth(160)
        self._filterLineEdit.setMaximumWidth(320)
        palette = self._filterLineEdit.palette()
        placeholderColor = QColor('gray')
        palette.setColor(QPalette.ColorRole.PlaceholderText, placeholderColor)
        self._filterLineEdit.setPalette(palette)
        if hasattr(self._filterLineEdit, 'setClearButtonEnabled'):
            self._filterLineEdit.setClearButtonEnabled(True)
        self._filterLineEdit.textChanged.connect(self._proxyModel.setKeywordFilterPattern)
        self._filterHistoryButton = FilterHistoryButton(
            self._filterLineEdit, self._state, self._root, self,
        )
        _logger.info(
            '[FILTER_HISTORY_V1] enabled for %s; mainWindow source: %s', self._root, __file__,
        )
        self._columnVisibilityCombo = ColumnVisibilityComboBox(self)
        self._columnVisibilityCombo.setFixedWidth(140)
        self._columnVisibilityCombo.columnVisibilityChanged.connect(self._setColumnVisible)
        self._thumbnailSizeLabel = QLabel('Thumbnail:', self)
        self._thumbnailSizeSlider = QSlider(Qt.Orientation.Horizontal, self)
        self._thumbnailSizeSlider.setRange(50, THUMBNAIL_MAX_SIZE)
        self._thumbnailSizeSlider.setValue(self._thumbnailSize)
        self._thumbnailSizeSlider.setFixedWidth(160)
        self._thumbnailSizeValueLabel = QLabel('', self)
        self._thumbnailSizeValueLabel.setMinimumWidth(42)
        self._thumbnailSizeSlider.valueChanged.connect(self.setThumbnailSize)
        self._updateThumbnailSizeLabel()
        self._filterLayout.addWidget(self._thumbnailSizeLabel)
        self._filterLayout.addWidget(self._thumbnailSizeSlider)
        self._filterLayout.addWidget(self._thumbnailSizeValueLabel)
        self._filterLayout.addItem(self._filterSpacer)
        self._filterLayout.addWidget(self._filterLabel)
        self._filterLayout.addWidget(self._filterLineEdit)
        self._filterLayout.addWidget(self._columnVisibilityCombo)
        self._vLayout.insertWidget(0, self._filterWidget)

    def filterLayout(self) -> QHBoxLayout:
        return self._filterLayout

    def _getGroups(self) -> Iterator[Group]:
        for group in self._service.iterGroups(self._root):
            yield group

    def onThumbnailUpdated(self, group: str, icon: QIcon):
        item = self._thumbnailItems.get(group)
        if item is not None:
            item.setIcon(icon)

    @staticmethod
    def _isReadOnlyColumn(column: Column) -> bool:
        return (
            column.key() in READ_ONLY_COLUMN_KEYS
            or column.dataType() == 'pipeline_parameter'
        )

    def _canEditColumn(self, column: Column) -> bool:
        # A parameter is editable only when both global permission and column role pass.
        return (
            self._state.hasPermission(Permission.CanEditParameters)
            and self._state.currentRole().value >= column.role().value
        )

    def _editableParameterColumns(self) -> list[Column]:
        editableByKey = {
            col.key(): col
            for col in self._getVisibleColumns()
            if not self._isReadOnlyColumn(col) and self._canEditColumn(col)
        }
        orderedColumns = [
            editableByKey.pop(key)
            for key in self.getColumnOrder()
            if key in editableByKey
        ]
        orderedColumns.extend(editableByKey.values())
        return orderedColumns

    def columnForIndex(self, index: QModelIndex) -> Column | None:
        if not index.isValid() or not 0 <= index.column() < len(self._headerMap):
            return None
        key = self._headerMap[index.column()]
        return next((col for col in self._getVisibleColumns() if col.key() == key), None)

    def valueForIndex(self, index: QModelIndex, column: Column) -> Any:
        group = index.data(self.GROUPPATH_ROLE)
        entity = self._entities.get(group)
        if entity is None:
            return ''
        return entity.data().get(column.key(), '')

    def canDirectEditCell(self, index: QModelIndex, showWarning: bool = True) -> bool:
        group = index.data(self.GROUPPATH_ROLE)
        column = self.columnForIndex(index)
        if group is None or column is None:
            return False

        if self._isReadOnlyColumn(column):
            if showWarning:
                QMessageBox.information(
                    self,
                    'Read Only',
                    f'"{column.displayName()}" cannot be edited directly.',
                )
            return False

        if not self._canEditColumn(column):
            if showWarning:
                QMessageBox.information(
                    self,
                    'Permission Denied',
                    (
                        f'"{column.displayName()}" requires '
                        f'{column.roleDisplayName()} role or higher.'
                    ),
                )
            return False

        return True

    def saveDirectCellEdit(self, index: QModelIndex, column: Column, value: Any) -> bool:
        group = index.data(self.GROUPPATH_ROLE)
        if group is None:
            return False

        if not self.canDirectEditCell(index):
            return False

        key = column.key()
        lock = self._directCellLocks.get((str(group), key))
        if lock is None:
            QMessageBox.warning(
                self,
                'Edit Lock Missing',
                'The edit lock is no longer active. Please reopen the cell and try again.',
            )
            return False
        targetGroups = [group]
        changeData = {key: value}

        existingValueGroups: list[str] = []
        for targetGroup in targetGroups:
            entity = self._entities.get(targetGroup)
            oldValue = entity.data().get(key, '') if entity is not None else ''
            if oldValue is not None and str(oldValue) != '' and str(oldValue) != str(value):
                existingValueGroups.append(targetGroup)

        if existingValueGroups:
            if len(existingValueGroups) == 1:
                message = (
                    f'"{column.displayName()}" already has an old value '
                    f'for "{existingValueGroups[0]}".\n\n'
                    'Click Ok to replace the old value with the new value, '
                    'or Cancel to keep the old value.'
                )
            else:
                previewGroups = ', '.join(existingValueGroups[:5])
                if len(existingValueGroups) > 5:
                    previewGroups += f', and {len(existingValueGroups) - 5} more'
                message = (
                    f'"{column.displayName()}" already has old values in '
                    f'{len(existingValueGroups)} selected rows:\n'
                    f'{previewGroups}\n\n'
                    'Click Ok to replace the old values with the new value, '
                    'or Cancel to keep the old values.'
                )
            confirm = QMessageBox.question(
                self,
                'Confirm Replace Values',
                message,
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if confirm != QMessageBox.StandardButton.Ok:
                return False

        updateCount = 0
        try:
            for targetGroup in targetGroups:
                entity = self._entities.get(targetGroup)
                oldValue = entity.data().get(key, '') if entity is not None else ''
                if str(oldValue) == str(value):
                    continue

                if entity is not None:
                    self._api.updateEntity(
                        entity.id(), self._root, targetGroup, changeData, lockToken=lock.token,
                    )
                else:
                    self._api.createEntity(self._root, targetGroup, changeData)
                self.updateSingleEntity(targetGroup, changeData)
                updateCount += 1
            return True
        except Exception as ex:
            QMessageBox.critical(self, 'Error', str(ex))
            return False
        finally:
            self.releaseDirectCellLock(str(group), key)

    def beginDirectCellEdit(
        self,
        index: QModelIndex,
    ) -> bool:
        if not self.canDirectEditCell(index):
            return False
        group = index.data(self.GROUPPATH_ROLE)
        column = self.columnForIndex(index)
        if not group or column is None:
            return False
        entity = self._entities.get(group)
        if entity is None or not entity.id():
            QMessageBox.information(
                self,
                'Edit Unavailable',
                'This row has not been saved yet. Open Edit Entity to create it first.',
            )
            return False
        try:
            # Direct cell editing also reserves the entire entity. This keeps
            # the lock scope consistent with the full Edit Entity dialog.
            lock = self._editLocks.acquireEntities([entity.id()])
        except EditLockConflictError as ex:
            QMessageBox.information(self, 'Already Being Edited', str(ex))
            return False
        except Exception as ex:
            QMessageBox.warning(
                self,
                'Lock Service Unavailable',
                f'Unable to start safe editing.\n\n{ex}',
            )
            return False
        try:
            fresh, changes = self._recentEditsForGroup(str(group), entity)
            if not self._confirmRecentChanges(str(group), changes, {column.key()}):
                self._editLocks.release(lock)
                return False
            self._entities[group] = Entity.fromDict(fresh)
            self.updateSingleEntity(str(group), fresh.get('data', {}))
        except Exception as ex:
            try:
                self._editLocks.release(lock)
            except Exception:
                _logger.exception('Could not release lock after refresh failure')
            QMessageBox.warning(self, 'Unable to Check Recent Changes', str(ex))
            return False
        self._directCellLocks[(str(group), column.key())] = lock
        selectionModel = self._getView().selectionModel()
        if selectionModel is not None:
            selectionModel.setCurrentIndex(
                index,
                (
                    QItemSelectionModel.SelectionFlag.ClearAndSelect
                    | QItemSelectionModel.SelectionFlag.Rows
                ),
            )
        # PySide's QAbstractItemView.edit() returns None even after it opens an
        # editor.  Do not treat that as a failure: doing so releases the lock
        # before the delegate can save the edited value.
        self._getView().edit(index)
        return True

    def releaseDirectCellLock(self, group: str, fieldKey: str) -> None:
        lock = self._directCellLocks.pop((group, fieldKey), None)
        try:
            self._editLocks.release(lock)
        except Exception as ex:
            _logger.warning('Failed to release tracker cell lock: %s', ex)

    def _recentEditsForGroup(
        self, group: str, entity: Entity,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        fresh = self._api.getLatestEntityForEdit(self._root, group, entity.id())
        history = self._api.getHistory(entity.id(), raiseErrors=True) or []
        changes = recentFieldChanges(fresh.get('data') or {}, history)
        user, studio = self._api.editHistoryIdentity()
        return fresh, excludeOwnRecentChanges(changes, user, studio)

    def _confirmRecentChanges(
        self, group: str, changes: dict[str, Any], fieldKeys: set[str] | None = None,
    ) -> bool:
        relevant = [(key, info) for key, info in changes.items()
                    if fieldKeys is None or key in fieldKeys]
        if not relevant:
            return True
        names = {column.key(): column.displayName() for column in self._columns}
        lines = [f"{names.get(key, key)}: {info['user']} ({info['studio']}) at {info['time']}\n"
                 f"Latest value: {info['value']}" for key, info in relevant]
        return QMessageBox.question(
            self, 'Recently Edited',
            f'Changes to {group} in the last five minutes:\n\n' + '\n\n'.join(lines)
            + '\n\nContinue editing?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def showCellContextMenu(self, view: QAbstractItemView, pos: QPoint) -> None:
        index = view.indexAt(pos)
        if not index.isValid():
            return

        selectedGroups = self._getSelection()
        clickedGroup = index.data(self.GROUPPATH_ROLE)
        isMultiSelectedClick = clickedGroup in selectedGroups and len(selectedGroups) > 1

        historyItems = self._historyItemsForSelection(clickedGroup, selectedGroups)

        menu = QMenu(view)
        editAction = menu.addAction('Edit in Cell')
        editAction.setEnabled(
            not isMultiSelectedClick and self.canDirectEditCell(index, showWarning=False)
        )
        menu.addSeparator()
        clearAction = menu.addAction('Clear Selected Content')
        column = self.columnForIndex(index)
        clearAction.setEnabled(
            self.canDirectEditCell(index, showWarning=False)
            and column is not None
            and column.dataType() in ('string', 'array', 'assets', 'shots')
        )
        menu.addSeparator()
        historyAction = menu.addAction('History')
        historyAction.setEnabled(bool(historyItems))

        selectedAction = menu.exec(view.viewport().mapToGlobal(pos))
        if selectedAction == editAction:
            self.beginDirectCellEdit(index)
        elif selectedAction == clearAction:
            self.clearSelectedContent(index)
        elif selectedAction == historyAction:
            self.showHistoryDialog(historyItems)

    def clearSelectedContent(self, index: QModelIndex) -> None:
        if not self.canDirectEditCell(index):
            return
        column = self.columnForIndex(index)
        if column is None or column.dataType() not in ('string', 'array', 'assets', 'shots'):
            return
        clickedGroup = index.data(self.GROUPPATH_ROLE)
        selectedGroups = self._getSelection()
        groups = selectedGroups if clickedGroup in selectedGroups else [clickedGroup]
        key = column.key()
        targets = []
        for group in dict.fromkeys(groups):
            entity = self._entities.get(group)
            if entity is not None and entity.data().get(key) not in (None, ''):
                targets.append((group, entity))
        if not targets:
            return
        try:
            lock = self._editLocks.acquire(
                tuple(LockTarget(entity.id(), 'cell', key) for _, entity in targets),
            )
        except EditLockConflictError as ex:
            QMessageBox.information(self, 'Already Being Edited', str(ex))
            return
        except Exception as ex:
            QMessageBox.warning(
                self,
                'Lock Service Unavailable',
                f'Unable to clear content safely.\n\n{ex}',
            )
            return

        completed = 0
        try:
            answer = QMessageBox.question(
                self,
                'Clear Selected Content',
                f'Clear "{column.displayName()}" in {len(targets)} row(s)?\n\n'
                'Other columns and the rows will be kept.',
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Ok:
                return
            data = {key: ''}
            if len(targets) > 1:
                self._api.updateEntitiesAtomically(
                    self._root,
                    [
                        {'id': str(entity.id()), 'group': str(group)}
                        for group, entity in targets
                    ],
                    data,
                    lock.token,
                )
            for group, entity in targets:
                if len(targets) == 1:
                    self._api.updateEntity(
                        entity.id(), self._root, group, data, lockToken=lock.token,
                    )
                self.updateSingleEntity(group, data)
                completed += 1
        except Exception as ex:
            QMessageBox.critical(
                self, 'Clear Content Failed',
                f'Cleared {completed} of {len(targets)} rows before the error.\n{ex}',
            )
        finally:
            try:
                self._editLocks.release(lock)
            except Exception as ex:
                _logger.warning('Failed to release tracker cell locks: %s', ex)

    def _historyItemsForSelection(
        self,
        clickedGroup: str | None,
        selectedGroups: list[str],
    ) -> list[tuple[str, str]]:
        groups = selectedGroups if clickedGroup in selectedGroups else [clickedGroup]
        historyItems: list[tuple[str, str]] = []
        for group in groups:
            if not group:
                continue
            entity = self._entities.get(group)
            entityID = entity.id() if entity is not None else ''
            if entityID:
                historyItems.append((entityID, str(group)))
        return historyItems

    def showHistoryDialog(self, historyItems: list[tuple[str, str]]) -> None:
        if not historyItems:
            return
        entityID, entityName = historyItems[0]
        dialog = HistoryDialog(
            self._api,
            entityID,
            entityName,
            entityItems=historyItems,
            parent=self,
        )
        selectedGroups = self._getSelection()
        if dialog.exec() == QDialog.DialogCode.Accepted:
            rollbackResult = dialog.rollbackResult()
            if rollbackResult is not None:
                group, data = rollbackResult
                self.updateSingleEntity(group, data)
                if selectedGroups:
                    self._setSelection(selectedGroups)
            else:
                self.refreshData()

    def onDoubleClick(self, index: QModelIndex):
        group = index.data(self.GROUPPATH_ROLE)
        if group is None:
            return

        editableColumns = self._editableParameterColumns()
        if not editableColumns:
            QMessageBox.information(
                self,
                'Permission Denied',
                'You do not have permission to edit any parameters.',
            )
            return

        if 0 <= index.column() < len(self._headerMap):
            clickedKey = self._headerMap[index.column()]
            clickedColumn = next(
                (col for col in self._columns if col.key() == clickedKey),
                None,
            )
            if clickedColumn is not None and self._isReadOnlyColumn(clickedColumn):
                QMessageBox.information(
                    self,
                    'Read Only',
                    f'"{clickedColumn.displayName()}" cannot be edited.',
                )
                return

            if (
                clickedColumn is not None
                and not self._isReadOnlyColumn(clickedColumn)
                and not self._canEditColumn(clickedColumn)
            ):
                # Block opening the parameter dialog when the clicked column role is higher.
                QMessageBox.information(
                    self,
                    'Permission Denied',
                    (
                        f'"{clickedColumn.displayName()}" requires '
                        f'{clickedColumn.roleDisplayName()} role or higher.'
                    ),
                )
                return

        groups = self._getSelection()
        if group not in groups:
            groups = [group]
        else:
            groups = list(dict.fromkeys(groups))
        entities = [
            entity.asDict() if entity is not None else None
            for entity in (self._entities.get(selectedGroup) for selectedGroup in groups)
        ]
        entityIDs = []
        for selectedGroup in groups:
            entity = self._entities.get(selectedGroup)
            if entity is None or not entity.id():
                QMessageBox.information(
                    self,
                    'Edit Unavailable',
                    f'"{selectedGroup}" has not been saved yet. Refresh the tracker and try again.',
                )
                return
            entityIDs.append(entity.id())
        try:
            lock = self._editLocks.acquireEntities(entityIDs)
        except EditLockConflictError as ex:
            QMessageBox.information(self, 'Already Being Edited', str(ex))
            return
        except Exception as ex:
            QMessageBox.warning(
                self,
                'Lock Service Unavailable',
                f'Unable to start safe editing.\n\n{ex}',
            )
            return
        try:
            refreshed = []
            for selectedGroup in groups:
                entity = self._entities[selectedGroup]
                fresh, changes = self._recentEditsForGroup(selectedGroup, entity)
                if not self._confirmRecentChanges(selectedGroup, changes):
                    self._editLocks.release(lock)
                    return
                refreshed.append(fresh)
            entities = refreshed
        except Exception as ex:
            try:
                self._editLocks.release(lock)
            except Exception:
                _logger.exception('Could not release lock after refresh failure')
            QMessageBox.warning(self, 'Unable to Check Recent Changes', str(ex))
            return
        dlg = EntityEditorDialog(
            self._api,
            self._root,
            groups,
            editableColumns,
            entities,
            self,
            columnOrder=self.getColumnOrder(),
            suggestions={
                root: self.suggestionValues(root)
                for root in ('assets', 'shots')
            },
            lockToken=lock.token,
        )

        def showLockLost(token: str) -> None:
            if token == lock.token:
                QMessageBox.warning(
                    dlg,
                    'Edit Lock Expired',
                    'Your edit lock could not be renewed. Save is no longer safe. '
                    'Copy your changes, close this dialog, and open it again.',
                )

        self._editLocks.lockLost.connect(showLockLost)
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                newRoot, savedGroups, newData = dlg.getSavedInfo()
                if newRoot != self._root:
                    self.refresh()
                else:
                    for savedGroup in savedGroups:
                        self.updateSingleEntity(savedGroup, newData)
        finally:
            self._editLocks.lockLost.disconnect(showLockLost)
            try:
                self._editLocks.release(lock)
            except Exception as ex:
                _logger.warning('Failed to release tracker entity lock: %s', ex)

    def _getSelection(self) -> list[str]:
        selectedPaths: list[str] = []
        for index in self._getView().selectionModel().selectedRows():
            path = index.data(self.GROUPPATH_ROLE)
            if path:
                selectedPaths.append(path)
        return selectedPaths

    def _setSelection(self, paths: list[str]) -> None:
        def _searchProxyIndex(parentIdx: QModelIndex):
            for row in range(self._proxyModel.rowCount(parentIdx)):
                idx = self._proxyModel.index(row, 0, parentIdx)
                path = idx.data(self.GROUPPATH_ROLE)
                if path in targetPaths:
                    selectionModel.select(
                        idx,
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows,  # noqa: E501
                    )
                    self._getView().scrollTo(idx)

                if self._proxyModel.hasChildren(idx):
                    _searchProxyIndex(idx)

        if not paths:
            return

        targetPaths = set(paths)
        selectionModel = self._getView().selectionModel()
        selectionModel.clearSelection()

        _searchProxyIndex(QModelIndex())

    def refreshCommonArrays(self, columns: Iterator[Column]) -> None:
        shared = {
            col.key(): col for col in columns
            if col.root() == 'common' and col.dataType() == 'array'
        }
        for index, col in enumerate(self._columns):
            if col.root() == 'common' and col.key() in shared:
                self._columns[index] = shared[col.key()]

    def refresh(self, columns: list[Column] | None = None) -> None:
        self._pendingSelection = self._getSelection()
        self.refreshColumns(columns)
        self.refreshData()

    def _columnHeaderLabel(self, column: Column) -> str:
        return column.displayName()

    def refreshColumns(self, columns: list[Column] | None = None) -> None:
        if columns is not None:
            self._columns = columns

        visible_cols = self._getVisibleColumns()
        displayColumns = [self._columnHeaderLabel(col) for col in visible_cols]

        self._model.setColumnCount(len(displayColumns))
        self._model.setHorizontalHeaderLabels(displayColumns)
        self._headerMap = [col.key() for col in visible_cols]
        self._proxyModel.setColumnFilterNames(visible_cols)
        self._applyColumnVisibility()
        self._refreshColumnVisibilityCombo()

    def _csvColumns(self, displayedOnly: bool) -> list[Column]:
        columns = {col.key(): col for col in self._getVisibleColumns() if col.key() != 'thumbnail'}
        return [
            columns[key] for key in self.getColumnOrder()
            if key in columns and (not displayedOnly or key not in self._hiddenColumnKeys)
        ]

    def exportCsv(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle('Export CSV')
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('Which columns do you want to export?'))
        allColumns = QRadioButton('All columns')
        displayedOnly = QRadioButton('Currently displayed columns')
        allColumns.setChecked(True)
        layout.addWidget(allColumns)
        layout.addWidget(displayedOnly)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton('Export', QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if not dialog.exec():
            return

        columns = self._csvColumns(displayedOnly.isChecked())
        if not columns:
            QMessageBox.information(self, 'Export CSV', 'There are no columns to export.')
            return

        filePath, _ = QFileDialog.getSaveFileName(
            self,
            'Export CSV',
            '',
            'CSV Files (*.csv)',
        )
        if not filePath:
            return

        try:
            _logger.debug('Exporting CSV to %s', filePath)
            with open(filePath, 'w', newline='', encoding='utf-8-sig') as f:
                writer = csv.writer(f)

                writer.writerow([col.key() for col in columns])

                # Data
                allGroups = [grp.keyName() for grp in self._getGroups()]
                sortedKeys = sorted(allGroups)

                for key in sortedKeys:
                    entity = self._entities.get(key)

                    row: list[str] = []
                    for col in columns:
                        colKey = col.key()
                        if col.dataType() == 'pipeline_parameter':
                            row.append(self._getPipelineParameterColumnValue(col, key))
                        elif colKey in GENERATED_COLUMN_KEYS:
                            row.append(self._getGeneratedValue(colKey, key))
                        elif colKey == 'name':
                            row.append(key)
                        else:
                            val = ''
                            if entity:
                                val = entity.data().get(colKey, '')
                            row.append(str(val))
                    writer.writerow(row)

            _logger.debug('CSV export completed: %s', filePath)
            QMessageBox.information(self, 'Success', f'Exported to {filePath}')

        except Exception as e:
            _logger.exception('Error exporting CSV')
            QMessageBox.critical(self, 'Error', str(e))

    def _validateImportValue(self, value: str | Any, column: Column) -> str | None:
        dtype = column.dataType()

        if not value:
            return None

        if dtype == 'int':
            try:
                int(value)
                return 'valid'
            except ValueError:
                return 'error'
        elif dtype == 'float':
            try:
                float(value)
                return 'valid'
            except ValueError:
                return 'error'
        elif dtype == 'bool':
            if str(value).lower() in ('true', 'false', '0', '1'):
                return 'valid'
            return 'error'
        elif dtype in ('array', 'assets', 'shots'):
            isGeneratedSelect = dtype in ('assets', 'shots')
            options = (
                self.suggestionValues(dtype)
                if isGeneratedSelect
                else column.config().get('options', [])
            )
            isMulti = isGeneratedSelect or column.config().get('multi_select', False)
            if isMulti:
                vals = [v.strip() for v in str(value).split(',')]
                for v in vals:
                    if v and v not in options:
                        return 'warning'
            else:
                if str(value) not in options:
                    return 'warning'
        return 'valid'

    def importCsv(self) -> None:
        filePath, _ = QFileDialog.getOpenFileName(
            self,
            'Import CSV',
            '',
            'CSV Files (*.csv)',
        )
        if not filePath:
            return

        try:
            _logger.debug('Importing CSV from %s', filePath)
            changes: list[CsvEntityData] = []
            validGroups = {grp.keyName() for grp in self._getGroups()}
            columnMap = {c.key(): c for c in self._columns}
            with open(filePath, 'r', newline='', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f)

                if reader.fieldnames is not None and 'name' not in reader.fieldnames:
                    raise ValueError('CSV must have a "name" column to identify entities.')

                csvHeaders = reader.fieldnames
                if csvHeaders is None:
                    raise ValueError('CSV file is empty or invalid.')
                validKeys = {col.key() for col in self._columns}
                # Filter out read-only columns from the display columns
                # This ensures that only editable columns are considered for import
                displayColumns = [
                    header
                    for header in csvHeaders
                    if header in validKeys
                    and not self._isReadOnlyColumn(columnMap[header])
                ]

                for row in reader:
                    name = row.get('name')
                    if not name or name not in validGroups:
                        continue

                    dataEntity = self._entities.get(name)
                    isNew = False
                    if dataEntity is None:
                        isNew = True
                        _logger.debug('Creating new entity for %s', name)
                        # Add an entity without updating the UI
                        dataEntity = Entity('', '', self._root, name, {}, '', '', '', '', '0')

                    entityChanges: dict[str, dict[str, str | Any]] = {}

                    for colKey in displayColumns:
                        column = columnMap.get(colKey)
                        if column is None:
                            continue

                        newVal = row.get(colKey)
                        if newVal is None:
                            continue
                        currentVal = dataEntity.data().get(colKey, '')
                        if str(currentVal) != str(newVal):
                            status = self._validateImportValue(newVal, column)
                            if status is None:
                                continue
                            entityChanges[colKey] = {
                                'value': newVal,
                                'status': status,
                            }

                    if entityChanges:
                        _logger.debug('Changes detected for entity %s: %s', name, entityChanges)
                        changes.append(
                            CsvEntityData(
                                entity=dataEntity,
                                changes=entityChanges,
                                isNew=isNew,
                            )
                        )

            if not changes:
                _logger.debug('No changes detected in CSV import.')
                QMessageBox.information(self, 'Info', 'No changes detected.')
                return

            dlg = ConfirmImportDialog(
                changes, displayColumns, self, wrapText=self._state.appPrefs().wrapText(),
            )
            if dlg.exec() == QDialog.DialogCode.Accepted:
                updateCount = 0
                for item in changes:
                    entity: Entity = item['entity']
                    rawChanges: dict[str, dict[str, str | Any]] = item['changes']
                    isNew: bool = item.get('isNew', False)

                    changeData: dict[str, str | Any] = {}
                    for key, val in rawChanges.items():
                        rawVal = val.get('value')
                        if val.get('status') == 'valid' and rawVal:
                            changeData[key] = rawVal
                    if not changeData:
                        continue

                    if isNew:
                        self._api.createEntity(
                            entity.root(),
                            entity.group(),
                            changeData,
                        )
                    else:
                        self._api.updateEntity(
                            entity.id(),
                            entity.root(),
                            entity.group(),
                            changeData,
                        )
                    self.updateSingleEntity(entity.group(), changeData)
                    updateCount += 1

                if updateCount > 0:
                    _logger.debug('%d entities updated/created.', updateCount)
                    QMessageBox.information(
                        self,
                        'Success',
                        f'{updateCount} entities updated/created.',
                    )
                else:
                    _logger.debug('No valid data to update.')
                    QMessageBox.warning(self, 'Warning', 'No valid data to update.')

        except Exception as e:
            QMessageBox.critical(self, 'Error', str(e))

    def updateSingleEntity(self, group: str, data: dict[str, Any]) -> None:
        raise NotImplementedError

    def refreshData(self) -> None:
        self._applyGeneration += 1
        if self._rowValuesTask is not None:
            self._rowValuesTask.cancel()
            self._rowValuesTask = None
        # PPITRACKER-48: previously `raise NotImplementedError` here, with
        # TableWidget/TreeWidget each fetching via ApiClient.searchEntities()
        # directly inside their own refreshData(). Now this base
        # implementation fetches asynchronously via LoadEntitiesTask, and
        # subclasses only implement _applyEntities() (below) to consume
        # already-fetched data.
        self.dataProgressChanged.emit(
            self._root,
            0,
            0,
            f'Fetching {self._root} data...',
        )
        task = LoadEntitiesTask(
            self._api,
            self._root,
            self._currentSortKey,
            self._currentSortDirection,
            self._applyGeneration,
        )
        task.entitiesLoaded.connect(self._onEntitiesLoaded)
        self._entitiesTask = task
        self._service.threadStart(task)

    def _onEntitiesLoaded(self, root: str, rawEntities: list[Any], generation: int) -> None:
        if root != self._root or generation != self._applyGeneration:
            return
        self._entitiesTask = None
        # PPITRACKER-48: _applyEntities now populates rows in batches across
        # multiple event-loop ticks (see ROWS_PER_BATCH below) so large
        # result sets appear progressively instead of all at once. Selection
        # restore and dataLoaded now fire from _onRowsApplied, once row
        # population has actually finished, instead of immediately here.
        self._service.clearPipelineParameterValueCache()
        self._pipelineItems.clear()
        self._rowValueSnapshot = {'pipeline': {}}
        self._rowBuildStarted = time.perf_counter()
        columns = self._getVisibleColumns()
        parameterIds = list(dict.fromkeys(
            column.config().get('parameter_index')
            for column in columns
            if column.dataType() == 'pipeline_parameter'
            and column.config().get('parameter_index') is not None
        ))
        self._rowValuesTask = None
        if parameterIds:
            task = LoadRowValuesTask(
                self._state.pipelineSetting(), generation, rawEntities,
                parameterIds, self._service.useCentralWebRepository(),
            )
            task.valuesLoaded.connect(self._onRowValuesLoaded)
            self._rowValuesTask = task
        self.dataProgressChanged.emit(
            self._root,
            0,
            max(1, len(rawEntities)),
            f'Building {self._root} rows...',
        )
        self._applyEntities(rawEntities, self._applyGeneration, self._onRowsApplied)

    def _onRowValuesLoaded(
        self, generation: int, rawEntities: list[Any], snapshot: dict[str, Any],
    ) -> None:
        if generation != self._applyGeneration:
            return
        self._rowValuesTask = None
        self._rowValueSnapshot = snapshot
        self._updatePipelineItems(generation, 0)

    def _updatePipelineItems(self, generation: int, start: int) -> None:
        if generation != self._applyGeneration:
            return
        end = min(start + 250, len(self._pipelineItems))
        for item, column, group in self._pipelineItems[start:end]:
            value = self._getPipelineParameterColumnValue(column, group)
            self._applyReadOnlyValueToItem(item, value)
        if end < len(self._pipelineItems):
            QTimer.singleShot(0, lambda: self._updatePipelineItems(generation, end))
        else:
            _logger.info('Updated %s pipeline cells for %s', len(self._pipelineItems), self._root)

    def _onRowsApplied(self) -> None:  # PPITRACKER-48 (new)
        _logger.info(
            'Built %s rows in %.2fs', self._root, time.perf_counter() - self._rowBuildStarted,
        )
        self.dataProgressChanged.emit(
            self._root,
            1,
            1,
            f'{self._root.capitalize()} rows ready.',
        )
        self._setSelection(self._pendingSelection)
        self._pendingSelection = []
        if self._rowValuesTask is not None:
            self._service.threadStart(self._rowValuesTask)
        self.dataLoaded.emit()

    def _applyEntities(
        self,
        rawEntities: list[Any],
        generation: int,
        onComplete: 'Callable[[], None]',
    ) -> None:
        raise NotImplementedError

    def _getGeneratedValue(self, colKey: str, group: str) -> str:
        if self._root == 'shots' and colKey == 'cut_number':
            parts = [part for part in group.split('/') if part]
            if len(parts) >= 3:
                return '_'.join(parts)
        return ''

    def _getPipelineParameterColumnValue(self, column: Column, group: str) -> str:
        parameterIndex = column.config().get('parameter_index')
        if parameterIndex is None:
            return ''
        if self._rowValueSnapshot is not None:
            values = self._rowValueSnapshot['pipeline'].get(str(parameterIndex), {})
            for location in (f'{self._root}/{group}', group):
                if location.strip('/') in values:
                    return self._formatPipelineParameterValue(values[location.strip('/')])
            return ''
        try:
            parameterKey = self._service.pipelineParameterKey(parameterIndex)
            if not parameterKey:
                return ''
            values = self._service.pipelineParameterValues(parameterKey)
        except Exception:
            _logger.debug(
                'Pipeline parameter lookup failed for column %s',
                column.key(),
                exc_info=True,
            )
            return ''

        locations = (f'{self._root}/{group}', group)
        for location in locations:
            normalizedLocation = location.strip('/')
            if normalizedLocation in values:
                return self._formatPipelineParameterValue(values[normalizedLocation])
        return ''

    @staticmethod
    def _formatPipelineParameterValue(value: Any) -> str:
        if value is None or (isinstance(value, (dict, list)) and not value):
            return ''
        if isinstance(value, str):
            return value
        # Preserve the structure of JSON values instead of joining their contents.
        if isinstance(value, (dict, list, bool)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    def _applyReadOnlyValueToItem(self, item: QStandardItem, value: str) -> None:
        item.setText(value)
        item.setToolTip(value)
        item.setData(value.lower(), self.SORT_ROLE)
        item.setData(value, self.FILTER_ROLE)


class AssetsTableView(QTableView):
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)

        # Repaint the vertical grid lines over the native table grid.
        rect = event.rect()
        rows = self.verticalHeader()
        bottom = min(rect.bottom(), rows.length() - rows.offset() - 1)
        if not self.showGrid() or bottom < rect.top():
            return

        columns = self.horizontalHeader()
        painter = QPainter(self.viewport())
        painter.setPen(COLUMN_DIVIDER_COLOR)
        for column in range(columns.count()):
            if columns.isSectionHidden(column):
                continue
            edge = columns.sectionViewportPosition(column)
            if not self.isRightToLeft():
                edge += columns.sectionSize(column) - 1
            if rect.left() <= edge <= rect.right():
                painter.drawLine(edge, rect.top(), edge, bottom)
        painter.end()


class TableWidget(DataWidget):
    def __init__(
        self,
        service: Service,
        api: ApiClient,
        state: State,
        columns: list[Column],
        thumbnailCache: dict[str, QIcon],
        root: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(service, api, state, columns, thumbnailCache, root, parent)

        self._tableWidget = AssetsTableView(self)
        self._tableWidget.setAlternatingRowColors(True)
        self._tableWidget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tableWidget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._tableWidget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tableWidget.verticalHeader().setDefaultSectionSize(self._rowHeight())
        self._tableWidget.verticalHeader().setResizeContentsPrecision(-1)
        self._tableWidget.setIconSize(QSize(self._thumbnailSize, self._thumbnailSize))
        self._tableWidget.setModel(self._proxyModel)
        self._tableWidget.setItemDelegate(InlineCellEditDelegate(self, self._tableWidget))
        self._vLayout.addWidget(self._tableWidget)

        # Keep Thumbnail and Name visible while scrolling horizontally.
        self._frozenColumnsTableWidget = AssetsTableView(self._tableWidget)
        # The overlay shares the main table's cell coordinates and grid edges.
        self._frozenColumnsTableWidget.setFrameShape(QFrame.Shape.NoFrame)
        self._tableWidget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._frozenColumnsTableWidget.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel,
        )
        self._frozenColumnsTableWidget.setModel(self._proxyModel)
        self._frozenColumnsTableWidget.setSelectionModel(self._tableWidget.selectionModel())
        self._frozenColumnsTableWidget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._frozenColumnsTableWidget.setAlternatingRowColors(True)
        self._frozenColumnsTableWidget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._frozenColumnsTableWidget.setIconSize(
            QSize(self._thumbnailSize, self._thumbnailSize),
        )
        self._frozenColumnsTableWidget.setItemDelegate(
            InlineCellEditDelegate(self, self._frozenColumnsTableWidget),
        )
        self._frozenColumnsTableWidget.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self._frozenColumnsTableWidget.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._frozenColumnsTableWidget.verticalHeader().setDefaultSectionSize(
            self._rowHeight(),
        )
        self._frozenColumnsTableWidget.verticalHeader().hide()
        self._frozenColumnsTableWidget.horizontalHeader().setSectionsClickable(False)
        self._frozenColumnsTableWidget.horizontalHeader().setSortIndicatorShown(False)
        self._frozenColumnsTableWidget.horizontalScrollBar().hide()
        self._frozenColumnsTableWidget.verticalScrollBar().hide()
        self._frozenColumnsTableWidget.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._frozenColumnsTableWidget.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._tableWidget.viewport().installEventFilter(self)
        self._tableWidget.horizontalHeader().sectionResized.connect(
            self._updateFrozenColumns
        )
        self._tableWidget.horizontalHeader().geometriesChanged.connect(
            self._updateFrozenColumns,
        )
        self._tableWidget.verticalHeader().sectionResized.connect(
            lambda row, oldSize, newSize: self._frozenColumnsTableWidget.setRowHeight(
                row, newSize,
            )
        )
        self._tableWidget.verticalScrollBar().valueChanged.connect(
            self._frozenColumnsTableWidget.verticalScrollBar().setValue
        )
        self._frozenColumnsTableWidget.verticalScrollBar().valueChanged.connect(
            self._tableWidget.verticalScrollBar().setValue
        )
        self._tableWidget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tableWidget.customContextMenuRequested.connect(
            lambda pos: self.showCellContextMenu(self._tableWidget, pos)
        )
        self._frozenColumnsTableWidget.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self._frozenColumnsTableWidget.customContextMenuRequested.connect(
            lambda pos: self.showCellContextMenu(self._frozenColumnsTableWidget, pos)
        )

        self.setupFilterWidget()
        self.enableCustomSorting()
        self.enableColumnReordering()
        self._tableWidget.doubleClicked.connect(self.onDoubleClick)
        self._frozenColumnsTableWidget.doubleClicked.connect(self.onDoubleClick)
        self._setupWrappedRows(self._frozenColumnsTableWidget)

    def eventFilter(self, watched: QWidget, event: QEvent) -> bool:
        if watched == self._tableWidget.viewport() and event.type() == QEvent.Type.Resize:
            self._updateFrozenColumns()
        return super().eventFilter(watched, event)

    def _getView(self) -> QTableView:
        return self._tableWidget

    def _getHorizontalHeader(self) -> QHeaderView:
        return self._tableWidget.horizontalHeader()

    def _getVisibleColumns(self) -> list[Column]:
        return [col for col in self._columns if col.visibled()]

    def _applyThumbnailSize(self) -> None:
        iconSize = QSize(self._thumbnailSize, self._thumbnailSize)
        rowHeight = self._rowHeight()
        self._tableWidget.setIconSize(iconSize)
        self._frozenColumnsTableWidget.setIconSize(iconSize)
        self._tableWidget.verticalHeader().setDefaultSectionSize(rowHeight)
        self._frozenColumnsTableWidget.verticalHeader().setDefaultSectionSize(rowHeight)
        thumbnailCol = self._thumbnailColumnIndex()
        if thumbnailCol is not None:
            width = self._thumbnailColumnWidth()
            self._tableWidget.setColumnWidth(thumbnailCol, width)
            self._frozenColumnsTableWidget.setColumnWidth(thumbnailCol, width)
        for row in range(self._model.rowCount()):
            for col in range(self._model.columnCount()):
                item = self._model.item(row, col)
                if item is not None:
                    item.setSizeHint(self._rowSizeHint())
        self._updateThumbnailSizeLabel()
        self._updateFrozenColumns()

    def refreshColumns(self, columns: list[Column] | None = None) -> None:
        super().refreshColumns(columns)

        header = self._getHorizontalHeader()
        if header.count() > 1:
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
            self._tableWidget.setColumnWidth(1, 150)
        thumbnailCol = self._thumbnailColumnIndex()
        if thumbnailCol is not None:
            self._tableWidget.setColumnWidth(thumbnailCol, self._thumbnailColumnWidth())
        self._updateFrozenColumns()

    def _updateFrozenColumns(self) -> None:
        # Mirror only the first two columns and place them over the scrolling table viewport.
        frozenColumns = [
            idx
            for idx, key in enumerate(self._headerMap[:2])
            if key not in self._hiddenColumnKeys
        ]
        if not frozenColumns:
            self._frozenColumnsTableWidget.hide()
            return

        for col in range(self._proxyModel.columnCount()):
            self._frozenColumnsTableWidget.setColumnHidden(col, col not in frozenColumns)

        frozenWidth = 0
        for col in frozenColumns:
            columnWidth = self._tableWidget.columnWidth(col)
            self._frozenColumnsTableWidget.setColumnWidth(col, columnWidth)
            frozenWidth += columnWidth

        header = self._tableWidget.horizontalHeader()
        viewportRect = self._tableWidget.viewport().geometry()
        # Leave the top header edge visible without shifting the data rows.
        headerTopInset = 1
        self._frozenColumnsTableWidget.horizontalHeader().setFixedHeight(
            max(0, viewportRect.y() - header.y() - headerTopInset),
        )
        self._frozenColumnsTableWidget.setGeometry(
            viewportRect.x(),
            header.y() + headerTopInset,
            frozenWidth,
            viewportRect.bottom() + 1 - header.y() - headerTopInset,
        )
        self._frozenColumnsTableWidget.updateGeometries()
        self._frozenColumnsTableWidget.verticalScrollBar().setValue(
            self._tableWidget.verticalScrollBar().value(),
        )
        self._frozenColumnsTableWidget.show()
        self._frozenColumnsTableWidget.raise_()

    def updateSingleEntity(self, group: str, data: dict[str, Any]) -> None:
        entity = self._entities.get(group)
        if entity is not None:
            entity.data().update(data)
        else:
            # Create local cache if not exists (for new entities)
            # We don't have full server info (ID etc) but enough for display
            self._entities[group] = Entity('', '', self._root, group, data, '', '', '', '', '0')

        for row in range(self._model.rowCount()):
            index = self._model.index(row, 0)
            if index.data(self.GROUPPATH_ROLE) == group:
                for colIdx, column in enumerate(self._getVisibleColumns()):
                    key = column.key()
                    if self._isReadOnlyColumn(column):
                        continue
                    if key in data:
                        item = self._model.itemFromIndex(self._model.index(row, colIdx))
                        if item:
                            val = data.get(key, '')
                            item.setText(str(val))
                            item.setToolTip(str(val))
                            item.setData(
                                self._getTypedValue(val, column.dataType()),
                                self.SORT_ROLE,
                            )
                            item.setData(str(val), self.FILTER_ROLE)
                break

    ROWS_PER_BATCH = 25  # Build multiple rows per event-loop tick for faster loading

    def _applyEntities(
        self,
        rawEntities: list[Any],
        generation: int,
        onComplete: 'Callable[[], None]',
    ) -> None:
        # PPITRACKER-48: renamed from refreshData(); previously started with
        # `rawEntities = self._api.searchEntities(...)` (network call now
        # lives in DataWidget.refreshData()/LoadEntitiesTask). Row-building
        # logic is unchanged, but now runs in batches (see
        # _appendRowsBatched below) so rows appear progressively instead of
        # all at once - useful when there are enough rows for the build
        # itself to take noticeable time. `generation` guards against a
        # second refresh starting before this one finishes: each batch
        # checks it's still the current generation before continuing.
        self._entities = {
            ent.get('group'): Entity.fromDict(ent) for ent in rawEntities if ent.get('group')
        }  # noqa: E501

        groupKeyNames = [grp.keyName() for grp in self._getGroups()]
        self._model.removeRows(0, self._model.rowCount())
        self._thumbnailItems.clear()

        self._appendRowsBatched(groupKeyNames, 0, generation, onComplete)

    def _appendRowsBatched(
        self,
        groupKeyNames: list[str],
        startIdx: int,
        generation: int,
        onComplete: 'Callable[[], None]',
    ) -> None:
        if generation != self._applyGeneration:
            return  # a newer refresh superseded this one; abandon silently

        visible_cols = self._getVisibleColumns()
        endIdx = min(startIdx + self.ROWS_PER_BATCH, len(groupKeyNames))

        for i in range(startIdx, endIdx):
            ent = groupKeyNames[i]
            _entity = self._entities.get(ent)
            items: list[QStandardItem] = []
            for column in visible_cols:
                item = QStandardItem()
                item.setSizeHint(self._rowSizeHint())
                item.setData(ent, self.GROUPPATH_ROLE)
                item.setData(ent, self.FILTER_ROLE)

                if column.key() == 'thumbnail':
                    cacheKey = f'{self._root}/{ent}'
                    icon = self._thumbnailCache.get(cacheKey, self._defaultThumbnailIcon)
                    item.setIcon(icon)
                    # 高速アクセスのために辞書に登録
                    self._thumbnailItems[ent] = item
                    item.setData('', self.SORT_ROLE)
                    item.setData('', self.FILTER_ROLE)
                elif column.key() == 'name':
                    item.setText(str(ent))
                    item.setData(str(ent).lower(), self.SORT_ROLE)
                    item.setData(str(ent), self.FILTER_ROLE)
                elif column.dataType() == 'pipeline_parameter':
                    val = self._getPipelineParameterColumnValue(column, ent)
                    self._applyReadOnlyValueToItem(item, val)
                    self._pipelineItems.append((item, column, ent))
                elif column.key() in GENERATED_COLUMN_KEYS:
                    val = self._getGeneratedValue(column.key(), ent)
                    self._applyReadOnlyValueToItem(item, val)
                else:
                    val = _entity.data().get(column.key(), '') if _entity is not None else ''
                    item.setText(str(val))
                    item.setToolTip(str(val))
                    item.setData(self._getTypedValue(val, column.dataType()), self.SORT_ROLE)
                    item.setData(str(val), self.FILTER_ROLE)
                items.append(item)
            if items:
                self._model.appendRow(items)

        self.dataProgressChanged.emit(
            self._root,
            endIdx,
            max(1, len(groupKeyNames)),
            self._buildProgressMessage(groupKeyNames, endIdx),
        )

        if endIdx < len(groupKeyNames):
            QTimer.singleShot(
                0,
                lambda: self._appendRowsBatched(groupKeyNames, endIdx, generation, onComplete),
            )
            return

        if self._currentSortKey in self._headerMap:
            colIdx = self._headerMap.index(self._currentSortKey)
            order = (
                Qt.SortOrder.AscendingOrder
                if self._currentSortDirection == 1
                else Qt.SortOrder.DescendingOrder
            )  # noqa: E501
            self._getHorizontalHeader().setSortIndicator(colIdx, order)
            self._proxyModel.sort(colIdx, order)
        onComplete()


class ShotsTreeView(QTreeView):
    def drawRow(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex,
    ) -> None:
        super().drawRow(painter, option, index)

        header = self.header()
        painter.save()
        painter.setPen(COLUMN_DIVIDER_COLOR)
        for column in range(header.count()):
            if header.isSectionHidden(column):
                continue
            right = header.sectionViewportPosition(column) + header.sectionSize(column) - 1
            if option.rect.left() <= right <= option.rect.right():
                painter.drawLine(right, option.rect.top(), right, option.rect.bottom())
        painter.restore()


class StickyShotParents(QWidget):
    ROW_EXTRA_HEIGHT = 4

    def __init__(self, tree: QTreeView) -> None:
        super().__init__(tree)
        self._tree = tree
        self._parents: list[QPersistentModelIndex] = []
        self._buttons: list[QPushButton] = []
        self._rows = QVBoxLayout(self)
        self._rows.setContentsMargins(0, 0, 0, 0)
        self._rows.setSpacing(0)
        self.hide()

        self._updateTimer = QTimer(self)
        self._updateTimer.setSingleShot(True)
        self._updateTimer.timeout.connect(self._updateRows)
        scrollBar = tree.verticalScrollBar()
        for signal in (
            scrollBar.valueChanged, scrollBar.rangeChanged, tree.expanded, tree.collapsed,
        ):
            signal.connect(self.scheduleUpdate)
        model = tree.model()
        for signal in (
            model.modelReset, model.layoutChanged, model.rowsInserted,
            model.rowsRemoved, model.dataChanged,
        ):
            signal.connect(self.scheduleUpdate)

    def scheduleUpdate(self) -> None:
        if not self._updateTimer.isActive():
            self._updateTimer.start(0)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel:
            QApplication.sendEvent(self._tree.viewport(), event)
            return True
        return super().eventFilter(watched, event)

    def _pinnedRows(self) -> list[tuple[QModelIndex, int]]:
        tree = self._tree
        index = tree.indexAt(QPoint(0, 0)).parent()
        parents = []
        while index.isValid() and index != tree.rootIndex():
            if tree.visualRect(index).top() < 0:
                parents.append(index)
            index = index.parent()

        rows = []
        height = 0
        for parent in reversed(parents):
            rowHeight = tree.rowHeight(parent) + self.ROW_EXTRA_HEIGHT
            if height + rowHeight >= tree.viewport().height():
                break
            rows.append((parent, rowHeight))
            height += rowHeight
        return rows

    def _updateRows(self) -> None:
        tree = self._tree
        viewport = tree.viewport().geometry()
        rows = self._pinnedRows()
        self._parents = [QPersistentModelIndex(parent) for parent, _ in rows]
        for depth, (parent, rowHeight) in enumerate(rows):
            if depth == len(self._buttons):
                button = QPushButton(self)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
                button.installEventFilter(self)
                padding = (depth + 1) * tree.indentation()
                button.setStyleSheet(
                    'QPushButton { text-align: left; padding: 0; '
                    f'padding-left: {padding}px; '
                    'background-color: palette(button); color: palette(text); '
                    'border: 0; border-radius: 0px; border-bottom: 1px solid palette(mid); }'
                    'QPushButton:hover, QPushButton:focus { background-color: palette(mid); }'
                )
                button.clicked.connect(lambda checked=False, row=depth: self._jumpToParent(row))
                self._rows.addWidget(button)
                self._buttons.append(button)
            button = self._buttons[depth]
            button.setText(str(parent.data()).replace('&', '&&'))
            button.setFixedHeight(rowHeight)
            button.show()
        for button in self._buttons[len(self._parents):]:
            button.hide()
        height = sum(rowHeight for _, rowHeight in rows)
        self.setGeometry(viewport.x(), viewport.y(), viewport.width(), height)
        self.setVisible(bool(self._parents))
        self.raise_()

    def _jumpToParent(self, row: int) -> None:
        target = QModelIndex(self._parents[row])
        if not target.isValid():
            return

        tree = self._tree
        horizontal = tree.horizontalScrollBar()
        offset = horizontal.value()
        tree.scrollTo(target, QAbstractItemView.ScrollHint.PositionAtTop)
        horizontal.setValue(offset)

        # Moving the target below the overlay can bring another branch into the top row.
        vertical = tree.verticalScrollBar()
        while vertical.value() > vertical.minimum():
            height = sum(rowHeight for _, rowHeight in self._pinnedRows())
            adjustment = height - tree.visualRect(target).top()
            if adjustment <= 0:
                break
            vertical.setValue(vertical.value() - adjustment)
        self.scheduleUpdate()


class TreeWidget(DataWidget):
    def __init__(
        self,
        service: Service,
        api: ApiClient,
        state: State,
        columns: list[Column],
        thumbnailCache: dict[str, QIcon],
        root: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(service, api, state, columns, thumbnailCache, root, parent)

        self._treeWidget = ShotsTreeView(self)
        self._treeWidget.setAlternatingRowColors(True)
        treeStyleSheet = (
            'QTreeView::branch:has-siblings:!adjoins-item {\n'
            '    border-image: none;\n'
            '}\n'
            'QTreeView::branch:has-siblings:adjoins-item {\n'
            '    border-image: none;\n'
            '}\n'
            'QTreeView::branch:!has-children:!has-siblings:adjoins-item {\n'
            '    border-image: none;\n'
            '}\n'
            'QTreeView::branch:has-children:!has-siblings:closed,\n'
            'QTreeView::branch:closed:has-children:has-siblings {\n'
            '    border-image: none;\n'
            '    image: url(:/angle-right.png);\n'
            '}\n'
            'QTreeView::branch:open:has-children:!has-siblings,\n'
            'QTreeView::branch:open:has-children:has-siblings {\n'
            '    border-image: none;\n'
            '    image: url(:/angle-down.png);\n'
            '}'
        )
        self._treeWidget.setStyleSheet(treeStyleSheet)
        self._treeWidget.setIconSize(QSize(self._thumbnailSize, self._thumbnailSize))
        self._treeWidget.setModel(self._proxyModel)
        self._treeWidget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._treeWidget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._treeWidget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._treeWidget.setItemDelegate(InlineCellEditDelegate(self, self._treeWidget))
        self._vLayout.addWidget(self._treeWidget)

        # Keep Thumbnail and Ep/Sq/Sc visible while scrolling horizontally.
        self._frozenColumnsTreeWidget = ShotsTreeView(self._treeWidget)
        # Match the main viewport without adding a second frame at the seam.
        self._frozenColumnsTreeWidget.setFrameShape(QFrame.Shape.NoFrame)
        self._treeWidget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._frozenColumnsTreeWidget.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel,
        )
        self._frozenColumnsTreeWidget.setModel(self._proxyModel)
        self._frozenColumnsTreeWidget.setSelectionModel(self._treeWidget.selectionModel())
        self._frozenColumnsTreeWidget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._frozenColumnsTreeWidget.setAlternatingRowColors(True)
        self._frozenColumnsTreeWidget.setStyleSheet(treeStyleSheet)
        self._frozenColumnsTreeWidget.setIconSize(
            QSize(self._thumbnailSize, self._thumbnailSize),
        )
        self._frozenColumnsTreeWidget.setItemDelegate(
            InlineCellEditDelegate(self, self._frozenColumnsTreeWidget),
        )
        self._frozenColumnsTreeWidget.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._frozenColumnsTreeWidget.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self._frozenColumnsTreeWidget.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._frozenColumnsTreeWidget.header().setSectionsClickable(False)
        self._frozenColumnsTreeWidget.header().setSortIndicatorShown(False)
        self._frozenColumnsTreeWidget.horizontalScrollBar().hide()
        self._frozenColumnsTreeWidget.verticalScrollBar().hide()
        self._frozenColumnsTreeWidget.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._frozenColumnsTreeWidget.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._stickyParents = StickyShotParents(self._treeWidget)
        self._treeWidget.viewport().installEventFilter(self)
        self._treeWidget.header().sectionResized.connect(
            lambda *_: self._updateFrozenColumns()
        )
        self._treeWidget.header().geometriesChanged.connect(
            self._updateFrozenColumns,
        )
        self._treeWidget.header().sectionMoved.connect(
            lambda *_: self._updateFrozenColumns()
        )
        self._treeWidget.horizontalScrollBar().valueChanged.connect(
            lambda *_: self._updateFrozenColumns()
        )
        self._treeWidget.verticalScrollBar().valueChanged.connect(
            self._frozenColumnsTreeWidget.verticalScrollBar().setValue
        )
        self._frozenColumnsTreeWidget.verticalScrollBar().valueChanged.connect(
            self._treeWidget.verticalScrollBar().setValue
        )
        self._treeWidget.expanded.connect(self._frozenColumnsTreeWidget.expand)
        self._treeWidget.collapsed.connect(self._frozenColumnsTreeWidget.collapse)
        self._frozenColumnsTreeWidget.expanded.connect(self._treeWidget.expand)
        self._frozenColumnsTreeWidget.collapsed.connect(self._treeWidget.collapse)
        self._treeWidget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._treeWidget.customContextMenuRequested.connect(
            lambda pos: self.showCellContextMenu(self._treeWidget, pos)
        )
        self._frozenColumnsTreeWidget.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self._frozenColumnsTreeWidget.customContextMenuRequested.connect(
            lambda pos: self.showCellContextMenu(self._frozenColumnsTreeWidget, pos)
        )

        self.setupFilterWidget()
        self.enableCustomSorting()
        self.enableColumnReordering()
        self._treeWidget.doubleClicked.connect(self.onDoubleClick)
        self._frozenColumnsTreeWidget.doubleClicked.connect(self.onDoubleClick)
        self._setupWrappedRows(self._frozenColumnsTreeWidget)
        self._treeWidget.header().sectionMoved.connect(self._scheduleWrappedRows)

    def eventFilter(self, watched: QWidget, event: QEvent) -> bool:
        if watched == self._treeWidget.viewport() and event.type() == QEvent.Type.Resize:
            self._updateFrozenColumns()
        return super().eventFilter(watched, event)

    def _getView(self) -> QTreeView:
        return self._treeWidget

    def _getHorizontalHeader(self) -> QHeaderView:
        return self._treeWidget.header()

    def _applyThumbnailSize(self) -> None:
        def _updateRecursively(parentItem: QStandardItem) -> None:
            for row in range(parentItem.rowCount()):
                for col in range(self._model.columnCount()):
                    item = parentItem.child(row, col)
                    if item is not None:
                        item.setSizeHint(self._rowSizeHint())
                child = parentItem.child(row, 0)
                if child is not None and child.hasChildren():
                    _updateRecursively(child)

        iconSize = QSize(self._thumbnailSize, self._thumbnailSize)
        self._treeWidget.setIconSize(iconSize)
        self._frozenColumnsTreeWidget.setIconSize(iconSize)
        thumbnailCol = self._thumbnailColumnIndex()
        if thumbnailCol is not None:
            width = self._thumbnailColumnWidth()
            self._treeWidget.setColumnWidth(thumbnailCol, width)
            self._frozenColumnsTreeWidget.setColumnWidth(thumbnailCol, width)
        _updateRecursively(self._model.invisibleRootItem())
        self._updateThumbnailSizeLabel()
        self._updateFrozenColumns()

    def _buildColumns(self) -> list[Column]:
        _columns: list[Column] = []
        nameColumn = None
        thumbnailColumn = None
        cutNumberColumn = None
        for col in self._columns:
            if not col.visibled():
                continue
            if col.key() == 'name':
                nameColumn = col
                continue
            if col.key() == 'thumbnail':
                thumbnailColumn = col
                continue
            if col.key() == 'cut_number':
                cutNumberColumn = col
                continue
            _columns.append(col)
        if nameColumn is not None:
            _columns.insert(0, nameColumn)
        if thumbnailColumn is not None:
            _columns.insert(1, thumbnailColumn)
        if cutNumberColumn is not None:
            _columns.insert(2, cutNumberColumn)
        return _columns

    def _getVisibleColumns(self) -> list[Column]:
        return self._buildColumns()

    def _columnHeaderLabel(self, column: Column) -> str:
        if column.key() == 'name':
            return 'Ep/Sq/Sc'
        return super()._columnHeaderLabel(column)

    def refreshColumns(self, columns: list[Column] | None = None) -> None:
        super().refreshColumns(columns)

        header = self._getHorizontalHeader()
        if header.count() > 0:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
            self._treeWidget.setColumnWidth(0, 150)
        thumbnailCol = self._thumbnailColumnIndex()
        if thumbnailCol is not None:
            self._treeWidget.setColumnWidth(thumbnailCol, self._thumbnailColumnWidth())

        _columns = self._getVisibleColumns()
        if (
            len(_columns) >= 2
            and _columns[0].key() == 'name'
            and _columns[1].key() == 'thumbnail'
        ):
            # Ensure the 'thumbnail' column is visually before the 'name' column,
            # using current visual indices to avoid flip-flopping on repeated calls.
            nameLogical = 0
            thumbnailLogical = 1
            nameVisual = header.visualIndex(nameLogical)
            thumbnailVisual = header.visualIndex(thumbnailLogical)
            if nameVisual != -1 and thumbnailVisual != -1 and nameVisual < thumbnailVisual:
                header.moveSection(nameVisual, thumbnailVisual)
            self._syncFrozenColumnVisualOrder()

        self._updateFrozenColumns()

    def _syncFrozenColumnVisualOrder(self) -> None:
        sourceHeader = self._treeWidget.header()
        frozenHeader = self._frozenColumnsTreeWidget.header()
        frozenHeader.blockSignals(True)
        try:
            for visualIdx in range(sourceHeader.count()):
                logicalIdx = sourceHeader.logicalIndex(visualIdx)
                frozenVisualIdx = frozenHeader.visualIndex(logicalIdx)
                if frozenVisualIdx != -1 and frozenVisualIdx != visualIdx:
                    frozenHeader.moveSection(frozenVisualIdx, visualIdx)
        finally:
            frozenHeader.blockSignals(False)

    def _updateFrozenColumns(self) -> None:
        self._stickyParents.scheduleUpdate()
        self._syncFrozenColumnVisualOrder()
        frozenColumns = [
            idx
            for idx, key in enumerate(self._headerMap)
            if key in ('thumbnail', 'name') and key not in self._hiddenColumnKeys
        ]
        if not frozenColumns:
            self._frozenColumnsTreeWidget.hide()
            return

        for col in range(self._proxyModel.columnCount()):
            self._frozenColumnsTreeWidget.setColumnHidden(col, col not in frozenColumns)

        frozenWidth = 0
        for col in sorted(frozenColumns, key=self._treeWidget.header().visualIndex):
            columnWidth = self._treeWidget.columnWidth(col)
            self._frozenColumnsTreeWidget.setColumnWidth(col, columnWidth)
            frozenWidth += columnWidth

        self._frozenColumnsTreeWidget.horizontalScrollBar().setValue(0)
        header = self._treeWidget.header()
        viewportRect = self._treeWidget.viewport().geometry()
        # Keep the same 1px header-top spacing as the Assets table.
        headerTopInset = 1
        self._frozenColumnsTreeWidget.header().setFixedHeight(
            max(0, viewportRect.y() - header.y() - headerTopInset),
        )
        self._frozenColumnsTreeWidget.setGeometry(
            viewportRect.x(),
            header.y() + headerTopInset,
            frozenWidth,
            viewportRect.bottom() + 1 - header.y() - headerTopInset,
        )
        self._frozenColumnsTreeWidget.updateGeometries()
        self._frozenColumnsTreeWidget.verticalScrollBar().setValue(
            self._treeWidget.verticalScrollBar().value(),
        )
        self._frozenColumnsTreeWidget.show()
        self._frozenColumnsTreeWidget.raise_()
        self._stickyParents.raise_()

    def updateSingleEntity(self, group: str, data: dict[str, Any]) -> None:
        def _updateRecursively(parentItem: QStandardItem):
            for row in range(parentItem.rowCount()):
                child = parentItem.child(row, 0)
                if child and child.data(self.GROUPPATH_ROLE) == group:
                    for colIdx, column in enumerate(self._getVisibleColumns()):
                        key = column.key()
                        if self._isReadOnlyColumn(column):
                            continue
                        if key in data:
                            sibling = parentItem.child(row, colIdx)
                            if sibling:
                                val = data.get(key, '')
                                sibling.setText(str(val))
                                sibling.setToolTip(str(val))
                                typed_val = self._getTypedValue(val, column.dataType())
                                sibling.setData(typed_val, self.SORT_ROLE)
                                sibling.setData(str(val), self.FILTER_ROLE)
                    return True
                if child and child.hasChildren():
                    if _updateRecursively(child):
                        return True
            return False

        entity = self._entities.get(group)
        if entity is not None:
            entity.data().update(data)
        else:
            # Create local cache if not exists (for new entities)
            # We don't have full server info (ID etc) but enough for display
            self._entities[group] = Entity('', '', self._root, group, data, '', '', '', '', '0')

        _updateRecursively(self._model.invisibleRootItem())

    ROWS_PER_BATCH = 25  # Build multiple rows per event-loop tick for faster loading

    def _applyEntities(
        self,
        rawEntities: list[Any],
        generation: int,
        onComplete: 'Callable[[], None]',
    ) -> None:
        # PPITRACKER-48: renamed from refreshData(); previously started with
        # `rawEntities = self._api.searchEntities(...)` (network call now
        # lives in DataWidget.refreshData()/LoadEntitiesTask). Tree-building
        # logic is unchanged, but now runs in batches (see
        # _appendGroupsBatched below) so branches appear progressively
        # instead of all at once for large result sets. `generation` guards
        # against a second refresh starting before this one finishes.
        self._entities = {
            ent.get('group'): Entity.fromDict(ent) for ent in rawEntities if ent.get('group')
        }  # noqa: E501

        groupKeyNames = [grp.keyName() for grp in self._getGroups()]
        self._model.removeRows(0, self._model.rowCount())
        self._thumbnailItems.clear()

        self._treeBranchItems.clear()
        self._appendGroupsBatched(groupKeyNames, 0, generation, onComplete)

    @staticmethod
    def _findChildByName(parentItem: QStandardItem, name: str) -> QStandardItem | None:
        for row in range(parentItem.rowCount()):
            child = parentItem.child(row, 0)
            if child and child.text() == name:
                return child
        return None

    def _appendGroupsBatched(
        self,
        groupKeyNames: list[str],
        startIdx: int,
        generation: int,
        onComplete: 'Callable[[], None]',
    ) -> None:
        if generation != self._applyGeneration:
            return  # a newer refresh superseded this one; abandon silently

        visibleCols = self._getVisibleColumns()
        endIdx = min(startIdx + self.ROWS_PER_BATCH, len(groupKeyNames))

        for i in range(startIdx, endIdx):
            groupKey = groupKeyNames[i]
            _entity = self._entities.get(groupKey)
            groupKeyParts = groupKey.split('/')
            currentParent = self._model.invisibleRootItem()

            for idx, part in enumerate(groupKeyParts):
                partPath = '/'.join(groupKeyParts[: idx + 1])
                childItem = self._treeBranchItems.get(partPath)
                if childItem is not None:
                    currentParent = childItem
                else:
                    items = [QStandardItem() for _ in visibleCols]
                    items[0].setText(part)
                    items[0].setData(part.lower(), self.SORT_ROLE)
                    items[0].setToolTip(partPath)
                    items[0].setData(partPath, self.FILTER_ROLE)
                    currentParent.appendRow(items)
                    currentParent = items[0]
                    self._treeBranchItems[partPath] = currentParent

                if idx == len(groupKeyParts) - 1:
                    currentParent.setSizeHint(self._rowSizeHint())

            parentOfCurrent = currentParent.parent() or self._model.invisibleRootItem()
            rowIdx = currentParent.row()

            for colIdx, colDef in enumerate(visibleCols):
                item = parentOfCurrent.child(rowIdx, colIdx)
                if not item:
                    continue
                item.setSizeHint(self._rowSizeHint())
                item.setData(groupKey, self.GROUPPATH_ROLE)
                item.setData(groupKey, self.FILTER_ROLE)

                if colDef.key() == 'name':
                    pass
                elif colDef.key() == 'thumbnail':
                    cacheKey = f'{self._root}/{groupKey}'
                    icon = self._thumbnailCache.get(cacheKey, self._defaultThumbnailIcon)
                    item.setIcon(icon)
                    self._thumbnailItems[groupKey] = item
                    item.setData('', self.SORT_ROLE)
                    item.setData('', self.FILTER_ROLE)
                elif colDef.dataType() == 'pipeline_parameter':
                    val = self._getPipelineParameterColumnValue(colDef, groupKey)
                    self._applyReadOnlyValueToItem(item, val)
                    self._pipelineItems.append((item, colDef, groupKey))
                elif colDef.key() in GENERATED_COLUMN_KEYS:
                    val = self._getGeneratedValue(colDef.key(), groupKey)
                    self._applyReadOnlyValueToItem(item, val)
                else:
                    val = _entity.data().get(colDef.key(), '') if _entity is not None else ''
                    item.setText(str(val))
                    item.setToolTip(str(val))
                    item.setData(self._getTypedValue(val, colDef.dataType()), self.SORT_ROLE)
                    item.setData(str(val), self.FILTER_ROLE)

        self.dataProgressChanged.emit(
            self._root,
            endIdx,
            max(1, len(groupKeyNames)),
            self._buildProgressMessage(groupKeyNames, endIdx),
        )

        if endIdx < len(groupKeyNames):
            QTimer.singleShot(
                0,
                lambda: self._appendGroupsBatched(groupKeyNames, endIdx, generation, onComplete),
            )
            return

        self._treeWidget.expandAll()
        self._frozenColumnsTreeWidget.expandAll()

        if self._currentSortKey in self._headerMap:
            colIdx = self._headerMap.index(self._currentSortKey)
            order = (
                Qt.SortOrder.AscendingOrder
                if self._currentSortDirection == 1
                else Qt.SortOrder.DescendingOrder
            )
            self._getHorizontalHeader().setSortIndicator(colIdx, order)
            self._proxyModel.sort(colIdx, order)
        onComplete()
