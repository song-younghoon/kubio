"""Separate preload libraries and a synchronous Rust probe, never used in scores."""
from array import array
import bisect
from collections import Counter
import json
from pathlib import Path
import shutil
import subprocess

from experiment import digest
from m8 import HERE, work
from m8_report import require
from tls_profile import Profile


def prepare():
    root = work()
    folder = root/'profile'
    folder.mkdir()
    sampler = Profile(folder, root/'A15', root/'A15.map')
    (folder/'symbols.json').write_text(json.dumps([sampler.metadata, sampler.symbols]))
    shutil.copyfile(HERE/'m8_alloc.c', folder/'m8_alloc.c')
    subprocess.run(['git','apply','--no-index',HERE/'m15_alloc.patch'],cwd=folder,check=True)
    subprocess.run(['cc','-shared','-O2','-fPIC','-Wall','-Werror','m8_alloc.c',
                    '-o','counters.so'],cwd=folder,check=True)
    print(sampler.metadata)


def read(folder, mode):
    if mode=='alloc':
        return json.loads((folder/'usage.json').read_text())
    if mode=='clock':
        return {p.name:json.loads(p.read_text()) for p in sorted(folder.glob('thread-*.json'))}
    raw = folder/'sample.pc'
    histogram = array('H',raw.read_bytes())
    base = work()/'profile'
    meta, table = json.loads((base/'symbols.json').read_text())
    require(meta['map_sha256']==digest(work()/'A15.map') and max(histogram)<65535 and
            len(histogram)==(meta['text_size']+1)//2,'symbol map or overflow')
    addresses = sorted(map(int,table))
    names, pcs = {}, []
    for i,count in enumerate(histogram):
        if not count:
            continue
        pc = meta['text_vma']+2*i
        addr = addresses[bisect.bisect_right(addresses,pc)-1]
        length,label = table[str(addr)]
        if not addr<=pc<addr+length:
            label = '(unmapped)'
        pcs.append([pc,count,names.setdefault(label,len(names))])
    return dict(meta=meta,pc_sha256=digest(raw),labels=list(names),bins=pcs)


def summary(row):
    mode = row['job']['group']
    n = row['warmup']['ok']+row['metrics']['ok']
    data = row['profile']
    if mode=='alloc':
        require(sum(data['sizes'].values())==data['alloc_calls']>0,'allocation ledger')
        return {k:v/n for k,v in data.items() if k in ('alloc_calls','requested_bytes','calloc','realloc')} | {
            'sizes':{k:v/n for k,v in data['sizes'].items() if v/n>0.01}}
    if mode=='clock':
        require(len(data)==2,'worker thread logs')
        totals = {}
        for thread in data.values():
            for label,count in thread.items():
                totals.setdefault(label,Counter()).update(count)
        require(all(t['calls']==n and t['samples']>0 for t in totals.values()),'call counts')
        return {k:dict(v,net_ns=(v['gross_ns']-v['empty_ns'])/v['samples']) for k,v in totals.items()}
    counts = Counter()
    for pc,count,i in data['bins']:
        counts[data['labels'][i]] += count
    require(sum(counts.values())>0,'empty histogram')
    return dict(text_samples=sum(counts.values()),symbols=dict(counts.most_common()))


if __name__=='__main__':
    prepare()
