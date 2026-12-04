"""Dos agentes en la misma empresa: cada uno con su marca, su embudo y su número."""
from unittest import mock

from django.utils import timezone

from apps.crm import services as crm
from apps.crm.models import Embudo, Etapa, Oportunidad
from apps.whatsapp.models import Conversacion, LineaWhatsApp, Mensaje

from . import lineas, services
from .models import ConfigAgente, DocumentoAgente, Prestador, SeguimientoAgente, TurnoAgente
from .tests import AgenteBase, ClaudeFalso, respuesta, texto, tool


class DosAgentesBase(AgenteBase):
    def setUp(self):
        super().setUp()
        self.emb_dr = Embudo.objects.create(nombre='DOCTORED')
        self.et_dr = [Etapa.objects.create(embudo=self.emb_dr, nombre=n, orden=i) for i, n in enumerate(['Nuevo', 'Derivado'])]
        self.dr = ConfigAgente.objects.create(nombre='Sol', empresa='DoctoRed', activo=True, embudo=self.emb_dr,
                                              etapa_derivado=self.et_dr[1], demora_segundos=0)
        LineaWhatsApp.objects.filter(pk=self.linea.pk).update(agente_ia=self.cfg)
        self.linea.refresh_from_db()
        # Sin embudo en la línea: manda el del agente
        self.linea_dr = LineaWhatsApp.objects.create(nombre='DR 1', proveedor='demo', agente_ia_activo=True, agente_ia=self.dr,
                                                     estado='conectada')

    def escribe(self, linea, claude, **kw):
        original, self.linea = self.linea, linea
        try:
            return self.entrante(claude, **kw)
        finally:
            self.linea = original

    def iniciar(self, op, claude, **kw):
        with mock.patch('apps.agente.motor._cliente', return_value=claude), \
                mock.patch('django.conf.settings.ANTHROPIC_API_KEY', 'sk-test'), \
                self.captureOnCommitCallbacks(execute=True):
            return services.iniciar_chat(op, **kw)


class RuteoTests(DosAgentesBase):
    def test_cada_numero_contesta_con_su_marca_y_en_su_embudo(self):
        DocumentoAgente.objects.create(agente=self.cfg, titulo='Planes', texto='Plan Celeste de RAS')
        DocumentoAgente.objects.create(agente=self.dr, titulo='Planes', texto='Plan Uno de DoctoRed')
        c1, c2 = ClaudeFalso(respuesta(texto('Soy Clara'))), ClaudeFalso(respuesta(texto('Soy Sol')))
        ras = self.escribe(self.linea, c1, wa_id='R1')
        dr = self.escribe(self.linea_dr, c2, wa_id='D1')
        self.assertEqual(ras.contacto, dr.contacto)  # una sola persona, dos oportunidades
        self.assertEqual(set(ras.contacto.oportunidades.values_list('embudo', flat=True)), {self.embudo.pk, self.emb_dr.pk})
        s1, s2 = c1.llamadas[0]['system'][0]['text'], c2.llamadas[0]['system'][0]['text']
        self.assertIn('Plan Celeste', s1)
        self.assertNotIn('DoctoRed', s1)
        self.assertIn('Plan Uno', s2)
        self.assertNotIn('Plan Celeste', s2)
        self.assertEqual(TurnoAgente.objects.get(conversacion=dr).agente, self.dr)
        self.assertEqual(TurnoAgente.objects.get(conversacion=dr).oportunidad.embudo, self.emb_dr)

    def test_deriva_solo_su_oportunidad(self):
        self.escribe(self.linea_dr, ClaudeFalso(respuesta(texto('Hola'))), wa_id='D1')
        conv = self.escribe(self.linea, ClaudeFalso(
            respuesta(tool('derivar_a_asesor', {'resumen': 'x', 'motivo': 'y'})), respuesta(texto('Listo'))), wa_id='R1')
        self.assertEqual(conv.contacto.oportunidades.get(embudo=self.embudo).etapa, self.etapas[-1])
        self.assertNotEqual(conv.contacto.oportunidades.get(embudo=self.emb_dr).etapa, self.et_dr[1])
        self.assertTrue(Conversacion.objects.get(linea=self.linea_dr).bot_activo)

    def test_escribe_primero_el_agente_del_embudo_y_desde_su_linea(self):
        op = crm.ingresar_prospecto({'telefono': '1150000401', 'nombre': 'Leo'}, self.emb_dr, 'importacion').oportunidad
        ok, detalle, _ = self.iniciar(op, ClaudeFalso(respuesta(texto('Hola Leo, soy Sol'))))
        self.assertTrue(ok, detalle)
        self.assertEqual(Conversacion.objects.get().linea, self.linea_dr)
        # La misma persona está en la base de RAS: no le escribe otro número
        op2 = crm.ingresar_prospecto({'telefono': '1150000401'}, self.embudo, 'importacion').oportunidad
        ok, detalle, reintentar = self.iniciar(op2, ClaudeFalso())
        self.assertEqual((ok, reintentar), (False, False))
        self.assertIn('Sol', detalle)
        # Pero si escribe a ese número, le contesta
        self.escribe(self.linea, ClaudeFalso(respuesta(texto('Soy Clara'))), tel='5491150000401', wa_id='R9')
        self.assertTrue(Mensaje.objects.filter(conversacion__linea=self.linea, por_ia=True).exists())

    def test_embudo_sin_agente(self):
        otro = Embudo.objects.create(nombre='Otro')
        Etapa.objects.create(embudo=otro, nombre='Nuevo')
        op = crm.ingresar_prospecto({'telefono': '1150000402'}, otro, 'importacion').oportunidad
        ok, detalle, _ = self.iniciar(op, ClaudeFalso())
        self.assertFalse(ok)
        self.assertIn('Ningún agente', detalle)

    def test_difusion_avisa_si_falta_o_esta_apagado_el_agente_del_embudo(self):
        from apps.automatizaciones import difusiones
        from apps.automatizaciones.models import Difusion
        crm.ingresar_prospecto({'telefono': '1150000403'}, self.emb_dr, 'importacion')
        dif = difusiones.crear(self.admin, Oportunidad.objects.filter(embudo=self.emb_dr))
        dif.canal, dif.texto_wa = Difusion.CANAL_AGENTE, 'Presentate'
        self.assertIsNone(difusiones.validar(dif))
        ConfigAgente.objects.filter(pk=self.dr.pk).update(activo=False)
        self.assertIn('DoctoRed', difusiones.validar(dif))

    def test_presupuesto_por_agente(self):
        TurnoAgente.objects.create(agente=self.cfg, modelo='x', costo=999)
        c = ClaudeFalso(respuesta(texto('Hola')))
        self.escribe(self.linea, ClaudeFalso(), wa_id='R1')  # RAS llegó a su tope: no responde
        self.escribe(self.linea_dr, c, wa_id='D1')
        self.assertEqual(len(c.llamadas), 1)

    def test_mensajes_automaticos_salen_por_la_linea_de_la_marca(self):
        from apps.whatsapp.services import linea_para
        c = self.escribe(self.linea, ClaudeFalso(respuesta(texto('Hola'))), wa_id='R1').contacto
        op = crm.ingresar_prospecto({'telefono': c.telefono}, self.emb_dr, 'importacion').oportunidad
        self.assertEqual(linea_para(c, op), self.linea_dr)


class LineasTests(DosAgentesBase):
    def test_la_reserva_y_el_rescate_no_cruzan_marcas(self):
        ajena = LineaWhatsApp.objects.create(nombre='Reserva RAS', proveedor='demo', reserva=True, agente_ia=self.cfg,
                                             agente_ia_activo=True, estado='conectada')
        conv = self.escribe(self.linea_dr, ClaudeFalso(respuesta(texto('Hola'))), wa_id='D1')
        Conversacion.objects.filter(pk=conv.pk).update(ultimo_entrante_at=timezone.now())
        self.assertIsNone(lineas.linea_caida(self.linea_dr))
        ajena.refresh_from_db()
        self.assertTrue(ajena.reserva)
        self.assertFalse(SeguimientoAgente.objects.filter(tipo='rescate').exists())
        libre = LineaWhatsApp.objects.create(nombre='Reserva libre', proveedor='demo', reserva=True, estado='conectada')
        self.assertEqual(lineas.linea_caida(self.linea_dr), libre)
        libre.refresh_from_db()
        self.assertEqual((libre.agente_ia, libre.agente_ia_activo, libre.reserva), (self.dr, True, False))

    def test_asignar_linea_apaga_n8n(self):
        l = LineaWhatsApp.objects.create(nombre='Vieja', proveedor='demo', bot_n8n_activo=True, bot_n8n_url='https://n8n.test/x')
        self.web.post(f'/agente/lineas/?agente={self.cfg.pk}', {'accion': 'linea', 'linea': l.pk, 'agente_ia': self.dr.pk})
        l.refresh_from_db()
        self.assertEqual((l.agente_ia, l.agente_ia_activo, l.bot_n8n_activo), (self.dr, True, False))
        self.web.post(f'/agente/lineas/?agente={self.cfg.pk}', {'accion': 'linea', 'linea': l.pk, 'agente_ia': ''})
        l.refresh_from_db()
        self.assertEqual((l.agente_ia, l.agente_ia_activo), (None, False))


class PantallasTests(DosAgentesBase):
    def test_todas_las_pantallas_por_agente(self):
        Prestador.objects.create(agente=self.dr, nombre='CLINICA DR', localidad='X', provincia='Y')
        for p in ('', 'agentes/', 'conocimiento/', 'conocimiento/nuevo/', 'prestadores/', 'lineas/', 'simulador/', 'registro/'):
            for a in (self.cfg, self.dr):
                r = self.web.get(f'/agente/{p}?agente={a.pk}')
                self.assertEqual(r.status_code, 200, p)
                self.assertContains(r, f'{a.nombre} · {a.empresa}')
        self.assertContains(self.web.get(f'/agente/prestadores/?agente={self.dr.pk}'), 'CLINICA DR')
        self.assertNotContains(self.web.get(f'/agente/prestadores/?agente={self.cfg.pk}'), 'CLINICA DR')
        # Sin ?agente= vuelve al último que se vio, con el agente en la URL
        self.assertRedirects(self.web.get('/agente/registro/?dias=1'), f'/agente/registro/?dias=1&agente={self.cfg.pk}')

    def test_documento_de_un_agente_no_se_abre_desde_otro(self):
        self.web.post(f'/agente/conocimiento/nuevo/?agente={self.dr.pk}', {'titulo': 'T', 'texto': 'x', 'orden': 0, 'activo': 'on'})
        d = DocumentoAgente.objects.get()
        self.assertEqual(d.agente, self.dr)
        self.assertEqual(self.web.get(f'/agente/conocimiento/{d.pk}/?agente={self.cfg.pk}').status_code, 404)

    def test_no_comparten_embudo_y_las_keys_son_de_todos(self):
        from .claves import clave
        from .views import ConfigForm
        f = ConfigForm({'embudo': self.embudo.pk}, instance=self.dr)
        f.is_valid()
        self.assertIn('ya trabaja', str(f.errors['embudo']))
        f = ConfigForm({}, instance=ConfigAgente.objects.get(pk=self.dr.pk))
        f.is_valid()
        self.assertIn('embudo', f.errors)
        ConfigAgente.objects.filter(pk=self.cfg.pk).update(anthropic_api_key='')
        c = ConfigAgente.get()
        c.anthropic_api_key = 'sk-compartida'
        c.save()
        self.assertEqual(clave('anthropic', self.dr)[0], 'sk-compartida')
        self.web.post(f'/agente/agentes/?agente={self.dr.pk}', {'accion': 'borrar', 'borrar': self.cfg.pk})
        self.assertEqual(ConfigAgente.objects.get(), self.dr)
        self.assertEqual(ConfigAgente.get().anthropic_api_key, 'sk-compartida')
        self.linea.refresh_from_db()
        self.assertFalse(self.linea.agente_ia_activo)  # su número no pasa solo a la otra marca


class CrearAgenteTests(AgenteBase):
    def test_crear_el_segundo(self):
        e = Embudo.objects.create(nombre='DOCTORED')
        self.assertNotContains(self.web.get('/agente/'), '?agente=')
        self.web.post('/agente/agentes/', {'nombre': 'Sol', 'empresa': 'DoctoRed', 'embudo': self.embudo.pk})
        self.assertEqual(ConfigAgente.objects.count(), 1)  # ese embudo ya es del primero
        r = self.web.post('/agente/agentes/', {'nombre': 'Sol', 'empresa': 'DoctoRed', 'embudo': e.pk}, follow=True)
        self.assertContains(r, 'Sol · DoctoRed')
        nuevo = ConfigAgente.objects.get(nombre='Sol')
        self.assertFalse(nuevo.activo)
        self.assertEqual(nuevo.instrucciones, '')
        self.linea.refresh_from_db()
        self.assertEqual(self.linea.agente_ia, self.cfg)  # la línea que ya andaba sigue con el primero
