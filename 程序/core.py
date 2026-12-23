# -*- coding: utf-8 -*-
"""阅稿的核心部分（不含界面）：文件读写保护、后台编译、SyncTeX 与双向定位。"""
import ctypes
import gzip
import hashlib
import msvcrt
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import namedtuple
from ctypes import wintypes
from difflib import SequenceMatcher
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

BOM = b"\xef\xbb\xbf"
PDFIUM = threading.RLock()  # pdfium 不是线程安全的，所有调用都要先拿这把锁


# ---------------------------------------------------------------- 文本差异

def opcodes(a, b):
    """按行比较。先去掉相同的头尾，长稿件也很快。"""
    n, m = len(a), len(b)
    lo = 0
    while lo < n and lo < m and a[lo] == b[lo]:
        lo += 1
    hi = 0
    while hi < n - lo and hi < m - lo and a[n - 1 - hi] == b[m - 1 - hi]:
        hi += 1
    ops = [("equal", 0, lo, 0, lo)] if lo else []
    if n - hi > lo or m - hi > lo:
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, a[lo:n - hi], b[lo:m - hi], False).get_opcodes():
            ops.append((tag, i1 + lo, i2 + lo, j1 + lo, j2 + lo))
    if hi:
        ops.append(("equal", n - hi, n, m - hi, m))
    return ops


class LineMap:
    """把旧文本的行号换算到新文本。行号从 1 开始。"""

    def __init__(self, a, b):
        self.ops = opcodes(a, b)
        self.last = max(1, len(b))

    def __call__(self, line):
        """返回 (新行号, 这一行是否原封不动)。"""
        i = line - 1
        for tag, i1, i2, j1, j2 in self.ops:
            if i1 <= i < i2:
                if tag == "equal":
                    return j1 + i - i1 + 1, True
                return min(j1 + min(i - i1, max(0, j2 - j1 - 1)) + 1, self.last), False
        return self.last, False


# ---------------------------------------------------------------- 三方合并

_TOKEN = re.compile(r"\s*(?:\\?[A-Za-z0-9]+|\S)|\s+")
_LINE = re.compile(r"[^\n]*\n|[^\n]+$")


def words(text):
    """切成词，空白并入后面的词；拼起来与原文完全相同。"""
    return _TOKEN.findall(text)


def _regions(a, b, c):
    """a 是共同的原文，b、c 各自改过。依次给出 (原文段, b 段, c 段)，两边改动有重叠的合成一段。"""
    todo = [[o[1:] for o in opcodes(a, x) if o[0] != "equal"] for x in (b, c)]
    done, shift = 0, [0, 0]
    while todo[0] or todo[1]:
        first = min((o[0] for o in todo if o), key=lambda o: o[:2])
        lo, hi = first[:2]
        took = [[], []]
        for side, ops in enumerate(todo):  # 两边恰好在同一处各插入一段时一起处理，否则一次只起一个头
            if ops and ops[0][:2] == (lo, hi):
                took[side].append(ops.pop(0))
                if hi > lo:
                    break
        grown = True
        while grown:
            grown = False
            for side, ops in enumerate(todo):
                while ops and ops[0][0] < hi:
                    took[side].append(ops.pop(0))
                    hi, grown = max(hi, took[side][-1][1]), True
        same = a[done:lo]
        if same:
            yield same, same, same
        parts = [a[lo:hi]]
        for side, text in enumerate((b, c)):
            start = lo + shift[side]
            for i1, i2, j1, j2 in took[side]:
                shift[side] += (j2 - j1) - (i2 - i1)
            parts.append(text[start:hi + shift[side]])
        yield tuple(parts)
        done = hi
    if a[done:]:
        yield (a[done:],) * 3


def merge(base, mine, theirs):
    """把两边对 base 的修改合在一起，先按行、行内再按词。
    返回 (合并结果, 冲突处改用对方写法的结果, 冲突所在行号)；两边改了同样的词才算冲突。"""
    ours, other, spots = [], [], []

    def add(o, m, t):
        """能直接决定时写出结果并返回 True。"""
        if m == t or t == o:
            pick = m
        elif m == o:
            pick = t
        elif not o:  # 同一处各加了一段，都留下
            pick = m + t
        else:
            return False
        ours.extend(pick)
        other.extend(pick)
        return True

    for region in _regions(*(_LINE.findall(x) for x in (base, mine, theirs))):
        if add(*region):
            continue
        parts = [words("".join(x)) for x in region]
        fine = _regions(*parts) if max(map(len, parts)) <= 4000 else [parts]  # 太长就不逐词比了，免得卡住界面
        for o, m, t in fine:
            if not add(o, m, t):
                spots.append("".join(ours).count("\n") + 1)
                ours.extend(m)
                other.extend(t)
    return "".join(ours), "".join(other), spots


def distance(a, b):
    """两个版本相差多少个字符。"""
    total, a, b = 0, _LINE.findall(a), _LINE.findall(b)
    for tag, i1, i2, j1, j2 in opcodes(a, b):
        if tag != "equal":
            x, y = (words("".join(v)) for v in (a[i1:i2], b[j1:j2]))
            pairs = opcodes(x, y) if max(len(x), len(y)) <= 4000 else [("replace", 0, len(x), 0, len(y))]
            total += sum(len("".join(x[p1:p2])) + len("".join(y[q1:q2])) for t, p1, p2, q1, q2 in pairs if t != "equal")
    return total


# ---------------------------------------------------------------- 磁盘文件

class DiskText:
    """磁盘上的一个版本：原始字节，以及换行统一为 \\n 的文本。"""

    def __init__(self, raw):
        self.raw = raw
        self.bom = raw.startswith(BOM)
        body = raw[len(BOM):] if self.bom else raw
        decoded = body.decode("utf-8")
        self.eols = ["\r\n" if s.endswith("\r") else "\n" for s in decoded.split("\n")[:-1]]
        self.text = decoded.replace("\r\n", "\n")

    def encode(self, text):
        """按这个版本的 BOM 与换行风格编码。混合换行的文件里，没改过的行保持原样。"""
        main = "\r\n" if self.eols.count("\r\n") * 2 > len(self.eols) else "\n"
        lines = text.split("\n")
        eols = [main] * (len(lines) - 1)
        if len(set(self.eols)) > 1:
            for tag, i1, i2, j1, _ in opcodes(self.text.split("\n"), lines):
                if tag == "equal":
                    for k in range(i2 - i1):
                        if i1 + k < len(self.eols) and j1 + k < len(eols):
                            eols[j1 + k] = self.eols[i1 + k]
        body = "".join(s + e for s, e in zip(lines, eols)) + lines[-1]
        return (BOM if self.bom else b"") + body.encode("utf-8")


class DiskProblem(Exception):
    """重试后仍然读不到可用内容。"""


class DiskChanged(Exception):
    """准备写入时发现磁盘内容已不是预期的版本。"""

    def __init__(self, raw):
        super().__init__("disk changed")
        self.raw = raw


def read_stable(path, had_end=False, tries=24, pause=0.25, stop=lambda: False, settled=False):
    """连续两次读到相同的完整内容才算数。空文件、占用、同步中间状态会先重试。
    settled 为真时，几秒内没有被改过的文件读一次就够了，切换文件不必等。"""
    previous, problem, same = None, "读取失败", 0
    for _ in range(tries):
        if stop():
            raise DiskProblem("已取消")
        try:
            before = os.stat(path)
            raw = Path(path).read_bytes()
            after = os.stat(path)
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size) or len(raw) != after.st_size:
                previous, problem, same = None, "文件正在被写入", 0
            elif not raw.strip(BOM + b"\0"):
                previous, problem, same = None, "磁盘上的文件目前是空的", 0
            else:
                disk = DiskText(raw)
                same = same + 1 if raw == previous else 0
                previous, problem = raw, "文件一直在变化"
                # 原来有 \end{document} 而现在没有，多半只写了一半，多等一会儿再相信
                if settled and time.time() - after.st_mtime > 3 or same >= (12 if had_end and "\\end{document}" not in disk.text else 1):
                    return disk
        except UnicodeDecodeError:
            previous, problem, same = None, "文件不是有效的 UTF-8 文本", 0
        except FileNotFoundError:
            previous, problem, same = None, "找不到这个文件", 0
        except OSError as e:
            previous, problem, same = None, f"文件暂时无法读取（{e.strerror or e}）", 0
        time.sleep(pause)
    raise DiskProblem(problem)


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]


def write_checked(path, expected, new, before_write):
    """独占写权限打开文件，在同一个句柄里先核对、再备份、再写入，期间别的程序无法插进来改。"""
    handle = _k32.CreateFileW(str(path), 0xC0000000, 1, None, 3, 0x80, None)  # 读写，只与读者共享，必须已存在
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY), "r+b") as f:
        current = f.read()
        if current != expected:
            raise DiskChanged(current)
        before_write(current)
        try:
            _overwrite(f, new)
        except OSError:
            _overwrite(f, current)
            raise


def _overwrite(f, data):
    f.seek(0)
    f.write(data)
    f.truncate()
    f.flush()
    os.fsync(f.fileno())


ROUTINE = ("保存前", "外部修改前")  # 例行备份，各保留最近若干个；其余（草稿、冲突版本）不清理


def keep_copy(folder, path, raw, label, keep=100):
    """把一个版本存进备份目录。"""
    path = Path(path)
    tag = hashlib.sha1(str(path).lower().encode("utf-8")).hexdigest()[:6]
    folder = Path(folder) / f"{path.stem}-{tag}"
    folder.mkdir(parents=True, exist_ok=True)
    while True:
        now = time.time()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now * 1000) % 1000:03d}"
        target = folder / f"{stamp}-{label}{path.suffix}"
        try:
            with open(target, "xb") as f:
                f.write(raw)
            break
        except FileExistsError:
            time.sleep(0.002)
    if label in ROUTINE:
        for old in sorted(folder.glob(f"*-{label}{path.suffix}"))[:-keep]:
            old.unlink(missing_ok=True)
    return target


EDITABLE = {".tex", ".ltx", ".bib", ".sty", ".cls", ".bst", ".bbl", ".def", ".cfg", ".tikz", ".pgf", ".md", ".txt", ".csv", ".dat"}
VIEWABLE = {".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg"}
_NO_EFFECT = {".md", ".txt", ".svg"}  # 改了也不影响排版的文件


def project_files(home, depth=4, limit=3000):
    """项目文件夹里的源文件和图片：{路径: (修改时间, 大小)}。跳过隐藏目录和编译产物，太大的目录只看前面一部分。"""
    found, folders, seen = {}, [(str(home), 0)], 0
    while folders and seen < limit:
        folder, level = folders.pop(0)
        try:
            entries = list(os.scandir(folder))
        except OSError:
            if level == 0:
                return None
            continue
        for e in entries[:limit]:
            seen += 1
            try:
                if e.is_dir():
                    if level < depth and not e.name.startswith((".", "_minted")) and e.name not in ("node_modules", "__pycache__"):
                        folders.append((e.path, level + 1))
                elif os.path.splitext(e.name)[1].lower() in EDITABLE | VIEWABLE:
                    s = e.stat()
                    found[e.path] = s.st_mtime_ns, s.st_size
            except OSError:
                pass
    return found


def same_file(a, b):
    return bool(a and b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def matters(path, main, text, inputs):
    """path 变了，主文件 main 的预览要不要重新编译。text 为主文件内容，inputs 为上次编译用到的子文件。"""
    stem, ext = os.path.splitext(os.path.basename(path))
    ext = ext.lower()
    if not main or ext in _NO_EFFECT:
        return False
    if same_file(path, main):
        return True
    if ext in (".tex", ".ltx"):  # 只看文稿里提到的，别的稿子变了不相干
        return stem in text or any(same_file(path, f) for f in inputs)
    return stem.lower() != os.path.splitext(os.path.basename(main))[0].lower()  # 同名 PDF 等是别处编译的产物


class Watcher(threading.Thread):
    """后台读取和监视当前文件，界面线程不碰可能卡住的磁盘读取。"""

    def __init__(self, post, interval=0.3):
        super().__init__(daemon=True)
        self.post, self.interval = post, interval
        self.lock = threading.Lock()
        self.path, self.serial, self.had_end, self.again = None, 0, False, False
        self.home, self.main, self.text, self.inputs = None, None, "", ()  # 项目目录、主文件、主文件内容、上次编译用到的子文件
        self.wake, self.closing = threading.Event(), False

    def open(self, path):
        with self.lock:
            self.path, self.serial, self.had_end = path, self.serial + 1, False
        self.wake.set()

    def recheck(self):
        """不等下一次轮询，立即重读一遍。"""
        self.again = True
        self.wake.set()

    def close(self):
        self.closing = True
        self.wake.set()

    @staticmethod
    def signature(path):
        try:
            s = os.stat(path)
            return s.st_mtime_ns, s.st_size, s.st_ino
        except OSError:
            return None

    def run(self):
        editing = listed = None
        serial, seen, home, files, moved, look, left = 0, None, None, None, None, 0.0, None
        while not self.closing:
            self.wake.wait(self.interval)
            self.wake.clear()
            with self.lock:
                path, now, had_end = self.path, self.serial, self.had_end
            if path is None or self.closing:
                continue
            first, again, self.again = now != serial, self.again, False
            signature = self.signature(path)
            if first or again or signature != seen:
                if first:  # 刚才在编辑的文件是我自己写的，不算外部变化
                    left, editing = editing, path
                serial = now
                stop = lambda: self.closing or self.serial != now
                try:
                    disk = read_stable(path, had_end, stop=stop, settled=first)
                except DiskProblem as e:
                    if not stop():
                        self.post("open_failed" if first else "disk_problem", now, str(e))
                        seen = signature
                    continue
                seen = signature
                self.had_end = "\\end{document}" in disk.text
                if first:
                    self.post("opened", now, disk)
                else:
                    self.post("disk", now, disk, signature)
            base = self.home
            if base and (time.monotonic() - look > 0.9 or base != home):
                look, state = time.monotonic(), project_files(base)
                if state is None:
                    continue
                if base != home or state.keys() != listed:
                    listed = state.keys()
                    self.post("tree", base, sorted(state))
                if base != home:
                    home, files, moved = base, state, None
                    continue
                # 样式、图片等变了也要重新编译。连续两次看到同样的新状态才算写完
                changed = {p for p in state.keys() | files.keys() if state.get(p) != files.get(p)}
                if not changed or state == moved:
                    if any(matters(p, self.main, self.text, self.inputs) and not same_file(p, left) and not same_file(p, self.path)
                           for p in changed):
                        self.post("around", now)
                    files, moved, left = state, None, None
                else:
                    moved = state


# ---------------------------------------------------------------- 文章结构

_HEADING = re.compile(r"\\(part|chapter|section|subsection|subsubsection|paragraph|subparagraph)\*?\s*(?:\[[^\]]*\]\s*)?\{")
_LEVELS = {n: i for i, n in enumerate(("part", "chapter", "section", "subsection", "subsubsection", "paragraph", "subparagraph"))}
_COMMENT = re.compile(r"(?<!\\)((?:\\\\)*)(%.*)")
Heading = namedtuple("Heading", "level title line col")


def _uncomment(text):
    """把注释换成等长空格，行号列号不变。"""
    return _COMMENT.sub(lambda m: m[1] + " " * len(m[2]), text)


def _group(s, i):
    """s[i] 是左花括号，返回配对的右花括号之后的位置；没有配对时返回 None。"""
    depth = 0
    for m in re.compile(r"\\.|[{}]", re.S).finditer(s, i):
        depth += {"{": 1, "}": -1}.get(m[0], 0)
        if depth == 0:
            return m.end()
    return None


def plain_title(s):
    """标题源码变成侧栏里能读的文字。"""
    while True:  # \texorpdfstring{排版用}{纯文字} 取后者
        i = s.find("\\texorpdfstring")
        a = s.find("{", i) if i >= 0 else -1
        b = _group(s, a) if a >= 0 else None
        c = _group(s, s.find("{", b)) if b and s.find("{", b) >= 0 else None
        if not c:
            break
        s = s[:i] + s[s.find("{", b) + 1:c - 1] + s[c:]
    s = re.sub(r"\\(?:label|footnote|thanks|index)\s*\{[^{}]*\}|\\\\(?:\[[^\]]*\])?", " ", s)
    s = re.sub(r"\\([A-Za-z]+)\*?\s*", lambda m: _GREEK.get(m[1]) or ("" if s[m.end():m.end() + 1] == "{" else m[1] + " " if len(m[1]) > 1 else m[1]), s)
    s = re.sub(r"\\([%&#_$])", r"\1", s).replace("---", "—").replace("--", "–").replace("``", "“").replace("''", "”")
    return re.sub(r"\s+", " ", re.sub(r"[{}$\\]", "", s.replace("~", " "))).strip()


def headings(text):
    """文稿里的各级标题。"""
    text = _uncomment(text)
    end = text.find("\\end{document}")
    out = []
    for m in _HEADING.finditer(text, 0, end if end >= 0 else len(text)):
        stop = _group(text, m.end() - 1)
        if stop and stop - m.end() < 1000:
            title = text[m.end():stop - 1]
            at = m.end() + len(title) - len(title.lstrip())
            line = text.count("\n", 0, at)
            out.append(Heading(_LEVELS[m[1]], plain_title(title) or "（无标题）", line + 1, at - (text.rfind("\n", 0, at) + 1)))
    return out


def is_main(text):
    """能独立编译的主文件。"""
    return re.search(r"\\documentclass\b", _uncomment(text)) is not None


# ---------------------------------------------------------------- 编译

TexError = namedtuple("TexError", "line message file")

_ZH = [
    (r"Undefined control sequence", "未定义的命令"),
    (r"File `([^']+)' not found", "找不到文件 {0}（也可能不在离线资源缓存里）"),
    (r"Environment (\S+) undefined", "未定义的环境 {0}"),
    (r"\\begin\{([^}]*)\}.*ended by \\end\{([^}]*)\}", "环境不配对：\\begin{{{0}}} 遇到了 \\end{{{1}}}"),
    (r"Missing \$ inserted", "缺少 $，数学模式没有正确开始或结束"),
    (r"Missing \} inserted|Missing \{ inserted", "花括号不配对"),
    (r"Extra \}, or forgotten", "多了一个 }，或漏写了 $"),
    (r"Too many \}'s", "多了一个 }"),
    (r"Double (super|sub)script", "连续使用了两个上标或下标"),
    (r"Missing \\(left|right|endgroup|end\S*)", "\\left 与 \\right 等成对命令不匹配"),
    (r"Extra \\right|Extra alignment tab|Misplaced alignment tab", "多余的 \\right 或对齐符 &"),
    (r"File ended while scanning|Runaway argument|Paragraph ended before", "参数没有写完，可能漏了 }"),
    (r"no legal \\end found|Emergency stop", "文稿提前结束，可能缺少 \\end{{document}} 或有未配对的括号"),
]


def _readable(message, near):
    message = re.sub(r"^!?\s*(LaTeX Error:\s*)?", "", message).strip()
    for pattern, zh in _ZH:
        m = re.search(pattern, message)
        if m:
            text = zh.format(*[g or "" for g in m.groups()])
            break
    else:
        return message
    command = re.search(r"(\\[A-Za-z@]+|\\.)\s*$", near or "")
    if text == "未定义的命令" and command:
        return f"{text} {command.group(1)}"
    return f"{text}（{message}）"


def parse_errors(output, log):
    """从 Tectonic 输出与 TeX 日志里提取错误、行号和所在文件。"""
    near = {}
    for m in re.finditer(r"^l\.(\d+) (.*)$", log, re.M):
        near.setdefault(int(m.group(1)), m.group(2))
    found = []
    for m in re.finditer(r"^error: ([^\n]*?):(\d+): (.*)$", output, re.M):
        name, line = m.group(1), int(m.group(2))
        main = os.path.basename(name) in ("texput", "texput.tex")
        found.append(TexError(line, _readable(m.group(3), near.get(line)), None if main else name))
    if not found:
        m = re.search(r"^! (.*)$", log, re.M)
        if m:
            at = re.search(r"^l\.(\d+) ", log[m.end():], re.M)
            detail = m.group(1)
            if "Emergency stop" in detail:
                more = re.search(r"^\*\*\* \((.*)\)", log[m.end():], re.M)
                detail += " " + (more.group(1) if more else "")
            found.append(TexError(int(at.group(1)) if at else None, _readable(detail, ""), None))
    if not found:
        lines = [s for s in output.splitlines() if s.startswith(("error:", "caused by:"))]
        found.append(TexError(None, "；".join(lines[:3]) or "编译器没有给出原因", None))
    return found


class Compiler(threading.Thread):
    """一次只编译最新的内容。新请求到来时终止旧进程，旧结果直接丢弃。"""

    def __init__(self, exe, cache, post, timeout=180):
        super().__init__(daemon=True)
        self.exe, self.cache, self.post, self.timeout = str(exe), str(cache), post, timeout
        self.cond = threading.Condition()
        self.job, self.latest, self.proc, self.closing = None, 0, None, False
        self.temp = Path(tempfile.mkdtemp(prefix=f"ptex-{os.getpid()}-"))

    def request(self, gen, text, folder):
        with self.cond:
            self.job, self.latest = (gen, text, folder), gen
            self._kill()
            self.cond.notify()

    def cancel(self, gen):
        with self.cond:
            self.job, self.latest = None, gen
            self._kill()

    def close(self):
        with self.cond:
            self.closing, self.job = True, None
            self._kill()
            self.cond.notify()
        if self.is_alive():
            self.join(5)
        shutil.rmtree(self.temp, ignore_errors=True)

    def _kill(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()

    def run(self):
        while True:
            with self.cond:
                while not self.job and not self.closing:
                    self.cond.wait()
                if self.closing:
                    return
                gen, text, folder = self.job
                self.job = None
            out = self.temp / str(gen)
            try:
                result = self._compile(gen, text, folder, out)
            except Exception as e:  # 编译器无法启动等情况也要让界面知道
                result = [TexError(None, f"无法运行编译器：{e}", None)]
            finally:
                shutil.rmtree(out, ignore_errors=True)
            if result is None:
                continue
            with self.cond:
                current = gen == self.latest and not self.closing
            if current:
                self.post("failed" if isinstance(result, list) else "compiled", gen, result)
            elif isinstance(result, Preview):
                result.close()

    def _compile(self, gen, text, folder, out):
        out.mkdir(parents=True, exist_ok=True)
        args = [self.exe, "--only-cached", "--untrusted", "--synctex", "--keep-logs", "--outdir", str(out), "-"]
        with self.cond:
            if gen != self.latest or self.closing:
                return None
            self.proc = proc = subprocess.Popen(
                args, cwd=str(folder), env={**os.environ, "TECTONIC_CACHE_DIR": self.cache},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        try:
            output = proc.communicate(text.encode("utf-8"), self.timeout)[0].decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return [TexError(None, f"编译超过 {self.timeout} 秒，已停止。文稿里可能有死循环的宏", None)]
        if gen != self.latest:
            return None
        pdf, syn, log = (out / f"texput.{s}" for s in ("pdf", "synctex.gz", "log"))
        if proc.returncode == 0 and pdf.exists() and syn.exists():
            return Preview(gen, text, pdf.read_bytes(), syn.read_bytes(), folder)
        return parse_errors(output, log.read_text("utf-8", "replace") if log.exists() else "")


def remove_stale_temp():
    """清理上次异常退出留下的编译临时目录，只动进程已不存在的那些。"""
    for d in Path(tempfile.gettempdir()).glob("ptex-*-*"):
        m = re.fullmatch(r"ptex-(\d+)-\w+", d.name)
        if m and d.is_dir():
            handle = _k32.OpenProcess(0x1000, False, int(m.group(1)))
            if handle:
                _k32.CloseHandle(wintypes.HANDLE(handle))
            else:
                shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- 同一个文件只开一个窗口

_k32.CreateEventW.restype = _k32.OpenEventW.restype = wintypes.HANDLE
_k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.SetEvent.argtypes = _k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]


class Bell:
    """每个窗口为正在编辑的文件挂一个铃（系统事件对象，进程结束就自动消失）。再次打开同一个文件时，按铃叫那个窗口到前面来。"""

    def __init__(self):
        self.handle = None

    @staticmethod
    def name(path):
        return "Local\\yuegao-" + hashlib.sha1(os.path.normcase(os.path.abspath(path)).encode("utf-8")).hexdigest()

    @staticmethod
    def ring(path):
        """已有窗口开着这个文件时叫它一声，返回 True。"""
        handle = _k32.OpenEventW(2, False, Bell.name(path))
        if not handle:
            return False
        ctypes.windll.user32.AllowSetForegroundWindow(-1)  # 把“可以到最前面”的权利让给它
        _k32.SetEvent(handle)
        _k32.CloseHandle(handle)
        return True

    def hang(self, path):
        self.close()
        self.handle = _k32.CreateEventW(None, False, False, self.name(path))

    def rang(self):
        return bool(self.handle) and _k32.WaitForSingleObject(self.handle, 0) == 0

    def close(self):
        if self.handle:
            _k32.CloseHandle(self.handle)
            self.handle = None


# ---------------------------------------------------------------- SyncTeX

Leaf = namedtuple("Leaf", "x0 x1 top bottom line kind row file")
BP = 72 / 72.27 / 65536  # sp 换算为 PDF 点


class SyncTeX:
    """解析 synctex.gz。叶子节点按页存放，坐标为左上角原点的 PDF 点。"""

    def __init__(self, data, sizes, folder="."):
        names, self.pages, self.by_line = {}, {}, {}  # by_line：文件 → 行号 → 节点；主文件记为 None
        page, stack, row, leaves, body = 0, [], 0, [], None
        for rec in gzip.decompress(data).decode("utf-8", "replace").split("\n"):
            kind = rec[:1]
            if kind == "I" and rec.startswith("Input:"):
                _, tag, name = rec.split(":", 2)
                names[int(tag)] = None if os.path.basename(name) in ("texput", "texput.tex") else \
                    os.path.normpath(os.path.join(folder, name)) if name.lower().endswith((".tex", ".ltx")) else ""
            elif kind == "{":
                page, stack, leaves, body = int(rec[1:]), [], [], None
            elif kind == "}":
                self._finish(page, leaves, body)
                page = 0
            elif not page:
                continue
            elif kind in (")", "]"):
                if stack:
                    box = stack.pop()
                    if stack:
                        stack[-1][6] = box[1] + box[3]
            elif kind and kind in "([xgk$hvr":
                where, at, *size = rec[1:].split(":")
                tag, line = (int(v) for v in where.split(",")[:2])
                h, v = at.split(",")
                x = int(h) * BP
                y = y_prev if v == "=" else int(v) * BP
                y_prev = y
                w, up, down = (int(s) * BP for s in size[0].split(",")) if size and size[0].count(",") == 2 else (0, 0, 0)
                if kind in "([":
                    row += 1
                    stack.append([kind, x, y, w, up, down, x, row])
                    if kind == "[" and page <= len(sizes):
                        pw, ph = sizes[page - 1]
                        # 最里层、仍占大半页的竖盒子就是版心，用来排除页眉页脚
                        if w > pw * 0.5 and up + down > ph * 0.5:
                            body = (y - up, y + down)
                    continue
                box = stack[-1] if stack else None
                if not box or box[0] != "(":
                    continue
                x0, x1 = (x, x + w) if kind in "hvr" else (box[6], x)
                box[6] = max(x0, x1)
                name = names.get(tag, "")
                if name != "":
                    leaves.append(Leaf(min(x0, x1), max(x0, x1), box[2] - box[4], box[2] + box[5], line, kind, box[7], name))

    def _finish(self, page, leaves, body):
        if body:
            leaves = [n for n in leaves if n.bottom > body[0] - 6 and n.top < body[1] + 6]
        self.pages[page] = leaves
        for n in leaves:
            self.by_line.setdefault(n.file, {}).setdefault(n.line, []).append((page, n))

    def hit(self, page, x, y):
        """离点击处最近的节点，返回 (距离, 节点)。"""
        best = None
        for n in self.pages.get(page, ()):
            if n.kind in "gkhv" and n.x1 - n.x0 < 0.01:
                continue
            top, bottom = min(n.top, n.bottom - 5), n.bottom
            dx = max(n.x0 - x, x - n.x1, 0)
            dy = max(top - y, y - bottom, 0)
            key = (dx + 3 * dy, bottom - top)
            if best is None or key < best[0]:
                best = (key, n)
        return (best[0][0], best[1]) if best else None

    def rows(self, line, file=None):
        """某一源码行在 PDF 中占据的若干行块：[(页, x0, top, x1, bottom)]。"""
        nodes = self.by_line.get(file, {}).get(line, [])
        nodes = [t for t in nodes if t[1].kind == "x"] or [t for t in nodes if t[1].kind in "$r"]
        rows = {}
        for page, n in nodes:
            r = rows.get((page, n.row))
            top = min(n.top, n.bottom - 5)
            rows[page, n.row] = (page, min(r[1], n.x0), min(r[2], top), max(r[3], n.x1), max(r[4], n.bottom)) if r \
                else (page, n.x0, top, n.x1, n.bottom)
        return sorted(rows.values(), key=lambda r: (r[0], r[2], r[1]))


# ---------------------------------------------------------------- 文字对位

_GREEK = {"varepsilon": "ε", "epsilon": "ϵ", "vartheta": "ϑ", "varphi": "φ", "phi": "ϕ", "varrho": "ϱ", "varsigma": "ς"}
for _n in ("alpha beta gamma delta zeta eta theta iota kappa lambda mu nu xi pi rho sigma tau upsilon chi psi omega "
           "Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega").split():
    _GREEK[_n] = unicodedata.lookup(
        f"GREEK {'CAPITAL' if _n[0].isupper() else 'SMALL'} LETTER {'LAMDA' if _n.lower() == 'lambda' else _n.upper()}")

_SOURCE = re.compile(r"""
    \\(?:label|ref|eqref|pageref|autoref|[cC]ref|cite[a-zA-Z]*|url|input|include|includegraphics|begin|end|vspace|hspace)
        \*?\s*(?:\[[^\]]*\]\s*)*\{[^{}]*\}
  | \\(?P<cmd>[A-Za-z]+)
  | \\.
  | (?P<comment>%.*)
  | (?P<word>[^\W\d_]+|\d+)
""", re.X)

Token = namedtuple("Token", "key line col length")      # 源码里的词
Word = namedtuple("Word", "key rects")                   # PDF 里的词，跨行断词有两个框
SourceHit = namedtuple("SourceHit", "line col length quality file")   # quality: word / near / line；file 为 None 表示主文件
PdfHit = namedtuple("PdfHit", "page rects rows quality")


def _key(s):
    return unicodedata.normalize("NFKC", s).casefold()


def source_tokens(lines):
    out = []
    for number, s in enumerate(lines, 1):
        for m in _SOURCE.finditer(s):
            if m["word"]:
                out.append(Token(_key(m["word"]), number, m.start(), len(m["word"])))
            elif m["cmd"]:
                out.append(Token(_key(_GREEK.get(m["cmd"], m["cmd"])), number, m.start(), len(m.group())))
    return out


def context_score(a, i, b, j, reach=10):
    """a[i] 与 b[j] 是同一个词时，看它们前后的词有多一致。"""
    score = 0.0
    for step in (-1, 1):
        q = j
        for k in range(1, reach + 1):
            p = i + step * k
            if not 0 <= p < len(a):
                break
            for gap in range(1, 6):
                r = q + step * gap
                if not 0 <= r < len(b):
                    break
                if a[p].key == b[r].key:
                    score += (1.0 if len(a[p].key) > 2 else 0.5) / (1 + 0.12 * k) / (1 + 0.1 * (gap - 1))
                    q = r
                    break
    return score


_MATH_ENV = re.compile(r"\\(begin|end)\{(equation|align|gather|multline|eqnarray|displaymath|flalign|alignat)\*?\}|\\([\[\]])")


class Source:
    """编译时某个源文件的内容。file 为 None 表示主文件。"""

    def __init__(self, file, text):
        self.file, self.text, self.lines = file, text, text.split("\n")
        self.tokens, self.first_token = source_tokens(self.lines), {}
        for i, t in enumerate(self.tokens):
            self.first_token.setdefault(t.line, i)

    def block(self, line):
        """所在的显示公式环境；不在公式里则为空行分隔的段落。返回行号闭区间。"""
        n = len(self.lines)
        line = min(max(line, 1), n)
        depth = 0
        for i in range(line, max(0, line - 80), -1):
            for m in reversed(list(_MATH_ENV.finditer(self.lines[i - 1]))):
                begin = m[1] == "begin" or m[3] == "["
                if begin and depth == 0:
                    for j in range(line, min(n, line + 80) + 1):
                        if any(e[1] == "end" or e[3] == "]" for e in _MATH_ENV.finditer(self.lines[j - 1])):
                            return i, j
                    return i, line
                if begin:
                    depth -= 1
                elif i < line:
                    depth += 1
        a = b = line
        while a > 1 and self.lines[a - 2].strip():
            a -= 1
        while b < n and self.lines[b].strip():
            b += 1
        return a, b

    def _span(self, first, last):
        idx = [self.first_token[k] for k in range(max(1, first), last + 1) if k in self.first_token]
        if not idx:
            return range(0)
        end = idx[-1]
        while end < len(self.tokens) and self.tokens[end].line <= last:
            end += 1
        return range(idx[0], end)


class Preview:
    """一次成功编译的完整结果。PDF、定位数据和对应的源码总是成套替换。"""

    def __init__(self, gen, text, pdf, syn, folder="."):
        self.gen, self.text = gen, text
        self.closed, self._words = False, {}
        with PDFIUM:
            self.pdf = pdfium.PdfDocument(pdf)
            self.sizes = [self.pdf.get_page_size(i) for i in range(len(self.pdf))]
        self.syn = SyncTeX(syn, self.sizes, str(folder))
        self.sources = {None: Source(None, text)}
        for file in self.syn.by_line:
            if file:
                try:
                    self.sources[file] = Source(file, DiskText(Path(file).read_bytes()).text)
                except (OSError, UnicodeDecodeError):
                    pass

    def source_of(self, path, main):
        """path 在这次编译中的内容；没有参与排版时返回 None。"""
        if same_file(path, main):
            return self.sources[None]
        return next((s for f, s in self.sources.items() if f and same_file(f, path)), None)

    def close(self):
        with PDFIUM:
            if not self.closed:
                self.closed = True
                self.pdf.close()

    def render(self, page, scale):
        with PDFIUM:
            if self.closed:
                return None
            pg = self.pdf[page]
            bitmap = pg.render(scale=scale)
            image = bitmap.to_pil().convert("RGB")
            bitmap.close()
            pg.close()
            return image

    # ---- PDF 文字

    def words(self, page):
        """第 page 页（从 1 开始）的词和位置。"""
        if page not in self._words:
            with PDFIUM:
                if self.closed:
                    return []
                self._words[page] = self._read_words(page)
        return self._words[page]

    def _read_words(self, page):
        pg = self.pdf[page - 1]
        height = self.sizes[page - 1][1]
        tp = pg.get_textpage()
        raw = tp.raw
        box = [ctypes.c_double() for _ in range(4)]
        refs = [ctypes.byref(b) for b in box]
        words, chars, rects, state = [], "", [], None
        joined = False  # 上一个词以行末连字符结束，等待与下一行拼接

        def flush():
            nonlocal chars, rects, joined
            if chars:
                rect = (min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects))
                if joined and words and chars[0].isalpha():
                    old = words[-1]
                    words[-1] = Word(_key(old.key + chars), old.rects + [rect])
                else:
                    words.append(Word(_key(chars), [rect]))
                chars, rects, joined = "", [], False

        for i in range(tp.count_chars()):
            c = chr(pdfium_c.FPDFText_GetUnicode(raw, i))
            if c in "\x02\xad" or (c == "-" and rects and i + 1 < tp.count_chars()
                                   and pdfium_c.FPDFText_GetUnicode(raw, i + 1) in (13, 10)):
                flush()
                joined = bool(words)
                state = None
                continue
            kind = "a" if c.isalpha() else "d" if c.isdigit() else None
            if kind:
                pdfium_c.FPDFText_GetCharBox(raw, i, *refs)  # 顺序为 left, right, bottom, top
                left, right, bottom, top = (b.value for b in box)
                now = (kind, round(pdfium_c.FPDFText_GetFontSize(raw, i), 1))
                if now != state:
                    flush()
                state = now
                chars += c
                rects.append((left, height - top, right, height - bottom))
            else:
                flush()
                state = None
                if not c.isspace():
                    joined = False
        flush()
        tp.close()
        pg.close()
        return words

    # ---- PDF → 源码

    def _collected(self, src, a, b, page):
        """align 等环境整体收集后才排版，SyncTeX 行号全记在最后一行。
        这时返回它在该页的上下边界，用纵向位置估计是环境里的第几行；普通环境返回 None。"""
        nodes = self.syn.by_line.get(src.file, {})
        if b - a < 3 or not _MATH_ENV.search(src.lines[a - 1]) or any(k in nodes for k in range(a + 1, b - 1)):
            return None
        rows = self.syn.rows(b, src.file)
        if not rows or any(r[0] != page for r in rows):
            return None
        top, bottom = min(r[2] for r in rows), max(r[4] for r in rows)
        return (top, bottom) if bottom - top > 15 else None

    def locate_source(self, page, x, y):
        """PDF 上的一点对应的源码位置。没有可靠结果时返回 None；所在文件读不到时返回文件名（str）。"""
        words = self.words(page)
        near = []
        for i, w in enumerate(words):
            d = min(max(r[0] - x, x - r[2], 0) + 3 * max(r[1] - y, y - r[3], 0) for r in w.rects)
            if d < 60:
                near.append((d, i))
        near.sort()
        exact = bool(near) and near[0][0] <= 5
        hit = self.syn.hit(page, x, y)
        if hit and hit[0] > 40:
            hit = None
        if not hit and not exact:
            return None
        src = self.sources.get(hit[1].file) if hit else self.sources[None]
        if src is None:
            return hit[1].file
        if hit:
            line = min(hit[1].line, len(src.lines))
            a, b = src.block(line)
            # 段落的第一个词在 SyncTeX 里常被记到段末那一行，所以要多往前看几行
            span = src._span(max(min(a - 1, line - 12), line - 40), min(b + 1, line + 40))
            whole = self._collected(src, a, b, page) if line >= b - 1 else None
            guess = a + 1 + (y - whole[0]) / (whole[1] - whole[0]) * (b - a - 2) if whole else line
            for n, (_, i) in enumerate(near[:6]):
                scored = []
                for j in span:
                    if src.tokens[j].key == words[i].key:
                        s = context_score(words, i, src.tokens, j)
                        at = src.tokens[j].line
                        off = max(0, abs(at - guess) - 1) if whole and a <= at <= b else abs(at - line)
                        scored.append((s - 0.3 * min(off, 10), s, off, j))
                if scored:
                    _, s, off, j = max(scored, key=lambda t: t[:2])
                    if s >= (0.8 if n == 0 and exact else 1.6) or (n == 0 and exact and (off == 0 or whole)):
                        t = src.tokens[j]
                        return SourceHit(t.line, t.col, t.length, "word" if n == 0 and exact else "near", src.file)
        if exact:  # 标题等内容的 SyncTeX 行号指向 \maketitle 之类的命令，改用全文唯一匹配
            i = near[0][1]
            scored = sorted(((context_score(words, i, src.tokens, j), -abs(t.line - (line if hit else 0)), j)
                             for j, t in enumerate(src.tokens) if t.key == words[i].key), reverse=True)
            if scored and scored[0][0] >= 2.5 and (hit or len(scored) == 1 or scored[0][0] > scored[1][0] + 0.8):
                t = src.tokens[scored[0][2]]
                return SourceHit(t.line, t.col, t.length, "word", src.file)
        if hit:
            s = src.lines[line - 1]
            return SourceHit(line, len(s) - len(s.lstrip()), 0, "line", src.file)
        return None

    # ---- 源码 → PDF

    def locate_pdf(self, line, col, src=None):
        """源码位置（基于本次编译的源码，src 省略时为主文件）对应的 PDF 区域，没有则返回 None。"""
        src = src or self.sources[None]
        nodes = self.syn.by_line.get(src.file, {})
        a, b = src.block(line)
        rows, quality = self.syn.rows(line, src.file), "line"
        if not rows:  # align 等环境的行号可能都记在 \end 那一行；注释行取同段最近的一行
            for other in sorted((k for k in range(a, b + 1) if k in nodes),
                                key=lambda k: (abs(k - line), k < line)):
                rows, quality = self.syn.rows(other, src.file), "near"
                if rows:
                    break
        whole = self._collected(src, a, b, rows[0][0]) if rows and quality == "near" else None
        guess = whole[0] + (line - a - 0.5) / max(1, b - a - 1) * (whole[1] - whole[0]) if whole else None
        on_line = src._span(line, line)
        tokens = sorted(on_line, key=lambda j: max(src.tokens[j].col - col,
                                                   col - src.tokens[j].col - src.tokens[j].length, 0))
        for n, i in enumerate(tokens[:6]):
            best = None
            for page in sorted({r[0] for r in rows}):
                words = self.words(page)
                for j, w in enumerate(words):
                    if w.key != src.tokens[i].key:
                        continue
                    x, y = (w.rects[0][0] + w.rects[0][2]) / 2, (w.rects[0][1] + w.rects[0][3]) / 2
                    off = min(max(r[2] - y, y - r[4], 0) + 0.1 * max(r[1] - x, x - r[3], 0) for r in rows if r[0] == page)
                    if off <= 40:
                        s = context_score(src.tokens, i, words, j)
                        rank = s - off / 12 - (abs(y - guess) / 40 if whole else 0)
                        if best is None or rank > best[0]:
                            best = (rank, s, off, page, w)
            if best and (best[1] >= (0.8 if n == 0 else 1.6) or (n == 0 and best[2] < 1)):
                return PdfHit(best[3], best[4].rects, rows, "word" if n == 0 else "near")
        if rows:
            return PdfHit(rows[0][0], [], rows, quality)
        if tokens:  # 导言区的 \title 等：没有节点，按文字在全文里找
            i = tokens[0]
            scored = sorted(((context_score(src.tokens, i, self.words(p), j), -p, j)
                             for p in range(1, len(self.sizes) + 1)
                             for j, w in enumerate(self.words(p)) if w.key == src.tokens[i].key), reverse=True)
            if scored and scored[0][0] >= 2.5:
                return PdfHit(-scored[0][1], self.words(-scored[0][1])[scored[0][2]].rects, [], "word")
        return None
