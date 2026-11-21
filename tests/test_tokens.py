import base64
import re
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import Settings
from app.core.security.tokens import (
    InvalidTokenError,
    TokenService,
    hash_token,
    new_opaque_token,
)

SECRET = "s" * 48
OTHER_SECRET = "o" * 48
USER, ORG, SESSION = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def service(**overrides: object) -> TokenService:
    values: dict[str, object] = {
        "secret": SECRET,
        "key_id": "k1",
        "previous_keys": {},
        "issuer": "construction-backend",
        "audience": "construction-api",
        "ttl": timedelta(minutes=15),
    }
    return TokenService(**{**values, **overrides})  # type: ignore[arg-type]


def issue(svc: TokenService, **kwargs: object) -> str:
    return svc.create_access_token(
        user_id=USER,
        organization_id=ORG,
        session_id=SESSION,
        **kwargs,  # type: ignore[arg-type]
    )


def forge(
    claims: dict[str, object], *, key: str = SECRET, alg: str = "HS256", kid: str = "k1"
) -> str:
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def good_claims() -> dict[str, object]:
    now = datetime.now(UTC)
    return {
        "iss": "construction-backend",
        "aud": "construction-api",
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "sub": str(USER),
        "org": str(ORG),
        "sid": str(SESSION),
    }


# --- access tokens ----------------------------------------------------------------------------


def test_round_trip_returns_the_identity_claims() -> None:
    svc = service()
    claims = svc.decode_access_token(issue(svc))
    assert (claims.user_id, claims.organization_id, claims.session_id) == (USER, ORG, SESSION)
    assert claims.key_id == "k1"
    assert claims.expires_at - claims.issued_at == timedelta(minutes=15)


def test_the_token_carries_no_roles_or_permissions() -> None:
    payload = jwt.decode(issue(service()), options={"verify_signature": False})
    assert set(payload) == {"iss", "aud", "iat", "exp", "sub", "org", "sid"}


def test_an_expired_token_is_rejected() -> None:
    svc = service()
    token = issue(svc, now=datetime.now(UTC) - timedelta(hours=1))
    with pytest.raises(InvalidTokenError):
        svc.decode_access_token(token)


def test_a_token_signed_with_another_key_is_rejected() -> None:
    with pytest.raises(InvalidTokenError):
        service().decode_access_token(forge(good_claims(), key=OTHER_SECRET))


def test_tampering_with_the_payload_is_rejected() -> None:
    token = issue(service())
    head, _payload, sig = token.split(".")
    other = base64.urlsafe_b64encode(b'{"sub":"someone-else"}').rstrip(b"=").decode()
    with pytest.raises(InvalidTokenError):
        service().decode_access_token(f"{head}.{other}.{sig}")


def test_alg_none_is_rejected() -> None:
    token = jwt.encode(good_claims(), "", algorithm="none", headers={"kid": "k1"})
    with pytest.raises(InvalidTokenError):
        service().decode_access_token(token)


def test_the_algorithm_is_pinned_so_hs384_with_the_right_secret_is_rejected() -> None:
    with pytest.raises(InvalidTokenError):
        service().decode_access_token(forge(good_claims(), alg="HS384"))


@pytest.mark.parametrize("claim", ["iss", "aud", "exp", "iat", "sub", "org", "sid"])
def test_every_required_claim_must_be_present(claim: str) -> None:
    claims = good_claims()
    del claims[claim]
    with pytest.raises(InvalidTokenError):
        service().decode_access_token(forge(claims))


def test_wrong_issuer_and_audience_are_rejected() -> None:
    for claim, value in (("iss", "someone-else"), ("aud", "another-api")):
        with pytest.raises(InvalidTokenError):
            service().decode_access_token(forge({**good_claims(), claim: value}))


@pytest.mark.parametrize("claim", ["sub", "org", "sid"])
def test_ids_must_be_uuids(claim: str) -> None:
    with pytest.raises(InvalidTokenError):
        service().decode_access_token(forge({**good_claims(), claim: "1 OR 1=1"}))


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "....", "Bearer x", "é" * 50])
def test_garbage_is_rejected_without_leaking_why(garbage: str) -> None:
    with pytest.raises(InvalidTokenError) as excinfo:
        service().decode_access_token(garbage)
    assert excinfo.value.status_code == 401
    assert excinfo.value.code == "invalid_token"
    assert excinfo.value.headers["WWW-Authenticate"] == "Bearer"


def test_an_unknown_key_id_is_rejected() -> None:
    with pytest.raises(InvalidTokenError):
        service().decode_access_token(forge(good_claims(), kid="unknown"))


def test_key_rotation_new_tokens_use_the_new_key_and_old_ones_still_verify() -> None:
    old = service(secret=OTHER_SECRET, key_id="k1")
    old_token = issue(old)
    rotated = service(secret=SECRET, key_id="k2", previous_keys={"k1": OTHER_SECRET})
    assert rotated.decode_access_token(old_token).key_id == "k1"
    new_token = issue(rotated)
    assert rotated.decode_access_token(new_token).key_id == "k2"
    # Once the old key is retired completely, its tokens stop working.
    retired = service(secret=SECRET, key_id="k2")
    with pytest.raises(InvalidTokenError):
        retired.decode_access_token(old_token)


def test_from_settings_reads_the_current_and_previous_keys() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://u:p@localhost/db",
        jwt_secret=SECRET,
        jwt_kid="k2",
        jwt_previous_keys=f"k1:{OTHER_SECRET}",
        access_token_ttl_minutes=5,
    )
    svc = TokenService.from_settings(settings)
    assert svc.decode_access_token(issue(svc)).key_id == "k2"
    old = service(secret=OTHER_SECRET, key_id="k1")
    assert svc.decode_access_token(issue(old)).key_id == "k1"


# --- opaque tokens ----------------------------------------------------------------------------


def test_opaque_tokens_are_long_unique_and_url_safe() -> None:
    tokens = {new_opaque_token()[0] for _ in range(200)}
    assert len(tokens) == 200
    for token in tokens:
        assert len(token) >= 43  # 32 random bytes, base64url
        assert re.fullmatch(r"[A-Za-z0-9_-]+", token)


def test_only_the_hash_is_meant_to_be_stored() -> None:
    token, digest = new_opaque_token()
    assert digest == hash_token(token)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert token not in digest
    assert hash_token(token + "x") != digest
