# make-it-act

AI Systems Engineering, P3. A refund agent on its own tool servers: it refunds a duplicate charge exactly once, waits for a person before a large refund, and survives being killed.

**The assignment is [PROJECT.md](PROJECT.md).**

**The API URL: https://no4dmi51r4.execute-api.us-east-1.amazonaws.com/**

This is a backend API, so it accepts HTTP requests through its documented endpoints.

## Setup

```bash
uv sync
cp .env.example .env
```

Add your Gemini API key to `.env`. For AWS deployment, configure your AWS Learner Lab credentials and required environment variables.

## Run locally

```bash
uv run check_server.py
uv run local.py T01
```

## Deploy and evaluate

```bash
./deploy.sh
uv run check_server.py "$API_URL/mcp/payments"
uv run run_suite.py --url "$API_URL"
```

Score a results file:

```bash
uv run score.py data/results/<results-file>.json
```

## Replay

Replay the saved model responses without making new Gemini calls:

```bash
uv run run_suite.py --replay
```

The recorded responses are stored in `data/fixtures/`. Evaluation results are stored in `data/results/`.

Files marked YOURS at the top are the project: `src/servers/payments.py`, `src/agent/loop.py`, `src/agent/prompt.py`, `src/agent/runs.py`, and `score.py`. Everything else is given.