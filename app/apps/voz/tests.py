from datetime import datetime, time, timedelta, timezone as dt_tz
from decimal import Decimal
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.testing import TestCase
from apps.users.models import User

from . import asistente as asis
from . import eventos, services
from .models import (AgenteVoz, CampaniaVoz, ConfigVoz, ContactoCampaniaVoz, LlamadaVoz, NumeroVoz, PreguntaVoz)


def _habilitar(si=True):
    connection.tenant.funciones_extra = ['agente_voz'] if si else []
    connection.tenant.save(update_fields=['funciones_extra'])


def fin_de_llamada(call_id, llamada_id=None, datos=None, motivo='customer-ended-call', hablo=True, tipo='outboundPhoneCall',
                   telefono='+5491155550000', assistant_id='asst_1', costo=0.12, phone_id='pn_1'):
    mensajes = [{'role': 'bot', 'message': 'Hola, ¿hablo con Ana?', 'secondsFromStart': 1.2}]
    if hablo:
        mensajes.append({'role': 'user', 'message': 'Sí, soy yo', 'secondsFromStart': 3.0})
    return {'message': {
        'type': 'end-of-call-report', 'endedReason': motivo, 'cost': costo,
        'startedAt': (timezone.now() - timedelta(seconds=125)).isoformat(), 'endedAt': timezone.now().isoformat(),
        'artifact': {'messages': mensajes, 'transcript': 'AI: Hola\nUser: Sí', 'recordingUrl': 'https://storage.vapi.ai/x.wav'},
        'analysis': {'summary': 'Ana respondió todo.', 'structuredData': datos or {}},
        'call': {'id': call_id, 'type': tipo, 'assistantId': assistant_id, 'phoneNumberId': phone_id,
                 'customer': {'number': telefono},
                 'assistantOverrides': {'metadata': {'llamada_id': llamada_id} if llamada_id else {}}},
    }}


class VozBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        from apps.crm.models import CampoPersonalizado, Embudo
        call_command('setup_inicial', '--sin-admin', verbosity=0)
        cls.embudo = Embudo.objects.get()
        cls.etapas = list(cls.embudo.etapas.filter(tipo='normal').order_by('orden'))
        cls.admin = User.objects.create_superuser('root', 'r@x.com', 'x', rol=User.ROL_ADMIN)
        cls.edad = CampoPersonalizado.objects.create(nombre='Edad', tipo='numero')

    def setUp(self):
        super().setUp()
        _habilitar()
        self.numero = NumeroVoz.objects.create(nombre='Ventas', numero='+54 11 5555-0000', vapi_phone_number_id='pn_1')
        self.agente = AgenteVoz.objects.create(
            nombre='Ventas', nombre_bot='Sofía', empresa='RAS', voz_id='voz1', numero=self.numero, embudo=self.embudo,
            vapi_assistant_id='asst_1', objetivo='Ofrecer el plan y ver si le interesa.',
            etapas_resultado={'interesado': self.etapas[-1].pk})
        PreguntaVoz.objects.create(agente=self.agente, orden=1, campo='le_interesa', texto='¿Le interesa el plan?',
                                   tipo='si_no')
        PreguntaVoz.objects.create(agente=self.agente, orden=2, campo='edad', texto='¿Cuántos años tenés?',
                                   tipo='numero', guardar_en=self.edad.slug, cond_campo='le_interesa', cond_op='=',
                                   cond_valor='sí')
        PreguntaVoz.objects.create(agente=self.agente, orden=3, campo='mail', texto='¿Me pasás tu email?', tipo='email',
                                   guardar_en='email')
        self.web = Client()
        self.web.force_login(self.admin)
        patcher = mock.patch('django.conf.settings.VAPI_API_KEY', 'vapi-test')
        patcher.start()
        self.addCleanup(patcher.stop)

    def op(self, tel='+5491155550000', nombre='Ana Pérez'):
        from apps.crm.services import ingresar_prospecto
        return ingresar_prospecto({'nombre': nombre, 'telefono': tel}, self.embudo, 'manual', asignar=False,
                                  disparar_automatizaciones=False).oportunidad


class AsistenteTests(VozBase):
    def test_arma_prompt_guion_y_esquema(self):
        cuerpo, esquema, prompt = asis.armar_asistente(self.agente, ConfigVoz.get())
        self.assertIn('Sos Sofía, asesora de RAS', prompt)
        self.assertIn('P2. [campo: edad] Espera un número', prompt)
        self.assertIn('Solo si la respuesta de «le_interesa» es «sí»', prompt)
        self.assertIn('Es una llamada comercial', prompt)
        self.assertEqual(esquema['properties']['le_interesa']['type'], 'boolean')
        self.assertIn('interesado', esquema['properties']['_resultado']['enum'])
        self.assertEqual(cuerpo['analysisPlan']['structuredDataPlan']['schema'], esquema)
        self.assertTrue(cuerpo['server']['url'].endswith(f'/voz/vapi/{ConfigVoz.get().webhook_token}/'))
        self.assertEqual(cuerpo['serverMessages'], ['status-update', 'end-of-call-report'])
        self.assertEqual(cuerpo['voice']['voiceId'], 'voz1')

    def test_config_avanzada_se_fusiona_y_null_borra(self):
        self.agente.config_avanzada = {'backgroundSound': None, 'model': {'maxTokens': 500}}
        cuerpo, _, _ = asis.armar_asistente(self.agente, ConfigVoz.get())
        self.assertNotIn('backgroundSound', cuerpo)
        self.assertEqual(cuerpo['model']['maxTokens'], 500)
        self.assertEqual(cuerpo['model']['provider'], 'openai')

    def test_sin_voz_no_publica(self):
        self.agente.voz_id = ''
        ok, msg = services.publicar(self.agente)
        self.assertFalse(ok)
        self.assertIn('voz', msg)

    def test_liquid_del_usuario_no_rompe(self):
        self.assertEqual(asis.limpio('{% raw %}hola'), '{ % raw % }hola')
        ok = '{% if email != blank %}tu mail{% endif %}'
        self.assertEqual(asis.limpio(ok), ok)
        self.assertEqual(asis.limpio('{% if email != blank %}sin cierre'), '{ % if email != blank % }sin cierre')

    def test_plantilla(self):
        v = {'nombre': 'Ana', 'n': '1', 'vacio': ''}
        self.assertEqual(asis.plantilla('Hola {{nombre}}[[ ({{vacio}})]], {n|hijo|hijos}.', v), 'Hola Ana, hijo.')

    def test_marcado_segun_numero(self):
        self.assertEqual(asis.marcar(self.numero, '+5491155550000'), '+5491155550000')
        self.numero.formato_marcado = 'nacional'
        self.assertEqual(asis.marcar(self.numero, '+5491155550000'), '01155550000')
        self.numero.formato_marcado = 'sin_mas'
        self.assertEqual(asis.marcar(self.numero, '+5491155550000'), '5491155550000')

    def test_cuerpo_de_llamada_con_datos_del_contacto(self):
        op = self.op()
        c = op.contacto
        c.datos_extra = {self.edad.slug: 40}
        c.save()
        cuerpo = asis.cuerpo_llamada(self.agente, c.telefono, c, metadata={'llamada_id': 9}, indicaciones='Recordale la promo')
        vv = cuerpo['assistantOverrides']['variableValues']
        self.assertEqual(cuerpo['assistantId'], 'asst_1')
        self.assertEqual(cuerpo['phoneNumberId'], 'pn_1')
        self.assertEqual(vv['saludo_apertura'], '¡Hola, Ana! Te habla Sofía, de RAS. ¿Cómo estás?')
        self.assertIn('Edad: 40', vv['datos_contacto'].replace('edad', 'Edad'))
        self.assertEqual(vv['indicaciones'], 'Recordale la promo')
        self.assertEqual(cuerpo['assistantOverrides']['metadata']['llamada_id'], 9)
        self.assertEqual(cuerpo['assistantOverrides']['firstMessageMode'], 'assistant-waits-for-user')


class EventosTests(TestCase):
    def test_volver_a_llamar_manana(self):
        ref = datetime(2026, 12, 10, 18, 0, tzinfo=dt_tz.utc)  # jueves 15:00 en Argentina
        d = eventos.corregir_volver({'_resultado': 'parcial', '_volver_a_llamar_cuando': 'mañana a las 10 y media'}, ref)
        self.assertEqual(d['_volver_a_llamar_iso'], '2026-12-11T10:30:00-03:00')
        self.assertEqual(d['_resultado'], 'volver_a_llamar')

    def test_volver_a_llamar_dia_de_semana_sin_hora(self):
        ref = datetime(2026, 12, 10, 18, 0, tzinfo=dt_tz.utc)  # jueves
        d = eventos.corregir_volver({'_volver_a_llamar_cuando': 'el lunes'}, ref)
        self.assertEqual(d['_volver_a_llamar_iso'], '2026-12-14T10:00:00-03:00')

    def test_volver_a_llamar_hoy_a_la_tarde(self):
        ref = datetime(2026, 12, 10, 13, 0, tzinfo=dt_tz.utc)
        d = eventos.corregir_volver({'_volver_a_llamar_cuando': 'hoy a las 5 de la tarde'}, ref)
        self.assertEqual(d['_volver_a_llamar_iso'], '2026-12-10T17:00:00-03:00')

    def test_normaliza_contestador(self):
        ev = eventos.normalizar(fin_de_llamada('c1', motivo='voicemail', hablo=False))
        self.assertEqual(ev['resultado_tecnico'], 'buzon')
        self.assertEqual(ev['duracion_seg'], 125)
        self.assertEqual(ev['grabacion_url'], 'https://storage.vapi.ai/x.wav')

    def test_normaliza_no_contesta_y_estado(self):
        self.assertEqual(eventos.normalizar(fin_de_llamada('c1', motivo='customer-did-not-answer', hablo=False))
                         ['resultado_tecnico'], 'no_contesta')
        ev = eventos.normalizar({'message': {'type': 'status-update', 'status': 'ringing', 'call': {'id': 'c1'}}})
        self.assertEqual(ev['estado'], 'sonando')
        self.assertIsNone(eventos.normalizar({'message': {'type': 'transcript'}}))


class FlujoTests(VozBase):
    def campania(self, **kw):
        c = CampaniaVoz.objects.create(nombre='Base dic', agente=self.agente, estado='activa', hora_desde=time(0, 0),
                                       hora_hasta=time(23, 59), dias=[0, 1, 2, 3, 4, 5, 6], max_intentos=2, **kw)
        return c

    def discar(self, ids=('call_1',)):
        respuestas = [{'id': i, 'status': 'queued'} for i in ids]
        with mock.patch('apps.voz.vapi.crear_llamada', side_effect=respuestas) as m:
            n = services.discador()
        return n, m

    def test_campania_llama_y_aplica_el_resultado(self):
        op = self.op()
        c = self.campania()
        n, omitidos = services.cargar_en_campania(c, type(op).objects.filter(pk=op.pk))
        self.assertEqual((n, omitidos), (1, 0))
        llamadas, m = self.discar()
        self.assertEqual(llamadas, 1)
        cuerpo = m.call_args[0][0]
        self.assertEqual(cuerpo['customer']['number'], '+5491155550000')
        ll = LlamadaVoz.objects.get()
        self.assertEqual(ll.vapi_call_id, 'call_1')
        cc = ContactoCampaniaVoz.objects.get()
        self.assertEqual((cc.estado, cc.intentos), ('en_curso', 1))

        services.procesar_evento({'message': {'type': 'status-update', 'status': 'in-progress', 'call': {'id': 'call_1'}}})
        self.assertEqual(LlamadaVoz.objects.get().estado, 'en_curso')
        datos = {'le_interesa': True, 'edad': 41, 'mail': 'ANA@MAIL.COM', '_resultado': 'interesado',
                 '_pidio_no_llamar': False, '_sentimiento': 'positivo'}
        with self.captureOnCommitCallbacks(execute=True):
            services.procesar_evento(fin_de_llamada('call_1', datos=datos))
        ll.refresh_from_db()
        self.assertEqual((ll.estado, ll.resultado, ll.duracion_seg), ('finalizada', 'interesado', 125))
        self.assertEqual(ll.costo, Decimal('0.1200'))
        self.assertTrue(ll.procesada)
        op.refresh_from_db()
        contacto = op.contacto
        self.assertEqual(contacto.datos_extra[self.edad.slug], 41)
        self.assertEqual(contacto.email, 'ana@mail.com')
        self.assertEqual(op.etapa_id, self.etapas[-1].pk)
        act = contacto.actividades.filter(tipo='llamada').first()
        self.assertIn('está interesado', act.texto)
        self.assertIn('Ana respondió todo.', act.texto)
        self.assertEqual(act.datos['voz_grabacion'], 'https://storage.vapi.ai/x.wav')
        cc.refresh_from_db()
        self.assertEqual(cc.estado, 'terminado')
        self.assertEqual(CampaniaVoz.objects.get().estado, 'finalizada')
        # El fin repetido no se aplica dos veces
        services.procesar_evento(fin_de_llamada('call_1', datos=datos))
        self.assertEqual(contacto.actividades.filter(tipo='llamada').count(), 1)

    def test_no_contesta_reintenta_y_despues_se_agota(self):
        op = self.op()
        c = self.campania(minutos_entre_intentos=0)
        services.cargar_en_campania(c, type(op).objects.filter(pk=op.pk))
        self.discar(('a1',))
        services.procesar_evento(fin_de_llamada('a1', motivo='customer-did-not-answer', hablo=False))
        cc = ContactoCampaniaVoz.objects.get()
        self.assertEqual((cc.estado, cc.intentos), ('reintentar', 1))
        self.assertEqual(LlamadaVoz.objects.get(vapi_call_id='a1').resultado_display, 'No contesta')
        self.discar(('a2',))
        services.procesar_evento(fin_de_llamada('a2', motivo='voicemail', hablo=False))
        cc.refresh_from_db()
        self.assertEqual((cc.estado, cc.intentos), ('agotado', 2))
        op.refresh_from_db()
        self.assertEqual(op.intentos_contacto, 2)

    def test_pide_que_lo_llamen_otro_dia(self):
        op = self.op()
        c = self.campania()
        services.cargar_en_campania(c, type(op).objects.filter(pk=op.pk))
        self.discar(('b1',))
        manana = (timezone.localtime() + timedelta(days=1)).date().isoformat()
        services.procesar_evento(fin_de_llamada('b1', datos={
            '_resultado': 'volver_a_llamar', '_volver_a_llamar_cuando': 'mañana a las 11',
            '_volver_a_llamar_iso': f'{manana}T11:00:00-03:00', '_pidio_no_llamar': False}))
        cc = ContactoCampaniaVoz.objects.get()
        self.assertEqual((cc.estado, cc.intentos), ('programado', 0))
        self.assertEqual(timezone.localtime(cc.proximo_intento_at).hour, 11)

    def test_pide_no_llamar(self):
        op = self.op()
        c = self.campania()
        services.cargar_en_campania(c, type(op).objects.filter(pk=op.pk))
        self.discar(('d1',))
        services.procesar_evento(fin_de_llamada('d1', datos={'_resultado': 'no_interesado', '_pidio_no_llamar': True}))
        op.contacto.refresh_from_db()
        self.assertTrue(op.contacto.no_contactar)
        self.assertEqual(ContactoCampaniaVoz.objects.get().estado, 'descartado')

    def test_fuera_de_horario_o_sin_presupuesto_no_llama(self):
        op = self.op()
        c = self.campania()
        services.cargar_en_campania(c, type(op).objects.filter(pk=op.pk))
        config = ConfigVoz.get()
        config.presupuesto_diario = Decimal('1')
        config.save()
        LlamadaVoz.objects.create(agente=self.agente, telefono='x', costo=Decimal('1.5'), estado='finalizada')
        n, m = self.discar()
        self.assertEqual(n, 0)
        m.assert_not_called()

    def test_429_de_vapi_no_gasta_intento(self):
        from .vapi import ErrorVapi
        op = self.op()
        c = self.campania()
        services.cargar_en_campania(c, type(op).objects.filter(pk=op.pk))
        with mock.patch('apps.voz.vapi.crear_llamada', side_effect=ErrorVapi('límite', status=429)):
            services.discador()
        cc = ContactoCampaniaVoz.objects.get()
        self.assertEqual((cc.estado, cc.intentos), ('reintentar', 0))

    def test_entrante_de_un_desconocido_crea_el_lead(self):
        self.agente.atiende_entrantes = True
        self.agente.save()
        services.procesar_evento(fin_de_llamada('in1', tipo='inboundPhoneCall', telefono='+5491166667777', datos={
            '_resultado': 'interesado', '_nombre': 'Juan Gómez', '_pidio_no_llamar': False, 'le_interesa': True}))
        ll = LlamadaVoz.objects.get(vapi_call_id='in1')
        self.assertEqual((ll.direccion, ll.origen), ('entrante', 'entrante'))
        self.assertEqual(ll.contacto.nombre, 'Juan Gómez')
        self.assertEqual(ll.oportunidad.embudo, self.embudo)
        self.assertEqual(ll.oportunidad.origen, 'llamada_entrante')

    def test_prueba_no_toca_el_crm(self):
        op = self.op()
        with mock.patch('apps.voz.vapi.crear_llamada', return_value={'id': 'p1'}):
            services.llamar(self.agente, op.contacto.telefono, origen='prueba')
        services.procesar_evento(fin_de_llamada('p1', datos={'_resultado': 'no_interesado', '_pidio_no_llamar': True}))
        op.contacto.refresh_from_db()
        self.assertFalse(op.contacto.no_contactar)
        self.assertFalse(op.contacto.actividades.filter(tipo='llamada').exists())
        self.assertTrue(LlamadaVoz.objects.get(vapi_call_id='p1').procesada)

    def test_extraccion_de_respaldo_si_vapi_no_trae_datos(self):
        op = self.op()
        with mock.patch('apps.voz.vapi.crear_llamada', return_value={'id': 'r1'}):
            services.llamar(self.agente, op.contacto.telefono, contacto=op.contacto, oportunidad=op)
        extra = {'_resultado': 'completada', 'edad': 30, '_resumen': 'Charla corta.', '_pidio_no_llamar': False}
        with mock.patch('apps.voz.vapi.extraer_con_openai', return_value=extra):
            services.procesar_evento(fin_de_llamada('r1', datos={}))
        ll = LlamadaVoz.objects.get(vapi_call_id='r1')
        self.assertEqual((ll.resultado, ll.extraccion_origen, ll.resumen), ('completada', 'openai', 'Ana respondió todo.'))
        op.contacto.refresh_from_db()
        self.assertEqual(op.contacto.datos_extra[self.edad.slug], 30)

    def test_publicar_y_asignar_numero_para_entrantes(self):
        self.agente.vapi_assistant_id = ''
        self.agente.atiende_entrantes = True
        self.agente.save()
        with mock.patch('apps.voz.vapi.guardar_asistente', return_value='asst_nuevo') as g, \
                mock.patch('apps.voz.vapi.asignar_numero') as asignar:
            ok, msg = services.publicar(self.agente)
        self.assertTrue(ok, msg)
        self.assertEqual(g.call_args[0][1], '')
        asignar.assert_called_once()
        self.assertEqual(asignar.call_args[0][:2], ('pn_1', 'asst_nuevo'))
        self.agente.refresh_from_db()
        self.assertEqual(self.agente.vapi_assistant_id, 'asst_nuevo')
        self.assertFalse(self.agente.cambios_sin_publicar)
        self.assertIn('le_interesa', self.agente.esquema['properties'])

    def test_automatizacion_hace_llamar_al_agente(self):
        from apps.automatizaciones.models import AccionEtapa, EjecucionAccion
        from apps.automatizaciones.services import ejecutar
        op = self.op()
        accion = AccionEtapa.objects.create(embudo=self.embudo, etapa=op.etapa, nombre='Llamada IA',
                                            tipo=AccionEtapa.TIPO_AGENTE_VOZ, agente_voz=self.agente,
                                            texto='Preguntá si recibió el folleto', solo_en_horario=False)
        ejec = EjecucionAccion.objects.create(accion=accion, oportunidad=op, programada_para=timezone.now())
        with mock.patch('apps.voz.vapi.crear_llamada', return_value={'id': 'auto1'}) as m:
            self.assertEqual(ejecutar(ejec.pk), 'ejecutada')
        vv = m.call_args[0][0]['assistantOverrides']['variableValues']
        self.assertEqual(vv['indicaciones'], 'Preguntá si recibió el folleto')
        ll = LlamadaVoz.objects.get(vapi_call_id='auto1')
        self.assertEqual((ll.origen, ll.oportunidad_id), ('automatizacion', op.pk))

    def test_resultado_dispara_evento_externo(self):
        op = self.op()
        with mock.patch('apps.voz.vapi.crear_llamada', return_value={'id': 'e1'}):
            services.llamar(self.agente, op.contacto.telefono, contacto=op.contacto, oportunidad=op)
        with mock.patch('apps.automatizaciones.services.evento_externo') as ev:
            services.procesar_evento(fin_de_llamada('e1', motivo='customer-busy', hablo=False))
        self.assertEqual([c.args[1] for c in ev.call_args_list], ['voz_ocupado', 'voz_no_atendio'])


class VistasTests(VozBase):
    def test_pantallas_cargan(self):
        c = CampaniaVoz.objects.create(nombre='C', agente=self.agente)
        ll = LlamadaVoz.objects.create(agente=self.agente, telefono='+5491155550000', estado='finalizada',
                                       datos={'le_interesa': True, '_resultado': 'completada'},
                                       mensajes=[{'rol': 'bot', 'texto': 'Hola'}])
        with mock.patch('apps.voz.vapi.listar_numeros', return_value=[]):
            for url in [reverse('voz:agentes'), reverse('voz:agente_nuevo'), reverse('voz:agente', args=[self.agente.pk]),
                        reverse('voz:guion', args=[self.agente.pk]), reverse('voz:prompt', args=[self.agente.pk]),
                        reverse('voz:numeros'), reverse('voz:campanias'), reverse('voz:campania_nueva'),
                        reverse('voz:campania', args=[c.pk]), reverse('voz:llamadas'),
                        reverse('voz:llamada', args=[ll.pk]), reverse('voz:config')]:
                r = self.web.get(url)
                self.assertEqual(r.status_code, 200, url)

    def test_modulo_apagado_da_404(self):
        _habilitar(False)
        self.assertEqual(self.web.get(reverse('voz:agentes')).status_code, 404)

    def test_guardar_agente_con_etapas_por_resultado(self):
        r = self.web.get(reverse('voz:agente', args=[self.agente.pk]))
        datos = {k: v for k, v in r.context['form'].initial.items() if v is not None and not isinstance(v, (dict, list))}
        datos.update({'nombre': 'Ventas 2', 'objetivo_tipo': 'auditoria', 'nombre_bot': 'Sofía', 'rol': 'auditora',
                      'tratamiento': 'usted', 'saludo_saliente': 'Hola', 'saludo_entrante': 'Hola', 'inicio_saliente': 'habla',
                      'voz_proveedor': '11labs', 'voz_velocidad': '1', 'voz_estabilidad': '0.5', 'llm_proveedor': 'openai',
                      'modelo_llm': 'gpt-4.1', 'temperatura': '0.4', 'turno_paciencia': 'normal', 'interrupciones': 'normal',
                      'silencio_aviso_seg': 10, 'silencio_corte_seg': 40, 'max_duracion_seg': 600, 'ruido_fondo': 'office',
                      'embudo': self.embudo.pk, 'numero': self.numero.pk, 'etapa_no_interesado': self.etapas[1].pk,
                      'config_avanzada': '{"model": {"maxTokens": 400}}', 'activo': 'on', 'accion': 'guardar'})
        r = self.web.post(reverse('voz:agente', args=[self.agente.pk]), datos)
        self.assertEqual(r.status_code, 302, r.context and r.context['form'].errors)
        self.agente.refresh_from_db()
        self.assertEqual(self.agente.etapas_resultado, {'interesado': self.etapas[-1].pk,
                                                        'no_interesado': self.etapas[1].pk})
        self.assertEqual(self.agente.config_avanzada, {'model': {'maxTokens': 400}})
        self.assertTrue(self.agente.cambios_sin_publicar)

    def test_guion_alta_de_pregunta(self):
        r = self.web.get(reverse('voz:guion', args=[self.agente.pk]))
        fs = r.context['formset']
        datos = {'p-TOTAL_FORMS': len(fs.forms), 'p-INITIAL_FORMS': fs.initial_form_count(), 'p-MIN_NUM_FORMS': 0,
                 'p-MAX_NUM_FORMS': 1000}
        for i, f in enumerate(fs.forms):
            for name, field in f.fields.items():
                v = f.initial.get(name, field.initial)
                if v is not None and v is not False:
                    datos[f'p-{i}-{name}'] = 'on' if v is True else v
        ultimo = len(fs.forms) - 1
        datos.update({f'p-{ultimo}-campo': 'localidad', f'p-{ultimo}-texto': '¿Dónde vivís?', f'p-{ultimo}-tipo': 'texto',
                      f'p-{ultimo}-guardar_en': 'localidad'})
        r = self.web.post(reverse('voz:guion', args=[self.agente.pk]), datos)
        self.assertEqual(r.status_code, 302)
        q = self.agente.preguntas.get(campo='localidad')
        self.assertEqual((q.orden, q.guardar_en), (4, 'localidad'))

    def test_webhook(self):
        token = ConfigVoz.get().webhook_token
        url = reverse('voz:webhook', args=[token])
        self.assertEqual(self.client.post(reverse('voz:webhook', args=['malo']), '{}',
                                          content_type='application/json').status_code, 403)
        with mock.patch('apps.voz.tasks.procesar_evento.delay') as d:
            r = self.client.post(url, {'message': {'type': 'end-of-call-report', 'call': {'id': 'x'}}},
                                 content_type='application/json')
            self.client.post(url, {'message': {'type': 'speech-update'}}, content_type='application/json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(d.call_count, 1)

    def test_llamar_desde_la_ficha(self):
        op = self.op()
        with mock.patch('apps.voz.vapi.crear_llamada', return_value={'id': 'f1'}):
            r = self.web.post(reverse('voz:llamar_oportunidad', args=[op.pk]), {'agente': self.agente.pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(LlamadaVoz.objects.get(vapi_call_id='f1').origen, 'manual')
        r = self.web.get(op.get_absolute_url())
        self.assertContains(r, 'Agente de voz')
