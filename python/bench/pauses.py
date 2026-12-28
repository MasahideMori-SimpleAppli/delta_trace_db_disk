# coding: utf-8
"""
小さな書き込みと読み取りを続けながら整理を走らせ、応答時間を測る。

    python bench/pauses.py <件数>
"""
import sys,time,random,shutil,os,threading,json
import tempfile
from bench import *
n=int(sys.argv[1]); root=tempfile.mkdtemp(prefix='pauses')
r=random.Random(1); d=DeltaTraceDiskDatabase(root)
d.create_index("c","id")
t=time.perf_counter()
base=[item(r,k) for k in range(10000)]
for i in range(0,n,10000):
    for k,x in enumerate(base): x["id"]=i+k
    d.execute_query(B.add(target="c",raw_add_data=base).build())
print("load s",round(time.perf_counter()-t,1),"max pause ms",round(max(d._e.pauses,default=0)*1e3,1),flush=True)
while d._e._running: time.sleep(.05)
d.compact(); print("last",d.stats()["last_compaction"],flush=True)
d._e.compaction="process"
def loop(until):
    w,rd=[],[]
    while not until():
        k=r.randrange(n)
        t=time.perf_counter(); assert d.execute_query(B.update_one(target="c",query_node=FieldEquals("id",k),override_data={"score":r.random()}).build()).is_success; w.append(time.perf_counter()-t)
        t=time.perf_counter(); assert d.execute_query(B.search_one(target="c",query_node=FieldEquals("id",r.randrange(n))).build()).hit_count==1; rd.append(time.perf_counter()-t)
    f=lambda x:(lambda x:f"p50 {x[len(x)//2]*1e3:.2f} p99 {x[int(len(x)*.99)]*1e3:.2f} max {x[-1]*1e3:.1f}")(sorted(x))
    return f"n {len(w)} write {f(w)} read {f(rd)}"
def go(name,change):
    change(); d._e.pauses.clear()
    end=time.time()+1; print(name,"idle:",loop(lambda:time.time()>end))
    th=threading.Thread(target=d.compact); th.start()
    print("   compacting:",loop(lambda:not th.is_alive()),"pauses ms",[round(x*1e3,2) for x in d._e.pauses],"worker s",round(d.stats()["last_compaction"]["worker_seconds"],2),"MB",round(d.stats()["last_compaction"]["written_bytes"]/1e6,1),flush=True)
d._e._row_limit=10**9
_set=d._e._set_row_limit; d._e._set_row_limit=lambda:None
def scattered(k): return lambda: d.execute_query(B.update(target="c",query_node=FieldIn("id",r.sample(range(n),k)),override_data={"age":5}).build())
go("100 scattered",scattered(100)); go("1000 scattered",scattered(1000)); go("20000 scattered",scattered(20000))
def bulk():
    for i in range(0,60000,10000): d.execute_query(B.add(target="c",raw_add_data=base).build())
go("add 60000",bulk)
print(d.verify(), {k:v for k,v in d.stats().items() if 'bytes' in k}); d.close(); shutil.rmtree(root)
