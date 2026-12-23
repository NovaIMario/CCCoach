# CCCoach: notes for Claude

A Codeforces training coach: rating and tag models, hints, 1v1 duels. FastAPI. Live: https://cccoach.onrender.com (free tier: the first load takes about 30 s)

## Commands
| Do | Command |
|---|---|
| install | `pip install -r requirements.txt` |
| run it locally | `uvicorn app.main:app --reload` |
| test (no network, no keys) | `CCCOACH_OFFLINE=1 pytest -q` |
| retrain | `python -m scripts.train_rating` |

## Where to start reading
- `HUMAN.md`: how it works, explained for a person. `README.md`: results and features.
- `app/`: the server. `scripts/`: data and training. `models/`: the trained models.

## Going live
Push to `main`: Render builds the Docker image and deploys by itself. GitHub Actions runs the tests.

## Watch out
- AI hints cost the owner money: call the API only when somebody presses a button, never on load or while typing.
- Client addresses come from Render's proxy headers; the rate limits depend on that.
- In PowerShell set the variable first: `$env:CCCOACH_OFFLINE = '1'`.
- Keep the numbers in `README.md` true: measure again when you change what they describe.
- Never commit keys, passwords or `.env` files.
