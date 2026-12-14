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
