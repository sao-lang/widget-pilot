/** ADR-023 设备影响遥测单测（node:test，零新依赖，注入时钟确定性）。 */
import assert from "node:assert/strict";
import test from "node:test";

import { IMPACT_THRESHOLDS, createImpactTelemetry, type ImpactMetrics } from "./telemetry.ts";

/** 可控时钟。 */
function fakeClock(start = 0): { now: () => number; advance: (ms: number) => void } {
  let t = start;
  return {
    now: () => t,
    advance: (ms: number) => { t += ms; },
  };
}

test("阈值来自 device-apis.json impact_thresholds 单一事实来源", () => {
  const t = IMPACT_THRESHOLDS;
  assert.equal(t.sim_seconds, 60);
  assert.equal(t.frame_ms, 1000);
  assert.equal(t.cpu_budget_wall_ms, 5000);
  assert.equal(t.max_active_intervals, 3);
  assert.equal(t.max_ticks_per_second, 6);
  assert.equal(t.max_listener_duplicates, 0);
  assert.equal(t.max_device_api_calls_per_second, 5);
});

test("白屏：根节点无子元素且无文本 → device_impact_white_screen 失败", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  const metrics = sim.finish({ children: 0, textChars: 0, maxWidthPx: 0, maxHeightPx: 0 });
  const cases = Object.fromEntries(sim.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_white_screen, false);
});

test("白屏：有内容即通过；未采集（-1）不误判", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  const metrics = sim.finish({ children: 2, textChars: 12, maxWidthPx: 100, maxHeightPx: 50 });
  let cases = Object.fromEntries(sim.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_white_screen, true);

  const empty = createImpactTelemetry({ clock: fakeClock().now });
  cases = Object.fromEntries(empty.evaluate().map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_white_screen, true);
});

test("布局超界：提供 grid 上下文时子元素超格判失败", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  const metrics = sim.finish({ children: 1, textChars: 3, maxWidthPx: 200, maxHeightPx: 100 });
  const cases = Object.fromEntries(
    sim.evaluate(metrics, { grid_width_px: 160, grid_height_px: 160 }).map((c) => [c.name, c.passed]),
  );
  assert.equal(cases.device_impact_layout_overflow, false);
  const okCases = Object.fromEntries(
    sim.evaluate({ ...metrics, max_child_width_px: 150 }, { grid_width_px: 160, grid_height_px: 160 })
      .map((c) => [c.name, c.passed]),
  );
  assert.equal(okCases.device_impact_layout_overflow, true);
});

test("无限重渲染：React depth error → device_impact_render_depth 失败", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  sim.markReactDepthError();
  const metrics = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  const cases = Object.fromEntries(sim.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_render_depth, false);
});

test("定时器密度：interval 数超限 / tick 频率超限 / 总数超限各判失败", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  for (let i = 0; i < 4; i++) sim.registerTimer("interval", 1000);
  let metrics = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  let cases = Object.fromEntries(sim.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_timer_density, false); // 4 > 3

  const dense = createImpactTelemetry({ clock: fakeClock().now });
  const id = dense.registerTimer("interval", 100); // 10 tick/s > 6
  dense.recordTick(id);
  metrics = dense.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  cases = Object.fromEntries(dense.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_timer_density, false);

  const many = createImpactTelemetry({ clock: fakeClock().now, thresholds: { max_timers_total: 2 } });
  many.registerTimer("timeout", 100);
  many.registerTimer("timeout", 200);
  many.registerTimer("timeout", 300);
  metrics = many.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  cases = Object.fromEntries(many.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_timer_density, false);
});

test("定时器：cancel 后不再计入活跃 interval；tick 计数生效", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  const id = sim.registerTimer("interval", 1000);
  sim.recordTick(id);
  sim.recordTick(id);
  const metrics1 = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  assert.equal(metrics1.active_intervals, 1);
  sim.cancelTimer(id);
  const metrics2 = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  assert.equal(metrics2.active_intervals, 0);
});

test("忙循环/CPU：累计帧 wall 超预算置 cpuOverrun，单帧/挂载超预算判失败", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  sim.recordMountWall(50);
  for (let i = 0; i < 10; i++) sim.recordFrame(10);
  let metrics = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  let cases = Object.fromEntries(sim.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_cpu_budget, true); // 100ms 总量，正常

  const busy = createImpactTelemetry({ clock: fakeClock().now });
  busy.recordMountWall(2000); // > mount_budget 1000
  metrics = busy.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  cases = Object.fromEntries(busy.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_cpu_budget, false);

  const frameHeavy = createImpactTelemetry({ clock: fakeClock().now });
  frameHeavy.recordFrame(300); // > frame_budget 200
  metrics = frameHeavy.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  cases = Object.fromEntries(frameHeavy.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_cpu_budget, false);

  const overTotal = createImpactTelemetry({ clock: fakeClock().now });
  for (let i = 0; i < 60; i++) overTotal.recordFrame(100); // 累计 6000 > 5000 → 熔断
  metrics = overTotal.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  assert.equal(metrics.cpu_overrun, true);
  cases = Object.fromEntries(overTotal.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_cpu_budget, false);
});

test("监听器泄漏：重复注册计数与清理语义精确", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  const handler = () => undefined;
  assert.equal(sim.addListener("resize", handler), 1);
  assert.equal(sim.addListener("resize", handler), 2); // 重复
  const metrics = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  assert.equal(metrics.listener_duplicates, 1);
  const cases = Object.fromEntries(sim.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_listener_leak, false);

  const cleaned = createImpactTelemetry({ clock: fakeClock().now });
  const h2 = () => undefined;
  cleaned.addListener("resize", h2);
  cleaned.addListener("resize", h2);
  cleaned.removeListener("resize", h2);
  const m2 = cleaned.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  assert.equal(m2.listener_duplicates, 0);
  const ok = Object.fromEntries(cleaned.evaluate(m2).map((c) => [c.name, c.passed]));
  assert.equal(ok.device_impact_listener_leak, true);

  const other = createImpactTelemetry({ clock: fakeClock().now });
  other.addListener("resize", () => undefined);
  other.addListener("resize", () => undefined); // 不同引用，不算重复
  const m3 = other.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  assert.equal(m3.listener_duplicates, 0);
});

test("device API 频率：1s 窗口 attempts 峰值超阈值判失败（含被限流的调用）", () => {
  const c = fakeClock();
  const sim = createImpactTelemetry({ clock: c.now });
  for (let i = 0; i < 6; i++) {
    sim.recordDeviceCall("device.getLocation");
    c.advance(100); // 600ms 内 6 次 → 峰值 6 > 5
  }
  let metrics = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  let cases = Object.fromEntries(sim.evaluate(metrics).map((c2) => [c2.name, c2.passed]));
  assert.equal(cases.device_impact_device_api_frequency, false);

  const sparse = createImpactTelemetry({ clock: fakeClock().now });
  for (let i = 0; i < 5; i++) sparse.recordDeviceCall("device.getBattery");
  metrics = sparse.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  cases = Object.fromEntries(sparse.evaluate(metrics).map((c2) => [c2.name, c2.passed]));
  assert.equal(cases.device_impact_device_api_frequency, true);
});

test("evaluate 全部 case 名齐备且顺序稳定（与 Python impact.py 对齐）", () => {
  const sim = createImpactTelemetry({ clock: fakeClock().now });
  const metrics: ImpactMetrics = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  assert.deepEqual(
    sim.evaluate(metrics).map((c) => c.name),
    [
      "device_impact_white_screen",
      "device_impact_layout_overflow",
      "device_impact_render_depth",
      "device_impact_timer_density",
      "device_impact_cpu_budget",
      "device_impact_listener_leak",
      "device_impact_device_api_frequency",
    ],
  );
});

test("阈值可覆盖（env/配置注入通道）", () => {
  const sim = createImpactTelemetry({
    clock: fakeClock().now,
    thresholds: { max_active_intervals: 8, cpu_budget_wall_ms: 100 },
  });
  assert.equal(sim.thresholds().max_active_intervals, 8);
  assert.equal(sim.thresholds().max_ticks_per_second, IMPACT_THRESHOLDS.max_ticks_per_second);
  const id = sim.registerTimer("interval", 1000);
  sim.recordTick(id);
  const metrics = sim.finish({ children: 1, textChars: 1, maxWidthPx: 10, maxHeightPx: 10 });
  const cases = Object.fromEntries(sim.evaluate(metrics).map((c) => [c.name, c.passed]));
  assert.equal(cases.device_impact_timer_density, true); // 1 <= 8
});
