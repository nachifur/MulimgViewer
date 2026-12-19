# 下载与安装

## 下载适合当前系统的桌面包

[打开 GitHub Releases 下载软件](https://github.com/nachifur/MulimgViewer/releases)。

在发布页打开对应版本的 **Assets**。Windows 选 Windows 包，macOS 注意区分 Apple 芯片与 Intel，Linux 选择与处理器架构一致的包。如果该版本只提供 **Source code**，请使用下方的源码安装步骤。

## 解压并启动

完整解压软件包。Windows 双击 `MulimgViewer.exe` 打开桌面版，或 `MulimgViewer-Web.exe` 打开网页版；也可运行 Setup 安装器，在开始菜单选择入口。Linux 运行 `./MulimgViewer` 或 `./MulimgViewer-Web`。macOS 打开 `MulimgViewer.app` 或 `MulimgViewer-Web.command`。移动软件时保留整个目录。

离线包自带 Python、wxPython、FFmpeg 和 FFprobe，无需另装 Python。启动日志和配置保存在用户目录的 `.mulimgviewer/` 中。自检命令为 `MulimgViewer.exe --self-check`（Windows）、`./MulimgViewer --self-check`（Linux）或 `./MulimgViewer.app/Contents/MacOS/MulimgViewer --self-check`（macOS）。

对于 `.tar.xz` 包，在空目录中执行 `tar -xf 软件包路径` 即可解压。

遇到 Windows 安装错误时，请参阅[常见报错与解决办法](troubleshooting.md)。

## 在命令行查看网页版地址

**Windows（PowerShell）**。在安装目录或免安装包的解压目录运行第一条命令。浏览器窗口打开后，在同一个终端运行第二条命令，显示本次启动的地址。

```powershell
Start-Process .\MulimgViewer-Web.exe
```

```powershell
Get-Content "$env:USERPROFILE\.mulimgviewer\application.log" |
    Select-String 'MulimgViewer Web:' | Select-Object -Last 1
```

**Linux**。在解压目录运行以下命令，地址会直接显示在终端。

```sh
./MulimgViewer-Web
```

**macOS**。在终端进入解压目录后运行以下命令。若终端没有显示地址，可用第二条命令查启动日志。

```sh
./MulimgViewer-Web.command
```

```sh
grep 'MulimgViewer Web:' ~/.mulimgviewer/application.log | tail -n 1
```

从源码运行时，三种系统均可执行 `python MulimgViewer.py --web`，地址会打印到终端。地址以 `http://127.0.0.1:` 开头，只能从本机访问，端口以本次启动的输出为准。

## 运行当前源码版

以下命令适用于 Windows、Linux 和 macOS。先安装 Git 和 Conda，在终端（Windows 可用 Anaconda Prompt）执行：

```sh
git clone https://github.com/nachifur/MulimgViewer.git
cd MulimgViewer
conda env create -f src/tools/packaging/environment.yml
conda activate mulimgviewer
python src/tools/check_video_tools.py
python MulimgViewer.py
```

已有仓库时，从项目根目录的第三条命令开始；已有可用环境时，从激活环境开始。`src/tools/packaging/environment.yml` 指定 Python 3.11，由 conda-forge 安装 wxPython、FFmpeg 和 PyAV。以后启动只需激活同一环境，在仓库根目录执行最后一条命令。

### 本机浏览器视图

```sh
python MulimgViewer.py --web
```

先在工具栏选择输入模式，再点击文件夹按钮浏览本机文件或目录。Parallel manual 可按显示顺序添加多个来源。Refresh 应用设置；启用放大镜后拖动画框；Save 导出。在终端按 Ctrl+C 结束服务。

启动后优先使用已安装的 Chrome、Edge 或 Chromium 打开独立窗口。无法打开独立窗口时，改用默认浏览器。终端会显示 `127.0.0.1` 开头的本机地址。文件和输出目录均在运行 MulimgViewer 的电脑上。关闭应用窗口或在终端按 `Ctrl+C` 可退出。

## 验证安装

| 检查 | 怎么做 | 应该看到什么 |
| --- | --- | --- |
| 图形界面 | 启动程序，选择 Sequential，打开 `src/tests/assets/images/source_001` | 能显示图像并翻页 |
| 视频工具 | 运行 `python src/tools/check_video_tools.py` | 列出当前解释器、FFmpeg 和 FFprobe 的路径，两个程序均可执行 |
| 多视频播放 | 按[双视频示例](usage.md)打开 Cat 和 Sunset，翻到下一页 | 两个标题仍在各自画面下，两路视频同时前进 |

![双视频自检的预期画面：左侧 Cat，右侧 Sunset，右栏已开启 Video mode](../media/input-window.png)

- **找不到 FFmpeg 或 FFprobe**。激活 `mulimgviewer` 环境，运行 `conda install -c conda-forge ffmpeg`，再运行 `python src/tools/check_video_tools.py`。在 IDE 中使用检测脚本显示的 Python 解释器。若使用自行安装的工具，用环境变量 `FFMPEG_BINARY` 和 `FFPROBE_BINARY` 分别指定两个可执行文件的完整路径。
- **Linux 安装 wxPython 时提示缺少 GTK**。按上文使用仓库提供的 Conda 环境安装。若安装成功后启动仍报错，先核对当前 Python 解释器，再按报错排查缺少的 GTK 库。
- **macOS 从源码启动桌面版时提示需要框架启动器**。在当前 Conda 环境中运行 `conda install -c conda-forge python.app`，然后从仓库根目录执行 `pythonw MulimgViewer.py`。
