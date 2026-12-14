"""Cálculo de aportes: los casos resueltos de la guía de Axis tienen que dar igual."""
from decimal import Decimal
from unittest import mock

from .aportes import aporte, calcular
from .models import ConfigAgente, PlanAporte
from .tests import AgenteBase, ClaudeFalso, respuesta, texto, tool


class AportesBase(AgenteBase):
    def setUp(self):
        super().setUp()
        self.ras = self.cfg
        PlanAporte.objects.create(agente=self.ras, nombre='Blanco', minimo_por_persona=32000, coeficiente=Decimal('7.65'),
                                  edad_max=58, solo_amba=True, orden=0)
        PlanAporte.objects.create(agente=self.ras, nombre='Celeste', minimo_por_persona=22000, coeficiente=Decimal('7.65'),
                                  edad_max=58, solo_amba=True, nota='con coseguros', orden=1)
        from apps.crm.models import Embudo
        self.dr = ConfigAgente.objects.create(nombre='Alexia', empresa='DoctoRed', embudo=Embudo.objects.create(nombre='DR'))
        PlanAporte.objects.create(agente=self.dr, nombre='Plan 500', minimo_por_persona=20000,
                                  coeficiente=Decimal('7.038'), edad_max=59)

    def mejor(self, agente, ingresos, personas=1, edad=0, zona='amba'):
        return getattr(calcular(agente, ingresos, personas, edad, zona)[1], 'nombre', None)


class CuentasTests(AportesBase):
    def test_formulas(self):
        self.assertEqual(round(aporte('sueldo_bruto', 500000, '7.65', '0.83')), 38250)
        self.assertEqual(round(aporte('descuento_obra_social', 9000, '7.65', '0.83')), 22950)
        self.assertEqual(round(aporte('descuento_obra_social', 10000, '7.038', '0.83')), 23460)
        self.assertEqual(round(aporte('sueldo_en_mano', 347190, '7.65', '0.83')), 32000)  # el mínimo de Blanco en mano

    def test_casos_resueltos_de_la_guia(self):
        # Empleado, 35, CABA, solo, bruto 500.000 → Blanco (y Doctored 500 como alternativa)
        self.assertEqual(self.mejor(self.ras, [('sueldo_bruto', 500000)], edad=35), 'Blanco')
        self.assertEqual(self.mejor(self.dr, [('sueldo_bruto', 500000)], edad=35), 'Plan 500')
        # Empleada, 28, Lomas, recibo 9.000 → Celeste (con coseguros) o Doctored 500
        self.assertEqual(self.mejor(self.ras, [('descuento_obra_social', 9000)], edad=28), 'Celeste')
        self.assertEqual(self.mejor(self.dr, [('descuento_obra_social', 9000)], edad=28), 'Plan 500')
        # Empleado, 45, Córdoba, bruto 300.000 → RAS no aplica (solo AMBA); Doctored 500
        texto_, mejor = calcular(self.ras, [('sueldo_bruto', 300000)], 1, 45, 'otra')
        self.assertIsNone(mejor)
        self.assertIn('es solo para AMBA', texto_)
        self.assertEqual(self.mejor(self.dr, [('sueldo_bruto', 300000)], edad=45, zona='otra'), 'Plan 500')
        # Empleado, 59, CABA, bruto 450.000 → RAS no aplica por edad; Doctored 500
        self.assertIsNone(self.mejor(self.ras, [('sueldo_bruto', 450000)], edad=59))
        self.assertEqual(self.mejor(self.dr, [('sueldo_bruto', 450000)], edad=59), 'Plan 500')
        # Empleado, 30, bruto 250.000 → no llega a ninguno sin cuota
        self.assertIsNone(self.mejor(self.ras, [('sueldo_bruto', 250000)], edad=30))
        self.assertIsNone(self.mejor(self.dr, [('sueldo_bruto', 250000)], edad=30))

    def test_grupo_familiar_es_por_persona_y_suma_los_aportes(self):
        t, mejor = calcular(self.ras, [('sueldo_bruto', 500000)], 2, 35, 'amba')
        self.assertIsNone(mejor)  # 38.250 no llega a 64.000 (Blanco) ni a 44.000 (Celeste)
        self.assertIn('necesita $64.000 ($32.000 x 2)', t)
        self.assertIn('faltan $25.750', t)
        # Si la pareja también trabaja, se suman los dos aportes: 38.250 + 30.600 = 68.850
        self.assertEqual(self.mejor(self.ras, [('sueldo_bruto', 500000), ('sueldo_bruto', 400000)], 2, 35), 'Blanco')

    def test_en_mano_es_estimado_y_sin_dato_lo_pide(self):
        t, _ = calcular(self.ras, [('sueldo_en_mano', 300000)], 1, 30, 'amba')
        self.assertIn('ESTIMADO', t)
        self.assertIn('Falta el dato del ingreso', calcular(self.ras, [('sueldo_bruto', 0)], 1)[0])
        self.assertIn('si vive en AMBA', calcular(self.ras, [('sueldo_bruto', 500000)], 1, 30, 'no_se')[0])


class HerramientaTests(AportesBase):
    def test_el_agente_usa_la_herramienta_y_queda_en_la_ficha(self):
        self.linea.agente_ia = self.ras  # con dos agentes, la línea tiene que decir cuál atiende
        self.linea.save(update_fields=['agente_ia'])
        claude = ClaudeFalso(
            respuesta(tool('calcular_aporte', {'ingresos': [{'tipo': 'sueldo_bruto', 'monto': 500000}], 'personas': 1,
                                               'edad_titular': 35, 'zona': 'amba'})),
            respuesta(texto('¡Buenísimo! Con lo que ya te descuentan entrás en el Plan Blanco sin pagar cuota.')))
        conv = self.entrante(claude)
        req = claude.llamadas[0]
        self.assertIn('calcular_aporte', [t['name'] for t in req['tools']])
        self.assertIn('Blanco', req['system'][0]['text'])
        self.assertIn('ALCANZA sin cuota', claude.llamadas[1]['messages'][-1]['content'][0]['content'])
        act = conv.contacto.actividades.get(texto__startswith='Agente IA calculó el aporte')
        self.assertIn('Resultado: Blanco sin cuota', act.texto)

    def test_sin_planes_no_se_ofrece(self):
        from . import herramientas
        PlanAporte.objects.filter(agente=self.ras).update(activo=False)
        self.assertNotIn('calcular_aporte', [t['name'] for t in herramientas.definiciones(self.ras, [], [])])


class PantallaTests(AportesBase):
    def test_cargar_editar_y_probar(self):
        self.web.post(f'/agente/conocimiento/?agente={self.dr.pk}', {
            'accion': 'plan_guardar', 'nombre': 'Plan 2000 sin cuota', 'minimo_por_persona': '50000',
            'coeficiente': '7,038', 'edad_min': '18', 'edad_max': '59', 'orden': '1', 'activo': 'on'})
        p = self.dr.planes_aporte.get(nombre='Plan 2000 sin cuota')
        self.assertEqual((p.minimo_por_persona, p.coeficiente, p.solo_amba), (Decimal('50000'), Decimal('7.038'), False))
        r = self.web.post(f'/agente/conocimiento/?agente={self.dr.pk}', {'accion': 'plan_guardar', 'nombre': 'X',
                                                                         'minimo_por_persona': '0', 'coeficiente': '7'},
                          follow=True)
        self.assertContains(r, 'Completá el nombre')
        self.web.post(f'/agente/conocimiento/?agente={self.dr.pk}', {'accion': 'factor_en_mano', 'factor_en_mano': '0,8'})
        self.dr.refresh_from_db()
        self.assertEqual(self.dr.factor_en_mano, Decimal('0.80'))
        r = self.web.get(f'/agente/conocimiento/?agente={self.ras.pk}&aporte_tipo=descuento_obra_social'
                         f'&aporte_monto=9000&aporte_personas=1&aporte_edad=28&aporte_zona=amba')
        self.assertContains(r, 'Mejor opción sin cuota: Celeste')
        self.web.post(f'/agente/conocimiento/?agente={self.dr.pk}', {'accion': 'plan_borrar', 'plan': p.pk})
        self.assertFalse(PlanAporte.objects.filter(pk=p.pk).exists())
