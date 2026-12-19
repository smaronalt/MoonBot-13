# MLP Moon 13 finder

Watches the web for **KAYOU My Little Pony Moon 13** (卡游 小马宝莉 辉月包 第13弹) and posts
new listings to a Discord channel with a 0-100 trust score. Nothing else gets through the filter.

## How it works
`cron-job.org` -> triggers the GitHub Actions workflow -> `bot.py` searches Google (via Bright Data
SERP API) in English, Simplified and Traditional Chinese -> strict Moon 13 filter -> trust score ->
Discord embed. `state.json` (seen URLs, price history, domain-age cache) is committed back each run.

## Secrets (repo -> Settings -> Secrets and variables -> Actions)
| Secret | What it is |
|---|---|
| `BRIGHTDATA_API_KEY` | Bright Data account API key |
| `BRIGHTDATA_ZONE` | Name of the SERP API zone you create in Bright Data |
| `DISCORD_WEBHOOK_URL` | Webhook of the channel she will see |
| `DISCORD_ADMIN_WEBHOOK_URL` | *(optional)* private channel for YOU; gets error pings |

## Setup
1. Create a **private** repo and push these files. Add the secrets above.
2. Bright Data: create a SERP API zone, copy the zone name and API key.
3. Test with a throwaway webhook first: `DISCORD_WEBHOOK_URL=... python bot.py --test`
4. Actions tab -> `check` -> Run workflow. Then swap in her real webhook.
5. cron-job.org (precise timing; GitHub's own schedule can run late):
   - URL: `https://api.github.com/repos/OWNER/REPO/actions/workflows/check.yml/dispatches`
   - Method: POST, body: `{"ref":"main"}`
   - Headers: `Authorization: Bearer <fine-grained token>`, `Accept: application/vnd.github+json`,
     `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
   - The token: GitHub -> Settings -> Developer settings -> Fine-grained tokens, only this repo,
     permission **Actions: Read and write**. It lives in cron-job.org only, never in the repo.
   - Schedule: every 30-60 min.

## Tuning (env vars in the workflow)
`SEEN_TTL_HOURS` (default 168: a listing can re-alert after 7 days), `MAX_ALERTS_PER_RUN` (10),
`MIN_TRUST` (0). Edit `queries.json` to add/remove searches. Cost = queries x runs per day.
`DRY_RUN=1 python bot.py` prints what it would send without posting or saving.

## About the trust score
Rule-based, from search-snippet data only: marketplace buyer protection, domain age (RDAP), HTTPS,
price vs the running median for that product type, proxy/replica wording. It is a guide, not a
guarantee, and every embed says so.
