# Odyssey

A platform that migrates a whole version-control organization (identities, permissions, projects,
repos, pipelines, boards, packages and settings) from one platform to another. Azure DevOps to
GitHub is the first pair. Agents propose, the MCP gateway does all provider I/O, schemas check
results and humans approve every write.

## Layout

| Path | What |
|---|---|
| `packages/urmp-contracts` | Library: canonical model, settings, secret refs, error codes |
| `packages/urmp-secrets` | Library: resolves `secret://` refs; gateway and worker only |
| `packages/urmp-gateway` | Service: MCP gateway, the only door to providers |
| `packages/urmp-control` | Temporal control worker and API: workflows, engines, agents, LLM gateway |
| `packages/urmp-worker` | Temporal data-plane worker: bulk jobs |
| `packages/urmp-cli` | Operator CLI |
| `skills/` | Versioned skill pack: provider skills, mappings, runbooks, prompts |
| `config/profiles/` | Settings profiles; real ones are `*.local.yaml` and git-ignored (ADR-007) |
| `deploy/local/` | Local stack (Docker Compose) |
| `docs/adr/` | Architecture decision records |
| `tests/` | Test suites |

Deployable packages never import each other. They share code only through `urmp-contracts`, and
the gateway and worker also through `urmp-secrets` (ADR-001, ADR-007).

## Development

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --all-packages
uv run pytest -m unit
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

Integration tests need the local stack; see [deploy/local/README.md](deploy/local/README.md).
