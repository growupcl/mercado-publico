from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine
from sqlalchemy import true as sa_true
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


ZONA_CHILE = ZoneInfo("America/Santiago")


def ahora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hora_chile(momento: datetime | None = None) -> datetime:
    """Hora de Chile (sin zona) que corresponde a un instante UTC; por defecto, ahora.

    Mercado Público informa las fechas en hora de Chile, así que los cierres se comparan contra esta hora.
    """
    momento = momento or ahora()
    return momento.replace(tzinfo=timezone.utc).astimezone(ZONA_CHILE).replace(tzinfo=None)


def hoy_en_chile() -> date:
    """Fecha actual en Chile, sin depender de la zona horaria del servidor."""
    return datetime.now(ZONA_CHILE).date()


class Base(DeclarativeBase):
    pass


class Licitacion(Base):
    __tablename__ = "licitaciones"

    codigo: Mapped[str] = mapped_column(String(40), primary_key=True)
    nombre: Mapped[str] = mapped_column(Text, default="")
    descripcion: Mapped[str] = mapped_column(Text, default="")
    estado_codigo: Mapped[int | None] = mapped_column(Integer, index=True)
    estado: Mapped[str] = mapped_column(String(40), default="")
    tipo: Mapped[str] = mapped_column(String(10), default="")
    organismo: Mapped[str] = mapped_column(Text, default="")
    unidad: Mapped[str] = mapped_column(Text, default="")
    region: Mapped[str] = mapped_column(String(120), default="")
    comuna: Mapped[str] = mapped_column(String(120), default="")
    monto_estimado: Mapped[float | None] = mapped_column(Float)
    moneda: Mapped[str] = mapped_column(String(10), default="")
    fecha_publicacion: Mapped[datetime | None] = mapped_column(DateTime)
    fecha_cierre: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    fecha_adjudicacion: Mapped[datetime | None] = mapped_column(DateTime)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Clasificación con IA: se hace una sola vez por licitación y se comparte entre usuarios.
    clasificacion: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    clasificada_en: Mapped[datetime | None] = mapped_column(DateTime)
    actualizada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora, onupdate=ahora)


class OrdenCompra(Base):
    __tablename__ = "ordenes_compra"

    codigo: Mapped[str] = mapped_column(String(40), primary_key=True)
    nombre: Mapped[str] = mapped_column(Text, default="")
    estado: Mapped[str] = mapped_column(String(60), default="")
    codigo_licitacion: Mapped[str | None] = mapped_column(String(40), index=True)
    organismo: Mapped[str] = mapped_column(Text, default="")
    region: Mapped[str] = mapped_column(String(120), default="")
    proveedor_rut: Mapped[str] = mapped_column(String(20), default="", index=True)
    proveedor_nombre: Mapped[str] = mapped_column(Text, default="")
    total: Mapped[float | None] = mapped_column(Float)
    total_neto: Mapped[float | None] = mapped_column(Float)
    moneda: Mapped[str] = mapped_column(String(10), default="")
    fecha_envio: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    actualizada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora, onupdate=ahora)


class Empresa(Base):
    """Cliente de Calza: una pyme proveedora y su perfil de búsqueda."""

    __tablename__ = "empresas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(200))
    descripcion: Mapped[str] = mapped_column(Text)
    regiones: Mapped[list[str]] = mapped_column(JSON, default=list)
    monto_min: Mapped[float | None] = mapped_column(Float)
    monto_max: Mapped[float | None] = mapped_column(Float)
    palabras_clave: Mapped[list[str]] = mapped_column(JSON, default=list)
    whatsapp: Mapped[str] = mapped_column(String(20), default="", index=True)
    whatsapp_activo: Mapped[bool] = mapped_column(Boolean, default=True)
    # Plan vigente: "gratis", "pyme", "pro" o "consultora". Define qué funciones tiene.
    plan: Mapped[str] = mapped_column(String(20), default="pyme")
    # Datos para facturar y para el acceso a la cuenta (registro web).
    rut: Mapped[str] = mapped_column(String(12), default="", index=True)
    razon_social: Mapped[str] = mapped_column(String(200), default="")
    giro: Mapped[str] = mapped_column(String(200), default="")
    direccion: Mapped[str] = mapped_column(String(200), default="", server_default="")
    comuna: Mapped[str] = mapped_column(String(100), default="", server_default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    token_cuenta_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    # Copia diaria del resumen por correo (se desactiva con el enlace de baja de cada correo o desde la cuenta).
    resumen_por_correo: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa_true())
    # Token del enlace de baja del correo: no da acceso a la cuenta, solo permite desactivar el resumen por correo.
    token_correo: Mapped[str] = mapped_column(String(64), default="", server_default="", index=True)
    consentimiento_whatsapp_en: Mapped[datetime | None] = mapped_column(DateTime)
    # Último mensaje recibido del usuario: abre la ventana de 24 h en que responder es gratis.
    ultimo_mensaje_entrante: Mapped[datetime | None] = mapped_column(DateTime)
    # Contexto de la conversación: última licitación vista y último análisis de bases enviado.
    licitacion_activa: Mapped[str | None] = mapped_column(String(40))
    analisis_activo_id: Mapped[int | None] = mapped_column(Integer)
    contexto_actualizado_en: Mapped[datetime | None] = mapped_column(DateTime)
    # Por dónde llegó al registrarse: "sitio|primera página" (p. ej. "google.com|/licitacion/5180-41-LE26").
    origen: Mapped[str] = mapped_column(String(200), default="", server_default="")
    # Último "estos días no hubo licitaciones para ti": se envía como mucho una vez por semana.
    aviso_sin_novedades_en: Mapped[datetime | None] = mapped_column(DateTime)
    # Descripción del negocio que el cliente escribió por WhatsApp, a la espera de que confirme usarla ("" = ninguna).
    perfil_propuesto: Mapped[str] = mapped_column(Text, default="", server_default="")
    creada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class Calce(Base):
    """Resultado de evaluar una licitación para una empresa."""

    __tablename__ = "calces"
    __table_args__ = (UniqueConstraint("empresa_id", "licitacion_codigo"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id"), index=True)
    licitacion_codigo: Mapped[str] = mapped_column(ForeignKey("licitaciones.codigo"))
    puntaje: Mapped[int] = mapped_column(Integer)
    razon: Mapped[str] = mapped_column(Text, default="")
    puntaje_prefiltro: Mapped[float] = mapped_column(Float, default=0)
    notificado: Mapped[bool] = mapped_column(Boolean, default=False)
    notificado_en: Mapped[datetime | None] = mapped_column(DateTime)
    # Número con que apareció en el último resumen ("responde 1, 2, 3...").
    posicion_resumen: Mapped[int | None] = mapped_column(Integer)
    # Lo que dijo la empresa al ver el detalle: 1 = le sirve, -1 = no le sirve (None = no respondió), y por qué no.
    valoracion: Mapped[int | None] = mapped_column(Integer)
    motivo_valoracion: Mapped[str] = mapped_column(String(20), default="", server_default="")
    valorado_en: Mapped[datetime | None] = mapped_column(DateTime)
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class MensajeWhatsApp(Base):
    """Registro de mensajes enviados y recibidos (auditoría y control de costos)."""

    __tablename__ = "mensajes_whatsapp"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int | None] = mapped_column(ForeignKey("empresas.id"), index=True)
    telefono: Mapped[str] = mapped_column(String(20))
    direccion: Mapped[str] = mapped_column(String(10))  # "entrante" o "saliente"
    tipo: Mapped[str] = mapped_column(String(20))  # "texto", "plantilla", "boton"
    contenido: Mapped[str] = mapped_column(Text, default="")
    wamid: Mapped[str] = mapped_column(String(120), default="")
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class Documento(Base):
    """PDF de bases. Se identifica por su hash: el mismo archivo se analiza una sola vez."""

    __tablename__ = "documentos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    nombre_archivo: Mapped[str] = mapped_column(String(255), default="")
    ruta: Mapped[str] = mapped_column(Text)
    tamano: Mapped[int] = mapped_column(Integer)
    licitacion_codigo: Mapped[str | None] = mapped_column(String(40), index=True)
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class AnalisisBases(Base):
    """Resultado del análisis con IA de un documento de bases, compartido entre usuarios."""

    __tablename__ = "analisis_bases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    documento_id: Mapped[int] = mapped_column(ForeignKey("documentos.id"), unique=True)
    licitacion_codigo: Mapped[str | None] = mapped_column(String(40), index=True)
    modelo: Mapped[str] = mapped_column(String(60))
    resultado: Mapped[dict[str, Any]] = mapped_column(JSON)
    tokens_entrada: Mapped[int] = mapped_column(Integer, default=0)
    tokens_salida: Mapped[int] = mapped_column(Integer, default=0)
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class SolicitudAnalisis(Base):
    """Cada análisis entregado a una empresa (para el límite mensual de su plan)."""

    __tablename__ = "solicitudes_analisis"
    __table_args__ = (UniqueConstraint("empresa_id", "analisis_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id"), index=True)
    analisis_id: Mapped[int] = mapped_column(ForeignKey("analisis_bases.id"))
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class Precio(Base):
    """Un precio unitario pagado por el Estado: de una orden de compra o de una adjudicación.

    Se llena al sincronizar y es la base de la inteligencia de precios.
    """

    __tablename__ = "precios"
    __table_args__ = (UniqueConstraint("fuente", "referencia", "posicion"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fuente: Mapped[str] = mapped_column(String(20))  # "orden_de_compra" o "adjudicacion"
    referencia: Mapped[str] = mapped_column(String(40))  # código de la OC o de la licitación
    posicion: Mapped[int] = mapped_column(Integer)
    codigo_producto: Mapped[str] = mapped_column(String(20), index=True, default="")
    producto: Mapped[str] = mapped_column(Text, default="")
    unidad: Mapped[str] = mapped_column(String(60), default="")
    precio_unitario: Mapped[float] = mapped_column(Float)
    cantidad: Mapped[float | None] = mapped_column(Float)
    proveedor_rut: Mapped[str] = mapped_column(String(20), default="", index=True)  # "Tus clientes" busca por RUT
    proveedor_nombre: Mapped[str] = mapped_column(Text, default="")
    organismo: Mapped[str] = mapped_column(Text, default="", index=True)
    region: Mapped[str] = mapped_column(String(120), default="")
    fecha: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    # Cómo se compró: "licitacion", "compra_agil", "convenio_marco", "trato_directo" u "otro" ("" = no se sabe).
    origen: Mapped[str] = mapped_column(String(20), default="", server_default="")
    # Licitación de la que salió la compra (para no contar como compras distintas las órdenes de un mismo contrato).
    codigo_licitacion: Mapped[str] = mapped_column(String(40), default="", server_default="", index=True)


class Oferta(Base):
    """Una oferta de un proveedor por una línea de una licitación, ganadora o no (datos abiertos de ChileCompra).

    Solo se guardan las licitaciones en que ofertó algún cliente: con ellas se arma su posición competitiva (cuántas
    disputó y ganó, y quién le gana y a qué precio).
    """

    __tablename__ = "ofertas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    codigo_licitacion: Mapped[str] = mapped_column(String(40), index=True)
    nombre_licitacion: Mapped[str] = mapped_column(Text, default="")
    estado_licitacion: Mapped[str] = mapped_column(String(60), default="")  # "Adjudicada", "Desierta…", "Cerrada"…
    organismo: Mapped[str] = mapped_column(Text, default="")
    region: Mapped[str] = mapped_column(String(120), default="")
    oferentes: Mapped[int | None] = mapped_column(Integer)
    linea: Mapped[int] = mapped_column(Integer, default=0)  # correlativo de la línea en la licitación
    codigo_producto: Mapped[str] = mapped_column(String(20), default="")
    producto: Mapped[str] = mapped_column(Text, default="")
    unidad: Mapped[str] = mapped_column(String(60), default="")
    cantidad: Mapped[float | None] = mapped_column(Float)
    proveedor_rut: Mapped[str] = mapped_column(String(20), default="", index=True)  # limpio: "761234567"
    proveedor_nombre: Mapped[str] = mapped_column(Text, default="")
    precio_unitario: Mapped[float | None] = mapped_column(Float)  # en pesos; None si ofertó en otra moneda
    aceptada: Mapped[bool] = mapped_column(Boolean, default=True)  # False: la oferta fue rechazada (inadmisible)
    seleccionada: Mapped[bool] = mapped_column(Boolean, default=False)
    monto_adjudicado: Mapped[float | None] = mapped_column(Float)
    fecha: Mapped[datetime | None] = mapped_column(DateTime, index=True)  # adjudicación (o cierre, si no se adjudicó)


class GuiaGuardada(Base):
    """Una página de la guía pública de precios, ya calculada.

    La llena la tarea diaria `licita guia-precios`: calcularla recorre millones de precios y tarda unos 20 minutos,
    así que el sitio solo la lee. Solo se guardan los productos cuya guía se puede mostrar (sin precios dispares).
    """

    __tablename__ = "guias_precio"

    codigo: Mapped[str] = mapped_column(String(20), primary_key=True)
    nombre: Mapped[str] = mapped_column(Text)  # el de la lista (define la URL de la página)
    compras: Mapped[int] = mapped_column(Integer)
    datos: Mapped[dict[str, Any]] = mapped_column(JSON)  # la guía (GuiaPrecio) como diccionario
    calculada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class Suscripcion(Base):
    """Estado comercial de una empresa: prueba, activa o vencida, y hasta cuándo."""

    __tablename__ = "suscripciones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id"), unique=True)
    plan: Mapped[str] = mapped_column(String(20))  # plan elegido (se aplica al pagar)
    periodicidad: Mapped[str] = mapped_column(String(10), default="mensual")
    estado: Mapped[str] = mapped_column(String(10), default="prueba")  # prueba, activa, vencida
    vigente_hasta: Mapped[datetime] = mapped_column(DateTime)
    # Precio fundador del plan Pro: se congela de por vida al primer pago.
    precio_fundador: Mapped[bool] = mapped_column(Boolean, default=False)
    # Suscripción de Mercado Pago que cobra automáticamente (None = sin renovación automática).
    mandato_activo_id: Mapped[int | None] = mapped_column(Integer)
    # Avisos de cuenta: "tu prueba termina pronto" (una vez por prueba) y "tu prueba o plan terminó" (se limpia
    # cuando vuelve a pagar, para avisar si vence de nuevo). None = no enviado.
    aviso_fin_prueba_en: Mapped[datetime | None] = mapped_column(DateTime)
    aviso_vencida_en: Mapped[datetime | None] = mapped_column(DateTime)
    # Registró una tarjeta cuya cuenta de Mercado Pago ya tuvo la prueba en otra empresa: no recibe otra.
    prueba_repetida: Mapped[bool] = mapped_column(Boolean, default=False)
    # Con estado "pendiente", qué falta para empezar la prueba: "whatsapp" (que escriba desde su número) o "tarjeta".
    pendiente_de: Mapped[str] = mapped_column(String(10), default="", server_default="")
    creada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class MandatoPago(Base):
    """Una suscripción creada en Mercado Pago (autorización de cobro recurrente)."""

    __tablename__ = "mandatos_pago"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id"), index=True)
    mp_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    referencia: Mapped[str] = mapped_column(String(40), unique=True)
    plan: Mapped[str] = mapped_column(String(20))
    periodicidad: Mapped[str] = mapped_column(String(10))
    monto: Mapped[int] = mapped_column(Integer)  # CLP con IVA, por período
    precio_fundador: Mapped[bool] = mapped_column(Boolean, default=False)
    estado: Mapped[str] = mapped_column(String(12), default="pending")  # pending, authorized, paused, cancelled
    # Cuenta de Mercado Pago que autorizó el cobro (para no dar la prueba gratis dos veces a la misma).
    payer_id: Mapped[str] = mapped_column(String(32), default="", index=True)
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class Invitacion(Base):
    """Invitación al piloto enviada a mano desde el panel (/admin/invitar), para hacerle seguimiento."""

    __tablename__ = "invitaciones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(80), default="")
    empresa: Mapped[str] = mapped_column(String(120), default="")
    telefono: Mapped[str] = mapped_column(String(20), default="", index=True)  # normalizado: 569XXXXXXXX
    vende: Mapped[str] = mapped_column(String(300), default="")
    region: Mapped[str] = mapped_column(String(40), default="")  # slug de la región; vacío = todo Chile
    texto: Mapped[str] = mapped_column(Text, default="")
    enviada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)
    seguimiento_en: Mapped[datetime | None] = mapped_column(DateTime)


class Postulacion(Base):
    """Licitación que la empresa marcó "Voy a postular": Calza le avisa los plazos y, al final, quién ganó."""

    __tablename__ = "postulaciones"
    __table_args__ = (UniqueConstraint("empresa_id", "licitacion_codigo"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id"), index=True)
    licitacion_codigo: Mapped[str] = mapped_column(String(40))
    activa: Mapped[bool] = mapped_column(Boolean, default=True)  # False: la quitó de su agenda o ya terminó
    avisos: Mapped[list[str]] = mapped_column(JSON, default=list)  # hitos ya avisados ("preguntas", "cierre_hoy"…)
    creada_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)
    revisada_en: Mapped[datetime | None] = mapped_column(DateTime)  # última consulta del resultado a la API


class AvisoRadar(Base):
    """Previsión del radar "Se viene" ya avisada a una empresa (para no repetirla cada semana)."""

    __tablename__ = "avisos_radar"
    __table_args__ = (UniqueConstraint("empresa_id", "clave"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id"), index=True)
    clave: Mapped[str] = mapped_column(String(200))  # organismo|código de producto|año-mes previsto
    enviado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


class Pago(Base):
    __tablename__ = "pagos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id"), index=True)
    plan: Mapped[str] = mapped_column(String(20))
    periodicidad: Mapped[str] = mapped_column(String(10))
    monto: Mapped[int] = mapped_column(Integer)  # CLP con IVA
    mandato_id: Mapped[int] = mapped_column(ForeignKey("mandatos_pago.id"), index=True)
    mp_cobro_id: Mapped[str] = mapped_column(String(64), unique=True)  # authorized payment de Mercado Pago
    estado: Mapped[str] = mapped_column(String(12), default="pagado")  # pagado, rechazado
    pagado_en: Mapped[datetime | None] = mapped_column(DateTime)
    # Cuándo se resolvió el aviso de este cobro rechazado por WhatsApp y por correo (None = pendiente).
    # Queda con fecha también cuando no correspondía avisar por ese canal, para no volver a evaluarlo.
    aviso_enviado_en: Mapped[datetime | None] = mapped_column(DateTime)
    aviso_correo_en: Mapped[datetime | None] = mapped_column(DateTime)
    factura_emitida: Mapped[bool] = mapped_column(Boolean, default=False)
    factura_folio: Mapped[str] = mapped_column(String(20), default="", server_default="")
    factura_emitida_en: Mapped[datetime | None] = mapped_column(DateTime)
    creado_en: Mapped[datetime] = mapped_column(DateTime, default=ahora)


def crear_sesiones(database_url: str) -> sessionmaker:
    if database_url in ("sqlite://", "sqlite:///:memory:"):
        # Base en memoria (pruebas): una sola conexión compartida entre hilos.
        engine = create_engine(database_url, poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
    else:
        from .migrar import migrar

        migrar(database_url)  # aplica las migraciones pendientes antes de usar la base
        # Los cálculos lentos del sitio van en hilos aparte con su propio límite; si aun así se agotan las conexiones,
        # la visita falla a los 10 s en vez de quedar 30 s esperando.
        engine = create_engine(database_url, pool_size=10, max_overflow=10, pool_timeout=10)
    return sessionmaker(engine, expire_on_commit=False)
