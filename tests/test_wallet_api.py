"""Tests de la API de Wallet por HTTP contra la app real, con repositorios en memoria."""

import json
import logging
import secrets
from collections.abc import Iterator
from typing import Any

import pytest
from starlette.testclient import TestClient

from gastos_mcp.models import WalletRow
from gastos_mcp.repository import InMemoryRepository, InMemoryWalletRepository, SheetsError
from gastos_mcp.server import build_app, main
from gastos_mcp.service import GastosService
from gastos_mcp.wallet import WalletService

MCP_TOKEN = secrets.token_urlsafe(32)
TOKEN_ONE = secrets.token_urlsafe(32)
TOKEN_TWO = secrets.token_urlsafe(32)
ACTORS = {"actor-uno": TOKEN_ONE, "actor-dos": TOKEN_TWO}
URL = "/api/v1/wallet"
PAYMENT = {"timestamp": "2026-12-21T13:45:10+01:00", "merchant": "Comercio-Secreto", "amount": "7,39"}


def make_client(repository: Any, tokens: dict[str, str] | None = ACTORS) -> TestClient:
    """Cliente HTTP contra la app completa."""
    service = GastosService(InMemoryRepository())
    return TestClient(build_app(service, MCP_TOKEN, "0.0.0.0", WalletService(repository), tokens))


def bearer(token: str) -> dict[str, str]:
    """Cabecera de autorización."""
    return {"authorization": f"Bearer {token}"}


@pytest.fixture
def repository() -> InMemoryWalletRepository:
    return InMemoryWalletRepository()


@pytest.fixture
def client(repository: InMemoryWalletRepository) -> Iterator[TestClient]:
    with make_client(repository) as test_client:
        yield test_client


def test_creates_the_row_with_the_actor_of_the_token(
    client: TestClient, repository: InMemoryWalletRepository
) -> None:
    response = client.post(URL, json={**PAYMENT, "actor": "otro"}, headers=bearer(TOKEN_TWO))
    assert response.status_code == 201
    assert response.json() == {"ok": True, "status": "created", "message": "Registrado: Comercio-Secreto · 7,39 €"}
    assert [row.actor for row in repository.read_payments()] == ["actor-dos"]


def test_resend_is_a_duplicate(client: TestClient, repository: InMemoryWalletRepository) -> None:
    client.post(URL, json=PAYMENT, headers=bearer(TOKEN_ONE))
    response = client.post(URL, json=PAYMENT, headers=bearer(TOKEN_ONE))
    assert (response.status_code, response.json()["status"]) == (200, "duplicate")
    assert len(repository.read_payments()) == 1


def test_the_notification_mentions_what_must_be_reviewed(client: TestClient) -> None:
    client.post(URL, json=PAYMENT, headers=bearer(TOKEN_ONE))
    later = {**PAYMENT, "timestamp": "2026-12-21T13:45:40+01:00"}
    response = client.post(URL, json=later, headers=bearer(TOKEN_ONE))
    assert response.json()["message"].endswith("(revisar: posible duplicado)")


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"", 400),
        (b"{no", 400),
        (b"[" * 4000, 400),
        (b"[]", 422),
        (b"{}", 422),
        (json.dumps({"merchant": "X", "amount": "1"}).encode(), 422),
        (json.dumps({**PAYMENT, "timestamp": "2026-12-21T13:45:10"}).encode(), 422),
        (json.dumps({**PAYMENT, "timestamp": 1766321110}).encode(), 422),
        (json.dumps({**PAYMENT, "timestamp": "1766321110"}).encode(), 422),
        (json.dumps({**PAYMENT, "merchant": "x" * 201}).encode(), 422),
        (json.dumps({**PAYMENT, "card": "x" * 101}).encode(), 422),
        (json.dumps({**PAYMENT, "amount": True}).encode(), 422),
        (json.dumps({**PAYMENT, "merchant": "", "amount": None}).encode(), 422),
        (json.dumps({**PAYMENT, "name": "x" * 4096}).encode(), 413),
    ],
)
def test_invalid_requests_write_nothing(
    client: TestClient, repository: InMemoryWalletRepository, body: bytes, status: int
) -> None:
    response = client.post(URL, content=body, headers=bearer(TOKEN_ONE))
    assert (response.status_code, response.json()["ok"]) == (status, False)
    assert repository.read_payments() == []


def test_null_optional_fields_are_accepted(client: TestClient) -> None:
    body = {**PAYMENT, "card": None, "name": None, "amount": None}
    assert client.post(URL, json=body, headers=bearer(TOKEN_ONE)).status_code == 201


class BrokenRepository:
    """Repositorio cuya hoja no responde."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def read_payments(self) -> list[WalletRow]:
        raise self._error

    def append_payment(self, row: WalletRow) -> None:
        raise AssertionError("no debe escribirse")


@pytest.mark.parametrize("error", [SheetsError("detalle interno"), TimeoutError("detalle interno")])
def test_sheet_failures_are_a_503_without_details(error: Exception) -> None:
    with make_client(BrokenRepository(error)) as broken:
        response = broken.post(URL, json=PAYMENT, headers=bearer(TOKEN_ONE))
    assert response.status_code == 503
    assert "detalle interno" not in response.text


def test_logs_have_actor_status_and_route_but_no_payment_data(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="gastos_mcp")
    client.post(URL, json=PAYMENT, headers=bearer(TOKEN_ONE))
    assert "actor=actor-uno estado=201 ruta=/api/v1/wallet" in caplog.text
    for secret in ("Comercio-Secreto", "7,39", "7.39", TOKEN_ONE):
        assert secret not in caplog.text


# --- autenticación cruzada ----------------------------------------------------------


@pytest.mark.parametrize("headers", [{}, bearer(MCP_TOKEN), bearer(TOKEN_ONE + "x")])
def test_the_wallet_api_only_accepts_actor_tokens(
    client: TestClient, repository: InMemoryWalletRepository, headers: dict[str, str]
) -> None:
    response = client.post(URL, json=PAYMENT, headers=headers)
    assert (response.status_code, response.content) == (401, b"")
    assert repository.read_payments() == []


@pytest.mark.parametrize("path", ["/mcp", "/nada", URL + "/"])
def test_an_actor_token_gives_no_access_to_anything_else(client: TestClient, path: str) -> None:
    assert client.post(path, json={}, headers=bearer(TOKEN_ONE)).status_code == 401


def test_without_actor_tokens_there_is_no_route() -> None:
    with make_client(InMemoryWalletRepository(), tokens={}) as plain:
        assert plain.post(URL, json=PAYMENT, headers=bearer(MCP_TOKEN)).status_code == 404
        assert plain.post(URL, json=PAYMENT, headers=bearer(TOKEN_ONE)).status_code == 401


# --- arranque -----------------------------------------------------------------------


def test_the_server_does_not_start_with_bad_actor_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_AUTH_TOKEN", MCP_TOKEN)
    monkeypatch.setenv("WALLET_TOKENS", "no es json")
    with pytest.raises(SystemExit, match="WALLET_TOKENS"):
        main(["--fake"])
