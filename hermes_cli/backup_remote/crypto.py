"""Archive encryption for backends without a native encrypted store (HF, Drive).

One master password, one format. The key is derived from the password with
PBKDF2-HMAC-SHA256 (600,000 iterations) and a fresh 16-byte salt per file;
the file is ``MAGIC + salt + chunks``, each chunk an 8 MiB Fernet token with
its own random IV, prefixed by its 4-byte big-endian length, so files of any
size encrypt and decrypt in bounded memory. A wrong password or any tampered
byte raises :class:`BackupRemoteError`, never a bare crypto exception.
"""

from __future__ import annotations

import hashlib
import os
import struct
from base64 import urlsafe_b64encode
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from hermes_cli.backup_remote.errors import BackupRemoteError

MAGIC = b"HERMESBACKUP1"
_SALT_BYTES = 16
_CHUNK_BYTES = 8 * 1024 * 1024
_PBKDF2_ITERATIONS = 600_000
_LENGTH = struct.Struct(">I")


def _derive_key(password: str, salt: bytes) -> bytes:
    raw = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS, dklen=32)
    return urlsafe_b64encode(raw)


def encrypt_archive(src: Path, dst: Path, password: str) -> None:
    """Encrypt *src* into *dst* under *password* (streaming, bounded memory)."""
    src = Path(src)
    if not src.is_file():
        raise BackupRemoteError(f"Nothing to encrypt: {src} does not exist")
    salt = os.urandom(_SALT_BYTES)
    fernet = Fernet(_derive_key(password, salt))
    try:
        with src.open("rb") as fin, Path(dst).open("wb") as fout:
            fout.write(MAGIC)
            fout.write(salt)
            while True:
                chunk = fin.read(_CHUNK_BYTES)
                if not chunk:
                    break
                token = fernet.encrypt(chunk)
                fout.write(_LENGTH.pack(len(token)))
                fout.write(token)
    except OSError as exc:
        raise BackupRemoteError(f"Could not encrypt {src}: {exc}") from exc


def decrypt_archive(src: Path, dst: Path, password: str) -> None:
    """Decrypt *src* into *dst* under *password*; wrong password is an error."""
    src = Path(src)
    if not src.is_file():
        raise BackupRemoteError(f"Nothing to decrypt: {src} does not exist")
    try:
        fin = src.open("rb")
    except OSError as exc:
        raise BackupRemoteError(f"Could not read {src}: {exc}") from exc
    try:
        header = fin.read(len(MAGIC) + _SALT_BYTES)
        if header[: len(MAGIC)] != MAGIC:
            raise BackupRemoteError(
                f"{src} is not a Hermes remote backup archive")
        fernet = Fernet(_derive_key(password, header[len(MAGIC):]))
        with Path(dst).open("wb") as fout:
            while True:
                length_bytes = fin.read(_LENGTH.size)
                if not length_bytes:
                    break
                if len(length_bytes) != _LENGTH.size:
                    raise BackupRemoteError(f"{src} is truncated or damaged")
                (length,) = _LENGTH.unpack(length_bytes)
                token = fin.read(length)
                if len(token) != length:
                    raise BackupRemoteError(f"{src} is truncated or damaged")
                try:
                    fout.write(fernet.decrypt(token))
                except InvalidToken as exc:
                    raise BackupRemoteError(
                        "Wrong master password, or the archive is damaged") from exc
    except OSError as exc:
        raise BackupRemoteError(f"Could not decrypt {src}: {exc}") from exc
    finally:
        fin.close()
