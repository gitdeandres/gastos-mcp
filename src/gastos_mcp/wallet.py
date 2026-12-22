"""Reglas de los pagos de Wallet: importe, duplicados y clasificación sugerida.

Principio: no perder pagos. Lo que no se entiende se escribe igual y se marca en la columna "Revisar".
"""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta

from gastos_mcp.models import WalletPayment, WalletRow
from gastos_mcp.repository import WalletRepository
from gastos_mcp.service import normalize

FLAG_UNPARSED_AMOUNT = "importe no interpretado"
FLAG_NOT_POSITIVE = "importe cero o negativo"
FLAG_POSSIBLE_DUPLICATE = "posible duplicado"
FLAG_EMPTY_MERCHANT = "comercio vacío"
FLAG_SUGGESTED = "clasificación sugerida"
DUPLICATE_WINDOW = timedelta(seconds=90)

# Solo el euro se descarta: cualquier otra letra o símbolo indica otra moneda o un texto ilegible.
_EURO = re.compile(r"€|(?<![a-z])eur(?:os?)?(?![a-z])", re.IGNORECASE)
# Con coma decimal, los puntos solo valen como separadores de miles bien agrupados.
_WITH_COMMA = re.compile(r"-?(?:[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+),[0-9]{1,2}")
# Sin coma, un punto es decimal con 1 o 2 cifras detrás; con 3 ("1.234") es ambiguo.
_WITHOUT_COMMA = re.compile(r"-?[0-9]+(?:\.[0-9]{1,2})?")


class EmptyPaymentError(ValueError):
    """La petición no trae comercio ni importe: no es un pago registrable."""


@dataclass(frozen=True)
class PaymentResult:
    """Fila resultante de registrar un pago; en un duplicado, la que ya existía."""

    duplicate: bool
    row: WalletRow


def parse_amount(raw: str | int | float | None) -> float | None:
    """Importe en euros; None si falta, es ambiguo, está en otra moneda o es ilegible."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        try:
            value = float(raw)
        except OverflowError:
            return None
        return value if math.isfinite(value) else None
    # `split` también elimina los espacios de no separación.
    text = "".join(_EURO.sub("", raw).split()).replace("\N{MINUS SIGN}", "-")
    if "," in text:
        if not _WITH_COMMA.fullmatch(text):
            return None
        text = text.replace(".", "").replace(",", ".")
    elif not _WITHOUT_COMMA.fullmatch(text):
        return None
    value = float(text)
    return value if math.isfinite(value) else None


def _is_resend(row: WalletRow, new: WalletRow) -> bool:
    """Mismo actor, momento, comercio, importe y tarjeta: es el mismo envío repetido."""
    return row.moment == new.moment and _same_payment(row, new)


def _same_payment(row: WalletRow, new: WalletRow) -> bool:
    """Mismo actor, comercio, importe y tarjeta; sin importe interpretado se compara el texto original."""
    return (
        row.actor == new.actor
        and row.merchant == new.merchant
        and row.card == new.card
        and row.amount == new.amount
        and (new.amount is not None or row.original_amount == new.original_amount)
    )


def _is_close(row: WalletRow, new: WalletRow) -> bool:
    """True si los dos pagos están separados menos de 90 s."""
    if row.moment is None or new.moment is None:
        return False
    return abs(row.moment - new.moment) < DUPLICATE_WINDOW


def _suggest_classification(rows: Sequence[WalletRow], merchant: str) -> str:
    """Última clasificación revisada del mismo comercio (igualdad normalizada, no contención)."""
    key = normalize(merchant)
    if not key:
        return ""
    # Las sugerencias sin revisar no cuentan: así un error no se propaga.
    history = [
        row
        for row in rows
        if row.classification and normalize(row.merchant) == key and FLAG_SUGGESTED not in row.review.casefold()
    ]
    if not history:
        return ""
    latest = max(
        history,
        key=lambda row: (row.payment_date or date.min, row.payment_time or time.min, row.row_number or 0),
    )
    return latest.classification


class WalletService:
    """Registro de pagos de Wallet en su pestaña."""

    def __init__(self, repository: WalletRepository) -> None:
        self._repository = repository
        # Candado propio: la detección de duplicados y la escritura deben ser atómicas. Solo vale con una instancia.
        self._lock = threading.Lock()

    def register_payment(self, actor: str, payment: WalletPayment) -> PaymentResult:
        """Añade el pago del actor, salvo que sea el reenvío exacto de uno ya escrito."""
        original = "" if payment.amount is None else str(payment.amount).strip()
        merchant = payment.merchant or payment.name
        if not merchant and not original:
            raise EmptyPaymentError("El pago no trae comercio ni importe.")
        amount = parse_amount(payment.amount)
        # La fecha y la hora son las del teléfono, tal cual: se descarta el desfase sin convertir.
        local = payment.timestamp.replace(tzinfo=None, microsecond=0)
        new = WalletRow(
            payment_date=local.date(),
            payment_time=local.time(),
            actor=actor,
            merchant=merchant,
            amount=amount,
            card=payment.card,
            original_amount=original,
        )

        with self._lock:
            rows = self._repository.read_payments()
            for row in rows:
                if _is_resend(row, new):
                    return PaymentResult(duplicate=True, row=row)

            flags = []
            if amount is None:
                flags.append(FLAG_UNPARSED_AMOUNT)
            elif amount <= 0:
                flags.append(FLAG_NOT_POSITIVE)
            if any(_same_payment(row, new) and _is_close(row, new) for row in rows):
                flags.append(FLAG_POSSIBLE_DUPLICATE)
            if not payment.merchant:
                flags.append(FLAG_EMPTY_MERCHANT)
            new.classification = _suggest_classification(rows, merchant)
            if new.classification:
                flags.append(FLAG_SUGGESTED)
            new.review = "; ".join(flags)
            self._repository.append_payment(new)
        return PaymentResult(duplicate=False, row=new)
