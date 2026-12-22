"""Contrato con la pestaña de Wallet: rango, columnas y celdas escritos a mano (cliente de Google simulado)."""

from datetime import date, time
from typing import Any

import httplib2
import pytest
from googleapiclient.errors import HttpError
from helpers import FakeSheetsService

from gastos_mcp.models import WalletRow
from gastos_mcp.repository import (
    GoogleWalletRepository,
    SheetLayoutError,
    SheetsError,
    WalletColumn,
    parse_wallet_values,
    wallet_row_to_cells,
)

HEADER = ["Fecha", "Hora", "Actor", "Comercio", "Importe", "Tarjeta", "Clasificación", "Importe original", "Revisar"]


def make_payment_row(**overrides: Any) -> WalletRow:
    """Fila de Wallet de ejemplo."""
    defaults: dict[str, Any] = {
        "payment_date": date(2026, 10, 14),
        "payment_time": time(13, 45, 10),
        "actor": "actor-uno",
        "merchant": "Comercio Ejemplo",
        "amount": 7.39,
        "card": "Tarjeta Ejemplo",
        "original_amount": "7,39",
    }
    return WalletRow(**{**defaults, **overrides})


def test_wallet_schema_has_nine_contiguous_columns() -> None:
    assert [(column.name, column.value, column.letter) for column in WalletColumn] == [
        ("DATE", 0, "A"),
        ("TIME", 1, "B"),
        ("ACTOR", 2, "C"),
        ("MERCHANT", 3, "D"),
        ("AMOUNT", 4, "E"),
        ("CARD", 5, "F"),
        ("CLASSIFICATION", 6, "G"),
        ("ORIGINAL_AMOUNT", 7, "H"),
        ("REVIEW", 8, "I"),
    ]


def test_cells_use_native_types_and_the_time_is_a_fraction_of_the_day() -> None:
    cells = wallet_row_to_cells(make_payment_row(merchant="=1+1"))
    assert cells == [46309, 49510 / 86400, "actor-uno", "=1+1", 7.39, "Tarjeta Ejemplo", "", "7,39", ""]


def test_an_unparsed_amount_leaves_the_cell_empty() -> None:
    assert wallet_row_to_cells(make_payment_row(amount=None))[4] == ""


@pytest.mark.parametrize("value", [time(0, 0, 0), time(13, 45, 10), time(23, 59, 59)])
def test_written_time_reads_back_to_the_same_second(value: time) -> None:
    cells = wallet_row_to_cells(make_payment_row(payment_time=value))
    assert parse_wallet_values([HEADER, cells])[0].payment_time == value


@pytest.mark.parametrize(
    ("cell", "expected"),
    [("13:45:10", time(13, 45, 10)), ("", None), ("mediodía", None), (0.9999999999, time(23, 59, 59))],
)
def test_reads_time_as_text_empty_or_inexact_fraction(cell: object, expected: time | None) -> None:
    assert parse_wallet_values([HEADER, [46309, cell, "", "X"]])[0].payment_time == expected


def test_unreadable_cells_are_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    parse_wallet_values([HEADER, ["ayer-secreto", "", "", "X", "importe-secreto"]])
    assert "secreto" not in caplog.text


def test_rejects_a_tab_without_the_header() -> None:
    with pytest.raises(SheetLayoutError, match="Gastos - Wallet"):
        parse_wallet_values([["No. de factura"]])


def test_read_and_append_use_the_wallet_tab_with_raw_values() -> None:
    fake = FakeSheetsService(values=[HEADER])
    repository = GoogleWalletRepository("SHEET_ID", service=fake)
    repository.read_payments()
    repository.append_payment(make_payment_row())
    assert fake.calls == [
        {
            "method": "get",
            "spreadsheetId": "SHEET_ID",
            "range": "'Gastos - Wallet'!A:I",
            "valueRenderOption": "UNFORMATTED_VALUE",
            "dateTimeRenderOption": "SERIAL_NUMBER",
        },
        {
            "method": "append",
            "spreadsheetId": "SHEET_ID",
            "range": "'Gastos - Wallet'!A:I",
            "valueInputOption": "RAW",
            "insertDataOption": "INSERT_ROWS",
            "body": {
                "values": [[46309, 49510 / 86400, "actor-uno", "Comercio Ejemplo", 7.39, "Tarjeta Ejemplo", "", "7,39", ""]]
            },
        },
    ]


def test_http_errors_name_the_wallet_tab() -> None:
    error = HttpError(httplib2.Response({"status": 400}), b"bad range")
    repository = GoogleWalletRepository("SHEET_ID", service=FakeSheetsService(error=error))
    with pytest.raises(SheetsError, match="Gastos - Wallet"):
        repository.read_payments()
