import os
import importlib.util
import shutil
import subprocess
import sys
import wave
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.radio.store import (connect, create_job, Conflict, process_lock, status, cancel,
                             source_key, has, save, select_sample, observe)
from app.radio.jobs import JobSpec, coverage

try:
    import numpy as np
except ImportError:
    np = None


class JobsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.cfg = SimpleNamespace(data_dir=root, db_path=root/"tracks.db",base_dir=root)
        with closing(sqlite3.connect(self.cfg.db_path)) as db, db:
            db.execute("CREATE TABLE tracks(id INTEGER PRIMARY KEY,path,artist,duration)")
            db.executemany("INSERT INTO tracks VALUES (?,?,?,?)",[(i,str(root/f"{i}.wav"),str(i%3),100) for i in range(8)])

    def test_conflict_stale_cancel(self):
        jid = create_job(JobSpec().checked(),self.cfg.data_dir)
        with self.assertRaises(Conflict):
            create_job(JobSpec().checked(),self.cfg.data_dir)
        self.assertTrue(cancel(jid,self.cfg.data_dir))
        with connect(self.cfg.data_dir) as db:
            db.execute("UPDATE jobs SET heartbeat=0")
        new = create_job(JobSpec().checked(),self.cfg.data_dir)
        self.assertNotEqual(jid,new)
        self.assertEqual(status(jid,self.cfg.data_dir)["state"],"interrupted")
        with process_lock(self.cfg.data_dir):
            with self.assertRaises(Conflict):
                with process_lock(self.cfg.data_dir):
                    pass

    def test_sample(self):
        rows = [{"id":i,"artist":str(i%5)} for i in range(50)]
        a = select_sample(rows,5,13)
        self.assertEqual(a,select_sample(rows,5,13))
        self.assertEqual(len({r["artist"] for r in a}),5)

    @unittest.skipIf(np is None,"Full only")
    def test_worker_cache_group_failure_and_source_change(self):
        from app.radio.worker import execute
        from app.radio.audio import Unusable
        cfg = self.cfg
        def adapter(w,c):
            if w[0][0]==2:
                raise Unusable("bad")
            return {},{"mean":np.array([w[0][0],1])}
        def decoder(row,n,groups,stop):
            return [(row["id"],None)],None
        def run(mode,mtime=1):
            jid = create_job(JobSpec(groups=["clap","style"],mode=mode).checked(),cfg.data_dir)
            execute(jid,cfg,adapters={"clap":adapter,"style":lambda w,c: ({},{"mean":[3]})},
                    decoder=decoder,stat=lambda p,c:(100,mtime))
            return status(jid,cfg.data_dir)
        a = run("missing")
        self.assertEqual((a["succeeded"],a["partial"],a["failed"]),(7,1,0))
        b = run("missing")
        self.assertEqual(b["cached"],7)
        self.assertEqual(b["rate"],0)
        c = run("missing",2)
        self.assertEqual(c["succeeded"],7)
        with connect(cfg.data_dir) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM features").fetchone()[0],30)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM arrays WHERE dtype='<f4'").fetchone()[0],30)

    @unittest.skipIf(np is None,"Full only")
    def test_resume_rebuild_checkpoint(self):
        from app.radio.worker import execute
        from app.radio.store import requeue
        cfg = self.cfg
        calls=[]
        jid=create_job(JobSpec(groups=["clap"],mode="rebuild").checked(),cfg.data_dir)
        def decoder(row,n,groups,stop):
            return [(row["id"],None)],None
        def adapter(w,c):
            calls.append(w[0][0])
            return {},{"mean":[1,2]}
        # Simulate persisted success followed by process death.
        execute(jid,cfg,adapters={"clap":adapter},decoder=decoder,stat=lambda *a:(1,1))
        with connect(cfg.data_dir) as db:
            db.execute("UPDATE jobs SET state='interrupted' WHERE id=?",(jid,))
            db.execute("DELETE FROM job_success WHERE track_id>=4")
        calls.clear()
        requeue(jid,cfg.data_dir)
        execute(jid,cfg,adapters={"clap":adapter},decoder=decoder,stat=lambda *a:(1,1))
        self.assertEqual(calls,[4,5,6,7])
        self.assertEqual(status(jid,cfg.data_dir)["cached"],4)

    @unittest.skipUnless(importlib.util.find_spec("mutagen"),"Server dependencies unavailable")
    def test_api_lite_import_and_auth(self):
        env=dict(os.environ,REKI_BASE_DIR=str(self.cfg.base_dir),REKI_DB_PATH=str(self.cfg.db_path),
                 REKI_DATA_DIR=str(self.cfg.data_dir),STORAGE_PROVIDER="local",CATALOG_PROVIDER="local",
                 SUBSONIC_USERNAME="owner",SUBSONIC_PASSWORD="test-owner")
        code = """
import asyncio,base64,json,sys
import api
from contextlib import closing
with closing(api.connect_db()) as db,db:
    db.execute("INSERT INTO app_users(username,password) VALUES ('guest','test-guest')")
assert not any(x in sys.modules for x in ('torch','librosa','onnxruntime'))
async def call(path,auth=None,body=None):
    url,_,query=path.partition('?')
    headers=[(b'host',b'test'),(b'content-type',b'application/json')]
    if auth: headers.append((b'authorization',b'Basic '+base64.b64encode(auth.encode())))
    scope=dict(type='http',asgi={'version':'3.0'},path=url,raw_path=url.encode(),
               method='GET' if body is None else 'POST',query_string=query.encode(),
               headers=headers,scheme='http',server=('test',80),client=('127.0.0.1',1234))
    sent=[]
    async def send(m): sent.append(m)
    async def receive(): return {'type':'http.request','body':json.dumps(body).encode(),'more_body':False}
    await api.app(scope,receive,send)
    return sent[0]['status'],json.loads(sent[-1]['body'])
async def test():
    assert (await call('/api/radio/features'))[0]==401
    code,data=await call('/api/radio/features?windows=3','owner:test-owner')
    assert code==200 and data['windows']==3 and data['total']==8,(code,data)
    assert (await call('/api/radio/jobs','guest:test-guest',{'groups':['clap']}))[0]==403
    assert (await call('/api/radio/jobs','owner:test-owner',{'path':'x'}))[0]==422
    assert (await call('/api/radio/jobs/current','owner:test-owner'))[0]==200
asyncio.run(test())
"""
        subprocess.run([sys.executable,"-c",code],env=env,check=True,timeout=30)

    @unittest.skipIf(np is None, "Full only")
    def test_retry_clears_pre_stat_failure(self):
        from app.radio.worker import execute
        from app.radio.audio import ReadError

        def unavailable(*args):
            raise ReadError("offline")

        def run(mode, stat):
            options = {"ids": [0]} if mode == "sample" else {}
            spec = JobSpec(groups=["mood"], mode=mode, **options)
            jid = create_job(spec.checked(), self.cfg.data_dir)
            execute(jid, self.cfg, stat=stat, decoder=lambda *args: ([], None),
                    adapters={"mood": lambda *args: ({}, {"mean": [4, 5]})})
            return status(jid, self.cfg.data_dir)

        self.assertEqual(run("sample", unavailable)["failed"], 1)
        self.assertEqual(run("retry_failed", lambda *args: (1, 2))["succeeded"], 1)
        report = coverage(5, self.cfg)["groups"]["mood"]
        self.assertEqual(report["count"], 1)
        self.assertIsNone(report["last_error"])
        self.assertEqual(run("retry_failed", lambda *args: (1, 2))["succeeded"], 0)

    @unittest.skipIf(np is None,"Full only")
    def test_smb_errors_stop(self):
        from app.radio.worker import execute
        from app.radio.audio import ReadError
        jid = create_job(JobSpec(groups=["acoustic"],mode="missing").checked(),self.cfg.data_dir)
        def unavailable(*a):
            raise ReadError("private path")
        execute(jid,self.cfg,adapters={"acoustic":lambda *a:None},stat=unavailable)
        result = status(jid,self.cfg.data_dir)
        self.assertEqual(result["state"],"failed")
        self.assertEqual(result["processed"],5)
        self.assertNotIn("private path",str(result))

    @unittest.skipIf(np is None,"Full only")
    def test_cancel_before_analysis(self):
        from app.radio.worker import execute
        jid = create_job(JobSpec(groups=["acoustic"]).checked(),self.cfg.data_dir)
        cancel(jid,self.cfg.data_dir)
        execute(jid,self.cfg,adapters={"acoustic":lambda *a:None})
        self.assertEqual(status(jid,self.cfg.data_dir)["state"],"cancelled")


@unittest.skipIf(np is None,"Full only")
class AlgorithmsTests(unittest.TestCase):
    def test_windows(self):
        from app.radio.audio import starts, model_window, valid, SAMPLES
        self.assertEqual(starts(100,5),[10,27.5,45,62.5,80])
        self.assertEqual(starts(8,7),[0])
        self.assertEqual(len(starts(100,3)),3)
        self.assertEqual(len(starts(100,7)),7)
        a = model_window(np.array([.1,.2],dtype=np.float32))
        self.assertEqual(a.shape,(SAMPLES,))
        np.testing.assert_array_equal(a[:4],np.array([.1,.2,.1,.2],dtype=np.float32))
        self.assertFalse(valid(np.zeros(100)))
        self.assertFalse(valid(np.array([np.nan])))

    def test_clap_failed_item_not_shifted(self):
        from app.radio.features import Clap
        adapter=Clap.__new__(Clap)
        adapter.batch=4
        adapter.device="cpu"
        adapter.cancelled=lambda:False
        def predict(items):
            if any(np.isclose(a[0],.2) for a in items):
                raise RuntimeError("test failed window")
            return np.array([[a[0],1.] for a in items])
        adapter.predict=predict
        metadata,out=adapter.extract([(0,np.full(10,.1)),(2,np.full(10,.2)),(4,np.full(10,.3))],None)
        np.testing.assert_array_equal(out["positions"],[0,4])
        self.assertEqual(metadata["rejected"],[{"start":2,"reason":"inference_failed"}])
        self.assertGreater(out["windows"][1,0],out["windows"][0,0])

    def test_invalid_array_does_not_replace_good(self):
        from app.radio.store import load_feature
        with tempfile.TemporaryDirectory() as d:
            with connect(d) as db:
                save(db,1,"clap","v","fp",{},{"mean":[1,2]})
                with self.assertRaises(ValueError):
                    save(db,1,"clap","v","fp",{},{"mean":[np.nan,2]})
                self.assertIsNone(load_feature(db,1,"clap","v","changed"))
                np.testing.assert_array_equal(load_feature(db,1,"clap","v","fp")[1]["mean"],[1,2])

    def test_summary_positions_and_normalize(self):
        from app.radio.features import summary
        a = np.ones(10)
        m,r = summary([(0,a),(5,np.zeros(10)),(10,2*a)],lambda y: [y[0],1],True)
        np.testing.assert_allclose(r["positions"],[0,10])
        np.testing.assert_allclose(np.linalg.norm(r["windows"],axis=1),[1,1])
        self.assertAlmostEqual(float(np.linalg.norm(r["mean"])),1,places=6)
        self.assertEqual(len(m["rejected"]),1)

    @unittest.skipUnless(shutil.which("ffmpeg"),"FFmpeg unavailable")
    def test_ffmpeg_short_unicode(self):
        from app.radio.audio import extracts, RATE, valid, stat_source
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"\u043c\u0443\u0437\u044b\u043a\u0430 test.wav"
            with wave.open(str(path),"wb") as w:
                w.setparams((1,2,16000,0,"NONE",""))
                y=(np.sin(np.arange(16000)*2*np.pi*440/16000)*3000).astype("<i2")
                w.writeframes(y.tobytes())
            self.assertGreater(stat_source(str(path))[0],0)
            windows,central=extracts({"path":str(path),"duration":1},7,["clap","acoustic"],lambda:False)
            self.assertEqual(len(windows),1)
            self.assertEqual(windows[0][0],0)
            self.assertEqual(len(windows[0][1]),RATE)
            self.assertEqual(len(central),RATE)
            self.assertTrue(valid(central))

    def test_onnx_patches(self):
        from app.radio.features import patches
        x=np.zeros((300,96))
        self.assertEqual(len(patches(x,128,62)),3)
        self.assertEqual(len(patches(x,187,93)),2)

    @unittest.skipUnless(os.environ.get("REKI_RADIO_ONNX_SMOKE")=="1","Explicit real model smoke")
    def test_real_onnx(self):
        from app.radio.features import Style,Mood
        from app.radio.weights import model_dir
        a = np.random.default_rng(42).normal(0,.01,480000).astype(np.float32)
        for obj,width in [(Style(model_dir()),400),(Mood(model_dir()),2)]:
            _,out=obj.extract([(0,a)],None)
            self.assertEqual(out["mean"].shape,(width,))
            self.assertTrue(np.isfinite(out["mean"]).all())


if __name__=="__main__":
    unittest.main()
