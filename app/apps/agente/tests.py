import io
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.utils import timezone

from core.testing import TestCase
from apps.users.models import User
from apps.whatsapp.models import Conversacion, LineaWhatsApp, Mensaje


# ── Claude falso: cada llamada devuelve la siguiente respuesta del guion ────

def texto(t):
    return SimpleNamespace(type='text', text=t)


def tool(nombre, entrada, id_='t1'):
    return SimpleNamespace(type='tool_use', name=nombre, input=entrada, id=id_)


def respuesta(*bloques, stop=None):
    stop = stop or ('tool_use' if any(b.type == 'tool_use' for b in bloques) else 'end_turn')
    return SimpleNamespace(content=list(bloques), stop_reason=stop, _request_id='req_test',
                           usage=SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=5000,
                                                 cache_creation_input_tokens=0))


class ClaudeFalso:
    def __init__(self, *guion):
        self.guion, self.llamadas = list(guion), []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.llamadas.append(json.loads(json.dumps(kw, default=lambda o: o.__dict__)))
        return self.guion.pop(0)


def _habilitar(si=True):
    connection.tenant.funciones_extra = ['agente_ia', 'firmas'] if si else []
    connection.tenant.save(update_fields=['funciones_extra'])


def payload_evolution(tel='5491155551234', wa_id='ABC1', texto_='Hola, quiero info de los planes', nombre='Ana Test'):
    return {'event': 'messages.upsert', 'instance': 'x', 'data': {
        'key': {'remoteJid': f'{tel}@s.whatsapp.net', 'fromMe': False, 'id': wa_id},
        'pushName': nombre, 'messageType': 'conversation', 'message': {'conversation': texto_},
        'messageTimestamp': int(timezone.now().timestamp())}}


class AgenteBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        from apps.crm.models import CampoPersonalizado, Embudo
        call_command('setup_inicial', '--sin-admin', verbosity=0)
        cls.embudo = Embudo.objects.get()
        cls.etapas = list(cls.embudo.etapas.filter(tipo='normal').order_by('orden'))
        cls.admin = User.objects.create_superuser('root', 'r@x.com', 'x', rol=User.ROL_ADMIN)
        cls.recibo = CampoPersonalizado.objects.create(nombre='Tiene recibo de sueldo', tipo='sino')
        cls.linea = LineaWhatsApp.objects.create(nombre='Agente 1', proveedor='demo', embudo=cls.embudo,
                                                 telefono='+54 9 11 4000-0001', agente_ia_activo=True,
                                                 estado='conectada')

    def setUp(self):
        super().setUp()
        _habilitar()
        from apps.agente.models import ConfigAgente
        self.cfg = ConfigAgente.get()
        self.cfg.activo = True
        self.cfg.empresa = 'RAS'
        self.cfg.criterios = 'Califica si tiene recibo de sueldo.'
        self.cfg.campos_base = ['dni']
        self.cfg.embudo = self.embudo
        self.cfg.etapa_derivado = self.etapas[-1]
        self.cfg.demora_segundos = 0
        self.cfg.precios_columnas = ['Plan', 'Zona', 'Precio']
        self.cfg.precios_filas = [['Plan 210', 'CABA', '45000'], ['Plan 310', 'Córdoba', '52000']]
        self.cfg.save()
        self.cfg.campos.set([self.recibo])
        self.web = Client()
        self.web.force_login(self.admin)
        mock.patch('apps.whatsapp.proveedores.demo.ProveedorDemo._quizas_responder').start()
        self.addCleanup(mock.patch.stopall)

    def entrante(self, claude, **kw):
        """Simula un WhatsApp entrante y deja que el agente responda con el guion dado."""
        from apps.whatsapp.proveedores import MensajeEntrante
        from apps.whatsapp.services import procesar_mensaje_entrante
        p = payload_evolution(**kw)['data']
        msg = MensajeEntrante(telefono=p['key']['remoteJid'].split('@')[0], wa_id=p['key']['id'], tipo='text',
                              contenido=p['message']['conversation'], nombre_perfil=p['pushName'], timestamp=None)
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                self.captureOnCommitCallbacks(execute=True):
            procesar_mensaje_entrante(self.linea, msg)
        return Conversacion.objects.get(linea=self.linea)


class AtenderTests(AgenteBase):
    def test_responde_guarda_datos_y_cotiza_con_la_tabla(self):
        claude = ClaudeFalso(
            respuesta(texto('¡Hola Ana!'), tool('guardar_datos', {'datos': [
                {'campo': 'dni', 'valor': '30.123.456'}, {'campo': self.recibo.slug, 'valor': 'sí'}]}, 't1'),
                tool('consultar_precios', {'terminos': ['plan 210', 'caba']}, 't2')),
            respuesta(texto('Soy Clara, asistente virtual de RAS 😊\n---\nEl Plan 210 en CABA sale $45000 por mes.')),
        )
        conv = self.entrante(claude)
        salientes = list(conv.mensajes.filter(direccion='out').order_by('pk'))
        self.assertEqual([m.contenido for m in salientes],
                         ['¡Hola Ana!', 'Soy Clara, asistente virtual de RAS 😊', 'El Plan 210 en CABA sale $45000 por mes.'])
        self.assertTrue(all(m.por_ia for m in salientes))
        conv.contacto.refresh_from_db()
        self.assertEqual(conv.contacto.dni, '30123456')
        self.assertIs(conv.contacto.datos_extra[self.recibo.slug], True)
        # La herramienta de precios devolvió la fila de la tabla (sin importar acentos/mayúsculas)
        resultado = claude.llamadas[1]['messages'][-1]['content'][1]['content']
        self.assertIn('Plan 210 | CABA | 45000', resultado)
        # Request: instrucciones en caché, contexto del lead como mensaje de sistema después del último del lead
        req = claude.llamadas[0]
        self.assertEqual(req['model'], 'claude-opus-5-5')
        self.assertEqual(req['system'][0]['cache_control'], {'type': 'ephemeral'})
        self.assertIn('Califica si tiene recibo de sueldo', req['system'][0]['text'])
        self.assertEqual([m['role'] for m in req['messages']][-2:], ['user', 'system'])
        self.assertEqual(req['fallbacks'], 'default')
        self.assertTrue(all(t['strict'] for t in req['tools']))
        from apps.agente.models import TurnoAgente
        turno = TurnoAgente.objects.get()
        self.assertGreater(turno.costo, 0)
        self.assertEqual([h['nombre'] for h in turno.herramientas], ['guardar_datos', 'consultar_precios'])

    def test_deriva_al_crm_externo_y_apaga_el_agente(self):
        self.cfg.derivar_url = 'https://crm-cerrador.test/webhook'
        self.cfg.derivar_token = 'secreto'
        self.cfg.save()
        claude = ClaudeFalso(
            respuesta(tool('derivar_a_asesor', {'resumen': 'Ana, 35, con recibo, quiere Plan 210', 'motivo': 'Tiene recibo'})),
            respuesta(texto('¡Listo! Un asesor te contacta en breve.')),
        )
        with mock.patch('apps.agente.tasks.requests.post', return_value=mock.Mock(status_code=200)) as post:
            conv = self.entrante(claude)
        conv.refresh_from_db()
        self.assertFalse(conv.bot_activo)
        op = conv.contacto.oportunidades.get()
        self.assertEqual(op.etapa, self.etapas[-1])
        enviado = post.call_args.kwargs
        self.assertEqual(enviado['headers']['Authorization'], 'Bearer secreto')
        self.assertEqual(enviado['json']['resumen'], 'Ana, 35, con recibo, quiere Plan 210')
        self.assertEqual(enviado['json']['lead']['telefono'], conv.telefono)
        self.assertIn(f'/whatsapp/?conv={conv.pk}', enviado['json']['crm_origen']['url_chat'])
        self.assertTrue(op.actividades.filter(texto__startswith='Agente IA derivó').exists())
        self.assertTrue(op.actividades.filter(texto__startswith='Lead enviado al CRM del asesor').exists())
        # Si el lead vuelve a escribir, el agente ya no responde
        otro = ClaudeFalso()
        self.entrante(otro, wa_id='ABC2', texto_='¿Y entonces?')
        self.assertEqual(otro.llamadas, [])

    def test_si_escribe_una_persona_el_agente_se_calla(self):
        conv = self.entrante(ClaudeFalso(respuesta(texto('Hola!'))))
        self.web.post(f'/whatsapp/conversacion/{conv.pk}/enviar/', {'texto': 'Hola, soy Juan del equipo'})
        conv.refresh_from_db()
        self.assertFalse(conv.bot_activo)
        otro = ClaudeFalso()
        self.entrante(otro, wa_id='ABC2', texto_='Gracias Juan')
        self.assertEqual(otro.llamadas, [])

    def test_no_responde_apagado_sin_modulo_o_sin_presupuesto(self):
        self.cfg.activo = False
        self.cfg.save()
        c = ClaudeFalso()
        self.entrante(c)
        self.assertEqual(c.llamadas, [])
        self.cfg.activo = True
        self.cfg.presupuesto_diario = 0
        self.cfg.save()
        self.entrante(c, wa_id='X2')
        self.assertEqual(c.llamadas, [])
        self.cfg.presupuesto_diario = 20
        self.cfg.save()
        _habilitar(False)
        self.entrante(c, wa_id='X3')
        self.assertEqual(c.llamadas, [])

    def test_mensajes_seguidos_se_responden_una_sola_vez(self):
        from apps.agente import tasks
        conv = self.entrante(ClaudeFalso(respuesta(texto('Hola!'))))
        primero = conv.mensajes.filter(direccion='in').first()
        Mensaje.objects.create(conversacion=conv, direccion='in', contenido='otra cosa')
        # La tarea del primer mensaje ve que llegó otro y no responde (lo hace la siguiente)
        self.assertIn('llegó otro', tasks.atender.run(conv.pk, primero.pk))

    def test_rechazo_del_modelo_pasa_a_una_persona(self):
        conv = self.entrante(ClaudeFalso(respuesta(stop='refusal')))
        conv.refresh_from_db()
        self.assertFalse(conv.bot_activo)
        self.assertTrue(conv.bot_derivada)

    def test_seguimiento_programado_se_envia_si_no_contesta(self):
        from apps.agente import tasks
        from apps.agente.models import SeguimientoAgente
        conv = self.entrante(ClaudeFalso(
            respuesta(tool('programar_seguimiento', {'en_horas': 24, 'motivo': 'Preguntar si vio los planes'})),
            respuesta(texto('Te paso los planes 👇'))))
        seg = SeguimientoAgente.objects.get()
        SeguimientoAgente.objects.filter(pk=seg.pk).update(cuando=timezone.now() - timedelta(minutes=1))
        claude = ClaudeFalso(respuesta(texto('¿Pudiste ver los planes?')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'):
            tasks.seguimientos()
        self.assertEqual(conv.mensajes.filter(direccion='out').last().contenido, '¿Pudiste ver los planes?')
        self.assertIn('Preguntar si vio los planes', claude.llamadas[0]['messages'][-1]['content'])
        seg.refresh_from_db()
        self.assertTrue(seg.hecho)


class ProspeccionYLineasTests(AgenteBase):
    def test_automatizacion_el_agente_escribe_primero_y_respeta_calentamiento(self):
        from apps.automatizaciones.models import AccionEtapa, EjecucionAccion
        from apps.automatizaciones.services import ejecutar
        from apps.crm import services as crm
        from apps.agente.models import TurnoAgente
        LineaWhatsApp.objects.filter(pk=self.linea.pk).update(calentamiento_inicio=timezone.localdate(), max_salientes_dia=1)
        acc = AccionEtapa.objects.create(embudo=self.embudo, etapa=self.etapas[0], nombre='IA prospecta', tipo='agente_ia',
                                         texto='Presentate y preguntá si sigue buscando cobertura', solo_en_horario=False)
        ops = [crm.ingresar_prospecto({'telefono': f'11500000{i}0', 'nombre': f'Lead {i}'}, self.embudo, 'importacion').oportunidad
               for i in range(2)]
        claude = ClaudeFalso(respuesta(texto('Hola Lead 0, soy Clara, asistente virtual de RAS.')))
        estados = []
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                mock.patch('apps.automatizaciones.services._encolar'):
            for op in ops:
                ej = EjecucionAccion.objects.create(accion=acc, oportunidad=op, programada_para=timezone.now())
                with self.captureOnCommitCallbacks(execute=True):
                    estados.append(ejecutar(ej.pk))
        self.assertEqual(estados, ['ejecutada', 'programada'])  # tope 1 por día: el segundo pasa a mañana
        ej2 = EjecucionAccion.objects.get(oportunidad=ops[1])
        self.assertEqual(timezone.localtime(ej2.programada_para).date(), timezone.localdate() + timedelta(days=1))
        self.assertIn('reintenta mañana', ej2.detalle)
        self.assertIn('Presentate y preguntá', claude.llamadas[0]['messages'][-1]['content'])
        self.assertEqual(TurnoAgente.objects.get().modo, 'inicio')
        conv = Conversacion.objects.get(contacto=ops[0].contacto)
        self.assertTrue(conv.bot_activo)
        self.assertTrue(conv.mensajes.filter(direccion='out', por_ia=True).exists())

    def test_cupo_de_calentamiento(self):
        from apps.agente.lineas import cupo_dia
        hoy = timezone.localdate()
        l = LineaWhatsApp(calentamiento_inicio=hoy - timedelta(days=3), max_salientes_dia=0)
        self.assertEqual(cupo_dia(l, hoy), 45)
        l.max_salientes_dia = 30
        self.assertEqual(cupo_dia(l, hoy), 30)
        l.calentamiento_inicio = None
        self.assertEqual(cupo_dia(l, hoy), 30)
        l.max_salientes_dia = 0
        self.assertIsNone(cupo_dia(l, hoy))

    def test_linea_en_calentamiento_espacia_los_envios(self):
        from apps.agente.lineas import CAL_GAP_MAX, CAL_GAP_MIN, en_calentamiento
        from apps.whatsapp.services import _gap_aleatorio
        hoy = timezone.localdate()
        l = LineaWhatsApp(calentamiento_inicio=hoy - timedelta(days=2), max_salientes_dia=0,
                          min_segundos_entre_envios=6, max_segundos_entre_envios=0)
        self.assertTrue(en_calentamiento(l, hoy))
        for _ in range(20):
            self.assertTrue(CAL_GAP_MIN <= _gap_aleatorio(l) <= CAL_GAP_MAX)
        l.max_salientes_dia = 30  # día 2: 35 ya pasa el tope de 30 → terminó de calentar
        self.assertFalse(en_calentamiento(l, hoy))
        self.assertEqual(_gap_aleatorio(l), 6)
        l.calentamiento_inicio = None
        self.assertEqual(_gap_aleatorio(l), 6)

    def test_link_rotativo_reparte_y_saltea_lineas_caidas(self):
        from apps.agente.models import EnlaceRotativo
        l2 = LineaWhatsApp.objects.create(nombre='Agente 2', proveedor='evolution', telefono='5491140000002',
                                          agente_ia_activo=True, estado='conectada')
        caida = LineaWhatsApp.objects.create(nombre='Agente 3', proveedor='evolution', telefono='5491140000003',
                                             agente_ia_activo=True, estado='desconectada')
        e = EnlaceRotativo.objects.create(agente=self.cfg, nombre='Meta', mensaje='Hola, quiero info')
        anon = Client()
        destinos = [anon.get(f'/w/{e.slug}/')['Location'] for _ in range(4)]
        self.assertEqual(destinos[0], 'https://wa.me/5491140000001?text=Hola%2C%20quiero%20info')
        self.assertEqual(destinos[1].split('?')[0], 'https://wa.me/5491140000002')
        self.assertEqual(destinos[0], destinos[2])
        self.assertNotIn('5491140000003', ''.join(destinos))
        e.refresh_from_db()
        self.assertEqual(e.clics, 4)
        LineaWhatsApp.objects.filter(pk=l2.pk).update(estado='desconectada')
        LineaWhatsApp.objects.filter(pk=self.linea.pk).update(agente_ia_activo=False)  # la simulada siempre figura conectada
        self.assertEqual(anon.get(f'/w/{e.slug}/').status_code, 503)
        self.assertIsNotNone(caida)

    def test_si_se_cae_una_linea_entra_la_de_reserva(self):
        from apps.agente.services import linea_cambio_estado
        from apps.users.models import NotificacionInterna
        reserva = LineaWhatsApp.objects.create(nombre='Reserva', proveedor='evolution', reserva=True, estado='conectada')
        self.assertEqual(linea_cambio_estado(self.linea, 'conectada', 'desconectada'), reserva)
        reserva.refresh_from_db()
        self.assertTrue(reserva.agente_ia_activo and not reserva.reserva)
        self.assertTrue(NotificacionInterna.objects.filter(titulo__contains='Se desconectó').exists())


class ConocimientoTests(AgenteBase):
    def test_planilla_csv_xlsx_y_busqueda(self):
        from openpyxl import Workbook
        from apps.agente import conocimiento as k
        cols, filas = k.leer_planilla('p.csv', 'Plan;Zona;Precio\nPlan 210;Córdoba;52000\n\n'.encode())
        self.assertEqual((cols, filas), (['Plan', 'Zona', 'Precio'], [['Plan 210', 'Córdoba', '52000']]))
        wb = Workbook()
        wb.active.append(['Plan', 'Edad', 'Precio'])
        wb.active.append(['Plan 310', 40, 61000])
        buf = io.BytesIO()
        wb.save(buf)
        self.assertEqual(k.leer_planilla('p.xlsx', buf.getvalue())[1], [['Plan 310', '40', '61000']])
        self.assertEqual(k.buscar_precios(self.cfg, ['cordoba']), [['Plan 310', 'Córdoba', '52000']])
        self.assertEqual(k.url_csv_google('https://docs.google.com/spreadsheets/d/AbC-1_x/edit#gid=77'),
                         'https://docs.google.com/spreadsheets/d/AbC-1_x/export?format=csv&gid=77')
        with self.assertRaises(k.ErrorConocimiento):
            k.url_csv_google('https://example.com')

    def test_documento_desde_archivo_y_pantallas(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.agente.models import DocumentoAgente
        r = self.web.post('/agente/conocimiento/nuevo/', {
            'titulo': 'Planes', 'orden': 0, 'activo': 'on', 'texto': '',
            'archivo': SimpleUploadedFile('planes.txt', 'El Plan 210 cubre internación.'.encode())})
        self.assertEqual(r.status_code, 302, r.content[:500])
        self.assertIn('Plan 210 cubre internación', DocumentoAgente.objects.get().texto)
        for url in ('/agente/', '/agente/conocimiento/', '/agente/lineas/', '/agente/simulador/', '/agente/registro/'):
            self.assertEqual(self.web.get(url).status_code, 200, url)
        _habilitar(False)
        self.assertEqual(self.web.get('/agente/').status_code, 404)

    def test_simulador_no_toca_leads_ni_whatsapp(self):
        claude = ClaudeFalso(
            respuesta(tool('guardar_datos', {'datos': [{'campo': 'nombre', 'valor': 'Pepe'}]}),
                      tool('derivar_a_asesor', {'resumen': 'ok', 'motivo': 'califica'}, 't2')),
            respuesta(texto('Genial Pepe, te contacta un asesor.')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude):
            job = self.web.post('/agente/simulador/', json.dumps({'historial': [{'de': 'lead', 'texto': 'Soy Pepe'}]}),
                                content_type='application/json').json()['job']
        d = self.web.get(f'/agente/simulador/?job={job}').json()
        self.assertEqual(d['estado'], 'listo')
        self.assertEqual(d['mensajes'], ['Genial Pepe, te contacta un asesor.'])
        self.assertEqual((d['datos'], d['resultado']), ({'nombre': 'Pepe'}, 'derivado'))
        self.assertFalse(Mensaje.objects.exists())
        from apps.crm.models import Contacto
        self.assertFalse(Contacto.objects.exists())

    def test_simulador_muestra_el_error_en_vez_de_quedarse_esperando(self):
        with mock.patch('apps.agente.motor._cliente', side_effect=RuntimeError('overloaded')):
            job = self.web.post('/agente/simulador/', json.dumps({'historial': [{'de': 'lead', 'texto': 'Hola'}]}),
                                content_type='application/json').json()['job']
        d = self.web.get(f'/agente/simulador/?job={job}').json()
        self.assertEqual(d['estado'], 'error')
        self.assertIn('overloaded', d['error'])
        self.assertEqual(self.web.get('/agente/simulador/?job=nada').json()['estado'], 'error')


class TranscripcionTests(AgenteBase):
    def test_transcribe_con_gpt_transcribe(self):
        import os
        import tempfile
        from apps.agente import transcripcion
        with tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as f:
            f.write(b'ID3fake')
        self.addCleanup(os.unlink, f.name)
        with mock.patch('django.conf.settings.OPENAI_API_KEY', 'sk-openai'), \
                mock.patch('apps.agente.transcripcion.requests.post',
                           return_value=mock.Mock(status_code=200, json=lambda: {'text': ' Hola, quiero el plan 210 '})) as post:
            self.assertEqual(transcripcion.transcribir(f.name), 'Hola, quiero el plan 210')
        self.assertEqual(post.call_args.kwargs['data'], {'model': 'gpt-transcribe', 'languages[]': 'es'})
        self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Bearer sk-openai')


# ── OpenAI falso (Responses API) ───────────────────────────────────────────

def oa_texto(t):
    return SimpleNamespace(type='message', content=[SimpleNamespace(type='output_text', text=t)])


def oa_tool(nombre, args, call_id='call_1'):
    return SimpleNamespace(type='function_call', name=nombre, arguments=json.dumps(args), call_id=call_id, id='fc_1')


def oa_respuesta(*items, cacheados=0):
    return SimpleNamespace(output=list(items), _request_id='req_oa', status='completed',
                           usage=SimpleNamespace(input_tokens=2000, output_tokens=300,
                                                 input_tokens_details=SimpleNamespace(cached_tokens=cacheados)))


class OpenAIFalso:
    def __init__(self, *guion):
        self.guion, self.llamadas = list(guion), []
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.llamadas.append(json.loads(json.dumps(kw, default=lambda o: o.__dict__)))
        return self.guion.pop(0)


class OpenAITests(AgenteBase):
    def test_mismo_circuito_con_gpt(self):
        self.cfg.modelo = 'gpt-6.1-sol'
        self.cfg.save()
        oa = OpenAIFalso(
            oa_respuesta(oa_tool('guardar_datos', {'datos': [{'campo': 'dni', 'valor': '30123456'}]})),
            oa_respuesta(oa_texto('Hola Ana, soy Clara, asistente virtual de RAS 😊'), cacheados=1500),
        )
        conv = self.entrante(oa)
        self.assertEqual(conv.mensajes.filter(direccion='out').get().contenido, 'Hola Ana, soy Clara, asistente virtual de RAS 😊')
        conv.contacto.refresh_from_db()
        self.assertEqual(conv.contacto.dni, '30123456')
        req = oa.llamadas[0]
        self.assertEqual((req['model'], req['store'], req['reasoning']), ('gpt-6.1-sol', False, {'effort': 'medium'}))
        self.assertIn('del equipo de ventas de RAS', req['instructions'])
        self.assertEqual(req['input'][-1]['role'], 'developer')  # contexto del lead
        self.assertEqual(req['input'][-2]['content'][0]['type'], 'input_text')
        guardar = next(t for t in req['tools'] if t['name'] == 'guardar_datos')
        self.assertEqual((guardar['type'], guardar['strict']), ('function', True))
        # La segunda vuelta reenvía la llamada y su resultado
        self.assertEqual(oa.llamadas[1]['input'][-1]['type'], 'function_call_output')
        self.assertEqual(oa.llamadas[1]['input'][-1]['call_id'], 'call_1')
        from apps.agente.models import TurnoAgente
        t = TurnoAgente.objects.get()
        self.assertEqual((t.tokens_entrada, t.tokens_cache_lectura), (4000 - 1500, 1500))
        self.assertGreater(t.costo, 0)


class ClavesTests(AgenteBase):
    def _politica(self, valor):
        connection.tenant.ia_keys = valor
        connection.tenant.save(update_fields=['ia_keys'])

    def test_politicas(self):
        from apps.agente.claves import SinClave, clave
        with mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-plataforma'):
            self._politica('ambas')
            self.assertEqual(clave('anthropic'), ('sk-plataforma', 'plataforma'))
            self.cfg.anthropic_api_key = 'sk-propia'
            self.cfg.save()
            self.assertEqual(clave('anthropic'), ('sk-propia', 'cliente'))
            self._politica('plataforma')
            self.assertEqual(clave('anthropic'), ('sk-plataforma', 'plataforma'))
            self._politica('propia')
            self.assertEqual(clave('anthropic'), ('sk-propia', 'cliente'))
            self.cfg.anthropic_api_key = ''
            self.cfg.save()
            with self.assertRaisesMessage(SinClave, 'Falta tu API key de Anthropic'):
                clave('anthropic')

    def test_pantalla_guarda_cifrada_no_la_muestra_y_prueba(self):
        from apps.agente.models import ConfigAgente
        self._politica('ambas')
        datos = {'nombre': 'Clara', 'modelo': 'claude-opus-5-5', 'esfuerzo': 'medium', 'demora_segundos': 12,
                 'max_turnos': 40, 'presupuesto_diario': '20', 'nueva_openai': 'sk-openai-secreta-9876'}
        self.assertEqual(self.web.post('/agente/', datos).status_code, 302)
        cfg = ConfigAgente.get()
        self.assertEqual(cfg.openai_api_key, 'sk-openai-secreta-9876')
        with connection.cursor() as c:  # en la base no queda en texto plano
            c.execute('SELECT openai_api_key FROM agente_configagente')
            self.assertNotIn('secreta', c.fetchone()[0])
        r = self.web.get('/agente/')
        self.assertNotContains(r, 'sk-openai-secreta')
        self.assertContains(r, '…9876')
        with mock.patch('apps.agente.claves.probar', return_value=(True, 'La key de OpenAI funciona.')) as probar:
            r = self.web.post('/agente/', {**datos, 'nueva_openai': '', 'probar': 'openai'}, follow=True)
        probar.assert_called_once_with('openai', 'sk-openai-secreta-9876')
        self.assertContains(r, 'La key de OpenAI funciona')
        # Vacía = se mantiene; "borrar" = se quita
        self.web.post('/agente/', {**datos, 'nueva_openai': ''})
        self.assertEqual(ConfigAgente.get().openai_api_key, 'sk-openai-secreta-9876')
        self.web.post('/agente/', {**datos, 'nueva_openai': '', 'borrar_keys': ['openai']})
        self.assertEqual(ConfigAgente.get().openai_api_key, '')


class ObligatoriosYPendienteTests(AgenteBase):
    def test_no_deriva_sin_los_datos_obligatorios(self):
        self.cfg.campos_obligatorios = ['dni', self.recibo.slug]
        self.cfg.save()
        claude = ClaudeFalso(
            respuesta(tool('derivar_a_asesor', {'resumen': 'ok', 'motivo': 'quiere avanzar'})),
            respuesta(texto('Antes de pasarte con un asesor, ¿me decís tu DNI?')),
        )
        conv = self.entrante(claude)
        resultado = claude.llamadas[1]['messages'][-1]['content'][0]['content']
        self.assertIn('Todavía NO se puede derivar', resultado)
        self.assertIn('DNI', resultado)
        self.assertIn('Tiene recibo de sueldo', resultado)
        conv.refresh_from_db()
        self.assertTrue(conv.bot_activo)  # sigue atendiendo: no derivó
        self.assertIn('(OBLIGATORIO para derivar)', claude.llamadas[0]['system'][0]['text'])
        # Con los datos guardados, ahora sí deriva
        claude2 = ClaudeFalso(
            respuesta(tool('guardar_datos', {'datos': [{'campo': 'dni', 'valor': '30123456'},
                                                       {'campo': self.recibo.slug, 'valor': 'si'}]}, 't1'),
                      tool('derivar_a_asesor', {'resumen': 'ok', 'motivo': 'califica'}, 't2')),
            respuesta(texto('¡Listo! Te contacta un asesor.')),
        )
        self.entrante(claude2, wa_id='ABC2', texto_='30123456, sí tengo recibo')
        conv.refresh_from_db()
        self.assertFalse(conv.bot_activo)
        self.assertEqual(conv.contacto.oportunidades.get().etapa, self.etapas[-1])

    def test_pendiente_recontacta_solo_y_vuelve_si_escribe(self):
        from apps.agente.models import SeguimientoAgente
        pendiente = self.embudo.etapas.create(nombre='Pendiente IA', orden=50)
        self.cfg.etapa_calificando = self.etapas[1]
        self.cfg.etapa_pendiente = pendiente
        self.cfg.save()
        conv = self.entrante(ClaudeFalso(
            respuesta(tool('marcar_pendiente', {'motivo': 'lo habla con la pareja', 'en_dias': 7})),
            respuesta(texto('Dale, te escribo la semana que viene 😊'))))
        op = conv.contacto.oportunidades.get()
        self.assertEqual(op.etapa, pendiente)
        seg = SeguimientoAgente.objects.get(hecho=False)
        self.assertAlmostEqual((seg.cuando - timezone.now()).days, 6, delta=1)
        self.assertIn('lo habla con la pareja', seg.motivo)
        self.assertTrue(op.actividades.filter(texto__startswith='Agente IA dejó pendiente').exists())
        conv.refresh_from_db()
        self.assertTrue(conv.bot_activo)
        # El lead escribe antes: vuelve a "Calificando" y el agente responde
        self.entrante(ClaudeFalso(respuesta(texto('¡Hola de nuevo!'))), wa_id='ABC2', texto_='Ya lo hablamos, avancemos')
        op.refresh_from_db()
        self.assertEqual(op.etapa, self.etapas[1])

    def test_config_obligatorio_tiene_que_estar_tildado(self):
        datos = {'nombre': 'Clara', 'modelo': 'claude-opus-5-5', 'esfuerzo': 'medium', 'demora_segundos': 12,
                 'max_turnos': 40, 'presupuesto_diario': '20', 'campos_obligatorios': ['email']}
        r = self.web.post('/agente/', datos)
        self.assertContains(r, 'tildalo también arriba')
        r = self.web.post('/agente/', {**datos, 'campos_base': ['email']})
        self.assertEqual(r.status_code, 302)
        from apps.agente.models import ConfigAgente
        self.assertEqual(ConfigAgente.get().campos_obligatorios, ['email'])


class RecibosTests(AgenteBase):
    def setUp(self):
        super().setUp()
        from apps.agente.herramientas import asegurar_campos_recibo
        self.cfg.leer_recibos = True
        self.cfg.save()
        asegurar_campos_recibo()

    def _chat_con_pdf(self):
        from apps.whatsapp.proveedores.base import guardar_media
        conv = Conversacion.objects.create(linea=self.linea, telefono='+5491155551234', bot_activo=True)
        from apps.crm.services import ingresar_prospecto
        op = ingresar_prospecto({'telefono': '1155551234', 'nombre': 'Ana'}, self.embudo, 'web').oportunidad
        Conversacion.objects.filter(pk=conv.pk).update(contacto=op.contacto)
        url = guardar_media(b'%PDF-1.4 recibo de prueba', conv.pk, 'recibo1', 'application/pdf', 'recibo_octubre.pdf')
        m = Mensaje.objects.create(conversacion=conv, direccion='in', tipo='document', media_url=url,
                                   media_mime='application/pdf', media_filename='recibo_octubre.pdf', contenido='')
        conv.refresh_from_db()
        return conv, m

    def test_lee_pdf_y_guarda_los_campos_del_recibo(self):
        from apps.agente import tasks
        conv, m = self._chat_con_pdf()
        claude = ClaudeFalso(
            respuesta(tool('registrar_recibo', {
                'legible': True, 'sueldo_bruto': '$ 850.000,50', 'periodo': '10/2026', 'es_aguinaldo': False,
                'descuento_obra_social': '25.500', 'premios_o_extras': 'Premio presentismo', 'cuil': '20-30123456-7',
                'empleador': 'Acme SA', 'antiguedad': 'Ingreso 03/2019', 'revision': ''})),
            respuesta(texto('¡Gracias Ana! Recibí tu recibo 🙌')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                self.captureOnCommitCallbacks(execute=True):
            tasks.atender.run(conv.pk, m.pk)
        req = claude.llamadas[0]
        doc = req['messages'][-2]['content'][0]
        self.assertEqual((doc['type'], doc['source']['media_type'], doc['title']), ('document', 'application/pdf', 'recibo_octubre.pdf'))
        self.assertIn('## Recibos de sueldo', req['system'][0]['text'])
        self.assertIn('registrar_recibo', [t['name'] for t in req['tools']])
        c = conv.contacto
        c.refresh_from_db()
        self.assertEqual(c.datos_extra['recibo_sueldo_bruto'], '850000.5')
        self.assertEqual(c.datos_extra['recibo_aporte_os'], '25500')
        self.assertEqual(c.datos_extra['recibo_cuil'], '20-30123456-7')
        self.assertIs(c.datos_extra['recibo_es_sac'], False)
        self.assertTrue(c.actividades.filter(texto__startswith='Agente IA leyó el recibo').exists())
        # Los campos se ven en la ficha con su nombre
        from apps.crm.models import CampoPersonalizado
        self.assertEqual(CampoPersonalizado.objects.get(slug='recibo_sueldo_bruto').nombre, 'Recibo: sueldo bruto')

    def test_aguinaldo_y_openai_lee_el_pdf(self):
        from apps.agente import tasks
        self.cfg.modelo = 'gpt-6.1-sol'
        self.cfg.save()
        conv, m = self._chat_con_pdf()
        oa = OpenAIFalso(
            oa_respuesta(oa_tool('registrar_recibo', {
                'legible': True, 'sueldo_bruto': '400000', 'periodo': '2do SAC 2026', 'es_aguinaldo': True,
                'descuento_obra_social': '12000', 'premios_o_extras': '', 'cuil': '', 'empleador': '', 'antiguedad': '',
                'revision': ''})),
            oa_respuesta(oa_texto('Este es de aguinaldo, ¿me mandás el de un mes normal?')))
        with mock.patch('apps.agente.motor._cliente', return_value=oa), self.captureOnCommitCallbacks(execute=True):
            tasks.atender.run(conv.pk, m.pk)
        parte = oa.llamadas[0]['input'][-2]['content'][0]
        self.assertEqual((parte['type'], parte['filename']), ('input_file', 'recibo_octubre.pdf'))
        self.assertTrue(parte['file_data'].startswith('data:application/pdf;base64,'))
        self.assertIn('aguinaldo', oa.llamadas[1]['input'][-1]['output'])

    def test_montos_argentinos(self):
        from apps.agente.herramientas import _numero
        for entrada, esperado in [('$ 850.000,50', '850000.5'), ('850.000', '850000'), ('25,5', '25.5'),
                                  ('1,234', '1234'), ('850000', '850000'), ('no figura', '')]:
            self.assertEqual(_numero(entrada), esperado, entrada)

    def test_sin_leer_recibos_no_ofrece_la_herramienta(self):
        from apps.agente.herramientas import definiciones
        self.cfg.leer_recibos = False
        self.assertNotIn('registrar_recibo', [t['name'] for t in definiciones(self.cfg, [], [])])


class ReciboEnContextoTests(RecibosTests):
    def test_el_agente_ve_el_recibo_en_los_mensajes_siguientes(self):
        from apps.agente import motor
        conv, _ = self._chat_con_pdf()
        c = conv.contacto
        c.datos_extra = {**(c.datos_extra or {}), 'recibo_sueldo_bruto': '850000', 'recibo_aporte_os': '25500',
                         'recibo_cuil': '20-30123456-7'}
        c.save()
        ctx = motor.Contexto(config=self.cfg, conv=conv, contacto=c, oportunidad=None)
        texto_ctx = motor.contexto_lead(ctx, 'respuesta')
        self.assertIn('Recibo: sueldo bruto: 850000', texto_ctx)
        self.assertIn('Recibo: descuento obra social (3%): 25500', texto_ctx)
        self.assertNotIn('30123456', texto_ctx)  # el CUIL no hace falta para cotizar


class MetricasTests(AgenteBase):
    def test_mensajes_embudo_y_conversion_de_punta_a_punta(self):
        from apps.agente import metricas, tasks
        from apps.agente.models import TurnoAgente
        from apps.crm import services as crm
        self.cfg.campos_obligatorios = ['dni']
        self.cfg.derivar_url = 'https://closers.test/hook'
        self.cfg.save()
        op = crm.ingresar_prospecto({'telefono': '1150000077', 'nombre': 'Beto'}, self.embudo, 'importacion').oportunidad
        from apps.agente.services import iniciar_chat
        claude = ClaudeFalso(respuesta(texto('Hola Beto, soy Clara, asistente virtual de RAS.')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                self.captureOnCommitCallbacks(execute=True):
            ok, _, _ = iniciar_chat(op, 'Presentate')
        self.assertTrue(ok)
        turno = TurnoAgente.objects.get(modo='inicio')
        msg = turno.mensajes.get()
        Mensaje.objects.filter(pk=msg.pk).update(status='read')
        # El lead responde con su DNI y el agente deriva
        conv = msg.conversacion
        entrante = Mensaje.objects.create(conversacion=conv, direccion='in', contenido='Sí, mi DNI es 30123456',
                                          timestamp=timezone.now() + timedelta(minutes=1))
        claude2 = ClaudeFalso(
            respuesta(tool('guardar_datos', {'datos': [{'campo': 'dni', 'valor': '30123456'}]}, 't1'),
                      tool('derivar_a_asesor', {'resumen': 'Beto, interesado', 'motivo': 'califica'}, 't2')),
            respuesta(texto('¡Listo! Te contacta un asesor.')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude2), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                mock.patch('apps.agente.tasks.requests.post', return_value=mock.Mock(status_code=200)) as post, \
                self.captureOnCommitCallbacks(execute=True):
            tasks.atender.run(conv.pk, entrante.pk)
        callback = post.call_args.kwargs['json']['callback']
        self.assertEqual(callback['eventos'], ['venta', 'no_venta'])
        # El CRM de los closers avisa la venta
        ruta = '/' + callback['url'].split('://', 1)[1].split('/', 1)[1]
        r = Client().post(ruta, json.dumps({'evento': 'venta'}), content_type='application/json')
        self.assertEqual(r.status_code, 200)

        desde = timezone.now() - timedelta(days=1)
        m = metricas.mensajes(desde, self.cfg)
        self.assertEqual((m['proactivos']['total'], m['proactivos']['leidos'], m['proactivos']['respondidos']), (1, 1, 1))
        self.assertEqual(m['respuestas']['total'], 1)
        pasos = dict((e, n) for e, n, _ in metricas.embudo(desde, self.cfg))
        self.assertEqual(pasos['Atendidos por el agente'], 1)
        self.assertEqual(pasos['Respondieron'], 1)
        self.assertEqual(pasos['Dio: DNI'], 1)
        self.assertEqual(pasos['Aptos (derivados al closer)'], 1)
        self.assertEqual(pasos['Ventas cerradas por el closer'], 1)
        conv_ = metricas.conversiones(desde, Decimal('2'), self.cfg)
        self.assertEqual((conv_['derivados'], conv_['ventas'], conv_['tasa']), (1, 1, 100))
        r = self.web.get('/agente/registro/')
        self.assertContains(r, 'Embudo de la conversación')
        self.assertContains(r, 'Conversiones de los closers')


class HistorialMensajesAutomaticosTests(AgenteBase):
    def test_la_plantilla_de_la_empresa_no_figura_como_escrita_por_el_agente(self):
        from apps.agente.motor import BASE, historial_de
        from apps.whatsapp.models import Conversacion, Mensaje
        conv = Conversacion.objects.create(linea=self.linea, telefono='5491100000077')
        Mensaje.objects.create(conversacion=conv, direccion='out', contenido='Hola, sin copagos ni bonos',
                               automatico=True, status='sent')
        Mensaje.objects.create(conversacion=conv, direccion='in', contenido='?')
        h = historial_de(conv)
        self.assertEqual(h[0]['role'], 'assistant')
        self.assertIn('no lo escribiste vos', h[0]['content'][0]['text'])
        self.assertIn('Nunca corrijas, aclares ni menciones mensajes anteriores', BASE)


class DifusionConAgenteTests(AgenteBase):
    def setUp(self):
        super().setUp()
        p = mock.patch('apps.automatizaciones.difusiones.embudo_en_horario', return_value=True)  # tests a cualquier hora
        p.start()
        self.addCleanup(p.stop)

    def test_difusion_escrita_por_el_agente_respeta_tope_y_vincula_mensajes(self):
        from apps.automatizaciones.models import Difusion, DifusionDestinatario as D
        from apps.automatizaciones import difusiones
        from apps.crm import services as crm
        LineaWhatsApp.objects.filter(pk=self.linea.pk).update(max_salientes_dia=2)
        ops = [crm.ingresar_prospecto({'telefono': f'115000009{i}', 'nombre': f'Lead{i}'}, self.embudo, 'importacion').oportunidad
               for i in range(3)]
        dif = Difusion.objects.create(nombre='Base empresas', canal=Difusion.CANAL_AGENTE,
                                      texto_wa='Presentate y ofrecé las opciones 1, 2 y 3')
        for op in ops:
            D.objects.create(difusion=dif, contacto=op.contacto, oportunidad=op)
        self.assertIsNone(difusiones.validar(dif))
        difusiones.iniciar(dif)
        claude = ClaudeFalso(respuesta(texto('Hola Lead0, soy Clara de RAS…')), respuesta(texto('Buenas Lead1! Te cuento…')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                self.captureOnCommitCallbacks(execute=True):
            difusiones.tick()
        estados = dict(D.objects.values_list('oportunidad', 'estado'))
        self.assertEqual(sorted(estados.values()), ['enviado', 'enviado', 'pendiente'])
        enviados = D.objects.filter(estado='enviado')
        self.assertTrue(all(d.mensaje_id for d in enviados))
        textos = {d.mensaje.contenido for d in enviados}
        self.assertEqual(len(textos), 2)  # un mensaje distinto para cada uno
        self.assertIn('Presentate y ofrecé', claude.llamadas[0]['messages'][-1]['content'])
        dif.refresh_from_db()
        self.assertEqual(dif.estado, Difusion.ENVIANDO)  # el tercero sigue mañana
        r = difusiones.resultados(dif)
        self.assertEqual((r['enviados'], r['pendientes']), (2, 1))

    def test_sin_agente_prendido_no_deja_enviar(self):
        from apps.automatizaciones.models import Difusion
        from apps.automatizaciones import difusiones
        self.cfg.activo = False
        self.cfg.save()
        dif = Difusion.objects.create(nombre='X', canal=Difusion.CANAL_AGENTE, texto_wa='Hola')
        self.assertIn('apagado', difusiones.validar(dif))


class RescateLineaCaidaTests(AgenteBase):
    def _chat(self, linea, tel, nombre, bot=True):
        from apps.crm import services as crm
        op = crm.ingresar_prospecto({'telefono': tel, 'nombre': nombre}, self.embudo, 'web').oportunidad
        conv = Conversacion.objects.create(linea=linea, telefono='+549' + tel, contacto=op.contacto, bot_activo=bot,
                                           ultimo_mensaje_at=timezone.now() - timedelta(hours=2))
        return conv

    def test_retoma_desde_otra_linea_con_todo_el_historial(self):
        from apps.agente import tasks
        from apps.agente.models import SeguimientoAgente
        from apps.agente.services import linea_cambio_estado
        caida = LineaWhatsApp.objects.create(nombre='Bloqueada', proveedor='evolution', agente_ia_activo=True,
                                             estado='desconectada', telefono='5491140000009')
        activo = self._chat(caida, '1150000101', 'Ana')
        Mensaje.objects.create(conversacion=activo, direccion='in', contenido='Vivo en Lanús, somos 3')
        Mensaje.objects.create(conversacion=activo, direccion='out', contenido='¡Genial! ¿Trabajás en relación de dependencia?', por_ia=True)
        derivado = self._chat(caida, '1150000102', 'Beto', bot=False)
        n = linea_cambio_estado(caida, 'conectada', 'desconectada')
        nueva = Conversacion.objects.get(continua_de=activo)
        self.assertEqual(nueva.linea, self.linea)
        self.assertTrue(nueva.bot_activo)
        activo.refresh_from_db()
        self.assertFalse(activo.bot_activo)
        self.assertFalse(Conversacion.objects.filter(continua_de=derivado).exists())  # el derivado no se toca
        seg = SeguimientoAgente.objects.get(conversacion=nueva)
        self.assertEqual(seg.tipo, 'rescate')
        SeguimientoAgente.objects.filter(pk=seg.pk).update(cuando=timezone.now() - timedelta(minutes=1))
        claude = ClaudeFalso(respuesta(texto('Hola Ana, te escribo desde el nuevo número de RAS. ¿Seguimos?')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'):
            tasks.seguimientos()
        req = claude.llamadas[0]
        textos = [b['text'] for m in req['messages'] if m['role'] != 'system' for b in m['content'] if b['type'] == 'text']
        self.assertIn('Vivo en Lanús, somos 3', textos)  # el historial del número anterior
        self.assertTrue(any(t.startswith('[Cambio de número') for t in textos))
        self.assertIn('número nuevo', req['messages'][-1]['content'])
        self.assertEqual(nueva.mensajes.filter(direccion='out', por_ia=True).count(), 1)
        self.assertTrue(activo.contacto.actividades.filter(texto__contains='retoma el chat desde').exists())
        self.assertIsNone(n)  # no había línea de reserva: igual se retomó por la otra línea del agente

    def test_sin_cupo_en_la_linea_nueva_pasa_a_manana(self):
        from apps.agente import lineas, tasks
        from apps.agente.models import SeguimientoAgente
        caida = LineaWhatsApp.objects.create(nombre='Bloqueada', proveedor='evolution', agente_ia_activo=True,
                                             estado='desconectada')
        self._chat(caida, '1150000103', 'Caro')
        LineaWhatsApp.objects.filter(pk=self.linea.pk).update(max_salientes_dia=1)
        self.linea.refresh_from_db()
        lineas.reservar_inicio(self.linea)  # el cupo de hoy ya está usado
        lineas.rescatar_chats(caida)
        seg = SeguimientoAgente.objects.get(tipo='rescate')
        SeguimientoAgente.objects.filter(pk=seg.pk).update(cuando=timezone.now() - timedelta(minutes=1))
        tasks.seguimientos()
        seg.refresh_from_db()
        self.assertFalse(seg.hecho)
        self.assertEqual(timezone.localtime(seg.cuando).date(), timezone.localdate() + timedelta(days=1))

    def test_desactivado_no_retoma(self):
        from apps.agente import lineas
        self.cfg.rescatar_chats = False
        self.cfg.save()
        caida = LineaWhatsApp.objects.create(nombre='Bloqueada', proveedor='evolution', agente_ia_activo=True, estado='desconectada')
        self._chat(caida, '1150000104', 'Dani')
        self.assertEqual(lineas.rescatar_chats(caida), 0)


class DifusionAgenteConImagenTests(AgenteBase):
    def setUp(self):
        super().setUp()
        p = mock.patch('apps.automatizaciones.difusiones.embudo_en_horario', return_value=True)  # tests a cualquier hora
        p.start()
        self.addCleanup(p.stop)

    def test_la_imagen_va_en_el_primer_mensaje_del_agente(self):
        from django.core.files.base import ContentFile
        from apps.automatizaciones.models import Difusion, DifusionDestinatario as D
        from apps.automatizaciones import difusiones
        from apps.crm import services as crm
        op = crm.ingresar_prospecto({'telefono': '1150000301', 'nombre': 'Lucas'}, self.embudo, 'importacion').oportunidad
        dif = Difusion.objects.create(nombre='Con flyer', canal=Difusion.CANAL_AGENTE, texto_wa='Presentate')
        dif.adjunto.save('flyer.png', ContentFile(b'png'), save=True)
        D.objects.create(difusion=dif, contacto=op.contacto, oportunidad=op)
        difusiones.iniciar(dif)
        claude = ClaudeFalso(respuesta(texto('Hola Lucas, te paso nuestro flyer 👇\n---\n¿Te interesa?')))
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                self.captureOnCommitCallbacks(execute=True):
            difusiones.tick()
        msgs = list(Mensaje.objects.filter(direccion='out').order_by('pk'))
        self.assertEqual(len(msgs), 2)
        self.assertEqual((msgs[0].tipo, msgs[0].contenido), ('image', 'Hola Lucas, te paso nuestro flyer 👇'))
        self.assertIn('flyer', msgs[0].media_url)
        self.assertEqual((msgs[1].tipo, msgs[1].media_url), ('text', ''))


class PayloadDerivacionTests(AgenteBase):
    def test_identifica_que_viene_del_agente_y_trae_url_de_resultado(self):
        from .tasks import payload_derivacion
        conv = self.entrante(ClaudeFalso(respuesta(texto('Hola'))))
        p = payload_derivacion(conv, 'Resumen', 'Apto')
        self.assertEqual(p['canal'], 'agente_ia')
        self.assertIn('Clara', p['canal_detalle'])
        self.assertEqual(p['callback']['eventos'], ['venta', 'no_venta'])
        self.assertIn('/api/v1/eventos/', p['callback']['url'])


class SinTextoTests(AgenteBase):
    def test_si_el_modelo_no_escribe_nada_lo_dice(self):
        from apps.agente import motor
        ctx = motor.Contexto(config=self.cfg, simulado=True, datos={})
        with self.assertRaisesRegex(motor.ErrorAgente, 'no devolvió texto'):
            motor.pensar(ctx, [{'role': 'user', 'content': 'hola'}], cliente=ClaudeFalso(respuesta()))
        # Si cerró la charla con una herramienta, no hace falta texto
        motor.pensar(ctx, [{'role': 'user', 'content': 'chau'}], cliente=ClaudeFalso(
            respuesta(tool('descartar_lead', {'motivo': 'No le interesa', 'no_contactar': False})), respuesta()))
