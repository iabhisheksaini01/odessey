import pytest
from urmp_contracts.envelopes import ToolErrorCode
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.outbound import check_receiver

pytestmark = pytest.mark.unit

# A URL the platform makes GitHub call (a webhook receiver; ADR-076) must be https and resolve
# only to public addresses: never loopback, private, link-local (cloud metadata) or reserved.


def resolver(*addresses: str):  # type: ignore[no-untyped-def]
    async def resolve(host: str) -> list[str]:
        return list(addresses)

    return resolve


async def test_a_public_https_receiver_is_allowed() -> None:
    await check_receiver("https://hooks.example.invalid/in", resolver("93.184.216.34"))


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.5", "192.168.1.9", "169.254.169.254", "::1", "fd00::1"]
)
async def test_a_receiver_resolving_to_a_private_address_is_refused(address: str) -> None:
    with pytest.raises(GatewayError) as caught:
        await check_receiver("https://hooks.example.invalid/in", resolver(address))
    assert caught.value.code is ToolErrorCode.PRECONDITION_FAILED
    assert "/in" not in caught.value.message


async def test_one_private_address_among_public_ones_is_refused() -> None:
    with pytest.raises(GatewayError):
        await check_receiver(
            "https://hooks.example.invalid/x", resolver("93.184.216.34", "10.1.1.1")
        )


@pytest.mark.parametrize("url", ["http://hooks.example.invalid/in", "ftp://h/x", "https:///x"])
async def test_a_receiver_that_is_not_https_with_a_host_is_refused(url: str) -> None:
    with pytest.raises(GatewayError):
        await check_receiver(url, resolver("93.184.216.34"))


async def test_an_ip_literal_receiver_is_checked_too() -> None:
    with pytest.raises(GatewayError):
        await check_receiver("https://169.254.169.254/latest", resolver())


async def test_a_host_that_does_not_resolve_is_refused() -> None:
    with pytest.raises(GatewayError):
        await check_receiver("https://hooks.example.invalid/in", resolver())
