from typing import Any

import pytest
from ado_replay import SERVICE
from gateway_fakes import HASH, NOW, SCOPES, gateway, token, worker
from gei_fake import GITHUB_ORG, ORG_ID, GeiGitHub, gei_clients
from urmp_contracts.bulk import BulkJob
from urmp_contracts.digest import email_digest
from urmp_contracts.envelopes import ToolErrorCode, WouldAction, WouldResult, request_body_hash
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_contracts.tools.github import MannequinClaim
from urmp_gateway.jobs import InMemoryBulkJobStore
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.pipeline.ledger import InMemoryLedger
from urmp_gateway.pipeline.shape import InMemoryArtifactStore, ResponseShaper
from urmp_gateway.registry import ToolRegistry
from urmp_gateway.runner import JobRunner
from urmp_gateway.toolboxes.github.mannequins import RECLAIM, claim_body, mannequin_tools

pytestmark = pytest.mark.unit

# Mannequin claims (doc 10, 12.3 L6; ADR-074): found by the hash of the source email, claimed
# once for the person's account, nothing when there is none, left for a human when another
# account claimed it. No address is in the plan.
OPERATION = make_operation_id(run_id="run_0007", target_entity="dev", action="create")
CLAIM = MannequinClaim(org=GITHUB_ORG, email_sha256=email_digest("Dev@Example.invalid"),
                       login="dev-gh")  # fmt: skip


class Rig:
    def __init__(self) -> None:
        self.fake = GeiGitHub(lambda: NOW)
        self.jobs = InMemoryBulkJobStore(lambda: NOW)
        self.artifacts = InMemoryArtifactStore("contoso-poc-artifacts")
        clients = gei_clients(self.fake, lambda: NOW)
        specs = mannequin_tools()
        approved = {HASH: {OPERATION: ApprovedOperation(
            args_digest(CLAIM), request_body_hash(claim_body(CLAIM)))}}  # fmt: skip
        self.gateway = gateway(approved=approved, specs=specs, jobs=self.jobs,
                               artifacts=self.artifacts, clients=clients)  # fmt: skip
        self.runner = JobRunner(registry=ToolRegistry.from_specs(specs), jobs=self.jobs,
                                shaper=ResponseShaper(self.artifacts), scopes=SCOPES,
                                ledger=InMemoryLedger(), clock=lambda: NOW,
                                clients=clients)  # fmt: skip

    def mannequin(self, email: str, claimant: str | None = None) -> None:
        self.fake.mannequins.append({"id": f"M_{len(self.fake.mannequins)}",
                                     "login": f"mona-{len(self.fake.mannequins)}",
                                     "email": email, "claimant": claimant})  # fmt: skip

    async def run(self) -> BulkJob:
        who = worker(role="bulk", principal="worker:execute", operation_id=OPERATION)
        args = CLAIM.model_dump(mode="json")
        started = await self.gateway.handle_tool_call(token(who), RECLAIM, args)
        assert started.status == "ok", started.error
        while await self.runner.run_once():
            pass
        found = await self.gateway.handle_tool_call(token(SERVICE), f"{RECLAIM}_status", args)
        assert found.data is not None
        return BulkJob.model_validate(found.data.model_dump())


async def test_the_persons_mannequin_is_found_by_email_hash_and_claimed() -> None:
    rig = Rig()
    rig.mannequin("someone-else@example.invalid")
    rig.mannequin("dev@example.invalid")
    job = await rig.run()
    assert job.state == "succeeded", job.error
    assert rig.fake.claims == [{"orgId": ORG_ID, "sourceId": "M_1", "targetId": "U_dev-gh"}]


async def test_a_person_without_a_mannequin_has_nothing_to_claim() -> None:
    rig = Rig()
    rig.mannequin("someone-else@example.invalid")
    job = await rig.run()
    assert job.state == "succeeded"
    assert rig.fake.claims == []


async def test_a_mannequin_the_account_claimed_is_not_claimed_again() -> None:
    rig = Rig()
    rig.mannequin("dev@example.invalid", claimant="dev-gh")
    assert (await rig.run()).state == "succeeded"
    assert rig.fake.claims == []


async def test_a_mannequin_another_account_claimed_is_left_for_a_human() -> None:
    rig = Rig()
    rig.mannequin("dev@example.invalid", claimant="someone-gh")
    job = await rig.run()
    assert job.error is not None
    assert job.error.code is ToolErrorCode.PRECONDITION_FAILED
    assert rig.fake.claims == []


async def test_the_dry_run_waits_for_the_imports_and_sends_nothing() -> None:
    rig = Rig()
    dry = worker(role="bulk", principal="worker:plan", manifest_hash=None, operation_id=None,
                 dry_run=True)  # fmt: skip
    result = await rig.gateway.handle_tool_call(token(dry), RECLAIM, CLAIM.model_dump(mode="json"))
    plan = WouldResult.model_validate(result.data.model_dump() if result.data else None)
    assert (plan.would, plan.preconditions[0].check) == (WouldAction.CREATE, "mannequin exists")
    assert rig.fake.auth_seen == []


def test_no_address_is_in_the_arguments() -> None:
    dumped: dict[str, Any] = CLAIM.model_dump(mode="json")
    assert "example.invalid" not in str(dumped).lower()
