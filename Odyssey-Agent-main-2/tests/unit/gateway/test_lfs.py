import base64
import gzip
import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from ado_replay import SERVICE
from gateway_fakes import HASH, NOW, SCOPES, gateway, token, worker
from gei_fake import ADO_ORG, ADO_PAT, APP_TOKEN, GITHUB_ORG, GeiGitHub, gei_clients
from urmp_contracts.bulk import BulkJob
from urmp_contracts.envelopes import ToolErrorCode, request_body_hash
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_contracts.tools.github import LfsPush
from urmp_gateway.errors import GatewayError
from urmp_gateway.jobs import InMemoryBulkJobStore
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.pipeline.ledger import InMemoryLedger
from urmp_gateway.pipeline.shape import InMemoryArtifactStore, ResponseShaper
from urmp_gateway.registry import ToolRegistry
from urmp_gateway.runner import JobRunner
from urmp_gateway.toolboxes.github.lfs import (
    PUSH_LFS,
    Runner,
    git_urls,
    lfs_body,
    lfs_tools,
    run_git,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs is not installed"),
]

# The LFS push after a GEI import (doc 10, 12.3; ADR-070), with real git and git-lfs on local
# repositories: the source has LFS objects, the target has the history GEI moved and none of
# them. Credentials reach git only through its environment.
STATUS = f"{PUSH_LFS}_status"
OPERATION = make_operation_id(run_id="run_0007", target_entity="payments-api", action="push_lfs")
ARGS = LfsPush(org=GITHUB_ORG, repo="payments-api", source_org=ADO_ORG,
               source_project="Payments", source_repository="payments-api")  # fmt: skip
IDENTITY = ["-c", "user.name=Contoso Dev", "-c", "user.email=dev@example.invalid"]


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *IDENTITY, *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603, S607


def repositories(tmp: Path, *, lfs: bool = True) -> tuple[Path, Path]:
    work, source, target = tmp / "work", tmp / "source.git", tmp / "target.git"
    work.mkdir()
    git("init", "-q", "-b", "develop", cwd=work)
    if lfs:
        git("lfs", "install", "--local", cwd=work)
        git("lfs", "track", "*.bin", cwd=work)
        (work / "model.bin").write_bytes(os.urandom(3000))
        (work / "weights.bin").write_bytes(os.urandom(1000))
    (work / "README.md").write_text("payments api\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "first", cwd=work)
    git("init", "-q", "--bare", str(source), cwd=tmp)
    git("push", "-q", f"file://{source}", "develop", cwd=work)
    # GEI moved the history and no LFS object: a bare clone copies none.
    git("clone", "-q", "--bare", str(source), str(target), cwd=tmp)
    return source, target


def stored(mirror: Path) -> set[str]:
    return {f.name for f in (mirror / "lfs" / "objects").glob("*/*/*")}


class Rig:
    def __init__(
        self, source: Path, target: Path, run: Runner = run_git, args: LfsPush = ARGS
    ) -> None:
        self.args = args
        self.jobs = InMemoryBulkJobStore(lambda: NOW)
        self.artifacts = InMemoryArtifactStore("contoso-poc-artifacts")
        clients = gei_clients(GeiGitHub(lambda: NOW), lambda: NOW)
        specs = lfs_tools(urls=lambda args, org: (f"file://{source}", f"file://{target}"),
                          run=run)  # fmt: skip
        approved = {HASH: {OPERATION: ApprovedOperation(
            args_digest(args), request_body_hash(lfs_body(args)))}}  # fmt: skip
        self.gateway = gateway(approved=approved, specs=specs, jobs=self.jobs,
                               artifacts=self.artifacts, clients=clients)  # fmt: skip
        self.runner = JobRunner(registry=ToolRegistry.from_specs(specs), jobs=self.jobs,
                                shaper=ResponseShaper(self.artifacts), scopes=SCOPES,
                                ledger=InMemoryLedger(), clock=lambda: NOW,
                                clients=clients)  # fmt: skip

    async def run(self) -> BulkJob:
        who = worker(role="bulk", principal="worker:execute", operation_id=OPERATION)
        args = self.args.model_dump(mode="json")
        started = await self.gateway.handle_tool_call(token(who), PUSH_LFS, args)
        assert started.status == "ok", started.error
        while await self.runner.run_once():
            pass
        result = await self.gateway.handle_tool_call(token(SERVICE), STATUS, args)
        assert result.data is not None
        return BulkJob.model_validate(result.data.model_dump())

    def rows(self, key: str) -> list[dict[str, Any]]:
        return [json.loads(line) for line in
                gzip.decompress(self.artifacts.objects[key]).splitlines()]  # fmt: skip


async def test_every_object_reaches_github_and_is_counted(tmp_path: Path) -> None:
    source, target = repositories(tmp_path)
    assert stored(target) == set()
    rig = Rig(source, target)
    job = await rig.run()
    assert job.state == "succeeded", job.error
    assert job.artifact is not None
    (row,) = rig.rows(job.artifact.key)
    assert (row["objects"], row["bytes"]) == (2, 4000)
    assert stored(target) == stored(source)


async def test_a_repository_without_lfs_objects_pushes_nothing(tmp_path: Path) -> None:
    source, target = repositories(tmp_path, lfs=False)
    commands: list[list[str]] = []

    async def recording(command: list[str], cwd: Path, env: Mapping[str, str]) -> None:
        commands.append(command)
        await run_git(command, cwd, env)

    job = await Rig(source, target, recording).run()
    assert job.state == "succeeded"
    assert job.artifact is not None
    assert [c[:2] for c in commands] == [["clone", "--mirror"], ["lfs", "fetch"]]


async def test_objects_github_does_not_serve_fail_the_job(tmp_path: Path) -> None:
    source, target = repositories(tmp_path)

    async def no_push(command: list[str], cwd: Path, env: Mapping[str, str]) -> None:
        if command[:2] != ["lfs", "push"]:
            await run_git(command, cwd, env)

    rig = Rig(source, target, no_push)
    job = await rig.run()
    assert job.error is not None
    assert "serves 0 of 2 objects" in job.error.message
    missing = next(k for k in rig.artifacts.objects if "/missing/" in k)
    assert {r["oid"] for r in rig.rows(missing)} == stored(source)


async def test_git_gets_its_credentials_from_its_environment_never_its_arguments(
    tmp_path: Path,
) -> None:
    source, target = repositories(tmp_path)
    seen: list[tuple[list[str], dict[str, str]]] = []

    async def recording(command: list[str], cwd: Path, env: Mapping[str, str]) -> None:
        seen.append((command, dict(env)))
        await run_git(command, cwd, env)

    await Rig(source, target, recording).run()
    _, env = seen[0]
    assert not any(ADO_PAT in part or APP_TOKEN in part for c, _ in seen for part in c)
    ado = base64.b64encode(f":{ADO_PAT}".encode()).decode()
    app = base64.b64encode(f"x-access-token:{APP_TOKEN}".encode()).decode()
    assert env["GIT_CONFIG_KEY_0"] == "http.https://dev.azure.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {ado}"
    assert env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_1"] == f"Authorization: Basic {app}"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


async def test_the_scratch_directory_is_removed(tmp_path: Path) -> None:
    source, target = repositories(tmp_path)
    places: list[Path] = []

    async def recording(command: list[str], cwd: Path, env: Mapping[str, str]) -> None:
        places.append(cwd)
        await run_git(command, cwd, env)

    await Rig(source, target, recording).run()
    assert places
    assert not any(p.exists() for p in places)


async def test_a_source_outside_the_gateways_ado_org_is_refused(tmp_path: Path) -> None:
    source, target = repositories(tmp_path)
    job = await Rig(source, target, args=ARGS.model_copy(update={"source_org": "elsewhere"})).run()
    assert job.error is not None
    assert job.error.code is ToolErrorCode.AUTHZ_DENIED
    assert stored(target) == set()


async def test_without_git_the_job_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(GatewayError) as raised:
        await run_git(["--version"], tmp_path, {})
    assert raised.value.code is ToolErrorCode.PRECONDITION_FAILED


def test_the_remotes_are_the_ado_repository_and_the_github_one() -> None:
    args = ARGS.model_copy(update={"source_project": "Payments Team"})
    assert git_urls(args, ADO_ORG) == (
        f"https://dev.azure.com/{ADO_ORG}/Payments%20Team/_git/payments-api",
        f"https://github.com/{GITHUB_ORG}/payments-api.git",
    )
