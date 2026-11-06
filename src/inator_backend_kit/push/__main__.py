"""``python -m inator_backend_kit.push generate-vapid-keys``: a new key pair as
environment lines. The private key goes to the deployment's secrets, never to
the repository; the public key is for reference (the routes serve it)."""

from __future__ import annotations

import argparse
import sys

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
    args = parser.parse_args(argv)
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


if __name__ == "__main__":
    raise SystemExit(main())
