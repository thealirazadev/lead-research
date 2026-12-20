# Decisions

## The core is vendored

Each agent system lives in its own repository so it can be read, run and deployed alone. They
share `teamcore` (about 600 lines). It is copied into `src/teamcore` rather than installed from
another repository, so CI and Docker builds never depend on a second repo being reachable or
public. The copies are identical; a change is made once and copied to all five. Publishing it as
a package is the next step once its API settles.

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
