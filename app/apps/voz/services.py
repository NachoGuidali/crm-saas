"""Agente IA de voz: publicar en Vapi, llamar, discador de campañas y aplicar el resultado de cada llamada en el CRM."""
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from core.tenancy import tiene_funcion

from . import asistente as asis
from . import eventos, vapi
from .models import (CAMPOS_BASE, AgenteVoz, CampaniaVoz, ConfigVoz, ContactoCampaniaVoz, LlamadaVoz, NumeroVoz)

logger = logging.getLogger('apps.voz')

FUNCION = 'agente_voz'


def habilitado():
    return tiene_funcion(FUNCION)


# ── Publicar ───────────────────────────────────────────────────────────────

def publicar(agente):
    """Crea o actualiza el asistente en Vapi y, si atiende entrantes, se lo asigna al número. (ok, mensaje)"""
    config = ConfigVoz.get()
    try:
        cuerpo, esquema, prompt = asis.armar_asistente(agente, config)
    except ValueError as e:
        return False, str(e)
    try:
        try:
            nuevo_id = vapi.guardar_asistente(cuerpo, agente.vapi_assistant_id)
        except vapi.ErrorVapi as e:
            if e.status != 404 or not agente.vapi_assistant_id:
                raise
            nuevo_id = vapi.guardar_asistente(cuerpo)  # lo borraron en Vapi: se crea de nuevo
    except vapi.ErrorVapi as e:
        AgenteVoz.objects.filter(pk=agente.pk).update(error_publicacion=str(e))
        return False, str(e)
    agente.vapi_assistant_id, agente.esquema, agente.prompt_publicado = nuevo_id, esquema, prompt
    agente.publicado_at, agente.cambios_sin_publicar, agente.error_publicacion = timezone.now(), False, ''
    AgenteVoz.objects.filter(pk=agente.pk).update(
        vapi_assistant_id=nuevo_id, esquema=esquema, prompt_publicado=prompt, publicado_at=agente.publicado_at,
        cambios_sin_publicar=False, error_publicacion='')
    aviso = ''
    if agente.atiende_entrantes:
        if agente.numero is None or not agente.numero.vapi_phone_number_id:
            aviso = ' Para atender entrantes falta elegir un número registrado en Vapi.'
        else:
            try:
                vapi.asignar_numero(agente.numero.vapi_phone_number_id, nuevo_id, server=asis.servidor(config))
            except vapi.ErrorVapi as e:
                aviso = f' No se pudo asignar el número para entrantes: {e}'
            else:
                aviso = f' Atiende las llamadas que entran al {agente.numero.numero}.'
    return True, 'Publicado en Vapi.' + aviso


def marcar_cambios(agente):
    AgenteVoz.objects.filter(pk=agente.pk).update(cambios_sin_publicar=True)


# ── Llamar ─────────────────────────────────────────────────────────────────

def gasto_hoy():
    hoy = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    return LlamadaVoz.objects.filter(created_at__gte=hoy).aggregate(t=Sum('costo'))['t'] or Decimal('0')


def sin_presupuesto(config=None):
    tope = (config or ConfigVoz.get()).presupuesto_diario
    return bool(tope) and gasto_hoy() >= tope


def motivo_no_puede(agente):
    """Por qué ese agente no puede llamar ahora ('' si puede)."""
    if not habilitado():
        return 'El módulo Agente de voz no está habilitado.'
    if not agente.activo:
        return f'El agente «{agente}» está apagado.'
    if not agente.vapi_assistant_id:
        return f'El agente «{agente}» no está publicado en Vapi.'
    if agente.numero is None or not agente.numero.listo:
        return f'El agente «{agente}» no tiene un número listo para llamar.'
    if sin_presupuesto():
        return 'Se llegó al tope de gasto diario del agente de voz.'
    return ''


class NoSePuedeLlamar(Exception):
    def __init__(self, mensaje, reintentar=False):
        super().__init__(mensaje)
        self.reintentar = reintentar


def llamar(agente, telefono, contacto=None, oportunidad=None, origen='manual', campania_contacto=None, indicaciones=''):
    """Pide la llamada a Vapi. Devuelve la LlamadaVoz (estado 'error' si Vapi la rechazó)."""
    motivo = motivo_no_puede(agente)
    if motivo:
        raise NoSePuedeLlamar(motivo)
    if contacto is not None and contacto.no_contactar and origen != 'prueba':
        raise NoSePuedeLlamar('El contacto está marcado como "no contactar".')
    llamada = LlamadaVoz.objects.create(
        agente=agente, numero=agente.numero, contacto=contacto, oportunidad=oportunidad, telefono=telefono,
        origen=origen, campania_contacto=campania_contacto, objetivo_extra=indicaciones or '')
    metadata = {'llamada_id': llamada.pk}
    if campania_contacto is not None:
        metadata['campania_id'] = campania_contacto.campania_id
    cuerpo = asis.cuerpo_llamada(agente, telefono, contacto, metadata=metadata, indicaciones=indicaciones)
    try:
        r = vapi.crear_llamada(cuerpo)
    except vapi.ErrorVapi as e:
        llamada.estado, llamada.error = LlamadaVoz.ERROR, str(e)
        llamada.save(update_fields=['estado', 'error'])
        if e.status == 429:
            raise NoSePuedeLlamar('Vapi está al límite de llamadas simultáneas: se reintenta enseguida.', reintentar=True)
        return llamada
    llamada.vapi_call_id = r.get('id') or None
    llamada.inicio_at = timezone.now()
    llamada.save(update_fields=['vapi_call_id', 'inicio_at'])
    return llamada


def llamar_desde_automatizacion(op, agente, indicaciones=''):
    """(ok, detalle, reintentar) para el motor de automatizaciones."""
    if agente is None:
        return False, 'Falta elegir el agente de voz.', False
    c = op.contacto
    if not c.telefono or c.telefono_invalido:
        return False, 'El contacto no tiene un teléfono válido.', False
    if LlamadaVoz.objects.filter(contacto=c, estado__in=LlamadaVoz.VIVAS,
                                 created_at__gte=timezone.now() - timedelta(hours=1)).exists():
        return False, 'Ya hay una llamada del agente de voz en curso con este contacto.', False
    try:
        llamada = llamar(agente, c.telefono, contacto=c, oportunidad=op, origen='automatizacion',
                         indicaciones=indicaciones)
    except NoSePuedeLlamar as e:
        return False, str(e), e.reintentar or 'tope de gasto' in str(e)
    if llamada.estado == LlamadaVoz.ERROR:
        return False, f'Vapi no pudo hacer la llamada: {llamada.error[:200]}', False
    return True, f'El agente de voz «{agente}» está llamando (llamada #{llamada.pk}).', False


# ── Campañas ───────────────────────────────────────────────────────────────

def cargar_en_campania(campania, oportunidades, usuario=None):
    """Agrega oportunidades a la campaña (sin repetir teléfonos ni "no contactar"). (cargados, omitidos)"""
    from apps.crm.models import Actividad
    existentes = set(campania.contactos.values_list('telefono', flat=True))
    nuevos, omitidos = [], 0
    for op in oportunidades.select_related('contacto'):
        c = op.contacto
        if not c.puede_recibir_mensajes or c.telefono in existentes:
            omitidos += 1
            continue
        existentes.add(c.telefono)
        nuevos.append(ContactoCampaniaVoz(campania=campania, contacto=c, oportunidad=op, telefono=c.telefono))
    ContactoCampaniaVoz.objects.bulk_create(nuevos, batch_size=500, ignore_conflicts=True)
    Actividad.objects.bulk_create([
        Actividad(contacto=n.contacto, oportunidad=n.oportunidad, tipo=Actividad.TIPO_SISTEMA, usuario=usuario,
                  texto=f'Cargado a la campaña del agente de voz "{campania}"') for n in nuevos], batch_size=500)
    return len(nuevos), omitidos


def discador():
    """Una vuelta del discador (cada minuto, por cliente): llena los cupos de cada campaña activa y en horario."""
    if not habilitado():
        return 0
    cerrar_colgadas()
    config = ConfigVoz.get()
    ahora, total = timezone.now(), 0
    for campania in CampaniaVoz.objects.filter(estado=CampaniaVoz.ACTIVA).select_related('agente__numero'):
        if not campania.en_horario(ahora):
            continue
        if sin_presupuesto(config):
            logger.info('Voz: tope de gasto diario alcanzado, el discador no llama')
            break
        if motivo_no_puede(campania.agente):
            continue
        vivas = LlamadaVoz.objects.filter(campania_contacto__campania=campania, estado__in=LlamadaVoz.VIVAS).count()
        cupo = max(campania.simultaneas - vivas, 0)
        if not cupo:
            continue
        with transaction.atomic():
            tomados = list(
                ContactoCampaniaVoz.objects.select_for_update(skip_locked=True)
                .filter(campania=campania, estado__in=ContactoCampaniaVoz.A_LLAMAR, contacto__no_contactar=False)
                .filter(Q(proximo_intento_at__isnull=True) | Q(proximo_intento_at__lte=ahora))
                .order_by('proximo_intento_at', 'pk')[:cupo])
            ContactoCampaniaVoz.objects.filter(pk__in=[t.pk for t in tomados]).update(estado=ContactoCampaniaVoz.EN_CURSO)
        for cc in tomados:
            cc.contacto.refresh_from_db()
            try:
                llamada = llamar(campania.agente, cc.telefono, contacto=cc.contacto, oportunidad=cc.oportunidad,
                                 origen='campania', campania_contacto=cc)
            except NoSePuedeLlamar as e:
                # 429 de Vapi u otra traba momentánea: no cuenta como intento
                ContactoCampaniaVoz.objects.filter(pk=cc.pk).update(
                    estado=ContactoCampaniaVoz.REINTENTAR, proximo_intento_at=timezone.now() + timedelta(minutes=2),
                    ultimo_resultado=str(e)[:40])
                if not e.reintentar:
                    break
                continue
            cc.intentos += 1
            if llamada.estado == LlamadaVoz.ERROR:
                _reprogramar(cc, campania, 'error')
            else:
                ContactoCampaniaVoz.objects.filter(pk=cc.pk).update(intentos=cc.intentos)
                total += 1
        _quizas_finalizar(campania)
    return total


def _reprogramar(cc, campania, resultado):
    if cc.intentos >= campania.max_intentos:
        cc.estado, cc.proximo_intento_at = ContactoCampaniaVoz.AGOTADO, None
    else:
        cc.estado = ContactoCampaniaVoz.REINTENTAR
        cc.proximo_intento_at = timezone.now() + timedelta(minutes=campania.minutos_entre_intentos)
    cc.ultimo_resultado = resultado
    cc.save(update_fields=['estado', 'proximo_intento_at', 'ultimo_resultado', 'intentos'])


def _quizas_finalizar(campania):
    pendientes = campania.contactos.filter(estado__in=ContactoCampaniaVoz.A_LLAMAR + (ContactoCampaniaVoz.EN_CURSO,))
    if campania.contactos.exists() and not pendientes.exists():
        CampaniaVoz.objects.filter(pk=campania.pk).update(estado=CampaniaVoz.FINALIZADA)


def cerrar_colgadas():
    """Llamadas que nunca mandaron su fin (evento perdido): se cierran y el contacto vuelve a la cola."""
    limite = timezone.now() - timedelta(minutes=30)
    for ll in LlamadaVoz.objects.filter(estado__in=LlamadaVoz.VIVAS, created_at__lt=limite).select_related(
            'campania_contacto__campania', 'agente'):
        maximo = timedelta(seconds=(ll.agente.max_duracion_seg if ll.agente else 600) + 900)
        if ll.created_at > timezone.now() - maximo:
            continue
        ll.estado, ll.error = LlamadaVoz.ERROR, 'No llegó el fin de la llamada desde Vapi.'
        ll.save(update_fields=['estado', 'error'])
        cc = ll.campania_contacto
        if cc is not None and cc.estado == ContactoCampaniaVoz.EN_CURSO:
            _reprogramar(cc, cc.campania, 'sin_evento')


# ── Eventos de Vapi ────────────────────────────────────────────────────────

def _buscar_llamada(ev):
    llamada = None
    if ev.get('vapi_call_id'):
        llamada = LlamadaVoz.objects.filter(vapi_call_id=ev['vapi_call_id']).first()
    if llamada is None and str(ev.get('llamada_id') or '').isdigit():
        llamada = LlamadaVoz.objects.filter(pk=int(ev['llamada_id'])).first()
        if llamada is not None and not llamada.vapi_call_id and ev.get('vapi_call_id'):
            llamada.vapi_call_id = ev['vapi_call_id']
            llamada.save(update_fields=['vapi_call_id'])
    if llamada is None and ev.get('direccion') == 'entrante' and ev.get('vapi_call_id'):
        agente = (AgenteVoz.objects.filter(vapi_assistant_id=ev['assistant_id']).first() if ev.get('assistant_id')
                  else None)
        numero = NumeroVoz.objects.filter(vapi_phone_number_id=ev.get('phone_number_id')).first() \
            if ev.get('phone_number_id') else None
        if agente is None and numero is not None:
            agente = numero.agentes.filter(atiende_entrantes=True).first()
        if agente is None:
            return None  # una entrante de otro asistente de la misma cuenta de Vapi
        llamada, _ = LlamadaVoz.objects.get_or_create(
            vapi_call_id=ev['vapi_call_id'],
            defaults={'agente': agente, 'numero': numero or agente.numero, 'direccion': 'entrante',
                      'origen': 'entrante', 'telefono': ev.get('telefono') or '', 'inicio_at': timezone.now()})
    return llamada


def procesar_evento(body):
    """Procesa un evento de Vapi. Devuelve la LlamadaVoz o None."""
    ev = eventos.normalizar(body)
    if ev is None:
        return None
    with transaction.atomic():
        llamada = _buscar_llamada(ev)
        if llamada is None:
            return None
        llamada = LlamadaVoz.objects.select_for_update().get(pk=llamada.pk)
        if ev['tipo'] == 'estado':
            if llamada.estado in LlamadaVoz.VIVAS:
                llamada.estado = ev['estado']
                llamada.save(update_fields=['estado'])
            return llamada
        if llamada.procesada:
            return llamada  # el fin llegó dos veces
        _guardar_fin(llamada, ev)
    aplicar_resultado(llamada)
    return llamada


def _guardar_fin(llamada, ev):
    datos = ev['datos']
    if ev['hablo'] and not datos and llamada.agente is not None:
        config = ConfigVoz.get()
        extra = vapi.extraer_con_openai(llamada.agente.esquema, ev['transcripcion'],
                                        (ev['inicio_at'] or timezone.now()).isoformat(), ev['motivo_fin'],
                                        config.modelo_extraccion)
        if extra:
            ev['resumen'] = ev['resumen'] or str(extra.pop('_resumen', '') or '')
            extra.pop('_resumen', None)
            datos = eventos.corregir_volver(extra, ev['fin_at'] or ev['inicio_at'])
            ev['extraccion_origen'] = 'openai'
    llamada.estado = LlamadaVoz.FINALIZADA
    llamada.resultado_tecnico = ev['resultado_tecnico']
    resultado = str(datos.get('_resultado') or '')
    if ev['resultado_tecnico'] in ('buzon', 'ocupado', 'no_contesta', 'error', 'sin_conversacion'):
        resultado = 'buzon' if ev['resultado_tecnico'] == 'buzon' else ''
    llamada.resultado = resultado if resultado in dict(LlamadaVoz._meta.get_field('resultado').choices) else ''
    llamada.motivo_fin = ev['motivo_fin']
    llamada.inicio_at = ev['inicio_at'] or llamada.inicio_at
    llamada.fin_at = ev['fin_at'] or timezone.now()
    llamada.duracion_seg = ev['duracion_seg'] or 0
    try:
        llamada.costo = Decimal(str(ev['costo'])) if ev['costo'] is not None else Decimal('0')
    except InvalidOperation:
        llamada.costo = Decimal('0')
    llamada.grabacion_url = (ev['grabacion_url'] or '')[:1000]
    llamada.transcripcion = ev['transcripcion'] or ''
    llamada.mensajes = ev['mensajes']
    llamada.resumen = ev['resumen'] or ''
    llamada.datos = datos
    llamada.extraccion_origen = ev['extraccion_origen']
    llamada.sentimiento = str(datos.get('_sentimiento') or '')[:10]
    llamada.pidio_no_llamar = datos.get('_pidio_no_llamar') is True
    llamada.volver_a_llamar_at = _fecha_volver(datos)
    if not llamada.telefono:
        llamada.telefono = ev.get('telefono') or ''
    llamada.save()


def _fecha_volver(datos):
    iso = str(datos.get('_volver_a_llamar_iso') or '')
    if not iso:
        return None
    try:
        f = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    except ValueError:
        return None
    if timezone.is_naive(f):
        f = timezone.make_aware(f)
    return f if f > timezone.now() else None


# ── Resultado en el CRM ────────────────────────────────────────────────────

TEXTO_RESULTADO = {
    'completada': 'completó el guion', 'interesado': 'está interesado', 'parcial': 'quedó a mitad',
    'no_interesado': 'no le interesa', 'volver_a_llamar': 'pidió que lo llamen en otro momento',
    'numero_equivocado': 'número equivocado', 'buzon': 'atendió el contestador', 'ocupado': 'ocupado',
    'no_contesta': 'no contestó', 'sin_conversacion': 'atendió pero no habló', 'error': 'la llamada falló',
}


def clave_resultado(llamada):
    return llamada.resultado or llamada.resultado_tecnico or 'parcial'


def aplicar_resultado(llamada):
    """Lleva el resultado de la llamada al CRM: contacto, datos, actividad, etapa, campaña y automatizaciones."""
    from apps.crm import services as crm
    from apps.crm.models import Actividad, Oportunidad
    agente = llamada.agente
    contacto, op = llamada.contacto, llamada.oportunidad
    clave = clave_resultado(llamada)
    if llamada.origen == 'prueba':  # las pruebas no tocan contactos, etapas ni campañas
        llamada.procesada = True
        llamada.save(update_fields=['procesada'])
        return llamada
    hablo = not llamada.resultado_tecnico

    # Entrantes: se busca (o se crea) el contacto por el teléfono
    if contacto is None and llamada.telefono:
        contacto = crm.buscar_contacto(llamada.telefono)
        nombre = str(llamada.datos.get('_nombre') or '').strip()
        if contacto is None and agente is not None and agente.embudo_id and hablo:
            try:
                res = crm.ingresar_prospecto({'nombre': nombre, 'telefono': llamada.telefono}, agente.embudo,
                                             Oportunidad.ORIGEN_LLAMADA_ENTRANTE, fuente=f'Agente de voz {agente}')
                contacto, op = res.contacto, res.oportunidad
            except Exception as e:  # noqa: BLE001 - un dato raro no puede trabar el registro de la llamada
                logger.warning('Voz: no se pudo crear el contacto de una entrante: %s', e)
        elif contacto is not None and nombre and contacto.nombre in ('', contacto.telefono):
            contacto.nombre = nombre[:200]
            contacto.save(update_fields=['nombre', 'updated_at'])
    if contacto is not None and op is None:
        op = (crm.oportunidad_activa_de(contacto, agente.embudo) if agente and agente.embudo_id else None) \
            or crm.oportunidad_activa_de(contacto)

    if contacto is not None and agente is not None and hablo:
        _guardar_en_contacto(contacto, agente, llamada.datos)
    if contacto is not None and llamada.pidio_no_llamar and (agente is None or agente.marcar_no_contactar):
        contacto.no_contactar = True
        contacto.save(update_fields=['no_contactar', 'no_contactar_desde', 'updated_at'])

    if contacto is not None:
        dur = f'{llamada.duracion_seg // 60}:{llamada.duracion_seg % 60:02d}' if llamada.duracion_seg else ''
        partes = [f'Agente de voz «{agente or "?"}» · {llamada.get_direccion_display().lower()}'
                  + (f' ({dur})' if dur else '') + f': {TEXTO_RESULTADO.get(clave, clave)}.']
        if llamada.resumen:
            partes.append(llamada.resumen)
        if llamada.volver_a_llamar_at:
            partes.append('Volver a llamar: ' + timezone.localtime(llamada.volver_a_llamar_at).strftime('%d/%m %H:%M'))
        if llamada.pidio_no_llamar:
            partes.append('Pidió que no lo llamen más.')
        Actividad.objects.create(contacto=contacto, oportunidad=op, tipo=Actividad.TIPO_LLAMADA,
                                 texto='\n'.join(partes)[:4000],
                                 datos={'voz_llamada': llamada.pk, 'resultado': clave,
                                        'voz_grabacion': llamada.grabacion_url})

    if op is not None and llamada.direccion == 'saliente' and llamada.origen != 'prueba':
        res = {'buzon': 'buzon', 'ocupado': 'ocupado', 'no_contesta': 'sin_respuesta', 'sin_conversacion': 'sin_respuesta',
               'error': 'sin_respuesta', 'numero_equivocado': 'numero_erroneo'}.get(clave, 'contactado')
        try:
            crm.registrar_intento(op, None, canal='agente de voz', resultado=res, crear_actividad=False)
        except Exception as e:  # noqa: BLE001
            logger.warning('Voz: no se pudo registrar el intento en %s: %s', op.pk, e)
    if op is not None and agente is not None and op.activa:
        etapa = agente.etapa_para(clave)
        if etapa is not None and etapa.pk != op.etapa_id:
            try:
                crm.mover_etapa(op, etapa, tipificacion=agente.tipificacion_cierre if etapa.tipo != 'normal' else None,
                                nota=f'Agente de voz: {TEXTO_RESULTADO.get(clave, clave)}', automatico=True)
            except Exception as e:  # noqa: BLE001
                logger.warning('Voz: no se pudo mover %s a %s: %s', op.pk, etapa, e)

    _actualizar_campania(llamada, clave)
    llamada.contacto, llamada.oportunidad, llamada.procesada = contacto, op, True
    llamada.save(update_fields=['contacto', 'oportunidad', 'procesada'])
    if op is not None and llamada.origen != 'prueba':
        from apps.automatizaciones.services import evento_externo
        op.refresh_from_db()
        evento_externo(op, f'voz_{clave}')
        if clave != 'error' and llamada.resultado_tecnico:
            evento_externo(op, 'voz_no_atendio')
    return llamada


def _actualizar_campania(llamada, clave):
    cc = llamada.campania_contacto
    if cc is None:
        return
    cc.refresh_from_db()
    campania = cc.campania
    if llamada.pidio_no_llamar or clave == 'numero_equivocado':
        cc.estado = ContactoCampaniaVoz.DESCARTADO
        cc.proximo_intento_at = None
    elif clave == 'volver_a_llamar':
        cc.estado = ContactoCampaniaVoz.PROGRAMADO
        cc.proximo_intento_at = llamada.volver_a_llamar_at or timezone.now() + timedelta(
            minutes=campania.minutos_entre_intentos)
        cc.intentos = max(cc.intentos - 1, 0)  # pidió que lo llamen: no gasta un intento
    elif clave in ('completada', 'interesado', 'no_interesado'):
        cc.estado, cc.proximo_intento_at = ContactoCampaniaVoz.TERMINADO, None
    else:  # contestador, no contesta, ocupado, parcial, error
        if cc.intentos >= campania.max_intentos:
            cc.estado, cc.proximo_intento_at = ContactoCampaniaVoz.AGOTADO, None
        else:
            cc.estado = ContactoCampaniaVoz.REINTENTAR
            cc.proximo_intento_at = timezone.now() + timedelta(minutes=campania.minutos_entre_intentos)
    cc.ultimo_resultado = clave
    cc.save(update_fields=['estado', 'proximo_intento_at', 'intentos', 'ultimo_resultado'])
    _quizas_finalizar(campania)


def _a_valor(tipo_campo, valor):
    if isinstance(valor, list):
        return ', '.join(str(v) for v in valor)
    if isinstance(valor, bool):
        return valor if tipo_campo == 'sino' else ('Sí' if valor else 'No')
    return valor


def _guardar_en_contacto(contacto, agente, datos):
    """Las respuestas de las preguntas con "Guardar en" se copian al contacto (sin pisar con vacíos)."""
    from apps.crm.models import CampoPersonalizado
    base = dict(CAMPOS_BASE)
    campos = {c.slug: c for c in CampoPersonalizado.objects.filter(activo=True)}
    cambios, extra, slugs = [], {}, set()
    antes = dict(contacto.datos_extra or {})
    for q in agente.preguntas.exclude(guardar_en=''):
        valor = datos.get(q.campo)
        if valor in (None, '', []):
            continue
        destino = q.guardar_en
        if destino in base:
            v = str(_a_valor('texto', valor)).strip()
            if destino == 'fecha_nacimiento':
                try:
                    v = date.fromisoformat(v[:10])
                except ValueError:
                    continue
            elif destino == 'dni':
                v = ''.join(ch for ch in v if ch.isdigit())[:12]
            elif destino == 'email':
                v = v.lower()[:254]
            if v and getattr(contacto, destino) != v:
                setattr(contacto, destino, v)
                cambios.append(destino)
        elif destino in campos and campos[destino].tipo != 'archivo':
            v = _a_valor(campos[destino].tipo, valor)
            if antes.get(destino) != v:
                extra[destino] = v
                slugs.add(destino)
    if extra:
        contacto.datos_extra = {**antes, **extra}
        cambios.append('datos_extra')
    if cambios:
        contacto.save(update_fields=list(dict.fromkeys(cambios + ['updated_at'])))
    if slugs:
        from apps.automatizaciones.services import campos_cambiaron
        try:
            campos_cambiaron(contacto, slugs)
        except Exception as e:  # noqa: BLE001
            logger.warning('Voz: automatizaciones de campos: %s', e)
