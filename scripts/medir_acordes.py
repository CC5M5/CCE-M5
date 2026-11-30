#!/usr/bin/env python3
r"""Medir posiciones de acordes y palabras en la página original.

Carga la página viva en Chromium headless y usa getBoundingClientRect + Range
para medir las coordenadas x de cada acorde y cada palabra de cada línea de
letra.

- Acordes: tokens que coinciden con el patrón de acordes (igual que el parser
  canónico). Se detectan en spans rojos (color #c00000 o #cc0000) o, cuando no
  hay spans rojos (formato con acordes y letra del mismo estilo), por línea:
  una línea se clasifica como acordes si todos sus tokens son acordes.
  Los grupos entre paréntesis (p. ej. "(Sol7 si BIS)", "(BIS)") se excluyen
  porque son marcadores de repetición, no acordes.
- Palabras de letra: tokens (\S+) del texto que no forma parte de una línea de
  acordes.
- Las líneas se detectan agrupando los fragmentos de texto por su coordenada
  vertical (y); la cabecera/título de la página se excluye.

Uso:
  .venv/bin/python scripts/medir_acordes.py --ids 15,2,12 --out /tmp/medidas.json
  .venv/bin/python scripts/medir_acordes.py --out /tmp/medidas.json   (todas)
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "db.sqlite3"

# JS que se ejecuta en la página: devuelve las líneas (acordes/letra) y sus
# coordenadas medidas con getBoundingClientRect.
MEASURE_JS = r"""
(() => {
  // Patrón de acordes: mismo conjunto que el parser canónico (acordes_parser_v3).
  // Notas ordenadas por longitud desc; extensiones de más específicas a menos.
  function buildChordRe() {
    const NOTAS = ["Do", "Re", "Mi", "Fa", "Sol", "La", "Si", "C", "D", "E", "F", "G", "A", "B"];
    const sortedNotes = NOTAS.slice().sort((a, b) => b.length - a.length);
    const EXT = ["m7M", "mM7", "maj7", "maj9", "maj11", "maj13", "M7", "7M", "m7", "m9", "m11", "m13",
                 "add9", "add11", "add13", "sus4", "sus2", "dim", "aug", "7", "9", "11", "13", "m", "M"];
    const alter = "(?:##|#|bb|b)?";
    const slashNota = "(?:" + sortedNotes.join("|") + ")" + alter;
    const patron = "(?<![A-Za-z])((?:" + sortedNotes.join("|") + ")" + alter +
                   "(?:" + EXT.join("|") + ")?(?:/" + slashNota + ")?)";
    return new RegExp(patron, "gi");
  }

  // Rect de un rango [start, end) dentro de un nodo de texto.
  function rectOfNode(node, start, end) {
    const range = document.createRange();
    range.setStart(node, start);
    range.setEnd(node, end);
    const rect = range.getBoundingClientRect();
    return { x: rect.left, width: rect.width, y: rect.top };
  }

  // Mide acordes dentro de un nodo de texto (texto y nodo dados).
  function chordsInText(node, text) {
    const parenRanges = [];
    const parenRe = /\([^)]*\)/g;
    let pm;
    while ((pm = parenRe.exec(text)) !== null) {
      parenRanges.push([pm.index, pm.index + pm[0].length]);
    }
    const chords = [];
    const chordRe = buildChordRe();
    let cm;
    while ((cm = chordRe.exec(text)) !== null) {
      const start = cm.index;
      let inParen = false;
      for (const p of parenRanges) {
        if (start >= p[0] && start < p[1]) { inParen = true; break; }
      }
      if (inParen) continue;
      const r = rectOfNode(node, start, start + cm[0].length);
      if (r) chords.push({ text: cm[1], x: r.x, width: r.width, y: r.y });
    }
    return chords;
  }

  // Mide palabras dentro de un nodo de texto (texto y nodo dados).
  function wordsInText(node, text) {
    const words = [];
    const re = /\S+/g;
    let m;
    while ((m = re.exec(text)) !== null) {
      const r = rectOfNode(node, m.index, m.index + m[0].length);
      if (r) words.push({ text: m[0], x: r.x, width: r.width, y: r.y });
    }
    return words;
  }

  // ¿Es una línea de acordes? Todos los tokens (salvo paréntesis) deben ser acordes.
  function isChordLine(line) {
    const tokens = line.match(/\S+/g) || [];
    if (tokens.length === 0) return false;
    const chordRe = buildChordRe();
    // Regex anclado para fullmatch (sin flag g para evitar el estado lastIndex).
    const fullRe = new RegExp('^' + chordRe.source + '$', 'i');
    let chordCount = 0;
    for (const tok of tokens) {
      const noParen = tok.replace(/\([^)]*\)/g, '');
      if (noParen.trim() === '') continue;
      if (fullRe.test(noParen.trim())) chordCount++;
      else return false;
    }
    return chordCount > 0;
  }

  // Bloque de nivel (div, p, h1-h6, li, ...) más cercano a un nodo.
  function nearestBlock(node) {
    const blockTags = ['DIV', 'P', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'LI', 'BLOCKQUOTE', 'TABLE', 'SECTION', 'ARTICLE'];
    let anc = node.parentNode;
    while (anc) {
      if (blockTags.includes(anc.tagName)) return anc;
      anc = anc.parentNode;
    }
    return null;
  }

  // ¿Este nodo de texto está en cabecera/título que hay que excluir?
  function shouldSkip(node) {
    let anc = node.parentNode;
    while (anc) {
      const tag = anc.tagName;
      if (tag === 'A') return true; // enlaces (escuchar / volver a lista)
      if (tag === 'H1' || tag === 'H2' || tag === 'H3' || tag === 'H4' || tag === 'H5' || tag === 'H6') return true;
      if (tag === 'SPAN' && /font-size:\s*22px/i.test(anc.getAttribute('style') || '')) return true; // título
      if (tag === 'DIV' && (anc.getAttribute('class') || '').includes('post-header')) return true;
      anc = anc.parentNode;
    }
    // El bloque cabecera (el bloque más cercano que contiene "volver a lista
    // de canciones") se excluye. Puede estar en articleBody, MsoNoSpacing u otros.
    const block = nearestBlock(node);
    if (block && /volver a lista de canciones/i.test(block.textContent || '')) {
      return true;
    }
    return false;
  }

  const root = document.querySelector('div.float-container') ||
               document.querySelector('div.post-body') ||
               document.querySelector('article') || document.querySelector('main') || document.body;

  // Colectar nodos de texto (no excluidos) con su estado "rojo" (acorde).
  const textNodes = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const n = walker.currentNode;
    if (!n.nodeValue || !n.nodeValue.trim()) continue;
    if (shouldSkip(n)) continue;
    let anc = n.parentNode, isRed = false;
    while (anc) {
      if (anc.tagName === 'SPAN' && /color:\s*#(c00000|cc0000)/i.test(anc.getAttribute('style') || '')) {
        isRed = true; break;
      }
      anc = anc.parentNode;
    }
    textNodes.push({ node: n, text: n.nodeValue, isRed });
  }

  // Segmentar por líneas (split por \n) y medir cada segmento.
  const segments = [];
  for (const tn of textNodes) {
    const parts = tn.text.split('\n');
    let idx = 0;
    for (const part of parts) {
      if (part.trim() !== '') {
        const r = rectOfNode(tn.node, idx, idx + part.length);
        if (r) segments.push({ node: tn.node, text: part, isRed: tn.isRed, x: r.x, width: r.width, y: r.y });
      }
      idx += part.length + 1;
    }
  }
  segments.sort((a, b) => (a.y - b.y) || (a.x - b.x));

  // Agrupar segmentos en líneas visuales (misma y dentro de una tolerancia).
  const visualLines = [];
  for (const s of segments) {
    let v = null;
    for (const l of visualLines) { if (Math.abs(l.y - s.y) <= 6) { v = l; break; } }
    if (!v) { v = { y: s.y, segs: [] }; visualLines.push(v); }
    v.segs.push(s);
  }

  const lines = [];
  for (const v of visualLines) {
    const redSegs = v.segs.filter(s => s.isRed);
    if (redSegs.length > 0) {
      // Línea de acordes (con spans rojos).
      const chords = [];
      redSegs.forEach(s => chords.push(...chordsInText(s.node, s.text)));
      if (chords.length > 0) lines.push({ type: 'chords', chords });
    } else {
      // Sin rojos: si TODOS los tokens son acordes -> línea de acordes (formato 2),
      // en caso contrario línea de letra.
      const fullText = v.segs.map(s => s.text).join(' ');
      if (isChordLine(fullText)) {
        const chords = [];
        v.segs.forEach(s => chords.push(...chordsInText(s.node, s.text)));
        if (chords.length > 0) lines.push({ type: 'chords', chords });
      } else {
        const words = [];
        v.segs.forEach(s => words.push(...wordsInText(s.node, s.text)));
        if (words.length > 0) lines.push({ type: 'lyrics', words });
      }
    }
  }
  return { lines, url: window.location.href };
})()
"""


def get_songs(conn, ids):
    rows = []
    if ids:
        ph = ",".join("?" * len(ids))
        cur = conn.execute(
            f"SELECT id, titulo, titulo_url FROM canciones WHERE id IN ({ph})",
            ids,
        )
    else:
        cur = conn.execute(
            "SELECT id, titulo, titulo_url FROM canciones "
            "WHERE titulo_url LIKE '%betaniamusic.blogspot.com%' "
            "OR titulo_url LIKE '%ccem5music.blogspot.com%'"
        )
    for r in cur.fetchall():
        rows.append({"id": r["id"], "titulo": r["titulo"], "titulo_url": r["titulo_url"]})
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", type=str, help="IDs separados por comas")
    ap.add_argument("--out", type=str, default="/tmp/medidas.json")
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--shots", type=str, default="", help="Directorio para capturas PNG por canción")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    songs = get_songs(conn, [int(x) for x in args.ids.split(",")] if args.ids else None)
    conn.close()

    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        for song in songs:
            url = song["titulo_url"]
            print(f"Mediendo {song['id']}: {song['titulo']} ({url})", flush=True)
            try:
                page.goto(url, timeout=30000, wait_until="networkidle")
                data = page.evaluate(MEASURE_JS)
                results.append({"id": song["id"], "titulo": song["titulo"], **data})
                if args.shots:
                    Path(args.shots).mkdir(parents=True, exist_ok=True)
                    shot = Path(args.shots) / f"cancion_{song['id']}.png"
                    page.screenshot(path=str(shot), full_page=True)
                print(
                    f"  -> {len(data['lines'])} líneas: "
                    f"{sum(1 for linea in data['lines'] if linea['type']=='chords')} acordes, "
                    f"{sum(1 for linea in data['lines'] if linea['type']=='lyrics')} letra",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"  ERROR: {exc}", flush=True)
                results.append({"id": song["id"], "titulo": song["titulo"], "error": str(exc)})
            time.sleep(args.delay)
        browser.close()

    out = Path(args.out)
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nGuardado en {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
