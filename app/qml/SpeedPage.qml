import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts

// 视频倍速批量转换页: 文件列表(支持拖放) / 参数 / 进度 / 日志
Page {
    id: page
    objectName: "speedPage"

    property bool running: false
    property string lastOutDir: ""
    readonly property int fileCount: fileModel.count

    // 常见视频封装格式, 拖放/添加时按扩展名粗筛; 不在表内的靠日志提示
    readonly property var videoExts: [
        "mp4", "mov", "mkv", "avi", "webm", "m4v", "ts", "mts", "m2ts",
        "mpg", "mpeg", "3gp", "flv", "wmv", "vob", "rmvb", "insv", "lrv"
    ]

    function log(line) {
        logArea.append("[" + new Date().toLocaleTimeString() + "] " + line)
    }

    // 批量添加本地路径, 返回新增数量; 重复/非视频文件跳过并写日志
    function addPaths(paths) {
        var added = 0
        for (var i = 0; i < paths.length; i++) {
            var p = paths[i]
            if (!p)
                continue
            var dup = false
            for (var j = 0; j < fileModel.count; j++) {
                if (fileModel.get(j).path === p) { dup = true; break }
            }
            if (dup) {
                log("重复, 跳过: " + p)
                continue
            }
            var ext = p.split(".").pop().toLowerCase()
            if (videoExts.indexOf(ext) < 0) {
                log("非视频文件, 跳过: " + p)
                continue
            }
            fileModel.append({path: p, name: p.split(/[\\/]/).pop(),
                              state: "等待", pct: 0})
            added++
        }
        return added
    }

    // FileDialog / 拖放进来的都是 file:/// URL 列表, 统一转本地路径
    function addUrls(urls) {
        var paths = []
        for (var i = 0; i < urls.length; i++) {
            var p = bridge.urlToPath(urls[i].toString())
            paths.push(p ? p : urls[i].toString())
        }
        return addPaths(paths)
    }

    ListModel { id: fileModel }   // {path, name, state, pct}

    FileDialog {
        id: addDlg
        title: "选择视频"
        fileMode: FileDialog.OpenFiles
        nameFilters: [
            "视频文件 (*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.ts *.mts *.m2ts *.mpg *.mpeg *.3gp *.flv *.wmv *.vob *.rmvb *.insv *.lrv)",
            "所有文件 (*)"
        ]
        onAccepted: {
            try {
                page.addUrls(addDlg.selectedFiles)
            } catch (e) {
                page.log("添加视频失败: " + e)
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
                            text: "点击「添加视频…」，或直接把视频文件拖到这里"
                            color: "#888888"
                        }
                    }

                    // 拖放区: 覆盖整个列表, 只响应拖放不拦截鼠标
                    DropArea {
                        id: dropArea
                        anchors.fill: parent
                        enabled: !page.running

                        onDropped: function(drop) {
                            if (drop.hasUrls) {
                                page.addUrls(drop.urls)
                                drop.acceptProposedAction()
                            }
                        }

                        Rectangle {
                            anchors.fill: parent
                            visible: dropArea.containsDrag
                            color: "#332e7d32"
                            border.color: "#2e7d32"
                            border.width: 2

                            Label {
                                anchors.centerIn: parent
                                text: "松开以添加视频"
                                color: "#2e7d32"
                                font.pixelSize: 14
                            }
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
                Label { text: "编码器" }
                ComboBox {
                    id: encCombo
                    Layout.fillWidth: true
                    model: (function(){
                        try {
                            if (bridge.speedEncoderAvailable())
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
                        // ComboBox 索引 → encoder 值: 0=auto, 1=gpu, 2=cpu (无 GPU 时只有 2 项)
                        var encMap = bridge.speedEncoderAvailable()
                            ? ["auto", "gpu", "cpu"] : ["auto", "cpu"]
                        // batchCombo: 0=auto, 1-4 = 1-4 路
                        var batch = batchCombo.currentIndex
                        bridge.startSpeedConvert(files, ({
                            speed: speedField.text,
                            fps: fpsSpin.value,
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
                    onClicked: {
                        console.log("[SpeedPage] cancel clicked, calling bridge.cancelSpeedConvert()")
                        bridge.cancelSpeedConvert()
                    }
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
