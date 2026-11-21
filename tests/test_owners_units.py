"""Owners building blocks that need no database: PAN crypto, file checks, contract text, export."""

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.files import detect_content_type, display_name
from app.modules.owners.contracts import (
    PLACEHOLDERS,
    inr,
    make_pdf,
    render,
    unknown_placeholders,
)
from app.modules.owners.crypto import PanError, PanVault, normalize_pan
from app.modules.owners.export import csv_stream, safe_cell
from app.modules.owners.schemas import CustomerCreate, normalize_phone

KEY_1 = (1, bytes(range(32)))
KEY_2 = (2, bytes(range(32, 64)))
HASH_KEY = b"h" * 32
PAN = "ABCDE1234F"


# --- PAN ------------------------------------------------------------------------------------


def test_pan_is_encrypted_hashed_and_masked() -> None:
    sealed = PanVault([KEY_1], HASH_KEY).seal(" abcde1234f ")
    assert PAN.encode() not in sealed.encrypted
    assert sealed.key_id == 1
    assert sealed.last4 == "234F"
    assert len(sealed.digest) == 64
    assert PAN not in sealed.digest
    assert PanVault([KEY_1], HASH_KEY).open(sealed.encrypted, sealed.key_id) == PAN


def test_same_pan_same_hash_but_different_ciphertext() -> None:
    vault = PanVault([KEY_1], HASH_KEY)
    a, b = vault.seal(PAN), vault.seal(PAN)
    assert a.digest == b.digest
    assert a.encrypted != b.encrypted  # random nonce


def test_hash_depends_on_the_secret() -> None:
    assert PanVault([KEY_1], HASH_KEY).seal(PAN).digest != PanVault([KEY_1], b"x").seal(PAN).digest


def test_key_rotation_new_key_encrypts_old_key_still_decrypts() -> None:
    old = PanVault([KEY_1], HASH_KEY).seal(PAN)
    rotated = PanVault([KEY_2, KEY_1], HASH_KEY)
    assert rotated.open(old.encrypted, old.key_id) == PAN
    assert rotated.seal(PAN).key_id == 2


def test_tampered_or_unknown_key_cannot_decrypt() -> None:
    vault = PanVault([KEY_1], HASH_KEY)
    sealed = vault.seal(PAN)
    tampered = sealed.encrypted[:-1] + bytes([sealed.encrypted[-1] ^ 1])
    with pytest.raises(PanError) as bad:
        vault.open(tampered, 1)
    assert PAN not in str(bad.value)
    with pytest.raises(PanError):
        vault.open(sealed.encrypted, 9)


@pytest.mark.parametrize("value", ["PQRST9876", "1QRST9876Z", "PQRST98765", "", "PQRST-9876Z"])
def test_malformed_pan_is_refused_without_echoing_it(value: str) -> None:
    with pytest.raises(PanError) as bad:
        normalize_pan(value)
    assert value not in str(bad.value) or not value


def test_pan_keys_setting_is_validated() -> None:
    url = "postgresql+asyncpg://u:p@localhost/db"
    with pytest.raises(ValidationError, match="OWNERS_PAN_KEYS"):
        Settings(_env_file=None, database_url=url, owners_pan_keys="nope")
    with pytest.raises(ValidationError, match="unique"):
        Settings(_env_file=None, database_url=url, owners_pan_keys=f"1:{'a' * 64},1:{'b' * 64}")
    settings = Settings(
        _env_file=None, database_url=url, owners_pan_keys=f"3:{'a' * 64},1:{'b' * 64}"
    )
    assert [k for k, _ in settings.pan_keys] == [3, 1]


def test_production_requires_pan_keys() -> None:
    with pytest.raises(ValidationError, match="OWNERS_PAN_KEYS"):
        Settings(
            _env_file=None,
            database_url="postgresql+asyncpg://u:p@localhost/db",
            environment="production",
        )


# --- phone and input shapes -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "e164"),
    [
        ("98765 43210", "+919876543210"),
        ("+1 (415) 555-0100", "+14155550100"),
        ("0091 98765-43210", "+919876543210"),
    ],
)
def test_phone_is_normalised(raw: str, e164: str) -> None:
    assert normalize_phone(raw) == e164


def test_customer_input_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        CustomerCreate(full_name="A", phone="9876543210", kyc_status="verified")  # type: ignore[call-arg]


# --- files ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"%PDF-1.7\n", "application/pdf"),
        (b"\x89PNG\r\n\x1a\n....", "image/png"),
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"<html><script>", None),
        (b"MZ\x90\x00", None),  # an executable named .pdf is still not a PDF
        (b"", None),
    ],
)
def test_type_comes_from_magic_bytes(head: bytes, expected: str | None) -> None:
    assert detect_content_type(head) == expected


@pytest.mark.parametrize(
    ("original", "shown"),
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\x\\scan.pdf", "scan.pdf"),
        ("<script>.pdf", "_script_.pdf"),
        (None, "document"),
        ("...", "document"),
    ],
)
def test_original_name_is_for_display_only(original: str | None, shown: str) -> None:
    assert display_name(original) == shown


# --- contracts ------------------------------------------------------------------------------


def test_unknown_placeholders_are_listed() -> None:
    assert unknown_placeholders("{{unit}} {{ secret_key }} {{secret_key}} {{foo}}") == [
        "foo",
        "secret_key",
    ]
    assert unknown_placeholders(" ".join(f"{{{{{p}}}}}" for p in PLACEHOLDERS)) == []


def test_template_text_is_never_executed() -> None:
    body = (
        "{{ 7*7 }} {% for x in y %}{{ x }}{% endfor %} {{ ''.__class__.__mro__ }} ${7*7} {{unit}}"
    )
    out = render(body, {"unit": "A-101"})
    assert "{{ 7*7 }}" in out
    assert "{% for x in y %}" in out
    assert "{{ ''.__class__.__mro__ }}" in out
    assert "${7*7}" in out
    assert "49" not in out
    assert out.endswith("A-101")


def test_values_are_not_expanded_again() -> None:
    assert render("{{customer_name}}", {"customer_name": "{{phone}}", "phone": "99"}) == "{{phone}}"


def test_indian_money_format() -> None:
    assert inr(Decimal("12345678.5")) == "Rs. 1,23,45,678.50"
    assert inr(Decimal("999")) == "Rs. 999.00"
    assert inr(Decimal("100000")) == "Rs. 1,00,000.00"


def test_pdf_has_the_copies_and_escapes_text() -> None:
    pdf = make_pdf("Line (one) \\ two\n" * 120, copies=2, labels=("Company copy", "Customer copy"))
    assert pdf.startswith(b"%PDF-1.4")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert b"(Company copy)" in pdf
    assert b"(Customer copy)" in pdf
    assert b"Line \\(one\\) \\\\ two" in pdf
    single = make_pdf("short", copies=1)
    assert single.count(b"/Type /Page ") == 1


# --- export ---------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["=HYPERLINK(1)", "+1+1", "-2+3", "@SUM(A1)", "\t=1"])
def test_formula_cells_are_neutralised(value: str) -> None:
    assert safe_cell(value) == "'" + value


def test_plain_cells_are_unchanged() -> None:
    assert safe_cell("Asha") == "Asha"
    assert safe_cell(Decimal("-5.00")) == "-5.00"  # numbers are not text formulas
    assert safe_cell(None) == ""
    assert safe_cell(True) == "yes"


async def test_export_stops_at_the_row_cap() -> None:
    async def rows() -> AsyncIterator[list[object]]:
        for i in range(10):
            yield [i, "=x"]

    chunks = [c async for c in csv_stream(["n", "v"], rows(), limit=3)]
    assert len(chunks) == 4  # header + 3 rows
    assert chunks[1].decode() == "0,'=x\r\n"


# --- signed document links ----------------------------------------------------------------------


def test_signed_link_round_trip_tamper_and_expiry() -> None:
    import uuid
    from datetime import UTC, datetime, timedelta

    from app.core.errors import NotFoundError
    from app.modules.owners.links import DocumentLinks

    links = DocumentLinks(b"s" * 40, ttl_seconds=300)
    org, doc = uuid.uuid4(), uuid.uuid4()
    now = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    token, expires = links.issue(org, doc, now=now)
    assert expires == now + timedelta(seconds=300)
    assert links.verify(token, now=now) == (org, doc)
    for bad in (token[:-1] + ("A" if token[-1] != "A" else "B"), token[:20], "!!!", ""):
        with pytest.raises(NotFoundError):
            links.verify(bad, now=now)
    with pytest.raises(NotFoundError, match="expired"):
        links.verify(token, now=now + timedelta(seconds=301))
    with pytest.raises(NotFoundError):  # another secret (for example after a rotation)
        DocumentLinks(b"t" * 40, ttl_seconds=300).verify(token, now=now)


# --- XLSX -----------------------------------------------------------------------------------------


def test_column_names() -> None:
    from app.modules.owners.export import column_name

    assert [column_name(i) for i in (0, 25, 26, 51, 52, 701, 702)] == [
        "A", "Z", "AA", "AZ", "BA", "ZZ", "AAA",
    ]  # fmt: skip


async def test_xlsx_is_a_valid_workbook_with_the_cap_and_the_guard() -> None:
    import io
    import zipfile
    from xml.etree import ElementTree

    from app.modules.owners.export import xlsx_stream

    async def rows() -> AsyncIterator[list[object]]:
        yield ["=cmd()", Decimal("12.50"), None, "a < b & \x01c"]
        for i in range(10):
            yield [f"row {i}", i, True, None]

    data = b"".join(
        [c async for c in xlsx_stream(["Name", "Amount", "Flag", "Note"], rows(), limit=3)]
    )
    book = zipfile.ZipFile(io.BytesIO(data))
    assert {
        "[Content_Types].xml",
        "_rels/.rels",
        "xl/workbook.xml",
        "xl/worksheets/sheet1.xml",
    } <= set(book.namelist())
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))  # noqa: S314 - our own output
    rows_xml = sheet.findall(".//m:row", ns)
    assert len(rows_xml) == 4  # header + the cap of 3
    first = rows_xml[1].findall("m:c", ns)
    assert first[0].find(".//m:t", ns).text == "'=cmd()"  # type: ignore[union-attr]
    assert first[1].find("m:v", ns).text == "12.50"  # type: ignore[union-attr]
    assert first[2].get("r") == "D2"  # the empty cell is skipped, references stay right
    assert first[2].find(".//m:t", ns).text == "a < b & c"  # type: ignore[union-attr]


# --- upload limit middleware ----------------------------------------------------------------------


async def _send_through(headers: list[tuple[bytes, bytes]]) -> tuple[int, bool]:
    from app.core.middleware import UploadLimitMiddleware

    reached = False

    async def app(scope, receive, send):  # type: ignore[no-untyped-def]
        nonlocal reached
        reached = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        raise AssertionError("the body must not be read")

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/x", "headers": headers, "state": {}}
    await UploadLimitMiddleware(app, max_bytes=1000)(scope, receive, send)  # type: ignore[arg-type]
    return int(sent[0]["status"]), reached  # type: ignore[call-overload]


async def test_oversized_upload_is_refused_before_the_body_is_read() -> None:
    multipart = (b"content-type", b"multipart/form-data; boundary=x")
    assert await _send_through([multipart, (b"content-length", b"5000")]) == (413, False)
    assert await _send_through([multipart]) == (411, False)  # chunked: no declared length
    assert await _send_through([multipart, (b"content-length", b"900")]) == (200, True)
    big_json = [(b"content-type", b"application/json"), (b"content-length", b"5000")]
    assert await _send_through(big_json) == (200, True)  # only uploads are limited here


# --- ClamAV client --------------------------------------------------------------------------------


async def _clamd(reply_for: Any) -> tuple[Any, int]:
    import asyncio
    import struct

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert await reader.readexactly(10) == b"zINSTREAM\0"
        data = b""
        while size := struct.unpack("!L", await reader.readexactly(4))[0]:
            data += await reader.readexactly(size)
        writer.write(reply_for(data))
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def test_clamd_scanner_reads_the_verdict() -> None:
    from app.core.files import ClamdScanner, TrustAllScanner

    def verdict(data: bytes) -> bytes:
        if b"virus" in data:
            return b"stream: Eicar-Test-Signature FOUND\0"
        if b"odd" in data:
            return b"stream: something else\0"
        return b"stream: OK\0"

    server, port = await _clamd(verdict)
    try:
        scanner = ClamdScanner("127.0.0.1", port, timeout=5)
        assert await scanner.is_clean(_chunks(b"%PDF-", b"x" * 70_000)) is True  # > one chunk
        assert await scanner.is_clean(_chunks(b"a virus")) is False
        with pytest.raises(RuntimeError, match="clamd"):
            await scanner.is_clean(_chunks(b"odd"))
    finally:
        server.close()
        await server.wait_closed()
    assert await TrustAllScanner().is_clean(_chunks(b"anything")) is True
