"""Evidence page: news the agent found, waiting for a coordinator's Accept/Reject (PRD §3.9).

Accept → ``evidence.accept`` + the ``write_update`` job (the agent drafts a ≤100-word update);
Reject → ``evidence.reject``. Coordinators only see and act on their assigned meters (404).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from promise_monitor import evidence, jobs
from promise_monitor.access import AccessError
from promise_monitor.dashboard.core import (
    NotFoundError,
    current_user,
    db,
    field_str,
    flash,
    form,
    get_ctx,
    page,
    safe_back,
    to_uuid,
    visible,
    visible_meter,
)
from promise_monitor.db.models import (
    Article,
    ArticleGroup,
    ChangeEvent,
    Job,
    Meter,
    NewsItem,
    PromiseSnapshot,
    User,
)

router = APIRouter()


def _titles(s: Session, promise_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    out: dict[uuid.UUID, str] = {}
    for pid, title in s.execute(
        select(PromiseSnapshot.promise_id, PromiseSnapshot.title)
        .where(PromiseSnapshot.promise_id.in_(promise_ids))
        .order_by(PromiseSnapshot.snapshot_id)
    ):
        out[pid] = title  # last one wins = latest
    return out


@router.get("/evidence", response_class=HTMLResponse)
def evidence_page(
    request: Request, user: User = Depends(current_user), s: Session = Depends(db)
) -> Response:
    ctx = get_ctx(request)
    vis = visible(s, user, ctx)
    meter_q = request.query_params.get("meter", "")
    pq = select(NewsItem).where(NewsItem.state == "pending")
    aq = select(NewsItem).where(NewsItem.state == "accepted")
    if vis is not None:
        pq, aq = pq.where(NewsItem.meter_id.in_(vis)), aq.where(NewsItem.meter_id.in_(vis))
    if meter_q:
        mid = visible_meter(s, user, ctx, to_uuid(meter_q)).id  # 404 if not theirs
        pq, aq = pq.where(NewsItem.meter_id == mid), aq.where(NewsItem.meter_id == mid)
    pending = list(
        s.scalars(pq.order_by(NewsItem.published_date.desc(), NewsItem.id.desc()).limit(300))
    )
    accepted = list(s.scalars(aq.order_by(NewsItem.decided_at.desc().nulls_last()).limit(20)))
    meters = {m.id: m for m in s.scalars(select(Meter))}
    titles = _titles(s, {n.promise_id for n in pending + accepted})

    # pending, grouped: meter (priority order) → promise → items
    grouped: dict[uuid.UUID, dict[uuid.UUID, list[NewsItem]]] = {}
    for n in pending:
        grouped.setdefault(n.meter_id, {}).setdefault(n.promise_id, []).append(n)
    sections = [
        {"meter": meters[mid], "promises": list(by_promise.items())}
        for mid, by_promise in sorted(
            grouped.items(), key=lambda kv: (meters[kv[0]].priority_rank, meters[kv[0]].name)
        )
    ]

    # what happened to recently accepted items
    events = {
        e.news_item_id: e
        for e in s.scalars(
            select(ChangeEvent).where(ChangeEvent.news_item_id.in_([n.id for n in accepted]))
        )
    }
    gids = [e.article_group_id for e in events.values() if e.article_group_id]
    groups = {
        g.group_id: g
        for g in s.scalars(select(ArticleGroup).where(ArticleGroup.group_id.in_(gids)))
    }
    arts = {
        a.article_group_id: a
        for a in s.scalars(select(Article).where(Article.article_group_id.in_(gids)))
    }
    jobs_by = {
        j.target: j
        for j in s.scalars(
            select(Job)
            .where(Job.kind == "write_update", Job.target.in_([str(g) for g in gids]))
            .order_by(Job.created_at)
        )
    }
    recent: list[dict[str, Any]] = []
    working = False
    for n in accepted:
        ev = events.get(n.id)
        gid = ev.article_group_id if ev else None
        job = jobs_by.get(str(gid)) if gid else None
        working = working or (job is not None and job.state in ("queued", "running"))
        recent.append(
            {
                "n": n,
                "title": titles.get(n.promise_id, ""),
                "group": groups.get(gid) if gid else None,
                "article": arts.get(gid) if gid else None,
                "job": job,
            }
        )
    visible_meters = [m for m in meters.values() if vis is None or m.id in vis]
    return page(
        request,
        "evidence.html",
        user,
        {
            "nav": "evidence",
            "sections": sections,
            "pending_count": len(pending),
            "titles": titles,
            "recent": recent,
            "working": working,
            "meter_q": meter_q,
            "meter_options": sorted(visible_meters, key=lambda m: (m.priority_rank, m.name)),
            "back": "/evidence" + (f"?meter={meter_q}" if meter_q else ""),
        },
    )


@router.post("/evidence/{item_id}")
async def evidence_action(
    item_id: str, request: Request, user: User = Depends(current_user), s: Session = Depends(db)
) -> Response:
    ctx = get_ctx(request)
    data = await form(request)
    try:
        nid = int(item_id)
    except ValueError as exc:
        raise NotFoundError from exc
    item = s.get(NewsItem, nid)
    if item is None:
        raise NotFoundError
    visible_meter(s, user, ctx, item.meter_id)  # 404 for meters the user can't see
    back = safe_back(field_str(data, "back"), "/evidence")
    action = field_str(data, "action")
    note = field_str(data, "note")
    try:
        if action == "reject":
            evidence.reject(s, nid, actor=user, now=ctx.clock(), note=note)
            s.commit()
            flash(request, "ok", "Rejected: this article won't be suggested again.")
            return RedirectResponse(back, status_code=303)
        if action != "accept":
            raise AccessError("unknown action")
        group_id = evidence.accept(s, nid, actor=user, now=ctx.clock(), note=note)
        s.commit()
    except AccessError as exc:
        s.rollback()
        flash(request, "err", str(exc))
        return RedirectResponse(back, status_code=303)
    try:
        jobs.start_job(
            ctx.factory,
            kind="write_update",
            target=str(group_id),
            actor=user,
            now=ctx.clock(),
            launcher=ctx.launcher,
            wait=ctx.jobs_wait,
        )
        flash(
            request,
            "ok",
            "Accepted. Claude is writing the update (under 100 words); it appears under "
            "'Recently accepted' and in Drafts in a minute or two.",
        )
    except AccessError as exc:
        flash(request, "err", f"Accepted, but writing could not start now ({exc}).")
    return RedirectResponse(back, status_code=303)


@router.post("/evidence/retry/{group_id}")
async def retry_write(
    group_id: str, request: Request, user: User = Depends(current_user), s: Session = Depends(db)
) -> Response:
    """Try writing again after a failed job (e.g. Claude was unavailable)."""
    ctx = get_ctx(request)
    data = await form(request)
    group = s.get(ArticleGroup, to_uuid(group_id))
    if group is None:
        raise NotFoundError
    visible_meter(s, user, ctx, group.meter_id)
    back = safe_back(field_str(data, "back"), "/evidence")
    if group.state not in ("queued", "verified"):
        flash(request, "err", "This update is already written (or closed).")
        return RedirectResponse(back, status_code=303)
    try:
        jobs.start_job(
            ctx.factory,
            kind="write_update",
            target=str(group.group_id),
            actor=user,
            now=ctx.clock(),
            launcher=ctx.launcher,
            wait=ctx.jobs_wait,
        )
        flash(request, "ok", "Writing again; this takes a minute or two.")
    except AccessError as exc:
        flash(request, "err", str(exc))
    return RedirectResponse(back, status_code=303)
