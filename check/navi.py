import httpx
from aiohttp import web
from tests.fake_navidrome import FakeNavidrome
nd=FakeNavidrome(); nd.add_playlist('alice','Morning',[nd.add_song('Hey Jude','The Beatles','1',431), nd.add_song('Aerodynamic','Daft Punk','Discovery',213)])
async def add(r):
    d=await r.json(); return web.json_response(nd.add_song(d['title'],d['artist'],'',d['duration']))
async def rest(r):
    x=nd.handle(httpx.Request(r.method,str(r.url),content=await r.read())); return web.Response(body=x.content,status=x.status_code,content_type='application/json')
import asyncio,os,subprocess
def ff(out,*args):
    if not os.path.exists(out): subprocess.run(['ffmpeg','-v','error','-y',*args,out],check=True)
async def media(r):
    n=r.match_info['n']; out='/tmp/'+n
    if n=='square.jpg': ff(out,'-f','lavfi','-i','testsrc=size=544x544','-frames:v','1')
    elif n=='wide.jpg': ff(out,'-f','lavfi','-i','testsrc=size=1280x720','-frames:v','1')
    else: await asyncio.to_thread(ff,out,'-f','lavfi','-i','sine=duration='+str(int(n.split('.')[0])),'-c:a','libopus','-b:a','32k')
    if 'slow' not in r.query: return web.FileResponse(out)
    d=open(out,'rb').read(); x=web.StreamResponse(headers={'Content-Length':str(len(d))}); await x.prepare(r)
    for k in range(0,len(d),20000): await x.write(d[k:k+20000]); await asyncio.sleep(1)
    return x
a=web.Application(); a.router.add_get('/media/{n}',media); a.router.add_post('/_add',add); a.router.add_route('*','/rest/{x:.*}',rest); web.run_app(a,port=4533)
