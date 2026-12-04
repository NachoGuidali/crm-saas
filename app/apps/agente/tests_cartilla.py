import io
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile

from . import cartilla
from .conocimiento import ErrorConocimiento
from .models import Prestador
from .tests import AgenteBase, ClaudeFalso, respuesta, texto, tool

# nombre: (provincia, partido, lat, lon)
LOCALIDADES = [
    ('Boca', '02', 'Comuna 4', -34.632, -58.361), ('Balvanera', '02', 'Comuna 3', -34.609, -58.403),
    ('Parque Avellaneda', '02', 'Comuna 9', -34.646, -58.477), ('Avellaneda', '06', 'Avellaneda', -34.662, -58.365),
    ('Bernal', '06', 'Quilmes', -34.709, -58.281), ('Canning', '06', 'Esteban Echeverría', -34.857, -58.498),
    ('Canning', '06', 'Ezeiza', -34.877, -58.507), ('Mar del Plata', '06', 'General Pueyrredón', -38.0, -57.55),
    ('Villa Rosa', '06', 'Pilar', -34.50, -58.60), ('Villa Rosa', '06', 'Quilmes', -34.75, -58.25),
]
DIRECCIONES = {'Alberti 447': [('ALBERTI', -34.615, -58.401)],
               'SAN MARTIN 572': [('828 SAN MARTIN', -34.79, -58.35), ('140 SAN MARTIN', -34.711, -58.283)]}


def georef(recurso, **q):
    if recurso == 'localidades':
        return [{'nombre': n, 'departamento': {'nombre': d}, 'centroide': {'lat': la, 'lon': lo}}
                for n, p, d, la, lo in LOCALIDADES
                if p == q['provincia'] and cartilla._parecido(q['nombre'], n)]
    if recurso == 'direcciones':
        return [{'calle': {'nombre': c}, 'ubicacion': {'lat': la, 'lon': lo}}
                for c, la, lo in DIRECCIONES.get(q['direccion'], [])]
    return []


def planilla(*filas):
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.append(['otra', 'hoja'])
    ws = wb.create_sheet('CARTILLA')
    ws.append(['Blanco', 'Celeste', 'convenio', 'provi', 'servi_tipo', 'Prestador', 'direccion', 'Telefono', 'barrio/localidad'])
    for f in filas:
        ws.append(f)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


FILAS = [
    ['x', 'x', 'PRINCIPAL', 'CAPITAL FEDERAL', 'Clinicas', 'CIUDAD DE LA VIDA', 'Alberti 447', '4308', 'BALVANERA'],
    ['x', 'x', 'PRINCIPAL', 'BUENOS AIRES', 'Clinicas', 'SANATORIO BERNAL', 'SAN MARTIN 572', '4229', 'BERNAL'],
    ['x', None, None, 'BUENOS AIRES', 'Clinicas', 'POLICLINICO AVELLANEDA', 'Calle Rara 1', '0810', 'AVELLANEDA'],
]


class CartillaTests(AgenteBase):
    def setUp(self):
        super().setUp()
        self.geo = mock.patch('apps.agente.cartilla._pedir', side_effect=georef).start()

    def subir(self, filas=FILAS):
        with self.captureOnCommitCallbacks(execute=True):
            return self.web.post('/agente/prestadores/', {
                'accion': 'importar', 'planilla': SimpleUploadedFile('cartilla.xlsx', planilla(*filas))}, follow=True)

    def test_importa_y_ubica(self):
        self.assertContains(self.subir(), 'Cartilla cargada: 3 prestadores')
        b = Prestador.objects.get(nombre='SANATORIO BERNAL')
        self.assertEqual((b.planes, b.propio, b.ubicacion), (['Blanco', 'Celeste'], True, 'exacta'))
        self.assertAlmostEqual(b.lat, -34.711)  # la San Martín de Bernal, no la otra
        a = Prestador.objects.get(nombre='POLICLINICO AVELLANEDA')
        self.assertEqual((a.planes, a.propio, a.ubicacion), (['Blanco'], False, 'aprox'))
        self.assertContains(self.web.get('/agente/prestadores/?ver=revisar'), 'POLICLINICO AVELLANEDA')

    def test_punto_a_mano_se_conserva_al_volver_a_subir(self):
        self.subir()
        a = Prestador.objects.get(nombre='POLICLINICO AVELLANEDA')
        self.web.post('/agente/prestadores/', {'accion': 'punto', 'prestador': a.pk, 'punto': '-34.6601, -58.3702'})
        self.geo.reset_mock()
        self.subir()
        a = Prestador.objects.get(nombre='POLICLINICO AVELLANEDA')
        self.assertEqual((a.lat, a.ubicacion), (-34.6601, 'manual'))
        self.geo.assert_not_called()
        self.subir([FILAS[2][:6] + ['Otra 22'] + FILAS[2][7:]])
        self.assertEqual(Prestador.objects.get().ubicacion, 'aprox')  # cambió la dirección: se busca de nuevo

    def test_planilla_sin_columnas_no_borra_la_anterior(self):
        self.subir()
        r = self.web.post('/agente/prestadores/', {
            'accion': 'importar', 'planilla': SimpleUploadedFile('x.csv', b'a,b\n1,2\n')}, follow=True)
        self.assertContains(r, 'No encontré una hoja')
        self.assertEqual(Prestador.objects.count(), 3)

    def test_cruza_de_zona_y_filtra_por_plan(self):
        self.subir()
        r = cartilla.cercanos(self.cfg, 'La Boca')
        self.assertIn('CIUDAD DE LA VIDA [CENTRO PROPIO]', r)
        self.assertIn('POLICLINICO AVELLANEDA', r)
        self.assertNotIn('POLICLINICO AVELLANEDA', cartilla.cercanos(self.cfg, 'La Boca', plan='Celeste'))

    def test_nombres_repetidos(self):
        self.subir()
        self.assertIn('Desde Avellaneda (Avellaneda)', cartilla.cercanos(self.cfg, 'avellaneda'))
        self.assertIn('Desde Canning', cartilla.cercanos(self.cfg, 'Canning'))  # dos partidos pegados: es el mismo lugar
        self.assertIn('más de un lugar', cartilla.cercanos(self.cfg, 'Villa Rosa'))
        self.assertIn('Desde Villa Rosa (Quilmes)', cartilla.cercanos(self.cfg, 'Villa Rosa', partido='Quilmes'))
        self.assertIn('Desde Balvanera', cartilla.cercanos(self.cfg, 'Once'))
        self.assertIn('en qué barrio', cartilla.cercanos(self.cfg, 'Capital Federal'))
        self.assertIn('en qué barrio o localidad', cartilla.cercanos(self.cfg, 'La Matanza'))
        self.assertIn('no hay nada cerca', cartilla.cercanos(self.cfg, 'Mar del Plata'))
        self.assertIn('No ubiqué', cartilla.cercanos(self.cfg, 'Xyzzy'))

    def test_centro_propio_lejos_lo_dice(self):
        self.subir()
        self.assertIn('con honestidad', cartilla.cercanos(self.cfg, 'Canning', plan='Celeste'))

    def test_si_georef_no_responde(self):
        self.subir()
        self.geo.side_effect = cartilla.ErrorGeo('caído')
        self.assertIn('Desde Bernal', cartilla.cercanos(self.cfg, 'Bernal'))  # hay un prestador ahí
        self.assertIn('no está disponible', cartilla.cercanos(self.cfg, 'Wilde'))

    def test_leer_punto(self):
        self.assertEqual(cartilla.leer_punto('-34.7095, -58.2801'), (-34.7095, -58.2801))
        self.assertEqual(cartilla.leer_punto('https://www.google.com/maps/place/X/@-34.1,-58.1,17z/data=!3d-34.7!4d-58.2'), (-34.7, -58.2))
        for malo in ('hola', '-58.2801, -34.7095', '40.41, -3.70', ''):
            with self.assertRaises(ErrorConocimiento):
                cartilla.leer_punto(malo)

    def test_el_agente_usa_la_herramienta(self):
        self.subir()
        claude = ClaudeFalso(
            respuesta(tool('buscar_prestadores_cercanos', {'localidad': 'La Boca', 'partido': '', 'direccion': '', 'plan': '', 'tipo': ''})),
            respuesta(texto('Tenés la Clínica Ciudad de la Vida')))
        self.entrante(claude)
        self.assertIn('buscar_prestadores_cercanos', [t['name'] for t in claude.llamadas[0]['tools']])
        self.assertIn('CIUDAD DE LA VIDA', str(claude.llamadas[1]['messages'][-1]))

    def test_tipos_y_planes_sin_repetir(self):
        self.subir()
        self.assertEqual(cartilla.tipos_disponibles(self.cfg), ['Clinicas'])
        self.assertEqual(cartilla.planes_disponibles(self.cfg), ['Blanco', 'Celeste'])

    def test_sin_cartilla_no_hay_herramienta(self):
        claude = ClaudeFalso(respuesta(texto('Hola')))
        self.entrante(claude)
        self.assertNotIn('buscar_prestadores_cercanos', [t['name'] for t in claude.llamadas[0]['tools']])
