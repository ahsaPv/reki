"""Opt-in browser acceptance on real FastAPI routes and synthetic features.
Run REKI_RADIO_BROWSER=1 with Playwright and Chromium installed.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class BrowserTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("REKI_RADIO_BROWSER") == "1", "Opt-in Chromium")
    def test_player(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, REKI_BASE_DIR=d, REKI_DATA_DIR=d, REKI_DB_PATH=str(Path(d)/"tracks.db"),
                       REKI_IDS=str(Path(d)/"ids.npy"), REKI_EMBEDDINGS=str(Path(d)/"embeddings.npy"),
                       SUBSONIC_USERNAME="alice", SUBSONIC_PASSWORD="test-owner",
                       STORAGE_PROVIDER="local", CATALOG_PROVIDER="local")
            subprocess.run([sys.executable, "-B", __file__, "browser"], env=env, check=True, timeout=100)


class SampleTests(unittest.TestCase):
    def test_include_ids(self):
        from app.radio.jobs import JobSpec
        from app.radio.store import select_sample
        spec = JobSpec(count=3, include_ids=[5, 6]).checked()
        self.assertEqual(spec["include_ids"], [5, 6])
        with self.assertRaises(ValueError):
            JobSpec(count=1, include_ids=[5, 6]).checked()
        with self.assertRaises(ValueError):
            JobSpec(mode="missing", include_ids=[5]).checked()
        self.assertEqual(select_sample([{"id": 0, "artist": "X"}], 0, 0), [])


def browser():
    from contextlib import closing
    from unittest.mock import patch
    from urllib.parse import urlsplit
    import base64
    import wave
    import numpy as np
    from fastapi.testclient import TestClient
    from playwright.sync_api import sync_playwright, expect
    import api
    from app.radio import store
    from app.radio.jobs import profile
    cfg = api.settings
    _, groups = profile(5, cfg)
    with closing(api.connect_db()) as db, db, store.connect() as radio:
        db.execute("INSERT INTO app_users(username,password) VALUES ('bob','test-bob')")
        db.execute("CREATE TABLE tracks(id INTEGER PRIMARY KEY,path,artist,title,duration,has_embedding)")
        for i in range(35):
            path = cfg.data_dir/f"track {i}.wav"
            with wave.open(str(path), "wb") as w:
                w.setparams((1,2,8000,0,"NONE",""))
                w.writeframes(bytes(8000*2*12))
            db.execute("INSERT INTO tracks VALUES (?,?,?,?,?,1)",(i,str(path),"Test artist",f"Song {i:02}",12))
            fp = store.source_key(str(path), path.stat().st_size,path.stat().st_mtime_ns)
            store.observe(radio,dict(id=i,path=str(path),manifest=None),fp)
            store.save(radio,i,"mood",groups["mood"]["version"],fp,{},{"mean":[1+8*i/35,3]})
            store.save(radio,i,"clap",groups["clap"]["version"],fp,{},{"mean":[1,i+1],"windows":[[1,i+1]]})
    np.save(cfg.ids_path,np.arange(35));np.save(cfg.embeddings_path,np.stack([np.ones(35),np.arange(35)+1],axis=1))
    api.userdata.star("bob",1)
    from app.radio import router
    def launch(spec):
        return store.create_job(spec.checked())
    def resume(jid):
        store.requeue(jid); return jid
    auth = ["alice", "test-owner"]
    calls=[]
    with TestClient(api.app) as client, patch.object(router,"launch",launch), patch.object(router,"resume",resume), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("REKI_CHROMIUM"),args=["--no-sandbox"])
        page=browser.new_page(viewport={"width":1360,"height":920})
        errors=[]
        page.on("pageerror",lambda e: errors.append(str(e)))
        def route(r):
            u=urlsplit(r.request.url)
            path=u.path+("?" + u.query if u.query else "")
            if path.startswith("/api/radio/"):
                calls.append((path,r.request.post_data))
            # Media Range support is exercised by existing server tests. Avoid
            # blocking this test on a streaming ASGI response.
            if path.startswith("/stream/"):
                r.fulfill(status=200,content_type="audio/wav",body=(cfg.data_dir/"track 0.wav").read_bytes());return
            response=client.request(r.request.method,path,auth=tuple(auth),content=r.request.post_data_buffer,
                                    headers={"Content-Type":"application/json"} if r.request.method=="POST" else {})
            r.fulfill(status=response.status_code,headers={"content-type":response.headers.get("content-type","text/plain")},body=response.content)
        page.route("http://reki.test/**",route)
        page.goto("http://reki.test/")
        page.locator('[data-action="radio"]').first.click(timeout=10000)
        expect(page.locator("#radio-panel")).to_be_visible()
        page.locator("#r-preset").select_option("mood")
        expect(page.locator("#r-results .r-item")).to_have_count(20,timeout=15000)
        page.locator("#r-fix").click()
        page.locator("#r-preset").select_option("legacy")
        expect(page.locator("#r-preview-status")).to_contain_text("20 из")
        page.locator("#r-compare").click()
        expect(page.locator("#r-ab .r-item")).to_have_count(20,timeout=15000)
        page.locator("#r-ab select").first.select_option("good")
        expect(page.locator("#r-ab")).to_contain_text("100% подходят")
        page.locator("#r-preset").select_option("mood")
        page.locator("#r-start").click()
        expect(page.locator("#r-session")).to_contain_text("Радио активно",timeout=10000)
        page.wait_for_function("currentTrack !== null")
        page.evaluate("audio.pause(); addToQueue({id: 34,title:'Manual',artist:'X',duration:12});")
        original=page.evaluate("audio.src")
        for value in (10,20,30):
            page.locator('[data-feature="valence"] input[type="range"]').evaluate("(el,v)=>{el.value=v;el.dispatchEvent(new Event('input',{bubbles:true}))}",value)
        page.wait_for_timeout(650)
        assert page.evaluate("audio.src")==original
        page.locator("#r-apply").click()
        expect(page.locator("#r-session")).to_contain_text("Радио активно",timeout=10000)
        assert page.evaluate("playbackQueue.some(t=>t.title==='Manual')")
        page.evaluate("playbackQueue=playbackQueue.filter(t=>!t.radioAuto).concat(playbackQueue.filter(t=>t.radioAuto).slice(0,3)); Radio.refill()")
        page.wait_for_function("playbackQueue.filter(t=>t.radioAuto).length > 3")
        page.locator("#r-stop").click()
        assert page.evaluate("playbackQueue.every(t=>!t.radioAuto)&&!radioMode")
        page.locator('[data-group="clap"]').uncheck()
        page.locator('[data-mode="sample"]').click()
        expect(page.locator("#r-job-status")).to_contain_text("queued",timeout=8000)
        jid=store.status()["id"]
        assert store.status()["spec"]["include_ids"]==[0,1] or 0 in store.status()["spec"]["include_ids"]
        page.reload();page.locator(".radio-nav").click()
        expect(page.locator("#r-job-status")).to_contain_text("queued")
        page.locator("#r-cancel").click()
        page.wait_for_function("document.getElementById('r-cancel').disabled")
        assert store.status()["cancel"]
        store.update_job(jid,{},"cancelled")
        expect(page.locator("#r-job-status")).to_contain_text("cancelled",timeout=8000)
        page.locator("#r-resume").click()
        expect(page.locator("#r-job-status")).to_contain_text("queued")
        assert client.post("/api/radio/jobs/"+jid+"/cancel",auth=("bob","test-bob")).status_code==403
        assert client.post("/api/radio/jobs/"+jid+"/resume",auth=("bob","test-bob")).status_code==403
        assert not errors, errors
        assert page.evaluate("Object.keys(JSON.parse(localStorage.getItem('reki.radio.v1.alice')).marks).length")>0
        auth[:]=["bob","test-bob"]
        page.reload();page.locator(".radio-nav").click()
        expect(page.locator("#r-owner-hint")).to_contain_text("только владелец")
        assert not page.locator("#r-job-actions").is_visible()
        assert page.evaluate("localStorage.getItem('reki.radio.v1.bob')===null")
        assert sum(path=="/api/radio/next" for path,_ in calls)>=3
        browser.close()
        print("Browser acceptance passed")


if __name__=="__main__" and sys.argv[1:]==["browser"]:
    browser()
