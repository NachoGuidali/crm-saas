import django.db.models.deletion
from django.db import migrations, models


def fk(nombre):
    return models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name=nombre,
                             to='agente.configagente')


class Migration(migrations.Migration):
    """Varios agentes por cliente (1 de 3): vínculos, todavía opcionales."""

    dependencies = [('agente', '0008_prestador')]

    operations = [
        migrations.AlterModelOptions(name='configagente', options={'ordering': ['pk'], 'verbose_name': 'Agente IA'}),
        migrations.AddField('documentoagente', 'agente', fk('documentos')),
        migrations.AddField('prestador', 'agente', fk('prestadores')),
        migrations.AddField('enlacerotativo', 'agente', fk('enlaces')),
        migrations.AddField('turnoagente', 'agente', models.ForeignKey(
            blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='turnos',
            to='agente.configagente')),
    ]
