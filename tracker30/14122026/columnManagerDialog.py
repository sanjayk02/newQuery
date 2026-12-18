import csv
import json
from typing import Callable, Any

from ppilib.core.centralclient.pipelineParameter import SQLiteRepository
from ppilib.desktop.setting import DesktopPipelineSetting

from ppui.PySide.QtCore import QModelIndex, Qt
from ppui.PySide.QtGui import QDropEvent, QDragEnterEvent
from ppui.PySide.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpacerItem,
    QTableWidgetItem,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from .apiClient import ApiClient
from .cellWrap import configureDialogTableWrap
from .centralClient import Sections
from .state import State
from .tableData import DataRepository
from .tableData import Column
from .userRole import Permission, Role, RoleManager


class CsvDropArea(QLabel):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._dropHandler = None
        self.setAcceptDrops(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumHeight(56)
        self.setText('Drop CSV file here to import Options')
        self.setStyleSheet(
            'QLabel {'
            'border: 1px dashed #808080;'
            'border-radius: 4px;'
            'padding: 8px;'
            'color: #606060;'
            'background-color: #fafafa;'
            '}'
        )

    def setDropHandler(self, handler: Callable[[str], None]):
        self._dropHandler = handler

    def dragEnterEvent(self, event: QDragEnterEvent):
        # Accept drag only when at least one local CSV file is present.
        if self._hasCsvFile(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent):
        # Emit the first valid local CSV path and ignore non-CSV drops.
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                continue
            path = url.toLocalFile()
            if path.lower().endswith('.csv'):
                if self._dropHandler is not None:
                    self._dropHandler(path)
                event.acceptProposedAction()
                return
        event.ignore()

    def _hasCsvFile(self, event: QDragEnterEvent) -> bool:
        mimeData = event.mimeData()
        if not mimeData.hasUrls():
            return False

        return any(
            url.isLocalFile() and url.toLocalFile().lower().endswith('.csv')
            for url in mimeData.urls()
        )


class ColumnEditDialog(QDialog):
    CLIPBOARD_FORMAT = 'ppiTracker.columnInfo.v1'

    def __init__(
        self,
        api: ApiClient,
        root: str,
        keys: list[str],
        names: list[str],
        dataRepository: DataRepository,
        roleManager: RoleManager,
        pipelineSetting: DesktopPipelineSetting,
        column: Column | None = None,
        parent: QWidget | None = None,
        state: State | None = None,
    ):
        super().__init__(parent)
        self._api = api
        self._root = root
        self._existingKeys = keys
        self._dataRepo = dataRepository
        self._roleManager = roleManager
        self._pipelineSetting = pipelineSetting
        self._column = column
        self._state = state
        self._override = state.projectArrayOptions(column) if state and column else None
        self._savedColumnKey: str | None = None
        # Keep the saved values so the manager table can reflect edits after reload.
        self._savedColumn: Column | None = None
        self.setWindowTitle('Edit Column' if column else 'Add Column')
        self._layout = QFormLayout(self)

        self._completer = QCompleter(names, self)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

        self.nameEdit = QLineEdit()
        self.nameEdit.setCompleter(self._completer)
        self.keyEdit = QLineEdit()
        self.keyEdit.setEnabled(False)
        self.typeCombo = QComboBox()
        typeItems = [
            ('string (ex: text)', 'string'),
            ('int (ex: 10)', 'int'),
            ('float (ex: 0.5)', 'float'),
            ('date (ex: 2025-01-01)', 'date'),
            ('bool (ex: True/False)', 'bool'),
            ('array (ex: Select List)', 'array'),
            ('Assets (Select List)', 'assets'),
            ('Shots (Select List)', 'shots'),
            ('pipeline_parameter (PipelineParameter)', 'pipeline_parameter'),
        ]
        for label, dataType in typeItems:
            self.typeCombo.addItem(label, dataType)
        self.pipelineParameterLabel = QLabel('Pipeline Parameter:')
        self.pipelineParameterCombo = QComboBox()
        self._loadPipelineParameters()
        # Role selector for per-column parameter edit permissions.
        self.roleCombo = QComboBox()
        for role in Role:
            self.roleCombo.addItem(role.displayName, role.keyName)
        self.roleCombo.setCurrentIndex(self.roleCombo.findData(Role.Supervisor.keyName))
        self.optionScope = QWidget(self)
        scopeLayout = QHBoxLayout(self.optionScope)
        scopeLayout.setContentsMargins(0, 0, 0, 0)
        self.globalOptions = QRadioButton('Global')
        self.projectOptions = QRadioButton('Project-specific')
        self.globalOptions.setChecked(True)
        self.globalOptions.setToolTip('Edits apply to all projects using the global list.')
        self.projectOptions.setToolTip('Use a separate list for this project only.')
        scopeLayout.addWidget(self.globalOptions)
        scopeLayout.addWidget(self.projectOptions)
        self.optionsEdit = QLineEdit()
        self.optionsEdit.setPlaceholderText('Comma separated for array type')
        self.optionsCsvDropArea = CsvDropArea()
        self.multiSelectChk = QCheckBox('Multi Select (Array only)')
        self.autocompleteWidget = QWidget(self)
        autocompleteLayout = QVBoxLayout(self.autocompleteWidget)
        autocompleteLayout.setContentsMargins(0, 0, 0, 0)
        self.autocompleteChk = QCheckBox('Autocomplete')
        autocompleteLayout.addWidget(self.autocompleteChk)
        self.autocompleteSources = QWidget(self.autocompleteWidget)
        sourceLayout = QHBoxLayout(self.autocompleteSources)
        sourceLayout.setContentsMargins(0, 0, 0, 0)
        self.autocompleteAssets = QRadioButton('Assets')
        self.autocompleteShots = QRadioButton('Shots')
        self.autocompleteAssets.setChecked(True)
        sourceLayout.addWidget(self.autocompleteAssets)
        sourceLayout.addWidget(self.autocompleteShots)
        sourceLayout.addStretch(1)
        autocompleteLayout.addWidget(self.autocompleteSources)
        self.autocompleteSources.setEnabled(False)
        self.autocompleteChk.toggled.connect(self.autocompleteSources.setEnabled)
        self.visibleChk = QCheckBox('Visible')
        self.visibleChk.setChecked(True)

        self.systemChk = QCheckBox('Is System Column? (Forced Global)')
        self.globalChk = QCheckBox('Is Global Column?')
        self.excludeEdit = QLineEdit()
        self.excludeEdit.setPlaceholderText('Exclude Projects (comma separated)')
        self.excludeEdit.setEnabled(False)

        if self._column:
            self.nameEdit.setText(self._column.displayName())
            self.keyEdit.setText(self._column.key())
            self.keyEdit.setReadOnly(True)

            dtype = self._column.dataType()
            typeIndex = self.typeCombo.findData(dtype)
            if typeIndex != -1:
                self.typeCombo.setCurrentIndex(typeIndex)

            roleIndex = self.roleCombo.findData(self._column.roleKey())
            if roleIndex != -1:
                self.roleCombo.setCurrentIndex(roleIndex)

            opts = self._column.config().get('options', [])
            self.optionsEdit.setText(', '.join(opts))
            self.multiSelectChk.setChecked(self._column.config().get('multi_select', False))
            self.autocompleteChk.setChecked(bool(self._column.config().get('autocomplete', False)))
            if self._column.config().get('autocomplete_source') == 'shots':
                self.autocompleteShots.setChecked(True)
            self.visibleChk.setChecked(self._column.visibled())

            parameterIndex = self._column.config().get('parameter_index')
            comboIndex = self.pipelineParameterCombo.findData(parameterIndex)
            if comboIndex != -1:
                self.pipelineParameterCombo.setCurrentIndex(comboIndex)

            isSys = self._column.isSystem()
            self.systemChk.setChecked(isSys)

            isGlob = self._column.scope() == 'global'
            self.globalChk.setChecked(isGlob)

            excl = self._column.excludeProjects()
            if excl:
                self.excludeEdit.setText(', '.join(excl))
                self.excludeEdit.setEnabled(True)

            if isSys:
                self.globalChk.setEnabled(False)
                self.excludeEdit.setEnabled(False)

        self.copyBtn = QPushButton('Copy')
        self.copyBtn.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.copyBtn.setVisible(self._column is not None)
        self.pasteBtn = QPushButton('Paste')
        self.pasteBtn.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.pasteBtn.setVisible(self._column is None)
        self.pasteBtn.setEnabled(False)

        actionButton = self.copyBtn if self._column is not None else self.pasteBtn
        self._layout.addRow('', actionButton)
        self._layout.addRow('Display Name:', self.nameEdit)
        self._layout.addRow('Key (Unique):', self.keyEdit)
        self._layout.addRow('Data Type:', self.typeCombo)
        self._layout.addRow(self.pipelineParameterLabel, self.pipelineParameterCombo)
        self._layout.addRow('', self.optionScope)
        self._layout.addRow('Options (if array):', self.optionsEdit)
        self._layout.addRow('', self.optionsCsvDropArea)
        self._layout.addRow('', self.multiSelectChk)
        self._layout.addRow('', self.autocompleteWidget)
        self._layout.addRow('', self.visibleChk)
        self._layout.addRow('', self.systemChk)
        self._layout.addRow('', self.globalChk)
        self._layout.addRow('Exclude Projects:', self.excludeEdit)
        self._layout.addRow('Role:', self.roleCombo)

        self.saveBtn = QPushButton('Save' if self._column else 'Create')
        self._layout.addRow(self.saveBtn)
        self.nameEdit.textEdited.connect(self.onDisplayNameEdited)
        self._completer.activated[str].connect(self.onDisplayNameEdited)
        self.typeCombo.currentIndexChanged.connect(self.onDataTypeChanged)
        self.optionsEdit.textEdited.connect(self.onOptionsChanged)
        self.optionsCsvDropArea.setDropHandler(self.onOptionsCsvDropped)
        self.systemChk.toggled.connect(self.onSystemToggled)
        self.globalChk.toggled.connect(self.onGlobalToggled)
        self.copyBtn.clicked.connect(self.onCopy)
        self.pasteBtn.clicked.connect(self.onPaste)
        QApplication.clipboard().dataChanged.connect(self.updatePasteButtonState)
        self.saveBtn.clicked.connect(self.onSave)

        self._globalText = self.optionsEdit.text()
        self._projectText = (
            ', '.join(self._override) if self._override is not None else self._globalText
        )
        self.projectOptions.toggled.connect(self._switchOptionScope)
        self.onDataTypeChanged(self.typeCombo.currentIndex())
        self._originalInfo = self._columnInfoFromDialog()
        if self._override is not None:
            self.projectOptions.setChecked(True)
        self.onOptionsChanged()
        self.updatePasteButtonState()

    def savedColumnKey(self) -> str | None:
        return self._savedColumnKey

    def savedColumn(self) -> Column | None:
        # Used by ColumnListDialog to refresh the edited row with the selected role.
        return self._savedColumn

    def _generateUniqueKey(self, userInput: str, existingList: list[str]) -> str:
        parts = [part.strip().lower() for part in userInput.split(' ') if part.strip()]
        key = '_'.join(parts)
        key = userInput.lower().replace(' ', '_')
        if key not in existingList:
            return key

        counter = 1
        newKey = f'{key}_{counter}'
        while newKey in existingList:
            counter += 1
            newKey = f'{key}_{counter}'
        return newKey

    def _switchOptionScope(self, project: bool) -> None:
        if project:
            self._globalText = self.optionsEdit.text()
            self.optionsEdit.setText(self._projectText)
        else:
            self._projectText = self.optionsEdit.text()
            self.optionsEdit.setText(self._globalText)
        self.onOptionsChanged()

    def _updateOptionScope(self) -> None:
        enabled = (
            self._state is not None and self._column is not None
            and self.globalChk.isChecked() and self.typeCombo.currentData() == 'array'
        )
        if not enabled:
            self.globalOptions.setChecked(True)
        self.optionScope.setVisible(enabled)

    def onDataTypeChanged(self, index: int):
        dtype = self.typeCombo.itemData(index) or self.typeCombo.itemText(index).split(' ')[0]
        isPipelineParameter = dtype == 'pipeline_parameter'
        isGeneratedSelect = dtype in ('assets', 'shots')
        self.autocompleteWidget.setVisible(dtype == 'string')
        self.pipelineParameterLabel.setVisible(isPipelineParameter)
        self.pipelineParameterCombo.setVisible(isPipelineParameter)

        self._updateOptionScope()
        optionsLabel = self._layout.labelForField(self.optionsEdit)
        if optionsLabel is not None:
            optionsLabel.setVisible(not isGeneratedSelect)
        self.optionsEdit.setVisible(not isGeneratedSelect)

        if isGeneratedSelect:
            self.optionsEdit.clear()
            self.optionsEdit.setEnabled(False)
            self.optionsCsvDropArea.setEnabled(False)
            self.optionsCsvDropArea.setVisible(False)
            self.multiSelectChk.setChecked(True)
            self.multiSelectChk.setEnabled(False)
            self.multiSelectChk.setVisible(False)
        elif dtype == 'array':
            self.optionsEdit.setEnabled(True)
            self.optionsCsvDropArea.setEnabled(True)
            self.optionsCsvDropArea.setVisible(True)
            self.multiSelectChk.setEnabled(True)
            self.multiSelectChk.setVisible(True)
        else:
            self.optionsEdit.setEnabled(False)
            self.optionsCsvDropArea.setEnabled(False)
            self.optionsCsvDropArea.setVisible(False)
            self.multiSelectChk.setEnabled(False)
            self.multiSelectChk.setVisible(True)
            self.optionsEdit.clear()
            self.multiSelectChk.setChecked(False)

    def _loadPipelineParameters(self):
        self.pipelineParameterCombo.clear()
        try:
            repository = SQLiteRepository(self._pipelineSetting)
            parameters = sorted(
                repository.iterParameters(),
                key=lambda parameter: parameter.displayName().lower(),
            )
            for parameter in parameters:
                label = f'{parameter.displayName()} ({parameter.keyName()})'
                self.pipelineParameterCombo.addItem(label, parameter.id())
        except Exception as ex:
            self.pipelineParameterCombo.addItem(f'Parameters unavailable: {ex}')
            self.pipelineParameterCombo.setEnabled(False)

    def onOptionsCsvDropped(self, filePath: str):
        options = self._readOptionsFromCsv(filePath)
        if options is None:
            return

        # Keep existing save/validation logic by writing comma-separated values.
        self.optionsEdit.setText(', '.join(options))
        self.onOptionsChanged()

    def _readOptionsFromCsv(self, filePath: str) -> list[str] | None:
        # Expected format:
        # Options
        # Content Cell 01
        # Content Cell 02
        # ...
        try:
            with open(filePath, mode='r', newline='', encoding='utf-8-sig') as csvFile:
                rows = list(csv.reader(csvFile))
        except OSError as ex:
            QMessageBox.warning(self, 'CSV Import Error', f'Could not read CSV file.\n\n{ex}')
            return None

        nonEmptyRows = [row for row in rows if any(cell.strip() for cell in row)]
        if not nonEmptyRows:
            QMessageBox.warning(self, 'CSV Import Error', 'The CSV file is empty.')
            return None

        header = nonEmptyRows[0][0].strip().lower() if nonEmptyRows[0] else ''
        if header != 'options':
            QMessageBox.warning(
                self,
                'CSV Import Error',
                'Invalid CSV format. The first row must contain "Options".',
            )
            return None

        options = [
            row[0].strip()
            for row in nonEmptyRows[1:]
            if row and row[0].strip()
        ]

        if not options:
            QMessageBox.warning(
                self,
                'CSV Import Error',
                'No option values were found below the "Options" header.',
            )
            return None

        return options

    def onDisplayNameEdited(self, text: str):
        if self._column is None:
            key = self._generateUniqueKey(text, self._existingKeys)
            self.keyEdit.setText(key)

        if self._column is not None and (text == self._column.displayName() or text == ''):
            self.nameEdit.setStyleSheet('')
        else:
            self.nameEdit.setStyleSheet('QLineEdit {color: rgb(220, 150, 30);}')

    def onOptionsChanged(self):
        text = self.optionsEdit.text()
        options = [x.strip() for x in text.split(',') if x.strip()]
        if len(options) != len(set(options)):
            self.optionsEdit.setStyleSheet('color: red;')
            self.saveBtn.setEnabled(False)
        else:
            self.optionsEdit.setStyleSheet('')
            self.saveBtn.setEnabled(True)

    def onSystemToggled(self, checked: bool):
        if checked:
            self.globalChk.setChecked(True)
            self.globalChk.setEnabled(False)
            self.excludeEdit.setEnabled(False)
            self.excludeEdit.clear()
        else:
            self.globalChk.setEnabled(True)
            self.onGlobalToggled(self.globalChk.isChecked())

    def onGlobalToggled(self, checked: bool):
        self._updateOptionScope()
        if checked and not self.systemChk.isChecked():
            self.excludeEdit.setEnabled(True)
        else:
            self.excludeEdit.setEnabled(False)

    def _columnInfoFromDialog(self) -> dict[str, Any]:
        dtype = self.typeCombo.currentData() or self.typeCombo.currentText().split(' ')[0]
        isGeneratedSelect = dtype in ('assets', 'shots')
        role = self.roleCombo.currentData() or Role.Supervisor.keyName
        return {
            'format': self.CLIPBOARD_FORMAT,
            'display_name': self.nameEdit.text(),
            'key': self.keyEdit.text(),
            'data_type': dtype,
            'autocomplete': dtype == 'string' and self.autocompleteChk.isChecked(),
            'autocomplete_source': 'shots' if self.autocompleteShots.isChecked() else 'assets',
            'parameter_index': self.pipelineParameterCombo.currentData(),
            'options': [x.strip() for x in self.optionsEdit.text().split(',') if x.strip()],
            'multi_select': (
                True
                if isGeneratedSelect
                else self.multiSelectChk.isChecked() and self.multiSelectChk.isEnabled()
            ),
            'visibled': self.visibleChk.isChecked(),
            'is_system': self.systemChk.isChecked(),
            'is_global': self.globalChk.isChecked(),
            'exclude_projects': [
                x.strip() for x in self.excludeEdit.text().split(',') if x.strip()
            ],
            'role': role,
        }

    def onCopy(self):
        data = self._columnInfoFromDialog()
        QApplication.clipboard().setText(json.dumps(data, ensure_ascii=False))
        QMessageBox.information(self, 'Copy Column', 'Column data copied.')

    def _columnInfoFromClipboard(self) -> dict[str, Any] | None:
        try:
            data = json.loads(QApplication.clipboard().text())
        except json.JSONDecodeError:
            return None

        if not isinstance(data, dict) or data.get('format') != self.CLIPBOARD_FORMAT:
            return None
        return data

    def updatePasteButtonState(self):
        if self._column is not None:
            return
        self.pasteBtn.setEnabled(self._columnInfoFromClipboard() is not None)

    def _clearColumnInfoClipboard(self):
        if self._columnInfoFromClipboard() is not None:
            QApplication.clipboard().clear()
        self.updatePasteButtonState()

    def onPaste(self):
        data = self._columnInfoFromClipboard()
        if data is None:
            QMessageBox.warning(self, 'Paste Column', 'Clipboard does not contain column data.')
            self.updatePasteButtonState()
            return

        displayName = str(data.get('display_name') or '')
        self.nameEdit.setText(displayName)
        self.keyEdit.setText(self._generateUniqueKey(displayName, self._existingKeys))

        dtype = str(data.get('data_type') or 'string')
        typeIndex = self.typeCombo.findData(dtype)
        if typeIndex != -1:
            self.typeCombo.setCurrentIndex(typeIndex)
        self.onDataTypeChanged(self.typeCombo.currentIndex())

        options = data.get('options', [])
        self.autocompleteChk.setChecked(bool(data.get('autocomplete', False)))
        if data.get('autocomplete_source') == 'shots':
            self.autocompleteShots.setChecked(True)
        else:
            self.autocompleteAssets.setChecked(True)
        if isinstance(options, list):
            self.optionsEdit.setText(', '.join(str(option) for option in options))
        if dtype not in ('assets', 'shots'):
            self.multiSelectChk.setChecked(bool(data.get('multi_select', False)))
        self.visibleChk.setChecked(bool(data.get('visibled', True)))
        self.systemChk.setChecked(bool(data.get('is_system', False)))
        self.globalChk.setChecked(bool(data.get('is_global', False)))

        excludeProjects = data.get('exclude_projects', [])
        if isinstance(excludeProjects, list):
            self.excludeEdit.setText(', '.join(str(project) for project in excludeProjects))

        parameterIndex = data.get('parameter_index')
        parameterComboIndex = self.pipelineParameterCombo.findData(parameterIndex)
        if parameterComboIndex != -1:
            self.pipelineParameterCombo.setCurrentIndex(parameterComboIndex)

        roleIndex = self.roleCombo.findData(data.get('role') or Role.Supervisor.keyName)
        if roleIndex != -1:
            self.roleCombo.setCurrentIndex(roleIndex)

        self.onSystemToggled(self.systemChk.isChecked())
        self.onGlobalToggled(self.globalChk.isChecked())
        self.onDisplayNameEdited(displayName)
        self.onOptionsChanged()
        self._clearColumnInfoClipboard()

    def onSave(self):
        name = self.nameEdit.text()
        key = self.keyEdit.text()
        dtype = self.typeCombo.currentData() or self.typeCombo.currentText().split(' ')[0]
        isGeneratedSelect = dtype in ('assets', 'shots')
        parameterIndex = None
        autocompleteSource = None
        if dtype == 'string' and self.autocompleteChk.isChecked():
            autocompleteSource = 'shots' if self.autocompleteShots.isChecked() else 'assets'
        if dtype == 'pipeline_parameter':
            parameterIndex = self.pipelineParameterCombo.currentData()
            if parameterIndex is None:
                QMessageBox.warning(
                    self,
                    'Pipeline Parameter',
                    'Please select a Pipeline Parameter.',
                )
                return
        role = self.roleCombo.currentData()
        if role is None:
            role = next(
                (
                    roleItem.keyName
                    for roleItem in Role
                    if roleItem.displayName == self.roleCombo.currentText()
                ),
                Role.Supervisor.keyName,
            )
        roleObj = Role.fromKeyName(role)
        options = [x.strip() for x in self.optionsEdit.text().split(',') if x.strip()]
        multiSelect = (
            True
            if isGeneratedSelect
            else self.multiSelectChk.isChecked() and self.multiSelectChk.isEnabled()
        )
        visibled = self.visibleChk.isChecked()
        isSystem = self.systemChk.isChecked()
        isGlobal = self.globalChk.isChecked()
        exclude = [x.strip() for x in self.excludeEdit.text().split(',') if x.strip()]

        if name and key:
            try:
                savedColumnData: dict[str, Any] = {}
                columnId = self._column.id() if self._column is not None else ''
                columnRoot = (self._column.root() if self._column is not None else '') or self._root
                projectMode = self.projectOptions.isChecked()
                override = options if projectMode else None
                if projectMode and self._column is not None:
                    # Only the original shared list may go to the global column API.
                    options = self._column.config().get('options', [])
                info = self._columnInfoFromDialog()
                info['options'] = options
                preferenceOnly = (
                    self._column is not None and (projectMode or self._override is not None)
                    and info == self._originalInfo
                )
                if preferenceOnly and self._state and self._column:
                    if override != self._override:
                        self._state.setProjectArrayOptions(self._column, override)
                    self._savedColumn = self._column
                    self._savedColumnKey = key
                    self.accept()
                    return
                if self._column is not None and not columnId:
                    # Templates have keys but no database IDs. Resolve before saving.
                    serverColumn = self._api.getColumn(columnRoot, key)
                    if serverColumn is not None:
                        resolvedColumn = Column.fromDict(serverColumn)
                        columnId = resolvedColumn.id()
                        if not columnId:
                            raise ValueError(
                                'The server returned this column without a database ID.'
                            )
                        columnRoot = resolvedColumn.root() or columnRoot
                if columnId:
                    responseData = self._api.updateColumn(
                        columnId,
                        name,
                        dtype,
                        options,
                        multiSelect,
                        visibled,
                        isGlobal,
                        exclude,
                        isSystem,
                        role=role,
                        parameterIndex=parameterIndex,
                        autocompleteSource=autocompleteSource,
                        root=columnRoot,
                        key=key,
                    )
                    if isinstance(responseData, dict):
                        savedColumnData = responseData
                else:
                    responseData = self._api.createColumn(
                        columnRoot,
                        name,
                        key,
                        dtype,
                        options,
                        multiSelect,
                        visibled,
                        isGlobal,
                        exclude,
                        isSystem,
                        role=role,
                        parameterIndex=parameterIndex,
                        autocompleteSource=autocompleteSource,
                    )
                    if isinstance(responseData, dict):
                        savedColumnData = responseData
                if self._state and self._column and override != self._override:
                    self._state.setProjectArrayOptions(self._column, override)
            except Exception as ex:
                QMessageBox.warning(
                    self,
                    'Save Column Failed',
                    f'Could not save column "{name}".\n\n{ex}',
                )
                return

            self._isChanged = True
            self._savedColumnKey = key
            # Build a local copy from the API response and dialog values so the
            # manager can edit a newly-created column without reopening.
            columnData: dict[str, Any] = (
                savedColumnData
                or (self._column.asDict() if self._column else {})
            )
            columnConfig = dict(columnData.get('config', {}))
            columnConfig['options'] = options
            columnConfig['multi_select'] = multiSelect
            columnConfig['autocomplete'] = autocompleteSource is not None
            columnConfig['autocomplete_source'] = autocompleteSource or ''
            columnConfig['role'] = roleObj.keyName
            columnConfig['role_setting'] = roleObj.keyName
            if dtype == 'pipeline_parameter' and parameterIndex is not None:
                columnConfig['parameter_index'] = parameterIndex
            else:
                columnConfig.pop('parameter_index', None)
            columnData.update(
                {
                    'root': columnData.get('root') or columnRoot,
                    'key': key,
                    'display_name': name,
                    'data_type': dtype,
                    'scope': 'global' if isGlobal else 'project',
                    'exclude_projects': exclude,
                    'is_system': isSystem,
                    'role': roleObj.keyName,
                    'role_setting': roleObj.keyName,
                    'config': columnConfig,
                    'visibled': visibled,
                }
            )
            self._savedColumn = Column.fromDict(columnData)
            if self._column is None or self._column.roleKey() != roleObj.keyName:
                QMessageBox.information(
                    self,
                    'Column Role Preference',
                    (
                        f'The selected role "{roleObj.displayName}" for "{name}" '
                        'will be saved in project preferences.'
                    ),
                )
            self.accept()


class ColumnListDialog(QDialog):
    def __init__(
        self,
        api: ApiClient,
        project: str,
        studio: str,
        root: str,
        columns: list[Column],
        columnOrder: list[str],
        dataRepository: DataRepository,
        state: State,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._api = api
        self._project = project
        self._studio = studio
        self._root = root
        self._columns = columns
        self._columnOrder = columnOrder
        self._dataRepo = dataRepository
        self._state = state

        self._user = self._state.userName()

        # Permission
        self._canEdit = self._state.hasPermission(Permission.CanEditColumns)
        self._canAdd = self._state.hasPermission(Permission.CanAddColumns)
        self._canRemove = self._state.hasPermission(Permission.CanRemoveColumns)
        self._canSaveProjectOrder = self._state.hasPermission(Permission.CanSaveProjectColumnOrder)

        self.setWindowTitle(f'[{self._root.title()}] Column Manager')
        if parent is not None:
            self.resize(parent.size())
        else:
            self.resize(800, 500)
        layout = QVBoxLayout(self)

        columnBtnLayout = QHBoxLayout()
        hSpacer = QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        saveColumnBtn = QPushButton('Save Column Order')
        saveColumnBtn.setMinimumWidth(120)
        saveColumnBtn.setVisible(self._canSaveProjectOrder)
        saveColumnBtn.clicked.connect(self.saveColumnOrder)
        columnBtnLayout.addItem(hSpacer)
        columnBtnLayout.addWidget(saveColumnBtn)
        if self._canSaveProjectOrder:
            layout.addLayout(columnBtnLayout)

        self.table = QTableWidget()
        self.table.setColumnCount(7)
        # Show configured role so managers can audit column access rules.
        self.table.setHorizontalHeaderLabels(
            ['Name', 'Key', 'Type', 'Scope', 'Visible', 'System', 'Role']
        )
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(80)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        configureDialogTableWrap(self.table, self._state.appPrefs().wrapText())
        layout.addWidget(self.table)

        btnLayout = QHBoxLayout()
        addBtn = QPushButton('Add Column')
        addBtn.setEnabled(self._canAdd)
        editBtn = QPushButton('Edit Column')
        editBtn.setEnabled(self._canEdit)
        removeBtn = QPushButton('Remove Column')
        removeBtn.setEnabled(self._canRemove)
        btnLayout.addWidget(addBtn)
        btnLayout.addWidget(editBtn)
        btnLayout.addWidget(removeBtn)
        layout.addLayout(btnLayout)

        self.table.doubleClicked.connect(self.editColumn)
        addBtn.clicked.connect(self.addColumn)
        editBtn.clicked.connect(lambda: self.editColumn(self.table.currentIndex()))
        removeBtn.clicked.connect(self.removeColumn)

        self._isChanged = False

        self.refreshList(self._columns)
        if self.table.rowCount() > 0:
            self.table.selectRow(0)

    def _getColumnKeys(self) -> list[str]:
        return [column.key() for column in self._columns]

    def _getColumnNames(self) -> list[str]:
        return [column.displayName() for column in self._columns]

    def _rebuildColumns(self) -> None:
        allTemplates = list(self._dataRepo.loadTemplateColumns(self._project))
        tempColumns = [c for c in allTemplates if c.root() in ('common', self._root)]

        dbColumns = self._api.getColumns()
        tempExistKeys = {col.key() for col in tempColumns}

        for dbCol in dbColumns:
            if dbCol.get('root') not in ('common', self._root):
                continue

            column = Column.fromDict(dbCol)

            if column.key() not in tempExistKeys:
                tempColumns.append(column)
            else:
                for i, tempCol in enumerate(tempColumns):
                    if tempCol.key() == column.key():
                        tempColumns[i] = column
                        break

        roleOverrides = self._state.columnRoleOverrides(self._root)
        if roleOverrides:
            tempColumns = [
                col.withRole(roleOverrides[col.key()])
                if col.key() in roleOverrides
                else col
                for col in tempColumns
            ]

        self._columns = sorted(tempColumns, key=lambda c: c.createdAtUtc() or '0')

    def isChanged(self) -> bool:
        return self._isChanged

    def getColumns(self) -> list[Column]:
        return [col for col in self._columns]

    def _upsertSavedColumn(self, column: Column | None) -> None:
        # Re-apply the saved dialog data after rebuilding from server/template columns.
        if column is None:
            return
        for index, existingColumn in enumerate(self._columns):
            if existingColumn.key() == column.key():
                if not column.id() and existingColumn.id():
                    columnData = column.asDict()
                    columnData['id'] = existingColumn.id()
                    column = Column.fromDict(columnData)
                self._columns[index] = column
                return
        self._columns.append(column)

    def refreshList(self, columns: list[Column] | None = None):
        cols = columns if columns is not None else self._columns
        _cols = {col.key(): col for col in cols}
        self.table.clearContents()
        self.table.setRowCount(len(_cols))

        rowIdx = 0
        for columnOrder in self._columnOrder:
            col = _cols.pop(columnOrder, None)

            if col is None:
                continue
            self.table.setItem(rowIdx, 0, QTableWidgetItem(col.displayName()))
            self.table.setItem(rowIdx, 1, QTableWidgetItem(col.key()))
            self.table.setItem(rowIdx, 2, QTableWidgetItem(col.dataType()))
            self.table.setItem(rowIdx, 3, QTableWidgetItem(col.scope()))
            self.table.setItem(rowIdx, 4, QTableWidgetItem(str(col.visibled())))
            self.table.setItem(rowIdx, 5, QTableWidgetItem(str(col.isSystem())))
            # Display role setting from the merged template/database column definition.
            self.table.setItem(rowIdx, 6, QTableWidgetItem(col.roleDisplayName()))
            rowIdx += 1

        for col in _cols.values():
            self.table.setItem(rowIdx, 0, QTableWidgetItem(col.displayName()))
            self.table.setItem(rowIdx, 1, QTableWidgetItem(col.key()))
            self.table.setItem(rowIdx, 2, QTableWidgetItem(col.dataType()))
            self.table.setItem(rowIdx, 3, QTableWidgetItem(col.scope()))
            self.table.setItem(rowIdx, 4, QTableWidgetItem(str(col.visibled())))
            self.table.setItem(rowIdx, 5, QTableWidgetItem(str(col.isSystem())))
            self.table.setItem(rowIdx, 6, QTableWidgetItem(col.roleDisplayName()))
            rowIdx += 1

    def _selectRowByKey(self, key: str | None):
        if not key:
            return
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 1)
            if item and item.text() == key:
                self.table.selectRow(row)
                self.table.scrollToItem(item)
                break

    def _getSelectedColumn(self, row: int) -> Column | None:
        keyItem = self.table.item(row, 1)
        if keyItem is None:
            return None
        key = keyItem.text()
        return next((col for col in self._columns if col.key() == key), None)

    def addColumn(self):
        keys = self._getColumnKeys()
        names = self._getColumnNames()
        dlg = ColumnEditDialog(
            self._api,
            self._root,
            keys,
            names,
            self._dataRepo,
            self._state.roleManager(),
            self._state.pipelineSetting(),
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._isChanged = True
            savedColumn = dlg.savedColumn()
            if savedColumn is not None:
                self._state.setColumnRole(self._root, savedColumn.key(), savedColumn.roleKey())
            self._rebuildColumns()
            self._upsertSavedColumn(savedColumn)
            self.refreshList()
            self._selectRowByKey(dlg.savedColumnKey())

    def editColumn(self, index: QModelIndex):
        if not index.isValid():
            return
        row = index.row()
        colData = self._getSelectedColumn(row)
        if colData is None:
            return
        keys = self._getColumnKeys()
        names = self._getColumnNames()
        dlg = ColumnEditDialog(
            self._api,
            self._root,
            keys,
            names,
            self._dataRepo,
            self._state.roleManager(),
            self._state.pipelineSetting(),
            column=colData,
            state=self._state,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._isChanged = True
            savedColumn = dlg.savedColumn()
            if savedColumn is not None and savedColumn.roleKey() != colData.roleKey():
                self._state.setColumnRole(self._root, savedColumn.key(), savedColumn.roleKey())
            self._rebuildColumns()
            self._upsertSavedColumn(savedColumn)
            self.refreshList()
            self._selectRowByKey(dlg.savedColumnKey())

    def removeColumn(self):
        index = self.table.currentIndex()
        if not index.isValid():
            return
        row = index.row()
        colData = self._getSelectedColumn(row)
        if colData is None:
            return

        confirm = QMessageBox.question(
            self,
            'Confirm',
            f'Are you sure you want to remove column "{colData.displayName()}"?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm == QMessageBox.StandardButton.Yes:
            self._api.deleteColumn(colData.id(), self._studio, self._user)
            self._isChanged = True
            self._rebuildColumns()
            self.refreshList()

    def saveColumnOrder(self):
        self._state.setColumnOrder(self._columnOrder, str(Sections.PROJECT), self._root)
