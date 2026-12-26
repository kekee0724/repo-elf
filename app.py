#!/usr/bin/env python3
"""Repo Elf — a tiny holiday personal dev assistant that lives on a Fly Sprite.

Zero dependencies: Python standard library only.

Repo Elf reads your GitHub notifications, assigned issues and
review-requested pull requests through a Sprites connector gateway
(the GitHub credential never enters the Sprite), scores everything,
sorts it onto the "Naughty list" (needs you now) or the "Nice list"
(can wait), and serves a daily briefing as a web page, JSON, and
Markdown.

Configuration (all optional):
  PORT                         Port to listen on (default 8080).
  REPO_ELF_GATEWAY_BASE_URL    Explicit connector gateway base URL,
                               e.g. http://sprite.internal/v1/gateway/github/<connection_id>
  GITHUB_TOKEN                 Fallback for local runs: talk to
                               api.github.com directly with this token.
                               Never commit a real token.
  REPO_ELF_DEMO=1              Force demo data.

If no gateway and no token are available, Repo Elf serves clearly
labelled demo data instead of failing.
"""

from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "Repo Elf"
VERSION = "1.0.0"
CACHE_TTL_SECONDS = 300
HTTP_TIMEOUT = 15

# ---------------------------------------------------------------------------
# Connector discovery
# ---------------------------------------------------------------------------

_gateway_cache: dict = {"url": None, "checked_at": 0.0}
_gateway_lock = threading.Lock()


def discover_gateway() -> str | None:
    """Find the GitHub connector gateway base URL for this Sprite.

    Order: explicit env var, then `sprite-env connectors list` (the
    connection id is discovered at runtime, never hardcoded).
    """
    env_url = os.environ.get("REPO_ELF_GATEWAY_BASE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")

    now = time.time()
    with _gateway_lock:
        if now - _gateway_cache["checked_at"] < CACHE_TTL_SECONDS:
            return _gateway_cache["url"]

    url = None
    sprite_env = shutil.which("sprite-env")
    if sprite_env:
        try:
            out = subprocess.run(
                [sprite_env, "connectors", "list"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if out.returncode == 0:
                data = json.loads(out.stdout)
                for conn in data.get("connections", []):
                    if conn.get("provider") == "github" and conn.get("gateway_base_url"):
                        url = conn["gateway_base_url"].rstrip("/")
                        break
        except (OSError, ValueError, subprocess.SubprocessError):
            url = None

    with _gateway_lock:
        _gateway_cache["url"] = url
        _gateway_cache["checked_at"] = now
    return url


class GitHubClient:
    """Minimal GitHub REST client over a connector gateway or direct API."""

    def __init__(self) -> None:
        self.gateway = None if os.environ.get("REPO_ELF_DEMO") == "1" else discover_gateway()
        self.token = os.environ.get("GITHUB_TOKEN", "").strip() or None
        if self.gateway:
            self.base = self.gateway
            self.mode = "connector"
        elif self.token:
            self.base = "https://api.github.com"
            self.mode = "token"
        else:
            self.base = None
            self.mode = "demo"

    def get(self, path: str, params: dict | None = None):
        if not self.base:
            raise RuntimeError("no GitHub access configured")
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"repo-elf/{VERSION}",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        if self.mode == "token" and self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Scoring — the Naughty / Nice lists
# ---------------------------------------------------------------------------

REASON_WEIGHTS = {
    "security_alert": 60,
    "review_requested": 45,
    "assign": 40,
    "mention": 35,
    "team_mention": 25,
    "author": 20,
    "comment": 15,
    "state_change": 10,
    "subscribed": 5,
    "ci_activity": 5,
}
TYPE_WEIGHTS = {"PullRequest": 10, "Issue": 8, "Release": 2, "Discussion": 4}
URGENT_THRESHOLD = 45


def _age_days(iso_ts: str | None) -> float:
    if not iso_ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400)


def score_notification(n: dict) -> int:
    score = REASON_WEIGHTS.get(n.get("reason", ""), 10)
    score += TYPE_WEIGHTS.get((n.get("subject") or {}).get("type", ""), 0)
    if n.get("unread"):
        score += 10
    # Fresh things matter; very stale things get a small "still waiting" bump.
    age = _age_days(n.get("updated_at"))
    if age < 1:
        score += 10
    elif age > 7:
        score += 5
    return score


def score_issue(item: dict, kind: str) -> int:
    score = 50 if kind == "review" else 40
    labels = {lbl.get("name", "").lower() for lbl in item.get("labels", [])}
    if labels & {"bug", "critical", "urgent", "security", "p0", "p1"}:
        score += 25
    if item.get("comments", 0) >= 5:
        score += 5
    age = _age_days(item.get("updated_at"))
    if age < 1:
        score += 10
    elif age > 14:
        score += 10  # gathering dust in the workshop
    if item.get("draft"):
        score -= 20
    return score


def _repo_of(item: dict) -> str:
    repo = item.get("repository") or {}
    if repo.get("full_name"):
        return repo["full_name"]
    url = item.get("repository_url", "")
    parts = url.rstrip("/").split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 else "unknown"


def _web_url(api_url: str | None, fallback: str = "") -> str:
    if not api_url:
        return fallback
    # https://api.github.com/repos/o/r/pulls/1 -> https://github.com/o/r/pull/1
    url = api_url.replace("https://api.github.com/repos/", "https://github.com/")
    url = url.replace("/pulls/", "/pull/")
    return url


def normalize(client: GitHubClient) -> dict:
    """Fetch everything and build the briefing structure."""
    user = client.get("/user")
    notifications = client.get("/notifications", {"per_page": 50})
    assigned = client.get("/search/issues", {
        "q": "assignee:@me is:open", "per_page": 30, "sort": "updated",
    }).get("items", [])
    reviews = client.get("/search/issues", {
        "q": "review-requested:@me is:pr is:open", "per_page": 30, "sort": "updated",
    }).get("items", [])

    items = []
    for n in notifications:
        subj = n.get("subject") or {}
        items.append({
            "kind": "notification",
            "title": subj.get("title", "(no title)"),
            "repo": _repo_of(n),
            "url": _web_url(subj.get("url"), (n.get("repository") or {}).get("html_url", "")),
            "reason": n.get("reason", ""),
            "type": subj.get("type", ""),
            "unread": bool(n.get("unread")),
            "updated_at": n.get("updated_at"),
            "score": score_notification(n),
        })
    for it in assigned:
        items.append({
            "kind": "assigned",
            "title": it.get("title", "(no title)"),
            "repo": _repo_of(it),
            "url": it.get("html_url", ""),
            "reason": "assigned to you",
            "type": "PullRequest" if "pull_request" in it else "Issue",
            "unread": False,
            "updated_at": it.get("updated_at"),
            "score": score_issue(it, "assigned"),
        })
    for it in reviews:
        items.append({
            "kind": "review",
            "title": it.get("title", "(no title)"),
            "repo": _repo_of(it),
            "url": it.get("html_url", ""),
            "reason": "review requested",
            "type": "PullRequest",
            "unread": False,
            "updated_at": it.get("updated_at"),
            "score": score_issue(it, "review"),
        })

    # De-duplicate by URL, keeping the highest score.
    by_url: dict[str, dict] = {}
    for it in items:
        key = it["url"] or f"{it['repo']}:{it['title']}"
        if key not in by_url or it["score"] > by_url[key]["score"]:
            by_url[key] = it
    items = sorted(by_url.values(), key=lambda x: -x["score"])

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": client.mode,
        "user": user.get("login", ""),
        "counts": {
            "notifications": len(notifications),
            "assigned": len(assigned),
            "reviews": len(reviews),
            "total": len(items),
            "urgent": sum(1 for i in items if i["score"] >= URGENT_THRESHOLD),
        },
        "naughty": [i for i in items if i["score"] >= URGENT_THRESHOLD],
        "nice": [i for i in items if i["score"] < URGENT_THRESHOLD],
    }


DEMO_BRIEFING = {
    "mode": "demo",
    "user": "demo-elf",
    "counts": {"notifications": 3, "assigned": 2, "reviews": 1, "total": 5, "urgent": 2},
    "naughty": [
        {"kind": "review", "title": "[demo] Add sleigh telemetry to the gift pipeline",
         "repo": "north-pole/sleigh", "url": "https://github.com", "reason": "review requested",
         "type": "PullRequest", "unread": True, "updated_at": None, "score": 70},
        {"kind": "notification", "title": "[demo] Security alert: reindeer token scope too broad",
         "repo": "north-pole/stable", "url": "https://github.com", "reason": "security_alert",
         "type": "Issue", "unread": True, "updated_at": None, "score": 78},
    ],
    "nice": [
        {"kind": "assigned", "title": "[demo] Polish the workshop README",
         "repo": "north-pole/workshop", "url": "https://github.com", "reason": "assigned to you",
         "type": "Issue", "unread": False, "updated_at": None, "score": 40},
        {"kind": "notification", "title": "[demo] v2.4.0 of tinsel-lib released",
         "repo": "north-pole/tinsel-lib", "url": "https://github.com", "reason": "subscribed",
         "type": "Release", "unread": False, "updated_at": None, "score": 7},
        {"kind": "notification", "title": "[demo] New comment on the cookie RFC",
         "repo": "north-pole/cookies", "url": "https://github.com", "reason": "comment",
         "type": "Issue", "unread": False, "updated_at": None, "score": 23},
    ],
}


# ---------------------------------------------------------------------------
# Briefing cache
# ---------------------------------------------------------------------------

_cache: dict = {"briefing": None, "fetched_at": 0.0, "error": None}
_cache_lock = threading.Lock()


def get_briefing(force: bool = False) -> dict:
    now = time.time()
    with _cache_lock:
        if not force and _cache["briefing"] and now - _cache["fetched_at"] < CACHE_TTL_SECONDS:
            return _cache["briefing"]
    client = GitHubClient()
    error = None
    if client.mode == "demo":
        briefing = dict(DEMO_BRIEFING)
        briefing["generated_at"] = datetime.now(timezone.utc).isoformat()
    else:
        try:
            briefing = normalize(client)
        except Exception as exc:  # degrade gracefully, never 500 the page
            error = f"{type(exc).__name__}: {exc}"
            briefing = dict(DEMO_BRIEFING)
            briefing["mode"] = "demo-fallback"
            briefing["generated_at"] = datetime.now(timezone.utc).isoformat()
    briefing["error"] = error
    with _cache_lock:
        _cache["briefing"] = briefing
        _cache["fetched_at"] = now
    return briefing


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def briefing_markdown(b: dict) -> str:
    lines = [
        f"# 🎄 Repo Elf daily briefing",
        "",
        f"- Generated: {b['generated_at']}",
        f"- Source: {b['mode']}" + (" (demo data — no GitHub connector found)"
                                    if b["mode"].startswith("demo") else ""),
        f"- Notifications: {b['counts']['notifications']} · "
        f"Assigned: {b['counts']['assigned']} · "
        f"Reviews requested: {b['counts']['reviews']}",
        "",
        "## 🔴 Naughty list — needs you now",
        "",
    ]
    if b["naughty"]:
        for i in b["naughty"]:
            lines.append(f"- [{i['score']}] [{i['title']}]({i['url']}) — "
                         f"`{i['repo']}` · {i['reason']}")
    else:
        lines.append("- Nothing urgent. The workshop is calm. ☕")
    lines += ["", "## 🟢 Nice list — can wait", ""]
    if b["nice"]:
        for i in b["nice"]:
            lines.append(f"- [{i['score']}] [{i['title']}]({i['url']}) — "
                         f"`{i['repo']}` · {i['reason']}")
    else:
        lines.append("- All clear.")
    lines += ["", "---", "Made by Repo Elf, living on a Fly Sprite. 🧝"]
    return "\n".join(lines) + "\n"


def _item_html(i: dict) -> str:
    title = html.escape(i["title"])
    repo = html.escape(i["repo"])
    reason = html.escape(i["reason"].replace("_", " "))
    url = html.escape(i["url"], quote=True)
    unread = '<span class="dot" title="unread"></span>' if i["unread"] else ""
    return (f'<li>{unread}<span class="score">{i["score"]}</span>'
            f'<a href="{url}" target="_blank" rel="noopener">{title}</a>'
            f'<span class="meta">{repo} · {reason}</span></li>')


def page_html(b: dict) -> str:
    demo_banner = ""
    if b["mode"].startswith("demo"):
        demo_banner = ('<div class="banner">🧝 Demo data — no GitHub connector '
                       'was found on this Sprite, so the elf is showing '
                       'sample entries.</div>')
    if b.get("error"):
        demo_banner += f'<div class="banner warn">Connector error: {html.escape(b["error"])}</div>'
    naughty = "".join(_item_html(i) for i in b["naughty"]) or \
        '<li class="empty">Nothing urgent. The workshop is calm. ☕</li>'
    nice = "".join(_item_html(i) for i in b["nice"]) or \
        '<li class="empty">All clear.</li>'
    c = b["counts"]
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>🎄 Repo Elf — daily briefing</title>
<style>
 body{{font-family:system-ui,-apple-system,sans-serif;background:#0d2818;color:#f4f1e6;
      margin:0;padding:2rem 1rem;}}
 main{{max-width:820px;margin:0 auto;}}
 h1{{font-size:2.2rem;margin:.2em 0;}} .sub{{color:#b7d3c0;}}
 .banner{{background:#5c4a12;border:1px solid #c9a227;border-radius:8px;
         padding:.7rem 1rem;margin:1rem 0;}}
 .warn{{background:#5c1a12;border-color:#c94f27;}}
 .stats{{display:flex;gap:.8rem;flex-wrap:wrap;margin:1.2rem 0;}}
 .stat{{background:#14351f;border:1px solid #2c5c3a;border-radius:10px;
       padding:.7rem 1.1rem;text-align:center;}}
 .stat b{{display:block;font-size:1.5rem;}}
 section{{background:#102e1b;border:1px solid #2c5c3a;border-radius:12px;
         padding:1rem 1.4rem;margin:1rem 0;}}
 ul{{list-style:none;padding:0;}} li{{padding:.45rem 0;border-bottom:1px solid #1d4529;
    display:flex;gap:.6rem;align-items:baseline;flex-wrap:wrap;}}
 li:last-child{{border-bottom:none;}} .empty{{color:#b7d3c0;}}
 a{{color:#ffd97a;text-decoration:none;}} a:hover{{text-decoration:underline;}}
 .score{{background:#c0392b;color:#fff;border-radius:999px;padding:.05rem .55rem;
        font-size:.8rem;font-weight:700;}}
 section.nice .score{{background:#27784a;}}
 .meta{{color:#9dbfa8;font-size:.85rem;}}
 .dot{{width:.55rem;height:.55rem;border-radius:50%;background:#ff5a4e;flex:none;
      align-self:center;}}
 .actions a{{display:inline-block;background:#c0392b;color:#fff;border-radius:8px;
            padding:.55rem 1.1rem;margin-right:.6rem;font-weight:600;}}
 .actions a.alt{{background:#27784a;}}
 footer{{color:#7fa58c;font-size:.85rem;margin-top:1.5rem;}}
</style></head><body><main>
<h1>🎄 Repo Elf</h1>
<p class="sub">Your holiday dev assistant, living on a Fly Sprite.
Briefing for <b>{html.escape(b.get('user') or 'you')}</b> ·
generated {html.escape(b['generated_at'])} · source: {html.escape(b['mode'])}</p>
{demo_banner}
<div class="stats">
 <div class="stat"><b>{c['urgent']}</b>urgent</div>
 <div class="stat"><b>{c['notifications']}</b>notifications</div>
 <div class="stat"><b>{c['assigned']}</b>assigned</div>
 <div class="stat"><b>{c['reviews']}</b>reviews</div>
</div>
<p class="actions"><a href="/?refresh=1">↻ Refresh briefing</a>
<a class="alt" href="/briefing.md">⬇ Export Markdown</a>
<a class="alt" href="/api/briefing.json">JSON</a></p>
<section><h2>🔴 Naughty list — needs you now</h2><ul>{naughty}</ul></section>
<section class="nice"><h2>🟢 Nice list — can wait</h2><ul>{nice}</ul></section>
<footer>Repo Elf v{VERSION} · GitHub data arrives via a Sprites connector —
the credential never enters this Sprite. 🧝</footer>
</main></body></html>"""


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = f"RepoElf/{VERSION}"

    def log_message(self, fmt, *args):  # keep logs quiet-ish
        print(f"{self.address_string()} {fmt % args}", flush=True)

    def _send(self, body: bytes, content_type: str, status: int = 200,
              extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        force = query.get("refresh", ["0"])[0] == "1"
        if parsed.path == "/healthz":
            self._send(b'{"ok": true}', "application/json")
        elif parsed.path == "/":
            b = get_briefing(force=force)
            self._send(page_html(b).encode(), "text/html; charset=utf-8")
        elif parsed.path == "/api/briefing.json":
            b = get_briefing(force=force)
            self._send(json.dumps(b, indent=2).encode(), "application/json")
        elif parsed.path == "/briefing.md":
            b = get_briefing(force=force)
            self._send(briefing_markdown(b).encode(),
                       "text/markdown; charset=utf-8",
                       extra={"Content-Disposition":
                              'attachment; filename="repo-elf-briefing.md"'})
        else:
            self._send("Not found — the elf looked everywhere. 🎄".encode(),
                       "text/plain; charset=utf-8", status=404)


def main():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Repo Elf v{VERSION} listening on :{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
