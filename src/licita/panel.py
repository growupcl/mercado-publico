"""Panel web del cliente: sus oportunidades, su agenda y sus palabras clave, en /cuenta/{token}/….

Complementa a WhatsApp, no lo reemplaza: cada acción usa la misma lógica que los botones del resumen (👍/👎 con su
motivo, "Voy a postular", QUITAR), así que da lo mismo dónde la haga.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .agenda import Hito, garantias_de, hitos, marcar_postulacion, menciona_garantia, texto_garantias
from .calce import candidatas, fuera_de_region
from .conversacion import MOTIVOS_DESCARTE
from .db import Calce, Empresa, Licitacion, Postulacion, ahora, hora_chile
from .resumen import es_compra_agil, url_ficha

# Igual que el resumen diario: bajo este puntaje la IA juzgó que no calza.
PUNTAJE_MINIMO = 60
MAXIMO_OPORTUNIDADES = 100
VISTAS = ("abiertas", "descartadas")
ORDENES = ("puntaje", "cierre")


@dataclass
class Oportunidad:
    calce: Calce
    lic: Licitacion
    dias: int | None  # días al cierre (0: cierra hoy)
    en_agenda: bool
    fuera_de_region: bool

    @property
    def compra_agil(self) -> bool:
        return es_compra_agil(self.lic)

    @property
    def url_ficha(self) -> str:
        return url_ficha(self.lic)


def _dias(lic: Licitacion, ahora_cl: datetime) -> int | None:
    return (lic.fecha_cierre.date() - ahora_cl.date()).days if lic.fecha_cierre else None


def oportunidades(session: Session, empresa: Empresa, momento: datetime | None = None, *, vista: str = "abiertas",
                  orden: str = "puntaje") -> list[Oportunidad]:
    """Calces de la empresa con licitaciones aún abiertas. `vista`: las vigentes o las que marcó como 👎."""
    ahora_cl = hora_chile(momento)
    consulta = (
        select(Calce, Licitacion).join(Licitacion, Licitacion.codigo == Calce.licitacion_codigo)
        .where(Calce.empresa_id == empresa.id, Calce.puntaje >= PUNTAJE_MINIMO,
               (Licitacion.fecha_cierre.is_(None)) | (Licitacion.fecha_cierre > ahora_cl))
    )
    if vista == "descartadas":
        consulta = consulta.where(Calce.valoracion == -1)
    else:
        consulta = consulta.where((Calce.valoracion.is_(None)) | (Calce.valoracion != -1))
    if orden == "cierre":
        consulta = consulta.order_by(Licitacion.fecha_cierre.nulls_last(), Calce.puntaje.desc())
    else:
        consulta = consulta.order_by(Calce.puntaje.desc(), Licitacion.fecha_cierre.nulls_last())
    filas = session.execute(consulta.limit(MAXIMO_OPORTUNIDADES)).all()
    agenda = set(session.scalars(select(Postulacion.licitacion_codigo).where(
        Postulacion.empresa_id == empresa.id, Postulacion.activa.is_(True))))
    return [Oportunidad(calce=c, lic=lic, dias=_dias(lic, ahora_cl), en_agenda=lic.codigo in agenda,
                        fuera_de_region=fuera_de_region(empresa, lic)) for c, lic in filas]


def _calce(session: Session, empresa: Empresa, codigo: str) -> Calce | None:
    return session.scalar(select(Calce).where(Calce.empresa_id == empresa.id, Calce.licitacion_codigo == codigo))


def valorar(session: Session, empresa: Empresa, codigo: str, valor: str, motivo: str = "",
            momento: datetime | None = None) -> bool:
    """👍 ("+"), 👎 ("-", con su motivo) o deshacer ("" vuelve a mostrarla). False si no es un calce suyo."""
    calce = _calce(session, empresa, codigo)
    if calce is None or valor not in ("+", "-", ""):
        return False
    calce.valorado_en = momento or ahora()
    if valor == "+":
        calce.valoracion, calce.motivo_valoracion = 1, ""
    elif valor == "-":
        calce.valoracion = -1
        calce.motivo_valoracion = motivo if motivo in MOTIVOS_DESCARTE else "otro"
    else:
        calce.valoracion, calce.motivo_valoracion, calce.valorado_en = None, "", None
    session.commit()
    return True


def postular(session: Session, empresa: Empresa, codigo: str, momento: datetime | None = None) -> str:
    """La anota en su agenda, como el botón "Voy a postular". Devuelve "anotada", "cerrada", "llena" o "no_existe"."""
    momento = momento or ahora()
    lic = session.get(Licitacion, codigo)
    calce = _calce(session, empresa, codigo)
    if lic is None or calce is None:
        return "no_existe"
    marcar_postulacion(session, empresa, lic, momento)
    activa = session.scalar(select(Postulacion.activa).where(Postulacion.empresa_id == empresa.id,
                                                            Postulacion.licitacion_codigo == codigo))
    if not activa:
        session.rollback()
        return "cerrada" if lic.fecha_cierre and lic.fecha_cierre <= hora_chile(momento) else "llena"
    if calce.valoracion is None:
        calce.valoracion, calce.valorado_en = 1, momento  # si va a postular, le sirve
    session.commit()
    return "anotada"


# --- Agenda ---

@dataclass
class EntradaAgenda:
    lic: Licitacion
    proximos: list[Hito] = field(default_factory=list)  # plazos que aún no pasan
    garantias: str = ""  # resumen de las garantías exigidas, si se analizaron las bases
    pide_bases: bool = False  # la publicación menciona garantía pero no tenemos las bases

    @property
    def url_ficha(self) -> str:
        return url_ficha(self.lic)


def agenda(session: Session, empresa: Empresa, momento: datetime | None = None) -> list[EntradaAgenda]:
    ahora_cl = hora_chile(momento)
    filas = session.execute(
        select(Licitacion).join(Postulacion, Postulacion.licitacion_codigo == Licitacion.codigo)
        .where(Postulacion.empresa_id == empresa.id, Postulacion.activa.is_(True))
        .order_by(Licitacion.fecha_cierre.nulls_last(), Postulacion.id)
    ).scalars().all()
    entradas = []
    for lic in filas:
        garantias = garantias_de(session, lic)
        entradas.append(EntradaAgenda(
            lic=lic, proximos=[h for h in hitos(lic) if h.cuando > ahora_cl],
            garantias=texto_garantias(garantias) if garantias else "",
            pide_bases=not garantias and menciona_garantia(lic),
        ))
    return entradas


def quitar(session: Session, empresa: Empresa, codigo: str) -> bool:
    post = session.scalar(select(Postulacion).where(Postulacion.empresa_id == empresa.id,
                                                    Postulacion.licitacion_codigo == codigo, Postulacion.activa.is_(True)))
    if post is None:
        return False
    post.activa = False
    session.commit()
    return True


# --- Palabras clave ---

MAXIMO_PALABRAS = 40
LARGO_PALABRA = (3, 60)


class ErrorPalabras(ValueError):
    pass


def leer_palabras(texto: str) -> list[str]:
    """Una por línea o separadas por coma, sin repetir (sin importar mayúsculas)."""
    vistas, palabras = set(), []
    for parte in re.split(r"[\n,;]+", texto or ""):
        palabra = " ".join(parte.split()).strip(" .-·•")
        if palabra and palabra.lower() not in vistas:
            vistas.add(palabra.lower())
            palabras.append(palabra)
    return palabras


def guardar_palabras(session: Session, empresa: Empresa, texto: str) -> list[str]:
    """Reemplaza las palabras clave. Lo aún no enviado se vuelve a evaluar con las nuevas (como al cambiar el perfil)."""
    palabras = leer_palabras(texto)
    if not palabras:
        raise ErrorPalabras("Escribe al menos una palabra clave.")
    if len(palabras) > MAXIMO_PALABRAS:
        raise ErrorPalabras(f"Son demasiadas: deja las {MAXIMO_PALABRAS} más importantes.")
    minimo, maximo = LARGO_PALABRA
    if malas := [p for p in palabras if not minimo <= len(p) <= maximo]:
        raise ErrorPalabras(f"Revisa «{malas[0]}»: cada palabra clave debe tener entre {minimo} y {maximo} letras.")
    if palabras != list(empresa.palabras_clave or []):
        empresa.palabras_clave = palabras
        session.execute(delete(Calce).where(Calce.empresa_id == empresa.id, Calce.notificado.is_(False)))
    session.commit()
    return palabras


@dataclass
class VistaPrevia:
    total: int
    ejemplos: list[Licitacion]


def vista_previa(session: Session, empresa: Empresa, momento: datetime | None = None, *, ejemplos: int = 5) -> VistaPrevia:
    """Cuántas licitaciones abiertas (aún no evaluadas) tienen sus palabras: las que la IA revisará en el próximo ciclo."""
    lista = candidatas(session, empresa, momento=momento, limite=200)
    return VistaPrevia(total=len(lista), ejemplos=[lic for lic, _ in lista[:ejemplos]])
