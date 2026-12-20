"""Duel pages, JSON API and WebSocket. State lives in `app.state.duels` (a DuelManager).

Identity: POST /api/duels/me validates a Codeforces handle and returns a random token, also set as
the `duel_token` cookie. Pages send the token back in an `X-Duel-Token` header (kept per browser
tab in sessionStorage), falling back to the cookie, so two tabs of one browser can be two players.
"""
import asyncio
import logging
import time

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .ai import RateLimiter
from .codeforces import CodeforcesError
from .duel_records import ago
from .duels import DURATIONS, HANDLE_RE, DuelManager

log = logging.getLogger("uvicorn.error." + __name__)

COOKIE = "duel_token"


class MeRequest(BaseModel):
    handle: str = Field(max_length=40)


class CreateRequest(BaseModel):
    n: int = 1
    minutes: int = 30
    hide_ratings: bool = True


async def run_engine(m: DuelManager):
    """Two loops on the event loop: the clock, and a worker making one Codeforces call at a time
    (in a thread, so the slow, rate-limited call never blocks requests)."""
    async def clock():
        while True:
            try:
                m.tick(time.time())
            except Exception:
                log.exception("Duel tick failed")
            await asyncio.sleep(0.5)

    async def worker():
        while True:
            job = m.next_job(time.time())
            if job is None:
                await asyncio.sleep(0.5)
            else:
                await asyncio.to_thread(job)

    await asyncio.gather(clock(), worker())


def add_duel_routes(app: FastAPI, page):
    limiter = RateLimiter(limit=10, window=60)
    check_limiter = RateLimiter(limit=20, window=60)

    def mgr() -> DuelManager:
        return app.state.duels

    def token_of(request: Request) -> str | None:
        return request.headers.get("x-duel-token") or request.cookies.get(COOKIE)

    def me(request: Request, required: bool = True):
        p = mgr().player(token_of(request))
        if p is None and required:
            raise HTTPException(401, "Enter your Codeforces handle first")
        if p:
            p.last_seen = time.time()
        return p

    def ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    def duel_or_404(code: str):
        d = mgr().get(code)
        if d is None:
            raise HTTPException(404, "No duel with that code. It may have expired.")
        return d

    def do(fn, *args):
        try:
            return fn(*args)
        except ValueError as e:
            raise HTTPException(400, str(e))

    def cf_call(fn, *args):
        try:
            return fn(*args)
        except CodeforcesError as e:
            if "not found" in str(e).lower():
                raise HTTPException(404, "No Codeforces user with that handle. Check the spelling.")
            raise HTTPException(502, f"Codeforces didn't answer ({e}). Try again in a minute.")
        except Exception as e:
            raise HTTPException(502, f"Couldn't reach Codeforces ({type(e).__name__}). Try again in a minute.")

    def me_view(p):
        if p is None:
            return {"player": None}
        recs = mgr().records
        return {"player": {**p.public(), "duel_rating": recs.rating(p.handle)},
                "verify": mgr().verify_public(p) if not p.verified else None}

    # ---------- pages ----------

    @app.get("/duels", response_class=HTMLResponse)
    def duels_page(request: Request, join: str = ""):
        recs = mgr().records
        now = time.time()
        recent = [{**r, "ago": ago(r["finished"], now)} for r in recs.history(None, 10)]
        return page(request, "duels.html", durations=DURATIONS, leaderboard=recs.leaderboard(10),
                    recent=recent, join_code=join.strip().upper()[:8])

    @app.get("/duels/{code}", response_class=HTMLResponse)
    def duel_page(request: Request, code: str):
        d = duel_or_404(code)
        return page(request, "duel.html", code=d.code)

    # ---------- identity ----------

    @app.get("/api/duels/me")
    def api_me(request: Request):
        p = me(request, required=False)
        # the token lets the page pin this tab to its player (see the module docstring)
        return {**me_view(p), "token": p.token if p else None}

    @app.post("/api/duels/me")
    def api_set_me(req: MeRequest, request: Request):
        handle = req.handle.strip()
        if not HANDLE_RE.match(handle):
            raise HTTPException(400, "That doesn't look like a Codeforces handle")
        if not limiter.allow(f"me:{ip(request)}"):
            raise HTTPException(429, "Too many tries, wait a minute")
        info = cf_call(app.state.cf.user_info, handle)
        p = mgr().set_player(info, token_of(request))
        body = {**me_view(p), "token": p.token}
        resp = JSONResponse(body)
        resp.set_cookie(COOKIE, p.token, httponly=True, samesite="lax", secure=request.url.scheme == "https")
        resp.set_cookie("duel_handle", p.handle, max_age=30 * 86400, samesite="lax")
        return resp

    @app.delete("/api/duels/me")
    def api_forget_me(request: Request):
        p = me(request, required=False)
        if p:
            mgr().queue_leave(p)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE)
        return resp

    @app.post("/api/duels/verify")
    def api_verify_start(request: Request):
        p = me(request)
        if p.verified:
            return {"verified": True}
        return {"verified": False, "verify": mgr().start_verify(p, time.time())}

    @app.post("/api/duels/verify/check")
    def api_verify_check(request: Request):
        p = me(request)
        if p.verified:
            return {"verified": True}
        if not p.verify:
            raise HTTPException(400, "Start the check first")
        if not check_limiter.allow(f"check:{ip(request)}"):
            raise HTTPException(429, "Too many checks, wait a minute")
        subs = cf_call(app.state.cf.recent_submissions, p.handle, 20)
        ok = mgr().check_verify(p, subs)
        return {"verified": ok, "verify": mgr().verify_public(p),
                "message": None if ok else "No compilation error on that problem yet. Codeforces can take a few seconds."}

    # ---------- history (before /api/duels/{code}) ----------

    @app.get("/api/duels/history")
    def api_history(handle: str = "", limit: int = 20):
        recs = mgr().records
        now = time.time()
        rows = recs.history(handle.strip() or None, min(max(limit, 1), 100))
        return {"handle": handle, "duel_rating": recs.rating(handle) if handle else None,
                "results": [{**r, "ago": ago(r["finished"], now)} for r in rows]}

    # ---------- quick match ----------

    @app.post("/api/duels/queue")
    def api_queue_join(request: Request):
        p = me(request)
        mgr().queue_join(p, time.time())
        return mgr().queue_status(p, time.time())

    @app.get("/api/duels/queue")
    def api_queue_status(request: Request):
        return mgr().queue_status(me(request), time.time())

    @app.delete("/api/duels/queue")
    def api_queue_leave(request: Request):
        mgr().queue_leave(me(request))
        return {"status": "idle"}

    # ---------- rooms ----------

    @app.post("/api/duels")
    def api_create(req: CreateRequest, request: Request):
        p = me(request)
        if not limiter.allow(f"create:{ip(request)}"):
            raise HTTPException(429, "Too many rooms, wait a minute")
        d = do(mgr().create, p, req.n, req.minutes, req.hide_ratings, time.time())
        return {"code": d.code, "url": f"/duels/{d.code}"}

    @app.get("/api/duels/{code}")
    def api_duel(code: str, request: Request):
        d = duel_or_404(code)
        token = token_of(request)
        mgr().touch(d, token, time.time())
        return mgr().snapshot(d, token, time.time())

    @app.post("/api/duels/{code}/{action}")
    def api_action(code: str, action: str, request: Request):
        d = duel_or_404(code)
        p = me(request)
        m, now = mgr(), time.time()
        actions = {
            "join": lambda: m.join(d, p, now),
            "ready": lambda: m.set_ready(d, p, True, now),
            "unready": lambda: m.set_ready(d, p, False, now),
            "leave": lambda: m.leave(d, p, now),
            "resign": lambda: m.resign(d, p, now),
            "claim": lambda: m.claim(d, p, now),
        }
        if action not in actions:
            raise HTTPException(404, "Unknown action")
        do(actions[action])
        return m.snapshot(d, p.token, now)

    @app.websocket("/ws/duels/{code}")
    async def duel_ws(ws: WebSocket, code: str):
        """Pushes the room's state whenever it changes (and every few seconds anyway). The first
        message from the page may carry the tab's token: {"type": "hello", "token": ...}."""
        m = mgr()
        d = m.get(code)
        await ws.accept()
        if d is None:
            await ws.close(code=4404)
            return
        token = ws.cookies.get(COOKIE)
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=5)
            if isinstance(hello, dict) and hello.get("token"):
                token = str(hello["token"])[:64]
        except asyncio.TimeoutError:
            pass
        except (WebSocketDisconnect, ValueError, RuntimeError):
            return
        m.connect(d, token, time.time(), +1)

        async def receive():
            while True:   # only pings; any message means the player is still here
                await ws.receive_text()
                m.touch(d, token, time.time())

        recv = asyncio.create_task(receive())
        sent, sent_at = -1, 0.0
        try:
            while not recv.done():
                now = time.time()
                if d.version != sent or now - sent_at > 5:
                    sent, sent_at = d.version, now
                    await ws.send_json({"type": "state", "state": m.snapshot(d, token, now)})
                await asyncio.wait({recv}, timeout=0.4)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            recv.cancel()
            m.connect(d, token, time.time(), -1)
