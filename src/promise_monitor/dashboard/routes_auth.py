from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from promise_monitor import access
from promise_monitor.access import AccessError
from promise_monitor.dashboard.core import (
    EMAIL_FAILS,
    IP_FAILS,
    MAX_FAILS,
    RedirectError,
    current_user,
    db,
    field_str,
    flash,
    form,
    get_ctx,
    page,
    start_session,
)
from promise_monitor.db.models import User
from promise_monitor.logging_setup import get_logger

log = get_logger(__name__)
router = APIRouter()


@router.get("/", include_in_schema=False)
def root() -> Response:
    return RedirectResponse("/overview", status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> Response:
    if request.query_params.get("csrf"):
        flash(request, "err", "Your session expired. Please try again.")
    return page(request, "login.html", None, {})


@router.post("/login")
async def login(request: Request, s: Session = Depends(db)) -> Response:
    ctx = get_ctx(request)
    data = await form(request)
    email = field_str(data, "email").strip().lower()
    client = request.client.host if request.client else "?"
    now_t = time.monotonic()
    keys = (
        (f"pair:{email}|{client}", MAX_FAILS),  # one source, one account
        (f"ip:{client}", IP_FAILS),  # one source, many accounts
        (f"email:{email}", EMAIL_FAILS),  # many sources, one account
    )
    if any(ctx.throttle.locked(k, now_t, limit) for k, limit in keys):
        flash(request, "err", "Too many failed attempts. Try again in 15 minutes.")
        return RedirectResponse("/login", status_code=303)
    user = access.authenticate(s, email, field_str(data, "password"))
    if user is None:
        for k, _limit in keys:
            ctx.throttle.fail(k, now_t)
        log.warning("dashboard_login_failed")
        known = s.scalars(select(User).where(User.email == email)).first()
        access.audit(
            s,
            None,
            "user.login_failed",
            "user",
            known.user_id if known else None,
            ctx.clock(),
            after={"email": email[:120], "ip": client[:64]},
        )
        s.commit()
        flash(request, "err", "Wrong email or password.")
        return RedirectResponse("/login", status_code=303)
    ctx.throttle.clear(f"pair:{email}|{client}")
    start_session(request, user)
    user.last_login_at = ctx.clock()
    access.audit(s, user, "user.login", "user", user.user_id, ctx.clock())
    s.commit()
    return RedirectResponse("/overview", status_code=303)


@router.post("/logout")
async def logout(request: Request, s: Session = Depends(db)) -> Response:
    await form(request)
    try:
        user = current_user(request, s)
    except RedirectError:
        user = None  # already invalid: nothing to revoke
    if user is not None:
        # Revoke server-side too: a copy of this cookie must not outlive the logout.
        user.session_epoch = (user.session_epoch or 0) + 1
        s.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/account/password", response_class=HTMLResponse)
def password_page(request: Request, user: User = Depends(current_user)) -> Response:
    return page(
        request, "password.html", user, {"nav": "account", "min_len": access.MIN_PASSWORD_LEN}
    )


@router.post("/account/password")
async def change_password(
    request: Request, user: User = Depends(current_user), s: Session = Depends(db)
) -> Response:
    ctx = get_ctx(request)
    data = await form(request)
    me = s.get(User, user.user_id)
    assert me is not None
    current, new, again = (
        field_str(data, "current"),
        field_str(data, "new"),
        field_str(data, "again"),
    )
    key, now_t = f"pw:{me.user_id}", time.monotonic()
    if ctx.throttle.locked(key, now_t):
        flash(request, "err", "Too many wrong attempts. Try again in 15 minutes.")
    elif not access.verify_password(current, me.password_hash):
        ctx.throttle.fail(key, now_t)
        flash(request, "err", "Current password is wrong.")
    elif new != again:
        flash(request, "err", "The new passwords don't match.")
    elif new == current:
        flash(request, "err", "Choose a password different from the current one.")
    else:
        try:
            me.password_hash = access.hash_password(new)
        except AccessError as exc:
            flash(request, "err", str(exc))
            return RedirectResponse("/account/password", status_code=303)
        me.must_change_password = False
        access.audit(s, me, "user.password", "user", me.user_id, ctx.clock())
        s.commit()
        ctx.throttle.clear(key)
        start_session(request, me)  # this session stays; every other one ends
        flash(request, "ok", "Password changed.")
        return RedirectResponse("/overview", status_code=303)
    return RedirectResponse("/account/password", status_code=303)
