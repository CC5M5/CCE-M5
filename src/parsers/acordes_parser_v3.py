#!/usr/bin/env python3
"""
Parser de acordes con posicionamiento exacto para el Cancionero Escolapio.

Modelo de datos:
- El cancionero representa los acordes en una línea superior y la letra en
  una línea inferior, alineadas por caracteres.
- Cada acorde se ancla a una posición (índice de carácter) dentro de la
  línea de letra asociada.

El parser recorre el texto identificando:
- Líneas de acordes (contienen únicamente tokens reconocidos como acordes).
- Líneas de letra (cualquier otro texto).
- Cuando una línea de acordes va seguida de una línea de letra, se emparejan
  y se calculan las posiciones exactas de cada acorde sobre la letra.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Utilidades de limpieza de texto
# ---------------------------------------------------------------------------

# Líneas de metadatos / navegación del blogspot del Cancionero CCE.
# Se procesan sobre texto sin etiquetas HTML y con espacios normalizados.
_METADATA_RES = [
    re.compile(r"^\s*escuchar\s*$", re.IGNORECASE),
    re.compile(r"^\s*volver\s+a\s+lista\s+de\s+canciones\s*$", re.IGNORECASE),
    re.compile(r"^\s*volver\s+a\s+lista\s*$", re.IGNORECASE),
    re.compile(r"^\s*volver\s+lista\s+de\s+canciones\s*$", re.IGNORECASE),
    re.compile(r"^\s*volver\s+lista\s*$", re.IGNORECASE),
    re.compile(r"^\s*version\s+en\s+\w+\s*$", re.IGNORECASE),
    re.compile(r"^\s*version\s+en\s*$", re.IGNORECASE),
    re.compile(r"^\s*/+\s*$"),
]

# Etiquetas HTML con sus atributos (ej. <br />, <strong>, <a href="...">).
_HTML_TAG_RE = re.compile(r"<[^>]+>", re.IGNORECASE)

# Líneas que solo contienen espacios y paréntesis/asteriscos de repetición.
_LINEA_ACORDE_VACIA_RE = re.compile(r"^\s*[\(\)\[\]\*]*\s*$")


def limpiar_texto_cancion(texto: str) -> str:
    """
    Devuelve el texto de la canción sin etiquetas HTML ni líneas de metadatos
    del blogspot (escuchar, volver a lista de canciones, Version en ..., /).

    Conserva el resto del texto, incluyendo los espacios usados para posicionar
    acordes.  Los espacios no rompibles se normalizan a espacios normales para
    que el ancho de carácter sea predecible al renderizar en fuentes
    monoespaciadas.
    """
    lineas: list[str] = []
    for linea in texto.splitlines():
        # Quitar etiquetas HTML (atributos incluidos) dejando su contenido.
        linea = _HTML_TAG_RE.sub("", linea)
        # Normalizar NBSP y espacios múltiples a un único espacio; esto evita
        # desplazamientos en fuentes monoespaciadas y limpia líneas de metadatos
        # que quedan con palabras unidas tras quitar etiquetas HTML.
        linea = linea.replace("\u00a0", " ")
        linea = re.sub(r"\s+", " ", linea).strip()
        # Descartar líneas que sean únicamente metadatos de navegación.
        if any(r.fullmatch(linea) for r in _METADATA_RES):
            continue
        lineas.append(linea)
    return "\n".join(lineas)


def limpiar_texto_preservando_espacios(texto: str) -> str:
    """
    Limpia etiquetas HTML y líneas de metadatos del blogspot, pero conserva
    los espacios múltiples y saltos de línea usados para posicionar acordes.

    Útil para generar la visualización HTML con fuente monoespaciada.
    """
    lineas: list[str] = []
    for linea in texto.splitlines():
        # Quitar etiquetas HTML.
        linea = _HTML_TAG_RE.sub("", linea)
        # Normalizar NBSP a espacio normal, pero conservar múltiples espacios.
        linea = linea.replace("\u00a0", " ")
        # Descartar líneas que sean únicamente metadatos de navegación.
        linea_strip = linea.strip()
        if any(r.fullmatch(linea_strip) for r in _METADATA_RES):
            continue
        lineas.append(linea.rstrip())
    return "\n".join(lineas)


# ---------------------------------------------------------------------------
# Modelo de datos
# ---------------------------------------------------------------------------


@dataclass
class AcordePosicionado:
    """Un acorde con su posición de inicio (índice de carácter)."""

    acorde: str
    posicion: int

    def __post_init__(self):
        if self.posicion < 0:
            raise ValueError("La posición de un acorde no puede ser negativa")


@dataclass
class LineaCancion:
    """Bloque de canción: opcionalmente una línea de acordes y su letra."""

    tipo: str  # 'acordes_letra', 'letra', 'acordes', 'vacía', 'sección'
    acordes: list[AcordePosicionado] = field(default_factory=list)
    letra: str = ""
    texto: str = ""  # Para líneas de metadatos/sección
    acordes_raw: str = ""  # Línea de acordes original con espacios de posicionamiento


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class AcordesParser:
    """
    Parser robusto de líneas de acordes para cancioneros.

    Características:
    - Soporta notación española (Do, Re, Mi, Fa, Sol, La, Si) e inglesa (C, D, E, F, G, A, B).
    - Soporta sostenidos (#), bemoles (b) y dobles alteraciones.
    - Soporta extensiones: m, 7, m7, M, maj7, sus4, sus2, dim, aug, add9, 9, 11, 13.
    - Soporta slash chords (Do/Sol, C/E).
    - Evita falsos positivos con palabras comunes como "LA", "MI", "UN", etc.
    - Empareja líneas de acordes con la siguiente línea de letra.
    - Preserva el texto de la letra sin modificarlo.
    """

    # Patrón de acordes compilado una sola vez por clase.
    # El grupo de captura principal es el acorde completo.
    _PATRON_ACORDES: re.Pattern[str] | None = None

    # Notas base reconocidas.
    NOTAS_ESPANOLAS = ("Do", "Re", "Mi", "Fa", "Sol", "La", "Si")
    NOTAS_INGLESAS = ("C", "D", "E", "F", "G", "A", "B")

    # Extensiones permitidas, ordenadas de más específicas a menos para evitar
    # que "m7" se consuma como "m" + "7".
    EXTENSIONES = (
        r"m7M",
        r"mM7",
        r"maj7",
        r"maj9",
        r"maj11",
        r"maj13",
        r"M7",
        r"7M",
        r"m7",
        r"m9",
        r"m11",
        r"m13",
        r"m6",
        r"add9",
        r"add11",
        r"add13",
        r"sus4",
        r"sus2",
        r"dim",
        r"aug",
        r"7",
        r"9",
        r"11",
        r"13",
        r"6",
        r"m",
        r"M",
    )

    @classmethod
    def _compilar_patron(cls) -> re.Pattern[str]:
        if cls._PATRON_ACORDES is not None:
            return cls._PATRON_ACORDES

        # Notas base: Sol debe ir antes de Do/Re/... para no matchear 'Sol' como 'Sol' (bien),
        # pero 'Sol' contiene 'So' que no es nota. No hay problema con Do/Re... salvo 'La'.
        # Ordenamos por longitud descendente para evitar que 'La' mateche antes que nada.
        notas = sorted(cls.NOTAS_ESPANOLAS + cls.NOTAS_INGLESAS, key=len, reverse=True)
        notas_patron = "|".join(re.escape(n) for n in notas)
        extensiones_patron = "|".join(re.escape(e) for e in cls.EXTENSIONES)

        # Alteraciones opcionales: ## y bb DEBEN ir antes que # y b para que
        # el motor regex las consuma como unidad y no deje colgado un #/b.
        # Slash chord opcional: / + nota base (con alteraciones opcionales).
        alteracion = r"(?:##|#|bb|b)?"
        slash_nota = rf"(?:{notas_patron}){alteracion}"

        # Nombres de acorde autónomos (dim, aug), opcionalmente con 7/9/11/13.
        dim_aug = r"(?:dim|aug)(?:7|9|11|13)?"

        # Fronteras:
        # - (?<![A-Za-z]) : no precedido por una letra (evita 'PalAB' matchee 'AB').
        # - (?![A-Za-z])  : no seguido por una letra (permite #, /, números, etc.).
        # Esto es más robusto que \b porque # y / no son caracteres de palabra.
        # La alteración final cubre nombres como "Fam#" o "Dom#" (alteración
        # tras la extensión).
        patron = rf"(?<![A-Za-z])((?:{dim_aug})|(?:{notas_patron}){alteracion}(?:{extensiones_patron})?(?:{alteracion})?(?:/{slash_nota})?)(?![A-Za-z])"
        cls._PATRON_ACORDES = re.compile(patron, re.IGNORECASE)
        return cls._PATRON_ACORDES

    def __init__(self, umbral_palabra: int = 3):
        self.umbral_palabra = umbral_palabra
        self._patron = self._compilar_patron()

    # ------------------------------------------------------------------
    # Utilidades
    # ------------------------------------------------------------------

    def es_linea_de_acordes(self, linea: str) -> bool:
        """
        Decide si una línea es puramente una línea de acordes.

        Criterios:
        - No está vacía.
        - Cada token no vacío coincide con un acorde válido o es un indicador
          de repetición entre paréntesis (BIS, x2, etc.).
        - No contiene signos de puntuación que indiquen letra (como ?, !, .).
        """
        if not linea or not linea.strip():
            return False

        # Descartar líneas con signos de puntuación típicos de letra.
        # Se permite ':' cuando va seguido de una etiqueta de sección (Intro:, Estribillo:...) 
        # seguida de acordes. El ':' solo en etiquetas de sección no invalida la línea.
        # Los puntos finales de la línea (p. ej. "Do Fa Do Fa...", "Lam…" o "Re La….")
        # no invalidan; un punto simple ("Do Re Mi.") sí la descarta.
        if re.search(r"[.!?;]", re.sub(r"(?:[.]{2,}|…(?:\.|…)?)\s*$", "", linea)):
            return False

        # Si hay ':' verificar que sea de etiqueta de sección seguida de acordes.
        # Los ':' dentro de grupos entre paréntesis (p. ej. "(2ª: Sol La Re)")
        # no son etiquetas de sección: se excluyen de esta comprobación y se
        # validan en el recorrido de tokens.
        texto_sin_parens = re.sub(r"\([^)]*\)", " ", linea)
        if ":" in texto_sin_parens:
            parte_etiqueta, _, resto = texto_sin_parens.partition(":")
            if not re.fullmatch(
                r"(?i)\s*(intro|estribillo|estrofa|puente|pre-coro|precoro|final|outro|solo|interludio)\s*\d*\s*",
                parte_etiqueta,
            ):
                return False
            if not resto.strip():
                return False
            # Reevaluar solo la parte de acordes (los grupos entre paréntesis se
            # validan en el recorrido de tokens).
            return self.es_linea_de_acordes(resto.strip())

        # Líneas como [Intro] Do Fa Sol: la etiqueta entre corchetes es una sección
        # que va en su propia línea; si aparece junto a acordes, la tratamos como
        # línea de acordes ignorando la etiqueta.
        if linea.strip().startswith("[") and "]" in linea:
            _, _, resto = linea.partition("]")
            if resto.strip():
                return self.es_linea_de_acordes(resto.strip())

        # Líneas como [Intro] Do Fa Sol: la etiqueta entre corchetes es una sección
        # que va en su propia línea; si aparece junto a acordes, la tratamos como
        # línea de acordes ignorando la etiqueta.
        if linea.strip().startswith("[") and "]" in linea:
            _, _, resto = linea.partition("]")
            if resto.strip():
                return self.es_linea_de_acordes(resto.strip())

        # Descartar líneas que solo contienen espacios y paréntesis/asteriscos
        # de repetición; sin acordes reales no es una línea de acordes.
        if _LINEA_ACORDE_VACIA_RE.fullmatch(linea):
            return False

        # Partir en tokens teniendo en cuenta paréntesis de repetición como (Sol7 si BIS)
        # Conservamos los paréntesis como delimitadores para tratarlos por separado.
        tokens = re.findall(r"\([^)]*\)|[^\s()]+", linea)
        if not tokens:
            return False

        # Necesitamos al menos un acorde real; si solo hay indicadores de repetición,
        # no es una línea de acordes.
        hay_acorde = False
        for token in tokens:
            token_limpio = token.strip("()[]")
            if not token_limpio:
                continue
            # Grupo entre paréntesis: marcador de repetición ("(BIS)", "(x3)",
            # "(2)") o acordes alternativos ("(E7 Am)", "(2ª: Sol La Re)",
            # "(Sol Re x4)"). Se valida por separado porque el contenido puede
            # mezclar acordes y marcadores.
            if token.startswith("(") and token.endswith(")"):
                if not self._es_grupo_parentes_valido(token_limpio):
                    return False
                if self._grupo_parentes_con_acordes(token_limpio):
                    hay_acorde = True
                continue
            # Indicadores de repetición en tokens sueltos (BIS, x2, x3, ...)
            if re.search(r"(?i)\b(bis|x\d+|\*|\d+\s*veces?|repetir)\b", token_limpio):
                continue
            # Quitar puntuación final (p. ej. "Lam…", "Fa...") y tratar los
            # tokens unidos por guion como varios acordes (p. ej. "Do-Fa-Do",
            # "Re-Re7").
            token_limpio = token_limpio.rstrip("….-")
            if not token_limpio:
                continue
            if "-" in token_limpio:
                partes = [p for p in token_limpio.split("-") if p]
                if not partes or not all(self._patron.fullmatch(p) for p in partes):
                    return False
            elif not self._patron.fullmatch(token_limpio):
                return False
            hay_acorde = True

        return hay_acorde

    def _palabra_grupo_parentes(self, palabra: str):
        """Clasifica una palabra dentro de un grupo entre paréntesis.

        Devuelve 'marcador' (BIS, x3, 2, 2ª, vez, repetir), 'acorde' o None si
        no es ni lo uno ni lo otro.
        """
        p = palabra.strip(":-").rstrip("….-")
        if not p:
            return None
        if re.search(r"(?i)\b(bis|x\d+|\*|\d+\s*veces?|vez|repetir)\b", p):
            return "marcador"
        if re.fullmatch(r"\d+\s*[ª#]?", p, re.IGNORECASE):
            return "marcador"
        if "-" in p:
            partes = [x for x in p.split("-") if x]
            if partes and all(self._patron.fullmatch(x) for x in partes):
                return "acorde"
            return None
        if self._patron.fullmatch(p):
            return "acorde"
        return None

    def _es_grupo_parentes_valido(self, contenido: str) -> bool:
        """¿Es un grupo entre paréntesis válido en una línea de acordes?

        Debe contener únicamente marcadores de repetición y/o acordes válidos:
        "(BIS)", "(x3)", "(2)", "(E7 Am)", "(2ª: Sol La Re)", "(Sol Re x4)".
        """
        palabras = re.findall(r"[^\s]+", contenido.strip().rstrip("….-"))
        if not palabras:
            return False
        return all(self._palabra_grupo_parentes(p) is not None for p in palabras)

    def _grupo_parentes_con_acordes(self, contenido: str) -> bool:
        """¿El grupo entre paréntesis contiene al menos un acorde válido?"""
        palabras = re.findall(r"[^\s]+", contenido.strip().rstrip("….-"))
        return any(self._palabra_grupo_parentes(p) == "acorde" for p in palabras)

    def extraer_acordes_de_linea(self, linea: str) -> list[AcordePosicionado]:
        """Extrae acordes de una línea junto con su posición de inicio."""
        acordes: list[AcordePosicionado] = []
        for match in self._patron.finditer(linea):
            acordes.append(
                AcordePosicionado(
                    acorde=match.group(1),
                    posicion=match.start(1),
                )
            )
        return acordes

    def normalizar_acorde(self, acorde: str) -> str:
        """Normaliza la capitalización del acorde ( primera letra mayúscula )."""
        if not acorde:
            return acorde
        return acorde[0].upper() + acorde[1:].lower()

    # ------------------------------------------------------------------
    # Parseo principal
    # ------------------------------------------------------------------

    def parsear_cancion_completa(self, texto: str) -> list[LineaCancion]:
        """
        Parsea el texto completo de una canción.

        Empareja líneas de acordes con la siguiente línea de letra.
        Si una línea de acordes no va seguida de letra, se emite como línea
        de acordes suelta.

        El texto se limpia previamente de etiquetas HTML y líneas de metadatos
        del blogspot para que la letra resultante sea apta para vista PDF.
        """
        texto_limpio = limpiar_texto_cancion(texto)
        texto_preservado = limpiar_texto_preservando_espacios(texto)
        lineas_limpias = texto_limpio.splitlines()
        lineas_originales = texto_preservado.splitlines()

        # Emparejar líneas limpias con originales por índice (después de eliminar metadatos).
        # limpiar_texto_cancion y limpiar_texto_preservando_espacios eliminan las mismas líneas,
        # por lo que los índices coinciden.
        resultado: list[LineaCancion] = []
        i = 0
        n = len(lineas_limpias)

        while i < n:
            linea = lineas_limpias[i]
            linea_raw = lineas_originales[i] if i < len(lineas_originales) else linea

            if not linea.strip():
                resultado.append(LineaCancion(tipo="vacía"))
                i += 1
                continue

            # Secciones como [Estribillo]
            if linea.strip().startswith("[") and linea.strip().endswith("]"):
                resultado.append(LineaCancion(tipo="sección", texto=linea.strip()))
                i += 1
                continue

            if self.es_linea_de_acordes(linea):
                # Las posiciones se calculan sobre la línea cruda (con los
                # espacios de posicionamiento), no sobre la línea comprimida,
                # para que coincidan con el renderizado monoespaciado.
                acordes = self.extraer_acordes_de_linea(linea_raw)

                # Líneas de acordes vacías o con solo paréntesis no aportan
                # nada visual; las omitimos para no generar líneas en blanco.
                if not acordes:
                    i += 1
                    continue

                # Si la línea empieza con etiqueta de sección seguida de ':',
                # emitir la etiqueta como bloque de sección y luego la línea de acordes.
                etiqueta_seccion = None
                if ":" in linea:
                    parte_etiqueta, _, _ = linea.partition(":")
                    if re.fullmatch(
                        r"(?i)\s*(intro|estribillo|estrofa|puente|pre-coro|precoro|final|outro|solo|interludio)\s*\d*\s*",
                        parte_etiqueta,
                    ):
                        etiqueta_seccion = parte_etiqueta.strip()

                if etiqueta_seccion:
                    resultado.append(LineaCancion(tipo="sección", texto=etiqueta_seccion))

                # Mira si la siguiente línea es letra.
                siguiente = lineas_limpias[i + 1] if i + 1 < n else None
                if (
                    siguiente is not None
                    and not self.es_linea_de_acordes(siguiente)
                    and siguiente.strip()
                ):
                    # Emparejar acordes + letra.
                    resultado.append(
                        LineaCancion(
                            tipo="acordes_letra",
                            acordes=acordes,
                            letra=siguiente,
                            acordes_raw=linea_raw,
                        )
                    )
                    i += 2
                else:
                    # Línea de acordes sin letra asociada.
                    resultado.append(
                        LineaCancion(
                            tipo="acordes",
                            acordes=acordes,
                            acordes_raw=linea_raw,
                        )
                    )
                    i += 1
            else:
                # Línea de letra suelta (sin acordes encima).
                resultado.append(LineaCancion(tipo="letra", letra=linea))
                i += 1

        return resultado

    def detectar_tono(self, estructura: list[LineaCancion]) -> str:
        """
        Detecta el acorde más frecuente como aproximación de tono.

        Nota: esto devuelve el acorde más repetido, no necesariamente la
        tónica. Para una detección musical real se necesitaría análisis
        funcional (tónica/dominante).
        """
        from collections import Counter

        contador: Counter[str] = Counter()
        for linea in estructura:
            for acorde_info in linea.acordes:
                contador[self.normalizar_acorde(acorde_info.acorde)] += 1

        if not contador:
            return "No detectado"
        return contador.most_common(1)[0][0]

    # ------------------------------------------------------------------
    # Generación HTML
    # ------------------------------------------------------------------

    def generar_html_visual(self, estructura: list[LineaCancion]) -> str:
        """
        Genera HTML donde los acordes aparecen encima de la letra,
        manteniendo la posición exacta mediante fuente monoespaciada y
        posicionamiento relativo en unidades 'ch'.
        """
        lineas_html: list[str] = []
        lineas_html.append('<div class="cancion-con-acordes">')

        # Heurística: detectar estribillo por cambio a MAYÚSCULAS.
        # Si encontramos una línea de letra completamente en mayúsculas (salvo
        # acentos, Ñ, Ç, signos) y la anterior estaba en minúsculas/mezcla,
        # consideramos que empieza el estribillo. Vuelve a normal al bajar.
        ultima_letra_mayuscula: bool | None = None
        en_estribillo = False

        for _idx, linea in enumerate(estructura):
            if linea.tipo == "vacía":
                lineas_html.append('<div class="linea-vacia"></div>')
                continue

            if linea.tipo == "sección":
                escapado = html.escape(linea.texto)
                lineas_html.append(f'<div class="seccion">{escapado}</div>')
                en_estribillo = re.search(r"(?i)estribillo|estrofa", linea.texto or "") is not None
                continue

            if linea.tipo in ("letra", "acordes_letra"):
                texto = linea.letra if linea.tipo == "letra" else linea.letra
                es_mayuscula = self._es_texto_mayuscula(texto)

                # Cambio a mayúsculas después de línea no mayúscula = estribillo
                if es_mayuscula and ultima_letra_mayuscula is False:
                    en_estribillo = True
                # Cambio a minúsculas después de mayúsculas = fin estribillo
                elif not es_mayuscula and ultima_letra_mayuscula is True:
                    en_estribillo = False

                if es_mayuscula is not None:
                    ultima_letra_mayuscula = es_mayuscula

                if linea.tipo == "letra":
                    escapado = self._renderizar_texto_con_formato(texto, negrita=en_estribillo)
                    lineas_html.append(f'<div class="letra-solo">{escapado}</div>')
                else:
                    lineas_html.append('<div class="bloque-acordes-letra">')
                    acordes_raw = linea.acordes_raw or ""
                    ancho_acordes = len(acordes_raw.rstrip())
                    letra_padded = texto.ljust(ancho_acordes)

                    def _envolver_acorde_en_raw(match: re.Match) -> str:
                        acorde = match.group(1)
                        acorde_esc = html.escape(self.normalizar_acorde(acorde))
                        return f'<span class="acorde">{acorde_esc}</span>'

                    linea_acordes_html = self._patron.sub(_envolver_acorde_en_raw, acordes_raw)
                    lineas_html.append(f'  <div class="linea-acordes">{linea_acordes_html}</div>')
                    lineas_html.append(
                        f'  <div class="linea-letra">{self._renderizar_texto_con_formato(letra_padded, negrita=en_estribillo)}</div>'
                    )
                    lineas_html.append("</div>")
                continue

            if linea.tipo == "acordes":
                acordes_html = " ".join(
                    html.escape(self.normalizar_acorde(a.acorde)) for a in linea.acordes
                )
                lineas_html.append(f'<div class="linea-acordes-suelta">{acordes_html}</div>')
                continue

        lineas_html.append("</div>")
        return "\n".join(lineas_html)

    def _es_texto_mayuscula(self, texto: str) -> bool | None:
        """
        Devuelve True si el texto es mayormente mayúsculas (letras), False si
        tiene letras minúsculas, None si no tiene letras.
        """
        if not texto or not texto.strip():
            return None
        letras = re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñÇç]", texto)
        if not letras:
            return None
        mayusculas = sum(1 for c in letras if c.isupper())
        return mayusculas / len(letras) >= 0.85

    def _renderizar_texto_con_formato(self, texto: str, negrita: bool = False) -> str:
        """
        Escapa HTML y aplica formato:
        - **texto** -> <strong>texto</strong>
        - Si negrita=True, envuelve todo el texto en <strong>.
        """
        if not texto:
            return ""
        partes: list[str] = []
        i = 0
        n = len(texto)
        while i < n:
            if texto.startswith("**", i):
                fin = texto.find("**", i + 2)
                if fin == -1:
                    partes.append(html.escape(texto[i]))
                    i += 1
                else:
                    contenido = texto[i + 2 : fin]
                    partes.append(f"<strong>{html.escape(contenido)}</strong>")
                    i = fin + 2
            else:
                siguiente = texto.find("**", i)
                if siguiente == -1:
                    partes.append(html.escape(texto[i:]))
                    break
                partes.append(html.escape(texto[i:siguiente]))
                i = siguiente
        resultado = "".join(partes)
        if negrita:
            resultado = f"<strong>{resultado}</strong>"
        return resultado

    def generar_html_completo(self, estructura: list[LineaCancion]) -> str:
        """Genera un documento HTML completo con CSS para visualización exacta."""
        body = self.generar_html_visual(estructura)
        return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<title>Canción con acordes</title>
<style>
.cancion-con-acordes {{
    font-family: "Courier New", Courier, monospace;
    line-height: 1.6;
    white-space: pre;
}}
.bloque-acordes-letra {{
    position: relative;
    margin-bottom: 0.2em;
}}
.linea-acordes {{
    position: relative;
    height: 1.2em;
}}
.acorde {{
    position: absolute;
    top: 0;
    color: #c0392b;
    font-weight: bold;
}}
.linea-letra {{
    color: #2c3e50;
}}
.seccion {{
    font-weight: bold;
    margin-top: 1em;
    color: #2980b9;
}}
</style>
</head>
<body>
{body}
</body>
</html>"""


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_posicionamiento_exacto():
    texto_ejemplo = """PREPARAD EL CAMINO
escuchar

SOL   Lam        Sim                 DO          RE7
PREPARAD EL CAMINO AL SEÑOR
SOL            Lam            Sim        DO   RE7   SOL
Y ESCUCHAD LA PALABRA DE DIOS.(Bis)
SOL Mim
Voz que clama en el desierto:"""

    parser = AcordesParser()
    estructura = parser.parsear_cancion_completa(texto_ejemplo)

    # 1. No debe detectar la palabra "LA" como acorde.
    for linea in estructura:
        for acorde in linea.acordes:
            assert acorde.acorde.upper() != "LA", f"Falso positivo: {acorde.acorde} en letra"

    # 2. La letra debe conservarse exacta.
    letras = [linea.letra for linea in estructura if linea.tipo == "acordes_letra"]
    assert "Y ESCUCHAD LA PALABRA DE DIOS.(Bis)" in letras, f"Letra corrompida: {letras}"

    # 3. Posiciones sobre letra (no negativas).
    for linea in estructura:
        if linea.tipo == "acordes_letra":
            for acorde in linea.acordes:
                assert acorde.posicion >= 0, f"Posición negativa para {acorde.acorde}"

    print("✓ test_posicionamiento_exacto pasado")


def test_extensiones_y_slash():
    parser = AcordesParser()
    casos = [
        "Do Do# Reb Re# Solb Sol#",
        "C C# Db D# Gb G#",
        "Do7 Dom7 DoM Domaj7",
        "C7 Cm7 CM Cmaj7",
        "Do/Sol Re/La C/E D/F#",
        "Cadd9 Csus4 Ddim Eaug Fm9 G11 A13",
    ]
    for caso in casos:
        assert parser.es_linea_de_acordes(caso), f"No detectó acordes: {caso}"

    print("✓ test_extensiones_y_slash pasado")


def test_html_sin_xss():
    """El parser limpia etiquetas HTML del texto de entrada.

    Verificamos que un fragmento HTML malicioso no se inyecte como etiqueta
    viva en la salida HTML.
    """
    texto = "SOL\n<script>alert(1)</script>"
    estructura = AcordesParser().parsear_cancion_completa(texto)
    html_out = AcordesParser().generar_html_completo(estructura)
    assert "<script>" not in html_out
    assert "</script>" not in html_out
    assert "&lt;script&gt;" not in html_out
    print("✓ test_html_sin_xss pasado")


def test_posicion_html_exacto():
    """Verifica que cada span de acorde tenga left == posicion del acorde."""
    import re as _re

    texto = "SOL   Lam        Sim                 DO          RE7\nPREPARAD EL CAMINO AL SEÑOR"
    estructura = AcordesParser().parsear_cancion_completa(texto)
    html_out = AcordesParser().generar_html_visual(estructura)

    spans = list(
        _re.finditer(r'<span class="acorde" style="left:(\d+)ch">([^<]+)</span>', html_out)
    )
    acordes = [a for linea in estructura for a in linea.acordes]
    assert len(spans) == len(acordes)
    for span, acorde in zip(spans, acordes, strict=False):
        assert (
            int(span.group(1)) == acorde.posicion
        ), f"{acorde.acorde}: esperado {acorde.posicion}, got {span.group(1)}"
    print("✓ test_posicion_html_exacto pasado")


def demo():
    texto_ejemplo = """PREPARAD EL CAMINO
escuchar

SOL   Lam        Sim                 DO          RE7
PREPARAD EL CAMINO AL SEÑOR
SOL            Lam            Sim        DO   RE7   SOL
Y ESCUCHAD LA PALABRA DE DIOS.(Bis)
SOL Mim
Voz que clama en el desierto:"""

    parser = AcordesParser()
    estructura = parser.parsear_cancion_completa(texto_ejemplo)

    print("=== ESTRUCTURA JSON ===")
    print(
        json.dumps(
            [
                {
                    "tipo": linea.tipo,
                    "acordes": [{"acorde": a.acorde, "posicion": a.posicion} for a in linea.acordes],
                    "letra": linea.letra,
                    "texto": linea.texto,
                }
                for linea in estructura
            ],
            indent=2,
            ensure_ascii=False,
        )
    )
    print()
    print("=== TONO DETECTADO ===")
    print(parser.detectar_tono(estructura))
    print()
    print("=== HTML VISUAL ===")
    print(parser.generar_html_visual(estructura))


if __name__ == "__main__":
    test_posicionamiento_exacto()
    test_extensiones_y_slash()
    test_html_sin_xss()
    test_posicion_html_exacto()
    print()
    demo()
