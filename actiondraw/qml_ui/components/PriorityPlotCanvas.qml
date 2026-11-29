import QtQuick 2.15
import QtQuick.Controls 2.15

Rectangle {
    id: root
    property var tabModel: null
    property int selectedTabIndex: -1
    property var dayPoints: null
    property string selectedDayActivityId: ""
    readonly property bool dayMode: dayPoints !== null
    property real minTimeHours: 1.01
    property real maxTimeHours: 12.0
    readonly property real minTime: dayMode ? 1 : minTimeHours
    readonly property real maxTime: dayMode ? 1440 : maxTimeHours
    property real minSubjectiveValue: 0.0
    property real maxSubjectiveValue: 10.0
    property real leftPadding: 58
    property real rightPadding: 24
    property real topPadding: 28
    property real bottomPadding: 44
    signal pointPlanRequested(int tabIndex)
    signal pointClicked(int tabIndex)
    signal pointDoubleClicked(int tabIndex)
    signal dayPointClicked(string activityId)
    signal dayPointMoved(string activityId, int minutes, real value)

    radius: 12
    color: "#0f1e2b"
    border.color: "#2a4a63"
    border.width: 1
    clip: true

    function plotWidth() {
        return Math.max(1, width - leftPadding - rightPadding)
    }

    function plotHeight() {
        return Math.max(1, height - topPadding - bottomPadding)
    }

    function toX(time) {
        var clamped = Math.max(minTime, Math.min(maxTime, time))
        var ratio = dayMode ? Math.log(clamped) / Math.log(maxTime) : (clamped - minTime) / (maxTime - minTime)
        return leftPadding + ratio * plotWidth()
    }

    function toY(subjectiveValue) {
        var clamped = Math.max(minSubjectiveValue, Math.min(maxSubjectiveValue, subjectiveValue))
        var ratio = (clamped - minSubjectiveValue) / (maxSubjectiveValue - minSubjectiveValue)
        return height - bottomPadding - (ratio * plotHeight())
    }

    function fromX(xCoord) {
        var normalized = (xCoord - leftPadding) / plotWidth()
        normalized = Math.max(0, Math.min(1, normalized))
        return dayMode ? Math.pow(maxTime, normalized) : minTime + normalized * (maxTime - minTime)
    }

    function fromY(yCoord) {
        var normalized = (height - bottomPadding - yCoord) / plotHeight()
        normalized = Math.max(0, Math.min(1, normalized))
        return minSubjectiveValue + normalized * (maxSubjectiveValue - minSubjectiveValue)
    }

    Canvas {
        id: axisCanvas
        anchors.fill: parent
        onPaint: {
            var ctx = getContext("2d")
            ctx.reset()
            ctx.clearRect(0, 0, width, height)

            var left = root.leftPadding
            var right = width - root.rightPadding
            var top = root.topPadding
            var bottom = height - root.bottomPadding

            ctx.strokeStyle = "#43637e"
            ctx.lineWidth = 1

            var dayTicks = [1, 5, 15, 60, 240, 1440]
            for (var i = 0; i <= 5; ++i) {
                var gx = root.dayMode ? root.toX(dayTicks[i]) : left + (i / 5.0) * (right - left)
                ctx.beginPath()
                ctx.moveTo(gx, top)
                ctx.lineTo(gx, bottom)
                ctx.stroke()
            }

            for (var j = 0; j <= 5; ++j) {
                var gy = top + (j / 5.0) * (bottom - top)
                ctx.beginPath()
                ctx.moveTo(left, gy)
                ctx.lineTo(right, gy)
                ctx.stroke()
            }

            ctx.strokeStyle = "#8fbad8"
            ctx.lineWidth = 2
            ctx.beginPath()
            ctx.moveTo(left, top)
            ctx.lineTo(left, bottom)
            ctx.lineTo(right, bottom)
            ctx.stroke()

            ctx.fillStyle = "#cfe7fa"
            ctx.font = root.dayMode ? "12px sans-serif" : "12px Trebuchet MS"
            ctx.fillText("Subjective value", root.dayMode ? left : 10, root.dayMode ? top - 9 : top + 12)
            ctx.fillText(root.dayMode ? "Estimated time (minutes)" : "Time to complete (hours)", right - 138, height - 12)
            if (root.dayMode) {
                for (var tick of dayTicks) ctx.fillText(String(tick), root.toX(tick) - 9, height - 24)
            } else {
                ctx.fillText(root.minTimeHours.toFixed(2), left - 12, height - 24)
                ctx.fillText(root.maxTimeHours.toFixed(1), right - 20, height - 24)
            }
            ctx.fillText(root.minSubjectiveValue.toFixed(0), left - 34, bottom + 4)
            ctx.fillText(root.maxSubjectiveValue.toFixed(0), left - 34, top + 4)
        }
    }

    Repeater {
        model: root.dayMode ? root.dayPoints : root.tabModel

        delegate: Item {
            id: pointItem
            objectName: root.dayMode ? "dayPriorityPlotPoint_" + dayEntry.id : "priorityPlotPoint_" + index
            property var dayEntry: root.dayMode ? modelData : null
            property string pointName: root.dayMode ? dayEntry.name : model.name
            width: isTopPriority ? 24 : 14
            height: width
            visible: root.dayMode || model.includeInPriorityPlot !== false
            property bool isSelected: root.dayMode ? dayEntry.id === root.selectedDayActivityId : index === root.selectedTabIndex
            property int priorityRank: root.dayMode ? dayEntry.rank : root.tabModel ? (root.tabModel.priorityRanks[index] || 0) : 0
            property bool isTopPriority: priorityRank >= 1 && (root.dayMode || priorityRank <= 3)
            property real pointTime: root.dayMode ? dayEntry.minutes : (model.priorityTimeHours || 1.01)
            property real pointValue: root.dayMode ? dayEntry.value : (model.prioritySubjectiveValue || 0.0)
            function restorePosition() {
                x = Qt.binding(function() { return root.toX(pointTime) - width / 2 })
                y = Qt.binding(function() { return root.toY(pointValue) - height / 2 })
            }
            x: root.toX(pointTime) - width / 2
            y: root.toY(pointValue) - height / 2
            z: isSelected ? 4 : (isTopPriority ? 3 : 2)

            Rectangle {
                anchors.fill: parent
                radius: width / 2
                color: {
                    if (pointItem.isTopPriority)
                        return pointItem.isSelected ? "#ffe79a" : "#ffd166"
                    return pointItem.isSelected ? "#7cd7ff" : "#54c6ff"
                }
                border.color: pointItem.isSelected ? "#ffffff" : (pointItem.isTopPriority ? "#fff2bf" : "#d8f5ff")
                border.width: dragArea.drag.active || pointItem.isSelected ? 2 : 1
            }

            Text {
                anchors.centerIn: parent
                visible: pointItem.isTopPriority
                text: pointItem.priorityRank
                color: "#15202a"
                font.pixelSize: 13
                font.bold: true
            }

            Rectangle {
                id: pointLabel
                visible: dragArea.containsMouse || dragArea.drag.active || pointItem.isSelected
                readonly property bool belowPoint: root.dayMode && pointItem.y < height + 6
                x: {
                    var centered = (pointItem.width - width) / 2
                    return root.dayMode ? Math.max(4 - pointItem.x, Math.min(centered, root.width - pointItem.x - width - 4)) : centered
                }
                y: belowPoint ? pointItem.height + 6 : -height - 6
                width: Math.min(labelText.implicitWidth + 12, 180)
                height: labelText.implicitHeight + 6
                radius: 5
                color: "#183145"
                border.color: "#76bee8"
                border.width: 1
                z: 5

                Text {
                    id: labelText
                    anchors.fill: parent
                    anchors.leftMargin: 6
                    anchors.rightMargin: 6
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                    text: pointItem.pointName
                    color: "#e7f4ff"
                    font.pixelSize: 10
                    elide: Text.ElideRight
                }
            }

            MouseArea {
                id: dragArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.OpenHandCursor
                acceptedButtons: root.dayMode ? Qt.LeftButton : Qt.LeftButton | Qt.RightButton
                drag.target: pressedButtons === Qt.LeftButton ? pointItem : null
                drag.minimumX: root.leftPadding - pointItem.width / 2
                drag.maximumX: root.width - root.rightPadding - pointItem.width / 2
                drag.minimumY: root.topPadding - pointItem.height / 2
                drag.maximumY: root.height - root.bottomPadding - pointItem.height / 2
                onPressed: function(mouse) {
                    if (mouse.button === Qt.LeftButton) cursorShape = Qt.ClosedHandCursor
                    if (root.dayMode) root.dayPointClicked(pointItem.dayEntry.id)
                }
                onClicked: function(mouse) {
                    if (root.dayMode) return
                    if (mouse.button === Qt.RightButton) root.pointPlanRequested(index)
                    else root.pointClicked(index)
                }
                onDoubleClicked: function(mouse) { if (!root.dayMode && mouse.button === Qt.LeftButton) root.pointDoubleClicked(index) }
                onCanceled: {
                    cursorShape = Qt.OpenHandCursor
                    if (root.dayMode) pointItem.restorePosition()
                }
                onReleased: function(mouse) {
                    if (mouse.button !== Qt.LeftButton) return
                    cursorShape = Qt.OpenHandCursor
                    var centerX = pointItem.x + pointItem.width / 2
                    var centerY = pointItem.y + pointItem.height / 2
                    var newTime = root.fromX(centerX)
                    var newValue = root.fromY(centerY)
                    if (root.dayMode) {
                        var minutes = Math.round(newTime)
                        var value = Math.round(newValue * 10) / 10
                        var moved = Math.abs(centerX - root.toX(pointItem.pointTime)) > 0.5
                            || Math.abs(centerY - root.toY(pointItem.pointValue)) > 0.5
                        if (moved && (minutes !== pointItem.pointTime || value !== pointItem.pointValue))
                            root.dayPointMoved(pointItem.dayEntry.id, minutes, value)
                        pointItem.restorePosition()
                    } else if (root.tabModel && root.tabModel.setPriorityPoint)
                        root.tabModel.setPriorityPoint(index, newTime, newValue)
                    axisCanvas.requestPaint()
                }
            }

            ToolTip {
                visible: dragArea.containsMouse
                delay: 300
                text: {
                    if (root.dayMode)
                        return pointItem.pointName + "\nTime: " + pointItem.pointTime + " min"
                            + "\nValue: " + pointItem.pointValue.toFixed(1)
                            + "\nScore: " + pointItem.dayEntry.score.toFixed(2)
                    var score = model.priorityScore !== undefined ? model.priorityScore : 0.0
                    return model.name
                        + "\nTime: " + (model.priorityTimeHours || 0).toFixed(2) + "h"
                        + "\nValue: " + (model.prioritySubjectiveValue || 0).toFixed(2)
                        + "\nScore: " + score.toFixed(2)
                }
            }
        }
    }
}
