import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts

// 视频分辨率缩小页: 文件列表 / 目标分辨率 / 编码器 / 进度 / 日志
Page {
    id: page
    objectName: "resizePage"

    property bool running: false
    property string lastOutDir: ""
    readonly property int fileCount: fileModel.count

    readonly property var videoExts: [
        "mp4", "mov", "mkv", "avi", "webm", "m4v", "ts", "mts", "m2ts",
        "mpg", "mpeg", "3gp", "flv", "wmv", "vob", "rmvb", "insv", "lrv"
    ]

    function log(line) {
        logArea.append("[" + new Date().toLocaleTimeString() + "] " + line)
    }

    function addPaths(paths) {
        var added = 0
        for (var i = 0; i < paths.length; i++) {
            var p = paths[i]
            if (!p) continue
            var dup = false
            for (var j = 0; j < fileModel.count; j++) {
                if (fileModel.get(j).path === p) { dup = true; break }
            }
            if (dup) { log("重复, 跳过: " + p); continue }
            var ext = p.split(".").pop().toLowerCase()
            if (videoExts.indexOf(ext) < 0) { log("非视频文件, 跳过: " + p); continue }
            fileModel.append({path: p, name: p.split(/[\\/]/).pop(),
                              state: "等待", pct: 0})
            added++
        }
        return added
    }

    function addUrls(urls) {
        var paths = []
        for (var i = 0; i < urls.length; i++) {
            var p = bridge.urlToPath(urls[i].toString())
            paths.push(p ? p : urls[i].toString())
        }
        return addPaths(paths)
    }

    ListModel { id: fileModel }

    FileDialog {
        id: addDlg
        title: "选择视频"
        fileMode: FileDialog.OpenFiles
        nameFilters: [
            "视频文件 (*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.ts *.mts *.m2ts *.mpg *.mpeg *.3gp *.flv *.wmv *.vob *.rmvb *.insv *.lrv)",
            "所有文件 (*)"
        ]
        onAccepted: { try { page.addUrls(addDlg.selectedFiles) } catch (e) { page.log("添加视频失败: " + e) } }
    }
    FolderDialog {
        id: outDirDlg
        title: "选择输出目录"
        onAccepted: outDirField.text = bridge.urlToPath(selectedFolder.toString())
    }

    Connections {
        target: bridge
        function onResizeLog(line) { page.log(line) }
        function onResizeFileState(i, s) {
            if (i >= 0 && i < fileModel.count) fileModel.setProperty(i, "state", s)
        }
        function onResizeFileProgress(i, p) {
            if (i >= 0 && i < fileModel.count) fileModel.setProperty(i, "pct", p)
        }
        function onResizeOverall(p) {
            overallBar.value = p / 100.0
            pctLabel.text = p + "%"
        }
        function onResizeFinished(ok, message, outputs) {
            page.running = false
            page.log(message)
            if (outputs.length > 0) {
                page.lastOutDir = bridge.dirOf(outputs[0])
                for (var i = 0; i < outputs.length; i++)
                    page.log("完成: " + outputs[i])
            }
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 12
        spacing: 8

        // ---------------- 视频列表 ----------------
        GroupBox {
            title: "视频列表"
            Layout.fillWidth: true
            Layout.fillHeight: true

            ColumnLayout {
                anchors.fill: parent
                spacing: 6

                RowLayout {
                    Layout.fillWidth: true
                    Button { text: "添加视频…"; enabled: !page.running; onClicked: addDlg.open() }
                    Button { text: "移除选中"; enabled: !page.running && list.currentIndex >= 0;
                             onClicked: fileModel.remove(list.currentIndex) }
                    Button { text: "清空"; enabled: !page.running && fileModel.count > 0;
                             onClicked: fileModel.clear() }
                    Label { text: fileModel.count + " 个视频"; color: "#666666"; font.pixelSize: 12 }
                    Item { Layout.fillWidth: true }
                }

                Frame {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    padding: 0

                    ListView {
                        id: list
                        anchors.fill: parent
                        clip: true
                        model: fileModel

                        delegate: ItemDelegate {
                            width: ListView.view.width
                            highlighted: ListView.isCurrentItem
                            onClicked: list.currentIndex = index
                            contentItem: RowLayout {
                                spacing: 8
                                Label { Layout.fillWidth: true; text: name; elide: Label.ElideMiddle }
                                ProgressBar { Layout.preferredWidth: 140; from: 0; to: 100; value: pct }
                                Label {
                                    Layout.preferredWidth: 52
                                    horizontalAlignment: Text.AlignRight
                                    text: state
                                    color: state === "失败" ? "#c62828"
                                         : state === "完成" ? "#2e7d32" : "#666666"
                                    font.pixelSize: 12
                                }
                            }
                        }

                        Label {
                            anchors.centerIn: parent
                            visible: fileModel.count === 0
                            text: "点击「添加视频…」，或直接把视频文件拖到这里"
                            color: "#888888"
                        }
                    }

                    DropArea {
                        id: dropArea
                        anchors.fill: parent
                        enabled: !page.running
                        onDropped: function(drop) {
                            if (drop.hasUrls) { page.addUrls(drop.urls); drop.acceptProposedAction() }
                        }
                        Rectangle {
                            anchors.fill: parent
                            visible: dropArea.containsDrag
                            color: "#332e7d32"; border.color: "#2e7d32"; border.width: 2
                            Label {
                                anchors.centerIn: parent; text: "松开以添加视频"
                                color: "#2e7d32"; font.pixelSize: 14
                            }
                        }
                    }
                }
            }
        }

        // ---------------- 转换参数 ----------------
        GroupBox {
            title: "缩小参数"
            Layout.fillWidth: true

            GridLayout {
                anchors.fill: parent
                columns: 6
                rowSpacing: 6
                columnSpacing: 8

                Label { text: "目标分辨率" }
                ComboBox {
                    id: presetCombo
                    Layout.preferredWidth: 120
                    model: ["1080p (全高清)", "720p (高清)", "480p (标清)", "自定义"]
                    currentIndex: 0
                    onCurrentIndexChanged: {
                        var isCustom = currentIndex === 3
                        customW.enabled = isCustom
                        customH.enabled = isCustom
                        // 启用/禁用状态刷新
                    }
                }
                Label { text: "自定义宽" }
                SpinBox {
                    id: customW; from: 0; to: 7680; value: 1920; editable: true
                    enabled: presetCombo.currentIndex === 3
                    Layout.preferredWidth: 90
                    // 只给宽时按比例缩放高度; 宽为 0 表示不指定
                }
                Label { text: "自定义高" }
                SpinBox {
                    id: customH; from: 0; to: 4320; value: 1080; editable: true
                    enabled: presetCombo.currentIndex === 3
                    Layout.preferredWidth: 90
                }
                Label { text: "编码器" }
                ComboBox {
                    id: encCombo
                    Layout.fillWidth: true
                    model: (function(){
                        try {
                            if (bridge.resizeEncoderAvailable())
                                return ["自动 (GPU优先)", "NVENC GPU 编码", "CPU libx264"]
                        } catch (e) {}
                        return ["自动 (CPU)", "CPU libx264"]
                    })()
                    currentIndex: 0
                }
                Label { text: "并行" }
                ComboBox {
                    id: batchCombo
                    Layout.preferredWidth: 130
                    model: ["自动", "1 路", "2 路", "3 路", "4 路"]
                    currentIndex: 0
                }

                CheckBox {
                    id: keepChk
                    Layout.columnSpan: 6
                    text: "保留原视频"
                    checked: true
                }

                Label { text: "输出目录" }
                TextField {
                    id: outDirField
                    Layout.columnSpan: 4
                    Layout.fillWidth: true
                    placeholderText: "留空 = 源文件所在目录"
                }
                Button { text: "浏览…"; onClicked: outDirDlg.open() }
            }
        }

        // ---------------- 批量转换 ----------------
        GroupBox {
            title: "批量缩小"
            Layout.fillWidth: true

            RowLayout {
                anchors.fill: parent
                spacing: 8

                Button {
                    text: "开始缩小"
                    highlighted: true
                    enabled: fileModel.count > 0 && !page.running
                    onClicked: {
                        var files = []
                        for (var i = 0; i < fileModel.count; i++) {
                            fileModel.setProperty(i, "state", "等待")
                            fileModel.setProperty(i, "pct", 0)
                            files.push(fileModel.get(i).path)
                        }
                        page.running = true
                        overallBar.value = 0
                        pctLabel.text = "0%"

                        var presetMap = ["1080p", "720p", "480p", "custom"]
                        var preset = presetMap[presetCombo.currentIndex] || "1080p"

                        var encMap = bridge.resizeEncoderAvailable()
                            ? ["auto", "gpu", "cpu"] : ["auto", "cpu"]

                        var batch = batchCombo.currentIndex

                        bridge.startResizeConvert(files, ({
                            preset: preset,
                            customW: customW.value,
                            customH: customH.value,
                            encoder: encMap[encCombo.currentIndex] || "auto",
                            batchSize: batch,
                            keepOriginal: keepChk.checked,
                            outDir: outDirField.text
                        }))
                    }
                }
                Button {
                    text: "取消"
                    enabled: page.running
                    onClicked: bridge.cancelResizeConvert()
                }
                ProgressBar { id: overallBar; Layout.fillWidth: true; from: 0; to: 1 }
                Label { id: pctLabel; text: "" }
                Button {
                    text: "打开输出目录"
                    enabled: page.lastOutDir !== ""
                    onClicked: bridge.openFolder(page.lastOutDir)
                }
            }
        }

        // ---------------- 日志 ----------------
        GroupBox {
            title: "日志"
            Layout.fillWidth: true
            Layout.preferredHeight: 140

            ScrollView {
                anchors.fill: parent
                TextArea {
                    id: logArea
                    readOnly: true
                    font.family: "Consolas"
                    font.pixelSize: 12
                    wrapMode: TextEdit.Wrap
                }
            }
        }
    }
}
