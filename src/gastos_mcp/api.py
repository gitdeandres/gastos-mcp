"""API HTTP para registrar pagos de Wallet desde un atajo de iOS.

Solo traduce entre HTTP y `WalletService`. La autenticación la hace el middleware (módulo `auth`),
que deja el actor en el `scope`. En el log van actor, estado y ruta; nunca token, comercio ni importe.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable

import httplib2
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gastos_mcp.auth import ACTOR_SCOPE_KEY, WALLET_PATH
from gastos_mcp.models import WalletPayment
from gastos_mcp.repository import SheetsError
from gastos_mcp.wallet import EmptyPaymentError, PaymentResult, WalletService

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 4096


async def _read_body(request: Request) -> bytes | None:
    """Cuerpo de la petición; None si supera el límite, sin terminar de leerlo."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return None
    return bytes(body)


def _message(result: PaymentResult) -> str:
    """Texto breve para la notificación del teléfono."""
    if result.duplicate:
        return "Este pago ya estaba registrado."
    row = result.row
    amount = row.original_amount if row.amount is None else f"{row.amount:.2f} €".replace(".", ",")
    detail = " · ".join(part for part in (row.merchant, amount, row.classification) if part)
    review = f" (revisar: {row.review})" if row.review else ""
    return f"Registrado: {detail}{review}"


def wallet_endpoint(service: WalletService) -> Callable[[Request], Awaitable[Response]]:
    """Crea el manejador de `POST /api/v1/wallet` sobre el servicio dado."""

    async def register_wallet_payment(request: Request) -> Response:
        """Valida el cuerpo, registra el pago del actor del token y responde en JSON."""
        actor = request.scope[ACTOR_SCOPE_KEY]

        def reply(code: int, status: str, message: str) -> Response:
            logger.info("actor=%s estado=%d ruta=%s", actor, code, WALLET_PATH)
            return JSONResponse({"ok": code < 300, "status": status, "message": message}, status_code=code)

        body = await _read_body(request)
        if body is None:
            return reply(413, "too_large", "La petición es demasiado grande.")
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return reply(400, "bad_json", "El cuerpo no es un JSON válido.")
        try:
            payment = WalletPayment.model_validate(data)
        except ValidationError as error:
            # Solo los nombres de los campos: el detalle de Pydantic repite los valores.
            fields = sorted({str(item["loc"][0]) for item in error.errors() if item["loc"]})
            return reply(422, "invalid", f"Datos no válidos: {', '.join(fields) or 'se esperaba un objeto JSON'}.")
        try:
            # El cliente de Google es bloqueante: fuera del bucle de eventos.
            result = await run_in_threadpool(service.register_payment, actor, payment)
        except EmptyPaymentError as error:
            return reply(422, "invalid", str(error))
        except (SheetsError, OSError, httplib2.HttpLib2Error) as error:
            logger.error("fallo de Sheets en la API de Wallet: %s", error)
            return reply(503, "unavailable", "No se ha podido escribir en la hoja. Inténtalo más tarde.")
        if result.duplicate:
            return reply(200, "duplicate", _message(result))
        return reply(201, "created", _message(result))

    return register_wallet_payment
