# CCCoach: how it works (for humans)

This file explains the project so you can find your way around, explain it in an interview, or change it.

## The big picture

```
            Codeforces API        LeetCode GraphQL        Gemini API
                  │                      │                     │
          codeforces.py            leetcode.py              ai.py
       (cache + rate limit)        (cache)            (scoped chat, rate limit)
                  │                      │                     │
   problems.py ◄──┤                      │                     │
 (ProblemStore:   │                      │                     │
  ~11.5k problems │                      │                     │
  in memory)      │                      │                     │
       │          ▼                      ▼                     ▼
       │     analysis.py ──► recommend.py                      │
       │     (stats, weak tags)  (what to solve next)          │
       │                                                       │
       ├── ml/models.py (rating + tag models) ◄── ml/features.py ◄── scripts/train_*.py
       │                                                       │
       └──────────────────────► main.py ◄──────────────────────┘
                         (FastAPI: pages + JSON API)
                                   │
                    templates/*.html + static/*.js
                (Trie autocomplete, Monaco editor, Chart.js)
                                   │
                              runner.py
                    (compile/run C++ or Python with limits)
```

## What happens when you open a profile

1. `main.py` `/profile?cf=handle&lc=user` calls `cf_profile(handle)`.
2. That makes three Codeforces calls (user info, rating history, all submissions) through `CodeforcesClient`,
   which waits 2s between calls (the API allows about one call every 2 seconds) and caches results for 10 minutes.
3. `analysis.solved_keys` keeps accepted submissions only → a set of `(contest_id, index)`.
4. Those keys are looked up in the `ProblemStore` to get each solved problem's tags and rating.
5. `analysis.user_level` = current rating (or the median rating of solved problems if unrated).
6. `analysis.tag_profile` computes, for each tag: its share of all problems within ±300 of your level ("expected")
   and its share of your solves ("yours"). `weakness = expected / (yours + 0.01)`. Highest = weakest.
7. `recommend.recommend` takes the 5 weakest tags and scores every unsolved problem rated level..level+300:
   `score = sum of weak-tag weights − |rating − (level+100)| / 100`. Ties go to more-solved problems.
8. LeetCode stats come from one GraphQL query (`leetcode.py`).
9. The page is rendered with Jinja (auto-escaped, so problem names can't inject HTML). Charts are drawn by `static/charts.js`.

## The problem store (`problems.py`)

- On startup it loads `data/problemset.json` + `data/contests.json`, or downloads them if older than 24h.
- `join()` flattens the API response into one dict per problem and adds solve count, contest name/start and division.
- If `models/rating.joblib` exists, every **unrated** problem that has solves gets a `predicted_rating`.
  `effective_rating(p)` = official rating, else predicted. Search, weak tags and recommendations all use it.
- Optional `data/statements.json` (`"1316/B": "text..."`) shows statements and feeds the AI hints.

Search is a linear filter over ~11.5k dicts; that takes about a millisecond, so no database is needed.

## Statements (`statements_db.py`)

Codeforces statements can't be fetched live: Codeforces sits behind a Cloudflare bot check that blocks
server requests (an honestly-labelled request gets HTTP 403), and CCCoach deliberately doesn't try to get
around it. So statements come from three places, merged into the problem store's memory:

1. `data/statements.json`: optional local file (10,118 statements exported from CFSeer). Not in the Docker image.
2. **The database** (`DATABASE_URL`, e.g. Supabase): CFSeer's `problems` table (filled by CFSeer's scraper,
   which you run yourself) plus CCCoach's own `cccoach_statements` table. A background thread loads everything
   at startup and again every `STATEMENT_REFRESH_HOURS` (6). If the database was down at startup it keeps retrying.
   A problem missing from memory is also looked up on demand (misses cached for 10 minutes).
3. **Pasted by users**: a problem with no statement shows a paste box. `POST /api/statement` checks the text
   (150 to 20,000 characters, must contain the problem's name), refuses to overwrite an existing statement,
   allows 5 pastes per 10 minutes per IP, and saves it to `cccoach_statements` (or to
   `data/user_statements.json` without a database). Pasted rows are kept apart from CFSeer's table so unverified
   user text never ends up in model training data. First paste wins: if someone pastes junk that passes the
   checks, delete that row in Supabase.

`scripts/upload_statements.py` copies `data/statements.json` into a fresh database (safe to re-run).

Codeforces problems **without** a statement are hidden from the Problems search, its autocomplete and the
recommendations (`ProblemStore.has_statement`), so every problem you're offered can be read and coached.
They still count in your stats and weak-tag analysis, and a direct link still opens them with the paste box;
once pasted they show up everywhere. LeetCode lists only free problems, whose statements LeetCode always serves.

## LeetCode (`lc_problems.py`, `leetcode.py`)

- **Problems:** on startup, LeetCode's GraphQL `questionList` (all problems, tags, Premium flag) and zerotrac's ratings
  (~2,600 contest problems) are downloaded and cached in `data/lc_raw.json`. Premium problems are dropped.
- **Rating:** CF rating = zerotrac rating − `LC_RATING_OFFSET` (600), rounded to 100, at least 800. Problems zerotrac
  doesn't rate get the median zerotrac rating of their difficulty, computed from the data, shown as "estimated".
- **Tags:** `LC_TO_CF_TAG` maps LeetCode tags to Codeforces tags (dynamic-programming → dp, union-find → dsu, ...).
  Generic tags (array, hash-table) have no equivalent and are only shown on the problem page.
- **Your history:** LeetCode publicly exposes per-tag solve counts and only the last 20 accepted problems. The tag
  counts are added to your Codeforces solves in the weak-tag analysis, but only for tags LeetCode can express;
  "constructive algorithms" etc. use Codeforces solves only, so they don't look weak just because LeetCode can't
  label them. The 20 recent problems are excluded from LeetCode recommendations.
- **Statements** are fetched on demand from LeetCode (HTML → plain text) and cached in memory.
- Everything LeetCode-related is optional: if LeetCode is unreachable, the app starts with Codeforces only.

## The models (`ml/`, `scripts/`)

**Shared features** (`ml/features.py`) are used by both training and the app, so they can't drift apart.

**Rating model** (`scripts/train_rating.py`) — `HistGradientBoostingRegressor` on:
- log(solve count), and log solves *minus* log solves of the contest's most-solved problem
  (so a Div. 1 and a Div. 4 problem with the same raw solve count aren't treated alike)
- problem letter (A=0, B=1, …) and sub-index (E1/E2), number of problems in the contest
- contest division (one-hot), contest start time (Codeforces has grown, so raw solve counts inflate over time)
- tags (multi-hot)

**Tag model** (`scripts/train_tags.py`) — TF-IDF (30k uni/bi-grams) → one logistic regression per tag.
A tag is predicted when its probability ≥ a threshold picked on part of the training set (0.225).
The default 0.5 was far too strict for rare tags, which is why the original model missed so many.

**Evaluation**: `GroupShuffleSplit` by contest. All problems of a test contest are unseen. Both scripts also
train the original CFSeer setup on the same split, so the comparison is fair. Final models are refit on all data.

## The code runner (`runner.py`)

Each run: new temp dir → (C++) `g++ -O2 -std=c++17` with a 15s compile limit → run with stdin, 2s wall limit →
delete the dir. On Linux the child process also gets `setrlimit` limits (CPU seconds, 256 MB memory, output file size,
max 64 processes) and its own session. The environment is replaced with a minimal one, so `GEMINI_API_KEY`
is not visible to user code (there's a test for that). Output is cut at 64 KB.

Honest limitation: this is resource limiting, not isolation. For a public server, use the Docker image (non-root user)
or turn the runner off with `ENABLE_CODE_RUNNER=0`.

## AI hints (`ai.py`)

Three quick actions with fixed prompts: `hint` (one nudge, no code), `review` (bugs in your code), `solution`
(full explanation + C++), plus a `chat` mode for free-text questions (AlgoReady-style conversation).
Gemini models are often overloaded (503) or hang until a 504, so each model gets 25s and then the next model in
`FALLBACK_MODELS` is tried (the Flash-Lite models are rarely busy). A 404 (model retired for this key) also moves on.
The prompt includes the statement (if available), your editor contents and the last 10 turns of the conversation.
Chat is scoped so the server's API key can't be used as a general chatbot: the prompt (`CHAT_RULES`) pins the model
to this problem and tells it to steer off-topic requests back, messages are capped at 2,000 characters, earlier turns
at 3,000 each, roles must be `user`/`coach` (validated by Pydantic), and there are 10 requests/minute per IP.
It's a guard, not a guarantee: a determined user can still sometimes talk a model off-topic, but only within those limits.

## Duels (`duels.py`, `duel_routes.py`, `duel_records.py`)

1v1 Codeforces duels with CCCoach as the lobby. All live state is in memory in a `DuelManager`
(`app.state.duels`), which is fine for one Render instance; a restart drops open rooms and the queue.

- **Identity.** `POST /api/duels/me` checks the handle with `user.info` and returns a random token, also set as the
  `duel_token` cookie. The page keeps the token per tab in `sessionStorage` and sends it as `X-Duel-Token`, so two
  tabs of one browser can be two players (handy for testing). Optional check, like CF duel bots: submit a
  Compilation error to a given 800 problem within 2 minutes; `user.status` confirms it and the player gets a
  *verified* badge. Duel ratings only change when **both** players are verified, so nobody can tank someone else's
  rating by typing their handle.
- **Rooms.** States: `waiting` → (both press Ready) `preparing` → `countdown` (5 s) → `running` → `judging`
  (time's up, waiting up to 2 min for verdicts on submissions made in time) → `finished` (or `cancelled`).
  Quick match pairs the longest-waiting player with the closest rating within 300, widening by 50 every 10 s after 30 s
  (`pair_queue`); quick-match duels are 1 problem, 30 minutes.
- **Problem choice** (`pick_problems`). Target = average rating rounded to 100; window target ± 300. Official ratings
  only, no interactive / `*special` / April Fools problems, nothing either player has a submission on (matched by id
  *and* name, which catches the same problem in parallel Div. 1/Div. 2 rounds). Preference order: last 4 years with a
  statement CCCoach can show, last 4 years, any year with a statement, anything. Best of 3 aims at target−200, target,
  target+200 and takes the nearest unused rating when one is missing.
- **Judging.** Codeforces decides. One background worker makes one Codeforces call at a time (the client spaces them
  2 s apart and caches; on errors the worker backs off 2 s → 60 s), polling `user.status?count=50` for whichever player
  was polled longest ago. `problem_winner` awards a problem to the first `OK` by `creationTimeSeconds` inside
  [start, end]. The award is *final* only once the opponent has been polled after that time and has no earlier
  submission still in the queue, so poll order can never decide a duel. 1 problem: first final AC wins. Best of 3:
  first to 2, else most solved at the end, tie → earlier last AC, else draw.
- **Live updates.** `/ws/duels/{code}` pushes the room state when it changes (and every 5 s). If the socket drops the
  page polls `GET /api/duels/{code}` every 3 s and reconnects with backoff. A player with no socket and no request for
  2 minutes can be claimed against.
- **Records.** `DuelRecords` keeps results and Elo ratings (start 1500, K = 32) in memory. With `DATABASE_URL` it also
  creates `cccoach_duels` and `cccoach_duel_ratings`, loads them at startup and writes each result in a background thread.
- **Tests** (`tests/test_duels.py`) drive the pure functions and the state machine with a fake clock and a fake
  Codeforces client, plus the HTTP API and WebSocket through FastAPI's TestClient.

## Frontend (`app/static`)

- `trie.js` — the AlgoReady Trie, improved: inserts every word of a name (so "tree" finds "Game on Growing Tree"),
  and caps stored names per node at 50 so memory stays bounded.
- `problems.js` — search page; builds DOM with `textContent` (never `innerHTML`) for data from Codeforces.
- `problem.js` — the solve page, laid out like VS Code: three panels (Problem | Editor | AI coach) side by side.
  Drag the gutters to resize (double-click one to reset), click a title bar to fold a panel into a thin strip;
  sizes and folded panels are saved in `localStorage`. Monaco editor (code saved per problem, Ctrl+Enter runs),
  AI chat (conversation saved per problem). Coach replies go through a tiny Markdown renderer that HTML-escapes
  everything *first*, so model output can't inject markup; `$…$` maths is typeset with MathJax, as is the statement's `$$$…$$$`.
  On narrow screens the panels stack vertically.
- `charts.js` — rating history and solved-rating histogram (Chart.js).
- `duels.js` — the duel lobby and room: identity/verification, create/join/quick match, WebSocket with polling fallback, local countdown/timer.

## Tests (`tests/`)

95 tests, no network: `conftest.py` builds a 200-problem fake problemset and fake Codeforces/LeetCode/Gemini clients,
then `create_app(...)` is given those fakes. Covered: stats, weak tags, recommendations, features, runner limits and
secrets, every page renders, HTML escaping, API errors (unknown handle → 404, bad language → 400).
CI (`.github/workflows/ci.yml`) runs the tests, then builds the Docker image and checks `/health`.

## File map

| Path | What |
|---|---|
| `app/main.py` | FastAPI app factory, all routes |
| `app/config.py` | Settings from env / `.env` |
| `app/codeforces.py`, `app/leetcode.py` | API clients |
| `app/problems.py` | Problem store, search |
| `app/analysis.py` | Rating stats, weak tags |
| `app/recommend.py` | Recommendations |
| `app/ml/features.py`, `app/ml/models.py` | Features, model loading/prediction |
| `app/runner.py` | Code execution |
| `app/ai.py` | Gemini hints, rate limiter |
| `app/duels.py` | Duel logic: problem choice, matchmaking, verdicts, scoring, Elo, room state machine |
| `app/duel_routes.py` | Duel pages, JSON API, WebSocket, background engine |
| `app/duel_records.py` | Duel results and ratings (memory, optional Postgres) |
| `scripts/` | Data download, statement import, training |
| `models/` | Trained models (committed, so deploys work without training) |
| `data/` | Downloaded data (git-ignored) |

## Ideas for later

- Track recommendations you solved and adapt (spaced repetition for tags).
- Map LeetCode problems to Codeforces tags so LeetCode history also feeds the weak-tag analysis.
- Run code in a real sandbox (e.g. nsjail or a separate judge service).
