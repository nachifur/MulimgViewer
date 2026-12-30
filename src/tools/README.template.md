<p align="center"><img src="../src/mulimgviewer/mulimgviewer.png" width="96" height="96" alt="MulimgViewer"></p>

# MulimgViewer · {{version}}

<!-- manual-links -->

[English](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/en/) · [简体中文](https://mulimgviewer.readthedocs.io/zh-cn/latest/) · [हिन्दी](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/hi/) · [Español](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/es/) · [العربية](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/ar/) · [Français](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/fr/) · [বাংলা](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/bn/) · [Português](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/pt/) · [Bahasa Indonesia](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/id/) · [اردو](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/ur/) · [Русский](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/ru/) · [Deutsch](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/de/) · [日本語](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/ja/) · [Naijá](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/pcm/) · [مصرى](https://mulimgviewer.readthedocs.io/zh-cn/latest/i18n/arz/)

<!-- /manual-links -->

[离线手册 / Offline manual](https://github.com/nachifur/MulimgViewer/releases/download/v{{version}}/MulimgViewer-manual-v{{version}}.zip)

**MulimgViewer 是一款多图像与视频查看器，支持并排对比、同步播放、细节查看和图像拼接。**

MulimgViewer is a viewer for multiple images and videos, supporting side-by-side comparison, synchronized playback, detail inspection, and image stitching.

**[双重授权 / Dual licensing](../LICENSE.md)** · [GPLv3](../LICENSES/GPL-3.0.txt) · [商业许可（另签协议）/ Separate commercial license](../docs/agreements/commercial-licensing.md)

![两路视频同步播放，右侧显示布局参数](../docs/media/parallel-playback.gif)

## v4 预览版下载

在 [GitHub Releases](https://github.com/nachifur/MulimgViewer/releases/tag/v{{version}}) 下载 `{{version}}`。Windows 可选免安装 ZIP 或 Setup 安装器：`MulimgViewer.exe` 打开桌面版，`MulimgViewer-Web.exe` 打开网页版，均无需另装 Python。网页版优先使用已有的 Edge/Chrome 独立窗口。若发布页未提供你的平台的安装包，请按[源码安装步骤](../docs/resources/install.md)操作。预览版仅在 GitHub 发布。

## 用两段视频开始

把 [Cat.mp4](../docs/media/example-videos/Cat.mp4) 和 [Sunset.mp4](../docs/media/example-videos/Sunset.mp4) 放进同一文件夹。勾选 **Video mode**，选择 **Parallel auto** 并打开该文件夹。将 **Page** 设为 `1,2`，**Per source** 设为 `1,1`。按 **Ctrl+R** 应用设置，点击 **▶** 播放，按 **Esc** 暂停。下面沿用录屏里的英文控件名；如需中文界面，可在 **Language** 菜单中切换。

## 七个对比案例

### 1. 并排查看每路视频的连续三帧

勾选 **Multiple frames per source**，将 **Per source** 设为 `1,3` 后刷新。横向看同一视频的运动变化，也可以对照不同视频中同一位置的帧。

![每路视频并排显示连续三帧](../docs/media/walkthrough-frames.gif)

### 2. 在多张图上同步放大同一处细节

勾选 **Magnifier**，在一张图上框选感兴趣的区域，即可对比各来源的对应局部。再画一个框，就能同时检查第二处细节。

![一次框选，对照多个来源的相同区域](../docs/media/walkthrough-magnifier.gif)

### 3. 从画面追溯到源文件

打开索引表，定位主窗口中选中的图像，查看其来源路径和图像或视频帧路径。双击表中某一行，主窗口会跳到对应页面。

![在主窗口与索引表之间双向定位](../docs/media/walkthrough-index.gif)

### 4. 点击一个位置，成组挑出对应样本

用并行模式打开[两组示例图像](../docs/media/example-images)。勾选 **Multiple frames per source**，将 **Per source** 设为 `1,3` 后刷新。点击第二张，在保存设置中选择 **Selected images** 并指定输出目录，然后按 **Ctrl+S**。两个来源中该位置的图像会分别保存。

![从每组三张图中选中第二张并跨来源保存](../docs/media/walkthrough-parallel-picks.gif)

### 5. 对照原图与自定义算法结果

在 **Custom Functions** 选择 **Gaussian Blur**，勾选 **Selected** 和 **Show original panel**，将 **Algorithms** 设为 `1,2` 后刷新。要导出这张对比图，选择 **Stitch** 并指定输出目录，再按 **Ctrl+S**。

![对比原图与高斯模糊结果](../docs/media/walkthrough-algorithm.gif)

### 6. 用五层网格把多维数据排在一页上

每层网格都可独立设置行列数。录屏中 **Algorithms** 为 `2,1`、**Page** 为 `1,2`、**Per source** 为 `1,2`、**Image unit** 为 `3,1`、**Magnifiers** 为 `1,2`。两个算法面板各展示两个来源，每个来源取连续两帧，每帧再对照两处局部。一页就能看到 8 幅全图和 16 个局部，翻页后仍可按相同位置做对比。

![逐层设置算法、页面、来源、图像单元和放大框网格](../docs/media/walkthrough-grid.gif)

### 7. 在十张超 4K 图像上做 1:1 像素对比

画一个框，隐藏 **Image**，保留 **Magnifier** 和 **Title**，将显示比例和放大比例都设为 `1,1`。示例只显示十张 4608 × 2592 图像中同一块 160 × 160 像素区域。打开[无损 PNG 对比图](../docs/media/sr-detail-native.png)，按 100% 查看插值算法在边缘处留下的差异。

![从十张完整图像切换到原始分辨率局部对比](../docs/media/walkthrough-sr-detail.gif)

## 许可与服务 / Licensing and services

公开版采用 [GPLv3](../LICENSES/GPL-3.0.txt)，允许商业使用和合规分发，无需另购许可。
如需闭源分发衍生作品，可[咨询商业授权](../docs/agreements/commercial-licensing.md)。仅对权利已核实的版本和组件另签书面协议。
购买技术服务不会改变软件许可。如明确选择[持续授权](CLA.md)，后续本人有权许可的原创 PR 和提交无需重复签署。首次签署或自愿补签历史贡献，请阅读[签署指南](CONTRIBUTING.md)。

The public release is available under [GPLv3](../LICENSES/GPL-3.0.txt), including for commercial use and compliant distribution.
For proprietary distribution of derivatives, [ask about a separate commercial license](../docs/agreements/commercial-licensing.md).
Only versions and components with verified rights are eligible under a separate written agreement.
Paid support does not change the license. If you opt into the [continuing license](CLA.md), later eligible PRs and commits need no repeat signature. See the [signing guide](CONTRIBUTING.md) for first-time signatures and voluntary grants for past work.

## 交流与引用

QQ 交流群 **945669929**。报告问题或提出功能建议，请前往 [GitHub Issues](https://github.com/nachifur/MulimgViewer/issues)。

<img width="420" alt="MulimgViewer QQ 交流群二维码（群号 945669929）" src="../docs/media/qq-community.jpg">

```bib
@software{MulimgViewer,
  author  = {Liu, Jiawei},
  title   = {{MulimgViewer: A multi-image viewer for image comparison and image stitching}},
  url     = {https://github.com/nachifur/MulimgViewer}
}
```

[引用信息](../CITATION.cff) · [双重授权 / Dual licensing](../LICENSE.md) · [更新记录](../docs/misc/changelog.md) · [下载软件](https://github.com/nachifur/MulimgViewer/releases)
