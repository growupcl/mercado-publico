"""Posición competitiva: en cuántas licitaciones ofertó la empresa, cuántas ganó y quién le gana, a qué precio.

La API de Mercado Público solo informa la oferta ganadora. Las demás ofertas (todas, línea por línea) vienen en los
datos abiertos de ChileCompra: un archivo por mes en https://transparenciachc.blob.core.windows.net/lic-da/AAAA-M.zip
con un CSV (Latin-1, separado por punto y coma) de una fila por oferta de cada proveedor en cada línea.

Un mes trae ~150 mil ofertas: solo se guardan las licitaciones en que ofertó algún cliente (por su RUT), con todas sus
ofertas, para compararlo con su competencia. Cada licitación se reemplaza completa al volver a cargarla: ChileCompra
sigue completando los archivos (una licitación "Cerrada" pasa a "Adjudicada"), así que conviene recargar los meses
recientes.
"""

from __future__ import annotations

import csv
import io
import logging
import shutil
import statistics
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import rut as rutlib
from .db import Empresa, Oferta, ahora
from .historico import abrir_archivo, descargar_mes, fecha, moneda_pesos, numero
from .mercadopublico import MercadoPublicoError
from .resumen import formato_pesos

log = logging.getLogger(__name__)

URL_MES = "https://transparenciachc.blob.core.windows.net/lic-da/{anio}-{mes}.zip"
LOTE = 5000

COLUMNAS = {
    "codigo": ("CodigoExterno",),
    "nombre": ("Nombre",),
    "estado": ("Estado",),
    "organismo": ("NombreOrganismo",),
    "region": ("RegionUnidad",),
    "oferentes": ("NumeroOferentes",),
    "linea": ("Correlativo",),
    "codigo_producto": ("CodigoProductoONU",),
    "producto": ("Nombre linea Adquisicion", "Nombre producto genrico", "Nombre producto genérico"),
    "unidad": ("UnidadMedida",),
    "cantidad": ("Cantidad",),
    "proveedor_rut": ("RutProveedor",),
    "proveedor_nombre": ("NombreProveedor", "RazonSocialProveedor"),
    "estado_oferta": ("Estado Oferta",),
    "moneda": ("Moneda de la Oferta",),
    "precio": ("MontoUnitarioOferta",),
    "seleccionada": ("Oferta seleccionada",),
    "monto_adjudicado": ("MontoLineaAdjudica",),
    "fecha_adjudicacion": ("FechaAdjudicacion",),
    "fecha_cierre": ("FechaCierre",),
}


def leer_csv(texto: io.TextIOBase) -> Iterator[dict[str, str]]:
    csv.field_size_limit(10_000_000)
    lector = csv.reader(texto, delimiter=";", quotechar='"')
    encabezado = [c.strip().lstrip("\ufeff") for c in next(lector, [])]
    indices = {nombre: [encabezado.index(v) for v in variantes if v in encabezado] for nombre, variantes in COLUMNAS.items()}
    faltan = [n for n in ("codigo", "proveedor_rut", "precio", "seleccionada") if not indices[n]]
    if faltan:
        raise MercadoPublicoError(f"El archivo de licitaciones no tiene las columnas esperadas ({', '.join(faltan)}). "
                                  f"Encabezado: {encabezado[:12]}…")
    for fila in lector:
        if fila:
            yield {n: next((fila[i].strip() for i in pos if i < len(fila) and fila[i].strip()), "") for n, pos in indices.items()}


def _entero(valor: str) -> int | None:
    n = numero(valor)
    return int(n) if n is not None else None


def _oferta(f: dict[str, str]) -> Oferta:
    precio = numero(f["precio"]) if moneda_pesos(f["moneda"]) else None
    return Oferta(
        codigo_licitacion=f["codigo"][:40], nombre_licitacion=f["nombre"][:500], estado_licitacion=f["estado"][:60],
        organismo=f["organismo"], region=f["region"][:120], oferentes=_entero(f["oferentes"]),
        linea=_entero(f["linea"]) or 0, codigo_producto=f["codigo_producto"].split(".")[0][:20],
        producto=f["producto"][:500], unidad=f["unidad"][:60], cantidad=numero(f["cantidad"]),
        proveedor_rut=rutlib.limpiar(f["proveedor_rut"])[:20], proveedor_nombre=f["proveedor_nombre"],
        precio_unitario=precio if precio and precio > 0 else None,
        aceptada="rechaz" not in f["estado_oferta"].lower(),
        seleccionada=f["seleccionada"].strip().lower() == "seleccionada",
        monto_adjudicado=numero(f["monto_adjudicado"]) or None,
        fecha=fecha(f["fecha_adjudicacion"]) or fecha(f["fecha_cierre"]),
    )


@dataclass
class ResumenOfertas:
    ofertas: int = 0  # filas leídas
    licitaciones: int = 0  # licitaciones con algún cliente, guardadas
    guardadas: int = 0  # ofertas guardadas

    def sumar(self, otro: "ResumenOfertas") -> None:
        for campo in self.__dataclass_fields__:
            setattr(self, campo, getattr(self, campo) + getattr(otro, campo))


def ruts_de_clientes(session: Session) -> set[str]:
    return {r for r in (rutlib.limpiar(x) for x in session.scalars(select(Empresa.rut).where(Empresa.rut != ""))) if r}


def importar_archivo(session: Session, ruta: Path, ruts: set[str]) -> ResumenOfertas:
    """Guarda las licitaciones del archivo en que ofertó alguno de esos RUT. Dos pasadas: primero se buscan esas
    licitaciones y después se leen sus ofertas, para no tener el mes completo en memoria."""
    resumen = ResumenOfertas()
    codigos: set[str] = set()
    for texto in abrir_archivo(ruta):
        for f in leer_csv(texto):
            resumen.ofertas += 1
            if f["codigo"] and rutlib.limpiar(f["proveedor_rut"]) in ruts:
                codigos.add(f["codigo"])
    if not codigos:
        return resumen
    por_licitacion: dict[str, list[Oferta]] = defaultdict(list)
    for texto in abrir_archivo(ruta):
        for f in leer_csv(texto):
            if f["codigo"] in codigos:
                por_licitacion[f["codigo"]].append(_oferta(f))
    lista = sorted(por_licitacion)
    for i in range(0, len(lista), 200):
        parte = lista[i:i + 200]
        session.execute(delete(Oferta).where(Oferta.codigo_licitacion.in_(parte)))
        nuevas = [o for c in parte for o in por_licitacion[c]]
        session.add_all(nuevas)
        session.commit()
        resumen.guardadas += len(nuevas)
    resumen.licitaciones = len(lista)
    return resumen


def importar_meses(session: Session, meses: list[tuple[int, int]], *, http: httpx.Client | None = None,
                   al_terminar_mes: Callable[[int, int, ResumenOfertas | None], object] | None = None) -> ResumenOfertas:
    total = ResumenOfertas()
    ruts = ruts_de_clientes(session)
    carpeta = Path(tempfile.mkdtemp(prefix="calza-lic-"))
    try:
        for anio, mes in meses:
            ruta = descargar_mes(anio, mes, carpeta, http=http, url_mes=URL_MES, prefijo="lic")
            resumen = importar_archivo(session, ruta, ruts) if ruta else None
            if ruta:
                ruta.unlink()
                total.sumar(resumen)
            if al_terminar_mes:
                al_terminar_mes(anio, mes, resumen)
    finally:
        shutil.rmtree(carpeta, ignore_errors=True)
    return total


# --- Posición competitiva ---

DIAS_POSICION = 365
MAXIMO_RIVALES = 5
MAXIMO_RECIENTES = 5


@dataclass
class Disputa:
    codigo: str
    nombre: str
    organismo: str
    fecha: datetime | None
    estado: str  # "ganada", "perdida", "desierta" (desierta o revocada) o "pendiente"
    monto_ganado: float = 0.0
    ganador: str = ""  # quién se la llevó, si la perdió
    oferentes: int | None = None


@dataclass
class Rival:
    nombre: str
    lineas: int = 0
    licitaciones: set[str] = field(default_factory=set)
    diferencias: list[float] = field(default_factory=list)  # (su precio - el tuyo) / el tuyo, por línea

    @property
    def diferencia(self) -> float | None:
        return statistics.median(self.diferencias) if self.diferencias else None


@dataclass
class Posicion:
    disputas: list[Disputa]
    rivales: list[Rival]

    def de(self, estado: str) -> list[Disputa]:
        return [d for d in self.disputas if d.estado == estado]

    @property
    def resueltas(self) -> int:
        return len(self.de("ganada")) + len(self.de("perdida"))

    @property
    def efectividad(self) -> float | None:
        return len(self.de("ganada")) / self.resueltas if self.resueltas else None


def _estado(estado: str, gano: bool) -> str:
    e = estado.lower()
    if e.startswith("adjudicada"):
        return "ganada" if gano else "perdida"
    if "desierta" in e or "revocada" in e or "suspendida" in e:
        return "desierta"
    return "pendiente"


def posicion(session: Session, empresa: Empresa, momento: datetime | None = None,
             dias: int = DIAS_POSICION) -> Posicion | None:
    """None si la empresa no tiene RUT."""
    mi_rut = rutlib.limpiar(empresa.rut or "")
    if not mi_rut:
        return None
    desde = (momento or ahora()) - timedelta(days=dias)
    codigos = select(Oferta.codigo_licitacion).where(Oferta.proveedor_rut == mi_rut, Oferta.fecha >= desde).distinct()
    por_licitacion: dict[str, list[Oferta]] = defaultdict(list)
    for o in session.scalars(select(Oferta).where(Oferta.codigo_licitacion.in_(codigos))):
        por_licitacion[o.codigo_licitacion].append(o)
    disputas, rivales = [], {}
    for codigo, ofertas in por_licitacion.items():
        mias = [o for o in ofertas if o.proveedor_rut == mi_rut]
        o0 = ofertas[0]
        estado = _estado(o0.estado_licitacion, any(o.seleccionada for o in mias))
        ganadoras = [o for o in ofertas if o.seleccionada and o.proveedor_rut != mi_rut]
        disputa = Disputa(codigo=codigo, nombre=o0.nombre_licitacion, organismo=o0.organismo, fecha=o0.fecha,
                          estado=estado, oferentes=o0.oferentes,
                          monto_ganado=sum(o.monto_adjudicado or 0 for o in mias if o.seleccionada))
        if estado == "perdida" and ganadoras:
            montos = defaultdict(float)
            for o in ganadoras:
                montos[o.proveedor_nombre or o.proveedor_rut] += o.monto_adjudicado or 0
            disputa.ganador = max(montos, key=montos.get)
        disputas.append(disputa)
        # Quién te gana: en cada línea donde ofertaste y se la llevó otro, cuánto más barato (o caro) ofertó.
        mi_precio = {o.linea: o.precio_unitario for o in mias if o.aceptada and o.precio_unitario}
        for o in ganadoras:
            if o.linea not in {m.linea for m in mias}:
                continue
            r = rivales.setdefault(o.proveedor_rut or o.proveedor_nombre, Rival(nombre=o.proveedor_nombre or o.proveedor_rut))
            r.lineas += 1
            r.licitaciones.add(codigo)
            # Una diferencia de más de 3 veces suele ser otra unidad (caja contra unidad): no se compara.
            if o.precio_unitario and mi_precio.get(o.linea) and 1 / 3 <= o.precio_unitario / mi_precio[o.linea] <= 3:
                r.diferencias.append((o.precio_unitario - mi_precio[o.linea]) / mi_precio[o.linea])
    disputas.sort(key=lambda d: d.fecha or datetime.min, reverse=True)
    ordenados = sorted(rivales.values(), key=lambda r: (len(r.licitaciones), r.lineas), reverse=True)
    return Posicion(disputas=disputas, rivales=ordenados)


def _porcentaje(x: float) -> str:
    return f"{round(abs(x) * 100)}%"


def _linea_rival(r: Rival) -> str:
    n = len(r.licitaciones)
    texto = (f"*{r.nombre}*: te ganó {r.lineas} ítem{'s' if r.lineas != 1 else ''} en {n} "
             f"licitaci{'ones' if n != 1 else 'ón'}")
    d = r.diferencia
    if d is None:
        return texto + "."
    if abs(d) < 0.01:
        return texto + ", con precios casi iguales a los tuyos (decidieron otros criterios)."
    promedio = " en promedio" if len(r.diferencias) > 1 else ""  # con un solo ítem comparado no hay promedio
    if d < 0:
        return texto + f", ofertando{promedio} {_porcentaje(d)} más barato que tú."
    return texto + f", ofertando{promedio} {_porcentaje(d)} más caro: ganó por otros criterios (plazo, experiencia, técnica…)."


def texto_posicion(empresa: Empresa, pos: Posicion | None) -> str:
    from .publico import nombre_organismo

    if pos is None:
        return ("🥊 Para ver tu posición frente a la competencia necesito el *RUT de tu empresa*. Escríbeme *RUT* y el "
                "número, por ejemplo: RUT 76.123.456-7")
    if not pos.disputas:
        return ("🥊 *Tu posición en licitaciones*\n\nNo encontré ofertas de tu RUT en licitaciones del último año. Cuando "
                "ofertes en una, aquí verás si ganaste, quién te ganó y a qué precio.\n\n"
                "Sale de los datos abiertos de ChileCompra, que se publican con algunas semanas de atraso.")
    ganadas = pos.de("ganada")
    lineas = ["🥊 *Tu posición en licitaciones* (último año)", ""]
    if pos.resueltas:
        monto = sum(d.monto_ganado for d in ganadas)
        lineas.append(f"Ofertaste en {pos.resueltas} licitaciones ya adjudicadas y ganaste {len(ganadas)} "
                      f"({round(pos.efectividad * 100)}%)" + (f", por {formato_pesos(monto)}." if monto else "."))
    n_desiertas = len(pos.de("desierta"))
    otras = [f"{len(pos.de('pendiente'))} esperando resultado" if pos.de("pendiente") else "",
             (f"{n_desiertas} desierta{'s' if n_desiertas != 1 else ''} o revocada{'s' if n_desiertas != 1 else ''}"
              if n_desiertas else "")]
    if any(otras):
        lineas.append("Además: " + " y ".join(o for o in otras if o) + ".")
    if pos.rivales:
        lineas += ["", "*Quién te gana*"]
        lineas += [f"{i}. {_linea_rival(r)}" for i, r in enumerate(pos.rivales[:MAXIMO_RIVALES], 1)]
    recientes = [d for d in pos.disputas if d.estado in ("ganada", "perdida")][:MAXIMO_RECIENTES]
    if recientes:
        lineas += ["", "*Tus últimas*"]
        for d in recientes:
            organismo = nombre_organismo(d.organismo)
            nombre = d.nombre if len(d.nombre) <= 70 else d.nombre[:69].rstrip() + "…"
            if d.estado == "ganada":
                lineas.append(f"✅ {nombre} ({organismo})" + (f": ganaste {formato_pesos(d.monto_ganado)}" if d.monto_ganado else ""))
            else:
                lineas.append(f"❌ {nombre} ({organismo})" + (f": ganó {d.ganador}" if d.ganador else ""))
    lineas += ["", "Sale de los datos abiertos de ChileCompra (todas las ofertas, no solo la ganadora), que se publican "
                   "con algunas semanas de atraso."]
    return "\n".join(lineas)
