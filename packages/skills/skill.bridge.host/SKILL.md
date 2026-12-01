---
skill_id: skill.bridge.host
version: v1
description: 宿主能力声明与设备 API（widgetDevice）真实用法、限流码与交互断言约定
triggers: 日期,日历,星期,农历,电量,电池,网络,定位,通知,主题,深色,夜间,记住,保存,上次,存储,天气
cost_hint: 260
---

# 宿主能力与设备 API 用法

## 能力声明（bridge.call）
能力白名单：`date / timer / local_storage / static_data / theme / locale`。
- 挂载期写一次 `bridge.call("date")` 之类调用点；同时在 DONE 信封 `manifest.capabilities` 声明同名能力。
- 未声明调用 → `CAPABILITY_DENIED` 判失败；`static_data` 用静态数组时通常无需声明。

## 设备 API（`window.widgetDevice.*`，同步返回 `{ok, code, value?}`）

| API | 限额 | 被拒时 code |
|---|---|---|
| `widgetDevice.getLocation()` | 30s 一次 | `RATE_LIMITED` / `DOZE_DEFERRED` |
| `widgetDevice.getBattery()` | 60s 一次 | 同上 |
| `widgetDevice.getNetworkStatus()` | 15s 一次 | 同上 |
| `widgetDevice.sendNotification(...)` | 5 次/小时 | `QUOTA_EXCEEDED` |
| `widgetDevice.scheduleRefresh(ms)` | ms ≥ 30 分钟 | `DENIED` |
| `widgetDevice.storage.write(key)` | 10 次/秒 | `RATE_LIMITED` |

- 沙箱 mock 值：定位=北京、电量=80、网络=wifi；线上值由宿主下发，**必须处理失败码**——展示降级文案（如"电量暂不可用"），不要重试循环。
- 示例：`const r = widgetDevice.getBattery(); if (r.ok) render(r.value); else render("暂不可用");`

## 主题与文案
`props.theme` ∈ `light/dark`（挂载初值 `default`）：深色模式按 `props.theme` 切类名/配色；
`props.locale` 为语言码，日期月份名按它本地化（中文默认 `zh`）。

## 交互断言选择器
带 `data-action` 的元素会被交互断言点击并断言内容变化：
日历翻页 `data-action="next-month"`；时钟 `tick`；闹钟开关 `alarm-toggle`；任务勾选 `task-check`。

## 尺寸
cell=80px：grid `"4x2"` → 容器 320×160px；子元素超界会计入报告，别写死超宽样式。
