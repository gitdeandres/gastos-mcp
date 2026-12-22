"""Tests de las reglas de Wallet con repositorio en memoria."""

from datetime import date, time
from typing import Any

import pytest

from gastos_mcp.models import WalletPayment, WalletRow
from gastos_mcp.repository import InMemoryWalletRepository
from gastos_mcp.wallet import EmptyPaymentError, WalletService, parse_amount


def payment(**overrides: Any) -> WalletPayment:
    """Pago de ejemplo; cada test cambia solo lo que le interesa."""
    defaults: dict[str, Any] = {
        "timestamp": "2026-12-21T13:45:10+01:00",
        "merchant": "Lidl",
        "amount": "7,39",
        "card": "Tarjeta Ejemplo",
    }
    return WalletPayment.model_validate({**defaults, **overrides})


def history(classification: str, merchant: str = "Lidl", day: int = 1, review: str = "") -> WalletRow:
    """Fila de historial ya clasificada."""
    return WalletRow(
        payment_date=date(2026, 12, day), merchant=merchant, classification=classification, review=review
    )


def register(rows: list[WalletRow] | None = None, **overrides: Any) -> WalletRow:
    """Registra un pago sobre el historial dado y devuelve la fila."""
    service = WalletService(InMemoryWalletRepository(rows or []))
    return service.register_payment("actor-uno", payment(**overrides)).row


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("7,39", 7.39),
        ("0,50", 0.5),
        ("5", 5.0),
        ("5,00", 5.0),
        ("5.5", 5.5),
        ("1.234,56", 1234.56),
        ("12.345.678,9", 12345678.9),
        ("7,39 €", 7.39),
        ("7,39\u00a0€", 7.39),
        ("EUR 7,39", 7.39),
        ("7,39EUR", 7.39),
        ("7,39 euros", 7.39),
        ("7,39euros", 7.39),
        ("0", 0.0),
        ("-2,40", -2.4),
        ("\u22122,40 €", -2.4),
        (7.39, 7.39),
        (5, 5.0),
    ],
)
def test_parse_amount(raw: str | int | float, expected: float) -> None:
    assert parse_amount(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None, "", "   ", "1.234", "1.234.567", "12.34,00", "7,399", "1,234.56", "$7.39", "7,39 USD", "CHF 7,39",
        "7,39 £", "gratis", "7,39 aprox", "€", float("nan"), float("inf"), 10**400,
    ],
)
def test_parse_amount_does_not_guess(raw: str | int | float | None) -> None:
    assert parse_amount(raw) is None


def test_the_phone_local_time_is_kept_and_the_offset_dropped() -> None:
    row = register(timestamp="2026-12-21T23:59:59.800-05:00")
    assert (row.payment_date, row.payment_time, row.actor) == (date(2026, 12, 21), time(23, 59, 59), "actor-uno")
    assert (row.amount, row.original_amount, row.review, row.classification) == (7.39, "7,39", "", "")


@pytest.mark.parametrize(
    ("overrides", "review"),
    [
        ({"amount": "1.234"}, "importe no interpretado"),
        ({"amount": None}, "importe no interpretado"),
        ({"amount": "0,00"}, "importe cero o negativo"),
        ({"amount": -1}, "importe cero o negativo"),
        ({"merchant": ""}, "comercio vacío"),
        ({"merchant": "", "amount": "?"}, "importe no interpretado; comercio vacío"),
    ],
)
def test_doubtful_payments_are_written_and_flagged(overrides: dict[str, Any], review: str) -> None:
    overrides = {"name": "Reserva", **overrides}
    assert register(**overrides).review == review


def test_name_replaces_an_empty_merchant() -> None:
    assert register(merchant="", name="Nombre de Wallet").merchant == "Nombre de Wallet"


def test_without_merchant_nor_amount_nothing_is_written() -> None:
    repository = InMemoryWalletRepository()
    with pytest.raises(EmptyPaymentError):
        WalletService(repository).register_payment("actor-uno", payment(merchant=" ", amount=" "))
    assert repository.read_payments() == []


def test_an_exact_resend_is_not_written() -> None:
    repository = InMemoryWalletRepository()
    service = WalletService(repository)
    service.register_payment("actor-uno", payment())
    again = service.register_payment("actor-uno", payment(timestamp="2026-12-21T13:45:10.900+01:00"))
    assert again.duplicate is True
    assert len(repository.read_payments()) == 1


@pytest.mark.parametrize(
    ("actor", "overrides", "review"),
    [
        ("actor-uno", {"timestamp": "2026-12-21T13:46:39+01:00"}, "posible duplicado"),
        ("actor-uno", {"timestamp": "2026-12-21T13:46:40+01:00"}, ""),
        ("actor-dos", {}, ""),
        ("actor-uno", {"card": "Otra"}, ""),
        ("actor-uno", {"amount": "7,40"}, ""),
    ],
)
def test_similar_payments_are_both_written(actor: str, overrides: dict[str, Any], review: str) -> None:
    service = WalletService(InMemoryWalletRepository())
    service.register_payment("actor-uno", payment())
    result = service.register_payment(actor, payment(**overrides))
    assert (result.duplicate, result.row.review) == (False, review)


def test_different_unreadable_amounts_at_the_same_second_are_both_written() -> None:
    service = WalletService(InMemoryWalletRepository())
    service.register_payment("actor-uno", payment(amount="uno"))
    assert service.register_payment("actor-uno", payment(amount="dos")).duplicate is False


def test_suggests_the_most_recent_classification_keeping_its_spelling() -> None:
    row = register([history("Súper", day=9), history("Otra", day=2)], merchant="LIDL ")
    assert (row.classification, row.review) == ("Súper", "clasificación sugerida")


def test_at_the_same_moment_the_last_row_wins() -> None:
    assert register([history("Primera"), history("Segunda")]).classification == "Segunda"


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [history("")],
        [history("Súper", merchant="Lidl Express")],
        [history("Súper", review="clasificación sugerida")],
        [history("Súper", review="posible duplicado; Clasificación sugerida")],
    ],
)
def test_no_suggestion_without_a_reviewed_precedent(rows: list[WalletRow]) -> None:
    row = register(rows)
    assert (row.classification, row.review) == ("", "")


def test_unreviewed_suggestion_does_not_hide_an_older_reviewed_one() -> None:
    rows = [history("Buena", day=1), history("Dudosa", day=5, review="clasificación sugerida")]
    assert register(rows).classification == "Buena"


def test_no_suggestion_without_merchant() -> None:
    assert register([history("Súper", merchant="")], merchant="", name="").classification == ""
