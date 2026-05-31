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
from typing import Any

# ---------------------------------------------------------------------------
# Fase 1: Limpieza de texto
# ---------------------------------------------------------------------------

# Patrones de ruido que se repiten en cada página del ICSARA
_VALIDATOR_PATTERN = re.compile(
    r'Para\s+validar\s+las\s+firmas\s+de\s+este\s+documento\s+usted\s+debe\s+'
    r'ingresar\s+a\s+la\s+siguiente\s+url\s*'
    r'https?://validador\.sea\.gob\.cl/validar/\d+',
    re.IGNORECASE | re.DOTALL,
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

# Patrón para observaciones con numeración jerárquica: "1.1.1", "1.1.1.", "7.5.1.10."
# Debe estar al inicio de línea (o tras espacios) seguido de un espacio y texto
_OBS_INDEX_PATTERN = re.compile(
    r'^[ \t]*(\d+(?:\.\d+)+\.?)\s+',
    re.MULTILINE,
)

# Patrón para capítulos principales: "1.1 Título", "1.4 Patrimonio Cultural"
# Solo 2 niveles de profundidad = título de sección
_CHAPTER_PATTERN = re.compile(
    r'^[ \t]*(\d+\.\d+)\s+([A-ZÁÉÍÓÚÑÜ][^\n]+)',
    re.MULTILINE,
)

# Patrón para capítulos romanos: "I. DESCRIPCIÓN DE PROYECTO", "II. MEDIO AMBIENTE"
_ROMAN_CHAPTER_PATTERN = re.compile(
    r'^[ \t]*(I{1,3}|IV|V|VI{0,3}|IX|X{0,3})\.\s+([A-ZÁÉÍÓÚÑÜ][^\n]+)',
    re.MULTILINE,
)


def _get_depth(index: str) -> int:
    """Retorna la profundidad de un índice jerárquico.

    "1.1" -> 2, "1.1.1" -> 3, "7.5.1.10" -> 4
    """
    return len(index.rstrip('.').split('.'))


def presegment_observations(clean_text: str) -> list[dict[str, Any]]:
    """Fase 2: Pre-segmenta el texto en candidatos a observación.

    Identifica los puntos de corte usando patrones de numeración jerárquica
    y construye la ruta de capítulos.

    Args:
        clean_text: Texto limpio (post Fase 1).

    Returns:
        Lista de dicts con:
        - index: numeración detectada (ej: "1.4.3")
        - chapter: ruta de capítulos (ej: "Descripción de Proyecto > Patrimonio Cultural")
        - raw_text: texto completo del segmento
    """
    if not clean_text:
        return []

    # 1. Encontrar todos los capítulos romanos (nivel superior)
    roman_chapters: dict[int, str] = {}
    for m in _ROMAN_CHAPTER_PATTERN.finditer(clean_text):
        roman_chapters[m.start()] = m.group(2).strip()

    # 2. Encontrar todos los sub-capítulos (X.Y Título)
    sub_chapters: dict[int, tuple[str, str]] = {}
    for m in _CHAPTER_PATTERN.finditer(clean_text):
        idx = m.group(1)
        title = m.group(2).strip()
        if _get_depth(idx) == 2:  # Solo sub-capítulos, no observaciones
            sub_chapters[m.start()] = (idx, title)

    # 3. Encontrar todas las observaciones (X.Y.Z o más profundo)
    obs_matches = []
    for m in _OBS_INDEX_PATTERN.finditer(clean_text):
        idx = m.group(1).rstrip('.')
        depth = _get_depth(idx)
        if depth >= 3:  # Solo observaciones, no capítulos
            obs_matches.append((m.start(), m.end(), idx))

    if not obs_matches:
        return []

    # 4. Construir segmentos con contexto de capítulo
    segments = []
    current_roman = ''
    current_sub_chapter = ''

    # Ordenar todas las posiciones para rastrear capítulos
    all_chapter_positions = sorted(roman_chapters.keys())
    all_sub_positions = sorted(sub_chapters.keys())

    for i, (start, end, idx) in enumerate(obs_matches):
        # Determinar capítulo romano actual
        for pos in all_chapter_positions:
            if pos < start:
                current_roman = roman_chapters[pos]
            else:
                break

        # Determinar sub-capítulo actual
        for pos in all_sub_positions:
            if pos < start:
                sub_idx, sub_title = sub_chapters[pos]
                # Solo asignar si el sub-capítulo es padre del índice actual
                if idx.startswith(sub_idx + '.'):
                    current_sub_chapter = sub_title
            else:
                break

        # Construir ruta de capítulo
        chapter_parts = []
        if current_roman:
            chapter_parts.append(current_roman)
        if current_sub_chapter:
            chapter_parts.append(current_sub_chapter)
        chapter = ' > '.join(chapter_parts)

        # Extraer texto hasta el siguiente índice
        if i + 1 < len(obs_matches):
            next_start = obs_matches[i + 1][0]
        else:
            next_start = len(clean_text)

        raw_text = clean_text[end:next_start].strip()

        # Filtrar segmentos demasiado cortos (probablemente no son observaciones)
        if len(raw_text) < 20:
            continue

        segments.append({
            'index': idx,
            'chapter': chapter,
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
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {'role': 'system', 'content': _SYSTEM_PROMPT},
                    {'role': 'user', 'content': user_prompt},
                ],
                response_format={'type': 'json_object'},
                temperature=0.1,
                max_tokens=16000,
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
