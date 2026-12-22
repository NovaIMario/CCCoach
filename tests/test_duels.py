"""Duels: pure logic (problem window, matchmaking, verdicts, scoring, Elo), the state machine
driven with a fake clock and a fake Codeforces client, and the HTTP/WebSocket API. No network."""
import random

import pytest
from fastapi.testclient import TestClient

from app import duels as D
from app.codeforces import CodeforcesError
from app.duel_records import DuelRecords
from app.main import create_app
from app.problems import ProblemStore

from .conftest import FakeHints, FakeLC, FakeRatingModel, FakeStatements, make_problem

NOW = 1.75e9   # mid-2025; the fake problemset's contests (1.7e9) count as recent


def sub(sid, handle_key, verdict, t, passed=0, name=None):
    cid, idx = handle_key
    return {"id": sid, "creationTimeSeconds": t, "verdict": verdict, "passedTestCount": passed,
            "problem": {"contestId": cid, "index": idx, "name": name or f"Problem {cid}{idx}"}}


@pytest.fixture
def pool():
    """Problems rated 800..2000 every 100, two per rating, plus a few that must never be picked."""
    out = []
    for i, r in enumerate(range(800, 2100, 100)):
        out.append(make_problem(100 + i, "A", r, ["greedy"]))
        out.append(make_problem(100 + i, "B", r, ["math"]))
    out += [make_problem(900, "A", 1500, ["interactive"]), make_problem(901, "A", None, ["dp"]),
            make_problem(902, "A", 1500, ["*special"])]
    old = make_problem(903, "A", 1500, ["dp"])
    old["contest_start"] = 1.0e9   # 2001: only used when recent contests run out
    return out + [old]


# ---------- pure logic ----------

def test_rating_window():
    assert D.rating_window(1500, 1650) == {"target": 1600, "lo": 1300, "hi": 1900}
    assert D.rating_window(800, 800) == {"target": 800, "lo": 800, "hi": 1100}
    assert D.player_rating({"handle": "new"}) == D.UNRATED_RATING
    assert D.player_rating({"rating": 2400}) == 2400


def test_pick_one_problem_respects_window_and_exclusions(pool):
    band = D.rating_window(1500, 1500)
    seen = set()
    for seed in range(40):
        [p] = D.pick_problems(pool, band, 1, set(), set(), NOW, random.Random(seed))
        assert p["rating"] == 1500
        seen.add((p["contest_id"], p["index"]))
    # never the interactive, special or (while recent ones remain) old-contest 1500s
    assert seen == {(107, "A"), (107, "B")}
    [p] = D.pick_problems(pool, band, 1, {(107, "A")}, set(), NOW, random.Random(0))
    assert (p["contest_id"], p["index"]) == (107, "B")


def test_pick_skips_attempted_and_falls_back_to_nearest_rating(pool):
    band = D.rating_window(1500, 1500)
    [p] = D.pick_problems(pool, band, 1, {(107, "A")}, {"problem 107b"}, NOW, random.Random(1))
    # both recent 1500s excluded (one by id, one by name): the nearest recent rating is used,
    # not the old-contest 1500
    assert p["rating"] in (1400, 1600)


def test_pick_best_of_three_different_ratings(pool):
    band = D.rating_window(1600, 1600)
    for seed in range(20):
        ps = D.pick_problems(pool, band, 3, set(), set(), NOW, random.Random(seed))
        assert [p["rating"] for p in ps] == [1400, 1600, 1800]
    low = D.pick_problems(pool, D.rating_window(800, 800), 3, set(), set(), NOW, random.Random(0))
    assert [p["rating"] for p in low] == [800, 900, 1000]


def test_pick_prefers_statements_and_returns_empty_when_impossible(pool):
    band = D.rating_window(1500, 1500)
    has = lambda p: p["index"] == "B"
    for seed in range(10):
        [p] = D.pick_problems(pool, band, 1, set(), set(), NOW, random.Random(seed), has_statement=has)
        assert p["index"] == "B"
    every = {(p["contest_id"], p["index"]) for p in pool}
    assert D.pick_problems(pool, band, 1, every, set(), NOW) == []


def test_queue_pairs_within_300_and_widens():
    q = [{"id": "a", "handle": "a", "rating": 1500, "joined": 0},
         {"id": "b", "handle": "b", "rating": 1990, "joined": 0},
         {"id": "c", "handle": "c", "rating": 1750, "joined": 5}]
    pairs = D.pair_queue(q, 10)
    assert [(x["id"], y["id"]) for x, y in pairs] == [("a", "c")]
    # alone, a (1500) and b (1990) are 490 apart: not at first, yes after waiting long enough
    q2 = [q[0], q[1]]
    assert D.pair_queue(q2, 30) == []
    assert D.queue_tolerance(30) == 300 and D.queue_tolerance(70) == 500
    assert len(D.pair_queue(q2, 70)) == 1
    # never paired with yourself (same handle from two tabs)
    assert D.pair_queue([{"id": "x", "handle": "Al", "rating": 1500, "joined": 0},
                         {"id": "y", "handle": "al", "rating": 1500, "joined": 0}], 5) == []


def test_verdict_text():
    assert D.verdict_text({"verdict": "WRONG_ANSWER", "passedTestCount": 2}) == ("Wrong answer on test 3", "bad")
    assert D.verdict_text({"verdict": "OK", "passedTestCount": 40}) == ("Accepted", "ok")
    assert D.verdict_text({"verdict": "TESTING", "passedTestCount": 4}) == ("Running on test 5", "pending")
    assert D.verdict_text({}) == ("In queue", "pending")
    assert D.verdict_text({"verdict": "COMPILATION_ERROR"})[0] == "Compilation error"


K = (100, "A")


def test_first_ac_by_codeforces_time_not_poll_order():
    start, end = 1000, 2800
    subs = {"alice": [sub(5, K, "OK", 1300)], "bob": [sub(4, K, "OK", 1200)]}
    assert D.problem_winner(subs, K, start, end, {"alice": 1400, "bob": 1400}) == ("bob", 1200, True)
    # an AC before the duel started doesn't count
    subs["bob"][0]["creationTimeSeconds"] = 900
    assert D.problem_winner(subs, K, start, end, {"alice": 1400, "bob": 1400})[0] == "alice"
    # nor one after time ran out
    assert D.problem_winner({"a": [sub(1, K, "OK", 2900)], "b": []}, K, start, end, {"a": 3000, "b": 3000})[0] is None


def test_award_is_provisional_until_opponent_checked():
    start, end = 1000, 2800
    subs = {"alice": [sub(5, K, "OK", 1300)], "bob": []}
    # bob not polled since before alice's AC: he might have an earlier one we haven't seen
    assert D.problem_winner(subs, K, start, end, {"alice": 1310, "bob": 1290}) == ("alice", 1300, False)
    # bob polled after, but his earlier submission is still being judged
    subs["bob"] = [sub(4, K, "TESTING", 1250)]
    assert D.problem_winner(subs, K, start, end, {"alice": 1310, "bob": 1320})[2] is False
    subs["bob"] = [sub(4, K, "WRONG_ANSWER", 1250, passed=3)]
    assert D.problem_winner(subs, K, start, end, {"alice": 1310, "bob": 1320}) == ("alice", 1300, True)


def test_scoring():
    a, b = "alice", "bob"
    assert D.early_winner({K: (a, 10)}, [a, b], 1) == a
    assert D.early_winner({K: (a, 10)}, [a, b], 3) is None
    assert D.early_winner({K: (a, 10), (1, "B"): (b, 20), (1, "C"): (a, 30)}, [a, b], 3) == a
    # time up: most solved, then earliest last AC, else draw
    assert D.time_up_winner({K: (a, 10), (1, "B"): (b, 5)}, [a, b]) == b
    assert D.time_up_winner({}, [a, b]) is None
    assert D.time_up_winner({K: (b, 10)}, [a, b]) == b


def test_elo():
    assert D.elo(1500, 1500, 1) == (1516, 1484)
    assert D.elo(1500, 1500, 0.5) == (1500, 1500)
    up, _ = D.elo(1300, 1700, 1)
    assert up - 1300 > 16   # beating a stronger player is worth more


def test_verify_ok():
    key = (4, "A")
    subs = [sub(1, key, "COMPILATION_ERROR", 1050)]
    assert D.verify_ok(subs, key, 1000)
    assert not D.verify_ok(subs, (4, "B"), 1000)
    assert not D.verify_ok(subs, key, 800)            # too late (more than 2 minutes after the challenge)
    assert not D.verify_ok([sub(1, key, "WRONG_ANSWER", 1050)], key, 1000)


# ---------- state machine with a fake clock ----------

class FakeCF:
    def __init__(self, ratings):
        self.ratings = ratings
        self.history = {h: [] for h in ratings}   # full user.status (for problem choice)
        self.recent = {h: [] for h in ratings}    # what user.status?count=50 returns now
        self.fail = False

    def user_info(self, handle):
        if handle.lower() not in {h.lower() for h in self.ratings}:
            raise CodeforcesError(f"handles: User with handle {handle} not found")
        h = next(x for x in self.ratings if x.lower() == handle.lower())
        info = {"handle": h, "rank": "expert", "titlePhoto": "https://userpic.codeforces.org/x.jpg"}
        if self.ratings[h] is not None:
            info["rating"] = self.ratings[h]
        return info

    def submissions(self, handle):
        if self.fail:
            raise CodeforcesError("Call limit exceeded")
        return self.history[handle]

    def recent_submissions(self, handle, count=50):
        if self.fail:
            raise CodeforcesError("Call limit exceeded")
        return list(reversed(self.recent[handle]))[:count]


@pytest.fixture
def world(pool):
    cf = FakeCF({"alice": 1500, "bob": 1600, "carol": 2400, "dave": None})
    store = ProblemStore(pool, {})
    m = D.DuelManager(store, cf, DuelRecords(), rng=random.Random(7))
    return m, cf


def seated(m, cf, n=1, verified=True):
    a = m.set_player(cf.user_info("alice"))
    b = m.set_player(cf.user_info("bob"))
    a.verified = b.verified = verified
    d = m.create(a, n, 30, True, NOW)
    m.join(d, b, NOW)
    return d, a, b


def start(m, d, a, b, t=NOW):
    m.set_ready(d, a, True, t)
    m.set_ready(d, b, True, t)
    assert d.status == "preparing"
    m.next_job(t)()
    assert d.status == "countdown"
    m.tick(d.start_at)
    assert d.status == "running"


def test_room_flow_single_problem(world):
    m, cf = world
    d, a, b = seated(m, cf)
    assert d.band == {"target": 1600, "lo": 1300, "hi": 1900}
    cf.history["alice"] = [sub(1, (106, "A"), "WRONG_ANSWER", 1)]   # 1400 already attempted
    m.set_ready(d, a, True, NOW)
    snap = m.snapshot(d, a.token, NOW)
    assert snap["me"] == 0 and snap["problems"] == [] and snap["players"][0]["ready"]
    m.set_ready(d, b, True, NOW)
    m.next_job(NOW)()
    assert d.status == "countdown" and len(d.problems) == 1
    assert (106, "A") not in d.keys()
    # problems stay hidden during the countdown
    assert m.snapshot(d, b.token, NOW)["problems"] == []
    m.tick(d.start_at)
    assert d.status == "running"
    snap = m.snapshot(d, b.token, d.start_at)
    assert snap["problems"][0]["rating"] is None and snap["problems"][0]["solve_url"].startswith("/problem/")

    k = d.keys()[0]
    t0 = d.start_at
    cf.recent["alice"] = [sub(10, k, "WRONG_ANSWER", t0 + 60, passed=2), sub(9, (1, "A"), "OK", t0 + 50)]
    m.apply_subs(d, "alice", cf.recent_submissions("alice"), t0 + 70)
    assert any("alice: Wrong answer on test 3" == e["text"] for e in d.events)
    assert len([e for e in d.events if e["id"].startswith("s")]) == 1   # other problems ignored
    cf.recent["bob"] = [sub(11, k, "OK", t0 + 100)]
    m.apply_subs(d, "bob", cf.recent_submissions("bob"), t0 + 110)
    assert d.status == "running"   # alice not re-checked since bob's AC yet
    m.apply_subs(d, "alice", cf.recent_submissions("alice"), t0 + 120)
    assert d.status == "finished" and d.result["winner"] == "bob" and d.result["reason"] == "solved"
    assert d.result["rated"] and m.records.rating("bob") > 1500 > m.records.rating("alice")
    assert m.snapshot(d, None, t0 + 130)["problems"][0]["rating"] is not None   # revealed at the end
    assert m.records.history("alice")[0]["code"] == d.code


def test_unverified_duel_is_unrated(world):
    m, cf = world
    d, a, b = seated(m, cf, verified=False)
    start(m, d, a, b)
    m.resign(d, a, d.start_at + 10)
    assert d.result["winner"] == "bob" and d.result["reason"] == "resign" and not d.result["rated"]
    assert m.records.rating("bob") == D.ELO_START


def test_best_of_three_first_to_two(world):
    m, cf = world
    d, a, b = seated(m, cf, n=3)
    start(m, d, a, b)
    k1, k2, k3 = d.keys()
    t0 = d.start_at
    m.apply_subs(d, "alice", [sub(1, k1, "OK", t0 + 100)], t0 + 400)
    m.apply_subs(d, "bob", [sub(2, k2, "OK", t0 + 200)], t0 + 400)
    assert d.status == "running"
    m.apply_subs(d, "alice", [sub(1, k1, "OK", t0 + 100), sub(3, k3, "OK", t0 + 300)], t0 + 410)
    m.apply_subs(d, "bob", [sub(2, k2, "OK", t0 + 200)], t0 + 410)
    assert d.result["winner"] == "alice" and d.result["score"] == [2, 1]


def test_time_up_waits_for_verdicts_then_decides(world):
    m, cf = world
    d, a, b = seated(m, cf, n=3)
    start(m, d, a, b)
    k1, k2, _ = d.keys()
    t0, end = d.start_at, d.end_at
    m.apply_subs(d, "alice", [sub(1, k1, "OK", t0 + 500)], t0 + 600)
    m.apply_subs(d, "bob", [sub(2, k2, "OK", t0 + 300), sub(3, k1, "TESTING", end - 5)], t0 + 600)
    m.tick(end)
    assert d.status == "judging"
    m.apply_subs(d, "alice", [sub(1, k1, "OK", t0 + 500)], end + 10)
    m.apply_subs(d, "bob", [sub(2, k2, "OK", t0 + 300), sub(3, k1, "TESTING", end - 5)], end + 10)
    assert d.status == "judging"   # bob's last submission (made in time) is still running
    m.apply_subs(d, "bob", [sub(2, k2, "OK", t0 + 300), sub(3, k1, "WRONG_ANSWER", end - 5)], end + 20)
    # 1-1; bob's last AC (t0+300) is earlier than alice's (t0+500)
    assert d.status == "finished" and d.result["winner"] == "bob" and d.result["reason"] == "time"


def test_time_up_with_nothing_solved_is_a_draw(world):
    m, cf = world
    d, a, b = seated(m, cf)
    start(m, d, a, b)
    m.tick(d.end_at)
    for h in d.handles():
        m.apply_subs(d, h, [], d.end_at + 10)
    assert d.status == "finished" and d.result["winner"] is None and d.result["reason"] == "time"


def test_codeforces_down_when_time_runs_out(world):
    """An accepted solution we couldn't fetch yet must not turn into a draw."""
    m, cf = world
    d, a, b = seated(m, cf)
    start(m, d, a, b)
    [k], end = d.keys(), d.end_at
    m.tick(end)
    m.tick(end + D.JUDGING_GRACE + 60)
    assert d.status == "judging"
    m.apply_subs(d, "alice", [sub(1, k, "OK", end - 30)], end + 200)
    m.apply_subs(d, "bob", [], end + 201)
    assert d.result["winner"] == "alice"
    # but not for ever
    d2 = m.create(a, 1, 30, True, NOW)
    m.join(d2, b, NOW)
    start(m, d2, a, b)
    m.tick(d2.end_at)
    m.tick(d2.end_at + D.OUTAGE_GRACE)
    assert d2.status == "finished" and d2.result["winner"] is None


def test_a_verdict_stuck_in_the_queue_does_not_hold_the_duel(world):
    m, cf = world
    d, a, b = seated(m, cf)
    start(m, d, a, b)
    [k], end = d.keys(), d.end_at
    m.tick(end)
    m.apply_subs(d, "alice", [sub(1, k, "TESTING", end - 5)], end + 10)
    m.apply_subs(d, "bob", [], end + 10)
    m.tick(end + D.JUDGING_GRACE - 1)
    assert d.status == "judging"
    m.tick(end + D.JUDGING_GRACE)
    assert d.status == "finished"


def test_page_open_before_taking_the_seat_counts_as_here(world):
    """The invite link opens the room (and its websocket) first; Join comes after."""
    m, cf = world
    a, b = m.set_player(cf.user_info("alice")), m.set_player(cf.user_info("bob"))
    d = m.create(a, 1, 30, True, NOW)
    m.connect(d, b.token, NOW, +1)
    m.join(d, b, NOW + 5)
    assert m.away_since(d, b.token, NOW + 300) is None
    m.leave(d, b, NOW + 310)          # gives the seat up, closes the page, comes back with another one
    m.connect(d, b.token, NOW + 320, -1)
    m.join(d, b, NOW + 330)
    assert d.connections[b.token] == 0
    b.last_seen = NOW + 330
    assert m.away_since(d, b.token, NOW + 400) == NOW + 330
    m.connect(d, None, NOW, +1)       # somebody without a handle just watches
    assert None not in d.connections


def test_submitting_counts_as_being_here(world):
    """On a phone the page sleeps while its player is on Codeforces."""
    m, cf = world
    d, a, b = seated(m, cf)
    start(m, d, a, b)
    [k], t = d.keys(), d.start_at
    a.last_seen = b.last_seen = t
    assert m.can_claim(d, a.token, t + D.AWAY_CLAIM)
    tries = [sub(1, k, "WRONG_ANSWER", t + 100)]
    m.apply_subs(d, "bob", tries, t + 110)
    assert not m.can_claim(d, a.token, t + D.AWAY_CLAIM)
    m.apply_subs(d, "bob", tries, t + 200)   # the same one seen again is no new sign of life
    assert m.can_claim(d, a.token, t + 100 + D.AWAY_CLAIM)


def test_final_event_gives_the_winners_score_first(world):
    m, cf = world
    d, a, b = seated(m, cf)
    start(m, d, a, b)
    [k], t = d.keys(), d.start_at
    m.apply_subs(d, "bob", [sub(1, k, "OK", t + 50)], t + 60)
    m.apply_subs(d, "alice", [], t + 61)
    assert d.result["score"] == [0, 1] and d.events[-1]["text"] == "bob wins (1–0)"


def test_claim_after_opponent_leaves(world):
    m, cf = world
    d, a, b = seated(m, cf)
    start(m, d, a, b)
    t = d.start_at
    m.connect(d, a.token, t, +1)
    m.connect(d, b.token, t, +1)
    m.connect(d, b.token, t + 10, -1)   # bob closes the tab
    a.last_seen = t + 60
    assert not m.can_claim(d, a.token, t + 60)
    with pytest.raises(ValueError):
        m.claim(d, a, t + 60)
    assert m.can_claim(d, a.token, t + 10 + D.AWAY_CLAIM)
    m.claim(d, a, t + 10 + D.AWAY_CLAIM)
    assert d.result["winner"] == "alice" and d.result["reason"] == "abandon"


def test_no_problems_left_returns_room_to_waiting(world):
    m, cf = world
    d, a, b = seated(m, cf)
    cf.history["alice"] = [sub(i, (p["contest_id"], p["index"]), "WRONG_ANSWER", 1) for i, p in enumerate(m.store.problems)]
    m.set_ready(d, a, True, NOW)
    m.set_ready(d, b, True, NOW)
    m.next_job(NOW)()
    assert d.status == "waiting" and "No unsolved problems" in d.error and not any(d.ready.values())


def test_codeforces_errors_back_off(world):
    m, cf = world
    d, a, b = seated(m, cf)
    start(m, d, a, b)
    cf.fail = True
    m.next_job(d.start_at)()
    assert m.backoff == 2.0 and m.next_job(m.backoff_until - 1) is None
    cf.fail = False


def test_join_rules(world):
    m, cf = world
    d, a, b = seated(m, cf)
    c = m.set_player(cf.user_info("carol"))
    with pytest.raises(ValueError):
        m.join(d, c, NOW)   # room full
    a2 = m.set_player(cf.user_info("alice"))
    d2 = m.create(a, 1, 30, True, NOW)
    with pytest.raises(ValueError):
        m.join(d2, a2, NOW)   # same handle, other tab
    with pytest.raises(ValueError):
        m.create(a, 2, 30, True, NOW)
    with pytest.raises(ValueError):
        m.create(a, 1, 20, True, NOW)


def test_quick_match_pairs_close_ratings(world):
    m, cf = world
    a = m.set_player(cf.user_info("alice"))
    c = m.set_player(cf.user_info("carol"))
    b = m.set_player(cf.user_info("bob"))
    for p in (a, c, b):
        p.last_seen = NOW
        m.queue_join(p, NOW)
    m.tick(NOW + 1)
    sa, sb, sc = (m.queue_status(p, NOW + 1) for p in (a, b, c))
    assert sa["status"] == sb["status"] == "matched" and sa["code"] == sb["code"]
    assert sc["status"] == "waiting" and sc["lo"] == 2100
    d = m.get(sa["code"])
    assert d.quick and d.status == "preparing"


def test_verification(world):
    m, cf = world
    a = m.set_player(cf.user_info("alice"))
    v = m.start_verify(a, NOW)
    key = (v["contest_id"], v["index"])
    assert not m.check_verify(a, [sub(1, key, "WRONG_ANSWER", NOW + 30)])
    assert m.check_verify(a, [sub(1, key, "COMPILATION_ERROR", NOW + 30)]) and a.verified
    # re-entering the same handle keeps the badge; another handle on the same token loses it
    assert m.set_player(cf.user_info("alice"), a.token).verified
    assert not m.set_player(cf.user_info("bob"), a.token).verified


# ---------- HTTP + WebSocket ----------

@pytest.fixture
def api(pool):
    cf = FakeCF({"alice": 1500, "bob": 1600, "dave": None})
    store = ProblemStore(pool, {f"{p['contest_id']}/{p['index']}": "x" for p in pool})
    app = create_app(store=store, cf=cf, lc=FakeLC(), hints=FakeHints(), rating_model=FakeRatingModel(),
                     code_runner_enabled=False, statements=FakeStatements(), duel_records=DuelRecords(),
                     duel_engine=False)
    with TestClient(app) as c:
        yield c, cf


def login(c, handle):
    r = c.post("/api/duels/me", json={"handle": handle})
    assert r.status_code == 200, r.text
    assert "duel_token" in r.cookies
    return {"X-Duel-Token": r.json()["token"]}


def test_api_identity(api):
    c, cf = api
    assert c.post("/api/duels/me", json={"handle": "ghost"}).status_code == 404
    assert c.post("/api/duels/me", json={"handle": "bad handle;x"}).status_code == 400
    h = login(c, "dave")
    me = c.get("/api/duels/me", headers=h).json()["player"]
    assert me["handle"] == "dave" and me["rating"] is None and me["duel_rating"] == 1500
    assert me["avatar"].startswith("https://")
    # the cookie alone works too (a fresh tab)
    assert c.get("/api/duels/me").json()["player"]["handle"] == "dave"
    assert c.post("/api/duels", json={"n": 1}, headers={"X-Duel-Token": "nope"}).status_code == 401


def test_api_two_players_in_one_browser(api):
    c, cf = api
    ha, hb = login(c, "alice"), login(c, "bob")
    code = c.post("/api/duels", json={"n": 1, "minutes": 15}, headers=ha).json()["code"]
    assert c.get(f"/duels/{code}").status_code == 200
    assert c.get("/duels/ZZZZZZ", headers={"accept": "text/html"}).status_code == 404
    snap = c.post(f"/api/duels/{code}/join", headers=hb).json()
    assert snap["me"] == 1 and [p["handle"] for p in snap["players"]] == ["alice", "bob"]
    assert snap["band"]["target"] == 1600
    assert c.post(f"/api/duels/{code}/join", headers=login(c, "dave")).status_code == 400
    c.post(f"/api/duels/{code}/ready", headers=ha)
    assert c.post(f"/api/duels/{code}/ready", headers=hb).json()["status"] == "preparing"

    m = c.app.state.duels
    d = m.get(code)
    m.next_job(NOW)()
    m.tick(d.start_at)
    with c.websocket_connect(f"/ws/duels/{code}") as ws:
        ws.send_json({"type": "hello", "token": ha["X-Duel-Token"]})
        msg = ws.receive_json()
        assert msg["type"] == "state" and msg["state"]["me"] == 0 and msg["state"]["status"] == "running"
        assert len(msg["state"]["problems"]) == 1
        assert d.connections[ha["X-Duel-Token"]] == 1
        r = c.post(f"/api/duels/{code}/resign", headers=hb).json()
        assert r["status"] == "finished" and r["result"]["winner"] == "alice"
        msg = ws.receive_json()
        assert msg["state"]["status"] == "finished"
    hist = c.get("/api/duels/history", params={"handle": "Alice"}).json()["results"]
    assert hist[0]["winner"] == "alice"
    page = c.get("/duels").text
    assert "Recent duels" in page and "alice" in page
    m.records.add({**d.result, "winner": "bob", "score": [0, 1]})
    row = " ".join(c.get("/duels").text.split("Recent duels")[1].split("</li>")[0].split())
    assert "<b>bob</b> beat alice" in row and "1–0" in row


def test_api_quick_match_and_pages(api):
    c, cf = api
    ha, hb = login(c, "alice"), login(c, "bob")
    assert c.post("/api/duels/queue", headers=ha).json()["status"] == "waiting"
    c.post("/api/duels/queue", headers=hb)
    c.app.state.duels.tick(__import__("time").time())
    s = c.get("/api/duels/queue", headers=ha).json()
    assert s["status"] == "matched"
    assert c.get(f"/api/duels/{s['code']}", headers=hb).json()["me"] == 1
    assert "Duels" in c.get("/").text   # nav link
    assert c.get("/duels?join=abc123").status_code == 200
    with c.websocket_connect("/ws/duels/NOPE00") as ws:
        with pytest.raises(Exception):
            ws.receive_json()
