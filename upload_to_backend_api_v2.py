#!/usr/bin/env python3
"""Upload SEIA data to backend APIs — V2 (sin archivos de estado local).

Este script es el reemplazo de upload_to_backend_api.py. La diferencia principal
es que NO usa backend_upload_state.json para deduplicación. En su lugar, usa
los nuevos endpoints upsert del backend:

  - POST /api/core/projects/upsert/         (por case_id)
  - POST /api/core/observations/upsert/      (por observation_signature)
  - POST /api/docs/documents/upsert/         (por bucket_key)
  - POST /api/docs/document-chunks/upsert/   (por document+chunk_index+strategy)
  - POST /api/docs/document-chunk-embeddings/ (ya era upsert)

Archivos intermedios ELIMINADOS:
  ✗ backend_upload_state.json  → reemplazado por upsert APIs
  ✗ Heurística de recuperación por chunks → reemplazado por document upsert

Archivos que AÚN se consumen (pendiente de eliminar en fases posteriores):
  - analisis_observaciones_*.json  (Fase 2: cache de análisis API)
  - payload_embeddings_backend_*.json (Fase 4: streaming directo)
  - seia_observaciones.xlsx (Fase 3: fuente incremental API)
"""

from __future__ import annotations

import argparse
import atexit
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

# Reutiliza utilidades del uploader original (no duplicar código).
from upload_to_backend_api import (
    DEFAULT_CORE_ROOT,
    DEFAULT_DOCS_ROOT,
    BackendClient,
    ProjectRecord,
    StdoutTee,
    absolutize_url,
    build_observation_payload,
    build_observation_signature,
    build_project_payload,
    ensure_trailing_slash,
    find_latest_file,
    format_duration,
    format_rate,
    keep_top_slowest,
    limit_list,
    load_dotenv,
    load_excel_projects_index,
    build_project_lookup_from_analysis,
    merge_project_data,
    normalize_text,
    now_iso,
    parse_case_ids,
    parse_int,
    perf_now,
    read_json,
    write_json,
)

import os


# ---------------------------------------------------------------------------
# BackendClientV2: extiende BackendClient con métodos upsert
# ---------------------------------------------------------------------------

class BackendClientV2(BackendClient):
    """Extiende BackendClient con los nuevos endpoints upsert.

    Los endpoints originales (create) se mantienen por compatibilidad.
    Los nuevos métodos upsert_* reemplazan la lógica de UploadState.
    """

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)

        # Nuevos endpoints upsert (descubiertos o por convención)
        self.projects_upsert_url = absolutize_url(
            urljoin(self.core_root, "projects/upsert/"), self.core_root
        )
        self.observations_upsert_url = absolutize_url(
            urljoin(self.core_root, "observations/upsert/"), self.core_root
        )
        self.documents_upsert_url = absolutize_url(
            urljoin(self.docs_root, "documents/upsert/"), self.docs_root
        )
        self.document_chunks_upsert_url = absolutize_url(
            urljoin(self.docs_root, "document-chunks/upsert/"), self.docs_root
        )

    def upsert_project(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea o actualiza proyecto por case_id. Retorna (status, response).
        Response incluye campo 'action': 'created'|'updated'|'unchanged'.
        """
        response = self._request("POST", self.projects_upsert_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def upsert_observation(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea o reutiliza observación por observation_signature.
        Response incluye campo 'action': 'created'|'reused'.
        """
        response = self._request("POST", self.observations_upsert_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def upsert_document(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea o reutiliza documento por bucket_key.
        Response incluye campo 'action': 'created'|'reused'.
        """
        response = self._request("POST", self.documents_upsert_url, json=payload)
        return response.status_code, self._json_or_text(response)

    def upsert_chunk(self, payload: dict[str, Any]) -> tuple[int, Any]:
        """Crea o reutiliza chunk por (document_id, chunk_index, chunk_strategy).
        Response incluye campo 'action': 'created'|'reused'.
        """
        response = self._request("POST", self.document_chunks_upsert_url, json=payload)
        return response.status_code, self._json_or_text(response)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parser_v2() -> argparse.ArgumentParser:
    """CLI del uploader v2 — sin --state-path."""
    p = argparse.ArgumentParser(
        description="Upload SEIA artifacts to backend APIs (V2 — sin estado local)"
    )

    p.add_argument("--analysis-json", default=None, help="Path to analisis_observaciones_*.json")
    p.add_argument("--embeddings-json", default=None, help="Path to payload_embeddings_backend_*.json")
    p.add_argument("--excel", default="seia_observaciones.xlsx", help="Path to Excel with Proyectos sheet")

    p.add_argument("--core-root", default=os.getenv("BACKEND_CORE_API_ROOT", DEFAULT_CORE_ROOT))
    p.add_argument("--docs-root", default=os.getenv("BACKEND_DOCS_API_ROOT", DEFAULT_DOCS_ROOT))

    p.add_argument("--auth-token", default=os.getenv("BACKEND_API_TOKEN", ""))
    p.add_argument("--auth-scheme", default=os.getenv("BACKEND_API_AUTH_SCHEME", "Bearer"))

    p.add_argument("--skip-projects", action="store_true")
    p.add_argument("--skip-observations", action="store_true")
    p.add_argument("--skip-documents", action="store_true")

    p.add_argument("--max-projects", type=int, default=None)
    p.add_argument("--max-observations", type=int, default=None)
    p.add_argument("--max-documents", type=int, default=None)

    p.add_argument("--timeout", type=int, default=60)
    p.add_argument("--retries", type=int, default=2)
    p.add_argument(
        "--retry-forever", action=argparse.BooleanOptionalAction, default=True,
    )
    p.add_argument("--retry-max-sleep", type=float, default=30.0)
    p.add_argument("--retry-log-every", type=int, default=10)
    p.add_argument("--dry-run", action="store_true")

    p.add_argument("--log-http-requests", action="store_true")
    p.add_argument("--log-observation-every", type=int, default=100)
    p.add_argument("--log-document-every", type=int, default=10)
    p.add_argument("--log-chunk-every", type=int, default=500)
    p.add_argument("--log-path", default=None)
    p.add_argument("--report-path", default=None)

    # NOTA: --state-path YA NO EXISTE en v2
    return p


# ---------------------------------------------------------------------------
# Main — flujo simplificado sin UploadState
# ---------------------------------------------------------------------------

def main() -> None:
    """Orquesta la carga usando endpoints upsert (sin estado local)."""
    load_dotenv()
    args = parser_v2().parse_args()

    run_started_at = perf_now()
    phase_timings: dict[str, float] = {}
    slowest_documents: list[dict[str, Any]] = []
    log_observation_every = max(int(args.log_observation_every), 0)
    log_document_every = max(int(args.log_document_every), 0)
    log_chunk_every = max(int(args.log_chunk_every), 0)

    base_dir = Path(__file__).resolve().parent

    # --- Logging (igual que v1) ---
    log_path = (
        Path(args.log_path).resolve()
        if args.log_path
        else base_dir / f"backend_upload_v2_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stdout_before_tee = sys.stdout
    log_handle = log_path.open("a", encoding="utf-8")
    sys.stdout = StdoutTee(stdout_before_tee, log_handle)

    def _cleanup():
        try: sys.stdout.flush()
        except Exception: pass
        try: log_handle.flush(); log_handle.close()
        except Exception: pass
        try: sys.stdout = stdout_before_tee
        except Exception: pass

    atexit.register(_cleanup)
    print(f"[LOG] V2 uploader — sin estado local")
    print(f"[LOG] log file: {log_path}")

    # --- 1) Cargar artefactos de entrada ---
    input_loading_started_at = perf_now()

    analysis_path = (
        Path(args.analysis_json).resolve() if args.analysis_json
        else find_latest_file(base_dir, "analisis_observaciones_", ".json")
    )
    if analysis_path is None or not analysis_path.exists():
        raise FileNotFoundError("No analysis JSON found. Provide --analysis-json.")

    embeddings_path = (
        Path(args.embeddings_json).resolve() if args.embeddings_json
        else find_latest_file(base_dir, "payload_embeddings_backend_", ".json")
    )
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
        print(f"[WARN] Excel not found at {excel_path}.")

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

    phase_timings["input_loading_seconds"] = perf_now() - input_loading_started_at
    print(
        f"[TIME] input loading: {format_duration(phase_timings['input_loading_seconds'])} "
        f"(analysis_projects={len(analysis_projects)} embeddings_documents={len(embedding_documents)})"
    )

    # --- 2) Inicializar cliente HTTP V2 (SIN UploadState) ---
    backend_client_init_started_at = perf_now()
    client = BackendClientV2(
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

    print("=== Endpoint Discovery (V2) ===")
    print(f"core projects upsert: {client.projects_upsert_url}")
    print(f"core observations upsert: {client.observations_upsert_url}")
    print(f"docs documents upsert: {client.documents_upsert_url}")
    print(f"docs chunks upsert: {client.document_chunks_upsert_url}")
    print(f"docs embeddings create: {client.document_chunk_embeddings_create_url}")

    # --- 3) Reporte acumulado ---
    report: dict[str, Any] = {
        "version": "v2",
        "started_at": now_iso(),
        "inputs": {
            "analysis_json": str(analysis_path),
            "embeddings_json": str(embeddings_path) if embeddings_path else "",
            "excel": str(excel_path),
            "dry_run": bool(args.dry_run),
        },
        "projects": {"created": 0, "updated": 0, "unchanged": 0, "failed": 0, "errors": []},
        "observations": {"created": 0, "reused": 0, "failed": 0, "errors": []},
        "documents": {"created": 0, "reused": 0, "failed": 0, "errors": []},
        "chunks": {"created": 0, "reused": 0, "failed": 0, "errors": []},
        "embeddings": {"upserted": 0, "failed": 0, "errors": []},
    }

    case_ids = parse_case_ids(analysis_projects, embedding_documents)
    case_ids = limit_list(case_ids, args.max_projects)
    ensured_projects: set[int] = set()

    # ===================================================================
    # 4) UPSERT PROJECTS — reemplaza GET+CREATE+state.projects
    # ===================================================================
    print("\n=== Upsert Projects ===")
    ensure_projects_started_at = perf_now()
    total_projects = len(case_ids)

    for project_idx, case_id in enumerate(case_ids, start=1):
        if args.skip_projects:
            report["projects"]["failed"] += 1
            continue

        merged = merge_project_data(
            case_id=case_id,
            analysis_project=analysis_project_lookup.get(case_id),
            excel_project=excel_projects_index.get(case_id),
        )

        if not normalize_text(merged.commune) or not normalize_text(merged.project_type_code):
            report["projects"]["failed"] += 1
            print(f"[ERR] project case_id={case_id} missing commune or project_type")
            continue

        project_payload = build_project_payload(merged)

        if args.dry_run:
            ensured_projects.add(case_id)
            report["projects"]["created"] += 1
            print(f"[DRY] would upsert project case_id={case_id}")
            continue

        # UN SOLO CALL — sin GET previo ni state lookup
        status_code, response = client.upsert_project(project_payload)
        if status_code in {200, 201} and isinstance(response, dict):
            action = response.get("action", "created")
            report["projects"][action] = report["projects"].get(action, 0) + 1
            ensured_projects.add(case_id)
            print(f"[OK] project case_id={case_id} action={action} id={response.get('id')}")
        else:
            report["projects"]["failed"] += 1
            report["projects"]["errors"].append({"case_id": case_id, "status": status_code})
            print(f"[ERR] project upsert failed case_id={case_id} status={status_code}")

    phase_timings["ensure_projects_seconds"] = perf_now() - ensure_projects_started_at
    print(f"[TIME] upsert projects: {format_duration(phase_timings['ensure_projects_seconds'])}")

    # ===================================================================
    # 5) UPSERT OBSERVATIONS — reemplaza state.observations + signature lookup
    # ===================================================================
    print("\n=== Upsert Observations ===")
    observations_started_at = perf_now()
    uploaded_observation_count = 0
    processed_observation_count = 0

    if not args.skip_observations:
        for project in analysis_projects:
            case_id = parse_int(project.get("id"))
            if case_id is None or case_id not in ensured_projects:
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

                processed_observation_count += 1
                payload = build_observation_payload(
                    case_id=case_id,
                    project_holder=merged.holder,
                    project_submitted_at=merged.submitted_at,
                    observation=observation,
                    obs_index=obs_index,
                )

                # Calcula firma SOLO con campos deterministas del SEA (NUEVO en v2)
                signature = build_observation_signature(case_id, payload, observation_raw=observation)
                payload["observation_signature"] = signature

                if args.dry_run:
                    report["observations"]["created"] += 1
                    uploaded_observation_count += 1
                    continue

                # UN SOLO CALL — sin state lookup previo
                obs_status, obs_response = client.upsert_observation(payload)
                if obs_status in {200, 201} and isinstance(obs_response, dict):
                    action = obs_response.get("action", "created")
                    report["observations"][action] = report["observations"].get(action, 0) + 1
                    uploaded_observation_count += 1
                else:
                    report["observations"]["failed"] += 1
                    report["observations"]["errors"].append({
                        "case_id": case_id, "status": obs_status, "response": obs_response,
                    })

                if log_observation_every and processed_observation_count % log_observation_every == 0:
                    elapsed = perf_now() - observations_started_at
                    print(
                        f"[OBS PROGRESS] processed={processed_observation_count} "
                        f"created={report['observations']['created']} "
                        f"reused={report['observations']['reused']} "
                        f"elapsed={format_duration(elapsed)}"
                    )

    phase_timings["upload_observations_seconds"] = perf_now() - observations_started_at
    print(
        f"[TIME] upsert observations: {format_duration(phase_timings['upload_observations_seconds'])} "
        f"(created={report['observations']['created']}, reused={report['observations']['reused']})"
    )

    # ===================================================================
    # 6) UPSERT DOCUMENTS + CHUNKS + EMBEDDINGS
    #    Reemplaza: state.documents, state.chunks, recover_document_id_from_chunks
    # ===================================================================
    print("\n=== Upsert Docs/Chunks/Embeddings ===")
    docs_started_at = perf_now()

    if args.skip_documents:
        print("[SKIP] docs upload disabled")
    elif not embedding_documents:
        print("[SKIP] no embeddings JSON documents found")
    else:
        documents_iter = limit_list(embedding_documents, args.max_documents)
        total_documents = len(documents_iter)
        processed_chunks_count = 0

        for doc_idx, document in enumerate(documents_iter, start=1):
            if not isinstance(document, dict):
                continue

            document_payload = document.get("documents_create_payload", {})
            if not isinstance(document_payload, dict):
                continue

            case_id = parse_int(document_payload.get("project_case_id"))
            bucket_key = normalize_text(document_payload.get("bucket_key"))

            if case_id is None or not bucket_key or case_id not in ensured_projects:
                report["documents"]["failed"] += 1
                continue

            print(f"[DOC {doc_idx}/{total_documents}] case_id={case_id} bucket_key={bucket_key[:60]}...")

            if args.dry_run:
                document_id = -1
                report["documents"]["created"] += 1
            else:
                # UN SOLO CALL — sin state lookup ni heurística de chunks
                doc_status, doc_response = client.upsert_document(document_payload)
                if doc_status in {200, 201} and isinstance(doc_response, dict):
                    document_id = parse_int(doc_response.get("id"))
                    action = doc_response.get("action", "created")
                    report["documents"][action] = report["documents"].get(action, 0) + 1
                    print(f"  [OK] document action={action} id={document_id}")
                else:
                    report["documents"]["failed"] += 1
                    report["documents"]["errors"].append({
                        "case_id": case_id, "bucket_key": bucket_key,
                        "status": doc_status, "response": doc_response,
                    })
                    print(f"  [ERR] document upsert failed status={doc_status}")
                    continue

            if document_id is None:
                report["documents"]["failed"] += 1
                continue

            # --- Chunks ---
            chunks = document.get("chunks", []) if isinstance(document.get("chunks"), list) else []

            for chunk in chunks:
                processed_chunks_count += 1
                chunk_create = chunk.get("document_chunk_create_payload_template", {})
                embedding_create = chunk.get("document_chunk_embedding_create_payload_template", {})

                chunk_index = parse_int(chunk_create.get("chunk_index"))
                chunk_strategy = normalize_text(chunk_create.get("chunk_strategy")) or "char-window-overlap"
                chunk_text = normalize_text(chunk_create.get("text"))

                if chunk_index is None or not chunk_text:
                    report["chunks"]["failed"] += 1
                    continue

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
                    report["chunks"]["created"] += 1
                else:
                    # UN SOLO CALL — sin state lookup ni recover_chunk_id_from_cache
                    chunk_status, chunk_response = client.upsert_chunk(create_payload)
                    if chunk_status in {200, 201} and isinstance(chunk_response, dict):
                        chunk_id = parse_int(chunk_response.get("id"))
                        action = chunk_response.get("action", "created")
                        report["chunks"][action] = report["chunks"].get(action, 0) + 1
                    else:
                        report["chunks"]["failed"] += 1
                        report["chunks"]["errors"].append({
                            "case_id": case_id, "chunk_index": chunk_index,
                            "status": chunk_status,
                        })
                        continue

                if chunk_id is None:
                    report["chunks"]["failed"] += 1
                    continue

                # --- Embedding (ya era upsert en v1, no cambia) ---
                source_text = normalize_text(embedding_create.get("source_text")) or chunk_text
                embedding_payload = {"chunk_id": chunk_id, "source_text": source_text}

                if args.dry_run:
                    report["embeddings"]["upserted"] += 1
                    continue

                emb_status, _ = client.create_embedding(embedding_payload)
                if emb_status in {200, 201}:
                    report["embeddings"]["upserted"] += 1
                else:
                    report["embeddings"]["failed"] += 1

                if log_chunk_every and processed_chunks_count % log_chunk_every == 0:
                    elapsed = perf_now() - docs_started_at
                    print(
                        f"    [CHUNK PROGRESS] processed={processed_chunks_count} "
                        f"elapsed={format_duration(elapsed)}"
                    )

    phase_timings["upload_docs_chunks_embeddings_seconds"] = perf_now() - docs_started_at
    print(
        f"[TIME] upsert docs/chunks/embeddings: "
        f"{format_duration(phase_timings['upload_docs_chunks_embeddings_seconds'])}"
    )

    # ===================================================================
    # 7) Reporte final (sin persistir estado — ya no hay state file)
    # ===================================================================
    phase_timings["total_runtime_seconds"] = perf_now() - run_started_at
    report["finished_at"] = now_iso()
    report["timings"] = {k: round(v, 6) for k, v in phase_timings.items()}
    report["http_metrics"] = client.export_http_metrics()

    report_path = (
        Path(args.report_path).resolve() if args.report_path
        else base_dir / f"backend_upload_v2_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    )
    write_json(report_path, report)

    print("\n=== Summary (V2 — sin estado local) ===")
    print(f"projects created: {report['projects']['created']}")
    print(f"projects updated: {report['projects']['updated']}")
    print(f"projects unchanged: {report['projects']['unchanged']}")
    print(f"projects failed: {report['projects']['failed']}")
    print(f"observations created: {report['observations']['created']}")
    print(f"observations reused: {report['observations']['reused']}")
    print(f"observations failed: {report['observations']['failed']}")
    print(f"documents created: {report['documents']['created']}")
    print(f"documents reused: {report['documents']['reused']}")
    print(f"chunks created: {report['chunks']['created']}")
    print(f"chunks reused: {report['chunks']['reused']}")
    print(f"embeddings upserted: {report['embeddings']['upserted']}")
    print(f"\nlog: {log_path}")
    print(f"report: {report_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Interrupted by user")
        sys.exit(130)
