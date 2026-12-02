from __future__ import annotations
import argparse
import logging
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd
from aemet_client import obtener_prediccion_playa
from config import RAIZ_PROYECTO, ConfigError, obtener_config
from s3_manager import (
    SOURCE_AEMET_API,
    SOURCE_AEMET_CATALOGO,
    SOURCE_MITECO,
    construir_clave_prediccion,
    crear_cliente_s3,
    subir_desde_memoria,
    subir_fichero,
)

DIR_DATOS = RAIZ_PROYECTO / "data"
CSV_PLAYAS = DIR_DATOS / "playas.csv"
CSV_PLAYAS_CODIGOS = DIR_DATOS / "playas_codigos.csv"

CLAVE_S3_PLAYAS = "miteco/playas/v1/playas.csv"
CLAVE_S3_PLAYAS_CODIGOS = "aemet/playas_codigos/v1/playas_codigos.csv"
PREFIJO_S3_PREDICCIONES = "aemet/prediccion_playas"   

PROVINCIA_POR_DEFECTO = "Asturias"
MAX_PLAYAS = 15
PAUSA_ENTRE_PETICIONES = 1.0   
logger = logging.getLogger("main")


def configurar_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)-12s | %(message)s",
        datefmt="%H:%M:%S",
    )
    
    for nombre in ("botocore", "boto3", "s3transfer", "urllib3"):
        logging.getLogger(nombre).setLevel(logging.WARNING)


def normalizar_texto(texto: object) -> str:
    
    texto = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", texto).strip().lower()


def normalizar_codigo(valor: object, longitud: int) -> str | None:
    
    if valor is None or pd.isna(valor):
        return None
    texto = str(valor).strip()
    if re.fullmatch(r"\d+\.0+", texto):          # 3016.0 -> 3016
        texto = texto.split(".")[0]
    digitos = re.sub(r"\D", "", texto)
    if longitud == 5 and len(digitos) == 6:        # INE con dígito de control
        digitos = digitos[:5]
    if not digitos or len(digitos) > longitud:
        return None
    return digitos.zfill(longitud)


def _clave_columna(nombre: str) -> str:
    
    return re.sub(r"[^a-z0-9]+", "_", normalizar_texto(nombre).lstrip("﻿")).strip("_")


def _detectar_separador(ruta: Path, codificacion: str) -> str:
    with open(ruta, encoding=codificacion) as fichero:
        cabecera = fichero.readline()
    return max((";", ",", "\t", "|"), key=cabecera.count)


def leer_csv(ruta: Path, columnas: dict[str, str]) -> pd.DataFrame:
    
    for codificacion in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            separador = _detectar_separador(ruta, codificacion)
            df = pd.read_csv(ruta, sep=separador, dtype=str, encoding=codificacion)
        except UnicodeDecodeError:
            continue

        claves = {_clave_columna(col): col for col in df.columns}
        renombrar = {}
        for canonica, prefijo in columnas.items():
            encontrada = next((orig for clave, orig in claves.items() if clave.startswith(prefijo)), None)
            if encontrada:
                renombrar[encontrada] = canonica
        if len(renombrar) == len(columnas):
            logger.info(
                "Leído %s: %d filas (codificación %s, separador %r)",
                ruta.name, len(df), codificacion, separador,
            )
            return df.rename(columns=renombrar)

    raise ValueError(
        f"{ruta.name}: no se encuentran las columnas {list(columnas)}. "
        f"Columnas disponibles: {list(df.columns)}"
    )



def obtener_municipios_provincia(ruta_playas: Path, provincia: str) -> list[str]:
    
    df = leer_csv(ruta_playas, {"Provincia": "provincia", "Código_IN": "codigo_in"})

    provincias = df["Provincia"].map(normalizar_texto)
    objetivo = normalizar_texto(provincia)
    filtro = provincias == objetivo
    if not filtro.any():
        # Por si en el CSV viene con doble nombre, p. ej. "Alicante/Alacant"
        filtro = provincias.str.contains(re.escape(objetivo), na=False)
    if not filtro.any():
        disponibles = ", ".join(sorted(df["Provincia"].dropna().unique()))
        raise ValueError(f"No hay playas de '{provincia}' en {ruta_playas.name}. Provincias: {disponibles}")

    df_provincia = df[filtro]
    codigos = df_provincia["Código_IN"].map(lambda v: normalizar_codigo(v, 5)).dropna()
    municipios = sorted(codigos.unique())
    logger.info(
        "Provincia '%s': %d playas en MITECO, %d municipios costeros distintos",
        df_provincia["Provincia"].iloc[0], len(df_provincia), len(municipios),
    )
    return municipios


def obtener_playas_aemet(ruta_codigos: Path, municipios: list[str], maximo: int) -> list[tuple[str, str]]:
    """Paso 3: [(ID_PLAYA, nombre)] de las playas AEMET de esos municipios (como mucho `maximo`)."""
    df = leer_csv(ruta_codigos, {"ID_PLAYA": "id_playa", "ID_MUNICIPIO": "id_municipio"})
    columna_nombre = next((c for c in df.columns if _clave_columna(c).startswith("nombre_playa")), None)

    df["ID_MUNICIPIO"] = df["ID_MUNICIPIO"].map(lambda v: normalizar_codigo(v, 5))
    df["ID_PLAYA"] = df["ID_PLAYA"].map(lambda v: normalizar_codigo(v, 7))
    seleccion = (
        df[df["ID_MUNICIPIO"].isin(municipios) & df["ID_PLAYA"].notna()]
        .drop_duplicates(subset="ID_PLAYA")
        .sort_values("ID_PLAYA")
    )
    total = len(seleccion)
    seleccion = seleccion.head(maximo)
    logger.info(
        "Catálogo AEMET: %d playas en esos municipios; se procesarán %d (máximo %d)",
        total, len(seleccion), maximo,
    )

    nombres = seleccion[columna_nombre].fillna("") if columna_nombre else [""] * len(seleccion)
    return list(zip(seleccion["ID_PLAYA"], nombres))


def mostrar_resumen(provincia: str, csv_subidos: list[str], json_subidos: list[str],
                    playas_fallidas: list[str], total_playas: int, inicio: float, bucket: str) -> None:
    """Paso 5: resumen final de lo que se ha subido."""
    linea = "=" * 70
    logger.info(linea)
    logger.info("RESUMEN DE LA INGESTA - provincia: %s", provincia)
    logger.info(linea)
    logger.info("CSV subidos: %d/2", len(csv_subidos))
    for clave in csv_subidos:
        logger.info("   s3://%s/%s", bucket, clave)
    logger.info("JSON de predicción subidos: %d/%d", len(json_subidos), total_playas)
    for clave in json_subidos:
        logger.info("   s3://%s/%s", bucket, clave)
    if playas_fallidas:
        logger.warning("Playas sin predicción (%d): %s", len(playas_fallidas), ", ".join(playas_fallidas))
    logger.info("Total de objetos subidos: %d | Duración: %.1f s",
                len(csv_subidos) + len(json_subidos), time.perf_counter() - inicio)
    logger.info(linea)



def parsear_argumentos(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ingesta bronce: playas MITECO + predicción AEMET -> S3")
    parser.add_argument("--provincia", default=PROVINCIA_POR_DEFECTO,
                        help=f"provincia costera a procesar (por defecto: {PROVINCIA_POR_DEFECTO})")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    configurar_logging()
    args = parsear_argumentos(argv)
    inicio = time.perf_counter()
    logger.info("Inicio del pipeline de ingesta (provincia: %s)", args.provincia)

    try:
        config = obtener_config()
    except ConfigError as exc:
        logger.critical("%s", exc)
        return 1

    for ruta in (CSV_PLAYAS, CSV_PLAYAS_CODIGOS):
        if not ruta.is_file():
            logger.critical("No se encuentra %s", ruta)
            return 1

    cliente = crear_cliente_s3(config)
    logger.info("Bucket de destino: %s (región %s)", config.s3_bucket_name, config.aws_default_region)

   
    logger.info("[Paso 1/4] Subiendo ficheros CSV de referencia")
    csv_subidos = []
    for ruta, clave, source in (
        (CSV_PLAYAS, CLAVE_S3_PLAYAS, SOURCE_MITECO),
        (CSV_PLAYAS_CODIGOS, CLAVE_S3_PLAYAS_CODIGOS, SOURCE_AEMET_CATALOGO),
    ):
        if subir_fichero(ruta, clave, source, cliente=cliente, bucket=config.s3_bucket_name):
            csv_subidos.append(clave)

    
    try:
        logger.info("[Paso 2/4] Obteniendo municipios costeros de %s", args.provincia)
        municipios = obtener_municipios_provincia(CSV_PLAYAS, args.provincia)
        logger.info("[Paso 3/4] Cruzando con el catálogo de playas de AEMET")
        playas = obtener_playas_aemet(CSV_PLAYAS_CODIGOS, municipios, MAX_PLAYAS)
    except ValueError as exc:
        logger.critical("%s", exc)
        return 1

    if not playas:
        logger.critical("Ninguna playa del catálogo AEMET coincide con los municipios de %s", args.provincia)
        return 1

   
    logger.info("[Paso 4/4] Descargando predicciones de %d playas", len(playas))
    json_subidos, playas_fallidas = [], []
    for numero, (id_playa, nombre) in enumerate(playas, start=1):
        logger.info("(%d/%d) Playa %s %s", numero, len(playas), id_playa, f"- {nombre}" if nombre else "")
        prediccion = obtener_prediccion_playa(id_playa, api_key=config.aemet_api_key)

        if prediccion is None:
            playas_fallidas.append(id_playa)
        else:
            ahora = datetime.now(timezone.utc)   # mismo instante para la clave y el metadato
            clave = construir_clave_prediccion(id_playa, ahora, PREFIJO_S3_PREDICCIONES)
            if subir_desde_memoria(prediccion, clave, SOURCE_AEMET_API,
                                   cliente=cliente, bucket=config.s3_bucket_name, momento=ahora):
                json_subidos.append(clave)
            else:
                playas_fallidas.append(id_playa)

        if numero < len(playas):
            time.sleep(PAUSA_ENTRE_PETICIONES)

    mostrar_resumen(args.provincia, csv_subidos, json_subidos, playas_fallidas,
                    len(playas), inicio, config.s3_bucket_name)
    return 0 if json_subidos else 1


if __name__ == "__main__":
    sys.exit(main())
