import json

from loguru import logger

from playlist_porter.cli import build_parser
from playlist_porter.diagnostics import diagnostic_logger
from playlist_porter.logging_config import REDACTED, configure_logging, redact


def _log_records(path):
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split(" | ")
        data = json.loads(parts[-1]) if parts[-1].startswith("{") else {}
        head = parts[:-1] if data else parts
        if len(head) == 3:
            timestamp, level, message = head
            scope = None
        elif len(head) == 4:
            timestamp, level, scope, message = head
        else:
            raise AssertionError(f"malformed log line: {line}")
        record = {
            "time": timestamp,
            "level": level,
            "message": message,
            "scope": scope,
            "data": data,
            "line": line,
        }
        records.append(record)
    return records


def _messages(records):
    return [record["message"] for record in records]


def test_logging_flags_parse_before_or_after_subcommand() -> None:
    parser = build_parser()

    before = parser.parse_args(
        [
            "-vv",
            "--log",
            "match",
            "--config",
            "porter.json",
        ]
    )
    after = parser.parse_args(
        [
            "match",
            "--config",
            "porter.json",
            "-vv",
            "-l",
        ]
    )

    assert before.verbosity == 2
    assert before.debug_log is True
    assert after.verbosity == 2
    assert after.debug_log is True


def test_console_logging_includes_categorized_level_names(capsys) -> None:
    configure_logging(verbosity=2)

    logger.info("info example")
    logger.warning("warning example")
    logger.error("error example")
    logger.debug("debug example")

    captured = capsys.readouterr()
    assert "INFO" in captured.err
    assert "WARNING" in captured.err
    assert "ERROR" in captured.err
    assert "DEBUG" in captured.err


def test_diagnostic_records_are_file_only(tmp_path, capsys) -> None:
    setup = configure_logging(verbosity=2, debug_log=True, log_dir=tmp_path / "logs")
    assert setup.log_path is not None

    diagnostic_logger("match").debug("diagnostic detail", song="Alpha")
    logger.debug("console debug")

    captured = capsys.readouterr()
    records = _log_records(setup.log_path)
    assert "diagnostic detail" not in captured.err
    assert "console debug" in captured.err
    assert "diagnostic detail" in _messages(records)
    diagnostic_record = next(
        record for record in records if record["message"] == "diagnostic detail"
    )
    assert diagnostic_record["scope"] == "match"


def test_redact_replaces_nested_secret_values() -> None:
    payload = {
        "access_token": "token-value",
        "headers": {
            "Authorization": "Bearer abc123",
            "Cookie": "sessionid=abc123",
        },
        "client_secret": "secret-value",
        "nested": [
            {"refresh_token": "refresh-value"},
            "client_secret=visible-in-source",
            "QQ Music credential file is missing: C:\\Users\\me\\qqmusic.json",
        ],
        "platform": "spotify",
        "count": 3,
    }

    redacted = redact(payload)

    assert redacted["access_token"] == REDACTED
    assert redacted["headers"] == REDACTED
    assert redacted["client_secret"] == REDACTED
    assert redacted["nested"][0]["refresh_token"] == REDACTED
    assert redacted["nested"][1] == f"client_secret={REDACTED}"
    assert redacted["nested"][2] == f"QQ Music credential file is missing: {REDACTED}"
    assert redacted["platform"] == "spotify"
    assert redacted["count"] == 3
