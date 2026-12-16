import hashlib
import json


# The one serialization used for every hash: plan hash, operation ids, receipts. Changing it
# changes every id and hash ever recorded (ADR-009).
def canonical_json(value: object) -> bytes:
    try:
        text = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError):
        raise ValueError("value is not representable as strict JSON") from None
    return text.encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_digest(data: bytes) -> str:
    return f"sha256:{sha256_hex(data)}"


# An address leaves the platform only as this hash of its trimmed, lower-case form (ADR-055); a
# person's address on either side is compared by it.
def email_digest(address: str) -> str:
    return sha256_digest(address.strip().lower().encode())
