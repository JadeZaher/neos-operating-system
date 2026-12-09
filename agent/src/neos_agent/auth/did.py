"""W3C did:key utilities for Ed25519 and P-256 (ES256) identity verification.

Implements the did:key method (https://w3c-ccg.github.io/did-method-key/)
using Ed25519 (multicodec 0xed01, did:key:z6Mk...) and compressed SEC1 P-256
(multicodec 0x1200, varint 0x80 0x24, did:key:zDn...) keypairs. No blockchain
or external resolver needed — the public key is encoded directly in the DID.
"""

from __future__ import annotations

import base64
import hashlib
import json

import base58
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

# Unsigned varint multicodec prefixes
_ED25519_MULTICODEC = b"\xed\x01"  # 0xed (ed25519-pub)
_P256_MULTICODEC = b"\x80\x24"     # 0x1200 (p256-pub)

# NIST P-256 (secp256r1) curve order n and half-order floor(n / 2) for low-S canonicalization
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P256_HALF_ORDER = P256_ORDER // 2


def decode_did_key(did: str) -> tuple[str, bytes]:
    """Decode a did:key string into (algorithm, raw_public_bytes).

    Returns:
        ("ed25519", 32-byte raw pubkey) for 0xed01 / did:key:z6Mk..., or
        ("p256", 33-byte compressed SEC1 pubkey) for 0x1200 / did:key:zDn...

    Raises:
        ValueError: If the DID format is invalid or uses an unsupported key type.
    """
    if not did or not did.startswith("did:key:z"):
        raise ValueError("Only did:key with base58btc (z-prefix) supported")

    multicodec_bytes = base58.b58decode(did[9:])

    if multicodec_bytes[:2] == _ED25519_MULTICODEC:
        pub_bytes = multicodec_bytes[2:]
        if len(pub_bytes) != 32:
            raise ValueError(f"Expected 32-byte public key, got {len(pub_bytes)}")
        return "ed25519", pub_bytes

    if multicodec_bytes[:2] == _P256_MULTICODEC:
        pub_bytes = multicodec_bytes[2:]
        if len(pub_bytes) != 33 or pub_bytes[0] not in (0x02, 0x03):
            raise ValueError(f"Expected 33-byte compressed P-256 SEC1 public key, got {len(pub_bytes)} bytes")
        # Validate point lies on SECP256R1
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub_bytes)
        return "p256", pub_bytes

    raise ValueError("Unsupported did:key multicodec (only Ed25519 0xed01 and P-256 0x1200 supported)")


def did_key_algorithm(did: str) -> str:
    """Return the key algorithm ('ed25519' or 'p256') for a did:key string."""
    alg, _ = decode_did_key(did)
    return alg


def did_key_to_public_bytes(did: str) -> bytes:
    """Extract raw public key bytes from a did:key string.

    Args:
        did: A W3C DID in did:key:z... format (Ed25519 or compressed P-256).

    Returns:
        32 bytes for Ed25519 or 33-byte compressed SEC1 point for P-256.

    Raises:
        ValueError: If the DID format is invalid or uses an unsupported key type.
    """
    _, pub_bytes = decode_did_key(did)
    return pub_bytes


def public_bytes_to_did_key(pub_bytes: bytes, *, key_type: str = "ed25519") -> str:
    """Construct a did:key string from raw Ed25519 (32B) or compressed P-256 (33B) public key bytes."""
    alg = key_type.strip().lower()
    if alg == "ed25519":
        if len(pub_bytes) != 32:
            raise ValueError(f"Expected 32-byte public key, got {len(pub_bytes)}")
        multicodec = _ED25519_MULTICODEC + pub_bytes
    elif alg in ("p256", "p-256", "es256"):
        if len(pub_bytes) != 33 or pub_bytes[0] not in (0x02, 0x03):
            raise ValueError(f"Expected 33-byte compressed P-256 SEC1 public key, got {len(pub_bytes)} bytes")
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub_bytes)
        multicodec = _P256_MULTICODEC + pub_bytes
    else:
        raise ValueError(f"Unsupported key_type: {key_type}")

    return "did:key:z" + base58.b58encode(multicodec).decode("ascii")


def p256_public_bytes_to_did_key(compressed_pub_bytes: bytes) -> str:
    """Construct a did:key:zDn... string from a 33-byte compressed SEC1 P-256 public key."""
    return public_bytes_to_did_key(compressed_pub_bytes, key_type="p256")


def did_key_jwk_thumbprint(did: str) -> str:
    """Compute the RFC 7638 SHA-256 JWK thumbprint (base64url, unpadded) for an Ed25519 or P-256 did:key."""
    alg, pub_bytes = decode_did_key(did)
    if alg == "p256":
        pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub_bytes)
        nums = pub_key.public_numbers()
        x = base64.urlsafe_b64encode(nums.x.to_bytes(32, "big")).rstrip(b"=").decode("ascii")
        y = base64.urlsafe_b64encode(nums.y.to_bytes(32, "big")).rstrip(b"=").decode("ascii")
        canonical = json.dumps({"crv": "P-256", "kty": "EC", "x": x, "y": y}, sort_keys=True, separators=(",", ":"))
    elif alg == "ed25519":
        x = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii")
        canonical = json.dumps({"crv": "Ed25519", "kty": "OKP", "x": x}, sort_keys=True, separators=(",", ":"))
    else:
        raise ValueError(f"Unsupported did:key algorithm: {alg}")
    digest = hashlib.sha256(canonical.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def normalize_p256_low_s(signature: bytes) -> bytes:
    """Canonicalize a 64-byte IEEE P1363 (r || s) P-256 ECDSA signature to low-S (s <= n // 2).

    Prevents ECDSA signature malleability by mapping s -> n - s whenever s > floor(n / 2).
    """
    if len(signature) != 64:
        raise ValueError(f"Expected 64-byte IEEE P1363 signature, got {len(signature)} bytes")
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    if not (1 <= r < P256_ORDER and 1 <= s < P256_ORDER):
        raise ValueError("Invalid ECDSA signature scalar range")
    if s > P256_HALF_ORDER:
        s = P256_ORDER - s
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def is_p256_low_s(signature: bytes) -> bool:
    """Return True iff `signature` is a 64-byte IEEE P1363 P-256 signature with 1 <= s <= n // 2."""
    if len(signature) != 64:
        return False
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    return 1 <= r < P256_ORDER and 1 <= s <= P256_HALF_ORDER


def verify_p256_signature(
    compressed_pub_bytes: bytes,
    message: bytes,
    signature: bytes,
    *,
    require_low_s: bool = True,
) -> bool:
    """Verify a 64-byte IEEE P1363 (r || s) ECDSA-SHA256 signature against a compressed P-256 key.

    Enforces low-S (s <= n // 2) by default to reject malleable high-S signatures.
    """
    try:
        if len(signature) != 64:
            return False
        r = int.from_bytes(signature[:32], "big")
        s = int.from_bytes(signature[32:], "big")
        if not (1 <= r < P256_ORDER and 1 <= s < P256_ORDER):
            return False
        if require_low_s and s > P256_HALF_ORDER:
            return False
        pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), compressed_pub_bytes)
        der_sig = utils.encode_dss_signature(r, s)
        pub_key.verify(der_sig, message, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError, Exception):
        return False


def verify_did_signature(did: str, challenge: str, signature_hex: str) -> bool:
    """Verify a challenge signature against a did:key identity (Ed25519 or low-S P-256).

    Args:
        did: The signer's DID (did:key:z6Mk... or did:key:zDn...).
        challenge: The original challenge string that was signed.
        signature_hex: Hex-encoded Ed25519 (64B) or IEEE P1363 low-S P-256 (64B) signature.

    Returns:
        True if the signature is valid, False otherwise.
    """
    try:
        alg, pub_bytes = decode_did_key(did)
        signature = bytes.fromhex(signature_hex)
        message = challenge.encode("utf-8")
        if alg == "ed25519":
            verify_key = VerifyKey(pub_bytes)
            verify_key.verify(message, signature)
            return True
        if alg == "p256":
            return verify_p256_signature(pub_bytes, message, signature, require_low_s=True)
        return False
    except (BadSignatureError, ValueError, Exception):
        return False
