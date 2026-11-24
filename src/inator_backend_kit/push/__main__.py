"""``python -m inator_backend_kit.push generate-vapid-keys``: a new key pair as
environment lines. The private key goes to the deployment's secrets, never to
the repository; the public key is for reference (the routes serve it).

``python -m inator_backend_kit.push vapid-public-key``: the public key of this
installation's provisioned key (the environment's or the key file's), the one
``GET /push/vapid-public-key`` serves. It never creates a key and never prints
the private one; without a provisioned key it says so and exits 1."""

from __future__ import annotations

import argparse
import os
import sys

from .installation import vapid_config_for_installation, vapid_key_path
from .vapid import VAPID_PRIVATE_KEY_ENV, VAPID_SUBJECT_ENV, _check_subject, generate_vapid_keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m inator_backend_kit.push")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser(
        "generate-vapid-keys", help="print a new VAPID key pair as environment lines"
    )
    generate.add_argument(
        "--subject",
        default="mailto:admin@example.invalid",
        help="contact for push services: mailto: address or https: URL",
    )
    commands.add_parser(
        "vapid-public-key", help="print the public key of this installation's VAPID key"
    )
    args = parser.parse_args(argv)
    if args.command == "vapid-public-key":
        return _public_key()
    try:
        _check_subject(args.subject)
    except ValueError as error:
        # The same refusal vapid_config_from_env() would give at start-up.
        parser.error(f"--subject: {error}")
    private, public = generate_vapid_keys()
    sys.stdout.write(
        f"{VAPID_PRIVATE_KEY_ENV}={private}\n"
        f"{VAPID_SUBJECT_ENV}={args.subject}\n"
        f"# public key (served at GET /push/vapid-public-key): {public}\n"
    )
    return 0


def _public_key() -> int:
    path = vapid_key_path()
    provisioned = bool(os.environ.get(VAPID_PRIVATE_KEY_ENV, "").strip()) or (
        path is not None and (path.is_file() or path.is_symlink())
    )
    if not provisioned:
        sys.stderr.write("No Web Push key is provisioned for this installation\n")
        return 1
    try:
        config = vapid_config_for_installation()
    except RuntimeError as error:
        sys.stderr.write(f"{error}\n")
        return 1
    sys.stdout.write(config.public_key + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
