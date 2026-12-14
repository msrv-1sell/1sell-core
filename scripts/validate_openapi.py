import argparse
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

import yaml


CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
CONTRACT_VERSION = "0.1.39"
HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


class ContractError(ValueError):
    pass


class ContractLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node)
            if key in seen:
                raise ContractError(f"Duplicate YAML key {key!r} at {key_node.start_mark}")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def references(document):
    if isinstance(document, dict):
        if "$ref" in document:
            yield document["$ref"]
        for value in document.values():
            yield from references(value)
    elif isinstance(document, list):
        for value in document:
            yield from references(value)


def validate_operation_ids(spec):
    operation_ids = {}
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        raise ContractError("The OpenAPI document has no paths map")
    for path, path_item in paths.items():
        for method, operation in path_item.items():
            if method not in HTTP_METHODS:
                continue
            operation_id = operation.get("operationId")
            location = f"{method.upper()} {path}"
            if not isinstance(operation_id, str) or not operation_id.strip():
                raise ContractError(f"Missing operationId for {location}")
            if operation_id in operation_ids:
                raise ContractError(
                    f"Duplicate operationId {operation_id!r} for {operation_ids[operation_id]} and {location}"
                )
            operation_ids[operation_id] = location


def local_reference(reference, path, root):
    if not isinstance(reference, str) or not reference:
        raise ContractError(f"Invalid $ref {reference!r} in {path}")
    filename, _, fragment = reference.partition("#")
    url = urlsplit(filename)
    relative = Path(unquote(url.path))
    if url.scheme or url.netloc or url.query or relative.is_absolute():
        raise ContractError(f"Expected a relative local reference, got {reference!r} in {path}")
    target = (path.parent / relative).resolve() if filename else path
    if not target.is_relative_to(root) or not target.is_file():
        raise ContractError(f"Invalid local reference {reference!r} in {path}")
    return target, unquote(fragment)


def check_pointer(document, pointer):
    if not pointer:
        return
    if not pointer.startswith("/") or re.search(r"~(?![01])", pointer):
        raise KeyError(pointer)
    for part in pointer[1:].split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(document, dict):
            document = document[key]
        elif isinstance(document, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            document = document[int(key)]
        else:
            raise KeyError(key)


def validate_contract(source: Path, expected_version: str = CONTRACT_VERSION):
    source = source.resolve()
    root = source.parent.parent if source.parent.name == "http" else source.parent
    documents = {}

    def load(path):
        if path not in documents:
            documents[path] = yaml.load(path.read_bytes(), Loader=ContractLoader)
        return documents[path]

    spec = load(source)
    if not isinstance(spec, dict) or spec.get("openapi") != "3.0.3":
        raise ContractError(f"Expected an OpenAPI 3.0.3 document at {source}")
    version = spec.get("info", {}).get("version")
    if version != expected_version:
        raise ContractError(f"Expected contract version {expected_version}, got {version!r} at {source}")
    validate_operation_ids(spec)

    pending = [source, *sorted((root / "schemas/dto").rglob("*.yaml"))]
    visited = set()
    while pending:
        path = pending.pop().resolve()
        if path in visited:
            continue
        if not path.is_relative_to(root):
            raise ContractError(f"Contract document {path} lies outside the contract tree")
        visited.add(path)
        for reference in references(load(path)):
            target, pointer = local_reference(reference, path, root)
            try:
                check_pointer(load(target), pointer)
            except (KeyError, IndexError) as exc:
                raise ContractError(f"Unresolved JSON pointer in {reference!r} from {path}") from exc
            if target not in visited:
                pending.append(target)
    return spec, visited


def main():
    parser = argparse.ArgumentParser(description="Validate Core OpenAPI and its local schema files")
    parser.add_argument("source", nargs="?", type=Path, default=CONTRACTS / "http/core.openapi.yaml")
    parser.add_argument("--expected-version", default=CONTRACT_VERSION)
    args = parser.parse_args()
    try:
        spec, documents = validate_contract(args.source, args.expected_version)
    except (ContractError, OSError, yaml.YAMLError) as exc:
        parser.error(str(exc))
    print(f"Core OpenAPI {spec['info']['version']} verified ({len(documents)} documents)")


if __name__ == "__main__":
    main()
