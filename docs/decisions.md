# Decisions

## The core is vendored, and checked for drift

Each agent system lives in its own repository so it can be read, run and deployed alone. They
share `teamcore`. It is copied into `src/teamcore` (tests in `tests/core`) rather than installed
from another repository, so CI and Docker builds never depend on a second repo being reachable or
public. A published package was weighed and set aside for now: it would add a release step and a
second repository to every change, for code that changes together with the teams that use it.

Copies are kept identical by a check, not by hope. `tests/core/core.sha256` records a checksum of
every core file and `tests/core/test_vendored.py` fails CI if a file no longer matches it, so a
core edit made without the sync step fails. The check runs inside one repository: it cannot see
the other copies, so a change recorded here but never copied across is not caught. Change the
core in one repository, run `python scripts/sync_core.py --record`, then `python
scripts/sync_core.py ../<other repo>` for each of the others, and compare the manifests if in
doubt.

## Models propose, code decides

No agent performs a side effect. Agents return pydantic objects; code validates them against
what was really retrieved, fetched or computed, and only code sends, submits, writes or deploys.
Prompts still ask for good behaviour, but no guarantee depends on a prompt being obeyed.

## Approvals bind to a hash and are single use

A boolean "approved" flag invites two bugs: acting on a payload that was edited after approval,
and acting twice when two workers pick up the same job. `ApprovalStore` stores a SHA-256 of the
canonical JSON payload. `consume()` is one conditional `UPDATE ... WHERE status = 'approved' AND
payload_hash = ? AND consumed_at IS NULL`, so it succeeds once, for the exact payload approved.
Side effects consume before they act: a crash can lose an action, which needs a fresh approval,
but can never repeat one.

## Structured output, validated anyway

The client asks for JSON-schema output when the server supports it, but every reply is validated
with pydantic regardless. A reply that fails validation goes back once with the error. One repair
fixes most formatting slips; more would let a confused model burn the budget.

## Retries live in the client, revisions live in the pipeline

Transport problems (429, 5xx, timeouts) are retried with backoff and jitter in the client.
Content problems (an ungrounded answer, a failing test, a critic's objection) are handled by the
pipeline with an explicit cap, because only the pipeline knows what a second attempt should change.

## Public sources, through an API

Search goes through Brave's search API rather than scraping a search engine's result pages,
which their terms forbid. Pages are fetched only from public hosts, only where robots.txt allows
the bot, slowly, and every redirect hop is checked again so a crafted link cannot reach internal
addresses.

## Evidence must be quoted

Every evidence quote must appear word for word on the page it cites, or it is dropped, and a
criterion the model calls met without valid evidence counts as unknown. The score is computed in
code from the campaign's weights, so each point can be explained.

## Role addresses only

The contact must be a role address published on the company's own domain. The system does not
look for personal email addresses, by design.

## Postgres for anything shared

The CRM, the approval queue and the rate limits use SQLAlchemy Core, so one host can run on a
SQLite file and anything with more than one worker or replica uses Postgres. The review screen,
the sender and the inbox reader can then run as separate processes against one database, and the
"consume an approval once" rule still holds because it is a single conditional `UPDATE`.

## Matching replies by Message-ID

Every sent email gets its own `Message-ID`, stored with the message. Replies and delivery reports
quote it, so a reply from a colleague at the same company, or from a different address, still
finds the right lead. The sender's address is only the fallback.

## Opt-outs win over tidy records

An unsubscribe request suppresses the address even when it matches no lead, and a reply never
moves a lead out of unsubscribed or bounced. A hard bounce suppresses the address at once, because
repeated sends to dead addresses damage the sending domain for every future campaign.

## Keywords, not "read"

The inbox reader tags processed mail with the IMAP keyword `$LeadResearch` and reads with
`BODY.PEEK`, so it never marks anything as read: a person still sees each reply as new. Servers
that don't allow custom keywords fall back to `\Seen`.

## HubSpot is a mirror

HubSpot gets companies, contacts, lead status and a note per sent email, one way. Suppression and
approvals stay in the local database, because they decide what may be sent and must not depend on
a third-party API being reachable or on someone editing a field there.

## Reviews in a browser, sending on a schedule

Approving in the review screen only records the decision. Sending is a separate scheduled job
that re-checks suppression, status, timing and the daily cap at send time. A reviewer who approves
on Monday a follow-up for a lead that replied on Tuesday sends nothing.

## Retries only when repeating is harmless

Every outbound call (model, Shopify, HubSpot, job boards, search, GitHub) goes through one retry
policy in `teamcore.http`. Reads and other idempotent calls retry 429s, 5xx, timeouts and dropped
connections with backoff, jitter and `Retry-After`. A `POST` that creates something is retried
only when it provably never took effect (the connection failed, or the server answered 429): after
a timeout or a 5xx it may already exist, and a second copy (a duplicate CRM record, note or pull
request) is worse than a reported error. Calls that are safe to repeat say so with
`idempotent=True`.

## Sign-ins are throttled per client address

Rate limits and failed sign-ins are counted per client address, never per credential: keyed by
the token, every wrong guess would start a fresh bucket. After 10 failed sign-ins in 5 minutes an
address gets 429, even with a correct token, counted in the database so it holds across replicas.
Behind a reverse proxy, start uvicorn with `--forwarded-allow-ips` (or `FORWARDED_ALLOW_IPS`) set
to the proxy's address so the real client address is used.

## Nothing blocks the event loop

SQLAlchemy and the stores are synchronous. Routes that touch them are plain functions, which
FastAPI runs in its thread pool; async code that needs the database (pipelines, the rate-limit
check) calls it through a worker thread. One slow query never stalls every other request.

## Lists are paged, startup is race-free, clients are closed

Every list endpoint takes `limit` (at most 500) and `offset`. Tables are created through
`teamcore.create_tables`, which holds a Postgres advisory lock, so several workers starting at
once can't race to create the same table. HTTP clients, pools and engines are closed when the
service shuts down.

## Fetching is pinned to the checked address

The fetcher resolves a host once, refuses it unless every address is public, and connects to that
exact address (TLS still verifies the certificate for the host name). Checking one DNS answer and
connecting with another would let a rebinding domain reach internal services.

## One failure never stops a batch

Companies are researched a few at a time; one whose site is down is skipped with the reason. A
message the mail server refuses is reported and the rest are still sent. An inbound email that
can't be parsed is left unprocessed and reported, and the rest of the inbox is still read.
