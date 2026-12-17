# Sitemap CSS/JS asset monitor

**Sites checked:** listed in `sites.json`. To add a client website, add one entry with its `name` and `sitemap` (the site address such as `https://client.com` is enough; the sitemap is found from robots.txt or the usual WordPress paths) and commit. Each site runs as its own job, and alerts name the site. All alerts go to the `SLACK_WEBHOOK_URL` repo variable unless a site sets `"slack_var": "OTHER_VARIABLE_NAME"`.

Checks every page in the sitemap once a day and confirms that every CSS and JS file the page links to returns **200**. This catches the 12/1 failure mode: pages load (200) but point at LiteSpeed combined files that were deleted (404).

## What it checks

- Reads `sitemap_index.xml` and follows every child sitemap (Yoast format).
- Loads each page twice, as a desktop browser and as a mobile browser, because LiteSpeed can keep a separate mobile cache.
- Loads pages **without** a cache-busting query string, so it sees the same cached copy visitors get.
- Collects every `<link rel=stylesheet>`, `preload as=style/script`, `<script src>` and LiteSpeed delayed JS (`data-src`), including `/wp-content/litespeed/` and Elementor's `/uploads/elementor/css/` files.
- Checks each unique file once (HEAD, then GET), retrying twice before counting it as failed.
- Third-party files (Google, HubSpot and so on) are skipped by default. Set `CHECK_THIRD_PARTY=1` to include them.
- When anything fails it posts to Slack and/or sends an email, lists the broken files and which pages use them, and exits with code 1. The GitHub run also turns red.

With about 279 URLs × 2 user agents, a run takes a few minutes at 8 parallel requests. That is light load, and it is mostly served from cache.

## How it's set up (this repo)

- **Sites:** `sites.json`. Each entry is `{"name": "...", "sitemap": "https://client.com"}`. A plain site address is enough, because the checker finds the sitemap from robots.txt, `/sitemap_index.xml`, `/wp-sitemap.xml` or `/sitemap.xml`. To add or remove a client, edit `sites.json` on GitHub (pencil icon) and commit.
- **Schedule:** once a day at 01:07 UTC (9:07 AM UTC+8). Each site runs as its own job, up to 10 at a time.
- **Alerts:** each broken site gets one GitHub issue titled "Site alert: <site>". It's updated while the problem lasts and closed automatically when the site passes again. To get these in Slack, install the GitHub app in Slack and run `/github subscribe supportsmarthubb/client-site-monitor issues` in the alert channel. GitHub also emails you about new issues. If a `SLACK_WEBHOOK_URL` repo **secret** exists, alerts also post through it. Webhooks are never read from variables, because variables show in public logs.
- **Manual run:** Actions › CSS/JS asset monitor › Run workflow. Tick "Only send a test message" to test Slack only.
- **Rate limits:** if a host answers 429 (too many requests), the checker waits and retries. A file that is still refused is skipped, not reported as broken, so this doesn't cause false alarms.
- GitHub turns off scheduled workflows in a repo that has had no commits for 60 days. Commit something small every month.

## Setup option B: cron on any Linux server

Copy `check_assets.py` to, for example, `/opt/asset-monitor/` and use `crontab.example`. Run it from a server other than the WordPress host, so the check still runs when that host has problems. Python 3.9 or newer is needed. Nothing has to be installed.

## Run it by hand

```
SITEMAP_URL=https://<client-domain>/sitemap_index.xml python3 check_assets.py
```

It writes `asset-report.json` with full details on every run.

## When it alerts

1. Open one of the listed pages in a private window and confirm the CSS/JS 404s.
2. In WP Admin, go to **LiteSpeed Cache › Toolbox › Purge › Purge All**. If a CDN such as QUIC.cloud or Cloudflare is in front, purge it too.
3. Run the workflow again by hand, and reply in the alert thread once it is green.
