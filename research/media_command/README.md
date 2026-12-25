# Media Command orchestration research

This directory is an isolated, standard-library-only reference for future AssistX integration. It intentionally does not import the live AssistX package, start services, connect to a graph, or require any fleet credentials.

## MC-010A: restart clock

Run `python3 -B -m unittest discover -s research/media_command -p 'test_*.py' -v` from the repository root.

Ten focused unit tests qualify the restart barrier, monotonic elapsed time, tick validation, overflow, and fail-closed persistence/readback behavior using deterministic injected fixtures. This is not qualification of durable storage, authenticated coordinator ownership, or a production graph lease service.

## Autonomous contribution gates

- Work only on isolated feature branches; preserve the exact tested source and test commands.
- Temporary execution policy (2026-12-25): run qualification in the isolated local VM using deterministic standard-library fixtures. Do not invoke GitHub Actions or Fleet Commander until Scott explicitly changes this mode. Use GitHub only for source control and evidence, with `[skip ci]` commit messages and expected-head checks. Record failed cases and test limitations; do not claim that automatic workflow triggers were disabled.
- Next slices: bounded typed subprocess runner, graph-backed restart barrier, atomic post-verification fencing, then authenticated worker and receipt contracts.
- Do not connect to live services, publish media, access private source footage, deploy, merge, or claim production admission from fixture results.
- Cross-host qualification and actual storage restoration require separately authorized staging resources.
