from __future__ import annotations
import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
RUTA_ENV = RAIZ_PROYECTO / ".env"

VARIABLES_REQUERIDAS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_DEFAULT_REGION",
    "S3_BUCKET_NAME",
    "AEMET_API_KEY",
)


class ConfigError(RuntimeError):


@dataclass(frozen=True)
class Config:


    aws_access_key_id: str = field(repr=False)
    aws_secret_access_key: str = field(repr=False)
    aws_session_token: str = field(repr=False)
    aws_default_region: str
    s3_bucket_name: str
    aemet_api_key: str = field(repr=False)


def _leer_variable(nombre: str) -> str:
    
    return os.getenv(nombre, "").strip().strip('"').strip("'")


def _avisar_si_env_no_ignorado() -> None:
    gitignore = RAIZ_PROYECTO / ".gitignore"
    if not gitignore.is_file():
        return
    lineas = {
        linea.strip()
        for linea in gitignore.read_text(encoding="utf-8", errors="ignore").splitlines()
    }
    if not lineas & {".env", "/.env", "*.env", ".env*"}:
        logger.warning(
            ".env no aparece en .gitignore: añádelo para no subir las credenciales al repositorio."
        )


def cargar_config(ruta_env: Path = RUTA_ENV) -> Config:
    if ruta_env.is_file():
    
        load_dotenv(ruta_env, override=True)
    else:
        logger.warning(
            "No se encuentra %s; se usarán las variables de entorno del sistema.", ruta_env
        )

    valores = {nombre: _leer_variable(nombre) for nombre in VARIABLES_REQUERIDAS}
    faltan = [nombre for nombre, valor in valores.items() if not valor]
    if faltan:
        raise ConfigError("Faltan variables en el .env: " + ", ".join(faltan))

    _avisar_si_env_no_ignorado()
    return Config(**{nombre.lower(): valor for nombre, valor in valores.items()})


@lru_cache(maxsize=1)
def obtener_config() -> Config:
    return cargar_config()
