"""Bounded, source-preserving Caddyfile subset. No imports or substitutions.

Offsets index the original Python string. Lines and columns start at one,
tabs count as one character and end positions are exclusive. Block delimiters
belong to their enclosing node, never to a directive's argument list.
"""

import re
from array import array
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

MAX_BYTES = 1 << 20
MAX_TOKENS = 16_384
MAX_DEPTH = 32


@dataclass(frozen=True, slots=True)
class Token:
    value: str = field(repr=False)
    line: int
    column: int
    end_line: int
    end_column: int
    start: int
    end: int
    quoted: bool = False

    def location(self) -> dict[str, int]:
        return {
            "line": self.line,
            "column": self.column,
            "end_line": self.end_line,
            "end_column": self.end_column,
            "start": self.start,
            "end": self.end,
        }


@dataclass(slots=True)
class Node:
    tokens: list[Token]
    children: list["Node"] | None
    start: int
    end: int
    opening: Token | None = None
    closing: Token | None = None

    @property
    def single_value(self) -> Token | None:
        """One argument with its original span. A nested block is never a value."""
        return (
            self.tokens[1] if len(self.tokens) == 2 and self.children is None else None
        )

    def location(self) -> dict[str, int]:
        first = self.tokens[0] if self.tokens else self.opening
        last = self.closing or self.tokens[-1]
        return {
            "line": first.line,
            "column": first.column,
            "end_line": last.end_line,
            "end_column": last.end_column,
            "start": self.start,
            "end": self.end,
        }


class ParseError(ValueError):
    def __init__(self, code: str, token: Token):
        # Never attach a token or include its contents in diagnostics.
        super().__init__(code)
        self.code = code
        self.location = token.location()


def walk(nodes: Iterable[Node]) -> Iterator[Node]:
    for node in nodes:
        yield node
        if node.children:
            yield from walk(node.children)


def _lines(source: str) -> Iterator[list[Token]]:
    """Group tokens by logical lines, preserving physical spans across newlines."""
    size = len(source)
    if size > MAX_BYTES or len(source.encode("utf-8")) > MAX_BYTES:
        raise ParseError("limit_size", Token("", 1, 1, 1, 2, 0, 1))

    starts = array("I", [0])
    starts.extend(m.end() for m in re.finditer("\n", source))

    def token(start: int, end: int, value: str = "", quoted: bool = False) -> Token:
        first = bisect_right(starts, start)
        last = bisect_right(starts, end)
        return Token(
            value,
            first,
            1 + start - starts[first - 1],
            last,
            1 + end - starts[last - 1],
            start,
            end,
            quoted,
        )

    bad = re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)", source)
    if bad:
        raise ParseError("syntax_character", token(bad.start(), bad.end()))

    words = []
    count = 0
    i = int(source.startswith("\ufeff"))
    while i < size:
        ch = source[i]
        if ch.isspace():
            if ch == "\n" and words:
                yield words
                words = []
            i += 1
            continue

        # Caddy recognizes # at the start of a token, not inside a URI.
        if ch == "#":
            end = source.find("\n", i)
            if end == -1:
                break
            slash = source.find("\\", i, end)
            if words and slash != -1:
                # A backslash in a trailing comment can join the next directive.
                raise ParseError("unsupported_escape", token(slash, slash + 1))
            i = end
            continue

        if source.startswith("\\\n", i) or source.startswith("\\\r\n", i):
            i += 2 if source[i + 1] == "\n" else 3
            if i == size:
                raise ParseError("syntax_continuation", token(i - 1, i))
            continue

        count += 1
        if count > MAX_TOKENS:
            raise ParseError("limit_tokens", token(i, i + 1))

        start = i
        if ch in ('"', "`"):
            value = []
            i += 1
            while i < size and source[i] != ch:
                # Double quotes only unescape \". Backtick strings are literal.
                if ch == '"' and source[i] == "\\" and i + 1 < size:
                    if source[i + 1] != '"':
                        value.append("\\")
                    i += 1
                value.append(source[i])
                i += 1
            if i == size:
                raise ParseError("syntax_quote", token(start, i))
            i += 1
            if i < size and not source[i].isspace():
                raise ParseError("syntax_separator", token(i, i + 1))
            words.append(token(start, i, "".join(value), quoted=True))
            continue

        if source.startswith("<<", i):
            raise ParseError("unsupported_heredoc", token(i, i + 2))
        while i < size and not source[i].isspace():
            if source[i] == "\\":
                if i + 1 == size:
                    raise ParseError("syntax_continuation", token(i, i + 1))
                following = source[i + 1]
                if following in "\r\n":
                    break
                if following.isspace() or following in '<#"`':
                    raise ParseError("unsupported_escape", token(i, i + 2))
                i += 1
            i += 1
        words.append(token(start, i, source[start:i]))
    if words:
        yield words


def _block(lines: Iterator[list[Token]], depth: int, opening: Token | None):
    nodes = []
    for words in lines:
        for word in words:
            if word.quoted:
                continue
            if word.value == "}" and (len(words) != 1 or opening is None):
                raise ParseError("syntax_close", word)
            if word.value == "{" and word is not words[-1]:
                raise ParseError("syntax_open", word)

        first, last = words[0], words[-1]
        if last.value == "}" and not last.quoted:
            return nodes, last
        if last.value == "{" and not last.quoted:
            if depth >= MAX_DEPTH:
                raise ParseError("limit_depth", last)
            if len(words) == 1 and (depth or nodes):
                raise ParseError("syntax_anonymous_block", last)
            children, close = _block(lines, depth + 1, last)
            nodes.append(
                Node(words[:-1], children, first.start, close.end, last, close)
            )
        else:
            nodes.append(Node(words, None, first.start, last.end))
    if opening is not None:
        raise ParseError("syntax_unclosed", opening)
    return nodes, None


def parse(source: str) -> list[Node]:
    nodes, _ = _block(_lines(source), 0, None)
    if not nodes:
        raise ParseError("syntax_empty", Token("", 1, 1, 1, 1, 0, 0))
    return nodes
