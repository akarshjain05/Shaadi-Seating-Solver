# Demo video script (target 2:45, hard limit 3:00)

The judges only see this video: if it isn't in the video, it doesn't count, and the video has to **show where AWS fits**. Record in one take per section and cut. Upload to YouTube as **Public or Unlisted**, then open the link in a signed-out window before you submit.

Before recording: deploy (see DEPLOY.md), open the Amplify site in one tab, the Step Functions console in a second, DynamoDB in a third. Plan once beforehand so the console has an execution to show, then reload the site fresh. Set the browser zoom so the floor plan fills the left two thirds of the screen.

| Time | On screen | Say |
| --- | --- | --- |
| 0:00-0:15 | The empty hall with the heat map on. Slowly point at the cold front door and the warm patches. | "A winter wedding, 400 guests, one cold hall. Everyone wants the warm tables. Grandparents can't sit by the door. Two uncles can't share a table. And tonight a family just RSVPed." |
| 0:15-0:55 | Click **Plan seating**. Let the status pill show its steps. When the plan appears, point at the summary ticks. Hover a table, click one to show its households. | "We press plan. A solver built on OR-Tools places 110 households around the heaters. Every elder is out of the draught, every wheelchair user is on the aisle, and the two uncles are at separate tables. A second checker re-reads the plan against every rule, so you don't have to trust the solver." |
| 0:55-1:40 | **Late RSVP** tab. Click "Use the Kapoor family example", then **Add household and re-seat**. Show the halo, the arrows and the two bars. | "The Kapoors just RSVPed: six people, one in a wheelchair. Re-planning from scratch would move about 350 guests. Instead the solver rewards guests for staying put, so only a handful move. Here's who and why, and here's the comparison." |
| 1:40-2:10 | **Rules** tab. Type "Mahesh Verma needs somewhere warm", add it. Point at the "Strands agent on Amazon Bedrock" tag. Type "Keep Sharma away from the door" to show the ambiguity message. Click **Apply with the fewest moves**. | "Rules go in plain English. A Strands agent on Bedrock finds the right guests and records the rule. If a name is ambiguous, it asks instead of guessing. Applying the rule moves only the guests it has to." |
| 2:10-2:50 | Switch to the **Step Functions console**: the latest execution graph, with the parallel branch for the re-plan. Then the **DynamoDB** item for the job. Then the **Lambda** list or the Amplify URL in the address bar. | "Behind this: API Gateway and a Lambda container start a Step Functions execution. It validates, then solves. A re-plan runs two solves in parallel: the fewest-moves plan and a from-scratch baseline. Results land in DynamoDB. The frontend is on Amplify, and the rule parsing is a Strands agent on Bedrock." |
| 2:50-2:58 | The app with the finished plan. | "Shaadi Seating Solver, by team Khatta Meetha." |

## If you can't deploy in time

An AWS open-source tool shown running also counts. Show this instead of the console section:

1. Terminal: `sam local invoke ApiFunction --event events/api_demo.json` (SAM CLI building and running the Lambda container).
2. The `template.yaml` and `statemachine/solve.asl.json` files on screen.
3. The Strands agent: `SEATING_AGENT=on ./scripts/run_local.sh`, then add a rule in the Rules tab. The tag says which parser answered.

Say clearly in the video that it's running locally. Don't claim it's deployed if it isn't.

## Checklist

- [ ] Under 3:00 (aim for 2:45).
- [ ] The video shows AWS (console or SAM CLI), not just the app.
- [ ] Late RSVP shows both "moved" numbers.
- [ ] YouTube set to Public or Unlisted; link works signed out.
- [ ] Submission form needs: public repo link, YouTube link, the writeup (`WRITEUP.md`).
