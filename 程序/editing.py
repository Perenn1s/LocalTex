# -*- coding: utf-8 -*-
"""阅稿的打字逻辑：配对括号、按词移动、自动补全、整行操作。
前半是不含界面的纯函数，后半的 Typing 把它们接到编辑框上。"""
import os
import re
import tkinter as tk
from bisect import bisect_right
from collections import Counter, namedtuple
from contextlib import contextmanager
from pathlib import Path

import core

MATH = set("equation align gather multline eqnarray displaymath flalign alignat math aligned alignedat gathered split cases dcases "
           "array matrix pmatrix bmatrix vmatrix Vmatrix Bmatrix smallmatrix".split())
LISTS = {"itemize", "enumerate", "description"}
INDENTED = MATH | LISTS | {"tabular", "tabularx", "figure", "table", "tikzpicture", "algorithm", "algorithmic"}  # 里面的内容缩进两格
VERBATIM = {"verbatim", "lstlisting", "minted", "comment"}


def plain(env):
    return (env or "").rstrip("*")


# ---------------------------------------------------------------- 配对

_TOKEN = re.compile(r"""
    \\verb\*?([^\sA-Za-z*]).*?\1
  | \\begin\{(?:verbatim|lstlisting|minted|comment)\*?\}[\s\S]*?\\end\{(?:verbatim|lstlisting|minted|comment)\*?\}
  | \\(?:begin|end)\s*\{(?P<env>[^{}\n]*)\}
  | (?P<side>\\(?:left|right)(?![A-Za-z])\s*(?:\\(?:[A-Za-z]+|.)|[^\s\\]))
  | (?P<pair>\\[\[\](){}])
  | \\(?:[A-Za-z@]+|[\s\S])
  | %.*
  | (?P<gap>\n[ \t]*\n)
  | (?P<one>[{}\[\]()])
  | (?P<money>\$\$?)
""", re.X)
_OPEN = {"{": "{", "(": "(", "[": "[", "\\[": "\\[", "\\(": "\\(", "\\{": "set"}
_SHUT = {"}": "{", ")": "(", "]": "[", "\\]": "\\[", "\\)": "\\(", "\\}": "set"}
_HARD = {"{", "$", "$$", "\\[", "\\(", "left", "env"}  # 圆括号、方括号的配对不会跨过这些
_TEXT_ARG = re.compile(r"\\(?:text[a-z]*|mbox|intertext|shortintertext|operatorname|label|ref|eqref|tag)\*?\s*$")

# 一个记号。mate 是另一半在清单里的下标，没有配对时为 None（不直接互相引用，免得形成循环垃圾）
START, END, KIND, OPENS, MATE, NAME = range(6)


def _run(text):
    out, stack = [], []

    def shut(kind, name, stop):
        """在栈里往下找能与它配对的开头。"""
        for i in range(len(stack) - 1, -1, -1):
            o = out[stack[i]]
            if o[KIND] == kind and o[NAME] == name:
                o[MATE], out[-1][MATE] = len(out) - 1, stack[i]
                del stack[i:]
                return
            if o[KIND] in stop:
                return
            if kind in "([" and o[KIND] in ("(", "[") and _math(text, out, stack):  # [0,1) 这样的区间
                o[MATE], out[-1][MATE] = len(out) - 1, stack[i]
                del stack[i:]
                return

    def add(a, b, kind, opens, name=None):
        out.append([a, b, kind, opens, None, name])
        if opens:
            stack.append(len(out) - 1)

    for m in _TOKEN.finditer(text):
        g = m.lastgroup
        if g is None:
            continue
        a, b = m.span()
        if g == "gap":  # $…$ 不能跨段，漏写一个 $ 不影响后面的段落
            i = next((i for i, k in enumerate(stack) if out[k][KIND] in ("$", "$$")), None)
            if i is not None:
                del stack[i:]
        elif g == "env":
            opens = text.startswith("\\begin", a)
            add(a, b, "env", opens, m["env"])
            if not opens:
                shut("env", m["env"], ())
        elif g == "side":
            opens = text.startswith("\\left", a)
            add(a, b, "left", opens)
            if not opens:
                shut("left", None, ("env",))
        elif g == "money":
            top = next((out[k][KIND] for k in reversed(stack) if out[k][KIND] in _HARD), None)
            for a, b, kind in ((a, a + 1, "$"), (a + 1, b, "$")) if b - a == 2 and top == "$" else ((a, b, text[a:b]),):
                if top == "$$" and kind == "$":
                    continue
                add(a, b, kind, top != kind)
                if top == kind:
                    shut(kind, None, ())
                    top = None
        elif m[0] in _OPEN:
            add(a, b, _OPEN[m[0]], True)
        else:
            kind = _SHUT[m[0]]
            add(a, b, kind, False)
            shut(kind, None, ("env",) if kind in _HARD else _HARD)
    return out, stack


def _math(text, out, stack):
    """栈顶处是不是数学模式。\\text{…} 里面又回到文字。"""
    for k in reversed(stack):
        o = out[k]
        if o[KIND] in ("$", "$$", "\\[", "\\(", "left") or o[KIND] == "env" and plain(o[NAME]) in MATH:
            return True
        if o[KIND] == "{" and _TEXT_ARG.search(text, max(0, o[START] - 30), o[START]):
            return False
    return False


def scan(text):
    """全文的括号、$、环境记号，已两两配对。"""
    return _run(text)[0]


def touching(tokens, pos):
    """紧挨着 pos 的记号的下标，左边的在前。"""
    i = bisect_right(tokens, pos, key=lambda t: t[START]) - 1
    return [k for k in (i - 1, i) if k >= 0 and tokens[k][START] <= pos <= tokens[k][END]]


def paragraph(text, pos):
    """pos 所在段落的开头。"""
    at = max(0, pos - 20000)
    for m in re.compile(r"\n[ \t]*(?=\n)").finditer(text, at, pos):
        at = m.end()
    return at


def in_math(text, pos):
    """pos 处是不是数学模式。返回所在的记号种类，不是则返回 None。"""
    part = text[paragraph(text, pos):pos]
    out, stack = _run(part)
    if not _math(part, out, stack):
        return None
    return next(out[k][KIND] for k in reversed(stack) if out[k][KIND] in _HARD and out[k][KIND] != "{")


def balanced(text, pos, length=1):
    """pos 处的右括号已经有主，而且外面也不缺右括号：这时再输入一个就是多余的。"""
    tokens = scan(text)
    i = bisect_right(tokens, pos, key=lambda t: t[START]) - 1
    if i < 0 or tokens[i][START] != pos or tokens[i][END] != pos + length or tokens[i][MATE] is None or tokens[i][OPENS]:
        return False
    kind, first = tokens[i][KIND], paragraph(text, pos)
    return not any(t[KIND] == kind and t[OPENS] and t[MATE] is None and first <= t[START] < pos for t in tokens[:i])


def unclosed(text, name, pos):
    """pos 处的 \\begin{name} 还缺不缺 \\end：自己没配上，或者抢走了外层同名环境的。"""
    return any(t[KIND] == "env" and t[OPENS] and t[NAME] == name and t[MATE] is None and t[START] <= pos for t in scan(text))


def commented(before):
    """光标前面这半行里有没有 %。"""
    return re.match(r"(?:[^%\\]|\\.)*%", before) is not None


def escaped(before):
    """紧挨着光标的是不是一个还没写完的反斜杠。"""
    return (len(before) - len(before.rstrip("\\"))) % 2 == 1


_SIZED = re.compile(r"\\(left|[bB]igg?l?)\s*(\\?)$")
_ROOM = re.compile(r"$|[\s)\]}.,;:!?'\"&%]|\\[\])}\\]|\\right(?![A-Za-z])|\\[bB]igg?r?(?![A-Za-z])")


def closer(before, c):
    """在 before 之后输入 c，应该自动补上的另一半。"""
    slash = "\\" if escaped(before) else ""
    m = _SIZED.search(before)
    if m and m[2] == slash:
        other = "right" if m[1] == "left" else m[1][:-1] + "r" if m[1].endswith("l") else m[1]
        end = {"(": ")", "[": "]", "{": "}", "|": "|", "<": ">"}[c] if not slash or c in "{|" else None
        if end and (slash or c != "{"):
            return f"\\{other}{slash}{end}"
    return slash + {"(": ")", "[": "]", "{": "}"}[c] if c in "([{" else None


# ---------------------------------------------------------------- 词

_CJK = "\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff"
_WORD = re.compile(rf"""
    \\(?:[A-Za-z@]+(?:\*(?=[{{\[]))?|.)
  | [{_CJK}]+
  | (?:(?![{_CJK}])[^\W_])+(?:['’](?:s|t|re|ve|ll|d|m)\b)?
  | \s+
  | [{{}}\[\]()$&^_]
  | ([^\w\s])\1*
  | .
""", re.X)
_ARG = re.compile(r"\\(?:[A-Za-z]*ref|label|[A-Za-z]*cite[A-Za-z]*|begin|end|input|include|includegraphics|bibliography|bibitem|"
                  r"usepackage|documentclass)\*?\s*(?:\[[^\]]*\]\s*)*\{([^{}]*)\}")


def before_word(line, col):
    """往左一个词，落在哪一列。"""
    spaces = False
    for a, b in reversed([m.span() for m in _WORD.finditer(line)]):
        if a < col:
            if line[a:b].isspace() and a > 0 and not spaces:
                spaces, col = True, a
                continue
            return a
    return 0


def after_word(line, col, delete=False):
    """往右一个词，落在哪一列。删除时，从空格开始就连同后面的词一起算。"""
    spans = [m.span() for m in _WORD.finditer(line) if m.end() > col]
    if not spans:
        return len(line)
    at_space = line[spans[0][0]:spans[0][1]].isspace()
    if at_space:
        return spans[1][1] if delete and len(spans) > 1 else spans[0][1]
    return spans[1][1] if len(spans) > 1 and line[spans[1][0]:spans[1][1]].isspace() else spans[0][1]


def word_at(line, col):
    """双击第 col 个字符时选中的范围。标签、文献、环境名和文件名整个选中。"""
    if not line:
        return 0, 0
    col = min(col, len(line) - 1)
    for m in _ARG.finditer(line):
        if m.start(1) <= col < m.end(1):
            a = line.rfind(",", m.start(1), col) + 1 or m.start(1)
            b = line.find(",", col, m.end(1))
            b = m.end(1) if b < 0 else b
            part = line[a:b]
            if part.strip() and line[col] != ",":
                return a + len(part) - len(part.lstrip()), b - len(part) + len(part.rstrip())
    return next(m.span() for m in _WORD.finditer(line) if m.end() > col)


# ---------------------------------------------------------------- 补全的词库

_PLAIN = """alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda mu nu xi pi varpi rho varrho sigma varsigma
tau upsilon phi varphi chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega
le leq ge geq ne neq equiv approx sim simeq cong propto ll gg prec succ preceq succeq subset supset subseteq supseteq subsetneq in notin ni
mid nmid parallel perp vdash models asymp doteq lesssim gtrsim leqslant geqslant coloneqq
pm mp times div cdot cdots ldots dots vdots ddots ast star circ bullet cap cup sqcap sqcup vee wedge setminus oplus ominus otimes odot
sum prod int iint iiint oint coprod bigcap bigcup bigvee bigwedge bigoplus bigotimes bigsqcup
to gets mapsto leftarrow rightarrow leftrightarrow Leftarrow Rightarrow Leftrightarrow longrightarrow longleftarrow longmapsto
Longrightarrow Longleftarrow Longleftrightarrow hookrightarrow uparrow downarrow updownarrow nearrow searrow rightharpoonup rightleftharpoons
implies impliedby iff forall exists nexists neg land lor top bot emptyset varnothing infty partial nabla ell hbar Re Im aleph angle triangle
square blacksquare prime dagger ddagger lfloor rfloor lceil rceil langle rangle lvert rvert lVert rVert vert Vert backslash
sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh exp log ln lg min max inf sup lim liminf limsup argmin argmax det dim ker deg gcd hom Pr
left right middle big Big bigg Bigg bigl bigr Bigl Bigr biggl biggr Biggl Biggr quad qquad displaystyle textstyle scriptstyle limits nolimits
centering raggedright noindent indent newline newpage clearpage pagebreak linebreak bigskip medskip smallskip hfill vfill hline toprule midrule
bottomrule tableofcontents maketitle appendix item par qed qedhere nonumber notag newblock LaTeX TeX textwidth linewidth columnwidth textheight
tiny scriptsize footnotesize small normalsize large Large LARGE huge Huge bfseries itshape ttfamily rmfamily sffamily
textbackslash textasciitilde textbar textless textgreater copyright today protect""".split()
_ONE = """begin end label ref eqref cref Cref autoref pageref nameref cite citep citet citeauthor citeyear parencite textcite
section subsection subsubsection paragraph subparagraph chapter part title author date thanks caption footnote footnotemark footnotetext
text textbf textit texttt textrm textsf textsc textsl textup textnormal emph underline mbox fbox url path
mathbb mathbf mathcal mathfrak mathit mathrm mathsf mathtt mathscr boldsymbol bm operatorname
hat widehat bar overline tilde widetilde vec dot ddot check breve acute grave overbrace underbrace overrightarrow
sqrt pmod bmod mathop mathbin mathrel phantom hphantom vphantom smash boxed cancel tag intertext substack
hspace vspace input include includegraphics usepackage documentclass bibliography bibliographystyle bibitem addbibresource
newtheorem theoremstyle pagestyle thispagestyle""".split()
_TWO = """frac dfrac tfrac cfrac binom dbinom tbinom overset underset stackrel href texorpdfstring textcolor newcommand renewcommand
providecommand DeclareMathOperator setlength addtolength setcounter addtocounter raisebox resizebox scalebox parbox xrightarrow""".split()
BUILTIN = {**dict.fromkeys(_PLAIN, 0), **dict.fromkeys(_ONE, 1), **dict.fromkeys(_TWO, 2), "xrightarrow": 1, "newenvironment": 3, "multicolumn": 3}
ENVS = """equation equation* align align* aligned gather gather* multline multline* split cases pmatrix bmatrix vmatrix Vmatrix matrix array
theorem lemma proposition corollary definition remark example proof itemize enumerate description figure figure* table table* tabular tabularx
center flushleft flushright quote quotation abstract minipage verbatim lstlisting tikzpicture algorithm algorithmic subequations
appendices thebibliography document""".split()
ENV_ARGS = {"tabular": 1, "tabularx": 2, "array": 1, "minipage": 1, "thebibliography": 1, "alignat": 1, "alignat*": 1, "alignedat": 1, "multicols": 1}

_DEF = re.compile(r"""\\(?:
    (?:re)?newcommand\*?|providecommand\*?|DeclareRobustCommand\*?) \s*\{?\\(?P<name>[A-Za-z@]+)\}? \s*(?:\[(?P<n>\d)\]\s*(?P<opt>\[[^\]]*\])?)? \s*(?P<body>\{)?
  | \\DeclareMathOperator\*? \s*\{?\\(?P<op>[A-Za-z@]+)\}? \s*(?P<opbody>\{)?
  | \\DeclarePairedDelimiter \s*\{?\\(?P<delim>[A-Za-z@]+)\}?
  | \\def\s*\\(?P<def>[A-Za-z@]+) (?P<hash>(?:\#\d)*)
  | \\New(?:Expandable)?DocumentCommand \s*\{?\\(?P<doc>[A-Za-z@]+)\}? \s*\{(?P<spec>(?:[^{}]|\{[^{}]*\})*)\}
  | \\let\s*\\(?P<let>[A-Za-z@]+)
""", re.X)
_DEF_ENV = re.compile(r"\\(?:(?:re)?newenvironment|newtheorem|NewDocumentEnvironment|newtcolorbox|declaretheorem)\*?\s*(?:\[[^\]]*\]\s*)?\{([^{}]+)\}")
_USE = re.compile(r"\\([A-Za-z]+)(\*?\s*\{)?")
Item = namedtuple("Item", "name detail args")  # args 为花括号参数的个数


def _short(s, n=52):
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


def defined(text):
    """文稿里自己定义的命令：{名字: Item}。"""
    out, text = {}, core._uncomment(text)
    for m in _DEF.finditer(text):
        name = m["name"] or m["op"] or m["delim"] or m["def"] or m["doc"] or m["let"]
        n = int(m["n"] or 0) - bool(m["opt"]) if m["name"] else 1 if m["delim"] else len(m["hash"]) // 2 if m["def"] else \
            len(re.findall("m", re.sub(r"\{[^{}]*\}", "", m["spec"]))) if m["doc"] else 0
        body = "body" if m["body"] else "opbody" if m["opbody"] else None
        end = body and core._group(text, m.start(body))
        out[name] = Item(name, _short(text[m.end(body):end - 1], 36) if end else "", n)
    return out


def commands(texts, typing=None):
    """命令清单，按用得多少排。typing 是正在输入、还没写完的那个词，不算用过。"""
    own, used, braces = {}, Counter(), Counter()
    for text in texts:
        own.update(defined(text))
        for m in _USE.finditer(text):
            used[m[1]] += 1
            braces[m[1]] += bool(m[2])
    if typing:
        used[typing] -= 1
    out = []
    for name in {*own, *BUILTIN, *(n for n, k in used.items() if k > 0 and len(n) > 1)}:
        item = own.get(name) or Item(name, core._GREEK.get(name, ""), BUILTIN.get(name, int(braces[name] * 2 > used[name] > 0)))
        out.append((-used[name], name not in own, name.lower(), name, item))
    return [o[-1] for o in sorted(out)]


def environments(texts, typing=None):
    """环境清单，按用得多少排。"""
    own, used = [], Counter()
    for text in texts:
        text = core._uncomment(text)
        own += _DEF_ENV.findall(text)
        used.update(re.findall(r"\\begin\{([^{}\n]+)\}", text))
    if typing:
        used[typing] -= 1
    names = list(dict.fromkeys([*own, *ENVS, *(n for n, k in used.items() if k > 0)]))
    return [Item(n, "", ENV_ARGS.get(n, 0)) for n in sorted(names, key=lambda n: -used[n])]


_LABEL = re.compile(r"\\(?P<edge>begin|end)\{(?P<env>[^{}\n]*)\}(?:\[(?P<title>[^\]]*)\])?|\\label\{(?P<label>[^{}\n]+)\}"
                    r"|\\(?:part|chapter|(?:sub)*section|(?:sub)?paragraph)\*?\s*(?:\[[^\]]*\]\s*)?(?P<head>\{)|\\caption\s*(?:\[[^\]]*\]\s*)?(?P<cap>\{)")


def labels(text):
    """文稿里的 \\label：[(标签, 环境名, 内容摘要)]。"""
    text, out, stack, head = core._uncomment(text), [], [], ""
    for m in _LABEL.finditer(text):
        if m["edge"] == "begin":
            stack.append([m["env"], m["title"] or "", m.end()])
        elif m["edge"]:
            while stack and stack.pop()[0] != m["env"]:
                pass
        elif m["head"] or m["cap"]:
            at = m.start("head" if m["head"] else "cap")
            title = core.plain_title(text[at + 1:(core._group(text, at) or at + 2) - 1])
            if m["cap"] and stack:
                stack[-1][1] = title
            elif m["head"]:
                head = title
        else:
            env, title, at = next((s for s in reversed(stack) if s[0] != "document"), ("", head, 0))
            if not title and env:  # 公式或没有名字的定理：摘一段内容
                body = text[at:at + 400].split("\\end{" + env + "}")[0]
                title = re.sub(r"\\label\{[^{}]*\}|\\(?:begin|end)\{[^{}]*\}|\\q?quad|\\nonumber|[&~]", " ", body)
            out.append((m["label"], env or "标题", _short(title)))
    return out


def cites(text, bib=False):
    """\\bibitem 或 .bib 文件里的文献：[(名字, 说明)]。"""
    if not bib:
        text = core._uncomment(text)
        found = [(m[1], text[m.end():m.end() + 400].split("\\bibitem")[0].split("\\end{")[0])
                 for m in re.finditer(r"\\bibitem\s*(?:\[(?:[^\[\]]|\[[^\]]*\])*\]\s*)?\{([^{}]+)\}", text)]
        return [(k, _short(re.sub(r"\\newblock|\\[A-Za-z]+|[{}~]", " ", s))) for k, s in found]
    out, starts = [], list(re.finditer(r"@(\w+)\s*[{(]\s*([^,\s{}]+)\s*,", text))
    for m, after in zip(starts, [*starts[1:], None]):
        if m[1].lower() in ("string", "comment", "preamble"):
            continue
        body = text[m.end():after.start() if after else len(text)]
        field = lambda k: (re.search(rf"\b{k}\s*=\s*[{{\"]+(.+?)[}}\"]+\s*(?:,|\}}|$)", body, re.I | re.S) or ["", ""])[1]
        out.append((m[2], _short(re.sub(r"[{}]", "", f"{field('author').split(' and ')[0]} {field('year')} {field('title')}"))))
    return out


_WANT = [
    ("cite", re.compile(r"\\[A-Za-z]*cite[A-Za-z]*\*?\s*(?:\[[^\]]*\]\s*)*\{(?:[^{}]*,)?\s*([^{},\s]*)$")),
    ("eqref", re.compile(r"\\eqref\s*\{(?:[^{}]*,)?\s*([^{},]*)$")),
    ("ref", re.compile(r"\\(?!href)[A-Za-z]*ref\*?\s*\{(?:[^{}]*,)?\s*([^{},]*)$")),
    ("env", re.compile(r"\\begin\{([^{}\\]*)$")),
    ("end", re.compile(r"\\end\{([^{}\\]*)$")),
    ("command", re.compile(r"\\([A-Za-z]*)$")),
]


def wanted(before):
    """光标前的内容需要哪种补全：(种类, 已输入部分的起始列)。"""
    if commented(before):
        return None
    for kind, pattern in _WANT:
        m = pattern.search(before)
        if m and not (kind == "command" and not escaped(before[:m.start() + 1])):
            return kind, m.start(1)
    return None


def match(items, typed, anywhere=False):
    """按已输入的部分筛选：完全相同的在最前，其次大小写相符的开头，再次忽略大小写；anywhere 时中间出现也算。"""
    low, ranked = typed.lower(), []
    for n, item in enumerate(items):
        name = item.name
        rank = 0 if name == typed and typed else 1 if name.startswith(typed) else 2 if name.lower().startswith(low) else \
            3 if anywhere and low in name.lower() else None
        if rank is not None:
            ranked.append((rank, n, item))
    return [r[2] for r in sorted(ranked, key=lambda r: r[:2])][:80]


# ---------------------------------------------------------------- 接到编辑框上

class Typing:
    """编辑框的按键处理。界面同时只显示一个编辑框，切换文件时调用 reset。"""

    ROWS = 8

    def __init__(self, app):
        self.app, self.timer, self.pair_timer, self.popup, self.waiting = app, None, None, None, None
        self.read = {}            # 其他文件的内容：{路径: (修改时间, 大小, 内容)}
        self.scanned = None       # 最近一次配对的结果：(全文, 记号)
        self.copied_line = None   # 没有选区时复制的整行
        self.serial = 0
        root = app.root
        for seq in ("<KeyPress>", "<KeyRelease>", "<ButtonPress-1>", "<ButtonRelease-1>", "<B1-Motion>"):
            root.bind_class("YuegaoBefore", seq, lambda e: self.look_soon())
        root.bind_class("YuegaoAfter", "<KeyPress>", self.after_key)
        self.reset()

    def reset(self):
        self.autos, self.stops = [], []   # 自动补上的右括号 [(标记, 内容)]；补全后 Tab 依次跳到的位置
        self.link = None                  # 正在改环境名：两边原来共同的名字
        self.marked = None                # 已画出的配对高亮
        self.line_shown = None
        self.dismissed = self.asking = None
        self.word = None                  # 双击后拖动时，最先选中的那个词
        self.close()

    @property
    def t(self):
        return self.app.text

    def attach(self, t):
        t.bindtags(("YuegaoBefore", *t.bindtags()[:2], "YuegaoAfter", *t.bindtags()[2:]))
        for tag, opts in (("pair", {"background": "#cfe3d4"}), ("lonely", {"background": "#f7c4bf"})):
            t.tag_configure(tag, **opts)
            t.tag_lower(tag, "error")  # 查找结果和定位高亮盖在它上面
        t.tag_configure("line", background="#f3f6fa")
        t.tag_lower("line")
        t.tag_raise("sel")

        def on(seqs, act, *args):
            for seq in seqs.split():
                t.bind(seq, lambda e: self.run(act, e, *args))
        on("<KeyPress>", self.on_key)
        on("<BackSpace>", self.on_backspace)
        on("<Control-BackSpace>", self.on_delete_word, -1)
        on("<Control-Delete>", self.on_delete_word, 1)
        on("<Return> <KP_Enter>", self.on_return)
        on("<Tab>", self.on_tab, 1)
        on("<Shift-Tab>", self.on_tab, -1)
        on("<Control-slash> <Control-KP_Divide>", self.on_comment)
        on("<Control-b> <Control-B>", self.on_style, "textbf")
        on("<Control-i> <Control-I>", self.on_style, "emph")
        on("<Alt-Up>", self.on_move_lines, -1)
        on("<Alt-Down>", self.on_move_lines, 1)
        on("<Shift-Alt-Up>", self.on_copy_lines, -1)
        on("<Shift-Alt-Down>", self.on_copy_lines, 1)
        on("<Control-Shift-K> <Control-Shift-k>", self.on_delete_lines)
        on("<<Cut>>", self.on_copy, True)
        on("<<Copy>>", self.on_copy, False)
        on("<<Paste>>", self.on_paste)
        for seq, act, args in (("<<PrevWord>>", self.on_word, (-1, False)), ("<<NextWord>>", self.on_word, (1, False)),
                               ("<<SelectPrevWord>>", self.on_word, (-1, True)), ("<<SelectNextWord>>", self.on_word, (1, True)),
                               ("<<PrevChar>>", self.on_char, ("sel.first",)), ("<<NextChar>>", self.on_char, ("sel.last",)),
                               ("<<LineStart>>", self.on_home, (False,)), ("<<SelectLineStart>>", self.on_home, (True,)),
                               ("<<PrevLine>>", self.on_arrow, (-1,)), ("<<NextLine>>", self.on_arrow, (1,)),
                               ("<Control-m>", self.on_jump, ()), ("<Control-M>", self.on_jump, ()), ("<Escape>", self.on_escape, ()),
                               ("<Double-Button-1>", self.on_double, ()), ("<B1-Motion>", self.on_drag, ())):
            t.bind(seq, lambda e, act=act, args=args: act(e, *args))  # 只移动光标的，只读时也能用
        t.bind("<FocusOut>", lambda e: self.close(), add="+")

    def run(self, act, e, *args):
        """会改内容的按键。只读时交给编辑框自己处理（它会忽略）。"""
        return None if str(self.t["state"]) == "disabled" else act(e, *args)

    # ---- 位置与编辑

    @staticmethod
    def width(s):
        """编辑框里表情等字符占两个位置。"""
        return len(s) + sum(c > "\uffff" for c in s)

    def here(self, at="insert"):
        """at 所在的行号、整行内容、列。"""
        t = self.t
        n = int(t.index(at).split(".")[0])
        return n, t.get(f"{n}.0", f"{n}.end"), len(t.get(f"{n}.0", at))

    def spot(self, text, pos):
        """全文第 pos 个字符在编辑框里的位置。"""
        n, start = text.count("\n", 0, pos), text.rfind("\n", 0, pos) + 1
        return f"{n + 1}.{self.width(text[start:pos])}"

    def offset(self, at="insert"):
        return len(self.t.get("1.0", at))

    def chosen(self):
        return self.t.tag_ranges("sel")

    def last_line(self):
        return int(self.t.index("end-1c").split(".")[0])

    @contextmanager
    def step(self):
        """里面的改动合起来算撤销里的一步。"""
        t = self.t
        if not int(t["autoseparators"]):  # 已经在另一步里面
            yield t
            return
        t.edit_separator()
        t.configure(autoseparators=False)
        try:
            yield t
        finally:
            t.edit_separator()
            t.configure(autoseparators=True)
            t.see("insert")

    def select(self, a, b, cursor=None):
        """选中 a 到 b，光标在 cursor（默认在末尾），之后按 Shift+方向键能接着调整。"""
        t = self.t
        a, b, cursor = t.index(a), t.index(b), t.index(cursor or b)
        t.tag_remove("sel", "1.0", "end")
        if a != b:
            t.tag_add("sel", a, b)
        t.mark_set("insert", cursor)
        t.mark_set(t.tk.call("tk::TextAnchor", t), a if cursor != a else b)

    def go(self, at, extend=False):
        self.t.tk.call("tk::TextKeySelect" if extend else "tk::TextSetCursor", self.t, at)
        self.close()
        return "break"

    def done(self, typed=False):
        """自己处理完一次按键之后。"""
        self.mirror()
        if typed:
            self.suggest()
        else:
            self.close()
        self.look_soon()
        return "break"

    def after_key(self, e):
        """编辑框自己处理完普通按键之后。"""
        if str(self.t["state"]) == "disabled" or re.match(r"(Shift|Control|Alt|Caps|Num|Win|Super|Meta)_", e.keysym + "_"):
            return
        self.mirror()
        if e.char and e.char.isprintable() or e.keysym == "BackSpace" and self.asking:
            self.suggest()
        else:
            self.close()

    # ---- 配对高亮、当前行

    def look_soon(self):
        """当前行马上更新；配对要扫描全文，等按键停顿一下再算，连续打字时不拖慢。"""
        root = self.app.root
        if self.timer is None:
            self.timer = root.after(10, self.look)
        if self.pair_timer:
            root.after_cancel(self.pair_timer)
        self.pair_timer = root.after(50, self.look_pairs)

    def tokens(self):
        text = self.app.content()
        if not self.scanned or self.scanned[0] != text:
            self.scanned = text, scan(text)
        return self.scanned

    def look(self):
        """光标动过之后：标出当前行，收起过时的东西。"""
        self.timer = None
        t = self.t
        at = t.index("insert")
        n = int(at.split(".")[0])
        if [str(i) for i in t.tag_ranges("line")] != [f"{n}.0", t.index(f"{n + 1}.0")]:
            t.tag_remove("line", "1.0", "end")
            t.tag_add("line", f"{n}.0", f"{n + 1}.0")
        if self.line_shown != n:
            self.line_shown = n
            self.app.where.configure(text=f"第 {n} 行")
            self.app.tidy_soon()  # 行号也标出当前行
        for things in (self.autos, self.stops):  # 光标离开那一行，自动补的括号就当成普通括号
            for x in [x for x in things if not t.index(x[0]).startswith(f"{n}.")]:
                things.remove(x)
                t.mark_unset(x[0])
        if self.popup_open() and at != self.asked_at:
            self.close()

    def look_pairs(self):
        """标出光标处配对的括号，记下正在改的环境名。"""
        self.pair_timer = None
        t = self.t
        at, (_, line, col) = t.index("insert"), self.here()
        if self.link is not None and not (t.compare("link1", "<=", at) and t.compare(at, "<=", "link2")):
            self.link = None
        spans = []
        if not self.chosen() and any(m.lastgroup and m.start() <= col <= m.end() for m in _TOKEN.finditer(line)):
            text, tokens = self.tokens()
            pos = self.offset()
            near = [tokens[k] for k in touching(tokens, pos)]
            token = next((k for k in near if k[MATE] is not None), None)
            if token:
                mate = tokens[token[MATE]]
                spans = [("pair", self.spot(text, k[START]), self.spot(text, k[END])) for k in (token, mate)]
                if token[KIND] == "env" and token[OPENS] and self.link is None:
                    a, b = text.index("{", token[START]) + 1, text.index("{", mate[START]) + 1
                    size = len(token[NAME])
                    if a <= pos <= a + size:
                        for mark, p in (("link1", a), ("link2", a + size), ("link3", b), ("link4", b + size)):
                            t.mark_set(mark, self.spot(text, p))
                            t.mark_gravity(mark, "left" if mark in ("link1", "link3") else "right")
                        self.link = token[NAME]
            elif near and near[0][KIND] == "{":
                spans = [("lonely", self.spot(text, near[0][START]), self.spot(text, near[0][END]))]
        shown = spans and [*spans, t.index("end")]
        if shown != self.marked or spans and not t.tag_ranges(spans[0][0]):
            for tag in ("pair", "lonely"):
                t.tag_remove(tag, "1.0", "end")
            for tag, a, b in spans:
                t.tag_add(tag, a, b)
            self.marked = shown

    def mirror(self):
        """改了 \\begin{…} 里的名字，\\end{…} 跟着改；和这次按键算同一步撤销。"""
        if self.link is None:
            return
        t = self.t
        mine, theirs = t.get("link1", "link2"), t.get("link3", "link4")
        if mine == theirs:
            self.link = mine
        elif theirs != self.link or not re.fullmatch(r"[^\s{}\\%$]*", mine):
            self.link = None
        else:
            old = t["autoseparators"]
            t.configure(autoseparators=False)
            t.delete("link3", "link4")
            t.insert("link3", mine, "")
            t.configure(autoseparators=old)
            self.link = mine

    def on_jump(self, e):
        """跳到配对的另一半；不挨着括号时，跳到所在这一对的末尾。"""
        text, tokens = self.tokens()
        pos = self.offset()
        token = next((tokens[k] for k in touching(tokens, pos) if tokens[k][MATE] is not None), None)
        if token:
            to = tokens[token[MATE]][END]
        else:
            to = next((tokens[k[MATE]][END] for k in reversed(tokens) if k[START] < pos and k[OPENS] and k[MATE] is not None
                       and tokens[k[MATE]][START] >= pos), None)
        if to is None:
            self.app.say("光标不在任何一对括号里。", seconds=3)
            return "break"
        return self.go(self.spot(text, to))

    # ---- 移动与选择

    def on_word(self, e, way, extend):
        n, line, col = self.here()
        if way < 0:
            at = f"{n}.{self.width(line[:before_word(line, col)])}" if col else f"{n}.0-1c"
        else:
            at = f"{n}.{self.width(line[:after_word(line, col)])}" if col < len(line) else f"{n + 1}.0"
        return self.go(at, extend)

    def on_char(self, e, edge):
        if self.chosen():
            return self.go(self.t.index(edge))

    def on_home(self, e, extend):
        t = self.t
        n, line, col = self.here()
        first = f"{n}.{len(line) - len(line.lstrip())}" if line.strip() else f"{n}.0"
        start = t.index("insert display linestart")
        if t.compare(start, "!=", f"{n}.0") and t.compare(start, "!=", "insert"):  # 折行后的下半截，先到这一截的开头
            return self.go(start, extend)
        return self.go(f"{n}.0" if t.compare("insert", "==", first) else first, extend)

    def on_double(self, e):
        n, line, col = self.here(f"@{e.x},{e.y}")
        a, b = (f"{n}.{self.width(line[:k])}" for k in word_at(line, col))
        self.t.tk.eval("set tk::Priv(selectMode) word; set tk::Priv(mouseMoved) 0")
        self.select(a, b)
        self.word = a, b
        return "break"

    def on_drag(self, e):
        """双击后接着拖动，按词扩大选区。"""
        t = self.t
        if self.word and t.tk.eval("set tk::Priv(selectMode)") == "word" and 0 <= e.y < t.winfo_height():
            t.tk.eval(f"set tk::Priv(x) {e.x}; set tk::Priv(y) {e.y}")
            n, line, col = self.here(f"@{e.x},{e.y}")
            a, b = (f"{n}.{self.width(line[:k])}" for k in word_at(line, col))
            if t.compare(a, "<", self.word[0]):
                self.select(a, self.word[1], a)
            else:
                self.select(self.word[0], b if t.compare(b, ">", self.word[1]) else self.word[1])
            return "break"

    # ---- 输入

    def on_key(self, e):
        self.app.on_key(e)
        c = e.char
        if not c or e.state & 0x20000 and not e.state & 4:  # Alt+字母不输入文字
            return None
        if c in "{[($|<" and (self.chosen() and c in "{[($" or c != "|" and c != "<" or _SIZED.search(self.before())):
            return self.type_open(c)
        if c in ")]}|>":
            return self.type_shut(c)
        return None

    def before(self):
        return self.t.get("insert linestart", "insert")

    def after(self):
        return self.t.get("insert", "insert lineend")

    def type_open(self, c):
        t = self.t
        if self.chosen():
            return self.wrap(c)
        before, after = self.before(), self.after()
        if commented(before):
            return None
        if c in "|<" and self.over(before, after, c):
            return self.done()
        if c == "$":
            return self.type_money(before, after)
        if c == "{" and after.startswith("{}") and before.endswith("}"):  # \frac{a}|{}：走进已经有的空括号
            t.mark_set("insert", "insert+1c")
            return self.done()
        end = closer(before, c)
        text, pos = None, None
        if end and after[:1] == "$":
            text, pos = self.app.content(), self.offset()
        if not end or not (_ROOM.match(after) or text and in_math(text, pos)):
            return None
        if end in ("\\]", "\\)") and after.strip() and not _ROOM.match(after.strip()):
            return None
        if after.startswith(end) and not balanced(self.app.content(), self.offset(), len(end)):  # 正在补一个漏掉的左括号
            return None
        self.put_pair(c, end)
        return self.done(True)

    def put_pair(self, c, end):
        with self.step() as t:
            t.insert("insert", c + end, "")
            t.mark_set("insert", f"insert-{len(end)}c")
        self.serial += 1
        mark = f"auto{self.serial}"
        t.mark_set(mark, "insert")
        self.autos.append((mark, end))

    def type_money(self, before, after):
        if escaped(before):
            return None
        kind = in_math(self.app.content(), self.offset())
        if kind == "$" and after.startswith("$"):
            self.t.mark_set("insert", "insert+1c")
            return self.done()
        if kind or not _ROOM.match(after) or re.search(r"[\w$]$", before):
            return None
        self.put_pair("$", "$")
        return self.done()

    def auto(self):
        """紧挨着光标右边、自动补上的那个右括号。"""
        t = self.t
        for mark, end in reversed(self.autos):
            if t.compare(mark, "==", "insert") and t.get("insert", f"insert+{len(end)}c") == end:
                return mark, end
        return None

    def over(self, before, after, c):
        """右边已经有这个右括号时直接跳过；手打的 \\right) 等也认得。返回是否处理了。"""
        t, auto = self.t, self.auto()
        if auto:
            mark, end = auto
            typed = before + c
            if typed.endswith(end) and (len(end) > 1 or not escaped(before)):
                with self.step():
                    if len(end) > 1:
                        t.delete(f"insert-{len(end) - 1}c", "insert")
                    t.mark_set("insert", f"insert+{len(end)}c")
                return True
            lead = end[:-1]
            swap = c in ")]" and end[-1] in ")]" and c != end[-1]  # [0,1) 这样的区间：换掉自动补的那个
            if swap and (typed.endswith(lead + c) if lead not in ("", "\\") else not lead and not escaped(before)
                         and in_math(self.app.content(), self.offset())):
                with self.step():
                    if lead:
                        t.delete(f"insert-{len(lead)}c", "insert")
                    t.delete("insert", f"insert+{len(end)}c")
                    t.insert("insert", lead + c, "")
                return True
        if c in ")]}" and after.startswith(c) and not escaped(before) and balanced(self.app.content(), self.offset()):
            t.mark_set("insert", "insert+1c")
            return True
        return False

    def type_shut(self, c):
        if self.chosen():
            return None
        before = self.before()
        if commented(before) or not self.over(before, self.after(), c):
            return None
        return self.done()

    def wrap(self, c):
        """用一对括号包住选中的文字。"""
        a, b = self.t.index("sel.first"), self.t.index("sel.last")
        before = self.t.get(f"{a} linestart", a)
        end = ("" if escaped(before) else "$") if c == "$" else closer(before, c)
        if not end:
            return None
        self.surround(a, b, c, end)
        return self.done()

    def surround(self, a, b, left, right):
        with self.step() as t:
            t.insert(b, right, "")
            t.insert(a, left, "")
            t.mark_set("first", f"{a}+{len(left)}c")
            t.mark_set("last", b if a.split(".")[0] != b.split(".")[0] else f"{b}+{len(left)}c")
            self.select("first", "last")

    def on_backspace(self, e):
        self.app.on_key(e)
        return self.drop_pair()

    def drop_pair(self):
        """在一对空括号里退格，两边一起删。"""
        if self.chosen():
            return None
        t, before, after = self.t, self.before(), self.after()
        left = {")": "(", "]": "[", "}": "{", "$": "$", "|": "|", ">": "<"}
        auto = self.auto()
        end = None
        if auto and before.endswith(left[auto[1][-1]]):
            end = auto[1]
        elif before and after and left.get(after[0]) == before[-1] and not escaped(before[:-1]):
            if in_math(self.app.content(), self.offset()) == "$" if after[0] == "$" else balanced(self.app.content(), self.offset()):
                end = after[0]
        if not end:
            return None
        with self.step():
            t.delete("insert", f"insert+{len(end)}c")
            t.delete("insert-1c", "insert")
        return self.done()

    def on_delete_word(self, e, way):
        self.app.on_key(e)
        t = self.t
        if self.chosen():
            with self.step():
                t.delete("sel.first", "sel.last")
            return self.done()
        if way < 0 and self.drop_pair():
            return "break"
        n, line, col = self.here()
        if way < 0:
            a, b = f"{n}.{self.width(line[:before_word(line, col)])}" if col else "insert-1c", "insert"
        elif col < len(line):
            a, b = "insert", f"{n}.{self.width(line[:after_word(line, col, True)])}"
        else:
            below = t.get(f"{n + 1}.0", f"{n + 1}.end")
            a, b = "insert", f"{n + 1}.{len(below) - len(below.lstrip())}"
        if way < 0 and n == 1 and not col or way > 0 and t.compare("insert", "==", "end-1c"):
            return "break"
        with self.step():
            t.delete(a, b)
        return self.done()

    # ---- 回车与 Tab

    def on_return(self, e):
        self.app.on_key(e)
        if self.popup_open() and self.accept(enter=True):
            return "break"
        with self.step():
            self.new_line(e.state & 1)
        return self.done()

    def new_line(self, simple):
        """换行并保持缩进。simple（按着 Shift）时不补 \\end 和 \\item。"""
        t = self.t
        if self.chosen():
            t.delete("sel.first", "sel.last")
        before, after = self.before(), self.after()
        indent = re.match(r"[ \t]*", before)[0]
        if not simple and not commented(before):
            if self.fill_env(before, after, indent):
                return
            if before.endswith("\\[") and escaped(before[:-1]) and after.strip() == "\\]":
                return self.open_block(indent, "\\]", "  ")
            item = re.match(r"([ \t]*)\\item(?![A-Za-z])[ \t]*(\[[^\]]*\])?(.*)", before)
            if item and not after.strip():
                return self.next_item(item, indent)
        if before.strip() and after.strip():  # 断开的后半句不留多余空格
            t.delete("insert", f"insert+{len(after) - len(after.lstrip())}c")
        t.insert("insert", "\n" + indent, "")

    def open_block(self, indent, end, inner, item=""):
        """光标后面换成：空出一行放光标，下一行是 end。"""
        with self.step() as t:
            t.delete("insert", "insert lineend")
            t.insert("insert", f"\n{indent}{inner}{item}", "")
            t.mark_set("spot", "insert")
            t.mark_gravity("spot", "left")
            t.insert("insert", f"\n{indent}{end}", "")
            t.mark_set("insert", "spot")

    def fill_env(self, before, after, indent):
        """光标在 \\begin{…} 之后（参数和 \\label 也算）时回车：缺 \\end 就补上，正文缩进。"""
        t, rest = self.t, after.strip()
        if rest == "}":  # 停在自动补的右括号前面
            before, rest, step = before + "}", "", 1
        else:
            step = 0
        m = re.search(r"\\begin\{([^{}]+)\}(?:\s*(?:\\label\{[^{}]*\}|\[[^\]]*\]|\{[^{}]*\}))*\s*$", before)
        if not m or not escaped(before[:m.start() + 1]) or rest not in ("", f"\\end{{{m[1]}}}"):
            return False
        name = m[1]
        inner = "  " if plain(name) in INDENTED else ""
        missing = not rest and unclosed(self.app.content(), name, self.offset())
        item = "\\item " if name in LISTS else ""
        if step:
            t.mark_set("insert", "insert+1c")
        if rest or missing:
            self.open_block(indent, f"\\end{{{name}}}", inner, item)
        else:
            with self.step():
                t.insert("insert", "\n" + indent + inner, "")
        return True

    def next_item(self, item, indent):
        t = self.t
        n = self.here()[0]
        if item[3].strip() or (item[2] or "[]")[1:-1].strip():
            with self.step():
                t.insert("insert", f"\n{indent}\\item" + ("[]" if item[2] else " "), "")
                if item[2]:
                    t.mark_set("insert", "insert-1c")
            return
        with self.step():  # 空条目再回车：结束列表
            if re.match(r"\s*\\end\{", t.get(f"{n + 1}.0", f"{n + 1}.end")):
                t.delete(f"{n}.0", f"{n + 1}.0")
                outer = re.match(r"[ \t]*", t.get(f"{n}.0", f"{n}.end"))[0]
                if n == self.last_line() or t.get(f"{n + 1}.0", f"{n + 1}.end").strip():
                    t.insert(f"{n}.end", "\n" + outer, "")
                t.mark_set("insert", f"{n + 1}.end")
            else:
                t.delete(f"{n}.0", f"{n}.end")
                t.insert(f"{n}.0", indent, "")

    def on_tab(self, e, way):
        self.app.on_key(e)
        t = self.t
        if way > 0 and self.popup_open():
            self.accept()
            return "break"
        if way > 0 and not self.chosen():
            for stop in list(self.stops):
                self.stops.remove(stop)
                if t.compare(stop[0], ">", "insert") and t.compare(stop[0], "<=", "insert lineend"):
                    t.mark_set("insert", stop[0])
                    return self.done()
            with self.step():
                t.insert("insert", "  ", "")
            return self.done()
        a, b = self.rows()
        with self.step():
            for n in range(a, b + 1):
                line = t.get(f"{n}.0", f"{n}.end")
                if way < 0:
                    t.delete(f"{n}.0", f"{n}.{len(re.match(r'\t| \t| {0,2}', line)[0])}")
                elif line.strip():
                    t.insert(f"{n}.0", "  ", "")
            if self.chosen():
                self.select(f"{a}.0", f"{b}.end")
        return self.done()

    # ---- 整行操作

    def rows(self):
        """选区涉及的行；没有选区就是当前行。"""
        t = self.t
        if not self.chosen():
            n = self.here()[0]
            return n, n
        a, (b, col) = int(t.index("sel.first").split(".")[0]), map(int, t.index("sel.last").split("."))
        return a, b - 1 if col == 0 and b > a else b

    def on_comment(self, e):
        t = self.t
        a, b = self.rows()
        lines = {n: t.get(f"{n}.0", f"{n}.end") for n in range(a, b + 1)}
        busy = {n: s for n, s in lines.items() if s.strip()} or lines
        off = all(s.lstrip().startswith("%") for s in busy.values())
        col = min(len(s) - len(s.lstrip()) for s in busy.values())
        with self.step():
            for n, s in busy.items():
                if off:
                    m = re.match(r"\s*(% ?)", s)
                    t.delete(f"{n}.{m.start(1)}", f"{n}.{m.end(1)}")
                else:
                    t.insert(f"{n}.{col}", "% ", "")
            if self.chosen():
                self.select(f"{a}.0", f"{b}.end")
        return self.done()

    def on_style(self, e, name):
        """给选中的文字加上 \\textbf{} 等；已经加过的则去掉。"""
        t, left = self.t, f"\\{name}{{"
        if not self.chosen():
            with self.step():
                t.insert("insert", left + "}", "")
                t.mark_set("insert", "insert-1c")
            return self.done()
        chosen = t.get("sel.first", "sel.last")
        a = t.index(f"sel.first+{len(chosen) - len(chosen.lstrip())}c")
        b = t.index(f"sel.last-{len(chosen) - len(chosen.rstrip())}c")
        if not chosen.strip():
            return "break"
        if t.compare(a, ">=", f"1.{len(left)}") and t.get(f"{a}-{len(left)}c", a) == left and t.get(b, f"{b}+1c") == "}":
            with self.step():
                t.delete(b, f"{b}+1c")
                t.delete(f"{a}-{len(left)}c", a)
        else:
            self.surround(a, b, left, "}")
        return self.done()

    def corners(self):
        """光标和选区的行列，整行搬动之后按新行号放回去。"""
        t = self.t
        split = lambda i: tuple(map(int, t.index(i).split(".")))
        return split("insert"), (split("sel.first"), split("sel.last")) if self.chosen() else None

    def put_back(self, corners, down):
        cursor, sel = corners
        at = lambda c: f"{c[0] + down}.{c[1]}"
        if sel:
            self.select(at(sel[0]), at(sel[1]), at(cursor))
        else:
            self.t.mark_set("insert", at(cursor))

    def on_move_lines(self, e, way):
        a, b = self.rows()
        if way < 0 and a == 1 or way > 0 and b == self.last_line():
            return "break"
        corners = self.corners()
        with self.step() as t:
            if way < 0:
                other = t.get(f"{a - 1}.0", f"{a - 1}.end")
                t.delete(f"{a - 1}.0", f"{a}.0")
                t.insert(f"{b - 1}.end", "\n" + other, "")
            else:
                other = t.get(f"{b + 1}.0", f"{b + 1}.end")
                t.delete(f"{b}.end", f"{b + 1}.end")
                t.insert(f"{a}.0", other + "\n", "")
            self.put_back(corners, way)
        return self.done()

    def on_copy_lines(self, e, way):
        a, b = self.rows()
        corners = self.corners()
        with self.step() as t:
            t.insert(f"{b}.end", "\n" + t.get(f"{a}.0", f"{b}.end"), "")
            self.put_back(corners, b - a + 1 if way > 0 else 0)
        return self.done()

    def on_delete_lines(self, e):
        a, b = self.rows()
        col = self.here()[2]
        with self.step() as t:
            self.remove_lines(a, b)
            n = min(a, self.last_line())
            t.mark_set("insert", f"{n}.{min(col, len(t.get(f'{n}.0', f'{n}.end')))}")
        return self.done()

    def remove_lines(self, a, b):
        t = self.t
        t.tag_remove("sel", "1.0", "end")
        if b < self.last_line():
            t.delete(f"{a}.0", f"{b + 1}.0")
        else:
            t.delete(f"{a}.0-1c" if a > 1 else "1.0", f"{b}.end")

    def on_copy(self, e, cut):
        """没有选区时复制、剪切整行。"""
        if self.chosen():
            self.copied_line = None
            return None
        t = self.t
        n, line, _ = self.here()
        self.copied_line = line + "\n"
        t.clipboard_clear()
        t.clipboard_append(self.copied_line)
        if cut:
            with self.step():
                self.remove_lines(n, n)
        return self.done()

    def on_paste(self, e):
        """粘贴刚才复制的整行时，插在当前行上面，不把这一行拆开。"""
        self.close()
        self.look_soon()
        t = self.t
        try:
            whole = self.copied_line and not self.chosen() and t.clipboard_get() == self.copied_line
        except tk.TclError:
            whole = False
        if not whole:
            return None
        with self.step():
            n = self.here()[0]
            t.insert(f"{n}.0", self.copied_line, "")
            if t.compare("insert", "<", f"{n + 1}.0"):  # 原来就在行首时，光标也留在原来那一行
                t.mark_set("insert", f"{n + 1}.0")
        return "break"

    # ---- 自动补全

    def files(self):
        """和当前文件同属一篇文稿的其他文件的内容。读过的只在变化后重读。"""
        app, out = self.app, []
        for path in dict.fromkeys(str(p) for p in (app.main, *app.watcher.inputs) if p):
            if not core.same_file(path, app.path):
                out.append(self.load(path))
        return [s for s in out if s]

    def load(self, path):
        try:
            s = os.stat(path)
            old = self.read.get(path)
            if not old or old[:2] != (s.st_mtime_ns, s.st_size):
                if s.st_size > 4_000_000:
                    return ""
                old = self.read[path] = s.st_mtime_ns, s.st_size, core.DiskText(Path(path).read_bytes()).text
            return old[2]
        except (OSError, UnicodeDecodeError):
            return ""

    def collect(self, kind, typed):
        """这一种补全的全部候选。"""
        text, others = self.app.content(), self.files()
        texts = [text, *others]
        if kind == "command":
            return commands(texts, typed)
        if kind == "env":
            return environments(texts, typed)
        if kind == "end":
            out, stack = _run(text[:self.offset()])
            open_ = [out[k][NAME] for k in reversed(stack) if out[k][KIND] == "env"]
            return [Item(n, "", 0) for n in dict.fromkeys(n for n in open_ if n != "document")] + \
                   [Item("document", "", 0)] * ("document" in open_)
        if kind in ("ref", "eqref"):
            found = [x for s in texts for x in labels(s)]
            if kind == "eqref":  # 公式排在前面
                found.sort(key=lambda x: plain(x[1]) not in MATH)
            return [Item(k, f"{env}　{title}", 0) for k, env, title in {x[0]: x for x in found}.values()]
        found = [x for s in texts for x in cites(s)]
        folder = (self.app.main or self.app.path).parent
        for names in (n for s in texts for n in re.findall(r"\\(?:bibliography|addbibresource)\s*(?:\[[^\]]*\]\s*)?\{([^{}]+)\}", core._uncomment(s))):
            for name in names.split(","):
                file = folder / name.strip()
                found += cites(self.load(str(file if file.suffix == ".bib" else file.with_name(file.name + ".bib"))), True)
        return [Item(k, note, 0) for k, note in dict(found).items()]

    def suggest(self):
        """按光标前的内容更新候选。"""
        if self.waiting:
            self.app.root.after_cancel(self.waiting)
            self.waiting = None
        n, line, col = self.here()
        want = None if self.chosen() else wanted(line[:col])
        if not want:
            self.dismissed = None
            self.close()
            return
        kind, start = want
        if self.dismissed == (n, start, kind):
            return
        self.dismissed = None
        typed = line[start:col]
        if self.asking != (n, start, kind):
            if kind == "command" and not typed:  # 只打了一个反斜杠：稍等一下，换行用的 \\ 不闪出列表
                self.close()
                self.waiting = self.app.root.after(150, self.suggest_late)
                return
            self.begin(n, start, kind, typed)
        self.offer(typed)

    def suggest_late(self):
        self.waiting = None
        n, line, col = self.here()
        want = wanted(line[:col])
        if want and want[0] == "command" and self.app.root.focus_displayof() is self.t:
            self.begin(n, want[1], "command", line[want[1]:col])
            self.offer(line[want[1]:col])

    def begin(self, n, start, kind, typed):
        self.asking, self.items = (n, start, kind), self.collect(kind, typed)

    def offer(self, typed):
        kind = self.asking[2]
        self.shown = match(self.items, typed, kind in ("ref", "eqref", "cite"))
        if not self.shown or len(self.shown) == 1 and self.shown[0].name == typed and not self.shown[0].args:
            self.hide()
            return
        self.picked = self.top = 0
        self.asked_at = self.t.index("insert")
        self.draw()

    def popup_open(self):
        return bool(self.popup and self.popup.winfo_manager())

    def hide(self):
        if self.popup:
            self.popup.place_forget()

    def close(self):
        if self.waiting:
            self.app.root.after_cancel(self.waiting)
            self.waiting = None
        self.asking = None
        self.hide()

    def build(self):
        app = self.app
        self.popup = p = tk.Frame(app.body, bg="white", highlightthickness=1, highlightbackground="#b9bec6")
        p.columnconfigure(1, weight=1)
        self.rows_shown = []
        for i in range(self.ROWS):
            a = tk.Label(p, bg="white", fg="#22252a", font=app.fonts["code"][0], anchor="w", padx=app.px(8), pady=0)
            b = tk.Label(p, bg="white", fg="#6b6f76", font=app.fonts["small"][0], anchor="w", padx=app.px(8), pady=0)
            a.grid(row=i, column=0, sticky="nsew")
            b.grid(row=i, column=1, sticky="nsew")
            for w in (a, b):
                w.bind("<Button-1>", lambda e, i=i: self.on_pick(i))
                w.bind("<MouseWheel>", lambda e: self.roll(-3 if e.delta > 0 else 3))
            self.rows_shown.append((a, b))

    def draw(self):
        if not self.popup:
            self.build()
        self.top = min(max(self.top, self.picked - self.ROWS + 1), self.picked, max(0, len(self.shown) - self.ROWS))
        slash = "\\" if self.asking[2] == "command" else ""
        for i, (a, b) in enumerate(self.rows_shown):
            if self.top + i < len(self.shown):
                item = self.shown[self.top + i]
                bg = "#d6e4f5" if self.top + i == self.picked else "white"
                a.configure(text=slash + item.name, bg=bg)
                b.configure(text=item.detail, bg=bg)
                a.grid()
                b.grid()
            else:
                a.grid_remove()
                b.grid_remove()
        self.place()

    def anchor(self):
        """正在输入的词在屏幕上的位置。"""
        n, start, _ = self.asking
        return self.t.bbox(f"{n}.{self.width(self.t.get(f'{n}.0', f'{n}.end')[:start])}") or self.t.bbox("insert")

    def place(self):
        """列表贴着正在输入的词，下面放不下就放上面。"""
        t, p = self.t, self.popup
        if not self.asking or not self.shown:
            return
        box = self.anchor()
        if not box:
            self.hide()
            return
        self.placed_at = box, t.winfo_height(), t.winfo_width()
        p.update_idletasks()
        body = self.app.body
        w, h = min(p.winfo_reqwidth(), body.winfo_width() - 8), p.winfo_reqheight()
        x = max(4, min(t.winfo_x() + box[0] - self.app.px(9), body.winfo_width() - w - 4))
        y = t.winfo_y() + box[1] + box[3] + 2
        if y + h > body.winfo_height():
            y = max(0, t.winfo_y() + box[1] - h - 2)
        p.place(x=x, y=y, width=w)
        p.lift()

    def follow(self):
        """编辑区滚动或重排之后。"""
        if self.popup_open() and self.asking and (self.anchor(), self.t.winfo_height(), self.t.winfo_width()) != self.placed_at:
            self.place()

    def roll(self, step):
        if not (self.popup_open() and self.asking):
            return "break"
        self.picked = min(max(self.picked + step, 0), len(self.shown) - 1)
        self.draw()
        return "break"

    def on_arrow(self, e, way):
        if self.popup_open():
            self.picked = (self.picked + way) % len(self.shown)
            self.draw()
            return "break"
        self.close()
        return None

    def on_escape(self, e):
        if self.popup_open():
            self.dismissed = self.asking
            self.close()
            return "break"
        return None

    def on_pick(self, i):
        if self.popup_open() and self.asking:  # 点下去的同时列表可能刚好收起
            self.picked = self.top + i
            self.accept()
        self.t.focus_set()
        return "break"

    def accept(self, enter=False):
        """用选中的候选。已经完整写好的词按回车时返回 False，照常换行。"""
        n, start, kind = self.asking
        item, t = self.shown[self.picked], self.t
        line, col = self.here()[1:]
        after = line[col:]
        if enter and kind == "command" and item.name == line[start:col] and not (item.args and after[:1] not in ("{", "[")):
            self.close()
            return False
        a, new, rest = f"{n}.{self.width(line[:start])}", item.name, 0
        if kind == "command":
            holes = item.args if after[:1] not in ("{", "[") else 0
            new += "{}" * holes + (" " if item.name == "item" and not after.startswith(" ") or not holes and after[:1].isalpha() else "")
        else:
            holes, rest = 0, len(re.match(r"[^{},\s\\]*", after)[0])
        renaming = self.link is not None
        self.asking = None
        self.hide()
        with self.step():
            t.delete(a, f"insert+{rest}c")
            t.insert("insert", new, "")
            if kind != "command":
                if t.get("insert") == "}":
                    t.mark_set("insert", "insert+1c")
                elif t.get("insert") != ",":
                    t.insert("insert", "}", "")
                if renaming:
                    self.mirror()
            if holes:
                end = t.index("insert")
                self.stops = []
                for k in range(holes):  # 依次是第二个、第三个……花括号里面，最后是整条命令之后
                    self.serial += 1
                    mark = f"stop{self.serial}"
                    t.mark_set(mark, f"{end}-{2 * (holes - k - 1) - 1}c" if k < holes - 1 else end)
                    self.stops.append((mark,))
                t.mark_set("insert", f"{end}-{2 * holes - 1}c")
            if kind == "env" and not renaming:
                self.finish_env(item)
        self.look_soon()
        if holes:
            self.suggest()  # \ref{} 之后接着列出标签
        return True

    def finish_env(self, item):
        """选好环境名之后：需要参数的停在参数里，其余直接展开成一对。"""
        t, before, after = self.t, self.before(), self.after()
        if after.strip():
            return
        if item.args:
            with self.step():
                t.insert("insert", "{}" * item.args, "")
                t.mark_set("insert", f"insert-{2 * item.args - 1}c")
        elif unclosed(self.app.content(), item.name, self.offset()):
            self.fill_env(before, after, re.match(r"[ \t]*", before)[0])
