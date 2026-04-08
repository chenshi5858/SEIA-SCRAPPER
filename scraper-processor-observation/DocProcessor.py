"""DocProcessor: extract text, chunk documents and persist embeddings locally."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
MODULE_DIR = Path(__file__).resolve().parent
STATE_DIR = MODULE_DIR / "state"

DOCUMENTS_CATALOG_FILE = STATE_DIR / "documents_catalog.json"
PROCESSED_DIR = STATE_DIR / "processed_documents"
EMBEDDINGS_DIR = STATE_DIR / "embeddings"

if str(ROOT_DIR) not in sys.path:
	sys.path.insert(0, str(ROOT_DIR))

import seia_scraper_s3 as legacy  # noqa: E402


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


def _chunk_text(text: str, max_chars: int, overlap: int) -> list[dict[str, Any]]:
	normalized = legacy.clean_extracted_text(text)
	if not normalized:
		return []

	chunks: list[dict[str, Any]] = []
	start = 0
	text_len = len(normalized)
	while start < text_len:
		end = min(start + max_chars, text_len)
		if end < text_len:
			split_at = normalized.rfind(" ", start, end)
			if split_at > start + int(max_chars * 0.6):
				end = split_at

		chunk_text = normalized[start:end].strip()
		if chunk_text:
			chunks.append(
				{
					"chunk_index": len(chunks),
					"text": chunk_text,
					"start_char": start,
					"end_char": end,
					"source_hash": hashlib.sha256(chunk_text.encode("utf-8")).hexdigest(),
				}
			)

		if end >= text_len:
			break
		start = max(0, end - overlap)

	return chunks


class OpenAIChunkEmbedder:
	def __init__(self, api_key: str, model: str):
		try:
			from openai import OpenAI
		except Exception as exc:
			raise RuntimeError(
				"No se pudo importar openai. Instala el paquete openai>=1.0.0."
			) from exc

		self.model = model
		self.client = OpenAI(api_key=api_key)

	def embed_many(self, texts: list[str], batch_size: int) -> list[list[float]]:
		vectors: list[list[float]] = []
		for idx in range(0, len(texts), batch_size):
			batch = texts[idx : idx + batch_size]
			response = self.client.embeddings.create(
				model=self.model,
				input=batch,
				encoding_format="float",
			)
			ordered = sorted(response.data, key=lambda item: item.index)
			vectors.extend(item.embedding for item in ordered)
		return vectors


class LocalEmbeddingStore:
	def __init__(self, base_dir: Path):
		self.base_dir = base_dir
		self.base_dir.mkdir(parents=True, exist_ok=True)
		self.index_path = self.base_dir / "index.json"

	def _doc_path(self, document_id: int) -> Path:
		return self.base_dir / f"document_{document_id}.json"

	def load_document(self, document_id: int) -> dict[str, Any]:
		return _read_json(self._doc_path(document_id), {})

	def save_document(self, document_id: int, payload: dict[str, Any]) -> Path:
		path = self._doc_path(document_id)
		_write_json(path, payload)
		self._upsert_index(payload)
		return path

	def _upsert_index(self, payload: dict[str, Any]) -> None:
		index_payload = _read_json(self.index_path, {"documents": []})
		documents = index_payload.get("documents", [])

		summary = {
			"document_id": payload.get("document_id"),
			"project_id": payload.get("project_id"),
			"source_path": payload.get("source_path", ""),
			"embedding_model": payload.get("embedding_model", ""),
			"chunks_count": len(payload.get("chunks", [])),
			"updated_at": payload.get("generated_at", datetime.utcnow().isoformat() + "Z"),
		}

		doc_id = int(summary["document_id"])
		updated = False
		for idx, item in enumerate(documents):
			try:
				if int(item.get("document_id")) == doc_id:
					documents[idx] = summary
					updated = True
					break
			except Exception:
				continue
		if not updated:
			documents.append(summary)

		documents.sort(key=lambda item: int(item.get("document_id", 0)))
		index_payload["documents"] = documents
		_write_json(self.index_path, index_payload)


@dataclass
class DocProcessorConfig:
	document_id: int
	catalog_path: Path
	openai_api_key: str
	embedding_model: str = "text-embedding-3-small"
	chunk_size: int = 1200
	chunk_overlap: int = 150
	batch_size: int = 32
	chunk_strategy: str = "char-window-overlap"
	embeddings_dir: Path = EMBEDDINGS_DIR
	force_reembed: bool = False


class DocProcessor:
	def __init__(self, config: DocProcessorConfig):
		self.config = config

	def run(self) -> dict[str, Any]:
		catalog_payload = _read_json(self.config.catalog_path, {})
		documents = catalog_payload.get("documents", [])
		selected = self._find_document(documents, self.config.document_id)
		if selected is None:
			raise ValueError(
				f"No se encontro document_id={self.config.document_id} en {self.config.catalog_path}"
			)

		source_path = Path(selected["absolute_path"])
		if not source_path.exists():
			raise FileNotFoundError(f"No existe el archivo del documento: {source_path}")

		text = legacy.extract_observation_text(str(source_path))
		if not text.strip():
			raise ValueError(f"No se pudo extraer texto util desde {source_path}")

		chunks = _chunk_text(
			text,
			max_chars=self.config.chunk_size,
			overlap=self.config.chunk_overlap,
		)
		if not chunks:
			raise ValueError("El documento no genero chunks validos.")

		store = LocalEmbeddingStore(self.config.embeddings_dir)
		existing_payload = store.load_document(self.config.document_id)
		existing_hashes, existing_vectors = self._existing_chunk_cache(existing_payload)

		pending_chunks: list[dict[str, Any]] = []
		chunks_with_vectors: list[dict[str, Any]] = []
		reused_count = 0

		for chunk in chunks:
			chunk_index = int(chunk["chunk_index"])
			hash_match = existing_hashes.get(chunk_index) == chunk["source_hash"]
			vector = existing_vectors.get(chunk_index)

			if (
				not self.config.force_reembed
				and hash_match
				and vector is not None
			):
				reused_count += 1
				chunks_with_vectors.append(
					{
						**chunk,
						"embedding": vector,
					}
				)
			else:
				pending_chunks.append(chunk)

		if pending_chunks:
			embedder = OpenAIChunkEmbedder(
				api_key=self.config.openai_api_key,
				model=self.config.embedding_model,
			)
			new_vectors = embedder.embed_many(
				[chunk["text"] for chunk in pending_chunks],
				batch_size=self.config.batch_size,
			)
			for chunk, vector in zip(pending_chunks, new_vectors):
				chunks_with_vectors.append(
					{
						**chunk,
						"embedding": vector,
					}
				)

		chunks_with_vectors.sort(key=lambda item: int(item["chunk_index"]))

		embedding_payload = {
			"generated_at": datetime.utcnow().isoformat() + "Z",
			"document_id": self.config.document_id,
			"project_id": selected.get("project_id"),
			"source_path": selected.get("relative_path", str(source_path)),
			"absolute_source_path": str(source_path),
			"embedding_model": self.config.embedding_model,
			"chunk_strategy": self.config.chunk_strategy,
			"chunk_size": self.config.chunk_size,
			"chunk_overlap": self.config.chunk_overlap,
			"chunks": chunks_with_vectors,
		}
		embedding_path = store.save_document(self.config.document_id, embedding_payload)

		report = {
			"generated_at": datetime.utcnow().isoformat() + "Z",
			"document_id": self.config.document_id,
			"project_id": selected.get("project_id"),
			"source_path": str(source_path),
			"chunks_total": len(chunks),
			"chunks_embedded_new": len(pending_chunks),
			"chunks_reused": reused_count,
			"embedding_model": self.config.embedding_model,
			"embeddings_file": str(embedding_path),
		}
		report_path = PROCESSED_DIR / f"document_{self.config.document_id}.json"
		_write_json(report_path, report)
		report["report_path"] = str(report_path)
		return report

	def _find_document(
		self,
		documents: list[dict[str, Any]],
		document_id: int,
	) -> dict[str, Any] | None:
		for document in documents:
			try:
				if int(document.get("document_id")) == int(document_id):
					return document
			except Exception:
				continue
		return None

	def _existing_chunk_cache(
		self,
		existing_payload: dict[str, Any],
	) -> tuple[dict[int, str], dict[int, list[float]]]:
		existing_hashes: dict[int, str] = {}
		existing_vectors: dict[int, list[float]] = {}

		if existing_payload.get("embedding_model") != self.config.embedding_model:
			return existing_hashes, existing_vectors

		for chunk in existing_payload.get("chunks", []):
			try:
				chunk_index = int(chunk.get("chunk_index"))
			except Exception:
				continue
			source_hash = str(chunk.get("source_hash", ""))
			embedding = chunk.get("embedding")
			if source_hash:
				existing_hashes[chunk_index] = source_hash
			if isinstance(embedding, list):
				existing_vectors[chunk_index] = embedding

		return existing_hashes, existing_vectors


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		description=(
			"DocProcessor procesa un documento por document_id, extrae texto, "
			"genera chunks y embeddings (OpenAI) y los guarda localmente para API backend."
		)
	)
	parser.add_argument("--document-id", type=int, required=True)
	parser.add_argument(
		"--catalog-path",
		default=str(DOCUMENTS_CATALOG_FILE),
		help="Ruta al catalogo generado por Sentinel.",
	)
	parser.add_argument(
		"--openai-api-key",
		default=os.getenv("OPENAI_API_KEY", ""),
		help="API key de OpenAI.",
	)
	parser.add_argument(
		"--embedding-model",
		default="text-embedding-3-small",
		help="Modelo de embeddings OpenAI.",
	)
	parser.add_argument("--chunk-size", type=int, default=1200)
	parser.add_argument("--chunk-overlap", type=int, default=150)
	parser.add_argument("--batch-size", type=int, default=32)
	parser.add_argument(
		"--embeddings-dir",
		default=str(EMBEDDINGS_DIR),
		help="Directorio local donde se guardan embeddings por documento.",
	)
	parser.add_argument(
		"--force-reembed",
		action="store_true",
		help="Ignora cache local y vuelve a generar embeddings para todos los chunks.",
	)
	return parser


def main() -> None:
	args = build_parser().parse_args()

	if not args.openai_api_key:
		raise ValueError("Debes definir --openai-api-key o variable OPENAI_API_KEY.")

	config = DocProcessorConfig(
		document_id=args.document_id,
		catalog_path=Path(args.catalog_path).resolve(),
		openai_api_key=args.openai_api_key,
		embedding_model=args.embedding_model,
		chunk_size=args.chunk_size,
		chunk_overlap=args.chunk_overlap,
		batch_size=args.batch_size,
		embeddings_dir=Path(args.embeddings_dir).resolve(),
		force_reembed=bool(args.force_reembed),
	)

	result = DocProcessor(config).run()
	print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
	main()
