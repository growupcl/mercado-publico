"""Sitio web: registro, cuenta y suscripciones con Mercado Pago. Las páginas públicas están en sitio.py."""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from . import legal
from . import panel
from . import rut as rutlib
from .correo import ClienteCorreo, ErrorCorreo
from .agenda import DIAS_GARANTIA, MAXIMO_EN_AGENDA
from .conversacion import MOTIVOS_DESCARTE, _guardar_rut
from .db import Empresa, MandatoPago, Pago, Postulacion, Suscripcion, ahora
from .mercadopago import ClienteMercadoPago, ErrorMercadoPago, verificar_firma
from .whatsapp import ClienteWhatsApp
from .notificaciones import correo_bienvenida
from .admin import crear_router_admin
from .ia import AsistenteIA
from .planes import DIAS_PRUEBA, PLANES, PRECIO_FUNDADOR_PRO, formato_pesos
from .publico import REGIONES_PUBLICAS, RUBROS, Cache
from .sitio import crear_router_publico
from .suscripciones import (
    REGIONES, DatosRegistro, ErrorRegistro, actualizar_mandato, actualizar_perfil, cancelar_renovacion, cotizar, empresa_por_token,
    fundador_disponible, iniciar_suscripcion, registrar_cobro, registrar_empresa, suscripcion_de,
)

log = logging.getLogger(__name__)
plantillas = Jinja2Templates(directory=str(Path(__file__).parent / "plantillas"))
plantillas.env.globals["fmt"] = formato_pesos
plantillas.env.globals["sitio"] = ""
plantillas.env.globals["prestador"] = "Virtus SpA"
plantillas.env.globals["regiones_publicas"] = REGIONES_PUBLICAS
plantillas.env.globals["rubros_publicos"] = RUBROS


EMAIL_VALIDO = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
         "noviembre", "diciembre")


def _fecha(dt: datetime) -> str:
    return f"{dt.day} de {MESES[dt.month - 1]} de {dt.year}"


def _telefono_legible(telefono: str) -> str:
    """56989299524 → +56 9 8929 9524."""
    if len(telefono) == 11 and telefono.startswith("569"):
        return f"+56 9 {telefono[3:7]} {telefono[7:]}"
    return f"+{telefono}" if telefono else ""


class LimiteRegistros:
    """Cuentas creadas por IP en las últimas 24 h (en memoria): frena a quien cree cuentas en serie para encadenar
    pruebas gratis. Cada registro además gasta una llamada a la IA para extraer el perfil."""

    MAXIMO = 5

    def __init__(self) -> None:
        self._por_ip: dict[str, list[float]] = {}

    def _recientes(self, ip: str) -> list[float]:
        ahora_ts = time.time()
        recientes = [t for t in self._por_ip.get(ip, []) if ahora_ts - t < 86400]
        self._por_ip[ip] = recientes
        return recientes

    def excedido(self, ip: str) -> bool:
        return bool(ip) and len(self._recientes(ip)) >= self.MAXIMO

    def anotar(self, ip: str) -> None:
        if ip:
            self._por_ip[ip] = self._recientes(ip) + [time.time()]


def crear_router_web(
    Sesion: sessionmaker,
    *,
    mp: ClienteMercadoPago | None,
    ia: AsistenteIA | None,
    url_publica: str,
    whatsapp_publico: str = "",
    mp_webhook_secreto: str = "",
    prestador: str = "Virtus SpA",
    permitir_sin_firma: bool = False,
    wa: ClienteWhatsApp | None = None,
    idioma_whatsapp: str = "es",
    correo: ClienteCorreo | None = None,
    cache_publico: Cache | None = None,
    admin_clave: str = "",
    prueba_con_tarjeta: bool = False,
) -> APIRouter:
    if mp is not None and not mp_webhook_secreto and not permitir_sin_firma:
        raise ValueError("Falta MERCADOPAGO_WEBHOOK_SECRET: sin él no se puede verificar que los avisos vengan de Mercado Pago.")
    router = APIRouter()
    url_publica = url_publica.rstrip("/")
    plantillas.env.globals["sitio"] = url_publica  # para URL canónicas y Open Graph
    plantillas.env.globals["prestador"] = prestador  # Meta exige ver la relación entre la marca Calza y la empresa
    con_tarjeta = prueba_con_tarjeta and mp is not None
    # Sin tarjeta, la prueba empieza cuando escribe desde su WhatsApp (sin número de Calza publicado, al registrarse).
    confirmar_whatsapp = not con_tarjeta and bool(whatsapp_publico)
    plantillas.env.globals["con_tarjeta"] = con_tarjeta
    router.include_router(crear_router_publico(
        Sesion, plantillas=plantillas, url_publica=url_publica, fundador_disponible=fundador_disponible,
        cache=cache_publico, con_tarjeta=con_tarjeta,
    ))
    router.include_router(crear_router_admin(Sesion, plantillas=plantillas, clave=admin_clave, con_tarjeta=con_tarjeta))
    registros = LimiteRegistros()
    wa_link = f"https://wa.me/{whatsapp_publico}?text={quote('Hola Calza')}" if whatsapp_publico else ""

    def mensaje(request: Request, titulo: str, texto: str, *, chip: str = "", chip_clase: str = "", estado: int = 200):
        return plantillas.TemplateResponse(request, "mensaje.html", {
            "titulo": titulo, "texto": texto, "chip": chip, "chip_clase": chip_clase, "wa_link": wa_link,
        }, status_code=estado)

    def _form(request: Request, datos: DatosRegistro, errores: dict, estado: int = 200):
        with Sesion() as s:
            fundador = fundador_disponible(s)
        precios = {c: (PRECIO_FUNDADOR_PRO if c == "pro" and fundador else p.mensual) for c, p in PLANES.items()}
        return plantillas.TemplateResponse(request, "registro.html", {
            "datos": datos, "errores": errores, "regiones": REGIONES, "planes": list(PLANES.values()),
            "precios": precios, "dias_prueba": DIAS_PRUEBA,
        }, status_code=estado)

    @router.get("/registro", response_class=HTMLResponse)
    def registro(request: Request, plan: str = "pyme"):
        datos = DatosRegistro(nombre="", rut="", razon_social="", giro="", email="", whatsapp="", descripcion="",
                              plan=plan if plan in PLANES else "pyme")
        return _form(request, datos, {})

    @router.post("/registro", response_class=HTMLResponse)
    def registrar(
        request: Request,
        tareas: BackgroundTasks,
        nombre: str = Form(""), rut: str = Form(""), razon_social: str = Form(""), giro: str = Form(""),
        direccion: str = Form(""), comuna: str = Form(""),
        email: str = Form(""), whatsapp: str = Form(""), descripcion: str = Form(""),
        regiones: list[str] = Form([]), monto_max: str = Form(""), plan: str = Form("pyme"),
        periodicidad: str = Form("mensual"), acepta_whatsapp: str = Form(""), acepta_terminos: str = Form(""),
        origen: str = Form(""),
    ):
        try:
            tope = float(monto_max) if monto_max.strip() else None
        except ValueError:
            tope = None
        datos = DatosRegistro(
            nombre=nombre, rut=rut, razon_social=razon_social, giro=giro, direccion=direccion, comuna=comuna,
            email=email, whatsapp=whatsapp,
            descripcion=descripcion, regiones=regiones, monto_max=tope, plan=plan, periodicidad=periodicidad,
            acepta_whatsapp=bool(acepta_whatsapp), acepta_terminos=bool(acepta_terminos),
        )
        ip = request.client.host if request.client else ""
        if registros.excedido(ip):
            return _form(request, datos, {"general": "Se crearon demasiadas cuentas desde esta conexión hoy. Si necesitas "
                                                    "registrar otra empresa, escríbenos a hola@calza.cl."}, estado=429)
        with Sesion() as s:
            try:
                empresa, token = registrar_empresa(s, datos, ia=ia, requiere_tarjeta=con_tarjeta,
                                                   confirmar_whatsapp=confirmar_whatsapp, origen=origen[:300])
            except ErrorRegistro as e:
                return _form(request, datos, e.errores, estado=422)
            registros.anotar(ip)
            suscripcion = suscripcion_de(s, empresa)
            valor, _ = cotizar(s, suscripcion, suscripcion.plan, suscripcion.periodicidad)
            if correo is not None and empresa.email:
                tareas.add_task(_correo_bienvenida, empresa.nombre, empresa.email, f"{url_publica}/cuenta/{token}",
                                suscripcion.pendiente_de, empresa.whatsapp)
            return plantillas.TemplateResponse(request, "registro_listo.html", {
                "empresa": empresa, "vigente_hasta": _fecha(suscripcion.vigente_hasta), "suscripcion": suscripcion,
                "token": token, "dias_prueba": DIAS_PRUEBA,
                "primer_cobro": _fecha(ahora() + timedelta(days=DIAS_PRUEBA)),
                "plan_elegido": PLANES[suscripcion.plan].nombre, "periodicidad": suscripcion.periodicidad,
                "precio_plan": valor,
                "enlace_cuenta": f"{url_publica}/cuenta/{token}", "wa_link": wa_link,
                "numero_registrado": _telefono_legible(empresa.whatsapp),
                "numero_calza": _telefono_legible(whatsapp_publico), "correo_enviado": correo is not None and bool(empresa.email),
            })

    def _correo_bienvenida(nombre: str, email: str, enlace_cuenta: str, pendiente_de: str, telefono: str) -> None:
        asunto, texto, cuerpo = correo_bienvenida(nombre, enlace_cuenta, pendiente_de=pendiente_de,
                                                  numero=_telefono_legible(telefono), wa_link=wa_link)
        try:
            correo.enviar(email, asunto, texto, cuerpo)
        except ErrorCorreo as e:
            log.warning("No se pudo enviar el correo de bienvenida a %s: %s", email, e)

    def _pagina_cuenta(request: Request, s, empresa, token: str, *, perfil: dict | None = None,
                       errores_perfil: dict | None = None, perfil_guardado: bool = False, estado: int = 200,
                       palabras: str | None = None, error_palabras: str = "", previa: panel.VistaPrevia | None = None,
                       aviso_rut: str = ""):
        suscripcion = suscripcion_de(s, empresa)
        mandato = s.get(MandatoPago, suscripcion.mandato_activo_id) if suscripcion.mandato_activo_id else None
        opciones = []
        for codigo, plan in PLANES.items():
            for periodicidad in ("mensual", "anual"):
                valor, fundador = cotizar(s, suscripcion, codigo, periodicidad)
                actual = mandato is not None and (mandato.plan, mandato.periodicidad) == (codigo, periodicidad)
                opciones.append({"plan": codigo, "nombre": plan.nombre, "periodicidad": periodicidad, "monto": valor,
                                 "fundador": fundador, "actual": actual, "beneficios": plan.beneficios})
        pagos = list(s.scalars(select(Pago).where(Pago.empresa_id == empresa.id).order_by(Pago.creado_en.desc()).limit(12)))
        # Último cobro rechazado de la suscripción activa, si no hubo uno aprobado después.
        rechazo = None
        if mandato is not None and pagos and pagos[0].mandato_id == mandato.id and pagos[0].estado == "rechazado":
            rechazo = _fecha(pagos[0].creado_en)
        restantes = max(0, (suscripcion.vigente_hasta - ahora()).days)
        nombres = {**{c: p.nombre for c, p in PLANES.items()}, "gratis": "Gratis", "consultora": "Consultoras"}
        return plantillas.TemplateResponse(request, "cuenta.html", {
            "empresa": empresa, "suscripcion": suscripcion, "plan_actual": nombres.get(empresa.plan, empresa.plan),
            "vigente_hasta": _fecha(suscripcion.vigente_hasta), "dias_restantes": restantes, "mandato": mandato,
            "nombre_mandato": nombres.get(mandato.plan) if mandato else "",
            "opciones": opciones, "pagos": pagos, "token": token, "prestador": prestador,
            "rut": rutlib.formatear(empresa.rut) if empresa.rut else "", "pagos_activos": mp is not None,
            "rechazo": rechazo, "regiones": REGIONES, "errores_perfil": errores_perfil or {},
            "perfil": perfil or {"descripcion": empresa.descripcion, "regiones": empresa.regiones or [],
                                 "monto_max": empresa.monto_max},
            "perfil_guardado": perfil_guardado, "dias_prueba": DIAS_PRUEBA, "wa_link": wa_link,
            "palabras": "\n".join(empresa.palabras_clave or []) if palabras is None else palabras,
            "error_palabras": error_palabras, "previa": previa, "aviso_rut": aviso_rut, "seccion": "cuenta",
        }, status_code=estado)

    def _enlace_invalido(request: Request):
        return mensaje(request, "Enlace no válido",
                       "Este enlace de acceso no existe o fue reemplazado. Escribe CUENTA a Calza por WhatsApp para recibir uno nuevo.",
                       estado=404)

    @router.get("/cuenta/{token}", response_class=HTMLResponse)
    def cuenta(request: Request, token: str, perfil: str = "", palabras: str = ""):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            previa = panel.vista_previa(s, empresa) if palabras == "guardadas" else None
            return _pagina_cuenta(request, s, empresa, token, perfil_guardado=perfil == "guardado", previa=previa)

    # --- Panel: oportunidades, agenda, palabras clave y RUT ---

    AVISOS_PANEL = {
        "anotada": ("ok", "Listo, quedó en tu agenda: te avisamos por WhatsApp de cada plazo hasta saber quién ganó."),
        "cerrada": ("", "Esa licitación ya cerró, así que no alcanzas a postular."),
        "llena": ("", f"Tu agenda ya tiene {MAXIMO_EN_AGENDA} licitaciones: quita alguna para anotar otra."),
        "quitada": ("ok", "Listo, la sacamos de tu agenda: ya no te avisaremos de sus plazos."),
        "valorada": ("ok", "Gracias, con esto afinamos las próximas que te mostramos."),
        "no_existe": ("", "No encontramos esa licitación entre las tuyas."),
    }

    def _aviso(clave: str) -> tuple[str, str] | None:
        return AVISOS_PANEL.get(clave)

    @router.get("/cuenta/{token}/oportunidades", response_class=HTMLResponse)
    def ver_oportunidades(request: Request, token: str, vista: str = "abiertas", orden: str = "puntaje", aviso: str = ""):
        vista = vista if vista in panel.VISTAS else "abiertas"
        orden = orden if orden in panel.ORDENES else "puntaje"
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            lista = panel.oportunidades(s, empresa, vista=vista, orden=orden)
            en_agenda = s.query(Postulacion).filter_by(empresa_id=empresa.id, activa=True).count()
            return plantillas.TemplateResponse(request, "panel_oportunidades.html", {
                "empresa": empresa, "token": token, "seccion": "oportunidades", "lista": lista, "vista": vista,
                "orden": orden, "aviso": _aviso(aviso), "motivos": MOTIVOS_DESCARTE, "en_agenda": en_agenda,
                "urgentes": sum(1 for o in lista if o.dias is not None and o.dias <= 3),
                "minimo": panel.PUNTAJE_MINIMO,
            })

    def _volver(token: str, vista: str, orden: str, aviso: str) -> RedirectResponse:
        vista = vista if vista in panel.VISTAS else "abiertas"
        orden = orden if orden in panel.ORDENES else "puntaje"
        return RedirectResponse(f"/cuenta/{token}/oportunidades?vista={vista}&orden={orden}&aviso={aviso}", status_code=303)

    @router.post("/cuenta/{token}/oportunidades/{codigo}/valorar")
    def valorar_oportunidad(request: Request, token: str, codigo: str, valor: str = Form(""), motivo: str = Form(""),
                            vista: str = Form("abiertas"), orden: str = Form("puntaje")):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            ok = panel.valorar(s, empresa, codigo, valor, motivo)
        return _volver(token, vista, orden, "valorada" if ok and valor else ("" if ok else "no_existe"))

    @router.post("/cuenta/{token}/oportunidades/{codigo}/postular")
    def postular(request: Request, token: str, codigo: str, vista: str = Form("abiertas"), orden: str = Form("puntaje")):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            resultado = panel.postular(s, empresa, codigo)
        if resultado == "anotada":
            return RedirectResponse(f"/cuenta/{token}/agenda?aviso=anotada", status_code=303)
        return _volver(token, vista, orden, resultado)

    @router.get("/cuenta/{token}/agenda", response_class=HTMLResponse)
    def ver_agenda(request: Request, token: str, aviso: str = ""):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            return plantillas.TemplateResponse(request, "panel_agenda.html", {
                "empresa": empresa, "token": token, "seccion": "agenda", "entradas": panel.agenda(s, empresa),
                "aviso": _aviso(aviso), "dias_garantia": DIAS_GARANTIA,
            })

    @router.post("/cuenta/{token}/agenda/{codigo}/quitar")
    def quitar_de_la_agenda(request: Request, token: str, codigo: str):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            ok = panel.quitar(s, empresa, codigo)
        return RedirectResponse(f"/cuenta/{token}/agenda?aviso={'quitada' if ok else 'no_existe'}", status_code=303)

    @router.post("/cuenta/{token}/palabras", response_class=HTMLResponse)
    def guardar_palabras(request: Request, token: str, palabras: str = Form("")):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            try:
                panel.guardar_palabras(s, empresa, palabras)
            except panel.ErrorPalabras as e:
                return _pagina_cuenta(request, s, empresa, token, palabras=palabras, error_palabras=str(e), estado=422)
        return RedirectResponse(f"/cuenta/{token}?palabras=guardadas#palabras", status_code=303)

    @router.post("/cuenta/{token}/rut", response_class=HTMLResponse)
    def guardar_rut(request: Request, token: str, rut: str = Form("")):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return _enlace_invalido(request)
            tenia = bool(empresa.rut)
            texto = _guardar_rut(s, empresa, rut)  # misma validación que el comando RUT por WhatsApp
            s.commit()
            if empresa.rut and not tenia:
                texto = (f"Listo, guardamos el RUT {rutlib.formatear(empresa.rut)}. Tu posición frente a la competencia y "
                         "tus clientes se arman con los datos de ChileCompra: escribe COMPETENCIA o CLIENTES por WhatsApp.")
            elif not rutlib.limpiar(rut):
                texto = "Escribe el RUT de tu empresa, por ejemplo: 76.123.456-7."
            return _pagina_cuenta(request, s, empresa, token, aviso_rut=texto.replace("*", ""))

    def _por_token_correo(s, token: str):
        if not token or len(token) < 20:
            return None
        return s.scalar(select(Empresa).where(Empresa.token_correo == token))

    @router.get("/correo/baja/{token}", response_class=HTMLResponse)
    def correo_baja_confirmar(request: Request, token: str):
        # Solo muestra la confirmación: los antivirus de correo abren los enlaces y no deben dar de baja a nadie.
        with Sesion() as s:
            empresa = _por_token_correo(s, token)
            if empresa is None:
                return mensaje(request, "Enlace no válido", "Este enlace no existe. Escribe CUENTA a Calza por WhatsApp "
                               "y desde tu cuenta puedes desactivar el resumen por correo.", estado=404)
            return plantillas.TemplateResponse(request, "correo_baja.html", {"empresa": empresa, "token": token})

    @router.post("/correo/baja/{token}", response_class=HTMLResponse)
    def correo_baja(request: Request, token: str):
        """Baja del resumen por correo: desde la página de confirmación o en un clic desde Gmail (List-Unsubscribe-Post)."""
        with Sesion() as s:
            empresa = _por_token_correo(s, token)
            if empresa is None:
                return mensaje(request, "Enlace no válido", "Este enlace no existe.", estado=404)
            empresa.resumen_por_correo = False
            s.commit()
        return mensaje(request, "Listo", "Ya no te enviaremos el resumen por correo. Por WhatsApp lo sigues recibiendo, "
                       "y puedes volver a activarlo desde tu cuenta.", chip="Resumen por correo desactivado")

    @router.post("/cuenta/{token}/correo")
    def cuenta_correo(request: Request, token: str, activar: str = Form("")):
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return mensaje(request, "Enlace no válido", "Escribe CUENTA a Calza por WhatsApp para recibir un enlace nuevo.", estado=404)
            empresa.resumen_por_correo = activar == "si"
            s.commit()
        return RedirectResponse(f"/cuenta/{token}#perfil", status_code=303)

    @router.post("/cuenta/{token}/perfil", response_class=HTMLResponse)
    def guardar_perfil(request: Request, token: str, descripcion: str = Form(""), regiones: list[str] = Form([]),
                       monto_max: str = Form("")):
        try:
            tope = float(monto_max) if monto_max.strip() else None
        except ValueError:
            tope = -1.0  # lo rechaza la validación
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return mensaje(request, "Enlace no válido", "Escribe CUENTA a Calza por WhatsApp para recibir un enlace nuevo.", estado=404)
            try:
                actualizar_perfil(s, empresa, descripcion=descripcion, regiones=regiones, monto_max=tope, ia=ia)
            except ErrorRegistro as e:
                datos = {"descripcion": descripcion, "regiones": regiones, "monto_max": monto_max}
                return _pagina_cuenta(request, s, empresa, token, perfil=datos, errores_perfil=e.errores, estado=422)
        return RedirectResponse(f"/cuenta/{token}?perfil=guardado#perfil", status_code=303)

    @router.post("/cuenta/{token}/suscribir")
    def suscribir(request: Request, token: str, opcion: str = Form(""), plan: str = Form(""), periodicidad: str = Form(""),
                  email_mp: str = Form("")):
        if opcion:
            plan, _, periodicidad = opcion.partition(":")
        email_mp = email_mp.strip().lower()
        if email_mp and not EMAIL_VALIDO.fullmatch(email_mp):
            return mensaje(request, "Correo no válido", "Vuelve a tu cuenta y revisa el correo de Mercado Pago.", estado=400)
        if mp is None:
            return mensaje(request, "Pagos no disponibles", "Todavía no podemos recibir pagos en línea. Escríbenos a hola@calza.cl.", estado=503)
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return mensaje(request, "Enlace no válido", "Escribe CUENTA a Calza por WhatsApp para recibir un enlace nuevo.", estado=404)
            try:
                url = iniciar_suscripcion(s, empresa, mp, plan=plan, periodicidad=periodicidad, url_publica=url_publica,
                                          email_pagador=email_mp or None)
            except ValueError:
                return mensaje(request, "Plan no válido", "Vuelve a tu cuenta y elige uno de los planes.", estado=400)
            except ErrorMercadoPago as e:
                s.rollback()
                log.error("No se pudo crear la suscripción en Mercado Pago: %s", e)
                return mensaje(request, "No pudimos iniciar la suscripción", "Inténtalo de nuevo en unos minutos.", estado=502)
        return RedirectResponse(url, status_code=303)

    @router.post("/cuenta/{token}/cancelar")
    def cancelar(request: Request, token: str):
        if mp is None:
            return mensaje(request, "Pagos no disponibles", "Escríbenos a hola@calza.cl.", estado=503)
        with Sesion() as s:
            empresa = empresa_por_token(s, token)
            if empresa is None:
                return mensaje(request, "Enlace no válido", "Escribe CUENTA a Calza por WhatsApp para recibir un enlace nuevo.", estado=404)
            try:
                cancelar_renovacion(s, empresa, mp)
            except ErrorMercadoPago as e:
                s.rollback()
                log.error("No se pudo cancelar la suscripción: %s", e)
                return mensaje(request, "No pudimos cancelar", "Inténtalo de nuevo en unos minutos o escríbenos a hola@calza.cl.", estado=502)
        return RedirectResponse(f"/cuenta/{token}", status_code=303)

    def avisar_rechazos() -> None:
        from .avisos import avisar_cobros_rechazados

        try:
            with Sesion() as s:
                avisar_cobros_rechazados(s, wa, url_publica=url_publica, correo=correo, idioma=idioma_whatsapp)
        except Exception:
            log.exception("No se pudieron enviar los avisos de cobro rechazado")

    @router.post("/pagos/mercadopago/webhook")
    async def webhook_mp(request: Request, tareas: BackgroundTasks):
        """Avisos de Mercado Pago. Se verifica la firma y luego se consulta la API: nunca se confía en el aviso."""
        if mp is None:
            return PlainTextResponse("no configurado", status_code=503)
        try:
            cuerpo = await request.json()
        except ValueError:
            cuerpo = {}
        tipo = request.query_params.get("type") or cuerpo.get("type") or ""
        data_id = request.query_params.get("data.id") or str((cuerpo.get("data") or {}).get("id") or "")
        if not data_id:
            return PlainTextResponse("ok")
        if mp_webhook_secreto and not verificar_firma(
            mp_webhook_secreto, request.headers.get("x-signature"), request.headers.get("x-request-id"), data_id,
        ):
            return PlainTextResponse("firma inválida", status_code=401)
        with Sesion() as s:
            try:
                if tipo == "subscription_preapproval":
                    actualizar_mandato(s, mp, data_id)
                elif tipo == "subscription_authorized_payment":
                    pago = registrar_cobro(s, mp, data_id)
                    if pago is not None and pago.estado == "rechazado" and (wa is not None or correo is not None):
                        tareas.add_task(avisar_rechazos)  # después de responder a Mercado Pago
            except ErrorMercadoPago as e:
                if e.no_existe:  # p. ej. la notificación de prueba del panel: reintentarla no sirve
                    log.warning("Aviso de Mercado Pago de un recurso que no existe (%s %s): se ignora", tipo, data_id)
                    return PlainTextResponse("ok")
                log.error("No se pudo procesar el aviso de Mercado Pago (%s %s): %s", tipo, data_id, e)
                return PlainTextResponse("error", status_code=502)  # Mercado Pago reintentará
        return PlainTextResponse("ok")

    @router.get("/pagos/mercadopago/retorno", response_class=HTMLResponse)
    def retorno(request: Request, preapproval_id: str = ""):
        """Mercado Pago devuelve aquí al cliente después de suscribirse."""
        mandato, inicio_cobro, repetida = None, None, False
        if mp is not None and preapproval_id:
            with Sesion() as s:
                try:
                    mandato = actualizar_mandato(s, mp, preapproval_id)
                except ErrorMercadoPago as e:
                    log.error("No se pudo confirmar la suscripción en el retorno: %s", e)
                if mandato is not None:
                    suscripcion = s.scalar(select(Suscripcion).where(Suscripcion.empresa_id == mandato.empresa_id))
                    repetida = suscripcion.prueba_repetida and mandato.estado == "cancelled"
                    if suscripcion.vigente_hasta > ahora():
                        inicio_cobro = _fecha(suscripcion.vigente_hasta)
        estado = mandato.estado if mandato else None
        if estado == "authorized":
            texto = (f"Tu prueba gratis está activa y tu plan quedó con renovación automática. El primer cobro será el "
                     f"{inicio_cobro}: hasta entonces no pagas nada, y si cancelas antes desde tu cuenta, no se cobra."
                     if inicio_cobro else "Tu plan quedó activo con renovación automática. Te enviaremos la factura a tu correo.")
            return mensaje(request, "¡Suscripción lista!", texto, chip="Activa", chip_clase="ok")
        if repetida:
            return mensaje(request, "Ya usaste la prueba gratis",
                           "Esta cuenta de Mercado Pago ya tuvo la prueba gratis de Calza con otra empresa, así que anulamos "
                           "la suscripción y no se cobró nada. Si quieres seguir, puedes suscribirte desde tu cuenta: "
                           "el primer cobro es al suscribirte.", chip="Sin cargo", chip_clase="error")
        if estado in ("cancelled", "paused"):
            return mensaje(request, "La suscripción no se completó", "No se realizó ningún cargo. Puedes intentarlo de nuevo desde tu cuenta.", chip="Sin cargo", chip_clase="error")
        return mensaje(request, "Estamos confirmando tu suscripción", "Puede tardar unos minutos. Te avisaremos cuando esté lista.", chip="Pendiente", chip_clase="oro")

    @router.get("/terminos", response_class=HTMLResponse)
    def terminos(request: Request):
        return plantillas.TemplateResponse(request, "legal.html", {"titulo": "Términos del servicio", "fecha": legal.FECHA, "secciones": legal.terminos(prestador, con_tarjeta=con_tarjeta)})

    @router.get("/privacidad", response_class=HTMLResponse)
    def privacidad(request: Request):
        return plantillas.TemplateResponse(request, "legal.html", {"titulo": "Política de privacidad", "fecha": legal.FECHA, "secciones": legal.privacidad(prestador)})

    return router
