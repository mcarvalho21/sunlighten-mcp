"""Envelope encryption for per-user Sunlighten credentials, behind a pluggable KMS.

Each record gets a fresh 256-bit data key (DEK). The record is sealed with AES-256-GCM under
the DEK, and the DEK is wrapped by a KMS key-encryption key. The associated data binds the
ciphertext to one user, so a blob copied into another user's row fails to decrypt.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class KmsError(Exception):
    pass


class Kms(Protocol):
    def wrap(self, dek: bytes, aad: bytes) -> tuple[str, bytes]:
        """Encrypt a data key. Returns (key_id, wrapped_dek)."""
        ...

    def unwrap(self, key_id: str, wrapped: bytes, aad: bytes) -> bytes:
        ...


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.b64decode(s.encode("ascii"), validate=True)


class LocalKms:
    """Dev / single-box KMS: AES-256-GCM key-encryption keys held in an env var or file.

    Supports rotation: the first key is primary for new wraps; older keys still unwrap.
    """

    def __init__(self, keys: dict[str, bytes], primary: str):
        if primary not in keys:
            raise KmsError("primary key id not in key set")
        for kid, k in keys.items():
            if len(k) != 32:
                raise KmsError(f"local master key {kid!r} must be 32 bytes")
        self._keys, self.primary = dict(keys), primary

    @classmethod
    def from_spec(cls, spec: str) -> "LocalKms":
        """spec: 'kid1:BASE64,kid2:BASE64' (first = primary)."""
        keys, order = {}, []
        for part in [p.strip() for p in (spec or "").split(",") if p.strip()]:
            kid, _, b64 = part.partition(":")
            if not kid or not b64:
                raise KmsError("SH_LOCAL_MASTER_KEYS must look like 'kid:base64key[,kid2:base64key]'")
            try:
                keys[kid] = _b64d(b64)
            except ValueError:
                raise KmsError(f"local master key {kid!r} is not valid base64") from None
            order.append(kid)
        if not keys:
            raise KmsError("SH_LOCAL_MASTER_KEYS is empty; run `sunlighten-admin gen-master-key`")
        return cls(keys, order[0])

    def wrap(self, dek: bytes, aad: bytes) -> tuple[str, bytes]:
        nonce = os.urandom(12)
        return self.primary, nonce + AESGCM(self._keys[self.primary]).encrypt(nonce, dek, aad)

    def unwrap(self, key_id: str, wrapped: bytes, aad: bytes) -> bytes:
        key = self._keys.get(key_id)
        if key is None:
            raise KmsError(f"unknown key id {key_id!r}")
        try:
            return AESGCM(key).decrypt(wrapped[:12], wrapped[12:], aad)
        except Exception:
            raise KmsError("data key unwrap failed") from None


class GcpKms:
    """Google Cloud KMS adapter (symmetric key). Requires `pip install google-cloud-kms`.

    Not exercised against real GCP in this repo; unit-tested with a fake client only.
    """

    def __init__(self, key_name: str, client=None):
        if client is None:
            from google.cloud import kms  # type: ignore
            client = kms.KeyManagementServiceClient()
        self.key_name, self._c = key_name, client

    def wrap(self, dek: bytes, aad: bytes) -> tuple[str, bytes]:
        r = self._c.encrypt(request={"name": self.key_name, "plaintext": dek, "additional_authenticated_data": aad})
        return self.key_name, bytes(r.ciphertext)

    def unwrap(self, key_id: str, wrapped: bytes, aad: bytes) -> bytes:
        r = self._c.decrypt(request={"name": key_id, "ciphertext": wrapped, "additional_authenticated_data": aad})
        return bytes(r.plaintext)


class AwsKms:
    """AWS KMS adapter. Requires `pip install boto3`. Unit-tested with a fake client only."""

    def __init__(self, key_id: str, client=None):
        if client is None:
            import boto3  # type: ignore
            client = boto3.client("kms")
        self.key_id, self._c = key_id, client

    def wrap(self, dek: bytes, aad: bytes) -> tuple[str, bytes]:
        r = self._c.encrypt(KeyId=self.key_id, Plaintext=dek, EncryptionContext={"aad": _b64e(aad)})
        return r.get("KeyId") or self.key_id, r["CiphertextBlob"]

    def unwrap(self, key_id: str, wrapped: bytes, aad: bytes) -> bytes:
        r = self._c.decrypt(KeyId=key_id, CiphertextBlob=wrapped, EncryptionContext={"aad": _b64e(aad)})
        return r["Plaintext"]


def build_kms(settings) -> Kms:
    if settings.kms == "local":
        return LocalKms.from_spec(settings.local_master_keys)
    if settings.kms == "gcp":
        if not settings.gcp_kms_key:
            raise KmsError("SH_GCP_KMS_KEY is required when SH_KMS=gcp")
        return GcpKms(settings.gcp_kms_key)
    if settings.kms == "aws":
        if not settings.aws_kms_key_id:
            raise KmsError("SH_AWS_KMS_KEY_ID is required when SH_KMS=aws")
        return AwsKms(settings.aws_kms_key_id)
    raise KmsError(f"unknown SH_KMS {settings.kms!r} (local|gcp|aws)")


def seal(kms: Kms, plaintext: dict, aad: bytes) -> str:
    dek = os.urandom(32)
    nonce = os.urandom(12)
    ct = AESGCM(dek).encrypt(nonce, json.dumps(plaintext, separators=(",", ":")).encode(), aad)
    kid, wdek = kms.wrap(dek, aad)
    return json.dumps({"v": 1, "alg": "A256GCM", "kid": kid, "wdek": _b64e(wdek), "n": _b64e(nonce), "ct": _b64e(ct)})


def open_sealed(kms: Kms, blob: str, aad: bytes) -> dict:
    try:
        env = json.loads(blob)
        if env.get("v") != 1:
            raise KmsError("unsupported envelope version")
        dek = kms.unwrap(env["kid"], _b64d(env["wdek"]), aad)
        pt = AESGCM(dek).decrypt(_b64d(env["n"]), _b64d(env["ct"]), aad)
        return json.loads(pt)
    except KmsError:
        raise
    except Exception:
        raise KmsError("credential decrypt failed") from None


def link_aad(user_id: str) -> bytes:
    return f"sunlighten-hosted:link:v1:{user_id}".encode()


def generate_local_key() -> str:
    return _b64e(os.urandom(32))
