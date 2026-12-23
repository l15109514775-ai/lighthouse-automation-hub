"""Generate a PostgreSQL package for a NEW workbench. No database or network client."""
import argparse
import hashlib
import json
from pathlib import Path
import re

import configure


DATABASE = configure.ROOT / 'database'
NAME = re.compile(r'([0-9]{3})([a-z]?)_[a-zA-Z0-9_]+\.sql')
FIRST = 50
MINIMUM = 68


def migration_names(db, through):
    """Approved baseline order plus an explicitly bounded, gap-free numeric tail."""
    if not MINIMUM <= through <= 999:
        raise ValueError('Full installation must specify a target from 068 to 999')
    folder = db / 'migrations'
    manifest = db / 'migrations.json'
    if folder.resolve() != folder or manifest.resolve() != manifest:
        raise ValueError('Unexpected migration path')
    base = json.loads(manifest.read_text(encoding='utf-8'))
    if not isinstance(base, list) or not base or not all(
        isinstance(s, str) and NAME.fullmatch(s) and int(s[:3]) < FIRST for s in base
    ):
        raise ValueError('Unexpected baseline manifest')
    if len(base) != len(set(base)) or not base[-1].startswith('049_'):
        raise ValueError('Expected a unique baseline ending at 049')
    tail = {}
    for path in folder.glob('*.sql'):
        match = NAME.fullmatch(path.name)
        if not match or path.resolve() != path or not path.is_file():
            raise ValueError('Unexpected entry in migration directory')
        version = int(match[1])
        if version < FIRST:
            if path.name not in base:
                raise ValueError('Unlisted baseline migration: ' + path.name)
        elif version <= through:
            if match[2] or version in tail:
                raise ValueError(f'Ambiguous migration {version:03}')
            tail[version] = path.name
    for version in range(FIRST, through + 1):
        if version not in tail:
            raise ValueError(f'Missing migration {version:03}')
    return base + [tail[n] for n in sorted(tail)]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def build(db, through, config=None):
    names = migration_names(db, through)
    substitutions = configure.replacements_for(configure.validate(config)) if config else {}
    inputs = []
    scripts = []
    for name in names:
        path = db / 'migrations' / name
        if path.resolve() != path or not path.is_file():
            raise ValueError('Missing or unsafe migration: ' + name)
        data = path.read_bytes()
        inputs.append({'name': name, 'sha256': digest(data)})
        sql = configure.render_text(data.decode('utf-8-sig'), substitutions)
        scripts.append((name, sql))
    sql = configure.install_sql(scripts)
    if config and re.search(r'example-env(?:\\?\.|\[\.\])api', sql):
        raise ValueError('Unresolved example environment in installation SQL')
    return sql, inputs


def write_bundle(destination, through, sql, owner, inputs):
    """Never merge into an existing directory. The inventory is the completion marker."""
    folder = destination.absolute()
    if folder.resolve() != folder or folder.exists():
        raise ValueError('Choose a new directory without links')
    folder.mkdir(mode=0o700, parents=True)
    bundle = {
        'scope': 'fresh-database-only',
        'through': f'{through:03}',
        'sources': inputs,
        'output_sha256': {},
    }
    for name, text in [('INSTALL_WORKBENCH.sql', sql), ('SET_FIRST_OWNER.sql', owner)]:
        content = text.encode('utf8')
        with (folder / name).open('xb') as out:
            out.write(content)
        bundle['output_sha256'][name] = digest(content)
    with (folder / 'bundle.json').open('x', encoding='utf-8', newline='\n') as out:
        json.dump(bundle, out, indent=2)
        out.write('\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--through', required=True, type=int, metavar='NNN',
                        help='Last reviewed migration, inclusive')
    parser.add_argument('--check', action='store_true', help='Check the sources without writing any files')
    parser.add_argument('--config', type=Path, help='Same non-secret fields as config.example.json')
    parser.add_argument('--out', type=Path, help='New output directory for the database package only')
    args = parser.parse_args()
    if args.check and (args.config or args.out):
        parser.error('--check does not use a deployment configuration or output directory')
    if not args.check and (not args.config or not args.out):
        parser.error('Use --check or provide both --config and --out')
    try:
        config = None
        if not args.check:
            config = json.loads(args.config.read_text(encoding='utf-8-sig'))
            if not isinstance(config, dict) or not config:
                raise ValueError('Expected a deployment configuration')
        sql, inputs = build(DATABASE, args.through, config)
        if not args.check:
            write_bundle(args.out, args.through, sql, configure.owner_sql(config), inputs)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.exit(1, f'Cannot prepare workbench: {exc}\n')
    mode = 'Checked sources' if args.check else 'Prepared database package'
    print(f'{mode} through {args.through:03}, {len(inputs)} scripts. No database was contacted.')


if __name__ == '__main__':
    main()
