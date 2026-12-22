"""1v1 Codeforces duels: rooms, quick-match queue and the duel state machine.

Pure functions at the top (no network, no clock: everything takes `now`), so they can be tested
directly. `DuelManager` holds all state in memory and is driven by two loops started in main.py:

* `tick(now)` every half second: countdown -> running, time up, quick-match pairing, clean-up.
* `next_job(now)` in a worker: returns one blocking Codeforces call to make (pick the problems for a
  room, or poll one player's latest submissions). The Codeforces client spaces calls 2 s apart, so
  the worker never goes faster than the API allows, and it backs off when Codeforces errors.

Who solved a problem first is decided by Codeforces' own `creationTimeSeconds`, never by when we
happened to poll. An award is only *final* once the opponent has been polled after the winning
submission and has no earlier submission still being judged (see `problem_winner`).
"""
import logging
import random
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger("uvicorn.error." + __name__)

# ---------- settings ----------

UNRATED_RATING = 1200          # Codeforces rating assumed for a player with no rated contests
WINDOW = 300                   # problems are rated target ± WINDOW
BO3_OFFSETS = (-200, 0, 200)   # best-of-3 aims at three different ratings
RECENT_YEARS = 4               # "recent" contests, preferred when choosing problems
COUNTDOWN = 5                  # seconds between "both ready" and the problems appearing
DURATIONS = (15, 30, 45, 60)   # minutes
AWAY_CLAIM = 120               # an opponent gone this long lets you claim the win
PRESENCE_GRACE = 10            # a polling client counts as connected for this long after a request
VERIFY_SECONDS = 120           # time allowed for the compilation-error identity check
JUDGING_GRACE = 120            # after time's up, wait at most this long for pending verdicts
OUTAGE_GRACE = 600             # ...or this long when Codeforces hasn't answered since then: a win must not be lost
FINAL_MARGIN = 5               # seconds of clock slack between us and Codeforces
QUEUE_TIMEOUT = 20             # a quick-match entry without a heartbeat for this long is dropped
ELO_START, ELO_K = 1500, 32

HANDLE_RE = re.compile(r"^[A-Za-z0-9_.\-]{2,24}$")
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L


# ---------- pure logic ----------

def player_rating(info: dict) -> int:
    """Codeforces rating from a user.info result, or a default for unrated players."""
    return info.get("rating") or UNRATED_RATING


def rating_window(r1: int, r2: int, spread: int = WINDOW) -> dict:
    """Target = the two ratings' average rounded to 100 (kept inside Codeforces' 800..3500)."""
    target = int(round((r1 + r2) / 2 / 100.0)) * 100
    target = min(3500, max(800, target))
    return {"target": target, "lo": max(800, target - spread), "hi": target + spread}


def attempted(subs: list[dict]) -> tuple[set, set]:
    """(problem keys, lower-cased names) of every problem with any submission. Names catch the
    same problem appearing in a parallel Div. 1 and Div. 2 contest under two ids."""
    keys, names = set(), set()
    for s in subs:
        p = s.get("problem", {})
        if "contestId" in p:
            keys.add((p["contestId"], p["index"]))
        if p.get("name"):
            names.add(p["name"].strip().lower())
    return keys, names


def duel_eligible(p: dict) -> bool:
    """Real Codeforces rating, not interactive, not an April Fools / special problem."""
    return (p.get("rating") is not None and p.get("platform", "cf") == "cf"
            and "interactive" not in p["tags"] and "*special" not in p["tags"]
            and "april fools" not in p.get("contest_name", "").lower())


def pick_problems(problems: list[dict], band: dict, n: int, exclude_keys: set, exclude_names: set,
                  now: float, rng: random.Random | None = None, has_statement=None) -> list[dict]:
    """Choose n problems for a duel inside band["lo"]..band["hi"].

    Pools are tried in order of preference: recent contests with a statement CCCoach can show,
    recent contests, any year with a statement, anything. The first pool that can supply n problems
    is used. Best-of-3 aims at target-200, target and target+200, taking the nearest unused rating
    when one is missing, so the three problems have different ratings whenever possible."""
    rng = rng or random.Random()
    has_statement = has_statement or (lambda p: True)
    lo, hi, target = band["lo"], band["hi"], band["target"]
    base = [p for p in problems if duel_eligible(p) and lo <= p["rating"] <= hi
            and (p["contest_id"], p["index"]) not in exclude_keys
            and p["name"].strip().lower() not in exclude_names]
    recent = now - RECENT_YEARS * 365 * 86400
    tiers = [
        [p for p in base if p["contest_start"] >= recent and has_statement(p)],
        [p for p in base if p["contest_start"] >= recent],
        [p for p in base if has_statement(p)],
        base,
    ]
    pool = next((t for t in tiers if len(t) >= n), None)
    if pool is None:
        return []
    by_rating: dict[int, list[dict]] = {}
    for p in pool:
        by_rating.setdefault(p["rating"], []).append(p)
    wanted = [target] if n == 1 else [target + d for d in BO3_OFFSETS][:n]
    chosen, used_ratings, used_keys = [], set(), set()
    for want in wanted:
        free = [r for r in by_rating if r not in used_ratings] or list(by_rating)
        best = min(abs(r - want) for r in free)
        r = rng.choice(sorted(r for r in free if abs(r - want) == best))
        options = [p for p in by_rating[r] if (p["contest_id"], p["index"]) not in used_keys]
        if not options:   # only possible when ratings repeat; fall back to any unused problem
            options = [p for p in pool if (p["contest_id"], p["index"]) not in used_keys]
        p = rng.choice(options)
        chosen.append(p)
        used_ratings.add(p["rating"])
        used_keys.add((p["contest_id"], p["index"]))
    return sorted(chosen, key=lambda p: (p["rating"], p["contest_id"], p["index"]))


def queue_tolerance(waited: float) -> int:
    """Allowed rating gap for quick match: 300, widening by 50 every 10 s after the first 30 s."""
    return WINDOW + 50 * int(max(0.0, waited - 30) // 10)


def pair_queue(entries: list[dict], now: float) -> list[tuple[dict, dict]]:
    """Pair waiting players. entries: {"id", "handle", "rating", "joined"}. The longest-waiting
    player is matched first, with the closest-rated partner inside either player's tolerance."""
    waiting = sorted(entries, key=lambda e: e["joined"])
    taken, pairs = set(), []
    for a in waiting:
        if a["id"] in taken:
            continue
        best = None
        for b in waiting:
            if b["id"] in taken or b["id"] == a["id"] or b["handle"].lower() == a["handle"].lower():
                continue
            gap = abs(a["rating"] - b["rating"])
            if gap > max(queue_tolerance(now - a["joined"]), queue_tolerance(now - b["joined"])):
                continue
            if best is None or gap < abs(a["rating"] - best["rating"]):
                best = b
        if best:
            taken |= {a["id"], best["id"]}
            pairs.append((a, best))
    return pairs


PENDING = {None, "TESTING"}
VERDICT_TEXT = {
    "OK": "Accepted", "WRONG_ANSWER": "Wrong answer", "TIME_LIMIT_EXCEEDED": "Time limit exceeded",
    "MEMORY_LIMIT_EXCEEDED": "Memory limit exceeded", "RUNTIME_ERROR": "Runtime error",
    "IDLENESS_LIMIT_EXCEEDED": "Idleness limit exceeded", "COMPILATION_ERROR": "Compilation error",
    "PRESENTATION_ERROR": "Presentation error", "CHALLENGED": "Hacked", "SKIPPED": "Skipped",
    "FAILED": "Judgement failed", "PARTIAL": "Partial result", "REJECTED": "Rejected",
    "SECURITY_VIOLATED": "Security violated", "CRASHED": "Crashed",
    "INPUT_PREPARATION_CRASHED": "Input preparation crashed",
}
ON_TEST = {"WRONG_ANSWER", "TIME_LIMIT_EXCEEDED", "MEMORY_LIMIT_EXCEEDED", "RUNTIME_ERROR",
           "IDLENESS_LIMIT_EXCEEDED", "PRESENTATION_ERROR"}


def verdict_text(sub: dict) -> tuple[str, str]:
    """("Wrong answer on test 3", "bad"). Kinds: ok, bad, pending."""
    v = sub.get("verdict")
    passed = sub.get("passedTestCount", 0) or 0
    if v is None:
        return "In queue", "pending"
    if v == "TESTING":
        return (f"Running on test {passed + 1}" if passed else "Running"), "pending"
    text = VERDICT_TEXT.get(v, v.replace("_", " ").capitalize())
    if v in ON_TEST:
        text += f" on test {passed + 1}"
    return text, "ok" if v == "OK" else "bad"


def sub_key(s: dict) -> tuple | None:
    p = s.get("problem", {})
    return (p["contestId"], p["index"]) if "contestId" in p else None


def problem_winner(subs: dict[str, list[dict]], key: tuple, start: float, end: float,
                   polled_at: dict[str, float], margin: float = FINAL_MARGIN) -> tuple[str | None, float | None, bool]:
    """Who got the first OK on `key` with start <= creationTimeSeconds <= end.

    subs: handle -> submissions; polled_at: handle -> when we last fetched that handle.
    Returns (handle, time, final). The award is final when every other player has been polled
    after the winning time (so an earlier AC of theirs would have shown up) and has nothing on
    this problem, submitted no later, still waiting for a verdict. Equal seconds: lower id wins."""
    best = None
    for h, lst in subs.items():
        for s in lst:
            t = s.get("creationTimeSeconds", 0)
            if s.get("verdict") == "OK" and sub_key(s) == key and start <= t <= end:
                cand = (t, s.get("id", 0), h)
                if best is None or cand < best:
                    best = cand
    if best is None:
        return None, None, False
    t, sid, winner = best
    for h, lst in subs.items():
        if h == winner:
            continue
        if polled_at.get(h, 0) < t + margin:
            return winner, t, False
        if any(sub_key(s) == key and s.get("verdict") in PENDING and start <= s.get("creationTimeSeconds", 0) <= t
               for s in lst):
            return winner, t, False
    return winner, t, True


def has_pending(subs: dict[str, list[dict]], keys: set, start: float, end: float) -> bool:
    """Any submission on a duel problem made in time that is still being judged?"""
    return any(sub_key(s) in keys and s.get("verdict") in PENDING and start <= s.get("creationTimeSeconds", 0) <= end
               for lst in subs.values() for s in lst)


def tally(awards: dict[tuple, tuple[str, float]], handles: list[str]) -> dict[str, dict]:
    """awards: problem key -> (handle, AC time). Returns handle -> {"solved", "last"}."""
    out = {h: {"solved": 0, "last": None} for h in handles}
    for h, t in awards.values():
        if h in out:
            out[h]["solved"] += 1
            out[h]["last"] = t if out[h]["last"] is None else max(out[h]["last"], t)
    return out


def early_winner(awards: dict, handles: list[str], n: int) -> str | None:
    """Decided before time runs out? 1 problem: whoever solved it. Best of 3: first to 2."""
    need = 1 if n == 1 else 2
    for h, s in tally(awards, handles).items():
        if s["solved"] >= need:
            return h
    return None


def time_up_winner(awards: dict, handles: list[str]) -> str | None:
    """Most solved; a tie goes to the earlier last accepted; otherwise a draw (None)."""
    t = tally(awards, handles)
    a, b = handles
    if t[a]["solved"] != t[b]["solved"]:
        return a if t[a]["solved"] > t[b]["solved"] else b
    if t[a]["solved"] == 0 or t[a]["last"] == t[b]["last"]:
        return None
    return a if t[a]["last"] < t[b]["last"] else b


def elo(ra: float, rb: float, score_a: float, k: int = ELO_K) -> tuple[int, int]:
    """New ratings after one game; score_a is 1 (a won), 0.5 (draw) or 0 (b won)."""
    expected_a = 1 / (1 + 10 ** ((rb - ra) / 400))
    delta = k * (score_a - expected_a)
    return round(ra + delta), round(rb - delta)


def verify_ok(subs: list[dict], key: tuple, issued: float, window: float = VERIFY_SECONDS,
              margin: float = FINAL_MARGIN) -> bool:
    """Identity check: a Compilation error on `key` submitted within `window` seconds of `issued`."""
    return any(s.get("verdict") == "COMPILATION_ERROR" and sub_key(s) == key
               and issued - margin <= s.get("creationTimeSeconds", 0) <= issued + window + margin
               for s in subs)


def new_code(existing) -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if code not in existing:
            return code


# ---------- in-memory state ----------

@dataclass
class Player:
    token: str
    handle: str
    rating: int | None          # Codeforces rating, None when unrated
    rank: str = "unrated"
    avatar: str = ""
    verified: bool = False
    verify: dict | None = None  # {"key": (cid, idx), "name", "issued"} while a check is open
    last_seen: float = 0.0

    @property
    def match_rating(self) -> int:
        return self.rating or UNRATED_RATING

    def public(self) -> dict:
        return {"handle": self.handle, "rating": self.rating, "rank": self.rank,
                "avatar": self.avatar, "verified": self.verified}


@dataclass
class Duel:
    code: str
    n: int = 1
    minutes: int = 30
    hide_ratings: bool = True
    quick: bool = False
    created: float = 0.0
    status: str = "waiting"   # waiting -> preparing -> countdown -> running -> judging -> finished | cancelled
    seats: list = field(default_factory=list)          # Player tokens, at most 2
    seat_players: list = field(default_factory=list)   # Player snapshots (kept if a token expires)
    ready: dict = field(default_factory=dict)          # token -> bool
    band: dict | None = None
    problems: list = field(default_factory=list)       # problem dicts
    start_at: float | None = None
    end_at: float | None = None
    subs: dict = field(default_factory=dict)           # handle -> {submission id: submission}
    polled_at: dict = field(default_factory=dict)      # handle -> time of the last successful poll
    awards: dict = field(default_factory=dict)         # problem key -> (handle, time, final)
    events: list = field(default_factory=list)
    connections: dict = field(default_factory=dict)    # token -> open websockets
    result: dict | None = None
    error: str | None = None
    version: int = 0
    updated: float = 0.0

    def handles(self) -> list[str]:
        return [p.handle for p in self.seat_players]

    def keys(self) -> list[tuple]:
        return [(p["contest_id"], p["index"]) for p in self.problems]


class DuelManager:
    def __init__(self, store, cf, records, rng: random.Random | None = None):
        self.store, self.cf, self.records = store, cf, records
        self.rng = rng or random.Random()
        self.lock = threading.RLock()
        self.players: dict[str, Player] = {}
        self.duels: dict[str, Duel] = {}
        self.queue: dict[str, dict] = {}       # token -> {"id", "handle", "rating", "joined", "seen"}
        self.matched: dict[str, str] = {}      # token -> duel code, for the queue page to pick up
        self.backoff_until = 0.0
        self.backoff = 0.0
        self.preparing: set[str] = set()       # codes whose problem pick is in flight

    # ----- players -----

    def set_player(self, info: dict, token: str | None = None) -> Player:
        """Register a player from a user.info result. The token is reused only for the same handle
        (refreshing rating/avatar, keeping the verified badge); a different handle gets a new token,
        so another tab entering a second handle never takes over this tab's player."""
        with self.lock:
            old = self.players.get(token) if token else None
            same = old is not None and old.handle.lower() == info["handle"].lower()
            token = token if same else secrets.token_urlsafe(18)
            avatar = info.get("titlePhoto") or info.get("avatar") or ""
            if avatar.startswith("//"):
                avatar = "https:" + avatar
            if not avatar.startswith("https://"):
                avatar = ""
            p = Player(token=token, handle=info["handle"], rating=info.get("rating"),
                       rank=info.get("rank", "unrated"), avatar=avatar,
                       verified=same and old.verified, last_seen=time.time())
            self.players[token] = p
            return p

    def player(self, token: str | None) -> Player | None:
        return self.players.get(token) if token else None

    def start_verify(self, p: Player, now: float) -> dict:
        """Pick an easy, old problem for the compilation-error check."""
        pool = [q for q in self.store.problems if q.get("rating") == 800 and duel_eligible(q)] or self.store.problems
        q = self.rng.choice(pool)
        with self.lock:
            p.verify = {"key": (q["contest_id"], q["index"]), "name": q["name"], "issued": now}
        return self.verify_public(p)

    @staticmethod
    def verify_public(p: Player) -> dict | None:
        if not p.verify:
            return None
        cid, idx = p.verify["key"]
        return {"contest_id": cid, "index": idx, "name": p.verify["name"],
                "url": f"https://codeforces.com/contest/{cid}/submit/{idx}",
                "problem_url": f"https://codeforces.com/contest/{cid}/problem/{idx}",
                "deadline": p.verify["issued"] + VERIFY_SECONDS}

    def check_verify(self, p: Player, subs: list[dict]) -> bool:
        with self.lock:
            if p.verify and verify_ok(subs, tuple(p.verify["key"]), p.verify["issued"]):
                p.verified, p.verify = True, None
                for d in self.duels.values():   # refresh the badge in rooms they're already in
                    for i, sp in enumerate(d.seat_players):
                        if sp.token == p.token:
                            d.seat_players[i] = p
                            self._bump(d)
            return p.verified

    # ----- rooms -----

    def create(self, p: Player, n: int, minutes: int, hide_ratings: bool, now: float, quick: bool = False) -> Duel:
        if n not in (1, 3):
            raise ValueError("Choose 1 problem or best of 3")
        if minutes not in DURATIONS:
            raise ValueError(f"Time limit must be one of {DURATIONS} minutes")
        with self.lock:
            d = Duel(code=new_code(self.duels), n=n, minutes=minutes, hide_ratings=hide_ratings,
                     quick=quick, created=now, updated=now)
            self.duels[d.code] = d
            self._seat(d, p, now)
            self._event(d, now, f"{p.handle} opened the room", "info")
            return d

    def _seat(self, d: Duel, p: Player, now: float):
        d.seats.append(p.token)
        d.seat_players.append(p)
        d.ready[p.token] = False
        p.last_seen = now
        if len(d.seat_players) == 2:
            a, b = d.seat_players
            d.band = rating_window(a.match_rating, b.match_rating)
        self._bump(d, now)

    def get(self, code: str) -> Duel | None:
        return self.duels.get((code or "").strip().upper())

    def join(self, d: Duel, p: Player, now: float):
        with self.lock:
            if p.token in d.seats:
                return
            if d.status != "waiting" or len(d.seats) >= 2:
                raise ValueError("This duel already has two players")
            if any(sp.handle.lower() == p.handle.lower() for sp in d.seat_players):
                raise ValueError("You can't duel yourself: use a different handle in the other tab")
            self._seat(d, p, now)
            self._event(d, now, f"{p.handle} joined", "info")

    def set_ready(self, d: Duel, p: Player, ready: bool, now: float):
        with self.lock:
            if p.token not in d.seats or d.status != "waiting":
                raise ValueError("You can't change that now")
            d.ready[p.token] = ready
            d.error = None
            if len(d.seats) == 2 and all(d.ready.get(t) for t in d.seats):
                d.status = "preparing"
            self._bump(d, now)

    def leave(self, d: Duel, p: Player, now: float):
        """Leave a room before it starts. The creator leaving closes the room."""
        with self.lock:
            if p.token not in d.seats or d.status not in ("waiting",):
                raise ValueError("Use Resign once the duel has started")
            i = d.seats.index(p.token)
            if i == 0:
                d.status = "cancelled"
                self._event(d, now, f"{p.handle} closed the room", "info")
            else:
                d.seats.pop(i)
                d.seat_players.pop(i)
                d.ready.pop(p.token, None)
                d.ready = {t: False for t in d.seats}
                d.band = None
                self._event(d, now, f"{p.handle} left", "info")
            self._bump(d, now)

    def resign(self, d: Duel, p: Player, now: float):
        with self.lock:
            if p.token not in d.seats or d.status not in ("countdown", "running", "judging"):
                raise ValueError("There's nothing to resign from")
            other = d.seat_players[1 - d.seats.index(p.token)]
            self._event(d, now, f"{p.handle} resigned", "bad")
            self._finish(d, other.handle, "resign", now)

    def away_since(self, d: Duel, token: str, now: float) -> float | None:
        """When this player was last seen, if they're currently gone; None while present."""
        p = self.players.get(token)
        seen = p.last_seen if p else 0
        if d.connections.get(token, 0) > 0 or now - seen < PRESENCE_GRACE:
            return None
        return seen

    def can_claim(self, d: Duel, token: str, now: float) -> bool:
        if token not in d.seats or d.status not in ("running", "countdown") or len(d.seats) < 2:
            return False
        other = d.seats[1 - d.seats.index(token)]
        gone = self.away_since(d, other, now)
        return gone is not None and now - gone >= AWAY_CLAIM

    def claim(self, d: Duel, p: Player, now: float):
        with self.lock:
            if not self.can_claim(d, p.token, now):
                raise ValueError(f"You can claim the win once your opponent has been away for {AWAY_CLAIM // 60} minutes")
            other = d.seat_players[1 - d.seats.index(p.token)]
            self._event(d, now, f"{other.handle} left; {p.handle} claimed the win", "bad")
            self._finish(d, p.handle, "abandon", now)

    def touch(self, d: Duel | None, token: str | None, now: float):
        """A request or socket message from this player: they're here."""
        p = self.players.get(token) if token else None
        if p:
            p.last_seen = now

    def connect(self, d: Duel, token: str | None, now: float, delta: int):
        """A websocket opened (+1) or closed (-1). Counted for people without a seat too: they may take
        one (or give it up) while the page stays open."""
        if not token:
            return
        with self.lock:
            d.connections[token] = max(0, d.connections.get(token, 0) + delta)
            self.touch(d, token, now)
            if token in d.seats:
                self._bump(d, now)

    # ----- quick match -----

    def queue_join(self, p: Player, now: float):
        with self.lock:
            self.matched.pop(p.token, None)
            self.queue[p.token] = {"id": p.token, "handle": p.handle, "rating": p.match_rating,
                                   "joined": now, "seen": now}

    def queue_leave(self, p: Player):
        with self.lock:
            self.queue.pop(p.token, None)
            self.matched.pop(p.token, None)

    def queue_status(self, p: Player, now: float) -> dict:
        with self.lock:
            if p.token in self.matched:
                return {"status": "matched", "code": self.matched.pop(p.token)}
            e = self.queue.get(p.token)
            if not e:
                return {"status": "idle"}
            e["seen"] = now
            waited = now - e["joined"]
            tol = queue_tolerance(waited)
            return {"status": "waiting", "waited": int(waited), "lo": e["rating"] - tol, "hi": e["rating"] + tol,
                    "in_queue": len(self.queue)}

    def _match(self, now: float):
        for t in [t for t, e in self.queue.items() if now - e["seen"] > QUEUE_TIMEOUT or t not in self.players]:
            self.queue.pop(t)
        for a, b in pair_queue(list(self.queue.values()), now):
            pa, pb = self.players[a["id"]], self.players[b["id"]]
            d = self.create(pa, 1, 30, True, now, quick=True)
            self._seat(d, pb, now)
            self._event(d, now, f"Quick match: {pa.handle} vs {pb.handle}", "info")
            d.ready = {pa.token: True, pb.token: True}
            d.status = "preparing"
            for e in (a, b):
                self.queue.pop(e["id"], None)
                self.matched[e["id"]] = d.code

    # ----- the clock -----

    def tick(self, now: float):
        with self.lock:
            self._match(now)
            for d in list(self.duels.values()):
                if d.status == "countdown" and now >= d.start_at:
                    d.status = "running"
                    self._event(d, d.start_at, "Go! First accepted solution wins the problem", "info")
                    self._bump(d, now)
                elif d.status == "running" and now >= d.end_at:
                    d.status = "judging"
                    self._event(d, d.end_at, "Time's up: waiting for the last verdicts", "info")
                    self._bump(d, now)
                    self._evaluate(d, now)
                elif d.status == "judging":
                    self._evaluate(d, now)
                # forget old rooms (results are in the records already)
                idle = now - d.updated
                if (d.status in ("finished", "cancelled") and idle > 6 * 3600) or (d.status == "waiting" and idle > 3600):
                    del self.duels[d.code]
            for t in [t for t, p in self.players.items() if now - p.last_seen > 24 * 3600]:
                if not any(t in d.seats for d in self.duels.values()):
                    del self.players[t]

    # ----- Codeforces work (blocking, run in a worker thread) -----

    def next_job(self, now: float):
        """The next blocking Codeforces call to make, as a no-argument callable, or None."""
        if now < self.backoff_until:
            return None
        with self.lock:
            for d in self.duels.values():
                if d.status == "preparing" and d.code not in self.preparing:
                    self.preparing.add(d.code)
                    return lambda d=d: self._guard(self.prepare, d)
            best = None
            for d in self.duels.values():
                if d.status not in ("running", "judging"):
                    continue
                for h in d.handles():
                    last = d.polled_at.get(h, 0)
                    if best is None or last < best[0]:
                        best = (last, d, h)
        if best:
            _, d, h = best
            return lambda: self._guard(self.poll, d, h)
        return None

    def _guard(self, fn, *args):
        """Run one Codeforces job; on failure back off exponentially (2 s ... 60 s)."""
        try:
            fn(*args)
            self.backoff = 0.0
        except Exception as e:
            self.backoff = min(60.0, max(2.0, self.backoff * 2))
            self.backoff_until = time.time() + self.backoff
            log.warning("Duel job failed (%s); backing off %.0fs", e, self.backoff)

    def prepare(self, d: Duel, now: float | None = None):
        """Choose the problems (needs both players' full histories), then start the countdown."""
        try:
            handles = d.handles()
            keys, names = set(), set()
            for h in handles:
                k, nm = attempted(self.cf.submissions(h))
                keys |= k
                names |= nm
            now = now or time.time()
            chosen = pick_problems(self.store.problems, d.band, d.n, keys, names, now, self.rng,
                                   has_statement=self.store.has_statement)
            with self.lock:
                if d.status != "preparing":
                    return
                if len(chosen) < d.n:
                    d.status, d.ready = "waiting", {t: False for t in d.seats}
                    d.error = "No unsolved problems in this rating band. Try best of 1, or another opponent."
                else:
                    d.problems = chosen
                    d.status = "countdown"
                    d.start_at = now + COUNTDOWN
                    d.end_at = d.start_at + d.minutes * 60
                    d.subs = {h: {} for h in handles}
                    d.polled_at = {h: 0.0 for h in handles}
                self._bump(d, now)
        except Exception as e:
            with self.lock:
                if d.status == "preparing":
                    d.status, d.ready = "waiting", {t: False for t in d.seats}
                    d.error = f"Couldn't reach Codeforces to choose problems ({str(e)[:120]}). Press Ready to try again."
                    self._bump(d)
            raise
        finally:
            self.preparing.discard(d.code)

    def poll(self, d: Duel, handle: str, now: float | None = None):
        subs = self.cf.recent_submissions(handle)
        now = now or time.time()
        self.apply_subs(d, handle, subs, now)

    def apply_subs(self, d: Duel, handle: str, subs: list[dict], now: float):
        """Merge one player's latest submissions into the duel, add live events, maybe finish it."""
        with self.lock:
            if d.status not in ("running", "judging", "countdown"):
                return
            keys = set(d.keys())
            mine = d.subs.setdefault(handle, {})
            changed = False
            player = next((self.players.get(p.token) for p in d.seat_players if p.handle == handle), None)
            for s in subs:
                if sub_key(s) not in keys or s.get("creationTimeSeconds", 0) < d.start_at:
                    continue
                old = mine.get(s["id"])
                if old is None or old.get("verdict") != s.get("verdict") or old.get("passedTestCount") != s.get("passedTestCount"):
                    mine[s["id"]] = s
                    self._sub_event(d, handle, s)
                    if player and old is None:   # submitting on Codeforces is being here, even with this page closed
                        player.last_seen = max(player.last_seen, min(now, s.get("creationTimeSeconds", 0)))
                    changed = True
            d.polled_at[handle] = now
            self._evaluate(d, now)
            if changed:
                self._bump(d, now)

    def _evaluate(self, d: Duel, now: float):
        if d.status not in ("running", "judging"):
            return
        subs = {h: list(v.values()) for h, v in d.subs.items()}
        end = d.end_at
        awards = {}
        for k in d.keys():
            w, t, final = problem_winner(subs, k, d.start_at, end, d.polled_at)
            if w:
                awards[k] = (w, t, final)
        if awards != d.awards:
            d.awards = awards
            self._bump(d, now)
        handles = d.handles()
        final_awards = {k: (w, t) for k, (w, t, f) in awards.items() if f}
        win = early_winner(final_awards, handles, d.n)
        if win:
            self._finish(d, win, "solved", now)
            return
        if d.status == "judging":
            polled = all(d.polled_at.get(h, 0) >= end + FINAL_MARGIN for h in handles)
            settled = (polled
                       and not has_pending(subs, set(d.keys()), d.start_at, end)
                       and all(f for (_, _, f) in awards.values()))
            if settled or now >= end + (JUDGING_GRACE if polled else OUTAGE_GRACE):
                counted = {k: (w, t) for k, (w, t, f) in awards.items()}
                self._finish(d, time_up_winner(counted, handles), "time", now)

    def _finish(self, d: Duel, winner: str | None, reason: str, now: float):
        if d.status in ("finished", "cancelled"):
            return
        handles = d.handles()
        a, b = d.seat_players
        rated = a.verified and b.verified
        score_a = 0.5 if winner is None else (1.0 if winner == a.handle else 0.0)
        counted = {k: (w, t) for k, (w, t, _) in d.awards.items()}
        t = tally(counted, handles)
        result = {
            "code": d.code, "finished": now, "players": handles, "winner": winner, "reason": reason,
            "score": [t[h]["solved"] for h in handles], "n": d.n, "minutes": d.minutes, "rated": rated,
            "problems": [f"{p['contest_id']}{p['index']}" for p in d.problems],
            "ratings_before": None, "ratings_after": None,
        }
        if rated:
            ra, rb = self.records.rating(a.handle), self.records.rating(b.handle)
            na, nb = elo(ra, rb, score_a)
            result["ratings_before"], result["ratings_after"] = [ra, rb], [na, nb]
        self.records.add(result)
        d.result = result
        d.status = "finished"
        text = "Draw" if winner is None else f"{winner} wins"
        score = result["score"] if winner in (None, handles[0]) else result["score"][::-1]   # the winner's first
        self._event(d, now, f"{text} ({'–'.join(str(x) for x in score)})", "ok")
        self._bump(d, now)

    # ----- events and snapshots -----

    def _event(self, d: Duel, t: float, text: str, kind: str, eid: str | None = None):
        eid = eid or f"e{len(d.events)}-{int(t * 1000)}"
        for e in d.events:
            if e["id"] == eid:
                e.update(text=text, kind=kind)
                return
        d.events.append({"id": eid, "t": t, "text": text, "kind": kind})
        if len(d.events) > 200:
            del d.events[:-200]

    def _sub_event(self, d: Duel, handle: str, s: dict):
        label = "ABC"[d.keys().index(sub_key(s))] if d.n > 1 else ""
        text, kind = verdict_text(s)
        where = f" on {label}" if label else ""
        self._event(d, s.get("creationTimeSeconds", 0), f"{handle}{where}: {text}", kind, eid=f"s{s['id']}")

    def _bump(self, d: Duel, now: float | None = None):
        d.version += 1
        d.updated = now or time.time()

    def snapshot(self, d: Duel, token: str | None, now: float) -> dict:
        """Everything one viewer needs to draw the room. Problems stay hidden until the start."""
        with self.lock:
            me = d.seats.index(token) if token in d.seats else None
            show = d.status in ("running", "judging", "finished") or (d.status == "cancelled" and d.problems)
            reveal = d.status == "finished" or not d.hide_ratings
            handles = d.handles()
            counted = {k: (w, t) for k, (w, t, _) in d.awards.items()}
            score = tally(counted, handles)
            players = []
            for i, p in enumerate(d.seat_players):
                away = self.away_since(d, p.token, now) if d.status not in ("finished", "cancelled") else None
                players.append({**p.public(), "ready": d.ready.get(p.token, False), "connected": away is None,
                                "away_since": away, "solved": score[p.handle]["solved"],
                                "duel_rating": self.records.rating(p.handle)})
            problems = []
            if show:
                for i, p in enumerate(d.problems):
                    k = (p["contest_id"], p["index"])
                    w = d.awards.get(k)
                    problems.append({
                        "label": "ABC"[i], "name": p["name"], "contest_id": p["contest_id"], "index": p["index"],
                        "rating": p["rating"] if reveal else None,
                        "url": f"https://codeforces.com/contest/{p['contest_id']}/problem/{p['index']}",
                        "submit_url": f"https://codeforces.com/contest/{p['contest_id']}/submit/{p['index']}",
                        "solve_url": f"/problem/{p['contest_id']}/{p['index']}",
                        "winner": w[0] if w else None, "final": bool(w and w[2]),
                    })
            return {
                "code": d.code, "status": d.status, "version": d.version, "n": d.n, "minutes": d.minutes,
                "hide_ratings": d.hide_ratings, "quick": d.quick, "band": d.band, "players": players, "me": me,
                "problems": problems, "start_at": d.start_at, "end_at": d.end_at, "server_now": now,
                "events": sorted(d.events, key=lambda e: e["t"])[-80:], "result": d.result, "error": d.error,
                "rated": len(d.seat_players) == 2 and all(p.verified for p in d.seat_players),
                "can_claim": token is not None and self.can_claim(d, token, now),
                "away_claim": AWAY_CLAIM, "countdown": COUNTDOWN,
            }
