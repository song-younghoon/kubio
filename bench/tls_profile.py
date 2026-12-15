"""Linux x86_64 profile of a release PIE, without changing perf restrictions."""
from array import array
import bisect
from collections import Counter
from pathlib import Path
import re
import subprocess

from run import capture, sha


class Profile:
    def __init__(self, folder, binary, link_map):
        section = next(line for line in capture("objdump", "-h", binary).splitlines()
                       if line.split()[1:2] == [".text"])
        self.size, self.base = (int(x, 16) for x in section.split()[2:4])
        if not 0 < self.size <= 64 << 20:
            raise ValueError("invalid .text size")
        # lld map rows are VMA, LMA, Size, Align, Out, In, Symbol. Link-time
        # folding can give one code range multiple names. Keep its first label.
        symbols = {}
        matches = False
        with link_map.open() as source:
            for line in source:
                fields = line.split(maxsplit=4)
                if len(fields) < 5 or not fields[0].isalnum() or fields[0] == "VMA":
                    continue
                addr, size = int(fields[0], 16), int(fields[2], 16)
                if fields[4].strip() == ".text":
                    matches = (addr, size) == (self.base, self.size)
                if self.base <= addr < self.base + self.size and size and re.search(r"\d {17}\S", line):
                    symbols.setdefault(addr, (size, fields[4].strip()))
        if not matches or not symbols:
            raise ValueError("lld .text map does not match the benchmark binary")
        self.addresses = sorted(symbols)
        self.symbols = symbols
        self.raw = folder / "sample.pc"
        self.lib = folder / "profil.so"
        src = Path(__file__).with_suffix(".c")
        subprocess.run(["cc", "-shared", "-O2", "-fPIC", "-Wall", "-Werror",
                        f"-DTEXT_SIZE={self.size}", f"-DTEXT_VMA={self.base}",
                        src, "-o", self.lib], check=True, timeout=20)
        self.metadata = dict(map_sha256=sha(link_map.read_bytes()), sampler_sha256=sha(src.read_bytes()),
                             text_vma=self.base, text_size=self.size, requested_interval_us=1000,
                             method="glibc profil, main .text PC, whole process lifetime")

    def wrap(self, command):
        # Only the isolated Kubio child runs with the sampler.
        return ["env", f"LD_PRELOAD={self.lib}", *command]

    def read(self):
        bins = array("H", self.raw.read_bytes())
        self.raw.unlink()
        if len(bins) != (self.size + 1) // 2 or max(bins) == 65535 or sum(bins) == 0:
            raise ValueError("missing or saturated profile")
        counts = Counter()
        for i, n in enumerate(bins):
            if not n:
                continue
            pc = self.base + 2*i
            pos = bisect.bisect_right(self.addresses, pc) - 1
            addr = self.addresses[pos]
            length, label = self.symbols[addr]
            counts[label if addr <= pc < addr + length else "(unmapped)"] += n
        return dict(text_samples=sum(counts.values()), symbols=dict(counts.most_common()))
