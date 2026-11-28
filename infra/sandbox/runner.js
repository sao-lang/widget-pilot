'use strict';

// M08 一次性沙箱内 runner：esbuild 编译 TSX -> jsdom 挂载渲染 -> 结构化断言。
// 无网络、无系统 API、只读根文件系统；所有诊断经 stdout JSON 回控制面。
//
// ADR-023 D 阶段（设备性能/续航影响检测）：渲染与虚拟帧推进在 worker_threads
// 内执行（eval worker），主线程 10s 软 deadline 强杀——widget 无限忙循环不再
// 撞 15s 硬超时降级为基础设施失败，而是结构化判 device_impact_cpu_budget 失败。
// 帧推进用虚拟时钟（setTimeout/setInterval/rAF 全部虚拟化），模拟 60s 设备时间，
// 采集定时器密度 / wall-time 占比 / 监听器泄漏 / device API 频率四类原始指标；
// 阈值判定收敛在 Python 侧 services/sandbox_runner/impact.py（单一事实来源
// packages/contracts/device-apis.json impact_thresholds），runner 只采集不判阈值。
const fs = require('fs');
const path = require('path');
const { Worker } = require('worker_threads');
const esbuild = require('esbuild');

const APP_DIR = '/app';
// worker 软 deadline：widget 卡死（忙循环/死锁）时强杀转结构化失败。
// 取 15s 硬超时的 2/3，给编译与 terminate 留余量。
const IMPACT_WORKER_DEADLINE_MS = 10000;

function readPayload() {
  return new Promise((resolve, reject) => {
    let data = '';
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', (chunk) => { data += chunk; });
    process.stdin.on('end', () => {
      try {
        resolve(JSON.parse(data));
      } catch (error) {
        reject(error);
      }
    });
    process.stdin.on('error', reject);
  });
}

async function compileTsx(source) {
  fs.writeFileSync('/tmp/widget.tsx', source, 'utf8');
  const entry = [
    "import React from 'react';",
    "import { createRoot } from 'react-dom/client';",
    "import Widget from './widget.tsx';",
    "const host = document.getElementById('root');",
    "createRoot(host).render(React.createElement(Widget, {",
    "  grid: '2x2', theme: 'default', locale: 'zh', tick: 0, data: {}",
    "}));",
  ].join('\n');
  fs.writeFileSync('/tmp/entry.jsx', entry, 'utf8');
  // @widget/bridge 模块桩（审计 2026-11-28 实测）：系统契约允许
  // `import ... from "@widget/bridge"`，沙箱必须兑现该承诺——否则模型照契约
  // 写 import 时 esbuild Could not resolve，必挂（此前通过纯靠模型碰巧用全局
  // bridge.call）。桩延迟取 window.bridge（import 先于挂载，调用时才解析），
  // 与 worker 注入的全局同源，capability_request 事件口径不变。
  const bridgeStubDir = '/tmp/node_modules/@widget/bridge';
  fs.mkdirSync(bridgeStubDir, { recursive: true });
  fs.writeFileSync(
    path.join(bridgeStubDir, 'package.json'),
    JSON.stringify({ name: '@widget/bridge', version: '1.0.0', main: 'index.js' }),
  );
  fs.writeFileSync(
    path.join(bridgeStubDir, 'index.js'),
    [
      "function getBridge() {",
      "  const b = (typeof window !== 'undefined' && window.bridge)",
      "    || (typeof globalThis !== 'undefined' && globalThis.bridge);",
      "  if (!b) throw new Error('bridge unavailable before mount');",
      "  return b;",
      "}",
      "function call() { return getBridge().call.apply(null, arguments); }",
      "module.exports = { call, bridge: { call }, default: { call } };",
      "",
    ].join('\n'),
    'utf8',
  );
  const built = await esbuild.build({
    absWorkingDir: '/tmp',
    entryPoints: ['/tmp/entry.jsx'],
    bundle: true,
    jsx: 'automatic',
    platform: 'browser',
    format: 'iife',
    write: false,
    nodePaths: ['/tmp/node_modules', path.join(APP_DIR, 'node_modules')],
    define: { 'process.env.NODE_ENV': '"development"' },
    logLevel: 'silent',
  });
  return built.outputFiles[0].text;
}

// ---------------------------------------------------------------------------
// worker 源码（eval worker，CommonJS）：jsdom 挂载 + 设备 mock + ADR-023 D 阶段
// 遥测采集。widget 卡死不会拖垮主线程；jsdom 路径由主线程解析后传入。
// 报告形状与原单线程版完全一致（stages.compile/render/bridge + interactions +
// device_calls + logs + snapshot），D 阶段启用时追加 device_impact 原始指标。
// ---------------------------------------------------------------------------
const WORKER_CODE = `
// ADR-023 §6.2-4 版本握手：worker 内上报版本号 + 注入阈值 hash（作用域在 worker 内）
const RUNNER_VERSION = '1';
function sha256Hex(text) {
  const crypto = require('crypto');
  return crypto.createHash('sha256').update(text, 'utf8').digest('hex');
}
'use strict';
const { parentPort, MessageChannel } = require('worker_threads');

// ADR-023 阈值兜底（同值副本）：运行时真值经 payload.device_impact.thresholds
// 注入（单一事实来源 packages/contracts/device-apis.json impact_thresholds）。
const FALLBACK_THRESHOLDS = {
  sim_seconds: 60,
  frame_ms: 1000,
  raf_frame_ms: 16,
  mount_budget_wall_ms: 1000,
  cpu_budget_wall_ms: 5000,
  frame_budget_wall_ms: 200,
  max_active_intervals: 3,
  max_ticks_per_second: 6,
  max_timers_total: 32,
  max_listener_duplicates: 0,
  max_device_api_calls_per_second: 5,
};

const INTERACTION_SELECTORS = {
  calendar_next_month: '[data-action="next-month"]',
  clock_tick: '[data-action="tick"]',
  alarm_toggle: '[data-action="alarm-toggle"]',
  task_check: '[data-action="task-check"]',
};

// ADR-010 §2.2/§2.3：设备 API mock 与调用序列上报（兜底契约，真值随 payload 注入）。
const DEVICE_CONTRACT_FALLBACK = {
  limits: {
    'device.getLocation': { min_interval_ms: 30000, doze_deferred: true },
    'device.getBattery': { min_interval_ms: 60000, doze_deferred: false },
    'device.getNetworkStatus': { min_interval_ms: 15000, doze_deferred: true },
    'device.sendNotification': { max_per_hour: 5, doze_deferred: false },
    'device.scheduleRefresh': { min_interval_ms: 1800000, doze_deferred: false },
    'device.storage.write': { max_per_second: 10, doze_deferred: false },
  },
  thresholds: {
    full_render_per_minute: 10,
    retry_window_calls: 3,
    anr_task_ms: 10000,
    bitmap_memory_factor: 6,
  },
};

const DEVICE_FAKE_VALUES = {
  location: { latitude: 39.9042, longitude: 116.4074 },
  battery: 80,
  network: { connected: true, type: 'wifi' },
};

const REACT_DEPTH_ERROR_TEXT = 'Maximum update depth exceeded';

function loadDeviceContract(payloadContract) {
  if (payloadContract && payloadContract.api_limits) {
    return {
      limits: payloadContract.api_limits,
      thresholds: Object.assign({}, DEVICE_CONTRACT_FALLBACK.thresholds, payloadContract.thresholds || {}),
    };
  }
  return DEVICE_CONTRACT_FALLBACK;
}

function safeKey(value) {
  return typeof value === 'string' ? value : undefined;
}

// ---------------------------------------------------------------------------
// ADR-023 D 阶段：虚拟时钟 + 遥测采集（语义与 device_sim telemetry.ts 一致）。
// 挂载期 sim.now=0（设备时间不流逝），帧推进期线性推进；device API 调用时刻、
// 计时器 tick、帧 wall 时间全部按 sim 时间采集。
// ---------------------------------------------------------------------------
function createSim(thresholds) {
  return {
    now: 0,
    thresholds,
    timers: new Map(),
    nextTimerId: 1,
    tickTimes: [],
    deviceCallTimes: [],
    frameWalls: [],
    cpuOverrun: false,
    mountWallMs: 0,
    reactDepthError: false,
    listenerCounts: new Map(),
    fnIds: new WeakMap(),
    nextFnId: 1,
  };
}

function fnKey(sim, type, fn) {
  if (typeof fn !== 'function') return null;
  let id = sim.fnIds.get(fn);
  if (id === undefined) {
    id = sim.nextFnId++;
    sim.fnIds.set(fn, id);
  }
  return String(type) + '\\u0000#' + id;
}

function trackAddListener(sim, type, fn) {
  const key = fnKey(sim, type, fn);
  if (!key) return;
  sim.listenerCounts.set(key, (sim.listenerCounts.get(key) || 0) + 1);
}

function trackRemoveListener(sim, type, fn) {
  const key = fnKey(sim, type, fn);
  if (!key) return;
  const count = sim.listenerCounts.get(key);
  if (count !== undefined) {
    if (count <= 1) sim.listenerCounts.delete(key);
    else sim.listenerCounts.set(key, count - 1);
  }
}

// 任意 1s sim 窗口内的时刻峰值（tick 密度与 device API 频率共用）。
function peakPerSecond(times) {
  const sorted = times.slice().sort((a, b) => a - b);
  let peak = 0;
  let left = 0;
  for (let right = 0; right < sorted.length; right += 1) {
    while (sorted[right] - sorted[left] >= 1000) left += 1;
    peak = Math.max(peak, right - left + 1);
  }
  return peak;
}

// 虚拟计时器：widget 的 setTimeout/setInterval/rAF 全部进 sim 队列，由帧推进驱动。
function installVirtualTimers(window, sim) {
  function schedule(kind, fn, ms) {
    const id = sim.nextTimerId;
    sim.nextTimerId += 1;
    const interval = Math.max(0, Number(ms) || 0);
    sim.timers.set(id, { id, kind, intervalMs: interval, at: sim.now + interval, fn, active: true });
    return id;
  }
  window.setTimeout = function (fn, ms) { return schedule('timeout', fn, ms); };
  window.setInterval = function (fn, ms) { return schedule('interval', fn, ms); };
  window.clearTimeout = function (id) {
    const timer = sim.timers.get(Number(id));
    if (timer) timer.active = false;
  };
  window.clearInterval = window.clearTimeout;
  window.requestAnimationFrame = function (fn) { return schedule('timeout', fn, sim.thresholds.raf_frame_ms); };
  window.cancelAnimationFrame = window.clearTimeout;
}

// 监听器注册表：同一 (type, fn引用) 重复注册可被 Python 门禁判泄漏。
function instrumentListeners(window, sim) {
  [window, window.document].forEach((target) => {
    const origAdd = target.addEventListener;
    const origRemove = target.removeEventListener;
    target.addEventListener = function (type, fn) {
      trackAddListener(sim, type, fn);
      return origAdd.apply(target, arguments);
    };
    target.removeEventListener = function (type, fn) {
      trackRemoveListener(sim, type, fn);
      return origRemove.apply(target, arguments);
    };
  });
}

// 帧推进：模拟 N 帧 × frame_ms 设备时间；每帧跑到期计时器并量真实 wall。
// 累计 wall 超 cpu 预算即置 cpuOverrun 提前熔断（剩余虚拟时间不再推进）。
function driveFrames(sim, errors) {
  const th = sim.thresholds;
  const totalFrames = Math.max(1, Math.round((th.sim_seconds * 1000) / th.frame_ms));
  for (let frame = 1; frame <= totalFrames; frame += 1) {
    if (sim.cpuOverrun) break;
    sim.now += th.frame_ms;
    const wall0 = process.hrtime.bigint();
    for (;;) {
      let due = null;
      sim.timers.forEach((timer) => {
        if (timer.active && timer.at <= sim.now && (due === null || timer.at < due.at)) due = timer;
      });
      if (!due) break;
      if (due.kind === 'timeout') {
        due.active = false;
      } else {
        due.at = sim.now + Math.max(due.intervalMs, 1);
      }
      sim.tickTimes.push(sim.now);
      if (typeof due.fn === 'function') {
        try {
          due.fn();
        } catch (error) {
          errors.push('timer: ' + (error && error.message ? error.message : String(error)));
        }
      }
      if ((Number(process.hrtime.bigint() - wall0) / 1e6) > th.frame_budget_wall_ms) break;
    }
    sim.frameWalls.push(Number(process.hrtime.bigint() - wall0) / 1e6);
    if (sim.frameWalls.reduce((a, b) => a + b, 0) > th.cpu_budget_wall_ms) sim.cpuOverrun = true;
  }
}

function installDeviceMock(window, payload, calls, sim) {
  const contract = loadDeviceContract(payload.device_contract);
  const limits = contract.limits;
  const lastAt = Object.create(null);
  const hourEvents = [];
  const secondEvents = [];
  const payloadEnv = (payload && payload.device_env) || {};
  const doze = Boolean(payloadEnv.doze);
  // ADR-023：设备时间走 sim 时钟（挂载期 0，帧推进期线性推进），确定性优先。
  const simClock = () => sim.now;

  function makeApi(apiName, handler) {
    return function (...fnArgs) {
      const startedAt = Date.now();
      const outcome = handler(fnArgs) || {};
      const code = outcome.code || 'OK';
      const tMs = simClock();
      const entry = {
        api: apiName,
        t_ms: tMs,
        code,
        duration_ms: outcome.durationMs !== undefined
          ? outcome.durationMs
          : Math.max(0, Date.now() - startedAt),
      };
      if (outcome.args && Object.keys(outcome.args).length > 0) entry.args = outcome.args;
      calls.push(entry);
      sim.deviceCallTimes.push(tMs);
      const result = { ok: outcome.ok !== false, code };
      if (outcome.value !== undefined) result.value = outcome.value;
      return result;
    };
  }

  function dozeGuard(apiName) {
    const spec = limits[apiName] || {};
    return doze && spec.doze_deferred ? { code: 'DOZE_DEFERRED', ok: false } : null;
  }

  function intervalLimited(apiName, value) {
    return () => {
      const blocked = dozeGuard(apiName);
      if (blocked) return blocked;
      const min = Number((limits[apiName] || {}).min_interval_ms) || 0;
      const nowMs = simClock();
      const last = lastAt[apiName];
      if (last !== undefined && nowMs - last < min) {
        return { code: 'RATE_LIMITED', ok: false };
      }
      lastAt[apiName] = nowMs;
      return { code: 'OK', value };
    };
  }

  function hourlyLimited(apiName, value) {
    return () => {
      const blocked = dozeGuard(apiName);
      if (blocked) return blocked;
      const max = Number((limits[apiName] || {}).max_per_hour) || 0;
      const nowMs = simClock();
      for (let i = hourEvents.length - 1; i >= 0; i -= 1) {
        if (nowMs - hourEvents[i] >= 3600000) hourEvents.splice(i, 1);
      }
      if (hourEvents.length >= max) return { code: 'QUOTA_EXCEEDED', ok: false };
      hourEvents.push(nowMs);
      return { code: 'OK', value };
    };
  }

  function perSecondLimited(apiName, value) {
    return (args) => {
      const blocked = dozeGuard(apiName);
      if (blocked) return blocked;
      const max = Number((limits[apiName] || {}).max_per_second) || 0;
      const nowMs = simClock();
      for (let i = secondEvents.length - 1; i >= 0; i -= 1) {
        if (nowMs - secondEvents[i] >= 1000) secondEvents.splice(i, 1);
      }
      if (secondEvents.length >= max) return { code: 'RATE_LIMITED', ok: false };
      secondEvents.push(nowMs);
      const key = safeKey(args[0]);
      return { code: 'OK', value, args: key === undefined ? undefined : { key } };
    };
  }

  const device = {
    getLocation: makeApi('device.getLocation', intervalLimited('device.getLocation', DEVICE_FAKE_VALUES.location)),
    getBattery: makeApi('device.getBattery', intervalLimited('device.getBattery', DEVICE_FAKE_VALUES.battery)),
    getNetworkStatus: makeApi('device.getNetworkStatus', intervalLimited('device.getNetworkStatus', DEVICE_FAKE_VALUES.network)),
    sendNotification: makeApi('device.sendNotification', hourlyLimited('device.sendNotification', { sent: true })),
    scheduleRefresh: makeApi('device.scheduleRefresh', (args) => {
      const blocked = dozeGuard('device.scheduleRefresh');
      if (blocked) return blocked;
      const ms = Number(args[0]);
      const min = Number((limits['device.scheduleRefresh'] || {}).min_interval_ms) || 0;
      if (!Number.isFinite(ms) || ms < min) return { code: 'DENIED', ok: false, args: { ms } };
      return { code: 'OK', value: { scheduled: true }, args: { ms } };
    }),
    storage: {
      write: makeApi('device.storage.write', perSecondLimited('device.storage.write', true)),
    },
    render: {
      update: makeApi('device.render.update', (args) => {
        const mode = args[0] === undefined ? 'full' : String(args[0]);
        return { code: 'OK', value: { updated: true }, args: { mode } };
      }),
    },
    compute: makeApi('device.compute', (args) => {
      const first = args[0];
      const second = args[1];
      let durationMs;
      let value;
      if (typeof first === 'number') durationMs = first;
      else if (typeof second === 'number') durationMs = second;
      const fn = typeof first === 'function' ? first : (typeof second === 'function' ? second : null);
      if (fn) {
        try {
          value = fn();
        } catch (_) {
          return { code: 'DENIED', ok: false };
        }
      }
      return { code: 'OK', value, durationMs };
    }),
  };
  device.device = device;

  window.__deviceCalls = calls;
  window.widgetDevice = device;
}

function measureRoot(window, grid) {
  const parts = String(grid || '2x2').split('x');
  const widthPx = Number(parts[0]) * 80;
  const heightPx = Number(parts[1]) * 80;
  let maxChildWidth = 0;
  let maxChildHeight = 0;
  window.document.querySelectorAll('*').forEach((element) => {
    const w = parseInt(element.style.width, 10);
    const h = parseInt(element.style.height, 10);
    if (Number.isFinite(w)) maxChildWidth = Math.max(maxChildWidth, w);
    if (Number.isFinite(h)) maxChildHeight = Math.max(maxChildHeight, h);
  });
  const root = window.document.getElementById('root');
  return {
    widthPx,
    heightPx,
    maxChildWidth,
    maxChildHeight,
    rootChildren: root ? root.children.length : 0,
    rootTextChars: root ? String(root.textContent || '').trim().length : 0,
  };
}

function impactMetrics(sim, root) {
  const th = sim.thresholds;
  const duplicateKeys = [];
  sim.listenerCounts.forEach((count, key) => {
    if (count > th.max_listener_duplicates + 1) duplicateKeys.push(key);
  });
  return {
    enabled: true,
    sim_seconds: th.sim_seconds,
    mount_wall_ms: Math.round(sim.mountWallMs),
    frames_run: sim.frameWalls.length,
    frame_wall_ms_total: Math.round(sim.frameWalls.reduce((a, b) => a + b, 0)),
    frame_wall_ms_max: sim.frameWalls.length ? Math.round(Math.max(...sim.frameWalls)) : 0,
    cpu_overrun: sim.cpuOverrun,
    timers_total: sim.timers.size,
    active_intervals: Array.from(sim.timers.values())
      .filter((timer) => timer.active && timer.kind === 'interval').length,
    max_ticks_per_second: peakPerSecond(sim.tickTimes),
    listener_duplicates: duplicateKeys.length,
    duplicate_listener_keys: duplicateKeys,
    device_calls_max_per_second: peakPerSecond(sim.deviceCallTimes),
    react_depth_error: sim.reactDepthError,
    root_children: root.rootChildren,
    root_text_chars: root.rootTextChars,
    max_child_width_px: root.maxChildWidth,
    max_child_height_px: root.maxChildHeight,
    thresholds: th,
  };
}

function runRender(jsdomModule, payload, compiled) {
  const thresholdsHash = sha256Hex(JSON.stringify((payload.device_impact && payload.device_impact.thresholds) || {}));
  const { JSDOM, VirtualConsole } = jsdomModule;
  const logs = [];
  const impactEnabled = Boolean(payload.device_impact && payload.device_impact.enabled === true);
  const th = Object.assign({}, FALLBACK_THRESHOLDS,
    (payload.device_impact && payload.device_impact.thresholds) || {});
  const sim = createSim(th);

  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', (error) => {
    const message = String((error && error.message) || '');
    if (message.includes(REACT_DEPTH_ERROR_TEXT)) sim.reactDepthError = true;
    logs.push('jsdom: ' + message);
  });
  virtualConsole.on('error', (...parts) => logs.push('console.error: ' + parts.join(' ')));

  const dom = new JSDOM(
    '<!doctype html><html><body><div id="root"></div></body></html>',
    { runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole },
  );
  const { window } = dom;
  global.window = window;
  global.document = window.document;
  Object.defineProperty(global, 'navigator', { value: window.navigator, configurable: true });
  global.HTMLElement = window.HTMLElement;
  global.Element = window.Element;
  global.Node = window.Node;
  window.IS_REACT_ACT_ENVIRONMENT = false;
  // React scheduler 在 jsdom window realm 里没有 MessageChannel 时回落到
  // setTimeout；注入 Node 的 MessageChannel 保持真宏任务刷新（与浏览器一致），
  // 虚拟计时器只接管 widget 代码的 setTimeout/setInterval。
  window.MessageChannel = MessageChannel;

  const errors = [];
  window.addEventListener('error', (event) => {
    const message = String(event.message || '');
    if (message.includes(REACT_DEPTH_ERROR_TEXT)) sim.reactDepthError = true;
    errors.push(message);
  });
  const events = [];
  const declared = new Set((payload.manifest && payload.manifest.capabilities) || []);
  window.__bridgeEvents = events;
  window.bridge = {
    call(capability) {
      const allowed = declared.has(capability);
      events.push({ type: 'capability_request', capability, allowed });
      if (!allowed) {
        events.push({ type: 'widget:error', code: 'CAPABILITY_DENIED', capability });
        throw new Error('CAPABILITY_DENIED: ' + capability);
      }
      return undefined;
    },
  };

  const deviceCalls = [];
  installDeviceMock(window, payload, deviceCalls, sim);
  if (impactEnabled) {
    installVirtualTimers(window, sim);
    instrumentListeners(window, sim);
  }

  const mountStarted = process.hrtime.bigint();
  window.eval(compiled);
  return new Promise((resolve) => {
    setTimeout(() => {
      sim.mountWallMs = Number(process.hrtime.bigint() - mountStarted) / 1e6;
      const grid = String((payload.manifest && payload.manifest.grid) || '2x2');
      const mountRoot = measureRoot(window, grid);
      const postRoot = {
        children: mountRoot.rootChildren,
        textChars: mountRoot.rootTextChars,
        maxWidthPx: mountRoot.maxChildWidth,
        maxHeightPx: mountRoot.maxChildHeight,
      };
      if (impactEnabled) {
        driveFrames(sim, errors);
        // 帧推进是同步的：让 MessageChannel 队列里的 React 刷新落地后再量 DOM。
        setTimeout(() => {
          const after = measureRoot(window, grid);
          postRoot.children = after.rootChildren;
          postRoot.textChars = after.rootTextChars;
          postRoot.maxWidthPx = after.maxChildWidth;
          postRoot.maxHeightPx = after.maxChildHeight;
          resolve(buildReport(window, grid, mountRoot, postRoot, errors, events, deviceCalls, sim, dom, impactEnabled, logs, compiled, thresholdsHash));
        }, 30);
      } else {
        resolve(buildReport(window, grid, mountRoot, postRoot, errors, events, deviceCalls, sim, dom, impactEnabled, logs, compiled, thresholdsHash));
      }
    }, 30);
  });
}

function buildReport(window, grid, mountRoot, postRoot, errors, events, deviceCalls, sim, dom, impactEnabled, logs, compiled, thresholdsHash) {
  const interactions = Object.keys(INTERACTION_SELECTORS).map((name) => {
    const element = window.document.querySelector(INTERACTION_SELECTORS[name]);
    if (!element) return { name, passed: true, applicable: false };
    const before = element.textContent;
    try {
      element.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
    } catch (error) {
      errors.push(name + ': ' + error.message);
    }
    const after = element.textContent;
    const changed = before !== after || element.getAttribute('data-changed') !== null;
    return { name, passed: changed, applicable: true };
  });

  const report = {
    stages: {
      compile: { compiled },
      render: {
        grid,
        width_px: mountRoot.widthPx,
        height_px: mountRoot.heightPx,
        max_child_width_px: mountRoot.maxChildWidth,
        max_child_height_px: mountRoot.maxChildHeight,
        errors,
      },
      bridge: { events },
    },
    interactions,
    device_calls: deviceCalls.slice(),
    logs: logs.join('\\n'),
    snapshot: dom.serialize(),
  };
  if (impactEnabled) {
    report.device_impact = impactMetrics(sim, {
      rootChildren: postRoot.children,
      rootTextChars: postRoot.textChars,
      maxChildWidth: postRoot.maxWidthPx,
      maxChildHeight: postRoot.maxHeightPx,
    });
    report.runner_version = RUNNER_VERSION;
    report.thresholds_hash = thresholdsHash;
  }
  return report;
}

function fatalReport(compiled, grid, message) {
  return {
    stages: {
      compile: { compiled },
      render: {
        grid,
        width_px: -1,
        height_px: -1,
        max_child_width_px: -1,
        max_child_height_px: -1,
        errors: [message],
      },
      bridge: { events: [] },
    },
    interactions: [],
    device_calls: [],
    logs: message,
    snapshot: '',
  };
}

parentPort.once('message', (message) => {
  const jsdomModule = require(message.jsdomPath);
  const grid = String((message.payload.manifest && message.payload.manifest.grid) || '2x2');
  try {
    runRender(jsdomModule, message.payload, message.compiled).then(
      (report) => parentPort.postMessage({ report }),
      (error) => parentPort.postMessage({
        report: fatalReport(message.compiled, grid, 'worker: ' + (error && error.message ? error.message : String(error))),
      }),
    );
  } catch (error) {
    parentPort.postMessage({
      report: fatalReport(message.compiled, grid, 'worker: ' + (error && error.message ? error.message : String(error))),
    });
  }
});
`;

async function runInWorker(compiled, payload) {
  let jsdomPath = '';
  try {
    jsdomPath = require.resolve('jsdom');
  } catch (_) {
    jsdomPath = '';
  }
  return new Promise((resolve) => {
    let settled = false;
    const worker = new Worker(WORKER_CODE, { eval: true });
    const deadline = setTimeout(() => {
      if (settled) return;
      settled = true;
      worker.terminate().then(
        () => resolve({ deadline: true }),
        () => resolve({ deadline: true }),
      );
    }, IMPACT_WORKER_DEADLINE_MS);
    worker.once('message', (msg) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      worker.terminate().then(() => {}, () => {});
      resolve(msg && msg.report ? { report: msg.report } : { fatal: 'worker returned no report' });
    });
    worker.once('error', (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      worker.terminate().then(() => {}, () => {});
      resolve({ fatal: String(error && error.message ? error.message : error) });
    });
    worker.postMessage({ compiled, payload, jsdomPath });
  });
}

function degradedReport(compiled, grid, message) {
  return {
    stages: {
      compile: { compiled },
      render: {
        grid,
        width_px: -1,
        height_px: -1,
        max_child_width_px: -1,
        max_child_height_px: -1,
        errors: [message],
      },
      bridge: { events: [] },
    },
    interactions: [],
    device_calls: [],
    logs: message,
    snapshot: '',
  };
}

function deadlineImpactMetrics(payload) {
  const th = Object.assign(
    {},
    {
      sim_seconds: 60,
      frame_ms: 1000,
      raf_frame_ms: 16,
      mount_budget_wall_ms: 1000,
      cpu_budget_wall_ms: 5000,
      frame_budget_wall_ms: 200,
      max_active_intervals: 3,
      max_ticks_per_second: 6,
      max_timers_total: 32,
      max_listener_duplicates: 0,
      max_device_api_calls_per_second: 5,
    },
    (payload.device_impact && payload.device_impact.thresholds) || {},
  );
  return {
    enabled: true,
    sim_seconds: th.sim_seconds,
    mount_wall_ms: -1,
    frames_run: 0,
    frame_wall_ms_total: -1,
    frame_wall_ms_max: -1,
    cpu_overrun: true,
    timers_total: -1,
    active_intervals: -1,
    max_ticks_per_second: -1,
    listener_duplicates: 0,
    duplicate_listener_keys: [],
    device_calls_max_per_second: 0,
    react_depth_error: false,
    root_children: -1,
    root_text_chars: -1,
    max_child_width_px: -1,
    max_child_height_px: -1,
    thresholds: th,
    note: 'worker deadline exceeded (busy loop suspected)',
  };
}

function deviceImpactEnabled(payload) {
  return Boolean(payload.device_impact && payload.device_impact.enabled === true);
}

async function main() {
  const payload = await readPayload();
  let compiled = '';
  let report = null;
  const grid = String((payload.manifest && payload.manifest.grid) || '2x2');
  try {
    compiled = await compileTsx(String(payload.source || ''));
    const outcome = await runInWorker(compiled, payload);
    if (outcome.report) {
      report = outcome.report;
    } else if (outcome.deadline) {
      // ADR-023：widget 卡死（忙循环/死锁）→ 结构化 device_impact 失败，非 infra 降级。
      report = degradedReport(compiled, grid, 'sandbox: worker deadline exceeded (busy loop suspected)');
      if (deviceImpactEnabled(payload)) {
        report.device_impact = deadlineImpactMetrics(payload);
      }
    } else {
      report = degradedReport(compiled, grid, 'sandbox: worker fatal: ' + String(outcome.fatal || 'unknown'));
    }
  } catch (error) {
    report = degradedReport(
      compiled, grid,
      'sandbox: ' + (error && error.message ? error.message : String(error)),
    );
  }
  process.stdout.write(JSON.stringify(report));
}

main().catch((error) => {
  process.stdout.write(JSON.stringify(
    degradedReport('', '2x2', 'runner fatal: ' + String(error && error.message ? error.message : error)),
  ));
});
