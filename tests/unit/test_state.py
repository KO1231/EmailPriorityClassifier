"""Run state: the record of threads that keep failing for reasons of their own."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from epc.state import (
    CONFIRM_AFTER,
    FORGET_AFTER,
    MAX_RECORDED_FAILURES,
    SKIP_AFTER_ATTEMPTS,
    FailureRecord,
    LocalFileStateStore,
    NullStateStore,
    RunState,
)

T0 = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


def later(**delta: float) -> datetime:
    return T0 + timedelta(**delta)


def failed_twice(thread_id: str = "t1", history_id: str = "100") -> RunState:
    """Two failed runs, a minute apart: enough to be held, not enough to be skipped."""
    state = RunState().after_run(failed={thread_id: history_id}, succeeded=set(), now=T0)
    return state.after_run(failed={thread_id: history_id}, succeeded=set(), now=later(minutes=1))


def failed_twice_with_a_success(thread_id: str = "t1", history_id: str = "100") -> RunState:
    """The shape that earns a skip: two failed runs, then — the hour up — a
    third failure the caller confirmed, in a run where something else worked."""
    return failed_twice(thread_id, history_id).after_run(
        failed={thread_id: history_id}, succeeded={"other"}, confirmed={thread_id}, now=later(hours=1)
    )


# --------------------------------------------------------------------------
# Stores
# --------------------------------------------------------------------------


def test_missing_state_means_no_records(tmp_path: Path) -> None:
    """Never a crash: the cost of getting this wrong is retrying a few known
    failures, and the cost of raising is a run that does nothing at all."""
    assert LocalFileStateStore(tmp_path / "absent.json").load().failures == {}


def test_corrupt_state_means_no_records(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{ not json", encoding="utf-8")
    assert LocalFileStateStore(path).load().failures == {}


def test_state_round_trips(tmp_path: Path) -> None:
    store = LocalFileStateStore(tmp_path / "nested" / "state.json")
    store.save(failed_twice_with_a_success())
    assert store.load().should_skip("t1", "100")


def test_a_checkpoint_left_by_the_previous_design_still_loads(tmp_path: Path) -> None:
    """State files and SSM parameters written before the checkpoint was removed
    must not stop a run."""
    path = tmp_path / "state.json"
    path.write_text('{"history_id": "4000", "mailbox": "me@example.com", "last_run_at": null}', encoding="utf-8")
    loaded = LocalFileStateStore(path).load()
    assert loaded.mailbox == "me@example.com"
    assert loaded.failures == {}


def test_an_interrupted_save_leaves_the_previous_state(tmp_path: Path) -> None:
    """Written to a temporary file and renamed, so a truncated file never reads
    back as "no records"."""
    path = tmp_path / "state.json"
    store = LocalFileStateStore(path)
    store.save(RunState(mailbox="a@example.com"))
    store.save(RunState(mailbox="b@example.com"))

    assert store.load().mailbox == "b@example.com"
    assert not list(tmp_path.glob("*.tmp"))


def test_the_null_store_remembers_nothing() -> None:
    store = NullStateStore()
    store.save(failed_twice_with_a_success())
    assert store.load().failures == {}


def test_the_worst_case_fits_an_ssm_standard_parameter() -> None:
    """4 KB. Every record at its longest, and every optional field filled."""
    failures = {
        f"{n:016x}": FailureRecord(
            history_id="9" * 20,
            attempts=999,
            first_failed_at=later(days=n),
            last_failed_at=later(days=n, hours=3),
            conclusive=True,
            confirmed=True,
        )
        for n in range(MAX_RECORDED_FAILURES)
    }
    state = RunState(
        mailbox="a-rather-long-mailbox-address.for-testing@subdomain.example.co.jp",
        classifier="bedrock/anthropic.claude-sonnet-4-5-20250929-v1:0/0123456789ab",
        last_run_at=T0,
        last_success_at=T0,
        failures=failures,
    )
    assert len(state.model_dump_json().encode("utf-8")) < 4096 * 0.9


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------


def test_a_first_failure_is_recorded_once() -> None:
    state = RunState().after_run(failed={"t1": "100"}, succeeded=set(), now=T0)
    record = state.failures["t1"]
    assert record.attempts == 1
    assert record.first_failed_at == T0


def test_failing_again_unchanged_counts_another_attempt() -> None:
    state = RunState().after_run(failed={"t1": "100"}, succeeded=set(), now=T0)
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), now=later(hours=1))
    assert state.failures["t1"].attempts == 2
    assert state.failures["t1"].first_failed_at == T0


def test_failing_after_the_thread_changed_starts_over() -> None:
    state = failed_twice_with_a_success()
    state = state.after_run(failed={"t1": "200"}, succeeded=set(), now=later(hours=2))
    assert state.failures["t1"].attempts == 1
    assert state.failures["t1"].history_id == "200"
    assert not state.failures["t1"].confirmed


def test_a_success_clears_the_record() -> None:
    state = failed_twice_with_a_success()
    state = state.after_run(failed={}, succeeded={"t1"}, now=later(hours=2))
    assert "t1" not in state.failures


def test_only_a_run_with_a_success_moves_the_last_success() -> None:
    state = RunState().after_run(failed={}, succeeded={"t9"}, now=T0)
    state = state.after_run(failed={"t1": "1"}, succeeded=set(), now=later(hours=1))
    assert state.last_success_at == T0
    assert state.last_run_at == later(hours=1)


def test_past_the_cap_the_oldest_records_go_first() -> None:
    """A forgotten record costs a retry. Never a skip."""
    state = RunState()
    for n in range(MAX_RECORDED_FAILURES + 5):
        state = state.after_run(failed={f"t{n}": "1"}, succeeded=set(), now=later(minutes=n))
    assert len(state.failures) == MAX_RECORDED_FAILURES
    assert "t0" not in state.failures
    assert f"t{MAX_RECORDED_FAILURES + 4}" in state.failures


def test_past_the_cap_an_earned_skip_outlives_a_first_failure() -> None:
    """Dropping earned skips first let every new failure push one out; the thread
    pushed out failed again next run and pushed out another, every run, each a
    paid request refused the same way."""
    confirmed = {f"old{n}": "1" for n in range(MAX_RECORDED_FAILURES)}
    state = RunState().after_run(failed=confirmed, succeeded=set(), now=T0)
    state = state.after_run(failed=confirmed, succeeded=set(), now=later(minutes=1))
    state = state.after_run(failed=confirmed, succeeded={"ok"}, confirmed=set(confirmed), now=later(hours=1))
    assert len(state.skipped()) == MAX_RECORDED_FAILURES

    state = state.after_run(failed={"new": "1"}, succeeded=set(), now=later(hours=2))
    assert len(state.skipped()) == MAX_RECORDED_FAILURES
    assert "new" not in state.failures


def test_a_settled_thread_leaves_the_record_even_though_it_failed_this_run() -> None:
    """It gets its failure label in the very run it fails for the third time.
    Recorded again as a first failure there, it would be counted from one once
    more — and the record would never empty."""
    state = failed_twice().after_run(failed={"t1": "100"}, succeeded={"ok"}, settled={"t1"}, now=later(hours=1))
    assert state.failures == {}


# --------------------------------------------------------------------------
# What to do with a thread
# --------------------------------------------------------------------------


def test_a_thread_with_nothing_against_it_is_tried() -> None:
    assert RunState().standing("t1", "100", T0) == "try"


def test_one_failure_is_not_enough() -> None:
    state = RunState().after_run(failed={"t1": "100"}, succeeded={"other"}, now=T0)
    assert state.standing("t1", "100", later(days=1)) == "try"


def test_two_failures_earn_a_wait_not_a_skip() -> None:
    """A fault at the provider that lasts two minutes fails the same thread on
    two runs. Held, the thread costs nothing in the meantime; skipped, it would
    be left out after the fault had passed."""
    assert SKIP_AFTER_ATTEMPTS == 2
    state = failed_twice()
    assert state.standing("t1", "100", later(minutes=2)) == "hold"
    assert state.standing("t1", "100", T0 + CONFIRM_AFTER - timedelta(seconds=1)) == "hold"
    assert not state.should_skip("t1", "100")


def test_the_wait_ends_an_hour_after_the_first_failure() -> None:
    assert failed_twice().standing("t1", "100", T0 + CONFIRM_AFTER) == "confirm"


def test_a_confirmed_failure_is_skipped() -> None:
    state = failed_twice_with_a_success()
    assert state.standing("t1", "100", later(hours=2)) == "skip"
    assert state.should_skip("t1", "100")
    assert state.skipped() == ["t1"]


def test_a_third_failure_nobody_confirmed_is_tried_again() -> None:
    """Without proof that classification works, a failure settles nothing."""
    state = failed_twice().after_run(failed={"t1": "100"}, succeeded=set(), now=later(hours=1))
    assert state.failures["t1"].attempts == 3
    assert state.standing("t1", "100", later(hours=2)) == "confirm"


def test_a_changed_thread_is_tried_whatever_its_record_says() -> None:
    """A reply, a label, being read: any of them is worth another attempt."""
    assert failed_twice_with_a_success().standing("t1", "101", later(hours=2)) == "try"
    assert failed_twice().standing("t1", "101", later(minutes=2)) == "try"


# --------------------------------------------------------------------------
# What counts as proof
# --------------------------------------------------------------------------


def test_a_success_in_the_same_run_is_proof_for_any_failure() -> None:
    state = failed_twice()
    assert state.proves("t1", conclusive=False, succeeded_this_run=True)


def test_an_http_rejection_is_not_proven_by_an_old_success() -> None:
    """An account limit rejects requests exactly as a bad thread is rejected.
    That it was not in force last week says nothing about today."""
    state = RunState().after_run(failed={}, succeeded={"long-ago"}, now=later(days=-3))
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), now=T0)
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), now=later(minutes=1))
    assert not state.proves("t1", conclusive=False, succeeded_this_run=False)


def test_a_conclusive_failure_needs_only_that_something_ever_worked() -> None:
    """Otherwise a mailbox with one poisoned thread and little other mail would
    retry it — and pay for it, and report a failure — for as long as mail stays
    that quiet."""
    state = RunState().after_run(failed={}, succeeded={"long-ago"}, now=later(days=-3))
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), conclusive={"t1"}, now=T0)
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), conclusive={"t1"}, now=later(minutes=1))
    assert state.proves("t1", conclusive=True, succeeded_this_run=False)


def test_even_a_conclusive_failure_waits_for_a_first_success() -> None:
    """A model or prompt nothing has ever worked under may be what is broken."""
    state = RunState()
    for minute in range(2):
        state = state.after_run(failed={"t1": "100"}, succeeded=set(), conclusive={"t1"}, now=later(minutes=minute))
    assert not state.proves("t1", conclusive=True, succeeded_this_run=False)


def test_past_the_cap_a_confirmed_skip_outlives_a_thread_still_waiting() -> None:
    """Both have failed at least twice, and the confirmed one is the older.
    Ranked by age alone it would go first, be tried again, fail, and be paid
    for on every run."""
    state = failed_twice_with_a_success("settled")
    state = state.after_run(failed={"waiting": "1"}, succeeded=set(), now=later(hours=2))
    state = state.after_run(failed={"waiting": "1"}, succeeded=set(), now=later(hours=2, minutes=1))

    state = state.after_run(failed={"new": "1"}, succeeded=set(), now=later(hours=3), limit=1)
    assert set(state.failures) == {"settled"}


def test_how_many_records_are_kept_is_the_store_s_to_say(tmp_path: Path) -> None:
    """A thread with no room for its record is new, and paid for, on every
    run. Only the 4 KB parameter needs the small number."""
    from epc.state import ROOMY_RECORDED_FAILURES, S3StateStore, SsmStateStore

    assert SsmStateStore("/epc/state", client=object()).capacity == MAX_RECORDED_FAILURES
    assert S3StateStore("bucket", "key", client=object()).capacity == ROOMY_RECORDED_FAILURES
    assert LocalFileStateStore(tmp_path / "state.json").capacity == ROOMY_RECORDED_FAILURES
    assert ROOMY_RECORDED_FAILURES > MAX_RECORDED_FAILURES

    many = {f"t{n}": "1" for n in range(MAX_RECORDED_FAILURES + 30)}
    kept = RunState().after_run(failed=many, succeeded=set(), now=T0, limit=ROOMY_RECORDED_FAILURES)
    assert len(kept.failures) == len(many)
    assert len(RunState().after_run(failed=many, succeeded=set(), now=T0).failures) == MAX_RECORDED_FAILURES


def test_an_old_success_does_not_prove_a_record_with_an_inconclusive_failure_in_it() -> None:
    """The latest failure was the model answering badly, but an earlier one was
    an HTTP rejection, which an account-level fault produces too. Only a
    success in the same run says that has passed."""
    state = RunState().after_run(failed={}, succeeded={"long-ago"}, now=later(days=-3))
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), now=T0)
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), conclusive={"t1"}, now=later(minutes=1))

    assert not state.proves("t1", conclusive=True, succeeded_this_run=False)
    assert state.proves("t1", conclusive=True, succeeded_this_run=True)


def test_one_inconclusive_failure_makes_the_record_inconclusive() -> None:
    state = RunState().after_run(failed={"t1": "100"}, succeeded={"ok"}, conclusive={"t1"}, now=T0)
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), now=later(minutes=1))
    assert not state.failures["t1"].conclusive
    assert not state.proves("t1", conclusive=True, succeeded_this_run=False)


# --------------------------------------------------------------------------
# What a record is valid for
# --------------------------------------------------------------------------


def test_records_from_another_mailbox_do_not_apply() -> None:
    state = failed_twice_with_a_success().model_copy(update={"mailbox": "a@example.com", "classifier": "c"})
    assert state.for_run(mailbox="b@example.com", classifier="c", now=later(hours=2)).failures == {}


def test_a_new_model_or_prompt_retries_everything() -> None:
    state = failed_twice_with_a_success().model_copy(update={"mailbox": "a@example.com", "classifier": "old"})
    assert state.for_run(mailbox="a@example.com", classifier="new", now=later(hours=2)).failures == {}


def test_records_are_kept_for_the_same_mailbox_and_classifier() -> None:
    state = failed_twice_with_a_success().model_copy(update={"mailbox": "a@example.com", "classifier": "c"})
    assert state.for_run(mailbox="a@example.com", classifier="c", now=later(hours=2)).should_skip("t1", "100")


def test_records_are_forgotten_five_days_after_the_last_failure() -> None:
    """From the last, not the first: a tool run every three days would otherwise
    forget each thread before its third attempt, and never settle any."""
    state = RunState(mailbox="a@example.com", classifier="c")
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), now=T0)
    state = state.after_run(failed={"t1": "100"}, succeeded=set(), now=later(days=3))

    def kept(now: datetime) -> bool:
        return "t1" in state.for_run(mailbox="a@example.com", classifier="c", now=now).failures

    assert kept(later(days=6))  # six days after the first, three after the last
    assert not kept(later(days=3) + FORGET_AFTER)


def test_a_record_written_before_the_last_failure_was_kept_still_loads() -> None:
    old = '{"failures": {"t1": {"history_id": "100", "attempts": 2, "first_failed_at": "2026-09-01T12:00:00Z"}}}'
    state = RunState.model_validate_json(old)
    assert state.failures["t1"].last_failure == T0
    assert state.standing("t1", "100", T0 + CONFIRM_AFTER) == "confirm"
