---
skill_id: skill.bridge.timer
version: v1
description: 计时/时钟/倒计时类控件的定时器实现模式与预算红线
triggers: 时钟,时间,倒计时,计时,秒表,闹钟,定时
cost_hint: 240
---

# 计时/时钟类控件实现模式

## 能力声明
- DONE 信封 `manifest.capabilities` 必须含 `"timer"`；代码里写一次 `bridge.call("timer")`（声明即调用，沙箱复核）。
- 未声明就调用会在沙箱抛 `CAPABILITY_DENIED`，整次生成判失败；声明了不用不报错。

## 纯时钟展示：用 props.tick，不要自建定时器
挂载 props 含 `{ grid, theme, locale, tick, data }`，`tick` 是宿主时间信号。
秒级时钟直接用 `props.tick` + `new Date()` 渲染即可——零计时器、零泄漏风险。

## 需要本地计秒（倒计时/秒表）：useEffect + setInterval，必须清理

```tsx
import React, { useEffect, useState } from "react";
import bridge from "@widget/bridge";

export default function Widget() {
  const [left, setLeft] = useState(60);
  useEffect(() => {
    bridge.call("timer"); // 能力声明调用点
    const id = setInterval(() => setLeft((v) => Math.max(0, v - 1)), 1000);
    return () => clearInterval(id); // 不清理会被判计时器/监听器泄漏
  }, []);
  return <div style={{ fontSize: 24 }}>{left}s</div>;
}
```

## 预算红线（超限直接判 device_impact 失败）
- 活跃 `interval` ≤ 3；每秒 tick ≤ 6（1 秒一跳合法，别做 200ms 级跳帧）。
- 计时器总数 ≤ 32；禁止 `while` 忙等/死循环（CPU 预算熔断，判结构化失败）。
- `requestAnimationFrame` 已按 16ms 虚拟化，不要自己再叠加高频帧。
