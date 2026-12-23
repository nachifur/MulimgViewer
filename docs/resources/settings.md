# 右侧设置栏

从工具栏选择输入模式，点击文件夹图标打开来源。右侧分组可点击标题展开；用 **Expand all / Collapse all** 展开或收起全部。设置较多时可滚动右栏，或拖动与图像区之间的分隔条。下面的截图均为运行中的完整主窗口。

拖动分隔条调整右栏，双击恢复自动宽度。也可从主窗口按 `Alt+Shift+←/→` 加宽或缩窄，按 `Alt+Shift+Home` 恢复自动宽度。已有的自定义快捷键优先。右栏宽度和设置组的展开状态会自动保存。

先设置同一组相关参数，再按 **Ctrl+R** 一次应用布局、算法和缓存编辑。**Power mode** 切换运行预算；工具栏保存按钮使用点击时的导出设置。截图均已勾选 **Layout & Display → Fit window to image** 和 **Title**，并启用 **Titles → Auto title**；刷新后窗口会按画布调整。要跟做示例，先打开[使用指南](usage.md)中对应的输入目录。

<a name="readme-input-playback"></a>

## Input & Playback｜来源顺序和播放节奏

![双视频并排，右栏展开 Input & Playback](../media/input-window.png)

| 控件 | 设置方法 |
| --- | --- |
| Video mode | 打开视频前勾选，浏览图像前取消。再从工具栏选择输入模式并打开来源。 |
| Interval (s) | 手动输入希望的最短翻页间隔，例如 `1.0` 表示至少停留一秒。供给不足时，实际间隔可以更长。 |
| Skip frames | 两个采样帧之间跳过的视频帧数。填 `0` 逐帧查看；填 `1` 每隔一帧取一帧。 |
| Multiple frames per source | 并行来源各自连续显示多项。要同时查看每路的三个位置，在 Layout & Display 将 **Per source** 设为 `1,3`。 |
| Play sources sequentially | 按来源依次浏览，例如先看完视频 A 再进入 B。这两个复选框互斥；要让两路视频始终并排、每路一帧，两项都取消。 |

## Performance & Cache｜速度、内存和画质

![双视频的性能模式与缓存设置](../media/performance-window.png)

- **Power mode** 提供 Eco、Balanced、Performance、Maximum 四档。先用 Balanced；在持续播放时悬停查看播放与供给 FPS、CPU、内存和活动任务，再决定是否提高预算。
- **Cache frames** 是当前页附近优先准备的半径，**Cache multiplier** 扩展外层半径，两项均填至少为 1 的整数。例如 `2` 和 `3` 对应内层 2 页、外层 6 页；靠近首尾时仅缓存有效页。
- **缓存格式** 可选 **JPG（有损）**、**PNG（无损）** 或 **自动**。自动模式估算缓存窗口的体积，再根据缓存盘剩余空间依次尝试快速 PNG、均衡 PNG 和 JPG。格式选择框下方显示刷新后将使用的格式和压缩档位。
- JPG 可独立设置缓存质量或沿用导出的 JPG 质量。PNG 有快速、均衡、更小文件三档，均保留像素。勾选沿用时显示导出值，隐藏独立控件。自动模式下，勾选沿用 PNG 压缩会按导出档位估算，预计空间不足时使用 JPG。

间隔、缓存帧数和缓存倍数填好后，按回车或离开输入框即可生效。缓存数值填错时，程序保留上一个有效值。修改跳过帧数、缓存格式或布局后，仍需刷新。

<a name="defer-video-frames"></a>

### 延后写入视频帧（Defer video frame writes）

在 **性能与缓存** 中勾选 **延后写入视频帧**，再按 **Ctrl+R** 刷新。桌面端和网页端默认都关闭此项。缩小预览时，查看器可只保留缩略图。原尺寸播放、选框、裁剪或仅显示放大图时，查看器可在内存中保留原帧。缓存格式仍单独设置。

将鼠标悬停在 **性能模式** 上。“本页延后写入原帧：3/4”表示本页 4 帧中有 3 帧延后写入。若为 `0/4`，请查看提示中的原因。达到内存预算时，后续帧会回退到文件缓存。EXIF、重命名和自定义算法也可能需要文件。

索引中即使已有路径，未用到的原帧也可能一直不会写入缓存。编辑或导出需要原帧时，查看器可能重新解码，请保留源视频。若其他程序需要直接读取缓存帧，请关闭此项并刷新，等文件生成后再读取。

<a name="readme-layout-display"></a>

## Layout & Display｜画布怎么排

![Layout & Display 展示视频示例的行列、间距与显示比例](../media/layout-window.png)

**Rows, cols** 先填行、再填列；右侧 **Vertical** 改为按列填充。**Size mode** 可选 resize、crop、fill；**Zoom interpolation** 控制放大区的插值方式。**Fit window to image** 在刷新时按画布调整窗口。

**网页端怎么调整窗口。** 勾选 **Fit window to image** 后刷新。独立窗口会尝试按图像大小调整窗口。普通标签页只调整网页里的布局。

| 网格 | 管什么 | 示例 |
| --- | --- | --- |
| Algorithms | 每种算法的整幅拼接图占一格 | `2,1` 上下对照原图与一种算法 |
| Page | 页面主网格 | `1,2` 左右对比；`-1,-1` 自动计算 |
| Per source | 每个来源的连续项 | 配合 **Multiple frames per source** 使用 |
| Image unit | 一项内部的显示单元 | 演示取 `3,1`，为图像、放大区和标题留出位置 |
| Magnifiers | 多个框的放大图 | 两个框可用 `1,2` 横排 |

**Gaps (X,Y for each level)** 按上表顺序给五对水平、垂直间距。**Image / Magnifier / Title** 决定哪些内容出现；单张输入已包含多个小图时可用 **Split image into units**，共用标题时选 **Shared title**。

**Display scale / Zoom scale** 填水平、垂直比例。**Image size / Zoom size** 填宽、高像素，`-1,-1` 表示自动。勾选 **Match image ratio** 后，放大框与放大图按原图宽高比计算。**Follow system scale** 默认关闭。勾选后按 Refresh，画布和控件间距会跟随缩放。网页的物理显示大小也受浏览器页面缩放影响。导出比例在 **Save Settings** 单独设置。

<a name="readme-custom-functions"></a>

## Custom Functions｜对比原图和算法

![选中 Image Darkening，保留原图面板](../media/custom-window.png)

选 **Image Darkening**，勾选 **Selected** 和 **Show original panel**。把 **Algorithms** 设为 `2,1` 后刷新，就能上下对比原图和变暗结果。**All algorithms** 只显示网格放得下的算法。要添加算法，在 **Add function (Enter)** 输入包含 `main.py` 的文件夹路径，再按回车。**Remove** 移除选中的算法。见[开发指南](../dev/dev.md)。

## Magnifier & Boxes｜框与放大区

![同一位置在两个来源中的框和放大细节](../media/magnifier-window.png)

显示放大区需要先勾选 **Layout & Display → Magnifier**。打开放大工具，在图像上拖出矩形。**Boxes on images** 和 **Boxes on magnifiers** 分别控制两处框线。**Line widths** 填两处线宽；**Position** 选择放置位置，例如 **middle bottom** 为底部居中。**Magnifier fit** 可按等宽、等高或等宽高排列。要调整已有框，勾选 **Select individual box** 后单击该框，用方向键微调。

## Titles｜选择标题字段

![Titles 分组，Auto title 已勾选](../media/title-window.png)

视频示例画布上显示 Cat 和 Sunset。先在 **Layout & Display** 勾 **Title** 才能看到标题。**Auto title** 根据输入来源生成标题。若要手动选择内容，取消它，再选择 **Parent**（父目录）、**Prefix / Name / Suffix**（文件名组成部分）或 **EXIF**。**Below** 将标题放在图片下方，**Alignment** 控制对齐，**Font size / Font** 控制字号和字体。为单张图显示自定义文本时，填写 **Rename** 旁的文本，右键目标图注入，再开启 **Rename**。修改字体颜色见 Colour & Transparency。

<a name="readme-save-settings"></a>

(export-settings)=
## Save Settings｜导出内容和质量

![Save Settings 展示输出路径、内容、格式、质量和比例](../media/save-window.png)

1. 在 **Output folder** 点击 **Browse…** 选目录。在 **Content** 选择 **Stitch**（拼接）、**Selected images**（挑图）、**Magnifiers**（放大区域），或选包含多项的组合。
2. **Format** 选 jpg、png 或 pdf。对应设置为 **JPG quality**、**PNG compression**、**PDF compression**。PNG 的 Fast、Balanced、Smaller file 调整编码速度与体积；PDF 的 Lossless 和 Compact (JPG) 决定图片嵌入方式。
3. **Output scale** 控制主图输出比例，**Zoom output scale** 控制放大图。填 `1,1` 保留已配置的尺寸。点击工具栏保存按钮导出当前结果。
4. 勾 **Save all pages** 后保存整批，按 **Esc** 暂停，再点保存继续。如果修改了导出参数，再次保存会从头开始。**Move files** 只适用于图像模式。组合输出没有放大框时会跳过放大项，仍会保存勾选的拼接或挑图结果。

要保留视频解码得到的细节，使用 **PNG（无损）** 缓存，输出比例设为 `1,1`，导出 PNG 或无损 PDF。修改缓存格式或压缩设置后按 **Ctrl+R**。缩小预览时仍可单独设置导出比例。

## Colour & Transparency｜颜色和透明度

![Colour & Transparency 分组，三种颜色分别可调](../media/colour-window.png)

**Box** 设置框线颜色，**Gap** 设置画布间隙颜色，**Font** 设置标题颜色。希望自己指定框色时，先取消 **Automatic box colour**。**Background opacity** 控制画布背景，**Image opacity** 控制图像内容；`0` 为透明，`255` 为完全不透明。需要透明背景时，保留图像不透明，降低背景不透明度，并使用支持透明通道的 PNG 导出。JPG 会把透明区域合成到 Gap 颜色上。

## Configuration｜记住或恢复一套设置

![Configuration 分组的 Load、Save、Reset](../media/configuration-window.png)

| 操作 | 何时用 |
| --- | --- |
| Save | 布局、缓存和导出参数调好后，手动保存一套可复用的设置，也会记录分组折叠状态与右栏宽度。 |
| Load | 尝试其他参数后，找回手动保存的那套设置。 |
| Reset | 恢复默认参数、分组折叠状态和自动栏宽。手动保存的快照仍可用 Load 取回。 |

在 **Configuration** 中，**Shortcuts / EXIF** 用来编辑快捷键和 EXIF 显示字段。**Import / Export** 可加载或导出 JSON 配置文件，方便在桌面与网页之间交换设置。导出覆盖同名文件前会询问。

正常关闭后再启动会恢复上次使用状态。这里的 **Save** 保存配置；工具栏上的磁盘图标导出图像。
