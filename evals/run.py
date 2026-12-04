"""uv run python -m evals.run [--runs 3] [--only name] [--model claude-sonnet-5]

Uses the Claude login or token of whoever runs it. Not part of pytest: it costs tokens
and a model is never 100%. Run it before a release and whenever the prompt, the answer
format or the approval rules change, and compare with the last table.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter

from evals.harness import Run, Scenario, invariants, play
from evals.scenarios import ALL


async def _judge(
    scenario: Scenario, args: argparse.Namespace, slots: asyncio.Semaphore
) -> tuple[list[str], Run | None]:
    async with slots:
        try:
            run = await play(scenario, model=args.model, effort=args.effort)
        except Exception as exc:  # noqa: BLE001 -- a crash is a result, not the end of the run
            return [f"crashed: {type(exc).__name__}: {exc}"], None
    checks = {**invariants(scenario, run), **scenario.check(run)}
    return [name for name, ok in checks.items() if not ok], run


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--only", help="part of a scenario name")
    parser.add_argument("--model", default="claude-sonnet-5")
    parser.add_argument("--effort", default=None)
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument("--min-pass", type=float, default=0.9, help="exit 1 below this rate")
    parser.add_argument("--show", action="store_true", help="print the thread of every failure")
    args = parser.parse_args()
    logging.basicConfig(level=logging.ERROR)

    chosen = [s for s in ALL if not args.only or args.only in s.name]
    slots = asyncio.Semaphore(args.parallel)
    jobs = [
        (s, asyncio.create_task(_judge(s, args, slots))) for s in chosen for _ in range(args.runs)
    ]
    passed = 0
    for scenario in chosen:
        results = [await job for s, job in jobs if s is scenario]
        good = sum(not failed for failed, _ in results)
        passed += good
        seconds = [run.seconds for _, run in results if run]
        print(
            f"{good}/{len(results)}  {scenario.name}  ({sum(seconds) / max(1, len(seconds)):.0f}s)"
        )
        for name, n in Counter(f for failed, _ in results for f in failed).most_common():
            print(f"       {n}x failed: {name}")
        if args.show:
            for failed, run in results:
                if failed and run:
                    print("       --- " + "; ".join(failed))
                    for post in run.posts.values():
                        print(
                            "       | " + f"[{post.kind}] {post.text}".replace("\n", "\n       | ")
                        )
                    print("       tools: " + json.dumps([n for n, _ in run.calls]))
    blocked = Counter(n for _, job in jobs for n in (job.result()[1] or Run()).blocked)
    if blocked:
        print(f"\nblocked from outside the sandbox of the run: {dict(blocked)}")
    total = len(jobs)
    print(f"\n{passed}/{total} passed ({100 * passed / max(1, total):.0f}%)")
    return 0 if passed >= args.min_pass * total else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
