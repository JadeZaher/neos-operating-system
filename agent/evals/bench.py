"""Per-flow latency (p50/p95) and success rate for the MCP handlers + the REST calls an agent flow depends on.

Run from the repo root:  python -m agent.evals.bench --iterations 20   (or from agent/: python -m evals.bench)
Success means the call produced the EXPECTED outcome, so denial probes count as successes when they deny.
Writes evals/results/<timestamp>.json (gitignored). Rationale: evals/AGENTS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .harness import Actor, ToolResult, World, create_world

RESULTS_DIR = Path(__file__).parent / "results"


class Recorder:
    def __init__(self) -> None:
        self.samples: dict[str, list[float]] = defaultdict(list)
        self.successes: dict[str, int] = defaultdict(int)
        self.last_error: dict[str, str] = {}

    def record(self, label: str, result: ToolResult, *, expect_ok: bool = True, needs: str | None = None) -> ToolResult:
        """Log one timed call; `needs` names a payload key that must be present (e.g. needs_confirmation)."""
        met = result.ok == expect_ok and (needs is None or (isinstance(result.value, dict) and needs in result.value))
        self.samples[label].append(result.elapsed_ms)
        self.successes[label] += met
        if not met:
            self.last_error[label] = result.error or f"unexpected payload: {str(result.value)[:160]}"
        return result


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))]  # nearest-rank


async def prepare_team(world: World) -> tuple[Actor, Actor, str]:
    """Ada (owner) and Ben (member) in one public ecosystem; both with live tokens."""
    ada, ben = await world.signup("bench-ada"), await world.signup("bench-ben")
    await ada.mint_token(), await ben.mint_token()
    eco = (await ada.rest("POST", "/api/v1/ecosystems/", {"name": "Bench Co-op", "visibility": "public"})).value["id"]
    await ada.bootstrap_owner(eco)
    await ben.mcp("join_ecosystem", ecosystem_id=eco, confirm=True)
    return ada, ben, eco


async def agreement_in_test_stage(ada: Actor, ben: Actor, eco: str) -> str:
    """Untimed setup: draft -> advice -> consent -> test, ready for the in-force confirmation."""
    agreement = (await ada.mcp("create_agreement", ecosystem_id=eco, type="space", title="Bench agreement")).value["agreement_id"]
    await ada.mcp("transition_agreement", agreement_id=agreement, status="advice", evidence="opening the advice round")
    await ada.mcp("record_agreement_ceremony", agreement_id=agreement, stage="advice", note="advice round")
    for actor in (ada, ben):
        await actor.mcp("attest_agreement_consent", agreement_id=agreement, attestation="I consent to this")
    return agreement


async def one_iteration(world: World, rec: Recorder, ada: Actor, ben: Actor, eco: str) -> None:
    founder = await world.signup(f"bench-founder-{uuid.uuid4().hex[:6]}")
    rec.record("rest create_ecosystem", await founder.rest(
        "POST", "/api/v1/ecosystems/", {"name": f"Bench {uuid.uuid4().hex[:6]}", "visibility": "public"}))

    created = rec.record("mcp create_agreement", await ada.mcp(
        "create_agreement", ecosystem_id=eco, type="space", title="Bench agreement", text="Timed draft"))
    agreement = created.value["agreement_id"] if created.ok else None

    # Reads, as the other party.
    rec.record("mcp list_agreements", await ben.mcp("list_agreements", ecosystem_id=eco))
    rec.record("mcp list_my_ecosystems", await ben.mcp("list_my_ecosystems"))
    if agreement:
        rec.record("mcp get_agreement_gates", await ben.mcp("get_agreement_gates", agreement_id=agreement))

    # The confirm two-step on a fresh agreement.
    ready = await agreement_in_test_stage(ada, ben, eco)
    args = dict(agreement_id=ready, stage="test", note="verified on site")
    rec.record("mcp in-force ask (needs_confirmation)", await ada.mcp("record_agreement_ceremony", **args), needs="needs_confirmation")
    rec.record("mcp in-force confirm=true", await ada.mcp("record_agreement_ceremony", confirm=True, **args))

    # Session end: logout kills the agent; separately, token revocation does.
    leaver = await world.signup(f"bench-leaver-{uuid.uuid4().hex[:6]}")
    await leaver.mint_token()
    rec.record("mcp call before logout", await leaver.mcp("list_my_ecosystems"))
    rec.record("rest logout", await leaver.rest("POST", "/api/v1/auth/logout"))
    rec.record("mcp call after logout (denied)", await leaver.mcp("list_my_ecosystems"), expect_ok=False)
    revoked = await world.signup(f"bench-revoked-{uuid.uuid4().hex[:6]}")
    await revoked.mint_token()
    rec.record("rest revoke_token", await revoked.rest("DELETE", f"/api/v1/agent-tokens/{revoked.token_id}"))
    rec.record("mcp call after revoke (denied)", await revoked.mcp("list_my_ecosystems"), expect_ok=False)


def summarize(rec: Recorder) -> list[dict]:
    rows = []
    for label, samples in rec.samples.items():
        n = len(samples)
        rows.append({
            "tool": label, "n": n, "success_rate": round(rec.successes[label] / n, 3),
            "p50_ms": round(percentile(samples, 0.5), 2), "p95_ms": round(percentile(samples, 0.95), 2),
            "mean_ms": round(statistics.fmean(samples), 2), "last_error": rec.last_error.get(label),
        })
    return rows


def print_table(rows: list[dict]) -> None:
    width = max(len(r["tool"]) for r in rows)
    print(f"{'tool'.ljust(width)}  {'n':>4}  {'ok%':>5}  {'p50 ms':>8}  {'p95 ms':>8}  {'mean ms':>8}")
    for r in rows:
        print(f"{r['tool'].ljust(width)}  {r['n']:>4}  {r['success_rate'] * 100:>4.0f}%  {r['p50_ms']:>8.2f}  {r['p95_ms']:>8.2f}  {r['mean_ms']:>8.2f}")
    for r in rows:
        if r["success_rate"] < 1:
            print(f"! {r['tool']}: {r['last_error']}")


async def main(iterations: int) -> int:
    world = await create_world()
    rec = Recorder()
    try:
        ada, ben, eco = await prepare_team(world)
        for _ in range(iterations):
            await one_iteration(world, rec, ada, ben, eco)
    finally:
        await world.close()
    rows = summarize(rec)
    print_table(rows)
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = RESULTS_DIR / f"{stamp}.json"
    path.write_text(json.dumps({"timestamp": stamp, "iterations": iterations, "results": rows}, indent=2), encoding="utf-8")
    print(f"\nwrote {path}")
    return 0 if all(r["success_rate"] == 1 for r in rows) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=20)
    sys.exit(asyncio.run(main(parser.parse_args().iterations)))
