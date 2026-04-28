#!/usr/bin/env python3
"""Upload SEIA data to core/docs backend APIs.

This script is intentionally independent from seia_scraper_s3.py and consumes the
artifacts produced by the scraper pipeline:
- analisis_observaciones_*.json (projects + observations)
- payload_embeddings_backend_*.json (documents + chunks + source_text for embeddings)
- seia_observaciones.xlsx (extra project metadata needed by core/projects)

Important backend constraints discovered from sea_backend-main:
- core/projects expects textual fields commune, region, project_type, regulation
- core/observations can use project_case_id
- core/observations supports answer and answer_ice
- docs/documents can use project_case_id
- docs/document-chunks requires document_id
- docs/document-chunk-embeddings requires chunk_id + source_text and is upsert-like

Project textual fields are resolved from analysis JSON and Excel metadata; no
foreign-key mapping files are required.

Flujo general del script:
1) Carga artefactos de entrada (analysis/embeddings/excel).
2) Asegura que exista cada proyecto en backend core.
3) Crea observaciones asociadas a cada proyecto.
4) Crea documentos, chunks y embeddings en backend docs.
5) Guarda estado local para evitar duplicados en ejecuciones futuras.
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import pandas as pd
import requests

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


DEFAULT_CORE_ROOT = "https://sea-core-zufg2.ondigitalocean.app/api/core/"
DEFAULT_DOCS_ROOT = "https://sea-core-zufg2.ondigitalocean.app/api/docs/"

# Mapea variantes en esp/ing de estado de proyecto al enum esperado por backend.
STATUS_MAP = {
    "aprobado": "approved",
    "rechazado": "rejected",
    "caducado": "expired",
    "desistido": "withdrawn",
    "no calificado": "not_qualified",
    "revocado": "revoked",
    "approved": "approved",
    "rejected": "rejected",
    "expired": "expired",
    "withdrawn": "withdrawn",
    "not_qualified": "not_qualified",
    "revoked": "revoked",
}


# --- Utilidades básicas de fecha, URL y lectura/escritura ---
def now_iso() -> str:
    """Devuelve el instante actual en UTC en formato ISO con sufijo Z.

    Se usa en reportes y metadatos de estado para dejar trazabilidad temporal.
    """
    # datetime.now(timezone.utc) fuerza reloj en UTC.
    # replace convierte '+00:00' a 'Z' (misma semantica, formato mas compacto).
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ensure_trailing_slash(url: str) -> str:
    """Garantiza slash final en una URL base.

    Es importante porque urljoin puede comportarse distinto cuando falta '/'.
    """
    # Limpia espacios y tolera None/valores vacios.
    text = str(url or "").strip()
    if not text:
        # Si no hay URL, devuelve cadena vacia para que capas superiores decidan.
        return ""
    # Si ya trae slash final se mantiene; si no, se agrega.
    return text if text.endswith("/") else text + "/"


def absolutize_url(url: str, base_root: str) -> str:
    """Convierte rutas relativas o absolutas "inconsistentes" en URL absoluta valida.

    Casos que cubre:
    - URL ya absoluta: la retorna, salvo ajuste de esquema http/https.
    - Ruta absoluta '/api/...': la monta con host de base_root.
    - Ruta relativa 'projects/': usa urljoin contra base_root.
    """
    # Normaliza entrada para evitar errores por None o espacios.
    text = str(url or "").strip()
    if not text:
        return ""

    # Si ya es absoluta, solo se revisa si hay que corregir el esquema.
    if text.startswith("http://") or text.startswith("https://"):
        parsed_target = urlparse(text)
        parsed_base = urlparse(base_root)
        # Some API roots return absolute links with http while the configured root is https.
        # Reuse the configured scheme when host matches to avoid 301 POST->GET redirects.
        if (
            parsed_base.scheme
            and parsed_base.netloc
            and parsed_target.netloc == parsed_base.netloc
            and parsed_target.scheme != parsed_base.scheme
        ):
            # Evita redirecciones 301/302 que a veces convierten POST en GET.
            return parsed_target._replace(scheme=parsed_base.scheme).geturl()
        return text

    # Si la URL venia como path absoluto, se concatena con esquema+host del root.
    parsed = urlparse(base_root)
    if text.startswith("/"):
        return f"{parsed.scheme}://{parsed.netloc}{text}"

    # Caso normal: path relativo (ej: 'projects/').
    return urljoin(base_root, text)


def read_json(path: Path, default: Any) -> Any:
    """Lee JSON desde disco y aplica fallback seguro ante errores.

    Esto evita cortar la ejecucion por archivos ausentes o contenido invalido.
    """
    # Si el archivo no existe, retorna el valor por defecto.
    if not path.exists():
        return default
    try:
        # Lee UTF-8 explicito para evitar problemas de codificacion.
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        # No levanta excepcion: mantiene flujo resiliente.
        return default


def write_json(path: Path, payload: Any) -> None:
    """Escribe JSON legible en disco asegurando directorio destino."""
    # Crea directorio padre si no existe.
    path.parent.mkdir(parents=True, exist_ok=True)
    # ensure_ascii=False permite conservar texto en espanol correctamente.
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def perf_now() -> float:
    """Devuelve timestamp de alta resolución para medir duraciones."""
    return time.perf_counter()


def format_duration(seconds: float) -> str:
    """Formatea segundos en una representación humana compacta."""
    value = max(float(seconds), 0.0)
    if value < 1.0:
        return f"{value * 1000:.0f}ms"
    if value < 60.0:
        return f"{value:.2f}s"
    minutes, secs = divmod(value, 60.0)
    if minutes < 60.0:
        return f"{int(minutes)}m {secs:.1f}s"
    hours, minutes = divmod(minutes, 60.0)
    return f"{int(hours)}h {int(minutes)}m {secs:.0f}s"


def format_rate(count: int, seconds: float, unit: str) -> str:
    """Formatea velocidad promedio por unidad."""
    elapsed = max(float(seconds), 0.0)
    if elapsed <= 0:
        return f"0 {unit}/s"
    return f"{count / elapsed:.2f} {unit}/s"


def keep_top_slowest(entries: list[dict[str, Any]], record: dict[str, Any], limit: int = 12) -> None:
    """Mantiene un top de elementos más lentos basado en elapsed_seconds."""
    entries.append(record)
    entries.sort(key=lambda item: float(item.get("elapsed_seconds", 0.0)), reverse=True)
    if len(entries) > limit:
        del entries[limit:]


class StdoutTee:
    """Duplica salida de print a consola y archivo de texto."""

    def __init__(self, *streams: Any):
        self.streams = [stream for stream in streams if stream is not None]

    def write(self, data: str) -> int:
        for stream in self.streams:
            stream.write(data)
        return len(data)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()

    def isatty(self) -> bool:
        for stream in self.streams:
            try:
                if bool(stream.isatty()):
                    return True
            except Exception:
                pass
        return False


# --- Normalización de texto/tipos para robustecer payloads ---
def norm_token(value: Any) -> str:
    """Normaliza texto para comparaciones flexibles de etiquetas/campos.

    Ejemplo: 'Fecha Informacion' -> 'fechainformacion'.
    """
    # NFKD separa letras de acentos para luego remover marcas diacriticas.
    text = unicodedata.normalize("NFKD", str(value or ""))
    # Elimina acentos/diacriticos.
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    # Conserva solo [a-z0-9] para una clave canonica comparable.
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def normalize_text(value: Any) -> str:
    """Convierte cualquier valor a string limpio, tratando nulos comunes como vacio."""
    if value is None:
        return ""
    # str(...).strip() elimina espacios al inicio/final y soporta tipos no string.
    text = str(value).strip()
    # Pandas suele usar 'nan'; tambien se limpia 'none'.
    if text.lower() in {"nan", "none"}:
        return ""
    return text


def resolve_column(columns: list[str], *candidates: str) -> str | None:
    """Busca una columna por nombre canonico entre posibles variantes.

    Se usa para tolerar cambios de encabezados en Excel.
    """
    # Normaliza candidatos una sola vez para acelerar el loop.
    desired = {norm_token(candidate) for candidate in candidates}
    for column in columns:
        # Si el nombre normalizado coincide, retorna el nombre real del archivo.
        if norm_token(column) in desired:
            return column
    # Si no hay coincidencia, la capa superior decide fallback.
    return None


def parse_int(value: Any) -> int | None:
    """Convierte un valor potencialmente sucio a int, con fallback None."""
    text = normalize_text(value)
    if not text:
        return None
    # Excel frecuentemente exporta IDs como '123.0'; se corrige a '123'.
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    try:
        return int(text)
    except Exception:
        # No rompe flujo si viene algo no numerico.
        return None


def parse_bool(value: Any, default: bool = False) -> bool:
    """Interpreta banderas booleanas con variantes esp/ing."""
    text = norm_token(value)
    if not text:
        return default
    # Lista explicita de tokens truthy aceptados por el pipeline.
    return text in {"si", "s", "yes", "true", "1", "on", "y"}


def normalize_decimal_str(value: Any, default: str = "0.00") -> str:
    """Normaliza numero a string decimal con 2 decimales.

    Entrada sucia -> salida estable para backend (campo decimal textual).
    """
    text = normalize_text(value)
    if not text:
        return default

    # Soporta formatos decimales comunes en español, ej. 1.234,56 o 86,0000.
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")

    try:
        # Convierte a float para normalizar formato y luego lo fija a 2 decimales.
        number = float(text)
        return f"{number:.2f}"
    except Exception:
        return default


def normalize_backend_date(value: Any, default: str = "1970-01-01") -> str:
    """Normaliza fechas a formato YYYY-MM-DD aceptado por backend."""
    text = normalize_text(value)
    if not text:
        return default

    known_formats = [
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ]
    for fmt in known_formats:
        try:
            # Intenta parseo estricto por formatos conocidos primero.
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except Exception:
            pass

    try:
        # Fallback robusto con pandas para entradas menos estandar.
        return pd.to_datetime(text, dayfirst=True, errors="raise").strftime("%Y-%m-%d")
    except Exception:
        return default


def normalize_backend_datetime(value: Any, fallback_date: Any = None) -> str:
    """Normaliza fecha/hora a ISO-8601 UTC-like con sufijo Z.

    Si no hay valor util, usa fallback_date; si tambien falla, usa now_iso().
    """
    text = normalize_text(value)
    if not text:
        # Si no hay datetime en observacion, se usa fecha de proyecto como respaldo.
        text = normalize_text(fallback_date)

    known_formats = [
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ]
    for fmt in known_formats:
        try:
            dt = datetime.strptime(text, fmt)
            # Mantiene precision del parseo original y agrega sufijo Z.
            return dt.isoformat() + "Z"
        except Exception:
            pass

    if text:
        try:
            # Pandas cubre formatos no contemplados arriba.
            return pd.to_datetime(text, dayfirst=True, errors="raise").to_pydatetime().isoformat() + "Z"
        except Exception:
            pass

    # Ultimo fallback: instante actual para no enviar vacio a backend.
    return now_iso()


def normalize_status(value: Any) -> str:
    """Mapea estado de proyecto a enum canonico del backend."""
    text = normalize_text(value)
    if not text:
        # default conservador cuando no viene estado.
        return "approved"
    key = normalize_text(text).lower()
    # Busca primero por texto "tal cual" y luego por token normalizado.
    return STATUS_MAP.get(key, STATUS_MAP.get(norm_token(text), "approved"))


def normalize_presentation_type(value: Any) -> str:
    """Normaliza tipo de presentacion al subconjunto admitido por backend."""
    text = normalize_text(value).upper()
    if text in {"EIA", "SEIA-EIA", "EIA-SEIA"}:
        return "EIA"
    # El backend actual solo soporta DIA/EIA.
    # Valores ambiguos se llevan a DIA para evitar rechazo por validación.
    return "DIA"


# Construye un folio determinístico cuando no viene uno explícito en la observación.
# DEBO CAMBIAR, DADO QUE BACKEND PERMITE NULL EN FOLIO.
def safe_folio(case_id: int, obs: dict[str, Any], obs_index: int) -> str:
    """Genera folio estable cuando no viene en la observacion original.

    Nota: hoy backend permite null en folio, pero esta funcion mantiene
    compatibilidad historica con ejecuciones anteriores y la deduplicacion.
    """
    existing = normalize_text(obs.get("folio"))
    if existing:
        # Respeta folio original, recortado al maximo permitido por backend.
        return existing[:255]

    url_doc = normalize_text(obs.get("URL_doc"))
    if url_doc:
        # Si hay URL de documento, usa su ultimo segmento como parte del folio.
        fragment = url_doc.rstrip("/").split("/")[-1]
        fragment = re.sub(r"[^a-zA-Z0-9_.-]", "_", fragment)
        if fragment:
            return f"{case_id}-{fragment}"[:255]

    # Fallback final deterministico basado en indice de observacion.
    return f"{case_id}-obs-{obs_index:04d}"[:255]


def sha1_text(value: str) -> str:
    """Devuelve hash SHA1 hexadecimal para firmas de deduplicacion."""
    return hashlib.sha1(value.encode("utf-8", errors="ignore")).hexdigest()


def find_latest_file(base_dir: Path, prefix: str, suffix: str) -> Path | None:
    """Busca el archivo mas reciente por orden lexicografico prefijo+sufijo.

    Con nombres timestampados (YYYYMMDD_HHMMSS), este orden coincide con cronologia.
    """
    matches = sorted(base_dir.glob(f"{prefix}*{suffix}"))
    return matches[-1] if matches else None


def build_observation_signature(case_id: int, payload: dict[str, Any], observation_raw: dict[str, Any] | None = None) -> str:
    """Construye firma estable para evitar subir observaciones duplicadas.

    IMPORTANTE: Solo usa campos deterministas que provienen del scraping
    directo del sitio web del SEA. NO incluye campos generados por OpenAI
    (content, answer, answer_ice) ya que estos varían entre ejecuciones
    y romperían la deduplicación.

    Campos usados (todos del SEA):
      - case_id: ID del proyecto
      - folio: folio de la observación
      - issuer: remitente
      - received_at: fecha de recepción
      - recipient: destinatario
      - URL_doc_original: URL del documento original en el SEA
    """
    # URL_doc_original viene del dict crudo de la observación (no del payload
    # procesado), ya que el payload no la incluye.
    url_doc_original = ""
    if observation_raw is not None:
        url_doc_original = normalize_text(observation_raw.get("URL_doc_original"))

    parts = [
        str(case_id),
        normalize_text(payload.get("folio")),
        normalize_text(payload.get("issuer")),
        normalize_text(payload.get("received_at")),
        normalize_text(payload.get("recipient")),
        url_doc_original,
    ]
    return sha1_text("|".join(parts))


def build_chunk_state_key(bucket_key: str, chunk_index: int, chunk_strategy: str) -> str:
    """Genera clave estable de chunk para almacenamiento en estado local."""
    return f"{bucket_key}|{chunk_index}|{chunk_strategy}"


# Estado local para reanudar ejecuciones sin duplicar proyectos/docs/chunks/observaciones.
class UploadState:
    """Persistencia local de IDs ya subidos para ejecuciones idempotentes.

    Estructura esperada en JSON:
    - projects: case_id -> project_id backend
    - documents: bucket_key -> document_id backend
    - chunks: bucket_key|idx|strategy -> chunk_id backend
    - observations: signature -> observation_id backend
    - meta: datos auxiliares de la ultima corrida
    """

    def __init__(self, path: Path):
        # Ruta absoluta del archivo state.
        self.path = path
        # Si no existe/corrupto, crea estructura base vacia.
        payload = read_json(
            path,
            {
                "projects": {},
                "documents": {},
                "chunks": {},
                "observations": {},
                "meta": {},
            },
        )
        # Fuerza tipos para evitar inconsistencias si el state fue editado manualmente.
        self.projects: dict[str, int] = {str(k): int(v) for k, v in payload.get("projects", {}).items()}
        self.documents: dict[str, int] = {str(k): int(v) for k, v in payload.get("documents", {}).items()}
        self.chunks: dict[str, int] = {str(k): int(v) for k, v in payload.get("chunks", {}).items()}
        self.observations: dict[str, int] = {str(k): int(v) for k, v in payload.get("observations", {}).items()}
        self.meta: dict[str, Any] = dict(payload.get("meta", {}))

    def save(self) -> None:
        """Vuelca estado actual a disco agregando updated_at."""
        payload = {
            "projects": self.projects,
            "documents": self.documents,
            "chunks": self.chunks,
            "observations": self.observations,
            "meta": {
                **self.meta,
                "updated_at": now_iso(),
            },
        }
        write_json(self.path, payload)


class BackendClient:
    """Cliente HTTP minimalista para APIs core/docs con descubrimiento de endpoints."""

    def __init__(
        self,
        core_root: str,
        docs_root: str,
        auth_token: str = "",
        auth_scheme: str = "Bearer",
        timeout: int = 60,
        retries: int = 2,
        retry_sleep: float = 1.5,
        retry_forever: bool = True,
        retry_max_sleep: float = 30.0,
        retry_log_every: int = 10,
        log_http_requests: bool = False,
    ):
        # Normaliza roots para que urljoin se comporte de forma predecible.
        self.core_root = ensure_trailing_slash(core_root)
        self.docs_root = ensure_trailing_slash(docs_root)

        # Parametros de robustez HTTP.
        self.timeout = max(int(timeout), 1)
        self.retries = max(int(retries), 0)
        self.retry_sleep = max(float(retry_sleep), 0.1)
        self.retry_forever = bool(retry_forever)
        self.retry_max_sleep = max(float(retry_max_sleep), self.retry_sleep)
        self.retry_log_every = max(int(retry_log_every), 1)
        self.log_http_requests = bool(log_http_requests)

        self.http_request_count = 0
        self.http_request_seconds = 0.0
        self.http_by_method: dict[str, dict[str, float]] = {}
        self.http_by_status: dict[str, int] = {}
        self.http_slowest_requests: list[dict[str, Any]] = []
        self.http_connection_exceptions = 0
        self.http_transient_retry_events = 0
        self.http_slowest_exceptions: list[dict[str, Any]] = []

        # Session reusa conexion TCP y headers por defecto.
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "SEIA-BackendUploader/1.0",
            }
        )
        if auth_token:
            # Agrega auth solo cuando el usuario entrega token.
            self.session.headers["Authorization"] = f"{auth_scheme.strip()} {auth_token.strip()}"

        # Descubre endpoints desde la raíz de cada API para no acoplarse a rutas fijas.
        self.core_endpoints = self._discover_root(self.core_root)
        self.docs_endpoints = self._discover_root(self.docs_root)

        # Toma endpoint descubierto o cae a ruta conocida por convencion.
        self.projects_create_url = absolutize_url(
            str(self.core_endpoints.get("projects_create") or urljoin(self.core_root, "projects/")),
            self.core_root,
        )
        self.project_detail_pattern = str(
            self.core_endpoints.get("project_detail") or "/api/core/projects/<case_id>/"
        )
        # Endpoint para crear observaciones en core.
        self.observations_create_url = absolutize_url(
            str(self.core_endpoints.get("observations_create") or urljoin(self.core_root, "observations/")),
            self.core_root,
        )

        # Endpoints de docs: documento, chunk y embedding.
        self.documents_create_url = absolutize_url(
            str(self.docs_endpoints.get("documents_create") or urljoin(self.docs_root, "documents/")),
            self.docs_root,
        )
        self.document_chunks_create_url = absolutize_url(
            str(self.docs_endpoints.get("document_chunks_create") or urljoin(self.docs_root, "document-chunks/")),
            self.docs_root,
        )
        self.document_chunk_embeddings_create_url = absolutize_url(
            str(self.docs_endpoints.get("document_chunk_embeddings_create") or urljoin(self.docs_root, "document-chunk-embeddings/")),
            self.docs_root,
        )
        self.project_document_chunks_pattern = str(
            self.docs_endpoints.get("project_document_chunks_pattern")
            or urljoin(self.docs_root, "projects/2129640748/chunks/")
        )

    def _register_http_request(
        self,
        method: str,
        url: str,
        status_code: int,
        elapsed_seconds: float,
        attempt_number: int,
    ) -> None:
        """Acumula métricas de desempeño HTTP por método y status."""
        method_key = str(method or "").upper() or "UNKNOWN"
        status_key = str(status_code)
        elapsed = max(float(elapsed_seconds), 0.0)

        self.http_request_count += 1
        self.http_request_seconds += elapsed

        by_method = self.http_by_method.setdefault(method_key, {"count": 0.0, "seconds": 0.0})
        by_method["count"] += 1.0
        by_method["seconds"] += elapsed
        self.http_by_status[status_key] = self.http_by_status.get(status_key, 0) + 1

        keep_top_slowest(
            self.http_slowest_requests,
            {
                "method": method_key,
                "url": url,
                "status": status_code,
                "attempt": attempt_number,
                "elapsed_seconds": round(elapsed, 6),
            },
            limit=15,
        )

        if self.log_http_requests:
            print(
                f"[HTTP] {method_key} {url} -> {status_code} "
                f"{format_duration(elapsed)} (attempt {attempt_number})"
            )

    def _register_http_exception(
        self,
        method: str,
        url: str,
        exc: Exception,
        elapsed_seconds: float,
        attempt_number: int,
    ) -> None:
        """Registra excepciones de conexión/transporte para análisis posterior."""
        self.http_connection_exceptions += 1
        keep_top_slowest(
            self.http_slowest_exceptions,
            {
                "method": str(method or "").upper() or "UNKNOWN",
                "url": url,
                "attempt": attempt_number,
                "elapsed_seconds": round(max(float(elapsed_seconds), 0.0), 6),
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            limit=15,
        )

    def _is_retryable_status(self, status_code: int) -> bool:
        """Define qué códigos HTTP se tratan como transitorios."""
        return int(status_code) in {408, 425, 429, 500, 502, 503, 504}

    def _compute_retry_sleep(self, attempt_number: int) -> float:
        """Backoff lineal con tope para evitar esperas descontroladas."""
        multiplier = max(int(attempt_number), 1)
        raw_wait = self.retry_sleep * multiplier
        return min(raw_wait, self.retry_max_sleep)

    def _should_log_retry(self, attempt_number: int) -> bool:
        """Controla frecuencia de logs de reintento para no saturar consola."""
        return attempt_number <= 3 or attempt_number % self.retry_log_every == 0

    def export_http_metrics(self) -> dict[str, Any]:
        """Devuelve resumen de rendimiento HTTP para reporte final."""
        methods: dict[str, Any] = {}
        for method, data in sorted(self.http_by_method.items()):
            count = int(data.get("count", 0))
            seconds = float(data.get("seconds", 0.0))
            methods[method] = {
                "count": count,
                "seconds": round(seconds, 6),
                "avg_seconds": round(seconds / count, 6) if count > 0 else 0.0,
            }

        return {
            "request_count": int(self.http_request_count),
            "total_seconds": round(float(self.http_request_seconds), 6),
            "avg_seconds": round(float(self.http_request_seconds) / float(self.http_request_count), 6)
            if self.http_request_count > 0
            else 0.0,
            "retry_forever": bool(self.retry_forever),
            "retry_max_sleep_seconds": float(self.retry_max_sleep),
            "transient_retry_events": int(self.http_transient_retry_events),
            "connection_exceptions": int(self.http_connection_exceptions),
            "by_method": methods,
            "by_status": dict(sorted(self.http_by_status.items(), key=lambda item: item[0])),
            "slowest_requests": list(self.http_slowest_requests),
            "slowest_exceptions": list(self.http_slowest_exceptions),
        }

    def _discover_root(self, root_url: str) -> dict[str, Any]:
        """Intenta descubrir endpoints navegando la raiz de la API."""
        # Algunas APIs exponen un índice JSON en la raíz con enlaces a endpoints.
        try:
            response = self._request("GET", root_url)
            if response.status_code == 200:
                payload = self._json_or_text(response)
                if isinstance(payload, dict):
                    return payload
        except Exception:
            # Si discovery falla, se usa fallback de rutas estaticas.
            pass
        return {}

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """Ejecuta request con reintentos solo para errores transitorios."""
        # Retry robusto: mantiene la operación viva ante caídas de red.
        attempt_number = 0
        while True:
            attempt_number += 1
            request_started_at = perf_now()
            try:
                response = self.session.request(method=method, url=url, timeout=self.timeout, **kwargs)
                elapsed_seconds = perf_now() - request_started_at
                self._register_http_request(
                    method=method,
                    url=url,
                    status_code=int(response.status_code),
                    elapsed_seconds=elapsed_seconds,
                    attempt_number=attempt_number,
                )
            except requests.exceptions.RequestException as exc:
                elapsed_seconds = perf_now() - request_started_at
                self._register_http_exception(
                    method=method,
                    url=url,
                    exc=exc,
                    elapsed_seconds=elapsed_seconds,
                    attempt_number=attempt_number,
                )

                can_retry = self.retry_forever or attempt_number <= self.retries
                if not can_retry:
                    raise RuntimeError(
                        f"HTTP transport error after {attempt_number} attempts for {method} {url}: {exc}"
                    ) from exc

                self.http_transient_retry_events += 1
                wait_seconds = self._compute_retry_sleep(attempt_number)
                if self._should_log_retry(attempt_number):
                    print(
                        f"[WARN] network issue on {method.upper()} {url}: {type(exc).__name__}: {exc}. "
                        f"retrying in {format_duration(wait_seconds)} (attempt {attempt_number})"
                    )
                time.sleep(wait_seconds)
                continue

            if not self._is_retryable_status(int(response.status_code)):
                # Cualquier status no-transitorio se considera resultado final.
                return response

            can_retry = self.retry_forever or attempt_number <= self.retries
            if not can_retry:
                return response

            self.http_transient_retry_events += 1
            wait_seconds = self._compute_retry_sleep(attempt_number)
            if self._should_log_retry(attempt_number):
                print(
                    f"[WARN] transient HTTP {response.status_code} on {method.upper()} {url}. "
                    f"retrying in {format_duration(wait_seconds)} (attempt {attempt_number})"
                )
            time.sleep(wait_seconds)

    def _json_or_text(self, response: requests.Response) -> Any:
        """Parsea JSON cuando se puede; si no, retorna texto crudo."""
        try:
            return response.json()
        except Exception:
            return {"raw": response.text}

    def get_project(self, case_id: int) -> tuple[int, Any]:
        """Consulta proyecto por case_id usando el patron publicado por core."""
        pattern = self.project_detail_pattern
        if "<case_id>" in pattern:
            endpoint = pattern.replace("<case_id>", str(case_id))
        else:
            # Fallback si el discovery no incluyo patron.
            endpoint = urljoin(self.core_root, f"projects/{case_id}/")
        url = absolutize_url(endpoint, self.core_root)
        response = self._request("GET", url)
        return response.status_code, self._json_or_text(response)

    def create_project(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea proyecto en core/projects."""
        response = self._request("POST", self.projects_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_observation(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea observacion en core/observations."""
        response = self._request("POST", self.observations_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_document(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea documento en docs/documents."""
        response = self._request("POST", self.documents_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_chunk(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea chunk en docs/document-chunks."""
        response = self._request("POST", self.document_chunks_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_embedding(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea/actualiza embedding en docs/document-chunk-embeddings."""
        response = self._request("POST", self.document_chunk_embeddings_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def list_project_chunks(self, case_id: int) -> tuple[int, list[dict[str, Any]] | Any]:
        """Lista chunks de un proyecto para recuperar IDs cuando hay duplicados.

        Soporta respuestas tipo lista plana o paginada con clave "results".
        """
        endpoint = self.project_document_chunks_pattern
        # Soporta distintos formatos de placeholders segun backend deployado.
        if "2129640748" in endpoint:
            endpoint = endpoint.replace("2129640748", str(case_id))
        elif "<case_id>" in endpoint:
            endpoint = endpoint.replace("<case_id>", str(case_id))
        elif "{case_id}" in endpoint:
            endpoint = endpoint.replace("{case_id}", str(case_id))
        else:
            endpoint = urljoin(self.docs_root, f"projects/{case_id}/chunks/")

        first_url = absolutize_url(endpoint, self.docs_root)
        all_items: list[dict[str, Any]] = []
        visited: set[str] = set()
        current_url = first_url

        while current_url:
            response = self._request("GET", current_url)
            payload = self._json_or_text(response)

            if response.status_code != 200:
                return response.status_code, payload

            # Unifica retorno para simplificar consumo en capas superiores.
            if isinstance(payload, list):
                all_items.extend([item for item in payload if isinstance(item, dict)])
                break

            if isinstance(payload, dict) and isinstance(payload.get("results"), list):
                all_items.extend([item for item in payload.get("results", []) if isinstance(item, dict)])
                next_url = normalize_text(payload.get("next"))
                if not next_url:
                    break
                next_url = absolutize_url(next_url, current_url)
                if next_url in visited:
                    break
                visited.add(next_url)
                current_url = next_url
                continue

            return response.status_code, payload

        return 200, all_items


@dataclass
class ProjectRecord:
    # Estructura normalizada para crear/actualizar proyectos en core/projects.
    # Cada campo corresponde al contrato del endpoint de backend.
    case_id: int
    project_url: str
    name: str
    presentation_type: str
    region: str
    commune: str
    project_type_code: str
    regulation_code: str
    holder: str
    investment_mmusd: str
    submitted_at: str
    status: str
    has_administrative_appeal: bool


def load_excel_projects_index(excel_path: Path) -> dict[int, dict[str, Any]]:
    """Carga hoja 'Proyectos' y devuelve indice por case_id.

    La resolucion de columnas usa nombres "canonicos" para soportar variantes.
    """
    # Indexa la hoja "Proyectos" por case_id y resuelve columnas con nombres variables.
    if not excel_path.exists():
        return {}

    # Lee solo la hoja relevante para evitar ruido de otras pestañas.
    df = pd.read_excel(excel_path, sheet_name="Proyectos")
    columns = list(df.columns)

    # Campo minimo para poder indexar registros.
    id_col = resolve_column(columns, "idexpediente")
    if id_col is None:
        return {}

    # Mapa de salida (clave backend) -> columna detectada en Excel.
    mapping = {
        "project_url": resolve_column(columns, "urlproyectoparticipacionciudadana", "urlproyecto"),
        "name": resolve_column(columns, "nombredelproyecto"),
        "presentation_type": resolve_column(columns, "tipodepresentacion"),
        "region": resolve_column(columns, "region"),
        "commune": resolve_column(columns, "comuna"),
        "project_type_code": resolve_column(columns, "tipodeproyecto"),
        "regulation_code": resolve_column(columns, "regulacion", "reglamentacion", "decreto", "decretosupremo"),
        "holder": resolve_column(columns, "titular"),
        "investment_mmusd": resolve_column(columns, "inversionmmu"),
        "submitted_at": resolve_column(
            columns,
            "fechainformacion",
            "fecha informacion",
            "fechapresentacionfechadeingreso",
            "fechapresentacion",
        ),
        "status": resolve_column(columns, "estadodelproyecto", "estado"),
        "has_administrative_appeal": resolve_column(columns, "recursosadministrativos"),
    }

    index: dict[int, dict[str, Any]] = {}
    # Recorre cada fila y la proyecta a un dict compacto por case_id.
    for _, row in df.iterrows():
        case_id = parse_int(row.get(id_col))
        if case_id is None:
            # Sin ID no puede relacionarse con proyecto backend.
            continue
        row_data: dict[str, Any] = {}
        for key, col in mapping.items():
            # Si una columna no fue encontrada, deja string vacio para fallback posterior.
            row_data[key] = row.get(col) if col else ""
        index[case_id] = row_data

    return index


def build_project_lookup_from_analysis(analysis_projects: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Genera lookup case_id -> proyecto desde JSON de analisis."""
    # Lookup rápido por case_id para mezclar metadata del JSON de análisis.
    lookup: dict[int, dict[str, Any]] = {}
    for project in analysis_projects:
        case_id = parse_int(project.get("id"))
        if case_id is None:
            continue
        lookup[case_id] = project
    return lookup


def merge_project_data(
    case_id: int,
    analysis_project: dict[str, Any] | None,
    excel_project: dict[str, Any] | None,
) -> ProjectRecord:
    """Fusiona metadata de proyecto desde analisis y Excel en un registro canonico.

    Regla principal: prioriza Excel; si falta un dato, usa analisis.
    """
    # Prioriza Excel (normalmente más estructurado) y cae a análisis cuando falta dato.
    analysis_project = analysis_project or {}
    excel_project = excel_project or {}

    # URL y nombre: preferencia por fuente Excel.
    project_url = normalize_text(excel_project.get("project_url")) or normalize_text(analysis_project.get("url"))
    name = normalize_text(excel_project.get("name")) or normalize_text(analysis_project.get("nombre"))

    # Tipo de presentacion se normaliza al enum permitido por backend.
    presentation_type = normalize_presentation_type(
        normalize_text(excel_project.get("presentation_type"))
        or normalize_text(analysis_project.get("tipo_presentacion"))
        or normalize_text(analysis_project.get("presentation_type"))
    )

    # Campos textuales base requeridos/esperados por backend.
    region = normalize_text(excel_project.get("region")) or normalize_text(analysis_project.get("region"))
    commune = normalize_text(excel_project.get("commune")) or normalize_text(analysis_project.get("comuna"))
    project_type_code = normalize_text(excel_project.get("project_type_code")) or normalize_text(analysis_project.get("tipo_proyecto"))
    regulation_code = (
        normalize_text(excel_project.get("regulation_code"))
        or normalize_text(analysis_project.get("regulacion"))
        or normalize_text(analysis_project.get("regulation_code"))
    )
    # Titular tiene fallback final a literal 'SEIA' para evitar vacios.
    holder = normalize_text(excel_project.get("holder")) or normalize_text(analysis_project.get("titular")) or "SEIA"

    # Numeric/date/status se normalizan al formato contrato backend.
    investment_mmusd = normalize_decimal_str(excel_project.get("investment_mmusd") or analysis_project.get("inversion_mmusd"), default="0.00")
    submitted_at = normalize_backend_date(
        excel_project.get("submitted_at")
        or analysis_project.get("fecha_informacion")
        or analysis_project.get("fecha_presentacion_fecha_ingreso"),
        default="1970-01-01",
    )
    status = normalize_status(excel_project.get("status") or analysis_project.get("estado"))
    has_administrative_appeal = parse_bool(
        excel_project.get("has_administrative_appeal") or analysis_project.get("recursos_administrativos"),
        default=False,
    )

    # Retorna estructura fuertemente tipada para evitar errores de claves sueltas.
    return ProjectRecord(
        case_id=case_id,
        project_url=project_url,
        name=name,
        presentation_type=presentation_type,
        region=region,
        commune=commune,
        project_type_code=project_type_code,
        regulation_code=regulation_code,
        holder=holder,
        investment_mmusd=investment_mmusd,
        submitted_at=submitted_at,
        status=status,
        has_administrative_appeal=has_administrative_appeal,
    )


def parse_case_ids(analysis_projects: list[dict[str, Any]], embedding_docs: list[dict[str, Any]]) -> list[int]:
    """Extrae y unifica case_id desde proyectos analizados y documentos embeddings."""
    # Une IDs de proyecto presentes en ambos artefactos (análisis + embeddings).
    case_ids: set[int] = set()
    for project in analysis_projects:
        case_id = parse_int(project.get("id"))
        if case_id is not None:
            case_ids.add(case_id)

    for doc in embedding_docs:
        # Cada documento trae su payload de creacion con project_case_id.
        payload = doc.get("documents_create_payload", {}) if isinstance(doc, dict) else {}
        case_id = parse_int(payload.get("project_case_id"))
        if case_id is not None:
            case_ids.add(case_id)

    # Orden estable para ejecuciones reproducibles y logs legibles.
    return sorted(case_ids)


def recover_chunk_id_from_cache(
    chunks_cache: list[dict[str, Any]],
    document_id: int,
    chunk_index: int,
    chunk_strategy: str,
    expected_text: str,
) -> int | None:
    # Recupera chunk_id por coincidencia de documento + índice + estrategia (+ prefijo de texto).
    # Se compara prefijo para evitar costo/fragilidad de comparar textos completos muy largos.
    expected_prefix = normalize_text(expected_text)[:200]

    for chunk in chunks_cache:
        if parse_int(chunk.get("document")) != document_id:
            continue
        if parse_int(chunk.get("chunk_index")) != chunk_index:
            continue
        if normalize_text(chunk.get("chunk_strategy")) != normalize_text(chunk_strategy):
            continue
        chunk_text_prefix = normalize_text(chunk.get("text"))[:200]
        if expected_prefix and chunk_text_prefix and expected_prefix != chunk_text_prefix:
            # Si ambos prefijos existen y no coinciden, se descarta.
            continue
        chunk_id = parse_int(chunk.get("id"))
        if chunk_id is not None:
            return chunk_id
    return None


def recover_document_id_from_chunks(
    chunks_cache: list[dict[str, Any]],
    chunk_templates: list[dict[str, Any]],
) -> int | None:
    """Intenta deducir document_id existente comparando templates de chunks.

    Estrategia:
    - Toma hasta 3 templates de chunks esperados.
    - Busca coincidencias en chunks listados del proyecto.
    - Puntua document_id por cantidad de matches.
    - Si hay empate, no elige para evitar falsos positivos.
    """
    # Heurística de recuperación: puntúa documento por coincidencias de los primeros chunks.
    if not chunks_cache or not chunk_templates:
        return None

    score_by_document: dict[int, int] = {}

    for template in chunk_templates[:3]:
        # Solo usa primeros chunks para reducir costo y mantener buen poder discriminante.
        chunk_create = template.get("document_chunk_create_payload_template", {})
        expected_index = parse_int(chunk_create.get("chunk_index"))
        expected_strategy = normalize_text(chunk_create.get("chunk_strategy"))
        expected_text_prefix = normalize_text(chunk_create.get("text"))[:180]

        if expected_index is None or not expected_strategy:
            continue

        for chunk in chunks_cache:
            chunk_index = parse_int(chunk.get("chunk_index"))
            chunk_strategy = normalize_text(chunk.get("chunk_strategy"))
            if chunk_index != expected_index or chunk_strategy != expected_strategy:
                continue

            observed_prefix = normalize_text(chunk.get("text"))[:180]
            if expected_text_prefix and observed_prefix and expected_text_prefix != observed_prefix:
                continue

            document_id = parse_int(chunk.get("document"))
            if document_id is None:
                continue
            # Suma puntos al documento que coincide con este template.
            score_by_document[document_id] = score_by_document.get(document_id, 0) + 1

    if not score_by_document:
        return None

    ranked = sorted(score_by_document.items(), key=lambda item: item[1], reverse=True)
    best_id, best_score = ranked[0]
    if best_score <= 0:
        return None

    # Si hay empate en mejor puntaje, evita adivinar para no enlazar mal los chunks.
    if len(ranked) > 1 and ranked[1][1] == best_score:
        return None

    return best_id


def build_project_payload(record: ProjectRecord) -> dict[str, Any]:
    """Convierte ProjectRecord a payload final para core/projects."""
    # Payload exacto esperado por endpoint core/projects.
    return {
        "case_id": record.case_id,
        "project_url": record.project_url,
        "name": record.name,
        "presentation_type": record.presentation_type,
        "commune": record.commune,
        "region": record.region,
        "project_type": record.project_type_code,
        "regulation": record.regulation_code,
        "holder": record.holder,
        "investment_mmusd": record.investment_mmusd,
        "submitted_at": record.submitted_at,
        "status": record.status,
        "has_administrative_appeal": bool(record.has_administrative_appeal),
    }


def build_observation_payload(
    case_id: int,
    project_holder: str,
    project_submitted_at: str,
    observation: dict[str, Any],
    obs_index: int,
) -> dict[str, Any]:
    """Construye payload de observacion aplicando defaults y limpieza de campos."""
    # Normaliza campos opcionales y arma una observación consistente para el backend.
    # Emisor: prioriza remitente de observacion; fallback a titular del proyecto.
    issuer = normalize_text(observation.get("sender")) or normalize_text(project_holder) or "SEIA"
    recipient = normalize_text(observation.get("addressee"))

    # Contenido: intenta resumen, luego contenido completo, luego texto de respaldo.
    content = normalize_text(observation.get("content_summary")) or normalize_text(observation.get("content"))
    if not content:
        content = "No se pudo extraer contenido de observacion"

    # Respuesta: prioriza expediente; evita duplicar si coincide con answer_ice.
    answer_ice = normalize_text(observation.get("answer_ice"))
    answer_exp = normalize_text(observation.get("answer_expediente"))
    answer_generic = normalize_text(observation.get("answer"))
    answer = answer_exp or answer_generic
    if answer == answer_ice:
        answer = ""

    # Fecha/hora de recepcion con fallback a fecha del proyecto.
    received_at = normalize_backend_datetime(observation.get("date"), fallback_date=project_submitted_at)
    # Folio deterministico para identificacion y trazabilidad.
    folio = safe_folio(case_id, observation, obs_index)

    return {
        "project_case_id": case_id,
        "folio": folio,
        "issuer": issuer,
        "received_at": received_at,
        "recipient": recipient,
        "content": content,
        "answer": answer,
        "answer_ice": answer_ice,
    }


def limit_list(items: list[Any], limit: int | None) -> list[Any]:
    """Aplica limite defensivo a listas segun parametros CLI --max-*."""
    # Utilidad para --max-* sin duplicar lógica en cada flujo.
    if limit is None:
        return items
    try:
        parsed = max(int(limit), 0)
    except Exception:
        # Si limit viene invalido, no recorta para no ocultar datos por error de parseo.
        return items
    if parsed == 0:
        return []
    return items[:parsed]


def parser() -> argparse.ArgumentParser:
    """Define interfaz CLI completa del script de carga."""
    # Define CLI para elegir fuentes de datos, límites, reintentos y modo dry-run.
    p = argparse.ArgumentParser(description="Upload SEIA artifacts to backend core/docs APIs")

    p.add_argument("--analysis-json", default=None, help="Path to analisis_observaciones_*.json")
    p.add_argument("--embeddings-json", default=None, help="Path to payload_embeddings_backend_*.json")
    p.add_argument("--excel", default="seia_observaciones.xlsx", help="Path to Excel with Proyectos sheet")

    p.add_argument("--core-root", default=os.getenv("BACKEND_CORE_API_ROOT", DEFAULT_CORE_ROOT), help="Core API root")
    p.add_argument("--docs-root", default=os.getenv("BACKEND_DOCS_API_ROOT", DEFAULT_DOCS_ROOT), help="Docs API root")

    p.add_argument("--auth-token", default=os.getenv("BACKEND_API_TOKEN", ""), help="Optional API auth token")
    p.add_argument("--auth-scheme", default=os.getenv("BACKEND_API_AUTH_SCHEME", "Bearer"), help="Auth scheme, e.g. Bearer or Token")

    p.add_argument("--skip-projects", action="store_true", help="Do not create missing projects")
    p.add_argument("--skip-observations", action="store_true", help="Do not upload observations")
    p.add_argument("--skip-documents", action="store_true", help="Do not upload documents/chunks/embeddings")

    p.add_argument("--max-projects", type=int, default=None, help="Optional limit for project operations")
    p.add_argument("--max-observations", type=int, default=None, help="Optional limit for observation operations")
    p.add_argument("--max-documents", type=int, default=None, help="Optional limit for documents operations")

    p.add_argument("--timeout", type=int, default=60, help="HTTP timeout seconds")
    p.add_argument("--retries", type=int, default=2, help="Retries for transient HTTP errors when --no-retry-forever is used")
    p.add_argument(
        "--retry-forever",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Keep retrying transient/network failures indefinitely (default: enabled)",
    )
    p.add_argument("--retry-max-sleep", type=float, default=30.0, help="Maximum wait between retries in seconds")
    p.add_argument("--retry-log-every", type=int, default=10, help="Log one retry warning every N attempts after the first few")
    p.add_argument("--dry-run", action="store_true", help="Build payloads but do not POST")

    p.add_argument("--log-http-requests", action="store_true", help="Print each HTTP request with status and duration")
    p.add_argument("--log-observation-every", type=int, default=100, help="Print observation progress every N processed records")
    p.add_argument("--log-document-every", type=int, default=10, help="Print document progress every N processed documents")
    p.add_argument("--log-chunk-every", type=int, default=500, help="Print chunk progress every N processed chunks")
    p.add_argument("--log-path", default=None, help="Path to plain text log file")

    p.add_argument("--state-path", default="backend_upload_state.json", help="Path to state file")
    p.add_argument("--report-path", default=None, help="Path to output report JSON")

    return p


def main() -> None:
    """Orquesta toda la carga de artefactos hacia backend core/docs.

    El flujo esta pensado para poder re-ejecutarse de forma segura:
    - Reusa IDs guardados en state.
    - Tolera faltantes de archivos opcionales.
    - Permite dry-run para validar payloads sin POST.
    """
    # Punto de entrada: carga insumos, asegura proyectos y luego sube observaciones/docs.
    # Carga variables de entorno desde .env si existe.
    load_dotenv()
    # Parsea argumentos CLI una sola vez al inicio.
    args = parser().parse_args()

    run_started_at = perf_now()
    phase_timings: dict[str, float] = {}
    slowest_documents: list[dict[str, Any]] = []
    log_observation_every = max(int(args.log_observation_every), 0)
    log_document_every = max(int(args.log_document_every), 0)
    log_chunk_every = max(int(args.log_chunk_every), 0)

    # Directorio donde vive este script (referencia para artefactos por defecto).
    base_dir = Path(__file__).resolve().parent

    log_path = (
        Path(args.log_path).resolve()
        if args.log_path
        else base_dir / f"backend_upload_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stdout_before_tee = sys.stdout
    log_handle = log_path.open("a", encoding="utf-8")
    sys.stdout = StdoutTee(stdout_before_tee, log_handle)

    def _cleanup_stdout_tee() -> None:
        try:
            sys.stdout.flush()
        except Exception:
            pass
        try:
            log_handle.flush()
            log_handle.close()
        except Exception:
            pass
        try:
            sys.stdout = stdout_before_tee
        except Exception:
            pass

    atexit.register(_cleanup_stdout_tee)
    print(f"[LOG] text log file: {log_path}")

    input_loading_started_at = perf_now()

    # 1) Resolver rutas de entrada (o elegir los artefactos más recientes por prefijo).
    analysis_path = Path(args.analysis_json).resolve() if args.analysis_json else find_latest_file(base_dir, "analisis_observaciones_", ".json")
    if analysis_path is None or not analysis_path.exists():
        # Analysis es obligatorio para operar.
        raise FileNotFoundError("No analysis JSON found. Provide --analysis-json.")

    # Embeddings es opcional (solo necesario para docs/chunks/embeddings).
    if args.embeddings_json:
        embeddings_path = Path(args.embeddings_json).resolve()
    else:
        embeddings_path = find_latest_file(base_dir, "payload_embeddings_backend_", ".json")

    # Si se indico ruta pero no existe, se desactiva seccion docs de forma segura.
    if embeddings_path is not None and not embeddings_path.exists():
        embeddings_path = None

    # Excel puede venir absoluto o relativo al cwd/script.
    excel_candidate = Path(args.excel)
    if excel_candidate.is_absolute():
        excel_path = excel_candidate.resolve()
    else:
        # Primero intenta relativo al directorio actual.
        excel_path = (Path.cwd() / excel_candidate).resolve()
        if not excel_path.exists():
            # Fallback: relativo al directorio del script.
            script_relative = (base_dir / excel_candidate).resolve()
            if script_relative.exists():
                excel_path = script_relative
    if not excel_path.exists():
        # Sin Excel se puede seguir: se usara solo metadata de analysis.
        print(f"[WARN] Excel not found at {excel_path}. Project payloads will rely on analysis JSON only.")

    # 2) Cargar datasets principales.
    # Lee analysis; si hay error de parseo devuelve {} por diseno de read_json.
    analysis_payload = read_json(analysis_path, {})
    analysis_projects = analysis_payload.get("projects", []) if isinstance(analysis_payload, dict) else []
    if not isinstance(analysis_projects, list):
        # Defensa extra ante estructuras inesperadas.
        analysis_projects = []

    # Lee embeddings; si no hay archivo queda {} y luego lista vacia.
    embeddings_payload = read_json(embeddings_path, {}) if embeddings_path else {}
    embedding_documents = embeddings_payload.get("documents", []) if isinstance(embeddings_payload, dict) else []
    if not isinstance(embedding_documents, list):
        embedding_documents = []

    # Indices auxiliares para acceso rapido por case_id.
    excel_projects_index = load_excel_projects_index(excel_path) if excel_path.exists() else {}
    analysis_project_lookup = build_project_lookup_from_analysis(analysis_projects)

    phase_timings["input_loading_seconds"] = perf_now() - input_loading_started_at
    print(
        "[TIME] input loading: "
        f"{format_duration(phase_timings['input_loading_seconds'])} "
        f"(analysis_projects={len(analysis_projects)} embeddings_documents={len(embedding_documents)})"
    )

    # Normaliza ubicacion de state para soportar default, relativo o absoluto.
    state_arg = normalize_text(args.state_path)
    if not state_arg or state_arg == "backend_upload_state.json":
        state_path = (base_dir / "backend_upload_state.json").resolve()
    else:
        candidate_state = Path(state_arg)
        if candidate_state.is_absolute():
            state_path = candidate_state.resolve()
        else:
            state_path = (Path.cwd() / candidate_state).resolve()

    # 3) Inicializar estado persistente e interfaz HTTP al backend.
    state = UploadState(state_path)

    backend_client_init_started_at = perf_now()

    client = BackendClient(
        core_root=args.core_root,
        docs_root=args.docs_root,
        auth_token=args.auth_token,
        auth_scheme=args.auth_scheme,
        timeout=args.timeout,
        retries=args.retries,
        retry_forever=bool(args.retry_forever),
        retry_max_sleep=float(args.retry_max_sleep),
        retry_log_every=int(args.retry_log_every),
        log_http_requests=bool(args.log_http_requests),
    )
    phase_timings["backend_client_init_seconds"] = perf_now() - backend_client_init_started_at
    print(f"[TIME] backend client init: {format_duration(phase_timings['backend_client_init_seconds'])}")

    # Muestra endpoints efectivos (util para debug de discovery/fallback).
    print("=== Endpoint Discovery ===")
    print(f"core projects create: {client.projects_create_url}")
    print(f"core observations create: {client.observations_create_url}")
    print(f"docs documents create: {client.documents_create_url}")
    print(f"docs chunks create: {client.document_chunks_create_url}")
    print(f"docs embeddings create: {client.document_chunk_embeddings_create_url}")
    print(
        "retry mode: "
        f"{'forever' if client.retry_forever else f'limited ({client.retries} retries)'}; "
        f"max_sleep={client.retry_max_sleep:.1f}s; retry_log_every={client.retry_log_every}"
    )

    # 4) Reporte acumulado con contadores/errores por etapa.
    # Este reporte se persiste al final en JSON para auditoria de la corrida.
    report: dict[str, Any] = {
        "started_at": now_iso(),
        "inputs": {
            "analysis_json": str(analysis_path),
            "embeddings_json": str(embeddings_path) if embeddings_path else "",
            "excel": str(excel_path),
            "state_path": str(state_path),
            "log_path": str(log_path),
            "dry_run": bool(args.dry_run),
            "retry_forever": bool(args.retry_forever),
            "retries": int(args.retries),
            "retry_max_sleep": float(args.retry_max_sleep),
            "retry_log_every": int(args.retry_log_every),
            "log_http_requests": bool(args.log_http_requests),
            "log_observation_every": int(log_observation_every),
            "log_document_every": int(log_document_every),
            "log_chunk_every": int(log_chunk_every),
        },
        "projects": {
            "existing": 0,
            "created": 0,
            "failed": 0,
            "skipped": 0,
            "errors": [],
        },
        "observations": {
            "created": 0,
            "skipped_by_state": 0,
            "skipped_missing_project": 0,
            "failed": 0,
            "errors": [],
        },
        "documents": {
            "created": 0,
            "reused_from_state": 0,
            "recovered_from_chunks": 0,
            "failed": 0,
            "errors": [],
        },
        "chunks": {
            "created": 0,
            "reused_from_state": 0,
            "recovered_from_list": 0,
            "failed": 0,
            "errors": [],
        },
        "embeddings": {
            "upserted": 0,
            "failed": 0,
            "errors": [],
        },
    }

    case_ids = parse_case_ids(analysis_projects, embedding_documents)
    # Aplica --max-projects si se definio.
    case_ids = limit_list(case_ids, args.max_projects)

    # Set de proyectos confirmados (existentes o creados) para pasos dependientes.
    ensured_projects: set[int] = set()

    print("\n=== Ensure Projects ===")
    ensure_projects_started_at = perf_now()
    # 5) Garantiza existencia de proyectos antes de cargar entidades dependientes.
    total_projects = len(case_ids)
    for project_idx, case_id in enumerate(case_ids, start=1):
        project_started_at = perf_now()
        # Primero intenta leer el proyecto: si existe, no lo recrea.
        status_code, payload = client.get_project(case_id)
        if status_code == 200 and isinstance(payload, dict):
            project_pk = parse_int(payload.get("id"))
            if project_pk is not None:
                # Guarda ID para reuso futuro en state.
                state.projects[str(case_id)] = project_pk
            ensured_projects.add(case_id)
            report["projects"]["existing"] += 1
            print(f"[OK] project already exists in backend case_id={case_id}; reusing id={project_pk}")
            print(
                f"  [PROJECT {project_idx}/{total_projects}] "
                f"duration={format_duration(perf_now() - project_started_at)}"
            )
            continue

        if args.skip_projects:
            # Si usuario pidio saltar creacion, solo registra y continua.
            report["projects"]["skipped"] += 1
            print(f"[SKIP] project missing case_id={case_id} (skip-projects enabled)")
            print(
                f"  [PROJECT {project_idx}/{total_projects}] "
                f"duration={format_duration(perf_now() - project_started_at)}"
            )
            continue

        # Fusiona metadata desde analysis + excel para construir payload completo.
        merged = merge_project_data(
            case_id=case_id,
            analysis_project=analysis_project_lookup.get(case_id),
            excel_project=excel_projects_index.get(case_id),
        )

        # Validacion previa de campos que backend exige para crear proyecto.
        missing_fields: list[str] = []
        if not normalize_text(merged.commune):
            missing_fields.append("commune")
        if not normalize_text(merged.project_type_code):
            missing_fields.append("project_type")

        # commune y project_type son obligatorios en backend para crear proyecto.
        if missing_fields:
            report["projects"]["failed"] += 1
            report["projects"]["errors"].append(
                {
                    "case_id": case_id,
                    "reason": "missing_required_project_fields",
                    "missing_fields": missing_fields,
                    "region": merged.region,
                    "commune": merged.commune,
                    "project_type_code": merged.project_type_code,
                }
            )
            print(f"[ERR] cannot create project case_id={case_id}; missing required fields: {missing_fields}")
            print(
                f"  [PROJECT {project_idx}/{total_projects}] "
                f"duration={format_duration(perf_now() - project_started_at)}"
            )
            continue

        project_payload = build_project_payload(merged)

        if args.dry_run:
            # En dry-run no hay POST, pero se marca como "habria sido creado".
            ensured_projects.add(case_id)
            report["projects"]["created"] += 1
            print(f"[DRY] would create project case_id={case_id}")
            print(
                f"  [PROJECT {project_idx}/{total_projects}] "
                f"duration={format_duration(perf_now() - project_started_at)}"
            )
            continue

        # Crea proyecto real en backend.
        create_status, create_payload = client.create_project(project_payload)
        if create_status in {200, 201} and isinstance(create_payload, dict):
            project_pk = parse_int(create_payload.get("id"))
            if project_pk is not None:
                state.projects[str(case_id)] = project_pk
            ensured_projects.add(case_id)
            report["projects"]["created"] += 1
            print(f"[OK] project created case_id={case_id}")
            print(
                f"  [PROJECT {project_idx}/{total_projects}] "
                f"duration={format_duration(perf_now() - project_started_at)}"
            )
        else:
            # Guarda detalle del error para inspeccion posterior en reporte JSON.
            report["projects"]["failed"] += 1
            report["projects"]["errors"].append(
                {
                    "case_id": case_id,
                    "status": create_status,
                    "response": create_payload,
                }
            )
            print(f"[ERR] create project failed case_id={case_id} status={create_status}")
            print(
                f"  [PROJECT {project_idx}/{total_projects}] "
                f"duration={format_duration(perf_now() - project_started_at)}"
            )

    phase_timings["ensure_projects_seconds"] = perf_now() - ensure_projects_started_at
    print(
        "[TIME] ensure projects: "
        f"{format_duration(phase_timings['ensure_projects_seconds'])} "
        f"({format_rate(total_projects, phase_timings['ensure_projects_seconds'], 'projects')})"
    )

    print("\n=== Upload Observations ===")
    observations_started_at = perf_now()
    # 6) Carga observaciones con deduplicación por firma estable en archivo de estado.
    if args.skip_observations:
        print("[SKIP] observations upload disabled")
    else:
        # Contador global para respetar --max-observations entre todos los proyectos.
        uploaded_observation_count = 0
        processed_observation_count = 0
        for project in analysis_projects:
            case_id = parse_int(project.get("id"))
            if case_id is None:
                # Registro invalido en origen.
                continue
            if case_id not in ensured_projects:
                # No intenta subir observaciones huérfanas sin proyecto en backend.
                report["observations"]["skipped_missing_project"] += len(project.get("observations", []) or [])
                continue

            # Recalcula merge por proyecto para tener holder/fechas normalizadas.
            merged = merge_project_data(
                case_id=case_id,
                analysis_project=project,
                excel_project=excel_projects_index.get(case_id),
            )

            observations = project.get("observations", [])
            if not isinstance(observations, list):
                continue

            for obs_index, observation in enumerate(observations, start=1):
                if args.max_observations is not None and uploaded_observation_count >= args.max_observations:
                    # Corta solo el loop de observaciones del proyecto actual.
                    break

                processed_observation_count += 1

                # Construye payload canonico.
                payload = build_observation_payload(
                    case_id=case_id,
                    project_holder=merged.holder,
                    project_submitted_at=merged.submitted_at,
                    observation=observation,
                    obs_index=obs_index,
                )

                signature = build_observation_signature(case_id, payload)
                existing_observation_id = parse_int(state.observations.get(signature))
                if existing_observation_id is not None and existing_observation_id > 0:
                    # Ya fue subida en corrida previa (segun state).
                    report["observations"]["skipped_by_state"] += 1
                    print(
                        "[SKIP] observation already tracked in state/backend; "
                        f"case_id={case_id} folio={payload.get('folio')} observation_id={existing_observation_id}"
                    )
                    continue

                if args.dry_run:
                    # -1 marca "simulado" en dry-run.
                    state.observations[signature] = -1
                    report["observations"]["created"] += 1
                    uploaded_observation_count += 1
                    print(f"[DRY] would create observation case_id={case_id} folio={payload.get('folio')}")
                    continue

                obs_status, obs_response = client.create_observation(payload)
                if obs_status in {200, 201} and isinstance(obs_response, dict):
                    obs_id = parse_int(obs_response.get("id"))
                    if obs_id is not None:
                        # Guarda firma -> id para no duplicar en futuras corridas.
                        state.observations[signature] = obs_id
                    report["observations"]["created"] += 1
                    uploaded_observation_count += 1
                else:
                    # Registra payload + respuesta para diagnostico preciso.
                    report["observations"]["failed"] += 1
                    report["observations"]["errors"].append(
                        {
                            "case_id": case_id,
                            "status": obs_status,
                            "payload": payload,
                            "response": obs_response,
                        }
                    )
                    print(f"[ERR] observation create failed case_id={case_id} status={obs_status}")

                if log_observation_every and processed_observation_count % log_observation_every == 0:
                    elapsed_observations = perf_now() - observations_started_at
                    print(
                        "[OBS PROGRESS] "
                        f"processed={processed_observation_count} "
                        f"created={report['observations']['created']} "
                        f"skipped_state={report['observations']['skipped_by_state']} "
                        f"failed={report['observations']['failed']} "
                        f"elapsed={format_duration(elapsed_observations)} "
                        f"rate={format_rate(processed_observation_count, elapsed_observations, 'observations')}"
                    )

    phase_timings["upload_observations_seconds"] = perf_now() - observations_started_at
    print(
        "[TIME] upload observations: "
        f"{format_duration(phase_timings['upload_observations_seconds'])} "
        f"(created={report['observations']['created']}, failed={report['observations']['failed']})"
    )

    print("\n=== Upload Docs/Chunks/Embeddings ===")
    docs_started_at = perf_now()
    # 7) Carga documentos y chunks; embeddings se envían en modo upsert por chunk_id.
    if args.skip_documents:
        print("[SKIP] docs upload disabled")
    elif not embedding_documents:
        print("[SKIP] no embeddings JSON documents found")
    else:
        # Cache de chunks por proyecto para reducir llamadas repetidas al endpoint list.
        project_chunks_cache: dict[int, list[dict[str, Any]]] = {}
        # Permite limitar procesamiento total de documentos con --max-documents.
        documents_iter = limit_list(embedding_documents, args.max_documents)
        total_documents = len(documents_iter)
        processed_chunks_count = 0

        for doc_idx, document in enumerate(documents_iter, start=1):
            doc_started_at = perf_now()
            if not isinstance(document, dict):
                # Item mal formado en JSON.
                continue

            document_payload = document.get("documents_create_payload", {})
            if not isinstance(document_payload, dict):
                continue

            case_id = parse_int(document_payload.get("project_case_id"))
            if case_id is None:
                # Sin case_id no se puede asociar documento.
                report["documents"]["failed"] += 1
                report["documents"]["errors"].append(
                    {
                        "doc_index": doc_idx,
                        "reason": "missing_project_case_id",
                    }
                )
                continue

            if case_id not in ensured_projects:
                # Evita subir documento sin proyecto asegurado en backend.
                report["documents"]["failed"] += 1
                report["documents"]["errors"].append(
                    {
                        "doc_index": doc_idx,
                        "case_id": case_id,
                        "reason": "project_not_available",
                    }
                )
                continue

            bucket_key = normalize_text(document_payload.get("bucket_key"))
            if not bucket_key:
                # bucket_key se usa como identidad estable del documento.
                report["documents"]["failed"] += 1
                report["documents"]["errors"].append(
                    {
                        "doc_index": doc_idx,
                        "case_id": case_id,
                        "reason": "missing_bucket_key",
                    }
                )
                continue

            local_document_ref = normalize_text(document.get("local_document_ref"))
            elapsed_docs = perf_now() - docs_started_at
            print(
                f"[DOC {doc_idx}/{total_documents}] "
                f"case_id={case_id} ref={local_document_ref} "
                f"elapsed={format_duration(elapsed_docs)} "
                f"rate={format_rate(doc_idx, elapsed_docs, 'docs')}"
            )

            document_source = "unknown"
            doc_chunk_created = 0
            doc_chunk_reused = 0
            doc_chunk_recovered = 0
            doc_chunk_failed = 0
            doc_embedding_upserted = 0
            doc_embedding_failed = 0

            # Intento 1: recuperar document_id desde state (corridas previas).
            document_id = parse_int(state.documents.get(bucket_key))
            if document_id is not None and document_id <= 0:
                # -1 indica simulacion de dry-run anterior; no sirve como ID real.
                document_id = None
            if document_id is not None:
                report["documents"]["reused_from_state"] += 1
                document_source = "state_reuse"
                print(
                    "  [SKIP] document already tracked in state/backend; "
                    f"bucket_key={bucket_key} document_id={document_id}"
                )
            else:
                if args.dry_run:
                    # Simula creacion y guarda marcador en state.
                    document_id = -1
                    state.documents[bucket_key] = document_id
                    report["documents"]["created"] += 1
                    document_source = "dry_run_create"
                    print(f"  [DRY] would create document bucket_key={bucket_key}")
                else:
                    # Intento 2: crear documento real via API.
                    doc_status, doc_response = client.create_document(document_payload)
                    if doc_status in {200, 201} and isinstance(doc_response, dict):
                        parsed_doc_id = parse_int(doc_response.get("id"))
                        if parsed_doc_id is not None:
                            document_id = parsed_doc_id
                            state.documents[bucket_key] = parsed_doc_id
                        report["documents"]["created"] += 1
                        document_source = "api_create"
                        print(f"  [OK] document created id={document_id}")
                    else:
                        # Si falla crear documento (p.ej. bucket_key duplicado), intenta recuperarlo por chunks.
                        chunk_templates = document.get("chunks", []) if isinstance(document.get("chunks"), list) else []
                        if case_id not in project_chunks_cache:
                            # Trae lista de chunks una vez por proyecto y la cachea.
                            list_status, list_payload = client.list_project_chunks(case_id)
                            if list_status == 200 and isinstance(list_payload, list):
                                project_chunks_cache[case_id] = list_payload
                            else:
                                project_chunks_cache[case_id] = []

                        recovered_doc_id = recover_document_id_from_chunks(
                            project_chunks_cache.get(case_id, []),
                            chunk_templates,
                        )
                        if recovered_doc_id is not None:
                            # Recuperacion exitosa: reusa documento ya existente.
                            document_id = recovered_doc_id
                            state.documents[bucket_key] = recovered_doc_id
                            report["documents"]["recovered_from_chunks"] += 1
                            document_source = "backend_recovered_from_chunks"
                            print(
                                "  [OK] backend already had this document; "
                                f"recovered id={document_id} from project chunk list"
                            )
                        else:
                            report["documents"]["failed"] += 1
                            report["documents"]["errors"].append(
                                {
                                    "doc_index": doc_idx,
                                    "case_id": case_id,
                                    "bucket_key": bucket_key,
                                    "status": doc_status,
                                    "response": doc_response,
                                }
                            )
                            if (
                                doc_status == 400
                                and isinstance(doc_response, dict)
                                and isinstance(doc_response.get("bucket_key"), list)
                            ):
                                print(
                                    "  [WARN] backend reports bucket_key already exists, "
                                    "but uploader could not recover document_id from chunk list"
                                )
                            print(f"  [ERR] document create failed and recovery failed status={doc_status}")
                            continue

            if document_id is None:
                # Si no hay ID de documento, no se puede crear chunks/embeddings.
                report["documents"]["failed"] += 1
                report["documents"]["errors"].append(
                    {
                        "doc_index": doc_idx,
                        "case_id": case_id,
                        "bucket_key": bucket_key,
                        "reason": "missing_document_id_after_create",
                    }
                )
                continue

            chunks = document.get("chunks", []) if isinstance(document.get("chunks"), list) else []

            if case_id not in project_chunks_cache:
                if args.dry_run:
                    # En dry-run no se consulta backend; cache vacia local.
                    project_chunks_cache[case_id] = []
                else:
                    # Carga inicial de chunks existentes para recuperaciones de IDs.
                    list_status, list_payload = client.list_project_chunks(case_id)
                    project_chunks_cache[case_id] = list_payload if (list_status == 200 and isinstance(list_payload, list)) else []

            # Referencia corta para no hacer dict.get repetidamente.
            chunks_cache = project_chunks_cache.get(case_id, [])

            for chunk in chunks:
                processed_chunks_count += 1
                chunk_create = chunk.get("document_chunk_create_payload_template", {})
                embedding_create = chunk.get("document_chunk_embedding_create_payload_template", {})

                # Campos minimos que identifican un chunk.
                chunk_index = parse_int(chunk_create.get("chunk_index"))
                chunk_strategy = normalize_text(chunk_create.get("chunk_strategy")) or "char-window-overlap"
                chunk_text = normalize_text(chunk_create.get("text"))

                if chunk_index is None or not chunk_text:
                    # Sin indice o texto el chunk no es utilizable.
                    report["chunks"]["failed"] += 1
                    doc_chunk_failed += 1
                    report["chunks"]["errors"].append(
                        {
                            "case_id": case_id,
                            "bucket_key": bucket_key,
                            "reason": "invalid_chunk_template",
                            "chunk": chunk_create,
                        }
                    )
                    continue

                state_key = build_chunk_state_key(bucket_key, chunk_index, chunk_strategy)
                chunk_id = parse_int(state.chunks.get(state_key))
                if chunk_id is not None and chunk_id <= 0:
                    chunk_id = None

                if chunk_id is not None:
                    # Reuso directo desde state.
                    report["chunks"]["reused_from_state"] += 1
                    doc_chunk_reused += 1
                else:
                    # Payload de creacion de chunk.
                    create_payload = {
                        "document_id": document_id,
                        "chunk_index": chunk_index,
                        "text": chunk_text,
                        "chunk_strategy": chunk_strategy,
                        "start_char": parse_int(chunk_create.get("start_char")),
                        "end_char": parse_int(chunk_create.get("end_char")),
                    }

                    if args.dry_run:
                        # Marca simulacion de chunk sin POST real.
                        chunk_id = -1
                        state.chunks[state_key] = chunk_id
                        report["chunks"]["created"] += 1
                        doc_chunk_created += 1
                    else:
                        # Intento primario de creacion.
                        chunk_status, chunk_response = client.create_chunk(create_payload)
                        if chunk_status in {200, 201} and isinstance(chunk_response, dict):
                            parsed_chunk_id = parse_int(chunk_response.get("id"))
                            if parsed_chunk_id is not None:
                                chunk_id = parsed_chunk_id
                                state.chunks[state_key] = parsed_chunk_id
                            report["chunks"]["created"] += 1
                            doc_chunk_created += 1
                            # Mantiene caché local para recuperar IDs sin repetir llamadas GET.
                            if isinstance(chunk_response, dict):
                                chunks_cache.append(chunk_response)
                        else:
                            # Intento secundario: recuperar chunk existente en cache listada.
                            recovered_chunk_id = recover_chunk_id_from_cache(
                                chunks_cache,
                                document_id=document_id,
                                chunk_index=chunk_index,
                                chunk_strategy=chunk_strategy,
                                expected_text=chunk_text,
                            )
                            if recovered_chunk_id is not None:
                                chunk_id = recovered_chunk_id
                                state.chunks[state_key] = recovered_chunk_id
                                report["chunks"]["recovered_from_list"] += 1
                                doc_chunk_recovered += 1
                            else:
                                # Si no se pudo crear ni recuperar, se registra error y sigue.
                                report["chunks"]["failed"] += 1
                                doc_chunk_failed += 1
                                report["chunks"]["errors"].append(
                                    {
                                        "case_id": case_id,
                                        "bucket_key": bucket_key,
                                        "document_id": document_id,
                                        "chunk_index": chunk_index,
                                        "status": chunk_status,
                                        "response": chunk_response,
                                    }
                                )
                                continue

                if chunk_id is None:
                    # Guard clause de seguridad antes de embedding.
                    report["chunks"]["failed"] += 1
                    doc_chunk_failed += 1
                    continue

                # source_text: usa template de embedding o fallback al texto del chunk.
                source_text = normalize_text(embedding_create.get("source_text")) or chunk_text
                embedding_payload = {
                    "chunk_id": chunk_id,
                    "source_text": source_text,
                }

                if args.dry_run:
                    # Cuenta como upsert simulado.
                    report["embeddings"]["upserted"] += 1
                    doc_embedding_upserted += 1
                    continue

                # En backend este endpoint tiene comportamiento tipo upsert.
                emb_status, emb_response = client.create_embedding(embedding_payload)
                if emb_status in {200, 201}:
                    report["embeddings"]["upserted"] += 1
                    doc_embedding_upserted += 1
                else:
                    report["embeddings"]["failed"] += 1
                    doc_embedding_failed += 1
                    report["embeddings"]["errors"].append(
                        {
                            "case_id": case_id,
                            "bucket_key": bucket_key,
                            "chunk_id": chunk_id,
                            "status": emb_status,
                            "response": emb_response,
                        }
                    )

                if log_chunk_every and processed_chunks_count % log_chunk_every == 0:
                    elapsed_chunks = perf_now() - docs_started_at
                    print(
                        "    [CHUNK PROGRESS] "
                        f"processed={processed_chunks_count} "
                        f"created={report['chunks']['created']} "
                        f"reused={report['chunks']['reused_from_state']} "
                        f"recovered={report['chunks']['recovered_from_list']} "
                        f"failed={report['chunks']['failed']} "
                        f"elapsed={format_duration(elapsed_chunks)} "
                        f"rate={format_rate(processed_chunks_count, elapsed_chunks, 'chunks')}"
                    )

            doc_elapsed_seconds = perf_now() - doc_started_at
            keep_top_slowest(
                slowest_documents,
                {
                    "doc_index": doc_idx,
                    "case_id": case_id,
                    "bucket_key": bucket_key,
                    "elapsed_seconds": round(doc_elapsed_seconds, 6),
                },
                limit=12,
            )

            if log_document_every and doc_idx % log_document_every == 0:
                print(
                    "  [DOC TIME] "
                    f"doc={doc_idx}/{total_documents} "
                    f"duration={format_duration(doc_elapsed_seconds)}"
                )

            print(
                "  [DOC RESULT] "
                f"source={document_source} "
                f"chunks(created={doc_chunk_created}, reused={doc_chunk_reused}, recovered={doc_chunk_recovered}, failed={doc_chunk_failed}) "
                f"embeddings(upserted={doc_embedding_upserted}, failed={doc_embedding_failed})"
            )

    phase_timings["upload_docs_chunks_embeddings_seconds"] = perf_now() - docs_started_at
    print(
        "[TIME] upload docs/chunks/embeddings: "
        f"{format_duration(phase_timings['upload_docs_chunks_embeddings_seconds'])} "
        f"(documents_created={report['documents']['created']} "
        f"chunks_created={report['chunks']['created']} "
        f"embeddings_upserted={report['embeddings']['upserted']})"
    )

    # 8) Persistir estado y emitir reporte final para trazabilidad de la corrida.
    persist_started_at = perf_now()
    # Guarda referencias de entrada utilizadas en esta ejecucion.
    state.meta["last_analysis_json"] = str(analysis_path)
    state.meta["last_embeddings_json"] = str(embeddings_path) if embeddings_path else ""
    state.meta["last_run_finished_at"] = now_iso()
    # Escribe state actualizado en disco.
    state.save()

    # Completa metadatos finales del reporte.
    report["finished_at"] = now_iso()
    report["state_path"] = str(state.path)
    report["log_path"] = str(log_path)

    # Si no se define --report-path, usa nombre timestampado junto al script.
    report_path = Path(args.report_path).resolve() if args.report_path else base_dir / f"backend_upload_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"

    phase_timings["persist_state_and_report_seconds"] = perf_now() - persist_started_at
    phase_timings["total_runtime_seconds"] = perf_now() - run_started_at
    report["timings"] = {key: round(value, 6) for key, value in phase_timings.items()}
    report["http_metrics"] = client.export_http_metrics()
    report["slowest_documents"] = slowest_documents

    write_json(report_path, report)

    # Resumen corto de la corrida para lectura rapida en consola.
    print("\n=== Summary ===")
    print(f"projects existing: {report['projects']['existing']}")
    print(f"projects created: {report['projects']['created']}")
    print(f"projects failed: {report['projects']['failed']}")
    print(f"observations created: {report['observations']['created']}")
    print(f"observations skipped by state: {report['observations']['skipped_by_state']}")
    print(f"documents created: {report['documents']['created']}")
    print(f"documents reused from state: {report['documents']['reused_from_state']}")
    print(f"chunks created: {report['chunks']['created']}")
    print(f"embeddings upserted: {report['embeddings']['upserted']}")

    print("\n=== Timing Summary ===")
    for key in [
        "input_loading_seconds",
        "backend_client_init_seconds",
        "ensure_projects_seconds",
        "upload_observations_seconds",
        "upload_docs_chunks_embeddings_seconds",
        "persist_state_and_report_seconds",
        "total_runtime_seconds",
    ]:
        if key in phase_timings:
            print(f"{key}: {format_duration(phase_timings[key])}")

    http_metrics = report.get("http_metrics", {}) if isinstance(report, dict) else {}
    request_count = int(http_metrics.get("request_count", 0)) if isinstance(http_metrics, dict) else 0
    request_seconds = float(http_metrics.get("total_seconds", 0.0)) if isinstance(http_metrics, dict) else 0.0
    print("\n=== HTTP Summary ===")
    print(f"http requests: {request_count}")
    print(f"http total time: {format_duration(request_seconds)}")
    print(f"http average: {format_duration(request_seconds / request_count) if request_count > 0 else '0ms'}")
    if isinstance(http_metrics, dict):
        print(f"retry forever: {http_metrics.get('retry_forever')}")
        print(f"transient retry events: {http_metrics.get('transient_retry_events', 0)}")
        print(f"connection exceptions: {http_metrics.get('connection_exceptions', 0)}")
    print(f"log file: {log_path}")
    print(f"report: {report_path}")


if __name__ == "__main__":
    try:
        # Permite ejecutar como script standalone.
        main()
    except KeyboardInterrupt:
        # Exit code 130 = interrupcion por Ctrl+C.
        print("Interrupted by user")
        sys.exit(130)
