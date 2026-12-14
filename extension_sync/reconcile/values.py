"""Compare effective values. Only identifiers and classifications leave this module."""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from business_layer.services.validation import validate_value
from extension_sync.schema import TYPES

MISSING = object()
EQUAL = {"EQUIVALENT", "REPRESENTATION_ONLY", "BOTH_MISSING"}


class Unresolved(ValueError):
    pass


def compatible(field, registry):
    definition = field["definition"]
    if definition.get("system"):
        return False
    if field["cardinality"] == "many":
        if definition.get("type") != "list":
            return False
        definition = definition["item"]
    expected = "text" if field.get("multiline") else TYPES[field["type"]]
    if definition["type"] != expected:
        return False
    if expected == "reference":
        target = registry.get(field["references"])
        if not target or field.get("reference") != target["key"]:
            return False
        entity_id = definition.get("reference_entity_id")
        return entity_id is None or str(entity_id) == target["businessEntityId"]
    return True


def normalize(value, field, reference, *, local, definition=None):
    """Use business validation, with exact decimal equality and ordered, recursive lists."""
    definition = definition or field["definition"]
    kind = definition["type"]
    if local and value == "":
        value = None
    if value is not None:
        if kind == "list":
            if not isinstance(value, list):
                raise ValueError
            value = [
                normalize(v, field, reference, local=local, definition=definition["item"])
                for v in value
            ]
            # Items have already been validated before conversion to comparable Python types.
            if (
                None in value
                or (definition.get("unique_items") and len(set(value)) != len(value))
                or len(value) < (definition.get("min_items") or 0)
                or definition.get("max_items") is not None
                and len(value) > definition["max_items"]
            ):
                raise ValueError
            return value
        if kind in ("reference", "source"):
            value = reference(field.get("references", "source"), value, local)
            if value is None:
                raise Unresolved
        elif kind == "decimal":
            if isinstance(value, Decimal):
                value = str(value)
            validate_value(value, definition)
            return Decimal(str(value))
        elif kind == "enum" and local:
            value = field.get("aliases", {}).get(str(value), value)
            if (
                field.get("numeric")
                and isinstance(value, str)
                and value.isascii()
                and value.isdigit()
            ):
                value = int(value)
        elif kind == "boolean" and local and type(value) is int and value in (0, 1):
            value = bool(value)
    validate_value(value, definition)
    if value is not None:
        if kind == "datetime":
            return datetime.fromisoformat(value).astimezone(UTC)
        if kind == "date":
            return date.fromisoformat(value)
    return value


def identical(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            identical(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def compare(field, local, server, reference):
    result = {}
    kind = field["definition"]["type"]
    if kind == "list":
        result.update(
            localCount=len(local) if isinstance(local, list) else None,
            serverCount=len(server) if isinstance(server, list) else None,
        )
    normalized = {}
    for side, raw in (("local", local), ("server", server)):
        if raw is MISSING:
            continue
        try:
            value = normalize(raw, field, reference, local=side == "local")
            normalized[side] = value
            if ("references" in field or kind == "source") and value is not None:
                result[side + "ReferenceIds"] = [
                    str(x) for x in (value if isinstance(value, list) else [value])
                ]
        except Unresolved:
            result[side + "Issue"] = "UNRESOLVED_REFERENCE"
        except (ValueError, TypeError, OverflowError, InvalidOperation):
            result[side + "Issue"] = "SCHEMA_MISMATCH"
    if result.get("localIssue") or result.get("serverIssue"):
        status = result.get("localIssue") or result["serverIssue"]
    elif local is MISSING:
        status = "BOTH_MISSING" if server is MISSING else "LOCAL_MISSING"
    elif server is MISSING:
        status = "SERVER_MISSING"
    elif normalized["local"] != normalized["server"]:
        status = "VALUE_DIFFERENT"
        if kind == "list":
            result["orderOnly"] = sorted(normalized["local"], key=str) == sorted(
                normalized["server"], key=str
            )
    else:
        status = "EQUIVALENT" if identical(local, server) else "REPRESENTATION_ONLY"
    return {**result, "status": status}
