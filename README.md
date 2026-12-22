# lead-research

A sales research team: it finds companies that match your ideal client profile on the public
web, checks what it finds, scores each lead with reasons, and drafts outreach that a person
approves before anything is sent.

```mermaid
flowchart LR
    ICP[Campaign: ICP + sender] --> PL[Query planner]
    PL --> S[Brave Search API]
    SEED[Seed list] --> C
    S --> PR[Prospect agent<br/>picks real results only] --> C[Candidates]
    C --> F[Polite fetcher<br/>robots.txt, public hosts, rate limit]
    F --> EN[Enrichment agent<br/>profile + quoted evidence]
    EN --> V{Verify quotes<br/>and contact in code}
    V --> QA[Qualification agent<br/>criterion met / not / unknown]
    QA --> SC[Score in code<br/>weights, required criteria]
    SC -- best leads --> OUT[Outreach agent<br/>email + follow-ups]
    OUT --> AP[(Approval queue)]
    AP -- person approves<br/>in the review screen --> SEND[send_due<br/>suppression, cap, timing]
    SEND -- SMTP --> MAIL((Prospect))
    SEND --> CRM[(CRM: Postgres)]
    MAIL -- reply, bounce,<br/>unsubscribe --> IN[Inbox reader<br/>IMAP]
    IN --> CRM
    CRM -- leads, statuses,<br/>sent emails --> HS[HubSpot]
```

## Guardrails

- **Public sources, politely.** Search goes through an official API, not scraped result pages.
  Pages are fetched only from public hosts (private and loopback addresses are refused, and every
  redirect hop is checked again), only where robots.txt allows the bot, one request per host
  every two seconds, with a size cap. A robots file that can't be read counts as "keep out". The
  user agent must say how to reach you.
- **No invented prospects or facts.** A prospect must be one of the search results. Every evidence
  quote must appear word for word on the page it cites, or it is dropped. A criterion the model
  calls met without valid evidence counts as unknown.
- **Explained scores.** The model only judges each criterion; code computes the score from the
  campaign's weights. A required criterion that is not met disqualifies.
- **Role addresses only.** The contact must be a role address (hello@, sales@...) published on the
  company's own domain, as a mailto link or written out in the page text. Personal addresses are
  never harvested.
- **Approval before sending.** Every email and follow-up is its own approval request. `send`
  sends only approved, unused messages whose text still matches what was approved, skips
  suppressed recipients and leads that replied, waits the right number of days for follow-ups,
  and stops at a daily cap. Each email carries the sender's postal address, an unsubscribe line
  and a `List-Unsubscribe` header.
- **Replies stop the sequence.** `inbox` reads the reply mailbox over IMAP and matches each
  message to the lead by its `In-Reply-To` / `References` headers (every sent email's
  `Message-ID` is stored), then by sender. A reply marks the lead replied, so its follow-ups are
  held. An unsubscribe request suppresses the address even when no lead matches. A permanent
  bounce (a 5.x.x delivery report) suppresses the address and marks the lead bounced; delays and
  out-of-office replies change nothing. Processed mail is tagged with an IMAP keyword rather than
  marked read, so the team still sees every reply as new.
- **Drafts are linted.** Placeholders, links in first-touch emails, long bodies and out-of-order
  follow-ups get one rewrite, then the lead is skipped.

## Run it

```bash
export LEADS_USER_AGENT="AcmeLeadBot/1.0 (+https://acme.dev/bot)"
uv run lead-research run examples/campaign.toml --seeds seeds.txt   # add --search with BRAVE_API_KEY
uv run lead-research review                                # or the review screen, below
uv run lead-research approve <id> --by "Your Name"
uv run lead-research send examples/campaign.toml          # writes .eml files; --smtp to send
uv run lead-research inbox                                 # replies, unsubscribes, bounces
uv run lead-research hubspot-sync
uv run lead-research suppress someone@example.com
uv run lead-research export > leads.csv
```

Nothing is sent by `run`. `send` without `--smtp` writes `.eml` files to `var/outbox`. In
production `run`, `send --smtp`, `inbox` and `hubspot-sync` are batch jobs on a schedule (cron,
a Kubernetes CronJob, a scheduled container); `serve` is the only long-running process.

### Review screen

```bash
APPROVERS="sam:a-long-random-token-1,lee:another-long-token-2" \
LEADS_API_TOKEN=change-me uv run lead-research serve --workers 2
```

| Route | Auth | What it does |
| --- | --- | --- |
| `GET /approvals` | HTTP Basic (reviewer name and token) | Drafts waiting for review |
| `GET /approvals/{id}` | HTTP Basic | The email exactly as it will be sent (To, Subject, timing, body), with Approve and Reject |
| `GET /api/approvals`, `POST /api/approvals/{id}/decision` | bearer (reviewer token) | The same decisions as JSON |
| `GET /leads` | bearer (`LEADS_API_TOKEN`) | Scored leads with their status and reasons |
| `GET /healthz`, `GET /readyz` | none | Liveness, and readiness (database reachable) |

Every decision records the reviewer's name. Form posts carry a per-reviewer HMAC token and must
come from the same origin; routes are rate limited per caller in the database, so the limit holds
across workers and replicas. Approving does not send: `send` does, through the same hash-bound,
single-use check, so an edit after approval voids it.

With Postgres, and optionally the OpenTelemetry collector and Prometheus with the alert rules in
`deploy/` (model errors and latency, token spikes, bounce rate over 5%, unsubscribe rate over 2%):

```bash
cp .env.example .env              # set LLM_*, APPROVERS, LEADS_API_TOKEN, POSTGRES_PASSWORD
docker compose up --build
docker compose --profile observability up --build
```

## Integrations

| Piece | Production | Demo and tests |
| --- | --- | --- |
| Search | Brave Search API, retried on rate limits | seed lists, canned results |
| Sending | Any SMTP relay (`SMTP_SECURITY` starttls, ssl or none), certificate verified | `.eml` files; tests use a real SMTP server (aiosmtpd) with TLS |
| Replies and bounces | IMAP mailbox (`IMAP_*`), RFC 3464 delivery reports, RFC 3834 auto-replies | tests run against GreenMail (a real SMTP and IMAP server) in CI |
| CRM | HubSpot (CRM API v3, associations v4): companies, contacts, lead status, a note per sent email | local CRM only |
| Storage | Postgres (leads, messages, suppressions, approvals, rate limits) | SQLite |
| Telemetry | OTLP to any OpenTelemetry collector | JSON lines in `var/traces.jsonl` |

HubSpot sync is one way and idempotent: companies and contacts are looked up by domain and email
before they are created, their ids are stored locally, and each sent email becomes one note. It
needs a private app token with read and write scopes for companies and contacts (notes come with
the contacts scope). The local CRM stays the source of truth for who may be emailed.

## What still needs your credentials

Everything above runs in CI without accounts. To use it for real you provide:

- `LLM_*`: a model endpoint and key. The offline evals check the guardrails; how well a given
  model researches and writes is only measured once it runs on your key.
- `BRAVE_API_KEY` for search (or bring your own seed lists).
- `SMTP_*` for a sending domain with SPF, DKIM and DMARC set up, and `IMAP_*` for the mailbox
  replies go to. The SMTP and IMAP code is tested against real servers, but not your provider.
- `HUBSPOT_TOKEN`. The sync is tested against HubSpot's documented request and response shapes,
  not a live portal, so run it once against a sandbox portal first.

## Evals

Offline cases with fixed pages check that invented evidence is dropped, personal addresses are
rejected, required criteria disqualify, unsupported claims count as unknown, and bad drafts are
repaired once or never queued.

## Setup

```bash
uv sync
uv run pytest                      # no network or API key needed
uv run lead-research eval                  # offline eval set
cp .env.example .env               # then set LLM_* to use a real model
docker build -t lead-research . && docker run --rm lead-research eval
```

## Under the hood: teamcore

`src/teamcore` is the small core shared by all five agent repos. It is vendored (copied in, the
same in every repo) so this repo's tests, CI and image depend on nothing outside it. A test fails
if this copy no longer matches its recorded checksums, which ship with the core;
`scripts/sync_core.py` records them and copies a change across.

- **Models propose, code decides.** An `Agent` takes instructions and returns one validated
  pydantic object; a reply that fails validation goes back once with the error. Agents never act.
  Code checks their output against what was really retrieved, fetched or computed, and only code
  performs side effects.
- **Approvals are a gate in code.** `ApprovalStore.consume(request_id, payload)` succeeds only if
  a named person approved that exact payload (bound to its SHA-256) and nobody has used the
  approval. Editing after approval voids it; consuming is one conditional `UPDATE`, so two workers
  can't both act. Reviewers decide in a web screen or over a JSON API (see Review screen
  above).
- **Storage on SQLite or Postgres.** Every store uses SQLAlchemy Core. `DATABASE_URL` takes a
  SQLite path for one host or a `postgresql://` URL for anything shared; CI runs the store tests on
  both.
- **Schema migrations.** Alembic histories for the core's tables and this team's, applied on first
  use under a lock or as a release step with `lead-research db upgrade` (`DB_AUTO_MIGRATE=false`).
  Tests fail if the migrations and the table definitions disagree.
- **Budgets and caps.** Every run has a cap on model calls (and optionally tokens); revise loops
  have fixed caps on top. The model client caps in-flight calls per process.
- **Retries where they belong.** Model and third-party HTTP calls retry 429s, 5xx and timeouts
  with backoff, jitter and `Retry-After`; other errors fail at once with the status. A request that
  creates something is never repeated once it may have taken effect.
- **Observability.** Every step is a span and every model call records latency, tokens and outcome.
  Set `OTEL_EXPORTER_OTLP_ENDPOINT` and traces and metrics go to any OpenTelemetry collector;
  `deploy/` has a collector config, a Prometheus config and alert rules. Emails, phone numbers and
  card-like numbers are masked before anything leaves the process.
- **Secrets from files.** Any secret setting also reads `<NAME>_FILE` (Docker and Kubernetes
  secrets), which wins over the variable.
- **HTTP services.** Shared building blocks: bearer auth, rate limits and failed sign-in throttling
  per client address stored in the database (so they hold across replicas), paged lists, routes
  that never block the event loop, `/healthz` and `/readyz`, and strict security headers.
- **Any OpenAI-compatible model.** `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY` select OpenAI,
  [llm-gateway](https://github.com/thealirazadev/llm-gateway), vLLM or Ollama.
- **Offline tests and evals.** `ScriptedLLM` replays fixed replies per agent, so every test and
  eval runs in CI with no network or API key.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                        # strict
uv run pytest --cov=lead_research --cov=teamcore
```

CI runs lint and strict typing, the tests on Python 3.12 and 3.13 against Postgres and GreenMail
(a real SMTP and IMAP server) with a 95% coverage floor, the eval set, and a Docker build that
runs the evals inside the image. Set `TEST_DATABASE_URL` and `GREENMAIL_HOST` to run those parts
locally.

## Related

Five agent systems built on the same core:

- [support-desk](https://github.com/thealirazadev/support-desk): triage, grounded answers, safe order lookups, human escalation
- [job-apply](https://github.com/thealirazadev/job-apply): fit scoring, fact-checked CVs and cover letters, approved submission
- [dev-team](https://github.com/thealirazadev/dev-team): plan, build, test, capped fixer, reviewed deploys
- [data-analyst](https://github.com/thealirazadev/data-analyst): read-only SQL, typed stats, a critic, charts

## License

MIT
