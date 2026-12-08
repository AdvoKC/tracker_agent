"""News Scout Agent (PRD §3.9): Claude web search for concrete developments on promises.

Each call covers promises of ONE meter and carries that meter's dashboard search context
(names, aliases, terms, exclusions, extra local outlets) plus the meter's full promise list.

Usage control: promises are searched in batches (``news.batch_size`` per Claude call), at
most ``news.max_calls_per_run`` calls per run, least-recently-searched first, then meter
priority. A batch whose call fails is not marked as searched, so it goes first next time.

Nothing the model returns is trusted. Each result is checked IN CODE:
- the promise reference must be one we sent;
- GROUNDING: the URL must appear in the RAW WebSearch tool results of that same call
  (``LLMResponse.search_hits``, produced by the search tool, not the model). This stops
  invented or altered URLs; found live on 2026-11-17 (a non-existent Channels TV link);
- the URL must be well-formed and from a Nigerian outlet, an official site or a known outlet,
  and not blocked (config/news_sources.yaml, domain/urls.py);
- ``published_date`` must be a full date, after the promise's cutoff, and not in the future;
- it must be a concrete development with relevance ≥ ``news.min_relevance``;
- a URL already stored for that promise is a duplicate;
- at most ``max_results_per_promise`` are accepted per promise per run;
- one URL is accepted for ONE promise only (highest relevance; earlier runs win), so a story
  that touches several promises yields one article, not several near-duplicates.
Every result is stored in ``news_items``: ``pending`` if it passed (a coordinator then
accepts or rejects it on the dashboard's Evidence page, see ``evidence.py``) or ``rejected``
with a reason. Nothing is written from a news item until a coordinator accepts it.
"""

from __future__ import annotations

import math
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from promise_monitor.config import NewsConfig, NewsSourcesConfig, Outlet
from promise_monitor.db.models import (
    Meter,
    MeterSettings,
    NewsItem,
    NewsSearchState,
    PromiseIndex,
    PromiseSnapshot,
)
from promise_monitor.domain.qa import STATUS_LABELS
from promise_monitor.domain.urls import (
    allowed_domains_text,
    allowed_outlet,
    normalize_url,
    outlet_reject_reason,
)
from promise_monitor.llm.base import LLMAuthError, LLMClient, LLMError, LLMRequest
from promise_monitor.llm.prompts import load_prompt
from promise_monitor.logging_setup import get_logger

log = get_logger(__name__)

RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "search_queries": {"type": "array", "items": {"type": "string"}},
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "promise_ref": {"type": "string"},
                    "url": {"type": "string"},
                    "outlet": {"type": "string"},
                    "headline": {"type": "string"},
                    "published_date": {"type": "string"},
                    "summary": {"type": "string"},
                    "development_type": {"type": "string"},
                    "is_concrete_development": {"type": "boolean"},
                    "relevance": {"type": "number"},
                },
                "required": [
                    "promise_ref",
                    "url",
                    "outlet",
                    "headline",
                    "published_date",
                    "summary",
                    "development_type",
                    "is_concrete_development",
                    "relevance",
                ],
            },
        },
    },
    "required": ["search_queries", "results"],
}


@dataclass(frozen=True)
class Candidate:
    promise_id: uuid.UUID
    meter_id: uuid.UUID
    meter_name: str
    title: str
    status: str
    cutoff: date  # only news published after this date counts


@dataclass
class ScoutResult:
    pending: dict[uuid.UUID, int] = field(default_factory=dict)  # new pending items by meter
    calls: int = 0
    failed_calls: int = 0
    searched: int = 0
    accepted: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    auth_failed: bool = False


def last_tracker_update(content: dict[str, Any]) -> date | None:
    dates = [str(u.get("created_at", ""))[:10] for u in content.get("updates") or []]
    parsed = [date.fromisoformat(d) for d in dates if len(d) == 10]
    return max(parsed) if parsed else None


def select_candidates(
    session: Session,
    limit: int,
    today: date,
    cfg: NewsConfig,
    meter_id: uuid.UUID | None = None,
    promise_id: uuid.UUID | None = None,
) -> list[Candidate]:
    """Present promises on active, baselined meters; least-recently-searched first.
    ``promise_id`` narrows it to one promise (an on-demand search from the dashboard)."""
    rows = session.execute(
        select(PromiseIndex, Meter, NewsSearchState.last_searched_at)
        .join(Meter, Meter.id == PromiseIndex.meter_id)
        .outerjoin(NewsSearchState, NewsSearchState.promise_id == PromiseIndex.promise_id)
        .where(
            PromiseIndex.present.is_(True),
            Meter.registry_status == "active",
            Meter.baseline_pending.is_(False),
            *([PromiseIndex.meter_id == meter_id] if meter_id else []),
            *([PromiseIndex.promise_id == promise_id] if promise_id else []),
        )
        .order_by(
            NewsSearchState.last_searched_at.asc().nulls_first(),
            Meter.priority_rank,
            PromiseIndex.promise_id,
        )
        .limit(limit)
    ).all()
    if not rows:
        return []
    snap_ids = [pi.latest_snapshot_id for pi, _m, _t in rows]
    contents: dict[int, dict[str, Any]] = dict(
        session.execute(
            select(PromiseSnapshot.snapshot_id, PromiseSnapshot.content).where(
                PromiseSnapshot.snapshot_id.in_(snap_ids)
            )
        ).all()
    )
    floor = today - timedelta(days=cfg.lookback_days)
    out = []
    for pi, meter, _t in rows:
        content = contents.get(pi.latest_snapshot_id, {})
        last = last_tracker_update(content)
        out.append(
            Candidate(
                promise_id=pi.promise_id,
                meter_id=meter.id,
                meter_name=meter.name,
                title=str(content.get("title", "")),
                status=str(content.get("status", "")),
                cutoff=max(floor, last) if last else floor,
            )
        )
    return out


def _promise_block(refs: dict[str, Candidate]) -> str:
    return "\n".join(
        f"{ref}: [{c.meter_name}] {c.title} | current Promise Tracker status: "
        f"{STATUS_LABELS.get(c.status, c.status)} | cutoff: news published after {c.cutoff}"
        for ref, c in refs.items()
    )


def _reject_reason(
    r: dict[str, Any],
    c: Candidate,
    url: str,
    published: date | None,
    sources: NewsSourcesConfig,
    cfg: NewsConfig,
    today: date,
) -> str | None:
    if (outlet_reason := outlet_reject_reason(url, sources)) is not None:
        return outlet_reason
    if published is None:
        return "date_imprecise"
    if published <= c.cutoff:
        return "too_old"
    if published > today:
        return "future_date"
    if not r.get("is_concrete_development"):
        return "not_concrete"
    if relevance_of(r) < cfg.min_relevance:
        return "low_relevance"
    return None


def _parse_date(raw: object) -> date | None:
    text = str(raw or "").strip()[:10]
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def meter_batches(
    candidates: list[Candidate], size: int, max_batches: int
) -> list[list[Candidate]]:
    """Split candidates into single-meter batches (≤ ``size``), keeping rotation order:
    a batch's position is that of its first (least-recently-searched) candidate."""
    by_meter: dict[uuid.UUID, list[Candidate]] = {}
    for c in candidates:
        by_meter.setdefault(c.meter_id, []).append(c)
    chunks: list[tuple[int, list[Candidate]]] = []
    order = {id(c): i for i, c in enumerate(candidates)}
    for group in by_meter.values():
        for k in range(0, len(group), size):
            chunk = group[k : k + size]
            chunks.append((order[id(chunk[0])], chunk))
    chunks.sort(key=lambda t: t[0])
    return [chunk for _pos, chunk in chunks[:max_batches]]


def meter_context(
    session: Session, meter_id: uuid.UUID, sources: NewsSourcesConfig
) -> tuple[str, NewsSourcesConfig]:
    """The meter's dashboard search context + its full promise list (context for the
    model), and the outlet allowlist for this meter (global + meter extras)."""
    meter = session.get(Meter, meter_id)
    assert meter is not None
    st = session.get(MeterSettings, meter_id)
    aliases = list(st.official_aliases) if st else []
    terms = list(st.search_terms) if st else []
    exclude = list(st.exclude_terms) if st else []
    extra = [Outlet(domain=o["domain"], name=o["name"]) for o in (st.extra_outlets if st else [])]
    place = {
        "presidential": "Federal Government of Nigeria",
        "senate": "Nigerian Senate",
        "house": "Nigerian House of Representatives",
    }.get(meter.scope, f"{meter.state_name} State, Nigeria")
    titles = [
        str(c.get("title", ""))[:120]
        for c in session.scalars(
            select(PromiseSnapshot.content)
            .join(PromiseIndex, PromiseIndex.latest_snapshot_id == PromiseSnapshot.snapshot_id)
            .where(PromiseIndex.meter_id == meter_id, PromiseIndex.present.is_(True))
        )
    ]
    lines = [f"{meter.name} ({place})"]
    if aliases:
        lines.append("Also referred to as: " + "; ".join(aliases))
    if terms:
        lines.append("Useful search terms for this meter: " + "; ".join(terms))
    if exclude:
        lines.append("Exclude results about: " + "; ".join(exclude))
    if extra:
        lines.append(
            "Local outlets for this meter: " + "; ".join(f"{o.name} ({o.domain})" for o in extra)
        )
    lines.append(
        f"All {len(titles)} promises on this meter (context only, to tell them apart; "
        "search ONLY the promises listed below under 'Promises to search now'):"
    )
    lines += [f"  - {t}" for t in titles[:120]]
    known = {o.domain for o in sources.outlets}
    meter_sources = NewsSourcesConfig(
        outlets=(*sources.outlets, *(o for o in extra if o.domain not in known)),
        official_suffixes=sources.official_suffixes,
        nigerian_suffixes=sources.nigerian_suffixes,
        blocked=sources.blocked,
    )
    return "\n".join(lines), meter_sources


def run_news_scout(
    session: Session,
    llm: LLMClient,
    *,
    run_id: uuid.UUID,
    now: datetime,
    cfg: NewsConfig,
    sources: NewsSourcesConfig,
    max_calls: int | None = None,
    meter_id: uuid.UUID | None = None,
    promise_id: uuid.UUID | None = None,
) -> ScoutResult:
    """Search news for the next batch of promises (or just ``promise_id``, one call).
    Caller owns the transaction."""
    result = ScoutResult()
    calls = cfg.max_calls_per_run if max_calls is None else max_calls
    if promise_id is not None:
        calls = 1  # on demand: exactly one call, whatever the daily budget says
    today = now.date()
    candidates = select_candidates(
        session, calls * cfg.batch_size, today, cfg, meter_id, promise_id
    )
    if not candidates:
        return result
    prompt = load_prompt("news_scout")
    contexts: dict[uuid.UUID, tuple[str, NewsSourcesConfig]] = {}

    for n, batch in enumerate(meter_batches(candidates, cfg.batch_size, calls)):
        meter_id = batch[0].meter_id
        if meter_id not in contexts:
            contexts[meter_id] = meter_context(session, meter_id, sources)
        context_text, meter_sources = contexts[meter_id]
        refs = {f"P{i + 1}": c for i, c in enumerate(batch)}
        system, user = prompt.render(
            allowed_domains=allowed_domains_text(meter_sources),
            max_per_promise=str(cfg.max_results_per_promise),
            today=today.isoformat(),
            meter_context=context_text,
            promises=_promise_block(refs),
        )
        result.calls += 1
        try:
            resp = llm.run(
                LLMRequest(
                    task="news_scout",
                    prompt_name=prompt.name,
                    system=system,
                    user=user,
                    schema=RESULT_SCHEMA,
                    tools=("WebSearch",),
                    subject_id=f"meter:{meter_id}:batch:{n}",
                )
            )
        except LLMAuthError as exc:
            result.failed_calls += 1
            result.auth_failed = True
            log.error("news_scout_auth_failed", error=str(exc))
            break
        except LLMError as exc:
            result.failed_calls += 1
            log.warning("news_scout_call_failed", error=str(exc))
            continue

        grounding = {
            u: h.title for h in resp.search_hits if (u := normalize_url(h.url)) is not None
        }
        _store_results(
            session, resp.output, refs, run_id, now, cfg, meter_sources, today, result, grounding
        )
        for c in batch:
            state = session.get(NewsSearchState, c.promise_id)
            if state is None:
                session.add(
                    NewsSearchState(
                        promise_id=c.promise_id, last_searched_at=now, last_run_id=run_id
                    )
                )
            else:
                state.last_searched_at, state.last_run_id = now, run_id
        result.searched += len(batch)
        session.flush()

    log.info(
        "news_scout_done",
        calls=result.calls,
        failed=result.failed_calls,
        searched=result.searched,
        accepted=result.accepted,
        rejected=result.rejected,
    )
    return result


def relevance_of(r: object) -> float:
    """The model's relevance score, 0.0 when missing, non-numeric or not finite."""
    try:
        v = float(r.get("relevance", 0) or 0) if isinstance(r, dict) else 0.0
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) else 0.0


def _txt(value: object, limit: int) -> str:
    """Model output as safe text: NUL removed (Postgres rejects it), length bounded."""
    return ("" if value is None else str(value)).replace("\x00", "")[:limit]


def _store_results(
    session: Session,
    output: dict[str, Any],
    refs: dict[str, Candidate],
    run_id: uuid.UUID,
    now: datetime,
    cfg: NewsConfig,
    sources: NewsSourcesConfig,
    today: date,
    result: ScoutResult,
    grounding: dict[str, str],
) -> None:
    raw_results = output.get("results")
    if not isinstance(raw_results, list):
        return
    known = {
        (pid, url)
        for pid, url in session.execute(
            select(NewsItem.promise_id, NewsItem.url).where(
                NewsItem.promise_id.in_([c.promise_id for c in refs.values()])
            )
        )
    }
    accepted_per_promise: dict[uuid.UUID, int] = defaultdict(int)
    # One story → one promise → one article. Highest relevance wins within the batch;
    # a URL already pending/accepted for any promise on an earlier run is never taken again.
    candidate_urls = {
        normalize_url(str(r.get("url", ""))) for r in raw_results if isinstance(r, dict)
    }
    claimed_urls = set(
        session.scalars(
            select(NewsItem.url).where(
                NewsItem.state.in_(("pending", "accepted")),
                NewsItem.url.in_([u for u in candidate_urls if u]),
            )
        )
    )

    for r in sorted(raw_results, key=relevance_of, reverse=True):
        if not isinstance(r, dict):
            continue
        c = refs.get(str(r.get("promise_ref", "")).strip())
        if c is None:
            result.rejected["unknown_promise_ref"] = (
                result.rejected.get("unknown_promise_ref", 0) + 1
            )
            continue
        url = normalize_url(str(r.get("url", "")))
        if url is None:
            result.rejected["bad_url"] = result.rejected.get("bad_url", 0) + 1
            continue
        if (c.promise_id, url) in known:
            continue  # stored on an earlier run (accepted or rejected): already audited
        known.add((c.promise_id, url))
        published = _parse_date(r.get("published_date"))
        reason = (
            "not_in_search_results"
            if url not in grounding
            else _reject_reason(r, c, url, published, sources, cfg, today)
        )
        if reason is None and url in claimed_urls:
            reason = "same_story_other_promise"
        if reason is None and accepted_per_promise[c.promise_id] >= cfg.max_results_per_promise:
            reason = "over_limit"

        outlet = allowed_outlet(url, sources) or _txt(r.get("outlet"), 128)
        item = NewsItem(
            run_id=run_id,
            promise_id=c.promise_id,
            meter_id=c.meter_id,
            url=url,
            outlet=outlet,
            headline=_txt(r.get("headline"), 500),
            published_date=published,
            summary=_txt(r.get("summary"), 1000),
            development_type=_txt(r.get("development_type"), 64) or None,
            is_concrete=bool(r.get("is_concrete_development")),
            relevance=relevance_of(r),
            search_grounded=url in grounding,
            search_title=_txt(grounding.get(url), 500) or None,
            state="rejected" if reason else "pending",
            reject_reason=reason,
            found_at=now,
        )
        try:  # one malformed result must never roll back the whole stage
            with session.begin_nested():
                session.add(item)
        except (SQLAlchemyError, ValueError) as exc:
            log.warning("news_item_store_failed", url=url, error=type(exc).__name__)
            result.rejected["store_failed"] = result.rejected.get("store_failed", 0) + 1
            continue
        if reason:
            result.rejected[reason] = result.rejected.get(reason, 0) + 1
            continue
        claimed_urls.add(url)
        accepted_per_promise[c.promise_id] += 1
        result.accepted += 1
        result.pending[c.meter_id] = result.pending.get(c.meter_id, 0) + 1
