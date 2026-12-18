import hashlib
import itertools
import hmac
import json
from datetime import date, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from licita.conversacion import procesar_webhook
from licita.db import Calce, Empresa, MensajeWhatsApp, ahora
from licita.notificaciones import enviar_resumenes
from licita.servidor import crear_app
from licita.sync import sincronizar_licitaciones
from licita.whatsapp import ClienteWhatsApp, ErrorWhatsApp, limpiar_parametro, normalizar_telefono, verificar_firma

MOMENTO = datetime(2026, 10, 7, 8, 0)
TEL = "56989299524"


class WhatsAppFalso:
    """Registra lo que se enviaría a Meta."""

    def __init__(self, falla=False):
        self.enviados = []
        self.botones = []  # mensajes con botones (👍/👎), aparte para no mezclarlos con los textos
        self.falla = falla

    def enviar_texto(self, telefono, texto):
        if self.falla:
            raise ErrorWhatsApp("caído")
        self.enviados.append(("texto", telefono, texto))
        return f"wamid.{len(self.enviados)}"

    def enviar_botones(self, telefono, texto, botones):
        if self.falla:
            raise ErrorWhatsApp("caído")
        self.botones.append((telefono, texto, botones))
        return f"wamid.b{len(self.botones)}"

    def enviar_plantilla(self, telefono, nombre, *, idioma="es", parametros=None, payloads_botones=None):
        if self.falla:
            raise ErrorWhatsApp("caído")
        self.enviados.append(("plantilla", telefono, nombre, parametros, payloads_botones))
        return f"wamid.{len(self.enviados)}"


@pytest.fixture
def escenario(Sesion, cliente_mp):
    """Base con licitaciones, una empresa y dos calces listos para notificar."""
    s = Sesion()
    sincronizar_licitaciones(s, cliente_mp, date(2026, 10, 6))
    e = Empresa(nombre="Aseo Sur", descripcion="Insumos de aseo", regiones=[], palabras_clave=["aseo"], whatsapp=TEL)
    s.add(e)
    s.commit()
    s.add_all([
        Calce(empresa_id=e.id, licitacion_codigo="1234-56-LE26", puntaje=92, razon="Piden detergente y guantes: es tu rubro."),
        Calce(empresa_id=e.id, licitacion_codigo="2345-12-L126", puntaje=65, razon="Podría servir si haces mantención."),
    ])
    s.commit()
    return s, e


_ids = itertools.count(1)


def mensaje_entrante(texto=None, payload=None, de=TEL):
    wamid = f"wamid.in{next(_ids)}"
    if payload is not None:
        msg = {"from": de, "id": wamid, "type": "button", "button": {"payload": payload, "text": "Ver"}}
    else:
        msg = {"from": de, "id": wamid, "type": "text", "text": {"body": texto}}
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {"messages": [msg]}}]}]}


# --- Cliente de la Cloud API ---

def test_cliente_envia_plantilla_con_formato_de_meta():
    capturado = {}

    def handler(request):
        capturado["url"] = str(request.url)
        capturado["auth"] = request.headers["Authorization"]
        capturado["json"] = json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "wamid.ABC"}]})

    wa = ClienteWhatsApp("TOKEN", "123", http=httpx.Client(transport=httpx.MockTransport(handler)))
    wamid = wa.enviar_plantilla("+56 9 8929 9524", "resumen", parametros=["Aseo\nSur"], payloads_botones=["VER_TODAS"])
    assert wamid == "wamid.ABC"
    assert capturado["url"] == "https://graph.facebook.com/v23.0/123/messages"
    assert capturado["auth"] == "Bearer TOKEN"
    cuerpo = capturado["json"]
    assert cuerpo["to"] == TEL and cuerpo["messaging_product"] == "whatsapp"
    componentes = cuerpo["template"]["components"]
    assert componentes[0]["parameters"][0]["text"] == "Aseo Sur"
    assert componentes[1] == {"type": "button", "sub_type": "quick_reply", "index": "0", "parameters": [{"type": "payload", "payload": "VER_TODAS"}]}


def test_cliente_reporta_errores_de_meta():
    wa = ClienteWhatsApp("T", "1", http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": {"code": 131047, "message": "Re-engagement message"}}))))
    with pytest.raises(ErrorWhatsApp, match="131047"):
        wa.enviar_texto(TEL, "hola")


def test_utilidades():
    assert normalizar_telefono("+56 9 8929-9524") == TEL
    assert limpiar_parametro("a\n\tb    c") == "a b c"
    assert len(limpiar_parametro("x" * 100)) == 60
    firma = "sha256=" + hmac.new(b"secreto", b"{}", hashlib.sha256).hexdigest()
    assert verificar_firma("secreto", b"{}", firma)
    assert not verificar_firma("secreto", b"{}", "sha256=otra")
    assert not verificar_firma("secreto", b"{}", None)


# --- Envío del resumen diario ---

def test_sin_ventana_envia_una_plantilla_con_botones(escenario):
    s, e = escenario
    wa = WhatsAppFalso()
    r = enviar_resumenes(s, wa, momento=MOMENTO)
    assert (r.plantillas, r.textos) == (1, 0)
    tipo, tel, nombre, params, botones = wa.enviados[0]
    assert (tipo, tel, nombre) == ("plantilla", TEL, "resumen_diario_licitaciones")
    assert params == ["Aseo Sur", "2 licitaciones nuevas", "Adquisición de insumos de aseo para CESFAM", "92", "20-10-2026 15:00"]
    assert botones == ["VER_TODAS", "DETALLE:1234-56-LE26"]
    # Quedan marcados y numerados para que el usuario pueda responder "1" o "2".
    assert [c.posicion_resumen for c in s.query(Calce).order_by(Calce.puntaje.desc())] == [1, 2]
    # Al día siguiente no se repiten.
    assert enviar_resumenes(s, wa, momento=MOMENTO + timedelta(days=1)).sin_novedades == 1


def test_con_ventana_abierta_envia_texto_gratis(escenario):
    s, e = escenario
    e.ultimo_mensaje_entrante = MOMENTO - timedelta(hours=5)
    wa = WhatsAppFalso()
    r = enviar_resumenes(s, wa, momento=MOMENTO)
    assert (r.plantillas, r.textos) == (0, 1)
    assert "1. *Adquisición de insumos de aseo para CESFAM* (92% de calce)" in wa.enviados[0][2]


def test_respeta_baja_y_no_marca_si_falla(escenario):
    s, e = escenario
    r = enviar_resumenes(s, WhatsAppFalso(falla=True), momento=MOMENTO)
    assert r.errores == 1
    assert s.query(Calce).filter(Calce.notificado.is_(True)).count() == 0
    e.whatsapp_activo = False
    s.commit()
    wa = WhatsAppFalso()
    enviar_resumenes(s, wa, momento=MOMENTO)
    assert wa.enviados == []


# --- Conversación ---

def test_flujo_boton_y_numero(escenario):
    s, e = escenario
    enviar_resumenes(s, WhatsAppFalso(), momento=MOMENTO)
    wa = WhatsAppFalso()

    procesar_webhook(s, wa, mensaje_entrante(payload="DETALLE:1234-56-LE26"), momento=MOMENTO)
    detalle = wa.enviados[-1][2]
    assert "*Adquisición de insumos de aseo para CESFAM*" in detalle
    assert "• 200 × Detergente" in detalle
    assert "idLicitacion=1234-56-LE26" in detalle
    assert e.ultimo_mensaje_entrante == MOMENTO  # se abrió la ventana gratis

    procesar_webhook(s, wa, mensaje_entrante(payload="VER_TODAS"), momento=MOMENTO)
    assert "Hoy encontramos 2 licitaciones" in wa.enviados[-1][2]

    procesar_webhook(s, wa, mensaje_entrante("2"), momento=MOMENTO)
    assert "*Mantención de áreas verdes plaza central*" in wa.enviados[-1][2]

    procesar_webhook(s, wa, mensaje_entrante("9"), momento=MOMENTO)
    assert "número entre 1 y 2" in wa.enviados[-1][2]

    procesar_webhook(s, wa, mensaje_entrante("hola"), momento=MOMENTO)
    assert "Soy el asistente de Calza" in wa.enviados[-1][2]
    # 5 entrantes + 5 respuestas + la plantilla + la pregunta 👍/👎 tras cada uno de los 2 detalles
    assert s.query(MensajeWhatsApp).count() == 10 + 1 + 2


def test_baja_y_alta(escenario):
    s, e = escenario
    wa = WhatsAppFalso()
    procesar_webhook(s, wa, mensaje_entrante("BAJA"), momento=MOMENTO)
    assert e.whatsapp_activo is False
    procesar_webhook(s, wa, mensaje_entrante("alta"), momento=MOMENTO)
    assert e.whatsapp_activo is True


def test_numero_no_registrado(escenario):
    s, _ = escenario
    wa = WhatsAppFalso()
    ahora_ = ahora()  # los mensajes se registran con la hora real
    procesar_webhook(s, wa, mensaje_entrante("hola", de="56911111111"), url_registro="https://calza.cl/registro", momento=ahora_)
    [(_, telefono, presentacion)] = wa.enviados
    assert telefono == "56911111111"
    assert "Soy Calza" in presentacion and "https://calza.cl/registro" in presentacion
    assert "días gratis" in presentacion and "otro número" in presentacion
    # Si sigue escribiendo el mismo día, no se repite la presentación: basta con el enlace.
    procesar_webhook(s, wa, mensaje_entrante("y cuánto cuesta?", de="56911111111"), url_registro="https://calza.cl/registro",
                     momento=ahora_)
    assert wa.enviados[-1][2] == "Para usar Calza primero necesito registrar tu número. Inscríbete aquí: https://calza.cl/registro 🙌"
    # Al día siguiente vuelve a presentarse.
    for m in s.query(MensajeWhatsApp):
        m.creado_en -= timedelta(days=1)
    s.commit()
    procesar_webhook(s, wa, mensaje_entrante("hola", de="56911111111"), url_registro="https://calza.cl/registro",
                     momento=ahora_)
    assert "Soy Calza" in wa.enviados[-1][2]


def test_solo_responde_mensajes_dirigidos_al_numero_de_licita(escenario):
    s, _ = escenario
    wa = WhatsAppFalso()
    payload = mensaje_entrante("hola")
    payload["entry"][0]["changes"][0]["value"]["metadata"] = {"phone_number_id": "NUMERO_MASIVO"}
    assert procesar_webhook(s, wa, payload, phone_number_id="NUMERO_LICITA", momento=MOMENTO) == 0
    payload["entry"][0]["changes"][0]["value"]["metadata"] = {"phone_number_id": "NUMERO_LICITA"}
    assert procesar_webhook(s, wa, payload, phone_number_id="NUMERO_LICITA", momento=MOMENTO) == 1


def test_no_responde_dos_veces_el_mismo_mensaje(escenario):
    s, _ = escenario
    wa = WhatsAppFalso()
    payload = mensaje_entrante("hola")
    assert procesar_webhook(s, wa, payload, momento=MOMENTO) == 1
    assert procesar_webhook(s, wa, payload, momento=MOMENTO) == 0  # Meta reintentó el mismo webhook
    assert len(wa.enviados) == 1


def test_ignora_confirmaciones_de_lectura(escenario):
    s, _ = escenario
    wa = WhatsAppFalso()
    payload = {"entry": [{"changes": [{"value": {"statuses": [{"id": "wamid.1", "status": "read"}]}}]}]}
    assert procesar_webhook(s, wa, payload, momento=MOMENTO) == 0


# --- Servidor (webhook) ---

def _app(Sesion, wa):
    return TestClient(crear_app(Sesion, wa, verify_token="VERIFICA", app_secret="SECRETO"))


def test_verificacion_del_webhook(Sesion):
    c = _app(Sesion, WhatsAppFalso())
    ok = c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "VERIFICA", "hub.challenge": "123"})
    assert ok.status_code == 200 and ok.text == "123"
    assert c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "otro", "hub.challenge": "1"}).status_code == 403


def test_webhook_exige_firma_valida(Sesion):
    wa = WhatsAppFalso()
    c = _app(Sesion, wa)
    cuerpo = json.dumps(mensaje_entrante("hola", de="56911111111")).encode()
    assert c.post("/webhook/whatsapp", content=cuerpo, headers={"X-Hub-Signature-256": "sha256=falsa"}).status_code == 401
    firma = "sha256=" + hmac.new(b"SECRETO", cuerpo, hashlib.sha256).hexdigest()
    r = c.post("/webhook/whatsapp", content=cuerpo, headers={"X-Hub-Signature-256": firma, "Content-Type": "application/json"})
    assert r.status_code == 200
    assert len(wa.enviados) == 1


def test_app_sin_secreto_no_arranca(Sesion):
    with pytest.raises(ValueError, match="WHATSAPP_APP_SECRET"):
        crear_app(Sesion, WhatsAppFalso(), verify_token="x", app_secret="")


def test_descargar_media_en_dos_pasos():
    def handler(request):
        assert request.headers["Authorization"] == "Bearer T"
        if request.url.path.endswith("/MEDIA1"):
            return httpx.Response(200, json={"url": "https://lookaside.fbsbx.com/archivo", "mime_type": "application/pdf", "file_size": 10})
        return httpx.Response(200, content=b"%PDF-1.7 hola")

    wa = ClienteWhatsApp("T", "1", http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert wa.descargar_media("MEDIA1") == (b"%PDF-1.7 hola", "application/pdf")


def test_descargar_media_rechaza_archivos_grandes():
    wa = ClienteWhatsApp("T", "1", http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"url": "https://x", "file_size": 50_000_000}))))
    with pytest.raises(ErrorWhatsApp, match="demasiado grande"):
        wa.descargar_media("MEDIA1")


# --- Copia del resumen por correo ---

class CorreoFalso:
    def __init__(self, falla=False):
        self.enviados, self.falla = [], falla

    def enviar(self, para, asunto, texto, html=None, encabezados=None):
        from licita.correo import ErrorCorreo

        if self.falla:
            raise ErrorCorreo("SMTP caído")
        self.enviados.append((para, asunto, texto, html, encabezados))
        return "<id@calza.cl>"


def _con_correo(escenario):
    s, e = escenario
    e.email = "contacto@aseosur.cl"
    s.commit()
    return s, e


def test_resumen_tambien_llega_por_correo_con_la_misma_numeracion(escenario):
    s, e = _con_correo(escenario)
    wa, correo = WhatsAppFalso(), CorreoFalso()
    r = enviar_resumenes(s, wa, momento=MOMENTO, correo=correo, url_publica="https://calza.cl", whatsapp_publico="56900000000")
    assert (r.plantillas, r.correos) == (1, 1)
    [(para, asunto, texto, html, encabezados)] = correo.enviados
    assert para == "contacto@aseosur.cl" and asunto == "2 licitaciones nuevas para Aseo Sur · 7 de octubre"
    assert "1. Adquisición de insumos de aseo para CESFAM (92% de calce)" in texto
    assert "https://calza.cl/licitacion/1234-56-LE26" in texto and 'href="https://calza.cl/licitacion/1234-56-LE26"' in html
    assert "escribe el número de la licitación al WhatsApp" in texto and "https://wa.me/56900000000" in html
    baja = f"https://calza.cl/correo/baja/{e.token_correo}"
    assert len(e.token_correo) >= 20 and baja in texto and baja in html
    assert encabezados == {"List-Unsubscribe": f"<{baja}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    assert [c.posicion_resumen for c in s.query(Calce).order_by(Calce.puntaje.desc())] == [1, 2]


def test_si_whatsapp_falla_el_correo_basta_y_no_se_repite(escenario):
    s, e = _con_correo(escenario)
    correo = CorreoFalso()
    r = enviar_resumenes(s, WhatsAppFalso(falla=True), momento=MOMENTO, correo=correo, url_publica="https://calza.cl")
    assert (r.errores, r.correos) == (1, 1)
    assert s.query(Calce).filter(Calce.notificado.is_(True)).count() == 2


def test_si_fallan_ambos_canales_se_reintenta_al_dia_siguiente(escenario):
    s, e = _con_correo(escenario)
    r = enviar_resumenes(s, WhatsAppFalso(falla=True), momento=MOMENTO, correo=CorreoFalso(falla=True), url_publica="https://calza.cl")
    assert (r.errores, r.errores_correo) == (1, 1)
    assert s.query(Calce).filter(Calce.notificado.is_(True)).count() == 0


def test_correo_respeta_su_baja_y_llega_aunque_haya_baja_de_whatsapp(escenario):
    s, e = _con_correo(escenario)
    e.whatsapp_activo = False
    s.commit()
    wa, correo = WhatsAppFalso(), CorreoFalso()
    assert enviar_resumenes(s, wa, momento=MOMENTO, correo=correo, url_publica="https://calza.cl").correos == 1
    assert wa.enviados == []
    e.resumen_por_correo = False
    s.add(Calce(empresa_id=e.id, licitacion_codigo="3456-7-LP26", puntaje=80, razon="Calza."))
    s.commit()
    r = enviar_resumenes(s, wa, momento=MOMENTO, correo=correo, url_publica="https://calza.cl")
    assert r.correos == 0 and len(correo.enviados) == 1  # sin canales activos: no se envía nada


def test_cliente_de_correo_agrega_encabezados_de_baja():
    from licita.correo import ClienteCorreo

    c = ClienteCorreo("smtp.gmail.com", 587, "u", "c", "hola@calza.cl")
    m = c.mensaje("a@b.cl", "Asunto", "texto", encabezados={"List-Unsubscribe": "<https://calza.cl/correo/baja/x>"})
    assert m["List-Unsubscribe"] == "<https://calza.cl/correo/baja/x>"



# --- 👍/👎 en el detalle ---

def test_tras_el_detalle_pregunta_si_sirve_y_guarda_la_valoracion(escenario):
    from licita.conversacion import responder

    s, e = escenario
    wa = WhatsAppFalso()
    enviar_resumenes(s, wa, momento=MOMENTO)
    procesar_webhook(s, wa, mensaje_entrante(texto="1"), momento=MOMENTO)
    [(tel, texto, botones)] = wa.botones
    assert "¿Te sirve esta licitación?" in texto
    assert botones == [("VALOR:+:1234-56-LE26", "👍 Me sirve"), ("VALOR:-:1234-56-LE26", "👎 No me sirve"),
                       ("POSTULO:1234-56-LE26", "📌 Voy a postular")]
    assert all(len(titulo) <= 20 for _, titulo in botones)  # límite de WhatsApp

    procesar_webhook(s, wa, mensaje_entrante(payload="VALOR:-:1234-56-LE26"), momento=MOMENTO)
    _, texto, botones = wa.botones[-1]
    assert "¿Por qué no te sirve?" in texto
    assert [titulo for _, titulo in botones] == ["No es mi rubro", "Monto o plazo", "Otra razón"]
    procesar_webhook(s, wa, mensaje_entrante(payload="MOTIVO:rubro:1234-56-LE26"), momento=MOMENTO)
    assert "*PERFIL*" in wa.enviados[-1][2]
    calce = s.query(Calce).filter_by(licitacion_codigo="1234-56-LE26").one()
    assert (calce.valoracion, calce.motivo_valoracion) == (-1, "rubro") and calce.valorado_en == MOMENTO

    assert responder(s, e, "boton", "VALOR:+:2345-12-L126", momento=MOMENTO) == [
        "¡Gracias! Te seguiré mostrando licitaciones como esta. 🙌"]
    assert s.query(Calce).filter_by(licitacion_codigo="2345-12-L126").one().valoracion == 1
    assert "No encontré" in responder(s, e, "boton", "VALOR:+:NO-EXISTE", momento=MOMENTO)[0]


def test_cliente_envia_botones_con_formato_de_meta():
    capturado = {}

    def handler(request):
        capturado["json"] = json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "wamid.B"}]})

    wa = ClienteWhatsApp("T", "PHONE", http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert wa.enviar_botones("+56 9 8929 9524", "¿Te sirve?", [("VALOR:+:X", "👍 Me sirve")]) == "wamid.B"
    assert capturado["json"]["type"] == "interactive"
    assert capturado["json"]["interactive"]["action"]["buttons"] == [
        {"type": "reply", "reply": {"id": "VALOR:+:X", "title": "👍 Me sirve"}}]


# --- Mensajes libres: la IA interpreta qué quiso decir el cliente ---

class IAIntencion:
    def __init__(self, intencion="conversacion", numero=None, respuesta="", falla=False, perfil=""):
        from licita.ia import IntencionMensaje

        self.resultado = IntencionMensaje(intencion=intencion, numero=numero, respuesta=respuesta, perfil=perfil)
        self.falla = falla
        self.mensajes = []

    def interpretar_mensaje(self, texto, contexto):
        from licita.ia import ErrorIA

        self.mensajes.append((texto, contexto))
        if self.falla:
            raise ErrorIA("caída")
        return self.resultado

    def extraer_perfil(self, descripcion):
        from licita.ia import PerfilExtraido

        return PerfilExtraido(rubros=["construcción"], palabras_clave=["corte de hormigón", "perforación de hormigón"])


def _empresa_con_resumen(s, cliente_mp):
    sincronizar_licitaciones(s, cliente_mp, date(2026, 10, 6))
    e = Empresa(nombre="Aseo Sur", descripcion="Insumos de aseo", regiones=[], palabras_clave=["aseo"], whatsapp=TEL)
    s.add(e)
    s.commit()
    s.add(Calce(empresa_id=e.id, licitacion_codigo="1234-56-LE26", puntaje=92, razon="Es tu rubro."))
    s.commit()
    enviar_resumenes(s, WhatsAppFalso(), momento=MOMENTO)
    return e


def test_mensaje_libre_se_interpreta_y_responde_con_la_funcion(Sesion, cliente_mp):
    from licita.conversacion import responder

    s = Sesion()
    e = _empresa_con_resumen(s, cliente_mp)
    ia = IAIntencion("cambiar_perfil")
    [texto] = responder(s, e, "texto", "también vendo uniformes, me pueden mandar de eso?", url_publica="https://calza.cl",
                        momento=MOMENTO, ia=ia)
    assert "/cuenta/" in texto and "#perfil" in texto
    assert "Insumos de aseo" in ia.mensajes[0][1] and TEL not in ia.mensajes[0][1]  # contexto sin datos personales

    ia = IAIntencion("ver_licitacion", numero=1)
    respuesta = responder(s, e, "texto", "quiero ver la primera", momento=MOMENTO, ia=ia)
    assert "1234-56-LE26" in respuesta[0]

    ia = IAIntencion("conversacion", respuesta="¡Hola! Cada mañana te envío las licitaciones de tu rubro.")
    [texto] = responder(s, e, "texto", "cómo funciona esto?", momento=MOMENTO, ia=ia)
    assert texto.startswith("¡Hola! Cada mañana") and "*AYUDA*" in texto


def test_baja_interpretada_pide_confirmacion_y_la_ia_caida_muestra_el_menu(Sesion, cliente_mp):
    from licita.conversacion import TEXTO_AYUDA, responder

    s = Sesion()
    e = _empresa_con_resumen(s, cliente_mp)
    [texto] = responder(s, e, "texto", "ya no quiero que me lleguen mensajes", momento=MOMENTO, ia=IAIntencion("dar_de_baja"))
    assert "responde *BAJA*" in texto and e.whatsapp_activo  # no se da de baja sin la palabra exacta

    assert responder(s, e, "texto", "asdf qwerty", momento=MOMENTO, ia=IAIntencion(falla=True)) == [TEXTO_AYUDA]
    assert responder(s, e, "texto", "asdf qwerty", momento=MOMENTO) == [TEXTO_AYUDA]  # sin IA, como antes

    ia = IAIntencion()
    assert responder(s, e, "texto", "Gracias!", momento=MOMENTO, ia=ia) == ["¡De nada! 🙌 Cualquier cosa, escríbeme."]
    assert responder(s, e, "texto", "ayuda", momento=MOMENTO, ia=ia) == [TEXTO_AYUDA]
    assert ia.mensajes == []  # lo simple no gasta IA


def _ya_avisadas_hace(s, dias):
    for c in s.query(Calce):
        c.notificado, c.notificado_en = True, MOMENTO - timedelta(days=dias)
    s.commit()


def test_dias_sin_novedades_avisa_que_sigue_buscando_una_vez_por_semana(escenario):
    s, e = escenario
    _ya_avisadas_hace(s, 6)
    e.ultimo_mensaje_entrante = MOMENTO - timedelta(hours=2)  # ventana abierta: el texto es gratis
    s.commit()
    wa = WhatsAppFalso()
    r = enviar_resumenes(s, wa, momento=MOMENTO)
    assert (r.sin_novedades, r.avisos_sin_novedades, r.plantillas) == (1, 1, 0)
    [(tipo, telefono, texto)] = wa.enviados
    assert tipo == "texto" and "no apareció ninguna licitación nueva" in texto and "*PERFIL*" in texto
    assert e.aviso_sin_novedades_en == MOMENTO
    # Al día siguiente no se repite.
    e.ultimo_mensaje_entrante = MOMENTO + timedelta(days=1)
    s.commit()
    assert enviar_resumenes(s, wa, momento=MOMENTO + timedelta(days=1, hours=1)).avisos_sin_novedades == 0


def test_sin_novedades_hace_poco_o_sin_canal_gratis_no_avisa(escenario):
    s, e = escenario
    _ya_avisadas_hace(s, 2)
    e.ultimo_mensaje_entrante = MOMENTO - timedelta(hours=2)
    s.commit()
    wa = WhatsAppFalso()
    assert enviar_resumenes(s, wa, momento=MOMENTO).avisos_sin_novedades == 0  # solo 2 días sin novedades
    _ya_avisadas_hace(s, 6)
    e.ultimo_mensaje_entrante = None  # ventana cerrada y sin correo: no se paga una plantilla por esto
    s.commit()
    assert enviar_resumenes(s, wa, momento=MOMENTO).avisos_sin_novedades == 0
    assert wa.enviados == [] and e.aviso_sin_novedades_en is None
    # Con correo, el aviso llega por ahí, con su enlace de baja.
    e.email = "contacto@aseosur.cl"
    s.commit()
    correo = CorreoFalso()
    r = enviar_resumenes(s, wa, momento=MOMENTO, correo=correo, url_publica="https://calza.cl")
    assert r.avisos_sin_novedades == 1 and wa.enviados == []
    [(para, asunto, texto, html, encabezados)] = correo.enviados
    assert asunto == "Sigo buscando licitaciones para Aseo Sur" and html is None
    assert f"https://calza.cl/correo/baja/{e.token_correo}" in texto and "List-Unsubscribe" in encabezados


def test_el_cliente_ajusta_su_perfil_escribiendo_lo_que_hace(Sesion, cliente_mp):
    from licita.conversacion import PERFIL_NO, PERFIL_SI, Botones, responder

    s = Sesion()
    e = _empresa_con_resumen(s, cliente_mp)
    s.add(Calce(empresa_id=e.id, licitacion_codigo="2345-12-L126", puntaje=65, razon="Genérica."))  # aún no enviada
    s.commit()
    ia = IAIntencion("cambiar_perfil", perfil="Perforaciones y cortes de hormigón para obras")
    [propuesta] = responder(s, e, "texto", "Perforaciones y cortes de hormigon", momento=MOMENTO, ia=ia)
    assert isinstance(propuesta, Botones) and "*Perforaciones y cortes de hormigón para obras*" in propuesta.texto
    assert [b[0] for b in propuesta.botones] == [PERFIL_SI, PERFIL_NO]
    assert e.descripcion == "Insumos de aseo"  # todavía no cambia: falta que lo confirme

    [listo] = responder(s, e, "boton", PERFIL_SI, momento=MOMENTO, ia=ia)
    assert listo.startswith("Listo ✅") and e.descripcion == "Perforaciones y cortes de hormigón para obras"
    assert "corte de hormigón" in e.palabras_clave and e.perfil_propuesto == ""
    # Lo que estaba preparado con el perfil anterior se vuelve a evaluar; lo ya enviado se conserva.
    assert [c.licitacion_codigo for c in s.query(Calce).filter_by(empresa_id=e.id)] == ["1234-56-LE26"]


def test_el_cliente_puede_rechazar_el_perfil_propuesto(Sesion, cliente_mp):
    from licita.conversacion import PERFIL_NO, PERFIL_SI, responder

    s = Sesion()
    e = _empresa_con_resumen(s, cliente_mp)
    ia = IAIntencion("cambiar_perfil", perfil="Venta de uniformes y ropa corporativa")
    responder(s, e, "texto", "también hago uniformes", momento=MOMENTO, ia=ia)
    [texto] = responder(s, e, "boton", PERFIL_NO, momento=MOMENTO, ia=ia)
    assert texto.startswith("Ok, no cambié nada") and e.descripcion == "Insumos de aseo"
    [texto] = responder(s, e, "boton", PERFIL_SI, momento=MOMENTO, ia=ia)  # botón viejo: no hay nada pendiente
    assert texto.startswith("No tengo un cambio pendiente") and e.descripcion == "Insumos de aseo"


def test_una_instruccion_de_busqueda_no_reemplaza_el_perfil(Sesion, cliente_mp):
    """Caso real: "Busca solo los productos especificados" se propuso como perfil, el cliente lo aceptó y su
    descripción quedó reemplazada por esa frase."""
    from licita.conversacion import responder
    from licita.conversacion import Botones

    s = Sesion()
    e = _empresa_con_resumen(s, cliente_mp)
    ia = IAIntencion("cambiar_perfil", perfil="Busca solo los productos especificados")
    respuestas = responder(s, e, "texto", "Busca solo los productos especificados", momento=MOMENTO, ia=ia)
    assert e.perfil_propuesto == "" and e.descripcion == "Insumos de aseo"
    assert not any(isinstance(r, Botones) for r in respuestas)  # se le pide describir su negocio, sin botón Sí/No


def test_audios_e_imagenes_reciben_una_respuesta_y_no_el_menu(Sesion, cliente_mp):
    from licita.conversacion import responder

    s = Sesion()
    e = _empresa_con_resumen(s, cliente_mp)
    [texto] = responder(s, e, "audio", "", momento=MOMENTO, ia=IAIntencion())
    assert "no puedo escuchar audios" in texto and "qué vende o hace tu empresa" in texto
    [texto] = responder(s, e, "image", "", momento=MOMENTO)
    assert "PDF o Word" in texto
