#!/usr/bin/env python3
"""Reconstruir las líneas de acordes en monoespaciado desde la medición.

Para cada canción importada de la web original, toma la medición de la página
viva (scripts/medir_acordes.py) y reescribe las líneas de acordes dentro de
`letra_con_acordes` para que, en fuente monoespaciada, cada acorde quede
exactamente encima de la sílaba a la que va en la página original.

Reglas (espec):
- Cada acorde empieza en el índice de carácter de la palabra objetivo dentro
  de la línea de letra limpia.
- Evitar solapamientos: si dos acordes caen en la misma posición, el segundo
  se coloca tras el primero.
- Acorde después de la última palabra: posición al final de la línea de letra.
- La letra no cambia: solo se reescriben las líneas de acordes.
- Los nombres de acordes se conservan (los de la BD).

Uso:
  .venv/bin/python scripts/corregir_acordes.py --ids 15,2,12 --out /tmp/nuevos.json
  .venv/bin/python scripts/corregir_acordes.py --ids 15,2,12 --report docs/correcciones_acordes
  .venv/bin/python scripts/corregir_acordes.py --ids 15,2,12 --apply   (escribe en la BD)
"""

from __future__ import annotations

import argparse
import html as html_module
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

# Asegura que "src" sea importable sin importar cómo se lanza el script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.parsers.acordes_parser_v3 import (
    AcordesParser,
    limpiar_texto_cancion,
    limpiar_texto_preservando_espacios,
)

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "db.sqlite3"


def _normalizar(texto: str) -> str:
    """Normaliza un texto para comparar líneas de letra (sin mayúsculas/puntuación)."""
    return re.sub(r"[^a-z0-9áéíóúüñ]", "", texto.lower())


def _parse_con_indices(texto: str, parser: AcordesParser):
    """Reproduce el recorrido del parser pero devuelve las líneas originales.

    Devuelve (entradas, lineas_originales) donde cada entrada es un dict con
    'tipo' y, según el tipo, 'idx' (índice de la línea original), 'acordes_raw',
    'chords', 'letra', 'texto'.
    """
    texto_limpio = limpiar_texto_cancion(texto)
    texto_preservado = limpiar_texto_preservando_espacios(texto)
    lineas_limpias = texto_limpio.splitlines()
    lineas_originales = texto_preservado.splitlines()

    entradas = []
    i = 0
    n = len(lineas_limpias)
    while i < n:
        linea = lineas_limpias[i]
        idx = i
        if not linea.strip():
            entradas.append({"tipo": "vacía", "idx": idx})
            i += 1
        elif linea.strip().startswith("[") and linea.strip().endswith("]"):
            entradas.append({"tipo": "sección", "idx": idx, "texto": linea.strip()})
            i += 1
        elif parser.es_linea_de_acordes(linea):
            acordes = parser.extraer_acordes_de_linea(linea)
            if not acordes:
                entradas.append({"tipo": "vacía", "idx": idx})
                i += 1
                continue
            siguiente = lineas_limpias[i + 1] if i + 1 < n else None
            if siguiente is not None and not parser.es_linea_de_acordes(siguiente) and siguiente.strip():
                entradas.append(
                    {
                        "tipo": "acordes_letra",
                        "idx": idx,
                        "acordes_raw": lineas_originales[i],
                        "chords": [a.acorde for a in acordes],
                        "letra": siguiente,
                    }
                )
                i += 2
            else:
                entradas.append(
                    {
                        "tipo": "acordes",
                        "idx": idx,
                        "acordes_raw": lineas_originales[i],
                        "chords": [a.acorde for a in acordes],
                    }
                )
                i += 1
        else:
            entradas.append({"tipo": "letra", "idx": idx, "letra": linea})
            i += 1
    return entradas, lineas_originales


def _agrupar_entradas(entradas):
    """Agrupar líneas sueltas de acordes en bloques.

    Cada bloque es una lista de entradas 'acordes' consecutivas (separadas por
    'vacía') que comparten la misma línea de letra siguiente. Devuelve:
    - bloques: lista de {"idxs": [...], "chords": [...], "letra_entrada": entrada|None,
      "primer_idx": int, "ultimo_idx": int, "vacias_internas": [idx, ...]}
    - grupo_de: dict idx -> grupo (para entradas 'acordes')
    """
    bloques = []
    grupo_de = {}
    current = None
    for e in entradas:
        if e["tipo"] == "acordes":
            if current is None:
                current = {"idxs": [], "chords": [], "letra_entrada": None, "vacias_internas": []}
            current["idxs"].append(e["idx"])
            current["chords"].extend(e["chords"])
        elif e["tipo"] == "vacía":
            if current is not None and not current["idxs"]:
                pass
            elif current is not None and current["idxs"]:
                # vacía dentro del bloque (entre acordes): la marcamos como interna
                current["vacias_internas"].append(e["idx"])
        elif e["tipo"] == "letra":
            if current is not None:
                current["letra_entrada"] = e
                bloques.append(current)
                current = None
        elif e["tipo"] == "acordes_letra":
            if current is not None:
                current["letra_entrada"] = None
                bloques.append(current)
                current = None
        elif e["tipo"] == "sección":
            if current is not None:
                current["letra_entrada"] = None
                bloques.append(current)
                current = None
    if current is not None:
        current["letra_entrada"] = None
        bloques.append(current)
    for b in bloques:
        b["primer_idx"] = b["idxs"][0]
        b["ultimo_idx"] = b["idxs"][-1]
        for i in b["idxs"]:
            grupo_de[i] = b
    return bloques, grupo_de


def _todas_letras(entradas):
    letras = []
    for e in entradas:
        if e["tipo"] in ("acordes_letra", "letra"):
            letras.append(e["letra"])
    return letras


def _medidas_por_letra(data: dict):
    """Devuelve (medidas_letras, medidas_acordes_por_letra).

    medidas_letras: lista de listas de palabras (en orden DOM).
    medidas_acordes_por_letra: lista (misma longitud) de líneas de acordes medidas
    que van antes de cada línea de letra (o None).
    """
    medidas_letras = []
    medidas_acordes_por_letra = []
    last_chord = None
    for line in data["lines"]:
        if line["type"] == "chords":
            last_chord = line["chords"]
        elif line["type"] == "lyrics":
            medidas_letras.append(line["words"])
            medidas_acordes_por_letra.append(last_chord)
            last_chord = None
    return medidas_letras, medidas_acordes_por_letra


_PAREN_RE = re.compile(r"\([^)]*\)")


def _chords_sin_parentes(linea_raw: str, parser: AcordesParser) -> list[str]:
    """Nombres de los acordes reales de una línea, excluyendo los dentro de paréntesis.

    Los grupos entre paréntesis son marcadores de repetición (p. ej. "(Sol7 si BIS)").
    """
    paren_ranges = [(m.start(), m.end()) for m in _PAREN_RE.finditer(linea_raw)]
    actual = []
    for m in parser._patron.finditer(linea_raw):
        if not any(s <= m.start() < e for s, e in paren_ranges):
            actual.append(m.group(1))
    return actual


def _grupos_parentes(linea_raw: str) -> list[str]:
    """Grupos entre paréntesis de una línea, en orden (se conservan como texto)."""
    return [m.group() for m in _PAREN_RE.finditer(linea_raw)]


def _mapear_chords(chord_names, measured_chords, measured_words, clean_letra, paren_groups):
    """Mapea cada acorde a una palabra y devuelve la nueva línea de acordes.

    Devuelve (new_line, errors, ambiguities, chord_map).
    - errors: problemas que impiden calcular la línea nueva.
    - ambiguities: casos ambiguos que se resuelven con regla y se marcan en el informe.
    - chord_map: lista de {"name", "word_idx", "char_pos", "word"} por acorde.
    """
    errors = []
    ambiguities = []
    if not measured_words:
        return None, ["línea de letra vacía en medición"], [], []
    clean_tokens = [m.span() for m in re.finditer(r"\S+", clean_letra)]
    clean_words = [m.group() for m in re.finditer(r"\S+", clean_letra)]
    if len(measured_words) != len(clean_tokens):
        errors.append(
            f"conteo de palabras no coincide: medición {len(measured_words)} vs letra limpia {len(clean_tokens)}"
        )
        return None, errors, [], []
    if len(measured_chords) != len(chord_names):
        errors.append(
            f"conteo de acordes no coincide: medición {len(measured_chords)} vs BD {len(chord_names)}"
        )
        return None, errors, [], []
    for i, name in enumerate(chord_names):
        if measured_chords[i]["text"].lower() != name.lower():
            errors.append(
                f"nombre de acorde en posición {i} no coincide: medición '{measured_chords[i]['text']}' vs BD '{name}'"
            )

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
        positions.append({"name": name, "char_pos": char_pos, "word_idx": target})

    # Marcar: dos o más acordes sobre la misma palabra.
    word_counts = Counter()
    for p in positions:
        for ti, (s, e) in enumerate(clean_tokens):
            if s == p["char_pos"]:
                word_counts[ti] += 1
                break
    for p in positions:
        for ti, (s, e) in enumerate(clean_tokens):
            if s == p["char_pos"]:
                if word_counts[ti] > 1:
                    ambiguities.append(f"dos o más acordes sobre la palabra {ti} ('{clean_words[ti]}')")
                break

    # Construir la nueva línea de acordes.
    positions.sort(key=lambda p: p["char_pos"])
    parts = []
    cur = 0
    for p in positions:
        pos = p["char_pos"]
        if pos < cur + 1:
            # Solapamiento o acordes pegados: colocar el acorde al menos un
            # espacio tras el anterior para no concatener los nombres
            # (p. ej. "Do Re", nunca "DoRe").
            pos = cur + 1
        parts.append(" " * (pos - cur) + p["name"])
        cur = pos + len(p["name"])
    new_line = "".join(parts).rstrip()
    if paren_groups:
        new_line = new_line + " " + " ".join(paren_groups)
    chord_map = []
    for p in positions:
        word = clean_words[p["word_idx"]] if p["word_idx"] is not None else None
        chord_map.append(
            {"name": p["name"], "word_idx": p["word_idx"], "char_pos": p["char_pos"], "word": word}
        )
    return new_line, errors, ambiguities, chord_map


def procesar_cancion(letra_con_acordes, data, titulo=""):
    """Calcula la nueva letra_con_acordes y el informe para una canción.

    Alinea las líneas de letra y de acordes de la BD con la estructura de la
    página medida (misma secuencia de palabras; el envoltiado de líneas toma el
    de la página) y re-escribe las líneas de acordes para que, en fuente
    monoespaciada, cada acorde quede exactamente encima de la sílaba a la que
    va en la página original.

    Devuelve dict con 'new_text', 'ok', 'errors', 'ambiguities', 'pairs'.
    """
    parser = AcordesParser()
    texto_limpio = limpiar_texto_cancion(letra_con_acordes)
    lineas_limpias = texto_limpio.splitlines()

    errors = []
    ambiguities = []
    pairs = []

    # 1. Detectar y separar el título (primera línea que coincide con el título).
    titulo_texto = None
    start = 0
    if titulo and lineas_limpias:
        if _normalizar(lineas_limpias[0]) == _normalizar(titulo.strip()):
            titulo_texto = lineas_limpias[0]
            start = 1

    # 2. Extraer líneas de letra y de acordes (en orden) y las estrofas
    #    (secuencias de líneas continuas separadas por líneas vacías/secciones).
    lyric_lines = []   # texto (limpio) de cada línea de letra, en orden
    chord_lines = []   # texto (limpio) de cada línea de acordes, en orden
    stanzas = []       # lista de (first_lyric_idx, last_lyric_idx) en lyric_lines
    stanza_current = None
    for linea in lineas_limpias[start:]:
        if not linea.strip():
            if stanza_current is not None:
                stanzas.append(stanza_current)
                stanza_current = None
        elif linea.strip().startswith("[") and linea.strip().endswith("]"):
            if stanza_current is not None:
                stanzas.append(stanza_current)
                stanza_current = None
        elif parser.es_linea_de_acordes(linea):
            chord_lines.append(linea)
        else:
            lyric_lines.append(linea)
            if stanza_current is None:
                stanza_current = [len(lyric_lines) - 1, len(lyric_lines) - 1]
            else:
                stanza_current[1] = len(lyric_lines) - 1
    if stanza_current is not None:
        stanzas.append(stanza_current)

    # 3. Líneas de la página (en orden).
    page_lines = data["lines"]
    page_lyric_lines = [l for l in page_lines if l["type"] == "lyrics"]
    page_chord_lines = [l for l in page_lines if l["type"] == "chords"]

    # 4. Stream de palabras de la letra (BD vs página).
    db_lyric_words = [w for line in lyric_lines for w in re.findall(r"\S+", line)]
    page_lyric_words = [w for l in page_lyric_lines for w in (ww["text"] for ww in l["words"])]
    if _normalizar(" ".join(db_lyric_words)) != _normalizar(" ".join(page_lyric_words)):
        errors.append(
            "el contenido de la letra no coincide con la medición (no se puede normalizar la estructura)"
        )
        return {"new_text": letra_con_acordes, "ok": False, "errors": errors, "ambiguities": ambiguities, "pairs": pairs}

    # 5. Stream de acordes (BD vs página). Se excluyen los grupos entre paréntesis
    #    (marcadores de repetición), igual que en la medición.
    db_chord_words = [c for line in chord_lines for c in _chords_sin_parentes(line, parser)]
    page_chord_words = [c["text"] for l in page_chord_lines for c in l["chords"]]
    if _normalizar(" ".join(db_chord_words)) != _normalizar(" ".join(page_chord_words)):
        errors.append(
            "los acordes no coinciden con la medición (no se puede normalizar la estructura)"
        )
        return {"new_text": letra_con_acordes, "ok": False, "errors": errors, "ambiguities": ambiguities, "pairs": pairs}

    # 6. Pares (línea de acordes, línea de letra) en el orden de la página.
    #    Se fusionan líneas de acordes consecutivas (sin línea de letra entre ellas).
    pairs_page = []
    current_chord = None
    for l in page_lines:
        if l["type"] == "chords":
            if current_chord is None:
                current_chord = {"chords": list(l["chords"])}
            else:
                current_chord["chords"].extend(l["chords"])
        elif l["type"] == "lyrics":
            pairs_page.append((current_chord, l))
            current_chord = None

    # 7. Rangos de índice en los streams.
    page_lyric_ranges = []
    idx = 0
    for l in page_lyric_lines:
        n = len(l["words"])
        page_lyric_ranges.append((idx, idx + n))
        idx += n

    merged_chord_lines = [p[0] for p in pairs_page if p[0] is not None]
    page_chord_ranges = []
    idx = 0
    for l in merged_chord_lines:
        n = len(l["chords"])
        page_chord_ranges.append((idx, idx + n))
        idx += n

    # Grupos de paréntesis por índice de acorde (en la BD).
    db_chord_entries = []
    for line in chord_lines:
        chords = _chords_sin_parentes(line, parser)
        parens = _grupos_parentes(line)
        db_chord_entries.append({"chords": chords, "parens": parens})
    chord_index_to_entry = []
    for entry in db_chord_entries:
        for _c in entry["chords"]:
            chord_index_to_entry.append(entry)

    def paren_groups_for_range(start, end):
        seen = []
        for i in range(start, end):
            entry = chord_index_to_entry[i]
            if entry not in seen:
                seen.append(entry)
        return [p for e in seen for p in e["parens"]]

    # Estanzas de la BD en términos de índices de palabra (para líneas vacías).
    db_lyric_word_start = []
    idx = 0
    for line in lyric_lines:
        db_lyric_word_start.append(idx)
        idx += len(re.findall(r"\S+", line))
    stanza_word_ranges = []
    for (s_start, s_end) in stanzas:
        w_start = db_lyric_word_start[s_start]
        w_end = db_lyric_word_start[s_end + 1] if s_end + 1 < len(lyric_lines) else len(db_lyric_words)
        stanza_word_ranges.append((w_start, w_end))
    stanza_of_page_lyric = []
    for li in range(len(page_lyric_lines)):
        w_start = page_lyric_ranges[li][0]
        found = None
        for si, (s_start, s_end) in enumerate(stanza_word_ranges):
            if s_start <= w_start < s_end:
                found = si
                break
        stanza_of_page_lyric.append(found)

    # 8. Reconstruir el texto.
    out = []
    if titulo_texto is not None:
        out.append(titulo_texto)
        out.append("")

    prev_stanza = None
    chord_counter = 0
    for pi, (chord_line, lyric_line) in enumerate(pairs_page):
        lr_start, lr_end = page_lyric_ranges[pi]
        lyric_text = " ".join(db_lyric_words[lr_start:lr_end])
        st = stanza_of_page_lyric[pi]
        if prev_stanza is not None and st is not None and st != prev_stanza:
            out.append("")  # línea vacía entre estrofas
        prev_stanza = st
        if chord_line is not None:
            cr_start, cr_end = page_chord_ranges[chord_counter]
            chord_counter += 1
            chord_names = db_chord_words[cr_start:cr_end]
            paren_groups = paren_groups_for_range(cr_start, cr_end)
            new_chord, errs, amb, chord_map = _mapear_chords(
                chord_names, chord_line["chords"], lyric_line["words"], lyric_text, paren_groups
            )
            errors.extend(errs)
            ambiguities.extend(amb)
            out.append(new_chord)
            out.append(lyric_text)
            pairs.append(
                {
                    "letra": lyric_text,
                    "old_chord": " ".join(chord_names),
                    "new_chord": new_chord,
                    "chords": chord_map,
                }
            )
        else:
            out.append(lyric_text)

    new_text = "\n".join(out)
    return {"new_text": new_text, "ok": not errors, "errors": errors, "ambiguities": ambiguities, "pairs": pairs}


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
    ap.add_argument("--out", type=str, default="/tmp/nuevos.json", help="Salida JSON con textos nuevos")
    ap.add_argument("--report", type=str, help="Directorio para informes HTML por canción")
    ap.add_argument("--shots", type=str, default="", help="Directorio con capturas PNG por canción (para el informe)")
    ap.add_argument("--apply", action="store_true", help="Escribir en la BD")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    songs = get_songs(conn, [int(x) for x in args.ids.split(",")] if args.ids else None)

    medidas = json.load(open(args.medidas, encoding="utf-8"))
    medidas_by_id = {m["id"]: m for m in medidas}

    results = []
    for song in songs:
        sid = song["id"]
        data = medidas_by_id.get(sid)
        if data is None or "error" in data:
            results.append({"id": sid, "titulo": song["titulo"], "ok": False, "errors": ["sin medición"], "ambiguities": [], "pairs": [], "new_text": song["letra_con_acordes"]})
            continue
        res = procesar_cancion(song["letra_con_acordes"], data, song["titulo"])
        res["id"] = sid
        res["titulo"] = song["titulo"]
        res["titulo_url"] = song["titulo_url"]
        results.append(res)
        print(f"{sid}: {song['titulo']} -> ok={res['ok']} errors={len(res['errors'])} ambig={len(res['ambiguities'])}", flush=True)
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
            l.letra for l in estructura if l.tipo in ("letra", "acordes_letra")
        )
        estructura_json = json.dumps(
            [
                {
                    "tipo": l.tipo,
                    "acordes": [{"acorde": a.acorde, "posicion": a.posicion} for a in l.acordes],
                    "letra": l.letra,
                    "texto": l.texto,
                }
                for l in estructura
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
    # (b) Tabla mapeo acorde->sílaba
    pairs_html = []
    for p in res.get("pairs", []):
        chords = "<br>".join(
            f"{html_module.escape(c['name'])} → {html_module.escape(c.get('word') or '?')} (pos {c.get('char_pos')})"
            for c in p.get("chords", [])
        )
        pairs_html.append(
            f"<tr><td>{html_module.escape(p['letra'])}</td>"
            f"<td>{html_module.escape(p['old_chord'])}</td>"
            f"<td>{chords}</td>"
            f"<td>{html_module.escape(p['new_chord'])}</td></tr>"
        )
    # (a) Texto original (acordes + letra) reconstruido a partir de los pares.
    #     Si no hay pares (la canción no fue procesable), se muestra el texto original de la BD.
    if res.get("pairs"):
        original_html = "".join(
            f"<pre>{html_module.escape(p['old_chord'])}\n{html_module.escape(p['letra'])}</pre>" for p in res.get("pairs", [])
        )
    else:
        original_html = f"<pre>{html_module.escape(res.get('new_text', ''))}</pre>"
    errors_html = "".join(f"<li>{html_module.escape(x)}</li>" for x in res.get("errors", []))
    ambiguities_html = "".join(f"<li>{html_module.escape(x)}</li>" for x in res.get("ambiguities", []))
    ok = "OK" if res.get("ok") else "⚠️ con errores"
    shot = shot_html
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
<h1>{title} — Informe de corrección de acordes</h1>
<p>Estado: {ok}</p>
<p>URL: <a href="{url}" target="_blank">{url}</a></p>
<h2>(a) Página original</h2>
{shot}
<p><em>Original (acordes sobre letra, tal cual en la BD antes de corregir):</em></p>
{original_html}
<h2>(b) Mapeo acorde→sílaba detectado</h2>
<table>
  <tr><th>Línea de letra</th><th>Acorde (original)</th><th>Mapeo acorde→sílaba</th><th>Acorde (nuevo)</th></tr>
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
