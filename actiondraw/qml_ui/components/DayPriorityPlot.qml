import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15

Popup {
    id: root
    objectName: "dayPriorityPlot"
    anchors.centerIn: parent
    width: Math.min(900, parent.width - 24)
    height: Math.min(550, parent.height - 24)
    modal: true
    focus: true
    padding: 12
    closePolicy: Popup.CloseOnEscape
    palette.base: "#21313d"
    palette.button: "#354e63"
    palette.buttonText: "#e0e9ef"
    palette.text: "#e0e9ef"
    palette.highlight: "#3b6b8a"
    palette.highlightedText: "#ffffff"

    property var projectManager
    property string day: ""
    property var entries: []
    property string selectedId: ""
    readonly property var selectedEntry: entries.find(function(entry) { return entry.id === selectedId }) || null

    function showDay(dateKey) {
        day = dateKey
        refresh()
        open()
    }
    function refresh() {
        if (!day || !projectManager) return
        var updated = projectManager.dayPriorityEntries(day)
        if (JSON.stringify(entries) === JSON.stringify(updated)) return
        entries = updated
        if (!selectedEntry) selectedId = entries.length ? entries[0].id : ""
    }
    onClosed: {
        day = ""
        selectedId = ""
        entries = []
    }
    background: Rectangle { color: "#192832"; radius: 10; border.color: "#3b566a" }

    contentItem: ColumnLayout {
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            Label {
                Layout.fillWidth: true
                text: "Priority Plot · " + root.day
                color: "#e0e9ef"
                font.bold: true
                elide: Text.ElideRight
            }
            ToolButton {
                text: "×"
                Accessible.name: "Close day priority plot"
                onClicked: root.close()
            }
        }

        Label {
            visible: root.entries.length === 0
            Layout.fillWidth: true
            Layout.fillHeight: true
            text: "No single-day activities"
            color: "#9aafbd"
        }

        GridLayout {
            columns: root.width >= 620 ? 2 : 1
            visible: root.entries.length > 0
            Layout.fillWidth: true
            Layout.fillHeight: true
            columnSpacing: 10
            rowSpacing: 6

            PriorityPlotCanvas {
                objectName: "dayPriorityPlotCanvas"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: 110
                dayPoints: root.entries
                selectedDayActivityId: root.selectedId
                onDayPointClicked: function(activityId) { root.selectedId = activityId }
                onDayPointMoved: function(activityId, minutes, value) {
                    root.projectManager.setDayPriorityPoint(root.day, activityId, minutes, value)
                }
            }

            ColumnLayout {
                Layout.fillWidth: root.width < 620
                Layout.preferredWidth: root.width >= 620 ? 215 : -1
                Layout.fillHeight: root.width >= 620
                spacing: 4

                ListView {
                    objectName: "dayPriorityActivityList"
                    Layout.fillWidth: true
                    Layout.fillHeight: root.width >= 620
                    Layout.preferredHeight: 90
                    Layout.minimumHeight: 40
                    clip: true
                    model: root.entries
                    currentIndex: root.entries.findIndex(function(entry) { return entry.id === root.selectedId })
                    onCurrentIndexChanged: if (currentIndex >= 0) positionViewAtIndex(currentIndex, ListView.Contain)
                    ScrollBar.vertical: ScrollBar { }
                    delegate: ItemDelegate {
                        required property var modelData
                        objectName: "dayPriorityEntry_" + modelData.id
                        width: ListView.view.width
                        highlighted: modelData.id === root.selectedId
                        text: (modelData.rank ? modelData.rank + ". " : "") + modelData.name
                        Accessible.description: "Plot score " + modelData.score.toFixed(2)
                        ToolTip.visible: hovered
                        ToolTip.text: modelData.name + " · Score " + modelData.score.toFixed(2)
                        onClicked: root.selectedId = modelData.id
                    }
                }

                RowLayout {
                    Label { text: "Time (min)"; color: "#e0e9ef"; Layout.fillWidth: true }
                    SpinBox {
                        objectName: "dayPriorityMinutes"
                        Accessible.name: "Estimated time in minutes"
                        from: 1; to: 1440; editable: true
                        value: root.selectedEntry ? root.selectedEntry.minutes : 60
                        enabled: !!root.selectedEntry
                        onValueModified: {
                            if (root.selectedEntry) root.projectManager.setDayPriorityPoint(
                                root.day, root.selectedId, value, root.selectedEntry.value)
                        }
                    }
                }

                RowLayout {
                    Label { text: "Value"; color: "#e0e9ef"; Layout.fillWidth: true }
                    SpinBox {
                        id: valueInput
                        objectName: "dayPriorityValue"
                        Accessible.name: "Subjective value"
                        from: 0; to: 100; editable: true
                        value: root.selectedEntry ? Math.round(root.selectedEntry.value * 10) : 10
                        enabled: !!root.selectedEntry
                        validator: DoubleValidator { bottom: 0; top: 10; decimals: 1; locale: valueInput.locale.name }
                        textFromValue: function(value, locale) { return Number(value / 10).toLocaleString(locale, "f", 1) }
                        valueFromText: function(text, locale) { return Math.round(Number.fromLocaleString(locale, text) * 10) }
                        onValueModified: {
                            if (root.selectedEntry) root.projectManager.setDayPriorityPoint(
                                root.day, root.selectedId, root.selectedEntry.minutes, value / 10)
                        }
                    }
                }
            }
        }

        Button {
            objectName: "applyDayPlotOrder"
            Layout.alignment: Qt.AlignRight
            text: "Apply plot order"
            enabled: root.entries.length > 0
            onClicked: root.projectManager.applyDayPlotOrder(root.day)
        }
    }
}
