import time
import argparse
from urllib.parse import urljoin

import requests
import pandas as pd
from bs4 import BeautifulSoup
import re
from datetime import datetime


BASE = "https://seia.sea.gob.cl"
AJAX_SEARCH = urljoin(BASE, "/busqueda/buscarProyectoResumenAction.php")

# Filters used in the site JS (as comma-separated strings for the AJAX endpoint)
FILTERS = {
    'selectRegion': '3', # Región de Atacama
    'tipoPresentacion': 'Ambos',
    'projectStatus': '507,4,1000,8,30,5,60,40',
    'id_tipoexpediente': '139,700,701,140,702,141-706,703,142,143-704,705'
}


def extract_documents_from_evaluacion_html(html, base=BASE):
    """Parse evaluation HTML and return list of observation documents."""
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
    """Extract documents from a PAC / participación ciudadana HTML fragment.
    Finds the table whose headers include 'Documento' and 'Remitido Por',
    maps column indices and returns rows where 'Documento' contains 'Observacion'.
    """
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
    """Return the numeric id_expediente from a project URL, or empty string."""
    if not url:
        return ''
    m = re.search(r'id_expediente=(\d+)', url)
    return m.group(1) if m else ''


def extract_ice_url_from_eval_html(html, base=BASE, session=None, expediente_id=None):
    """Search for 'Informe consolidado de la evaluación de impacto ambiental (ICE)' document in evaluation HTML.
    Returns tuple (exists: bool, url: str).
    """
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
    
    # If we have expediente_id, go directly to the AJAX endpoint
    # This bypasses the JavaScript-loaded page and gets the actual document table
    if expediente_id and session:
        try:
            # The evaluation page loads documents via AJAX from this endpoint
            ajax_url = f'{base}/expediente/xhr_expediente2.php?id_expediente={expediente_id}'
            print(f'  - Fetching documents from AJAX endpoint: {ajax_url}')
            r_ajax = session.get(ajax_url, timeout=30)
            r_ajax.raise_for_status()
            return search_ice_in_html(r_ajax.text)
        except Exception as e:
            print(f'  - Error fetching AJAX content: {e}')
            # Fall back to searching in the provided HTML
    
    # Fallback: try to find ICE in the main HTML (unlikely to work due to JS loading)
    if html:
        found, url = search_ice_in_html(html)
        if found:
            return found, url
    
    return False, ''


def scrape(headless, out_xlsx, max_pages=None, presentacion_min=None, presentacion_max=None):
    session = requests.Session()
    session.headers.update({'User-Agent': 'Mozilla/5.0 (compatible; SEIA-scraper/1.0)'} )

    all_projects = []
    page = 1
    per_page = 50
    rows_out = []  # Project-level data (one row per project)
    rows_observaciones = []  # Observation documents (one row per document)
    
    print('Requesting project list via AJAX endpoint...')
    while True:
        payload = {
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
            'offset': page,
            'limit': per_page,
        }
        try:
            r = session.post(AJAX_SEARCH, data=payload, timeout=30)
            r.raise_for_status()
            js = r.json()
        except Exception as e:
            print('Error fetching AJAX page', page, e)
            break

        data = js.get('data') if isinstance(js, dict) else None
        if not data:
            break
        for row in data:
            # try expected keys for URL and keep the whole metadata row
            url = row.get('EXPEDIENTE_URL_PPAL') or row.get('EXPEDIENTE_URL_FICHA') or row.get('EXPEDIENTE_URL')
            if not url and row.get('ID_EXPEDIENTE'):
                url = urljoin(BASE, f"/expediente/expediente.php?id_expediente={row.get('ID_EXPEDIENTE')}")
            if url:
                all_projects.append({'url': url, 'meta': row})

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
    projects = []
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

    rows_out = []
    fecha_info = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    for idx, proj_item in enumerate(projects, 1):
        proj_url = proj_item.get('url')
        meta = proj_item.get('meta', {})
        print(f'Processing ({idx}/{len(projects)}): {proj_url}')
        try:
            r = session.get(proj_url, timeout=30)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'lxml')
            has_recursos, recursos_url = check_recursos_tab_from_soup(soup)

            # find evaluation tab link
            a_eval = soup.find('a', string=lambda s: s and 'Expediente de Evaluación' in s)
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
                    'Posee pestaña de "Recursos Administrativos"': 'Sí' if has_recursos else 'No',
                    'Existe ICE': 'No',
                    'URL ICE original': '',
                    'Participación Ciudadana': 'No',
                    '# Observaciones': 0,
                    'Posee Observaciones': 'No'
                })
                continue

            r2 = session.get(eval_url, timeout=30)
            r2.raise_for_status()
            eval_soup = BeautifulSoup(r2.text, 'lxml')

            # Detect presence of "Participación Ciudadana" (PAC) button/link
            has_pac = False
            # Check main project page and evaluation fragment for PAC indicators
            try:
                if soup.find('button', id=lambda s: s and 'pac' in s.lower()):
                    has_pac = True
                elif soup.find('a', string=lambda s: s and 'participación ciudadana' in s.lower()):
                    has_pac = True
                elif eval_soup.find('button', id=lambda s: s and 'pac' in s.lower()):
                    has_pac = True
                elif eval_soup.find('a', href=lambda h: h and 'xhr_documentos_pac.php' in h):
                    has_pac = True
                else:
                    for tag in eval_soup.find_all(attrs={'onclick': True}):
                        v = tag.get('onclick') or ''
                        if 'xhr_documentos_pac' in v:
                            has_pac = True
                            break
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
                    rp = session.get(pac_url, timeout=30)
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
                    'Posee pestaña de "Recursos Administrativos"': 'Sí' if has_recursos else 'No',
                    'Existe ICE': 'Sí' if ice_exists else 'No',
                    'URL ICE original': ice_url,
                    'Participación Ciudadana': 'Sí' if has_pac else 'No',
                    '# Observaciones': len(docs),
                    'Posee Observaciones': 'Sí'
                })
                
                # Add multiple rows to observations table (one per document)
                for d in docs:
                    rows_observaciones.append({
                        'ID Expediente': expediente_id,
                        'URL Proyecto': proj_url,
                        'Nombre del Proyecto': nombre,
                        'Año Presentación': anio_present,
                        'Tipo de Remitente': d.get('Remitido Por',''),
                        'Remitente': d.get('Remitido Por',''),
                        'Destinatario': d.get('Destinado A',''),
                        'Fecha': d.get('Fecha',''),
                        'URL documento original': d.get('DocURL','')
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
                    'Posee pestaña de "Recursos Administrativos"': 'Sí' if has_recursos else 'No',
                    'Existe ICE': 'Sí' if ice_exists else 'No',
                    'URL ICE original': ice_url,
                    'Participación Ciudadana': 'Sí' if has_pac else 'No',
                    '# Observaciones': 0,
                    'Posee Observaciones': 'No'
                })

        except Exception as e:
            print(f'Error procesando {proj_url}: {e}')

    # Create two DataFrames and save to separate sheets
    df_proyectos = pd.DataFrame(rows_out)
    df_observaciones = pd.DataFrame(rows_observaciones)
    
    with pd.ExcelWriter(out_xlsx, engine='openpyxl') as writer:
        df_proyectos.to_excel(writer, sheet_name='Proyectos', index=False)
        df_observaciones.to_excel(writer, sheet_name='Observaciones', index=False)
    
    print(f'Saved results to {out_xlsx}')
    print(f'  - Proyectos: {len(df_proyectos)} rows')
    print(f'  - Observaciones: {len(df_observaciones)} rows')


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
