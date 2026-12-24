"""Cognito SRP authentication driver.

Implements three flows against the Cognito Identity Provider service:

1. First-time login (``USER_SRP_AUTH`` -> ``ConfirmDevice`` ->
   ``UpdateDeviceStatus``).
2. Subsequent login with a remembered device (``USER_SRP_AUTH`` ->
   ``DEVICE_SRP_AUTH`` -> ``DEVICE_PASSWORD_VERIFIER``).
3. Refresh-token grant (``REFRESH_TOKEN_AUTH``) with rotation handling.

Token persistence is delegated to :class:`TokenStore`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from . import srp as _srp
from ._session import SessionLike
from .const import COGNITO_CLIENT_ID, COGNITO_REGION, COGNITO_USER_POOL_ID
from .exceptions import (
    RatioApiError,
    RatioAuthError,
    RatioConnectionError,
    RatioError,
    RatioRateLimitError,
)
from .token_store import TokenBundle, TokenStore

_LOGGER = logging.getLogger(__name__)

_DEVICE_NAME = "Home Assistant via aioratio"

_THROTTLING_ERRORS = frozenset(
    {
        "TooManyRequestsException",
        "LimitExceededException",
        "TooManyFailedAttemptsException",
        "ThrottlingException",
    }
)
_MAX_ERROR_BODY = 200


def _cognito_url(region: str) -> str:
    return f"https://cognito-idp.{region}.amazonaws.com/"


def _expires_at(expires_in: int | float) -> float:
    return time.time() + float(expires_in)


def _is_expired(bundle: TokenBundle) -> bool:
    return bundle.is_expired


class CognitoSrpAuth:
    """Cognito SRP authentication driver."""

    def __init__(
        self,
        *,
        email: str | None,
        password: str | None,
        token_store: TokenStore,
        session: SessionLike | None,
        client_id: str = COGNITO_CLIENT_ID,
        user_pool_id: str = COGNITO_USER_POOL_ID,
        region: str = COGNITO_REGION,
        timeout: float = 30.0,
    ) -> None:
        self._email = email
        self._password = password
        self._token_store = token_store
        self._session = session
        self._client_id = client_id
        self._user_pool_id = user_pool_id
        self._region = region
        self._timeout = timeout
        self._lock = asyncio.Lock()

    @property
    def pool_name(self) -> str:
        """The portion of the user-pool id after the underscore."""
        return self._user_pool_id.split("_", 1)[1]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    async def get_access_token(self) -> str:
        """Return a valid access token, refreshing or logging in as needed.

        - If no bundle is stored, performs a fresh ``USER_SRP_AUTH`` login.
        - If the stored bundle is expired and has a refresh token, attempts
          ``REFRESH_TOKEN_AUTH``; falls back to a fresh login on
          :class:`RatioAuthError`.
        - Concurrent callers are serialised via an internal lock.
        """
        async with self._lock:
            bundle = await self._token_store.load()
            if bundle is None:
                _LOGGER.debug("no token bundle stored; performing fresh login")
                bundle = await self._login_locked()
            elif _is_expired(bundle):
                if bundle.refresh_token:
                    _LOGGER.debug("access token expired; refreshing")
                    try:
                        bundle = await self._refresh_locked(bundle)
                    except RatioAuthError:
                        _LOGGER.debug("refresh failed; falling back to login")
                        bundle = await self._login_locked()
                else:
                    _LOGGER.debug("access token expired and no refresh token; login")
                    bundle = await self._login_locked()
            return bundle.access_token

    async def login(self) -> TokenBundle:
        """Force a fresh ``USER_SRP_AUTH`` login, ignoring stored tokens.

        Returns the freshly persisted :class:`TokenBundle`.
        """
        async with self._lock:
            return await self._login_locked()

    async def refresh(self, bundle: TokenBundle) -> TokenBundle:
        """Run ``REFRESH_TOKEN_AUTH`` for ``bundle`` and persist the result.

        Raises :class:`RatioAuthError` if the bundle has no refresh token
        or Cognito rejects the grant.
        """
        async with self._lock:
            return await self._refresh_locked(bundle)

    async def invalidate_access_token(self, rejected_token: str | None = None) -> None:
        """Force the next :meth:`get_access_token` call to refresh.

        Marks the persisted bundle as expired without otherwise mutating
        its contents. Cheap and safe to call from a 401 retry path.

        Pass the access token the server rejected to leave the bundle alone
        when another caller has already replaced that token; without it the
        stored token is always invalidated.
        """
        async with self._lock:
            bundle = await self._token_store.load()
            if bundle is not None and rejected_token in (None, bundle.access_token):
                bundle.expires_at = 0.0
                await self._token_store.save(bundle)

    # ------------------------------------------------------------------
    # Internals (assume lock held)
    # ------------------------------------------------------------------
    async def _login_locked(self) -> TokenBundle:
        if self._email is None or self._password is None:
            raise RatioAuthError("email and password required for login")
        _LOGGER.debug("starting USER_SRP_AUTH login")

        existing = await self._token_store.load()
        device_key = getattr(existing, "device_key", None) if existing else None
        device_group_key = getattr(existing, "device_group_key", None) if existing else None
        device_password = getattr(existing, "device_password", None) if existing else None

        try:
            resp, srp_username = await self._password_stage(device_key)
        except RatioAuthError as err:
            # Any other rejection is about the password: retrying would burn
            # a second attempt towards Cognito's lockout.
            if not device_key or err.code != "ResourceNotFoundException":
                raise
            _LOGGER.debug("stored device is unknown to Cognito; restarting login without it")
            device_key = None
            resp, srp_username = await self._password_stage(None)

        # If a remembered device exists, Cognito returns DEVICE_SRP_AUTH next.
        if device_key and resp.get("ChallengeName") == "DEVICE_SRP_AUTH":
            try:
                username = resp["ChallengeParameters"].get("USERNAME", srp_username)
                auth_result = await self._device_stage(
                    username, device_key, device_group_key, device_password
                )
            except RatioAuthError as err:
                # The password was already accepted, so the device is at fault.
                _LOGGER.debug("stored device rejected (%s); restarting login without it", err)
                resp, _ = await self._password_stage(None)
            else:
                bundle = self._build_bundle(
                    auth_result,
                    device_key=device_key,
                    device_group_key=device_group_key,
                    device_password=device_password,
                    fallback_refresh=existing.refresh_token if existing else None,
                )
                await self._token_store.save(bundle)
                return bundle

        # Otherwise expect AuthenticationResult and possibly NewDeviceMetadata.
        if "AuthenticationResult" not in resp:
            self._raise_unsupported(resp.get("ChallengeName"))
        auth_result = resp["AuthenticationResult"]
        new_dev = auth_result.get("NewDeviceMetadata") or {}
        new_device_key = new_dev.get("DeviceKey")
        new_device_group_key = new_dev.get("DeviceGroupKey")
        new_device_password: str | None = None
        if new_device_key and new_device_group_key:
            verifier = _srp.generate_device_verifier(new_device_group_key, new_device_key)
            new_device_password = verifier["password"]
            # The login itself has succeeded: a failure to register the device
            # must not cost the caller the tokens.
            try:
                await self._confirm_device(
                    access_token=auth_result["AccessToken"],
                    device_key=new_device_key,
                    password_verifier=verifier["verifier_b64"],
                    salt=verifier["salt_b64"],
                )
            except RatioError as err:
                _LOGGER.debug("ConfirmDevice failed; continuing without a device: %s", err)
                new_device_key = new_device_group_key = new_device_password = None
            else:
                try:
                    await self._update_device_status(
                        access_token=auth_result["AccessToken"],
                        device_key=new_device_key,
                    )
                except RatioError as err:
                    _LOGGER.debug("UpdateDeviceStatus failed; keeping the device: %s", err)

        bundle = self._build_bundle(
            auth_result,
            device_key=new_device_key,
            device_group_key=new_device_group_key,
            device_password=new_device_password,
        )
        await self._token_store.save(bundle)
        return bundle

    async def _password_stage(self, device_key: str | None) -> tuple[dict[str, Any], str]:
        """Run ``USER_SRP_AUTH`` up to the reply to ``PASSWORD_VERIFIER``.

        Returns that reply and the username Cognito wants echoed back.
        """
        assert self._email is not None and self._password is not None
        user_srp = _srp.UserSrp()
        srp_a = user_srp.start()

        auth_params: dict[str, str] = {
            "USERNAME": self._email,
            "SRP_A": srp_a,
        }
        if device_key:
            auth_params["DEVICE_KEY"] = device_key

        init = await self._initiate_auth("USER_SRP_AUTH", auth_params)
        challenge = init.get("ChallengeName")
        if challenge != "PASSWORD_VERIFIER":
            self._raise_unsupported(challenge)

        cp = init["ChallengeParameters"]
        srp_username = cp["USERNAME"]  # echo this verbatim
        user_id_for_srp = cp["USER_ID_FOR_SRP"]
        signature, ts = user_srp.process_challenge(
            cp["SRP_B"],
            cp["SALT"],
            cp["SECRET_BLOCK"],
            user_id_for_srp,
            self.pool_name,
            self._password,
        )
        responses = {
            "USERNAME": srp_username,
            "PASSWORD_CLAIM_SECRET_BLOCK": cp["SECRET_BLOCK"],
            "PASSWORD_CLAIM_SIGNATURE": signature,
            "TIMESTAMP": ts,
        }
        if device_key:
            responses["DEVICE_KEY"] = device_key
        return await self._respond_to_challenge("PASSWORD_VERIFIER", responses), srp_username

    async def _device_stage(
        self,
        username: str,
        device_key: str,
        device_group_key: str | None,
        device_password: str | None,
    ) -> dict[str, Any]:
        """Answer the ``DEVICE_SRP_AUTH`` challenge; return the auth result."""
        if not (device_group_key and device_password):
            raise RatioAuthError("DEVICE_SRP_AUTH challenge issued but no stored device")
        device_srp = _srp.DeviceSrp(device_group_key, device_key, device_password)
        device_a = device_srp.start()
        resp = await self._respond_to_challenge(
            "DEVICE_SRP_AUTH",
            {
                "USERNAME": username,
                "DEVICE_KEY": device_key,
                "SRP_A": device_a,
            },
        )
        if resp.get("ChallengeName") != "DEVICE_PASSWORD_VERIFIER":
            self._raise_unsupported(resp.get("ChallengeName"))
        cp = resp["ChallengeParameters"]
        signature, ts = device_srp.process_challenge(cp["SRP_B"], cp["SALT"], cp["SECRET_BLOCK"])
        resp = await self._respond_to_challenge(
            "DEVICE_PASSWORD_VERIFIER",
            {
                "USERNAME": cp.get("USERNAME", username),
                "PASSWORD_CLAIM_SECRET_BLOCK": cp["SECRET_BLOCK"],
                "PASSWORD_CLAIM_SIGNATURE": signature,
                "TIMESTAMP": ts,
                "DEVICE_KEY": device_key,
            },
        )
        return self._extract_auth_result(resp)

    async def _refresh_locked(self, bundle: TokenBundle) -> TokenBundle:
        if not bundle.refresh_token:
            raise RatioAuthError("no refresh token available")
        _LOGGER.debug("running REFRESH_TOKEN_AUTH")
        params: dict[str, str] = {"REFRESH_TOKEN": bundle.refresh_token}
        if bundle.device_key:
            params["DEVICE_KEY"] = bundle.device_key
        resp = await self._initiate_auth("REFRESH_TOKEN_AUTH", params)
        if "AuthenticationResult" not in resp:
            self._raise_unsupported(resp.get("ChallengeName"))
        auth_result = resp["AuthenticationResult"]
        new_bundle = self._build_bundle(
            auth_result,
            device_key=bundle.device_key,
            device_group_key=bundle.device_group_key,
            device_password=bundle.device_password,
            fallback_refresh=bundle.refresh_token,
        )
        await self._token_store.save(new_bundle)
        return new_bundle

    # ------------------------------------------------------------------
    # Cognito wire calls
    # ------------------------------------------------------------------
    async def _initiate_auth(
        self, auth_flow: str, auth_parameters: dict[str, str]
    ) -> dict[str, Any]:
        return await self._cognito_call(
            "InitiateAuth",
            {
                "AuthFlow": auth_flow,
                "ClientId": self._client_id,
                "AuthParameters": auth_parameters,
            },
        )

    async def _respond_to_challenge(
        self, challenge_name: str, responses: dict[str, str]
    ) -> dict[str, Any]:
        return await self._cognito_call(
            "RespondToAuthChallenge",
            {
                "ChallengeName": challenge_name,
                "ClientId": self._client_id,
                "ChallengeResponses": responses,
            },
        )

    async def _confirm_device(
        self,
        *,
        access_token: str,
        device_key: str,
        password_verifier: str,
        salt: str,
    ) -> None:
        await self._cognito_call(
            "ConfirmDevice",
            {
                "AccessToken": access_token,
                "DeviceKey": device_key,
                "DeviceName": _DEVICE_NAME,
                "DeviceSecretVerifierConfig": {
                    "PasswordVerifier": password_verifier,
                    "Salt": salt,
                },
            },
        )

    async def _update_device_status(self, *, access_token: str, device_key: str) -> None:
        await self._cognito_call(
            "UpdateDeviceStatus",
            {
                "AccessToken": access_token,
                "DeviceKey": device_key,
                "DeviceRememberedStatus": "remembered",
            },
        )

    async def _cognito_call(self, target: str, body: dict[str, Any]) -> dict[str, Any]:
        if self._session is None:
            raise RatioConnectionError("no aiohttp session configured")
        url = _cognito_url(self._region)
        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": f"AWSCognitoIdentityProviderService.{target}",
        }
        try:
            async with self._session.post(
                url,
                headers=headers,
                json=body,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as resp:
                status = resp.status
                try:
                    text = await resp.text()
                except UnicodeDecodeError:
                    text = "<undecodable body>"
        except aiohttp.ClientError as err:
            raise RatioConnectionError(str(err)) from err
        except TimeoutError as err:
            raise RatioConnectionError("request timed out") from err

        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = None

        if not isinstance(data, dict):
            # A malformed success body may hold tokens, so never quote it.
            detail = "malformed response body" if status < 400 else text[:_MAX_ERROR_BODY]
            message = f"Cognito {status}: {detail}"
            if status == 429:
                raise RatioRateLimitError(message, status=status)
            raise RatioApiError(message, status=status)
        if status >= 400 or "__type" in data:
            self._raise_cognito_error(data, status)
        return data

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _build_bundle(
        self,
        auth_result: dict[str, Any],
        *,
        device_key: str | None,
        device_group_key: str | None,
        device_password: str | None,
        fallback_refresh: str | None = None,
    ) -> TokenBundle:
        refresh = auth_result.get("RefreshToken") or fallback_refresh or ""
        return TokenBundle(
            access_token=auth_result["AccessToken"],
            id_token=auth_result.get("IdToken", ""),
            refresh_token=refresh,
            expires_at=_expires_at(auth_result.get("ExpiresIn", 3600)),
            token_type=auth_result.get("TokenType", "Bearer"),
            device_key=device_key,
            device_group_key=device_group_key,
            device_password=device_password,
        )

    @staticmethod
    def _extract_auth_result(resp: dict[str, Any]) -> dict[str, Any]:
        if "AuthenticationResult" not in resp:
            raise RatioAuthError(f"unexpected Cognito response: {resp.get('ChallengeName')!r}")
        return resp["AuthenticationResult"]

    @staticmethod
    def _raise_unsupported(name: str | None) -> None:
        raise RatioAuthError(f"unsupported challenge: {name}")

    @staticmethod
    def _raise_cognito_error(data: dict[str, Any], status: int) -> None:
        code = str(data.get("__type") or "").rsplit("#", 1)[-1]
        message = data.get("message") or data.get("Message") or code or "Cognito error"
        if status == 429:
            raise RatioRateLimitError(f"{code or 'Cognito 429'}: {message}", status=status)
        if status >= 500:
            raise RatioApiError(f"Cognito {status}: {message}", status=status)
        if code in _THROTTLING_ERRORS or (
            code == "NotAuthorizedException"
            and "password attempts exceeded" in str(message).lower()
        ):
            raise RatioRateLimitError(f"{code}: {message}", status=status)
        # ForbiddenException is AWS WAF blocking the request, not the user.
        if not code or code == "ForbiddenException":
            raise RatioApiError(f"Cognito {status}: {message}", status=status)
        raise RatioAuthError(f"{code}: {message}", status=status, code=code)


__all__ = ["CognitoSrpAuth", "TokenBundle"]
