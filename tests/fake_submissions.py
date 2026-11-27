"""A fake Promise Tracker agent-updates backend (PRD §8d contract), via httpx.MockTransport.

Behaves like docs/integrations/promisetracker-submissions.md: bearer tokens scoped to meter
ids, idempotent publish (live at once), GET status, DELETE to unpublish (own token only),
401/403/404/409/422. Ratings as on Promise Tracker: every update records ``status``; the
promise's rating follows it; ``previous_status`` must match the live rating (409
``rating_moved``); a re-rate needs scope ``updates:rate``; unpublishing a re-rating update
restores ``previous_status`` unless a later update rated the promise. ``editor_unpublish`` /
``editor_edit`` simulate Promise Tracker editors. Records every request for assertions.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import HttpUrl

from promise_monitor.config import AppConfig

BASE = "https://pt.test/api/v1/promise-tracker/agent-updates"


@dataclass
class FakeToken:
    meter_ids: list[str]
    email: str = "amina@x.ng"  # the Promise Tracker account the key belongs to
    token_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    holder_name: str = "Test Coordinator"
    scopes: list[str] = field(default_factory=lambda: ["updates:publish"])
    expires_at: str | None = "2027-02-17T00:00:00+00:00"
    revoked: bool = False


@dataclass
class FakeSubmissionBackend:
    tokens: dict[str, FakeToken] = field(default_factory=dict)
    promise_meters: dict[str, str] = field(default_factory=dict)  # promise_id → meter_id
    ratings: dict[str, str] = field(default_factory=dict)  # promise_id → public rating
    updates: dict[str, dict[str, Any]] = field(default_factory=dict)  # update_id → record
    by_key: dict[str, str] = field(default_factory=dict)  # idempotency key → update id
    requests: list[httpx.Request] = field(default_factory=list)
    fail_next: list[int] = field(default_factory=list)  # status codes to return before working

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def editor_unpublish(self, update_id: str, note: str) -> None:
        upd = self.updates[update_id]
        upd.update(state="unpublished", unpublished_by="editor", note=note)
        self._restore(upd)

    def editor_edit(self, update_id: str, *, status: str | None = None) -> None:
        upd = self.updates[update_id]
        upd["edited_at"] = "2026-11-22T10:00:00+00:00"
        if status:
            upd["status"] = status
            self.ratings[upd["promise_id"]] = status

    def rating(self, promise_id: str) -> str:
        return self.ratings.get(promise_id, "in_the_works")

    def _restore(self, upd: dict[str, Any]) -> None:
        """A re-rating update taken down: its previous rating returns, unless a later live
        update on the promise rated it since."""
        later = [
            u
            for u in self.updates.values()
            if u["promise_id"] == upd["promise_id"]
            and u["state"] == "published"
            and u["seq"] > upd["seq"]
        ]
        if not later and upd["status"] != upd["previous_status"]:
            self.ratings[upd["promise_id"]] = upd["previous_status"]

    # ------------------------------------------------------------------ handler

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_next:
            return _env(self.fail_next.pop(0), None, "temporary failure")
        auth = request.headers.get("authorization", "")
        tok = self.tokens.get(auth.removeprefix("Bearer ")) if auth.startswith("Bearer ") else None
        if tok is None or tok.revoked:
            return _env(401, None, "invalid token")
        path = request.url.path.removeprefix(httpx.URL(BASE).path)
        if request.method == "GET" and path == "/whoami":
            return _env(
                200,
                {
                    "token_id": tok.token_id,
                    "holder_name": tok.holder_name,
                    "email": tok.email,
                    "meter_ids": tok.meter_ids,
                    "scopes": tok.scopes,
                    "expires_at": tok.expires_at,
                },
            )
        if request.method == "POST" and path in ("", "/"):
            return self._publish(request, tok)
        if request.method in ("GET", "DELETE") and path.startswith("/"):
            upd = self.updates.get(path[1:])
            if upd is None or upd["token_id"] != tok.token_id:
                return _env(404, None, "not found")
            if request.method == "DELETE" and upd["state"] == "published":
                upd.update(state="unpublished", unpublished_by="token")
                self._restore(upd)
            return _env(200, self._status(upd))
        return _env(404, None, "no route")

    def _publish(self, request: httpx.Request, tok: FakeToken) -> httpx.Response:
        body = json.loads(request.content)
        if "updates:publish" not in tok.scopes:
            return _env(403, None, "missing scope")
        if body.get("meter_id") not in tok.meter_ids:
            return _env(403, None, "meter not in token scope")
        if self.promise_meters.get(body.get("promise_id", "")) != body["meter_id"]:
            return _env(
                422,
                {"errors": [{"field": "promise_id", "message": "not on this meter"}]},
                "invalid",
            )
        if set(body) & {"last_published_status", "rating"}:
            return _env(422, {"errors": [{"field": "rating", "message": "use status"}]})
        key = request.headers.get("idempotency-key", "")
        if key in self.by_key:
            upd = self.updates[self.by_key[key]]
            if upd["payload"] != body:
                return _env(
                    409, {"code": "idempotency_conflict"}, "key reused with a different payload"
                )
            return _env(200, self._receipt(upd), "existing")
        new, prev, pid = body.get("status"), body.get("previous_status"), body["promise_id"]
        if new not in STATUSES or prev not in STATUSES:
            return _env(422, {"errors": [{"field": "status", "message": "invalid rating"}]})
        if prev != self.rating(pid):
            return _env(
                409,
                {"code": "rating_moved", "current_status": self.rating(pid)},
                "rating moved",
            )
        if new != prev and "updates:rate" not in tok.scopes:
            return _env(403, None, "this token can't change ratings")
        uid = str(uuid.uuid4())
        upd = {
            "update_id": uid,
            "state": "published",
            "unpublished_by": None,
            "note": None,
            "published_at": "2026-11-20T09:00:00+00:00",
            "public_url": f"https://promisetracker.ng/blog/{body['promise_id']}",
            "payload": body,
            "token_id": tok.token_id,
            "promise_id": pid,
            "status": new,
            "previous_status": prev,
            "edited_at": None,
            "seq": len(self.updates),
        }
        self.updates[uid] = upd
        self.ratings[pid] = new
        if key:
            self.by_key[key] = uid
        return _env(201, self._receipt(upd), "published")

    def _receipt(self, upd: dict[str, Any]) -> dict[str, Any]:
        out = {k: upd[k] for k in ("update_id", "state", "public_url", "published_at")}
        out["promise_status"] = self.rating(upd["promise_id"])
        return out

    def _status(self, upd: dict[str, Any]) -> dict[str, Any]:
        out = {k: upd[k] for k in ("update_id", "state", "unpublished_by", "note", "status")}
        out["edited_at"] = upd["edited_at"]
        out["promise_status"] = self.rating(upd["promise_id"])
        out["updated_at"] = "2026-11-21T09:00:00+00:00"
        return out


STATUSES = {"kept", "broken", "stalled", "in_the_works", "compromised", "not_yet_rated"}


def _env(status: int, data: Any, message: str = "ok") -> httpx.Response:
    return httpx.Response(
        status,
        json={"success": 200 <= status < 300, "data": data, "message": message},
        headers={"content-type": "application/json"},
    )


def with_submissions(cfg: AppConfig, *, enabled: bool = True) -> AppConfig:
    """``cfg`` pointed at the fake backend, with the P12 switch set."""
    t = cfg.tunables
    sub = t.submissions.model_copy(update={"base_url": HttpUrl(BASE), "enabled": enabled})
    return cfg.model_copy(update={"tunables": t.model_copy(update={"submissions": sub})})
