"""Autenticación del servidor con tokens estáticos por cabecera.

La API de Wallet (`WALLET_PATH`) solo acepta los tokens de actor (`WALLET_TOKENS`, uno por
teléfono) y el resto de rutas solo el token MCP: un teléfono perdido no da acceso al MCP.

Claude envía en cada petición la cabecera `authorization: Bearer <token>`, configurada
a mano en el conector (modo "Sin inicio de sesión"). Aquí se comprueba con un
middleware ASGI puro que envuelve toda la app HTTP del SDK:

- Mira solo las cabeceras: rechaza antes de leer el cuerpo y antes de que el SDK
  procese nada (ni JSON-RPC ni sesión).
- Responde 401 sin cuerpo ni `WWW-Authenticate`: no da pistas y no invita al cliente a
  iniciar un flujo OAuth que este servidor no tiene.
- Compara con `hmac.compare_digest` (tiempo constante) y nunca registra el token.

No se usa el `token_verifier` del SDK porque está pensado para un servidor de recursos
OAuth: exige `AuthSettings.issuer_url` y responde con `WWW-Authenticate: Bearer error=...`.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import string
from collections.abc import Mapping

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

TOKEN_ENV_VAR = "MCP_AUTH_TOKEN"
WALLET_TOKENS_ENV_VAR = "WALLET_TOKENS"
WALLET_PATH = "/api/v1/wallet"
# Clave del `scope` ASGI en la que se entrega a la ruta el actor identificado por su token.
ACTOR_SCOPE_KEY = "wallet_actor"
MAX_ACTOR_LENGTH = 60
# `secrets.token_urlsafe(32)` (256 bits) produce 43 caracteres. Un token más corto es
# casi seguro un error de configuración (valor vacío, recortado o de prueba).
MIN_TOKEN_LENGTH = 43
# Caracteres válidos en un valor de cabecera sin ambigüedades (base64url y similares).
_ALLOWED_TOKEN_CHARS = frozenset(string.ascii_letters + string.digits + "-_.~+/=")


class AuthConfigError(Exception):
    """El token no está configurado o no es válido. El mensaje nunca incluye el token."""


def load_token(environ: Mapping[str, str] | None = None) -> str:
    """Lee el token de `MCP_AUTH_TOKEN` y lo valida; falla al arrancar si falta o es débil.

    En Cloud Run la variable la rellena Secret Manager (`--set-secrets`) al iniciar la
    instancia. Se recortan espacios y saltos de línea finales: un secreto creado con
    `echo` sin `-n` acaba en "\\n" y, sin recortar, ninguna petición pasaría.
    """
    source = os.environ if environ is None else environ
    token = source.get(TOKEN_ENV_VAR, "").strip()
    if not token:
        raise AuthConfigError(f"Falta {TOKEN_ENV_VAR}: el servidor no arranca sin token.")
    _check_token(token, TOKEN_ENV_VAR)
    return token


def _check_token(token: str, label: str) -> None:
    """Rechaza un token corto o con caracteres inválidos; `label` identifica cuál sin revelarlo."""
    if len(token) < MIN_TOKEN_LENGTH:
        raise AuthConfigError(
            f"{label} es demasiado corto ({len(token)} caracteres, mínimo {MIN_TOKEN_LENGTH}). "
            'Genera uno con: python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )
    if not set(token) <= _ALLOWED_TOKEN_CHARS:
        raise AuthConfigError(f"{label} contiene caracteres no válidos para una cabecera HTTP.")


def load_wallet_tokens(mcp_token: str, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Lee `WALLET_TOKENS` (JSON `{"actor": "token"}`); vacío si la variable no existe.

    Los errores nombran la entrada por su posición, no por su clave: si alguien escribe el JSON al
    revés, la clave es un token.
    """
    source = os.environ if environ is None else environ
    raw = source.get(WALLET_TOKENS_ENV_VAR)
    if raw is None:
        return {}
    try:
        # Como lista de pares para detectar actores repetidos, que un dict descartaría en silencio.
        pairs = json.loads(raw, object_pairs_hook=lambda items: items)
    except (ValueError, RecursionError):
        # `from None`: la excepción original conserva el texto completo, con los tokens.
        raise AuthConfigError(f"{WALLET_TOKENS_ENV_VAR} no es un JSON válido.") from None
    if not raw.strip().startswith("{") or not pairs:
        raise AuthConfigError(f'{WALLET_TOKENS_ENV_VAR} debe ser un objeto JSON {{"actor": "token"}} no vacío.')

    tokens: dict[str, str] = {}
    used = {mcp_token}
    for position, (actor, token) in enumerate(pairs, start=1):
        label = f"El token de la entrada {position} de {WALLET_TOKENS_ENV_VAR}"
        actor = actor.strip()
        if not actor or len(actor) > MAX_ACTOR_LENGTH or actor in tokens:
            raise AuthConfigError(
                f"El actor de la entrada {position} de {WALLET_TOKENS_ENV_VAR} está vacío, repetido o es largo."
            )
        if not isinstance(token, str):
            raise AuthConfigError(f"{label} no es un texto.")
        _check_token(token, label)
        if token in used:
            raise AuthConfigError(f"{label} repite otro token de actor o el de {TOKEN_ENV_VAR}.")
        used.add(token)
        tokens[actor] = token
    return tokens


class BearerTokenMiddleware:
    """Middleware ASGI que exige `Authorization: Bearer <token>` en toda petición HTTP.

    Es ASGI puro (no `BaseHTTPMiddleware` de Starlette) para decidir con las cabeceras
    del `scope` sin tocar `receive`, es decir, sin leer el cuerpo de la petición.
    """

    def __init__(self, app: ASGIApp, token: str, wallet_tokens: Mapping[str, str] | None = None) -> None:
        self._app = app
        # Se compara en bytes: las cabeceras ASGI llegan como bytes.
        self._expected = token.encode("ascii")
        self._actors = [(actor, value.encode("ascii")) for actor, value in (wallet_tokens or {}).items()]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # `lifespan` (arranque y parada del gestor de sesiones del SDK) no es una petición.
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] == "http":
            authorized = self._authorize(scope)
            if authorized is not None:
                await self._app(authorized, receive, send)
                return
        if scope["type"] == "websocket":
            # El servidor no usa websockets; se cierra sin aceptar la conexión.
            await send({"type": "websocket.close", "code": 1008})
            return
        # Se registra el motivo genérico, la ruta y el método; nunca el valor de la cabecera.
        logger.warning("petición rechazada (401): %s %s", scope.get("method", "?"), scope.get("path", "?"))
        await send({"type": "http.response.start", "status": 401, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})

    def _authorize(self, scope: Scope) -> Scope | None:
        """El `scope` con el que continuar (con el actor, en la API de Wallet) o None si no está autorizada."""
        credentials = _bearer_credentials(scope)
        if credentials is None:
            return None
        # El actor lo decide solo el token: se descarta cualquier valor previo del `scope`.
        clean = {key: value for key, value in scope.items() if key != ACTOR_SCOPE_KEY}
        if self._actors and scope.get("path") == WALLET_PATH:
            actor = None
            # Se recorren todos, sin cortar al acertar, para no revelar por el tiempo cuál coincide.
            for name, expected in self._actors:
                if hmac.compare_digest(credentials, expected):
                    actor = name
            return None if actor is None else {**clean, ACTOR_SCOPE_KEY: actor}
        return clean if hmac.compare_digest(credentials, self._expected) else None


def _bearer_credentials(scope: Scope) -> bytes | None:
    """Credencial de la única cabecera `authorization` con esquema Bearer; None en cualquier otro caso."""
    values = [value for name, value in scope.get("headers", []) if name.lower() == b"authorization"]
    # Varias cabeceras `authorization` son ambiguas (cada capa podría leer una distinta).
    if len(values) != 1:
        return None
    scheme, _, credentials = values[0].strip().partition(b" ")
    # El esquema no distingue mayúsculas (RFC 9110, 11.1); el token sí.
    if scheme.lower() != b"bearer":
        return None
    return credentials.strip()
