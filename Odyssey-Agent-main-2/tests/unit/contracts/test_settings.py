from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from repo_layout import REPO_ROOT
from urmp_contracts.errors import ConfigError
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.settings import (
    BedrockProviderSettings,
    GeminiProviderSettings,
    load_settings,
)

pytestmark = pytest.mark.unit

EXAMPLE_PROFILE = REPO_ROOT / "config" / "profiles" / "example.yaml"
# The example profile has no ${VAR} placeholders, so it loads with nothing set.
ENVIRON: dict[str, str] = {}

ProfileWriter = Callable[[Callable[[dict[str, Any]], None]], Path]


@pytest.fixture
def write_profile(tmp_path: Path) -> ProfileWriter:
    def write(change: Callable[[dict[str, Any]], None]) -> Path:
        profile = yaml.safe_load(EXAMPLE_PROFILE.read_text(encoding="utf-8"))
        change(profile)
        path = tmp_path / "profile.yaml"
        path.write_text(yaml.safe_dump(profile), encoding="utf-8")
        return path

    return write


def test_example_profile_loads() -> None:
    settings = load_settings(EXAMPLE_PROFILE, ENVIRON)
    assert settings.source.org == "contoso-source"
    assert settings.target.org == "contoso-target"
    assert settings.source.credential_ref == SecretRef.parse("secret://env/URMP_ADO_PAT")
    assert settings.llm.budgets.per_run_usd == Decimal(25)


def placeholders(p: dict[str, Any]) -> None:
    p["llm"]["models"]["fast"]["model"] = "${FAST_MODEL}"
    p["storage"]["s3_bucket"] = "${ARTIFACT_BUCKET}"


def test_placeholders_are_filled_from_environment(write_profile: ProfileWriter) -> None:
    environ = {"FAST_MODEL": "model-fast", "ARTIFACT_BUCKET": "contoso-artifacts"}
    settings = load_settings(write_profile(placeholders), environ)
    assert settings.llm.models.fast.model == "model-fast"
    assert settings.storage.s3_bucket == "contoso-artifacts"


def test_missing_variables_are_all_named_in_one_error(write_profile: ProfileWriter) -> None:
    with pytest.raises(ConfigError, match="ARTIFACT_BUCKET, FAST_MODEL"):
        load_settings(write_profile(placeholders), {})


def test_placeholder_inside_a_longer_string_is_filled(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["storage"]["s3_bucket"] = "${BUCKET_PREFIX}-artifacts"

    settings = load_settings(write_profile(change), {**ENVIRON, "BUCKET_PREFIX": "contoso"})
    assert settings.storage.s3_bucket == "contoso-artifacts"


def test_unknown_field_is_rejected(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["gateway"]["allow_everything"] = True

    with pytest.raises(ConfigError, match=r"gateway\.allow_everything"):
        load_settings(write_profile(change), ENVIRON)


def test_source_org_outside_allowed_scopes_is_rejected(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["source"]["org_url"] = "https://dev.azure.com/other-org"

    with pytest.raises(ConfigError, match="other-org"):
        load_settings(write_profile(change), ENVIRON)


def test_target_org_outside_allowed_scopes_is_rejected(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["target"]["org"] = "other-target"

    with pytest.raises(ConfigError, match="other-target"):
        load_settings(write_profile(change), ENVIRON)


def test_org_allow_list_match_ignores_case(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["gateway"]["allowed_scopes"]["ado_orgs"] = ["Contoso-Source"]

    assert load_settings(write_profile(change), ENVIRON).source.org == "contoso-source"


@pytest.mark.parametrize(
    "org_url",
    [
        "https://contoso-source.visualstudio.com",
        "http://dev.azure.com/contoso-source",
        "https://dev.azure.com/contoso-source/project",
        "https://dev.azure.com/",
    ],
)
def test_source_url_must_be_an_https_dev_azure_org_root(
    write_profile: ProfileWriter, org_url: str
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["source"]["org_url"] = org_url

    with pytest.raises(ConfigError, match=r"source\.org_url"):
        load_settings(write_profile(change), ENVIRON)


def test_plaintext_token_in_a_ref_field_is_rejected_without_echo(
    write_profile: ProfileWriter,
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["target"]["gei_pat_ref"] = "ghp_plaintexttoken"

    with pytest.raises(ConfigError, match=r"target\.gei_pat_ref") as caught:
        load_settings(write_profile(change), ENVIRON)
    assert "ghp_plaintexttoken" not in str(caught.value)


def test_artifact_and_receipt_buckets_must_differ(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["storage"]["receipts_bucket"] = p["storage"]["s3_bucket"]

    with pytest.raises(ConfigError, match="receipts_bucket"):
        load_settings(write_profile(change), ENVIRON)


@pytest.mark.parametrize(
    ("field", "value"),
    [("per_run_usd", 0), ("per_agent_call_tokens", -1), ("per_agent_type_calls", 0)],
)
def test_budgets_must_be_positive(write_profile: ProfileWriter, field: str, value: int) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["budgets"][field] = value

    with pytest.raises(ConfigError, match=field):
        load_settings(write_profile(change), ENVIRON)


def test_validation_error_does_not_echo_input_values(write_profile: ProfileWriter) -> None:
    sentinel = "do-not-print-this-value"

    def change(p: dict[str, Any]) -> None:
        p["gateway"]["bind_host"] = "${LEAKY}"

    with pytest.raises(ConfigError) as caught:
        load_settings(write_profile(change), {**ENVIRON, "LEAKY": sentinel})
    assert sentinel not in str(caught.value)
    assert caught.value.__cause__ is None


def test_profile_that_is_not_a_mapping_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "list.yaml"
    path.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        load_settings(path, ENVIRON)


def test_invalid_yaml_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("tenant: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="yaml"):
        load_settings(path, ENVIRON)


def test_missing_profile_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / "absent.yaml", ENVIRON)


def test_settings_are_immutable() -> None:
    settings = load_settings(EXAMPLE_PROFILE, ENVIRON)
    with pytest.raises(ValidationError):
        settings.tenant = "changed"  # type: ignore[misc]


def test_example_profile_names_the_gateway_stores_and_key() -> None:
    settings = load_settings(EXAMPLE_PROFILE, ENVIRON)
    assert settings.storage.redis_url_ref == SecretRef.parse("secret://env/URMP_REDIS_URL")
    assert str(settings.storage.s3_endpoint_url) == "http://127.0.0.1:9000/"
    assert settings.gateway.caller_token_public_key_ref == SecretRef.parse(
        "secret://env/URMP_CALLER_TOKEN_PUBLIC_KEY"
    )


def test_s3_endpoint_defaults_to_aws(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        del p["storage"]["s3_endpoint_url"]

    assert load_settings(write_profile(change), ENVIRON).storage.s3_endpoint_url is None


def test_gateway_listens_on_the_url_port_and_path() -> None:
    gateway = load_settings(EXAMPLE_PROFILE, ENVIRON).gateway
    assert (str(gateway.bind_host), gateway.port, gateway.path) == ("127.0.0.1", 8700, "/mcp")


@pytest.mark.parametrize("url", ["http://127.0.0.1:8700", "http://127.0.0.1:8700/", "ftp://x/mcp"])
def test_gateway_url_needs_an_http_path(write_profile: ProfileWriter, url: str) -> None:
    def change(p: dict[str, Any]) -> None:
        p["gateway"]["url"] = url

    with pytest.raises(ConfigError, match=r"gateway\.url"):
        load_settings(write_profile(change), ENVIRON)


def test_bind_host_must_be_an_ip_address(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["gateway"]["bind_host"] = "example.invalid"

    with pytest.raises(ConfigError, match="bind_host"):
        load_settings(write_profile(change), ENVIRON)


def test_deny_rules_are_read(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["gateway"]["deny"] = [{"provider": "ado", "org": "contoso-source", "project": "test1"}]

    (rule,) = load_settings(write_profile(change), ENVIRON).gateway.deny
    assert (rule.provider, rule.org, rule.project, rule.repository) == (
        "ado",
        "contoso-source",
        "test1",
        None,
    )


def test_deny_rule_org_must_be_an_allowed_org(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["gateway"]["deny"] = [{"provider": "github", "org": "contoso-source"}]

    with pytest.raises(ConfigError, match="deny"):
        load_settings(write_profile(change), ENVIRON)


def test_gateway_path_can_be_nested(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["gateway"]["url"] = "https://gateway.example.invalid/urmp/mcp"

    gateway = load_settings(write_profile(change), ENVIRON).gateway
    assert (gateway.port, gateway.path) == (443, "/urmp/mcp")


def test_example_profile_routes_every_alias_to_a_named_provider() -> None:
    llm = load_settings(EXAMPLE_PROFILE, ENVIRON).llm
    assert set(llm.providers) == {"gemini"}
    gemini = llm.providers["gemini"]
    assert isinstance(gemini, GeminiProviderSettings)
    assert gemini.api_key_ref == SecretRef.parse("secret://env/GEMINI_API_KEY")
    routes = (llm.models.reasoning, llm.models.fast, llm.models.embed)
    assert {route.provider for route in routes} == {"gemini"}


def test_alias_routed_to_an_unknown_provider_is_rejected(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["models"]["reasoning"]["provider"] = "other"

    with pytest.raises(ConfigError, match="reasoning"):
        load_settings(write_profile(change), ENVIRON)


def test_provider_kind_without_an_adapter_is_rejected(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["providers"]["gemini"]["kind"] = "vertex"

    with pytest.raises(ConfigError, match=r"llm\.providers\.gemini"):
        load_settings(write_profile(change), ENVIRON)


def test_at_least_one_provider_is_needed(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["providers"] = {}

    with pytest.raises(ConfigError, match=r"llm\.providers"):
        load_settings(write_profile(change), ENVIRON)


def test_two_providers_can_serve_different_aliases(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["providers"]["gemini-team"] = {
            "kind": "gemini",
            "api_key_ref": "secret://env/TEAM_GEMINI_API_KEY",
        }
        p["llm"]["models"]["fast"]["provider"] = "gemini-team"

    llm = load_settings(write_profile(change), ENVIRON).llm
    assert (llm.models.reasoning.provider, llm.models.fast.provider) == ("gemini", "gemini-team")


def test_profile_names_the_skill_pack_folder() -> None:
    assert load_settings(EXAMPLE_PROFILE, ENVIRON).skills.path == Path("skills")


def test_profile_without_a_skill_pack_is_refused(write_profile: ProfileWriter) -> None:
    with pytest.raises(ConfigError, match="skills"):
        load_settings(write_profile(lambda p: p.pop("skills")), ENVIRON)


BEDROCK = {
    "kind": "bedrock",
    "region": "ap-south-1",
    "guardrail": {"id": "gr1abc", "version": "1"},
}


def with_bedrock(provider: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["providers"]["aws"] = provider
        p["llm"]["models"]["reasoning"]["provider"] = "aws"
        p["llm"]["models"]["reasoning"]["model"] = "apac.anthropic.claude-sonnet-5-5-v1:0"

    return change


def test_bedrock_provider_names_region_and_guardrail(write_profile: ProfileWriter) -> None:
    llm = load_settings(write_profile(with_bedrock(BEDROCK)), ENVIRON).llm
    aws = llm.providers["aws"]
    assert isinstance(aws, BedrockProviderSettings)
    assert (aws.region, aws.guardrail.id, aws.guardrail.version) == ("ap-south-1", "gr1abc", "1")
    assert (aws.endpoint_url, aws.read_timeout_seconds) == (None, 120)


def test_bedrock_provider_takes_a_vpc_endpoint(write_profile: ProfileWriter) -> None:
    endpoint = "https://vpce-0a1b2c.bedrock-runtime.ap-south-1.vpce.amazonaws.com"
    provider = {**BEDROCK, "endpoint_url": endpoint}
    aws = load_settings(write_profile(with_bedrock(provider)), ENVIRON).llm.providers["aws"]
    assert isinstance(aws, BedrockProviderSettings)
    assert str(aws.endpoint_url).rstrip("/") == endpoint


def test_bedrock_provider_needs_a_guardrail(write_profile: ProfileWriter) -> None:
    provider = {k: v for k, v in BEDROCK.items() if k != "guardrail"}
    with pytest.raises(ConfigError, match="guardrail"):
        load_settings(write_profile(with_bedrock(provider)), ENVIRON)


@pytest.mark.parametrize("version", ["0", "v1", "", "draft"])
def test_guardrail_version_is_draft_or_a_number(write_profile: ProfileWriter, version: str) -> None:
    provider = {**BEDROCK, "guardrail": {"id": "gr1abc", "version": version}}
    with pytest.raises(ConfigError, match="version"):
        load_settings(write_profile(with_bedrock(provider)), ENVIRON)


@pytest.mark.parametrize("region", ["ap_south_1", "Mumbai", "ap-south"])
def test_bedrock_region_must_be_an_aws_region(write_profile: ProfileWriter, region: str) -> None:
    with pytest.raises(ConfigError, match="region"):
        load_settings(write_profile(with_bedrock({**BEDROCK, "region": region})), ENVIRON)


def test_example_profile_prices_the_chat_models() -> None:
    models = load_settings(EXAMPLE_PROFILE, ENVIRON).llm.models
    assert models.reasoning.price is not None
    assert models.reasoning.price.cache_read == Decimal("0.075")
    assert models.embed.price is None


@pytest.mark.parametrize("alias", ["reasoning", "fast"])
def test_chat_alias_needs_a_price(write_profile: ProfileWriter, alias: str) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["models"][alias].pop("price")

    with pytest.raises(ConfigError, match=rf"{alias}.*price"):
        load_settings(write_profile(change), ENVIRON)


def test_price_cannot_be_negative(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["models"]["fast"]["price"]["output"] = -1

    with pytest.raises(ConfigError, match="output"):
        load_settings(write_profile(change), ENVIRON)


def test_prompt_cache_is_allowed_on_a_bedrock_chat_route(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        with_bedrock(BEDROCK)(p)
        p["llm"]["models"]["reasoning"]["prompt_cache"] = True

    assert load_settings(write_profile(change), ENVIRON).llm.models.reasoning.prompt_cache


@pytest.mark.parametrize("alias", ["fast", "embed"])
def test_prompt_cache_elsewhere_is_refused(write_profile: ProfileWriter, alias: str) -> None:
    def change(p: dict[str, Any]) -> None:
        with_bedrock(BEDROCK)(p)
        p["llm"]["models"]["embed"]["provider"] = "aws"
        p["llm"]["models"][alias]["prompt_cache"] = True

    with pytest.raises(ConfigError, match=rf"{alias}.*prompt_cache"):
        load_settings(write_profile(change), ENVIRON)


def test_agent_call_limits_can_differ_by_agent(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["budgets"]["per_agent_type_calls_by_agent"] = {"entity_subagent": 900}

    budgets = load_settings(write_profile(change), ENVIRON).llm.budgets
    assert budgets.per_agent_type_calls_by_agent == {"entity_subagent": 900}


@pytest.mark.parametrize("by_agent", [{"Entity-Agent": 5}, {"entity_subagent": 0}])
def test_agent_call_overrides_need_agent_names_and_positive_limits(
    write_profile: ProfileWriter, by_agent: dict[str, int]
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["budgets"]["per_agent_type_calls_by_agent"] = by_agent

    with pytest.raises(ConfigError, match="per_agent_type_calls_by_agent"):
        load_settings(write_profile(change), ENVIRON)


def test_example_profile_sets_the_guards() -> None:
    guards = load_settings(EXAMPLE_PROFILE, ENVIRON).llm.guards
    assert (guards.max_input_chars, guards.allowed_url_hosts) == (200000, ())


@pytest.mark.parametrize("host", ["https://github.com", "GitHub.com", "github.com/x", "localhost"])
def test_allowed_url_hosts_are_lowercase_host_names(
    write_profile: ProfileWriter, host: str
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["guards"]["allowed_url_hosts"] = [host]

    with pytest.raises(ConfigError, match="allowed_url_hosts"):
        load_settings(write_profile(change), ENVIRON)


def test_input_limit_must_be_positive(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["guards"]["max_input_chars"] = 0

    with pytest.raises(ConfigError, match="max_input_chars"):
        load_settings(write_profile(change), ENVIRON)


def test_retry_defaults_follow_the_plan(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"].pop("retry", None)

    retry = load_settings(write_profile(change), ENVIRON).llm.retry
    assert (retry.max_retries, retry.base_seconds, retry.max_seconds) == (4, 1.0, 20.0)


def test_retry_cap_cannot_be_below_the_base(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["retry"] = {"max_retries": 4, "base_seconds": 5, "max_seconds": 1}

    with pytest.raises(ConfigError, match="max_seconds"):
        load_settings(write_profile(change), ENVIRON)


def test_agent_limits_default_to_the_plan(write_profile: ProfileWriter) -> None:
    limits = load_settings(write_profile(lambda p: p.pop("agents", None)), ENVIRON).agents
    assert (limits.max_steps, limits.max_tool_calls, limits.wall_clock_seconds) == (12, 20, 180)
    assert limits.max_output_tokens == 8192


@pytest.mark.parametrize(
    ("field", "value"),
    [("max_steps", 0), ("max_tool_calls", -1), ("wall_clock_seconds", 0), ("max_output_tokens", 0)],
)
def test_agent_limits_must_be_positive(
    write_profile: ProfileWriter, field: str, value: int
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["agents"] = {field: value}

    with pytest.raises(ConfigError, match=field):
        load_settings(write_profile(change), ENVIRON)


def test_example_profile_names_temporal_and_the_signing_key() -> None:
    settings = load_settings(EXAMPLE_PROFILE, ENVIRON)
    temporal = settings.temporal
    assert (temporal.address, temporal.namespace) == ("127.0.0.1:7233", "urmp")
    assert temporal.control_queue == "urmp-control"
    assert settings.control.caller_token_signing_key_ref == SecretRef.parse(
        "secret://env/URMP_CALLER_TOKEN_PRIVATE_KEY"
    )


def test_payload_limit_and_activity_timeouts_have_defaults(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["temporal"] = {"address": "temporal:7233", "namespace": "urmp", "control_queue": "q"}

    temporal = load_settings(write_profile(change), ENVIRON).temporal
    assert temporal.max_payload_bytes == 100_000
    assert (temporal.activity_attempt_seconds, temporal.activity_total_seconds) == (600, 3600)
    assert load_settings(write_profile(change), ENVIRON).control.postgres_pool_max_size == 10


@pytest.mark.parametrize("section", ["temporal", "control"])
def test_worker_sections_are_required(write_profile: ProfileWriter, section: str) -> None:
    with pytest.raises(ConfigError, match=section):
        load_settings(write_profile(lambda p: p.pop(section)), ENVIRON)


@pytest.mark.parametrize("address", ["127.0.0.1", "http://127.0.0.1:7233", "host:port", ""])
def test_temporal_address_is_host_and_port(write_profile: ProfileWriter, address: str) -> None:
    def change(p: dict[str, Any]) -> None:
        p["temporal"]["address"] = address

    with pytest.raises(ConfigError, match="address"):
        load_settings(write_profile(change), ENVIRON)


@pytest.mark.parametrize(
    ("field", "value"),
    [("namespace", "has space"), ("control_queue", ""), ("max_payload_bytes", 0)],
)
def test_temporal_names_and_limit_are_checked(
    write_profile: ProfileWriter, field: str, value: object
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["temporal"][field] = value

    with pytest.raises(ConfigError, match=field):
        load_settings(write_profile(change), ENVIRON)


def test_activity_total_cannot_be_below_one_attempt(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["temporal"].update(activity_attempt_seconds=600, activity_total_seconds=599)

    with pytest.raises(ConfigError, match="activity_total_seconds"):
        load_settings(write_profile(change), ENVIRON)


# A run that the agent's own wall clock allows must fit in one activity attempt.
def test_activity_attempt_must_outlast_the_agent_wall_clock(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["temporal"]["activity_attempt_seconds"] = 180
        p["agents"]["wall_clock_seconds"] = 180

    with pytest.raises(ConfigError, match="wall_clock_seconds"):
        load_settings(write_profile(change), ENVIRON)


def test_signing_key_must_be_a_secret_ref(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        # A plaintext key where a ref belongs; the loader must refuse it without echo.
        p["control"]["caller_token_signing_key_ref"] = "-----BEGIN EC PRIVATE KEY-----"  # noqa: S105

    with pytest.raises(ConfigError, match="caller_token_signing_key_ref") as raised:
        load_settings(write_profile(change), ENVIRON)
    assert "BEGIN" not in str(raised.value)


# The worker mints one agent token per activity attempt, valid for the attempt.
def test_activity_attempt_fits_a_caller_token(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["temporal"].update(activity_attempt_seconds=3601, activity_total_seconds=7200)

    with pytest.raises(ConfigError, match="activity_attempt_seconds"):
        load_settings(write_profile(change), ENVIRON)


# Doc 10, 5.3 and 15.3: until the control surface (Phase 15) holds roles, the profile lists the
# principals of each role (ADR-037).
def test_example_profile_lists_roles_and_the_reminder_interval() -> None:
    control = load_settings(EXAMPLE_PROFILE, ENVIRON).control
    assert control.roles.holds("user:contoso-approver", "approver")
    assert control.roles.holds("user:contoso-operator", "operator")
    assert control.reminder_seconds == 14400


def test_roles_default_to_nobody(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["control"].pop("roles", None)
        p["control"].pop("reminder_seconds", None)

    control = load_settings(write_profile(change), ENVIRON).control
    assert not control.roles.approver
    assert control.reminder_seconds == 14400


def test_reminders_are_at_least_a_minute_apart(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["control"]["reminder_seconds"] = 59

    with pytest.raises(ConfigError, match="reminder_seconds"):
        load_settings(write_profile(change), ENVIRON)


def test_role_principals_are_checked(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["control"]["roles"] = {"approver": ["not a principal"]}

    with pytest.raises(ConfigError, match="roles"):
        load_settings(write_profile(change), ENVIRON)


# Doc 10, 6.1: GitHub's API does not say whether an org is EMU, so the profile does.
def test_example_target_is_not_emu_and_accepts_no_constraint() -> None:
    settings = load_settings(EXAMPLE_PROFILE, ENVIRON)
    assert settings.target.emu is False
    assert settings.control.accepted_constraints == ()


def test_emu_and_accepted_constraints_default_to_none(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["target"].pop("emu", None)
        p["control"].pop("accepted_constraints", None)

    settings = load_settings(write_profile(change), ENVIRON)
    assert (settings.target.emu, settings.control.accepted_constraints) == (False, ())


def test_accepted_constraints_name_constraint_ids(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        p["control"]["accepted_constraints"] = ["Residency Mismatch"]

    with pytest.raises(ConfigError, match="accepted_constraints"):
        load_settings(write_profile(change), ENVIRON)


# A model's requests per minute come from the provider's quota page for the account (ADR-042).
@pytest.mark.parametrize("rpm", [0, -1])
def test_a_model_rpm_must_be_positive(write_profile: ProfileWriter, rpm: int) -> None:
    def change(p: dict[str, Any]) -> None:
        p["llm"]["models"]["reasoning"]["rpm"] = rpm

    with pytest.raises(ConfigError, match=r"llm\.models\.reasoning\.rpm"):
        load_settings(write_profile(change), ENVIRON)


def test_the_example_profile_paces_its_chat_models() -> None:
    models = load_settings(EXAMPLE_PROFILE, ENVIRON).llm.models
    assert models.reasoning.rpm is not None
    assert models.fast.rpm is not None


# The 6.3 target foundation (ADR-043): the baseline the org is set to, the sandbox org and the
# GEI user the checks look for.
def test_the_baseline_defaults_to_doc_10s_values() -> None:
    baseline = load_settings(EXAMPLE_PROFILE, ENVIRON).target.baseline
    assert (baseline.default_repository_permission, baseline.members_can_create_repositories) == (
        "none",
        False,
    )


def test_a_sandbox_org_outside_the_allowed_scopes_is_refused(
    write_profile: ProfileWriter,
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["target"]["sandbox_org"] = "fabrikam-sandbox"

    with pytest.raises(ConfigError, match="sandbox org"):
        load_settings(write_profile(change), ENVIRON)


@pytest.mark.parametrize("login", ["-user", "user-", "a" * 40, "user name"])
def test_a_gei_user_github_cannot_have_is_refused(write_profile: ProfileWriter, login: str) -> None:
    def change(p: dict[str, Any]) -> None:
        p["target"]["gei_user"] = login

    with pytest.raises(ConfigError, match=r"target\.gei_user"):
        load_settings(write_profile(change), ENVIRON)


def test_sandbox_org_and_gei_user_may_be_left_out() -> None:
    target = load_settings(EXAMPLE_PROFILE, ENVIRON).target
    assert (target.sandbox_org, target.gei_user) == ("contoso-sandbox", None)


def test_the_example_defines_three_custom_properties() -> None:
    properties = load_settings(EXAMPLE_PROFILE, ENVIRON).target.custom_properties
    assert [(p.name, p.value_type, p.values_from) for p in properties] == [
        ("ado_project", "single_select", "projects"),
        ("ado_source_url", "string", None),
        ("urmp_managed", "true_false", None),
    ]


def test_a_property_named_twice_is_refused(write_profile: ProfileWriter) -> None:
    def change(p: dict[str, Any]) -> None:
        first = p["target"]["custom_properties"][1]
        p["target"]["custom_properties"].append({**first, "name": first["name"].upper()})

    with pytest.raises(ConfigError, match="names a property twice"):
        load_settings(write_profile(change), ENVIRON)


@pytest.mark.parametrize(
    ("value_type", "values_from"), [("single_select", None), ("string", "projects")]
)
def test_values_from_goes_with_select_types_only(
    write_profile: ProfileWriter, value_type: str, values_from: str | None
) -> None:
    def change(p: dict[str, Any]) -> None:
        p["target"]["custom_properties"][0].update(value_type=value_type, values_from=values_from)

    with pytest.raises(ConfigError, match="values_from"):
        load_settings(write_profile(change), ENVIRON)


@pytest.mark.parametrize("name", ["ado project", "a/b", "x" * 76])
def test_a_property_name_github_refuses_is_refused(write_profile: ProfileWriter, name: str) -> None:
    def change(p: dict[str, Any]) -> None:
        p["target"]["custom_properties"][0]["name"] = name

    with pytest.raises(ConfigError, match="custom_properties"):
        load_settings(write_profile(change), ENVIRON)


# Doc 10, 10.2 (ADR-058): how many repositories a wave holds and the window the plan falls back
# to when the pipeline runs are too few to show a quiet one.
def test_the_example_profile_sets_the_plan_defaults() -> None:
    plan = load_settings(EXAMPLE_PROFILE, ENVIRON).plan
    assert (plan.max_repos_per_wave, plan.window_hours, plan.min_runs) == (20, 3, 20)
    window = plan.default_window
    assert (window.weekday, window.start, window.timezone) == ("saturday", "02:00", "Asia/Kolkata")


def test_a_window_needs_a_real_timezone(write_profile: ProfileWriter) -> None:
    def bad(p: dict[str, Any]) -> None:
        p["plan"]["default_window"]["timezone"] = "Mars/Olympus"

    with pytest.raises(ConfigError, match="timezone"):
        load_settings(write_profile(bad), ENVIRON)


def test_a_window_starts_on_a_clock_time(write_profile: ProfileWriter) -> None:
    def bad(p: dict[str, Any]) -> None:
        p["plan"]["default_window"]["start"] = "25:00"

    with pytest.raises(ConfigError, match="start"):
        load_settings(write_profile(bad), ENVIRON)
