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
SPREADSHEET_ID = '1zPdGORHPMbn4ScwwhAh_IV-hZIgRR2mCABnKM0rn-yM'
DRIVE_FOLDER_ID = '1WixWt7FrkGOQSOBDTNKfgQploNfnlpVh'  # Folder for observation documents
DRIVE_ICE_FOLDER_ID = '1ntpCk-NF1zCcWf7HBnJB6GP9DhKq6Zd0'  # Folder for ICE documents
DRIVE_JSON_FOLDER_ID = '1dYwy-h0zatlBfX1O82gBdEPf3GNcqIbM'  # Folder for analysis JSON

# Load environment variables
load_dotenv()
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY', '')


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


def upload_file_to_drive(creds, file_path, file_name, folder_id):
    # Upload a file to Google Drive folder.
    # Deletes existing file with same name before uploading.
    # Returns the shareable URL of the uploaded file.
    try:
        service = build('drive', 'v3', credentials=creds)
        
        # Check if file already exists and delete it
        query = f"name='{file_name}' and '{folder_id}' in parents and trashed=false"
        results = service.files().list(q=query, fields='files(id, name)').execute()
        existing_files = results.get('files', [])
        
        for existing_file in existing_files:
            print(f'    - Eliminando archivo existente: {existing_file["name"]}')
            service.files().delete(fileId=existing_file['id']).execute()
        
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
    """Extract text content from a PDF file."""
    try:
        reader = PdfReader(pdf_path)
        text = ''
        for page in reader.pages:
            text += page.extract_text() + '\n'
        return text.strip()
    except Exception as e:
        print(f'  - Error reading PDF {pdf_path}: {e}')
        return ''


def extract_text_from_html(html_path):
    """Extract text content from an HTML file."""
    try:
        with open(html_path, 'r', encoding='utf-8', errors='ignore') as f:
            soup = BeautifulSoup(f.read(), 'lxml')
            # Remove script and style elements
            for script in soup(["script", "style"]):
                script.decompose()
            text = soup.get_text()
            # Clean up whitespace
            lines = (line.strip() for line in text.splitlines())
            chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
            text = '\n'.join(chunk for chunk in chunks if chunk)
            return text
    except Exception as e:
        print(f'  - Error reading HTML {html_path}: {e}')
        return ''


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
    if not url:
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


def analyze_observation_with_openai(observation_file_path, ice_file_path, observation_metadata):
    # Use OpenAI to extract observation content and find answer in ICE document.
    # Accepts file paths instead of text content and uploads files to OpenAI API.
    if not OPENAI_API_KEY:
        return {
            'content': 'No se pudo analizar (falta API key de OpenAI)',
            'answer': 'No se pudo analizar (falta API key de OpenAI)'
        }
    
    observation_file_id = None
    ice_file_id = None
    assistant_id = None
    thread_id = None
    
    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        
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
        
        # First, extract observation content
        observation_prompt = f"""Analiza el documento de observación adjunto y extrae el contenido principal de la observación.
Resume la observación de manera clara y concisa.

Metadatos:
- Remitente: {observation_metadata.get('sender', 'N/A')}
- Destinatario: {observation_metadata.get('addressee', 'N/A')}
- Fecha: {observation_metadata.get('date', 'N/A')}

Extrae y resume la observación principal del documento adjunto:"""
        
        # Add message with observation file
        message = client.beta.threads.messages.create(
            thread_id=thread_id,
            role="user",
            content=observation_prompt,
            attachments=[{
                "file_id": observation_file_id,
                "tools": [{"type": "file_search"}]
            }]
        )
        
        # Run assistant
        run = client.beta.threads.runs.create_and_poll(
            thread_id=thread_id,
            assistant_id=assistant_id
        )
        
        if run.status != 'completed':
            raise Exception(f"Análisis de observación falló: {run.status}")
        
        # Get response
        messages = client.beta.threads.messages.list(thread_id=thread_id)
        obs_content = messages.data[0].content[0].text.value.strip()
        
        # If ICE exists, find the answer
        if ice_file_id:
            answer_prompt = f"""Encuentra la respuesta a la siguiente observación en el documento ICE adjunto.

Observación:
{obs_content}

Busca y extrae la respuesta a esta observación en el documento ICE. No necesariamente está indicado explícitamente, 
así que necesitas analizar el texto viendo si el documento responde a la observación. 
Si no encuentras una respuesta, indica "No se encontró respuesta específica en el ICE".
Entrega una respuesta concreta, clara y concisa."""
            
            # Add message with ICE file
            message = client.beta.threads.messages.create(
                thread_id=thread_id,
                role="user",
                content=answer_prompt,
                attachments=[{
                    "file_id": ice_file_id,
                    "tools": [{"type": "file_search"}]
                }]
            )
            
            # Run assistant again
            run = client.beta.threads.runs.create_and_poll(
                thread_id=thread_id,
                assistant_id=assistant_id
            )
            
            if run.status != 'completed':
                raise Exception(f"Análisis de ICE falló: {run.status}")
            
            # Get response
            messages = client.beta.threads.messages.list(thread_id=thread_id)
            answer = messages.data[0].content[0].text.value.strip()
        else:
            answer = "No existe documento ICE para este proyecto"
        
        return {
            'content': obs_content,
            'answer': answer
        }
    
    except Exception as e:
        print(f'  - Error en análisis con OpenAI: {e}')
        return {
            'content': f'Error en análisis: {str(e)}',
            'answer': f'Error en análisis: {str(e)}'
        }
    
    finally:
        # Cleanup: delete uploaded files and assistant
        if observation_file_id:
            delete_file_from_openai(client, observation_file_id)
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


def scrape(headless, out_xlsx, max_pages=None, presentacion_min=None, presentacion_max=None): # Main scraping function
    session = requests.Session()
    session.headers.update({'User-Agent': 'Mozilla/5.0 (compatible; SEIA-scraper/1.0)'} )

    all_projects = []
    page = 1
    per_page = 50
    rows_out = []  # Project-level data (one row per project)
    rows_observaciones = []  # Observation documents (one row per document)
    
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
        print(f'Processing ({idx}/{len(projects)}): {proj_url}')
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
                
                # Add ONE row to projects table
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
                    '# Observaciones': len(docs),
                    'Posee Observaciones': 'Sí'
                })
                
                # Add multiple rows to observations table (one per document)
                for d in docs: # iterate over the project's observation documents
                    rows_observaciones.append({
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
                    })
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

        except Exception as e:
            print(f'Error procesando {proj_url}: {e}')

    # Create two DataFrames
    df_proyectos = pd.DataFrame(rows_out)
    df_observaciones = pd.DataFrame(rows_observaciones)
    
    print(f'\nDataFrames created:')
    print(f'  - Proyectos: {len(df_proyectos)} rows')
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
        print(f'\nDescargando y subiendo {len(df_observaciones)} documentos HTML...')
        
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
                        os.rename(temp_path, final_temp_path) # rename temp file to final name with extension
                    except:
                        final_temp_path = temp_path
                        final_filename = base_filename + '_temp'

                    print(f'    - Tipo detectado: {extension[1:].upper()}')
                
                # Try to upload to Google Drive
                drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, DRIVE_FOLDER_ID)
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
        
        print(f'\n✓ Documentos de observaciones subidos exitosamente: {uploaded_count}/{len(df_observaciones)}')
    
    # Download and upload ICE documents if we have credentials
    if creds and not df_proyectos.empty:
        # Filter projects that have ICE documents
        proyectos_con_ice = df_proyectos[df_proyectos['URL ICE original'].notna() & (df_proyectos['URL ICE original'] != '')]
        
        if len(proyectos_con_ice) > 0:
            print(f'\nDescargando y subiendo {len(proyectos_con_ice)} documentos ICE...')
            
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
                            os.rename(temp_path, final_temp_path)
                        except:
                            final_temp_path = temp_path
                            final_filename = base_filename + '_temp'

                        print(f'    - Tipo detectado: {extension[1:].upper()}')
                    
                    # Try to upload to Google Drive
                    drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, DRIVE_ICE_FOLDER_ID)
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
            
            print(f'\n✓ Documentos ICE subidos exitosamente: {ice_uploaded_count}/{len(proyectos_con_ice)}')
    
    # Authenticate and open Google Sheet
    print('\nAuthenticating with Google Sheets...')
    try:
        gc = authenticate_google_sheets()
        spreadsheet = gc.open_by_key(SPREADSHEET_ID)
        print(f'Successfully opened spreadsheet: {spreadsheet.title}')
        
        # Update Proyectos sheet
        print('\nUpdating "Proyectos" sheet...')
        try:
            worksheet_proyectos = spreadsheet.worksheet('Proyectos')
        except gspread.exceptions.WorksheetNotFound:
            print('  - Sheet "Proyectos" not found, creating it...')
            worksheet_proyectos = spreadsheet.add_worksheet(title='Proyectos', rows=1000, cols=30)
        
        # Clear existing content
        worksheet_proyectos.clear()
        
        # Convert DataFrame to list of lists (including headers)
        proyectos_data = [df_proyectos.columns.tolist()] + df_proyectos.fillna('').astype(str).values.tolist()
        
        # Update the sheet (batch update is more efficient)
        worksheet_proyectos.update('A1', proyectos_data, value_input_option='USER_ENTERED')
        print(f'  - Updated {len(df_proyectos)} rows in "Proyectos" sheet')
        
        # Update Observaciones sheet
        print('\nUpdating "Observaciones" sheet...')
        try:
            worksheet_observaciones = spreadsheet.worksheet('Observaciones')
        except gspread.exceptions.WorksheetNotFound:
            print('  - Sheet "Observaciones" not found, creating it...')
            worksheet_observaciones = spreadsheet.add_worksheet(title='Observaciones', rows=1000, cols=15)
        
        # Clear existing content
        worksheet_observaciones.clear()
        
        # Convert DataFrame to list of lists (including headers)
        observaciones_data = [df_observaciones.columns.tolist()] + df_observaciones.fillna('').astype(str).values.tolist()
        
        # Update the sheet
        worksheet_observaciones.update('A1', observaciones_data, value_input_option='USER_ENTERED')
        print(f'  - Updated {len(df_observaciones)} rows in "Observaciones" sheet')
        
        print(f'\n✓ Successfully updated Google Sheet: {spreadsheet.url}')
        
    except FileNotFoundError as e:
        print(f'\n✗ Error: {e}')
        print('\nComo alternativa, también se guardará un archivo Excel local.')
        with pd.ExcelWriter(out_xlsx, engine='openpyxl') as writer:
            df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
            df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
        print(f'Saved results to {out_xlsx}')
    except Exception as e:
        print(f'\n✗ Error updating Google Sheet: {e}')
        print('\nGuardando archivo Excel local como respaldo...')
        with pd.ExcelWriter(out_xlsx, engine='openpyxl') as writer:
            df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
            df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
        print(f'Saved results to {out_xlsx}')
    
    # Analyze observations and ICE documents with OpenAI
    if creds and OPENAI_API_KEY and not df_proyectos.empty:
        print('\n' + '='*60)
        print('ANÁLISIS DE OBSERVACIONES E ICE CON OPENAI')
        print('='*60)
        
        analysis_results = {
            'projects': []
        }
        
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
                print(f'  - Sin observaciones para este proyecto')
                # Still add project to JSON even without observations
                analysis_results['projects'].append({
                    'id': str(expediente_id),
                    'nombre': str(nombre_proyecto),
                    'url': str(url_proyecto),
                    'region': str(proyecto.get('Región', '')),
                    'comuna': str(proyecto.get('Comuna', '')),
                    'tipo_proyecto': str(proyecto.get('Tipo de Proyecto', '')),
                    'titular': str(proyecto.get('Titular', '')),
                    'estado': str(proyecto.get('Estado del Proyecto', '')),
                    'tiene_ice': str(proyecto.get('Existe ICE', '')),
                    'url_ice': str(proyecto.get('URL ICE local', '')),
                    'observations': []
                })
                continue
            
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
                        file_size = os.path.getsize(ice_file_path)
                        print(f'    ✓ ICE descargado ({file_size} bytes)')
                    else:
                        print(f'    ⚠ Error descargando ICE')
                        ice_file_path = None
            else:
                print(f'  - No existe documento ICE')
            
            # Analyze each observation
            observations_analysis = []
            
            for obs_idx, obs in obs_proyecto.iterrows():
                obs_url_descarga = obs.get('URL documento descarga', '')
                print(f'  - Analizando observación {obs_idx}...')
                
                if not obs_url_descarga:
                    observations_analysis.append({
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs.get('URL documento descarga', '')),
                        'content': 'Documento no descargado',
                        'answer': 'No se pudo analizar (documento no descargado)'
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
                        'answer': 'No se pudo analizar'
                    })
                    continue
                
                # Determine extension from URL
                if '.pdf' in str(obs_url_descarga).lower():
                    obs_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_obs_{obs_idx}.pdf')
                else:
                    obs_file_path = os.path.join(temp_analysis_dir, f'{expediente_id}_obs_{obs_idx}.html')
                
                if download_file_from_drive(creds, file_id, obs_file_path):
                    file_size = os.path.getsize(obs_file_path)
                    print(f'    - Documento descargado ({file_size} bytes)')
                    
                    # Analyze with OpenAI using file paths
                    print(f'    - Analizando con OpenAI...')
                    observation_metadata = {
                        'sender': obs.get('Remitente', ''),
                        'addressee': obs.get('Destinatario', ''),
                        'date': obs.get('Fecha', '')
                    }
                    
                    analysis = analyze_observation_with_openai(obs_file_path, ice_file_path, observation_metadata)
                    
                    observations_analysis.append({
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs_url_descarga),
                        'content': analysis['content'],
                        'answer': analysis['answer']
                    })
                    
                    print(f'    ✓ Análisis completado')
                    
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
                        'answer': 'No se pudo analizar'
                    })
            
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
        
        # Save JSON to file
        json_filename = f'analisis_observaciones_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
        json_path = os.path.join(os.getcwd(), json_filename)
        
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(analysis_results, f, ensure_ascii=False, indent=2)
        
        print(f'\n✓ JSON generado: {json_filename}')
        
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


def main():
    parser = argparse.ArgumentParser(description='Scrape SEIA projects with filters and extract observations.')
    parser.add_argument('--headless', action='store_true', help='Run Chrome headless')
    parser.add_argument('--out', default='seia_observaciones.xlsx', help='Output Excel file')
    parser.add_argument('--max-pages', type=int, default=None, help='Max AJAX pages to fetch (for testing)')
    parser.add_argument('--presentacion-min', default=None, help='Fecha de presentación desde (dd/mm/yyyy)')
    parser.add_argument('--presentacion-max', default=None, help='Fecha de presentación hasta (dd/mm/yyyy)')
    args = parser.parse_args()
    scrape(headless=args.headless, out_xlsx=args.out, max_pages=args.max_pages,
           presentacion_min=args.presentacion_min, presentacion_max=args.presentacion_max)


if __name__ == '__main__':
    main()
