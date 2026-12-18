"""Motor de calce: encuentra las licitaciones que le sirven a cada empresa.

Funciona en tres etapas para mantener bajo el costo de IA sin avisar cosas que no sirven:
1. Prefiltro sin IA: estado, fecha de cierre, región, monto y coincidencia de palabras clave.
2. Un modelo económico evalúa las mejores candidatas y les asigna un puntaje de 0 a 100.
3. Las que pasan el umbral se verifican con el detalle completo y un modelo más capaz, que tiene que nombrar qué
   producto o servicio de la empresa piden. Solo se avisa lo que pasa esa verificación.
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from datetime import datetime
from typing import Callable

import anthropic
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .db import Calce, Empresa, Licitacion, hora_chile
from .ia import AsistenteIA, ErrorIA, puntaje_verificado
from .planes import PLANES_CON_COMPRA_AGIL

ESTADO_PUBLICADA = 5
TIPO_COMPRA_AGIL = "COT"

log = logging.getLogger(__name__)

UMBRAL_VERIFICACION = 60  # desde aquí se le avisaría al cliente: antes se verifica
LOTE_VERIFICACION = 5

STOPWORDS = {
    "a", "al", "con", "de", "del", "el", "en", "la", "las", "lo", "los", "para", "por", "que", "se",
    "su", "sus", "un", "una", "uno", "y", "o", "e", "u", "otros", "otras", "tipo", "segun",
    "servicio", "servicios", "adquisicion", "compra", "suministro", "contratacion",
}


def normalizar(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in sin_tildes if not unicodedata.combining(c))


def tokens(texto: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", normalizar(texto)) if len(t) > 2 and t not in STOPWORDS}


def _raiz(token: str) -> str:
    # Raíz simple para que "guantes", "guante" y "papeles"/"papel" coincidan.
    if token.endswith("s") and len(token) > 4:
        token = token[:-1]
    if token[-1] in "aeo" and len(token) > 4:
        token = token[:-1]
    return token


def _texto_licitacion(lic: Licitacion) -> str:
    partes = [lic.nombre, lic.descripcion]
    for it in lic.items:
        partes += [it.get("categoria") or "", it.get("producto") or "", it.get("descripcion") or ""]
    if lic.clasificacion:
        partes += lic.clasificacion.get("rubros", []) + lic.clasificacion.get("palabras_clave", [])
    return " ".join(partes)


def _compacto(texto: str) -> str:
    """Solo letras y números: 'Región del Libertador ... O´Higgins' contiene 'ohiggins'."""
    return re.sub(r"[^a-z0-9]", "", normalizar(texto))


def region_compatible(empresa: Empresa, lic: Licitacion) -> bool:
    if not empresa.regiones or not lic.region:
        return True
    region = _compacto(lic.region)
    return any(_compacto(r) in region for r in empresa.regiones)


def interes_de_clientes(session: Session, *, planes: tuple[str, ...] | None = None,
                        con_rut: bool = False) -> Callable[[str], bool]:
    """True si el texto comparte alguna palabra clave con un cliente activo (de esos planes, si se indican; con
    `con_rut`, también las empresas de cualquier plan que dieron su RUT).

    Filtra las órdenes de compra que vale la pena guardar y las Compras Ágiles cuyo detalle vale la pena pedir.
    """
    condicion = Empresa.plan.in_(planes) if planes else Empresa.plan != "gratis"
    if con_rut:
        condicion = or_(condicion, Empresa.rut != "")
    consulta = select(Empresa).where(condicion)
    claves = {
        _raiz(t)
        for e in session.scalars(consulta)
        for kw in e.palabras_clave for t in tokens(kw)
    }
    return lambda texto: bool(claves & {_raiz(t) for t in tokens(texto)})


def monto_compatible(empresa: Empresa, lic: Licitacion) -> bool:
    if lic.monto_estimado is None:
        return True
    if empresa.monto_max is not None and lic.monto_estimado > empresa.monto_max:
        return False
    if empresa.monto_min is not None and lic.monto_estimado < empresa.monto_min:
        return False
    return True


def _frases(empresa: Empresa) -> list[frozenset[str]]:
    return [frozenset(r) for r in ({_raiz(t) for t in tokens(kw)} for kw in empresa.palabras_clave) if r]


def _raices_licitacion(lic: Licitacion) -> set[str]:
    return {_raiz(t) for t in tokens(_texto_licitacion(lic))}


VARIANTE_LARGO_MINIMO = 7


def con_variantes(raices: set[str], claves: set[str]) -> set[str]:
    """Agrega las claves largas que aparecen dentro de una palabra de la licitación: el cliente escribió "ferasiro" y
    la licitación pide "DEFERASIROX". Solo claves largas, para que "drog" no calce con cualquier cosa."""
    unido = " ".join(raices)
    return raices | {c for c in claves if len(c) >= VARIANTE_LARGO_MINIMO and c not in raices and c in unido}


def _claves_largas(frases: list[frozenset[str]]) -> set[str]:
    return {next(iter(f)) for f in frases if len(f) == 1}


def _puntaje(frases: list[frozenset[str]], texto: set[str], pesos: dict[frozenset[str], float] | None = None) -> float:
    if not frases:
        return 0.0
    peso = (lambda f: pesos.get(f, 1.0)) if pesos else (lambda f: 1.0)
    completas = sum(peso(f) for f in frases if f <= texto)
    parciales = sum(peso(f) * len(f & texto) / len(f) for f in frases if not f <= texto)
    total = sum(peso(f) for f in frases)
    return (completas + 0.25 * parciales) / total if total else 0.0


def frecuencias(frases: list[frozenset[str]], textos: list[set[str]]) -> dict[frozenset[str], int]:
    """En cuántas licitaciones aparece completa cada palabra clave."""
    return {f: sum(1 for t in textos if f <= t) for f in set(frases)}


def pesos_por_especificidad(frecuencia: dict[frozenset[str], int], total: int) -> dict[frozenset[str], float]:
    """Una palabra clave que aparece en pocas licitaciones ("carfilzomib") pesa mucho más que una que aparece en
    muchas ("medicamentos"): así lo específico que vende la empresa no queda tapado por términos generales."""
    return {f: 0.1 + math.log((total + 1) / (n + 1)) for f, n in frecuencia.items()}


# Un producto propio de la empresa: lo nombró ella misma en su descripción y aparece en muy pocas licitaciones
# abiertas. Con 3.900 abiertas, "quimioterapia" (15) o "registro sanitario" (23) ya son de rubro, no un producto.
ESPECIFICA_MAXIMO = 0.005
ESPECIFICA_MINIMO_ABSOLUTO = 2


def especificas(frecuencia: dict[frozenset[str], int], total: int, descripcion: str = "") -> set[frozenset[str]]:
    tope = max(ESPECIFICA_MINIMO_ABSOLUTO, ESPECIFICA_MAXIMO * total)
    nombradas = {_raiz(t) for t in tokens(descripcion or "")}
    return {f for f, n in frecuencia.items() if 0 < n <= tope and f <= nombradas}


def fuera_de_region(empresa: Empresa, lic: Licitacion) -> bool:
    """La licitación es de una región que la empresa no eligió (solo se avisa si pide justo lo que vende)."""
    return not region_compatible(empresa, lic)


def puntaje_prefiltro(empresa: Empresa, lic: Licitacion) -> float:
    """Puntaje de 0 a 1 según cuántas palabras clave de la empresa aparecen completas en la licitación.

    Una palabra clave de varias palabras ("soporte técnico") solo cuenta si aparecen todas, así
    términos genéricos sueltos ("técnico", "equipo") no inflan el puntaje. Las coincidencias
    parciales suman poco y solo sirven para desempatar.
    """
    if not region_compatible(empresa, lic) or not monto_compatible(empresa, lic):
        return 0.0
    return _puntaje(_frases(empresa), _raices_licitacion(lic))


def _evaluable(empresa: Empresa, lic: Licitacion) -> bool:
    """Las Compras Ágiles son del plan Pro y se evalúan solo cuando ya tienen el detalle (productos)."""
    if lic.tipo != TIPO_COMPRA_AGIL:
        return True
    return empresa.plan in PLANES_CON_COMPRA_AGIL and bool((lic.raw or {}).get("detalle"))


def candidatas(
    session: Session,
    empresa: Empresa,
    *,
    momento: datetime | None = None,
    limite: int = 20,
    minimo: float = 0.05,
    solo_compra_agil: bool = False,
) -> list[tuple[Licitacion, float]]:
    # Mercado Público informa los cierres en hora de Chile.
    cierre_minimo = hora_chile(momento)
    ya_evaluadas = select(Calce.licitacion_codigo).where(Calce.empresa_id == empresa.id)
    consulta = select(Licitacion).where(
        Licitacion.estado_codigo == ESTADO_PUBLICADA,
        (Licitacion.fecha_cierre.is_(None)) | (Licitacion.fecha_cierre > cierre_minimo),
        Licitacion.codigo.not_in(ya_evaluadas),
    )
    if solo_compra_agil:
        consulta = consulta.where(Licitacion.tipo == TIPO_COMPRA_AGIL)
    abiertas = [lic for lic in session.scalars(consulta) if _evaluable(empresa, lic)]
    frases = _frases(empresa)
    largas = _claves_largas(frases)
    textos = {lic.codigo: con_variantes(_raices_licitacion(lic), largas) for lic in abiertas}
    frecuencia = frecuencias(frases, list(textos.values()))
    pesos = pesos_por_especificidad(frecuencia, len(abiertas))
    propias = especificas(frecuencia, len(abiertas), empresa.descripcion)
    puntuadas = []
    for lic in abiertas:
        texto = textos[lic.codigo]
        if not monto_compatible(empresa, lic):
            continue
        pide_lo_suyo = any(f <= texto for f in propias)
        # Fuera de sus regiones solo entra si pide justo un producto suyo (carfilzomib, no "medicamentos"): quien
        # vende productos suele despachar a todo el país. Las Compras Ágiles son compras locales: no.
        if not region_compatible(empresa, lic) and (lic.tipo == TIPO_COMPRA_AGIL or not pide_lo_suyo):
            continue
        p = _puntaje(frases, texto, pesos)
        # Basta una palabra clave completa: con muchas palabras clave, un producto específico pedido daría un
        # puntaje bajo y quedaría fuera justo lo que la empresa vende.
        if p >= minimo or any(f <= texto for f in frases):
            puntuadas.append((lic, p, pide_lo_suyo))
    # Primero lo que pide un producto suyo: si no, las compras generales del rubro lo dejan fuera del límite.
    puntuadas.sort(key=lambda t: (t[2], t[1]), reverse=True)
    return [(lic, p) for lic, p, _ in puntuadas[:limite]]


MOTIVOS_PREFERENCIA = {"rubro": "no es mi rubro", "tamano": "monto o plazo", "otro": "otra razón", "": "sin motivo"}
PREFERENCIAS_MAXIMO = 10


def preferencias(session: Session, empresa: Empresa) -> dict[str, list]:
    """Las últimas licitaciones que la empresa marcó con 👍 y con 👎 (y por qué), para que la IA afine el calce."""
    filas = session.execute(
        select(Calce.valoracion, Calce.motivo_valoracion, Licitacion.nombre)
        .join(Licitacion, Licitacion.codigo == Calce.licitacion_codigo)
        .where(Calce.empresa_id == empresa.id, Calce.valoracion.is_not(None))
        .order_by(Calce.valorado_en.desc()).limit(4 * PREFERENCIAS_MAXIMO)
    ).all()
    le_sirven = [nombre for valor, _, nombre in filas if valor > 0][:PREFERENCIAS_MAXIMO]
    no_le_sirven = [{"nombre": nombre, "motivo": MOTIVOS_PREFERENCIA.get(motivo, motivo)}
                    for valor, motivo, nombre in filas if valor < 0][:PREFERENCIAS_MAXIMO]
    return {"le_sirven": le_sirven, "no_le_sirven": no_le_sirven}


def buscar_calces(
    session: Session,
    empresa: Empresa,
    ia: AsistenteIA,
    *,
    momento: datetime | None = None,
    limite: int = 20,
    solo_compra_agil: bool = False,
) -> list[Calce]:
    """Evalúa con IA las mejores candidatas, verifica las que se avisarían y guarda el resultado."""
    seleccion = candidatas(session, empresa, momento=momento, limite=limite, solo_compra_agil=solo_compra_agil)
    if not seleccion:
        return []
    prefiltro = {lic.codigo: p for lic, p in seleccion}
    por_codigo = {lic.codigo: lic for lic, _ in seleccion}
    prefs = preferencias(session, empresa)
    evaluaciones = []
    for ev in ia.evaluar_calce(empresa, [lic for lic, _ in seleccion], preferencias=prefs):
        if ev.codigo in prefiltro and ev.codigo not in {e.codigo for e in evaluaciones}:  # sin códigos inventados
            evaluaciones.append(ev)
    a_verificar = [ev.codigo for ev in evaluaciones if ev.puntaje >= UMBRAL_VERIFICACION]
    verificadas = _verificar(empresa, ia, [por_codigo[c] for c in a_verificar], prefs)
    nuevos: list[Calce] = []
    for ev in evaluaciones:
        puntaje, razon = max(0, min(100, ev.puntaje)), ev.razon
        if ev.codigo in a_verificar:
            if ev.codigo not in verificadas:
                continue  # no se pudo verificar: no se guarda, así se vuelve a evaluar en el próximo ciclo
            puntaje, razon = verificadas[ev.codigo]
        calce = Calce(
            empresa_id=empresa.id,
            licitacion_codigo=ev.codigo,
            puntaje=puntaje,
            razon=razon.strip(),
            puntaje_prefiltro=prefiltro[ev.codigo],
        )
        session.add(calce)
        nuevos.append(calce)
    session.commit()
    return sorted(nuevos, key=lambda c: c.puntaje, reverse=True)


def _verificar(empresa: Empresa, ia: AsistenteIA, licitaciones: list[Licitacion],
               prefs: dict[str, list]) -> dict[str, tuple[int, str]]:
    """código → (puntaje, razón) verificados. Las de un lote que falla quedan fuera."""
    resultado: dict[str, tuple[int, str]] = {}
    for i in range(0, len(licitaciones), LOTE_VERIFICACION):
        lote = licitaciones[i:i + LOTE_VERIFICACION]
        codigos = {lic.codigo for lic in lote}
        try:
            for v in ia.verificar_calce(empresa, lote, preferencias=prefs):
                if v.codigo in codigos:
                    resultado[v.codigo] = (puntaje_verificado(v), v.razon)
        except (ErrorIA, anthropic.APIError) as e:
            log.warning("No se pudieron verificar %d calces de la empresa %s: %s", len(lote), empresa.id, e)
    return resultado
