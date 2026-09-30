"""Keyring, envelope and key-file behaviour of ``secret_storage``.

The golden envelopes in ``data/secret_storage_vectors.json`` come from
Steaminator's and Mailinator's own ``Keyring.encrypt`` with a patched nonce:
reproducing them is what lets both applications read their stored secrets
through the kit without a data migration.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from inator_backend_kit import secret_storage
from inator_backend_kit.secret_storage import (
    MAX_KEYRING_BYTES,
    MAX_KEYRING_KEYS,
    Keyring,
    KeyringFile,
    SecretStorageError,
    SecretStorageFormat,
    add_keyring_key,
    initialize_keyring_file,
    keyring_path_from_env,
    read_keyring,
    write_keyring_file,
)

VECTORS = json.loads(
    (Path(__file__).parent / "data" / "secret_storage_vectors.json").read_text("utf-8")
)
STEAM = SecretStorageFormat("steaminator:enc:v1:", lookup_key=True)
MAIL = SecretStorageFormat("mailinator:enc:v1:")
FORMATS = {"steaminator": STEAM, "mailinator": MAIL}
PROXY_DOMAIN = "steaminator:proxy-url:v1"


def _vector_cases() -> list[tuple[str, dict]]:
    return [
        (app, envelope)
        for app in FORMATS
        for envelope in VECTORS[app]["envelopes"]
    ]


def _vector_keyring(app: str, active: str) -> Keyring:
    return Keyring.from_document(VECTORS[app]["keyrings"][active], FORMATS[app])


def _with_nonce(monkeypatch: pytest.MonkeyPatch, nonce: bytes) -> None:
    def urandom(size: int) -> bytes:
        assert size == 12
        return nonce

    monkeypatch.setattr(secret_storage.os, "urandom", urandom)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii")


def _split(envelope: str, prefix: str) -> tuple[str, bytes]:
    key_id, encoded = envelope[len(prefix) :].split(":", 1)
    return key_id, base64.urlsafe_b64decode(encoded)


def _join(prefix: str, key_id: str, payload: bytes) -> str:
    return f"{prefix}{key_id}:{_b64(payload)}"


def _write_private(path: Path, document: object, mode: int = 0o600) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(mode)
    return path


# -- golden vectors -----------------------------------------------------------


def test_the_vectors_cover_both_applications_and_every_key() -> None:
    for app, storage_format in FORMATS.items():
        assert VECTORS[app]["envelope_prefix"] == storage_format.envelope_prefix
        used = {envelope["keyring"] for envelope in VECTORS[app]["envelopes"]}
        assert used == set(VECTORS[app]["keyrings"]) and len(used) == 2


@pytest.mark.parametrize(("app", "vector"), _vector_cases())
def test_the_kit_writes_each_application_envelope_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch, app: str, vector: dict
) -> None:
    keyring = _vector_keyring(app, vector["keyring"])
    _with_nonce(monkeypatch, bytes.fromhex(vector["nonce_hex"]))

    assert keyring.encrypt(vector["plaintext"], vector["purpose"]) == vector["envelope"]


@pytest.mark.parametrize(("app", "vector"), _vector_cases())
def test_the_kit_reads_each_application_envelope(app: str, vector: dict) -> None:
    # Any keyring holding the key reads it, whichever key is active.
    for active in VECTORS[app]["keyrings"]:
        keyring = _vector_keyring(app, active)
        assert keyring.decrypt(vector["envelope"], vector["purpose"]) == vector["plaintext"]


@pytest.mark.parametrize("app", tuple(FORMATS))
def test_keyring_documents_round_trip_unchanged(app: str) -> None:
    for active, document in VECTORS[app]["keyrings"].items():
        assert _vector_keyring(app, active).document() == document


def test_the_kit_reproduces_steaminator_lookup_digests() -> None:
    keyring = _vector_keyring("steaminator", "0123456789abcdef")
    for vector in VECTORS["steaminator"]["lookup_digests"]:
        assert keyring.lookup_digest(vector["value"], domain=vector["domain"]) == vector["digest"]


# -- tampering ----------------------------------------------------------------


@pytest.mark.parametrize(("app", "vector"), _vector_cases()[::5])
def test_a_changed_purpose_key_id_prefix_or_byte_is_refused(app: str, vector: dict) -> None:
    storage_format = FORMATS[app]
    prefix = storage_format.envelope_prefix
    keyring = _vector_keyring(app, vector["keyring"])
    envelope, purpose = vector["envelope"], vector["purpose"]
    key_id, payload = _split(envelope, prefix)
    other_key_id = next(k for k in keyring.keys if k != key_id)
    other_app = next(a for a in FORMATS if a != app)

    forgeries = {
        "purpose": (envelope, purpose + "x"),
        "other column": (envelope, "other_table.column"),
        "relabelled key": (_join(prefix, other_key_id, payload), purpose),
        "unknown key": (_join(prefix, "unknown", payload), purpose),
        "prefix byte": ("X" + envelope[1:], purpose),
        "no prefix": (envelope[len(prefix) :], purpose),
        "truncated": (_join(prefix, key_id, payload[:27]), purpose),
        "plaintext": (vector["plaintext"], purpose),
    }
    for index in range(len(payload)):
        changed = bytearray(payload)
        changed[index] ^= 0x01
        forgeries[f"byte {index}"] = (_join(prefix, key_id, bytes(changed)), purpose)
    for name, (value, value_purpose) in forgeries.items():
        with pytest.raises(SecretStorageError) as caught:
            keyring.decrypt(value, value_purpose)
        assert "cannot be authenticated" in str(caught.value), name

    # The other application's prefix, same keys: the header is authenticated.
    other_format = FORMATS[other_app]
    relabelled = _join(other_format.envelope_prefix, key_id, payload)
    same_keys = Keyring(
        storage_format=SecretStorageFormat(other_format.envelope_prefix),
        active=keyring.active,
        keys=keyring.keys,
    )
    with pytest.raises(SecretStorageError):
        same_keys.decrypt(relabelled, purpose)


def test_a_wrong_key_under_the_same_id_is_refused() -> None:
    right = Keyring.generate(MAIL)
    wrong = Keyring(storage_format=MAIL, active=right.active, keys={right.active: os.urandom(32)})

    with pytest.raises(SecretStorageError):
        wrong.decrypt(right.encrypt("secret", "accounts.password"), "accounts.password")


def test_errors_carry_no_value_key_or_envelope() -> None:
    keyring = Keyring.generate(STEAM)
    envelope = keyring.encrypt("hunter2-plaintext", "proxies.url")
    material = [
        "hunter2-plaintext",
        envelope,
        envelope.rsplit(":", 1)[1],
        *(_b64(key) for key in keyring.keys.values()),
    ]
    failures = []
    for call in (
        lambda: keyring.decrypt(envelope, "settings.value"),
        lambda: keyring.decrypt(envelope[:-4] + "AAAA", "proxies.url"),
        lambda: keyring.decrypt("hunter2-plaintext", "proxies.url"),
        lambda: keyring.encrypt("hunter2-plaintext", ""),
    ):
        with pytest.raises(SecretStorageError) as caught:
            call()
        failures.append(str(caught.value))
    assert not any(item in failure for item in material for failure in failures)
    assert not any(_b64(key) in repr(keyring) for key in keyring.keys.values())


def test_encrypt_refuses_a_non_string_value_or_an_empty_purpose() -> None:
    keyring = Keyring.generate(MAIL)
    for value, purpose in ((b"bytes", "p"), (None, "p"), ("value", ""), ("value", None)):
        with pytest.raises(SecretStorageError):
            keyring.encrypt(value, purpose)  # type: ignore[arg-type]


# -- the associated data hook -------------------------------------------------


def test_a_custom_associated_data_hook_is_what_gets_authenticated() -> None:
    # Fitnessinator's AAD is the purpose alone; the hook makes that expressible.
    purpose_only = SecretStorageFormat(
        "enc:v1:", associated_data=lambda prefix, key_id, purpose: purpose.encode("utf-8")
    )
    keyring = Keyring.generate(purpose_only)
    envelope = keyring.encrypt("token", "integrations.token")
    key_id, payload = _split(envelope, "enc:v1:")

    assert AESGCM(keyring.keys[key_id]).decrypt(
        payload[:12], payload[12:], b"integrations.token"
    ) == b"token"
    default = Keyring(
        storage_format=SecretStorageFormat("enc:v1:"), active=key_id, keys=keyring.keys
    )
    with pytest.raises(SecretStorageError):
        default.decrypt(envelope, "integrations.token")


def test_the_default_associated_data_is_the_header_and_purpose() -> None:
    keyring = Keyring.generate(MAIL)
    envelope = keyring.encrypt("pw", "accounts.password")
    key_id, payload = _split(envelope, MAIL.envelope_prefix)

    aad = f"mailinator:enc:v1:{key_id}:accounts.password".encode()
    assert AESGCM(keyring.keys[key_id]).decrypt(payload[:12], payload[12:], aad) == b"pw"


def test_an_associated_data_hook_must_return_bytes() -> None:
    text_hook = SecretStorageFormat("x:", associated_data=lambda *parts: ":".join(parts))
    with pytest.raises(SecretStorageError):
        Keyring.generate(text_hook).encrypt("value", "purpose")


@pytest.mark.parametrize(
    "prefix", ["", "steaminator:enc:v1", "has space:", "ünicode:", "x" * 64 + ":", 7]
)
def test_an_envelope_prefix_must_be_short_printable_ascii_ending_in_a_colon(
    prefix: object,
) -> None:
    with pytest.raises(ValueError):
        SecretStorageFormat(prefix)  # type: ignore[arg-type]


# -- rotation -----------------------------------------------------------------


def test_rotation_keeps_old_envelopes_readable_and_writes_with_the_new_key() -> None:
    before = Keyring.generate(STEAM)
    old = before.encrypt("value", "settings.value")
    after = before.with_new_active_key()

    assert after.active != before.active and set(before.keys) < set(after.keys)
    assert after.lookup_key == before.lookup_key
    assert after.decrypt(old, "settings.value") == "value"
    assert not after.is_active(old) and before.is_active(old)
    new = after.encrypt("value", "settings.value")
    assert new.startswith(f"steaminator:enc:v1:{after.active}:") and after.is_active(new)
    with pytest.raises(SecretStorageError):
        before.decrypt(new, "settings.value")


def test_is_active_reads_only_this_formats_marker() -> None:
    keyring = Keyring.generate(MAIL)
    other = Keyring(
        storage_format=STEAM, active=keyring.active, keys=keyring.keys, lookup_key=os.urandom(32)
    )
    assert not keyring.is_active(other.encrypt("v", "p"))
    assert not keyring.is_active(None)  # type: ignore[arg-type]


def test_rotation_stops_at_the_key_limit() -> None:
    keyring = Keyring.generate(MAIL)
    for _ in range(MAX_KEYRING_KEYS - 1):
        keyring = keyring.with_new_active_key()
    with pytest.raises(SecretStorageError, match="rotation limit"):
        keyring.with_new_active_key()


# -- lookup digests -----------------------------------------------------------


def test_lookup_digests_are_domain_separated_and_need_a_lookup_key() -> None:
    keyring = Keyring.generate(STEAM)
    digest = keyring.lookup_digest("socks5://h:1", domain=PROXY_DOMAIN)

    assert digest == keyring.lookup_digest("socks5://h:1", domain=PROXY_DOMAIN)
    assert digest != keyring.lookup_digest("socks5://h:1", domain="steaminator:other:v1")
    assert digest == keyring.with_new_active_key().lookup_digest(
        "socks5://h:1", domain=PROXY_DOMAIN
    )
    for domain in ("", "a\0b", "домен"):
        with pytest.raises(ValueError):
            keyring.lookup_digest("v", domain=domain)
    with pytest.raises(SecretStorageError, match="no lookup key"):
        Keyring.generate(MAIL).lookup_digest("v", domain=PROXY_DOMAIN)


# -- keyring documents --------------------------------------------------------


def _steam_document() -> dict:
    return json.loads(json.dumps(VECTORS["steaminator"]["keyrings"]["0123456789abcdef"]))


def _mail_document() -> dict:
    return json.loads(json.dumps(VECTORS["mailinator"]["keyrings"]["k2"]))


def _broken_documents() -> list[tuple[str, SecretStorageFormat, object]]:
    cases: list[tuple[str, SecretStorageFormat, object]] = []

    def steam(name: str, change) -> None:
        document = _steam_document()
        change(document)
        cases.append((name, STEAM, document))

    steam("missing lookup key", lambda d: d.pop("lookup_key"))
    steam("unknown field", lambda d: d.update(comment="x"))
    steam("boolean version", lambda d: d.update(version=True))
    steam("float version", lambda d: d.update(version=1.0))
    steam("version 2", lambda d: d.update(version=2))
    steam("active not listed", lambda d: d.update(active="nope"))
    steam("no keys", lambda d: d.update(keys={}))
    steam("short key", lambda d: d["keys"].update(short=_b64(b"x" * 31)))
    steam("key not base64", lambda d: d["keys"].update(bad="***"))
    steam("key id with colon", lambda d: d["keys"].update({"a:b": _b64(b"x" * 32)}))
    steam("short lookup key", lambda d: d.update(lookup_key=_b64(b"x" * 16)))
    steam(
        "too many keys",
        lambda d: d["keys"].update({f"k{i}": _b64(b"x" * 32) for i in range(MAX_KEYRING_KEYS)}),
    )
    mail = _mail_document()
    mail["lookup_key"] = _b64(b"x" * 32)
    cases.append(("lookup key where the format has none", MAIL, mail))
    cases.append(("not an object", MAIL, ["version", 1]))
    return cases


@pytest.mark.parametrize(("name", "storage_format", "document"), _broken_documents())
def test_an_invalid_keyring_document_is_refused(
    name: str, storage_format: SecretStorageFormat, document: object
) -> None:
    with pytest.raises(SecretStorageError, match="keyring is invalid"):
        Keyring.from_document(document, storage_format)


def test_a_keyring_must_match_its_formats_lookup_key() -> None:
    with pytest.raises(SecretStorageError):
        Keyring(storage_format=STEAM, active="k", keys={"k": os.urandom(32)})
    with pytest.raises(SecretStorageError):
        Keyring(
            storage_format=MAIL, active="k", keys={"k": os.urandom(32)}, lookup_key=os.urandom(32)
        )
    with pytest.raises(SecretStorageError):
        Keyring(storage_format=MAIL, active="k", keys={"k": os.urandom(16)})


# -- key files ----------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_a_private_keyring_file_is_read(tmp_path: Path, mode: int) -> None:
    path = _write_private(tmp_path / "keyring.json", _steam_document(), mode)
    assert read_keyring(path, STEAM).document() == _steam_document()


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o610])
def test_a_group_or_world_accessible_keyring_file_is_refused(tmp_path: Path, mode: int) -> None:
    path = _write_private(tmp_path / "keyring.json", _steam_document(), mode)
    with pytest.raises(SecretStorageError, match="private regular file"):
        read_keyring(path, STEAM)


def test_a_symlinked_keyring_file_is_refused(tmp_path: Path) -> None:
    target = _write_private(tmp_path / "real.json", _steam_document())
    link = tmp_path / "keyring.json"
    link.symlink_to(target)
    with pytest.raises(SecretStorageError, match="missing, unreadable or invalid"):
        read_keyring(link, STEAM)


def test_a_directory_or_missing_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "dir").mkdir(mode=0o700)
    with pytest.raises(SecretStorageError):
        read_keyring(tmp_path / "dir", STEAM)
    with pytest.raises(SecretStorageError, match="missing"):
        read_keyring(tmp_path / "absent.json", STEAM)


def test_a_fifo_is_refused_without_waiting_for_a_writer(tmp_path: Path) -> None:
    fifo = tmp_path / "keyring.json"
    os.mkfifo(fifo, 0o600)
    outcome: list[BaseException | None] = []

    def read() -> None:
        try:
            read_keyring(fifo, STEAM)
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread
            outcome.append(exc)
        else:
            outcome.append(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(5)
    if reader.is_alive():
        # Release the blocked open before failing.
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        reader.join(5)
        pytest.fail("reading a FIFO keyring blocked waiting for a writer")
    assert isinstance(outcome[0], SecretStorageError)
    assert "private regular file" in str(outcome[0])


def test_an_oversized_keyring_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "keyring.json"
    # Valid JSON, padded past the cap with whitespace.
    path.write_text(json.dumps(_steam_document()) + " " * MAX_KEYRING_BYTES)
    path.chmod(0o600)
    with pytest.raises(SecretStorageError, match="keyring is invalid"):
        read_keyring(path, STEAM)


def test_a_duplicate_field_in_the_file_is_refused(tmp_path: Path) -> None:
    document = _mail_document()
    text = json.dumps(document)[:-1] + ', "active": "a1b2c3d4e5f60718"}'
    path = tmp_path / "keyring.json"
    path.write_text(text)
    path.chmod(0o600)
    with pytest.raises(SecretStorageError, match="missing, unreadable or invalid"):
        read_keyring(path, MAIL)


def test_file_errors_do_not_show_the_path_or_contents(tmp_path: Path) -> None:
    path = tmp_path / "secret-dir-name" / "keyring.json"
    path.parent.mkdir()
    path.write_text('{"version": 1, "active": "hunter2-in-file"')
    path.chmod(0o600)
    with pytest.raises(SecretStorageError) as caught:
        read_keyring(path, MAIL)
    assert "secret-dir-name" not in str(caught.value)
    assert "hunter2" not in str(caught.value)


def test_initialize_creates_a_private_keyring_once(tmp_path: Path) -> None:
    path = tmp_path / "keys" / "keyring.json"

    assert initialize_keyring_file(path, STEAM) is True
    assert path.stat().st_mode & 0o777 == 0o600
    created = read_keyring(path, STEAM)
    assert created.lookup_key is not None and len(created.keys) == 1
    before = path.read_bytes()
    assert initialize_keyring_file(path, STEAM) is False
    assert path.read_bytes() == before


def test_initialize_validates_an_existing_file_instead_of_replacing_it(tmp_path: Path) -> None:
    path = _write_private(tmp_path / "keyring.json", _mail_document())
    with pytest.raises(SecretStorageError):
        initialize_keyring_file(path, STEAM)  # a Mailinator keyring has no lookup key
    assert json.loads(path.read_text()) == _mail_document()


def test_initialize_accepts_a_read_only_mount(tmp_path: Path) -> None:
    directory = tmp_path / "mount"
    directory.mkdir()
    path = _write_private(directory / "keyring.json", _mail_document(), 0o400)
    directory.chmod(0o500)
    try:
        assert initialize_keyring_file(path, MAIL) is False
        assert not (directory / "keyring.json.lock").exists()
    finally:
        directory.chmod(0o700)


def test_add_key_rotates_the_file_and_keeps_every_key(tmp_path: Path) -> None:
    path = tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    first = read_keyring(path, STEAM)
    stored = first.encrypt("value", "proxies.url")

    returned = add_keyring_key(path, STEAM)
    second = read_keyring(path, STEAM)

    assert second.document() == returned.document()
    assert second.active != first.active and set(first.keys) < set(second.keys)
    assert second.lookup_key == first.lookup_key
    assert second.decrypt(stored, "proxies.url") == "value"
    assert path.stat().st_mode & 0o777 == 0o600


def test_write_replaces_the_file_atomically_without_leftovers(tmp_path: Path) -> None:
    path = tmp_path / "keyring.json"
    write_keyring_file(path, Keyring.generate(MAIL))
    write_keyring_file(path, Keyring.generate(MAIL))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keyring.json"]


# -- the process keyring ------------------------------------------------------


def test_keyring_file_reads_nothing_until_first_use_then_pins(tmp_path: Path) -> None:
    path = tmp_path / "keyring.json"
    calls: list[int] = []

    def locate() -> Path:
        calls.append(1)
        return path

    source = KeyringFile(locate, MAIL)
    assert calls == []
    initialize_keyring_file(path, MAIL)
    first = source.load()
    add_keyring_key(path, MAIL)

    assert source.load() is first  # writers must restart after a rotation
    source.reset()
    assert source.load().active != first.active


def test_keyring_file_follows_a_relocated_path(tmp_path: Path) -> None:
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path in paths:
        initialize_keyring_file(path, MAIL)
    current = [paths[0]]
    source = KeyringFile(lambda: current[0], MAIL)
    first = source.load()
    current[0] = paths[1]
    assert source.load().active != first.active


def test_keyring_file_reports_a_location_error_as_a_storage_error() -> None:
    def locate() -> Path:
        raise RuntimeError("DATA_ENCRYPTION_KEYRING_FILE must point to a protected keyring file")

    with pytest.raises(SecretStorageError, match="DATA_ENCRYPTION_KEYRING_FILE"):
        KeyringFile(locate, MAIL).load()


def test_keyring_path_from_env_defaults_and_refuses_blank() -> None:
    assert keyring_path_from_env(environ={}) == Path("/app/data-secrets/keyring.json")
    assert keyring_path_from_env(
        environ={"DATA_ENCRYPTION_KEYRING_FILE": " /run/keys/k.json "}
    ) == Path("/run/keys/k.json")
    with pytest.raises(SecretStorageError, match="DATA_ENCRYPTION_KEYRING_FILE"):
        keyring_path_from_env(environ={"DATA_ENCRYPTION_KEYRING_FILE": "  "})


def test_the_module_imports_without_cryptography_and_names_the_extra() -> None:
    source = """
import sys
sys.modules["cryptography"] = None
from inator_backend_kit.secret_storage import Keyring, SecretStorageError, SecretStorageFormat
keyring = Keyring.generate(SecretStorageFormat("app:enc:v1:"))
for call in (lambda: keyring.encrypt("v", "p"), lambda: keyring.decrypt("app:enc:v1:x:AA", "p")):
    try:
        call()
    except SecretStorageError as exc:
        assert "inator-backend-kit[secrets]" in str(exc), exc
    else:
        raise AssertionError("no error without cryptography")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", source],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
