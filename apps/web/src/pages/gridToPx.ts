/**
 * M16 §3：卡片真实比例换算（cell=80px，禁止 transform:scale 拉伸）。
 *
 * 与后端 runtime.py 的 GRID_PX 同源规则：w=列数×CELL，h=行数×CELL。
 * 纯函数、零 DOM 依赖（node:test 直接跑）。
 */

/** 网格单元像素（§6.3，与 services/control_plane/bundles/runtime.py CARD_CELL_PX 一致）。 */
export const CELL = 80;

/** 卡片像素尺寸（真实比例，不拉伸）。 */
export interface PxSize {
  /** 像素宽（列数 × CELL）。 */
  w: number;
  /** 像素高（行数 × CELL）。 */
  h: number;
}

/** 合法规格的正整数上限（防御畸形输入，如超大数值撑爆布局）。 */
const MAX_DIM = 9;

/**
 * 规格（"列x行"，如 "2x2"）→ 卡片像素尺寸。
 *
 * @param grid 规格字符串，形如 `${cols}x${rows}`。
 * @returns { w: cols*CELL, h: rows*CELL }（如 2x1→{160,80}、1x2→{80,160}、4x4→{320,320}）。
 * @throws Error 非法格式、非正整数或超出上限时抛出（调用方按原因码降级渲染）。
 */
export function gridToPx(grid: string): PxSize {
  const match = /^(\d+)x(\d+)$/.exec(grid);
  if (match === null) {
    throw new Error(`非法 grid 规格：${grid}`);
  }
  const cols = Number(match[1]);
  const rows = Number(match[2]);
  if (
    !Number.isInteger(cols) ||
    !Number.isInteger(rows) ||
    cols < 1 ||
    rows < 1 ||
    cols > MAX_DIM ||
    rows > MAX_DIM
  ) {
    throw new Error(`grid 规格越界：${grid}`);
  }
  return { w: cols * CELL, h: rows * CELL };
}
