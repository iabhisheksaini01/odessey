from urmp_contracts.base import ContractModel
from urmp_contracts.ids import NonEmpty, Sha256Digest
from urmp_contracts.settings import GitHubOrg


# What the gateway enforces, pinned into the plan manifest (doc 10, 10.4; ADR-060): its version,
# its rate limits and its tool registry, each by digest. A plan is approved under one policy.
class GatewayPolicyArgs(ContractModel):
    org: GitHubOrg


class GatewayPolicy(ContractModel):
    version: NonEmpty
    limits_sha256: Sha256Digest
    tools_sha256: Sha256Digest
    policy_sha256: Sha256Digest
