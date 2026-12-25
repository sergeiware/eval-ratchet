"""The runner's signing identity for RoundRecord chain entries (contract section 5).

The runner holds one Ed25519 key under `<records_dir>/keys/`, outside every trial mount, and
signs each entry's `record_sha256`. Every public key the store has used sits in
`keys/writers/<writer_id>.pub`; `verify` accepts a record only from one of those writers.

Every session on a host runs as one OS user and can read this key, so a signature proves the
record was not written by a trial process (which cannot reach `records_dir`), not that no other
same-user process wrote it. Promotion therefore re-runs the deciding comparison from pinned
commits (`verify --rerun`).
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from togi.errors import ChainBroken

KEYS_DIR = "keys"
KEY_FILE = "runner.key"
WRITERS_DIR = "writers"
SIGNATURE_PREFIX = "ed25519:"
_DOMAIN = b"evalratchet.round_record.v1\x00"


def keys_dir(records_dir: Path) -> Path:
    return records_dir / KEYS_DIR


def key_path(records_dir: Path) -> Path:
    return keys_dir(records_dir) / KEY_FILE


def writer_id_for(public_raw: bytes) -> str:
    return "ed25519-" + hashlib.sha256(public_raw).hexdigest()[:16]


def _public_raw(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _message(record_sha256: str) -> bytes:
    return _DOMAIN + record_sha256.encode("ascii")


@dataclass(frozen=True)
class Signer:
    writer_id: str
    _key: Ed25519PrivateKey

    def sign(self, record_sha256: str) -> str:
        raw = self._key.sign(_message(record_sha256))
        return SIGNATURE_PREFIX + base64.b64encode(raw).decode("ascii")


def _write_exclusive(path: Path, data: str, mode: int) -> bool:
    """Create path holding data atomically; False when another writer created it first."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


def load_or_create(records_dir: Path) -> Signer:
    """The store's signer, creating its key and writer entry on first use."""
    folder = keys_dir(records_dir)
    writers = folder / WRITERS_DIR
    writers.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    path = key_path(records_dir)
    if not path.is_file():
        key = Ed25519PrivateKey.generate()
        raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        public = _public_raw(key)
        pub_path = writers / f"{writer_id_for(public)}.pub"
        _write_exclusive(pub_path, public.hex() + "\n", 0o644)
        if not _write_exclusive(path, raw.hex() + "\n", 0o600):
            pub_path.unlink(missing_ok=True)  # another process created the key first
    try:
        raw = bytes.fromhex(path.read_text(encoding="ascii").strip())
        key = Ed25519PrivateKey.from_private_bytes(raw)
    except ValueError as exc:
        raise ChainBroken(f"signing key {path} does not load") from exc
    writer_id = writer_id_for(_public_raw(key))
    if not (writers / f"{writer_id}.pub").is_file():
        raise ChainBroken(f"signing key {path} has no writer entry {writer_id}")
    return Signer(writer_id=writer_id, _key=key)


def known_writers(records_dir: Path) -> dict[str, Ed25519PublicKey]:
    """Every writer this store has used, by writer id; an entry whose name lies is skipped."""
    found: dict[str, Ed25519PublicKey] = {}
    folder = keys_dir(records_dir) / WRITERS_DIR
    for pub in sorted(folder.glob("*.pub")) if folder.is_dir() else []:
        try:
            raw = bytes.fromhex(pub.read_text(encoding="ascii").strip())
            key = Ed25519PublicKey.from_public_bytes(raw)
        except ValueError:
            continue
        if writer_id_for(raw) == pub.stem:
            found[pub.stem] = key
    return found


def signature_valid(key: Ed25519PublicKey, record_sha256: str, signature: str) -> bool:
    if not signature.startswith(SIGNATURE_PREFIX):
        return False
    try:
        raw = base64.b64decode(signature[len(SIGNATURE_PREFIX) :], validate=True)
        key.verify(raw, _message(record_sha256))
    except (ValueError, InvalidSignature):
        return False
    return True
