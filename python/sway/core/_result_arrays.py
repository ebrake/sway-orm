"""Carry model array intent through PostgreSQL preparation."""

from typing import Any


class ArrayResultSpec(dict[str, Any]):
    """Serialize list binding intent for text columns and keep the read hint locally."""

    def __init__(self, spec: dict[str, Any], parse: bool) -> None:
        super().__init__(spec)
        self.parse = parse
        if parse and self["kind"] in ("text", "string"):
            self["kind"] = f"list_{self['kind']}"


class ArrayRequest(bytes):
    """Carry result hints beside the packed IR. Rust reconstructs typed specs."""

    columns: dict[str, bool]
    relations: dict[str, dict[int, bool]]

    @staticmethod
    def attach(packed: bytes, ir: dict[str, Any]) -> bytes:
        hints = {
            name: spec.parse
            for name, spec in (ir.get("column_types") or {}).items()
            if isinstance(spec, ArrayResultSpec)
        }
        if not hints:
            return packed
        request = ArrayRequest(packed)
        request.columns = {
            (ir.get("output_labels") or {}).get(name, name): parse
            for name, parse in hints.items()
        }
        request.relations = {}
        for join in ir.get("joins") or ():
            request.relations[join["result_prefix"]] = {
                i: hints[ref]
                for i, col in enumerate(join["columns"])
                if (ref := f"{join['alias']}.{col['column']}") in hints
            }
        return request

    def apply(self, metadata: dict[str, Any]) -> None:
        types = metadata.get("types") or {}
        for name, parse in self.columns.items():
            types[name] = {**types.get(name, {}), "parse_array": parse}
        metadata["types"] = types
        for relation in metadata.get("relations", ()):
            specs = relation["types"]
            for i, parse in self.relations.get(relation["prefix"], {}).items():
                specs[i] = {**(specs[i] or {}), "parse_array": parse}
