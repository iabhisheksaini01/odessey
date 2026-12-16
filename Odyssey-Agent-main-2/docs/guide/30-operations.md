# 30: Operations

How to run Odyssey on one machine, where to look when something is wrong, and how to test.

---

## 1. What runs

```
 Docker (deploy/local/docker-compose.yml)          Odyssey processes (uv run …)
 ┌─────────────────────────────────────┐         ┌─────────────────────────────────────┐
 │ Postgres          :5432             │         │ urmp-gateway serve   :8700 /mcp     │
 │ Temporal          :7233  (UI :8233) │         │ urmp-gateway jobs    bulk job runner│
 │ Redis             :6379             │         │ urmp-control worker  workflows      │
 │ object store      :9000             │         │ urmp-control api     :8710          │
 │ OTel :4317 → Jaeger :16686          │         │ UI (static files)    :5173          │
 └─────────────────────────────────────┘         └─────────────────────────────────────┘
```

---

## 2. Start it, step by step

**1. The profile.** Copy `config/profiles/example.yaml` to `config/profiles/<name>.local.yaml`
(git-ignored) and fill in the real org names. Its sections:

| Section | Says |
|---|---|
| `source`, `target` | the Azure DevOps org and the GitHub org (and the sandbox org for rules) |
| `llm` | model provider, model aliases (`reasoning`, `fast`, `embed`), budgets, guards |
| `storage` | Postgres, Redis and object store addresses |
| `gateway` | `allowed_scopes`, the secret store, the caller-token public key |
| `skills` | the skill pack folder |
| `temporal` | address, namespace, queue, payload and activity limits |
| `control` | the token signing key, `roles`, accepted constraints |
| `plan` | wave size, quiet windows, `approvals_required` |
| `rules` | how similar a library rule must be to be proposed |

**2. The secrets.** The profile holds only `secret://` references. For local work they are
`secret://env/<NAME>`, so export those variables in your shell first (ADO token, GitHub App key,
caller-token keys, model key). Deployed profiles use `secret://aws-sm/<name>`.

**3. The services.**

```bash
docker compose -f deploy/local/docker-compose.yml up -d --wait
```

**4. The processes**, each in its own terminal, from the repo root:

```bash
uv run urmp-gateway serve  --profile config/profiles/<name>.local.yaml
uv run urmp-gateway jobs   --profile config/profiles/<name>.local.yaml
uv run urmp-control worker --profile config/profiles/<name>.local.yaml
uv run urmp-control api    --profile config/profiles/<name>.local.yaml --origin http://localhost:5173
```

The gateway and worker run the database migrations when they start.

**5. Check.** Open `http://127.0.0.1:8710/docs`, then `GET /api/profile`. Temporal's UI at
`http://localhost:8233` shows every workflow.

If a virtual environment from another project is active, run `uv` with `VIRTUAL_ENV=` in front
so it uses this repo's `.venv`.

---

## 3. When something is wrong

| You see | Look at |
|---|---|
| `secret://env/… variable is unset or empty` | the variable is not exported in that terminal |
| `Address already in use` | an old process still holds the port: `lsof -ti tcp:<port>` |
| the browser cannot call the API | the UI's address must be passed as `--origin` (CORS) |
| a run waits and nothing happens | `GET /api/runs/{id}` story; then `/decisions` and `/checklist` |
| a run failed | Temporal UI: the workflow's history shows the failing activity and its error |
| a provider call failed | `gateway.tool_calls`: one row per call, with tool, status and error code |
| a write's effect | `gateway.operations` (what was written, and whether it created the object) |
| an agent's answer | `control.agent_outputs` and `control.llm_calls` |
| slow steps | Jaeger, `http://localhost:16686`: one span per tool call and per model call |

Never terminate a Temporal workflow to "clean up" without asking its owner: a stopped run cannot
be resumed.

---

## 4. Tests and checks

```bash
uv run pytest -m unit                     # fast, no services, no network
uv run pytest -m integration              # needs the Docker services
uv run pytest -m live                     # real providers; skipped unless its env is set
uv run pytest -m eval                     # agent eval cases
uv run ruff check . && uv run ruff format --check .
uv run mypy                               # strict
```

By default `pytest` leaves out `integration`, `live` and `eval`. Run unit tests, ruff and mypy
before every commit.

---

## 5. Known limits

- The run API has no sign-in yet. It listens on `127.0.0.1` only (ADR-079).
- Roles live in the profile until the control surface holds them.
- Swagger and ReDoc load their scripts from a CDN, so `/docs` needs internet access.
- A level does not yet run a separate verification step after it ends (planned `VerifyLevel`).
