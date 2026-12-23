# -*- coding: utf-8 -*-
"""安装：把阅稿登记为 LaTeX 文件的打开方式。卸载：把登记和本机窗口设置清理干净。
只写当前用户的注册表，不需要管理员权限。用法：register.pyw install|remove [--quiet]"""
import ctypes
import importlib.util
import json
import os
import sys
import winreg
from pathlib import Path

NAME, ID, PROGID = "阅稿", "YueGao", "YueGao.LaTeX"
EXTS = (".tex", ".ltx", ".sty", ".cls", ".bib")
HERE = Path(__file__).resolve().parent
PYTHON = Path(sys.executable).with_name("pythonw.exe")
COMMAND = f'"{PYTHON}" -I -B "{HERE / "reader.pyw"}" "%1"'
ICON = f'"{HERE / "阅稿.ico"}",0'
CLASSES, OWN = r"Software\Classes", rf"Software\{ID}"
LIST = r"Software\RegisteredApplications"
EXPLORER = r"Software\Microsoft\Windows\CurrentVersion"
SETTINGS = Path(os.environ.get("LOCALAPPDATA", HERE)) / NAME


def put(key, values):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_WRITE) as k:
        for name, value in values.items():
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def drop(key):
    """删除一个键及其下级；本来就没有时什么也不做。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            below = [winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])]
    except FileNotFoundError:
        return
    for name in below:
        drop(rf"{key}\{name}")
    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


def drop_value(key, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except FileNotFoundError:
        pass


def drop_empty(key):
    """键里什么都没有时删掉它，不留空壳。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            empty = winreg.QueryInfoKey(k)[:2] == (0, 0)
        if empty:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
    except OSError:
        pass


def refresh():
    ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)  # 让资源管理器立即看到变化


def install():
    base = rf"{CLASSES}\{PROGID}"
    put(base, {"": "LaTeX 文稿", "FriendlyTypeName": "LaTeX 文稿"})
    put(rf"{base}\DefaultIcon", {"": ICON})
    put(rf"{base}\Application", {"ApplicationName": NAME, "ApplicationIcon": ICON, "ApplicationDescription": "左边改 LaTeX 源码，右边看 PDF"})
    put(rf"{base}\shell\open", {"FriendlyAppName": NAME})
    put(rf"{base}\shell\open\command", {"": COMMAND})
    put(rf"{OWN}\Capabilities", {"ApplicationName": NAME, "ApplicationIcon": ICON, "ApplicationDescription": "左边改 LaTeX 源码，右边看 PDF"})
    put(rf"{OWN}\Capabilities\FileAssociations", {e: PROGID for e in EXTS})
    put(LIST, {ID: rf"{OWN}\Capabilities"})
    for e in EXTS:
        put(rf"{CLASSES}\{e}\OpenWithProgids", {PROGID: ""})
    refresh()


def remove():
    for e in EXTS:
        drop_value(rf"{CLASSES}\{e}\OpenWithProgids", PROGID)
        drop_empty(rf"{CLASSES}\{e}\OpenWithProgids")
        drop_empty(rf"{CLASSES}\{e}")
        drop_value(rf"{EXPLORER}\Explorer\FileExts\{e}\OpenWithProgids", PROGID)  # 资源管理器自己记下的痕迹
        drop_value(rf"{EXPLORER}\ApplicationAssociationToasts", f"{PROGID}_{e}")
    drop_value(LIST, ID)
    drop(OWN)
    drop(rf"{CLASSES}\{PROGID}")
    for f in ("settings.json", "error.log"):
        (SETTINGS / f).unlink(missing_ok=True)
    if SETTINGS.is_dir() and not any(SETTINGS.iterdir()):
        SETTINGS.rmdir()
    refresh()


def lacking():
    """这台电脑上还缺什么。"""
    out = [f"Python 组件 {m}" for m in ("tkinter", "PIL", "pypdfium2") if not importlib.util.find_spec(m)]
    try:
        cfg = json.loads((HERE.parent / "配置.json").read_text("utf-8-sig"))
        base = Path(os.path.expandvars(cfg["项目目录"]))
        if not base.is_dir():  # 与阅稿启动时的找法一致
            base = next((p for p in HERE.parents if (p / cfg["编译器"]).exists()), base)
        out += [f"{k}：{base / cfg[k]}" for k in ("编译器", "资源缓存") if not (base / cfg[k]).exists()]
    except (OSError, ValueError, KeyError) as e:
        out.append(f"可用的 配置.json（{e}）")
    return out


def running():
    """有没有开着的阅稿窗口。"""
    user32, found = ctypes.windll.user32, []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def look(hwnd, _):
        kind, title = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(300)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), kind, 64)
        user32.GetWindowTextW(ctypes.c_void_p(hwnd), title, 300)
        if kind.value == "TkTopLevel" and (title.value == NAME or title.value.endswith(f" - {NAME}")):
            found.append(hwnd)
        return True

    user32.EnumWindows(look, None)
    return bool(found)


def box(text, style):
    return ctypes.windll.user32.MessageBoxW(None, text, f"{NAME} 安装与卸载", style | 0x10000)  # 置前


def main():
    removing, quiet = "remove" in sys.argv[1:], "--quiet" in sys.argv
    try:
        if not removing:
            install()
            missing = lacking()
            if quiet:
                return
            note = "\n\n不过这台电脑上还缺：\n" + "\n".join(missing) + "\n补齐之前可以编辑，但不能预览 PDF。" if missing else ""
            if box(f"安装好了。双击或右键 .tex 文件 →“打开方式”，就能用阅稿打开。{note}\n\n要打开系统设置看看默认程序吗？", 0x24 | 0x100) == 6:
                os.startfile(f"ms-settings:defaultapps?registeredAppUser={ID}")
            return
        if not quiet:
            if box("要卸载阅稿吗？\n\n会清除：打开方式的登记、本机的窗口和阅读位置设置。\n"
                   "不会动：你的文稿、备份，以及阅稿文件夹本身。", 0x24 | 0x100) != 6:
                return
            while running():
                if box("请先关掉阅稿的窗口，再点“重试”。", 0x35) != 4:
                    return
        remove()
        if not quiet:
            box(f"已清理干净。\n\n不再需要的话，可以直接删除阅稿文件夹：\n{HERE.parent}\n\n里面的“备份”是你文稿的旧版本，删除前请先看一眼。", 0x40)
    except OSError as e:
        if quiet:
            raise
        box(f"没有完成：{e}", 0x10)


if __name__ == "__main__":
    main()
