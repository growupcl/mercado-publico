from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from licita.avisos import avisar_cobros_rechazados, fecha_larga
from licita.suscripciones import DIAS_GRACIA_RENOVACION
from licita.db import Empresa, MensajeWhatsApp, Pago, Suscripcion, ahora
from licita.mercadopago import CobroMP
from licita.servidor import crear_app
from licita.web import crear_router_web
from licita.correo import ClienteCorreo, ErrorCorreo
from licita.whatsapp import ErrorWhatsApp
from test_web import SECRETO, IAFalsa, MPFalso, _aviso, _registrar, _suscribir


class WAFalso:
    def __init__(self):
        self.enviados = []
        self.falla = False

    def enviar_texto(self, tel, texto):
        if self.falla:
            raise ErrorWhatsApp("caído")
        self.enviados.append(("texto", texto))
        return "w"

    def enviar_plantilla(self, tel, nombre, *, idioma="es", parametros=None, payloads_botones=None):
        if self.falla:
            raise ErrorWhatsApp("caído")
        self.enviados.append(("plantilla", nombre, parametros, payloads_botones))
        return "w"


class CorreoFalso:
    def __init__(self):
        self.enviados = []
        self.falla = False

    def enviar(self, para, asunto, texto, html=None):
        if self.falla:
            raise ErrorCorreo("SMTP caído")
        self.enviados.append((para, asunto, texto, html))
        return "<id@calza.cl>"


@pytest.fixture
def entorno(Sesion):
    mp, wa = MPFalso(), WAFalso()
    router = crear_router_web(Sesion, mp=mp, ia=IAFalsa(), url_publica="https://calza.cl", mp_webhook_secreto=SECRETO, wa=wa)
    cliente = TestClient(crear_app(Sesion, router_web=router))
    _, token = _registrar(cliente)
    _suscribir(cliente, token, "pyme", "mensual")
    mp.estados["PRE1"] = "authorized"
    _aviso(cliente, "subscription_preapproval", "PRE1")
    return cliente, Sesion, mp, wa, token


def _rechazo(cliente, mp, cobro_id, suscripcion="PRE1", monto=19990):
    mp.cobros[cobro_id] = CobroMP(id=cobro_id, suscripcion_id=suscripcion, estado_pago="rejected", monto=monto)
    assert _aviso(cliente, "subscription_authorized_payment", cobro_id).text == "ok"


def test_cobro_rechazado_avisa_con_plantilla_si_la_ventana_esta_cerrada(entorno):
    cliente, Sesion, mp, wa, token = entorno
    _rechazo(cliente, mp, "R1")
    assert len(wa.enviados) == 1
    tipo, nombre, parametros, botones = wa.enviados[0]
    assert (tipo, nombre, botones) == ("plantilla", "cobro_rechazado", ["CUENTA"])
    with Sesion() as s:
        limite = fecha_larga(s.query(Suscripcion).one().vigente_hasta + timedelta(days=DIAS_GRACIA_RENOVACION))
    assert parametros == ["Aseo Sur", "Pyme mensual", limite]
    with Sesion() as s:
        assert s.query(Pago).one().aviso_enviado_en is not None
        assert s.query(MensajeWhatsApp).filter_by(tipo="plantilla").count() == 1
    # "Mi cuenta" muestra el aviso.
    assert "No pudimos cobrar tu plan" in cliente.get(f"/cuenta/{token}").text


def test_con_ventana_abierta_envia_texto_con_enlace_a_la_cuenta(entorno):
    cliente, Sesion, mp, wa, _ = entorno
    with Sesion() as s:
        s.query(Empresa).one().ultimo_mensaje_entrante = ahora() - timedelta(hours=2)
        s.commit()
    _rechazo(cliente, mp, "R1")
    tipo, texto = wa.enviados[0]
    assert tipo == "texto" and "no pudimos cobrar tu plan Pyme mensual" in texto
    enlace = texto.split("https://calza.cl")[1].strip()
    assert cliente.get(enlace).status_code == 200  # el enlace funciona
    with Sesion() as s:  # el enlace privado no queda guardado en el registro de mensajes
        assert "/cuenta/" not in s.query(MensajeWhatsApp).filter_by(direccion="saliente").one().contenido


def test_no_repite_el_aviso_en_los_reintentos(entorno):
    cliente, Sesion, mp, wa, _ = entorno
    _rechazo(cliente, mp, "R1")
    _rechazo(cliente, mp, "R2")  # Mercado Pago reintenta al día siguiente: no se vuelve a avisar
    assert len(wa.enviados) == 1
    with Sesion() as s:
        s.query(Pago).filter_by(mp_cobro_id="R1").one().aviso_enviado_en = ahora() - timedelta(days=4)
        s.query(Pago).filter_by(mp_cobro_id="R2").one().aviso_enviado_en = ahora() - timedelta(days=4)
        s.commit()
    _rechazo(cliente, mp, "R3")  # pasados 3 días desde el último aviso, sí se avisa
    assert len(wa.enviados) == 2


def test_no_avisa_si_un_cobro_posterior_se_aprobo_o_si_cancelo(entorno):
    cliente, Sesion, mp, wa, token = entorno
    wa.falla = True
    _rechazo(cliente, mp, "R1")  # el aviso falla y queda pendiente
    mp.cobros["OK1"] = CobroMP(id="OK1", suscripcion_id="PRE1", estado_pago="approved", monto=19990)
    _aviso(cliente, "subscription_authorized_payment", "OK1")
    wa.falla = False
    with Sesion() as s:
        assert avisar_cobros_rechazados(s, wa, url_publica="https://calza.cl").total == 0
    assert wa.enviados == []
    assert "No pudimos cobrar tu plan" not in cliente.get(f"/cuenta/{token}").text

    cliente.post(f"/cuenta/{token}/cancelar")
    _rechazo(cliente, mp, "R2")
    assert wa.enviados == []


def test_si_whatsapp_falla_se_reintenta_despues(entorno):
    cliente, Sesion, mp, wa, _ = entorno
    wa.falla = True
    _rechazo(cliente, mp, "R1")
    with Sesion() as s:
        assert s.query(Pago).one().aviso_enviado_en is None
    wa.falla = False
    with Sesion() as s:
        assert avisar_cobros_rechazados(s, wa, url_publica="https://calza.cl").whatsapp == 1


def test_respeta_la_baja_de_whatsapp(entorno):
    cliente, Sesion, mp, wa, _ = entorno
    with Sesion() as s:
        s.query(Empresa).one().whatsapp_activo = False
        s.commit()
    _rechazo(cliente, mp, "R1")
    assert wa.enviados == []


# --- Aviso por correo ---

@pytest.fixture
def con_correo(Sesion):
    mp, wa, correo = MPFalso(), WAFalso(), CorreoFalso()
    router = crear_router_web(Sesion, mp=mp, ia=IAFalsa(), url_publica="https://calza.cl", mp_webhook_secreto=SECRETO,
                              wa=wa, correo=correo)
    cliente = TestClient(crear_app(Sesion, router_web=router))
    _, token = _registrar(cliente)
    assert "Tu cuenta de Calza está lista" in correo.enviados[0][1]  # bienvenida al registrarse
    correo.enviados.clear()
    _suscribir(cliente, token, "pyme", "mensual")
    mp.estados["PRE1"] = "authorized"
    _aviso(cliente, "subscription_preapproval", "PRE1")
    return cliente, Sesion, mp, wa, correo


def test_cobro_rechazado_avisa_por_whatsapp_y_por_correo(con_correo):
    cliente, Sesion, mp, wa, correo = con_correo
    _rechazo(cliente, mp, "R1")
    assert len(wa.enviados) == 1
    [(para, asunto, texto, html)] = correo.enviados
    assert para == "contacto@aseosur.cl" and asunto == "No pudimos cobrar tu plan Pyme mensual de Calza"
    with Sesion() as s:
        sus = s.query(Suscripcion).one()
        limite = fecha_larga(sus.vigente_hasta + timedelta(days=DIAS_GRACIA_RENOVACION))
        pago = s.query(Pago).one()
        assert pago.aviso_enviado_en is not None and pago.aviso_correo_en is not None
    assert f"antes del {limite}" in texto and f"antes del {limite}" in html
    # El enlace del correo abre la cuenta.
    enlace = texto.split("https://calza.cl/cuenta/")[1].split()[0]
    assert cliente.get(f"/cuenta/{enlace}").status_code == 200
    assert f'href="https://calza.cl/cuenta/{enlace}"' in html


def test_si_el_correo_falla_se_reintenta_solo_el_correo(con_correo):
    cliente, Sesion, mp, wa, correo = con_correo
    correo.falla = True
    _rechazo(cliente, mp, "R1")
    assert len(wa.enviados) == 1 and correo.enviados == []
    correo.falla = False
    with Sesion() as s:
        r = avisar_cobros_rechazados(s, wa, url_publica="https://calza.cl", correo=correo)
    assert (r.whatsapp, r.correos) == (0, 1) and len(wa.enviados) == 1


def test_con_baja_de_whatsapp_igual_llega_el_correo(con_correo):
    cliente, Sesion, mp, wa, correo = con_correo
    with Sesion() as s:
        s.query(Empresa).one().whatsapp_activo = False
        s.commit()
    _rechazo(cliente, mp, "R1")
    assert wa.enviados == [] and len(correo.enviados) == 1


def test_no_repite_correos_en_los_reintentos_ni_avisa_cobros_viejos(con_correo):
    cliente, Sesion, mp, wa, correo = con_correo
    _rechazo(cliente, mp, "R1")
    _rechazo(cliente, mp, "R2")  # reintento de Mercado Pago el mismo día
    assert len(correo.enviados) == 1
    with Sesion() as s:
        s.query(Pago).filter_by(mp_cobro_id="R2").one().aviso_correo_en = None
        viejo = s.query(Pago).filter_by(mp_cobro_id="R2").one()
        viejo.creado_en = ahora() - timedelta(days=8)
        s.commit()
        assert avisar_cobros_rechazados(s, wa, url_publica="https://calza.cl", correo=correo).total == 0
        assert s.query(Pago).filter_by(mp_cobro_id="R2").one().aviso_correo_en is not None


def test_correo_html_escapa_el_nombre():
    from licita.avisos import correo_cobro_rechazado

    e = Empresa(nombre="Aseo <Sur> & Cía", descripcion="x")
    _, texto, html = correo_cobro_rechazado(e, "Pro mensual", "1 de noviembre de 2026", "https://calza.cl/cuenta/abc")
    assert "Aseo &lt;Sur&gt; &amp; Cía" in html and "Hola Aseo <Sur> & Cía:" in texto


class SMTPFalso:
    instancias = []

    def __init__(self, host, puerto, timeout=None):
        self.host, self.puerto, self.pasos = host, puerto, []
        SMTPFalso.instancias.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.pasos.append("quit")

    def starttls(self, context=None):
        self.pasos.append("starttls")

    def login(self, usuario, clave):
        self.pasos.append(("login", usuario))

    def send_message(self, m):
        self.pasos.append(("enviar", m["From"], m["To"], m["Subject"]))
        self.mensaje = m


def test_cliente_smtp_usa_starttls_y_remitente(monkeypatch):
    import smtplib

    monkeypatch.setattr(smtplib, "SMTP", SMTPFalso)
    c = ClienteCorreo("smtp.gmail.com", 587, "matias@calza.cl", "clave-app", "hola@calza.cl")
    mid = c.enviar("cliente@pyme.cl", "Asunto", "Texto", "<p>Texto</p>")
    smtp = SMTPFalso.instancias[-1]
    assert (smtp.host, smtp.puerto) == ("smtp.gmail.com", 587)
    assert smtp.pasos[:2] == ["starttls", ("login", "matias@calza.cl")]
    assert smtp.pasos[2] == ("enviar", "Calza <hola@calza.cl>", "cliente@pyme.cl", "Asunto")
    assert mid.endswith("@calza.cl>") and smtp.mensaje["Reply-To"] == "hola@calza.cl"
    assert smtp.mensaje.get_body(("html",)).get_content().strip() == "<p>Texto</p>"


def test_error_smtp_se_informa(monkeypatch):
    import smtplib

    def caido(*a, **k):
        raise smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")

    monkeypatch.setattr(smtplib, "SMTP", caido)
    with pytest.raises(ErrorCorreo, match="cliente@pyme.cl"):
        ClienteCorreo("smtp.gmail.com", 587, "u", "c", "hola@calza.cl").enviar("cliente@pyme.cl", "a", "b")


# --- Fin de la prueba ---

from licita.avisos import avisar_fin_de_prueba  # noqa: E402
from licita.suscripciones import revisar_vencimientos  # noqa: E402


@pytest.fixture
def en_prueba(Sesion):
    """Empresa recién registrada (prueba de 14 días), sin suscripción en Mercado Pago."""
    wa, correo = WAFalso(), CorreoFalso()
    router = crear_router_web(Sesion, mp=MPFalso(), ia=IAFalsa(), url_publica="https://calza.cl", mp_webhook_secreto=SECRETO)
    cliente = TestClient(crear_app(Sesion, router_web=router))
    _registrar(cliente)
    with Sesion() as s:
        fin = s.query(Suscripcion).one().vigente_hasta
    return cliente, Sesion, wa, correo, fin


def _avisar(Sesion, wa, correo, momento):
    with Sesion() as s:
        return avisar_fin_de_prueba(s, wa, url_publica="https://calza.cl", correo=correo, momento=momento)


def test_avisa_dos_dias_antes_de_que_termine_la_prueba_una_sola_vez(en_prueba):
    cliente, Sesion, wa, correo, fin = en_prueba
    assert _avisar(Sesion, wa, correo, fin - timedelta(days=3)).total == 0  # todavía no
    r = _avisar(Sesion, wa, correo, fin - timedelta(days=1, hours=23))
    assert (r.whatsapp, r.correos) == (1, 1)
    [(tipo, nombre, parametros, botones)] = wa.enviados
    assert (tipo, nombre, parametros, botones) == ("plantilla", "fin_prueba", ["Aseo Sur", fecha_larga(fin)], ["CUENTA"])
    [(para, asunto, texto, html)] = correo.enviados
    assert para == "contacto@aseosur.cl" and asunto == f"Tu prueba de Calza termina el {fecha_larga(fin)}"
    assert "precio fundador de $39.990" in texto and "precio fundador de $39.990" in html
    assert "no aparecieron licitaciones que calcen con tu perfil" in texto and "PERFIL" in texto
    enlace = texto.split("https://calza.cl/cuenta/")[1].split()[0]
    assert cliente.get(f"/cuenta/{enlace}").status_code == 200 and f'href="https://calza.cl/cuenta/{enlace}"' in html
    assert _avisar(Sesion, wa, correo, fin - timedelta(days=1)).total == 0  # no se repite


def test_con_ventana_abierta_el_aviso_va_como_texto_con_enlace(en_prueba):
    cliente, Sesion, wa, correo, fin = en_prueba
    momento = fin - timedelta(days=2)
    with Sesion() as s:
        s.query(Empresa).one().ultimo_mensaje_entrante = momento - timedelta(hours=1)
        s.commit()
    _avisar(Sesion, wa, None, momento)
    [(tipo, texto)] = wa.enviados
    assert tipo == "texto" and "tu prueba gratuita de Calza termina el" in texto
    assert cliente.get(texto.split("https://calza.cl")[1].split()[0]).status_code == 200
    with Sesion() as s:
        assert "/cuenta/" not in s.query(MensajeWhatsApp).filter_by(direccion="saliente").one().contenido


def test_el_aviso_de_fin_de_prueba_cuenta_lo_que_calza_encontro(en_prueba):
    from licita.avisos import logros_prueba
    from licita.db import Calce, Licitacion, Postulacion

    cliente, Sesion, wa, correo, fin = en_prueba
    with Sesion() as s:
        e = s.query(Empresa).one()
        s.add_all([Licitacion(codigo=f"L-{i}") for i in range(4)])
        s.flush()
        s.add_all([Calce(empresa_id=e.id, licitacion_codigo=f"L-{i}", puntaje=80, notificado=i < 3,
                         valoracion=1 if i == 0 else None) for i in range(4)])
        s.add(Postulacion(empresa_id=e.id, licitacion_codigo="L-0"))
        s.commit()
        assert logros_prueba(s, e) == ("En tu prueba te avisé 3 licitaciones que calzan con tu negocio, "
                                       "1 te sirvió y agendaste 1 para postular.")
        s.query(Postulacion).delete()
        s.query(Calce).update({"valoracion": None})
        s.commit()
        assert logros_prueba(s, e) == "En tu prueba te avisé 3 licitaciones que calzan con tu negocio."
    _avisar(Sesion, wa, correo, fin - timedelta(days=1))
    [(_, _, texto, html)] = correo.enviados
    assert "te avisé 3 licitaciones" in texto and "te avisé 3 licitaciones" in html


def test_con_tarjeta_registrada_avisa_el_primer_cobro(en_prueba):
    from licita.db import MandatoPago

    _, Sesion, wa, correo, fin = en_prueba
    with Sesion() as s:
        sus = s.query(Suscripcion).one()
        m = MandatoPago(empresa_id=sus.empresa_id, referencia="R1", plan="pro", periodicidad="mensual", monto=39990,
                        estado="authorized")
        s.add(m)
        s.flush()
        sus.mandato_activo_id = m.id
        s.commit()
    r = _avisar(Sesion, wa, correo, fin - timedelta(days=1))
    # Sin ventana abierta no hay plantilla aprobada para este aviso: va solo por correo.
    assert (r.whatsapp, r.correos) == (0, 1) and wa.enviados == []
    [(_, asunto, texto, html)] = correo.enviados
    assert asunto == f"Tu prueba de Calza termina el {fecha_larga(fin)}: primer cobro de $39.990"
    assert "plan Pro mensual" in texto and "cancela la renovación antes" in texto and "$39.990" in html
    assert _avisar(Sesion, wa, correo, fin - timedelta(hours=12)).total == 0  # una sola vez


def test_si_fallan_ambos_canales_se_reintenta(en_prueba):
    _, Sesion, wa, correo, fin = en_prueba
    wa.falla = correo.falla = True
    assert _avisar(Sesion, wa, correo, fin - timedelta(days=2)).total == 0
    wa.falla = correo.falla = False
    assert _avisar(Sesion, wa, correo, fin - timedelta(days=1)).total == 2


def test_con_baja_de_whatsapp_solo_va_el_correo(en_prueba):
    _, Sesion, wa, correo, fin = en_prueba
    with Sesion() as s:
        s.query(Empresa).one().whatsapp_activo = False
        s.commit()
    r = _avisar(Sesion, wa, correo, fin - timedelta(days=2))
    assert (r.whatsapp, r.correos) == (0, 1) and wa.enviados == []


def test_avisa_cuando_la_prueba_termino_y_no_si_es_atrasado(en_prueba):
    _, Sesion, wa, correo, fin = en_prueba
    with Sesion() as s:
        s.query(Suscripcion).one().aviso_fin_prueba_en = fin - timedelta(days=3)  # ya se avisó antes
        s.commit()
        revisar_vencimientos(s, momento=fin + timedelta(hours=5))
    r = _avisar(Sesion, wa, correo, fin + timedelta(hours=12))
    assert (r.whatsapp, r.correos) == (1, 1)
    [(_, nombre, parametros, _)] = wa.enviados
    assert nombre == "suscripcion_terminada" and parametros == ["Aseo Sur", "prueba gratuita", fecha_larga(fin)]
    [(_, asunto, texto, _)] = correo.enviados
    assert asunto == "Tu prueba gratuita de Calza terminó" and "responde este correo" in texto
    assert _avisar(Sesion, wa, correo, fin + timedelta(days=1)).total == 0  # no se repite


def test_aviso_de_terminada_atrasado_no_se_envia(en_prueba):
    _, Sesion, wa, correo, fin = en_prueba
    with Sesion() as s:
        s.query(Suscripcion).one().aviso_fin_prueba_en = fin
        revisar_vencimientos(s, momento=fin + timedelta(hours=5))
    assert _avisar(Sesion, wa, correo, fin + timedelta(days=5)).total == 0
    with Sesion() as s:
        assert s.query(Suscripcion).one().aviso_vencida_en is not None


def test_plan_pagado_que_vence_dice_el_plan_y_se_rearma_al_volver_a_pagar(entorno):
    cliente, Sesion, mp, wa, _ = entorno  # Pyme mensual con renovación automática
    mp.cobros["C1"] = CobroMP(id="C1", suscripcion_id="PRE1", estado_pago="approved", monto=19990)
    _aviso(cliente, "subscription_authorized_payment", "C1")
    with Sesion() as s:
        sus = s.query(Suscripcion).one()
        sus.mandato_activo_id, sus.aviso_vencida_en = None, ahora()  # canceló; un aviso viejo ya enviado
        fin = sus.vigente_hasta
        s.commit()
    mp.cobros["C2"] = CobroMP(id="C2", suscripcion_id="PRE1", estado_pago="approved", monto=19990)
    _aviso(cliente, "subscription_authorized_payment", "C2")  # vuelve a pagar: el aviso se rearma
    with Sesion() as s:
        sus = s.query(Suscripcion).one()
        assert sus.aviso_vencida_en is None
        sus.mandato_activo_id = None
        fin = sus.vigente_hasta
        s.commit()
        revisar_vencimientos(s, momento=fin + timedelta(hours=1))
    wa.enviados.clear()
    r = _avisar(Sesion, wa, None, fin + timedelta(hours=6))
    assert r.whatsapp == 1 and wa.enviados[0][2] == ["Aseo Sur", "plan Pyme mensual", fecha_larga(fin)]
