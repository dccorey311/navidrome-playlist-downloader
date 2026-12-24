import sys,time
from playwright.sync_api import sync_playwright
w,sw,ch=int(sys.argv[1]),sys.argv[2],sys.argv[3]
with sync_playwright() as pw:
    b=pw.chromium.launch(channel=ch) if ch!='shell' else pw.chromium.launch(); c=b.new_context(viewport=dict(width=1280,height=900),service_workers=sw); p=c.new_page(); p.set_default_timeout(20000)
    p.goto('http://localhost:8081/'); p.fill('input[name=username]','alice'); p.fill('input[name=password]','secret'); p.click('app-login button'); p.wait_for_selector('app-shell')
    p.wait_for_timeout(2000); p.click('nav >> text=My playlists'); p.wait_for_selector('text=Morning'); p.click('nav >> text=Import playlist')
    p.wait_for_timeout(w*1000); ev=[]; t=time.time(); n=lambda:round(time.time()-t,2)
    c.on('request',lambda r:ev.append((n(),'>',r.url[21:],bool(r.service_worker)))); c.on('requestfinished',lambda r:ev.append((n(),'<',r.url[21:],bool(r.service_worker)))); c.on('requestfailed',lambda r:ev.append((n(),'x',r.url[21:],r.failure)))
    p.click('nav >> text=My playlists')
    try: p.wait_for_selector('text=Morning'); r='ok'
    except Exception: r='HANG'
    print(w,sw,ch,time.strftime('%H:%M:%S'),r,n(),ev)
