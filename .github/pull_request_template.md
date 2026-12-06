## What and why

<!-- What this changes and why. Link the issue it closes. -->

## Checklist

- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run mypy src` passes
- [ ] `uv run pytest -q` passes
- [ ] Sandbox or gateway change: `uv run pytest -q -m "docker or online"` passes
- [ ] New behaviour has a test
- [ ] Schema change: migration included, `uv run alembic check` passes
- [ ] `docs/agents/memory.md` updated if what is built, a gotcha or an open question changed
- [ ] Non-obvious design choice: decision record added in `docs/agents/decisions/`
- [ ] No guardrail in `docs/agents/guardrails.md` is weakened
