"""
Prestadores cercanos: lee la cartilla (Excel/CSV), ubica cada dirección con Georef (servicio gratuito del Estado
argentino) y, cuando el lead dice dónde vive, devuelve los centros más cercanos ordenados por distancia.
A Georef solo se le manda la localidad o la dirección, nunca quién es el lead.
"""
import csv
import hashlib
import io
import logging
import math
import re
from difflib import SequenceMatcher

import requests
from django.core.cache import cache
from django.db import transaction

from .conocimiento import ErrorConocimiento, _norm
from .models import Prestador

logger = logging.getLogger('apps.agente')

GEOREF = 'https://apis.datos.gob.ar/georef/api/'
CACHE_SEG = 60 * 60 * 24 * 30
MAX_PRESTADORES = 5000
KM_VALIDA = 5      # una dirección más lejos que esto del centro de su localidad es dudosa
KM_MISMO_LUGAR = 8  # dos localidades homónimas pegadas (Canning) cuentan como una
KM_ALCANCE = 40    # más lejos que esto no es "cerca"
KM_LEJOS = 10

# Nombres de uso común que Georef no conoce (o confunde) → localidad de referencia
EQUIVALENCIAS = {
    'once': 'Balvanera', 'congreso': 'Balvanera', 'abasto': 'Balvanera', 'barrio norte': 'Recoleta',
    'tribunales': 'San Nicolás', 'microcentro': 'San Nicolás', 'las canitas': 'Palermo', 'lomas': 'Lomas de Zamora',
    'ramos': 'Ramos Mejía', 'ingeniero budge': 'Villa Fiorito', 'budge': 'Villa Fiorito', 'nordelta': 'Benavídez',
    'escobar': 'Belén de Escobar', 'fuerte apache': 'Ciudadela', 'ciudad madero': 'Villa Madero', 'villa celina': 'Villa Madero',
}
TODA_CABA = {'caba', 'capital', 'capital federal', 'ciudad autonoma de buenos aires', 'ciudad de buenos aires',
             'buenos aires', 'c.a.b.a.', 'c.a.b.a'}

# Partidos grandes sin una ciudad que se llame igual: hay que preguntar la localidad
PARTIDOS_GRANDES = {'la matanza', 'matanza', 'tres de febrero', 'almirante brown', 'esteban echeverria',
                    'malvinas argentinas', 'presidente peron'}


class ErrorGeo(Exception):
    """El servicio de mapas no respondió."""


# ── Planilla ───────────────────────────────────────────────────────────────

COLUMNAS = {
    'nombre': ('prestador', 'nombre', 'centro', 'farmacia'), 'direccion': ('direccion', 'domicilio'),
    'localidad': ('barrio/localidad', 'localidad', 'barrio'), 'telefono': ('telefono', 'telefonos', 'tel'),
    'tipo': ('servi_tipo', 'tipo', 'especialidad', 'servicio'), 'provincia': ('provi', 'provincia'),
    'propio': ('propio', 'convenio'), 'planes': ('planes', 'plan'),
}


def _hojas(nombre, contenido):
    ext = nombre.lower().rsplit('.', 1)[-1] if '.' in nombre else ''
    if ext == 'xlsx':
        from openpyxl import load_workbook
        try:
            hojas = load_workbook(io.BytesIO(contenido), read_only=True, data_only=True).worksheets
            hojas.sort(key=lambda h: _norm(h.title) != 'cartilla')  # si hay una solapa "CARTILLA", esa primero
            return [[list(f) for f in h.iter_rows(values_only=True)] for h in hojas]
        except Exception as e:
            raise ErrorConocimiento(f'No se pudo abrir el Excel: {e}')
    if ext == 'csv':
        texto = contenido.decode('utf-8-sig', errors='replace')
        try:
            dialecto = csv.Sniffer().sniff(texto[:4000], delimiters=',;\t')
        except csv.Error:
            dialecto = csv.excel
        return [list(csv.reader(io.StringIO(texto), dialecto))]
    raise ErrorConocimiento('Subí la cartilla en Excel (.xlsx) o CSV.')


def _txt(v):
    return re.sub(r'\s+', ' ', str(v)).strip() if v is not None else ''


def leer_cartilla(nombre, contenido: bytes):
    """Lista de dicts. Las columnas marcadas solo con "x" (Blanco, Celeste…) son los planes."""
    for filas in _hojas(nombre, contenido):
        filas = [[_txt(c) for c in f] for f in filas if any(_txt(c) for c in f)]
        if len(filas) < 2:
            continue
        cab = [_norm(c) for c in filas[0]]
        idx = {k: next((cab.index(n) for n in nombres if n in cab), None) for k, nombres in COLUMNAS.items()}
        if None in (idx['nombre'], idx['direccion'], idx['localidad']):
            continue
        datos = [(f + [''] * len(cab))[:len(cab)] for f in filas[1:MAX_PRESTADORES + 1]]
        cols_plan = [(i, filas[0][i]) for i in range(len(cab)) if cab[i] and i not in idx.values()
                     and {f[i].lower() for f in datos} <= {'x', ''} and any(f[i] for f in datos)]
        salida, vistos = [], set()
        for f in datos:
            v = {k: (f[i] if i is not None else '') for k, i in idx.items()}
            if not v['nombre']:
                continue
            planes = [p for i, p in cols_plan if f[i]] or [p.strip() for p in re.split(r'[,/;]', v['planes']) if p.strip()]
            p = {'nombre': v['nombre'][:200], 'tipo': v['tipo'][:100], 'direccion': v['direccion'][:200],
                 'localidad': v['localidad'][:100], 'provincia': v['provincia'][:60], 'telefono': v['telefono'][:200],
                 'planes': planes, 'propio': _norm(v['propio']) in ('principal', 'propio', 'si', 'x')}
            clave = tuple(_norm(p[k]) for k in ('nombre', 'tipo', 'direccion', 'localidad'))
            if clave not in vistos:
                vistos.add(clave)
                salida.append(p)
        if salida:
            return salida
    raise ErrorConocimiento('No encontré una hoja con las columnas Prestador (o Nombre), Dirección y Localidad.')


def _clave_lugar(direccion, localidad, provincia):
    return _norm(direccion), _norm(localidad), _norm(provincia)


def importar(agente, nombre, contenido: bytes):
    """Reemplaza la cartilla. Lo que ya estaba ubicado (o corregido a mano) se conserva si no cambió la dirección."""
    from .tasks import ubicar_prestadores
    nuevos = leer_cartilla(nombre, contenido)
    with transaction.atomic():
        ubicados = {}
        for p in agente.prestadores.exclude(ubicacion=Prestador.PENDIENTE):
            clave = _clave_lugar(p.direccion, p.localidad, p.provincia)
            if clave not in ubicados or p.ubicacion == Prestador.MANUAL:
                ubicados[clave] = (p.lat, p.lon, p.ubicacion)
        agente.prestadores.all().delete()
        objetos = []
        for d in nuevos:
            lat, lon, ubic = ubicados.get(_clave_lugar(d['direccion'], d['localidad'], d['provincia']),
                                          (None, None, Prestador.PENDIENTE))
            objetos.append(Prestador(agente=agente, **d, lat=lat, lon=lon, ubicacion=ubic))
        Prestador.objects.bulk_create(objetos)
        pendientes = sum(o.ubicacion == Prestador.PENDIENTE for o in objetos)
        if pendientes:
            transaction.on_commit(lambda: ubicar_prestadores.delay())
    return len(objetos), pendientes


# ── Georef ─────────────────────────────────────────────────────────────────

def _pedir(recurso, **params):
    clave = 'georef_' + hashlib.md5(repr((recurso, sorted(params.items()))).encode()).hexdigest()
    datos = cache.get(clave)
    if datos is None:
        try:
            r = requests.get(GEOREF + recurso, params=params, timeout=5)
            r.raise_for_status()
            datos = r.json().get(recurso) or []
        except (requests.RequestException, ValueError) as e:
            raise ErrorGeo(str(e)[:200])
        cache.set(clave, datos, CACHE_SEG)
    return datos


def km(a, b):
    r = math.pi / 180
    x = (math.sin((b[0] - a[0]) * r / 2) ** 2
         + math.cos(a[0] * r) * math.cos(b[0] * r) * math.sin((b[1] - a[1]) * r / 2) ** 2)
    return 12742 * math.asin(math.sqrt(x))


def _punto(d):
    return (d['lat'], d['lon']) if d and d.get('lat') is not None and d.get('lon') is not None else None


def id_provincia(nombre):
    n = _norm(nombre)
    if n in TODA_CABA - {'buenos aires'}:
        return '02'
    return '06' if n in ('buenos aires', 'bs as', 'gba', 'provincia de buenos aires') else n


def _simple(s):
    """Nombre sin artículo ni título: "La Boca" → "boca", "General San Martín" → "san martin"."""
    return re.sub(r'^(la|el|los|las|general|gral\.?|partido de|barrio|localidad de)\s+', '', _norm(s))


def _parecido(buscado, nombre):
    """3 = mismo nombre, 2 = contiene todas las palabras, 1 = mal escrito, 0 = otra cosa."""
    a, b = _simple(buscado), _simple(nombre)
    if a == b:
        return 3
    if a and set(a.split()) <= set(b.split()):
        return 2
    return 1 if SequenceMatcher(None, a, b).ratio() >= .8 else 0


def _localidades(nombre, provincia):
    """[(parecido, nombre, partido, punto)] de una provincia."""
    extra = {'provincia': provincia} if provincia else {}
    salida = []
    for recurso in ('localidades', 'asentamientos', 'departamentos'):
        for l in _pedir(recurso, nombre=nombre, max=50, **extra):
            p, n = _punto(l.get('centroide')), _parecido(nombre, l['nombre'])
            if p and n:
                salida.append((n, l['nombre'], (l.get('departamento') or {}).get('nombre') or l['nombre'], p))
        if any(s[0] >= 2 for s in salida):  # el partido solo si no hay una localidad que se llame así
            break
    return salida


_RUIDO_CALLE = {'av', 'avda', 'avenida', 'calle', 'gral', 'grl', 'general', 'pres', 'presidente', 'cno', 'camino',
                'de', 'del', 'la', 'los', 'las', 'n', 'nro', 'dr', 'tte', 'ing'}


def _palabras_calle(s):
    return [t for t in re.findall(r'[a-z0-9]+', _norm(s)) if t not in _RUIDO_CALLE]


def _misma_calle(buscada, encontrada):
    a, b = _palabras_calle(buscada), _palabras_calle(encontrada)
    return bool(a) and all(any(SequenceMatcher(None, x, y).ratio() >= .8 for y in b) for x in a)


def limpiar_direccion(d):
    """Deja calle y altura: saca paréntesis, piso, local, "N°"."""
    d = re.sub(r'\(.*?\)', ' ', d or '')
    d = re.sub(r'(?i)\bn(?:ro)?\s*[°º.]+\s*(?=\d)', ' ', d)
    m = re.match(r'(?i)\s*(calle\s+\d+\s+\d+|\d+\s+de\s+\w+\s+\d+|.*?[^\W\d][^\d]*\d{2,5})', d)
    return re.sub(r'\s+', ' ', m.group(1) if m else d).strip(' ,')


def buscar_direccion(direccion, provincia, centros):
    """(punto, confiable) de una dirección. centros = [(partido, punto)] de la localidad, para desempatar."""
    q = limpiar_direccion(direccion)
    if not re.search(r'\d', q):
        return None, False
    calle = re.sub(r'\s*\d+$', '', q)
    extra = {'provincia': provincia} if provincia else {}
    variantes = [q]
    corta = re.sub(r'(?i)^(av|avda|avenida|cno|gral|calle)\b\.?\s+', '', q)
    if corta != q and re.search(r'[^\W\d]', corta):
        variantes.append(corta)
    partidos = sorted({p for p, _ in centros}) if provincia != '02' else []
    respaldo = None
    for v in variantes:
        encontrados = []
        for filtro in ([{'departamento': p} for p in partidos] or [{}]):
            for r in _pedir('direcciones', direccion=v, max=10, **extra, **filtro):
                p = _punto(r.get('ubicacion'))
                if p:
                    encontrados.append((_misma_calle(calle, r['calle']['nombre']), p))
        if encontrados:
            misma = [p for ok, p in encontrados if ok]
            puntos = misma or [p for _, p in encontrados]
            if not centros:
                # En CABA no se repiten las calles; en provincia, sin localidad no se puede confirmar
                punto, confiable = puntos[0], bool(misma) and provincia == '02'
            else:
                punto = min(puntos, key=lambda p: min(km(p, c) for _, c in centros))
                confiable = bool(misma) and min(km(punto, c) for _, c in centros) <= KM_VALIDA
            if confiable:
                return punto, True
            respaldo = respaldo or punto
    return respaldo, False


def ubicar(prestador):
    """Completa lat/lon/ubicacion del prestador (sin guardar). Levanta ErrorGeo si el servicio no anda."""
    prov = id_provincia(prestador.provincia)
    nombre = EQUIVALENCIAS.get(_norm(prestador.localidad), prestador.localidad)
    locs = []
    if _norm(nombre) and _norm(nombre) not in TODA_CABA:
        locs = _localidades(nombre, prov)
        mejor = max((l[0] for l in locs), default=0)
        locs = [l for l in locs if l[0] == mejor]
    centros = [(l[2], l[3]) for l in locs]
    punto, confiable = buscar_direccion(prestador.direccion, prov, centros)
    if punto:
        prestador.ubicacion = Prestador.EXACTA if confiable else Prestador.DUDOSA
    elif centros and all(km(centros[0][1], c) <= KM_MISMO_LUGAR for _, c in centros):
        punto, prestador.ubicacion = centros[0][1], Prestador.APROX
    else:
        prestador.ubicacion = Prestador.SIN
    prestador.lat, prestador.lon = punto or (None, None)


def leer_punto(texto):
    """Coordenadas pegadas a mano: "-34.70, -58.28" o un link largo de Google Maps."""
    texto = (texto or '').strip()
    num = r'(-?\d{1,2}\.\d+)'
    for patron in (rf'!3d{num}!4d{num}', rf'[?&](?:q|query|ll)={num}(?:,|%2C)\s*\+?{num}', rf'@{num},{num}',
                   rf'^\(?{num}\s*[,; ]\s*{num}\)?$'):
        m = re.search(patron, texto)
        if m:
            lat, lon = float(m.group(1)), float(m.group(2))
            if -56 <= lat <= -21 and -74 <= lon <= -53:
                return lat, lon
            raise ErrorConocimiento('Ese punto no está en Argentina: revisá que sea latitud, longitud.')
    raise ErrorConocimiento('No entendí el punto. En Google Maps hacé clic derecho sobre el lugar, tocá las coordenadas '
                            'para copiarlas y pegalas acá (ej. -34.7095, -58.2801).')


# ── Dónde vive el lead ─────────────────────────────────────────────────────

class Lugar:
    def __init__(self, punto=None, nombre='', opciones=None, motivo=''):
        self.punto, self.nombre, self.opciones, self.motivo = punto, nombre, opciones or [], motivo


def ubicar_lead(localidad, partido, direccion, prestadores):
    """Lugar con punto, o con opciones (hay que preguntar el partido), o con motivo: 'caba' | 'lejos' | 'no_encontrada'."""
    original = _norm(localidad)
    if (original in TODA_CABA or (original in PARTIDOS_GRANDES and not partido)) and not direccion:
        return Lugar(motivo='caba')
    puntos = [(p.lat, p.lon) for p in prestadores]
    provincias = sorted({id_provincia(p.provincia) for p in prestadores})
    nombre = EQUIVALENCIAS.get(original, localidad)

    def cerca(pt):
        return min(km(pt, x) for x in puntos) <= KM_ALCANCE

    if original in TODA_CABA:
        punto, _ = buscar_direccion(direccion, '02', [])
        return Lugar(punto, direccion) if punto else Lugar(motivo='caba')
    try:
        cands = [(*l, prov) for prov in provincias for l in _localidades(nombre, prov)]
    except ErrorGeo:
        propias = [(p.lat, p.lon) for p in prestadores if _norm(p.localidad) in (original, _norm(nombre))]
        if propias:  # sin mapas: alcanza con que haya un prestador en esa localidad
            return Lugar(propias[0], localidad)
        raise
    if _norm(partido):
        es_caba = id_provincia(partido) == '02'
        filtrados = [c for c in cands if (c[4] == '02' if es_caba else _parecido(partido, c[2]) >= 2)]
        cands = filtrados or cands
    cercanos = [c for c in cands if cerca(c[3])]
    elegidos = []
    for grupo in ([c for c in cercanos if c[0] == 3], [c for c in cands if c[0] == 3 and not cercanos],
                  [c for c in cercanos if c[0] == 2], [c for c in cands if c[0] == 3],
                  [c for c in cercanos if c[0] == 1]):
        if grupo:
            elegidos = grupo
            break
    if not elegidos:
        propias = [(p.lat, p.lon) for p in prestadores if _norm(p.localidad) == original]
        return Lugar(propias[0], localidad) if propias else Lugar(motivo='no_encontrada')
    if not cerca(elegidos[0][3]):
        return Lugar(nombre=elegidos[0][1], motivo='lejos')
    distintos = []
    for c in elegidos:
        if all(km(c[3], d[3]) > KM_MISMO_LUGAR for d in distintos):
            distintos.append(c)
    if len(distintos) > 1:
        return Lugar(opciones=[f'{c[1]} ({"CABA" if c[4] == "02" else "partido de " + c[2]})' for c in distintos[:5]])
    _, encontrado, depto, punto, prov = elegidos[0]
    etiqueta = f'{encontrado} ({"CABA" if prov == "02" else depto})'
    if direccion:
        try:
            exacto, confiable = buscar_direccion(direccion, prov, [(c[2], c[3]) for c in elegidos])
            if exacto and confiable:
                return Lugar(exacto, f'{direccion}, {etiqueta}')
        except ErrorGeo:
            pass
    return Lugar(punto, etiqueta)


# ── Búsqueda que usa el agente ─────────────────────────────────────────────

def planes_disponibles(agente):
    return sorted({pl for planes in agente.prestadores.values_list('planes', flat=True) for pl in planes or []})


def tipos_disponibles(agente):
    return sorted({t for t in agente.prestadores.values_list('tipo', flat=True) if t})


def _distancia(d):
    return 'a menos de 1 km' if d < 1 else f'a unos {d:.0f} km'


def _linea(p, d):
    partes = [p.nombre + (' [CENTRO PROPIO]' if p.propio else ''), ', '.join(x for x in (p.direccion, p.localidad.title()) if x),
              _distancia(d) + (' (ubicación aproximada)' if p.revisar else '')]
    if p.telefono:
        partes.append(f'Tel. {p.telefono}')
    if p.planes:
        partes.append('Planes: ' + '/'.join(p.planes))
    return '- ' + ' — '.join(partes) + f' — Mapa: {p.url_mapa}'


def cercanos(agente, localidad, partido='', direccion='', plan='', tipo=''):
    """Texto para el modelo con los prestadores más cercanos (o qué preguntarle al lead)."""
    todos = [p for p in agente.prestadores.exclude(lat=None)
             if (not plan or plan in p.planes) and (not tipo or p.tipo == tipo)]
    if not todos:
        return 'No hay prestadores ubicados con ese filtro. Usá la cartilla en texto o decí que un asesor se lo confirma.'
    if not _norm(localidad):
        return 'Falta la localidad o el barrio: preguntáselo.'
    try:
        lugar = ubicar_lead(localidad, partido, direccion, todos)
    except ErrorGeo as e:
        logger.warning('Georef no respondió: %s', e)
        return ('El buscador de cercanía no está disponible ahora. Usá la cartilla en texto, sin decir distancias, y '
                'aclará que un asesor le confirma el más cercano.')
    if lugar.opciones:
        return ('Hay más de un lugar con ese nombre: ' + '; '.join(lugar.opciones)
                + '. Preguntale cuál es y volvé a buscar indicando el partido (o "CABA").')
    if lugar.motivo == 'caba':
        return 'Es una zona muy grande: preguntale en qué barrio o localidad vive y volvé a buscar con eso.'
    if lugar.motivo == 'lejos':
        return f'{lugar.nombre} queda a más de {KM_ALCANCE} km de todos los prestadores: no hay nada cerca.'
    if not lugar.punto:
        return 'No ubiqué esa localidad. Preguntale el partido o una localidad vecina conocida y volvé a buscar.'
    orden = sorted(((km(lugar.punto, (p.lat, p.lon)), p) for p in todos), key=lambda x: (x[0], x[1].pk))
    orden = [x for x in orden if x[0] <= KM_ALCANCE]
    if not orden:
        return f'No hay prestadores a menos de {KM_ALCANCE} km de {lugar.nombre}.'
    propios = [x for x in orden if x[1].propio][:2]
    vistos = {p.pk for _, p in propios}
    bloques = []
    if propios:
        bloques.append('Centros propios más cercanos:\n' + '\n'.join(_linea(p, d) for d, p in propios))
    grupos = {}
    for d, p in orden:
        grupo = grupos.setdefault(p.tipo or 'Otros', [])
        if p.pk not in vistos and len(grupo) < (5 if tipo else 2):
            grupo.append((d, p))
    bloques += [f'{t}:\n' + '\n'.join(_linea(p, d) for d, p in g) for t, g in grupos.items() if g]
    notas = ['Las distancias son en línea recta: decilas como aproximadas y no prometas tiempos de viaje. Nombrá 2 o 3, '
             'no toda la lista.']
    if propios and propios[0][0] > KM_LEJOS:
        notas.append(f'El centro propio más cercano queda {_distancia(propios[0][0])}: decilo con honestidad, '
                     'no lo presentes como cercano.')
    if not plan:
        notas.append('No filtraste por plan: aclarale en qué planes atiende cada uno si corresponde.')
    return f'Desde {lugar.nombre}:\n\n' + '\n\n'.join(bloques) + '\n\n' + ' '.join(notas)
