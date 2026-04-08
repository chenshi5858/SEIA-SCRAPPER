import json
from datetime import datetime
import os
import re
import html as html_lib

def load_json(filepath):
    """Carga el archivo JSON"""
    with open(filepath, 'r', encoding='utf-8') as f:
        return json.load(f)


def escape_html(value):
    return html_lib.escape(str(value) if value is not None else '', quote=True)


def escape_html_multiline(value):
    return escape_html(value).replace('\n', '<br>')


def safe_dom_id(value):
    dom_id = re.sub(r'[^A-Za-z0-9_-]', '_', str(value) if value is not None else '')
    return dom_id or 'proyecto'


def is_valid_external_url(value):
    raw = str(value if value is not None else '').strip()
    if not raw:
        return False
    if raw.lower() in {'#', 'n/a', 'na', 'none', 'null', 'nan'}:
        return False
    return raw.lower().startswith('http://') or raw.lower().startswith('https://')


def render_link_button(url_value, label, button_class='link-button', title='Abrir enlace'):
    safe_label = escape_html(label)
    raw_url = str(url_value if url_value is not None else '').strip()
    if is_valid_external_url(raw_url):
        safe_url = escape_html(raw_url)
        safe_title = escape_html(title)
        return f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" class="{button_class}" title="{safe_title}">{safe_label}</a>'
    return f'<span class="{button_class} link-button-disabled" title="URL no disponible">{safe_label}</span>'

def generate_html(data, json_filename):
    """Genera el HTML con los datos del JSON"""
    
    # Extraer fecha del nombre del archivo JSON si es posible
    try:
        date_str = json_filename.split('_')[2] + '_' + json_filename.split('_')[3].replace('.json', '')
        date_formatted = datetime.strptime(date_str, '%Y%m%d_%H%M%S').strftime('%d/%m/%Y %H:%M:%S')
    except:
        date_formatted = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    
    projects = data.get('projects', [])
    total_projects = len(projects)
    projects_with_ice = sum(1 for p in projects if p.get('tiene_ice') == 'Sí')
    total_observations = sum(len(p.get('observations', [])) for p in projects)
    
    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Análisis de Observaciones SEIA - {date_formatted}</title>
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}
        
        body {{
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            padding: 20px;
            line-height: 1.6;
        }}
        
        .container {{
            max-width: 1400px;
            margin: 0 auto;
            background: white;
            border-radius: 15px;
            box-shadow: 0 20px 60px rgba(0,0,0,0.3);
            overflow: hidden;
        }}
        
        .header {{
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 40px;
            text-align: center;
        }}
        
        .header h1 {{
            font-size: 2.5em;
            margin-bottom: 10px;
            text-shadow: 2px 2px 4px rgba(0,0,0,0.2);
        }}
        
        .header p {{
            font-size: 1.1em;
            opacity: 0.9;
        }}
        
        .stats {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 20px;
            padding: 30px 40px;
            background: #f8f9fa;
            border-bottom: 3px solid #667eea;
        }}
        
        .stat-card {{
            background: white;
            padding: 20px;
            border-radius: 10px;
            text-align: center;
            box-shadow: 0 4px 6px rgba(0,0,0,0.1);
            transition: transform 0.3s;
        }}
        
        .stat-card:hover {{
            transform: translateY(-5px);
            box-shadow: 0 6px 12px rgba(0,0,0,0.15);
        }}
        
        .stat-number {{
            font-size: 2.5em;
            font-weight: bold;
            color: #667eea;
            margin-bottom: 5px;
        }}
        
        .stat-label {{
            color: #666;
            font-size: 0.9em;
            text-transform: uppercase;
            letter-spacing: 1px;
        }}
        
        .filters {{
            padding: 30px 40px;
            background: #f8f9fa;
            border-bottom: 2px solid #e0e0e0;
        }}
        
        .filters h3 {{
            margin-bottom: 15px;
            color: #333;
        }}
        
        .results-count {{
            display: inline-block;
            margin-left: 15px;
            padding: 8px 16px;
            background: #667eea;
            color: white;
            border-radius: 20px;
            font-size: 0.9em;
            font-weight: 600;
        }}
        
        .filter-group {{
            display: flex;
            gap: 15px;
            flex-wrap: wrap;
            align-items: center;
        }}
        
        .filter-group input,
        .filter-group select {{
            padding: 10px 15px;
            border: 2px solid #ddd;
            border-radius: 5px;
            font-size: 14px;
            transition: border-color 0.3s;
        }}
        
        .filter-group input:focus,
        .filter-group select:focus {{
            outline: none;
            border-color: #667eea;
        }}
        
        .filter-group input[type="text"] {{
            flex: 1;
            min-width: 250px;
        }}
        
        .content {{
            padding: 40px;
        }}
        
        .project-card {{
            background: #fff;
            border: 2px solid #e0e0e0;
            border-radius: 10px;
            margin-bottom: 30px;
            overflow: hidden;
            transition: all 0.3s;
        }}
        
        .project-card:hover {{
            box-shadow: 0 8px 16px rgba(0,0,0,0.1);
            border-color: #667eea;
        }}
        
        .project-header {{
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 25px;
            cursor: pointer;
            transition: all 0.3s;
        }}
        
        .project-header:hover {{
            background: linear-gradient(135deg, #764ba2 0%, #667eea 100%);
        }}
        
        .project-header h2 {{
            font-size: 1.5em;
            margin-bottom: 10px;
        }}
        
        .project-meta {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 15px;
            font-size: 0.9em;
            opacity: 0.95;
        }}
        
        .project-meta div {{
            display: flex;
            align-items: center;
            gap: 5px;
        }}
        
        .project-meta strong {{
            font-weight: 600;
        }}
        
        .badge {{
            display: inline-block;
            padding: 4px 12px;
            border-radius: 20px;
            font-size: 0.85em;
            font-weight: 600;
            text-transform: uppercase;
        }}
        
        .badge-ice-si {{
            background: #4caf50;
            color: white;
        }}
        
        .badge-ice-no {{
            background: #f44336;
            color: white;
        }}
        
        .badge-estado {{
            background: #2196f3;
            color: white;
        }}
        
        .project-body {{
            padding: 25px;
            display: none;
            background: #fafafa;
        }}
        
        .project-body.active {{
            display: block;
        }}
        
        .observation {{
            background: white;
            border-left: 4px solid #667eea;
            padding: 20px;
            margin-bottom: 20px;
            border-radius: 5px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.05);
        }}
        
        .observation-header {{
            margin-bottom: 15px;
            padding-bottom: 15px;
            border-bottom: 2px solid #f0f0f0;
        }}
        
        .observation-header h4 {{
            color: #667eea;
            margin-bottom: 8px;
            font-size: 1.1em;
        }}
        
        .observation-info {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
            gap: 10px;
            font-size: 0.9em;
            color: #666;
        }}
        
        .observation-content {{
            margin-bottom: 15px;
        }}
        
        .observation-content h5 {{
            color: #333;
            margin-bottom: 10px;
            font-size: 1em;
        }}
        
        .observation-content p {{
            color: #555;
            text-align: justify;
            line-height: 1.8;
        }}
        
        .observation-answer {{
            background: #f0f7ff;
            border-left: 4px solid #2196f3;
            padding: 15px;
            border-radius: 5px;
        }}
        
        .observation-answer h5 {{
            color: #2196f3;
            margin-bottom: 10px;
            font-size: 1em;
        }}
        
        .observation-answer p {{
            color: #555;
            text-align: justify;
            line-height: 1.8;
        }}
        
        .observation-answer-expediente {{
            background: #f0fff4;
            border-left: 4px solid #4caf50;
            padding: 15px;
            border-radius: 5px;
            margin-top: 10px;
        }}
        
        .observation-answer-expediente h5 {{
            color: #2e7d32;
            margin-bottom: 10px;
            font-size: 1em;
        }}
        
        .observation-answer-expediente h5 a {{
            color: #2e7d32;
            font-weight: normal;
            font-size: 0.9em;
            margin-left: 8px;
        }}
        
        .observation-answer-expediente p {{
            color: #555;
            text-align: justify;
            line-height: 1.8;
        }}
        
        .no-observations {{
            text-align: center;
            padding: 30px;
            color: #999;
            font-style: italic;
        }}
        
        .link-button {{
            display: inline-block;
            padding: 8px 16px;
            background: #667eea;
            color: white;
            text-decoration: none;
            border-radius: 5px;
            font-size: 0.9em;
            transition: background 0.3s;
            margin-top: 10px;
        }}
        
        .link-button:hover {{
            background: #764ba2;
        }}

        .link-button-disabled,
        .link-button-disabled:hover {{
            background: #9e9e9e;
            cursor: not-allowed;
            pointer-events: none;
            opacity: 0.75;
        }}
        
        .error-message {{
            background: #ffebee;
            border-left: 4px solid #f44336;
            padding: 15px;
            color: #c62828;
            border-radius: 5px;
        }}
        
        .toggle-icon {{
            float: right;
            font-size: 1.5em;
            transition: transform 0.3s;
        }}
        
        .toggle-icon.active {{
            transform: rotate(180deg);
        }}
        
        @media (max-width: 768px) {{
            .header h1 {{
                font-size: 1.8em;
            }}
            
            .stats {{
                grid-template-columns: 1fr;
                padding: 20px;
            }}
            
            .content {{
                padding: 20px;
            }}
            
            .project-meta {{
                grid-template-columns: 1fr;
            }}
        }}
        
        .no-results {{
            text-align: center;
            padding: 60px 20px;
            color: #999;
        }}
        
        .no-results h3 {{
            font-size: 1.5em;
            margin-bottom: 10px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>Análisis de Observaciones SEIA</h1>
            <p>Análisis realizado el {date_formatted}</p>
        </div>
        
        <div class="stats">
            <div class="stat-card">
                <div class="stat-number">{total_projects}</div>
                <div class="stat-label">Proyectos Totales</div>
            </div>
            <div class="stat-card">
                <div class="stat-number">{projects_with_ice}</div>
                <div class="stat-label">Proyectos con ICE</div>
            </div>
            <div class="stat-card">
                <div class="stat-number">{total_observations}</div>
                <div class="stat-label">Observaciones Analizadas</div>
            </div>
        </div>
        
        <div class="filters">
            <h3>🔍 Filtros de Búsqueda <span class="results-count" id="resultsCount">Mostrando {total_projects} proyectos</span></h3>
            <div class="filter-group">
                <input type="text" id="searchInput" placeholder="Buscar por nombre, ID, región, comuna, titular...">
                <select id="iceFilter">
                    <option value="">Todos los proyectos</option>
                    <option value="si">Con ICE</option>
                    <option value="no">Sin ICE</option>
                </select>
                <select id="estadoFilter">
                    <option value="">Todos los estados</option>
                    <option value="Aprobado">Aprobado</option>
                    <option value="Desistido">Desistido</option>
                    <option value="No calificado">No calificado</option>
                </select>
                <select id="obsFilter">
                    <option value="">Todos</option>
                    <option value="con">Con observaciones</option>
                    <option value="sin">Sin observaciones</option>
                </select>
            </div>
        </div>
        
        <div class="content" id="projectsContainer">
"""
    
    # Generar tarjetas de proyectos
    for project in projects:
        project_id_raw = project.get('id', 'N/A')
        project_id = escape_html(project_id_raw)
        project_dom_id = safe_dom_id(project_id_raw)
        nombre = escape_html(project.get('nombre', 'Sin nombre'))
        url_raw = project.get('url', '#')
        region = escape_html(project.get('region', 'N/A'))
        comuna = escape_html(project.get('comuna', 'N/A'))
        tipo_proyecto = escape_html(project.get('tipo_proyecto', 'N/A'))
        fecha_presentacion = escape_html(project.get('fecha_presentacion_fecha_ingreso') or project.get('Fecha Presentación Fecha de Ingreso', 'N/A'))
        titular = escape_html(project.get('titular', 'N/A'))
        estado_raw = project.get('estado', 'N/A')
        estado = escape_html(estado_raw)
        tiene_ice_raw = project.get('tiene_ice', 'No')
        tiene_ice = escape_html(tiene_ice_raw)
        url_ice_raw = project.get('url_ice', '')
        observations = project.get('observations', [])
        
        ice_badge = f'<span class="badge badge-ice-si">ICE: {tiene_ice}</span>' if str(tiene_ice_raw).strip() == 'Sí' else f'<span class="badge badge-ice-no">ICE: {tiene_ice}</span>'
        
        # Normalizar valor de ICE sin tilde para el filtro
        ice_data_value = 'si' if str(tiene_ice_raw).strip() == 'Sí' else 'no'
        has_obs_value = 'si' if observations else 'no'
        
        html += f"""
            <div class="project-card" data-ice="{ice_data_value}" data-estado="{estado}" data-has-obs="{has_obs_value}">
                <div class="project-header" onclick="toggleProject('{project_dom_id}')">
                    <h2>
                        {nombre}
                        <span class="toggle-icon" id="icon-{project_dom_id}">▼</span>
                    </h2>
                    <div class="project-meta">
                        <div><strong>ID:</strong> {project_id}</div>
                        <div><strong>Región:</strong> {region}</div>
                        <div><strong>Comuna:</strong> {comuna}</div>
                        <div><strong>Tipo:</strong> {tipo_proyecto}</div>
                        <div><strong>Fecha Presentación/Ingreso:</strong> {fecha_presentacion}</div>
                        <div><strong>Titular:</strong> {titular}</div>
                        <div>{ice_badge} <span class="badge badge-estado">{estado}</span></div>
                    </div>
                </div>
                <div class="project-body" id="project-{project_dom_id}">
                    <div style="margin-bottom: 20px;">
                        {render_link_button(url_raw, '🔗 Ver expediente SEIA')}
"""
        
        html += f'                        {render_link_button(url_ice_raw, "📄 Ver documento ICE")}\n'
        
        html += '                    </div>\n'
        
        if observations:
            html += f'                    <h3 style="color: #667eea; margin-bottom: 20px;">📝 Observaciones ({len(observations)})</h3>\n'
            
            for i, obs in enumerate(observations, 1):
                sender = escape_html(obs.get('sender', 'Remitente desconocido'))
                addressee_raw = obs.get('addressee', 'N/A')
                addressee = escape_html(addressee_raw)
                date = escape_html(obs.get('date', 'N/A'))
                url_doc_raw = obs.get('URL_doc', '')
                content_raw = str(obs.get('content', 'No disponible'))
                content = escape_html_multiline(content_raw)
                answer_ice_raw = str(obs.get('answer_ice', obs.get('answer', '')))
                answer_ice = escape_html_multiline(answer_ice_raw)
                answer_ice_source = obs.get('answer_ice_source', '')
                answer_expediente_raw = str(obs.get('answer_expediente', ''))
                answer_expediente = escape_html_multiline(answer_expediente_raw)
                answer_expediente_source = escape_html(obs.get('answer_expediente_source', ''))
                
                # Detectar errores
                is_error = 'Error' in content_raw or 'Error' in answer_ice_raw or 'failed' in content_raw.lower() or 'failed' in answer_ice_raw.lower()
                
                html += f"""
                    <div class="observation">
                        <div class="observation-header">
                            <h4>Observación #{i}</h4>
                            <div class="observation-info">
                                <div><strong>Remitente:</strong> {sender}</div>
"""
                
                if addressee_raw and str(addressee_raw) != 'N/A':
                    html += f'                                <div><strong>Destinatario:</strong> {addressee}</div>\n'
                
                html += f"""                                <div><strong>Fecha:</strong> {date}</div>
                            </div>
                            {render_link_button(url_doc_raw, '📥 Ver documento')}
                        </div>
                        
                        <div class="observation-content">
                            <h5>📄 Contenido de la Observación:</h5>
"""
                
                if is_error:
                    html += f'                            <div class="error-message">{content}</div>\n'
                else:
                    html += f'                            <p>{content}</p>\n'
                
                html += """                        </div>
                        
                        <div class="observation-answer">
                            <h5>💬 Respuesta ICE:</h5>
"""
                
                if is_error:
                    html += f'                            <div class="error-message">{answer_ice if answer_ice else "No se encontr&oacute; respuesta en el ICE"}</div>\n'
                else:
                    html += f'                            <p>{answer_ice if answer_ice else "No se encontr&oacute; respuesta en el ICE"}</p>\n'
                
                html += """                        </div>
"""
                
                # Expediente answer block
                if is_valid_external_url(answer_expediente_source):
                    exp_link = f' <a href="{answer_expediente_source}" target="_blank" rel="noopener noreferrer">🔗 Ver documento</a>'
                else:
                    exp_link = ''
                html += f'                        <div class="observation-answer-expediente">\n'
                html += f'                            <h5>📁 Respuesta Documento Expediente{exp_link}:</h5>\n'
                exp_text = answer_expediente if answer_expediente else 'No se encontr&oacute; respuesta en documentos de expediente'
                html += f'                            <p>{exp_text}</p>\n'
                html += """                        </div>
                    </div>
"""
        else:
            html += '                    <div class="no-observations">Este proyecto no tiene observaciones analizadas.</div>\n'
        
        html += """                </div>
            </div>
"""
    
    # Cerrar HTML y agregar JavaScript
    html += """        </div>
    </div>
    
    <script>
        function toggleProject(projectId) {
            const body = document.getElementById('project-' + projectId);
            const icon = document.getElementById('icon-' + projectId);
            
            body.classList.toggle('active');
            icon.classList.toggle('active');
        }
        
        // Sistema de filtrado
        const searchInput = document.getElementById('searchInput');
        const iceFilter = document.getElementById('iceFilter');
        const estadoFilter = document.getElementById('estadoFilter');
        const obsFilter = document.getElementById('obsFilter');
        const projectCards = document.querySelectorAll('.project-card');
        
        function filterProjects() {
            const searchTerm = searchInput.value.toLowerCase();
            const iceValue = iceFilter.value;
            const estadoValue = estadoFilter.value;
            const obsValue = obsFilter.value;
            
            let visibleCount = 0;
            
            projectCards.forEach(card => {
                const text = card.textContent.toLowerCase();
                const ice = card.getAttribute('data-ice');
                const estado = card.getAttribute('data-estado');
                const hasObs = card.getAttribute('data-has-obs');
                
                const matchesSearch = searchTerm === '' || text.includes(searchTerm);
                const matchesIce = iceValue === '' || ice === iceValue;
                const matchesEstado = estadoValue === '' || estado === estadoValue;
                const matchesObs = obsValue === '' || 
                    (obsValue === 'con' && hasObs === 'si') ||
                    (obsValue === 'sin' && hasObs === 'no');
                
                if (matchesSearch && matchesIce && matchesEstado && matchesObs) {
                    card.style.display = 'block';
                    visibleCount++;
                } else {
                    card.style.display = 'none';
                }
            });
            
            // Actualizar contador de resultados
            const resultsCount = document.getElementById('resultsCount');
            resultsCount.textContent = `Mostrando ${visibleCount} proyecto${visibleCount !== 1 ? 's' : ''}`;
            resultsCount.style.background = visibleCount === 0 ? '#f44336' : '#667eea';
            
            // Mostrar mensaje si no hay resultados
            const container = document.getElementById('projectsContainer');
            let noResultsDiv = document.getElementById('noResults');
            
            if (visibleCount === 0) {
                if (!noResultsDiv) {
                    noResultsDiv = document.createElement('div');
                    noResultsDiv.id = 'noResults';
                    noResultsDiv.className = 'no-results';
                    noResultsDiv.innerHTML = '<h3>No se encontraron proyectos</h3><p>Intenta ajustar los filtros de búsqueda</p>';
                    container.appendChild(noResultsDiv);
                }
            } else {
                if (noResultsDiv) {
                    noResultsDiv.remove();
                }
            }
        }
        
        searchInput.addEventListener('input', filterProjects);
        iceFilter.addEventListener('change', filterProjects);
        estadoFilter.addEventListener('change', filterProjects);
        obsFilter.addEventListener('change', filterProjects);
        
        // Expandir todos los proyectos con observaciones al cargar (opcional)
        // document.addEventListener('DOMContentLoaded', function() {
        //     projectCards.forEach(card => {
        //         if (card.getAttribute('data-has-obs') === 'si') {
        //             const projectId = card.querySelector('.project-header').getAttribute('onclick').match(/'(.+?)'/)[1];
        //             toggleProject(projectId);
        //         }
        //     });
        // });
    </script>
</body>
</html>"""
    
    return html

def main():
    # Configurar ruta del archivo JSON
    json_path = r'C:/Users/PC Delf/Desktop/seia/SEIA-SCRAPPER/analisis_observaciones_20260407_142424.json'
    
    if not os.path.exists(json_path):
        print(f"Error: No se encontró el archivo {json_path}")
        return
    
    print("Cargando archivo JSON...")
    data = load_json(json_path)
    
    print("Generando HTML...")
    json_filename = os.path.basename(json_path)
    html_content = generate_html(data, json_filename)
    
    # Guardar HTML
    output_path = json_path.replace('.json', '.html')
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(html_content)
    
    print(f"✓ HTML generado exitosamente: {output_path}")
    print(f"✓ Total de proyectos: {len(data.get('projects', []))}")
    print(f"✓ Total de observaciones: {sum(len(p.get('observations', [])) for p in data.get('projects', []))}")

if __name__ == '__main__':
    main()
