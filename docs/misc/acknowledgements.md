# 致谢

感谢在 QQ 交流群和 GitHub 上分享使用场景、报告问题、提出建议的每一位成员。

## v3.9.7 发布以来的贡献

从 v3.9.7 到 2026 年 12 月 23 日的 `851e451`，`master` 分支新增了 653 次提交。以下是 19 位贡献者在开发、文档和测试方面的主要工作。 [查看版本差异](https://github.com/nachifur/MulimgViewer/compare/v3.9.7...851e451ebc82eaa24d2c2d04538cba4a1730ca48)

- **Changhong He（ChanghongHeya）** — 扩展多视频并排联动播放与逐帧对比，增加播放、暂停、正反向浏览和跳帧功能。实现视频元数据读取、抽帧缓存、缓存刷新与拼接调度。[原始实现](https://github.com/nachifur/MulimgViewer/pull/199)
- **陈映赫（chen-ying-he）** — 新增自定义算法功能，支持接入和运行自定义图像处理算法。修复处理结果的预览与保存问题，调整导出的拼接布局和输出内容，使保存结果与所选输出模式及界面预览一致。[预览与导出](https://github.com/nachifur/MulimgViewer/pull/219)
- **陈卓玥（peck-moon）** — 开发右键菜单，支持图像翻页、保存、放大框管理和写入图片标题，完善快捷键配置。实现并行模式成组挑图、自定义图片标题和 EXIF 信息显示，改进自定义算法的导入、管理、布局和保存。参与视频浏览功能迁移，修复高分屏显示、目录选择和图像模式交互问题，统一函数命名。[右键菜单与快捷键](https://github.com/nachifur/MulimgViewer/pull/187) · [成组挑图](https://github.com/nachifur/MulimgViewer/commit/39af8f5) · [自定义标题](https://github.com/nachifur/MulimgViewer/commit/fa89815) · [EXIF 显示](https://github.com/nachifur/MulimgViewer/pull/152) · [算法导入与布局](https://github.com/nachifur/MulimgViewer/pull/169) · [算法管理与交互修复](https://github.com/nachifur/MulimgViewer/pull/210) · [保存功能](https://github.com/nachifur/MulimgViewer/pull/170) · [视频迁移](https://github.com/nachifur/MulimgViewer/pull/192) · [目录选择](https://github.com/nachifur/MulimgViewer/pull/208) · [函数命名](https://github.com/nachifur/MulimgViewer/pull/163)
- **Dongbo Yang（YDB04234）** — 改进图片导出为 PDF 的功能，使导出文件中的文字可编辑，并修正标题位置。[PDF 导出](https://github.com/nachifur/MulimgViewer/pull/172) · [可编辑文字](https://github.com/nachifur/MulimgViewer/commit/71de10c) · [标题定位](https://github.com/nachifur/MulimgViewer/commit/80f6d62)
- **Fauzan Azmi（azmifauzan）** — 修复了大型文件清单和目录中混入不支持的文件的问题，并补充了回归测试。 [#235](https://github.com/nachifur/MulimgViewer/pull/235)
- **float-world** — 修复同时播放多个视频时出错的问题。[多视频播放修复](https://github.com/nachifur/MulimgViewer/pull/227)
- **Haoyi Zhang（KevinZhang-183）** — 补充热键自定义功能；配置文件整合为默认配置文件、用户自定义配置文件，前者用于恢复默认配置，后者用于自定义初始参数和热键。
- **hcw（130040167）** — 引入 imageio 读取图像，支持浮点像素值，并通过显示窗将像素映射到指定灰度范围。[图像读取](https://github.com/nachifur/MulimgViewer/pull/85) · [灰度映射](https://github.com/nachifur/MulimgViewer/commit/10ca91f)
- **Jiahe Hou（Chinesehou97）** — 新增配置保存与加载，优化图像和视频的拼接缓存、多视频帧预取与播放跳转，改进放大框和标题排版，并修复跳页和文件名显示异常。[配置文件](https://github.com/nachifur/MulimgViewer/pull/112) · [标题排版](https://github.com/nachifur/MulimgViewer/pull/119) · [播放与缓存](https://github.com/nachifur/MulimgViewer/pull/225)
- **徐靖宇（JingYuXu-experts）** — 参与 v4 阶段的全面软件测试，覆盖程序启动、多图导入与翻页、并行对比等功能，分析缺陷、协助定位问题，并提出软件交互逻辑与设计改进建议。 [#207](https://github.com/nachifur/MulimgViewer/issues/207) · [#206](https://github.com/nachifur/MulimgViewer/issues/206) · [#205](https://github.com/nachifur/MulimgViewer/issues/205) · [#234](https://github.com/nachifur/MulimgViewer/issues/234) · [#233](https://github.com/nachifur/MulimgViewer/issues/233) · [#232](https://github.com/nachifur/MulimgViewer/issues/232) · [#230](https://github.com/nachifur/MulimgViewer/issues/230)
- **Jiawei Liu（nachifur）** — 维护主分支并整合各方贡献，开发 v4 网页版，优化长视频播放，建立功能回归测试并发布 v4 预览版。[网页版](https://github.com/nachifur/MulimgViewer/commit/e21f33b) · [长视频优化](https://github.com/nachifur/MulimgViewer/commit/85f5d28) · [回归测试](https://github.com/nachifur/MulimgViewer/commit/497bf52)
- **Lxh946484** — 增加图片名称对齐按钮，并支持按住 Shift 滚动滚轮来水平移动视图。[名称对齐](https://github.com/nachifur/MulimgViewer/commit/20b7481) · [水平滚动](https://github.com/nachifur/MulimgViewer/pull/138)
- **PingouinFerreux** — 修复 README 中失效的 Star 历史图表。[修复图表](https://github.com/nachifur/MulimgViewer/pull/224)
- **revumber** — 修正英文使用指南中的测试图像包下载链接。[英文文档修正](https://github.com/nachifur/MulimgViewer/pull/88)
- **Wu Zhenyu（Freed-Wu）** — 支持通过 PyPI 安装，搭建持续集成和多语言文档构建流程，并维护 Homebrew、Nix 和 AUR 打包。[PyPI 与构建](https://github.com/nachifur/MulimgViewer/pull/63) · [Homebrew](https://github.com/nachifur/MulimgViewer/commit/3669bb6) · [Nix](https://github.com/nachifur/MulimgViewer/commit/4fb33a7) · [AUR](https://github.com/nachifur/MulimgViewer/commit/52cd8b3)
- **许平登峰（struggle0929）** — 修复更改输出格式后需要手动刷新的问题，改进布局刷新、窗口自动调整按钮和设置面板的滚轮操作。[输出格式](https://github.com/nachifur/MulimgViewer/pull/168) · [窗口自动调整](https://github.com/nachifur/MulimgViewer/pull/173) · [滚轮操作](https://github.com/nachifur/MulimgViewer/pull/174)
- **ymingsu** — 为 README 添加项目 Star 历史图表。[添加图表](https://github.com/nachifur/MulimgViewer/commit/5c1164a)
- **zhanggang.zzg（zzg-tju）** — 修复 macOS 上绘制放大框时的颜色参数类型问题，并替换旧版 NumPy 整数类型用法。[macOS 兼容](https://github.com/nachifur/MulimgViewer/pull/60) · [NumPy 兼容](https://github.com/nachifur/MulimgViewer/pull/61)
- **Ziyuan Guo（guoziyuan2001-sketch）** — 为桌面端增加自定义移动快捷键，支持按操作习惯设置按键。实现窗口大小和位置的自动保存与恢复，修复 Linux 和 macOS 上的标题字体加载问题。[桌面端改进](https://github.com/nachifur/MulimgViewer/pull/188) · [快捷键](https://github.com/nachifur/MulimgViewer/commit/e3e96a0) · [窗口位置](https://github.com/nachifur/MulimgViewer/commit/11f3638) · [跨平台字体](https://github.com/nachifur/MulimgViewer/pull/191)

## v3.9.7 及更早版本的贡献

当时的 [v3.9.7 README](https://github.com/nachifur/MulimgViewer/blob/v3.9.7/README.md) 记录了多项社区建议。

- Faberman — 建议增加图像标题和放大图 1:1 输出，翻译并润色英文 README。
- FunkyKoki — 提出局部显示图像和放大图排布建议。
- JuZiSYJ — 同步放大与带框原图导出建议。
- nothingeasy — 输入路径清单的导入与保存建议。
- stefanklut — 建议支持隐藏放大图边框。
- wwhio — 实现放大框颜色设置。[颜色选择事件](https://github.com/nachifur/MulimgViewer/commit/c63c63d)
- ymingsu — 实现文件清单的读取与保存。[文件清单读写](https://github.com/nachifur/MulimgViewer/commit/e367161)

## 参与指南与证明申请

贡献类别、社区角色、晋升标准及证书申请方式见[如何贡献与申请参与证明](contributing.md)。
