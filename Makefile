.PHONY: install test test-all run smoke lint build deploy frontend zip

install:            ## create .venv and install everything
	python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt

test:               ## fast tests (a few seconds)
	cd backend && SEATING_AGENT=off ../.venv/bin/python -m pytest -q -m "not slow"

test-all:           ## everything, including the two full 400-guest solves (~40 s)
	cd backend && SEATING_AGENT=off ../.venv/bin/python -m pytest -q

run:                ## http://localhost:8000
	./scripts/run_local.sh

smoke:              ## against a running server (set URL=... for a deployed API)
	python3 scripts/smoke.py $(or $(URL),http://localhost:8000)

lint:               ## validate the SAM template
	.venv/bin/cfn-lint template.yaml

build:              ## build the Lambda container images (needs Docker)
	sam build

deploy:             ## deploy the API, state machine, table and Amplify app
	sam deploy --guided --stack-name shaadi-seating --capabilities CAPABILITY_IAM

frontend:           ## publish ./frontend to Amplify, pointed at the deployed API
	./scripts/deploy_frontend.sh shaadi-seating
