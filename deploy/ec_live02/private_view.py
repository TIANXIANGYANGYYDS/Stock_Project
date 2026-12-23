"""Browser client for this user's MT4 desktop. The only listener is a private Unix socket."""
import asyncio
from pathlib import Path
import os
from aiohttp import WSMsgType, web

ROOT = Path('.local/ec_live02').resolve()
ASSETS = ROOT / 'runtime/usr/share/novnc'
SOCKET = ROOT / 'runtime/ws/view.sock'
HOST = '127.0.0.1:17884'
PAGE = """<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">
<title>EC Live02 · 只读行情终端</title>
<style>
body{margin:0;background:#122438;color:#fff;font:14px sans-serif;display:flex;flex-direction:column;height:100vh}
header{padding:9px 15px;line-height:1.8}
#screen{flex:auto;min-height:0}
button{margin-left:12px;padding:4px 10px;cursor:pointer}
#state{margin-left:12px;color:#8de6c7}
</style>
<header>ECMarkets-Live02 · 仅用投资人只读密码登录，保持自动交易关闭。请直接键入，剪贴板已禁用。
<button id="focus" disabled>启用键盘输入</button><span id="state" role="status">连接中</span></header>
<div id="screen"></div>
<script type="module">
import RFB from '/core/rfb.js';
const state = document.getElementById('state');
const focus = document.getElementById('focus');
const rfb = new RFB(document.getElementById('screen'), 'ws://' + location.host + '/rfb');
rfb.scaleViewport = true;
rfb.viewOnly = false;
rfb.focusOnClick = true;
focus.addEventListener('click', () => rfb.focus());
rfb.addEventListener('connect', () => {
    state.textContent = '已连接，点击输入框即可控制';
    focus.disabled = false;
    rfb.focus();
});
rfb.addEventListener('disconnect', () => {
    focus.disabled = true;
    state.textContent = '已断开，请检查 SSH 转发或刷新重连';
});
</script></html>"""


@web.middleware
async def guard(request, handler):
    if request.host != HOST:
        raise web.HTTPForbidden()
    if request.headers.get('Sec-Fetch-Site', 'none') not in ('none','same-origin'):
        raise web.HTTPForbidden()
    reply = await handler(request)
    if not reply.prepared:
        reply.headers.update({'X-Frame-Options':'DENY','Cache-Control':'no-store',
                              'Referrer-Policy':'no-referrer',
                              'Content-Security-Policy':"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src ws://"+HOST+"; frame-ancestors 'none'"})
    return reply


async def page(_):
    return web.Response(text=PAGE,content_type='text/html')


async def bridge(request):
    if request.headers.get('Origin') != 'http://'+HOST:
        raise web.HTTPForbidden()
    reader, writer = await asyncio.open_unix_connection(ROOT / 'runtime/ws/rfb.sock')
    ws = web.WebSocketResponse(heartbeat=20)
    async def browser():
        async for m in ws:
            if m.type != WSMsgType.BINARY:
                break
            writer.write(m.data)
            await writer.drain()
    async def server():
        while data := await reader.read(65536):
            await ws.send_bytes(data)
    tasks = []
    try:
        await ws.prepare(request)
        tasks = [asyncio.create_task(browser()),asyncio.create_task(server())]
        await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        writer.close()
        await ws.close()
    return ws


if __name__ == '__main__':
    os.umask(0o177)
    app = web.Application(middlewares=[guard])
    app.router.add_get('/',page)
    app.router.add_get('/rfb',bridge)
    for name in ('core','vendor'):
        app.router.add_static('/'+name, ASSETS / name)
    web.run_app(app, path=str(SOCKET), access_log=None, print=None)
