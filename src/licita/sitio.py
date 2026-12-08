"""Páginas públicas del sitio pensadas para buscadores e IA.

- /licitaciones, /licitaciones/region/{region}, /licitaciones/rubro/{rubro}: licitaciones abiertas, paginadas.
- /licitacion/{codigo}: ficha de una licitación o Compra Ágil, con enlace a la ficha oficial de Mercado Público.
- /buscar: demo sin registro (no se indexa).
- /robots.txt, /sitemap.xml, /llms.txt, /favicon.svg, /og.png y la clave de IndexNow.
"""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import sessionmaker

from .db import ahora
from .radar import calendario_organismo
from .transparencia import guia_producto, indicadores_organismo, productos_con_guia
from .planes import DIAS_PRUEBA, PLANES, PRECIO_FUNDADOR_PRO, formato_pesos, monto
from .publico import (
    POR_PAGINA, REGION_POR_SLUG, REGIONES_PUBLICAS, RUBRO_POR_SLUG, RUBROS, Cache, Ficha, adjudicadas_recientes, buscar, cargar_abiertas,
    a_organismo, cargar_ficha, con_articulo, ejemplo_resumen, estadisticas, nombre_organismo, organismos_recientes, pagina, recientes_de_organismo,
    slug_organismo,
)

log = logging.getLogger(__name__)
ESTATICOS = Path(__file__).parent / "estaticos"
CACHE_PUBLICO = {"Cache-Control": "public, max-age=300"}
CACHE_ESTATICO = {"Cache-Control": "public, max-age=604800"}
NO_INDEXAR = {"X-Robots-Tag": "noindex"}
MAX_URLS_INDEXNOW = 10_000


def clave_indexnow(url_publica: str) -> str:
    """Clave pública de IndexNow (Bing, Yandex, Seznam, Naver...): fija por dominio, se publica en /{clave}.txt."""
    return hashlib.sha256(f"calza-indexnow:{url_publica}".encode()).hexdigest()[:32]


def avisar_indexnow(url_publica: str, urls: list[str], *, http: httpx.Client | None = None) -> int:
    """Avisa a los buscadores compatibles con IndexNow que estas URL son nuevas o cambiaron."""
    urls = urls[:MAX_URLS_INDEXNOW]
    if not urls:
        return 0
    clave = clave_indexnow(url_publica)
    cuerpo = {
        "host": url_publica.split("://", 1)[-1].split("/", 1)[0], "key": clave,
        "keyLocation": f"{url_publica}/{clave}.txt", "urlList": urls,
    }
    cliente = http or httpx.Client(timeout=30)
    try:
        r = cliente.post("https://api.indexnow.org/indexnow", json=cuerpo)
    finally:
        if http is None:
            cliente.close()
    if r.status_code not in (200, 202):
        raise RuntimeError(f"IndexNow respondió {r.status_code}: {r.text[:200]}")
    return len(urls)


def faq(con_tarjeta: bool = False) -> list[tuple[str, str]]:
    pyme, pro = PLANES["pyme"], PLANES["pro"]
    return [
        ("¿Qué es Calza?",
         "Calza es un copiloto para pymes chilenas que le venden al Estado. Revisa Mercado Público varias veces al día, "
         "te avisa por WhatsApp las licitaciones y Compras Ágiles que calzan con lo que vendes y te explica las bases "
         "en palabras simples."),
        ("¿De dónde salen los datos?",
         "De la API oficial de Mercado Público (ChileCompra), que es pública. Calza es un servicio independiente, no "
         "afiliado a ChileCompra; cada licitación enlaza a su ficha oficial, donde se oferta."),
        ("¿Cuánto cuesta?",
         f"El plan Pyme cuesta {formato_pesos(pyme.mensual)} al mes y el Pro {formato_pesos(pro.mensual)} "
         f"(los primeros clientes Pro pagan {formato_pesos(PRECIO_FUNDADOR_PRO)} de por vida). Pagando un año se "
         f"ahorra un 10%. Precios con IVA. Los primeros {DIAS_PRUEBA} días son gratis, con todo lo del plan Pro"
         + (": registras tu tarjeta para activarlos, el primer cobro es al terminar y si cancelas antes no pagas nada."
            if con_tarjeta else ", sin tarjeta: al terminar te avisamos y eliges si te suscribes.")),
        ("¿Cómo sabe Calza qué licitaciones me sirven?",
         "Describes en tus palabras lo que vendes, tus regiones y el monto que te interesa. Calza compara cada licitación "
         "nueva con tu perfil y le asigna un porcentaje de calce; solo te llegan las que superan el umbral."),
        ("¿Qué es una Compra Ágil?",
         "Es la modalidad de Mercado Público para compras de menor monto: el organismo pide cotizaciones con plazos muy "
         "cortos, a veces de uno o dos días. En el plan Pro aparecen en tu resumen diario y, como suele ganar quien "
         "cotiza primero, Calza te avisa por WhatsApp apenas se publica una que te calza."),
        ("¿Me llega solo por WhatsApp?",
         "El resumen diario llega por WhatsApp y además una copia a tu correo, que puedes desactivar desde tu cuenta. "
         "Por WhatsApp puedes pedir el detalle de cada licitación, marcar con 👍 o 👎 las que te sirven para afinar lo "
         "que recibes y escribir PERFIL para cambiar qué vendes, tus regiones o tu monto máximo."),
        ("¿Cómo funciona el análisis de bases?",
         "Envías el PDF o Word de las bases por WhatsApp y recibes un resumen con requisitos, garantías, documentos, "
         "plazos y criterios de evaluación. Es una ayuda para leer más rápido: lo que vale son siempre las bases oficiales."),
        ("¿Necesito estar inscrito en Mercado Público?",
         "Para ofertar necesitas una cuenta de proveedor en mercadopublico.cl. Para firmar contratos con el Estado "
         "normalmente se exige además estar inscrito y hábil en el Registro de Proveedores. Calza te avisa y te ayuda "
         "a preparar la oferta; la postulación la haces tú en Mercado Público."),
        ("¿Puedo cancelar cuando quiera?",
         "Sí. No hay permanencia mínima: desactivas la renovación desde tu cuenta y sigues con el servicio hasta el fin "
         "del período pagado."),
    ]


def ofertas_ld() -> list[dict]:
    return [
        {"@type": "Offer", "name": f"Plan {p.nombre} {periodo}", "price": valor, "priceCurrency": "CLP",
         "category": "subscription"}
        for p in PLANES.values()
        for periodo, valor in (("mensual", p.mensual), ("anual", monto(p.codigo, "anual")))
    ]


# Precios en la ficha pública: pocos ítems y solo con código de producto (consulta por índice); se guardan 12 horas.
ITEMS_CON_PRECIO = 3
CALCULANDO = object()  # resultado aún no disponible de un cálculo en segundo plano
HORAS_CACHE_PRECIOS = 12
MINIMO_COMPRAS_PUBLICO = 5  # en una página pública, un rango con 3 o 4 compras se ve poco confiable


def precios_publicos(session, f: Ficha) -> list[dict]:
    """Rango habitual de precio de los primeros ítems con referencia confiable (no dispersa ni de compras mucho más chicas
    o más grandes que la licitación)."""
    from .precios import referencia_item

    filas = []
    presupuesto = None
    if len(f.items) == 1 and f.monto_estimado:  # con un solo ítem, el presupuesto es de ese ítem
        cantidad = f.items[0].get("cantidad")
        presupuesto = f.monto_estimado / (cantidad if isinstance(cantidad, (int, float)) and cantidad > 0 else 1)
    for item in f.items:
        if len(filas) >= ITEMS_CON_PRECIO:
            break
        if not item.get("codigo_producto"):
            continue
        ref = referencia_item(session, item, region=f.region, contexto=f.nombre, presupuesto=presupuesto)
        if ref is None or ref.dispersa or ref.fuera_de_escala or ref.observaciones < MINIMO_COMPRAS_PUBLICO:
            continue
        filas.append({"codigo": str(item.get("codigo_producto")),
                      "producto": item.get("producto") or item.get("categoria") or "", "unidad": item.get("unidad") or "",
                      "p25": ref.p25, "p75": ref.p75, "observaciones": ref.observaciones,
                      "parecidos": ref.por_similitud or bool(ref.parecidas_a) or ref.por_tamano})
    return filas


def faq_organismo(nombre: str, con_tarjeta: bool = False, calendario: list | None = None,
                  indicadores=None) -> list[tuple[str, str]]:
    cuando = []
    if indicadores is not None and indicadores.como_compra:
        partes = ", ".join(f"{pct}% por {modo.lower()}" for modo, pct in indicadores.como_compra[:3])
        texto = f"En los últimos dos años, de lo que {nombre} compró en Mercado Público, {partes}."
        if indicadores.un_oferente:
            uno, total = indicadores.un_oferente
            texto += f" {uno} de sus últimas {total} licitaciones adjudicadas tuvieron un solo oferente."
        cuando.append((f"¿Cómo compra {nombre}?", texto + " Más empresas compitiendo suele significar mejores precios."))
    if calendario:
        ejemplos = "; ".join(f"{r.producto.lower()} (licitó en {r.licito_en})" for r in calendario[:3])
        cuando = [(f"¿Cuándo licita {nombre}?",
                   f"Según sus compras de los últimos años, {nombre} licita seguido, por ejemplo: {ejemplos}. "
                   f"La próxima vez podría ser alrededor de {calendario[0].cuando}. Son estimaciones: las fechas "
                   "dependen del organismo. Con el plan Pro de Calza te avisamos semanas antes.")]
    return cuando + [
        (f"¿Cómo le vendo {a_organismo(nombre)}?",
         f"{nombre} compra a través de Mercado Público. Para ofertar necesitas una cuenta de proveedor en "
         "mercadopublico.cl; cada licitación tiene sus bases, plazos y requisitos, y la oferta se presenta en la ficha "
         "oficial antes del cierre. Las compras más pequeñas suelen hacerse por Compra Ágil, con plazos de uno a tres días."),
        (f"¿Cómo me entero de las licitaciones nuevas de {nombre}?",
         "Puedes revisar Mercado Público todos los días o dejar que Calza lo haga por ti: le dices qué vendes y en qué "
         "regiones trabajas, y cada día hábil a las 8:00 te llegan por WhatsApp las licitaciones nuevas que calzan con tu "
         f"empresa, de este y otros organismos. Los primeros {DIAS_PRUEBA} días son gratis"
         + (", sin tarjeta." if not con_tarjeta else ".")),
        ("¿Qué incluye el aviso de Calza?",
         "Qué piden, el monto estimado, cuándo cierra y los requisitos a revisar. Si envías las bases en PDF, Calza te "
         "las resume en palabras simples, y en el plan Pro te muestra a qué precio se ha comprado antes lo mismo."),
    ]


def crear_router_publico(
    Sesion: sessionmaker, *, plantillas: Jinja2Templates, url_publica: str, fundador_disponible,
    cache: Cache | None = None, con_tarjeta: bool = False,
) -> APIRouter:
    router = APIRouter()
    cache = cache or Cache(segundos=300)
    indice = Cache(segundos=300)  # código → ficha abierta; cálculo rápido con su propio candado
    mapa = Cache(segundos=300)  # sitemap.xml
    indexnow = clave_indexnow(url_publica)
    plantillas.env.filters["miles"] = lambda n: f"{n:,}".replace(",", ".")
    plantillas.env.filters["a_organismo"] = a_organismo
    plantillas.env.filters["con_articulo"] = con_articulo
    plantillas.env.globals["item_list_ld"] = lambda fichas, desde=0: [
        {"@type": "ListItem", "position": desde + i, "url": f"{url_publica}/licitacion/{f.codigo}", "name": f.nombre}
        for i, f in enumerate(fichas, 1)
    ]
    plantillas.env.globals["migas_ld"] = lambda items: {
        "@context": "https://schema.org", "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i, "name": nombre, "item": url_publica + url}
            for i, (nombre, url) in enumerate([("Inicio", "/"), *items], 1)
        ],
    }

    # Precios de referencia de cada ficha: consultan millones de precios. Van en segundo plano con 2 hilos, así muchas
    # fichas pedidas a la vez (buscadores) no agotan las conexiones a la base; si no están en 2 s, la ficha sale sin ellos.
    precios_cache = Cache(segundos=HORAS_CACHE_PRECIOS * 3600, trabajadores=2)

    def precios_de(f: Ficha) -> list[dict]:
        def calcular():
            try:
                with Sesion() as s:
                    return precios_publicos(s, f)
            except Exception:
                log.exception("No se pudieron calcular los precios públicos de %s", f.codigo)
                return []
        return precios_cache.obtener_sin_bloquear(f.codigo, calcular, esperar=2, defecto=[])

    def abiertas() -> list[Ficha]:
        """Al vencer se sigue usando la lista anterior mientras se recarga, así ninguna visita espera la recarga."""
        def calcular():
            with Sesion() as s:
                return cargar_abiertas(s)
        return cache.obtener_sin_bloquear("abiertas", calcular, esperar=120, defecto=[])

    def fundador() -> bool:
        def calcular():
            with Sesion() as s:
                return fundador_disponible(s)
        return cache.obtener("fundador", calcular)

    def html(request: Request, plantilla: str, contexto: dict, *, estado: int = 200, encabezados: dict | None = None):
        return plantillas.TemplateResponse(request, plantilla, contexto, status_code=estado,
                                           headers=encabezados if encabezados is not None else CACHE_PUBLICO)

    @router.get("/", response_class=HTMLResponse)
    def inicio(request: Request):
        fichas = abiertas()
        return html(request, "inicio.html", {
            "planes": list(PLANES.values()), "anual": {c: monto(c, "anual") for c in PLANES},
            "fundador": fundador(), "precio_fundador": PRECIO_FUNDADOR_PRO, "dias_prueba": DIAS_PRUEBA,
            "stats": estadisticas(fichas), "ejemplos": cache.obtener("ejemplos", lambda: ejemplo_resumen(fichas)),
            "ultimas": [f for f in fichas if not f.es_compra_agil][:6],
            "regiones": REGIONES_PUBLICAS, "rubros": RUBROS, "faq": faq(con_tarjeta),
            "faq_ld": [{"@type": "Question", "name": p, "acceptedAnswer": {"@type": "Answer", "text": r}} for p, r in faq(con_tarjeta)],
            "ofertas_ld": ofertas_ld(),
        })

    def listado(request: Request, fichas: list[Ficha], numero: int, *, titulo: str, h1: str, intro: str,
                ruta: str, migas: list[tuple[str, str]], region=None, rubro=None):
        items, numero, total = pagina(fichas, numero)
        canonical = url_publica + ruta + (f"?pagina={numero}" if numero > 1 else "")
        return html(request, "licitaciones.html", {
            "titulo": titulo + (f" (página {numero})" if numero > 1 else ""), "h1": h1, "intro": intro,
            "fichas": items, "total_fichas": len(fichas), "numero": numero, "total_paginas": total, "ruta": ruta,
            "canonical": canonical, "migas": migas, "regiones": REGIONES_PUBLICAS, "rubros": RUBROS,
            "region_actual": region, "rubro_actual": rubro, "stats": estadisticas(fichas), "por_pagina": POR_PAGINA,
            "dias_prueba": DIAS_PRUEBA,
        })

    @router.get("/licitaciones", response_class=HTMLResponse)
    def licitaciones(request: Request, pagina: int = 1):
        fichas = abiertas()
        return listado(
            request, fichas, pagina, titulo="Licitaciones abiertas de Mercado Público hoy",
            h1="Licitaciones abiertas en Mercado Público",
            intro=(f"{len(fichas)} licitaciones y Compras Ágiles del Estado de Chile abiertas para ofertar, "
                   "actualizadas varias veces al día. Filtra por región o rubro, o deja que Calza te avise "
                   "por WhatsApp solo las que calzan con tu negocio."),
            ruta="/licitaciones", migas=[("Licitaciones", "/licitaciones")],
        )

    @router.get("/licitaciones/region/{region_slug}", response_class=HTMLResponse)
    def por_region(request: Request, region_slug: str, pagina: int = 1):
        region = REGION_POR_SLUG.get(region_slug)
        if region is None:
            raise HTTPException(status_code=404)
        fichas = [f for f in abiertas() if region.contiene(f)]
        return listado(
            request, fichas, pagina, titulo=f"Licitaciones abiertas en la {region.titulo}",
            h1=f"Licitaciones abiertas en la {region.titulo}",
            intro=(f"{len(fichas)} licitaciones y Compras Ágiles de organismos públicos de la {region.titulo} "
                   "abiertas hoy en Mercado Público: municipios, servicios de salud, colegios y más."),
            ruta=f"/licitaciones/region/{region.slug}",
            migas=[("Licitaciones", "/licitaciones"), (region.titulo, f"/licitaciones/region/{region.slug}")],
            region=region,
        )

    @router.get("/licitaciones/rubro/{rubro_slug}", response_class=HTMLResponse)
    def por_rubro(request: Request, rubro_slug: str, pagina: int = 1):
        rubro = RUBRO_POR_SLUG.get(rubro_slug)
        if rubro is None:
            raise HTTPException(status_code=404)
        fichas = [f for f in abiertas() if rubro.contiene(f)]
        nombre = rubro.nombre.lower()
        return listado(
            request, fichas, pagina, titulo=f"Licitaciones de {nombre} abiertas en Mercado Público",
            h1=f"Licitaciones de {nombre}",
            intro=(f"{len(fichas)} licitaciones y Compras Ágiles abiertas hoy en Mercado Público relacionadas con "
                   f"{nombre} ({', '.join(rubro.frases[:4])} y más), en todo Chile."),
            ruta=f"/licitaciones/rubro/{rubro.slug}",
            migas=[("Licitaciones", "/licitaciones"), (rubro.nombre, f"/licitaciones/rubro/{rubro.slug}")],
            rubro=rubro,
        )

    organismos_cache = Cache(segundos=3600)

    def organismos(esperar: float = 0) -> dict[str, str] | None:
        """slug → nombre de los organismos con página: los que publicaron en el último año y los con abiertas hoy.
        None si todavía se está calculando (tras un reinicio): quien lo necesita sí o sí espera `esperar` segundos."""
        def calcular():
            with Sesion() as s:
                conocidos = organismos_recientes(s)
            conocidos.update({slug_organismo(f.organismo): f.organismo for f in abiertas() if f.organismo})
            return conocidos
        return organismos_cache.obtener_sin_bloquear("organismos", calcular, esperar=esperar, defecto=None)

    calendarios = Cache(segundos=6 * 3600)

    def calendario_de(organismo: str) -> list | None:
        """Calendario de lo que licita el organismo (6 horas en cache). Si falla, la página sale sin él; None si
        todavía se está calculando."""
        def calcular():
            try:
                with Sesion() as s:
                    return calendario_organismo(s, organismo)
            except Exception:
                log.exception("No se pudo calcular el calendario de %s", organismo)
                return []
        return calendarios.obtener_sin_bloquear(f"calendario:{organismo}", calcular)

    def indicadores_de(organismo: str):
        """Cómo compra el organismo y sus precios frente al resto del Estado (6 horas en cache)."""
        def calcular():
            try:
                with Sesion() as s:
                    ind = indicadores_organismo(s, organismo)
                return None if ind.vacio else ind
            except Exception:
                log.exception("No se pudieron calcular los indicadores de %s", organismo)
                return None
        return calendarios.obtener_sin_bloquear(f"indicadores:{organismo}", calcular)

    guias = Cache(segundos=12 * 3600)
    lista_guia = Cache(segundos=12 * 3600)  # aparte: que no quede en fila detrás de las guías de cada producto

    def productos_guia(esperar: float = 0) -> dict | None:
        """código → producto de la guía de precios (12 horas en cache). None si todavía se está calculando."""
        def calcular():
            try:
                with Sesion() as s:
                    return {p.codigo: p for p in productos_con_guia(s)}
            except Exception:
                log.exception("No se pudo armar la lista de la guía de precios")
                return {}
        return lista_guia.obtener_sin_bloquear("productos", calcular, esperar=esperar, defecto=None)

    def recalculando() -> HTTPException:
        """Respuesta mientras se arman datos que tardan tras un reinicio: los buscadores vuelven en un minuto."""
        return HTTPException(status_code=503, headers={"Retry-After": "60"})

    @router.get("/precios", response_class=HTMLResponse)
    def guia_precios(request: Request):
        lista = productos_guia(esperar=10)
        if lista is None:
            raise recalculando()
        productos = sorted(lista.values(), key=lambda p: p.nombre.lower())
        return html(request, "precios.html", {
            "productos": productos, "canonical": f"{url_publica}/precios",
            "migas": [("Guía de precios", "/precios")],
        })

    @router.get("/precios/{param}", response_class=HTMLResponse)
    def guia_de_un_producto(request: Request, param: str):
        lista = productos_guia(esperar=10)
        if lista is None:
            raise recalculando()
        producto = lista.get(param.split("-")[0]) if len(param) <= 120 else None
        if producto is None:
            raise HTTPException(status_code=404)
        if param != producto.slug:
            return RedirectResponse(f"/precios/{producto.slug}", status_code=301)

        def calcular():
            with Sesion() as s:
                return guia_producto(s, producto.codigo)
        g = guias.obtener_sin_bloquear(f"guia:{producto.codigo}", calcular, esperar=10, defecto=CALCULANDO)
        if g is CALCULANDO:  # muchas guías pedidas a la vez: que vuelva en un rato en vez de ocupar el servidor
            raise recalculando()
        if g is None:
            raise HTTPException(status_code=404)
        abiertas_producto = [f for f in abiertas() if any(str(it.get("codigo_producto")) == g.codigo for it in f.items)]
        nombre = g.nombre.lower()
        faq = [(f"¿Cuánto cuesta {nombre} en Mercado Público?",
                f"Según {g.compras} compras públicas de los últimos 24 meses, el Estado paga en mediana {formato_pesos(g.mediana)} "
                f"neto por {g.unidad or 'unidad'}. La mitad de las compras está entre {formato_pesos(g.p25)} y {formato_pesos(g.p75)}."),
               (f"¿Cómo le vendo {nombre} al Estado?",
                "Necesitas una cuenta de proveedor en mercadopublico.cl y ofertar en las licitaciones o Compras Ágiles que "
                "publican los organismos. Calza te avisa por WhatsApp cuando se publica una que calza contigo, con el precio "
                f"de referencia para competir. Los primeros {DIAS_PRUEBA} días son gratis.")]
        return html(request, "precio.html", {
            "g": g, "abiertas": abiertas_producto, "dias_prueba": DIAS_PRUEBA, "faq": faq,
            "faq_ld": [{"@type": "Question", "name": p, "acceptedAnswer": {"@type": "Answer", "text": r}} for p, r in faq],
            "canonical": f"{url_publica}/precios/{producto.slug}",
            "migas": [("Guía de precios", "/precios"), (g.nombre, f"/precios/{producto.slug}")],
        })

    @router.get("/licitaciones/organismo/{org_slug}", response_class=HTMLResponse)
    def por_organismo(request: Request, org_slug: str):
        todos = organismos(esperar=10)
        if todos is None:
            raise recalculando()
        organismo = todos.get(org_slug) if len(org_slug) <= 90 else None
        if organismo is None:
            raise HTTPException(status_code=404)
        nombre = nombre_organismo(organismo)
        propias = [f for f in abiertas() if f.organismo == organismo]
        with Sesion() as s:
            recientes = recientes_de_organismo(s, organismo, excluir={f.codigo for f in propias})
        calendario = calendario_de(organismo)
        calculando = calendario is None  # aún no se sabe si tiene calendario: no se marca como no indexable
        calendario = calendario or []
        indicadores = indicadores_de(organismo)
        region = next((r for r in REGIONES_PUBLICAS if any(r.contiene(f) for f in propias + recientes)), None)
        faq = faq_organismo(nombre, con_tarjeta, calendario, indicadores)
        return html(request, "organismo.html", {
            "nombre": nombre, "abiertas": propias, "recientes": recientes, "region": region, "calendario": calendario,
            "ind": indicadores, "guia": productos_guia(esperar=1) or {},
            "canonical": f"{url_publica}/licitaciones/organismo/{org_slug}",
            "migas": [("Licitaciones", "/licitaciones"), (nombre, f"/licitaciones/organismo/{org_slug}")],
            "indexable": bool(propias) or len(recientes) >= 3 or bool(calendario) or calculando, "dias_prueba": DIAS_PRUEBA, "faq": faq,
            "faq_ld": [{"@type": "Question", "name": p, "acceptedAnswer": {"@type": "Answer", "text": r}} for p, r in faq],
        })

    @router.get("/licitacion/{codigo}", response_class=HTMLResponse)
    def ficha(request: Request, codigo: str):
        if len(codigo) > 40:
            raise HTTPException(status_code=404)
        fichas = abiertas()
        f = indice.obtener("por_codigo", lambda: {x.codigo: x for x in fichas}).get(codigo)
        if f is None:  # cerrada o desconocida: no se guarda en el cache (los códigos los elige quien visita)
            with Sesion() as s:
                f = cargar_ficha(s, codigo)
        if f is None:
            raise HTTPException(status_code=404)
        abierta = f.abierta()
        rubro = next((r for r in RUBROS if r.contiene(f)), None)
        region = next((r for r in REGIONES_PUBLICAS if r.contiene(f)), None)
        similares = [
            x for x in fichas
            if x.codigo != f.codigo and ((rubro and rubro.contiene(x)) or (not rubro and region and region.contiene(x)))
        ]
        if region and rubro:  # primero las de la misma región
            similares.sort(key=lambda x: not region.contiene(x))
        migas = [("Licitaciones", "/licitaciones")]
        if region:
            migas.append((region.titulo, f"/licitaciones/region/{region.slug}"))
        migas.append((f.codigo, f"/licitacion/{f.codigo}"))
        return html(request, "licitacion.html", {
            "f": f, "abierta": abierta, "dias": f.dias_para_cierre(), "rubro": rubro, "region": region,
            "similares": similares[:6], "migas": migas, "canonical": f"{url_publica}/licitacion/{f.codigo}",
            "precios": precios_de(f) if abierta else [], "indexable": f.indexable, "guia": productos_guia(esperar=1) or {},
            "dias_prueba": DIAS_PRUEBA, "organismo": nombre_organismo(f.organismo),
            "organismo_url": (f"/licitaciones/organismo/{slug_organismo(f.organismo)}"
                              if f.organismo and slug_organismo(f.organismo) in (organismos(esperar=1) or {}) else ""),
        }, encabezados=CACHE_PUBLICO if f.indexable else {**CACHE_PUBLICO, **NO_INDEXAR})

    @router.get("/buscar", response_class=HTMLResponse)
    def buscar_demo(request: Request, q: str = "", region: str = ""):
        q = q.strip()[:300]
        reg = REGION_POR_SLUG.get(region)
        fichas = abiertas()
        resultados = buscar(fichas, q, reg, limite=20) if q else []
        return html(request, "buscar.html", {
            "q": q, "region_actual": reg, "regiones": REGIONES_PUBLICAS, "resultados": resultados,
            "total_abiertas": len(fichas), "dias_prueba": DIAS_PRUEBA,
        }, encabezados={**NO_INDEXAR, "Cache-Control": "private, max-age=60"})

    @router.get("/robots.txt", response_class=PlainTextResponse)
    def robots():
        return PlainTextResponse(
            "# Calza: bienvenidos los buscadores y los asistentes de IA (GPTBot, ClaudeBot, PerplexityBot, etc.).\n"
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /cuenta/\n"
            "Disallow: /pagos/\n"
            "Disallow: /webhook/\n"
            "Disallow: /buscar\n"
            "\n"
            f"Sitemap: {url_publica}/sitemap.xml\n",
            headers=CACHE_PUBLICO,
        )

    @router.get("/sitemap.xml")
    def sitemap():
        def calcular() -> str:
            fichas = abiertas()
            hoy = ahora().date().isoformat()
            urls = [(f"{url_publica}/", hoy, "1.0"), (f"{url_publica}/licitaciones", hoy, "0.9"),
                    (f"{url_publica}/registro", None, "0.6")]
            urls += [(f"{url_publica}/licitaciones/region/{r.slug}", hoy, "0.8") for r in REGIONES_PUBLICAS]
            urls += [(f"{url_publica}/licitaciones/rubro/{r.slug}", hoy, "0.8") for r in RUBROS]
            urls += [(f"{url_publica}/precios", hoy, "0.8")]
            urls += [(f"{url_publica}/precios/{p.slug}", hoy, "0.6") for p in (productos_guia(esperar=600) or {}).values()]
            urls += [(f"{url_publica}/licitaciones/organismo/{s}", hoy, "0.6")
                     for s in sorted({slug_organismo(f.organismo) for f in fichas if f.organismo} - {""})]
            urls += [(f"{url_publica}/licitacion/{f.codigo}", _fecha_iso(f.actualizada_en), "0.5") for f in fichas]
            with Sesion() as s:
                urls += [(f"{url_publica}/licitacion/{codigo}", _fecha_iso(fecha), "0.4")
                         for codigo, fecha in adjudicadas_recientes(s)]
            urls += [(f"{url_publica}/terminos", None, "0.2"), (f"{url_publica}/privacidad", None, "0.2")]
            lineas = ['<?xml version="1.0" encoding="UTF-8"?>',
                      '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
            for loc, lastmod, prioridad in urls:
                mod = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
                lineas.append(f"<url><loc>{escape(loc)}</loc>{mod}<priority>{prioridad}</priority></url>")
            lineas.append("</urlset>")
            return "\n".join(lineas)
        # En segundo plano y con su propio candado: armarlo tarda y antes hacía esperar a las fichas.
        xml = mapa.obtener_sin_bloquear("sitemap", calcular, esperar=20, defecto=None)
        if xml is None:
            raise recalculando()
        return Response(xml, media_type="application/xml", headers=CACHE_PUBLICO)

    @router.get("/llms.txt", response_class=PlainTextResponse)
    def llms():
        return PlainTextResponse(
            plantillas.get_template("llms.txt").render(
                sitio=url_publica, planes=list(PLANES.values()), anual={c: monto(c, "anual") for c in PLANES},
                precio_fundador=PRECIO_FUNDADOR_PRO, dias_prueba=DIAS_PRUEBA, regiones=REGIONES_PUBLICAS,
                rubros=RUBROS, stats=estadisticas(abiertas()),
            ),
            media_type="text/markdown; charset=utf-8", headers=CACHE_PUBLICO,
        )

    @router.get(f"/{indexnow}.txt", response_class=PlainTextResponse, include_in_schema=False)
    def clave_indexnow_txt():
        return PlainTextResponse(indexnow)

    for nombre, tipo in (("favicon.svg", "image/svg+xml"), ("og.png", "image/png"),
                         ("apple-touch-icon.png", "image/png"), ("favicon.ico", "image/x-icon")):
        def servir(nombre=nombre, tipo=tipo):
            return FileResponse(ESTATICOS / nombre, media_type=tipo, headers=CACHE_ESTATICO)
        router.add_api_route(f"/{nombre}", servir, methods=["GET"], include_in_schema=False)

    return router


def _fecha_iso(fecha: datetime | None) -> str | None:
    return fecha.date().isoformat() if fecha else None
