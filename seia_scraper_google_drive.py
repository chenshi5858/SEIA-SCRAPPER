import time
import argparse
from urllib.parse import urljoin
import os
import json

import requests
import pandas as pd
from bs4 import BeautifulSoup
import re
from datetime import datetime

# Google Sheets imports
import gspread
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
import pickle
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
import io

# OpenAI and PDF parsing
from openai import OpenAI
try:
    from pypdf import PdfReader
except Exception:
    from PyPDF2 import PdfReader
from dotenv import load_dotenv


BASE = "https://seia.sea.gob.cl"
AJAX_SEARCH = urljoin(BASE, "/busqueda/buscarProyectoResumenAction.php")

# Filters used in the site JS (as comma-separated strings for the AJAX endpoint)
FILTERS = {
    'selectRegion': '1,2,3', # Regiones: 1 Antofagasta, 2 Tarapacá, 3 Atacama
    'tipoPresentacion': 'Ambos',
    'projectStatus': '507,4,1000,8,30,5,60,40',
    'id_tipoexpediente': '139,700,701,140,702,141-706,703,142,143-704,705'
}

# Google Sheets configuration
SCOPES = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive']
SPREADSHEET_ID = '11Ug3kT5VhpBO0550ahWtM38kyV-bsWD7RQqWXuDF0Rg' # For testing: 11Ug3kT5VhpBO0550ahWtM38kyV-bsWD7RQqWXuDF0Rg For production: 1zPdGORHPMbn4ScwwhAh_IV-hZIgRR2mCABnKM0rn-yM
DRIVE_FOLDER_ID = '1l9HMuN5Z5VMiR5sACjRq6Fvb-YgpyNaD'  # Folder for observation documents. For testing: 1l9HMuN5Z5VMiR5sACjRq6Fvb-YgpyNaD For production: 1WixWt7FrkGOQSOBDTNKfgQploNfnlpVh
DRIVE_ICE_FOLDER_ID = '1x0wWbaPJUgrSLtvhQkjpOGrzQOrVKL79'  # Folder for ICE documents. For testing: 1x0wWbaPJUgrSLtvhQkjpOGrzQOrVKL79 For production: 1ntpCk-NF1zCcWf7HBnJB6GP9DhKq6Zd0
DRIVE_EXPEDIENTE_FOLDER_ID = '1fznuEeRz4YFhoOXgYjBjEwXveb5Li6RF'  # Folder for expediente documents. For testing: 1fznuEeRz4YFhoOXgYjBjEwXveb5Li6RF For production: 1dYwy-h0zatlBfX1O82gBdEPf3GNcqIbM
DRIVE_JSON_FOLDER_ID = '1uz2bCv492Q3G4qzI2C_SBZgTGSjF-DR9'  # Folder for analysis JSON (carpeta Mineria). For testing: 1uz2bCv492Q3G4qzI2C_SBZgTGSjF-DR9 For production: 1dYwy-h0zatlBfX1O82gBdEPf3GNcqIbM

# Load environment variables
load_dotenv()
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY', '')

# Global log file handle
LOG_FILE = None

def setup_logging():
    """Initialize logging to file and console"""
    global LOG_FILE
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_filename = f'scraper_log_{timestamp}.txt'
    LOG_FILE = open(log_filename, 'w', encoding='utf-8')
    log(f'=== SEIA Scraper Log - {datetime.now().strftime("%Y-%m-%d %H:%M:%S")} ===\n')
    return log_filename

def log(message, print_to_console=True):
    """Write message to both console and log file"""
    global LOG_FILE
    if print_to_console:
        print(message)
    if LOG_FILE:
        LOG_FILE.write(message + '\n')
        LOG_FILE.flush()  # Ensure immediate write

def close_logging():
    """Close log file"""
    global LOG_FILE
    if LOG_FILE:
        log(f'\n=== Log finalizado - {datetime.now().strftime("%Y-%m-%d %H:%M:%S")} ===')
        LOG_FILE.close()
        LOG_FILE = None


def authenticate_google_sheets():
    # Authenticate with Google Sheets API using OAuth2.
    # Looks for token.pickle (cached credentials) or credentials.json (OAuth client config).
    # Returns authenticated gspread client.
    creds = None
    # The file token.pickle stores the user's access and refresh tokens
    if os.path.exists('token.pickle'):
        with open('token.pickle', 'rb') as token:
            creds = pickle.load(token)
    
    # If there are no (valid) credentials available, let the user log in
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists('credentials.json'):
                raise FileNotFoundError(
                    "No se encontró 'credentials.json'. \n"
                    "Descarga las credenciales OAuth desde Google Cloud Console:\n"
                    "1. Ve a https://console.cloud.google.com/\n"
                    "2. Crea un proyecto o selecciona uno existente\n"
                    "3. Habilita la API de Google Sheets y Google Drive\n"
                    "4. Crea credenciales OAuth 2.0 (tipo 'Desktop app')\n"
                    "5. Descarga el JSON y guárdalo como 'credentials.json' en este directorio"
                )
            flow = InstalledAppFlow.from_client_secrets_file('credentials.json', SCOPES)
            creds = flow.run_local_server(port=0)
        
        # Save the credentials for the next run
        with open('token.pickle', 'wb') as token:
            pickle.dump(creds, token)
    
    # Authorize gspread with the credentials
    client = gspread.authorize(creds)
    return client


def check_file_exists_in_drive(creds, file_name, folder_id):
    """
    Check if a file already exists in Google Drive folder.
    Returns (exists: bool, file_id: str, web_view_link: str)
    """
    try:
        service = build('drive', 'v3', credentials=creds)
        query = f"name='{file_name}' and '{folder_id}' in parents and trashed=false"
        results = service.files().list(q=query, fields='files(id, name, webViewLink)').execute()
        existing_files = results.get('files', [])
        
        if existing_files:
            return True, existing_files[0]['id'], existing_files[0].get('webViewLink', '')
        return False, None, None
    except Exception as e:
        print(f'  - Error checking file in Drive: {e}')
        return False, None, None


def upload_file_to_drive(creds, file_path, file_name, folder_id, skip_if_exists=False):
    # Upload a file to Google Drive folder.
    # If skip_if_exists=True, returns existing URL without re-uploading.
    # If skip_if_exists=False, deletes existing file before uploading (old behavior).
    # Returns the shareable URL of the uploaded file.
    try:
        service = build('drive', 'v3', credentials=creds)
        
        # Check if file already exists
        exists, file_id, existing_url = check_file_exists_in_drive(creds, file_name, folder_id)
        
        if exists and skip_if_exists:
            print(f'    ✓ Archivo ya existe en Drive, usando existente')
            return existing_url
        
        # Delete existing file if present (old behavior)
        if exists and not skip_if_exists:
            print(f'    - Eliminando archivo existente: {file_name}')
            service.files().delete(fileId=file_id).execute()
        
        # Determine MIME type based on file extension
        if file_name.lower().endswith('.pdf'):
            mimetype = 'application/pdf'
        else:
            mimetype = 'text/html'
        
        file_metadata = {
            'name': file_name,
            'parents': [folder_id]
        }
        
        media = MediaFileUpload(file_path, mimetype=mimetype, resumable=True)
        
        file = service.files().create(
            body=file_metadata,
            media_body=media,
            fields='id, webViewLink'
        ).execute()
        
        # Return the web view link
        return file.get('webViewLink', '')
    except Exception as e:
        print(f'  - Error uploading file to Drive: {e}')
        return ''


def extract_text_from_pdf(pdf_path):
    """Extract text from PDF using selectable text first, then OCR fallback."""
    selectable_text = ''
    try:
        reader = PdfReader(pdf_path)
        chunks = []
        for page in reader.pages:
            page_text = page.extract_text() or ''
            if page_text.strip():
                chunks.append(page_text)
        selectable_text = clean_extracted_text('\n\n'.join(chunks))
    except Exception as e:
        print(f'  - Error reading PDF {pdf_path}: {e}')

    if is_extracted_text_sufficient(selectable_text):
        return selectable_text

    fitz_text = extract_text_from_pdf_with_pymupdf(pdf_path)
    if is_extracted_text_sufficient(fitz_text):
        return fitz_text

    print('  - Texto PDF no seleccionable o insuficiente; intentando OCR...')
    ocr_text = extract_text_from_pdf_with_ocr(pdf_path)
    if ocr_text:
        return ocr_text

    return fitz_text or selectable_text


def extract_text_from_pdf_with_pymupdf(pdf_path):
    """Alternative selectable-text extraction using PyMuPDF."""
    try:
        import fitz
    except Exception:
        return ''

    doc = None
    chunks = []
    try:
        doc = fitz.open(pdf_path)
        for page in doc:
            page_text = page.get_text('text') or ''
            if page_text.strip():
                chunks.append(page_text)
    except Exception as e:
        print(f'  - Error leyendo PDF con PyMuPDF {pdf_path}: {e}')
        return ''
    finally:
        try:
            if doc is not None:
                doc.close()
        except Exception:
            pass

    return clean_extracted_text('\n\n'.join(chunks))


def extract_text_from_pdf_with_ocr(pdf_path, ocr_lang='spa'):
    """Fallback OCR extraction for scanned/non-selectable PDFs."""
    try:
        import fitz
        import pytesseract
        from PIL import Image
    except Exception as e:
        print(f'  - OCR no disponible para {pdf_path}: {e}')
        return ''

    tesseract_cmd = str(os.getenv('TESSERACT_CMD', '')).strip()
    if tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    lang = str(os.getenv('TESSERACT_LANG', ocr_lang)).strip() or ocr_lang

    text_chunks = []
    doc = None
    try:
        doc = fitz.open(pdf_path)
        for page_idx in range(doc.page_count):
            page = doc.load_page(page_idx)
            pix = page.get_pixmap(dpi=250, alpha=False)
            image = Image.open(io.BytesIO(pix.tobytes('png')))
            page_text = pytesseract.image_to_string(image, lang=lang)
            if page_text and page_text.strip():
                text_chunks.append(page_text)
    except Exception as e:
        print(f'  - Error OCR en PDF {pdf_path}: {e}')
        print('  - Consejo: instala Tesseract OCR o define TESSERACT_CMD en tu .env con la ruta a tesseract.exe')
        return ''
    finally:
        try:
            if doc is not None:
                doc.close()
        except Exception:
            pass

    return clean_extracted_text('\n\n'.join(text_chunks))


def clean_extracted_text(text):
    """Normalize extracted text and remove noisy whitespace artifacts."""
    if text is None:
        return ''

    cleaned = str(text)
    cleaned = cleaned.replace('\r', '\n').replace('\xa0', ' ')
    cleaned = re.sub(r'[ \t]+', ' ', cleaned)
    cleaned = re.sub(r'\n[ \t]+', '\n', cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    cleaned = '\n'.join(line.strip() for line in cleaned.splitlines())
    cleaned = '\n'.join(line for line in cleaned.splitlines() if line)
    return cleaned.strip()


def is_extracted_text_sufficient(text, min_chars=180):
    """Heuristic to decide whether extracted selectable text is usable."""
    normalized = clean_extracted_text(text)
    if len(normalized) < min_chars:
        return False

    alpha_count = sum(1 for c in normalized if c.isalpha())
    return alpha_count >= max(40, int(len(normalized) * 0.2))


def extract_text_from_html(html_path):
    """Extract text content from an HTML file."""
    try:
        with open(html_path, 'r', encoding='utf-8', errors='ignore') as f:
            soup = BeautifulSoup(f.read(), 'lxml')
            # Remove script and style elements
            for script in soup(["script", "style", "noscript", "svg"]):
                script.decompose()
            text = soup.get_text(separator='\n')
            return clean_extracted_text(text)
    except Exception as e:
        print(f'  - Error reading HTML {html_path}: {e}')
        return ''


def detect_extension_from_bytes(content, default_ext='.html'):
    """Infer document extension from raw bytes."""
    if not content:
        return default_ext

    head = bytes(content[:4096]).lstrip()
    head_lower = head.lower()

    if head.startswith(b'%PDF-'):
        return '.pdf'
    if b'<!doctype html' in head_lower or b'<html' in head_lower or b'<body' in head_lower:
        return '.html'
    return default_ext


def detect_document_type_from_file(file_path):
    """Detect whether a local file is PDF or HTML using signature + extension."""
    if not file_path or not os.path.exists(file_path):
        return 'unknown'

    try:
        with open(file_path, 'rb') as f:
            head = f.read(4096)
    except Exception:
        head = b''

    ext = detect_extension_from_bytes(head, default_ext='')
    if ext == '.pdf':
        return 'pdf'
    if ext == '.html':
        return 'html'

    lower_path = str(file_path).lower()
    if lower_path.endswith('.pdf'):
        return 'pdf'
    if lower_path.endswith('.html') or lower_path.endswith('.htm'):
        return 'html'

    return 'unknown'


def normalize_local_document_path(file_path, expected_type):
    """Ensure local filename extension matches detected type for downstream tools."""
    if expected_type not in ('pdf', 'html'):
        return file_path

    expected_ext = '.pdf' if expected_type == 'pdf' else '.html'
    if str(file_path).lower().endswith(expected_ext):
        return file_path

    normalized_path = os.path.splitext(file_path)[0] + expected_ext
    try:
        os.replace(file_path, normalized_path)
        return normalized_path
    except Exception:
        return file_path


def extract_observation_text(file_path):
    """Extract plain text from an observation document (PDF/HTML)."""
    if not file_path or not os.path.exists(file_path):
        return ''

    detected_type = detect_document_type_from_file(file_path)
    if detected_type == 'pdf':
        return extract_text_from_pdf(file_path)
    if detected_type == 'html':
        return extract_text_from_html(file_path)

    pdf_text = extract_text_from_pdf(file_path)
    if is_extracted_text_sufficient(pdf_text):
        return pdf_text

    html_text = extract_text_from_html(file_path)
    if html_text:
        return html_text

    return ''


def truncate_for_prompt(text, max_chars=4000):
    """Limit long text fragments before injecting them into prompts."""
    normalized = clean_extracted_text(text)
    if len(normalized) <= max_chars:
        return normalized
    return normalized[:max_chars].rstrip() + '...'


def download_file_from_drive(creds, file_id, save_path):
    """Download a file from Google Drive by file ID."""
    try:
        service = build('drive', 'v3', credentials=creds)
        request = service.files().get_media(fileId=file_id)
        
        with open(save_path, 'wb') as f:
            downloader = MediaIoBaseDownload(f, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()
        return True
    except Exception as e:
        print(f'  - Error downloading file from Drive: {e}')
        return False


def extract_file_id_from_drive_url(url):
    # Extract file ID from Google Drive URL
    if not url or not isinstance(url, str) or pd.isna(url):
        return None
    # Format: https://drive.google.com/file/d/FILE_ID/view
    match = re.search(r'/file/d/([^/]+)', url)
    if match:
        return match.group(1)
    # Format: https://drive.google.com/open?id=FILE_ID
    match = re.search(r'[?&]id=([^&]+)', url)
    if match:
        return match.group(1)
    return None


def has_ice_response(answer):
    """Determine si se encontró una respuesta concreta a la observación en el ICE.
    Retorna 'Sí' si hay respuesta real, 'No' en caso contrario."""
    if not answer:
        return 'No'
    answer_lower = str(answer).lower()
    no_patterns = [
        'No se encontró respuesta específica en el ICE.',
        'No existe documento ICE para este proyecto',
        'no existe documento ice',
        'no se encontró respuesta',
        'no se encontro respuesta',
        'error en análisis',
        'error en analisis',
        'no se pudo analizar',
        'documento no descargado',
        'error al descargar',
        'error:',
    ]
    for pattern in no_patterns:
        if pattern in answer_lower:
            return 'No'
    return 'Sí'


def upload_file_to_openai(client, file_path, purpose='assistants'):
    # Upload a file to OpenAI's Files API.
    # Returns the file ID or None if upload fails.

    try:
        with open(file_path, 'rb') as f:
            file_response = client.files.create(
                file=f,
                purpose=purpose
            )
        return file_response.id
    except Exception as e:
        print(f'  - Error uploading file to OpenAI: {e}')
        return None


def delete_file_from_openai(client, file_id):
    """Delete a file from OpenAI's Files API."""
    try:
        client.files.delete(file_id)
        return True
    except Exception as e:
        print(f'  - Error deleting file from OpenAI: {e}')
        return False


def analyze_observation_with_openai(observation_file_path, ice_file_path, observation_metadata, expediente_files=None, creds=None, temp_dir='temp_analysis', ice_drive_url=''):
    # Use OpenAI to extract observation content, find answer in ICE document, AND
    # independently search all expediente documents for an answer.
    # Both searches are always performed (no fallback — we want both results).
    # Returns {'content': str,
    #          'answer_ice': str, 'answer_ice_source': str (Drive URL of ICE or ''),
    #          'answer_expediente': str, 'answer_expediente_source': str (Drive URL of expediente doc or '')}
    if not OPENAI_API_KEY:
        return {
            'content': 'No se pudo analizar (falta API key de OpenAI)',
            'answer_ice': 'No se pudo analizar (falta API key de OpenAI)',
            'answer_ice_source': '',
            'answer_expediente': 'No se pudo analizar (falta API key de OpenAI)',
            'answer_expediente_source': ''
        }
    
    observation_file_id = None
    ice_file_id = None
    assistant_id = None
    thread_id = None
    expediente_file_ids = []
    
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)

        local_observation_text = extract_observation_text(observation_file_path)
        if local_observation_text:
            print(f'    - Texto local extraído para apoyo ({len(local_observation_text)} caracteres)')
            local_text_context = (
                '\n\nTexto extraído localmente del documento (incluye OCR si fue necesario). '
                'Úsalo como referencia adicional, priorizando siempre el contenido real del documento adjunto:\n'
                f'{truncate_for_prompt(local_observation_text)}\n'
            )
        else:
            local_text_context = ''
        
        # Upload observation file to OpenAI
        print(f'    - Subiendo archivo de observación a OpenAI...')
        observation_file_id = upload_file_to_openai(client, observation_file_path)
        if not observation_file_id:
            raise Exception("No se pudo subir archivo de observación")
        
        # Upload ICE file if exists
        ice_file_id = None
        if ice_file_path and os.path.exists(ice_file_path):
            print(f'    - Subiendo archivo ICE a OpenAI...')
            ice_file_id = upload_file_to_openai(client, ice_file_path)
            if not ice_file_id:
                print(f'    - Advertencia: No se pudo subir archivo ICE, continuando sin él')
        
        # Create assistant with file search capability
        assistant = client.beta.assistants.create(
            name="Analizador SEIA",
            instructions="""Eres un asistente experto en análisis de documentos ambientales del SEIA de Chile.
Tu tarea es analizar documentos de observaciones y documentos ICE (Informe Consolidado de Evaluación).
Debes extraer el contenido principal de las observaciones y encontrar las respuestas en los documentos ICE.""",
            model="gpt-4o-mini",
            tools=[{"type": "file_search"}]
        )
        assistant_id = assistant.id
        
        # Create thread
        thread = client.beta.threads.create()
        thread_id = thread.id
        
        # Step 1: extract observation content
        observation_prompt = f"""Analiza el documento de observación adjunto y extrae el contenido principal de la observación.
Resume la observación de manera clara y concisa.

Metadatos:
- Remitente: {observation_metadata.get('sender', 'N/A')}
- Destinatario: {observation_metadata.get('addressee', 'N/A')}
- Fecha: {observation_metadata.get('date', 'N/A')}

    {local_text_context}

Extrae y resume la observación principal del documento adjunto (si no puedes extraer el contenido del documento o no es legible, quiero que solamente respondas textualmente "No se pudo extraer el contenido del documento de observación"):"""
        
        message = client.beta.threads.messages.create(
            thread_id=thread_id,
            role="user",
            content=observation_prompt,
            attachments=[{"file_id": observation_file_id, "tools": [{"type": "file_search"}]}]
        )
        
        run = client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id)
        if run.status != 'completed':
            raise Exception(f"Análisis de observación falló: {run.status}")
        
        messages = client.beta.threads.messages.list(thread_id=thread_id)
        obs_content = messages.data[0].content[0].text.value.strip()
        
        # ── Step 2: search answer in ICE ─────────────────────────────────────────
        answer_ice = "No existe documento ICE para este proyecto"
        answer_ice_source = ''
        
        if ice_file_id:
            ice_answer_prompt = f"""Encuentra la respuesta a la siguiente observación en el documento ICE adjunto.

Observación:
{obs_content}

Busca y extrae la respuesta a esta observación en el documento ICE. No necesariamente está indicado explícitamente,
así que necesitas analizar el texto viendo si el documento responde a la observación.
Si no encuentras una respuesta o si el contenido de la observación es "No se pudo extraer el contenido del documento de observación" (importante), indica "No se encontró respuesta específica en el ICE".
Entrega una respuesta concreta, clara y concisa."""
            
            message = client.beta.threads.messages.create(
                thread_id=thread_id,
                role="user",
                content=ice_answer_prompt,
                attachments=[{"file_id": ice_file_id, "tools": [{"type": "file_search"}]}]
            )
            run = client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id)
            if run.status != 'completed':
                raise Exception(f"Análisis de ICE falló: {run.status}")
            messages = client.beta.threads.messages.list(thread_id=thread_id)
            answer_ice = messages.data[0].content[0].text.value.strip()
            if has_ice_response(answer_ice) == 'Sí':
                answer_ice_source = str(ice_drive_url).strip() if ice_drive_url else ''
        
        # ── Step 3: independently search answer in every expediente document ─────
        answer_expediente = 'No se encontró respuesta en documentos de expediente'
        answer_expediente_source = ''
        
        if expediente_files:
            print(f'    - Buscando en documentos de expediente ({len(expediente_files)} archivos)...')
            for exp_file in expediente_files:
                exp_drive_url = exp_file.get('drive_url', '')
                exp_name = exp_file.get('name', '')
                if not exp_drive_url:
                    continue
                exp_drive_fid = extract_file_id_from_drive_url(exp_drive_url) if creds else None
                if not exp_drive_fid:
                    print(f'      - No se pudo obtener ID de Drive para {exp_name}, saltando...')
                    continue
                ext = '.pdf' if '.pdf' in str(exp_drive_url).lower() else '.html'
                safe_exp_name = re.sub(r'[\\/:*?"<>|]', '_', exp_name)
                exp_local = os.path.join(temp_dir, f'ondemand_{safe_exp_name}{ext}')
                print(f'      - Descargando: {exp_name}...')
                if not download_file_from_drive(creds, exp_drive_fid, exp_local):
                    print(f'      - Error descargando {exp_name}, saltando...')
                    continue
                detected_exp_type = detect_document_type_from_file(exp_local)
                exp_local = normalize_local_document_path(exp_local, detected_exp_type)
                print(f'      - Subiendo a OpenAI: {exp_name}...')
                exp_fid = upload_file_to_openai(client, exp_local)
                try:
                    os.remove(exp_local)
                except:
                    pass
                if not exp_fid:
                    print(f'      - No se pudo subir {exp_name}, saltando...')
                    continue
                expediente_file_ids.append(exp_fid)
                exp_prompt = f"""Encuentra la respuesta a la siguiente observación en el documento adjunto.

Observación:
{obs_content}

Busca si este documento responde a la observación. No necesariamente está indicado explícitamente,
así que analiza el texto viendo si el documento aborda el tema de la observación.
Si no encuentras una respuesta o si el contenido de la observación es "No se pudo extraer el contenido del documento de observación" (importante), indica "No se encontró respuesta en este documento".
Entrega una respuesta concreta, clara y concisa."""
                message = client.beta.threads.messages.create(
                    thread_id=thread_id,
                    role="user",
                    content=exp_prompt,
                    attachments=[{"file_id": exp_fid, "tools": [{"type": "file_search"}]}]
                )
                run = client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id)
                if run.status != 'completed':
                    print(f'      - Análisis de {exp_name} falló: {run.status}')
                    continue
                messages = client.beta.threads.messages.list(thread_id=thread_id)
                exp_answer = messages.data[0].content[0].text.value.strip()
                no_answer_phrases = [
                    'no se encontró respuesta en este documento',
                    'no se encontro respuesta en este documento',
                    'no se encontró respuesta específica',
                    'no se encontro respuesta especifica',
                    'no encontré respuesta',
                    'no encontre respuesta',
                ]
                if not any(p in exp_answer.lower() for p in no_answer_phrases):
                    answer_expediente = exp_answer
                    answer_expediente_source = exp_drive_url
                    print(f'      ✓ Respuesta encontrada en: {exp_name}')
                    break  # use first doc that answers; remove break to keep searching for best
                else:
                    print(f'      - Sin respuesta en {exp_name}')
        
        return {
            'content': obs_content,
            'answer_ice': answer_ice,
            'answer_ice_source': answer_ice_source,
            'answer_expediente': answer_expediente,
            'answer_expediente_source': answer_expediente_source
        }
    
    except Exception as e:
        print(f'  - Error en análisis con OpenAI: {e}')
        return {
            'content': f'Error en análisis: {str(e)}',
            'answer_ice': f'Error en análisis: {str(e)}',
            'answer_ice_source': '',
            'answer_expediente': f'Error en análisis: {str(e)}',
            'answer_expediente_source': ''
        }
    
    finally:
        # Cleanup: delete uploaded files and assistant
        if observation_file_id:
            delete_file_from_openai(client, observation_file_id)
        if ice_file_id:
            delete_file_from_openai(client, ice_file_id)
        for exp_fid in expediente_file_ids:
            delete_file_from_openai(client, exp_fid)
        if assistant_id:
            try:
                client.beta.assistants.delete(assistant_id)
            except:
                pass



def extract_ice_observations_with_openai(ice_file_path, expediente_id, pac_observations=None, temp_dir='temp_analysis'):
    """
    Analiza el documento ICE (Informe Consolidado de Evaluación) en busca de observaciones
    ciudadanas o de organismos que estén citadas/mencionadas DENTRO del propio documento,
    junto con las respuestas que la autoridad ambiental o el titular da a esas observaciones.

    pac_observations: lista de dicts ya extraídos de la tabla de Participación Ciudadana
    (misma estructura que observations_analysis). Se pasan al asistente para que NO los
    incluya de nuevo en su respuesta (evitar duplicados).

    Retorna una lista de dicts con la misma estructura que observations_analysis.
    Campos no encontrados quedan como cadena vacía ''.
    """
    ice_file_id = None
    assistant_id = None
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)

        # Upload ICE to OpenAI
        ice_file_id = upload_file_to_openai(client, ice_file_path)
        if not ice_file_id:
            return []

        # Build a concise summary of already-known PAC observations to help the assistant
        # distinguish new observations from those already captured via the PAC table.
        pac_summary_lines = []
        for i, pac_obs in enumerate((pac_observations or []), start=1):
            sender = pac_obs.get('sender', '') or '(sin remitente)'
            date = pac_obs.get('date', '') or '(sin fecha)'
            content_snippet = (pac_obs.get('content', '') or '').strip()
            if content_snippet:
                pac_summary_lines.append(f'  {i}. Remitente: {sender} | Fecha: {date} | Materia: {content_snippet}...')
            else:
                pac_summary_lines.append(f'  {i}. Remitente: {sender} | Fecha: {date}')

        if pac_summary_lines:
            pac_context = (
                'IMPORTANTE: Las siguientes observaciones YA fueron extraídas de la tabla de '
                'Participación Ciudadana y NO deben ser incluidas en tu respuesta. '
                'Excluye cualquier observación que corresponda a las que aparecen a continuación '
                '(compara por remitente, fecha y/o materia):\n'
                + '\n'.join(pac_summary_lines)
                + '\n\nSólo incluye observaciones que NO estén en esta lista.\n\n'
            )
        else:
            pac_context = ''

        # Create assistant with file_search capability
        assistant = client.beta.assistants.create(
            name='ICE Observaciones Embebidas Extractor',
            instructions=(
                'Eres un asistente especializado en análisis de documentos de evaluación de impacto '
                'ambiental chilenos. Tu tarea es identificar observaciones ciudadanas o de organismos '
                'que están MENCIONADAS O CITADAS dentro de un documento ICE (Informe Consolidado de '
                'Evaluación), junto con las respuestas que la autoridad ambiental o el titular da a '
                'esas observaciones. Respondes siempre en JSON válido, sin texto adicional.'
            ),
            tools=[{'type': 'file_search'}],
            model='gpt-4o-mini',
        )
        assistant_id = assistant.id

        # Create thread and attach the ICE
        thread = client.beta.threads.create()
        client.beta.threads.messages.create(
            thread_id=thread.id,
            role='user',
            content=(
                pac_context
                + 'Analiza este documento ICE (Informe Consolidado de Evaluación de Impacto Ambiental) '
                'en su totalidad. Busca todas las observaciones ciudadanas o de organismos que aparezcan '
                'MENCIONADAS O CITADAS dentro del documento, junto con las respuestas que la autoridad '
                'ambiental o el titular da a esas observaciones. '
                'Estas observaciones pueden encontrarse en secciones como "Análisis de Observaciones '
                'Ciudadanas", "Participación Ciudadana", "Observaciones al EIA", "Respuestas a '
                'observaciones", o similares, directamente en el cuerpo del informe.\n\n'
                'Para CADA observación encontrada (que no esté en la lista de exclusión), '
                'extrae los siguientes campos:\n'
                '- sender: quién realizó la observación (nombre de persona u organismo)\n'
                '- addressee: a quién va dirigida la respuesta (nombre de organismo o autoridad)\n'
                '- date: fecha de la observación si está disponible en el documento\n'
                '- content: resumen del contenido/materia de la observación\n'
                '- answer: resumen de la respuesta dada a esa observación\n\n'
                'Responde ÚNICAMENTE con un JSON válido con la siguiente estructura exacta, '
                'SIN ningún texto antes ni después del JSON:\n'
                '{"observations": [{"sender": "...", "addressee": "...", "date": "...", '
                '"content": "...", "answer": "..."}]}\n\n'
                'Si un campo no está disponible en el documento, usa cadena vacía "".\n'
                'Si no hay observaciones nuevas (distintas a las de la lista de exclusión), '
                'responde: {"observations": []}'
            ),
            attachments=[{'file_id': ice_file_id, 'tools': [{'type': 'file_search'}]}]
        )

        # Run and poll
        run = client.beta.threads.runs.create_and_poll(
            thread_id=thread.id,
            assistant_id=assistant_id,
        )

        if run.status != 'completed':
            print(f'    ⚠ Extracción ICE embebida: run terminó con estado {run.status}')
            return []

        # Get the assistant response
        messages = client.beta.threads.messages.list(thread_id=thread.id, order='desc', limit=1)
        response_text = ''
        for msg in messages.data:
            if msg.role == 'assistant':
                for block in msg.content:
                    if hasattr(block, 'text'):
                        response_text = block.text.value
                        break
                break

        if not response_text:
            return []

        # Strip markdown code fences if present
        cleaned = response_text.strip()
        if cleaned.startswith('```'):
            cleaned = re.sub(r'^```[a-zA-Z]*\n?', '', cleaned)
            cleaned = re.sub(r'\n?```$', '', cleaned)
        cleaned = cleaned.strip()

        parsed = json.loads(cleaned)
        raw_observations = parsed.get('observations', [])

        result = []
        for obs in raw_observations:
            result.append({
                'sender': str(obs.get('sender', '')),
                'addressee': str(obs.get('addressee', '')),
                'date': str(obs.get('date', '')),
                'URL_doc': '',
                'content': str(obs.get('content', '')),
                'answer_ice': str(obs.get('answer', '')),
                'answer_ice_source': 'ICE',
                'answer_expediente': '',
                'answer_expediente_source': ''
            })

        return result

    except json.JSONDecodeError as e:
        print(f'    ⚠ Error parseando JSON de observaciones ICE embebidas: {e}')
        return []
    except Exception as e:
        print(f'    ⚠ Error extrayendo observaciones embebidas del ICE: {e}')
        return []
    finally:
        if ice_file_id:
            delete_file_from_openai(client, ice_file_id)
        if assistant_id:
            try:
                client.beta.assistants.delete(assistant_id)
            except:
                pass


def download_document(url, save_path, session):
    # Download document from URL and save to local path.
    # Detects if document is PDF or HTML based on Content-Type or URL.
    # Returns tuple (success: bool, detected_extension: str).
    # save_path: path without extension; function appends correct extension.
    if not url:
        return False, '.html'
    try:
        response = session.get(url, timeout=30)
        response.raise_for_status()
        
        # Detect file type from Content-Type header or URL
        content_type = response.headers.get('Content-Type', '').lower()
        extension = '.html'
        
        if 'application/pdf' in content_type or url.lower().endswith('.pdf'):
            extension = '.pdf'
        elif 'text/html' in content_type or 'text/plain' in content_type:
            extension = '.html'

        if extension == '.html':
            extension = detect_extension_from_bytes(response.content, default_ext=extension)
        
        with open(save_path, 'wb') as f:
            f.write(response.content)
        return True, extension
    except Exception as e:
        print(f'  - Error downloading {url}: {e}')
        return False, '.html'


def extract_documents_from_evaluacion_html(html, base=BASE):
    # Parse evaluation HTML and return list of observation documents. Used as a fallback if PAC-specific parser fails.
    soup = BeautifulSoup(html, 'lxml')
    result = []
    table = soup.find('table', id='detallelistado')
    if not table:
        return result
    for tr in table.select('tbody tr'):
        cols = tr.find_all('td')
        if len(cols) < 4:
            continue
        doc_text = cols[1].get_text(strip=True)
        if 'observacion' in doc_text.lower() or 'observación' in doc_text.lower():
            doc_link = cols[1].find('a')
            doc_href = urljoin(base, doc_link['href']) if doc_link and doc_link.get('href') else ''
            fecha = cols[3].get_text(strip=True) if len(cols) > 3 else ''
            autor = cols[4].get_text(strip=True) if len(cols) > 4 else ''
            result.append({
                'Documento': doc_text,
                'DocURL': doc_href,
                'Remitido Por': autor,
                'Fecha': fecha,
            })
    return result


def extract_documents_from_pac_html(html, base=BASE):
    # Extract documents from a PAC / participación ciudadana HTML fragment.
    # Finds the table whose headers include 'Documento' and 'Remitido Por',
    # maps column indices and returns rows where 'Documento' contains 'Observacion'.

    soup = BeautifulSoup(html, 'lxml')
    result = []

    # Prefer tables with known class
    tables = soup.find_all('table')
    target = None
    for table in tables:
        # check class hint
        cls = ' '.join(table.get('class') or [])
        if 'tabla-dinamica_pac' in cls or 'tbldocumentos' in cls or 'tabla-dinamica' in cls:
            # check headers
            headers = [th.get_text(strip=True).lower() for th in table.select('thead th')]
            if any('documento' in h for h in headers) and any('remitido' in h for h in headers):
                target = table
                break

    # fallback: pick any table with header 'Documento' and 'Remitido Por'
    if not target:
        for table in tables:
            headers = [th.get_text(strip=True).lower() for th in table.select('thead th')]
            if headers and any('documento' in h for h in headers) and any('remitido' in h for h in headers):
                target = table
                break

    if not target:
        return result

    headers = [th.get_text(strip=True).lower() for th in target.select('thead th')]
    # determine indices
    idx_doc = next((i for i, h in enumerate(headers) if 'documento' in h), None)
    idx_rem = next((i for i, h in enumerate(headers) if 'remitido' in h), None)
    idx_dest = next((i for i, h in enumerate(headers) if 'destinado' in h), None)
    idx_fecha = next((i for i, h in enumerate(headers) if 'fecha' in h), None)

    for tr in target.select('tbody tr'):
        cols = tr.find_all('td')
        if idx_doc is None or idx_doc >= len(cols):
            continue
        doc_text = cols[idx_doc].get_text(strip=True)
        if 'observacion' in doc_text.lower() or 'observación' in doc_text.lower():
            doc_link = cols[idx_doc].find('a')
            doc_href = urljoin(base, doc_link['href']) if doc_link and doc_link.get('href') else ''
            remitido = cols[idx_rem].get_text(strip=True) if idx_rem is not None and idx_rem < len(cols) else ''
            destinado = cols[idx_dest].get_text(strip=True) if idx_dest is not None and idx_dest < len(cols) else ''
            fecha = cols[idx_fecha].get_text(strip=True) if idx_fecha is not None and idx_fecha < len(cols) else ''
            result.append({
                'Documento': doc_text,
                'DocURL': doc_href,
                'Remitido Por': remitido,
                'Destinado A': destinado,
                'Fecha': fecha,
            })
    return result


def check_recursos_tab_from_soup(soup, base=BASE):
    a = soup.find('a', string=lambda s: s and 'Recursos Administrativos' in s)
    if a and a.get('href'):
        return True, urljoin(base, a.get('href'))
    a2 = soup.find('a', href=lambda h: h and 'expedientesRecursos.php' in h)
    if a2:
        return True, urljoin(base, a2['href'])
    return False, None


def extract_expediente_id_from_url(url):
    # Return the numeric id_expediente from a project URL, or empty string
    if not url:
        return ''
    m = re.search(r'id_expediente=(\d+)', url)
    return m.group(1) if m else ''


def extract_ice_url_from_eval_html(html, base=BASE, session=None, expediente_id=None):
    # Search for 'Informe consolidado de la evaluación de impacto ambiental (ICE)' document in evaluation HTML.
    # Returns tuple (exists: bool, url: str).
    
    if not html and not expediente_id:
        return False, ''
    
    def search_ice_in_html(html_content):
        """Helper to search for ICE in any HTML content."""
        soup = BeautifulSoup(html_content, 'lxml')
        
        # Search in all links for the exact ICE document
        for link in soup.find_all('a', href=True):
            text = link.get_text(strip=True)
            # Check for exact match: "Informe consolidado de la evaluación de impacto ambiental (ICE)"
            # Allow for variations in "evaluación" (with/without accent)
            text_lower = text.lower()
            if ('informe consolidado de la evaluación de impacto ambiental (ice)' in text_lower or
                'informe consolidado de la evaluacion de impacto ambiental (ice)' in text_lower):
                return True, urljoin(base, link['href'])
        
        # Also search in table cells
        tables = soup.find_all('table')
        for table in tables:
            for tr in table.select('tbody tr'):
                cols = tr.find_all('td')
                if len(cols) < 2:
                    continue
                for col in cols:
                    text = col.get_text(strip=True)
                    text_lower = text.lower()
                    if ('informe consolidado de la evaluación de impacto ambiental (ice)' in text_lower or
                        'informe consolidado de la evaluacion de impacto ambiental (ice)' in text_lower):
                        link = col.find('a')
                        if link and link.get('href'):
                            return True, urljoin(base, link['href'])
                        return True, ''
        return False, ''
    
    # If we have expediente_id, try multiple AJAX endpoints
    # Different projects use different endpoints to load documents
    if expediente_id and session:
        ajax_endpoints = [ # "Expediente de Evaluación de Impacto Ambiental" AJAX endpoints
            f'{base}/expediente/xhr_expediente2.php?id_expediente={expediente_id}',
            f'{base}/expediente/xhr_documentos.php?id_expediente={expediente_id}',
            f'{base}/expediente/xhr_expediente.php?id_expediente={expediente_id}'
        ]
        
        for ajax_url in ajax_endpoints:
            try:
                print(f'  - Fetching documents from AJAX endpoint: {ajax_url}')
                r_ajax = session.get(ajax_url, timeout=30)
                r_ajax.raise_for_status()
                found, url = search_ice_in_html(r_ajax.text)
                if found:
                    print(f'  - ICE found in AJAX endpoint!')
                    return found, url
            except Exception as e:
                print(f'  - Error fetching AJAX content from {ajax_url}: {e}')
        
        print(f'  - ICE not found in any AJAX endpoint, trying main HTML...')
    
    # Fallback: try to find ICE in the main HTML
    # This handles cases where documents are directly embedded in the page instead of loaded via AJAX
    if html:
        found, url = search_ice_in_html(html)
        if found:
            print(f'  - ICE found in main HTML!')
            return found, url
    
    return False, ''


def get_expediente_documents(expediente_id, session):
    """
    Extrae todos los documentos de la pestaña "Expediente de Evaluación de Impacto Ambiental"
    Intenta múltiples endpoints porque SEIA usa diferentes URLs para proyectos nuevos vs antiguos.
    
    Retorna lista de diccionarios con:
    - N°, Folio, Remitido por, Destinatario, Fecha, URL Documento
    """
    result = []
    
    if not expediente_id:
        return result
    
    # SEIA usa diferentes endpoints según la antigüedad del proyecto:
    # 1. Proyectos nuevos: xhr_documentos.php devuelve la tabla directamente
    # 2. Proyectos antiguos: xhr_expediente.php o xhr_expediente2.php
    # 3. Como último recurso: página principal con tabla ya renderizada
    endpoints = [
        ('xhr_documentos.php', f'https://seia.sea.gob.cl/expediente/xhr_documentos.php?id_expediente={expediente_id}'),
        ('xhr_expediente2.php', f'https://seia.sea.gob.cl/expediente/xhr_expediente2.php?id_expediente={expediente_id}'),
        ('xhr_expediente.php', f'https://seia.sea.gob.cl/expediente/xhr_expediente.php?id_expediente={expediente_id}'),
        ('expedientesEvaluacion.php', f'https://seia.sea.gob.cl/expediente/expedientesEvaluacion.php?modo=ficha&id_expediente={expediente_id}'),
    ]
    
    soup = None
    used_endpoint = None
    
    # Intentar cada endpoint hasta encontrar uno que funcione
    for endpoint_name, xhr_url in endpoints:
        try:
            log(f'  - Intentando endpoint {endpoint_name}...')
            resp = session.get(xhr_url, timeout=30)
            
            if resp.status_code != 200:
                log(f'    ⚠ HTTP {resp.status_code} en {endpoint_name}')
                continue
            
            soup = BeautifulSoup(resp.text, 'lxml')
            
            # Buscar la tabla - intentar varios IDs y clases comunes
            table = soup.find('table', id='tbldocumentos')
            if not table:
                table = soup.find('table', id='busqueda_expediente')
            if not table:
                table = soup.find('table', class_='tabla-dinamica')
            if not table:
                # Buscar cualquier tabla que tenga las columnas esperadas
                tables = soup.find_all('table')
                for t in tables:
                    headers = [th.get_text(strip=True).lower() for th in t.select('thead th')]
                    if headers and any('folio' in h for h in headers) and any('documento' in h for h in headers):
                        table = t
                        break
            
            # Si encontramos tabla, usamos este endpoint
            if table:
                used_endpoint = endpoint_name
                log(f'    ✓ Tabla encontrada en {endpoint_name}')
                break
            else:
                log(f'    ⚠ No se encontró tabla en {endpoint_name}')
                
        except Exception as e:
            log(f'    ⚠ Error en {endpoint_name}: {str(e)}')
            continue
    
    # Si ningún endpoint funcionó, retornar vacío
    if not table or not soup:
        print(f'    ⚠ No se encontró tabla de expediente en ningún endpoint')
        return result
    
    try:
        # Extraer headers
        headers = [th.get_text(strip=True) for th in table.select('thead th')]
        
        # Identificar índices de columnas
        idx_numero = next((i for i, h in enumerate(headers) if 'N°' in h or 'Nº' in h or 'N°' in h), None)
        idx_folio = next((i for i, h in enumerate(headers) if 'folio' in h.lower()), None)
        idx_remitido = next((i for i, h in enumerate(headers) if 'remitido' in h.lower()), None)
        idx_destinatario = next((i for i, h in enumerate(headers) if 'destinatario' in h.lower() or 'destinado' in h.lower()), None)
        idx_fecha = next((i for i, h in enumerate(headers) if 'fecha' in h.lower()), None)
        idx_documento = next((i for i, h in enumerate(headers) if 'documento' in h.lower()), None)
        
        # Extraer datos
        for tr in table.select('tbody tr'):
            cols = tr.find_all('td')
            if len(cols) < 3:
                continue
            
            numero = cols[idx_numero].get_text(strip=True) if idx_numero is not None and idx_numero < len(cols) else ''
            folio = cols[idx_folio].get_text(strip=True) if idx_folio is not None and idx_folio < len(cols) else ''
            remitido = cols[idx_remitido].get_text(strip=True) if idx_remitido is not None and idx_remitido < len(cols) else ''
            destinatario = cols[idx_destinatario].get_text(strip=True) if idx_destinatario is not None and idx_destinatario < len(cols) else ''
            fecha = cols[idx_fecha].get_text(strip=True) if idx_fecha is not None and idx_fecha < len(cols) else ''
            
            # Extraer URL del documento (puede estar en un link dentro de la celda)
            doc_url = ''
            if idx_documento is not None and idx_documento < len(cols):
                doc_link = cols[idx_documento].find('a', href=True)
                if doc_link:
                    doc_url = urljoin('https://seia.sea.gob.cl/', doc_link['href'])
            
            # Agregar TODAS las filas, incluso si tienen campos vacíos
            # Solo verificar que haya al menos una URL de documento
            if doc_url:
                result.append({
                    'N°': numero,
                    'Folio': folio,
                    'Remitido por': remitido,
                    'Destinatario': destinatario,
                    'Fecha': fecha,
                    'URL Documento': doc_url
                })
        
        log(f'    ✓ Encontrados {len(result)} documentos de expediente')
        
    except Exception as e:
        log(f'    ⚠ Error extrayendo documentos de expediente: {e}')
    
    return result


def scrape(headless, out_xlsx, max_pages=None, presentacion_min=None, presentacion_max=None, skip_analysis=False, incremental=False): # Main scraping function
    session = requests.Session()
    session.headers.update({'User-Agent': 'Mozilla/5.0 (compatible; SEIA-scraper/1.0)'} )

    all_projects = []
    page = 1
    per_page = 50
    rows_out = []  # Project-level data (one row per project)
    rows_observaciones = []  # Observation documents (one row per document)
    rows_expediente = []  # Expediente documents (one row per document)
    
    # Load existing data if incremental mode
    existing_proyectos = {}
    existing_observaciones = {}
    existing_expediente = {}
    change_log = []
    
    if incremental and os.path.exists(out_xlsx):
        print(f'\n🔄 MODO INCREMENTAL: Cargando datos existentes de {out_xlsx}')
        try:
            df_existing_proyectos = pd.read_excel(out_xlsx, sheet_name='Proyectos')
            df_existing_observaciones = pd.read_excel(out_xlsx, sheet_name='Observaciones')
            
            # Try to load Expediente sheet if exists
            try:
                df_existing_expediente = pd.read_excel(out_xlsx, sheet_name='Archivos Expediente')
                for _, row in df_existing_expediente.iterrows():
                    # Use expediente_id + URL as key
                    key = f"{row['ID Expediente']}|{row.get('URL Documento', '')}"
                    existing_expediente[key] = row.to_dict()
                print(f'  ✓ Cargados {len(existing_expediente)} documentos de expediente existentes')
            except Exception:
                print(f'  ℹ No se encontró hoja "Archivos Expediente" (se creará)')
            
            # Index by ID for quick lookup
            for _, row in df_existing_proyectos.iterrows():
                existing_proyectos[str(row['ID Expediente'])] = row.to_dict()
            
            for _, row in df_existing_observaciones.iterrows():
                # Use same key format as comparison: expediente_id + URL original
                key = f"{row['ID Expediente']}|{row.get('URL documento original', '')}"
                existing_observaciones[key] = row.to_dict()
            
            print(f'  ✓ Cargados {len(existing_proyectos)} proyectos y {len(existing_observaciones)} observaciones existentes')
            
            # Create change log file
            log_filename = f'cambios_{datetime.now().strftime("%Y%m%d_%H%M%S")}.log'
            change_log.append(f"=== LOG DE CAMBIOS - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===\n")
            change_log.append(f"Archivo base: {out_xlsx}\n")
            change_log.append(f"Proyectos existentes: {len(existing_proyectos)}\n")
            change_log.append(f"Observaciones existentes: {len(existing_observaciones)}\n\n")
            
        except Exception as e:
            print(f'  ⚠ Error cargando datos existentes: {e}')
            print(f'  Continuando en modo normal (sin incremental)')
            incremental = False
            existing_proyectos = {}
            existing_observaciones = {}
    
    elif incremental and not os.path.exists(out_xlsx):
        print(f'\n⚠ Modo incremental solicitado pero {out_xlsx} no existe')
        print(f'  Continuando en modo normal (creará archivo nuevo)')
        incremental = False
    
    print('Requesting project list via AJAX endpoint...')
    while True:
        payload = { # AJAX search parameters
            'nombre': '',
            'titular': '',
            'folio': '',
            'selectRegion': FILTERS['selectRegion'],
            'selectComuna': '',
            'tipoPresentacion': FILTERS['tipoPresentacion'],
            'projectStatus': FILTERS['projectStatus'],
            'PresentacionMin': presentacion_min or '',
            'PresentacionMax': presentacion_max or '',
            'CalificaMin': '',
            'CalificaMax': '',
            'sectores_economicos': '',
            'razoningreso': '',
            'id_tipoexpediente': FILTERS['id_tipoexpediente'],
            'offset': page, # page number
            'limit': per_page, # items per page
        }
        try:
            r = session.post(AJAX_SEARCH, data=payload, timeout=30)
            r.raise_for_status()
            js = r.json()
        except Exception as e:
            print('Error fetching AJAX page', page, e)
            break

        data = js.get('data') if isinstance(js, dict) else None # Extract 'data' array
        # the structure of  "data" is something like:
        # [ { 'ID_EXPEDIENTE': '12345', 'EXPEDIENTE_URL_PPAL': 'https://...', ... }, ... ]
        if not data:
            break
        for row in data:
            # try expected keys for URL and keep the whole metadata row
            url = row.get('EXPEDIENTE_URL_PPAL') or row.get('EXPEDIENTE_URL_FICHA') or row.get('EXPEDIENTE_URL')
            if not url and row.get('ID_EXPEDIENTE'):
                url = urljoin(BASE, f"/expediente/expediente.php?id_expediente={row.get('ID_EXPEDIENTE')}")
            if url:
                all_projects.append({'url': url, 'meta': row}) # Append project URL and metadata

        print(f'Got {len(data)} rows from page {page}.')
        # stop when fewer than requested
        if len(data) < per_page:
            break
        page += 1
        if max_pages is not None and page > max_pages:
            print(f'Reached max_pages={max_pages}, stopping pagination.')
            break

    # dedupe by URL while preserving order
    seen = set()
    projects = [] # list of unique project dicts
    for item in all_projects:
        u = item.get('url') if isinstance(item, dict) else item
        if u and u not in seen:
            seen.add(u)
            # normalize to dict form
            if isinstance(item, dict):
                projects.append(item)
            else:
                projects.append({'url': u, 'meta': {}})

    print(f'Found {len(projects)} unique project links.')

    rows_out = [] # list to store output rows
    fecha_info = datetime.now().strftime('%d/%m/%Y %H:%M:%S') # current timestamp to record when data was fetched
    for idx, proj_item in enumerate(projects, 1):
        proj_url = proj_item.get('url')
        meta = proj_item.get('meta', {})
        log(f'Processing ({idx}/{len(projects)}): {proj_url}')
        try:
            r = session.get(proj_url, timeout=30) # Fetch the project's main page
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'lxml') # Parse HTML
            has_recursos, recursos_url = check_recursos_tab_from_soup(soup) # check for "Recursos Administrativos" tab

            a_eval = soup.find('a', string=lambda s: s and 'Expediente de Evaluación' in s) # find "Expediente de Evaluación de Impacto Ambiental" tab link
            eval_url = None
            if a_eval and a_eval.get('href'):
                eval_url = urljoin(BASE, a_eval['href'])
            else:
                a_eval2 = soup.find('a', href=lambda h: h and 'expedientesEvaluacion' in h)
                if a_eval2:
                    eval_url = urljoin(BASE, a_eval2['href'])

            if not eval_url:
                print(' - No se encontró pestaña de Expediente de Evaluación; marcando sin observaciones.')
                # populate metadata fields from AJAX response if available
                nombre = meta.get('EXPEDIENTE_NOMBRE') or ''
                tipo_present = meta.get('WORKFLOW_DESCRIPCION') or meta.get('WORKFLOW') or ''
                region = meta.get('REGION_NOMBRE') or ''
                comuna = meta.get('COMUNA_NOMBRE') or ''
                tipo_proy = meta.get('TIPO_PROYECTO') or ''
                razon_ingreso = meta.get('RAZON_INGRESO') or ''
                titular = meta.get('TITULAR') or ''
                inversion = meta.get('INVERSION_MM_FORMAT') or meta.get('INVERSION_MM') or ''
                fecha_pres = meta.get('FECHA_PRESENTACION_FORMAT') or meta.get('FECHA_PRESENTACION') or ''
                dias_legales = meta.get('DIAS_LEGALES') or ''
                estado = meta.get('ESTADO_PROYECTO') or meta.get('ESTADO') or ''
                anio_present = ''
                try:
                    if fecha_pres:
                        anio_present = fecha_pres.strip().split('/')[-1]
                except Exception:
                    anio_present = ''

                expediente_id = extract_expediente_id_from_url(proj_url)
                rows_out.append({
                    'ID Expediente': expediente_id,
                    'URL Proyecto (Participación ciudadana)': proj_url,
                    'Nombre del Proyecto': nombre,
                    'Tipo de Presentación': tipo_present,
                    'Región': region,
                    'Comuna': comuna,
                    'Tipo de Proyecto': tipo_proy,
                    'Razón de Ingreso': razon_ingreso,
                    'Titular': titular,
                    'Inversión (MMU$)': inversion,
                    'Fecha Presentación Fecha de Ingreso': fecha_pres,
                    'Año Presentación': anio_present,
                    'Días Legales Transcurridos': dias_legales,
                    'Estado del Proyecto': estado,
                    'Fecha Información': fecha_info,
                    'Recursos Administrativos': 'Sí' if has_recursos else 'No',
                    'Existe ICE': 'No',
                    'URL ICE original': '',
                    'URL ICE local': '',
                    'Participación Ciudadana': 'No',
                    '# Observaciones': 0,
                    'Posee Observaciones': 'No'
                })
                continue

            r2 = session.get(eval_url, timeout=30) # Fetch "Expediente de Evaluación Ambiental" page
            r2.raise_for_status()
            eval_soup = BeautifulSoup(r2.text, 'lxml')

            # Detect presence of "Participación Ciudadana" (PAC) button/link
            # Only mark as "Sí" if the specific PAC button exists
            has_pac = False
            try:
                # Check for the specific PAC button ID that indicates active participation
                if eval_soup.find('button', id='btn_actividades_de_pac_'):
                    has_pac = True
                elif eval_soup.find('button', id='btn_actividades_de_pac'):
                    has_pac = True
                # Also check for onclick handlers with xhr_documentos_pac
                elif eval_soup.find('button', attrs={'onclick': lambda v: v and 'xhr_documentos_pac' in v}):
                    has_pac = True
            except Exception:
                has_pac = False

            # Extract expediente ID from project URL for direct AJAX access
            expediente_id = extract_expediente_id_from_url(proj_url)
            
            # Extract ICE document URL from evaluation page
            ice_exists, ice_url = extract_ice_url_from_eval_html(r2.text, session=session, expediente_id=expediente_id)

            # Detect PAC (Participación Ciudadana) endpoint in onclick handlers or links
            pac_url = None
            for tag in eval_soup.find_all(attrs={'onclick': True}):
                v = tag.get('onclick') or ''
                m = re.search(r"(/expediente/xhr_documentos_pac\.php\?[^'\")]+)", v)
                if m:
                    pac_url = urljoin(BASE, m.group(1).replace('&amp;', '&'))
                    break
            if not pac_url:
                a_pac = eval_soup.find('a', href=lambda h: h and 'xhr_documentos_pac.php' in h)
                if a_pac and a_pac.get('href'):
                    pac_url = urljoin(BASE, a_pac['href'])

            pac_html = None
            if pac_url:
                try:
                    rp = session.get(pac_url, timeout=30) # Fetch "Participación Ciudadana" documents page
                    rp.raise_for_status()
                    pac_html = rp.text
                except Exception as e:
                    print(' - error fetching PAC content', e)

            # If pac_html not fetched, the evaluation page itself may contain the table
            source_html = pac_html or r2.text

            # Prefer PAC-specific extractor (handles tabla-dinamica_pac), fallback to old extractor
            docs = extract_documents_from_pac_html(source_html)
            if not docs:
                docs = extract_documents_from_evaluacion_html(source_html)
            if docs:
                # Extract common project metadata once
                nombre = meta.get('EXPEDIENTE_NOMBRE') or ''
                tipo_present = meta.get('WORKFLOW_DESCRIPCION') or meta.get('WORKFLOW') or ''
                region = meta.get('REGION_NOMBRE') or ''
                comuna = meta.get('COMUNA_NOMBRE') or ''
                tipo_proy = meta.get('TIPO_PROYECTO') or ''
                razon_ingreso = meta.get('RAZON_INGRESO') or ''
                titular = meta.get('TITULAR') or ''
                inversion = meta.get('INVERSION_MM_FORMAT') or meta.get('INVERSION_MM') or ''
                fecha_pres = meta.get('FECHA_PRESENTACION_FORMAT') or meta.get('FECHA_PRESENTACION') or ''
                dias_legales = meta.get('DIAS_LEGALES') or ''
                estado = meta.get('ESTADO_PROYECTO') or meta.get('ESTADO') or ''
                anio_present = ''
                try:
                    if fecha_pres:
                        anio_present = fecha_pres.strip().split('/')[-1]
                except Exception:
                    anio_present = ''

                expediente_id = extract_expediente_id_from_url(proj_url)
                
                # Prepare project data
                project_data = {
                    'ID Expediente': expediente_id,
                    'URL Proyecto (Participación ciudadana)': proj_url,
                    'Nombre del Proyecto': nombre,
                    'Tipo de Presentación': tipo_present,
                    'Región': region,
                    'Comuna': comuna,
                    'Tipo de Proyecto': tipo_proy,
                    'Razón de Ingreso': razon_ingreso,
                    'Titular': titular,
                    'Inversión (MMU$)': inversion,
                    'Fecha Presentación Fecha de Ingreso': fecha_pres,
                    'Año Presentación': anio_present,
                    'Días Legales Transcurridos': dias_legales,
                    'Estado del Proyecto': estado,
                    'Fecha Información': fecha_info,
                    'Recursos Administrativos': 'Sí' if has_recursos else 'No',
                    'Existe ICE': 'Sí' if ice_exists else 'No',
                    'URL ICE original': ice_url,
                    'URL ICE local': '',
                    'Participación Ciudadana': 'Sí' if has_pac else 'No',
                    '# Observaciones': len(docs),
                    'Posee Observaciones': 'Sí'
                }
                
                # Check for changes in incremental mode
                if incremental and expediente_id in existing_proyectos:
                    existing = existing_proyectos[expediente_id]
                    changes = []
                    
                    # Compare ALL fields except ID and local URLs (which are keys or generated)
                    fields_to_exclude = ['ID Expediente', 'URL ICE local']
                    
                    for field in project_data.keys():
                        if field not in fields_to_exclude:
                            old_val = str(existing.get(field, ''))
                            new_val = str(project_data.get(field, ''))
                            if old_val != new_val:
                                changes.append(f"  - {field}: '{old_val}' → '{new_val}'")
                    
                    if changes:
                        change_log.append(f"\n[PROYECTO ACTUALIZADO] {expediente_id} - {nombre}\n")
                        change_log.extend([c + '\n' for c in changes])
                        log(f'  🔄 Proyecto actualizado: {expediente_id} ({len(changes)} cambios)')
                    else:
                        print(f'  ✓ Proyecto sin cambios: {expediente_id}')
                    
                    # Keep existing URL ICE local if present
                    if existing.get('URL ICE local'):
                        project_data['URL ICE local'] = existing['URL ICE local']
                
                elif incremental:
                    change_log.append(f"\n[PROYECTO NUEVO] {expediente_id} - {nombre}\n")
                    print(f'  ✨ Nuevo proyecto: {expediente_id}')
                
                # Add project row
                rows_out.append(project_data)
                
                # Add multiple rows to observations table (one per document)
                for d in docs: # iterate over the project's observation documents
                    obs_data = {
                        'ID Expediente': expediente_id,
                        'URL Proyecto': proj_url,
                        'Nombre del Proyecto': nombre,
                        'Año Presentación': anio_present,
                        'Tipo de Remitente': d.get('Remitido Por',''),
                        'Remitente': d.get('Remitido Por',''),
                        'Destinatario': d.get('Destinado A',''),
                        'Fecha': d.get('Fecha',''),
                        'URL documento original': d.get('DocURL',''),
                        'URL documento descarga': ''  # Will be populated after download/upload
                    }
                    
                    # Check for changes in incremental mode for observations
                    if incremental:
                        # Create unique key for observation (expediente + original URL)
                        obs_key = f"{expediente_id}|{d.get('DocURL','')}"
                        
                        if obs_key in existing_observaciones:
                            existing_obs = existing_observaciones[obs_key]
                            obs_changes = []
                            
                            # Compare ALL fields except URL documento descarga (generated)
                            fields_to_exclude_obs = ['URL documento descarga']
                            
                            for field in obs_data.keys():
                                if field not in fields_to_exclude_obs:
                                    old_val = str(existing_obs.get(field, ''))
                                    new_val = str(obs_data.get(field, ''))
                                    if old_val != new_val:
                                        obs_changes.append(f"    - {field}: '{old_val}' → '{new_val}'")
                            
                            if obs_changes:
                                doc_url_short = d.get('DocURL','')[:80] + '...' if len(d.get('DocURL','')) > 80 else d.get('DocURL','')
                                change_log.append(f"\n  [OBSERVACIÓN ACTUALIZADA] {expediente_id} - Documento: {doc_url_short}\n")
                                change_log.extend([c + '\n' for c in obs_changes])
                            
                            # Keep existing URL documento descarga if present
                            if existing_obs.get('URL documento descarga'):
                                obs_data['URL documento descarga'] = existing_obs['URL documento descarga']
                        else:
                            # New observation
                            doc_url_short = d.get('DocURL','')[:80] + '...' if len(d.get('DocURL','')) > 80 else d.get('DocURL','')
                            change_log.append(f"\n  [OBSERVACIÓN NUEVA] {expediente_id} - Documento: {doc_url_short}\n")
                    
                    rows_observaciones.append(obs_data)
            
            else:
                # No documents found in evaluation/PAC — still record project metadata
                nombre = meta.get('EXPEDIENTE_NOMBRE') or ''
                tipo_present = meta.get('WORKFLOW_DESCRIPCION') or meta.get('WORKFLOW') or ''
                region = meta.get('REGION_NOMBRE') or ''
                comuna = meta.get('COMUNA_NOMBRE') or ''
                tipo_proy = meta.get('TIPO_PROYECTO') or ''
                razon_ingreso = meta.get('RAZON_INGRESO') or ''
                titular = meta.get('TITULAR') or ''
                inversion = meta.get('INVERSION_MM_FORMAT') or meta.get('INVERSION_MM') or ''
                fecha_pres = meta.get('FECHA_PRESENTACION_FORMAT') or meta.get('FECHA_PRESENTACION') or ''
                dias_legales = meta.get('DIAS_LEGALES') or ''
                estado = meta.get('ESTADO_PROYECTO') or meta.get('ESTADO') or ''
                anio_present = ''
                try:
                    if fecha_pres:
                        anio_present = fecha_pres.strip().split('/')[-1]
                except Exception:
                    anio_present = ''

                expediente_id = extract_expediente_id_from_url(proj_url)
                rows_out.append({
                    'ID Expediente': expediente_id,
                    'URL Proyecto (Participación ciudadana)': proj_url,
                    'Nombre del Proyecto': nombre,
                    'Tipo de Presentación': tipo_present,
                    'Región': region,
                    'Comuna': comuna,
                    'Tipo de Proyecto': tipo_proy,
                    'Razón de Ingreso': razon_ingreso,
                    'Titular': titular,
                    'Inversión (MMU$)': inversion,
                    'Fecha Presentación Fecha de Ingreso': fecha_pres,
                    'Año Presentación': anio_present,
                    'Días Legales Transcurridos': dias_legales,
                    'Estado del Proyecto': estado,
                    'Fecha Información': fecha_info,
                    'Recursos Administrativos': 'Sí' if has_recursos else 'No',
                    'Existe ICE': 'Sí' if ice_exists else 'No',
                    'URL ICE original': ice_url,
                    'URL ICE local': '',
                    'Participación Ciudadana': 'Sí' if has_pac else 'No',
                    '# Observaciones': 0,
                    'Posee Observaciones': 'No'
                })
            
            # Extract expediente documents for ALL projects (regardless of PAC documents)
            log(f'\n  📄 Extrayendo documentos de expediente para {expediente_id}...')
            try:
                exp_docs = get_expediente_documents(expediente_id, session)
                
                if exp_docs:
                    log(f'    ✓ Se extraerán {len(exp_docs)} documentos de expediente')
                else:
                    log(f'    ⚠ No se encontraron documentos de expediente para este proyecto')
                
                if exp_docs:
                    # Add multiple rows to expediente table (one per document)
                    for exp_doc in exp_docs:
                        exp_data = {
                            'ID Expediente': expediente_id,
                            'URL Proyecto': proj_url,
                            'Nombre del Proyecto': nombre,
                            'Año Presentación': anio_present,
                            'N°': exp_doc.get('N°', ''),
                            'Folio': exp_doc.get('Folio', ''),
                            'Remitido por': exp_doc.get('Remitido por', ''),
                            'Destinatario': exp_doc.get('Destinatario', ''),
                            'Fecha de generación / Fecha de Of. Partes': exp_doc.get('Fecha', ''),
                            'URL Documento': exp_doc.get('URL Documento', ''),
                            'URL documento descarga': ''  # Will be populated after download/upload
                        }
                        
                        # Check for changes in incremental mode for expediente
                        if incremental:
                            # Create unique key for expediente document (expediente + original URL)
                            exp_key = f"{expediente_id}|{exp_doc.get('URL Documento', '')}"
                            
                            if exp_key in existing_expediente:
                                existing_exp = existing_expediente[exp_key]
                                exp_changes = []
                                
                                # Compare ALL fields except URL documento descarga (generated)
                                fields_to_exclude_exp = ['URL documento descarga']
                                
                                for field in exp_data.keys():
                                    if field not in fields_to_exclude_exp:
                                        old_val = str(existing_exp.get(field, ''))
                                        new_val = str(exp_data.get(field, ''))
                                        if old_val != new_val:
                                            exp_changes.append(f"    - {field}: '{old_val}' → '{new_val}'")
                                
                                if exp_changes:
                                    doc_url_short = exp_doc.get('URL Documento', '')[:80] + '...' if len(exp_doc.get('URL Documento', '')) > 80 else exp_doc.get('URL Documento', '')
                                    change_log.append(f"\n  [EXPEDIENTE ACTUALIZADO] {expediente_id} - Documento: {doc_url_short}\n")
                                    change_log.extend([c + '\n' for c in exp_changes])
                                
                                # Keep existing URL documento descarga if present
                                if existing_exp.get('URL documento descarga'):
                                    exp_data['URL documento descarga'] = existing_exp['URL documento descarga']
                            else:
                                # New expediente document
                                doc_url_short = exp_doc.get('URL Documento', '')[:80] + '...' if len(exp_doc.get('URL Documento', '')) > 80 else exp_doc.get('URL Documento', '')
                                change_log.append(f"\n  [EXPEDIENTE NUEVO] {expediente_id} - Documento: {doc_url_short}\n")
                        
                        rows_expediente.append(exp_data)
                else:
                    log(f'  ℹ No se encontraron documentos de expediente para {expediente_id}')
            
            except Exception as e:
                log(f'  ⚠ Error extrayendo documentos de expediente: {e}')

        except Exception as e:
            print(f'Error procesando {proj_url}: {e}')

    # Create three DataFrames
    df_proyectos = pd.DataFrame(rows_out)
    df_observaciones = pd.DataFrame(rows_observaciones)
    df_expediente = pd.DataFrame(rows_expediente)
    
    print(f'\nDataFrames created:')
    print(f'  - Proyectos: {len(df_proyectos)} rows')
    print(f'  - Observaciones: {len(df_observaciones)} rows')
    print(f'  - Expediente: {len(df_expediente)} rows')
    print(f'  - Observaciones: {len(df_observaciones)} rows')
    
    # Authenticate and get credentials for Drive operations
    print('\nAuthenticating with Google...')
    creds = None
    if os.path.exists('token.pickle'):
        with open('token.pickle', 'rb') as token:
            creds = pickle.load(token)
    
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists('credentials.json'):
                print('⚠ No se encontró credentials.json. No se descargarán documentos.')
            else: # Run the OAuth flow to get new credentials
                flow = InstalledAppFlow.from_client_secrets_file('credentials.json', SCOPES)
                creds = flow.run_local_server(port=0) # open a local server for OAuth
                with open('token.pickle', 'wb') as token:
                    pickle.dump(creds, token) # Save the credentials for next time
    
    # Download and upload HTML documents if we have credentials
    if creds and not df_observaciones.empty:
        log(f'\nDescargando y subiendo {len(df_observaciones)} documentos HTML...')
        
        # Create temporary directory for downloads
        temp_dir = 'temp_html_docs'
        os.makedirs(temp_dir, exist_ok=True) # make sure temp dir exists
        
        uploaded_count = 0
        for idx, row in df_observaciones.iterrows(): # iterate over observation documents
            doc_url = row.get('URL documento original', '')
            if not doc_url:
                continue
            
            # Generate base filename from expediente ID and index
            expediente_id = row.get('ID Expediente', 'unknown')
            base_filename = f"{expediente_id}_obs_{idx}"
            
            # Download document with temporary extension
            temp_path = os.path.join(temp_dir, base_filename + '_temp') # temp file path without extension
            
            attempt = 0 # download/upload attempt counter
            final_temp_path = None # final path with correct extension
            while True:
                attempt += 1
                print(f'  [{idx+1}/{len(df_observaciones)}] Descargando documento... intento {attempt}')
                
                # Try to download if we don't have the file yet
                if final_temp_path is None or not os.path.exists(final_temp_path):
                    success, extension = download_document(doc_url, temp_path, session)
                    if not success:
                        # Remove any partial file and retry after backoff
                        try:
                            if os.path.exists(temp_path):
                                os.remove(temp_path)
                        except:
                            pass
                        backoff = min(60, 3 * (2 ** (attempt - 1)))
                        print(f"    - Error descargando, reintentando en {backoff}s...")
                        try:
                            time.sleep(backoff)
                        except KeyboardInterrupt:
                            print('    - Interrumpido por usuario durante reintentos. Saltando archivo.')
                            break
                        continue
                    
                    # Rename file with correct extension
                    final_filename = base_filename + extension
                    final_temp_path = os.path.join(temp_dir, final_filename) # final file path with extension

                    try:
                        os.replace(temp_path, final_temp_path)
                    except Exception as rename_error:
                        print(f'    - Advertencia renombrando temporal: {rename_error}. Se mantiene ruta temporal con extensión lógica.')
                        final_temp_path = temp_path

                    print(f'    - Tipo detectado: {extension[1:].upper()}')
                
                # Try to upload to Google Drive
                # In incremental mode, check if file already exists in existing data
                skip_upload = False
                if incremental:
                    # Use same key format as comparison: expediente_id + URL original
                    obs_key = f"{expediente_id}|{row.get('URL documento original', '')}"
                    if obs_key in existing_observaciones:
                        existing_url = existing_observaciones[obs_key].get('URL documento descarga', '')
                        if existing_url and 'drive.google.com' in str(existing_url):
                            # File already uploaded, reuse URL
                            drive_url = existing_url
                            skip_upload = True
                            print(f'    ✓ Usando archivo existente de Drive')
                
                if not skip_upload:
                    drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, DRIVE_FOLDER_ID, skip_if_exists=incremental)
                
                if drive_url:
                    df_observaciones.at[idx, 'URL documento descarga'] = drive_url
                    uploaded_count += 1
                    print(f'    ✓ Subido a Drive: {final_filename}')
                    
                    # Clean up temp file
                    try:
                        os.remove(final_temp_path)
                    except:
                        pass
                    break
                else:
                    # Upload failed, retry after backoff
                    backoff = min(60, 3 * (2 ** (attempt - 1)))
                    print(f"    - Error subiendo a Drive, reintentando en {backoff}s...")
                    try:
                        time.sleep(backoff)
                    except KeyboardInterrupt:
                        print('    - Interrumpido por usuario durante reintentos. Saltando archivo.')
                        # Clean up temp file before skipping
                        try:
                            if final_temp_path and os.path.exists(final_temp_path):
                                os.remove(final_temp_path)
                        except:
                            pass
                        break
        
        # Clean up temp directory
        try:
            os.rmdir(temp_dir)
        except:
            pass
        
        log(f'\n✓ Documentos de observaciones subidos exitosamente: {uploaded_count}/{len(df_observaciones)}')
    
    # Download and upload ICE documents if we have credentials
    if creds and not df_proyectos.empty:
        # Filter projects that have ICE documents
        proyectos_con_ice = df_proyectos[df_proyectos['URL ICE original'].notna() & (df_proyectos['URL ICE original'] != '')]
        
        if len(proyectos_con_ice) > 0:
            log(f'\nDescargando y subiendo {len(proyectos_con_ice)} documentos ICE...')
            
            # Create temporary directory for downloads
            temp_dir = 'temp_ice_docs'
            os.makedirs(temp_dir, exist_ok=True)
            
            ice_uploaded_count = 0
            for idx, row in proyectos_con_ice.iterrows(): # iterate over projects with ICE documents
                ice_url = row.get('URL ICE original', '')
                if not ice_url:
                    continue
                
                # Generate base filename from expediente ID
                expediente_id = row.get('ID Expediente', 'unknown')
                base_filename = f"{expediente_id}_ICE"
                
                # Download document with temporary extension
                temp_path = os.path.join(temp_dir, base_filename + '_temp')
                
                attempt = 0
                final_temp_path = None
                while True:
                    attempt += 1
                    print(f'  [{ice_uploaded_count+1}/{len(proyectos_con_ice)}] Descargando ICE {expediente_id}... intento {attempt}') # iterate over ICE documents
                    
                    # Try to download if we don't have the file yet
                    if final_temp_path is None or not os.path.exists(final_temp_path):
                        success, extension = download_document(ice_url, temp_path, session)
                        if not success:
                            # Remove any partial file and retry after backoff
                            try:
                                if os.path.exists(temp_path):
                                    os.remove(temp_path)
                            except:
                                pass
                            backoff = min(60, 3 * (2 ** (attempt - 1)))
                            print(f"    - Error descargando ICE, reintentando en {backoff}s...")
                            try:
                                time.sleep(backoff)
                            except KeyboardInterrupt:
                                print('    - Interrumpido por usuario durante reintentos. Saltando ICE.')
                                break
                            continue
                        
                        # Rename file with correct extension
                        final_filename = base_filename + extension
                        final_temp_path = os.path.join(temp_dir, final_filename)

                        try:
                            os.replace(temp_path, final_temp_path)
                        except Exception as rename_error:
                            print(f'    - Advertencia renombrando temporal: {rename_error}. Se mantiene ruta temporal con extensión lógica.')
                            final_temp_path = temp_path

                        print(f'    - Tipo detectado: {extension[1:].upper()}')
                    
                    # Try to upload to Google Drive
                    # Check if ICE already uploaded in incremental mode
                    skip_upload = False
                    if incremental and expediente_id in existing_proyectos:
                        existing_ice_url = existing_proyectos[expediente_id].get('URL ICE local', '')
                        if existing_ice_url and 'drive.google.com' in str(existing_ice_url):
                            drive_url = existing_ice_url
                            skip_upload = True
                            print(f'    ✓ Usando ICE existente de Drive')
                    
                    if not skip_upload:
                        drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, DRIVE_ICE_FOLDER_ID, skip_if_exists=incremental)
                    if drive_url:
                        df_proyectos.at[idx, 'URL ICE local'] = drive_url
                        ice_uploaded_count += 1
                        print(f'    ✓ Subido a Drive: {final_filename}')
                        
                        # Clean up temp file
                        try:
                            os.remove(final_temp_path)
                        except:
                            pass
                        break
                    else:
                        # Upload failed, retry after backoff
                        backoff = min(60, 3 * (2 ** (attempt - 1)))
                        print(f"    - Error subiendo a Drive, reintentando en {backoff}s...")
                        try:
                            time.sleep(backoff)
                        except KeyboardInterrupt:
                            print('    - Interrumpido por usuario durante reintentos. Saltando ICE.')
                            # Clean up temp file before skipping
                            try:
                                if final_temp_path and os.path.exists(final_temp_path):
                                    os.remove(final_temp_path)
                            except:
                                pass
                            break
            
            # Clean up temp directory
            try:
                os.rmdir(temp_dir)
            except:
                pass
            
            log(f'\n✓ Documentos ICE subidos exitosamente: {ice_uploaded_count}/{len(proyectos_con_ice)}')
    
    # Download and upload Expediente documents if we have credentials
    if creds and not df_expediente.empty:
        log(f'\nDescargando y subiendo {len(df_expediente)} documentos de expediente...')
        
        # Create temporary directory for downloads
        temp_dir = 'temp_expediente_docs'
        os.makedirs(temp_dir, exist_ok=True)
        
        expediente_uploaded_count = 0
        for idx, row in df_expediente.iterrows():
            doc_url = row.get('URL Documento', '')
            if not doc_url:
                continue
            
            # Generate base filename from expediente ID and folio
            expediente_id = row.get('ID Expediente', 'unknown')
            folio = row.get('Folio', 'sin_folio')
            # Clean folio for filename (remove special characters)
            folio_clean = ''.join(c if c.isalnum() else '_' for c in str(folio))
            base_filename = f"{expediente_id}_exp_{folio_clean}_{idx}"
            
            # Download document with temporary extension
            temp_path = os.path.join(temp_dir, base_filename + '_temp')
            
            attempt = 0
            final_temp_path = None
            while True:
                attempt += 1
                print(f'  [{idx+1}/{len(df_expediente)}] Descargando documento expediente... intento {attempt}')
                
                # Try to download if we don't have the file yet
                if final_temp_path is None or not os.path.exists(final_temp_path):
                    success, extension = download_document(doc_url, temp_path, session)
                    if not success:
                        # Remove any partial file and retry after backoff
                        try:
                            if os.path.exists(temp_path):
                                os.remove(temp_path)
                        except:
                            pass
                        backoff = min(60, 3 * (2 ** (attempt - 1)))
                        print(f"    - Error descargando, reintentando en {backoff}s...")
                        try:
                            time.sleep(backoff)
                        except KeyboardInterrupt:
                            print('    - Interrumpido por usuario durante reintentos. Saltando archivo.')
                            break
                        continue
                    
                    # Rename file with correct extension
                    final_filename = base_filename + extension
                    final_temp_path = os.path.join(temp_dir, final_filename)

                    try:
                        os.replace(temp_path, final_temp_path)
                    except Exception as rename_error:
                        print(f'    - Advertencia renombrando temporal: {rename_error}. Se mantiene ruta temporal con extensión lógica.')
                        final_temp_path = temp_path

                    print(f'    - Tipo detectado: {extension[1:].upper()}')
                
                # Try to upload to Google Drive
                # In incremental mode, check if file already exists in existing data
                skip_upload = False
                if incremental:
                    exp_key = f"{expediente_id}|{row.get('URL Documento', '')}"
                    if exp_key in existing_expediente:
                        existing_url = existing_expediente[exp_key].get('URL documento descarga', '')
                        if existing_url and 'drive.google.com' in str(existing_url):
                            drive_url = existing_url
                            skip_upload = True
                            print(f'    ✓ Usando archivo existente de Drive')
                
                if not skip_upload:
                    drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, DRIVE_EXPEDIENTE_FOLDER_ID, skip_if_exists=incremental)
                
                if drive_url:
                    df_expediente.at[idx, 'URL documento descarga'] = drive_url
                    expediente_uploaded_count += 1
                    print(f'    ✓ Subido a Drive: {final_filename}')
                    
                    # Clean up temp file
                    try:
                        os.remove(final_temp_path)
                    except:
                        pass
                    break
                else:
                    # Upload failed, retry after backoff
                    backoff = min(60, 3 * (2 ** (attempt - 1)))
                    print(f"    - Error subiendo a Drive, reintentando en {backoff}s...")
                    try:
                        time.sleep(backoff)
                    except KeyboardInterrupt:
                        print('    - Interrumpido por usuario durante reintentos. Saltando archivo.')
                        # Clean up temp file before skipping
                        try:
                            if final_temp_path and os.path.exists(final_temp_path):
                                os.remove(final_temp_path)
                        except:
                            pass
                        break
        
        # Clean up temp directory
        try:
            os.rmdir(temp_dir)
        except:
            pass
        
        log(f'\n✓ Documentos de expediente subidos exitosamente: {expediente_uploaded_count}/{len(df_expediente)}')
    
    # Save Excel file locally FIRST (always)
    print(f'\nGuardando archivo Excel local: {out_xlsx}')
    try:
        with pd.ExcelWriter(out_xlsx, engine='openpyxl') as writer:
            df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
            df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
            df_expediente.to_excel(writer, sheet_name='Archivos Expediente', index=False)
        print(f'✓ Excel guardado: {out_xlsx}')
        excel_saved = True
    except PermissionError:
        alt_filename = f'seia_observaciones_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'
        print(f'\n⚠ No se puede sobrescribir {out_xlsx} (archivo está abierto)')
        print(f'Guardando como: {alt_filename}')
        with pd.ExcelWriter(alt_filename, engine='openpyxl') as writer:
            df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
            df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
            df_expediente.to_excel(writer, sheet_name='Archivos Expediente', index=False)
        print(f'✓ Excel guardado: {alt_filename}')
        out_xlsx = alt_filename  # Update filename for later use
        excel_saved = True
    except Exception as e:
        print(f'✗ Error guardando Excel: {e}')
        excel_saved = False
    
    # Now try to update Google Sheets (optional, doesn't block if fails)
    print('\nActualizando Google Sheets...')
    try:
        gc = authenticate_google_sheets()
        spreadsheet = gc.open_by_key(SPREADSHEET_ID)
        print(f'  ✓ Spreadsheet abierto: {spreadsheet.title}')
        
        # Update Proyectos sheet
        print('  - Actualizando hoja "Proyectos"...')
        try:
            worksheet_proyectos = spreadsheet.worksheet('Proyectos')
        except gspread.exceptions.WorksheetNotFound:
            print('    (Creando hoja "Proyectos"...)')
            worksheet_proyectos = spreadsheet.add_worksheet(title='Proyectos', rows=1000, cols=30)
        
        worksheet_proyectos.clear()
        proyectos_data = [df_proyectos.columns.tolist()] + df_proyectos.fillna('').astype(str).values.tolist()
        worksheet_proyectos.update(values=proyectos_data, range_name='A1')
        print(f'    ✓ {len(df_proyectos)} filas actualizadas')
        
        # Update Observaciones sheet
        print('  - Actualizando hoja "Observaciones"...')
        try:
            worksheet_observaciones = spreadsheet.worksheet('Observaciones')
        except gspread.exceptions.WorksheetNotFound:
            print('    (Creando hoja "Observaciones"...)')
            worksheet_observaciones = spreadsheet.add_worksheet(title='Observaciones', rows=1000, cols=15)
        
        worksheet_observaciones.clear()
        observaciones_data = [df_observaciones.columns.tolist()] + df_observaciones.fillna('').astype(str).values.tolist()
        worksheet_observaciones.update(values=observaciones_data, range_name='A1')
        print(f'    ✓ {len(df_observaciones)} filas actualizadas')
        
        # Update Expediente sheet
        print('  - Actualizando hoja "Archivos Expediente de Evaluación de Impacto Ambiental"...')
        try:
            worksheet_expediente = spreadsheet.worksheet('Archivos Expediente de Evaluación de Impacto Ambiental')
        except gspread.exceptions.WorksheetNotFound:
            print('    (Creando hoja "Archivos Expediente de Evaluación de Impacto Ambiental"...)')
            worksheet_expediente = spreadsheet.add_worksheet(title='Archivos Expediente de Evaluación de Impacto Ambiental', rows=1000, cols=15)
        
        worksheet_expediente.clear()
        expediente_data = [df_expediente.columns.tolist()] + df_expediente.fillna('').astype(str).values.tolist()
        worksheet_expediente.update(values=expediente_data, range_name='A1')
        print(f'    ✓ {len(df_expediente)} filas actualizadas')
        
        print(f'\n✓ Google Sheet actualizado: {spreadsheet.url}')
        
    except Exception as e:
        print(f'\n⚠ Error actualizando Google Sheet: {e}')
        if 'This operation is not supported for this document' in str(e):
            print('  (El SPREADSHEET_ID no corresponde a una Google Sheet válida)')
        print('  El archivo Excel local ya fue guardado correctamente.')
    
    # Save change log if in incremental mode
    if incremental and change_log:
        log_filename = f'cambios_{datetime.now().strftime("%Y%m%d_%H%M%S")}.log'
        log_path = os.path.join(os.getcwd(), log_filename)
        
        # Count changes before adding summary
        new_projects = sum(1 for line in change_log if '[PROYECTO NUEVO]' in line)
        updated_projects = sum(1 for line in change_log if '[PROYECTO ACTUALIZADO]' in line)
        new_observations = sum(1 for line in change_log if '[OBSERVACIÓN NUEVA]' in line)
        updated_observations = sum(1 for line in change_log if '[OBSERVACIÓN ACTUALIZADA]' in line)
        new_expediente = sum(1 for line in change_log if '[EXPEDIENTE NUEVO]' in line)
        updated_expediente = sum(1 for line in change_log if '[EXPEDIENTE ACTUALIZADO]' in line)
        
        # Add summary at end
        change_log.append(f"\n{'='*60}\n")
        change_log.append(f"RESUMEN DE CAMBIOS\n")
        change_log.append(f"{'='*60}\n")
        change_log.append(f"Total proyectos en nueva versión: {len(df_proyectos)}\n")
        change_log.append(f"Total observaciones en nueva versión: {len(df_observaciones)}\n")
        change_log.append(f"Total documentos expediente en nueva versión: {len(df_expediente)}\n")
        change_log.append(f"Proyectos nuevos: {new_projects}\n")
        change_log.append(f"Proyectos actualizados: {updated_projects}\n")
        change_log.append(f"Observaciones nuevas: {new_observations}\n")
        change_log.append(f"Observaciones actualizadas: {updated_observations}\n")
        change_log.append(f"Documentos expediente nuevos: {new_expediente}\n")
        change_log.append(f"Documentos expediente actualizados: {updated_expediente}\n")
        change_log.append(f"Archivo actualizado: {out_xlsx}\n")
        
        with open(log_path, 'w', encoding='utf-8') as f:
            f.writelines(change_log)
        
        print(f'\n📝 Log de cambios guardado: {log_filename}')
        print(f'  - Proyectos nuevos: {new_projects}')
        print(f'  - Proyectos actualizados: {updated_projects}')
        print(f'  - Observaciones nuevas: {new_observations}')
        print(f'  - Observaciones actualizadas: {updated_observations}')
        print(f'  - Documentos expediente nuevos: {new_expediente}')
        print(f'  - Documentos expediente actualizados: {updated_expediente}')
    
    elif incremental:
        print('\n✓ No se detectaron cambios en modo incremental')
    
    # Analyze observations and ICE documents with OpenAI
    if skip_analysis:
        print('\n⚠ Análisis con OpenAI omitido (modo --mode scrape)')
        return
    
    if creds and OPENAI_API_KEY and not df_proyectos.empty:
        print('\n' + '='*60)
        print('ANÁLISIS DE OBSERVACIONES E ICE CON OPENAI')
        print('='*60)
        
        # Load existing analysis if in incremental mode
        existing_analysis = {}
        analysis_stats = {'reused': 0, 'new': 0, 'failed': 0}
        if incremental:
            # Find most recent JSON file
            json_files = sorted([f for f in os.listdir('.') if f.startswith('analisis_observaciones_') and f.endswith('.json')])
            if json_files:
                latest_json = json_files[-1]
                print(f'\n🔄 MODO INCREMENTAL: Cargando análisis existente de {latest_json}')
                try:
                    with open(latest_json, 'r', encoding='utf-8') as f:
                        prev_analysis = json.load(f)
                    
                    # Index by project_id -> observation URL
                    for proj in prev_analysis.get('projects', []):
                        proj_id = proj.get('id', '')
                        for obs in proj.get('observations', []):
                            obs_url = obs.get('URL_doc', '')
                            key = f"{proj_id}|{obs_url}"
                            existing_analysis[key] = obs
                    
                    print(f'  ✓ Cargados {len(existing_analysis)} análisis existentes')
                except Exception as e:
                    print(f'  ⚠ Error cargando análisis previo: {e}')
                    existing_analysis = {}
            else:
                print('\n⚠ Modo incremental solicitado pero no hay JSON previo')
                print('  Continuando en modo normal (analizará todos los documentos)')
        
        analysis_results = {
            'projects': []
        }
        # Accumulates new rows (ICE-embedded observations) to append to df_observaciones
        ice_new_rows_for_df = []
        # Tracks projects that had no PAC observations but gained them via ICE extraction
        ice_obs_upgraded_projects = set()
        
        # Create temp directory for downloads
        temp_analysis_dir = 'temp_analysis'
        os.makedirs(temp_analysis_dir, exist_ok=True)
        
        for proj_idx, proyecto in df_proyectos.iterrows():
            expediente_id = proyecto.get('ID Expediente', '')
            nombre_proyecto = proyecto.get('Nombre del Proyecto', '')
            url_proyecto = proyecto.get('URL Proyecto (Participación ciudadana)', '')
            
            print(f'\n[{proj_idx+1}/{len(df_proyectos)}] Analizando proyecto: {expediente_id}')
            
            # Get observations for this project
            obs_proyecto = df_observaciones[df_observaciones['ID Expediente'] == expediente_id]
            
            if obs_proyecto.empty:
                print(f'  - Sin observaciones en tabla de Participación Ciudadana para este proyecto')
            
            # Download and save ICE document if exists (keep file for OpenAI)
            ice_file_path = None
            ice_url = proyecto.get('URL ICE local', '')
            if ice_url:
                print(f'  - Descargando documento ICE...')
                file_id = extract_file_id_from_drive_url(ice_url)
                if file_id:
                    # Determine extension from URL
                    if 'ICE.pdf' in str(ice_url):
                        ice_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_ICE.pdf')
                    else:
                        ice_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_ICE.html')
                    
                    if download_file_from_drive(creds, file_id, ice_file_path):
                        ice_detected_type = detect_document_type_from_file(ice_file_path)
                        ice_file_path = normalize_local_document_path(ice_file_path, ice_detected_type)
                        file_size = os.path.getsize(ice_file_path)
                        print(f'    ✓ ICE descargado ({file_size} bytes)')
                    else:
                        print(f'    ⚠ Error descargando ICE')
                        ice_file_path = None
            else:
                print(f'  - No existe documento ICE')
            
            # Build list of expediente document refs — downloaded on demand during analysis
            expediente_files_for_analysis = []
            if creds and not df_expediente.empty:
                exp_proyecto = df_expediente[df_expediente['ID Expediente'] == expediente_id]
                if not exp_proyecto.empty:
                    log(f'  - {len(exp_proyecto)} documentos de expediente disponibles para análisis bajo demanda')
                    for exp_i, exp_row in exp_proyecto.iterrows():
                        exp_dl_url = exp_row.get('URL documento descarga', '')
                        if not exp_dl_url:
                            continue
                        folio = str(exp_row.get('Folio', '') or exp_row.get('N°', '') or exp_i)
                        exp_doc_name = f'Expediente_{expediente_id}_folio_{folio}'
                        expediente_files_for_analysis.append({'drive_url': exp_dl_url, 'name': exp_doc_name, 'idx': exp_i})
            
            # Analyze each observation
            observations_analysis = []
            
            for obs_idx, obs in obs_proyecto.iterrows():
                obs_url_descarga = obs.get('URL documento descarga', '')
                
                # Check if analysis already exists in incremental mode
                if incremental and existing_analysis:
                    obs_key = f"{expediente_id}|{obs_url_descarga}"
                    if obs_key in existing_analysis:
                        print(f'  - Observación {obs_idx}: ✓ Usando análisis existente')
                        observations_analysis.append(existing_analysis[obs_key])
                        analysis_stats['reused'] += 1
                        continue
                
                print(f'  - Analizando observación {obs_idx}...')
                
                if not obs_url_descarga:
                    observations_analysis.append({
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs.get('URL documento descarga', '')),
                        'content': 'Documento no descargado',
                        'answer_ice': 'No se pudo analizar (documento no descargado)',
                        'answer_ice_source': '',
                        'answer_expediente': 'No se pudo analizar (documento no descargado)',
                        'answer_expediente_source': ''
                    })
                    continue
                
                # Download observation document
                file_id = extract_file_id_from_drive_url(obs_url_descarga)
                if not file_id:
                    observations_analysis.append({
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs_url_descarga),
                        'content': 'Error: No se pudo extraer ID del documento',
                        'answer_ice': 'No se pudo analizar',
                        'answer_ice_source': '',
                        'answer_expediente': 'No se pudo analizar',
                        'answer_expediente_source': ''
                    })
                    continue
                
                # Determine extension from URL
                if '.pdf' in str(obs_url_descarga).lower():
                    obs_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_obs_{obs_idx}.pdf')
                else:
                    obs_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_obs_{obs_idx}.html')
                
                if download_file_from_drive(creds, file_id, obs_file_path):
                    detected_doc_type = detect_document_type_from_file(obs_file_path)
                    obs_file_path = normalize_local_document_path(obs_file_path, detected_doc_type)
                    file_size = os.path.getsize(obs_file_path)
                    print(f'    - Documento descargado ({file_size} bytes)')
                    if detected_doc_type in ('pdf', 'html'):
                        print(f'    - Tipo real detectado por firma: {detected_doc_type.upper()}')
                    
                    # Analyze with OpenAI using file paths
                    print(f'    - Analizando con OpenAI...')
                    observation_metadata = {
                        'sender': obs.get('Remitente', ''),
                        'addressee': obs.get('Destinatario', ''),
                        'date': obs.get('Fecha', '')
                    }
                    
                    analysis = analyze_observation_with_openai(
                        obs_file_path, ice_file_path, observation_metadata,
                        expediente_files=expediente_files_for_analysis,
                        creds=creds, temp_dir=temp_analysis_dir,
                        ice_drive_url=str(ice_url) if ice_url else ''
                    )
                    
                    observations_analysis.append({
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs_url_descarga),
                        'content': analysis['content'],
                        'answer_ice': analysis['answer_ice'],
                        'answer_ice_source': analysis.get('answer_ice_source', ''),
                        'answer_expediente': analysis['answer_expediente'],
                        'answer_expediente_source': analysis.get('answer_expediente_source', '')
                    })
                    
                    print(f'    ✓ Análisis completado')
                    analysis_stats['new'] += 1
                    
                    # Clean up observation file
                    try:
                        os.remove(obs_file_path)
                    except:
                        pass
                else:
                    observations_analysis.append({
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs_url_descarga),
                        'content': 'Error al descargar documento',
                        'answer_ice': 'No se pudo analizar',
                        'answer_ice_source': '',
                        'answer_expediente': 'No se pudo analizar',
                        'answer_expediente_source': ''
                    })
                    analysis_stats['failed'] += 1
            
            # Extract observations embedded in the ICE document itself
            if ice_file_path and os.path.exists(ice_file_path) and OPENAI_API_KEY:
                log(f'  - Buscando observaciones embebidas en el documento ICE...')
                ice_embedded_obs = extract_ice_observations_with_openai(
                    ice_file_path, expediente_id,
                    pac_observations=observations_analysis,
                    temp_dir=temp_analysis_dir
                )
                if ice_embedded_obs:
                    observations_analysis.extend(ice_embedded_obs)
                    log(f'    ✓ {len(ice_embedded_obs)} observaciones adicionales encontradas en ICE')
                    if obs_proyecto.empty:
                        ice_obs_upgraded_projects.add(str(expediente_id))
                    for ice_obs in ice_embedded_obs:
                        new_row = {col: '' for col in df_observaciones.columns}
                        new_row['ID Expediente'] = str(expediente_id)
                        new_row['URL Proyecto'] = str(url_proyecto)
                        new_row['Nombre del Proyecto'] = str(nombre_proyecto)
                        new_row['Remitente'] = ice_obs.get('sender', '')
                        new_row['Destinatario'] = ice_obs.get('addressee', '')
                        new_row['Fecha'] = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
                        new_row['URL documento original'] = str(proyecto.get('URL ICE original', ''))
                        new_row['URL documento descarga'] = str(ice_url)
                        new_row['Respuesta ICE'] = 'Sí'
                        new_row['Fuente Respuesta ICE'] = str(ice_url)
                        new_row['Respuesta Expediente'] = 'Sí' if ice_obs.get('answer_expediente_source', '') else 'No'
                        new_row['Fuente Respuesta Expediente'] = ice_obs.get('answer_expediente_source', '')
                        new_row['Fuente Observación'] = 'ICE'
                        ice_new_rows_for_df.append(new_row)
                else:
                    log(f'    - No se encontraron observaciones embebidas en el ICE')

            # Clean up ICE file after processing all observations for this project
            if ice_file_path:
                try:
                    os.remove(ice_file_path)
                except:
                    pass
            
            # Add project to results
            analysis_results['projects'].append({
                'id': str(expediente_id),
                'nombre': str(nombre_proyecto),
                'url': str(url_proyecto),
                'region': str(proyecto.get('Región', '')),
                'comuna': str(proyecto.get('Comuna', '')),
                'tipo_proyecto': str(proyecto.get('Tipo de Proyecto', '')),
                'fecha_presentacion_fecha_ingreso': str(proyecto.get('Fecha Presentación Fecha de Ingreso', '')),
                'titular': str(proyecto.get('Titular', '')),
                'estado': str(proyecto.get('Estado del Proyecto', '')),
                'tiene_ice': str(proyecto.get('Existe ICE', '')),
                'url_ice': str(proyecto.get('URL ICE local', '')),
                'observations': observations_analysis
            })
        
        # Clean up temp directory
        try:
            os.rmdir(temp_analysis_dir)
        except:
            pass
        
        # Update "Respuesta ICE", "Respuesta Expediente", "Fuente Respuesta ICE", "Fuente Respuesta Expediente", "Fuente Observación"
        if not df_observaciones.empty:
            respuesta_ice_map = {}
            fuente_ice_map = {}
            respuesta_exp_map = {}
            fuente_exp_map = {}
            for proj in analysis_results['projects']:
                proj_id = proj.get('id', '')
                for obs in proj.get('observations', []):
                    key = f"{proj_id}|{obs.get('URL_doc', '')}"
                    respuesta_ice_map[key] = has_ice_response(obs.get('answer_ice', ''))
                    fuente_ice_map[key] = obs.get('answer_ice_source', '')
                    respuesta_exp_map[key] = 'Sí' if obs.get('answer_expediente_source', '') else 'No'
                    fuente_exp_map[key] = obs.get('answer_expediente_source', '')
            # All rows already in df_observaciones come from the PAC table
            df_observaciones['Fuente Observación'] = 'Participación Ciudadana'
            df_observaciones['Respuesta ICE'] = df_observaciones.apply(
                lambda row: respuesta_ice_map.get(
                    f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", 'No'
                ), axis=1
            )
            df_observaciones['Fuente Respuesta ICE'] = df_observaciones.apply(
                lambda row: fuente_ice_map.get(
                    f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", ''
                ), axis=1
            )
            df_observaciones['Respuesta Expediente'] = df_observaciones.apply(
                lambda row: respuesta_exp_map.get(
                    f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", 'No'
                ), axis=1
            )
            df_observaciones['Fuente Respuesta Expediente'] = df_observaciones.apply(
                lambda row: fuente_exp_map.get(
                    f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", ''
                ), axis=1
            )
            # Append ICE-embedded observation rows (Respuesta/Fuente set directly — not via map)
            if ice_new_rows_for_df:
                new_ice_df = pd.DataFrame(ice_new_rows_for_df)
                # Align columns with df_observaciones (add missing cols as empty)
                for col in df_observaciones.columns:
                    if col not in new_ice_df.columns:
                        new_ice_df[col] = ''
                new_ice_df = new_ice_df[df_observaciones.columns]
                df_observaciones = pd.concat([df_observaciones, new_ice_df], ignore_index=True)
                log(f'  ✓ {len(ice_new_rows_for_df)} observaciones embebidas en ICE agregadas a Observaciones')
            # Sort by ID Expediente so rows are grouped together
            df_observaciones = df_observaciones.sort_values(by='ID Expediente', kind='stable').reset_index(drop=True)
            # Update 'Posee Observaciones' in Proyectos for projects upgraded via ICE
            if ice_obs_upgraded_projects:
                mask = df_proyectos['ID Expediente'].astype(str).isin(ice_obs_upgraded_projects)
                df_proyectos.loc[mask, 'Posee Observaciones'] = 'Sí'
                log(f'  ✓ "Posee Observaciones" actualizado a "Sí" para {mask.sum()} proyecto(s) con observaciones encontradas en ICE')
                try:
                    with pd.ExcelWriter(out_xlsx, engine='openpyxl', mode='a', if_sheet_exists='replace') as writer:
                        df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
                    log(f'  ✓ Hoja "Proyectos" actualizada en Excel')
                except Exception as e:
                    log(f'  ⚠ Error actualizando hoja Proyectos en Excel: {e}')
                try:
                    gc_proj = authenticate_google_sheets()
                    ss_proj = gc_proj.open_by_key(SPREADSHEET_ID)
                    ws_proj = ss_proj.worksheet('Proyectos')
                    ws_proj.clear()
                    proj_data = [df_proyectos.columns.tolist()] + df_proyectos.fillna('').astype(str).values.tolist()
                    ws_proj.update(values=proj_data, range_name='A1')
                    log(f'  ✓ Google Sheets "Proyectos" actualizado')
                except Exception as e:
                    log(f'  ⚠ Error actualizando Google Sheets Proyectos: {e}')
            # Re-save Excel with Respuesta, Fuente Respuesta y Fuente Observación columns
            try:
                with pd.ExcelWriter(out_xlsx, engine='openpyxl', mode='a', if_sheet_exists='replace') as writer:
                    df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
                log(f'  ✓ Columnas "Respuesta", "Fuente Respuesta" y "Fuente Observación" agregadas al Excel ({out_xlsx})')
            except Exception as e:
                log(f'  ⚠ Error actualizando Excel con columnas de respuesta: {e}')
            # Update Google Sheets Observaciones sheet
            try:
                gc_resp = authenticate_google_sheets()
                ss_resp = gc_resp.open_by_key(SPREADSHEET_ID)
                ws_resp = ss_resp.worksheet('Observaciones')
                ws_resp.clear()
                obs_data_resp = [df_observaciones.columns.tolist()] + df_observaciones.fillna('').astype(str).values.tolist()
                ws_resp.update(values=obs_data_resp, range_name='A1')
                log(f'  ✓ Google Sheets "Observaciones" actualizado con columnas de respuesta')
            except Exception as e:
                log(f'  ⚠ Error actualizando Google Sheets con columnas de respuesta: {e}')
        
        # Save JSON to file
        json_filename = f'analisis_observaciones_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
        json_path = os.path.join(os.getcwd(), json_filename)
        
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(analysis_results, f, ensure_ascii=False, indent=2)
        
        print(f'\n✓ JSON generado: {json_filename}')
        
        # Show analysis statistics if incremental mode
        if incremental:
            print(f'\n📊 Estadísticas de análisis:')
            print(f'  - Análisis reutilizados: {analysis_stats["reused"]}')
            print(f'  - Análisis nuevos: {analysis_stats["new"]}')
            if analysis_stats['failed'] > 0:
                print(f'  - Fallos: {analysis_stats["failed"]}')
        
        # Upload JSON to Drive
        print(f'\nSubiendo JSON a Google Drive...')
        try:
            service = build('drive', 'v3', credentials=creds)
            
            file_metadata = {
                'name': json_filename,
                'parents': [DRIVE_JSON_FOLDER_ID]
            }
            
            media = MediaFileUpload(json_path, mimetype='application/json', resumable=True)
            
            file = service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id, webViewLink'
            ).execute()
            
            json_drive_url = file.get('webViewLink', '')
            print(f'✓ JSON subido a Drive: {json_drive_url}')
            
            # Clean up local JSON
            try:
                os.remove(json_path)
            except:
                pass
        
        except Exception as e:
            print(f'✗ Error subiendo JSON a Drive: {e}')
            print(f'  El archivo JSON se guardó localmente: {json_path}')
    
    elif not OPENAI_API_KEY:
        print('\n⚠ No se realizó análisis con OpenAI (falta API key)')
        print('  Crea un archivo .env con: OPENAI_API_KEY=tu_api_key')


def analyze_from_excel(excel_path, incremental=False):
    """
    Analiza observaciones desde un archivo Excel existente.
    Útil para re-analizar datos ya extraídos sin volver a hacer scraping.
    """
    if not OPENAI_API_KEY:
        print('Error: No se encontró OPENAI_API_KEY en el archivo .env')
        return
    
    print(f'Cargando datos desde {excel_path}...')
    
    # Check if Excel file exists locally
    if not os.path.exists(excel_path):
        print(f'⚠ Archivo {excel_path} no encontrado localmente')
        print('  Intentando descargar desde Google Sheets...')
        
        try:
            gc = authenticate_google_sheets()
            spreadsheet = gc.open_by_key(SPREADSHEET_ID)
            
            # Download Proyectos sheet
            worksheet_proyectos = spreadsheet.worksheet('Proyectos')
            proyectos_data = worksheet_proyectos.get_all_values()
            df_proyectos = pd.DataFrame(proyectos_data[1:], columns=proyectos_data[0])
            
            # Download Observaciones sheet
            worksheet_observaciones = spreadsheet.worksheet('Observaciones')
            observaciones_data = worksheet_observaciones.get_all_values()
            df_observaciones = pd.DataFrame(observaciones_data[1:], columns=observaciones_data[0])
            
            # Download Archivos Expediente sheet
            try:
                worksheet_expediente_af = spreadsheet.worksheet('Archivos Expediente de Evaluación de Impacto Ambiental')
                expediente_af_data = worksheet_expediente_af.get_all_values()
                df_expediente = pd.DataFrame(expediente_af_data[1:], columns=expediente_af_data[0])
            except Exception:
                df_expediente = pd.DataFrame()
            
            print(f'  ✓ Descargado desde Google Sheets: {len(df_proyectos)} proyectos, {len(df_observaciones)} observaciones, {len(df_expediente)} docs expediente')
            
            # Save locally for future use
            with pd.ExcelWriter(excel_path, engine='openpyxl') as writer:
                df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
                df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
                df_expediente.to_excel(writer, sheet_name='Archivos Expediente', index=False)
            print(f'  ✓ Guardado localmente: {excel_path}')
            
        except Exception as e:
            print(f'✗ Error descargando desde Google Sheets: {e}')
            print(f'  No se puede continuar sin datos.')
            return
    else:
        # Read Excel file normally
        try:
            df_proyectos = pd.read_excel(excel_path, sheet_name='Proyectos')
            df_observaciones = pd.read_excel(excel_path, sheet_name='Observaciones')
            try:
                df_expediente = pd.read_excel(excel_path, sheet_name='Archivos Expediente')
            except Exception:
                df_expediente = pd.DataFrame()
            print(f'✓ Cargados {len(df_proyectos)} proyectos, {len(df_observaciones)} observaciones y {len(df_expediente)} docs de expediente')
        except Exception as e:
            print(f'✗ Error leyendo Excel: {e}')
            return
    
    # Authenticate with Google for Drive access
    creds = None
    try:
        # Get credentials directly (similar to scrape mode)
        if os.path.exists('token.pickle'):
            with open('token.pickle', 'rb') as token:
                creds = pickle.load(token)
        
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not os.path.exists('credentials.json'):
                    print('⚠ No se encontró credentials.json. No se descargarán documentos.')
                    creds = None
                else:
                    flow = InstalledAppFlow.from_client_secrets_file('credentials.json', SCOPES)
                    creds = flow.run_local_server(port=0)
                    with open('token.pickle', 'wb') as token:
                        pickle.dump(creds, token)
        
        if creds:
            print('✓ Autenticado con Google Drive')
    except Exception as e:
        print(f'⚠ Error autenticando Google: {e}')
        print('  Continuando sin acceso a Drive (no se descargarán documentos)')
        creds = None
    
    print('\n' + '='*60)
    print('ANÁLISIS DE OBSERVACIONES E ICE CON OPENAI')
    print('='*60)
    
    # Load existing analysis only when running in incremental mode
    existing_analysis = {}
    analysis_stats = {'reused': 0, 'new': 0, 'failed': 0}
    if incremental:
        json_files = sorted([f for f in os.listdir('.') if f.startswith('analisis_observaciones_') and f.endswith('.json')])
        if json_files:
            latest_json = json_files[-1]
            print(f'\n🔄 MODO INCREMENTAL: Cargando análisis existente de {latest_json}')
            try:
                with open(latest_json, 'r', encoding='utf-8') as f:
                    prev_analysis = json.load(f)
                
                # Index by project_id -> observation URL
                for proj in prev_analysis.get('projects', []):
                    proj_id = proj.get('id', '')
                    for obs in proj.get('observations', []):
                        obs_url = obs.get('URL_doc', '')
                        key = f"{proj_id}|{obs_url}"
                        existing_analysis[key] = obs
                
                print(f'  ✓ Cargados {len(existing_analysis)} análisis existentes')
                print(f'  ℹ Solo se analizarán observaciones nuevas o sin análisis previo')
            except Exception as e:
                print(f'  ⚠ Error cargando análisis previo: {e}')
                existing_analysis = {}
        else:
            print('\n⚠ Modo incremental solicitado pero no hay JSON previo, se analizarán todas las observaciones')
    else:
        print('\nℹ Modo normal: se analizarán todas las observaciones (usa --incremental para reutilizar análisis previos)')
    
    analysis_results = {
        'projects': []
    }
    # Accumulates new rows (ICE-embedded observations) to append to df_observaciones
    ice_new_rows_for_df = []
    # Tracks projects that had no PAC observations but gained them via ICE extraction
    ice_obs_upgraded_projects = set()
    
    # Create temp directory for downloads
    temp_analysis_dir = 'temp_analysis'
    os.makedirs(temp_analysis_dir, exist_ok=True)
    
    for proj_idx, proyecto in df_proyectos.iterrows():
        expediente_id = proyecto.get('ID Expediente', '')
        nombre_proyecto = proyecto.get('Nombre del Proyecto', '')
        url_proyecto = proyecto.get('URL Proyecto (Participación ciudadana)', '')
        
        print(f'\n[{proj_idx+1}/{len(df_proyectos)}] Analizando proyecto: {expediente_id}')
        
        # Get observations for this project
        obs_proyecto = df_observaciones[df_observaciones['ID Expediente'] == expediente_id]
        
        if obs_proyecto.empty:
            print(f'  - Sin observaciones en tabla de Participación Ciudadana para este proyecto')
        
        # Download and save ICE document if exists (keep file for OpenAI)
        ice_file_path = None
        ice_url = proyecto.get('URL ICE local', '')
        if ice_url:
            print(f'  - Descargando documento ICE...')
            file_id = extract_file_id_from_drive_url(ice_url)
            if file_id:
                # Determine extension from URL
                if 'ICE.pdf' in str(ice_url):
                    ice_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_ICE.pdf')
                else:
                    ice_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_ICE.html')
                
                if download_file_from_drive(creds, file_id, ice_file_path):
                    ice_detected_type = detect_document_type_from_file(ice_file_path)
                    ice_file_path = normalize_local_document_path(ice_file_path, ice_detected_type)
                    file_size = os.path.getsize(ice_file_path)
                    print(f'    ✓ ICE descargado ({file_size} bytes)')
                else:
                    print(f'    ⚠ Error descargando ICE')
                    ice_file_path = None
        else:
            print(f'  - No existe documento ICE')
        
        # Build list of expediente document refs — downloaded on demand during analysis
        expediente_files_for_analysis = []
        if creds and not df_expediente.empty:
            exp_proyecto = df_expediente[df_expediente['ID Expediente'] == expediente_id]
            if not exp_proyecto.empty:
                print(f'  - {len(exp_proyecto)} documentos de expediente disponibles para análisis bajo demanda')
                for exp_i, exp_row in exp_proyecto.iterrows():
                    exp_dl_url = exp_row.get('URL documento descarga', '')
                    if not exp_dl_url:
                        continue
                    folio = str(exp_row.get('Folio', '') or exp_row.get('N°', '') or exp_i)
                    exp_doc_name = f'Expediente_{expediente_id}_folio_{folio}'
                    expediente_files_for_analysis.append({'drive_url': exp_dl_url, 'name': exp_doc_name, 'idx': exp_i})
        
        # Analyze each observation
        observations_analysis = []
        
        for obs_idx, obs in obs_proyecto.iterrows():
            obs_url_descarga = obs.get('URL documento descarga', '')
            
            # Check if analysis already exists
            if existing_analysis:
                obs_key = f"{expediente_id}|{obs_url_descarga}"
                if obs_key in existing_analysis:
                    print(f'  - Observación {obs_idx}: ✓ Usando análisis existente')
                    observations_analysis.append(existing_analysis[obs_key])
                    analysis_stats['reused'] += 1
                    continue
            
            print(f'  - Analizando observación {obs_idx}...')
            
            if not obs_url_descarga:
                observations_analysis.append({
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs.get('URL documento descarga', '')),
                    'content': 'Documento no descargado',
                    'answer_ice': 'No se pudo analizar (documento no descargado)',
                    'answer_ice_source': '',
                    'answer_expediente': 'No se pudo analizar (documento no descargado)',
                    'answer_expediente_source': ''
                })
                continue
            
            # Download observation document
            file_id = extract_file_id_from_drive_url(obs_url_descarga)
            if not file_id:
                observations_analysis.append({
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs_url_descarga),
                    'content': 'Error: No se pudo extraer ID del documento',
                    'answer_ice': 'No se pudo analizar',
                    'answer_ice_source': '',
                    'answer_expediente': 'No se pudo analizar',
                    'answer_expediente_source': ''
                })
                continue
            
            # Determine extension from URL
            if '.pdf' in str(obs_url_descarga).lower():
                obs_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_obs_{obs_idx}.pdf')
            else:
                obs_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_obs_{obs_idx}.html')
            
            if download_file_from_drive(creds, file_id, obs_file_path):
                detected_doc_type = detect_document_type_from_file(obs_file_path)
                obs_file_path = normalize_local_document_path(obs_file_path, detected_doc_type)
                file_size = os.path.getsize(obs_file_path)
                print(f'    - Documento descargado ({file_size} bytes)')
                if detected_doc_type in ('pdf', 'html'):
                    print(f'    - Tipo real detectado por firma: {detected_doc_type.upper()}')
                
                # Analyze with OpenAI using file paths
                print(f'    - Analizando con OpenAI...')
                observation_metadata = {
                    'sender': obs.get('Remitente', ''),
                    'addressee': obs.get('Destinatario', ''),
                    'date': obs.get('Fecha', '')
                }
                
                analysis = analyze_observation_with_openai(
                    obs_file_path, ice_file_path, observation_metadata,
                    expediente_files=expediente_files_for_analysis,
                    creds=creds, temp_dir=temp_analysis_dir,
                    ice_drive_url=str(ice_url)
                )
                
                observations_analysis.append({
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs_url_descarga),
                    'content': analysis['content'],
                    'answer_ice': analysis['answer_ice'],
                    'answer_ice_source': analysis.get('answer_ice_source', ''),
                    'answer_expediente': analysis['answer_expediente'],
                    'answer_expediente_source': analysis.get('answer_expediente_source', '')
                })
                
                print(f'    ✓ Análisis completado')
                analysis_stats['new'] += 1
                
                # Clean up observation file
                try:
                    os.remove(obs_file_path)
                except:
                    pass
            else:
                observations_analysis.append({
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs_url_descarga),
                    'content': 'Error al descargar documento',
                    'answer_ice': 'No se pudo analizar',
                    'answer_ice_source': '',
                    'answer_expediente': 'No se pudo analizar',
                    'answer_expediente_source': ''
                })
                analysis_stats['failed'] += 1
        
        # Extract observations embedded in the ICE document itself
        if ice_file_path and os.path.exists(ice_file_path) and OPENAI_API_KEY:
            print(f'  - Buscando observaciones embebidas en el documento ICE...')
            ice_embedded_obs = extract_ice_observations_with_openai(
                ice_file_path, expediente_id,
                pac_observations=observations_analysis,
                temp_dir=temp_analysis_dir
            )
            if ice_embedded_obs:
                observations_analysis.extend(ice_embedded_obs)
                print(f'    ✓ {len(ice_embedded_obs)} observaciones adicionales encontradas en ICE')
                if obs_proyecto.empty:
                    ice_obs_upgraded_projects.add(str(expediente_id))
                for ice_obs in ice_embedded_obs:
                    new_row = {col: '' for col in df_observaciones.columns}
                    new_row['ID Expediente'] = str(expediente_id)
                    new_row['URL Proyecto'] = str(url_proyecto)
                    new_row['Nombre del Proyecto'] = str(nombre_proyecto)
                    new_row['Remitente'] = ice_obs.get('sender', '')
                    new_row['Destinatario'] = ice_obs.get('addressee', '')
                    new_row['Fecha'] = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
                    new_row['URL documento original'] = str(proyecto.get('URL ICE original', ''))
                    new_row['URL documento descarga'] = str(ice_url)
                    new_row['Respuesta ICE'] = 'Sí'
                    new_row['Fuente Respuesta ICE'] = str(ice_url)
                    new_row['Respuesta Expediente'] = 'Sí' if ice_obs.get('answer_expediente_source', '') else 'No'
                    new_row['Fuente Respuesta Expediente'] = ice_obs.get('answer_expediente_source', '')
                    new_row['Fuente Observación'] = 'ICE'
                    ice_new_rows_for_df.append(new_row)
            else:
                print(f'    - No se encontraron observaciones embebidas en el ICE')

        # Clean up ICE file after processing all observations for this project
        if ice_file_path:
            try:
                os.remove(ice_file_path)
            except:
                pass
        
        # Add project to results
        analysis_results['projects'].append({
            'id': str(expediente_id),
            'nombre': str(nombre_proyecto),
            'url': str(url_proyecto),
            'region': str(proyecto.get('Región', '')),
            'comuna': str(proyecto.get('Comuna', '')),
            'tipo_proyecto': str(proyecto.get('Tipo de Proyecto', '')),
            'fecha_presentacion_fecha_ingreso': str(proyecto.get('Fecha Presentación Fecha de Ingreso', '')),
            'titular': str(proyecto.get('Titular', '')),
            'estado': str(proyecto.get('Estado del Proyecto', '')),
            'tiene_ice': str(proyecto.get('Existe ICE', '')),
            'url_ice': str(proyecto.get('URL ICE local', '')),
            'observations': observations_analysis
        })
    
    # Clean up temp directory
    try:
        os.rmdir(temp_analysis_dir)
    except:
        pass
    
    # Update "Respuesta ICE", "Respuesta Expediente", "Fuente Respuesta ICE", "Fuente Respuesta Expediente", "Fuente Observación"
    if not df_observaciones.empty:
        respuesta_ice_map = {}
        fuente_ice_map = {}
        respuesta_exp_map = {}
        fuente_exp_map = {}
        for proj in analysis_results['projects']:
            proj_id = proj.get('id', '')
            for obs in proj.get('observations', []):
                key = f"{proj_id}|{obs.get('URL_doc', '')}"
                respuesta_ice_map[key] = has_ice_response(obs.get('answer_ice', ''))
                fuente_ice_map[key] = obs.get('answer_ice_source', '')
                respuesta_exp_map[key] = 'Sí' if obs.get('answer_expediente_source', '') else 'No'
                fuente_exp_map[key] = obs.get('answer_expediente_source', '')
        # All rows already in df_observaciones come from the PAC table
        df_observaciones['Fuente Observación'] = 'Participación Ciudadana'
        df_observaciones['Respuesta ICE'] = df_observaciones.apply(
            lambda row: respuesta_ice_map.get(
                f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", 'No'
            ), axis=1
        )
        df_observaciones['Fuente Respuesta ICE'] = df_observaciones.apply(
            lambda row: fuente_ice_map.get(
                f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", ''
            ), axis=1
        )
        df_observaciones['Respuesta Expediente'] = df_observaciones.apply(
            lambda row: respuesta_exp_map.get(
                f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", 'No'
            ), axis=1
        )
        df_observaciones['Fuente Respuesta Expediente'] = df_observaciones.apply(
            lambda row: fuente_exp_map.get(
                f"{row.get('ID Expediente', '')}|{row.get('URL documento descarga', '')}", ''
            ), axis=1
        )
        # Append ICE-embedded observation rows (Respuesta/Fuente set directly — not via map)
        if ice_new_rows_for_df:
            new_ice_df = pd.DataFrame(ice_new_rows_for_df)
            # Align columns with df_observaciones (add missing cols as empty)
            for col in df_observaciones.columns:
                if col not in new_ice_df.columns:
                    new_ice_df[col] = ''
            new_ice_df = new_ice_df[df_observaciones.columns]
            df_observaciones = pd.concat([df_observaciones, new_ice_df], ignore_index=True)
            print(f'  ✓ {len(ice_new_rows_for_df)} observaciones embebidas en ICE agregadas a Observaciones')
        # Sort by ID Expediente so rows are grouped together
        df_observaciones = df_observaciones.sort_values(by='ID Expediente', kind='stable').reset_index(drop=True)
        # Update 'Posee Observaciones' in Proyectos for projects upgraded via ICE
        if ice_obs_upgraded_projects:
            mask = df_proyectos['ID Expediente'].astype(str).isin(ice_obs_upgraded_projects)
            df_proyectos.loc[mask, 'Posee Observaciones'] = 'Sí'
            print(f'  ✓ "Posee Observaciones" actualizado a "Sí" para {mask.sum()} proyecto(s) con observaciones encontradas en ICE')
            try:
                with pd.ExcelWriter(excel_path, engine='openpyxl', mode='a', if_sheet_exists='replace') as writer:
                    df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
                print(f'  ✓ Hoja "Proyectos" actualizada en Excel')
            except Exception as e:
                print(f'  ⚠ Error actualizando hoja Proyectos en Excel: {e}')
            try:
                gc_proj = authenticate_google_sheets()
                ss_proj = gc_proj.open_by_key(SPREADSHEET_ID)
                ws_proj = ss_proj.worksheet('Proyectos')
                ws_proj.clear()
                proj_data = [df_proyectos.columns.tolist()] + df_proyectos.fillna('').astype(str).values.tolist()
                ws_proj.update(values=proj_data, range_name='A1')
                print(f'  ✓ Google Sheets "Proyectos" actualizado')
            except Exception as e:
                print(f'  ⚠ Error actualizando Google Sheets Proyectos: {e}')
        # Re-save Excel with Respuesta, Fuente Respuesta y Fuente Observación columns
        try:
            with pd.ExcelWriter(excel_path, engine='openpyxl', mode='a', if_sheet_exists='replace') as writer:
                df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
            print(f'  ✓ Columnas "Respuesta", "Fuente Respuesta" y "Fuente Observación" agregadas al Excel ({excel_path})')
        except Exception as e:
            print(f'  ⚠ Error actualizando Excel con columnas de respuesta: {e}')
        # Update Google Sheets Observaciones sheet
        try:
            gc_resp = authenticate_google_sheets()
            ss_resp = gc_resp.open_by_key(SPREADSHEET_ID)
            ws_resp = ss_resp.worksheet('Observaciones')
            ws_resp.clear()
            obs_data_resp = [df_observaciones.columns.tolist()] + df_observaciones.fillna('').astype(str).values.tolist()
            ws_resp.update(values=obs_data_resp, range_name='A1')
            print(f'  ✓ Google Sheets "Observaciones" actualizado con columnas de respuesta')
        except Exception as e:
            print(f'  ⚠ Error actualizando Google Sheets con columnas de respuesta: {e}')
    
    # Save JSON to file
    json_filename = f'analisis_observaciones_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
    json_path = os.path.join(os.getcwd(), json_filename)
    
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(analysis_results, f, ensure_ascii=False, indent=2)
    
    print(f'\n✓ JSON generado: {json_filename}')
    
    # Show analysis statistics
    print(f'\n📊 Estadísticas de análisis:')
    print(f'  - Análisis reutilizados: {analysis_stats["reused"]}')
    print(f'  - Análisis nuevos: {analysis_stats["new"]}')
    if analysis_stats['failed'] > 0:
        print(f'  - Fallos: {analysis_stats["failed"]}')
    
    # Upload JSON to Drive
    if creds:
        print(f'\nSubiendo JSON a Google Drive...')
        try:
            service = build('drive', 'v3', credentials=creds)
            
            file_metadata = {
                'name': json_filename,
                'parents': [DRIVE_JSON_FOLDER_ID]
            }
            
            media = MediaFileUpload(json_path, mimetype='application/json', resumable=True)
            
            file = service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id, webViewLink'
            ).execute()
            
            json_drive_url = file.get('webViewLink', '')
            print(f'✓ JSON subido a Drive: {json_drive_url}')
            
            # Clean up local JSON
            try:
                os.remove(json_path)
            except:
                pass
        
        except Exception as e:
            print(f'✗ Error subiendo JSON a Drive: {e}')
            print(f'  El archivo JSON se guardó localmente: {json_path}')


def main():
    # Initialize logging
    log_filename = setup_logging()
    log(f'📝 Log guardado en: {log_filename}\n')
    
    parser = argparse.ArgumentParser(description='Scrape SEIA projects with filters and extract observations.')
    parser.add_argument('--mode', choices=['scrape', 'analyze', 'both'], default='both',
                       help='scrape: solo extraer datos | analyze: solo analizar con IA | both: hacer ambos')
    parser.add_argument('--input-excel', default=None, help='Excel existente para modo analyze')
    parser.add_argument('--incremental', action='store_true', 
                       help='Modo incremental: actualiza datos existentes sin borrar y genera log de cambios')
    parser.add_argument('--headless', action='store_true', help='Run Chrome headless')
    parser.add_argument('--out', default='seia_observaciones.xlsx', help='Output Excel file')
    parser.add_argument('--max-pages', type=int, default=None, help='Max AJAX pages to fetch (for testing)')
    parser.add_argument('--presentacion-min', default=None, help='Fecha de presentación desde (dd/mm/yyyy)')
    parser.add_argument('--presentacion-max', default=None, help='Fecha de presentación hasta (dd/mm/yyyy)')
    args = parser.parse_args()
    
    try:
        if args.mode == 'scrape':
            log('\n=== MODO: Solo extracción de datos ===')
            if args.incremental:
                log('🔄 MODO INCREMENTAL ACTIVADO')
            scrape(headless=args.headless, out_xlsx=args.out, max_pages=args.max_pages,
                   presentacion_min=args.presentacion_min, presentacion_max=args.presentacion_max,
                   skip_analysis=True, incremental=args.incremental)
        
        elif args.mode == 'analyze':
            log('\n=== MODO: Solo análisis con IA ===')
            if args.incremental:
                log('🔄 MODO INCREMENTAL ACTIVADO')
            if not args.input_excel:
                log('Error: Para modo analyze, debes especificar --input-excel con el archivo Excel existente')
                return
            if not os.path.exists(args.input_excel):
                log(f'Error: No se encontró el archivo {args.input_excel}')
                return
            analyze_from_excel(args.input_excel, incremental=args.incremental)
        
        else:  # both
            log('\n=== MODO: Extracción + Análisis completo ===')
            if args.incremental:
                log('🔄 MODO INCREMENTAL ACTIVADO')
            scrape(headless=args.headless, out_xlsx=args.out, max_pages=args.max_pages,
                   presentacion_min=args.presentacion_min, presentacion_max=args.presentacion_max,
                   skip_analysis=False, incremental=args.incremental)
    
    finally:
        # Always close logging before exit
        close_logging()


if __name__ == '__main__':
    main()
