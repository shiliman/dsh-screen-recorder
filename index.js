/**
 * dsh-screen-recorder（host）：小范围录屏的启动/停止/状态接口。
 * 桌面录制由 recorder.py 完成（GDI BitBlt + ffmpeg），这里只负责拉起进程、写停止标记、读状态。
 *
 * 安全：所有路由先过 connection.requestRejection（Host/Origin 围栏 + 登录态），
 * 拿不到 connection 服务时 fail-closed 503，绝不裸奔。
 */
import { spawn } from 'node:child_process';
import { existsSync, readFileSync, writeFileSync, rmSync, openSync, closeSync, mkdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'dsh-screen-recorder';
export const inject = [];

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DATA = path.join(process.env.LOCALAPPDATA || os.tmpdir(), 'dsh-screen-recorder');
const STATE = path.join(DATA, 'state.json');
const CONFIG = path.join(DATA, 'config.json');
const UI_MIN = 0.8;
const UI_MAX = 2.0;
const UI_STEP = 0.1;


/** 控制条字号倍率：与 recorder.py 共用 config.json 的 uiFontScale（0.8–2.0）。 */
function readUiScale() {
  try {
    const j = JSON.parse(readFileSync(CONFIG, 'utf8'));
    const v = Number(j && j.uiFontScale);
    if (!Number.isFinite(v)) return 1.0;
    return Math.round(Math.min(UI_MAX, Math.max(UI_MIN, v)) * 100) / 100;
  } catch {
    return 1.0;
  }
}


function writeUiScale(v) {
  const scale = Math.round(Math.min(UI_MAX, Math.max(UI_MIN, v)) * 100) / 100;
  let data = {};
  try {
    const j = JSON.parse(readFileSync(CONFIG, 'utf8'));
    if (j && typeof j === 'object' && !Array.isArray(j)) data = j;
  } catch {
    data = {};
  }
  data.uiFontScale = scale;
  try {
    mkdirSync(DATA, { recursive: true });
    writeFileSync(CONFIG, JSON.stringify(data, null, 2), 'utf8');
  } catch {
    // 写不进去就算了：recorder 会退回默认 1.0，面板跟着显示读到的值
  }
  return scale;
}
const STOP = path.join(DATA, 'stop');
const DOWNLOADS = path.join(os.homedir(), 'Downloads', '录屏');

const RECORDER = process.env.DSH_RECORDER || path.join(HERE, 'recorder.py');

const PYTHON_CANDIDATES = [
  process.env.DSH_PYTHON,
  process.env.DSH_HOME && path.join(process.env.DSH_HOME, 'dsh-runtimes', 'dsh-primary-runtime', 'dependencies', 'python', 'python.exe'),
  path.join(HERE, '.venv', 'Scripts', 'python.exe'),
  'python',
  'python3',
].filter(Boolean);

const START_TIMEOUT_MS = 12_000;
const STOP_TIMEOUT_MS = 8_000;
const POLL_STEP_MS = 500;

// 录制模式：opaque = mp4(H.264，空白补黑)；alpha = mov(QuickTime Animation，空白真透明)。
// 存在宿主进程内存里：重启 DSH 复位成 opaque，面板会显示当前值，不做静默持久化。
let RECORD_MODE = process.env.DSH_RECORDER_ALPHA === '1' ? 'alpha' : 'opaque';
const MODES = { opaque: 'mp4 · 补黑', alpha: 'mov · 透明' };

function json(res, code, body) {
  res.statusCode = code;
  res.setHeader('content-type', 'application/json; charset=utf-8');
  res.setHeader('cache-control', 'no-store');
  res.end(JSON.stringify(body));
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const errText = (err) => (err ? String(err.message || err) : '未知错误');

function findPython() {
  for (const p of PYTHON_CANDIDATES) {
    try {
      if (existsSync(p)) return p;
    } catch {
      /* ignore */
    }
  }
  return null;
}

function readState() {
  try {
    const raw = readFileSync(STATE, 'utf8');
    const s = JSON.parse(raw);
    if (!s || typeof s !== 'object') return null;
    return s;
  } catch {
    return null;
  }
}

function recorderReady() {
  try {
    return existsSync(RECORDER);
  } catch {
    return false;
  }
}

function alive(pid) {
  if (!pid) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return !!(err && err.code === 'EPERM');
  }
}

function status() {
  const s = readState() || {};
  let state = s.state || 'idle';
  // 录制器进程没了但 state 还停在 recording（崩溃/被杀）→ 报中断，别让面板一直显示"录制中"。
  if ((state === 'recording' || state === 'selecting') && !alive(s.pid)) state = 'interrupted';
  return {
    state,
    out: s.out || null,
    seconds: s.seconds || null,
    frames: s.frames || null,
    started: s.started || null,
    box: s.box || null,
    outSize: s.out_size || null,
    python: findPython(),
    pythonOk: !!findPython(),
    recorder: RECORDER,
    recorderOk: recorderReady(),
    downloads: DOWNLOADS,
    mode: RECORD_MODE,
    modeLabel: MODES[RECORD_MODE],
    uiScale: readUiScale(),
    at: Date.now(),
  };
}

function startRecorder() {
  const py = findPython();
  if (!py) return Promise.resolve({ ok: false, error: '找不到 Python（dsh-primary-runtime）' });
  if (!recorderReady()) return Promise.resolve({ ok: false, error: `找不到录制脚本：${RECORDER}` });

  try {
    if (existsSync(STOP)) rmSync(STOP, { force: true });
  } catch {
    /* ignore */
  }

  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => {
      if (settled) return;
      settled = true;
      resolve(v);
    };

    let child;
    let logFd = null;
    try {
      mkdirSync(DATA, { recursive: true });
      logFd = openSync(path.join(DATA, 'recorder.log'), 'a');
    } catch {
      logFd = null;
    }
    try {
      child = spawn(py, [RECORDER], {
        detached: true,
        stdio: ['ignore', logFd === null ? 'ignore' : logFd, logFd === null ? 'ignore' : logFd],
        windowsHide: true,
        cwd: path.dirname(RECORDER),
        env: { ...process.env, DSH_RECORDER_ALPHA: RECORD_MODE === 'alpha' ? '1' : '0' },
      });
    } catch (err) {
      if (logFd !== null) {
        try { closeSync(logFd); } catch { /* ignore */ }
      }
      return done({ ok: false, error: `无法启动 Python：${errText(err)}` });
    }
    if (logFd !== null) {
      try { closeSync(logFd); } catch { /* ignore */ }
    }
    // 必须挂 error，否则 spawn 失败会变成未捕获异常把宿主带走。
    child.on('error', (err) => {
      done({ ok: false, error: `启动进程失败（${(err && err.code) || 'ERROR'}）：${errText(err)}` });
    });
    child.unref();

    (async () => {
      const t0 = Date.now();
      while (!settled && Date.now() - t0 < START_TIMEOUT_MS) {
        await sleep(POLL_STEP_MS);
        if (settled) return;
        const s = readState();
        if (s && (s.state === 'selecting' || s.state === 'recording')) {
          return done({ ok: true, state: s.state });
        }
      }
      if (!settled) done({ ok: true, state: 'starting' }); // 用户可能还在拖框，交给轮询看结果
    })();
  });
}

async function stopRecorder() {
  try {
    writeFileSync(STOP, String(Date.now()), 'utf8');
  } catch (err) {
    return { ok: false, error: '写停止标记失败：' + errText(err) };
  }
  const t0 = Date.now();
  while (Date.now() - t0 < STOP_TIMEOUT_MS) {
    await sleep(POLL_STEP_MS);
    const s = readState();
    if (s && s.state === 'done') return { ok: true, state: 'done', out: s.out };
  }
  return { ok: true, state: 'stopping', message: '已发送停止，稍后看结果' };
}

export function apply(ctx) {
  const guard = (connection, req, res) => {
    if (!connection || typeof connection.requestRejection !== 'function') {
      console.error('[dsh-screen-recorder] connection 服务不可用，接口 fail-closed');
      json(res, 503, { ok: false, message: '宿主 connection 服务不可用，接口已 fail-closed' });
      return true;
    }
    let rejection;
    try {
      rejection = connection.requestRejection(req);
    } catch (err) {
      console.error('[dsh-screen-recorder] requestRejection 抛错，按拒绝处理', err);
      json(res, 503, { ok: false, message: '鉴权检查失败，接口已 fail-closed' });
      return true;
    }
    if (rejection === undefined) return false;
    res.statusCode = rejection;
    res.end();
    return true;
  };

  const whenWebServer = (route) => {
    ctx.inject(['webServer', 'connection'], (webCtx) => {
      const server = webCtx.webServer;
      const connection = webCtx.connection;
      if (!server || typeof server.register !== 'function') {
        console.error('[dsh-screen-recorder] webServer 不可用，路由未注册：' + route.path);
        return;
      }
      try {
        webCtx.effect(
          () =>
            server.register({
              kind: route.kind,
              path: route.path,
              handler: async (req, res) => {
                if (guard(connection, req, res)) return;
                return route.handler(req, res);
              },
            }),
          'dsh-screen-recorder: ' + route.path
        );
      } catch (err) {
        console.error('[dsh-screen-recorder] 路由注册失败 ' + route.path, err);
      }
    });
  };

  whenWebServer({
    kind: 'exact',
    path: '/dsh-screen-recorder/status',
    handler: async (req, res) => {
      if (req.method !== 'GET' && req.method !== 'HEAD') {
        return json(res, 405, { ok: false, message: '只接受 GET' });
      }
      return json(res, 200, { ok: true, data: status() });
    },
  });

  whenWebServer({
    kind: 'exact',
    path: '/dsh-screen-recorder/start',
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        return json(res, 405, { ok: false, message: '只接受 POST' });
      }
      const s = status();
      if (s.state === 'recording' || s.state === 'selecting') {
        return json(res, 200, { ok: true, already: true, state: s.state });
      }
      const r = await startRecorder();
      return json(res, 200, r);
    },
  });

  whenWebServer({
    kind: 'exact',
    path: '/dsh-screen-recorder/font',
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        return json(res, 200, { ok: true, uiScale: readUiScale() });
      }
      let raw = '';
      try {
        raw = String(new URL(req.url, 'http://127.0.0.1').searchParams.get('s') || '');
      } catch {
        raw = '';
      }
      const delta = Number(raw);
      if (!Number.isFinite(delta) || delta === 0) {
        return json(res, 400, { ok: false, error: '缺少或非法的字号增量 s=<±0.1|目标倍率>' });
      }
      // 传 ±0.1 表示相对调整；传绝对值（如 1.3）也认：>0.5 且不超范围时按绝对值处理
      const cur = readUiScale();
      const want = Math.abs(delta) >= 0.5 && Math.abs(delta) <= UI_MAX ? delta : cur + delta;
      const scale = writeUiScale(want);
      return json(res, 200, {
        ok: true,
        uiScale: scale,
        message: `控制条字号 ${scale.toFixed(1)}×（下一次录制生效）`,
      });
    },
  });

  whenWebServer({
    kind: 'exact',
    path: '/dsh-screen-recorder/mode',
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        return json(res, 405, { ok: false, message: '只接受 POST' });
      }
      let m = '';
      try {
        m = String(new URL(req.url, 'http://127.0.0.1').searchParams.get('m') || '');
      } catch {
        m = '';
      }
      if (!m) return json(res, 400, { ok: false, error: '缺少模式参数 m=opaque|alpha' });
      if (!MODES[m]) return json(res, 400, { ok: false, error: `不认识的模式：${m}` });
      const s = status();
      // 录制中切模式没有意义（编码器已经按旧模式起来了），直接拒绝并说明，别静默忽略。
      if (s.state === 'recording' || s.state === 'selecting') {
        return json(res, 409, {
          ok: false,
          error: '正在录制，结束后再切模式',
          mode: RECORD_MODE,
        });
      }
      RECORD_MODE = m;
      return json(res, 200, {
        ok: true,
        mode: RECORD_MODE,
        modeLabel: MODES[RECORD_MODE],
        message: `已切到 ${MODES[RECORD_MODE]}，下一次录制生效`,
      });
    },
  });

  whenWebServer({
    kind: 'exact',
    path: '/dsh-screen-recorder/stop',
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        return json(res, 405, { ok: false, message: '只接受 POST' });
      }
      const r = await stopRecorder();
      return json(res, 200, r);
    },
  });

  whenWebServer({
    kind: 'exact',
    path: '/dsh-screen-recorder/open',
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        return json(res, 405, { ok: false, message: '只接受 POST' });
      }
      try {
        // 用 /select 让资源管理器把窗口带到前台选中「录屏」文件夹；
        // 直接 explorer.exe <dir> 在窗口已存在时只会复用、不会置于前台。
        const child = spawn('explorer.exe', ['/select,' + DOWNLOADS], { detached: true, stdio: 'ignore' });
        child.on('error', () => {});
        child.unref();
      } catch (err) {
        return json(res, 200, { ok: false, error: errText(err) });
      }
      return json(res, 200, { ok: true, dir: DOWNLOADS });
    },
  });
}
