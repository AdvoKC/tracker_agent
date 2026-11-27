"""SubmissionClient: the only code that writes to admin.promisetracker.ng (PRD §8d)."""

from __future__ import annotations

import uuid

import httpx
import pytest

from promise_monitor.api.submissions import (
    Pacer,
    RatingMovedError,
    ScopeDeniedError,
    SubmissionClient,
    SubmissionError,
    SubmissionPayload,
    TokenRejectedError,
)
from promise_monitor.config import AppConfig, load_app_config
from tests.conftest import REPO_ROOT
from tests.fake_submissions import FakeSubmissionBackend, FakeToken, with_submissions

METER = str(uuid.uuid4())
PROMISE = str(uuid.uuid4())
TOKEN = "ptsub_" + "a" * 40


@pytest.fixture
def cfg() -> AppConfig:
    return with_submissions(load_app_config(REPO_ROOT / "config"))


@pytest.fixture
def backend() -> FakeSubmissionBackend:
    b = FakeSubmissionBackend(promise_meters={PROMISE: METER})
    b.tokens[TOKEN] = FakeToken(meter_ids=[METER])
    return b


def client(
    cfg: AppConfig,
    backend: FakeSubmissionBackend,
    token: str = TOKEN,
    sleeps: list[float] | None = None,
) -> SubmissionClient:
    slept = sleeps if sleeps is not None else []
    pacer = Pacer(cfg.tunables.api.min_interval_seconds, sleep=slept.append, clock=lambda: 0.0)
    return SubmissionClient(
        cfg.tunables.submissions,
        cfg.tunables.api,
        token,
        transport=backend.transport(),
        pacer=pacer,
        jitter=lambda: 0.0,
    )


def payload(**kw: object) -> SubmissionPayload:
    base: dict[str, object] = {
        "meter_id": METER,
        "promise_id": PROMISE,
        "headline": "Ports reform bill passes",
        "body_markdown": "Body with [a link](https://punchng.com/a).",
        "body_html": '<p>Body with <a href="https://punchng.com/a">a link</a>.</p>',
        "status": "in_the_works",
        "previous_status": "in_the_works",
        "sources": [{"url": "https://punchng.com/a", "title": "A"}],
        "external_ref": "tracker-agents:article:x",
        "approved_at": "2026-11-20T09:00:00+00:00",
    }
    base.update(kw)
    return SubmissionPayload.model_validate(base)


def test_whoami_returns_scope_and_sends_bearer_and_user_agent(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    info = client(cfg, backend).whoami()
    assert info.meter_ids == [METER]
    assert "updates:publish" in info.scopes
    req = backend.requests[-1]
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert req.headers["user-agent"].startswith(cfg.tunables.api.user_agent)


def test_unknown_token_is_rejected(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    with pytest.raises(TokenRejectedError):
        client(cfg, backend, token="nope").whoami()  # noqa: S106


def test_publish_is_live_and_idempotent_on_the_article_id(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    c = client(cfg, backend)
    key = str(uuid.uuid4())
    first = c.publish(payload(), idempotency_key=key)
    again = c.publish(payload(), idempotency_key=key)
    assert first.state == "published" and first.public_url
    assert first.update_id == again.update_id
    assert len(backend.updates) == 1
    assert backend.requests[-1].headers["idempotency-key"] == key
    with pytest.raises(SubmissionError) as exc:  # same key, different text
        c.publish(payload(headline="Other"), idempotency_key=key)
    assert exc.value.status == 409


def test_payload_rating_fields_are_strict() -> None:
    assert payload().update_type == "update"
    with pytest.raises(ValueError):
        payload(status="Select Option")  # only real ratings
    with pytest.raises(ValueError):
        payload(last_published_status="kept")  # no other rating field exists


def test_every_update_records_the_rating_and_keeps_it(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    receipt = client(cfg, backend).publish(payload(), idempotency_key="k")
    assert receipt.promise_status == "in_the_works"
    sent = backend.updates[receipt.update_id]["payload"]
    assert (sent["status"], sent["previous_status"]) == ("in_the_works", "in_the_works")


def test_rating_moved_since_drafting_is_refused(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    backend.ratings[PROMISE] = "kept"  # an editor re-rated it meanwhile
    with pytest.raises(RatingMovedError) as exc:
        client(cfg, backend).publish(payload(), idempotency_key="k")
    assert exc.value.current == "kept" and exc.value.status == 409
    assert backend.updates == {}


def test_rerating_needs_the_rate_scope(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    rerate = payload(status="kept", rating_source_url="https://punchng.com/a")
    with pytest.raises(ScopeDeniedError):
        client(cfg, backend).publish(rerate, idempotency_key="k")
    backend.tokens[TOKEN].scopes.append("updates:rate")
    receipt = client(cfg, backend).publish(rerate, idempotency_key="k")
    assert receipt.promise_status == "kept"


def test_unpublishing_a_rerate_restores_the_rating_unless_rated_later(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    backend.tokens[TOKEN].scopes.append("updates:rate")
    c = client(cfg, backend)
    first = c.publish(payload(status="kept"), idempotency_key="k1").update_id
    assert c.unpublish(first).promise_status == "in_the_works"  # restored
    second = c.publish(payload(status="broken"), idempotency_key="k2").update_id
    c.publish(
        payload(status="stalled", previous_status="broken", headline="Later"),
        idempotency_key="k3",
    )
    assert c.unpublish(second).promise_status == "stalled"  # a later update rated it


def test_editor_edit_is_visible(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    c = client(cfg, backend)
    uid = c.publish(payload(), idempotency_key="k").update_id
    assert c.get(uid).edited_at is None
    backend.editor_edit(uid, status="stalled")
    st = c.get(uid)
    assert st.edited_at is not None
    assert (st.status, st.promise_status) == ("stalled", "stalled")


def test_create_outside_token_scope_is_denied(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    with pytest.raises(ScopeDeniedError):
        client(cfg, backend).publish(payload(meter_id=str(uuid.uuid4())), idempotency_key="k")


def test_validation_errors_are_reported(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    with pytest.raises(SubmissionError) as exc:
        client(cfg, backend).publish(payload(promise_id=str(uuid.uuid4())), idempotency_key="k")
    assert exc.value.status == 422
    assert "promise_id" in str(exc.value)


def test_server_errors_are_retried_with_backoff_then_succeed(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    backend.fail_next = [503, 502]
    sleeps: list[float] = []
    receipt = client(cfg, backend, sleeps=sleeps).publish(payload(), idempotency_key="k")
    assert receipt.state == "published"
    assert len(backend.updates) == 1
    assert [s for s in sleeps if s > 1] == [2.0, 4.0]  # backoff_base * 2**attempt


def test_status_and_unpublish(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    c = client(cfg, backend)
    uid = c.publish(payload(), idempotency_key="k").update_id
    assert c.get(uid).state == "published"
    st = c.unpublish(uid)
    assert (st.state, st.unpublished_by) == ("unpublished", "token")
    assert backend.requests[-1].method == "DELETE"
    assert c.unpublish(uid).state == "unpublished"  # idempotent


def test_editor_take_down_is_visible(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    c = client(cfg, backend)
    uid = c.publish(payload(), idempotency_key="k").update_id
    backend.editor_unpublish(uid, note="duplicate of an existing update")
    st = c.get(uid)
    assert (st.state, st.unpublished_by, st.note) == (
        "unpublished",
        "editor",
        "duplicate of an existing update",
    )


def test_another_tokens_update_is_not_found(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    uid = client(cfg, backend).publish(payload(), idempotency_key="k").update_id
    other = "ptsub_" + "b" * 40
    backend.tokens[other] = FakeToken(meter_ids=[METER])
    with pytest.raises(SubmissionError) as exc:
        client(cfg, backend, token=other).unpublish(uid)
    assert exc.value.status == 404
    assert backend.updates[uid]["state"] == "published"


@pytest.mark.parametrize("bad", ["", "..", "a/b", "x?y=1", "a%2Fb", "x:other", "a\nb", "é"])
def test_update_ids_are_one_path_segment(
    cfg: AppConfig, backend: FakeSubmissionBackend, bad: str
) -> None:
    with pytest.raises(SubmissionError, match="invalid update id"):
        client(cfg, backend).unpublish(bad)


def test_pacer_spaces_requests(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    sleeps: list[float] = []
    c = client(cfg, backend, sleeps=sleeps)
    c.whoami()
    c.whoami()
    assert sleeps == [cfg.tunables.api.min_interval_seconds]


def test_token_never_appears_in_error_text(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    with pytest.raises(SubmissionError) as exc:
        client(cfg, backend).publish(payload(meter_id=str(uuid.uuid4())), idempotency_key="k")
    assert TOKEN not in str(exc.value) and TOKEN not in repr(exc.value)


def test_http_base_url_is_refused(cfg: AppConfig) -> None:
    with pytest.raises(ValueError, match="https"):
        cfg.tunables.submissions.model_validate(
            {**cfg.tunables.submissions.model_dump(), "base_url": "http://pt.test/x"}
        )


def test_a_malformed_update_id_from_the_backend_is_refused(
    cfg: AppConfig, backend: FakeSubmissionBackend
) -> None:
    real = backend.handle

    def bad_id(request: httpx.Request) -> httpx.Response:
        resp = real(request)
        body = resp.json()
        body["data"]["update_id"] = "x:other-update"
        return httpx.Response(resp.status_code, json=body)

    backend.handle = bad_id  # type: ignore[method-assign]
    with pytest.raises(SubmissionError, match="unexpected"):
        client(cfg, backend).publish(payload(), idempotency_key="k")


def test_huge_answers_are_cut_off(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    backend.handle = lambda _r: httpx.Response(200, content=b"x" * 300_000)  # type: ignore[method-assign,assignment]
    with pytest.raises(SubmissionError, match="too large"):
        client(cfg, backend).whoami()


def test_backend_error_text_is_bounded(cfg: AppConfig, backend: FakeSubmissionBackend) -> None:
    errors = [{"field": "f" * 500, "message": "m" * 5000}] * 50
    backend.handle = lambda _r: httpx.Response(  # type: ignore[method-assign,assignment]
        422, json={"success": False, "data": {"errors": errors}, "message": "bad"}
    )
    with pytest.raises(SubmissionError) as exc:
        client(cfg, backend).whoami()
    assert len(str(exc.value)) < 400
