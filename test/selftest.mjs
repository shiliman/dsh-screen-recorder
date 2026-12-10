// dsh-screen-recorder host 自测：不启动真实录制，只验路由/围栏/错误分支。
import assert from 'node:assert/strict';
import { existsSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const DATA = path.join(process.env.LOCALAPPDATA || os.tmpdir(), 'dsh-screen-recorder');
const STATE = path.join(DATA, 'state.json');
const STOP = path.join(DATA, 'stop');

// 用一个干净的 state 起点
try { rmSync(STATE, { force: true }); } catch {}
try { rmSync(STOP, { force: true }); } catch {}

const routes = new Map();
let injectNames = null;

function makeCtx(connection) {
  return {
    inject(names, fn) {
      injectNames = names;
      fn({
        webServer: {
          register(route) {
            routes.set(route.path, route.handler);
            return () => routes.delete(route.path);
          },
        },
        connection,
        effect(fn) {
          fn();
        },
      });
    },
    effect(fn) {
      fn();
    },
  };
}

async function call(path, { method = 'GET', rejection } = {}) {
  const handler = routes.get(path);
  assert.ok(handler, 'route exists: ' + path);
  const req = { method, __rej: rejection };
  const out = { statusCode: 0, headers: {}, body: '' };
  const res = {
    set statusCode(v) { out.statusCode = v; },
    get statusCode() { return out.statusCode; },
    setHeader(k, v) { out.headers[k] = v; },
    end(body = '') { out.body = String(body); },
  };
  await handler(req, res);
  return out;
}

const json = (out) => JSON.parse(out.body || '{}');

// 1) 拿不到 connection -> fail-closed 503
{
  const mod = await import('../index.js');
  mod.apply(makeCtx({}));
  assert.deepEqual(injectNames, ['webServer', 'connection']);
  const r = await call('/dsh-screen-recorder/status');
  assert.equal(r.statusCode, 503);
  assert.equal(json(r).ok, false);
}

// 2) 有 connection：拒绝码原样回
{
  routes.clear();
  const mod = await import('../index.js?case=2');
  mod.apply(makeCtx({ requestRejection: () => 401 }));
  const r = await call('/dsh-screen-recorder/status', { rejection: 401 });
  assert.equal(r.statusCode, 401);
}

// 3) 鉴权通过 -> status 200，state 来自文件
{
  routes.clear();
  writeFileSync(STATE, JSON.stringify({ state: 'done', out: 'C:\\x\\rec.mp4', seconds: 3.2, frames: 96 }));
  const mod = await import('../index.js?case=3');
  mod.apply(makeCtx({ requestRejection: () => undefined }));
  const r = await call('/dsh-screen-recorder/status');
  assert.equal(r.statusCode, 200);
  const d = json(r).data;
  assert.equal(d.state, 'done');
  assert.equal(d.out, 'C:\\x\\rec.mp4');
  assert.ok('pythonOk' in d && 'recorderOk' in d);
}

// 4) 方法不对 -> 405
{
  const r = await call('/dsh-screen-recorder/start', { method: 'GET' });
  assert.equal(r.statusCode, 405);
  assert.equal(json(r).ok, false);
}

// 5) stop 写停止标记（录制进程不在也能安全返回）
{
  const r = await call('/dsh-screen-recorder/stop', { method: 'POST' });
  assert.equal(r.statusCode, 200);
  assert.ok(existsSync(STOP), 'stop marker written');
  assert.equal(json(r).ok, true);
  try { rmSync(STOP, { force: true }); } catch {}
}

console.log('SELFTEST OK 5/5');


