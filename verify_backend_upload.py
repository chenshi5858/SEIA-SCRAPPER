#!/usr/bin/env python3
"""Verify data uploaded to core/docs backend APIs.

This script compares local source artifacts with backend API state and writes a
verification report with findings.

Inputs (auto-discovered if omitted):
- analisis_observaciones_*.json
- payload_embeddings_backend_*.json
- backend_upload_state.json (recommended)

Verification scope:
- Core API: projects, observations (from state observation IDs)
- Docs API: documents and chunks (from state IDs + expected payload templates)
- Optional: project chunk listing consistency checks
- Optional: embedding probe (idempotent POST checks)
- Optional: object storage HEAD checks for bucket keys
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


DEFAULT_CORE_ROOT = "https://sea-core-zufg2.ondigitalocean.app/api/core/"
DEFAULT_DOCS_ROOT = "https://sea-core-zufg2.ondigitalocean.app/api/docs/"
DEFAULT_BUCKET_PUBLIC_BASE = "https://docs-sea.sfo3.digitaloceanspaces.com/"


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
        # Keep scheme consistent with configured base root to avoid redirect side effects.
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


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "none"}:
        return ""
    return text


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


def sha1_text(value: str) -> str:
    return hashlib.sha1(str(value or "").encode("utf-8", errors="ignore")).hexdigest()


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


def find_latest_file(base_dir: Path, prefix: str, suffix: str) -> Path | None:
    matches = sorted(base_dir.glob(f"{prefix}*{suffix}"))
    return matches[-1] if matches else None


def limit_list(items: list[Any], limit: int | None) -> list[Any]:
    if limit is None:
        return items
    try:
        value = max(int(limit), 0)
    except Exception:
        return items
    if value == 0:
        return []
    return items[:value]


def build_chunk_state_key(bucket_key: str, chunk_index: int, chunk_strategy: str) -> str:
    return f"{bucket_key}|{chunk_index}|{chunk_strategy}"


def resolve_path_with_fallback(path_str: str | None, base_dir: Path) -> Path | None:
    if not path_str:
        return None
    candidate = Path(path_str)
    if candidate.is_absolute():
        return candidate.resolve()

    cwd_path = (Path.cwd() / candidate).resolve()
    script_path = (base_dir / candidate).resolve()
    parent_path = (base_dir.parent / candidate).resolve()

    existing = [path for path in [cwd_path, script_path, parent_path] if path.exists()]
    if existing:
        existing.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        return existing[0]

    return script_path


def _as_list_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        return [item for item in payload.get("results", []) if isinstance(item, dict)]
    return []


class BackendReadClient:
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
                "User-Agent": "SEIA-BackendVerifier/1.0",
            }
        )
        if auth_token:
            self.session.headers["Authorization"] = f"{auth_scheme.strip()} {auth_token.strip()}"

        self.core_endpoints = self._discover_root(self.core_root)
        self.docs_endpoints = self._discover_root(self.docs_root)

        self.project_detail_pattern = absolutize_url(
            str(self.core_endpoints.get("project_detail") or "/api/core/projects/<case_id>/"),
            self.core_root,
        )
        self.observation_detail_pattern = absolutize_url(
            str(self.core_endpoints.get("observation_detail") or "/api/core/observations/<id>/"),
            self.core_root,
        )

        self.document_detail_pattern = self._normalize_id_pattern(
            self.docs_endpoints.get("document_detail_pattern"),
            base_root=self.docs_root,
            fallback_path="documents/<id>/",
            sample_id=1,
            placeholder="<id>",
        )
        self.document_chunk_detail_pattern = self._normalize_id_pattern(
            self.docs_endpoints.get("document_chunk_detail_pattern"),
            base_root=self.docs_root,
            fallback_path="document-chunks/<id>/",
            sample_id=1,
            placeholder="<id>",
        )
        self.project_document_chunks_pattern = self._normalize_id_pattern(
            self.docs_endpoints.get("project_document_chunks_pattern"),
            base_root=self.docs_root,
            fallback_path="projects/<case_id>/chunks/",
            sample_id=2129640748,
            placeholder="<case_id>",
        )

        self.embeddings_create_url = absolutize_url(
            str(self.docs_endpoints.get("document_chunk_embeddings_create") or urljoin(self.docs_root, "document-chunk-embeddings/")),
            self.docs_root,
        )

    def _normalize_id_pattern(
        self,
        value: Any,
        base_root: str,
        fallback_path: str,
        sample_id: int,
        placeholder: str,
    ) -> str:
        fallback_url = absolutize_url(fallback_path, base_root)
        text = normalize_text(value)
        if not text:
            text = fallback_url
        text = absolutize_url(text, base_root)

        if placeholder in text:
            return text

        alt_tokens = ["<id>", "{id}", "<case_id>", "{case_id}"]
        for token in alt_tokens:
            if token in text:
                return text.replace(token, placeholder)

        replaced = re.sub(rf"/{re.escape(str(sample_id))}/?$", f"/{placeholder}/", text)
        if replaced != text:
            return replaced

        replaced = re.sub(r"/\d+/?$", f"/{placeholder}/", text)
        if replaced != text:
            return replaced

        return fallback_url

    def _render_id_url(self, pattern: str, value: int, base_root: str, fallback_path: str) -> str:
        text = normalize_text(pattern)
        if not text:
            return absolutize_url(fallback_path.format(id=value, case_id=value), base_root)

        endpoint = text
        replacements = {
            "<id>": str(value),
            "{id}": str(value),
            "<case_id>": str(value),
            "{case_id}": str(value),
            "2129640748": str(value),
        }
        for token, rendered in replacements.items():
            endpoint = endpoint.replace(token, rendered)

        if endpoint == text:
            endpoint = re.sub(r"/\d+/?$", f"/{value}/", endpoint)

        if endpoint == text:
            endpoint = absolutize_url(fallback_path.format(id=value, case_id=value), base_root)

        return absolutize_url(endpoint, base_root)

    def _discover_root(self, root_url: str) -> dict[str, Any]:
        try:
            status, payload = self._request_json("GET", root_url)
            if status == 200 and isinstance(payload, dict):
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

    @staticmethod
    def _json_or_text(response: requests.Response) -> Any:
        try:
            return response.json()
        except Exception:
            return {"raw": response.text}

    def _request_json(self, method: str, url: str, **kwargs: Any) -> tuple[int, Any]:
        response = self._request(method, url, **kwargs)
        return response.status_code, self._json_or_text(response)

    def get_project(self, case_id: int) -> tuple[int, Any]:
        url = self._render_id_url(
            self.project_detail_pattern,
            case_id,
            base_root=self.core_root,
            fallback_path="projects/{case_id}/",
        )
        return self._request_json("GET", url)

    def get_observation(self, obs_id: int) -> tuple[int, Any]:
        url = self._render_id_url(
            self.observation_detail_pattern,
            obs_id,
            base_root=self.core_root,
            fallback_path="observations/{id}/",
        )
        return self._request_json("GET", url)

    def get_document(self, doc_id: int) -> tuple[int, Any]:
        url = self._render_id_url(
            self.document_detail_pattern,
            doc_id,
            base_root=self.docs_root,
            fallback_path="documents/{id}/",
        )
        return self._request_json("GET", url)

    def get_chunk(self, chunk_id: int) -> tuple[int, Any]:
        url = self._render_id_url(
            self.document_chunk_detail_pattern,
            chunk_id,
            base_root=self.docs_root,
            fallback_path="document-chunks/{id}/",
        )
        return self._request_json("GET", url)

    def list_project_chunks(self, case_id: int) -> tuple[int, list[dict[str, Any]] | Any]:
        first_url = self._render_id_url(
            self.project_document_chunks_pattern,
            case_id,
            base_root=self.docs_root,
            fallback_path="projects/{case_id}/chunks/",
        )

        collected: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        url = first_url
        status = 0
        payload: Any = None

        while url:
            status, payload = self._request_json("GET", url)
            if status != 200:
                return status, payload

            if isinstance(payload, list):
                collected.extend(_as_list_payload(payload))
                return status, collected

            if isinstance(payload, dict):
                collected.extend(_as_list_payload(payload))

                next_url = normalize_text(payload.get("next"))
                if not next_url:
                    return status, collected

                next_url = absolutize_url(next_url, self.docs_root)
                if next_url in seen_urls:
                    return status, collected

                seen_urls.add(next_url)
                url = next_url
                continue

            return status, payload

        return status, collected

    def probe_embedding(self, chunk_id: int, source_text: str) -> tuple[int, Any]:
        payload = {
            "chunk_id": chunk_id,
            "source_text": source_text,
        }
        return self._request_json("POST", self.embeddings_create_url, json=payload)

    def head_url(self, url: str, allow_redirects: bool = True) -> tuple[int, str]:
        try:
            response = self._request("HEAD", url, allow_redirects=allow_redirects)
            if response.status_code in {405, 501}:
                response = self._request("GET", url, allow_redirects=allow_redirects, stream=True)
            return response.status_code, normalize_text(response.reason)
        except requests.RequestException as exc:
            return 0, str(exc)


def parse_case_ids(analysis_projects: list[dict[str, Any]], embedding_docs: list[dict[str, Any]]) -> list[int]:
    case_ids: set[int] = set()

    for project in analysis_projects:
        case_id = parse_int(project.get("id"))
        if case_id is not None:
            case_ids.add(case_id)

    for document in embedding_docs:
        payload = document.get("documents_create_payload", {}) if isinstance(document, dict) else {}
        case_id = parse_int(payload.get("project_case_id"))
        if case_id is not None:
            case_ids.add(case_id)

    return sorted(case_ids)


def extract_expected_documents(embedding_docs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    expected_documents: list[dict[str, Any]] = []
    expected_chunks_by_state_key: dict[str, dict[str, Any]] = {}

    for item in embedding_docs:
        if not isinstance(item, dict):
            continue

        document_payload = item.get("documents_create_payload", {})
        if not isinstance(document_payload, dict):
            continue

        case_id = parse_int(document_payload.get("project_case_id"))
        bucket_key = normalize_text(document_payload.get("bucket_key"))
        if case_id is None or not bucket_key:
            continue

        expected_documents.append(
            {
                "project_case_id": case_id,
                "bucket_key": bucket_key,
                "title": normalize_text(document_payload.get("title")),
                "original_filename": normalize_text(document_payload.get("original_filename")),
            }
        )

        chunks = item.get("chunks", []) if isinstance(item.get("chunks"), list) else []
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue

            create_payload = chunk.get("document_chunk_create_payload_template", {})
            emb_payload = chunk.get("document_chunk_embedding_create_payload_template", {})
            if not isinstance(create_payload, dict) or not isinstance(emb_payload, dict):
                continue

            chunk_index = parse_int(create_payload.get("chunk_index"))
            chunk_strategy = normalize_text(create_payload.get("chunk_strategy")) or "char-window-overlap"
            chunk_text = normalize_text(create_payload.get("text"))
            source_text = normalize_text(emb_payload.get("source_text")) or chunk_text

            if chunk_index is None or not chunk_text:
                continue

            state_key = build_chunk_state_key(bucket_key, chunk_index, chunk_strategy)
            expected_chunks_by_state_key[state_key] = {
                "state_key": state_key,
                "bucket_key": bucket_key,
                "project_case_id": case_id,
                "chunk_index": chunk_index,
                "chunk_strategy": chunk_strategy,
                "text_sha1": sha1_text(chunk_text),
                "source_text": source_text,
                "start_char": parse_int(create_payload.get("start_char")),
                "end_char": parse_int(create_payload.get("end_char")),
            }

    expected_documents.sort(key=lambda item: (item["project_case_id"], item["bucket_key"]))
    return expected_documents, expected_chunks_by_state_key


def load_state_maps(state_path: Path) -> dict[str, Any]:
    payload = read_json(state_path, {})

    raw_projects = payload.get("projects", {}) if isinstance(payload, dict) else {}
    raw_documents = payload.get("documents", {}) if isinstance(payload, dict) else {}
    raw_chunks = payload.get("chunks", {}) if isinstance(payload, dict) else {}
    raw_observations = payload.get("observations", {}) if isinstance(payload, dict) else {}

    projects: dict[str, int] = {}
    documents: dict[str, int] = {}
    chunks: dict[str, int] = {}
    observation_ids: list[int] = []

    if isinstance(raw_projects, dict):
        for key, value in raw_projects.items():
            parsed = parse_int(value)
            if parsed is not None and parsed > 0:
                projects[str(key)] = parsed

    if isinstance(raw_documents, dict):
        for key, value in raw_documents.items():
            parsed = parse_int(value)
            if parsed is not None and parsed > 0:
                documents[str(key)] = parsed

    if isinstance(raw_chunks, dict):
        for key, value in raw_chunks.items():
            parsed = parse_int(value)
            if parsed is not None and parsed > 0:
                chunks[str(key)] = parsed

    if isinstance(raw_observations, dict):
        for _signature, value in raw_observations.items():
            parsed = parse_int(value)
            if parsed is not None and parsed > 0:
                observation_ids.append(parsed)

    observation_ids = sorted(set(observation_ids))

    return {
        "projects": projects,
        "documents": documents,
        "chunks": chunks,
        "observation_ids": observation_ids,
    }


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Verify uploaded data across core/docs backend APIs")

    p.add_argument("--analysis-json", default=None, help="Path to analisis_observaciones_*.json")
    p.add_argument("--embeddings-json", default=None, help="Path to payload_embeddings_backend_*.json")
    p.add_argument("--state-path", default="backend_upload_state.json", help="Path to backend_upload_state.json")

    p.add_argument("--core-root", default=os.getenv("BACKEND_CORE_API_ROOT", DEFAULT_CORE_ROOT), help="Core API root")
    p.add_argument("--docs-root", default=os.getenv("BACKEND_DOCS_API_ROOT", DEFAULT_DOCS_ROOT), help="Docs API root")

    p.add_argument("--auth-token", default=os.getenv("BACKEND_API_TOKEN", ""), help="Optional API auth token")
    p.add_argument("--auth-scheme", default=os.getenv("BACKEND_API_AUTH_SCHEME", "Bearer"), help="Auth scheme")

    p.add_argument("--timeout", type=int, default=60, help="HTTP timeout seconds")
    p.add_argument("--retries", type=int, default=2, help="Retries for transient HTTP errors")
    p.add_argument("--retry-sleep", type=float, default=1.5, help="Retry backoff base seconds")

    p.add_argument("--max-projects", type=int, default=None, help="Limit projects to verify")
    p.add_argument("--max-documents", type=int, default=None, help="Limit documents to verify")
    p.add_argument("--max-observations", type=int, default=None, help="Limit observations to verify")
    p.add_argument("--max-chunks", type=int, default=None, help="Limit chunks to verify")

    p.add_argument("--skip-observations", action="store_true", help="Skip observation verification")
    p.add_argument("--skip-documents", action="store_true", help="Skip document verification")
    p.add_argument("--skip-chunks", action="store_true", help="Skip chunk verification")
    p.add_argument("--skip-project-chunks", action="store_true", help="Skip project chunk listing checks")

    p.add_argument(
        "--probe-embeddings",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Verify embeddings with idempotent POST probes (enabled by default)",
    )
    p.add_argument(
        "--embedding-probe-limit",
        type=int,
        default=None,
        help="Max embedding probes. Default: all expected chunks.",
    )

    p.add_argument("--check-objects", action="store_true", help="HEAD-check bucket objects using bucket_key")
    p.add_argument("--bucket-public-base", default=DEFAULT_BUCKET_PUBLIC_BASE, help="Base URL for object checks")
    p.add_argument("--accept-403-as-exists", action="store_true", help="Treat 403 as object exists")

    p.add_argument("--report-path", default=None, help="Output report path")
    p.add_argument("--strict", action="store_true", help="Exit non-zero if issues are found")
    p.add_argument(
        "--count-missing-state-as-issues",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Include local state ID gaps in issue_count/overall_ok (disabled by default)",
    )

    return p


def main() -> None:
    load_dotenv()
    args = parser().parse_args()

    base_dir = Path(__file__).resolve().parent

    analysis_path = resolve_path_with_fallback(args.analysis_json, base_dir) if args.analysis_json else find_latest_file(base_dir, "analisis_observaciones_", ".json")
    if analysis_path is None or not analysis_path.exists():
        raise FileNotFoundError("No analysis JSON found. Provide --analysis-json.")

    embeddings_path = resolve_path_with_fallback(args.embeddings_json, base_dir) if args.embeddings_json else find_latest_file(base_dir, "payload_embeddings_backend_", ".json")
    if embeddings_path is None or not embeddings_path.exists():
        raise FileNotFoundError("No embeddings JSON found. Provide --embeddings-json.")

    # Avoid ambiguity when multiple backend_upload_state.json files exist.
    # For the default filename, always prefer the script directory copy.
    state_arg = normalize_text(args.state_path)
    if not state_arg or state_arg == "backend_upload_state.json":
        state_path = (base_dir / "backend_upload_state.json").resolve()
    else:
        state_path = resolve_path_with_fallback(args.state_path, base_dir)
        if state_path is None:
            state_path = (base_dir / "backend_upload_state.json").resolve()

    analysis_payload = read_json(analysis_path, {})
    analysis_projects = analysis_payload.get("projects", []) if isinstance(analysis_payload, dict) else []
    if not isinstance(analysis_projects, list):
        analysis_projects = []

    embeddings_payload = read_json(embeddings_path, {})
    embedding_documents = embeddings_payload.get("documents", []) if isinstance(embeddings_payload, dict) else []
    if not isinstance(embedding_documents, list):
        embedding_documents = []

    expected_case_ids = parse_case_ids(analysis_projects, embedding_documents)
    expected_case_ids = limit_list(expected_case_ids, args.max_projects)
    expected_case_set = set(expected_case_ids)

    expected_documents, expected_chunks_map = extract_expected_documents(embedding_documents)
    expected_documents = [
        item for item in expected_documents
        if not expected_case_set or item.get("project_case_id") in expected_case_set
    ]
    expected_documents = limit_list(expected_documents, args.max_documents)

    selected_bucket_keys = {item["bucket_key"] for item in expected_documents}
    expected_chunks = [
        item for item in expected_chunks_map.values()
        if item.get("bucket_key") in selected_bucket_keys
    ]
    expected_chunks.sort(key=lambda item: (item["project_case_id"], item["bucket_key"], item["chunk_index"]))
    expected_chunks = limit_list(expected_chunks, args.max_chunks)

    state_maps = load_state_maps(state_path)
    state_documents: dict[str, int] = state_maps["documents"]
    state_chunks: dict[str, int] = state_maps["chunks"]
    observation_ids: list[int] = limit_list(state_maps["observation_ids"], args.max_observations)

    client = BackendReadClient(
        core_root=args.core_root,
        docs_root=args.docs_root,
        auth_token=args.auth_token,
        auth_scheme=args.auth_scheme,
        timeout=args.timeout,
        retries=args.retries,
        retry_sleep=args.retry_sleep,
    )

    print("=== Endpoint Discovery ===")
    print(f"core root: {client.core_root}")
    print(f"docs root: {client.docs_root}")
    print(f"project detail pattern: {client.project_detail_pattern}")
    print(f"observation detail pattern: {client.observation_detail_pattern}")
    print(f"document detail pattern: {client.document_detail_pattern}")
    print(f"chunk detail pattern: {client.document_chunk_detail_pattern}")
    print(f"project chunks pattern: {client.project_document_chunks_pattern}")

    report: dict[str, Any] = {
        "started_at": now_iso(),
        "inputs": {
            "analysis_json": str(analysis_path),
            "embeddings_json": str(embeddings_path),
            "state_path": str(state_path),
            "strict": bool(args.strict),
            "count_missing_state_as_issues": bool(args.count_missing_state_as_issues),
        },
        "scope": {
            "projects_expected": len(expected_case_ids),
            "documents_expected": len(expected_documents),
            "chunks_expected": len(expected_chunks),
            "observations_from_state": len(observation_ids),
        },
        "projects": {
            "checked": 0,
            "found": 0,
            "missing": 0,
            "errors": [],
        },
        "observations": {
            "checked": 0,
            "found": 0,
            "missing": 0,
            "out_of_scope": 0,
            "errors": [],
        },
        "documents": {
            "checked": 0,
            "found": 0,
            "missing": 0,
            "missing_state_id": 0,
            "mismatch": 0,
            "errors": [],
        },
        "chunks": {
            "checked": 0,
            "found": 0,
            "missing": 0,
            "missing_state_id": 0,
            "mismatch": 0,
            "errors": [],
        },
        "project_chunk_listing": {
            "checked_projects": 0,
            "list_errors": 0,
            "projects_with_shortfall": 0,
            "errors": [],
        },
        "embeddings_probe": {
            "enabled": bool(args.probe_embeddings),
            "expected": len(expected_chunks),
            "selected_for_probe": 0,
            "probed": 0,
            "ok": 0,
            "failed": 0,
            "missing_state_id": 0,
            "errors": [],
            "note": "No read endpoint for embeddings; validation uses idempotent POST checks.",
        },
        "storage_objects": {
            "enabled": bool(args.check_objects),
            "checked": 0,
            "ok": 0,
            "ok_forbidden": 0,
            "missing": 0,
            "errors": [],
        },
        "endpoint_discovery": {
            "core_endpoints": client.core_endpoints,
            "docs_endpoints": client.docs_endpoints,
        },
    }

    print("\n=== Verify Projects ===")
    for case_id in expected_case_ids:
        report["projects"]["checked"] += 1
        status, payload = client.get_project(case_id)
        if status == 200 and isinstance(payload, dict):
            report["projects"]["found"] += 1
            print(f"[OK] project case_id={case_id}")
        else:
            report["projects"]["missing"] += 1
            report["projects"]["errors"].append(
                {
                    "case_id": case_id,
                    "status": status,
                    "response": payload,
                }
            )
            print(f"[MISS] project case_id={case_id} status={status}")

    if args.skip_observations:
        print("\n=== Verify Observations ===")
        print("[SKIP] observations verification disabled")
    else:
        print("\n=== Verify Observations ===")
        if not observation_ids:
            print("[WARN] no observation IDs in state file; unable to query individual observations")
        for obs_id in observation_ids:
            report["observations"]["checked"] += 1
            status, payload = client.get_observation(obs_id)
            if status == 200 and isinstance(payload, dict):
                project_payload = payload.get("project", {}) if isinstance(payload.get("project"), dict) else {}
                project_case_id = parse_int(project_payload.get("case_id"))
                if expected_case_set and project_case_id is not None and project_case_id not in expected_case_set:
                    report["observations"]["out_of_scope"] += 1
                report["observations"]["found"] += 1
            else:
                report["observations"]["missing"] += 1
                report["observations"]["errors"].append(
                    {
                        "observation_id": obs_id,
                        "status": status,
                        "response": payload,
                    }
                )

    if args.skip_documents:
        print("\n=== Verify Documents ===")
        print("[SKIP] document verification disabled")
    else:
        print("\n=== Verify Documents ===")
        for item in expected_documents:
            bucket_key = item["bucket_key"]
            report["documents"]["checked"] += 1

            document_id = state_documents.get(bucket_key)
            if document_id is None:
                report["documents"]["missing_state_id"] += 1
                report["documents"]["errors"].append(
                    {
                        "bucket_key": bucket_key,
                        "reason": "missing_document_id_in_state",
                    }
                )
                continue

            status, payload = client.get_document(document_id)
            if status == 200 and isinstance(payload, dict):
                backend_bucket_key = normalize_text(payload.get("bucket_key"))
                if backend_bucket_key != bucket_key:
                    report["documents"]["mismatch"] += 1
                    report["documents"]["errors"].append(
                        {
                            "bucket_key": bucket_key,
                            "document_id": document_id,
                            "reason": "bucket_key_mismatch",
                            "backend_bucket_key": backend_bucket_key,
                        }
                    )
                else:
                    report["documents"]["found"] += 1
            else:
                report["documents"]["missing"] += 1
                report["documents"]["errors"].append(
                    {
                        "bucket_key": bucket_key,
                        "document_id": document_id,
                        "status": status,
                        "response": payload,
                    }
                )

    if args.skip_chunks:
        print("\n=== Verify Chunks ===")
        print("[SKIP] chunk verification disabled")
    else:
        print("\n=== Verify Chunks ===")
        for item in expected_chunks:
            state_key = item["state_key"]
            report["chunks"]["checked"] += 1

            chunk_id = state_chunks.get(state_key)
            if chunk_id is None:
                report["chunks"]["missing_state_id"] += 1
                report["chunks"]["errors"].append(
                    {
                        "state_key": state_key,
                        "reason": "missing_chunk_id_in_state",
                    }
                )
                continue

            status, payload = client.get_chunk(chunk_id)
            if status != 200 or not isinstance(payload, dict):
                report["chunks"]["missing"] += 1
                report["chunks"]["errors"].append(
                    {
                        "state_key": state_key,
                        "chunk_id": chunk_id,
                        "status": status,
                        "response": payload,
                    }
                )
                continue

            backend_index = parse_int(payload.get("chunk_index"))
            backend_strategy = normalize_text(payload.get("chunk_strategy"))
            backend_text_sha1 = sha1_text(normalize_text(payload.get("text")))
            backend_start = parse_int(payload.get("start_char"))
            backend_end = parse_int(payload.get("end_char"))

            mismatch_reasons: list[str] = []
            if backend_index != item["chunk_index"]:
                mismatch_reasons.append("chunk_index")
            if backend_strategy != item["chunk_strategy"]:
                mismatch_reasons.append("chunk_strategy")
            if backend_text_sha1 != item["text_sha1"]:
                mismatch_reasons.append("text_sha1")
            if item["start_char"] is not None and backend_start != item["start_char"]:
                mismatch_reasons.append("start_char")
            if item["end_char"] is not None and backend_end != item["end_char"]:
                mismatch_reasons.append("end_char")

            if mismatch_reasons:
                report["chunks"]["mismatch"] += 1
                report["chunks"]["errors"].append(
                    {
                        "state_key": state_key,
                        "chunk_id": chunk_id,
                        "reasons": mismatch_reasons,
                    }
                )
            else:
                report["chunks"]["found"] += 1

    if args.skip_project_chunks:
        print("\n=== Verify Project Chunk Listing ===")
        print("[SKIP] project chunk listing check disabled")
    else:
        print("\n=== Verify Project Chunk Listing ===")
        expected_chunks_per_project: dict[int, int] = {}
        expected_text_sha1_by_project: dict[int, set[str]] = {}

        for item in expected_chunks:
            case_id = item["project_case_id"]
            expected_chunks_per_project[case_id] = expected_chunks_per_project.get(case_id, 0) + 1
            expected_text_sha1_by_project.setdefault(case_id, set()).add(item["text_sha1"])

        for case_id in expected_case_ids:
            report["project_chunk_listing"]["checked_projects"] += 1
            status, payload = client.list_project_chunks(case_id)
            if status != 200 or not isinstance(payload, list):
                report["project_chunk_listing"]["list_errors"] += 1
                report["project_chunk_listing"]["errors"].append(
                    {
                        "case_id": case_id,
                        "status": status,
                        "response": payload,
                    }
                )
                continue

            listed_count = len(payload)
            expected_count = expected_chunks_per_project.get(case_id, 0)
            listed_hashes = {
                sha1_text(normalize_text(item.get("text")))
                for item in payload
                if isinstance(item, dict)
            }
            expected_hashes = expected_text_sha1_by_project.get(case_id, set())
            missing_hashes = sorted(expected_hashes - listed_hashes)

            if listed_count < expected_count or missing_hashes:
                report["project_chunk_listing"]["projects_with_shortfall"] += 1
                report["project_chunk_listing"]["errors"].append(
                    {
                        "case_id": case_id,
                        "expected_chunks": expected_count,
                        "listed_chunks": listed_count,
                        "missing_text_hashes": missing_hashes[:50],
                    }
                )

    if args.probe_embeddings:
        print("\n=== Verify Embeddings Endpoint ===")
        probes = []
        for item in expected_chunks:
            state_key = item["state_key"]
            chunk_id = state_chunks.get(state_key)
            if chunk_id is None:
                report["embeddings_probe"]["missing_state_id"] += 1
                report["embeddings_probe"]["errors"].append(
                    {
                        "state_key": state_key,
                        "reason": "missing_chunk_id_in_state",
                    }
                )
                continue
            probes.append((chunk_id, item["source_text"], state_key))

        probes = limit_list(probes, args.embedding_probe_limit)
        report["embeddings_probe"]["selected_for_probe"] = len(probes)

        for chunk_id, source_text, state_key in probes:
            report["embeddings_probe"]["probed"] += 1
            status, payload = client.probe_embedding(chunk_id, source_text)
            if status in {200, 201}:
                report["embeddings_probe"]["ok"] += 1
            else:
                report["embeddings_probe"]["failed"] += 1
                report["embeddings_probe"]["errors"].append(
                    {
                        "state_key": state_key,
                        "chunk_id": chunk_id,
                        "status": status,
                        "response": payload,
                    }
                )
    else:
        print("\n=== Verify Embeddings Endpoint ===")
        print("[SKIP] embeddings verification disabled")

    if args.check_objects:
        print("\n=== Check Bucket Objects ===")
        base_url = ensure_trailing_slash(args.bucket_public_base)
        for item in expected_documents:
            object_url = absolutize_url(item["bucket_key"], base_url)
            report["storage_objects"]["checked"] += 1
            status, reason = client.head_url(object_url)

            if status == 200:
                report["storage_objects"]["ok"] += 1
            elif status == 403 and args.accept_403_as_exists:
                report["storage_objects"]["ok_forbidden"] += 1
            elif status == 404:
                report["storage_objects"]["missing"] += 1
                report["storage_objects"]["errors"].append(
                    {
                        "bucket_key": item["bucket_key"],
                        "url": object_url,
                        "status": status,
                        "reason": reason,
                    }
                )
            else:
                report["storage_objects"]["errors"].append(
                    {
                        "bucket_key": item["bucket_key"],
                        "url": object_url,
                        "status": status,
                        "reason": reason,
                    }
                )
    else:
        print("\n=== Check Bucket Objects ===")
        print("[INFO] object check disabled. Use --check-objects to HEAD each bucket_key")

    report["finished_at"] = now_iso()

    api_issue_count = 0
    api_issue_count += int(report["projects"]["missing"])
    api_issue_count += int(report["observations"]["missing"])
    api_issue_count += int(report["documents"]["missing"])
    api_issue_count += int(report["documents"]["mismatch"])
    api_issue_count += int(report["chunks"]["missing"])
    api_issue_count += int(report["chunks"]["mismatch"])
    api_issue_count += int(report["project_chunk_listing"]["list_errors"])
    api_issue_count += int(report["project_chunk_listing"]["projects_with_shortfall"])
    api_issue_count += int(report["embeddings_probe"]["failed"])
    api_issue_count += int(report["storage_objects"]["missing"])

    # State gaps are local traceability issues, not backend API failures.
    state_gap_count = 0
    state_gap_count += int(report["documents"]["missing_state_id"])
    state_gap_count += int(report["chunks"]["missing_state_id"])

    issue_count = api_issue_count
    if args.count_missing_state_as_issues:
        issue_count += state_gap_count

    report["api_overall_ok"] = api_issue_count == 0
    report["api_issue_count"] = api_issue_count
    report["state_complete"] = state_gap_count == 0
    report["state_gap_count"] = state_gap_count
    report["overall_ok"] = issue_count == 0
    report["issue_count"] = issue_count

    report_path = (
        Path(args.report_path).resolve()
        if args.report_path
        else base_dir / f"backend_verification_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    )
    write_json(report_path, report)

    print("\n=== Verification Summary ===")
    print(f"projects: found={report['projects']['found']} missing={report['projects']['missing']}")
    print(
        f"observations: found={report['observations']['found']} "
        f"missing={report['observations']['missing']}"
    )
    print(
        f"documents: found={report['documents']['found']} "
        f"missing={report['documents']['missing']} "
        f"missing_state_id={report['documents']['missing_state_id']} "
        f"mismatch={report['documents']['mismatch']}"
    )
    print(
        f"chunks: found={report['chunks']['found']} "
        f"missing={report['chunks']['missing']} "
        f"missing_state_id={report['chunks']['missing_state_id']} "
        f"mismatch={report['chunks']['mismatch']}"
    )
    print(
        f"project-chunks listing: shortfall={report['project_chunk_listing']['projects_with_shortfall']} "
        f"errors={report['project_chunk_listing']['list_errors']}"
    )
    print(
        f"embedding probe: enabled={report['embeddings_probe']['enabled']} "
        f"expected={report['embeddings_probe']['expected']} "
        f"selected={report['embeddings_probe']['selected_for_probe']} "
        f"probed={report['embeddings_probe']['probed']} "
        f"ok={report['embeddings_probe']['ok']} "
        f"failed={report['embeddings_probe']['failed']} "
        f"missing_state_id={report['embeddings_probe']['missing_state_id']}"
    )
    print(
        f"storage objects: enabled={report['storage_objects']['enabled']} "
        f"ok={report['storage_objects']['ok']} "
        f"ok_forbidden={report['storage_objects']['ok_forbidden']} "
        f"missing={report['storage_objects']['missing']}"
    )
    print(
        f"api_overall_ok={report['api_overall_ok']} "
        f"api_issue_count={report['api_issue_count']} "
        f"state_complete={report['state_complete']} "
        f"state_gap_count={report['state_gap_count']}"
    )
    print(
        f"overall_ok={report['overall_ok']} "
        f"issue_count={report['issue_count']} "
        f"count_missing_state_as_issues={args.count_missing_state_as_issues}"
    )
    print(f"report: {report_path}")

    if args.strict and issue_count > 0:
        sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Interrupted by user")
        sys.exit(130)
