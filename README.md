# Sitemap CSS/JS asset monitor

**Sites checked:** listed in `sites.json`. To add a client website, add one entry with its `name` and `sitemap` (the site address such as `https://client.com` is enough; the sitemap is found from robots.txt or the usual WordPress paths) and commit. Each site runs as its own job, and alerts name the site. All alerts go to the `SLACK_WEBHOOK_URL` repo variable unless a site sets `"slack_var": "OTHER_VARIABLE_NAME"`.

Checks every page in the sitemap once an hour and confirms that every CSS and JS file the page links to returns **200**. This catches the 12/1 failure mode: pages load (200) but point at LiteSpeed combined files that were deleted (404).

## What it checks

- Reads `sitemap_index.xml` and follows every child sitemap (Yoast format).
- Loads each page twice, as a desktop browser and as a mobile browser, because LiteSpeed can keep a separate mobile cache.
- Loads pages **without** a cache-busting query string, so it sees the same cached copy visitors get.
- Collects every `<link rel=stylesheet>`, `preload as=style/script`, `<script src>` and LiteSpeed delayed JS (`data-src`), including `/wp-content/litespeed/` and Elementor's `/uploads/elementor/css/` files.
- Checks each unique file once (HEAD, then GET), retrying twice before counting it as failed.
- Third-party files (Google, HubSpot and so on) are skipped by default. Set `CHECK_THIRD_PARTY=1` to include them.
- When anything fails it posts to Slack and/or sends an email, lists the broken files and which pages use them, and exits with code 1. The GitHub run also turns red.

With about 279 URLs × 2 user agents, a run takes a few minutes at 8 parallel requests. That is light load, and it is mostly served from cache.

## Setup option A: GitHub Actions (recommended, nothing to host)

1. Create a **private** GitHub repo, such as `bigpig-asset-monitor`, and add these files:
   - `check_assets.py`
   - `.github/workflows/asset-monitor.yml`
2. In Slack, create an Incoming Webhook for the alert channel (Slack › Apps › Incoming Webhooks, or a Slack app with "Incoming Webhooks" turned on). Copy the URL.
3. In the repo, go to **Settings › Secrets and variables › Actions**:
   - **Variables:** `SITEMAP_URL` = `https://<client-domain>/sitemap_index.xml` and `SITE_LABEL` = `Big Pig Smart Lighting`.
   - **Secrets:** `SLACK_WEBHOOK_URL` = the webhook URL.
   - Optional email: add the secrets `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER` and `SMTP_PASSWORD`, plus the variables `ALERT_EMAIL_FROM` and `ALERT_EMAIL_TO` (comma-separated). Mailgun's SMTP works for this.
4. Open **Actions › CSS/JS asset monitor › Run workflow** once to confirm it runs green.
5. Test the alert: temporarily set `SITEMAP_URL` to a URL that 404s, run it, and confirm Slack gets the message. Then set it back.

Notes:
- It runs at :17 every hour (UTC). GitHub may start scheduled runs a few minutes late.
- GitHub turns off scheduled workflows in a repo that has had **no commits for 60 days**. Commit something small every month, or use option B.
- GitHub also emails whoever last edited the workflow when a run fails, which gives you a second alert channel for free.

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
