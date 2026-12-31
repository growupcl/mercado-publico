"""Resumen semanal para el plan gratis.

Quien termina la prueba pasa al plan gratis, que no recibe el resumen diario. Sin nada, se olvida de Calza y no tiene
motivo para suscribirse. Una vez por semana le mostramos las 3 mejores licitaciones abiertas que calzan con su negocio,
cuántas más hay y qué gana con el plan Pyme (o, si nunca activó la prueba, cómo activarla).

- Los calces se buscan igual que para los planes pagados (con IA y verificación), pero una vez por semana.
- Por correo a quienes no lo desactivaron; por WhatsApp solo si la ventana de 24 h está abierta (texto gratis, sin
  plantilla: no tiene costo).
- No se envía a quien pidió no recibir más mensajes por WhatsApp (BAJA): es su forma de decir que no quiere saber más.
- Solo las 3 que se muestran quedan como enviadas; las demás siguen disponibles (para la próxima semana o para el
  resumen diario si se suscribe).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote

import anthropic
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .calce import buscar_calces
from .correo import ClienteCorreo, ErrorCorreo
from .db import Calce, Empresa, Suscripcion, ahora
from .ia import AsistenteIA, ErrorIA
from .notificaciones import enlace_baja_correo, registrar, ventana_abierta
from .planes import DIAS_PRUEBA, PLANES
from .resumen import Fila, correo_resumen, formato_cierre, formato_pesos, lugar_de, marcar_enviados, razon_corta, \
    seleccionar_calces, titulo
from .whatsapp import ClienteWhatsApp, ErrorWhatsApp

log = logging.getLogger(__name__)

MAXIMO_SEMANAL = 3
# Si la tarea corre dos veces la misma semana, no se repite el envío.
CADA = timedelta(days=6)
# Licitaciones nuevas que se evalúan con IA por empresa cada semana.
EVALUAR_POR_SEMANA = 30


@dataclass
class Semanal:
    empresa: Empresa
    filas: list[Fila]  # las que se muestran
    total: int  # licitaciones abiertas que calzan (incluye las que se muestran)
    activar_prueba: bool  # nunca activó la prueba: la invitación es a activarla, no a suscribirse


@dataclass
class ResultadoSemanal:
    preparados: list[Semanal] = field(default_factory=list)
    whatsapp: int = 0
    correos: int = 0
    sin_novedades: int = 0
    omitidas: int = 0  # ya recibieron algo en los últimos días
    errores: list[str] = field(default_factory=list)


def _cantidad(n: int) -> str:
    return "1 licitación abierta" if n == 1 else f"{n} licitaciones abiertas"


def _intro(s: Semanal) -> str:
    if s.total > len(s.filas):
        return (f"Esta semana hay {_cantidad(s.total)} que calzan con tu negocio. "
                f"Estas son las {len(s.filas)} mejores:")
    return f"Esta semana hay {_cantidad(s.total)} que calza{'n' if s.total > 1 else ''} con tu negocio:"


def _invitacion(s: Semanal, *, whatsapp: bool) -> str:
    if s.activar_prueba:
        como = "escríbeme *Hola* por aquí" if whatsapp else "escríbenos \"Hola\" por WhatsApp desde el número que registraste"
        return (f"Para recibirlas apenas se publican, cada mañana a las 8:00, activa tus {DIAS_PRUEBA} días gratis "
                f"del plan Pro: {como}. Sin tarjeta.")
    pyme = PLANES["pyme"]
    precio = f"${pyme.mensual:,}".replace(",", ".")
    mas = f"las {s.total}" if s.total > len(s.filas) else "las nuevas"
    como = "escribe *CUENTA*" if whatsapp else "escribe CUENTA a nuestro WhatsApp"
    return (f"Con el plan Pyme ({precio} al mes) te llegan {mas} apenas se publican, cada mañana a las 8:00, con el "
            f"detalle de qué piden y el análisis de las bases. Para suscribirte {como}.")


def texto_whatsapp(s: Semanal) -> str:
    lineas = [f"Hola {s.empresa.nombre} 👋 Tu resumen semanal de Calza.", _intro(s), ""]
    for i, (calce, lic) in enumerate(s.filas, 1):
        lineas += [
            f"{i}. *{titulo(lic)}* ({calce.puntaje}% de calce)",
            f"   {lugar_de(s.empresa, lic)}",
            f"   Monto estimado: {formato_pesos(lic.monto_estimado)} · Cierra: {formato_cierre(lic)}",
            f"   {razon_corta(calce.razon)}",
            "",
        ]
    lineas += ["Responde con el número de una licitación para ver su detalle.", "", _invitacion(s, whatsapp=True)]
    return "\n".join(lineas)


def correo_semanal(s: Semanal, *, url_publica: str, whatsapp_publico: str, momento: datetime) -> tuple[str, str, str]:
    """(asunto, texto, html) del resumen semanal por correo."""
    if s.activar_prueba:
        boton = ("Activar mi prueba gratis", f"https://wa.me/{whatsapp_publico}?text={quote('Hola Calza')}")
    else:
        boton = ("Suscribirme por WhatsApp", f"https://wa.me/{whatsapp_publico}?text={quote('CUENTA')}")
    cuantas = "1 licitación" if s.total == 1 else f"{s.total} licitaciones"
    return correo_resumen(
        s.empresa, s.filas, url_publica=url_publica, enlace_baja=enlace_baja_correo(s.empresa, url_publica),
        whatsapp_publico=whatsapp_publico, momento=momento,
        asunto=f"Esta semana: {cuantas} para {s.empresa.nombre}",
        intro=_intro(s), invitacion=_invitacion(s, whatsapp=False).replace("*", ""),
        boton=boton if whatsapp_publico else None,
    )


def _reciente(session: Session, empresa: Empresa, momento: datetime) -> bool:
    ultimo = session.scalar(select(func.max(Calce.notificado_en)).where(Calce.empresa_id == empresa.id))
    return ultimo is not None and momento - ultimo < CADA


def _activar_prueba(session: Session, empresa: Empresa) -> bool:
    suscripcion = session.scalar(select(Suscripcion).where(Suscripcion.empresa_id == empresa.id))
    return suscripcion is not None and suscripcion.estado == "pendiente" and suscripcion.pendiente_de == "whatsapp"


def enviar_semanal_gratis(
    session: Session,
    ia: AsistenteIA,
    wa: ClienteWhatsApp | None,
    *,
    correo: ClienteCorreo | None,
    url_publica: str = "",
    whatsapp_publico: str = "",
    umbral: int = 60,
    momento: datetime | None = None,
    simular: bool = False,
) -> ResultadoSemanal:
    """Busca calces y envía el resumen semanal a cada empresa del plan gratis. Con `simular` solo los prepara (los
    calces sí quedan guardados) y no envía ni marca nada."""
    momento = momento or ahora()
    resultado = ResultadoSemanal()
    empresas = session.scalars(select(Empresa).where(
        Empresa.plan == "gratis", Empresa.whatsapp_activo.is_(True),
    ).order_by(Empresa.id)).all()
    for empresa in empresas:
        if _reciente(session, empresa, momento):
            resultado.omitidas += 1
            continue
        try:
            buscar_calces(session, empresa, ia, momento=momento, limite=EVALUAR_POR_SEMANA)
        except (ErrorIA, anthropic.APIError) as e:
            # Igual se envían los calces que ya tenía guardados.
            session.rollback()
            resultado.errores.append(f"calce empresa #{empresa.id}: {e}")
        todas = seleccionar_calces(session, empresa, umbral=umbral, maximo=500, momento=momento)
        if not todas:
            resultado.sin_novedades += 1
            continue
        semanal = Semanal(empresa, todas[:MAXIMO_SEMANAL], len(todas), _activar_prueba(session, empresa))
        resultado.preparados.append(semanal)
        if simular:
            continue

        enviado = False
        if wa is not None and empresa.whatsapp and ventana_abierta(empresa, momento):
            texto = texto_whatsapp(semanal)
            try:
                wamid = wa.enviar_texto(empresa.whatsapp, texto)
                registrar(session, empresa, empresa.whatsapp, "saliente", "texto", texto, wamid)
                resultado.whatsapp += 1
                enviado = True
            except ErrorWhatsApp as e:
                log.warning("No se pudo enviar el resumen semanal a la empresa #%s: %s", empresa.id, e)
        if correo is not None and empresa.email and empresa.resumen_por_correo:
            asunto, texto, cuerpo = correo_semanal(semanal, url_publica=url_publica,
                                                   whatsapp_publico=whatsapp_publico, momento=momento)
            baja = enlace_baja_correo(empresa, url_publica)
            try:
                correo.enviar(empresa.email, asunto, texto, cuerpo, encabezados={
                    "List-Unsubscribe": f"<{baja}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                })
                resultado.correos += 1
                enviado = True
            except ErrorCorreo as e:
                log.warning("No se pudo enviar el resumen semanal por correo a la empresa #%s: %s", empresa.id, e)
                resultado.errores.append(f"correo empresa #{empresa.id}: {e}")
        if enviado:
            marcar_enviados(session, semanal.filas, momento)
        else:
            session.commit()
    session.commit()
    return resultado
