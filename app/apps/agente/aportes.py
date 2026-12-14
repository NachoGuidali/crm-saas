"""
Cálculo de aportes de obra social: con lo que ya le descuentan del sueldo, ¿a qué plan llega sin pagar cuota?
La cuenta la hace el sistema (no el modelo) con las reglas que carga cada agente en "Cálculo de aportes".
"""
from decimal import ROUND_HALF_UP, Decimal

DESCUENTO, BRUTO, EN_MANO = 'descuento_obra_social', 'sueldo_bruto', 'sueldo_en_mano'
TIPOS = [DESCUENTO, BRUTO, EN_MANO]
NOMBRES = {DESCUENTO: 'descuento "Obra social 3%" del recibo', BRUTO: 'sueldo bruto', EN_MANO: 'sueldo en mano'}
ZONAS = ['amba', 'otra', 'no_se']


def _d(v):
    try:
        return Decimal(str(v).replace('$', '').replace(' ', ''))
    except Exception:
        return Decimal(0)


def plata(v):
    return '$' + f'{int(Decimal(v).quantize(Decimal(1), ROUND_HALF_UP)):,}'.replace(',', '.')


def aporte(tipo, monto, coeficiente, factor_en_mano):
    """Aporte mensual que llega a la cobertura. coeficiente = % del bruto que llega (ej. 7,65)."""
    monto, coef = _d(monto), _d(coeficiente)
    if monto <= 0:
        return Decimal(0)
    if tipo == DESCUENTO:
        return monto / 3 * coef  # el 3% del recibo, llevado al total que llega a la cobertura
    bruto = monto if tipo == BRUTO else monto / (_d(factor_en_mano) or Decimal('0.83'))
    return bruto * coef / 100


def calcular(agente, ingresos, personas, edad_titular=0, zona='no_se'):
    """
    ingresos = [(tipo, monto)] de cada persona del grupo que trabaja con recibo (se suman).
    Devuelve (texto para el agente, mejor plan o None).
    """
    planes = list(agente.planes_aporte.filter(activo=True))
    if not planes:
        return 'No hay reglas de aportes cargadas: no calcules nada, el asesor lo confirma.', None
    ingresos = [(t, m) for t, m in ingresos if t in TIPOS and _d(m) > 0]
    if not ingresos:
        return 'Falta el dato del ingreso (descuento de obra social del recibo, sueldo bruto o en mano): pedíselo.', None
    personas = max(int(personas or 1), 1)
    estimado = any(t == EN_MANO for t, _ in ingresos)
    lineas, mejor = [], None
    for p in planes:
        total = sum((aporte(t, m, p.coeficiente, agente.factor_en_mano) for t, m in ingresos), Decimal(0))
        requerido = p.minimo_por_persona * personas
        fuera = []
        if edad_titular and not (p.edad_min <= edad_titular <= p.edad_max):
            fuera.append(f'edad del titular fuera de {p.edad_min} a {p.edad_max}')
        if p.solo_amba and zona == 'otra':
            fuera.append('es solo para AMBA')
        nota = f' ({p.nota})' if p.nota else ''
        if fuera:
            lineas.append(f'- {p.nombre}: NO APLICA ({", ".join(fuera)}).')
            continue
        condicion = ' si vive en AMBA' if p.solo_amba and zona == 'no_se' else ''
        if total >= requerido:
            lineas.append(f'- {p.nombre}{nota}: ALCANZA sin cuota{condicion}. Aporte {plata(total)}, '
                          f'necesita {plata(requerido)} ({plata(p.minimo_por_persona)} x {personas}).')
            mejor = mejor or p
        else:
            lineas.append(f'- {p.nombre}{nota}: NO ALCANZA. Aporte {plata(total)}, necesita {plata(requerido)} '
                          f'({plata(p.minimo_por_persona)} x {personas}); faltan {plata(requerido - total)}.')
    base = ' + '.join(f'{NOMBRES[t]} {plata(_d(m))}' for t, m in ingresos)
    texto = (f'Cálculo con {base}, {personas} persona(s) a cubrir:\n' + '\n'.join(lineas) + '\n'
             + (f'Mejor opción sin cuota: {mejor.nombre}.' if mejor else 'No llega a ningún plan sin cuota.')
             + (' Es un ESTIMADO (sale del sueldo en mano): decilo así y que el asesor lo confirma con el recibo.'
                if estimado else ' Es una estimación: el asesor lo confirma con el recibo.')
             + ' No le muestres esta cuenta ni los términos internos (aporte por persona, coeficiente): decile en '
               'palabras simples si le alcanza con lo que ya le descuentan, y para qué plan.')
    return texto, mejor


# ── Cuota con superador ───────────────────────────────────────────────────
# Plan con cuota: al precio de la tabla se le descuenta lo que ya aporta. Con recibo de sueldo se descuenta solo el
# monto "Obra social 3%" del recibo (no el aporte completo); con monotributo, lo que deriva según la categoría.

RECIBO, MONOTRIBUTO, PARTICULAR = 'recibo_de_sueldo', 'monotributo', 'particular'
MODALIDADES = [RECIBO, MONOTRIBUTO, PARTICULAR]
ETAPAS = ['primeros 6 meses', 'meses 7 a 12', 'desde el mes 13', 'precio unico']


def leer_descuentos_monotributo(texto):
    """'A=22500, B=22500; C=22500' → {'A': 22500, ...}. Error si algo no se entiende."""
    res = {}
    for parte in str(texto or '').replace(';', ',').replace('\n', ',').split(','):
        if not parte.strip():
            continue
        if '=' not in parte:
            raise ValueError(f'No entiendo "{parte.strip()}": usá el formato A=22500.')
        cat, monto = (x.strip() for x in parte.split('=', 1))
        monto = _d(monto.replace('.', '').replace(',', '.'))
        if not cat or monto <= 0:
            raise ValueError(f'No entiendo "{parte.strip()}": usá el formato A=22500.')
        res[cat.upper()] = int(monto)
    return res


def descuento_recibo(tipo, monto, factor_en_mano):
    """El monto 'Obra social 3%' del recibo (o estimado desde el bruto o el sueldo en mano)."""
    monto = _d(monto)
    if tipo == DESCUENTO:
        return monto
    bruto = monto if tipo == BRUTO else monto / (_d(factor_en_mano) or Decimal('0.83'))
    return bruto * 3 / 100


def calcular_cuota(agente, precios, modalidad, ingreso_tipo='', ingreso_monto=0, categoria=''):
    """precios = [(etapa, monto)] del plan, sacados de la tabla. Devuelve el texto para el agente."""
    precios = [(e, _d(m)) for e, m in precios if _d(m) > 0]
    if not precios:
        return 'Falta el precio del plan: buscalo primero con consultar_precios y pasá el valor de la tabla.'
    estimado = False
    if modalidad == RECIBO:
        if ingreso_tipo not in TIPOS or _d(ingreso_monto) <= 0:
            return ('Falta el dato del recibo del titular (el monto "Obra social 3%", o el sueldo bruto, o lo que '
                    'cobra en mano): pedíselo.')
        desc = descuento_recibo(ingreso_tipo, ingreso_monto, agente.factor_en_mano)
        estimado = ingreso_tipo == EN_MANO
        origen = f'el 3% de obra social del recibo ({plata(desc)}' + (
            ', estimado desde el ' + NOMBRES[ingreso_tipo] + ')' if ingreso_tipo != DESCUENTO else ')')
    elif modalidad == MONOTRIBUTO:
        tabla = agente.descuentos_monotributo or {}
        cat = str(categoria or '').strip().upper()
        if not cat:
            return 'Falta la categoría del monotributo: preguntásela (A, B, C…).'
        if cat not in tabla:
            return (f'No hay descuento cargado para la categoría {cat} del monotributo: no des la cuota, decile que '
                    'el asesor se la calcula.')
        desc = Decimal(tabla[cat])
        origen = f'lo que aporta con el monotributo categoría {cat} ({plata(desc)})'
    else:
        desc, origen = Decimal(0), None
    lineas = []
    for etapa, precio in precios:
        cuota = max(precio - desc, Decimal(0))
        detalle = f' (precio {plata(precio)} − {plata(desc)})' if desc else ''
        lineas.append(f'- {etapa}: paga {plata(cuota)} por mes{detalle}.')
    texto = ('Cuota mensual' + (f', descontando {origen}' if origen else ' (particular: paga el precio completo)')
             + ':\n' + '\n'.join(lineas))
    if estimado:
        texto += '\nEs un ESTIMADO (sale del sueldo en mano): decilo así; el asesor lo confirma con el recibo.'
    return texto + ('\nDale el número que paga por mes, no la cuenta. El asesor confirma el valor final.')
