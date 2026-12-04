from django.db import migrations
from django.db.models import Q


def asignar(apps, schema_editor):
    """Lo que ya estaba cargado queda en el agente que había."""
    Config = apps.get_model('agente', 'ConfigAgente')
    modelos = [apps.get_model('agente', m) for m in ('DocumentoAgente', 'Prestador', 'EnlaceRotativo', 'TurnoAgente')]
    Linea = apps.get_model('whatsapp', 'LineaWhatsApp')
    lineas = Linea.objects.filter(Q(agente_ia_activo=True) | Q(reserva=True))
    agente = Config.objects.order_by('pk').first()
    if agente is None:
        if not (lineas.exists() or any(m.objects.exists() for m in modelos)):
            return
        agente = Config.objects.create()
    for m in modelos:
        m.objects.filter(agente=None).update(agente=agente)
    lineas.update(agente_ia=agente)


class Migration(migrations.Migration):
    """Varios agentes por cliente (2 de 3): datos."""

    dependencies = [('agente', '0009_varios_agentes'), ('whatsapp', '0013_lineawhatsapp_agente_ia')]

    operations = [migrations.RunPython(asignar, migrations.RunPython.noop)]
