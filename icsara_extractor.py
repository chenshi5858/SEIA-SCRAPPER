"""Pipeline de extracción de observaciones desde documentos ICSARA.

Los ICSARA (Informe Consolidado de Solicitud de Aclaraciones, Rectificaciones
y/o Ampliaciones) consolidan observaciones de múltiples organismos públicos.

Pipeline de 3 fases:
  1. Extracción de texto + limpieza de ruido de página
  2. Pre-segmentación local con regex (sin costo API)
  3. Estructuración con OpenAI por lotes (GPT-4o-mini)
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any


TRANSIENT_ERROR_PATTERNS = (
    'connection error',
    'connection aborted',
    'connection reset',
    'connection refused',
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
    'service unavailable',
    'bad gateway',
    'gateway timeout',
    'too many requests',
    'rate limit',
)


def _is_transient_error(error: Exception) -> bool:
    response = getattr(error, 'response', None)
    status_code = getattr(response, 'status_code', None)
    if status_code in {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}:
        return True

    text = str(error or '').lower()
    return any(pattern in text for pattern in TRANSIENT_ERROR_PATTERNS)


def _retry_wait_seconds(attempt: int) -> int:
    return min(300, 2 ** min(max(attempt, 1), 8))


def _call_with_transient_retries(operation, description: str):
    attempt = 1
    while True:
        try:
            return operation()
        except Exception as e:
            if _is_transient_error(e):
                wait = _retry_wait_seconds(attempt)
                print(
                    f"      [OpenAI] {description}: error transitorio; "
                    f"reintentando en {wait}s (intento {attempt}, sin limite): {e}"
                )
                time.sleep(wait)
                attempt += 1
                continue
            raise

# ---------------------------------------------------------------------------
# Fase 1: Limpieza de texto
# ---------------------------------------------------------------------------

# Patrones de ruido que se repiten en cada página del ICSARA
_VALIDATOR_PATTERN = re.compile(
    r'^[^\n]*Para\s+validar\s+las\s+firmas\s+de\s+este\s+documento\s+usted\s+debe\s+'
    r'ingresar\s+a\s+la\s+siguiente\s+url[ \t]*'
    r'(?:\n?[^\n]*https?://validador\.sea\.gob\.cl/validar/[A-Za-z0-9]+)?[^\n]*$',
    re.IGNORECASE | re.MULTILINE,
)

_VALIDATOR_URL_PATTERN = re.compile(
    r'^[^\n]*https?://validador\.sea\.gob\.cl/validar/[A-Za-z0-9]+[^\n]*$',
    re.IGNORECASE | re.MULTILINE,
)

# Bloque de firma QR (imagen + texto de validación) — puede tener variantes
_SIGNATURE_BLOCK_PATTERN = re.compile(
    r'(?:Firmado\s+electr[oó]nicamente\s+por|'
    r'Firmado\s+con\s+certificado\s+digital\s+acreditado|'
    r'Este\s+documento\s+ha\s+sido\s+firmado)'
    r'[^\n]*(?:\n[^\n]*){0,3}',
    re.IGNORECASE,
)

# Número de página aislado (ej: "Página 5 de 120", "5/120", "- 5 -")
_PAGE_NUMBER_PATTERN = re.compile(
    r'^(?:P[aá]gina\s+\d+\s+de\s+\d+|\d+\s*/\s*\d+|-\s*\d+\s*-)$',
    re.IGNORECASE | re.MULTILINE,
)


def clean_icsara_text(raw_text: str) -> str:
    """Fase 1: Elimina ruido de página (firmas, URLs validador, QR).

    Args:
        raw_text: Texto crudo extraído del PDF.

    Returns:
        Texto limpio sin artefactos de paginación.
    """
    if not raw_text:
        return ''

    text = raw_text

    # Eliminar bloques de validador
    text = _VALIDATOR_PATTERN.sub('', text)
    text = _VALIDATOR_URL_PATTERN.sub('', text)

    # Eliminar bloques de firma
    text = _SIGNATURE_BLOCK_PATTERN.sub('', text)

    # Eliminar números de página aislados
    text = _PAGE_NUMBER_PATTERN.sub('', text)

    # Limpiar líneas vacías excesivas
    text = re.sub(r'\n{3,}', '\n\n', text)

    # Reconstruir oraciones cortadas por page break:
    # Si una línea termina en minúscula/coma y la siguiente empieza en minúscula,
    # es probable que el page break cortó la oración
    lines = text.split('\n')
    reconstructed = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        # Verificar si esta línea continúa en la siguiente (cortada por page break)
        if (
            i + 1 < len(lines)
            and line
            and lines[i + 1].strip()
            and line[-1] in (',', ';', '-')
            and lines[i + 1].strip()[0].islower()
        ):
            # Concatenar con la siguiente línea
            if line.endswith('-'):
                # Palabra cortada con guión
                reconstructed.append(line[:-1] + lines[i + 1].strip())
            else:
                reconstructed.append(line + ' ' + lines[i + 1].strip())
            i += 2
        else:
            reconstructed.append(line)
            i += 1

    return '\n'.join(reconstructed).strip()


# ---------------------------------------------------------------------------
# Fase 2: Pre-segmentación con regex
# ---------------------------------------------------------------------------

# Patrón para encabezados numerados: "1.1", "1.1.1.", "7.5.1.10."
# En ICSARA el mismo formato puede ser título, subtítulo u observación.
_NUMERIC_HEADING_PATTERN = re.compile(
    r'^[ \t]*(\d+(?:\.\d+)+\.?)\s+([^\n]+)',
    re.MULTILINE,
)

# Patron para capitulos numerados de primer nivel: "1. Descripcion de proyecto."
_TOP_LEVEL_NUMERIC_CHAPTER_PATTERN = re.compile(
    r'^[ \t]*(\d+)\.\s+([A-ZÁÉÍÓÚÑÜ][^\n]+)',
    re.MULTILINE,
)

# Patrón para capítulos romanos: "I. DESCRIPCIÓN DE PROYECTO", "IV. ESTABLECIMIENTO..."
_ROMAN_CHAPTER_PATTERN = re.compile(
    r'^[ \t]*([IVXLCDM]+)\.\s+([A-ZÁÉÍÓÚÑÜ][^\n]+)',
    re.MULTILINE,
)


def _get_depth(index: str) -> int:
    """Retorna la profundidad de un índice jerárquico.

    "1.1" -> 2, "1.1.1" -> 3, "7.5.1.10" -> 4
    """
    return len(index.rstrip('.').split('.'))


def _looks_like_section_title(title: str) -> bool:
    """Heuristica conservadora para evitar confundir bullets romanos con capitulos."""
    text = str(title or '').strip()
    if not text:
        return False

    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False

    uppercase_count = sum(1 for ch in letters if ch.isupper())
    uppercase_ratio = uppercase_count / len(letters)

    # Los capitulos romanos en ICSARA suelen estar en mayusculas y ser cortos.
    # En cambio, bullets como "II. Presentar un programa..." son oraciones.
    return uppercase_ratio >= 0.65 and len(text) <= 140


def _is_descendant_index(child_index: str, parent_index: str) -> bool:
    """True si child_index esta bajo parent_index en la jerarquia."""
    parent = parent_index.rstrip('.')
    child = child_index.rstrip('.')
    return child.startswith(parent + '.') and _get_depth(child) > _get_depth(parent)


def _find_next_boundary(
    *,
    start: int,
    current_depth: int | None,
    numeric_headings: list[dict[str, Any]],
    roman_chapters: list[dict[str, Any]],
    same_or_parent_only: bool,
    top_level_chapters: list[dict[str, Any]] | None = None,
) -> int | None:
    """Encuentra el siguiente limite estructural despues de start."""
    candidates: list[int] = []

    for heading in numeric_headings:
        if heading['start'] <= start:
            continue
        if same_or_parent_only and current_depth is not None:
            if heading['depth'] > current_depth:
                continue
        candidates.append(heading['start'])

    for chapter in roman_chapters:
        if chapter['start'] > start:
            candidates.append(chapter['start'])

    for chapter in top_level_chapters or []:
        if chapter['start'] > start:
            candidates.append(chapter['start'])

    return min(candidates) if candidates else None


def _heading_has_descendants(
    heading: dict[str, Any],
    numeric_headings: list[dict[str, Any]],
    roman_chapters: list[dict[str, Any]],
    top_level_chapters: list[dict[str, Any]],
    text_length: int,
) -> bool:
    """Determina si un encabezado numerado funciona como seccion.

    Ejemplos reales:
      - "1.4 Patrimonio Cultural" seguido de "1.4.1" => seccion.
      - "4.1 Se solicita..." sin hijos => observacion.
    """
    boundary = _find_next_boundary(
        start=heading['start'],
        current_depth=heading['depth'],
        numeric_headings=numeric_headings,
        roman_chapters=roman_chapters,
        same_or_parent_only=True,
        top_level_chapters=top_level_chapters,
    )
    if boundary is None:
        boundary = text_length

    for candidate in numeric_headings:
        if candidate['start'] <= heading['start']:
            continue
        if candidate['start'] >= boundary:
            break
        if _is_descendant_index(candidate['index'], heading['index']):
            return True

    return False


def presegment_observations(clean_text: str) -> list[dict[str, Any]]:
    """Fase 2: Pre-segmenta el texto en candidatos a observacion.

    Los ICSARA reales mezclan niveles:
    - "1.4 Patrimonio Cultural" puede ser subtitulo si contiene "1.4.1".
    - "4.1 Se solicita..." puede ser observacion directa bajo un capitulo romano.

    Por eso se toma como observacion cada hoja de la jerarquia numerica, y
    los encabezados con hijos se usan solo para construir el contexto.
    """
    if not clean_text:
        return []

    roman_chapters: list[dict[str, Any]] = []
    for match in _ROMAN_CHAPTER_PATTERN.finditer(clean_text):
        title = match.group(2).strip()
        if not _looks_like_section_title(title):
            continue
        roman_chapters.append({
            'start': match.start(),
            'end': match.end(),
            'title': title,
        })

    top_level_chapters: list[dict[str, Any]] = []
    for match in _TOP_LEVEL_NUMERIC_CHAPTER_PATTERN.finditer(clean_text):
        top_level_chapters.append({
            'start': match.start(),
            'end': match.end(),
            'index': match.group(1).rstrip('.'),
            'depth': 1,
            'title': match.group(2).strip(),
        })

    numeric_headings: list[dict[str, Any]] = []
    for match in _NUMERIC_HEADING_PATTERN.finditer(clean_text):
        index = match.group(1).rstrip('.')
        numeric_headings.append({
            'start': match.start(),
            'content_start': match.start(2),
            'end': match.end(),
            'index': index,
            'depth': _get_depth(index),
            'line_text': match.group(2).strip(),
        })

    if not numeric_headings:
        return []

    for heading in numeric_headings:
        heading['is_chapter'] = _heading_has_descendants(
            heading=heading,
            numeric_headings=numeric_headings,
            roman_chapters=roman_chapters,
            top_level_chapters=top_level_chapters,
            text_length=len(clean_text),
        )

    chapter_headings = [
        heading for heading in numeric_headings if heading['is_chapter']
    ]
    observation_headings = [
        heading for heading in numeric_headings if not heading['is_chapter']
    ]

    segments = []
    for heading in observation_headings:
        chapter_parts = []

        roman_parent = ''
        roman_parent_start = -1
        for chapter in roman_chapters:
            if chapter['start'] < heading['start']:
                roman_parent = chapter['title']
                roman_parent_start = chapter['start']
            else:
                break

        top_level_parent = ''
        for chapter in top_level_chapters:
            if (
                chapter['start'] < heading['start']
                and chapter['start'] > roman_parent_start
                and heading['index'].startswith(chapter['index'] + '.')
            ):
                top_level_parent = chapter['title']
            elif chapter['start'] > heading['start']:
                break
        if top_level_parent:
            chapter_parts.append(top_level_parent)
        elif roman_parent:
            chapter_parts.append(roman_parent)

        numeric_parents = [
            parent
            for parent in chapter_headings
            if (
                parent['start'] < heading['start']
                and _is_descendant_index(heading['index'], parent['index'])
            )
        ]
        numeric_parents.sort(key=lambda item: item['depth'])
        chapter_parts.extend(parent['line_text'] for parent in numeric_parents)

        next_start = _find_next_boundary(
            start=heading['start'],
            current_depth=None,
            numeric_headings=numeric_headings,
            roman_chapters=roman_chapters,
            same_or_parent_only=False,
            top_level_chapters=top_level_chapters,
        )
        if next_start is None:
            next_start = len(clean_text)

        raw_text = clean_text[heading['content_start']:next_start].strip()
        if len(raw_text) < 20:
            continue

        segments.append({
            'index': heading['index'],
            'chapter': ' > '.join(chapter_parts),
            'raw_text': raw_text,
        })

    return segments


# ---------------------------------------------------------------------------
# Fase 3: Estructuración con OpenAI
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """Eres un experto en documentos ICSARA del Sistema de Evaluación de Impacto Ambiental (SEIA) de Chile.

Un ICSARA (Informe Consolidado de Solicitud de Aclaraciones, Rectificaciones y/o Ampliaciones) contiene observaciones de organismos públicos (OAECA) dirigidas al titular del proyecto.

Te paso un lote de fragmentos pre-segmentados de un ICSARA. Cada fragmento tiene un índice numérico y texto.

Para CADA fragmento, debes:
1. Determinar si es una observación válida (una solicitud concreta de información, aclaración o acción al titular).
2. Si es válida, limpiar y estructurar el texto completo, preservando TODO el contenido técnico incluidas tablas, coordenadas y listas.
3. Si NO es válida (es un encabezado, introducción, o texto administrativo sin solicitud concreta), marcarlo como inválido.

Responde EXCLUSIVAMENTE con un JSON con esta estructura:
{"observations": [{"observation_index": "1.4.3", "chapter": "Descripción de Proyecto > Patrimonio Cultural", "content": "texto limpio completo de la observación", "is_valid": true}]}

Reglas:
- Preserva el texto COMPLETO de cada observación, no lo resumas ni lo recortes.
- Mantén tablas, coordenadas, referencias legales y datos técnicos tal cual.
- Preserva viñetas, numerales internos (i., ii., a), b), •) y saltos de tabla; no conviertas listas o tablas en un resumen narrativo.
- Un fragmento que solo introduce un tema sin hacer una solicitud concreta NO es una observación válida.
- Responde SOLO con JSON válido, sin texto adicional."""


def _build_batch_prompt(segments: list[dict]) -> str:
    """Construye el prompt del usuario con los segmentos a procesar."""
    parts = []
    for seg in segments:
        parts.append(
            f"--- Fragmento {seg['index']} ---\n"
            f"Capítulo: {seg['chapter']}\n"
            f"Texto:\n{seg['raw_text']}\n"
        )
    return '\n'.join(parts)


def structure_with_openai(
    client,
    segments: list[dict[str, Any]],
    batch_size: int = 15,
    model: str = 'gpt-4o-mini',
) -> list[dict[str, Any]]:
    """Fase 3: Valida y estructura observaciones con OpenAI por lotes.

    Args:
        client: Cliente OpenAI inicializado.
        segments: Segmentos pre-segmentados de Fase 2.
        batch_size: Observaciones por llamada a la API.
        model: Modelo de OpenAI a usar.

    Returns:
        Lista de observaciones válidas con contenido limpio.
    """
    if not segments or not client:
        return []

    all_observations = []

    for i in range(0, len(segments), batch_size):
        batch = segments[i:i + batch_size]
        user_prompt = _build_batch_prompt(batch)

        try:
            response = _call_with_transient_retries(
                lambda: client.chat.completions.create(
                    model=model,
                    messages=[
                        {'role': 'system', 'content': _SYSTEM_PROMPT},
                        {'role': 'user', 'content': user_prompt},
                    ],
                    response_format={'type': 'json_object'},
                    temperature=0.1,
                    max_tokens=16000,
                ),
                f"Lote {batch[0]['index']}-{batch[-1]['index']}",
            )

            result_text = response.choices[0].message.content
            result = json.loads(result_text)
            observations = result.get('observations', [])

            for obs in observations:
                if obs.get('is_valid', False):
                    all_observations.append({
                        'observation_index': obs.get('observation_index', ''),
                        'chapter': obs.get('chapter', ''),
                        'content': obs.get('content', ''),
                    })

            batch_start = batch[0]['index']
            batch_end = batch[-1]['index']
            print(
                f"      [OpenAI] Lote {batch_start}-{batch_end}: "
                f"{len([o for o in observations if o.get('is_valid')])} "
                f"observaciones válidas de {len(batch)} candidatos"
            )

        except json.JSONDecodeError as e:
            print(f"      [WARN] Error parseando JSON de OpenAI: {e}")
            # Fallback: usar los segmentos directamente sin validación LLM
            for seg in batch:
                all_observations.append({
                    'observation_index': seg['index'],
                    'chapter': seg['chapter'],
                    'content': seg['raw_text'],
                })
        except Exception as e:
            print(f"      [WARN] Error en llamada OpenAI: {e}")
            # Fallback: usar los segmentos directamente
            for seg in batch:
                all_observations.append({
                    'observation_index': seg['index'],
                    'chapter': seg['chapter'],
                    'content': seg['raw_text'],
                })

    return all_observations


# ---------------------------------------------------------------------------
# Pipeline completo
# ---------------------------------------------------------------------------

def extract_icsara_observations(
    file_path: str,
    openai_client=None,
    extract_text_fn=None,
) -> list[dict[str, Any]]:
    """Pipeline completo de extracción de observaciones ICSARA.

    Args:
        file_path: Ruta local al archivo PDF del ICSARA.
        openai_client: Cliente OpenAI para Fase 3. Si es None, solo ejecuta
                       Fases 1 y 2 (pre-segmentación sin validación LLM).
        extract_text_fn: Función para extraer texto del PDF. Si es None, se
                         importa de seia_scraper_s3.

    Returns:
        Lista de dicts con observation_index, chapter, content.
    """
    if not file_path or not os.path.exists(file_path):
        print(f"      [ICSARA] Archivo no encontrado: {file_path}")
        return []

    # Importar función de extracción de texto del scraper
    if extract_text_fn is None:
        from seia_scraper_s3 import extract_observation_text
        extract_text_fn = extract_observation_text

    # Fase 1: Extraer y limpiar texto
    raw_text = extract_text_fn(file_path)
    if not raw_text or len(raw_text) < 100:
        print(f"      [ICSARA] Texto insuficiente ({len(raw_text) if raw_text else 0} chars)")
        return []

    clean_text = clean_icsara_text(raw_text)
    print(f"      [ICSARA] Fase 1: {len(raw_text)} -> {len(clean_text)} chars (limpieza)")

    # Fase 2: Pre-segmentación
    segments = presegment_observations(clean_text)
    print(f"      [ICSARA] Fase 2: {len(segments)} candidatos a observación detectados")

    if not segments:
        return []

    # Fase 3: Estructuración con OpenAI (si disponible)
    if openai_client:
        observations = structure_with_openai(openai_client, segments)
        print(f"      [ICSARA] Fase 3: {len(observations)} observaciones válidas confirmadas")
        return observations
    else:
        # Sin OpenAI, retornar segmentos directamente
        print(f"      [ICSARA] Fase 3 omitida (sin cliente OpenAI)")
        return [
            {
                'observation_index': seg['index'],
                'chapter': seg['chapter'],
                'content': seg['raw_text'],
            }
            for seg in segments
        ]
