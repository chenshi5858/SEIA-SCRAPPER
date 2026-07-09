import time
import argparse
import builtins
from urllib.parse import urljoin, urlparse, quote, unquote
import os
import json
import io
import shutil
import html as html_lib
import unicodedata
import re
from datetime import datetime

import requests
import boto3
from botocore.exceptions import ClientError
from bs4 import BeautifulSoup
# Backend Integration
from backend_integration import (
    BackendClient,
    build_project_payload,
    build_observation_payload,
    build_observation_signature,
    build_document_payload,
    build_chunk_payload,
    build_icsara_observation_payload,
    normalize_backend_date,
    normalize_backend_datetime,
)
from icsara_extractor import extract_icsara_observations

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

MINERIA_PROJECT_TYPES = (
    os.getenv('SEIA_ID_TIPOEXPEDIENTE_MINERIA', '').strip()
    or '139,700,701,140,702,141-706,703,142,143-704,705'
)
ENERGIA_PROJECT_TYPES = (
    os.getenv('SEIA_ID_TIPOEXPEDIENTE_ENERGIA', '').strip()
    or '107-200-2167549305,108-201,109-202-2167549307,110-203-2167549308'
)

PROJECT_SECTOR_FILTERS = {
    'mineria': {
        **BASE_FILTERS,
        'id_tipoexpediente': MINERIA_PROJECT_TYPES,
    },
    'energia': {
        **BASE_FILTERS,
        'productiveSector': '7',
        'tipoPresentacion': 'DIA',
        'projectStatus': '4,5,30,8,507,1000,40,60',
        'id_tipoexpediente': ENERGIA_PROJECT_TYPES,
    },
}

SECTOR_ID_TIPOEXPEDIENTE = {
    sector: sector_filters['id_tipoexpediente']
    for sector, sector_filters in PROJECT_SECTOR_FILTERS.items()
}

FILTERS = dict(PROJECT_SECTOR_FILTERS['mineria'])


def normalize_project_sector(project_sector):
    """Return a supported sector key, defaulting to mineria for compatibility."""
    sector = str(project_sector or 'mineria').strip().lower()
    return sector if sector in PROJECT_SECTOR_FILTERS else 'mineria'


def resolve_filters(project_sector, id_tipoexpediente_override=None):
    """Resolve AJAX filters for selected sector, allowing manual override."""
    sector = normalize_project_sector(project_sector)

    merged = dict(PROJECT_SECTOR_FILTERS[sector])
    selected = str(id_tipoexpediente_override or '').strip() or merged.get('id_tipoexpediente', '')
    if not selected:
        raise ValueError(
            f"No hay filtro id_tipoexpediente configurado para sector='{sector}'. "
            "Usa --id-tipoexpediente o define SEIA_ID_TIPOEXPEDIENTE_<SECTOR> en .env."
        )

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

OPENAI_API_KEY = os.getenv('OPENAI_API_KEY', '')
OPENAI_EMBEDDING_MODEL_DEFAULT = os.getenv('OPENAI_EMBEDDING_MODEL', 'text-embedding-3-small').strip() or 'text-embedding-3-small'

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
    if value is None:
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
        response = request_with_retries(
            session,
            'GET',
            TIPOLOGIA_OPTIONS_URL,
            description='Descargando catalogo de tipologias',
            timeout=30,
        )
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
    logs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
    os.makedirs(logs_dir, exist_ok=True)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_filename = os.path.join(logs_dir, f'scraper_log_{timestamp}.txt')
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
    # Always returns the key URL-decoded (e.g. %C3%B3 → ó) so it matches
    # the actual S3 key stored by build_s3_key.
    if not url or not isinstance(url, str) or url is None:
        return None

    raw = str(url).strip()
    if not raw:
        return None

    if raw.startswith('s3://'):
        parsed = urlparse(raw)
        key = unquote(parsed.path.lstrip('/'))
        return key or None

    parsed = urlparse(raw)
    if parsed.scheme in ('http', 'https'):
        path = unquote(parsed.path.lstrip('/'))
        host = parsed.netloc.lower()
        bucket = str(S3_BUCKET_NAME or '').lower()

        if S3_PUBLIC_BASE_URL and raw.startswith(S3_PUBLIC_BASE_URL.rstrip('/') + '/'):
            encoded_key = raw[len(S3_PUBLIC_BASE_URL.rstrip('/') + '/'):]
            return unquote(encoded_key)

        if bucket and host.startswith(f'{bucket}.'):
            return path or None

        if bucket and path.startswith(f'{S3_BUCKET_NAME}/'):
            return path[len(S3_BUCKET_NAME) + 1:] or None

        return None

    # Accept raw object keys too.
    return unquote(raw.lstrip('/'))



def normalize_observation_url(url):
    """Build a stable URL representation for incremental analysis matching."""
    if url is None or url is None:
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
    if project_id is None or project_id is None:
        return ''

    raw = str(project_id).strip()
    if not raw:
        return ''

    if re.fullmatch(r'\d+\.0+', raw):
        return raw.split('.', 1)[0]

    return raw


def normalize_text_token(value):
    """Normalize free text used in fallback matching keys."""
    if value is None:
        return ''
    return re.sub(r'\s+', ' ', str(value).strip().lower())


TRANSIENT_HTTP_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}
TRANSIENT_ERROR_PATTERNS = (
    'connection error',
    'connection aborted',
    'connection reset',
    'connection refused',
    'could not connect',
    'connection timed out',
    'connect timeout',
    'read timed out',
    'read timeout',
    'timed out',
    'name resolution',
    'nameresolutionerror',
    'failed to resolve',
    'getaddrinfo failed',
    'temporary failure in name resolution',
    'dns',
    'temporarily unavailable',
    'remote end closed connection',
    'max retries exceeded',
    'endpointconnectionerror',
    'endpoint connection',
    'service unavailable',
    'bad gateway',
    'gateway timeout',
    'too many requests',
    'rate limit',
)


def is_transient_network_error(error):
    """True for network/DNS/timeout/rate-limit failures worth retrying forever."""
    if isinstance(error, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True

    response = getattr(error, 'response', None)
    status_code = getattr(response, 'status_code', None)
    if status_code in TRANSIENT_HTTP_STATUS_CODES:
        return True

    text = str(error or '').lower()
    return any(pattern in text for pattern in TRANSIENT_ERROR_PATTERNS)


def retry_wait_seconds(attempt):
    """Exponential backoff capped at 5 minutes."""
    return min(300, 2 ** min(max(attempt, 1), 8))


def wait_before_retry(description, error, attempt):
    wait = retry_wait_seconds(attempt)
    print(
        f"  - {description}: error transitorio; reintentando en {wait}s "
        f"(intento {attempt}, sin limite): {error}"
    )
    time.sleep(wait)


def request_with_retries(
    session,
    method,
    url,
    description='',
    timeout=30,
    retry_limits_by_status=None,
    **kwargs,
):
    """HTTP request with optional per-status limits; network failures retry forever."""
    attempt = 1
    label = description or f'{method.upper()} {url}'
    retry_limits_by_status = retry_limits_by_status or {}
    while True:
        try:
            response = session.request(method, url, timeout=timeout, **kwargs)
            if response.status_code in TRANSIENT_HTTP_STATUS_CODES:
                retry_limit = retry_limits_by_status.get(response.status_code)
                if retry_limit is not None and attempt >= retry_limit:
                    print(
                        f"  - {label}: HTTP {response.status_code} persistente; "
                        f"se agotaron {retry_limit} intentos. Omitiendo recurso."
                    )
                    return response
                wait_before_retry(
                    label,
                    f'HTTP {response.status_code} {response.text[:200]}',
                    attempt,
                )
                attempt += 1
                continue
            return response
        except Exception as e:
            if is_transient_network_error(e):
                wait_before_retry(label, e, attempt)
                attempt += 1
                continue
            raise


def call_with_transient_retries(operation, description='external request'):
    """Run an SDK operation, retrying transient failures indefinitely."""
    attempt = 1
    while True:
        try:
            return operation()
        except Exception as e:
            if is_transient_network_error(e):
                wait_before_retry(description, e, attempt)
                attempt += 1
                continue
            raise





def check_file_exists_in_drive(creds, file_name, folder_id):
    """
    Backward-compatible wrapper: check if a file exists in S3 prefix.
    Returns (exists: bool, key: str, object_url: str)
    """
    if creds is None or not S3_BUCKET_NAME:
        return False, None, None

    key = build_s3_key(folder_id, file_name)
    try:
        call_with_transient_retries(
            lambda: creds.head_object(Bucket=S3_BUCKET_NAME, Key=key),
            f'S3 head_object {key}',
        )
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

        call_with_transient_retries(
            lambda: creds.upload_file(
                file_path,
                S3_BUCKET_NAME,
                key,
                ExtraArgs={'ContentType': content_type}
            ),
            f'S3 upload {key}',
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
    cleaned = cleaned.replace('\x00', '')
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
    """Extract text content from an HTML file, removing UI elements and noise."""
    try:
        with open(html_path, 'r', encoding='utf-8', errors='ignore') as f:
            soup = BeautifulSoup(f.read(), 'lxml')

            # Remove non-content elements: scripts, styles, navigation, forms, buttons, etc.
            tags_to_remove = [
                "script", "style", "noscript", "svg", "iframe",
                "nav", "header", "footer", "aside",
                "button", "input", "select", "textarea", "option",
                "form", "label",
                "meta", "link",
            ]
            for tag in soup(tags_to_remove):
                tag.decompose()

            # Remove elements by common SEIA UI classes/ids
            ui_selectors = [
                '[class*="navbar"]', '[class*="menu"]', '[class*="sidebar"]',
                '[class*="breadcrumb"]', '[class*="pagination"]', '[class*="footer"]',
                '[class*="header"]', '[class*="toolbar"]', '[class*="btn"]',
                '[id*="navbar"]', '[id*="menu"]', '[id*="sidebar"]',
                '[id*="footer"]', '[id*="header"]', '[id*="toolbar"]',
            ]
            for selector in ui_selectors:
                for el in soup.select(selector):
                    el.decompose()

            # Remove common SEIA UI text patterns (hidden links, print buttons, etc.)
            seia_noise_patterns = [
                'volver', 'imprimir', 'cerrar sesión', 'cerrar sesion',
                'inicio', 'mapa del sitio', 'contáctenos', 'contactenos',
                'servicio de evaluación ambiental', 'gobierno de chile',
                'todos los derechos reservados', 'política de privacidad',
                'condiciones de uso',
            ]
            for el in soup.find_all(string=True):
                text_lower = el.strip().lower()
                if text_lower and len(text_lower) < 60:
                    if any(pattern in text_lower for pattern in seia_noise_patterns):
                        el.extract()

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

        call_with_transient_retries(
            lambda: creds.download_file(S3_BUCKET_NAME, key, save_path),
            f'S3 download {key}',
        )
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
        def _upload():
            with open(file_path, 'rb') as f:
                return client.files.create(
                    file=f,
                    purpose=purpose
                )

        file_response = call_with_transient_retries(
            _upload,
            f'OpenAI upload {os.path.basename(file_path)}',
        )
        return file_response.id
    except Exception as e:
        print(f'  - Error uploading file to OpenAI: {e}')
        return None


def delete_file_from_openai(client, file_id):
    """Delete a file from OpenAI's Files API."""
    try:
        call_with_transient_retries(
            lambda: client.files.delete(file_id),
            f'OpenAI delete file {file_id}',
        )
        return True
    except Exception as e:
        print(f'  - Error deleting file from OpenAI: {e}')
        return False


def analyze_observation_with_openai(observation_file_path, ice_file_path, observation_metadata, expediente_files=None, creds=None, temp_dir='temp_analysis', ice_drive_url='', client=None):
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
        if not client:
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
        assistant = call_with_transient_retries(
            lambda: client.beta.assistants.create(
            name="Analizador SEIA",
            instructions="""Eres un asistente experto en análisis de documentos ambientales del SEIA de Chile.
Tu tarea es analizar documentos de observaciones y documentos ICE (Informe Consolidado de Evaluación).
Debes extraer el contenido principal de las observaciones y encontrar las respuestas en los documentos ICE.""",
            model="gpt-4o-mini",
            tools=[{"type": "file_search"}]
            ),
            'OpenAI crear assistant Analizador SEIA',
        )
        assistant_id = assistant.id
        
        # Create thread
        thread = call_with_transient_retries(
            lambda: client.beta.threads.create(),
            'OpenAI crear thread',
        )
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
        
        message = call_with_transient_retries(
            lambda: client.beta.threads.messages.create(
            thread_id=thread_id,
            role="user",
            content=observation_prompt,
            attachments=[{"file_id": observation_file_id, "tools": [{"type": "file_search"}]}]
            ),
            'OpenAI enviar prompt observacion',
        )
        
        run = call_with_transient_retries(
            lambda: client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id),
            'OpenAI ejecutar analisis observacion',
        )
        if run.status != 'completed':
            raise Exception(f"Análisis de observación falló: {run.status}")
        
        messages = call_with_transient_retries(
            lambda: client.beta.threads.messages.list(thread_id=thread_id),
            'OpenAI listar mensajes observacion',
        )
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
            message = call_with_transient_retries(
                lambda: client.beta.threads.messages.create(
                thread_id=thread_id,
                role="user",
                content=fallback_prompt,
                ),
                'OpenAI enviar prompt fallback observacion',
            )
            run = call_with_transient_retries(
                lambda: client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id),
                'OpenAI ejecutar fallback observacion',
            )
            if run.status == 'completed':
                messages = call_with_transient_retries(
                    lambda: client.beta.threads.messages.list(thread_id=thread_id),
                    'OpenAI listar mensajes fallback observacion',
                )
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
            
            message = call_with_transient_retries(
                lambda: client.beta.threads.messages.create(
                thread_id=thread_id,
                role="user",
                content=ice_answer_prompt,
                attachments=[{"file_id": ice_file_id, "tools": [{"type": "file_search"}]}]
                ),
                'OpenAI enviar prompt respuesta ICE',
            )
            run = call_with_transient_retries(
                lambda: client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id),
                'OpenAI ejecutar respuesta ICE',
            )
            if run.status != 'completed':
                raise Exception(f"Análisis de ICE falló: {run.status}")
            messages = call_with_transient_retries(
                lambda: client.beta.threads.messages.list(thread_id=thread_id),
                'OpenAI listar mensajes respuesta ICE',
            )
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
                message = call_with_transient_retries(
                    lambda: client.beta.threads.messages.create(
                    thread_id=thread_id,
                    role="user",
                    content=exp_prompt,
                    attachments=[{"file_id": exp_fid, "tools": [{"type": "file_search"}]}]
                    ),
                    f'OpenAI enviar prompt expediente {exp_name}',
                )
                run = call_with_transient_retries(
                    lambda: client.beta.threads.runs.create_and_poll(thread_id=thread_id, assistant_id=assistant_id),
                    f'OpenAI ejecutar expediente {exp_name}',
                )
                if run.status != 'completed':
                    print(f'      - Análisis de {exp_name} falló: {run.status}')
                    continue
                messages = call_with_transient_retries(
                    lambda: client.beta.threads.messages.list(thread_id=thread_id),
                    f'OpenAI listar mensajes expediente {exp_name}',
                )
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
                call_with_transient_retries(
                    lambda: client.beta.assistants.delete(assistant_id),
                    f'OpenAI delete assistant {assistant_id}',
                )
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
        assistant = call_with_transient_retries(
            lambda: client.beta.assistants.create(
            name='ICE Observaciones Embebidas Extractor',
            instructions=(
                'Eres un asistente especializado en análisis de documentos de evaluación de impacto '
                'ambiental chilenos. Tu tarea es identificar observaciones ciudadanas o de organismos '
                'que están MENCIONADAS O CITADAS dentro de un documento ICE (Informe Consolidado de '
                'Evaluación), junto con las respuestas que la autoridad ambiental o el titular da a '
                'esas observaciones. Nunca conviertas respuestas, conclusiones, autorizaciones, '
                'descripciones del proyecto o frases de compatibilidad territorial en observaciones. '
                'Respondes siempre en JSON válido, sin texto adicional.'
            ),
            tools=[{'type': 'file_search'}],
            model='gpt-4o-mini',
            ),
            'OpenAI crear assistant ICE embebidas',
        )
        assistant_id = assistant.id

        # Create thread and attach the ICE
        thread = call_with_transient_retries(
            lambda: client.beta.threads.create(),
            'OpenAI crear thread ICE embebidas',
        )
        call_with_transient_retries(
            lambda: client.beta.threads.messages.create(
            thread_id=thread.id,
            role='user',
            content=(
                pac_context
                + 'Analiza este documento ICE (Informe Consolidado de Evaluación de Impacto Ambiental) '
                'en su totalidad. Busca todas las observaciones ciudadanas o de organismos que aparezcan '
                'MENCIONADAS O CITADAS dentro del documento, junto con las respuestas que la autoridad '
                'ambiental o el titular da a esas observaciones. '
                'IMPORTANTE: el campo content debe ser la solicitud, consulta, reclamo, inquietud u '
                'observacion original. El campo answer debe ser la respuesta a esa observacion. '
                'Si solo encuentras una respuesta, conclusion, autorizacion, descripcion del proyecto '
                'o frase de compatibilidad territorial sin la observacion que la origina, omite ese item. '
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
            ),
            'OpenAI enviar prompt ICE embebidas',
        )

        # Run and poll
        run = call_with_transient_retries(
            lambda: client.beta.threads.runs.create_and_poll(
                thread_id=thread.id,
                assistant_id=assistant_id,
            ),
            'OpenAI ejecutar ICE embebidas',
        )

        if run.status != 'completed':
            print(f'    ⚠ Extracción ICE embebida: run terminó con estado {run.status}')
            return []

        # Get the assistant response
        messages = call_with_transient_retries(
            lambda: client.beta.threads.messages.list(thread_id=thread.id, order='desc', limit=1),
            'OpenAI listar mensajes ICE embebidas',
        )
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
            content = normalize_direct_statement(str(obs.get('content', '')))
            answer = normalize_direct_statement(str(obs.get('answer', '')))
            if not content or is_openai_extraction_failure_text(content):
                snippet = truncate_for_prompt(content, max_chars=180)
                print(f'    - ICE obs descartada (contenido vacio o no extraible): {snippet}')
                continue

            result.append({
                'sender': str(obs.get('sender', '')),
                'addressee': str(obs.get('addressee', '')),
                'date': str(obs.get('date', '')),
                'URL_doc': '',
                'content': content,
                'content_summary': content,
                'content_source': 'ice_embedded_ai',
                'answer_ice': answer,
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
                call_with_transient_retries(
                    lambda: client.beta.assistants.delete(assistant_id),
                    f'OpenAI delete assistant {assistant_id}',
                )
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
        response = request_with_retries(
            session,
            'GET',
            url,
            description=f'Descargando {url}',
            timeout=30,
            retry_limits_by_status={500: 10},
        )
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


def extract_recipients_popup_url(cell, base=BASE):
    """Return verDestinatarios popup URL from a recipient cell, if present."""
    if not cell:
        return ''

    for tag in cell.find_all(True):
        for attr_name in ('href', 'onclick'):
            raw_value = tag.get(attr_name)
            if not raw_value:
                continue
            value = html_lib.unescape(str(raw_value))
            if 'verDestinatarios.php' not in value:
                continue

            quoted_match = re.search(
                r'["\']([^"\']*verDestinatarios\.php\?[^"\']+)["\']',
                value,
                flags=re.IGNORECASE,
            )
            if quoted_match:
                return urljoin(base, quoted_match.group(1).replace('&amp;', '&'))

            path_match = re.search(
                r'(/documentos/verDestinatarios\.php\?[^"\'\s,)]+)',
                value,
                flags=re.IGNORECASE,
            )
            if path_match:
                return urljoin(base, path_match.group(1).replace('&amp;', '&'))

    return ''


def parse_recipients_popup_html(html):
    """Extract recipient names from the SEIA popup table."""
    if not html:
        return []

    soup = BeautifulSoup(html, 'lxml')
    table = soup.find('table', class_='tablaFichaInterna')
    if not table:
        tables = soup.find_all('table')
        for candidate in tables:
            text = candidate.get_text(' ', strip=True)
            if text and 'DESTINATARIOS' not in text.upper():
                table = candidate
                break

    if not table:
        return []

    recipients = []
    seen = set()
    for row in table.find_all('tr'):
        cells = row.find_all('td')
        if not cells:
            continue
        text = cells[0].get_text(' ', strip=True)
        text = re.sub(r'\s+', ' ', text).strip()
        if not text:
            continue
        key = normalize_text_token(text)
        if key in seen:
            continue
        seen.add(key)
        recipients.append(text)

    return recipients


def fetch_document_recipients_from_popup(popup_url, session):
    """Download and parse the recipient popup for expediente documents."""
    if not popup_url or not session:
        return []

    try:
        response = request_with_retries(
            session,
            'GET',
            popup_url,
            description=f'Descargando destinatarios {popup_url}',
            timeout=30,
        )
        response.raise_for_status()
        recipients = parse_recipients_popup_html(response.text)
        if recipients:
            print(f"    - Destinatarios extraidos: {len(recipients)}")
        return recipients
    except Exception as e:
        print(f"    - Error extrayendo destinatarios desde popup {popup_url}: {e}")
        return []


def parse_recipient_cell(cell, session=None, base=BASE):
    """Extract the literal recipient cell text plus expanded recipient details."""
    if not cell:
        return '', []

    text = cell.get_text(' ', strip=True)
    text = re.sub(r'\s+', ' ', text).strip()
    popup_url = extract_recipients_popup_url(cell, base=base)

    if popup_url:
        recipients = fetch_document_recipients_from_popup(popup_url, session)
        return text, recipients

    if text:
        return text, [text]
    return '', []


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


def extract_project_description_from_soup(soup):
    """Extract full project description from the Antecedentes Generales tab."""
    if not soup:
        return ''

    description_block = None
    label = soup.find(
        lambda tag: (
            tag.name in ('span', 'h4', 'h5', 'h6', 'div')
            and normalize_typology_text(tag.get_text(' ', strip=True)) == 'descripcion del proyecto'
        )
    )
    if label:
        row = label.find_parent(
            lambda tag: tag.name == 'div'
            and 'sg-row-file-data' in (tag.get('class') or [])
        )
        if row:
            description_block = row.find(class_='sg-description-file')
        if not description_block:
            description_block = label.find_next(class_='sg-description-file')

    if not description_block:
        description_block = soup.find(class_='sg-description-file')

    if not description_block:
        return ''

    for noisy in description_block.find_all(['script', 'style']):
        noisy.decompose()
    for br in description_block.find_all('br'):
        br.replace_with('\n')

    text = description_block.get_text('\n', strip=True)
    return clean_extracted_text(text)


def fetch_project_description(expediente_id, session, soup=None, base=BASE):
    """Fetch project description, using the already loaded page when possible."""
    description = extract_project_description_from_soup(soup)
    if description:
        return description

    if not expediente_id or not session:
        return ''

    ficha_url = f'{base}/expediente/ficha/fichaPrincipal.php?modo=normal&id_expediente={expediente_id}'
    try:
        response = request_with_retries(
            session,
            'GET',
            ficha_url,
            description=f'Descargando ficha principal {expediente_id}',
            timeout=30,
        )
        response.raise_for_status()
        ficha_soup = BeautifulSoup(response.text, 'lxml')
        return extract_project_description_from_soup(ficha_soup)
    except Exception as e:
        print(f"  - No se pudo extraer descripcion del proyecto {expediente_id}: {e}")
        return ''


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
                r_ajax = request_with_retries(
                    session,
                    'GET',
                    ajax_url,
                    description=f'Descargando endpoint ICE {ajax_url}',
                    timeout=30,
                )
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


SEA_SERVICE_PATTERNS = (
    'servicio evaluacion ambiental',
    'servicio de evaluacion ambiental',
)

OAECA_UPLOADER_DOCUMENT_RULES = (
    ('SOLICITUD_OAECA', 'oficio solicitud de evaluacion'),
    ('REITERA_OAECA', 'oficio reitera solicitud de pronunciamiento'),
)

OAECA_RECIPIENT_DOCUMENT_RULES = (
    ('OFICIO_OAECA_NO_PARTICIPACION', 'oficio no participacion en la evaluacion'),
    ('OFICIO_OAECA_OBSERVACIONES', 'oficio pronunciamiento con observaciones'),
    ('OFICIO_OAECA_CONFORME', 'oficio pronunciamiento conforme'),
    ('OFICIO_OAECA_OTRO', 'oficio pronunciamiento'),
)


def normalize_document_match_text(value):
    """Normalize document metadata for robust case/accent/punctuation matching."""
    text = normalize_typology_text(value)
    text = re.sub(r'[^a-z0-9]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def document_text_contains(value, pattern):
    return pattern in normalize_document_match_text(value)


def is_sea_service_text(value):
    text = normalize_document_match_text(value)
    return any(pattern in text for pattern in SEA_SERVICE_PATTERNS)


def iter_recipient_details(recipient_details):
    if not recipient_details:
        return []
    if isinstance(recipient_details, (list, tuple, set)):
        return recipient_details
    return [recipient_details]


def has_sea_service_recipient_detail(recipient_details):
    return any(is_sea_service_text(recipient) for recipient in iter_recipient_details(recipient_details))


def classify_document_type(doc_name, presentation_type='', uploaded_by='', recipient_details=None):
    """Clasifica un documento de expediente según su nombre original del HTML.

    Debe ejecutarse sobre el nombre *crudo* (antes de sanitizar), ya que la
    sanitización elimina los paréntesis que contienen las siglas (ICE), (DIA), etc.

    Retorna tipos base (ICSARA_*, ICE, DIA, OTROS) y tipos OAECA cuando aplica.
    """
    name_lower = normalize_typology_text(doc_name)
    presentation_lower = normalize_typology_text(presentation_type)

    if is_sea_service_text(uploaded_by):
        for document_type, title_pattern in OAECA_UPLOADER_DOCUMENT_RULES:
            if document_text_contains(doc_name, title_pattern):
                return document_type

    if has_sea_service_recipient_detail(recipient_details):
        for document_type, title_pattern in OAECA_RECIPIENT_DOCUMENT_RULES:
            if document_text_contains(doc_name, title_pattern):
                return document_type

    # ICSARA variants — siempre contienen "aclaraciones" + el tipo específico
    if 'aclaraciones' in name_lower and 'informe consolidado' in name_lower:
        if 'adenda' in name_lower or 'complementario' in name_lower:
            return 'ICSARA_ADENDA'
        if (
            'eia' in name_lower
            or 'estudio de impacto ambiental' in name_lower
            or 'eia' in presentation_lower
        ):
            return 'ICSARA_EIA'
        return 'ICSARA_DIA'

    # ICE — "informe consolidado de la evaluación ... (ICE)"
    if 'informe consolidado' in name_lower and ('ice' in name_lower or 'evaluación de impacto' in name_lower or 'evaluacion de impacto' in name_lower):
        return 'ICE'

    # DIA — "declaración de impacto ambiental (DIA)"
    if 'declaración de impacto ambiental' in name_lower or 'declaracion de impacto ambiental' in name_lower:
        return 'DIA'

    return 'OTROS'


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
            resp = request_with_retries(
                session,
                'GET',
                xhr_url,
                description=f'Descargando expediente {endpoint_name}',
                timeout=30,
            )
            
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
            destinatario = ''
            recipient_details = []
            if idx_destinatario is not None and idx_destinatario < len(cols):
                destinatario, recipient_details = parse_recipient_cell(
                    cols[idx_destinatario],
                    session=session,
                    base=BASE,
                )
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
                    'Destinatario Detalle': recipient_details,
                    'Fecha': fecha,
                    'URL Documento': doc_url
                })
        
        log(f'    ✓ Encontrados {len(result)} documentos de expediente')
        
    except Exception as e:
        log(f'    ⚠ Error extrayendo documentos de expediente: {e}')
    
    return result


def normalize_backend_date(value, default='1970-01-01'):
    """Convert common SEIA date formats to YYYY-MM-DD for backend payloads."""
    if value is None or value is None:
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

    return default




def safe_int(value):
    try:
        if value is None or value is None:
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

        response = call_with_transient_retries(
            lambda: client.embeddings.create(**kwargs),
            f'OpenAI embeddings batch {i // batch_size + 1}',
        )
        ordered = sorted(response.data, key=lambda item: item.index)
        vectors.extend(item.embedding for item in ordered)

    return [{'text': chunk['text'], 'embedding': vector} for chunk, vector in zip(chunks, vectors)]


def infer_document_extension_from_url(url):
    lower = str(url or '').lower()
    if '.pdf' in lower:
        return '.pdf'
    if '.htm' in lower:
        return '.html'
    return '.html'

def scrape(headless, out_xlsx, max_pages=None, presentacion_min=None, presentacion_max=None,
           skip_analysis=False, incremental=False, filters=None, project_sector='mineria',
           generate_embeddings=False,
           embedding_model=OPENAI_EMBEDDING_MODEL_DEFAULT, embedding_dimensions=None,
           embedding_chunk_size=1200, embedding_chunk_overlap=150, embedding_batch_size=32,
           embedding_doc_types=None, embedding_max_docs=None,
           process_reused_icsara=True):
    
    project_sector = normalize_project_sector(project_sector)
    session = requests.Session()
    session.headers.update({'User-Agent': 'Mozilla/5.0 (compatible; SEIA-scraper/2.0)'} )
    active_filters = dict(filters) if filters else resolve_filters(project_sector)

    print("\n=== Inicializando Cliente Backend (V2 Continuo) ===")
    backend = BackendClient()
    
    print('\nConfigurando almacenamiento S3...')
    creds = None
    if S3_BUCKET_NAME:
        try:
            creds = create_s3_client()
            print(f'✓ Cliente S3 inicializado (bucket: {S3_BUCKET_NAME})')
        except Exception as e:
            print(f'⚠ Error inicializando S3: {e}')

    obs_storage_prefix = build_storage_prefix(project_sector, S3_OBSERVACIONES_DIR)
    ice_storage_prefix = build_storage_prefix(project_sector, S3_ICE_DIR)
    exp_storage_prefix = build_storage_prefix(project_sector, S3_EXPEDIENTE_DIR)
    
    temp_dir = 'temp_docs'
    os.makedirs(temp_dir, exist_ok=True)
    temp_analysis_dir = 'temp_analysis'
    os.makedirs(temp_analysis_dir, exist_ok=True)

    openai_client = None
    if OPENAI_API_KEY:
        openai_client = OpenAI(api_key=OPENAI_API_KEY)

    print('Requesting project list via AJAX endpoint...')
    print(
        f"  - Sector: {project_sector} | Presentacion: {active_filters.get('tipoPresentacion', '')} "
        f"| Sector productivo: {active_filters.get('productiveSector', '')} "
        f"| Tipologias: {active_filters.get('id_tipoexpediente', '')}"
    )
    all_projects = []
    page = 1
    per_page = 17
    
    while True:
        payload = {
            'selectRegion': active_filters.get('selectRegion', ''),
            'productiveSector': active_filters.get('productiveSector', ''),
            'tipoPresentacion': active_filters.get('tipoPresentacion', ''),
            'projectStatus': active_filters.get('projectStatus', ''),
            'id_tipoexpediente': active_filters.get('id_tipoexpediente', ''),
            'offset': page,
            'limit': per_page,
            'PresentacionMin': presentacion_min or '',
            'PresentacionMax': presentacion_max or '',
        }
        try:
            r = request_with_retries(
                session,
                'POST',
                AJAX_SEARCH,
                description=f'Descargando pagina AJAX {page}',
                timeout=30,
                data=payload,
            )
            r.raise_for_status()
            js = r.json()
        except Exception as e:
            print('Error fetching AJAX page', page, e)
            break

        data = js.get('data')
        if not data:
            break
            
        for row in data:
            url = row.get('EXPEDIENTE_URL_PPAL') or row.get('EXPEDIENTE_URL_FICHA') or row.get('EXPEDIENTE_URL')
            if not url and row.get('ID_EXPEDIENTE'):
                url = urljoin(BASE, f"/expediente/expediente.php?id_expediente={row.get('ID_EXPEDIENTE')}")
            if url:
                all_projects.append({'url': url, 'meta': row})

        if len(data) < per_page:
            break
        page += 1
        if max_pages and page > max_pages:
            break

    seen = set()
    projects = []
    for item in all_projects:
        u = item.get('url')
        if u and u not in seen:
            seen.add(u)
            projects.append(item)

    print(f'Found {len(projects)} unique project links.')
    tipologia_regulation_lookup = fetch_tipologia_regulation_lookup(session)

    # Flujo continuo por proyecto
    for idx, proj_item in enumerate(projects, 1):
        proj_url = proj_item.get('url')
        meta = proj_item.get('meta', {})
        log(f'\n--- Processing ({idx}/{len(projects)}): {proj_url} ---')
        
        try:
            r = request_with_retries(
                session,
                'GET',
                proj_url,
                description=f'Descargando proyecto {proj_url}',
                timeout=30,
            )
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'lxml')
            has_recursos, recursos_url = check_recursos_tab_from_soup(soup)

            nombre = meta.get('EXPEDIENTE_NOMBRE') or ''
            tipo_present = meta.get('WORKFLOW_DESCRIPCION') or meta.get('WORKFLOW') or ''
            region = meta.get('REGION_NOMBRE') or ''
            comuna = meta.get('COMUNA_NOMBRE') or ''
            tipo_proy = meta.get('TIPO_PROYECTO') or ''
            descripcion_tipologia = meta.get('DESCRIPCION_TIPOLOGIA') or ''
            regulacion = resolve_project_regulation(tipo_proy, descripcion_tipologia, tipologia_regulation_lookup, active_filters.get('id_tipoexpediente', ''))
            razon_ingreso = meta.get('RAZON_INGRESO') or ''
            titular = meta.get('TITULAR') or ''
            inversion = meta.get('INVERSION_MM_FORMAT') or meta.get('INVERSION_MM') or ''
            fecha_pres = meta.get('FECHA_PRESENTACION_FORMAT') or meta.get('FECHA_PRESENTACION') or ''
            estado = meta.get('ESTADO_PROYECTO') or meta.get('ESTADO') or ''
            expediente_id = extract_expediente_id_from_url(proj_url)
            project_description = fetch_project_description(expediente_id, session, soup)
            if project_description:
                print(f"  - Descripcion del proyecto extraida ({len(project_description)} caracteres)")

            # A. UPSERT PROJECT
            project_payload = build_project_payload(
                case_id=expediente_id, project_url=proj_url, name=nombre, presentation_type=tipo_present,
                commune=comuna, region=region, project_type=tipo_proy, regulation=regulacion, holder=titular,
                investment_mmusd=inversion, submitted_at=fecha_pres, status=estado, has_administrative_appeal=has_recursos,
                description=project_description,
            )
            action, p_id = backend.upsert_project(project_payload)
            print(f"  [Backend] Proyecto {expediente_id} upserted: {action}")

            # Incremental: saltar proyectos cerrados que ya fueron scrapeados
            ESTADOS_ABIERTOS = {'no calificado', 'en calificación', 'en evaluación', 'en admisibilidad'}
            if incremental and action == 'unchanged':
                estado_lower = estado.lower().strip()
                if estado_lower and estado_lower not in ESTADOS_ABIERTOS:
                    print(f"  ⏭ Proyecto {expediente_id} cerrado (estado='{estado}') y ya scrapeado. Saltando.")
                    continue

            a_eval = soup.find('a', string=lambda s: s and 'Expediente de Evaluación' in s)
            eval_url = None
            if a_eval and a_eval.get('href'): eval_url = urljoin(BASE, a_eval['href'])
            else:
                a_eval2 = soup.find('a', href=lambda h: h and 'expedientesEvaluacion' in h)
                if a_eval2: eval_url = urljoin(BASE, a_eval2['href'])

            if not eval_url:
                print(f"  ⚠ No se encontró pestaña de Expediente de Evaluación para {expediente_id}")

            pac_docs = []
            ice_local_path = None
            ice_drive_url = ''

            if eval_url:
                print(f"  - Accediendo Expediente de Evaluación: {eval_url}")
                r2 = request_with_retries(
                    session,
                    'GET',
                    eval_url,
                    description=f'Descargando expediente evaluacion {eval_url}',
                    timeout=30,
                )
                r2.raise_for_status()
                eval_soup = BeautifulSoup(r2.text, 'lxml')
                
                ice_exists, ice_url = extract_ice_url_from_eval_html(r2.text, session=session, expediente_id=expediente_id)
                if ice_exists and creds:
                    ice_filename = f"{expediente_id}_ice"
                    ice_temp_path = os.path.join(temp_dir, ice_filename + '_temp')
                    success, ext = download_document(ice_url, ice_temp_path, session)
                    if success:
                        final_ice_name = ice_filename + ext
                        ice_local_path = os.path.join(temp_dir, final_ice_name)
                        try: os.replace(ice_temp_path, ice_local_path)
                        except: ice_local_path = ice_temp_path
                        ice_drive_url = upload_file_to_drive(creds, ice_local_path, final_ice_name, ice_storage_prefix, skip_if_exists=False)

                        # Upsert ICE Document
                        ice_doc_payload = build_document_payload(
                            project_case_id=expediente_id,
                            original_filename=final_ice_name,
                            bucket_key=build_s3_key(ice_storage_prefix, final_ice_name),
                            title=f"ICE {expediente_id} - {nombre}",
                            document_type='ICE',
                            sea_submitted_at=fecha_pres,
                            uploaded_by=titular,
                        )
                        d_action, d_id = backend.upsert_document(ice_doc_payload)
                        print(f"  [Backend] Documento ICE {final_ice_name} upserted: {d_action}")

                        if generate_embeddings:
                            ice_text = extract_observation_text(ice_local_path)
                            if ice_text and not is_openai_extraction_failure_text(ice_text):
                                print(f"    - Generando embeddings para ICE {final_ice_name}...")
                                chunks = chunk_text_for_embeddings(ice_text, chunk_size=embedding_chunk_size, chunk_overlap=embedding_chunk_overlap)
                                if chunks:
                                    embedded_chunks = create_embeddings_for_chunks(openai_client, chunks, model=embedding_model, dimensions=embedding_dimensions, batch_size=embedding_batch_size)
                                    if d_id:
                                        for idx, chunk_data in enumerate(embedded_chunks):
                                            c_payload = build_chunk_payload(
                                                document_id=d_id,
                                                chunk_index=idx,
                                                text_content=chunk_data['text'],
                                                embedding=chunk_data['embedding'],
                                                embedding_model=embedding_model,
                                                embedding_dimension=embedding_dimensions
                                            )
                                            backend.upsert_document_chunk(c_payload)
                                        print(f"    [Backend] {len(embedded_chunks)} chunks upserted para ICE {final_ice_name}")
                elif ice_exists:
                    print(f"  - ICE detectado pero sin credenciales S3 para descargarlo")
                else:
                    print(f"  - No se detectó ICE para este proyecto")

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
                    print(f"  - Accediendo Participación Ciudadana: {pac_url}")
                    try:
                        rp = request_with_retries(
                            session,
                            'GET',
                            pac_url,
                            description=f'Descargando PAC {pac_url}',
                            timeout=30,
                        )
                        rp.raise_for_status()
                        pac_html = rp.text
                        print(f"  - PAC HTML recibido: {len(pac_html)} caracteres")
                    except Exception as e:
                        print(f'  ⚠ Error fetching PAC content: {e}')
                else:
                    print(f"  - No se detectó endpoint de Participación Ciudadana (PAC)")

                source_html = pac_html or r2.text
                pac_docs = extract_documents_from_pac_html(source_html)
                if not pac_docs:
                    pac_docs = extract_documents_from_evaluacion_html(source_html)
                if not pac_docs:
                    print(f"  - No se encontraron documentos de observación en el HTML (PAC ni evaluación)")

            # Para análisis de embeddings pasaremos vacíos los expedientes
            exp_docs = get_expediente_documents(expediente_id, session)

            # B. EXPEDIENTE DOCUMENTS (download, S3, backend, embeddings)
            expediente_files_metadata = []
            if exp_docs and creds:
                print(f"  - Procesando {len(exp_docs)} documentos de expediente...")
                for e_idx, edoc in enumerate(exp_docs):
                    edoc_url = edoc.get('URL Documento', '')
                    edoc_name_raw = edoc.get('Nombre del documento', '') or f"exp_{expediente_id}_{e_idx}"
                    edoc_folio = edoc.get('Folio', '')
                    edoc_remitido = edoc.get('Remitido por', '')
                    edoc_destinatario = edoc.get('Destinatario', '')
                    edoc_recipient_details = edoc.get('Destinatario Detalle', [])
                    edoc_fecha = edoc.get('Fecha', '')

                    if not edoc_url:
                        continue

                    # Clasificar tipo de documento ANTES de sanitizar el nombre
                    edoc_type = classify_document_type(
                        edoc_name_raw,
                        tipo_present,
                        uploaded_by=edoc_remitido,
                        recipient_details=edoc_recipient_details,
                    )

                    # Sanitize filename
                    safe_name = re.sub(r'[^\w\-.]', '_', edoc_name_raw)[:80]
                    edoc_filename = f"{expediente_id}_exp_{e_idx}_{safe_name}"
                    edoc_temp = os.path.join(temp_dir, edoc_filename + '_temp')

                    try:
                        succ, ext = download_document(edoc_url, edoc_temp, session)
                        if not succ:
                            continue

                        edoc_final_name = edoc_filename + ext
                        edoc_local = os.path.join(temp_dir, edoc_final_name)
                        try:
                            os.replace(edoc_temp, edoc_local)
                        except Exception:
                            edoc_local = edoc_temp

                        # Upload to S3
                        upload_file_to_drive(creds, edoc_local, edoc_final_name, exp_storage_prefix, skip_if_exists=True)

                        # Upsert Document in backend
                        edoc_payload = build_document_payload(
                            project_case_id=expediente_id,
                            original_filename=edoc_final_name,
                            bucket_key=build_s3_key(exp_storage_prefix, edoc_final_name),
                            title=edoc_name_raw or f"Expediente {expediente_id} - Folio {edoc_folio or e_idx}",
                            document_type=edoc_type,
                            sea_submitted_at=edoc_fecha,
                            uploaded_by=edoc_remitido,
                            recipient=edoc_destinatario,
                            recipient_details=edoc_recipient_details,
                        )
                        ed_action, ed_id = backend.upsert_document(edoc_payload)
                        expediente_files_metadata.append({'name': edoc_final_name, 'drive_url': build_s3_url(S3_BUCKET_NAME, build_s3_key(exp_storage_prefix, edoc_final_name))})
                        print(f"    [Backend] Expediente doc {edoc_final_name} upserted: {ed_action} (type={edoc_type})")

                        # Embeddings (optional)
                        edoc_text_cache = ''
                        if generate_embeddings and ed_id:
                            edoc_text = extract_observation_text(edoc_local)
                            edoc_text_cache = edoc_text or ''
                            if edoc_text and not is_openai_extraction_failure_text(edoc_text):
                                print(f"    - Generando embeddings para {edoc_final_name}...")
                                chunks = chunk_text_for_embeddings(edoc_text, chunk_size=embedding_chunk_size, chunk_overlap=embedding_chunk_overlap)
                                if chunks:
                                    embedded_chunks = create_embeddings_for_chunks(openai_client, chunks, model=embedding_model, dimensions=embedding_dimensions, batch_size=embedding_batch_size)
                                    for idx, chunk_data in enumerate(embedded_chunks):
                                        c_payload = build_chunk_payload(
                                            document_id=ed_id,
                                            chunk_index=idx,
                                            text_content=chunk_data['text'],
                                            embedding=chunk_data['embedding'],
                                            embedding_model=embedding_model,
                                            embedding_dimension=embedding_dimensions
                                        )
                                        backend.upsert_document_chunk(c_payload)
                                    print(f"    [Backend] {len(embedded_chunks)} chunks upserted para {edoc_final_name}")

                        # ICSARA observation extraction (for ICSARA documents only)
                        is_icsara_doc = edoc_type in ('ICSARA_ADENDA', 'ICSARA_DIA', 'ICSARA_EIA')
                        should_process_icsara = (
                            is_icsara_doc
                            and ed_id
                            and (ed_action in ('created', 'updated') or process_reused_icsara)
                        )
                        if should_process_icsara:
                            print(
                                f"    - Extrayendo observaciones del ICSARA {edoc_final_name} "
                                f"(doc_action={ed_action})..."
                            )
                            try:
                                icsara_extract_text_fn = extract_observation_text
                                if edoc_text_cache and not is_openai_extraction_failure_text(edoc_text_cache):
                                    icsara_extract_text_fn = lambda _path, cached=edoc_text_cache: cached
                                icsara_obs = extract_icsara_observations(
                                    edoc_local,
                                    openai_client=openai_client,
                                    extract_text_fn=icsara_extract_text_fn,
                                )
                                if icsara_obs:
                                    print(f"    - Encontradas {len(icsara_obs)} observaciones ICSARA")
                                    for iobs in icsara_obs:
                                        iobs_payload = build_icsara_observation_payload(
                                            document_id=ed_id,
                                            project_case_id=expediente_id,
                                            observation_index=iobs['observation_index'],
                                            chapter=iobs.get('chapter', ''),
                                            content=iobs['content'],
                                        )
                                        iobs_action, iobs_id = backend.upsert_icsara_observation(iobs_payload)
                                        print(f"      [Backend] ICSARA obs {iobs['observation_index']} upserted: {iobs_action}")
                                else:
                                    print(f"    - No se encontraron observaciones en el ICSARA")
                            except Exception as icsara_err:
                                print(f"    ⚠ Error extrayendo observaciones ICSARA: {icsara_err}")
                        elif is_icsara_doc and ed_id:
                            print(
                                f"    - ICSARA {edoc_final_name} omitido "
                                f"(doc_action={ed_action}, process_reused_icsara={process_reused_icsara})"
                            )

                        try:
                            os.remove(edoc_local)
                        except Exception:
                            pass

                    except Exception as e:
                        print(f"    ⚠ Error procesando doc expediente {edoc_filename}: {e}")


            # C. UPSERT PAC OBSERVATIONS
            if pac_docs:
                print(f"  - Encontradas {len(pac_docs)} observaciones PAC para analizar")
            else:
                print(f"  - No se encontraron observaciones PAC para este proyecto")

            processed_pac_observations = []
            for d_idx, d in enumerate(pac_docs):
                obs_url = d.get('DocURL', '')
                obs_folio = d.get('Folio', '')
                obs_sender = d.get('Remitido Por', '')
                obs_addressee = d.get('Destinado A', '')
                obs_date = d.get('Fecha', '')

                print(f"    [{d_idx+1}/{len(pac_docs)}] Procesando observación folio={obs_folio}")

                signature = build_observation_signature(
                    case_id=expediente_id, folio=obs_folio, issuer=obs_sender,
                    received_at=normalize_backend_datetime(obs_date, fecha_pres),
                    recipient=obs_addressee, url_doc_original=obs_url
                )

                exists_check = backend.check_signatures([signature])
                
                content, answer_ice, answer_expediente, content_summary = '', '', '', ''

                if signature in exists_check:
                    existing_data = exists_check[signature]
                    content = existing_data.get('content', '')
                    answer_ice = existing_data.get('answer_ice', '')
                    answer_expediente = existing_data.get('answer_expediente', '')
                    content_summary = content
                    has_answers = bool(answer_ice) or bool(answer_expediente)
                    if has_answers:
                        print(f"    ♻ Observación {obs_folio} ya analizada en backend (answer_ice={len(answer_ice or '')} chars, answer_exp={len(answer_expediente or '')} chars). Reutilizando.")
                    else:
                        print(f"    ♻ Observación {obs_folio} existe en backend pero sin respuestas. Se re-analizará si hay OpenAI key.")
                        # Si no tiene respuestas, tratarla como nueva para volver a analizar
                        if obs_url and creds and not skip_analysis and OPENAI_API_KEY:
                            print(f"    - Re-descargando observación {obs_folio} para completar análisis OpenAI...")
                            obs_filename = f"{expediente_id}_obs_{d_idx}"
                            obs_temp = os.path.join(temp_dir, obs_filename + '_temp')
                            succ, ext = download_document(obs_url, obs_temp, session)
                            if succ:
                                obs_local = os.path.join(temp_dir, obs_filename + ext)
                                try: os.replace(obs_temp, obs_local)
                                except: obs_local = obs_temp
                                
                                print(f"    - Enviando observación {obs_folio} a OpenAI para análisis...")
                                analysis = analyze_observation_with_openai(
                                    obs_local, ice_local_path, 
                                    {'sender': obs_sender, 'addressee': obs_addressee, 'date': obs_date},
                                    expediente_files=expediente_files_metadata, creds=creds, temp_dir=temp_analysis_dir, ice_drive_url=ice_drive_url,
                                    client=openai_client
                                )
                                answer_ice = normalize_direct_statement(analysis.get('answer_ice', ''))
                                answer_expediente = normalize_direct_statement(analysis.get('answer_expediente', ''))
                                content_summary = normalize_direct_statement(analysis.get('content_summary', analysis.get('content', '')))
                                if not content:
                                    extracted = extract_observation_text(obs_local)
                                    content = extracted if extracted else "No se pudo extraer texto"
                                print(f"    - OpenAI respondió: content={len(content_summary or '')} chars, answer_ice={len(answer_ice or '')} chars, answer_exp={len(answer_expediente or '')} chars")

                                try: os.remove(obs_local)
                                except: pass
                else:
                    print(f"    - Observación {obs_folio} es nueva (firma no existe en backend)")
                    if obs_url and creds and not skip_analysis:
                        print(f"    - Descargando observación {obs_folio}...")
                        obs_filename = f"{expediente_id}_obs_{d_idx}"
                        obs_temp = os.path.join(temp_dir, obs_filename + '_temp')
                        succ, ext = download_document(obs_url, obs_temp, session)
                        if succ:
                            obs_local = os.path.join(temp_dir, obs_filename + ext)
                            try: os.replace(obs_temp, obs_local)
                            except: obs_local = obs_temp
                            upload_file_to_drive(creds, obs_local, obs_filename+ext, obs_storage_prefix)
                            
                            extracted = extract_observation_text(obs_local)
                            content = extracted if extracted else "No se pudo extraer texto"
                            print(f"    - Texto extraído: {len(content)} caracteres")
                            
                            # Upsert PAC Document
                            doc_payload = build_document_payload(
                                project_case_id=expediente_id,
                                original_filename=obs_filename+ext,
                                bucket_key=build_s3_key(obs_storage_prefix, obs_filename+ext),
                                title=f"Observacion {obs_folio}",
                                sea_submitted_at=obs_date,
                                uploaded_by=obs_sender,
                                recipient=obs_addressee
                            )
                            d_action, d_id = backend.upsert_document(doc_payload)
                            print(f"    [Backend] Documento {obs_filename+ext} upserted: {d_action} (id={d_id})")

                            if generate_embeddings and content and not is_openai_extraction_failure_text(content):
                                print(f"    - Generando embeddings para {obs_filename+ext}...")
                                chunks = chunk_text_for_embeddings(content, chunk_size=embedding_chunk_size, chunk_overlap=embedding_chunk_overlap)
                                if chunks:
                                    embedded_chunks = create_embeddings_for_chunks(openai_client, chunks, model=embedding_model, dimensions=embedding_dimensions, batch_size=embedding_batch_size)
                                    if d_id:
                                        for idx, chunk_data in enumerate(embedded_chunks):
                                            c_payload = build_chunk_payload(
                                                document_id=d_id,
                                                chunk_index=idx,
                                                text_content=chunk_data['text'],
                                                embedding=chunk_data['embedding'],
                                                embedding_model=embedding_model,
                                                embedding_dimension=embedding_dimensions
                                            )
                                            backend.upsert_document_chunk(c_payload)
                                        print(f"    [Backend] {len(embedded_chunks)} chunks upserted para {obs_filename+ext}")

                            if OPENAI_API_KEY:
                                print(f"    - Enviando observación {obs_folio} a OpenAI para análisis...")
                                analysis = analyze_observation_with_openai(
                                    obs_local, ice_local_path, 
                                    {'sender': obs_sender, 'addressee': obs_addressee, 'date': obs_date},
                                    expediente_files=expediente_files_metadata, creds=creds, temp_dir=temp_analysis_dir, ice_drive_url=ice_drive_url,
                                    client=openai_client
                                )
                                answer_ice = normalize_direct_statement(analysis.get('answer_ice', ''))
                                answer_expediente = normalize_direct_statement(analysis.get('answer_expediente', ''))
                                content_summary = normalize_direct_statement(analysis.get('content_summary', analysis.get('content', '')))
                                print(f"    - OpenAI respondió: content={len(content_summary or '')} chars, answer_ice={len(answer_ice or '')} chars, answer_exp={len(answer_expediente or '')} chars")
                            else:
                                print(f"    ⚠ No hay OPENAI_API_KEY, saltando análisis de observación {obs_folio}")

                            try: os.remove(obs_local)
                            except: pass
                        else:
                            print(f"    ⚠ Error descargando observación {obs_folio}, continuando...")
                    elif not obs_url:
                        print(f"    ⚠ Observación {obs_folio} no tiene URL de documento")
                    elif not creds:
                        print(f"    ⚠ No hay credenciales S3 configuradas")

                obs_payload = build_observation_payload(
                    case_id=expediente_id, folio=obs_folio, sender=obs_sender, addressee=obs_addressee,
                    date=obs_date, url_doc_original=obs_url, content=content, content_summary=content_summary,
                    answer_ice=answer_ice, answer_expediente=answer_expediente,
                    project_holder=titular, project_submitted_at=fecha_pres
                )
                o_action, o_id = backend.upsert_observation(obs_payload)
                print(f"    [Backend] Observación {obs_folio} upserted: {o_action} (id={o_id})")
                processed_pac_observations.append({
                    'sender': obs_sender,
                    'date': obs_date,
                    'content': content,
                    'content_summary': content_summary or content,
                })

            # D. ICE EMBEDDED OBSERVATIONS
            if ice_local_path and os.path.exists(ice_local_path) and OPENAI_API_KEY and not skip_analysis:
                print(f'    - Buscando observaciones embebidas en ICE de {expediente_id}...')
                ice_obs = extract_ice_observations_with_openai(
                    ice_local_path, expediente_id,
                    pac_observations=processed_pac_observations,
                    temp_dir=temp_analysis_dir
                )
                for i_idx, i_obs in enumerate(ice_obs):
                    i_folio = i_obs.get('folio') or f"{expediente_id}-ice-obs-{i_idx}"
                    i_sender = i_obs.get('sender', 'SEIA')
                    i_payload = build_observation_payload(
                        case_id=expediente_id, folio=i_folio, sender=i_sender, addressee=i_obs.get('addressee',''),
                        date=i_obs.get('date',''), url_doc_original=ice_drive_url, content=i_obs.get('content',''),
                        content_summary=i_obs.get('content_summary',''), answer_ice=i_obs.get('answer_ice',''),
                        answer_expediente=i_obs.get('answer_expediente',''), project_holder=titular, project_submitted_at=fecha_pres
                    )
                    # No chequamos firma antes porque son nuevas extraidas del ICE
                    ia_action, ia_id = backend.upsert_observation(i_payload)
                    print(f"    [Backend] Obs embebida {i_folio} upserted: {ia_action}")

            if ice_local_path and os.path.exists(ice_local_path):
                try: os.remove(ice_local_path)
                except: pass

        except Exception as e:
            import traceback
            traceback.print_exc()
            print(f'Error procesando proyecto {proj_url}: {e}')

    print("\n✅ Scrapeo continuo finalizado exitosamente.")
    
    try:
        shutil.rmtree(temp_dir)
        shutil.rmtree(temp_analysis_dir)
    except: pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='SEIA Scraper')
    parser.add_argument('--headless', action='store_true', help='Run headless')
    parser.add_argument('--out-xlsx', default='seia_observaciones.xlsx', help='Output file')
    parser.add_argument('--max-pages', type=int, default=None, help='Max pages')
    parser.add_argument('--presentacion-min', default=None, help='Fecha de presentación desde (dd/mm/yyyy)')
    parser.add_argument('--presentacion-max', default=None, help='Fecha de presentación hasta (dd/mm/yyyy)')
    parser.add_argument(
        '--project-sector',
        choices=sorted(PROJECT_SECTOR_FILTERS.keys()),
        default='mineria',
        help='Project sector filter preset',
    )
    parser.add_argument(
        '--id-tipoexpediente',
        default=None,
        help='Override comma-separated project type filter for the selected sector',
    )
    parser.add_argument('--skip-analysis', action='store_true', help='Skip analysis')
    parser.add_argument('--incremental', action='store_true', help='Incremental mode')
    parser.add_argument('--embeddings', action='store_true', help='Generate and upload embeddings')
    parser.add_argument(
        '--skip-reused-icsara',
        action='store_true',
        help='Skip ICSARA observation extraction for documents already present in backend',
    )
    args = parser.parse_args()

    log_file = setup_logging()
    print(f"📝 Log guardado en: {log_file}")

    try:
        selected_filters = resolve_filters(args.project_sector, args.id_tipoexpediente)
        scrape(
            headless=args.headless,
            out_xlsx=args.out_xlsx,
            max_pages=args.max_pages,
            presentacion_min=args.presentacion_min,
            presentacion_max=args.presentacion_max,
            filters=selected_filters,
            project_sector=args.project_sector,
            skip_analysis=args.skip_analysis,
            incremental=args.incremental,
            generate_embeddings=args.embeddings,
            process_reused_icsara=not args.skip_reused_icsara
        )
    finally:
        close_logging()

