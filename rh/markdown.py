"""Safe Markdown to HTML for model chat replies, with common LaTeX math as native MathML.

    from rh import markdown
    markdown.render("**Hi** $x^2$")   # -> '<p><strong>Hi</strong> <math>...</math></p>'

A port of v0.1's client-side renderer. Every character of the input reaches the output escaped or as markup this
module writes itself: raw HTML never passes through, links point only at http, https or mailto, and no element gets
an event or style attribute. Parsing runs in linear time: inline scanning finds closers with memoised str.find, and
no regex here can backtrack across a line.

Inline text goes through two passes. The first lifts code spans, math, backslash escapes and autolinks out of the
text into numbered placeholders, so emphasis can never cut through them. The second handles emphasis and links, and
the placeholders are swapped for their HTML at the end.
"""
import bisect
import html
import re

__all__ = ["render"]

MAX_DEPTH = 12          # nesting of blocks, and of emphasis inside emphasis, as in v0.1
MAX_MATH_DEPTH = 32
MAX_MATH_TOKENS = 3000

_NUL, _SEP, _LINK = "\x00", "\x01", "\x02"   # placeholder marks; stripped from the input first
_PLACEHOLDER = re.compile("[\x00\x02]([0-9]+)\x01")
_ESCAPABLE = frozenset("\\`*_{}[]()#+.!$|>~-")
_SAFE_URL = re.compile(r"(?:https?://|mailto:)\S", re.I)
_AUTOLINK = re.compile(r"<((?:https?://|mailto:)[^\s<>]+)>", re.I)
_EMAIL = re.compile(r"<([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)>")
_BARE_URL = re.compile(r"https?://[A-Za-z0-9]", re.I)
_PASS1 = re.compile(r"[\\`$\[<]|(?i:https?://)")
_PASS2 = re.compile(r"[*_~\[]")
_URL_STOP = frozenset(" \t\n\r\f\v<")
_URL_TRIM = frozenset("?!.,:*_~'\"")
_WORD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")   # JS \w


def _esc(text):
    return html.escape(text, quote=True)


def _href(url):
    return f'<a href="{_esc(url)}" target="_blank" rel="noopener noreferrer">'


class _Finder:
    """First index of `sub` at or after `pos`, for pos that only grow: one memo per substring keeps scans linear."""

    def __init__(self, text):
        self.text, self.memo = text, {}

    def find(self, sub, pos):
        start, hit = self.memo.get(sub, (None, None))
        if start is not None and start <= pos and (hit == -1 or hit >= pos):
            return hit
        hit = self.text.find(sub, pos)
        self.memo[sub] = (pos, hit)
        return hit

    def line_end(self, pos):
        hit = self.find("\n", pos)
        return len(self.text) if hit == -1 else hit


# ---------------------------------------------------------------- math

_SYMBOLS = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ϵ", "varepsilon": "ε", "zeta": "ζ",
    "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν",
    "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "upsilon": "υ", "phi": "ϕ", "varphi": "φ",
    "chi": "χ", "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ",
    "Pi": "Π", "Sigma": "Σ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    "infty": "∞", "partial": "∂", "nabla": "∇", "ell": "ℓ", "hbar": "ℏ",
    "pm": "±", "mp": "∓", "times": "×", "div": "÷", "cdot": "⋅", "ast": "∗", "circ": "∘",
    "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "ne": "≠", "neq": "≠", "approx": "≈", "sim": "∼",
    "simeq": "≃", "cong": "≅", "equiv": "≡", "propto": "∝", "ll": "≪", "gg": "≫",
    "in": "∈", "notin": "∉", "ni": "∋", "subset": "⊂", "subseteq": "⊆", "supset": "⊃",
    "supseteq": "⊇", "cup": "∪", "cap": "∩", "emptyset": "∅", "varnothing": "∅", "setminus": "∖",
    "forall": "∀", "exists": "∃", "nexists": "∄", "neg": "¬", "land": "∧", "lor": "∨", "therefore": "∴",
    "to": "→", "rightarrow": "→", "leftarrow": "←", "leftrightarrow": "↔", "Rightarrow": "⇒",
    "Leftarrow": "⇐", "Leftrightarrow": "⇔", "implies": "⇒", "iff": "⇔", "mapsto": "↦",
    "longrightarrow": "⟶", "longleftarrow": "⟵", "uparrow": "↑", "downarrow": "↓",
    "sum": "∑", "prod": "∏", "coproduct": "∐", "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
    "bigcup": "⋃", "bigcap": "⋂", "oplus": "⊕", "otimes": "⊗", "parallel": "∥", "perp": "⊥",
    "ldots": "…", "cdots": "⋯", "vdots": "⋮", "ddots": "⋱", "dots": "…", "prime": "′",
    "langle": "⟨", "rangle": "⟩", "lbrace": "{", "rbrace": "}", "lvert": "|", "rvert": "|",
    "lVert": "‖", "rVert": "‖", "vert": "|", "Vert": "‖", "lfloor": "⌊", "rfloor": "⌋",
    "lceil": "⌈", "rceil": "⌉", "mid": "∣", "angle": "∠",
}
_OPERATORS = frozenset("sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh log ln exp lim limsup liminf "
                       "max min sup inf det gcd Pr".split())
_LIMIT_OPERATORS = frozenset(["∑", "∏", "∐", "⋃", "⋂", "lim", "limsup", "liminf", "min", "max", "sup", "inf"])
_MATRICES = {"matrix": ("", ""), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"),
             "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"), "cases": ("{", ""), "aligned": ("", ""),
             "align": ("", ""), "align*": ("", ""), "gathered": ("", ""), "smallmatrix": ("", "")}
_ACCENTS = {"hat": "ˆ", "widehat": "ˆ", "vec": "→", "bar": "¯", "overline": "¯", "tilde": "˜",
            "widetilde": "˜", "dot": "˙", "ddot": "¨", "overbrace": "⏞", "underline": "_", "underbrace": "⏟"}
_VARIANTS = {"mathrm": "normal", "mathbf": "bold", "mathit": "italic", "mathcal": "script",
             "mathsf": "sans-serif", "mathtt": "monospace"}
_DOUBLE_STRUCK = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ", "H": "ℍ", "P": "ℙ"}
_SPACES = {",": "0.2em", ";": "0.2em", ":": "0.2em", "!": "0.2em", " ": "0.2em", "enspace": "0.2em",
           "quad": "1em", "qquad": "2em"}
_MATH_TOKEN = re.compile(r"\\(?:begin|end)\{[A-Za-z*]+\}|\\[A-Za-z]+|\\[^\r\n]|[0-9]+(?:\.[0-9]+)?|\s+|.")
_TEXT_ESCAPE = re.compile(r"\\([#$%&_{}])")


class _MathError(Exception):
    pass


class _Node:
    __slots__ = ("tag", "attrs", "kids")

    def __init__(self, tag, *kids, **attrs):
        self.tag, self.kids, self.attrs = tag, list(kids), attrs

    def text(self):
        return "".join(k if isinstance(k, str) else k.text() for k in self.kids)

    def html(self):
        attrs = "".join(f' {name}="{_esc(value)}"' for name, value in self.attrs.items())
        inner = "".join(_esc(k) if isinstance(k, str) else k.html() for k in self.kids)
        return f"<{self.tag}{attrs}>{inner}</{self.tag}>"


def _letter(token):
    return len(token) == 1 and token.isalpha()


def _delimiter(value):
    return _Node("mo", value, stretchy="true")


class _MathParser:
    def __init__(self, source, display):
        self.tokens = _MATH_TOKEN.findall(source)
        self.index = 0
        self.depth = 0
        self.display = display

    def peek(self):
        tokens = self.tokens
        while self.index < len(tokens) and tokens[self.index].isspace():
            self.index += 1
        return tokens[self.index] if self.index < len(tokens) else None

    def take(self):
        token = self.peek()
        self.index += 1
        return token

    def expect(self, token):
        if self.take() != token:
            raise _MathError("unclosed group")

    def text_argument(self):
        self.expect("{")
        count, start = 1, self.index
        while self.index < len(self.tokens):
            token = self.tokens[self.index]
            self.index += 1
            if token == "{":
                count += 1
            elif token == "}":
                count -= 1
                if count == 0:
                    return _TEXT_ESCAPE.sub(r"\1", "".join(self.tokens[start:self.index - 1]))
        raise _MathError("unclosed text")

    def environment(self, name):
        end = "\\end{" + name + "}"
        if name in ("equation", "equation*", "displaymath"):
            result = self.sequence((end,))
            self.expect(end)
            return result
        if name not in _MATRICES:
            raise _MathError("unsupported environment")
        table, row = _Node("mtable"), _Node("mtr")
        while self.peek() is not None and self.peek() != end:
            row.kids.append(_Node("mtd", self.sequence(("&", "\\\\", end))))
            following = self.peek()
            if following == "&":
                self.take()
                continue
            table.kids.append(row)
            row = _Node("mtr")
            if following == end:
                break
            self.expect("\\\\")
        if row.kids:   # a last row ending in "&" right before \end
            table.kids.append(row)
        self.expect(end)
        left, right = _MATRICES[name]
        return _Node("mrow", _delimiter(left), table, _delimiter(right)) if left else table

    def atom(self):
        self.depth += 1
        try:
            if self.depth > MAX_MATH_DEPTH:
                raise _MathError("nesting limit")
            return self._atom()
        finally:
            self.depth -= 1

    def _atom(self):
        token = self.take()
        if token is None or token in ("}", "^", "_"):
            raise _MathError("missing operand")
        if token == "{":
            result = self.sequence(("}",))
            self.expect("}")
            return result
        if token.startswith("\\begin{"):
            return self.environment(token[7:-1])
        if not token.startswith("\\"):
            if token[0] in "0123456789":
                return _Node("mn", token)
            return _Node("mi" if _letter(token) else "mo", token)
        command = token[1:]
        if command in ("frac", "dfrac", "tfrac", "binom", "dbinom", "tbinom"):
            numerator = self.atom()
            fraction = _Node("mfrac", numerator, self.atom())
            if not command.endswith("binom"):
                return fraction
            fraction.attrs["linethickness"] = "0"
            return _Node("mrow", _delimiter("("), fraction, _delimiter(")"))
        if command == "sqrt":
            if self.peek() != "[":
                return _Node("msqrt", self.atom())
            self.take()
            degree = self.sequence(("]",))
            self.expect("]")
            return _Node("mroot", self.atom(), degree)
        if command in ("text", "textnormal", "operatorname"):
            return _Node("mtext", self.text_argument())
        if command == "mathbb":
            return _Node("mtext", "".join(_DOUBLE_STRUCK.get(c, c) for c in self.text_argument()))
        if command in _VARIANTS:
            return _Node("mstyle", self.atom(), mathvariant=_VARIANTS[command])
        if command in _ACCENTS:
            if command in ("underline", "underbrace"):
                return _Node("munder", self.atom(), _Node("mo", _ACCENTS[command]), accentunder="true")
            return _Node("mover", self.atom(), _Node("mo", _ACCENTS[command]), accent="true")
        if command in ("left", "right", "middle"):
            following = self.take()
            if following is None:
                raise _MathError("missing delimiter")
            if following == ".":
                return _delimiter("")
            return _delimiter(_SYMBOLS.get(following[1:]) or following.removeprefix("\\"))
        if command in _OPERATORS:
            return _Node("mo", command)
        if command in _SYMBOLS:
            value = _SYMBOLS[command]
            return _Node("mi" if _letter(value) else "mo", value)
        if len(command) == 1 and command in "{}%#$&_|":
            return _Node("mo", command)
        if command in _SPACES:
            return _Node("mspace", width=_SPACES[command])
        if command in ("displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle"):
            return _Node("mrow")
        raise _MathError("unsupported command")

    def sequence(self, stops=()):
        row = _Node("mrow")
        while self.peek() is not None and self.peek() not in stops:
            element = self.atom()
            limits = self.display and element.text() in _LIMIT_OPERATORS
            if self.peek() in ("\\limits", "\\nolimits"):
                limits = self.take() == "\\limits"
            sub = sup = None
            while self.peek() in ("^", "_"):
                if self.take() == "^":
                    if sup is not None:
                        raise _MathError("duplicate superscript")
                    sup = self.atom()
                else:
                    if sub is not None:
                        raise _MathError("duplicate subscript")
                    sub = self.atom()
            if sub is not None and sup is not None:
                element = _Node("munderover" if limits else "msubsup", element, sub, sup)
            elif sub is not None:
                element = _Node("munder" if limits else "msub", element, sub)
            elif sup is not None:
                element = _Node("mover" if limits else "msup", element, sup)
            row.kids.append(element)
        return row


def _math(source, display, raw):
    """MathML for a LaTeX source, or its raw text escaped in <code> when it does not parse."""
    try:
        if len(source) > 50 * MAX_MATH_TOKENS:
            raise _MathError("too long")
        parser = _MathParser(source, display)
        if not parser.tokens or len(parser.tokens) > MAX_MATH_TOKENS:
            raise _MathError("token limit")
        body = parser.sequence()
        if parser.peek() is not None:
            raise _MathError("unbalanced")
        node = _Node("math", body, **({"display": "block"} if display else {}))
        return node.html()
    except Exception:   # v0.1 shows the source on any failure; so does this
        return f"<pre><code>{_esc(raw)}</code></pre>" if display else f"<code>{_esc(raw)}</code>"


# ---------------------------------------------------------------- inline

def _protect(text, spans, autolinks=True):
    """Pass 1: swap code spans, math, escapes and autolinks for placeholders; keep link targets as they are."""
    finder = _Finder(text)
    n = len(text)
    runs = {}
    for match in re.finditer("`+", text):
        runs.setdefault(match.end() - match.start(), []).append(match.start())
    out, pos, i = [], 0, 0
    url_memo = (-1, -1)

    def hold(html_text, start, end, mark=_NUL):
        nonlocal pos
        out.append(text[pos:start])
        out.append(f"{mark}{len(spans)}{_SEP}")
        spans.append(html_text)
        pos = end
        return end

    while True:
        match = _PASS1.search(text, i)
        if not match:
            break
        i = match.start()
        c = text[i]
        if c == "\\":
            following = text[i + 1] if i + 1 < n else ""
            if following == "(":
                close = finder.find("\\)", i + 3)
                if close != -1 and close < finder.line_end(i):
                    i = hold(_math(text[i + 2:close], False, text[i:close + 2]), i, close + 2)
                    continue
            if following in _ESCAPABLE and following:
                i = hold(_esc(following), i, i + 2)
                continue
            i += 1
        elif c == "`":
            end = i
            while end < n and text[end] == "`":
                end += 1
            starts = runs.get(end - i, ())
            k = bisect.bisect_left(starts, end)
            if k < len(starts) and starts[k] < finder.line_end(i):
                close = starts[k]
                code = text[end:close]
                if len(code) > 2 and code[0] == " " and code[-1] == " " and code.strip(" "):
                    code = code[1:-1]
                i = hold(f"<code>{_esc(code)}</code>", i, close + end - i)
            else:
                i = end
        elif c == "$":
            close = _dollar_close(text, i, finder)
            if close == -1:
                i += 1
            else:
                i = hold(_math(text[i + 1:close], False, text[i:close + 1]), i, close + 1)
        elif c == "[":
            j, k, url_memo = _link_at(text, i, finder, url_memo)
            if k == -1:
                i += 1
            else:
                out.append(text[pos:i])
                out.append("[" + _protect(text[i + 1:j], spans, autolinks=False) + "](" + text[j + 2:k] + ")")
                i = pos = k + 1
        elif c == "<":
            found = _AUTOLINK.match(text, i) or _EMAIL.match(text, i) if autolinks else None
            if found:
                target = found.group(1)
                href = target if found.re is _AUTOLINK else "mailto:" + target
                i = hold(_href(href) + _esc(target) + "</a>", i, found.end(), _LINK)
            else:
                i += 1
        else:   # http:// or https://
            end = _bare_url_end(text, i) if autolinks else -1
            if end == -1:
                i += 1
            else:
                url = text[i:end]
                i = hold(_href(url) + _esc(url) + "</a>", i, end, _LINK)
    out.append(text[pos:])
    return "".join(out)


def _dollar_close(text, i, finder):
    """v0.1's price-safe rule: `$x$` opens on a `$` not after a backslash nor before space or `$`, and closes on a
    `$` not after space nor before a digit or `$`. Returns the closing index or -1."""
    n = len(text)
    if i > 0 and text[i - 1] == "\\":
        return -1
    if i + 1 >= n or text[i + 1] == "$" or text[i + 1].isspace():
        return -1
    j = i + 1
    while j < n:
        c = text[j]
        if c == "\\":
            if j + 1 >= n or text[j + 1] == "\n":
                return -1
            j += 2
        elif c == "$":
            if text[j - 1].isspace():
                return -1
            if j + 1 < n and (text[j + 1] == "$" or text[j + 1].isdigit()):
                return -1
            return j
        elif c == "\n":
            return -1
        else:
            j += 1
    return -1


def _link_at(text, i, finder, memo):
    """`[text](target)` at i: (index of `]`, index of `)` or -1, memo). The memo holds the last target scan, so many
    `[` before one `](` scan the target once."""
    close = finder.find("]", i + 1)
    if close == -1 or close == i + 1 or close >= finder.line_end(i):
        return close, -1, memo
    if close + 1 >= len(text) or text[close + 1] != "(":
        return close, -1, memo
    if memo[0] == close:
        return close, memo[1], memo
    k = close + 2
    n = len(text)
    while k < n and text[k] != ")" and not text[k].isspace():
        k += 1
    end = k if k < n and text[k] == ")" and k > close + 2 else -1
    return close, end, (close, end)


def _bare_url_end(text, i):
    """End of a bare http(s) URL at i, GFM style: trailing punctuation and unmatched `)` stay outside. -1 if none."""
    if i > 0 and not (text[i - 1].isspace() or text[i - 1] in "*_~("):
        return -1
    if not _BARE_URL.match(text, i):
        return -1
    end = i
    n = len(text)
    opened = closed = 0
    while end < n and text[end] not in _URL_STOP:
        if text[end] == "(":
            opened += 1
        elif text[end] == ")":
            closed += 1
        end += 1
    while end > i:
        last = text[end - 1]
        if last in _URL_TRIM:
            end -= 1
        elif last == ")" and closed > opened:
            closed -= 1
            end -= 1
        else:
            break
    return end if _BARE_URL.match(text[i:end]) else -1


def _emphasis(text, depth=0):
    """Pass 2: bold, italic, strike and links over text whose code, math and escapes are placeholders."""
    if depth > MAX_DEPTH:
        return _esc(text)
    finder = _Finder(text)
    n = len(text)
    out, pos, i = [], 0, 0
    url_memo = (-1, -1)
    while True:
        match = _PASS2.search(text, i)
        if not match:
            break
        i = match.start()
        c = text[i]
        found = None   # (html, end)
        if c in "*_~" and text.startswith(c * 2, i):
            close = finder.find(c * 2, i + 3)
            if close != -1 and close < finder.line_end(i):
                if text[i + 2] == c and close + 2 < n and text[close + 2] == c:
                    close += 1   # ***x*** is strong around em, not strong around "*x"
                tag = "s" if c == "~" else "strong"
                found = (f"<{tag}>{_emphasis(text[i + 2:close], depth + 1)}</{tag}>", close + 2)
        if found is None and c == "*" and (i == 0 or text[i - 1] != "*"):
            close = finder.find("*", i + 1)
            if close > i + 1 and close < finder.line_end(i) and (close + 1 >= n or text[close + 1] != "*"):
                found = (f"<em>{_emphasis(text[i + 1:close], depth + 1)}</em>", close + 1)
        if found is None and c == "_" and (i == 0 or text[i - 1] not in _WORD):
            close = finder.find("_", i + 1)
            if close > i + 1 and close < finder.line_end(i) and (close + 1 >= n or text[close + 1] not in _WORD):
                found = (f"<em>{_emphasis(text[i + 1:close], depth + 1)}</em>", close + 1)
        if found is None and c == "[":
            j, k, url_memo = _link_at(text, i, finder, url_memo)
            if k != -1:
                label, url = text[i + 1:j], text[j + 2:k]
                if _SAFE_URL.match(url) and _LINK not in label:
                    found = (_href(url) + _emphasis(label, depth + 1) + "</a>", k + 1)
                else:   # an unsafe or nested link stays literal text, as in v0.1
                    found = (_esc(text[i:k + 1]), k + 1)
        if found is None:
            i += 1
            continue
        out.append(_esc(text[pos:i]))
        out.append(found[0])
        i = pos = found[1]
    out.append(_esc(text[pos:]))
    return "".join(out)


def _inline(text):
    spans = []
    body = _emphasis(_protect(text, spans)).replace("\n", "<br>")
    return _PLACEHOLDER.sub(lambda m: spans[int(m.group(1))], body)


# ---------------------------------------------------------------- blocks

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*(\S*)")
_BULLET = re.compile(r"([ \t]*)([-+*]|[0-9]{1,9}[.)])[ \t]+(.*)")
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*)")
_RULE = re.compile(r" {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})")
_QUOTE = re.compile(r" {0,3}> ?")
_DISPLAY = re.compile(r"[ \t]*(\$\$|\\\[|\\begin\{(?:equation\*?|displaymath|aligned|align\*?|gathered"
                      r"|[pBbvV]?matrix|cases)\})")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_DELIMITER_CELL = re.compile(r":?-+:?")
_LANGUAGE = re.compile(r"[A-Za-z0-9_+#.-]{1,40}")


def _indent(line):
    width = 0
    for c in line:
        if c == " ":
            width += 1
        elif c == "\t":
            width += 4 - width % 4
        else:
            break
    return width


def _dedent(line, columns):
    width = idx = 0
    while idx < len(line) and width < columns and line[idx] in " \t":
        step = 4 - width % 4 if line[idx] == "\t" else 1
        if width + step > columns:
            return " " * (width + step - columns) + line[idx + 1:]
        width += step
        idx += 1
    return line[idx:]


def _cells(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [cell.strip() for cell in _CELL_SPLIT.split(line)]


def _has_table(lines, i):
    if "|" not in lines[i] or i + 1 >= len(lines) or "|" not in lines[i + 1]:
        return False
    return all(_DELIMITER_CELL.fullmatch(cell) for cell in _cells(lines[i + 1]))


def _bullet(line):
    found = _BULLET.fullmatch(line)
    return found if found and _indent(line) <= 3 else None


def _starts_block(lines, i):
    line = lines[i]
    return (not line.strip() or _fence(line) or _DISPLAY.match(line) or _HEADING.fullmatch(line)
            or _RULE.fullmatch(line) or _bullet(line) or _QUOTE.match(line) or _has_table(lines, i))


def _fence(line):
    found = _FENCE.match(line)
    if found and found.group(1)[0] == "`" and "`" in line[found.end(1):]:
        return None   # ```like this``` on one line is a code span, not a fence
    return found


def _closing_fence(line, fence):
    stripped = line.strip()
    return stripped.startswith(fence) and not stripped.strip(fence[0])


def _blocks(lines, depth=0, tight=False):
    out = []
    unclosed = set()   # display closers already known to be missing from here on
    nested = depth < MAX_DEPTH

    def paragraph(text):
        out.append(_inline(text) if tight else f"<p>{_inline(text)}</p>")

    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        fence = _fence(line)
        if fence:
            start, mark = i, fence.group(1)
            i += 1
            while i < n and not _closing_fence(lines[i], mark):
                i += 1
            content = "\n".join(lines[start + 1:i])
            language = fence.group(2)
            if language.lower() in ("math", "latex", "tex"):
                out.append(_math(content, True, "\n".join(lines[start:i + 1])))
            else:
                attr = f' class="language-{language}"' if _LANGUAGE.fullmatch(language) else ""
                out.append(f"<pre><code{attr}>{_esc(content)}</code></pre>")
            i += 1
            continue
        display = _DISPLAY.match(line)
        if display:
            opening = display.group(1)
            closing = "$$" if opening == "$$" else "\\]" if opening == "\\[" else opening.replace("begin", "end", 1)
            body = [line[display.end():]]
            j = i + 1
            if closing not in unclosed:
                while closing not in body[-1] and j < n:
                    body.append(lines[j])
                    j += 1
            joined = "\n".join(body)
            end = joined.find(closing)
            if end < 0:
                unclosed.add(closing)
                paragraph(line)
                i += 1
                continue
            equation = joined[:end]
            source = opening + equation + closing if opening.startswith("\\begin") else equation
            out.append(_math(source, True, "\n".join(lines[i:j])))
            rest = joined[end + len(closing):].strip()
            if rest:
                paragraph(rest)
            i = j
            continue
        title = _HEADING.fullmatch(line)
        if title:
            text = title.group(2).rstrip(" \t")
            bare = text.rstrip("#")
            if bare != text and (not bare or bare[-1] in " \t"):
                text = bare.rstrip(" \t")
            level = len(title.group(1))
            out.append(f"<h{level}>{_inline(text)}</h{level}>")
            i += 1
            continue
        if _RULE.fullmatch(line):
            out.append("<hr>")
            i += 1
            continue
        if _has_table(lines, i):
            head = _cells(line)
            rows = []
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                cells = (_cells(lines[i]) + [""] * len(head))[:len(head)]
                rows.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in cells) + "</tr>")
                i += 1
            table = "<table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr></thead>"
            out.append(table + (f"<tbody>{''.join(rows)}</tbody>" if rows else "") + "</table>")
            continue
        if nested and _bullet(line):
            html_list, i = _list(lines, i, depth)
            out.append(html_list)
            continue
        if nested and _QUOTE.match(line):
            quoted = []
            while i < n and _QUOTE.match(lines[i]):
                quoted.append(lines[i][_QUOTE.match(lines[i]).end():])
                i += 1
            out.append(f"<blockquote>{''.join(_blocks(quoted, depth + 1))}</blockquote>")
            continue
        start = i
        i += 1
        while i < n and not _starts_block(lines, i):
            i += 1
        paragraph("\n".join(lines[start:i]))
    return out


def _list(lines, i, depth):
    """A list from the bullet at i: items hold every following line indented two or more columns past their bullet,
    so lists nest by indentation. Returns (html, next line index)."""
    first = _bullet(lines[i])
    ordered = first.group(2)[0].isdigit()
    n = len(lines)
    items = []
    while i < n:
        found = _bullet(lines[i])
        if not found or found.group(2)[0].isdigit() != ordered:
            break
        base = _indent(lines[i])
        gap = found.start(3) - found.end(2)
        content_col = base + len(found.group(2)) + (gap if gap <= 4 else 1)
        body, has_blank = [found.group(3)], False
        i += 1
        while i < n:
            if not lines[i].strip():
                k = i
                while k < n and not lines[k].strip():
                    k += 1
                if k < n and _indent(lines[k]) >= base + 2:
                    body.extend([""] * (k - i))
                    has_blank, i = True, k
                    continue
                break
            width = _indent(lines[i])
            if width < base + 2:
                break
            body.append(_dedent(lines[i], min(width, content_col)))
            i += 1
        items.append("<li>" + "".join(_blocks(body, depth + 1, tight=not has_blank)) + "</li>")
        k = i
        while k < n and not lines[k].strip():
            k += 1
        sibling = _bullet(lines[k]) if k < n else None
        if k != i and not (sibling and sibling.group(2)[0].isdigit() == ordered and _indent(lines[k]) < base + 2):
            break
        i = k
    if ordered:
        number = int(first.group(2)[:-1])
        tag = "ol" + (f' start="{number}"' if number != 1 else "")
        return f"<{tag}>{''.join(items)}</ol>", i
    return f"<ul>{''.join(items)}</ul>", i


def render(text: str) -> str:
    """An HTML fragment for a Markdown chat reply. Safe to insert into a page as is."""
    if not text:
        return ""
    text = re.sub("\r\n?", "\n", text)
    text = text.replace(_NUL, "\ufffd").replace(_SEP, "\ufffd").replace(_LINK, "\ufffd")
    return "\n".join(_blocks(text.split("\n")))
