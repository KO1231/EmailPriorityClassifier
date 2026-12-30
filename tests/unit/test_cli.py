"""CLI behaviour that does not touch the network."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from epc import __version__
from epc.cli import EXIT_FATAL, EXIT_OK, EXIT_PARTIAL, build_parser, main
from epc.errors import ConfigError, CredentialError

VALID_CONFIG = """
labels:
  p1: "#/P1"
  p2: "#/P2"
  p3: "#/P3"
gmail:
  extra_query: "newer_than:7d"
  max_threads: 250
"""


def test_version_is_populated() -> None:
    assert __version__
    assert __version__ != "0.0.0.dev0", "package should be installed, not run from a bare source tree"


def test_bare_invocation_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == EXIT_OK
    assert "epc" in capsys.readouterr().out


def test_version_flag_exits_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_config_validate_reports_what_it_resolved(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "config.yml"
    path.write_text(VALID_CONFIG, encoding="utf-8")

    assert main(["config", "validate", "--config", str(path)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "valid" in out
    assert "in:inbox newer_than:7d" in out
    assert "250" in out
    assert "#/P1" in out


def test_config_validate_rejects_an_invalid_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "config.yml"
    path.write_text('labels: {p1: "x", p2: "x", p3: "y"}\n', encoding="utf-8")

    assert main(["config", "validate", "--config", str(path)]) == EXIT_FATAL
    assert "distinct" in capsys.readouterr().err


def test_config_validate_shows_what_will_be_billed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A model left over from another backend validates cleanly and then fails
    on every request. It has to be on the screen to be noticed."""
    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG + "llm: {backend: anthropic}\n", encoding="utf-8")
    assert main(["config", "validate", "--config", str(config)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "llm model           claude-haiku-5-5" in out
    assert "reasoning effort    medium" in out

    config.write_text(VALID_CONFIG + "llm: {backend: anthropic, model: gpt-5.4-mini}\n", encoding="utf-8")
    assert main(["config", "validate", "--config", str(config)]) == EXIT_OK
    assert "llm model           gpt-5.4-mini" in capsys.readouterr().out


def test_a_missing_config_file_points_at_the_example(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "validate", "--config", str(tmp_path / "absent.yml")]) == EXIT_FATAL
    assert "config.yml.example" in capsys.readouterr().err


def test_the_shipped_example_config_is_valid(capsys: pytest.CaptureFixture[str]) -> None:
    """The example is the thing users copy; it must parse under the real schema."""
    example = Path(__file__).resolve().parents[2] / "config.yml.example"
    assert main(["config", "validate", "--config", str(example)]) == EXIT_OK
    assert "valid" in capsys.readouterr().out


# --------------------------------------------------------------------------
# epc failures
# --------------------------------------------------------------------------


def config_with_state(tmp_path: Path) -> Path:
    path = tmp_path / "config.yml"
    state = tmp_path / "state.json"
    path.write_text(VALID_CONFIG + f"state:\n  backend: local\n  file: {state}\n", encoding="utf-8")
    return path


def seed_failures(tmp_path: Path, *, classifier: str | None = None, now: datetime | None = None) -> None:
    from epc.state import LocalFileStateStore, RunState

    now = now or datetime.now(UTC).replace(microsecond=0)
    state = RunState(classifier=classifier).after_run(failed={"t1": "1", "t2": "1"}, succeeded={"ok"}, now=now)
    state = state.after_run(failed={"t1": "1"}, succeeded=set(), now=now)
    state = state.after_run(failed={"t1": "1"}, succeeded={"ok"}, confirmed={"t1"}, now=now)
    LocalFileStateStore(tmp_path / "state.json").save(state)


REPO = Path(__file__).resolve().parents[2]


def empty_policy(config: Path) -> Path:
    policy = config.parent / "policy.yml"
    policy.write_text("guidance: []\n", encoding="utf-8")
    return policy


def current_classifier(config: Path) -> str:
    from epc.classify.prompt import PromptRenderer
    from epc.cli import _classifier_version
    from epc.settings import load_settings

    return _classifier_version(load_settings(config), PromptRenderer.load(REPO / "prompts", empty_policy(config)))


def failures_list(config: Path) -> list[str]:
    policy = empty_policy(config)
    return ["failures", "list", "--config", str(config), "--prompts", str(REPO / "prompts"), "--policy", str(policy)]


def test_failures_list_shows_what_is_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = config_with_state(tmp_path)
    seed_failures(tmp_path, classifier=current_classifier(config))

    assert main(failures_list(config)) == EXIT_OK
    out = capsys.readouterr().out
    assert "t1" in out and "skipped" in out
    assert "t2" in out and "retrying (1/2)" in out


def test_failures_list_says_what_each_thread_is_waiting_for(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from epc.state import LocalFileStateStore, RunState

    config = config_with_state(tmp_path)
    now = datetime.now(UTC).replace(microsecond=0)
    state = RunState(classifier=current_classifier(config))
    state = state.after_run(failed={"held": "1"}, succeeded=set(), now=now)
    state = state.after_run(failed={"held": "1"}, succeeded=set(), now=now)
    LocalFileStateStore(tmp_path / "state.json").save(state)

    assert main(failures_list(config)) == EXIT_OK
    out = capsys.readouterr().out
    assert "held" in out and "waiting; tried once more after" in out
    assert "skipped" not in out


def test_failures_list_with_nothing_recorded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(failures_list(config_with_state(tmp_path))) == EXIT_OK
    assert "No recorded failures" in capsys.readouterr().out


def test_failures_list_says_when_a_change_will_retry_everything(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """It used to list these as skipped while the next run retried them all."""
    config = config_with_state(tmp_path)
    seed_failures(tmp_path, classifier="openai/an-older-model/000000000000")

    assert main(failures_list(config)) == EXIT_OK
    out = capsys.readouterr().out
    assert "retried next run" in out
    assert "skipped" not in out


def test_failures_list_leaves_out_what_has_expired(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = config_with_state(tmp_path)
    seed_failures(tmp_path, classifier=current_classifier(config), now=datetime(2020, 1, 1, tzinfo=UTC))

    assert main(failures_list(config)) == EXIT_OK
    assert "past the 5-day limit" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change",
    [{"max_output_tokens": 256}, {"reasoning_effort": "high"}, {"budget": {"thread_tokens": 1000}}],
    ids=["output-limit", "reasoning", "budget"],
)
def test_a_change_to_how_requests_are_made_changes_the_classifier_version(
    tmp_path: Path, change: dict[str, object]
) -> None:
    """Each of these can cause a refusal or a cut answer as surely as the model."""
    from epc.classify.prompt import PromptRenderer
    from epc.cli import _classifier_version
    from epc.settings import load_settings

    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    renderer = PromptRenderer.load(REPO / "prompts", REPO / "absent.yml")
    before = _classifier_version(load_settings(config), renderer)
    after = _classifier_version(load_settings(config, llm=change), renderer)
    assert before != after


def test_pacing_does_not_change_the_classifier_version(tmp_path: Path) -> None:
    from epc.classify.prompt import PromptRenderer
    from epc.cli import _classifier_version
    from epc.settings import load_settings

    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    renderer = PromptRenderer.load(REPO / "prompts", REPO / "absent.yml")
    assert _classifier_version(load_settings(config), renderer) == _classifier_version(
        load_settings(config, llm={"concurrency": 1, "requests_per_min": 5}), renderer
    )


def test_failures_clear_forgets_the_named_threads(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from epc.state import LocalFileStateStore

    config = config_with_state(tmp_path)
    seed_failures(tmp_path)

    assert main(["failures", "clear", "t1", "--config", str(config)]) == EXIT_OK
    assert set(LocalFileStateStore(tmp_path / "state.json").load().failures) == {"t2"}
    assert "Forgot 1" in capsys.readouterr().out


def test_failures_clear_with_no_ids_forgets_everything(tmp_path: Path) -> None:
    from epc.state import LocalFileStateStore

    config = config_with_state(tmp_path)
    seed_failures(tmp_path)

    assert main(["failures", "clear", "--config", str(config)]) == EXIT_OK
    assert LocalFileStateStore(tmp_path / "state.json").load().failures == {}


# --------------------------------------------------------------------------
# Configuration delivered as an environment variable
# --------------------------------------------------------------------------


@pytest.fixture
def no_config_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working directory with no config.yml, as in the image on ECS."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_the_config_can_arrive_as_an_environment_variable(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """How ECS gets it: no file in the image, the YAML injected from Parameter
    Store. The task used to exit with "configuration file not found" every run."""
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    assert main(["config", "validate"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "EPC_CONFIG_YAML: valid" in out
    assert "#/P1" in out


def test_the_variable_wins_over_the_default_file(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stray config.yml in the working directory must not replace the one the
    deployment delivered."""
    (no_config_here / "config.yml").write_text(VALID_CONFIG.replace("#/P1", "#/stray"), encoding="utf-8")
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)

    assert main(["config", "validate"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "#/P1" in out
    assert "#/stray" not in out


def test_a_file_named_on_the_command_line_wins_over_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The variable used to win even here — so one picked up from `--env-file`
    silently ran a different configuration from the one asked for."""
    path = tmp_path / "chosen.yml"
    path.write_text(VALID_CONFIG.replace("#/P1", "#/chosen"), encoding="utf-8")
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)

    assert main(["config", "validate", "--config", str(path)]) == EXIT_OK
    out = capsys.readouterr().out
    assert f"{path}: valid" in out
    assert "#/chosen" in out


def test_individual_variables_still_override_the_delivered_config(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    monkeypatch.setenv("EPC__GMAIL__MAX_THREADS", "7")
    assert main(["config", "validate"]) == EXIT_OK
    assert "max threads         7" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["labels: [unclosed", "- a list\n- not a mapping"])
def test_a_malformed_delivered_config_is_named(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    monkeypatch.setenv("EPC_CONFIG_YAML", text)
    assert main(["config", "validate"]) == EXIT_FATAL
    err = capsys.readouterr().err
    assert "EPC_CONFIG_YAML" in err
    assert "not found" not in err


def test_policy_can_arrive_as_an_environment_variable(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    monkeypatch.setenv("EPC_POLICY_YAML", "guidance:\n  - Mail from the landlord is always P1.\n")

    assert main(["prompt", "render", "--prompts", str(REPO / "prompts")]) == EXIT_OK
    out = capsys.readouterr().out
    assert "# policy: EPC_POLICY_YAML" in out
    assert "Mail from the landlord is always P1." in out


def test_a_policy_named_on_the_command_line_wins_over_the_variable(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    policy = no_config_here / "mine.yml"
    policy.write_text("guidance:\n  - From the file.\n", encoding="utf-8")
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    monkeypatch.setenv("EPC_POLICY_YAML", "guidance:\n  - From the variable.\n")

    assert main(["prompt", "render", "--prompts", str(REPO / "prompts"), "--policy", str(policy)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "From the file." in out
    assert "From the variable." not in out


# --------------------------------------------------------------------------
# Commands that talk to Gmail, against a fake
# --------------------------------------------------------------------------


class FakeGmailClient:
    def __init__(self, labels: dict[str, str], thread_labels: dict[str, set[str]] | None = None) -> None:
        self.labels = dict(labels)  # name -> id
        self.thread_labels = thread_labels or {}
        self.created: list[str] = []
        self.writes: list[tuple[list[str], list[str]]] = []

    def list_labels(self) -> list[object]:
        from epc.gmail.labels import GmailLabel

        return [GmailLabel(id=label_id, name=name) for name, label_id in self.labels.items()]

    def create_label(self, name: str) -> object:
        self.created.append(name)
        self.labels[name] = f"Label_new_{len(self.created)}"
        return None

    def thread_label_ids(self, thread_id: str) -> set[str]:
        from epc.errors import GmailError

        if thread_id not in self.thread_labels:
            raise GmailError("thread not found")
        return self.thread_labels[thread_id]

    def batch_modify(self, message_ids: object, *, add_label_ids: object = (), remove_label_ids: object = ()) -> None:
        self.writes.append((list(message_ids), list(add_label_ids)))  # type: ignore[call-overload]


PRIORITY_LABELS = {"#/P1": "Label_1", "#/P2": "Label_2", "#/P3": "Label_3"}


def use_fake_client(monkeypatch: pytest.MonkeyPatch, client: FakeGmailClient) -> None:
    monkeypatch.setattr("epc.cli._gmail_client", lambda _settings: client)


def test_labels_create_makes_only_the_missing_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    client = FakeGmailClient({"#/P1": "Label_1"})
    use_fake_client(monkeypatch, client)

    assert main(["labels", "--create", "--config", str(config)]) == EXIT_OK
    assert client.created == ["#/P2", "#/P3"]
    assert "Created label '#/P2'" in capsys.readouterr().out


WITH_FAILED_LABEL = VALID_CONFIG.replace('p3: "#/P3"', 'p3: "#/P3"\n  failed: "#/Failed"')


def test_labels_create_makes_the_failure_label_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(WITH_FAILED_LABEL, encoding="utf-8")
    client = FakeGmailClient(PRIORITY_LABELS)
    use_fake_client(monkeypatch, client)

    assert main(["labels", "--create", "--config", str(config)]) == EXIT_OK
    assert client.created == ["#/Failed"]
    assert "failed  #/Failed" in capsys.readouterr().out


def test_a_missing_failure_label_stops_a_run_before_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(WITH_FAILED_LABEL, encoding="utf-8")
    use_fake_client(monkeypatch, FakeGmailClient(PRIORITY_LABELS))

    assert main(["labels", "--config", str(config)]) == EXIT_FATAL
    assert "labels.failed" in capsys.readouterr().err


def test_config_validate_shows_the_failure_label(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "config.yml"
    config.write_text(WITH_FAILED_LABEL, encoding="utf-8")
    assert main(["config", "validate", "--config", str(config)]) == EXIT_OK
    assert "failed  #/Failed" in capsys.readouterr().out


def test_labels_without_create_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    client = FakeGmailClient({"#/P1": "Label_1"})
    use_fake_client(monkeypatch, client)

    assert main(["labels", "--config", str(config)]) == EXIT_FATAL
    assert client.created == []


def write_plan(path: Path, *mutations: object) -> None:
    path.write_text("".join(m.model_dump_json() + "\n" for m in mutations), encoding="utf-8")  # type: ignore[attr-defined]


def planned(thread_id: str, label: str, *, origin: str = "classified") -> object:
    from datetime import UTC, datetime

    from epc.actions.model import ThreadMutation
    from epc.priority import Priority

    return ThreadMutation(
        thread_id=thread_id,
        message_ids=[f"{thread_id}-m1"],
        add_label_ids=[label],
        priority=Priority.P1,
        classified_at=datetime(2026, 9, 14, tzinfo=UTC),
        origin=origin,  # type: ignore[arg-type]
    )


def planned_failure(thread_id: str) -> object:
    from datetime import UTC, datetime

    from epc.actions.model import ThreadMutation

    return ThreadMutation(
        thread_id=thread_id,
        message_ids=[f"{thread_id}-m1"],
        add_label_ids=["Label_F"],
        classified_at=datetime(2026, 9, 14, tzinfo=UTC),
        origin="failed",
    )


def test_apply_does_not_mark_failed_a_thread_prioritised_since_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planned failure label is as stale as any other plan once a person has
    given the thread a priority."""
    config = tmp_path / "config.yml"
    config.write_text(WITH_FAILED_LABEL, encoding="utf-8")
    plan = tmp_path / "plan.jsonl"
    write_plan(plan, planned_failure("still-failed"), planned_failure("settled-by-hand"))
    labels = {**PRIORITY_LABELS, "#/Failed": "Label_F"}
    client = FakeGmailClient(labels, {"still-failed": {"INBOX"}, "settled-by-hand": {"INBOX", "Label_2"}})
    use_fake_client(monkeypatch, client)

    assert main(["apply", str(plan), "--config", str(config)]) == EXIT_OK
    assert client.writes == [(["still-failed-m1"], ["Label_F"])]


def test_apply_skips_threads_labelled_since_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hours can pass between a dry run and its replay. A label a person set in
    that time must not be overwritten by the replay."""
    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    plan = tmp_path / "plan.jsonl"
    write_plan(plan, planned("untouched", "Label_1"), planned("relabelled", "Label_1"))
    client = FakeGmailClient(PRIORITY_LABELS, {"untouched": {"INBOX"}, "relabelled": {"INBOX", "Label_3"}})
    use_fake_client(monkeypatch, client)

    assert main(["apply", str(plan), "--config", str(config)]) == EXIT_OK
    assert client.writes == [(["untouched-m1"], ["Label_1"])]
    assert "skipped 1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("labels_now", "applied"),
    [({"Label_2"}, True), (set(), False), ({"Label_1"}, False)],
    ids=["still-carried-label", "label-removed", "label-changed"],
)
def test_apply_carries_a_label_only_if_the_thread_still_has_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, labels_now: set[str], applied: bool
) -> None:
    """A removed label is a request to re-classify; carrying it back would undo that."""
    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    plan = tmp_path / "plan.jsonl"
    write_plan(plan, planned("t1", "Label_2", origin="carried_forward"))
    client = FakeGmailClient(PRIORITY_LABELS, {"t1": {"INBOX", *labels_now}})
    use_fake_client(monkeypatch, client)

    assert main(["apply", str(plan), "--config", str(config)]) == EXIT_OK
    assert bool(client.writes) is applied


def test_apply_does_not_write_what_it_could_not_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    plan = tmp_path / "plan.jsonl"
    write_plan(plan, planned("gone", "Label_1"))
    client = FakeGmailClient(PRIORITY_LABELS, {})
    use_fake_client(monkeypatch, client)

    assert main(["apply", str(plan), "--config", str(config)]) == EXIT_PARTIAL
    assert client.writes == []
    assert "labels could not be checked" in capsys.readouterr().err


def test_a_policy_path_that_does_not_exist_is_an_error(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mistyped path used to classify the whole run without personal rules."""
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    code = main(["prompt", "render", "--prompts", str(REPO / "prompts"), "--policy", "polcy.yml"])
    assert code == EXIT_FATAL
    assert "policy file not found: polcy.yml" in capsys.readouterr().err


def test_no_policy_at_all_is_still_fine(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    assert main(["prompt", "render", "--prompts", str(REPO / "prompts")]) == EXIT_OK
    assert "# policy: none" in capsys.readouterr().out


# --------------------------------------------------------------------------
# epc run output
# --------------------------------------------------------------------------


def run_with_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], summary: object
) -> tuple[int, list[str]]:
    """`epc run` with Gmail, the model and the pipeline itself replaced."""
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    use_fake_client(monkeypatch, FakeGmailClient(PRIORITY_LABELS))
    monkeypatch.setattr("epc.classify.factory.build_classifier", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("epc.pipeline.Pipeline.run", lambda _self: summary)
    code = main(["run", "--dry-run", "--prompts", str(REPO / "prompts")])
    return code, capsys.readouterr().out.strip().splitlines()


def test_a_run_gives_the_pipeline_the_failure_label(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The feature is one keyword argument away from being switched off with
    every other test still passing."""
    from epc.pipeline import Pipeline, RunSummary

    built: list[dict[str, object]] = []
    real_init = Pipeline.__init__

    def init(self: Pipeline, **options: object) -> None:
        built.append(options)
        real_init(self, **options)  # type: ignore[arg-type]

    monkeypatch.setenv("EPC_CONFIG_YAML", WITH_FAILED_LABEL)
    use_fake_client(monkeypatch, FakeGmailClient({**PRIORITY_LABELS, "#/Failed": "Label_F"}))
    monkeypatch.setattr("epc.classify.factory.build_classifier", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(Pipeline, "__init__", init)
    monkeypatch.setattr(Pipeline, "run", lambda _self: RunSummary())

    assert main(["run", "--dry-run", "--prompts", str(REPO / "prompts")]) == EXIT_OK
    assert built[0]["failed_label_id"] == "Label_F"


def test_a_run_with_nothing_to_do_prints_one_line(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a one-minute schedule, a full summary every time buries the runs that
    did something: about 17,000 lines a day."""
    from epc.pipeline import RunSummary

    code, lines = run_with_summary(monkeypatch, capsys, RunSummary(elapsed_seconds=2.5))
    assert code == EXIT_OK
    assert len(lines) == 1
    assert "nothing to do (2.5s)" in lines[0]


def test_a_run_that_did_something_prints_the_full_summary(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from epc.pipeline import RunSummary

    code, lines = run_with_summary(monkeypatch, capsys, RunSummary(listed=1, classified=1, dispatched_via="jsonl"))
    assert code == EXIT_OK
    assert lines[0].startswith("Query: ")
    assert any(line.startswith("=== Summary 20") for line in lines)
    assert any("Replay with" in line for line in lines)


def test_an_empty_run_that_failed_is_not_quiet(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing listed, but the state could not be saved: that has to be seen."""
    from epc.pipeline import RunSummary

    code, lines = run_with_summary(monkeypatch, capsys, RunSummary(state_not_saved=True))
    assert code == EXIT_PARTIAL
    assert len(lines) > 1
    assert any("run state could not be saved" in line for line in lines)


@pytest.fixture
def log_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A run configured to keep a log file, with logging put back afterwards."""
    import logging

    import structlog

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    path = tmp_path / "log" / "epc.log"
    monkeypatch.setenv("EPC__OBSERVABILITY__LOG_FILE", str(path))
    yield path
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("epc.output").handlers.clear()
    logging.getLogger("epc.output").propagate = True
    structlog.reset_defaults()


def test_what_a_run_prints_is_kept_in_the_log_file(
    no_config_here: Path, log_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The container's own log goes when the container is replaced. The file is
    what is left to say what the runs did."""
    from epc.pipeline import RunSummary

    _code, lines = run_with_summary(monkeypatch, capsys, RunSummary(listed=1, classified=1, dispatched_via="jsonl"))
    assert log_file.read_text(encoding="utf-8").strip().splitlines() == lines


def test_a_run_with_nothing_to_do_leaves_its_one_line_in_the_log_file(
    no_config_here: Path, log_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from epc.pipeline import RunSummary

    run_with_summary(monkeypatch, capsys, RunSummary(elapsed_seconds=2.5))
    (line,) = log_file.read_text(encoding="utf-8").splitlines()
    assert "nothing to do (2.5s)" in line


def test_a_config_file_that_is_not_yaml_is_an_error_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yml"
    config.write_text('labels:\n  p1: "#/P1"\n   p2: one space too many\n', encoding="utf-8")

    assert main(["config", "validate", "--config", str(config)]) == EXIT_FATAL
    err = capsys.readouterr().err
    assert err.startswith(f"error: {config} is not valid YAML")


@pytest.mark.parametrize(
    ("broken", "expected"),
    [
        ('labels:\n  p1: "#/P1"\n   p2: one space too many\n', "is not valid YAML"),
        (VALID_CONFIG + "not_a_setting: sk-pasted-by-mistake\n", "not_a_setting: Extra inputs are not permitted"),
    ],
)
def test_a_config_that_will_not_load_still_leaves_a_line_in_the_log_file(
    broken: str, expected: str, tmp_path: Path, log_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The commonest reason a service keeps restarting, and the one case where
    the configuration cannot say where the log file is. compose.yaml names the
    file in the environment, and that is enough to write the line."""
    config = tmp_path / "config.yml"
    config.write_text(broken, encoding="utf-8")

    assert main(["run", "--config", str(config), "--prompts", str(REPO / "prompts")]) == EXIT_FATAL
    (line,) = log_file.read_text(encoding="utf-8").splitlines()
    assert line.startswith("20")
    assert expected in line
    # What was typed is on the console for whoever is there, and not in a file.
    assert "sk-pasted-by-mistake" not in line


def test_a_config_file_the_process_may_not_read_is_an_error_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mounted file with the wrong owner: the commonest way a container
    cannot read its configuration."""
    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    real_read = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == config:
            raise PermissionError(13, "Permission denied")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)

    assert main(["config", "validate", "--config", str(config)]) == EXIT_FATAL
    assert capsys.readouterr().err.strip() == f"error: {config} cannot be read: Permission denied"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"- a\n- list\n", "must be a mapping of names to values"),
        (b"just a sentence\n", "must be a mapping of names to values"),
        (b"1: one\n2: two\n", "must be a mapping of names to values"),
        (b"labels:\n  p1: \xff\xfe\n", "is not UTF-8 text"),
    ],
)
def test_a_config_file_of_the_wrong_shape_is_an_error_not_a_traceback(
    content: bytes, expected: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yml"
    config.write_bytes(content)

    assert main(["config", "validate", "--config", str(config)]) == EXIT_FATAL
    assert capsys.readouterr().err.strip() == f"error: {config} {expected}"


def test_a_variable_that_is_not_the_json_a_setting_needs_is_an_error_not_a_traceback(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    monkeypatch.setenv("EPC__LABELS", "{not json")

    assert main(["config", "validate"]) == EXIT_FATAL
    err = capsys.readouterr().err
    assert err.startswith("error: an environment variable could not be read as a setting")
    assert "Traceback" not in err


def test_a_yaml_error_says_where_without_quoting_the_line(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Given the text, the YAML library quotes the line it stopped at. That
    line is someone's configuration, and the error goes to a log file."""
    monkeypatch.setenv("EPC_CONFIG_YAML", "labels:\n  p1: one\n  bad: x: y sk-pasted-by-mistake\n")

    assert main(["config", "validate"]) == EXIT_FATAL
    err = capsys.readouterr().err
    assert err.startswith("error: EPC_CONFIG_YAML is not valid YAML: line 3, column ")
    assert "sk-pasted-by-mistake" not in err


def test_a_policy_of_the_wrong_shape_is_reported_as_the_policy_s(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reported as an invalid configuration, it sent whoever read it to the
    wrong file."""
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    policy = no_config_here / "policy.yml"
    policy.write_text("guidance: one sentence where a list belongs, sk-pasted-by-mistake\n", encoding="utf-8")

    code = main(["prompt", "render", "--policy", str(policy), "--prompts", str(REPO / "prompts")])
    err = capsys.readouterr().err
    assert code == EXIT_FATAL
    assert err.startswith(f"error: {policy}: invalid (guidance: ")
    assert "sk-pasted-by-mistake" not in err


def test_only_a_run_sets_up_the_log_file_for_an_error(
    tmp_path: Path, log_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`config validate` on a broken file is someone checking, at a terminal."""
    config = tmp_path / "config.yml"
    config.write_text("labels: [not, a, mapping]\n", encoding="utf-8")

    assert main(["config", "validate", "--config", str(config)]) == EXIT_FATAL
    assert not log_file.exists()


def test_the_error_that_ended_a_run_is_kept_in_the_log_file_with_its_time(
    no_config_here: Path, log_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What explains, afterwards, why a service kept restarting."""
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)

    def no_credentials(_settings: object) -> object:
        raise CredentialError("no Gmail credentials are stored yet")

    monkeypatch.setattr("epc.cli._gmail_client", no_credentials)

    assert main(["run", "--prompts", str(REPO / "prompts")]) == EXIT_FATAL
    (line,) = log_file.read_text(encoding="utf-8").splitlines()
    assert line.endswith("error: no Gmail credentials are stored yet")
    assert line.startswith("20")
    assert "error: no Gmail credentials are stored yet" in capsys.readouterr().err


# --------------------------------------------------------------------------
# epc run --every
# --------------------------------------------------------------------------


class FakeStop:
    """A stop request that arrives when the test says, and a wait that does not
    wait. Records how long each wait was asked to be."""

    def __init__(self, *, stop_during_wait: int | None = None) -> None:
        self.waits: list[float] = []
        self._requested = False
        self._stop_during_wait = stop_during_wait

    def set(self) -> None:
        self._requested = True

    def is_set(self) -> bool:
        return self._requested

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        if self._stop_during_wait == len(self.waits):
            self._requested = True
        return self._requested


def use_stop(monkeypatch: pytest.MonkeyPatch, stop: FakeStop) -> None:
    from contextlib import contextmanager

    @contextmanager
    def shutdown_on_signal() -> Iterator[FakeStop]:
        yield stop

    monkeypatch.setattr("epc.shutdown.shutdown_on_signal", shutdown_on_signal)


def use_a_sink_that_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for the sink of a run that is not a dry run. The real one wants
    a real Gmail client; these tests replace the pipeline's work anyway."""
    monkeypatch.setattr("epc.backends.build_sink", lambda *_args, **_kwargs: object())


def use_runs(monkeypatch: pytest.MonkeyPatch, *outcomes: int | Exception | Callable[[], int]) -> list[object]:
    """Replace the run itself. Each outcome is an exit code, an error to raise,
    or something to call; returns the stop request each run was handed."""
    handed: list[object] = []
    remaining = list(outcomes)

    def run_once(_args: object, stopping: object = None) -> int:
        handed.append(stopping)
        outcome = remaining.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome if isinstance(outcome, int) else outcome()

    monkeypatch.setattr("epc.cli._run_once", run_once)
    return handed


@pytest.mark.parametrize(("text", "seconds"), [("45s", 45), ("5m", 300), ("1h", 3600), ("90", 90), (" 2m ", 120)])
def test_an_interval_is_read_as_seconds(text: str, seconds: int) -> None:
    assert build_parser().parse_args(["run", "--every", text]).every == seconds


@pytest.mark.parametrize("text", ["0", "0m", "-5", "1.5m", "5 m", "5d", "soon", ""])
def test_what_is_not_an_interval_is_refused(text: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Before anything runs: a typo in a compose file must not become a loop
    with no pause in it."""
    with pytest.raises(SystemExit):
        build_parser().parse_args(["run", f"--every={text}"])
    assert "is not an interval" in capsys.readouterr().err


def test_without_every_a_run_happens_once(monkeypatch: pytest.MonkeyPatch) -> None:
    handed = use_runs(monkeypatch, EXIT_OK)
    assert main(["run"]) == EXIT_OK
    assert handed == [None]  # and it keeps its own stop request, as before


def test_every_keeps_running_until_asked_to_stop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stop = FakeStop(stop_during_wait=3)
    use_stop(monkeypatch, stop)
    handed = use_runs(monkeypatch, EXIT_OK, EXIT_PARTIAL, EXIT_OK)

    assert main(["run", "--every", "1m"]) == EXIT_OK
    # Three runs, each handed the one stop request, so a stop that arrives in
    # the middle of a run reaches the pipeline.
    assert handed == [stop, stop, stop]
    assert "Stopped on request." in capsys.readouterr().out


def test_a_run_that_lost_threads_does_not_end_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exit code 2 is a run that completed. The threads it lost come back."""
    stop = FakeStop(stop_during_wait=2)
    use_stop(monkeypatch, stop)
    handed = use_runs(monkeypatch, EXIT_PARTIAL, EXIT_PARTIAL)

    assert main(["run", "--every", "1m"]) == EXIT_PARTIAL
    assert len(handed) == 2


def test_the_interval_runs_from_start_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run of 20 seconds is followed by a wait of 40, not of 60. One that
    outlasts the interval is followed at once, never by a negative wait."""
    clock = iter([0.0, 20.0, 100.0, 190.0])  # start, end, start, end
    monkeypatch.setattr("epc.cli.time.monotonic", lambda: next(clock))
    stop = FakeStop(stop_during_wait=2)
    use_stop(monkeypatch, stop)
    use_runs(monkeypatch, EXIT_OK, EXIT_OK)

    main(["run", "--every", "60s"])
    assert stop.waits == [40.0, 0.0]


def test_a_stop_during_a_run_is_not_followed_by_another(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = FakeStop()
    use_stop(monkeypatch, stop)

    def interrupted() -> int:
        stop.set()
        return EXIT_OK

    handed = use_runs(monkeypatch, interrupted, EXIT_OK)
    assert main(["run", "--every", "1m"]) == EXIT_OK
    assert len(handed) == 1


@pytest.mark.parametrize("error", [ConfigError("no such label"), CredentialError("token revoked")])
def test_an_error_that_ends_a_run_ends_the_loop(
    error: Exception, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Retrying is the restart policy's job. A loop that carried on would look
    alive to `docker compose ps` while doing nothing."""
    stop = FakeStop()
    use_stop(monkeypatch, stop)
    handed = use_runs(monkeypatch, EXIT_OK, error, EXIT_OK)

    assert main(["run", "--every", "1m"]) == EXIT_FATAL
    assert len(handed) == 2
    assert str(error) in capsys.readouterr().err


def test_every_run_reads_the_configuration_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An edit to config.yml takes effect at the next run, with no restart."""
    from epc.pipeline import Pipeline, RunSummary

    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    seen: list[int] = []
    stop = FakeStop()
    use_stop(monkeypatch, stop)
    real_init = Pipeline.__init__

    def init(self: Pipeline, **options: Any) -> None:
        seen.append(options["settings"].gmail.max_threads)
        assert options["shutdown"] is stop
        real_init(self, **options)

    def run(_self: Pipeline) -> RunSummary:
        config.write_text(VALID_CONFIG.replace("max_threads: 250", "max_threads: 7"), encoding="utf-8")
        if len(seen) == 2:
            stop.set()
        return RunSummary()

    monkeypatch.chdir(tmp_path)
    use_fake_client(monkeypatch, FakeGmailClient(PRIORITY_LABELS))
    use_a_sink_that_writes(monkeypatch)
    monkeypatch.setattr("epc.classify.factory.build_classifier", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(Pipeline, "__init__", init)
    monkeypatch.setattr(Pipeline, "run", run)

    args = ["run", "--every", "1m", "--config", str(config), "--prompts", str(REPO / "prompts")]
    assert main(args) == EXIT_OK
    assert seen == [250, 7]


def refuses_to_repeat(
    args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> list[object]:
    """Run `args` under a stop that never comes; return the pipelines built."""
    from epc.pipeline import Pipeline, RunSummary

    built: list[object] = []
    # A stop that does come: if the refusal is ever lost, the test fails; it does not hang.
    use_stop(monkeypatch, FakeStop(stop_during_wait=3))
    client = FakeGmailClient(PRIORITY_LABELS)
    client.list_labels = lambda: pytest.fail("the mailbox was reached")  # type: ignore[method-assign]
    use_fake_client(monkeypatch, client)
    monkeypatch.setattr("epc.classify.factory.build_classifier", lambda *_args, **_kwargs: object())

    def run(self: Pipeline) -> RunSummary:
        built.append(self)
        return RunSummary()

    monkeypatch.setattr(Pipeline, "run", run)

    assert main([*args, "--prompts", str(REPO / "prompts")]) == EXIT_FATAL
    assert "--every cannot be combined with a dry run" in capsys.readouterr().err
    return built


def test_every_refuses_a_dry_run_asked_for_on_the_command_line(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run labels nothing, so the next run finds the same mail and pays
    to classify it again, a minute later, for as long as the process is up."""
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG)
    assert refuses_to_repeat(["run", "--every", "1m", "--dry-run"], monkeypatch, capsys) == []


def test_every_refuses_a_dry_run_asked_for_in_the_configuration(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EPC_CONFIG_YAML", VALID_CONFIG + "dry_run: true\n")
    assert refuses_to_repeat(["run", "--every", "1m"], monkeypatch, capsys) == []


def test_a_dry_run_switched_on_while_running_ends_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The configuration is read again for every run, this setting included."""
    from epc.pipeline import Pipeline, RunSummary

    config = tmp_path / "config.yml"
    config.write_text(VALID_CONFIG, encoding="utf-8")
    runs: list[int] = []
    # A stop that does come: if the refusal is ever lost, the test fails; it does not hang.
    use_stop(monkeypatch, FakeStop(stop_during_wait=3))

    def run(_self: Pipeline) -> RunSummary:
        runs.append(1)
        config.write_text(VALID_CONFIG + "dry_run: true\n", encoding="utf-8")
        return RunSummary()

    monkeypatch.chdir(tmp_path)
    use_fake_client(monkeypatch, FakeGmailClient(PRIORITY_LABELS))
    use_a_sink_that_writes(monkeypatch)
    monkeypatch.setattr("epc.classify.factory.build_classifier", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(Pipeline, "run", run)

    args = ["run", "--every", "1m", "--config", str(config), "--prompts", str(REPO / "prompts")]
    assert main(args) == EXIT_FATAL
    assert runs == [1]
    assert "--every cannot be combined with a dry run" in capsys.readouterr().err


def test_a_single_dry_run_is_as_it_was(
    no_config_here: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from epc.pipeline import RunSummary

    code, _lines = run_with_summary(monkeypatch, capsys, RunSummary())
    assert code == EXIT_OK


# --------------------------------------------------------------------------
# login
# --------------------------------------------------------------------------


def login_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *flags: str, typed: str | None = "http://localhost/?code=c"
) -> tuple[int, list[object]]:
    """Run `epc login`, with the consent flow replaced by one that calls back."""
    path = tmp_path / "config.yml"
    path.write_text(VALID_CONFIG, encoding="utf-8")
    answers: list[object] = []

    def authorise(_store: object, *, client_secrets_file: Path, paste_redirect: object = None) -> None:
        del client_secrets_file
        answers.append(paste_redirect("https://consent.example.invalid/") if callable(paste_redirect) else None)

    def read_line(_prompt: str) -> str:
        if typed is None:
            raise EOFError
        return typed

    monkeypatch.setattr("epc.gmail.auth.authorise", authorise)
    monkeypatch.setattr("builtins.input", read_line)
    return main(["login", "--config", str(path), *flags]), answers


def test_login_opens_a_browser_unless_told_there_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, answers = login_with(tmp_path, monkeypatch)
    assert code == EXIT_OK
    assert answers == [None]


def test_login_without_a_browser_shows_the_url_and_reads_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a VPS the URL is opened somewhere else, and what comes back is typed in."""
    code, answers = login_with(tmp_path, monkeypatch, "--no-browser")

    assert code == EXIT_OK
    assert answers == ["http://localhost/?code=c"]
    assert "https://consent.example.invalid/" in capsys.readouterr().out


def test_login_without_a_browser_needs_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Run from cron or without `-it`, there is nobody to paste anything."""
    code, _ = login_with(tmp_path, monkeypatch, "--no-browser", typed=None)

    assert code == EXIT_FATAL
    assert "interactive terminal" in capsys.readouterr().err
