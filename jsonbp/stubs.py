
import re
import sys
import keyword
import argparse
from pathlib import Path
from io import StringIO

import jsonbp
from jsonbp.types import FieldType
from jsonbp.array import is_array

_PRIMITIVE_MAP = {
    'String': 'str',
    'Integer': 'int',
    'Float': 'float',
    'Boolean': 'bool',
    'Decimal': 'Decimal',
    'Date': 'date',
    'Instant': 'datetime',
}


def _to_pascal(s):
    return ''.join(p.capitalize() for p in re.split(r'[-_\s]+', s) if p)


def _primitive_python_type(blueprint, type_name):
    if type_name in blueprint.primitive_types:
        return _PRIMITIVE_MAP.get(type_name, 'Any')
    derived = blueprint._find_element_decl(type_name)
    if derived and '__baseType__' in derived:
        return _PRIMITIVE_MAP.get(derived['__baseType__'], 'Any')
    return 'Any'


def _field_annotation(blueprint, field, adhoc_map):
    kind = field.fieldKind
    type_name = field.fieldType

    if kind == FieldType.SIMPLE:
        base = _primitive_python_type(blueprint, type_name)
    elif kind == FieldType.ENUM:
        if type_name.startswith('_'):
            values = blueprint._find_enum_decl(type_name)
            base = ('Literal[' + ', '.join(repr(v) for v in values) + ']'
                    if values else 'str')
        else:
            base = type_name
    elif kind in (FieldType.OBJECT, FieldType.UNION):
        base = adhoc_map.get(type_name, type_name)
    else:
        base = 'Any'

    if is_array(field):
        elem = f'{base} | None' if field.nullable else base
        arr = f'list[{elem}]'
        return f'{arr} | None' if field.nullableArray else arr

    return f'{base} | None' if field.nullable else base


def _typeddict_block(name, fields, blueprint, adhoc_map, prepend_fields=None):
    has_keyword = any(keyword.iskeyword(fname) for fname in fields)

    items = []
    if prepend_fields:
        items.extend(prepend_fields)
    for fname, fdata in fields.items():
        ann = _field_annotation(blueprint, fdata, adhoc_map)
        if fdata.optional:
            ann = f'NotRequired[{ann}]'
        items.append((fname, ann))

    lines = []
    if has_keyword:
        lines.append(f'{name} = TypedDict({repr(name)}, {{')
        for fname, ann in items:
            lines.append(f'    {repr(fname)}: {ann},')
        lines.append('})')
    else:
        lines.append(f'class {name}(TypedDict):')
        if not items:
            lines.append('    pass')
        for fname, ann in items:
            lines.append(f'    {fname}: {ann}')

    return '\n'.join(lines)


def _needs_imports(blueprint, sources):
    needs = {'Decimal': False, 'date': False, 'datetime': False}
    for source in sources:
        for fields in source.objects.values():
            for fdata in fields.values():
                if fdata.fieldKind == FieldType.SIMPLE:
                    pt = _primitive_python_type(blueprint, fdata.fieldType)
                    if pt in needs:
                        needs[pt] = True
    return needs


def generate(blueprint):
    out = StringIO()
    sources = blueprint._collect_sources()

    all_enums = {}
    all_objects = {}
    all_unions = {}
    for source in sources:
        all_enums.update(source.enums)
        all_objects.update(source.objects)
        all_unions.update(source.unions)

    # Map ad-hoc names to user-friendly ones
    adhoc_map = {}
    for obj_name in all_objects:
        if '__' in obj_name and not obj_name.startswith('_'):
            template, arg = obj_name.split('__', 1)
            adhoc_map[obj_name] = f'{template}Of{arg}'
    for union_name, union_def in all_unions.items():
        for tag_value, branch_name in union_def['branches'].items():
            if branch_name.startswith('_'):
                adhoc_map[branch_name] = f'{union_name}{_to_pascal(tag_value)}'

    # Imports
    needs = _needs_imports(blueprint, sources)
    out.write('from __future__ import annotations\n')
    out.write('from typing import Literal, TypedDict, NotRequired\n')
    if needs['Decimal']:
        out.write('from decimal import Decimal\n')
    date_imports = [k for k in ('date', 'datetime') if needs[k]]
    if date_imports:
        out.write(f'from datetime import {", ".join(date_imports)}\n')
    out.write('\n\n')

    # Named enums
    for enum_name, values in all_enums.items():
        if not enum_name.startswith('_'):
            literals = ', '.join(repr(v) for v in values)
            out.write(f'{enum_name} = Literal[{literals}]\n\n')

    # Named objects (non-ad-hoc, non-template-instance)
    for obj_name, fields in all_objects.items():
        if obj_name.startswith('_'):
            continue
        display_name = adhoc_map.get(obj_name, obj_name)
        out.write(_typeddict_block(display_name, fields, blueprint, adhoc_map))
        out.write('\n\n')

    # Union branch TypedDicts and union aliases
    for union_name, union_def in all_unions.items():
        discriminator = union_def['discriminator']
        branch_names = []

        for tag_value, branch_obj_name in union_def['branches'].items():
            if branch_obj_name.startswith('_'):
                variant_name = adhoc_map[branch_obj_name]
            else:
                variant_name = f'{union_name}{_to_pascal(tag_value)}'

            branch_fields = all_objects[branch_obj_name]
            prepend = [(discriminator, f'Literal[{repr(tag_value)}]')]
            out.write(_typeddict_block(
                variant_name, branch_fields, blueprint, adhoc_map, prepend))
            out.write('\n\n')
            branch_names.append(variant_name)

        out.write(f'{union_name} = {" | ".join(branch_names)}\n\n')

    return out.getvalue()


def main():
    parser = argparse.ArgumentParser(
        prog='jbp-stubs',
        description='Generate Python type stubs from a .jbp schema file.',
    )
    parser.add_argument('schema', help='Path to the .jbp schema file')
    parser.add_argument(
        '-o', '--output',
        help='Output file (default: <schema>_types.py)',
    )
    args = parser.parse_args()

    schema_path = Path(args.schema)
    if not schema_path.exists():
        print(f'Error: file not found: {schema_path}', file=sys.stderr)
        sys.exit(1)

    try:
        blueprint = jsonbp.load_file(str(schema_path))
    except jsonbp.SchemaViolation as e:
        print(f'Schema error: {e}', file=sys.stderr)
        sys.exit(1)

    output_path = (Path(args.output) if args.output
                   else schema_path.with_name(schema_path.stem + '_types.py'))

    output_path.write_text(generate(blueprint))
    print(f'Written: {output_path}')


if __name__ == '__main__':
    main()
