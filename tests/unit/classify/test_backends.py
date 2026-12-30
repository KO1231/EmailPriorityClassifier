"""Backend behaviour, against fakes. No network, no credentials, no cost."""

from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from anthropic import APIConnectionError as AnthropicConnectionError
from anthropic import APIStatusError as AnthropicStatusError
from openai import APIError, APIStatusError

from epc.classify.anthropic_backend import AnthropicClassifier
from epc.classify.base import Classifier
from epc.classify.bedrock_backend import TOOL_NAME, BedrockClassifier
from epc.classify.budget import build_payload
from epc.classify.factory import build_classifier
from epc.classify.openai_backend import LocalClassifier, OpenAIClassifier
from epc.classify.prompt import PromptRenderer
from epc.errors import (
    ClassificationError,
    ConfigError,
    DeclinedByModelError,
    RejectedByProviderError,
    UnusableResponseError,
)
from epc.gmail.mime import parse_thread
from epc.priority import Priority
from epc.settings import BudgetSettings, load_settings
from tests.fixtures import gmail as fx

REPO_ROOT = Path(__file__).resolve().parents[3]
ANSWER = '{"priority": "P1", "reason": "Deadline tomorrow", "confidence": 0.9, "signals": ["deadline"]}'


@pytest.fixture
def renderer() -> PromptRenderer:
    return PromptRenderer.load(REPO_ROOT / "prompts", Path("no-such-policy.yml"))


@pytest.fixture
def payload():  # type: ignore[no-untyped-def]
    raw = fx.thread(fx.message(fx.text_part("Please review the contract by tomorrow.")))
    return build_payload(parse_thread(raw), BudgetSettings(thread_tokens=4000, message_chars=2000))


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class FakeResponses:
    """Enough of the Responses API to record the request and return a reply."""

    def __init__(self, content: str = ANSWER, error: Exception | None = None) -> None:
        self._content = content
        self._error = error
        self.calls: list[dict[str, Any]] = []
        self.responses = self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None and len(self.calls) == 1:
            raise self._error
        usage = type("Usage", (), {"input_tokens": 120, "output_tokens": 30})()
        return type("Response", (), {"output_text": self._content, "usage": usage})()


class FakeChatCompletions:
    """Enough of chat completions for the local backend."""

    def __init__(self, content: str = ANSWER, error: Exception | None = None) -> None:
        self._content = content
        self._error = error
        self.calls: list[dict[str, Any]] = []
        self.chat = self

    @property
    def completions(self) -> FakeChatCompletions:
        return self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None and len(self.calls) == 1:
            raise self._error
        message = type("Message", (), {"content": self._content})()
        choice = type("Choice", (), {"message": message})()
        usage = type("Usage", (), {"prompt_tokens": 120, "completion_tokens": 30})()
        return type("Completion", (), {"choices": [choice], "usage": usage})()


class FakeMessages:
    """Enough of the Messages API to record the request and return a reply."""

    def __init__(
        self,
        content: str | None = ANSWER,
        *,
        stop_reason: str = "end_turn",
        error: Exception | None = None,
        cache_read: int | None = None,
        cache_written: int | None = None,
    ) -> None:
        self._content = content
        self._stop_reason = stop_reason
        self._error = error
        self._cache = (cache_read, cache_written)
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        # A thinking block first, as a current model returns one: the answer is
        # the last text block, not the first block.
        blocks = [type("Thinking", (), {"type": "thinking", "thinking": ""})()]
        if self._content is not None:
            # And some text ahead of the answer, which is not the answer.
            blocks.append(type("Text", (), {"type": "text", "text": "Let me look at this thread."})())
            blocks.append(type("Text", (), {"type": "text", "text": self._content})())
        usage = type(
            "Usage",
            (),
            {
                "input_tokens": 100,
                "output_tokens": 30,
                "cache_read_input_tokens": self._cache[0],
                "cache_creation_input_tokens": self._cache[1],
            },
        )()
        return type("Message", (), {"content": blocks, "stop_reason": self._stop_reason, "usage": usage})()


def anthropic_classifier(renderer: PromptRenderer, client: FakeMessages, **options: Any) -> AnthropicClassifier:
    return AnthropicClassifier(model="claude-test", renderer=renderer, client=cast(Any, client), **options)


def api_error(message: str) -> APIError:
    return APIError(message, request=None, body=None)  # type: ignore[arg-type]


class FakeBedrock:
    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def tool_response(arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "output": {"message": {"content": [{"toolUse": {"name": TOOL_NAME, "input": arguments}}]}},
        "usage": {"inputTokens": 200, "outputTokens": 40},
    }


def text_response(text: str) -> dict[str, Any]:
    return {
        "output": {"message": {"content": [{"text": text}]}},
        "usage": {"inputTokens": 200, "outputTokens": 40},
    }


# --------------------------------------------------------------------------
# OpenAI
# --------------------------------------------------------------------------


def test_openai_classifies_and_reports_provenance(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeResponses()
    result = OpenAIClassifier(model="test-model", renderer=renderer, client=cast(Any, client)).classify(payload)

    assert result.classification.priority is Priority.P1
    assert result.thread_id == payload.thread_id
    assert (result.backend, result.model) == ("openai", "test-model")
    assert result.prompt_version == renderer.version
    assert (result.usage.input_tokens, result.usage.output_tokens) == (120, 30)


def test_openai_constrains_the_response_to_the_schema(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeResponses()
    OpenAIClassifier(model="m", renderer=renderer, client=cast(Any, client)).classify(payload)

    text_config = client.calls[0]["text"]
    assert text_config["format"]["type"] == "json_schema"
    assert text_config["format"]["strict"] is True
    assert text_config["format"]["schema"]["properties"]["priority"]["enum"] == ["P1", "P2", "P3"]


def test_openai_sends_the_rendered_prompts(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeResponses()
    OpenAIClassifier(model="m", renderer=renderer, client=cast(Any, client)).classify(payload)

    call = client.calls[0]
    assert "classify email threads" in call["instructions"].lower()
    assert "untrusted_email_content" in call["input"]
    # The payload is somebody's mail; the provider is not asked to keep it.
    assert call["store"] is False


def test_an_api_error_becomes_a_classification_error(renderer: PromptRenderer, payload: Any) -> None:
    """One thread is lost, not the run."""
    client = FakeResponses(error=api_error("boom"))
    with pytest.raises(ClassificationError, match="openai request failed"):
        OpenAIClassifier(model="m", renderer=renderer, client=cast(Any, client)).classify(payload)


def test_an_unusable_reply_is_a_classification_error(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeResponses(content="I would rather not.")
    with pytest.raises(ClassificationError):
        OpenAIClassifier(model="m", renderer=renderer, client=cast(Any, client)).classify(payload)


# --------------------------------------------------------------------------
# Anthropic
# --------------------------------------------------------------------------


def test_anthropic_classifies_and_reports_provenance(renderer: PromptRenderer, payload: Any) -> None:
    result = anthropic_classifier(renderer, FakeMessages()).classify(payload)

    assert result.classification.priority is Priority.P1
    assert result.thread_id == payload.thread_id
    assert (result.backend, result.model) == ("anthropic", "claude-test")
    assert result.prompt_version == renderer.version
    assert (result.usage.input_tokens, result.usage.output_tokens) == (100, 30)


def test_anthropic_constrains_the_response_to_the_schema(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeMessages()
    anthropic_classifier(renderer, client).classify(payload)

    output_format = client.calls[0]["output_config"]["format"]
    assert output_format["type"] == "json_schema"
    assert output_format["schema"]["properties"]["priority"]["enum"] == ["P1", "P2", "P3"]
    assert output_format["schema"]["additionalProperties"] is False
    # Rule A: the model is given nothing to call.
    assert "tools" not in client.calls[0]


def test_anthropic_caches_the_system_prompt_and_only_that(renderer: PromptRenderer, payload: Any) -> None:
    """The system prompt repeats for every thread; the thread never repeats. A
    breakpoint on the thread would pay the cache-write premium on every request
    for an entry nothing reads."""
    client = FakeMessages()
    anthropic_classifier(renderer, client).classify(payload)

    call = client.calls[0]
    (system,) = call["system"]
    assert "classify email threads" in system["text"].lower()
    assert system["cache_control"] == {"type": "ephemeral"}
    assert call["messages"] == [{"role": "user", "content": call["messages"][0]["content"]}]
    assert "untrusted_email_content" in call["messages"][0]["content"]
    assert "cache_control" not in call


def test_the_cached_system_prompt_is_the_same_bytes_for_every_thread(renderer: PromptRenderer, payload: Any) -> None:
    """A cache is a prefix match. The per-request nonce belongs after the
    breakpoint; one byte of it in the system prompt and nothing is ever read
    back from the cache."""
    client = FakeMessages()
    classifier = anthropic_classifier(renderer, client)
    classifier.classify(payload)
    classifier.classify(payload)

    first, second = (call["system"][0]["text"] for call in client.calls)
    assert first == second
    assert client.calls[0]["messages"] != client.calls[1]["messages"]


def test_anthropic_sends_no_sampling_or_thinking_parameters(renderer: PromptRenderer, payload: Any) -> None:
    """Current models answer 400 to either."""
    client = FakeMessages()
    anthropic_classifier(renderer, client).classify(payload)
    assert not {"temperature", "top_p", "top_k", "thinking"} & client.calls[0].keys()


def test_anthropic_passes_effort_only_when_configured(renderer: PromptRenderer, payload: Any) -> None:
    unset, low = FakeMessages(), FakeMessages()
    anthropic_classifier(renderer, unset).classify(payload)
    anthropic_classifier(renderer, low, effort="low").classify(payload)

    assert "effort" not in unset.calls[0]["output_config"]
    assert low.calls[0]["output_config"]["effort"] == "low"


def test_anthropic_counts_cached_tokens_as_input(renderer: PromptRenderer, payload: Any) -> None:
    """The API reports them apart from `input_tokens`. Left out, a run that hit
    the cache would look like it read almost nothing."""
    client = FakeMessages(cache_read=900, cache_written=50)
    usage = anthropic_classifier(renderer, client).classify(payload).usage

    assert usage.input_tokens == 100 + 900 + 50
    assert usage.cached_input_tokens == 900


def test_an_anthropic_refusal_is_about_the_thread(renderer: PromptRenderer, payload: Any) -> None:
    """HTTP 200, but the model declined this content: the same fact a 400 states."""
    client = FakeMessages(content=None, stop_reason="refusal")
    with pytest.raises(DeclinedByModelError) as caught:
        anthropic_classifier(renderer, client).classify(payload)
    assert caught.value.status == "refusal"
    assert caught.value.usage.input_tokens == 100


@pytest.mark.parametrize("stop_reason", ["max_tokens", "schema_enforcement_failed", "pause_turn"])
def test_an_anthropic_answer_that_did_not_finish_is_not_parsed(
    renderer: PromptRenderer, payload: Any, stop_reason: str
) -> None:
    """Cut-short output can still be valid JSON. Only `end_turn` is an answer."""
    client = FakeMessages(content=ANSWER, stop_reason=stop_reason)
    with pytest.raises(UnusableResponseError) as caught:
        anthropic_classifier(renderer, client).classify(payload)
    assert caught.value.status == stop_reason
    assert caught.value.usage.output_tokens == 30


def test_an_anthropic_reply_with_no_text_is_unusable(renderer: PromptRenderer, payload: Any) -> None:
    with pytest.raises(UnusableResponseError):
        anthropic_classifier(renderer, FakeMessages(content=None)).classify(payload)


def test_anthropic_output_still_goes_through_the_shared_parser(renderer: PromptRenderer, payload: Any) -> None:
    """A schema on the request is a request. The enum is checked here regardless."""
    client = FakeMessages(content='{"priority": "P0", "reason": "", "confidence": 1, "signals": []}')
    with pytest.raises(UnusableResponseError):
        anthropic_classifier(renderer, client).classify(payload)


def anthropic_status_error(status: int, message: str = "") -> AnthropicStatusError:
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://api.example.invalid/v1/messages"))
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}} if message else None
    return AnthropicStatusError(f"HTTP {status}", response=response, body=body)


@pytest.mark.parametrize(
    "message",
    [
        "You have reached your specified API usage limits. You will regain access on 2027-01-01 at 00:00 UTC.",
        "You have reached your specified workspace API usage limits. You will regain access on 2027-01-01.",
        "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade.",
    ],
)
def test_an_account_spend_limit_is_not_about_the_thread(renderer: PromptRenderer, payload: Any, message: str) -> None:
    """It is a 400 like a bad request, and it is the account's. Recorded against
    the threads it happened to land on, it would get them skipped after the
    limit was lifted."""
    client = FakeMessages(error=anthropic_status_error(400, message))
    with pytest.raises(ClassificationError) as caught:
        anthropic_classifier(renderer, client).classify(payload)
    assert type(caught.value) is ClassificationError
    assert caught.value.status == 400


def test_any_other_400_message_is_still_about_the_thread(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeMessages(error=anthropic_status_error(400, "prompt is too long: 250000 tokens > 200000 maximum"))
    with pytest.raises(RejectedByProviderError):
        anthropic_classifier(renderer, client).classify(payload)


@pytest.mark.parametrize("status", [400, 413, 422])
def test_a_refused_anthropic_request_is_named_as_such(renderer: PromptRenderer, payload: Any, status: int) -> None:
    client = FakeMessages(error=anthropic_status_error(status))
    with pytest.raises(RejectedByProviderError) as caught:
        anthropic_classifier(renderer, client).classify(payload)
    assert caught.value.status == status


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 529])
def test_other_anthropic_statuses_say_nothing_about_the_thread(
    renderer: PromptRenderer, payload: Any, status: int
) -> None:
    client = FakeMessages(error=anthropic_status_error(status))
    with pytest.raises(ClassificationError) as caught:
        anthropic_classifier(renderer, client).classify(payload)
    assert type(caught.value) is ClassificationError


def test_an_anthropic_connection_failure_costs_one_thread(renderer: PromptRenderer, payload: Any) -> None:
    request = httpx2.Request("POST", "https://api.example.invalid/v1/messages")
    client = FakeMessages(error=AnthropicConnectionError(request=request))
    with pytest.raises(ClassificationError) as caught:
        anthropic_classifier(renderer, client).classify(payload)
    assert type(caught.value) is ClassificationError


# --------------------------------------------------------------------------
# Local
# --------------------------------------------------------------------------


def test_local_falls_back_when_the_server_rejects_the_schema(renderer: PromptRenderer, payload: Any) -> None:
    """Schema support varies across local servers; a thread should not be lost
    because one of them has not implemented it."""
    client = FakeChatCompletions(error=api_error("unknown response_format"))
    result = LocalClassifier(
        model="m", renderer=renderer, base_url="http://localhost:1234/v1", client=cast(Any, client)
    ).classify(payload)

    assert result.classification.priority is Priority.P1
    assert result.backend == "local"
    assert client.calls[0]["response_format"]["type"] == "json_schema"
    assert client.calls[1]["response_format"] == {"type": "json_object"}


def test_local_asks_for_the_schema_first(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeChatCompletions()
    LocalClassifier(
        model="m", renderer=renderer, base_url="http://localhost:1234/v1", client=cast(Any, client)
    ).classify(payload)
    assert len(client.calls) == 1


# --------------------------------------------------------------------------
# Bedrock
# --------------------------------------------------------------------------


def test_bedrock_reads_the_answer_out_of_a_tool_call(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeBedrock(tool_response({"priority": "P1", "reason": "urgent", "confidence": 0.8}))
    result = BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)

    assert result.classification.priority is Priority.P1
    assert result.backend == "bedrock"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (200, 40)


def test_bedrock_forces_the_tool_when_it_can(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeBedrock(tool_response({"priority": "P2"}))
    BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert client.calls[0]["toolConfig"]["toolChoice"] == {"tool": {"name": TOOL_NAME}}


def test_bedrock_degrades_when_forcing_a_tool_is_unsupported(renderer: PromptRenderer, payload: Any) -> None:
    """Some models reject a forced toolChoice outright. Ask, do not insist."""
    rejection = Exception("ValidationException: toolChoice is not supported for this model")
    client = FakeBedrock(rejection, tool_response({"priority": "P3"}))
    classifier = BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client))

    result = classifier.classify(payload)
    assert result.classification.priority is Priority.P3
    assert client.calls[1]["toolConfig"]["toolChoice"] == {"auto": {}}


def test_bedrock_remembers_that_forcing_is_unsupported(renderer: PromptRenderer, payload: Any) -> None:
    """Otherwise every one of 1500 threads pays for a doomed first attempt."""
    rejection = Exception("ValidationException: toolChoice is not supported for this model")
    client = FakeBedrock(rejection, tool_response({"priority": "P3"}), tool_response({"priority": "P2"}))
    classifier = BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client))

    classifier.classify(payload)
    classifier.classify(payload)
    assert len(client.calls) == 3  # not four
    assert client.calls[2]["toolConfig"]["toolChoice"] == {"auto": {}}


def test_a_failed_bedrock_retry_is_a_classification_error(renderer: PromptRenderer, payload: Any) -> None:
    """The degraded retry is a request like any other. Its failure used to
    escape as a raw ClientError and take the run with it."""
    rejection = Exception("ValidationException: toolChoice is not supported for this model")
    client = FakeBedrock(rejection, Exception("ThrottlingException: slow down"))
    classifier = BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client))

    with pytest.raises(ClassificationError, match="ThrottlingException"):
        classifier.classify(payload)
    assert len(client.calls) == 2


def test_bedrock_falls_back_to_reading_plain_text(renderer: PromptRenderer, payload: Any) -> None:
    """A model that answers in prose instead of calling the tool still counts."""
    client = FakeBedrock(text_response(ANSWER))
    result = BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert result.classification.priority is Priority.P1


def test_bedrock_validates_tool_arguments_like_any_other_output(renderer: PromptRenderer, payload: Any) -> None:
    """A schema on the request is a request, not a guarantee."""
    client = FakeBedrock(tool_response({"priority": "URGENT"}))
    with pytest.raises(ClassificationError, match="valid priority"):
        BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)


def test_bedrock_reports_an_empty_reply(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeBedrock({"output": {"message": {"content": []}}, "usage": {}})
    with pytest.raises(ClassificationError, match="neither a tool call nor any text"):
        BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)


def test_a_non_toolchoice_error_is_not_retried(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeBedrock(Exception("AccessDeniedException: not authorised"))
    with pytest.raises(ClassificationError, match="bedrock request failed"):
        BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert len(client.calls) == 1


# --------------------------------------------------------------------------
# What a failure says about the thread
# --------------------------------------------------------------------------


def status_error(status: int) -> APIStatusError:
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://api.example.invalid/v1/responses"))
    return APIStatusError(f"HTTP {status}", response=response, body=None)


@pytest.mark.parametrize("status", [400, 413, 422])
def test_a_refused_request_is_named_as_such(renderer: PromptRenderer, payload: Any, status: int) -> None:
    client = FakeResponses(error=status_error(status))
    with pytest.raises(RejectedByProviderError):
        OpenAIClassifier(model="gpt-test", renderer=renderer, client=cast(Any, client)).classify(payload)


@pytest.mark.parametrize("status", [401, 403, 404, 408, 429, 500, 503])
def test_other_statuses_say_nothing_about_the_thread(renderer: PromptRenderer, payload: Any, status: int) -> None:
    """Credentials, an unknown model, throttling, an outage: never remembered
    against a thread, so never a reason to skip one."""
    client = FakeResponses(error=status_error(status))
    with pytest.raises(ClassificationError) as caught:
        OpenAIClassifier(model="gpt-test", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert type(caught.value) is ClassificationError


def test_an_unparseable_answer_is_named_as_such(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeResponses(content="I think this one is urgent.")
    with pytest.raises(UnusableResponseError):
        OpenAIClassifier(model="gpt-test", renderer=renderer, client=cast(Any, client)).classify(payload)


def test_a_refusal_carries_its_status(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeResponses(error=status_error(400))
    with pytest.raises(RejectedByProviderError) as caught:
        OpenAIClassifier(model="gpt-test", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert caught.value.status == 400


def test_an_unusable_answer_carries_what_it_cost(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeResponses(content="I think this one is urgent.")
    with pytest.raises(UnusableResponseError) as caught:
        OpenAIClassifier(model="gpt-test", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert caught.value.usage is not None
    assert caught.value.usage.input_tokens == 120


def test_an_unusable_bedrock_answer_carries_what_it_cost(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeBedrock(text_response("no idea"))
    with pytest.raises(UnusableResponseError) as caught:
        BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert caught.value.usage is not None
    assert caught.value.usage.input_tokens == 200


def test_a_bedrock_validation_error_is_a_refusal(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeBedrock(Exception("ValidationException: Input is too long for requested model."))
    with pytest.raises(RejectedByProviderError):
        BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)


def test_bedrock_throttling_says_nothing_about_the_thread(renderer: PromptRenderer, payload: Any) -> None:
    client = FakeBedrock(Exception("ThrottlingException: Rate exceeded"))
    with pytest.raises(ClassificationError) as caught:
        BedrockClassifier(model="any.model", renderer=renderer, client=cast(Any, client)).classify(payload)
    assert type(caught.value) is ClassificationError


# --------------------------------------------------------------------------
# Factory
# --------------------------------------------------------------------------


def settings_for(tmp_path: Path, llm: str) -> Any:
    path = tmp_path / "config.yml"
    path.write_text(f'labels: {{p1: "a", p2: "b", p3: "c"}}\nllm: {{{llm}}}\n', encoding="utf-8")
    return load_settings(path)


def test_every_backend_satisfies_the_protocol(renderer: PromptRenderer) -> None:
    assert isinstance(OpenAIClassifier(model="m", renderer=renderer, client=cast(Any, FakeResponses())), Classifier)
    assert isinstance(BedrockClassifier(model="m", renderer=renderer, client=cast(Any, FakeBedrock())), Classifier)
    assert isinstance(anthropic_classifier(renderer, FakeMessages()), Classifier)


def test_the_factory_builds_the_anthropic_backend(
    tmp_path: Path, renderer: PromptRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    settings = settings_for(tmp_path, "backend: anthropic, model: claude-test, reasoning_effort: low")
    classifier = build_classifier(settings, renderer)

    assert isinstance(classifier, AnthropicClassifier)
    assert (classifier.backend, classifier.model) == ("anthropic", "claude-test")


def test_the_anthropic_backend_needs_no_model_or_effort_in_the_config(tmp_path: Path) -> None:
    llm = settings_for(tmp_path, "backend: anthropic").llm
    assert (llm.model, llm.reasoning_effort) == ("claude-haiku-5-5", "medium")


def test_what_the_config_does_say_is_kept(tmp_path: Path) -> None:
    llm = settings_for(tmp_path, "backend: anthropic, model: claude-opus-5-6, reasoning_effort: low").llm
    assert (llm.model, llm.reasoning_effort) == ("claude-opus-5-6", "low")


def test_the_anthropic_defaults_follow_a_backend_set_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On ECS the backend arrives as a variable, on top of a delivered config."""
    monkeypatch.setenv("EPC__LLM__BACKEND", "anthropic")
    llm = settings_for(tmp_path, "concurrency: 3").llm
    assert (llm.backend, llm.model, llm.reasoning_effort) == ("anthropic", "claude-haiku-5-5", "medium")


def test_other_backends_get_no_model_they_did_not_ask_for(tmp_path: Path) -> None:
    llm = settings_for(tmp_path, "backend: openai").llm
    assert (llm.model, llm.reasoning_effort) == (None, None)


def test_the_configured_request_settings_reach_the_api(
    tmp_path: Path, renderer: PromptRenderer, payload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the factory, which is where a setting gets dropped on the way."""
    built: list[FakeMessages] = []

    class FakeAnthropic(FakeMessages):
        api_key = "not-a-real-key"
        auth_token = None
        credentials = None

        def __init__(self, **_options: Any) -> None:
            super().__init__()
            built.append(self)

    monkeypatch.setattr("epc.classify.anthropic_backend.Anthropic", FakeAnthropic)
    settings = settings_for(tmp_path, "backend: anthropic, max_output_tokens: 777")

    build_classifier(settings, renderer).classify(payload)

    (call,) = built[0].calls
    assert call["model"] == "claude-haiku-5-5"
    assert call["max_tokens"] == 777
    assert call["output_config"]["effort"] == "medium"


@pytest.fixture
def no_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No key in the environment, and no profile of the developer's to find."""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "no-anthropic-config"))
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.mark.parametrize("backend", ["anthropic", "openai"])
@pytest.mark.usefixtures("no_credentials")
def test_a_missing_api_key_is_a_startup_error(tmp_path: Path, renderer: PromptRenderer, backend: str) -> None:
    """The Anthropic SDK builds a client without one and fails on the first
    request, per thread, with an error that names nothing. The OpenAI SDK
    raises at once, but not something the CLI reports in a sentence."""
    settings = settings_for(tmp_path, f"backend: {backend}, model: m")
    with pytest.raises(ConfigError, match=f"{backend} backend .*credential"):
        build_classifier(settings, renderer)


@pytest.mark.usefixtures("no_credentials")
def test_a_profile_that_does_not_exist_is_a_startup_error(
    tmp_path: Path, renderer: PromptRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_PROFILE", "no-such-profile")
    with pytest.raises(ConfigError, match="anthropic backend"):
        build_classifier(settings_for(tmp_path, "backend: anthropic, model: m"), renderer)


@pytest.mark.parametrize("effort", ["none", "minimal"])
def test_anthropic_refuses_an_effort_it_does_not_have(tmp_path: Path, effort: str) -> None:
    """Caught by config validation, not by a 400 on every thread."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="does not exist on the anthropic backend"):
        settings_for(tmp_path, f"backend: anthropic, model: m, reasoning_effort: {effort}")


def test_the_factory_requires_a_model(tmp_path: Path, renderer: PromptRenderer) -> None:
    with pytest.raises(ConfigError, match=r"llm\.model is required"):
        build_classifier(settings_for(tmp_path, "backend: openai"), renderer)


def test_the_local_backend_requires_a_base_url(tmp_path: Path) -> None:
    """Caught by config validation, before any command runs."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="base_url"):
        settings_for(tmp_path, "backend: local, model: m")
