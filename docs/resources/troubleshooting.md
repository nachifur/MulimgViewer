# 常见报错与解决办法

## Windows 安装失败：MoveFile failed; code 5

Windows 安装器重命名 DLL 时可能提示“拒绝访问”。

```text
api-ms-win-core-console-l1-1-0.dll
An error occurred while trying to rename a file in the destination directory:
MoveFile failed; code 5.
```

如果 360 等安全软件拦截安装，请按以下步骤处理。

1. 取消本次安装，关闭正在运行的 MulimgViewer。
2. 确认安装包来自项目的 [GitHub Releases](https://github.com/nachifur/MulimgViewer/releases)，优先在安全软件中允许本次安装。
3. 如果仍被拦截，临时关闭杀毒软件的相关文件防护（例如 360 的实时防护），再运行 `-Setup.exe` 完成安装。
4. 安装结束后，立即重新开启防护。

如果仍提示“拒绝访问”，请恢复防护后尝试默认安装目录。单位管控的电脑请联系管理员。请勿跳过 DLL，否则程序可能无法启动。

## 网页端控件大小异常

如果工具栏或右侧控件太大、太小或挤到下一行，在右侧的 **布局与显示** 中切换 **跟随系统缩放**，然后点击工具栏的 **刷新**。如果高缩放下控件太大，可以先取消勾选。

```{figure} ../media/web-system-scale-enabled.png
:alt: 200% 缩放，勾选「跟随系统缩放」。
:figclass: manual-figure

200% 缩放，勾选「跟随系统缩放」。
```

```{figure} ../media/web-system-scale-disabled.png
:alt: 200% 缩放，取消勾选「跟随系统缩放」。
:figclass: manual-figure

200% 缩放，取消勾选「跟随系统缩放」。
```
