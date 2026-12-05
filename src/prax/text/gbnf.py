"""Whether a text follows a GBNF grammar, and where it stops following it.

llama-server holds a model to the grammar prax sends while it samples; a
server without a grammar decoder (Strata, a hosted API) ignores it, and
its reply is checked here afterwards against the same grammar (plan item
AW 2): ``Grammar(text).check(reply)`` is None for a reply that follows
it, else a ``Miss`` saying where it stopped and what was expected there,
which goes back to the model once with the request to write it again.

The subset prax's grammars use, which is llama.cpp's: rules ``name ::=
alternatives``, string literals with ``\\n \\t \\r \\" \\\\ \\xHH \\uHHHH``
escapes, character classes (``[a-z]``, ``[^\\n]``), groups, ``?``, ``*``,
``+``, ``{m}``, ``{m,}`` and ``{m,n}``, ``#`` comments, and ``root`` as
the start. A rule continues on the next line inside parentheses or after
``|``.

The matcher is a recogniser over positions: every way a rule can end
from a position, memoised, so its work is bounded by the text's length
times the grammar's size (no backtracking blow-up); a repetition of a
character class is one scan. It imports nothing of prax.
"""

from __future__ import annotations

from dataclasses import dataclass

# --------------------------------------------------------------- the tree


@dataclass(frozen=True)
class Lit:
    text: str


@dataclass(frozen=True)
class Cls:
    ranges: tuple[tuple[str, str], ...]
    negated: bool

    def matches(self, ch: str) -> bool:
        inside = any(lo <= ch <= hi for lo, hi in self.ranges)
        return inside != self.negated


@dataclass(frozen=True)
class Ref:
    name: str


@dataclass(frozen=True)
class Rep:
    node: Node
    lo: int
    hi: int | None  # None: no upper bound


@dataclass(frozen=True)
class Seq:
    items: tuple[Node, ...]


@dataclass(frozen=True)
class Alt:
    options: tuple[Node, ...]


Node = Lit | Cls | Ref | Rep | Seq | Alt


END = "the end"  # what a miss expects, or finds, past the last character


class GrammarError(ValueError):
    """The grammar itself cannot be read."""


# ------------------------------------------------------------- the reader

_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "]": "]"}
_ESCAPES.update({"[": "[", "-": "-", "^": "^", "/": "/"})


class _Reader:
    def __init__(self, src: str) -> None:
        self.src = src
        self.i = 0

    def error(self, what: str) -> GrammarError:
        line = self.src.count("\n", 0, self.i) + 1
        return GrammarError(f"grammar line {line}: {what}")

    def space(self, newlines: bool) -> None:
        s = self.src
        while self.i < len(s):
            c = s[self.i]
            if c == "#":
                while self.i < len(s) and s[self.i] != "\n":
                    self.i += 1
            elif c in " \t" or (newlines and c in "\r\n"):
                self.i += 1
            else:
                return

    def peek(self) -> str:
        return self.src[self.i] if self.i < len(self.src) else ""

    def name(self) -> str:
        start = self.i
        while self.i < len(self.src) and (
            self.src[self.i].isalnum() or self.src[self.i] in "-_"
        ):
            self.i += 1
        if start == self.i:
            raise self.error(f"a name expected, found {self.peek()!r}")
        return self.src[start : self.i]

    def char(self) -> str:
        """One character of a literal or a class, its escape read."""
        c = self.src[self.i]
        self.i += 1
        if c != "\\":
            return c
        e = self.peek()
        self.i += 1
        if e in _ESCAPES:
            return _ESCAPES[e]
        size = {"x": 2, "u": 4, "U": 8}.get(e)
        if size is None:
            raise self.error(f"unknown escape \\{e}")
        digits = self.src[self.i : self.i + size]
        self.i += size
        try:
            return chr(int(digits, 16))
        except ValueError:
            raise self.error(f"bad escape \\{e}{digits}") from None

    def rules(self) -> dict[str, Node]:
        out: dict[str, Node] = {}
        self.space(True)
        while self.i < len(self.src):
            name = self.name()
            self.space(False)
            if not self.src.startswith("::=", self.i):
                raise self.error(f"::= expected after {name}")
            self.i += 3
            self.space(True)
            out[name] = self.alternatives(nested=False)
            self.space(True)
        return out

    def alternatives(self, nested: bool) -> Node:
        options = [self.sequence(nested)]
        while self.peek() == "|":
            self.i += 1
            self.space(True)
            options.append(self.sequence(nested))
        return options[0] if len(options) == 1 else Alt(tuple(options))

    def sequence(self, nested: bool) -> Node:
        items: list[Node] = []
        while True:
            self.space(nested)
            c = self.peek()
            if c in ("", "|", ")", "\n", "\r"):
                break
            items.append(self.suffixed(self.atom()))
        return items[0] if len(items) == 1 else Seq(tuple(items))

    def atom(self) -> Node:
        c = self.peek()
        if c == '"':
            self.i += 1
            chars = []
            while self.peek() != '"':
                if not self.peek():
                    raise self.error("a string is not closed")
                chars.append(self.char())
            self.i += 1
            return Lit("".join(chars))
        if c == "[":
            self.i += 1
            negated = self.peek() == "^"
            if negated:
                self.i += 1
            ranges = []
            while self.peek() != "]":
                if not self.peek():
                    raise self.error("a class is not closed")
                lo = self.char()
                hi = lo
                if self.peek() == "-" and self.src[self.i + 1 : self.i + 2] != "]":
                    self.i += 1
                    hi = self.char()
                ranges.append((lo, hi))
            self.i += 1
            return Cls(tuple(ranges), negated)
        if c == "(":
            self.i += 1
            self.space(True)
            inner = self.alternatives(nested=True)
            self.space(True)
            if self.peek() != ")":
                raise self.error(") expected")
            self.i += 1
            return inner
        return Ref(self.name())

    def suffixed(self, node: Node) -> Node:
        while True:
            c = self.peek()
            if c == "?":
                node = Rep(node, 0, 1)
            elif c == "*":
                node = Rep(node, 0, None)
            elif c == "+":
                node = Rep(node, 1, None)
            elif c == "{":
                end = self.src.find("}", self.i)
                if end < 0:
                    raise self.error("{ is not closed")
                lo_s, comma, hi_s = self.src[self.i + 1 : end].partition(",")
                try:
                    lo = int(lo_s)
                    hi = (int(hi_s) if hi_s.strip() else None) if comma else lo
                except ValueError:
                    raise self.error("a count is not a number") from None
                node = Rep(node, lo, hi)
                self.i = end
            else:
                return node
            self.i += 1


# ------------------------------------------------------------ the matcher


@dataclass(frozen=True)
class Miss:
    """Where a text stops following the grammar: its offset, line and
    column, and what the grammar would have taken there."""

    at: int
    line: int
    column: int
    expected: tuple[str, ...]
    found: str

    def __str__(self) -> str:
        want = ", ".join(self.expected[:8]) or END
        if len(self.expected) > 8:
            want += f" (or {len(self.expected) - 8} more)"
        return (
            f"line {self.line}, column {self.column}: expected {want},"
            f" found {self.found}"
        )


def _show(what: Lit | Cls) -> str:
    if isinstance(what, Lit):
        return repr(what.text)
    inner = "".join(lo if lo == hi else f"{lo}-{hi}" for lo, hi in what.ranges)
    return repr(f"[{'^' if what.negated else ''}{inner}]")


class Grammar:
    def __init__(self, src: str, root: str = "root") -> None:
        self.rules = _Reader(src).rules()
        for name in _refs(self.rules):
            if name not in self.rules:
                raise GrammarError(f"rule {name} is used and not defined")
        if root not in self.rules:
            raise GrammarError(f"no rule {root}")
        self.root = root

    def check(self, text: str) -> Miss | None:
        """None when the whole text follows the grammar, else where it
        stops following it."""
        m = _Match(self.rules, text)
        ends = m.ends(self.rules[self.root], 0)
        if len(text) in ends:
            return None
        if ends:  # the grammar is done before the text is: more was written
            m.expect(max(ends), END)
        return m.miss()

    def follows(self, text: str) -> bool:
        return self.check(text) is None


def _refs(rules: dict[str, Node]) -> set[str]:
    out: set[str] = set()

    def walk(n: Node) -> None:
        if isinstance(n, Ref):
            out.add(n.name)
        elif isinstance(n, Rep):
            walk(n.node)
        elif isinstance(n, Seq):
            for x in n.items:
                walk(x)
        elif isinstance(n, Alt):
            for x in n.options:
                walk(x)

    for n in rules.values():
        walk(n)
    return out


class _Match:
    def __init__(self, rules: dict[str, Node], text: str) -> None:
        self.rules = rules
        self.text = text
        self.memo: dict[tuple[int, int], frozenset[int]] = {}
        self.far = -1  # the farthest offset a terminal was tried at
        self.wanted: set[str] = set()

    def _tried(self, at: int, what: Lit | Cls) -> None:
        self.expect(at, _show(what))

    def expect(self, at: int, shown: str) -> None:
        """What the grammar would have taken at ``at``; the farthest
        offset tried is where the text stops following it."""
        if at > self.far:
            self.far, self.wanted = at, set()
        if at == self.far:
            self.wanted.add(shown)

    def ends(self, node: Node, at: int) -> frozenset[int]:
        key = (id(node), at)
        got = self.memo.get(key)
        if got is None:
            self.memo[key] = frozenset()  # a rule that reaches itself: nothing
            got = self._ends(node, at)
            self.memo[key] = got
        return got

    def _ends(self, node: Node, at: int) -> frozenset[int]:
        t = self.text
        if isinstance(node, Lit):
            if t.startswith(node.text, at):
                return frozenset((at + len(node.text),))
            # the miss is where the literal begins, the whole literal shown:
            # "rel=claims" is told the relations, not the tails of those
            # that begin with a c (2026-12-05)
            self._tried(at, node)
            return frozenset()
        if isinstance(node, Cls):
            if at < len(t) and node.matches(t[at]):
                return frozenset((at + 1,))
            self._tried(at, node)
            return frozenset()
        if isinstance(node, Ref):
            return self.ends(self.rules[node.name], at)
        if isinstance(node, Seq):
            here = frozenset((at,))
            for item in node.items:
                here = frozenset(e for p in here for e in self.ends(item, p))
                if not here:
                    break
            return here
        if isinstance(node, Alt):
            return frozenset(e for o in node.options for e in self.ends(o, at))
        return self._repeat(node, at)

    def _repeat(self, node: Rep, at: int) -> frozenset[int]:
        hi = node.hi
        inner = node.node
        if isinstance(inner, Ref):
            target = self.rules[inner.name]
            if isinstance(target, Cls):
                inner = target
        if isinstance(inner, Cls):  # a run of characters: one scan
            t = self.text
            k = 0
            while (
                at + k < len(t) and (hi is None or k < hi) and inner.matches(t[at + k])
            ):
                k += 1
            if hi is None or k < hi:  # stopped by a character: it was tried
                self._tried(at + k, inner)
            return frozenset(at + n for n in range(node.lo, k + 1))
        out: set[int] = set()
        frontier = {at}
        seen = {at}
        n = 0
        if node.lo == 0:
            out.add(at)
        while frontier and (hi is None or n < hi):
            n += 1
            nxt = {e for p in frontier for e in self.ends(inner, p)}
            if n >= node.lo:
                out.update(nxt)
            if hi is None:
                nxt -= seen  # unbounded: a position reached twice adds nothing
                seen |= nxt
            frontier = nxt
        return frozenset(out)

    def miss(self) -> Miss:
        at = max(self.far, 0)
        before = self.text[:at]
        line = before.count("\n") + 1
        column = at - (before.rfind("\n") + 1) + 1
        found = repr(self.text[at : at + 20]) if at < len(self.text) else END
        return Miss(at, line, column, tuple(sorted(self.wanted)), found)
