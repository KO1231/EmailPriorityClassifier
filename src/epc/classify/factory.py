"""Selecting a classifier backend.

Imports are deferred on purpose. Each backend pulls in a different dependency —
the OpenAI SDK, the Anthropic SDK, boto3 — and the dependency split in `pyproject.toml` exists so
that the apply worker can install none of them. Importing them all eagerly would
make the choice meaningless and the deployment fat.
"""

from epc.classify.base import Classifier
from epc.classify.prompt import PromptRenderer
from epc.errors import ConfigError
from epc.settings import Settings


def build_classifier(settings: Settings, renderer: PromptRenderer) -> Classifier:
    """Construct the classifier named by `settings.llm.backend`."""
    llm = settings.llm
    if not llm.model:
        raise ConfigError(
            f"llm.model is required for the {llm.backend!r} backend. Set it in the config file or pass EPC__LLM__MODEL."
        )

    match llm.backend:
        case "openai":
            from openai import OpenAIError

            from epc.classify.openai_backend import OpenAIClassifier

            try:
                return OpenAIClassifier(
                    model=llm.model,
                    renderer=renderer,
                    reasoning_effort=llm.reasoning_effort,
                    verbosity=llm.verbosity,
                    max_output_tokens=llm.max_output_tokens,
                )
            except OpenAIError as exc:
                # The SDK refuses to build a client without a key. Left to
                # escape, that is a traceback where a sentence would do.
                raise ConfigError(
                    "the openai backend has no credential: set OPENAI_API_KEY "
                    "(in .env, or the secret the deployment injects)"
                ) from exc

        case "anthropic":
            from epc.classify.anthropic_backend import AnthropicClassifier

            return AnthropicClassifier(
                model=llm.model,
                renderer=renderer,
                effort=llm.reasoning_effort,
                max_output_tokens=llm.max_output_tokens,
            )

        case "local":
            from epc.classify.openai_backend import LocalClassifier

            # Validated by LlmSettings, restated so the type checker agrees.
            if not llm.base_url:  # pragma: no cover - unreachable via settings
                raise ConfigError("llm.base_url is required when llm.backend is 'local'")
            return LocalClassifier(
                model=llm.model,
                renderer=renderer,
                base_url=llm.base_url,
                reasoning_effort=llm.reasoning_effort,
                verbosity=llm.verbosity,
                max_output_tokens=llm.max_output_tokens,
            )

        case "bedrock":
            try:
                from epc.classify.bedrock_backend import BedrockClassifier
            except ImportError as exc:
                raise ConfigError("the bedrock backend needs boto3; install the 'aws' extra") from exc

            return BedrockClassifier(model=llm.model, renderer=renderer, region=llm.region)
