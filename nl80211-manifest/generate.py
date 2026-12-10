# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: ISC

#!/usr/bin/env python3
"""Generate a compiler-resolved NL80211/vendor numeric manifest.

The parser discovers enum *symbol names* and namespaces from preprocessed C.
It never evaluates enum expressions. Values are resolved by compiling constants
with the selected compiler and reading the resulting assembly, so explicit
assignments, aliases, expressions, and active preprocessor conditionals follow
the exact headers and flags used by the build.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TOKEN_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*|"
    r"0[xX][0-9A-Fa-f]+(?:[uUlL]+)?|\d+(?:[uUlL]+)?|"
    r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|"
    r"<<|>>|<=|>=|==|!=|&&|\|\||\+\+|--|->|"
    r"[{}()\[\],;=:+\-*/%&|^~!<>?.]"
)


class ManifestError(RuntimeError):
    pass


@dataclass(frozen=True)
class EnumDef:
    tag: str
    symbols: Tuple[str, ...]
    normalized_body: str


def run(cmd: Sequence[str], *, input_text: Optional[str] = None) -> str:
    proc = subprocess.run(
        list(cmd),
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode:
        raise ManifestError(
            "command failed ({}):\n{}".format(
                " ".join(shlex.quote(x) for x in cmd), proc.stderr.strip()
            )
        )
    return proc.stdout


def compiler_command(cc: str) -> List[str]:
    words = shlex.split(cc)
    if not words:
        raise ManifestError("empty compiler command")
    return words


def preprocess_header(cc: str, header: Path, cpp_flags: Sequence[str], work: Path) -> str:
    wrapper = work / (header.name + ".manifest-preprocess.c")
    wrapper.write_text('#include "{}"\n'.format(header.resolve()), encoding="utf-8")
    cmd = compiler_command(cc) + ["-E", "-P", "-x", "c", *cpp_flags, str(wrapper)]
    return run(cmd)


def tokenize(source: str) -> List[str]:
    return TOKEN_RE.findall(source)


def _matching_brace(tokens: Sequence[str], start: int) -> int:
    depth = 0
    for idx in range(start, len(tokens)):
        if tokens[idx] == "{":
            depth += 1
        elif tokens[idx] == "}":
            depth -= 1
            if depth == 0:
                return idx
    raise ManifestError("unterminated enum declaration")


def _enum_entries(body: Sequence[str]) -> Tuple[Tuple[str, ...], str]:
    entries: List[List[str]] = []
    current: List[str] = []
    paren = bracket = brace = 0
    for tok in body:
        if tok == "(" :
            paren += 1
        elif tok == ")":
            paren -= 1
        elif tok == "[":
            bracket += 1
        elif tok == "]":
            bracket -= 1
        elif tok == "{":
            brace += 1
        elif tok == "}":
            brace -= 1
        if tok == "," and paren == 0 and bracket == 0 and brace == 0:
            if current:
                entries.append(current)
            current = []
        else:
            current.append(tok)
    if current:
        entries.append(current)

    symbols: List[str] = []
    normalized: List[str] = []
    for entry in entries:
        if not entry:
            continue
        name = entry[0]
        if not IDENT_RE.match(name):
            raise ManifestError("cannot identify enum symbol in: {}".format(" ".join(entry)))
        symbols.append(name)
        normalized.append(" ".join(entry))
    return tuple(symbols), ",".join(normalized)


def parse_enums(preprocessed: str) -> Dict[str, EnumDef]:
    tokens = tokenize(preprocessed)
    enums: Dict[str, EnumDef] = {}
    anonymous_index = 0
    idx = 0
    while idx < len(tokens):
        if tokens[idx] != "enum":
            idx += 1
            continue
        pos = idx + 1
        tag: Optional[str] = None
        if pos < len(tokens) and IDENT_RE.match(tokens[pos]):
            tag = tokens[pos]
            pos += 1
        if pos >= len(tokens) or tokens[pos] != "{":
            idx += 1
            continue
        end = _matching_brace(tokens, pos)
        symbols, normalized = _enum_entries(tokens[pos + 1 : end])
        if not symbols:
            idx = end + 1
            continue
        if tag is None:
            tag = "__anonymous_enum_{}".format(anonymous_index)
            anonymous_index += 1
        if tag in enums:
            raise ManifestError("duplicate enum tag discovered: {}".format(tag))
        enums[tag] = EnumDef(tag, symbols, normalized)
        idx = end + 1
    return enums


def require_enum(enums: Mapping[str, EnumDef], tag: str, header: Path) -> EnumDef:
    try:
        return enums[tag]
    except KeyError as exc:
        raise ManifestError("required enum '{}' not found in {}".format(tag, header)) from exc


def excluded(name: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    return any(pattern.search(name) for pattern in patterns)


def filter_symbols(symbols: Iterable[str], exclude_patterns: Sequence[str]) -> List[str]:
    compiled = [re.compile(pattern) for pattern in exclude_patterns]
    return [name for name in symbols if not excluded(name, compiled)]


def compiler_byte_order(cc: str, cpp_flags: Sequence[str]) -> str:
    """Determine byte order using the target compiler and the probe's flags."""
    source = """\
#if defined(__BYTE_ORDER__) && defined(__ORDER_LITTLE_ENDIAN__) && \\
    __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
little
#elif defined(__BYTE_ORDER__) && defined(__ORDER_BIG_ENDIAN__) && \\
    __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
big
#else
#error unsupported target byte order
#endif
"""
    cmd = compiler_command(cc) + ["-E", "-P", "-x", "c", *cpp_flags, "-"]
    byte_order = run(cmd, input_text=source).strip()
    if byte_order not in ("little", "big"):
        raise ManifestError("cannot determine target byte order: {}".format(byte_order))
    return byte_order


def resolve_values(
    cc: str,
    header: Path,
    symbols: Sequence[str],
    cpp_flags: Sequence[str],
    work: Path,
) -> Dict[str, int]:
    if len(symbols) != len(set(symbols)):
        raise ManifestError("duplicate symbolic names passed to compiler probe")
    source = work / (header.name + ".manifest-values.c")
    assembly = work / (header.name + ".manifest-values.s")
    lines = ['#include "{}"'.format(header.resolve())]
    for index, symbol in enumerate(symbols):
        lines.append(
            "__attribute__((used)) volatile const unsigned long long "
            "nlmanifest_value_{:06d} = (unsigned long long) ({});".format(index, symbol)
        )
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cmd = compiler_command(cc) + [
        "-S",
        "-fno-lto",
        "-x",
        "c",
        *cpp_flags,
        str(source),
        "-o",
        str(assembly),
    ]
    run(cmd)
    asm_lines = assembly.read_text(encoding="utf-8", errors="replace").splitlines()
    found: Dict[int, int] = {}
    split_values: Dict[int, Tuple[int, int]] = {}
    label_re = re.compile(r"^nlmanifest_value_(\d{6}):$")
    value_re = re.compile(r"^\.(quad|xword|8byte|word|long|4byte)\s+(.+)$")
    zero_re = re.compile(r"^\.(?:zero|space)\s+(4|8|0x4|0x8)(?:\s*,\s*(?:0|0x0))?\s*$")
    current: Optional[int] = None
    words: List[int] = []
    for line in asm_lines:
        line = re.split(r"[#@;]|//", line, maxsplit=1)[0].strip()
        match = label_re.match(line)
        if match:
            current = int(match.group(1))
            words = []
            continue
        if line.endswith(":") or line.startswith(".size"):
            current = None
            words = []
            continue
        if current is None:
            continue
        match = value_re.match(line)
        if match:
            width = 8 if match.group(1) in ("quad", "xword", "8byte") else 4
            operands = match.group(2).split(",")
        else:
            match = zero_re.match(line)
            if not match:
                continue
            width = int(match.group(1), 0)
            operands = ["0"]
        values: List[int] = []
        for operand in operands:
            raw = re.sub(r"[uUlL]+$", "", operand.strip())
            try:
                values.append(int(raw, 0))
            except ValueError as exc:
                raise ManifestError("unresolved assembly value '{}': {}".format(raw, line)) from exc
        if width == 8:
            if words or len(values) != 1:
                raise ManifestError("invalid 64-bit assembly value: {}".format(line))
            if values[0] < -(1 << 63) or values[0] >= (1 << 64):
                raise ManifestError("invalid 64-bit assembly value: {}".format(line))
            found[current] = values[0] & 0xFFFFFFFFFFFFFFFF
            current = None
        else:
            if any(value < -(1 << 31) or value >= (1 << 32) for value in values):
                raise ManifestError("invalid 32-bit assembly value: {}".format(line))
            words.extend(value & 0xFFFFFFFF for value in values)
            if len(words) > 2:
                raise ManifestError("too many words in 64-bit assembly value: {}".format(line))
            if len(words) == 2:
                split_values[current] = (words[0], words[1])
                current = None

    if split_values:
        # 32-bit ARM emits 64-bit constants as two words in target memory order.
        byte_order = compiler_byte_order(cc, cpp_flags)
        for index, (first, second) in split_values.items():
            low, high = (first, second) if byte_order == "little" else (second, first)
            found[index] = low | (high << 32)

    missing = [symbols[i] for i in range(len(symbols)) if i not in found]
    if missing:
        raise ManifestError("compiler probe did not resolve: {}".format(", ".join(missing[:20])))
    return {symbol: found[index] for index, symbol in enumerate(symbols)}


def namespace_key(tag: str) -> str:
    if tag.startswith("__anonymous_enum_"):
        raise ManifestError("vendor attribute namespace must use a named enum")
    return tag.upper()


def select_vendor_namespaces(
    enums: Mapping[str, EnumDef], patterns: Sequence[str], excluded_tags: Sequence[str]
) -> Dict[str, EnumDef]:
    regexes = [re.compile(pattern) for pattern in patterns]
    excluded_set = set(excluded_tags)
    selected: Dict[str, EnumDef] = {}
    for tag, enum in enums.items():
        if tag in excluded_set:
            continue
        if any(regex.search(tag) for regex in regexes):
            selected[namespace_key(tag)] = enum
    return selected


def _normalized_suffix(value: str) -> str:
    value = re.sub(r"^QCA_(?:WLAN_)?VENDOR_ATTR_", "", value)
    value = re.sub(r"^QCA_NL80211_VENDOR_SUBCMD_", "", value)
    value = re.sub(r"^(?:GET|SET)_", "", value)
    value = re.sub(r"_(?:COMMAND|CMD|EVENT)$", "", value)
    return value


def associate_namespaces(
    subcommands: Sequence[str], namespace_names: Sequence[str], overrides: Mapping[str, str]
) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for command in subcommands:
        if command in overrides:
            namespace = overrides[command]
            if namespace not in namespace_names:
                raise ManifestError(
                    "configured namespace '{}' for '{}' is missing".format(namespace, command)
                )
            result[command] = namespace
            continue
        suffix = _normalized_suffix(command)
        matches = [name for name in namespace_names if _normalized_suffix(name) == suffix]
        if len(matches) == 1:
            result[command] = matches[0]
    return result


def canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def resolved_namespaces(cc, header, enums, exclude_patterns, cpp_flags, work):
    """Resolve each enum separately to preserve independently numbered namespaces."""
    result = {}
    for tag, enum in sorted(enums.items()):
        names = filter_symbols(enum.symbols, exclude_patterns)
        values = resolve_values(cc, header, names, cpp_flags, work)
        result[tag] = {
            name: values[name] for name in sorted(names, key=lambda x: (values[x], x))
        }
    return result


def namespace_delta(current, baseline):
    result = {}
    for namespace, entries in current.items():
        previous = baseline.get(namespace, {})
        changed = {name: value for name, value in entries.items()
                   if previous.get(name) != value}
        if changed:
            result[namespace] = changed
    return result


def ordered_symbol_map(
    names: Sequence[str], values: Mapping[str, int], origins: Optional[Mapping[str, str]] = None
) -> Dict[str, object]:
    output: Dict[str, object] = {}
    for name in sorted(names, key=lambda item: (values[item], item)):
        if origins is None:
            output[name] = values[name]
            continue
        item: Dict[str, object] = {"value": values[name]}
        item["origin"] = origins[name]
        output[name] = item
    return output


def classify_standard(
    names: Sequence[str], values: Mapping[str, int], baseline: Optional[Mapping[str, int]]
) -> Dict[str, str]:
    if baseline is None:
        return {name: "unknown" for name in names}
    return {
        name: "upstream" if baseline.get(name) == values[name] else "private"
        for name in names
    }


def load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError("cannot load JSON config {}: {}".format(path, exc)) from exc


def kconfig_cpp_flags(path: Path) -> List[str]:
    flags: List[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if not IDENT_RE.match(name):
            continue
        if value == "y":
            flags.append("-D{}=1".format(name))
        elif value == "m":
            flags.append("-D{}_MODULE=1".format(name))
        elif re.fullmatch(r"-?(?:0[xX][0-9A-Fa-f]+|\d+)", value):
            flags.append("-D{}={}".format(name, value))
        elif len(value) >= 2 and value[0] == value[-1] == '"':
            flags.append("-D{}={}".format(name, value))
    return flags


def extract_enum_set(
    cc: str,
    header: Path,
    tags: Sequence[str],
    exclude_patterns: Sequence[str],
    cpp_flags: Sequence[str],
    work: Path,
) -> Tuple[Dict[str, EnumDef], Dict[str, int], Dict[str, str]]:
    preprocessed = preprocess_header(cc, header, cpp_flags, work)
    enums = parse_enums(preprocessed)
    selected = [require_enum(enums, tag, header) for tag in tags]
    names: List[str] = []
    normalized: Dict[str, str] = {}
    for enum in selected:
        names.extend(filter_symbols(enum.symbols, exclude_patterns))
        normalized[enum.tag] = enum.normalized_body
    if len(names) != len(set(names)):
        raise ManifestError(
            "duplicate symbolic definition in selected enums from {}".format(header)
        )
    values = resolve_values(cc, header, names, cpp_flags, work)
    return enums, values, normalized


def generate(args: argparse.Namespace) -> Dict[str, object]:
    config_path = Path(args.config).resolve()
    config = load_json(config_path)
    if not isinstance(config, dict):
        raise ManifestError("top-level config must be an object")
    schema_version = int(config.get("schema_version", 0))
    if schema_version != 1:
        raise ManifestError("unsupported schema_version {}".format(schema_version))
    standard = config["standard"]
    vendors_cfg = config["vendors"]
    include_origin = config.get("include_origin", True)
    delta_baseline = None
    if config.get("baseline_file"):
        delta_baseline = load_json(config_path.parent / config["baseline_file"])
    nl_header = Path(args.nl80211_header).resolve()
    explicit_cpp_flags = list(args.cpp_flag or [])
    cpp_flags = list(explicit_cpp_flags)
    if args.build_config:
        cpp_flags.extend(kconfig_cpp_flags(Path(args.build_config)))

    with tempfile.TemporaryDirectory(prefix="nl80211-manifest-", dir=args.work_dir) as tmp:
        work = Path(tmp)
        std_enums, std_values, std_normalized = extract_enum_set(
            args.cc,
            nl_header,
            [standard["commands_enum"], standard["attributes_enum"]],
            config["sentinel_exclude_patterns"],
            cpp_flags,
            work,
        )
        command_enum = require_enum(std_enums, standard["commands_enum"], nl_header)
        attr_enum = require_enum(std_enums, standard["attributes_enum"], nl_header)
        commands = filter_symbols(command_enum.symbols, config["sentinel_exclude_patterns"])
        attributes = filter_symbols(attr_enum.symbols, config["sentinel_exclude_patterns"])
        extra_attributes = standard.get("extra_attributes", [])
        for name in extra_attributes:
            owners = [enum.tag for enum in std_enums.values() if name in enum.symbols]
            if len(owners) != 1:
                raise ManifestError(
                    "extra standard attribute '{}' must resolve to exactly one enum; found {}".format(
                        name, len(owners)
                    )
                )
        unresolved_extras = [name for name in extra_attributes if name not in std_values]
        if unresolved_extras:
            std_values.update(
                resolve_values(args.cc, nl_header, unresolved_extras, cpp_flags, work)
            )
        attributes.extend(name for name in extra_attributes if name not in attributes)

        baseline_values: Optional[Dict[str, int]] = None
        if args.upstream_nl80211_header:
            baseline_header = Path(args.upstream_nl80211_header).resolve()
            baseline_preprocessed = preprocess_header(args.cc, baseline_header, cpp_flags, work)
            baseline_enums = parse_enums(baseline_preprocessed)
            baseline_names: List[str] = []
            for tag in [standard["commands_enum"], standard["attributes_enum"]]:
                if tag in baseline_enums:
                    baseline_names.extend(
                        filter_symbols(
                            baseline_enums[tag].symbols, config["sentinel_exclude_patterns"]
                        )
                    )
            baseline_values = resolve_values(
                args.cc, baseline_header, sorted(set(baseline_names)), cpp_flags, work
            )

        cmd_origins = classify_standard(commands, std_values, baseline_values)
        attr_origins = classify_standard(attributes, std_values, baseline_values)
        standard_namespaces = {}
        if config.get("include_enum_namespaces", False):
            selected = {
                tag: enum for tag, enum in std_enums.items()
                if tag not in (standard["commands_enum"], standard["attributes_enum"])
                and tag.startswith("nl80211_")
            }
            standard_namespaces = resolved_namespaces(
                args.cc, nl_header, selected, config["sentinel_exclude_patterns"],
                cpp_flags, work,
            )
        vendor_output: Dict[str, object] = {}
        vendor_normalized: Dict[str, object] = {}

        supplied_vendor_headers = {}
        for item in args.vendor_header or []:
            if "=" not in item:
                raise ManifestError("--vendor-header must use NAME=PATH")
            name, path = item.split("=", 1)
            supplied_vendor_headers[name] = Path(path).resolve()

        for vendor_cfg in vendors_cfg:
            vendor_name = vendor_cfg["name"]
            if vendor_name not in supplied_vendor_headers:
                raise ManifestError(
                    "required vendor header not supplied for {}".format(vendor_name)
                )
            header = supplied_vendor_headers[vendor_name]
            preprocessed = preprocess_header(args.cc, header, cpp_flags, work)
            enums = parse_enums(preprocessed)
            subcmd_enum = require_enum(enums, vendor_cfg["subcommands_enum"], header)
            subcommands = filter_symbols(
                subcmd_enum.symbols, config["sentinel_exclude_patterns"]
            )
            include_namespaces = vendor_cfg.get("include_attribute_namespaces", True)
            namespaces = {}
            if include_namespaces:
                namespaces = select_vendor_namespaces(
                    enums,
                    vendor_cfg["attribute_enum_patterns"],
                    [vendor_cfg["subcommands_enum"]],
                )
            missing_required = [
                namespace
                for namespace in vendor_cfg.get("required_namespaces", [])
                if namespace not in namespaces
            ]
            if missing_required:
                raise ManifestError(
                    "required vendor namespaces missing: {}".format(", ".join(missing_required))
                )

            namespace_symbols: Dict[str, List[str]] = {}
            all_vendor_symbols: List[str] = list(subcommands)
            for key, enum in namespaces.items():
                names = filter_symbols(enum.symbols, config["sentinel_exclude_patterns"])
                namespace_symbols[key] = names
                all_vendor_symbols.extend(names)
            all_vendor_symbols.extend(vendor_cfg["vendor_id_symbols"])
            if len(all_vendor_symbols) != len(set(all_vendor_symbols)):
                duplicates = sorted(
                    name for name in set(all_vendor_symbols) if all_vendor_symbols.count(name) > 1
                )
                raise ManifestError(
                    "duplicate vendor symbolic names: {}".format(", ".join(duplicates[:20]))
                )
            values = resolve_values(
                args.cc, header, all_vendor_symbols, cpp_flags, work
            )
            associations = {}
            if include_namespaces:
                associations = associate_namespaces(
                    subcommands,
                    sorted(namespaces),
                    vendor_cfg.get("subcommand_namespace_overrides", {}),
                )
            subcommand_json: Dict[str, object] = {}
            for name in sorted(subcommands, key=lambda item: (values[item], item)):
                if not include_origin:
                    subcommand_json[name] = values[name]
                    continue
                item: Dict[str, object] = {"value": values[name]}
                if include_origin:
                    item["origin"] = "private"
                if name in associations:
                    item["attribute_namespace"] = associations[name]
                subcommand_json[name] = item
            attr_json: Dict[str, object] = {}
            for key in sorted(namespace_symbols):
                attr_json[key] = {
                    name: values[name]
                    for name in sorted(
                        namespace_symbols[key],
                        key=lambda item: (values[item], item),
                    )
                }
            vendor_id_symbol = vendor_cfg["vendor_id_symbols"][0]
            width = int(vendor_cfg.get("vendor_id_hex_width", 6))
            vendor_data: Dict[str, object] = {
                "vendor_id": "0x{:0{}X}".format(values[vendor_id_symbol], width),
                "subcommands": subcommand_json,
            }
            if include_namespaces:
                vendor_data["attribute_namespaces"] = attr_json
            if config.get("include_enum_namespaces", False):
                attribute_tags = {enum.tag for enum in namespaces.values()}
                selected = {
                    tag: enum for tag, enum in enums.items()
                    if tag.startswith("qca_") and tag not in attribute_tags
                    and tag != vendor_cfg["subcommands_enum"]
                }
                vendor_data["enum_namespaces"] = resolved_namespaces(
                    args.cc, header, selected, config["sentinel_exclude_patterns"],
                    cpp_flags, work,
                )
            vendor_output[vendor_name] = vendor_data
            vendor_normalized[vendor_name] = {
                "subcommands": subcmd_enum.normalized_body,
                "namespaces": {
                    key: namespaces[key].normalized_body for key in sorted(namespaces)
                },
            }

        if delta_baseline is not None:
            standard_namespaces = namespace_delta(
                standard_namespaces, delta_baseline.get("enum_namespaces", {})
            )
            commands = [
                name for name in commands
                if delta_baseline["commands"].get(name) != std_values[name]
            ]
            attributes = [
                name for name in attributes
                if delta_baseline["attributes"].get(name) != std_values[name]
            ]
            for vendor_name, vendor_data in vendor_output.items():
                old = delta_baseline["vendors"].get(vendor_name, {}).get("subcommands", {})
                old = {
                    name: entry["value"] if isinstance(entry, dict) else entry
                    for name, entry in old.items()
                }
                vendor_data["subcommands"] = {
                    name: entry for name, entry in vendor_data["subcommands"].items()
                    if old.get(name) != (entry["value"] if isinstance(entry, dict) else entry)
                }
                previous_vendor = delta_baseline["vendors"].get(vendor_name, {})
                for field in ("attribute_namespaces", "enum_namespaces"):
                    if field in vendor_data:
                        vendor_data[field] = namespace_delta(
                            vendor_data[field], previous_vendor.get(field, {})
                        )

        mapping_inputs = {
            "schema_version": schema_version,
            "config": config,
            "standard_enums": std_normalized,
            "standard_values": {
                name: std_values[name] for name in sorted(commands + attributes)
            },
            "vendor_enums": vendor_normalized,
            "vendors": vendor_output,
            "cpp_flags": explicit_cpp_flags,
        }
        if delta_baseline is not None:
            mapping_inputs["delta_baseline"] = delta_baseline
        if config.get("include_enum_namespaces", False):
            mapping_inputs["enum_namespaces"] = standard_namespaces
        mapping_id = hashlib.sha256(canonical_bytes(mapping_inputs)).hexdigest()
        manifest = {
            "schema_version": schema_version,
            "build_mapping_id": mapping_id,
            "commands": ordered_symbol_map(
                commands, std_values, cmd_origins if include_origin else None
            ),
            "attributes": ordered_symbol_map(
                attributes, std_values, attr_origins if include_origin else None
            ),
            "vendors": {name: vendor_output[name] for name in sorted(vendor_output)},
        }
        if config.get("include_enum_namespaces", False):
            manifest["enum_namespaces"] = standard_namespaces
        return manifest


def validate_manifest(manifest: Mapping[str, object]) -> None:
    required = ["schema_version", "build_mapping_id", "commands", "attributes", "vendors"]
    missing = [key for key in required if key not in manifest]
    if missing:
        raise ManifestError("generated manifest missing keys: {}".format(", ".join(missing)))
    if manifest["schema_version"] != 1:
        raise ManifestError("generated schema_version is not 1")
    mapping_id = manifest["build_mapping_id"]
    if not isinstance(mapping_id, str) or not re.fullmatch(r"[0-9a-f]{64}", mapping_id):
        raise ManifestError("invalid build_mapping_id")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--nl80211-header", required=True)
    parser.add_argument("--upstream-nl80211-header")
    parser.add_argument("--vendor-header", action="append", default=[])
    parser.add_argument("--cc", required=True)
    parser.add_argument("--cpp-flag", action="append", default=[])
    parser.add_argument("--build-config")
    parser.add_argument("--work-dir")
    parser.add_argument("--output", required=True)
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = parse_args(argv)
        manifest = generate(args)
        validate_manifest(manifest)
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(manifest, indent=2, ensure_ascii=True) + "\n"
        json.loads(encoded)
        output.write_text(encoded, encoding="utf-8")
    except (ManifestError, OSError, KeyError, TypeError, ValueError) as exc:
        print("nl80211 manifest generation failed: {}".format(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
