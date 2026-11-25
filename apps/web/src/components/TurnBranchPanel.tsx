/**
 * ADR-012 §7：历史 turn「编辑并重新生成」+ 分支切换器。
 *
 * - 只在自己的历史 turn 上显示编辑入口（归属由后端 403 保证，UI 不自行鉴权）
 * - 提交 edit 后按 branchId 归约新分支视图；不做乐观更新（不可逆操作）
 * - 切分支调 activate，视图从该分支事件重放（纯展示，状态由 reducer 驱动）
 */
import { useState } from "react";

export interface BranchInfo {
  branchId: string;
  headTurnIndex: number;
  state: string;
  active: boolean;
}

interface Props {
  branches: BranchInfo[];
  selectedTurnId: string | null;
  onEdit: (turnId: string, description: string) => Promise<void>;
  onActivate: (branchId: string) => Promise<void>;
}

export default function TurnBranchPanel({
  branches,
  selectedTurnId,
  onEdit,
  onActivate,
}: Props) {
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    if (!selectedTurnId || !description.trim() || busy) return;
    setBusy(true);
    try {
      await onEdit(selectedTurnId, description.trim());
      setDescription("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="branch-panel" aria-label="历史编辑与分支">
      {selectedTurnId && (
        <div>
          <label htmlFor="turn-edit-desc">编辑第 {selectedTurnId} 轮并重新生成</label>
          <textarea
            id="turn-edit-desc"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            aria-label="编辑后的修改意图"
          />
          <button type="button" onClick={submit} disabled={busy}>
            重新生成
          </button>
        </div>
      )}
      <ul aria-label="分支列表">
        {branches.map((b) => (
          <li key={b.branchId}>
            <button
              type="button"
              disabled={b.active || busy}
              aria-current={b.active ? "true" : undefined}
              onClick={() => onActivate(b.branchId)}
            >
              {b.branchId} · head={b.headTurnIndex} · {b.state}
              {b.active ? "（当前）" : ""}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
