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
    AP -- person approves --> SEND[send_due<br/>suppression, cap, timing]
    SEND --> CRM[(CRM history)]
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
  company's own domain. Personal addresses are never harvested.
- **Approval before sending.** Every email and follow-up is its own approval request. `send`
  sends only approved, unused messages whose text still matches what was approved, skips
  suppressed recipients and leads that replied, waits the right number of days for follow-ups,
  and stops at a daily cap. Each email carries the sender's postal address, an unsubscribe line
  and a `List-Unsubscribe` header.
- **Drafts are linted.** Placeholders, links in first-touch emails, long bodies and out-of-order
  follow-ups get one rewrite, then the lead is skipped.

## Run it

```bash
export LEADS_USER_AGENT="AcmeLeadBot/1.0 (+https://acme.dev/bot)"
uv run lead-research run examples/campaign.toml --seeds seeds.txt   # add --search with BRAVE_API_KEY
uv run lead-research review
uv run lead-research approve <id> --by "Your Name"
uv run lead-research send examples/campaign.toml          # writes .eml files; --smtp to send
uv run lead-research suppress someone@example.com
uv run lead-research export > leads.csv
```

Nothing is sent by `run`. `send` without `--smtp` writes `.eml` files to `var/outbox`.

## Evals

Offline cases with fixed pages check that invented evidence is dropped, personal addresses are
rejected, required criteria disqualify, unsupported claims count as unknown, and bad drafts are
repaired once or never queued.

## Setup

```bash
uv sync
uv run pytest                      # 71 tests, no network or API key needed
uv run lead-research eval                  # offline eval set
cp .env.example .env               # then set LLM_* to use a real model
docker build -t lead-research . && docker run --rm lead-research eval
```

## Under the hood: teamcore

`src/teamcore` is the small core shared by all five agent repos. It is vendored (copied in) so
this repo's tests, CI and image depend on nothing outside it.

- **Models propose, code decides.** An `Agent` takes instructions and returns one validated
  pydantic object; a reply that fails validation goes back once with the error. Agents never act.
  Code checks their output against what was really retrieved, fetched or computed, and only code
  performs side effects.
- **Approvals are a gate in code.** `ApprovalStore.consume(request_id, payload)` succeeds only if
  a named person approved that exact payload (it is bound to a SHA-256 of it) and nobody has used
  the approval. Editing after approval voids it; consuming is one conditional `UPDATE`, so two
  workers can't both act.
- **Budgets.** Every run has a cap on model calls (and optionally tokens); revise loops have
  fixed caps on top.
- **Tracing.** Each run is a tree of spans with OpenTelemetry's fields (agent calls with token
  counts, tool calls, checks, side effects), written as JSON lines after emails, phone numbers
  and card-like numbers are masked.
- **Any OpenAI-compatible model.** `LLM_MODEL`, `LLM_BASE_URL` and `LLM_API_KEY` select OpenAI,
  [llm-gateway](https://github.com/thealirazadev/llm-gateway), vLLM or Ollama. Rate limits and
  server errors are retried with backoff and `Retry-After`.
- **Offline tests and evals.** `ScriptedLLM` replays fixed replies per agent, so every test and
  eval runs in CI with no network or API key.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                        # strict
uv run pytest --cov=lead_research --cov=teamcore
```

CI runs lint and strict typing, the tests on Python 3.12 and 3.13 with a 95% coverage floor, the
eval set, and a Docker build that runs the evals inside the image.

## Related

Five agent systems built on the same core:

- [support-desk](https://github.com/thealirazadev/support-desk): triage, grounded answers, safe order lookups, human escalation
- [job-apply](https://github.com/thealirazadev/job-apply): fit scoring, fact-checked CVs and cover letters, approved submission
- [dev-team](https://github.com/thealirazadev/dev-team): plan, build, test, capped fixer, reviewed deploys
- [data-analyst](https://github.com/thealirazadev/data-analyst): read-only SQL, typed stats, a critic, charts

## License

MIT
