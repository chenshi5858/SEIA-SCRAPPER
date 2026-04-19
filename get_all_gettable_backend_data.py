#!/usr/bin/env python3
"""Collect everything currently retrievable via GET from core/docs backends.

The script performs GET calls against:
1) API roots and well-known endpoints discovered there.
2) Create/list endpoints (to record if GET is allowed or not).
3) Detail endpoints for IDs found in backend_upload_state.json.
4) Special GET endpoints:
   - /api/docs/projects/<case_id>/chunks/
   - /api/core/observations/<id>/similar/
   - /api/docs/projects/<case_id>/chunk-search/?q=...

Output is a single JSON report with status codes, Allow headers, and payloads.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import requests

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


DEFAULT_CORE_ROOT = "https://sea-core-zufg2.ondigitalocean.app/api/core/"
DEFAULT_DOCS_ROOT = "https://sea-core-zufg2.ondigitalocean.app/api/docs/"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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


def ensure_trailing_slash(url: str) -> str:
    text = normalize_text(url)
    if not text:
        return ""
    return text if text.endswith("/") else text + "/"


def absolutize_url(url: str, base_root: str) -> str:
    text = normalize_text(url)
    if not text:
        return ""

    if text.startswith("http://") or text.startswith("https://"):
        parsed_target = urlparse(text)
        parsed_base = urlparse(base_root)
        # Keep scheme aligned with configured root to avoid POST/GET redirects.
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


def resolve_state_path(path_str: str, base_dir: Path) -> Path:
    state_arg = normalize_text(path_str)
    if not state_arg or state_arg == "backend_upload_state.json":
        script_state = (base_dir / "backend_upload_state.json").resolve()
        parent_state = (base_dir.parent / "backend_upload_state.json").resolve()
        if script_state.exists():
            return script_state
        return parent_state

    candidate = Path(state_arg)
    if candidate.is_absolute():
        return candidate.resolve()

    cwd_path = (Path.cwd() / candidate).resolve()
    script_path = (base_dir / candidate).resolve()
    parent_path = (base_dir.parent / candidate).resolve()

    for path in [cwd_path, script_path, parent_path]:
        if path.exists():
            return path

    return cwd_path


def limit_list(items: list[int], limit: int | None) -> list[int]:
    if limit is None:
        return items
    try:
        value = max(int(limit), 0)
    except Exception:
        return items
    if value == 0:
        return []
    return items[:value]


def extract_first_int(text: Any) -> int | None:
    candidate = normalize_text(text)
    if not candidate:
        return None
    match = re.search(r"\d+", candidate)
    if not match:
        return None
    return parse_int(match.group(0))


def load_state_maps(state_path: Path) -> dict[str, list[int]]:
    payload = read_json(state_path, {})

    raw_projects = payload.get("projects", {}) if isinstance(payload, dict) else {}
    raw_documents = payload.get("documents", {}) if isinstance(payload, dict) else {}
    raw_chunks = payload.get("chunks", {}) if isinstance(payload, dict) else {}
    raw_observations = payload.get("observations", {}) if isinstance(payload, dict) else {}

    project_case_ids: list[int] = []
    document_ids: list[int] = []
    chunk_ids: list[int] = []
    observation_ids: list[int] = []

    if isinstance(raw_projects, dict):
        for key in raw_projects:
            parsed = parse_int(key)
            if parsed is not None and parsed > 0:
                project_case_ids.append(parsed)

    if isinstance(raw_documents, dict):
        for value in raw_documents.values():
            parsed = parse_int(value)
            if parsed is not None and parsed > 0:
                document_ids.append(parsed)

    if isinstance(raw_chunks, dict):
        for value in raw_chunks.values():
            parsed = parse_int(value)
            if parsed is not None and parsed > 0:
                chunk_ids.append(parsed)

    if isinstance(raw_observations, dict):
        for value in raw_observations.values():
            parsed = parse_int(value)
            if parsed is not None and parsed > 0:
                observation_ids.append(parsed)

    return {
        "project_case_ids": sorted(set(project_case_ids)),
        "observation_ids": sorted(set(observation_ids)),
        "document_ids": sorted(set(document_ids)),
        "chunk_ids": sorted(set(chunk_ids)),
    }


class BackendGetClient:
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
                "User-Agent": "SEIA-BackendGETScanner/1.0",
            }
        )
        if auth_token:
            self.session.headers["Authorization"] = f"{auth_scheme.strip()} {auth_token.strip()}"

        self.core_probe = self.get_url(self.core_root)
        self.docs_probe = self.get_url(self.docs_root)

        self.core_endpoints = (
            self.core_probe.get("payload")
            if self.core_probe.get("status") == 200 and isinstance(self.core_probe.get("payload"), dict)
            else {}
        )
        self.docs_endpoints = (
            self.docs_probe.get("payload")
            if self.docs_probe.get("status") == 200 and isinstance(self.docs_probe.get("payload"), dict)
            else {}
        )

        self.project_detail_pattern = absolutize_url(
            str(self.core_endpoints.get("project_detail") or "/api/core/projects/<case_id>/"),
            self.core_root,
        )
        self.observation_detail_pattern = absolutize_url(
            str(self.core_endpoints.get("observation_detail") or "/api/core/observations/<id>/"),
            self.core_root,
        )
        self.observation_similar_pattern = absolutize_url(
            str(self.core_endpoints.get("observation_similar") or "/api/core/observations/<id>/similar/"),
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
        self.project_chunks_pattern = self._normalize_id_pattern(
            self.docs_endpoints.get("project_document_chunks_pattern"),
            base_root=self.docs_root,
            fallback_path="projects/<case_id>/chunks/",
            sample_id=2129640748,
            placeholder="<case_id>",
        )
        self.project_chunk_search_pattern = self._normalize_id_pattern(
            self.docs_endpoints.get("project_document_chunk_search_pattern"),
            base_root=self.docs_root,
            fallback_path="projects/<case_id>/chunk-search/?q=impactos%20en%20humedales",
            sample_id=2129640748,
            placeholder="<case_id>",
        )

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

    def get_url(self, url: str, base_root: str | None = None) -> dict[str, Any]:
        target = absolutize_url(url, base_root or self.core_root)
        response = self._request("GET", target)
        payload = self._json_or_text(response)
        return {
            "url": target,
            "status": response.status_code,
            "allow": normalize_text(response.headers.get("Allow", "")),
            "ok": response.status_code == 200,
            "payload": payload,
        }

    def get_project(self, case_id: int) -> dict[str, Any]:
        url = self._render_id_url(
            self.project_detail_pattern,
            case_id,
            base_root=self.core_root,
            fallback_path="projects/{case_id}/",
        )
        return self.get_url(url, self.core_root)

    def get_observation(self, obs_id: int) -> dict[str, Any]:
        url = self._render_id_url(
            self.observation_detail_pattern,
            obs_id,
            base_root=self.core_root,
            fallback_path="observations/{id}/",
        )
        return self.get_url(url, self.core_root)

    def get_document(self, doc_id: int) -> dict[str, Any]:
        url = self._render_id_url(
            self.document_detail_pattern,
            doc_id,
            base_root=self.docs_root,
            fallback_path="documents/{id}/",
        )
        return self.get_url(url, self.docs_root)

    def get_chunk(self, chunk_id: int) -> dict[str, Any]:
        url = self._render_id_url(
            self.document_chunk_detail_pattern,
            chunk_id,
            base_root=self.docs_root,
            fallback_path="document-chunks/{id}/",
        )
        return self.get_url(url, self.docs_root)

    def get_project_chunks(self, case_id: int) -> dict[str, Any]:
        url = self._render_id_url(
            self.project_chunks_pattern,
            case_id,
            base_root=self.docs_root,
            fallback_path="projects/{case_id}/chunks/",
        )
        return self.get_url(url, self.docs_root)

    def get_observation_similar(
        self,
        obs_id: int,
        limit: int,
        restrict_to_project_type: bool,
    ) -> dict[str, Any]:
        url = self._render_id_url(
            self.observation_similar_pattern,
            obs_id,
            base_root=self.core_root,
            fallback_path="observations/{id}/similar/",
        )

        split = urlsplit(url)
        query = dict(parse_qsl(split.query, keep_blank_values=True))
        query["limit"] = str(max(int(limit), 1))
        query["restrict_to_project_type"] = "true" if restrict_to_project_type else "false"
        rebuilt = urlunsplit((split.scheme, split.netloc, split.path, urlencode(query), split.fragment))
        return self.get_url(rebuilt, self.core_root)

    def get_project_chunk_search(self, case_id: int, search_query: str) -> dict[str, Any]:
        url = self._render_id_url(
            self.project_chunk_search_pattern,
            case_id,
            base_root=self.docs_root,
            fallback_path="projects/{case_id}/chunk-search/?q=impactos%20en%20humedales",
        )

        split = urlsplit(url)
        query = dict(parse_qsl(split.query, keep_blank_values=True))
        query["q"] = normalize_text(search_query) or "impactos en humedales"
        rebuilt = urlunsplit((split.scheme, split.netloc, split.path, urlencode(query), split.fragment))
        return self.get_url(rebuilt, self.docs_root)


def fetch_detail_set(
    ids: list[int],
    getter: Any,
    key_name: str,
    max_items: int | None,
) -> dict[str, Any]:
    selected = limit_list(ids, max_items)
    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for identifier in selected:
        result = getter(identifier)
        if result.get("status") == 200:
            items.append({key_name: identifier, **result})
        else:
            errors.append({key_name: identifier, **result})

    return {
        "requested": len(selected),
        "found": len(items),
        "missing_or_error": len(errors),
        "items": items,
        "errors": errors,
    }


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="GET scanner/exporter for all currently accessible backend endpoints"
    )

    p.add_argument("--core-root", default=os.getenv("BACKEND_CORE_API_ROOT", DEFAULT_CORE_ROOT), help="Core API root")
    p.add_argument("--docs-root", default=os.getenv("BACKEND_DOCS_API_ROOT", DEFAULT_DOCS_ROOT), help="Docs API root")

    p.add_argument("--auth-token", default=os.getenv("BACKEND_API_TOKEN", ""), help="Optional API auth token")
    p.add_argument("--auth-scheme", default=os.getenv("BACKEND_API_AUTH_SCHEME", "Bearer"), help="Auth scheme")

    p.add_argument("--state-path", default="backend_upload_state.json", help="Path to backend_upload_state.json")
    p.add_argument("--output", default=None, help="Output JSON path")

    p.add_argument("--timeout", type=int, default=60, help="HTTP timeout seconds")
    p.add_argument("--retries", type=int, default=2, help="Retries for transient HTTP errors")
    p.add_argument("--retry-sleep", type=float, default=1.5, help="Retry backoff base seconds")

    p.add_argument("--max-projects", type=int, default=None, help="Optional cap for project case_ids")
    p.add_argument("--max-observations", type=int, default=None, help="Optional cap for observation ids")
    p.add_argument("--max-documents", type=int, default=None, help="Optional cap for document ids")
    p.add_argument("--max-chunks", type=int, default=None, help="Optional cap for chunk ids")

    p.add_argument("--skip-project-chunks", action="store_true", help="Skip /projects/<case_id>/chunks/ checks")
    p.add_argument("--skip-observation-similar", action="store_true", help="Skip /observations/<id>/similar/ checks")
    p.add_argument("--skip-chunk-search", action="store_true", help="Skip /projects/<case_id>/chunk-search/?q= checks")

    p.add_argument("--similar-limit", type=int, default=5, help="limit query param for observation similar endpoint")
    p.add_argument(
        "--similar-restrict-to-project-type",
        default="true",
        choices=["true", "false"],
        help="restrict_to_project_type query param for observation similar endpoint",
    )
    p.add_argument("--chunk-search-query", default="impactos en humedales", help="q query param for chunk search endpoint")

    return p


def main() -> None:
    load_dotenv()
    args = parser().parse_args()

    base_dir = Path(__file__).resolve().parent
    state_path = resolve_state_path(args.state_path, base_dir)
    state_maps = load_state_maps(state_path)

    client = BackendGetClient(
        core_root=args.core_root,
        docs_root=args.docs_root,
        auth_token=args.auth_token,
        auth_scheme=args.auth_scheme,
        timeout=args.timeout,
        retries=args.retries,
        retry_sleep=args.retry_sleep,
    )

    project_case_ids = limit_list(state_maps["project_case_ids"], args.max_projects)
    observation_ids = limit_list(state_maps["observation_ids"], args.max_observations)
    document_ids = limit_list(state_maps["document_ids"], args.max_documents)
    chunk_ids = limit_list(state_maps["chunk_ids"], args.max_chunks)

    # Fallback to sample ids from endpoint patterns when local state is missing.
    if not project_case_ids:
        sample_case_id = extract_first_int(client.project_chunks_pattern)
        if sample_case_id is not None:
            project_case_ids = [sample_case_id]
    if not document_ids:
        sample_doc_id = extract_first_int(client.document_detail_pattern)
        if sample_doc_id is not None:
            document_ids = [sample_doc_id]
    if not chunk_ids:
        sample_chunk_id = extract_first_int(client.document_chunk_detail_pattern)
        if sample_chunk_id is not None:
            chunk_ids = [sample_chunk_id]

    core_projects_create_url = absolutize_url(
        str(client.core_endpoints.get("projects_create") or urljoin(client.core_root, "projects/")),
        client.core_root,
    )
    core_observations_create_url = absolutize_url(
        str(client.core_endpoints.get("observations_create") or urljoin(client.core_root, "observations/")),
        client.core_root,
    )
    docs_health_url = absolutize_url(
        str(client.docs_endpoints.get("health") or urljoin(client.docs_root, "health/")),
        client.docs_root,
    )
    docs_documents_create_url = absolutize_url(
        str(client.docs_endpoints.get("documents_create") or urljoin(client.docs_root, "documents/")),
        client.docs_root,
    )
    docs_chunks_create_url = absolutize_url(
        str(client.docs_endpoints.get("document_chunks_create") or urljoin(client.docs_root, "document-chunks/")),
        client.docs_root,
    )
    docs_embeddings_create_url = absolutize_url(
        str(client.docs_endpoints.get("document_chunk_embeddings_create") or urljoin(client.docs_root, "document-chunk-embeddings/")),
        client.docs_root,
    )

    report: dict[str, Any] = {
        "started_at": now_iso(),
        "inputs": {
            "core_root": client.core_root,
            "docs_root": client.docs_root,
            "state_path": str(state_path),
            "max_projects": args.max_projects,
            "max_observations": args.max_observations,
            "max_documents": args.max_documents,
            "max_chunks": args.max_chunks,
            "skip_project_chunks": bool(args.skip_project_chunks),
            "skip_observation_similar": bool(args.skip_observation_similar),
            "skip_chunk_search": bool(args.skip_chunk_search),
            "similar_limit": int(args.similar_limit),
            "similar_restrict_to_project_type": args.similar_restrict_to_project_type,
            "chunk_search_query": args.chunk_search_query,
        },
        "endpoint_discovery": {
            "core_endpoints": client.core_endpoints,
            "docs_endpoints": client.docs_endpoints,
        },
        "root_get": {
            "core": client.core_probe,
            "docs": client.docs_probe,
        },
        "probe_get": {
            "core_projects_create": client.get_url(core_projects_create_url, client.core_root),
            "core_observations_create": client.get_url(core_observations_create_url, client.core_root),
            "docs_health": client.get_url(docs_health_url, client.docs_root),
            "docs_documents_create": client.get_url(docs_documents_create_url, client.docs_root),
            "docs_document_chunks_create": client.get_url(docs_chunks_create_url, client.docs_root),
            "docs_document_chunk_embeddings_create": client.get_url(docs_embeddings_create_url, client.docs_root),
        },
        "state_summary": {
            "project_case_ids": len(state_maps["project_case_ids"]),
            "observation_ids": len(state_maps["observation_ids"]),
            "document_ids": len(state_maps["document_ids"]),
            "chunk_ids": len(state_maps["chunk_ids"]),
            "selected_project_case_ids": len(project_case_ids),
            "selected_observation_ids": len(observation_ids),
            "selected_document_ids": len(document_ids),
            "selected_chunk_ids": len(chunk_ids),
        },
        "detail_get": {
            "projects": fetch_detail_set(project_case_ids, client.get_project, "case_id", args.max_projects),
            "observations": fetch_detail_set(observation_ids, client.get_observation, "observation_id", args.max_observations),
            "documents": fetch_detail_set(document_ids, client.get_document, "document_id", args.max_documents),
            "chunks": fetch_detail_set(chunk_ids, client.get_chunk, "chunk_id", args.max_chunks),
        },
        "special_get": {},
    }

    if args.skip_project_chunks:
        report["special_get"]["project_chunks_by_case"] = {"skipped": True}
    else:
        report["special_get"]["project_chunks_by_case"] = fetch_detail_set(
            project_case_ids,
            client.get_project_chunks,
            "case_id",
            args.max_projects,
        )

    if args.skip_observation_similar:
        report["special_get"]["observation_similar_by_id"] = {"skipped": True}
    else:
        report["special_get"]["observation_similar_by_id"] = fetch_detail_set(
            observation_ids,
            lambda obs_id: client.get_observation_similar(
                obs_id,
                args.similar_limit,
                args.similar_restrict_to_project_type == "true",
            ),
            "observation_id",
            args.max_observations,
        )

    if args.skip_chunk_search:
        report["special_get"]["project_chunk_search_by_case"] = {"skipped": True}
    else:
        report["special_get"]["project_chunk_search_by_case"] = fetch_detail_set(
            project_case_ids,
            lambda case_id: client.get_project_chunk_search(case_id, args.chunk_search_query),
            "case_id",
            args.max_projects,
        )

    report["finished_at"] = now_iso()

    output_path = (
        Path(args.output).resolve()
        if args.output
        else base_dir / f"backend_gettable_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    )
    write_json(output_path, report)

    print("=== GET Coverage Summary ===")
    print(f"state file: {state_path}")
    print(
        "selected ids: "
        f"projects={len(project_case_ids)} "
        f"observations={len(observation_ids)} "
        f"documents={len(document_ids)} "
        f"chunks={len(chunk_ids)}"
    )
    print(
        "detail found: "
        f"projects={report['detail_get']['projects']['found']} "
        f"observations={report['detail_get']['observations']['found']} "
        f"documents={report['detail_get']['documents']['found']} "
        f"chunks={report['detail_get']['chunks']['found']}"
    )

    special = report.get("special_get", {})
    if isinstance(special.get("project_chunks_by_case"), dict) and not special["project_chunks_by_case"].get("skipped"):
        print(f"project chunks found: {special['project_chunks_by_case']['found']}")
    if isinstance(special.get("observation_similar_by_id"), dict) and not special["observation_similar_by_id"].get("skipped"):
        print(f"observation similar found: {special['observation_similar_by_id']['found']}")
    if isinstance(special.get("project_chunk_search_by_case"), dict) and not special["project_chunk_search_by_case"].get("skipped"):
        print(f"project chunk search found: {special['project_chunk_search_by_case']['found']}")

    print(f"output: {output_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Interrupted by user")
        sys.exit(130)