from __future__ import annotations

from app.stream.sse import DONE_MARKER, SseParser


def test_events_split_anywhere_are_reassembled() -> None:
    parser = SseParser()
    chunks = ['data: {"a":', "1}\n", '\ndata: {"b": 2}\n\n']
    payloads: list[str] = []
    for chunk in chunks:
        payloads.extend(parser.feed(chunk))
    assert payloads == ['{"a":1}', '{"b": 2}']


def test_done_marker_is_returned_verbatim() -> None:
    parser = SseParser()
    assert parser.feed("data: [DONE]\n\n") == [DONE_MARKER]


def test_crlf_line_endings_are_normalized() -> None:
    parser = SseParser()
    assert parser.feed('data: {"x": 1}\r\n\r\n') == ['{"x": 1}']


def test_comment_and_keepalive_lines_are_ignored() -> None:
    parser = SseParser()
    assert parser.feed(": keepalive\n\ndata: [DONE]\n\n") == [DONE_MARKER]


def test_incomplete_trailing_event_waits_for_more_input() -> None:
    parser = SseParser()
    assert parser.feed('data: {"partial": true}') == []
    assert parser.feed("\n\n") == ['{"partial": true}']


def test_flush_returns_trailing_event_without_blank_line() -> None:
    parser = SseParser()
    parser.feed("data: [DONE]")
    assert parser.flush() == [DONE_MARKER]


def test_multiline_data_is_joined() -> None:
    parser = SseParser()
    assert parser.feed("data: line1\ndata: line2\n\n") == ["line1\nline2"]
