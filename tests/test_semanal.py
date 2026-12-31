import re
from datetime import timedelta

from licita.db import Calce, Empresa, Licitacion, MensajeWhatsApp, Suscripcion, hora_chile
from licita.ia import AsistenteIA, EvaluacionCalce, EvaluacionesCalce, VerificacionesCalce
from licita.semanal import enviar_semanal_gratis
from test_calce_y_resumen import ClaudeFalso, confirmar
from test_whatsapp import TEL, CorreoFalso, WhatsAppFalso

MOMENTO = hora_chile().replace(hour=13, minute=15, second=0, microsecond=0)  # lunes 10:15 en Chile (UTC-3)
URL = "https://calza.cl"
WA_PUBLICO = "56900000000"


def _ia(puntajes=None):
    """IA falsa: evalúa con los puntajes dados (por código) y la verificación los confirma."""
    puntajes = puntajes or {}

    def evaluar(kwargs):
        codigos = re.findall(r'"codigo": "([^"]+)"', kwargs["messages"][0]["content"])
        return EvaluacionesCalce(evaluaciones=[EvaluacionCalce(codigo=c, puntaje=puntajes.get(c, 10), razon="Piden guantes.")
                                               for c in codigos])
    claude = ClaudeFalso({EvaluacionesCalce: evaluar, VerificacionesCalce: confirmar(puntaje=88, razon="Piden guantes.")})
    return AsistenteIA(claude), claude


def _lic(codigo, nombre, dias):
    return Licitacion(codigo=codigo, nombre=nombre, organismo="I MUNICIPALIDAD DE CONCEPCION", region="Biobío",
                      estado_codigo=5, tipo="LE", fecha_cierre=MOMENTO + timedelta(days=dias), items=[], raw={})


def _empresa(s, plan="gratis", **extra):
    extra.setdefault("email", "contacto@aseosur.cl")
    e = Empresa(nombre="Aseo Sur", descripcion="Insumos de aseo", regiones=["Biobío"], palabras_clave=["guantes"],
                whatsapp=TEL, plan=plan, **extra)
    s.add(e)
    s.commit()
    return e


def _con_calces(s, e):
    """Cuatro calces abiertos sobre el mínimo, uno bajo el mínimo y uno de una licitación cerrada."""
    datos = [("A-1-LE26", 92, 5), ("B-2-LE26", 85, 3), ("C-3-LE26", 75, 8), ("D-4-LE26", 65, 10), ("E-5-LE26", 40, 4),
             ("F-6-LE26", 99, -1)]
    for codigo, puntaje, dias in datos:
        s.add(_lic(codigo, f"Guantes de nitrilo {codigo}", dias))
        s.add(Calce(empresa_id=e.id, licitacion_codigo=codigo, puntaje=puntaje, razon="Pide guantes de nitrilo."))
    s.commit()


def test_envia_las_3_mejores_por_correo_e_invita_al_plan_pyme(Sesion):
    with Sesion() as s:
        e = _empresa(s)
        _con_calces(s, e)
        ia, _ = _ia()
        correo = CorreoFalso()
        r = enviar_semanal_gratis(s, ia, WhatsAppFalso(), correo=correo, url_publica=URL, whatsapp_publico=WA_PUBLICO,
                                  momento=MOMENTO)
        assert (r.correos, r.whatsapp) == (1, 0)  # sin ventana de 24 h no va por WhatsApp (sería plantilla pagada)
        [(para, asunto, texto, html, encabezados)] = correo.enviados
        assert para == "contacto@aseosur.cl" and asunto == "Esta semana: 4 licitaciones para Aseo Sur"
        assert "Esta semana hay 4 licitaciones abiertas que calzan con tu negocio. Estas son las 3 mejores:" in texto
        assert texto.index("A-1-LE26") < texto.index("B-2-LE26") < texto.index("C-3-LE26")
        assert "D-4-LE26" not in texto and "F-6-LE26" not in texto
        assert "plan Pyme ($19.990 al mes) te llegan las 4 apenas se publican" in texto
        assert "https://wa.me/56900000000?text=CUENTA" in texto and "Suscribirme por WhatsApp" in html
        assert "List-Unsubscribe" in encabezados
        # Solo las que se mostraron quedan como enviadas, en su orden; la cuarta sigue disponible.
        notificadas = {c.licitacion_codigo: c.posicion_resumen for c in s.query(Calce).filter_by(notificado=True)}
        assert notificadas == {"A-1-LE26": 1, "B-2-LE26": 2, "C-3-LE26": 3}


def test_no_se_repite_la_misma_semana(Sesion):
    with Sesion() as s:
        e = _empresa(s)
        _con_calces(s, e)
        ia, _ = _ia()
        correo = CorreoFalso()
        enviar_semanal_gratis(s, ia, None, correo=correo, url_publica=URL, momento=MOMENTO)
        r = enviar_semanal_gratis(s, ia, None, correo=correo, url_publica=URL, momento=MOMENTO + timedelta(days=2))
        assert (r.omitidas, len(correo.enviados)) == (1, 1)
        r = enviar_semanal_gratis(s, ia, None, correo=correo, url_publica=URL, momento=MOMENTO + timedelta(days=7))
        assert r.correos == 1 and "D-4-LE26" in correo.enviados[-1][2]  # la semana siguiente, la que quedaba


def test_con_la_ventana_abierta_tambien_va_por_whatsapp(Sesion):
    with Sesion() as s:
        e = _empresa(s, ultimo_mensaje_entrante=MOMENTO - timedelta(hours=2))
        _con_calces(s, e)
        ia, _ = _ia()
        wa = WhatsAppFalso()
        r = enviar_semanal_gratis(s, ia, wa, correo=None, momento=MOMENTO)
        assert r.whatsapp == 1
        [(tipo, tel, texto)] = wa.enviados
        assert (tipo, tel) == ("texto", TEL)
        assert texto.startswith("Hola Aseo Sur 👋 Tu resumen semanal de Calza.")
        assert "1. *Guantes de nitrilo A-1-LE26* (92% de calce)" in texto
        assert "Responde con el número de una licitación" in texto and "escribe *CUENTA*" in texto
        assert s.query(MensajeWhatsApp).filter_by(direccion="saliente").count() == 1


def test_si_nunca_activo_la_prueba_lo_invita_a_activarla(Sesion):
    with Sesion() as s:
        e = _empresa(s)
        _con_calces(s, e)
        s.add(Suscripcion(empresa_id=e.id, plan="pro", estado="pendiente", pendiente_de="whatsapp",
                          vigente_hasta=MOMENTO))
        s.commit()
        ia, _ = _ia()
        correo = CorreoFalso()
        enviar_semanal_gratis(s, ia, None, correo=correo, url_publica=URL, whatsapp_publico=WA_PUBLICO, momento=MOMENTO)
        [(_, _, texto, html, _)] = correo.enviados
        assert "activa tus 7 días gratis del plan Pro" in texto and "Pyme" not in texto
        assert "Activar mi prueba gratis" in html and "text=Hola%20Calza" in texto


def test_busca_calces_nuevos_con_ia_y_solo_para_el_plan_gratis_activo(Sesion):
    with Sesion() as s:
        e = _empresa(s)
        _empresa(s, plan="pyme", email="pyme@x.cl")  # recibe el resumen diario, no el semanal
        _empresa(s, whatsapp_activo=False, email="baja@x.cl")  # pidió BAJA
        s.add(_lic("N-9-LE26", "Guantes de nitrilo talla M", 5))
        s.commit()
        ia, claude = _ia({"N-9-LE26": 90})
        correo = CorreoFalso()
        r = enviar_semanal_gratis(s, ia, None, correo=correo, url_publica=URL, momento=MOMENTO)
        assert [c[0] for c in correo.enviados] == ["contacto@aseosur.cl"]
        assert r.preparados[0].total == 1 and "N-9-LE26" in correo.enviados[0][2]
        assert s.query(Calce).filter_by(empresa_id=e.id, licitacion_codigo="N-9-LE26").one().puntaje == 88
        assert claude.llamadas  # la evaluación y la verificación


def test_sin_calces_no_envia_nada(Sesion):
    with Sesion() as s:
        _empresa(s)
        ia, _ = _ia()
        correo = CorreoFalso()
        r = enviar_semanal_gratis(s, ia, None, correo=correo, url_publica=URL, momento=MOMENTO)
        assert (r.sin_novedades, correo.enviados) == (1, [])


def test_simular_no_envia_ni_marca(Sesion):
    with Sesion() as s:
        e = _empresa(s)
        _con_calces(s, e)
        ia, _ = _ia()
        correo = CorreoFalso()
        r = enviar_semanal_gratis(s, ia, None, correo=correo, url_publica=URL, momento=MOMENTO, simular=True)
        assert len(r.preparados) == 1 and r.preparados[0].total == 4 and correo.enviados == []
        assert s.query(Calce).filter_by(notificado=True).count() == 0
