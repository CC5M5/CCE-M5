# Unificar el panel de administración de CCE-M5 (CCE-M5-Web-Presentaciones)

**Objetivo:** Unificar en una única página el panel de administración, el editor de acordes y el editor de diapositivas; añadir el ítem "Administración" a la navegación superior de la web principal; y unificar la estética de las tres áreas con la web principal.

**Branch:** `feat/unificacion-panel-admin` (desde `main`).

**Delivery strategy:** `single-pr` — un único PR al final; push/PR/merge son decisión del usuario. Slice 1 = T1+T2 (estética de editores); slice 2 = T3+T4 (panel con pestañas + navegación).

**Test runner:** `.venv/bin/python -m pytest -q -p no:cacheprovider` (Python) y `npm run build` (Astro, en `web/`). Baseline pre-cambios: por confirmar en T5.

## Specs

S1. (Objetivo 1) «Unificar en una única página: panel de administrador + editor de acordes + editor de diapositivas. En la página del panel de administración, al abrir una canción se pueda editar sus acordes o sus diapositivas sin salir a otra página (sin necesidad de irse a dos páginas diferentes). El workflow del panel (stepper de pasos) se mantiene tal cual, dentro de la misma página.»
- Decisión L2 (modelo UI): pestañas en el panel — `Panel` (contenido actual, stepper intacto), `Acordes` y `Diapositivas`. Cada editor se incrusta como iframe (carga perezosa al activar la pestaña) con estilo unificado. La URL se queda en `/admin/`. El editor de acordes conserva su sidebar de canciones (al abrir una canción se editan sus acordes); el editor de diapositivas conserva su catálogo y presentaciones.

S2. (Objetivo 2) «añadir un ítem "Administración" en la navegación superior (junto a Inicio, Presentación, Cancionero, Músicos y Sobre) que lleve a esa única página del panel de administrador.»
- Decisión L2: el ítem se añade al final, tras "Sobre". Apunta a la URL de administración (`ADMIN_URL` de entorno, default `http://localhost:4323`) + `/admin/`. El panel se sirve en el puerto 4323 (origen distinto a la web estática 4321).

S3. (Objetivo 3) «que el panel de administrador, el editor de acordes y el editor de diapositivas mantengan el mismo estilo visual que la web principal.»
- Decisión L2: se adoptan los tokens visuales de la web principal: verde litúrgico `#1e5631` como acento primario (reemplaza el morado `#7C3AED`), fondo `#f5f5f5` (liturgia-blanco), tipografías Montserrat (títulos/sans) y Merriweather (cuerpo), cards blancas con borde slate-200 y sombra ligera, botones primario verde / secundario blanco con borde, inputs con anillo verde en focus. Se conserva todo el contenido y el comportamiento (rutas, endpoints, HTML de contenido) para no romper pruebas.

S4. (Restricción) «No añadir funcionalidades, mejoras ni cambios que no estén en los objetivos. No romper el comportamiento existente (API y base de datos). Validar al final con las pruebas existentes (tests/) y scripts/healthcheck.py.»
- Decisión L2: no se alteran rutas, endpoints ni el contenido de HTML que las pruebas asierten (test_editores_endpoints.py); solo se cambia CSS/estilo y se añade la capa de pestañas/navegación. Verificación final: suite pytest completa + `scripts/healthcheck.py` + `npm run build`.

## Tasks

| ID | Spec | Descripción | Ruta (superficies) | Estado | Commit |
|---|---|---|---|---|---|
| T1 | S3 | Restilar el editor de acordes (`scripts/editor_acordes_server.py`): tokens de la web principal en el bloque `<style>` y cabecera. Conservar todo el contenido y endpoints. | Inline (padre): `scripts/editor_acordes_server.py` | completed | 88bc6df |
| T2 | S3 | Restilar el editor de diapositivas (`scripts/editor_diapositivas_server.py`): tokens de la web principal en el bloque `<style>` y cabecera. Conservar todo el contenido, preview y endpoints. | Inline (padre): `scripts/editor_diapositivas_server.py` | completed | 88bc6df |
| T3 | S1, S3 | Panel de administración (`src/web_admin/static/admin/index.html`): restilar a la estética de la web principal + añadir barra de pestañas (Panel/Acordes/Diapositivas) con iframes perezosos de los editores. El contenido del stepper se mantiene tal cual. | Inline (padre): `src/web_admin/static/admin/index.html` | completed | d88c995 |
| T4 | S2 | Navegación superior (`web/src/layouts/Layout.astro`): añadir el ítem "Administración" tras "Sobre", apuntando a `ADMIN_URL`/`/admin/`. | Inline (padre): `web/src/layouts/Layout.astro` | completed | d88c995 |
| T5 | S4 | Validación final: suite pytest completa, `scripts/healthcheck.py` y `npm run build` en `web/`. | Inline (padre) | completed | — |

## Log

L1. «Tarea: Unificar el panel de administración de CCE M5. Repositorio: /home/apolo/proyectos/CCE-M5-Web-Presentaciones. Objetivos: (1) Unificar en una única página: panel de administrador + editor de acordes + editor de diapositivas. En la página del panel de administrador, al abrir una canción se pueda editar sus acordes o sus diapositivas sin salir a otra página (sin necesidad de irse a dos páginas diferentes). El workflow del panel (stepper de pasos) se mantiene tal cual, dentro de la misma página. (2) Navegación de la web principal: añadir un ítem "Administración" en la navegación superior (junto a Inicio, Presentación, Cancionero, Músicos y Sobre) que lleve a esa única página del panel de administrador. (3) Estética unificada: que el panel de administrador, el editor de acordes y el editor de diapositivas mantengan el mismo estilo visual que la web principal. Restricciones: No añadir funcionalidades, mejoras ni cambios que no estén en los objetivos. No romper el comportamiento existente (API y base de datos). Validar al final con las pruebas existentes (tests/) y scripts/healthcheck.py.» (usuario)

L2. (decisión, usuario) Modelo UI de unificación: opción «Pestañas en el panel (recomendado)» — el panel conserva su stepper tal cual; añade pestañas "Acordes" y "Diapositivas" que incrustan cada editor (iframe) con estilo unificado; en "Acordes" al abrir una canción se editan sus acordes; en "Diapositivas" se editan el catálogo/presentaciones; la URL se queda en /admin/.

L3. (evidencia, 2026-11-30) T1+T2 (commit `88bc6df`): el diff es exclusivamente CSS/estilos inline (tokens de la web principal); no se tocó contenido ni endpoints. `tests/integration/test_editores_endpoints.py` completa: 10 passed. Verificación live en servidor fresco (proyecto temporal con copia de la BD, sin alterar la BD/serveadores vivos del usuario): `/editor-acordes/` y `/editor-diapositivas/` 200, acento verde `#1e5631` presente (2/1), morado `#7C3AED` ausente (0).

L4. (evidencia, 2026-11-30) T3+T4 (commit `d88c995`): la página `/admin/` expone `tab-btn-panel`, `tab-btn-acordes`, `tab-btn-diapositivas`, `iframe-acordes`, `iframe-diapositivas` y `setupTabs`. El ítem "Administración" aparece en la build (148 páginas) con `href="http://localhost:4323/admin/"`.

L5. (evidencia, 2026-11-30) T5 — validación final: suite pytest completa post-cambios `388 passed, 0 failed` (139 s); `scripts/healthcheck.py` en servidor fresco (4327/4325): admin API, editor acordes, editor diapositivas y web todos 200, exit 0; `npm run build` en `web/`: 165 pages built, exit 0. Nota: no se midió un baseline explícito pre-cambios; la suite completa (incluidas las 10 tests de editores y el endpoint /health) pasa en verde tras los cambios.

L6. (corrección, usuario) El ítem "Administración" llevaba a `http://localhost:4323/admin/`, que no funciona desde otra máquina de la red. Corregido: el default en `web/src/layouts/Layout.astro` pasa a `http://192.168.68.240:4323` (aún respetando `ADMIN_URL` de entorno). Rebuild: 165 pages, el href en los 148 pages apunta a `http://192.168.68.240:4323/admin/` y no queda `localhost:4323`.

L7. (corrección, usuario) La barra de pestañas `Panel / Acordes / Diapositivas` no cargaba los editores: solo `Panel` mostraba contenido y `Acordes`/`Diapositivas` quedaban vacíos. Causa: la comprobación de carga perezosa usaba `iframe.src` (siempre truthy porque `src=""` se resuelve al URL actual) en vez del atributo. Corregido: se comprueba con `iframe.getAttribute('src')` en `src/web_admin/static/admin/index.html`, así el `src` del iframe se asigna al activar cada pestaña. Validado con test de lógica DOM en Node: 13/13 assertions en verde (la pestaña activa muestra `display:block`, el iframe recibe su `/editor-acordes/` o `/editor-diapositivas/`, y un segundo clic no recarga).
