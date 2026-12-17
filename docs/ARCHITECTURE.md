# Architecture and design notes

## Data model

- **Guest**: name, age group (child, adult, elder), wheelchair or not. A wheelchair user takes **2 seat units**.
- **Household (party)**: the unit that gets placed; everyone in it sits at the same table. Real RSVPs work this way, and it shrinks the model from 400 people to about 110 households.
- **Table**: position, capacity in seat units (10), `accessible` (on the main aisle), and `warmth` and `draught` scores from the hall's geometry.
- **Constraint**: `separate`, `together`, `warm`, `cold_sensitive`, `accessible` or `pin`, each pointing at guests or households, hard or soft.
- **Policy**: `draught_limit` 0.30, `warm_min` 0.5, the weights below.

## Venue geometry

The hall is 48 x 34 m: a main door on the left wall, a side door, a service door, windows along the top wall, five heaters, a stage on the right, and 48 tables (8 x 6) either side of a main aisle.

```
warmth  = min(1, sum over heaters of  exp(-(d / 6.5)^2))
draught = min(1, sum over openings of strength * exp(-d / lambda))   lambda = 8 m (doors), 4 m (windows)
comfort = 0.65 * warmth + 0.35 * (1 - draught)
```

Move a heater and the whole map changes. These constants are calibrated so the demo is genuinely contested: 14 of 48 tables are properly warm, 29 are safe for elders, and only 12 are both on the aisle and draught-safe.

## The CP-SAT model (`backend/seating/solver.py`)

**Variables.** `x[p, t]` is 1 when household `p` sits at table `t`. Only legal pairs get a variable: wheelchair households only get aisle tables, households with elders (or wheelchair users, or anyone flagged cold-sensitive) only get tables with `draught <= 0.30`, mandatory-warm households only get `warmth >= 0.5`, pinned households only their table. That pruning removes most candidate pairs before search starts.

**Hard constraints.** Each household at exactly one table; seat units at a table never exceed its capacity; `separate` pairs never share a table; hard `together` pairs always do.

**Objective (maximise).**

```
  sum  weight(p) * round(100 * comfort(t)) * x[p, t]       comfort for the people who feel the cold
+ 250 * (soft "sit together" pairs at the same table)       family togetherness
+ 500 * (guests who stay at their previous table)           re-plan only: the cost of moving someone
```

`weight(p)` is the sum of guest priorities (elder 3, child 2, adult 1, wheelchair user at least 3), multiplied by 6 for a soft "somewhere warm" request. Solver settings: `relative_gap_limit` 0.5%, 4 to 8 workers, a time limit (12 s by default, capped at 60 s; the from-scratch baseline is capped at 10 s), and the previous plan passed as a hint on re-plans.

**Quality.** On the demo wedding the comfort part of the objective reaches roughly 96% of a relaxed upper bound (which ignores the hard rules), after about 5 s. The remaining time mostly improves how many families sit together. The CP-SAT bound itself is loose because of the togetherness variables, so we don't claim provable optimality.

## Late RSVPs

A re-plan runs the same model with the previous plan as a hint plus the stay-put reward. The state machine also runs a from-scratch solve in parallel (no reward) as a baseline; the result reports both move counts. On the demo wedding, a family of six with a wheelchair user moves roughly 8 to 17 guests against roughly 350 to 375 from scratch.

We tried a "how much may we disturb guests" control (penalties from 10 to 800 per guest). It made no useful difference: the warm aisle tables are already held by equally needy households, so there's nothing to trade. We removed it rather than ship a slider that does nothing.

## Independent verification (`verify.py`)

After each solve, a separate function re-reads the assignments without using any solver state and checks: everyone seated once, capacity, wheelchair access, draught limit, mandatory-warm, pins, keep-apart pairs, hard together. It also computes the metrics on screen. `precheck` runs before solving and explains impossible requests in plain words ("Wheelchair households need 30 seat units at accessible and draught-safe tables, only 20 exist", or "both people are in the same household, so they can't be separated").

## Pipeline

`pipeline.py` has the step functions, used unchanged in two places:

| Step | Does |
| --- | --- |
| `validate` | Parse the request, apply adds/removals for a re-plan, size limits, `precheck`. On failure records `FAILED` plus reasons. |
| `solve` (`primary`, `minimal`, `scratch`) | Run CP-SAT. Returns `{variant, result}`. |
| `explain` | Verify the plan, diff against the previous plan, write the narrative, store `DONE` plus the result. |
| `fail` | Record a failure from a caught Step Functions error. |

On AWS, `statemachine/solve.asl.json` calls `seating.worker.handler` for each step (Validate, Choice, SolveOnce or a Parallel of SolveMinimal and SolveScratch, Explain, with a Catch to RecordFailure). Locally, `run_local` calls the same functions in the same order from a thread. Job state lives in `DynamoStore` on AWS and `MemoryStore` locally (same interface). Results are stored as JSON strings because DynamoDB's SDK rejects Python floats.

## HTTP API

| Method and path | Purpose |
| --- | --- |
| `GET /api/health` | Runner (`local` or `stepfunctions`) and parser (`strands` or `rules`) |
| `GET /api/demo` | The demo wedding and the late-RSVP example family |
| `POST /api/solve` | `{problem, time_limit}` returns `{job_id}` (202) |
| `POST /api/resolve` | `{problem, previous, add_parties, remove_party_ids, move_penalty, time_limit}` returns `{job_id}` |
| `GET /api/jobs/{id}` | `{status, step, result \| errors}`; statuses `QUEUED`, `VALIDATING`, `SOLVING`, `EXPLAINING`, `DONE`, `FAILED` |
| `POST /api/parse` | `{text, problem, use_agent}` returns constraints, unresolved phrases, and which parser answered |

The client sends the whole problem each time (about 70 KB), so the API is stateless apart from jobs. Execution input stays well under Step Functions' 256 KiB limit; a test checks it.

## The Strands agent (`agent.py`)

Two tools closed over the request's guest list: `search_guests(query)` returns candidate ids, and `add_constraint(...)` validates and records a rule. `add_constraint` rejects unknown ids, same-household "keep apart" rules, unknown tables and unknown kinds, and returns the error text to the model so it can correct itself. If the agent can't run (no credentials, no model access, any exception), `parse_request` falls back to the rule-based parser in `nlp.py` and returns the reason, so the UI can say which one answered. The tools and the agent construction are tested offline; a live Bedrock call is not.

## Decisions and trade-offs

- **Households as the unit.** Fast and realistic, but two people in one household can't be kept apart. The planner says so.
- **CP-SAT rather than a heuristic.** Hard constraints and a clear objective, with a verifier as a safety net.
- **Asynchronous jobs.** API Gateway's 30 s limit is shorter than a thorough solve, and Step Functions gives a visible, retryable workflow.
- **One container image for every Lambda.** OR-Tools plus its dependencies exceed a 250 MB zip.
- **Open CORS and no auth.** Fine for a demo; tighten both for real use.
- **Vanilla JS frontend, no build step.** Static files on Amplify, and nothing to break the night before.
