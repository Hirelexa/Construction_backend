import time

import pytest

from app.core.security.passwords import (
    MAX_LENGTH,
    MIN_LENGTH,
    PasswordPolicyError,
    PasswordService,
    check_password_policy,
    normalize,
)

GOOD = "correct horse battery staple"


@pytest.fixture(scope="module")
def service() -> PasswordService:
    return PasswordService(time_cost=1, memory_kib=1024, parallelism=1)


def problems(password: str, **kwargs: str | None) -> list[str]:
    with pytest.raises(PasswordPolicyError) as excinfo:
        check_password_policy(password, **kwargs)
    assert excinfo.value.details is not None
    return [d["message"] for d in excinfo.value.details]


# --- policy -----------------------------------------------------------------------------------


def test_a_long_passphrase_with_no_symbols_is_accepted() -> None:
    check_password_policy(GOOD)  # no composition rules


def test_too_short() -> None:
    assert problems("a1B2c3D4e5!")[0] == f"Use at least {MIN_LENGTH} characters."


def test_too_long() -> None:
    assert f"Use at most {MAX_LENGTH} characters." in problems("a" * (MAX_LENGTH + 1))


def test_the_limit_itself_is_allowed() -> None:
    exactly_max = "Zq9x" * 32
    assert len(exactly_max) == MAX_LENGTH
    check_password_policy(exactly_max)


@pytest.mark.parametrize(
    "common",
    ["password1234", "Password123456!", "administrator", "qwertyuiop", "ConstructionOS1234"],
)
def test_common_passwords_are_rejected_even_with_digits_or_symbols_added(common: str) -> None:
    messages = problems(common.ljust(MIN_LENGTH, "1"))
    assert any("too common" in m or "easy to guess" in m for m in messages)


@pytest.mark.parametrize(
    "weak", ["aaaaaaaaaaaaaa", "abababababab", "123456789012", "qwertyuiopasd"]
)
def test_trivial_patterns_are_rejected(weak: str) -> None:
    assert any("easy to guess" in m for m in problems(weak))


def test_password_built_from_the_email_or_name_is_rejected() -> None:
    assert problems("praveena-is-great", email="praveena.k@example.com")
    assert problems("my Subramanian secret", name="Praveena Subramanian")


def test_short_name_parts_do_not_cause_false_positives() -> None:
    check_password_policy("tree-house-lantern-sky", email="jo@example.com", name="Jo Li")


def test_every_broken_rule_is_listed_and_the_password_is_never_echoed() -> None:
    secret = "Abc"  # short and weak
    with pytest.raises(PasswordPolicyError) as excinfo:
        check_password_policy(secret)
    assert secret not in str(excinfo.value.details)
    assert excinfo.value.code == "weak_password"
    assert excinfo.value.status_code == 422


def test_unicode_is_normalised_before_the_length_check() -> None:
    # Fullwidth letters and digits: NFKC turns this into the common "password1234".
    fullwidth = "".join(chr(ord(c) + 0xFEE0) for c in "password1234")
    assert any("too common" in m for m in problems(fullwidth))


# --- hashing ----------------------------------------------------------------------------------


def test_hash_is_argon2id_and_does_not_contain_the_password(service: PasswordService) -> None:
    hashed = service.hash(GOOD)
    assert hashed.startswith("$argon2id$")
    assert GOOD not in hashed


def test_the_same_password_gets_a_different_hash_each_time(service: PasswordService) -> None:
    assert service.hash(GOOD) != service.hash(GOOD)


def test_verify_accepts_the_right_password_only(service: PasswordService) -> None:
    hashed = service.hash(GOOD)
    assert service.verify(GOOD, hashed)
    assert not service.verify(GOOD + "x", hashed)
    assert not service.verify("", hashed)


def test_equivalent_unicode_forms_verify(service: PasswordService) -> None:
    composed = "café au lait 2026"
    decomposed = "café au lait 2026"
    assert normalize(composed) == normalize(decomposed)
    assert service.verify(decomposed, service.hash(composed))


def test_overlong_input_is_refused_without_hashing(service: PasswordService) -> None:
    hashed = service.hash(GOOD)
    start = time.perf_counter()
    assert not service.verify("a" * 100_000, hashed)
    assert time.perf_counter() - start < 0.05  # rejected up front, no argon2 run
    with pytest.raises(ValueError, match="maximum length"):
        service.hash("a" * (MAX_LENGTH + 1))


@pytest.mark.parametrize("garbage", ["", "not a hash", "$argon2id$broken", "$2b$12$bcrypt-looking"])
def test_malformed_stored_hashes_are_a_mismatch_not_a_crash(
    service: PasswordService, garbage: str
) -> None:
    assert not service.verify(GOOD, garbage)


def test_needs_rehash_when_parameters_get_stronger(service: PasswordService) -> None:
    old = service.hash(GOOD)
    stronger = PasswordService(time_cost=2, memory_kib=2048, parallelism=1)
    assert not service.needs_rehash(old)
    assert stronger.needs_rehash(old)


def test_unknown_account_check_runs_a_real_verification(service: PasswordService) -> None:
    real = service.hash(GOOD)
    start = time.perf_counter()
    service.verify(GOOD, real)
    real_time = time.perf_counter() - start
    start = time.perf_counter()
    service.verify_missing_account(GOOD)
    missing_time = time.perf_counter() - start
    # Same work, so the same order of magnitude (a missing account must not answer instantly).
    assert missing_time > real_time / 5


async def test_async_wrappers_match_the_sync_methods(service: PasswordService) -> None:
    hashed = await service.hash_async(GOOD)
    assert await service.verify_async(GOOD, hashed)
    assert not await service.verify_async("wrong password entirely", hashed)
    await service.verify_missing_account_async(GOOD)
