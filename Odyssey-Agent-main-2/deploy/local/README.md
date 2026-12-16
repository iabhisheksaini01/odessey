# Local stack

Infrastructure for local development: Postgres with pgvector, Temporal, Redis, an S3-compatible
object store and tracing. Choices and departures from the design are in ADR-006.

## Start

```sh
cp deploy/local/.env.example deploy/local/.env    # then replace every change-me value
docker compose -f deploy/local/docker-compose.yml up -d --wait
uv run pytest -m integration
```

`--wait` returns when every service is healthy and both one-shot jobs (`temporal-schema`,
`temporal-namespace`) have exited 0.

## Services

| Service | Host address | Purpose |
|---|---|---|
| postgres | 127.0.0.1:5432 | `urmp` database (role `urmp`, pgvector); Temporal databases (role `temporal`) |
| temporal | 127.0.0.1:7233 | Temporal frontend (gRPC), namespace `urmp` |
| temporal-ui | http://127.0.0.1:8233 | Temporal web UI |
| redis | 127.0.0.1:6379 | Rate limits and idempotency cache; password required |
| object-store | http://127.0.0.1:9000, console :9001 | S3 API (RustFS) |
| otel-collector | 127.0.0.1:4317 (gRPC), :4318 (HTTP), health :13133 | OTLP traces in |
| jaeger | http://127.0.0.1:16686 | Trace UI |

## Run the gateway

`urmp-gateway serve` builds the gateway from a profile and serves MCP (Streamable HTTP) at
`gateway.url` (ADR-021). Locally it uses this stack; nothing is replaced by a fake.

1. Make a caller-token key pair, outside the repo:

   ```sh
   uv run python scripts/caller_token.py keygen --out ~/.config/urmp
   ```

2. Set the values the profile refers to (`secret://env/...`), plus the object store credentials,
   which the gateway takes from the standard AWS chain. `<...>` values are in `.env`:

   ```sh
   export URMP_ADO_PAT=<ado pat>
   export URMP_PG_DSN="host=127.0.0.1 port=5432 dbname=urmp user=urmp password=<URMP_DB_PASSWORD>"
   export URMP_REDIS_URL="redis://:<REDIS_PASSWORD>@127.0.0.1:6379/0"
   export URMP_CALLER_TOKEN_PUBLIC_KEY="$(cat ~/.config/urmp/caller-token.pub)"
   export URMP_GH_APP_ID=<github app id>
   export URMP_GH_APP_PRIVATE_KEY="$(cat <path to the app's private key>)"
   export AWS_ACCESS_KEY_ID=<OBJECT_STORE_ACCESS_KEY> AWS_SECRET_ACCESS_KEY=<OBJECT_STORE_SECRET_KEY>
   export AWS_DEFAULT_REGION=us-east-1
   ```

   The gateway does not call a model, so it starts without `GEMINI_API_KEY`. Code that calls
   `urmp_control.llm` reads the key only when it makes the call.

3. Create the artifact bucket once (`storage.s3_bucket`). The gateway checks it at startup and
   does not create it:

   ```sh
   uv run python -c "import boto3; boto3.client('s3', endpoint_url='http://127.0.0.1:9000').create_bucket(Bucket='<s3_bucket>')"
   ```

4. Start it. Migrations run at startup:

   ```sh
   uv run urmp-gateway serve --profile config/profiles/poc.local.yaml
   ```

5. Get a read token (15 minutes) and connect any MCP client to `gateway.url` with
   `Authorization: Bearer <token>`, for example MCP Inspector
   (`npx @modelcontextprotocol/inspector`, transport Streamable HTTP):

   ```sh
   uv run python scripts/caller_token.py issue --key ~/.config/urmp/caller-token.key --tenant <tenant>
   ```

Every call is in `gateway.tool_calls` in Postgres.

Client setup (MCP Inspector, curl, Python) and fixes for common errors are in
[docs/connect-to-the-gateway.md](../../docs/connect-to-the-gateway.md).

## Run the job runner

Bulk snapshots (ADR-044) run in `urmp-gateway jobs`, a process of its own beside the gateway. It
takes the same profile and environment as `serve` (steps 2 and 3 above), and reaches the
provider through the same toolbox, credentials and rate limits. In another shell:

```sh
uv run urmp-gateway jobs --profile config/profiles/poc.local.yaml
```

It claims queued jobs from `gateway.bulk_jobs`, pages the provider, and writes each job's rows to
the artifact bucket as gzipped JSON lines. Each attempt is a row in `gateway.tool_calls`. A run
without bulk invocations does not need it. Without it, a bulk extraction waits until its activity
timeouts run out, then becomes a decision (`retry` finds the same queued job).

## Run discovery

`urmp-control worker` builds the control worker from the same profile and serves the profile's
`temporal.control_queue` (ADR-035). It reaches providers only through the running gateway.

1. With the gateway running (above), set the worker's own values in another shell. The signing
   key is the private half of the pair from step 1 above:

   ```sh
   export URMP_PG_DSN="host=127.0.0.1 port=5432 dbname=urmp user=urmp password=<URMP_DB_PASSWORD>"
   export URMP_CALLER_TOKEN_PRIVATE_KEY="$(cat ~/.config/urmp/caller-token.key)"
   set -a; . ~/.config/urmp/gemini.env; set +a   # GEMINI_API_KEY=<key>, in a file only you can read
   export AWS_ACCESS_KEY_ID=<OBJECT_STORE_ACCESS_KEY> AWS_SECRET_ACCESS_KEY=<OBJECT_STORE_SECRET_KEY>
   export AWS_DEFAULT_REGION=us-east-1
   ```

   The object store credentials let the worker read bulk snapshots back from the artifact
   bucket (ADR-044); it reads nothing else there.

   Every run calls the reasoning model once, for the Topology Agent (ADR-041); skills in agentic
   mode call it too. The key is read at the first model call. Without it, the topology step fails
   with `SECRET_NOT_FOUND`.

2. Start the worker. Control migrations and checkpoint tables are set up at startup:

   ```sh
   uv run urmp-control worker --profile config/profiles/poc.local.yaml
   ```

3. Start a discovery run and wait for its result. `--as` is the principal starting the run;
   the profile's `control.roles` lists who may answer (ADR-037):

   ```sh
   uv run urmp-control discover --profile config/profiles/poc.local.yaml \
     --run-id run_0001 --as user:<you>
   ```

   The run first resolves its providers through the gateway (ADR-040): the source's flavor,
   scale unit, region and tenant, the target's plan, and the constraints. Each hard stop not
   listed in the profile's `control.accepted_constraints` (for example `residency-mismatch`)
   is a decision, answered `accept` or `stop` as below. `stop` ends the run before anything is
   planned. The resolution is in `control.runs.providers`.

   Then the topology (ADR-041). The run reads every project the org lists, as
   `service:topology`: group memberships, pipeline template repos, submodules, repositories and
   the work item count. The Topology Agent proposes A, B or C from that summary, citing ledger
   rows, and may flag projects, for example an empty one, for exclusion. If the model cannot be
   reached, a rule-based fallback proposes A. The run then waits for these decisions:

   - `dec:topology`, answered `A`, `B` or `C`; the proposal's recommendation is the default;
   - `dec:topology:project:<project id>` for each flagged project, answered `include` or
     `exclude`, or `own_org` under C.

   The run discovers every project the org lists except the excluded ones. The evidence, the
   proposal and the decision are in `control.runs.topology_evidence`, `control.agent_outputs`
   and `control.runs.topology_decision`.

   Then the target foundation (ADR-043). The run checks the target org in dry run, as
   `worker:foundation`: the profile's `target.baseline` and `target.custom_properties` (a select
   offers the projects in scope), the sandbox org and the GEI user. If anything needs writing,
   the run waits for one decision:

   - `dec:foundation`, answered `skip` (the default, nothing is written) or `apply` (the writes
     listed in the question are made on the target org, then the org is checked again).

   The planned writes are a manifest in `control.manifests`; the gateway runs a write only for an
   operation of an approved manifest, with the arguments it lists. A missing sandbox org or GEI
   user is reported in the result and does not stop the run.

   Then the org plan (ADR-045). The Org Supervisor (reasoning model) reads the domain catalog
   (`skills/providers/azure-devops/domains.yaml`), which entities the pack has skills for, and
   the topology facts, and proposes the order of the domains and any skips. The run waits for:

   - `dec:domains`, answered `approve` (the default, the proposed order) or `catalog` (the
     catalog's order); the question gives the Org Supervisor's reasons;
   - `dec:domains:skip:<kind>:<target>` for each proposed skip, answered `keep` (the default) or
     `skip`.

   Then each domain is planned (ADR-044). For each skill and project, a volume probe (a read as
   `service:mode-probe`) counts the items, and the domain supervisor (fast model) picks a mode:
   `agentic`, `deterministic` or `bulk`. The skill's `volume` limits override the pick, for
   example a project with more repositories than `inline_max` is read in bulk. If any scope runs
   in bulk, the run waits for one decision:

   - `dec:snapshot`, answered `approve` (the default; the snapshot jobs listed in the question
     run, see "Run the job runner") or `skip` (those scopes are reported as skipped).

   The plans are in `control.agent_outputs`; the snapshot manifest is in `control.manifests`.

4. A failed extraction becomes a decision, and the run waits for it. From another shell, list
   the open decisions and answer each one with `retry` or `exclude`, as a principal with the
   approver role:

   ```sh
   uv run urmp-control pending --profile config/profiles/poc.local.yaml --run-id run_0001
   uv run urmp-control decide --profile config/profiles/poc.local.yaml --run-id run_0001 \
     --decision <decision id> --choice exclude --as user:<approver>
   ```

   `pause`, `resume` and `abort --reason <text>` take `--as` with an operator principal.

   To see what each step decided and why (rules, agents with their reasons, and human answers),
   in order:

   ```sh
   uv run urmp-control explain --profile config/profiles/poc.local.yaml --run-id run_0001
   ```

   The same lines are the run's current details in the Temporal UI, and each step on its timeline
   is named, with whether AI is involved.
   Reminders for open decisions are rows in `control.notifications`.

Records are in `control.entities`, one row per entity, and `control.entity_sets`, one row per
skill and scope. The run itself, with its pinned skill pack and status, is in `control.runs`, and
the supervisors' plans and the topology proposal are in `control.agent_outputs` (ADR-038). The run is in the Temporal UI
at http://127.0.0.1:8233 as `<tenant>.<run id>.discover`.

## Stop

```sh
docker compose -f deploy/local/docker-compose.yml down       # keep data
docker compose -f deploy/local/docker-compose.yml down -v    # delete data volumes
```

The init script under `postgres/init/` runs only on an empty volume. After changing it, run
`down -v` and start again.
