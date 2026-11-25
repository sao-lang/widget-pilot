/**
 * M17/M18 §联动：跨组件 UI 状态的 zustand store（M18 seq↔span 双向联动的唯一通道）。
 *
 * 纯客户端状态，无持久化、无网络；不引用 window/document（SSR 安全）。
 */
import { create } from "zustand";

export interface UiState {
  /** 时间线拖动回看当前选中的 seq（null = 未选中，跟随实时尾部） */
  scrubberSeq: number | null;
  /** 写回选中 seq；TraceTimeline 与 SpanWaterfall 经此实现 seq↔span 双向联动 */
  setScrubberSeq: (seq: number | null) => void;
  /** 折叠面板开合表（面板 id → 是否展开） */
  panels: Record<string, boolean>;
  /** 切换指定面板的开合 */
  togglePanel: (id: string) => void;
  /** 草稿文本（跨面板暂存的输入） */
  draft: string;
  /** 写入草稿文本 */
  setDraft: (text: string) => void;
}

export const useUiStore = create<UiState>((set) => ({
  scrubberSeq: null,
  setScrubberSeq: (seq) => set({ scrubberSeq: seq }),
  panels: {},
  togglePanel: (id) =>
    set((prev) => ({ panels: { ...prev.panels, [id]: !prev.panels[id] } })),
  draft: "",
  setDraft: (text) => set({ draft: text }),
}));
