/**
 * ADR-023 §D 设备性能/续航影响遥测（device_sim 扩展，确定性、零新依赖）。
 *
 * 与 ADR-010 §2 的设备 API 模拟同源：Clock 注入保持确定性；阈值单一事实来源
 * packages/contracts/device-apis.json 的 impact_thresholds（Python 侧
 * services/sandbox_runner/impact.py 读同一份做门禁判定；沙箱 runner 只采集
 * 原始指标、不判阈值——判定收敛在 Python，采集语义由本模块定义并单测）。
 *
 * 检测维度（ADR-023）：
 * 1. 定时器密度（interval 数量 / 每 sim 秒 tick 数 / 总注册数）；
 * 2. 忙循环/CPU 侵占（虚拟帧推进的 wall-time 占比：模拟 60s 设备时间，
 *    真实 CPU 超预算即忙循环/重渲染风暴）；
 * 3. 事件监听器泄漏（同一 (type,fn) 重复注册未清理）；
 * 4. device API 调用频率（任意 1s sim 窗口 attempts 峰值，含被限流的）。
 *
 * 铁律：只做确定性统计与判定，不接真实设备系统 API（ADR-010 §2.1）。
 */
// 单一事实来源：与 Python impact.py 读同一份契约 JSON。
import contract from "../../contracts/device-apis.json" with { type: "json" };
import type { Clock } from "./index.ts";

/** 设备影响检测阈值（device-apis.json impact_thresholds 的结构化视图）。 */
export interface ImpactThresholds {
  /** 模拟设备时间总长（秒）。 */
  sim_seconds: number;
  /** 单个虚拟帧对应的设备时间（毫秒）。 */
  frame_ms: number;
  /** 虚拟 rAF 的帧间隔（毫秒）。 */
  raf_frame_ms: number;
  /** 挂载（eval+首渲染）wall-time 预算。 */
  mount_budget_wall_ms: number;
  /** 帧推进总 wall-time 预算。 */
  cpu_budget_wall_ms: number;
  /** 单帧 wall-time 预算。 */
  frame_budget_wall_ms: number;
  /** 并发活跃 interval 上限。 */
  max_active_intervals: number;
  /** 每 sim 秒 tick 数上限。 */
  max_ticks_per_second: number;
  /** 整个模拟期计时器注册总数上限。 */
  max_timers_total: number;
  /** 同一 (type,fn) 重复注册允许次数（0=注册即泄漏）。 */
  max_listener_duplicates: number;
  /** 每 sim 秒 device API 调用（attempts）上限。 */
  max_device_api_calls_per_second: number;
}

/** 阈值单一事实来源（契约 JSON 导入的结构化收窄）。 */
export const IMPACT_THRESHOLDS: ImpactThresholds =
  contract.impact_thresholds as ImpactThresholds;

/** 一次计时器注册记录。 */
export interface TimerRecord {
  id: number;
  kind: "interval" | "timeout";
  /** 注册时的触发间隔（ms）；timeout 即延迟值。 */
  interval_ms: number;
  ticks: number;
  active: boolean;
}

/** 一条 device_impact 判定用例（case 名与 Python impact.py 一一对应）。 */
export interface ImpactCase {
  name: string;
  passed: boolean;
  detail: string;
}

/** 遥测原始指标快照（沙箱 runner 上报 report.device_impact 的同构形状）。 */
export interface ImpactMetrics {
  sim_seconds: number;
  frames_run: number;
  mount_wall_ms: number;
  frame_wall_ms_total: number;
  frame_wall_ms_max: number;
  cpu_overrun: boolean;
  timers_total: number;
  active_intervals: number;
  max_ticks_per_second: number;
  listener_duplicates: number;
  duplicate_listener_keys: string[];
  device_calls_max_per_second: number;
  react_depth_error: boolean;
  root_children: number;
  root_text_chars: number;
  max_child_width_px: number;
  max_child_height_px: number;
}

/** 帧推进结束时的 DOM 侧结果（由宿主采集后传入 finish）。 */
export interface RootAfterFrames {
  children: number;
  textChars: number;
  maxWidthPx: number;
  maxHeightPx: number;
}

/** evaluate 的可选上下文：布局超界判定需要 grid 像素。 */
export interface EvaluateContext {
  grid_width_px?: number;
  grid_height_px?: number;
}

export interface ImpactTelemetryOptions {
  /** 设备时间时钟（模拟时间；测试注入保持确定性）。 */
  clock?: Clock;
  /** 真实 wall 时钟（测量 CPU 占比用；默认 performance.now）。 */
  wallClock?: () => number;
  /** 覆盖契约阈值（缺省键回落契约值）。 */
  thresholds?: Partial<ImpactThresholds>;
}

/** 函数身份注册表：同引用同 id（对齐原生 addEventListener 的 (type,fn) 幂等语义）。 */
const FN_IDS = new WeakMap<Function, number>();
let nextFnId = 1;

function fnKey(type: string, fn: unknown): string | null {
  if (typeof fn !== "function") return null;
  let id = FN_IDS.get(fn);
  if (id === undefined) {
    id = nextFnId++;
    FN_IDS.set(fn, id);
  }
  return `${type}\u0000#${id}`;
}

/**
 * 创建设备影响遥测（采集 + 判定的规范实现）。
 *
 * 采集语义（沙箱 runner 的 JS 采集实现须与之一致）：
 * - registerTimer/recordTick/cancelTimer：计时器注册、tick 计数与取消；
 * - addListener/removeListener：同一 (type,fn引用) 重复注册计 duplicates；
 * - recordDeviceCall：按 sim 时刻记录 attempts（含 RATE_LIMITED）；
 * - recordFrame：单帧真实 wall 毫秒；累计超 cpu 预算置 cpuOverrun（宿主据此提前停）。
 */
export function createImpactTelemetry(options: ImpactTelemetryOptions = {}) {
  const simNow: Clock = options.clock ?? (() => Date.now());
  const thresholds: ImpactThresholds = { ...IMPACT_THRESHOLDS, ...options.thresholds };

  let nextTimerId = 1;
  const timers = new Map<number, TimerRecord>();
  /** (type, fn引用) → 注册计数；计数 > max_listener_duplicates + 1 即泄漏。 */
  const listenerCounts = new Map<string, number>();
  /** device API attempts 的 sim 时刻序列。 */
  const deviceCallTimes: number[] = [];
  /** 每个虚拟帧的真实 wall 毫秒。 */
  const frameWalls: number[] = [];

  let mountWallMs = 0;
  let cpuOverrun = false;
  let reactDepthError = false;
  let rootAfter: RootAfterFrames | null = null;

  /** 注册一个计时器，返回 id（宿主回填给 setTimeout/setInterval 返回值）。 */
  function registerTimer(kind: "interval" | "timeout", intervalMs: number): number {
    const id = nextTimerId++;
    timers.set(id, {
      id,
      kind,
      interval_ms: Math.max(0, Math.floor(intervalMs) || 0),
      ticks: 0,
      active: true,
    });
    return id;
  }

  /** 记录一次计时器 tick。 */
  function recordTick(id: number): void {
    const timer = timers.get(id);
    if (timer) timer.ticks += 1;
  }

  /** 取消/结束一个计时器（timeout 执行完、clearTimeout/clearInterval 都走这里）。 */
  function cancelTimer(id: number): void {
    const timer = timers.get(id);
    if (timer) timer.active = false;
  }

  /** 注册事件监听器；返回该 (type,fn) 当前累计注册次数。 */
  function addListener(type: string, fn: unknown): number {
    const key = fnKey(String(type), fn);
    if (key === null) return 0;
    const count = (listenerCounts.get(key) ?? 0) + 1;
    listenerCounts.set(key, count);
    return count;
  }

  /** 移除事件监听器（计数归零即完全清理）。 */
  function removeListener(type: string, fn: unknown): void {
    const key = fnKey(String(type), fn);
    if (key === null) return;
    const count = listenerCounts.get(key);
    if (count !== undefined) {
      if (count <= 1) listenerCounts.delete(key);
      else listenerCounts.set(key, count - 1);
    }
  }

  /** 记录一次 device API 调用 attempt（含被限流的；sim 时刻取注入时钟）。 */
  function recordDeviceCall(api: string): void {
    void api;
    deviceCallTimes.push(simNow());
  }

  /** 记录挂载阶段真实 wall 毫秒（eval+首渲染）。 */
  function recordMountWall(wallMs: number): void {
    mountWallMs = Math.max(0, wallMs);
  }

  /** 记录一个虚拟帧的真实 wall 毫秒；累计超预算即置 cpuOverrun。 */
  function recordFrame(wallMs: number): void {
    frameWalls.push(Math.max(0, wallMs));
    if (frameWalls.reduce((sum, x) => sum + x, 0) > thresholds.cpu_budget_wall_ms) {
      cpuOverrun = true;
    }
  }

  /** 标记 React "Maximum update depth exceeded"（setState 死循环）。 */
  function markReactDepthError(): void {
    reactDepthError = true;
  }

  /** 每 sim 秒 tick 峰值（活跃 interval 按 interval_ms 折算，0ms 按 1000 tick/s）。 */
  function maxTicksPerSecond(): number {
    let peak = 0;
    for (const timer of timers.values()) {
      if (timer.kind !== "interval" || !timer.active) continue;
      const perSecond = timer.interval_ms > 0 ? Math.ceil(1000 / timer.interval_ms) : 1000;
      peak = Math.max(peak, perSecond);
    }
    return peak;
  }

  /** 任意 1s sim 窗口内的 device API attempts 峰值。 */
  function deviceCallsPeak(): number {
    const sorted = [...deviceCallTimes].sort((a, b) => a - b);
    let peak = 0;
    let left = 0;
    for (let right = 0; right < sorted.length; right++) {
      while (sorted[right] - sorted[left] >= 1000) left++;
      peak = Math.max(peak, right - left + 1);
    }
    return peak;
  }

  /** 帧推进结束：提交 DOM 侧结果，产出指标快照。 */
  function finish(root: RootAfterFrames): ImpactMetrics {
    rootAfter = root;
    const duplicates: string[] = [];
    for (const [key, count] of listenerCounts) {
      if (count > thresholds.max_listener_duplicates + 1) duplicates.push(key);
    }
    return {
      sim_seconds: thresholds.sim_seconds,
      frames_run: frameWalls.length,
      mount_wall_ms: mountWallMs,
      frame_wall_ms_total: frameWalls.reduce((sum, x) => sum + x, 0),
      frame_wall_ms_max: frameWalls.length ? Math.max(...frameWalls) : 0,
      cpu_overrun: cpuOverrun,
      timers_total: timers.size,
      active_intervals: [...timers.values()].filter((t) => t.active && t.kind === "interval").length,
      max_ticks_per_second: maxTicksPerSecond(),
      listener_duplicates: duplicates.length,
      duplicate_listener_keys: duplicates,
      device_calls_max_per_second: deviceCallsPeak(),
      react_depth_error: reactDepthError,
      root_children: rootAfter.children,
      root_text_chars: rootAfter.textChars,
      max_child_width_px: rootAfter.maxWidthPx,
      max_child_height_px: rootAfter.maxHeightPx,
    };
  }

  /**
   * 逐维度判定（case 名与 Python impact.py 一一对应，顺序稳定）。
   * metrics 缺省时用内部最新状态；grid 上下文缺省时布局超界判过（无法判）。
   */
  function evaluate(metrics?: ImpactMetrics, context: EvaluateContext = {}): ImpactCase[] {
    const m: ImpactMetrics = metrics ?? {
      sim_seconds: thresholds.sim_seconds,
      frames_run: frameWalls.length,
      mount_wall_ms: mountWallMs,
      frame_wall_ms_total: frameWalls.reduce((sum, x) => sum + x, 0),
      frame_wall_ms_max: frameWalls.length ? Math.max(...frameWalls) : 0,
      cpu_overrun: cpuOverrun,
      timers_total: timers.size,
      active_intervals: [...timers.values()].filter((t) => t.active && t.kind === "interval").length,
      max_ticks_per_second: maxTicksPerSecond(),
      listener_duplicates: 0,
      duplicate_listener_keys: [],
      device_calls_max_per_second: deviceCallsPeak(),
      react_depth_error: reactDepthError,
      root_children: rootAfter?.children ?? -1,
      root_text_chars: rootAfter?.textChars ?? -1,
      max_child_width_px: rootAfter?.maxWidthPx ?? -1,
      max_child_height_px: rootAfter?.maxHeightPx ?? -1,
    };
    const cases: ImpactCase[] = [];

    // 白屏：根节点无子元素且无文本（-1=未采集，视为未白屏不误判）。
    cases.push({
      name: "device_impact_white_screen",
      passed: !(m.root_children === 0 && m.root_text_chars === 0),
      detail: `root children=${m.root_children} text_chars=${m.root_text_chars}`,
    });
    // 布局超界：需要 grid 像素上下文；未提供时不判（passed=true，由 Python 门禁判定）。
    const overflow = context.grid_width_px !== undefined && context.grid_height_px !== undefined
      ? m.max_child_width_px > context.grid_width_px || m.max_child_height_px > context.grid_height_px
      : false;
    cases.push({
      name: "device_impact_layout_overflow",
      passed: !overflow,
      detail: `max_child=${m.max_child_width_px}x${m.max_child_height_px}px grid=${context.grid_width_px ?? "?"}x${context.grid_height_px ?? "?"}`,
    });
    // 无限重渲染：React 更新深度超限（setState 死循环）。
    cases.push({
      name: "device_impact_render_depth",
      passed: !m.react_depth_error,
      detail: m.react_depth_error ? "React Maximum update depth exceeded" : "no depth error",
    });
    // 定时器密度：并发 interval 数 / 每 sim 秒 tick 数 / 总注册数。
    cases.push({
      name: "device_impact_timer_density",
      passed: m.active_intervals <= thresholds.max_active_intervals
        && m.max_ticks_per_second <= thresholds.max_ticks_per_second
        && m.timers_total <= thresholds.max_timers_total,
      detail: `intervals=${m.active_intervals} ticks/s=${m.max_ticks_per_second} total=${m.timers_total}`,
    });
    // 忙循环/CPU 侵占：挂载超预算 / 单帧超预算 / 总量超预算 / 提前熔断。
    cases.push({
      name: "device_impact_cpu_budget",
      passed: !m.cpu_overrun
        && m.frame_wall_ms_total <= thresholds.cpu_budget_wall_ms
        && m.frame_wall_ms_max <= thresholds.frame_budget_wall_ms
        && m.mount_wall_ms <= thresholds.mount_budget_wall_ms,
      detail: `mount=${m.mount_wall_ms}ms frames_total=${m.frame_wall_ms_total}ms frame_max=${m.frame_wall_ms_max}ms overrun=${m.cpu_overrun}`,
    });
    // 事件监听器泄漏：同一 (type,fn) 重复注册未清理。
    cases.push({
      name: "device_impact_listener_leak",
      passed: m.listener_duplicates <= thresholds.max_listener_duplicates,
      detail: `duplicates=${m.listener_duplicates} keys=${m.duplicate_listener_keys.join(",")}`,
    });
    // device API 调用频率：任意 1s sim 窗口 attempts 峰值。
    cases.push({
      name: "device_impact_device_api_frequency",
      passed: m.device_calls_max_per_second <= thresholds.max_device_api_calls_per_second,
      detail: `peak=${m.device_calls_max_per_second}/s limit=${thresholds.max_device_api_calls_per_second}/s`,
    });
    return cases;
  }

  return {
    thresholds: () => ({ ...thresholds }),
    registerTimer,
    recordTick,
    cancelTimer,
    addListener,
    removeListener,
    recordDeviceCall,
    recordMountWall,
    recordFrame,
    markReactDepthError,
    finish,
    evaluate,
    /** 事件监听器注册表只读快照（审计用）。 */
    listenerSnapshot: () => new Map(listenerCounts),
  };
}
