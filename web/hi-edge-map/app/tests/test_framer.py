from hi_edge_map.serial_worker import LineFramer


def test_line_framer_reassembles_partial_crlf_lines():
    framer = LineFramer(max_line_length=256)

    assert framer.feed(b"$GNG") == []
    assert framer.feed(b"GA,,,,,,0,,,,,,,,*78\r\n") == ["$GNGGA,,,,,,0,,,,,,,,*78"]


def test_line_framer_flushes_oversized_lines_and_recovers():
    framer = LineFramer(max_line_length=5)

    assert framer.feed(b"abcdef") == ["abcdef"]
    assert framer.feed(b"$ok\n") == ["$ok"]


def test_line_framer_recovers_when_next_sentence_lacks_newline():
    framer = LineFramer(max_line_length=256)

    lines = framer.feed(b"#INSPVAXA,COM1,partial$GNGGA,,,,,,0,,,,,,,,*78\r\n")

    assert lines == ["#INSPVAXA,COM1,partial", "$GNGGA,,,,,,0,,,,,,,,*78"]
