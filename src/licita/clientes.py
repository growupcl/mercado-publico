"""Tus clientes del Estado: a quién le vende la empresa y cuándo debería volver a comprarle.

Con las órdenes de compra donde la empresa es el proveedor (por su RUT, en la tabla `precios`), agrupa por organismo:
cuánto le ha comprado, cada cuánto y cuándo fue la última vez. Si un organismo le compra con un ritmo (al menos tres
pedidos), se estima la próxima compra: si está por llegar o ya se atrasó, es un cliente a contactar.

Las órdenes de un mismo organismo con menos de una semana de diferencia cuentan como un solo pedido (un hospital puede
emitir varias órdenes el mismo día para lo mismo).
"""

from __future__ import annotations

import logging
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import rut as rutlib
from .calce import normalizar
from .correo import ClienteCorreo, ErrorCorreo
from .db import AvisoRadar, Empresa, Precio, ahora, hora_chile
from .notificaciones import registrar, ventana_abierta
from .planes import PLANES_CON_PRECIOS
from .precios import filas_precio
from .resumen import formato_pesos
from .whatsapp import ClienteWhatsApp, ErrorWhatsApp

log = logging.getLogger(__name__)

MESES_HISTORIA = 30
MESES_RESUMEN = 12  # el total vendido se informa de los últimos 12 meses
PEDIDO_DIAS = 7  # órdenes del mismo organismo más cercanas que esto son un solo pedido
PEDIDOS_MINIMOS = 3  # con menos no hay ritmo
CICLO_MINIMO, CICLO_MAXIMO = 20, 430  # días entre pedidos para estimar la recompra
POR_LLEGAR = 21  # días antes de la fecha estimada en que ya conviene contactar
MAXIMO_CONTACTAR = 5
MAXIMO_PRINCIPALES = 5
PREFIJO_AVISO = "cliente|"


def variantes_rut(rut: str) -> list[str]:
    """Las formas en que ChileCompra escribe un RUT: '76.123.456-7', '76123456-7' y '761234567'."""
    limpio = rutlib.limpiar(rut)
    if len(limpio) < 2:
        return []
    cuerpo, dv = limpio[:-1], limpio[-1]
    formas = {rutlib.formatear(limpio), f"{cuerpo}-{dv}", limpio}
    return sorted(formas | {f.replace("K", "k") for f in formas})


@dataclass
class Cliente:
    organismo: str
    pedidos: list[tuple[date, float]]  # (fecha, monto) de cada pedido, del más antiguo al último
    productos: list[str] = field(default_factory=list)
    ciclo: int | None = None  # días típicos entre pedidos
    proxima: date | None = None

    @property
    def ultima(self) -> date:
        return self.pedidos[-1][0]

    def total_desde(self, desde: date) -> float:
        return sum(m for f, m in self.pedidos if f >= desde)

    def pedidos_desde(self, desde: date) -> int:
        return sum(1 for f, _ in self.pedidos if f >= desde)

    def a_contactar(self, hoy: date) -> bool:
        """La próxima compra está por llegar o ya se atrasó (sin pasar de un ciclo de atraso: ahí ya se perdió)."""
        if self.proxima is None or self.ciclo is None:
            return False
        dias = (self.proxima - hoy).days
        return -max(self.ciclo, 60) <= dias <= POR_LLEGAR

    @property
    def clave(self) -> str:
        return f"{PREFIJO_AVISO}{normalizar(self.organismo).strip()}|{self.proxima:%Y-%m}"[:200]


def _pedidos(ordenes: dict[str, tuple[date, float]]) -> list[tuple[date, float]]:
    """Junta las órdenes cercanas en un pedido: (fecha del primero, suma de montos)."""
    pedidos: list[list] = []
    for fecha, monto in sorted(ordenes.values()):
        if pedidos and (fecha - pedidos[-1][2]).days < PEDIDO_DIAS:
            pedidos[-1][1] += monto
            pedidos[-1][2] = fecha
        else:
            pedidos.append([fecha, monto, fecha])
    return [(f, m) for f, m, _ in pedidos]


def _ritmo(pedidos: list[tuple[date, float]]) -> int | None:
    if len(pedidos) < PEDIDOS_MINIMOS:
        return None
    fechas = [f for f, _ in pedidos]
    ciclos = [(b - a).days for a, b in zip(fechas, fechas[1:])]
    ciclo = round(statistics.median(ciclos))
    return ciclo if CICLO_MINIMO <= ciclo <= CICLO_MAXIMO else None


def clientes(session: Session, empresa: Empresa, momento: datetime | None = None) -> list[Cliente]:
    """Los organismos que le compran a la empresa, del que más le compró en el último año al que menos."""
    ruts = variantes_rut(empresa.rut or "")
    if not ruts:
        return []
    momento = momento or ahora()
    desde = momento - timedelta(days=30 * MESES_HISTORIA)
    ordenes: dict[str, dict[str, tuple[date, float]]] = defaultdict(dict)  # organismo → orden → (fecha, monto)
    nombres: dict[str, str] = {}
    productos: dict[str, Counter] = defaultdict(Counter)
    for p in filas_precio(session, Precio.proveedor_rut.in_(ruts), Precio.fuente == "orden_de_compra",
                          Precio.fecha >= desde, limite=200_000,
                          columnas=(Precio.organismo, Precio.referencia, Precio.fecha, Precio.precio_unitario,
                                    Precio.cantidad, Precio.producto)):
        if not p.organismo or not p.fecha:
            continue
        clave = normalizar(p.organismo).strip()
        nombres.setdefault(clave, p.organismo)
        fecha, monto = ordenes[clave].get(p.referencia, (p.fecha.date(), 0.0))
        ordenes[clave][p.referencia] = (min(fecha, p.fecha.date()), monto + p.precio_unitario * (p.cantidad or 1))
        nombre = " ".join((p.producto or "").split()[:6]).lower()
        if nombre:
            productos[clave][nombre] += 1
    hace_un_anio = hora_chile(momento).date() - timedelta(days=365)
    resultado = []
    for clave, ocs in ordenes.items():
        pedidos = _pedidos(ocs)
        ciclo = _ritmo(pedidos)
        resultado.append(Cliente(
            organismo=nombres[clave], pedidos=pedidos, productos=[n for n, _ in productos[clave].most_common(3)],
            ciclo=ciclo, proxima=pedidos[-1][0] + timedelta(days=ciclo) if ciclo else None,
        ))
    return sorted(resultado, key=lambda c: (c.total_desde(hace_un_anio), c.ultima), reverse=True)


def _cada(ciclo: int) -> str:
    if ciclo < 45:
        return f"cada ~{round(ciclo / 7)} semanas" if ciclo >= 14 else "seguido"
    meses = round(ciclo / 30)
    return "cada ~1 mes" if meses <= 1 else "cada ~1 año" if meses >= 12 else f"cada ~{meses} meses"


def _linea_contactar(c: Cliente, hoy: date) -> str:
    from .publico import nombre_organismo

    dias = (c.proxima - hoy).days
    cuando = ("ya debería haberte vuelto a comprar" if dias < 0 else "debería volver a comprarte esta semana" if dias <= 7
              else f"debería volver a comprarte en ~{round(dias / 7)} semanas")
    ultimo = c.pedidos[-1]
    que = f" ({', '.join(c.productos[:2])})" if c.productos else ""
    return (f"*{nombre_organismo(c.organismo)}*{que}: te compra {_cada(c.ciclo)}, la última vez el "
            f"{ultimo[0]:%d-%m-%Y} por {formato_pesos(ultimo[1])}. {cuando[0].upper() + cuando[1:]}.")


def texto_clientes(empresa: Empresa, lista: list[Cliente], momento: datetime | None = None) -> str:
    from .publico import nombre_organismo

    if not rutlib.limpiar(empresa.rut or ""):
        return ("🤝 Para ver a quién le vendes y cuándo debería volver a comprarte necesito el *RUT de tu empresa*. "
                "Escríbeme *RUT* y el número, por ejemplo: RUT 76.123.456-7")
    hoy = hora_chile(momento).date()
    desde = hoy - timedelta(days=30 * MESES_RESUMEN)
    del_anio = [c for c in lista if c.ultima >= desde]
    if not del_anio:
        return ("🤝 *Tus clientes del Estado*\n\nNo encontré órdenes de compra a tu RUT en los últimos 12 meses. Cuando "
                "le vendas a un organismo, aquí verás cada cuánto te compra y cuándo debería volver a hacerlo.")
    total = sum(c.total_desde(desde) for c in del_anio)
    pedidos = sum(c.pedidos_desde(desde) for c in del_anio)
    lineas = ["🤝 *Tus clientes del Estado*", "",
              f"En los últimos 12 meses le vendiste {formato_pesos(total)} a {len(del_anio)} "
              f"organismo{'s' if len(del_anio) != 1 else ''} en {pedidos} pedido{'s' if pedidos != 1 else ''}."]
    contactar = sorted((c for c in lista if c.a_contactar(hoy)), key=lambda c: c.proxima)[:MAXIMO_CONTACTAR]
    if contactar:
        lineas += ["", "📞 *Para contactar ahora*"]
        lineas += [f"{i}. {_linea_contactar(c, hoy)}" for i, c in enumerate(contactar, 1)]
    lineas += ["", "🏆 *Tus principales clientes*"]
    for i, c in enumerate(del_anio[:MAXIMO_PRINCIPALES], 1):
        n = c.pedidos_desde(desde)
        lineas.append(f"{i}. {nombre_organismo(c.organismo)}: {formato_pesos(c.total_desde(desde))} en {n} "
                      f"pedido{'s' if n != 1 else ''} · último el {c.ultima:%d-%m-%Y}")
    lineas += ["", "Sale de las órdenes de compra públicas a tu RUT. La fecha de recompra es una estimación según "
                   "cada cuánto te compran."]
    return "\n".join(lineas)


# --- Tarea semanal ---

@dataclass
class ResultadoClientes:
    empresas: int = 0
    clientes: int = 0
    sin_enviar: int = 0


def ejecutar_clientes(session: Session, *, wa: ClienteWhatsApp | None = None, correo: ClienteCorreo | None = None,
                      momento: datetime | None = None) -> ResultadoClientes:
    """Avisa a cada empresa Pro los clientes nuevos para contactar (una vez por cada recompra estimada).

    Va por WhatsApp si la conversación está abierta y si no por correo: no hay plantilla aprobada para este aviso."""
    momento = momento or ahora()
    hoy = hora_chile(momento).date()
    r = ResultadoClientes()
    for empresa in session.scalars(select(Empresa).where(Empresa.plan.in_(PLANES_CON_PRECIOS), Empresa.rut != "")):
        lista = clientes(session, empresa, momento)
        ya = set(session.scalars(select(AvisoRadar.clave).where(AvisoRadar.empresa_id == empresa.id,
                                                                AvisoRadar.clave.startswith(PREFIJO_AVISO))))
        nuevos = [c for c in lista if c.a_contactar(hoy) and c.clave not in ya]
        if not nuevos:
            continue
        if _enviar(session, wa, correo, empresa, texto_clientes(empresa, lista, momento), momento):
            session.add_all([AvisoRadar(empresa_id=empresa.id, clave=c.clave, enviado_en=momento) for c in nuevos])
            r.empresas += 1
            r.clientes += len(nuevos)
        else:
            r.sin_enviar += 1
        session.commit()
    return r


def _enviar(session: Session, wa: ClienteWhatsApp | None, correo: ClienteCorreo | None, empresa: Empresa,
            texto: str, momento: datetime) -> bool:
    if wa is not None and empresa.whatsapp and empresa.whatsapp_activo and ventana_abierta(empresa, momento):
        try:
            wamid = wa.enviar_texto(empresa.whatsapp, texto)
            registrar(session, empresa, empresa.whatsapp, "saliente", "texto", "Tus clientes", wamid)
            return True
        except ErrorWhatsApp as e:
            log.warning("No se pudo enviar 'tus clientes' a la empresa #%s: %s", empresa.id, e)
    if correo is not None and empresa.email and empresa.resumen_por_correo:
        try:
            correo.enviar(empresa.email, "Tus clientes del Estado: a quién contactar esta semana",
                          f"Hola {empresa.nombre}:\n\n" + texto.replace("*", "")
                          + "\n\nPara verlo cuando quieras, escribe CLIENTES a Calza por WhatsApp.\n\nEquipo Calza · hola@calza.cl")
            return True
        except ErrorCorreo as e:
            log.warning("No se pudo enviar 'tus clientes' por correo a la empresa #%s: %s", empresa.id, e)
    return False
