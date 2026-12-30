"""Redaction. The backstop, not the policy."""

import gzip
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog

from epc.logging import (
    MAX_VALUE_CHARS,
    OUTPUT_LOGGER,
    REDACTION,
    configure_logging,
    copy_to_log_file,
    get_logger,
    redact,
)


def call(**event: object) -> dict[str, object]:
    return dict(redact(None, "info", dict(event)))


def test_content_bearing_keys_are_replaced() -> None:
    """The previous implementation wrote whole email bodies to a file at DEBUG."""
    result = call(body="Confidential merger details", thread_id="t1")
    assert result["body"] == REDACTION
    assert result["thread_id"] == "t1"


def test_addresses_and_subjects_are_replaced() -> None:
    result = call(sender="a@example.com", subject="Re: salary", to="b@example.com")
    assert all(result[key] == REDACTION for key in ("sender", "subject", "to"))


def test_credentials_are_replaced() -> None:
    result = call(api_key="sk-real-key", token="ya29.real", credentials={"refresh": "x"})
    assert all(result[key] == REDACTION for key in ("api_key", "token", "credentials"))


def test_the_key_name_is_matched_case_insensitively() -> None:
    assert call(Body="secret")["Body"] == REDACTION


def test_a_long_value_under_an_allowed_key_is_still_capped() -> None:
    """Even a loggable key can carry more than a log line should."""
    result = call(query="x" * 5000)
    assert isinstance(result["query"], str)
    assert len(result["query"]) <= MAX_VALUE_CHARS + 1


def test_ordinary_facts_pass_through() -> None:
    result = call(thread_id="t1", count=42, priority="P1", elapsed=1.5)
    assert result == {"thread_id": "t1", "count": 42, "priority": "P1", "elapsed": 1.5}


# --------------------------------------------------------------------------
# Every line the process writes, not only ours
# --------------------------------------------------------------------------


@pytest.fixture
def restored_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger(OUTPUT_LOGGER).handlers.clear()
    logging.getLogger(OUTPUT_LOGGER).propagate = True
    structlog.reset_defaults()


def last_json_line(err: str) -> dict[str, object]:
    return dict(json.loads(err.strip().splitlines()[-1]))


def test_a_library_record_is_rendered_and_capped_like_our_own(
    capsys: pytest.CaptureFixture[str], restored_logging: None
) -> None:
    """The Google and AWS clients log through the standard library. Those lines
    used to bypass both the JSON renderer and redaction."""
    configure_logging(json_output=True)
    logging.getLogger("googleapiclient.discovery").warning("request body: %s", "x" * 5000)

    line = last_json_line(capsys.readouterr().err)
    assert line["level"] == "warning"
    assert isinstance(line["event"], str)
    assert len(line["event"]) <= MAX_VALUE_CHARS + 1


def test_our_own_events_are_still_redacted(capsys: pytest.CaptureFixture[str], restored_logging: None) -> None:
    configure_logging(json_output=True)
    get_logger("epc.test").warning("classification failed", thread_id="t1", body="Confidential merger details")

    line = last_json_line(capsys.readouterr().err)
    assert line["event"] == "classification failed"
    assert line["thread_id"] == "t1"
    assert line["body"] == REDACTION


@pytest.mark.parametrize("name", ["httpx2", "openai", "googleapiclient"])
def test_per_request_library_logs_are_held_back(
    capsys: pytest.CaptureFixture[str], restored_logging: None, name: str
) -> None:
    """One INFO line per request is 1500 lines in a scheduled run's log."""
    configure_logging(json_output=True)
    logging.getLogger(name).info('HTTP Request: POST https://api.example.invalid "HTTP/1.1 200 OK"')
    logging.getLogger(name).warning("retrying after 429")

    err = capsys.readouterr().err
    assert "HTTP Request" not in err
    assert "retrying after 429" in err


def test_debug_lets_library_logs_through(capsys: pytest.CaptureFixture[str], restored_logging: None) -> None:
    configure_logging(level="DEBUG", json_output=True)
    logging.getLogger("httpx2").info("HTTP Request: POST")
    assert "HTTP Request" in capsys.readouterr().err


# --------------------------------------------------------------------------
# The log file: the record that outlives the process
# --------------------------------------------------------------------------


def test_what_a_command_prints_is_copied_to_the_log_file_whole(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], restored_logging: None
) -> None:
    """A run's summary is longer than one log line is allowed to be, and names
    things a log line may not. It is the program's own report: kept as printed."""
    log_file = tmp_path / "log" / "epc.log"
    configure_logging(log_file=log_file)
    report = "=== Summary ===\n" + "  subject line count  3\n" * 40

    copy_to_log_file(report)

    assert len(report) > MAX_VALUE_CHARS
    assert log_file.read_text(encoding="utf-8") == report + "\n"
    # Already printed by whoever called this: not on the console a second time.
    assert capsys.readouterr().err == ""


def test_log_records_reach_the_file_as_they_reach_the_console(tmp_path: Path, restored_logging: None) -> None:
    log_file = tmp_path / "epc.log"
    configure_logging(log_file=log_file)
    get_logger("epc.test").warning("could not parse thread", thread_id="t1", subject="Quarterly numbers")

    written = log_file.read_text(encoding="utf-8")
    assert "could not parse thread" in written
    assert "t1" in written
    assert "Quarterly numbers" not in written


def test_without_a_log_file_the_copy_goes_nowhere(capsys: pytest.CaptureFixture[str], restored_logging: None) -> None:
    configure_logging()
    copy_to_log_file("nothing to do")
    assert capsys.readouterr().err == ""


def test_a_copy_asked_for_before_logging_is_set_up_is_dropped(
    capsys: pytest.CaptureFixture[str], restored_logging: None
) -> None:
    """A broken config.yml is reported before there is a log file to name."""
    logging.getLogger().handlers.clear()  # as in a process that has set nothing up
    copy_to_log_file("error: config.yml: invalid")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_a_json_log_stays_one_object_a_line(tmp_path: Path, restored_logging: None) -> None:
    log_file = tmp_path / "epc.log"
    configure_logging(json_output=True, log_file=log_file)
    copy_to_log_file("=== Summary ===\n  listed  3")
    get_logger("epc.test").warning("could not save run state")

    output, record = (json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines())
    assert output["event"] == "output"
    assert output["output"] == "=== Summary ===\n  listed  3"
    assert record["event"] == "could not save run state"


def test_a_full_log_file_is_rotated_out_gzipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored_logging: None
) -> None:
    monkeypatch.setattr("epc.logging.LOG_FILE_BYTES", 200)
    log_file = tmp_path / "epc.log"
    configure_logging(log_file=log_file)

    copy_to_log_file("first " + "x" * 150)
    copy_to_log_file("second " + "y" * 150)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["epc.log", "epc.log.1.gz"]
    assert gzip.decompress((tmp_path / "epc.log.1.gz").read_bytes()).decode().startswith("first ")
    assert log_file.read_text(encoding="utf-8").startswith("second ")


def test_only_so_many_rotated_files_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored_logging: None
) -> None:
    """Bounded on purpose: a disk that fills stops the runs as well as the log."""
    monkeypatch.setattr("epc.logging.LOG_FILE_BYTES", 200)
    monkeypatch.setattr("epc.logging.LOG_FILE_BACKUPS", 2)
    log_file = tmp_path / "epc.log"
    configure_logging(log_file=log_file)

    for number in range(1, 6):
        copy_to_log_file(f"entry {number} " + "x" * 190)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["epc.log", "epc.log.1.gz", "epc.log.2.gz"]
    # The newest of the rotated files has the lowest number.
    assert gzip.decompress((tmp_path / "epc.log.1.gz").read_bytes()).decode().startswith("entry 4 ")
    assert gzip.decompress((tmp_path / "epc.log.2.gz").read_bytes()).decode().startswith("entry 3 ")


def test_a_rotation_that_cannot_be_done_loses_nothing_and_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored_logging: None
) -> None:
    """A full disk, say. Making room first and compressing afterwards rotated
    the whole history away, one failed attempt per line written."""
    monkeypatch.setattr("epc.logging.LOG_FILE_BYTES", 200)
    monkeypatch.setattr("epc.logging.LOG_FILE_BACKUPS", 2)
    monkeypatch.setattr("epc.logging._rotation_retry_at", {})
    log_file = tmp_path / "epc.log"
    configure_logging(log_file=log_file)
    copy_to_log_file("entry 1 " + "x" * 190)
    copy_to_log_file("entry 2 " + "x" * 190)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["epc.log", "epc.log.1.gz"]

    attempts: list[object] = []

    def no_space(*_args: object, **_kwargs: object) -> object:
        attempts.append(1)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("epc.logging.gzip.open", no_space)
    for number in range(3, 8):
        copy_to_log_file(f"entry {number} " + "x" * 190)

    # Tried once, not once a line; nothing older was touched; no half-written
    # file was left; and every line is still in the live file.
    assert len(attempts) == 1
    assert sorted(path.name for path in tmp_path.iterdir()) == ["epc.log", "epc.log.1.gz"]
    assert gzip.decompress((tmp_path / "epc.log.1.gz").read_bytes()).decode().startswith("entry 1 ")
    kept = [line.split()[1] for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert kept == ["2", "3", "4", "5", "6", "7"]


def test_the_wait_after_a_failed_rotation_outlasts_the_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored_logging: None
) -> None:
    """`run --every` sets logging up afresh for every run. Kept on the handler,
    the wait would start over each time, and every run would compress the
    whole file once more to no purpose."""
    monkeypatch.setattr("epc.logging.LOG_FILE_BYTES", 200)
    monkeypatch.setattr("epc.logging._rotation_retry_at", {})
    log_file = tmp_path / "epc.log"
    attempts: list[object] = []

    def no_space(*_args: object, **_kwargs: object) -> object:
        attempts.append(1)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("epc.logging.gzip.open", no_space)
    for run in range(4):
        configure_logging(log_file=log_file)
        copy_to_log_file(f"run {run} first " + "x" * 190)
        copy_to_log_file(f"run {run} second " + "x" * 190)

    assert len(attempts) == 1
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 8


def test_a_failed_rotation_that_cannot_tidy_up_still_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored_logging: None
) -> None:
    monkeypatch.setattr("epc.logging.LOG_FILE_BYTES", 200)
    monkeypatch.setattr("epc.logging._rotation_retry_at", {})
    log_file = tmp_path / "epc.log"
    configure_logging(log_file=log_file)
    attempts: list[object] = []

    def no_space(*_args: object, **_kwargs: object) -> object:
        attempts.append(1)
        raise OSError(28, "No space left on device")

    def cannot_remove(self: Path, *_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("epc.logging.gzip.open", no_space)
    monkeypatch.setattr(Path, "unlink", cannot_remove)
    for number in range(1, 6):
        copy_to_log_file(f"entry {number} " + "x" * 190)

    assert len(attempts) == 1
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 5


def test_a_second_writer_keeps_writing_to_the_file_after_a_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored_logging: None
) -> None:
    """A one-off `epc run` beside the long-running one. Had the rotation
    replaced the file, the one-off would go on writing to a file with no name,
    and its summary would be gone."""
    monkeypatch.setattr("epc.logging.LOG_FILE_BYTES", 200)
    log_file = tmp_path / "epc.log"
    other = log_file.open("a", encoding="utf-8")  # the other process, opened as a logger opens it
    try:
        configure_logging(log_file=log_file)
        copy_to_log_file("service 1 " + "x" * 190)
        copy_to_log_file("service 2 " + "x" * 190)  # rotates
        assert (tmp_path / "epc.log.1.gz").exists()

        other.write("one-off summary\n")
        other.flush()
    finally:
        other.close()

    assert "one-off summary" in log_file.read_text(encoding="utf-8")


def test_the_log_file_is_never_coloured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restored_logging: None
) -> None:
    """`docker compose run` gives a one-off a terminal. Its escape codes belong
    on the console, not in a file that is read with grep."""
    monkeypatch.setattr("sys.stderr.isatty", lambda: True)
    log_file = tmp_path / "epc.log"
    configure_logging(log_file=log_file)
    get_logger("epc.test").warning("could not parse thread", thread_id="t1")

    assert "\x1b[" in capsys.readouterr().err
    written = log_file.read_text(encoding="utf-8")
    assert "could not parse thread" in written
    assert "\x1b[" not in written


def test_a_raised_log_level_takes_effect_the_next_time_logging_is_set_up(
    capsys: pytest.CaptureFixture[str], restored_logging: None
) -> None:
    """`run --every` sets logging up for every run from a configuration that is
    read afresh. A logger used once must not keep the level it started with."""
    logger = get_logger("epc.test.levels")
    configure_logging(level="WARNING")
    logger.info("quiet")
    assert "quiet" not in capsys.readouterr().err

    configure_logging(level="INFO")
    logger.info("now heard")
    assert "now heard" in capsys.readouterr().err


def test_setting_logging_up_again_does_not_write_each_line_twice(tmp_path: Path, restored_logging: None) -> None:
    """`run --every` sets logging up at the start of every run."""
    log_file = tmp_path / "epc.log"
    for _ in range(3):
        configure_logging(log_file=log_file)
    copy_to_log_file("nothing to do")
    get_logger("epc.test").warning("once")

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
