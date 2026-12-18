import re
from datetime import date, datetime
from types import SimpleNamespace

from licita.calce import buscar_calces, candidatas, puntaje_prefiltro
from licita.db import Calce, Empresa, Licitacion
from licita.ia import (AsistenteIA, ClasificacionLicitacion, EvaluacionCalce, EvaluacionesCalce, VerificacionCalce,
                       VerificacionesCalce, clasificar_pendientes)
from licita.resumen import formato_pesos, razon_corta, resumen_diario, texto_detalle
from licita.sync import sincronizar_licitaciones

MOMENTO = datetime(2026, 10, 7, 9, 0)


class ClaudeFalso:
    """Imita client.messages.parse devolviendo respuestas preparadas por tipo de salida."""

    def __init__(self, respuestas, stop_reason="end_turn"):
        self.respuestas = respuestas
        self.stop_reason = stop_reason
        self.llamadas = []
        self.messages = self

    def parse(self, **kwargs):
        self.llamadas.append(kwargs)
        salida = self.respuestas[kwargs["output_format"]]
        salida = salida(kwargs) if callable(salida) else salida
        return SimpleNamespace(stop_reason=self.stop_reason, parsed_output=salida)


def confirmar(puntaje=85, razon="Piden detergente, guantes y bolsas: es tu rubro.", **campos):
    """Verificación falsa: responde por cada licitación recibida, con los mismos campos para todas."""
    def responder(kwargs):
        codigos = re.findall(r'"codigo": "([^"]+)"', kwargs["messages"][0]["content"])
        datos = {"que_compran": "Insumos de aseo", "lo_que_vende_que_calza": "insumos de aseo", "mismo_oficio": True,
                 "proporcion": "todo", "puntaje": puntaje, "razon": razon, **campos}
        return VerificacionesCalce(verificaciones=[VerificacionCalce(codigo=c, **datos) for c in codigos])
    return responder


def _empresa_aseo(s):
    e = Empresa(
        nombre="Aseo Sur",
        descripcion="Vendemos insumos de aseo y limpieza en el Biobío",
        regiones=["Biobío", "Ñuble"],
        monto_max=30_000_000,
        palabras_clave=["detergente", "guantes", "bolsas de basura", "artículos de aseo", "limpieza"],
    )
    s.add(e)
    s.commit()
    return e


def _cargar(Sesion, cliente_mp):
    s = Sesion()
    sincronizar_licitaciones(s, cliente_mp, date(2026, 10, 6))
    return s


def test_prefiltro_prioriza_rubro_y_respeta_region(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    sel = candidatas(s, e, momento=MOMENTO)
    # Solo pasa la de aseo: áreas verdes es de otra región y la sede social ya está adjudicada.
    assert [lic.codigo for lic, _ in sel] == ["1234-56-LE26"]
    assert sel[0][1] > 0.5


def test_prefiltro_descarta_por_monto(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    e.monto_max = 1_000_000
    assert candidatas(s, e, momento=MOMENTO) == []


def test_prefiltro_descarta_licitaciones_cerradas(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    assert candidatas(s, e, momento=datetime(2026, 10, 21)) == []


def test_un_producto_especifico_no_queda_tapado_por_palabras_generales(Sesion):
    """Caso real: una distribuidora de 5 medicamentos oncológicos tenía 29 palabras clave, casi todas generales
    ("medicamentos", "fármacos"). Una licitación con uno de sus productos sumaba 1 de 29 y quedaba fuera, mientras
    entraban todas las compras de medicamentos."""
    s = Sesion()
    e = Empresa(nombre="Onco", descripcion="Cabazitaxel, carfilzomib, palonosetron", regiones=[],
                palabras_clave=["carfilzomib", "cabazitaxel", "palonosetron"] + [f"generica{i}" for i in range(20)]
                + ["medicamentos", "farmacos", "productos farmaceuticos", "suministro de medicinas"])
    s.add(e)
    for i in range(8):
        s.add(Licitacion(codigo=f"GEN-{i}", nombre="Adquisición de medicamentos y fármacos",
                         descripcion="Productos farmacéuticos y suministro de medicinas", estado_codigo=5, items=[]))
    s.add(Licitacion(codigo="ONCO-1", nombre="Compra hospital", descripcion="Medicamentos varios", estado_codigo=5,
                     items=[{"producto": f"Medicamento {i}"} for i in range(50)] + [{"producto": "Carfilzomib 60 mg"}]))
    s.commit()
    seleccion = candidatas(s, e, momento=MOMENTO)
    assert seleccion[0][0].codigo == "ONCO-1"  # lo específico pesa más que lo general


def _oncologica(s, regiones=("Biobío",)):
    e = Empresa(nombre="Onco", descripcion="Carfilzomib y cabazitaxel", regiones=list(regiones),
                palabras_clave=["carfilzomib", "cabazitaxel", "medicamentos"])
    s.add(e)
    for i in range(6):  # "medicamentos" aparece en muchas: no es específica
        s.add(Licitacion(codigo=f"GEN-{i}", nombre="Compra de medicamentos", descripcion="", estado_codigo=5,
                         region="Región Metropolitana de Santiago", items=[]))
    s.add(Licitacion(codigo="ONCO-RM", nombre="Compra hospital", descripcion="Medicamentos", estado_codigo=5,
                     region="Región Metropolitana de Santiago", organismo="Hospital del Salvador",
                     items=[{"producto": f"Paracetamol {i}"} for i in range(10)] + [{"producto": "CARFILZOMIB 60 MG"}]))
    s.add(Licitacion(codigo="ONCO-COT", nombre="Carfilzomib urgente", descripcion="", estado_codigo=5, tipo="COT",
                     region="Región Metropolitana de Santiago", items=[], raw={"detalle": {"x": 1}}))
    s.commit()
    return e


def test_fuera_de_sus_regiones_solo_entra_lo_que_pide_justo_lo_que_vende(Sesion):
    s = Sesion()
    e = _oncologica(s)
    e.plan = "pro"  # con Compras Ágiles, para ver que esas no entran fuera de región
    s.commit()
    assert [lic.codigo for lic, _ in candidatas(s, e, momento=MOMENTO)] == ["ONCO-RM"]


def test_fuera_de_region_no_entra_por_un_termino_de_rubro_poco_frecuente(Sesion):
    """Caso real: "quimioterapia" o "registro sanitario" aparecen en pocas licitaciones pero son de rubro. Fuera de sus
    regiones solo cuenta un producto que la empresa nombró ella misma en su descripción."""
    s = Sesion()
    e = Empresa(nombre="Onco", descripcion="Palonosetron", regiones=["Biobío"],
                palabras_clave=["palonosetron", "quimioterapia"])
    s.add(e)
    s.add(Licitacion(codigo="QUIMIO", nombre="Insumos de quimioterapia", descripcion="", estado_codigo=5,
                     region="Región de Antofagasta", items=[]))
    s.add(Licitacion(codigo="PALONO", nombre="Medicamentos orales", descripcion="", estado_codigo=5,
                     region="Región Metropolitana de Santiago", items=[{"descripcion": "PALONOSETRON 0,25MG/5ML"}]))
    s.commit()
    assert [lic.codigo for lic, _ in candidatas(s, e, momento=MOMENTO)] == ["PALONO"]


def test_reconoce_un_producto_escrito_a_medias(Sesion):
    """Caso real: el cliente escribió "ferasiro" y la licitación pide "DEFERASIROX CM 500 MG"."""
    s = Sesion()
    e = Empresa(nombre="Onco", descripcion="Cabazitaxel, ferasiro", regiones=["Biobío"],
                palabras_clave=["cabazitaxel", "ferasiro", "drogas"])
    s.add(e)
    s.add(Licitacion(codigo="DEFERA", nombre="Medicamentos", descripcion="", estado_codigo=5,
                     region="Región de Antofagasta", items=[{"descripcion": "214-0190 DEFERASIROX CM 500 MG"}]))
    s.add(Licitacion(codigo="HIDRO", nombre="Hidrogel", descripcion="Hidrogeles y androgenos", estado_codigo=5,
                     region="Región del Biobío", items=[]))  # "drog" es corta: no calza dentro de otras palabras
    s.commit()
    assert [lic.codigo for lic, _ in candidatas(s, e, momento=MOMENTO)] == ["DEFERA"]

    from licita.ia import _claves_empresa, _items_relevantes_primero

    items = [{"producto": f"Paracetamol {i}"} for i in range(5)] + [{"producto": "DEFERASIROX 500 MG"}]
    assert _items_relevantes_primero(items, _claves_empresa(e))[0]["producto"] == "DEFERASIROX 500 MG"


def test_lo_que_pide_un_producto_suyo_va_primero(Sesion):
    """Con 200 compras generales del rubro, las que piden un producto suyo no pueden quedar fuera del límite."""
    s = Sesion()
    e = Empresa(nombre="Onco", descripcion="Palonosetron", regiones=[],
                palabras_clave=["palonosetron", "medicamentos oncologicos", "quimioterapia", "antineoplasicos",
                                "farmacia clinica"])
    s.add(e)
    for i in range(3):  # suman 4 palabras clave de rubro: puntaje más alto que la que pide su producto
        s.add(Licitacion(codigo=f"GEN-{i}", nombre="Medicamentos oncológicos, quimioterapia y antineoplásicos",
                         descripcion="Farmacia clínica", estado_codigo=5, items=[]))
    for i in range(20):
        s.add(Licitacion(codigo=f"OTRA-{i}", nombre="Compra de sillas", descripcion="", estado_codigo=5, items=[]))
    s.add(Licitacion(codigo="PALONO", nombre="Medicamentos orales", descripcion="", estado_codigo=5,
                     items=[{"descripcion": "PALONOSETRON 0,25MG/5ML"}]))
    s.commit()
    assert [lic.codigo for lic, _ in candidatas(s, e, momento=MOMENTO, limite=1)] == ["PALONO"]


def test_lo_de_otra_region_llega_marcado(Sesion):
    from licita.resumen import texto_detalle, texto_resumen

    s = Sesion()
    e = _oncologica(s)
    lic = s.get(Licitacion, "ONCO-RM")
    calce = Calce(empresa_id=e.id, licitacion_codigo="ONCO-RM", puntaje=90, razon="Piden carfilzomib.")
    assert "Hospital del Salvador · Región Metropolitana de Santiago · 📍 fuera de tus regiones" in texto_resumen(e, [(calce, lic)])
    from licita.ia import _describir_licitacion

    assert '"fuera_de_tus_regiones": true' in _describir_licitacion(lic, detalle=True, empresa=e)  # la IA no la castiga
    detalle = texto_detalle(calce, lic, e)
    assert "📍 Es de una región que no elegiste" in detalle
    assert detalle.index("CARFILZOMIB") < detalle.index("Paracetamol")  # lo que vende, primero
    e.regiones = []  # todas las regiones: sin marca
    assert "📍" not in texto_resumen(e, [(calce, lic)]) and "📍" not in texto_detalle(calce, lic, e)


def test_la_ia_ve_primero_los_items_que_vende_la_empresa():
    from licita.ia import _claves_empresa, _describir_licitacion

    e = Empresa(nombre="Onco", descripcion="Carfilzomib y cabazitaxel", palabras_clave=["medicamentos oncológicos"])
    lic = Licitacion(codigo="ONCO-1", nombre="Compra hospital", descripcion="", items=(
        [{"producto": f"Paracetamol {i}"} for i in range(30)] + [{"producto": "CARFILZOMIB 60 MG FRASCO"}]))
    texto = _describir_licitacion(lic, detalle=False, claves=_claves_empresa(e))
    assert texto.index("CARFILZOMIB") < texto.index("Paracetamol") and '"items_total": 31' in texto


def test_buscar_calces_guarda_resultado_y_no_repite(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    falso = ClaudeFalso({
        EvaluacionesCalce: EvaluacionesCalce(evaluaciones=[
            EvaluacionCalce(codigo="1234-56-LE26", puntaje=130, razon=" Piden detergente, guantes y bolsas: es tu rubro. "),
            EvaluacionCalce(codigo="CODIGO-INVENTADO", puntaje=90, razon="x"),
        ]),
        VerificacionesCalce: confirmar(puntaje=130, razon=" Piden detergente, guantes y bolsas: es tu rubro. "),
    })
    calces = buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO)
    assert [(c.licitacion_codigo, c.puntaje) for c in calces] == [("1234-56-LE26", 100)]
    assert calces[0].razon == "Piden detergente, guantes y bolsas: es tu rubro."
    assert "<perfil_empresa>" in falso.llamadas[0]["messages"][0]["content"]
    # La que se avisaría se verifica con el modelo más capaz, el detalle completo y pensando.
    verificacion = falso.llamadas[1]
    assert verificacion["model"] == "claude-sonnet-5-5" and verificacion["output_config"] == {"effort": "medium"}
    assert "<perfil_empresa>" in verificacion["messages"][0]["content"] and "1234-56-LE26" in verificacion["messages"][0]["content"]
    # Una segunda búsqueda no vuelve a evaluar lo mismo (no gasta IA).
    assert buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO) == []
    assert len(falso.llamadas) == 2


def _con_primer_filtro(puntaje=80):
    return EvaluacionesCalce(evaluaciones=[EvaluacionCalce(codigo="1234-56-LE26", puntaje=puntaje, razon="Aseo.")])


def test_la_verificacion_descarta_lo_que_no_vende_aunque_comparta_palabras(Sesion, cliente_mp):
    """Casos reales: a una empresa de perforación diamantada le llegaban pozos de agua y obras de construcción."""
    from licita.resumen import seleccionar_calces

    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    falso = ClaudeFalso({EvaluacionesCalce: _con_primer_filtro(80),
                         VerificacionesCalce: confirmar(puntaje=75, lo_que_vende_que_calza="", razon="Piden aseo hospitalario.")})
    [calce] = buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO)
    # Sin un producto suyo pedido, no se avisa aunque el modelo le haya puesto 75.
    assert calce.puntaje == 30 and calce.razon == "Piden aseo hospitalario."
    assert seleccionar_calces(s, e, umbral=60, maximo=5, momento=MOMENTO) == []


def test_la_verificacion_limita_otro_oficio_y_partes_menores(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    falso = ClaudeFalso({EvaluacionesCalce: _con_primer_filtro(80),
                         VerificacionesCalce: confirmar(puntaje=80, proporcion="parte_menor")})
    [calce] = buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO)
    assert calce.puntaje == 50

    s.delete(calce)
    s.commit()
    falso = ClaudeFalso({EvaluacionesCalce: _con_primer_filtro(80),
                         VerificacionesCalce: confirmar(puntaje=90, mismo_oficio=False)})
    [calce] = buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO)
    assert calce.puntaje == 30


def test_solo_se_verifica_lo_que_se_avisaria(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    falso = ClaudeFalso({EvaluacionesCalce: _con_primer_filtro(45)})
    [calce] = buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO)
    assert calce.puntaje == 45 and len(falso.llamadas) == 1  # bajo el umbral: no gasta en verificar


def test_si_la_verificacion_falla_se_reintenta_en_el_proximo_ciclo(Sesion, cliente_mp):
    from licita.ia import ErrorIA

    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)

    def falla(kwargs):
        raise ErrorIA("Saldo insuficiente")

    falso = ClaudeFalso({EvaluacionesCalce: _con_primer_filtro(80), VerificacionesCalce: falla})
    assert buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO) == []  # no se guarda sin verificar
    falso = ClaudeFalso({EvaluacionesCalce: _con_primer_filtro(80), VerificacionesCalce: confirmar(puntaje=88)})
    [calce] = buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO)
    assert calce.puntaje == 88


def test_resumen_diario_formato_whatsapp(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    s.add_all([
        Calce(empresa_id=e.id, licitacion_codigo="1234-56-LE26", puntaje=92, razon="Es tu rubro."),
        Calce(empresa_id=e.id, licitacion_codigo="2345-12-L126", puntaje=40, razon="No corresponde."),
    ])
    s.commit()
    texto = resumen_diario(s, e, momento=MOMENTO, marcar_notificado=True)
    assert "Hoy encontramos 1 licitación para ti" in texto
    assert "*Adquisición de insumos de aseo para CESFAM* (92% de calce)" in texto
    assert "Monto estimado: $8.500.000 · Cierra: 20-10-2026 15:00" in texto
    assert "Responde con el número" in texto
    assert "Mantención" not in texto
    # Ya notificado: el día siguiente no se repite.
    assert resumen_diario(s, e, momento=MOMENTO) is None


def test_resumen_acorta_el_motivo_y_el_detalle_lo_muestra_completo(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    razon = ("Piden detergente, guantes y bolsas de basura, que son tu rubro. "
             "Además el monto calza con tu rango y la región es la tuya.")
    calce = Calce(empresa_id=e.id, licitacion_codigo="1234-56-LE26", puntaje=92, razon=razon)
    s.add(calce)
    s.commit()
    texto = resumen_diario(s, e, momento=MOMENTO)
    assert "   Piden detergente, guantes y bolsas de basura, que son tu rubro.\n" in texto
    assert "Además" not in texto
    assert f"Por qué te sirve: {razon}" in texto_detalle(calce, s.get(Licitacion, "1234-56-LE26"))


def test_razon_corta():
    assert razon_corta("  Es tu rubro.  ") == "Es tu rubro."
    assert razon_corta("Piden guantes; también mascarillas.") == "Piden guantes."
    assert razon_corta("Piden 1.5 kg de cloro.") == "Piden 1.5 kg de cloro."
    larga = "Piden " + ", ".join(["detergente", "guantes", "bolsas", "cloro", "escobas", "traperos", "jabón", "toallas", "papel higiénico"])
    corta = razon_corta(larga, largo=60)
    assert corta.endswith("…") and len(corta) <= 61
    assert not corta[:-1].endswith(",")
    assert larga.startswith(corta[:-1])


def test_clasificar_pendientes_solo_publicadas(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    clasif = ClasificacionLicitacion(
        resumen="Compra de insumos de aseo.", tipo_compra="bienes",
        rubros=["artículos de aseo"], palabras_clave=["detergente"], requisitos_destacados=[],
    )
    falso = ClaudeFalso({ClasificacionLicitacion: clasif})
    assert clasificar_pendientes(s, AsistenteIA(falso)) == (2, 0)
    assert len(falso.llamadas) == 2
    assert all(ll["model"] == "claude-haiku-4-5" for ll in falso.llamadas)


def test_rechazo_del_modelo_cuenta_como_error(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    falso = ClaudeFalso({ClasificacionLicitacion: None}, stop_reason="refusal")
    assert clasificar_pendientes(s, AsistenteIA(falso)) == (0, 2)


def test_formato_pesos():
    assert formato_pesos(1234567.4) == "$1.234.567"
    assert formato_pesos(None) == "no informado"


def test_puntaje_prefiltro_ignora_tildes_y_plurales(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = Empresa(nombre="X", descripcion="", regiones=[], palabras_clave=["guante", "LIMPIEZA"])
    from licita.db import Licitacion
    assert puntaje_prefiltro(e, s.get(Licitacion, "1234-56-LE26")) == 1.0


def test_sin_clave_de_claude_el_error_es_controlado(monkeypatch, tmp_path):
    import anthropic
    import pytest

    from licita.ia import ErrorIA

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_PROFILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # sin perfiles guardados en el disco
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    try:
        cliente = anthropic.Anthropic()
    except Exception:  # según la versión del SDK, el error puede aparecer al crear el cliente
        pytest.skip("el SDK falla al crear el cliente sin credenciales")
    e = Empresa(nombre="A", descripcion="Vendemos guantes")
    with pytest.raises(ErrorIA, match="ANTHROPIC_API_KEY"):
        AsistenteIA(cliente).extraer_perfil(e.descripcion)


def test_clasificar_se_corta_tras_varios_errores_seguidos_con_el_motivo(Sesion):
    import pytest

    from licita.ia import ERRORES_SEGUIDOS_MAXIMO, ErrorIA

    class IAQueFalla:
        llamadas = 0

        def clasificar_licitacion(self, lic):
            IAQueFalla.llamadas += 1
            raise ErrorIA("Saldo de créditos insuficiente")

    s = Sesion()
    s.add_all([Licitacion(codigo=f"L-{i}", nombre="x", estado_codigo=5, fecha_publicacion=datetime(2026, 10, 1, 0, i))
               for i in range(ERRORES_SEGUIDOS_MAXIMO + 5)])
    s.commit()
    with pytest.raises(ErrorIA, match="5 errores seguidos.*Saldo de créditos insuficiente"):
        clasificar_pendientes(s, IAQueFalla())
    assert IAQueFalla.llamadas == ERRORES_SEGUIDOS_MAXIMO  # no siguió intentando con el resto


def test_las_valoraciones_de_la_empresa_llegan_a_la_ia(Sesion, cliente_mp):
    s = _cargar(Sesion, cliente_mp)
    e = _empresa_aseo(s)
    # Una licitación ya vista y descartada por la empresa: no es candidata otra vez, pero orienta a la IA.
    s.add(Calce(empresa_id=e.id, licitacion_codigo="2345-12-L126", puntaje=70, razon="x", notificado=True,
                valoracion=-1, motivo_valoracion="rubro", valorado_en=MOMENTO))
    s.commit()
    falso = ClaudeFalso({EvaluacionesCalce: EvaluacionesCalce(evaluaciones=[])})
    buscar_calces(s, e, AsistenteIA(falso), momento=MOMENTO)
    contenido = falso.llamadas[0]["messages"][0]["content"]
    assert "<preferencias_empresa>" in contenido and "no es mi rubro" in contenido
    assert "Mantención" in contenido.split("<preferencias_empresa>")[1].split("</preferencias_empresa>")[0]
    assert "preferencias_empresa" in falso.llamadas[0]["system"]


def test_el_detalle_muestra_la_descripcion_de_cada_item():
    from licita.resumen import texto_detalle

    lic = Licitacion(codigo="5240-109-LR26", nombre="Software forense", organismo="Carabineros", region="RM", items=[
        {"producto": "Software de extracción de datos", "cantidad": 2, "descripcion": "Licencia Forensic Toolkit (FTK) perpetua con soporte por 3 años"},
        {"producto": "Software de extracción de datos", "cantidad": 1, "descripcion": "Licencia EnCase Forensic " + "x" * 200},
        {"producto": "Guantes", "cantidad": 10, "descripcion": "guantes"},  # repite el nombre: no se muestra
    ])
    texto = texto_detalle(Calce(puntaje=70, razon="x"), lic)
    assert "• 2 × Software de extracción de datos: Licencia Forensic Toolkit (FTK) perpetua con soporte por 3 años" in texto
    linea = next(l for l in texto.splitlines() if "EnCase" in l)
    assert linea.endswith("…") and len(linea) < 140
    assert "• 10 × Guantes\n" in texto + "\n"
