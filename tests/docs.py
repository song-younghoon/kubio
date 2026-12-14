"""Validate every documented server example without running a public site."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from core import cli, EXAMPLES

root = EXAMPLES.parent
counts = {'toml':0, 'caddyfile':0}
with tempfile.TemporaryDirectory() as folder:
    base = Path(folder)
    shutil.copytree(EXAMPLES/'public', base/'public')
    for doc in [root/'README.md', *sorted((root/'docs').glob('*.md'))]:
        for lang, example in re.findall(r'^```(toml|caddyfile)\s*\n(.*?)^```',doc.read_text(), re.M | re.S):
            if lang == 'toml':
                file = base/'test.toml'
                file.write_text(example)
                cli(file,'check')
            else:
                caddy = os.environ.get('CADDY') or shutil.which('caddy')
                if not caddy:
                    continue
                file = base/'Caddyfile'
                file.write_text(example)
                subprocess.run([caddy,'adapt','--config',file],cwd=base,check=True,
                               stdout=subprocess.DEVNULL,timeout=5)
            counts[lang] += 1
    assert not (base/'.kubio').exists()
print('Documented examples verified',counts)
