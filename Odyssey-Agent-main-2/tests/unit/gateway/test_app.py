from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from gateway_fakes import SPECS
from pack_builder import write_pack, write_skill
from repo_layout import REPO_ROOT, SKILLS_DIR
from urmp_contracts.errors import ConfigError
from urmp_contracts.settings import Settings, load_settings
from urmp_contracts.skill_pack import SkillPack, load_skill_pack
from urmp_gateway.app import (
    load_caller_token_key,
    scope_policy,
    secret_backends,
    skill_tools_from_pack,
)
from urmp_gateway.pipeline.scope import DenyRule
from urmp_gateway.registry import ToolRegistry
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_secrets.aws_sm import AwsSecretsManagerBackend
from urmp_secrets.env import EnvSecretBackend

pytestmark = pytest.mark.unit

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
ENVIRON: dict[str, str] = {}


def settings(**gateway: Any) -> Settings:
    raw = yaml.safe_load(EXAMPLE.read_text("utf-8"))
    raw["gateway"].update(gateway)
    return Settings.model_validate(raw)


def with_key_ref(ref: str) -> Settings:
    return settings(caller_token_public_key_ref=ref)


class NoAws:
    def __call__(self) -> Any:
        raise AssertionError("no aws-sm ref in the profile, so no client is made")


class TestSecretBackends:
    def test_local_profile_uses_only_the_environment(self) -> None:
        backends = secret_backends(load_settings(EXAMPLE, ENVIRON), ENVIRON, NoAws())
        assert set(backends) == {"env"}
        assert isinstance(backends["env"], EnvSecretBackend)

    def test_aws_backend_is_built_when_a_ref_uses_it(self) -> None:
        profile = with_key_ref("secret://aws-sm/urmp/caller-token-pub")
        client: Any = object()
        backends = secret_backends(profile, ENVIRON, lambda: client)
        assert set(backends) == {"env", "aws-sm"}
        aws = backends["aws-sm"]
        assert isinstance(aws, AwsSecretsManagerBackend)
        assert aws.client is client

    def test_one_aws_client_serves_every_aws_ref(self) -> None:
        raw = yaml.safe_load(EXAMPLE.read_text("utf-8"))
        raw["source"]["credential_ref"] = "secret://aws-sm/urmp/ado-pat"
        raw["storage"]["postgres_dsn_ref"] = "secret://aws-sm/urmp/pg-dsn"
        made: list[object] = []

        def client() -> Any:
            made.append(object())
            return made[-1]

        secret_backends(Settings.model_validate(raw), ENVIRON, client)
        assert len(made) == 1

    def test_unknown_backend_is_refused_at_startup(self) -> None:
        profile = with_key_ref("secret://vault/urmp/caller-token-pub")
        with pytest.raises(ConfigError, match="vault"):
            secret_backends(profile, ENVIRON, NoAws())


class TestScopePolicy:
    def test_home_and_allowed_orgs_come_from_the_profile(self) -> None:
        policy = scope_policy(load_settings(EXAMPLE, ENVIRON))
        assert policy.tenant == "contoso-poc"
        assert dict(policy.home_orgs) == {"ado": "contoso-source", "github": "contoso-target"}
        assert dict(policy.allowed_orgs) == {
            "ado": frozenset({"contoso-source"}),
            "github": frozenset({"contoso-target", "contoso-sandbox"}),
        }

    def test_deny_rules_come_from_the_profile(self) -> None:
        rule = {"provider": "ado", "org": "contoso-source", "project": "test1"}
        policy = scope_policy(settings(deny=[rule]))
        assert policy.denied == (DenyRule(provider="ado", org="contoso-source", project="test1"),)

    # The rule sandbox (ADR-065): the profile's sandbox org is where sandbox principals work.
    def test_the_profiles_sandbox_org_is_the_sandbox(self) -> None:
        assert scope_policy(load_settings(EXAMPLE, ENVIRON)).sandbox_orgs == frozenset(
            {"contoso-sandbox"}
        )


def pem(key: ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey) -> str:
    public = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    return public.decode("ascii")


class TestPublicKey:
    def test_ec_public_key_is_loaded(self) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        assert load_caller_token_key(pem(key)).public_numbers() == key.public_key().public_numbers()

    def test_text_that_is_not_pem_is_refused_without_echo(self) -> None:
        with pytest.raises(ConfigError, match="not a PEM public key") as caught:
            load_caller_token_key("sk-not-a-key")
        assert "sk-not-a-key" not in str(caught.value)

    def test_rsa_key_is_refused(self) -> None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with pytest.raises(ConfigError, match="EC"):
            load_caller_token_key(pem(key))


class TestSkillTools:
    def pack(self, root: Path, tools: dict[str, Any]) -> SkillPack:
        write_skill(write_pack(root), tools=tools)
        return load_skill_pack(root)

    def test_agents_get_the_read_grants_of_their_skill(self, tmp_path: Path) -> None:
        limit = {"repository": {"pattern": "^repo-[a-z]+$"}}
        tools = {
            "read": [{"name": "ado.git.get_repository", "constraints": limit}],
            "execute": [{"name": "github.repos.update"}],
        }
        grants = skill_tools_from_pack(self.pack(tmp_path, tools), ToolRegistry.from_specs(SPECS))
        assert list(grants) == ["provider-a/code.item@0.1.0"]
        assert list(grants["provider-a/code.item@0.1.0"]) == ["ado.git.get_repository"]
        constraint = grants["provider-a/code.item@0.1.0"]["ado.git.get_repository"]["repository"]
        assert constraint.pattern == "^repo-[a-z]+$"

    def test_skill_without_tools_grants_nothing(self, tmp_path: Path) -> None:
        write_skill(write_pack(tmp_path), front={"tools": None})
        grants = skill_tools_from_pack(load_skill_pack(tmp_path), ToolRegistry.from_specs(SPECS))
        assert grants == {"provider-a/code.item@0.1.0": {}}

    def test_pack_that_does_not_fit_the_registry_stops_startup(self, tmp_path: Path) -> None:
        pack = self.pack(tmp_path, {"read": [{"name": "ado.git.gone"}]})
        with pytest.raises(ConfigError, match=r"urmp-skills@0\.1\.0.*ado\.git\.gone"):
            skill_tools_from_pack(pack, ToolRegistry.from_specs(SPECS))

    def test_the_repository_pack_fits_the_gateway(self) -> None:
        grants = skill_tools_from_pack(
            load_skill_pack(SKILLS_DIR), ToolRegistry.from_specs(GATEWAY_TOOLS)
        )
        assert grants
