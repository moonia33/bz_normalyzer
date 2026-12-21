from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("suppliers", "0009_supplier_promotion"),
    ]

    operations = [
        migrations.AddField(
            model_name="supplierschedule",
            name="translation_state",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Katalogo vertimo ciklas: batch'o kalba, laukiančių kiekis, kalbos be progreso.",
            ),
        ),
    ]
