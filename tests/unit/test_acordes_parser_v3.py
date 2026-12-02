"""Tests para src/parsers/acordes_parser_v3.py."""

from __future__ import annotations

from src.parsers import acordes_parser_v3 as ap3


def test_limpiar_texto_cancion() -> None:
    texto = "<b>Am</b>\nescuchar\nvolver a lista de canciones\nLetra"
    resultado = ap3.limpiar_texto_cancion(texto)
    assert "escuchar" not in resultado
    assert "volver" not in resultado
    assert "Letra" in resultado


def test_limpiar_texto_preservando_espacios() -> None:
    texto = "<b>Am</b>\nvolver a lista\nLinea"
    resultado = ap3.limpiar_texto_preservando_espacios(texto)
    assert "volver" not in resultado
    assert "Linea" in resultado


def test_acorde_posicionado_negativo() -> None:
    try:
        ap3.AcordePosicionado("Am", -1)
    except ValueError:
        pass
    else:
        raise AssertionError("Debería rechazar posición negativa")


def test_es_linea_de_acordes() -> None:
    parser = ap3.AcordesParser()
    assert parser.es_linea_de_acordes("Am G C D") is True
    assert parser.es_linea_de_acordes("Esta es una linea de letra") is False
    assert parser.es_linea_de_acordes("") is False


def test_extraer_acordes_de_linea() -> None:
    parser = ap3.AcordesParser()
    acordes = parser.extraer_acordes_de_linea("Am    G        C")
    assert len(acordes) == 3
    assert acordes[0].acorde == "Am"
    assert acordes[0].posicion == 0
    assert acordes[1].acorde == "G"


def test_parsear_cancion_completa() -> None:
    parser = ap3.AcordesParser()
    resultado = parser.parsear_cancion_completa("Am    G\nAve Maria purisima")
    assert any(linea.tipo == "acordes_letra" for linea in resultado)


def test_parsear_cancion_completa_vacia() -> None:
    parser = ap3.AcordesParser()
    resultado = parser.parsear_cancion_completa("")
    assert len(resultado) == 0


def test_detectar_tono() -> None:
    parser = ap3.AcordesParser()
    estructura = parser.parsear_cancion_completa("Am\nAve\nAm\nMaria")
    tono = parser.detectar_tono(estructura)
    assert tono == "Am"


def test_reconoce_septima_mayor_minuscula() -> None:
    """Reconoce la notación m7M / mM7 / M7 / 7M para séptima mayor."""
    parser = ap3.AcordesParser()
    linea = "Sol            Si7     Mim7M        Do   Dom   Sol"
    assert parser.es_linea_de_acordes(linea) is True
    acordes = parser.extraer_acordes_de_linea(linea)
    assert [a.acorde for a in acordes] == ["Sol", "Si7", "Mim7M", "Do", "Dom", "Sol"]


def test_generar_html_visual() -> None:
    parser = ap3.AcordesParser()
    estructura = parser.parsear_cancion_completa("Am\nAve Maria")
    html = parser.generar_html_visual(estructura)
    assert "Am" in html
    assert "Ave Maria" in html


def test_notacion_inglesa() -> None:
    parser = ap3.AcordesParser()
    acordes = parser.extraer_acordes_de_linea("C Am G/B")
    assert [a.acorde for a in acordes] == ["C", "Am", "G/B"]


def test_normalizar_acorde() -> None:
    parser = ap3.AcordesParser()
    assert parser.normalizar_acorde("am") == "Am"
    assert parser.normalizar_acorde("sol7") == "Sol7"


def test_generar_html_completo() -> None:
    parser = ap3.AcordesParser()
    estructura = parser.parsear_cancion_completa("Am\nAve Maria")
    html = parser.generar_html_completo(estructura)
    assert "Am" in html
    assert "Ave Maria" in html


def test_es_texto_mayuscula() -> None:
    parser = ap3.AcordesParser()
    assert parser._es_texto_mayuscula("TODO MAYUS") is True
    assert parser._es_texto_mayuscula("Todo mixto") is False


def test_notacion_alteracion_final() -> None:
    """Reconoce alteraciones finales (Fam#, Dom#) y extensión 6 (Lam6)."""
    parser = ap3.AcordesParser()
    assert parser.es_linea_de_acordes("Fam# Mi La Re Mi Fam#") is True
    assert parser.es_linea_de_acordes("Dom# La Mi Re") is True
    assert parser.es_linea_de_acordes("Lam6 Si7 Mim") is True
    acordes = parser.extraer_acordes_de_linea("Fam#   Lam6")
    assert [a.acorde for a in acordes] == ["Fam#", "Lam6"]


def test_notacion_dim_aug_solos() -> None:
    """Reconoce dim/aug como acordes autónomos."""
    parser = ap3.AcordesParser()
    assert parser.es_linea_de_acordes("Do dim Mi Sol7") is True
    assert parser.es_linea_de_acordes("Lam aug") is True
    acordes = parser.extraer_acordes_de_linea("Do dim Mi")
    assert [a.acorde for a in acordes] == ["Do", "dim", "Mi"]


def test_notacion_guiones() -> None:
    """Tokens unidos por guion (Do-Fa-Do, Re-Re7) son línea de acordes válida."""
    parser = ap3.AcordesParser()
    assert parser.es_linea_de_acordes("Do-Fa-Do Do-Fa-Do") is True
    assert parser.es_linea_de_acordes("Re-Re7 Re") is True
    acordes = parser.extraer_acordes_de_linea("Do-Fa-Do")
    assert [a.acorde for a in acordes] == ["Do", "Fa", "Do"]


def test_notacion_puntos_y_ellipsis() -> None:
    """Puntos finales (Lam…, Do Fa Do Fa..., Re La….) no invalidan una línea de acordes."""
    parser = ap3.AcordesParser()
    assert parser.es_linea_de_acordes("Sol Re Do Re Lam…") is True
    assert parser.es_linea_de_acordes("Do Fa Do Fa...") is True
    assert parser.es_linea_de_acordes("Sim Mi La Re La….") is True
    assert parser.es_linea_de_acordes("Do Re Mi.") is False
    acordes = parser.extraer_acordes_de_linea("Sim Mi La Re La….")
    assert [a.acorde for a in acordes] == ["Sim", "Mi", "La", "Re", "La"]


def test_linea_acordes_no_con_falsos_positivos() -> None:
    """Palabras normales con guion o punto no se toman como acordes."""
    parser = ap3.AcordesParser()
    assert parser.es_linea_de_acordes("esto no es un acorde") is False
    assert parser.es_linea_de_acordes("a-bajo es un lugar") is False
    assert parser.es_linea_de_acordes("MimFa") is False


def test_grupo_parentes_con_acordes() -> None:
    """Grupos entre paréntesis con acordes o marcadores son válidos en una línea de acordes.

    Los ':' dentro del grupo ("2ª: Sol La Re") no se tratan como etiqueta de
    sección. Líneas que solo tienen grupos con acordes también son líneas de
    acordes (p. ej. "(Mi )", "(Sol Re x4)").
    """
    parser = ap3.AcordesParser()
    assert parser.es_linea_de_acordes("Sol Mim La La7 (2ª: Sol La Re)") is True
    assert parser.es_linea_de_acordes("Am Dm E7 (E7 Am)") is True
    assert parser.es_linea_de_acordes("Do Re Sol Mim Do Re Sol (Sol Re x4)") is True
    assert parser.es_linea_de_acordes("Do Rem Fa Do SoL Do (Mi )") is True
    assert parser.es_linea_de_acordes("Rem Sol Do (2ª vez: Lam)") is True
    assert parser.es_linea_de_acordes("(Mi )") is True
    assert parser.es_linea_de_acordes("(Sol Re x4)") is True
    assert parser.es_linea_de_acordes("(La7 )") is True
    # Grupos que son solo marcador de repetición: no son línea de acordes.
    assert parser.es_linea_de_acordes("(BIS)") is False
    assert parser.es_linea_de_acordes("(x3)") is False
    # Grupos con contenido que no es acorde ni marcador: no son línea de acordes.
    assert parser.es_linea_de_acordes("Do Fa (esto no es un acorde)") is False


def test_extraer_acordes_con_grupo_parentes() -> None:
    """Los acordes dentro de un grupo entre paréntesis se extraen con su posición."""
    parser = ap3.AcordesParser()
    acordes = parser.extraer_acordes_de_linea("Sol Mim La La7 (2ª: Sol La Re)")
    assert [a.acorde for a in acordes] == ["Sol", "Mim", "La", "La7", "Sol", "La", "Re"]


def test_parsear_cancion_con_grupo_parentes() -> None:
    """Una línea de acordes con grupo entre paréntesis se empareja con la letra."""
    parser = ap3.AcordesParser()
    resultado = parser.parsear_cancion_completa(
        "Sol Mim La La7 (2ª: Sol La Re)\nLA GRACIA DE SU SALVACIÓN. (BIS)"
    )
    tipos = [linea.tipo for linea in resultado]
    assert "acordes_letra" in tipos
    acordes_letra = [linea for linea in resultado if linea.tipo == "acordes_letra"][0]
    assert [a.acorde for a in acordes_letra.acordes] == ["Sol", "Mim", "La", "La7", "Sol", "La", "Re"]
