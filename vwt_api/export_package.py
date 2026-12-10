"""Local prototype for password-encrypted video packages."""

import argparse
import getpass
import os
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path
from struct import Struct
from tempfile import TemporaryDirectory
from typing import BinaryIO

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from .storage import publish_new_file

MAGIC = b"VWTPKG\x01\x00"
SERVER_MAGIC = b"VWTPKG\x02\x00"
HEADER = Struct(">8s16s4sQ")  # Version, Argon2id salt, nonce prefix, plaintext length.
CHUNK_BYTES = 1024 * 1024
TAG_BYTES = 16


class PackageError(ValueError):
    """The source or package cannot be processed."""


def _cipher(password: bytes, salt: bytes, server_key: bytes | None) -> AESGCM:
    if not password:
        raise PackageError("A nonempty package password is required.")
    if server_key is not None and len(server_key) != 32:
        raise PackageError("The server key must be 32 bytes.")
    derive = Argon2id(salt=salt, length=32, iterations=3, lanes=4, memory_cost=64 * 1024, secret=server_key)
    return AESGCM(derive.derive(password))


def _records(size: int, prefix: bytes) -> Iterator[tuple[int, bytes]]:
    for offset in range(0, size, CHUNK_BYTES):
        nonce = prefix + (offset // CHUNK_BYTES).to_bytes(8, "big")
        yield min(CHUNK_BYTES, size - offset), nonce


def pack(source: Path, output: Path, password: bytes, *, server_key: bytes | None = None) -> None:
    if not source.is_file() or source.suffix.lower() != ".mp4":
        raise PackageError("The input must be a local MP4 file.")
    if os.path.lexists(output):
        raise FileExistsError(output)
    with source.open("rb") as original:
        size = os.fstat(original.fileno()).st_size
        if not 0 < size < 2**64:
            raise PackageError("The input must contain a nonempty MP4.")
        salt, prefix = os.urandom(16), os.urandom(4)
        magic = MAGIC if server_key is None else SERVER_MAGIC
        header = HEADER.pack(magic, salt, prefix, size)
        cipher = _cipher(password, salt, server_key)
        with TemporaryDirectory(prefix=".vwt-package-", dir=output.parent) as directory:
            staged = Path(directory) / "package"
            with staged.open("wb") as package:
                package.write(header)
                for length, nonce in _records(size, prefix):
                    plaintext = original.read(length)
                    if len(plaintext) != length:
                        raise PackageError("The input size changed during packaging.")
                    package.write(cipher.encrypt(nonce, plaintext, header))
                if original.read(1):
                    raise PackageError("The input size changed during packaging.")
            publish_new_file(staged, output)


def _decrypt(source: Path, password: bytes, destination: BinaryIO | None, server_key: bytes | None) -> None:
    if not source.is_file():
        raise PackageError("The package must be a local file.")
    with source.open("rb") as package:
        decrypt_package_stream(package, password, destination, server_key=server_key)


def decrypt_package_stream(
    package: BinaryIO, password: bytes, destination: BinaryIO | None, *, server_key: bytes | None = None,
) -> None:
    """Decrypt an open package file into private staging. Publish only after this returns."""
    header = package.read(HEADER.size)
    if len(header) != HEADER.size:
        raise PackageError("Incomplete package header.")
    magic, salt, prefix, size = HEADER.unpack(header)
    expected_magic = MAGIC if server_key is None else SERVER_MAGIC
    if magic == SERVER_MAGIC and server_key is None:
        raise PackageError("This package requires server-managed access.")
    if magic != expected_magic or not size:
        raise PackageError("Unrecognized package header or version.")
    records = (size + CHUNK_BYTES - 1) // CHUNK_BYTES
    if os.fstat(package.fileno()).st_size != HEADER.size + size + records * TAG_BYTES:
        raise PackageError("Package length does not match its header.")
    cipher = _cipher(password, salt, server_key)
    for length, nonce in _records(size, prefix):
        encrypted = package.read(length + TAG_BYTES)
        if len(encrypted) != length + TAG_BYTES:
            raise PackageError("Incomplete package data.")
        try:
            plaintext = cipher.decrypt(nonce, encrypted, header)
        except InvalidTag:
            raise PackageError("Incorrect password or modified package.") from None
        if destination is not None:
            destination.write(plaintext)
    if package.read(1):
        raise PackageError("Unexpected trailing package data.")


def verify(source: Path, password: bytes, *, server_key: bytes | None = None) -> None:
    _decrypt(source, password, None, server_key)


def unpack(source: Path, output: Path, password: bytes, *, server_key: bytes | None = None) -> None:
    if os.path.lexists(output):
        raise FileExistsError(output)
    with TemporaryDirectory(prefix=".vwt-package-", dir=output.parent) as directory:
        staged = Path(directory) / "video"
        with staged.open("wb") as destination:
            _decrypt(source, password, destination, server_key)
        publish_new_file(staged, output)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("pack", "verify", "unpack"):
        child = commands.add_parser(command)
        child.add_argument("source", type=Path)
        if command != "verify":
            child.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Package password: ")
            if args.command == "pack" and password != getpass.getpass("Confirm package password: "):
                raise PackageError("Passwords do not match.")
        if args.command == "verify":
            verify(args.source, password.encode("utf-8"))
        elif args.command == "pack":
            pack(args.source, args.output, password.encode("utf-8"))
        else:
            unpack(args.source, args.output, password.encode("utf-8"))
    except (OSError, ValueError, UnsupportedAlgorithm, EOFError, getpass.GetPassWarning) as error:
        print(f"vwt-export-package: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
