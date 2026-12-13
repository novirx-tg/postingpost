#!/bin/bash
if [ ! -f 'venv/bin/pip' ] || ! venv/bin/pip --version >/dev/null 2>&1; then rm -rf venv && python3 -m venv venv; fi
venv/bin/pip install --upgrade pip --quiet
venv/bin/pip install python-dotenv --quiet
if [ -f 'requirements.txt' ]; then
venv/bin/python - <<'EOF'
import sys, subprocess
std_libs = {
    'sys', 'os', 'time', 'json', 'sqlite3', 'math', 'random', 'datetime', 're',
    'asyncio', 'urllib', 'hashlib', 'logging', 'subprocess', 'shutil', 'socket',
    'threading', 'multiprocessing', 'traceback', 'collections', 'itertools',
    'functools', 'typing', 'enum', 'pathlib', 'csv', 'struct', 'pickle', 'uuid',
    'copy', 'weakref', 'ctypes', 'warnings', 'inspect', 'abc', 'contextlib',
    'argparse', 'configparser', 'glob', 'platform', 'sysconfig', 'gc', 'io', 'base64'
}
try:
    with open('requirements.txt', 'r', encoding='utf-8', errors='ignore') as f:
        lines = f.readlines()
except Exception as e:
    print(f'Error reading requirements.txt: {e}')
    sys.exit(0)

reqs = []
for line in lines:
    clean = line.strip()
    if not clean or clean.startswith('#'):
        continue
    name = clean.split('==')[0].split('>=')[0].split('<=')[0].split('>')[0].split('<')[0].split('~=')[0].strip()
    if name.lower() in std_libs:
        print(f'Skipping standard library: {name}')
        continue
    reqs.append(clean)

if reqs:
    with open('reqs_clean.txt', 'w', encoding='utf-8') as f:
        f.write('\n'.join(reqs) + '\n')
    print('Installing cleaned requirements.txt...')
    res = subprocess.run(['venv/bin/pip', 'install', '-r', 'reqs_clean.txt'])
    if res.returncode != 0:
        print('Bulk installation failed. Installing one-by-one...')
        for req in reqs:
            print(f'Installing {req}...')
            subprocess.run(['venv/bin/pip', 'install', req])
EOF
fi
export PYTHONPATH=/app:$PYTHONPATH
exec venv/bin/python -u main.py
