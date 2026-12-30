"""The Claude API, through Anthropic's own SDK.

Bedrock already reaches Claude, so this is not about the models. It is about
the account: someone with an Anthropic API key and no AWS estate should not
need one to use them. And unlike Converse, which has to stay provider-neutral,
this surface can use what the Claude API offers directly:

* **Structured outputs.** The reply is constrained to the schema by
  `output_config.format`, not requested through a tool the model may decline to
  call. The shared parser still decides what is acceptable — a schema on the
  request is a request, and the enum is the boundary either way.
* **Prompt caching.** The system prompt is the same bytes for every thread in a
  run, so it carries a cache breakpoint and is billed at a fraction of the
  input rate from the second request on. The thread itself sits after the
  breakpoint and is never written to the cache.

Sampling parameters and a thinking configuration are deliberately not sent.
Current models reject the former and decide the latter themselves; effort is
the control, and it is passed through when configured.
"""

from typing import Any, cast

from anthropic import Anthropic, AnthropicError, APIStatusError
from anthropic.types import Message, OutputConfigParam, TextBlockParam

from epc.classify.base import ClassificationResult, Usage, parse_classification
from epc.classify.budget import ThreadPayload
from epc.classify.prompt import PromptRenderer, response_json_schema
from epc.errors import (
    ClassificationError,
    ConfigError,
    DeclinedByModelError,
    RejectedByProviderError,
    UnusableResponseError,
)

DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_RETRIES = 5
DEFAULT_MAX_OUTPUT_TOKENS = 2048

# What `output_config.effort` accepts. OpenAI's scale has two more steps at the
# bottom; `LlmSettings` refuses those for this backend at startup.
EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})

# Statuses that describe the request rather than the service. Everything else —
# 401/403 credentials, 404 an unknown model, 429/5xx/529 transient — says
# nothing about the thread and must not be remembered against it.
_REJECTED_STATUSES = frozenset({400, 413, 422})

# The exception to the above. A spend limit the account's owner configured is
# answered with a 400 `invalid_request_error`, like a bad request, and is about
# the account. Its only distinguishing mark is how the message starts: "You have
# reached your specified API usage limits" (or "…workspace API usage limits").
# Recorded against threads, hitting the limit half way through a run would get
# the mail behind it skipped after the limit was lifted.
#
# A prepaid balance that has run out is the same kind of answer: "Your credit
# balance is too low to access the Anthropic API". The documentation lists 402
# for billing, which needs no help here. The message is matched as well, in
# case it arrives as a 400 the way the spend limit does: matching it costs
# nothing if it never does.
_ACCOUNT_LIMIT_MARKERS = ("you have reached your specified", "credit balance is too low")


class AnthropicClassifier:
    """Classify through the Claude Messages API."""

    backend_name = "anthropic"

    def __init__(
        self,
        *,
        model: str,
        renderer: PromptRenderer,
        client: Anthropic | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        effort: str | None = None,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    ) -> None:
        # Retries live on the client: the SDK already backs off on 429, 5xx
        # and 529.
        self._client = client if client is not None else _client_with_credentials(timeout, max_retries)
        self._model = model
        self._renderer = renderer
        self._effort = effort
        self._max_output_tokens = max_output_tokens

    @property
    def backend(self) -> str:
        return self.backend_name

    @property
    def model(self) -> str:
        return self._model

    def _output_config(self) -> OutputConfigParam:
        config: dict[str, Any] = {"format": {"type": "json_schema", "schema": response_json_schema()}}
        # Left out rather than defaulted: a model that predates the parameter
        # should not be handed it at all.
        if self._effort is not None:
            config["effort"] = self._effort
        return cast("OutputConfigParam", config)

    def classify(self, payload: ThreadPayload) -> ClassificationResult:
        rendered = self._renderer.render(payload)
        # The breakpoint goes on the system prompt explicitly. Top-level
        # automatic caching would mark the last block instead — the thread,
        # which is different every time, so every request would pay the cache
        # write premium for an entry nothing ever reads.
        system = TextBlockParam(type="text", text=rendered.system, cache_control={"type": "ephemeral"})
        try:
            response = self._client.messages.create(
                model=self._model,
                max_tokens=self._max_output_tokens,
                system=[system],
                messages=[{"role": "user", "content": rendered.user}],
                output_config=self._output_config(),
            )
        except APIStatusError as exc:
            about_the_thread = exc.status_code in _REJECTED_STATUSES and not _is_account_limit(exc)
            kind = RejectedByProviderError if about_the_thread else ClassificationError
            raise kind(f"{self.backend} request failed: {exc}", status=exc.status_code) from exc
        except AnthropicError as exc:
            # No response at all: a timeout, a dropped connection.
            raise ClassificationError(f"{self.backend} request failed: {exc}") from exc

        usage = _usage_of(response)
        try:
            classification = parse_classification(_answer_text(response))
        except ClassificationError as exc:
            # The answer was unusable, but it was an answer, and it was billed.
            exc.usage = usage
            raise

        return ClassificationResult(
            thread_id=payload.thread_id,
            classification=classification,
            usage=usage,
            backend=self.backend,
            model=self._model,
            prompt_version=rendered.prompt_version,
        )


def _client_with_credentials(timeout: float, max_retries: int) -> Anthropic:
    """A client, or a configuration error saying there is no credential.

    The SDK does not object to a missing credential until the first request,
    and then with a `TypeError` per thread that names nothing. Found here, it
    is one line at startup, before any mail has been fetched.
    """
    try:
        client = Anthropic(timeout=timeout, max_retries=max_retries)
    except AnthropicError as exc:
        # A profile named in the environment that does not exist, say.
        raise ConfigError(f"the anthropic backend could not load its credentials: {exc}") from exc
    if client.api_key is None and client.auth_token is None and client.credentials is None:
        raise ConfigError(
            "the anthropic backend has no credential: set ANTHROPIC_API_KEY "
            "(in .env, or the secret the deployment injects)"
        )
    return client


def _answer_text(response: Message) -> str:
    """The JSON the model answered with, or the reason there is none.

    Only `end_turn` carries an answer. Anything else arrives as HTTP 200 with
    content that may be empty or cut short, so the stop reason is read first.
    """
    stop_reason = response.stop_reason
    if stop_reason == "refusal":
        # The model declined this thread's content. That is about the thread,
        # and — arriving as an answer — it cannot be anything else.
        raise DeclinedByModelError("the model declined to classify this thread", status="refusal")
    if stop_reason != "end_turn":
        # `max_tokens`, or output that never matched the schema. The stop reason
        # is an enum, so it is safe to put in a message.
        raise UnusableResponseError(f"the model stopped without an answer: {stop_reason}", status=stop_reason)

    # The answer is the last text block; anything before it is not the answer.
    for block in reversed(response.content):
        if block.type == "text":
            return block.text
    raise UnusableResponseError("the model returned no text")


def _is_account_limit(exc: APIStatusError) -> bool:
    """Whether a 4xx reports the account's own limit or balance, not a bad request."""
    message = ""
    if isinstance(exc.body, dict):
        error = exc.body.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
    text = (message or str(exc)).lower()
    return any(marker in text for marker in _ACCOUNT_LIMIT_MARKERS)


def _usage_of(response: Message) -> Usage:
    """Token counts in this package's terms.

    The API reports cached tokens apart from `input_tokens`; here
    `input_tokens` is everything the model read, with the part served from the
    cache also given separately, so totals compare across backends.
    """
    usage = response.usage
    read = int(usage.cache_read_input_tokens or 0)
    written = int(usage.cache_creation_input_tokens or 0)
    return Usage(
        input_tokens=int(usage.input_tokens) + read + written,
        # Thinking is billed as output and already counted here.
        output_tokens=int(usage.output_tokens),
        cached_input_tokens=read,
    )
