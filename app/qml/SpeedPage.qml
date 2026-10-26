import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts

// 视频倍速批量转换页: 文件列表 / 参数 / 进度 / 日志
Page {
    id: page

    property bool running: false
    property string lastOutDir: ""

    function log(line) {
        logArea.append("[" + new Date().toLocaleTimeString() + "] " + line)
    }

    ListModel { id: fileModel }   // {path, name, state, pct}

    FileDialog {
        id: addDlg
        title: "选择视频"
        fileMode: FileDialog.OpenFiles
        nameFilters: ["视频文件 (*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.ts *.MTS)", "所有文件 (*)"]
        onAccepted: {
            for (var i = 0; i < selectedFiles.length; i++) {
                var p = bridge.urlToPath(selectedFiles[i].toString())
                var dup = false
                for (var j = 0; j < fileModel.count; j++) {
                    if (fileModel.get(j).path === p) { dup = true; break }
                }
                if (!dup)
                    fileModel.append({path: p, name: p.split(/[\\/]/).pop(),
                                      state: "等待", pct: 0})
            }
        }
    }
    FolderDialog {
        id: outDirDlg
        title: "选择输出目录"
        onAccepted: outDirField.text = bridge.urlToPath(selectedFolder.toString())
    }

    Connections {
        target: bridge

        function onSpeedLog(line) { page.log(line) }
        function onSpeedFileState(i, s) {
            if (i >= 0 && i < fileModel.count) fileModel.setProperty(i, "state", s)
        }
        function onSpeedFileProgress(i, p) {
            if (i >= 0 && i < fileModel.count) fileModel.setProperty(i, "pct", p)
        }
        function onSpeedOverall(p) {
            overallBar.value = p / 100.0
            pctLabel.text = p + "%"
        }
        function onSpeedFinished(ok, message, outputs) {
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
                    Button {
                        text: "添加视频…"
                        enabled: !page.running
                        onClicked: addDlg.open()
                    }
                    Button {
                        text: "移除选中"
                        enabled: !page.running && list.currentIndex >= 0
                        onClicked: fileModel.remove(list.currentIndex)
                    }
                    Button {
                        text: "清空"
                        enabled: !page.running && fileModel.count > 0
                        onClicked: fileModel.clear()
                    }
                    Label {
                        text: fileModel.count + " 个视频"
                        color: "#666666"
                        font.pixelSize: 12
                    }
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

                                Label {
                                    Layout.fillWidth: true
                                    text: name
                                    elide: Label.ElideMiddle
                                }
                                ProgressBar {
                                    Layout.preferredWidth: 140
                                    from: 0; to: 100
                                    value: pct
                                }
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
                            text: "点击「添加视频…」选择要转换的视频（可多选）"
                            color: "#888888"
                        }
                    }
                }
            }
        }

        // ---------------- 转换参数 ----------------
        GroupBox {
            title: "转换参数"
            Layout.fillWidth: true

            GridLayout {
                anchors.fill: parent
                columns: 6
                rowSpacing: 6
                columnSpacing: 8

                Label { text: "倍速" }
                TextField {
                    id: speedField
                    Layout.preferredWidth: 70
                    text: "2"
                    validator: DoubleValidator { bottom: 0.1; top: 20 }
                }
                Label { text: "目标帧率" }
                SpinBox {
                    id: fpsSpin
                    from: 1; to: 240; value: 60
                    editable: true
                }
                CheckBox {
                    id: keepChk
                    Layout.columnSpan: 2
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
            title: "批量转换"
            Layout.fillWidth: true

            RowLayout {
                anchors.fill: parent
                spacing: 8

                Button {
                    text: "开始转换"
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
                        bridge.startSpeedConvert(files, ({
                            speed: speedField.text,
                            fps: fpsSpin.value,
                            keepOriginal: keepChk.checked,
                            outDir: outDirField.text
                        }))
                    }
                }
                Button {
                    text: "取消"
                    enabled: page.running
                    onClicked: bridge.cancelSpeedConvert()
                }
                ProgressBar {
                    id: overallBar
                    Layout.fillWidth: true
                    from: 0
                    to: 1
                }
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
