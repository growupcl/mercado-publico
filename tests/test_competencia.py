import zipfile
from datetime import datetime

from licita.competencia import importar_archivo, posicion, ruts_de_clientes, texto_posicion
from licita.db import Empresa, Oferta

ENCABEZADO = ["CodigoExterno", "Nombre", "Estado", "NombreOrganismo", "RegionUnidad", "NumeroOferentes", "Correlativo",
              "CodigoProductoONU", "Nombre linea Adquisicion", "UnidadMedida", "Cantidad", "RutProveedor",
              "NombreProveedor", "Estado Oferta", "Moneda de la Oferta", "MontoUnitarioOferta", "MontoLineaAdjudica",
              "FechaAdjudicacion", "FechaCierre", "Oferta seleccionada"]
MIO = "76.123.456-0"


def _fila(codigo, linea, rut, nombre, precio, seleccionada, *, estado="Adjudicada", adjudicado="0", lic="Cámaras municipales"):
    return [codigo, lic, estado, "I MUNICIPALIDAD DE CHILLAN", "Región de Ñuble", "3", str(linea), "46171610",
            f"Cámara IP {linea}", "Unidad", "10", rut, nombre, "Aceptada", "Peso Chileno", str(precio), adjudicado,
            "2026-11-10", "2026-10-20 15:00:00", "Seleccionada" if seleccionada else "No Seleccionada"]


FILAS = [
    # Ganada: mi oferta seleccionada en la línea 1.
    _fila("1-1-LE26", 1, MIO, "Seguridad Sur", 100_000, True, adjudicado="1000000"),
    _fila("1-1-LE26", 1, "77.777.777-7", "Rival SpA", 110_000, False),
    # Perdida: Rival SpA ofertó 10% más barato en las dos líneas.
    _fila("2-2-LE26", 1, MIO, "Seguridad Sur", 200_000, False, lic="Fibra óptica"),
    _fila("2-2-LE26", 1, "77.777.777-7", "Rival SpA", 180_000, True, adjudicado="1800000", lic="Fibra óptica"),
    _fila("2-2-LE26", 2, MIO, "Seguridad Sur", 50_000, False, lic="Fibra óptica"),
    _fila("2-2-LE26", 2, "77.777.777-7", "Rival SpA", 45_000, True, adjudicado="450000", lic="Fibra óptica"),
    # Otra unidad (caja contra unidad): no se compara el precio.
    _fila("3-3-LE26", 1, MIO, "Seguridad Sur", 1_000, False, lic="Insumos"),
    _fila("3-3-LE26", 1, "88.888.888-8", "Cajas Ltda", 9_000, True, lic="Insumos"),
    # Sin resultado todavía.
    _fila("4-4-LE26", 1, MIO, "Seguridad Sur", 1_000, False, estado="Cerrada", lic="Mantención CCTV"),
    # Una licitación donde no ofertó ningún cliente: no se guarda.
    _fila("9-9-LE26", 1, "99.999.999-9", "Otro", 5_000, True),
]


def _zip(tmp_path, filas):
    ruta = tmp_path / "lic-2026-11.zip"
    texto = "\n".join(";".join(f'"{c}"' for c in fila) for fila in [ENCABEZADO] + filas)
    with zipfile.ZipFile(ruta, "w") as z:
        z.writestr("lic_2026-11.csv", texto.encode("latin-1"))
    return ruta


def test_importa_solo_las_licitaciones_de_clientes_y_reemplaza_al_recargar(Sesion, tmp_path):
    s = Sesion()
    s.add(Empresa(nombre="Seguridad Sur", descripcion="", rut="761234560"))
    s.commit()
    ruta = _zip(tmp_path, FILAS)
    r = importar_archivo(s, ruta, ruts_de_clientes(s))
    assert (r.ofertas, r.licitaciones, r.guardadas) == (10, 4, 9)
    assert {o.codigo_licitacion for o in s.query(Oferta)} == {"1-1-LE26", "2-2-LE26", "3-3-LE26", "4-4-LE26"}
    o = s.query(Oferta).filter_by(codigo_licitacion="2-2-LE26", proveedor_rut="777777777", linea=1).one()
    assert o.seleccionada and o.precio_unitario == 180_000 and o.monto_adjudicado == 1_800_000
    assert o.organismo == "I MUNICIPALIDAD DE CHILLAN" and o.region == "Región de Ñuble"  # Latin-1
    # Al recargar no se duplica (la licitación se reemplaza completa).
    importar_archivo(s, ruta, ruts_de_clientes(s))
    assert s.query(Oferta).count() == 9


def test_posicion_competitiva(Sesion, tmp_path):
    s = Sesion()
    e = Empresa(nombre="Seguridad Sur", descripcion="", rut="761234560", plan="pro")
    s.add(e)
    s.commit()
    importar_archivo(s, _zip(tmp_path, FILAS), ruts_de_clientes(s))
    pos = posicion(s, e, momento=datetime(2026, 12, 18))
    estados = {d.codigo: d.estado for d in pos.disputas}
    assert estados == {"1-1-LE26": "ganada", "2-2-LE26": "perdida", "3-3-LE26": "perdida", "4-4-LE26": "pendiente"}
    rival = pos.rivales[0]
    assert rival.nombre == "Rival SpA" and rival.lineas == 2 and round(rival.diferencia, 2) == -0.10
    assert pos.rivales[1].diferencia is None  # 9 veces el precio: otra unidad, no se compara
    texto = texto_posicion(e, pos)
    assert "Ofertaste en 3 licitaciones ya adjudicadas y ganaste 1 (33%), por $1.000.000." in texto
    assert "Además: 1 esperando resultado." in texto
    assert "*Rival SpA*: te ganó 2 ítems en 1 licitación, ofertando en promedio 10% más barato que tú." in texto
    assert "❌ Fibra óptica (I Municipalidad de Chillan): ganó Rival SpA" in texto
    # Lo de hace más de un año no cuenta.
    assert posicion(s, e, momento=datetime(2028, 1, 1)).disputas == []


def test_sin_rut_pide_el_rut():
    assert "RUT 76.123.456-7" in texto_posicion(Empresa(nombre="x", descripcion=""), None)


def test_comandos_por_whatsapp(Sesion):
    from datetime import timedelta

    from licita.conversacion import procesar_webhook
    from licita.db import Suscripcion

    tel, utc = "56989299524", datetime(2026, 12, 18, 15, 0)

    class WA:
        def __init__(self):
            self.textos = []

        def enviar_texto(self, telefono, texto):
            self.textos.append(texto)

    def escribir(texto, n):
        procesar_webhook(s, wa, {"entry": [{"changes": [{"value": {"messages": [
            {"from": tel, "id": f"w{n}", "type": "text", "text": {"body": texto}}]}}]}]}, momento=utc)
        return wa.textos[-1]

    s, wa = Sesion(), WA()
    e = Empresa(nombre="Seguridad Sur", descripcion="Cámaras", whatsapp=tel, plan="pyme")
    otra = Empresa(nombre="Otra", descripcion="", rut="777777777")
    s.add_all([e, otra])
    s.flush()
    s.add(Suscripcion(empresa_id=e.id, plan="pyme", estado="activa", vigente_hasta=utc + timedelta(days=30)))
    s.commit()
    assert "parte del plan Pro" in escribir("competencia", 1) and "parte del plan Pro" in escribir("clientes", 2)
    e.plan = "pro"
    s.commit()
    assert "necesito el *RUT de tu empresa*" in escribir("competencia", 3)
    assert "no es válido" in escribir("rut 76.123.456-1", 4)
    assert "ya está en otra cuenta" in escribir("RUT 77.777.777-7", 5)
    assert "guardé el RUT 76.123.456-0" in escribir("RUT 76.123.456-0", 6) and e.rut == "761234560"
    assert "ya tiene el RUT 76.123.456-0" in escribir("rut 11.111.111-1", 7)
    assert "No encontré ofertas de tu RUT" in escribir("Competencia", 8)
    assert "No encontré órdenes de compra a tu RUT" in escribir("mis clientes", 9)


def test_con_un_solo_item_no_dice_en_promedio():
    from licita.competencia import Rival, _linea_rival

    uno = Rival(nombre="VialActivo", lineas=1, licitaciones={"1"}, diferencias=[0.02])
    assert _linea_rival(uno) == ("*VialActivo*: te ganó 1 ítem en 1 licitación, ofertando 2% más caro: ganó por otros "
                                 "criterios (plazo, experiencia, técnica…).")
    dos = Rival(nombre="Rival", lineas=2, licitaciones={"1"}, diferencias=[-0.1, -0.1])
    assert "ofertando en promedio 10% más barato que tú." in _linea_rival(dos)
