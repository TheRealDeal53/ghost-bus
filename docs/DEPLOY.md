# Running your own copy

There are no accounts, API keys or databases to set up: the bus data is public and the model ships in the repository.

| | You need | Phone alerts | HTTPS |
|---|---|---|---|
| **A. Your computer** | Docker | no | no |
| **B. A small server (VPS)** | any Linux machine with 1 GB of memory, a domain name | no | automatic |
| **C. Render** | a free Render account | no | automatic |
| **D. Vercel** (how the live site runs) | a free Vercel account | yes | automatic |

Phone alerts need Vercel because they are built on its scheduler and queue. Everything else is the same code.

## A. Your computer

```bash
docker build -f deploy/Dockerfile -t ghost-bus . && docker run -p 8000:8000 ghost-bus
```

Open http://localhost:8000. The first build takes 2 to 3 minutes; the site then uses about 110 MB of memory.

## B. A small server

1. Point your domain's DNS `A` record at the server, and open ports 80 and 443.
2. Install Docker: `curl -fsSL https://get.docker.com | sh`
3. Start it:

```bash
git clone https://github.com/TheRealDeal53/ghost-bus && cd ghost-bus
DOMAIN=bus.example.com docker compose -f deploy/vps/compose.yml up -d --build
```

[Caddy](https://caddyserver.com) gets the certificate and renews it. Both containers restart after a crash or a reboot.

| To | Run |
|---|---|
| update | `git pull` and the same `up -d --build` command |
| go back | `git checkout <older commit>` and the same command |
| read the logs | `docker compose -f deploy/vps/compose.yml logs -f site` |
| see only errors | `docker compose -f deploy/vps/compose.yml logs --no-log-prefix site \| grep '"level": "error"'` |
| check it from outside | `python3 scripts/watch.py https://bus.example.com` (exit code 1 = something is wrong) |

## C. Render

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/TheRealDeal53/ghost-bus)

It reads [`render.yaml`](../render.yaml). The same container is tested on every push, but this button itself has not been tried yet. Free Render
services sleep when idle, so the first visit is slow.

## D. Vercel

```bash
deploy/deploy.sh    # tests, deploys, checks the live site, and rolls back by itself if the check fails
```

It needs `data/ghostdb`, the archive behind the query box, which is too big for git. `ghostbus archive` records the feed and `ghostbus ingest direct --replay`
loads the recordings into the database. Copies built without it work, and the query box says so.

## What to watch

| Where | What it tells you |
|---|---|
| `/health` | is each part working, recent errors, and how accurate the live predictions have been |
| `/api/health` | the same for machines: 200 or 503 |
| `/api/errors` | crashes today and yesterday, grouped by what broke and where |
| `/api/metrics` | Prometheus counters and latency histograms |
| the log | one JSON object per line. Every response has an `X-Request-Id`; search the log for it to see what happened to that request |

[`watch.yml`](../.github/workflows/watch.yml) is scheduled to run `scripts/watch.py` against the live site every 30 minutes (GitHub can start scheduled jobs late or skip them). It fails, and GitHub sends an email, when the site is down,
unhealthy, or has logged a new server error. To send errors to a service such as Sentry instead, `Errors.add` in `python/ghostbus/obs.py` is the one place to change.
