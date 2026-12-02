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
(title) => {
  // Patrón de acordes: mismo conjunto que el parser canónico (acordes_parser_v3).
  // Notas ordenadas por longitud desc; extensiones de más específicas a menos.
  function chordPatterns() {
    const NOTAS = ["Do", "Re", "Mi", "Fa", "Sol", "La", "Si", "C", "D", "E", "F", "G", "A", "B"];
    const sortedNotes = NOTAS.slice().sort((a, b) => b.length - a.length);
    const EXT = ["m7M", "mM7", "maj7", "maj9", "maj11", "maj13", "M7", "7M", "m7", "m9", "m11", "m13",
                 "m6", "add9", "add11", "add13", "sus4", "sus2", "dim", "aug", "7", "9", "11", "13", "6", "m", "M"];
    const alter = "(?:##|#|bb|b)?";
    const slashNota = "(?:" + sortedNotes.join("|") + ")" + alter;
    const dimAug = "(?:dim|aug)(?:7|9|11|13)?";
    const body = "(?:" + dimAug + ")|(?:" + sortedNotes.join("|") + ")" + alter +
                 "(?:" + EXT.join("|") + ")?(?:/" + slashNota + ")?" + alter;
    return {
      // Con fronteras: match de acorde completo en la línea.
      full: new RegExp("(?<![A-Za-z])(" + body + ")(?![A-Za-z])", "gi"),
      // Sin fronteras: para buscar partes de acorde dentro de un token (p. ej. "MimFa").
      plain: new RegExp("(" + body + ")", "gi"),
      // Token completo: acorde + grupo entre paréntesis opcional (para validar tokens).
      token: new RegExp("^(?:" + body + ")(?:\([^)]*\))?$", "i"),
    };
  }

  // Normalización para comparar textos (título de la canción).
  function normText(t) {
    return (t || "").toLowerCase().replace(/[^a-z0-9áéíóúüñ]/g, "");
  }

  // Rect de un rango [start, end) dentro de un nodo de texto.
  function rectOfNode(node, start, end) {
    const range = document.createRange();
    range.setStart(node, start);
    range.setEnd(node, end);
    const rect = range.getBoundingClientRect();
    return { x: rect.left, width: rect.width, y: rect.top };
  }

  // ¿Es un token de acorde válido? Un acorde completo, opcionalmente seguido de
  // un grupo entre paréntesis, y tokens unidos por guion ("Do-Fa-Do").
  function isChordToken(token) {
    const clean = token.replace(/[\.…\-]+$/, '');
    if (!clean) return false;
    const parts = clean.split('-').filter(Boolean);
    if (parts.length === 0) return false;
    for (const p of parts) {
      const stripped = p.replace(/\([^)]*\)$/, ''); // permite "Re7(Rem)"
      if (!chordPatterns().token.test(stripped)) return false;
    }
    return true;
  }

  // Divide un token de acorde en sus partes si contiene varios acordes
  // (p. ej. "Do-Fa-Do", "Re-Re7", "MimFa"). Devuelve array de
  // {name, start, end} (relativo al token) o null si el token es un solo
  // acorde (incl. anotaciones como "Fam#", "Re7(Rem)", "Lam…").
  function splitChordToken(token, plainRe) {
    const re = new RegExp(plainRe.source, "gi");
    const parts = [];
    let m;
    while ((m = re.exec(token)) !== null) {
      parts.push({ name: m[1], start: m.index, end: m.index + m[1].length });
    }
    if (parts.length === 0 || parts.length === 1) return null;
    // Verificar que las partes cubran todos los caracteres no guion del token.
    const covered = new Array(token.length).fill(false);
    for (const p of parts) {
      for (let i = p.start; i < p.end; i++) covered[i] = true;
    }
    for (let i = 0; i < token.length; i++) {
      if (!covered[i] && token[i] !== "-") return null;
    }
    // Las partes deben estar en orden y no solaparse.
    for (let i = 1; i < parts.length; i++) {
      if (parts[i].start < parts[i - 1].end) return null;
    }
    return parts;
  }

  // Mide acordes dentro de los segmentos de una línea visual. El texto completo
  // de la línea (segmentos unidos con un espacio) se usa para los rangos de
  // paréntesis; los offsets se mapean de vuelta a cada segmento. Si onlyRed es
  // true, solo se miden los segmentos rojos (los no rojos son la etiqueta de
  // sección de la línea).
  // El nombre del acorde es el token completo (sin espacios) que contiene el
  // match: así se conservan nombres como "Fam#", "Lam6" o "dim" tal cual aparecen
  // en la página (el regex solo consume la parte reconocida como acorde).
  function chordsInSegments(segs, fullText, onlyRed) {
    const parenRanges = [];
    const parenRe = /\([^)]*\)/g;
    let pm;
    while ((pm = parenRe.exec(fullText)) !== null) {
      parenRanges.push([pm.index, pm.index + pm[0].length]);
    }
    // Se busca con el patrón plano (sin fronteras): la clasificación previa de la
    // línea ya garantiza que el texto solo contiene acordes; la extensión al
    // token completo + splitChordToken manejan las fronteras reales.
    const chordRe = chordPatterns().plain;
    const chords = [];
    const parenGroups = [];
    let offset = 0;
    let gid = 0;
    for (const s of segs) {
      const start = offset;
      offset += s.text.length + 1; // fullText se construye uniendo con un espacio
      chordRe.lastIndex = 0; // resetear el estado del regex por segmento
      let lastTokenEnd = 0; // por segmento: evita re-processar tokens ya procesados
      // Si la línea tiene spans rojos, solo los acordes (rojos) se miden; el texto
      // no rojo es la etiqueta de sección ("intro:", "En canon:").
      if (onlyRed && !s.isRed) continue;
      let cm;
      while ((cm = chordRe.exec(s.text)) !== null) {
        if (cm.index < lastTokenEnd) continue; // pertenece a un token ya procesado
        const startAbs = start + cm.index;
        let inParen = false;
        for (const p of parenRanges) {
          if (startAbs >= p[0] && startAbs < p[1]) { inParen = true; break; }
        }
        if (inParen) continue;
        // Extender al token completo (sin espacios) para conservar el nombre
        // del acorde tal como aparece en la página.
        let tStart = cm.index;
        while (tStart > 0 && !/\s/.test(s.text[tStart - 1])) tStart--;
        let tEnd = cm.index + cm[0].length;
        while (tEnd < s.text.length && !/\s/.test(s.text[tEnd])) tEnd++;
        const token = s.text.slice(tStart, tEnd);
        // Descartar tokens que no son acordes (p. ej. "En" o "canon:" de una
        // etiqueta de sección escrita en rojo).
        if (!isChordToken(token)) continue;
        const parts = splitChordToken(token, chordPatterns().plain);
        const entries = parts || [{ name: token, start: 0, end: token.length }];
        // Rect del token completo (para detectar grupos adjuntos, p. ej. "Re7(Rem)").
        const rToken = rectOfNode(s.node, s.nodeStart + tStart, s.nodeStart + tEnd);
        for (const e of entries) {
          const r = rectOfNode(s.node, s.nodeStart + tStart + e.start, s.nodeStart + tStart + e.end);
          if (r) {
            chords.push({
              text: e.name,
              token,
              gid: gid,
              x: r.x,
              width: r.width,
              y: r.y,
              tx: rToken ? rToken.x : r.x,
              tw: rToken ? rToken.width : r.width,
            });
          }
        }
        lastTokenEnd = tEnd;
        gid++;
      }
    }
    // Grupos entre paréntesis con posición (para reinsertarlos en la línea
    // reconstruida). Se toma el rect de la porción del primer segmento si el
    // grupo cruza varios nodos de texto.
    for (const p of parenRanges) {
      let off = 0;
      for (const s of segs) {
        const segStart = off;
        const segEnd = off + s.text.length;
        if (p[0] >= segStart && p[0] < segEnd) {
          const relStart = p[0] - segStart;
          const relEnd = Math.min(p[1] - segStart, segEnd - segStart);
          const r = rectOfNode(s.node, s.nodeStart + relStart, s.nodeStart + relEnd);
          if (r) parenGroups.push({ text: fullText.slice(p[0], p[1]), x: r.x, width: r.width, y: r.y });
          break;
        }
        off = segEnd + 1;
      }
    }
    return { chords, parenGroups };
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
    // Quitar los grupos entre paréntesis (marcadores de repetición) del texto
    // completo de la línea antes de tokenizar.
    const noParen = line.replace(/\([^)]*\)/g, ' ');
    const tokens = noParen.match(/\S+/g) || [];
    if (tokens.length === 0) return false;
    const fullRe = new RegExp('^' + chordPatterns().full.source + '$', 'i');
    let chordCount = 0;
    for (const tok of tokens) {
      // Quitar puntuación final (p. ej. "Lam…", "Fa...").
      const clean = tok.replace(/[….-]+$/, '');
      if (!clean) continue;
      // Tokens como "Do-Fa-Do" o "Re-Re7" son varios acordes unidos por guion.
      const parts = clean.split('-').filter(Boolean);
      if (parts.length === 0) return false;
      for (const p of parts) {
        if (!fullRe.test(p)) return false;
      }
      chordCount++;
    }
    return chordCount > 0;
  }

  // Bloque de nivel (div, p, pre, h1-h6, li, ...) más cercano a un nodo.
  function nearestBlock(node) {
    const blockTags = ['DIV', 'P', 'PRE', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'LI', 'BLOCKQUOTE', 'TABLE', 'SECTION', 'ARTICLE'];
    let anc = node.parentNode;
    while (anc) {
      if (blockTags.includes(anc.tagName)) return anc;
      anc = anc.parentNode;
    }
    return null;
  }

  // ¿Este nodo de texto está en cabecera/título que hay que excluir?
  // - Enlaces con href (escuchar / volver a lista) se excluyen. Los enlaces sin
  //   href son acordes enlazados (plantilla ccem5music): se conservan.
  // - Títulos: h1-h6 con clase post-title/entry-title, span de 22px, post-header,
  //   o cualquier encabezado cuyo texto sea el título de la canción. (Algunas
  //   páginas usan <h1> para las líneas de la canción; solo se excluye el
  //   encabezado que coincide con el título.)
  // El resto del contenido (MsoNormal, MsoNoSpacing, pre, h1, spans sueltos)
  // se conserva; los restos de cabecera que no están en <a> (p. ej. el "/")
  // se filtran al reconstruir.
  function shouldSkip(node) {
    let anc = node.parentNode;
    while (anc) {
      const tag = anc.tagName;
      if (tag === 'A') {
        if (anc.getAttribute('href')) return true;
      }
      if (tag === 'H1' || tag === 'H2' || tag === 'H3' || tag === 'H4' || tag === 'H5' || tag === 'H6') {
        const cls = anc.getAttribute('class') || '';
        if (/post-title|entry-title/.test(cls)) return true;
        const txt = (anc.textContent || '').trim();
        if (txt && normText(txt) === normText(title)) return true;
      }
      if (tag === 'SPAN' && /font-size:\s*22px/i.test(anc.getAttribute('style') || '')) return true; // título
      if (tag === 'DIV' && (anc.getAttribute('class') || '').includes('post-header')) return true;
      anc = anc.parentNode;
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
  // nodeStart guarda el offset del segmento dentro del nodo de texto original,
  // necesario para calcular rectos cuando el nodo tiene varias líneas.
  const segments = [];
  for (const tn of textNodes) {
    const parts = tn.text.split('\n');
    let idx = 0;
    for (const part of parts) {
      if (part.trim() !== '') {
        const r = rectOfNode(tn.node, idx, idx + part.length);
        if (r) segments.push({ node: tn.node, text: part, isRed: tn.isRed, x: r.x, width: r.width, y: r.y, nodeStart: idx });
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
    const fullText = v.segs.map(s => s.text).join(' ');
    const redSegs = v.segs.filter(s => s.isRed);
    if (redSegs.length > 0 || isChordLine(fullText)) {
      // Línea de acordes (con spans rojos, o todos los tokens son acordes).
      const { chords, parenGroups } = chordsInSegments(v.segs, fullText, redSegs.length > 0);
      if (chords.length > 0 || parenGroups.length > 0) {
        const nonRedText = v.segs.filter(s => !s.isRed).map(s => s.text).join(' ').trim();
        // El texto no rojo en una línea de acordes es una etiqueta de sección
        // ("intro:", "En canon:") si no es ella misma acordes.
        const section = nonRedText && !isChordLine(nonRedText) ? nonRedText : null;
        lines.push({ type: 'chords', chords, section, parenGroups });
      }
    } else {
      // Sin rojos y no todos los tokens son acordes: línea de letra.
      const words = [];
      v.segs.forEach(s => words.push(...wordsInText(s.node, s.text)));
      if (words.length > 0) lines.push({ type: 'lyrics', words });
    }
  }
  return { lines, url: window.location.href };
}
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
                data = page.evaluate(MEASURE_JS, song["titulo"])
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
