#!/usr/bin/env python3
"""Reconstruir letra y acordes desde la página viva (lote 2).

Para cada canción, la página original es la fuente de verdad (autorización L3,
tarea correccion_posicion_acordes):

- Letra: de la página, línea por línea, con el envoltiado de la página.
- Acordes: de la página (nombres y posiciones tal como aparecen en la página
  viva, medidas con scripts/medir_acordes.py).
- Estructura: la línea de título y las estrofas (líneas vacías entre versos)
  se toman de la BD.

Reglas:
- Un acorde empieza en el índice de carácter de la palabra objetivo dentro
  de la línea de letra.
- Evitar solapamientos: si dos acordes caen en la misma posición, el segundo
  se coloca tras el primero.
- Acorde después de la última palabra: posición al final de la línea de letra.
- Los grupos entre paréntesis (marcadores de repetición) se conservan:
  adjuntos a un acorde ("Re7(Rem)") se conservan en su posición; los que van
  sueltos se anexan al final de la línea de acordes.
- Un token con varios acordes ("Do-Fa-Do", "Re-Re7", "MimFa") se conserva
  como aparece en la página (unido con guion si lo tenía, con espacio en el
  caso de "MimFa").

Uso:
  .venv/bin/python scripts/corregir_acordes_lote2.py --ids 15,2,12 --medidas /tmp/medidas_lote2.json --out /tmp/nuevos_lote2.json
  .venv/bin/python scripts/corregir_acordes_lote2.py --ids ... --medidas /tmp/medidas_lote2.json --report docs/correcciones_acordes
  .venv/bin/python scripts/corregir_acordes_lote2.py --ids ... --medidas /tmp/medidas_lote2.json --apply   (escribe en la BD)
"""

from __future__ import annotations

import argparse
import html as html_module
import json
import re
import sqlite3
import sys
from difflib import SequenceMatcher
from pathlib import Path

# Asegura que "src" sea importable sin importar cómo se lanza el script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.parsers.acordes_parser_v3 import (
    _METADATA_RES,
    AcordesParser,
    limpiar_texto_cancion,
)

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "db.sqlite3"

# Umbral mínimo de alineación (palabras) entre la letra de la BD y la letra
# de la página. Por debajo se marca la canción como "requiere revisión".
UMbral_ALINEACION = 0.85

_PAREN_RE = re.compile(r"\([^)]*\)")


def _normalizar(texto: str) -> str:
    """Normaliza un texto para comparar (sin mayúsculas/puntuación)."""
    return re.sub(r"[^a-z0-9áéíóúüñ]", "", texto.lower())


def _palabras(texto: str) -> list[str]:
    return re.findall(r"\S+", texto)


def _es_metadatos(texto: str) -> bool:
    """¿Es una línea de metadatos del blogspot (escuchar, /, volver a lista...)?"""
    if any(r.fullmatch(texto) for r in _METADATA_RES):
        return True
    # "escuchar /" y variantes: el botón de navegación aparece como texto suelto.
    palabras = texto.strip().split()
    return bool(palabras) and palabras[0].lower() == "escuchar"


def _grupos_acordes_por_token(chords: list[dict]) -> list[dict]:
    """Agrupar las mediciones de acordes por token original.

    El medidor emite un entry por parte del token cuando el token contiene
    varios acordes ("Do-Fa-Do" -> Do, Fa, Do; "MimFa" -> Mim, Fa). Aquí se
    reconstruye el nombre del token: unido con guion si lo tenía, con
    espacio en caso contrario.

    Devuelve lista (en orden) de {"name", "x", "width", "y"}.
    """
    grupos = []
    for i, c in enumerate(chords):
        gid = c.get("gid")
        if gid is None:
            gid = i  # mediciones antiguas sin gid: cada acorde es su propio grupo
        token = c.get("token") or c["text"]
        if grupos and grupos[-1]["gid"] == gid:
            separador = "-" if "-" in token else " "
            grupos[-1]["name"] = grupos[-1]["name"] + separador + c["text"]
        else:
            grupos.append({"gid": gid, "name": c["text"], "x": c["x"], "width": c["width"], "y": c["y"]})
    return grupos


def _paren_groups_para_linea(chord_info: dict) -> list[dict]:
    """Grupos entre paréntesis con posición, excluyendo los adjuntos a un acorde.

    Los grupos adjuntos ("Re7(Rem)") se conservan como parte del nombre del
    acorde: su rango x se solapa con el rango del token del acorde. Los demás
    se reinsertan en la línea reconstruida en su posición.
    """
    groups = chord_info.get("parenGroups") or []
    # Formato antiguo (lista de strings sin posición) se conserva tal cual.
    if groups and all(isinstance(g, str) for g in groups):
        attached = set()
        for c in chord_info["chords"]:
            attached.update(_PAREN_RE.findall(c["text"]))
        return [{"text": p, "x": 0, "width": 0, "y": 0} for p in groups if p not in attached]
    result = []
    for g in groups:
        attached = False
        for c in chord_info["chords"]:
            tx = c.get("tx", c["x"])
            tw = c.get("tw", c["width"])
            if g["x"] >= tx and g["x"] + g["width"] <= tx + tw:
                attached = True
                break
        if not attached:
            result.append(g)
    return result


def _mapear_chords(chord_names: list[str], measured_chords: list[dict], measured_words: list[dict], clean_letra: str, paren_groups: list[str]):
    """Mapea cada acorde a una palabra y devuelve la nueva línea de acordes.

    Devuelve (new_line, errors, ambiguities, chord_map).
    """
    errors = []
    ambiguities = []
    if not measured_words:
        return None, ["línea de letra vacía en medición"], [], []
    clean_tokens = [m.span() for m in re.finditer(r"\S+", clean_letra)]
    clean_words = [m.group() for m in re.finditer(r"\S+", clean_letra)]
    if len(measured_words) != len(clean_tokens):
        errors.append(
            f"conteo de palabras no coincide: medición {len(measured_words)} vs letra {len(clean_tokens)}"
        )
        return None, errors, [], []
    if len(measured_chords) != len(chord_names):
        errors.append(
            f"conteo de acordes no coincide: medición {len(measured_chords)} vs línea {len(chord_names)}"
        )
        return None, errors, [], []

    positions = []
    for i, name in enumerate(chord_names):
        chord = measured_chords[i]
        cx = chord["x"]
        ccenter = cx + chord["width"] / 2
        target = None
        for j, w in enumerate(measured_words):
            if w["x"] <= cx <= w["x"] + w["width"]:
                target = j
                break
        if target is not None:
            char_pos = clean_tokens[target][0]
        else:
            # "Tras la última palabra": comparar contra el FINAL máx. de todas las
            # palabras (no solo la última del array). La última palabra del array puede
            # pertenecer a una línea visual envuelta (x pequeño) y dar una posición
            # errónea si no se usa el máximo.
            max_word_end = max(w["x"] + w["width"] for w in measured_words)
            if cx > max_word_end:
                char_pos = len(clean_letra)
                ambiguities.append(f"acorde '{name}' tras la última palabra; posición al final de la línea")
            else:
                best = min(
                    range(len(measured_words)),
                    key=lambda j: abs(ccenter - (measured_words[j]["x"] + measured_words[j]["width"] / 2)),
                )
                target = best
                char_pos = clean_tokens[target][0]
                ambiguities.append(f"acorde '{name}' entre dos palabras; más cercano por centro -> palabra {target}")
        positions.append({"name": name, "char_pos": char_pos, "word_idx": target, "x": cx})

    # Marcar: dos o más acordes sobre la misma palabra.
    word_counts = {}
    for p in positions:
        for ti, (s, _e) in enumerate(clean_tokens):
            if s == p["char_pos"]:
                word_counts[ti] = word_counts.get(ti, 0) + 1
                break
    for p in positions:
        for ti, (s, _e) in enumerate(clean_tokens):
            if s == p["char_pos"]:
                if word_counts[ti] > 1:
                    ambiguities.append(f"dos o más acordes sobre la palabra {ti} ('{clean_words[ti]}')")
                break

    # Los grupos entre paréntesis se colocan en la posición de la palabra
    # objetivo del acorde más cercano (por x): así se conserva el orden de la
    # página ("(Sol) La7 (Re) Sol (Mim) (La7) Re7(Rem)" o "La7 (2ª: Sol La Re)").
    items = [{"text": p["name"], "char_pos": p["char_pos"], "x": p["x"], "tipo": "acorde"} for p in positions]
    for g in paren_groups:
        if positions:
            nearest = min(positions, key=lambda p: abs(p["x"] - g["x"]))
            items.append({"text": g["text"], "char_pos": nearest["char_pos"], "x": g["x"], "tipo": "grupo"})
        else:
            items.append({"text": g["text"], "char_pos": 0, "x": g["x"], "tipo": "grupo"})

    # Construir la nueva línea de acordes.
    items.sort(key=lambda it: (it["char_pos"], it["x"]))
    parts = []
    cur = 0
    for it in items:
        pos = it["char_pos"]
        if pos < cur + 1:
            # Solapamiento o acordes pegados: colocar el acorde al menos un
            # espacio tras el anterior para no concatener los nombres
            # (p. ej. "Do Re", nunca "DoRe").
            pos = cur + 1
        parts.append(" " * (pos - cur) + it["text"])
        cur = pos + len(it["text"])
    new_line = "".join(parts).rstrip()
    chord_map = []
    for p in positions:
        word = clean_words[p["word_idx"]] if p["word_idx"] is not None else None
        chord_map.append(
            {"name": p["name"], "word_idx": p["word_idx"], "char_pos": p["char_pos"], "word": word}
        )
    return new_line, errors, ambiguities, chord_map


def procesar_cancion_normalizada(letra_db, data, titulo=""):
    """Reconstruye letra_con_acordes usando la página viva como fuente de verdad.

    Devuelve dict con 'new_text', 'ok', 'errors', 'ambiguities', 'pairs',
    'ratio' (alineación de palabras BD vs página).
    """
    parser = AcordesParser()
    texto_limpio = limpiar_texto_cancion(letra_db)
    lineas_limpias = texto_limpio.splitlines()

    errors = []
    ambiguities = []
    pairs = []

    # 1. Título (primera línea que coincide con el título) — se conserva de la BD.
    titulo_texto = None
    start = 0
    if titulo and lineas_limpias and _normalizar(lineas_limpias[0]) == _normalizar(titulo.strip()):
        titulo_texto = lineas_limpias[0]
        start = 1

    # 2. Líneas de letra de la BD y estanzas (líneas vacías/secciones separan estrofas).
    lyric_lines = []
    stanzas = []
    cur = None
    for linea in lineas_limpias[start:]:
        if not linea.strip() or (linea.strip().startswith("[") and linea.strip().endswith("]")):
            if cur is not None:
                stanzas.append(cur)
                cur = None
        elif parser.es_linea_de_acordes(linea):
            pass
        else:
            lyric_lines.append(linea)
            if cur is None:
                cur = [len(lyric_lines) - 1, len(lyric_lines) - 1]
            else:
                cur[1] = len(lyric_lines) - 1
    if cur is not None:
        stanzas.append(cur)

    db_words = [w for line in lyric_lines for w in _palabras(line)]

    # 3. Líneas de la página (en orden): pares (línea de acordes, línea de letra).
    #    Una línea de acordes se empareja con la línea de letra inmediatamente
    #    siguiente. Si van varias líneas de acordes seguidas (p. ej. el intro de
    #    "Jubilate Deo": "Do-Fa-Do Do-Fa-Do" y "Do Fa Do Do Fa Do"), solo la
    #    última se alinea con la letra; las anteriores se conservan como líneas
    #    sueltas de acordes, tal como las muestra la página.
    page_lyric_lines = []
    page_pairs = []  # (chord_info, lyric_line)
    last_chord = None
    for linea in data["lines"]:
        if linea["type"] == "chords":
            if last_chord is None:
                last_chord = {
                    "chords": list(linea["chords"]),
                    "parenGroups": linea.get("parenGroups", []),
                    "section": linea.get("section"),
                }
            else:
                page_pairs.append((last_chord, None))
                last_chord = {
                    "chords": list(linea["chords"]),
                    "parenGroups": linea.get("parenGroups", []),
                    "section": linea.get("section"),
                }
        else:
            texto = " ".join(w["text"] for w in linea["words"])
            if not texto.strip() or _es_metadatos(texto):
                continue
            page_lyric_lines.append(linea)
            page_pairs.append((last_chord, linea))
            last_chord = None
    if last_chord is not None:
        page_pairs.append((last_chord, None))

    # 4. Alineación de palabras BD vs página. Se excluyen de la BD las líneas que
    #    coinciden con etiquetas de sección de la página ("intro:", "En canon:"),
    #    que en la página van en la línea de acordes y en la BD son líneas sueltas.
    page_sections = {
        _normalizar(linea["section"])
        for linea in data["lines"]
        if linea["type"] == "chords" and linea.get("section")
    }
    filtered = [i for i, linea in enumerate(lyric_lines) if _normalizar(linea) not in page_sections]
    db_words = [w for i in filtered for w in _palabras(lyric_lines[i])]
    page_words = [w for linea in page_lyric_lines for w in (ww["text"] for ww in linea["words"])]
    if len(db_words) < 8 or len(page_words) < 8:
        errors.append("pocas palabras: no se puede alinear la estructura")
        return {"new_text": letra_db, "ok": False, "errors": errors, "ambiguities": ambiguities, "pairs": pairs, "ratio": 0.0}
    ratio = SequenceMatcher(None, db_words, page_words).ratio()
    if ratio < UMbral_ALINEACION:
        errors.append(
            f"la letra no coincide con la página (alineación {ratio:.3f} < {UMbral_ALINEACION}); requiere revisión humana"
        )
        return {"new_text": letra_db, "ok": False, "errors": errors, "ambiguities": ambiguities, "pairs": pairs, "ratio": ratio}

    # 5. Mapear índices de palabras de la página a índices de la BD.
    sm = SequenceMatcher(None, db_words, page_words)
    page_to_db = [None] * len(page_words)
    for block in sm.get_matching_blocks():
        for i, j in zip(range(block.a, block.a + block.size), range(block.b, block.b + block.size), strict=True):
            page_to_db[j] = i
    last_db = None
    any_db = [v for v in page_to_db if v is not None]
    for j in range(len(page_words)):
        if page_to_db[j] is None:
            page_to_db[j] = last_db if last_db is not None else (any_db[0] if any_db else 0)
        else:
            last_db = page_to_db[j]

    # 6. Rangos de palabras de las estanzas de la BD (sobre la letra filtrada); rango
    #    de palabras de cada línea de la página.
    db_lyric_word_start = []
    idx = 0
    for i in filtered:
        db_lyric_word_start.append(idx)
        idx += len(_palabras(lyric_lines[i]))
    stanza_word_ranges = []
    for (s_start, s_end) in stanzas:
        kept = [k for k in range(len(filtered)) if s_start <= filtered[k] <= s_end]
        if not kept:
            continue
        w_start = db_lyric_word_start[kept[0]]
        w_end = db_lyric_word_start[kept[-1]] + len(_palabras(lyric_lines[filtered[kept[-1]]]))
        stanza_word_ranges.append((w_start, w_end))

    page_lyric_ranges = []
    idx = 0
    for linea in page_lyric_lines:
        n = len(linea["words"])
        page_lyric_ranges.append((idx, idx + n))
        idx += n

    def stanza_of_page_line(li: int):
        w_start = page_lyric_ranges[li][0]
        db_idx = page_to_db[w_start]
        if db_idx is None:
            return None
        for si, (s_start, s_end) in enumerate(stanza_word_ranges):
            if s_start <= db_idx < s_end:
                return si
        return None

    stanza_of_page_line = [stanza_of_page_line(i) for i in range(len(page_lyric_lines))]

    # 7. Reconstruir el texto.
    out = []
    if titulo_texto is not None:
        out.append(titulo_texto)
        out.append("")

    secciones = []
    prev_stanza = None
    lyric_pi = 0
    for (chord_info, lyric_line) in page_pairs:
        if lyric_line is not None:
            st = stanza_of_page_line[lyric_pi]
            lyric_pi += 1
        else:
            st = prev_stanza
        if prev_stanza is not None and st is not None and st != prev_stanza:
            out.append("")  # línea vacía entre estrofas
        prev_stanza = st
        if chord_info is not None and chord_info.get("section"):
            out.append(chord_info["section"])
            secciones.append(chord_info["section"])
        if chord_info is not None:
            chord_names = [g["name"] for g in _grupos_acordes_por_token(chord_info["chords"])]
            if lyric_line is None:
                # Línea de acordes sin letra (p. ej. "Do Fa Do Fa...", "(Sol Re x4)"):
                # sin palabras de referencia, se conservan los nombres en orden
                # (acordes + grupos por posición x).
                items = list(_grupos_acordes_por_token(chord_info["chords"]))
                items.extend(_paren_groups_para_linea(chord_info))
                items.sort(key=lambda it: it["x"])
                new_chord = " ".join(it.get("name") or it.get("text") for it in items)
                out.append(new_chord)
                pairs.append({"letra": None, "new_chord": new_chord, "chords": []})
            else:
                new_chord, errs, amb, chord_map = _mapear_chords(
                    chord_names,
                    _grupos_acordes_por_token(chord_info["chords"]),
                    lyric_line["words"],
                    " ".join(w["text"] for w in lyric_line["words"]),
                    _paren_groups_para_linea(chord_info),
                )
                errors.extend(errs)
                ambiguities.extend(amb)
                if new_chord is not None:
                    out.append(new_chord)
                    out.append(" ".join(w["text"] for w in lyric_line["words"]))
                    pairs.append(
                        {
                            "letra": " ".join(w["text"] for w in lyric_line["words"]),
                            "new_chord": new_chord,
                            "chords": chord_map,
                        }
                    )
        elif lyric_line is not None:
            out.append(" ".join(w["text"] for w in lyric_line["words"]))

    new_text = "\n".join(out)

    # 8. Validar el texto nuevo con el parser.
    estructura = parser.parsear_cancion_completa(new_text)
    letras_nuevas = [linea.letra for linea in estructura if linea.tipo in ("letra", "acordes_letra")]
    if titulo_texto is not None and letras_nuevas and letras_nuevas[0] == titulo_texto:
        letras_nuevas = letras_nuevas[1:]
    letras_nuevas = [linea for linea in letras_nuevas if linea not in secciones]
    if [w for linea in letras_nuevas for w in _palabras(linea)] != page_words:
        errors.append("la letra reconstruida no coincide con la página")
    for linea in estructura:
        if linea.tipo in ("acordes", "acordes_letra") and not linea.acordes:
            errors.append(f"línea de acordes sin acordes reconocidos: '{linea.acordes_raw}'")

    return {"new_text": new_text, "ok": not errors, "errors": errors, "ambiguities": ambiguities, "pairs": pairs, "ratio": ratio}


def get_songs(conn, ids):
    rows = []
    if ids:
        ph = ",".join("?" * len(ids))
        cur = conn.execute(f"SELECT id, titulo, titulo_url, letra_con_acordes FROM canciones WHERE id IN ({ph})", ids)
    else:
        cur = conn.execute(
            "SELECT id, titulo, titulo_url, letra_con_acordes FROM canciones "
            "WHERE titulo_url LIKE '%betaniamusic.blogspot.com%' "
            "OR titulo_url LIKE '%ccem5music.blogspot.com%'"
        )
    for r in cur.fetchall():
        rows.append(dict(r))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", type=str, help="IDs separados por comas")
    ap.add_argument("--medidas", type=str, default="/tmp/medidas.json", help="JSON de medición")
    ap.add_argument("--out", type=str, default="/tmp/nuevos_lote2.json", help="Salida JSON con textos nuevos")
    ap.add_argument("--report", type=str, help="Directorio para informes HTML por canción")
    ap.add_argument("--shots", type=str, default="", help="Directorio con capturas PNG por canción (para el informe)")
    ap.add_argument("--apply", action="store_true", help="Escribir en la BD")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    songs = get_songs(conn, [int(x) for x in args.ids.split(",")] if args.ids else None)

    with open(args.medidas, encoding="utf-8") as medidas_file:
        medidas = json.load(medidas_file)
    medidas_by_id = {m["id"]: m for m in medidas}

    results = []
    for song in songs:
        sid = song["id"]
        data = medidas_by_id.get(sid)
        if data is None or "error" in data:
            results.append({"id": sid, "titulo": song["titulo"], "ok": False, "errors": ["sin medición"], "ambiguities": [], "pairs": [], "new_text": song["letra_con_acordes"], "ratio": 0.0})
            continue
        res = procesar_cancion_normalizada(song["letra_con_acordes"], data, song["titulo"])
        res["id"] = sid
        res["titulo"] = song["titulo"]
        res["titulo_url"] = song["titulo_url"]
        results.append(res)
        print(f"{sid}: {song['titulo']} -> ok={res['ok']} errors={len(res['errors'])} ambig={len(res['ambiguities'])} ratio={res['ratio']:.3f}", flush=True)
        for x in res["errors"][:10]:
            print(f"    ERROR: {x}")
        for x in res["ambiguities"][:10]:
            print(f"    AMBIG: {x}")

    out = Path(args.out)
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nGuardado en {out}")

    if args.report:
        _generar_informes(results, Path(args.report), Path(args.shots) if args.shots else None)

    if args.apply:
        _aplicar(results, conn)
    conn.close()
    return 0


def _aplicar(results, conn):
    """Escribe los textos nuevos en la BD, regenerando los campos derivados."""
    from src.parsers.acordes_parser_v3 import AcordesParser

    parser = AcordesParser()
    cursor = conn.cursor()
    for res in results:
        if not res.get("ok"):
            continue
        nuevo_texto = res["new_text"]
        estructura = parser.parsear_cancion_completa(nuevo_texto)
        html_visual = parser.generar_html_visual(estructura)
        tono = parser.detectar_tono(estructura)
        letra_sin_acordes = "\n".join(
            linea.letra for linea in estructura if linea.tipo in ("letra", "acordes_letra")
        )
        estructura_json = json.dumps(
            [
                {
                    "tipo": linea.tipo,
                    "acordes": [{"acorde": a.acorde, "posicion": a.posicion} for a in linea.acordes],
                    "letra": linea.letra,
                    "texto": linea.texto,
                }
                for linea in estructura
            ],
            ensure_ascii=False,
        )
        cursor.execute(
            """
            UPDATE canciones
            SET letra_con_acordes = ?,
                letra_sin_acordes = ?,
                acordes_json = ?,
                estructura_json = ?,
                html_visual = ?,
                tono = ?
            WHERE id = ?
            """,
            (nuevo_texto, letra_sin_acordes, "", estructura_json, html_visual, tono, res["id"]),
        )
        conn.commit()
        print(f"Aplicado id {res['id']}: {res['titulo']}")
    conn.commit()


def _generar_informes(results, out_dir, shots_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    for res in results:
        slug = re.sub(r"[^a-z0-9]+", "-", res["titulo"].lower()).strip("-")
        path = out_dir / f"cancion_{res['id']}_{slug}.html"
        shot_html = ""
        if shots_dir is not None:
            shot = shots_dir / f"cancion_{res['id']}.png"
            if shot.exists():
                import shutil

                shutil.copy2(shot, out_dir / f"cancion_{res['id']}.png")
                shot_html = f"<img src='cancion_{res['id']}.png' alt='página original'>"
        path.write_text(_html_informe(res, shot_html), encoding="utf-8")
    print(f"Informes escritos en {out_dir}")


def _html_informe(res, shot_html=""):
    title = html_module.escape(res["titulo"])
    pairs_html = []
    for p in res.get("pairs", []):
        chords = "<br>".join(
            f"{html_module.escape(c['name'])} → {html_module.escape(c.get('word') or '?')} (pos {c.get('char_pos')})"
            for c in p.get("chords", [])
        )
        pairs_html.append(
            f"<tr><td>{html_module.escape(p['letra'] or '')}</td>"
            f"<td>{chords}</td>"
            f"<td>{html_module.escape(p['new_chord'] or '')}</td></tr>"
        )
    errors_html = "".join(f"<li>{html_module.escape(x)}</li>" for x in res.get("errors", []))
    ambiguities_html = "".join(f"<li>{html_module.escape(x)}</li>" for x in res.get("ambiguities", []))
    ok = "OK" if res.get("ok") else "⚠️ con errores"
    url = html_module.escape(res.get("titulo_url", ""))
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<title>{title}</title>
<style>
  body {{ font-family: sans-serif; margin: 20px; }}
  h1 {{ color: #2c3e50; }}
  h2 {{ color: #2980b9; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ text-align: left; padding: 8px; border-bottom: 1px solid #ddd; vertical-align: top; }}
  pre {{ font-family: monospace; white-space: pre; background: #f8f8f8; padding: 8px; border-radius: 4px; display: inline-block; }}
  .nuevo {{ background: #f0fff4; }}
  ul {{ color: #b00; }}
  img {{ max-width: 100%; border: 1px solid #ddd; }}
</style>
</head>
<body>
<h1>{title} — Informe de corrección de acordes (lote 2)</h1>
<p>Estado: {ok} — Alineación letra BD vs página: {res.get('ratio', 0):.3f}</p>
<p>URL: <a href="{url}" target="_blank">{url}</a></p>
<h2>(a) Página original</h2>
{shot_html}
<h2>(b) Mapeo acorde→sílaba detectado</h2>
<table>
  <tr><th>Línea de letra</th><th>Mapeo acorde→sílaba</th><th>Acorde (nuevo)</th></tr>
  {''.join(pairs_html)}
</table>
<h2>(c) Renderización nueva (monoespaciada)</h2>
<pre class="nuevo">{html_module.escape(res.get('new_text', ''))}</pre>
<h2>Errores (bloquean)</h2>
<ul>{errors_html}</ul>
<h2>Casos ambiguos (marcados, decisión humana)</h2>
<ul>{ambiguities_html}</ul>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
