# 相关工具

这里介绍与图像浏览、对比和处理相关的工具，方便按使用场景选择。

## View Multiple Images

[打开在线工具](https://www.view-multiple-images.com/) · [使用指南](https://www.view-multiple-images.com/en/guide)

在浏览器中并排查看和比较多张图片，适合快速核对照片、截图或设计稿，无需安装桌面软件。

- 最多并排显示 9 张图片，支持拖动、缩放和同步缩放平移。
- 支持滑动分隔对比、像素差异检查、A/B 切换和叠加对齐。
- 可将当前布局导出为拼接 PNG，也可保存图片和设置为项目文件。

以上功能依据[工具官网](https://www.view-multiple-images.com/en)介绍整理。本工具由社区成员在 [Issue #222](https://github.com/nachifur/MulimgViewer/issues/222) 中推荐。

## GridPlayer

GridPlayer 和 MulimgViewer 都能在同一窗口中并排显示多路视频，适合对照不同机位的录像，或查看同一段素材的多个处理版本。

两者的侧重点不同。**GridPlayer 侧重多路播放**，可以调整网格布局、设置片段循环，并保存每路视频的播放位置和音量，方便下次继续观看。**MulimgViewer 侧重逐帧检查和结果导出**，可以同步翻帧，在多幅画面中放大同一区域，再把对应结果导出为拼接图。例如，想反复观看一段动作，可以用 GridPlayer 设置循环；想比较几种算法在某一帧保留了哪些纹理，可以用 MulimgViewer 放大局部并导出对比图。[GridPlayer 项目主页](https://github.com/vzhd1701/gridplayer)

## MegSpot

MegSpot 和 MulimgViewer 都支持图像与视频对比，适合检查同一素材经过不同处理后，画面细节发生了哪些变化。

**MegSpot 侧重两幅图像之间的细节差异**。例如，比较降噪前后的图片时，可以拖动分隔线或叠加两幅图像，查看同一位置的 RGB 数值；比较视频时，也可以同步播放进度并截取画面。**MulimgViewer 侧重成组比较多份结果**。例如，把原图和几种算法的输出分别放在不同文件夹中，就可以按文件名对应查看，框选同一区域联动放大，再将多种结果拼成一张对比图。[MegSpot 项目主页](https://github.com/MegEngine/MegSpot)

## 推荐其他工具

欢迎通过 [GitHub Issue](https://github.com/nachifur/MulimgViewer/issues) 推荐相关工具，附上官网链接、主要用途和适用场景。
