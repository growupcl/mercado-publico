"""Responde los mensajes que llegan por WhatsApp.

Como el usuario acaba de escribir, la ventana de 24 h está abierta y todas estas
respuestas son mensajes de texto libre, sin costo de WhatsApp.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

import anthropic

from . import rut as rutlib
from .agenda import marcar_postulacion, quitar_de_agenda, texto_agenda
from .clientes import clientes, texto_clientes
from .competencia import posicion, texto_posicion
from .calce import tokens
from .radar import previsiones, texto_radar
from .semaforo import texto_semaforo
from .analisis import DocumentoInvalido, LimiteAlcanzado, ServicioAnalisis, detectar_codigo, textos_analisis
from .db import AnalisisBases, Calce, Empresa, Licitacion, MensajeWhatsApp, ahora, hora_chile
from .ia import AsistenteIA, ErrorIA
from .planes import PLANES, PLANES_CON_COMPRA_AGIL, PLANES_CON_PRECIOS
from .publico import REGIONES_PUBLICAS, buscar, cargar_abiertas
from .precios import informe_precios, texto_precios
from .notificaciones import VENTANA, registrar
from .suscripciones import ErrorRegistro, activar_prueba_por_whatsapp, actualizar_perfil, generar_token, suscripcion_de
from .resumen import MESES, texto_detalle, texto_resumen, ultimo_resumen
from .whatsapp import ClienteWhatsApp, ErrorWhatsApp, normalizar_telefono

log = logging.getLogger(__name__)

PALABRAS_BAJA = {"baja", "stop", "detener", "cancelar", "no mas", "no más"}
PALABRAS_ALTA = {"alta", "activar", "reanudar"}
PALABRAS_AYUDA = {"ayuda", "menu", "menú", "?", "opciones", "comandos"}
AGRADECIMIENTOS = {"gracias", "muchas gracias", "ok", "oki", "okay", "listo", "perfecto", "genial", "dale", "vale",
                   "👍", "🙏", "🙌", "excelente", "buenisimo", "buenísimo", "bacan", "bacán"}
LARGO_MAXIMO_INTERPRETAR = 1000
# Lo que el cliente quiso decir → el comando que ya sabemos responder.
COMANDO_DE_INTENCION = {"ver_resumen": "todas", "cambiar_perfil": "perfil", "cuenta": "cuenta", "agenda": "agenda",
                        "precios": "precios", "se_viene": "se viene",
                        "competencia": "competencia", "clientes": "clientes"}

TEXTO_AYUDA = (
    "Soy el asistente de Calza 🤖\n\n"
    "• Cada mañana te envío las licitaciones que calzan con tu negocio.\n"
    "• Responde con el *número* de una licitación del resumen para ver su detalle.\n"
    "• Escribe *TODAS* para volver a ver el último resumen.\n"
    "• Escribe *PRECIOS* después de ver una licitación para saber cuánto ha pagado el Estado por lo mismo.\n"
    "• Envíame el *PDF de las bases* de una licitación y te digo qué piden, plazos, garantías y cómo se evalúa.\n"
    "• Toca *📌 Voy a postular* en una licitación y te aviso de sus plazos hasta saber quién ganó. Escribe *AGENDA* para verlas.\n"
    "• Escribe *SE VIENE* para ver qué organismos suelen licitar lo tuyo y podrían publicar pronto (plan Pro).\n"
    "• Escribe *COMPETENCIA* para ver cuántas licitaciones y Compras Ágiles ganas y quién te gana, a qué precio (plan Pro).\n"
    "• Escribe *CLIENTES* para ver a quién le vendes y quién debería volver a comprarte pronto (plan Pro).\n"
    "• Escribe *PERFIL* para cambiar qué vendes, tus regiones o tu monto máximo.\n"
    "• Escribe *PANEL* para ver en el computador todas tus oportunidades, tu agenda y tus palabras clave.\n"
    "• Escribe *CUENTA* para ver tu plan o pagar.\n"
    "• Escribe *BAJA* si ya no quieres recibir mensajes."
)


PALABRAS_PANEL = ("panel", "mi panel", "web", "dashboard", "computador", "pagina", "página")

SALUDOS = ("hola", "ola", "buenas", "buenos", "buen dia", "buen día", "hello", "hi", "saludos", "alo", "aló")
EJEMPLOS_BIENVENIDA = 3


def _guardar_rut(session: Session, empresa: Empresa, texto: str) -> str:
    """El RUT de la empresa (para su posición frente a la competencia y sus clientes), si aún no tiene uno."""
    nuevo = rutlib.limpiar(texto)
    if not nuevo:
        return "Escríbeme *RUT* y el RUT de tu empresa, por ejemplo: RUT 76.123.456-7"
    if not rutlib.es_valido(nuevo):
        return "Ese RUT no es válido: revisa el dígito verificador y vuelve a escribirlo (por ejemplo: RUT 76.123.456-7)."
    if empresa.rut and rutlib.limpiar(empresa.rut) != nuevo:
        return (f"Tu cuenta ya tiene el RUT {rutlib.formatear(empresa.rut)}. Si está mal, escríbenos a hola@calza.cl y lo "
                "corregimos.")
    otra = session.scalar(select(Empresa.id).where(Empresa.rut == nuevo, Empresa.id != empresa.id))
    if otra is not None:
        return "Ese RUT ya está en otra cuenta de Calza. Escríbenos a hola@calza.cl y lo revisamos."
    empresa.rut = nuevo
    return (f"Listo, guardé el RUT {rutlib.formatear(nuevo)}. Escribe *CLIENTES* para ver a quién le vendes. Tu "
            "posición frente a la competencia (*COMPETENCIA*) se arma con los datos de ChileCompra y estará lista en "
            "unos días.")


def es_saludo(comando: str) -> bool:
    return len(comando) <= 40 and comando.strip("!¡.,👋 ").startswith(SALUDOS)


def _abiertas_para(session: Session, empresa: Empresa, cantidad: int) -> list:
    """Licitaciones abiertas hoy que calzan con las palabras clave y regiones de la empresa (sin IA, al instante)."""
    if not empresa.palabras_clave:
        return []
    regiones = [r for r in REGIONES_PUBLICAS if r.nombre in (empresa.regiones or [])]
    resultado = []
    for ficha, _ in buscar(cargar_abiertas(session), ", ".join(empresa.palabras_clave), limite=200):
        if ficha.es_compra_agil and empresa.plan not in PLANES_CON_COMPRA_AGIL:
            continue
        if regiones and ficha.region and not any(r.contiene(ficha) for r in regiones):
            continue
        resultado.append(ficha)
        if len(resultado) == cantidad:
            break
    return resultado


def bienvenida(session: Session, empresa: Empresa, *, url_publica: str = "", momento: datetime | None = None,
               activada: bool = False) -> str:
    """Respuesta al primer saludo, antes del primer resumen: qué viene y, al tiro, lo que hay abierto hoy para ella.
    `activada`: este mensaje acaba de empezar su prueba (confirmó su WhatsApp)."""
    suscripcion = suscripcion_de(session, empresa)
    lineas = [f"¡Hola, {empresa.nombre}! 👋 Soy el asistente de Calza y ya tengo tu número."]
    if activada and suscripcion is not None:
        termina = hora_chile(suscripcion.vigente_hasta)
        lineas += ["", f"✅ *Empezó tu prueba gratis.* Tienes todo lo del plan Pro hasta el {termina.day} de "
                   f"{MESES[termina.month - 1]}, sin tarjeta y sin compromiso. Antes de que termine te aviso para que "
                   "elijas si sigues.",
                   "", "Cada día hábil a las 8:00 te llega aquí el resumen con las licitaciones nuevas que calzan con "
                   "tu empresa. El primero, el próximo día hábil."]
    elif suscripcion is not None and suscripcion.estado == "pendiente":
        lineas += ["", "Te falta un paso para empezar tu prueba gratis: registrar tu tarjeta en Mercado Pago (hoy no se "
                   "cobra nada). Hazlo desde el enlace de tu cuenta que te mostramos al registrarte, o escribe *CUENTA* "
                   "y te lo envío."]
    else:
        lineas += ["", "Cada día hábil a las 8:00 te llega aquí el resumen con las licitaciones nuevas que calzan con "
                   "tu empresa. El primero, el próximo día hábil."]
    ejemplos = _abiertas_para(session, empresa, EJEMPLOS_BIENVENIDA)
    if ejemplos:
        lineas += ["", "Mientras, esto está abierto hoy y podría servirte:"]
        for i, f in enumerate(ejemplos, 1):
            dias = f.dias_para_cierre(momento)
            cierre = "" if dias is None else " · cierra hoy" if dias <= 0 else " · cierra mañana" if dias == 1 else f" · cierra en {dias} días"
            lineas.append(f"{i}. *{'⚡ Compra Ágil: ' if f.es_compra_agil else ''}{f.nombre.strip()}*")
            lineas.append(f"   {f.organismo}{cierre}" + (f"\n   {url_publica}/licitacion/{f.codigo}" if url_publica else ""))
    lineas += ["", "Para sacarle el jugo:",
               "• Responde con el *número* de una licitación del resumen para ver qué piden, plazos y requisitos.",
               "• Marca 👍 o 👎 en cada una: así afino lo que te mando.",
               "• Envíame el *PDF de las bases* y te las explico en simple.",
               "• Escribe *PERFIL* para cambiar qué vendes o tus regiones, y *AYUDA* para ver todo lo que puedo hacer."]
    return "\n".join(lineas)


def mensajes_entrantes(payload: dict[str, Any], phone_number_id: str = "") -> Iterator[dict[str, Any]]:
    """Extrae los mensajes del webhook de Meta (ignora confirmaciones de entrega y lectura).

    Si se indica phone_number_id, solo considera los mensajes dirigidos a ese número: la app de
    Meta puede ser compartida con otros números (por ejemplo, los de Masivo App).
    """
    for entrada in payload.get("entry", []):
        for cambio in entrada.get("changes", []):
            valor = cambio.get("value", {})
            if phone_number_id and valor.get("metadata", {}).get("phone_number_id") != phone_number_id:
                continue
            yield from valor.get("messages", []) or []


def leer_mensaje(msg: dict[str, Any]) -> tuple[str, str]:
    """Devuelve (tipo, contenido): tipo 'boton' trae el payload; 'texto' trae lo escrito."""
    tipo = msg.get("type")
    if tipo == "button":
        return "boton", msg.get("button", {}).get("payload", "")
    if tipo == "interactive":
        interactivo = msg.get("interactive", {})
        respuesta = interactivo.get("button_reply") or interactivo.get("list_reply") or {}
        return "boton", respuesta.get("id", "")
    if tipo == "text":
        return "texto", msg.get("text", {}).get("body", "")
    if tipo == "document":
        return "documento", msg.get("document", {}).get("filename", "")
    return tipo or "desconocido", ""



INVITACION_BASES = (
    "\n\n💲 Escribe *PRECIOS* para ver cuánto ha pagado el Estado por estos productos."
    "\n📄 ¿Quieres saber qué piden exactamente? Descarga las bases (PDF o Word) desde la ficha y "
    "envíamelas aquí: te digo requisitos, garantías, plazos y cómo se evalúa."
)


@dataclass
class Botones:
    """Respuesta con botones (hasta 3): se envía como mensaje interactivo de WhatsApp."""

    texto: str
    botones: list[tuple[str, str]]  # (id que vuelve en el webhook, título visible de máximo 20 caracteres)


MOTIVOS_DESCARTE = {"rubro": "No es mi rubro", "tamano": "Monto o plazo", "otro": "Otra razón"}


def pregunta_valoracion(calce: Calce) -> Botones:
    return Botones("¿Te sirve esta licitación? Con tu respuesta afino las próximas que te envío. Si vas a postular, "
                   "te aviso de cada plazo hasta saber quién ganó.",
                   [(f"VALOR:+:{calce.licitacion_codigo}", "👍 Me sirve"), (f"VALOR:-:{calce.licitacion_codigo}", "👎 No me sirve"),
                    (f"POSTULO:{calce.licitacion_codigo}", "📌 Voy a postular")])


def _valorar(session: Session, empresa: Empresa, contenido: str, momento: datetime) -> list:
    """Botones 👍/👎 y el motivo del 👎. Ids: VALOR:+:codigo, VALOR:-:codigo, MOTIVO:clave:codigo."""
    accion, _, resto = contenido.partition(":")
    valor, _, codigo = resto.partition(":")
    calce = session.scalar(select(Calce).where(Calce.empresa_id == empresa.id, Calce.licitacion_codigo == codigo))
    if calce is None:
        return ["No encontré esa licitación. Escribe *TODAS* para ver tu último resumen."]
    calce.valorado_en = momento
    if accion == "VALOR" and valor == "+":
        calce.valoracion, calce.motivo_valoracion = 1, ""
        return ["¡Gracias! Te seguiré mostrando licitaciones como esta. 🙌"]
    if accion == "VALOR":
        calce.valoracion = -1
        return [Botones("Gracias por avisar. ¿Por qué no te sirve?",
                        [(f"MOTIVO:{clave}:{codigo}", titulo) for clave, titulo in MOTIVOS_DESCARTE.items()])]
    calce.valoracion = -1
    calce.motivo_valoracion = valor if valor in MOTIVOS_DESCARTE else "otro"
    if calce.motivo_valoracion == "rubro":
        return ["Anotado: tendré en cuenta que esto no es lo tuyo para las próximas. Si quieres ajustar qué vendes, "
                "escribe *PERFIL*."]
    if calce.motivo_valoracion == "tamano":
        return ["Anotado. Si hay un monto máximo que puedes asumir, puedes indicarlo escribiendo *PERFIL*."]
    return ["Anotado, gracias. Si quieres cambiar qué licitaciones recibes, escribe *PERFIL*."]


def _detalle(session: Session, empresa: Empresa, calce: Calce, lic: Licitacion, momento: datetime) -> str:
    empresa.licitacion_activa = lic.codigo
    empresa.contexto_actualizado_en = momento
    semaforo = ""
    try:
        semaforo = texto_semaforo(session, lic, con_precios=empresa.plan in PLANES_CON_PRECIOS, momento=momento)
    except Exception:  # el semáforo suma, pero nunca debe impedir mostrar el detalle
        log.exception("No se pudo calcular el semáforo de %s", lic.codigo)
    return (texto_detalle(calce, lic, empresa) + (f"\n\n{semaforo}" if semaforo else "")
            + (invitacion_compra_agil(lic) if lic.tipo == "COT" else INVITACION_BASES))


def invitacion_compra_agil(lic: Licitacion) -> str:
    """Los adjuntos de Compra Ágil no se pueden descargar por la API: se le dice al cliente cuáles son para que los reenvíe."""
    texto = "\n\n💲 Escribe *PRECIOS* para ver a cuánto cotiza la competencia."
    adjuntos = (lic.raw or {}).get("adjuntos") or []
    if adjuntos:
        lista = "\n".join(f"• {nombre}" for nombre in adjuntos[:5])
        mas = f"\n• … y {len(adjuntos) - 5} más" if len(adjuntos) > 5 else ""
        texto += (f"\n📎 Tiene {len(adjuntos)} adjunto{'s' if len(adjuntos) > 1 else ''}:\n{lista}{mas}\n"
                  "Muchas veces el detalle de lo que piden está ahí. Descárgalos desde la ficha (PDF o Word) y envíamelos aquí: "
                  "te digo qué piden y qué revisar antes de cotizar.")
    else:
        texto += "\n📄 Si tienes documentos de esta compra, envíamelos aquí y te digo qué piden."
    return texto


def _contexto_vigente(empresa: Empresa, momento: datetime) -> bool:
    return empresa.contexto_actualizado_en is not None and momento - empresa.contexto_actualizado_en < VENTANA


def _precios(session: Session, empresa: Empresa, momento: datetime) -> str:
    if not empresa.licitacion_activa or not _contexto_vigente(empresa, momento):
        return "Primero abre una licitación (responde con su número en el resumen) y luego escribe *PRECIOS*."
    lic = session.get(Licitacion, empresa.licitacion_activa)
    if lic is None:
        return "No encontré esa licitación. Escribe *TODAS* para ver tu último resumen."
    informe = informe_precios(session, lic, momento=momento)
    if empresa.plan not in PLANES_CON_PRECIOS:
        con, total = informe.cobertura
        detalle = f" Para esta licitación tengo referencias de {con} de {total} ítems." if con else ""
        return ("💲 Los precios de referencia y quién suele ganar son parte del *plan Pro*." + detalle
                + " Escríbenos si quieres probarlo.")
    return texto_precios(informe)


def responder(
    session: Session,
    empresa: Empresa,
    tipo: str,
    contenido: str,
    *,
    analisis: ServicioAnalisis | None = None,
    url_publica: str = "",
    momento: datetime | None = None,
    ia: AsistenteIA | None = None,
) -> list[str | Botones]:
    """Decide la respuesta (uno o más mensajes) para un mensaje de texto o botón de una empresa registrada.

    Primero los botones y las palabras clave; si el cliente escribió con sus propias palabras y hay IA, se interpreta
    qué quiso decir en vez de responder con el menú completo."""
    momento = momento or ahora()
    texto = contenido.strip()
    comando = texto.lower()

    if tipo == "boton" and texto.startswith("DETALLE:"):
        codigo = texto.removeprefix("DETALLE:")
        fila = session.execute(
            select(Calce, Licitacion).join(Licitacion, Licitacion.codigo == Calce.licitacion_codigo)
            .where(Calce.empresa_id == empresa.id, Calce.licitacion_codigo == codigo)
        ).first()
        if not fila:
            return ["No encontré esa licitación. Escribe *TODAS* para ver tu último resumen."]
        return [_detalle(session, empresa, *fila, momento), pregunta_valoracion(fila[0])]

    if tipo == "boton" and texto in (PERFIL_SI, PERFIL_NO):
        return _confirmar_perfil(session, empresa, texto == PERFIL_SI, ia=ia)

    if tipo == "boton" and (texto.startswith("VALOR:") or texto.startswith("MOTIVO:")):
        return _valorar(session, empresa, texto, momento)

    if (tipo == "boton" and texto.startswith("POSTULO:")) or comando in ("postulo", "postular", "voy a postular"):
        codigo = texto.removeprefix("POSTULO:") if texto.startswith("POSTULO:") else (
            empresa.licitacion_activa if empresa.licitacion_activa and _contexto_vigente(empresa, momento) else None)
        lic = session.get(Licitacion, codigo) if codigo else None
        if lic is None:
            return ["Primero abre la licitación: responde con su número del resumen y después toca *📌 Voy a postular*."]
        calce = session.scalar(select(Calce).where(Calce.empresa_id == empresa.id, Calce.licitacion_codigo == lic.codigo))
        if calce is not None and calce.valoracion is None:
            calce.valoracion, calce.valorado_en = 1, momento  # si va a postular, le sirve
        return [marcar_postulacion(session, empresa, lic, momento)]

    if texto == "SE_VIENE" or comando in ("se viene", "radar", "sevienen", "se vienen"):
        if empresa.plan not in PLANES_CON_PRECIOS:
            return ["🔭 *Se viene* es parte del plan Pro: te aviso qué organismos licitan lo tuyo cada año, semanas "
                    "antes de que publiquen. Escribe *CUENTA* para cambiarte de plan."]
        return [texto_radar(previsiones(session, empresa, momento))]

    if comando in ("competencia", "mi competencia", "posicion", "posición", "mi posicion", "mi posición",
                   "quien me gana", "quién me gana"):
        if empresa.plan not in PLANES_CON_PRECIOS:
            return ["🥊 *Competencia* es parte del plan Pro: cuántas licitaciones y Compras Ágiles ganas, quién te gana y a "
                    "qué precio. Escribe *CUENTA* para cambiarte de plan."]
        return [texto_posicion(empresa, posicion(session, empresa, momento))]

    if comando in ("clientes", "mis clientes"):
        if empresa.plan not in PLANES_CON_PRECIOS:
            return ["🤝 *Tus clientes* es parte del plan Pro: a quién le vendes y quién debería volver a comprarte "
                    "pronto. Escribe *CUENTA* para cambiarte de plan."]
        return [texto_clientes(empresa, clientes(session, empresa, momento), momento)]

    if comando == "rut" or comando.startswith("rut "):
        return [_guardar_rut(session, empresa, texto[3:])]

    if comando in ("agenda", "mi agenda", "postulaciones", "mis postulaciones"):
        return [texto_agenda(session, empresa, momento)]

    if comando.startswith("quitar") and comando.removeprefix("quitar").strip().isdigit():
        return [quitar_de_agenda(session, empresa, int(comando.removeprefix("quitar").strip()))]

    if texto == "VER_TODAS" or comando == "todas":
        filas = ultimo_resumen(session, empresa)
        return [texto_resumen(empresa, filas) if filas else "Todavía no tienes un resumen. Te enviaré el próximo mañana temprano."]

    if comando in PALABRAS_AYUDA:
        return [TEXTO_AYUDA]

    if comando.strip("!¡. ") in AGRADECIMIENTOS:
        return ["¡De nada! 🙌 Cualquier cosa, escríbeme."]

    if comando in PALABRAS_BAJA:
        empresa.whatsapp_activo = False
        return ["Listo, no te enviaremos más resúmenes por WhatsApp. Si cambias de opinión escribe *ALTA*."]

    if comando in PALABRAS_ALTA:
        empresa.whatsapp_activo = True
        return ["¡Bienvenido de vuelta! Mañana temprano recibirás tu resumen de licitaciones."]

    if comando in ("cuenta", "mi cuenta", "pagar", "plan") or comando in PALABRAS_PANEL:
        if not url_publica:
            return ["Escríbenos a hola@calza.cl y te ayudamos con tu cuenta."]
        token = generar_token(empresa)
        if comando in PALABRAS_PANEL:
            enlace = (f"💻 Este es tu enlace privado a tu panel de Calza: todas tus oportunidades abiertas, tu agenda "
                      f"y tus palabras clave, para trabajar desde el computador:\n{url_publica}/cuenta/{token}/oportunidades")
        else:
            enlace = (f"🔐 Este es tu enlace privado para ver tu plan y pagar. Ahí también está tu panel con tus "
                      f"oportunidades y tu agenda:\n{url_publica}/cuenta/{token}")
        return [enlace + "\n\nNo lo compartas: funciona como una contraseña. Si pides uno nuevo, el anterior deja de funcionar."]

    if comando in ("perfil", "mi perfil", "rubro", "rubros"):
        if not url_publica:
            return ["Escríbenos a hola@calza.cl y te ayudamos a cambiar tu perfil."]
        token = generar_token(empresa)
        return ["✏️ Cuéntame en un mensaje qué vende o hace tu empresa, lo más preciso posible (por ejemplo: "
                "«cortes y perforaciones de hormigón para obras»), y ajusto tu búsqueda aquí mismo.\n\n"
                f"Para cambiar tus regiones o tu monto máximo, usa tu enlace privado:\n{url_publica}/cuenta/{token}#perfil\n"
                "No lo compartas: funciona como una contraseña."]

    if comando in ("precios", "precio"):
        return [_precios(session, empresa, momento)]

    if tipo == "texto" and es_saludo(comando) and not ultimo_resumen(session, empresa):
        return [bienvenida(session, empresa, url_publica=url_publica, momento=momento)]

    if comando.isdigit():
        filas = ultimo_resumen(session, empresa)
        n = int(comando)
        if 1 <= n <= len(filas):
            return [_detalle(session, empresa, *filas[n - 1], momento), pregunta_valoracion(filas[n - 1][0])]
        return [f"Tu último resumen tiene {len(filas)} licitaciones. Responde con un número entre 1 y {len(filas)}." if filas else TEXTO_AYUDA]

    # Texto libre con un análisis reciente: es una pregunta sobre esas bases.
    if tipo == "texto" and analisis and empresa.analisis_activo_id and _contexto_vigente(empresa, momento):
        analisis_bases = session.get(AnalisisBases, empresa.analisis_activo_id)
        if analisis_bases is not None:
            try:
                return [analisis.preguntar(session, analisis_bases, texto)]
            except (ErrorIA, anthropic.APIError) as e:
                log.warning("No se pudo responder la pregunta sobre bases: %s", e)
                return ["No pude responder esa pregunta ahora. Inténtalo de nuevo en unos minutos."]

    if tipo == "audio":
        return ["🎧 Todavía no puedo escuchar audios. ¿Me lo escribes en un mensaje?\n\n"
                "Si es sobre las licitaciones que te llegan, cuéntame qué vende o hace tu empresa y ajusto tu búsqueda."]
    if tipo in ("image", "video", "sticker"):
        return ["Todavía no puedo ver imágenes ni videos. Si son las bases de una licitación, envíamelas en PDF o Word; "
                "si es otra cosa, escríbemela en un mensaje. 🙌"]

    if tipo == "texto" and ia is not None and 2 < len(texto) <= LARGO_MAXIMO_INTERPRETAR:
        return _interpretar(session, empresa, texto, ia, analisis=analisis, url_publica=url_publica, momento=momento)

    return [TEXTO_AYUDA]


def _contexto_cliente(session: Session, empresa: Empresa) -> str:
    """Lo que la IA necesita saber del cliente para entender su mensaje (sin datos personales)."""
    filas = ultimo_resumen(session, empresa)
    return (f"Vende: {empresa.descripcion[:600]}\n"
            f"Plan: {PLANES[empresa.plan].nombre if empresa.plan in PLANES else empresa.plan}\n"
            f"Licitaciones en su último resumen: {len(filas)}")


PERFIL_SI, PERFIL_NO = "PERFIL:SI", "PERFIL:NO"
LARGO_MINIMO_PERFIL = 20  # el mismo mínimo que pide el formulario de la cuenta
LARGO_MAXIMO_PERFIL = 600


# Palabras de una instrucción sobre cómo buscar ("busca solo los productos especificados"), no de un negocio.
PALABRAS_DE_INSTRUCCION = {
    "busca", "buscar", "buscame", "buscas", "solo", "solamente", "unicamente", "producto", "productos", "especificados",
    "especificadas", "especificado", "indicados", "indicado", "pedi", "pedido", "solicite", "solicitado", "licitaciones",
    "licitacion", "rubro", "mis", "mio", "mios", "envia", "enviar", "envies", "manda", "mandar", "mandes", "quiero",
    "necesito", "precisas", "preciso", "exactos", "exacto", "relevantes", "calcen", "calzan", "genericas", "genericos",
    "favor", "mas", "menos", "cosas", "que", "hago", "vendo", "nada", "otra", "otras", "este", "esto", "eso",
}


def describe_un_negocio(perfil: str) -> bool:
    """Si el perfil propuesto nombra algo que la empresa vende o hace, y no es solo una instrucción de búsqueda."""
    return len(tokens(perfil) - PALABRAS_DE_INSTRUCCION) >= 2


def _proponer_perfil(empresa: Empresa, perfil: str) -> Botones:
    """Lo que la IA entendió que vende la empresa: se guarda y se pide confirmación antes de cambiar la búsqueda."""
    empresa.perfil_propuesto = " ".join(perfil.split())[:LARGO_MAXIMO_PERFIL]
    return Botones(f"Entendí que tu empresa se dedica a:\n\n*{empresa.perfil_propuesto}*\n\n"
                   "¿Busco tus licitaciones con esta descripción? Así te llegan solo las que son de lo tuyo.",
                   [(PERFIL_SI, "✅ Sí, úsala"), (PERFIL_NO, "✏️ No, déjalo")])


def _confirmar_perfil(session: Session, empresa: Empresa, acepta: bool, *, ia: AsistenteIA | None) -> list[str]:
    propuesto, empresa.perfil_propuesto = empresa.perfil_propuesto, ""
    if not acepta:
        return ["Ok, no cambié nada. Cuando quieras, escríbeme con tus palabras qué vende o hace tu empresa."]
    if not propuesto:
        return ["No tengo un cambio pendiente. Escríbeme con tus palabras qué vende o hace tu empresa y lo ajusto."]
    try:
        actualizar_perfil(session, empresa, descripcion=propuesto, regiones=list(empresa.regiones or []),
                          monto_max=empresa.monto_max, ia=ia)
    except ErrorRegistro:
        return ["Necesito un poco más de detalle: cuéntame en una frase qué vende o hace tu empresa."]
    return [f"Listo ✅ Desde ahora busco licitaciones de: *{propuesto}*.\n\n"
            "Las que tenía preparadas con tu perfil anterior las vuelvo a revisar. Si te llega algo que no es lo tuyo, "
            "márcalo con 👎 y sigo afinando."]


def _interpretar(session: Session, empresa: Empresa, texto: str, ia: AsistenteIA, *,
                 analisis: ServicioAnalisis | None, url_publica: str, momento: datetime) -> list[str | Botones]:
    """Mensaje libre: la IA dice qué quiso hacer y se responde con la función que corresponde."""
    try:
        intencion = ia.interpretar_mensaje(texto, _contexto_cliente(session, empresa))
    except (ErrorIA, anthropic.APIError) as e:
        log.warning("No se pudo interpretar un mensaje de la empresa #%s: %s", empresa.id, e)
        return [TEXTO_AYUDA]

    def como_comando(comando: str) -> list[str | Botones]:
        return responder(session, empresa, "texto", comando, analisis=analisis, url_publica=url_publica, momento=momento)

    if (intencion.intencion == "cambiar_perfil" and len(intencion.perfil.strip()) >= LARGO_MINIMO_PERFIL
            and describe_un_negocio(intencion.perfil)):
        return [_proponer_perfil(empresa, intencion.perfil)]
    if intencion.intencion in COMANDO_DE_INTENCION:
        return como_comando(COMANDO_DE_INTENCION[intencion.intencion])
    if intencion.intencion == "ver_licitacion" and intencion.numero:
        return como_comando(str(intencion.numero))
    if intencion.intencion == "dar_de_baja":
        # No se da de baja por una interpretación: que lo confirme con la palabra exacta.
        return ["¿Quieres dejar de recibir los resúmenes por WhatsApp? Si es así, responde *BAJA*.\n\n"
                "Si lo que pasa es que te llegan licitaciones que no son lo tuyo, escribe *PERFIL* y lo ajustamos."]
    respuesta = intencion.respuesta.strip()
    if not respuesta:
        return [TEXTO_AYUDA]
    return [f"{respuesta}\n\nEscribe *AYUDA* para ver todo lo que puedo hacer."]


def procesar_documento(
    session: Session,
    wa: ClienteWhatsApp,
    empresa: Empresa,
    msg: dict[str, Any],
    *,
    analisis: ServicioAnalisis | None,
    momento: datetime,
    enviar,
) -> None:
    """Analiza un PDF de bases recibido por WhatsApp. `enviar(texto)` manda un mensaje al usuario."""
    if analisis is None:
        enviar("Por ahora no puedo analizar documentos. Inténtalo más tarde.")
        return
    if empresa.plan == "gratis":
        suscripcion = suscripcion_de(session, empresa)
        if suscripcion is not None and suscripcion.estado == "pendiente" and suscripcion.pendiente_de == "tarjeta":
            enviar("Para analizar bases primero activa tu prueba gratis registrando tu tarjeta (hoy no se cobra nada). "
                   "Escribe *CUENTA* y te envío el enlace.")
        else:
            enviar("El análisis de bases es parte de los planes Pyme y Pro. Escribe *CUENTA* y te envío el enlace "
                   "para elegir tu plan.")
        return
    documento = msg.get("document", {})
    tipo = tipo_de_archivo(documento.get("mime_type", ""), documento.get("filename", ""))
    if tipo == "doc":
        enviar("Ese es un Word antiguo (.doc) y no puedo leerlo. Ábrelo y guárdalo como *.docx* o *PDF*, y envíamelo de nuevo.")
        return
    if tipo is None:
        enviar("Solo puedo analizar bases en *PDF* o *Word (.docx)*. Descárgalas desde la ficha de la licitación y envíamelas aquí.")
        return
    codigo = detectar_codigo(documento.get("caption"), documento.get("filename"))
    if codigo is None and empresa.licitacion_activa and _contexto_vigente(empresa, momento):
        codigo = empresa.licitacion_activa
    try:
        contenido, _ = wa.descargar_media(documento.get("id", ""))
        existente = analisis.buscar_existente(session, contenido)
        if existente is None:
            enviar("Recibí las bases 📄 Las estoy leyendo; te respondo en uno o dos minutos ⏳")
        resultado, _ = analisis.analizar(
            session, contenido, empresa=empresa, nombre_archivo=documento.get("filename", ""), codigo=codigo, momento=momento,
        )
    except LimiteAlcanzado as e:
        enviar(f"{e} Si necesitas más, " + ("escríbenos a hola@calza.cl." if empresa.plan == "pro"
                                            else f"cámbiate al plan Pro: incluye {PLANES['pro'].analisis_mes} al mes."))
        return
    except DocumentoInvalido as e:
        enviar(f"No pude analizar ese archivo: {e}")
        return
    except (ErrorWhatsApp, ErrorIA, anthropic.APIError) as e:
        session.rollback()
        log.warning("Falló el análisis de bases: %s", e)
        enviar("No pude analizar las bases en este momento. Inténtalo de nuevo en unos minutos.")
        return
    lic = session.get(Licitacion, resultado.licitacion_codigo) if resultado.licitacion_codigo else None
    for texto in textos_analisis(resultado.resultado, titulo=lic.nombre if lic else ""):
        enviar(texto)


MIME_PDF = "application/pdf"
MIME_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_DOC = "application/msword"


def tipo_de_archivo(mime: str, nombre: str) -> str | None:
    """"pdf", "docx", "doc" (no soportado) o None. Algunos teléfonos envían un tipo genérico: se mira la extensión."""
    nombre = nombre.lower()
    if mime == MIME_PDF or nombre.endswith(".pdf"):
        return "pdf"
    if mime == MIME_DOCX or nombre.endswith(".docx"):
        return "docx"
    if mime == MIME_DOC or nombre.endswith(".doc"):
        return "doc"
    return None


# A un número no registrado se le presenta Calza una vez al día; si sigue escribiendo, basta con el enlace.
PRESENTACION_CADA = timedelta(hours=20)


def respuesta_no_registrado(session: Session, telefono: str, url_registro: str, momento: datetime) -> str:
    """Respuesta a quien escribe desde un número que no está en Calza: puede ser un interesado que llegó por un
    contacto o un cliente que escribe desde otro teléfono, así que se le cuenta qué es Calza y cómo seguir."""
    from .planes import DIAS_PRUEBA

    inscribete = f"Inscríbete aquí: {url_registro}" if url_registro else "Inscríbete en calza.cl"
    ya_presentado = session.scalar(select(MensajeWhatsApp.id).where(
        MensajeWhatsApp.empresa_id.is_(None), MensajeWhatsApp.telefono == telefono,
        MensajeWhatsApp.direccion == "saliente", MensajeWhatsApp.creado_en >= momento - PRESENTACION_CADA,
    ).limit(1))
    if ya_presentado:
        return f"Para usar Calza primero necesito registrar tu número. {inscribete} 🙌"
    return ("Hola 👋 Soy Calza. Cada mañana te aviso por WhatsApp las licitaciones y Compras Ágiles de Mercado "
            "Público que calzan con lo que vende tu empresa, y te explico en simple qué piden y cuándo cierran.\n\n"
            f"Este número todavía no está registrado. {inscribete} (toma 2 minutos y tienes {DIAS_PRUEBA} días "
            "gratis).\n\n"
            "¿Ya tienes cuenta con otro número? Escríbeme desde ese número, o pídenos el cambio a hola@calza.cl.")


def procesar_webhook(
    session: Session,
    wa: ClienteWhatsApp,
    payload: dict[str, Any],
    *,
    url_registro: str = "",
    phone_number_id: str = "",
    analisis: ServicioAnalisis | None = None,
    url_publica: str = "",
    momento: datetime | None = None,
    ia: AsistenteIA | None = None,
) -> int:
    """Procesa un webhook de Meta y responde cada mensaje. Devuelve cuántos mensajes entrantes respondió."""
    momento = momento or ahora()
    respondidos = 0
    for msg in mensajes_entrantes(payload, phone_number_id):
        wamid_entrante = msg.get("id", "")
        # Meta puede reenviar el mismo webhook: no respondemos dos veces el mismo mensaje.
        if wamid_entrante and session.scalar(
            select(MensajeWhatsApp.id).where(MensajeWhatsApp.wamid == wamid_entrante, MensajeWhatsApp.direccion == "entrante")
        ):
            continue
        telefono = normalizar_telefono(msg.get("from", ""))
        tipo, contenido = leer_mensaje(msg)
        empresa = session.scalar(select(Empresa).where(Empresa.whatsapp == telefono))
        registrar(session, empresa, telefono, "entrante", tipo, contenido, wamid_entrante)
        session.commit()

        enviados = 0

        def enviar(texto: str | Botones) -> None:
            nonlocal enviados
            try:
                if isinstance(texto, Botones):
                    wamid = wa.enviar_botones(telefono, texto.texto, texto.botones)
                    registrar(session, empresa, telefono, "saliente", "botones", texto.texto, wamid)
                else:
                    wamid = wa.enviar_texto(telefono, texto)
                    registrar(session, empresa, telefono, "saliente", "texto", texto, wamid)
                enviados += 1
            except ErrorWhatsApp as e:
                log.warning("No se pudo responder a %s: %s", telefono, e)

        if empresa is None:
            enviar(respuesta_no_registrado(session, telefono, url_registro, momento))
        else:
            empresa.ultimo_mensaje_entrante = momento
            if activar_prueba_por_whatsapp(session, empresa, momento) is not None:
                # Primer mensaje desde su número: empieza la prueba y le contamos qué viene, sea cual sea el mensaje.
                session.commit()
                enviar(bienvenida(session, empresa, url_publica=url_publica, momento=momento, activada=True))
                if tipo != "documento":
                    if enviados:
                        respondidos += 1
                    session.commit()
                    continue
            if tipo == "documento":
                procesar_documento(session, wa, empresa, msg, analisis=analisis, momento=momento, enviar=enviar)
            else:
                for texto in responder(session, empresa, tipo, contenido, analisis=analisis, url_publica=url_publica,
                                       momento=momento, ia=ia):
                    enviar(texto)
        if enviados:
            respondidos += 1
        session.commit()
    return respondidos
