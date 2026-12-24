"""Tests for CognitoSrpAuth."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, cast

import aiohttp
import pytest

from aioratio import auth as auth_mod
from aioratio.auth import CognitoSrpAuth, TokenBundle
from aioratio.exceptions import (
    RatioApiError,
    RatioAuthError,
    RatioError,
    RatioRateLimitError,
)
from aioratio.token_store import TokenStore


class FakeStore(TokenStore):
    """In-memory token store sufficient for tests."""

    def __init__(self, bundle: TokenBundle | None = None) -> None:
        self.bundle: TokenBundle | None = bundle
        self.saves: list[TokenBundle] = []

    async def load(self) -> TokenBundle | None:
        return self.bundle

    async def save(self, bundle: TokenBundle) -> None:
        self.bundle = bundle
        self.saves.append(bundle)

    async def clear(self) -> None:
        self.bundle = None


class FakeCognito:
    """Records POST bodies and replays canned responses by target."""

    def __init__(self) -> None:
        # mapping target -> list of responses (consumed in order)
        self.queues: dict[str, list[dict[str, Any] | Exception]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def queue(self, target: str, response: dict[str, Any] | Exception) -> None:
        self.queues.setdefault(target, []).append(response)

    async def __call__(self, target: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((target, body))
        q = self.queues.get(target)
        if not q:
            raise AssertionError(f"unexpected Cognito call: {target}")
        resp = q.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def respond_calls(self) -> list[dict[str, Any]]:
        return [b for t, b in self.calls if t == "RespondToAuthChallenge"]

    def initiate_calls(self) -> list[dict[str, Any]]:
        return [b for t, b in self.calls if t == "InitiateAuth"]


def _auth_result(
    *,
    access: str = "ACCESS",
    refresh: str | None = "REFRESH",
    id_token: str = "ID",
    expires_in: int = 3600,
    new_device: tuple[str, str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "AccessToken": access,
        "IdToken": id_token,
        "ExpiresIn": expires_in,
        "TokenType": "Bearer",
    }
    if refresh is not None:
        out["RefreshToken"] = refresh
    if new_device is not None:
        out["NewDeviceMetadata"] = {
            "DeviceKey": new_device[0],
            "DeviceGroupKey": new_device[1],
        }
    return out


def make_auth(store: FakeStore, fake: FakeCognito | None = None) -> CognitoSrpAuth:
    obj = CognitoSrpAuth(
        email="user@example.com",
        password="hunter2",
        token_store=store,
        session=None,
    )
    if fake is not None:
        obj._cognito_call = cast(Any, fake)
    return obj


# ---------------------------------------------------------------------------


async def test_first_login_full_flow() -> None:
    fake = FakeCognito()
    fake.queue(
        "InitiateAuth",
        {
            "ChallengeName": "PASSWORD_VERIFIER",
            "ChallengeParameters": {
                "USERNAME": "internal-user-id",
                "USER_ID_FOR_SRP": "internal-user-id",
                "SRP_B": "ab" * 192,  # 384 bytes hex
                "SALT": "deadbeef",
                "SECRET_BLOCK": "c2VjcmV0YmxvY2s=",  # base64 ok
            },
        },
    )
    fake.queue(
        "RespondToAuthChallenge",
        {
            "AuthenticationResult": _auth_result(
                new_device=("dev-key-123", "eu-west-1_pool"),
            )
        },
    )
    fake.queue("ConfirmDevice", {"UserConfirmationNecessary": False})
    fake.queue("UpdateDeviceStatus", {})

    store = FakeStore()
    auth = make_auth(store, fake)
    bundle = await auth.login()

    assert bundle.access_token == "ACCESS"
    assert bundle.refresh_token == "REFRESH"
    assert bundle.device_key == "dev-key-123"
    assert bundle.device_group_key == "eu-west-1_pool"
    assert bundle.device_password  # set
    assert store.bundle is bundle

    confirm = next(b for t, b in fake.calls if t == "ConfirmDevice")
    assert confirm["DeviceSecretVerifierConfig"]["PasswordVerifier"]
    assert confirm["DeviceSecretVerifierConfig"]["Salt"]
    update = next(b for t, b in fake.calls if t == "UpdateDeviceStatus")
    assert update["DeviceRememberedStatus"] == "remembered"


async def test_second_login_device_srp_path() -> None:
    fake = FakeCognito()
    # 1: InitiateAuth -> PASSWORD_VERIFIER
    fake.queue(
        "InitiateAuth",
        {
            "ChallengeName": "PASSWORD_VERIFIER",
            "ChallengeParameters": {
                "USERNAME": "internal-user",
                "USER_ID_FOR_SRP": "internal-user",
                "SRP_B": "cd" * 192,
                "SALT": "feedface",
                "SECRET_BLOCK": "c2I=",
            },
        },
    )
    # 2: RespondToAuthChallenge PASSWORD_VERIFIER -> DEVICE_SRP_AUTH
    fake.queue(
        "RespondToAuthChallenge",
        {
            "ChallengeName": "DEVICE_SRP_AUTH",
            "ChallengeParameters": {"USERNAME": "internal-user"},
        },
    )
    # 3: RespondToAuthChallenge DEVICE_SRP_AUTH -> DEVICE_PASSWORD_VERIFIER
    fake.queue(
        "RespondToAuthChallenge",
        {
            "ChallengeName": "DEVICE_PASSWORD_VERIFIER",
            "ChallengeParameters": {
                "USERNAME": "internal-user",
                "SRP_B": "ef" * 192,
                "SALT": "cafebabe",
                "SECRET_BLOCK": "c2I=",
            },
        },
    )
    # 4: RespondToAuthChallenge DEVICE_PASSWORD_VERIFIER -> tokens
    fake.queue(
        "RespondToAuthChallenge",
        {"AuthenticationResult": _auth_result(refresh=None)},
    )

    existing = TokenBundle(
        access_token="OLD",
        id_token="OLDID",
        refresh_token="OLDREFRESH",
        expires_at=time.time() - 100,
        token_type="Bearer",
        device_key="DK",
        device_group_key="DGK",
        device_password="DPW",
    )
    store = FakeStore(existing)
    auth = make_auth(store, fake)

    bundle = await auth.login()

    # device_* preserved
    assert bundle.device_key == "DK"
    assert bundle.device_group_key == "DGK"
    assert bundle.device_password == "DPW"
    # refresh fell back to existing
    assert bundle.refresh_token == "OLDREFRESH"

    responds = fake.respond_calls()
    assert len(responds) == 3
    # Initiate had DEVICE_KEY
    init = fake.initiate_calls()[0]
    assert init["AuthParameters"]["DEVICE_KEY"] == "DK"
    # PASSWORD_VERIFIER response includes DEVICE_KEY
    assert responds[0]["ChallengeName"] == "PASSWORD_VERIFIER"
    assert responds[0]["ChallengeResponses"]["DEVICE_KEY"] == "DK"
    # DEVICE_SRP_AUTH response has SRP_A and DEVICE_KEY
    assert responds[1]["ChallengeName"] == "DEVICE_SRP_AUTH"
    assert "SRP_A" in responds[1]["ChallengeResponses"]
    assert responds[1]["ChallengeResponses"]["DEVICE_KEY"] == "DK"
    # DEVICE_PASSWORD_VERIFIER response has signature
    assert responds[2]["ChallengeName"] == "DEVICE_PASSWORD_VERIFIER"
    assert responds[2]["ChallengeResponses"]["PASSWORD_CLAIM_SIGNATURE"]


async def test_refresh_token_rotation_persisted() -> None:
    fake = FakeCognito()
    fake.queue(
        "InitiateAuth",
        {"AuthenticationResult": _auth_result(refresh="NEWREFRESH", access="A2")},
    )
    bundle = TokenBundle(
        access_token="OLD",
        id_token="ID",
        refresh_token="OLDREFRESH",
        expires_at=time.time() + 1000,
        token_type="Bearer",
        device_key="DK",
        device_group_key="DGK",
        device_password="DPW",
    )
    store = FakeStore(bundle)
    auth = make_auth(store, fake)

    new = await auth.refresh(bundle)
    assert new.refresh_token == "NEWREFRESH"
    assert new.access_token == "A2"
    assert store.bundle is not None
    assert store.bundle.refresh_token == "NEWREFRESH"
    init = fake.initiate_calls()[0]
    assert init["AuthFlow"] == "REFRESH_TOKEN_AUTH"
    assert init["AuthParameters"]["DEVICE_KEY"] == "DK"
    assert init["AuthParameters"]["REFRESH_TOKEN"] == "OLDREFRESH"


async def test_refresh_token_no_rotation_keeps_old() -> None:
    fake = FakeCognito()
    fake.queue(
        "InitiateAuth",
        {"AuthenticationResult": _auth_result(refresh=None, access="A3")},
    )
    bundle = TokenBundle(
        access_token="OLD",
        id_token="ID",
        refresh_token="KEEPME",
        expires_at=time.time() + 1000,
        token_type="Bearer",
    )
    store = FakeStore(bundle)
    auth = make_auth(store, fake)
    new = await auth.refresh(bundle)
    assert new.refresh_token == "KEEPME"


async def test_refresh_failure_falls_back_to_login() -> None:
    fake = FakeCognito()
    # Refresh fails
    fake.queue(
        "InitiateAuth",
        RatioAuthError("NotAuthorizedException: Refresh Token has expired"),
    )
    # Then full login proceeds
    fake.queue(
        "InitiateAuth",
        {
            "ChallengeName": "PASSWORD_VERIFIER",
            "ChallengeParameters": {
                "USERNAME": "u",
                "USER_ID_FOR_SRP": "u",
                "SRP_B": "12" * 192,
                "SALT": "ab",
                "SECRET_BLOCK": "c2I=",
            },
        },
    )
    fake.queue(
        "RespondToAuthChallenge",
        {"AuthenticationResult": _auth_result(access="POST_LOGIN")},
    )

    bundle = TokenBundle(
        access_token="OLD",
        id_token="ID",
        refresh_token="EXPIRED",
        expires_at=time.time() - 100,
        token_type="Bearer",
    )
    store = FakeStore(bundle)
    auth = make_auth(store, fake)

    token = await auth.get_access_token()
    assert token == "POST_LOGIN"


async def test_unsupported_challenge_raises_clean() -> None:
    fake = FakeCognito()
    fake.queue(
        "InitiateAuth",
        {"ChallengeName": "SMS_MFA", "ChallengeParameters": {}},
    )
    store = FakeStore()
    auth = make_auth(store, fake)
    with pytest.raises(RatioAuthError) as ei:
        await auth.login()
    assert "unsupported challenge" in str(ei.value)
    assert "SMS_MFA" in str(ei.value)


async def test_concurrent_refresh_serialised() -> None:
    fake = FakeCognito()
    # Only one InitiateAuth response queued; if more than one is made, we'll fail.
    fake.queue(
        "InitiateAuth",
        {"AuthenticationResult": _auth_result(refresh="NEW", access="ONLYONE")},
    )
    bundle = TokenBundle(
        access_token="OLD",
        id_token="ID",
        refresh_token="R",
        expires_at=time.time() - 100,
        token_type="Bearer",
        device_key="DK",
        device_group_key="DGK",
        device_password="DPW",
    )
    store = FakeStore(bundle)
    auth = make_auth(store, fake)

    results = await asyncio.gather(*[auth.get_access_token() for _ in range(5)])
    assert results == ["ONLYONE"] * 5
    initiate_calls = [t for t, _ in fake.calls if t == "InitiateAuth"]
    assert len(initiate_calls) == 1


async def test_get_access_token_uses_cached_when_fresh() -> None:
    fake = FakeCognito()  # no responses queued -> any call would fail
    bundle = TokenBundle(
        access_token="FRESH",
        id_token="ID",
        refresh_token="R",
        expires_at=time.time() + 1000,
        token_type="Bearer",
    )
    store = FakeStore(bundle)
    auth = make_auth(store, fake)
    token = await auth.get_access_token()
    assert token == "FRESH"
    assert fake.calls == []


async def test_cognito_error_mapping_NotAuthorized_to_RatioAuthError() -> None:
    """The real _cognito_call must map a 400 NotAuthorizedException to RatioAuthError."""
    auth = CognitoSrpAuth(
        email="u",
        password="p",
        token_store=FakeStore(),
        session=None,
    )

    class FakeResp:
        status = 400

        async def text(self) -> str:
            return '{"__type":"NotAuthorizedException","message":"Incorrect username or password."}'

        async def __aenter__(self) -> FakeResp:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

    class FakeSession:
        def post(self, url: str, headers: Any = None, json: Any = None, **kwargs: Any) -> FakeResp:
            return FakeResp()

    auth._session = cast(aiohttp.ClientSession, FakeSession())
    with pytest.raises(RatioAuthError) as ei:
        await auth._cognito_call("InitiateAuth", {})
    assert "NotAuthorizedException" in str(ei.value)


async def test_signature_inputs_use_user_id_for_srp_not_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    real_compute_signature = auth_mod._srp.compute_signature

    def spy(
        hkdf_key: bytes,
        pool_name: str,
        user_id_for_srp: str,
        secret_block_b64: str,
        timestamp: str,
    ) -> str:
        captured["pool_name"] = pool_name
        captured["user_id_for_srp"] = user_id_for_srp
        return real_compute_signature(
            hkdf_key, pool_name, user_id_for_srp, secret_block_b64, timestamp
        )

    monkeypatch.setattr(auth_mod._srp, "compute_signature", spy)

    fake = FakeCognito()
    fake.queue(
        "InitiateAuth",
        {
            "ChallengeName": "PASSWORD_VERIFIER",
            "ChallengeParameters": {
                "USERNAME": "internal-id",
                "USER_ID_FOR_SRP": "DIFFERENT-FROM-EMAIL",
                "SRP_B": "13" * 192,
                "SALT": "ab",
                "SECRET_BLOCK": "c2I=",
            },
        },
    )
    fake.queue(
        "RespondToAuthChallenge",
        {"AuthenticationResult": _auth_result()},
    )
    store = FakeStore()
    auth = make_auth(store, fake)
    await auth.login()

    assert captured["user_id_for_srp"] == "DIFFERENT-FROM-EMAIL"
    assert captured["user_id_for_srp"] != "user@example.com"


async def test_timeout_propagation() -> None:
    store = FakeStore()
    auth = CognitoSrpAuth(
        email="u@test.com",
        password="pw",
        token_store=store,
        session=None,
        timeout=15.0,
    )
    assert auth._timeout == 15.0


async def test_timeout_default() -> None:
    store = FakeStore()
    auth = CognitoSrpAuth(
        email="u@test.com",
        password="pw",
        token_store=store,
        session=None,
    )
    assert auth._timeout == 30.0


async def test_invalidate_access_token() -> None:
    bundle = TokenBundle(
        access_token="TOK",
        id_token="ID",
        refresh_token="REF",
        expires_at=time.time() + 9999,
        token_type="Bearer",
    )
    store = FakeStore(bundle)
    auth = CognitoSrpAuth(
        email="u@test.com",
        password="pw",
        token_store=store,
        session=None,
    )
    await auth.invalidate_access_token()
    reloaded = await store.load()
    assert reloaded is not None
    assert reloaded.expires_at == 0.0


async def test_invalidate_access_token_no_bundle() -> None:
    """invalidate_access_token on empty store is a no-op."""
    store = FakeStore()
    auth = CognitoSrpAuth(
        email="u@test.com",
        password="pw",
        token_store=store,
        session=None,
    )
    await auth.invalidate_access_token()  # should not raise
    assert await store.load() is None


# ---------------------------------------------------------------------------
# HTTP-level tests: everything below runs the real _cognito_call.
# ---------------------------------------------------------------------------

_PASSWORD_VERIFIER: dict[str, Any] = {
    "ChallengeName": "PASSWORD_VERIFIER",
    "ChallengeParameters": {
        "USERNAME": "u",
        "USER_ID_FOR_SRP": "u",
        "SRP_B": "12" * 192,
        "SALT": "ab",
        "SECRET_BLOCK": "c2I=",
    },
}
_DEVICE_SRP_AUTH: dict[str, Any] = {
    "ChallengeName": "DEVICE_SRP_AUTH",
    "ChallengeParameters": {"USERNAME": "u"},
}
_DEVICE_PASSWORD_VERIFIER: dict[str, Any] = {
    "ChallengeName": "DEVICE_PASSWORD_VERIFIER",
    "ChallengeParameters": {
        "USERNAME": "u",
        "SRP_B": "34" * 192,
        "SALT": "cd",
        "SECRET_BLOCK": "c2I=",
    },
}


def _aws_error(err_type: str, message: str = "msg", status: int = 400) -> tuple[int, str]:
    return status, json.dumps({"__type": err_type, "message": message})


_DEVICE_GONE = _aws_error("ResourceNotFoundException", "Device does not exist.")
_BAD_PASSWORD = _aws_error("NotAuthorizedException", "Incorrect username or password.")
_REFRESH_REJECTED = _aws_error("NotAuthorizedException", "Invalid Refresh Token")


class _ScriptedResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _ScriptedResponse:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


_dumps = json.dumps  # ``json`` is a parameter name in post()


class ScriptedSession:
    """Replays HTTP responses in order and records each request.

    A script entry is a dict (sent as a 200 JSON body), a ``(status, text)``
    pair, or an exception to raise.
    """

    def __init__(self, *script: dict[str, Any] | tuple[int, str] | BaseException) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, *, headers: Any, json: Any, timeout: Any) -> _ScriptedResponse:
        self.calls.append((headers["X-Amz-Target"].rsplit(".", 1)[-1], json))
        assert self.script, f"unexpected Cognito call: {self.steps[-1]}"
        entry = self.script.pop(0)
        if isinstance(entry, BaseException):
            raise entry
        if isinstance(entry, dict):
            entry = (200, _dumps(entry))
        return _ScriptedResponse(*entry)

    @property
    def steps(self) -> list[str]:
        """Auth flow, challenge name or API target of every call, in order."""
        return [b.get("AuthFlow") or b.get("ChallengeName") or t for t, b in self.calls]


def _http_auth(store: FakeStore, session: ScriptedSession) -> CognitoSrpAuth:
    auth = make_auth(store)
    auth._session = cast(Any, session)
    return auth


def _device_bundle(**overrides: Any) -> TokenBundle:
    """An expired bundle for a remembered device."""
    values: dict[str, Any] = {
        "access_token": "OLD",
        "id_token": "OLDID",
        "refresh_token": "OLDREFRESH",
        "expires_at": time.time() - 100,
        "device_key": "DK",
        "device_group_key": "DGK",
        "device_password": "DPW",
    }
    return TokenBundle(**{**values, **overrides})


_FRESH_LOGIN: list[dict[str, Any] | tuple[int, str] | BaseException] = [
    _PASSWORD_VERIFIER,
    {"AuthenticationResult": _auth_result(access="FRESH", new_device=("DK2", "DGK2"))},
    {},
    {},
]
_FRESH_LOGIN_STEPS = [
    "USER_SRP_AUTH",
    "PASSWORD_VERIFIER",
    "ConfirmDevice",
    "UpdateDeviceStatus",
]

# (responses up to and including the rejection, steps they answer)
_STALE_DEVICE_CASES = [
    pytest.param([_DEVICE_GONE], ["USER_SRP_AUTH"], id="gone-at-initiate"),
    pytest.param(
        [_PASSWORD_VERIFIER, _DEVICE_GONE],
        ["USER_SRP_AUTH", "PASSWORD_VERIFIER"],
        id="gone-at-password-verifier",
    ),
    pytest.param(
        [_PASSWORD_VERIFIER, _DEVICE_SRP_AUTH, _DEVICE_GONE],
        ["USER_SRP_AUTH", "PASSWORD_VERIFIER", "DEVICE_SRP_AUTH"],
        id="gone-at-device-srp",
    ),
    pytest.param(
        [_PASSWORD_VERIFIER, _DEVICE_SRP_AUTH, _BAD_PASSWORD],
        ["USER_SRP_AUTH", "PASSWORD_VERIFIER", "DEVICE_SRP_AUTH"],
        id="rejected-at-device-srp",
    ),
    pytest.param(
        [_PASSWORD_VERIFIER, _DEVICE_SRP_AUTH, _DEVICE_PASSWORD_VERIFIER, _BAD_PASSWORD],
        ["USER_SRP_AUTH", "PASSWORD_VERIFIER", "DEVICE_SRP_AUTH", "DEVICE_PASSWORD_VERIFIER"],
        id="rejected-at-device-password-verifier",
    ),
]


@pytest.mark.parametrize("entry_point", ["login", "get_access_token"])
@pytest.mark.parametrize(("rejection", "steps"), _STALE_DEVICE_CASES)
async def test_stale_device_restarts_login_without_device(
    rejection: list[Any], steps: list[str], entry_point: str
) -> None:
    store = FakeStore(_device_bundle())
    if entry_point == "login":
        session = ScriptedSession(*rejection, *_FRESH_LOGIN)
        await _http_auth(store, session).login()
        login_steps, login_calls = session.steps, session.calls
    else:
        session = ScriptedSession(_REFRESH_REJECTED, *rejection, *_FRESH_LOGIN)
        assert await _http_auth(store, session).get_access_token() == "FRESH"
        assert session.steps[0] == "REFRESH_TOKEN_AUTH"
        login_steps, login_calls = session.steps[1:], session.calls[1:]

    assert login_steps == steps + _FRESH_LOGIN_STEPS
    assert login_calls[0][1]["AuthParameters"]["DEVICE_KEY"] == "DK"
    _, retry_init = login_calls[len(steps)]
    _, retry_verifier = login_calls[len(steps) + 1]
    assert "DEVICE_KEY" not in retry_init["AuthParameters"]
    assert "DEVICE_KEY" not in retry_verifier["ChallengeResponses"]

    assert store.bundle is not None
    assert store.bundle.access_token == "FRESH"
    assert store.bundle.device_key == "DK2"
    assert store.bundle.device_group_key == "DGK2"
    assert store.bundle.device_password not in (None, "DPW")


async def test_device_challenge_with_incomplete_stored_device_restarts_login() -> None:
    store = FakeStore(_device_bundle(device_password=None))
    session = ScriptedSession(_PASSWORD_VERIFIER, _DEVICE_SRP_AUTH, *_FRESH_LOGIN)
    bundle = await _http_auth(store, session).login()
    assert bundle.device_key == "DK2"
    assert session.steps == ["USER_SRP_AUTH", "PASSWORD_VERIFIER", *_FRESH_LOGIN_STEPS]


async def test_bad_password_with_stored_device_is_not_retried() -> None:
    old = _device_bundle()
    store = FakeStore(old)
    session = ScriptedSession(_PASSWORD_VERIFIER, _BAD_PASSWORD)
    with pytest.raises(RatioAuthError, match="Incorrect username"):
        await _http_auth(store, session).login()
    assert session.steps == ["USER_SRP_AUTH", "PASSWORD_VERIFIER"]
    assert store.bundle is old
    assert store.saves == []


async def test_resource_not_found_without_stored_device_is_not_retried() -> None:
    session = ScriptedSession(
        _aws_error("ResourceNotFoundException", "User pool client does not exist.")
    )
    with pytest.raises(RatioAuthError, match="client does not exist"):
        await _http_auth(FakeStore(), session).login()
    assert session.steps == ["USER_SRP_AUTH"]


@pytest.mark.parametrize(
    "failure", [_aws_error("InternalErrorException", status=500), _aws_error("ThrottlingException")]
)
async def test_outage_during_device_stage_is_not_retried(failure: tuple[int, str]) -> None:
    session = ScriptedSession(_PASSWORD_VERIFIER, _DEVICE_SRP_AUTH, failure)
    with pytest.raises(RatioApiError):
        await _http_auth(FakeStore(_device_bundle()), session).login()
    assert session.steps == ["USER_SRP_AUTH", "PASSWORD_VERIFIER", "DEVICE_SRP_AUTH"]


@pytest.mark.parametrize(
    ("retry", "match"),
    [
        ([_DEVICE_GONE], "Device does not exist"),
        ([_PASSWORD_VERIFIER, _BAD_PASSWORD], "Incorrect username"),
        ([_PASSWORD_VERIFIER, _DEVICE_SRP_AUTH], "DEVICE_SRP_AUTH"),
    ],
)
async def test_failed_retry_raises_its_error_and_keeps_bundle(retry: list[Any], match: str) -> None:
    old = _device_bundle()
    store = FakeStore(old)
    session = ScriptedSession(_DEVICE_GONE, *retry)
    with pytest.raises(RatioAuthError, match=match):
        await _http_auth(store, session).login()
    assert session.script == []
    assert store.bundle is old
    assert store.saves == []
    assert old.device_key == "DK"


_NON_AUTH_CASES = [
    # 429 regardless of body
    pytest.param(429, "", RatioRateLimitError, id="429-empty"),
    pytest.param(429, "<html>slow down</html>", RatioRateLimitError, id="429-html"),
    pytest.param(429, "[]", RatioRateLimitError, id="429-array"),
    pytest.param(
        *_aws_error("NotAuthorizedException", status=429), RatioRateLimitError, id="429-auth-type"
    ),
    # throttling types
    *(
        pytest.param(*_aws_error(name), RatioRateLimitError, id=name)
        for name in (
            "TooManyRequestsException",
            "LimitExceededException",
            "TooManyFailedAttemptsException",
            "ThrottlingException",
            "com.amazonaws.cognito#TooManyRequestsException",
        )
    ),
    pytest.param(
        *_aws_error("NotAuthorizedException", "Password attempts exceeded"),
        RatioRateLimitError,
        id="password-attempts-exceeded",
    ),
    # >= 500 regardless of body or type
    pytest.param(503, "", RatioApiError, id="503-empty"),
    pytest.param(502, "<html>bad gateway</html>", RatioApiError, id="502-html"),
    pytest.param(500, "[]", RatioApiError, id="500-array"),
    pytest.param(
        *_aws_error("NotAuthorizedException", status=500), RatioApiError, id="500-auth-type"
    ),
    pytest.param(
        *_aws_error("TooManyRequestsException", status=503), RatioApiError, id="503-throttle-type"
    ),
    # not a JSON object
    pytest.param(200, "<html>portal</html>", RatioApiError, id="200-html"),
    pytest.param(403, "<html>blocked</html>", RatioApiError, id="403-html"),
    pytest.param(200, "[]", RatioApiError, id="200-array"),
    pytest.param(200, "null", RatioApiError, id="200-null"),
    pytest.param(400, '"text"', RatioApiError, id="400-string"),
    # 4xx without a usable type, and WAF
    pytest.param(400, "", RatioApiError, id="400-empty"),
    pytest.param(403, '{"message":"Forbidden"}', RatioApiError, id="403-untyped"),
    pytest.param(400, '{"__type":null}', RatioApiError, id="400-null-type"),
    pytest.param(
        *_aws_error("ForbiddenException", "Request not allowed due to WAF block."),
        RatioApiError,
        id="waf",
    ),
]


@pytest.mark.parametrize(("status", "text", "expected"), _NON_AUTH_CASES)
async def test_non_auth_failure_on_refresh_is_not_an_auth_error(
    status: int, text: str, expected: type[RatioApiError]
) -> None:
    """Outages and throttling keep their class and never fall back to a login."""
    old = _device_bundle()
    store = FakeStore(old)
    session = ScriptedSession((status, text))
    with pytest.raises(RatioError) as ei:
        await _http_auth(store, session).get_access_token()
    assert type(ei.value) is expected
    assert cast(RatioApiError, ei.value).status == status
    assert session.steps == ["REFRESH_TOKEN_AUTH"]
    assert store.bundle is old


@pytest.mark.parametrize(
    "err_type",
    [
        "NotAuthorizedException",
        "UserNotFoundException",
        "PasswordResetRequiredException",
        "UserNotConfirmedException",
        "InvalidParameterException",
        "ResourceNotFoundException",
        "SomeFutureException",
    ],
)
async def test_typed_4xx_is_auth_error_with_status(err_type: str) -> None:
    session = ScriptedSession(_aws_error(f"com.amazonaws#{err_type}", "why"))
    with pytest.raises(RatioAuthError) as ei:
        await _http_auth(FakeStore(), session)._cognito_call("InitiateAuth", {})
    assert str(ei.value) == f"{err_type}: why"
    assert ei.value.status == 400


async def test_undecodable_body_is_api_error() -> None:
    class Undecodable(_ScriptedResponse):
        async def text(self) -> str:
            return b"\xff".decode("utf-8")

    class Session(ScriptedSession):
        def post(self, *args: Any, **kwargs: Any) -> _ScriptedResponse:
            return Undecodable(502, "")

    with pytest.raises(RatioApiError) as ei:
        await _http_auth(FakeStore(), Session())._cognito_call("InitiateAuth", {})
    assert ei.value.status == 502


async def test_malformed_success_body_does_not_leak_tokens() -> None:
    session = ScriptedSession((200, '{"AuthenticationResult":{"AccessToken":"SECRET'))
    with pytest.raises(RatioApiError) as ei:
        await _http_auth(FakeStore(), session)._cognito_call("InitiateAuth", {})
    assert "SECRET" not in str(ei.value)
    assert ei.value.__cause__ is None
    assert ei.value.__context__ is None


async def test_non_json_error_body_is_truncated() -> None:
    session = ScriptedSession((503, "x" * 10_000))
    with pytest.raises(RatioApiError) as ei:
        await _http_auth(FakeStore(), session)._cognito_call("InitiateAuth", {})
    assert "xxx" in str(ei.value)
    assert len(str(ei.value)) < 300


_DEVICE_CALL_FAILURES = [
    _aws_error("InternalErrorException", status=500),
    _aws_error("NotAuthorizedException"),
    aiohttp.ClientConnectionError("reset"),
]


@pytest.mark.parametrize("failure", _DEVICE_CALL_FAILURES)
async def test_confirm_device_failure_keeps_tokens_without_device(failure: Any) -> None:
    store = FakeStore()
    session = ScriptedSession(*_FRESH_LOGIN[:2], failure)
    bundle = await _http_auth(store, session).login()
    assert store.bundle is bundle
    assert (bundle.access_token, bundle.refresh_token) == ("FRESH", "REFRESH")
    assert (bundle.device_key, bundle.device_group_key, bundle.device_password) == (None,) * 3
    assert session.steps == ["USER_SRP_AUTH", "PASSWORD_VERIFIER", "ConfirmDevice"]


@pytest.mark.parametrize("failure", _DEVICE_CALL_FAILURES)
async def test_update_device_status_failure_keeps_tokens_and_device(failure: Any) -> None:
    store = FakeStore()
    session = ScriptedSession(*_FRESH_LOGIN[:3], failure)
    bundle = await _http_auth(store, session).login()
    assert store.bundle is bundle
    assert bundle.access_token == "FRESH"
    assert (bundle.device_key, bundle.device_group_key) == ("DK2", "DGK2")
    assert bundle.device_password


@pytest.mark.parametrize("completed", [2, 3])
async def test_cancellation_during_device_registration_propagates(completed: int) -> None:
    session = ScriptedSession(*_FRESH_LOGIN[:completed], asyncio.CancelledError())
    store = FakeStore()
    with pytest.raises(asyncio.CancelledError):
        await _http_auth(store, session).login()
    assert store.bundle is None


async def test_invalidate_rejected_token_only_expires_that_token() -> None:
    store = FakeStore(_device_bundle(access_token="CURRENT", expires_at=time.time() + 1000))
    auth = make_auth(store)
    await auth.invalidate_access_token("SUPERSEDED")
    assert store.bundle is not None and not store.bundle.is_expired
    await auth.invalidate_access_token("CURRENT")
    assert store.bundle.is_expired
