"""Duel results and duel ratings.

Everything lives in memory (`DuelRecords`). With DATABASE_URL set, results and ratings are also
written to two small Postgres tables and read back at startup, so they survive a Render restart.
Database work happens in background threads: a slow or paused database never blocks a duel.
"""
import logging
import threading
import time
from contextlib import contextmanager

from .duels import ELO_START

log = logging.getLogger("uvicorn.error." + __name__)

CREATE_TABLES = """
CREATE TABLE IF NOT EXISTS cccoach_duel_ratings (
    handle_key text PRIMARY KEY,
    handle     text NOT NULL,
    rating     integer NOT NULL,
    games      integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS cccoach_duels (
    id          bigserial PRIMARY KEY,
    code        text NOT NULL,
    finished_at double precision NOT NULL,
    player_a    text NOT NULL,
    player_b    text NOT NULL,
    winner      text,
    reason      text NOT NULL,
    score_a     integer NOT NULL,
    score_b     integer NOT NULL,
    n           integer NOT NULL,
    minutes     integer NOT NULL,
    rated       boolean NOT NULL,
    problems    text NOT NULL,
    rating_a_before integer, rating_b_before integer,
    rating_a_after  integer, rating_b_after  integer
)"""

HISTORY_KEEP = 2000   # results kept in memory


class DuelRecords:
    """Ratings (handle -> {"handle", "rating", "games"}) and finished duels, newest last."""

    def __init__(self, open_db=None):
        """open_db: optional no-argument callable returning a database backend. It is called in a
        background thread (connecting can take seconds); until then, and if it fails, memory only."""
        self.db = None
        self.lock = threading.Lock()
        self.ratings: dict[str, dict] = {}
        self.results: list[dict] = []
        self.loaded = threading.Event()
        if open_db is None:
            self.loaded.set()
        else:
            threading.Thread(target=self._load, args=(open_db,), daemon=True, name="duel-records-load").start()

    def _load(self, open_db):
        try:
            db = open_db()
            ratings, results = db.load()
            with self.lock:
                for k, v in ratings.items():
                    self.ratings.setdefault(k, v)
                self.results = sorted(results + self.results, key=lambda r: r["finished"])[-HISTORY_KEEP:]
            self.db = db
            log.info("Duel records loaded: %d ratings, %d results", len(ratings), len(results))
        except Exception as e:
            log.warning("Duel database unavailable (%s); keeping duel results in memory", _first_line(e))
        self.loaded.set()

    def rating(self, handle: str) -> int:
        r = self.ratings.get(handle.lower())
        return r["rating"] if r else ELO_START

    def add(self, result: dict):
        """Record a finished duel; a rated one also updates both players' duel ratings."""
        changed = []
        with self.lock:
            self.results.append(result)
            del self.results[:-HISTORY_KEEP]
            if result.get("rated") and result.get("ratings_after"):
                for h, r in zip(result["players"], result["ratings_after"]):
                    row = self.ratings.setdefault(h.lower(), {"handle": h, "rating": ELO_START, "games": 0})
                    row.update(handle=h, rating=r, games=row["games"] + 1)
                    changed.append(dict(row))
        if self.db is not None or not self.loaded.is_set():
            threading.Thread(target=self._save, args=(result, changed), daemon=True, name="duel-save").start()

    def _save(self, result: dict, ratings: list[dict]):
        self.loaded.wait(60)
        if self.db is None:
            return
        try:
            self.db.save(result, ratings)
        except Exception as e:
            log.warning("Couldn't save duel %s: %s", result.get("code"), _first_line(e))

    def history(self, handle: str | None = None, limit: int = 20) -> list[dict]:
        with self.lock:
            rows = self.results if handle is None else [
                r for r in self.results if handle.lower() in (h.lower() for h in r["players"])]
            return list(reversed(rows[-limit:]))

    def leaderboard(self, limit: int = 10) -> list[dict]:
        with self.lock:
            rows = [r for r in self.ratings.values() if r["games"] > 0]
        return sorted(rows, key=lambda r: (-r["rating"], r["handle"].lower()))[:limit]


class PostgresDuelDB:
    def __init__(self, url: str):
        self.url = url
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(CREATE_TABLES)

    @contextmanager
    def _connect(self):
        import psycopg2
        conn = psycopg2.connect(self.url, sslmode="require", connect_timeout=15)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def load(self) -> tuple[dict, list[dict]]:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT handle_key, handle, rating, games FROM cccoach_duel_ratings")
            ratings = {k: {"handle": h, "rating": r, "games": g} for k, h, r, g in cur.fetchall()}
            cur.execute("SELECT code, finished_at, player_a, player_b, winner, reason, score_a, score_b, n, minutes, "
                        "rated, problems, rating_a_before, rating_b_before, rating_a_after, rating_b_after "
                        f"FROM cccoach_duels ORDER BY finished_at DESC LIMIT {HISTORY_KEEP}")
            results = []
            for row in cur.fetchall():
                (code, fin, a, b, w, reason, sa, sb, n, minutes, rated, probs, ab, bb, aa, ba) = row
                results.append({"code": code, "finished": fin, "players": [a, b], "winner": w, "reason": reason,
                                "score": [sa, sb], "n": n, "minutes": minutes, "rated": rated,
                                "problems": probs.split(",") if probs else [],
                                "ratings_before": [ab, bb] if ab is not None else None,
                                "ratings_after": [aa, ba] if aa is not None else None})
        return ratings, results

    def save(self, result: dict, ratings: list[dict]):
        before = result.get("ratings_before") or [None, None]
        after = result.get("ratings_after") or [None, None]
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO cccoach_duels (code, finished_at, player_a, player_b, winner, reason, score_a, score_b, "
                "n, minutes, rated, problems, rating_a_before, rating_b_before, rating_a_after, rating_b_after) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (result["code"], result["finished"], *result["players"], result["winner"], result["reason"],
                 *result["score"], result["n"], result["minutes"], result["rated"], ",".join(result["problems"]),
                 *before, *after))
            for r in ratings:
                cur.execute(
                    "INSERT INTO cccoach_duel_ratings (handle_key, handle, rating, games, updated_at) "
                    "VALUES (%s,%s,%s,%s, now()) ON CONFLICT (handle_key) DO UPDATE SET "
                    "handle = EXCLUDED.handle, rating = EXCLUDED.rating, games = EXCLUDED.games, updated_at = now()",
                    (r["handle"].lower(), r["handle"], r["rating"], r["games"]))


def open_records(database_url: str) -> DuelRecords:
    """In memory, plus Postgres when DATABASE_URL is set (connected in the background)."""
    if database_url:
        return DuelRecords(lambda: PostgresDuelDB(database_url))
    return DuelRecords()


def _first_line(e: Exception) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]


def ago(t: float, now: float | None = None) -> str:
    s = max(0, int((now or time.time()) - t))
    if s < 60:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if s >= size:
            return f"{s // size} {unit} ago"
    return ""
