import argparse
import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import numpy as np
import pandas as pd
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from sentence_transformers import SentenceTransformer
from tqdm import tqdm

try:
    import fitz  # PyMuPDF
except Exception:
    fitz = None

try:
    import pytesseract
except Exception:
    pytesseract = None

try:
    from PIL import Image
except Exception:
    Image = None


BASE = "https://seia.sea.gob.cl"
AJAX_SEARCH = urljoin(BASE, "/busqueda/buscarProyectoResumenAction.php")

SOURCE_TABLE_PROYECTOS = "Proyectos"
SOURCE_TABLE_OBSERVACIONES = "Observaciones"
SOURCE_TABLE_EXPEDIENTE = "Archivos Expediente de Evaluación de Impacto Ambiental"

FILTERS = {
    "selectRegion": "1,2,3",
    "tipoPresentacion": "Ambos",
    "projectStatus": "507,4,1000,8,30,5,60,40",
    "id_tipoexpediente": "139,700,701,140,702,141-706,703,142,143-704,705",
}


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def extract_expediente_id_from_url(url: str) -> str:
    if not url:
        return ""
    match = re.search(r"id_expediente=(\d+)", url)
    return match.group(1) if match else ""


def safe_filename(text: str, max_length: int = 150) -> str:
    value = re.sub(r"[\\/:*?\"<>|]", "_", text or "")
    value = value.strip("._ ")
    if not value:
        value = "documento"
    return value[:max_length]


def detect_extension(url: str, content_type: str) -> str:
    ct = (content_type or "").lower()
    u = (url or "").lower()
    if "application/pdf" in ct or ".pdf" in u:
        return ".pdf"
    return ".html"


def hash_id(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()


def get_eval_url(project_html: str) -> Optional[str]:
    soup = BeautifulSoup(project_html, "lxml")
    a_eval = soup.find("a", string=lambda s: s and "Expediente de Evaluación" in s)
    if a_eval and a_eval.get("href"):
        return urljoin(BASE, a_eval["href"])

    a_eval_2 = soup.find("a", href=lambda h: h and "expedientesEvaluacion" in h)
    if a_eval_2 and a_eval_2.get("href"):
        return urljoin(BASE, a_eval_2["href"])

    return None


def discover_projects(
    session: requests.Session,
    max_pages: Optional[int],
    presentacion_min: Optional[str],
    presentacion_max: Optional[str],
) -> List[Dict[str, Any]]:
    all_projects: List[Dict[str, Any]] = []
    page = 1
    per_page = 50

    while True:
        payload = {
            "nombre": "",
            "titular": "",
            "folio": "",
            "selectRegion": FILTERS["selectRegion"],
            "selectComuna": "",
            "tipoPresentacion": FILTERS["tipoPresentacion"],
            "projectStatus": FILTERS["projectStatus"],
            "PresentacionMin": presentacion_min or "",
            "PresentacionMax": presentacion_max or "",
            "CalificaMin": "",
            "CalificaMax": "",
            "sectores_economicos": "",
            "razoningreso": "",
            "id_tipoexpediente": FILTERS["id_tipoexpediente"],
            "offset": page,
            "limit": per_page,
        }

        try:
            response = session.post(AJAX_SEARCH, data=payload, timeout=30)
            response.raise_for_status()
            data = response.json().get("data", [])
        except Exception:
            break

        if not data:
            break

        for row in data:
            url = row.get("EXPEDIENTE_URL_PPAL") or row.get("EXPEDIENTE_URL_FICHA") or row.get("EXPEDIENTE_URL")
            if not url and row.get("ID_EXPEDIENTE"):
                url = urljoin(BASE, f"/expediente/expediente.php?id_expediente={row.get('ID_EXPEDIENTE')}")
            if url:
                all_projects.append({"url": url, "meta": row})

        if len(data) < per_page:
            break

        page += 1
        if max_pages is not None and page > max_pages:
            break

    seen = set()
    unique = []
    for item in all_projects:
        if item["url"] not in seen:
            seen.add(item["url"])
            unique.append(item)
    return unique


def extract_documents_from_evaluacion_html(html: str, base: str = BASE) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    result: List[Dict[str, str]] = []

    table = soup.find("table", id="detallelistado")
    if not table:
        return result

    for tr in table.select("tbody tr"):
        cols = tr.find_all("td")
        if len(cols) < 4:
            continue
        doc_text = cols[1].get_text(strip=True)
        if "observacion" in doc_text.lower() or "observación" in doc_text.lower():
            doc_link = cols[1].find("a")
            doc_href = urljoin(base, doc_link["href"]) if doc_link and doc_link.get("href") else ""
            fecha = cols[3].get_text(strip=True) if len(cols) > 3 else ""
            remitente = cols[4].get_text(strip=True) if len(cols) > 4 else ""
            result.append(
                {
                    "Documento": doc_text,
                    "DocURL": doc_href,
                    "Remitido Por": remitente,
                    "Destinado A": "",
                    "Fecha": fecha,
                }
            )
    return result


def extract_documents_from_pac_html(html: str, base: str = BASE) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    result: List[Dict[str, str]] = []

    tables = soup.find_all("table")
    target = None

    for table in tables:
        cls = " ".join(table.get("class") or [])
        if "tabla-dinamica_pac" in cls or "tbldocumentos" in cls or "tabla-dinamica" in cls:
            headers = [th.get_text(strip=True).lower() for th in table.select("thead th")]
            if any("documento" in h for h in headers) and any("remitido" in h for h in headers):
                target = table
                break

    if not target:
        for table in tables:
            headers = [th.get_text(strip=True).lower() for th in table.select("thead th")]
            if headers and any("documento" in h for h in headers) and any("remitido" in h for h in headers):
                target = table
                break

    if not target:
        return result

    headers = [th.get_text(strip=True).lower() for th in target.select("thead th")]
    idx_doc = next((i for i, h in enumerate(headers) if "documento" in h), None)
    idx_rem = next((i for i, h in enumerate(headers) if "remitido" in h), None)
    idx_dest = next((i for i, h in enumerate(headers) if "destinado" in h), None)
    idx_fecha = next((i for i, h in enumerate(headers) if "fecha" in h), None)

    for tr in target.select("tbody tr"):
        cols = tr.find_all("td")
        if idx_doc is None or idx_doc >= len(cols):
            continue
        doc_text = cols[idx_doc].get_text(strip=True)
        if "observacion" in doc_text.lower() or "observación" in doc_text.lower():
            doc_link = cols[idx_doc].find("a")
            doc_href = urljoin(base, doc_link["href"]) if doc_link and doc_link.get("href") else ""
            remitido = cols[idx_rem].get_text(strip=True) if idx_rem is not None and idx_rem < len(cols) else ""
            destinado = cols[idx_dest].get_text(strip=True) if idx_dest is not None and idx_dest < len(cols) else ""
            fecha = cols[idx_fecha].get_text(strip=True) if idx_fecha is not None and idx_fecha < len(cols) else ""
            result.append(
                {
                    "Documento": doc_text,
                    "DocURL": doc_href,
                    "Remitido Por": remitido,
                    "Destinado A": destinado,
                    "Fecha": fecha,
                }
            )
    return result


def extract_ice_url_from_eval_html(
    html: str,
    base: str = BASE,
    session: Optional[requests.Session] = None,
    expediente_id: Optional[str] = None,
) -> Tuple[bool, str]:
    if not html and not expediente_id:
        return False, ""

    def search_ice_in_html(html_content: str) -> Tuple[bool, str]:
        soup = BeautifulSoup(html_content, "lxml")

        for link in soup.find_all("a", href=True):
            text = link.get_text(strip=True)
            text_lower = text.lower()
            if (
                "informe consolidado de la evaluación de impacto ambiental (ice)" in text_lower
                or "informe consolidado de la evaluacion de impacto ambiental (ice)" in text_lower
            ):
                return True, urljoin(base, link["href"])

        for table in soup.find_all("table"):
            for tr in table.select("tbody tr"):
                cols = tr.find_all("td")
                if len(cols) < 2:
                    continue
                for col in cols:
                    text_lower = col.get_text(strip=True).lower()
                    if (
                        "informe consolidado de la evaluación de impacto ambiental (ice)" in text_lower
                        or "informe consolidado de la evaluacion de impacto ambiental (ice)" in text_lower
                    ):
                        link = col.find("a")
                        if link and link.get("href"):
                            return True, urljoin(base, link["href"])
                        return True, ""

        return False, ""

    if expediente_id and session:
        ajax_endpoints = [
            f"{base}/expediente/xhr_expediente2.php?id_expediente={expediente_id}",
            f"{base}/expediente/xhr_documentos.php?id_expediente={expediente_id}",
            f"{base}/expediente/xhr_expediente.php?id_expediente={expediente_id}",
        ]
        for ajax_url in ajax_endpoints:
            try:
                r_ajax = session.get(ajax_url, timeout=30)
                r_ajax.raise_for_status()
                found, url = search_ice_in_html(r_ajax.text)
                if found:
                    return found, url
            except Exception:
                continue

    if html:
        found, url = search_ice_in_html(html)
        if found:
            return found, url

    return False, ""


def get_expediente_documents(expediente_id: str, session: requests.Session) -> List[Dict[str, str]]:
    result: List[Dict[str, str]] = []
    if not expediente_id:
        return result

    endpoints = [
        ("xhr_documentos.php", f"{BASE}/expediente/xhr_documentos.php?id_expediente={expediente_id}"),
        ("xhr_expediente2.php", f"{BASE}/expediente/xhr_expediente2.php?id_expediente={expediente_id}"),
        ("xhr_expediente.php", f"{BASE}/expediente/xhr_expediente.php?id_expediente={expediente_id}"),
        ("expedientesEvaluacion.php", f"{BASE}/expediente/expedientesEvaluacion.php?modo=ficha&id_expediente={expediente_id}"),
    ]

    table = None
    soup = None

    for _, url in endpoints:
        try:
            resp = session.get(url, timeout=30)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "lxml")

            table = soup.find("table", id="tbldocumentos")
            if not table:
                table = soup.find("table", id="busqueda_expediente")
            if not table:
                table = soup.find("table", class_="tabla-dinamica")
            if not table:
                for candidate in soup.find_all("table"):
                    headers = [th.get_text(strip=True).lower() for th in candidate.select("thead th")]
                    if headers and any("folio" in h for h in headers) and any("documento" in h for h in headers):
                        table = candidate
                        break

            if table:
                break
            time.sleep(0.1)
        except Exception:
            continue

    if not table or not soup:
        return result

    headers = [th.get_text(strip=True) for th in table.select("thead th")]
    idx_numero = next((i for i, h in enumerate(headers) if "N°" in h or "Nº" in h), None)
    idx_folio = next((i for i, h in enumerate(headers) if "folio" in h.lower()), None)
    idx_remitido = next((i for i, h in enumerate(headers) if "remitido" in h.lower()), None)
    idx_destinatario = next((i for i, h in enumerate(headers) if "destinatario" in h.lower() or "destinado" in h.lower()), None)
    idx_fecha = next((i for i, h in enumerate(headers) if "fecha" in h.lower()), None)
    idx_documento = next((i for i, h in enumerate(headers) if "documento" in h.lower()), None)

    for tr in table.select("tbody tr"):
        cols = tr.find_all("td")
        if len(cols) < 3:
            continue

        numero = cols[idx_numero].get_text(strip=True) if idx_numero is not None and idx_numero < len(cols) else ""
        folio = cols[idx_folio].get_text(strip=True) if idx_folio is not None and idx_folio < len(cols) else ""
        remitido = cols[idx_remitido].get_text(strip=True) if idx_remitido is not None and idx_remitido < len(cols) else ""
        destinatario = cols[idx_destinatario].get_text(strip=True) if idx_destinatario is not None and idx_destinatario < len(cols) else ""
        fecha = cols[idx_fecha].get_text(strip=True) if idx_fecha is not None and idx_fecha < len(cols) else ""

        doc_url = ""
        if idx_documento is not None and idx_documento < len(cols):
            doc_link = cols[idx_documento].find("a", href=True)
            if doc_link:
                doc_url = urljoin(BASE + "/", doc_link["href"])

        if doc_url:
            result.append(
                {
                    "N°": numero,
                    "Folio": folio,
                    "Remitido por": remitido,
                    "Destinatario": destinatario,
                    "Fecha": fecha,
                    "URL Documento": doc_url,
                }
            )

    return result


def detect_pac_url(eval_soup: BeautifulSoup) -> Tuple[bool, str]:
    has_pac = False

    try:
        if eval_soup.find("button", id="btn_actividades_de_pac_"):
            has_pac = True
        elif eval_soup.find("button", id="btn_actividades_de_pac"):
            has_pac = True
        elif eval_soup.find("button", attrs={"onclick": lambda v: v and "xhr_documentos_pac" in v}):
            has_pac = True
    except Exception:
        has_pac = False

    pac_url = ""
    for tag in eval_soup.find_all(attrs={"onclick": True}):
        onclick_value = tag.get("onclick") or ""
        match = re.search(r"(/expediente/xhr_documentos_pac\.php\?[^'\")]+)", onclick_value)
        if match:
            pac_url = urljoin(BASE, match.group(1).replace("&amp;", "&"))
            break

    if not pac_url:
        a_pac = eval_soup.find("a", href=lambda h: h and "xhr_documentos_pac.php" in h)
        if a_pac and a_pac.get("href"):
            pac_url = urljoin(BASE, a_pac["href"])

    return has_pac, pac_url


def download_document(url: str, target_without_ext: str, session: requests.Session) -> Tuple[bool, str, str]:
    try:
        response = session.get(url, timeout=40)
        response.raise_for_status()
        ext = detect_extension(url, response.headers.get("Content-Type", ""))
        save_path = target_without_ext + ext
        with open(save_path, "wb") as f:
            f.write(response.content)
        return True, save_path, ext
    except Exception as exc:
        return False, str(exc), ""


def extract_text_from_html(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            soup = BeautifulSoup(f.read(), "lxml")
        for node in soup(["script", "style", "noscript"]):
            node.decompose()
        return normalize_whitespace(soup.get_text(" "))
    except Exception:
        return ""


def extract_text_from_pdf_native(path: str) -> str:
    parts = []
    try:
        reader = PdfReader(path)
        for page in reader.pages:
            try:
                txt = page.extract_text() or ""
                if txt.strip():
                    parts.append(txt)
            except Exception:
                continue
    except Exception:
        return ""
    return normalize_whitespace("\n".join(parts))


def extract_text_from_pdf_ocr(path: str, ocr_lang: str) -> str:
    if fitz is None or pytesseract is None or Image is None:
        return ""

    parts = []
    try:
        with fitz.open(path) as doc:
            for page in doc:
                pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                txt = pytesseract.image_to_string(img, lang=ocr_lang)
                if txt.strip():
                    parts.append(txt)
    except Exception:
        return ""

    return normalize_whitespace("\n".join(parts))


def extract_text_from_file(path: str, extension: str, ocr_lang: str, min_native_chars: int) -> Tuple[str, str]:
    ext = (extension or "").lower()
    if ext == ".html":
        return extract_text_from_html(path), "html"

    native = extract_text_from_pdf_native(path)
    if len(native) >= min_native_chars:
        return native, "pdf-native"

    ocr_text = extract_text_from_pdf_ocr(path, ocr_lang=ocr_lang)
    if len(ocr_text) > len(native):
        return ocr_text, "pdf-ocr"

    return native, "pdf-native-lowtext"


def build_chunks(text: str, chunk_size: int, chunk_overlap: int) -> List[str]:
    clean = normalize_whitespace(text)
    if not clean:
        return []

    segments = re.split(r"(?<=[\.!?])\s+", clean)
    chunks: List[str] = []
    current = ""

    for seg in segments:
        if not seg:
            continue

        candidate = (current + " " + seg).strip() if current else seg
        if len(candidate) <= chunk_size:
            current = candidate
            continue

        if current:
            chunks.append(current)
        current = seg

        while len(current) > chunk_size:
            chunks.append(current[:chunk_size])
            current = current[chunk_size - chunk_overlap :]

    if current:
        chunks.append(current)

    return [c for c in chunks if len(c.strip()) >= 80]


def create_embeddings(texts: List[str], model_name: str, batch_size: int) -> np.ndarray:
    model = SentenceTransformer(model_name)
    embeddings = model.encode(
        [f"passage: {t}" for t in texts],
        batch_size=batch_size,
        show_progress_bar=True,
        normalize_embeddings=True,
        convert_to_numpy=True,
    )
    return embeddings.astype(np.float32)


def project_base_metadata(meta: Dict[str, Any], proj_url: str, expediente_id: str) -> Dict[str, str]:
    fecha_presentacion = str(meta.get("FECHA_PRESENTACION_FORMAT") or meta.get("FECHA_PRESENTACION") or "")
    anio = fecha_presentacion.split("/")[-1] if fecha_presentacion else ""
    return {
        "ID Expediente": expediente_id,
        "URL Proyecto (Participación ciudadana)": proj_url,
        "Nombre del Proyecto": meta.get("EXPEDIENTE_NOMBRE", ""),
        "Tipo de Presentación": meta.get("WORKFLOW_DESCRIPCION") or meta.get("WORKFLOW", ""),
        "Región": meta.get("REGION_NOMBRE", ""),
        "Comuna": meta.get("COMUNA_NOMBRE", ""),
        "Tipo de Proyecto": meta.get("TIPO_PROYECTO", ""),
        "Razón de Ingreso": meta.get("RAZON_INGRESO", ""),
        "Titular": meta.get("TITULAR", ""),
        "Inversión (MMU$)": meta.get("INVERSION_MM_FORMAT") or meta.get("INVERSION_MM", ""),
        "Fecha Presentación Fecha de Ingreso": fecha_presentacion,
        "Año Presentación": anio,
        "Días Legales Transcurridos": str(meta.get("DIAS_LEGALES", "")),
        "Estado del Proyecto": meta.get("ESTADO_PROYECTO") or meta.get("ESTADO", ""),
    }


def load_existing_csv(path: str) -> pd.DataFrame:
    if os.path.exists(path):
        try:
            return pd.read_csv(path)
        except Exception:
            return pd.DataFrame()
    return pd.DataFrame()


def dedupe_dataframe(df: pd.DataFrame, subset: List[str]) -> pd.DataFrame:
    if df.empty:
        return df
    valid_subset = [c for c in subset if c in df.columns]
    if not valid_subset:
        return df
    return df.drop_duplicates(subset=valid_subset, keep="last").reset_index(drop=True)


def document_key(source_table: str, document_type: str, expediente_id: str, document_url: str) -> str:
    return f"{source_table}|{document_type}|{expediente_id}|{document_url}"


def vectorize_seia(
    out_dir: str,
    max_pages: Optional[int],
    presentacion_min: Optional[str],
    presentacion_max: Optional[str],
    model_name: str,
    chunk_size: int,
    chunk_overlap: int,
    ocr_lang: str,
    min_native_chars: int,
    batch_size: int,
    only_pdf: bool,
    incremental: bool,
) -> None:
    if not incremental and os.path.exists(out_dir):
        shutil.rmtree(out_dir, ignore_errors=True)

    os.makedirs(out_dir, exist_ok=True)
    raw_dir = os.path.join(out_dir, "raw_documents")
    os.makedirs(raw_dir, exist_ok=True)

    existing_proyectos_path = os.path.join(out_dir, "tabla_proyectos.csv")
    existing_observaciones_path = os.path.join(out_dir, "tabla_observaciones.csv")
    existing_expediente_path = os.path.join(out_dir, "tabla_archivos_expediente.csv")
    existing_vector_docs_path = os.path.join(out_dir, "documentos_vectorizados.csv")
    existing_chunks_path = os.path.join(out_dir, "chunks.jsonl")
    existing_embeddings_path = os.path.join(out_dir, "embeddings.npy")

    existing_df_proyectos = load_existing_csv(existing_proyectos_path) if incremental else pd.DataFrame()
    existing_df_observaciones = load_existing_csv(existing_observaciones_path) if incremental else pd.DataFrame()
    existing_df_expediente = load_existing_csv(existing_expediente_path) if incremental else pd.DataFrame()
    existing_df_vector_docs = load_existing_csv(existing_vector_docs_path) if incremental else pd.DataFrame()

    existing_doc_keys = set()
    if incremental and not existing_df_vector_docs.empty:
        required_cols = {"source_table", "document_type", "ID Expediente", "URL Documento"}
        if required_cols.issubset(set(existing_df_vector_docs.columns)):
            for _, row in existing_df_vector_docs.iterrows():
                existing_doc_keys.add(
                    document_key(
                        str(row.get("source_table", "")),
                        str(row.get("document_type", "")),
                        str(row.get("ID Expediente", "")),
                        str(row.get("URL Documento", "")),
                    )
                )

    existing_chunk_rows: List[Dict[str, Any]] = []
    if incremental and os.path.exists(existing_chunks_path):
        try:
            with open(existing_chunks_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        existing_chunk_rows.append(json.loads(line))
        except Exception:
            existing_chunk_rows = []

    existing_embeddings = None
    if incremental and os.path.exists(existing_embeddings_path):
        try:
            existing_embeddings = np.load(existing_embeddings_path)
        except Exception:
            existing_embeddings = None

    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; SEIA-vectorizer/1.0)"})

    print("Descubriendo proyectos en SEIA...")
    projects = discover_projects(session, max_pages, presentacion_min, presentacion_max)
    print(f"Proyectos únicos encontrados: {len(projects)}")

    rows_proyectos: List[Dict[str, Any]] = []
    rows_observaciones: List[Dict[str, Any]] = []
    rows_expediente: List[Dict[str, Any]] = []
    documents_to_vectorize: List[Dict[str, Any]] = []

    for project_item in tqdm(projects, desc="Extrayendo catálogo documental"):
        proj_url = project_item["url"]
        meta = project_item.get("meta", {})
        expediente_id = extract_expediente_id_from_url(proj_url)

        try:
            project_response = session.get(proj_url, timeout=30)
            project_response.raise_for_status()
        except Exception:
            continue

        eval_url = get_eval_url(project_response.text)
        base_meta = project_base_metadata(meta, proj_url, expediente_id)

        if not eval_url or not expediente_id:
            rows_proyectos.append(
                {
                    **base_meta,
                    "Fecha Información": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                    "Existe ICE": "No",
                    "URL ICE original": "",
                    "Participación Ciudadana": "No",
                    "# Observaciones": 0,
                    "Posee Observaciones": "No",
                }
            )
            continue

        try:
            eval_response = session.get(eval_url, timeout=30)
            eval_response.raise_for_status()
            eval_html = eval_response.text
            eval_soup = BeautifulSoup(eval_html, "lxml")
        except Exception:
            continue

        has_pac, pac_url = detect_pac_url(eval_soup)
        pac_html = ""
        if pac_url:
            try:
                pac_response = session.get(pac_url, timeout=30)
                pac_response.raise_for_status()
                pac_html = pac_response.text
            except Exception:
                pac_html = ""

        source_html = pac_html or eval_html
        pac_docs = extract_documents_from_pac_html(source_html)
        if not pac_docs:
            pac_docs = extract_documents_from_evaluacion_html(source_html)

        ice_exists, ice_url = extract_ice_url_from_eval_html(eval_html, session=session, expediente_id=expediente_id)
        exp_docs = get_expediente_documents(expediente_id, session)

        rows_proyectos.append(
            {
                **base_meta,
                "Fecha Información": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                "Existe ICE": "Sí" if ice_exists else "No",
                "URL ICE original": ice_url,
                "Participación Ciudadana": "Sí" if has_pac else "No",
                "# Observaciones": len(pac_docs),
                "Posee Observaciones": "Sí" if pac_docs else "No",
            }
        )

        if ice_exists and ice_url:
            documents_to_vectorize.append(
                {
                    "source_table": SOURCE_TABLE_PROYECTOS,
                    "document_type": "ICE",
                    "expediente_id": expediente_id,
                    "project_url": proj_url,
                    "document_url": ice_url,
                    "project_meta": base_meta,
                    "row_data": {
                        "URL ICE original": ice_url,
                        "Existe ICE": "Sí",
                    },
                }
            )

        for obs in pac_docs:
            row_obs = {
                "ID Expediente": expediente_id,
                "URL Proyecto": proj_url,
                "Nombre del Proyecto": base_meta["Nombre del Proyecto"],
                "Año Presentación": base_meta["Año Presentación"],
                "Tipo de Remitente": obs.get("Remitido Por", ""),
                "Remitente": obs.get("Remitido Por", ""),
                "Destinatario": obs.get("Destinado A", ""),
                "Fecha": obs.get("Fecha", ""),
                "URL documento original": obs.get("DocURL", ""),
            }
            rows_observaciones.append(row_obs)

            if obs.get("DocURL"):
                documents_to_vectorize.append(
                    {
                        "source_table": SOURCE_TABLE_OBSERVACIONES,
                        "document_type": "Observacion",
                        "expediente_id": expediente_id,
                        "project_url": proj_url,
                        "document_url": obs.get("DocURL", ""),
                        "project_meta": base_meta,
                        "row_data": row_obs,
                    }
                )

        for exp in exp_docs:
            row_exp = {
                "ID Expediente": expediente_id,
                "URL Proyecto": proj_url,
                "Nombre del Proyecto": base_meta["Nombre del Proyecto"],
                "Año Presentación": base_meta["Año Presentación"],
                "N°": exp.get("N°", ""),
                "Folio": exp.get("Folio", ""),
                "Remitido por": exp.get("Remitido por", ""),
                "Destinatario": exp.get("Destinatario", ""),
                "Fecha de generación / Fecha de Of. Partes": exp.get("Fecha", ""),
                "URL Documento": exp.get("URL Documento", ""),
            }
            rows_expediente.append(row_exp)

            if exp.get("URL Documento"):
                documents_to_vectorize.append(
                    {
                        "source_table": SOURCE_TABLE_EXPEDIENTE,
                        "document_type": "Expediente",
                        "expediente_id": expediente_id,
                        "project_url": proj_url,
                        "document_url": exp.get("URL Documento", ""),
                        "project_meta": base_meta,
                        "row_data": row_exp,
                    }
                )

    print(f"Documentos candidatos a vectorización: {len(documents_to_vectorize)}")

    if incremental and existing_doc_keys:
        documents_to_vectorize = [
            item
            for item in documents_to_vectorize
            if document_key(
                item["source_table"],
                item["document_type"],
                item["expediente_id"],
                item["document_url"],
            )
            not in existing_doc_keys
        ]
        print(f"Documentos nuevos a vectorizar (incremental): {len(documents_to_vectorize)}")

    vectorized_docs_rows: List[Dict[str, Any]] = []
    chunk_rows: List[Dict[str, Any]] = []

    for idx, item in enumerate(tqdm(documents_to_vectorize, desc="Descargando y procesando documentos"), start=1):
        source_table = item["source_table"]
        document_type = item["document_type"]
        expediente_id = item["expediente_id"]
        document_url = item["document_url"]

        base_name = safe_filename(
            f"{expediente_id}_{document_type}_{idx}_{hash_id(document_url)[:10]}"
        )
        target_without_ext = os.path.join(raw_dir, base_name)

        ok, result, ext = download_document(document_url, target_without_ext, session)
        if not ok:
            continue

        if only_pdf and ext != ".pdf":
            try:
                os.remove(result)
            except Exception:
                pass
            continue

        text, extraction_method = extract_text_from_file(
            result,
            ext,
            ocr_lang=ocr_lang,
            min_native_chars=min_native_chars,
        )
        chunks = build_chunks(text, chunk_size, chunk_overlap)

        vectorized_docs_rows.append(
            {
                "source_table": source_table,
                "document_type": document_type,
                "ID Expediente": expediente_id,
                "URL Proyecto": item["project_url"],
                "URL Documento": document_url,
                "Archivo Local": result,
                "Tipo Archivo": ext,
                "Método extracción": extraction_method,
                "Chars extraídos": len(text),
                "Chunks": len(chunks),
                "row_data": json.dumps(item["row_data"], ensure_ascii=False),
            }
        )

        if not chunks:
            continue

        for chunk_index, chunk_text in enumerate(chunks):
            chunk_id = hash_id(f"{source_table}|{expediente_id}|{document_url}|{chunk_index}|{chunk_text[:120]}")
            chunk_rows.append(
                {
                    "chunk_id": chunk_id,
                    "text": chunk_text,
                    "metadata": {
                        "source_table": source_table,
                        "document_type": document_type,
                        "id_expediente": expediente_id,
                        "url_proyecto": item["project_url"],
                        "url_documento": document_url,
                        "archivo_local": result,
                        "tipo_archivo": ext,
                        "metodo_extraccion": extraction_method,
                        "chunk_index": chunk_index,
                        "project_meta": item["project_meta"],
                        "row_data": item["row_data"],
                    },
                }
            )

    df_proyectos_new = pd.DataFrame(rows_proyectos)
    df_observaciones_new = pd.DataFrame(rows_observaciones)
    df_expediente_new = pd.DataFrame(rows_expediente)
    df_vector_docs_new = pd.DataFrame(vectorized_docs_rows)

    if incremental:
        df_proyectos = pd.concat([existing_df_proyectos, df_proyectos_new], ignore_index=True)
        df_observaciones = pd.concat([existing_df_observaciones, df_observaciones_new], ignore_index=True)
        df_expediente = pd.concat([existing_df_expediente, df_expediente_new], ignore_index=True)
        df_vector_docs = pd.concat([existing_df_vector_docs, df_vector_docs_new], ignore_index=True)
    else:
        df_proyectos = df_proyectos_new
        df_observaciones = df_observaciones_new
        df_expediente = df_expediente_new
        df_vector_docs = df_vector_docs_new

    df_proyectos = dedupe_dataframe(df_proyectos, ["ID Expediente"])
    df_observaciones = dedupe_dataframe(df_observaciones, ["ID Expediente", "URL documento original"])
    df_expediente = dedupe_dataframe(df_expediente, ["ID Expediente", "URL Documento"])
    df_vector_docs = dedupe_dataframe(df_vector_docs, ["source_table", "document_type", "ID Expediente", "URL Documento"])

    df_proyectos.to_csv(os.path.join(out_dir, "tabla_proyectos.csv"), index=False, encoding="utf-8-sig")
    df_observaciones.to_csv(os.path.join(out_dir, "tabla_observaciones.csv"), index=False, encoding="utf-8-sig")
    df_expediente.to_csv(os.path.join(out_dir, "tabla_archivos_expediente.csv"), index=False, encoding="utf-8-sig")
    df_vector_docs.to_csv(os.path.join(out_dir, "documentos_vectorizados.csv"), index=False, encoding="utf-8-sig")

    if not chunk_rows and not existing_chunk_rows:
        print("No se generaron chunks. Revisa filtros, conectividad o extracción OCR.")
        return

    if chunk_rows:
        texts = [row["text"] for row in chunk_rows]
        print(f"Generando embeddings para {len(texts)} chunks nuevos...")
        new_embeddings = create_embeddings(texts, model_name=model_name, batch_size=batch_size)
    else:
        new_embeddings = None

    final_chunk_rows = existing_chunk_rows + chunk_rows if incremental else chunk_rows

    if incremental and existing_embeddings is not None and new_embeddings is not None:
        embeddings = np.vstack([existing_embeddings, new_embeddings])
    elif incremental and existing_embeddings is not None and new_embeddings is None:
        embeddings = existing_embeddings
    elif incremental and existing_embeddings is None and new_embeddings is not None:
        embeddings = new_embeddings
    else:
        embeddings = new_embeddings

    if embeddings is None:
        print("No se pudieron generar embeddings.")
        return

    if len(final_chunk_rows) != int(embeddings.shape[0]):
        print("Desalineación detectada entre chunks y embeddings; recomputando embeddings completos...")
        full_texts = [row["text"] for row in final_chunk_rows]
        embeddings = create_embeddings(full_texts, model_name=model_name, batch_size=batch_size)

    with open(os.path.join(out_dir, "chunks.jsonl"), "w", encoding="utf-8") as f:
        for row in final_chunk_rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    np.save(os.path.join(out_dir, "embeddings.npy"), embeddings)

    meta = {
        "created_at": datetime.utcnow().isoformat() + "Z",
        "model": model_name,
        "embedding_dim": int(embeddings.shape[1]),
        "chunks": int(len(final_chunk_rows)),
        "documents_vectorized": int(len(vectorized_docs_rows)),
        "incremental": bool(incremental),
        "source_tables": {
            SOURCE_TABLE_PROYECTOS: int((df_vector_docs["source_table"] == SOURCE_TABLE_PROYECTOS).sum()) if not df_vector_docs.empty else 0,
            SOURCE_TABLE_OBSERVACIONES: int((df_vector_docs["source_table"] == SOURCE_TABLE_OBSERVACIONES).sum()) if not df_vector_docs.empty else 0,
            SOURCE_TABLE_EXPEDIENTE: int((df_vector_docs["source_table"] == SOURCE_TABLE_EXPEDIENTE).sum()) if not df_vector_docs.empty else 0,
        },
        "chunk_size": chunk_size,
        "chunk_overlap": chunk_overlap,
        "filters": FILTERS,
        "presentacion_min": presentacion_min or "",
        "presentacion_max": presentacion_max or "",
    }
    with open(os.path.join(out_dir, "index_meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print("\nVectorización completada.")
    print(f"- Proyectos: {len(df_proyectos)}")
    print(f"- Observaciones (tabla): {len(df_observaciones)}")
    print(f"- Expediente (tabla): {len(df_expediente)}")
    print(f"- Documentos vectorizados: {len(df_vector_docs)}")
    print(f"- Chunks: {len(final_chunk_rows)}")
    print(f"- Salida: {out_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Vectoriza documentos SEIA (PAC + ICE + Expediente) para uso en RAG.")
    parser.add_argument("--out-dir", default="rag_index", help="Directorio de salida")
    parser.add_argument("--max-pages", type=int, default=None, help="Límite de páginas AJAX")
    parser.add_argument("--presentacion-min", default=None, help="Fecha inicio (dd/mm/yyyy)")
    parser.add_argument("--presentacion-max", default=None, help="Fecha fin (dd/mm/yyyy)")
    parser.add_argument(
        "--model",
        default="sentence-transformers/paraphrase-multilingual-mpnet-base-v2",
        help="Modelo de embeddings",
    )
    parser.add_argument("--chunk-size", type=int, default=1400, help="Tamaño máximo de chunk (chars)")
    parser.add_argument("--chunk-overlap", type=int, default=220, help="Solapamiento entre chunks")
    parser.add_argument("--ocr-lang", default="spa+eng", help="Idioma OCR para tesseract")
    parser.add_argument(
        "--min-native-chars",
        type=int,
        default=500,
        help="Umbral mínimo de texto en PDF nativo antes de usar OCR",
    )
    parser.add_argument("--batch-size", type=int, default=32, help="Batch size para embeddings")
    parser.add_argument("--only-pdf", action="store_true", help="Procesa solo documentos PDF")
    parser.add_argument("--incremental", action="store_true", help="Solo procesa documentos nuevos y mantiene artefactos previos")

    args = parser.parse_args()

    vectorize_seia(
        out_dir=args.out_dir,
        max_pages=args.max_pages,
        presentacion_min=args.presentacion_min,
        presentacion_max=args.presentacion_max,
        model_name=args.model,
        chunk_size=args.chunk_size,
        chunk_overlap=args.chunk_overlap,
        ocr_lang=args.ocr_lang,
        min_native_chars=args.min_native_chars,
        batch_size=args.batch_size,
        only_pdf=args.only_pdf,
        incremental=args.incremental,
    )


if __name__ == "__main__":
    main()
