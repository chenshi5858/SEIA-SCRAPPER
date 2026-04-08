#!/usr/bin/env python3
"""Upload SEIA data to core/docs backend APIs.

This script is intentionally independent from seia_scraper_s3.py and consumes the
artifacts produced by the scraper pipeline:
- analisis_observaciones_*.json (projects + observations)
- payload_embeddings_backend_*.json (documents + chunks + source_text for embeddings)
- seia_observaciones.xlsx (extra project metadata needed by core/projects)

Important backend constraints discovered from sea_backend-main:
- core/projects requires commune_id and project_type_id (PK ids)
- core/observations can use project_case_id
- docs/documents can use project_case_id
- docs/document-chunks requires document_id
- docs/document-chunk-embeddings requires chunk_id + source_text and is upsert-like

Because there is no public API endpoint to list communes/project types, this script
supports mapping files for those ids when creating missing projects.
"""

from __future__ import annotations

import argparse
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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ensure_trailing_slash(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    return text if text.endswith("/") else text + "/"


def absolutize_url(url: str, base_root: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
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
            return parsed_target._replace(scheme=parsed_base.scheme).geturl()
        return text
    parsed = urlparse(base_root)
    if text.startswith("/"):
        return f"{parsed.scheme}://{parsed.netloc}{text}"
    return urljoin(base_root, text)


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def norm_token(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "none"}:
        return ""
    return text


def resolve_column(columns: list[str], *candidates: str) -> str | None:
    desired = {norm_token(candidate) for candidate in candidates}
    for column in columns:
        if norm_token(column) in desired:
            return column
    return None


def parse_int(value: Any) -> int | None:
    text = normalize_text(value)
    if not text:
        return None
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    try:
        return int(text)
    except Exception:
        return None


def parse_bool(value: Any, default: bool = False) -> bool:
    text = norm_token(value)
    if not text:
        return default
    return text in {"si", "s", "yes", "true", "1", "on", "y"}


def normalize_decimal_str(value: Any, default: str = "0.00") -> str:
    text = normalize_text(value)
    if not text:
        return default

    # Handle common Spanish numeric formats, e.g. 1.234,56 or 86,0000
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")

    try:
        number = float(text)
        return f"{number:.2f}"
    except Exception:
        return default


def normalize_backend_date(value: Any, default: str = "1970-01-01") -> str:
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
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except Exception:
            pass

    try:
        return pd.to_datetime(text, dayfirst=True, errors="raise").strftime("%Y-%m-%d")
    except Exception:
        return default


def normalize_backend_datetime(value: Any, fallback_date: Any = None) -> str:
    text = normalize_text(value)
    if not text:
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
            return dt.isoformat() + "Z"
        except Exception:
            pass

    if text:
        try:
            return pd.to_datetime(text, dayfirst=True, errors="raise").to_pydatetime().isoformat() + "Z"
        except Exception:
            pass

    return now_iso()


def normalize_status(value: Any) -> str:
    text = normalize_text(value)
    if not text:
        return "approved"
    key = normalize_text(text).lower()
    return STATUS_MAP.get(key, STATUS_MAP.get(norm_token(text), "approved"))


def safe_folio(case_id: int, obs: dict[str, Any], obs_index: int) -> str:
    existing = normalize_text(obs.get("folio"))
    if existing:
        return existing[:255]

    url_doc = normalize_text(obs.get("URL_doc"))
    if url_doc:
        fragment = url_doc.rstrip("/").split("/")[-1]
        fragment = re.sub(r"[^a-zA-Z0-9_.-]", "_", fragment)
        if fragment:
            return f"{case_id}-{fragment}"[:255]

    return f"{case_id}-obs-{obs_index:04d}"[:255]


def sha1_text(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", errors="ignore")).hexdigest()


def find_latest_file(base_dir: Path, prefix: str, suffix: str) -> Path | None:
    matches = sorted(base_dir.glob(f"{prefix}*{suffix}"))
    return matches[-1] if matches else None


def build_observation_signature(case_id: int, payload: dict[str, Any]) -> str:
    parts = [
        str(case_id),
        normalize_text(payload.get("folio")),
        normalize_text(payload.get("issuer")),
        normalize_text(payload.get("received_at")),
        normalize_text(payload.get("recipient")),
        normalize_text(payload.get("content")),
        normalize_text(payload.get("answer")),
    ]
    return sha1_text("|".join(parts))


def build_chunk_state_key(bucket_key: str, chunk_index: int, chunk_strategy: str) -> str:
    return f"{bucket_key}|{chunk_index}|{chunk_strategy}"


def load_flexible_map(path: Path | None) -> dict[str, int]:
    if path is None:
        return {}
    payload = read_json(path, {})
    mapping: dict[str, int] = {}

    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, dict):
                mapped = parse_int(value.get("id"))
            else:
                mapped = parse_int(value)
            if mapped is not None:
                mapping[str(key)] = mapped
        return mapping

    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            mapped = parse_int(item.get("id"))
            if mapped is None:
                continue
            key = normalize_text(item.get("key"))
            if key:
                mapping[key] = mapped
            code = normalize_text(item.get("code"))
            if code:
                mapping[code] = mapped
            commune = normalize_text(item.get("commune"))
            region = normalize_text(item.get("region"))
            if commune:
                mapping[commune] = mapped
            if commune and region:
                mapping[f"{region}|{commune}"] = mapped

    return mapping


class UploadState:
    def __init__(self, path: Path):
        self.path = path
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
        self.projects: dict[str, int] = {str(k): int(v) for k, v in payload.get("projects", {}).items()}
        self.documents: dict[str, int] = {str(k): int(v) for k, v in payload.get("documents", {}).items()}
        self.chunks: dict[str, int] = {str(k): int(v) for k, v in payload.get("chunks", {}).items()}
        self.observations: dict[str, int] = {str(k): int(v) for k, v in payload.get("observations", {}).items()}
        self.meta: dict[str, Any] = dict(payload.get("meta", {}))

    def save(self) -> None:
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
    def __init__(
        self,
        core_root: str,
        docs_root: str,
        auth_token: str = "",
        auth_scheme: str = "Bearer",
        timeout: int = 60,
        retries: int = 2,
        retry_sleep: float = 1.5,
    ):
        self.core_root = ensure_trailing_slash(core_root)
        self.docs_root = ensure_trailing_slash(docs_root)
        self.timeout = max(int(timeout), 1)
        self.retries = max(int(retries), 0)
        self.retry_sleep = max(float(retry_sleep), 0.1)

        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "SEIA-BackendUploader/1.0",
            }
        )
        if auth_token:
            self.session.headers["Authorization"] = f"{auth_scheme.strip()} {auth_token.strip()}"

        self.core_endpoints = self._discover_root(self.core_root)
        self.docs_endpoints = self._discover_root(self.docs_root)

        self.projects_create_url = absolutize_url(
            str(self.core_endpoints.get("projects_create") or urljoin(self.core_root, "projects/")),
            self.core_root,
        )
        self.project_detail_pattern = str(
            self.core_endpoints.get("project_detail") or "/api/core/projects/<case_id>/"
        )
        self.observations_create_url = absolutize_url(
            str(self.core_endpoints.get("observations_create") or urljoin(self.core_root, "observations/")),
            self.core_root,
        )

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

    def _discover_root(self, root_url: str) -> dict[str, Any]:
        try:
            response = self._request("GET", root_url)
            if response.status_code == 200:
                payload = self._json_or_text(response)
                if isinstance(payload, dict):
                    return payload
        except Exception:
            pass
        return {}

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        last_response: requests.Response | None = None
        for attempt in range(self.retries + 1):
            response = self.session.request(method=method, url=url, timeout=self.timeout, **kwargs)
            last_response = response
            if response.status_code not in {429, 500, 502, 503, 504}:
                return response
            if attempt < self.retries:
                time.sleep(self.retry_sleep * (attempt + 1))

        if last_response is None:
            raise RuntimeError(f"No response for {method} {url}")
        return last_response

    def _json_or_text(self, response: requests.Response) -> Any:
        try:
            return response.json()
        except Exception:
            return {"raw": response.text}

    def get_project(self, case_id: int) -> tuple[int, Any]:
        pattern = self.project_detail_pattern
        if "<case_id>" in pattern:
            endpoint = pattern.replace("<case_id>", str(case_id))
        else:
            endpoint = urljoin(self.core_root, f"projects/{case_id}/")
        url = absolutize_url(endpoint, self.core_root)
        response = self._request("GET", url)
        return response.status_code, self._json_or_text(response)

    def create_project(self, payload: dict[str, Any]) -> tuple[int, Any]:
        response = self._request("POST", self.projects_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_observation(self, payload: dict[str, Any]) -> tuple[int, Any]:
        response = self._request("POST", self.observations_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_document(self, payload: dict[str, Any]) -> tuple[int, Any]:
        response = self._request("POST", self.documents_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_chunk(self, payload: dict[str, Any]) -> tuple[int, Any]:
        response = self._request("POST", self.document_chunks_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def create_embedding(self, payload: dict[str, Any]) -> tuple[int, Any]:
        response = self._request("POST", self.document_chunk_embeddings_create_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def list_project_chunks(self, case_id: int) -> tuple[int, list[dict[str, Any]] | Any]:
        endpoint = self.project_document_chunks_pattern
        if "2129640748" in endpoint:
            endpoint = endpoint.replace("2129640748", str(case_id))
        elif "<case_id>" in endpoint:
            endpoint = endpoint.replace("<case_id>", str(case_id))
        elif "{case_id}" in endpoint:
            endpoint = endpoint.replace("{case_id}", str(case_id))
        else:
            endpoint = urljoin(self.docs_root, f"projects/{case_id}/chunks/")

        url = absolutize_url(endpoint, self.docs_root)
        response = self._request("GET", url)
        payload = self._json_or_text(response)
        if isinstance(payload, list):
            return response.status_code, payload
        if isinstance(payload, dict) and isinstance(payload.get("results"), list):
            return response.status_code, payload.get("results", [])
        return response.status_code, payload


@dataclass
class ProjectRecord:
    case_id: int
    project_url: str
    name: str
    presentation_type: str
    region: str
    commune: str
    project_type_code: str
    holder: str
    investment_mmusd: str
    submitted_at: str
    status: str
    has_administrative_appeal: bool


def load_excel_projects_index(excel_path: Path) -> dict[int, dict[str, Any]]:
    if not excel_path.exists():
        return {}

    df = pd.read_excel(excel_path, sheet_name="Proyectos")
    columns = list(df.columns)

    id_col = resolve_column(columns, "idexpediente")
    if id_col is None:
        return {}

    mapping = {
        "project_url": resolve_column(columns, "urlproyectoparticipacionciudadana", "urlproyecto"),
        "name": resolve_column(columns, "nombredelproyecto"),
        "presentation_type": resolve_column(columns, "tipodepresentacion"),
        "region": resolve_column(columns, "region"),
        "commune": resolve_column(columns, "comuna"),
        "project_type_code": resolve_column(columns, "tipodeproyecto"),
        "holder": resolve_column(columns, "titular"),
        "investment_mmusd": resolve_column(columns, "inversionmmu"),
        "submitted_at": resolve_column(columns, "fechapresentacionfechadeingreso", "fechapresentacion"),
        "status": resolve_column(columns, "estadodelproyecto", "estado"),
        "has_administrative_appeal": resolve_column(columns, "recursosadministrativos"),
    }

    index: dict[int, dict[str, Any]] = {}
    for _, row in df.iterrows():
        case_id = parse_int(row.get(id_col))
        if case_id is None:
            continue
        row_data: dict[str, Any] = {}
        for key, col in mapping.items():
            row_data[key] = row.get(col) if col else ""
        index[case_id] = row_data

    return index


def build_project_lookup_from_analysis(analysis_projects: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    lookup: dict[int, dict[str, Any]] = {}
    for project in analysis_projects:
        case_id = parse_int(project.get("id"))
        if case_id is None:
            continue
        lookup[case_id] = project
    return lookup


def resolve_commune_id(
    record: ProjectRecord,
    commune_map: dict[str, int],
    default_commune_id: int | None,
) -> int | None:
    if default_commune_id is not None:
        return default_commune_id

    normalized_map = {norm_token(key): value for key, value in commune_map.items()}

    raw_commune = normalize_text(record.commune)
    raw_region = normalize_text(record.region)
    if not raw_commune:
        return None

    commune_candidates = [raw_commune]
    commune_candidates.extend(part.strip() for part in re.split(r"[,;/]", raw_commune) if part.strip())

    for commune_candidate in commune_candidates:
        combined = f"{raw_region}|{commune_candidate}" if raw_region else ""
        for candidate in [combined, commune_candidate]:
            candidate = normalize_text(candidate)
            if not candidate:
                continue
            if candidate in commune_map:
                return parse_int(commune_map[candidate])
            token = norm_token(candidate)
            if token in normalized_map:
                return parse_int(normalized_map[token])

    return None


def resolve_project_type_id(
    project_type_code: str,
    project_type_map: dict[str, int],
    default_project_type_id: int | None,
) -> int | None:
    if default_project_type_id is not None:
        return default_project_type_id

    code = normalize_text(project_type_code)
    if not code:
        return None

    normalized_map = {norm_token(key): value for key, value in project_type_map.items()}

    if code in project_type_map:
        return parse_int(project_type_map[code])

    token = norm_token(code)
    if token in normalized_map:
        return parse_int(normalized_map[token])

    return None


def merge_project_data(
    case_id: int,
    analysis_project: dict[str, Any] | None,
    excel_project: dict[str, Any] | None,
) -> ProjectRecord:
    analysis_project = analysis_project or {}
    excel_project = excel_project or {}

    project_url = normalize_text(excel_project.get("project_url")) or normalize_text(analysis_project.get("url"))
    name = normalize_text(excel_project.get("name")) or normalize_text(analysis_project.get("nombre"))

    presentation_type = normalize_text(excel_project.get("presentation_type")) or normalize_text(analysis_project.get("tipo_presentacion"))
    presentation_type = presentation_type.upper() if presentation_type else "DIA"
    if presentation_type not in {"DIA", "EIA"}:
        presentation_type = "DIA"

    region = normalize_text(excel_project.get("region")) or normalize_text(analysis_project.get("region"))
    commune = normalize_text(excel_project.get("commune")) or normalize_text(analysis_project.get("comuna"))
    project_type_code = normalize_text(excel_project.get("project_type_code")) or normalize_text(analysis_project.get("tipo_proyecto"))
    holder = normalize_text(excel_project.get("holder")) or normalize_text(analysis_project.get("titular")) or "SEIA"

    investment_mmusd = normalize_decimal_str(excel_project.get("investment_mmusd") or analysis_project.get("inversion_mmusd"), default="0.00")
    submitted_at = normalize_backend_date(excel_project.get("submitted_at") or analysis_project.get("fecha_presentacion_fecha_ingreso"), default="1970-01-01")
    status = normalize_status(excel_project.get("status") or analysis_project.get("estado"))
    has_administrative_appeal = parse_bool(excel_project.get("has_administrative_appeal"), default=False)

    return ProjectRecord(
        case_id=case_id,
        project_url=project_url,
        name=name,
        presentation_type=presentation_type,
        region=region,
        commune=commune,
        project_type_code=project_type_code,
        holder=holder,
        investment_mmusd=investment_mmusd,
        submitted_at=submitted_at,
        status=status,
        has_administrative_appeal=has_administrative_appeal,
    )


def parse_case_ids(analysis_projects: list[dict[str, Any]], embedding_docs: list[dict[str, Any]]) -> list[int]:
    case_ids: set[int] = set()
    for project in analysis_projects:
        case_id = parse_int(project.get("id"))
        if case_id is not None:
            case_ids.add(case_id)

    for doc in embedding_docs:
        payload = doc.get("documents_create_payload", {}) if isinstance(doc, dict) else {}
        case_id = parse_int(payload.get("project_case_id"))
        if case_id is not None:
            case_ids.add(case_id)

    return sorted(case_ids)


def recover_chunk_id_from_cache(
    chunks_cache: list[dict[str, Any]],
    document_id: int,
    chunk_index: int,
    chunk_strategy: str,
    expected_text: str,
) -> int | None:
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
            continue
        chunk_id = parse_int(chunk.get("id"))
        if chunk_id is not None:
            return chunk_id
    return None


def recover_document_id_from_chunks(
    chunks_cache: list[dict[str, Any]],
    chunk_templates: list[dict[str, Any]],
) -> int | None:
    if not chunks_cache or not chunk_templates:
        return None

    score_by_document: dict[int, int] = {}

    for template in chunk_templates[:3]:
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
            score_by_document[document_id] = score_by_document.get(document_id, 0) + 1

    if not score_by_document:
        return None

    ranked = sorted(score_by_document.items(), key=lambda item: item[1], reverse=True)
    best_id, best_score = ranked[0]
    if best_score <= 0:
        return None

    # Ambiguous top score -> do not guess.
    if len(ranked) > 1 and ranked[1][1] == best_score:
        return None

    return best_id


def build_project_payload(
    record: ProjectRecord,
    commune_id: int,
    project_type_id: int,
) -> dict[str, Any]:
    return {
        "case_id": record.case_id,
        "project_url": record.project_url,
        "name": record.name,
        "presentation_type": record.presentation_type,
        "commune_id": commune_id,
        "project_type_id": project_type_id,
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
    issuer = normalize_text(observation.get("sender")) or normalize_text(project_holder) or "SEIA"
    recipient = normalize_text(observation.get("addressee"))

    content = normalize_text(observation.get("content_summary")) or normalize_text(observation.get("content"))
    if not content:
        content = "No se pudo extraer contenido de observacion"

    answer_ice = normalize_text(observation.get("answer_ice"))
    answer_exp = normalize_text(observation.get("answer_expediente"))
    answer = answer_ice or answer_exp or normalize_text(observation.get("answer"))

    received_at = normalize_backend_datetime(observation.get("date"), fallback_date=project_submitted_at)
    folio = safe_folio(case_id, observation, obs_index)

    return {
        "project_case_id": case_id,
        "folio": folio,
        "issuer": issuer,
        "received_at": received_at,
        "recipient": recipient,
        "content": content,
        "answer": answer,
    }


def limit_list(items: list[Any], limit: int | None) -> list[Any]:
    if limit is None:
        return items
    try:
        parsed = max(int(limit), 0)
    except Exception:
        return items
    if parsed == 0:
        return []
    return items[:parsed]


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Upload SEIA artifacts to backend core/docs APIs")

    p.add_argument("--analysis-json", default=None, help="Path to analisis_observaciones_*.json")
    p.add_argument("--embeddings-json", default=None, help="Path to payload_embeddings_backend_*.json")
    p.add_argument("--excel", default="seia_observaciones.xlsx", help="Path to Excel with Proyectos sheet")

    p.add_argument("--core-root", default=os.getenv("BACKEND_CORE_API_ROOT", DEFAULT_CORE_ROOT), help="Core API root")
    p.add_argument("--docs-root", default=os.getenv("BACKEND_DOCS_API_ROOT", DEFAULT_DOCS_ROOT), help="Docs API root")

    p.add_argument("--auth-token", default=os.getenv("BACKEND_API_TOKEN", ""), help="Optional API auth token")
    p.add_argument("--auth-scheme", default=os.getenv("BACKEND_API_AUTH_SCHEME", "Bearer"), help="Auth scheme, e.g. Bearer or Token")

    p.add_argument("--commune-map", default=None, help="JSON map for commune ids")
    p.add_argument("--project-type-map", default=None, help="JSON map for project type ids")
    p.add_argument("--default-commune-id", type=int, default=None, help="Fallback commune_id for missing map entries")
    p.add_argument("--default-project-type-id", type=int, default=None, help="Fallback project_type_id for missing map entries")

    p.add_argument("--skip-projects", action="store_true", help="Do not create missing projects")
    p.add_argument("--skip-observations", action="store_true", help="Do not upload observations")
    p.add_argument("--skip-documents", action="store_true", help="Do not upload documents/chunks/embeddings")

    p.add_argument("--max-projects", type=int, default=None, help="Optional limit for project operations")
    p.add_argument("--max-observations", type=int, default=None, help="Optional limit for observation operations")
    p.add_argument("--max-documents", type=int, default=None, help="Optional limit for documents operations")

    p.add_argument("--timeout", type=int, default=60, help="HTTP timeout seconds")
    p.add_argument("--retries", type=int, default=2, help="Retries for transient HTTP errors")
    p.add_argument("--dry-run", action="store_true", help="Build payloads but do not POST")

    p.add_argument("--state-path", default="backend_upload_state.json", help="Path to state file")
    p.add_argument("--report-path", default=None, help="Path to output report JSON")

    return p


def main() -> None:
    load_dotenv()
    args = parser().parse_args()

    base_dir = Path(__file__).resolve().parent

    analysis_path = Path(args.analysis_json).resolve() if args.analysis_json else find_latest_file(base_dir, "analisis_observaciones_", ".json")
    if analysis_path is None or not analysis_path.exists():
        raise FileNotFoundError("No analysis JSON found. Provide --analysis-json.")

    if args.embeddings_json:
        embeddings_path = Path(args.embeddings_json).resolve()
    else:
        embeddings_path = find_latest_file(base_dir, "payload_embeddings_backend_", ".json")

    if embeddings_path is not None and not embeddings_path.exists():
        embeddings_path = None

    excel_candidate = Path(args.excel)
    if excel_candidate.is_absolute():
        excel_path = excel_candidate.resolve()
    else:
        excel_path = (Path.cwd() / excel_candidate).resolve()
        if not excel_path.exists():
            script_relative = (base_dir / excel_candidate).resolve()
            if script_relative.exists():
                excel_path = script_relative
    if not excel_path.exists():
        print(f"[WARN] Excel not found at {excel_path}. Project payloads will rely on analysis JSON only.")

    analysis_payload = read_json(analysis_path, {})
    analysis_projects = analysis_payload.get("projects", []) if isinstance(analysis_payload, dict) else []
    if not isinstance(analysis_projects, list):
        analysis_projects = []

    embeddings_payload = read_json(embeddings_path, {}) if embeddings_path else {}
    embedding_documents = embeddings_payload.get("documents", []) if isinstance(embeddings_payload, dict) else []
    if not isinstance(embedding_documents, list):
        embedding_documents = []

    excel_projects_index = load_excel_projects_index(excel_path) if excel_path.exists() else {}
    analysis_project_lookup = build_project_lookup_from_analysis(analysis_projects)

    commune_map = load_flexible_map(Path(args.commune_map).resolve()) if args.commune_map else {}
    project_type_map = load_flexible_map(Path(args.project_type_map).resolve()) if args.project_type_map else {}

    state = UploadState(Path(args.state_path).resolve())

    client = BackendClient(
        core_root=args.core_root,
        docs_root=args.docs_root,
        auth_token=args.auth_token,
        auth_scheme=args.auth_scheme,
        timeout=args.timeout,
        retries=args.retries,
    )

    print("=== Endpoint Discovery ===")
    print(f"core projects create: {client.projects_create_url}")
    print(f"core observations create: {client.observations_create_url}")
    print(f"docs documents create: {client.documents_create_url}")
    print(f"docs chunks create: {client.document_chunks_create_url}")
    print(f"docs embeddings create: {client.document_chunk_embeddings_create_url}")

    report: dict[str, Any] = {
        "started_at": now_iso(),
        "inputs": {
            "analysis_json": str(analysis_path),
            "embeddings_json": str(embeddings_path) if embeddings_path else "",
            "excel": str(excel_path),
            "dry_run": bool(args.dry_run),
        },
        "projects": {
            "existing": 0,
            "created": 0,
            "failed": 0,
            "skipped": 0,
            "missing_commune_ids": {},
            "missing_project_type_ids": {},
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
    case_ids = limit_list(case_ids, args.max_projects)

    ensured_projects: set[int] = set()

    print("\n=== Ensure Projects ===")
    for case_id in case_ids:
        status_code, payload = client.get_project(case_id)
        if status_code == 200 and isinstance(payload, dict):
            project_pk = parse_int(payload.get("id"))
            if project_pk is not None:
                state.projects[str(case_id)] = project_pk
            ensured_projects.add(case_id)
            report["projects"]["existing"] += 1
            print(f"[OK] project exists case_id={case_id}")
            continue

        if args.skip_projects:
            report["projects"]["skipped"] += 1
            print(f"[SKIP] project missing case_id={case_id} (skip-projects enabled)")
            continue

        merged = merge_project_data(
            case_id=case_id,
            analysis_project=analysis_project_lookup.get(case_id),
            excel_project=excel_projects_index.get(case_id),
        )

        commune_id = resolve_commune_id(merged, commune_map, args.default_commune_id)
        if commune_id is None:
            key = f"{merged.region}|{merged.commune}".strip("|")
            report["projects"]["missing_commune_ids"].setdefault(key, []).append(case_id)

        project_type_id = resolve_project_type_id(
            merged.project_type_code,
            project_type_map,
            args.default_project_type_id,
        )
        if project_type_id is None:
            report["projects"]["missing_project_type_ids"].setdefault(merged.project_type_code or "<empty>", []).append(case_id)

        if commune_id is None or project_type_id is None:
            report["projects"]["failed"] += 1
            report["projects"]["errors"].append(
                {
                    "case_id": case_id,
                    "reason": "missing_commune_or_project_type_mapping",
                    "region": merged.region,
                    "commune": merged.commune,
                    "project_type_code": merged.project_type_code,
                }
            )
            print(f"[ERR] cannot create project case_id={case_id}; missing mappings")
            continue

        project_payload = build_project_payload(merged, commune_id, project_type_id)

        if args.dry_run:
            ensured_projects.add(case_id)
            report["projects"]["created"] += 1
            print(f"[DRY] would create project case_id={case_id}")
            continue

        create_status, create_payload = client.create_project(project_payload)
        if create_status in {200, 201} and isinstance(create_payload, dict):
            project_pk = parse_int(create_payload.get("id"))
            if project_pk is not None:
                state.projects[str(case_id)] = project_pk
            ensured_projects.add(case_id)
            report["projects"]["created"] += 1
            print(f"[OK] project created case_id={case_id}")
        else:
            report["projects"]["failed"] += 1
            report["projects"]["errors"].append(
                {
                    "case_id": case_id,
                    "status": create_status,
                    "response": create_payload,
                }
            )
            print(f"[ERR] create project failed case_id={case_id} status={create_status}")

    print("\n=== Upload Observations ===")
    if args.skip_observations:
        print("[SKIP] observations upload disabled")
    else:
        uploaded_observation_count = 0
        for project in analysis_projects:
            case_id = parse_int(project.get("id"))
            if case_id is None:
                continue
            if case_id not in ensured_projects:
                report["observations"]["skipped_missing_project"] += len(project.get("observations", []) or [])
                continue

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
                    break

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
                    report["observations"]["skipped_by_state"] += 1
                    continue

                if args.dry_run:
                    state.observations[signature] = -1
                    report["observations"]["created"] += 1
                    uploaded_observation_count += 1
                    print(f"[DRY] would create observation case_id={case_id} folio={payload.get('folio')}")
                    continue

                obs_status, obs_response = client.create_observation(payload)
                if obs_status in {200, 201} and isinstance(obs_response, dict):
                    obs_id = parse_int(obs_response.get("id"))
                    if obs_id is not None:
                        state.observations[signature] = obs_id
                    report["observations"]["created"] += 1
                    uploaded_observation_count += 1
                else:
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

    print("\n=== Upload Docs/Chunks/Embeddings ===")
    if args.skip_documents:
        print("[SKIP] docs upload disabled")
    elif not embedding_documents:
        print("[SKIP] no embeddings JSON documents found")
    else:
        project_chunks_cache: dict[int, list[dict[str, Any]]] = {}
        documents_iter = limit_list(embedding_documents, args.max_documents)

        for doc_idx, document in enumerate(documents_iter, start=1):
            if not isinstance(document, dict):
                continue

            document_payload = document.get("documents_create_payload", {})
            if not isinstance(document_payload, dict):
                continue

            case_id = parse_int(document_payload.get("project_case_id"))
            if case_id is None:
                report["documents"]["failed"] += 1
                report["documents"]["errors"].append(
                    {
                        "doc_index": doc_idx,
                        "reason": "missing_project_case_id",
                    }
                )
                continue

            if case_id not in ensured_projects:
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
            print(f"[DOC {doc_idx}/{len(documents_iter)}] case_id={case_id} ref={local_document_ref}")

            document_id = parse_int(state.documents.get(bucket_key))
            if document_id is not None and document_id <= 0:
                document_id = None
            if document_id is not None:
                report["documents"]["reused_from_state"] += 1
            else:
                if args.dry_run:
                    document_id = -1
                    state.documents[bucket_key] = document_id
                    report["documents"]["created"] += 1
                    print(f"  [DRY] would create document bucket_key={bucket_key}")
                else:
                    doc_status, doc_response = client.create_document(document_payload)
                    if doc_status in {200, 201} and isinstance(doc_response, dict):
                        parsed_doc_id = parse_int(doc_response.get("id"))
                        if parsed_doc_id is not None:
                            document_id = parsed_doc_id
                            state.documents[bucket_key] = parsed_doc_id
                        report["documents"]["created"] += 1
                        print(f"  [OK] document created id={document_id}")
                    else:
                        # Document may already exist (unique bucket_key). Try recover from chunks endpoint.
                        chunk_templates = document.get("chunks", []) if isinstance(document.get("chunks"), list) else []
                        if case_id not in project_chunks_cache:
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
                            document_id = recovered_doc_id
                            state.documents[bucket_key] = recovered_doc_id
                            report["documents"]["recovered_from_chunks"] += 1
                            print(f"  [OK] document recovered from chunk list id={document_id}")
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
                            print(f"  [ERR] document create failed and recovery failed status={doc_status}")
                            continue

            if document_id is None:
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
                    project_chunks_cache[case_id] = []
                else:
                    list_status, list_payload = client.list_project_chunks(case_id)
                    project_chunks_cache[case_id] = list_payload if (list_status == 200 and isinstance(list_payload, list)) else []

            chunks_cache = project_chunks_cache.get(case_id, [])

            for chunk in chunks:
                chunk_create = chunk.get("document_chunk_create_payload_template", {})
                embedding_create = chunk.get("document_chunk_embedding_create_payload_template", {})

                chunk_index = parse_int(chunk_create.get("chunk_index"))
                chunk_strategy = normalize_text(chunk_create.get("chunk_strategy")) or "char-window-overlap"
                chunk_text = normalize_text(chunk_create.get("text"))

                if chunk_index is None or not chunk_text:
                    report["chunks"]["failed"] += 1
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
                    report["chunks"]["reused_from_state"] += 1
                else:
                    create_payload = {
                        "document_id": document_id,
                        "chunk_index": chunk_index,
                        "text": chunk_text,
                        "chunk_strategy": chunk_strategy,
                        "start_char": parse_int(chunk_create.get("start_char")),
                        "end_char": parse_int(chunk_create.get("end_char")),
                    }

                    if args.dry_run:
                        chunk_id = -1
                        state.chunks[state_key] = chunk_id
                        report["chunks"]["created"] += 1
                    else:
                        chunk_status, chunk_response = client.create_chunk(create_payload)
                        if chunk_status in {200, 201} and isinstance(chunk_response, dict):
                            parsed_chunk_id = parse_int(chunk_response.get("id"))
                            if parsed_chunk_id is not None:
                                chunk_id = parsed_chunk_id
                                state.chunks[state_key] = parsed_chunk_id
                            report["chunks"]["created"] += 1
                            # Keep cache warm for future recoveries.
                            if isinstance(chunk_response, dict):
                                chunks_cache.append(chunk_response)
                        else:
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
                            else:
                                report["chunks"]["failed"] += 1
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
                    report["chunks"]["failed"] += 1
                    continue

                source_text = normalize_text(embedding_create.get("source_text")) or chunk_text
                embedding_payload = {
                    "chunk_id": chunk_id,
                    "source_text": source_text,
                }

                if args.dry_run:
                    report["embeddings"]["upserted"] += 1
                    continue

                emb_status, emb_response = client.create_embedding(embedding_payload)
                if emb_status in {200, 201}:
                    report["embeddings"]["upserted"] += 1
                else:
                    report["embeddings"]["failed"] += 1
                    report["embeddings"]["errors"].append(
                        {
                            "case_id": case_id,
                            "bucket_key": bucket_key,
                            "chunk_id": chunk_id,
                            "status": emb_status,
                            "response": emb_response,
                        }
                    )

    state.meta["last_analysis_json"] = str(analysis_path)
    state.meta["last_embeddings_json"] = str(embeddings_path) if embeddings_path else ""
    state.meta["last_run_finished_at"] = now_iso()
    state.save()

    report["finished_at"] = now_iso()
    report["state_path"] = str(state.path)

    report_path = Path(args.report_path).resolve() if args.report_path else base_dir / f"backend_upload_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    write_json(report_path, report)

    missing_communes = report["projects"].get("missing_commune_ids", {})
    missing_project_types = report["projects"].get("missing_project_type_ids", {})
    if missing_communes or missing_project_types:
        missing_map_payload = {
            "generated_at": now_iso(),
            "missing_commune_ids": missing_communes,
            "missing_project_type_ids": missing_project_types,
            "hint": {
                "commune_map_example": {
                    "Region de Antofagasta|Sierra Gorda": 123,
                    "Sierra Gorda": 123,
                },
                "project_type_map_example": {
                    "i1": 1,
                    "i2": 2,
                },
            },
        }
        missing_map_path = base_dir / f"backend_missing_mappings_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        write_json(missing_map_path, missing_map_payload)
        report["missing_map_path"] = str(missing_map_path)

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
    print(f"report: {report_path}")

    if report.get("missing_map_path"):
        print(f"missing mappings report: {report['missing_map_path']}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Interrupted by user")
        sys.exit(130)
