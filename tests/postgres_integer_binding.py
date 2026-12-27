from contextlib import closing
import struct

from django.db import DataError, connections


def integer_binding_error(alias, field, value):
    """Use the installed driver error unless it silently changes the integer."""
    with closing(connections[alias].copy()) as reference:
        reference.settings_dict["OPTIONS"]["server_side_binding"] = True
        param = field.get_db_prep_save(value, connection=reference)
        with reference.cursor() as cursor:
            try:
                cursor.execute("SELECT %s", [param])
            except (DataError, OverflowError, struct.error) as exc:
                return exc
            assert cursor.fetchone()[0] != int(param)
            return DataError(f"{field.db_type(reference)} out of range")
