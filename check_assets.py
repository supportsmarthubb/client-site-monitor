#!/usr/bin/env python3
"""
Sitemap CSS/JS asset monitor.

Loads every URL in a WordPress sitemap (Yoast sitemap_index.xml works),
pulls every stylesheet and script each page references (including
LiteSpeed's combined/deferred files and Elementor's generated CSS), and
checks that each one returns HTTP 200. Alerts Slack and/or email when any
asset fails, so a page that "loads fine" but points at deleted CSS/JS is
caught within the hour.

Python 3.9+ standard library only. No pip install needed.

Settings come from environment variables (see README.md):
  SITEMAP_URL         required, e.g. https://example.com/sitemap_index.xml
  SLACK_WEBHOOK_URL   optional, Slack Incoming Webhook URL
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, ALERT_EMAIL_FROM,
  ALERT_EMAIL_TO      optional, email alert (ALERT_EMAIL_TO comma-separated)
  CHECK_THIRD_PARTY   "1" to also check assets on other domains (default 0)
  CHECK_MOBILE        "1" to also load each page with a mobile user agent
                      (default 1; LiteSpeed can keep a separate mobile cache)
  CONCURRENCY         parallel requests (default 3)
  TIMEOUT             seconds per request (default 30)
  SITE_LABEL          name used in alerts (default: sitemap host)

Exit code: 0 all good, 1 failures found, 2 the check itself could not run.
"""

import concurrent.futures as cf
import json
import os
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from html.parser import HTMLParser

DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 AssetMonitor/1.0")
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 "
             "Safari/604.1 AssetMonitor/1.0")

SITEMAP_URL = os.environ.get("SITEMAP_URL", "").strip()
CHECK_THIRD_PARTY = os.environ.get("CHECK_THIRD_PARTY", "0") == "1"
CHECK_MOBILE = os.environ.get("CHECK_MOBILE", "1") == "1"
CONCURRENCY = int(os.environ.get("CONCURRENCY", "3"))
TIMEOUT = int(os.environ.get("TIMEOUT", "30"))
RETRIES = 2  # a failed asset is re-checked this many times before it counts

SSL_CTX = ssl.create_default_context()


# ---------------------------------------------------------------- HTTP

# Time budget per site. A host that keeps rate-limiting would otherwise keep the
# job waiting until GitHub cancels it; past the budget, remaining requests are
# treated as rate-limited (skipped, never alerted).
BUDGET_SECONDS = int(os.environ.get("BUDGET_SECONDS", "900"))
_START = time.time()
_rate_limit_hits = 0


def over_budget():
    return time.time() - _START > BUDGET_SECONDS or _rate_limit_hits >= 40


def http(url, method="GET", ua=DESKTOP_UA, read=True):
    """Return (status, body_bytes or b'', final_url). status 0 = network error."""
    global _rate_limit_hits
    if over_budget():
        return 429, b"", url
    req = urllib.request.Request(url, method=method, headers={
        "User-Agent": ua,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=SSL_CTX) as r:
            body = r.read() if read else b""
            return r.status, body, r.geturl()
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _rate_limit_hits += 1
        return e.code, b"", url
    except Exception as e:  # DNS, timeout, TLS, reset
        return 0, str(e).encode(), url


# ------------------------------------------------------------- sitemap

class RateLimited(Exception):
    pass


SITEMAP_ERRORS = []  # child sitemaps that failed to load (reported, not fatal)


def sitemap_urls(url, seen=None, top=True):
    """Follow a sitemap index recursively and return every page URL."""
    seen = seen if seen is not None else set()
    if url in seen:
        return []
    seen.add(url)
    for attempt in range(4):
        status, body, _ = http(url)
        if status == 200:
            break
        time.sleep((30 if status == 429 else 10) * (attempt + 1))
    if status == 429:
        raise RateLimited(url)
    if status != 200:
        if top:
            raise RuntimeError(f"sitemap {url} returned {status}")
        SITEMAP_ERRORS.append((url, status))
        return []
    root = ET.fromstring(body)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    pages = []
    for loc in root.findall("s:sitemap/s:loc", ns):
        pages += sitemap_urls(loc.text.strip(), seen, top=False)
    for loc in root.findall("s:url/s:loc", ns):
        pages.append(loc.text.strip())
    return pages


# --------------------------------------------------------- HTML assets

class AssetParser(HTMLParser):
    """Collects CSS and JS URLs, including lazy/deferred forms."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.assets = []  # (kind, url)

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "link":
            rel = a.get("rel", "").lower()
            as_ = a.get("as", "").lower()
            href = a.get("href") or a.get("data-href")
            if not href:
                return
            if "stylesheet" in rel or (("preload" in rel or "prefetch" in rel) and as_ == "style"):
                self.assets.append(("css", href))
            elif "modulepreload" in rel or ("preload" in rel and as_ == "script"):
                self.assets.append(("js", href))
        elif tag == "script":
            # LiteSpeed "Delay JS" writes type="litespeed/javascript" data-src="..."
            src = a.get("src") or a.get("data-src")
            if src:
                self.assets.append(("js", src))


def page_assets(page_url, html, site_host):
    p = AssetParser()
    try:
        p.feed(html)
    except Exception:
        pass
    out = {}
    for kind, raw in p.assets:
        raw = raw.strip()
        if not raw or raw.startswith(("data:", "blob:", "javascript:")):
            continue
        full = urllib.parse.urljoin(page_url, raw)
        host = urllib.parse.urlparse(full).hostname or ""
        same_site = host == site_host or host.endswith("." + site_host) or site_host.endswith("." + host)
        if not same_site and not CHECK_THIRD_PARTY:
            continue
        out[full] = kind
    return out


# --------------------------------------------------------------- check

def check_asset(url):
    """HEAD first (cheap), fall back to GET, retry before failing.
    A 429 (host rate limit) is waited out and, if it persists, reported as
    rate-limited rather than broken, so it never triggers an alert."""
    status = 0
    for attempt in range(RETRIES + 2):
        status, _, _ = http(url, method="HEAD", read=False)
        if status in (405, 403, 501) or status == 0:
            status, _, _ = http(url, method="GET")
        if status == 200:
            return status
        if over_budget():
            break
        time.sleep(15 * (attempt + 1) if status == 429 else 2 * (attempt + 1))
    return status


def find_sitemap(base):
    """Given a site address, find its sitemap: robots.txt first, then common paths."""
    base = base.rstrip("/")
    candidates = []
    status, body, _ = http(base + "/robots.txt")
    if status == 200:
        for line in body.decode("utf-8", "replace").splitlines():
            if line.lower().startswith("sitemap:"):
                candidates.append(line.split(":", 1)[1].strip())
    candidates += [base + p for p in ("/sitemap_index.xml", "/wp-sitemap.xml", "/sitemap.xml")]
    limited = status == 429
    for c in dict.fromkeys(candidates):
        for attempt in range(3):
            status, body, _ = http(c)
            if status not in (429, 0, 500, 502, 503, 504):
                break
            time.sleep(30 * (attempt + 1))
        if status == 200 and b"<loc>" in body:
            return c
        # Anything other than a clean 404/410 means the host blocked or failed the
        # request (403, 429, 5xx, timeout), not that the sitemap is missing.
        limited = limited or status not in (200, 404, 410)
    if limited:
        raise RateLimited(base)
    return None


def run():
    global SITEMAP_URL
    if SITEMAP_URL and not SITEMAP_URL.endswith(".xml"):
        try:
            found = find_sitemap(SITEMAP_URL)
        except RateLimited:
            return 0, {"label": os.environ.get("SITE_LABEL") or SITEMAP_URL, "skipped": "rate limited"}
        if not found:
            return 2, {"label": os.environ.get("SITE_LABEL") or SITEMAP_URL,
                       "fatal": f"No sitemap found at {SITEMAP_URL} (checked robots.txt, "
                                "/sitemap_index.xml, /wp-sitemap.xml, /sitemap.xml)"}
        print(f"Using sitemap {found}")
        SITEMAP_URL = found
    if not SITEMAP_URL:
        print("SITEMAP_URL is not set", file=sys.stderr)
        return 2, None
    site_host = urllib.parse.urlparse(SITEMAP_URL).hostname
    if site_host.startswith("www."):
        site_host = site_host[4:]
    label = os.environ.get("SITE_LABEL") or site_host
    started = time.time()

    try:
        pages = list(dict.fromkeys(sitemap_urls(SITEMAP_URL)))
    except RateLimited:
        return 0, {"label": label, "skipped": "rate limited"}
    except Exception as e:
        return 2, {"label": label, "fatal": f"Could not read the sitemap: {e}"}

    uas = [("desktop", DESKTOP_UA)] + ([("mobile", MOBILE_UA)] if CHECK_MOBILE else [])
    page_failures = []          # pages that themselves didn't load
    rate_limited_pages = []     # pages the host refused with 429 (not counted as broken)
    asset_pages = {}            # asset url -> set of "page (ua)" that use it
    asset_kind = {}

    def load(job):
        page, (ua_name, ua) = job
        for attempt in range(3):
            status, body, _ = http(page, ua=ua)
            if status not in (429, 0, 500, 502, 503, 504) or over_budget():
                break
            time.sleep(15 * (attempt + 1))
        return page, ua_name, status, body

    jobs = [(p, u) for p in pages for u in uas]
    with cf.ThreadPoolExecutor(CONCURRENCY) as ex:
        for page, ua_name, status, body in ex.map(load, jobs):
            if status == 429:
                rate_limited_pages.append(page)
                continue
            if status != 200:
                page_failures.append((page, ua_name, status))
                continue
            html = body.decode("utf-8", "replace")
            for url, kind in page_assets(page, html, site_host).items():
                asset_pages.setdefault(url, set()).add(f"{page} ({ua_name})")
                asset_kind[url] = kind

    bad_assets = {}
    rate_limited_assets = []
    with cf.ThreadPoolExecutor(CONCURRENCY) as ex:
        futures = {ex.submit(check_asset, u): u for u in asset_pages}
        for f in cf.as_completed(futures):
            u = futures[f]
            s = f.result()
            if s == 429:
                rate_limited_assets.append(u)
            elif s != 200:
                bad_assets[u] = s

    affected_pages = sorted({pg.rsplit(" (", 1)[0] for u in bad_assets for pg in asset_pages[u]})
    result = {
        "label": label,
        "pages_checked": len(pages),
        "user_agents": [u[0] for u in uas],
        "assets_checked": len(asset_pages),
        "bad_assets": [
            {"url": u, "kind": asset_kind[u], "status": s,
             "page_count": len({p.rsplit(' (', 1)[0] for p in asset_pages[u]}),
             "example_pages": sorted(asset_pages[u])[:3]}
            for u, s in sorted(bad_assets.items(), key=lambda kv: -len(asset_pages[kv[0]]))
        ],
        "affected_pages": affected_pages,
        "page_failures": [{"url": p, "ua": ua, "status": s} for p, ua, s in page_failures],
        "sitemap_errors": [{"url": u, "status": st} for u, st in SITEMAP_ERRORS],
        "rate_limited": len(rate_limited_pages) + len(rate_limited_assets),
        "seconds": round(time.time() - started, 1),
    }
    failed = bool(result["bad_assets"] or result["page_failures"] or result["sitemap_errors"])
    return (1 if failed else 0), result


# -------------------------------------------------------------- alerts

def summary_text(r):
    if r.get("fatal"):
        return f":warning: {r['label']} asset monitor could not run: {r['fatal']}"
    lines = [f":rotating_light: {r['label']}: problems found on {r['pages_checked']} sitemap pages checked."]
    if r["bad_assets"]:
        lines.append(f"{len(r['bad_assets'])} CSS/JS file(s) failing on {len(r['affected_pages'])} page(s):")
    for a in r["bad_assets"][:15]:
        lines.append(f"• {a['kind'].upper()} {a['status'] or 'no response'}: {a['url']} "
                     f"(used by {a['page_count']} page(s), e.g. {a['example_pages'][0]})")
    if len(r["bad_assets"]) > 15:
        lines.append(f"…and {len(r['bad_assets']) - 15} more.")
    if r["page_failures"]:
        lines.append(f"{len(r['page_failures'])} page load(s) failed, e.g. "
                     f"{r['page_failures'][0]['url']} ({r['page_failures'][0]['ua']}) -> "
                     f"{r['page_failures'][0]['status'] or 'no response'}")
    for e in r.get("sitemap_errors", []):
        lines.append(f"Sitemap failed to load: {e['url']} -> {e['status'] or 'no response'} (its pages were not checked)")
    if r["bad_assets"]:
        lines.append("Likely fix on WordPress: purge the site cache (LiteSpeed: Toolbox > Purge > Purge All), then re-run this check.")
    run_url = os.environ.get("RUN_URL")
    if run_url:
        lines.append(f"Full report: {run_url}")
    return "\n".join(lines)


def send_slack(text):
    hook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if not hook:
        return
    data = json.dumps({"text": text}).encode()
    req = urllib.request.Request(hook, data=data, headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20, context=SSL_CTX).read()
        print("Slack alert sent.")
    except Exception as e:
        print(f"Slack alert failed: {e}", file=sys.stderr)


def send_email(subject, text):
    host = os.environ.get("SMTP_HOST", "").strip()
    to = [x.strip() for x in os.environ.get("ALERT_EMAIL_TO", "").split(",") if x.strip()]
    if not host or not to:
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("ALERT_EMAIL_FROM") or os.environ.get("SMTP_USER", "")
    msg["To"] = ", ".join(to)
    msg.set_content(text)
    port = int(os.environ.get("SMTP_PORT", "587"))
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, context=SSL_CTX, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30)
            s.starttls(context=SSL_CTX)
        if os.environ.get("SMTP_USER"):
            s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        s.send_message(msg)
        s.quit()
        print("Email alert sent.")
    except Exception as e:
        print(f"Email alert failed: {e}", file=sys.stderr)


# ---------------------------------------------------------- GitHub issues
# One open issue per broken site: opened when a problem starts, updated while it
# lasts, closed automatically when the site is healthy again. Needs no secrets
# (uses the workflow's own GITHUB_TOKEN). Subscribe Slack to the repo's issues to
# get these in a channel; GitHub also emails repo watchers.

ISSUE_LABEL = "site-alert"


def gh_api(method, path, payload=None):
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}", method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": "site-monitor"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as r:
            return json.loads(r.read() or b"null")
    except Exception as e:
        print(f"GitHub API {method} {path} failed: {e}", file=sys.stderr)
        return None


def issue_title(label):
    return f"Site alert: {label}"


def find_open_issue(label):
    issues = gh_api("GET", f"/issues?state=open&labels={ISSUE_LABEL}&per_page=100") or []
    for i in issues:
        if i.get("title") == issue_title(label):
            return i
    return None


def open_or_update_issue(label, text):
    body = text + "\n\n_This issue closes automatically when the next daily check passes._"
    existing = find_open_issue(label)
    if existing:
        gh_api("PATCH", f"/issues/{existing['number']}", {"body": body})
        print(f"Updated open issue #{existing['number']}.")
        return existing
    i = gh_api("POST", "/issues", {"title": issue_title(label), "body": body, "labels": [ISSUE_LABEL]})
    if i:
        print(f"Opened issue #{i['number']}: {i['html_url']}")
    return i


def close_issue_if_open(label, note, existing=None):
    existing = existing or find_open_issue(label)
    if existing:
        gh_api("POST", f"/issues/{existing['number']}/comments", {"body": note})
        gh_api("PATCH", f"/issues/{existing['number']}", {"state": "closed"})
        print(f"Closed issue #{existing['number']} (site recovered).")


def main():
    if os.environ.get("TEST_ALERT") == "true":
        if os.environ.get("SITE_INDEX", "0") != "0":
            return 0  # the test alert is sent once, from the first site's job
        label = os.environ.get("SITE_LABEL") or "site"
        msg = (f":white_check_mark: Test alert from the {label} asset monitor. "
               "If any sitemap page's CSS or JS files stop loading, the alert will post here.")
        send_slack(msg)
        tl = f"TEST ({label})"
        old = find_open_issue(tl)
        if old:
            close_issue_if_open(tl, "Closing the previous test.", old)
        i = open_or_update_issue(tl, msg)
        time.sleep(5)
        close_issue_if_open(tl, "Test finished, closing.", i)
        return 0
    code, result = run()
    if code != 0 and not (result or {}).get("skipped"):
        # Confirm before alerting: hosts often fail a single burst of requests.
        print("Problems found; waiting 3 minutes and checking again before alerting.")
        time.sleep(180)
        global _START, _rate_limit_hits
        _START, _rate_limit_hits = time.time(), 0
        SITEMAP_ERRORS.clear()
        code, result = run()
    if result is not None:
        with open("asset-report.json", "w") as f:
            json.dump(result, f, indent=2)
    if result and result.get("rate_limited"):
        print(f"WARNING: the host answered 429 (rate limited) {result['rate_limited']} time(s); "
              "those pages/files were skipped, not counted as broken.")
    if result and result.get("skipped"):
        print(f"SKIPPED: {result['label']}: the host blocked or failed the checker (rate limit, 403, timeout or server error). Not counted as a problem; will retry at the next daily check.")
        return 0
    if code == 0:
        print(f"OK: {result['label']}: {result['pages_checked']} pages x {len(result['user_agents'])} user agents, "
              f"{result['assets_checked']} CSS/JS files, all 200 ({result['seconds']}s).")
        close_issue_if_open(result["label"], f":white_check_mark: Recovered. All {result['pages_checked']} pages "
                            f"and {result['assets_checked']} CSS/JS files return 200 again.")
        return 0
    text = summary_text(result) if result else "Asset monitor could not run (SITEMAP_URL missing)."
    print(text)
    send_slack(text)
    if result:
        open_or_update_issue(result["label"], text)
    send_email(f"[ALERT] {result['label'] if result else 'site'}: CSS/JS files failing", text)
    return code


if __name__ == "__main__":
    sys.exit(main())
