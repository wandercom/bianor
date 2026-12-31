"""Reject bad --notice values without running tmux or reading a request."""
import argparse
import codecs
from contextlib import redirect_stderr
import io
from pathlib import Path
import random
import runpy
import sys
import tempfile
import unittest

from wake import runner

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/tmux-type"
Args = runpy.run_path(str(ADAPTER))["Args"]


class NoticeDiagnosticEncoding(unittest.TestCase):
    def setUp(self):
        self.parser = Args(prog="tmux-type", allow_abbrev=False)
        self.reference = argparse.ArgumentParser(prog="tmux-type", exit_on_error=False)
        for parser in (self.parser, self.reference):
            parser.add_argument("--notice", action="store_true")

    def diagnostic(self, value):
        # Get this Python version's wording independently of the adapter.
        with self.assertRaises(argparse.ArgumentError) as error:
            self.reference.parse_args(["--notice=" + value])
        return "tmux-type: " + str(error.exception)

    def reject(self, value):
        with self.assertRaises(SystemExit) as stopped:
            self.parser.parse_args(["--notice=" + value])
        self.assertEqual(stopped.exception.code, 2)

    def check_sequence(self, cases):
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="utf-8") as stream, redirect_stderr(stream):
            for encoding, value in cases:
                stream.reconfigure(encoding=encoding, errors="strict")
                start = raw.tell()
                self.reject(value)
                self.assertIs(sys.stderr, stream)
                self.assertEqual((stream.encoding, stream.errors), (encoding, "strict"))
                output = raw.getvalue()[start:]
                line = self.diagnostic(value) + "\n"
                self.assertEqual(output, line.encode(encoding, "backslashreplace"))

    def test_ascii_failure_then_ascii_and_utf8_controls(self):
        for value in ("é", "x" * 280 + "é"):
            with self.subTest(length=len(value)):
                self.check_sequence([
                    ("ascii", value), ("ascii", "e"),
                    ("utf-8", value), ("utf-8", "e"),
                ])

    def test_registered_error_handler_runs_once_per_replacement(self):
        records = []

        def annotate(error):
            records.append(error.object[error.start:error.end])
            return f"[{len(records)}]", error.end

        # Error handler names are process-wide, so use this test's own name.
        policy = self.id()
        codecs.register_error(policy, annotate)
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="utf-8") as stream, redirect_stderr(stream):
            stream.reconfigure(encoding="ascii", errors=policy)
            for value in ("é", "e", "Ω"):
                self.reject(value)
            self.assertEqual(records, ["é", "Ω"])
            expected = "".join(self.diagnostic(v) + "\n" for v in ("[1]", "e", "[2]"))
            self.assertEqual(raw.getvalue(), expected.encode("ascii"))
            self.assertIs(sys.stderr, stream)
            self.assertEqual((stream.encoding, stream.errors), ("ascii", policy))

    def check_utf8_alias(self, alias, replacement=None):
        raw = io.BytesIO()
        if hasattr(codecs, "unregister"):
            def utf8_alias(name):
                if name == alias:
                    return codecs.lookup("utf-8")

            codecs.register(utf8_alias)
            try:
                stream = io.TextIOWrapper(raw, encoding=alias)
            finally:
                codecs.unregister(utf8_alias)
        else:
            # Python 3.9 cannot unregister codecs. Expose the same stale name.
            class AliasedUTF8(io.TextIOWrapper):
                encoding = alias

            stream = AliasedUTF8(raw, encoding="utf-8")

        with stream, redirect_stderr(stream):
            self.assertEqual(stream.encoding, alias)
            if replacement is None:
                with self.assertRaises(LookupError):
                    codecs.lookup(stream.encoding)
            else:
                def new_alias(name):
                    if name == alias:
                        return codecs.lookup(replacement)

                codecs.register(new_alias)
                if hasattr(codecs, "unregister"):
                    self.addCleanup(codecs.unregister, new_alias)
                self.assertEqual(codecs.lookup(stream.encoding).name, replacement)
            for value in ("é", "e", "x" * 280 + "é"):
                with self.subTest(value=value):
                    start = raw.tell()
                    self.reject(value)
                    self.assertIs(sys.stderr, stream)
                    expected = (self.diagnostic(value) + "\n").encode("utf-8")
                    self.assertEqual(raw.getvalue()[start:], expected)

    def test_utf8_stream_outlives_its_encoding_alias(self):
        self.check_utf8_alias("utf8mb4")

    def test_utf8_stream_keeps_its_encoder_when_alias_is_reassigned(self):
        self.check_utf8_alias("notice_reassigned_encoding", replacement="ascii")

    def test_unencodable_fallback_leaves_stderr_usable(self):
        # CP864 cannot encode the ASCII percent sign, even after escaping the accent.
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="cp864") as stream, redirect_stderr(stream):
            self.reject("é%")
            start = raw.tell()
            self.reject("e")
            self.assertEqual(raw.getvalue()[start:], (self.diagnostic("e") + "\n").encode("cp864"))

    def test_repeated_rejections_across_encoding_changes(self):
        for seed in range(10):
            rng = random.Random(seed)
            values = ["", "e", "é", "x" * 280 + "é"]
            values.extend("x" * (n - 1) + suffix
                          for n in (199, 200, 201) for suffix in ("e", "é"))
            cases = [(enc, value) for enc in ("ascii", "utf-8") for value in values] * 2
            rng.shuffle(cases)
            self.parser.description = "café " * 80 if seed % 2 else ""
            with self.subTest(seed=seed):
                self.check_sequence(cases)

    def test_only_the_runner_excerpt_is_limited_to_200_characters(self):
        for length in (199, 200, 201):
            value = "x" * (length - len(self.diagnostic("é"))) + "é"
            line = self.diagnostic(value)
            with self.subTest(length=length), tempfile.TemporaryFile("w+", encoding="utf-8") as err:
                self.assertEqual(len(line), length)
                with redirect_stderr(err):
                    self.reject(value)
                self.assertEqual(runner._with_reason("exit status 2", err),
                                 "exit status 2: " + line[:200])
                err.seek(0)
                self.assertEqual(err.read(), line + "\n")

    def test_codec_errors_preserve_exit_and_later_diagnostics(self):
        # IDNA treats everything before the dot as one label. With the
        # diagnostic prefix, the accented version can raise plain UnicodeError.
        cases = (("idna", "cafe.fr"), ("idna", "café.fr"), ("undefined", "é"))
        for encoding, value in cases:
            raw = io.BytesIO()
            with self.subTest(encoding=encoding, value=value):
                with io.TextIOWrapper(raw, encoding="utf-8") as stream, redirect_stderr(stream):
                    stream.reconfigure(encoding=encoding, errors="strict")
                    self.reject(value)
                    self.assertIs(sys.stderr, stream)
                    stream.reconfigure(encoding="utf-8", errors="strict")
                    start = raw.tell()
                    self.reject("é")
                    expected = (self.diagnostic("é") + "\n").encode("utf-8")
                    self.assertEqual(raw.getvalue()[start:], expected)

    def test_iso2022_kr_keeps_the_next_korean_diagnostic_readable(self):
        # A failed write after 가 can lose the character set designation.
        # Decode the whole stream because the encoder only sends it once.
        strict_alias = self.id()
        codecs.register_error(strict_alias, codecs.strict_errors)
        cases = (("é", "strict"), ("가é", "strict"), ("가é", strict_alias),
                 ("가é", "surrogateescape"), ("가é", "surrogatepass"))
        for first, errors in cases:
            raw = io.BytesIO()
            with self.subTest(first=first, errors=errors):
                with io.TextIOWrapper(raw, encoding="utf-8") as stream, redirect_stderr(stream):
                    stream.reconfigure(encoding="iso2022_kr", errors=errors)
                    self.reject(first)
                    self.reject("가")
                    self.assertIs(sys.stderr, stream)
                    self.assertEqual((stream.encoding, stream.errors), ("iso2022_kr", errors))
                    lines = raw.getvalue().decode("iso2022_kr").splitlines(keepends=True)
                    self.assertEqual(lines[-1:], [self.diagnostic("가") + "\n"])

    def test_idna_rejection_does_not_buffer_a_partial_label(self):
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="utf-8") as stream, redirect_stderr(stream):
            stream.reconfigure(encoding="idna", errors="strict")
            self.reject("é.fr")
            self.reject("cafe.fr")
            # IDNA emits the last label of cafe.fr only at the next dot.
            self.reject("e.fr")
            self.assertIs(sys.stderr, stream)
            lines = raw.getvalue().decode("ascii").splitlines(keepends=True)
            self.assertIn(self.diagnostic("cafe.fr") + "\n", lines)

    def test_iso2022_kr_writer_keeps_the_next_korean_diagnostic_readable(self):
        writer = codecs.getwriter("iso2022_kr")
        reader = codecs.getreader("iso2022_kr")
        for wrapped in (False, True):
            raw = io.BytesIO()
            stream = (codecs.StreamReaderWriter(raw, reader, writer, errors="strict")
                      if wrapped else writer(raw, errors="strict"))
            with self.subTest(wrapped=wrapped), stream, redirect_stderr(stream):
                self.reject("가é")
                self.reject("가")
                self.assertIs(sys.stderr, stream)
                self.assertEqual(stream.errors, "strict")
                lines = raw.getvalue().decode("iso2022_kr").splitlines(keepends=True)
                self.assertEqual(lines[-1:], [self.diagnostic("가") + "\n"])
                self.assertEqual(lines[:-1], [self.diagnostic("가é").replace("é", r"\xe9") + "\n"])
