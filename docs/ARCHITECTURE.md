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

**Hard constraints.** Each household at exactly one table; seat units at a table never exceed its capacity; `separate` pairs never share a table; hard `together` pairs always do; hard `companion` rules ensure at least one known peer is at the table.

**Objective (maximise).**

```
  sum  weight(p) * round(100 * comfort(t)) * x[p, t]       comfort for the people who feel the cold
+ 250 * (soft "sit together" pairs at the same table)       family togetherness
+ w_affinity * (graph-derived pair affinities / R4 penalty) guest knowledge graph (rules R4, R6)
+ w_companion * (households with someone they know)         language buddy / non-stranger (rules R7, R8)
+ 500 * (guests who stay at their previous table)           re-plan only: the cost of moving someone
```

`weight(p)` is the sum of guest priorities (elder 3, child 2, adult 1, wheelchair user at least 3), multiplied by 6 for a soft "somewhere warm" request.

**How the budget is spent.**
- Up to 40 households (`small_problem`): full exact CP-SAT solve (`status: "OPTIMAL"` when proved within the time limit).
- Above 40 households (including the 110-household demo wedding): `main_share = 0.0` skips a whole-hall CP-SAT pass in favour of:
  1. Greedy graph-growing warm start + move/swap local search on the exact objective (with local CP-SAT repair if needed).
  2. Large neighbourhood search (LNS): repeatedly frees ~5 tables chosen from unhappy households and their graph neighbours (plus up to 2 empty tables), re-solves each submodel exactly with CP-SAT (`0.35 s` cap), and accepts improvements.

**Quality.** Because LNS runs over subproblems, `best_bound` is `None` for the full objective on large weddings and we don't claim provable global optimality. Every solve reports `comfort_objective`, a provably valid `comfort_upper_bound` (tighter of per-party best allowed table and the global-capacity rearrangement bound), and `comfort_gap_pct` in `result.stats`.

## Late RSVPs

A re-plan runs `resolve_incremental`, which finds affected households (new arrivals, broken hard rules, over-full tables, unmet planner rules) and re-solves only the tables around them (`region_tables = 4`, widened to `12` if the change doesn't fit or still displaces existing guests, falling back to a full minimal-move solve if needed). Candidate table ranking boosts genuinely open seats using `move_penalty`, so open aisle tables outrank full warm tables when they avoid displacing seated families. The state machine runs a from-scratch solve in parallel (`scratch`, capped at `3.0 s` as a move-count baseline); the result reports both move counts. On the demo wedding, a family of six with a wheelchair user typically moves under 20 guests against roughly 350 from scratch.

## Independent verification (`verify.py`)

After each solve, a separate function re-reads the assignments without using any solver state and checks: everyone seated once, capacity, wheelchair access, draught limit, mandatory-warm, pins, keep-apart pairs, hard together, and hard companions. It also computes the metrics on screen. `precheck` runs before solving and explains impossible requests in plain words (capacity, wheelchair/draught/warm intersections, same-household separations, rule contradictions, and glued clusters that exceed table capacity or have no single legal table).

## Pipeline

`pipeline.py` has the step functions, used unchanged in two places:

| Step | Does |
| --- | --- |
| `validate` | Parse the request, apply adds/removals for a re-plan, strip any previously derived rule/inferred entries, run `apply_rules` + `precheck`, and pass only the compact base problem forward so Step Functions state stays well under 256 KiB. On failure records `FAILED` plus reasons. |
| `solve` (`primary`, `minimal`, `scratch`) | Recompute `apply_rules` deterministically, then run the solver. Returns `{variant, result}`. |
| `explain` | Recompute `apply_rules`, verify the plan, diff against the previous plan, write the narrative, store `DONE` plus the result (including inferred relations and derived rules for the UI). |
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

The client sends the whole problem each time (about 105 KB for the demo wedding before rules); `step_validate` strips any previously derived rule/inferred entries so Step Functions state stays around 110–125 KB (well under the 256 KiB limit), and `solve` / `explain` recompute `apply_rules()` deterministically. A test checks the post-validate and post-parallel payload sizes.

## The Strands agent (`agent.py`)

Two tools closed over the request's guest list: `search_guests(query)` returns candidate ids, and `add_constraint(...)` validates and records a rule. `add_constraint` rejects unknown ids, same-household "keep apart" rules, unknown tables and unknown kinds, and returns the error text to the model so it can correct itself. If the agent can't run (no credentials, no model access, any exception), `parse_request` falls back to the rule-based parser in `nlp.py` and returns the reason, so the UI can say which one answered. The tools and the agent construction are tested offline; a live Bedrock call is not.

## Decisions and trade-offs

- **Households as the unit.** Fast and realistic, but two people in one household can't be kept apart. The planner says so.
- **CP-SAT rather than a heuristic.** Hard constraints and a clear objective, with a verifier as a safety net.
- **Asynchronous jobs.** API Gateway's 30 s limit is shorter than a thorough solve, and Step Functions gives a visible, retryable workflow.
- **One container image for every Lambda.** OR-Tools plus its dependencies exceed a 250 MB zip.
- **Open CORS and no auth.** Fine for a demo; tighten both for real use.
- **Vanilla JS frontend, no build step.** Static files on Amplify, and nothing to break the night before.
