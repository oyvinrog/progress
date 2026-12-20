import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15

Dialog {
    id: dialog
    objectName: "goalRangeDialog"
    property var goalModel
    property bool activityCard: false
    property bool calendarCreation: false
    readonly property bool addingCalendarActivity: calendarCreation && !goalId && !nodeId && !activityCard && !saveHandler
    property string successMessage: ""
    signal activityCreated(string id, string name)
    property real anchorX: 0
    property real anchorY: 0
    property var saveHandler: null
    property string sourceStart: ""
    property string sourceEnd: ""
    signal activityOpened(string id)
    property var projectManager
    property string goalId: ""
    property var nodeController: null
    property string nodeId: ""
    title: activityCard ? "Activity details" : goalId ? "Edit Goal Time Range" : "Add Goal with Time Range"
    modal: !activityCard
    anchors.centerIn: activityCard ? null : parent
    x: activityCard ? Math.max(8, Math.min(anchorX, parent.width - width - 8)) : 0
    y: activityCard ? Math.max(8, Math.min(anchorY, parent.height - height - 8)) : 0
    width: Math.min(360, parent ? parent.width - 16 : 360)
    function refreshName(name) { nameField.text = name }
    function show(goal, selectedDate) {
        remind.checked = false
        nodeId = ""
        goalId = goal ? goal.id : ""
        nameField.text = goal ? goal.name : ""
        var today = selectedDate || Qt.formatDate(new Date(), "yyyy-MM-dd")
        startField.text = goal ? (goal.startDate || goal.goalStartDate || today) : today
        endField.text = goal ? (goal.endDate || goal.goalEndDate || today) : today
        sourceStart = startField.text; sourceEnd = endField.text
        errorLabel.text = ""
        successMessage = ""
        open()
    }
    function showForNode(id, name) {
        goalId = ""
        nodeId = id
        nameField.text = name
        startField.text = Qt.formatDate(new Date(), "yyyy-MM-dd")
        endField.text = startField.text
        sourceStart = startField.text; sourceEnd = endField.text
        errorLabel.text = ""
        successMessage = ""
        open()
    }
    function suggestReminder() {
        var soon = new Date(Date.now() + 60 * 60 * 1000)
        var day = Qt.formatDate(soon, "yyyy-MM-dd")
        reminderDay.text = startField.text > day ? startField.text : day
        reminderTime.text = startField.text > day ? "09:00" : Qt.formatTime(soon, "HH:mm")
    }
    function saveRange(addAnother) {
        errorLabel.text = ""
        successMessage = ""
        if (nodeId) {
            if (!nodeController || !nodeController.createScheduledGoalFromNode(nodeId, startField.text, endField.text)) {
                errorLabel.text = "Choose a valid end date on or after the start date. The node must still exist and not already be a goal."
                return
            }
            dialog.close()
            return
        }
        if (dialog.saveHandler) {
            if (dialog.saveHandler(dialog.goalId, startField.text, endField.text)) dialog.close()
            else errorLabel.text = "Could not save. Choose a valid end date on or after the start date and try again."
            return
        }
        if (!dialog.goalModel) return
        var when = ""
        if (addingCalendarActivity && remind.checked) {
            when = reminderDay.text + " " + reminderTime.text.trim()
            var reminderAt = Date.fromLocaleString(Qt.locale("C"), when, "yyyy-MM-dd HH:mm")
            if (!(reminderAt.getTime() > Date.now()) || Qt.formatDateTime(reminderAt, "yyyy-MM-dd HH:mm") !== when) {
                errorLabel.text = "Choose a future reminder date and time (HH:mm)."
                reminderTime.forceActiveFocus()
                return
            }
        }
        var id = dialog.goalId
        var ok = id ? dialog.goalModel.setGoalRange(id, startField.text, endField.text)
                    : (id = dialog.goalModel.createScheduledGoal(nameField.text, startField.text, endField.text)) !== ""
        if (!ok) {
            errorLabel.text = "Enter a name and choose an end date on or after the start date."
            return
        }
        if (!dialog.goalId) {
            var createdName = nameField.text.trim()
            dialog.activityCreated(id, createdName)
            if (when && !dialog.projectManager.setGoalReminder(id, when)) {
                dialog.goalId = id
                errorLabel.text = "Goal added, but the reminder could not be saved. Set it from the goal in the mindmap."
                return
            }
            if (!dialog.calendarCreation && dialog.projectManager)
                dialog.projectManager.switchTab(dialog.goalModel.goalIndex(id))
            if (addAnother && dialog.addingCalendarActivity) {
                successMessage = "Added ‘" + createdName + "’"
                remind.checked = false
                nameField.text = ""
                nameField.forceActiveFocus()
                return
            }
        }
        dialog.close()
    }
    onOpened: {
        if (goalId || nodeId) startField.forceActiveFocus()
        else nameField.forceActiveFocus()
    }
    onClosed: datePicker.close()
    Shortcut { sequence: "Return"; enabled: dialog.visible && !datePicker.visible; onActivated: dialog.saveRange() }
    Shortcut { sequence: "Enter"; enabled: dialog.visible && !datePicker.visible; onActivated: dialog.saveRange() }
    Shortcut { sequences: ["Ctrl+Return", "Ctrl+Enter"]; enabled: dialog.visible && dialog.addingCalendarActivity && !datePicker.visible; onActivated: dialog.saveRange(true) }

    Popup {
        id: datePicker
        objectName: "goalDatePicker"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(352, parent ? parent.width - 16 : 352)
        padding: 12
        modal: true
        focus: true
        property var targetField: null
        property string mode: ""
        property string firstDay: ""
        property string hoveredDay: ""
        property string today: ""
        property int year: 2000
        property int month: 0
        readonly property string previewDay: hoveredDay || firstDay
        readonly property string rangeStart: firstDay ? (previewDay < firstDay ? previewDay : firstDay)
            : mode === "reminder" ? reminderDay.text : startField.text
        readonly property string rangeEnd: firstDay ? (previewDay > firstDay ? previewDay : firstDay)
            : mode === "reminder" ? reminderDay.text : endField.text

        function showFor(field, selectionMode) {
            targetField = field
            mode = selectionMode
            firstDay = ""
            hoveredDay = ""
            today = Qt.formatDate(new Date(), "yyyy-MM-dd")
            var parts = (mode === "reminder" || mode === "to" ? field.text : startField.text).split("-")
            year = Number(parts[0])
            month = Number(parts[1]) - 1
            open()
        }
        function changeMonth(offset) {
            hoveredDay = ""
            var date = new Date(year, month + offset, 1)
            year = date.getFullYear()
            month = date.getMonth()
        }
        function selectDate(date) {
            if (mode === "range" && !firstDay) {
                firstDay = date
                return
            }
            if (mode === "reminder") {
                reminderDay.text = date
            } else if (mode === "from") {
                startField.text = date
                if (date > endField.text) endField.text = date
            } else if (mode === "to") {
                endField.text = date
                if (date < startField.text) startField.text = date
            } else {
                // ISO dates sort chronologically, even across months and years.
                startField.text = firstDay && firstDay < date ? firstDay : date
                endField.text = firstDay && firstDay > date ? firstDay : date
            }
            close()
        }
        onClosed: { if (targetField && dialog.visible) targetField.forceActiveFocus() }
        contentItem: ColumnLayout {
            Label {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                font.bold: true
                text: datePicker.mode === "range"
                    ? (datePicker.firstDay ? "Choose the other date" : "Choose the first date")
                    : datePicker.mode === "from" ? "Choose a start date"
                    : datePicker.mode === "to" ? "Choose an end date"
                    : datePicker.mode === "reminder" ? "Choose a reminder date" : "Choose a single day"
            }
            Label {
                visible: datePicker.mode === "range"
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                text: datePicker.firstDay ? datePicker.rangeStart + "  –  " + datePicker.rangeEnd
                                          : "Select two dates in either order"
            }
            RowLayout {
                Button { objectName: "goalDatePreviousMonth"; text: "‹"; Accessible.name: "Previous month"; onClicked: datePicker.changeMonth(-1) }
                Label {
                    Layout.fillWidth: true
                    horizontalAlignment: Text.AlignHCenter
                    text: Qt.formatDate(new Date(datePicker.year, datePicker.month, 1), "MMMM yyyy")
                }
                Button { objectName: "goalDateNextMonth"; text: "›"; Accessible.name: "Next month"; onClicked: datePicker.changeMonth(1) }
            }
            GridLayout {
                columns: 7
                Layout.fillWidth: true
                columnSpacing: 2
                rowSpacing: 2
                Repeater {
                    model: ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
                    Label { required property string modelData; text: modelData; Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter }
                }
                Repeater {
                    model: 42
                    Button {
                        required property int index
                        readonly property int day: index - ((new Date(datePicker.year, datePicker.month, 1).getDay() + 6) % 7) + 1
                        readonly property bool validDay: day > 0 && day <= new Date(datePicker.year, datePicker.month + 1, 0).getDate()
                        objectName: "goalDateDay_" + day
                        text: validDay ? day : ""
                        enabled: validDay
                        opacity: validDay ? 1 : 0
                        Layout.fillWidth: true
                        Layout.preferredWidth: 36
                        Layout.preferredHeight: 32
                        readonly property string isoDate: validDay
                            ? Qt.formatDate(new Date(datePicker.year, datePicker.month, day), "yyyy-MM-dd") : ""
                        readonly property bool inRange: validDay && isoDate >= datePicker.rangeStart && isoDate <= datePicker.rangeEnd
                        highlighted: validDay && (isoDate === datePicker.rangeStart || isoDate === datePicker.rangeEnd)
                        hoverEnabled: true
                        onHoveredChanged: {
                            if (hovered) datePicker.hoveredDay = isoDate
                            else if (datePicker.hoveredDay === isoDate) datePicker.hoveredDay = ""
                        }
                        background: Rectangle {
                            radius: 5
                            color: parent.highlighted ? palette.highlight
                                : parent.inRange || parent.hovered ? Qt.tint(palette.button, Qt.alpha(palette.highlight, 0.24))
                                : palette.button
                            border.width: parent.visualFocus || parent.hovered ? 2 : parent.isoDate === datePicker.today ? 1 : 0
                            border.color: parent.highlighted ? palette.highlightedText : palette.highlight
                        }
                        contentItem: Label {
                            text: parent.text
                            horizontalAlignment: Text.AlignHCenter
                            verticalAlignment: Text.AlignVCenter
                            font.bold: parent.highlighted || parent.isoDate === datePicker.today
                            color: parent.highlighted ? palette.highlightedText : palette.buttonText
                        }
                        Accessible.name: isoDate
                        onClicked: datePicker.selectDate(isoDate)
                        Keys.onReturnPressed: datePicker.selectDate(isoDate)
                        Keys.onEnterPressed: datePicker.selectDate(isoDate)
                    }
                }
            }
            RowLayout {
                Button {
                    objectName: "goalDateToday"
                    text: "Today"
                    onClicked: {
                        var now = new Date()
                        datePicker.year = now.getFullYear()
                        datePicker.month = now.getMonth()
                        datePicker.selectDate(Qt.formatDate(now, "yyyy-MM-dd"))
                    }
                }
                Item { Layout.fillWidth: true }
                Button { objectName: "goalDateCancel"; text: "Cancel"; onClicked: datePicker.close() }
            }
        }
    }
    contentItem: ColumnLayout {
        TextField { id: nameField; objectName: "goalRangeName"; visible: !dialog.activityCard; Layout.fillWidth: true; placeholderText: "Goal name"; readOnly: !!dialog.goalId || !!dialog.nodeId }
        Label { visible: dialog.activityCard; text: nameField.text; Layout.fillWidth: true; wrapMode: Text.WordWrap; font.bold: true }
        GridLayout {
            columns: 2
            Layout.fillWidth: true
            Label { text: "From" }
            Label { text: "To (inclusive)" }
            Button {
                id: startField
                objectName: "goalRangeStart"
                Layout.fillWidth: true
                Accessible.name: "Choose start date: " + text
                onClicked: datePicker.showFor(startField, "from")
            }
            Button {
                id: endField
                objectName: "goalRangeEnd"
                Layout.fillWidth: true
                Accessible.name: "Choose end date: " + text
                onClicked: datePicker.showFor(endField, "to")
            }
            Button {
                objectName: "goalPickRange"
                text: "Pick range"
                Layout.fillWidth: true
                onClicked: datePicker.showFor(this, "range")
            }
            Button {
                objectName: "goalPickSingle"
                text: "Single day"
                Layout.fillWidth: true
                onClicked: datePicker.showFor(this, "single")
            }
        }
        CheckBox {
            id: remind
            objectName: "goalRangeRemind"
            visible: dialog.addingCalendarActivity && !!dialog.projectManager && !!dialog.projectManager.setGoalReminder
            text: "Remind me"
            onCheckedChanged: if (checked) dialog.suggestReminder()
        }
        RowLayout {
            visible: remind.visible && remind.checked
            Button {
                id: reminderDay
                objectName: "goalReminderDate"
                Layout.fillWidth: true
                Accessible.name: "Choose reminder date: " + text
                onClicked: datePicker.showFor(reminderDay, "reminder")
            }
            Label { text: "at" }
            TextField {
                id: reminderTime
                objectName: "goalReminderTime"
                Layout.preferredWidth: 82
                placeholderText: "HH:mm"
                Accessible.name: "Reminder time (24-hour)"
                selectByMouse: true
                onActiveFocusChanged: if (activeFocus) selectAll()
            }
        }
        Label { id: errorLabel; objectName: "goalRangeError"; Layout.fillWidth: true; wrapMode: Text.WordWrap; color: "#ffaaa0"; visible: text.length > 0 }
        Label { objectName: "goalRangeSuccess"; text: dialog.successMessage; Layout.fillWidth: true; wrapMode: Text.WordWrap; visible: text.length > 0 }
        Button {
            visible: dialog.activityCard; text: "Open activity"; objectName: "openCalendarActivity"
            onClicked: { dialog.activityOpened(dialog.goalId); dialog.close() }
        }
        GridLayout {
            columns: dialog.addingCalendarActivity && dialog.availableWidth >= 300 ? 3 : 2
            Button {
                text: dialog.addingCalendarActivity ? "Add" : "Save"; objectName: "saveGoalRange"
                onClicked: dialog.saveRange()
            }
            Button {
                text: "Add another"; objectName: "addAnotherGoalRange"
                visible: dialog.addingCalendarActivity
                ToolTip.visible: hovered
                ToolTip.text: "Add and keep these dates for the next activity (Ctrl+Enter)"
                onClicked: dialog.saveRange(true)
            }
            Button { objectName: "cancelGoalRange"; text: "Cancel"; onClicked: dialog.close() }
        }
    }
}
