# agent/evals

Bench and agent evals for the MCP governance server (`src/neos_agent/mcp_server.py`). Nothing here edits product code.

## Run

Needs the dev deps (`aiosqlite`, `sanic-testing`) and a Postgres admin URL; each run creates and drops its own
`neos_evals_<hex>` database (Postgres, because production timestamptz semantics matter: on SQLite agent-token minting 500s).

```bash
export NEOS_EVAL_PG_ADMIN_URL='postgresql+asyncpg://<user>:<password>@127.0.0.1:5433/postgres'
python -m agent.evals.run_evals            # from the repo root; exit 1 on any failed scenario (CI gate)
python -m agent.evals.run_evals --only session_logout_ends_agent_access
python -m agent.evals.bench --iterations 20  # table + evals/results/<timestamp>.json (gitignored)
# from agent/ the same modules run as `python -m evals.run_evals` / `python -m evals.bench`
```

There is no repo-level task runner (no Makefile/justfile/package.json), so these commands are the entry point.

## Design

- `harness.py`: real Sanic blueprints (ecosystems, agent-tokens, auth, members) plus the real `mcp_server` tool functions over one
  database. `Actor.mcp()` builds a request context whose `Authorization` header is the real bearer token, so the production
  `_caller` (token hash, revocation, session liveness) runs. Faked edges: the DB engine's database name and the request context.
  No LLM is called by these handlers, so nothing is stubbed.
- `scenarios/*.yaml`: one agent flow each. Steps are `mcp: <tool>`, `rest: "METHOD /path"`, `act: bootstrap_owner|logout|revoke_token`
  or `db: {model, where, equals}` (row count). `save: {var: dotted.path}` feeds `{var}` into later steps. Assertions are on
  payload fields, errors and rows, never on mocks.
- The "confirm step" in this server is `confirm=true` after a `needs_confirmation` answer (there is no confirm code). The in-force
  move happens in `record_agreement_ceremony(stage=test)` because consent alone only advances to `test`.
- The ecosystem creator is created with role `user`; scenarios call `bootstrap_owner` (the real founder role endpoint) before
  conducting ceremonies. Without it `transition_agreement` is refused as steward-only.
- `bench.py` success = the call produced the expected outcome (denial probes succeed when they deny).
