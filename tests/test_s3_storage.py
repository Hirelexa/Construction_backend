"""File storage in an S3 bucket, against moto's in-memory S3 (no network, no AWS account)."""

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws
from pydantic import ValidationError

from app.core import s3 as s3_module
from app.core.config import Settings
from app.core.files import LocalStorage
from app.core.s3 import S3FileStorage, S3Storage, bucket_for, make_client
from app.core.s3_tools import check_storage, copy_files_to_s3
from app.core.storage import document_storage
from app.modules.marketing.storage import LocalFileStorage, marketing_storage

REGION = "ap-south-1"
BUCKET = "hirelexa-test-files"
ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
DOC_KEY = f"{ORG}/{'ab' * 16}"
MKT_KEY = f"{'11' * 16}/{'22' * 16}/{'33' * 16}"


def make_settings(*, tmp_path: Path | None = None, **over: object) -> Settings:
    values: dict[str, object] = {
        "storage_backend": "s3",
        "s3_bucket": BUCKET,
        "s3_region": REGION,
        "s3_prefix": "prod",
        "s3_access_key_id": "test-key-id",
        "s3_secret_access_key": "test-secret",
    }
    if tmp_path is not None:
        values["storage_dir"] = str(tmp_path / "storage")
        values["marketing_storage_dir"] = str(tmp_path / "marketing")
    return Settings(_env_file=None, **{**values, **over})  # type: ignore[arg-type]


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A fake S3 with one bucket. Clients made inside it are dropped afterwards."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    s3_module._clients.clear()
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        yield client
    s3_module._clients.clear()


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def read(stream: AsyncIterator[bytes]) -> bytes:
    return b"".join([c async for c in stream])


def objects(client: Any) -> list[str]:
    listing = client.list_objects_v2(Bucket=BUCKET)
    return sorted(o["Key"] for o in listing.get("Contents", []))


# --- documents ----------------------------------------------------------------------------------


async def test_a_document_round_trips_and_lives_under_the_documents_prefix(aws: Any) -> None:
    storage = S3Storage.from_settings(make_settings())
    data = b"%PDF-1.7 " + b"x" * (200 * 1024)  # several 64 KB pieces
    await storage.put(DOC_KEY, data)
    assert await storage.exists(DOC_KEY)
    assert await read(storage.stream(DOC_KEY)) == data
    assert objects(aws) == [f"prod/documents/{DOC_KEY}"]


async def test_every_object_is_encrypted_at_rest(aws: Any) -> None:
    await S3Storage.from_settings(make_settings()).put(DOC_KEY, b"data")
    head = aws.head_object(Bucket=BUCKET, Key=f"prod/documents/{DOC_KEY}")
    assert head["ServerSideEncryption"] == "AES256"


async def test_encryption_can_be_left_to_the_bucket_default(aws: Any) -> None:
    storage = S3Storage.from_settings(make_settings(s3_server_side_encryption=""))
    await storage.put(DOC_KEY, b"data")
    assert await storage.exists(DOC_KEY)


async def test_a_missing_document_is_file_not_found_like_the_local_store(aws: Any) -> None:
    storage = S3Storage.from_settings(make_settings())
    assert not await storage.exists(DOC_KEY)
    with pytest.raises(FileNotFoundError):
        await read(storage.stream(DOC_KEY))


async def test_delete_removes_the_object_and_is_quiet_when_it_is_gone(aws: Any) -> None:
    storage = S3Storage.from_settings(make_settings())
    await storage.put(DOC_KEY, b"data")
    await storage.delete(DOC_KEY)
    await storage.delete(DOC_KEY)
    assert objects(aws) == []


@pytest.mark.parametrize(
    "key",
    ["../etc/passwd", "a/b", f"{ORG}/short", f"{ORG}/{'AB' * 16}", f"{ORG}/{'ab' * 16}/x", ""],
)
async def test_a_key_of_the_wrong_shape_is_refused_before_s3_is_touched(aws: Any, key: str) -> None:
    storage = S3Storage.from_settings(make_settings())
    with pytest.raises(ValueError, match="invalid storage key"):
        await storage.put(key, b"x")
    with pytest.raises(ValueError, match="invalid storage key"):
        await storage.exists(key)
    with pytest.raises(ValueError, match="invalid storage key"):
        await storage.delete(key)
    assert objects(aws) == []


async def test_the_prefix_is_optional(aws: Any) -> None:
    await S3Storage.from_settings(make_settings(s3_prefix="")).put(DOC_KEY, b"x")
    assert objects(aws) == [f"documents/{DOC_KEY}"]


async def test_a_permission_error_is_not_mistaken_for_a_missing_file(aws: Any) -> None:
    """Without s3:ListBucket S3 answers 403 for a missing key; that must surface, not read as 'gone'."""
    from botocore.exceptions import ClientError

    class Denied:
        def head_object(self, **_: object) -> None:
            raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadObject")

    bucket = s3_module.S3Bucket(Denied(), BUCKET, prefix="", area="documents", encryption="")
    with pytest.raises(ClientError):
        await bucket.size(DOC_KEY)


# --- marketing files ----------------------------------------------------------------------------


async def test_a_marketing_file_round_trips_under_the_marketing_prefix(aws: Any) -> None:
    storage = S3FileStorage.from_settings(make_settings())
    await storage.save(MKT_KEY, chunks(b"hello ", b"world"))
    assert await read(storage.open(MKT_KEY)) == b"hello world"
    assert objects(aws) == [f"prod/marketing/{MKT_KEY}"]
    await storage.delete(MKT_KEY)
    await storage.delete(MKT_KEY)
    assert objects(aws) == []


async def test_a_failed_upload_leaves_nothing_behind(aws: Any) -> None:
    async def broken() -> AsyncIterator[bytes]:
        yield b"part of a file"
        raise ConnectionError("the client went away")

    storage = S3FileStorage.from_settings(make_settings())
    with pytest.raises(ConnectionError):
        await storage.save(MKT_KEY, broken())
    assert objects(aws) == []


async def test_a_marketing_file_over_the_limit_is_refused_and_not_stored(aws: Any) -> None:
    storage = S3FileStorage.from_settings(make_settings())
    big = b"x" * (13 * 1024 * 1024)
    with pytest.raises(ValueError, match="storage limit"):
        await storage.save(MKT_KEY, chunks(big))
    assert objects(aws) == []


async def test_a_marketing_missing_file_and_bad_keys(aws: Any) -> None:
    storage = S3FileStorage.from_settings(make_settings())
    with pytest.raises(FileNotFoundError):
        await read(storage.open(MKT_KEY))
    for key in (DOC_KEY, "../x", f"{'11' * 16}/{'22' * 16}"):
        with pytest.raises(ValueError, match="not a storage key"):
            await storage.save(key, chunks(b"x"))


# --- the choice of backend ----------------------------------------------------------------------


def test_local_is_the_default_and_s3_is_chosen_by_the_setting(tmp_path: Path) -> None:
    local = Settings(_env_file=None, storage_dir=str(tmp_path / "s"))
    assert isinstance(document_storage(local), LocalStorage)
    assert isinstance(marketing_storage(local), LocalFileStorage)
    s3 = make_settings()
    assert isinstance(document_storage(s3), S3Storage)
    assert isinstance(marketing_storage(s3), S3FileStorage)


def test_without_keys_boto3_falls_back_to_the_servers_own_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "from-the-role")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "from-the-role")
    s3_module._clients.clear()
    client = make_client(make_settings(s3_access_key_id="", s3_secret_access_key=""))
    assert client.meta.region_name == REGION
    assert client._request_signer._credentials.access_key == "from-the-role"
    s3_module._clients.clear()


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"s3_bucket": ""}, "S3_BUCKET"),
        ({"s3_region": " "}, "S3_REGION"),
        ({"s3_prefix": "/prod"}, "S3_PREFIX"),
        ({"s3_prefix": "prod/"}, "S3_PREFIX"),
        ({"s3_prefix": "a b"}, "S3_PREFIX"),
        ({"s3_secret_access_key": ""}, "together"),
        ({"s3_access_key_id": ""}, "together"),
    ],
)
def test_a_half_set_up_s3_configuration_is_refused_at_start(
    values: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        make_settings(**values)  # type: ignore[arg-type]


def test_local_storage_needs_none_of_the_s3_settings() -> None:
    Settings(_env_file=None)


def test_the_secrets_never_show_in_the_settings_text() -> None:
    text = repr(make_settings())
    assert "test-secret" not in text
    assert "test-key-id" not in text


# --- operator tools -----------------------------------------------------------------------------


async def test_check_storage_proves_the_bucket_works_and_cleans_up(aws: Any) -> None:
    report = await check_storage(make_settings())
    assert "documents: write, read, delete OK" in report
    assert "marketing: write, read, delete OK" in report
    assert objects(aws) == []


async def test_check_storage_names_the_problem_when_the_bucket_is_wrong(aws: Any) -> None:
    with pytest.raises(SystemExit, match=r"FAILED.*NoSuchBucket"):
        await check_storage(make_settings(s3_bucket="no-such-bucket"))


async def test_check_storage_asks_for_settings_when_there_are_none() -> None:
    with pytest.raises(SystemExit, match="S3_BUCKET"):
        await check_storage(Settings(_env_file=None))


def put_local(root: Path, key: str, data: bytes) -> Path:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def test_copy_moves_the_files_on_disk_to_the_bucket_and_is_safe_to_repeat(
    aws: Any, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path=tmp_path, storage_backend="local")
    put_local(tmp_path / "storage", DOC_KEY, b"%PDF-doc")
    put_local(tmp_path / "marketing", MKT_KEY, b"invoice bytes")
    put_local(tmp_path / "storage", f"{ORG}/{'cd' * 16}.part", b"half written")

    first = await copy_files_to_s3(settings, dry_run=False)
    assert "documents: 1 file(s) on disk: 1 copied, 1 not a stored file" in first
    assert "marketing: 1 file(s) on disk: 1 copied" in first
    assert objects(aws) == [f"prod/documents/{DOC_KEY}", f"prod/marketing/{MKT_KEY}"]
    assert await read(S3Storage.from_settings(settings).stream(DOC_KEY)) == b"%PDF-doc"

    again = await copy_files_to_s3(settings, dry_run=False)
    assert "documents: 1 file(s) on disk: 0 copied, 1 already there" in again
    assert "marketing: 1 file(s) on disk: 0 copied, 1 already there" in again
    # Nothing is removed from the disk.
    assert (tmp_path / "storage" / DOC_KEY).read_bytes() == b"%PDF-doc"


async def test_copy_dry_run_writes_nothing(aws: Any, tmp_path: Path) -> None:
    settings = make_settings(tmp_path=tmp_path)
    put_local(tmp_path / "storage", DOC_KEY, b"%PDF-doc")
    report = await copy_files_to_s3(settings, dry_run=True)
    assert "Dry run" in report
    assert "1 would copy" in report
    assert objects(aws) == []


async def test_copy_replaces_an_object_whose_size_differs(aws: Any, tmp_path: Path) -> None:
    settings = make_settings(tmp_path=tmp_path)
    put_local(tmp_path / "storage", DOC_KEY, b"the complete file")
    await S3Storage.from_settings(settings).put(DOC_KEY, b"cut")
    await copy_files_to_s3(settings, dry_run=False)
    assert await read(S3Storage.from_settings(settings).stream(DOC_KEY)) == b"the complete file"


async def test_copy_handles_a_server_with_no_files_yet(aws: Any, tmp_path: Path) -> None:
    report = await copy_files_to_s3(make_settings(tmp_path=tmp_path), dry_run=False)
    assert "documents: 0 file(s) on disk: 0 copied" in report
    assert bucket_for(make_settings(), "documents").root == "prod/documents/"


# --- direct links -------------------------------------------------------------------------------


def query(url: str) -> dict[str, list[str]]:
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(url).query)


async def test_a_direct_link_fixes_the_expiry_the_type_and_the_file_name(aws: Any) -> None:
    storage = S3Storage.from_settings(make_settings())
    await storage.put(DOC_KEY, b"data")
    url = await storage.link(
        DOC_KEY, file_name="Site plan é.png", content_type="image/png",
        disposition="inline", ttl_seconds=90,
    )  # fmt: skip
    assert url is not None
    assert BUCKET in url
    assert f"prod/documents/{DOC_KEY}" in url
    q = query(url)
    assert q["X-Amz-Expires"] == ["90"]
    assert q["response-content-type"] == ["image/png"]
    disposition = q["response-content-disposition"][0]
    assert disposition.startswith("inline;")
    assert "filename*=UTF-8''Site%20plan%20%C3%A9.png" in disposition
    assert "X-Amz-Signature" in q


async def test_the_link_for_saving_is_an_attachment(aws: Any) -> None:
    from app.core.file_links import issue_link

    storage = S3Storage.from_settings(make_settings())
    await storage.put(DOC_KEY, b"data")
    made = await issue_link(
        storage, DOC_KEY, file_name="plan.pdf", content_type="application/pdf", ttl_seconds=120
    )
    assert made.url is not None
    assert made.download_url is not None
    assert query(made.url)["response-content-disposition"][0].startswith("inline;")
    assert query(made.download_url)["response-content-disposition"][0].startswith("attachment;")
    assert made.content_type == "application/pdf"
    assert made.expires_at is not None


async def test_a_link_is_refused_for_a_key_of_the_wrong_shape(aws: Any) -> None:
    storage = S3Storage.from_settings(make_settings())
    with pytest.raises(ValueError, match="invalid storage key"):
        await storage.link(
            "../x", file_name="x", content_type="image/png", disposition="inline", ttl_seconds=60
        )


async def test_a_marketing_file_gets_a_link_under_the_marketing_prefix(aws: Any) -> None:
    storage = S3FileStorage.from_settings(make_settings())
    url = await storage.link(
        MKT_KEY, file_name="a.png", content_type="image/png", disposition="inline", ttl_seconds=60
    )
    assert url is not None
    assert f"prod/marketing/{MKT_KEY}" in url


async def test_local_storage_has_no_links_so_files_are_streamed(tmp_path: Path) -> None:
    from app.core.file_links import issue_link

    local = LocalStorage(tmp_path)
    assert (
        await local.link(
            DOC_KEY,
            file_name="a.png",
            content_type="image/png",
            disposition="inline",
            ttl_seconds=60,
        )
        is None
    )
    made = await issue_link(
        local, DOC_KEY, file_name="a.png", content_type="image/png", ttl_seconds=60
    )
    assert (made.url, made.download_url, made.expires_at) == (None, None, None)
    assert made.file_name == "a.png"
    marketing = LocalFileStorage(tmp_path)
    assert (
        await marketing.link(
            MKT_KEY,
            file_name="a.png",
            content_type="image/png",
            disposition="inline",
            ttl_seconds=60,
        )
        is None
    )


def test_the_link_lifetime_is_bounded_in_the_settings() -> None:
    assert make_settings().file_link_ttl_seconds == 120
    for bad in (5, 100000):
        with pytest.raises(ValidationError):
            make_settings(file_link_ttl_seconds=bad)
