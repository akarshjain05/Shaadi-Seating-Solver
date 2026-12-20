# Shaadi Seating Solver

Seat 400 guests at a winter wedding. Grandparents stay out of the draught, wheelchair users get an aisle table with room for the chair, two uncles never share a table, and when a family RSVPs the night before, only the few guests who have to move are moved.

Built for **WeMakeDevs x AWS Winter Hacks** (Dec 17-20, 2026) by team **Khatta Meetha**.

## What it does

| Problem | How it's handled |
| --- | --- |
| Everyone wants the same warm tables | The hall's heaters, doors and windows give every table a warmth and a draught score. Elders, wheelchair users and children weigh more when the solver hands out warm tables. |
| Grandparents must avoid the draught | A hard rule: any household with an elder or wheelchair user only sits at draught-safe tables. |
| Wheelchairs | A wheelchair user takes two seat units and only gets tables on the main aisle. |
| Two uncles at separate tables | A hard "keep apart" rule, checked by a second, independent verifier. |
| A family RSVPs at the last minute | Re-solve with a reward for every guest who stays put. The late family is seated and a handful of guests shift; the app draws who moved and why. A from-scratch re-plan runs alongside for comparison. |
| "Seat the Vermas with the Agarwals" | Plain-English rules, parsed by a Strands agent on Amazon Bedrock (with an offline parser as fallback). |

On the demo wedding (400 guests, 110 households, 48 tables), a late family of six with a wheelchair user typically moves **under 20 guests**, against **about 350** if you re-plan from scratch. Numbers vary a little from run to run because the solver is time-limited and multi-threaded.

## Guest knowledge graph + rules

Guests, households, languages, hometowns and sides of the family form a knowledge graph (`backend/seating/kg.py`), with typed edges between guests: spouse, parent_of, sibling, cousin, in_law, friend, colleague, feud, ex. A forward-chaining rule engine (`backend/seating/rules.py`) works in two stages:

| Stage | Rules |
| --- | --- |
| Infer new relations | I1 siblings of siblings, I2 same parent means siblings, I3 a spouse's sibling is an in-law, I4 parents' siblings' children are cousins |
| Turn the graph into constraints | R1 spouses together (hard), R2 young children with a parent (hard), R3 feud means apart (hard), R4 a feud spills over to the feuding guest's spouse and siblings (soft penalty), R5 exes apart (hard), R6 relation strength + shared language/hometown means affinity (soft, top-k per household), R7 a guest who speaks no common language gets a table-mate who speaks theirs, R8 no household seated among strangers |

Every derived constraint carries `derived_from` (rule id + the facts that fired it), so `POST /api/graph {"explain": "rule-002"}` traces it back to what the planner actually said. Rules that contradict each other (for example spouses who are also exes) are caught before solving, with the chain of rules behind the conflict. Rules can be switched off per wedding (`policy.rules_off`) and their weights tuned on `Policy`. Inferred weights are kept below the planner's own "sit together" requests, so what the planner states outranks what the graph guesses.

The solver adds two kinds of terms: pair affinity (reward or penalty when two households share a table) and companions (a household has at least one household it knows at its table). A greedy plan plus move/swap local search on the same objective warm-starts CP-SAT.

On the demo wedding, 97-98 of 110 households end up with someone they know at their table (about 66-76 without the graph). The trade-off is fewer of the planner's 71 soft "same family" pairs at one table (about 20-25, down from 37-41). Tune `w_affinity` / `w_companion` to shift it.

## How the 12 seconds are spent

1. **Warm start** (about 0.3 s): greedy placement that grows outwards along the strongest graph links, then move/swap local search on the solver's exact objective. If a household can't be seated (say a big family that needs a full aisle table), a small CP-SAT repair frees room around it.
2. **Large neighbourhood search (LNS)** for the rest: free the households at about 5 tables chosen from the guest graph (an unhappy household plus its relatives' tables, sometimes random), re-solve just those exactly with CP-SAT in about 0.35 s, and keep the result if the whole plan improves. About 40 of these fit in 12 s.
3. **Re-plans are incremental**: a late RSVP or a new rule re-solves only the affected households, the tables they could best use and a few tables with spare seats, so the rest of the hall stays fixed. It widens once, then falls back to a full solve.

An optional whole-hall CP-SAT solve with each household limited to its best tables (`main_share`, `candidates_k`) is still in the code, but tuning showed LNS uses the time better at 12-30 s, so it's off by default. Settings live on `SolverConfig`. `python scripts/tune.py` compares configurations, and `python scripts/tune.py v1` runs the old solver for comparison.

Demo wedding with all graph rules on (2 vCPUs, the same as the Lambda; higher is better):

| | Score | Family pairs together | Households that know someone at their table | Related pairs together |
| --- | --- | --- | --- | --- |
| Old solver, 12 s | 77,468 | 22-24 / 71 | 90-98 / 110 | 50-65 / 327 |
| Old solver, 30 s | 79,050 | 27 | 97 | 60 |
| **New solver, 3 s** | **81,056** | | | |
| New solver, 6 s | 82,663 | | | |
| **New solver, 12 s** | **85,566** | 39-43 | 98-103 | 67-71 |

Late RSVP (the Kapoor family): 0.05-3 s instead of about 12.5 s, moving the same or fewer guests. The whole job, including the from-scratch comparison, takes about 4 s instead of 10 s.

## Where AWS fits

```mermaid
flowchart LR
  U[Browser<br/>Amplify Hosting] -->|POST /api/solve| G[API Gateway<br/>HTTP API]
  G --> A[Lambda: API<br/>FastAPI + Mangum]
  A -->|start execution| SF
  A <-->|jobs| D[(DynamoDB<br/>jobs table)]
  A -->|plain-English rules| S[Strands Agent<br/>Amazon Bedrock]
  subgraph SF[Step Functions state machine]
    V[Validate] --> C{re-plan?}
    C -->|first plan| P1[Solve]
    C -->|late RSVP| PA[Solve: fewest moves]
    C -->|late RSVP| PB[Solve: from scratch]
    P1 --> E[Explain + verify]
    PA --> E
    PB --> E
  end
  V -. status .-> D
  E -. result .-> D
  U -->|poll /api/jobs/id| G
```

- **Amplify Hosting**: the static frontend.
- **API Gateway (HTTP API) + Lambda**: the API. API Gateway cuts requests at 30 seconds, so solving is asynchronous: `POST` returns a job id and the page polls.
- **Step Functions**: orchestrates validate, solve, explain. A late-RSVP re-plan runs two solves in a `Parallel` state: the fewest-moves plan and a from-scratch baseline, so the result can say how many guests the smart plan saved from moving.
- **Lambda (container image)**: the same image runs the API and the workers. OR-Tools doesn't fit in a 250 MB zip.
- **DynamoDB**: job status and results (TTL 24 h).
- **Strands Agents SDK + Amazon Bedrock**: turns "Keep Mama ji and Fufa ji apart" into validated constraints, using two tools (`search_guests`, `add_constraint`). The agent can't invent ids: it has to look people up, and `add_constraint` rejects anything that doesn't resolve.
- **AWS SAM**: `template.yaml` defines everything; `sam local invoke` runs the API image on your laptop.

Everything also runs **without an AWS account**: the same pipeline runs in-process, jobs live in memory, and the built-in rule parser stands in for the agent.

## Run it locally (no AWS needed)

```bash
./scripts/run_local.sh          # creates .venv, installs, serves http://localhost:8000
```

Open http://localhost:8000 and press **Plan seating**. Then try the **Late RSVP** tab ("Use the Kapoor family example") and the **Rules** tab.

```bash
make test        # ~50 fast tests, a few seconds
make test-all    # plus two full 400-guest solves (~40 s)
make smoke       # plans, adds the late family and parses a rule against the running server
python scripts/bench.py
```

Python 3.12 or newer. To try the Strands agent locally: `SEATING_AGENT=auto ./scripts/run_local.sh` with AWS credentials and Bedrock model access configured; if the call fails the app falls back to the built-in parser and says so.

## Deploy to AWS

See [DEPLOY.md](DEPLOY.md). Short version:

```bash
sam build && sam deploy --guided --stack-name shaadi-seating --capabilities CAPABILITY_IAM
./scripts/deploy_frontend.sh shaadi-seating
python scripts/smoke.py "$(aws cloudformation describe-stacks --stack-name shaadi-seating --query "Stacks[0].Outputs[?OutputKey=='ApiUrl'].OutputValue" --output text)"
```

## How the solver works

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) has the model in full. In brief: households are the unit placed (everyone in a household shares a table). Each (household, table) pair is a boolean in an OR-Tools CP-SAT model. Hard rules (capacity, wheelchair access, draught safety, pins, keep-apart) prune and constrain; the objective rewards comfort for the guests who feel the cold, family togetherness, and, on a re-plan, every guest who stays put. A separate verifier re-reads each finished plan and checks every rule from scratch.

## Repository layout

```
backend/seating/     solver, venue geometry, verifier, pipeline, API, Lambda handlers, Strands agent
backend/tests/       pytest suite, including a mini Step Functions interpreter that runs the real ASL
frontend/            vanilla JS + SVG, no build step
statemachine/        solve.asl.json (Step Functions definition)
template.yaml        AWS SAM template
Dockerfile           the Lambda container image
scripts/             run_local.sh, deploy_frontend.sh, smoke.py, bench.py
events/              sample events for `sam local invoke`
```

## What has and hasn't been verified

Verified in development: the solver and every rule on the full 400-guest wedding (independent verifier), the API and job flow, the Lambda handler through Mangum with a real API Gateway v2 event, the DynamoDB store against a fake table, the state machine definition run by a small interpreter against the real worker code, the UI end to end in headless Chrome, `cfn-lint` and `sam validate --lint` on the template, and a clean install of the Lambda requirements.

**Not** verified because it needs a real AWS account: an actual deployment, the container image build (`sam build` needs Docker), a live Bedrock call from the Strands agent, a real Step Functions execution, and the Amplify deployment. Expect to fix small things on first deploy; DEPLOY.md lists the likely ones.

## Limitations

- Households are the unit placed, so two people in the same household can't be kept apart (the planner tells you).
- Table warmth is a simple distance model of the heaters, doors and windows, not a thermal simulation.
- The demo hall and guests are generated. There is no login; the API is open, which is fine for a demo and not for production.
- Solving is time-limited (12 s by default), so plans are very good rather than provably optimal. Results vary a little between runs (about ±1%).

## Licence

MIT. See [LICENSE](LICENSE) and [THIRD_PARTY.md](THIRD_PARTY.md).
