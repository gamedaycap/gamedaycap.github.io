# Game Day Head to Head Cap Analysis

A free web page comparing how much salary-cap money each NHL team dresses, game by game.

- **Schedule and dressed lineups:** the NHL's public feed (`api-web.nhle.com`).
- **Lines, pairs, goalies, cap hits, contracts:** Daily Faceoff team and starting-goalie pages (cap data from PuckPedia). Two to three page loads per game.
- **Matchup stats** (refreshed every 6 hours, saved in `data/stats.json`): record, last 10 and streak, power play, penalty kill and faceoff % with league ranks, top 3 scorers and top defenseman, and starting goalies' save % and GAA from the NHL's public stats feed; 5-on-5 Corsi %, expected goals %, PDO and goalie GSAx from MoneyPuck's free data files (non-commercial use, credited on the page); two recent headlines per team via Google News (headline and link only).
- **Headline and notes:** written by Gemini when a `GEMINI_API_KEY` secret is set, otherwise from templates. Every dollar figure Gemini writes is checked against the data before it's used.

## How it runs

GitHub Actions runs `build.py` every 15 minutes, around the clock. Each run:

1. deletes reports more than 12 hours past puck drop,
2. creates a report for each game 24 hours before puck drop,
3. re-checks lineups about 12, 6 and 3 hours and 90 and 20 minutes before puck drop, and once more from the NHL's official game roster after puck drop, listing any changes on the report; in the last 8 hours it also looks every 30 minutes for a new Daily Faceoff lineup and re-checks right away when one appears,
4. shows on each report when it was last updated and when the next check is, and rebuilds `docs/index.html`, which GitHub Pages serves.

Runs that change nothing commit nothing.

## Setup (one time)

1. Create a **public** repository on GitHub and push this folder to it.
2. **Settings → Pages:** Source "Deploy from a branch", branch `main`, folder `/docs`. Save.
3. **Settings → Secrets and variables → Actions → New repository secret:** name `GEMINI_API_KEY` (or `FREE_GEMINI_KEY`), value your key from Google AI Studio. (Optional. Without it the page uses template text.)
4. **Actions** tab: enable workflows if asked, open "Update reports", click **Run workflow** once.
5. Your page: `https://<owner>.github.io/<repo-name>/`, or `https://<owner>.github.io/` when the repository is named `<owner>.github.io` (this one: https://gamedaycap.github.io/). The custom domain in the top-level `CNAME` file (gamedaycapclash.com) takes over when present: `build.py` copies it to `docs/CNAME` and builds the page for that address.

Optional: a repository variable `GEMINI_MODEL` picks a specific Gemini model. Without it, the script asks Google for the newest Flash model each run, so retired model names don't break it.

Each push (or manual \"Run workflow\") also runs a quick Gemini check and prints whether Gemini is working in the run's log.

## Backup trigger

GitHub's own timer often skips runs, so an outside free scheduler (cron-job.org) also starts the workflow every 15 minutes:

- `POST https://api.github.com/repos/gamedaycap/gamedaycap.github.io/actions/workflows/update.yml/dispatches`
- headers `Accept: application/vnd.github+json`, `Authorization: Bearer <fine-grained token>`, `X-GitHub-Api-Version: 2022-11-28`
- body `{"ref":"main"}` (GitHub answers 204)

The token is a fine-grained personal access token limited to this one repository with only **Actions: Read and write**.

## Run locally

```bash
python3 build.py
```

Then open `docs/index.html`. Set `GEMINI_API_KEY` in your shell to test the Gemini text.

## Notes

- GitHub pauses scheduled workflows after 60 days with no repository activity (for example in the off-season). Re-enable it from the Actions tab.
- If Daily Faceoff changes its page layout, `build.py` logs an error for that game instead of guessing; the fix is in `team_block()`.
