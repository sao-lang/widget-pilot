/**
 * M16 测试：gridToPx 六规格真实比例 + 非法值抛错 + 无拉伸语义。
 *
 * 不 import antd-mobile / React（纯 node:test）。
 * 运行：node --experimental-strip-types --test apps/web/src/pages/widgets.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { CELL, gridToPx } from "./gridToPx.ts";

test("gridToPx: 六种规格逐项断言真实比例", () => {
  // 与 services/control_plane/bundles/runtime.py GRID_PX 同源（§6.3）。
  assert.deepEqual(gridToPx("2x1"), { w: 160, h: 80 });
  assert.deepEqual(gridToPx("1x2"), { w: 80, h: 160 });
  assert.deepEqual(gridToPx("2x2"), { w: 160, h: 160 });
  assert.deepEqual(gridToPx("2x4"), { w: 160, h: 320 });
  assert.deepEqual(gridToPx("4x2"), { w: 320, h: 160 });
  assert.deepEqual(gridToPx("4x4"), { w: 320, h: 320 });
});

test("gridToPx: 尺寸映射无拉伸语义（w=列数×CELL，h=行数×CELL）", () => {
  const specs: [string, number, number][] = [
    ["2x1", 2, 1],
    ["1x2", 1, 2],
    ["2x2", 2, 2],
    ["2x4", 2, 4],
    ["4x2", 4, 2],
    ["4x4", 4, 4],
    // 后端 runtime 扩展的 4 个规格同样满足线性规则。
    ["2x3", 2, 3],
    ["3x2", 3, 2],
    ["4x3", 4, 3],
    ["5x3", 5, 3],
  ];
  for (const [grid, cols, rows] of specs) {
    const px = gridToPx(grid);
    assert.equal(px.w, cols * CELL, `${grid} 宽应为 列数×CELL`);
    assert.equal(px.h, rows * CELL, `${grid} 高应为 行数×CELL`);
  }
});

test("gridToPx: 非法值抛 Error", () => {
  // 非法格式
  for (const bad of ["", "2", "2X2", "a x b", "2x", "x2", "2xx2", "-1x2", "2.5x2"]) {
    assert.throws(() => gridToPx(bad), Error, `非法格式应抛错：${bad}`);
  }
  // 非正整数 / 越界
  assert.throws(() => gridToPx("0x2"), Error);
  assert.throws(() => gridToPx("2x0"), Error);
  assert.throws(() => gridToPx("99x99"), Error);
});

test("gridToPx: 纯函数（同输入同输出，无可变全局态）", () => {
  const a = gridToPx("2x2");
  const b = gridToPx("2x2");
  assert.deepEqual(a, b);
  assert.notEqual(a, b); // 每次返回新对象，不共享引用
});
