"""
Normaliza los eventos que manda Vapi (status-update y end-of-call-report). Basado en «Normalizar evento» del bot
de voz de n8n: estados, resultado técnico, transcripción, grabación y la corrección de "volver a llamar".
"""
import re
import unicodedata
from datetime import datetime, timedelta, timezone as dt_tz

AR = dt_tz(timedelta(hours=-3))
MAPA_ESTADO = {'scheduled': 'iniciada', 'queued': 'iniciada', 'ringing': 'sonando', 'in-progress': 'en_curso',
               'forwarding': 'en_curso', 'ended': 'finalizada'}
DIAS = ['lunes', 'martes', 'miercoles', 'jueves', 'viernes', 'sabado', 'domingo']  # weekday() de Python


def _fecha(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso).replace('Z', '+00:00'))
    except ValueError:
        return None


def ids(m):
    call = m.get('call') or {}
    ov = call.get('assistantOverrides') or {}
    vv = ov.get('variableValues') or m.get('variableValues') or {}
    meta = {**((m.get('assistant') or {}).get('metadata') or {}), **(call.get('metadata') or {}),
            **(ov.get('metadata') or {})}
    tipo = call.get('type')
    return {
        'vapi_call_id': call.get('id') or m.get('callId') or '',
        'assistant_id': call.get('assistantId') or (m.get('assistant') or {}).get('id') or '',
        'agente_id': meta.get('agente_id') or vv.get('agente_id') or '',
        'llamada_id': meta.get('llamada_id') or '',
        'direccion': 'entrante' if tipo == 'inboundPhoneCall' else 'web' if tipo == 'webCall' else 'saliente',
        'telefono': (call.get('customer') or {}).get('number') or (m.get('customer') or {}).get('number') or '',
        'phone_number_id': call.get('phoneNumberId') or (m.get('phoneNumber') or {}).get('id') or '',
    }


def normalizar(body):
    """None si el evento no interesa; si no, dict con tipo 'estado' o 'fin'."""
    m = (body or {}).get('message') or {}
    tipo = m.get('type')
    if tipo not in ('status-update', 'end-of-call-report'):
        return None
    base = ids(m)
    if tipo == 'status-update':
        return {'tipo': 'estado', **base, 'estado': MAPA_ESTADO.get(m.get('status'), 'iniciada')}

    call = m.get('call') or {}
    art = m.get('artifact') or {}
    mensajes = []
    for x in art.get('messages') or m.get('messages') or []:
        rol = 'persona' if x.get('role') == 'user' else 'bot' if x.get('role') in ('bot', 'assistant') else None
        texto = str(x.get('message') if x.get('message') is not None else x.get('content') or '').strip()
        if not rol or not texto:
            continue
        seg = x.get('secondsFromStart')
        mensajes.append({'rol': rol, 'texto': texto, 'seg': round(seg, 1) if isinstance(seg, (int, float)) else None})
    transcripcion = art.get('transcript') or m.get('transcript') or '\n'.join(
        f"{'Asistente' if x['rol'] == 'bot' else 'Persona'}: {x['texto']}" for x in mensajes)
    rec = art.get('recording') or {}
    grabacion = ((rec.get('mono') or {}).get('combinedUrl') or art.get('recordingUrl') or m.get('recordingUrl')
                 or rec.get('stereoUrl') or art.get('stereoRecordingUrl') or m.get('stereoRecordingUrl') or '')
    inicio = _fecha(m.get('startedAt') or call.get('startedAt'))
    fin = _fecha(m.get('endedAt') or call.get('endedAt'))
    duracion = m.get('durationSeconds')
    if not isinstance(duracion, (int, float)):
        duracion = (fin - inicio).total_seconds() if inicio and fin else None
    analisis = m.get('analysis') or call.get('analysis') or {}
    datos = analisis.get('structuredData')
    if isinstance(datos, str):
        import json
        try:
            datos = json.loads(datos)
        except ValueError:
            datos = None
    if not isinstance(datos, dict):
        datos = {}
    corregir_volver(datos, fin or inicio)

    motivo = str(m.get('endedReason') or call.get('endedReason') or '')
    er = motivo.lower()
    hablo = any(x['rol'] == 'persona' and len(x['texto']) > 1 for x in mensajes)
    tecnico = ''
    if 'voicemail' in er:
        tecnico = 'buzon'
    elif 'busy' in er:
        tecnico = 'ocupado'
    elif 'did-not-answer' in er or 'no-answer' in er or 'not-answer' in er:
        tecnico = 'no_contesta'
    elif not hablo and re.search(r'error|fail|fault', er):
        tecnico = 'error'
    elif not hablo:
        tecnico = 'sin_conversacion'
    return {
        'tipo': 'fin', **base, 'motivo_fin': motivo[:120], 'resultado_tecnico': tecnico, 'hablo': hablo,
        'inicio_at': inicio, 'fin_at': fin, 'duracion_seg': int(round(duracion)) if duracion is not None else 0,
        'costo': m.get('cost') if m.get('cost') is not None else call.get('cost'),
        'grabacion_url': grabacion, 'transcripcion': transcripcion, 'mensajes': mensajes,
        'resumen': analisis.get('summary') or m.get('summary') or '', 'datos': datos,
        'extraccion_origen': 'vapi' if datos else 'ninguna',
    }


def _sin_tildes(t):
    return ''.join(c for c in unicodedata.normalize('NFD', t) if unicodedata.category(c) != 'Mn')


def corregir_volver(datos, referencia=None):
    """
    Vapi extrae la fecha de "volver a llamar" sin saber qué día es: se recalcula con el día real de la llamada
    (hora de Argentina) a partir de "_volver_a_llamar_cuando" ("mañana a las 10", "el lunes", "hoy a las 15:30").
    Un día sin hora va a las 10. Si pidió que lo llamen y el resultado era parcial, pasa a volver_a_llamar.
    """
    cuando = str(datos.get('_volver_a_llamar_cuando') or '').strip()
    if not cuando:
        return datos
    if datos.get('_resultado') in ('parcial', None, ''):
        datos['_resultado'] = 'volver_a_llamar'
    ref = (referencia or datetime.now(dt_tz.utc)).astimezone(AR)
    t = _sin_tildes(cuando.lower())
    hh, mm = None, 0
    mi = re.search(r'T(\d{2}):(\d{2})', str(datos.get('_volver_a_llamar_iso') or ''))
    if mi:
        hh, mm = int(mi.group(1)), int(mi.group(2))
    else:
        mt = re.search(r'(\d{1,2})(?:\s*(?::|\.|hs?)\s*(\d{2}))?', t)
        if mt:
            hh, mm = int(mt.group(1)), int(mt.group(2) or 0)
            if 'y media' in t:
                mm = 30
            elif 'y cuarto' in t:
                mm = 15
            if hh < 12 and re.search(r'tarde|noche', t):
                hh += 12
    sin_franja = re.sub(r'(a|por|de) la manana', '', t)
    offset = None
    if 'pasado manana' in sin_franja:
        offset = 2
    elif re.search(r'\bmanana\b', sin_franja):
        offset = 1
    elif re.search(r'\bhoy\b|mas tarde|en un rato|esta tarde|esta noche', t):
        offset = 0
    else:
        for i, d in enumerate(DIAS):
            if re.search(rf'\b{d}\b', t):
                offset = (i - ref.weekday()) % 7 or 7
                break
    if hh is None and offset:
        hh = 10
    if hh is None or hh > 23 or mm > 59:
        return datos
    if offset is not None:
        dia = (ref + timedelta(days=offset)).date()
    else:
        md = re.match(r'^(\d{4})-(\d{2})-(\d{2})', str(datos.get('_volver_a_llamar_iso') or ''))
        if not md:
            return datos
        try:
            dia = ref.date().replace(month=int(md.group(2)), day=int(md.group(3)))
        except ValueError:
            return datos
        if dia < ref.date():
            dia = dia.replace(year=dia.year + 1)
    datos['_volver_a_llamar_iso'] = f'{dia.isoformat()}T{hh:02d}:{mm:02d}:00-03:00'
    return datos
