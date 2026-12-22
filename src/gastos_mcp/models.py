"""Modelos de datos del MCP de Gastos.

Una fila de la hoja es un ítem de un ticket. Los mismos modelos validan lo que
Claude envía y describen lo que el servidor devuelve.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
)

MAX_ITEMS_PER_RECEIPT = 100
# Filas que devuelve search_prices si no se indica `limit` (lo usan el servicio y la herramienta).
DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 50

# Tipos reutilizados en la firma de las herramientas y en el servicio: así la
# validación vive en un solo sitio.
InvoiceNumber = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=60),
    Field(description="Número de factura/ticket tal como figura, como texto (conserva ceros a la izquierda)."),
]
Merchant = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
    Field(description="Comercio tal como figura en el ticket."),
]


class ReceiptItem(BaseModel):
    """Un ítem del ticket tal como se escribirá en la hoja."""

    item_name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
        Field(description="Nombre del ítem transcrito textualmente del ticket, sin normalizar ni añadir cantidades."),
    ]
    category: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=60),
        Field(description="Categoría genérica en español (Leche, Huevos...). Reutiliza las de list_categories."),
    ]
    unit_price: Annotated[
        float,
        Field(
            ge=0,
            le=10000,
            description="Precio unitario pagado (descuento aplicado), sin símbolo de moneda. "
            "En productos al peso, el precio por kg.",
        ),
    ]
    total_price: Annotated[
        float,
        Field(
            ge=0,
            le=10000,
            description="Importe de la línea tal como lo imprime el ticket (descuento de línea aplicado), "
            "sin símbolo de moneda. Cópialo del ticket, no lo calcules.",
        ),
    ]

    @field_validator("unit_price", "total_price")
    @classmethod
    def _at_most_two_decimals(cls, value: float) -> float:
        """Los tickets están en euros: más de dos decimales indica un error de lectura."""
        if abs(value * 100 - round(value * 100)) > 1e-6:
            raise ValueError("el precio debe tener como máximo 2 decimales")
        return value


class SheetRow(BaseModel):
    """Una fila de la hoja (columnas A a I)."""

    row_number: int | None = Field(default=None, description="Número de fila en la hoja (solo en filas leídas).")
    invoice_number: str = Field(default="", description="Vacío en los registros anteriores a la estructura nueva.")
    purchase_date: date | None = Field(default=None, description="None si la celda no tiene una fecha interpretable.")
    merchant: str = ""
    item_name: str = ""
    category: str = Field(default="", description="Vacía si todavía no se ha clasificado.")
    pack: float | None = Field(default=None, description="Columna F: unidades por paquete.")
    description: str = Field(default="", description="Columna G: descripción.")
    unit_price: float | None = Field(default=None, description="Precio unitario en euros.")
    total_price: float | None = Field(
        default=None, description="Columna I: importe de la línea del ticket; None en filas anteriores a esta columna."
    )


class ReceiptMatch(BaseModel):
    """Ticket ya registrado que coincide por número de factura y comercio."""

    purchase_date: date | None
    merchant: str
    item_count: int
    first_row: int | None


class CheckResult(BaseModel):
    """Resultado de comprobar si un ticket ya está registrado."""

    exists: bool
    matches: list[ReceiptMatch]


class SearchResult(BaseModel):
    """Resultado de una búsqueda de precios, de más reciente a más antiguo."""

    total_matches: int = Field(
        description="Coincidencias totales (con latest_per_merchant, comercios distintos); "
        "si es mayor que las filas devueltas, se truncó."
    )
    rows: list[SheetRow]


class CategoryCount(BaseModel):
    """Categoría existente y número de filas que la usan."""

    name: str
    count: int


class AppendResult(BaseModel):
    """Resultado de escribir un ticket."""

    rows_written: int
    updated_range: str
    new_categories: list[str] = Field(description="Categorías que no existían antes de esta escritura.")
    rows: list[SheetRow] = Field(description="Filas escritas, con la categoría final aplicada.")


class WalletPayment(BaseModel):
    """Pago que envía el atajo de iOS. El actor no está aquí: sale del token."""

    timestamp: AwareDatetime
    merchant: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    amount: StrictStr | StrictInt | StrictFloat | None = None
    card: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""

    @field_validator("timestamp", mode="before")
    @classmethod
    def _timestamp_is_text(cls, value: object) -> object:
        """Solo ISO 8601: Pydantic aceptaría también un número como tiempo Unix."""
        if not isinstance(value, str) or "-" not in value:
            raise ValueError("timestamp debe ser una fecha y hora ISO 8601 con desfase")
        return value

    @field_validator("merchant", "card", "name", mode="before")
    @classmethod
    def _null_is_empty(cls, value: object) -> object:
        """Un null del atajo equivale a un campo vacío."""
        return "" if value is None else value


class WalletRow(BaseModel):
    """Una fila de la pestaña de pagos de Wallet (columnas A a I)."""

    row_number: int | None = None
    payment_date: date | None = None
    payment_time: time | None = None
    actor: str = ""
    merchant: str = ""
    amount: float | None = None
    card: str = ""
    classification: str = ""
    original_amount: str = ""
    review: str = ""

    @property
    def moment(self) -> datetime | None:
        """Fecha y hora juntas; None si falta alguna."""
        if self.payment_date is None or self.payment_time is None:
            return None
        return datetime.combine(self.payment_date, self.payment_time)
