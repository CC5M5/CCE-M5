#!/usr/bin/env python3
"""
Editor local de diapositivas CCE-M5.

Uso:
  python3 scripts/editor_diapositivas_server.py

Abre http://localhost:4323 en el navegador.

Funcionalidades:
- Listado de diapositivas del catálogo por tipo.
- Editor de diapositiva con previsualización 4:3 a la derecha.
- Botón "Dividir aquí" inserta la marca --- DIAPOSITIVA ---.
- Selector de imagen e ilustración.
- Selector de color litúrgico.
- Duplicar diapositiva.
- Al guardar: actualiza SQLite y hace git commit automático.
"""
# ruff: noqa: E402

from __future__ import annotations

import contextlib
import html as html_module
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from flask import Flask, abort, redirect, request

from src import db_manager
from src.canciones_manager import (
    MOMENTOS_LITURGICOS,
    CancionCreateUpdate,
    crear_cancion,
)
from src.config import settings
from src.constants import SLIDE_WIDTH_INCHES, TAMANO_LETRA_DEFECTO
from src.generators.composicion_catalogo import (
    _canciones_asignadas,
    _get_presentacion_por_fecha,
    _get_slide_variantes,
    _slide_para_momento,
    guardar_composicion,
    proponer_composicion,
)
from src.generators.presentacion.posiciones import parse_posicion, posiciones_por_defecto
from src.rebuild_web import rebuild_web
from src.web_admin.editores import (
    get_connection,
    get_momentos_cancion,
    git_commit,
    set_momentos_cancion,
)

PROJECT_DIR = settings.project_dir
DB_PATH = settings.db_path
ILUSTRACIONES_DIR = settings.data_dir / "ilustraciones"
CATALOGO_PATH = ILUSTRACIONES_DIR / "catalogo.json"
LEMA_PATH = settings.data_dir / "lemas" / "somos_uno.jpg"

app_editor_diapositivas = Flask(__name__)

# S2: la vista previa mide 440 px de ancho para una diapositiva de 13,333 in
# (1 pt = 1/72 in), así px = pt * 440 / 13.333 / 72.
PREVIEW_W_PX = 440
PREVIEW_PT_A_PX = PREVIEW_W_PX / SLIDE_WIDTH_INCHES / 72

ETIQUETAS_PARTES = {
    "titulo": "Título",
    "subtitulo": "Subtítulo",
    "cita": "Cita",
    "cuerpo": "Cuerpo (contenido)",
}


def _root() -> str:
    """Prefijo del editor bajo FastAPI (request.script_root)."""
    try:
        return request.script_root or ""
    except RuntimeError:
        # Fuera de contexto de petición (p. ej. tests): sin prefijo.
        return ""


COLORES_LITURGICOS = {
    "verde": {"from": "#e8f5e9", "to": "#c8e6c9", "acento": "#2e7d32"},
    "blanco": {"from": "#fffdf5", "to": "#f5f5f5", "acento": "#5d4037"},
    "rojo": {"from": "#ffebee", "to": "#ffcdd2", "acento": "#c62828"},
    "morado": {"from": "#f3e5f5", "to": "#e1bee7", "acento": "#6a1b9a"},
    "rosa": {"from": "#fce4ec", "to": "#f8bbd0", "acento": "#ad1457"},
    "negro": {"from": "#eeeeee", "to": "#bdbdbd", "acento": "#212121"},
}


def _git_commit(mensaje: str) -> str:
    """Delega en helper compartido de commit automático."""
    return git_commit(f"chore(slides): {mensaje}")


def _listar_ilustraciones() -> list[str]:
    """Devuelve la lista plana de rutas de ilustraciones del catálogo."""
    if not CATALOGO_PATH.exists():
        return []
    with open(CATALOGO_PATH, encoding="utf-8") as f:
        data = json.load(f)
    imagenes = data.get("imagenes", {})
    resultado: list[str] = []
    for _tipo, rutas in imagenes.items():
        if isinstance(rutas, list):
            resultado.extend(rutas)
    return resultado


def _tipos() -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, nombre, descripcion, orden FROM slides_tipos ORDER BY orden")
    tipos = [
        {"id": r["id"], "nombre": r["nombre"], "descripcion": r["descripcion"], "orden": r["orden"]}
        for r in cursor.fetchall()
    ]
    conn.close()
    return tipos


def _get_slides(tipo: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    if tipo:
        cursor.execute(
            "SELECT id, tipo, subtipo, titulo, es_default, activo FROM slides WHERE tipo = ? ORDER BY subtipo, titulo",
            (tipo,),
        )
    else:
        cursor.execute(
            "SELECT id, tipo, subtipo, titulo, es_default, activo FROM slides ORDER BY tipo, subtipo, titulo"
        )
    slides = [
        {
            "id": r["id"],
            "tipo": r["tipo"],
            "subtipo": r["subtipo"],
            "titulo": r["titulo"],
            "es_default": r["es_default"],
            "activo": r["activo"],
        }
        for r in cursor.fetchall()
    ]
    conn.close()
    return slides


def _get_slide(id: int) -> dict[str, Any] | None:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM slides WHERE id = ?", (id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(row)


def _get_presentaciones() -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT p.fecha_domingo, l.celebracion, l.color_liturgico, p.estado,
               COUNT(ps.id) as num_slides
        FROM presentaciones p
        LEFT JOIN lecturas l ON l.id = p.lectura_id
        LEFT JOIN presentacion_slides ps ON ps.presentacion_id = p.id AND ps.activo = 1
        GROUP BY p.id
        ORDER BY p.fecha_domingo DESC
    """)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows


def _apply_bold_html(text: str) -> str:
    """Convierte **texto** en <strong>texto</strong>, permitiendo espacios opcionales."""
    return re.sub(r"\*\*\s*(.+?)\s*\*\*", r"<strong>\1</strong>", text)


def _render_preview(slide: dict[str, Any]) -> str:
    """Genera HTML que simula la diapositiva real 4:3, dividiendo si hay --- DIAPOSITIVA ---."""
    color = slide.get("color_liturgico") or "verde"
    color_info = COLORES_LITURGICOS.get(color, COLORES_LITURGICOS["verde"])
    # S2: variables de fuente escaladas de los ajustes globales (pt -> px).
    ajustes = db_manager.get_ajustes_tamano_letra(DB_PATH)
    fuente_vars = ";".join(
        f"--fuente-{parte}:{ajustes[parte] * PREVIEW_PT_A_PX:.4f}px"
        for parte in TAMANO_LETRA_DEFECTO
    )
    tipo = slide.get("tipo", "")
    titulo = html_module.escape(slide.get("titulo") or "")
    subtitulo = html_module.escape(slide.get("subtitulo") or "")
    cita = html_module.escape(slide.get("cita") or "")
    imagen = slide.get("imagen") or ""

    if imagen and not imagen.startswith(("http://", "https://", "/")):
        imagen_url = f"/__ilustraciones/{imagen.replace('assets/', '')}"
    else:
        imagen_url = imagen or ""

    lema_url = f"{_root()}/__lema/lema_somos_uno.jpg" if LEMA_PATH.exists() else ""

    clase = tipo
    if tipo in (
        "entrada",
        "gloria",
        "aleluya",
        "ofertorio",
        "santo",
        "padre_nuestro",
        "paz",
        "comunion",
        "maria",
        "despedida",
    ):
        clase += " cancion"

    # Dividir contenido por marca --- DIAPOSITIVA ---
    contenido_raw = slide.get("contenido") or ""
    partes = re.split(r"(?m)^\s*---\s*DIAPOSITIVA\s*---\s*$", contenido_raw)
    partes = [p.strip() for p in partes if p.strip()]
    if not partes:
        partes = [""]

    # S5/S6: posiciones guardadas de la imagen y del cuadro de texto expuestas
    # al DOM del preview (contrato de la fase 2); NULL = diseño por defecto.
    pos_attrs = ""
    for clave in ("imagen_pos", "texto_pos"):
        pos = parse_posicion(slide.get(clave))
        if pos is not None:
            pos_attrs += f" data-{clave.replace('_', '-')}='{json.dumps(pos)}'"
    # Fase 2b: posición de texto por defecto (por tipo) para el preview.
    _, texto_defecto = posiciones_por_defecto(slide)
    pos_attrs += f" data-texto-default='{json.dumps(texto_defecto)}'"

    def _render_slide_mini(contenido_parte: str, idx: int, total: int) -> str:
        contenido = html_module.escape(contenido_parte)
        contenido = _apply_bold_html(contenido)
        contenido = contenido.replace("\n", "<br>")

        inner = ""
        if slide.get("momento"):
            inner += f"<h3>{html_module.escape(slide['momento'])}{f' ({idx}/{total})' if total > 1 else ''}</h3>\n"
        if titulo:
            inner += f"<h1>{titulo}{f' ({idx}/{total})' if total > 1 else ''}</h1>\n"
        if subtitulo:
            inner += f"<h2>{subtitulo}</h2>\n"
        if cita:
            inner += f'<div class="cita">{cita}</div>\n'
        if contenido:
            inner += f'<div class="contenido">{contenido}</div>\n'

        return f"""
        <div class="preview-frame {clase}"{pos_attrs} style="--liturgia-from:{color_info["from"]};--liturgia-to:{color_info["to"]};--liturgia-acento:{color_info["acento"]};{fuente_vars}">
          <div class="slide-wrapper">
            {f'<div class="cuadro-imagen"><img class="ilustracion" src="{imagen_url}" alt="ilustración"></div>' if imagen_url else ""}
            <div class="tarjeta">
              {inner}
            </div>
            {f'<img class="logo-lema" src="{lema_url}" alt="Somos uno">' if lema_url else ""}
          </div>
        </div>
        """

    slides_html = "\n".join(
        _render_slide_mini(parte, i + 1, len(partes)) for i, parte in enumerate(partes)
    )
    return (
        f'<div style="display:flex;flex-direction:column;gap:12px;align-items:center;">{slides_html}</div>'
        if len(partes) > 1
        else slides_html
    )


def _render_base(
    title: str,
    sidebar: str = "",
    content: str = "",
    mensaje: str = "",
    mensaje_clase: str = "",
) -> str:
    msg_html = (
        f'<div class="msg {mensaje_clase}">{html_module.escape(mensaje)}</div>' if mensaje else ""
    )
    vars_fuente = " ".join(
        f"--fuente-{parte}:{TAMANO_LETRA_DEFECTO[parte] * PREVIEW_PT_A_PX:.4f}px"
        for parte in TAMANO_LETRA_DEFECTO
    )
    _listar_ilustraciones()
    # Compatibilidad con montaje bajo FastAPI en path prefix.
    try:
        from flask import request

        script_root = request.script_root or ""
    except Exception:
        script_root = ""
    base_href = f'<base href="{html_module.escape(script_root)}/">' if script_root else ""
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  {base_href}
  <title>{html_module.escape(title)} - Editor Diapositivas CCE-M5</title>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Merriweather:ital,wght@0,300;0,400;0,700;1,300;1,400&family=Montserrat:wght@400;500;600;700;800&display=swap');
    :root {{ --accent: #1e5631; --accent-claro: #2d7a4a; --bg: #f5f5f5; --card: #fff; --border: #e2e8f0; --text: #1f2937; --muted: #64748b; {vars_fuente} }}
    body {{ font-family: 'Merriweather', Georgia, serif; background: var(--bg); color: var(--text); margin: 0; padding: 20px; }}
    header, h1, h2, h3, h4, button, a, label, input, select {{ font-family: 'Montserrat', 'Segoe UI', sans-serif; }}
    header {{ max-width: 1600px; margin: 0 auto 20px; }}
    h1 {{ color: var(--accent); margin: 0 0 10px; font-weight: 700; }}
    .container {{ max-width: 1600px; margin: 0 auto; display: grid; grid-template-columns: 280px 1fr; gap: 20px; }}
    aside {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 15px; box-shadow: 0 1px 3px rgba(0,0,0,0.06); max-height: 85vh; overflow: auto; }}
    aside details {{ margin-bottom: 10px; }}
    aside summary {{ cursor: pointer; font-weight: 600; color: #334155; padding: 6px; border-radius: 6px; }}
    aside summary:hover {{ background: #f0f0f0; }}
    aside a {{ display: block; padding: 5px 8px; color: #334155; text-decoration: none; border-radius: 6px; font-size: 13px; }}
    aside a:hover {{ background: #f0f0f0; }}
    aside a.active {{ background: var(--accent); color: #fff; }}
    main {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.06); }}
    label {{ display: block; margin: 12px 0 4px; font-weight: 600; font-size: 14px; color: #334155; }}
    input[type="text"], textarea, select {{ width: 100%; padding: 10px; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 15px; box-sizing: border-box; }}
    textarea {{ min-height: 320px; line-height: 1.35; }}
    .two-col {{ display: grid; grid-template-columns: 1fr 480px; gap: 20px; }}
    .preview {{ background: #111; border-radius: 12px; padding: 15px; display: flex; align-items: center; justify-content: center; min-height: 420px; }}
    .preview-frame {{ width: 440px; height: 330px; background: linear-gradient(135deg, var(--liturgia-from) 0%, var(--liturgia-to) 100%); border-radius: 12px; overflow: hidden; position: relative; box-shadow: 0 12px 40px rgba(0,0,0,0.25); }}
    .preview-frame .slide-wrapper {{ width: 100%; height: 100%; display: flex; flex-direction: column; justify-content: center; align-items: flex-start; position: relative; padding: 18px; box-sizing: border-box; }}
    .preview-frame.portada .slide-wrapper {{ justify-content: center; align-items: center; text-align: center; background: linear-gradient(135deg, var(--liturgia-acento) 0%, #6D28D9 100%); }}
    .preview-frame.portada .tarjeta {{ text-align: center; }}
    .preview-frame.portada h1 {{ text-align: center; color: var(--liturgia-acento); }}
    .preview-frame h1 {{ font-size: var(--fuente-titulo); color: var(--liturgia-acento); text-transform: uppercase; margin: 0 0 6px; }}
    .preview-frame h2 {{ font-size: var(--fuente-subtitulo); color: #555; margin: 0 0 6px; font-weight: 400; }}
    .preview-frame h3 {{ font-size: 10px; text-transform: uppercase; letter-spacing: 0.08em; color: #777; margin: 0 0 4px; }}
    .preview-frame .cita {{ font-size: var(--fuente-cita); font-weight: 700; background: linear-gradient(90deg, var(--liturgia-acento), #A16207); color: white; padding: 2px 6px; border-radius: 4px; display: inline-block; margin-bottom: 6px; }}
    .preview-frame .contenido {{ font-size: var(--fuente-cuerpo); line-height: 1.25; color: #2c3e50; white-space: pre-wrap; }}
    .preview-frame .contenido br {{ display: block; content: ""; margin-bottom: 0.05em; }}
    .preview-frame.cancion .contenido {{ line-height: 1.22; }}
    .preview-frame.cancion .contenido br {{ margin-bottom: 0; }}
    .preview-frame .tarjeta {{ background: rgba(255,255,255,0.94); border-radius: 12px; padding: 14px 18px; box-shadow: 0 8px 24px rgba(30,86,49,0.12); max-height: 86%; overflow: auto; z-index: 5; }}
    .preview-frame .cuadro-imagen {{ position: absolute; bottom: 50px; right: 18px; width: 110px; height: 110px; z-index: 6; touch-action: none; }}
    .preview-frame .cuadro-imagen .ilustracion {{ width: 100%; height: 100%; display: block; opacity: 0.98; border-radius: 8px; object-fit: contain; }}
    .preview-frame .posicionable {{ position: absolute; margin: 0; cursor: move; touch-action: none; box-sizing: border-box; }}
    .preview-frame .posicionable .manija-resize {{ position: absolute; right: -6px; bottom: -6px; width: 14px; height: 14px; background: var(--accent); border: 2px solid #fff; border-radius: 50%; cursor: nwse-resize; z-index: 20; }}
    .preview-frame .posicionable .restablecer {{ position: absolute; top: 2px; right: 2px; width: 22px; height: 22px; margin: 0; padding: 0; border-radius: 50%; background: rgba(255,255,255,0.85); color: #333; font-size: 13px; line-height: 19px; text-align: center; cursor: pointer; opacity: 0.55; z-index: 20; }}
    .preview-frame .posicionable .restablecer:hover {{ opacity: 1; }}
    .preview-frame .logo-lema {{ position: absolute; bottom: 10px; right: 14px; height: 22px; width: auto; z-index: 10; }}
    .preview-frame:has(.ilustracion) .tarjeta {{ margin-right: 110px; }}
    button {{ background: var(--accent); color: #fff; border: none; padding: 12px 22px; border-radius: 8px; font-size: 15px; cursor: pointer; margin-top: 12px; margin-right: 8px; }}
    button:hover {{ background: var(--accent-claro); }}
    button.secondary {{ background: #64748b; }}
    .msg {{ padding: 12px; border-radius: 8px; margin-bottom: 15px; }}
    .msg.ok {{ background: #d1fae5; color: #065f46; }}
    .msg.err {{ background: #fee2e2; color: #991b1b; }}
    .miniaturas {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(120px, 1fr)); gap: 10px; max-height: 360px; overflow: auto; padding: 10px; border: 1px solid #e2e8f0; border-radius: 8px; }}
    .miniaturas label {{ display: flex; flex-direction: column; align-items: center; cursor: pointer; margin: 0; padding: 6px; border-radius: 8px; position: relative; }}
    .miniaturas label:hover {{ background: #e8f5e9; }}
    .miniaturas img {{ width: 100px; height: 100px; object-fit: contain; border-radius: 8px; border: 2px solid transparent; background: #f5f5f5; }}
    .miniaturas input {{ display: none; }}
    .miniaturas input:checked + img {{ border-color: var(--accent); background: #e8f5e9; }}
    .miniaturas small {{ font-size: 10px; color: #64748b; text-align: center; max-width: 110px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
    .miniaturas label:hover small {{ white-space: normal; overflow: visible; position: absolute; bottom: 2px; left: 2px; right: 2px; background: rgba(255,255,255,0.95); padding: 3px; border-radius: 4px; z-index: 10; box-shadow: 0 2px 6px rgba(0,0,0,0.1); }}
    .filtros-imagenes {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }}
    .filtros-imagenes button {{ margin: 0; padding: 6px 12px; font-size: 13px; background: #e2e8f0; color: #334155; }}
    .filtros-imagenes button.active {{ background: var(--accent); color: #fff; }}
    .buscador-imagenes {{ width: 100%; padding: 8px; border: 1px solid #cbd5e1; border-radius: 8px; margin-bottom: 10px; font-size: 14px; }}
    .toolbar {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }}
    @media (max-width: 1100px) {{
      .container {{ grid-template-columns: 1fr; }}
      .two-col {{ grid-template-columns: 1fr; }}
      .preview-frame {{ width: 100%; height: auto; aspect-ratio: 4/3; }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>🖼️ Editor de Diapositivas CCE-M5</h1>
    <p>Edición local del catálogo de diapositivas y presentaciones semanales.</p>
    <nav style="margin-top:10px;display:flex;gap:12px;flex-wrap:wrap;">
      <a href="{_root()}/" style="text-decoration:none;background:var(--accent);color:#fff;padding:8px 14px;border-radius:8px;font-size:14px;">📑 Catálogo de diapositivas</a>
      <a href="{_root()}/presentaciones/" style="text-decoration:none;background:#475569;color:#fff;padding:8px 14px;border-radius:8px;font-size:14px;">📅 Presentaciones semanales</a>
      <a href="{_root()}/canciones/nueva" style="text-decoration:none;background:#10b981;color:#fff;padding:8px 14px;border-radius:8px;font-size:14px;">🎵 Añadir canción al cancionero</a>
    </nav>
  </header>
  <div class="container">
    <aside>
      <p><strong>Catálogo</strong></p>
      {sidebar}
    </aside>
    <main>
      {msg_html}
      {content}
    </main>
  </div>
</body>
</html>"""


@app_editor_diapositivas.route("/")
def index():
    return _render_index()


@app_editor_diapositivas.route("/ajustes/guardar", methods=["POST"])
def guardar_ajustes():
    """Guarda los tamaños globales de letra por parte (S2)."""
    payload = {parte: request.form.get(parte, "") for parte in TAMANO_LETRA_DEFECTO}
    try:
        db_manager.guardar_ajustes_tamano_letra(payload, DB_PATH)
    except ValueError as exc:
        return _render_index(f"⚠️ {exc}", "err")
    return _render_index("✅ Ajustes guardados.", "ok")


def _panel_ajustes() -> str:
    """Panel 'Ajustes generales': tamaño global (pt) de cada parte."""
    ajustes = db_manager.get_ajustes_tamano_letra(DB_PATH)
    campos = "".join(
        f'<label>{ETIQUETAS_PARTES[parte]}</label>'
        f'<input type="number" name="{parte}" min="8" max="72" step="1" value="{ajustes[parte]}">'
        for parte in TAMANO_LETRA_DEFECTO
    )
    return (
        '<section style="margin-bottom:20px;border:1px solid #eee;border-radius:12px;padding:14px;">'
        "<h2>Ajustes generales</h2>"
        '<p style="margin:0 0 10px;font-size:13px;color:#555;">Tamaño de la letra (pt) de cada parte '
        "de la diapositiva. Se aplica a todas (incluida la portada) y a las presentaciones "
        "generadas (PPTX/HTML/PDF). Rango: 8-72 pt.</p>"
        f'<form method="post" action="{_root()}/ajustes/guardar">{campos}'
        '<button type="submit">💾 Guardar ajustes</button></form>'
        "</section>"
    )


def _render_index(mensaje: str = "", mensaje_clase: str = "") -> str:
    tipos = _tipos()
    sidebar_parts = []
    for t in tipos:
        slides = _get_slides(t["id"])
        if not slides:
            continue
        links = "\n".join(
            f'<a href="{_root()}/slides/{s["id"]}">{html_module.escape(s["titulo"] or "(sin título)")} <small>({html_module.escape(s["subtipo"])}{" ★" if s["es_default"] else ""})</small></a>'
            for s in slides
        )
        sidebar_parts.append(
            f"<details open><summary>{html_module.escape(t['nombre'])} ({len(slides)})</summary>{links}</details>"
        )
    sidebar = "\n".join(sidebar_parts)
    content = (
        _panel_ajustes()
        + "<h2>Selecciona una diapositiva</h2><p>Elige una diapositiva del menú lateral para editarla.</p>"
    )
    return _render_base("Diapositivas", sidebar, content, mensaje, mensaje_clase)


@app_editor_diapositivas.route("/slides/")
def index_slash_redirect():
    """Compatibilidad con montaje bajo FastAPI: redirige a /editor-diapositivas/."""
    from flask import request

    prefix = request.environ.get("SCRIPT_NAME", "")
    return redirect(f"{prefix}/", code=302)


@app_editor_diapositivas.route("/slides/<int:id>")
def editar(id: int):
    slide = _get_slide(id)
    if slide is None:
        abort(404)

    tipos = _tipos()
    sidebar_parts = []
    for t in tipos:
        slides = _get_slides(t["id"])
        if not slides:
            continue

        def _link_for(s):
            active = ' class="active"' if s["id"] == id else ""
            return f'<a href="{_root()}/slides/{s["id"]}"{active}>{html_module.escape(s["titulo"] or "(sin título)")} <small>({html_module.escape(s["subtipo"])}{" ★" if s["es_default"] else ""})</small></a>'

        links = "\n".join(_link_for(s) for s in slides)
        sidebar_parts.append(
            f"<details open><summary>{html_module.escape(t['nombre'])}</summary>{links}</details>"
        )
    sidebar = "\n".join(sidebar_parts)

    tipo_options = "\n".join(
        f'<option value="{html_module.escape(t["id"])}" {"selected" if t["id"] == slide["tipo"] else ""}>{html_module.escape(t["nombre"])}</option>'
        for t in tipos
    )
    color_options = "\n".join(
        f'<option value="{c}" {"selected" if c == (slide.get("color_liturgico") or "verde") else ""}>{c.capitalize()}</option>'
        for c in COLORES_LITURGICOS
    )

    ilustraciones = _listar_ilustraciones()
    imagen_actual = slide.get("imagen") or ""
    # Agrupar por artista para los filtros
    artistas = sorted({Path(img).parts[0] for img in ilustraciones})
    botones_filtro = " ".join(
        f'<button type="button" class="{html_module.escape(a)}" data-filtro="{html_module.escape(a)}" onclick="filtrarImagenes(this.dataset.filtro)">{html_module.escape(a.upper())}</button>'
        for a in artistas
    )
    botones_filtro = (
        '<button type="button" class="active" data-filtro="todos" onclick="filtrarImagenes(this.dataset.filtro)">TODOS</button>'
        + botones_filtro
    )

    def _miniatura(img: str) -> str:
        artista = html_module.escape(Path(img).parts[0])
        nombre = html_module.escape(Path(img).stem[:22])
        nombre_completo = html_module.escape(Path(img).name)
        return f"""<label data-artista="{artista}" data-nombre="{html_module.escape(Path(img).name.lower())}">
          <input type="radio" name="imagen" value="{html_module.escape(img)}" {"checked" if img == imagen_actual else ""}>
          <img src="{_root()}/__ilustraciones/{html_module.escape(img)}" alt="{html_module.escape(img)}" loading="lazy" decoding="async">
          <small title="{nombre_completo}">{nombre}</small>
        </label>"""

    miniaturas = "\n".join(_miniatura(img) for img in ilustraciones)

    preview = _render_preview(slide)

    # S5/S6 (fase 2b): campos ocultos que llevan las posiciones en cada
    # guardado; valor vacío = diseño por defecto (NULL en la BD).
    imagen_pos_inicial = parse_posicion(slide.get("imagen_pos"))
    texto_pos_inicial = parse_posicion(slide.get("texto_pos"))
    imagen_pos_attr = f" value='{json.dumps(imagen_pos_inicial)}'" if imagen_pos_inicial else " value=''"
    texto_pos_attr = f" value='{json.dumps(texto_pos_inicial)}'" if texto_pos_inicial else " value=''"
    content = f"""<h2>Editar diapositiva #{slide["id"]}</h2>
    <form method="post" action="{_root()}/slides/{slide["id"]}/guardar" id="editor-form">
      <input type="hidden" name="imagen_pos" id="imagen_pos"{imagen_pos_attr}>
      <input type="hidden" name="texto_pos" id="texto_pos"{texto_pos_attr}>
      <div class="two-col">
        <div>
          <label>Tipo</label>
          <select name="tipo">{tipo_options}</select>

          <label>Subtipo / variante</label>
          <input type="text" name="subtipo" value="{html_module.escape(slide.get("subtipo") or "general")}">

          <label><input type="checkbox" name="es_default" value="1" {"checked" if slide.get("es_default") else ""}> Es la variante por defecto</label>

          <label>Título</label>
          <input type="text" name="titulo" value="{html_module.escape(slide.get("titulo") or "")}">

          <label>Subtítulo</label>
          <input type="text" name="subtitulo" value="{html_module.escape(slide.get("subtitulo") or "")}">

          <label>Cita</label>
          <input type="text" name="cita" value="{html_module.escape(slide.get("cita") or "")}">

          <label>Color litúrgico (para preview)</label>
          <select name="color_liturgico">{color_options}</select>

          <label>Contenido</label>
          <textarea name="contenido" id="contenido">{html_module.escape(slide.get("contenido") or "")}</textarea>

          <div class="toolbar">
            <button type="button" onclick="insertarSplit()">➗ Dividir aquí</button>
          </div>

          <label>Imagen</label>
          <div class="filtros-imagenes">{botones_filtro}</div>
          <input type="text" class="buscador-imagenes" placeholder="Buscar ilustración..." oninput="buscarImagenes(this.value)">
          <div class="miniaturas">{miniaturas}</div>

          <label>Notas internas</label>
          <textarea name="notas" style="min-height:80px">{html_module.escape(slide.get("notas") or "")}</textarea>

          <div class="toolbar">
            <button type="submit">💾 Guardar y commitear</button>
            <button type="submit" formaction="{_root()}/slides/{slide["id"]}/duplicar" class="secondary">📄 Duplicar</button>
          </div>
        </div>
        <div>
          <label>Preview 4:3</label>
          <div class="preview">
            {preview}
          </div>
        </div>
      </div>
    </form>
    <script>
      function insertarSplit() {{
        const ta = document.getElementById('contenido');
        const start = ta.selectionStart;
        const end = ta.selectionEnd;
        const text = ta.value;
        ta.value = text.substring(0, start) + '--- DIAPOSITIVA ---' + text.substring(end);
        ta.focus();
        ta.setSelectionRange(start + '--- DIAPOSITIVA ---'.length, start + '--- DIAPOSITIVA ---'.length);
      }}
      // S5/S6 (fase 2b): arrastrar y redimensionar imagen y cuadro de texto.
      // px -> per-mille: x_permil = round(px / 440 * 1000), y_permil = round(py / 330 * 1000).
      (function() {{
        var form = document.getElementById('editor-form');
        var campos = {{
          imagen: form.querySelector('input[name="imagen_pos"]'),
          texto: form.querySelector('input[name="texto_pos"]')
        }};
        if (!campos.imagen || !campos.texto) return;
        var frames = Array.prototype.slice.call(form.querySelectorAll('.preview-frame'));
        if (!frames.length) return;
        var MIN_FRAC = 0.08; // mínimo igual que parse_posicion: 80 per-mille.

        function dims(frame) {{
          return {{ W: frame.offsetWidth || 440, H: frame.offsetHeight || 330 }};
        }}
        function px(pos, W, H) {{
          return {{ x: pos.x / 1000 * W, y: pos.y / 1000 * H, w: pos.w / 1000 * W, h: pos.h / 1000 * H }};
        }}
        function permil(p, W, H) {{
          return {{
            x: Math.round(p.x / W * 1000),
            y: Math.round(p.y / H * 1000),
            w: Math.round(p.w / W * 1000),
            h: Math.round(p.h / H * 1000)
          }};
        }}
        function aplicar(el, p) {{
          el.classList.add('posicionable');
          el.style.left = p.x + 'px';
          el.style.top = p.y + 'px';
          el.style.width = p.w + 'px';
          el.style.height = p.h + 'px';
        }}
        function liberar(el) {{
          el.classList.remove('posicionable');
          el.style.left = ''; el.style.top = '';
          el.style.width = ''; el.style.height = '';
        }}
        function rectActual(el, frame) {{
          var fr = frame.getBoundingClientRect();
          var r = el.getBoundingClientRect();
          return {{ x: r.left - fr.left, y: r.top - fr.top, w: r.width, h: r.height }};
        }}
        function arrastrar(el, frame, campo) {{
          var d = dims(frame);
          var W = d.W, H = d.H;
          el.addEventListener('pointerdown', function (ev) {{
            if (ev.button !== 0) return;
            if (ev.target.classList && ev.target.classList.contains('manija-resize')) return;
            if (ev.target.closest && ev.target.closest('button')) return;
            ev.preventDefault();
            var p0 = rectActual(el, frame);
            var sx = ev.clientX, sy = ev.clientY;
            el.setPointerCapture(ev.pointerId);
            function move(e) {{
              var nx = Math.min(Math.max(0, p0.x + e.clientX - sx), W - p0.w);
              var ny = Math.min(Math.max(0, p0.y + e.clientY - sy), H - p0.h);
              el.style.left = nx + 'px';
              el.style.top = ny + 'px';
              campos[campo].value = JSON.stringify(permil({{ x: nx, y: ny, w: p0.w, h: p0.h }}, W, H));
            }}
            function fin() {{
              el.releasePointerCapture(ev.pointerId);
              el.removeEventListener('pointermove', move);
              el.removeEventListener('pointerup', fin);
              el.removeEventListener('pointercancel', fin);
            }}
            el.addEventListener('pointermove', move);
            el.addEventListener('pointerup', fin);
            el.addEventListener('pointercancel', fin);
          }});
        }}
        function redimensionar(el, frame, campo) {{
          var d = dims(frame);
          var W = d.W, H = d.H;
          var manija = document.createElement('span');
          manija.className = 'manija-resize';
          manija.addEventListener('pointerdown', function (ev) {{
            if (ev.button !== 0) return;
            ev.preventDefault();
            ev.stopPropagation();
            var p0 = rectActual(el, frame);
            var sx = ev.clientX, sy = ev.clientY;
            manija.setPointerCapture(ev.pointerId);
            function move(e) {{
              var nw = Math.min(Math.max(W * MIN_FRAC, p0.w + e.clientX - sx), W - p0.x);
              var nh = Math.min(Math.max(H * MIN_FRAC, p0.h + e.clientY - sy), H - p0.y);
              el.style.width = nw + 'px';
              el.style.height = nh + 'px';
              campos[campo].value = JSON.stringify(permil({{ x: p0.x, y: p0.y, w: nw, h: nh }}, W, H));
            }}
            function fin() {{
              manija.releasePointerCapture(ev.pointerId);
              manija.removeEventListener('pointermove', move);
              manija.removeEventListener('pointerup', fin);
              manija.removeEventListener('pointercancel', fin);
            }}
            manija.addEventListener('pointermove', move);
            manija.addEventListener('pointerup', fin);
            manija.addEventListener('pointercancel', fin);
          }});
          el.appendChild(manija);
        }}
        function restablecer(el, frame, campo, defecto) {{
          var d = dims(frame);
          var btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'restablecer';
          btn.textContent = '↺';
          btn.title = 'Restablecer posición y tamaño';
          btn.addEventListener('click', function () {{
            campos[campo].value = '';
            liberar(el);
            if (defecto) aplicar(el, px(defecto, d.W, d.H));
          }});
          el.appendChild(btn);
        }}

        frames.forEach(function (frame) {{
          var d = dims(frame);
          var img = frame.querySelector('.cuadro-imagen');
          var tarjeta = frame.querySelector('.tarjeta');
          var textoDefecto = null;
          try {{
            textoDefecto = frame.dataset.textoDefecto ? JSON.parse(frame.dataset.textoDefecto) : null;
          }} catch (e) {{}}
          if (img) {{
            // Sin posición guardada la imagen mantiene el CSS actual.
            var guardadaImg = null;
            try {{
              guardadaImg = frame.dataset.imagenPos ? JSON.parse(frame.dataset.imagenPos) : null;
            }} catch (e) {{}}
            if (guardadaImg) aplicar(img, px(guardadaImg, d.W, d.H));
            arrastrar(img, frame, 'imagen');
            redimensionar(img, frame, 'imagen');
            restablecer(img, frame, 'imagen', null);
          }}
          if (tarjeta) {{
            var guardadaTxt = null;
            try {{
              guardadaTxt = frame.dataset.textoPos ? JSON.parse(frame.dataset.textoPos) : null;
            }} catch (e) {{}}
            if (guardadaTxt) aplicar(tarjeta, px(guardadaTxt, d.W, d.H));
            else if (textoDefecto) aplicar(tarjeta, px(textoDefecto, d.W, d.H));
            arrastrar(tarjeta, frame, 'texto');
            redimensionar(tarjeta, frame, 'texto');
            restablecer(tarjeta, frame, 'texto', textoDefecto);
          }}
        }});
      }})();
      function filtrarImagenes(filtro) {{
        document.querySelectorAll('.filtros-imagenes button').forEach(b => b.classList.remove('active'));
        event.target.classList.add('active');
        const labels = document.querySelectorAll('.miniaturas label');
        labels.forEach(lbl => {{
          const artista = lbl.dataset.artista || '';
          lbl.style.display = (filtro === 'todos' || artista === filtro) ? 'flex' : 'none';
        }});
      }}
      function buscarImagenes(texto) {{
        const q = texto.toLowerCase();
        const labels = document.querySelectorAll('.miniaturas label');
        labels.forEach(lbl => {{
          const nombre = lbl.dataset.nombre || '';
          const artista = lbl.dataset.artista || '';
          const visible = q === '' || nombre.includes(q) || artista.toLowerCase().includes(q);
          lbl.style.display = visible ? 'flex' : 'none';
        }});
      }}
    </script>"""
    return _render_base(slide.get("titulo") or "Diapositiva", sidebar, content)


@app_editor_diapositivas.route("/slides/<int:id>/guardar", methods=["POST"])
def guardar(id: int):
    slide = _get_slide(id)
    if slide is None:
        abort(404)

    campos = {
        "tipo": request.form.get("tipo", slide["tipo"]),
        "subtipo": request.form.get("subtipo", slide.get("subtipo") or "general"),
        "titulo": request.form.get("titulo", ""),
        "subtitulo": request.form.get("subtitulo", ""),
        "contenido": request.form.get("contenido", ""),
        "cita": request.form.get("cita", ""),
        "imagen": request.form.get("imagen", ""),
        "color_liturgico": request.form.get("color_liturgico", "verde"),
        "notas": request.form.get("notas", ""),
        "es_default": 1 if request.form.get("es_default") else 0,
        "activo": 1,
    }

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE slides
        SET tipo = ?, subtipo = ?, titulo = ?, subtitulo = ?, contenido = ?, cita = ?,
            imagen = ?, color_liturgico = ?, notas = ?, es_default = ?, activo = ?,
            fecha_modificacion = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (
            campos["tipo"],
            campos["subtipo"],
            campos["titulo"],
            campos["subtitulo"],
            campos["contenido"],
            campos["cita"],
            campos["imagen"],
            campos["color_liturgico"],
            campos["notas"],
            campos["es_default"],
            campos["activo"],
            id,
        ),
    )

    # S5/S6: posiciones de imagen y cuadro de texto (fase 2). Solo se tocan
    # si el formulario las envía; cadenas vacías o inválidas => NULL
    # (diseño por defecto).
    if "imagen_pos" in request.form or "texto_pos" in request.form:
        db_manager.ensure_columnas_posiciones(conn)
        imagen_pos = parse_posicion(request.form.get("imagen_pos"))
        texto_pos = parse_posicion(request.form.get("texto_pos"))
        cursor.execute(
            "UPDATE slides SET imagen_pos = ?, texto_pos = ? WHERE id = ?",
            (
                json.dumps(imagen_pos) if imagen_pos is not None else None,
                json.dumps(texto_pos) if texto_pos is not None else None,
                id,
            ),
        )
    conn.commit()
    conn.close()

    commit_result = _git_commit(f"editar diapositiva {id} - {campos['titulo']}")
    mensaje = (
        f"✅ Guardado y commiteado ({commit_result})."
        if not commit_result.startswith("ERROR")
        else f"⚠️ Guardado en BD, falló git: {commit_result}"
    )
    clase = "ok" if not commit_result.startswith("ERROR") else "err"

    return editar_con_mensaje(id, mensaje, clase)


@app_editor_diapositivas.route("/slides/<int:id>/duplicar", methods=["POST"])
def duplicar(id: int):
    slide = _get_slide(id)
    if slide is None:
        abort(404)

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO slides (tipo, subtipo, titulo, subtitulo, contenido, cita, imagen,
                            color_liturgico, notas, es_default, activo)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
        """,
        (
            slide["tipo"],
            f"{slide['subtipo']}_copia",
            slide["titulo"],
            slide["subtitulo"],
            slide["contenido"],
            slide["cita"],
            slide["imagen"],
            slide.get("color_liturgico", "verde"),
            slide.get("notas", ""),
        ),
    )
    nuevo_id = cursor.lastrowid
    conn.commit()
    conn.close()

    commit_result = _git_commit(f"duplicar diapositiva {id} -> {nuevo_id}")
    mensaje = (
        f"✅ Duplicada como #{nuevo_id} y commiteado ({commit_result})."
        if not commit_result.startswith("ERROR")
        else f"⚠️ Duplicada, falló git: {commit_result}"
    )
    return editar_con_mensaje(
        nuevo_id, mensaje, "ok" if not commit_result.startswith("ERROR") else "err"
    )


def editar_con_mensaje(id: int, mensaje: str, clase: str):
    """Re-renderiza la vista de edición con un mensaje."""
    html = editar(id)
    if isinstance(html, tuple):
        body, status = html
        body = body.replace(
            "<main>", f'<main>\n<div class="msg {clase}">{html_module.escape(mensaje)}</div>'
        )
        return body, status
    html = html.replace(
        "<main>", f'<main>\n<div class="msg {clase}">{html_module.escape(mensaje)}</div>'
    )
    return html


@app_editor_diapositivas.route("/__ilustraciones/<path:filename>")
def ilustracion(filename: str):
    from flask import send_file

    candidate = (ILUSTRACIONES_DIR / filename).resolve()
    # Prevenir path traversal fuera del directorio de ilustraciones
    if not str(candidate).startswith(str(ILUSTRACIONES_DIR.resolve())):
        abort(403)
    if candidate.exists() and candidate.is_file():
        return send_file(candidate)
    abort(404)


@app_editor_diapositivas.route("/__lema/<path:filename>")
def lema(filename: str):
    if LEMA_PATH.exists():
        from flask import send_file

        return send_file(LEMA_PATH)
    abort(404)


@app_editor_diapositivas.route("/presentaciones_html/<path:filename>")
def presentaciones_html_file(filename: str):
    base = PROJECT_DIR / "presentaciones_html"
    target = (base / filename).resolve()
    if not str(target).startswith(str(base)):
        abort(403)
    if target.exists() and target.is_file():
        from flask import send_file

        return send_file(target)
    abort(404)


# ------------------------------------------------------------------
# Helpers para crear presentación automáticamente desde lectura
# ------------------------------------------------------------------


def _get_lectura_por_fecha(fecha: str) -> dict[str, Any] | None:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, fecha, celebracion, color_liturgico FROM lecturas WHERE fecha = ?", (fecha,)
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return dict(row)


def _crear_presentacion_desde_lectura(fecha: str) -> dict[str, Any] | None:
    lectura = _get_lectura_por_fecha(fecha)
    if not lectura:
        return None
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO presentaciones (fecha_domingo, lectura_id, canciones_json, estado, fecha_creacion)
        VALUES (?, ?, '{}', 'borrador', CURRENT_TIMESTAMP)
    """,
        (fecha, lectura["id"]),
    )
    conn.commit()
    conn.close()
    return _get_presentacion_por_fecha(fecha)


# ------------------------------------------------------------------
# Helper para reconstruir composicion desde canciones asignadas
# ------------------------------------------------------------------


def _reconstruir_composicion_desde_canciones(fecha: str) -> str:
    """Borra la composicion guardada y la reconstruye desde canciones_json."""
    pres = _get_presentacion_por_fecha(fecha)
    if not pres:
        return f"No existe presentacion para {fecha}"
    items = proponer_composicion(fecha)
    if not items:
        return "No se pudo proponer composicion"
    guardar_composicion(fecha, items)
    return f"Composicion reconstruida ({len(items)} items)"


# ------------------------------------------------------------------
# Helper para generar presentación desde composición (Fase D)
# ------------------------------------------------------------------


def _generar_presentacion(fecha: str) -> str:
    """Genera PPTX/HTML/PDF desde presentacion_slides y sincroniza con la web."""
    from src.generators.generar_desde_composicion import GeneradorDesdeComposicion

    gen = GeneradorDesdeComposicion()
    bundle = gen.generar_desde_presentacion(fecha)
    # Sincronizar a web/public/presentaciones_html/
    try:
        subprocess.run(
            [
                sys.executable,
                str(PROJECT_DIR / "scripts" / "sync_presentaciones_html.py"),
                "--fecha",
                fecha,
            ],
            cwd=PROJECT_DIR,
            check=True,
            capture_output=True,
            text=True,
        )
        sync_ok = f" | sincronizado a web/public/presentaciones_html/{fecha}_presentacion"
    except subprocess.CalledProcessError as exc:
        sync_ok = f" | ⚠️ sync falló: {exc.stderr or exc.stdout}"
    # Reconstruir cancionero web para actualizar web/dist/
    try:
        subprocess.run(
            ["npm", "run", "build"],
            cwd=str(PROJECT_DIR / "web"),
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        build_ok = " | web rebuild OK"
    except subprocess.TimeoutExpired:
        build_ok = " | ⚠️ web build timeout (5min)"
    except subprocess.CalledProcessError as exc:
        build_ok = f" | ⚠️ web build falló: {exc.stderr or exc.stdout}"
    # Marcar estado como publicado
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE presentaciones SET estado = 'publicado' WHERE fecha_domingo = ?",
            (fecha,),
        )
        conn.commit()
        conn.close()
        estado_ok = " | estado: publicado"
    except Exception as e:
        estado_ok = f" | ⚠️ estado falló: {e}"
    # Commit automático incluyendo bundle web.
    # Usamos git_commit() centralizado para evitar añadir data/db.sqlite3 (ignorado en git).
    try:
        commit_hash = git_commit(
            f"feat(presentacion): genera bundle {fecha}",
            extra_paths=["presentaciones_html/"],
        )
    except subprocess.CalledProcessError as exc:
        commit_hash = f"ERROR: {exc.stderr or exc.stdout}"
    return f"✅ Presentación generada en {bundle} {sync_ok}{build_ok}{estado_ok} | {commit_hash}"


@app_editor_diapositivas.route("/canciones/nueva")
def nueva_cancion_diapositivas():
    momentos_checks = "\n".join(
        f'<label style="display:inline-block;margin-right:12px;margin-bottom:6px;"><input type="checkbox" name="momentos" value="{html_module.escape(m)}"> {html_module.escape(m.replace("_", " ").title())}</label>'
        for m in MOMENTOS_LITURGICOS
    )
    content = f"""<h2>➕ Añadir canción al cancionero</h2>
    <div class="nota-editor" style="background:#fffbeb; border:1px solid #f59e0b; border-radius:8px; padding:10px; margin-bottom:15px; color:#92400e; font-size:14px;">
      <strong>ℹ️ Importante:</strong> Coloca cada acorde encima de la sílaba/letra correspondiente usando espacios.
      El cancionero web usa fuente monoespaciada (Courier New).
      <br><strong>Negrita:</strong> usa <code>**texto en negrita**</code>. El estribillo se detecta automáticamente si pasa de minúsculas a MAYÚSCULAS.
    </div>
    <form method="post" action="{_root()}/canciones/nueva/guardar">
      <div style="margin-bottom:12px;">
        <label><strong>Título</strong></label>
        <input type="text" name="titulo" placeholder="Título de la canción" required style="width:100%;padding:10px;border:1px solid #cbd5e1;border-radius:8px;font-size:15px;box-sizing:border-box;">
      </div>
      <div style="margin-bottom:12px;">
        <label><strong>Tono (opcional)</strong></label>
        <input type="text" name="tono" placeholder="Ej: Do" style="width:100%;padding:10px;border:1px solid #cbd5e1;border-radius:8px;font-size:15px;box-sizing:border-box;">
      </div>
      <div style="margin-bottom:12px;">
        <label><strong>Momentos litúrgicos</strong></label><br>
        {momentos_checks}
      </div>
      <div>
        <label><strong>Texto con acordes</strong></label>
        <textarea name="texto" placeholder="Escribe la letra con los acordes encima..." required style="min-height:350px;"></textarea>
      </div>
      <button type="submit">💾 Crear canción y reconstruir web</button>
    </form>"""
    return _render_base("Nueva canción", "", content)


@app_editor_diapositivas.route("/canciones/nueva/guardar", methods=["POST"])
def guardar_nueva_cancion_diapositivas():
    titulo = request.form.get("titulo", "").strip()
    texto = request.form.get("texto", "")
    tono = request.form.get("tono", "").strip() or None
    momentos = request.form.getlist("momentos")

    if not titulo:
        return _render_base(
            "Error",
            "",
            "<h2>Error</h2><p>El título es obligatorio.</p>",
            "El título es obligatorio.",
            "err",
        )

    try:
        cancion = crear_cancion(
            CancionCreateUpdate(
                titulo=titulo,
                letra_con_acordes=texto,
                momentos=momentos,
                tono=tono,
                fuente="manual",
            )
        )
    except Exception as exc:
        return _render_base(
            "Error", "", f"<h2>Error</h2><p>{html_module.escape(str(exc))}</p>", str(exc), "err"
        )

    rebuild_result = rebuild_web()
    mensaje = f"✅ Canción '{cancion['titulo']}' creada. "
    if rebuild_result.startswith("ERROR"):
        mensaje += f"⚠️ Rebuild web falló: {rebuild_result}"
        clase = "err"
    else:
        mensaje += "Web reconstruida correctamente."
        clase = "ok"

    return _render_base(
        "Canción creada",
        "",
        f"<h2>{html_module.escape(cancion['titulo'])}</h2><p>Canción creada correctamente.</p>",
        mensaje,
        clase,
    )


# ------------------------------------------------------------------
# FASE C: Armado de presentación semanal desde el catálogo
# ------------------------------------------------------------------


def _get_composicion_guardada(fecha: str) -> list[dict[str, Any]]:
    pres = _get_presentacion_por_fecha(fecha)
    if not pres:
        return []
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT ps.*, s.contenido AS slide_contenido, s.imagen AS slide_imagen, s.color_liturgico AS slide_color
        FROM presentacion_slides ps
        LEFT JOIN slides s ON s.id = ps.slide_id
        WHERE ps.presentacion_id = ? AND ps.activo = 1
        ORDER BY ps.numero
    """,
        (pres["id"],),
    )
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows


def _proponer_composicion(fecha: str) -> list[dict[str, Any]]:
    """Propone una composición por defecto para la presentación de una fecha."""
    return proponer_composicion(fecha) or []


def _formatear_fecha_preview(fecha: str) -> str:
    """Formatea la fecha para mostrar en la preview de portada."""
    try:
        from datetime import datetime

        dt = datetime.strptime(fecha, "%Y-%m-%d")
        return dt.strftime("%A %d de %B de %Y").capitalize()
    except ValueError:
        return fecha


@app_editor_diapositivas.route("/presentaciones/")
def listar_presentaciones():
    tipos = _tipos()
    sidebar_parts = []
    for t in tipos:
        slides = _get_slides(t["id"])
        if not slides:
            continue
        links = "\n".join(
            f'<a href="{_root()}/slides/{s["id"]}">{html_module.escape(s["titulo"] or "(sin título)")} <small>({html_module.escape(s["subtipo"])}{" ★" if s["es_default"] else ""})</small></a>'
            for s in slides
        )
        sidebar_parts.append(
            f"<details open><summary>{html_module.escape(t['nombre'])} ({len(slides)})</summary>{links}</details>"
        )
    sidebar = "\n".join(sidebar_parts)

    pres = _get_presentaciones()

    def _badge_estado(estado):
        color = {"borrador": "#f59e0b", "generado": "#10b981", "publicado": "#1e5631"}.get(
            estado, "#64748b"
        )
        label = {
            "borrador": "🟡 Borrador",
            "generado": "🟢 Generado",
            "publicado": "🟣 Publicado",
        }.get(estado, estado)
        return f'<span style="display:inline-block;padding:3px 8px;border-radius:6px;background:{color};color:#fff;font-size:12px;font-weight:600;">{label}</span>'

    filas = "\n".join(
        f'<tr><td><a href="{_root()}/presentacion/{p["fecha_domingo"]}/armar">{p["fecha_domingo"]}</a></td><td>{html_module.escape(p["celebracion"] or "-")}</td><td>{html_module.escape(p["color_liturgico"] or "-")}</td><td>{p["num_slides"]}</td><td>{_badge_estado(p["estado"] or "borrador")}</td><td><a href="{_root()}/presentacion/{p["fecha_domingo"]}/asignar">🎵 Asignar canciones</a></td></tr>'
        for p in pres
    )
    content = f"""<h2>Presentaciones semanales</h2>
    <p>Selecciona una fecha para armar la composición de diapositivas desde el catálogo.</p>
    <div style="margin-bottom:15px; display:flex; gap:10px; flex-wrap:wrap;">
      <a href="{_root()}/presentaciones/nueva" style="text-decoration:none;background:#1e5631;color:#fff;padding:10px 16px;border-radius:8px;font-size:15px;display:inline-block;">➕ Nueva presentación</a>
      <a href="{_root()}/canciones/nueva" style="text-decoration:none;background:#475569;color:#fff;padding:10px 16px;border-radius:8px;font-size:15px;display:inline-block;">➕ Añadir canción al cancionero</a>
    </div>
    <table style="width:100%;border-collapse:collapse">
      <thead>
        <tr style="text-align:left;border-bottom:2px solid #e2e8f0"><th>Fecha</th><th>Celebración</th><th>Color</th><th>Slides</th><th>Estado</th><th>Acciones</th></tr>
      </thead>
      <tbody>{filas}</tbody>
    </table>"""
    return _render_base("Presentaciones", sidebar, content)


@app_editor_diapositivas.route("/presentacion/<fecha>/armar")
def armar_presentacion(fecha: str):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        abort(400)

    pres = _get_presentacion_por_fecha(fecha)
    if not pres:
        abort(404)

    # Preferir composición guardada; si no, proponer
    composicion = _get_composicion_guardada(fecha)
    if not composicion:
        composicion = _proponer_composicion(fecha)

    # Cargar variantes para cada tipo usado
    variantes_cache: dict[str, list[dict[str, Any]]] = {}

    def variantes_para(tipo: str) -> list[dict[str, Any]]:
        if tipo not in variantes_cache:
            variantes_cache[tipo] = _get_slide_variantes(tipo)
        return variantes_cache[tipo]

    tipos = _tipos()
    sidebar_parts = []
    for t in tipos:
        slides = _get_slides(t["id"])
        if not slides:
            continue
        links = "\n".join(
            f'<a href="{_root()}/slides/{s["id"]}">{html_module.escape(s["titulo"] or "(sin título)")} <small>({html_module.escape(s["subtipo"])}{" ★" if s["es_default"] else ""})</small></a>'
            for s in slides
        )
        sidebar_parts.append(
            f"<details><summary>{html_module.escape(t['nombre'])} ({len(slides)})</summary>{links}</details>"
        )
    sidebar = "\n".join(sidebar_parts)

    filas = []
    for item in composicion:
        variantes = variantes_para(item["tipo"])
        opts = "\n".join(
            f'<option value="{html_module.escape(v["subtipo"])}" {"selected" if v["subtipo"] == item["subtipo"] else ""}>'
            f"{html_module.escape(v['titulo'])} ({html_module.escape(v['subtipo'])}{' ★' if v['es_default'] else ''})</option>"
            for v in variantes
        )
        filas.append(f"""
        <tr data-idx="{item["numero"]}">
          <td>{item["numero"]}</td>
          <td>{html_module.escape(item["tipo"])}</td>
          <td>
            <input type="hidden" name="tipos" value="{html_module.escape(item["tipo"])}">
            <input type="hidden" name="nums" value="{item["numero"]}">
            <select name="subtipos">{opts}</select>
          </td>
          <td>{html_module.escape(item["titulo"])}</td>
          <td><input type="checkbox" name="activos" value="{item["numero"]}" {"checked" if item["activo"] else ""}></td>
        </tr>
        """)

    estado = pres.get("estado") or "borrador"
    estado_label = {
        "borrador": "🟡 Borrador",
        "generado": "🟢 Generado",
        "publicado": "🟣 Publicado",
    }.get(estado, f"⚪ {estado}")
    gen_label = (
        "🔄 Regenerar y publicar"
        if estado in ("generado", "publicado")
        else "⚡ Generar y publicar"
    )
    content = f"""<h2>Armar presentación {fecha}</h2>
    <p><strong>{html_module.escape(pres.get("celebracion") or "")}</strong> | Color: {html_module.escape(pres.get("color_liturgico") or "-")} | <span style="font-weight:600;">{estado_label}</span></p>
    <p><a href="/presentaciones_html/{fecha}_presentacion/index.html" target="_blank">🔍 Previsualizar presentación</a> |
    <a href="{_root()}/presentacion/{fecha}/preview" target="_blank">📋 Storyboard</a> |
    <a href="{_root()}/presentacion/{fecha}/asignar">🎵 Asignar canciones</a> |
    <a href="{_root()}/presentacion/{fecha}/generar">{gen_label} PPTX/HTML/PDF</a> |
    <a href="{_root()}/presentacion/{fecha}/reconstruir" style="color:#b91c1c;font-weight:600;">🔄 Reconstruir desde canciones asignadas</a></p>
    <form method="post" action="{_root()}/presentacion/{fecha}/guardar">
      <table style="width:100%;border-collapse:collapse;margin-bottom:15px">
        <thead>
          <tr style="text-align:left;border-bottom:2px solid #e2e8f0"><th>Nº</th><th>Tipo</th><th>Variante</th><th>Título</th><th>Activo</th></tr>
        </thead>
        <tbody>{"\n".join(filas)}</tbody>
      </table>
      <button type="submit">💾 Guardar composición y commitear</button>
    </form>
    <p><small>Consejo: para añadir o quitar diapositivas de paso, edita la secuencia desde el catálogo.</small></p>"""
    return _render_base(f"Armar {fecha}", sidebar, content)


@app_editor_diapositivas.route("/presentacion/<fecha>/guardar", methods=["POST"])
def guardar_presentacion(fecha: str):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        abort(400)
    pres = _get_presentacion_por_fecha(fecha)
    if not pres:
        abort(404)

    tipos = request.form.getlist("tipos")
    nums = request.form.getlist("nums")
    subtipos = request.form.getlist("subtipos")
    activos_raw = {int(x) for x in request.form.getlist("activos")}

    # Construir items en orden recibido
    items: list[dict[str, Any]] = []
    for i, tipo in enumerate(tipos):
        numero = int(nums[i]) if i < len(nums) else i + 1
        subtipo = subtipos[i] if i < len(subtipos) else "general"
        activo = 1 if numero in activos_raw else 0
        slide = _slide_para_momento(tipo, subtipo)
        items.append(
            {
                "numero": i + 1,
                "tipo": tipo,
                "subtipo": subtipo,
                "titulo": slide["titulo"] if slide else f"[FALTA: {tipo}]",
                "slide_id": slide["id"] if slide else None,
                "activo": activo,
            }
        )

    guardar_composicion(fecha, items)

    commit_result = _git_commit(f"composición presentación {fecha}")
    mensaje_comp = (
        f"Composición guardada y commiteada ({commit_result})."
        if not commit_result.startswith("ERROR")
        else f"Composición guardada, falló git: {commit_result}"
    )

    # Regenerar automáticamente la presentación para actualizar previsualización
    # _generar_presentacion ya hace commit+push del bundle, no es necesario otro commit
    gen_msg = _generar_presentacion(fecha)

    mensaje = f"✅ {mensaje_comp} {gen_msg}"
    clase = "ok" if not commit_result.startswith("ERROR") and "✅" in gen_msg else "err"

    response = armar_presentacion(fecha)
    if isinstance(response, tuple):
        body, status = response
    else:
        body, status = response, 200
    body = body.replace(
        "<main>", f'<main>\n<div class="msg {clase}">{html_module.escape(mensaje)}</div>'
    )
    return body, status


@app_editor_diapositivas.route("/presentacion/<fecha>/reconstruir")
def reconstruir_presentacion(fecha: str):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        abort(400)
    if not _get_presentacion_por_fecha(fecha):
        abort(404)
    msg = _reconstruir_composicion_desde_canciones(fecha)
    commit_result = _git_commit(f"reconstruir composicion {fecha}")
    if commit_result.startswith("ERROR"):
        msg += f" (git falló: {commit_result})"
    gen_msg = _generar_presentacion(fecha)
    commit_result2 = _git_commit(f"generar presentacion {fecha}")
    if commit_result2.startswith("ERROR"):
        gen_msg += f" (git falló: {commit_result2})"
    clase = "ok" if "✅" in gen_msg else "err"
    mensaje = f"{msg} | {gen_msg}"
    response = armar_presentacion(fecha)
    if isinstance(response, tuple):
        body, status = response
    else:
        body, status = response, 200
    body = body.replace(
        "<main>", f'<main>\n<div class="msg {clase}">{html_module.escape(mensaje)}</div>'
    )
    return body, status


@app_editor_diapositivas.route("/presentacion/<fecha>/generar")
def generar_presentacion(fecha: str):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        abort(400)
    if not _get_presentacion_por_fecha(fecha):
        abort(404)
    gen_msg = _generar_presentacion(fecha)
    commit_result = _git_commit(f"generar presentación {fecha}")
    if commit_result.startswith("ERROR"):
        gen_msg += f" (git falló: {commit_result})"
    clase = "ok" if "✅" in gen_msg else "err"
    msg_html = f'<div class="msg {clase}">{html_module.escape(gen_msg)} | {html_module.escape(commit_result)}</div>'
    response = armar_presentacion(fecha)
    if isinstance(response, tuple):
        body, status = response
    else:
        body, status = response, 200
    body = body.replace("<main>", f"<main>\n{msg_html}")
    return body, status


@app_editor_diapositivas.route("/presentaciones_html/<path:subpath>")
def servir_presentacion_html(subpath: str):
    """Sirve archivos estáticos generados (HTML, PDF, PPTX, imágenes, etc.)."""
    from flask import send_from_directory

    base = PROJECT_DIR / "presentaciones_html"
    file_path = base / subpath
    if not file_path.resolve().is_relative_to(base.resolve()):
        abort(403)
    if not file_path.exists():
        abort(404)
    if file_path.is_dir():
        # Si es directorio sin index.html, servir index.html
        idx = file_path / "index.html"
        if idx.exists():
            return send_from_directory(str(file_path), "index.html")
        abort(404)
    return send_from_directory(str(file_path.parent), file_path.name)


@app_editor_diapositivas.route("/presentacion/<fecha>/preview")
def preview_presentacion(fecha: str):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        abort(400)
    pres = _get_presentacion_por_fecha(fecha)
    if not pres:
        abort(404)
    color = pres.get("color_liturgico") or "verde"

    items = _get_composicion_guardada(fecha)
    if not items:
        items = _proponer_composicion(fecha)

    previews = []
    numero_real = 1
    for item in items:
        if not item.get("activo"):
            continue
        subtitulo = item.get("subtitulo") or ""
        if item["tipo"] == "portada":
            subtitulo = _formatear_fecha_preview(fecha)
        slide_data = {
            "tipo": item["tipo"],
            "subtipo": item["subtipo"],
            "titulo": item.get("titulo") or "",
            "contenido": item.get("contenido") or item.get("slide_contenido") or "",
            "cita": item.get("cita") or "",
            "subtitulo": subtitulo,
            "momento": item.get("momento") or "",
            "imagen": item.get("imagen") or item.get("slide_imagen") or "",
            "color_liturgico": color,
        }
        # Expandir divisiones
        partes = re.split(r"(?m)^\s*---\s*DIAPOSITIVA\s*---\s*$", slide_data["contenido"])
        partes = [p.strip() for p in partes if p.strip()] or [""]
        for idx, parte in enumerate(partes):
            sd = dict(slide_data)
            sd["contenido"] = parte
            if len(partes) > 1:
                sd["titulo"] = f"{sd['titulo']} ({idx + 1}/{len(partes)})"
            previews.append(
                f'<div style="color:#aaa;font-size:12px;margin:8px 0 4px">Slide {numero_real}</div>{_render_preview(sd)}'
            )
            numero_real += 1

    html = f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8"><title>Preview {fecha}</title>
    <style>
      body {{ background:#111; color:#fff; font-family:system-ui; padding:20px; }}
      .preview {{ display:flex; flex-direction:column; align-items:center; gap:10px; }}
      .preview-frame {{ width:640px; height:480px; }}
    </style>
    </head><body>
    <h1>Preview {fecha}</h1>
    <p>{html_module.escape(pres.get("celebracion") or "")} | Color: {html_module.escape(color)}</p>
    <div class="preview">{"\n".join(previews)}</div>
    </body></html>"""
    return html


# ------------------------------------------------------------------
# Edición de momentos litúrgicos de canciones
# ------------------------------------------------------------------


@app_editor_diapositivas.route("/cancion/<int:cancion_id>/momentos")
def editar_momentos_cancion(cancion_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, titulo FROM canciones WHERE id = ?", (cancion_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        abort(404)

    momentos_actuales = get_momentos_cancion(cancion_id)
    checkboxes = "\n".join(
        f'<label style="display:inline-block;margin-right:12px;margin-bottom:6px;"><input type="checkbox" name="momentos" value="{html_module.escape(m)}" {"checked" if m in momentos_actuales else ""}> {html_module.escape(m.replace("_", " ").title())}</label>'
        for m in MOMENTOS_LITURGICOS
    )

    tipos = _tipos()
    sidebar_parts = []
    for t in tipos:
        slides = _get_slides(t["id"])
        if not slides:
            continue
        links = "\n".join(
            f'<a href="{_root()}/slides/{s["id"]}">{html_module.escape(s["titulo"] or "(sin título)")} <small>({html_module.escape(s["subtipo"])}{" ★" if s["es_default"] else ""})</small></a>'
            for s in slides
        )
        sidebar_parts.append(
            f"<details><summary>{html_module.escape(t['nombre'])} ({len(slides)})</summary>{links}</details>"
        )
    sidebar = "\n".join(sidebar_parts)

    content = f"""<h2>Momentos litúrgicos: {html_module.escape(row["titulo"])}</h2>
    <p>Momentos actuales: <strong>{html_module.escape(", ".join(momentos_actuales).title() or "(ninguno)")}</strong></p>
    <form method="post" action="{_root()}/cancion/{cancion_id}/momentos/guardar">
      <div style="margin-bottom:15px;">
        {checkboxes}
      </div>
      <button type="submit">💾 Guardar momentos</button>
    </form>
    <p><a href="{_root()}/">← Volver al listado de slides</a></p>
    """
    return _render_base(f"Momentos - {row['titulo']}", sidebar, content)


@app_editor_diapositivas.route("/cancion/<int:cancion_id>/momentos/guardar", methods=["POST"])
def guardar_momentos_cancion(cancion_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, titulo FROM canciones WHERE id = ?", (cancion_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        abort(404)

    nuevos_momentos = request.form.getlist("momentos")
    set_momentos_cancion(cancion_id, nuevos_momentos)

    # Actualizar campo legacy
    momento_legacy = nuevos_momentos[0] if nuevos_momentos else ""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE canciones SET momento_liturgico = ? WHERE id = ?", (momento_legacy, cancion_id)
    )
    conn.commit()
    conn.close()

    commit_result = _git_commit(f"momentos litúrgicos {row['titulo']}")
    clase = "ok" if not commit_result.startswith("ERROR") else "err"
    mensaje = (
        f"Momentos guardados y commiteados ({commit_result})."
        if not commit_result.startswith("ERROR")
        else f"Guardado, falló git: {commit_result}"
    )

    response = editar_momentos_cancion(cancion_id)
    if isinstance(response, tuple):
        body, status = response
    else:
        body, status = response, 200
    body = body.replace(
        "<main>", f'<main>\n<div class="msg {clase}">{html_module.escape(mensaje)}</div>'
    )
    return body, status


# ------------------------------------------------------------------
# CREACIÓN DE NUEVA PRESENTACIÓN
# ------------------------------------------------------------------


def _listar_lecturas() -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT fecha, domingo, celebracion, color_liturgico FROM lecturas
        WHERE fecha NOT IN (SELECT fecha_domingo FROM presentaciones)
        ORDER BY fecha
    """)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows


def _listar_canciones_para_selector() -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT c.id, c.titulo, GROUP_CONCAT(cm.momento_liturgico, ',') as momentos
        FROM canciones c
        LEFT JOIN cancion_momentos cm ON cm.cancion_id = c.id
        GROUP BY c.id
        ORDER BY c.titulo
    """)
    rows = [
        {"id": r["id"], "titulo": r["titulo"], "momentos": r["momentos"]} for r in cursor.fetchall()
    ]
    conn.close()
    return rows


@app_editor_diapositivas.route("/presentaciones/nueva")
def nueva_presentacion():
    lecturas = _listar_lecturas()
    canciones = _listar_canciones_para_selector()

    if not lecturas:
        content = "<h2>➕ Nueva presentación</h2><p>No hay lecturas disponibles sin presentación. Scrapea primero las lecturas del domingo.</p>"
        return _render_base("Nueva presentación", "", content)

    lectura_options = "\n".join(
        f'<option value="{html_module.escape(r["fecha"])}">{html_module.escape(r["fecha"])} - {html_module.escape(r["celebracion"] or "-")} ({html_module.escape(r["color_liturgico"] or "-")})</option>'
        for r in lecturas
    )

    momentos_musicales = [
        "entrada",
        "gloria",
        "aleluya",
        "ofertorio",
        "santo",
        "padre_nuestro",
        "paz",
        "comunion",
        "maria",
        "despedida",
    ]
    momentos_html = ""
    for m in momentos_musicales:
        opts = '<option value="">-- Sin canción --</option>\n'
        opts += "\n".join(
            f'<option value="{c["id"]}">{html_module.escape(c["titulo"])}</option>'
            for c in canciones
        )
        momentos_html += f"""
        <div style="margin-bottom:12px;">
            <label><strong>{html_module.escape(m.replace("_", " ").title())}</strong></label>
            <select name="{m}" style="width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px;">{opts}</select>
        </div>
        """

    content = f"""
    <h2>➕ Nueva presentación</h2>
    <p>Selecciona la fecha y las canciones para cada momento musical. Se creará la presentación y se propondrá la composición desde el catálogo.</p>
    <form method="post" action="{_root()}/presentaciones/nueva/guardar">
        <div style="margin-bottom:12px;">
            <label><strong>Fecha (lectura)</strong></label>
            <select name="fecha" required style="width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px;">{lectura_options}</select>
        </div>
        {momentos_html}
        <button type="submit">💾 Crear presentación y composición</button>
    </form>
    """
    return _render_base("Nueva presentación", "", content)


@app_editor_diapositivas.route("/presentaciones/nueva/guardar", methods=["POST"])
def guardar_nueva_presentacion():
    fecha = request.form.get("fecha", "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        return _render_base(
            "Error", "", "<h2>Error</h2><p>Fecha inválida.</p>", "Fecha inválida.", "err"
        )

    # Verificar que existe la lectura
    lecturas = _listar_lecturas()
    lectura = next((r for r in lecturas if r["fecha"] == fecha), None)
    if not lectura:
        return _render_base(
            "Error",
            "",
            "<h2>Error</h2><p>No existe lectura para esa fecha o ya tiene presentación.</p>",
            "No existe lectura o ya tiene presentación.",
            "err",
        )

    # Construir canciones_json
    momentos_musicales = [
        "entrada",
        "gloria",
        "aleluya",
        "ofertorio",
        "santo",
        "padre_nuestro",
        "paz",
        "comunion",
        "maria",
        "despedida",
    ]
    canciones_asignadas = {}
    for m in momentos_musicales:
        val = request.form.get(m, "").strip()
        if val:
            with contextlib.suppress(ValueError):
                canciones_asignadas[m] = int(val)

    canciones_json = json.dumps(canciones_asignadas)

    # Crear presentación
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO presentaciones (fecha_domingo, lectura_id, canciones_json, estado, fecha_creacion)
        VALUES (?, (SELECT id FROM lecturas WHERE fecha = ?), ?, 'borrador', CURRENT_TIMESTAMP)
    """,
        (fecha, fecha, canciones_json),
    )
    conn.commit()
    conn.close()

    # Proponer y guardar composición
    composicion = proponer_composicion(fecha)
    guardar_composicion(fecha, composicion)

    # Generar bundle PPTX/HTML/PDF
    gen_msg = _generar_presentacion(fecha)

    commit_result = _git_commit(f"nueva presentación {fecha}")
    mensaje = f"✅ Presentación {fecha} creada y commiteada ({commit_result}). {gen_msg}"
    clase = "ok" if not commit_result.startswith("ERROR") else "err"

    # Redirigir a la pantalla de armado
    response = armar_presentacion(fecha)
    if isinstance(response, tuple):
        body, status = response
    else:
        body, status = response, 200
    body = body.replace(
        "<main>", f'<main>\n<div class="msg {clase}">{html_module.escape(mensaje)}</div>'
    )
    return body, status


# ------------------------------------------------------------------
# EDICIÓN DE ASIGNACIÓN DE CANCIONES EN PRESENTACIÓN EXISTENTE
# ------------------------------------------------------------------


@app_editor_diapositivas.route("/presentacion/<fecha>/asignar")
def asignar_canciones(fecha: str):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        abort(400)

    pres = _get_presentacion_por_fecha(fecha)
    if not pres:
        lectura = _get_lectura_por_fecha(fecha)
        if not lectura:
            return _render_base(
                "Error",
                "",
                f"<h2>Error</h2><p>No existe presentación ni lectura para {fecha}.</p>",
                "No existe presentación ni lectura para esa fecha.",
                "err",
            )
        pres = _crear_presentacion_desde_lectura(fecha)
        if not pres:
            return _render_base(
                "Error",
                "",
                "<h2>Error</h2><p>No se pudo crear la presentación automáticamente.</p>",
                "No se pudo crear la presentación automáticamente.",
                "err",
            )

    canciones = _listar_canciones_para_selector()
    canciones_asignadas = _canciones_asignadas(pres.get("canciones_json"))

    momentos_musicales = [
        "entrada",
        "gloria",
        "aleluya",
        "ofertorio",
        "santo",
        "padre_nuestro",
        "paz",
        "comunion",
        "maria",
        "despedida",
    ]
    momentos_html = ""
    for m in momentos_musicales:
        opts = '<option value="">-- Sin canción --</option>\n'
        current_id = canciones_asignadas.get(m)
        for c in canciones:
            selected = " selected" if current_id == c["id"] else ""
            opts += (
                f'<option value="{c["id"]}"{selected}>{html_module.escape(c["titulo"])}</option>\n'
            )
        momentos_html += f"""
        <div style="margin-bottom:12px;">
            <label><strong>{html_module.escape(m.replace("_", " ").title())}</strong></label>
            <select name="{m}" style="width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px;">{opts}</select>
        </div>
        """

    content = f"""
    <h2>🎵 Asignar canciones para {fecha}</h2>
    <p><strong>{html_module.escape(pres.get("celebracion") or "-")}</strong> | Color: {html_module.escape(pres.get("color_liturgico") or "-")}</p>
    <p>Cambia las canciones asignadas y guarda para reconstruir la composición.</p>
    <form method="post" action="{_root()}/presentacion/{fecha}/asignar/guardar">
        {momentos_html}
        <button type="submit">💾 Guardar asignación y reconstruir</button>
    </form>
    <p><a href="{_root()}/presentacion/{fecha}/armar">← Volver a armar presentación</a></p>
    """
    return _render_base(f"Asignar canciones {fecha}", "", content)


@app_editor_diapositivas.route("/presentacion/<fecha>/asignar/guardar", methods=["POST"])
def guardar_asignacion_canciones(fecha: str):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", fecha):
        abort(400)
    pres = _get_presentacion_por_fecha(fecha)
    if not pres:
        lectura = _get_lectura_por_fecha(fecha)
        if not lectura:
            return _render_base(
                "Error",
                "",
                f"<h2>Error</h2><p>No existe presentación ni lectura para {fecha}.</p>",
                "No existe presentación ni lectura para esa fecha.",
                "err",
            )
        pres = _crear_presentacion_desde_lectura(fecha)
        if not pres:
            return _render_base(
                "Error",
                "",
                "<h2>Error</h2><p>No se pudo crear la presentación automáticamente.</p>",
                "No se pudo crear la presentación automáticamente.",
                "err",
            )

    momentos_musicales = [
        "entrada",
        "gloria",
        "aleluya",
        "ofertorio",
        "santo",
        "padre_nuestro",
        "paz",
        "comunion",
        "maria",
        "despedida",
    ]
    canciones_asignadas = {}
    for m in momentos_musicales:
        val = request.form.get(m, "").strip()
        if val:
            with contextlib.suppress(ValueError):
                canciones_asignadas[m] = int(val)

    canciones_json = json.dumps(canciones_asignadas)

    # Actualizar presentación
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE presentaciones SET canciones_json = ? WHERE id = ?", (canciones_json, pres["id"])
    )
    conn.commit()
    conn.close()

    # Reconstruir composición
    _reconstruir_composicion_desde_canciones(fecha)

    # Generar bundle
    gen_msg = _generar_presentacion(fecha)

    commit_result = _git_commit(f"asignación canciones {fecha}")
    mensaje = f"✅ Asignación guardada y commiteada ({commit_result}). {gen_msg}"
    clase = "ok" if not commit_result.startswith("ERROR") else "err"

    response = armar_presentacion(fecha)
    if isinstance(response, tuple):
        body, status = response
    else:
        body, status = response, 200
    body = body.replace(
        "<main>", f'<main>\n<div class="msg {clase}">{html_module.escape(mensaje)}</div>'
    )
    return body, status


def main():
    host = os.environ.get("EDITOR_HOST", "0.0.0.0")
    port = int(os.environ.get("EDITOR_PORT", "4323"))
    app_editor_diapositivas.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
