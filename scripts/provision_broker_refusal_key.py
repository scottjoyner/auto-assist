#!/usr/bin/env python3
"""Create one private Ed25519 key for an owner-mediated broker refusal signer."""
import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-file", required=True)
    args = parser.parse_args()
    path = Path(args.key_file)
    if not path.is_absolute() or path.is_symlink():
        parser.error("key file path must be absolute and not a symlink")
    parent = path.parent
    st = parent.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()
            or st.st_mode & 0o077 or parent.resolve(strict=True) != parent):
        parser.error("key parent must be private and owner-controlled")
    private = Ed25519PrivateKey.generate()
    raw = private.private_bytes(serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw, serialization.NoEncryption())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        parser.error("refusing to overwrite existing broker refusal key")
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    print(json.dumps({
        "private_key_path": str(path),
        "public_key_hex": public.hex(),
        "public_key_sha256": hashlib.sha256(public).hexdigest(),
        "private_key_mode": "0600",
    }, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
