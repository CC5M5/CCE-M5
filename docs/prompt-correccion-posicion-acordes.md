# Tarea: corregir la posición de los acordes de las canciones importadas desde la web original

Repositorio: `/home/apolo/proyectos/CCE-M5-Web-Presentaciones`

## Contexto y causa raíz

- La mayoría de las canciones se importó directamente desde la web: `betaniamusic.blogspot.com` y `ccem5music.blogspot.com` (CCE Montecinto). En las páginas originales cada acorde queda justo encima de la sílaba a la que va (HTML exportado de Word, con espacios que alinean acordes y letra).
- Las páginas originales usan **fuente proporcional** (Trebuchet MS en Betania, Roboto en CCE Montecinto). La web actual renderiza los acordes con **fuente monoespaciada** (`web/src/styles/global.css`). Como el espaciado fue creado para una fuente proporcional, en la web actual los acordes caen en sílabas equivocadas.
- Además: el parser canónico (`src/parsers/acordes_parser_v3.py`) calcula las posiciones sobre la línea **con los espacios comprimidos** (`re.sub(r"\s+", " ", ...)`), por lo que las posiciones de `estructura_json` no significan nada. La renderización visual usa la línea de acordes original (con el espaciado de la fuente proporcional), que tampoco encaja en monoespaciado.

## Estado actual (verifica en el código)

- Base de datos: `data/db.sqlite3`, tabla `canciones` (campos: `id`, `titulo`, `titulo_url`, `letra_con_acordes`, `letra_sin_acordes`, `acordes_json`, `tono`, `momento_liturgico`, `fuente`, `estructura_json`, `html_visual`, `html_original`).
  - 96 canciones tienen `titulo_url`: 89 de `betaniamusic.blogspot.com`, 7 de `ccem5music.blogspot.com`. El resto son `fuente='manual'` (y la id 1 es el índice del cancionero): **no tocarlas**.
  - `html_original` guarda el HTML de cada página original (tal cual la importación).
- Estructura de las páginas originales: líneas de acordes dentro de `<span style="color: #c00000">` con `&nbsp;` para alinear; líneas de letra dentro de `<span style="mso-bidi-font-size: 10.0pt">`. Ambos dentro de `<div class="MsoNormal">`.
- `scripts/corregir_acordes_desde_origen.py` solo re-importa el texto original: no basta, porque el parser comprime espacios y el alineado proporcional sigue roto en monoespaciado.
- Web: `web/data/canciones.json` se exporta desde la BD (`scripts/export_data_for_web.py`), el sitio se construye con `npm run build` en `web/` y se sirve en el puerto 4321 (servicio `cce-m5-web.service`).
- Seed canónico: `data/seeds/db.empty.sqlite3` se sincroniza desde la BD local con `scripts/seed_sync.py --apply`.
- Playwright + Chromium disponibles en `.venv` (si el navegador falta: `.venv/bin/python -m playwright install chromium`).
- Las fuentes Trebuchet MS / Roboto **no están instaladas** en esta máquina; el navegador cae a DejaVu Sans al renderizar las páginas originales. El mapeo acorde→palabra sigue siendo fiable (los anchos relativos son similares), pero hay que verificar con capturas. Si se necesitan métricas exactas: `sudo apt install ttf-mscorefonts-installer` (Debian contrib; instala Trebuchet MS y otras fuentes Microsoft) y repetir las medidas.

## Objetivo

Para cada canción importada de la web original, determinar sobre qué sílaba queda cada acorde en la página original y corregir la posición de los acordes para que la web actual (monoespaciada) muestre cada acorde exactamente encima de la sílaba correspondiente.

## Método

1. **Medir en la página original** — para cada canción con `titulo_url` (89 Betania + 7 CCE Montecinto):
   - Renderiza la página original en Chromium headless (playwright). Carga la página viva (con su CSS real) desde `titulo_url`.
   - En la página, mide con `getBoundingClientRect` las coordenadas x de:
     - cada acorde: los nodos de texto dentro de los `<span style="color: #c00000">`;
     - cada palabra de cada línea de letra: los nodos de texto de los `<span style="mso-bidi-font-size">` (divide el texto en palabras con regex y usa un `Range` por palabra).
   - Empareja cada línea de acordes con la línea de letra inmediatamente siguiente en el orden del DOM (no por coordenadas de y).
   - Mapea cada acorde a la palabra: la palabra cuyo rango horizontal contiene el inicio del acorde; si ninguna, la palabra más cercana por centro.
2. **Reconstruir las líneas de acordes en monoespaciado**:
   - Cada acorde empieza en el índice de carácter de la palabra objetivo dentro de la línea de letra limpia.
   - Evitar solapamientos: si dos acordes caen en la misma posición, el segundo se coloca tras el primero.
   - Acorde después de la última palabra: posición al final de la línea de letra.
   - La letra no cambia: solo se reescriben las líneas de acordes (con sus espacios) dentro de `letra_con_acordes`.
3. **Fix del parser** (`src/parsers/acordes_parser_v3.py`): calcular las posiciones de los acordes sobre la línea **cruda** de acordes (con los espacios conservados), no sobre la línea comprimida, para que `estructura_json` coincida con la renderización.
4. **Actualizar la BD** (una única escritura por canción): `letra_con_acordes`, `letra_sin_acordes`, `estructura_json`, `html_visual`, `tono` (regenerados con `AcordesParser`). No tocar `html_original`, `momento_liturgico` ni los nombres de acordes.
5. **Re-exportar y reconstruir**: `python scripts/export_data_for_web.py`, `npm run build` en `web/`, reiniciar el servicio `cce-m5-web.service`.
6. **Sincronizar seed**: `python scripts/seed_sync.py --apply`.

## Revisión antes de aplicar

- Antes de escribir en la BD, genera un informe HTML por canción en `docs/correcciones_acordes/` con: (a) la página original, (b) el mapeo acorde→sílaba detectado, (c) la renderización nueva.
- Casos ambiguos (acorde entre dos palabras, dos acordes sobre la misma palabra, acorde tras el final de la línea): márcalos en el informe y no los aplicar a ciegas; son decisión humana.
- Aplica primero a un subconjunto pequeño (p. ej. 3 canciones) y verifica visualmente antes del lote completo.

## Restricciones

- No cambiar la letra (texto) ni los nombres de acordes: solo posiciones.
- No tocar canciones `fuente='manual'` ni la id 1 (índice del cancionero).
- No cambiar la CSS/fuente de renderizado (se queda monoespaciada).
- No añadir funcionalidades ni tocar otras partes del proyecto.
- Copiar `data/db.sqlite3` y `data/seeds/db.empty.sqlite3` como backup antes de aplicar.
- Las pruebas existentes deben seguir pasando (`pytest`).

## Verificación

1. `pytest` en verde.
2. Abrir al menos 5 canciones en la web local (`http://localhost:4321/cancionero/<slug>/`) y confirmar visualmente que cada acorde está sobre la sílaba correcta. Ejemplo (ALELUYA (Leonard Cohen), id 15, 1.ª estrofa): `Sol` sobre "Quiero" y `Mim` sobre "corazón"; "abrázame con tu palabra, Padre." con `Do` sobre "abrázame".
3. `scripts/seed_sync.py --check` → seed sincronizado.
4. Informe en `docs/correcciones_acordes/` generado y revisado.
