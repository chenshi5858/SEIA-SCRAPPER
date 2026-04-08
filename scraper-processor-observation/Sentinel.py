"""Sentinel: scrapes SEA changes and prepares local catalogs for downstream modules."""

from __future__ import annotations

import argparse
import json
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

PROJECT_SNAPSHOT_FILE = STATE_DIR / "projects_snapshot.json"
NEW_PROJECTS_FILE = STATE_DIR / "new_projects_last_run.json"
DOCUMENTS_CATALOG_FILE = STATE_DIR / "documents_catalog.json"

if str(ROOT_DIR) not in sys.path:
	sys.path.insert(0, str(ROOT_DIR))

import seia_scraper_s3 as legacy  # noqa: E402


@dataclass
class SentinelConfig:
	last_review_date: str
	out_excel: Path
	sector: str = "mineria"
	max_pages: int | None = None
	presentacion_max: str | None = None
	id_tipoexpediente: str | None = None
	incremental: bool = True
	headless: bool = True
	local_doc_dirs: tuple[str, ...] = (
		"temp_expediente_docs",
		"temp_ice_docs",
		"temp_html_docs",
	)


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


def _project_id_from_filename(filename: str) -> int | None:
	match = re.match(r"^(\d{6,})(?:[_-].*)?$", filename)
	if not match:
		return None
	try:
		return int(match.group(1))
	except Exception:
		return None


def _detect_document_role(filename: str, parent_dir: str) -> str:
	lowered = filename.lower()
	parent = parent_dir.lower()

	if "_obs_" in lowered:
		return "observation"
	if "_ice" in lowered or "ice" in parent:
		return "ice"
	if "_exp_" in lowered or "expediente" in parent:
		return "expediente"
	if "html" in parent:
		return "html"
	return "unknown"


class Sentinel:
	def __init__(self, config: SentinelConfig):
		self.config = config

	def run(self) -> dict[str, Any]:
		self._validate_date(self.config.last_review_date)
		if self.config.presentacion_max:
			self._validate_date(self.config.presentacion_max)

		STATE_DIR.mkdir(parents=True, exist_ok=True)
		active_filters = legacy.resolve_filters(
			self.config.sector,
			self.config.id_tipoexpediente,
		)

		legacy.scrape(
			headless=self.config.headless,
			out_xlsx=str(self.config.out_excel),
			max_pages=self.config.max_pages,
			presentacion_min=self.config.last_review_date,
			presentacion_max=self.config.presentacion_max,
			skip_analysis=True,
			incremental=self.config.incremental,
			filters=active_filters,
			project_sector=self.config.sector,
		)

		project_snapshot = self._build_project_snapshot()
		documents_catalog = self._build_documents_catalog()

		summary = {
			"generated_at": datetime.utcnow().isoformat() + "Z",
			"last_review_date": self.config.last_review_date,
			"project_count": len(project_snapshot.get("project_ids", [])),
			"new_project_count": len(project_snapshot.get("new_project_ids", [])),
			"document_count": len(documents_catalog.get("documents", [])),
			"excel_path": str(self.config.out_excel),
			"snapshot_file": str(PROJECT_SNAPSHOT_FILE),
			"new_projects_file": str(NEW_PROJECTS_FILE),
			"documents_catalog_file": str(DOCUMENTS_CATALOG_FILE),
		}
		return summary

	def _validate_date(self, date_str: str) -> None:
		try:
			datetime.strptime(date_str, "%d/%m/%Y")
		except ValueError as exc:
			raise ValueError(
				f"Fecha invalida '{date_str}'. Usa formato dd/mm/yyyy."
			) from exc

	def _build_project_snapshot(self) -> dict[str, Any]:
		if not self.config.out_excel.exists():
			raise FileNotFoundError(
				f"No se encontro el Excel esperado: {self.config.out_excel}"
			)

		df_projects = pd.read_excel(self.config.out_excel, sheet_name="Proyectos")
		id_col = _resolve_column(df_projects.columns.tolist(), "idexpediente")
		name_col = _resolve_column(df_projects.columns.tolist(), "nombredelproyecto")
		if id_col is None:
			raise ValueError("No se encontro columna ID Expediente en hoja Proyectos.")

		project_ids = sorted(
			{
				int(str(value).strip())
				for value in df_projects[id_col].dropna().tolist()
				if str(value).strip()
			}
		)

		previous_payload = _read_json(PROJECT_SNAPSHOT_FILE, {})
		previous_ids = {
			int(value)
			for value in previous_payload.get("project_ids", [])
			if str(value).strip()
		}
		current_ids = set(project_ids)
		new_project_ids = sorted(current_ids - previous_ids)

		details: list[dict[str, Any]] = []
		if name_col is not None:
			name_by_id: dict[int, str] = {}
			for _, row in df_projects[[id_col, name_col]].dropna(subset=[id_col]).iterrows():
				try:
					pid = int(str(row[id_col]).strip())
				except Exception:
					continue
				if pid in new_project_ids:
					name_by_id[pid] = str(row[name_col] or "").strip()
			details = [
				{"project_id": pid, "project_name": name_by_id.get(pid, "")}
				for pid in new_project_ids
			]

		snapshot_payload = {
			"generated_at": datetime.utcnow().isoformat() + "Z",
			"project_ids": project_ids,
			"new_project_ids": new_project_ids,
		}
		_write_json(PROJECT_SNAPSHOT_FILE, snapshot_payload)
		_write_json(
			NEW_PROJECTS_FILE,
			{
				"generated_at": snapshot_payload["generated_at"],
				"new_project_ids": new_project_ids,
				"details": details,
			},
		)
		return snapshot_payload

	def _build_documents_catalog(self) -> dict[str, Any]:
		metadata_by_filename = self._load_document_metadata_from_excel()
		existing_catalog = _read_json(DOCUMENTS_CATALOG_FILE, {})

		existing_docs = existing_catalog.get("documents", [])
		existing_id_by_path: dict[str, int] = {}
		max_existing_id = 0
		for item in existing_docs:
			rel_path = str(item.get("relative_path", "")).strip()
			try:
				doc_id = int(item.get("document_id"))
			except Exception:
				continue
			if rel_path:
				existing_id_by_path[rel_path] = doc_id
			max_existing_id = max(max_existing_id, doc_id)

		next_id = max_existing_id + 1
		catalog_rows: list[dict[str, Any]] = []

		for relative_dir in self.config.local_doc_dirs:
			folder = ROOT_DIR / relative_dir
			if not folder.exists():
				continue
			for file_path in sorted(folder.rglob("*")):
				if not file_path.is_file():
					continue
				if file_path.suffix.lower() not in {".pdf", ".html", ".htm"}:
					continue

				rel_path = file_path.relative_to(ROOT_DIR).as_posix()
				filename = file_path.name
				metadata = metadata_by_filename.get(filename, {})

				project_id = metadata.get("project_id")
				if project_id is None:
					project_id = _project_id_from_filename(filename)

				document_id = existing_id_by_path.get(rel_path)
				if document_id is None:
					document_id = next_id
					next_id += 1

				catalog_rows.append(
					{
						"document_id": document_id,
						"project_id": project_id,
						"document_role": metadata.get(
							"document_role",
							_detect_document_role(filename, relative_dir),
						),
						"filename": filename,
						"relative_path": rel_path,
						"absolute_path": str(file_path),
						"extension": file_path.suffix.lower(),
						"size_bytes": file_path.stat().st_size,
						"modified_at": datetime.utcfromtimestamp(
							file_path.stat().st_mtime
						).isoformat()
						+ "Z",
						"source_url": metadata.get("source_url", ""),
						"project_name": metadata.get("project_name", ""),
					}
				)

		catalog_rows.sort(
			key=lambda row: (
				int(row["project_id"]) if row.get("project_id") is not None else 0,
				int(row["document_id"]),
			)
		)

		catalog_payload = {
			"generated_at": datetime.utcnow().isoformat() + "Z",
			"root_dir": str(ROOT_DIR),
			"documents": catalog_rows,
		}
		_write_json(DOCUMENTS_CATALOG_FILE, catalog_payload)
		return catalog_payload

	def _load_document_metadata_from_excel(self) -> dict[str, dict[str, Any]]:
		if not self.config.out_excel.exists():
			return {}

		metadata_by_filename: dict[str, dict[str, Any]] = {}
		excel = pd.ExcelFile(self.config.out_excel)

		if "Observaciones" in excel.sheet_names:
			df = pd.read_excel(self.config.out_excel, sheet_name="Observaciones")
			cols = df.columns.tolist()
			id_col = _resolve_column(cols, "idexpediente")
			url_download_col = _resolve_column(cols, "urldocumentodescarga")
			url_original_col = _resolve_column(cols, "urldocumentooriginal")
			project_name_col = _resolve_column(cols, "nombredelproyecto")

			if id_col and (url_download_col or url_original_col):
				for _, row in df.iterrows():
					source_url = ""
					if url_download_col:
						source_url = str(row.get(url_download_col) or "").strip()
					if not source_url and url_original_col:
						source_url = str(row.get(url_original_col) or "").strip()
					basename = _basename_from_url(source_url)
					if not basename:
						continue
					try:
						project_id = int(str(row.get(id_col)).strip())
					except Exception:
						project_id = None
					metadata_by_filename[basename] = {
						"project_id": project_id,
						"document_role": "observation",
						"source_url": source_url,
						"project_name": str(row.get(project_name_col) or "").strip()
						if project_name_col
						else "",
					}

		if "Proyectos" in excel.sheet_names:
			df = pd.read_excel(self.config.out_excel, sheet_name="Proyectos")
			cols = df.columns.tolist()
			id_col = _resolve_column(cols, "idexpediente")
			ice_url_col = _resolve_column(cols, "urlicelocal")
			project_name_col = _resolve_column(cols, "nombredelproyecto")

			if id_col and ice_url_col:
				for _, row in df.iterrows():
					source_url = str(row.get(ice_url_col) or "").strip()
					basename = _basename_from_url(source_url)
					if not basename:
						continue
					try:
						project_id = int(str(row.get(id_col)).strip())
					except Exception:
						project_id = None
					metadata_by_filename[basename] = {
						"project_id": project_id,
						"document_role": "ice",
						"source_url": source_url,
						"project_name": str(row.get(project_name_col) or "").strip()
						if project_name_col
						else "",
					}

		if "Archivos Expediente" in excel.sheet_names:
			df = pd.read_excel(self.config.out_excel, sheet_name="Archivos Expediente")
			cols = df.columns.tolist()
			id_col = _resolve_column(cols, "idexpediente")
			url_download_col = _resolve_column(cols, "urldocumentodescarga")
			project_name_col = _resolve_column(cols, "nombredelproyecto")

			if id_col and url_download_col:
				for _, row in df.iterrows():
					source_url = str(row.get(url_download_col) or "").strip()
					basename = _basename_from_url(source_url)
					if not basename:
						continue
					try:
						project_id = int(str(row.get(id_col)).strip())
					except Exception:
						project_id = None
					metadata_by_filename[basename] = {
						"project_id": project_id,
						"document_role": "expediente",
						"source_url": source_url,
						"project_name": str(row.get(project_name_col) or "").strip()
						if project_name_col
						else "",
					}

		return metadata_by_filename


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		description=(
			"Sentinel revisa cambios en SEA, baja informacion nueva y genera "
			"catalogos de proyectos/documentos para procesamiento posterior."
		)
	)
	parser.add_argument(
		"--last-review-date",
		required=True,
		help="Fecha de ultima revision en formato dd/mm/yyyy.",
	)
	parser.add_argument(
		"--sector",
		choices=["mineria", "energia"],
		default="mineria",
		help="Sector de busqueda SEA.",
	)
	parser.add_argument(
		"--out-excel",
		default=str(ROOT_DIR / "seia_observaciones.xlsx"),
		help="Ruta de salida del Excel consolidado.",
	)
	parser.add_argument(
		"--max-pages",
		type=int,
		default=None,
		help="Limite de paginas para pruebas.",
	)
	parser.add_argument(
		"--presentacion-max",
		default=None,
		help="Fecha maxima de presentacion dd/mm/yyyy (opcional).",
	)
	parser.add_argument(
		"--id-tipoexpediente",
		default=None,
		help="Override manual del filtro id_tipoexpediente.",
	)
	parser.add_argument(
		"--no-incremental",
		action="store_true",
		help="Desactiva modo incremental y rehace el Excel desde cero.",
	)
	parser.add_argument(
		"--show-browser",
		action="store_true",
		help="Muestra navegador (headless desactivado).",
	)
	return parser


def main() -> None:
	args = build_parser().parse_args()
	config = SentinelConfig(
		last_review_date=args.last_review_date,
		out_excel=Path(args.out_excel).resolve(),
		sector=args.sector,
		max_pages=args.max_pages,
		presentacion_max=args.presentacion_max,
		id_tipoexpediente=args.id_tipoexpediente,
		incremental=not args.no_incremental,
		headless=not args.show_browser,
	)

	summary = Sentinel(config).run()
	print("\nSentinel finalizado")
	print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
	main()
