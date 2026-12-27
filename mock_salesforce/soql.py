"""A tiny SOQL parser and evaluator used by the mock org.

Supported: SELECT <fields | COUNT()> FROM <object> [WHERE ...] [ORDER BY ...] [LIMIT n] [OFFSET n].
WHERE understands AND / OR / NOT, parentheses, = != <> < <= > >=, LIKE, IN (...), null, true and false.
String comparisons are case-insensitive, like SOQL's.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable


class SoqlError(Exception):
    def __init__(self, message: str, code: str = "MALFORMED_QUERY") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass
class Query:
    sobject: str = ""
    fields: list[str] = field(default_factory=list)
    is_count: bool = False
    where: Any = None
    order_by: list[tuple[str, bool]] = field(default_factory=list)  # (field path, descending)
    limit: int | None = None
    offset: int = 0


_TOKEN = re.compile(
    r"""\s*(?:
          (?P<string>'(?:\\.|[^'\\])*')
        | (?P<datetime>\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))?)
        | (?P<number>-?\d+(?:\.\d+)?)
        | (?P<op><=|>=|!=|<>|=|<|>)
        | (?P<punct>[(),])
        | (?P<ident>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)
    )""",
    re.VERBOSE,
)
_UNESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", '"': '"', "'": "'", "\\": "\\"}


def _unescape(text: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append(_UNESCAPES.get(nxt, "\\" + nxt))  # keep \% and \_ for LIKE patterns
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def tokenize(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while text[pos:].strip():
        match = _TOKEN.match(text, pos)
        if not match or match.end() == pos:
            raise SoqlError(f"unexpected token: '{text[pos:].strip()[:20]}'")
        pos = match.end()
        kind = match.lastgroup or ""
        tokens.append((kind, match.group(kind)))
    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.i = 0

    def peek(self, offset: int = 0) -> tuple[str | None, str | None]:
        j = self.i + offset
        return self.tokens[j] if j < len(self.tokens) else (None, None)

    def next(self) -> tuple[str | None, str | None]:
        tok = self.peek()
        self.i += 1
        return tok

    def at_kw(self, *words: str) -> bool:
        kind, value = self.peek()
        return kind == "ident" and value.upper() in words

    def accept_kw(self, *words: str) -> bool:
        if self.at_kw(*words):
            self.i += 1
            return True
        return False

    def expect_kw(self, word: str) -> None:
        if not self.accept_kw(word):
            raise SoqlError(f"unexpected token: '{self.peek()[1] or 'end of query'}' (expected {word})")

    def accept_punct(self, char: str) -> bool:
        if self.peek() == ("punct", char):
            self.i += 1
            return True
        return False

    def expect_punct(self, char: str) -> None:
        if not self.accept_punct(char):
            raise SoqlError(f"unexpected token: '{self.peek()[1] or 'end of query'}' (expected {char})")

    def ident(self) -> str:
        kind, value = self.next()
        if kind != "ident":
            raise SoqlError(f"unexpected token: '{value or 'end of query'}'")
        return value

    def integer(self) -> int:
        kind, value = self.next()
        if kind != "number" or "." in value:
            raise SoqlError(f"unexpected token: '{value or 'end of query'}' (expected an integer)")
        return int(value)

    def value(self) -> Any:
        kind, value = self.next()
        if kind == "string":
            return _unescape(value[1:-1])
        if kind == "number":
            return float(value) if "." in value else int(value)
        if kind == "datetime":
            return value
        if kind == "ident" and value.lower() in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[value.lower()]
        raise SoqlError(f"unexpected token: '{value or 'end of query'}'")

    # WHERE grammar: or > and > not > term
    def parse_or(self) -> Any:
        node = self.parse_and()
        while self.accept_kw("OR"):
            node = ("or", node, self.parse_and())
        return node

    def parse_and(self) -> Any:
        node = self.parse_not()
        while self.accept_kw("AND"):
            node = ("and", node, self.parse_not())
        return node

    def parse_not(self) -> Any:
        if self.accept_kw("NOT"):
            return ("not", self.parse_not())
        return self.parse_term()

    def parse_term(self) -> Any:
        if self.accept_punct("("):
            node = self.parse_or()
            self.expect_punct(")")
            return node
        path = self.ident()
        negate = self.accept_kw("NOT")
        if self.accept_kw("IN"):
            self.expect_punct("(")
            values = [self.value()]
            while self.accept_punct(","):
                values.append(self.value())
            self.expect_punct(")")
            node: Any = ("in", path, values)
        elif self.accept_kw("LIKE"):
            node = ("like", path, self.value())
        else:
            if negate:
                raise SoqlError("unexpected token: NOT")
            kind, op = self.next()
            if kind != "op":
                raise SoqlError(f"unexpected token: '{op or 'end of query'}'")
            return ("cmp", path, op, self.value())
        return ("not", node) if negate else node


def parse(text: str) -> Query:
    parser = _Parser(tokenize(text))
    query = Query()
    parser.expect_kw("SELECT")
    if parser.at_kw("COUNT") and parser.peek(1) == ("punct", "(") and parser.peek(2) == ("punct", ")"):
        parser.i += 3
        query.is_count = True
    else:
        query.fields.append(parser.ident())
        while parser.accept_punct(","):
            query.fields.append(parser.ident())
    parser.expect_kw("FROM")
    query.sobject = parser.ident()
    if parser.accept_kw("WHERE"):
        query.where = parser.parse_or()
    if parser.accept_kw("ORDER"):
        parser.expect_kw("BY")
        while True:
            path = parser.ident()
            descending = parser.accept_kw("DESC")
            if not descending:
                parser.accept_kw("ASC")
            if parser.accept_kw("NULLS") and not parser.accept_kw("FIRST", "LAST"):
                raise SoqlError("unexpected token after NULLS (expected FIRST or LAST)")
            query.order_by.append((path, descending))
            if not parser.accept_punct(","):
                break
    if parser.accept_kw("LIMIT"):
        query.limit = parser.integer()
    if parser.accept_kw("OFFSET"):
        query.offset = parser.integer()
    if parser.i < len(parser.tokens):
        raise SoqlError(f"unexpected token: '{parser.peek()[1]}'")
    return query


def fields_in(node: Any) -> list[str]:
    """All field paths referenced by a WHERE tree."""
    if node is None:
        return []
    if node[0] in ("and", "or"):
        return fields_in(node[1]) + fields_in(node[2])
    if node[0] == "not":
        return fields_in(node[1])
    return [node[1]]  # cmp / in / like


def _norm(value: Any) -> Any:
    return value.lower() if isinstance(value, str) else value


def _like_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
        i += 1
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


def _compare(actual: Any, op: str, expected: Any) -> bool:
    if expected is None:
        return actual is None if op == "=" else (actual is not None if op in ("!=", "<>") else False)
    if actual is None:
        return op in ("!=", "<>")
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            actual = float(actual)
        except (TypeError, ValueError):
            return False
    elif isinstance(expected, str):
        actual, expected = str(actual).lower(), expected.lower()
    if op == "=":
        return actual == expected
    if op in ("!=", "<>"):
        return actual != expected
    if op == "<":
        return actual < expected
    if op == ">":
        return actual > expected
    if op == "<=":
        return actual <= expected
    return actual >= expected


def evaluate(node: Any, getter: Callable[[str], Any]) -> bool:
    """Evaluate a WHERE tree; ``getter(path)`` returns the value of a field for the current record."""
    kind = node[0]
    if kind == "or":
        return evaluate(node[1], getter) or evaluate(node[2], getter)
    if kind == "and":
        return evaluate(node[1], getter) and evaluate(node[2], getter)
    if kind == "not":
        return not evaluate(node[1], getter)
    if kind == "cmp":
        return _compare(getter(node[1]), node[2], node[3])
    if kind == "in":
        return _norm(getter(node[1])) in [_norm(v) for v in node[2]]
    actual = getter(node[1])  # like
    return actual is not None and _like_regex(str(node[2])).fullmatch(str(actual)) is not None
