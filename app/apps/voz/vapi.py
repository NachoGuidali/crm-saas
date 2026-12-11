"""Cliente mínimo de la API de Vapi (https://api.vapi.ai) y elección de la API key (propia o de la plataforma)."""
import logging

import requests
from django.conf import settings

from core.tenancy import cliente_actual

logger = logging.getLogger('apps.voz')

BASE = 'https://api.vapi.ai'


class ErrorVapi(Exception):
    def __init__(self, mensaje, status=None, cuerpo=None):
        super().__init__(mensaje)
        self.status = status
        self.cuerpo = cuerpo


class SinClave(ErrorVapi):
    pass


# ── Qué key se usa ─────────────────────────────────────────────────────────

def _politica():
    cliente = cliente_actual()
    return cliente.politica_ia_keys if cliente is not None else 'ambas'


def clave():
    """(key, origen). La política es la misma que la del agente IA (panel → plan o cliente)."""
    from .models import ConfigVoz
    pol = _politica()
    propia = ConfigVoz.get().vapi_api_key if pol in ('propia', 'ambas') else ''
    if propia:
        return propia, 'cliente'
    plataforma = settings.VAPI_API_KEY if pol in ('plataforma', 'ambas') else ''
    if plataforma:
        return plataforma, 'plataforma'
    if pol == 'propia':
        raise SinClave('Falta tu API key de Vapi: cargala en Agente de voz → Configuración.')
    raise SinClave('No hay API key de Vapi configurada (ni de la empresa ni de la plataforma).')


def clave_openai():
    """Key de OpenAI para la extracción de respaldo, o '' si no hay."""
    from .models import ConfigVoz
    pol = _politica()
    propia = ConfigVoz.get().openai_api_key if pol in ('propia', 'ambas') else ''
    return propia or (settings.OPENAI_API_KEY if pol in ('plataforma', 'ambas') else '')


# ── Pedidos ────────────────────────────────────────────────────────────────

def _pedir(metodo, ruta, key=None, json=None, timeout=30, **kw):
    key = key or clave()[0]
    try:
        r = requests.request(metodo, BASE + ruta, json=json, timeout=timeout,
                             headers={'Authorization': f'Bearer {key}'}, **kw)
    except requests.RequestException as e:
        raise ErrorVapi(f'No se pudo conectar con Vapi: {type(e).__name__}') from e
    if r.status_code >= 400:
        try:
            cuerpo = r.json()
        except ValueError:
            cuerpo = r.text[:500]
        msg = cuerpo.get('message') if isinstance(cuerpo, dict) else cuerpo
        if isinstance(msg, list):
            msg = '; '.join(str(m) for m in msg)
        raise ErrorVapi(f'Vapi respondió {r.status_code}: {str(msg)[:400]}', status=r.status_code, cuerpo=cuerpo)
    return r


def guardar_asistente(asistente, assistant_id=''):
    """Crea (POST) o actualiza (PATCH) el asistente. Devuelve el id."""
    if assistant_id:
        r = _pedir('PATCH', f'/assistant/{assistant_id}', json=asistente)
    else:
        r = _pedir('POST', '/assistant', json=asistente)
    datos = r.json()
    if not datos.get('id'):
        raise ErrorVapi('Vapi no devolvió el id del asistente.')
    return datos['id']


def asignar_numero(phone_number_id, assistant_id, server=None):
    """Asigna (o quita, con assistant_id=None) el asistente que atiende las entrantes de ese número."""
    cuerpo = {'assistantId': assistant_id}
    if server:
        cuerpo['server'] = server
    _pedir('PATCH', f'/phone-number/{phone_number_id}', json=cuerpo)


def crear_llamada(cuerpo):
    """POST /call. Devuelve el JSON de Vapi (con id y status)."""
    return _pedir('POST', '/call', json=cuerpo).json()


def listar_numeros():
    r = _pedir('GET', '/phone-number', params={'limit': 100})
    datos = r.json()
    lista = datos if isinstance(datos, list) else datos.get('results', [])
    return [{'id': n.get('id'), 'numero': n.get('number') or n.get('sipUri') or '', 'nombre': n.get('name') or '',
             'proveedor': n.get('provider') or '', 'assistant_id': n.get('assistantId') or ''} for n in lista]


def registrar_troncal_anura(numero):
    """
    Registra en Vapi la troncal SIP de Anura (credencial byo-sip-trunk) y el número (byo-phone-number).
    Guarda los ids en el NumeroVoz. Si ya estaba registrada, actualiza la credencial.
    """
    gateway = {'ip': numero.sip_host, 'inboundEnabled': True, 'outboundEnabled': True,
               'outboundProtocol': numero.sip_transporte or 'udp'}
    if numero.sip_puerto:
        gateway['port'] = numero.sip_puerto
    credencial = {'provider': 'byo-sip-trunk', 'name': f'Anura · {numero.nombre}'[:40], 'gateways': [gateway],
                  'outboundLeadingPlusEnabled': numero.formato_marcado == numero.FORMATO_E164}
    if numero.sip_usuario:
        credencial['outboundAuthenticationPlan'] = {'authUsername': numero.sip_usuario,
                                                    'authPassword': numero.sip_password or ''}
    if numero.vapi_credential_id:
        cred = dict(credencial)
        cred.pop('provider')
        _pedir('PATCH', f'/credential/{numero.vapi_credential_id}', json=cred)
    else:
        numero.vapi_credential_id = _pedir('POST', '/credential', json=credencial).json()['id']
    if not numero.vapi_phone_number_id:
        tel = ''.join(ch for ch in numero.numero if ch.isdigit())
        r = _pedir('POST', '/phone-number', json={
            'provider': 'byo-phone-number', 'name': numero.nombre[:40], 'number': tel,
            'numberE164CheckEnabled': False, 'credentialId': numero.vapi_credential_id})
        numero.vapi_phone_number_id = r.json()['id']
    numero.error = ''
    numero.save(update_fields=['vapi_credential_id', 'vapi_phone_number_id', 'error'])


def probar(key):
    """Valida una key listando los números. (ok, mensaje)"""
    try:
        _pedir('GET', '/phone-number', key=key, params={'limit': 1}, timeout=15)
    except ErrorVapi as e:
        if e.status in (401, 403):
            return False, 'La key no es válida (usá la privada, no la pública).'
        return False, str(e)
    return True, 'La key de Vapi funciona.'


def extraer_con_openai(esquema, transcripcion, fecha_iso, motivo, modelo):
    """Extracción de respaldo cuando Vapi no trae los datos. Devuelve dict o None."""
    import json as _json
    key = clave_openai()
    if not key:
        return None
    esquema = _json.loads(_json.dumps(esquema or {'type': 'object', 'properties': {}}))
    esquema.setdefault('properties', {})['_resumen'] = {
        'type': 'string', 'description': 'Resumen de la llamada en 2 o 3 oraciones, en español.'}
    cuerpo = {
        'model': modelo or 'gpt-4.1-mini', 'temperature': 0, 'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': (
                f'Extraé los datos de esta llamada telefónica en español. La llamada fue el {fecha_iso} (UTC; Argentina '
                'es UTC-3). Usá solo lo que dijo la persona; no inventes. Si un dato no aparece devolvé "" (texto), [] '
                '(listas) u omití el campo (números y sí/no). Respondé solo un objeto JSON que cumpla este JSON Schema:\n'
                + _json.dumps(esquema, ensure_ascii=False))},
            {'role': 'user', 'content': f'Transcripción:\n\n{transcripcion[:60000]}\n\nMotivo de fin: {motivo}'},
        ]}
    try:
        r = requests.post('https://api.openai.com/v1/chat/completions', json=cuerpo, timeout=90,
                          headers={'Authorization': f'Bearer {key}'})
        if r.status_code != 200:
            logger.warning('Voz: extracción de respaldo falló (%s)', r.status_code)
            return None
        return _json.loads(r.json()['choices'][0]['message']['content'])
    except (requests.RequestException, ValueError, KeyError, IndexError) as e:
        logger.warning('Voz: extracción de respaldo falló: %s', type(e).__name__)
        return None
