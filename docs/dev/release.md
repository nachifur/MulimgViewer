# 新版本构建与发布

## v4 预览版

`4.0.0b1` 表示第一个 Beta 测试版，显示名称为「v4 预览版 1」。本次只发布 GitHub 预发布，不上传 PyPI 或 AUR，也不替代最新稳定版。

同一个包提供桌面和网页两个入口，共用后端与运行库。Windows 提供免安装 ZIP 和当前用户安装器；Linux 提供 tar.gz；macOS 提供包含 .app 的 tar.gz，区分 Intel 与 Apple Silicon。各平台分别构建。网页版使用已安装的浏览器。

## 准备版本内容

修改 `src/mulimgviewer/release_version.py` 中的版本号，在 `CHANGELOG.md` 的「未发布」下填写变化，再执行：

```sh
python tools/release.py --prepare
python tools/release.py --full
```

完整检查包括版本、15 种语言的手册、回归测试、wheel 和源码包。Linux 无显示器时用 `xvfb-run -a`。可通过 `SPHINX_PYTHON` 指定独立的文档环境。报告中的跳过、失败和未执行项目必须先处理。

## 构建并验收

### 构建桌面离线包

**一次构建多个平台。** 在 GitHub 仓库进入 **Actions → Desktop packages → Run workflow**，选择分支并运行。矩阵分别在 Windows x64、Linux x64/ARM64、macOS Intel/Apple Silicon 上构建。每项通过解压自检后才上传自己的 artifact；在运行详情页下载，解开 GitHub 外层 ZIP 即可取得实际软件包。此操作只生成候选包，发布版本时再选择附件。

**本机打包。** 在目标系统的 Git 工作副本根目录运行以下命令。Linux 需要图形桌面；无显示器时安装 Xvfb 和 xauth，并将最后一行换成 `xvfb-run -a python tools/package_desktop.py --compact`。构建时需要联网获取依赖，并预留运行环境、压缩包和解压副本的空间。

```sh
conda create -y -n mulimg-builder -c conda-forge python=3.11
conda activate mulimg-builder
python tools/package_desktop.py --compact
```

三个平台都在 `dist/desktop/` 生成带有系统和架构名称的 `.tar.xz`。省略 `--compact` 时，Windows 使用 ZIP，Linux 和 macOS 使用 tar.gz。解压后按[下载与安装](../resources/install.md)启动。macOS 产物未经签名和公证，Linux 需要兼容的系统库和图形会话。

**构建与验收。** 脚本按照 `environment.yml` 创建临时 Conda 环境，禁用个人默认加装包，并在临时环境中安装 PyInstaller。PyInstaller 以目录模式收集依赖，脚本显式加入 FFmpeg、FFprobe、内置算法和资源，解压自检通过后才输出归档。

新增内置算法时，请将源文件和资源加入 Git。动态导入的算法依赖需加入构建环境并确认 PyInstaller 已收集。发布前请在干净的目标机器上打开两段视频、运行实际算法、导出并重新打开结果。

紧凑压缩保留相同的运行文件，以更多构建时间和临时磁盘空间换取更小的下载体积。

比较打包器时，在 **Actions → Compare desktop packages** 对同一提交运行对照。每个原生平台分别生成 Conda 与 PyInstaller 目录版的 `.tar.xz`，用解压后的程序检查窗口、视频、内置算法和导出。任务摘要记录通过验证的下载字节数。请在相同系统及处理器架构下比较，并用实际要分发的自定义算法再试一次。

### Windows 安装器

安装 [Inno Setup](https://jrsoftware.org/isdl.php) 后，在项目根目录的 PowerShell 中运行。将 `ISCC` 路径替换为实际安装位置。此命令同时生成 ZIP 和安装器，无需先单独打包 ZIP。安装器自动验收需使用尚未安装 MulimgViewer Preview 的账户。

```powershell
conda activate mulimg-builder
$env:ISCC = 'C:\Program Files\Inno Setup 7\ISCC.exe'
if (!(Test-Path $env:ISCC)) { throw 'Set ISCC to your installed compiler path' }
python tools/package_desktop.py --installer
```

构建需要 Conda 和网络；Windows 安装器还需要 Inno Setup。产物位于 `dist/desktop/`。先解压自检桌面窗口、网页服务、视频解码和导出，再生成安装器。包内的 `build-info.json` 记录实际依赖，`licenses/` 保存第三方许可文本。安装器不删除个人配置和导出文件。

提交前，在目标系统检查安装、两端启动、多视频播放、保存、退出和卸载；不要用源码环境的通过结果代替安装包验收。未签名的 Windows/macOS 包可能出现系统提示；正式分发前应确认签名条件。

安装时遇到 DLL 写入失败或“拒绝访问”，参见[Windows 安装故障处理](../resources/install.md#windows-安装时提示拒绝访问)。安全软件拦截尚未确认时，不应把关闭杀毒软件作为安装前提，也不要删除必需运行库来绕过错误。

## 创建 GitHub 预发布

确认源码、文档和产物对应同一提交，再创建并推送标签：

```sh
git rev-parse HEAD
python tools/release.py --print-tag
# After reviewing the release commit:
git tag -a v4.0.0b1 -m "MulimgViewer v4 Preview 1"
git push origin refs/tags/v4.0.0b1
```

标签触发各平台打包、严格回归和多语言手册构建，全部成功后创建 GitHub 预发布草稿，附上程序、Python 包、离线手册和 `SHA256SUMS.txt`。维护者检查附件后手动发布草稿。本预览版流程跳过 PyPI 和 AUR；正式版流程仍使用原有发布凭据。

不要在验收前推送标签。独立运行 **Actions → Desktop packages** 只生成构建产物，不发布版本。多语言维护方法见[维护多语言版本](localization.md)。
