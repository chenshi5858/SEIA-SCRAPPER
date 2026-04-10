import time
import argparse
import builtins
from urllib.parse import urljoin, urlparse, quote
import os
import json
import io
import shutil
import html as html_lib
import unicodedata

import requests
import pandas as pd
from bs4 import BeautifulSoup
import re
from datetime import datetime
import boto3
from botocore.exceptions import ClientError

# Google Sheets imports
import gspread
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
import pickle

# OpenAI and PDF parsing
from openai import OpenAI
try:
    from pypdf import PdfReader
except Exception:
    from PyPDF2 import PdfReader
from dotenv import load_dotenv


BASE = "https://seia.sea.gob.cl"
AJAX_SEARCH = urljoin(BASE, "/busqueda/buscarProyectoResumenAction.php")
TIPOLOGIA_OPTIONS_URL = urljoin(BASE, "/busqueda/buscarProyecto.php")

# Load environment variables
load_dotenv()

# Filters used in the site JS (as comma-separated strings for the AJAX endpoint)
BASE_FILTERS = {
    'selectRegion': '1,2,3', # Regiones: 1 Antofagasta, 2 Tarapacá, 3 Atacama
    'tipoPresentacion': 'Ambos',
    'projectStatus': '507,4,1000,8,30,5,60,40',
}

SECTOR_ID_TIPOEXPEDIENTE = {
    'mineria': '139,700,701,140,702,141-706,703,142,143-704,705',
    'energia': os.getenv('SEIA_ID_TIPOEXPEDIENTE_ENERGIA', '').strip(),
}

FILTERS = {
    **BASE_FILTERS,
    'id_tipoexpediente': SECTOR_ID_TIPOEXPEDIENTE['mineria'],
}


def resolve_filters(project_sector, id_tipoexpediente_override=None):
    """Resolve AJAX filters for selected sector, allowing manual override."""
    sector = str(project_sector or 'mineria').strip().lower()
    if sector not in SECTOR_ID_TIPOEXPEDIENTE:
        sector = 'mineria'

    selected = str(id_tipoexpediente_override or '').strip() or SECTOR_ID_TIPOEXPEDIENTE.get(sector, '')
    if not selected:
        raise ValueError(
            f"No hay filtro id_tipoexpediente configurado para sector='{sector}'. "
            "Usa --id-tipoexpediente o define SEIA_ID_TIPOEXPEDIENTE_ENERGIA en .env."
        )

    merged = dict(BASE_FILTERS)
    merged['id_tipoexpediente'] = selected
    return merged

# S3 configuration
S3_BUCKET_NAME = os.getenv('S3_BUCKET_NAME', '').strip()
S3_REGION = (os.getenv('AWS_REGION') or os.getenv('AWS_DEFAULT_REGION') or 'us-east-1').strip()
S3_ENDPOINT_URL = os.getenv('S3_ENDPOINT_URL', '').strip() or None
S3_PUBLIC_BASE_URL = os.getenv('S3_PUBLIC_BASE_URL', '').strip()
S3_PREFIX = os.getenv('S3_PREFIX', '').strip('/')

S3_OBSERVACIONES_DIR = 'observaciones'
S3_ICE_DIR = 'ice'
S3_EXPEDIENTE_DIR = 'expediente'
S3_JSON_DIR = 'json'

# Google Sheets configuration
SCOPES = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive']
SPREADSHEET_ID = '11Ug3kT5VhpBO0550ahWtM38kyV-bsWD7RQqWXuDF0Rg' # For testing: 11Ug3kT5VhpBO0550ahWtM38kyV-bsWD7RQqWXuDF0Rg For production: 1zPdGORHPMbn4ScwwhAh_IV-hZIgRR2mCABnKM0rn-yM
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY', '')
OPENAI_EMBEDDING_MODEL_DEFAULT = os.getenv('OPENAI_EMBEDDING_MODEL', 'text-embedding-3-small').strip() or 'text-embedding-3-small'

BACKEND_CORE_API_ROOT = os.getenv('BACKEND_CORE_API_ROOT', 'https://sea-core-zufg2.ondigitalocean.app/api/core/').strip()
BACKEND_DOCS_API_ROOT = os.getenv('BACKEND_DOCS_API_ROOT', 'https://sea-core-zufg2.ondigitalocean.app/api/docs/').strip()

PROYECTOS_REQUIRED_COLUMNS = [
    'ID Expediente',
    'URL Proyecto (Participación ciudadana)',
    'Nombre del Proyecto',
    'Regulación',
    'URL ICE local',
    'Posee Observaciones',
]

REGULATION_SORT_ORDER = {
    'DS95': 1,
    'DS40': 2,
    'DS17': 3,
}


def normalize_typology_text(value):
    """Normalize tipology text for robust matching (case/accents/whitespace)."""
    if value is None or pd.isna(value):
        return ''

    text = str(value).strip().lower()
    if not text:
        return ''

    text = unicodedata.normalize('NFKD', text)
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def parse_selected_tipologia_codes(filter_value):
    """Split selected id_tipoexpediente filter into group strings and atomic codes."""
    selected_groups = set()
    selected_codes = set()

    for token in str(filter_value or '').split(','):
        group = str(token or '').strip()
        if not group:
            continue
        selected_groups.add(group)
        for code in group.split('-'):
            code = str(code or '').strip()
            if code:
                selected_codes.add(code)

    return selected_groups, selected_codes


def parse_tipologia_option(option_tag):
    """Parse one <option> into DS/tipología entries, preserving value-code alignment."""
    label = option_tag.get_text(' ', strip=True)
    option_value = str(option_tag.get('value', '')).strip()
    if not label:
        return []

    prefix, sep, description = label.partition(')')
    if not sep:
        return []

    description = str(description or '').strip()
    description_norm = normalize_typology_text(description)

    value_codes = [part.strip() for part in option_value.split('-') if str(part).strip()]
    segments = [segment.strip() for segment in prefix.split('/') if segment.strip()]

    pairs = []
    for segment in segments:
        match = re.search(r'(?i)\b(DS\d+)\s*-\s*([a-zñ0-9\.]+)\s*$', segment)
        if not match:
            continue
        regulation = match.group(1).upper()
        tipologia = normalize_typology_text(match.group(2))
        pairs.append((regulation, tipologia))

    entries = []
    for idx, (regulation, tipologia) in enumerate(pairs):
        code = value_codes[idx] if idx < len(value_codes) else ''
        entries.append({
            'regulacion': regulation,
            'tipologia': tipologia,
            'descripcion_norm': description_norm,
            'codigo': code,
        })

    return entries


def fetch_tipologia_regulation_lookup(session):
    """Build a lookup: tipología -> candidate regulations from SEIA option list."""
    lookup = {}

    try:
        response = session.get(TIPOLOGIA_OPTIONS_URL, timeout=30)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'lxml')

        select = soup.find('select', id='projectType')
        if not select:
            select = soup.find('select', attrs={'name': 'id_tipoexpediente[]'})

        if not select:
            log('  ⚠ No se encontró selector de tipologías para mapear regulación.')
            return lookup

        total_entries = 0
        for option in select.find_all('option'):
            for entry in parse_tipologia_option(option):
                tipologia = entry.get('tipologia', '')
                if not tipologia:
                    continue

                bucket = lookup.setdefault(tipologia, [])
                duplicate = any(
                    existing.get('regulacion') == entry.get('regulacion')
                    and existing.get('descripcion_norm') == entry.get('descripcion_norm')
                    and existing.get('codigo') == entry.get('codigo')
                    for existing in bucket
                )
                if duplicate:
                    continue

                bucket.append(entry)
                total_entries += 1

        log(f'  ✓ Mapeo tipología-regulación cargado: {total_entries} entradas')
    except Exception as e:
        log(f'  ⚠ No se pudo cargar mapeo tipología-regulación: {e}')

    return lookup


def order_regulations(regulations):
    """Deduplicate and return regulations ordered by known DS priority."""
    unique = []
    for regulation in regulations:
        reg = str(regulation or '').strip().upper()
        if reg and reg not in unique:
            unique.append(reg)

    return sorted(unique, key=lambda reg: (REGULATION_SORT_ORDER.get(reg, 99), reg))


def resolve_project_regulation(tipo_proyecto, descripcion_tipologia, lookup, selected_filter_value=''):
    """Resolve regulation (DSxx) from tipology code + description + selected filter codes."""
    tipologia = normalize_typology_text(tipo_proyecto)
    if not tipologia or not isinstance(lookup, dict):
        return ''

    candidates = list(lookup.get(tipologia, []))
    if not candidates:
        return ''

    _, selected_codes = parse_selected_tipologia_codes(selected_filter_value)
    if selected_codes:
        filtered_by_code = [
            candidate
            for candidate in candidates
            if candidate.get('codigo') and candidate.get('codigo') in selected_codes
        ]
        if filtered_by_code:
            candidates = filtered_by_code

    description_norm = normalize_typology_text(descripcion_tipologia)
    if description_norm:
        exact = [
            candidate for candidate in candidates
            if candidate.get('descripcion_norm') == description_norm
        ]
        if exact:
            candidates = exact
        else:
            partial = [
                candidate
                for candidate in candidates
                if candidate.get('descripcion_norm')
                and (
                    description_norm in candidate.get('descripcion_norm')
                    or candidate.get('descripcion_norm') in description_norm
                )
            ]
            if partial:
                candidates = partial

    resolved = order_regulations(candidate.get('regulacion', '') for candidate in candidates)
    if not resolved:
        return ''

    if len(resolved) == 1:
        return resolved[0]
    return '/'.join(resolved)

OBSERVACIONES_REQUIRED_COLUMNS = [
    'ID Expediente',
    'URL Proyecto',
    'Nombre del Proyecto',
    'Año Presentación',
    'Folio',
    'Tipo de Remitente',
    'Remitente',
    'Destinatario',
    'Fecha',
    'URL documento original',
    'URL documento descarga',
]

EXPEDIENTE_REQUIRED_COLUMNS = [
    'ID Expediente',
    'URL Proyecto',
    'Nombre del Proyecto',
    'Año Presentación',
    'N°',
    'Folio',
    'Nombre del documento',
    'Remitido por',
    'Destinatario',
    'Fecha de generación / Fecha de Of. Partes',
    'URL Documento',
    'URL documento descarga',
]

# Global log file handle
LOG_FILE = None
ORIGINAL_PRINT = builtins.print
PRINT_PATCHED = False


def tee_print(*args, **kwargs):
    """Print to console and mirror output into the active log file."""
    global LOG_FILE

    # Keep normal console behavior.
    ORIGINAL_PRINT(*args, **kwargs)

    # Mirror every print call into the log file when logging is active.
    if not LOG_FILE:
        return

    target_file = kwargs.get('file')
    if target_file is LOG_FILE:
        return

    sep = kwargs.get('sep', ' ')
    end = kwargs.get('end', '\n')
    if sep is None:
        sep = ' '
    if end is None:
        end = '\n'

    text = sep.join(str(arg) for arg in args) + end
    try:
        LOG_FILE.write(text)
        LOG_FILE.flush()
    except Exception:
        # Never break script execution because of logging mirroring.
        pass


def setup_logging():
    """Initialize logging to file and console"""
    global LOG_FILE, PRINT_PATCHED
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_filename = f'scraper_log_{timestamp}.txt'
    LOG_FILE = open(log_filename, 'w', encoding='utf-8')

    if not PRINT_PATCHED:
        builtins.print = tee_print
        PRINT_PATCHED = True

    log(f'=== SEIA Scraper Log - {datetime.now().strftime("%Y-%m-%d %H:%M:%S")} ===\n')
    return log_filename


def log(message, print_to_console=True):
    """Write message to both console and log file"""
    global LOG_FILE
    if print_to_console:
        ORIGINAL_PRINT(message)
    if LOG_FILE:
        LOG_FILE.write(message + '\n')
        LOG_FILE.flush()  # Ensure immediate write


def close_logging():
    """Close log file"""
    global LOG_FILE, PRINT_PATCHED
    if LOG_FILE:
        log(f'\n=== Log finalizado - {datetime.now().strftime("%Y-%m-%d %H:%M:%S")} ===')
        LOG_FILE.close()
        LOG_FILE = None

    if PRINT_PATCHED:
        builtins.print = ORIGINAL_PRINT
        PRINT_PATCHED = False


def authenticate_google_sheets():
    # Authenticate with Google Sheets API using OAuth2.
    # Looks for token.pickle (cached credentials) or credentials.json (OAuth client config).
    # Returns authenticated gspread client.
    creds = None
    if os.path.exists('token.pickle'):
        with open('token.pickle', 'rb') as token:
            creds = pickle.load(token)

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

        with open('token.pickle', 'wb') as token:
            pickle.dump(creds, token)

    client = gspread.authorize(creds)
    return client


def create_s3_client():
    """Create an S3 client using environment-based AWS credentials."""
    kwargs = {}
    if S3_REGION:
        kwargs['region_name'] = S3_REGION
    if S3_ENDPOINT_URL:
        kwargs['endpoint_url'] = S3_ENDPOINT_URL
    return boto3.client('s3', **kwargs)


def build_storage_prefix(project_sector, category_dir):
    """Build the S3 prefix: <optional-prefix>/<sector>/<category>."""
    parts = [S3_PREFIX, str(project_sector or '').strip('/'), str(category_dir or '').strip('/')]
    return '/'.join([p for p in parts if p])


def build_s3_key(prefix, file_name):
    clean_prefix = str(prefix or '').strip('/')
    clean_name = str(file_name or '').lstrip('/')
    return f'{clean_prefix}/{clean_name}' if clean_prefix else clean_name


def build_s3_url(bucket_name, key):
    encoded_key = quote(str(key or '').lstrip('/'), safe='/')
    if S3_PUBLIC_BASE_URL:
        return f"{S3_PUBLIC_BASE_URL.rstrip('/')}/{encoded_key}"

    # For S3-compatible providers (e.g., DigitalOcean Spaces), build URL from endpoint.
    if S3_ENDPOINT_URL:
        parsed = urlparse(S3_ENDPOINT_URL)
        if parsed.scheme and parsed.netloc:
            endpoint_base = f"{parsed.scheme}://{bucket_name}.{parsed.netloc}"
            if parsed.path and parsed.path != '/':
                return f"{endpoint_base}{parsed.path.rstrip('/')}/{encoded_key}"
            return f"{endpoint_base}/{encoded_key}"

    if (S3_REGION or 'us-east-1') == 'us-east-1':
        return f'https://{bucket_name}.s3.amazonaws.com/{encoded_key}'
    return f'https://{bucket_name}.s3.{S3_REGION}.amazonaws.com/{encoded_key}'


def extract_file_id_from_drive_url(url):
    # Backward-compatible name: now extracts S3 object key from URL.
    if not url or not isinstance(url, str) or pd.isna(url):
        return None

    raw = str(url).strip()
    if not raw:
        return None

    if raw.startswith('s3://'):
        parsed = urlparse(raw)
        return parsed.path.lstrip('/') or None

    parsed = urlparse(raw)
    if parsed.scheme in ('http', 'https'):
        path = parsed.path.lstrip('/')
        host = parsed.netloc.lower()
        bucket = str(S3_BUCKET_NAME or '').lower()

        if S3_PUBLIC_BASE_URL and raw.startswith(S3_PUBLIC_BASE_URL.rstrip('/') + '/'):
            return raw[len(S3_PUBLIC_BASE_URL.rstrip('/') + '/'):]

        if bucket and host.startswith(f'{bucket}.'):
            return path or None

        if bucket and path.startswith(f'{S3_BUCKET_NAME}/'):
            return path[len(S3_BUCKET_NAME) + 1:] or None

        return None

    # Accept raw object keys too.
    return raw.lstrip('/')


def is_s3_file_url(url):
    return bool(extract_file_id_from_drive_url(url))


def normalize_observation_url(url):
    """Build a stable URL representation for incremental analysis matching."""
    if url is None or pd.isna(url):
        return ''

    raw = str(url).strip()
    if not raw:
        return ''

    s3_key = extract_file_id_from_drive_url(raw)
    if s3_key:
        return f"s3://{str(s3_key).lstrip('/')}"

    parsed = urlparse(raw)
    if parsed.scheme in ('http', 'https') and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"

    return raw


def normalize_project_id(project_id):
    """Normalize project IDs to avoid mismatches like '123.0' vs '123'."""
    if project_id is None or pd.isna(project_id):
        return ''

    raw = str(project_id).strip()
    if not raw:
        return ''

    if re.fullmatch(r'\d+\.0+', raw):
        return raw.split('.', 1)[0]

    return raw


def ensure_dataframe_columns(df, required_columns):
    """Ensure required columns exist even when DataFrame is empty."""
    if not isinstance(df, pd.DataFrame):
        df = pd.DataFrame(df)

    for column in required_columns:
        if column not in df.columns:
            df[column] = ''

    return df


def filter_dataframe_by_expediente_id(df, expediente_id):
    """Safely filter rows by normalized expediente id."""
    if not isinstance(df, pd.DataFrame) or 'ID Expediente' not in df.columns:
        return pd.DataFrame(columns=getattr(df, 'columns', []))

    normalized_id = normalize_project_id(expediente_id)
    return df[df['ID Expediente'].apply(normalize_project_id) == normalized_id]


def normalize_text_token(value):
    """Normalize free text used in fallback matching keys."""
    if value is None or pd.isna(value):
        return ''
    return re.sub(r'\s+', ' ', str(value).strip().lower())


def build_observation_metadata_signature(project_id, sender='', addressee='', date='', url_doc_original=''):
    """Build a stable fallback signature when URLs differ across runs."""
    proj = normalize_project_id(project_id)
    if not proj:
        return ''

    sender_n = normalize_text_token(sender)
    addressee_n = normalize_text_token(addressee)
    date_n = normalize_text_token(date)
    original_n = normalize_observation_url(url_doc_original)

    if not (sender_n or addressee_n or date_n):
        return ''

    return f"{proj}|sig|{sender_n}|{addressee_n}|{date_n}|{original_n}"


def build_observation_analysis_keys(project_id, url_doc='', url_doc_original=''):
    """Return candidate keys used to match observations across incremental runs."""
    proj = normalize_project_id(project_id)
    if not proj:
        return []

    raw_doc = str(url_doc or '').strip()
    raw_doc_original = str(url_doc_original or '').strip()
    candidates = [
        normalize_observation_url(url_doc),
        normalize_observation_url(url_doc_original),
        raw_doc,
        raw_doc_original,
    ]

    keys = []
    for candidate in candidates:
        if not candidate:
            continue
        key = f"{proj}|{candidate}"
        if key not in keys:
            keys.append(key)
    return keys


def index_existing_analysis_entry(index_map, project_id, observation):
    """Index one observation under all compatible matching keys."""
    if not isinstance(observation, dict):
        return

    keys = build_observation_analysis_keys(
        project_id,
        observation.get('URL_doc', ''),
        observation.get('URL_doc_original', ''),
    )
    for key in keys:
        index_map.setdefault(key, observation)

    meta_key = build_observation_metadata_signature(
        project_id,
        observation.get('sender', ''),
        observation.get('addressee', ''),
        observation.get('date', ''),
        observation.get('URL_doc_original', ''),
    )
    if meta_key:
        index_map.setdefault(meta_key, observation)

    # Tolerate date formatting differences across runs.
    meta_key_no_date = build_observation_metadata_signature(
        project_id,
        observation.get('sender', ''),
        observation.get('addressee', ''),
        '',
        observation.get('URL_doc_original', ''),
    )
    if meta_key_no_date:
        index_map.setdefault(meta_key_no_date, observation)


def find_existing_analysis_entry(index_map, project_id, url_doc='', url_doc_original=''):
    """Find a previously analyzed observation by stable/legacy keys."""
    for key in build_observation_analysis_keys(project_id, url_doc, url_doc_original):
        cached = index_map.get(key)
        if cached:
            return cached
    return None


def find_existing_analysis_entry_with_metadata(
    index_map,
    project_id,
    url_doc='',
    url_doc_original='',
    sender='',
    addressee='',
    date='',
):
    """Find previous analysis by URL keys first, then metadata signature."""
    cached = find_existing_analysis_entry(index_map, project_id, url_doc, url_doc_original)
    if cached:
        return cached

    meta_key = build_observation_metadata_signature(
        project_id,
        sender,
        addressee,
        date,
        url_doc_original,
    )
    if meta_key and meta_key in index_map:
        return index_map.get(meta_key)

    meta_key_no_date = build_observation_metadata_signature(
        project_id,
        sender,
        addressee,
        '',
        url_doc_original,
    )
    if meta_key_no_date and meta_key_no_date in index_map:
        return index_map.get(meta_key_no_date)

    return None


def set_analysis_map_value(value_map, project_id, url_doc='', url_doc_original='', value=''):
    """Store derived values (Respuesta/Fuente) under all matching keys."""
    for key in build_observation_analysis_keys(project_id, url_doc, url_doc_original):
        value_map[key] = value


def get_analysis_map_value(value_map, project_id, url_doc='', url_doc_original='', default=''):
    """Read derived values (Respuesta/Fuente) using stable/legacy keys."""
    for key in build_observation_analysis_keys(project_id, url_doc, url_doc_original):
        if key in value_map:
            return value_map[key]
    return default


def is_ice_embedded_analysis_observation(observation):
    """Detect observations extracted from ICE body (not PAC table)."""
    if not isinstance(observation, dict):
        return False

    source = str(observation.get('answer_ice_source', '')).strip().lower()
    url_doc = str(observation.get('URL_doc', '')).strip()
    return source == 'ice' and not url_doc


def get_analysis_json_dir():
    """Directory where analysis JSON files are persisted for incremental mode."""
    return os.path.dirname(os.path.abspath(__file__))


def check_file_exists_in_drive(creds, file_name, folder_id):
    """
    Backward-compatible wrapper: check if a file exists in S3 prefix.
    Returns (exists: bool, key: str, object_url: str)
    """
    if creds is None or not S3_BUCKET_NAME:
        return False, None, None

    key = build_s3_key(folder_id, file_name)
    try:
        creds.head_object(Bucket=S3_BUCKET_NAME, Key=key)
        return True, key, build_s3_url(S3_BUCKET_NAME, key)
    except ClientError as e:
        err_code = str(e.response.get('Error', {}).get('Code', ''))
        if err_code in ('404', 'NoSuchKey', 'NotFound'):
            return False, None, None
        print(f'  - Error checking file in S3: {e}')
        return False, None, None
    except Exception as e:
        print(f'  - Error checking file in S3: {e}')
        return False, None, None


def upload_file_to_drive(creds, file_path, file_name, folder_id, skip_if_exists=False):
    # Backward-compatible wrapper: upload a file to S3 prefix.
    # If skip_if_exists=True, returns existing URL without re-uploading.
    # Returns the object URL.
    if creds is None or not S3_BUCKET_NAME:
        return ''

    key = build_s3_key(folder_id, file_name)
    try:
        exists, _, existing_url = check_file_exists_in_drive(creds, file_name, folder_id)
        if exists and skip_if_exists:
            print('    ✓ Archivo ya existe en S3, usando existente')
            return existing_url

        content_type = 'application/octet-stream'
        if file_name.lower().endswith('.pdf'):
            content_type = 'application/pdf'
        elif file_name.lower().endswith('.html'):
            content_type = 'text/html'
        elif file_name.lower().endswith('.json'):
            content_type = 'application/json'

        creds.upload_file(
            file_path,
            S3_BUCKET_NAME,
            key,
            ExtraArgs={'ContentType': content_type}
        )

        return build_s3_url(S3_BUCKET_NAME, key)
    except Exception as e:
        print(f'  - Error uploading file to S3: {e}')
        return ''


_TESSERACT_CMD_CACHE = None


def resolve_tesseract_command():
    """Locate tesseract.exe from env var, PATH, or common Windows install paths."""
    global _TESSERACT_CMD_CACHE

    if _TESSERACT_CMD_CACHE is not None:
        return _TESSERACT_CMD_CACHE

    env_cmd = str(os.getenv('TESSERACT_CMD', '')).strip().strip('"')
    if env_cmd:
        if os.path.exists(env_cmd):
            _TESSERACT_CMD_CACHE = env_cmd
            print(f'  - Tesseract detectado via TESSERACT_CMD: {_TESSERACT_CMD_CACHE}')
            return _TESSERACT_CMD_CACHE
        print(f'  - TESSERACT_CMD configurado pero no existe: {env_cmd}')

    path_cmd = shutil.which('tesseract')
    if path_cmd:
        _TESSERACT_CMD_CACHE = path_cmd
        print(f'  - Tesseract detectado en PATH: {_TESSERACT_CMD_CACHE}')
        return _TESSERACT_CMD_CACHE

    common_paths = [
        r'C:\Program Files\Tesseract-OCR\tesseract.exe',
        r'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',
    ]
    local_app_data = str(os.getenv('LOCALAPPDATA', '')).strip()
    if local_app_data:
        common_paths.append(os.path.join(local_app_data, 'Programs', 'Tesseract-OCR', 'tesseract.exe'))

    for candidate in common_paths:
        if candidate and os.path.exists(candidate):
            _TESSERACT_CMD_CACHE = candidate
            print(f'  - Tesseract detectado en ruta conocida: {_TESSERACT_CMD_CACHE}')
            return _TESSERACT_CMD_CACHE

    _TESSERACT_CMD_CACHE = ''
    print('  - Tesseract no detectado (PATH/TESSERACT_CMD/rutas comunes).')
    return _TESSERACT_CMD_CACHE


def resolve_tessdata_dir(tesseract_cmd):
    """Resolve tessdata directory from env or tesseract installation path."""
    env_prefix = str(os.getenv('TESSDATA_PREFIX', '')).strip().strip('"')
    project_tessdata = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tessdata')
    candidates = []
    if env_prefix:
        candidates.append(env_prefix)
        candidates.append(os.path.join(env_prefix, 'tessdata'))

    candidates.append(project_tessdata)

    if tesseract_cmd:
        install_dir = os.path.dirname(tesseract_cmd)
        candidates.append(os.path.join(install_dir, 'tessdata'))
        candidates.append(install_dir)

    for candidate in candidates:
        if not candidate or not os.path.isdir(candidate):
            continue
        try:
            files = os.listdir(candidate)
        except Exception:
            continue
        if any(str(name).lower().endswith('.traineddata') for name in files):
            return candidate

    return ''


def list_available_tesseract_languages(tessdata_dir):
    """List installed tesseract language packs from tessdata directory."""
    if not tessdata_dir or not os.path.isdir(tessdata_dir):
        return []

    langs = []
    try:
        for name in os.listdir(tessdata_dir):
            lower = str(name).lower()
            if lower.endswith('.traineddata'):
                langs.append(lower[:-12])
    except Exception:
        return []

    return sorted(set(langs))


def resolve_ocr_lang(requested_lang, available_langs):
    """Resolve OCR language string against installed traineddata files."""
    requested_parts = [p.strip().lower() for p in str(requested_lang or '').split('+') if p.strip()]
    available = {str(lang).strip().lower() for lang in (available_langs or [])}

    if not available:
        return '+'.join(requested_parts) if requested_parts else 'spa'

    valid_parts = [lang for lang in requested_parts if lang in available]
    if valid_parts:
        return '+'.join(valid_parts)

    if 'spa' in available:
        return 'spa'
    if 'eng' in available:
        return 'eng'
    return sorted(available)[0]


def extract_text_from_pdf(pdf_path):
    """Extract text from PDF using selectable text first, then OCR fallback."""
    print('  - Intentando extracción con pypdf...')
    selectable_text = ''
    try:
        reader = PdfReader(pdf_path)
        total_pages = len(reader.pages)
        chunks = []
        for page in reader.pages:
            page_text = page.extract_text() or ''
            if page_text.strip():
                chunks.append(page_text)
        selectable_text = clean_extracted_text('\n\n'.join(chunks))
        print(
            f'  - pypdf procesó {total_pages} páginas; '
            f'con texto útil en {len(chunks)} página(s), {len(selectable_text)} caracteres finales.'
        )
    except Exception as e:
        print(f'  - pypdf falló en {pdf_path}: {e}')

    if is_extracted_text_sufficient(selectable_text):
        print(f'  - pypdf exitoso ({len(selectable_text)} caracteres útiles)')
        return selectable_text
    if selectable_text:
        print(f'  - pypdf devolvió texto insuficiente ({len(selectable_text)} caracteres).')
    else:
        print('  - pypdf no pudo extraer texto util del PDF.')

    fitz_text = extract_text_from_pdf_with_pymupdf(pdf_path)
    if is_extracted_text_sufficient(fitz_text):
        print(f'  - PyMuPDF exitoso ({len(fitz_text)} caracteres útiles)')
        return fitz_text
    if fitz_text:
        print(f'  - PyMuPDF devolvió texto insuficiente ({len(fitz_text)} caracteres).')
    else:
        print('  - PyMuPDF no pudo extraer texto util del PDF.')

    print('  - Texto PDF no seleccionable o insuficiente; intentando OCR...')
    ocr_text = extract_text_from_pdf_with_ocr(pdf_path)
    if ocr_text:
        print(f'  - OCR exitoso ({len(ocr_text)} caracteres útiles)')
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

    tesseract_cmd = resolve_tesseract_command()
    if not tesseract_cmd:
        print('  - OCR falló: no se encontró ejecutable de Tesseract.')
        print('  - Consejo: instala Tesseract OCR o define TESSERACT_CMD en tu .env con la ruta a tesseract.exe')
        return ''

    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    tessdata_dir = resolve_tessdata_dir(tesseract_cmd)
    if tessdata_dir:
        current_prefix = str(os.getenv('TESSDATA_PREFIX', '')).strip().strip('"')
        if not current_prefix:
            os.environ['TESSDATA_PREFIX'] = tessdata_dir
            print(f'  - TESSDATA_PREFIX configurado automáticamente: {tessdata_dir}')
    else:
        print('  - Advertencia: no se detectó carpeta tessdata con idiomas OCR.')

    requested_lang = str(os.getenv('TESSERACT_LANG', ocr_lang)).strip() or ocr_lang
    available_langs = list_available_tesseract_languages(tessdata_dir)
    if available_langs:
        lang = resolve_ocr_lang(requested_lang, available_langs)
        if lang != requested_lang:
            print(
                f'  - Idioma OCR solicitado="{requested_lang}" no disponible. '
                f'Usando fallback="{lang}". Idiomas instalados: {", ".join(available_langs)}'
            )
    else:
        lang = requested_lang

    try:
        tesseract_version = str(pytesseract.get_tesseract_version())
        print(f'  - Tesseract operativo ({tesseract_cmd}) versión {tesseract_version}')
    except Exception as e:
        print(f'  - Tesseract falló al inicializar ({tesseract_cmd}): {e}')
        print('  - Consejo: instala Tesseract OCR o define TESSERACT_CMD en tu .env con la ruta a tesseract.exe')
        return ''

    print(f'  - Ejecutando OCR con idioma={lang}...')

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

    cleaned = clean_extracted_text('\n\n'.join(text_chunks))
    if cleaned:
        print(f'  - OCR extrajo {len(cleaned)} caracteres.')
    else:
        print('  - OCR ejecutado pero no detectó texto util.')
    return cleaned


def clean_extracted_text(text):
    """Normalize extracted text and remove noisy whitespace artifacts."""
    if text is None:
        return ''

    cleaned = str(text)
    cleaned = cleaned.replace('\r', '\n').replace('\xa0', ' ')
    cleaned = html_lib.unescape(cleaned)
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


def extract_observation_text(file_path):
    """Extract plain text from an observation document (PDF/HTML)."""
    if not file_path or not os.path.exists(file_path):
        return ''

    detected_type = detect_document_type_from_file(file_path)
    if detected_type == 'pdf':
        return extract_text_from_pdf(file_path)
    if detected_type == 'html':
        return extract_text_from_html(file_path)

    # Fallback for unknown extensions.
    pdf_text = extract_text_from_pdf(file_path)
    if is_extracted_text_sufficient(pdf_text):
        return pdf_text

    html_text = extract_text_from_html(file_path)
    if html_text:
        return html_text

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


def normalize_direct_statement(text):
    """Remove meta-style wrappers and keep a direct, concrete statement."""
    cleaned = clean_extracted_text(text)
    if not cleaned:
        return ''

    wrapper_patterns = [
        r'^(encontr[eé]|encontramos|identifiqu[eé]|determin[eé])\s+que\s+',
        r'^(el documento (?:indica|señala|menciona|establece))\s+que\s+',
        r'^(la observaci[oó]n(?:\s+principal)?(?:\s+es)?[:\-]?\s+)',
        r'^(la respuesta(?:\s+en\s+el\s+ice)?(?:\s+es)?[:\-]?\s+)',
        r'^(la persona\s+quiere\s+decir\s+que\s+)',
        r'^(el remitente\s+(?:plantea|señala|indica)\s+que\s+)',
    ]
    for pattern in wrapper_patterns:
        cleaned = re.sub(pattern, '', cleaned, flags=re.IGNORECASE)

    return cleaned.strip(' "\'')


def truncate_for_prompt(text, max_chars=1200):
    """Limit long text fragments before injecting them into prompts."""
    normalized = clean_extracted_text(text)
    if len(normalized) <= max_chars:
        return normalized
    return normalized[:max_chars].rstrip() + '...'


def is_openai_extraction_failure_text(text):
    """Detect the standard OpenAI fallback phrase for failed observation extraction."""
    normalized = normalize_text_token(text)
    return (
        'no se pudo extraer el contenido del documento de observación' in normalized
        or 'no se pudo extraer el contenido del documento de observacion' in normalized
    )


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


def download_file_from_drive(creds, file_id, save_path):
    """Backward-compatible wrapper: download a file from S3 by object key/URL."""
    if creds is None or not S3_BUCKET_NAME:
        return False

    try:
        key = extract_file_id_from_drive_url(file_id) or str(file_id or '').lstrip('/')
        if not key:
            print('  - Error downloading file from S3: key no válido')
            return False

        creds.download_file(S3_BUCKET_NAME, key, save_path)
        return True
    except Exception as e:
        print(f'  - Error downloading file from S3: {e}')
        return False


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
    # Returns {'content': str, 'content_summary': str,
    #          'answer_ice': str, 'answer_ice_source': str (URL del ICE o ''),
    #          'answer_expediente': str, 'answer_expediente_source': str (URL del expediente o '')}
    if not OPENAI_API_KEY:
        return {
            'content': 'No se pudo analizar (falta API key de OpenAI)',
            'content_summary': 'No se pudo analizar (falta API key de OpenAI)',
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
        local_observation_excerpt = truncate_for_prompt(local_observation_text, max_chars=4500) if local_observation_text else ''
        if local_observation_excerpt:
            print(f'    - Texto local extraído para apoyo ({len(local_observation_text)} caracteres)')
            local_observation_context = (
                '\n\nTexto extraído localmente del documento (incluye OCR si fue necesario). '
                'Úsalo como referencia adicional, priorizando siempre el archivo adjunto:\n'
                f'{local_observation_excerpt}\n'
            )
        else:
            local_observation_context = ''
        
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
    Resume la observación de manera clara, concisa y DIRECTA.

    Reglas de estilo obligatorias:
    - No uses frases meta como "encontré que", "el documento indica que", "la persona quiere decir que".
    - No expliques tu proceso.
    - Entrega solo la observación resumida final en una redacción directa.
    - Puede que haya más de una observacion dentro del documento adjunto, asi que puedes entregar un resumen de cada observación encontrada, pero siempre de forma concreta y directa, sin explicaciones ni introducciones.

Metadatos:
- Remitente: {observation_metadata.get('sender', 'N/A')}
- Destinatario: {observation_metadata.get('addressee', 'N/A')}
- Fecha: {observation_metadata.get('date', 'N/A')}

{local_observation_context}

    Extrae y resume la observación (o las observaciones )del documento adjunto (si no puedes extraer el contenido del documento o no es legible, quiero que solamente respondas textualmente "No se pudo extraer el contenido del documento de observación"):"""
        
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
        obs_content = normalize_direct_statement(messages.data[0].content[0].text.value.strip())
        if not obs_content:
            obs_content = 'No se pudo extraer el contenido del documento de observación'

        if is_openai_extraction_failure_text(obs_content) and local_observation_excerpt:
            print('    - Reintentando resumen usando texto extraído localmente...')
            fallback_prompt = f"""No lograste extraer el contenido desde el archivo adjunto.
Usa el siguiente texto extraído localmente para resumir la observación de forma directa y concreta.

Reglas obligatorias:
- No uses frases meta como "encontré que" o "el documento indica que".
- Entrega solo el resumen final.

Texto extraído localmente:
{local_observation_excerpt}

Si el texto sigue siendo ilegible o insuficiente, responde exactamente:
No se pudo extraer el contenido del documento de observación"""
            message = client.beta.threads.messages.create(
                thread_id=thread_id,
                role="user",
                content=fallback_prompt,
            )
            run = client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id)
            if run.status == 'completed':
                messages = client.beta.threads.messages.list(thread_id=thread_id)
                fallback_obs_content = normalize_direct_statement(messages.data[0].content[0].text.value.strip())
                if fallback_obs_content and not is_openai_extraction_failure_text(fallback_obs_content):
                    obs_content = fallback_obs_content
        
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
Entrega una respuesta concreta, clara y concisa.

Reglas de estilo obligatorias:
- Responde de forma directa.
- No uses frases como "encontré que", "se observa que", "el documento indica que".
- Entrega solo la respuesta final."""
            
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
            answer_ice = normalize_direct_statement(messages.data[0].content[0].text.value.strip())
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
                    print(f'      - No se pudo obtener la key de almacenamiento para {exp_name}, saltando...')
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
Entrega una respuesta concreta, clara y concisa.

Reglas de estilo obligatorias:
- Responde de forma directa.
- No uses frases como "encontré que", "se observa que", "el documento indica que".
- Entrega solo la respuesta final."""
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
                exp_answer = normalize_direct_statement(messages.data[0].content[0].text.value.strip())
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
            'content_summary': obs_content,
            'answer_ice': answer_ice,
            'answer_ice_source': answer_ice_source,
            'answer_expediente': answer_expediente,
            'answer_expediente_source': answer_expediente_source
        }
    
    except Exception as e:
        print(f'  - Error en análisis con OpenAI: {e}')
        return {
            'content': f'Error en análisis: {str(e)}',
            'content_summary': f'Error en análisis: {str(e)}',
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
            content_snippet = (
                pac_obs.get('content_summary', '')
                or pac_obs.get('content', '')
                or ''
            ).strip()
            content_snippet = truncate_for_prompt(content_snippet, max_chars=400)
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
                '- content: observación redactada en forma DIRECTA, concreta y precisa\n'
                '- answer: respuesta redactada en forma DIRECTA, concreta y precisa. \n\n'
                'Reglas de estilo para content y answer:\n'
                '- No uses frases meta como "encontré que", "se observa que", "la persona quiere decir que", "el documento indica que".\n'
                '- No expliques el proceso de análisis.\n'
                '- Entrega únicamente la observación y la respuesta finales, en lenguaje directo. Asegúrate de que tengas la respuesta completa. \n\n'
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
                'content': normalize_direct_statement(str(obs.get('content', ''))),
                'content_summary': normalize_direct_statement(str(obs.get('content', ''))),
                'content_source': 'ice_embedded_ai',
                'answer_ice': normalize_direct_statement(str(obs.get('answer', ''))),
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
    idx_folio = next((i for i, h in enumerate(headers) if 'folio' in h), None)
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
            folio = cols[idx_folio].get_text(strip=True) if idx_folio is not None and idx_folio < len(cols) else ''
            remitido = cols[idx_rem].get_text(strip=True) if idx_rem is not None and idx_rem < len(cols) else ''
            destinado = cols[idx_dest].get_text(strip=True) if idx_dest is not None and idx_dest < len(cols) else ''
            fecha = cols[idx_fecha].get_text(strip=True) if idx_fecha is not None and idx_fecha < len(cols) else ''
            result.append({
                'Documento': doc_text,
                'DocURL': doc_href,
                'Folio': folio,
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
    - N°, Folio, Nombre del documento, Remitido por, Destinatario, Fecha, URL Documento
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
            doc_name = ''
            if idx_documento is not None and idx_documento < len(cols):
                doc_link = cols[idx_documento].find('a', href=True)
                if doc_link:
                    doc_url = urljoin('https://seia.sea.gob.cl/', doc_link['href'])
                    doc_name = doc_link.get_text(' ', strip=True)
                else:
                    doc_name = cols[idx_documento].get_text(' ', strip=True)
            
            # Agregar TODAS las filas, incluso si tienen campos vacíos
            # Solo verificar que haya al menos una URL de documento
            if doc_url:
                result.append({
                    'N°': numero,
                    'Folio': folio,
                    'Nombre del documento': doc_name,
                    'Remitido por': remitido,
                    'Destinatario': destinatario,
                    'Fecha': fecha,
                    'URL Documento': doc_url
                })
        
        log(f'    ✓ Encontrados {len(result)} documentos de expediente')
        
    except Exception as e:
        log(f'    ⚠ Error extrayendo documentos de expediente: {e}')
    
    return result


def normalize_backend_date(value, default='1970-01-01'):
    """Convert common SEIA date formats to YYYY-MM-DD for backend payloads."""
    if value is None or pd.isna(value):
        return default

    text = str(value).strip()
    if not text:
        return default

    known_formats = [
        '%d/%m/%Y %H:%M:%S',
        '%d/%m/%Y',
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d',
    ]
    for fmt in known_formats:
        try:
            return datetime.strptime(text, fmt).strftime('%Y-%m-%d')
        except Exception:
            pass

    try:
        return pd.to_datetime(text, dayfirst=True, errors='raise').strftime('%Y-%m-%d')
    except Exception:
        return default


def normalize_backend_datetime(value):
    """Convert common SEIA date formats to ISO datetime for backend observation payloads."""
    if value is None or pd.isna(value):
        return datetime.utcnow().isoformat() + 'Z'

    text = str(value).strip()
    if not text:
        return datetime.utcnow().isoformat() + 'Z'

    known_formats = [
        '%d/%m/%Y %H:%M:%S',
        '%d/%m/%Y',
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d',
    ]
    for fmt in known_formats:
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.isoformat() + 'Z'
        except Exception:
            pass

    try:
        return pd.to_datetime(text, dayfirst=True, errors='raise').to_pydatetime().isoformat() + 'Z'
    except Exception:
        return datetime.utcnow().isoformat() + 'Z'


def safe_int(value):
    try:
        if value is None or pd.isna(value):
            return None
        as_text = str(value).strip()
        if not as_text:
            return None
        if re.fullmatch(r'\d+\.0+', as_text):
            as_text = as_text.split('.', 1)[0]
        return int(as_text)
    except Exception:
        return None


def chunk_text_for_embeddings(text, chunk_size=1200, chunk_overlap=150):
    """Split extracted text into overlapping chunks for embeddings."""
    normalized = clean_extracted_text(text)
    if not normalized:
        return []

    chunk_size = max(int(chunk_size or 1200), 200)
    chunk_overlap = max(int(chunk_overlap or 150), 0)
    if chunk_overlap >= chunk_size:
        chunk_overlap = max(0, chunk_size // 4)

    chunks = []
    start = 0
    length = len(normalized)

    while start < length:
        end = min(start + chunk_size, length)
        if end < length:
            split_at = normalized.rfind(' ', start, end)
            if split_at > start + int(chunk_size * 0.6):
                end = split_at

        chunk_text = normalized[start:end].strip()
        if chunk_text:
            chunks.append({
                'chunk_index': len(chunks),
                'text': chunk_text,
                'chunk_strategy': 'char-window-overlap',
                'start_char': start,
                'end_char': end,
            })

        if end >= length:
            break
        start = max(0, end - chunk_overlap)

    return chunks


def create_embeddings_for_chunks(client, chunks, model='text-embedding-3-small', dimensions=None, batch_size=32):
    """Create embeddings in batches using OpenAI embeddings API."""
    if not chunks:
        return []

    texts = [chunk.get('text', '') for chunk in chunks]
    vectors = []
    batch_size = max(int(batch_size or 32), 1)

    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        kwargs = {
            'model': model,
            'input': batch,
            'encoding_format': 'float',
        }
        if dimensions:
            kwargs['dimensions'] = int(dimensions)

        response = client.embeddings.create(**kwargs)
        ordered = sorted(response.data, key=lambda item: item.index)
        vectors.extend(item.embedding for item in ordered)

    return vectors


def infer_document_extension_from_url(url):
    lower = str(url or '').lower()
    if '.pdf' in lower:
        return '.pdf'
    if '.htm' in lower:
        return '.html'
    return '.html'


def collect_embedding_document_candidates(df_proyectos, df_observaciones, df_expediente, doc_types=None):
    """Build candidate documents (observaciones/ice/expediente) to embed."""
    selected_types = {str(v).strip().lower() for v in (doc_types or ['observacion', 'ice', 'expediente']) if str(v).strip()}
    candidates = []

    if 'observacion' in selected_types and isinstance(df_observaciones, pd.DataFrame) and not df_observaciones.empty:
        for idx, row in df_observaciones.iterrows():
            case_id = safe_int(row.get('ID Expediente'))
            download_url = str(row.get('URL documento descarga', '')).strip()
            original_url = str(row.get('URL documento original', '')).strip()
            if not case_id or not download_url:
                continue

            candidates.append({
                'document_type': 'observacion',
                'local_ref': f'observacion_{case_id}_{idx}',
                'project_case_id': case_id,
                'download_url': download_url,
                'original_url': original_url,
                'title': f"Observación {case_id} - {str(row.get('Remitente', '')).strip() or 'sin remitente'}",
                'submitted_at': normalize_backend_date(row.get('Fecha')),
                'uploaded_by': str(row.get('Remitente', '')).strip() or 'SEIA Scraper',
                'recipient': str(row.get('Destinatario', '')).strip(),
                'issuer': str(row.get('Remitente', '')).strip() or 'SEIA Scraper',
                'received_at': normalize_backend_datetime(row.get('Fecha')),
                'folio': str(row.get('Folio', '')).strip(),
            })

    if 'ice' in selected_types and isinstance(df_proyectos, pd.DataFrame) and not df_proyectos.empty:
        for idx, row in df_proyectos.iterrows():
            case_id = safe_int(row.get('ID Expediente'))
            download_url = str(row.get('URL ICE local', '')).strip()
            original_url = str(row.get('URL ICE original', '')).strip()
            if not case_id or not download_url:
                continue

            candidates.append({
                'document_type': 'ice',
                'local_ref': f'ice_{case_id}_{idx}',
                'project_case_id': case_id,
                'download_url': download_url,
                'original_url': original_url,
                'title': f"ICE {case_id} - {str(row.get('Nombre del Proyecto', '')).strip() or 'sin nombre'}",
                'submitted_at': normalize_backend_date(
                    row.get('Fecha Información') or row.get('Fecha Presentación Fecha de Ingreso')
                ),
                'uploaded_by': str(row.get('Titular', '')).strip() or 'SEIA Scraper',
                'recipient': '',
                'issuer': str(row.get('Titular', '')).strip() or 'SEIA Scraper',
                'received_at': normalize_backend_datetime(
                    row.get('Fecha Información') or row.get('Fecha Presentación Fecha de Ingreso')
                ),
                'folio': '',
            })

    if 'expediente' in selected_types and isinstance(df_expediente, pd.DataFrame) and not df_expediente.empty:
        for idx, row in df_expediente.iterrows():
            case_id = safe_int(row.get('ID Expediente'))
            download_url = str(row.get('URL documento descarga', '')).strip()
            original_url = str(row.get('URL Documento', '')).strip()
            if not case_id or not download_url:
                continue

            folio = str(row.get('Folio', '')).strip() or str(row.get('N°', '')).strip()
            document_name = str(row.get('Nombre del documento', '')).strip()
            candidates.append({
                'document_type': 'expediente',
                'local_ref': f'expediente_{case_id}_{idx}',
                'project_case_id': case_id,
                'download_url': download_url,
                'original_url': original_url,
                'title': document_name or f"Expediente {case_id} - Folio {folio or idx}",
                'submitted_at': normalize_backend_date(row.get('Fecha de generación / Fecha de Of. Partes')),
                'uploaded_by': str(row.get('Remitido por', '')).strip() or 'SEIA Scraper',
                'recipient': str(row.get('Destinatario', '')).strip(),
                'issuer': str(row.get('Remitido por', '')).strip() or 'SEIA Scraper',
                'received_at': normalize_backend_datetime(row.get('Fecha de generación / Fecha de Of. Partes')),
                'folio': folio,
            })

    dedup = {}
    for item in candidates:
        storage_key = extract_file_id_from_drive_url(item.get('download_url', '')) or item.get('download_url', '')
        if not storage_key:
            continue
        dedup[storage_key] = item

    return list(dedup.values())


def generate_embeddings_backend_json(
    df_proyectos,
    df_observaciones,
    df_expediente,
    creds,
    output_path=None,
    embedding_model='text-embedding-3-small',
    embedding_dimensions=None,
    chunk_size=1200,
    chunk_overlap=150,
    batch_size=32,
    doc_types=None,
    max_documents=None,
):
    """
    Build a backend-ready JSON package:
    - document create payloads
    - chunk create payload templates
    - chunk embedding payload templates
    - locally computed embedding vectors (OpenAI text-embedding-3-small)
    """
    if not OPENAI_API_KEY:
        print('⚠ No se puede generar embeddings: falta OPENAI_API_KEY')
        return None

    if creds is None:
        print('⚠ No se puede generar embeddings: cliente S3 no disponible para descargar documentos')
        return None

    candidates = collect_embedding_document_candidates(
        df_proyectos,
        df_observaciones,
        df_expediente,
        doc_types=doc_types,
    )
    if not candidates:
        print('⚠ No hay documentos candidatos para generar embeddings')
        return None

    if max_documents is not None:
        try:
            max_docs = max(1, int(max_documents))
            candidates = candidates[:max_docs]
        except Exception:
            pass

    print(f"\nGenerando embeddings para {len(candidates)} documento(s) con modelo {embedding_model}...")

    client = OpenAI(api_key=OPENAI_API_KEY)
    temp_dir = 'temp_embedding_docs'
    os.makedirs(temp_dir, exist_ok=True)

    payload = {
        'generated_at': datetime.utcnow().isoformat() + 'Z',
        'embedding_model': embedding_model,
        'embedding_dimensions': int(embedding_dimensions) if embedding_dimensions else None,
        'api_endpoints': {
            'core_root': BACKEND_CORE_API_ROOT,
            'docs_root': BACKEND_DOCS_API_ROOT,
            'documents_create': urljoin(BACKEND_DOCS_API_ROOT, 'documents/'),
            'document_chunks_create': urljoin(BACKEND_DOCS_API_ROOT, 'document-chunks/'),
            'document_chunk_embeddings_create': urljoin(BACKEND_DOCS_API_ROOT, 'document-chunk-embeddings/'),
            'observations_create': urljoin(BACKEND_CORE_API_ROOT, 'observations/'),
        },
        'posting_order': [
            '1) POST each documents_create payload and keep returned document_id',
            '2) POST each chunk payload template replacing document_id placeholder with returned document_id',
            '3) POST each embedding payload template replacing chunk_id placeholder with returned chunk_id',
            '4) Optionally use computed_embedding_vector from this file for local validation/debug',
        ],
        'documents': [],
        'summary': {
            'documents_total': 0,
            'documents_embedded': 0,
            'documents_skipped': 0,
            'chunks_total': 0,
            'embeddings_total': 0,
            'errors': [],
        }
    }

    try:
        for idx, candidate in enumerate(candidates, 1):
            local_ref = candidate.get('local_ref', f'doc_{idx}')
            download_url = candidate.get('download_url', '')
            storage_key = extract_file_id_from_drive_url(download_url) or ''
            extension_guess = infer_document_extension_from_url(download_url)
            local_tmp_path = os.path.join(temp_dir, f'{local_ref}{extension_guess}')

            payload['summary']['documents_total'] += 1
            print(f"  [{idx}/{len(candidates)}] Procesando {local_ref}...")

            if not storage_key:
                payload['summary']['documents_skipped'] += 1
                payload['summary']['errors'].append(f"{local_ref}: URL de descarga inválida")
                continue

            if not download_file_from_drive(creds, storage_key, local_tmp_path):
                payload['summary']['documents_skipped'] += 1
                payload['summary']['errors'].append(f"{local_ref}: error descargando documento")
                continue

            try:
                detected_doc_type = detect_document_type_from_file(local_tmp_path)
                local_tmp_path = normalize_local_document_path(local_tmp_path, detected_doc_type)
                extracted_text = extract_observation_text(local_tmp_path)
            finally:
                try:
                    os.remove(local_tmp_path)
                except Exception:
                    pass

            if not clean_extracted_text(extracted_text):
                payload['summary']['documents_skipped'] += 1
                payload['summary']['errors'].append(f"{local_ref}: sin texto extraíble")
                continue

            chunks = chunk_text_for_embeddings(
                extracted_text,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
            if not chunks:
                payload['summary']['documents_skipped'] += 1
                payload['summary']['errors'].append(f"{local_ref}: sin chunks válidos")
                continue

            try:
                vectors = create_embeddings_for_chunks(
                    client,
                    chunks,
                    model=embedding_model,
                    dimensions=embedding_dimensions,
                    batch_size=batch_size,
                )
            except Exception as e:
                payload['summary']['documents_skipped'] += 1
                payload['summary']['errors'].append(f"{local_ref}: error creando embeddings ({e})")
                continue

            if len(vectors) != len(chunks):
                payload['summary']['documents_skipped'] += 1
                payload['summary']['errors'].append(
                    f"{local_ref}: mismatch chunks({len(chunks)}) vs embeddings({len(vectors)})"
                )
                continue

            local_filename = f"{local_ref}{os.path.splitext(local_tmp_path)[1] or extension_guess}"
            document_entry = {
                'local_document_ref': local_ref,
                'document_type': candidate.get('document_type', ''),
                'source_urls': {
                    'download_url': download_url,
                    'original_url': candidate.get('original_url', ''),
                },
                'documents_create_payload': {
                    'project_case_id': candidate.get('project_case_id'),
                    'original_filename': local_filename,
                    'bucket_key': storage_key,
                    'title': candidate.get('title', local_ref),
                    'sea_submitted_at': candidate.get('submitted_at', normalize_backend_date(datetime.utcnow())),
                    'uploaded_by': candidate.get('uploaded_by', 'SEIA Scraper'),
                    'recipient': candidate.get('recipient', ''),
                },
                'core_observation_create_payload_template': {
                    'project_case_id': candidate.get('project_case_id'),
                    'folio': candidate.get('folio', ''),
                    'issuer': candidate.get('issuer', candidate.get('uploaded_by', 'SEIA Scraper')),
                    'received_at': candidate.get('received_at', normalize_backend_datetime(datetime.utcnow())),
                    'recipient': candidate.get('recipient', ''),
                    'content': truncate_for_prompt(extracted_text, max_chars=8000),
                    'answer': '',
                },
                'chunks': [],
            }

            for chunk, vector in zip(chunks, vectors):
                chunk_ref = f"{local_ref}_chunk_{chunk.get('chunk_index', 0)}"
                document_entry['chunks'].append({
                    'local_chunk_ref': chunk_ref,
                    'document_chunk_create_payload_template': {
                        'document_id': '<SET_WITH_DOCUMENT_CREATE_RESPONSE_ID>',
                        'chunk_index': chunk.get('chunk_index'),
                        'text': chunk.get('text', ''),
                        'chunk_strategy': chunk.get('chunk_strategy', 'char-window-overlap'),
                        'start_char': chunk.get('start_char'),
                        'end_char': chunk.get('end_char'),
                    },
                    'document_chunk_embedding_create_payload_template': {
                        'chunk_id': '<SET_WITH_CHUNK_CREATE_RESPONSE_ID>',
                        'source_text': chunk.get('text', ''),
                    },
                    'computed_embedding_vector': vector,
                    'computed_embedding_meta': {
                        'model': embedding_model,
                        'dimensions': len(vector),
                        'encoding_format': 'float',
                    }
                })

            payload['documents'].append(document_entry)
            payload['summary']['documents_embedded'] += 1
            payload['summary']['chunks_total'] += len(chunks)
            payload['summary']['embeddings_total'] += len(chunks)
    finally:
        try:
            os.rmdir(temp_dir)
        except Exception:
            pass

    if not output_path:
        output_path = os.path.join(
            get_analysis_json_dir(),
            f'payload_embeddings_backend_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
        )

    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f'✓ JSON de embeddings backend guardado: {output_path}')
    print(
        f"  - Documentos embebidos: {payload['summary']['documents_embedded']}/"
        f"{payload['summary']['documents_total']}"
    )
    print(f"  - Chunks generados: {payload['summary']['chunks_total']}")

    return output_path


def scrape(headless, out_xlsx, max_pages=None, presentacion_min=None, presentacion_max=None,
           skip_analysis=False, incremental=False, filters=None, project_sector='mineria',
           generate_embeddings_json=False, embeddings_json_out=None,
           embedding_model=OPENAI_EMBEDDING_MODEL_DEFAULT, embedding_dimensions=None,
           embedding_chunk_size=1200, embedding_chunk_overlap=150, embedding_batch_size=32,
           embedding_doc_types=None, embedding_max_docs=None): # Main scraping function
    session = requests.Session()
    session.headers.update({'User-Agent': 'Mozilla/5.0 (compatible; SEIA-scraper/1.0)'} )
    active_filters = dict(filters or FILTERS)

    all_projects = []
    page = 1
    per_page = 17 #50 original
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
    print(f"Usando filtros: sector={project_sector}, id_tipoexpediente={active_filters.get('id_tipoexpediente', '')}")
    while True:
        payload = { # AJAX search parameters
            'nombre': '',
            'titular': '',
            'folio': '',
            'selectRegion': active_filters['selectRegion'],
            'selectComuna': '',
            'tipoPresentacion': active_filters['tipoPresentacion'],
            'projectStatus': active_filters['projectStatus'],
            'PresentacionMin': presentacion_min or '',
            'PresentacionMax': presentacion_max or '',
            'CalificaMin': '',
            'CalificaMax': '',
            'sectores_economicos': '',
            'razoningreso': '',
            'id_tipoexpediente': active_filters['id_tipoexpediente'],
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
    print('Cargando mapeo de tipologías para resolver regulación...')
    tipologia_regulation_lookup = fetch_tipologia_regulation_lookup(session)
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
                descripcion_tipologia = meta.get('DESCRIPCION_TIPOLOGIA') or ''
                regulacion = resolve_project_regulation(
                    tipo_proy,
                    descripcion_tipologia,
                    tipologia_regulation_lookup,
                    active_filters.get('id_tipoexpediente', ''),
                )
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
                    'Regulación': regulacion,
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
                descripcion_tipologia = meta.get('DESCRIPCION_TIPOLOGIA') or ''
                regulacion = resolve_project_regulation(
                    tipo_proy,
                    descripcion_tipologia,
                    tipologia_regulation_lookup,
                    active_filters.get('id_tipoexpediente', ''),
                )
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
                    'Regulación': regulacion,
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
                    
                    # Keep existing URL ICE local only if it's already S3.
                    existing_ice_local = existing.get('URL ICE local', '')
                    if existing_ice_local and is_s3_file_url(str(existing_ice_local)):
                        project_data['URL ICE local'] = existing_ice_local
                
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
                        'Folio': d.get('Folio',''),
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
                            
                            # Keep existing downloaded URL only if it's already S3.
                            existing_obs_download_url = existing_obs.get('URL documento descarga', '')
                            if existing_obs_download_url and is_s3_file_url(str(existing_obs_download_url)):
                                obs_data['URL documento descarga'] = existing_obs_download_url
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
                descripcion_tipologia = meta.get('DESCRIPCION_TIPOLOGIA') or ''
                regulacion = resolve_project_regulation(
                    tipo_proy,
                    descripcion_tipologia,
                    tipologia_regulation_lookup,
                    active_filters.get('id_tipoexpediente', ''),
                )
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
                    'Regulación': regulacion,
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
                            'Nombre del documento': exp_doc.get('Nombre del documento', ''),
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
                                
                                # Keep existing downloaded URL only if it's already S3.
                                existing_exp_download_url = existing_exp.get('URL documento descarga', '')
                                if existing_exp_download_url and is_s3_file_url(str(existing_exp_download_url)):
                                    exp_data['URL documento descarga'] = existing_exp_download_url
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
    df_proyectos = ensure_dataframe_columns(pd.DataFrame(rows_out), PROYECTOS_REQUIRED_COLUMNS)
    df_observaciones = ensure_dataframe_columns(pd.DataFrame(rows_observaciones), OBSERVACIONES_REQUIRED_COLUMNS)
    df_expediente = ensure_dataframe_columns(pd.DataFrame(rows_expediente), EXPEDIENTE_REQUIRED_COLUMNS)
    
    print(f'\nDataFrames created:')
    print(f'  - Proyectos: {len(df_proyectos)} rows')
    print(f'  - Observaciones: {len(df_observaciones)} rows')
    print(f'  - Expediente: {len(df_expediente)} rows')
    print(f'  - Observaciones: {len(df_observaciones)} rows')
    
    # Initialize S3 client and prefixes for this sector
    print('\nConfigurando almacenamiento S3...')
    creds = None
    if not S3_BUCKET_NAME:
        print('⚠ No se encontró S3_BUCKET_NAME en variables de entorno. No se subirán/descargarán documentos.')
    else:
        try:
            creds = create_s3_client()
            print(f'✓ Cliente S3 inicializado (bucket: {S3_BUCKET_NAME})')
        except Exception as e:
            print(f'⚠ Error inicializando S3: {e}')
            print('  Continuando sin acceso a documentos en almacenamiento')

    obs_storage_prefix = build_storage_prefix(project_sector, S3_OBSERVACIONES_DIR)
    ice_storage_prefix = build_storage_prefix(project_sector, S3_ICE_DIR)
    exp_storage_prefix = build_storage_prefix(project_sector, S3_EXPEDIENTE_DIR)
    json_storage_prefix = build_storage_prefix(project_sector, S3_JSON_DIR)
    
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
                
                # Try to upload to S3
                # In incremental mode, check if file already exists in existing data
                skip_upload = False
                if incremental:
                    # Use same key format as comparison: expediente_id + URL original
                    obs_key = f"{expediente_id}|{row.get('URL documento original', '')}"
                    if obs_key in existing_observaciones:
                        existing_url = existing_observaciones[obs_key].get('URL documento descarga', '')
                        if existing_url and is_s3_file_url(str(existing_url)):
                            # File already uploaded, reuse URL
                            drive_url = existing_url
                            skip_upload = True
                            print(f'    ✓ Usando archivo existente de S3')
                
                if not skip_upload:
                    drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, obs_storage_prefix, skip_if_exists=incremental)
                
                if drive_url:
                    df_observaciones.at[idx, 'URL documento descarga'] = drive_url
                    uploaded_count += 1
                    print(f'    ✓ Subido a S3: {final_filename}')
                    
                    # Clean up temp file
                    try:
                        os.remove(final_temp_path)
                    except:
                        pass
                    break
                else:
                    # Upload failed, retry after backoff
                    backoff = min(60, 3 * (2 ** (attempt - 1)))
                    print(f"    - Error subiendo a S3, reintentando en {backoff}s...")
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
                    
                    # Try to upload to S3
                    # Check if ICE already uploaded in incremental mode
                    skip_upload = False
                    if incremental and expediente_id in existing_proyectos:
                        existing_ice_url = existing_proyectos[expediente_id].get('URL ICE local', '')
                        if existing_ice_url and is_s3_file_url(str(existing_ice_url)):
                            drive_url = existing_ice_url
                            skip_upload = True
                            print(f'    ✓ Usando ICE existente de S3')
                    
                    if not skip_upload:
                        drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, ice_storage_prefix, skip_if_exists=incremental)
                    if drive_url:
                        df_proyectos.at[idx, 'URL ICE local'] = drive_url
                        ice_uploaded_count += 1
                        print(f'    ✓ Subido a S3: {final_filename}')
                        
                        # Clean up temp file
                        try:
                            os.remove(final_temp_path)
                        except:
                            pass
                        break
                    else:
                        # Upload failed, retry after backoff
                        backoff = min(60, 3 * (2 ** (attempt - 1)))
                        print(f"    - Error subiendo a S3, reintentando en {backoff}s...")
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
                
                # Try to upload to S3
                # In incremental mode, check if file already exists in existing data
                skip_upload = False
                if incremental:
                    exp_key = f"{expediente_id}|{row.get('URL Documento', '')}"
                    if exp_key in existing_expediente:
                        existing_url = existing_expediente[exp_key].get('URL documento descarga', '')
                        if existing_url and is_s3_file_url(str(existing_url)):
                            drive_url = existing_url
                            skip_upload = True
                            print(f'    ✓ Usando archivo existente de S3')
                
                if not skip_upload:
                    drive_url = upload_file_to_drive(creds, final_temp_path, final_filename, exp_storage_prefix, skip_if_exists=incremental)
                
                if drive_url:
                    df_expediente.at[idx, 'URL documento descarga'] = drive_url
                    expediente_uploaded_count += 1
                    print(f'    ✓ Subido a S3: {final_filename}')
                    
                    # Clean up temp file
                    try:
                        os.remove(final_temp_path)
                    except:
                        pass
                    break
                else:
                    # Upload failed, retry after backoff
                    backoff = min(60, 3 * (2 ** (attempt - 1)))
                    print(f"    - Error subiendo a S3, reintentando en {backoff}s...")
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
        if "No se encontró 'credentials.json'" in str(e):
            print('  (Google Sheets no se actualizó; puede seguir mostrando URLs antiguas de Drive)')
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
        if generate_embeddings_json:
            print('\n⚠ Análisis con OpenAI omitido (modo --mode scrape), pero se generará JSON de embeddings.')
            generate_embeddings_backend_json(
                df_proyectos,
                df_observaciones,
                df_expediente,
                creds,
                output_path=embeddings_json_out,
                embedding_model=embedding_model,
                embedding_dimensions=embedding_dimensions,
                chunk_size=embedding_chunk_size,
                chunk_overlap=embedding_chunk_overlap,
                batch_size=embedding_batch_size,
                doc_types=embedding_doc_types,
                max_documents=embedding_max_docs,
            )
        else:
            print('\n⚠ Análisis con OpenAI omitido (modo --mode scrape)')
        return
    
    if creds and OPENAI_API_KEY and not df_proyectos.empty:
        print('\n' + '='*60)
        print('ANÁLISIS DE OBSERVACIONES E ICE CON OPENAI')
        print('='*60)

        analysis_json_dir = get_analysis_json_dir()
        
        # Load existing analysis if in incremental mode
        existing_analysis = {}
        existing_ice_embedded_by_project = {}
        existing_ice_checked_by_project = {}
        analysis_stats = {'reused': 0, 'new': 0, 'failed': 0}
        if incremental:
            # Find most recent JSON file
            json_files = sorted([
                f for f in os.listdir(analysis_json_dir)
                if f.startswith('analisis_observaciones_') and f.endswith('.json')
            ])
            if json_files:
                latest_json = json_files[-1]
                latest_json_path = os.path.join(analysis_json_dir, latest_json)
                print(f'\n🔄 MODO INCREMENTAL: Cargando análisis existente de {latest_json_path}')
                try:
                    with open(latest_json_path, 'r', encoding='utf-8') as f:
                        prev_analysis = json.load(f)
                    
                    # Index by project_id and stable/legacy observation URL keys.
                    for proj in prev_analysis.get('projects', []):
                        proj_id = normalize_project_id(proj.get('id', ''))
                        proj_obs = proj.get('observations', [])
                        ice_obs_prev = []
                        for obs in proj_obs:
                            index_existing_analysis_entry(existing_analysis, proj_id, obs)
                            if is_ice_embedded_analysis_observation(obs):
                                ice_obs_prev.append(obs)

                        ice_checked_prev = proj.get('ice_embedded_checked', None)
                        if ice_checked_prev is None:
                            tiene_ice_prev = str(proj.get('tiene_ice', '')).strip().lower()
                            ice_checked_prev = tiene_ice_prev in ('si', 'sí', 'yes', 'true', '1')
                        else:
                            ice_checked_prev = str(ice_checked_prev).strip().lower() in ('si', 'sí', 'yes', 'true', '1')

                        if proj_id:
                            existing_ice_checked_by_project[proj_id] = bool(ice_checked_prev)
                            if ice_checked_prev:
                                existing_ice_embedded_by_project[proj_id] = ice_obs_prev
                    
                    print(f'  ✓ Cargados {len(existing_analysis)} análisis existentes')
                    print(f'  ✓ Reutilizando archivo de análisis previo: {latest_json_path}')
                except Exception as e:
                    print(f'  ⚠ Error cargando análisis previo: {e}')
                    existing_analysis = {}
                    existing_ice_embedded_by_project = {}
                    existing_ice_checked_by_project = {}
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
            expediente_id = normalize_project_id(proyecto.get('ID Expediente', ''))
            nombre_proyecto = proyecto.get('Nombre del Proyecto', '')
            url_proyecto = proyecto.get('URL Proyecto (Participación ciudadana)', '')
            
            print(f'\n[{proj_idx+1}/{len(df_proyectos)}] Analizando proyecto: {expediente_id}')
            
            # Get observations for this project
            obs_proyecto = filter_dataframe_by_expediente_id(df_observaciones, expediente_id)
            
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
                exp_proyecto = filter_dataframe_by_expediente_id(df_expediente, expediente_id)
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
                obs_url_original = obs.get('URL documento original', '')
                
                # Check if analysis already exists in incremental mode
                if incremental and existing_analysis:
                    cached_obs = find_existing_analysis_entry_with_metadata(
                        existing_analysis,
                        expediente_id,
                        obs_url_descarga,
                        obs_url_original,
                        sender=obs.get('Remitente', ''),
                        addressee=obs.get('Destinatario', ''),
                        date=obs.get('Fecha', ''),
                    )
                    if cached_obs:
                        print(
                            f'  - Observación {obs_idx}: ♻ Usando análisis previo '
                            '(sin nueva búsqueda en ICE/Expediente)'
                        )
                        cached_obs_copy = dict(cached_obs)
                        cached_obs_copy.setdefault('folio', str(obs.get('Folio', '')))
                        cached_obs_copy.setdefault('content_summary', str(cached_obs_copy.get('content', '')))
                        cached_obs_copy.setdefault('content_source', 'legacy')

                        extracted_cached_text = ''
                        cached_file_id = extract_file_id_from_drive_url(obs_url_descarga)
                        if cached_file_id:
                            cached_ext = '.pdf' if '.pdf' in str(obs_url_descarga).lower() else '.html'
                            cached_file_path = os.path.join(
                                temp_analysis_dir,
                                f'{expediente_id}_obs_cached_{obs_idx}{cached_ext}'
                            )
                            if download_file_from_drive(creds, cached_file_id, cached_file_path):
                                cached_type = detect_document_type_from_file(cached_file_path)
                                cached_file_path = normalize_local_document_path(cached_file_path, cached_type)
                                extracted_cached_text = extract_observation_text(cached_file_path)
                                try:
                                    os.remove(cached_file_path)
                                except Exception:
                                    pass

                        if extracted_cached_text:
                            cached_obs_copy['content'] = extracted_cached_text
                            cached_obs_copy['content_source'] = 'document_text'
                            print('    - Texto de observación extraído desde documento (reutilizando respuestas previas)')
                        elif not cached_obs_copy.get('content'):
                            cached_obs_copy['content'] = 'No se pudo extraer el contenido del documento de observación'
                            cached_obs_copy['content_source'] = 'no_extraido'

                        observations_analysis.append(cached_obs_copy)
                        analysis_stats['reused'] += 1
                        continue
                
                print(f'  - Analizando observación {obs_idx}...')
                
                if not obs_url_descarga:
                    observations_analysis.append({
                        'folio': str(obs.get('Folio', '')),
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs.get('URL documento descarga', '')),
                        'URL_doc_original': str(obs.get('URL documento original', '')),
                        'content': 'Documento no descargado',
                        'content_summary': 'No se pudo analizar (documento no descargado)',
                        'content_source': 'no_descargado',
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
                        'folio': str(obs.get('Folio', '')),
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs_url_descarga),
                        'URL_doc_original': str(obs.get('URL documento original', '')),
                        'content': 'Error: No se pudo extraer ID del documento',
                        'content_summary': 'No se pudo analizar',
                        'content_source': 'error_id',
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

                    print('    - Extrayendo texto del documento (PDF/HTML)...')
                    extracted_text = extract_observation_text(obs_file_path)
                    if extracted_text:
                        print(f'      ✓ Texto extraído ({len(extracted_text)} caracteres)')
                        content_source = 'document_text'
                    else:
                        extracted_text = 'No se pudo extraer el contenido del documento de observación'
                        content_source = 'no_extraido'
                        print('      ⚠ No se pudo extraer texto del documento')
                    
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

                    content_summary = normalize_direct_statement(
                        analysis.get('content_summary', analysis.get('content', ''))
                    )
                    if not content_summary:
                        content_summary = 'No se pudo extraer el contenido del documento de observación'
                    
                    observations_analysis.append({
                        'folio': str(obs.get('Folio', '')),
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs_url_descarga),
                        'URL_doc_original': str(obs.get('URL documento original', '')),
                        'content': extracted_text,
                        'content_summary': content_summary,
                        'content_source': content_source,
                        'answer_ice': normalize_direct_statement(analysis.get('answer_ice', '')),
                        'answer_ice_source': analysis.get('answer_ice_source', ''),
                        'answer_expediente': normalize_direct_statement(analysis.get('answer_expediente', '')),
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
                        'folio': str(obs.get('Folio', '')),
                        'sender': str(obs.get('Remitente', '')),
                        'addressee': str(obs.get('Destinatario', '')),
                        'date': str(obs.get('Fecha', '')),
                        'URL_doc': str(obs_url_descarga),
                        'URL_doc_original': str(obs.get('URL documento original', '')),
                        'content': 'Error al descargar documento',
                        'content_summary': 'No se pudo analizar',
                        'content_source': 'error_descarga',
                        'answer_ice': 'No se pudo analizar',
                        'answer_ice_source': '',
                        'answer_expediente': 'No se pudo analizar',
                        'answer_expediente_source': ''
                    })
                    analysis_stats['failed'] += 1
            
            # Extract observations embedded in the ICE document itself
            ice_embedded_checked = False
            ice_embedded_reused = False
            project_key = normalize_project_id(expediente_id)
            if incremental and existing_ice_checked_by_project.get(project_key, False):
                ice_embedded_checked = True
                ice_embedded_reused = True
                ice_embedded_obs = existing_ice_embedded_by_project.get(project_key, [])
                print(
                    f'  - ♻ Usando análisis previo de observaciones embebidas ICE '
                    f'({len(ice_embedded_obs)} encontradas previamente)'
                )
            elif ice_file_path and os.path.exists(ice_file_path) and OPENAI_API_KEY:
                ice_embedded_checked = True
                log(f'  - Buscando observaciones embebidas en el documento ICE...')
                ice_embedded_obs = extract_ice_observations_with_openai(
                    ice_file_path, expediente_id,
                    pac_observations=observations_analysis,
                    temp_dir=temp_analysis_dir
                )
            else:
                ice_embedded_obs = []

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
            elif ice_embedded_checked:
                if ice_embedded_reused:
                    log('    - No se encontraron observaciones embebidas en el ICE (resultado reutilizado)')
                else:
                    log('    - No se encontraron observaciones embebidas en el ICE (resultado del análisis actual)')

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
                'tipo_presentacion': str(proyecto.get('Tipo de Presentación', '')),
                'region': str(proyecto.get('Región', '')),
                'comuna': str(proyecto.get('Comuna', '')),
                'tipo_proyecto': str(proyecto.get('Tipo de Proyecto', '')),
                'regulacion': str(proyecto.get('Regulación', '')),
                'inversion_mmusd': str(proyecto.get('Inversión (MMU$)', '')),
                'fecha_presentacion_fecha_ingreso': str(proyecto.get('Fecha Presentación Fecha de Ingreso', '')),
                'fecha_informacion': str(proyecto.get('Fecha Información', '')),
                'titular': str(proyecto.get('Titular', '')),
                'estado': str(proyecto.get('Estado del Proyecto', '')),
                'recursos_administrativos': str(proyecto.get('Recursos Administrativos', '')),
                'tiene_ice': str(proyecto.get('Existe ICE', '')),
                'url_ice': str(proyecto.get('URL ICE local', '')),
                'ice_embedded_checked': 'Sí' if ice_embedded_checked else 'No',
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
                    obs_url_doc = obs.get('URL_doc', '')
                    obs_url_original = obs.get('URL_doc_original', '')
                    set_analysis_map_value(
                        respuesta_ice_map,
                        proj_id,
                        obs_url_doc,
                        obs_url_original,
                        has_ice_response(obs.get('answer_ice', '')),
                    )
                    set_analysis_map_value(
                        fuente_ice_map,
                        proj_id,
                        obs_url_doc,
                        obs_url_original,
                        obs.get('answer_ice_source', ''),
                    )
                    set_analysis_map_value(
                        respuesta_exp_map,
                        proj_id,
                        obs_url_doc,
                        obs_url_original,
                        'Sí' if obs.get('answer_expediente_source', '') else 'No',
                    )
                    set_analysis_map_value(
                        fuente_exp_map,
                        proj_id,
                        obs_url_doc,
                        obs_url_original,
                        obs.get('answer_expediente_source', ''),
                    )
            # All rows already in df_observaciones come from the PAC table
            df_observaciones['Fuente Observación'] = 'Participación Ciudadana'
            df_observaciones['Respuesta ICE'] = df_observaciones.apply(
                lambda row: get_analysis_map_value(
                    respuesta_ice_map,
                    row.get('ID Expediente', ''),
                    row.get('URL documento descarga', ''),
                    row.get('URL documento original', ''),
                    'No',
                ),
                axis=1
            )
            df_observaciones['Fuente Respuesta ICE'] = df_observaciones.apply(
                lambda row: get_analysis_map_value(
                    fuente_ice_map,
                    row.get('ID Expediente', ''),
                    row.get('URL documento descarga', ''),
                    row.get('URL documento original', ''),
                    '',
                ),
                axis=1
            )
            df_observaciones['Respuesta Expediente'] = df_observaciones.apply(
                lambda row: get_analysis_map_value(
                    respuesta_exp_map,
                    row.get('ID Expediente', ''),
                    row.get('URL documento descarga', ''),
                    row.get('URL documento original', ''),
                    'No',
                ),
                axis=1
            )
            df_observaciones['Fuente Respuesta Expediente'] = df_observaciones.apply(
                lambda row: get_analysis_map_value(
                    fuente_exp_map,
                    row.get('ID Expediente', ''),
                    row.get('URL documento descarga', ''),
                    row.get('URL documento original', ''),
                    '',
                ),
                axis=1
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
                    if "No se encontró 'credentials.json'" in str(e):
                        log('  (Google Sheets no se actualizó; la tabla remota puede tener URLs antiguas de Drive)')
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
                if "No se encontró 'credentials.json'" in str(e):
                    log('  (Google Sheets no se actualizó; la tabla remota puede tener URLs antiguas de Drive)')
        
        # Save JSON to file
        json_filename = f'analisis_observaciones_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
        json_path = os.path.join(analysis_json_dir, json_filename)
        
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(analysis_results, f, ensure_ascii=False, indent=2)
        
        print(f'\n✓ JSON generado: {json_path}')
        
        # Show analysis statistics if incremental mode
        if incremental:
            print(f'\n📊 Estadísticas de análisis:')
            print(f'  - Análisis reutilizados: {analysis_stats["reused"]}')
            print(f'  - Análisis nuevos: {analysis_stats["new"]}')
            if analysis_stats['failed'] > 0:
                print(f'  - Fallos: {analysis_stats["failed"]}')
        
        # Upload JSON to S3
        print(f'\nSubiendo JSON a S3...')
        try:
            if not creds:
                raise RuntimeError('Cliente S3 no disponible')
            json_s3_url = upload_file_to_drive(
                creds,
                json_path,
                json_filename,
                json_storage_prefix,
                skip_if_exists=False,
            )
            if not json_s3_url:
                raise RuntimeError('No se pudo obtener URL de JSON en S3')

            print(f'✓ JSON subido a S3: {json_s3_url}')
            print(f'✓ JSON local conservado para incremental: {json_path}')

        except Exception as e:
            print(f'✗ Error subiendo JSON a S3: {e}')
            print(f'  El archivo JSON se guardó localmente: {json_path}')

        if generate_embeddings_json:
            generate_embeddings_backend_json(
                df_proyectos,
                df_observaciones,
                df_expediente,
                creds,
                output_path=embeddings_json_out,
                embedding_model=embedding_model,
                embedding_dimensions=embedding_dimensions,
                chunk_size=embedding_chunk_size,
                chunk_overlap=embedding_chunk_overlap,
                batch_size=embedding_batch_size,
                doc_types=embedding_doc_types,
                max_documents=embedding_max_docs,
            )
    
    elif not OPENAI_API_KEY:
        print('\n⚠ No se realizó análisis con OpenAI (falta API key)')
        print('  Crea un archivo .env con: OPENAI_API_KEY=tu_api_key')


def analyze_from_excel(excel_path, incremental=False, project_sector='mineria',
                       generate_embeddings_json=False, embeddings_json_out=None,
                       embedding_model=OPENAI_EMBEDDING_MODEL_DEFAULT, embedding_dimensions=None,
                       embedding_chunk_size=1200, embedding_chunk_overlap=150, embedding_batch_size=32,
                       embedding_doc_types=None, embedding_max_docs=None):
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
    
    df_proyectos = ensure_dataframe_columns(df_proyectos, PROYECTOS_REQUIRED_COLUMNS)
    df_observaciones = ensure_dataframe_columns(df_observaciones, OBSERVACIONES_REQUIRED_COLUMNS)
    df_expediente = ensure_dataframe_columns(df_expediente, EXPEDIENTE_REQUIRED_COLUMNS)

    json_storage_prefix = build_storage_prefix(project_sector, S3_JSON_DIR)

    # Initialize S3 access for document download/upload
    creds = None
    if not S3_BUCKET_NAME:
        print('⚠ No se encontró S3_BUCKET_NAME. No se descargarán documentos.')
    else:
        try:
            creds = create_s3_client()
            print(f'✓ Cliente S3 inicializado (bucket: {S3_BUCKET_NAME})')
        except Exception as e:
            print(f'⚠ Error inicializando S3: {e}')
            print('  Continuando sin acceso a documentos')
            creds = None
    
    print('\n' + '='*60)
    print('ANÁLISIS DE OBSERVACIONES E ICE CON OPENAI')
    print('='*60)

    analysis_json_dir = get_analysis_json_dir()
    
    # Load existing analysis only when running in incremental mode
    existing_analysis = {}
    existing_ice_embedded_by_project = {}
    existing_ice_checked_by_project = {}
    analysis_stats = {'reused': 0, 'new': 0, 'failed': 0}
    if incremental:
        json_files = sorted([
            f for f in os.listdir(analysis_json_dir)
            if f.startswith('analisis_observaciones_') and f.endswith('.json')
        ])
        if json_files:
            latest_json = json_files[-1]
            latest_json_path = os.path.join(analysis_json_dir, latest_json)
            print(f'\n🔄 MODO INCREMENTAL: Cargando análisis existente de {latest_json_path}')
            try:
                with open(latest_json_path, 'r', encoding='utf-8') as f:
                    prev_analysis = json.load(f)
                
                # Index by project_id and stable/legacy observation URL keys.
                for proj in prev_analysis.get('projects', []):
                    proj_id = normalize_project_id(proj.get('id', ''))
                    proj_obs = proj.get('observations', [])
                    ice_obs_prev = []
                    for obs in proj_obs:
                        index_existing_analysis_entry(existing_analysis, proj_id, obs)
                        if is_ice_embedded_analysis_observation(obs):
                            ice_obs_prev.append(obs)

                    ice_checked_prev = proj.get('ice_embedded_checked', None)
                    if ice_checked_prev is None:
                        tiene_ice_prev = str(proj.get('tiene_ice', '')).strip().lower()
                        ice_checked_prev = tiene_ice_prev in ('si', 'sí', 'yes', 'true', '1')
                    else:
                        ice_checked_prev = str(ice_checked_prev).strip().lower() in ('si', 'sí', 'yes', 'true', '1')

                    if proj_id:
                        existing_ice_checked_by_project[proj_id] = bool(ice_checked_prev)
                        if ice_checked_prev:
                            existing_ice_embedded_by_project[proj_id] = ice_obs_prev
                
                print(f'  ✓ Cargados {len(existing_analysis)} análisis existentes')
                print(f'  ✓ Reutilizando archivo de análisis previo: {latest_json_path}')
                print(f'  ℹ Solo se analizarán observaciones nuevas o sin análisis previo')
            except Exception as e:
                print(f'  ⚠ Error cargando análisis previo: {e}')
                existing_analysis = {}
                existing_ice_embedded_by_project = {}
                existing_ice_checked_by_project = {}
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
        expediente_id = normalize_project_id(proyecto.get('ID Expediente', ''))
        nombre_proyecto = proyecto.get('Nombre del Proyecto', '')
        url_proyecto = proyecto.get('URL Proyecto (Participación ciudadana)', '')
        
        print(f'\n[{proj_idx+1}/{len(df_proyectos)}] Analizando proyecto: {expediente_id}')
        
        # Get observations for this project
        obs_proyecto = filter_dataframe_by_expediente_id(df_observaciones, expediente_id)
        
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
            exp_proyecto = filter_dataframe_by_expediente_id(df_expediente, expediente_id)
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
            obs_url_original = obs.get('URL documento original', '')
            
            # Check if analysis already exists
            if existing_analysis:
                cached_obs = find_existing_analysis_entry_with_metadata(
                    existing_analysis,
                    expediente_id,
                    obs_url_descarga,
                    obs_url_original,
                    sender=obs.get('Remitente', ''),
                    addressee=obs.get('Destinatario', ''),
                    date=obs.get('Fecha', ''),
                )
                if cached_obs:
                    print(
                        f'  - Observación {obs_idx}: ♻ Usando análisis previo '
                        '(sin nueva búsqueda en ICE/Expediente)'
                    )
                    cached_obs_copy = dict(cached_obs)
                    cached_obs_copy.setdefault('folio', str(obs.get('Folio', '')))
                    cached_obs_copy.setdefault('content_summary', str(cached_obs_copy.get('content', '')))
                    cached_obs_copy.setdefault('content_source', 'legacy')

                    extracted_cached_text = ''
                    cached_file_id = extract_file_id_from_drive_url(obs_url_descarga)
                    if cached_file_id:
                        cached_ext = '.pdf' if '.pdf' in str(obs_url_descarga).lower() else '.html'
                        cached_file_path = os.path.join(
                            temp_analysis_dir,
                            f'{expediente_id}_obs_cached_{obs_idx}{cached_ext}'
                        )
                        if download_file_from_drive(creds, cached_file_id, cached_file_path):
                            cached_type = detect_document_type_from_file(cached_file_path)
                            cached_file_path = normalize_local_document_path(cached_file_path, cached_type)
                            extracted_cached_text = extract_observation_text(cached_file_path)
                            try:
                                os.remove(cached_file_path)
                            except Exception:
                                pass

                    if extracted_cached_text:
                        cached_obs_copy['content'] = extracted_cached_text
                        cached_obs_copy['content_source'] = 'document_text'
                        print('    - Texto de observación extraído desde documento (reutilizando respuestas previas)')
                    elif not cached_obs_copy.get('content'):
                        cached_obs_copy['content'] = 'No se pudo extraer el contenido del documento de observación'
                        cached_obs_copy['content_source'] = 'no_extraido'

                    observations_analysis.append(cached_obs_copy)
                    analysis_stats['reused'] += 1
                    continue
            
            print(f'  - Analizando observación {obs_idx}...')
            
            if not obs_url_descarga:
                observations_analysis.append({
                    'folio': str(obs.get('Folio', '')),
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs.get('URL documento descarga', '')),
                    'URL_doc_original': str(obs.get('URL documento original', '')),
                    'content': 'Documento no descargado',
                    'content_summary': 'No se pudo analizar (documento no descargado)',
                    'content_source': 'no_descargado',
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
                    'folio': str(obs.get('Folio', '')),
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs_url_descarga),
                    'URL_doc_original': str(obs.get('URL documento original', '')),
                    'content': 'Error: No se pudo extraer ID del documento',
                    'content_summary': 'No se pudo analizar',
                    'content_source': 'error_id',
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

                print('    - Extrayendo texto del documento (PDF/HTML)...')
                extracted_text = extract_observation_text(obs_file_path)
                if extracted_text:
                    print(f'      ✓ Texto extraído ({len(extracted_text)} caracteres)')
                    content_source = 'document_text'
                else:
                    extracted_text = 'No se pudo extraer el contenido del documento de observación'
                    content_source = 'no_extraido'
                    print('      ⚠ No se pudo extraer texto del documento')
                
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

                content_summary = normalize_direct_statement(
                    analysis.get('content_summary', analysis.get('content', ''))
                )
                if not content_summary:
                    content_summary = 'No se pudo extraer el contenido del documento de observación'
                
                observations_analysis.append({
                    'folio': str(obs.get('Folio', '')),
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs_url_descarga),
                    'URL_doc_original': str(obs.get('URL documento original', '')),
                    'content': extracted_text,
                    'content_summary': content_summary,
                    'content_source': content_source,
                    'answer_ice': normalize_direct_statement(analysis.get('answer_ice', '')),
                    'answer_ice_source': analysis.get('answer_ice_source', ''),
                    'answer_expediente': normalize_direct_statement(analysis.get('answer_expediente', '')),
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
                    'folio': str(obs.get('Folio', '')),
                    'sender': str(obs.get('Remitente', '')),
                    'addressee': str(obs.get('Destinatario', '')),
                    'date': str(obs.get('Fecha', '')),
                    'URL_doc': str(obs_url_descarga),
                    'URL_doc_original': str(obs.get('URL documento original', '')),
                    'content': 'Error al descargar documento',
                    'content_summary': 'No se pudo analizar',
                    'content_source': 'error_descarga',
                    'answer_ice': 'No se pudo analizar',
                    'answer_ice_source': '',
                    'answer_expediente': 'No se pudo analizar',
                    'answer_expediente_source': ''
                })
                analysis_stats['failed'] += 1
        
        # Extract observations embedded in the ICE document itself
        ice_embedded_checked = False
        ice_embedded_reused = False
        project_key = normalize_project_id(expediente_id)
        if incremental and existing_ice_checked_by_project.get(project_key, False):
            ice_embedded_checked = True
            ice_embedded_reused = True
            ice_embedded_obs = existing_ice_embedded_by_project.get(project_key, [])
            print(
                f'  - ♻ Usando análisis previo de observaciones embebidas ICE '
                f'({len(ice_embedded_obs)} encontradas previamente)'
            )
        elif ice_file_path and os.path.exists(ice_file_path) and OPENAI_API_KEY:
            ice_embedded_checked = True
            print(f'  - Buscando observaciones embebidas en el documento ICE...')
            ice_embedded_obs = extract_ice_observations_with_openai(
                ice_file_path, expediente_id,
                pac_observations=observations_analysis,
                temp_dir=temp_analysis_dir
            )
        else:
            ice_embedded_obs = []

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
        elif ice_embedded_checked:
            if ice_embedded_reused:
                print('    - No se encontraron observaciones embebidas en el ICE (resultado reutilizado)')
            else:
                print('    - No se encontraron observaciones embebidas en el ICE (resultado del análisis actual)')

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
            'tipo_presentacion': str(proyecto.get('Tipo de Presentación', '')),
            'region': str(proyecto.get('Región', '')),
            'comuna': str(proyecto.get('Comuna', '')),
            'tipo_proyecto': str(proyecto.get('Tipo de Proyecto', '')),
            'regulacion': str(proyecto.get('Regulación', '')),
            'inversion_mmusd': str(proyecto.get('Inversión (MMU$)', '')),
            'fecha_presentacion_fecha_ingreso': str(proyecto.get('Fecha Presentación Fecha de Ingreso', '')),
            'fecha_informacion': str(proyecto.get('Fecha Información', '')),
            'titular': str(proyecto.get('Titular', '')),
            'estado': str(proyecto.get('Estado del Proyecto', '')),
            'recursos_administrativos': str(proyecto.get('Recursos Administrativos', '')),
            'tiene_ice': str(proyecto.get('Existe ICE', '')),
            'url_ice': str(proyecto.get('URL ICE local', '')),
            'ice_embedded_checked': 'Sí' if ice_embedded_checked else 'No',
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
                obs_url_doc = obs.get('URL_doc', '')
                obs_url_original = obs.get('URL_doc_original', '')
                set_analysis_map_value(
                    respuesta_ice_map,
                    proj_id,
                    obs_url_doc,
                    obs_url_original,
                    has_ice_response(obs.get('answer_ice', '')),
                )
                set_analysis_map_value(
                    fuente_ice_map,
                    proj_id,
                    obs_url_doc,
                    obs_url_original,
                    obs.get('answer_ice_source', ''),
                )
                set_analysis_map_value(
                    respuesta_exp_map,
                    proj_id,
                    obs_url_doc,
                    obs_url_original,
                    'Sí' if obs.get('answer_expediente_source', '') else 'No',
                )
                set_analysis_map_value(
                    fuente_exp_map,
                    proj_id,
                    obs_url_doc,
                    obs_url_original,
                    obs.get('answer_expediente_source', ''),
                )
        # All rows already in df_observaciones come from the PAC table
        df_observaciones['Fuente Observación'] = 'Participación Ciudadana'
        df_observaciones['Respuesta ICE'] = df_observaciones.apply(
            lambda row: get_analysis_map_value(
                respuesta_ice_map,
                row.get('ID Expediente', ''),
                row.get('URL documento descarga', ''),
                row.get('URL documento original', ''),
                'No',
            ),
            axis=1
        )
        df_observaciones['Fuente Respuesta ICE'] = df_observaciones.apply(
            lambda row: get_analysis_map_value(
                fuente_ice_map,
                row.get('ID Expediente', ''),
                row.get('URL documento descarga', ''),
                row.get('URL documento original', ''),
                '',
            ),
            axis=1
        )
        df_observaciones['Respuesta Expediente'] = df_observaciones.apply(
            lambda row: get_analysis_map_value(
                respuesta_exp_map,
                row.get('ID Expediente', ''),
                row.get('URL documento descarga', ''),
                row.get('URL documento original', ''),
                'No',
            ),
            axis=1
        )
        df_observaciones['Fuente Respuesta Expediente'] = df_observaciones.apply(
            lambda row: get_analysis_map_value(
                fuente_exp_map,
                row.get('ID Expediente', ''),
                row.get('URL documento descarga', ''),
                row.get('URL documento original', ''),
                '',
            ),
            axis=1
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
                if "No se encontró 'credentials.json'" in str(e):
                    print('  (Google Sheets no se actualizó; la tabla remota puede tener URLs antiguas de Drive)')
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
            if "No se encontró 'credentials.json'" in str(e):
                print('  (Google Sheets no se actualizó; la tabla remota puede tener URLs antiguas de Drive)')
    
    # Save JSON to file
    json_filename = f'analisis_observaciones_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
    json_path = os.path.join(analysis_json_dir, json_filename)
    
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(analysis_results, f, ensure_ascii=False, indent=2)
    
    print(f'\n✓ JSON generado: {json_path}')
    
    # Show analysis statistics
    print(f'\n📊 Estadísticas de análisis:')
    print(f'  - Análisis reutilizados: {analysis_stats["reused"]}')
    print(f'  - Análisis nuevos: {analysis_stats["new"]}')
    if analysis_stats['failed'] > 0:
        print(f'  - Fallos: {analysis_stats["failed"]}')
    
    # Upload JSON to S3
    if creds:
        print(f'\nSubiendo JSON a S3...')
        try:
            json_s3_url = upload_file_to_drive(
                creds,
                json_path,
                json_filename,
                json_storage_prefix,
                skip_if_exists=False,
            )
            if not json_s3_url:
                raise RuntimeError('No se pudo obtener URL de JSON en S3')

            print(f'✓ JSON subido a S3: {json_s3_url}')
            print(f'✓ JSON local conservado para incremental: {json_path}')

        except Exception as e:
            print(f'✗ Error subiendo JSON a S3: {e}')
            print(f'  El archivo JSON se guardó localmente: {json_path}')

    if generate_embeddings_json:
        generate_embeddings_backend_json(
            df_proyectos,
            df_observaciones,
            df_expediente,
            creds,
            output_path=embeddings_json_out,
            embedding_model=embedding_model,
            embedding_dimensions=embedding_dimensions,
            chunk_size=embedding_chunk_size,
            chunk_overlap=embedding_chunk_overlap,
            batch_size=embedding_batch_size,
            doc_types=embedding_doc_types,
            max_documents=embedding_max_docs,
        )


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
    parser.add_argument('--sector', choices=['mineria', 'energia'], default='mineria',
                       help='Sector para filtros y carpeta de S3 (mineria o energia)')
    parser.add_argument('--id-tipoexpediente', default=None,
                       help='Override manual del filtro id_tipoexpediente')
    parser.add_argument('--generate-embeddings-json', action='store_true',
                       help='Genera JSON de documentos/chunks/embeddings compatible con backend')
    parser.add_argument('--embeddings-json-out', default=None,
                       help='Ruta de salida para JSON de embeddings (opcional)')
    parser.add_argument('--embedding-model', default=OPENAI_EMBEDDING_MODEL_DEFAULT,
                       help='Modelo de embeddings OpenAI (default: text-embedding-3-small)')
    parser.add_argument('--embedding-dimensions', type=int, default=None,
                       help='Dimensiones de embeddings (opcional)')
    parser.add_argument('--embedding-chunk-size', type=int, default=1200,
                       help='Tamaño de chunk de texto para embeddings')
    parser.add_argument('--embedding-chunk-overlap', type=int, default=150,
                       help='Overlap entre chunks de texto')
    parser.add_argument('--embedding-batch-size', type=int, default=32,
                       help='Tamaño de batch para llamadas de embeddings')
    parser.add_argument('--embedding-doc-types', default=None,
                       help='Tipos de documento a incluir: observacion,ice,expediente (separados por coma)')
    parser.add_argument('--embedding-max-docs', type=int, default=None,
                       help='Máximo de documentos a procesar para embeddings')
    args = parser.parse_args()

    embedding_doc_types = None
    if args.embedding_doc_types:
        embedding_doc_types = [
            t.strip().lower()
            for t in args.embedding_doc_types.split(',')
            if t.strip()
        ]
    
    try:
        if args.mode == 'scrape':
            log('\n=== MODO: Solo extracción de datos ===')
            if args.incremental:
                log('🔄 MODO INCREMENTAL ACTIVADO')
            try:
                active_filters = resolve_filters(args.sector, args.id_tipoexpediente)
            except ValueError as e:
                log(f'Error: {e}')
                return
            scrape(headless=args.headless, out_xlsx=args.out, max_pages=args.max_pages,
                   presentacion_min=args.presentacion_min, presentacion_max=args.presentacion_max,
                   skip_analysis=True, incremental=args.incremental,
                     filters=active_filters, project_sector=args.sector,
                     generate_embeddings_json=args.generate_embeddings_json,
                     embeddings_json_out=args.embeddings_json_out,
                     embedding_model=args.embedding_model,
                     embedding_dimensions=args.embedding_dimensions,
                     embedding_chunk_size=args.embedding_chunk_size,
                     embedding_chunk_overlap=args.embedding_chunk_overlap,
                     embedding_batch_size=args.embedding_batch_size,
                     embedding_doc_types=embedding_doc_types,
                     embedding_max_docs=args.embedding_max_docs)
        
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
            analyze_from_excel(
                args.input_excel,
                incremental=args.incremental,
                project_sector=args.sector,
                generate_embeddings_json=args.generate_embeddings_json,
                embeddings_json_out=args.embeddings_json_out,
                embedding_model=args.embedding_model,
                embedding_dimensions=args.embedding_dimensions,
                embedding_chunk_size=args.embedding_chunk_size,
                embedding_chunk_overlap=args.embedding_chunk_overlap,
                embedding_batch_size=args.embedding_batch_size,
                embedding_doc_types=embedding_doc_types,
                embedding_max_docs=args.embedding_max_docs,
            )
        
        else:  # both
            log('\n=== MODO: Extracción + Análisis completo ===')
            if args.incremental:
                log('🔄 MODO INCREMENTAL ACTIVADO')
            try:
                active_filters = resolve_filters(args.sector, args.id_tipoexpediente)
            except ValueError as e:
                log(f'Error: {e}')
                return
            scrape(headless=args.headless, out_xlsx=args.out, max_pages=args.max_pages,
                   presentacion_min=args.presentacion_min, presentacion_max=args.presentacion_max,
                   skip_analysis=False, incremental=args.incremental,
                     filters=active_filters, project_sector=args.sector,
                     generate_embeddings_json=args.generate_embeddings_json,
                     embeddings_json_out=args.embeddings_json_out,
                     embedding_model=args.embedding_model,
                     embedding_dimensions=args.embedding_dimensions,
                     embedding_chunk_size=args.embedding_chunk_size,
                     embedding_chunk_overlap=args.embedding_chunk_overlap,
                     embedding_batch_size=args.embedding_batch_size,
                     embedding_doc_types=embedding_doc_types,
                     embedding_max_docs=args.embedding_max_docs)
    
    finally:
        # Always close logging before exit
        close_logging()


if __name__ == '__main__':
    main()
