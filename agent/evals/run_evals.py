"""Scenario runner: scripted agent flows through the public REST + MCP seams, asserting observable outcomes.

Run from the repo root:  python -m agent.evals.run_evals [--only NAME]   (or from agent/: python -m evals.run_evals)
Exits 1 when any scenario fails, so it can gate CI. DSL and rationale: evals/AGENTS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import uuid
from pathlib import Path

import yaml
from sqlalchemy import func, select

from neos_agent.db import models

from .harness import Actor, ToolResult, World, create_world

SCENARIO_DIR = Path(__file__).parent / "scenarios"
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def substitute(value, variables: dict):
    """Fill {var} placeholders from values saved by earlier steps (recursively through dicts and lists)."""
    if isinstance(value, str):
        return PLACEHOLDER.sub(lambda m: str(variables.get(m.group(1), m.group(0))), value)
    if isinstance(value, dict):
        return {key: substitute(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [substitute(item, variables) for item in value]
    return value


def dig(payload, dotted: str):
    """Follow a dotted path (list indexes allowed) into a tool payload."""
    for part in dotted.split("."):
        if isinstance(payload, list):
            payload = payload[int(part)]
        elif isinstance(payload, dict):
            payload = payload[part]
        else:
            raise KeyError(dotted)
    return payload


def check_expectations(step: dict, result: ToolResult, variables: dict) -> list[str]:
    expect = substitute(step.get("expect", {}), variables)
    failures: list[str] = []
    if "ok" in expect and result.ok != expect["ok"]:
        failures.append(f"expected ok={expect['ok']}, got ok={result.ok} ({result.error or result.status})")
    if "status" in expect and result.status != expect["status"]:
        failures.append(f"expected HTTP {expect['status']}, got {result.status} ({result.error})")
    if "error_contains" in expect and expect["error_contains"].lower() not in (result.error or "").lower():
        failures.append(f"expected error containing {expect['error_contains']!r}, got {result.error!r}")
    for path, wanted in (expect.get("fields") or {}).items():
        try:
            actual = dig(result.value, path)
        except (KeyError, IndexError, TypeError):
            failures.append(f"missing field {path!r} in {json.dumps(result.value, default=str)[:300]}")
            continue
        if actual != wanted:
            failures.append(f"{path}: expected {wanted!r}, got {actual!r}")
    for path in expect.get("present") or []:
        try:
            if dig(result.value, path) in (None, "", []):
                failures.append(f"{path!r} is empty")
        except (KeyError, IndexError, TypeError):
            failures.append(f"missing field {path!r}")
    return failures


async def count_rows(world: World, spec: dict) -> int:
    model = getattr(models, spec["model"])
    clauses = []
    for column, wanted in spec.get("where", {}).items():
        try:
            wanted = uuid.UUID(str(wanted))
        except ValueError:
            pass
        clauses.append(getattr(model, column) == wanted)
    async with world.factory() as db:
        return int(await db.scalar(select(func.count()).select_from(model).where(*clauses)) or 0)


async def run_step(world: World, actors: dict[str, Actor], step: dict, variables: dict) -> list[str]:
    if "db" in step:
        spec = substitute(step["db"], variables)
        actual = await count_rows(world, spec)
        return [] if actual == spec["equals"] else [f"{spec['model']} {spec.get('where', {})}: expected {spec['equals']} rows, found {actual}"]

    actor = actors[step["actor"]]
    arguments = substitute(step.get("args", {}), variables)
    if "mcp" in step:
        bearer = step.get("bearer")
        result = await actor.mcp(step["mcp"], token="" if bearer == "none" else bearer, **arguments)
    elif "rest" in step:
        method, path = substitute(step["rest"], variables).split(" ", 1)
        result = await actor.rest(method, path, arguments or None)
    elif step.get("act") == "bootstrap_owner":
        result = await actor.bootstrap_owner(substitute(step["ecosystem"], variables))
    elif step.get("act") == "logout":
        result = await actor.rest("POST", "/api/v1/auth/logout")
    elif step.get("act") == "revoke_token":
        result = await actor.rest("DELETE", f"/api/v1/agent-tokens/{actor.token_id}")
    else:
        return [f"step has no action: {step}"]

    for variable, path in (step.get("save") or {}).items():
        try:
            variables[variable] = dig(result.value, path)
        except (KeyError, IndexError, TypeError):
            return [f"cannot save {variable!r}: {path!r} missing in {json.dumps(result.value, default=str)[:300]} (error: {result.error})"]
    return check_expectations(step, result, variables)


async def run_scenario(world: World, scenario: dict) -> list[str]:
    actors = {}
    for name in scenario["actors"]:
        actors[name] = await world.signup(f"{name}-{uuid.uuid4().hex[:4]}")
        await actors[name].mint_token()
    variables: dict = {}
    for index, step in enumerate(scenario["steps"], start=1):
        failures = await run_step(world, actors, step, variables)
        if failures:
            label = step.get("name") or step.get("mcp") or step.get("rest") or step.get("act") or "db"
            return [f"step {index} ({label}): {failure}" for failure in failures]
    return []


async def main(only: str | None) -> int:
    scenarios = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in sorted(SCENARIO_DIR.glob("*.yaml"))]
    if only:
        scenarios = [s for s in scenarios if s["name"] == only]
    world = await create_world()
    failed = 0
    try:
        for scenario in scenarios:
            failures = await run_scenario(world, scenario)
            failed += bool(failures)
            print(f"{'FAIL' if failures else 'PASS'}  {scenario['name']}")
            for failure in failures:
                print(f"        {failure}")
    finally:
        await world.close()
    print(f"\n{len(scenarios) - failed}/{len(scenarios)} scenarios passed")
    return 1 if failed or not scenarios else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", help="run one scenario by name")
    sys.exit(asyncio.run(main(parser.parse_args().only)))
