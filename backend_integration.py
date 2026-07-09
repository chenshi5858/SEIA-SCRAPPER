"""Módulo de integración directa con el backend API.

Proporciona un cliente HTTP y funciones helper para que el scraper
suba datos directamente al backend mientras scrapea, sin intermediarios.

Endpoints usados:
  - POST /api/core/projects/upsert/
  - POST /api/core/observations/upsert/
  - POST /api/core/observations/check-signatures/
  - POST /api/docs/documents/upsert/
  - POST /api/docs/document-chunks/upsert/
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import unicodedata
from datetime import datetime
from typing import Any
from urllib.parse import urljoin

import requests


TRANSIENT_HTTP_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}
TRANSIENT_ERROR_PATTERNS = (
    "connection error",
    "connection aborted",
    "connection reset",
    "connection refused",
    "could not connect",
    "connection timed out",
    "connect timeout",
    "read timed out",
    "read timeout",
    "timed out",
    "name resolution",
    "nameresolutionerror",
    "failed to resolve",
    "getaddrinfo failed",
    "temporary failure in name resolution",
    "dns",
    "temporarily unavailable",
    "remote end closed connection",
    "max retries exceeded",
    "endpointconnectionerror",
    "endpoint connection",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "too many requests",
    "rate limit",
)


def is_transient_network_error(error: Exception) -> bool:
    if isinstance(error, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True

    response = getattr(error, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code in TRANSIENT_HTTP_STATUS_CODES:
        return True

    text = str(error or "").lower()
    return any(pattern in text for pattern in TRANSIENT_ERROR_PATTERNS)


def retry_wait_seconds(attempt: int) -> int:
    return min(300, 2 ** min(max(attempt, 1), 8))


# ---------------------------------------------------------------------------
# Normalización de texto (standalone, sin depender del uploader original)
# ---------------------------------------------------------------------------

def normalize_text(value: Any) -> str:
    """Normaliza texto para payloads del backend."""
    if value is None:
        return ""
    text = str(value).strip()
    text = unicodedata.normalize("NFC", text)
    return text


def normalize_text_list(value: Any) -> list[str]:
    """Normalize a sequence of text values for JSON/API payloads."""
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = [value]
    else:
        try:
            raw_items = list(value)
        except TypeError:
            raw_items = [value]

    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = normalize_text(item)
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(text)
    return normalized


def sha1_text(value: str) -> str:
    """SHA1 hex digest para firmas de deduplicación."""
    return hashlib.sha1(value.encode("utf-8", errors="ignore")).hexdigest()


def normalize_backend_date(value: Any, default: str = "1970-01-01") -> str:
    """Normaliza fecha al formato YYYY-MM-DD para el backend."""
    raw = normalize_text(value)
    if not raw:
        return default

    # Intenta formatos comunes chilenos
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return default


def normalize_backend_datetime(value: Any, fallback_date: str = "") -> str:
    """Normaliza fecha/hora al formato ISO para received_at."""
    raw = normalize_text(value)
    if not raw:
        raw = normalize_text(fallback_date)
    if not raw:
        return "1970-01-01T00:00:00Z"

    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return "1970-01-01T00:00:00Z"


def safe_int(value: Any, default: int = 0) -> int:
    """Convierte a int de forma segura."""
    try:
        raw = str(value).strip().replace(",", "").replace(".", "")
        return int(raw)
    except (ValueError, TypeError):
        return default


# ---------------------------------------------------------------------------
# Firma de observación (solo campos deterministas del SEA)
# ---------------------------------------------------------------------------

def build_observation_signature(
    case_id: int | str,
    folio: str = "",
    issuer: str = "",
    received_at: str = "",
    recipient: str = "",
    url_doc_original: str = "",
) -> str:
    """Construye firma SHA1 determinista para deduplicar observaciones.

    IMPORTANTE: Solo usa campos que vienen del sitio web del SEA.
    NO incluye campos generados por OpenAI (content, answer, answer_ice).
    """
    parts = [
        str(case_id).strip(),
        normalize_text(folio),
        normalize_text(issuer),
        normalize_text(received_at),
        normalize_text(recipient),
        normalize_text(url_doc_original),
    ]
    return sha1_text("|".join(parts))


# ---------------------------------------------------------------------------
# Payloads para el backend
# ---------------------------------------------------------------------------

def build_project_payload(
    case_id: int | str,
    project_url: str = "",
    name: str = "",
    presentation_type: str = "",
    commune: str = "",
    region: str = "",
    project_type: str = "",
    regulation: str = "",
    holder: str = "",
    investment_mmusd: str = "0",
    submitted_at: str = "",
    status: str = "",
    has_administrative_appeal: bool = False,
    description: str | None = None,
) -> dict[str, Any]:
    """Construye payload para POST /api/core/projects/upsert/."""

    # Mapeo de estados del SEA al backend
    status_map = {
        "aprobado": "approved",
        "rechazado": "rejected",
        "caducado": "expired",
        "desistido": "withdrawn",
        "no calificado": "not_qualified",
        "no admitido a tramitación": "not_qualified",
        "revocado": "revoked",
    }
    backend_status = status_map.get(
        normalize_text(status).lower(), "approved"
    )

    # Mapeo de tipo de presentación
    ptype = normalize_text(presentation_type).upper()
    if "EIA" in ptype:
        ptype = "EIA"
    else:
        ptype = "DIA"

    # Inversión: limpiar formato chileno
    inv_raw = normalize_text(investment_mmusd)
    inv_raw = re.sub(r"[^\d.,]", "", inv_raw)
    inv_raw = inv_raw.replace(".", "").replace(",", ".")
    try:
        inv_val = float(inv_raw) if inv_raw else 0.0
    except ValueError:
        inv_val = 0.0

    payload = {
        "case_id": safe_int(case_id),
        "project_url": normalize_text(project_url) or f"https://seia.sea.gob.cl/expediente/expediente.php?id_expediente={case_id}",
        "name": normalize_text(name) or f"Proyecto {case_id}",
        "presentation_type": ptype,
        "commune": normalize_text(commune) or "Sin comuna",
        "region": normalize_text(region),
        "project_type": normalize_text(project_type) or "Sin tipo",
        "regulation": normalize_text(regulation),
        "holder": normalize_text(holder) or "Sin titular",
        "investment_mmusd": f"{inv_val:.2f}",
        "submitted_at": normalize_backend_date(submitted_at),
        "status": backend_status,
        "has_administrative_appeal": bool(has_administrative_appeal),
    }

    description_text = normalize_text(description)
    if description_text:
        payload["description"] = description_text

    return payload


def build_observation_payload(
    case_id: int | str,
    folio: str = "",
    sender: str = "",
    addressee: str = "",
    date: str = "",
    url_doc_original: str = "",
    content: str = "",
    content_summary: str = "",
    answer_ice: str = "",
    answer_expediente: str = "",
    project_holder: str = "",
    project_submitted_at: str = "",
) -> dict[str, Any]:
    """Construye payload para POST /api/core/observations/upsert/.

    Incluye el cálculo de la firma determinista.
    """
    issuer = normalize_text(sender) or normalize_text(project_holder) or "SEIA"
    recipient = normalize_text(addressee)

    # Contenido: prioriza resumen, luego contenido completo
    obs_content = normalize_text(content_summary) or normalize_text(content)
    if not obs_content:
        obs_content = "No se pudo extraer contenido de observacion"

    answer = normalize_text(answer_expediente)
    ice = normalize_text(answer_ice)
    if answer == ice:
        answer = ""

    received_at = normalize_backend_datetime(date, fallback_date=project_submitted_at)

    obs_folio = normalize_text(folio)
    if not obs_folio:
        obs_folio = f"{case_id}-obs"

    signature = build_observation_signature(
        case_id=case_id,
        folio=obs_folio,
        issuer=issuer,
        received_at=received_at,
        recipient=recipient,
        url_doc_original=normalize_text(url_doc_original),
    )

    return {
        "project_case_id": safe_int(case_id),
        "folio": obs_folio[:255],
        "issuer": issuer,
        "received_at": received_at,
        "recipient": recipient,
        "content": obs_content,
        "answer": answer,
        "answer_ice": ice,
        "observation_signature": signature,
    }


def build_document_payload(
    project_case_id: int | str,
    original_filename: str,
    bucket_key: str,
    title: str = "",
    document_type: str = "OTROS",
    sea_submitted_at: str = "",
    uploaded_by: str = "",
    recipient: str = "",
    recipient_details: list[str] | None = None,
) -> dict[str, Any]:
    """Construye payload para POST /api/docs/documents/upsert/."""
    recipient_details_list = normalize_text_list(recipient_details)
    recipient_text = normalize_text(recipient)
    if len(recipient_text) > 255:
        recipient_text = recipient_text[:252].rstrip() + "..."

    return {
        "project_case_id": safe_int(project_case_id),
        "original_filename": normalize_text(original_filename),
        "bucket_key": normalize_text(bucket_key),
        "title": normalize_text(title) or normalize_text(original_filename),
        "document_type": document_type,
        "sea_submitted_at": normalize_backend_date(sea_submitted_at, default=datetime.utcnow().strftime('%Y-%m-%d')),
        "uploaded_by": normalize_text(uploaded_by) or "SEIA Scraper",
        "recipient": recipient_text,
        "recipient_details": recipient_details_list,
    }


def build_chunk_payload(
    document_id: int,
    chunk_index: int,
    text_content: str,
    strategy: str = "char-window-overlap",
    embedding: list[float] | None = None,
    embedding_model: str = "text-embedding-3-small",
    embedding_dimension: int | None = None,
) -> dict[str, Any]:
    """Construye payload para POST /api/docs/document-chunks/upsert/."""
    payload = {
        "document_id": safe_int(document_id),
        "chunk_index": safe_int(chunk_index),
        "text": normalize_text(text_content),
        "chunk_strategy": normalize_text(strategy),
    }
    if embedding:
        payload["embedding"] = embedding
        payload["embedding_model"] = embedding_model
        payload["embedding_dimension"] = embedding_dimension or len(embedding)
    return payload


def build_icsara_observation_signature(
    document_id: int | str,
    observation_index: str,
) -> str:
    """Construye firma SHA1 para deduplicar observaciones ICSARA.

    Usa document_id + observation_index como clave de unicidad.
    """
    parts = [
        str(document_id).strip(),
        normalize_text(observation_index),
    ]
    return sha1_text("|".join(parts))


def build_icsara_observation_payload(
    document_id: int,
    project_case_id: int | str,
    observation_index: str,
    chapter: str = "",
    content: str = "",
) -> dict[str, Any]:
    """Construye payload para POST /api/core/icsara-observations/upsert/.

    Incluye el cálculo de la firma determinista.
    """
    signature = build_icsara_observation_signature(
        document_id=document_id,
        observation_index=observation_index,
    )

    chapter_text = normalize_text(chapter)
    if len(chapter_text) > 500:
        chapter_text = chapter_text[:497].rstrip() + "..."

    return {
        "document_id": safe_int(document_id),
        "project_case_id": safe_int(project_case_id),
        "observation_index": normalize_text(observation_index),
        "chapter": chapter_text,
        "content": normalize_text(content) or "Sin contenido extraíble",
        "observation_signature": signature,
    }


# ---------------------------------------------------------------------------
# Cliente HTTP para el backend
# ---------------------------------------------------------------------------

class BackendClient:
    """Cliente HTTP para los endpoints upsert del backend.

    Uso:
        client = BackendClient(core_root="https://sea-core.../api/core/")
        client.upsert_project({...})
        client.check_signatures(["sig1", "sig2"])
        client.upsert_observation({...})
    """

    def __init__(
        self,
        core_root: str = "",
        docs_root: str = "",
        api_key: str = "",
        timeout: int = 60,
    ):
        self.core_root = (core_root or os.getenv("BACKEND_CORE_API_ROOT", "")).rstrip("/") + "/"
        self.docs_root = (docs_root or os.getenv("BACKEND_DOCS_API_ROOT", "")).rstrip("/") + "/"
        self.api_key = (api_key or os.getenv("SEA_API_KEY", "")).strip()
        self.timeout = timeout

        if not self.api_key:
            raise ValueError(
                "SEA_API_KEY no esta configurada. Agregala al archivo .env del scraper."
            )

        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SEIA-Scraper/2.0",
        })

        # Endpoint URLs
        self.projects_upsert_url = urljoin(self.core_root, "projects/upsert/")
        self.observations_upsert_url = urljoin(self.core_root, "observations/upsert/")
        self.observations_check_url = urljoin(self.core_root, "observations/check-signatures/")
        self.icsara_observations_upsert_url = urljoin(self.core_root, "icsara-observations/upsert/")
        self.documents_upsert_url = urljoin(self.docs_root, "documents/upsert/")
        self.chunks_upsert_url = urljoin(self.docs_root, "document-chunks/upsert/")

    def _post_json_with_retries(
        self,
        url: str,
        payload: dict[str, Any],
        label: str,
    ) -> requests.Response:
        """POST JSON and retry transient network/backend failures indefinitely."""
        attempt = 1
        while True:
            try:
                resp = self.session.post(
                    url,
                    json=payload,
                    timeout=self.timeout,
                )
                if resp.status_code in TRANSIENT_HTTP_STATUS_CODES:
                    wait = retry_wait_seconds(attempt)
                    print(
                        f"[WARN] {label}: HTTP {resp.status_code}; "
                        f"reintentando en {wait}s (intento {attempt}, sin limite)"
                    )
                    time.sleep(wait)
                    attempt += 1
                    continue
                return resp
            except Exception as e:
                if is_transient_network_error(e):
                    wait = retry_wait_seconds(attempt)
                    print(
                        f"[WARN] {label}: error transitorio; reintentando en {wait}s "
                        f"(intento {attempt}, sin limite): {e}"
                    )
                    time.sleep(wait)
                    attempt += 1
                    continue
                raise

    def upsert_project(self, payload: dict[str, Any]) -> tuple[str, int | None]:
        """Upsert proyecto. Returns (action, project_id)."""
        try:
            resp = self._post_json_with_retries(
                self.projects_upsert_url,
                payload,
                "project upsert",
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                return data.get("action", "created"), data.get("id")
            else:
                print(f"[ERR] project upsert failed: {resp.status_code} {resp.text[:200]}")
                return "failed", None
        except Exception as e:
            print(f"[ERR] project upsert error: {e}")
            return "failed", None

    def check_signatures(
        self, signatures: list[str], batch_size: int = 400
    ) -> dict[str, dict[str, Any]]:
        """Consulta cuáles firmas ya existen en la base de datos.

        Returns:
            Dict[signature -> observation_data] para las que existen.
        """
        existing: dict[str, dict[str, Any]] = {}

        for i in range(0, len(signatures), batch_size):
            batch = signatures[i : i + batch_size]
            try:
                resp = self._post_json_with_retries(
                    self.observations_check_url,
                    {"signatures": batch},
                    "observation check-signatures",
                )
                if resp.status_code == 200:
                    data = resp.json()
                    existing.update(data.get("existing", {}))
            except Exception as e:
                print(f"[WARN] check-signatures failed: {e}")

        return existing

    def upsert_observation(self, payload: dict[str, Any]) -> tuple[str, int | None]:
        """Upsert observación. Returns (action, observation_id)."""
        try:
            resp = self._post_json_with_retries(
                self.observations_upsert_url,
                payload,
                "observation upsert",
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                return data.get("action", "created"), data.get("id")
            else:
                print(f"[ERR] observation upsert failed: {resp.status_code} {resp.text[:200]}")
                return "failed", None
        except Exception as e:
            print(f"[ERR] observation upsert error: {e}")
            return "failed", None

    def upsert_document(self, payload: dict[str, Any]) -> tuple[str, int | None]:
        """Upsert documento. Returns (action, document_id)."""
        try:
            resp = self._post_json_with_retries(
                self.documents_upsert_url,
                payload,
                "document upsert",
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                return data.get("action", "created"), data.get("id")
            else:
                print(f"[ERR] document upsert failed: {resp.status_code} {resp.text[:200]}")
                return "failed", None
        except Exception as e:
            print(f"[ERR] document upsert error: {e}")
            return "failed", None

    def upsert_document_chunk(self, payload: dict[str, Any]) -> tuple[str, int | None]:
        """Upsert document chunk with embedding. Returns (action, chunk_id)."""
        try:
            resp = self._post_json_with_retries(
                self.chunks_upsert_url,
                payload,
                "document chunk upsert",
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                return data.get("action", "created"), data.get("id")
            else:
                print(f"[ERR] chunk upsert failed: {resp.status_code} {resp.text[:200]}")
                return "failed", None
        except Exception as e:
            print(f"[ERR] chunk upsert error: {e}")
            return "failed", None

    def upsert_icsara_observation(self, payload: dict[str, Any]) -> tuple[str, int | None]:
        """Upsert observación ICSARA. Returns (action, icsara_observation_id)."""
        try:
            resp = self._post_json_with_retries(
                self.icsara_observations_upsert_url,
                payload,
                "ICSARA observation upsert",
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                return data.get("action", "created"), data.get("id")
            else:
                print(f"[ERR] ICSARA observation upsert failed: {resp.status_code} {resp.text[:200]}")
                return "failed", None
        except Exception as e:
            print(f"[ERR] ICSARA observation upsert error: {e}")
            return "failed", None
