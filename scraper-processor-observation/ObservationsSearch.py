"""ObservationsSearch: semantic retrieval of candidate responses for project observations."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parents[1]
MODULE_DIR = Path(__file__).resolve().parent
STATE_DIR = MODULE_DIR / "state"

DOCUMENTS_CATALOG_FILE = STATE_DIR / "documents_catalog.json"
SEARCH_RESULTS_DIR = STATE_DIR / "search_results"
EMBEDDINGS_DIR = STATE_DIR / "embeddings"

if str(ROOT_DIR) not in sys.path:
	sys.path.insert(0, str(ROOT_DIR))

import seia_scraper_s3 as legacy  # noqa: E402


def _norm(value: Any) -> str:
	text = unicodedata.normalize("NFKD", str(value or ""))
	text = "".join(ch for ch in text if not unicodedata.combining(ch))
	return re.sub(r"[^a-z0-9]+", "", text.lower())


def _resolve_column(columns: list[str], *normalized_candidates: str) -> str | None:
	candidates = {_norm(candidate) for candidate in normalized_candidates}
	for col in columns:
		if _norm(col) in candidates:
			return col
	return None


def _read_json(path: Path, default: Any) -> Any:
	if not path.exists():
		return default
	try:
		return json.loads(path.read_text(encoding="utf-8"))
	except Exception:
		return default


def _write_json(path: Path, payload: Any) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _basename_from_url(value: str) -> str:
	parsed = urlparse(str(value or "").strip())
	return unquote(Path(parsed.path).name)


class OpenAIEmbedder:
	def __init__(self, api_key: str, model: str):
		try:
			from openai import OpenAI
		except Exception as exc:
			raise RuntimeError(
				"No se pudo importar openai. Instala el paquete openai>=1.0.0."
			) from exc

		self.model = model
		self.client = OpenAI(api_key=api_key)

	def embed_text(self, text: str) -> list[float]:
		response = self.client.embeddings.create(
			model=self.model,
			input=text,
			encoding_format="float",
		)
		return response.data[0].embedding


class LocalEmbeddingsSearchStore:
	def __init__(self, embeddings_dir: Path):
		self.embeddings_dir = embeddings_dir

	def load_project_chunks(
		self,
		*,
		project_id: int,
		embedding_model: str,
	) -> list[dict[str, Any]]:
		if not self.embeddings_dir.exists():
			return []

		chunks: list[dict[str, Any]] = []
		for file_path in sorted(self.embeddings_dir.glob("document_*.json")):
			payload = _read_json(file_path, {})
			if payload.get("embedding_model") != embedding_model:
				continue
			try:
				item_project_id = int(payload.get("project_id"))
			except Exception:
				continue
			if item_project_id != int(project_id):
				continue

			document_id = int(payload.get("document_id"))
			source_path = str(payload.get("source_path", ""))
			for chunk in payload.get("chunks", []):
				embedding = chunk.get("embedding")
				if not isinstance(embedding, list) or not embedding:
					continue
				chunks.append(
					{
						"document_id": document_id,
						"chunk_index": int(chunk.get("chunk_index", 0)),
						"chunk_text": str(chunk.get("text", "")),
						"source_path": source_path,
						"embedding": embedding,
					}
				)

		return chunks

	def search(
		self,
		*,
		project_chunks: list[dict[str, Any]],
		query_embedding: list[float],
		limit: int,
	) -> list[dict[str, Any]]:
		ranked: list[dict[str, Any]] = []
		for item in project_chunks:
			chunk_embedding = item.get("embedding")
			if not isinstance(chunk_embedding, list):
				continue
			similarity = self._cosine_similarity(query_embedding, chunk_embedding)
			ranked.append(
				{
					"document_id": item["document_id"],
					"chunk_index": item["chunk_index"],
					"chunk_text": item["chunk_text"],
					"source_path": item["source_path"],
					"similarity": similarity,
				}
			)

		ranked.sort(key=lambda row: float(row["similarity"]), reverse=True)
		return ranked[:limit]

	def _cosine_similarity(self, vector_a: list[float], vector_b: list[float]) -> float:
		if len(vector_a) != len(vector_b) or not vector_a:
			return -1.0

		dot = 0.0
		norm_a = 0.0
		norm_b = 0.0
		for a_val, b_val in zip(vector_a, vector_b):
			dot += float(a_val) * float(b_val)
			norm_a += float(a_val) * float(a_val)
			norm_b += float(b_val) * float(b_val)

		if norm_a <= 0 or norm_b <= 0:
			return -1.0
		return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


@dataclass
class ObservationsSearchConfig:
	project_id: int
	excel_path: Path
	catalog_path: Path
	openai_api_key: str
	embedding_model: str = "text-embedding-3-small"
	top_k: int = 5
	observation_text_max_chars: int = 4000
	embeddings_dir: Path = EMBEDDINGS_DIR
	fallback_temp_dirs: tuple[str, ...] = (
		"temp_expediente_docs",
		"temp_ice_docs",
		"temp_html_docs",
	)


class ObservationsSearch:
	def __init__(self, config: ObservationsSearchConfig):
		self.config = config
		self.catalog_payload = _read_json(config.catalog_path, {})

	def run(self) -> dict[str, Any]:
		observations_df = self._load_project_observations()
		catalog_index = self._build_catalog_index()

		embedder = OpenAIEmbedder(
			api_key=self.config.openai_api_key,
			model=self.config.embedding_model,
		)
		store = LocalEmbeddingsSearchStore(self.config.embeddings_dir)

		project_chunks = store.load_project_chunks(
			project_id=self.config.project_id,
			embedding_model=self.config.embedding_model,
		)
		if not project_chunks:
			raise ValueError(
				"No hay chunks vectorizados para este proyecto en almacenamiento local. "
				"Ejecuta DocProcessor para sus documentos antes de buscar respuestas."
			)

		results: list[dict[str, Any]] = []
		for row_index, row in observations_df.iterrows():
			observation_text, source_path = self._extract_observation_text(
				row,
				catalog_index,
			)
			if not observation_text.strip():
				results.append(
					{
						"row_index": int(row_index),
						"source_path": source_path,
						"observation_excerpt": "",
						"existing_response": self._extract_existing_response(row),
						"candidate_response": "No se pudo extraer texto de la observacion.",
						"retrieved_chunks": [],
					}
				)
				continue

			query_text = observation_text[: self.config.observation_text_max_chars]
			embedding = embedder.embed_text(query_text)
			retrieved = store.search(
				project_chunks=project_chunks,
				query_embedding=embedding,
				limit=self.config.top_k,
			)

			existing_response = self._extract_existing_response(row)
			if existing_response:
				candidate_response = existing_response
			elif retrieved:
				candidate_response = retrieved[0]["chunk_text"][:1200]
			else:
				candidate_response = (
					"No se encontraron chunks relacionados para sugerir respuesta."
				)

			results.append(
				{
					"row_index": int(row_index),
					"source_path": source_path,
					"observation_excerpt": observation_text[:800],
					"existing_response": existing_response,
					"candidate_response": candidate_response,
					"retrieved_chunks": retrieved,
				}
			)

		payload = {
			"generated_at": datetime.utcnow().isoformat() + "Z",
			"project_id": self.config.project_id,
			"embedding_model": self.config.embedding_model,
			"top_k": self.config.top_k,
			"observations_count": len(results),
			"results": results,
		}

		output_path = (
			SEARCH_RESULTS_DIR
			/ f"project_{self.config.project_id}_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json"
		)
		_write_json(output_path, payload)
		payload["output_path"] = str(output_path)
		return payload

	def _load_project_observations(self) -> pd.DataFrame:
		if not self.config.excel_path.exists():
			raise FileNotFoundError(
				f"No se encontro el archivo Excel: {self.config.excel_path}"
			)

		df = pd.read_excel(self.config.excel_path, sheet_name="Observaciones")
		id_col = _resolve_column(df.columns.tolist(), "idexpediente")
		if id_col is None:
			raise ValueError("No se encontro la columna ID Expediente en Observaciones.")

		project_values = pd.to_numeric(df[id_col], errors="coerce").fillna(-1).astype(int)
		filtered = df.loc[project_values == int(self.config.project_id)].copy()
		if filtered.empty:
			raise ValueError(
				f"No hay observaciones para project_id={self.config.project_id} en el Excel."
			)
		return filtered

	def _build_catalog_index(self) -> dict[str, list[dict[str, Any]]]:
		by_filename: dict[str, list[dict[str, Any]]] = {}
		for item in self.catalog_payload.get("documents", []):
			filename = str(item.get("filename", "")).strip().lower()
			if not filename:
				continue
			by_filename.setdefault(filename, []).append(item)
		return by_filename

	def _extract_observation_text(
		self,
		row: pd.Series,
		catalog_index: dict[str, list[dict[str, Any]]],
	) -> tuple[str, str]:
		cols = row.index.tolist()
		url_download_col = _resolve_column(cols, "urldocumentodescarga")
		url_original_col = _resolve_column(cols, "urldocumentooriginal")

		url_candidates = []
		if url_download_col:
			url_candidates.append(str(row.get(url_download_col) or "").strip())
		if url_original_col:
			url_candidates.append(str(row.get(url_original_col) or "").strip())

		local_path = self._resolve_local_document_path(url_candidates, catalog_index)
		if not local_path:
			return "", ""

		try:
			text = legacy.extract_observation_text(str(local_path))
		except Exception:
			text = ""
		return text, str(local_path)

	def _resolve_local_document_path(
		self,
		url_candidates: list[str],
		catalog_index: dict[str, list[dict[str, Any]]],
	) -> Path | None:
		for url in url_candidates:
			basename = _basename_from_url(url).lower()
			if not basename:
				continue

			for item in catalog_index.get(basename, []):
				item_project_id = item.get("project_id")
				if item_project_id is not None and int(item_project_id) != self.config.project_id:
					continue
				path = Path(str(item.get("absolute_path", "")))
				if path.exists():
					return path

			for rel_dir in self.config.fallback_temp_dirs:
				candidate = ROOT_DIR / rel_dir / basename
				if candidate.exists():
					return candidate

		return None

	def _extract_existing_response(self, row: pd.Series) -> str:
		for col in row.index:
			normalized = _norm(col)
			if normalized.startswith("respuesta") and str(row.get(col) or "").strip():
				return str(row.get(col)).strip()
		return ""


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		description=(
			"ObservationsSearch toma un project_id, extrae textos de observaciones "
			"y busca respuestas semanticas sobre embeddings locales del proyecto."
		)
	)
	parser.add_argument("--project-id", type=int, required=True)
	parser.add_argument(
		"--excel-path",
		default=str(ROOT_DIR / "seia_observaciones.xlsx"),
		help="Excel base con hoja Observaciones.",
	)
	parser.add_argument(
		"--catalog-path",
		default=str(DOCUMENTS_CATALOG_FILE),
		help="Catalogo generado por Sentinel.",
	)
	parser.add_argument(
		"--openai-api-key",
		default=os.getenv("OPENAI_API_KEY", ""),
		help="API key de OpenAI.",
	)
	parser.add_argument(
		"--embedding-model",
		default="text-embedding-3-small",
		help="Modelo de embeddings para consulta.",
	)
	parser.add_argument("--top-k", type=int, default=5)
	parser.add_argument(
		"--embeddings-dir",
		default=str(EMBEDDINGS_DIR),
		help="Directorio local con embeddings generados por DocProcessor.",
	)
	return parser


def main() -> None:
	args = build_parser().parse_args()

	if not args.openai_api_key:
		raise ValueError("Debes definir --openai-api-key o variable OPENAI_API_KEY.")

	config = ObservationsSearchConfig(
		project_id=args.project_id,
		excel_path=Path(args.excel_path).resolve(),
		catalog_path=Path(args.catalog_path).resolve(),
		openai_api_key=args.openai_api_key,
		embedding_model=args.embedding_model,
		top_k=args.top_k,
		embeddings_dir=Path(args.embeddings_dir).resolve(),
	)

	result = ObservationsSearch(config).run()
	print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
	main()
