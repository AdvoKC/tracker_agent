"""SubmissionClient — the ONLY code that writes to admin.promisetracker.ng (PRD §8d, P12).

Contract: docs/integrations/promisetracker-submissions.md. An approved update is PUBLISHED
live on promisetracker.ng (owner decision 2026-11-27; no Promise Tracker editor step) and can
be unpublished again. Each client carries ONE coordinator's backend-issued bearer token. The
token is never logged, never put in an exception message, and never sent across a redirect
(redirects are not followed).

Politeness as PRD §5.3: one request at a time, >= min_interval apart (``Pacer``, shareable
across clients), identifying User-Agent, bounded retries with backoff, Retry-After honoured.
A POST is retried only because it always carries an ``Idempotency-Key`` (the article id), so a
retry can never publish twice. DELETE (unpublish) is idempotent by definition.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from promise_monitor.api.client import _retry_after
from promise_monitor.api.models import Envelope
from promise_monitor.config import ApiConfig, SubmissionsConfig
from promise_monitor.logging_setup import get_logger

log = get_logger(__name__)

RemoteState = Literal["published", "unpublished"]
UnpublishedBy = Literal["token", "editor"]
UPDATE_ID = r"^[A-Za-z0-9_-]{1,64}$"  # an id from the backend; used as ONE URL path segment
MAX_RESPONSE_BYTES = 256 * 1024  # every answer in the contract is tiny
Rating = Literal["kept", "broken", "stalled", "in_the_works", "compromised", "not_yet_rated"]


class SubmissionError(RuntimeError):
    """A submission request failed. ``status`` is the HTTP status (None = no response)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TokenRejectedError(SubmissionError):
    """401: the token is unknown, expired or revoked."""


class ScopeDeniedError(SubmissionError):
    """403: the token is valid but doesn't cover this meter."""


class SubmissionUnavailableError(SubmissionError):
    """Retries exhausted (5xx, timeouts, connection errors, 429)."""


class RatingMovedError(SubmissionError):
    """409 ``rating_moved``: the promise's rating is no longer ``previous_status``."""

    def __init__(self, current: str | None) -> None:
        super().__init__("the promise's rating on Promise Tracker changed", status=409)
        self.current = current


# --------------------------------------------------------------------------- payloads


class _In(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class TokenInfo(_In):
    token_id: str = Field(min_length=1, max_length=128)
    holder_name: str | None = None
    email: str | None = Field(default=None, max_length=320)  # the Promise Tracker account's
    meter_ids: list[str]
    scopes: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None


class PublishReceipt(_In):
    update_id: str = Field(pattern=UPDATE_ID)
    state: RemoteState  # "unpublished" = this key's update was taken down; never republished
    public_url: str | None = Field(default=None, max_length=500)
    published_at: datetime | None = None
    promise_status: Rating | None = None  # the promise's public rating after publishing


class UpdateStatus(_In):
    update_id: str = Field(pattern=UPDATE_ID)
    state: RemoteState
    unpublished_by: UnpublishedBy | None = None
    note: str | None = None
    status: Rating | None = None  # the rating this update records (an editor may change it)
    promise_status: Rating | None = None  # the promise's public rating now
    edited_at: datetime | None = None  # last edit by a Promise Tracker editor, if any


class SourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    title: str | None = None
    publisher: str | None = None
    published_date: str | None = None


class SubmissionPayload(BaseModel):
    """What we publish. ``status`` is the rating the update records; it differs from
    ``previous_status`` only when a coordinator re-rated the promise (scope ``updates:rate``).
    The backend refuses (409 ``rating_moved``) if the live rating isn't ``previous_status``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    meter_id: str
    promise_id: str
    update_type: Literal["update"] = "update"
    headline: str
    body_markdown: str
    body_html: str
    status: Rating
    previous_status: Rating
    rating_source_url: str | None = None
    sources: list[SourceRef]
    external_ref: str
    approved_at: str


# --------------------------------------------------------------------------- transport


class Pacer:
    """At most one request per ``interval`` seconds, shared by every client that holds it."""

    def __init__(
        self,
        interval: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.interval = interval
        self.sleep = sleep
        self.clock = clock
        self._last: float | None = None

    def wait(self) -> None:
        if self._last is not None:
            gap = self.interval - (self.clock() - self._last)
            if gap > 0:
                self.sleep(gap)
        self._last = self.clock()


class SubmissionClient:
    def __init__(
        self,
        cfg: SubmissionsConfig,
        api_cfg: ApiConfig,
        token: str,
        *,
        contact: str | None = None,
        transport: httpx.BaseTransport | None = None,
        pacer: Pacer | None = None,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._api = api_cfg
        self._pacer = pacer or Pacer(api_cfg.min_interval_seconds)
        self._jitter = jitter
        ua = api_cfg.user_agent + (f" (+contact: {contact})" if contact else "")
        self._http = httpx.Client(
            base_url=str(cfg.base_url).rstrip("/") + "/",
            headers={
                "User-Agent": ua,
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
            timeout=cfg.timeout_seconds,
            transport=transport,
            follow_redirects=False,  # never hand the token to another host
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SubmissionClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------ endpoints

    def whoami(self) -> TokenInfo:
        return _parse(TokenInfo, self._request("GET", "whoami"))

    def publish(self, payload: SubmissionPayload, *, idempotency_key: str) -> PublishReceipt:
        """Publish an update live on the promise. Same key + same payload = same update."""
        data = self._request(
            "POST",
            "",
            json=payload.model_dump(mode="json"),
            headers={"Idempotency-Key": idempotency_key},
        )
        return _parse(PublishReceipt, data)

    def get(self, update_id: str) -> UpdateStatus:
        return _parse(UpdateStatus, self._request("GET", _segment(update_id)))

    def unpublish(self, update_id: str) -> UpdateStatus:
        """Take one of this token's updates down again (idempotent)."""
        return _parse(UpdateStatus, self._request("DELETE", _segment(update_id)))

    # ------------------------------------------------------------------ plumbing

    def _backoff(self, attempt: int) -> float:
        return float(self._api.backoff_base_seconds * (2**attempt) + self._jitter())

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        attempts = self._api.max_retries + 1
        for attempt in range(attempts):
            self._pacer.wait()
            last = attempt + 1 >= attempts
            try:
                resp = self._send(method, path, json=json, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if last:
                    raise SubmissionUnavailableError(type(exc).__name__) from None
                self._retry(method, path, type(exc).__name__, self._backoff(attempt))
                continue
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                # a request we couldn't even build (bad header value, bad URL): never retried
                raise SubmissionError(f"request failed: {type(exc).__name__}") from None
            if resp.status_code == 429:
                ra = _retry_after(resp)
                delay = self._backoff(attempt) if ra is None else ra
                if last or delay > self._api.max_retry_after_seconds:
                    raise SubmissionUnavailableError("rate limited", status=429)
                self._retry(method, path, "429", delay)
                continue
            if resp.status_code >= 500:
                if last:
                    raise SubmissionUnavailableError(
                        f"HTTP {resp.status_code}", status=resp.status_code
                    )
                self._retry(method, path, str(resp.status_code), self._backoff(attempt))
                continue
            return _unwrap(resp)
        raise AssertionError("unreachable")  # pragma: no cover

    def _send(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None,
        headers: dict[str, str] | None,
    ) -> httpx.Response:
        """One request, reading at most MAX_RESPONSE_BYTES within an overall deadline."""
        deadline = time.monotonic() + 2 * float(self._http.timeout.read or 20.0)
        with self._http.stream(method, path, json=json, headers=headers) as resp:
            body = bytearray()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise SubmissionError("Promise Tracker's answer was too large")
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("response too slow", request=resp.request)
            return httpx.Response(
                resp.status_code, headers=resp.headers, content=bytes(body), request=resp.request
            )

    def _retry(self, method: str, path: str, why: str, delay: float) -> None:
        log.warning("submission_retry", method=method, path=path or "/", why=why, delay=delay)
        self._pacer.sleep(delay)


def _segment(update_id: str) -> str:
    """An id we got from the backend, used as ONE path segment: letters, digits, - and _
    only (no traversal, query, scheme-like ``x:`` prefix or control characters)."""
    if not re.fullmatch(UPDATE_ID, update_id or ""):
        raise SubmissionError("invalid update id")
    return update_id


def _unwrap(resp: httpx.Response) -> Any:
    status = resp.status_code
    try:
        env = Envelope.model_validate(resp.json())
    except (ValueError, ValidationError):
        env = None
    message = ((env.message if env else "") or f"HTTP {status}")[:200]
    if status == 401:
        raise TokenRejectedError(
            "Promise Tracker rejected the token (expired, revoked or wrong)", status=401
        )
    if status == 403:
        raise ScopeDeniedError("this token doesn't cover the article's meter", status=403)
    if status == 404:
        raise SubmissionError(
            "Promise Tracker doesn't know this update (or it isn't yours)", status=404
        )
    if status == 409:
        data = env.data if env is not None and isinstance(env.data, dict) else {}
        if data.get("code") == "rating_moved":
            cur = data.get("current_status")
            raise RatingMovedError(str(cur) if cur else None)
        raise SubmissionError(
            "Promise Tracker already holds a different version of this update", status=409
        )
    if status == 422 and env is not None and isinstance(env.data, dict):
        errs = env.data.get("errors") or []
        errs = errs if isinstance(errs, list) else []
        detail = "; ".join(
            f"{str(e.get('field'))[:40]}: {str(e.get('message'))[:120]}"
            for e in errs[:5]
            if isinstance(e, dict)
        )[:300]
        raise SubmissionError(
            f"Promise Tracker refused the update: {detail or message}", status=422
        )
    if status not in (200, 201):
        raise SubmissionError(f"Promise Tracker said: {message[:200]}", status=status)
    if env is None or not env.success:
        raise SubmissionError(f"unexpected response: {message[:200]}", status=status)
    return env.data


def _parse[M: BaseModel](model: type[M], data: Any) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise SubmissionError(
            f"unexpected {model.__name__} shape: {exc.error_count()} error(s)"
        ) from None
