import asyncio
import base64
import json
from datetime import datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from gateway_fakes import NOW
from pydantic import SecretStr
from urmp_contracts.errors import (
    ConfigError,
    CredentialNotPermittedError,
    CredentialRejectedError,
    CredentialUnavailableError,
    SecretNotFoundError,
)
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.settings import SourceSettings, TargetSettings
from urmp_gateway.pipeline.creds import (
    Credential,
    CredentialBroker,
    CredentialPurpose,
    GitHubAppSource,
    PatSource,
    broker_from_settings,
)
from urmp_secrets.env import EnvSecretBackend

pytestmark = pytest.mark.unit

PAT = "ado-pat-value-123"
GEI_PAT = "ghp_gei-value-456"
ISSUED_ACCESS = "ghs_installation-value-789"
SANDBOX_ACCESS = "ghs_sandbox-installation-value-321"
SANDBOX_INSTALLATION = 88
APP_ID = "424242"
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = RSA_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode("ascii")
ENVIRON = {
    "URMP_ADO_PAT": PAT,
    "URMP_GH_GEI_PAT": GEI_PAT,
    "URMP_GH_APP_ID": APP_ID,
    "URMP_GH_APP_PRIVATE_KEY": PEM,
}
BACKENDS = {"env": EnvSecretBackend(ENVIRON)}


# Chained exceptions would carry the key, the app JWT or the token into tracebacks.
def assert_unchained(error: BaseException) -> None:
    assert error.__cause__ is None
    assert error.__suppress_context__ is True


def ref(name: str) -> SecretRef:
    return SecretRef("env", name)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class CountingSource:
    def __init__(self, life: timedelta = timedelta(minutes=10), delay: float = 0) -> None:
        self.calls = 0
        self.life = life
        self.delay = delay

    async def fetch(self, now: datetime) -> Credential:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return Credential(
            CredentialPurpose.ADO_API, "basic", SecretStr(f"v{self.calls}"), now + self.life
        )


class TestCredential:
    def test_basic_scheme_sends_the_pat_with_an_empty_user(self) -> None:
        cred = Credential(CredentialPurpose.ADO_API, "basic", SecretStr(PAT), NOW)
        expected = "Basic " + base64.b64encode(f":{PAT}".encode()).decode()
        assert cred.authorization().get_secret_value() == expected

    def test_bearer_scheme_sends_the_token(self) -> None:
        cred = Credential(CredentialPurpose.GITHUB_API, "bearer", SecretStr("t"), NOW)
        assert cred.authorization().get_secret_value() == "Bearer t"

    def test_repr_and_str_hide_the_secret(self) -> None:
        cred = Credential(CredentialPurpose.ADO_API, "basic", SecretStr(PAT), NOW)
        assert PAT not in repr(cred)
        assert PAT not in str(cred)
        assert PAT not in repr(cred.authorization())


class TestPatSource:
    async def test_resolves_the_secret_ref(self) -> None:
        source = PatSource(CredentialPurpose.ADO_API, ref("URMP_ADO_PAT"), "basic", BACKENDS)
        cred = await source.fetch(NOW)
        assert cred.secret.get_secret_value() == PAT
        assert cred.scheme == "basic"
        assert cred.expires_at is None

    async def test_is_reread_after_fifteen_minutes(self) -> None:
        source = PatSource(CredentialPurpose.ADO_API, ref("URMP_ADO_PAT"), "basic", BACKENDS)
        assert (await source.fetch(NOW)).refresh_at == NOW + timedelta(minutes=15)

    async def test_missing_secret_raises_the_backend_error(self) -> None:
        source = PatSource(CredentialPurpose.ADO_API, ref("URMP_MISSING"), "basic", BACKENDS)
        with pytest.raises(SecretNotFoundError):
            await source.fetch(NOW)


class TestBroker:
    def broker(self, source: CountingSource, clock: Clock | None = None) -> CredentialBroker:
        return CredentialBroker({CredentialPurpose.ADO_API: source}, clock or Clock())

    async def test_cached_credential_is_reused_until_its_refresh_time(self) -> None:
        source, clock = CountingSource(), Clock()
        broker = self.broker(source, clock)
        first = await broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs")
        clock.now = NOW + timedelta(minutes=9, seconds=59)
        assert await broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs") is first
        assert source.calls == 1

    async def test_credential_is_refetched_at_its_refresh_time(self) -> None:
        source, clock = CountingSource(), Clock()
        broker = self.broker(source, clock)
        await broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs")
        clock.now = NOW + timedelta(minutes=10)
        cred = await broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs")
        assert cred.secret.get_secret_value() == "v2"

    async def test_concurrent_requests_fetch_once(self) -> None:
        source = CountingSource(delay=0.01)
        broker = self.broker(source)
        creds = await asyncio.gather(
            *(broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs") for _ in range(10))
        )
        assert source.calls == 1
        assert len({id(c) for c in creds}) == 1

    async def test_failed_fetch_is_not_cached(self) -> None:
        environ: dict[str, str] = {}
        source = PatSource(
            CredentialPurpose.ADO_API,
            ref("URMP_LATE"),
            "basic",
            {"env": EnvSecretBackend(environ)},
        )
        broker = CredentialBroker({CredentialPurpose.ADO_API: source}, Clock())
        with pytest.raises(SecretNotFoundError):
            await broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs")
        environ["URMP_LATE"] = PAT
        cred = await broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs")
        assert cred.secret.get_secret_value() == PAT

    async def test_purpose_without_a_source_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match="no credential source"):
            await self.broker(CountingSource()).get(
                CredentialPurpose.GITHUB_API, "github.repos.get"
            )

    @pytest.mark.parametrize(
        ("purpose", "tool"),
        [
            (CredentialPurpose.GITHUB_GEI, "github.repos.get"),
            (CredentialPurpose.GITHUB_GEI, "bulk.git.mirror"),
            (CredentialPurpose.GITHUB_GEI, "ado.git.list_refs"),
            (CredentialPurpose.ADO_API, "github.repos.get"),
            (CredentialPurpose.GITHUB_API, "ado.git.list_refs"),
        ],
    )
    async def test_tool_outside_the_purpose_is_refused(
        self, purpose: CredentialPurpose, tool: str
    ) -> None:
        source = CountingSource()
        broker = CredentialBroker(dict.fromkeys(CredentialPurpose, source), Clock())
        with pytest.raises(CredentialNotPermittedError, match=tool):
            await broker.get(purpose, tool)
        assert source.calls == 0

    @pytest.mark.parametrize(
        ("purpose", "tool"),
        [
            (CredentialPurpose.GITHUB_GEI, "bulk.gei.start_migration"),
            (CredentialPurpose.ADO_API, "bulk.gei.start_migration"),
            (CredentialPurpose.GITHUB_API, "bulk.git.mirror"),
            (CredentialPurpose.ADO_API, "ado.git.list_refs"),
            (CredentialPurpose.GITHUB_API, "github.repos.get"),
        ],
    )
    async def test_tool_inside_the_purpose_gets_the_credential(
        self, purpose: CredentialPurpose, tool: str
    ) -> None:
        broker = CredentialBroker(dict.fromkeys(CredentialPurpose, CountingSource()), Clock())
        assert await broker.get(purpose, tool)


class GitHub:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.installation_status = 200
        self.token_status = 200
        self.token_headers: dict[str, str] = {}
        self.expires_at = NOW + timedelta(hours=1)
        self.installation_id = 77

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/orgs/contoso-target/installation":
            return httpx.Response(
                self.installation_status, json={"id": self.installation_id, "app_id": 1}
            )
        if request.url.path == "/orgs/contoso-sandbox/installation":
            return httpx.Response(200, json={"id": SANDBOX_INSTALLATION, "app_id": 1})
        if request.url.path == f"/app/installations/{SANDBOX_INSTALLATION}/access_tokens":
            expires = self.expires_at.isoformat().replace("+00:00", "Z")
            return httpx.Response(200, json={"token": SANDBOX_ACCESS, "expires_at": expires})
        if request.url.path == f"/app/installations/{self.installation_id}/access_tokens":
            body = {
                "token": ISSUED_ACCESS,
                "expires_at": self.expires_at.isoformat().replace("+00:00", "Z"),
                "permissions": {"administration": "write"},
            }
            return httpx.Response(self.token_status, json=body, headers=self.token_headers)
        return httpx.Response(404, json={"message": "Not Found"})

    def source(self, key_ref: str = "URMP_GH_APP_PRIVATE_KEY") -> GitHubAppSource:
        return GitHubAppSource(
            org="contoso-target",
            app_id_ref=ref("URMP_GH_APP_ID"),
            private_key_ref=ref(key_ref),
            backends=BACKENDS,
            http=httpx.AsyncClient(transport=httpx.MockTransport(self.handler)),
        )


class TestGitHubAppSource:
    async def test_returns_the_installation_token_as_bearer(self) -> None:
        cred = await GitHub().source().fetch(NOW)
        assert cred.purpose is CredentialPurpose.GITHUB_API
        assert cred.authorization().get_secret_value() == f"Bearer {ISSUED_ACCESS}"

    async def test_refreshes_ten_minutes_before_expiry(self) -> None:
        cred = await GitHub().source().fetch(NOW)
        assert cred.expires_at == NOW + timedelta(hours=1)
        assert cred.refresh_at == NOW + timedelta(minutes=50)

    async def test_app_jwt_is_signed_by_the_app_key_and_short_lived(self) -> None:
        gh = GitHub()
        await gh.source().fetch(NOW)
        auth = gh.requests[0].headers["Authorization"]
        assert auth.startswith("Bearer ")
        claims = jwt.decode(
            auth.removeprefix("Bearer "),
            RSA_KEY.public_key(),
            algorithms=["RS256"],
            options={"verify_exp": False, "verify_iat": False},
        )
        assert claims["iss"] == APP_ID
        assert claims["iat"] == int((NOW - timedelta(seconds=60)).timestamp())
        assert claims["exp"] - claims["iat"] <= 600

    async def test_installation_is_looked_up_for_the_target_org_once(self) -> None:
        gh = GitHub()
        source = gh.source()
        await source.fetch(NOW)
        await source.fetch(NOW)
        paths = [r.url.path for r in gh.requests]
        assert paths == [
            "/orgs/contoso-target/installation",
            "/app/installations/77/access_tokens",
            "/app/installations/77/access_tokens",
        ]
        assert [r.method for r in gh.requests] == ["GET", "POST", "POST"]

    async def test_reinstalled_app_is_found_again_after_a_rejected_token(self) -> None:
        gh = GitHub()
        source = gh.source()
        await source.fetch(NOW)
        gh.installation_id = 78
        with pytest.raises(CredentialRejectedError):
            await source.fetch(NOW)
        await source.fetch(NOW)
        assert gh.requests[-1].url.path == "/app/installations/78/access_tokens"

    async def test_app_not_installed_on_the_org_is_rejected(self) -> None:
        gh = GitHub()
        gh.installation_status = 404
        with pytest.raises(CredentialRejectedError, match="404"):
            await gh.source().fetch(NOW)

    @pytest.mark.parametrize("status", [401, 403])
    async def test_refused_app_is_rejected(self, status: int) -> None:
        gh = GitHub()
        gh.token_status = status
        with pytest.raises(CredentialRejectedError, match=str(status)):
            await gh.source().fetch(NOW)

    @pytest.mark.parametrize(
        ("status", "headers"),
        [(500, {}), (502, {}), (429, {}), (403, {"x-ratelimit-remaining": "0"})],
    )
    async def test_server_errors_and_rate_limits_are_retryable(
        self, status: int, headers: dict[str, str]
    ) -> None:
        gh = GitHub()
        gh.token_status, gh.token_headers = status, headers
        with pytest.raises(CredentialUnavailableError) as raised:
            await gh.source().fetch(NOW)
        assert raised.value.retryable is True

    async def test_unreachable_github_is_retryable(self) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        source = GitHubAppSource(
            org="contoso-target",
            app_id_ref=ref("URMP_GH_APP_ID"),
            private_key_ref=ref("URMP_GH_APP_PRIVATE_KEY"),
            backends=BACKENDS,
            http=httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
        )
        with pytest.raises(CredentialUnavailableError, match="unreachable") as raised:
            await source.fetch(NOW)
        assert_unchained(raised.value)

    async def test_already_expired_token_is_refused(self) -> None:
        gh = GitHub()
        gh.expires_at = NOW
        with pytest.raises(CredentialUnavailableError, match="expired"):
            await gh.source().fetch(NOW)

    async def test_malformed_token_response_is_refused(self) -> None:
        def bad(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/installation"):
                return httpx.Response(200, json={"id": 77})
            return httpx.Response(200, json={"token": ""})

        source = GitHubAppSource(
            org="contoso-target",
            app_id_ref=ref("URMP_GH_APP_ID"),
            private_key_ref=ref("URMP_GH_APP_PRIVATE_KEY"),
            backends=BACKENDS,
            http=httpx.AsyncClient(transport=httpx.MockTransport(bad)),
        )
        with pytest.raises(CredentialUnavailableError, match="unexpected") as raised:
            await source.fetch(NOW)
        assert_unchained(raised.value)

    async def test_invalid_private_key_is_rejected_without_echoing_it(self) -> None:
        environ = {**ENVIRON, "URMP_BAD_KEY": "not-a-pem-secret-material"}
        source = GitHubAppSource(
            org="contoso-target",
            app_id_ref=ref("URMP_GH_APP_ID"),
            private_key_ref=ref("URMP_BAD_KEY"),
            backends={"env": EnvSecretBackend(environ)},
            http=httpx.AsyncClient(transport=httpx.MockTransport(GitHub().handler)),
        )
        with pytest.raises(CredentialRejectedError, match="private key") as raised:
            await source.fetch(NOW)
        assert "secret-material" not in str(raised.value)
        assert_unchained(raised.value)

    async def test_errors_never_carry_the_token(self) -> None:
        gh = GitHub()
        gh.expires_at = NOW - timedelta(seconds=1)
        with pytest.raises(CredentialUnavailableError) as raised:
            await gh.source().fetch(NOW)
        assert ISSUED_ACCESS not in str(raised.value)
        assert ISSUED_ACCESS not in json.dumps(raised.value.args)


class TestBrokerFromSettings:
    async def test_wires_each_purpose_to_its_configured_secret(self) -> None:
        source = SourceSettings.model_validate(
            {
                "provider": "azure-devops",
                "org_url": "https://dev.azure.com/contoso-source",
                "credential_ref": "secret://env/URMP_ADO_PAT",
            }
        )
        target = TargetSettings.model_validate(
            {
                "provider": "github",
                "org": "contoso-target",
                "app_credential_ref": "secret://env/URMP_GH_APP_PRIVATE_KEY",
                "app_id_ref": "secret://env/URMP_GH_APP_ID",
                "gei_pat_ref": "secret://env/URMP_GH_GEI_PAT",
            }
        )
        gh = GitHub()
        http = httpx.AsyncClient(transport=httpx.MockTransport(gh.handler))
        broker = broker_from_settings(source, target, BACKENDS, http, Clock())
        ado = await broker.get(CredentialPurpose.ADO_API, "ado.git.list_refs")
        gei = await broker.get(CredentialPurpose.GITHUB_GEI, "bulk.gei.start_migration")
        app = await broker.get(CredentialPurpose.GITHUB_API, "github.repos.get")
        assert ado.authorization().get_secret_value().startswith("Basic ")
        assert gei.secret.get_secret_value() == GEI_PAT
        assert gei.scheme == "bearer"
        assert app.secret.get_secret_value() == ISSUED_ACCESS


# The rule sandbox's installation (ADR-065): its own token, for sandbox and ruleset tools only.
class TestSandboxCredential:
    def target(self, **changes: str) -> TargetSettings:
        return TargetSettings.model_validate({
            "provider": "github", "org": "contoso-target",
            "app_credential_ref": "secret://env/URMP_GH_APP_PRIVATE_KEY",
            "app_id_ref": "secret://env/URMP_GH_APP_ID",
            "gei_pat_ref": "secret://env/URMP_GH_GEI_PAT", **changes,
        })  # fmt: skip

    def source(self) -> SourceSettings:
        return SourceSettings.model_validate({
            "provider": "azure-devops", "org_url": "https://dev.azure.com/contoso-source",
            "credential_ref": "secret://env/URMP_ADO_PAT",
        })  # fmt: skip

    async def test_the_sandbox_org_has_its_own_installation_token(self) -> None:
        gh = GitHub()
        http = httpx.AsyncClient(transport=httpx.MockTransport(gh.handler))
        broker = broker_from_settings(
            self.source(), self.target(sandbox_org="contoso-sandbox"), BACKENDS, http, Clock()
        )
        sandbox = await broker.get(CredentialPurpose.GITHUB_SANDBOX, "github.sandbox.put_file")
        target = await broker.get(CredentialPurpose.GITHUB_API, "github.repos.get")
        assert sandbox.secret.get_secret_value() == SANDBOX_ACCESS
        assert target.secret.get_secret_value() == ISSUED_ACCESS
        ruleset = await broker.get(CredentialPurpose.GITHUB_SANDBOX, "github.rulesets.put")
        assert ruleset.secret.get_secret_value() == SANDBOX_ACCESS

    @pytest.mark.parametrize("tool", ["github.repos.delete", "github.teams.put", "bulk.git.mirror"])
    async def test_other_tools_may_not_hold_the_sandbox_token(self, tool: str) -> None:
        gh = GitHub()
        http = httpx.AsyncClient(transport=httpx.MockTransport(gh.handler))
        broker = broker_from_settings(
            self.source(), self.target(sandbox_org="contoso-sandbox"), BACKENDS, http, Clock()
        )
        with pytest.raises(CredentialNotPermittedError):
            await broker.get(CredentialPurpose.GITHUB_SANDBOX, tool)

    async def test_without_a_sandbox_org_there_is_no_sandbox_credential(self) -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(GitHub().handler))
        broker = broker_from_settings(self.source(), self.target(), BACKENDS, http, Clock())
        with pytest.raises(ConfigError, match=r"github\.sandbox"):
            await broker.get(CredentialPurpose.GITHUB_SANDBOX, "github.sandbox.put_file")
