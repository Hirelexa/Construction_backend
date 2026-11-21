"""Field encryption for PAN and bank account numbers (app/core/security/encryption.py)."""

import base64
import os

import pytest

from app.core.security.encryption import DecryptionError, FieldCipher, Sealed, parse_key_entry


def _key() -> bytes:
    return os.urandom(32)


def _cipher(*keys: tuple[int, bytes]) -> FieldCipher:
    return FieldCipher(list(keys), b"fingerprint-key")


def test_round_trip_and_the_value_is_not_in_the_stored_bytes() -> None:
    cipher = _cipher((1, _key()))
    sealed = cipher.encrypt("ABCDE1234F", "partners.pan:1")
    assert sealed.key_id == 1
    assert b"ABCDE1234F" not in sealed.data
    assert cipher.decrypt(sealed, "partners.pan:1") == "ABCDE1234F"
    # A random nonce: the same value never encrypts to the same bytes.
    assert cipher.encrypt("ABCDE1234F", "partners.pan:1").data != sealed.data


def test_a_value_moved_to_another_row_or_column_does_not_decrypt() -> None:
    cipher = _cipher((1, _key()))
    sealed = cipher.encrypt("ABCDE1234F", "partners.pan:1")
    with pytest.raises(DecryptionError):
        cipher.decrypt(sealed, "partners.pan:2")
    with pytest.raises(DecryptionError):
        cipher.decrypt(sealed, "partners.bank_account:1")


def test_tampered_or_unknown_key_data_is_refused() -> None:
    cipher = _cipher((1, _key()))
    sealed = cipher.encrypt("123456789012", "ctx")
    flipped = bytes([sealed.data[-1] ^ 1])
    with pytest.raises(DecryptionError):
        cipher.decrypt(Sealed(1, sealed.data[:-1] + flipped), "ctx")
    with pytest.raises(DecryptionError):
        cipher.decrypt(Sealed(9, sealed.data), "ctx")
    with pytest.raises(DecryptionError):
        cipher.decrypt(Sealed(1, b"short"), "ctx")


def test_rotation_new_values_use_the_first_key_old_ones_still_decrypt() -> None:
    old, new = _key(), _key()
    before = _cipher((1, old)).encrypt("ABCDE1234F", "ctx")
    rotated = _cipher((2, new), (1, old))
    assert rotated.decrypt(before, "ctx") == "ABCDE1234F"
    assert rotated.encrypt("ABCDE1234F", "ctx").key_id == 2


def test_fingerprints_are_stable_keyed_and_separated_by_purpose() -> None:
    cipher = _cipher((1, _key()))
    assert cipher.fingerprint("ABCDE1234F", "pan") == cipher.fingerprint("ABCDE1234F", "pan")
    assert cipher.fingerprint("ABCDE1234F", "pan") != cipher.fingerprint("ABCDE1234F", "bank")
    other = FieldCipher([(1, _key())], b"another-key")
    assert other.fingerprint("ABCDE1234F", "pan") != cipher.fingerprint("ABCDE1234F", "pan")
    assert len(cipher.fingerprint("x", "pan")) == 64


@pytest.mark.parametrize(
    "entry",
    ["", "abc", "x:" + base64.b64encode(b"k" * 32).decode(), "0:" + base64.b64encode(b"k" * 32).decode(),
     "1:not-base64!", "1:" + base64.b64encode(b"short").decode()],
)  # fmt: skip
def test_malformed_key_entries_are_rejected(entry: str) -> None:
    with pytest.raises(ValueError, match="key"):
        parse_key_entry(entry)


def test_duplicate_key_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="unique"):
        FieldCipher([(1, _key()), (1, _key())], b"k")
