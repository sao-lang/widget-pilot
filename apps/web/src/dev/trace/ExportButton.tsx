/**
 * M18 §链路追踪：导出按钮。
 *
 * 点击调 fetchTraceExport；成功显示 export_ref；
 * 422 → 「hash 校验失败」，503 → 「存储不可用，稍后重试」，其余透出 message。
 */
import { useState } from "react";

import { fetchTraceExport } from "./api/useTrace.ts";

interface Props {
  traceId: string;
  className?: string;
}

export default function ExportButton({ traceId, className }: Props) {
  const [exportRef, setExportRef] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await fetchTraceExport(traceId);
      setExportRef(result.export_ref);
    } catch (e) {
      setExportRef(null);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <span className={className}>
      <button type="button" onClick={() => void run()} disabled={busy || traceId === ""}>
        {busy ? "导出中…" : "导出"}
      </button>
      {exportRef && (
        <span aria-live="polite" data-export-ref={exportRef}>
          {" "}export_ref=<code>{exportRef}</code>
        </span>
      )}
      {error && (
        <span role="alert" style={{ color: "#c62828" }}>
          {" "}{error}
        </span>
      )}
    </span>
  );
}
