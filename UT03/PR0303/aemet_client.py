
from __future__ import annotations

import json
import logging
import re
from typing import Any

import requests

from config import obtener_config

logger = logging.getLogger(__name__)

URL_PREDICCION_PLAYA = "https://opendata.aemet.es/opendata/api/prediccion/especifica/playa/{id_playa}"
TIMEOUT_SEGUNDOS = 20
_PATRON_ID_PLAYA = re.compile(r"\d{7}")

_MOTIVOS_HTTP = {
    401: "API key no válida o caducada",
    404: "no hay datos para esta playa",
    429: "límite de peticiones de AEMET superado",
    500: "error interno de AEMET",
    503: "servicio de AEMET no disponible",
}


def _peticion(url: str, id_playa: str, paso: str, headers: dict | None = None) -> requests.Response | None:
    """GET con control de errores. Devuelve la respuesta si es 200, si no None (y un WARNING)."""
    try:
        respuesta = requests.get(url, headers=headers, timeout=TIMEOUT_SEGUNDOS)
    except requests.Timeout:
        logger.warning("Playa %s: timeout (%s s) en el %s.", id_playa, TIMEOUT_SEGUNDOS, paso)
        return None
    except requests.RequestException as exc:
        logger.warning("Playa %s: error de conexión en el %s (%s).", id_playa, paso, type(exc).__name__)
        return None

    if respuesta.status_code != 200:
        motivo = _MOTIVOS_HTTP.get(respuesta.status_code, "respuesta HTTP inesperada")
        logger.warning("Playa %s: HTTP %s en el %s (%s).", id_playa, respuesta.status_code, paso, motivo)
        return None
    return respuesta


def _decodificar_json(respuesta: requests.Response) -> Any:

    for codificacion in dict.fromkeys(filter(None, (respuesta.encoding, "utf-8", "ISO-8859-15"))):
        try:
            return json.loads(respuesta.content.decode(codificacion))
        except (UnicodeDecodeError, LookupError):
            continue
    raise ValueError("no se pudo decodificar la respuesta")


def obtener_prediccion_playa(id_playa: str, api_key: str | None = None) -> Any | None:
 
    id_playa = str(id_playa).strip()
    if not _PATRON_ID_PLAYA.fullmatch(id_playa):
        logger.warning("ID de playa no válido: %r (deben ser 7 dígitos).", id_playa)
        return None

    api_key = api_key or obtener_config().aemet_api_key
    
    cabeceras = {"api_key": api_key, "cache-control": "no-cache"}

    
    respuesta = _peticion(URL_PREDICCION_PLAYA.format(id_playa=id_playa), id_playa, "salto 1", cabeceras)
    if respuesta is None:
        return None
    try:
        indice = _decodificar_json(respuesta)
    except ValueError:
        logger.warning("Playa %s: la respuesta del salto 1 no es un JSON válido.", id_playa)
        return None

    if not isinstance(indice, dict):
        logger.warning("Playa %s: formato inesperado en el salto 1.", id_playa)
        return None

    
    estado = indice.get("estado")
    if estado is not None and str(estado) != "200":
        codigo = int(estado) if str(estado).isdigit() else None
        motivo = indice.get("descripcion") or _MOTIVOS_HTTP.get(codigo, "error de AEMET")
        logger.warning("Playa %s: AEMET devolvió estado %s (%s).", id_playa, estado, motivo)
        return None

    url_datos = indice.get("datos")
    if not url_datos:
        logger.warning("Playa %s: la respuesta del salto 1 no trae la URL de 'datos'.", id_playa)
        return None

    # --- Salto 2: descargar el JSON final ---
    respuesta = _peticion(url_datos, id_playa, "salto 2")
    if respuesta is None:
        return None
    try:
        prediccion = _decodificar_json(respuesta)
    except ValueError:
        logger.warning("Playa %s: el JSON final de AEMET no es válido.", id_playa)
        return None

    if not prediccion:
        logger.warning("Playa %s: AEMET devolvió una predicción vacía.", id_playa)
        return None
    return prediccion
