"""What a run remembers between invocations: which threads keep failing.

There is no checkpoint. Every run searches the configured query, and the query
excludes threads that already carry a priority label — so it returns exactly
the threads still needing one, and the listing costs a page or two. That is
also what makes removing a label in Gmail, from mail of any age, a request to
classify it again. A checkpoint would have to be designed around that, and would
save almost nothing for the trouble.

What does need remembering is the thread that fails *every* time: a provider
refusing its content, a model that cannot produce a usable answer for it, a
message the parser cannot read. Without a record it is retried on every run,
each run exits reporting a failure, and an alarm on that exit code never stops.

A record is deliberately hard to earn and easy to lose:

* Only failures caused by the thread itself are recorded. Timeouts, throttling,
  outages, credential problems and bugs are not, so no outage can ever cause
  mail to be skipped.
* Two failed runs do not settle it. They earn the thread a wait — it is left
  alone, and not paid for, until an hour after its first failure — and then one
  more attempt. A fault at the provider that lasts a few minutes can fail the
  same thread twice; it has to last an hour and be there for the third attempt
  to be mistaken for the thread's own doing.
* That third failure counts only with proof that classification works at all.
  Without it, a fault that rejects every request with the same error would look
  thread-specific one thread at a time. How much proof depends on the failure:
  see `FailureRecord.conclusive`.
* The record is dropped — and the thread tried again — as soon as the thread
  changes in Gmail, the model or the prompt changes, or five days pass since it
  last failed.

With a failure label configured the record is only a counter. A thread that
fails its third attempt is given the label, the search leaves it out from then
on, and its record is dropped. See `Pipeline._confirm_failures`.

The store is a protocol because where this lives differs by deployment: a file
locally, a parameter or an object in the cloud. It holds thread IDs and no
content, so it needs no special handling — just somewhere durable.
"""

import json
from collections.abc import Set
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

# Two, not one: a single refusal can be a fluke of sampling or of the provider.
# After this many failed runs a thread is held, then tried once more.
SKIP_AFTER_ATTEMPTS = 2

# How long after its first failure a thread gets that one more attempt. Long
# enough to outlast an incident at the provider, so that two failures a minute
# apart are not followed by a third a minute later; and in the meantime the
# thread costs nothing.
CONFIRM_AFTER = timedelta(hours=1)

Standing = Literal["try", "hold", "confirm", "skip"]

# Short, because being skipped is invisible: nothing in the mailbox says a
# thread was left alone, so the record should not outlive the reason for it by
# much. Counted from the last failure, not the first: counted from the first, a
# tool run every few days would forget each thread before its third attempt.
FORGET_AFTER = timedelta(days=5)

# How many records a store holds. A thread that fails with no room left for its
# record is new again on every run, and is paid for on every run, so the limit
# is as high as the place the records are kept allows.
#
# SSM Parameter Store's Standard tier holds 4 KB. `tests/unit/test_state.py`
# checks that this many worst-case records fit with room to spare. A file or an
# S3 object has no such ceiling, and gets the roomy limit: the number only has
# to be more failing threads than a mailbox holds at once.
#
# Past the limit, records that have not yet earned a skip go first, oldest
# first. A forgotten record costs a retry, never a skipped thread — but
# forgetting an earned skip first would let every new failure push one out, and
# the thread pushed out would fail, be recorded, and push out the next, on
# every run.
MAX_RECORDED_FAILURES = 18
ROOMY_RECORDED_FAILURES = 500


def _now() -> datetime:
    # Seconds are plenty, and a shorter timestamp is more records per kilobyte.
    return datetime.now(UTC).replace(microsecond=0)


def current_time() -> datetime:
    """The time a run stamps its records with, read once per run by the caller."""
    return _now()


class FailureRecord(BaseModel):
    """One thread that failed for reasons of its own."""

    # The thread's Gmail `historyId` when it failed. Any change to the thread —
    # a reply, a label, being read — moves it, and a changed thread is worth
    # another attempt.
    history_id: str
    attempts: int = 1
    first_failed_at: datetime
    # Absent in records written before it existed; the first failure stands in.
    last_failed_at: datetime | None = None
    # Whether every failure so far could only have been this thread's doing: a
    # message the parser cannot read, a model that answered with a refusal or
    # with nothing usable. An HTTP rejection is not conclusive — an account
    # limit or a provider fault rejects requests the same way, and can start
    # half way through a run that had been succeeding until then.
    conclusive: bool = False
    # The thread failed its one more attempt, with proof that classification
    # works. From here it is skipped until the record goes. Never set when a
    # failure label is in use: there the label takes over and the record goes.
    confirmed: bool = False

    @property
    def last_failure(self) -> datetime:
        return self.last_failed_at or self.first_failed_at


class RunState(BaseModel):
    """The failure records, and what they are only valid for."""

    # Which mailbox the records belong to. Thread IDs mean nothing elsewhere.
    mailbox: str | None = None
    # Backend, model and a fingerprint of the prompts and policy. A thread one
    # model or prompt could not handle is worth offering to the next.
    classifier: str | None = None
    last_run_at: datetime | None = None
    last_success_at: datetime | None = None
    failures: dict[str, FailureRecord] = Field(default_factory=dict)

    def for_run(self, *, mailbox: str, classifier: str, now: datetime | None = None) -> RunState:
        """This state with every record that no longer applies removed."""
        now = now or _now()
        if self.mailbox not in (None, mailbox) or self.classifier not in (None, classifier):
            return RunState(mailbox=mailbox, classifier=classifier)
        return self.model_copy(
            update={
                "mailbox": mailbox,
                "classifier": classifier,
                "failures": {
                    thread_id: record
                    for thread_id, record in self.failures.items()
                    if now - record.last_failure < FORGET_AFTER
                },
            }
        )

    def standing(self, thread_id: str, history_id: str, now: datetime | None = None) -> Standing:
        """What to do with this thread, as it is now.

        * `try` — nothing against it, or not enough yet.
        * `hold` — it has failed on two runs. Leave it, unpaid for, until an
          hour after the first.
        * `confirm` — the hour is up: try it once more. Whether a failure then
          settles it is the caller's to decide, with `proves`.
        * `skip` — it failed that attempt too. Leave it alone.
        """
        record = self.failures.get(thread_id)
        if record is None or record.history_id != history_id:
            return "try"
        if record.confirmed:
            return "skip"
        if record.attempts < SKIP_AFTER_ATTEMPTS:
            return "try"
        if (now or _now()) - record.first_failed_at < CONFIRM_AFTER:
            return "hold"
        return "confirm"

    def should_skip(self, thread_id: str, history_id: str) -> bool:
        """Whether this thread, as it is now, has earned being left alone."""
        return self.standing(thread_id, history_id) == "skip"

    def proves(self, thread_id: str, *, conclusive: bool, succeeded_this_run: bool) -> bool:
        """Whether a failed third attempt may be held against the thread.

        Something has to show that classification works, or a fault in the
        configuration would be read as a mailbox full of bad threads.

        Another thread classified in the same run always shows it. For a
        conclusive failure — one only the thread could have caused — a success
        at any time under this model and prompt is enough as well; otherwise one
        unreadable thread in a quiet mailbox would be retried, and paid for, on
        every run. An HTTP rejection gets no such allowance: an account-level
        fault rejects requests the same way, so nothing older than this run
        says it has passed.
        """
        if succeeded_this_run:
            return True
        record = self.failures.get(thread_id)
        return conclusive and record is not None and record.conclusive and self.last_success_at is not None

    def after_run(
        self,
        *,
        failed: dict[str, str],
        succeeded: set[str],
        conclusive: Set[str] = frozenset(),
        confirmed: Set[str] = frozenset(),
        settled: Set[str] = frozenset(),
        now: datetime | None = None,
        limit: int = MAX_RECORDED_FAILURES,
    ) -> RunState:
        """Fold one run's outcome in.

        `failed` maps thread ID to the `historyId` it had, for thread-caused
        failures only; the caller decides what counts. `conclusive` names those
        of them that could only have been the thread's own doing. `confirmed`
        are the ones that failed their one more attempt, with proof: skipped
        from here on. `settled` are threads whose record has done its work:
        they were given the failure label, and the mailbox remembers instead.
        `limit` is how many records the store they go to can hold.
        """
        now = now or _now()
        done = succeeded | settled
        failures = {tid: record for tid, record in self.failures.items() if tid not in done}
        for thread_id, history_id in failed.items():
            if thread_id in settled:
                # It failed in this run, and that failure is what got it its
                # label. Recording it again would start the count over.
                continue
            previous = failures.get(thread_id)
            if previous is not None and previous.history_id == history_id:
                failures[thread_id] = previous.model_copy(
                    update={
                        "attempts": previous.attempts + 1,
                        "last_failed_at": now,
                        # One inconclusive failure is enough to doubt the rest.
                        "conclusive": previous.conclusive and thread_id in conclusive,
                        "confirmed": previous.confirmed or thread_id in confirmed,
                    }
                )
            else:
                failures[thread_id] = FailureRecord(
                    history_id=history_id,
                    first_failed_at=now,
                    last_failed_at=now,
                    conclusive=thread_id in conclusive,
                )

        if len(failures) > limit:
            ranked = sorted(
                failures.items(),
                key=lambda item: (item[1].confirmed, item[1].attempts >= SKIP_AFTER_ATTEMPTS, item[1].first_failed_at),
                reverse=True,
            )
            failures = dict(ranked[:limit])

        return self.model_copy(
            update={
                "last_run_at": now,
                "last_success_at": now if succeeded else self.last_success_at,
                "failures": failures,
            }
        )

    def skipped(self) -> list[str]:
        """Thread IDs that have earned a skip, regardless of their current history."""
        return sorted(
            thread_id for thread_id, record in self.failures.items() if self.should_skip(thread_id, record.history_id)
        )


@runtime_checkable
class StateStore(Protocol):
    # How many failure records this store can hold; see MAX_RECORDED_FAILURES.
    capacity: int

    def load(self) -> RunState: ...

    def save(self, state: RunState) -> None: ...


class LocalFileStateStore:
    """State in a JSON file."""

    def __init__(self, path: Path, *, capacity: int = ROOMY_RECORDED_FAILURES) -> None:
        self._path = path
        self.capacity = capacity

    def load(self) -> RunState:
        """Missing or unreadable state means "no records", never a crash.

        The cost of getting this wrong is retrying a few known failures; the
        cost of raising is a run that does nothing at all.
        """
        if not self._path.is_file():
            return RunState()
        try:
            return RunState.model_validate_json(self._path.read_text(encoding="utf-8"))
        except ValueError, json.JSONDecodeError, OSError:
            return RunState()

    def save(self, state: RunState) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Write then rename: an interrupted save leaves the previous state intact
        # rather than a truncated file that reads as "no records".
        temporary = self._path.with_suffix(self._path.suffix + ".tmp")
        temporary.write_text(state.model_dump_json(indent=2), encoding="utf-8")
        temporary.replace(self._path)


class NullStateStore:
    """Remember nothing. A thread that always fails is retried on every run."""

    capacity = 0

    def load(self) -> RunState:
        return RunState()

    def save(self, state: RunState) -> None:  # noqa: ARG002 - protocol shape
        return None


class SsmStateStore:
    """State in an SSM Parameter Store parameter.

    A plain `String`, not a `SecureString`: thread IDs and counters are not
    secrets, and encrypting them would only add a `kms:Decrypt` to the task role
    for nothing.
    """

    def __init__(self, name: str, client: Any = None, *, region: str | None = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("ssm", region_name=region)
        self._client = client
        self._name = name
        # A Standard-tier parameter is 4 KB, and this is what fits.
        self.capacity = MAX_RECORDED_FAILURES

    def load(self) -> RunState:
        """Missing or unreadable state means "no records", never a crash."""
        try:
            response = self._client.get_parameter(Name=self._name)
            return RunState.model_validate_json(str(response["Parameter"]["Value"]))
        except Exception:
            # Absent, malformed, or momentarily unreachable. The cost of being
            # wrong here is retrying a few known failures; the cost of raising
            # is a run that does nothing at all.
            return RunState()

    def save(self, state: RunState) -> None:
        self._client.put_parameter(Name=self._name, Value=state.model_dump_json(), Type="String", Overwrite=True)


class S3StateStore:
    """State as an object in S3.

    For when the state shares a bucket with the classification history and one
    place for run artefacts is simpler than two.
    """

    def __init__(self, bucket: str, key: str, client: Any = None, *, region: str | None = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("s3", region_name=region)
        self._client = client
        self._bucket = bucket
        self._key = key
        self.capacity = ROOMY_RECORDED_FAILURES

    def load(self) -> RunState:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=self._key)
            return RunState.model_validate_json(response["Body"].read().decode("utf-8"))
        except Exception:
            return RunState()

    def save(self, state: RunState) -> None:
        self._client.put_object(
            Bucket=self._bucket,
            Key=self._key,
            Body=state.model_dump_json().encode("utf-8"),
            ContentType="application/json",
        )
