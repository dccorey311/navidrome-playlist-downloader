import json,os,subprocess,time,traceback,urllib.request,urllib.parse
from playwright.sync_api import sync_playwright
B='http://localhost:8081/'; os.makedirs('shots',exist_ok=True); res=[]
def check(name):
    def deco(f):
        t=time.time()
        try: r=f(); res.append(('PASS',name,r))
        except Exception as e: res.append(('FAIL',name,str(e)[:600])); page.screenshot(path=f'shots/fail-{len(res)}.png',full_page=True); page.keyboard.press('Escape'); page.wait_for_timeout(500)
        print(*res[-1],round(time.time()-t),'s',flush=True)
    return deco
def hist(): return ctx.request.get(B+'history').json()
def settle(n,t=240):
    end=time.time()+t
    while time.time()<end:
        h=hist()
        if not h['queue'] and not h['pending'] and len(h['done'])>=n: return h
        time.sleep(2)
    raise Exception('not settled: '+json.dumps(hist())[:800])
def probe(f):
    o=json.loads(subprocess.check_output(['docker','exec','app','ffprobe','-v','error','-show_format','-show_streams','-of','json','/downloads/'+f]))
    pic=[s for s in o['streams'] if s['codec_type']=='video']
    assert pic and pic[0]['width']==pic[0]['height'],('cover',pic); t={k.lower():v for k,v in o['format']['tags'].items()}
    assert t.get('title') and t.get('artist'),t
    return round(float(o['format']['duration'])),t['title'],t['artist'],f"{pic[0]['width']}x{pic[0]['height']}"
def mp3s(): return sorted(f for f in os.listdir('review') if f.endswith('.mp3'))
def tab(n): page.click(f'nav >> text={n}')
def wide(): assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
def add(url): tab('Download'); page.fill('input[placeholder^=Enter] >> visible=true',url); page.click('app-download-tab button[type=submit] >> visible=true')
def clear():
    ids=[d['url'] for d in hist()['done']]
    page.click('text=Clear completed'); 
import threading
slow=[]
def ping():
    while True:
        t=time.time()
        try: urllib.request.urlopen(B+'healthz',timeout=10).read()
        except Exception: slow.append(99)
        slow.append(time.time()-t); time.sleep(.3)
threading.Thread(target=ping,daemon=True).start()
with sync_playwright() as pw:
    br=pw.chromium.launch(); ctx=br.new_context(viewport=dict(width=1280,height=900)); page=ctx.new_page(); page.set_default_timeout(15000)
    cons=[]; page.on('console',lambda m:cons.append(m.text) if m.type=='error' else None)
    page.on('dialog',lambda d:d.accept())
    page.goto(B); page.wait_for_selector('input[name=username]'); page.screenshot(path='shots/desktop-login.png')
    page.fill('input[name=username]','alice'); page.fill('input[name=password]','secret'); page.click('app-login button'); page.wait_for_selector('app-shell'); page.wait_for_timeout(1000)
    page.evaluate("localStorage.setItem('metube_clip_end','1:06')"); page.reload(); page.wait_for_selector('app-shell'); page.wait_for_timeout(1000)
    @check('cookies upload and delete')
    def _():
        page.set_input_files('#cookie-upload',{'name':'cookies.txt','mimeType':'text/plain','buffer':b'# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t0\ta\tb\n'})
        page.wait_for_selector('text=Cookies active'); page.click('app-download-tab .btn-outline-danger >> visible=true'); page.wait_for_selector('text=No cookies configured')
    @check('single song, full length although a clip end and ?t= are given')
    def _():
        add('https://www.youtube.com/watch?v=fa5IWHDbftI&t=90'); h=settle(1); f=mp3s(); assert f==['Daft Punk - One More Time.mp3'],(f,[d.get('error') or d.get('msg') for d in h['done']])
        p=probe(f[0]); assert abs(p[0]-320)<=2,p; return p
    @check('same video is not downloaded twice')
    def _():
        m=os.stat('review/Daft Punk - One More Time.mp3').st_mtime; add('https://www.youtube.com/watch?v=fa5IWHDbftI'); time.sleep(3); settle(1); assert len(mp3s())==1 and os.stat('review/Daft Punk - One More Time.mp3').st_mtime==m
    @check('short playlist with two videos of one name')
    def _():
        add('https://www.youtube.com/playlist?list=OLAK5uy_nmJ7jtD5ncNAV4jQhaP9WuiKIiiUkrjAQ'); time.sleep(8); h=settle(4); r=[(f,probe(f)) for f in mp3s()]
        assert len(r)==4,(r,[(d['title'],d.get('error') or d.get('msg')) for d in h['done']]); assert not [d for d in os.listdir('review') if os.path.isdir('review/'+d) and d!='.metube']; return r
    page.screenshot(path='shots/desktop-download.png',full_page=True)
    @check('Browse, pick one entry')
    def _():
        tab('Download'); page.fill('input[placeholder^=Enter] >> visible=true','https://www.youtube.com/playlist?list=OLAK5uy_mEC7F1xzswzJY4ljJCZxhq_l3ZKVwdAE0'); page.click('.dropdown-toggle-split >> visible=true'); page.click('text=Browse… >> visible=true')
        row=page.locator('.modal tbody tr',has_text='On / Off'); row.locator('input').click(timeout=30000); page.click('text=Add selected (1)'); time.sleep(5); h=settle(5); f=[x for x in mp3s() if 'Off' in x]; assert len(f)==1,(f,h['done'][-1]); return f,probe(f[0])
    @check('Import URLs')
    def _():
        page.click('button:has-text("Import URLs") >> visible=true'); page.wait_for_timeout(400); page.fill('.modal textarea','https://www.youtube.com/watch?v=HmH7myvoiT8\nhttps://www.youtube.com/watch?v=iRHo9cz2wFc\n'); page.click('.modal-footer >> text=Import URLs'); page.wait_for_selector('text=Finished importing 2 URLs.',timeout=60000); page.click('.modal-footer >> text=Close'); h=settle(7); assert len(mp3s())==7,mp3s(); return mp3s()
    @check('Cancel a running download')
    def _():
        n=len(mp3s()); add('https://www.youtube.com/watch?v=aqz-KE-bpKQ'); page.wait_for_selector('app-downloading-section tbody tr',timeout=40000); page.click('app-downloading-section [aria-label^=Remove]'); time.sleep(6); h=hist(); assert not h['queue'] and len(mp3s())==n; return [x for x in os.listdir('review')]
    @check('Retry a failed download')
    def _():
        add('https://www.youtube.com/watch?v=aaaaaaaaaaa'); page.wait_for_selector('app-completed-section [aria-label^="Retry download"]',timeout=40000); page.wait_for_timeout(500)
        with page.expect_response(lambda r:r.url.endswith('/retry'),timeout=60000) as r: page.click('app-completed-section [aria-label^="Retry download"]')
        assert r.value.status==200; return r.value.json()
    @check('YouTube playlist: Download missing')
    def _():
        tab('Import playlist'); page.fill('input[name=url]','https://music.youtube.com/playlist?list=OLAK5uy_mz6eafmqdRHSaR4IwG0ll6J6rgv0_ZpGw'); page.click('app-import-tab button:text-is("Match")'); page.wait_for_selector('.track',timeout=60000)
        assert page.locator('.track.matched').count()==1; b=page.locator('app-import-tab button:has-text("Download missing")'); t=b.inner_text(); assert '(4)' in t,t; n=len(mp3s()); b.click(); page.wait_for_selector('text=being added to the Download tab'); time.sleep(12); settle(1); f=mp3s(); return t,len(f)-n,f
    @check('Check again after the library has a song')
    def _():
        urllib.request.urlopen(urllib.request.Request('http://localhost:4533/_add',json.dumps(dict(title='Digital Love',artist='Daft Punk',duration=302)).encode(),{'Content-Type':'application/json'})); page.click('app-import-tab button:has-text("Check again") >> nth=0'); page.wait_for_selector('text=1 more song is in the library now.'); assert page.locator('.track.matched').count()==2
    page.screenshot(path='shots/desktop-import-youtube.png',full_page=True)
    @check('Spotify playlist: search, then download')
    def _():
        page.click('app-import-tab button:has-text("Start over")'); page.fill('input[name=url]','https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M'); page.click('app-import-tab button:text-is("Match")'); page.wait_for_selector('text=/Download missing \\(\\d/',timeout=60000); n=set(mp3s())
        page.click('app-import-tab button:has-text("Download missing")'); page.wait_for_selector('text=On YouTube:',timeout=150000); s=page.inner_text('text=On YouTube:'); page.screenshot(path='shots/desktop-import-spotify.png',full_page=True); q=hist(); assert not q['queue']; assert set(mp3s())==n
        page.click('app-import-tab button:has-text("Download selected")'); page.wait_for_selector('text=being added to the Download tab'); time.sleep(15); settle(1); new=sorted(set(mp3s())-n); assert new; return s,[(f,probe(f)) for f in new]
    @check('server answers quickly while downloading')
    def _(): assert slow and max(slow)<1.5,max(slow); return len(slow),round(max(slow),2)
    @check('no console errors')
    def _(): assert not [c for c in cons if '400' not in c],cons
    @check('first click on My playlists after idling')
    def _():
        r=[]
        for idle in (10,45,100):
            tab('Import playlist'); page.wait_for_timeout(idle*1000); t=time.time(); page.click('nav >> text=My playlists'); page.wait_for_selector('text=Morning'); r.append((idle,round(time.time()-t,2)))
        return r
    tab('My playlists'); page.wait_for_timeout(800); page.screenshot(path='shots/desktop-playlists.png')
    ph=br.new_context(viewport=dict(width=375,height=812),storage_state=ctx.storage_state()); page=ph.new_page(); page.set_default_timeout(15000)
    @check('phone width, no sideways scroll')
    def _():
        page.goto(B); page.wait_for_selector('app-shell'); page.wait_for_timeout(1000)
        for t,n in (('Download','download'),('Import playlist','import'),('My playlists','playlists')): tab(t); page.wait_for_timeout(700); wide(); page.screenshot(path=f'shots/phone-{n}.png',full_page=True)
        page.click('text=Log out'); page.wait_for_selector('app-login'); wide(); page.screenshot(path='shots/phone-login.png')
print('\n'.join(map(str,res))); raise SystemExit(any(r[0]=='FAIL' for r in res))
