"""Módulo auxiliar para interactuar con el cache de análisis de observaciones vía API.

Este módulo reemplaza la lectura/escritura del archivo local
analisis_observaciones_*.json con llamadas al backend:

  - POST /api/analysis/observation-cache/resolve-bulk/
  - POST /api/analysis/observation-cache/upsert-bulk/

USO EN seia_scraper_s3.py:
    En lugar de cargar el JSON previo y usar ``existing_analysis`` dict,
    el scraper usa este módulo para consultar el backend.

    ANTES (v1):
        existing_analysis = {}
        with open(latest_json_path) as f:
            prev = json.load(f)
        for proj in prev['projects']:
            for obs in proj['observations']:
                index_existing_analysis_entry(existing_analysis, proj_id, obs)
        ...
        cached_obs = find_existing_analysis_entry(existing_analysis, proj_id, url)

    DESPUÉS (v2):
        from analysis_cache_client import AnalysisCacheClient
        cache_client = AnalysisCacheClient(api_root="https://...")
        hits = cache_client.resolve(signatures=[sig1, sig2, ...])
        # 'hits' contiene los análisis cacheados, 'misses' las que hay que analizar
        ...
        cache_client.upsert([{cache_signature: ..., content_summary: ..., ...}])
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

import requests


def build_analysis_cache_signature(
    project_id: str | int,
    url_doc: str = "",
    url_doc_original: str = "",
    sender: str = "",
    addressee: str = "",
    date: str = "",
) -> str:
    """Construye firma estable para cache de análisis.

    Usa los mismos campos que ``index_existing_analysis_entry`` usa como claves
    del dict local, pero consolidados en un SHA1.
    """
    parts = [
        str(project_id).strip(),
        str(url_doc).strip(),
        str(url_doc_original).strip(),
        str(sender).strip().lower(),
        str(addressee).strip().lower(),
        str(date).strip(),
    ]
    combined = "|".join(parts)
    return hashlib.sha1(combined.encode("utf-8", errors="ignore")).hexdigest()


class AnalysisCacheClient:
    """Cliente HTTP para el cache de análisis de observaciones en el backend.

    Reemplaza la lectura/escritura del archivo analisis_observaciones_*.json
    con llamadas al backend API.
    """

    def __init__(
        self,
        api_root: str,
        auth_token: str = "",
        auth_scheme: str = "Bearer",
        timeout: int = 60,
    ):
        self.api_root = api_root.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "SEIA-AnalysisCacheClient/1.0",
        })
        if auth_token:
            self.session.headers["Authorization"] = f"{auth_scheme} {auth_token}"

        self.resolve_url = f"{self.api_root}/analysis/observation-cache/resolve-bulk/"
        self.upsert_url = f"{self.api_root}/analysis/observation-cache/upsert-bulk/"

    def resolve(
        self, signatures: list[str], batch_size: int = 200
    ) -> dict[str, dict[str, Any]]:
        """Consulta cuáles firmas ya tienen análisis cacheado.

        Returns:
            Dict[signature -> observation_data] para los hits.
            Las firmas no encontradas simplemente no aparecen en el dict.
        """
        hits: dict[str, dict[str, Any]] = {}

        for i in range(0, len(signatures), batch_size):
            batch = signatures[i : i + batch_size]
            try:
                resp = self.session.post(
                    self.resolve_url,
                    json={"signatures": batch},
                    timeout=self.timeout,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    for hit in data.get("hits", []):
                        sig = hit.get("cache_signature", "")
                        if sig:
                            hits[sig] = hit
            except Exception as e:
                print(f"[WARN] analysis cache resolve failed: {e}")

        return hits

    def upsert(
        self, items: list[dict[str, Any]], batch_size: int = 100
    ) -> list[dict[str, Any]]:
        """Guarda resultados de análisis OpenAI en el cache del backend.

        Cada item debe incluir al menos:
            - cache_signature: str
            - project_case_id: int
            - content_summary: str (opcional)
            - answer_ice: str (opcional)
            - ... otros campos opcionales

        Returns:
            Lista de resultados con {cache_signature, action, id} por item.
        """
        results: list[dict[str, Any]] = []

        for i in range(0, len(items), batch_size):
            batch = items[i : i + batch_size]
            try:
                resp = self.session.post(
                    self.upsert_url,
                    json={"items": batch},
                    timeout=self.timeout,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    results.extend(data.get("results", []))
                else:
                    print(f"[WARN] analysis cache upsert returned {resp.status_code}")
            except Exception as e:
                print(f"[WARN] analysis cache upsert failed: {e}")

        return results

    def resolve_for_project(
        self,
        project_id: str | int,
        observations: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Resuelve cache para un lote de observaciones de un proyecto.

        Returns:
            (hits_by_signature, miss_signatures)
            - hits_by_signature: dict de firma -> datos cacheados
            - miss_signatures: lista de firmas sin cache (necesitan análisis OpenAI)
        """
        signatures = []
        sig_map: dict[str, dict[str, Any]] = {}

        for obs in observations:
            sig = build_analysis_cache_signature(
                project_id=project_id,
                url_doc=obs.get("URL documento descarga", ""),
                url_doc_original=obs.get("URL documento original", ""),
                sender=obs.get("Remitente", ""),
                addressee=obs.get("Destinatario", ""),
                date=obs.get("Fecha", ""),
            )
            signatures.append(sig)
            sig_map[sig] = obs

        if not signatures:
            return {}, []

        hits = self.resolve(signatures)
        misses = [sig for sig in signatures if sig not in hits]

        return hits, misses

    def upsert_analysis_result(
        self,
        project_id: str | int,
        observation: dict[str, Any],
        analysis_result: dict[str, Any],
    ) -> None:
        """Guarda un resultado de análisis individual en el cache.

        Se llama después de cada análisis exitoso con OpenAI.
        """
        sig = build_analysis_cache_signature(
            project_id=project_id,
            url_doc=observation.get("URL documento descarga", ""),
            url_doc_original=observation.get("URL documento original", ""),
            sender=observation.get("Remitente", ""),
            addressee=observation.get("Destinatario", ""),
            date=observation.get("Fecha", ""),
        )

        item = {
            "cache_signature": sig,
            "project_case_id": int(str(project_id).strip()),
            "content_summary": analysis_result.get("content_summary", ""),
            "answer_ice": analysis_result.get("answer_ice", ""),
            "answer_ice_source": analysis_result.get("answer_ice_source", ""),
            "answer_expediente": analysis_result.get("answer_expediente", ""),
            "answer_expediente_source": analysis_result.get("answer_expediente_source", ""),
            "content_source": analysis_result.get("content_source", ""),
            "sender": str(observation.get("Remitente", "")),
            "addressee": str(observation.get("Destinatario", "")),
            "observation_date": str(observation.get("Fecha", "")),
            "url_doc": str(observation.get("URL documento descarga", "")),
            "url_doc_original": str(observation.get("URL documento original", "")),
        }

        self.upsert([item])
