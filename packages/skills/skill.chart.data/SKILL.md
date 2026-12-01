---
skill_id: skill.chart.data
version: v1
description: CSV/表格数据到图表类控件的映射模式（纯 SVG/DIV 渲染，无第三方库）
triggers: 图表,柱状,折线,趋势,表格,清单,列表,温度,步数,行情,待办,数据
cost_hint: 220
---

# 数据/图表类控件实现模式

## 数据来源
- CSV/文本附件的解析结果在任务简报"解析结果"行（`rows`/`columns`/`text` 形态），转成静态数组内联进 TSX。
- 沙箱无网络：**不要 fetch**，所有数据内联或来自 `props.data`；数据缺行缺列时展示占位文案，不编造数值。

## 图表：纯 SVG/DIV 渲染，不引第三方库
import 白名单只有 `react` 与 `@widget/bridge`——echarts/recharts/chart.js 都不可用。
柱状图骨架（可照抄）：

```tsx
const rows: [string, number][] = [["周一", 12], ["周二", 30]];
const max = Math.max(...rows.map((r) => r[1]), 1);
export default function Widget() {
  return (
    <div style={{ padding: 8 }}>
      {rows.map(([k, v]) => (
        <div key={k} style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <span style={{ width: 48 }}>{k}</span>
          <div style={{ width: (v / max) * 160, height: 12, background: "#3b82f6" }} />
          <span>{v}</span>
        </div>
      ))}
    </div>
  );
}
```

折线用 SVG `<polyline points=...>` 按行内坐标计算即可，别引 canvas 库。

## 列表勾选与记忆
- 勾选元素带 `data-action="task-check"`（交互断言会点击并断言内容变化）。
- 记住勾选：声明 `local_storage`（代码里 `bridge.call("local_storage")`）+
  `widgetDevice.storage.write(key)`（限 10 次/秒）；读不回时按无记忆渲染，不报错。

## 数字呈现
温度/行情保留 1 位小数并带单位；涨跌用颜色区分（红涨绿跌）；空数据显示"—"。
