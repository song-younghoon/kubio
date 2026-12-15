"""Extra glibc allocation and scheduling counters, only for instrumented runs."""
import json
from pathlib import Path
import subprocess as sp

from experiment import digest
from tls_profile import Profile


class ProxyProfile(Profile):
    def __init__(self, folder, binary, link_map):
        super().__init__(folder,binary,link_map)
        source = Path(__file__).with_name('m8_alloc.c')
        self.alloc = folder/'counters.so'
        sp.run(['cc','-shared','-O2','-fPIC','-Wall','-Werror',source,'-o',self.alloc],check=True)
        self.metadata.update(allocation_source=digest(source), counters='glibc malloc/calloc/realloc + getrusage, lifetime')

    def wrap(self, command):
        return ['env',f'LD_PRELOAD={self.lib}:{self.alloc}',*command]

    def read(self):
        return dict(super().read(), **json.loads(self.raw.with_name('usage.json').read_text()))


def io_calls(pid):
    lines = Path(f'/proc/{pid}/io').read_text().splitlines()
    return {k[:-1]:int(v) for k,v in map(str.split,lines) if k in ('syscr:','syscw:')}
