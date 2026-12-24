import httpx
from aiohttp import web
from tests.fake_navidrome import FakeNavidrome
nd=FakeNavidrome(); nd.add_playlist('alice','Morning',[nd.add_song('Hey Jude','The Beatles','1',431), nd.add_song('Aerodynamic','Daft Punk','Discovery',213)])
async def add(r):
    d=await r.json(); return web.json_response(nd.add_song(d['title'],d['artist'],'',d['duration']))
async def rest(r):
    x=nd.handle(httpx.Request(r.method,str(r.url),content=await r.read())); return web.Response(body=x.content,status=x.status_code,content_type='application/json')
a=web.Application(); a.router.add_post('/_add',add); a.router.add_route('*','/rest/{x:.*}',rest); web.run_app(a,port=4533)
