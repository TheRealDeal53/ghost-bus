# Running your own copy

There are no accounts, API keys or databases to set up: the bus data is public and the model ships in the repository.

| | You need | Phone alerts | HTTPS |
|---|---|---|---|
| **A. Your computer** | Docker | no | no |
| **B. A small server (VPS)** | any Linux machine with 1 GB of memory, a domain name | no | automatic |
| **C. Render** | a free Render account | no | automatic |
| **D. Vercel** (how the live site runs) | a free Vercel account | yes | automatic |
| **E. AWS** | an AWS account | no | automatic |

Phone alerts need Vercel because they are built on its scheduler and queue. Everything else is the same code. Only AWS also gives you
the recorder: the copies of the feed that the models learn from.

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

## E. AWS

[`deploy/aws`](../deploy/aws) describes the whole setup as code, for [OpenTofu](https://opentofu.org) or Terraform. Nothing in it runs while nothing happens.

```
every 30 s ──► poll ──► S3 hot/ ──► pack, once an hour ──► S3 archive/ ──► cheaper storage after 30 days
a visitor ──► CloudFront ──► the site, in a function ◄──► S3 state/ (what its copies share about today)
silence, errors, spending ──► an email to you
```

**The recorder** is the reason to do this. The models are only as good as the days they have seen, and a laptop that records stops when its lid is closed. This one
does not. A finished hour becomes one file about 5 times smaller than the polls it came from. It is read back and compared before the polls are deleted, and
`ghostbus archive --unpack` turns it into the files the training code reads.

**The site** is the container from A in a Lambda function, with CloudFront in front.

```bash
EMAIL=you@example.com deploy/aws/deploy.sh recorder    # only the recorder. Shows what it will create, and waits for your yes
EMAIL=you@example.com deploy/aws/deploy.sh             # the recorder and the site
tofu -chdir=deploy/aws destroy                         # takes it all down, except a bucket that still holds recordings
```

It needs `tofu`, `docker`, and the `aws` command signed in to your account. AWS then sends an email that you have to confirm, or no alarm can reach you.

**What it would cost: less than a dollar a month**, with 10,000 visits. The recorder costs a little more each month because its archive grows, by about 3.8 GB.

| A month | List price | Left to pay after what AWS gives everyone for free |
|---|---|---|
| the recorder | $1.09, after a year $1.26 | $0.58, after a year $0.75 |
| the site | $1.27 | $0.09 |
| the alarms | $0.40 | nothing |
| **all of it** | **$2.77, after a year $2.94** | **$0.67, after a year $0.84** |

This is an estimate, not a bill: what the functions used in Amazon's containers ([`bench/aws_usage.json`](../bench/aws_usage.json)) times Amazon's public price list of December 18, 2026. They were measured
at 2 AM, when few buses run. If each of them took ten times as long, the list price would be $4.16 and what is left to pay would not change. A new account needs a payment card, and an
email arrives if the month heads for more than $5.

**What has been tried, and what has not.** Nobody has run this in a real AWS account yet. [`aws.yml`](../.github/workflows/aws.yml) tries it on every change:

| | How |
|---|---|
| ✅ the setup applies, applies again without a change, grows from the recorder to the site without losing anything, and comes down | `tofu` against [moto](https://github.com/getmoto/moto), a stand-in for AWS |
| ✅ schedules, queue, roles, alarms and the closed bucket are what they should be | the same |
| ✅ a recording comes back byte for byte; a late poll is not lost; a pack that does not read back deletes nothing | the real code against the stand-in's S3 |
| ✅ recorder and site do their work on the live feeds, in the memory they are given | inside Amazon's own Lambda containers, on the same kind of processor |
| ❌ CloudFront's rules and the spending alarm | the stand-in has neither, so they are only checked for form |
| ❌ whether AWS accepts every permission as written | the stand-in lets everything through |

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
