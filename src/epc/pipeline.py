"""The run: list, fetch, classify, plan, dispatch.

Concurrency is threads, not processes. The work is HTTP wait from end to end, so
processes bought nothing and cost a great deal: the classifier had to be
picklable, which is why the API clients were module globals; every run paid to
spawn workers; and every child opened the same rotating log file.

Rate limiting paces individual requests rather than sleeping between blocks, so
one slow response no longer stalls every worker.

**Every classification is isolated from the others.** Whatever a worker raises
costs that thread and nothing else. An exception left to escape a future used to
end the loop while the executor went on paying for every queued request, and
skipped the flush — so one malformed model reply threw away every label the run
had already decided.
"""

import queue
import threading
import time
import traceback
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from email.errors import MessageError
from typing import Literal

from bs4 import FeatureNotFound

from epc.actions.model import ThreadMutation
from epc.actions.planner import plan_carry_forward, plan_failed, plan_mutation
from epc.classify.base import Classifier, Usage
from epc.classify.budget import build_payload
from epc.dispatch.applier import ApplyReport
from epc.dispatch.sink import DirectSink, JsonlSink, MutationSink
from epc.errors import (
    ClassificationError,
    DeclinedByModelError,
    GmailError,
    RejectedByProviderError,
    UnusableResponseError,
)
from epc.gmail.client import GmailClient
from epc.gmail.mime import parse_thread
from epc.gmail.models import EmailThread, ThreadRef
from epc.gmail.query import build_search_query
from epc.logging import get_logger
from epc.priority import Priority
from epc.ratelimit import RateLimiter
from epc.report import HistorySink, NullHistorySink, record_for
from epc.settings import Settings
from epc.shutdown import ShutdownRequestedError
from epc.state import NullStateStore, RunState, StateStore, current_time

logger = get_logger(__name__)

# Failures in a row, in completion order, after which no new classification is
# started. Past this point the cause is almost never the threads: a revoked key,
# a model that no longer exists, a bug. Each further request costs money or
# quota and teaches nothing the first ten did not.
MAX_CONSECUTIVE_FAILURES = 10

# How often the wait for classifications looks up to see whether a stop has
# been asked for. Nothing else would wake it while every worker is inside a
# request, and a request can sit in a client's retries for minutes.
_STOP_POLL_SECONDS = 0.5

# The summary names skipped threads so they can be looked up, up to a point.
_SKIPPED_IDS_SHOWN = 10

# Parse errors a message's own content can cause: bad encodings and charsets,
# malformed structure, nesting deep enough to exhaust recursion. Only these are
# recorded against a thread.
_CONTENT_PARSE_ERRORS = (ValueError, LookupError, RecursionError, MessageError)
# The environment's, not the mail's, even where they subclass one of the above:
# `FeatureNotFound` is a `ValueError` raised when lxml is missing. Recorded
# against threads, a broken install would skip every HTML mail for days,
# and a fixed install would not bring them back.
_ENVIRONMENT_ERRORS = (ImportError, FeatureNotFound)


@dataclass
class RunSummary:
    """What a run did. Printed at the end and used to pick an exit code."""

    listed: int = 0
    already_labelled: int = 0
    # Of those, threads whose label was put on replies that arrived after it.
    labels_carried_forward: int = 0
    # Left out because they failed on earlier runs for reasons of their own.
    # Not failures of this run: see `epc.state` for when they come back.
    skipped_known_failures: int = 0
    skipped_thread_ids: list[str] = field(default_factory=list)
    # Failed on two runs and left alone, unpaid for, until the hour is up and
    # they get one more attempt. Not failures of this run either.
    waiting: int = 0
    # Given the failure label, where one is configured, in place of being
    # skipped: from here on it is the mailbox that keeps them out of the search.
    marked_failed: int = 0
    # Listed although every message already carries the failure label — the
    # search should have left them out. Left alone, and not paid for again.
    already_failed: int = 0
    fetch_failed: int = 0
    # Fetched, but the message could not be turned into something to classify.
    # Kept apart from fetch failures: those are Gmail's, and pass; these belong
    # to the mail itself, and will happen again on the next run.
    parse_failed: int = 0
    classified: int = 0
    classify_failed: int = 0
    # Threads left for the next run because a stop was requested. Not failures:
    # nothing went wrong, and still lacking a label, they come back next run.
    abandoned: int = 0
    interrupted: bool = False
    # Set when too many classifications failed in a row and the rest were not
    # started. A failure, unlike an interruption: something is wrong.
    halted: bool = False
    suspicious: int = 0
    by_priority: dict[Priority, int] = field(default_factory=lambda: dict.fromkeys(Priority, 0))
    usage: Usage = field(default_factory=Usage)
    apply: ApplyReport = field(default_factory=ApplyReport)
    # The failure records could not be written. Nothing is lost this run, but
    # the next one will retry what it should have skipped — and if it keeps
    # happening, someone should hear about it.
    state_not_saved: bool = False
    # Where planned changes went, which decides how `apply` reads.
    dispatched_via: Literal["direct", "sqs", "jsonl"] = "direct"
    # Local time, so a log with one run a minute can be read against a clock.
    started_at: datetime = field(default_factory=lambda: datetime.now().astimezone())
    elapsed_seconds: float = 0.0

    @property
    def had_failures(self) -> bool:
        return bool(
            self.fetch_failed
            or self.parse_failed
            or self.classify_failed
            or self.apply.had_failures
            or self.state_not_saved
        )

    @property
    def nothing_to_do(self) -> bool:
        """No thread needed anything, and nothing went wrong.

        The common case for a run scheduled every minute. It is reported in one
        line, because a full summary each time would bury the runs that did
        something.
        """
        return (
            self.listed == 0
            and not self.marked_failed
            and not self.had_failures
            and not self.interrupted
            and not self.halted
        )

    def render_idle(self) -> str:
        skipped = f", {self.skipped_known_failures} known failure(s) skipped" if self.skipped_known_failures else ""
        waiting = f", {self.waiting} waiting for one more attempt" if self.waiting else ""
        return f"{self.started_at:%Y-%m-%d %H:%M:%S%z} nothing to do ({self.elapsed_seconds:.1f}s{skipped}{waiting})"

    def render(self) -> str:
        shown = ", ".join(self.skipped_thread_ids[:_SKIPPED_IDS_SHOWN])
        if len(self.skipped_thread_ids) > _SKIPPED_IDS_SHOWN:
            shown += f" +{len(self.skipped_thread_ids) - _SKIPPED_IDS_SHOWN}"
        lines = [
            f"=== Summary {self.started_at:%Y-%m-%d %H:%M:%S%z} ===",
            f"  listed            {self.listed}",
            f"  already labelled  {self.already_labelled}"
            f"  (skipped, no LLM call; label carried to new replies: {self.labels_carried_forward})",
            *(
                [f"  known failures    {self.skipped_known_failures}  (skipped: {shown})"]
                if self.skipped_known_failures
                else []
            ),
            *(
                [f"  waiting           {self.waiting}  (failed twice; tried once more an hour after the first)"]
                if self.waiting
                else []
            ),
            *([f"  marked failed     {self.marked_failed}  ({self._marked_how})"] if self.marked_failed else []),
            *(
                [f"  already failed    {self.already_failed}  (carry the failure label; listed all the same)"]
                if self.already_failed
                else []
            ),
            f"  classified        {self.classified}"
            f"  (failed: {self.classify_failed}, unfetchable: {self.fetch_failed}, unparseable: {self.parse_failed})",
            "    " + "  ".join(f"{p.value}: {self.by_priority[p]}" for p in Priority),
            f"  suspicious        {self.suspicious}",
            *([f"  not started       {self.abandoned}  ({self._stop_reason})"] if self.abandoned else []),
            f"  tokens            in {self.usage.input_tokens:,}"
            + (f" (cached: {self.usage.cached_input_tokens:,})" if self.usage.cached_input_tokens else "")
            + f" / out {self.usage.output_tokens:,}",
            *self._dispatch_lines(),
            f"  elapsed           {self.elapsed_seconds:.1f}s",
            *(["  ! run state could not be saved"] if self.state_not_saved else []),
        ]
        lines.extend(f"  ! {failure}" for failure in self.apply.failures)
        return "\n".join(lines)

    def _dispatch_lines(self) -> list[str]:
        report = self.apply
        if self.dispatched_via == "jsonl":
            return [f"  planned           {report.handed_off}  (dry run: written to the plan file, nothing applied)"]
        if self.dispatched_via == "sqs":
            return [
                f"  queued            {report.handed_off}"
                f"  (applied by the apply Lambda; failed to queue: {report.failed})"
            ]
        return [
            f"  applied           {report.applied}"
            f"  (already as planned: {report.skipped_noop}, failed: {report.failed})",
            f"  gmail write calls {report.api_calls}",
        ]

    @property
    def _marked_how(self) -> str:
        # Said as carefully as the line for everything else that was planned:
        # the label is only on the thread once the change has been applied.
        if self.dispatched_via == "jsonl":
            return "dry run: the failure label is in the plan file, nothing applied"
        if self.apply.had_failures:
            # Which write, or which message to the queue, failed is not known
            # per thread, so none is claimed.
            return "failure label planned, but a write failed: tried and labelled again next run"
        if self.dispatched_via == "sqs":
            return "failure label queued; remove it in Gmail to retry"
        return "given the failure label; remove it in Gmail to retry"

    @property
    def _stop_reason(self) -> str:
        return "too many consecutive failures" if self.halted else "stop requested"


class Pipeline:
    """One batch: everything from a search query to a closed sink."""

    def __init__(
        self,
        *,
        settings: Settings,
        client: GmailClient,
        classifier: Classifier,
        sink: MutationSink,
        priority_label_ids: dict[Priority, str],
        failed_label_id: str | None = None,
        state_store: StateStore | None = None,
        history: HistorySink | None = None,
        shutdown: threading.Event | None = None,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
        classifier_version: str = "",
    ) -> None:
        self._settings = settings
        self._client = client
        self._classifier = classifier
        self._sink = sink
        self._priority_label_ids = priority_label_ids
        self._limiter = RateLimiter(settings.llm.requests_per_min)
        self._priority_label_id_set = set(priority_label_ids.values())
        # The label for threads that cannot be classified, when one is
        # configured. Without it they are only skipped, by the run state.
        self._failed_label_id = failed_label_id
        self._state_store = state_store or NullStateStore()
        self._history = history or NullHistorySink()
        self._shutdown = shutdown or threading.Event()
        # Kept apart from `shutdown`: that one means "asked to stop", and this
        # one means "stopping because something is broken".
        self._halt = threading.Event()
        self._max_consecutive_failures = max_consecutive_failures
        # What failure records are valid for; a change retries every one.
        self._classifier_version = classifier_version
        # A run that writes nothing to Gmail reads the records, so it lists what
        # a real run would, and writes none — it must not change what the next
        # real run does. Taken from the sink rather than passed in beside it:
        # two sources for one fact is one way to get them to disagree.
        self._dry_run = isinstance(sink, JsonlSink)

        # One run's outcome, for the failure records.
        self._history_ids: dict[str, str] = {}
        self._failed_threads: dict[str, str] = {}
        # Of those, the failures that could only be the thread's own doing.
        self._conclusive: set[str] = set()
        # Threads on their one more attempt, with the labels each message had
        # when fetched — what a failure label would be added to.
        self._confirming: dict[str, dict[str, set[str]]] = {}
        # Of those, the ones that failed it with proof; and the threads whose
        # record is finished with, because the failure label now says it.
        self._confirmed: set[str] = set()
        self._settled: set[str] = set()
        # One reading of the clock for the whole run: what a record is compared
        # against when listing has to be what it is stamped with afterwards.
        self._now = current_time()
        self._succeeded: set[str] = set()
        self._carried_forward: list[ThreadMutation] = []
        self._dispatched_via: Literal["direct", "sqs", "jsonl"] = (
            "jsonl" if isinstance(sink, JsonlSink) else "direct" if isinstance(sink, DirectSink) else "sqs"
        )

    def search_query(self) -> str:
        return build_search_query(
            base=self._settings.gmail.query,
            extra=self._settings.gmail.extra_query,
            exclude_labels=[
                *self._settings.labels.by_priority.values(),
                # Only when it is in use: a thread carrying it has its result.
                *([self._settings.labels.failed] if self._failed_label_id and self._settings.labels.failed else []),
            ],
        )

    def run(self) -> RunSummary:
        started = time.monotonic()
        summary = RunSummary(dispatched_via=self._dispatched_via)

        state = RunState()
        try:
            # Everything from the first Gmail call on is inside the `try`. The
            # sink already exists — a plan file has already been opened, and
            # truncated — so any way out of the run has to close it.
            self._now = current_time()
            state = self._state_store.load().for_run(
                mailbox=self._client.mailbox_address(),
                classifier=self._classifier_version,
                now=self._now,
            )
            threads = self._hydrate(self._threads_to_consider(state, summary), state, summary)
            for mutation in self._carried_forward:
                self._sink.emit(mutation)
            self._classify_all(threads, summary)
            self._confirm_failures(state, summary)
        finally:
            # Reached on every path out — a stop request, a halt, an exception
            # from the sink itself. Whatever was classified is already paid for.
            summary.interrupted = self._shutdown.is_set()
            summary.halted = self._halt.is_set()
            try:
                summary.apply = self._sink.close()
            finally:
                self._history.close()
            summary.elapsed_seconds = time.monotonic() - started

        self._save_state(state, summary)
        return summary

    def _classify_all(self, threads: list[EmailThread], summary: RunSummary) -> None:
        pool = ThreadPoolExecutor(max_workers=self._settings.llm.concurrency, thread_name_prefix="epc")
        consecutive_failures = 0
        try:
            futures = {pool.submit(self._classify, thread): thread for thread in threads}
            # Results are taken in the order they finish, one at a time: the
            # count of failures in a row means nothing in any other order. A
            # set of whatever happens to be done would hand a success and the
            # failures around it over in arbitrary order, and halt runs that
            # had no ten failures in a row.
            finished: queue.SimpleQueue[Future[tuple[ThreadMutation, Usage]]] = queue.SimpleQueue()
            for future in futures:
                future.add_done_callback(finished.put)
            for _ in range(len(futures)):
                while True:
                    try:
                        future = finished.get(timeout=_STOP_POLL_SECONDS)
                        break
                    except queue.Empty:
                        # Nothing finished, but a stop may have been asked for.
                        self._write_out_if_stopping()
                consecutive_failures = self._take_result(futures[future], future, summary, consecutive_failures)
                self._write_out_if_stopping()
        finally:
            # On a normal exit every future is done and this cancels nothing.
            # On the way out through an exception it is what stops the executor
            # working through — and paying for — the rest of the queue.
            pool.shutdown(wait=True, cancel_futures=True)

    def _write_out_if_stopping(self) -> None:
        """Asked to stop: write what has been decided now.

        Before the wait for the requests still in flight, because those can
        take longer than a stopping process is given, and what is still in the
        buffer when it is killed was paid for and is lost. Each result that
        arrives after the stop is written the same way, as it arrives.
        """
        if not self._shutdown.is_set():
            return
        try:
            self._sink.flush()
        except Exception as exc:
            # Not allowed to end the wait: the requests in flight are still to
            # come back. A sink that raises here has dropped that batch without
            # counting it (the queue does; the applier catches Gmail's errors
            # and counts them), so this line is then the only trace.
            logger.error("could not write out decided changes while stopping", error_type=type(exc).__name__)

    def _take_result(
        self,
        thread: EmailThread,
        future: Future[tuple[ThreadMutation, Usage]],
        summary: RunSummary,
        consecutive_failures: int,
    ) -> int:
        """Fold one finished classification in. Returns the failures now in a row."""
        try:
            mutation, usage = future.result()
        except ShutdownRequestedError:
            # Never started. Left for the next run, and not counted as a
            # failure: the failures that caused a halt are counted already, and
            # a stop request is not one.
            summary.abandoned += 1
            return consecutive_failures
        except ClassificationError as exc:
            summary.classify_failed += 1
            if exc.usage is not None:
                summary.usage = summary.usage + exc.usage
            if isinstance(exc, RejectedByProviderError | UnusableResponseError):
                # About this thread: remembered, so it can stop being retried.
                self._failed_threads[thread.thread_id] = self._history_ids.get(thread.thread_id, "")
                if isinstance(exc, DeclinedByModelError | UnusableResponseError):
                    # The model answered. Whatever went wrong, it was not the
                    # account or the service.
                    self._conclusive.add(thread.thread_id)
            # Type and status only. The message can quote model output.
            logger.warning(
                "classification failed",
                thread_id=thread.thread_id,
                error_type=type(exc).__name__,
                status=exc.status,
            )
            # A refusal is the provider working. Counted, a handful of mails
            # written to be refused would halt every run in front of everything
            # listed after them.
            #
            # A thread on its one more attempt is expected to fail the way it
            # has failed twice already. Those attempts all come due together,
            # an hour after the incident or the batch of mail that caused them,
            # so counted, ten of them halt the run; a halted run settles
            # nothing; and the same ten are due again on the next run, and
            # every run after it. Only a failure about the thread is expected,
            # though: a timeout or a refused key on that attempt is the service
            # failing, and counts like any other.
            expected = thread.thread_id in self._confirming and isinstance(
                exc, RejectedByProviderError | UnusableResponseError
            )
            if not isinstance(exc, DeclinedByModelError) and not expected:
                return self._note_failure(consecutive_failures)
            return consecutive_failures
        except Exception as exc:
            # A bug, or a library raising something undocumented. Still one
            # thread. The message is left out on purpose: a pydantic error
            # quotes its input, and the input here is mail or model output. The
            # type and the stack are what debugging needs, and neither carries
            # content.
            summary.classify_failed += 1
            logger.error(
                "unexpected error while classifying",
                thread_id=thread.thread_id,
                error_type=type(exc).__name__,
                # A list of frames, so the per-string length cap in redaction
                # does not cut the stack to its first line.
                frames=[frame.rstrip() for frame in traceback.format_tb(exc.__traceback__)],
            )
            return self._note_failure(consecutive_failures)

        self._succeeded.add(thread.thread_id)
        summary.classified += 1
        if mutation.priority is not None:
            summary.by_priority[mutation.priority] += 1
        summary.usage = summary.usage + usage
        if mutation.suspicious:
            summary.suspicious += 1

        self._sink.emit(mutation)
        self._history.write(
            record_for(
                mutation,
                subject=thread.subject,
                sender_domain=thread.latest.sender_domain if thread.latest else "",
                message_count=len(thread.messages),
                usage=usage,
                dispatched_via=self._dispatched_via,
                include_reason=self._settings.observability.history_include_reason,
            )
        )
        return 0

    def _note_failure(self, consecutive_failures: int) -> int:
        consecutive_failures += 1
        if consecutive_failures >= self._max_consecutive_failures and not self._halt.is_set():
            logger.error("classifications failing in a row; starting no more this run", failures=consecutive_failures)
            self._halt.set()
        return consecutive_failures

    def _raise_if_stopping(self, thread: EmailThread) -> None:
        if self._shutdown.is_set() or self._halt.is_set():
            raise ShutdownRequestedError(thread.thread_id)

    def _threads_to_consider(self, state: RunState, summary: RunSummary) -> Iterator[ThreadRef]:
        """The query's threads, less those being left alone.

        Threads left alone do not use up `max_threads`: a handful of permanently
        failing threads must not crowd out new mail. The listing asks for that
        many extra to make room.
        """
        limit = self._settings.gmail.max_threads
        taken = 0
        for ref in self._client.list_threads(self.search_query(), limit=limit + len(state.failures)):
            standing = state.standing(ref.id, ref.history_id, self._now)
            if standing == "skip":
                summary.skipped_known_failures += 1
                summary.skipped_thread_ids.append(ref.id)
                continue
            if standing == "hold":
                summary.waiting += 1
                continue
            if taken >= limit:
                return
            taken += 1
            yield ref

    def _hydrate(self, refs: Iterable[ThreadRef], state: RunState, summary: RunSummary) -> list[EmailThread]:
        """Fetch and parse the threads that still need a priority."""
        threads: list[EmailThread] = []
        for ref in refs:
            summary.listed += 1
            self._history_ids[ref.id] = ref.history_id
            try:
                raw = self._client.get_thread(ref.id)
            except GmailError as exc:
                summary.fetch_failed += 1
                logger.warning(
                    "could not fetch thread", thread_id=ref.id, error_type=type(exc).__name__, status=exc.status
                )
                continue

            # Labels are read from the raw response, before anything is parsed.
            # What follows needs no message content, and must not depend on the
            # content being readable: a labelled thread whose newest reply the
            # parser cannot read is still a labelled thread.
            labels_by_message = {
                str(message["id"]): {str(label) for label in message.get("labelIds") or []}
                for message in raw.get("messages") or []
                if message.get("id")
            }
            present: set[str] = set().union(*labels_by_message.values())

            # Second half of idempotency: a label can appear between the search
            # and the fetch. Such a thread is counted and left alone — never
            # re-planned, because the user may have set that label by hand and
            # re-planning would undo the correction on every run.
            if present & self._priority_label_id_set:
                summary.already_labelled += 1
                carried = plan_carry_forward(
                    thread_id=ref.id,
                    message_label_ids=labels_by_message,
                    priority_label_ids=self._priority_label_ids,
                )
                if carried is not None:
                    # So the thread stops matching the search, instead of being
                    # fetched and skipped like this on every run from now on.
                    summary.labels_carried_forward += 1
                    self._carried_forward.append(carried)
                continue

            # The same for the failure label. The query excludes it, but only as
            # far as Gmail honours the way the name is written there; a thread
            # that already carries it on every message has its result, and is
            # not to be paid for again. One message without it — a reply that
            # arrived since — and the thread is tried again.
            failed = self._failed_label_id
            if (
                failed is not None
                and labels_by_message
                and all(failed in labels for labels in labels_by_message.values())
            ):
                summary.already_failed += 1
                continue

            if state.standing(ref.id, ref.history_id, self._now) == "confirm":
                self._confirming[ref.id] = labels_by_message

            try:
                thread = parse_thread(raw)
            except Exception as exc:
                # Anyone can send mail, so anything the parser trips over is
                # something an outsider can put in every run's path. Named
                # decoding failures are handled where they occur; this is the
                # backstop for the ones nobody has thought of yet. It costs this
                # thread either way, but only a failure the content could have
                # caused is remembered against the thread.
                summary.parse_failed += 1
                if isinstance(exc, _CONTENT_PARSE_ERRORS) and not isinstance(exc, _ENVIRONMENT_ERRORS):
                    self._failed_threads[ref.id] = ref.history_id
                    self._conclusive.add(ref.id)
                logger.warning("could not parse thread", thread_id=ref.id, error_type=type(exc).__name__)
                continue
            threads.append(thread)
        return threads

    def _confirm_failures(self, state: RunState, summary: RunSummary) -> None:
        """Settle the threads that failed their one more attempt.

        A thread gets here by failing on two runs, waiting out the hour, and
        failing again in this one — so it was tried in this run, against the
        provider as it is now, and what is decided here rests on that and not on
        a record of how things were. With proof that classification works (see
        `RunState.proves`), the failure is the thread's.

        With a failure label configured the thread is given it: the label is the
        result, "this one could not be classified". From here the mailbox
        remembers, so the record is dropped — which is also what keeps a flood
        of such mail from filling the record's small cap. The label goes on the
        messages the thread had when it was fetched for this attempt. A reply
        that arrived since has none, so the thread is listed and tried again.
        It goes through the sink like any change, so a dry run only plans it.

        Without a label the record is marked, and the thread skipped while the
        record lasts.

        Nothing is settled in a run that halted. Ten failures in a row say the
        fault is somewhere other than the threads.
        """
        if self._halt.is_set():
            return
        for thread_id in sorted(self._confirming.keys() & self._failed_threads.keys()):
            if not state.proves(
                thread_id, conclusive=thread_id in self._conclusive, succeeded_this_run=bool(self._succeeded)
            ):
                continue
            if self._failed_label_id is None:
                self._confirmed.add(thread_id)
                continue
            mutation = plan_failed(
                thread_id=thread_id,
                message_label_ids=self._confirming[thread_id],
                failed_label_id=self._failed_label_id,
            )
            self._settled.add(thread_id)
            if mutation is not None:
                summary.marked_failed += 1
                self._sink.emit(mutation)

    def _save_state(self, state: RunState, summary: RunSummary) -> None:
        if self._dry_run:
            return
        # A record is only finished with if the label that replaces it was
        # handed over. If a write failed there is no telling which, so every
        # record is kept: the thread is tried, and labelled, again next run.
        settled = set() if summary.apply.had_failures else self._settled
        updated = state.after_run(
            failed=self._failed_threads,
            succeeded=self._succeeded,
            conclusive=self._conclusive,
            confirmed=self._confirmed,
            settled=settled,
            now=self._now,
            limit=self._state_store.capacity,
        )
        try:
            self._state_store.save(updated)
        except Exception as exc:
            summary.state_not_saved = True
            logger.error("could not save run state", error_type=type(exc).__name__)

    def _classify(self, thread: EmailThread) -> tuple[ThreadMutation, Usage]:
        # Checked before the expensive part rather than after: a queued task
        # that has not started should cost nothing once a stop is requested.
        # Checked again after the rate limiter, which can hold a task for a
        # while — long enough for a halt to have happened in the meantime.
        self._raise_if_stopping(thread)
        payload = build_payload(thread, self._settings.llm.budget)
        self._limiter.acquire()
        self._raise_if_stopping(thread)
        try:
            result = self._classifier.classify(payload)
        except UnusableResponseError as first:
            # Once more before it counts. A model that returns something
            # unusable for a thread once may well not do it twice, and a
            # thread is only ever skipped for failing again. Both attempts are
            # billed, so both are counted, whichever way the second goes.
            spent = first.usage or Usage()
            self._limiter.acquire()
            self._raise_if_stopping(thread)
            try:
                result = self._classifier.classify(payload)
            except ClassificationError as second:
                second.usage = (second.usage or Usage()) + spent
                raise
            result = result.model_copy(update={"usage": result.usage + spent})

        response = self._settings.security.on_suspected_injection
        suspicious = payload.injection.suspicious and response != "ignore"
        mutation = plan_mutation(
            thread_id=thread.thread_id,
            message_ids=thread.message_ids,
            thread_label_ids=thread.label_ids,
            priority=result.classification.priority,
            priority_label_ids=self._priority_label_ids,
            rules=self._settings.actions.rules,
            move_targets=set(self._settings.actions.move_targets),
            suspicious=suspicious,
            # `flag` records the signal and takes nothing away; only
            # `downgrade_and_flag` withholds the star and the move.
            withhold_privileged_when_suspicious=response == "downgrade_and_flag",
            allow_destructive=self._settings.actions.allow_destructive,
            # A thread that failed before and has now been classified: the
            # failure label would be a lie from here on.
            clear_label_ids=[self._failed_label_id] if self._failed_label_id else [],
            confidence=result.classification.confidence,
            reason=result.classification.reason,
            signals=result.classification.signals,
            backend=result.backend,
            model=result.model,
            prompt_version=result.prompt_version,
        )
        return mutation, result.usage
