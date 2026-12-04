import django.db.models.deletion
from django.db import migrations, models


def fk(nombre):
    return models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name=nombre,
                             to='agente.configagente')


class Migration(migrations.Migration):
    """Varios agentes por cliente (3 de 3): todo documento, prestador y link es de un agente."""

    dependencies = [('agente', '0010_asignar_al_agente_existente')]

    operations = [
        migrations.AlterField('documentoagente', 'agente', fk('documentos')),
        migrations.AlterField('prestador', 'agente', fk('prestadores')),
        migrations.AlterField('enlacerotativo', 'agente', fk('enlaces')),
        migrations.AlterField('enlacerotativo', 'lineas', models.ManyToManyField(
            blank=True, help_text='Vacío = todas las líneas de ese agente.', related_name='+',
            to='whatsapp.lineawhatsapp')),
    ]
