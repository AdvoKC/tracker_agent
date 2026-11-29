"""Publishing approved updates live on Promise Tracker (PRD §8d, P12; direct publish 2026-11-27).

- ``save_token`` / ``remove_token``: a coordinator's backend-issued token, checked with
  ``whoami`` and stored ENCRYPTED (Fernet, ``PM_TOKEN_KEY``). Never shown again or logged.
- ``blockers`` / ``publish``: one approved article → one live update on promisetracker.ng.
  Allowed only when ALL hold: approved; not published before; ``submissions.enabled``; the
  actor has an ACTIVE assignment to the meter (superadmins are not exempt); the actor's own
  token is live and covers the meter; the meter is active and the promise still on the
  tracker; the current text passes QA; and the rating the draft was written against is still
  the promise's live rating (``rating_plan``). The backend checks scope again. The article id
  is the idempotency key, so a retry can never publish twice.
- Ratings (amended 2026-11-27): on Promise Tracker every update records a rating and the
  promise follows its latest update. Every update we publish sends ``status`` (what it
  records) and ``previous_status`` (what it assumed); only a coordinator's brief that chose a
  new rating re-rates, and only with a token scoped ``updates:rate`` plus a second explicit
  confirmation. The backend refuses (409 ``rating_moved``) if the live rating moved meanwhile.
- ``unpublish``: the same rules (assigned, own token) take it down again; a re-rating update's
  rating is restored by the backend unless a later update rated the promise. Final: the
  article can't be published a second time.
- ``poll``: the daily run checks live updates and reports editor take-downs and edits.
- Our own update is never picked up again as evidence: the News Scout never cites
  promisetracker.ng (blocked in config/news_sources.yaml).
Every publish, unpublish, refusal and failure is written to the audit log.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from promise_monitor import access
from promise_monitor.access import AccessError
from promise_monitor.api.submissions import (
    Pacer,
    RatingMovedError,
    SourceRef,
    SubmissionClient,
    SubmissionError,
    SubmissionPayload,
    SubmissionUnavailableError,
    UpdateStatus,
)
from promise_monitor.config import AppConfig, Settings
from promise_monitor.db.models import (
    Article,
    Meter,
    PromiseIndex,
    PromiseSnapshot,
    PtSubmission,
    PtToken,
    Source,
    User,
)
from promise_monitor.domain.markdown import render_markdown
from promise_monitor.domain.normalize import html_to_text
from promise_monitor.domain.qa import STATUS_LABELS
from promise_monitor.domain.urls import normalize_url
from promise_monitor.logging_setup import get_logger
from promise_monitor.review import check_text

log = get_logger(__name__)

ClientFactory = Callable[[str], SubmissionClient]  # token → client
SENDABLE_STATES = ("approved", "published")
SCOPE = "updates:publish"
RATE_SCOPE = "updates:rate"  # also needed to publish an update that changes the rating
_LABEL_TO_STATUS = {label: value for value, label in STATUS_LABELS.items()}
_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
EXTERNAL_REF = "tracker-agents:article:{article_id}"


# --------------------------------------------------------------------------- token storage


class TokenBox:
    """Encrypts tokens at rest. The key lives in ``PM_TOKEN_KEY`` (outside the repo)."""

    def __init__(self, key: str) -> None:
        try:
            self._f = Fernet(key.encode())
        except (ValueError, TypeError) as exc:
            raise ValueError("PM_TOKEN_KEY is not a valid Fernet key") from exc

    # The owner's user id is sealed inside the ciphertext, so a ciphertext copied onto another
    # user's row (database write access) fails to decrypt for them.
    _SEP = "\x00"

    def encrypt(self, token: str, owner: uuid.UUID) -> str:
        return self._f.encrypt(f"{owner}{self._SEP}{token}".encode()).decode()

    def decrypt(self, ciphertext: str, owner: uuid.UUID) -> str:
        try:
            plain = self._f.decrypt(ciphertext.encode()).decode()
        except InvalidToken as exc:
            raise AccessError(
                "stored token can't be decrypted (was PM_TOKEN_KEY changed?)"
            ) from exc
        sealed_for, sep, token = plain.partition(self._SEP)
        if not sep or sealed_for != str(owner):
            raise AccessError("this saved API key doesn't belong to you; save your own key again")
        return token


def token_box(settings: Settings) -> TokenBox | None:
    return TokenBox(settings.token_key) if settings.token_key else None


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=UTC) if dt is not None and dt.tzinfo is None else dt


def usable(tok: PtToken | None, now: datetime) -> bool:
    """Not revoked and not expired (a superseded key is still usable for its own updates)."""
    if tok is None or tok.revoked_at is not None:
        return False
    expires = _aware(tok.expires_at)
    return expires is None or expires > now


def active_token(session: Session, user_id: uuid.UUID, now: datetime) -> PtToken | None:
    """The user's current key: the one new publishes use."""
    tok = session.scalars(
        select(PtToken)
        .where(
            PtToken.user_id == user_id,
            PtToken.revoked_at.is_(None),
            PtToken.superseded_at.is_(None),
        )
        .order_by(PtToken.id.desc())
        .limit(1)
    ).first()
    return tok if usable(tok, now) else None


def revoke_all_tokens(
    session: Session, target: User, *, actor: User, now: datetime, reason: str
) -> int:
    """Stop every saved key of ``target`` (password reset, disable, role change), so nobody
    who takes over the account here can publish with that person's key."""
    n = 0
    for tok in session.scalars(
        select(PtToken).where(PtToken.user_id == target.user_id, PtToken.revoked_at.is_(None))
    ):
        tok.revoked_at, n = now, n + 1
    if n:
        access.audit(
            session,
            actor,
            "pt_token.revoke",
            "user",
            target.user_id,
            now,
            after={"keys": n, "reason": reason},
        )
    session.flush()
    return n


def save_token(
    session: Session,
    user: User,
    raw: str,
    *,
    box: TokenBox | None,
    client_for: ClientFactory,
    now: datetime,
) -> PtToken:
    """Check ``raw`` with the backend, then store it encrypted (replacing any previous one)."""
    if box is None:
        raise AccessError("PM_TOKEN_KEY isn't set on the server; ask the administrator")
    raw = raw.strip()
    if (
        not 16 <= len(raw) <= 512
        or not raw.isascii()
        or not raw.isprintable()
        or any(c.isspace() for c in raw)
    ):
        raise AccessError("that doesn't look like a Promise Tracker API key")
    try:
        with client_for(raw) as client:
            info = client.whoami()
    except SubmissionError as exc:
        raise AccessError(f"token check failed: {exc}") from None
    try:
        meter_ids = sorted({str(uuid.UUID(m)) for m in info.meter_ids})
    except ValueError:
        raise AccessError("token check failed: unexpected meter ids from Promise Tracker") from None
    holder_email = _email(info.email)
    if holder_email is None:
        raise AccessError("Promise Tracker didn't say which account this API key belongs to")
    if holder_email != _email(user.email):
        raise AccessError(
            "this API key belongs to a Promise Tracker account with a different email than "
            "your sign-in here; use the key issued to your own account (same email)"
        )
    if SCOPE not in info.scopes:
        raise AccessError(f"this token can't publish updates (missing scope {SCOPE})")
    expires = _aware(info.expires_at)
    if expires is not None and expires <= now:
        raise AccessError("this token has already expired")
    for old in session.scalars(
        select(PtToken).where(
            PtToken.user_id == user.user_id,
            PtToken.revoked_at.is_(None),
            PtToken.superseded_at.is_(None),
        )
    ):
        old.superseded_at = now  # still checks/unpublishes the updates it published
    tok = PtToken(
        user_id=user.user_id,
        token_ciphertext=box.encrypt(raw, user.user_id),
        remote_token_id=info.token_id,
        last4=raw[-4:],
        meter_ids=meter_ids,
        scopes=sorted(set(info.scopes)),
        holder_name=(info.holder_name or "")[:255] or None,
        holder_email=holder_email,
        expires_at=expires,
        created_at=now,
    )
    session.add(tok)
    session.flush()
    access.audit(
        session,
        user,
        "pt_token.save",
        "user",
        user.user_id,
        now,
        after={
            "remote_token_id": tok.remote_token_id,
            "last4": tok.last4,
            "meter_ids": tok.meter_ids,
            "scopes": tok.scopes,
            "expires_at": expires.isoformat() if expires else None,
        },
    )
    return tok


def _email(value: str | None) -> str | None:
    return (value or "").strip().lower() or None


def key_owner_issue(tok: PtToken, user: User) -> str | None:
    """The key must belong to the Promise Tracker account with this user's email."""
    if tok.holder_email is None or tok.holder_email != _email(user.email):
        return (
            "your API key isn't linked to your email on Promise Tracker; "
            "save the key issued to your own account again"
        )
    return None


def remove_token(session: Session, user: User, now: datetime) -> bool:
    removed = False
    for tok in session.scalars(
        select(PtToken).where(PtToken.user_id == user.user_id, PtToken.revoked_at.is_(None))
    ):
        tok.revoked_at, removed = now, True
        access.audit(
            session, user, "pt_token.remove", "user", user.user_id, now, before={"last4": tok.last4}
        )
    session.flush()
    return removed


# --------------------------------------------------------------------------- sending


def submission_for(session: Session, article_id: uuid.UUID) -> PtSubmission | None:
    return session.scalars(
        select(PtSubmission).where(PtSubmission.article_id == article_id)
    ).first()


def blockers(
    session: Session,
    art: Article,
    user: User,
    cfg: AppConfig,
    now: datetime,
    *,
    box: TokenBox | None,
) -> list[str]:
    """Every reason ``user`` can't publish ``art`` right now (empty = they can)."""
    if art.state not in SENDABLE_STATES:
        return ["only approved articles can be published"]
    sent = submission_for(session, art.article_id)
    out: list[str] = []
    if sent is not None and sent.remote_state != "sending":
        return [f"already {_live_label(sent)} on Promise Tracker"]
    if sent is not None and sent.submitted_by != user.user_id:
        return [
            "another coordinator's publish of this update has an unknown outcome; only they "
            "can retry it (it will never go live twice)"
        ]
    if sent is not None:
        reserved = session.get(PtToken, sent.token_row_id)
        if not usable(reserved, now) or (reserved and key_owner_issue(reserved, user)):
            out.append(
                "your earlier publish attempt used an API key that was since removed or "
                "expired; ask Promise Tracker whether it went live before writing a new update"
            )
    if not cfg.tunables.submissions.enabled:
        out.append("publishing to Promise Tracker is switched off (submissions.enabled)")
    if not access.active_assignments(session, now, meter_id=art.meter_id, user_id=user.user_id):
        out.append("only a coordinator currently assigned to this meter can publish it")
    out.extend(target_blockers(session, art))
    plan = rating_plan(session, art)
    out.extend(plan.issues())
    if box is None:
        out.append("PM_TOKEN_KEY isn't set on the server")
    tok = active_token(session, user.user_id, now)
    if tok is None:
        out.append("add your Promise Tracker API key first (Account → Promise Tracker API key)")
    else:
        owner = key_owner_issue(tok, user)
        if owner:
            out.append(owner)
        if SCOPE not in (tok.scopes or []):
            out.append(f"your API key lacks the {SCOPE} scope; save your key again")
        if str(art.meter_id) not in tok.meter_ids:
            out.append("your Promise Tracker API key doesn't cover this meter")
        if plan.rerates and RATE_SCOPE not in (tok.scopes or []):
            out.append(
                f"this update changes the rating ({plan.label('before')} → "
                f"{plan.label('after')}) and your token can't change ratings "
                f"(ask Promise Tracker for the {RATE_SCOPE} scope)"
            )
    rep = check_text(session, art, art.headline, art.body_markdown, cfg, now)
    if not rep.passed:
        out.append("the text fails QA: " + "; ".join(rep.issues[:3]))
    return out


def _live_label(sub: PtSubmission) -> str:
    return {
        "published": "published",
        "withdrawn": "unpublished",
        "rejected": "taken down",
        "sending": "being published (outcome unknown)",
    }.get(sub.remote_state, sub.remote_state.replace("_", " "))


def target_blockers(session: Session, art: Article) -> list[str]:
    """The meter must be active and the promise still on it (as of the last refresh)."""
    out: list[str] = []
    meter = session.get(Meter, art.meter_id)
    if meter is None or meter.registry_status != "active":
        state = meter.registry_status if meter else "missing"
        out.append(f"this meter is {state} on Promise Tracker; publish only on active meters")
    idx = session.get(PromiseIndex, art.promise_id)
    if idx is None or not idx.present or idx.removed_at is not None:
        out.append("this promise is no longer on Promise Tracker")
    return out


@dataclass(frozen=True)
class RatingPlan:
    """The rating move a draft makes. ``before`` = the rating it was written against, ``after``
    = the rating it records, ``live`` = Promise Tracker's public rating at the last refresh
    (API values). On Promise Tracker every update records a rating; ``after == before`` for
    everything except a coordinator's brief that chose a new rating."""

    before: str
    after: str
    live: str

    @property
    def rerates(self) -> bool:
        return self.after != self.before

    def label(self, which: str) -> str:
        value = str(getattr(self, which))
        return f"\u2018{STATUS_LABELS.get(value, value)}\u2019"

    def issues(self) -> list[str]:
        out: list[str] = []
        if self.live != self.before:
            out.append(
                f"Promise Tracker now rates this promise {self.label('live')}, but this draft was "
                f"written when it was {self.label('before')}: write a new update"
            )
        if self.rerates and self.after == "not_yet_rated":
            out.append("an update can't set a promise back to \u2018Not Yet Rated\u2019")
        return out


def live_rating(session: Session, promise_id: uuid.UUID) -> str:
    """The promise's public rating in our latest snapshot (refreshed by the daily run)."""
    idx = session.get(PromiseIndex, promise_id)
    snap = session.get(PromiseSnapshot, idx.latest_snapshot_id) if idx else None
    if snap is None:
        snap = session.scalars(
            select(PromiseSnapshot)
            .where(PromiseSnapshot.promise_id == promise_id)
            .order_by(PromiseSnapshot.snapshot_id.desc())
            .limit(1)
        ).first()
    return str(((snap.content if snap else None) or {}).get("status") or "not_yet_rated")


def rating_plan(session: Session, art: Article) -> RatingPlan:
    wi = art.writer_input or {}
    stated = str((wi.get("promise") or {}).get("current_status") or "")
    after = _LABEL_TO_STATUS.get(stated, "not_yet_rated")
    old = next(
        (
            _LABEL_TO_STATUS.get(str(c.get("old_status")))
            for c in wi.get("changes") or []
            if c.get("type") == "status_change"
        ),
        None,
    )
    return RatingPlan(before=old or after, after=after, live=live_rating(session, art.promise_id))


def for_promise_page(markdown: str, promise_url: str) -> str:
    """The text as it appears ON the promise's page: a link to the page itself (the house-style
    closing line, "[This promise](…) is rated") becomes plain text, as in Promise Tracker's own
    updates ("This promise is rated 'In The Works'")."""
    target = normalize_url(promise_url) if promise_url else None
    if not target:
        return markdown

    def plain(m: re.Match[str]) -> str:
        return m.group(1) if normalize_url(m.group(2)) == target else m.group(0)

    return _MD_LINK.sub(plain, markdown)


def plain_text(markdown: str) -> str:
    return html_to_text(render_markdown(markdown)) or ""


def build_payload(session: Session, art: Article) -> SubmissionPayload:
    plan = rating_plan(session, art)
    promise_url = str(((art.writer_input or {}).get("promise") or {}).get("promise_url") or "")
    body = for_promise_page(art.body_markdown, promise_url)
    sources = [
        SourceRef(
            # the URL the coordinator vetted, never a redirect target nobody saw
            url=src.url,
            title=src.title or src.search_title,
            publisher=src.publisher,
            published_date=src.published_date.isoformat() if src.published_date else None,
        )
        for src in session.scalars(
            select(Source)
            .where(Source.source_id.in_(art.source_ids or []))
            .order_by(Source.source_id)
        )
    ]
    approved = _aware(art.approved_at)
    return SubmissionPayload(
        meter_id=str(art.meter_id),
        promise_id=str(art.promise_id),
        headline=art.headline,
        body_markdown=body,
        body_html=render_markdown(body),
        status=plan.after,
        previous_status=plan.before,
        rating_source_url=sources[0].url if plan.rerates and sources else None,
        sources=sources,
        external_ref=EXTERNAL_REF.format(article_id=art.article_id),
        approved_at=approved.isoformat() if approved else "",
    )


def _decrypt(tok: PtToken, box: TokenBox | None) -> str:
    if box is None:
        raise AccessError("PM_TOKEN_KEY isn't set on the server")
    return box.decrypt(tok.token_ciphertext, tok.user_id)


def _definite(exc: SubmissionError) -> bool:
    """True when Promise Tracker certainly did NOT publish (a 4xx answer we understand).
    Timeouts, 5xx and 409 idempotency conflicts leave the outcome unknown."""
    return exc.status is not None and 400 <= exc.status < 500 and exc.status != 409


def _reserve(
    session: Session,
    art: Article,
    actor: User,
    tok: PtToken,
    digest: str,
    plan: RatingPlan,
    now: datetime,
) -> PtSubmission:
    """Claim the article BEFORE the network call. ``pt_submissions.article_id`` is UNIQUE, so
    a second publish (another click, another worker, another coordinator) fails here."""
    sub = PtSubmission(
        article_id=art.article_id,
        meter_id=art.meter_id,
        promise_id=art.promise_id,
        submitted_by=actor.user_id,
        token_row_id=tok.id,
        payload_sha256=digest,
        body_text=plain_text(art.body_markdown),
        remote_id=f"pending:{art.article_id}",
        remote_state="sending",
        remote_update_id=None,
        reviewer_note=None,
        rating_from=plan.before,
        rating_to=plan.after,
        submitted_at=now,
    )
    session.add(sub)
    try:
        session.commit()  # visible to every other request before we call Promise Tracker
    except IntegrityError:
        session.rollback()
        raise AccessError("Not published: this update is already being published") from None
    return sub


def publish(
    session: Session,
    art: Article,
    *,
    actor: User,
    cfg: AppConfig,
    box: TokenBox | None,
    client_for: ClientFactory,
    now: datetime,
    rating_confirmed: bool = False,
) -> PtSubmission:
    """Publish ``art`` live. Raises AccessError (already audited) when refused or failed.

    A re-rating update also needs ``rating_confirmed`` (the dashboard's second tick box).
    The article is reserved (a ``sending`` row, committed) before the network call: a
    definite refusal removes the reservation; an unknown outcome keeps it so that only the
    same person, with the same key, can retry (same idempotency key: never live twice).
    The caller should COMMIT after an AccessError too, so the audit row is kept.
    """
    why = blockers(session, art, actor, cfg, now, box=box)
    plan = rating_plan(session, art)
    if not why and plan.rerates and not rating_confirmed:
        why = [
            f"confirm the rating change ({plan.label('before')} → {plan.label('after')}) "
            "with the second tick box"
        ]
    if why:
        _audit(session, actor, "pt_update.refused", art, now, {"reasons": why})
        raise AccessError("Not published: " + "; ".join(why))
    payload = build_payload(session, art)
    digest = hashlib.sha256(
        json.dumps(payload.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()
    sub = submission_for(session, art.article_id)
    if sub is None:  # first attempt: the actor's current key
        tok = active_token(session, actor.user_id, now)
        assert tok is not None  # blockers checked it
        raw = _decrypt(tok, box)
        sub = _reserve(session, art, actor, tok, digest, plan, now)
    else:  # retry of an unknown outcome: the SAME key (blockers checked it's still usable)
        reserved = session.get(PtToken, sub.token_row_id)
        assert reserved is not None
        raw = _decrypt(reserved, box)
    try:
        with client_for(raw) as client:
            receipt = client.publish(payload, idempotency_key=str(art.article_id))
    except RatingMovedError as exc:
        session.delete(sub)
        _audit(
            session,
            actor,
            "pt_update.failed",
            art,
            now,
            {"status": 409, "error": "rating_moved", "current_status": exc.current},
        )
        now_label = STATUS_LABELS.get(exc.current or "", exc.current or "something else")
        raise AccessError(
            f"Not published: Promise Tracker now rates this promise \u2018{now_label}\u2019, "
            f"not {plan.label('before')} as this draft assumed. Nothing was changed; "
            "write a new update."
        ) from None
    except SubmissionError as exc:
        definite = _definite(exc) and not isinstance(exc, SubmissionUnavailableError)
        if definite:
            session.delete(sub)
        else:
            sub.error = f"outcome unknown: {str(exc)[:250]}"
        _audit(
            session,
            actor,
            "pt_update.failed",
            art,
            now,
            {"status": exc.status, "error": str(exc)[:300], "outcome_known": definite},
        )
        log.warning("publish_failed", article_id=str(art.article_id), status=exc.status)
        if definite:
            raise AccessError(f"Not published: {exc}") from None
        raise AccessError(
            f"Not sure it was published ({exc}). Press Publish again to check: it can never "
            "go live twice."
        ) from None
    sub.remote_id = sub.remote_update_id = receipt.update_id
    sub.payload_sha256, sub.error, sub.last_checked_at = digest, None, now
    if receipt.state != "published":
        # This key's update exists but was taken down earlier (our record of it was lost):
        # the backend never publishes it twice, and neither do we.
        sub.remote_state = "withdrawn"
        _audit(session, actor, "pt_update.failed", art, now, {"error": "already taken down"})
        raise AccessError(
            "Not published: this update was published before and taken down; "
            "it can't be published again. Write a new update."
        )
    sub.remote_state = "published"
    sub.rating_to = receipt.promise_status or plan.after
    art.state, art.published_at = "published", _aware(receipt.published_at) or now
    session.flush()
    _audit(
        session,
        actor,
        "pt_update.publish",
        art,
        now,
        {
            "update_id": receipt.update_id,
            "payload_sha256": digest,
            "rating_from": plan.before,
            "rating_to": sub.rating_to,
        },
    )
    log.info("update_published", article_id=str(art.article_id), update_id=receipt.update_id)
    return sub


def key_for_update(
    session: Session, sub: PtSubmission, actor: User, now: datetime
) -> PtToken | None:
    """The key that can act on ``sub``: the publisher's key that published it (even if since
    superseded), else the actor's current key (if Promise Tracker scopes by account)."""
    original = session.get(PtToken, sub.token_row_id)
    if original is not None and original.user_id == actor.user_id and usable(original, now):
        return original
    return active_token(session, actor.user_id, now)


def unpublish_blockers(
    session: Session, art: Article, user: User, cfg: AppConfig, now: datetime
) -> list[str]:
    sub = submission_for(session, art.article_id)
    if sub is None or sub.remote_state != "published":
        return ["this update isn't live on Promise Tracker"]
    out: list[str] = []
    if not cfg.tunables.submissions.enabled:
        out.append("publishing to Promise Tracker is switched off (submissions.enabled)")
    if not access.active_assignments(session, now, meter_id=art.meter_id, user_id=user.user_id):
        out.append("only a coordinator currently assigned to this meter can unpublish it")
    if sub.submitted_by != user.user_id:
        out.append(
            "only the person who published it can unpublish it here (it was posted as them); "
            "otherwise ask a Promise Tracker editor"
        )
    tok = key_for_update(session, sub, user, now)
    if tok is None:
        out.append("add your Promise Tracker API key first (Account → Promise Tracker API key)")
    else:
        owner = key_owner_issue(tok, user)
        if owner:
            out.append(owner)
        if str(art.meter_id) not in tok.meter_ids:
            out.append("your Promise Tracker API key doesn't cover this meter")
    return out


def unpublish(
    session: Session,
    art: Article,
    *,
    actor: User,
    cfg: AppConfig,
    box: TokenBox | None,
    client_for: ClientFactory,
    now: datetime,
    note: str | None = None,
) -> UpdateStatus:
    """Take a live update down. Same actor rules as publishing; audited either way.

    Returns the backend's answer: ``promise_status`` is the rating after the take-down (a
    re-rating update's previous rating comes back unless a later update rated the promise)."""
    why = unpublish_blockers(session, art, actor, cfg, now)
    if why:
        _audit(session, actor, "pt_update.unpublish_refused", art, now, {"reasons": why})
        raise AccessError("Not unpublished: " + "; ".join(why))
    sub = submission_for(session, art.article_id)
    tok = key_for_update(session, sub, actor, now) if sub else None
    assert sub is not None and tok is not None  # unpublish_blockers checked both
    raw = _decrypt(tok, box)
    try:
        with client_for(raw) as client:
            st = client.unpublish(sub.remote_id)
    except SubmissionError as exc:
        _audit(
            session,
            actor,
            "pt_update.unpublish_failed",
            art,
            now,
            {"status": exc.status, "error": str(exc)[:300]},
        )
        raise AccessError(f"Not unpublished: {exc}") from None
    if st.state != "unpublished":
        _audit(session, actor, "pt_update.unpublish_failed", art, now, {"error": "still published"})
        raise AccessError("Promise Tracker still shows this update as published")
    sub.remote_state, sub.last_checked_at, sub.error = "withdrawn", now, None
    sub.reviewer_note = (note or "").strip()[:2000] or None
    _audit(
        session,
        actor,
        "pt_update.unpublish",
        art,
        now,
        {
            "update_id": sub.remote_id,
            "note": sub.reviewer_note,
            "promise_status": st.promise_status,
        },
    )
    log.info("update_unpublished", article_id=str(art.article_id), update_id=sub.remote_id)
    return st


def _audit(
    session: Session,
    actor: User,
    action: str,
    art: Article,
    now: datetime,
    after: dict[str, object],
) -> None:
    access.audit(session, actor, action, "article", art.article_id, now, after=after)
    session.flush()


# --------------------------------------------------------------------------- polling


@dataclass
class PollResult:
    checked: int = 0
    changed: dict[uuid.UUID, list[str]] = field(default_factory=dict)  # meter → digest lines
    errors: list[str] = field(default_factory=list)


def poll(
    session: Session,
    cfg: AppConfig,
    *,
    box: TokenBox | None,
    client_for: ClientFactory,
    now: datetime,
) -> PollResult:
    """Check live updates (oldest-checked first, capped) with each publisher's token, so a
    Promise Tracker editor taking one down is reported to the coordinator."""
    res = PollResult()
    limit = cfg.tunables.submissions.poll_max_per_run
    if not cfg.tunables.submissions.enabled or limit == 0:
        return res
    open_subs = list(
        session.scalars(
            select(PtSubmission)
            .where(PtSubmission.remote_state == "published")
            .order_by(PtSubmission.last_checked_at.is_(None).desc(), PtSubmission.last_checked_at)
            .limit(limit)
        )
    )
    if open_subs and box is None:
        res.errors.append("PM_TOKEN_KEY isn't set: live updates not checked")
        return res
    assert box is not None or not open_subs
    for sub in open_subs:
        tok = session.get(PtToken, sub.token_row_id)
        if not usable(tok, now):  # superseded is fine; else the publisher's current key
            tok = active_token(session, sub.submitted_by, now)
        if tok is None or not usable(tok, now):
            sub.error = "the publisher's API key was removed or expired: status unknown"
            sub.last_checked_at = now
            res.errors.append(f"update {sub.remote_id}: {sub.error}")
            continue
        assert box is not None
        try:
            with client_for(box.decrypt(tok.token_ciphertext, tok.user_id)) as client:
                st = client.get(sub.remote_id)
        except (SubmissionError, AccessError) as exc:
            sub.error, sub.last_checked_at = str(exc)[:300], now
            res.errors.append(f"update {sub.remote_id}: {sub.error}")
            continue
        res.checked += 1
        sub.last_checked_at, sub.error = now, None
        line = _poll_line(session, sub, st)
        if line:
            res.changed.setdefault(sub.meter_id, []).append(line)
    session.flush()
    return res


def _poll_line(session: Session, sub: PtSubmission, st: UpdateStatus) -> str | None:
    """Apply what the backend says about a live update; a digest line when it changed."""
    art = session.get(Article, sub.article_id)
    headline = art.headline if art else str(sub.article_id)
    rating = (
        f" The promise is now rated \u2018{STATUS_LABELS.get(st.promise_status, st.promise_status)}"
        "\u2019."
        if st.promise_status
        else ""
    )
    if st.state != "published":
        # taken down: by a Promise Tracker editor, or by this token outside our dashboard
        sub.remote_state = "rejected" if st.unpublished_by == "editor" else "withdrawn"
        sub.reviewer_note = (st.note or "")[:2000] or None
        note = f" ({sub.reviewer_note[:160]})" if sub.reviewer_note else ""
        who = "a Promise Tracker editor" if st.unpublished_by == "editor" else "its publisher"
        return f"Taken down from Promise Tracker by {who}: {headline}{note}.{rating}"
    edited = _aware(st.edited_at)
    seen = _aware(sub.remote_edited_at)
    if edited is None or (seen is not None and edited <= seen):
        return None
    sub.remote_edited_at = edited
    extra = ""
    if st.status and st.status != sub.rating_to:
        extra = (
            f" The update's rating was changed to "
            f"\u2018{STATUS_LABELS.get(st.status, st.status)}\u2019."
        )
    return f"Edited on Promise Tracker by an editor: {headline}.{extra}{rating}"


def default_client_factory(cfg: AppConfig, contact: str | None = None) -> ClientFactory:
    """Real clients sharing one Pacer, so several tokens still mean 1 request per second."""
    pacer = Pacer(cfg.tunables.api.min_interval_seconds)

    def make(token: str) -> SubmissionClient:
        return SubmissionClient(
            cfg.tunables.submissions, cfg.tunables.api, token, contact=contact, pacer=pacer
        )

    return make
