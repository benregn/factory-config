import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from factory.control.config import Config
from factory.control.transport import FactoryError, Runner, TransientError
from factory.dashboard import logpipe

_MISSING = object()


def record_line(
    message=_MISSING,
    *,
    level="info",
    target="worker-test",
    timestamp=1736976000000,
    cursor="c1",
    execution=_MISSING,
    map_indices=None,
) -> str:
    record = {"level": level, "target": target}
    if message is not _MISSING:
        record["message"] = message
    event = {
        "runId": "run-test",
        "cursor": cursor,
        "timestamp": timestamp,
        "record": record,
    }
    if execution is not _MISSING:
        event["execution"] = execution
    if map_indices is not None:
        event["mapIndices"] = map_indices
    return json.dumps(event, ensure_ascii=False, separators=(",", ":"))


def labeled(label: str, text: str, **kwargs) -> str:
    return record_line(f"[{label}] {text}", **kwargs)


class RunnerShim:
    remote_path = staticmethod(Runner.remote_path)
    remote_arg = staticmethod(Runner.remote_arg)


class ProbeRunner(RunnerShim):
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def probe(self, remote, *, timeout=None):
        self.calls.append((remote, timeout))
        if self.error is not None:
            raise self.error
        return self.result


def cfg():
    return Config(
        db_path=Path("unused.db"),
        worker="unused-worker",
        driver_dir="~/factory-work/_driver",
        devenv_bin="~/.nix-profile/bin/devenv",
    )


class LogpipeProtocolTest(unittest.TestCase):
    def test_remote_command_byte_shape(self):
        remote = logpipe.build_remote(cfg(), RunnerShim(), 10, "run-42", 200)
        self.assertEqual(
            remote,
            'cd "$HOME"/factory-work/_driver && '
            '{ timeout -k 2s 10s "$HOME"/.nix-profile/bin/devenv'
            " --profile factory shell zeroshot logs run-42"
            ' 2>&1; echo "__FACTORY_RC__$?"; } | tail -n 201',
        )

    def test_classify_success_and_cutoffs(self):
        cases = [
            ("0", False),
            ("124", True),
            ("137", True),
        ]
        for rc, cutoff in cases:
            with self.subTest(rc=rc):
                tail, got = logpipe.classify(
                    f"line one\nline two\n__FACTORY_RC__{rc}\n", 0
                )
                self.assertEqual(tail, "line one\nline two")
                self.assertEqual(got, cutoff)

    def test_classify_producer_failure(self):
        with self.assertRaises(FactoryError) as caught:
            logpipe.classify("boom: no such run\n__FACTORY_RC__1\n", 0)
        self.assertIn("zeroshot logs exited 1", str(caught.exception))
        self.assertIn("boom: no such run", str(caught.exception))

    def test_classify_missing_marker_and_probe_failure_status(self):
        with self.assertRaises(FactoryError) as missing:
            logpipe.classify("line without a marker", 0)
        self.assertIn("logs rc=0", str(missing.exception))

        with self.assertRaises(FactoryError) as failed:
            logpipe.classify("", 3, "remote pipe broke")
        self.assertIn("logs rc=3: remote pipe broke", str(failed.exception))

    def test_log_fragment_probe_failure_propagates_as_transport(self):
        runner = ProbeRunner(error=TransientError("ssh transport: down"))
        with self.assertRaises(TransientError):
            logpipe.log_fragment(runner, cfg(), 10, "run-42", 200)
        self.assertEqual(runner.calls[0][1], 35)

    def test_log_fragment_renders_probe_stdout(self):
        stdout = record_line("hello") + "\n__FACTORY_RC__0\n"
        runner = ProbeRunner(
            result=SimpleNamespace(stdout=stdout, returncode=0, stderr="")
        )
        html = logpipe.log_fragment(runner, cfg(), 10, "run-42", 200)
        self.assertIn("hello", html)
        self.assertIn('id="lograw"', html)


class LogpipeAssembleTest(unittest.TestCase):
    def test_chunked_payloads_reassemble_across_two_and_three_records(self):
        part1 = '{"a":"abc'
        part2 = 'def","n":'
        part3 = "1}"
        whole = part1 + part2 + part3
        cases = [
            ("two chunks", [part1, part2 + part3]),
            ("three chunks", [part1, part2, part3]),
        ]
        for name, parts in cases:
            with self.subTest(name):
                text = "\n".join(
                    labeled("alpha", part, cursor=f"c{i}")
                    for i, part in enumerate(parts)
                )
                items = logpipe.assemble(text)
                self.assertEqual([item.kind for item in items], ["payload"])
                self.assertEqual(items[0].text, whole)
                self.assertEqual(items[0].label, "alpha")
                rec = items[0].rec
                assert rec is not None
                self.assertEqual(rec["cursor"], "c0")

    def test_interleaved_labels_reassemble_independently(self):
        alpha1 = '{"a":"abc'
        alpha2 = 'def"}'
        beta1 = '{"b":"xyz'
        beta2 = '123"}'
        text = "\n".join(
            [
                labeled("alpha", alpha1, cursor="a1"),
                labeled("beta", beta1, cursor="b1"),
                record_line("ordinary", cursor="plain"),
                labeled("alpha", alpha2, cursor="a2"),
                labeled("beta", beta2, cursor="b2"),
            ]
        )
        items = logpipe.assemble(text)
        self.assertEqual(
            [(item.kind, item.label) for item in items],
            [("record", ""), ("payload", "alpha"), ("payload", "beta")],
        )
        self.assertEqual(items[1].text, alpha1 + alpha2)
        self.assertEqual(items[2].text, beta1 + beta2)

    def test_unicode_line_separator_inside_json_string_never_splits_record(self):
        text = record_line("part one\u2028part two")
        items = logpipe.assemble(text)
        self.assertEqual([item.kind for item in items], ["record"])
        html = logpipe.render(text)
        self.assertIn("part one\u2028part two", html)
        self.assertEqual(html.count('class="logrow"'), 1)

    def test_truncated_clean_start_and_mid_structure_chunks_become_fragments(self):
        part1 = '{"a":"abc'
        part2 = 'def","n":'
        items = logpipe.assemble(
            "\n".join([labeled("alpha", part1), labeled("alpha", part2)])
        )
        self.assertEqual([item.kind for item in items], ["fragment"])
        self.assertEqual(items[0].text, part1 + part2)
        html = logpipe.render(labeled("alpha", part1))
        self.assertIn("JSON fragment", html)
        self.assertIn("{&quot;a&quot;:&quot;abc", html)

    def test_fresh_message_start_flushes_old_pending_fragment(self):
        text = "\n".join(
            [
                labeled("alpha", '{"a":"abc'),
                labeled("alpha", "New message"),
            ]
        )
        items = logpipe.assemble(text)
        self.assertEqual([item.kind for item in items], ["fragment", "record"])
        self.assertEqual(items[0].text, '{"a":"abc')

    def test_end_of_stream_fragments_flush_after_complete_rows_in_key_order(self):
        text = "\n".join(
            [
                labeled("alpha", '{"a":"abc'),
                record_line("complete"),
                labeled("beta", '{"b":"xyz'),
            ]
        )
        items = logpipe.assemble(text)
        self.assertEqual(
            [(item.kind, item.label) for item in items],
            [("record", ""), ("fragment", "alpha"), ("fragment", "beta")],
        )

    def test_chunk_cap_flushes_before_the_stream_ends(self):
        first = '{"x":"' + "a" * 100
        continuations = ["a" * 100 for _ in range(24)]
        lines = [labeled("alpha", first)] + [
            labeled("alpha", part, cursor=f"c{i}")
            for i, part in enumerate(continuations)
        ]
        lines.append("noise after")
        items = logpipe.assemble("\n".join(lines))
        self.assertEqual(items[0].kind, "fragment")
        self.assertEqual(items[-1].kind, "noise")
        self.assertLess(
            next(i for i, item in enumerate(items) if item.kind == "fragment"),
            next(i for i, item in enumerate(items) if item.kind == "noise"),
        )

    def test_joined_size_cap_flushes_before_the_stream_ends(self):
        first = '{"x":"' + "a" * 10_000
        continuations = ["a" * 10_000 for _ in range(8)]
        lines = [labeled("alpha", first)] + [
            labeled("alpha", part, cursor=f"c{i}")
            for i, part in enumerate(continuations)
        ]
        lines.append("noise after")
        items = logpipe.assemble("\n".join(lines))
        self.assertEqual(items[0].kind, "fragment")
        self.assertGreater(len(items[0].text), 65_536)
        self.assertLess(
            next(i for i, item in enumerate(items) if item.kind == "fragment"),
            next(i for i, item in enumerate(items) if item.kind == "noise"),
        )

    def test_noise_and_whitespace_only_lines(self):
        noise = [
            "plain stderr noise",
            '"a json string is not a record"',
            "123",
            '{"not":"a record event"}',
        ]
        text = "\n".join([noise[0], " \t  ", noise[1], noise[2], noise[3]])
        items = logpipe.assemble(text)
        self.assertEqual([item.kind for item in items], ["noise"] * 4)
        self.assertEqual([item.text for item in items], noise)

    def test_crlf_record_parses_but_noise_keeps_its_original_line(self):
        text = record_line("crlf") + "\r\nnoise line\r"
        items = logpipe.assemble(text)
        self.assertEqual([item.kind for item in items], ["record", "noise"])
        self.assertEqual(items[1].text, "noise line\r")

    def test_label_with_structure_characters_is_rejected_as_a_label(self):
        items = logpipe.assemble(labeled("bad,label", '{"a":"abc'))
        self.assertEqual(items[0].kind, "fragment")
        self.assertEqual(items[0].label, "")

    def test_non_string_message_coerces_to_compact_json_text(self):
        items = logpipe.assemble(record_line({"a": 1, "b": [True, None]}))
        self.assertEqual([item.kind for item in items], ["payload"])
        self.assertEqual(items[0].text, '{"a":1,"b":[true,null]}')


class LogpipeRenderTest(unittest.TestCase):
    def test_row_chrome_timestamp_level_target_execution_and_indices(self):
        execution = "exec-1234567890abcdef"
        text = record_line(
            "hello",
            level="error",
            target="run-supervisor",
            execution=execution,
            map_indices=[1, 2],
        )
        html = logpipe.render(text)
        self.assertIn('data-lv="error"', html)
        self.assertIn("21:20:00", html)  # server-formatted UTC
        self.assertIn("ERROR", html)
        self.assertIn("run-supervisor · exec-123456789…", html)
        self.assertIn(f'title="exec {execution}"', html)
        self.assertIn("[1,2]", html)

    def test_double_encoded_payload_renders_as_tree(self):
        html = logpipe.render(record_line('"{\\"a\\":1,\\"b\\":[true,null]}"'))
        self.assertIn(
            "<summary>JSON {&quot;a&quot;:1,&quot;b&quot;:[true,null]}</summary>", html
        )
        self.assertIn('<span class="jk">a</span>', html)
        self.assertIn('<span class="jv jn">1</span>', html)
        self.assertNotIn("JSON fragment", html)

    def test_double_encoded_plain_prose_renders_unquoted(self):
        html = logpipe.render(record_line('"plain prose"'))
        self.assertIn("<span>plain prose</span>", html)
        self.assertNotIn("&quot;plain prose&quot;", html)

    def test_post_unquote_label_renders_with_closing_bracket(self):
        html = logpipe.render(record_line('"[alpha] {\\"a\\":1}"'))
        self.assertIn("<span>[alpha] </span>", html)
        self.assertIn("<summary>JSON {&quot;a&quot;:1}</summary>", html)
        self.assertNotIn("[alpha\n", html)

    def test_spans_in_prose_render_multiple_trees_interleaved_with_text(self):
        html = logpipe.render(record_line('before {"a":1} middle [1,2] after'))
        self.assertEqual(html.count('<details class="ljson">'), 2)
        self.assertIn("before ", html)
        self.assertIn(" middle ", html)
        self.assertIn(" after", html)
        self.assertIn('<span class="jk">a</span>', html)
        self.assertIn('<span class="jk">[0]</span>', html)

    def test_span_boundary_rejections_do_not_carve_mid_structure_slices(self):
        cases = [
            'tail ,"files":[{"x":1}] end',
            'before {"a":1}, after',
            "before {'a':1} after",
        ]
        for message in cases:
            with self.subTest(message=message):
                html = logpipe.render(record_line(message))
                self.assertNotIn('<details class="ljson">', html)

    def test_redacted_message_is_muted(self):
        html = logpipe.render(record_line("<redacted: message exceeded bounds>"))
        self.assertIn(
            '<span class="mut">&lt;redacted: message exceeded bounds&gt;</span>', html
        )

    def test_whole_json_payload_is_not_clipped_by_assembly(self):
        valid_long = json.dumps({"x": "a" * 9000}, separators=(",", ":"))
        html = logpipe.render(record_line(valid_long))
        self.assertNotIn("JSON fragment", html)
        self.assertIn('<span class="jk">x</span>', html)
        self.assertIn("a" * 9000, html)

    def test_overlong_chunks_reassemble_without_losing_content(self):
        first = '{"x":"' + "a" * 9000
        second = '"}'
        text = "\n".join([labeled("alpha", first), labeled("alpha", second)])
        items = logpipe.assemble(text)
        self.assertEqual([item.kind for item in items], ["payload"])
        self.assertEqual(items[0].text, first + second)
        html = logpipe.render(text)
        self.assertIn('<span class="jk">x</span>', html)
        self.assertIn("a" * 9000, html)

    def test_long_incomplete_payload_fragment_keeps_full_text(self):
        first = '{"x":"' + "a" * 20_000
        items = logpipe.assemble(labeled("alpha", first))
        self.assertEqual([item.kind for item in items], ["fragment"])
        self.assertEqual(items[0].text, first)
        html = logpipe.render(labeled("alpha", first))
        self.assertIn("a" * 20_000, html)

    def test_plain_message_over_8192_chars_is_clipped_and_marked(self):
        text = record_line("a" * 8200)
        rows = logpipe.render_rows(logpipe.assemble(text))
        self.assertIn("a" * 8192 + '</span><span class="mut"> …truncated</span>', rows)
        self.assertNotIn("a" * 8193, rows)

    def test_message_clip_counts_utf16_units_like_the_browser(self):
        # 5000 astral characters are 10000 UTF-16 code units; the browser's
        # 8192-unit clip keeps 4096 of them, not 5000.
        rows = logpipe.render_rows(logpipe.assemble(record_line("😀" * 5000)))
        self.assertIn("😀" * 4096 + '</span><span class="mut"> …truncated</span>', rows)
        self.assertNotIn("😀" * 4097, rows)

    def test_script_in_payload_is_escaped_in_rows_and_raw_view(self):
        text = record_line(
            json.dumps({"x": "<script>alert(1)</script>"}, separators=(",", ":"))
        )
        html = logpipe.render(text)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_raw_view_carries_verbatim_tail_escaped(self):
        tail = record_line("hello") + "\nnoise <tag>"
        html = logpipe.render(tail)
        self.assertIn('<pre id="lograw" style="display:none">', html)
        self.assertIn("noise &lt;tag&gt;", html)
        self.assertIn('<span class="lograwline">noise &lt;tag&gt;</span>', html)

    def test_cutoff_is_a_warn_row_and_raw_annotation(self):
        cutoff = logpipe.cutoff_annotation(10)
        html = logpipe.render("line one", cutoff)
        self.assertIn('<span class="lograwline warn">' + cutoff + "</span>", html)
        self.assertIn("line one\n" + cutoff, html)

    def test_noise_line_with_cutoff_words_does_not_inherit_warn_style(self):
        cutoff = logpipe.cutoff_annotation(10)
        html = logpipe.render(cutoff)
        self.assertIn('<span class="lograwline">' + cutoff + "</span>", html)
        self.assertNotIn('<span class="lograwline warn">', html)

    def test_empty_tail_renders_the_legacy_empty_placeholder_row(self):
        html = logpipe.render("")
        self.assertIn('<span class="lograwline">(empty)</span>', html)
        self.assertIn('<pre id="lograw" style="display:none"></pre>', html)

    def test_missing_and_null_messages_render_as_empty_cells(self):
        for line in (record_line(), record_line(None)):
            with self.subTest(line=line):
                html = logpipe.render(line)
                self.assertIn('<div class="lmsg"><span></span></div>', html)


if __name__ == "__main__":
    unittest.main()
