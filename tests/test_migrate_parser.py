"""Offline source span and grammar checks for the migration reader."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from migrate.parser import MAX_BYTES, MAX_DEPTH, MAX_TOKENS, ParseError, parse, walk


def values(node):
    return [word.value for word in node.tokens]


class CaddyfileParserTests(unittest.TestCase):
    def test_nested_blocks_and_named_matcher(self):
        source = """# footer below is a comment
{
    admin off
}

http://east.test:8800 { # first site
    @name {
        path /a
    }
    handle @name {
        reverse_proxy 127.0.0.1:9001 {
            header_up Host {upstream_hostport}
        }
    }
    handle {
    }
}
http://west.test:8800 {
    redir /from /to?{query} 307
} # ignored }
"""
        options, east, west = parse(source)
        self.assertEqual(options.tokens, [])
        self.assertEqual([values(n) for n in options.children], [["admin", "off"]])
        self.assertEqual(values(east.children[0]), ["@name"])
        self.assertEqual(values(east.children[1]), ["handle", "@name"])
        self.assertEqual(east.children[2].children, [])
        self.assertIsNone(west.children[0].children)
        self.assertEqual(
            values(west.children[0]), ["redir", "/from", "/to?{query}", "307"]
        )
        nested = east.children[1].children[0].children[0]
        self.assertEqual(values(nested), ["header_up", "Host", "{upstream_hostport}"])
        self.assertEqual(
            source[nested.start : nested.end], "header_up Host {upstream_hostport}"
        )
        self.assertEqual(
            [node.location()["line"] for node in walk([options, east, west])],
            [2, 3, 6, 7, 8, 10, 11, 12, 15, 18, 19],
        )
        self.assertEqual(source[west.end - 1 : west.end], "}")
        self.assertEqual(west.location()["end_column"], 2)

    def test_original_character_offsets(self):
        source = '\ufeff{\r\n\trespond "문자 😀" 200\r\n}\r\n'
        node = parse(source)[0]
        self.assertEqual(node.opening.start, 1)
        self.assertEqual(node.location()["column"], 2)
        self.assertEqual(node.closing.line, 3)
        response = node.children[0]
        self.assertEqual(response.location()["column"], 2)
        quoted = response.tokens[1]
        self.assertEqual(quoted.value, "문자 😀")
        self.assertEqual(
            quoted.location(),
            {
                "line": 2,
                "column": 10,
                "end_line": 2,
                "end_column": 16,
                "start": 13,
                "end": 19,
            },
        )
        self.assertEqual(source[quoted.start : quoted.end], '"문자 😀"')
        self.assertEqual(response.tokens[2].column, 17)

    def test_quotes_escapes_and_comments(self):
        source = r"""respond "a \"quoted\" \n # @@ \\ text" 201
respond `x#y \foo " #` 202
respond "{" 203
respond `}`
respond ""
redir /from /there#section 308 # comment
"""
        nodes = parse(source)
        self.assertEqual(
            values(nodes[0]), ["respond", r'a "quoted" \n # @@ \\ text', "201"]
        )
        self.assertEqual(values(nodes[1]), ["respond", r'x#y \foo " #', "202"])
        self.assertEqual(values(nodes[2]), ["respond", "{", "203"])
        self.assertEqual(values(nodes[3]), ["respond", "}"])
        self.assertTrue(nodes[3].tokens[1].quoted)
        self.assertEqual(values(nodes[4]), ["respond", ""])
        self.assertEqual(values(nodes[5]), ["redir", "/from", "/there#section", "308"])

    def test_probe_block_preserves_quoted_value_spans(self):
        source = (
            "reverse_proxy 127.0.0.1:9010 {\r\n"
            " health_headers {\r\n"
            '\tX-Probe "zone one" # comment\r\n'
            " User-Agent one two\r\n"
            " }\r\n"
            " health_method HEAD\r\n"
            "}"
        )
        headers, method = parse(source)[0].children
        field, multiple = headers.children
        self.assertIsNone(headers.single_value)
        self.assertIsNone(multiple.single_value)
        self.assertEqual(method.single_value.value, "HEAD")
        t = field.single_value
        self.assertEqual((t.line, t.column, t.value), (3, 10, "zone one"))
        self.assertEqual(source[t.start : t.end], '"zone one"')
        self.assertNotIn("zone one", repr(field))

    def test_logical_lines_keep_physical_positions(self):
        source = 'respond "line one\nline two" 200\nheader X \\\r\n  value\n'
        response, header = parse(source)
        body = response.tokens[1]
        self.assertEqual(body.value, "line one\nline two")
        self.assertEqual((body.line, body.end_line, body.end_column), (1, 2, 10))
        self.assertEqual(response.tokens[2].line, 2)
        self.assertEqual(values(header), ["header", "X", "value"])
        self.assertEqual(header.tokens[2].column, 3)
        self.assertEqual(header.tokens[2].line, 4)
        self.assertEqual(header.location()["end_line"], 4)

    def test_no_side_effects_or_implicit_expansion(self):
        source = "(part) {\n import {$HOME}/data\n}\nimport part\n"
        snippet, invocation = parse(source)
        self.assertEqual(values(snippet), ["(part)"])
        self.assertEqual(values(snippet.children[0]), ["import", "{$HOME}/data"])
        self.assertEqual(values(invocation), ["import", "part"])

    def test_malformed_and_ambiguous_syntax(self):
        for text, code, line, col in (
            ("# empty", "syntax_empty", 1, 1),
            ('respond "bad', "syntax_quote", 1, 9),
            ("respond `bad", "syntax_quote", 1, 9),
            ('respond "a"b', "syntax_separator", 1, 12),
            ("respond <<EOF\na\nEOF", "unsupported_heredoc", 1, 9),
            ("respond p\\ q", "unsupported_escape", 1, 10),
            ("respond x\\", "syntax_continuation", 1, 10),
            ("x {\n respond a\n", "syntax_unclosed", 1, 3),
            ("x { respond a\n}", "syntax_open", 1, 3),
            ("x {\n {\n }\n}", "syntax_anonymous_block", 2, 2),
            ("x {\n} extra", "syntax_close", 2, 1),
            ("x {\n token }\n", "syntax_close", 2, 8),
            ("}", "syntax_close", 1, 1),
            ("x\raccess", "syntax_character", 1, 2),
            ("x\n\x00", "syntax_character", 2, 1),
        ):
            with self.subTest(code=code, line=line, column=col):
                with self.assertRaises(ParseError) as error:
                    parse(text)
                self.assertEqual(error.exception.code, code)
                location = error.exception.location
                self.assertEqual((location["line"], location["column"]), (line, col))

    def test_opaque_errors_and_repr(self):
        sentinel = "unpublished-diagnostic-marker"
        parsed = parse('respond "' + sentinel + '"')
        self.assertNotIn(sentinel, repr(parsed))
        with self.assertRaises(ParseError) as error:
            parse('respond "' + sentinel)
        self.assertNotIn(sentinel, repr(error.exception))
        self.assertNotIn(sentinel, repr(vars(error.exception)))

    def test_bounds(self):
        for text, code in (
            ("문" * (MAX_BYTES // 3 + 1), "limit_size"),
            ("x " * (MAX_TOKENS + 1), "limit_tokens"),
            ("x {\n" * (MAX_DEPTH + 1), "limit_depth"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(ParseError) as error:
                    parse(text)
                self.assertEqual(error.exception.code, code)

    def test_fixture_token_coverage(self):
        for kind, count in (("sites", 70), ("streams", 19)):
            source = (ROOT / "examples/m22" / kind / "Caddyfile.in").read_text()
            nodes = list(walk(parse(source)))
            self.assertEqual(len(nodes), count)
            # Every non-whitespace/non-comment character must be covered once.
            seen = bytearray(len(source))
            for node in nodes:
                for token in [*node.tokens, node.opening, node.closing]:
                    if token is not None:
                        for i in range(token.start, token.end):
                            seen[i] += 1
            self.assertLessEqual(max(seen), 1)
            residue = "".join(
                " " if n else ch for ch, n in zip(source, seen, strict=True)
            )
            self.assertTrue(
                all(
                    not line.strip() or line.lstrip().startswith("#")
                    for line in residue.splitlines()
                )
            )


if __name__ == "__main__":
    unittest.main()
