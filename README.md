# LocalTex（阅稿）

Windows 上的本地 LaTeX 阅稿工具，用起来像一个离线的 Overleaf：左边改源码，右边看真实编译的 PDF。

- PDF 与源码双向定位：双击 PDF 找源码，点按钮从源码找 PDF
- 停下输入约一秒后自动更新预览，自动保存，完整的撤销和重做
- 其他程序（如 Claude Code、Codex）改了同一个文件时自动同步，两边同时改会自动合并
- 编辑器：括号配对与高亮，命令、环境、标签、文献的自动补全，查找替换，整行操作
- 左侧边栏：上半是文件，下半是文章结构，点标题直接跳转
- 全程离线，不上传文稿；每次覆盖前保留旧版本

详细用法见 [使用说明.md](使用说明.md)。

## 运行需要

1. **Python 3.12**，带 Tkinter、Pillow 和 pypdfium2。启动脚本默认使用 Codex 自带的 Python（`%USERPROFILE%\.cache\codex-runtimes\...`）；想用别的，修改 `阅稿.cmd`、`安装.cmd`、`卸载.cmd` 里的 `PYW`。
2. **[Tectonic](https://tectonic-typesetting.github.io/)** 编译器和它的资源缓存。编译时只读缓存、不联网，所以缓存里要先有文稿用到的宏包：设好环境变量 `TECTONIC_CACHE_DIR`，联网用 Tectonic 编译一次文稿即可。

## 开始使用

1. 把 `配置.示例.json` 复制为 `配置.json`，填好路径。“项目目录”之外的几项都相对于它。
2. 双击 `阅稿.cmd`。
3. 想直接双击 `.tex` 文件打开，再双击一次 `安装.cmd`；不用了就双击 `卸载.cmd`。

## 代码

| 文件 | 内容 |
| --- | --- |
| `程序/reader.pyw` | 界面 |
| `程序/editing.py` | 打字逻辑：括号、补全、按词移动、整行操作 |
| `程序/core.py` | 文件读写与合并、后台编译、SyncTeX 双向定位 |
| `程序/register.pyw` | 登记和移除 `.tex` 的打开方式 |
| `程序/nopython.ps1` | 找不到 Python 时的提示和清理 |
