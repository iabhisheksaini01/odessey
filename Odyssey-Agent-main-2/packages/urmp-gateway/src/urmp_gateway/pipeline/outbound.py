import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from urmp_contracts.envelopes import ToolErrorCode

from urmp_gateway.errors import GatewayError

Resolve = Callable[[str], Awaitable[list[str]]]


async def resolve_host(host: str) -> list[str]:
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return sorted({str(info[4][0]) for info in found})


def _refused(host: str, why: str) -> GatewayError:
    return GatewayError(ToolErrorCode.PRECONDITION_FAILED, f"receiver {host}: {why}")


# A URL the platform makes a provider call, such as a webhook receiver (ADR-076): https, and
# every address its host resolves to public. Loopback, private, link-local (cloud metadata),
# reserved and multicast addresses are refused. Messages name the host only: a URL's path or
# query can carry a token.
async def check_receiver(url: str, resolve: Resolve | None = None) -> None:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or not host:
        raise _refused(host or "(none)", "only https receivers with a host are allowed")
    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        addresses = await (resolve or resolve_host)(host)
    if not addresses:
        raise _refused(host, "the host does not resolve")
    for address in addresses:
        if not ipaddress.ip_address(address).is_global:
            raise _refused(host, "the host resolves to a private or reserved address")
