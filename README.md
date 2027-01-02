# 🎄 Repo Elf

![Python](https://img.shields.io/badge/Python-3.11%2B-blue) ![Dependencies](https://img.shields.io/badge/dependencies-zero-brightgreen)

**A holiday personal dev assistant that lives on a [Fly Sprite](https://fly.io/sprites/).**

Repo Elf wakes up on its Sprite, reads your GitHub notifications,
assigned issues, and review-requested pull requests, scores everything,
and sorts it onto two lists:

- 🔴 **The Naughty list** — needs you now (security alerts, review
  requests, assignments, mentions)
- 🟢 **The Nice list** — can wait until after the cocoa

It serves the result as a festive web page, a JSON API, and a
downloadable Markdown daily briefing.

Built for **Fly.io Hack-mas 2026**. Zero dependencies — Python 3
standard library only, one file.

## Why a Sprite + connector?

The interesting part is what Repo Elf *doesn't* have: **no GitHub
token ever enters the Sprite.**

GitHub access goes through a [Sprites connector](https://docs.fly.io/sprites/concepts/connectors).
The credential is stored by Fly.io in the organization, and the elf
calls GitHub through the connector gateway:

```
http://sprite.internal/v1/gateway/github/<connection_id>/notifications
```

The connection id is **discovered at runtime** by running
`sprite-env connectors list` and picking the `github` connection's
`gateway_base_url` — nothing is hardcoded, and code the agent runs
(or a prompt that tricks it) cannot read or leak the key, because the
key is never on the Sprite.

## Architecture

```
┌──────────────────────────── Sprite ────────────────────────────┐
│                                                                │
│   app.py (stdlib http.server, :8080)                           │
│     │                                                          │
│     ├─ discover: sprite-env connectors list                    │
│     │     → gateway_base_url for provider "github"             │
│     │                                                          │
│     ├─ GET {gateway}/user                                      │
│     ├─ GET {gateway}/notifications?per_page=50                 │
│     ├─ GET {gateway}/search/issues?q=assignee:@me is:open      │
│     └─ GET {gateway}/search/issues?q=review-requested:@me ...  │
│                                                                │
│   score → de-duplicate → Naughty / Nice lists → cache 5 min    │
└──────────────────────────┬─────────────────────────────────────┘
                           │  connector gateway (credential held by Fly)
                           ▼
                        GitHub API
```

### Scoring

Each item gets a score from its notification reason
(`security_alert` > `review_requested` > `assign` > `mention` > …),
subject type, unread state, and age. Assigned issues start at 40,
review requests at 50; `bug`/`critical`/`security` labels add 25.
Score ≥ 45 lands on the Naughty list. Items appearing in several
sources are de-duplicated by URL, keeping the highest score.

### Graceful degradation

No connector and no token? Repo Elf serves clearly labelled demo
data (sample entries from the North Pole) instead of crashing, so
the page always renders. Connector errors are shown in a banner and
fall back to demo data too.

## Endpoints

| Path                 | What you get                                  |
| -------------------- | --------------------------------------------- |
| `/`                  | Web UI with the briefing and a refresh button |
| `/?refresh=1`        | Bypass the 5-minute cache and refetch         |
| `/briefing.md`       | Markdown briefing (download)                  |
| `/api/briefing.json` | The full briefing as JSON                     |
| `/healthz`           | `{"ok": true}`                                |

## Run it on a Sprite

1. Connect GitHub to your organization (dashboard → **Connectors** →
   **Add connection** → GitHub) and grant your Sprite access.
2. Copy this repo onto the Sprite, e.g. `~/repo-elf`.
3. Register it as a service:

   ```sh
   sprite-env services create http --http-port 8080 --restart always -- \
     /usr/bin/python3 /home/sprite/repo-elf/app.py
   ```

That's it — the elf discovers the connector by itself.

## Run it locally

```sh
# Demo mode (no credentials needed):
REPO_ELF_DEMO=1 python3 app.py
# → http://localhost:8080

# With your own GitHub token (local development only — never commit it):
GITHUB_TOKEN=ghp_... python3 app.py

# Or point at a connector gateway explicitly:
REPO_ELF_GATEWAY_BASE_URL=http://sprite.internal/v1/gateway/github/<connection_id> \
  python3 app.py
```

Environment variables: `PORT` (default `8080`),
`REPO_ELF_GATEWAY_BASE_URL`, `GITHUB_TOKEN`, `REPO_ELF_DEMO=1`.

## Tests

```sh
python3 -m unittest discover -s tests
```

## Branches

| Branch | Purpose | Status |
| --- | --- | --- |
| `main` | Stable code and docs | Maintained |
| `docs/readme-20270102` | 2027-01-02 maintenance notes | Merged into `main` |

## Recent maintenance

- 2027-01-02: dependency audit — zero third-party dependencies (Python >=3.11 standard library only), nothing to upgrade; no code change. GitHub/Gitee mirrors kept in sync.

## License

MIT — see [LICENSE](LICENSE). Made with 🎄 on a Fly Sprite.
