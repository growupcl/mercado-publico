from datetime import datetime, timedelta

from licita.clientes import clientes, ejecutar_clientes, texto_clientes, variantes_rut
from licita.db import AvisoRadar, Empresa, Precio

AHORA = datetime(2026, 12, 18, 12, 0)


def _oc(s, codigo, organismo, fecha, monto, *, rut="76.123.456-0", producto="Guantes de nitrilo"):
    s.add(Precio(fuente="orden_de_compra", referencia=codigo, posicion=0, codigo_producto="46181504", producto=producto,
                 precio_unitario=monto, cantidad=1, proveedor_rut=rut, organismo=organismo, fecha=fecha))


def _empresa(s, **kw):
    e = Empresa(nombre="Aseo Sur", descripcion="", rut="761234560", plan="pro", whatsapp="56911111111", **kw)
    s.add(e)
    s.commit()
    return e


def test_variantes_del_rut():
    assert set(variantes_rut("76.123.456-0")) == {"76.123.456-0", "76123456-0", "761234560"}
    assert "7612345-k" in variantes_rut("7612345K")


def test_clientes_con_ritmo_y_a_contactar(Sesion):
    s = Sesion()
    e = _empresa(s)
    # Hospital: compra cada ~3 meses; la última hace 85 días → debería volver a comprar pronto.
    ultima = AHORA - timedelta(days=85)
    for i in range(4):
        _oc(s, f"H-{i}", "HOSPITAL DE CHILLAN", ultima - timedelta(days=90 * i), 1_000_000)
    _oc(s, "H-0b", "HOSPITAL DE CHILLAN", ultima + timedelta(days=2), 500_000)  # mismo pedido (menos de una semana)
    # Municipalidad: una sola compra (sin ritmo). Otra empresa: no cuenta.
    _oc(s, "M-1", "I MUNICIPALIDAD DE SAN CARLOS", AHORA - timedelta(days=30), 3_000_000, producto="Detergente")
    _oc(s, "X-1", "HOSPITAL DE CHILLAN", AHORA - timedelta(days=10), 9_000_000, rut="77.777.777-7")
    s.commit()
    lista = clientes(s, e, AHORA)
    assert [c.organismo for c in lista] == ["HOSPITAL DE CHILLAN", "I MUNICIPALIDAD DE SAN CARLOS"]
    hospital = lista[0]
    assert len(hospital.pedidos) == 4 and hospital.pedidos[-1][1] == 1_500_000 and hospital.ciclo == 90
    assert hospital.a_contactar(AHORA.date()) and not lista[1].a_contactar(AHORA.date())
    texto = texto_clientes(e, lista, AHORA)
    assert "le vendiste $7.500.000 a 2 organismos en 5 pedidos" in texto
    assert "📞 *Para contactar ahora*" in texto and "te compra cada ~3 meses" in texto
    assert "Debería volver a comprarte esta semana." in texto


def test_sin_rut_o_sin_ventas(Sesion):
    s = Sesion()
    e = _empresa(s)
    assert "No encontré órdenes de compra a tu RUT" in texto_clientes(e, clientes(s, e, AHORA), AHORA)
    e.rut = ""
    assert clientes(s, e, AHORA) == [] and "RUT 76.123.456-7" in texto_clientes(e, [], AHORA)


def test_tarea_semanal_avisa_una_vez_por_recompra(Sesion):
    class WA:
        def __init__(self):
            self.textos = []

        def enviar_texto(self, telefono, texto):
            self.textos.append(texto)
            return "wamid"

    class Correo:
        def __init__(self):
            self.enviados = []

        def enviar(self, para, asunto, texto, html=None):
            self.enviados.append(asunto)

    s = Sesion()
    _empresa(s, email="hola@aseosur.cl")
    for i in range(3):
        _oc(s, f"H-{i}", "HOSPITAL DE CHILLAN", AHORA - timedelta(days=85 + 90 * i), 1_000_000)
    s.commit()
    wa, correo = WA(), Correo()
    # Sin conversación abierta va por correo (no hay plantilla de WhatsApp para este aviso).
    r = ejecutar_clientes(s, wa=wa, correo=correo, momento=AHORA)
    assert (r.empresas, r.clientes) == (1, 1) and wa.textos == [] and len(correo.enviados) == 1
    assert s.query(AvisoRadar).one().clave.startswith("cliente|hospital de chillan|")
    assert ejecutar_clientes(s, wa=wa, correo=correo, momento=AHORA).clientes == 0  # no se repite
