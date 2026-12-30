"""Structured logging, with redaction as a backstop rather than a policy.

The previous implementation wrote whole request and response payloads — that is,
complete email bodies — into a file on disk at DEBUG. Nothing was wrong with the
logging library; the content simply went in.

So there are two defences here and they are not the same defence:

* **Nothing is asked to log a body.** Call sites pass IDs, counts and enums.
* **A processor removes one anyway.** Keys that name content are replaced and
  every string is capped, so a future call site that gets it wrong leaks a
  truncated line instead of a mailbox.

Human-readable output locally, JSON when something is going to parse it — and
the same for records from the standard `logging` module. The Google and AWS
client libraries log that way, and they log request details; routing their
records through the same processors means redaction and JSON apply to every
line the process writes, not only to the lines this package writes.

The log file, when one is configured, is the record that outlives the process:
a container's own log goes when the container is replaced. So it also gets a
copy of what a command prints — the result of each run — and it is rotated by
size, with what is rotated out compressed.
"""

import contextlib
import gzip
import json
import logging
import logging.handlers
import shutil
import sys
import time
from collections.abc import MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

# Keys that name message content rather than a fact about it. A value under one
# of these is replaced outright, whatever it holds.
REDACTED_KEYS = frozenset(
    {
        "body",
        "content",
        "payload",
        "text",
        "message",
        "snippet",
        "raw",
        "subject",
        "prompt",
        "system",
        "user",
        "email",
        "sender",
        "to",
        "cc",
        "token",
        "api_key",
        "credentials",
    }
)
REDACTION = "<redacted>"

# Even a key that is meant to be loggable can carry more than a log line should.
MAX_VALUE_CHARS = 200

# Client libraries that log every request at INFO. The lines carry a URL and a
# status, nothing of the mail, but a scheduled run of 1500 threads would write
# 1500 of them. Held at WARNING unless DEBUG is asked for.
QUIET_LIBRARIES = (
    "httpx",
    "httpx2",
    "httpcore",
    "openai",
    "anthropic",
    "googleapiclient",
    "urllib3",
    "botocore",
    "boto3",
)

# The file is rotated at this size, and this many rotated files are kept, each
# gzipped. A run a minute with nothing to do writes about 100 kB a day, so this
# is years of them in some tens of megabytes; the oldest is deleted after that,
# because a disk that fills stops the runs as well as the log.
LOG_FILE_BYTES = 5 * 2**20
LOG_FILE_BACKUPS = 20
# After a rotation that could not be done — a full disk is the usual reason —
# how long the file is left to grow before it is tried again. Without the
# pause, every line written would start by compressing the whole file.
ROTATION_RETRY_SECONDS = 300.0
# When each log file may next be tried, by path. Kept here and not on the
# handler: `run --every` makes a new handler for every run.
_rotation_retry_at: dict[str, float] = {}

# What a command prints is copied to the log file through this logger, as
# printed. It does not go through the processors: the text is this program's
# own report — counts, thread IDs, the search query — and capping it at one
# log line's worth would cut a run's summary in half.
OUTPUT_LOGGER = "epc.output"


def redact(_logger: Any, _method: str, event: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """Drop content-bearing values and cap the rest."""
    for key, value in list(event.items()):
        if key.lower() in REDACTED_KEYS:
            event[key] = REDACTION
        elif isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
            event[key] = value[:MAX_VALUE_CHARS] + "…"
    return event


class _FileFormatter(logging.Formatter):
    """Log records as everywhere else; a command's output as it was printed."""

    def __init__(self, records: logging.Formatter, *, json_output: bool) -> None:
        super().__init__()
        self._records = records
        self._json_output = json_output

    def format(self, record: logging.LogRecord) -> str:
        if record.name != OUTPUT_LOGGER:
            return self._records.format(record)
        text = record.getMessage()
        if not self._json_output:
            return text
        # One object a line, like every other line of a JSON log.
        stamp = datetime.fromtimestamp(record.created, UTC).isoformat()
        return json.dumps({"event": "output", "output": text, "level": "info", "timestamp": stamp}, ensure_ascii=False)


class _GzipRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotate by size, keeping what is rotated out gzipped.

    epc.log.1.gz is the newest of the rotated files, and the highest number the
    oldest. The stock handler, given a compressing rotator, does two things
    this one is written to avoid:

    * It makes room first — shifting every older file up a number and deleting
      the last — and compresses afterwards. A compression that fails leaves the
      file as large as it was, so the next line tries again, and shifts again:
      on a full disk the whole history is rotated away, one failed attempt at
      a time. Here the file is compressed first, and nothing older is touched
      until that has worked.
    * It replaces the live file, so a second process with the file open — a
      one-off `epc run` beside the long-running one — goes on writing to a file
      that no longer has a name. Here the live file is emptied in place.
      Loggers open it for appending, so the other process's next line lands in
      the same file. (A line it writes between the copy and the emptying is
      lost; that is the price of `logrotate`'s copytruncate as well.)
    """

    def shouldRollover(self, record: logging.LogRecord) -> bool:  # noqa: N802 - the base class's name
        if time.monotonic() < _rotation_retry_at.get(self.baseFilename, 0.0):
            return False
        return bool(super().shouldRollover(record))

    def doRollover(self) -> None:  # noqa: N802 - the base class's name
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        live = Path(self.baseFilename)
        packed = live.with_name(live.name + ".rotating")
        try:
            with live.open("rb") as plain, gzip.open(packed, "wb") as out:
                shutil.copyfileobj(plain, out)
            for number in range(self.backupCount - 1, 0, -1):
                older = Path(f"{self.baseFilename}.{number}.gz")
                if older.exists():
                    older.replace(f"{self.baseFilename}.{number + 1}.gz")
            packed.replace(f"{self.baseFilename}.1.gz")
            live.open("wb").close()
        except OSError:
            # Nothing is lost by leaving it: the file keeps growing, and is
            # tried again later. The pause is set before anything else is
            # attempted, so that tidying up cannot fail in its place.
            _rotation_retry_at[self.baseFilename] = time.monotonic() + ROTATION_RETRY_SECONDS
            with contextlib.suppress(OSError):
                packed.unlink(missing_ok=True)
        self.stream = self._open()


def _file_handler(log_file: Path) -> logging.handlers.RotatingFileHandler:
    # `parents=True`: the old implementation could only create one level and
    # fell over on a nested path.
    log_file.parent.mkdir(parents=True, exist_ok=True)
    return _GzipRotatingFileHandler(log_file, maxBytes=LOG_FILE_BYTES, backupCount=LOG_FILE_BACKUPS, encoding="utf-8")


def copy_to_log_file(text: str) -> None:
    """Leave a copy of what was just printed in the log file, if there is one.

    Does nothing before logging is configured, or without a log file. Checked
    here and not left to there being no handler: the record must not wander up
    to whatever the root logger happens to have attached.
    """
    if has_log_file():
        logging.getLogger(OUTPUT_LOGGER).info("%s", text)


def has_log_file() -> bool:
    """Whether a log file is set up, and `copy_to_log_file` has somewhere to write."""
    # The file handler in particular: other code may attach handlers of its
    # own to a logger that does not propagate, as a test runner does.
    return any(isinstance(handler, logging.FileHandler) for handler in logging.getLogger(OUTPUT_LOGGER).handlers)


def configure_logging(
    *,
    level: str = "INFO",
    json_output: bool = False,
    log_file: Path | None = None,
) -> None:
    """Set up logging for a run. Safe to call more than once."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    def formatter(*, colors: bool) -> logging.Formatter:
        # One formatter for both kinds of record. `foreign_pre_chain` is what a
        # standard-library record goes through; a structlog event has been
        # through `shared` already.
        renderer: Any = (
            structlog.processors.JSONRenderer() if json_output else structlog.dev.ConsoleRenderer(colors=colors)
        )
        return structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(formatter(colors=sys.stderr.isatty()))
    handlers: list[logging.Handler] = [console]
    to_file = _file_handler(log_file) if log_file is not None else None
    if to_file is not None:
        # Never coloured, whatever the console is: `docker compose run` gives a
        # one-off a terminal, and its escape codes would end up in a file that
        # is read with grep.
        to_file.setFormatter(_FileFormatter(formatter(colors=False), json_output=json_output))
        handlers.append(to_file)

    # `force` closes the handlers of the call before this one, the file among them.
    logging.basicConfig(level=numeric_level, handlers=handlers, force=True)

    # The one handler, shared: two on the same file would each rotate it. Not
    # propagated, so the copy does not come out on the console a second time.
    output = logging.getLogger(OUTPUT_LOGGER)
    output.handlers[:] = [to_file] if to_file is not None else []
    output.propagate = False
    output.setLevel(logging.INFO)
    for name in QUIET_LIBRARIES:
        logging.getLogger(name).setLevel(numeric_level if numeric_level <= logging.DEBUG else logging.WARNING)

    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        # Not cached: a logger that has been used once would keep the level it
        # was first given, and under `run --every` this is called again for
        # every run, with whatever level the configuration then says.
        cache_logger_on_first_use=False,
    )


def get_logger(name: str) -> Any:
    """A bound logger. Pass facts — IDs, counts, enums — never content."""
    return structlog.get_logger(name)
