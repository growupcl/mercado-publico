from datetime import timedelta

from sqlalchemy import select

from licita.db import Calce, Empresa, Licitacion, Postulacion, hora_chile
from licita.panel import leer_palabras
from licita.suscripciones import empresa_por_token
from test_web import _registrar, web  # noqa: F401  (fixture)


def _licitacion(codigo, nombre, dias, **extra):
    return Licitacion(codigo=codigo, nombre=nombre, organismo="I MUNICIPALIDAD DE CONCEPCION", region="Biobío",
                      estado_codigo=5, fecha_cierre=hora_chile() + timedelta(days=dias), items=[], raw={}, **extra)


def _con_calces(Sesion, token):
    """Aseo Sur con calces de varios tipos. Devuelve su id."""
    with Sesion() as s:
        e = empresa_por_token(s, token)
        s.add_all([
            _licitacion("A-1-LE26", "Guantes de nitrilo para CESFAM", 10, monto_estimado=5_000_000),
            _licitacion("B-2-LE26", "Bolsas de basura", 2),
            _licitacion("C-3-LE26", "Pintura de fachada", 5),
            _licitacion("D-4-LE26", "Detergente industrial", -1),
            _licitacion("E-5-LE26", "Cloro gel", 4),
        ])
        s.add_all([
            Calce(empresa_id=e.id, licitacion_codigo="A-1-LE26", puntaje=90, razon="Pide guantes de nitrilo.", notificado=True),
            Calce(empresa_id=e.id, licitacion_codigo="B-2-LE26", puntaje=70, razon="Pide bolsas de basura."),
            Calce(empresa_id=e.id, licitacion_codigo="C-3-LE26", puntaje=30, razon="No es lo suyo."),  # bajo el mínimo
            Calce(empresa_id=e.id, licitacion_codigo="D-4-LE26", puntaje=95, razon="Ya cerró."),
            Calce(empresa_id=e.id, licitacion_codigo="E-5-LE26", puntaje=80, razon="Cloro.", valoracion=-1,
                  motivo_valoracion="rubro"),
        ])
        s.commit()
        return e.id


def test_oportunidades_muestra_las_abiertas_que_calzan(web):  # noqa: F811
    cliente, Sesion, _ = web
    _, token = _registrar(cliente)
    _con_calces(Sesion, token)
    r = cliente.get(f"/cuenta/{token}/oportunidades")
    assert r.status_code == 200
    html = r.text
    assert "Guantes de nitrilo para CESFAM" in html and "Bolsas de basura" in html
    assert "Pintura de fachada" not in html  # bajo 60%
    assert "Detergente industrial" not in html  # ya cerró
    assert "Cloro gel" not in html  # la descartó
    assert html.index("Guantes de nitrilo") < html.index("Bolsas de basura")  # mejor calce primero
    assert "Calce 90%" in html and "Pide guantes de nitrilo." in html and "$5.000.000" in html
    assert 'aria-current="page">Oportunidades' in html
    # Por cierre: primero la que cierra antes.
    html = cliente.get(f"/cuenta/{token}/oportunidades?orden=cierre").text
    assert html.index("Bolsas de basura") < html.index("Guantes de nitrilo")
    # Las descartadas, aparte.
    html = cliente.get(f"/cuenta/{token}/oportunidades?vista=descartadas").text
    assert "Cloro gel" in html and "Guantes de nitrilo" not in html and "Volver a mostrarla" in html
    assert cliente.get("/cuenta/token-que-no-existe-0000000/oportunidades").status_code == 404


def test_valorar_desde_la_web(web):  # noqa: F811
    cliente, Sesion, _ = web
    _, token = _registrar(cliente)
    _con_calces(Sesion, token)

    def calce(codigo):
        with Sesion() as s:
            c = s.scalar(select(Calce).where(Calce.licitacion_codigo == codigo))
            return c.valoracion, c.motivo_valoracion

    r = cliente.post(f"/cuenta/{token}/oportunidades/B-2-LE26/valorar",
                     data={"valor": "-", "motivo": "tamano", "orden": "cierre"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/cuenta/{token}/oportunidades?vista=abiertas&orden=cierre&aviso=valorada"
    assert calce("B-2-LE26") == (-1, "tamano")
    assert "Bolsas de basura" not in cliente.get(r.headers["location"]).text
    # Volver a mostrarla.
    cliente.post(f"/cuenta/{token}/oportunidades/B-2-LE26/valorar", data={"valor": "", "vista": "descartadas"})
    assert calce("B-2-LE26") == (None, "")
    r = cliente.post(f"/cuenta/{token}/oportunidades/A-1-LE26/valorar", data={"valor": "+"})
    assert calce("A-1-LE26") == (1, "") and "Gracias, con esto afinamos" in r.text and "👍 Te sirve" in r.text
    # Una licitación que no es suya no se toca.
    r = cliente.post(f"/cuenta/{token}/oportunidades/NO-EXISTE/valorar", data={"valor": "-"}, follow_redirects=False)
    assert r.headers["location"].endswith("aviso=no_existe")


def test_postular_y_quitar_de_la_agenda(web):  # noqa: F811
    cliente, Sesion, _ = web
    _, token = _registrar(cliente)
    _con_calces(Sesion, token)
    r = cliente.post(f"/cuenta/{token}/oportunidades/A-1-LE26/postular", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/cuenta/{token}/agenda?aviso=anotada"
    with Sesion() as s:
        post = s.scalar(select(Postulacion))
        assert post.licitacion_codigo == "A-1-LE26" and post.activa
        assert s.scalar(select(Calce.valoracion).where(Calce.licitacion_codigo == "A-1-LE26")) == 1
    html = cliente.get(r.headers["location"]).text
    assert "quedó en tu agenda" in html and "Guantes de nitrilo para CESFAM" in html and "Quitar de la agenda" in html
    assert "📌 En tu agenda" in cliente.get(f"/cuenta/{token}/oportunidades").text

    # Una que ya cerró no se puede anotar.
    r = cliente.post(f"/cuenta/{token}/oportunidades/D-4-LE26/postular", follow_redirects=False)
    assert r.headers["location"].endswith("aviso=cerrada")

    r = cliente.post(f"/cuenta/{token}/agenda/A-1-LE26/quitar")
    assert "la sacamos de tu agenda" in r.text and "Tu agenda está vacía" in r.text
    with Sesion() as s:
        assert not s.scalar(select(Postulacion)).activa


def test_agenda_muestra_garantias_y_plazos(web):  # noqa: F811
    from test_agenda import _analisis

    cliente, Sesion, _ = web
    _, token = _registrar(cliente)
    eid = _con_calces(Sesion, token)
    with Sesion() as s:
        s.add(Postulacion(empresa_id=eid, licitacion_codigo="A-1-LE26", avisos=[]))
        _analisis(s, "A-1-LE26", [{"tipo": "Seriedad de la oferta", "monto": "$500.000", "vigencia": "60 días"}])
    html = cliente.get(f"/cuenta/{token}/agenda").text
    assert "Piden garantía" in html and "Seriedad de la oferta: $500.000 · 60 días" in html
    assert "Cierre" in html


def test_editar_palabras_clave(web):  # noqa: F811
    cliente, Sesion, _ = web
    _, token = _registrar(cliente)
    eid = _con_calces(Sesion, token)
    r = cliente.post(f"/cuenta/{token}/palabras", data={"palabras": "Guantes de nitrilo\nbolsas de basura, guantes de NITRILO"},
                     follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/cuenta/{token}?palabras=guardadas#palabras"
    with Sesion() as s:
        e = s.get(Empresa, eid)
        assert e.palabras_clave == ["Guantes de nitrilo", "bolsas de basura"]
        # Lo no enviado se vuelve a evaluar con las palabras nuevas; lo enviado se conserva.
        assert {c.licitacion_codigo for c in s.scalars(select(Calce))} == {"A-1-LE26"}
    html = cliente.get(r.headers["location"]).text
    assert "guardamos tus palabras clave" in html and "1 licitaciones abiertas" in html and "<li>Bolsas de basura</li>" in html
    assert ">Guantes de nitrilo\nbolsas de basura</textarea>" in html

    r = cliente.post(f"/cuenta/{token}/palabras", data={"palabras": " , \n"})
    assert r.status_code == 422 and "al menos una palabra clave" in r.text
    r = cliente.post(f"/cuenta/{token}/palabras", data={"palabras": "guantes\nab"})
    assert r.status_code == 422 and "Revisa «ab»" in r.text and ">guantes\nab</textarea>" in r.text
    with Sesion() as s:
        assert s.get(Empresa, eid).palabras_clave == ["Guantes de nitrilo", "bolsas de basura"]


def test_leer_palabras():
    assert leer_palabras("• guantes\n- bolsas;  cloro   gel ,Guantes\n\n") == ["guantes", "bolsas", "cloro gel"]


def test_guardar_rut_desde_la_web(web):  # noqa: F811
    cliente, Sesion, _ = web
    _, token = _registrar(cliente)
    with Sesion() as s:
        empresa_por_token(s, token).rut = ""
        s.commit()
    html = cliente.get(f"/cuenta/{token}").text
    assert 'action="/cuenta/' in html and "/rut" in html and "RUT de tu empresa" in html
    assert "no es válido" in cliente.post(f"/cuenta/{token}/rut", data={"rut": "76.123.456-1"}).text
    html = cliente.post(f"/cuenta/{token}/rut", data={"rut": "76.123.456-0"}).text
    assert "guardamos el RUT 76.123.456-0" in html and 'name="rut"' not in html
    with Sesion() as s:
        assert empresa_por_token(s, token).rut == "761234560"


def test_panel_por_whatsapp(web):  # noqa: F811
    from licita.conversacion import procesar_webhook

    cliente, Sesion, _ = web
    _registrar(cliente)

    class WA:
        enviados = []

        def enviar_texto(self, tel, texto):
            self.enviados.append(texto)
            return "w"

    wa = WA()
    payload = {"entry": [{"changes": [{"value": {"messages": [
        {"from": "56989299524", "id": "wamid.p1", "type": "text", "text": {"body": "Panel"}}]}}]}]}
    with Sesion() as s:
        procesar_webhook(s, wa, payload, url_publica="https://calza.cl")
    assert "tu panel de Calza" in wa.enviados[0]
    enlace = wa.enviados[0].split("https://calza.cl")[1].split()[0]
    assert enlace.endswith("/oportunidades") and cliente.get(enlace).status_code == 200
