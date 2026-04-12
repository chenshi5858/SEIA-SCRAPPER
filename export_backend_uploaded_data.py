#!/usr/bin/env python3
"""Export backend data to a JSON output file.

This script retrieves data from both API roots:
- /api/core/
- /api/docs/

It exports:
1) Full list endpoints (projects, observations, documents, chunks, embeddings)
2) Details for IDs tracked in backend_upload_state.json

The output is a single JSON file with all retrieved records and summary stats.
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
from urllib.parse import urljoin, urlparse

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
        # Keep scheme aligned with configured root to avoid redirect side effects.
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
        return (base_dir / "backend_upload_state.json").resolve()

    candidate = Path(state_arg)
    if candidate.is_absolute():
        return candidate.resolve()

    cwd_path = (Path.cwd() / candidate).resolve()
    script_path = (base_dir / candidate).resolve()

    if cwd_path.exists():
        return cwd_path
    return script_path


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
                "User-Agent": "SEIA-BackendExporter/1.0",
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

    def _request_json(self, method: str, url: str, **kwargs: Any) -> tuple[int, Any]:
        response = self._request(method, url, **kwargs)
        return response.status_code, self._json_or_text(response)

    def _discover_root(self, root_url: str) -> dict[str, Any]:
        try:
            status, payload = self._request_json("GET", root_url)
            if status == 200 and isinstance(payload, dict):
                return payload
        except Exception:
            pass
        return {}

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

    def collect_list(self, url: str, max_items: int | None, max_pages: int | None) -> dict[str, Any]:
        items: list[Any] = []
        pages = 0
        visited_next: set[str] = set()
        current_url = absolutize_url(url, self.core_root)

        while current_url:
            status, payload = self._request_json("GET", current_url)
            pages += 1

            if status != 200:
                return {
                    "url": url,
                    "status": status,
                    "pages": pages,
                    "items": items,
                    "count": len(items),
                    "error": payload,
                }

            if isinstance(payload, list):
                items.extend(payload)
                break

            if isinstance(payload, dict):
                page_items = payload.get("results")
                if isinstance(page_items, list):
                    items.extend(page_items)
                else:
                    return {
                        "url": url,
                        "status": status,
                        "pages": pages,
                        "items": items,
                        "count": len(items),
                        "error": payload,
                    }

                next_url = normalize_text(payload.get("next"))
                if not next_url:
                    break

                next_url = absolutize_url(next_url, current_url)
                if next_url in visited_next:
                    break
                visited_next.add(next_url)
                current_url = next_url
            else:
                return {
                    "url": url,
                    "status": status,
                    "pages": pages,
                    "items": items,
                    "count": len(items),
                    "error": payload,
                }

            if max_pages is not None and pages >= max_pages:
                break
            if max_items is not None and len(items) >= max_items:
                items = items[:max_items]
                break

        return {
            "url": url,
            "status": 200,
            "pages": pages,
            "items": items,
            "count": len(items),
            "error": None,
        }


def load_state_maps(state_path: Path) -> dict[str, Any]:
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
            if parsed is not None:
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


def fetch_detail_set(
    ids: list[int],
    getter: Any,
    key_name: str,
    max_items: int | None,
) -> dict[str, Any]:
    selected = ids if max_items is None else ids[: max(int(max_items), 0)]

    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for identifier in selected:
        status, payload = getter(identifier)
        if status == 200 and isinstance(payload, dict):
            items.append(payload)
        else:
            errors.append(
                {
                    key_name: identifier,
                    "status": status,
                    "response": payload,
                }
            )

    return {
        "requested": len(selected),
        "found": len(items),
        "missing_or_error": len(errors),
        "items": items,
        "errors": errors,
    }


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Export uploaded backend data to a JSON output file")

    p.add_argument("--core-root", default=os.getenv("BACKEND_CORE_API_ROOT", DEFAULT_CORE_ROOT), help="Core API root")
    p.add_argument("--docs-root", default=os.getenv("BACKEND_DOCS_API_ROOT", DEFAULT_DOCS_ROOT), help="Docs API root")

    p.add_argument("--auth-token", default=os.getenv("BACKEND_API_TOKEN", ""), help="Optional API auth token")
    p.add_argument("--auth-scheme", default=os.getenv("BACKEND_API_AUTH_SCHEME", "Bearer"), help="Auth scheme")

    p.add_argument("--state-path", default="backend_upload_state.json", help="Path to backend_upload_state.json")
    p.add_argument("--output", default=None, help="Output JSON path")

    p.add_argument("--timeout", type=int, default=60, help="HTTP timeout seconds")
    p.add_argument("--retries", type=int, default=2, help="Retries for transient HTTP errors")
    p.add_argument("--retry-sleep", type=float, default=1.5, help="Retry backoff base seconds")

    p.add_argument("--max-list-items", type=int, default=None, help="Optional cap for each list endpoint")
    p.add_argument("--max-list-pages", type=int, default=None, help="Optional max pages for each list endpoint")
    p.add_argument("--max-state-details", type=int, default=None, help="Optional cap for each state detail section")

    p.add_argument("--skip-list-endpoints", action="store_true", help="Skip full list exports")
    p.add_argument("--skip-state-details", action="store_true", help="Skip fetching details from state IDs")

    return p


def main() -> None:
    load_dotenv()
    args = parser().parse_args()

    base_dir = Path(__file__).resolve().parent
    state_path = resolve_state_path(args.state_path, base_dir)

    client = BackendReadClient(
        core_root=args.core_root,
        docs_root=args.docs_root,
        auth_token=args.auth_token,
        auth_scheme=args.auth_scheme,
        timeout=args.timeout,
        retries=args.retries,
        retry_sleep=args.retry_sleep,
    )

    report: dict[str, Any] = {
        "started_at": now_iso(),
        "inputs": {
            "core_root": client.core_root,
            "docs_root": client.docs_root,
            "state_path": str(state_path),
            "max_list_items": args.max_list_items,
            "max_list_pages": args.max_list_pages,
            "max_state_details": args.max_state_details,
            "skip_list_endpoints": bool(args.skip_list_endpoints),
            "skip_state_details": bool(args.skip_state_details),
        },
        "endpoint_discovery": {
            "core_endpoints": client.core_endpoints,
            "docs_endpoints": client.docs_endpoints,
        },
        "lists": {},
        "state_summary": {},
        "state_details": {},
    }

    if args.skip_list_endpoints:
        report["lists"] = {"skipped": True}
    else:
        core_projects_url = absolutize_url(
            str(client.core_endpoints.get("projects_create") or urljoin(client.core_root, "projects/")),
            client.core_root,
        )
        core_observations_url = absolutize_url(
            str(client.core_endpoints.get("observations_create") or urljoin(client.core_root, "observations/")),
            client.core_root,
        )
        docs_documents_url = absolutize_url(
            str(client.docs_endpoints.get("documents_create") or urljoin(client.docs_root, "documents/")),
            client.docs_root,
        )
        docs_chunks_url = absolutize_url(
            str(client.docs_endpoints.get("document_chunks_create") or urljoin(client.docs_root, "document-chunks/")),
            client.docs_root,
        )
        docs_embeddings_url = absolutize_url(
            str(client.docs_endpoints.get("document_chunk_embeddings_create") or urljoin(client.docs_root, "document-chunk-embeddings/")),
            client.docs_root,
        )

        report["lists"] = {
            "projects": client.collect_list(core_projects_url, args.max_list_items, args.max_list_pages),
            "observations": client.collect_list(core_observations_url, args.max_list_items, args.max_list_pages),
            "documents": client.collect_list(docs_documents_url, args.max_list_items, args.max_list_pages),
            "chunks": client.collect_list(docs_chunks_url, args.max_list_items, args.max_list_pages),
            "embeddings": client.collect_list(docs_embeddings_url, args.max_list_items, args.max_list_pages),
        }

    state_maps = load_state_maps(state_path)
    report["state_summary"] = {
        "project_case_ids": len(state_maps["project_case_ids"]),
        "observation_ids": len(state_maps["observation_ids"]),
        "document_ids": len(state_maps["document_ids"]),
        "chunk_ids": len(state_maps["chunk_ids"]),
    }

    if args.skip_state_details:
        report["state_details"] = {"skipped": True}
    else:
        report["state_details"] = {
            "projects": fetch_detail_set(
                state_maps["project_case_ids"],
                client.get_project,
                "case_id",
                args.max_state_details,
            ),
            "observations": fetch_detail_set(
                state_maps["observation_ids"],
                client.get_observation,
                "observation_id",
                args.max_state_details,
            ),
            "documents": fetch_detail_set(
                state_maps["document_ids"],
                client.get_document,
                "document_id",
                args.max_state_details,
            ),
            "chunks": fetch_detail_set(
                state_maps["chunk_ids"],
                client.get_chunk,
                "chunk_id",
                args.max_state_details,
            ),
        }

    report["finished_at"] = now_iso()

    output_path = (
        Path(args.output).resolve()
        if args.output
        else base_dir / f"backend_data_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    )
    write_json(output_path, report)

    print("=== Export Summary ===")
    print(f"state file: {state_path}")
    print(
        "state summary: "
        f"projects={report['state_summary']['project_case_ids']} "
        f"observations={report['state_summary']['observation_ids']} "
        f"documents={report['state_summary']['document_ids']} "
        f"chunks={report['state_summary']['chunk_ids']}"
    )

    if isinstance(report.get("lists"), dict) and not report["lists"].get("skipped"):
        print(
            "list counts: "
            f"projects={report['lists']['projects']['count']} "
            f"observations={report['lists']['observations']['count']} "
            f"documents={report['lists']['documents']['count']} "
            f"chunks={report['lists']['chunks']['count']} "
            f"embeddings={report['lists']['embeddings']['count']}"
        )

    if isinstance(report.get("state_details"), dict) and not report["state_details"].get("skipped"):
        print(
            "state detail found: "
            f"projects={report['state_details']['projects']['found']} "
            f"observations={report['state_details']['observations']['found']} "
            f"documents={report['state_details']['documents']['found']} "
            f"chunks={report['state_details']['chunks']['found']}"
        )

    print(f"output: {output_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Interrupted by user")
        sys.exit(130)
