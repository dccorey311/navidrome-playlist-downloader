import http.client,json,time,sys
def go(c,m,u,b=None,h={}):
    t=time.time(); c.request(m,u,b,h); r=c.getresponse(); d=r.read(); return r,d,round(time.time()-t,2)
c=http.client.HTTPConnection('localhost',8081,timeout=20)
r,d,_=go(c,'GET','/api/session'); print(d[:200])
r,d,_=go(c,'POST','/api/login',json.dumps(dict(username='alice',password='secret')),{'Content-Type':'application/json'}); ck=r.getheader('Set-Cookie').split(';')[0]; print(r.status)
for w in (1,100):
    time.sleep(w)
    for name,con in (('same connection',c),('new connection',http.client.HTTPConnection('localhost',8081,timeout=20))):
        try: r,d,t=go(con,'GET','/api/playlists',None,{'Cookie':ck}); print('plain',w,name,time.strftime('%H:%M:%S'),r.status,t)
        except Exception as e: print('plain',w,name,time.strftime('%H:%M:%S'),'HANG',repr(e))
