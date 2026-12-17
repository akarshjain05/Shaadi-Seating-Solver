# Deploying to AWS

Everything is defined in `template.yaml` (AWS SAM). A deployment creates: an HTTP API, two Lambda container-image functions (API and worker), a Step Functions state machine, a DynamoDB table and an Amplify Hosting app.

> This guide was written without access to an AWS account, so the deploy itself hasn't been run end to end. The template passes `cfn-lint` and `sam validate --lint`, and the state machine was exercised with a local interpreter, but expect to fix small things on first deploy. The troubleshooting list at the bottom covers the likely ones.

## Prerequisites

- An AWS account (a new account gets up to $200 in free credits) and the AWS CLI configured for it (`aws configure`, or `aws sso login`).
- [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html) and **Docker running** (the Lambdas are container images).
- `zip` and `curl` (for the frontend script).
- Pick a region and use it for every command: `export AWS_REGION=<your-region>`.

## 1. Bedrock access (only for the plain-English rules agent)

The Strands agent calls a model on Amazon Bedrock. In the Bedrock console, make sure a Claude model is enabled for your account in the region you deploy to. Then either:

- leave `BedrockModelId` empty and let Strands use its default model, or
- pass a model or inference-profile ID you know works in your region (`--parameter-overrides BedrockModelId=...`).

If Bedrock isn't available, deploy with `AgentMode=off`. Everything works; rules are parsed by the built-in parser instead. With `AgentMode=auto` (the default) a failing agent call also falls back to the built-in parser, and the UI says which one answered.

## 2. Build and deploy the backend

```bash
sam build
sam deploy --guided --stack-name shaadi-seating --capabilities CAPABILITY_IAM
```

At the prompts: accept the default for most; **allow SAM to create managed ECR repositories** (needed for container images); save the answers to `samconfig.toml` if you like (it's git-ignored).

`sam build` builds the image for **arm64**. On an Apple Silicon Mac that's native; on an Intel machine Docker emulates it, which is slower but works.

When it finishes, note the outputs: `ApiUrl`, `StateMachineArn`, `AmplifyAppId`, `SiteUrl`.

## 3. Publish the frontend

```bash
./scripts/deploy_frontend.sh shaadi-seating
```

This writes the `ApiUrl` into a copy of `frontend/config.js`, zips the site, and uploads it to the Amplify app as a manual deployment. The site is at the `SiteUrl` output after a minute or so. If the script fails, deploy by hand: set `API_BASE` in `frontend/config.js` to the `ApiUrl`, zip the *contents* of `frontend/`, and drag the zip into the Amplify console under the app's `main` branch.

## 4. Smoke test

```bash
python3 scripts/smoke.py "<ApiUrl>"
```

It plans the 400-guest wedding, adds the late-RSVP family, and parses a rule. The first request after a quiet period is slower (the container has to start and import OR-Tools): run the smoke test once before you record the demo video.

## Watching a job run (good for the demo video)

In the Step Functions console, open the `SolveStateMachine-...` state machine and pick the latest execution: you'll see Validate, the Choice, then either one solve or the parallel pair, then Explain. In DynamoDB, open the jobs table to see the job's status and its stored result.

## Running the AWS pieces locally

```bash
sam build
sam local invoke ApiFunction --event events/api_health.json
sam local invoke ApiFunction --event events/api_demo.json
sam local invoke ApiFunction --event events/api_parse.json
```

These run the real Lambda container on your machine (SAM CLI, no AWS account needed for these three). Solving needs the state machine and DynamoDB, so use `./scripts/run_local.sh` for the full local experience.

## Cost

A demo run is small: a solve uses a 3 GB Lambda for roughly 10 to 15 seconds, a re-plan uses two. Lambda, Step Functions, DynamoDB (on-demand), API Gateway and Amplify are covered by the free tier or cost cents at this volume. Bedrock is billed per token; the rule agent uses a few hundred tokens per request.

## Tear down

```bash
sam delete --stack-name shaadi-seating
```

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `sam build` can't pull the base image | Docker isn't running, or your network blocks `public.ecr.aws`. |
| `sam deploy` complains about image repositories | Re-run `sam deploy --guided` and allow managed ECR repositories, or pass `--resolve-image-repos`. |
| Browser shows a CORS or network error | `API_BASE` in the deployed `config.js` is empty or wrong. Re-run `deploy_frontend.sh`. |
| `POST /api/solve` returns 502 | The API Lambda couldn't start the execution. Check its CloudWatch logs and that `STATE_MACHINE_ARN` is set. |
| A job stays at `QUEUED` or `SOLVING` | Open the execution in the Step Functions console and read the failed state. Worker logs are in CloudWatch. |
| Rules say "Built-in parser" and an agent error appears | Bedrock model access or region. Enable the model, set `BedrockModelId`, or deploy with `AgentMode=off`. |
| First solve is slow | Cold start. Warm it up with `scripts/smoke.py`. |
| Amplify `create-deployment` fails | Use the console drag-and-drop upload described above. |
