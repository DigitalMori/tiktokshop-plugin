#!/usr/bin/env python3
"""Build the signed plugin zip for ZenShop (same signature scheme as `manage.py plugins sign`).

The signature is Ed25519 over "<plugin_id>:<sha256 manifest of the plugin files>" and is stored in
<plugin_id>/signature.sig. The private key comes from the PLUGIN_SIGNING_KEY environment variable (PEM
text, as in a GitHub secret) or from --key (PEM file).

    python tools/build_zip.py --key ~/.zenshop-keys/plugin_signing_key.pem
"""

import argparse
import hashlib
import os
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

PLUGIN_ID = "tiktok_shop"
ROOT = Path(__file__).resolve().parent.parent


def manifest_digest(directory: Path) -> str:
    """Must stay identical to PluginSignatureVerifier.compute_plugin_manifest_digest in ZenShop."""
    entries = []
    for p in sorted(directory.rglob("*")):
        if p.is_file() and p.name not in ("signature.json", "signature.sig") and "__pycache__" not in p.parts:
            entries.append(f"{p.relative_to(directory).as_posix()}:{hashlib.sha256(p.read_bytes()).hexdigest()}")
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def normalize_pem(text: str) -> bytes:
    """Rebuild a well-formed PEM from text pasted with lost newlines, literal "\\n" or missing header lines."""
    body = text.replace("\\n", "\n")
    body = re.sub(r"-----(BEGIN|END)[A-Z ]*-----", "", body)
    body = re.sub(r"\s+", "", body)
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return ("-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n").encode()


def load_key(key_path: str | None) -> ed25519.Ed25519PrivateKey:
    raw = Path(key_path).read_text() if key_path else os.environ.get("PLUGIN_SIGNING_KEY", "")
    if not raw.strip():
        sys.exit("Private key missing: set PLUGIN_SIGNING_KEY or pass --key.")
    try:
        key = serialization.load_pem_private_key(normalize_pem(raw), password=None)
    except ValueError:
        sys.exit("PLUGIN_SIGNING_KEY is not a valid PEM private key: paste the whole content of plugin_signing_key.pem.")
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        sys.exit("The private key must be an Ed25519 key (manage.py plugins keygen).")
    return key


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--key", help="Ed25519 private key PEM file (default: PLUGIN_SIGNING_KEY env var)")
    parser.add_argument("--out", default=str(ROOT / "dist" / f"{PLUGIN_ID}.zip"))
    args = parser.parse_args()

    key = load_key(args.key)
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / PLUGIN_ID
        shutil.copytree(ROOT / PLUGIN_ID, staged, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        signature = key.sign(f"{PLUGIN_ID}:{manifest_digest(staged)}".encode("utf-8")).hex()
        (staged / "signature.sig").write_text(signature, encoding="utf-8")

        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(staged.rglob("*")):
                if p.is_file():
                    zf.write(p, f"{PLUGIN_ID}/{p.relative_to(staged).as_posix()}")
    print(f"Created {out}")


if __name__ == "__main__":
    main()
