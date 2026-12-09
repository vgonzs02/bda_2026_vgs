from __future__ import annotations
import json
import logging
import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import boto3
from boto3.exceptions import S3UploadFailedError
from botocore.exceptions import BotoCoreError, ClientError
from config import Config, obtener_config

logger = logging.getLogger(__name__)


SOURCE_MITECO = "MITECO_OpenData"          # playas.csv
SOURCE_AEMET_CATALOGO = "AEMET_Catalogo"   # playas_codigos.csv
SOURCE_AEMET_API = "AEMET_API"             # JSON diarios de predicción
FUENTES_VALIDAS = frozenset({SOURCE_MITECO, SOURCE_AEMET_CATALOGO, SOURCE_AEMET_API})

FORMATO_TIMESTAMP = "%Y-%m-%dT%H:%M:%SZ"   # ISO 8601 en UTC


def crear_cliente_s3(config: Config | None = None):
    
    config = config or obtener_config()
    return boto3.client(
        "s3",
        aws_access_key_id=config.aws_access_key_id,
        aws_secret_access_key=config.aws_secret_access_key,
        aws_session_token=config.aws_session_token,
        region_name=config.aws_default_region,
    )


def timestamp_ingesta(momento: datetime | None = None) -> str:
    
    momento = momento or datetime.now(timezone.utc)
    return momento.astimezone(timezone.utc).strftime(FORMATO_TIMESTAMP)


def construir_metadatos(source: str, momento: datetime | None = None) -> dict[str, str]:
    
    if source not in FUENTES_VALIDAS:
        raise ValueError(f"source no válido: {source!r}. Valores permitidos: {sorted(FUENTES_VALIDAS)}")
    return {"source": source, "ingestion_timestamp": timestamp_ingesta(momento)}


def construir_clave_prediccion(id_playa: str, momento: datetime | None = None, prefijo: str = "") -> str:
    
    momento = (momento or datetime.now(timezone.utc)).astimezone(timezone.utc)
    particion = f"year={momento:%Y}/month={momento:%m}/day={momento:%d}"
    nombre = f"pred_playa_{id_playa}_{momento:%H%M%S}.json"
    return "/".join(parte for parte in (prefijo.strip("/"), particion, nombre) if parte)


def subir_fichero(
    ruta_local: str | Path,
    clave_s3: str,
    source: str,
    *,
    cliente=None,
    bucket: str | None = None,
    momento: datetime | None = None,
) -> bool:
    
    ruta = Path(ruta_local)
    if not ruta.is_file():
        logger.error("No existe el fichero local %s", ruta)
        return False

    cliente = cliente or crear_cliente_s3()
    bucket = bucket or obtener_config().s3_bucket_name
    metadatos = construir_metadatos(source, momento)
    tipo = mimetypes.guess_type(ruta.name)[0] or "application/octet-stream"

    try:
        
        cliente.upload_file(
            str(ruta),
            bucket,
            clave_s3,
            ExtraArgs={"Metadata": metadatos, "ContentType": tipo},
        )
    except (ClientError, BotoCoreError, S3UploadFailedError) as exc:
        logger.error("Error al subir %s a s3://%s/%s: %s", ruta.name, bucket, clave_s3, exc)
        return False

    logger.info(
        "Subido %s -> s3://%s/%s [source=%s, ingestion_timestamp=%s]",
        ruta.name, bucket, clave_s3, metadatos["source"], metadatos["ingestion_timestamp"],
    )
    return True


def subir_desde_memoria(
    datos: Any,
    clave_s3: str,
    source: str,
    *,
    cliente=None,
    bucket: str | None = None,
    momento: datetime | None = None,
    content_type: str = "application/json",
) -> bool:
    if isinstance(datos, (dict, list)):
        cuerpo = json.dumps(datos, ensure_ascii=False, indent=2).encode("utf-8")
    elif isinstance(datos, str):
        cuerpo = datos.encode("utf-8")
    elif isinstance(datos, (bytes, bytearray)):
        cuerpo = bytes(datos)
    else:
        logger.error("Tipo de datos no soportado para subir a S3: %s", type(datos).__name__)
        return False

    cliente = cliente or crear_cliente_s3()
    bucket = bucket or obtener_config().s3_bucket_name
    metadatos = construir_metadatos(source, momento)

    try:
        cliente.put_object(
            Bucket=bucket,
            Key=clave_s3,
            Body=cuerpo,
            ContentType=content_type,
            Metadata=metadatos,
        )
    except (ClientError, BotoCoreError) as exc:
        logger.error("Error al volcar datos en s3://%s/%s: %s", bucket, clave_s3, exc)
        return False

    logger.info(
        "Volcado desde memoria -> s3://%s/%s (%d bytes) [source=%s, ingestion_timestamp=%s]",
        bucket, clave_s3, len(cuerpo), metadatos["source"], metadatos["ingestion_timestamp"],
    )
    return True
