"""Credential serialisation, loading, and the split between login and a run.

The browser flow itself is faked; what is tested is what happens around it.
"""

import json
from pathlib import Path
from typing import Any, ClassVar

import pytest
from google.oauth2.credentials import Credentials

from epc.errors import CredentialError
from epc.gmail.auth import (
    PASTE_REDIRECT_URI,
    SCOPES,
    LocalFileCredentialStore,
    authorise,
    code_from_redirect,
    deserialise,
    load_credentials,
    serialise,
)

# Values shaped like credentials, with nothing real in them.
FAKE = Credentials(
    token="ya29.short-lived-access-token",
    refresh_token="1//fake-refresh-token",
    token_uri="https://oauth2.googleapis.com/token",
    client_id="1234.apps.googleusercontent.com",
    client_secret="GOCSPX-fake",
    scopes=SCOPES,
)


def test_only_one_scope_is_requested() -> None:
    """`gmail.modify` subsumes readonly and labels; asking for all three widened
    the blast radius of a stolen token for nothing."""
    assert SCOPES == ["https://www.googleapis.com/auth/gmail.modify"]


def test_the_access_token_is_not_stored() -> None:
    """Storing it would mean a new secret version on every run, against a
    bounded version history."""
    stored = json.loads(serialise(FAKE))
    assert "token" not in stored
    assert stored["refresh_token"] == "1//fake-refresh-token"
    assert stored["client_id"] == "1234.apps.googleusercontent.com"


def test_credentials_round_trip() -> None:
    restored = deserialise(serialise(FAKE))
    assert restored.refresh_token == FAKE.refresh_token
    assert restored.client_id == FAKE.client_id


def test_malformed_json_is_a_credential_error() -> None:
    with pytest.raises(CredentialError, match="not valid JSON"):
        deserialise("{not json")


def test_json_without_credential_fields_is_a_credential_error() -> None:
    with pytest.raises(CredentialError, match="unusable"):
        deserialise('{"hello": "world"}')


def test_the_local_store_round_trips(tmp_path: Path) -> None:
    store = LocalFileCredentialStore(tmp_path / "nested" / "token.json")
    assert store.load() is None

    store.store(serialise(FAKE))
    assert deserialise(store.load() or "").refresh_token == FAKE.refresh_token


def test_the_stored_file_is_not_group_or_world_readable(tmp_path: Path) -> None:
    path = tmp_path / "token.json"
    LocalFileCredentialStore(path).store(serialise(FAKE))
    assert path.stat().st_mode & 0o077 == 0


# --------------------------------------------------------------------------
# A run loads; only login authorises
# --------------------------------------------------------------------------


class MemoryStore:
    def __init__(self, payload: str | None = None) -> None:
        self.payload = payload
        self.loads = 0

    def load(self) -> str | None:
        self.loads += 1
        return self.payload

    def store(self, payload: str) -> None:
        self.payload = payload


class FakeFlow:
    """Stands in for `InstalledAppFlow`, handing back whatever it was given."""

    last_kwargs: ClassVar[dict[str, Any]] = {}

    def __init__(self, granted: Credentials) -> None:
        self._granted = granted

    def run_local_server(self, **kwargs: Any) -> Credentials:
        FakeFlow.last_kwargs = kwargs
        return self._granted

    # The half used when the browser is on another machine.

    redirect_uri: str | None = None
    fetched_code: ClassVar[str | None] = None
    fetch_error: ClassVar[Exception | None] = None

    def authorization_url(self, **kwargs: Any) -> tuple[str, str]:
        # With where the flow had been told to send the browser by then.
        FakeFlow.last_kwargs = {**kwargs, "redirect_uri": self.redirect_uri}
        return "https://accounts.example.invalid/auth?state=the-state", "the-state"

    def fetch_token(self, *, code: str) -> None:
        if FakeFlow.fetch_error is not None:
            raise FakeFlow.fetch_error
        FakeFlow.fetched_code = code

    @property
    def credentials(self) -> Credentials:
        return self._granted


@pytest.fixture
def client_secrets(tmp_path: Path) -> Path:
    path = tmp_path / "client_secrets.json"
    path.write_text("{}", encoding="utf-8")
    return path


def grant(monkeypatch: pytest.MonkeyPatch, credentials: Credentials) -> None:
    monkeypatch.setattr(
        "epc.gmail.auth.InstalledAppFlow.from_client_secrets_file",
        lambda *_args, **_kwargs: FakeFlow(credentials),
    )


def refresh_raises(monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> None:
    def refresh(_self: Credentials, _request: Any) -> None:
        if error is not None:
            raise error

    monkeypatch.setattr(Credentials, "refresh", refresh)


@pytest.mark.parametrize(
    "stored",
    [
        "placeholder",  # what Terraform creates the SSM parameter with
        "{not json",
        '"a string"',
        '{"hello": "world"}',
        serialise(FAKE),  # well-formed, but its refresh token is dead
    ],
    ids=["placeholder", "truncated", "not-an-object", "wrong-fields", "expired"],
)
def test_login_replaces_whatever_is_stored_without_reading_it(
    stored: str, client_secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every broken-credential error says "run `epc login`". Login used to go
    through the same load-and-refresh path, and fail on the thing it was run to
    replace — leaving deleting the token by hand as the only way out."""
    refresh_raises(monkeypatch, RuntimeError("invalid_grant"))
    fresh = Credentials(
        token="ya29.new",
        refresh_token="1//new-refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="1234.apps.googleusercontent.com",
        client_secret="GOCSPX-fake",
        scopes=SCOPES,
    )
    grant(monkeypatch, fresh)
    store = MemoryStore(stored)

    authorise(store, client_secrets_file=client_secrets)

    assert store.loads == 0
    assert json.loads(store.payload or "")["refresh_token"] == "1//new-refresh-token"


def test_login_always_shows_the_consent_screen(client_secrets: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Google only issues a refresh token when consent is actually shown."""
    grant(monkeypatch, FAKE)
    authorise(MemoryStore(), client_secrets_file=client_secrets)
    assert FakeFlow.last_kwargs.get("prompt") == "consent"


def test_login_stores_nothing_without_a_refresh_token(client_secrets: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """That would look like success and fail on the first scheduled run."""
    grant(monkeypatch, Credentials(token="ya29.only-access", scopes=SCOPES))
    store = MemoryStore("previous")
    with pytest.raises(CredentialError, match="did not issue a refresh token"):
        authorise(store, client_secrets_file=client_secrets)
    assert store.payload == "previous"


# --------------------------------------------------------------------------
# Login with the browser on another machine
# --------------------------------------------------------------------------


def redirect(**params: str) -> str:
    return PASTE_REDIRECT_URI + "?" + "&".join(f"{key}={value}" for key, value in params.items())


@pytest.fixture(autouse=True)
def _reset_fake_flow() -> None:
    FakeFlow.fetched_code = None
    FakeFlow.fetch_error = None


def test_login_without_a_browser_stores_what_the_pasted_address_grants(
    client_secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The credential is issued on the machine that will use it. Nothing is
    authorised on a laptop and copied over."""
    grant(monkeypatch, FAKE)
    store = MemoryStore()
    shown: list[str] = []

    def paste(url: str) -> str:
        shown.append(url)
        return redirect(state="the-state", code="4/the-code", scope="x")

    authorise(store, client_secrets_file=client_secrets, paste_redirect=paste)

    assert shown == ["https://accounts.example.invalid/auth?state=the-state"]
    assert FakeFlow.fetched_code == "4/the-code"
    assert json.loads(store.payload or "")["refresh_token"] == FAKE.refresh_token
    # Same reason as in the browser flow: no consent screen, no refresh token.
    assert FakeFlow.last_kwargs.get("prompt") == "consent"
    # Without it Google has nowhere to send the browser, and refuses the request.
    assert FakeFlow.last_kwargs.get("redirect_uri") == PASTE_REDIRECT_URI


def test_login_without_a_browser_never_starts_a_local_server(
    client_secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant(monkeypatch, FAKE)

    def no_server(_self: FakeFlow, **_kwargs: Any) -> Credentials:
        raise AssertionError("there is no browser here to reach a local server")

    monkeypatch.setattr(FakeFlow, "run_local_server", no_server)
    authorise(
        MemoryStore(),
        client_secrets_file=client_secrets,
        paste_redirect=lambda _url: redirect(state="the-state", code="c"),
    )


def test_a_pasted_address_from_another_attempt_is_refused(
    client_secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant(monkeypatch, FAKE)
    store = MemoryStore("previous")
    with pytest.raises(CredentialError, match="different login attempt"):
        authorise(
            store,
            client_secrets_file=client_secrets,
            paste_redirect=lambda _url: redirect(state="someone-elses", code="c"),
        )
    assert FakeFlow.fetched_code is None
    assert store.payload == "previous"


@pytest.mark.parametrize(
    ("pasted", "message"),
    [
        ("", "no authorisation code"),
        ("4/just-the-code", "no authorisation code"),
        (PASTE_REDIRECT_URI, "no authorisation code"),
        (redirect(state="the-state", error="access_denied"), "not granted: access_denied"),
        (redirect(code="c"), "different login attempt"),
    ],
    ids=["nothing", "bare-code", "no-query", "cancelled", "no-state"],
)
def test_what_was_pasted_has_to_be_the_whole_redirect(pasted: str, message: str) -> None:
    with pytest.raises(CredentialError, match=message):
        code_from_redirect(pasted, expected_state="the-state")


@pytest.mark.parametrize(
    ("pasted", "message"),
    [
        ("http://[x/?code=a", "no authorisation code"),
        (PASTE_REDIRECT_URI + "?state=\u3042&code=c", "different login attempt"),
        (PASTE_REDIRECT_URI + "?state=the-state%E3%81%82&code=c", "different login attempt"),
    ],
    ids=["unclosed-bracket", "non-ascii-state", "encoded-non-ascii-state"],
)
def test_odd_pasted_text_is_an_error_message_not_a_traceback(pasted: str, message: str) -> None:
    """Whatever ends up on the clipboard ends up here."""
    with pytest.raises(CredentialError, match=message):
        code_from_redirect(pasted, expected_state="the-state")


def test_a_pasted_error_cannot_write_control_characters_to_the_terminal() -> None:
    """The reason is echoed back, and the address it came from may not be Google's."""
    pasted = redirect(state="the-state", error="%1b%5b31maccess_denied%07%0a")
    with pytest.raises(CredentialError) as caught:
        code_from_redirect(pasted, expected_state="the-state")
    assert str(caught.value) == "authorisation was not granted: 31maccess_denied"


def test_a_token_exchange_that_never_reached_google_does_not_blame_the_code(
    client_secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant(monkeypatch, FAKE)
    FakeFlow.fetch_error = ConnectionError("Name or service not known")
    with pytest.raises(CredentialError, match="ConnectionError") as caught:
        authorise(
            MemoryStore(),
            client_secrets_file=client_secrets,
            paste_redirect=lambda _url: redirect(state="the-state", code="c"),
        )
    assert "oauth2.googleapis.com" in str(caught.value)


def test_the_pasted_address_may_carry_whitespace() -> None:
    """Terminals add a newline; copying from an address bar adds worse."""
    pasted = "  " + redirect(state="the-state", code="4/abc") + "\n"
    assert code_from_redirect(pasted, expected_state="the-state") == "4/abc"


def test_a_code_google_rejects_is_a_credential_error_that_does_not_quote_it(
    client_secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant(monkeypatch, FAKE)
    FakeFlow.fetch_error = RuntimeError("invalid_grant for code 4/the-code")
    store = MemoryStore("previous")
    with pytest.raises(CredentialError) as caught:
        authorise(
            store,
            client_secrets_file=client_secrets,
            paste_redirect=lambda _url: redirect(state="the-state", code="4/the-code"),
        )
    assert "4/the-code" not in str(caught.value)
    assert "epc login --no-browser" in str(caught.value)
    assert store.payload == "previous"


def test_login_needs_the_client_secrets_file(tmp_path: Path) -> None:
    with pytest.raises(CredentialError, match="client secrets file not found"):
        authorise(MemoryStore(), client_secrets_file=tmp_path / "missing.json")


def test_a_run_never_authorises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody is at a scheduled task to click through a browser."""

    def no_browser(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a run must not start the consent flow")

    monkeypatch.setattr("epc.gmail.auth.InstalledAppFlow.from_client_secrets_file", no_browser)
    with pytest.raises(CredentialError, match="run `epc login`"):
        load_credentials(MemoryStore())


@pytest.mark.parametrize("stored", ["placeholder", '{"hello": "world"}'])
def test_an_unusable_stored_value_names_the_fix(stored: str) -> None:
    with pytest.raises(CredentialError, match="run `epc login`"):
        load_credentials(MemoryStore(stored))


def test_a_refresh_failure_names_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    refresh_raises(monkeypatch, RuntimeError("invalid_grant"))
    with pytest.raises(CredentialError, match=r"run `epc login`.*7 days"):
        load_credentials(MemoryStore(serialise(FAKE)))


def test_a_run_refreshes_what_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    refresh_raises(monkeypatch, None)
    credentials = load_credentials(MemoryStore(serialise(FAKE)))
    assert credentials.refresh_token == FAKE.refresh_token


# --------------------------------------------------------------------------
# Remote stores
# --------------------------------------------------------------------------


class NotFoundError(Exception):
    pass


class FakeSecretsManager:
    def __init__(self, secret: str | None = None) -> None:
        self.secret = secret
        self.calls: list[str] = []

    def get_secret_value(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("get")
        if self.secret is None:
            raise NotFoundError("An error occurred (ResourceNotFoundException) when calling GetSecretValue")
        return {"SecretString": self.secret}

    def put_secret_value(self, **kwargs: Any) -> None:
        self.calls.append("put")
        if self.secret is None:
            raise NotFoundError("An error occurred (ResourceNotFoundException) when calling PutSecretValue")
        self.secret = kwargs["SecretString"]

    def create_secret(self, **kwargs: Any) -> None:
        self.calls.append("create")
        self.secret = kwargs["SecretString"]


def test_secrets_manager_round_trips() -> None:
    from epc.gmail.auth import SecretsManagerCredentialStore

    client = FakeSecretsManager("{}")
    store = SecretsManagerCredentialStore("epc/gmail", client=client)
    store.store(serialise(FAKE))
    assert deserialise(store.load() or "").refresh_token == FAKE.refresh_token


def test_a_missing_secret_reads_as_nothing_stored() -> None:
    from epc.gmail.auth import SecretsManagerCredentialStore

    assert SecretsManagerCredentialStore("epc/gmail", client=FakeSecretsManager()).load() is None


def test_login_creates_the_secret_when_it_does_not_exist() -> None:
    from epc.gmail.auth import SecretsManagerCredentialStore

    client = FakeSecretsManager()
    SecretsManagerCredentialStore("epc/gmail", client=client).store(serialise(FAKE))
    assert client.calls == ["put", "create"]
    assert client.secret is not None


def test_any_other_secrets_manager_failure_is_a_credential_error() -> None:
    from epc.gmail.auth import SecretsManagerCredentialStore

    class Denied(FakeSecretsManager):
        def get_secret_value(self, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("AccessDeniedException")

    with pytest.raises(CredentialError, match="could not read epc/gmail"):
        SecretsManagerCredentialStore("epc/gmail", client=Denied()).load()


@pytest.mark.parametrize(
    ("backend", "expected"),
    [("ssm", "SsmCredentialStore"), ("secrets_manager", "SecretsManagerCredentialStore")],
)
def test_the_configured_backend_is_the_one_used(tmp_path: Path, backend: str, expected: str) -> None:
    """`secrets_manager` used to build the Parameter Store store."""
    from epc.backends import build_credential_store
    from epc.settings import load_settings

    path = tmp_path / "config.yml"
    path.write_text(
        'labels: {p1: "a", p2: "b", p3: "c"}\n'
        f"aws_region: ap-northeast-1\ncredentials: {{backend: {backend}, parameter_name: /epc/test/gmail}}\n",
        encoding="utf-8",
    )
    assert type(build_credential_store(load_settings(path))).__name__ == expected


@pytest.mark.parametrize(
    ("backend", "expected"),
    [(None, "SsmCredentialStore"), ("ssm", "SsmCredentialStore"), ("secrets_manager", "SecretsManagerCredentialStore")],
)
def test_the_apply_lambda_honours_the_backend_too(
    monkeypatch: pytest.MonkeyPatch, backend: str | None, expected: str
) -> None:
    from epc.aws import apply_handler

    monkeypatch.setenv("EPC__CREDENTIALS__PARAMETER_NAME", "/epc/test/gmail")
    monkeypatch.setenv("EPC__AWS_REGION", "ap-northeast-1")
    if backend is None:
        monkeypatch.delenv("EPC__CREDENTIALS__BACKEND", raising=False)
    else:
        monkeypatch.setenv("EPC__CREDENTIALS__BACKEND", backend)
    assert type(apply_handler.credential_store()).__name__ == expected
